"""Tests for the demo provider's reservation target behavior."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from pycityvisitorparking.exceptions import ErrorCode, NotFoundError, ValidationError
from pycityvisitorparking.models import Balance, ReservationTarget
from pycityvisitorparking.provider.demo import Provider
from pycityvisitorparking.provider.loader import ProviderManifest

# Friday 13 November 2026, 10:00 in Amsterdam.
NOW = datetime(2026, 11, 13, 9, 0, tzinfo=UTC)


def _provider(city: str) -> Provider:
    provider = Provider(
        object(),  # type: ignore[arg-type]
        ProviderManifest(
            id="demo",
            name="Demo",
            favorite_update_fields=("license_plate", "name"),
            reservation_update_fields=("start_time", "end_time"),
            balance_units=("EURO", "MINUTE"),
            reservation_target_selection="list",
        ),
    )
    provider.set_request_context(city)
    provider._now = lambda: NOW  # type: ignore[method-assign]
    return provider


@pytest.mark.asyncio
async def test_unknown_ids_are_invalid_input() -> None:
    """The demo refuses an unknown ID like the real providers and changes nothing."""
    provider = _provider("Den Haag Demo")
    await provider.add_favorite("AB12CD", name="Car")
    reservations = await provider.list_reservations()
    favorites = await provider.list_favorites()
    later = NOW + timedelta(hours=1)

    with pytest.raises(ValidationError, match="reservation_id was not found"):
        await provider.update_reservation("missing", end_time=later)
    with pytest.raises(ValidationError, match="reservation_id was not found"):
        await provider.end_reservation("missing", end_time=later)
    with pytest.raises(ValidationError, match="favorite_id was not found"):
        await provider.update_favorite("missing", name="x")
    with pytest.raises(ValidationError, match="favorite_id was not found"):
        await provider.remove_favorite("missing")

    assert await provider.list_reservations() == reservations
    assert await provider.list_favorites() == favorites
    await provider.remove_favorite("AB12CD")
    assert "AB12CD" not in [favorite.id for favorite in await provider.list_favorites()]


@pytest.mark.asyncio
async def test_rotterdam_demo_targets_have_their_own_paid_hours() -> None:
    provider = _provider("Rotterdam Demo")
    targets = await provider.list_reservation_targets()
    assert [target.id for target in targets] == ["10", "630", "632"]
    zone_10, zone_630, zone_632 = targets

    def windows(target: ReservationTarget, count: int) -> list[tuple[str, str]]:
        return [(w.start_time, w.end_time) for w in target.paid_hours[:count]]

    # Friday to Sunday; local times are UTC+1. Zone 10 is paid until 01:00 on Friday
    # and Saturday, 630 has shorter days, 632 is free on Sunday.
    assert windows(zone_10, 3) == [
        ("2026-11-13T08:00:00Z", "2026-11-14T00:00:00Z"),
        ("2026-11-14T08:00:00Z", "2026-11-15T00:00:00Z"),
        ("2026-11-15T11:00:00Z", "2026-11-15T22:00:00Z"),
    ]
    assert windows(zone_630, 3) == [
        ("2026-11-13T08:00:00Z", "2026-11-13T20:00:00Z"),
        ("2026-11-14T08:00:00Z", "2026-11-14T20:00:00Z"),
        ("2026-11-15T12:00:00Z", "2026-11-15T17:00:00Z"),
    ]
    assert windows(zone_632, 3) == [
        ("2026-11-13T07:00:00Z", "2026-11-13T17:00:00Z"),
        ("2026-11-14T09:00:00Z", "2026-11-14T16:00:00Z"),
        ("2026-11-16T07:00:00Z", "2026-11-16T17:00:00Z"),
    ]
    assert (await provider.get_permit()).paid_hours == zone_10.paid_hours


@pytest.mark.asyncio
async def test_rotterdam_demo_keeps_the_running_overnight_window() -> None:
    provider = _provider("Rotterdam Demo")
    # Saturday 14 November 00:30 in Amsterdam: Friday's window (until 01:00) still runs.
    provider._now = lambda: datetime(2026, 11, 13, 23, 30, tzinfo=UTC)  # type: ignore[method-assign]
    zone_10 = (await provider.list_reservation_targets())[0]
    first = zone_10.paid_hours[0]
    assert (first.start_time, first.end_time) == (
        "2026-11-13T08:00:00Z",
        "2026-11-14T00:00:00Z",
    )


@pytest.mark.asyncio
async def test_rotterdam_demo_books_in_the_requested_or_default_target() -> None:
    provider = _provider("Rotterdam Demo")
    start, end = NOW + timedelta(hours=1), NOW + timedelta(hours=2)
    chosen = await provider.start_reservation("AB12CD", start, end, reservation_target_id="630")
    default = await provider.start_reservation("AB12CD", start, end)
    assert (chosen.reservation_target_id, default.reservation_target_id) == ("630", "10")
    with pytest.raises(ValidationError):
        await provider.start_reservation("AB12CD", start, end, reservation_target_id="999")
    reservations = await provider.list_reservations()
    assert {r.reservation_target_id for r in reservations} >= {"630", "10"}


@pytest.mark.asyncio
async def test_rotterdam_demo_account_has_two_permits_selected_by_permit_id() -> None:
    provider = _provider("Rotterdam Demo")
    permits = await provider.list_permits()
    assert [(p.id, p.name) for p in permits] == [
        ("demo-permit", "Own permit"),
        ("demo-permit-shared", "Shared permit"),
    ]
    # Without permit_id the first permit is used, so existing demo entries keep theirs.
    assert (await provider.get_permit()).id == "demo-permit"

    await provider.login(username="demo", password="demo", permit_id="demo-permit-shared")
    permit, reservations, _favorites, targets = await provider.fetch_all()
    assert (permit.id, permit.balances) == ("demo-permit-shared", [Balance(600, "MINUTE")])
    assert [target.id for target in targets] == ["700", "701"]
    assert [reservation.id for reservation in reservations] == ["rot-3"]
    booked = await provider.start_reservation(
        "AB12CD", NOW + timedelta(hours=1), NOW + timedelta(hours=2)
    )
    assert booked.reservation_target_id == "700"


@pytest.mark.asyncio
async def test_demo_permit_that_does_not_exist_is_not_replaced() -> None:
    provider = _provider("Rotterdam Demo")
    await provider.login(username="demo", password="demo", permit_id="gone")
    with pytest.raises(NotFoundError) as err:
        await provider.fetch_all()
    assert err.value.error_code == ErrorCode.PERMIT_NOT_FOUND


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("start", "booked_start"),
    [
        (NOW - timedelta(minutes=5), "2026-11-13T09:00:00Z"),
        (NOW, "2026-11-13T09:00:00Z"),
        (NOW + timedelta(minutes=10), "2026-11-13T09:10:00Z"),
    ],
    ids=["past", "now", "later"],
)
async def test_start_reservation_start_now_starts_at_the_current_time(
    start: datetime, booked_start: str
) -> None:
    provider = _provider("Den Haag Demo")
    reservation = await provider.start_reservation("AB12CD", start, NOW + timedelta(hours=1))
    assert reservation.start_time == booked_start


@pytest.mark.asyncio
async def test_amsterdam_demo_books_at_its_default_parking_machine() -> None:
    provider = _provider("Amsterdam Demo")

    targets = await provider.list_reservation_targets()
    permit = await provider.get_permit()
    reservation = await provider.start_reservation(
        "AB12CD", NOW + timedelta(hours=1), NOW + timedelta(hours=2)
    )

    assert [target.id for target in targets] == ["19850"]
    assert permit.balances == [Balance(2700, "MINUTE"), Balance(25.0, "EURO")]
    assert permit.paid_hours == targets[0].paid_hours
    # Friday paid until midnight; Sunday (15 November) only from noon.
    assert permit.paid_hours[0].start_time == "2026-11-13T08:00:00Z"
    assert permit.paid_hours[0].end_time == "2026-11-13T23:00:00Z"
    assert permit.paid_hours[2].start_time == "2026-11-15T11:00:00Z"
    assert reservation.reservation_target_id == "19850"
    assert {r.reservation_target_id for r in await provider.list_reservations()} == {"19850"}


@pytest.mark.asyncio
async def test_amsterdam_demo_accepts_any_parking_machine_number() -> None:
    provider = _provider("Amsterdam Demo")

    reservation = await provider.start_reservation(
        "AB12CD", NOW + timedelta(hours=1), NOW + timedelta(hours=2), reservation_target_id="2222"
    )

    assert provider.info.reservation_target_selection == "free_input"
    assert reservation.reservation_target_id == "2222"
    with pytest.raises(ValidationError):
        await provider.start_reservation(
            "AB12CD",
            NOW + timedelta(hours=1),
            NOW + timedelta(hours=2),
            reservation_target_id="abc",
        )
    assert _provider("Rotterdam Demo").info.reservation_target_selection == "list"
    # The machine of the new reservation is listed after the default, with its own hours.
    targets = await provider.list_reservation_targets()
    assert [target.id for target in targets] == ["19850", "2222"]
    assert targets[1] == await provider.get_reservation_target("2222")
    assert targets[1].paid_hours[0].end_time == "2026-11-13T20:00:00Z"


@pytest.mark.asyncio
async def test_get_reservation_target_looks_up_listed_targets() -> None:
    provider = _provider("Rotterdam Demo")

    assert (await provider.get_reservation_target("630")).id == "630"
    with pytest.raises(ValidationError):
        await provider.get_reservation_target("999")


@pytest.mark.asyncio
async def test_other_demo_permits_have_no_targets() -> None:
    provider = _provider("Den Haag Demo")
    assert await provider.list_reservation_targets() == []
    assert all(r.reservation_target_id is None for r in await provider.list_reservations())
    with pytest.raises(ValidationError):
        await provider.start_reservation(
            "AB12CD",
            NOW + timedelta(hours=1),
            NOW + timedelta(hours=2),
            reservation_target_id="10",
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("city", "balances"),
    [
        ("Amsterdam Demo", [Balance(2700, "MINUTE"), Balance(25.0, "EURO")]),
        ("Den Haag Demo", [Balance(480, "MINUTE")]),
        ("Groningen Demo", [Balance(237.50, "EURO")]),
        ("Demo", [Balance(100.0, "EURO")]),
    ],
)
async def test_demo_permit_balances(city: str, balances: list[Balance]) -> None:
    provider = _provider(city)
    assert (await provider.get_permit()).balances == balances
