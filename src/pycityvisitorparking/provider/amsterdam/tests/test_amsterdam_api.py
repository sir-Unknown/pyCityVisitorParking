from __future__ import annotations

import base64
import json
import logging
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from pycityvisitorparking.exceptions import (
    AuthError,
    ErrorCode,
    ProviderError,
    ServiceUnavailableError,
    ValidationError,
)
from pycityvisitorparking.models import (
    BALANCE_UNIT_MINUTE,
    Balance,
    PaidHoursBlock,
    ReservationTarget,
)
from pycityvisitorparking.provider.amsterdam.api import Provider
from pycityvisitorparking.provider.loader import ProviderManifest
from pycityvisitorparking.util import format_utc_timestamp


def _token(payload: dict[str, Any]) -> str:
    def encode(value: dict[str, Any]) -> str:
        raw = json.dumps(value).encode()
        return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()

    return f"{encode({'alg': 'none'})}.{encode(payload)}.sig"


LOGIN_RESPONSE = {"token": _token({"client_product_id": 42, "roles": ["ROLE_SSP"]})}
CLIENT_PRODUCT = {
    "client_product_id": 42,
    "config": {"can_select_zone": True},
    "ssp": {"favorite_machine_number": 1111, "main_account": {"time_balance": 600}},
}
STARTED_SESSION = {
    "parking_session_id": 9,
    "vrn": "AB12CD",
    "started_at": "2030-01-01T10:00:00+00:00",
    "ended_at": "2030-01-01T11:00:00+00:00",
}


class _FakeResponse:
    def __init__(self, payload: Any, *, status: int = 200) -> None:
        self.status = status
        self._payload = payload
        self.headers: dict[str, str] = {"Content-Type": "application/json"}

    async def json(self) -> Any:
        return self._payload

    async def text(self) -> str:
        return json.dumps(self._payload)


class _FakeRequestContext:
    def __init__(self, response: _FakeResponse) -> None:
        self._response = response

    async def __aenter__(self) -> _FakeResponse:
        return self._response

    async def __aexit__(self, exc_type, exc, tb) -> bool:
        return False


class _RoutedSession:
    """Serve queued responses per (method, path-suffix) and record every call."""

    def __init__(self, routes: dict[tuple[str, str], list[_FakeResponse]]) -> None:
        self._routes = routes
        self.calls: list[dict[str, Any]] = []

    def request(self, method: str, url: str, **kwargs: Any) -> _FakeRequestContext:
        self.calls.append({"method": method, "url": url, "kwargs": kwargs})
        for (route_method, suffix), queue in self._routes.items():
            if method == route_method and url.endswith(suffix):
                return _FakeRequestContext(queue.pop(0) if len(queue) > 1 else queue[0])
        raise AssertionError(f"Unexpected request {method} {url}")

    def calls_to(self, suffix: str) -> list[dict[str, Any]]:
        return [call for call in self.calls if call["url"].endswith(suffix)]


def _provider(session: _RoutedSession) -> Provider:
    return Provider(
        session,  # type: ignore[arg-type]
        ProviderManifest(
            id="amsterdam",
            name="Amsterdam",
            favorite_update_fields=(),
            reservation_update_fields=("end_time",),
            balance_units=("MINUTE", "EURO"),
            reservation_target_selection="free_input",
        ),
        base_url="https://example",
    )


def _routes(**overrides: list[_FakeResponse]) -> dict[tuple[str, str], list[_FakeResponse]]:
    routes: dict[tuple[str, str], list[_FakeResponse]] = {
        ("POST", "/api/ssp/login_check"): [_FakeResponse(LOGIN_RESPONSE)],
        ("GET", "/api/v1/client_product/42"): [_FakeResponse(CLIENT_PRODUCT)],
        ("POST", "/api/v1/ssp/parking_session/start"): [_FakeResponse(STARTED_SESSION)],
        ("POST", "/get_by_machine_number"): [_FakeResponse({"zone": {"zone_id": 77}})],
        ("GET", "/api/v1/ssp/parking_session/list"): [
            _FakeResponse({"data": [{**STARTED_SESSION, "status": "ACTIVE", "can_edit": True}]})
        ],
        ("PATCH", "/api/v1/ssp/parking_session/9/edit"): [_FakeResponse(STARTED_SESSION)],
        ("GET", "/api/v1/ssp/favorite_vrn/list"): [_FakeResponse({"favorite_vrns": []})],
        # The open data does not know the machines unless a test says otherwise.
        ("GET", "/resource/fk68-nf2y.json"): [_FakeResponse([])],
    }
    for key, value in overrides.items():
        method, suffix = key.split("|")
        routes[(method, suffix)] = value
    return routes


