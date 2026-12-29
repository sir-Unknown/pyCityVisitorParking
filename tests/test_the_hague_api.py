from __future__ import annotations

import json
import logging
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from typing import Any

import aiohttp
import pytest

from pycityvisitorparking.exceptions import AuthError, NetworkError, ProviderError, ValidationError
from pycityvisitorparking.models import Balance, Favorite, PaidHoursBlock
from pycityvisitorparking.provider.loader import ProviderManifest
from pycityvisitorparking.provider.rdw import (
    AREA_REGULATIONS,
    FARE_PARTS,
    REGULATIONS,
    TIME_FRAMES,
)
from pycityvisitorparking.provider.the_hague.api import Provider
from pycityvisitorparking.provider.the_hague.const import (
    MUNICIPAL_ZONES_URL,
    PERMIT_MEDIA_TYPE_HEADER,
)
from pycityvisitorparking.provider.the_hague.zones import combined_name


class _DummySession:
    def request(self, *args, **kwargs):
        raise RuntimeError("Session should not be used in these tests.")


class _FakeResponse:
    def __init__(
        self,
        payload: Any,
        *,
        status: int = 200,
        text_data: str = "",
        json_error: Exception | None = None,
    ) -> None:
        self.status = status
        self._payload = payload
        self._text_data = text_data
        self._json_error = json_error
        self.headers: dict[str, str] = {}

    async def json(self) -> Any:
        if self._json_error is not None:
            raise self._json_error
        return self._payload

    async def text(self) -> str:
        return self._text_data


class _FakeRequestContext:
    def __init__(self, response: _FakeResponse) -> None:
        self._response = response

    async def __aenter__(self) -> _FakeResponse:
        return self._response

    async def __aexit__(self, exc_type, exc, tb) -> bool:
        return False


class _SequenceSession:
    def __init__(self, responses: list[object]) -> None:
        self._responses = responses
        self.calls: list[dict[str, Any]] = []
        self._index = 0

    def request(self, method: str, url: str, **kwargs: Any) -> _FakeRequestContext:
        self.calls.append({"method": method, "url": url, "kwargs": kwargs})
        response = self._responses[self._index]
        self._index += 1
        if isinstance(response, Exception):
            raise response
        assert isinstance(response, _FakeResponse)
        return _FakeRequestContext(response)


def _provider() -> Provider:
    return Provider(
        _DummySession(),  # type: ignore[arg-type]
        ProviderManifest(
            id="the_hague",
            name="The Hague",
            favorite_update_fields=("license_plate", "name"),
            reservation_update_fields=("end_time",),
            balance_units=("MINUTE",),
        ),
        base_url="https://example",
    )


# Before the reservation times used in these tests.
NOW = datetime(2024, 1, 1, 9, 0, 30, tzinfo=UTC)


def _provider_with_session(session: object) -> Provider:
    provider = Provider(
        session,  # type: ignore[arg-type]
        ProviderManifest(
            id="the_hague",
            name="The Hague",
            favorite_update_fields=("license_plate", "name"),
            reservation_update_fields=("end_time",),
            balance_units=("MINUTE",),
        ),
        base_url="https://example",
    )
    provider._logged_in = True
    provider._now = lambda: NOW
    return provider


def test_build_headers_includes_permit_media_type() -> None:
    provider = _provider()
    provider._permit_media_type_id = "ABC"
    headers = provider._build_headers()
    assert headers[PERMIT_MEDIA_TYPE_HEADER] == "ABC"


@pytest.mark.asyncio
async def test_error_message_from_response_uses_description() -> None:
    provider = _provider()
    response = _FakeResponse({"description": "pv76"})
    message = await provider._error_message_from_response(response)  # type: ignore[arg-type]
    assert message == "Provider error pv76: No paid parking at this time"


