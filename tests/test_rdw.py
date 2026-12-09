from collections.abc import Mapping
from datetime import UTC, date, datetime, timedelta
from typing import Any

import pytest

from pycityvisitorparking.exceptions import RateLimitError
from pycityvisitorparking.provider.rdw import (
    AREA_REGULATIONS,
    FARE_PARTS,
    LOCAL_TZ,
    REGULATIONS,
    SELLING_POINTS,
    TIME_FRAMES,
    RdwPaidParking,
)

# Shaped after Amsterdam's registration of parking machine 18773 (area T14C).
ROWS: dict[str, list[dict[str, Any]]] = {
    SELLING_POINTS: [
        # An ended registration of the same machine in another area is ignored.
        {
            "sellingpointid": "18773",
            "areaid": "OLD",
            "startdatesellingpoint": "20060404",
            "enddatesellingpoint": "20210525",
            "areamanagerid": "363",
        },
        {
            "sellingpointid": "18773",
            "areaid": "T14C",
            "startdatesellingpoint": "20060404",
            "enddatesellingpoint": "29991231",
            "areamanagerid": "363",
        },
    ],
    AREA_REGULATIONS: [
        {
            "areaid": "T14C",
            "regulationid": "BP14C",
            "usageid": "BETAALDP",
            "startdatearearegulation": "20050101000000",
            "enddatearearegulation": "29991231235959",
        },
        {
            "areaid": "T14C",
            "regulationid": "BP14_D0919",
            "usageid": "BETAALDP",
            "startdatearearegulation": "20050101000000",
            "enddatearearegulation": "29991231235959",
        },
        {
            "areaid": "T14C",
            "regulationid": "BP14_D24H",
            "usageid": "BETAALDP",
            "startdatearearegulation": "20120723111558",
            "enddatearearegulation": "20230703000000",
        },
    ],
    REGULATIONS: [
        {
            "regulationid": "BP14C",
            "regulationtype": "B",
            "regulationdesc": "Basistarief TC4 ma-za 09-19",
            "startdateregulation": "20050101",
            "enddateregulation": "29991231",
        },
        # A day card is not the basic regulation.
        {
            "regulationid": "BP14_D0919",
            "regulationtype": "A",
            "regulationdesc": "Dagkaart 0919 tarief4",
            "startdateregulation": "20050101",
            "enddateregulation": "29991231",
        },
    ],
    TIME_FRAMES: [
        *(
            {
                "regulationid": "BP14C",
                "daytimeframe": day,
                "starttimetimeframe": "900",
                "endtimetimeframe": "1900",
                "farecalculationcode": "TC4",
                "startdatetimeframe": "20250711000000",
                "enddatetimeframe": "29991231235959",
            }
            for day in ("MAANDAG", "DINSDAG", "WOENSDAG", "DONDERDAG", "VRIJDAG")
        ),
        # Saturday changes on 1 March 2030: a registered future change applies on its date.
        {
            "regulationid": "BP14C",
            "daytimeframe": "ZATERDAG",
            "starttimetimeframe": "900",
            "endtimetimeframe": "1900",
            "farecalculationcode": "TC4",
            "startdatetimeframe": "20250711000000",
            "enddatetimeframe": "20300301000000",
        },
        {
            "regulationid": "BP14C",
            "daytimeframe": "ZATERDAG",
            "starttimetimeframe": "1000",
            "endtimetimeframe": "2400",
            "farecalculationcode": "TC4",
            "startdatetimeframe": "20300301000000",
            "enddatetimeframe": "29991231235959",
        },
        # Free parking, zero fares and invalid times are not paid.
        {
            "regulationid": "BP14C",
            "daytimeframe": "VRIJPARK",
            "starttimetimeframe": "0",
            "endtimetimeframe": "2400",
            "farecalculationcode": None,
            "startdatetimeframe": "20250711000000",
            "enddatetimeframe": "29991231235959",
        },
        {
            "regulationid": "BP14C",
            "daytimeframe": "ZONDAG",
            "starttimetimeframe": "0",
            "endtimetimeframe": "2400",
            "farecalculationcode": "TC0",
            "startdatetimeframe": "20250711000000",
            "enddatetimeframe": "29991231235959",
        },
        {
            "regulationid": "BP14C",
            "daytimeframe": "ZONDAG",
            "starttimetimeframe": "1900",
            "endtimetimeframe": "900",
            "farecalculationcode": "TC4",
            "startdatetimeframe": "20250711000000",
            "enddatetimeframe": "29991231235959",
        },
    ],
    FARE_PARTS: [
        {
            "farecalculationcode": "TC4",
            "amountfarepart": "0.06983333",
            "startdatefarepart": "20260112",
            "enddatefarepart": "29991231",
        },
        {
            "farecalculationcode": "TC0",
            "amountfarepart": "0.00000000",
            "startdatefarepart": "20050101",
            "enddatefarepart": "29991231",
        },
    ],
}

