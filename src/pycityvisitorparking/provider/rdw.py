"""Paid parking time frames from RDW Open Data Parkeren.

Municipalities register their paid parking areas, regulations and time frames
in the national parking register (NPR); RDW publishes them as open data. This
module reads the paid parking schedule of parking machines ("selling points")
or of areas of one municipality ("area manager"). It is internal to the library:
providers turn the result into public ``paid_hours``.

A parking machine belongs to an area. The area's paid parking ("BETAALDP")
regulations of the basic type ("B") hold weekly time frames; a frame counts as
paid when its fare has a part above zero. Day cards, events and free parking
frames are left out. Every row has a validity period, so a registered future
change applies from its own date.
"""

from __future__ import annotations

import re
from collections.abc import Awaitable, Callable, Collection, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta, tzinfo
from typing import Any, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from ..exceptions import PyCityVisitorParkingError

RDW_RESOURCE_URL = "https://opendata.rdw.nl/resource/{dataset}.json"
# Dataset ids of Open Data Parkeren.
SELLING_POINTS = "fk68-nf2y"  # VERKOOPPUNT: parking machine -> area
AREA_REGULATIONS = "qtex-qwd8"  # GEBIED REGELING: area -> regulation
REGULATIONS = "yefi-qfiq"  # REGELING: regulation type and description
TIME_FRAMES = "ixf8-gtwq"  # TIJDVAK: weekly time frames of a regulation
FARE_PARTS = "534e-5vdg"  # TARIEFDEEL: amounts of a fare

PAID_PARKING_USAGE = "BETAALDP"
BASIC_REGULATION = "B"
WEEKDAYS: Mapping[str, int] = {
    "MAANDAG": 0,
    "DINSDAG": 1,
    "WOENSDAG": 2,
    "DONDERDAG": 3,
    "VRIJDAG": 4,
    "ZATERDAG": 5,
    "ZONDAG": 6,
}
_QUERY_LIMIT = "5000"
# After a failed lookup, wait this long before asking again (rate limits, outages).
FAILURE_BACKOFF = timedelta(hours=1)
# Time frames are Dutch local time.
LOCAL_TZ: tzinfo
try:
    LOCAL_TZ = ZoneInfo("Europe/Amsterdam")
except ZoneInfoNotFoundError:  # pragma: no cover - tzdata missing
    LOCAL_TZ = UTC

FetchJson = Callable[[str, Mapping[str, str]], Awaitable[Any]]
LookupStatus = Literal["ok", "not_found", "unavailable"]


@dataclass(frozen=True, slots=True)
class TimeFrame:
    """One paid weekly time frame, in minutes after midnight (1440 is midnight)."""

    weekday: int
    start_minute: int
    end_minute: int
    valid_from: date
    # Exclusive; None when the frame has no end.
    valid_until: date | None

    def applies_on(self, day: date) -> bool:
        return (
            day.weekday() == self.weekday
            and self.valid_from <= day
            and (self.valid_until is None or day < self.valid_until)
        )


@dataclass(frozen=True, slots=True)
class PaidArea:
    """The paid parking schedule of one area."""

    area_id: str
    regulations: tuple[str, ...]
    frames: tuple[TimeFrame, ...]

    def minutes_on(self, day: date) -> list[tuple[int, int]]:
        """Return the paid (start, end) minutes on ``day``, sorted."""
        return sorted(
            {
                (frame.start_minute, frame.end_minute)
                for frame in self.frames
                if frame.applies_on(day)
            }
        )

    def week(self, day: date) -> list[list[str]]:
        """Return the weekly schedule around ``day`` as ``HHMM-HHMM``; index 0 is Monday."""
        monday = day - timedelta(days=day.weekday())
        return [
            [
                f"{_clock(start)}-{_clock(end)}"
                for start, end in self.minutes_on(monday + timedelta(days=offset))
            ]
            for offset in range(7)
        ]

    def local_windows(self, first_day: date, days: int) -> list[tuple[datetime, datetime]]:
        """Return the paid windows of ``first_day`` and the ``days`` after it, in local time."""
        windows: list[tuple[datetime, datetime]] = []
        for offset in range(days + 1):
            day = first_day + timedelta(days=offset)
            midnight = datetime.combine(day, time(), tzinfo=LOCAL_TZ)
            windows.extend(
                (midnight + timedelta(minutes=start), midnight + timedelta(minutes=end))
                for start, end in self.minutes_on(day)
            )
        return windows


@dataclass(frozen=True, slots=True)
class Lookup:
    status: LookupStatus
    area: PaidArea | None = None
    # Exception type of the failed lookup, for diagnostics.
    error: str | None = None


@dataclass(frozen=True, slots=True)
class AreasLookup:
    status: LookupStatus
    # Sorted by area id.
    areas: tuple[PaidArea, ...] = ()
    # Exception type of the failed lookup, for diagnostics.
    error: str | None = None


