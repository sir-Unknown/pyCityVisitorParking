from collections.abc import Mapping
from datetime import UTC, date, datetime, timedelta
from typing import Any

import pytest

from pycityvisitorparking.exceptions import RateLimitError
from pycityvisitorparking.provider.rdw import (
    AREA_REGULATIONS,
    FARE_PARTS,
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