TODAY = date(2030, 2, 19)  # a Tuesday; its week ends before the Saturday change
NOW = datetime(2030, 2, 19, 9, tzinfo=UTC)


class _OpenData:
    def __init__(self, rows: Mapping[str, list[dict[str, Any]]] | None = None) -> None:
        self.rows = ROWS if rows is None else rows
        self.queries: list[tuple[str, Mapping[str, str]]] = []
        self.error: Exception | None = None

    async def __call__(self, url: str, params: Mapping[str, str]) -> Any:
        dataset = url.rsplit("/", 1)[1].removesuffix(".json")
        self.queries.append((dataset, params))
        if self.error is not None:
            raise self.error
        return self.rows.get(dataset, [])


async def test_machine_schedule_uses_the_basic_paid_regulation_by_date() -> None:
    open_data = _OpenData()
    rdw = RdwPaidParking(open_data, "363")

    await rdw.prefetch(["18773", "4444"], TODAY, NOW)

    lookup = rdw.lookup("18773", TODAY)
    assert lookup.status == "ok"
    assert lookup.area is not None
    assert lookup.area.area_id == "T14C"
    assert lookup.area.regulations == ("Basistarief TC4 ma-za 09-19",)
    # Monday to Saturday paid, Sunday free (zero fare, free parking, invalid range).
    assert lookup.area.week(TODAY) == [*[["0900-1900"]] * 6, []]
    # From 1 March 2030 Saturday runs until midnight.
    assert lookup.area.minutes_on(date(2030, 3, 2)) == [(600, 1440)]
    assert rdw.lookup("4444", TODAY).status == "not_found"
    # One query per dataset, scoped to the area manager and the machines.
    assert [dataset for dataset, _ in open_data.queries] == [
        SELLING_POINTS,
        AREA_REGULATIONS,
        REGULATIONS,
        TIME_FRAMES,
        FARE_PARTS,
    ]
    assert open_data.queries[0][1]["$where"] == (
        "areamanagerid='363' AND sellingpointid in('18773','4444')"
    )


async def test_lookups_are_cached_for_the_day() -> None:
    open_data = _OpenData()
    rdw = RdwPaidParking(open_data, "363")

    await rdw.prefetch(["18773"], TODAY, NOW)
    await rdw.prefetch(["18773"], TODAY, NOW + timedelta(hours=5))
    assert len(open_data.queries) == 5
    # Not yet fetched for tomorrow; non-numeric ids are never sent.
    assert rdw.lookup("18773", TODAY + timedelta(days=1)).status == "unavailable"
    await rdw.prefetch(["18773", "x'1"], TODAY + timedelta(days=1), NOW + timedelta(days=1))
    assert len(open_data.queries) == 10
    assert "x'1" not in open_data.queries[5][1]["$where"]


async def test_failure_is_reported_and_retried_after_the_backoff() -> None:
    open_data = _OpenData()
    open_data.error = RateLimitError("Too many requests.")
    rdw = RdwPaidParking(open_data, "363")

    await rdw.prefetch(["18773"], TODAY, NOW)
    assert rdw.lookup("18773", TODAY).status == "unavailable"
    assert rdw.lookup("18773", TODAY).error == "RateLimitError"

    open_data.error = None
    await rdw.prefetch(["18773"], TODAY, NOW + timedelta(minutes=30))
    assert len(open_data.queries) == 1
    await rdw.prefetch(["18773"], TODAY, NOW + timedelta(hours=1))
    assert rdw.lookup("18773", TODAY).status == "ok"
    assert rdw.lookup("18773", TODAY).error is None


@pytest.mark.parametrize(
    "rows",
    [
        # The area has no paid parking regulation.
        {**ROWS, AREA_REGULATIONS: []},
        # Only a day card.
        {**ROWS, REGULATIONS: ROWS[REGULATIONS][1:]},
    ],
)
async def test_known_area_without_basic_regulation_has_no_paid_time(
    rows: dict[str, list[dict[str, Any]]],
) -> None:
    rdw = RdwPaidParking(_OpenData(rows), "363")

    await rdw.prefetch(["18773"], TODAY, NOW)

    lookup = rdw.lookup("18773", TODAY)
    assert lookup.status == "ok"
    assert lookup.area is not None
    assert lookup.area.frames == ()


