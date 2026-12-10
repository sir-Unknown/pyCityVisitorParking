from __future__ import annotations

import builtins
import itertools
import json
import logging
from datetime import UTC, datetime, timedelta

import aiohttp
import pytest

from pycityvisitorparking.exceptions import (
    AuthError,
    NetworkError,
    NotFoundError,
    ProviderError,
    RateLimitError,
    ServiceUnavailableError,
    TimeoutError,
    ValidationError,
)
from pycityvisitorparking.models import (
    Balance,
    Favorite,
    PaidHoursBlock,
    Permit,
    Reservation,
    ReservationTarget,
)
from pycityvisitorparking.provider.base import BaseProvider
from pycityvisitorparking.provider.loader import ProviderManifest


class _FakeResponse:
    def __init__(
        self,
        *,
        status: int = 200,
        json_data: object | None = None,
        text_data: str = "",
        json_error: Exception | None = None,
        headers: dict[str, str] | None = None,
    ) -> None:
        self.status = status
        self._json_data = json_data
        self._text_data = text_data
        self._json_error = json_error
        self.headers = headers or {}

    async def json(self) -> object:
        if self._json_error is not None:
            raise self._json_error
        return self._json_data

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
    def __init__(self, results: list[object]) -> None:
        self._results = results
        self.calls = 0

    def request(self, method: str, url: str, **kwargs) -> _FakeRequestContext:
        self.calls += 1
        result = self._results[self.calls - 1]
        if isinstance(result, Exception):
            raise result
        assert isinstance(result, _FakeResponse)
        return _FakeRequestContext(result)


class _DummyProvider(BaseProvider):
    async def login(self, credentials=None, **kwargs):  # type: ignore[override]
        return None

    async def get_permit(self) -> Permit:
        return Permit(id="permit", paid_hours=[])

    async def list_reservations(self) -> list[Reservation]:
        return []

    async def start_reservation(self, license_plate, start_time, end_time, name=None):
        return Reservation(
            id="res",
            name=name or "",
            license_plate=license_plate,
            start_time=start_time.isoformat(),
            end_time=end_time.isoformat(),
        )

    async def update_reservation(self, reservation_id, start_time=None, end_time=None, name=None):
        return Reservation(
            id=reservation_id,
            name=name or "",
            license_plate="",
            start_time=start_time.isoformat() if start_time else "",
            end_time=end_time.isoformat() if end_time else "",
        )

    async def end_reservation(self, reservation_id, end_time):
        return Reservation(
            id=reservation_id,
            name="",
            license_plate="",
            start_time="",
            end_time=end_time.isoformat(),
        )

    async def list_favorites(self) -> list[Favorite]:
        return []

    async def add_favorite(self, license_plate, name=None):
        return Favorite(id="fav", name=name or "", license_plate=license_plate)

    async def _update_favorite_native(self, favorite_id, license_plate=None, name=None):
        return Favorite(
            id=favorite_id,
            name=name or "",
            license_plate=license_plate or "",
        )

    async def remove_favorite(self, favorite_id: str) -> None:
        return None


def _manifest(
    *,
    favorite_update_fields: tuple[str, ...] = (),
    reservation_update_fields: tuple[str, ...] = (),
    reservation_target_selection: str | None = None,
    reservation_target_paid_hours_only: bool = False,
) -> ProviderManifest:
    return ProviderManifest(
        id="dummy",
        name="Dummy",
        favorite_update_fields=favorite_update_fields,
        reservation_update_fields=reservation_update_fields,
        reservation_target_selection=reservation_target_selection,
        reservation_target_paid_hours_only=reservation_target_paid_hours_only,
    )


def test_build_url_validation() -> None:
    provider = _DummyProvider(
        _SequenceSession([]),
        _manifest(),
        base_url="https://example.com",
    )
    assert provider._build_url("/path") == "https://example.com/path"
    with pytest.raises(ValidationError):
        provider._build_url("")
    with pytest.raises(ValidationError):
        provider._build_url("https://example.com/absolute")


