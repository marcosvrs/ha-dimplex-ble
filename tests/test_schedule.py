"""Read-only timer programme schedules (0/0x1002, ConfigR DayData layout)."""

from __future__ import annotations

import asyncio
from datetime import datetime, time, timedelta
from unittest.mock import AsyncMock, patch

import pytest
import voluptuous as vol
from bleak.exc import BleakError
from conftest import FakeProxy, gatt_failure
from homeassistant.const import EVENT_HOMEASSISTANT_FINAL_WRITE
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from homeassistant.util import dt as dt_util
from pytest_homeassistant.common import async_fire_time_changed
from test_connection_mode import advance, kinds, make_entry, setup

from custom_components.dimplex_ble.const import (
    DOMAIN,
    SCHEDULE_UPDATE_INTERVAL,
    UPDATE_INTERVAL,
)
from custom_components.dimplex_ble.diagnostics import (
    async_get_config_entry_diagnostics,
)
from custom_components.dimplex_ble.errors import HeaterUnavailableError
from custom_components.dimplex_ble.protocol import (
    SCHEDULE,
    SETPOINT,
    SOUND,
    DimplexProtocolError,
    SchedulePeriod,
    encode_schedule_day,
    encode_schedule_request,
    parse_schedule_day,
)

pytestmark = pytest.mark.usefixtures("skip_dependencies")

SCHEDULE_UUID_SUFFIX = "1002"


def record(programme: int, day: int, slots: str) -> bytes:
    """ConfigR factory default records (Constants.cctor), day byte replaced."""
    body = bytes.fromhex(slots)
    return bytes((0, programme, day)) + body + bytes(31 - 3 - len(body))


HOME = "080015001500" + "150015001500" * 3  # 08:00-21:00 21 C, fillers dropped
OUT = "0700081e1500" + "111e16001500" + "160016001500" * 2
USER = "061e091e1500" + "0b000d001500" + "0f0011001500" + "120016001500"


def defaults() -> dict[tuple[int, int], bytes]:
    out = {}
    for day in range(7):
        out[(1, day)] = record(1, day, OUT)
        out[(2, day)] = record(2, day, HOME)
        out[(3, day)] = record(3, day, USER)
    return out


def test_parse_decodes_the_configr_defaults() -> None:
    assert parse_schedule_day(record(2, 0, HOME), 2, 0) == (
        SchedulePeriod(time(8), time(21), 21),
    )
    assert parse_schedule_day(record(1, 4, OUT), 1, 4) == (
        SchedulePeriod(time(7), time(8, 30), 21),
        SchedulePeriod(time(17, 30), time(22), 21),
    )
    assert [p.start for p in parse_schedule_day(record(3, 6, USER), 3, 6)] == [
        time(6, 30),
        time(11),
        time(15),
        time(18),
    ]


def test_fractional_timer_setpoint_is_read_but_not_encoded_for_save() -> None:
    raw = record(3, 0, "061e091e1509" + USER[12:])
    periods = parse_schedule_day(raw, 3, 0)
    assert periods is not None
    assert periods[0].temperature_c == 21.9
    with pytest.raises(DimplexProtocolError, match="Invalid period temperature"):
        encode_schedule_day(3, 0, periods)


def test_parse_sorts_periods_and_keeps_an_empty_day() -> None:
    unsorted = record(3, 1, "120016001400" + "061e091e1300")
    assert [p.temperature_c for p in parse_schedule_day(unsorted, 3, 1)] == [19, 20]
    assert parse_schedule_day(bytes(31)[:1] + bytes((3, 1)) + bytes(28), 3, 1) == ()


def test_encode_rejects_subminute_endpoints_that_would_become_empty() -> None:
    periods = (SchedulePeriod(time(8), time(8, microsecond=1), 21),)
    with pytest.raises(DimplexProtocolError, match="Periods use whole minutes"):
        encode_schedule_day(2, 0, periods)


@pytest.mark.parametrize(
    "value",
    [
        None,
        bytes(31),  # nothing selected yet: programme 0
        record(2, 1, HOME),  # another day
        record(1, 0, HOME),  # another programme
        record(2, 0, HOME)[:30],
        record(2, 0, "190000001500"),  # 25:00 is not a time
        record(2, 0, "150008001500"),  # ends before it starts
        record(2, 0, "08001500150a"),  # not a decimal digit
        record(2, 0, "193c193c1500"),  # invalid equal filler timestamps
        record(2, 0, "0a000c001500" + "08000b001500"),  # unsorted and overlapping
    ],
)
def test_parse_rejects_records_that_are_not_the_requested_day(value) -> None:
    assert parse_schedule_day(value, 2, 0) is None


def test_request_is_never_the_save_form() -> None:
    assert encode_schedule_request(3, 6) == b"\x00\x03\x06"
    with pytest.raises(DimplexProtocolError):
        encode_schedule_request(5, 0)  # Away is not a stored programme
    with pytest.raises(DimplexProtocolError):
        encode_schedule_request(2, 7)


def schedule_writes(proxy: FakeProxy) -> list[bytes]:
    return [
        e[2]
        for e in proxy.events
        if e[0] == "write" and e[1][4:8] == SCHEDULE_UUID_SUFFIX
    ]


def with_schedules(proxy: FakeProxy) -> FakeProxy:
    proxy.services.add((0, 0x1002))
    proxy.values[(0, 0x1002)] = bytes(31)
    proxy.schedule = defaults()
    return proxy


async def test_the_first_poll_reads_all_programmes(hass, fake_bt, freezer) -> None:
    proxy = with_schedules(fake_bt.add())
    entry = make_entry(hass)

    coordinator = await setup(hass, entry)

    writes = schedule_writes(proxy)
    assert len(writes) == 21
    assert {w[0] for w in writes} == {0}  # select only, never save
    assert {w[1] for w in writes} == {1, 2, 3}
    assert list(coordinator.timers.weeks) == [
        "user_timer",
        "home_all_day",
        "out_all_day",
    ]
    assert coordinator.timers.weeks["home_all_day"][6] == (
        SchedulePeriod(time(8), time(21), 21),
    )
    diagnostics = await async_get_config_entry_diagnostics(hass, entry)
    # Only period counts are exported, not the household routine.
    assert diagnostics["schedules"]["home_all_day"][0] == 1
    assert diagnostics["schedules"]["out_all_day"][0] == 2
    text = str(diagnostics["schedules"])
    assert "08:00" not in text and "21C" not in text

    proxy.events.clear()
    # The clock moves, so the timers rescheduled meanwhile fire only when due.
    for delta in (
        SCHEDULE_UPDATE_INTERVAL + timedelta(seconds=1),
        timedelta(seconds=61),
    ):
        freezer.tick(delta)
        async_fire_time_changed(hass)
        await hass.async_block_till_done(wait_background_tasks=True)
    assert len(schedule_writes(proxy)) == 21
    # Inside the polls' own connections: each one is closed again.
    assert kinds(proxy.events).count("connect") == kinds(proxy.events).count(
        "disconnect"
    )


async def test_a_heater_without_schedules_stays_unknown_without_repeated_selectors(
    hass, fake_bt
) -> None:
    proxy = fake_bt.add()
    coordinator = await setup(hass, make_entry(hass))
    timers = coordinator.timers
    assert timers.weeks.get("user_timer") is None
    assert timers.records_due() == ()

    await coordinator.async_refresh()
    assert not schedule_writes(proxy)

    timers.async_mark_due()
    await coordinator.async_refresh()
    assert not schedule_writes(proxy)


async def test_a_failed_schedule_read_keeps_the_last_schedules(hass, fake_bt) -> None:
    proxy = with_schedules(fake_bt.add())
    coordinator = await setup(hass, make_entry(hass))
    before = coordinator.timers.weeks
    proxy.events.clear()

    coordinator.timers.async_mark_due()  # marks only: no traffic of its own
    assert proxy.events == []
    proxy.read_error = HeaterUnavailableError("gone")
    await coordinator.async_refresh()

    assert coordinator.timers.weeks is before

    # The next poll reads every programme again.
    proxy.read_error = None
    proxy.events.clear()
    await coordinator.async_refresh()
    assert len(schedule_writes(proxy)) == 21


async def test_partial_schedule_poll_retains_known_day_and_retries_only_missing(
    hass, fake_bt, freezer
) -> None:
    proxy = with_schedules(fake_bt.add())
    coordinator = await setup(hass, make_entry(hass))
    timers = coordinator.timers
    before = timers.weeks["user_timer"]
    before_read_at = timers.read_at

    wrong_once = True

    def wrong_day(address, payload):
        nonlocal wrong_once
        if address == (0, 0x1002) and payload[:3] == b"\x00\x03\x02" and wrong_once:
            wrong_once = False
            proxy.values[(0, 0x1002)] = record(3, 1, HOME)

    proxy.on_write = wrong_day
    await hass.async_block_till_done(wait_background_tasks=True)
    timers.async_mark_due()
    proxy.events.clear()
    await coordinator.async_refresh()
    assert timers.weeks["user_timer"] == before
    assert timers.read_at == before_read_at
    assert timers._stale == {(3, 2)}
    assert len(schedule_writes(proxy)) == 21

    proxy.on_write = None
    proxy.events.clear()
    freezer.tick(timedelta(minutes=1))
    await coordinator.async_refresh()

    assert timers.weeks["user_timer"][2] == before[2]
    assert timers.read_at > before_read_at
    assert timers._stale == set()
    assert len(schedule_writes(proxy)) == 1


async def test_save_restarts_a_partial_schedule_refresh(hass, fake_bt, freezer) -> None:
    proxy = with_schedules(fake_bt.add())
    entry = make_entry(hass)
    coordinator = await setup(hass, entry)
    timers = coordinator.timers
    before_read_at = timers.read_at

    wrong_once = True

    def wrong_day(address, payload):
        nonlocal wrong_once
        if address == (0, 0x1002) and payload[:3] == b"\x00\x03\x02" and wrong_once:
            wrong_once = False
            proxy.values[(0, 0x1002)] = record(3, 1, HOME)

    proxy.on_write = wrong_day
    timers.async_mark_due()
    await coordinator.async_refresh()
    assert timers._stale == {(3, 2)}
    assert timers.read_at == before_read_at

    proxy.on_write = None
    await timers.async_save("user_timer", {0: SAVED})
    assert timers.read_at == before_read_at
    assert timers._stale == {
        (programme, day) for programme in (1, 2, 3) for day in range(7)
    }

    proxy.events.clear()
    freezer.tick(timedelta(minutes=1))
    await coordinator.async_refresh()

    selectors = [payload for payload in schedule_writes(proxy) if payload[0] == 0]
    assert len(selectors) == 21
    assert len(set(selectors)) == 21
    assert timers.read_at > before_read_at
    assert timers._stale == set()
    assert timers.keeper.backup["user_timer"][0] == SAVED


