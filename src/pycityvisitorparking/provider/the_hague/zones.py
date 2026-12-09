"""The parts of a Hague permit zone: names from the municipality, paid hours from RDW.

The municipality publishes its permit areas as open data (``code`` such as ``10``
or ``10A`` and ``naam``); the zone's parts are the codes of the zone itself and
the zone followed by one letter. Their paid hours come from the paid parking area
``T<code>`` in RDW Open Data Parkeren, where numeric codes have at least two
digits (``T01``). The municipality's free text hours are not used.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta

from ...exceptions import ProviderError, PyCityVisitorParkingError
from ..rdw import FAILURE_BACKOFF, FetchJson, LookupStatus, PaidArea
from .const import MUNICIPAL_ZONES_URL, RDW_AREA_PREFIX

_DAY_NAMES = ("ma", "di", "wo", "do", "vr", "za", "zo")
_CODE_RE = re.compile(r"(\d+)([A-Z]?)")


@dataclass(frozen=True, slots=True)
class ZoneNames:
    status: LookupStatus
    # Municipal name by code, sorted by code.
    names: dict[str, str] = field(default_factory=dict)
    # Exception type of the failed lookup, for diagnostics.
    error: str | None = None


@dataclass(slots=True)
class MunicipalZones:
    """Look up and cache the municipality's permit areas of a zone.

    Results are kept for the local day they were fetched on; after a failure
    nothing is asked for ``FAILURE_BACKOFF``.
    """

    fetch_json: FetchJson
    _cache: dict[str, tuple[date, dict[str, str]]] = field(default_factory=dict)
    _retry_at: datetime | None = None
    _error: str | None = None

    async def names(self, zone: str, today: date, now: datetime) -> ZoneNames:
        """Return the names of the zone's permit areas by code; ``zone`` is alphanumeric."""
        cached = self._cache.get(zone)
        if cached is None or cached[0] != today:
            if self._retry_at is not None and now < self._retry_at:
                return ZoneNames("unavailable", error=self._error)
            try:
                names = await self._fetch(zone)
            except PyCityVisitorParkingError as exc:
                self._error = type(exc).__name__
                self._retry_at = now + FAILURE_BACKOFF
                return ZoneNames("unavailable", error=self._error)
            self._error = None
            self._retry_at = None
            cached = self._cache[zone] = (today, names)
        return ZoneNames("ok", cached[1]) if cached[1] else ZoneNames("not_found")

    async def _fetch(self, zone: str) -> dict[str, str]:
        # The dataset holds one row per map polygon; group_by drops repeats.
        data = await self.fetch_json(
            MUNICIPAL_ZONES_URL,
            {
                "select": "code,naam",
                "where": " or ".join(f'startswith(code,"{form}")' for form in _zone_forms(zone)),
                "group_by": "code,naam",
            },
        )
        if not isinstance(data, list):
            raise ProviderError("Municipal open data returned no list.")
        pattern = re.compile(_zone_pattern(zone))
        names: dict[str, str] = {}
        for row in data:
            if not isinstance(row, dict):
                continue
            code = str(row.get("code") or "").strip().upper()
            name = str(row.get("naam") or "").strip()
            if pattern.fullmatch(code):
                names.setdefault(code, name or code)
        return dict(sorted(names.items()))


def _zone_forms(zone: str) -> list[str]:
    """Return the ways a code can start: numeric codes with and without a leading zero."""
    if not zone.isdigit():
        return [zone]
    number = zone.lstrip("0") or "0"
    return sorted({number, number.zfill(2)})


def _zone_pattern(zone: str) -> str:
    if not zone.isdigit():
        return f"{re.escape(zone)}[A-Z]?"
    return f"0*{zone.lstrip('0') or '0'}[A-Z]?"


def rdw_area_query(zone: str) -> tuple[str, str]:
    """Return the RDW area id prefix and pattern of the zone's parts."""
    prefix = rdw_area_id(zone)
    return prefix, f"{re.escape(prefix)}[A-Z]?"


def rdw_area_id(code: str) -> str:
    """Return the RDW paid parking area of a municipal code: ``1A`` and ``01A`` -> ``T01A``."""
    match = _CODE_RE.fullmatch(code)
    if match is None:
        return f"{RDW_AREA_PREFIX}{code}"
    return f"{RDW_AREA_PREFIX}{(match[1].lstrip('0') or '0').zfill(2)}{match[2]}"


def paid_minutes(area: PaidArea, first_day: date, days: int) -> tuple[tuple[int, int], ...]:
    """Return the paid minutes of ``first_day`` and the ``days`` after it, per day.

    Windows that touch are joined, so equal paid hours compare equal however the
    time frames are split.
    """
    return tuple(
        (offset * 1440 + start, offset * 1440 + end)
        for offset in range(days + 1)
        for start, end in _joined(area.minutes_on(first_day + timedelta(days=offset)))
    )


def combined_name(names: Sequence[str]) -> str:
    """Join names, the shared part before `` - `` once.

    ``A - b`` and ``A - c`` give ``A - b, c``; when one of them is the bare shared
    name, ``A`` and ``A - c`` give ``A, c``. Names without a shared part are
    joined as they are.
    """
    parts = [name.partition(" - ") for name in names]
    head = parts[0][0]
    if len(names) == 1 or any(first != head for first, _, _ in parts):
        return ", ".join(names)
    rests = [rest for _, separator, rest in parts if separator]
    if len(rests) < len(names):
        return ", ".join([head, *rests])
    return f"{head} - " + ", ".join(rests)


def describe(area: PaidArea, today: date) -> str:
    """Describe the paid hours of the week from ``today`` in short Dutch: ``ma-vr 9-24``."""
    by_weekday = {
        day.weekday(): _joined(area.minutes_on(day))
        for day in (today + timedelta(days=offset) for offset in range(7))
    }
    week = [by_weekday[weekday] for weekday in range(7)]
    parts: list[str] = []
    first = 0
    while first < 7:
        last = first
        while last + 1 < 7 and week[last + 1] == week[first]:
            last += 1
        if week[first]:
            days = _DAY_NAMES[first] if first == last else f"{_DAY_NAMES[first]}-{_DAY_NAMES[last]}"
            hours = " en ".join(f"{_hour(start)}-{_hour(end)}" for start, end in week[first])
            parts.append(f"{days} {hours}")
        first = last + 1
    return ", ".join(parts) or "geen betaald parkeren"


def _joined(windows: Iterable[tuple[int, int]]) -> list[tuple[int, int]]:
    joined: list[tuple[int, int]] = []
    for start, end in sorted(windows):
        if joined and start <= joined[-1][1]:
            joined[-1] = (joined[-1][0], max(end, joined[-1][1]))
        else:
            joined.append((start, end))
    return joined


def _hour(minutes: int) -> str:
    hour, minute = divmod(minutes, 60)
    return f"{hour}" if not minute else f"{hour}:{minute:02d}"
