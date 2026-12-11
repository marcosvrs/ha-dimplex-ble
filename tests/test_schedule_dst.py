"""Calendar projection across daylight-saving transitions."""

from __future__ import annotations

from datetime import UTC, datetime, time, timedelta
from zoneinfo import ZoneInfo

import pytest
from test_connection_mode import make_entry, setup
from test_schedule import calendar

from custom_components.dimplex_ble.protocol import SchedulePeriod

pytestmark = pytest.mark.usefixtures("skip_dependencies")


async def test_calendar_dst_gap_fold_and_normal_projection(hass, fake_bt) -> None:
    """Events are valid instant intervals; repeated windows use fold=0."""
    fake_bt.add()
    coordinator = await setup(hass, make_entry(hass))
    zone = ZoneInfo("Europe/Berlin")
    await hass.config.async_set_time_zone(zone.key)
    entity = calendar(coordinator)
    spring_start = datetime(2026, 3, 29, 0, 0, tzinfo=zone)
    spring_end = datetime(2026, 3, 29, 5, 0, tzinfo=zone)

    coordinator.timers.weeks = {
        "user_timer": [
            (),
            (),
            (),
            (),
            (),
            (),
            (SchedulePeriod(time(1, 40), time(2, 10), 20),),
        ]
    }
    spring_events = await entity.async_get_events(hass, spring_start, spring_end)
    assert len(spring_events) == 1
    spring = spring_events[0]
    assert (spring.start.hour, spring.start.minute) == (1, 40)
    assert (spring.end.hour, spring.end.minute) == (3, 0)
    assert spring.summary == "20 °C until 03:00"
    assert spring.end.astimezone(UTC) - spring.start.astimezone(UTC) == timedelta(
        minutes=20
    )

    # One interval exists only in the gap; the other crosses it and is clipped.
    coordinator.timers.weeks["user_timer"][6] = (
        SchedulePeriod(time(2, 10), time(2, 20), 20),
        SchedulePeriod(time(2, 30), time(3, 10), 21),
    )
    gap_events = await entity.async_get_events(hass, spring_start, spring_end)
    assert len(gap_events) == 1
    assert (gap_events[0].start.hour, gap_events[0].start.minute) == (3, 0)
    assert (gap_events[0].end.hour, gap_events[0].end.minute) == (3, 10)

    coordinator.timers.weeks["user_timer"][6] = (
        SchedulePeriod(time(1, 40), time(2, 10), 20),
    )
    fold_start = datetime(2026, 10, 25, 2, 59, tzinfo=zone, fold=1)
    fold_end = datetime(2026, 10, 25, 3, 30, tzinfo=zone)
    fold_events = await entity.async_get_events(hass, fold_start, fold_end)
    normal = await entity.async_get_events(
        hass,
        datetime(2026, 10, 25, 1, 50, tzinfo=zone),
        datetime(2026, 10, 25, 2, 0, tzinfo=zone),
    )
    assert fold_events == []
    assert len(normal) == 1
    assert [
        (
            event.start.hour,
            event.start.minute,
            event.end.hour,
            event.end.minute,
        )
        for event in normal
    ] == [(1, 40, 2, 10)]


async def test_calendar_empty_and_reversed_windows_are_empty(hass, fake_bt) -> None:
    """Calendar windows are empty unless they have positive instant duration."""
    fake_bt.add()
    coordinator = await setup(hass, make_entry(hass))
    zone = ZoneInfo("Europe/Berlin")
    await hass.config.async_set_time_zone(zone.key)
    coordinator.timers.weeks = {
        "user_timer": [
            (),
            (),
            (),
            (),
            (),
            (),
            (SchedulePeriod(time(8), time(9), 20),),
        ]
    }
    entity = calendar(coordinator)
    instant = datetime(2026, 3, 29, 8, 30, tzinfo=zone)
    assert await entity.async_get_events(hass, instant, instant) == []
    assert (
        await entity.async_get_events(hass, instant + timedelta(minutes=1), instant)
        == []
    )