async def test_mismatched_save_restarts_a_partial_schedule_refresh(
    hass, fake_bt
) -> None:
    proxy = with_schedules(fake_bt.add())
    coordinator = await setup(hass, make_entry(hass))
    timers = coordinator.timers

    def wrong_day(address, payload):
        if address == (0, 0x1002) and payload[:3] == b"\x00\x03\x02":
            proxy.values[(0, 0x1002)] = record(3, 1, HOME)

    proxy.on_write = wrong_day
    timers.async_mark_due()
    await coordinator.async_refresh()
    assert timers._stale == {(3, 2)}

    def mismatch_second_day(address, payload):
        if address == (0, 0x1002) and payload[:3] == b"\x00\x03\x01":
            proxy.values[(0, 0x1002)] = record(3, 1, HOME)

    proxy.on_write = mismatch_second_day
    with pytest.raises(HomeAssistantError):
        await timers.async_save("user_timer", {0: SAVED, 1: SAVED})

    assert timers._stale == {
        (programme, day) for programme in (1, 2, 3) for day in range(7)
    }
    assert timers.keeper.backup["user_timer"][0] == SAVED


@pytest.mark.parametrize("sparse_retry", [False, True])
async def test_an_inflight_schedule_refresh_cannot_overwrite_a_completed_save(
    hass, fake_bt, monkeypatch, sparse_retry
) -> None:
    proxy = with_schedules(fake_bt.add())
    coordinator = await setup(hass, make_entry(hass))
    timers = coordinator.timers
    before = timers.weeks["user_timer"][0]
    original_snapshot = coordinator.link.async_snapshot
    read_finished = asyncio.Event()
    release_poll = asyncio.Event()

    timers.async_mark_due()
    if sparse_retry:
        original_monday = proxy.schedule.pop((3, 0))
        await coordinator.async_refresh()
        assert timers.records_due() == ((3, 0),)
        proxy.schedule[(3, 0)] = original_monday

    async def delayed_snapshot(*args, **kwargs):
        result = await original_snapshot(*args, **kwargs)
        read_finished.set()
        await release_poll.wait()
        return result

    monkeypatch.setattr(coordinator.link, "async_snapshot", delayed_snapshot)
    poll = asyncio.create_task(coordinator.async_refresh())
    await read_finished.wait()

    await timers.async_save("user_timer", {0: ()})
    release_poll.set()
    await poll

    assert before
    assert timers.weeks["user_timer"][0] == ()


async def test_close_rejects_a_schedule_observation_already_in_flight(hass, fake_bt):
    proxy = with_schedules(fake_bt.add())
    coordinator = await setup(hass, make_entry(hass))
    timers = coordinator.timers
    before = timers.weeks
    proxy.schedule[(3, 0)] = record(3, 0, "080015001600" + HOME[12:])
    timers.async_mark_due()
    requested = timers.records_due()
    generation = timers.generation
    _, _, observed = await coordinator.link.async_snapshot(programmes=requested)

    await timers.async_close()
    timers.async_poll_read(observed, requested, generation)

    assert timers.weeks == before


async def test_refresh_notifies_calendars_only_for_changed_days(
    hass, fake_bt, monkeypatch
):
    proxy = with_schedules(fake_bt.add())
    coordinator = await setup(hass, make_entry(hass))
    timers = coordinator.timers
    notifications = []
    monkeypatch.setattr(timers, "_notify", lambda: notifications.append(None))

    timers.async_mark_due()
    await coordinator.async_refresh()
    assert not notifications

    proxy.schedule[(3, 0)] = record(3, 0, "080015001600" + HOME[12:])
    timers.async_mark_due()
    await coordinator.async_refresh()
    assert len(notifications) == 1


async def test_verified_save_after_full_refresh_does_not_repeat_schedule_io(
    hass, fake_bt
):
    proxy = with_schedules(fake_bt.add())
    coordinator = await setup(hass, make_entry(hass))
    await coordinator.timers.async_save("user_timer", {0: SAVED})
    proxy.events.clear()

    await coordinator.async_refresh()
    assert schedule_writes(proxy) == []


async def test_restore_preflight_refusal_preserves_sparse_retry(hass, fake_bt):
    proxy = with_schedules(fake_bt.add())
    coordinator = await setup(hass, make_entry(hass))
    timers = coordinator.timers
    proxy.schedule[(3, 2)] = bytes(31)
    timers.async_mark_due()
    await coordinator.async_refresh()
    assert timers.records_due() == ((3, 2),)
    proxy.events.clear()

    with pytest.raises(ServiceValidationError) as err:
        await timers.async_restore("user_timer")
    assert err.value.translation_key == "schedule_day_unreadable"
    assert all(payload[0] == 0 for payload in schedule_writes(proxy))
    assert timers.records_due() == ((3, 2),)


async def test_per_poll_reads_schedules_inside_the_poll_connection(
    hass, fake_bt
) -> None:
    proxy = with_schedules(fake_bt.add())
    entry = make_entry(hass)

    coordinator = await setup(hass, entry)

    assert kinds(proxy.events).count("connect") == 1
    assert len(schedule_writes(proxy)) == 21
    assert coordinator.timers.weeks["user_timer"][0] is not None

    # Not due: the next poll reads only the snapshot.
    proxy.events.clear()
    await advance(hass, UPDATE_INTERVAL.total_seconds() + 1)
    assert schedule_writes(proxy) == []

    # Due again: read inside the following poll, never in an extra connection.
    proxy.events.clear()
    coordinator.timers.async_mark_due()
    assert proxy.events == []
    await advance(hass, 2 * UPDATE_INTERVAL.total_seconds() + 2)
    assert len(schedule_writes(proxy)) == 21
    assert kinds(proxy.events).count("connect") == 1


# --- calendars --------------------------------------------------------------


def calendar(coordinator, preset="user_timer"):
    from custom_components.dimplex_ble import calendar as platform

    classes = {
        "user_timer": platform.UserTimerCalendar,
        "home_all_day": platform.HomeAllDayCalendar,
        "out_all_day": platform.OutAllDayCalendar,
    }
    return classes[preset](coordinator)


async def test_setup_adds_one_calendar_per_programme(hass, fake_bt) -> None:
    with_schedules(fake_bt.add())
    await setup(hass, make_entry(hass))

    states = {s.entity_id: s.state for s in hass.states.async_all("calendar")}
    assert list(states) == ["calendar.dimplex_panel_heater_am6532_user_timer_schedule"]
    assert set(states.values()) <= {"on", "off"}
    registry = er.async_get(hass)
    for name in ("home_all_day", "out_all_day"):
        entity_id = f"calendar.dimplex_panel_heater_am6532_{name}_schedule"
        assert registry.async_get(entity_id).disabled_by is not None


async def test_calendar_lists_periods_in_the_window(hass, fake_bt) -> None:
    with_schedules(fake_bt.add())
    coordinator = await setup(hass, make_entry(hass))
    zone = dt_util.get_default_time_zone()
    monday = datetime(2026, 11, 23, tzinfo=zone)  # a Monday
    coordinator.timers.weeks["user_timer"][0] = (
        SchedulePeriod(time(5, 30), time(7, 30), 20),
        SchedulePeriod(time(16), time(17), 21),
    )
    entity = calendar(coordinator)

    events = await entity.async_get_events(
        hass, monday + timedelta(hours=7), monday + timedelta(days=1, hours=7)
    )

    assert [(e.start.isoformat(), e.end.isoformat(), e.summary) for e in events] == [
        (
            (monday + timedelta(hours=5, minutes=30)).isoformat(),
            (monday + timedelta(hours=7, minutes=30)).isoformat(),
            "20 °C until 07:30",
        ),
        (
            (monday + timedelta(hours=16)).isoformat(),
            (monday + timedelta(hours=17)).isoformat(),
            "21 °C until 17:00",
        ),
        (  # Tuesday's first default period starts at 06:30
            (monday + timedelta(days=1, hours=6, minutes=30)).isoformat(),
            (monday + timedelta(days=1, hours=9, minutes=30)).isoformat(),
            "21 °C until 09:30",
        ),
    ]
    # Noon on Monday: the next period is 16:00-17:00.
    with patch(
        "custom_components.dimplex_ble.calendar.dt_util.now",
        return_value=monday + timedelta(hours=12),
    ):
        assert entity.event.start == monday + timedelta(hours=16)


async def test_calendar_is_unavailable_until_a_day_was_read(hass, fake_bt) -> None:
    fake_bt.add()  # no schedule characteristic
    coordinator = await setup(hass, make_entry(hass))
    entity = calendar(coordinator, "home_all_day")

    assert entity.available is False
    assert entity.event is None
    coordinator.timers.weeks = {}
    assert entity.available is False
    assert (
        await entity.async_get_events(
            hass, dt_util.now(), dt_util.now() + timedelta(days=7)
        )
        == []
    )


# --- Saving ----------------------------------------------------------------


def test_save_form_matches_what_the_heater_accepted() -> None:
    """Payloads written to AM2086 on 2026-11-25 and read back unchanged."""
    monday = (
        SchedulePeriod(time(17), time(22), 21),
        SchedulePeriod(time(6), time(8), 20),  # sorted on save
    )
    assert encode_schedule_day(3, 0, monday).hex() == (
        "010300" + "060008001400" + "110016001500" + "160016001500" * 2 + "00000000"
    )
    assert encode_schedule_day(3, 1, ()).hex() == (
        "010301" + "000000001500" * 4 + "00000000"
    )


@pytest.mark.parametrize(
    "periods",
    [
        (SchedulePeriod(time(6), time(7), 21),) * 5,
        (SchedulePeriod(time(8), time(8), 21),),
        (SchedulePeriod(time(9), time(8), 21),),
        (SchedulePeriod(time(8, 0, 30), time(9), 21),),
        (SchedulePeriod(time(6), time(9), 21), SchedulePeriod(time(8), time(10), 21)),
        (SchedulePeriod(time(6), time(9), 0),),
    ],
)
def test_save_form_rejects_invalid_days(periods) -> None:
    with pytest.raises(DimplexProtocolError):
        encode_schedule_day(3, 0, periods)


def device_id(hass, entry) -> str:
    [device] = dr.async_entries_for_config_entry(dr.async_get(hass), entry.entry_id)
    return device.id


async def set_schedule(hass, entry, **data) -> None:
    await hass.services.async_call(
        DOMAIN,
        "set_schedule",
        {"device_id": device_id(hass, entry), **data},
        blocking=True,
    )