@dataclass(slots=True)
class RdwPaidParking:
    """Look up and cache the paid parking schedules of parking machines or areas.

    Results are kept for the local day they were fetched on; machines that are
    not cached are fetched together, in five requests, and the areas of one
    ``paid_areas`` call in four. After a failure nothing is asked for
    ``FAILURE_BACKOFF``.
    """

    fetch_json: FetchJson
    area_manager_id: str
    _cache: dict[str, tuple[date, PaidArea | None]] = field(default_factory=dict)
    _area_cache: dict[tuple[str, str], tuple[date, tuple[PaidArea, ...]]] = field(
        default_factory=dict
    )
    _retry_at: datetime | None = None
    _error: str | None = None

    async def prefetch(self, selling_point_ids: Iterable[str], today: date, now: datetime) -> None:
        """Fetch the machines that are not cached for ``today``; failures are kept quiet."""
        missing = sorted(
            {
                machine
                for machine in selling_point_ids
                if machine.isascii()
                and machine.isdigit()
                and self._cache.get(machine, (None, None))[0] != today
            }
        )
        if not missing or (self._retry_at is not None and now < self._retry_at):
            return
        try:
            areas = await self._fetch(missing, today)
        except PyCityVisitorParkingError as exc:
            self._error = type(exc).__name__
            self._retry_at = now + FAILURE_BACKOFF
            return
        self._error = None
        self._retry_at = None
        for machine in missing:
            self._cache[machine] = (today, areas.get(machine))

    def lookup(self, selling_point_id: str, today: date) -> Lookup:
        cached_on, area = self._cache.get(selling_point_id, (None, None))
        if cached_on == today:
            return Lookup("ok", area) if area is not None else Lookup("not_found")
        return Lookup("unavailable", error=self._error)

    async def paid_areas(
        self, prefix: str, pattern: str, today: date, now: datetime
    ) -> AreasLookup:
        """Return the paid areas whose id starts with ``prefix`` and matches ``pattern``.

        The paid parking links of the areas starting with ``prefix`` are asked for;
        ``pattern``, a regular expression matched against the whole area id, then
        picks the areas, so ``T10[A-Z]?`` keeps ``T10`` and ``T10A`` but not ``T100``.
        Areas without a basic paid parking regulation are left out. The result is
        kept for ``today``; a failure is kept quiet and reported as ``unavailable``.
        """
        key = (prefix, pattern)
        cached = self._area_cache.get(key)
        if cached is None or cached[0] != today:
            if self._retry_at is not None and now < self._retry_at:
                return AreasLookup("unavailable", error=self._error)
            try:
                areas = await self._fetch_areas(prefix, re.compile(pattern), today)
            except PyCityVisitorParkingError as exc:
                self._error = type(exc).__name__
                self._retry_at = now + FAILURE_BACKOFF
                return AreasLookup("unavailable", error=self._error)
            self._error = None
            self._retry_at = None
            cached = self._area_cache[key] = (today, areas)
        return AreasLookup("ok", cached[1]) if cached[1] else AreasLookup("not_found")

    async def _fetch_areas(
        self, prefix: str, pattern: re.Pattern[str], today: date
    ) -> tuple[PaidArea, ...]:
        """Return the paid areas matching ``prefix`` and ``pattern``, sorted by id.

        An area's link to a regulation has its own validity; the time frames are
        clipped to it. The regulations are those linked today, else the next ones.
        """
        manager = _literal(self.area_manager_id)
        found = await self._area_links(manager, f"areaid like {_literal(prefix + '%')}", today)
        links_by_area = {area: links for area, links in found.items() if pattern.fullmatch(area)}
        descriptions, frames_by_regulation = await self._basic_regulations(
            manager, _regulation_ids(links_by_area), today
        )
        areas: list[PaidArea] = []
        for area, links in sorted(links_by_area.items()):
            basic = [
                (period, regulation) for period, regulation in links if regulation in descriptions
            ]
            if not basic:
                continue
            current = [link for link in basic if _covers(link[0], today)] or basic
            areas.append(
                PaidArea(
                    area_id=area,
                    regulations=tuple(
                        descriptions[regulation]
                        for regulation in sorted({regulation for _, regulation in current})
                    ),
                    frames=tuple(_area_frames(basic, frames_by_regulation)),
                )
            )
        return tuple(areas)

    async def _fetch(self, selling_point_ids: Collection[str], today: date) -> dict[str, PaidArea]:
        """Return the paid area of each known machine.

        A machine's registration in an area and an area's link to a regulation each
        have their own validity; the time frames are clipped to both, so a future
        registration or link applies from its own date, not today.
        """
        manager = _literal(self.area_manager_id)
        points = await self._query(
            SELLING_POINTS,
            f"areamanagerid={manager} AND sellingpointid in({_literals(selling_point_ids)})",
        )
        registrations: dict[str, list[tuple[_Period, str]]] = {}
        for row in points:
            point, area = _text(row, "sellingpointid"), _text(row, "areaid")
            period = _validity(row, "startdatesellingpoint", "enddatesellingpoint", today)
            if point and area and period is not None:
                registrations.setdefault(point, []).append((period, area))
        if not registrations:
            return {}
        area_ids = sorted({area for periods in registrations.values() for _, area in periods})
        found = await self._area_links(manager, f"areaid in({_literals(area_ids)})", today)
        links_by_area = {area: found.get(area, []) for area in area_ids}
        descriptions, frames_by_regulation = await self._basic_regulations(
            manager, _regulation_ids(links_by_area), today
        )
        areas: dict[str, PaidArea] = {}
        for point, registered in registrations.items():
            periods = _by_precedence(registered)
            if not periods:
                continue
            frames = [
                frame
                for point_period, area in periods
                for frame in _area_frames(links_by_area[area], frames_by_regulation, point_period)
            ]
            # The area and regulations that apply today, else the next ones.
            current_period, current_area = min(
                periods, key=lambda item: (not _covers(item[0], today), item[0][0])
            )
            regulations = sorted(
                {
                    regulation
                    for period, regulation in links_by_area[current_area]
                    if regulation in descriptions
                    and _overlaps(period, current_period)
                    and (_covers(period, today) or not _covers(current_period, today))
                }
            )
            areas[point] = PaidArea(
                area_id=current_area,
                regulations=tuple(descriptions[regulation] for regulation in regulations),
                frames=tuple(frames),
            )
        return areas

    async def _area_links(
        self, manager: str, areas: str, today: date
    ) -> dict[str, list[tuple[_Period, str]]]:
        """Return the paid parking regulations of the areas meeting the ``areas`` condition.

        Each link comes with its validity; ended links are left out.
        """
        rows = await self._query(
            AREA_REGULATIONS,
            f"areamanagerid={manager} AND {areas} AND usageid={_literal(PAID_PARKING_USAGE)}",
        )
        links: dict[str, list[tuple[_Period, str]]] = {}
        for row in rows:
            area, regulation = _text(row, "areaid"), _text(row, "regulationid")
            period = _validity(row, "startdatearearegulation", "enddatearearegulation", today)
            if area and regulation and period is not None:
                links.setdefault(area, []).append((period, regulation))
        return links

    async def _basic_regulations(
        self, manager: str, regulation_ids: list[str], today: date
    ) -> tuple[dict[str, str], dict[str, list[TimeFrame]]]:
        """Return the descriptions and paid time frames of the basic regulations."""
        if not regulation_ids:
            return {}, {}
        rows = await self._query(
            REGULATIONS,
            f"areamanagerid={manager} AND regulationid in({_literals(regulation_ids)})",
        )
        descriptions = {
            regulation: _text(row, "regulationdesc") or regulation
            for row in rows
            if (regulation := _text(row, "regulationid"))
            and _text(row, "regulationtype") == BASIC_REGULATION
            and _valid_start(row, "startdateregulation", "enddateregulation", today) is not None
        }
        if not descriptions:
            return {}, {}
        frame_rows = await self._query(
            TIME_FRAMES,
            f"areamanagerid={manager} AND regulationid in({_literals(sorted(descriptions))})",
        )
        fares = sorted({fare for row in frame_rows if (fare := _text(row, "farecalculationcode"))})
        paid_fares = await self._paid_fares(manager, fares, today) if fares else set()
        frames: dict[str, list[TimeFrame]] = {regulation: [] for regulation in descriptions}
        for row in frame_rows:
            regulation = _text(row, "regulationid")
            frame = _time_frame(row)
            if (
                regulation in frames
                and frame is not None
                and _text(row, "farecalculationcode") in paid_fares
            ):
                frames[regulation].append(frame)
        return descriptions, frames

    async def _paid_fares(self, manager: str, fares: list[str], today: date) -> set[str]:
        """Return the fares that charge more than zero today."""
        rows = await self._query(
            FARE_PARTS,
            f"areamanagerid={manager} AND farecalculationcode in({_literals(fares)})",
        )
        return {
            fare
            for row in rows
            if (fare := _text(row, "farecalculationcode"))
            and _amount(row.get("amountfarepart")) > 0
            and _valid_start(row, "startdatefarepart", "enddatefarepart", today) is not None
        }

    async def _query(self, dataset: str, where: str) -> list[dict[str, Any]]:
        data = await self.fetch_json(
            RDW_RESOURCE_URL.format(dataset=dataset),
            {"$where": where, "$limit": _QUERY_LIMIT},
        )
        if not isinstance(data, list):
            return []
        return [row for row in data if isinstance(row, dict)]


