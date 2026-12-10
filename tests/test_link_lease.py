"""One proxy's links are leased in arrival order, at most PROXY_LINKS at a time."""

from __future__ import annotations

import asyncio
import logging
from types import SimpleNamespace

import pytest
from fakes.heater import PIN, FakeHeater
from fakes.proxy import FakeProxy

from custom_components.dimplex_ble import link as link_module
from custom_components.dimplex_ble.link import HeaterLink, _proxy_links

ADDRESSES = [f"AA:BB:CC:DD:EE:{n:02X}" for n in (1, 2, 3)]


async def spin() -> None:
    for _ in range(50):
        await asyncio.sleep(0)


def one_link_proxy(fake_bt) -> FakeProxy:
    """A proxy where another device's connection leaves heaters one link."""
    proxy = fake_bt.add(FakeProxy(force_disconnect=True))
    for address in ADDRESSES:
        proxy.add_heater(FakeHeater(address, bonded_with=[proxy.source]))
    proxy.occupy_slot("a BLE lock")
    return proxy


def connected_order(proxy: FakeProxy) -> list[str]:
    return [client.device.address for client in proxy.clients]


async def test_waiting_heaters_get_a_link_in_arrival_order(hass, fake_bt) -> None:
    proxy = one_link_proxy(fake_bt)
    proxy.read_gate = hass.loop.create_future()
    polls = []
    for address in ADDRESSES:
        polls.append(
            hass.async_create_task(
                HeaterLink(hass, address, proxy.source, PIN).async_snapshot()
            )
        )
        await spin()

    proxy.read_gate.set_result(None)
    await asyncio.gather(*polls)

    assert connected_order(proxy) == ADDRESSES


async def test_a_heater_cancelled_while_waiting_leaves_the_line(hass, fake_bt) -> None:
    proxy = one_link_proxy(fake_bt)
    proxy.read_gate = hass.loop.create_future()
    polls = []
    for address in ADDRESSES:
        polls.append(
            hass.async_create_task(
                HeaterLink(hass, address, proxy.source, PIN).async_snapshot()
            )
        )
        await spin()

    polls[1].cancel()
    proxy.read_gate.set_result(None)
    results = await asyncio.gather(*polls, return_exceptions=True)

    assert connected_order(proxy) == [ADDRESSES[0], ADDRESSES[2]]
    assert isinstance(results[1], asyncio.CancelledError)


async def test_a_lease_granted_to_a_cancelled_waiter_passes_to_the_next(
    hass, fake_bt
) -> None:
    proxy = one_link_proxy(fake_bt)
    links = _proxy_links(hass, proxy.source)
    holder, given_up, next_in_line = object(), object(), object()
    await links.acquire(holder, ADDRESSES[0])
    waiting = hass.async_create_task(links.acquire(given_up, ADDRESSES[1]))
    after = hass.async_create_task(links.acquire(next_in_line, ADDRESSES[2]))
    await spin()

    links.release(holder)  # grants given_up's lease ...
    waiting.cancel()  # ... which gives up before it runs
    with pytest.raises(asyncio.CancelledError):
        await waiting
    await after

    assert after.done()


async def test_a_waiter_cancelled_just_before_a_release_is_skipped(
    hass, fake_bt
) -> None:
    proxy = one_link_proxy(fake_bt)
    links = _proxy_links(hass, proxy.source)
    holder, given_up, next_in_line = object(), object(), object()
    await links.acquire(holder, ADDRESSES[0])
    waiting = hass.async_create_task(links.acquire(given_up, ADDRESSES[1]))
    after = hass.async_create_task(links.acquire(next_in_line, ADDRESSES[2]))
    await spin()

    waiting.cancel()  # still in line when ...
    links.release(holder)  # ... the lease is returned
    with pytest.raises(asyncio.CancelledError):
        await waiting
    await after

    assert after.done()


@pytest.mark.parametrize(
    ("waited", "logged"),
    [(1.0, []), (1.5, ["PROXY_LINK_WAIT {address} via {proxy} 1.5s"])],
)
async def test_only_a_wait_longer_than_a_second_is_logged(
    hass, fake_bt, monkeypatch, caplog, waited, logged
) -> None:
    caplog.set_level(logging.DEBUG, logger="custom_components.dimplex_ble")
    clock = SimpleNamespace(now=1000.0)
    monkeypatch.setattr(
        link_module, "time", SimpleNamespace(monotonic=lambda: clock.now)
    )
    proxy = one_link_proxy(fake_bt)
    proxy.read_gate = hass.loop.create_future()
    polls = []
    for address in ADDRESSES[:2]:
        polls.append(
            hass.async_create_task(
                HeaterLink(hass, address, proxy.source, PIN).async_snapshot()
            )
        )
        await spin()

    clock.now += waited
    proxy.read_gate.set_result(None)
    await asyncio.gather(*polls)

    waits = [m for m in caplog.messages if m.startswith("PROXY_LINK_WAIT")]
    assert waits == [m.format(address=ADDRESSES[1], proxy=proxy.source) for m in logged]


def poll(hass, proxy: FakeProxy, address: str):
    return hass.async_create_task(
        HeaterLink(hass, address, proxy.source, PIN).async_snapshot()
    )


async def test_a_proxy_reporting_one_slot_gets_one_link_at_a_time(
    hass, fake_bt
) -> None:
    proxy = fake_bt.add(FakeProxy(connection_slots=1))
    for address in ADDRESSES[:2]:
        proxy.add_heater(FakeHeater(address, bonded_with=[proxy.source]))
    proxy.read_gate = hass.loop.create_future()
    polls = [poll(hass, proxy, address) for address in ADDRESSES[:2]]
    await spin()

    opened = len(proxy.clients)
    proxy.read_gate.set_result(None)
    await asyncio.gather(*polls)

    assert opened == 1