async def test_set_schedule_saves_each_day_and_reads_it_back(hass, fake_bt) -> None:
    proxy = with_schedules(fake_bt.add())
    entry = make_entry(hass)
    coordinator = await setup(hass, entry)
    proxy.events.clear()

    await set_schedule(
        hass,
        entry,
        programme="user_timer",
        days=["mon", "wed"],
        periods=[
            {"start": "17:00", "end": "22:00", "temperature": 21},
            {"start": "06:30", "end": "08:00", "temperature": 20},
        ],
    )

    writes = schedule_writes(proxy)
    # Each day is read before saving and checked before touching the next day.
    assert [(w[0], w[2]) for w in writes] == [
        (0, 0),
        (1, 0),
        (0, 0),
        (0, 2),
        (1, 2),
        (0, 2),
    ]
    expected = (
        SchedulePeriod(time(6, 30), time(8), 20),
        SchedulePeriod(time(17), time(22), 21),
    )
    week = coordinator.timers.weeks["user_timer"]
    assert week[0] == week[2] == expected
    assert week[1] == parse_schedule_day(record(3, 1, USER), 3, 1)  # untouched


async def test_set_schedule_without_periods_empties_the_days(hass, fake_bt) -> None:
    proxy = with_schedules(fake_bt.add())
    entry = make_entry(hass)
    coordinator = await setup(hass, entry)

    await set_schedule(hass, entry, programme="home_all_day", days=["sun"], periods=[])

    assert coordinator.timers.weeks["home_all_day"][6] == ()
    assert proxy.schedule[(2, 6)][3:] == bytes.fromhex("000000001500" * 4 + "00000000")


async def test_set_schedule_reports_a_day_the_heater_did_not_keep(
    hass, fake_bt
) -> None:
    proxy = with_schedules(fake_bt.add())
    proxy.saves_schedules = False
    entry = make_entry(hass)
    coordinator = await setup(hass, entry)

    with pytest.raises(HomeAssistantError) as err:
        await set_schedule(
            hass,
            entry,
            programme="out_all_day",
            days=["fri"],
            periods=[{"start": "07:00", "end": "09:00", "temperature": 21}],
        )
    assert err.value.translation_key == "schedule_not_saved"
    # The calendar shows what the heater actually holds.
    assert coordinator.timers.weeks["out_all_day"][4] == parse_schedule_day(
        record(1, 4, OUT), 1, 4
    )


async def test_set_schedule_on_a_heater_without_schedules(hass, fake_bt) -> None:
    proxy = with_schedules(fake_bt.add())
    entry = make_entry(hass)
    coordinator = await setup(hass, entry)
    coordinator.timers.weeks = {}

    await set_schedule(hass, entry, programme="user_timer", days=["tue"], periods=[])

    assert coordinator.timers.weeks["user_timer"][1] == ()
    assert coordinator.timers.weeks["user_timer"][0] is None
    assert proxy.schedule[(3, 1)][0] == 0


@pytest.mark.parametrize(
    ("periods", "key"),
    [
        (
            [{"start": "06:00", "end": "07:00", "temperature": 31}],
            "schedule_temperature_out_of_range",
        ),
        (
            [
                {"start": "06:00", "end": "09:00", "temperature": 21},
                {"start": "08:00", "end": "10:00", "temperature": 21},
            ],
            "invalid_schedule",
        ),
    ],
)
async def test_set_schedule_rejects_before_writing(hass, fake_bt, periods, key) -> None:
    proxy = with_schedules(fake_bt.add())
    entry = make_entry(hass)
    await setup(hass, entry)
    proxy.events.clear()

    with pytest.raises(ServiceValidationError) as err:
        await set_schedule(
            hass, entry, programme="user_timer", days=["mon"], periods=periods
        )
    assert err.value.translation_key == key
    assert schedule_writes(proxy) == []


async def test_set_schedule_needs_the_setpoint_range(hass, fake_bt) -> None:
    proxy = with_schedules(fake_bt.add())
    entry = make_entry(hass)
    await setup(hass, entry)
    del proxy.values[(0, 0x1006)]

    period = [{"start": "07:00", "end": "09:00", "temperature": 21}]
    with pytest.raises(ServiceValidationError) as err:
        await set_schedule(
            hass, entry, programme="user_timer", days=["mon"], periods=period
        )
    assert err.value.translation_key == "setpoint_unavailable"

    assert not [w for w in schedule_writes(proxy) if w[0] == 1]
    await set_schedule(hass, entry, programme="user_timer", days=["mon"], periods=[])
    assert parse_schedule_day(proxy.schedule[(3, 0)], 3, 0) == ()


async def test_set_schedule_validates_its_fields(hass, fake_bt) -> None:
    with_schedules(fake_bt.add())
    entry = make_entry(hass)
    await setup(hass, entry)
    for bad in (
        {"programme": "user_timer", "days": ["mon"]},  # periods left out
        {"programme": "away", "days": ["mon"], "periods": []},
        {"programme": "user_timer", "days": [], "periods": []},
        {"programme": "user_timer", "days": ["monday"], "periods": []},
    ):
        with pytest.raises(vol.Invalid):
            await set_schedule(hass, entry, **bad)


@pytest.mark.parametrize(
    "periods", [None, {"start": "07:00", "end": "09:00", "temperature": 21}]
)
async def test_set_schedule_requires_a_list_without_clearing_existing_slots(
    hass, fake_bt, periods
) -> None:
    proxy = with_schedules(fake_bt.add())
    entry = make_entry(hass)
    await setup(hass, entry)
    before = proxy.schedule[(3, 0)]
    proxy.events.clear()

    with pytest.raises(vol.Invalid):
        await set_schedule(
            hass, entry, programme="user_timer", days=["mon"], periods=periods
        )

    assert proxy.schedule[(3, 0)] == before
    assert not schedule_writes(proxy)


# --- Failures part-way and input checks (adversarial review 2026-11-25) -------


def fail_saving(proxy: FakeProxy, day: int) -> None:
    """The link drops while saving ``day`` (after the heater took the write)."""

    def on_write(address, payload) -> None:
        if address == (0, 0x1002) and payload[0] == 1 and payload[2] == day:
            raise BleakError("link lost")

    proxy.on_write = on_write


PERIOD = {"start": "07:00", "end": "09:00", "temperature": 21}
SAVED = (SchedulePeriod(time(7), time(9), 21),)


def pending_issue(hass, entry):
    return ir.async_get(hass).async_get_issue(
        DOMAIN, f"schedule_pending_{entry.entry_id}"
    )


async def test_an_unreachable_heater_gets_the_change_later(hass, fake_bt) -> None:
    """Part-way failure: day 0 is saved; day 2 waits and is written later."""
    proxy = with_schedules(fake_bt.add())
    entry = make_entry(hass)
    coordinator = await setup(hass, entry)
    fail_saving(proxy, day=2)

    await set_schedule(
        hass, entry, programme="user_timer", days=["mon", "wed"], periods=[PERIOD]
    )  # no error: the change is kept

    keeper = coordinator.timers.keeper
    assert coordinator.timers.weeks["user_timer"][0] == SAVED
    assert keeper.backup["user_timer"][0] == SAVED
    assert keeper.pending == {"user_timer": {2: SAVED}}
    assert pending_issue(hass, entry) is not None

    # The heater answers again: the next poll writes the waiting day.
    proxy.on_write = None
    await coordinator.async_refresh()
    await hass.async_block_till_done(wait_background_tasks=True)

    assert keeper.pending == {}
    assert pending_issue(hass, entry) is None
    assert proxy.schedule[(3, 2)][3:9] == bytes.fromhex("070009001500")
    assert keeper.backup["user_timer"][2] == SAVED


async def test_a_link_error_on_the_first_day_queues_every_day(hass, fake_bt) -> None:
    proxy = with_schedules(fake_bt.add())
    entry = make_entry(hass)
    coordinator = await setup(hass, entry)
    fail_saving(proxy, day=0)
    coordinator.async_refresh = AsyncMock()  # the heater stays away for now

    await set_schedule(
        hass, entry, programme="home_all_day", days=["mon", "tue"], periods=[PERIOD]
    )

    assert coordinator.timers.keeper.pending == {"home_all_day": {0: SAVED, 1: SAVED}}


@pytest.mark.parametrize("legacy", [False, True])
async def test_a_pending_change_survives_a_restart(
    hass, fake_bt, hass_storage, legacy
) -> None:
    proxy = with_schedules(fake_bt.add())
    original = proxy.schedule[(3, 4)]
    entry = make_entry(hass)
    hass_storage[f"{DOMAIN}.{entry.entry_id}.schedules"] = {
        "version": 1,
        "key": f"{DOMAIN}.{entry.entry_id}.schedules",
        "data": {
            "backup": {},
            "pending": {"user_timer": {"4": [["07:00", "09:00", 21]]}},
            "pending_intents": {
                "user_timer": {"4": None if legacy else ["edit", False]}
            },
        },
    }

    await setup(hass, entry)
    await hass.async_block_till_done(wait_background_tasks=True)

    if legacy:
        assert proxy.schedule[(3, 4)] == original
        assert pending_issue(hass, entry) is not None
        return
    assert proxy.schedule[(3, 4)][3:9] == bytes.fromhex("070009001500")
    assert entry.runtime_data.timers.keeper.pending == {}
    assert pending_issue(hass, entry) is None


@pytest.mark.parametrize(
    "intent",
    [
        None,
        ["edit", False],
        ["edit", "false"],
        ["edit", False, {}],
        ["edit", False, [0]],
        ["edit", False, [["07:00", "08:00", 21]], "extra"],
    ],
)
async def test_restart_applies_a_tagged_edit_but_guards_ambiguous_intent(
    hass, fake_bt, hass_storage, intent
) -> None:
    proxy = with_schedules(fake_bt.add())
    if intent == ["edit", False]:
        live = record(3, 4, "061e091e1505" + USER[12:])
    elif intent in (["edit", False, {}], ["edit", False, [0]]):
        live = record(3, 4, "")
    else:
        live = record(3, 4, "070008001500")
    proxy.schedule[(3, 4)] = live
    entry = make_entry(hass)
    key = f"{DOMAIN}.{entry.entry_id}.schedules"
    hass_storage[key] = {
        "version": 1,
        "key": key,
        "data": {
            "pending": {"user_timer": {"4": [["07:00", "09:00", 21]]}},
            "pending_intents": {"user_timer": {"4": intent}},
        },
    }

    await setup(hass, entry)
    await hass.async_block_till_done(wait_background_tasks=True)

    if intent == ["edit", False]:
        assert proxy.schedule[(3, 4)][3:9] == bytes.fromhex("070009001500")
        assert pending_issue(hass, entry) is None
    else:
        assert proxy.schedule[(3, 4)] == live
        assert pending_issue(hass, entry) is not None
        assert not [w for w in schedule_writes(proxy) if w[0] == 1]
    if intent == ["edit", False, [0]]:
        assert await hass.config_entries.async_reload(entry.entry_id)
        await hass.async_block_till_done(wait_background_tasks=True)
        assert proxy.schedule[(3, 4)] == live
        assert pending_issue(hass, entry) is not None


