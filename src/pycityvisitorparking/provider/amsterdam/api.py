"""Amsterdam provider implementation."""

from __future__ import annotations

import asyncio
import base64
import json
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import replace
from datetime import UTC, date, datetime, time, timedelta
from email.utils import format_datetime, parsedate_to_datetime
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import aiohttp

from ...exceptions import (
    AuthError,
    ErrorCode,
    ProviderError,
    ServiceUnavailableError,
    ValidationError,
)
from ...models import (
    BALANCE_UNIT_EURO,
    BALANCE_UNIT_MINUTE,
    Balance,
    Favorite,
    PaidHoursBlock,
    Permit,
    Reservation,
    ReservationTarget,
)
from ...util import parse_timestamp
from ..base import BaseProvider
from ..loader import ProviderManifest
from ..rdw import RdwPaidParking
from .const import (
    CLIENT_PRODUCT_ENDPOINT,
    DEFAULT_API_URI,
    DEFAULT_HEADERS,
    FAVORITE_ADD_ENDPOINT,
    FAVORITE_DELETE_ENDPOINT,
    FAVORITE_LIST_ENDPOINT,
    LOGIN_ENDPOINT,
    PAID_PARKING_ZONE_BY_MACHINE_ENDPOINT,
    PARKING_SESSION_EDIT_ENDPOINT,
    PARKING_SESSION_LIST_ENDPOINT,
    PARKING_SESSION_START_ENDPOINT,
    PERMIT_LIST_ENDPOINT,
    PERMIT_LIST_FOR_CLIENT_ENDPOINT,
    PERMIT_OVERVIEW_PRODUCT_LIST_ENDPOINT,
    RDW_AREA_MANAGER_ID,
)

try:
    _LOCAL_TZ = ZoneInfo("Europe/Amsterdam")
except ZoneInfoNotFoundError:
    _LOCAL_TZ = UTC


# Upstream rejection messages, compared lowercased.
_INVALID_MACHINE_MESSAGES = frozenset(
    {
        "this parking machine does not exist.",
        "the chosen parking machine is not within the allowed zones.",
    }
)
# NPR (the national parking register) being down is a temporary outage, not a rejection.
_SERVICE_UNAVAILABLE_MESSAGES = frozenset({"npr is unavailable."})
# Paid hours cover today and this many following days.
_PAID_HOURS_DAYS = 14