def _schedule(start: object, end: object) -> list[list[dict[str, object]]]:
    return [[{"startTime": start, "endTime": end}] for _ in range(7)]


def _past_session(machine: int | None, time_frame_data: object, **extra: Any) -> dict[str, Any]:
    """Return an ended session at ``machine`` carrying a weekly paid parking schedule."""
    session = {**STARTED_SESSION, "parking_session_id": 8, "status": "COMPLETED", **extra}
    session["time_frame_data"] = time_frame_data
    if machine is not None:
        session["machine_number"] = machine
    return session


def _sessions(*items: dict[str, Any]) -> list[_FakeResponse]:
    return [_FakeResponse({"data": list(items)})]


def _times() -> tuple[datetime, datetime]:
    start = datetime(2030, 1, 1, 10, tzinfo=UTC)
    return start, start + timedelta(hours=1)


async def test_start_reservation_uses_favorite_machine_by_default() -> None:
    session = _RoutedSession(_routes())
    provider = _provider(session)
    await provider.login({"username": "u", "password": "p"})

    await provider.start_reservation("ab-12-cd", *_times())

    payload = session.calls_to("/parking_session/start")[0]["kwargs"]["json"]
    assert payload["machine_number"] == 1111
    assert "is_new_favorite_machine_number" not in payload