async def test_a_refused_day_is_not_retried(hass, fake_bt) -> None:
    proxy = with_schedules(fake_bt.add())
    entry = make_entry(hass)
    coordinator = await setup(hass, entry)
    coordinator.timers.keeper.queue("user_timer", {1: SAVED})
    proxy.saves_schedules = False  # the heater keeps its own record

    await coordinator.async_refresh()
    await hass.async_block_till_done(wait_background_tasks=True)

    assert coordinator.timers.keeper.pending == {}


@pytest.mark.parametrize("disconnects", [False, True])
async def test_replay_starts_another_request_only_while_the_heater_is_reachable(
    hass, fake_bt, disconnects
) -> None:
    proxy = with_schedules(fake_bt.add())
    coordinator = await setup(hass, make_entry(hass))
    before_tue = proxy.schedule[(3, 1)]
    for day in (0, 1):
        coordinator.timers.keeper.queue("user_timer", {day: SAVED})
    if disconnects:
        fail_saving(proxy, day=0)
    proxy.events.clear()

    await coordinator.async_refresh()
    await hass.async_block_till_done(wait_background_tasks=True)

    if disconnects:
        assert proxy.schedule[(3, 1)] == before_tue
        assert coordinator.timers.keeper.pending["user_timer"][1] == SAVED
        assert kinds(proxy.events).count("connect") == 2  # poll, then the failed save
    else:
        assert parse_schedule_day(proxy.schedule[(3, 1)], 3, 1) == SAVED
        assert not coordinator.timers.keeper.pending


async def test_the_backup_is_not_overwritten_by_a_reset_heater(hass, fake_bt) -> None:
    proxy = with_schedules(fake_bt.add())
    entry = make_entry(hass)
    coordinator = await setup(hass, entry)
    keeper = coordinator.timers.keeper
    assert keeper.backup["home_all_day"][0] == parse_schedule_day(
        record(2, 0, HOME), 2, 0
    )  # seeded from the first complete read

    await set_schedule(
        hass, entry, programme="user_timer", days=["mon"], periods=[PERIOD]
    )
    proxy.schedule = defaults()  # the heater is reset to its factory programmes
    coordinator.timers.async_mark_due()
    await coordinator.async_refresh()

    assert coordinator.timers.weeks["user_timer"][0] != SAVED  # the heater lost it
    assert keeper.backup["user_timer"][0] == SAVED  # the backup kept it

    await hass.services.async_call(
        DOMAIN,
        "restore_schedule",
        {"device_id": device_id(hass, entry), "programme": "user_timer"},
        blocking=True,
    )
    assert coordinator.timers.weeks["user_timer"][0] == SAVED


async def test_restore_without_a_backup_is_refused(hass, fake_bt) -> None:
    fake_bt.add()  # a heater without readable schedules: nothing to back up
    entry = make_entry(hass)
    await setup(hass, entry)

    with pytest.raises(ServiceValidationError) as err:
        await hass.services.async_call(
            DOMAIN,
            "restore_schedule",
            {"device_id": device_id(hass, entry)},
            blocking=True,
        )
    assert err.value.translation_key == "no_schedule_backup"


async def test_restore_writes_every_backed_up_programme(hass, fake_bt) -> None:
    proxy = with_schedules(fake_bt.add())
    entry = make_entry(hass)
    await setup(hass, entry)
    proxy.events.clear()

    await hass.services.async_call(
        DOMAIN, "restore_schedule", {"device_id": device_id(hass, entry)}, blocking=True
    )

    writes = schedule_writes(proxy)
    selectors = {(w[1], w[2]) for w in writes[:21] if w[0] == 0}
    assert selectors == {
        (programme, day) for programme in (1, 2, 3) for day in range(7)
    }
    assert len([w for w in writes if w[0] == 1]) == 21
    assert kinds(proxy.events).count("connect") == 1
    # Each day needs one preflight selection and one readback, not a third
    # BLE round trip to recapture the preflight record.
    assert sum(w[0] == 0 for w in writes) == 42


@pytest.mark.parametrize("temperature", [5, 30])
async def test_a_schedule_write_accepts_each_live_range_endpoint(
    hass, fake_bt, temperature
) -> None:
    proxy = with_schedules(fake_bt.add())
    entry = make_entry(hass)
    await setup(hass, entry)
    proxy.values[(0, 0x1006)] = b"\x05\x00\x1e\x00"

    await set_schedule(
        hass,
        entry,
        programme="user_timer",
        days=["mon"],
        periods=[{**PERIOD, "temperature": temperature}],
    )
    assert parse_schedule_day(proxy.schedule[(3, 0)], 3, 0) == (
        SchedulePeriod(time(7), time(9), temperature),
    )


async def test_get_schedule_returns_heater_pending_and_backup(hass, fake_bt) -> None:
    with_schedules(fake_bt.add())
    entry = make_entry(hass)
    coordinator = await setup(hass, entry)
    coordinator.timers.keeper.queue("home_all_day", {6: SAVED})

    result = await hass.services.async_call(
        DOMAIN,
        "get_schedule",
        {"device_id": device_id(hass, entry), "programme": "home_all_day"},
        blocking=True,
        return_response=True,
    )

    assert list(result) == ["read_at", "home_all_day"]
    assert result["read_at"] is not None
    entry_result = result["home_all_day"]
    assert entry_result["heater"]["mon"] == [["08:00", "21:00", 21]]
    assert entry_result["pending"] == {"sun": [["07:00", "09:00", 21]]}
    assert entry_result["backup"]["sun"] == [["08:00", "21:00", 21]]

    everything = await hass.services.async_call(
        DOMAIN,
        "get_schedule",
        {"device_id": device_id(hass, entry)},
        blocking=True,
        return_response=True,
    )
    assert list(everything) == ["read_at", "user_timer", "home_all_day", "out_all_day"]


async def test_get_schedule_before_any_read(hass, fake_bt) -> None:
    fake_bt.add()
    entry = make_entry(hass)
    coordinator = await setup(hass, entry)
    coordinator.timers.weeks = {}

    result = await hass.services.async_call(
        DOMAIN,
        "get_schedule",
        {"device_id": device_id(hass, entry)},
        blocking=True,
        return_response=True,
    )
    assert result["user_timer"] == {
        "heater": None,
        "pending": {},
        "backup": None,
        "stale_days": ["mon", "tue", "wed", "thu", "fri", "sat", "sun"],
    }


@pytest.mark.parametrize("temperature", [21.9, "21.5", True, "warm"])
async def test_set_schedule_refuses_fractional_temperatures(
    hass, fake_bt, temperature
) -> None:
    proxy = with_schedules(fake_bt.add())
    entry = make_entry(hass)
    await setup(hass, entry)
    proxy.events.clear()

    with pytest.raises((vol.Invalid, ServiceValidationError)) as err:
        await set_schedule(
            hass,
            entry,
            programme="user_timer",
            days=["mon"],
            periods=[{"start": "07:00", "end": "09:00", "temperature": temperature}],
        )
    if isinstance(err.value, ServiceValidationError):
        assert err.value.translation_key == "invalid_schedule"
    else:
        assert "Temperature must be a number in Celsius" in str(err.value)
    assert schedule_writes(proxy) == []


async def test_set_schedule_accepts_whole_degrees_as_floats(hass, fake_bt) -> None:
    proxy = with_schedules(fake_bt.add())
    entry = make_entry(hass)
    coordinator = await setup(hass, entry)

    await set_schedule(
        hass,
        entry,
        programme="user_timer",
        days=["mon"],
        periods=[{"start": "07:00", "end": "09:00", "temperature": 21.0}],
    )
    assert coordinator.timers.weeks["user_timer"][0][0].temperature_c == 21
    assert proxy.schedule[(3, 0)][7] == 21


@pytest.mark.parametrize("att", [0x02, 0x06, 0x0A])
async def test_a_failed_setting_read_does_not_starve_the_schedule_read(
    hass, fake_bt, att
) -> None:
    proxy = with_schedules(fake_bt.add())
    proxy.fail_read(SOUND, gatt_failure(att))

    coordinator = await setup(hass, make_entry(hass))

    assert coordinator.fresh
    assert SOUND not in coordinator.settings
    assert coordinator.timers.weeks["user_timer"][0]


@pytest.mark.parametrize("att", [0x02, 0x06, 0x0A])
async def test_a_schedule_read_failure_keeps_the_poll_and_retries(
    hass, fake_bt, freezer, att
) -> None:
    proxy = with_schedules(fake_bt.add())
    coordinator = await setup(hass, make_entry(hass))
    timers = coordinator.timers
    read_at = timers.read_at
    assert read_at is not None
    old_monday = timers.weeks["user_timer"][0]
    assert old_monday
    selector = encode_schedule_request(3, 0)
    refusal = gatt_failure(att)

    def refuse_monday(address, payload):
        if address == SCHEDULE:
            if payload == selector:
                proxy.fail_read(SCHEDULE, refusal)
            else:
                proxy.heal_read(SCHEDULE)

    proxy.on_write = refuse_monday
    proxy.schedule[3, 0] = record(3, 0, "")
    proxy.schedule[3, 1] = record(3, 1, "")
    proxy.values[SETPOINT] = b"\x16\x00"
    timers.async_mark_due()
    freezer.tick(timedelta(seconds=1))
    await coordinator.async_refresh()

    assert coordinator.fresh
    assert coordinator.data.setpoint_c == 22
    assert timers.weeks["user_timer"][0] == old_monday
    assert timers.weeks["user_timer"][1] == ()
    assert timers.read_at == read_at

    proxy.on_write = None
    proxy.heal_read(SCHEDULE)
    proxy.events.clear()
    await coordinator.async_refresh()

    assert schedule_writes(proxy) == [selector]
    assert timers.weeks["user_timer"][0] == ()
    assert timers.read_at > read_at


async def test_an_unclassified_schedule_read_error_fails_the_poll(
    hass, fake_bt, freezer
) -> None:
    proxy = with_schedules(fake_bt.add())
    coordinator = await setup(hass, make_entry(hass))
    timers = coordinator.timers
    old_weeks = timers.weeks
    read_at = timers.read_at
    assert read_at is not None

    proxy.schedule[3, 0] = record(3, 0, "")
    proxy.values[SETPOINT] = b"\x16\x00"
    # The backend has not reported a disconnect when the read raises.
    proxy.fail_read(SCHEDULE, BleakError("schedule read failed"))
    timers.async_mark_due()
    freezer.tick(timedelta(seconds=1))
    await coordinator.async_refresh()

    assert not coordinator.fresh
    assert coordinator.data.setpoint_c == 21
    assert timers.weeks == old_weeks
    assert timers.read_at == read_at

    proxy.heal_read(SCHEDULE)
    proxy.events.clear()
    await coordinator.async_refresh()

    assert coordinator.fresh
    assert coordinator.data.setpoint_c == 22
    assert len(schedule_writes(proxy)) == 21
    assert timers.weeks["user_timer"][0] == ()
    assert timers.read_at > read_at


