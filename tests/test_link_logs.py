"""The link's debug log: the tagged trail used to diagnose pairing on hardware.

Each line names the heater, the proxy route and the outcome, so a user's debug
log shows which step of connect, pair, GATT or disconnect failed and why.
"""

from __future__ import annotations

import asyncio
import logging
from types import SimpleNamespace

import pytest
from bleak.exc import BleakError
from conftest import ADDRESS, PIN, PROXY, gatt_failure, pair_failure

from custom_components.dimplex_ble import link as link_module
from custom_components.dimplex_ble.errors import HeaterAuthError, HeaterUnavailableError
from custom_components.dimplex_ble.link import HeaterLink


@pytest.fixture
def link_log(caplog, monkeypatch):
    """Debug messages of the link module, with a clock that does not move."""
    monkeypatch.setattr(link_module, "time", SimpleNamespace(monotonic=lambda: 1000.0))
    caplog.set_level(logging.DEBUG, logger=link_module.__name__)

    def messages() -> list[str]:
        return [
            r.getMessage() for r in caplog.records if r.name == link_module.__name__
        ]

    return messages


def make_link(hass) -> HeaterLink:
    return HeaterLink(hass, ADDRESS.lower(), PROXY, PIN)


async def test_a_successful_operation_logs_each_step(hass, fake_bt, link_log) -> None:
    fake_bt.add()

    await make_link(hass).async_snapshot()

    assert link_log() == [
        f"CONNECT_REQUEST {ADDRESS} via {PROXY} cache=True",
        f"CONNECT_RESULT {ADDRESS} ok 0.00s",
        f"PAIR_REQUEST {ADDRESS} via {PROXY}",
        f"PAIR_RESULT {ADDRESS} ok 0.00s",
        f"CLOCK {ADDRESS} unreadable",
        f"DISCONNECT {ADDRESS} reason=done",
        f"GATT {ADDRESS} snapshot+settings ok 0.00s",
    ]


async def test_a_fresh_connect_logs_no_cache(hass, fake_bt, link_log) -> None:
    fake_bt.add()

    await HeaterLink(hass, ADDRESS, PROXY, None).async_pair(None)

    assert link_log()[0] == f"CONNECT_REQUEST {ADDRESS} via {PROXY} cache=False"


async def test_a_failed_connect_logs_the_error(hass, fake_bt, link_log) -> None:
    proxy = fake_bt.add()
    proxy.connect_error = TimeoutError("no answer")

    with pytest.raises(HeaterUnavailableError):
        await make_link(hass).async_snapshot()

    assert link_log()[-1] == (
        f"CONNECT_RESULT {ADDRESS} failed 0.00s TimeoutError: no answer"
    )


async def test_a_failed_pairing_logs_its_code_then_disconnects(
    hass, fake_bt, link_log
) -> None:
    proxy = fake_bt.add()
    proxy.pair_errors = [pair_failure(81)]

    with pytest.raises(HeaterAuthError):
        await make_link(hass).async_snapshot()

    assert link_log()[-2:] == [
        f"PAIR_RESULT {ADDRESS} failed code=81 0.00s BleakError",
        f"DISCONNECT {ADDRESS} reason=pair_failed",
    ]


async def test_a_failed_disconnect_logs_the_error(hass, fake_bt, link_log) -> None:
    proxy = fake_bt.add()
    proxy.disconnect_error = TimeoutError("gone")

    await make_link(hass).async_snapshot()

    assert f"DISCONNECT {ADDRESS} failed TimeoutError: gone" in link_log()


async def test_an_unseen_heater_logs_the_route(hass, fake_bt, link_log) -> None:
    with pytest.raises(HeaterUnavailableError):
        await make_link(hass).async_snapshot()
    proxy = fake_bt.add()
    proxy.sees_heater = False
    with pytest.raises(HeaterUnavailableError):
        await make_link(hass).async_snapshot()

    assert link_log() == [
        f"ROUTE_NOT_SEEN {ADDRESS} via {PROXY} scanner=False",
        f"ROUTE_NOT_SEEN {ADDRESS} via {PROXY} scanner=True",
    ]


async def test_each_disconnect_logs_its_reason(hass, fake_bt, link_log) -> None:
    proxy = fake_bt.add()
    link = make_link(hass)
    await link.async_pair(int(PIN))
    proxy.reconnect_api()
    await link.async_snapshot()
    await link.async_pair(int(PIN))
    await link.async_close()

    reasons = [m for m in link_log() if m.startswith("DISCONNECT ")]
    assert reasons == [
        f"DISCONNECT {ADDRESS} reason=stale",
        f"DISCONNECT {ADDRESS} reason=done",
        f"DISCONNECT {ADDRESS} reason=close",
    ]


async def test_a_cancel_after_connect_logs_its_disconnect(
    hass, fake_bt, link_log
) -> None:
    proxy = fake_bt.add()
    proxy.connect_gate = hass.loop.create_future()
    task = hass.async_create_task(make_link(hass).async_snapshot())
    await asyncio.sleep(0)
    task.cancel()
    await asyncio.sleep(0)
    proxy.connect_gate.set_result(None)

    with pytest.raises(asyncio.CancelledError):
        await task

    assert link_log()[-1] == f"DISCONNECT {ADDRESS} reason=cancelled_after_connect"


async def test_a_link_down_logs_whether_it_was_held(hass, fake_bt, link_log) -> None:
    proxy = fake_bt.add()
    link = make_link(hass)
    await link.async_snapshot()
    proxy.clients[-1].disconnected_callback()
    await link.async_pair(int(PIN))
    proxy.clients[-1].disconnected_callback()

    assert [m for m in link_log() if m.startswith("DISCONNECTED ")] == [
        f"DISCONNECTED {ADDRESS} link down (released)",
        f"DISCONNECTED {ADDRESS} link lost",
    ]


async def test_failed_slow_reads_log_what_failed(
    hass, fake_bt, link_log, monkeypatch
) -> None:
    fake_bt.add()
    read = link_module._read_optional

    async def failing_setting(client, address):
        if address == (2, 0x0005):
            raise gatt_failure(0x0E)
        return await read(client, address)

    async def failing_schedules(client, programmes):
        raise BleakError("schedule read failed")

    monkeypatch.setattr(link_module, "_read_optional", failing_setting)
    monkeypatch.setattr(link_module, "_read_schedules", failing_schedules)

    await make_link(hass).async_snapshot(((2, 0x0005),), (1,))

    failures = [m for m in link_log() if "read failed" in m]
    assert [m.split(" att=")[0] for m in failures] == [
        f"GATT {ADDRESS} settings read failed",
        f"GATT {ADDRESS} schedules read failed",
    ]