@pytest.mark.parametrize(
    "old_end",
    [
        # The old registration ends when the new one starts.
        "20310101",
        # The old registration stays open; the newer one takes over when it starts.
        "29991231",
    ],
)
async def test_future_registration_applies_from_its_own_date(old_end: str) -> None:
    """A machine moving to another area in 2031 keeps today's area until then."""
    days = ("MAANDAG", "DINSDAG", "WOENSDAG", "DONDERDAG", "VRIJDAG", "ZATERDAG", "ZONDAG")
    rows = {
        **ROWS,
        SELLING_POINTS: [
            {
                "sellingpointid": "18773",
                "areaid": "T14C",
                "startdatesellingpoint": "20060404",
                "enddatesellingpoint": old_end,
            },
            {
                "sellingpointid": "18773",
                "areaid": "T99X",
                "startdatesellingpoint": "20310101",
                "enddatesellingpoint": "29991231",
            },
        ],
        AREA_REGULATIONS: [
            *ROWS[AREA_REGULATIONS],
            {
                "areaid": "T99X",
                "regulationid": "BP99",
                "usageid": "BETAALDP",
                "startdatearearegulation": "20050101000000",
                "enddatearearegulation": "29991231235959",
            },
        ],
        REGULATIONS: [
            *ROWS[REGULATIONS],
            {
                "regulationid": "BP99",
                "regulationtype": "B",
                "regulationdesc": "Basistarief ma-zo 10-24",
                "startdateregulation": "20050101",
                "enddateregulation": "29991231",
            },
        ],
        TIME_FRAMES: [
            *ROWS[TIME_FRAMES],
            *(
                {
                    "regulationid": "BP99",
                    "daytimeframe": day,
                    "starttimetimeframe": "1000",
                    "endtimetimeframe": "2400",
                    "farecalculationcode": "TC4",
                    "startdatetimeframe": "20250711000000",
                    "enddatetimeframe": "29991231235959",
                }
                for day in days
            ),
        ],
    }
    rdw = RdwPaidParking(_OpenData(rows), "363")

    await rdw.prefetch(["18773"], TODAY, NOW)

    area = rdw.lookup("18773", TODAY).area
    assert area is not None
    assert (area.area_id, area.regulations) == ("T14C", ("Basistarief TC4 ma-za 09-19",))
    assert area.minutes_on(TODAY) == [(540, 1140)]
    # The last Monday in the old area, and the first one in the new area: only the
    # newer registration's hours, also when the old one never ended.
    assert area.minutes_on(date(2030, 12, 30)) == [(540, 1140)]
    assert area.minutes_on(date(2031, 1, 6)) == [(600, 1440)]


def _frames(regulation: str, days: tuple[str, ...], start: str, end: str, valid_from: str):
    return [
        {
            "regulationid": regulation,
            "daytimeframe": day,
            "starttimetimeframe": start,
            "endtimetimeframe": end,
            "farecalculationcode": "F275",
            "startdatetimeframe": valid_from,
            "enddatetimeframe": "29991231235959",
        }
        for day in days
    ]


def _link(area: str, regulation: str, start: str = "20150916140051", end: str = "29991231235959"):
    return {
        "areaid": area,
        "regulationid": regulation,
        "usageid": "BETAALDP",
        "startdatearearegulation": start,
        "enddatearearegulation": end,
    }


def _regulation(regulation: str, description: str, kind: str = "B") -> dict[str, str]:
    return {
        "regulationid": regulation,
        "regulationtype": kind,
        "regulationdesc": description,
        "startdateregulation": "20150101",
        "enddateregulation": "29991231",
    }


WEEKDAYS_NL = ("MAANDAG", "DINSDAG", "WOENSDAG", "DONDERDAG", "VRIJDAG")
# Shaped after The Hague's zone 10 (areas T10, T10A, ...) in RDW open data.
AREA_ROWS: dict[str, list[dict[str, Any]]] = {
    AREA_REGULATIONS: [
        _link("T10", "R08"),
        _link("T10A", "R10"),
        # An ended link is ignored.
        _link("T10A", "R08", end="20200101000000"),
        # Another zone whose id starts with the same digits.
        _link("T100", "R99"),
        # Only a day card: not listed.
        _link("T10F", "DAY"),
        # Linked from 1 March 2030 on: its hours apply from that date.
        _link("T10G", "R20", start="20300301000000"),
    ],
    REGULATIONS: [
        _regulation("R08", "ma/vr 9/17 2,75"),
        _regulation("R10", "ma/vr 9/24 za 9/17 2,75"),
        _regulation("R99", "ma/zo 0/24 2,75"),
        _regulation("DAY", "dagkaart", kind="A"),
        _regulation("R20", "ma/zo 10/20 2,75"),
    ],
    TIME_FRAMES: [
        *_frames("R08", WEEKDAYS_NL, "900", "1700", "20150916000000"),
        *_frames("R10", WEEKDAYS_NL, "900", "2400", "20150916000000"),
        *_frames("R10", ("ZATERDAG",), "900", "1700", "20150916000000"),
        *_frames("R99", (*WEEKDAYS_NL, "ZATERDAG", "ZONDAG"), "0", "2400", "20150916000000"),
        *_frames("R20", (*WEEKDAYS_NL, "ZATERDAG", "ZONDAG"), "1000", "2000", "20150916000000"),
    ],
    FARE_PARTS: [
        {
            "farecalculationcode": "F275",
            "amountfarepart": "0.04583333",
            "startdatefarepart": "20250101",
            "enddatefarepart": "29991231",
        }
    ],
}