async def test_a_save_refused_for_another_reason_is_not_queued(hass, fake_bt) -> None:
    """Only an unreachable heater queues; e.g. a missing characteristic raises."""
    fake_bt.add()
    entry = make_entry(hass)
    coordinator = await setup(hass, entry)

    with pytest.raises(ServiceValidationError) as err:
        await set_schedule(
            hass, entry, programme="user_timer", days=["mon"], periods=[PERIOD]
        )
    assert err.value.translation_key == "characteristic_unavailable"
    assert coordinator.timers.keeper.pending == {}


async def test_only_a_complete_read_seeds_the_backup(hass, fake_bt) -> None:
    """Codex review: a partial read could later be completed from a reset heater."""
    proxy = with_schedules(fake_bt.add())
    proxy.schedule[(3, 5)] = bytes(31)  # Saturday reads back as nothing usable
    entry = make_entry(hass)
    coordinator = await setup(hass, entry)
    keeper = coordinator.timers.keeper
    assert "user_timer" not in keeper.backup

    with pytest.raises(ServiceValidationError):  # half a week is not restored
        await coordinator.timers.async_restore("user_timer")

    proxy.schedule = defaults()  # readable again
    coordinator.timers.async_mark_due()
    await coordinator.async_refresh()
    assert keeper.backup["user_timer"][5] is not None

    await coordinator.timers.async_restore("user_timer")


async def test_partial_home_all_day_read_does_not_seed_from_retry_after_reset(
    hass, fake_bt
) -> None:
    proxy = with_schedules(fake_bt.add())
    proxy.schedule[(2, 5)] = bytes(31)
    entry = make_entry(hass)
    coordinator = await setup(hass, entry)
    timers = coordinator.timers
    keeper = timers.keeper

    assert "user_timer" in keeper.backup
    assert "out_all_day" in keeper.backup
    assert "home_all_day" not in keeper.backup
    assert timers._stale == {(2, 5)}
    diagnostics = await async_get_config_entry_diagnostics(hass, entry)
    assert diagnostics["schedules"]["home_all_day"] == [1, 1, 1, 1, 1, None, 1]
    before = timers.weeks["home_all_day"]

    proxy.schedule = defaults()  # a heater reset before the missing-day retry
    proxy.schedule[(2, 5)] = record(2, 5, "070008001600" + "160016001600" * 3)
    await coordinator.async_refresh()

    assert timers.weeks["home_all_day"][5] != before[5]
    assert all(day is not None for day in timers.weeks["home_all_day"])
    assert "home_all_day" not in keeper.backup
    with pytest.raises(ServiceValidationError):
        await timers.async_restore("home_all_day")

    timers.async_mark_due()
    await coordinator.async_refresh()
    assert keeper.backup["home_all_day"] == timers.weeks["home_all_day"]


@pytest.mark.parametrize("missing", [[SAVED] * 6, [SAVED] * 6 + [None]])
async def test_restore_all_refuses_an_incomplete_stored_week_before_writing(
    hass, fake_bt, missing
) -> None:
    proxy = with_schedules(fake_bt.add())
    coordinator = await setup(hass, make_entry(hass))
    coordinator.timers.keeper.backup["home_all_day"] = missing
    proxy.events.clear()

    with pytest.raises(ServiceValidationError) as err:
        await coordinator.timers.async_restore()

    assert err.value.translation_key == "no_schedule_backup"
    assert not [w for w in schedule_writes(proxy) if w[0] == 1]


async def test_restore_all_refuses_fractional_backup_before_writing(
    hass, fake_bt
) -> None:
    proxy = with_schedules(fake_bt.add())
    coordinator = await setup(hass, make_entry(hass))
    backup = coordinator.timers.keeper.backup
    programme = next(reversed(backup))
    backup[programme][6] = (SchedulePeriod(time(8), time(9), 21.5),)
    proxy.events.clear()

    with pytest.raises(ServiceValidationError) as err:
        await coordinator.timers.async_restore()

    assert err.value.translation_key == "fractional_schedule_restore"
    assert err.value.translation_domain == DOMAIN
    assert schedule_writes(proxy) == []


@pytest.mark.parametrize("fractional", [True, False])
async def test_restore_with_legacy_backup_and_optional_live_schedule(
    hass, fake_bt, hass_storage, fractional
) -> None:
    proxy = with_schedules(fake_bt.add())
    if fractional:
        proxy.schedule[2, 0] = record(2, 0, "080015001505" + HOME[12:])
    else:
        proxy.schedule[2, 0] = record(2, 0, "080015001600" + HOME[12:])
        proxy.fail_read(SCHEDULE, gatt_failure(0x02))
    entry = make_entry(hass)
    key = f"{DOMAIN}.{entry.entry_id}.schedules"
    hass_storage[key] = {
        "version": 1,
        "key": key,
        "data": {"backup": {"home_all_day": [[["08:00", "21:00", 21]]] * 7}},
    }
    coordinator = await setup(hass, entry)
    proxy.events.clear()

    if fractional:
        with pytest.raises(ServiceValidationError) as err:
            await coordinator.timers.async_restore("home_all_day")
        assert err.value.translation_key == "fractional_schedule_restore"
        assert not [w for w in schedule_writes(proxy) if w[0] == 1]
        assert proxy.schedule[2, 0][7:9] == b"\x15\x05"
    else:
        proxy.heal_read(SCHEDULE)
        await coordinator.timers.async_restore("home_all_day")
        assert proxy.schedule[2, 0][7:9] == b"\x15\x00"


@pytest.mark.parametrize(
    ("live_record", "bounds", "key"),
    [
        (
            record(2, 6, "080015001505" + HOME[12:]),
            b"\x05\x00\x1e\x00",
            "fractional_schedule_restore",
        ),
        (bytes(31), b"\x05\x00\x1e\x00", "schedule_day_unreadable"),
        (record(2, 6, HOME), b"\x05\x00\x14\x00", "schedule_temperature_out_of_range"),
        (record(2, 6, HOME), b"\x1e\x00\x05\x00", "setpoint_unavailable"),
    ],
)
async def test_restore_all_checks_every_day_and_live_bounds_before_saving(
    hass, fake_bt, live_record, bounds, key
) -> None:
    proxy = with_schedules(fake_bt.add())
    coordinator = await setup(hass, make_entry(hass))
    proxy.schedule[(2, 6)] = live_record
    proxy.values[(0, 0x1006)] = bounds
    proxy.events.clear()

    with pytest.raises(ServiceValidationError) as err:
        await coordinator.timers.async_restore()

    assert err.value.translation_key == key
    assert proxy.schedule[(2, 6)] == live_record
    assert not [w for w in schedule_writes(proxy) if w[0] == 1]


async def test_a_queued_restore_refuses_tenths_first_seen_on_reconnect(
    hass, fake_bt
) -> None:
    proxy = with_schedules(fake_bt.add())
    coordinator = await setup(hass, make_entry(hass))
    proxy.connect_error = BleakError("proxy cannot connect")
    await coordinator.timers.async_restore("home_all_day")
    assert coordinator.timers.keeper.pending["home_all_day"]

    live = record(2, 0, "080015001505" + HOME[12:])
    proxy.schedule[(2, 0)] = live
    proxy.connect_error = None
    proxy.events.clear()
    await coordinator.async_refresh()
    await hass.async_block_till_done(wait_background_tasks=True)

    assert proxy.schedule[(2, 0)] == live
    assert not [w for w in schedule_writes(proxy) if w[0] == 1]
    assert coordinator.timers.keeper.pending["home_all_day"]

    proxy.schedule[(2, 0)] = record(2, 0, "080015001600" + HOME[12:])
    await coordinator.async_refresh()
    await hass.async_block_till_done(wait_background_tasks=True)
    assert proxy.schedule[(2, 0)] == record(2, 0, HOME)
    assert not coordinator.timers.keeper.pending


@pytest.mark.parametrize("queued", [False, True])
async def test_an_explicit_edit_checks_the_live_limit_without_clamping(
    hass, fake_bt, queued
) -> None:
    proxy = with_schedules(fake_bt.add())
    entry = make_entry(hass)
    coordinator = await setup(hass, entry)
    original = proxy.schedule[(3, 0)]
    proxy.events.clear()

    async def edit() -> None:
        await set_schedule(
            hass, entry, programme="user_timer", days=["mon"], periods=[PERIOD]
        )

    if queued:
        proxy.connect_error = BleakError("unreachable")
        await edit()
        proxy.connect_error = None

    proxy.values[(0, 0x1006)] = b"\x05\x00\x14\x00"
    if queued:
        await coordinator.async_refresh()
        await hass.async_block_till_done(wait_background_tasks=True)
        assert coordinator.timers.keeper.pending["user_timer"][0] == SAVED
    else:
        with pytest.raises(ServiceValidationError) as err:
            await edit()
        assert err.value.translation_key == "schedule_temperature_out_of_range"

    assert proxy.schedule[(3, 0)] == original
    assert not [w for w in schedule_writes(proxy) if w[0] == 1]


async def test_unconfirmed_newer_edit_supersedes_an_older_queue_and_survives_reload(
    hass, fake_bt
) -> None:
    proxy = with_schedules(fake_bt.add())
    entry = make_entry(hass)
    coordinator = await setup(hass, entry)
    coordinator.timers.keeper.queue(
        "user_timer", {0: (SchedulePeriod(time(7), time(9), 20),)}
    )

    def wrong_day(address, payload) -> None:
        if address == (0, 0x1002) and payload == b"\x00\x03\x00":
            proxy.values[address] = record(3, 1, USER)

    proxy.on_write = wrong_day
    with pytest.raises(HomeAssistantError) as err:
        await set_schedule(
            hass, entry, programme="user_timer", days=["mon"], periods=[PERIOD]
        )
    assert err.value.translation_key == "schedule_not_saved"
    assert coordinator.timers.keeper.pending == {"user_timer": {0: SAVED}}
    assert (await get_schedule(hass, entry))["user_timer"]["heater"]["mon"] is None
    proxy.events.clear()
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert entry.runtime_data.timers.keeper.pending == {"user_timer": {0: SAVED}}
    assert not [w for w in schedule_writes(proxy) if w[0] == 1]

    proxy.on_write = None
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done(wait_background_tasks=True)
    assert not entry.runtime_data.timers.keeper.pending
    assert entry.runtime_data.timers.keeper.backup["user_timer"][0] == SAVED
    assert not [w for w in schedule_writes(proxy) if w[0] == 1]