def test_build_url_requires_base_url() -> None:
    provider = _DummyProvider(_SequenceSession([]), _manifest(), base_url=None)
    with pytest.raises(ValidationError):
        provider._build_url("path")


def test_normalize_api_uri() -> None:
    provider = _DummyProvider(_SequenceSession([]), _manifest(), base_url="https://example.com")
    assert provider._normalize_api_uri(None) == ""
    assert provider._normalize_api_uri(" /api/v1/ ") == "/api/v1"
    with pytest.raises(ValidationError):
        provider._normalize_api_uri(123)  # type: ignore[arg-type]


def test_merge_credentials() -> None:
    provider = _DummyProvider(_SequenceSession([]), _manifest(), base_url="https://example.com")
    merged = provider._merge_credentials({"user": "a"}, token="b")
    assert merged == {"user": "a", "token": "b"}
    with pytest.raises(ValidationError):
        provider._merge_credentials(["invalid"])  # type: ignore[arg-type]
    with pytest.raises(ValidationError):
        provider._merge_credentials({"user": 1})  # type: ignore[arg-type]


def test_request_context_name_property() -> None:
    provider = _DummyProvider(_SequenceSession([]), _manifest(), base_url="https://example.com")
    assert provider.request_context_name is None
    provider.set_request_context("  Den Haag ")
    assert provider.request_context_name == "Den Haag"
    provider.set_request_context(None)
    assert provider.request_context_name is None


def test_filter_paid_hours_invalid() -> None:
    provider = _DummyProvider(_SequenceSession([]), _manifest(), base_url="https://example.com")
    blocks = [
        (PaidHoursBlock("invalid", "2024-01-01T12:00:00Z"), True),
    ]
    with pytest.raises(ProviderError):
        provider._filter_paid_hours(blocks)


def _balance_provider() -> _DummyProvider:
    manifest = ProviderManifest(
        id="dummy",
        name="Dummy",
        favorite_update_fields=(),
        reservation_update_fields=(),
        balance_units=("MINUTE", "EURO"),
    )
    return _DummyProvider(_SequenceSession([]), manifest, base_url="https://example.com")


def test_balances_accept_declared_units_and_none() -> None:
    provider = _balance_provider()
    balances = (Balance(90, "MINUTE"), Balance(5.79, "EURO"))
    assert provider._balances(*balances) == list(balances)
    assert provider._balances(Balance(10)) == [Balance(10)]


@pytest.mark.parametrize(
    "balances",
    [
        (Balance(5.79, "EUR"),),
        (Balance(3, "TIMES"),),
        (Balance(90, "MINUTE"), Balance(30, "MINUTE")),
    ],
)
def test_balances_reject_undeclared_or_repeated_units(balances: tuple[Balance, ...]) -> None:
    with pytest.raises(ProviderError):
        _balance_provider()._balances(*balances)


@pytest.mark.parametrize(
    "payload",
    [
        # DVS Portal style.
        {
            "identifier": "123456",
            "password": "secret",
            "permitMediaCode": "CARD-1",
            "LicensePlate": {"Value": "AB12CD", "DisplayValue": "AB-12-CD", "Name": "Visitor"},
            "licensePlate": "XY99ZZ",
            "name": "Visitor",
        },
        # The Hague and Amsterdam style: lower-case and provider-native field names.
        {"name": "Visitor", "license_plate": "AB12CD"},
        {"vrn": "AB12CD", "description": "Visitor", "client_product_id": 4242},
    ],
)
def test_mask_payload_logs_no_value_of_any_field_name(payload: dict[str, object]) -> None:
    """A request payload in the log keeps its structure but none of its values."""
    provider = _DummyProvider(_SequenceSession([]), _manifest(), base_url="https://example.com")

    masked = provider._plogger.mask_payload(payload)

    assert masked.keys() == payload.keys()
    for secret in ("123456", "secret", "CARD-1", "AB12CD", "AB-12-CD", "XY99ZZ", "Visitor", "4242"):
        assert secret not in repr(masked)