@pytest.mark.asyncio
async def test_login_429_raises_auth_error() -> None:
    session = _SequenceSession([_FakeResponse(None, status=429, text_data="")])
    provider = Provider(
        session,  # type: ignore[arg-type]
        ProviderManifest(
            id="the_hague",
            name="The Hague",
            favorite_update_fields=("license_plate", "name"),
            reservation_update_fields=("end_time",),
            balance_units=("MINUTE",),
        ),
        base_url="https://example",
    )
    with pytest.raises(AuthError):
        await provider.login(username="wrong", password="creds")


async def _refused_login(
    caplog: pytest.LogCaptureFixture,
    body: str,
    *,
    username: str = "secretuser",
    password: str = "Hunter",
    headers: dict[str, str] | None = None,
) -> tuple[AuthError, str]:
    """Return the error and the debug log of a login refused with a 429."""
    response = _FakeResponse(None, status=429, text_data=body)
    response.headers = headers or {}
    provider = _provider_with_session(_SequenceSession([response]))
    with caplog.at_level(logging.DEBUG), pytest.raises(AuthError) as err:
        await provider.login(username=username, password=password)
    return err.value, caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("body", "code"),
    [
        ('{"description": "PV0111"}', "pv111"),
        ('{"description": "pv200"}', "pv200"),
        # Matches the general code format, but may be an account number.
        ('{"description": "123456"}', "unknown"),
        ('{"description": 12}', "none"),
        ('["pv111"]', "none"),
        ("<html>Too Many Requests</html>", "none"),
        ("", "none"),
    ],
)
async def test_login_429_error_names_the_api_code(
    caplog: pytest.LogCaptureFixture, body: str, code: str
) -> None:
    """The code reaches the error only when it is one of the API's own codes."""
    error, _log = await _refused_login(caplog, body)

    assert str(error) == f"Authentication failed (status 429, code {code}, retry-after none)."
    assert error.detail == "Authentication failed."


@pytest.mark.asyncio
@pytest.mark.parametrize("as_json", [True, False])
async def test_login_429_never_logs_the_text_of_the_answer(
    caplog: pytest.LogCaptureFixture, as_json: bool
) -> None:
    """Known phrases tell the causes apart; everything else may be personal."""
    password = 'my"secret'
    text = f"Rate limit is exceeded for Jansen, plate AB-12-CD, {password}"
    body = json.dumps({"message": text, "password": password}) if as_json else text
    error, log = await _refused_login(
        caplog, body, password=password, headers={"Retry-After": "60"}
    )

    assert "retry-after 60" in str(error)
    assert "'rate limit'" in log
    assert ("'message': '<str:" in log) is as_json
    for personal in ("jansen", "ab-12", "secret"):
        assert personal not in log.lower()
        assert personal not in str(error).lower()