async def test_permit_without_zone_selection_sends_no_machine_and_uses_any_schedule(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    product = {"client_product_id": 42, "config": {"can_select_zone": False}, "ssp": {}}
    session = _RoutedSession(
        _routes(
            **{
                "GET|/api/v1/client_product/42": [_FakeResponse(product)],
                "GET|/api/v1/ssp/parking_session/list": _sessions(
                    _past_session(None, _schedule(900, 1900))
                ),
            }
        )
    )
    provider = _provider(session)
    await provider.login({"username": "u", "password": "p"})
    monkeypatch.setattr(provider, "_now", lambda: _times()[0])

    permit = await provider.get_permit()
    await provider.start_reservation("ab-12-cd", *_times())

    assert permit.paid_hours[0] == PaidHoursBlock("2030-01-01T08:00:00Z", "2030-01-01T18:00:00Z")
    start_payload = session.calls_to("/parking_session/start")[0]["kwargs"]["json"]
    assert "machine_number" not in start_payload
    assert "zone_id" not in start_payload


async def test_get_permit_reports_minutes() -> None:
    session = _RoutedSession(_routes())
    provider = _provider(session)
    await provider.login({"username": "u", "password": "p"})

    permit = await provider.get_permit()

    assert permit.balances == [Balance(10, BALANCE_UNIT_MINUTE)]
    assert permit.paid_hours == []


async def test_get_permit_without_session_list_keeps_the_balance() -> None:
    session = _RoutedSession(
        _routes(
            **{
                "GET|/api/v1/ssp/parking_session/list": [
                    _FakeResponse({"message": "Something went wrong."}, status=400)
                ]
            }
        )
    )
    provider = _provider(session)
    await provider.login({"username": "u", "password": "p"})

    permit = await provider.get_permit()

    assert permit.balances == [Balance(10, BALANCE_UNIT_MINUTE)]
    assert permit.paid_hours == []


async def test_start_before_permit_validity_moves_to_validity_start() -> None:
    product = {**CLIENT_PRODUCT, "validity": {"started_at": "2030-01-01T12:00:00+00:00"}}
    session = _RoutedSession(_routes(**{"GET|/api/v1/client_product/42": [_FakeResponse(product)]}))
    provider = _provider(session)
    await provider.login({"username": "u", "password": "p"})

    start = datetime(2030, 1, 1, 10, tzinfo=UTC)
    await provider.start_reservation("ab-12-cd", start, start + timedelta(hours=4))

    payload = session.calls_to("/parking_session/start")[0]["kwargs"]["json"]
    assert payload["started_at"] == "Tue, 01 Jan 2030 12:00:00 GMT"


async def test_change_of_session_without_can_edit_is_rejected_before_patch() -> None:
    locked = {**STARTED_SESSION, "status": "ACTIVE", "can_edit": False}
    session = _RoutedSession(
        _routes(**{"GET|/api/v1/ssp/parking_session/list": [_FakeResponse({"data": [locked]})]})
    )
    provider = _provider(session)
    await provider.login({"username": "u", "password": "p"})

    with pytest.raises(ProviderError) as exc_info:
        await provider.end_reservation("9", datetime(2030, 1, 1, 10, 30, tzinfo=UTC))

    assert exc_info.value.error_code == ErrorCode.PROVIDER_REJECTED
    assert session.calls_to("/edit") == []


async def test_end_reservation_patches_editable_session() -> None:
    session = _RoutedSession(_routes())
    provider = _provider(session)
    await provider.login({"username": "u", "password": "p"})

    await provider.end_reservation("9", datetime(2030, 1, 1, 10, 30, tzinfo=UTC))

    patch = session.calls_to("/parking_session/9/edit")[0]["kwargs"]["json"]
    assert patch == {"new_ended_at": "2030-01-01T10:30:00+00:00"}


@pytest.mark.parametrize("response", [{"parking_session_id": 9}, {"code": 201}])
async def test_start_reservation_reads_back_a_session_missing_from_the_response(
    response: dict[str, Any],
) -> None:
    session = _RoutedSession(
        _routes(**{"POST|/api/v1/ssp/parking_session/start": [_FakeResponse(response)]})
    )
    provider = _provider(session)
    await provider.login({"username": "u", "password": "p"})

    reservation = await provider.start_reservation("ab-12-cd", *_times())

    assert reservation.id == "9"
    assert reservation.license_plate == "AB12CD"
    assert reservation.end_time == "2030-01-01T11:00:00Z"


async def test_end_reservation_without_session_in_response_keeps_the_read_session() -> None:
    session = _RoutedSession(
        _routes(**{"PATCH|/api/v1/ssp/parking_session/9/edit": [_FakeResponse({"code": 200})]})
    )
    provider = _provider(session)
    await provider.login({"username": "u", "password": "p"})

    reservation = await provider.end_reservation("9", datetime(2030, 1, 1, 10, 30, tzinfo=UTC))

    assert reservation.id == "9"
    assert reservation.license_plate == "AB12CD"
    assert reservation.end_time == "2030-01-01T10:30:00Z"


async def test_add_favorite_reads_back_a_favorite_missing_from_the_response() -> None:
    listed = {"favorite_vrns": [{"id": 17, "vrn": "AB12CD", "description": "Family"}]}
    session = _RoutedSession(
        _routes(
            **{
                "POST|/api/v1/ssp/favorite_vrn/add": [_FakeResponse({"code": 201, "id": 17})],
                "GET|/api/v1/ssp/favorite_vrn/list": [_FakeResponse(listed)],
            }
        )
    )
    provider = _provider(session)
    await provider.login({"username": "u", "password": "p"})

    favorite = await provider.add_favorite("ab-12-cd", "Family")

    assert (favorite.id, favorite.license_plate, favorite.name) == ("17", "AB12CD", "Family")


async def _start_at(provider: Provider, target: str | None) -> None:
    await provider.start_reservation("ab-12-cd", *_times(), reservation_target_id=target)


async def test_default_machine_is_the_only_listed_target() -> None:
    session = _RoutedSession(_routes())
    provider = _provider(session)
    await provider.login({"username": "u", "password": "p"})

    assert await provider.list_reservation_targets() == [ReservationTarget(id="1111", name="1111")]
    assert provider.info.reservation_target_selection == "free_input"


@pytest.mark.parametrize(
    ("start", "end", "expected_start", "expected_end"),
    [
        ("0900", "1900", "2030-01-01T08:00:00Z", "2030-01-01T18:00:00Z"),
        (900, 1900, "2030-01-01T08:00:00Z", "2030-01-01T18:00:00Z"),
        ("900", "1900", "2030-01-01T08:00:00Z", "2030-01-01T18:00:00Z"),
        (0, 100, "2029-12-31T23:00:00Z", "2030-01-01T00:00:00Z"),
        ("0", "100", "2029-12-31T23:00:00Z", "2030-01-01T00:00:00Z"),
        ("0000", "0100", "2029-12-31T23:00:00Z", "2030-01-01T00:00:00Z"),
        (1900, 0, "2030-01-01T18:00:00Z", "2030-01-01T23:00:00Z"),
        ("1900", "0", "2030-01-01T18:00:00Z", "2030-01-01T23:00:00Z"),
    ],
)
async def test_fetch_all_gives_the_default_target_the_permit_paid_hours(
    start: object,
    end: object,
    expected_start: str,
    expected_end: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = _RoutedSession(
        _routes(
            **{
                "GET|/api/v1/ssp/parking_session/list": _sessions(
                    _past_session(1111, _schedule(start, end))
                )
            }
        )
    )
    provider = _provider(session)
    await provider.login({"username": "u", "password": "p"})
    monkeypatch.setattr(provider, "_now", lambda: _times()[0])

    permit, reservations, _favorites, targets = await provider.fetch_all()

    assert len(permit.paid_hours) == 15
    assert permit.paid_hours[0] == PaidHoursBlock(expected_start, expected_end)
    assert reservations == []
    assert [target.id for target in targets] == ["1111"]
    assert targets[0].paid_hours == permit.paid_hours
    assert len(session.calls_to("/parking_session/list")) == 1


async def test_newest_session_with_a_schedule_at_the_machine_gives_the_paid_hours(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Newest first, as requested from the portal.
    items = (
        _past_session(2222, _schedule(900, 1200), parking_session_id=40),
        _past_session(1111, [], parking_session_id=30),
        _past_session(1111, _schedule(900, 2100), parking_session_id=20),
        _past_session(1111, _schedule(900, 0), parking_session_id=10),
    )
    session = _RoutedSession(_routes(**{"GET|/api/v1/ssp/parking_session/list": _sessions(*items)}))
    provider = _provider(session)
    await provider.login({"username": "u", "password": "p"})
    monkeypatch.setattr(provider, "_now", lambda: _times()[0])

    permit = await provider.get_permit()

    assert permit.paid_hours[0] == PaidHoursBlock("2030-01-01T08:00:00Z", "2030-01-01T20:00:00Z")


async def test_diagnostics_show_the_schedule_machine_and_summary_but_not_the_account(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    week = [*_schedule(900, 2100)[:6], []]
    session = _RoutedSession(
        _routes(
            **{
                "GET|/api/v1/ssp/parking_session/list": _sessions(
                    _past_session(2222, [], parking_session_id=12),
                    _past_session(1111, week, zone_description="Ma-za 09:00-21:00"),
                )
            }
        )
    )
    provider = _provider(session)
    await provider.login({"username": "meldcode-123", "password": "pin-9876"})
    monkeypatch.setattr(provider, "_now", lambda: _times()[0])

    permit, _reservations, _favorites, _targets = await provider.fetch_all()

    for detail in ("brief", "full"):
        text = json.dumps(provider.diagnostics(detail=detail))
        for private in ("meldcode-123", "pin-9876", "AB12CD", LOGIN_RESPONSE["token"]):
            assert private not in text
    # The full view keeps every session item, so the one used can be inspected.
    diagnostics = provider.diagnostics(detail="full")
    assert diagnostics["summary"]["paid_hours"] == {
        "1111": {
            "source": "session_machine",
            "paid_hours_blocks": len(permit.paid_hours),
            "sources_agree": None,
            "rdw": {"status": "not_found"},
            "sessions": {
                "sessions": 2,
                "at_machine": 1,
                "with_schedule": 1,
                "in_zone_with_schedule": 0,
                "source": "machine",
                "used_session": {"position": 1, "status": "COMPLETED"},
                "schedule": (
                    "days=[1, 1, 1, 1, 1, 1, 0] blocks=6 accepted=6 rejected=0 reasons={}"
                ),
            },
        }
    }
    responses = {entry["path"]: entry["response"] for entry in diagnostics["responses"]}
    _other, item = responses["/api/v1/ssp/parking_session/list"]["data"]
    assert item["time_frame_data"] == week
    assert item["zone_description"] == "Ma-za 09:00-21:00"
    assert item["status"] == "COMPLETED"
    assert item["machine_number"] == 1111
    assert item["vrn"] == "<str:6>"
    assert item["started_at"] == "<str:25>"
    product = responses["/api/v1/client_product/{id}"]
    assert product["ssp"] == {
        "favorite_machine_number": 1111,
        "main_account": {"time_balance": 600},
    }


@pytest.mark.parametrize("field", ["startTime", "endTime"])
@pytest.mark.parametrize(
    "value",
    [
        True,
        False,
        900.0,
        900.5,
        None,
        {},
        [],
        "",
        "09:00",
        "09000",
        "٠٩٠٠",
        "-900",
        -900,
        2400,
        "2360",
        "1260",
    ],
)
async def test_invalid_clock_values_do_not_create_paid_hours(field: str, value: object) -> None:
    block = {"startTime": 900, "endTime": 1900, field: value}
    session = _RoutedSession(
        _routes(
            **{
                "GET|/api/v1/ssp/parking_session/list": _sessions(
                    _past_session(1111, [[block] for _ in range(7)])
                )
            }
        )
    )
    provider = _provider(session)
    await provider.login({"username": "u", "password": "p"})

    permit = await provider.get_permit()

    assert permit.paid_hours == []


_PRIVATE = {"private-response-key": "secret-value"}


def _schedule_log(caplog: pytest.LogCaptureFixture) -> str:
    """Return the debug log without the sanitized diagnostics entries.

    Those follow the diagnostics rules (keys kept, values only below safe keys);
    the paid-hours lines must not reveal response keys or values at all.
    """
    return "\n".join(
        record.getMessage()
        for record in caplog.records
        if "diagnostics entry" not in record.getMessage()
    )


@pytest.mark.parametrize(
    ("items", "diagnostic"),
    [
        ((), "sessions=0 at_machine=0 with_schedule=0"),
        (
            (_past_session(2222, _schedule(900, 1900), **_PRIVATE),),
            "sessions=1 at_machine=0 with_schedule=0",
        ),
        ((_past_session(1111, None, **_PRIVATE),), "sessions=1 at_machine=1 with_schedule=0"),
        ((_past_session(1111, _PRIVATE),), "sessions=1 at_machine=1 with_schedule=0"),
        ((_past_session(1111, []),), "sessions=1 at_machine=1 with_schedule=0"),
        (
            (_past_session(1111, [[] for _ in range(7)]),),
            "days=[0, 0, 0, 0, 0, 0, 0] blocks=0 accepted=0 rejected=0",
        ),
        ((_past_session(1111, [_PRIVATE]),), "day:dict:expected_list"),
    ],
)
async def test_missing_or_empty_paid_hours_have_private_diagnostics(
    items: tuple[dict[str, Any], ...], diagnostic: str, caplog: pytest.LogCaptureFixture
) -> None:
    session = _RoutedSession(_routes(**{"GET|/api/v1/ssp/parking_session/list": _sessions(*items)}))
    provider = _provider(session)
    await provider.login({"username": "u", "password": "p"})

    with caplog.at_level(logging.DEBUG, logger="pycityvisitorparking"):
        permit = await provider.get_permit()

    assert permit.paid_hours == []
    log = _schedule_log(caplog)
    assert diagnostic in log
    assert "private-response-key" not in log
    assert "secret-value" not in log


async def test_partially_readable_schedule_keeps_valid_hours_without_logging_private_values(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    time_frame_data = [
        [
            {"startTime": 900, "endTime": 1900},
            {
                "startTime": "private-clock-value",
                "endTime": True,
                "private-response-key": "secret-value",
            },
            {"startTime": 900},
            "private-block-value",
        ]
        for _ in range(7)
    ]
    session = _RoutedSession(
        _routes(
            **{
                "GET|/api/v1/ssp/parking_session/list": _sessions(
                    _past_session(1111, time_frame_data)
                )
            }
        )
    )
    provider = _provider(session)
    await provider.login({"username": "u", "password": "p"})
    monkeypatch.setattr(provider, "_now", lambda: _times()[0])

    with caplog.at_level(logging.DEBUG, logger="pycityvisitorparking"):
        permit = await provider.get_permit()

    expected_start = datetime(2030, 1, 1, 8, tzinfo=UTC)
    expected_end = datetime(2030, 1, 1, 18, tzinfo=UTC)
    assert permit.paid_hours == [
        PaidHoursBlock(
            format_utc_timestamp(expected_start + timedelta(days=day)),
            format_utc_timestamp(expected_end + timedelta(days=day)),
        )
        for day in range(15)
    ]
    log = _schedule_log(caplog)
    assert "blocks=28 accepted=7 rejected=21" in log
    for reason in (
        "startTime:str:invalid_HHmm",
        "endTime:bool:invalid_HHmm",
        "endTime:NoneType:missing",
        "block:str:expected_object",
    ):
        assert reason in log
    for private in (
        "private-clock-value",
        "private-response-key",
        "secret-value",
        "private-block-value",
    ):
        assert private not in log


async def test_another_machine_target_has_its_own_paid_hours(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = _RoutedSession(
        _routes(
            **{
                "GET|/api/v1/ssp/parking_session/list": _sessions(
                    _past_session(1111, _schedule(900, 0)),
                    _past_session(2222, _schedule(900, 2100)),
                )
            }
        )
    )
    provider = _provider(session)
    await provider.login({"username": "u", "password": "p"})
    monkeypatch.setattr(provider, "_now", lambda: _times()[0])

    target = await provider.get_reservation_target(" 2222 ")

    assert target.id == "2222"
    assert len(target.paid_hours) == 15
    assert target.paid_hours[0] == PaidHoursBlock("2030-01-01T08:00:00Z", "2030-01-01T20:00:00Z")
    assert session.calls_to("/get_by_machine_number")[0]["kwargs"]["json"]["machine_number"] == 2222


async def test_machine_without_sessions_is_a_target_without_paid_hours() -> None:
    session = _RoutedSession(
        _routes(
            **{
                "GET|/api/v1/ssp/parking_session/list": _sessions(
                    _past_session(1111, _schedule(900, 0))
                )
            }
        )
    )
    provider = _provider(session)
    await provider.login({"username": "u", "password": "p"})

    target = await provider.get_reservation_target("3333")

    assert target == ReservationTarget(id="3333", name="3333", paid_hours=[])


async def test_requested_machine_without_sessions_uses_the_schedule_of_its_zone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    zone = "BV87 Zuid 7.1"
    session = _RoutedSession(
        _routes(
            **{
                "GET|/api/v1/ssp/parking_session/list": _sessions(
                    _past_session(4444, _schedule(800, 2300), zone_description="Other zone"),
                    _past_session(1111, _schedule(900, 1900), zone_description=zone),
                ),
                "POST|/get_by_machine_number": [
                    _FakeResponse({"zone": {"zone_id": 77, "zone_description": f" {zone} "}})
                ],
            }
        )
    )
    provider = _provider(session)
    await provider.login({"username": "u", "password": "p"})
    monkeypatch.setattr(provider, "_now", lambda: _times()[0])

    # "abc" is no machine number; "01111" is the listed default machine.
    for _ in range(2):
        *_, targets = await provider.fetch_all(reservation_target_ids=["2222", "abc", "01111"])

    assert [(target.id, target.description) for target in targets] == [
        ("1111", zone),
        ("2222", zone),
    ]
    assert targets[1].paid_hours[0] == PaidHoursBlock(
        "2030-01-01T08:00:00Z", "2030-01-01T18:00:00Z"
    )
    assert targets[1].paid_hours == targets[0].paid_hours
    # The zone of a machine is looked up once and the session list read once per refresh.
    assert len(session.calls_to("/get_by_machine_number")) == 1
    assert len(session.calls_to("/parking_session/list")) == 2
    summary = provider.diagnostics()["summary"]["paid_hours"]["2222"]
    sessions = summary["sessions"]
    assert (sessions["at_machine"], sessions["in_zone_with_schedule"], summary["source"]) == (
        0,
        1,
        "session_zone",
    )


def _open_data(machine: int, start: str = "900", end: str = "1900") -> dict[str, Any]:
    """Return RDW open data routes registering ``machine`` in a Monday-Saturday paid area."""
    days = ("MAANDAG", "DINSDAG", "WOENSDAG", "DONDERDAG", "VRIJDAG", "ZATERDAG")
    return {
        "GET|/resource/fk68-nf2y.json": [
            _FakeResponse(
                [
                    {
                        "sellingpointid": str(machine),
                        "areaid": "T14C",
                        "startdatesellingpoint": "20060404",
                        "enddatesellingpoint": "29991231",
                    }
                ]
            )
        ],
        "GET|/resource/qtex-qwd8.json": [
            _FakeResponse(
                [
                    {
                        "areaid": "T14C",
                        "regulationid": "BP14C",
                        "usageid": "BETAALDP",
                        "startdatearearegulation": "20050101000000",
                        "enddatearearegulation": "29991231235959",
                    }
                ]
            )
        ],
        "GET|/resource/yefi-qfiq.json": [
            _FakeResponse(
                [
                    {
                        "regulationid": "BP14C",
                        "regulationtype": "B",
                        "regulationdesc": "Basistarief TC4 ma-za 09-19",
                        "startdateregulation": "20050101",
                        "enddateregulation": "29991231",
                    }
                ]
            )
        ],
        "GET|/resource/ixf8-gtwq.json": [
            _FakeResponse(
                [
                    {
                        "regulationid": "BP14C",
                        "daytimeframe": day,
                        "starttimetimeframe": start,
                        "endtimetimeframe": end,
                        "farecalculationcode": "TC4",
                        "startdatetimeframe": "20250711000000",
                        "enddatetimeframe": "29991231235959",
                    }
                    for day in days
                ]
            )
        ],
        "GET|/resource/534e-5vdg.json": [
            _FakeResponse(
                [
                    {
                        "farecalculationcode": "TC4",
                        "amountfarepart": "0.06983333",
                        "startdatefarepart": "20260112",
                        "enddatefarepart": "29991231",
                    }
                ]
            )
        ],
    }


@pytest.mark.parametrize(
    ("session_start", "session_end", "agree"),
    [(900, 1900, True), (800, 2300, False)],
)
async def test_open_data_schedule_comes_before_the_session_schedule(
    monkeypatch: pytest.MonkeyPatch, session_start: int, session_end: int, agree: bool
) -> None:
    week = [*_schedule(session_start, session_end)[:6], []]
    session = _RoutedSession(
        _routes(
            **_open_data(1111),
            **{"GET|/api/v1/ssp/parking_session/list": _sessions(_past_session(1111, week))},
        )
    )
    provider = _provider(session)
    await provider.login({"username": "u", "password": "p"})
    monkeypatch.setattr(provider, "_now", lambda: _times()[0])

    permit, *_ = await provider.fetch_all()
    await provider.fetch_all()

    # 2030-01-01 is a Tuesday; 09:00-19:00 in Amsterdam is 08:00-18:00 UTC.
    assert permit.paid_hours[0] == PaidHoursBlock("2030-01-01T08:00:00Z", "2030-01-01T18:00:00Z")
    summary = provider.diagnostics()["summary"]["paid_hours"]["1111"]
    assert summary["source"] == "rdw"
    assert summary["sources_agree"] is agree
    assert summary["rdw"] == {
        "status": "ok",
        "area": "T14C",
        "regulations": ["Basistarief TC4 ma-za 09-19"],
        "schedule": [*[["0900-1900"]] * 6, []],
    }
    # The open data is asked once a day, without the portal's credentials.
    [call] = session.calls_to("/resource/fk68-nf2y.json")
    assert "Authorization" not in call["kwargs"]["headers"]
    assert "1111" in call["kwargs"]["params"]["$where"]


async def test_unavailable_open_data_falls_back_to_sessions_and_waits(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = _RoutedSession(
        _routes(
            **{
                "GET|/resource/fk68-nf2y.json": [_FakeResponse([], status=429)],
                "GET|/api/v1/ssp/parking_session/list": _sessions(
                    _past_session(1111, _schedule(900, 1900))
                ),
            }
        )
    )
    provider = _provider(session)
    await provider.login({"username": "u", "password": "p"})
    monkeypatch.setattr(provider, "_now", lambda: _times()[0])

    permit, *_ = await provider.fetch_all()
    await provider.fetch_all()

    assert permit.paid_hours[0] == PaidHoursBlock("2030-01-01T08:00:00Z", "2030-01-01T18:00:00Z")
    summary = provider.diagnostics()["summary"]["paid_hours"]["1111"]
    assert summary["source"] == "session_machine"
    assert summary["rdw"] == {"status": "unavailable", "error": "RateLimitError"}
    # No new attempt within the backoff.
    assert len(session.calls_to("/resource/fk68-nf2y.json")) == 1


async def test_unknown_machine_cannot_be_resolved_as_target() -> None:
    session = _RoutedSession(
        _routes(
            **{
                "POST|/get_by_machine_number": [
                    _FakeResponse({"message": "This parking machine does not exist."}, status=400)
                ]
            }
        )
    )
    provider = _provider(session)
    await provider.login({"username": "u", "password": "p"})

    with pytest.raises(ValidationError):
        await provider.get_reservation_target("9999")
    assert session.calls_to("/parking_session/list") == []


async def test_machines_of_open_sessions_are_listed_with_their_paid_hours(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    at_other_machine = {
        **STARTED_SESSION,
        "status": "ACTIVE",
        "machine_number": 2222,
        "time_frame_data": _schedule(900, 2100),
    }
    session = _RoutedSession(
        _routes(
            **{
                "GET|/api/v1/ssp/parking_session/list": _sessions(
                    at_other_machine, _past_session(1111, _schedule(900, 0))
                )
            }
        )
    )
    provider = _provider(session)
    await provider.login({"username": "u", "password": "p"})
    monkeypatch.setattr(provider, "_now", lambda: _times()[0])

    permit, reservations, _favorites, targets = await provider.fetch_all()

    assert [reservation.id for reservation in reservations] == ["9"]
    assert [target.id for target in targets] == ["1111", "2222"]
    assert targets[0].paid_hours == permit.paid_hours
    assert permit.paid_hours[0] == PaidHoursBlock("2030-01-01T08:00:00Z", "2030-01-01T23:00:00Z")
    assert targets[1].paid_hours[0] == PaidHoursBlock(
        "2030-01-01T08:00:00Z", "2030-01-01T20:00:00Z"
    )
    assert len(session.calls_to("/parking_session/list")) == 1


async def test_permit_without_zone_selection_has_no_targets_and_rejects_one() -> None:
    product = {"client_product_id": 42, "config": {"can_select_zone": False}, "ssp": {}}
    session = _RoutedSession(_routes(**{"GET|/api/v1/client_product/42": [_FakeResponse(product)]}))
    provider = _provider(session)
    await provider.login({"username": "u", "password": "p"})

    assert await provider.list_reservation_targets() == []
    with pytest.raises(ValidationError):
        await _start_at(provider, "2222")
    assert session.calls_to("/parking_session/start") == []


async def test_other_machine_target_resolves_zone_and_keeps_the_default() -> None:
    session = _RoutedSession(
        _routes(
            **{
                "POST|/get_by_machine_number": [
                    _FakeResponse({"zone": {"zone_id": 77, "zone_description": "Zone"}})
                ]
            }
        )
    )
    provider = _provider(session)
    await provider.login({"username": "u", "password": "p"})

    await _start_at(provider, " 2222 ")

    zone_lookup = session.calls_to("/get_by_machine_number")[0]["kwargs"]["json"]
    assert zone_lookup == {"client_product_id": 42, "machine_number": 2222}
    start_payload = session.calls_to("/parking_session/start")[0]["kwargs"]["json"]
    assert start_payload["machine_number"] == 2222
    assert start_payload["zone_id"] == 77
    assert start_payload["is_new_favorite_machine_number"] is False


async def test_default_machine_as_target_needs_no_zone_lookup() -> None:
    session = _RoutedSession(_routes())
    provider = _provider(session)
    await provider.login({"username": "u", "password": "p"})

    await _start_at(provider, "1111")

    payload = session.calls_to("/parking_session/start")[0]["kwargs"]["json"]
    assert payload["machine_number"] == 1111
    assert "is_new_favorite_machine_number" not in payload


def test_reservation_maps_its_machine_to_the_target() -> None:
    provider = _provider(_RoutedSession({}))

    reservation = provider._map_reservation({**STARTED_SESSION, "machine_number": 2222})

    assert reservation.reservation_target_id == "2222"


@pytest.mark.parametrize(
    "message",
    [
        "This parking machine does not exist.",
        "The chosen parking machine is not within the allowed zones.",
    ],
)
async def test_unknown_machine_target_is_validation_error(message: str) -> None:
    session = _RoutedSession(
        _routes(
            **{"POST|/get_by_machine_number": [_FakeResponse({"message": message}, status=400)]}
        )
    )
    provider = _provider(session)
    await provider.login({"username": "u", "password": "p"})

    with pytest.raises(ValidationError):
        await _start_at(provider, "9999")
    assert session.calls_to("/parking_session/start") == []


@pytest.mark.parametrize("value", ["abc", "0", "-5", "12.5", "١٢"])
async def test_malformed_machine_target_is_rejected_before_any_request(value: str) -> None:
    session = _RoutedSession(_routes())
    provider = _provider(session)
    await provider.login({"username": "u", "password": "p"})
    calls_after_login = len(session.calls)

    with pytest.raises(ValidationError):
        await _start_at(provider, value)

    assert len(session.calls) == calls_after_login


async def test_other_provider_error_for_machine_lookup_is_not_masked() -> None:
    session = _RoutedSession(
        _routes(
            **{
                "POST|/get_by_machine_number": [
                    _FakeResponse({"message": "Something went wrong."}, status=400)
                ]
            }
        )
    )
    provider = _provider(session)
    await provider.login({"username": "u", "password": "p"})

    with pytest.raises(ProviderError) as exc_info:
        await _start_at(provider, "2222")

    assert not isinstance(exc_info.value, ValidationError)
    assert exc_info.value.error_code == ErrorCode.PROVIDER_REJECTED


async def test_unavailable_parking_register_is_service_unavailable() -> None:
    session = _RoutedSession(
        _routes(
            **{
                "POST|/get_by_machine_number": [
                    _FakeResponse({"message": "NPR is unavailable."}, status=400)
                ]
            }
        )
    )
    provider = _provider(session)
    await provider.login({"username": "u", "password": "p"})

    with pytest.raises(ServiceUnavailableError) as exc_info:
        await _start_at(provider, "2222")

    assert exc_info.value.error_code == ErrorCode.SERVICE_UNAVAILABLE


async def test_expired_token_reauthenticates_once() -> None:
    session = _RoutedSession(
        _routes(
            **{
                "GET|/api/v1/client_product/42": [
                    _FakeResponse({}, status=401),
                    _FakeResponse(CLIENT_PRODUCT),
                ],
            }
        )
    )
    provider = _provider(session)
    await provider.login({"username": "u", "password": "p"})

    await provider.get_permit()

    assert len(session.calls_to("/login_check")) == 2


async def test_persistent_unauthorized_response_raises_auth_error() -> None:
    session = _RoutedSession(
        _routes(**{"GET|/api/v1/client_product/42": [_FakeResponse({}, status=401)]})
    )
    provider = _provider(session)
    await provider.login({"username": "u", "password": "p"})

    with pytest.raises(AuthError):
        await provider.get_permit()

    assert len(session.calls_to("/login_check")) == 2


async def test_unsupported_updates_carry_not_supported_code() -> None:
    provider = _provider(_RoutedSession({}))

    with pytest.raises(ProviderError) as exc_info:
        await provider.update_favorite("1", name="x")

    assert exc_info.value.error_code == ErrorCode.NOT_SUPPORTED
