"""The heater's thermostat in Home Assistant, against stateful fakes.

Assertions read Home Assistant's climate state and the heater's decoded state.
"""

from __future__ import annotations

import pytest
from fakes.heater import FakeHeater
from steps import (
    given_paired_heater,
    given_proxy,
    then_state,
    when_service,
    when_time_passes,
)

pytestmark = pytest.mark.usefixtures("skip_dependencies")


async def test_given_a_manual_heater_when_set_up_then_the_thermostat_shows_its_state(
    hass, fake_bt
) -> None:
    proxy = given_proxy(fake_bt)
    heater = FakeHeater(preset="manual", target_temperature=21, room_temperature=19.5)

    entities = await given_paired_heater(hass, fake_bt, proxy, heater)

    thermostat = then_state(hass, entities["heater"])
    assert thermostat.state == "heat"
    assert thermostat.attributes["temperature"] == 21
    assert thermostat.attributes["current_temperature"] == 19.5
    assert thermostat.attributes["preset_mode"] == "manual"


async def test_when_the_target_temperature_is_set_then_the_heater_holds_it(
    hass, fake_bt
) -> None:
    proxy = given_proxy(fake_bt)
    heater = FakeHeater(target_temperature=21)
    entities = await given_paired_heater(hass, fake_bt, proxy, heater)

    await when_service(
        hass, "climate", "set_temperature", entity_id=entities["heater"], temperature=23
    )

    assert heater.target_temperature == 23
    assert then_state(hass, entities["heater"]).attributes["temperature"] == 23


async def test_when_the_mode_is_set_to_auto_then_the_heater_follows_its_timer(
    hass, fake_bt
) -> None:
    proxy = given_proxy(fake_bt)
    heater = FakeHeater(preset="manual")
    entities = await given_paired_heater(hass, fake_bt, proxy, heater)

    await when_service(
        hass, "climate", "set_hvac_mode", entity_id=entities["heater"], hvac_mode="auto"
    )

    assert heater.preset == "user_timer"
    assert then_state(hass, entities["heater"]).state == "auto"


async def test_when_the_frost_protect_preset_is_chosen_then_the_heater_protects_from_frost(
    hass, fake_bt
) -> None:
    proxy = given_proxy(fake_bt)
    heater = FakeHeater(preset="manual")
    entities = await given_paired_heater(hass, fake_bt, proxy, heater)

    await when_service(
        hass,
        "climate",
        "set_preset_mode",
        entity_id=entities["heater"],
        preset_mode="frost_protect",
    )

    assert heater.preset == "frost_protect"


async def test_when_the_boost_preset_is_chosen_then_the_heater_boosts_for_an_hour(
    hass, fake_bt
) -> None:
    proxy = given_proxy(fake_bt)
    heater = FakeHeater(preset="manual")
    entities = await given_paired_heater(hass, fake_bt, proxy, heater)

    await when_service(
        hass,
        "climate",
        "set_preset_mode",
        entity_id=entities["heater"],
        preset_mode="boost",
    )

    assert heater.preset == "boost"
    assert heater.boost_minutes == 60
    assert then_state(hass, entities["heater"]).attributes["preset_mode"] == "boost"


async def test_given_the_boost_preset_is_chosen_when_the_hour_is_up_then_the_thermostat_leaves_boost(
    hass, fake_bt, freezer
) -> None:
    proxy = given_proxy(fake_bt)
    heater = FakeHeater(preset="manual")
    entities = await given_paired_heater(hass, fake_bt, proxy, heater)
    await when_service(
        hass,
        "climate",
        "set_preset_mode",
        entity_id=entities["heater"],
        preset_mode="boost",
    )

    await when_time_passes(hass, freezer, minutes=61)

    assert then_state(hass, entities["heater"]).attributes["preset_mode"] == "manual"


async def test_when_the_away_preset_is_chosen_then_the_heater_is_away(
    hass, fake_bt
) -> None:
    proxy = given_proxy(fake_bt)
    heater = FakeHeater(preset="manual")
    entities = await given_paired_heater(hass, fake_bt, proxy, heater)

    await when_service(
        hass,
        "climate",
        "set_preset_mode",
        entity_id=entities["heater"],
        preset_mode="away",
    )

    assert heater.away is True
    assert then_state(hass, entities["heater"]).attributes["preset_mode"] == "away"


async def test_given_a_heater_set_away_on_its_panel_when_set_up_then_the_thermostat_shows_away(
    hass, fake_bt
) -> None:
    proxy = given_proxy(fake_bt)

    entities = await given_paired_heater(hass, fake_bt, proxy, FakeHeater(away=True))

    assert then_state(hass, entities["heater"]).attributes["preset_mode"] == "away"


async def test_given_the_room_warms_up_when_the_next_poll_runs_then_the_thermostat_shows_it(
    hass, fake_bt, freezer
) -> None:
    proxy = given_proxy(fake_bt)
    heater = FakeHeater(room_temperature=19.5)
    entities = await given_paired_heater(hass, fake_bt, proxy, heater)
    heater.room_temperature = 20.5

    await when_time_passes(hass, freezer, seconds=61)

    assert (
        then_state(hass, entities["heater"]).attributes["current_temperature"] == 20.5
    )