@pytest.mark.asyncio
async def test_login_429_with_unreadable_body_is_still_an_auth_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A connection lost while reading the body must not repeat the login."""
    response = _FakeResponse(None, status=429)

    async def _broken_text() -> str:
        raise aiohttp.ClientPayloadError("cut off")

    monkeypatch.setattr(response, "text", _broken_text)
    session = _SequenceSession([response])
    with pytest.raises(AuthError):
        await _provider_with_session(session).login(username="user", password="pass")
    assert len(session.calls) == 1


@pytest.mark.asyncio
async def test_request_with_reauth_retries_on_auth_error(monkeypatch: pytest.MonkeyPatch) -> None:
    provider = _provider()
    provider._credentials = {"username": "user", "password": "pass"}
    calls = {"count": 0, "reauth": 0}

    async def _fake_request(*_args, **_kwargs):
        if calls["count"] == 0:
            calls["count"] += 1
            raise AuthError("Authentication failed.")
        return {"ok": True}

    async def _fake_reauth() -> None:
        calls["reauth"] += 1

    monkeypatch.setattr(provider, "_request", _fake_request)
    monkeypatch.setattr(provider, "_reauthenticate", _fake_reauth)

    result = await provider._request_with_reauth(
        "GET",
        "/endpoint",
        expect_json=True,
        json=None,
        auth=None,
        allow_reauth=True,
    )
    assert result == {"ok": True}
    assert calls["reauth"] == 1


def test_normalize_permit_media_type_id_rejects_invalid() -> None:
    provider = _provider()
    with pytest.raises(ValidationError):
        provider._normalize_permit_media_type_id(True)
    with pytest.raises(ValidationError):
        provider._normalize_permit_media_type_id(" ")


def test_map_paid_hours_rejects_invalid_type() -> None:
    provider = _provider()
    with pytest.raises(ProviderError):
        provider._map_paid_hours("invalid")  # type: ignore[arg-type]


def test_map_paid_hours_logs_only_when_fallback_zone_is_used(
    caplog: pytest.LogCaptureFixture,
) -> None:
    provider = _provider()
    zone = {"start_time": "2024-01-02T09:00:00+01:00", "end_time": "2024-01-02T18:00:00+01:00"}
    entry = {"is_free": False, **zone}

    with caplog.at_level(logging.DEBUG, logger="pycityvisitorparking.provider"):
        provider._map_paid_hours([entry], fallback_zone=zone)
        assert "fallback zone" not in caplog.text
        blocks = provider._map_paid_hours(None, fallback_zone=zone)
        assert [(b.start_time, b.end_time) for b in blocks] == [
            ("2024-01-02T08:00:00Z", "2024-01-02T17:00:00Z")
        ]
    records = [r for r in caplog.records if "fallback zone" in r.getMessage()]
    assert len(records) == 1
    message = records[0].getMessage()
    assert "raw_type=NoneType" in message
    assert "raw_count=0" in message
    assert "2024-01-02T08:00:00Z" in message
    assert "2024-01-02T17:00:00Z" in message


@pytest.mark.asyncio
async def test_update_favorite_native_requires_fields() -> None:
    provider = _provider()
    with pytest.raises(ValidationError):
        await provider._update_favorite_native("fav")


@pytest.mark.asyncio
async def test_update_favorite_native_requires_id() -> None:
    provider = _provider()
    with pytest.raises(ValidationError):
        await provider._update_favorite_native("", name="Car")


@pytest.mark.asyncio
async def test_update_favorite_native_uses_existing(monkeypatch: pytest.MonkeyPatch) -> None:
    provider = _provider()

    async def _fake_list_favorites() -> list[Favorite]:
        return [Favorite(id="fav", name="Car", license_plate="AB12CD")]

    captured: dict[str, Any] = {}

    async def _fake_request_json(
        method: str,
        path: str,
        *,
        json: Any | None = None,
        allow_reauth: bool,
    ) -> Any:
        captured["json"] = json
        return {"id": "fav", "license_plate": "AB12CD", "name": "Car"}

    monkeypatch.setattr(provider, "list_favorites", _fake_list_favorites)
    monkeypatch.setattr(provider, "_request_json", _fake_request_json)

    favorite = await provider._update_favorite_native("fav", name="Car")
    assert favorite.license_plate == "AB12CD"
    assert captured["json"]["license_plate"] == "AB12CD"


@pytest.mark.asyncio
async def test_start_reservation_rejects_invalid_plate() -> None:
    provider = _provider()
    start = datetime.now(tz=UTC)
    end = start + timedelta(minutes=10)
    with pytest.raises(ValidationError):
        await provider.start_reservation("!!!", start_time=start, end_time=end)


@pytest.mark.asyncio
async def test_update_reservation_requires_end_time() -> None:
    provider = _provider()
    with pytest.raises(ValidationError):
        await provider.update_reservation("res", end_time=None)


@pytest.mark.asyncio
async def test_update_reservation_rejects_start_time_update() -> None:
    provider = _provider()
    with pytest.raises(ValidationError):
        await provider.update_reservation(
            "res",
            start_time=datetime.now(tz=UTC),
            end_time=datetime.now(tz=UTC) + timedelta(minutes=5),
        )


@pytest.mark.asyncio
async def test_end_reservation_requires_id() -> None:
    provider = _provider()
    with pytest.raises(ValidationError):
        await provider.end_reservation("", end_time=datetime.now(tz=UTC))


@pytest.mark.asyncio
async def test_end_reservation_requires_existing(monkeypatch: pytest.MonkeyPatch) -> None:
    provider = _provider()

    async def _fake_list_reservations() -> list:
        return []

    called = {"request": False}

    async def _fake_request_text(*_args, **_kwargs) -> str:
        called["request"] = True
        return ""

    monkeypatch.setattr(provider, "list_reservations", _fake_list_reservations)
    monkeypatch.setattr(provider, "_request_text", _fake_request_text)
    with pytest.raises(ValidationError):
        await provider.end_reservation("missing", end_time=datetime.now(tz=UTC))
    assert called["request"] is False


def test_error_message_for_invalid_code() -> None:
    provider = _provider()
    assert provider._error_message_for_code("###") is None


@pytest.mark.asyncio
async def test_get_permit_requests_account_endpoint() -> None:
    session = _SequenceSession(
        [
            _FakeResponse(
                {
                    "id": 9,
                    "debit_minutes": 42,
                    "zone_validity": [
                        {
                            "is_free": False,
                            "start_time": "2024-01-02T09:00:00+01:00",
                            "end_time": "2024-01-02T18:00:00+01:00",
                        }
                    ],
                }
            )
        ]
    )
    provider = _provider_with_session(session)
    permit = await provider.get_permit()

    assert permit.id == "9"
    assert permit.balances == [Balance(42, "MINUTE")]
    assert permit.paid_hours[0].start_time == "2024-01-02T08:00:00Z"
    assert session.calls[0]["url"].endswith("/api/account/0")


@pytest.mark.asyncio
async def test_diagnostics_show_paid_hours_and_balance_but_not_the_account() -> None:
    account = {
        "id": 9,
        "debit_minutes": 42,
        "email": "user@example.com",
        "zone_validity": [
            {
                "is_free": False,
                "start_time": "2024-01-02T09:00:00+01:00",
                "end_time": "2024-01-02T18:00:00+01:00",
            }
        ],
    }
    provider = _provider_with_session(_SequenceSession([_FakeResponse(account)]))

    await provider.get_permit()

    [entry] = provider.diagnostics()["responses"]
    assert entry["path"] == "/api/account/{id}"
    assert entry["response"] == {
        "id": "<int>",
        "debit_minutes": 42,
        "email": "<str:16>",
        "zone_validity": account["zone_validity"],
    }


@pytest.mark.asyncio
async def test_start_reservation_posts_normalized_payload() -> None:
    session = _SequenceSession(
        [
            _FakeResponse(
                {
                    "id": "abc",
                    "name": "AB12CD",
                    "license_plate": "AB12CD",
                    "start_time": "2024-01-01T10:00:00Z",
                    "end_time": "2024-01-01T11:00:00Z",
                }
            )
        ]
    )
    provider = _provider_with_session(session)
    reservation = await provider.start_reservation(
        "ab-12 cd",
        start_time=datetime(2024, 1, 1, 10, 0, tzinfo=UTC),
        end_time=datetime(2024, 1, 1, 11, 0, tzinfo=UTC),
    )

    payload = session.calls[0]["kwargs"]["json"]
    assert payload["license_plate"] == "AB12CD"
    assert payload["name"] == "AB12CD"
    assert reservation.license_plate == "AB12CD"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("start", "sent_start"),
    [
        (NOW - timedelta(minutes=5), "2024-01-01T09:00:30Z"),
        (NOW + timedelta(minutes=10), "2024-01-01T09:10:30Z"),
    ],
    ids=["past", "later"],
)
async def test_start_reservation_start_now_uses_the_current_time(
    start: datetime, sent_start: str
) -> None:
    """D1: a start in the past is sent as the current time; a later one unchanged."""
    session = _SequenceSession(
        [
            _FakeResponse(
                {
                    "id": "abc",
                    "name": "AB12CD",
                    "license_plate": "AB12CD",
                    "start_time": sent_start,
                    "end_time": "2024-01-01T11:00:00Z",
                }
            )
        ]
    )
    provider = _provider_with_session(session)
    await provider.start_reservation(
        "AB12CD", start_time=start, end_time=datetime(2024, 1, 1, 11, 0, tzinfo=UTC)
    )
    assert session.calls[0]["kwargs"]["json"]["start_time"] == sent_start


@pytest.mark.asyncio
async def test_remove_favorite_sends_delete() -> None:
    session = _SequenceSession(
        [
            _FakeResponse([{"id": "fav-1", "name": "Car", "license_plate": "AB12CD"}]),
            _FakeResponse({}, text_data="ok"),
        ]
    )
    provider = _provider_with_session(session)
    await provider.remove_favorite("fav-1")

    assert [call["method"] for call in session.calls] == ["GET", "DELETE"]
    assert session.calls[1]["url"].endswith("/api/favorite/fav-1")


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["remove", "update"])
async def test_unknown_favorite_changes_nothing(action: str) -> None:
    session = _SequenceSession(
        [
            _FakeResponse([{"id": "fav-1", "name": "Car", "license_plate": "AB12CD"}]),
            _FakeResponse({"id": "x", "name": "New", "license_plate": "AB12CE"}, text_data="ok"),
        ]
    )
    provider = _provider_with_session(session)

    with pytest.raises(ValidationError, match="favorite_id was not found"):
        if action == "remove":
            await provider.remove_favorite("missing")
        else:
            await provider.update_favorite("missing", license_plate="AB12CE", name="New")

    assert [call["method"] for call in session.calls] == ["GET"]


@pytest.mark.asyncio
async def test_request_handles_provider_error_message() -> None:
    session = _SequenceSession([_FakeResponse({"description": "pv76"}, status=400)])
    provider = _provider_with_session(session)
    with pytest.raises(ProviderError, match="pv76"):
        await provider._request("GET", "https://example/api/account/0", expect_json=True)


@pytest.mark.asyncio
async def test_request_invalid_json_raises_provider_error() -> None:
    session = _SequenceSession([_FakeResponse({}, json_error=ValueError("bad"))])
    provider = _provider_with_session(session)
    with pytest.raises(ProviderError, match="valid JSON"):
        await provider._request("GET", "https://example/api/account/0", expect_json=True)


@pytest.mark.asyncio
async def test_request_network_error_raises_network_error() -> None:
    session = _SequenceSession([aiohttp.ClientError("boom")])
    provider = _provider_with_session(session)
    with pytest.raises(NetworkError):
        await provider._request("GET", "https://example/api/account/0", expect_json=True)


@pytest.mark.asyncio
async def test_request_json_requires_authentication() -> None:
    session = _SequenceSession([])
    provider = Provider(
        session,  # type: ignore[arg-type]
        ProviderManifest(
            id="the_hague",
            name="The Hague",
            favorite_update_fields=("license_plate", "name"),
            reservation_update_fields=("end_time",),
            balance_units=("MINUTE",),
        ),
        base_url="https://example",
    )
    with pytest.raises(AuthError):
        await provider._request_json("GET", "/account/0", allow_reauth=True)


class _RoutingSession:
    """Answer each request by the end of its URL; records every request."""

    def __init__(self, routes: dict[str, Any]) -> None:
        self.routes = routes
        self.calls: list[dict[str, Any]] = []

    def request(self, method: str, url: str, **kwargs: Any) -> _FakeRequestContext:
        self.calls.append({"method": method, "url": url, "kwargs": kwargs})
        for suffix, payload in self.routes.items():
            if url.endswith(suffix):
                return _FakeRequestContext(_FakeResponse(payload))
        raise AssertionError(f"unexpected request {method} {url}")


_MUNICIPAL = "municipal"


class _OpenData:
    """Public open data by dataset; the municipality's permit areas as ``municipal``."""

    def __init__(self, rows: dict[str, list[dict[str, Any]]]) -> None:
        self.rows = rows
        self.queries: list[tuple[str, Mapping[str, str]]] = []
        self.failing: set[str] = set()

    async def __call__(self, url: str, params: Mapping[str, str]) -> Any:
        if url == MUNICIPAL_ZONES_URL:
            dataset = _MUNICIPAL
        else:
            dataset = url.rsplit("/", 1)[1].removesuffix(".json")
        self.queries.append((dataset, params))
        if dataset in self.failing:
            raise NetworkError("Network request failed.")
        return self.rows.get(dataset, [])


