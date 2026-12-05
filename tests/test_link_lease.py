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
    proxy = fake_bt.add(FakeProxy())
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


async def test_a_wait_longer_than_a_second_is_logged(
    hass, fake_bt, monkeypatch, caplog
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

    clock.now += 4.0
    proxy.read_gate.set_result(None)
    await asyncio.gather(*polls)

    waits = [m for m in caplog.messages if m.startswith("PROXY_LINK_WAIT")]
    assert waits == [f"PROXY_LINK_WAIT {ADDRESSES[1]} via {proxy.source} 4.0s"]
