"""The temperature a heater heats towards, Auto included (the climate target)."""

from __future__ import annotations

import dataclasses
from datetime import datetime, time, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from homeassistant.util import dt as dt_util
from pytest_homeassistant.common import MockConfigEntry
from test_entities import snapshot

from custom_components.dimplex_ble.const import CONF_ADDRESS, CONF_PROXY_SOURCE, DOMAIN
from custom_components.dimplex_ble.coordinator import DimplexCoordinator
from custom_components.dimplex_ble.errors import HeaterUnavailableError
from custom_components.dimplex_ble.link import SchedulePoll
from custom_components.dimplex_ble.protocol import (
    PRESET_HOME_ALL_DAY,
    SETBACK,
    SchedulePeriod,
    encode_preset_mode,
)
from custom_components.dimplex_ble.switch import DimplexAdvanceSwitch

USER_TIMER = "0103"
UNKNOWN_TIMER = "0100"
MANUAL = "0201"
THURSDAY = 3  # 26 Nov 2026
MORNING = (SchedulePeriod(time(6, 15), time(7, 30), 20),)


def coordinator(hass, data) -> DimplexCoordinator:
    link = SimpleNamespace(
        address="AA:BB:CC:DD:EE:30",
        source="proxy",
        sync_clock=True,
        clock_offset_s=None,
    )
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="Dimplex Heater 1",
        data={CONF_ADDRESS: link.address, CONF_PROXY_SOURCE: link.source},
    )
    result = DimplexCoordinator(hass, entry, link)
    entry.add_to_hass(hass)
    result.data = data
    return result


def at(hour: int, minute: int = 0) -> datetime:
    return datetime(2026, 11, 26, hour, minute, tzinfo=dt_util.get_default_time_zone())


def timer(hass, *, setback: bytes | None, mode: str = USER_TIMER, setpoint: int = 8):
    result = coordinator(hass, snapshot(mode_hex=mode, setpoint=setpoint))
    if setback is not None:
        result.settings[SETBACK] = setback
    week = [None] * 7
    week[THURSDAY] = MORNING
    result.timers.weeks = {"user_timer": week}
    return result


async def read_advance(
    heater: DimplexCoordinator, freezer, sampled_at: datetime
) -> None:
    freezer.move_to(sampled_at)
    heater.link.async_snapshot = AsyncMock(
        return_value=(
            dataclasses.replace(heater.data, advance_active=True),
            {},
            SchedulePoll({}, True),
        )
    )
    await heater.async_refresh()


@pytest.mark.parametrize(
    ("mode", "programme"),
    [
        (USER_TIMER, "user_timer"),
        (UNKNOWN_TIMER, "user_timer"),
        ("0102", PRESET_HOME_ALL_DAY),
    ],
)
async def test_advance_expires_at_next_period_boundary(
    hass, freezer, mode, programme
) -> None:
    heater = timer(hass, setback=b"\x00\x08", mode=mode, setpoint=20)
    heater.timers.weeks.setdefault(programme, [None] * 7)[THURSDAY] = (
        *MORNING,
        SchedulePeriod(time(7, 30), time(9), 23),
    )
    await read_advance(heater, freezer, at(7, 29))
    switch = DimplexAdvanceSwitch(heater)
    assert switch.is_on is True
    assert heater.target_temperature_c(at(7, 29)) is None

    freezer.move_to(at(7, 30))
    assert switch.is_on is False
    assert heater.target_temperature_c(at(7, 30)) == 23

    # A missed poll retains the snapshot, not a new Advance observation.
    heater.link.async_snapshot.side_effect = HeaterUnavailableError("away")
    await heater.async_refresh()
    assert heater.target_temperature_c(at(7, 31)) == 23
    assert heater.target_temperature_c(at(10)) is None