def _rdw_frames(regulation: str, days: tuple[str, ...], start: str, end: str):
    return [
        {
            "regulationid": regulation,
            "daytimeframe": day,
            "starttimetimeframe": start,
            "endtimetimeframe": end,
            "farecalculationcode": "F275",
            "startdatetimeframe": "20150916000000",
            "enddatetimeframe": "29991231235959",
        }
        for day in days
    ]


def _rdw_rows(links: tuple[tuple[str, str], ...]) -> dict[str, list[dict[str, Any]]]:
    return {
        AREA_REGULATIONS: [
            {
                "areaid": area,
                "regulationid": regulation,
                "usageid": "BETAALDP",
                "startdatearearegulation": "20150916140051",
                "enddatearearegulation": "29991231235959",
            }
            for area, regulation in links
        ],
        REGULATIONS: [
            {
                "regulationid": regulation,
                "regulationtype": "B",
                "regulationdesc": description,
                "startdateregulation": "20150101",
                "enddateregulation": "29991231",
            }
            for regulation, description in (
                ("R08", "ma/vr 9/17 2,75"),
                ("R08A", "ma/vr 9/24 2,75"),
                ("R10", "ma/vr 9/24 za 9/17 2,75"),
                ("R14", "ma/vr 9/17 max 120 min 2,75"),
                ("R64", "ma/za 10/17 max 180 min 2,70"),
                ("R99", "ma/zo 0/24 2,75"),
            )
        ],
        TIME_FRAMES: [
            *_rdw_frames("R08", _WEEKDAYS_NL, "900", "1700"),
            *_rdw_frames("R08A", _WEEKDAYS_NL, "900", "2400"),
            *_rdw_frames("R10", _WEEKDAYS_NL, "900", "2400"),
            *_rdw_frames("R10", ("ZATERDAG",), "900", "1700"),
            *_rdw_frames("R14", _WEEKDAYS_NL, "900", "1700"),
            *_rdw_frames("R64", (*_WEEKDAYS_NL, "ZATERDAG"), "1000", "1700"),
            *_rdw_frames("R99", (*_WEEKDAYS_NL, "ZATERDAG", "ZONDAG"), "0", "2400"),
        ],
        FARE_PARTS: [
            {
                "farecalculationcode": "F275",
                "amountfarepart": "0.04583333",
                "startdatefarepart": "20150101",
                "enddatefarepart": "29991231",
            }
        ],
    }