class Provider(BaseProvider):
    """Provider for Amsterdam visitor parking (EGIS Parking Services)."""

    # The paid parking schedule, its zone text, parking machine numbers, balances,
    # their expiry and session status hold no credentials or personal data.
    # License plates, zone ids and session times are left out. The remaining keys
    # are public RDW open data (areas, regulations, time frames and fares); the
    # parking machine's address there (sellingpointdesc) stays out.
    _DIAGNOSTICS_SAFE_KEYS = frozenset(
        {
            "amountfarepart",
            "areaid",
            "daytimeframe",
            "endtimetimeframe",
            "farecalculationcode",
            "favorite_machine_number",
            "machine_number",
            "money_balance",
            "regulationdesc",
            "regulationid",
            "regulationtype",
            "starttimetimeframe",
            "status",
            "time_balance",
            "time_balance_expires_at",
            "time_frame_data",
            "usageid",
            "zone_description",
        }
    )

    def __init__(
        self,
        session: aiohttp.ClientSession,
        manifest: ProviderManifest,
        *,
        base_url: str | None = None,
        api_uri: str | None = None,
        timeout: aiohttp.ClientTimeout | None = None,
        retry_count: int = 0,
    ) -> None:
        """Initialize the provider."""
        if api_uri is None:
            api_uri = DEFAULT_API_URI
        super().__init__(
            session,
            manifest,
            base_url=base_url,
            api_uri=api_uri,
            timeout=timeout,
            retry_count=retry_count,
        )
        self._token: str | None = None
        self._auth_header_value: str | None = None
        self._credentials: dict[str, str] | None = None
        self._client_product_id: str | None = None
        self._roles: tuple[str, ...] = ()
        self._logged_in = False
        # Default parking machine of the permit (ssp.favorite_machine_number).
        self._machine_number: int | str | None = None
        # Whether the permit lets the user pick a parking machine (client_product.config).
        self._can_select_zone = False
        self._parking_context_loaded = False
        self._validity_start: datetime | None = None
        # Parking machine -> (zone_id, zone_description) from the machine lookup. A
        # machine's zone does not change, so each machine is looked up once per login.
        self._machine_zones: dict[int, tuple[int | str | None, str | None]] = {}
        # Paid parking schedules of parking machines from the national parking register.
        self._rdw = RdwPaidParking(self._get_open_data_json, RDW_AREA_MANAGER_ID)

    async def login(self, credentials: Mapping[str, str] | None = None, **kwargs: str) -> None:
        """Authenticate against the provider."""
        self._plogger.operation_started("login")
        merged = self._merge_credentials(credentials, **kwargs)
        username = merged.get("username")
        password = merged.get("password")
        if not username:
            raise ValidationError("username is required.")
        if not password:
            raise ValidationError("password is required.")

        payload = {"username": username, "password": password}
        data = await self._request_json(
            "POST",
            LOGIN_ENDPOINT,
            json=payload,
            allow_reauth=False,
            auth_required=False,
        )
        token = self._extract_token(data)
        if not token:
            raise AuthError("Authentication failed.")
        raw_token = token.removeprefix("Bearer ").strip() if token.startswith("Bearer ") else token
        auth_value = token if token.startswith("Bearer ") else f"Bearer {token}"

        token_payload = self._decode_token(raw_token)
        roles = self._extract_roles(token_payload)
        client_product_id = self._extract_client_product_id(token_payload)

        self._token = raw_token
        self._auth_header_value = auth_value
        self._roles = roles
        self._credentials = {
            "username": username,
            "password": password,
        }
        self._machine_number = None
        self._can_select_zone = False
        self._parking_context_loaded = False
        self._validity_start = None
        self._machine_zones = {}
        self._logged_in = True
        if client_product_id is None:
            client_product_id = await self._fetch_client_product_id()
        self._client_product_id = client_product_id
        self._plogger.operation_completed("login")

    async def get_permit(self) -> Permit:
        """Return the active permit for the account."""
        self._plogger.operation_started("get_permit")
        data = await self._fetch_client_product()
        try:
            items = await self._fetch_session_items()
        except ProviderError as exc:
            self._plogger.debug(
                "could not fetch paid hours: %s: %s", type(exc).__name__, exc.detail
            )
            items = []
        self._cache_parking_context(data)
        await self._prefetch_paid_areas(self._default_machines())
        permit = self._permit_from(data, items)
        self._plogger.operation_completed("get_permit")
        return permit

    async def list_reservations(self) -> list[Reservation]:
        """Return active reservations."""
        self._plogger.operation_started("list_reservations")
        items = await self._fetch_session_items()
        reservations = self._map_reservations(items)
        self._plogger.operation_completed("list_reservations", count=len(reservations))
        return reservations

    async def list_reservation_targets(self) -> list[ReservationTarget]:
        """Return the permit's default parking machine, then the machines of open sessions.

        Other machine numbers (read from a parking machine) are accepted as
        ``reservation_target_id`` too. Permits without zone selection have no targets.
        """
        await self._ensure_parking_context()
        if not self._can_select_zone or self._machine_number is None:
            return []
        items = await self._fetch_session_items()
        await self._prefetch_paid_areas(self._target_machines(items))
        return self._targets(items)

    async def get_reservation_target(self, reservation_target_id: str) -> ReservationTarget:
        """Return a parking machine of the permit's zones as target, with its paid hours."""
        machine = str(await self._validated_target_machine(reservation_target_id))
        items = await self._fetch_session_items()
        await self._prefetch_paid_areas([machine])
        return self._target(machine, items)

    async def fetch_all(
        self,
        reservation_target_ids: Sequence[str] = (),
    ) -> tuple[Permit, list[Reservation], list[Favorite], list[ReservationTarget]]:
        """Return all data from one read of the session list.

        Requested parking machines that are not listed are resolved from the same
        session list; only their zone is looked up, once per machine. The paid
        parking schedules of all machines are looked up together.
        """
        data, items, favorites = await asyncio.gather(
            self._fetch_client_product(),
            self._fetch_session_items(),
            self.list_favorites(),
        )
        self._cache_parking_context(data)
        requested = [
            str(int(text))
            for target_id in reservation_target_ids
            if (text := target_id.strip()).isascii() and text.isdigit() and int(text)
        ]
        await self._prefetch_paid_areas(
            [*self._default_machines(), *self._target_machines(items), *requested]
        )
        permit = self._permit_from(data, items)

        async def resolve(target_id: str) -> ReservationTarget:
            return self._target(str(await self._validated_target_machine(target_id)), items)

        targets = await self._with_reservation_targets(
            self._targets(items), reservation_target_ids, resolve
        )
        return permit, self._map_reservations(items), favorites, targets

    async def _validated_target_machine(self, reservation_target_id: str) -> int:
        """Return the parking machine of a target id, validated against the permit."""
        target_id = self._validate_reservation_target_id(reservation_target_id)
        if target_id is None:
            raise ValidationError("reservation_target_id is required.")
        machine = self._parse_machine_number(target_id)
        await self._ensure_parking_context()
        if not self._can_select_zone:
            raise ValidationError("reservation_target_id is not supported for this permit.")
        if machine != self._machine_number:
            await self._resolve_machine_zone(machine)
        return machine

    async def _fetch_client_product(self) -> Any:
        return await self._request_json(
            "GET",
            CLIENT_PRODUCT_ENDPOINT.format(client_product_id=self._require_client_product_id()),
            allow_reauth=True,
            auth_required=True,
        )

    def _permit_from(self, data: Any, items: list[dict[str, Any]]) -> Permit:
        """Map the client product; the paid hours are those of the default machine."""
        self._cache_parking_context(data)
        if not self._can_select_zone:
            paid_hours = self._machine_paid_hours(items, None)
        elif self._machine_number is None:
            self._plogger.debug("no paid hours: permit has no default parking machine")
            paid_hours = []
        else:
            machine = str(self._machine_number)
            paid_hours = self._machine_paid_hours(
                items, machine, self._machine_zone_name(machine, items)
            )
        return self._map_permit(
            data,
            client_product_id=self._require_client_product_id(),
            paid_hours=paid_hours,
        )

    def _default_machines(self) -> list[str]:
        """Return the permit's default parking machine, when it has one to select."""
        if not self._can_select_zone or self._machine_number is None:
            return []
        return [str(self._machine_number)]

    def _target_machines(self, items: list[dict[str, Any]]) -> list[str]:
        """Return the default machine, then the other machines of open sessions."""
        if not self._can_select_zone or self._machine_number is None:
            return []
        default_id = str(self._machine_number)
        others = {
            reservation.reservation_target_id
            for reservation in self._map_reservations(items)
            if reservation.reservation_target_id
            and reservation.reservation_target_id != default_id
            and reservation.reservation_target_id.isdigit()
        }
        return [default_id, *sorted(others, key=int)]

    async def _prefetch_paid_areas(self, machines: Iterable[str]) -> None:
        """Look up the paid parking schedules of ``machines`` in the open data, once a day."""
        await self._rdw.prefetch(machines, self._local_today(), self._now())

    def _local_today(self) -> date:
        return self._now().astimezone(_LOCAL_TZ).date()

    def _targets(self, items: list[dict[str, Any]]) -> list[ReservationTarget]:
        """Return the default machine, then the other machines of open sessions."""
        return [self._target(machine, items) for machine in self._target_machines(items)]

    def _target(self, machine: str, items: list[dict[str, Any]]) -> ReservationTarget:
        zone = self._machine_zone_name(machine, items)
        return ReservationTarget(
            id=machine,
            name=machine,
            description=zone,
            paid_hours=self._machine_paid_hours(items, machine, zone),
        )

    def _machine_zone_name(self, machine: str, items: list[dict[str, Any]]) -> str | None:
        """Return the zone name of a parking machine.

        Taken from the newest session at the machine, else from the machine lookup.
        """
        for item in items:
            zone = item.get("zone_description")
            if self._session_machine(item) == machine and isinstance(zone, str) and zone.strip():
                return zone.strip()
        if not machine.isdigit():
            return None
        return self._machine_zones.get(int(machine), (None, None))[1]

    async def start_reservation(
        self,
        license_plate: str,
        start_time: datetime,
        end_time: datetime,
        name: str | None = None,
        reservation_target_id: str | None = None,
    ) -> Reservation:
        """Start a reservation, at a parking machine given as ``reservation_target_id``.

        Without a target the permit's default machine is used.
        """
        self._plogger.operation_started("start_reservation")
        target_id = self._validate_reservation_target_id(reservation_target_id)
        target_machine = self._parse_machine_number(target_id) if target_id else None
        start_dt, end_dt = self._validate_reservation_times(
            start_time,
            end_time,
            require_both=True,
        )
        # A start in the past means "start now"; send the current time instead.
        start_dt, end_dt = self._validate_reservation_times(
            self._start_not_before_now(start_dt, whole_minute=False), end_dt, require_both=True
        )
        await self._ensure_parking_context()
        # Like the portal, a start before the permit's validity moves to its start.
        if self._validity_start is not None and start_dt < self._validity_start:
            start_dt, end_dt = self._validate_reservation_times(
                self._validity_start, end_dt, require_both=True
            )
        normalized_plate = self._normalize_license_plate(license_plate)
        client_product_id = self._require_client_product_id()
        payload: dict[str, Any] = {
            "vrn": normalized_plate,
            "client_product_id": self._coerce_client_product_id(client_product_id),
            "started_at": self._format_rfc1123(start_dt),
            "ended_at": self._format_rfc1123(end_dt),
        }
        payload.update(await self._machine_fields(target_machine))
        if self._is_visitor_role():
            payload["brand"] = "IDEAL"
        data = await self._request_json(
            "POST",
            PARKING_SESSION_START_ENDPOINT,
            json=payload,
            allow_reauth=True,
            auth_required=True,
        )
        # Write responses are undocumented; without a complete session, read it back.
        session = self._complete_session(data)
        if session is not None:
            reservation = self._map_reservation(session)
        else:
            reservation = self._select_reservation(
                await self.list_reservations(),
                reservation_id=self._response_session_id(data),
                license_plate=normalized_plate,
                end_time=self._format_utc_timestamp(end_dt),
            )
        if reservation is None:
            raise ProviderError("Reservation was not returned by the provider.")
        self._plogger.operation_completed("start_reservation")
        return reservation

    async def update_reservation(
        self,
        reservation_id: str,
        start_time: datetime | None = None,
        end_time: datetime | None = None,
        name: str | None = None,
    ) -> Reservation:
        """Update a reservation."""
        self._plogger.operation_started("update_reservation")
        if not self.reservation_update_possible:
            raise ProviderError(
                "Reservation updates are not supported.", error_code=ErrorCode.NOT_SUPPORTED
            )
        if start_time is not None or name is not None:
            raise ValidationError("Only end_time can be updated.")
        if end_time is None:
            raise ValidationError("end_time is required.")
        reservation_id_value = self._require_id(reservation_id, "reservation_id")
        end_dt = self._normalize_datetime(end_time)
        payload = {"new_ended_at": self._format_offset_timestamp(end_dt)}
        current = await self._ensure_session_editable(reservation_id_value)
        data = await self._request_json(
            "PATCH",
            PARKING_SESSION_EDIT_ENDPOINT.format(reservation_id=reservation_id_value),
            json=payload,
            allow_reauth=True,
            auth_required=True,
        )
        reservation = await self._reservation_after_edit(
            data, current, reservation_id_value, end_dt
        )
        self._plogger.operation_completed("update_reservation")
        return reservation

    async def end_reservation(
        self,
        reservation_id: str,
        end_time: datetime,
    ) -> Reservation:
        """End a reservation."""
        self._plogger.operation_started("end_reservation")
        reservation_id_value = self._require_id(reservation_id, "reservation_id")
        end_dt = self._normalize_datetime(end_time)
        payload = {"new_ended_at": self._format_offset_timestamp(end_dt)}
        current = await self._ensure_session_editable(reservation_id_value)
        data = await self._request_json(
            "PATCH",
            PARKING_SESSION_EDIT_ENDPOINT.format(reservation_id=reservation_id_value),
            json=payload,
            allow_reauth=True,
            auth_required=True,
        )
        reservation = await self._reservation_after_edit(
            data, current, reservation_id_value, end_dt
        )
        self._plogger.operation_completed("end_reservation")
        return reservation

    async def list_favorites(self) -> list[Favorite]:
        """Return stored favorites."""
        self._plogger.operation_started("list_favorites")
        data = await self._request_json(
            "GET",
            FAVORITE_LIST_ENDPOINT,
            allow_reauth=True,
            auth_required=True,
        )
        favorites = self._map_favorite_list(data)
        self._plogger.operation_completed("list_favorites", count=len(favorites))
        return favorites

    async def add_favorite(self, license_plate: str, name: str | None = None) -> Favorite:
        """Add a favorite."""
        self._plogger.operation_started("add_favorite")
        favorite = await self._add_favorite(self._normalize_license_plate(license_plate), name)
        self._plogger.operation_completed("add_favorite")
        return favorite

    async def _add_favorite(
        self,
        normalized_plate: str,
        name: str | None,
        *,
        existing_ids: frozenset[str] = frozenset(),
    ) -> Favorite:
        payload = {
            "vrn": normalized_plate,
            "description": name or "",
        }
        data = await self._request_json(
            "POST",
            FAVORITE_ADD_ENDPOINT,
            json=payload,
            allow_reauth=True,
            auth_required=True,
        )
        # The portal checks only `code: 201` and re-reads the list; so do we.
        favorite = self._complete_favorite(data)
        if favorite is None or favorite.id in existing_ids:
            favorite = self._select_favorite(
                await self.list_favorites(),
                license_plate=normalized_plate,
                name=name,
                existing_ids=existing_ids,
            )
        if favorite is None:
            raise ProviderError("Favorite was not returned by the provider.")
        return favorite

    async def _update_favorite_native(
        self,
        favorite_id: str,
        license_plate: str | None = None,
        name: str | None = None,
    ) -> Favorite:
        """Create and confirm the replacement before removing the old favorite."""
        favorite_id_value = self._require_id(favorite_id, "favorite_id")
        favorites = await self.list_favorites()
        current = self._find_by_id(favorites, favorite_id_value)
        if current is None:
            raise ValidationError("favorite_id was not found.")
        new_plate = (
            self._normalize_license_plate(license_plate)
            if license_plate is not None
            else current.license_plate
        )
        new_name = name.strip() if name is not None else current.name
        if new_plate == current.license_plate and new_name == current.name:
            return current
        favorite = await self._add_favorite(
            new_plate,
            new_name,
            existing_ids=frozenset(item.id for item in favorites),
        )
        await self._delete_favorite(current.id)
        self._plogger.operation_completed("update_favorite")
        return favorite

    async def remove_favorite(self, favorite_id: str) -> None:
        """Remove a favorite."""
        self._plogger.operation_started("remove_favorite")
        favorite_id_value = self._require_id(favorite_id, "favorite_id")
        if self._find_by_id(await self.list_favorites(), favorite_id_value) is None:
            raise ValidationError("favorite_id was not found.")
        await self._delete_favorite(favorite_id_value)
        self._plogger.operation_completed("remove_favorite")

    async def _delete_favorite(self, favorite_id: str) -> None:
        await self._request_text(
            "DELETE",
            FAVORITE_DELETE_ENDPOINT.format(favorite_id=favorite_id),
            allow_reauth=True,
            auth_required=True,
        )

    async def _request_json(
        self,
        method: str,
        path: str,
        *,
        json: Any | None = None,
        params: Mapping[str, Any] | None = None,
        allow_reauth: bool,
        auth_required: bool,
    ) -> Any:
        if auth_required and allow_reauth:
            await self._ensure_authenticated()
        return await self._request_with_reauth(
            method,
            path,
            expect_json=True,
            json=json,
            params=params,
            allow_reauth=allow_reauth,
            auth_required=auth_required,
        )

    async def _request_text(
        self,
        method: str,
        path: str,
        *,
        allow_reauth: bool,
        auth_required: bool,
    ) -> str:
        if auth_required and allow_reauth:
            await self._ensure_authenticated()
        return await self._request_with_reauth(
            method,
            path,
            expect_json=False,
            json=None,
            params=None,
            allow_reauth=allow_reauth,
            auth_required=auth_required,
        )

    async def _request_with_reauth(
        self,
        method: str,
        path: str,
        *,
        expect_json: bool,
        json: Any | None,
        params: Mapping[str, Any] | None,
        allow_reauth: bool,
        auth_required: bool,
    ) -> Any:
        url = self._build_url(path)
        headers = self._build_headers(auth_required=auth_required)
        request_kwargs: dict[str, Any] = {"headers": headers}
        if json is not None:
            request_kwargs["json"] = json
        if params is not None:
            request_kwargs["params"] = params
        reauth_enabled = allow_reauth and auth_required

        async def perform_request() -> Any:
            return await self._request(
                method,
                url,
                expect_json=expect_json,
                **request_kwargs,
            )

        async def handle_reauth() -> None:
            await self._reauthenticate()
            request_kwargs["headers"] = self._build_headers(auth_required=auth_required)

        return await self._request_with_optional_reauth(
            allow_reauth=reauth_enabled,
            request=perform_request,
            on_reauth=handle_reauth,
        )

    async def _request(self, method: str, url: str, *, expect_json: bool, **kwargs: Any) -> Any:
        async def handle_response(
            response: aiohttp.ClientResponse,
            _attempt: int,
            _attempts: int,
        ) -> Any:
            self._plogger.response_status(response.status)
            if response.status == 400:
                message = await self._error_message_from_response(response)
                if message and message.lower() in _SERVICE_UNAVAILABLE_MESSAGES:
                    raise ServiceUnavailableError(f"Provider error: {message}")
                if message:
                    raise ProviderError(
                        f"Provider error: {message}", error_code=ErrorCode.PROVIDER_REJECTED
                    )
            self._raise_for_status(response)
            if expect_json:
                try:
                    return await response.json()
                except (aiohttp.ContentTypeError, ValueError) as exc:
                    raise await self._invalid_json_error(response) from exc
            return await response.text()

        return await self._request_with_retries(
            method,
            url,
            request_kwargs=kwargs,
            response_handler=handle_response,
        )

    async def _ensure_authenticated(self) -> None:
        if self._logged_in:
            return
        if not self._credentials:
            raise AuthError("Authentication required.")
        await self.login(self._credentials)

    async def _reauthenticate(self) -> None:
        self._logged_in = False
        if not self._credentials:
            raise AuthError("Authentication required.")
        self._plogger.reauthenticating()
        await self.login(self._credentials)

    def _build_headers(self, *, auth_required: bool) -> dict[str, str]:
        headers = dict(DEFAULT_HEADERS)
        if auth_required:
            if not self._auth_header_value:
                raise AuthError("Authentication required.")
            headers["Authorization"] = self._auth_header_value
        return headers

    def _require_client_product_id(self) -> str:
        if self._client_product_id:
            return self._client_product_id
        raise ValidationError("client_product_id could not be determined from provider data.")

    def _coerce_client_product_id(self, value: str) -> int | str:
        if value.isdigit():
            return int(value)
        return value

    def _map_permit(
        self,
        data: Any,
        *,
        client_product_id: str,
        paid_hours: list[PaidHoursBlock],
    ) -> Permit:
        if not isinstance(data, dict):
            raise ProviderError("Provider response included invalid permit data.")
        # The meldcode (login username) is a credential, so it never becomes the id.
        permit_id = client_product_id
        return Permit(
            id=permit_id,
            paid_hours=paid_hours,
            balances=self._extract_balances(data),
        )

    def _machine_paid_hours(
        self, items: list[dict[str, Any]], machine: str | None, zone: str | None = None
    ) -> list[PaidHoursBlock]:
        """Return paid parking windows for today and the next days.

        For a parking machine, the paid parking schedule registered for its area in
        the national parking register (RDW open data) comes first. Without it, the
        weekly schedule of the newest matching parking session is used (see
        ``_session_schedule``); permits without zone selection only have that one.
        Without either the paid hours are unknown and empty. Diagnostics show both
        sources and whether they agree.
        """
        today = self._local_today()
        time_frame_data, sessions = self._session_schedule(items, machine, zone)
        session_hours = (
            self._schedule_paid_hours(time_frame_data, today)
            if time_frame_data is not None
            else None
        )
        rdw, rdw_hours = self._rdw_paid_hours(machine, today)
        if rdw_hours is not None:
            paid_hours, source = rdw_hours, "rdw"
        elif session_hours is not None:
            paid_hours, source = session_hours, f"session_{sessions['source']}"
        else:
            paid_hours, source = [], None
        agree = None if rdw_hours is None or session_hours is None else rdw_hours == session_hours
        self._plogger.debug(
            "paid parking hours: source=%s open_data=%s sources_agree=%s blocks=%d",
            source,
            rdw["status"],
            agree,
            len(paid_hours),
        )
        self._diagnostics_summary.setdefault("paid_hours", {})[machine or "any"] = {
            "source": source,
            "paid_hours_blocks": len(paid_hours),
            "sources_agree": agree,
            "rdw": rdw,
            "sessions": sessions,
        }
        return paid_hours

    def _rdw_paid_hours(
        self, machine: str | None, today: date
    ) -> tuple[dict[str, Any], list[PaidHoursBlock] | None]:
        """Return the open data summary and paid hours of a parking machine, if known."""
        if machine is None or not machine.isdigit():
            return {"status": "not_applicable"}, None
        lookup = self._rdw.lookup(machine, today)
        if lookup.area is None:
            summary: dict[str, Any] = {"status": lookup.status}
            if lookup.error:
                summary["error"] = lookup.error
            return summary, None
        area = lookup.area
        entries = [
            (
                PaidHoursBlock(
                    start_time=self._format_utc_timestamp(start_local),
                    end_time=self._format_utc_timestamp(end_local),
                ),
                True,
            )
            for start_local, end_local in area.local_windows(today, _PAID_HOURS_DAYS)
        ]
        summary = {
            "status": "ok",
            "area": area.area_id,
            "regulations": list(area.regulations),
            "schedule": area.week(today),
        }
        return summary, self._filter_paid_hours(entries)

    def _session_schedule(
        self, items: list[dict[str, Any]], machine: str | None, zone: str | None
    ) -> tuple[list[Any] | None, dict[str, Any]]:
        """Return the weekly schedule of the newest matching session, and a summary.

        Each parking session carries ``time_frame_data``, the weekly paid
        parking schedule (index 0 is Monday) of its zone, which the portal shows
        as the session's time window. The newest session at ``machine`` (any
        session when ``None``) with a schedule is used; without one, the newest
        session in the machine's ``zone`` with a schedule, since the schedule
        belongs to the zone. ``items`` is newest first.
        """
        matching = [
            (position, item)
            for position, item in enumerate(items)
            if machine is None or self._session_machine(item) == machine
        ]
        with_schedule = [
            (position, item) for position, item in matching if self._has_schedule(item)
        ]
        source = "machine" if with_schedule else None
        in_zone: list[tuple[int, dict[str, Any]]] = []
        if not with_schedule and machine is not None and zone:
            in_zone = [
                (position, item)
                for position, item in enumerate(items)
                if self._has_schedule(item)
                and isinstance(item.get("zone_description"), str)
                and item["zone_description"].strip() == zone
            ]
            if in_zone:
                with_schedule, source = in_zone, "zone"
        # Only counts are logged, never machine numbers or response values.
        self._plogger.debug(
            "paid parking schedule from sessions: sessions=%d at_machine=%d "
            "with_schedule=%d in_zone_with_schedule=%d",
            len(items),
            len(matching),
            len(with_schedule) if source == "machine" else 0,
            len(in_zone),
        )
        summary: dict[str, Any] = {
            "sessions": len(items),
            "at_machine": len(matching),
            "with_schedule": len(with_schedule) if source == "machine" else 0,
            "in_zone_with_schedule": len(in_zone),
            "source": source,
            "used_session": None,
            "schedule": None,
        }
        if not with_schedule:
            return None, summary
        position, used = with_schedule[0]
        time_frame_data = used["time_frame_data"]
        status = used.get("status")
        description = self._describe_time_frame_data(time_frame_data)
        summary["used_session"] = {
            # 0 is the newest session in the list.
            "position": position,
            "status": status if isinstance(status, str) else type(status).__name__,
        }
        summary["schedule"] = description
        self._plogger.debug("weekly paid parking schedule: %s", description)
        return time_frame_data, summary

    def _schedule_paid_hours(self, time_frame_data: list[Any], today: date) -> list[PaidHoursBlock]:
        """Expand a session's weekly schedule over today and the next days."""
        entries: list[tuple[PaidHoursBlock, bool]] = []
        for offset in range(_PAID_HOURS_DAYS + 1):
            target_date = today + timedelta(days=offset)
            entries.extend(self._map_time_frame_data_for_date(time_frame_data, target_date))
        return self._filter_paid_hours(entries)

    @staticmethod
    def _has_schedule(item: dict[str, Any]) -> bool:
        schedule = item.get("time_frame_data")
        return isinstance(schedule, list) and bool(schedule)

    def _session_machine(self, item: dict[str, Any]) -> str | None:
        machine = self._coerce_optional_id(item.get("machine_number"))
        return str(machine) if machine is not None else None

    def _describe_time_frame_data(self, raw: list[Any]) -> str:
        """Describe schedule structure and parsing results without logging response values."""
        days = [type(day).__name__ if not isinstance(day, list) else len(day) for day in raw]
        blocks = accepted = 0
        reasons: dict[str, int] = {}
        for day in raw:
            if not isinstance(day, list):
                reason = f"day:{type(day).__name__}:expected_list"
                reasons[reason] = reasons.get(reason, 0) + 1
                continue
            for block in day:
                blocks += 1
                if not isinstance(block, dict):
                    reason = f"block:{type(block).__name__}:expected_object"
                    reasons[reason] = reasons.get(reason, 0) + 1
                    continue
                valid = True
                for field in ("startTime", "endTime"):
                    value = block.get(field)
                    if self._parse_time_frame_value(value) is None:
                        problem = "missing" if field not in block else "invalid_HHmm"
                        reason = f"{field}:{type(value).__name__}:{problem}"
                        reasons[reason] = reasons.get(reason, 0) + 1
                        valid = False
                accepted += valid
        return (
            f"days={days} blocks={blocks} accepted={accepted} "
            f"rejected={blocks - accepted} reasons={reasons}"
        )

    def _map_time_frame_data_for_date(
        self,
        raw: Any,
        target_date: date,
    ) -> list[tuple[PaidHoursBlock, bool]]:
        if not isinstance(raw, list):
            return []
        weekday = target_date.weekday()
        if weekday >= len(raw):
            return []
        day_blocks = raw[weekday]
        if not isinstance(day_blocks, list):
            return []
        entries: list[tuple[PaidHoursBlock, bool]] = []
        for block in day_blocks:
            if not isinstance(block, dict):
                continue
            start_clock = self._parse_time_frame_value(block.get("startTime"))
            end_clock = self._parse_time_frame_value(block.get("endTime"))
            if start_clock is None or end_clock is None:
                continue
            start_local = datetime.combine(target_date, start_clock, tzinfo=_LOCAL_TZ)
            end_local = datetime.combine(target_date, end_clock, tzinfo=_LOCAL_TZ)
            if end_local <= start_local:
                end_local = end_local + timedelta(days=1)
            entries.append(
                (
                    PaidHoursBlock(
                        start_time=self._format_utc_timestamp(start_local),
                        end_time=self._format_utc_timestamp(end_local),
                    ),
                    True,
                )
            )
        return entries

    def _parse_time_frame_value(self, value: Any) -> time | None:
        """Parse an integer or ASCII digit string as HHmm, as the portal does."""
        if isinstance(value, bool):
            return None
        if isinstance(value, int):
            number = value
        elif isinstance(value, str):
            text = value.strip()
            if not 1 <= len(text) <= 4 or not text.isascii() or not text.isdigit():
                return None
            number = int(text)
        else:
            return None
        if number < 0:
            return None
        hour, minute = divmod(number, 100)
        if hour > 23 or minute > 59:
            return None
        return time(hour, minute)

    def _extract_balances(self, data: dict[str, Any]) -> list[Balance]:
        """Return the main account balances: time first, then money.

        ``time_balance`` is in seconds and ``money_balance`` in cents. A permit
        can hold both (hours plus money for the reduced parking fee); each one
        that is present is reported, ``0`` included. ``ssp.time_balance_expires_at``
        is when the time balance lapses; an unreadable value leaves it unknown.
        """
        ssp = data.get("ssp")
        main_account = ssp.get("main_account") if isinstance(ssp, dict) else None
        if not isinstance(ssp, dict) or not isinstance(main_account, dict):
            return []
        balances: list[Balance] = []
        if main_account.get("time_balance") is not None:
            minutes = self._parse_int(main_account["time_balance"]) // 60
            expires_at = self._parse_optional_timestamp(ssp.get("time_balance_expires_at"))
            balances.append(Balance(minutes, BALANCE_UNIT_MINUTE, expires_at))
        if main_account.get("money_balance") is not None:
            euros = self._parse_int(main_account["money_balance"]) / 100
            balances.append(Balance(euros, BALANCE_UNIT_EURO))
        return self._balances(*balances)

    def _parse_optional_timestamp(self, value: Any) -> str | None:
        if not isinstance(value, str) or not value.strip():
            return None
        try:
            return self._parse_provider_timestamp(value.strip())
        except ProviderError:
            self._plogger.debug("balance expiry ignored: invalid timestamp")
            return None

    def _parse_machine_number(self, value: str) -> int:
        """Validate a parking machine number given as ``reservation_target_id``."""
        text = value.strip()
        if not text.isascii() or not text.isdigit() or int(text) == 0:
            raise ValidationError("reservation_target_id must be a parking machine number.")
        return int(text)

    async def _resolve_machine_zone(self, machine_number: int) -> int | str | None:
        """Return the zone id of a parking machine, validated against the permit.

        The zone id and name are cached per machine; a rejected machine is not cached.
        """
        cached = self._machine_zones.get(machine_number)
        if cached is not None:
            return cached[0]
        client_product_id = self._coerce_client_product_id(self._require_client_product_id())
        try:
            data = await self._request_json(
                "POST",
                PAID_PARKING_ZONE_BY_MACHINE_ENDPOINT,
                json={
                    "client_product_id": client_product_id,
                    "machine_number": machine_number,
                },
                allow_reauth=True,
                auth_required=True,
            )
        except ProviderError as exc:
            upstream = exc.detail.lower().removeprefix("provider error: ")
            if (
                exc.error_code == ErrorCode.PROVIDER_REJECTED
                and upstream in _INVALID_MACHINE_MESSAGES
            ):
                raise ValidationError(
                    "reservation_target_id is not a parking machine of this permit."
                ) from None
            raise
        zone = data.get("zone") if isinstance(data, dict) else None
        zone_id = self._coerce_optional_id(zone.get("zone_id")) if isinstance(zone, dict) else None
        name = zone.get("zone_description") if isinstance(zone, dict) else None
        self._machine_zones[machine_number] = (
            zone_id,
            name.strip() if isinstance(name, str) and name.strip() else None,
        )
        return zone_id

    def _cache_parking_context(self, data: Any) -> None:
        if not isinstance(data, dict):
            return
        config = data.get("config")
        self._can_select_zone = isinstance(config, dict) and config.get("can_select_zone") is True
        self._parking_context_loaded = True
        validity = data.get("validity")
        self._validity_start = self._parse_validity_start(validity)
        # The permit's default machine; zones are only resolved for other machines.
        ssp = data.get("ssp")
        self._machine_number = (
            self._coerce_optional_id(ssp.get("favorite_machine_number"))
            if isinstance(ssp, dict)
            else None
        )

    def _parse_validity_start(self, validity: Any) -> datetime | None:
        if not isinstance(validity, dict) or not validity.get("started_at"):
            return None
        try:
            return parse_timestamp(self._parse_provider_timestamp(str(validity["started_at"])))
        except ProviderError:
            return None

    async def _ensure_parking_context(self) -> None:
        if self._parking_context_loaded:
            return
        client_product_id = self._require_client_product_id()
        data = await self._request_json(
            "GET",
            CLIENT_PRODUCT_ENDPOINT.format(client_product_id=client_product_id),
            allow_reauth=True,
            auth_required=True,
        )
        self._cache_parking_context(data)

    async def _machine_fields(self, target_machine: int | None) -> dict[str, Any]:
        """Return the parking machine fields for a session start.

        Like the portal, a machine is only sent for permits with
        ``config.can_select_zone``. Another machine than the default is
        resolved to its zone and never becomes the new default.
        """
        if not self._can_select_zone:
            if target_machine is not None:
                raise ValidationError("reservation_target_id is not supported for this permit.")
            return {}
        if target_machine is None or target_machine == self._machine_number:
            if self._machine_number is None:
                raise ValidationError("Permit has no default parking machine; pass a target.")
            return {"machine_number": self._machine_number}
        fields: dict[str, Any] = {
            "machine_number": target_machine,
            "is_new_favorite_machine_number": False,
        }
        zone_id = await self._resolve_machine_zone(target_machine)
        if zone_id is not None:
            fields["zone_id"] = zone_id
        return fields

    def _coerce_optional_id(self, value: Any) -> int | str | None:
        if value is None or isinstance(value, bool):
            return None
        if isinstance(value, int):
            return value if value != 0 else None
        if isinstance(value, str):
            text = value.strip()
            if not text:
                return None
            if text.isdigit():
                number = int(text)
                return number if number != 0 else None
            return text
        text = str(value).strip()
        if not text:
            return None
        if text.isdigit():
            number = int(text)
            return number if number != 0 else None
        return text

    async def _fetch_session_items(self) -> list[dict[str, Any]]:
        """Return the raw parking sessions of the permit."""
        # Newest first, like the portal, so open sessions stay on the first page.
        params = {
            "page": 1,
            "row_per_page": 250,
            "sort": "parking_session_id:desc",
            "filters[client_product_id]": self._require_client_product_id(),
        }
        data = await self._request_json(
            "GET",
            PARKING_SESSION_LIST_ENDPOINT,
            params=params,
            allow_reauth=True,
            auth_required=True,
        )
        if isinstance(data, dict):
            raw_items = data.get("data") or data.get("parking_sessions") or data.get("results")
            if raw_items is None:
                return []
        else:
            raw_items = data
        if not isinstance(raw_items, list):
            raise ProviderError("Provider response included invalid reservations.")
        return [item for item in raw_items if isinstance(item, dict)]

    def _is_open_session(self, item: dict[str, Any]) -> bool:
        status = str(item.get("status", "")).upper()
        return not status or status in {"ACTIVE", "FUTURE"}

    def _map_reservations(self, items: list[dict[str, Any]]) -> list[Reservation]:
        return [self._map_reservation(item) for item in items if self._is_open_session(item)]

    async def _ensure_session_editable(self, reservation_id: str) -> dict[str, Any] | None:
        """Reject changes the portal does not offer for this session; return the session.

        The portal only edits or stops sessions with ``can_edit`` that are
        ACTIVE or FUTURE. A session missing from the first page is left to the
        backend to judge.
        """
        for item in await self._fetch_session_items():
            if str(item.get("parking_session_id")) != reservation_id:
                continue
            if item.get("can_edit") is False or not self._is_open_session(item):
                raise ProviderError(
                    "Reservation cannot be changed.", error_code=ErrorCode.PROVIDER_REJECTED
                )
            return item
        return None

    async def _reservation_after_edit(
        self,
        data: Any,
        current: dict[str, Any] | None,
        reservation_id: str,
        end_dt: datetime,
    ) -> Reservation:
        """Return the edited session: from the response, else the session read before the edit.

        An ended session is no longer open, so it cannot be read back from the list.
        """
        session = self._complete_session(data)
        if session is not None:
            return self._map_reservation(session)
        if current is not None:
            return replace(
                self._map_reservation(current), end_time=self._format_utc_timestamp(end_dt)
            )
        reservation = self._select_reservation(
            await self.list_reservations(), reservation_id=reservation_id
        )
        if reservation is None:
            raise ProviderError("Reservation was not returned by the provider.")
        return reservation

    def _response_session(self, data: Any) -> dict[str, Any] | None:
        if not isinstance(data, dict):
            return None
        nested = data.get("parking_session")
        return nested if isinstance(nested, dict) else data

    def _complete_session(self, data: Any) -> dict[str, Any] | None:
        """Return the session of a write response only when it has every mapped field."""
        item = self._response_session(data)
        if (
            item is not None
            and (item.get("parking_session_id") or item.get("id"))
            and (item.get("vrn") or item.get("license_plate"))
            and (item.get("started_at") or item.get("start_time"))
            and (item.get("ended_at") or item.get("end_time"))
        ):
            return item
        return None

    def _response_session_id(self, data: Any) -> str | None:
        item = self._response_session(data)
        if item is None:
            return None
        value = item.get("parking_session_id") or item.get("id")
        if value is None:
            return None
        return str(value).strip() or None

    def _map_reservation(self, item: dict[str, Any]) -> Reservation:
        reservation_id = self._coerce_response_id(
            item.get("parking_session_id") or item.get("id"),
            "reservation id",
        )
        # parking_session list uses vrn/started_at/ended_at.
        plate_raw = item.get("vrn") or item.get("license_plate") or ""
        normalized_plate = self._normalize_license_plate(str(plate_raw))
        name = item.get("permit_name") or item.get("zone_description") or item.get("name")
        name_value = str(name).strip() if name is not None else normalized_plate
        start_raw = item.get("started_at") or item.get("start_time")
        end_raw = item.get("ended_at") or item.get("end_time")
        if not start_raw or not end_raw:
            raise ProviderError("Provider response missing reservation timestamps.")
        start_time = self._parse_provider_timestamp(str(start_raw))
        end_time = self._parse_provider_timestamp(str(end_raw))
        machine_number = self._coerce_optional_id(item.get("machine_number"))
        return Reservation(
            id=reservation_id,
            name=name_value,
            license_plate=normalized_plate,
            start_time=start_time,
            end_time=end_time,
            reservation_target_id=str(machine_number) if machine_number is not None else None,
        )

    def _select_reservation(
        self,
        reservations: list[Reservation],
        *,
        reservation_id: str | None = None,
        license_plate: str | None = None,
        end_time: str | None = None,
    ) -> Reservation | None:
        """Find by id; with a plate, fall back to the plate and end time."""
        if reservation_id:
            found = self._find_by_id(reservations, reservation_id)
            if found is not None or license_plate is None:
                return found
        if license_plate is None:
            return None
        for reservation in reservations:
            if reservation.license_plate != license_plate:
                continue
            if end_time and reservation.end_time != end_time:
                continue
            return reservation
        return None

    def _map_favorite_list(self, data: Any) -> list[Favorite]:
        if isinstance(data, dict):
            raw_items = data.get("favorite_vrns") or data.get("data") or data.get("results")
            if raw_items is None:
                return []
            if not isinstance(raw_items, list):
                raise ProviderError("Provider response included invalid favorites.")
            items = raw_items
        elif isinstance(data, list):
            items = data
        else:
            raise ProviderError("Provider response included invalid favorites.")
        favorites: list[Favorite] = []
        for item in items:
            if not isinstance(item, dict):
                continue
            favorites.append(self._map_favorite(item))
        return favorites

    def _complete_favorite(self, data: Any) -> Favorite | None:
        """Return the favorite of a write response only when it has an id and a plate."""
        if not isinstance(data, dict):
            return None
        nested = data.get("favorite_vrn")
        item = nested if isinstance(nested, dict) else data
        if (item.get("favorite_vrn_id") or item.get("id")) and (
            item.get("vrn") or item.get("license_plate")
        ):
            return self._map_favorite(item)
        return None

    def _map_favorite(self, item: dict[str, Any]) -> Favorite:
        favorite_id = self._coerce_response_id(
            item.get("favorite_vrn_id") or item.get("id"),
            "favorite id",
        )
        # favorite_vrn list/add uses vrn/description.
        plate_raw = item.get("vrn") or item.get("license_plate") or ""
        normalized_plate = self._normalize_license_plate(str(plate_raw))
        name = item.get("description") or item.get("name")
        name_value = str(name).strip() if name is not None else normalized_plate
        return Favorite(
            id=favorite_id, name=name_value or normalized_plate, license_plate=normalized_plate
        )

    def _select_favorite(
        self,
        favorites: list[Favorite],
        *,
        license_plate: str,
        name: str | None = None,
        existing_ids: frozenset[str],
    ) -> Favorite | None:
        matches = [
            favorite
            for favorite in favorites
            if favorite.id not in existing_ids and favorite.license_plate == license_plate
        ]
        if name:
            named = [favorite for favorite in matches if favorite.name == name]
            matches = named or matches
        return matches[0] if matches else None

    def _parse_provider_timestamp(self, value: str) -> str:
        try:
            return self._ensure_utc_timestamp(value)
        except ValidationError:
            pass
        parsed = self._parse_rfc1123(value)
        if parsed is not None:
            return self._format_utc_timestamp(parsed)
        try:
            parsed = datetime.fromisoformat(value)
        except ValueError as exc:
            raise ProviderError("Provider response included invalid timestamp.") from exc
        if parsed.tzinfo is None:
            # Assume provider-local timestamps are Europe/Amsterdam.
            parsed = parsed.replace(tzinfo=_LOCAL_TZ)
            return self._format_utc_timestamp(parsed)
        raise ProviderError("Provider response included invalid timestamp.")

    def _parse_rfc1123(self, value: str) -> datetime | None:
        try:
            parsed = parsedate_to_datetime(value)
        except TypeError, ValueError:
            return None
        if parsed is None:
            return None
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=UTC)
        return parsed

    def _format_rfc1123(self, value: datetime) -> str:
        normalized = self._normalize_datetime(value)
        return format_datetime(normalized, usegmt=True)

    def _format_offset_timestamp(self, value: datetime) -> str:
        normalized = self._normalize_datetime(value)
        return normalized.isoformat()

    def _extract_token(self, data: Any) -> str | None:
        if isinstance(data, dict):
            token = data.get("token")
            if isinstance(token, str) and token.strip():
                return token.strip()
        return None

    def _decode_token(self, token: str) -> dict[str, Any]:
        token = token.removeprefix("Bearer ").strip() if token.startswith("Bearer ") else token
        parts = token.split(".")
        if len(parts) < 2:
            return {}
        payload = parts[1]
        padded = payload + "=" * (-len(payload) % 4)
        try:
            decoded = base64.urlsafe_b64decode(padded.encode("ascii"))
            return json.loads(decoded.decode("utf-8"))
        except ValueError, json.JSONDecodeError:
            return {}

    def _extract_roles(self, payload: dict[str, Any]) -> tuple[str, ...]:
        roles = payload.get("roles")
        if isinstance(roles, list):
            normalized = [str(role) for role in roles if isinstance(role, str)]
            return tuple(normalized)
        return ()

    def _extract_client_product_id(self, payload: dict[str, Any]) -> str | None:
        # Handle multiple JWT payload shapes seen across deployments/versions.
        for key in ("client_product_id", "clientProductId"):
            value = payload.get(key)
            text = self._coerce_client_product_id_value(value)
            if text:
                return text
        for key in ("client_product_ids", "clientProductIds"):
            text = self._extract_client_product_id_from_container(payload.get(key))
            if text:
                return text
        for key in ("client_products", "clientProducts", "client_product", "clientProduct"):
            text = self._extract_client_product_id_from_container(payload.get(key))
            if text:
                return text
        return None

    async def _fetch_client_product_id(self) -> str:
        last_error: Exception | None = None
        attempts = [
            (
                PERMIT_OVERVIEW_PRODUCT_LIST_ENDPOINT,
                {"page": 1, "row_per_page": 25},
                self._extract_client_product_id_from_product_list,
            ),
            (
                PERMIT_LIST_FOR_CLIENT_ENDPOINT,
                None,
                self._extract_client_product_id_from_permit_list,
            ),
            (PERMIT_LIST_ENDPOINT, None, self._extract_client_product_id_from_permit_list),
        ]
        for path, params, extractor in attempts:
            try:
                data = await self._request_json(
                    "GET",
                    path,
                    params=params,
                    allow_reauth=False,
                    auth_required=True,
                )
            except ProviderError as exc:
                last_error = exc
                continue
            client_product_id = extractor(data)
            if client_product_id:
                return client_product_id
        raise ProviderError("Provider did not return client_product_id.") from last_error

    def _extract_client_product_id_from_product_list(self, data: Any) -> str | None:
        if isinstance(data, dict):
            for key in ("client_product_id", "clientProductId"):
                text = self._coerce_client_product_id_value(data.get(key))
                if text:
                    return text
            items = data.get("data") or data.get("results") or data.get("items")
            return self._extract_client_product_id_from_product_items(items)
        if isinstance(data, list):
            return self._extract_client_product_id_from_product_items(data)
        return None

    def _extract_client_product_id_from_product_items(self, value: Any) -> str | None:
        if not isinstance(value, list):
            return None
        for item in value:
            if not isinstance(item, dict):
                continue
            if self._is_client_product_item(item):
                for key in (
                    "client_product_id",
                    "clientProductId",
                    "product_id",
                    "productId",
                    "id",
                ):
                    text = self._coerce_client_product_id_value(item.get(key))
                    if text:
                        return text
            for key in ("client_product_id", "clientProductId"):
                text = self._coerce_client_product_id_value(item.get(key))
                if text:
                    return text
        return None

    def _is_client_product_item(self, item: dict[str, Any]) -> bool:
        for key in ("type", "request_type", "requestType", "product_type", "productType"):
            value = item.get(key)
            if isinstance(value, str) and value.lower() == "client_product":
                return True
        return False

    def _extract_client_product_id_from_permit_list(self, data: Any) -> str | None:
        if isinstance(data, dict):
            for key in ("client_product_id", "clientProductId", "mainId"):
                text = self._coerce_client_product_id_value(data.get(key))
                if text:
                    return text
            permits = data.get("permit") or data.get("permits") or data.get("results")
            if isinstance(permits, list):
                return self._extract_client_product_id_from_permits(permits)
        if isinstance(data, list):
            return self._extract_client_product_id_from_permits(data)
        return None

    def _extract_client_product_id_from_permits(self, permits: list[Any]) -> str | None:
        for permit in permits:
            if not isinstance(permit, dict):
                continue
            for key in ("client_product_id", "clientProductId", "product_id", "productId"):
                text = self._coerce_client_product_id_value(permit.get(key))
                if text:
                    return text
            # Permit listings often only expose permit_id; treat it as the client product id.
            text = self._coerce_client_product_id_value(permit.get("permit_id"))
            if text:
                return text
        return None

    def _coerce_client_product_id_value(self, value: Any) -> str | None:
        if value is None:
            return None
        text = str(value).strip()
        return text or None

    def _extract_client_product_id_from_container(self, value: Any) -> str | None:
        if value is None:
            return None
        if isinstance(value, dict):
            for key in ("client_product_id", "id"):
                text = self._coerce_client_product_id_value(value.get(key))
                if text:
                    return text
            for key in ("client_product_ids", "clientProductIds"):
                text = self._extract_client_product_id_from_container(value.get(key))
                if text:
                    return text
            for key in ("client_products", "clientProducts", "client_product", "clientProduct"):
                text = self._extract_client_product_id_from_container(value.get(key))
                if text:
                    return text
            return None
        if isinstance(value, list):
            for item in value:
                text = self._extract_client_product_id_from_container(item)
                if text:
                    return text
            return None
        return self._coerce_client_product_id_value(value)

    def _is_visitor_role(self) -> bool:
        return "ROLE_VISITOR_SSP" in self._roles

    async def _error_message_from_response(self, response: aiohttp.ClientResponse) -> str | None:
        try:
            data = await response.json()
        except aiohttp.ContentTypeError, ValueError:
            return None
        if isinstance(data, dict):
            message = data.get("message") or data.get("error")
            if isinstance(message, str):
                trimmed = message.strip()
                if trimmed:
                    return trimmed
        return None