@pytest.mark.parametrize("confirm", [True, False], ids=["readback", "missed-readback"])
async def test_reenabling_advance_shows_then_confirms_the_new_interval(
    hass, freezer, confirm
) -> None:
    heater = timer(hass, setback=b"\x00\x08", mode=UNKNOWN_TIMER, setpoint=22)
    heater.timers.weeks["user_timer"][THURSDAY] = (
        SchedulePeriod(time(5), time(6), 19),
        *MORNING,
    )
    await read_advance(heater, freezer, at(5, 59))
    switch = DimplexAdvanceSwitch(heater)
    freezer.move_to(at(6))
    assert switch.is_on is False
    assert heater.target_temperature_c() is None

    confirmed = dataclasses.replace(heater.data, setpoint_c=24)

    async def write(_address, _payload):
        assert switch.is_on is True
        assert heater.target_temperature_c() == 22

    async def refresh(_settings, _programmes):
        # The accepted request belongs to the new interval even before readback.
        assert switch.is_on is True
        assert heater.target_temperature_c() == 22
        if not confirm:
            raise HeaterUnavailableError("away")
        return confirmed, {}, SchedulePoll({}, True)

    heater.link.async_write = AsyncMock(side_effect=write)
    heater.link.async_snapshot.side_effect = refresh
    await switch.async_turn_on()
    assert switch.is_on is True
    assert heater.target_temperature_c() == (24 if confirm else 22)

    freezer.move_to(at(6, 15))
    assert switch.is_on is False
    assert heater.target_temperature_c() == 20
    freezer.move_to(at(7, 30))
    assert heater.target_temperature_c() is None


async def test_advance_does_not_apply_before_its_heater_clock_sample(
    hass, freezer
) -> None:
    heater = timer(hass, setback=b"\x00\x08", setpoint=22)
    await read_advance(heater, freezer, at(7))
    switch = DimplexAdvanceSwitch(heater)
    assert switch.is_on is True
    assert heater.target_temperature_c() is None

    freezer.move_to(at(7, 10))
    heater.link.clock_offset_s = -30 * 60  # heater now reads 06:40
    assert switch.is_on is False
    assert heater.target_temperature_c() == 20

    freezer.move_to(at(7, 59))  # 07:29 on the heater
    assert switch.is_on is True
    assert heater.target_temperature_c() is None
    freezer.move_to(at(8))  # 07:30 on the heater
    assert switch.is_on is False
    assert heater.target_temperature_c() is None


async def test_advance_does_not_follow_an_optimistic_programme_change(
    hass, freezer
) -> None:
    heater = timer(hass, setback=b"\x00\x08", setpoint=22)
    home = [None] * 7
    home[THURSDAY] = (SchedulePeriod(time(6), time(22), 23),)
    heater.timers.weeks[PRESET_HOME_ALL_DAY] = home
    await read_advance(heater, freezer, at(6, 30))
    switch = DimplexAdvanceSwitch(heater)
    assert switch.is_on is True
    assert heater.target_temperature_c() is None

    mode = encode_preset_mode(PRESET_HOME_ALL_DAY)
    confirmed = dataclasses.replace(
        heater.data, operating_mode_hex=mode.hex(), advance_active=False
    )

    async def write(_writes):
        assert switch.is_on is False
        assert heater.target_temperature_c() == 23

    heater.link.async_write_many = AsyncMock(side_effect=write)
    heater.link.async_snapshot.return_value = confirmed, {}, SchedulePoll({}, True)
    await heater.async_set_heating_mode(mode)
    assert switch.is_on is False
    assert heater.target_temperature_c() == 23
    freezer.move_to(at(22))
    assert heater.target_temperature_c() is None


async def test_advance_stays_on_when_the_programme_week_is_missing(
    hass, freezer
) -> None:
    heater = timer(hass, setback=b"\x01\x08", setpoint=22)
    heater.timers.weeks.clear()
    await read_advance(heater, freezer, at(6))
    switch = DimplexAdvanceSwitch(heater)
    freezer.move_to(at(10) + timedelta(days=1))
    assert switch.is_on is True
    assert heater.target_temperature_c() == 22


async def test_advance_stays_on_the_sample_day_but_does_not_cross_an_unread_day(
    hass, freezer
) -> None:
    heater = timer(hass, setback=b"\x00\x08", setpoint=22)
    week = heater.timers.weeks["user_timer"]
    week[THURSDAY] = None
    week[THURSDAY + 1] = MORNING
    await read_advance(heater, freezer, at(23, 58))
    switch = DimplexAdvanceSwitch(heater)
    freezer.move_to(at(23, 59))
    assert switch.is_on is True
    assert heater.target_temperature_c() is None

    friday = timedelta(days=1)
    freezer.move_to(at(0, 1) + friday)
    assert switch.is_on is False
    assert heater.target_temperature_c() is None
    freezer.move_to(at(6, 15) + friday)
    assert switch.is_on is False
    assert heater.target_temperature_c() == 20