_WEEKDAYS_NL = ("MAANDAG", "DINSDAG", "WOENSDAG", "DONDERDAG", "VRIJDAG")
# Zone 10 as published: RDW has paid parking areas T10B and T10D for paying
# parkers that are no permit areas, and an area T100 of another zone.
_ZONE_ROWS: dict[str, list[dict[str, Any]]] = {
    **_rdw_rows(
        (
            ("T10", "R08"),
            ("T10A", "R10"),
            ("T10B", "R14"),
            ("T10C", "R10"),
            ("T10D", "R64"),
            ("T10E", "R08A"),
            ("T100", "R99"),
        )
    ),
    _MUNICIPAL: [
        {"code": "10", "naam": "Benoordenhout"},
        {"code": "10E", "naam": "Benoordenhout - Zuid"},
        {"code": "10A", "naam": "Benoordenhout - van Hoytemastraat"},
        {"code": "10A", "naam": "Benoordenhout - van Hoytemastraat"},
        {"code": "10C", "naam": "Benoordenhout - Weissenbruchstraat"},
        # A permit area without a paid parking area is left out.
        {"code": "10F", "naam": "Benoordenhout - Nieuw"},
        {"code": "100", "naam": "Elders"},
    ],
}

_ZONE_ACCOUNT = {
    "id": 9,
    "debit_minutes": 42,
    "zone": {
        "id": "10",
        "name": "Benoordenhout - Zone 10",
        "start_time": "2024-01-01T09:00:00+01:00",
        "end_time": "2024-01-02T00:00:00+01:00",
    },
}


