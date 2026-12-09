"""Provider base class and shared behavior."""

from __future__ import annotations

import asyncio
import copy
from abc import ABC, abstractmethod
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from datetime import UTC, datetime
from importlib.metadata import PackageNotFoundError, version
from typing import Any, ClassVar, Literal, Protocol, TypeVar, overload
from urllib.parse import urlparse

import aiohttp

from ..exceptions import (
    AuthError,
    ErrorCode,
    NetworkError,
    NotFoundError,
    ProviderError,
    PyCityVisitorParkingError,
    RateLimitError,
    ServiceUnavailableError,
    ValidationError,
)
from ..exceptions import TimeoutError as RequestTimeoutError
from ..models import (
    RESERVATION_TARGET_SELECTION_FREE_INPUT,
    Balance,
    Favorite,
    PaidHoursBlock,
    Permit,
    ProviderInfo,
    Reservation,
    ReservationTarget,
)
from ..util import (
    ensure_utc_timestamp,
    filter_paid_hours,
    format_utc_timestamp,
    normalize_datetime,
    normalize_license_plate,
    validate_reservation_times,
)
from .diagnostics import ResponseRecorder
from .loader import ProviderManifest
from .logger import ProviderLogger, get_provider_logger

_DEFAULT_TIMEOUT = aiohttp.ClientTimeout(total=30)
_T = TypeVar("_T")

try:
    PACKAGE_VERSION = version("pycityvisitorparking")
except PackageNotFoundError:  # pragma: no cover - source tree fallback
    PACKAGE_VERSION = "0.0.0"


def raise_for_failed_status(status: int) -> None:
    """Raise the normalized library error for a non-2xx HTTP status."""
    if 200 <= status < 300:
        return
    if status in (401, 403):
        raise AuthError("Authentication failed.")
    if status == 404:
        raise NotFoundError("Provider resource not found (status 404).")
    if status == 429:
        raise RateLimitError("Provider rate limit exceeded (status 429).")
    if status in (502, 503, 504):
        raise ServiceUnavailableError(f"Provider temporarily unavailable (status {status}).")
    raise ProviderError(f"Provider request failed with status {status}.")


class _HttpSession(Protocol):
    """Minimal interface required from an HTTP session."""

    def request(self, method: str, url: str, **kwargs: Any) -> Any:
        """Make an HTTP request."""
        pass