@pytest.mark.asyncio
async def test_failed_request_logs_no_payload_value(caplog: pytest.LogCaptureFixture) -> None:
    """An unexpected failure is logged at warning level, still without payload values."""
    provider = _DummyProvider(
        _SequenceSession([_FakeResponse(status=500)]), _manifest(), base_url="https://example.com"
    )

    with caplog.at_level(logging.DEBUG), pytest.raises(ProviderError):
        await provider._request_json(
            "POST", "/favorite", json={"name": "Visitor", "license_plate": "AB12CD"}
        )

    assert any(record.levelno == logging.WARNING for record in caplog.records)
    assert "AB12CD" not in caplog.text
    assert "Visitor" not in caplog.text


@pytest.mark.asyncio
async def test_update_favorite_not_supported() -> None:
    provider = _DummyProvider(_SequenceSession([]), _manifest(), base_url="https://example.com")
    with pytest.raises(ProviderError):
        await provider.update_favorite("fav", name="x")


@pytest.mark.asyncio
async def test_update_favorite_rejects_fields() -> None:
    provider = _DummyProvider(
        _SequenceSession([]),
        _manifest(favorite_update_fields=("name",)),
        base_url="https://example.com",
    )
    with pytest.raises(ValidationError):
        await provider.update_favorite("fav", license_plate="AA11BB")


@pytest.mark.asyncio
async def test_update_favorite_calls_native() -> None:
    provider = _DummyProvider(
        _SequenceSession([]),
        _manifest(favorite_update_fields=("license_plate", "name")),
        base_url="https://example.com",
    )
    favorite = await provider.update_favorite("fav", license_plate="AA11BB", name="Car")
    assert favorite.id == "fav"
    assert favorite.license_plate == "AA11BB"


@pytest.mark.asyncio
async def test_request_json_retries_get() -> None:
    session = _SequenceSession(
        [
            aiohttp.ClientError("boom"),
            _FakeResponse(json_data={"ok": True}),
        ]
    )
    provider = _DummyProvider(
        session,
        _manifest(),
        base_url="https://example.com",
        retry_count=1,
    )
    result = await provider._request_json("GET", "/path")
    assert result == {"ok": True}
    assert session.calls == 2


@pytest.mark.asyncio
async def test_request_json_no_retry_on_post() -> None:
    session = _SequenceSession([aiohttp.ClientError("boom")])
    provider = _DummyProvider(
        session,
        _manifest(),
        base_url="https://example.com",
        retry_count=2,
    )
    with pytest.raises(NetworkError):
        await provider._request_json("POST", "/path")
    assert session.calls == 1


@pytest.mark.asyncio
async def test_request_json_invalid_response() -> None:
    session = _SequenceSession([_FakeResponse(json_error=ValueError("bad"))])
    provider = _DummyProvider(session, _manifest(), base_url="https://example.com")
    with pytest.raises(ProviderError):
        await provider._request_json("GET", "/path")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "headers",
    [{"Content-Type": "text/html; charset=utf-8"}, {}],
    ids=["html-content-type", "html-body-without-content-type"],
)
async def test_request_json_html_body_is_temporary_and_debug_logged(
    caplog: pytest.LogCaptureFixture,
    headers: dict[str, str],
) -> None:
    response = _FakeResponse(
        json_error=ValueError("bad"),
        text_data="<!DOCTYPE html><html></html>",
        headers=headers,
    )
    provider = _DummyProvider(
        _SequenceSession([response]), _manifest(), base_url="https://example.com"
    )
    with caplog.at_level(logging.DEBUG), pytest.raises(ServiceUnavailableError):
        await provider._request_json("GET", "/path")
    records = [r for r in caplog.records if "invalid json response" in r.getMessage()]
    assert records
    assert all(r.levelno == logging.DEBUG for r in records)


