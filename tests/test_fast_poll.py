"""A poll sends its reads together and asks for a fast link once per connection."""

from __future__ import annotations

import asyncio

import pytest
from bleak.exc import BleakError
from fakes.heater import PIN, FakeHeater
from fakes.proxy import FakeProxy

from custom_components.dimplex_ble import link as link_module
from custom_components.dimplex_ble.errors import HeaterUnavailableError
from custom_components.dimplex_ble.link import HeaterLink
from custom_components.dimplex_ble.protocol import SNAPSHOT_FIELDS

ADDRESS = "AA:BB:CC:DD:EE:01"
# The room temperature pair, TRAC and the UI version: one selector write each
# goes out with the plain reads.
SELECTOR_CHAINS = 3


def heater_on_proxy(fake_bt) -> tuple[FakeProxy, FakeHeater]:
    proxy = fake_bt.add(FakeProxy(force_disconnect=True))
    heater = FakeHeater(ADDRESS, bonded_with=[proxy.source])
    proxy.add_heater(heater)
    return proxy, heater


def make_link(hass, proxy: FakeProxy) -> HeaterLink:
    return HeaterLink(hass, ADDRESS, proxy.source, PIN)


def params_requests(proxy: FakeProxy) -> list[tuple[int, ...]]:
    return [
        event[1:]
        for event in proxy.events
        if isinstance(event, tuple) and event[0] == "connection_params"
    ]


async def test_a_poll_sends_its_reads_together_and_reads_as_one_at_a_time(
    hass, fake_bt
) -> None:
    proxy, heater = heater_on_proxy(fake_bt)
    heater.room_temperature = 21.0
    heater.lcd_temperature = 23.5
    one_at_a_time, _, _ = await make_link(hass, proxy).async_snapshot()
    assert proxy.peak_in_flight == 1

    # Each operation now takes a few loop turns, so operations sent together overlap.
    proxy.gatt_turns = 3
    together, _, _ = await make_link(hass, proxy).async_snapshot()

    assert proxy.peak_in_flight == len(SNAPSHOT_FIELDS) + SELECTOR_CHAINS
    # Both room temperature records share one selector: never interleaved.
    assert together.current_temperature_c == 21.0
    assert together.lcd_temperature_c == 23.5
    assert together == one_at_a_time


async def test_a_failed_operation_ends_the_ones_sent_with_it(
    hass, fake_bt, monkeypatch
) -> None:
    proxy, heater = heater_on_proxy(fake_bt)
    link = make_link(hass, proxy)

    async def no_clock_check(self, client) -> None:
        return None

    # The clock check reads before the snapshot; the held reads must be the snapshot's.
    monkeypatch.setattr(HeaterLink, "_check_clock", no_clock_check)
    proxy.read_gate = hass.loop.create_future()  # the plain reads never answer
    heater.reject_next_write()  # the first selector write fails

    with pytest.raises(HeaterUnavailableError):
        await link.async_snapshot()

    assert not link.connected
    assert proxy.in_flight == 0


async def test_a_cancelled_poll_lets_the_ended_operations_unwind_before_the_disconnect(
    hass, fake_bt, monkeypatch
) -> None:
    proxy, heater = heater_on_proxy(fake_bt)
    link = make_link(hass, proxy)

    async def no_clock_check(self, client) -> None:
        return None

    monkeypatch.setattr(HeaterLink, "_check_clock", no_clock_check)
    proxy.read_gate = hass.loop.create_future()  # the plain reads never answer
    proxy.read_unwind_gate = hass.loop.create_future()  # and unwind slowly
    heater.reject_next_write()  # the first selector write fails
    poll = hass.async_create_task(link.async_snapshot())
    for _ in range(20):
        await asyncio.sleep(0)

    poll.cancel()  # Home Assistant gives up on the poll during the cleanup
    for _ in range(20):
        await asyncio.sleep(0)
    assert "disconnect" not in proxy.events

    proxy.read_unwind_gate.set_result(None)
    with pytest.raises(asyncio.CancelledError):
        await poll
    events = [e if isinstance(e, str) else e[0] for e in proxy.events]
    assert events.index("disconnect") > max(
        i for i, e in enumerate(events) if e == "read_unwound"
    )
    assert not link.connected


async def test_a_new_link_asks_once_for_a_fast_link_without_slave_latency(
    hass, fake_bt
) -> None:
    proxy, _ = heater_on_proxy(fake_bt)
    link = make_link(hass, proxy)

    await link.async_pair(int(PIN))  # the setup flow pairs, then verifies on that link
    await link.async_snapshot()
    assert params_requests(proxy) == [(6, 12, 0, 400)]

    await link.async_snapshot()  # the next poll opens a new link
    assert params_requests(proxy) == [(6, 12, 0, 400)] * 2


async def test_a_refused_fast_link_costs_only_speed(hass, fake_bt) -> None:
    proxy, heater = heater_on_proxy(fake_bt)
    heater.room_temperature = 20.5
    proxy.connection_params_error = BleakError("Connection params update failed")

    snapshot, _, _ = await make_link(hass, proxy).async_snapshot()

    assert snapshot.current_temperature_c == 20.5


async def test_an_unanswered_fast_link_request_is_given_up(
    hass, fake_bt, monkeypatch
) -> None:
    proxy, heater = heater_on_proxy(fake_bt)
    heater.room_temperature = 20.5
    monkeypatch.setattr(link_module, "CONNECTION_PARAMS_TIMEOUT_S", 0.01)
    proxy.connection_params_gate = hass.loop.create_future()  # never answered

    snapshot, _, _ = await make_link(hass, proxy).async_snapshot()

    assert snapshot.current_temperature_c == 20.5


async def test_a_client_without_connection_parameters_still_polls(
    hass, fake_bt, monkeypatch
) -> None:
    proxy, heater = heater_on_proxy(fake_bt)
    heater.room_temperature = 20.5
    monkeypatch.delattr("fakes.proxy.FakeClient.set_connection_params")

    snapshot, _, _ = await make_link(hass, proxy).async_snapshot()

    assert snapshot.current_temperature_c == 20.5
