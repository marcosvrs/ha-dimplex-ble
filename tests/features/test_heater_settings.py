"""Heater settings through Home Assistant's entities, against stateful fakes.

The climate entity needs HA 2026.11's ``native_*`` climate API and cannot be
added in the pinned 2026.10 test harness, so these scenarios use the other
entities. Assertions read Home Assistant's states and the heater's decoded state.
"""

from __future__ import annotations

import pytest
from fakes.heater import ADDRESS, FakeHeater
from homeassistant.exceptions import HomeAssistantError
from steps import (
    given_heater_entry,
    given_paired_heater,
    given_proxy,
    then_state,
    when_service,
    when_time_passes,
)

SECOND_ADDRESS = "AA:BB:CC:DD:EE:21"

pytestmark = pytest.mark.usefixtures("skip_dependencies")


async def test_given_a_paired_heater_when_set_up_then_the_sound_switch_is_on(
    hass, fake_bt
) -> None:
    proxy = given_proxy(fake_bt)

    entities = await given_paired_heater(hass, fake_bt, proxy, FakeHeater(sound=True))

    assert then_state(hass, entities["sound"]).state == "on"


async def test_given_a_silent_heater_when_set_up_then_the_sound_switch_is_off(
    hass, fake_bt
) -> None:
    proxy = given_proxy(fake_bt)

    entities = await given_paired_heater(hass, fake_bt, proxy, FakeHeater(sound=False))

    assert then_state(hass, entities["sound"]).state == "off"


async def test_when_the_sound_switch_is_turned_off_then_the_heater_is_silent(
    hass, fake_bt
) -> None:
    proxy = given_proxy(fake_bt)
    heater = FakeHeater(sound=True)
    entities = await given_paired_heater(hass, fake_bt, proxy, heater)

    await when_service(hass, "switch", "turn_off", entity_id=entities["sound"])

    assert heater.sound is False


async def test_when_the_boost_temperature_is_set_then_the_heater_boosts_to_it(
    hass, fake_bt
) -> None:
    proxy = given_proxy(fake_bt)
    heater = FakeHeater()
    entities = await given_paired_heater(hass, fake_bt, proxy, heater)

    await when_service(
        hass, "number", "set_value", entity_id=entities["boost_temperature"], value=25
    )

    assert heater.boost_temperature == 25


async def test_given_two_heaters_on_one_proxy_when_set_up_then_both_are_available(
    hass, fake_bt
) -> None:
    proxy = given_proxy(fake_bt)

    first = await given_paired_heater(hass, fake_bt, proxy, FakeHeater(ADDRESS))
    second = await given_paired_heater(
        hass, fake_bt, proxy, FakeHeater(SECOND_ADDRESS, sound=False)
    )

    assert then_state(hass, first["sound"]).state == "on"
    assert then_state(hass, second["sound"]).state == "off"


async def test_given_an_unpaired_heater_when_set_up_with_its_pin_then_it_bonds_to_the_proxy(
    hass, fake_bt
) -> None:
    proxy = given_proxy(fake_bt)
    heater = FakeHeater()

    entities = await given_heater_entry(hass, fake_bt, proxy, heater)

    assert proxy.source in heater.bonded
    assert then_state(hass, entities["sound"]).state == "on"


async def test_given_a_rejected_write_when_the_sound_switch_is_turned_off_then_the_service_fails(
    hass, fake_bt
) -> None:
    proxy = given_proxy(fake_bt)
    heater = FakeHeater(sound=True)
    entities = await given_paired_heater(hass, fake_bt, proxy, heater)
    heater.reject_next_write()

    with pytest.raises(HomeAssistantError):
        await when_service(hass, "switch", "turn_off", entity_id=entities["sound"])

    assert heater.sound is True


async def test_given_a_lost_link_when_the_command_is_repeated_then_the_heater_obeys(
    hass, fake_bt
) -> None:
    proxy = given_proxy(fake_bt)
    heater = FakeHeater(sound=True)
    entities = await given_paired_heater(hass, fake_bt, proxy, heater)
    heater.drop_link_after(0)
    with pytest.raises(HomeAssistantError):
        await when_service(hass, "switch", "turn_off", entity_id=entities["sound"])

    await when_service(hass, "switch", "turn_off", entity_id=entities["sound"])

    assert heater.sound is False


async def test_given_a_lost_link_when_the_next_poll_runs_then_the_sound_switch_still_shows_the_heater(
    hass, fake_bt, freezer
) -> None:
    proxy = given_proxy(fake_bt)
    heater = FakeHeater(sound=True)
    entities = await given_paired_heater(hass, fake_bt, proxy, heater)
    heater.drop_link_after(0)
    await when_time_passes(hass, freezer, minutes=6)

    await when_time_passes(hass, freezer, minutes=6)

    assert then_state(hass, entities["sound"]).state == "on"