@pytest.mark.asyncio
async def test_request_json_logs_masked_payload_and_safe_response_summary(
    caplog: pytest.LogCaptureFixture,
) -> None:
    session = _SequenceSession(
        [
            _FakeResponse(
                json_data={
                    "Result": 1,
                    "Token": "secret-token",
                    "Permits": [{}, {}],
                    "ErrorMessage": "Temporary backend issue",
                }
            )
        ]
    )
    provider = _DummyProvider(session, _manifest(), base_url="https://example.com")

    caplog.set_level(logging.DEBUG, logger="pycityvisitorparking.provider")

    result = await provider._request_json(
        "POST",
        "/path",
        json={
            "identifier": "123456",
            "LicensePlate": {"Value": "AB12CD", "Name": "Visitor"},
        },
    )

    assert result["Result"] == 1
    assert "request payload" in caplog.text
    assert "response summary" in caplog.text
    assert "123456" not in caplog.text
    assert "AB12CD" not in caplog.text
    assert "Visitor" not in caplog.text
    assert "secret-token" not in caplog.text
    assert "token-present" in caplog.text
    assert "permits-count" in caplog.text


@pytest.mark.asyncio
async def test_request_json_logs_compact_html_failure_summary(
    caplog: pytest.LogCaptureFixture,
) -> None:
    session = _SequenceSession(
        [
            _FakeResponse(
                status=500,
                text_data=(
                    "<!DOCTYPE html><html><head><title>Bezoekers App</title>"
                    '<base href="/DVSPortal/" />'
                    "<script>window.marker='VERY-LONG-HTML-MARKER';</script>"
                    "</head><body>Unexpected body</body></html>"
                ),
                headers={"Content-Type": "text/html; charset=utf-8"},
            )
        ]
    )
    provider = _DummyProvider(session, _manifest(), base_url="https://example.com")

    caplog.set_level(logging.WARNING, logger="pycityvisitorparking.provider")

    with pytest.raises(ProviderError, match="status 500"):
        await provider._request_json(
            "POST",
            "/path",
            json={
                "identifier": "123456",
                "LicensePlate": {"Value": "AB12CD", "Name": "Visitor"},
            },
            operation="start_reservation",
        )

    assert "operation" in caplog.text
    assert "start_reservation" in caplog.text
    assert "response_kind" in caplog.text
    assert "html" in caplog.text
    assert "html_title" in caplog.text
    assert "Bezoekers App" in caplog.text
    assert "html_base_href" in caplog.text
    assert "/DVSPortal/" in caplog.text
    assert "VERY-LONG-HTML-MARKER" not in caplog.text
    assert "AB12CD" not in caplog.text
    assert "Visitor" not in caplog.text
    assert "CARD-1" not in caplog.text
    assert "123456" not in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "exc_type", "code", "level"),
    [
        (401, AuthError, "auth_error", logging.DEBUG),
        (403, AuthError, "auth_error", logging.DEBUG),
        (404, NotFoundError, "not_found", logging.WARNING),
        (429, RateLimitError, "rate_limit", logging.DEBUG),
        (500, ProviderError, "provider_error", logging.WARNING),
        (502, ServiceUnavailableError, "service_unavailable", logging.DEBUG),
        (503, ServiceUnavailableError, "service_unavailable", logging.DEBUG),
        (504, ServiceUnavailableError, "service_unavailable", logging.DEBUG),
    ],
)
async def test_request_status_maps_to_error_code_and_log_level(
    caplog: pytest.LogCaptureFixture,
    status: int,
    exc_type: type[ProviderError | AuthError],
    code: str,
    level: int,
) -> None:
    session = _SequenceSession([_FakeResponse(status=status)])
    provider = _DummyProvider(session, _manifest(), base_url="https://example.com")
    caplog.set_level(logging.DEBUG, logger="pycityvisitorparking.provider")
    with pytest.raises(exc_type) as exc_info:
        await provider._request_text("GET", "/path")
    assert type(exc_info.value) is exc_type
    assert exc_info.value.error_code == code
    failure_levels = [r.levelno for r in caplog.records if "request failed" in r.getMessage()]
    assert failure_levels == [level]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("error", "exc_type", "code"),
    [
        (aiohttp.ClientConnectionError("boom"), NetworkError, "network_error"),
        (aiohttp.ServerTimeoutError("slow"), TimeoutError, "timeout"),
        (builtins.TimeoutError(), TimeoutError, "timeout"),
    ],
)
async def test_transport_failure_maps_to_error_code_without_warnings(
    caplog: pytest.LogCaptureFixture,
    error: Exception,
    exc_type: type[NetworkError],
    code: str,
) -> None:
    session = _SequenceSession([error, error])
    provider = _DummyProvider(session, _manifest(), base_url="https://example.com", retry_count=1)
    caplog.set_level(logging.DEBUG, logger="pycityvisitorparking.provider")
    with pytest.raises(exc_type) as exc_info:
        await provider._request_text("GET", "/path")
    assert type(exc_info.value) is exc_type
    assert exc_info.value.error_code == code
    assert session.calls == 2
    assert "network error" in caplog.text
    assert [r for r in caplog.records if r.levelno >= logging.WARNING] == []


