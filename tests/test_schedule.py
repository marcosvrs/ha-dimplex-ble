"""Read-only timer programme schedules (0/0x1002, ConfigR DayData layout)."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import datetime, time, timedelta
from unittest.mock import AsyncMock, patch

import pytest
import voluptuous as vol
from bleak.exc import BleakError
from conftest import FakeProxy
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from homeassistant.util import dt as dt_util
from pytest_homeassistant.common import async_fire_time_changed
from test_connection_mode import SOUND_READ, advance, kinds, make_entry, setup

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


async def test_a_heater_without_schedules_reads_as_unknown_days(hass, fake_bt) -> None:
    fake_bt.add()
    coordinator = await setup(hass, make_entry(hass))
    assert coordinator.timers.weeks["user_timer"] == [None] * 7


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
    # Each day is read back before the next one is written.
    assert [(w[0], w[2]) for w in writes] == [(1, 0), (0, 0), (1, 2), (0, 2)]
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
        ([{"start": "06:00", "end": "07:00", "temperature": 31}], "invalid_setpoint"),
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
    with_schedules(fake_bt.add())
    entry = make_entry(hass)
    coordinator = await setup(hass, entry)
    coordinator.data = replace(coordinator.data, minimum_temperature_c=None)

    period = [{"start": "07:00", "end": "09:00", "temperature": 21}]
    with pytest.raises(ServiceValidationError) as err:
        await set_schedule(
            hass, entry, programme="user_timer", days=["mon"], periods=period
        )
    assert err.value.translation_key == "setpoint_unavailable"

    coordinator.data = None
    with pytest.raises(ServiceValidationError):
        await set_schedule(
            hass, entry, programme="user_timer", days=["mon"], periods=period
        )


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


async def test_a_pending_change_survives_a_restart(hass, fake_bt, hass_storage) -> None:
    proxy = with_schedules(fake_bt.add())
    entry = make_entry(hass)
    hass_storage[f"{DOMAIN}.{entry.entry_id}.schedules"] = {
        "version": 1,
        "key": f"{DOMAIN}.{entry.entry_id}.schedules",
        "data": {
            "backup": {},
            "pending": {"user_timer": {"4": [["07:00", "09:00", 21]]}},
        },
    }

    await setup(hass, entry)
    await hass.async_block_till_done(wait_background_tasks=True)

    assert proxy.schedule[(3, 4)][3:9] == bytes.fromhex("070009001500")
    assert entry.runtime_data.timers.keeper.pending == {}
    assert pending_issue(hass, entry) is None


async def test_a_refused_day_is_not_retried(hass, fake_bt) -> None:
    proxy = with_schedules(fake_bt.add())
    entry = make_entry(hass)
    coordinator = await setup(hass, entry)
    coordinator.timers.keeper.queue("user_timer", {1: SAVED})
    proxy.saves_schedules = False  # the heater keeps its own record

    await coordinator.async_refresh()
    await hass.async_block_till_done(wait_background_tasks=True)

    assert coordinator.timers.keeper.pending == {}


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

    saves = [w for w in schedule_writes(proxy) if w[0] == 1]
    assert len(saves) == 21  # 3 programmes x 7 days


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
    assert result["user_timer"] == {"heater": None, "pending": {}, "backup": None}


@pytest.mark.parametrize("temperature", [21.9, "21.5", True, "warm"])
async def test_set_schedule_refuses_fractional_temperatures(
    hass, fake_bt, temperature
) -> None:
    proxy = with_schedules(fake_bt.add())
    entry = make_entry(hass)
    await setup(hass, entry)
    proxy.events.clear()

    # Text fails the schema; numbers get the climate's translated error.
    with pytest.raises((vol.Invalid, ServiceValidationError)) as err:
        await set_schedule(
            hass,
            entry,
            programme="user_timer",
            days=["mon"],
            periods=[{"start": "07:00", "end": "09:00", "temperature": temperature}],
        )
    if isinstance(err.value, ServiceValidationError):
        assert err.value.translation_key == "invalid_setpoint"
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


async def test_a_failed_setting_read_does_not_starve_the_schedule_read(
    hass, fake_bt
) -> None:
    """Codex review: a slow-setting GATT error must not hide the calendars."""
    from custom_components.dimplex_ble.protocol import SOUND

    proxy = with_schedules(fake_bt.add())
    proxy.fail_read(SOUND, BleakError("sound characteristic errored"))

    coordinator = await setup(hass, make_entry(hass))

    # The failing setting never confirms, but the schedules still loaded.
    assert len(schedule_writes(proxy)) == 21
    assert coordinator.timers.weeks["user_timer"][0] is not None

    # Sound is retried by the next poll; the schedules are in hand.
    proxy.events.clear()
    await coordinator.async_refresh()
    assert proxy.events.count(SOUND_READ) == 1
    assert schedule_writes(proxy) == []


async def test_a_schedule_read_failure_keeps_the_poll_and_retries(
    hass, fake_bt
) -> None:
    """The snapshot and settings succeed; only the schedule read errors."""
    from custom_components.dimplex_ble.protocol import SCHEDULE

    proxy = with_schedules(fake_bt.add())
    proxy.fail_read(SCHEDULE, BleakError("schedule read errored"))

    coordinator = await setup(hass, make_entry(hass))

    assert coordinator.last_update_success  # the poll still succeeded
    assert coordinator.timers.weeks == {}  # nothing decoded, so nothing stored

    # Retried by the next poll, which now gets every programme.
    proxy.heal_read(SCHEDULE)
    proxy.events.clear()
    await coordinator.async_refresh()
    assert len(schedule_writes(proxy)) == 21
    assert coordinator.timers.weeks["user_timer"][0] is not None


async def test_a_save_refused_for_another_reason_is_not_queued(hass, fake_bt) -> None:
    """Only an unreachable heater queues; e.g. a missing characteristic raises."""
    from custom_components.dimplex_ble.errors import CharacteristicError

    with_schedules(fake_bt.add())
    entry = make_entry(hass)
    coordinator = await setup(hass, entry)
    coordinator.link.async_save_schedule = AsyncMock(
        side_effect=CharacteristicError("no schedule characteristic")
    )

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
        proxy.fail_read((0, 0x1002), BleakError("schedule not read yet"))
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
        assert schedule_writes(proxy) == []
        assert proxy.schedule[2, 0][7:9] == b"\x15\x05"
    else:
        proxy.heal_read((0, 0x1002))
        await coordinator.timers.async_restore("home_all_day")
        assert proxy.schedule[2, 0][7:9] == b"\x15\x00"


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
