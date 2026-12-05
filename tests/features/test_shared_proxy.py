"""Several heaters on one proxy, against stateful fakes.

The heater starts encryption as its link opens, and a second encryption on the
proxy while one runs fails and deletes that heater's bond. These scenarios
check that heaters sharing a proxy keep their bonds.
"""

from __future__ import annotations

import pytest
from fakes.heater import ADDRESS, FakeHeater
from steps import given_paired_heater, given_proxy, then_state, when_time_passes

SECOND_ADDRESS = "AA:BB:CC:DD:EE:21"

pytestmark = pytest.mark.usefixtures("skip_dependencies")


async def test_given_two_heaters_on_one_proxy_when_both_poll_at_once_then_both_keep_their_bonds(
    hass, fake_bt, freezer
) -> None:
    proxy = given_proxy(fake_bt)
    first = FakeHeater(ADDRESS)
    second = FakeHeater(SECOND_ADDRESS)
    first_entities = await given_paired_heater(hass, fake_bt, proxy, first)
    second_entities = await given_paired_heater(hass, fake_bt, proxy, second)
    first.room_temperature, second.room_temperature = 20.5, 19.0
    # Each encryption takes a few loop turns, so two connects could overlap.
    proxy.encryption_turns = 5

    await when_time_passes(hass, freezer, seconds=61)

    assert proxy.bonded_on_both_sides(first)
    assert proxy.bonded_on_both_sides(second)
    assert current_temperature(hass, first_entities) == 20.5
    assert current_temperature(hass, second_entities) == 19.0


def current_temperature(hass, entities) -> float:
    return then_state(hass, entities["heater"]).attributes["current_temperature"]
