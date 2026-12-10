"""The PIN responder actions on the ESPHome proxy, looked up by scanner source."""

from __future__ import annotations

import logging
import re
from types import SimpleNamespace

import pytest
from conftest import ADDRESS, PROXY, FakeProxy
from homeassistant.helpers import device_registry as dr

from custom_components.dimplex_ble import responder
from custom_components.dimplex_ble.errors import (
    HeaterUnavailableError,
    ResponderMissingError,
)

FAKE_PIN = 24680  # a fake passkey: real PINs never appear in tests
OTHER = "AA:AA:AA:AA:AA:AA"


def with_actions(proxy: FakeProxy, **keys: int) -> FakeProxy:
    """Give the proxy exactly the named actions, with the given action keys."""
    proxy.runtime.services = {
        key: SimpleNamespace(name=name, key=key) for name, key in keys.items()
    }
    return proxy


def esphome_debug(caplog, request) -> str:
    """Log like aioesphomeapi does when it sends a message; return the line."""
    caplog.clear()
    logger = logging.getLogger("aioesphomeapi.connection")
    logger.setLevel(logging.DEBUG)
    logger.debug("%s: Sending %s: %s", "proxy", "ExecuteServiceRequest", request)
    return caplog.records[-1].getMessage()


async def test_arm_without_a_pin_only_targets_the_heater(hass, fake_bt) -> None:
    proxy = fake_bt.add()

    await responder.async_arm(hass, PROXY, ADDRESS, None)

    assert proxy.actions == [
        ("dimplex_pin_arm", {"address": ADDRESS, "passkey": 1_000_000})
    ]


async def test_arm_with_a_pin_sends_it(hass, fake_bt) -> None:
    proxy = fake_bt.add()

    await responder.async_arm(hass, PROXY, ADDRESS, FAKE_PIN)

    assert proxy.actions == [
        ("dimplex_pin_arm", {"address": ADDRESS, "passkey": FAKE_PIN})
    ]


async def test_clear_sends_the_clear_action_without_arguments(hass, fake_bt) -> None:
    proxy = fake_bt.add()

    await responder.async_clear(hass, PROXY, ADDRESS)

    assert proxy.actions == [("dimplex_pin_clear", {})]


async def test_a_proxy_without_the_action_names_what_is_missing(hass, fake_bt) -> None:
    with_actions(fake_bt.add(), dimplex_pin_clear=1)

    msg = f"Proxy {PROXY} has no dimplex_pin_arm action"
    with pytest.raises(ResponderMissingError, match=f"^{re.escape(msg)}$"):
        await responder.async_arm(hass, PROXY, ADDRESS, None)


async def test_an_unknown_proxy_has_no_action(hass, fake_bt) -> None:
    msg = f"Proxy {PROXY} has no dimplex_pin_arm action"
    with pytest.raises(ResponderMissingError, match=f"^{re.escape(msg)}$"):
        await responder.async_arm(hass, PROXY, ADDRESS, None)


async def test_a_disconnected_api_makes_the_heater_unavailable(hass, fake_bt) -> None:
    proxy = fake_bt.add()
    proxy.api_connected = False

    msg = f"Proxy {PROXY} API unavailable"
    with pytest.raises(HeaterUnavailableError, match=f"^{re.escape(msg)}$") as err:
        await responder.async_arm(hass, PROXY, ADDRESS, FAKE_PIN)
    assert type(err.value) is HeaterUnavailableError


async def test_a_failed_clear_only_logs(hass, fake_bt) -> None:
    proxy = fake_bt.add()
    proxy.api_connected = False

    await responder.async_clear(hass, PROXY, ADDRESS)  # no error

    with_actions(proxy)
    await responder.async_clear(hass, PROXY, ADDRESS)  # missing action: no error


async def test_the_arm_actions_arguments_are_redacted_in_the_esphome_log(
    hass, fake_bt, caplog
) -> None:
    proxy = with_actions(fake_bt.add(), dimplex_pin_arm=41, dimplex_pin_clear=42)
    await responder.async_arm(hass, PROXY, ADDRESS, FAKE_PIN)
    proxy.api_connected = False
    await responder.async_clear(hass, PROXY, ADDRESS)

    arm = SimpleNamespace(key=41, args=str(FAKE_PIN))
    assert (
        esphome_debug(caplog, arm)
        == "proxy: Sending ExecuteServiceRequest: key: 41 args: **REDACTED**"
    )
    # Windows logs the request as a dict.
    assert (
        esphome_debug(caplog, {"key": 41, "args": str(FAKE_PIN)})
        == "proxy: Sending ExecuteServiceRequest: key: 41 args: **REDACTED**"
    )
    # Only the arm action carries the PIN; the clear action is logged as is.
    clear = SimpleNamespace(key=42, args="none")
    assert esphome_debug(caplog, clear) == (
        f"proxy: Sending ExecuteServiceRequest: {clear}"
    )
    assert esphome_debug(caplog, {"key": 42}) == (
        "proxy: Sending ExecuteServiceRequest: {'key': 42}"
    )