@pytest.mark.asyncio
async def test_request_text_success() -> None:
    session = _SequenceSession([_FakeResponse(text_data="ok")])
    provider = _DummyProvider(session, _manifest(), base_url="https://example.com")
    assert await provider._request_text("GET", "/path") == "ok"


@pytest.mark.asyncio
async def test_fetch_all_default_returns_permit_reservations_favorites_targets() -> None:
    provider = _DummyProvider(_SequenceSession([]), _manifest(), base_url="https://example.com")
    permit, reservations, favorites, targets = await provider.fetch_all()
    assert permit.id == "permit"
    assert reservations == []
    assert favorites == []
    assert targets == []


@pytest.mark.asyncio
async def test_fetch_all_default_includes_the_providers_reservation_targets() -> None:
    class _TargetProvider(_DummyProvider):
        async def list_reservation_targets(self) -> list[ReservationTarget]:
            return [ReservationTarget(id="t1", name="Target 1")]

    provider = _TargetProvider(
        _SequenceSession([]),
        _manifest(reservation_target_selection="list"),
        base_url="https://example.com",
    )
    *_, targets = await provider.fetch_all()
    assert targets == [ReservationTarget(id="t1", name="Target 1")]


@pytest.mark.asyncio
async def test_fetch_all_adds_requested_targets_only_for_free_input() -> None:
    class _ResolvingProvider(_DummyProvider):
        async def list_reservation_targets(self) -> list[ReservationTarget]:
            return [ReservationTarget(id="t1", name="Target 1")]

        async def get_reservation_target(self, reservation_target_id: str) -> ReservationTarget:
            if reservation_target_id == "bad":
                raise ValidationError("unknown target")
            # A leading zero names the same target, as a typed number can.
            return ReservationTarget(id=reservation_target_id.lstrip("0"), name="resolved")

    requested = ["t2", "bad", "t1", "0t2", "t2", ""]
    free_input = _ResolvingProvider(
        _SequenceSession([]),
        _manifest(reservation_target_selection="free_input"),
        base_url="https://example.com",
    )
    listed = _ResolvingProvider(
        _SequenceSession([]),
        _manifest(reservation_target_selection="list"),
        base_url="https://example.com",
    )

    *_, free_input_targets = await free_input.fetch_all(reservation_target_ids=requested)
    *_, listed_targets = await listed.fetch_all(reservation_target_ids=requested)

    assert free_input_targets == [
        ReservationTarget(id="t1", name="Target 1"),
        ReservationTarget(id="t2", name="resolved"),
    ]
    assert listed_targets == [ReservationTarget(id="t1", name="Target 1")]


def test_validate_reservation_times_require_both() -> None:
    provider = _DummyProvider(_SequenceSession([]), _manifest(), base_url="https://example.com")
    start = datetime(2024, 1, 1, 10, 0, tzinfo=UTC)
    end = datetime(2024, 1, 1, 11, 0, tzinfo=UTC)
    start_norm, end_norm = provider._validate_reservation_times(
        start,
        end,
        require_both=True,
    )
    assert start_norm == start
    assert end_norm == end