async def test_a_known_refusal_is_not_queued_when_the_next_write_disconnects(
    hass, fake_bt
) -> None:
    proxy = with_schedules(fake_bt.add())
    entry = make_entry(hass)
    coordinator = await setup(hass, entry)
    original = proxy.schedule[(3, 0)]

    def refuse_then_disconnect(address, payload) -> None:
        if address == (0, 0x1002) and payload[0] == 1:
            if payload[2] == 0:
                proxy.schedule[(3, 0)] = original
            else:
                raise BleakError("link lost")

    proxy.on_write = refuse_then_disconnect
    with pytest.raises(HomeAssistantError) as err:
        await set_schedule(
            hass,
            entry,
            programme="user_timer",
            days=["mon", "tue", "wed"],
            periods=[PERIOD],
        )
    assert err.value.translation_key == "schedule_not_saved"
    assert coordinator.timers.keeper.pending["user_timer"] == {1: SAVED, 2: SAVED}
    proxy.on_write = None
    proxy.events.clear()
    await coordinator.async_refresh()
    await hass.async_block_till_done(wait_background_tasks=True)
    assert [w[2] for w in schedule_writes(proxy) if w[0] == 1] == [2]
    assert proxy.schedule[(3, 0)] == original


async def test_cancellation_keeps_confirmed_days_without_queuing_unsent_days(
    hass, fake_bt
) -> None:
    proxy = with_schedules(fake_bt.add())
    coordinator = await setup(hass, make_entry(hass))
    before_wed = proxy.schedule[(3, 2)]
    proxy.gatt_turns = 1

    def cancel_after_second_write(address, payload) -> None:
        if address == (0, 0x1002) and payload[:3] == b"\x01\x03\x01":
            task.cancel()

    proxy.on_write = cancel_after_second_write
    task = hass.async_create_task(
        coordinator.timers.async_save("user_timer", dict.fromkeys(range(3), SAVED))
    )
    with pytest.raises(asyncio.CancelledError):
        await task

    assert coordinator.timers.keeper.backup["user_timer"][0] == SAVED
    assert coordinator.timers.keeper.pending == {"user_timer": {1: SAVED}}
    assert proxy.schedule[(3, 2)] == before_wed
    assert coordinator.timers._stale == {
        (programme, day) for programme in (1, 2, 3) for day in range(7)
    }

    proxy.on_write = None
    new_wed = record(3, 2, "061e091e1600" + USER[12:])
    proxy.schedule[(3, 2)] = new_wed
    await coordinator.async_refresh()
    await hass.async_block_till_done(wait_background_tasks=True)
    assert coordinator.timers.weeks["user_timer"][2] == parse_schedule_day(
        new_wed, 3, 2
    )


@pytest.mark.parametrize("one_request", [False, True])
async def test_restart_preserves_independent_restore_requests_and_restore_all_preflight(
    hass, fake_bt, one_request
) -> None:
    proxy = with_schedules(fake_bt.add())
    entry = make_entry(hass)
    coordinator = await setup(hass, entry)

    proxy.connect_error = BleakError("unreachable")
    if one_request:
        await coordinator.timers.async_restore()
    else:
        await coordinator.timers.async_restore("home_all_day")
        await coordinator.timers.async_restore("out_all_day")
    proxy.connect_error = None
    live_home = record(2, 0, "080015001505" + HOME[12:])
    live_out = record(1, 0, "0700081e1600" + OUT[12:])
    proxy.schedule[(2, 0)] = live_home
    proxy.schedule[(1, 0)] = live_out

    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)

    assert proxy.schedule[(2, 0)] == live_home
    assert proxy.schedule[(1, 0)] == (live_out if one_request else record(1, 0, OUT))
    assert "home_all_day" in entry.runtime_data.timers.keeper.pending
    assert ("out_all_day" in entry.runtime_data.timers.keeper.pending) == one_request


@pytest.mark.parametrize("fails_to_unload", [False, True])
async def test_removing_an_entry_cancels_the_keepers_own_delayed_save(
    hass, fake_bt, hass_storage, fails_to_unload
) -> None:
    with_schedules(fake_bt.add())
    entry = make_entry(hass)
    coordinator = await setup(hass, entry)
    storage_key = f"{DOMAIN}.{entry.entry_id}.schedules"
    await set_schedule(
        hass, entry, programme="user_timer", days=["mon"], periods=[PERIOD]
    )

    try:
        if fails_to_unload:
            with patch.object(
                hass.config_entries,
                "async_unload_platforms",
                new=AsyncMock(return_value=False),
            ):
                assert not await hass.config_entries.async_unload(entry.entry_id)
            with pytest.raises(HomeAssistantError) as err:
                await coordinator.timers.async_save("user_timer", {1: SAVED})
            assert err.value.translation_key == "schedule_entry_unloading"
        result = await hass.config_entries.async_remove(entry.entry_id)
        assert result["require_restart"] is fails_to_unload
        hass.bus.async_fire(EVENT_HOMEASSISTANT_FINAL_WRITE)
        await hass.async_block_till_done()

        assert storage_key not in hass_storage
        assert pending_issue(hass, entry) is None
    finally:
        if fails_to_unload:
            # HA explicitly requires a restart after a simulated platform
            # unload failure and leaves its entry callbacks registered.
            await entry._async_process_on_unload(hass)
            await coordinator.async_shutdown()


async def test_removal_after_a_failed_unload_waits_for_an_inflight_readback(
    hass, fake_bt, hass_storage
) -> None:
    proxy = with_schedules(fake_bt.add())
    entry = make_entry(hass)
    coordinator = await setup(hass, entry)
    timers = coordinator.timers
    save_sent = asyncio.Event()
    release_reply = hass.loop.create_future()
    remove_store = timers.keeper.async_remove
    reconciled_at_removal = []

    def hold_readback(address, payload) -> None:
        if address == (0, 0x1002) and payload[:3] == b"\x01\x03\x00":
            proxy.read_gate = release_reply
            save_sent.set()

    async def record_then_remove() -> None:
        reconciled_at_removal.append(timers.keeper.backup["user_timer"][0])
        await remove_store()

    proxy.on_write = hold_readback
    writing = hass.async_create_task(timers.async_save("user_timer", {0: SAVED}))
    try:
        await asyncio.wait_for(save_sent.wait(), timeout=2)
        with patch.object(
            hass.config_entries,
            "async_unload_platforms",
            new=AsyncMock(return_value=False),
        ):
            assert not await hass.config_entries.async_unload(entry.entry_id)
        with patch.object(timers.keeper, "async_remove", new=record_then_remove):
            removal = hass.async_create_task(
                hass.config_entries.async_remove(entry.entry_id), eager_start=True
            )
            # The same keeper cannot delete its file before the active save
            # has confirmed its outcome.
            assert not reconciled_at_removal
            release_reply.set_result(None)
            await writing
            assert (await removal)["require_restart"]
        assert reconciled_at_removal == [SAVED]
        hass.bus.async_fire(EVENT_HOMEASSISTANT_FINAL_WRITE)
        await hass.async_block_till_done()
        assert f"{DOMAIN}.{entry.entry_id}.schedules" not in hass_storage
    finally:
        if not release_reply.done():
            release_reply.set_result(None)
        await entry._async_process_on_unload(hass)
        await coordinator.async_shutdown()


async def test_unload_does_not_run_a_replay_already_waiting_for_the_schedule_lock(
    hass, fake_bt
) -> None:
    proxy = with_schedules(fake_bt.add())
    coordinator = await setup(hass, make_entry(hass))
    timers = coordinator.timers
    before = proxy.schedule[(3, 0)]
    timers.keeper.queue("user_timer", {0: SAVED})

    async with timers._lock:
        timers.async_poll_ok()
        await asyncio.sleep(0)
        closing = hass.async_create_task(timers.async_close())
        await asyncio.sleep(0)
        edit = hass.async_create_task(timers.async_save("user_timer", {5: SAVED}))
        restore = hass.async_create_task(timers.async_restore("out_all_day"))
    await closing
    for action in (edit, restore):
        with pytest.raises(HomeAssistantError) as err:
            await action
        assert err.value.translation_key == "schedule_entry_unloading"
        assert err.value.translation_domain == DOMAIN
    await hass.async_block_till_done(wait_background_tasks=True)

    assert proxy.schedule[(3, 0)] == before
    assert timers.keeper.pending == {"user_timer": {0: SAVED}}


@pytest.mark.parametrize(
    ("one_request", "already_started", "confirmed"),
    [
        (False, True, True),
        (True, True, True),
        (True, False, False),
        (True, True, False),
    ],
)
async def test_platform_unload_stops_new_day_writes(
    hass, fake_bt, one_request, already_started, confirmed
) -> None:
    proxy = with_schedules(fake_bt.add())
    entry = make_entry(hass)
    coordinator = await setup(hass, entry)
    timers = coordinator.timers
    before_mon = proxy.schedule[(3, 0)]
    before_tue = proxy.schedule[(3, 1)]
    if one_request:
        timers.keeper.queue("user_timer", {0: SAVED, 1: SAVED})
    else:
        timers.keeper.queue("user_timer", {0: SAVED})
        timers.keeper.queue("user_timer", {1: SAVED})
    replay_started = asyncio.Event()
    platform_unload_started = asyncio.Event()
    finish_platform_unload = asyncio.Event()
    first_readback = hass.loop.create_future()
    unload_platforms = hass.config_entries.async_unload_platforms
    first_request = b"\x01\x03\x00" if already_started else b"\x00\x03\x00"

    def hold_first_batch(address, payload) -> None:
        if address == (0, 0x1002) and payload[:3] == first_request:
            proxy.read_gate = first_readback
            replay_started.set()
        elif not confirmed and address == (0, 0x1002) and payload == b"\x00\x03\x00":
            proxy.values[address] = bytes(31)

    async def hold_platform_unload(*args) -> bool:
        platform_unload_started.set()
        await finish_platform_unload.wait()
        return await unload_platforms(*args)

    proxy.on_write = hold_first_batch
    replay = hass.async_create_task(timers._async_apply_pending())
    await asyncio.wait_for(replay_started.wait(), timeout=2)
    with patch.object(
        hass.config_entries, "async_unload_platforms", new=hold_platform_unload
    ):
        unload = hass.async_create_task(
            hass.config_entries.async_unload(entry.entry_id)
        )
        await asyncio.wait_for(platform_unload_started.wait(), timeout=2)
        try:
            first_readback.set_result(None)
            await replay
            with pytest.raises(HomeAssistantError) as err:
                await timers.async_save("user_timer", {1: SAVED})
            assert err.value.translation_key == "schedule_entry_unloading"
        finally:
            finish_platform_unload.set()
            assert await unload

    if already_started and confirmed:
        assert timers.keeper.backup["user_timer"][0] == SAVED
        assert timers.keeper.pending == {"user_timer": {1: SAVED}}
    else:
        if not already_started:
            assert proxy.schedule[(3, 0)] == before_mon
        assert timers.keeper.pending == {"user_timer": {0: SAVED, 1: SAVED}}
    assert proxy.schedule[(3, 1)] == before_tue
    if already_started and not confirmed:
        proxy.on_write = None
        proxy.schedule[(3, 0)] = record(3, 0, "061e091e1600" + USER[12:])
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done(wait_background_tasks=True)
        # Monday's conflict still blocks Tuesday in the same queued request.
        assert proxy.schedule[(3, 1)] == before_tue
        assert entry.runtime_data.timers.keeper.pending == {
            "user_timer": {0: SAVED, 1: SAVED}
        }