def _literal(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def _literals(values: Iterable[str]) -> str:
    return ",".join(_literal(value) for value in values)


def _text(row: Mapping[str, Any], key: str) -> str | None:
    value = row.get(key)
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _date(value: Any) -> date | None:
    """Parse ``YYYYMMDD`` or ``YYYYMMDDhhmmss`` into a date."""
    text = str(value).strip() if value is not None else ""
    if len(text) < 8 or not text[:8].isdigit():
        return None
    try:
        return date(int(text[:4]), int(text[4:6]), int(text[6:8]))
    except ValueError:
        return None


# A validity period: start, and exclusive end (None when open-ended).
_Period = tuple[date, date | None]


def _validity(row: Mapping[str, Any], start_key: str, end_key: str, today: date) -> _Period | None:
    """Return the validity of a row that applies today or later, else None.

    Rows that start in the future are kept: their own dates decide when they apply.
    """
    start = _date(row.get(start_key))
    if start is None:
        return None
    end = _date(row.get(end_key))
    if end is not None and end <= today:
        return None
    return start, end


def _valid_start(row: Mapping[str, Any], start_key: str, end_key: str, today: date) -> date | None:
    """Return the start of a row that is valid today or later, else None."""
    period = _validity(row, start_key, end_key, today)
    return period[0] if period is not None else None


def _covers(period: _Period, day: date) -> bool:
    start, end = period
    return start <= day and (end is None or day < end)


def _overlaps(first: _Period, second: _Period) -> bool:
    return (first[1] is None or second[0] < first[1]) and (
        second[1] is None or first[0] < second[1]
    )


def _clip(frame: TimeFrame, *periods: _Period) -> TimeFrame | None:
    """Return ``frame`` limited to every period, or None when nothing is left."""
    valid_from = max([frame.valid_from, *(start for start, _ in periods)])
    ends = [end for end in (frame.valid_until, *(end for _, end in periods)) if end is not None]
    valid_until = min(ends) if ends else None
    if valid_until is not None and valid_until <= valid_from:
        return None
    return TimeFrame(frame.weekday, frame.start_minute, frame.end_minute, valid_from, valid_until)


def _regulation_ids(links_by_area: Mapping[str, list[tuple[_Period, str]]]) -> list[str]:
    return sorted({regulation for links in links_by_area.values() for _, regulation in links})


def _area_frames(
    links: list[tuple[_Period, str]],
    frames_by_regulation: Mapping[str, list[TimeFrame]],
    *periods: _Period,
) -> list[TimeFrame]:
    """Return the paid time frames of an area's regulation links.

    Each frame is limited to its link's validity and to ``periods``.
    """
    return [
        clipped
        for link_period, regulation in links
        for frame in frames_by_regulation.get(regulation, ())
        if (clipped := _clip(frame, *periods, link_period)) is not None
    ]


def _by_precedence(registrations: list[tuple[_Period, str]]) -> list[tuple[_Period, str]]:
    """Return registrations that do not overlap: a newer one ends the one before it.

    Each registration applies from its start until the next newer registration
    starts, or its own end when that comes first. Of registrations with the same
    start, the last one listed applies.
    """
    ordered = sorted(registrations, key=lambda item: item[0][0])
    result: list[tuple[_Period, str]] = []
    for index, ((start, end), area) in enumerate(ordered):
        if index + 1 < len(ordered):
            next_start = ordered[index + 1][0][0]
            end = next_start if end is None else min(end, next_start)
        if end is None or start < end:
            result.append(((start, end), area))
    return result


def _time_frame(row: Mapping[str, Any]) -> TimeFrame | None:
    weekday = WEEKDAYS.get(_text(row, "daytimeframe") or "")
    start = _minutes(row.get("starttimetimeframe"))
    end = _minutes(row.get("endtimetimeframe"))
    valid_from = _date(row.get("startdatetimeframe"))
    if weekday is None or start is None or end is None or valid_from is None or end <= start:
        return None
    return TimeFrame(weekday, start, end, valid_from, _date(row.get("enddatetimeframe")))


def _minutes(value: Any) -> int | None:
    """Parse ``HMM``/``HHMM`` clock values; ``2400`` is the end of the day."""
    text = str(value).strip() if value is not None else ""
    if not 1 <= len(text) <= 4 or not text.isascii() or not text.isdigit():
        return None
    hour, minute = divmod(int(text), 100)
    if minute > 59 or hour > 24 or (hour == 24 and minute):
        return None
    return hour * 60 + minute


def _amount(value: Any) -> float:
    try:
        return float(value)
    except TypeError, ValueError:
        return 0.0


def _clock(minutes: int) -> str:
    return f"{minutes // 60:02d}{minutes % 60:02d}"