def _zone_provider(
    routes: dict[str, Any] | None = None,
) -> tuple[Provider, _RoutingSession, _OpenData]:
    session = _RoutingSession(routes or {"/api/account/0": _ZONE_ACCOUNT})
    provider = Provider(
        session,  # type: ignore[arg-type]
        ProviderManifest(
            id="the_hague",
            name="The Hague",
            favorite_update_fields=("license_plate", "name"),
            reservation_update_fields=("end_time",),
            balance_units=("MINUTE",),
            reservation_target_selection="list",
            reservation_target_paid_hours_only=True,
        ),
        base_url="https://example",
    )
    provider._logged_in = True
    provider._now = lambda: NOW
    open_data = _OpenData(_ZONE_ROWS)
    provider._zone_names.fetch_json = open_data
    provider._rdw.fetch_json = open_data
    return provider, session, open_data


@pytest.mark.asyncio
async def test_reservation_targets_are_the_zone_then_its_named_parts() -> None:
    provider, _session, open_data = _zone_provider()

    permit = await provider.get_permit()
    targets = await provider.list_reservation_targets()

    # The municipality's permit areas with their names; parts with the same paid
    # hours are one target. T10B and T10D are no permit areas.
    assert [(t.id, t.name) for t in targets] == [
        ("10", "Benoordenhout - Zone 10"),
        ("T10", "Benoordenhout"),
        ("T10A+T10C", "Benoordenhout - van Hoytemastraat, Weissenbruchstraat"),
        ("T10E", "Benoordenhout - Zuid"),
    ]
    # The whole zone keeps the API's wide window, also the permit's paid hours.
    assert (
        targets[0].paid_hours
        == permit.paid_hours
        == [PaidHoursBlock("2024-01-01T08:00:00Z", "2024-01-01T23:00:00Z")]
    )
    # Monday 1 January 2024 and the 14 days after it, in UTC.
    t10, t10a_c = targets[1].paid_hours, targets[2].paid_hours
    assert t10[0] == PaidHoursBlock("2024-01-01T08:00:00Z", "2024-01-01T16:00:00Z")
    assert len(t10) == 11
    assert PaidHoursBlock("2024-01-06T08:00:00Z", "2024-01-06T16:00:00Z") in t10a_c
    assert len(t10a_c) == 13
    # Asked for zone 10 only: the municipality's codes and The Hague's RDW areas.
    queries = dict(open_data.queries)
    assert queries[_MUNICIPAL]["where"] == 'startswith(code,"10")'
    assert queries[AREA_REGULATIONS]["$where"] == (
        "areamanagerid='518' AND areaid like 'T10%' AND usageid='BETAALDP'"
    )
    assert provider.diagnostics()["summary"]["parking_zones"] == {
        "zone": "10",
        "names": "ok",
        "paid_hours": "ok",
        "parts_without_paid_hours": 1,
        "targets": 3,
    }