async def test_areas_matching_the_pattern_have_their_basic_paid_hours() -> None:
    open_data = _OpenData(AREA_ROWS)
    rdw = RdwPaidParking(open_data, "518")

    lookup = await rdw.paid_areas("T10", "T10[A-Z]?", TODAY, NOW)

    assert lookup.status == "ok"
    assert [area.area_id for area in lookup.areas] == ["T10", "T10A", "T10G"]
    t10, t10a, t10g = lookup.areas
    assert t10.regulations == ("ma/vr 9/17 2,75",)
    assert t10.week(TODAY) == [*[["0900-1700"]] * 5, [], []]
    assert t10a.regulations == ("ma/vr 9/24 za 9/17 2,75",)
    assert t10a.week(TODAY) == [*[["0900-2400"]] * 5, ["0900-1700"], []]
    # A future link: described, paid only from its own date.
    assert t10g.regulations == ("ma/zo 10/20 2,75",)
    assert t10g.minutes_on(TODAY) == []
    assert t10g.minutes_on(date(2030, 3, 4)) == [(600, 1200)]
    # One query per dataset; the regulations of other zones are not asked for.
    assert [dataset for dataset, _ in open_data.queries] == [
        AREA_REGULATIONS,
        REGULATIONS,
        TIME_FRAMES,
        FARE_PARTS,
    ]
    assert open_data.queries[0][1]["$where"] == (
        "areamanagerid='518' AND areaid like 'T10%' AND usageid='BETAALDP'"
    )
    assert "R99" not in open_data.queries[1][1]["$where"]


async def test_area_windows_are_local_time() -> None:
    lookup = await RdwPaidParking(_OpenData(AREA_ROWS), "518").paid_areas(
        "T10", "T10[A-Z]?", TODAY, NOW
    )

    windows = lookup.areas[0].local_windows(TODAY, 6)

    # Tuesday to Monday: five weekdays, 9:00-17:00 local time (UTC+1 in February).
    assert len(windows) == 5
    start, end = windows[0]
    assert (start, end) == (
        datetime(2030, 2, 19, 9, tzinfo=LOCAL_TZ),
        datetime(2030, 2, 19, 17, tzinfo=LOCAL_TZ),
    )
    assert start.astimezone(UTC) == datetime(2030, 2, 19, 8, tzinfo=UTC)


async def test_areas_are_cached_for_the_day_and_back_off_after_a_failure() -> None:
    open_data = _OpenData(AREA_ROWS)
    rdw = RdwPaidParking(open_data, "518")

    await rdw.paid_areas("T10", "T10[A-Z]?", TODAY, NOW)
    await rdw.paid_areas("T10", "T10[A-Z]?", TODAY, NOW + timedelta(hours=5))
    assert len(open_data.queries) == 4

    open_data.error = RateLimitError("Too many requests.")
    tomorrow = TODAY + timedelta(days=1)
    failed = await rdw.paid_areas("T10", "T10[A-Z]?", tomorrow, NOW + timedelta(days=1))
    assert (failed.status, failed.areas, failed.error) == ("unavailable", (), "RateLimitError")

    open_data.error = None
    later = NOW + timedelta(days=1, minutes=30)
    assert (await rdw.paid_areas("T10", "T10[A-Z]?", tomorrow, later)).status == "unavailable"
    assert len(open_data.queries) == 5
    after_backoff = NOW + timedelta(days=1, hours=1)
    recovered = await rdw.paid_areas("T10", "T10[A-Z]?", tomorrow, after_backoff)
    assert (recovered.status, recovered.error) == ("ok", None)


async def test_no_matching_area_is_not_found() -> None:
    rdw = RdwPaidParking(_OpenData({**AREA_ROWS, AREA_REGULATIONS: [_link("T100", "R99")]}), "518")

    lookup = await rdw.paid_areas("T10", "T10[A-Z]?", TODAY, NOW)

    assert (lookup.status, lookup.areas) == ("not_found", ())