def test_validate_reservation_target_id_follows_the_capability() -> None:
    unsupported = _DummyProvider(_SequenceSession([]), _manifest(), base_url="https://e.com")
    assert unsupported._validate_reservation_target_id(None) is None
    with pytest.raises(ValidationError, match="not supported"):
        unsupported._validate_reservation_target_id("target-1")
    for selection in ("list", "free_input"):
        supported = _DummyProvider(
            _SequenceSession([]),
            _manifest(reservation_target_selection=selection),
            base_url="https://e.com",
        )
        assert supported._validate_reservation_target_id(" target-1 ") == "target-1"
        assert supported._validate_reservation_target_id(None) is None
        with pytest.raises(ValidationError):
            supported._validate_reservation_target_id("  ")
        with pytest.raises(ValidationError, match="string"):
            supported._validate_reservation_target_id(42)  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_reservation_targets_default_to_none_and_show_in_info() -> None:
    plain = _DummyProvider(_SequenceSession([]), _manifest(), base_url="https://e.com")
    assert await plain.list_reservation_targets() == []
    assert plain.info.reservation_target_selection is None
    assert plain.info.reservation_target_paid_hours_only is False
    paid_hours_only = _DummyProvider(
        _SequenceSession([]),
        _manifest(reservation_target_selection="list", reservation_target_paid_hours_only=True),
        base_url="https://e.com",
    )
    assert paid_hours_only.info.reservation_target_paid_hours_only is True
    free = _DummyProvider(
        _SequenceSession([]),
        _manifest(reservation_target_selection="free_input"),
        base_url="https://e.com",
    )
    assert free.info.reservation_target_selection == "free_input"


def test_info_reports_the_manifest_balance_units() -> None:
    manifest = ProviderManifest(
        id="dummy",
        name="Dummy",
        favorite_update_fields=(),
        reservation_update_fields=(),
        balance_units=("MINUTE", "EURO"),
    )
    provider = _DummyProvider(_SequenceSession([]), manifest, base_url="https://e.com")
    assert provider.info.balance_units == ("MINUTE", "EURO")


class _SafeKeysProvider(_DummyProvider):
    _DIAGNOSTICS_SAFE_KEYS = frozenset({"paid_hours"})


def _diagnostics_provider(results: list[object]) -> _SafeKeysProvider:
    """Return a provider whose clock moves one minute per reading, from 10:00."""
    provider = _SafeKeysProvider(_SequenceSession(results), _manifest(), base_url="https://e.com")
    start = datetime(2030, 1, 1, 10, tzinfo=UTC)
    minutes = itertools.count()
    provider._now = lambda: start + timedelta(minutes=next(minutes))  # type: ignore[method-assign]
    return provider


def _no_requests() -> dict[str, object]:
    return {
        "total": 0,
        "failed": 0,
        "last_success_at": None,
        "last_failure_at": None,
        "failed_by_error": {},
    }


@pytest.mark.asyncio
async def test_diagnostics_keep_structure_and_safe_values_only() -> None:
    response = {
        "paid_hours": [{"start": "09:00", "end": 1800}, {"start": "19:00", "end": 2100}],
        "license_plate": "AB12CD",
        "balance": 42,
        "active": True,
        "items": [1, 2, 3, 4, 5],
    }
    provider = _diagnostics_provider(
        [
            _FakeResponse(
                json_data=response, headers={"Content-Type": "application/json; charset=utf-8"}
            )
        ]
    )

    await provider._request_json(
        "post",
        "/v1/permit/12345/edit?plate=AB12CD",
        json={"license_plate": "AB12CD", "password": "secret"},
    )

    summary = {
        "requests": {
            **_no_requests(),
            "total": 1,
            "last_success_at": "2030-01-01T10:00:00Z",
        }
    }
    assert provider.diagnostics() == {
        "provider_id": "dummy",
        "summary": summary,
        "responses": [
            {
                "method": "POST",
                "path": "/v1/permit/{id}/edit",
                "count": 1,
                "first_at": "2030-01-01T10:00:00Z",
                "last_at": "2030-01-01T10:00:00Z",
                "status": 200,
                "content_type": "application/json",
                "request": {"license_plate": "<str:6>", "password": "<str:6>"},
                "response": {
                    "paid_hours": response["paid_hours"],
                    "license_plate": "<str:6>",
                    "balance": "<int>",
                    "active": True,
                    "items": ["<int>", "<4 more>"],
                },
            }
        ],
        "failures": [],
    }
    full = provider.diagnostics(detail="full")
    assert full["summary"] == summary
    [entry] = full["responses"]
    assert (entry["at"], entry["path"]) == ("2030-01-01T10:00:00Z", "/v1/permit/{id}/edit")
    assert entry["response"]["items"] == ["<int>", "<int>", "<int>", "<2 more>"]
    assert entry["response"]["paid_hours"] == response["paid_hours"]


