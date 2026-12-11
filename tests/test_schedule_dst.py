"""Calendar projection across daylight-saving transitions."""

from __future__ import annotations

import time as host_time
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


@pytest.mark.parametrize(
    ("host_zone", "ha_zone", "query", "weekday", "period"),
    [
        (
            "UTC",
            "America/Los_Angeles",
            (
                datetime(2026, 3, 9, 3, 10, tzinfo=UTC),
                datetime(2026, 3, 9, 3, 50, tzinfo=UTC),
            ),
            6,
            SchedulePeriod(time(20, 20), time(20, 30), 20),
        ),
        (
            "UTC",
            "Europe/Berlin",
            (
                datetime(2026, 3, 28, 23, 10, tzinfo=UTC),
                datetime(2026, 3, 28, 23, 50, tzinfo=UTC),
            ),
            6,
            SchedulePeriod(time(0, 20), time(0, 30), 20),
        ),
        (
            "America/Los_Angeles",
            "UTC",
            (
                datetime(1, 1, 1, 0, 10, tzinfo=UTC),
                datetime(1, 1, 1, 0, 50, tzinfo=UTC),
            ),
            0,
            SchedulePeriod(time(0, 20), time(0, 30), 20),
        ),
    ],
)
async def test_calendar_uses_ha_date_when_host_date_differs(
    hass, fake_bt, monkeypatch, host_zone, ha_zone, query, weekday, period
) -> None:
    """A differing host date must not select the wrong weekday programme."""
    fake_bt.add()
    coordinator = await setup(hass, make_entry(hass))
    await hass.config.async_set_time_zone(ha_zone)
    coordinator.timers.weeks = {"user_timer": [(), (), (), (), (), (), ()]}
    coordinator.timers.weeks["user_timer"][weekday] = (period,)
    try:
        with monkeypatch.context() as host_environment:
            host_environment.setenv("TZ", host_zone)
            host_time.tzset()
            events = await calendar(coordinator).async_get_events(hass, *query)
    finally:
        host_time.tzset()
    assert len(events) == 1
    assert events[0].start.time().replace(tzinfo=None) == period.start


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