async def test_fractional_restore_day_does_not_hide_a_later_confirmation(
    hass, fake_bt, hass_storage
) -> None:
    proxy = with_schedules(fake_bt.add())
    entry = make_entry(hass)
    fractional = record(3, 2, "061e091e1505" + USER[12:])
    proxy.schedule[(3, 2)] = fractional
    proxy.schedule[(3, 0)] = b"\x00" + encode_schedule_day(3, 0, SAVED)[1:]
    key = f"{DOMAIN}.{entry.entry_id}.schedules"
    requested_day = [["07:00", "09:00", 21]]
    hass_storage[key] = {
        "version": 1,
        "key": key,
        "data": {
            # Wednesday was not attempted; Monday's earlier reply was lost.
            "pending": {"user_timer": {"2": requested_day, "0": requested_day}},
            "pending_intents": {
                "user_timer": {
                    "2": ["restore-one", True],
                    "0": ["restore-one", True, [["06:30", "09:30", 21]]],
                }
            },
        },
    }

    await setup(hass, entry)
    await hass.async_block_till_done(wait_background_tasks=True)

    assert proxy.schedule[(3, 2)] == fractional
    assert not [w for w in schedule_writes(proxy) if w[0] == 1]
    assert entry.runtime_data.timers.keeper.pending == {"user_timer": {2: SAVED}}
    assert entry.runtime_data.timers.keeper.backup["user_timer"][0] == SAVED


@pytest.mark.parametrize("monday", ["conflict", "unreadable", "confirmed"])
async def test_one_replay_day_does_not_hide_a_matching_day_from_the_same_request(
    hass, fake_bt, monday, caplog
) -> None:
    proxy = with_schedules(fake_bt.add())
    entry = make_entry(hass)
    coordinator = await setup(hass, entry)
    saved_days: set[int] = set()

    def hide_confirmations(address, payload) -> None:
        if address == (0, 0x1002):
            if payload[0] == 1:
                saved_days.add(payload[2])
            elif payload[2] in saved_days:
                proxy.values[address] = bytes(31)

    proxy.on_write = hide_confirmations
    with pytest.raises(HomeAssistantError):
        await set_schedule(
            hass, entry, programme="user_timer", days=["mon", "tue"], periods=[PERIOD]
        )
    live = {
        "conflict": record(3, 0, "061e091e1600" + USER[12:]),
        "unreadable": bytes(31),
        "confirmed": proxy.schedule[(3, 0)],
    }[monday]
    proxy.schedule[(3, 0)] = live
    proxy.on_write = None
    proxy.events.clear()
    caplog.set_level("DEBUG", logger="custom_components.dimplex_ble.schedules")

    await coordinator.async_refresh()
    await hass.async_block_till_done(wait_background_tasks=True)

    assert proxy.schedule[(3, 0)] == live
    assert not [w for w in schedule_writes(proxy) if w[0] == 1]
    if monday == "confirmed":
        assert not coordinator.timers.keeper.pending
    else:
        assert coordinator.timers.keeper.pending == {"user_timer": {0: SAVED}}
        key = (
            "schedule_write_conflict"
            if monday == "conflict"
            else "schedule_day_unreadable"
        )
        assert any(
            isinstance(rec.args, tuple)
            and len(rec.args) == 2
            and isinstance(rec.args[1], HomeAssistantError)
            and rec.args[1].translation_key == key
            for rec in caplog.records
        )
    assert coordinator.timers.keeper.backup["user_timer"][1] == SAVED


@pytest.mark.parametrize(
    ("restore", "unchanged"), [(False, True), (False, False), (True, True)]
)
async def test_an_uncertain_write_retries_only_if_the_live_day_is_unchanged(
    hass, fake_bt, restore, unchanged
) -> None:
    proxy = with_schedules(fake_bt.add())
    entry = make_entry(hass)
    coordinator = await setup(hass, entry)
    if restore:
        proxy.schedule[(3, 0)] = record(3, 0, "061e091e1600" + USER[12:])
        expected = parse_schedule_day(record(3, 0, USER), 3, 0)
    else:
        expected = SAVED
    before = proxy.schedule[(3, 0)]
    previous_write = False

    def omit_confirmation(address, payload) -> None:
        nonlocal previous_write
        if address == (0, 0x1002):
            if payload[:3] == b"\x01\x03\x00":
                previous_write = True
            elif previous_write and payload == b"\x00\x03\x00":
                proxy.values[address] = bytes(31)

    proxy.on_write = omit_confirmation
    with pytest.raises(HomeAssistantError) as err:
        if restore:
            await coordinator.timers.async_restore("user_timer")
        else:
            await set_schedule(
                hass, entry, programme="user_timer", days=["mon"], periods=[PERIOD]
            )
    assert err.value.translation_key == "schedule_not_saved"
    # The proxy can disappear again between the poll and the pending write.
    proxy.connect_error = BleakError("proxy disappeared")
    await coordinator.timers._async_apply_pending()
    proxy.connect_error = None
    proxy.on_write = None
    live = before if unchanged else record(3, 0, "061e091e1600" + USER[12:])
    proxy.schedule[(3, 0)] = live
    proxy.events.clear()

    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)

    if unchanged:
        assert parse_schedule_day(proxy.schedule[(3, 0)], 3, 0) == expected
        assert not entry.runtime_data.timers.keeper.pending
    else:
        assert proxy.schedule[(3, 0)] == live
        assert not [w for w in schedule_writes(proxy) if w[0] == 1]
        assert entry.runtime_data.timers.keeper.pending == {"user_timer": {0: SAVED}}


@pytest.mark.parametrize("via_action", [True, False])
async def test_independent_edits_in_one_programme_survive_reload_and_replay_separately(
    hass, fake_bt, via_action
) -> None:
    proxy = with_schedules(fake_bt.add())
    entry = make_entry(hass)
    coordinator = await setup(hass, entry)
    before_mon = proxy.schedule[(3, 0)]
    proxy.connect_error = BleakError("unreachable")
    for day, temp in ((0, 25), (1, 19)):
        if via_action:
            await set_schedule(
                hass,
                entry,
                programme="user_timer",
                days=[("mon", "tue")[day]],
                periods=[{**PERIOD, "temperature": temp}],
            )
        else:
            coordinator.timers.keeper.queue(
                "user_timer", {day: (SchedulePeriod(time(7), time(9), temp),)}
            )
    proxy.schedule[(3, 1)] = record(3, 1, "061e091e1505" + USER[12:])
    proxy.values[(0, 0x1006)] = b"\x05\x00\x14\x00"
    proxy.connect_error = None

    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)

    assert proxy.schedule[(3, 0)] == before_mon
    assert parse_schedule_day(proxy.schedule[(3, 1)], 3, 1) == (
        SchedulePeriod(time(7), time(9), 19),
    )
    assert entry.runtime_data.timers.keeper.pending == {
        "user_timer": {0: (SchedulePeriod(time(7), time(9), 25),)}
    }


async def test_a_newer_save_wins_over_an_older_waiting_change(hass, fake_bt) -> None:
    """Codex review: the flush reads what waits only after a newer save ran."""
    proxy = with_schedules(fake_bt.add())
    entry = make_entry(hass)
    coordinator = await setup(hass, entry)
    old = (SchedulePeriod(time(6), time(7), 20),)
    coordinator.timers.keeper.queue("user_timer", {0: old})

    async with coordinator.timers._lock:
        newer = hass.async_create_task(
            set_schedule(
                hass, entry, programme="user_timer", days=["mon"], periods=[PERIOD]
            )
        )
        await asyncio.sleep(0)
        flush = hass.async_create_task(coordinator.timers._async_apply_pending())
        await asyncio.sleep(0)
    await newer
    await flush

    assert coordinator.timers.weeks["user_timer"][0] == SAVED
    assert proxy.schedule[(3, 0)][3:9] == bytes.fromhex("070009001500")
    assert coordinator.timers.keeper.pending == {}


async def test_the_pending_repair_names_the_heater(hass, fake_bt) -> None:
    fake_bt.add()
    entry = make_entry(hass)
    coordinator = await setup(hass, entry)

    coordinator.timers.keeper.queue("user_timer", {0: SAVED})

    assert pending_issue(hass, entry).translation_placeholders == {"name": entry.title}


async def get_schedule(hass, entry) -> dict:
    return await hass.services.async_call(
        DOMAIN,
        "get_schedule",
        {"device_id": device_id(hass, entry), "programme": "user_timer"},
        blocking=True,
        return_response=True,
    )


async def test_get_schedule_shows_an_unread_day_as_none(hass, fake_bt) -> None:
    fake_bt.add()
    entry = make_entry(hass)
    coordinator = await setup(hass, entry)
    coordinator.timers.weeks = {"user_timer": [None, SAVED, (), None, None, None, None]}

    result = await get_schedule(hass, entry)

    assert result["user_timer"]["heater"] == {
        "mon": None,
        "tue": [["07:00", "09:00", 21]],
        "wed": [],
        "thu": None,
        "fri": None,
        "sat": None,
        "sun": None,
    }


async def test_get_schedule_refuses_a_week_that_is_not_seven_days(
    hass, fake_bt
) -> None:
    fake_bt.add()
    entry = make_entry(hass)
    coordinator = await setup(hass, entry)
    coordinator.timers.weeks = {"user_timer": [SAVED] * 6}

    with pytest.raises(ValueError):
        await get_schedule(hass, entry)


async def test_calendar_periods_touching_the_window_are_outside_it(
    hass, fake_bt
) -> None:
    fake_bt.add()
    coordinator = await setup(hass, make_entry(hass))
    monday = datetime(2026, 11, 23, tzinfo=dt_util.get_default_time_zone())
    coordinator.timers.weeks = {"user_timer": [SAVED, (), (), (), (), (), ()]}
    entity = calendar(coordinator)

    before = await entity.async_get_events(
        hass, monday + timedelta(hours=6), monday + timedelta(hours=7)
    )
    after = await entity.async_get_events(
        hass, monday + timedelta(hours=9), monday + timedelta(hours=10)
    )
    inside = await entity.async_get_events(
        hass, monday + timedelta(hours=8), monday + timedelta(hours=8, minutes=1)
    )

    assert before == after == []
    assert [e.summary for e in inside] == ["21 °C until 09:00"]