@pytest.mark.asyncio
async def test_diagnostics_never_show_credentials_tokens_or_plates() -> None:
    secrets = ("pw-secret", "tok-123456", "AB12CD", "user@example.com")
    provider = _diagnostics_provider(
        [
            _FakeResponse(json_data={"token": "tok-123456", "plates": ["AB12CD", "XY99ZZ"]}),
            _FakeResponse(status=404, json_data={"email": "user@example.com"}),
        ]
    )

    await provider._request_json(
        "POST", "/login?user=user@example.com", json={"password": "pw-secret"}
    )
    with pytest.raises(NotFoundError):
        await provider._request_json("GET", "/reservation/AB12CD", json={"plate": "AB12CD"})

    for detail in ("brief", "full"):
        text = json.dumps(provider.diagnostics(detail=detail))
        for secret in secrets:
            assert secret not in text


def test_diagnostics_reject_an_unknown_detail() -> None:
    provider = _diagnostics_provider([])
    with pytest.raises(ValidationError):
        provider.diagnostics(detail="everything")  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_diagnostics_entries_are_logged_sanitized_at_debug_level(
    caplog: pytest.LogCaptureFixture,
) -> None:
    provider = _diagnostics_provider([_FakeResponse(json_data={"token": "tok-123456"})])

    with caplog.at_level(logging.DEBUG):
        await provider._request_json("POST", "/login", json={"password": "pw-secret"})

    [record] = [r for r in caplog.records if "diagnostics entry" in r.getMessage()]
    assert record.levelno == logging.DEBUG
    message = record.getMessage()
    assert "'request': {'password': '<str:9>'}" in message
    assert "'response': {'token': '<str:10>'}" in message
    assert "pw-secret" not in caplog.text
    assert "tok-123456" not in caplog.text


@pytest.mark.asyncio
async def test_diagnostics_record_failed_and_unreachable_requests() -> None:
    provider = _diagnostics_provider(
        [
            _FakeResponse(status=404, headers={"Content-Type": "text/html"}),
            aiohttp.ClientConnectionError("host"),
            aiohttp.ClientConnectionError("host"),
        ]
    )

    with pytest.raises(NotFoundError):
        await provider._request_json("GET", "/missing")
    for _ in range(2):
        with pytest.raises(NetworkError):
            await provider._request_json("GET", "/down")

    diagnostics = provider.diagnostics()
    assert diagnostics["responses"] == []
    missing, down = diagnostics["failures"]
    assert missing == {
        "method": "GET",
        "path": "/missing",
        "count": 1,
        "first_at": "2030-01-01T10:00:00Z",
        "last_at": "2030-01-01T10:00:00Z",
        "status": 404,
        "content_type": "text/html",
        "error": "NotFoundError",
        "error_code": "not_found",
    }
    # A transport failure has no response, so neither content type nor library error code.
    assert down == {
        "method": "GET",
        "path": "/down",
        "count": 2,
        "first_at": "2030-01-01T10:01:00Z",
        "last_at": "2030-01-01T10:02:00Z",
        "status": None,
        "error": "ClientConnectionError",
    }
    # Failures are counted per error_code, or per error type without one.
    assert diagnostics["summary"]["requests"] == {
        "total": 3,
        "failed": 3,
        "last_success_at": None,
        "last_failure_at": "2030-01-01T10:02:00Z",
        "failed_by_error": {"not_found": 1, "ClientConnectionError": 2},
    }
    assert [entry["path"] for entry in provider.diagnostics(detail="full")["responses"]] == [
        "/missing",
        "/down",
        "/down",
    ]


