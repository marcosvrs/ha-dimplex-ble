"""Estimated energy: the heater's estimated power integrated over time."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from conftest import ADDRESS, PIN, PROXY
from homeassistant.core import State
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util
from pytest_homeassistant.common import (
    MockConfigEntry,
    async_fire_time_changed,
    mock_restore_cache_with_extra_data,
)

from custom_components.dimplex_ble import coordinator, sensor
from custom_components.dimplex_ble.const import (
    CONF_ADDRESS,
    CONF_PASSKEY,
    CONF_PROXY_SOURCE,
    DOMAIN,
)
from custom_components.dimplex_ble.protocol import POWER_LOADING, SOUND, TRAC

pytestmark = pytest.mark.usefixtures("skip_dependencies")
FULL = b"\x01\x01\x64"  # heating, 100 % output


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def clock(monkeypatch) -> Clock:
    tick = Clock()
    monkeypatch.setattr(coordinator, "time", SimpleNamespace(monotonic=tick))
    monkeypatch.setattr(sensor, "monotonic", tick)
    return tick


def heater(fake_bt, output: bytes = FULL):
    proxy = fake_bt.add()
    proxy.services.add(POWER_LOADING)
    proxy.values[POWER_LOADING] = bytes.fromhex("f401") + bytes(6)  # 500 W
    proxy.services.add(TRAC)
    proxy.values[TRAC] = output
    return proxy


async def setup(hass):
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="Dimplex Heater AM2086",
        unique_id=ADDRESS.lower(),
        data={CONF_ADDRESS: ADDRESS, CONF_PROXY_SOURCE: PROXY, CONF_PASSKEY: PIN},
        pref_disable_polling=True,  # drive accepted observations explicitly
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    return entry.runtime_data


def energy(hass) -> State:
    entity_id = er.async_get(hass).async_get_entity_id(
        "sensor", DOMAIN, f"{ADDRESS.lower()}_estimated_energy"
    )
    return hass.states.get(entity_id)


async def tick(hass) -> None:
    async_fire_time_changed(hass, dt_util.utcnow() + sensor.ENERGY_STEP * 2)
    await hass.async_block_till_done(wait_background_tasks=True)


def assert_counted_seconds(hass, seconds: int) -> None:
    assert float(energy(hass).state) == pytest.approx(
        seconds * 500 / 3_600_000, abs=0.0000005
    )


async def test_energy_increases_on_a_timer_between_polls(hass, fake_bt, clock) -> None:
    heater(fake_bt)
    await setup(hass)
    state = energy(hass)
    assert state.attributes["unit_of_measurement"] == "kWh"
    assert state.attributes["device_class"] == "energy"
    assert state.attributes["state_class"] == "total_increasing"

    clock.now += 60
    await tick(hass)

    assert_counted_seconds(hass, 60)


async def test_fractional_seconds_count_at_the_published_resolution(
    hass, fake_bt, clock
) -> None:
    heater(fake_bt)
    await setup(hass)
    started_at = clock.now

    clock.now += 0.5
    await tick(hass)
    assert float(energy(hass).state) == 0.000069

    # At 500 W, 2.25 s is exactly halfway between two published values.
    # Use a duration just above that boundary to test rounding to six places.
    clock.now = started_at + 2.2500003
    await tick(hass)
    assert float(energy(hass).state) == 0.000313


async def test_unchanged_polls_keep_energy_increasing(hass, fake_bt, clock) -> None:
    heater(fake_bt)
    heater_coordinator = await setup(hass)

    for _ in range(5):
        clock.now += 60
        await heater_coordinator.async_refresh()
        await tick(hass)
    clock.now += 60
    await tick(hass)

    assert float(energy(hass).state) == pytest.approx(0.05)


@pytest.mark.parametrize("misses", [1, 2])
async def test_an_unreachable_heater_is_not_counted(
    hass, fake_bt, clock, misses: int
) -> None:
    proxy = heater(fake_bt)
    heater_coordinator = await setup(hass)
    clock.now += 30
    await heater_coordinator.async_refresh()  # a real, unchanged sample

    clock.now += 45
    proxy.sees_heater = False
    await heater_coordinator.async_refresh()
    assert_counted_seconds(hass, 75)  # the first miss keeps the state

    clock.now += 10  # still inside the last sample's normal lifetime
    await tick(hass)
    assert_counted_seconds(hass, 75)
    if misses == 2:
        await heater_coordinator.async_refresh()
        assert energy(hass).state == "unavailable"

    clock.now += 7200
    await tick(hass)
    if misses == 2:
        assert energy(hass).state == "unavailable"
    else:
        assert_counted_seconds(hass, 75)

    proxy.sees_heater = True
    await heater_coordinator.async_refresh()
    assert_counted_seconds(hass, 75)  # no energy credited for the outage
    clock.now += 60
    await tick(hass)
    assert_counted_seconds(hass, 135)


async def test_stopped_polls_are_bounded_by_last_accepted_sample(
    hass, fake_bt, clock
) -> None:
    heater(fake_bt)
    heater_coordinator = await setup(hass)
    clock.now += 30
    await heater_coordinator.async_refresh()

    clock.now += 15
    await tick(hass)
    assert_counted_seconds(hass, 45)

    clock.now += 15
    # An optimistic settings update notifies listeners without a GATT sample.
    with heater_coordinator.async_show(settings={SOUND: b"\x00\x00\x00"}):
        assert_counted_seconds(hass, 60)

    clock.now += 600
    await tick(hass)
    assert_counted_seconds(hass, 90)
    clock.now += 600
    await tick(hass)
    assert_counted_seconds(hass, 90)

    # Even an unchanged poll resumes counting, but not across the pause.
    await heater_coordinator.async_refresh()
    await tick(hass)
    assert_counted_seconds(hass, 90)
    clock.now += 60
    await tick(hass)
    assert_counted_seconds(hass, 150)


async def test_the_total_survives_a_restart(hass, fake_bt, clock) -> None:
    entity_id = "sensor.dimplex_heater_am2086_estimated_energy"
    er.async_get(hass).async_get_or_create(
        "sensor",
        DOMAIN,
        f"{ADDRESS.lower()}_estimated_energy",
        suggested_object_id="dimplex_heater_am2086_estimated_energy",
    )
    mock_restore_cache_with_extra_data(
        hass,
        [
            (
                State(entity_id, "1.5"),
                {"native_value": 1.5, "native_unit_of_measurement": "kWh"},
            )
        ],
    )
    heater(fake_bt, output=b"\x01\x00\x00")  # idle: nothing added
    await setup(hass)

    clock.now += 3600
    await tick(hass)

    assert float(energy(hass).state) == pytest.approx(1.5)