def test_other_esphome_log_lines_pass_unchanged(caplog) -> None:
    logger = logging.getLogger("aioesphomeapi.connection")
    logger.setLevel(logging.DEBUG)
    redact = responder._RedactPinFilter()
    responder._ARM_KEYS.add(43)

    request = SimpleNamespace(key=43)
    two = ("a", "ExecuteServiceRequest")
    record = logging.LogRecord("x", logging.DEBUG, "", 0, "%s %s", two, None)
    assert redact.filter(record) is True
    assert record.args == two

    mapping = {0: "a", 1: "ExecuteServiceRequest", 2: request}
    named = logging.LogRecord("x", logging.DEBUG, "", 0, "%(1)s", (mapping,), None)
    assert redact.filter(named) is True
    assert named.args == mapping

    other = logging.LogRecord(
        "x", logging.DEBUG, "", 0, "%s %s %s", ("a", "PingRequest", request), None
    )
    assert redact.filter(other) is True
    assert other.args == ("a", "PingRequest", request)

    four = ("a", "ExecuteServiceRequest", request, "d")
    long = logging.LogRecord("x", logging.DEBUG, "", 0, "%s %s %s %s", four, None)
    assert redact.filter(long) is True
    assert long.args == four

    plain = logging.LogRecord("x", logging.DEBUG, "", 0, "no args", None, None)
    assert redact.filter(plain) is True

    keyless = SimpleNamespace()
    caplog.clear()
    logger.debug("%s: Sending %s: %s", "p", "ExecuteServiceRequest", keyless)
    assert caplog.records[-1].getMessage() == (
        f"p: Sending ExecuteServiceRequest: {keyless}"
    )


async def test_responder_needs_both_actions(hass, fake_bt) -> None:
    fake_bt.add()
    with_actions(fake_bt.add(FakeProxy(OTHER)), dimplex_pin_arm=1)

    assert responder.has_responder(hass, PROXY)
    assert not responder.has_responder(hass, OTHER)
    with_actions(fake_bt.proxies[1], dimplex_pin_clear=1)
    assert not responder.has_responder(hass, OTHER)


async def test_responder_sources_lists_only_proxies_with_the_responder(
    hass, fake_bt
) -> None:
    fake_bt.add()
    fake_bt.add(FakeProxy(OTHER, responder=False))
    third = fake_bt.add(FakeProxy("BB:BB:BB:BB:BB:BB"))
    third.runtime.device_info = SimpleNamespace(
        bluetooth_mac_address=None, mac_address="CC:CC:CC:CC:CC:CC"
    )
    unknown = fake_bt.add(FakeProxy("DD:DD:DD:DD:DD:DD"))
    unknown.runtime.device_info = None

    assert responder.responder_sources(hass) == {PROXY, "CC:CC:CC:CC:CC:CC"}


async def test_a_proxy_without_a_bluetooth_mac_is_found_by_its_mac(
    hass, fake_bt
) -> None:
    proxy = fake_bt.add()
    proxy.runtime.device_info = SimpleNamespace(
        bluetooth_mac_address=None, mac_address=OTHER
    )

    assert responder.has_responder(hass, OTHER)
    assert not responder.has_responder(hass, PROXY)


async def test_a_proxy_is_found_after_one_without_device_info(hass, fake_bt) -> None:
    fake_bt.add(FakeProxy(OTHER)).runtime.device_info = None
    fake_bt.add()

    assert responder.has_responder(hass, PROXY)
    assert responder.is_available(hass, PROXY)


async def test_availability_follows_the_proxy_api(hass, fake_bt) -> None:
    proxy = fake_bt.add()

    assert responder.is_available(hass, PROXY)
    proxy.runtime.available = False
    assert not responder.is_available(hass, PROXY)
    assert not responder.is_available(hass, OTHER)


async def test_proxy_device_matches_only_the_proxys_own_device(hass, fake_bt) -> None:
    proxy = fake_bt.add()
    other = fake_bt.add(FakeProxy(OTHER))
    device_id = fake_bt.device_id(proxy)

    assert responder.is_proxy_device(hass, PROXY, device_id)
    assert not responder.is_proxy_device(hass, OTHER, device_id)
    assert not responder.is_proxy_device(hass, OTHER, fake_bt.device_id(proxy) + "x")
    assert responder.is_proxy_device(hass, OTHER, fake_bt.device_id(other))
    assert not responder.is_proxy_device(hass, PROXY, None)
    assert not responder.is_proxy_device(hass, "EE:EE:EE:EE:EE:EE", device_id)