class BaseProvider(ABC):
    """Base class for provider implementations."""

    class _RetryRequest(Exception):
        """Internal signal to retry a request."""

    # Response fields whose values ``diagnostics()`` may show, including everything
    # below them. Only list fields without credentials, tokens or personal data.
    _DIAGNOSTICS_SAFE_KEYS: ClassVar[frozenset[str]] = frozenset()

    def __init__(
        self,
        session: _HttpSession,
        manifest: ProviderManifest,
        *,
        base_url: str | None = None,
        api_uri: str | None = None,
        timeout: aiohttp.ClientTimeout | None = None,
        retry_count: int = 0,
    ) -> None:
        if session is None:
            raise ValidationError("Session is required.")
        self._session = session
        self._manifest = manifest
        self._base_url = self._normalize_base_url(base_url)
        self._api_uri = self._normalize_api_uri(api_uri)
        self._timeout = timeout or _DEFAULT_TIMEOUT
        self._retry_count = max(0, retry_count)
        self._request_context_name: str | None = None
        self._ha_cvp_version = "unknown"
        self._pycvp_version = PACKAGE_VERSION
        self._responses = ResponseRecorder(self._DIAGNOSTICS_SAFE_KEYS)
        # Provider-computed facts for diagnostics(), such as counts of what a
        # mapping found. Only counts, enums and other non-personal values belong here.
        # The key ``requests`` is reserved for the library's request counts.
        self._diagnostics_summary: dict[str, Any] = {}
        self._plogger = ProviderLogger(
            get_provider_logger(type(self).__module__),
            self._request_log_metadata,
            self._DIAGNOSTICS_SAFE_KEYS,
        )
        self._plogger.debug(
            "initialized base_url=%s api_uri=%s",
            self._base_url,
            self._api_uri or "(none)",
        )

    @property
    def request_context_name(self) -> str | None:
        """Return the context label set via ``set_request_context`` (``None`` when unset)."""
        return self._request_context_name

    def set_request_context(self, context_name: str | None) -> None:
        """Set a human-readable context label for request diagnostics."""
        if context_name is None:
            self._request_context_name = None
            return
        value = context_name.strip()
        self._request_context_name = value or None

    def set_runtime_versions(
        self,
        *,
        ha_cvp_version: str | None = None,
        pycvp_version: str | None = None,
    ) -> None:
        """Set runtime version metadata for provider logging."""
        if ha_cvp_version is not None:
            value = ha_cvp_version.strip()
            self._ha_cvp_version = value or "unknown"
        if pycvp_version is not None:
            value = pycvp_version.strip()
            self._pycvp_version = value or "unknown"

    def _request_target_label(self) -> str:
        """Return a stable target label for diagnostics and logs."""
        if self._base_url is None:
            return "unknown"
        parsed = urlparse(self._base_url)
        return parsed.netloc or self._base_url

    def _request_context_label(self) -> str:
        """Return city/context label for diagnostics and logs."""
        if self._request_context_name:
            return self._request_context_name
        return self._request_target_label()

    def _request_city_label(self) -> str:
        """Return city label for diagnostics and logs."""
        if self._request_context_name:
            return self._request_context_name
        return "unknown"

    def _request_log_metadata(self) -> tuple[str, str, str, str]:
        """Return provider logging metadata."""
        return (
            self.provider_id,
            self._request_city_label(),
            self._ha_cvp_version,
            self._pycvp_version,
        )

    async def _request_with_optional_reauth(
        self,
        *,
        allow_reauth: bool,
        request: Callable[[], Awaitable[_T]],
        on_reauth: Callable[[], Awaitable[None]] | None = None,
    ) -> _T:
        """Execute a request and retry once after reauthentication when allowed."""
        attempts = 2 if allow_reauth else 1
        for attempt in range(attempts):
            try:
                return await request()
            except AuthError:
                if allow_reauth and attempt == 0:
                    self._plogger.reauth_triggered()
                    if on_reauth is None:
                        raise
                    await on_reauth()
                    continue
                raise
        raise ProviderError("Request failed.")

    @property
    def provider_id(self) -> str:
        return self._manifest.id

    @property
    def provider_name(self) -> str:
        return self._manifest.name

    @property
    def favorite_update_possible(self) -> bool:
        return bool(self._manifest.favorite_update_fields)

    @property
    def favorite_update_fields(self) -> tuple[str, ...]:
        return self._manifest.favorite_update_fields

    @property
    def reservation_update_possible(self) -> bool:
        return bool(self._manifest.reservation_update_fields)

    @property
    def reservation_update_fields(self) -> tuple[str, ...]:
        return self._manifest.reservation_update_fields

    @property
    def reservation_target_selection(self) -> str | None:
        return self._manifest.reservation_target_selection

    @property
    def reservation_target_paid_hours_only(self) -> bool:
        """Whether reservation targets only choose which paid hours apply.

        Such a target is not sent to the provider when booking, and
        ``Reservation.reservation_target_id`` may be ``None``.
        """
        return self._manifest.reservation_target_paid_hours_only

    @property
    def info(self) -> ProviderInfo:
        return ProviderInfo(
            id=self._manifest.id,
            favorite_update_fields=self._manifest.favorite_update_fields,
            reservation_update_fields=self._manifest.reservation_update_fields,
            balance_units=self._manifest.balance_units,
            reservation_target_selection=self.reservation_target_selection,
            reservation_target_paid_hours_only=self.reservation_target_paid_hours_only,
        )

    def diagnostics(self, detail: Literal["brief", "full"] = "brief") -> dict[str, Any]:
        """Return the most recent provider responses, for a diagnostics download.

        The content follows the provider's own API and may change in any
        release: pass it on unchanged and never read fields from it. Requests
        and responses keep their structure; values are kept only below fields
        the provider marks as safe, all other values are replaced by their type
        (and length for text). Paths lose their query and identifiers. Failed
        requests carry the error type and ``error_code``.

        ``detail="brief"`` returns one entry per request (method and path) with
        how often it was made and when first and last: ``responses`` holds the
        latest success of each request and ``failures`` the latest failure, so
        later successes never hide a failure. Lists outside safe fields keep
        one item. ``detail="full"`` returns the latest 20 individual requests
        as ``responses``, with three list items.

        ``summary`` holds what the provider derived from the responses, such
        as how it found the paid hours, and under ``requests`` how many
        requests were made and failed (per ``error_code``, or error type when
        there is none) and when the last one succeeded and failed. No network
        request is made.
        """
        if detail not in ("brief", "full"):
            raise ValidationError("Diagnostics detail must be 'brief' or 'full'.")
        summary = copy.deepcopy(self._diagnostics_summary)
        summary["requests"] = self._responses.summary()
        if detail == "full":
            return {
                "provider_id": self.provider_id,
                "summary": summary,
                "responses": self._responses.entries(),
            }
        return {
            "provider_id": self.provider_id,
            "summary": summary,
            "responses": self._responses.successes(),
            "failures": self._responses.failures(),
        }

    def _normalize_license_plate(self, plate: str) -> str:
        return normalize_license_plate(plate)

    def _ensure_utc_timestamp(self, value: str) -> str:
        return ensure_utc_timestamp(value)

    def _normalize_datetime(self, value: datetime) -> datetime:
        return normalize_datetime(value)

    def _format_utc_timestamp(self, value: datetime) -> str:
        return format_utc_timestamp(value)

    def _build_url(self, path: str) -> str:
        if not isinstance(path, str) or not path:
            raise ValidationError("Path must be a non-empty string.")
        if path.startswith("http://") or path.startswith("https://"):
            raise ValidationError("Use relative paths when building provider requests.")
        if self._base_url is None:
            raise ValidationError("base_url is required to build provider requests.")
        normalized_path = path if path.startswith("/") else f"/{path}"
        return f"{self._base_url}{self._api_uri}{normalized_path}"

    def _now(self) -> datetime:
        """Return the current time in UTC; tests override this to freeze the clock."""
        return datetime.now(UTC)

    def _start_not_before_now(self, start: datetime, *, whole_minute: bool) -> datetime:
        """Return ``start``, moved to now when it is earlier ("start now").

        With ``whole_minute`` now is floored to the minute, for backends that work
        with whole minutes; see ``start_reservation``.
        """
        now = self._now()
        if whole_minute:
            now = now.replace(second=0, microsecond=0)
        return max(start, now)

    @overload
    def _validate_reservation_times(
        self,
        start_time: datetime,
        end_time: datetime,
        *,
        require_both: Literal[True],
    ) -> tuple[datetime, datetime]:
        pass

    @overload
    def _validate_reservation_times(
        self,
        start_time: datetime | None,
        end_time: datetime | None,
        *,
        require_both: Literal[False],
    ) -> tuple[datetime | None, datetime | None]:
        pass

    def _validate_reservation_times(
        self,
        start_time: datetime | None,
        end_time: datetime | None,
        *,
        require_both: bool,
    ) -> tuple[datetime | None, datetime | None]:
        if require_both:
            if start_time is None or end_time is None:
                raise ValidationError("start_time and end_time are required.")
            return validate_reservation_times(start_time, end_time, require_both=True)
        return validate_reservation_times(start_time, end_time, require_both=False)

    def _filter_paid_hours(
        self,
        entries: list[tuple[PaidHoursBlock, bool]],
    ) -> list[PaidHoursBlock]:
        filtered = filter_paid_hours(entries)
        normalized: list[PaidHoursBlock] = []
        for block in filtered:
            try:
                start = self._ensure_utc_timestamp(block.start_time)
                end = self._ensure_utc_timestamp(block.end_time)
            except ValidationError as exc:
                raise ProviderError("Provider returned invalid paid hours data.") from exc
            normalized.append(PaidHoursBlock(start_time=start, end_time=end))
        return normalized

    def _balances(self, *balances: Balance) -> list[Balance]:
        """Return ``Permit.balances``, checked against the manifest's ``balance_units``.

        Providers build ``Permit.balances`` through this helper, so a unit the
        manifest does not declare (for example ``"EUR"`` for ``EURO``) or a second
        balance of one unit fails loudly instead of being dropped by a caller.
        ``None`` stays allowed: it means the provider reports no unit.
        """
        seen: set[str | None] = set()
        for balance in balances:
            if balance.unit is not None and balance.unit not in self._manifest.balance_units:
                raise ProviderError(
                    f"Provider returned balance unit {balance.unit!r}, "
                    "which its manifest does not declare."
                )
            if balance.unit in seen:
                raise ProviderError(f"Provider returned two balances with unit {balance.unit!r}.")
            seen.add(balance.unit)
        return list(balances)

    def _parse_int(self, value: Any) -> int:
        if value is None or isinstance(value, bool):
            return 0
        if isinstance(value, int):
            return value
        if isinstance(value, str):
            stripped = value.strip()
            if not stripped:
                return 0
            try:
                return int(stripped)
            except ValueError:
                return 0
        return 0

    def _require_id(self, value: Any, field: str) -> str:
        if value is None:
            raise ValidationError(f"{field} is required.")
        text = str(value).strip()
        if not text:
            raise ValidationError(f"{field} is required.")
        return text

    def _validate_reservation_target_id(self, reservation_target_id: str | None) -> str | None:
        """Return the normalized ``reservation_target_id`` of ``start_reservation``.

        ``None`` means the default target. Providers without the
        ``reservation_target_selection`` capability reject any id.
        """
        if reservation_target_id is None:
            return None
        if self.reservation_target_selection is None:
            raise ValidationError("reservation_target_id is not supported by this provider.")
        if not isinstance(reservation_target_id, str):
            raise ValidationError("reservation_target_id must be a string.")
        return self._require_id(reservation_target_id, "reservation_target_id")

    def _coerce_response_id(self, value: Any, field: str) -> str:
        if value is None:
            raise ProviderError(f"Provider response missing {field}.")
        text = str(value).strip()
        if not text:
            raise ProviderError(f"Provider response missing {field}.")
        return text

    def _coerce_id(self, value: Any) -> str:
        if value is None:
            return ""
        return str(value)

    def _find_by_id(self, items: Iterable[_T], item_id: str) -> _T | None:
        for item in items:
            if getattr(item, "id", None) == item_id:
                return item
        return None

    def _merge_credentials(
        self,
        credentials: Mapping[str, object] | None,
        **kwargs: object,
    ) -> dict[str, str]:
        merged: dict[str, str] = {}
        if credentials is not None:
            if not isinstance(credentials, Mapping):
                raise ValidationError("credentials must be a mapping of strings.")
            for key, value in credentials.items():
                if not isinstance(key, str) or not isinstance(value, str):
                    raise ValidationError("credentials must be a mapping of strings.")
                merged[key] = value
        for key, value in kwargs.items():
            if value is None:
                continue
            if not isinstance(value, str):
                raise ValidationError("credentials must be a mapping of strings.")
            merged[key] = value
        return merged

    async def _request_with_retries(
        self,
        method: str,
        url: str,
        *,
        request_kwargs: dict[str, Any],
        response_handler: Callable[[aiohttp.ClientResponse, int, int], Awaitable[Any]],
    ) -> Any:
        retries = self._retry_count if method.upper() == "GET" else 0
        attempts = retries + 1
        last_error: Exception | None = None
        for attempt in range(attempts):
            if attempts > 1:
                self._plogger.debug(
                    "request %s %s (attempt %s/%s)",
                    method.upper(),
                    url,
                    attempt + 1,
                    attempts,
                )
            else:
                self._plogger.debug("request %s %s", method.upper(), url)
            payload = request_kwargs.get("json")
            if payload is not None:
                self._plogger.debug("request payload %s", self._plogger.mask_payload(payload))
            try:
                timeout = request_kwargs.get("timeout", self._timeout)
                if timeout is None:
                    timeout = self._timeout
                merged_kwargs = dict(request_kwargs)
                merged_kwargs.setdefault("ssl", True)
                merged_kwargs["timeout"] = timeout
                async with self._session.request(method, url, **merged_kwargs) as response:
                    try:
                        data = await response_handler(response, attempt, attempts)
                    except PyCityVisitorParkingError as exc:
                        self._record_response(method, url, request_kwargs, response, error=exc)
                        raise
                    self._record_response(method, url, request_kwargs, response, data=data)
                    return data
            except self._RetryRequest:
                if attempt >= attempts - 1:
                    raise ProviderError("Request failed.") from None
                continue
            except (aiohttp.ClientError, TimeoutError) as exc:
                last_error = exc
                self._record_response(method, url, request_kwargs, None, error=exc)
                # Transient transport failures are recovered by the caller; keep them quiet.
                self._plogger.debug_block("network error", {"error": exc.__class__.__name__})
                if attempt >= attempts - 1:
                    raise _network_error(exc) from exc
        if last_error is not None:
            raise _network_error(last_error) from last_error
        raise ProviderError("Request failed.")

    def _record_response(
        self,
        method: str,
        url: str,
        request_kwargs: Mapping[str, Any],
        response: aiohttp.ClientResponse | None,
        *,
        data: Any = None,
        error: Exception | None = None,
    ) -> None:
        """Record a response, or the error that replaced it, for ``diagnostics()``.

        The sanitized entry is also logged at debug level, so Home Assistant's
        debug log shows it when the entry failed to set up and offers no
        diagnostics download.
        """
        request = request_kwargs.get("json")
        if request is None and isinstance(request_kwargs.get("data"), Mapping):
            request = request_kwargs["data"]
        error_code = getattr(error, "error_code", None)
        entry = self._responses.record(
            at=self._now(),
            method=method,
            url=url,
            status=response.status if response is not None else None,
            content_type=response.headers.get("Content-Type") if response is not None else None,
            request=request,
            response=data,
            error=type(error).__name__ if error is not None else None,
            error_code=str(error_code) if error_code is not None else None,
        )
        self._plogger.debug("diagnostics entry %s", entry)

    async def _request_json(self, method: str, path: str, **kwargs: Any) -> Any:
        url = self._build_url(path)
        return await self._request(method, url, expect_json=True, **kwargs)

    async def _request_text(self, method: str, path: str, **kwargs: Any) -> str:
        url = self._build_url(path)
        return await self._request(method, url, expect_json=False, **kwargs)

    async def _get_open_data_json(self, url: str, params: Mapping[str, str]) -> Any:
        """GET a public open data URL as JSON, without provider headers or credentials.

        The request is retried, error mapped and recorded for ``diagnostics()`` like
        provider requests.
        """

        async def handle_response(
            response: aiohttp.ClientResponse,
            _attempt: int,
            _attempts: int,
        ) -> Any:
            self._plogger.response_status(response.status)
            self._raise_for_status(response, method="GET", url=url)
            try:
                return await response.json()
            except (aiohttp.ContentTypeError, ValueError) as exc:
                raise await self._invalid_json_error(response) from exc

        return await self._request_with_retries(
            "GET",
            url,
            request_kwargs={"params": dict(params), "headers": {"Accept": "application/json"}},
            response_handler=handle_response,
        )

    async def _request(self, method: str, url: str, *, expect_json: bool, **kwargs: Any) -> Any:
        request_kwargs = dict(kwargs)
        operation = request_kwargs.pop("operation", None)
        payload = request_kwargs.get("json")

        async def handle_response(
            response: aiohttp.ClientResponse,
            _attempt: int,
            _attempts: int,
        ) -> Any:
            self._plogger.response_status(response.status)
            if not 200 <= response.status < 300:
                self._raise_for_status(
                    response,
                    method=method,
                    url=url,
                    operation=operation,
                    payload=payload,
                    body=await response.text(),
                    content_type=response.headers.get("Content-Type"),
                )
            if expect_json:
                try:
                    data = await response.json()
                except (aiohttp.ContentTypeError, ValueError) as exc:
                    raise await self._invalid_json_error(response) from exc
                self._plogger.response_summary(data)
                return data
            return await response.text()

        return await self._request_with_retries(
            method,
            url,
            request_kwargs=request_kwargs,
            response_handler=handle_response,
        )

    async def _invalid_json_error(self, response: aiohttp.ClientResponse) -> ProviderError:
        """Log a non-JSON body and return the error to raise.

        A 2xx HTML body on an API endpoint is a maintenance, WAF or error page,
        which is typically temporary: it is logged at debug level and mapped to
        ``ServiceUnavailableError``. Any other non-JSON body is unexpected.
        """
        body = await response.text()
        is_html = self._plogger.response_kind(response.headers.get("Content-Type"), body) == "html"
        self._plogger.invalid_json(body, expected=is_html)
        if is_html:
            return ServiceUnavailableError("Provider returned an HTML page instead of JSON.")
        return ProviderError("Response did not contain valid JSON.")

    def _raise_for_status(
        self,
        response: aiohttp.ClientResponse,
        *,
        method: str | None = None,
        url: str | None = None,
        operation: str | None = None,
        payload: Any = None,
        body: str | None = None,
        content_type: str | None = None,
    ) -> None:
        if 200 <= response.status < 300:
            return
        self._plogger.request_failure(
            response.status,
            method=method,
            url=url,
            operation=operation,
            payload=payload,
            body=body,
            content_type=content_type,
        )
        raise_for_failed_status(response.status)

    def _normalize_base_url(self, base_url: str | None) -> str | None:
        if base_url is None:
            return None
        if not isinstance(base_url, str) or not base_url.strip():
            raise ValidationError("base_url must be a non-empty string.")
        return base_url.strip().rstrip("/")

    def _normalize_api_uri(self, api_uri: str | None) -> str:
        if api_uri is None:
            return ""
        if not isinstance(api_uri, str):
            raise ValidationError("api_uri must be a string.")
        normalized = api_uri.strip().strip("/")
        if not normalized:
            return ""
        return f"/{normalized}"

    async def fetch_all(
        self,
        reservation_target_ids: Sequence[str] = (),
    ) -> tuple[Permit, list[Reservation], list[Favorite], list[ReservationTarget]]:
        """Return permit, reservations, favorites, and reservation targets in one batch.

        The targets are those of ``list_reservation_targets``, followed by each id in
        ``reservation_target_ids`` that is not listed, resolved like
        ``get_reservation_target`` (see ``_with_reservation_targets``). Providers that
        serve these from a single HTTP response, or that would otherwise fetch the same
        data twice, should override this method for efficiency. The default
        implementation calls the four individual methods concurrently.
        """
        permit, reservations, favorites, targets = await asyncio.gather(
            self.get_permit(),
            self.list_reservations(),
            self.list_favorites(),
            self.list_reservation_targets(),
        )
        targets = await self._with_reservation_targets(targets, reservation_target_ids)
        return permit, reservations, favorites, targets

    async def _with_reservation_targets(
        self,
        targets: list[ReservationTarget],
        reservation_target_ids: Sequence[str],
        resolve: Callable[[str], Awaitable[ReservationTarget]] | None = None,
    ) -> list[ReservationTarget]:
        """Return ``targets`` followed by the requested ids that are not listed.

        Only ``free_input`` providers resolve ids outside their list; for others the
        listed targets are complete. Ids are resolved in order with ``resolve``
        (``get_reservation_target`` by default); an id the provider rejects with
        ``ValidationError`` is skipped, as is one that resolves to a listed target.
        """
        if (
            not reservation_target_ids
            or self.reservation_target_selection != RESERVATION_TARGET_SELECTION_FREE_INPUT
        ):
            return targets
        resolve = resolve or self.get_reservation_target
        result = list(targets)
        result_ids = {target.id for target in result}
        requested: set[str] = set()
        for target_id in reservation_target_ids:
            if not target_id or target_id in result_ids or target_id in requested:
                continue
            requested.add(target_id)
            try:
                target = await resolve(target_id)
            except ValidationError:
                self._plogger.debug("requested reservation target skipped: not resolvable")
                continue
            # A differently written id (such as a leading zero) can name a listed target.
            if target.id not in result_ids:
                result_ids.add(target.id)
                result.append(target)
        return result

    @abstractmethod
    async def login(
        self,
        credentials: Mapping[str, object] | None = None,
        **kwargs: object,
    ) -> None:
        """Authenticate against the provider.

        Providers that support several permits per account accept an optional
        ``permit_id`` (an id from ``list_permits``) that selects the permit every other
        operation acts on.
        """

    @abstractmethod
    async def get_permit(self) -> Permit:
        """Return the active permit for the account."""

    async def list_permits(self) -> list[Permit]:
        """Return every permit the account can use, independent of the selected permit.

        Each ``Permit.id`` can be passed as ``login(permit_id=...)``. Providers that
        cannot list permits return the single permit ``get_permit`` returns.
        """
        return [await self.get_permit()]

    @abstractmethod
    async def list_reservations(self) -> list[Reservation]:
        """Return active reservations."""

    @abstractmethod
    async def start_reservation(
        self,
        license_plate: str,
        start_time: datetime,
        end_time: datetime,
        name: str | None = None,
        reservation_target_id: str | None = None,
    ) -> Reservation:
        """Start a reservation for a license plate.

        ``reservation_target_id`` selects where the reservation is booked (see
        ``list_reservation_targets``); ``None`` uses the default target. Providers validate
        it with ``_validate_reservation_target_id`` before any request.

        A ``start_time`` at or before the current time means "start now": the reservation
        starts now, without a lead (``_start_not_before_now``; providers whose backend works
        with whole minutes start at the current minute). A start in the future is sent
        unchanged, apart from the rounding the provider already applies. A backend that
        rejects the start raises ``ProviderError``; it never fails silently. Callers pass
        the requested start as is.
        """

    async def list_reservation_targets(self) -> list[ReservationTarget]:
        """Return the targets a reservation can be started for, default target first.

        An empty list means there is nothing to choose for the active permit, and
        ``start_reservation`` rejects a ``reservation_target_id``. For providers with the
        ``free_input`` capability a non-empty list only holds suggestions (such as the default
        target); other ids the provider can resolve are accepted as well.
        """
        return []

    async def get_reservation_target(self, reservation_target_id: str) -> ReservationTarget:
        """Return one reservation target with its paid hours.

        The default looks the id up in ``list_reservation_targets``. Providers with the
        ``free_input`` capability override it to resolve other ids too, such as a number
        read from a parking machine. An id the provider cannot resolve raises
        ``ValidationError``.
        """
        target_id = self._validate_reservation_target_id(reservation_target_id)
        if target_id is None:
            raise ValidationError("reservation_target_id is required.")
        for target in await self.list_reservation_targets():
            if target.id == target_id:
                return target
        raise ValidationError("reservation_target_id is not a target of the permit.")

    @abstractmethod
    async def update_reservation(
        self,
        reservation_id: str,
        start_time: datetime | None = None,
        end_time: datetime | None = None,
        name: str | None = None,
    ) -> Reservation:
        """Update a reservation."""

    @abstractmethod
    async def end_reservation(
        self,
        reservation_id: str,
        end_time: datetime,
    ) -> Reservation:
        """End a reservation."""

    @abstractmethod
    async def list_favorites(self) -> list[Favorite]:
        """Return stored favorites."""

    @abstractmethod
    async def add_favorite(self, license_plate: str, name: str | None = None) -> Favorite:
        """Add a favorite."""

    async def update_favorite(
        self,
        favorite_id: str,
        license_plate: str | None = None,
        name: str | None = None,
    ) -> Favorite:
        """Update a favorite."""
        if not self.favorite_update_possible:
            self._plogger.info("favorite update requested but not supported")
            raise ProviderError(
                "Favorite updates are not supported.", error_code=ErrorCode.NOT_SUPPORTED
            )
        if license_plate is not None and "license_plate" not in self.favorite_update_fields:
            raise ValidationError("license_plate updates are not supported.")
        if name is not None and "name" not in self.favorite_update_fields:
            raise ValidationError("name updates are not supported.")
        self._plogger.operation_started("update_favorite")
        return await self._update_favorite_native(
            favorite_id,
            license_plate=license_plate,
            name=name,
        )

    @abstractmethod
    async def _update_favorite_native(
        self,
        favorite_id: str,
        license_plate: str | None = None,
        name: str | None = None,
    ) -> Favorite:
        """Native favorite update implementation for providers that support it."""

    @abstractmethod
    async def remove_favorite(self, favorite_id: str) -> None:
        """Remove a favorite."""


def _network_error(exc: BaseException) -> NetworkError:
    """Map a transport exception to the normalized network error."""
    if isinstance(exc, TimeoutError):
        return RequestTimeoutError("Network request timed out.")
    return NetworkError("Network request failed.")