async def test_continuous_modes_show_the_setpoint(hass) -> None:
    assert coordinator(hass, snapshot(mode_hex=MANUAL)).target_temperature_c() == 21
    assert coordinator(hass, None).target_temperature_c() is None


async def test_auto_with_setback_shows_what_the_heater_holds(hass) -> None:
    """AM6532 2026-11-26 10:05: Setback on, outside periods, setpoint 8."""
    assert timer(hass, setback=b"\x01\x08").target_temperature_c(at(10, 5)) == 8


async def test_a_period_boundary_changes_the_target_without_a_new_snapshot(
    hass,
) -> None:
    """Codex review: the programme decides, not a setpoint polled before 06:15."""
    heater = timer(hass, setback=b"\x01\x08", setpoint=8)
    assert heater.target_temperature_c(at(6, 14)) == 8
    assert heater.target_temperature_c(at(6, 15)) == 20
    assert heater.target_temperature_c(at(7, 30)) == 8
    heater.timers.weeks = {}  # programme not read yet: the heater's setpoint
    assert heater.target_temperature_c(at(6, 30)) == 8


async def test_auto_without_setback_shows_a_target_only_in_a_period(hass) -> None:
    heater = timer(hass, setback=b"\x00\x08", setpoint=20)
    assert heater.target_temperature_c(at(6, 15)) == 20
    assert heater.target_temperature_c(at(7, 30)) is None  # the period ended
    assert heater.target_temperature_c(at(10, 5)) is None


async def test_advance_swaps_the_current_period(hass, freezer) -> None:
    """A read in the gap uses the heater clock, not the next UI read's time."""
    heater = timer(hass, setback=b"\x00\x08", setpoint=22)
    heater.link.clock_offset_s = 30 * 60
    await read_advance(heater, freezer, at(5, 40))  # 06:10 on the heater
    assert heater.target_temperature_c(at(5, 44)) == 22
    assert heater.target_temperature_c(at(5, 45)) == 20  # 06:15 on the heater


async def test_advance_in_a_gap_survives_week_rollover_until_the_next_start(
    hass, freezer
) -> None:
    heater = timer(hass, setback=b"\x00\x08", setpoint=22)
    heater.timers.weeks["user_timer"] = [MORNING, None, None, None, None, None, ()]
    sunday = timedelta(days=3)
    monday = sunday + timedelta(days=1)
    await read_advance(heater, freezer, at(23, 59) + sunday)
    assert heater.target_temperature_c(at(0, 1) + monday) == 22
    assert heater.target_temperature_c(at(6, 15) + monday) == 20
    assert heater.target_temperature_c(at(7, 30) + monday) is None


async def test_the_heater_clock_decides(hass) -> None:
    heater = timer(hass, setback=b"\x00\x08", setpoint=20)
    heater.link.clock_offset_s = 30 * 60  # unsynced, or its sync write failed
    assert heater.target_temperature_c(at(6, 0)) == 20  # 06:30 on the heater
    assert heater.target_temperature_c(at(7, 15)) is None  # 07:45 on the heater
    heater.link.clock_offset_s = 0.0  # a successful sync resets it
    assert heater.target_temperature_c(at(6, 0)) is None


async def test_auto_without_a_programme_read_shows_nothing(hass) -> None:
    heater = timer(hass, setback=None)
    heater.timers.weeks = {}
    assert heater.target_temperature_c(at(6, 30)) is None
    unknown = timer(hass, setback=None, mode=UNKNOWN_TIMER, setpoint=20)
    assert unknown.target_temperature_c(at(6, 30)) == 20  # read as User Timer


async def test_home_all_day_follows_its_own_programme(hass) -> None:
    heater = timer(hass, setback=b"\x01\x08", mode="0102")
    home: list[tuple[SchedulePeriod, ...] | None] = [None] * 7
    home[THURSDAY] = (SchedulePeriod(time(6), time(22), 23),)
    heater.timers.weeks = {**heater.timers.weeks, "home_all_day": home}

    assert heater.target_temperature_c(at(10)) == 23