async def test_proxy_name_prefers_the_users_name(hass, fake_bt) -> None:
    proxy = fake_bt.add()
    device_id = fake_bt.device_id(proxy)
    registry = dr.async_get(hass)

    registry.async_update_device(device_id, name="")
    assert responder.proxy_name(hass, PROXY) is None  # the device has no name
    registry.async_update_device(device_id, name="esp-hall")
    assert responder.proxy_name(hass, PROXY) == "esp-hall"
    registry.async_update_device(device_id, name_by_user="Hall")
    assert responder.proxy_name(hass, PROXY) == "Hall"
    assert responder.proxy_name(hass, OTHER) is None


async def test_the_debug_log_names_heater_and_proxy_but_never_the_pin(
    hass, fake_bt, caplog
) -> None:
    proxy = fake_bt.add()
    caplog.set_level(logging.DEBUG, logger="custom_components.dimplex_ble.responder")

    await responder.async_arm(hass, PROXY, ADDRESS, FAKE_PIN)
    await responder.async_arm(hass, PROXY, ADDRESS, None)
    await responder.async_clear(hass, PROXY, ADDRESS)
    proxy.api_connected = False
    await responder.async_clear(hass, PROXY, ADDRESS)

    assert [r.getMessage() for r in caplog.records] == [
        f"RESPONDER_ARM {ADDRESS} via {PROXY} pin=set",
        f"RESPONDER_ARM {ADDRESS} via {PROXY} pin=target-only",
        f"RESPONDER_CLEAR {ADDRESS} via {PROXY}",
        f"RESPONDER_CLEAR {ADDRESS} via {PROXY}",
        f"RESPONDER_CLEAR {ADDRESS} via {PROXY} failed: Proxy {PROXY} API unavailable",
    ]
    assert str(FAKE_PIN) not in caplog.text


@pytest.fixture
def responder_log(caplog):
    caplog.set_level(logging.DEBUG, logger=responder.__name__)

    def messages() -> list[str]:
        return [r.getMessage() for r in caplog.records if r.name == responder.__name__]

    return messages


async def test_force_disconnect_asks_the_proxy_to_drop_the_heater(
    hass, fake_bt, responder_log
) -> None:
    proxy = fake_bt.add(FakeProxy(force_disconnect=True))

    assert await responder.async_force_disconnect(hass, PROXY, ADDRESS)

    assert proxy.actions == [("dimplex_force_disconnect", {"address": ADDRESS})]
    assert responder_log() == [f"FORCE_DISCONNECT {ADDRESS} via {PROXY}"]


async def test_force_disconnect_skips_a_proxy_without_the_action(
    hass, fake_bt, responder_log
) -> None:
    proxy = fake_bt.add()

    assert not await responder.async_force_disconnect(hass, PROXY, ADDRESS)

    assert proxy.actions == []
    assert responder_log() == [f"FORCE_DISCONNECT {ADDRESS} via {PROXY} unsupported"]


async def test_force_disconnect_skips_an_unknown_proxy(hass, responder_log) -> None:
    await responder.async_force_disconnect(hass, PROXY, ADDRESS)

    assert responder_log() == [f"FORCE_DISCONNECT {ADDRESS} via {PROXY} unsupported"]


async def test_a_failed_force_disconnect_only_logs(
    hass, fake_bt, responder_log
) -> None:
    proxy = fake_bt.add(FakeProxy(force_disconnect=True))
    proxy.api_connected = False

    assert not await responder.async_force_disconnect(hass, PROXY, ADDRESS)

    assert responder_log() == [
        f"FORCE_DISCONNECT {ADDRESS} via {PROXY}",
        f"FORCE_DISCONNECT {ADDRESS} via {PROXY} failed: not connected",
    ]


async def test_force_disconnect_is_limited_per_heater_and_proxy(
    hass, fake_bt, monkeypatch
) -> None:
    proxy = fake_bt.add(FakeProxy(force_disconnect=True))
    other_proxy = fake_bt.add(FakeProxy(OTHER, force_disconnect=True))
    clock = SimpleNamespace(now=100.0)
    monkeypatch.setattr(responder, "time", SimpleNamespace(monotonic=lambda: clock.now))
    assert await responder.async_force_disconnect(hass, PROXY, ADDRESS)
    clock.now += 59
    assert not await responder.async_force_disconnect(hass, PROXY, ADDRESS)
    assert await responder.async_force_disconnect(hass, PROXY, OTHER)
    assert await responder.async_force_disconnect(hass, OTHER, ADDRESS)
    clock.now += 1
    assert await responder.async_force_disconnect(hass, PROXY, ADDRESS)
    assert [args["address"] for _, args in proxy.actions] == [ADDRESS, OTHER, ADDRESS]
    assert [args["address"] for _, args in other_proxy.actions] == [ADDRESS]


async def test_force_disconnect_skips_an_offline_proxy(hass, fake_bt) -> None:
    proxy = fake_bt.add(FakeProxy(force_disconnect=True))
    proxy.runtime.available = False
    assert not await responder.async_force_disconnect(hass, PROXY, ADDRESS)
    assert proxy.actions == []