@pytest.mark.asyncio
async def test_fetch_all_reads_the_account_once_and_open_data_once_a_day() -> None:
    provider, session, open_data = _zone_provider(
        {"/api/account/0": _ZONE_ACCOUNT, "/api/reservation": [], "/api/favorite": []}
    )

    permit, reservations, favorites, targets = await provider.fetch_all()
    await provider.fetch_all()

    account_calls = [call for call in session.calls if call["url"].endswith("/account/0")]
    assert len(account_calls) == 2
    assert (permit.id, reservations, favorites) == ("9", [], [])
    assert [target.id for target in targets] == ["10", "T10", "T10A+T10C", "T10E"]
    # One municipal request and four RDW requests a day.
    assert len(open_data.queries) == 5


@pytest.mark.parametrize(
    ("failing", "statuses"),
    [
        (_MUNICIPAL, {"names": "unavailable", "paid_hours": "ok"}),
        (AREA_REGULATIONS, {"names": "ok", "paid_hours": "unavailable"}),
    ],
)
@pytest.mark.asyncio
async def test_without_either_open_data_source_only_the_zone_is_a_target(
    failing: str, statuses: dict[str, str]
) -> None:
    provider, _session, open_data = _zone_provider()
    open_data.failing.add(failing)

    targets = await provider.list_reservation_targets()
    asked = len(open_data.queries)
    await provider.list_reservation_targets()

    assert [target.id for target in targets] == ["10"]
    # The failed source is not asked again before the backoff ends.
    assert [dataset for dataset, _ in open_data.queries[asked:]].count(failing) == 0
    assert provider.diagnostics()["summary"]["parking_zones"] == {
        "zone": "10",
        **statuses,
        ("names_error" if failing == _MUNICIPAL else "paid_hours_error"): "NetworkError",
        "parts_without_paid_hours": 0,
        "targets": 0,
    }