async def test_assist_edit_writes_and_backs_up_only_the_requested_day(
    hass, fake_bt
) -> None:
    proxy = with_schedules(fake_bt.add())
    coordinator = await setup(hass, make_entry(hass))
    timers = coordinator.timers

    expected = timers.observed_day("user_timer", 0)
    assert expected is not None
    await timers.async_edit_day(
        "user_timer", 0, expected, SAVED, authorize=lambda: None
    )

    writes = [payload for payload in schedule_writes(proxy) if payload[0] == 1]
    assert writes == [encode_schedule_day(3, 0, SAVED)]
    assert timers.weeks["user_timer"][0] == SAVED
    assert timers.keeper.backup["user_timer"][0] == SAVED
    assert timers.keeper.pending == {}
    # An explicit repeat still writes the heater, even with identical contents.
    await timers.async_edit_day("user_timer", 0, SAVED, SAVED, authorize=lambda: None)
    assert [payload for payload in schedule_writes(proxy) if payload[0] == 1] == [
        encode_schedule_day(3, 0, SAVED),
        encode_schedule_day(3, 0, SAVED),
    ]


async def test_assist_edit_refuses_a_live_schedule_override(hass, fake_bt) -> None:
    proxy = with_schedules(fake_bt.add())
    coordinator = await setup(hass, make_entry(hass))
    timers = coordinator.timers
    expected = timers.observed_day("user_timer", 0)
    assert expected is not None
    proxy.schedule[(3, 0)] = record(3, 0, "061e091e1600" + USER[12:])

    with pytest.raises(HomeAssistantError) as err:
        await timers.async_edit_day(
            "user_timer", 0, expected, SAVED, authorize=lambda: None
        )

    assert err.value.translation_key == "assist_schedule_changed"
    assert not [payload for payload in schedule_writes(proxy) if payload[0] == 1]
    assert timers.keeper.pending == {}


async def test_assist_edit_rechecks_authorization_at_the_wire_write(
    hass, fake_bt
) -> None:
    proxy = with_schedules(fake_bt.add())
    coordinator = await setup(hass, make_entry(hass))
    timers = coordinator.timers
    calls = 0

    def authorize() -> None:
        nonlocal calls
        calls += 1
        if calls == 2:
            raise HomeAssistantError(
                translation_domain=DOMAIN, translation_key="assist_not_authorized"
            )

    expected = timers.observed_day("user_timer", 0)
    assert expected is not None
    with pytest.raises(HomeAssistantError) as err:
        await timers.async_edit_day(
            "user_timer", 0, expected, SAVED, authorize=authorize
        )

    assert err.value.translation_key == "assist_not_authorized"
    assert calls == 2
    assert not [payload for payload in schedule_writes(proxy) if payload[0] == 1]
    assert timers.keeper.pending == {}


async def test_assist_edit_never_retries_an_ambiguous_write(hass, fake_bt) -> None:
    proxy = with_schedules(fake_bt.add())
    coordinator = await setup(hass, make_entry(hass))
    timers = coordinator.timers
    expected = timers.observed_day("user_timer", 0)
    assert expected is not None
    fail_saving(proxy, day=0)

    with pytest.raises(HomeAssistantError) as err:
        await timers.async_edit_day(
            "user_timer", 0, expected, SAVED, authorize=lambda: None
        )

    assert err.value.translation_key == "assist_schedule_unconfirmed"
    assert err.value.translation_domain == DOMAIN
    assert timers.keeper.pending == {}
    assert timers.observed_day("user_timer", 0) is None
    assert timers.observed_day("user_timer", 1) is not None
    proxy.on_write = None
    await coordinator.async_refresh()
    assert timers.observed_day("user_timer", 0) == SAVED
    assert [payload for payload in schedule_writes(proxy) if payload[0] == 1] == [
        encode_schedule_day(3, 0, SAVED)
    ]


async def test_assist_edit_does_not_replace_a_queued_admin_edit(hass, fake_bt) -> None:
    proxy = with_schedules(fake_bt.add())
    coordinator = await setup(hass, make_entry(hass))
    timers = coordinator.timers
    expected = timers.observed_day("user_timer", 0)
    assert expected is not None
    timers.keeper.queue("user_timer", {0: SAVED})

    with pytest.raises(HomeAssistantError) as err:
        await timers.async_edit_day(
            "user_timer", 0, expected, (), authorize=lambda: None
        )

    assert err.value.translation_key == "assist_schedule_pending"
    assert err.value.translation_domain == DOMAIN
    assert timers.keeper.pending["user_timer"][0] == SAVED
    assert not [payload for payload in schedule_writes(proxy) if payload[0] == 1]


async def test_assist_edit_reports_a_refused_save_but_keeps_readable_day(
    hass, fake_bt
) -> None:
    proxy = with_schedules(fake_bt.add())
    coordinator = await setup(hass, make_entry(hass))
    timers = coordinator.timers
    expected = timers.observed_day("user_timer", 0)
    assert expected is not None
    proxy.saves_schedules = False

    with pytest.raises(HomeAssistantError) as err:
        await timers.async_edit_day(
            "user_timer", 0, expected, SAVED, authorize=lambda: None
        )

    assert err.value.translation_key == "assist_schedule_unconfirmed"
    assert err.value.translation_domain == DOMAIN
    assert timers.observed_day("user_timer", 0) == expected
    assert timers.keeper.backup["user_timer"][0] == expected
    assert not timers.keeper.pending


async def test_assist_edit_checks_cached_revision_again_after_another_save(
    hass, fake_bt
) -> None:
    proxy = with_schedules(fake_bt.add())
    coordinator = await setup(hass, make_entry(hass))
    timers = coordinator.timers
    expected = timers.observed_day("user_timer", 0)
    assert expected is not None
    await timers.async_edit_day(
        "user_timer", 0, expected, SAVED, authorize=lambda: None
    )

    with pytest.raises(HomeAssistantError) as changed:
        await timers.async_edit_day(
            "user_timer", 0, expected, (), authorize=lambda: None
        )
    assert changed.value.translation_key == "assist_schedule_changed"
    assert changed.value.translation_domain == DOMAIN

    timers.async_mark_due()
    with pytest.raises(HomeAssistantError) as unknown:
        await timers.async_edit_day("user_timer", 0, SAVED, (), authorize=lambda: None)
    assert unknown.value.translation_key == "assist_schedule_unknown"
    assert unknown.value.translation_domain == DOMAIN
    assert [payload for payload in schedule_writes(proxy) if payload[0] == 1] == [
        encode_schedule_day(3, 0, SAVED)
    ]


async def test_assist_edit_refuses_to_round_an_untouched_fractional_period(
    hass, fake_bt
) -> None:
    proxy = with_schedules(fake_bt.add())
    # The canonical read format retains fractional temperatures.
    proxy.schedule[3, 0] = record(3, 0, "061e091e1505" + USER[12:])
    coordinator = await setup(hass, make_entry(hass))
    timers = coordinator.timers
    expected = timers.observed_day("user_timer", 0)
    assert expected is not None and expected[0].temperature_c == 21.5

    with pytest.raises(HomeAssistantError) as err:
        await timers.async_edit_day(
            "user_timer", 0, expected, expected[:3], authorize=lambda: None
        )
    assert err.value.translation_key == "invalid_schedule"
    assert err.value.translation_domain == DOMAIN
    assert err.value.translation_placeholders == {
        "reason": "Invalid period temperature"
    }
    assert not [payload for payload in schedule_writes(proxy) if payload[0] == 1]

    await timers.async_edit_day(
        "user_timer", 0, expected, expected[1:], authorize=lambda: None
    )
    assert timers.observed_day("user_timer", 0) == expected[1:]
    assert [payload for payload in schedule_writes(proxy) if payload[0] == 1] == [
        encode_schedule_day(3, 0, expected[1:])
    ]


async def test_assist_edit_offline_does_not_queue_later_write(hass, fake_bt) -> None:
    proxy = with_schedules(fake_bt.add())
    coordinator = await setup(hass, make_entry(hass))
    timers = coordinator.timers
    del proxy.schedule[3, 1]
    timers.async_mark_due()
    await coordinator.async_refresh()
    expected = timers.observed_day("user_timer", 0)
    assert expected is not None
    proxy.connect_error = BleakError("link lost before preflight")

    with pytest.raises(HomeAssistantError):
        await timers.async_edit_day(
            "user_timer", 0, expected, SAVED, authorize=lambda: None
        )
    assert not timers.keeper.pending
    assert timers.observed_day("user_timer", 0) is None

    proxy.connect_error = None
    proxy.schedule[3, 1] = record(3, 1, "061e091e1600" + USER[12:])
    await coordinator.async_refresh()
    assert timers.observed_day("user_timer", 0) == expected
    assert not [payload for payload in schedule_writes(proxy) if payload[0] == 1]
    tuesday = timers.observed_day("user_timer", 1)
    assert tuesday is not None and tuesday[0].temperature_c == 22


async def test_an_old_timer_poll_cannot_undo_a_confirmed_assist_edit(
    hass, fake_bt
) -> None:
    proxy = with_schedules(fake_bt.add())
    coordinator = await setup(hass, make_entry(hass))
    timers = coordinator.timers

    timers.async_mark_due()
    requested, generation = timers.records_due(), timers.generation
    _, _, old_poll = await coordinator.link.async_snapshot(programmes=requested)
    timers.async_mark_due()
    await coordinator.async_refresh()
    expected = timers.observed_day("user_timer", 0)
    assert expected is not None

    await timers.async_edit_day(
        "user_timer", 0, expected, SAVED, authorize=lambda: None
    )
    timers.async_poll_read(old_poll, requested, generation)
    assert timers.observed_day("user_timer", 0) == SAVED
    assert all(
        payload[0] != 1 or payload[:3] == b"\x01\x03\x00"
        for payload in schedule_writes(proxy)
    )


async def test_observed_days_distinguish_empty_missing_and_out_of_week(
    hass, fake_bt
) -> None:
    proxy = with_schedules(fake_bt.add())
    proxy.schedule[3, 0] = record(3, 0, "000000000000" * 4)
    coordinator = await setup(hass, make_entry(hass))
    timers = coordinator.timers

    assert timers.observed_day("user_timer", 0) == ()
    assert timers.observed_day("user_timer", -1) is None
    assert timers.observed_day("user_timer", 7) is None
    assert timers.observed_day("unknown_programme", 0) is None