async def test_a_timed_out_connect_keeps_its_lease_until_cleanup_is_submitted(
    hass, fake_bt
) -> None:
    """The leaked link is in no slot allocation: the lease stands for it."""
    proxy = one_link_proxy(fake_bt)
    proxy.connect_gate = hass.loop.create_future()
    proxy.force_disconnect_gate = hass.loop.create_future()
    given_up = poll(hass, proxy, ADDRESSES[0])
    await spin()
    given_up.cancel()
    proxy.connect_error = TimeoutError()
    proxy.connect_gate.set_result(None)
    await spin()
    proxy.connect_error = proxy.connect_gate = None
    waiting = poll(hass, proxy, ADDRESSES[1])
    await spin()
    cleanup_still_pending = not given_up.done()

    opened_while_dropping = len(proxy.clients)
    proxy.force_disconnect_gate.set_result(None)
    await waiting

    assert cleanup_still_pending
    assert opened_while_dropping == 1  # only the given-up connect
    assert connected_order(proxy) == ADDRESSES[:2]
    with pytest.raises(asyncio.CancelledError):
        await given_up


async def test_a_poll_cancelled_while_disconnecting_holds_its_link_until_it_is_down(
    hass, fake_bt
) -> None:
    proxy = one_link_proxy(fake_bt)
    proxy.disconnect_gate = hass.loop.create_future()
    first = poll(hass, proxy, ADDRESSES[0])
    await spin()
    first.cancel()
    waiting = poll(hass, proxy, ADDRESSES[1])
    await spin()

    opened_while_disconnecting = len(proxy.clients)
    proxy.disconnect_gate.set_result(None)
    proxy.disconnect_gate = None
    await waiting

    assert opened_while_disconnecting == 1
    assert connected_order(proxy) == ADDRESSES[:2]


async def test_a_proxy_that_does_not_report_its_slots_gets_two_links(
    hass, fake_bt
) -> None:
    proxy = fake_bt.add(FakeProxy(uncached_link_limit=None))
    for address in ADDRESSES:
        proxy.add_heater(FakeHeater(address, bonded_with=[proxy.source]))
    proxy.scanner.free = None  # no slot report
    proxy.read_gate = hass.loop.create_future()
    polls = [poll(hass, proxy, address) for address in ADDRESSES]
    await spin()

    opened = len(proxy.clients)
    proxy.read_gate.set_result(None)
    await asyncio.gather(*polls)

    assert opened == 2


async def test_a_heater_waiting_while_the_proxy_api_reconnects_uses_the_new_connection(
    hass, fake_bt
) -> None:
    proxy = one_link_proxy(fake_bt)
    proxy.read_gate = hass.loop.create_future()
    first = poll(hass, proxy, ADDRESSES[0])
    await spin()
    waiting = poll(hass, proxy, ADDRESSES[1])
    await spin()

    proxy.reconnect_api()
    proxy.read_gate.set_result(None)
    await asyncio.gather(first, waiting)

    assert connected_order(proxy) == ADDRESSES[:2]


async def test_a_proxy_reporting_zero_slots_counts_as_not_reporting(
    hass, fake_bt
) -> None:
    """habluetooth reports 0 slots for a proxy that does not report them."""
    proxy = fake_bt.add(FakeProxy(uncached_link_limit=None))
    for address in ADDRESSES:
        proxy.add_heater(FakeHeater(address, bonded_with=[proxy.source]))
    proxy.scanner.slots = proxy.scanner.free = 0
    proxy.read_gate = hass.loop.create_future()
    polls = [poll(hass, proxy, address) for address in ADDRESSES]
    await spin()

    opened = len(proxy.clients)
    proxy.read_gate.set_result(None)
    await asyncio.gather(*polls)

    assert opened == 2


async def test_a_cancelled_waiter_does_not_hold_up_a_later_heater(
    hass, fake_bt
) -> None:
    proxy = one_link_proxy(fake_bt)
    proxy.read_gate = hass.loop.create_future()
    first = poll(hass, proxy, ADDRESSES[0])
    await spin()
    given_up = poll(hass, proxy, ADDRESSES[1])
    await spin()
    given_up.cancel()
    await spin()

    proxy.release_slot("a BLE lock")  # room for a second link
    later = poll(hass, proxy, ADDRESSES[2])
    await spin()
    opened_while_first_reads = connected_order(proxy)
    proxy.read_gate.set_result(None)
    await asyncio.gather(first, later)

    assert opened_while_first_reads == [ADDRESSES[0], ADDRESSES[2]]


async def test_a_granted_waiters_link_is_not_counted_as_another_device(
    hass, fake_bt
) -> None:
    proxy = fake_bt.add(FakeProxy())
    links = _proxy_links(hass, proxy.source)
    first, second, third, fourth = (object() for _ in range(4))
    await links.acquire(first, ADDRESSES[0])
    proxy.occupy_slot(ADDRESSES[0])
    await links.acquire(second, ADDRESSES[1])
    proxy.occupy_slot(ADDRESSES[1])
    granted = hass.async_create_task(links.acquire(third, ADDRESSES[2]))
    await spin()
    proxy.release_slot(ADDRESSES[0])
    links.release(first)
    await granted
    proxy.occupy_slot(ADDRESSES[2])  # the granted heater connects
    last = hass.async_create_task(links.acquire(fourth, "AA:BB:CC:DD:EE:04"))
    await spin()

    proxy.release_slot(ADDRESSES[1])
    links.release(second)
    await spin()

    assert last.done()
