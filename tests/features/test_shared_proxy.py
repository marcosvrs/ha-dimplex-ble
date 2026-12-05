"""Several heaters on one proxy, against stateful fakes.

The heater starts encryption as its link opens, and a second encryption on the
proxy while one runs fails and deletes that heater's bond. An ESP32-S3 proxy
refuses a third link without the GATT cache. These scenarios check that
heaters sharing a proxy keep their bonds and never hold more than two links.
"""

from __future__ import annotations

import pytest
from fakes.heater import ADDRESS, FakeHeater
from steps import (
    given_paired_heater,
    given_proxy,
    then_state,
    when_polls_start,
    when_the_polls_finish,
    when_time_passes,
)

SECOND_ADDRESS = "AA:BB:CC:DD:EE:21"
THIRD_ADDRESS = "AA:BB:CC:DD:EE:22"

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


async def given_heaters(hass, fake_bt, proxy, *addresses):
    """Paired heaters on ``proxy``; each room warms to 21 °C before the next poll."""
    heaters = [FakeHeater(address, room_temperature=19.5) for address in addresses]
    entities = [
        await given_paired_heater(hass, fake_bt, proxy, heater) for heater in heaters
    ]
    for heater in heaters:
        heater.room_temperature = 21.0
    return heaters, entities


def linked(proxy, heaters) -> int:
    return sum(heater.linked_source == proxy.source for heater in heaters)


async def test_given_three_heaters_on_one_proxy_when_all_poll_at_once_then_at_most_two_links_open(
    hass, fake_bt, freezer
) -> None:
    proxy = given_proxy(fake_bt)
    heaters, entities = await given_heaters(
        hass, fake_bt, proxy, ADDRESS, SECOND_ADDRESS, THIRD_ADDRESS
    )
    proxy.peak_links = 0
    # Reads wait, so every link that opens stays open.
    proxy.read_gate = hass.loop.create_future()

    await when_polls_start(hass, freezer, seconds=61)
    open_while_reading = linked(proxy, heaters)
    proxy.read_gate.set_result(None)
    await when_the_polls_finish(hass)

    assert open_while_reading == 2
    assert proxy.peak_links == 2
    assert [current_temperature(hass, e) for e in entities] == [21.0, 21.0, 21.0]


async def test_given_another_device_connected_to_the_proxy_when_two_heaters_poll_then_one_link_opens_at_a_time(
    hass, fake_bt, freezer
) -> None:
    proxy = given_proxy(fake_bt)
    heaters, entities = await given_heaters(
        hass, fake_bt, proxy, ADDRESS, SECOND_ADDRESS
    )
    proxy.occupy_slot("a BLE lock")
    proxy.read_gate = hass.loop.create_future()

    await when_polls_start(hass, freezer, seconds=61)
    open_while_reading = linked(proxy, heaters)
    proxy.read_gate.set_result(None)
    await when_the_polls_finish(hass)

    assert open_while_reading == 1
    assert [current_temperature(hass, e) for e in entities] == [21.0, 21.0]


async def test_given_a_heater_whose_connect_is_refused_when_both_poll_then_the_other_still_polls(
    hass, fake_bt, freezer
) -> None:
    proxy = given_proxy(fake_bt)
    heaters, entities = await given_heaters(
        hass, fake_bt, proxy, ADDRESS, SECOND_ADDRESS
    )
    proxy.occupy_slot("a BLE lock")  # one link at a time
    proxy.refused.add(ADDRESS)

    await when_polls_start(hass, freezer, seconds=61)

    assert current_temperature(hass, entities[1]) == 21.0
    await when_the_polls_finish(hass)


async def test_given_a_heater_that_drops_its_link_during_a_poll_when_both_poll_then_the_other_still_polls(
    hass, fake_bt, freezer
) -> None:
    proxy = given_proxy(fake_bt)
    heaters, entities = await given_heaters(
        hass, fake_bt, proxy, ADDRESS, SECOND_ADDRESS
    )
    proxy.occupy_slot("a BLE lock")  # one link at a time
    heaters[0].drop_link_after(2)

    await when_polls_start(hass, freezer, seconds=61)

    assert current_temperature(hass, entities[1]) == 21.0
    await when_the_polls_finish(hass)


async def test_given_two_other_devices_connected_to_the_proxy_when_a_heater_polls_then_it_still_gets_a_link(
    hass, fake_bt, freezer
) -> None:
    proxy = given_proxy(fake_bt)
    _, entities = await given_heaters(hass, fake_bt, proxy, ADDRESS)
    proxy.occupy_slot("a BLE lock")
    proxy.occupy_slot("a BLE scale")

    await when_polls_start(hass, freezer, seconds=61)

    assert current_temperature(hass, entities[0]) == 21.0
    await when_the_polls_finish(hass)