@pytest.mark.asyncio
async def test_account_without_zone_has_no_targets() -> None:
    provider, _session, open_data = _zone_provider({"/api/account/0": {"id": 9}})

    assert await provider.list_reservation_targets() == []
    assert open_data.queries == []


@pytest.mark.parametrize("target_id", ["T10A+T10C", "T10E"])
@pytest.mark.asyncio
async def test_start_reservation_validates_the_target_but_does_not_send_it(
    target_id: str,
) -> None:
    reservation = {
        "id": "abc",
        "name": "AB12CD",
        "license_plate": "AB12CD",
        "start_time": "2024-01-01T10:00:00Z",
        "end_time": "2024-01-01T11:00:00Z",
    }
    provider, session, _open_data = _zone_provider(
        {"/api/account/0": _ZONE_ACCOUNT, "/api/reservation": reservation}
    )
    start = datetime(2024, 1, 1, 10, tzinfo=UTC)

    for unknown in ("T10B", "T10A"):
        with pytest.raises(ValidationError):
            await provider.start_reservation(
                "AB12CD", start, start + timedelta(hours=1), reservation_target_id=unknown
            )
    assert not [call for call in session.calls if call["method"] == "POST"]

    result = await provider.start_reservation(
        "AB12CD", start, start + timedelta(hours=1), reservation_target_id=target_id
    )

    [post] = [call for call in session.calls if call["method"] == "POST"]
    assert set(post["kwargs"]["json"]) == {"id", "name", "license_plate", "start_time", "end_time"}
    assert result.reservation_target_id is None


@pytest.mark.asyncio
async def test_single_digit_zone_matches_the_two_digit_codes_and_areas() -> None:
    account = {**_ZONE_ACCOUNT, "zone": {**_ZONE_ACCOUNT["zone"], "id": 1, "name": "Zone 1"}}
    provider, _session, open_data = _zone_provider({"/api/account/0": account})
    open_data.rows = {
        **_rdw_rows((("T01", "R08"), ("T01A", "R10"), ("T010", "R99"))),
        _MUNICIPAL: [
            {"code": "01", "naam": "Centrum"},
            {"code": "01A", "naam": "Centrum - Kernwinkelstraten"},
        ],
    }

    targets = await provider.list_reservation_targets()

    assert [(target.id, target.name) for target in targets] == [
        ("1", "Zone 1"),
        ("T01", "Centrum"),
        ("T01A", "Centrum - Kernwinkelstraten"),
    ]
    queries = dict(open_data.queries)
    assert queries[_MUNICIPAL]["where"] == 'startswith(code,"01") or startswith(code,"1")'
    assert "areaid like 'T01%'" in queries[AREA_REGULATIONS]["$where"]


def test_zone_names_join_their_shared_part_once() -> None:
    assert combined_name(["A - b", "A - c"]) == "A - b, c"
    assert combined_name(["A", "A - c", "A - d"]) == "A, c, d"
    assert combined_name(["A - c", "A"]) == "A, c"
    assert combined_name(["A - b", "B - c"]) == "A - b, B - c"
    assert combined_name(["A - b"]) == "A - b"