@pytest.mark.asyncio
async def test_diagnostics_keep_a_failure_after_many_later_successes() -> None:
    provider = _diagnostics_provider(
        [_FakeResponse(status=404), *(_FakeResponse(json_data={}) for _ in range(30))]
    )

    with pytest.raises(NotFoundError):
        await provider._request_json("GET", "/permit")
    for n in range(30):
        await provider._request_json("GET", "/permit" if n % 2 else "/reservations")

    diagnostics = provider.diagnostics()
    [failure] = diagnostics["failures"]
    assert (failure["path"], failure["count"], failure["last_at"]) == (
        "/permit",
        1,
        "2030-01-01T10:00:00Z",
    )
    # Least recently seen first.
    assert [
        (entry["path"], entry["count"], entry["first_at"], entry["last_at"])
        for entry in diagnostics["responses"]
    ] == [
        ("/reservations", 15, "2030-01-01T10:01:00Z", "2030-01-01T10:29:00Z"),
        ("/permit", 15, "2030-01-01T10:02:00Z", "2030-01-01T10:30:00Z"),
    ]
    assert diagnostics["summary"]["requests"] == {
        "total": 31,
        "failed": 1,
        "last_success_at": "2030-01-01T10:30:00Z",
        "last_failure_at": "2030-01-01T10:00:00Z",
        "failed_by_error": {"not_found": 1},
    }
    # The full view only keeps the latest 20 requests, all successes by now.
    full = provider.diagnostics(detail="full")["responses"]
    assert len(full) == 20
    assert all("error" not in entry for entry in full)


@pytest.mark.asyncio
async def test_diagnostics_collapse_repeated_requests_and_return_copies() -> None:
    provider = _diagnostics_provider([_FakeResponse(json_data={"n": n}) for n in range(25)])

    for n in range(25):
        await provider._request_json("GET", f"/page{n}")
    first = provider.diagnostics()
    first["responses"].clear()
    first["summary"]["requests"]["total"] = 0
    provider.diagnostics(detail="full")["responses"].clear()

    [entry] = provider.diagnostics()["responses"]
    assert (entry["path"], entry["count"], entry["first_at"], entry["last_at"]) == (
        "/{id}",
        25,
        "2030-01-01T10:00:00Z",
        "2030-01-01T10:24:00Z",
    )
    assert provider.diagnostics()["summary"]["requests"]["total"] == 25
    full = provider.diagnostics(detail="full")["responses"]
    assert [entry["path"] for entry in full] == ["/{id}"] * 20
    assert full[0]["at"] == "2030-01-01T10:05:00Z"


def test_diagnostics_are_empty_before_any_request() -> None:
    provider = _diagnostics_provider([])
    assert provider.diagnostics() == {
        "provider_id": "dummy",
        "summary": {"requests": _no_requests()},
        "responses": [],
        "failures": [],
    }
    assert provider.diagnostics(detail="full") == {
        "provider_id": "dummy",
        "summary": {"requests": _no_requests()},
        "responses": [],
    }


def test_diagnostics_summary_merges_the_provider_summary_as_a_copy() -> None:
    provider = _diagnostics_provider([])
    provider._diagnostics_summary["paid_hours"] = {"sessions": 2}

    provider.diagnostics()["summary"]["paid_hours"]["sessions"] = 99

    assert provider.diagnostics()["summary"] == {
        "paid_hours": {"sessions": 2},
        "requests": _no_requests(),
    }
    assert provider._diagnostics_summary == {"paid_hours": {"sessions": 2}}
