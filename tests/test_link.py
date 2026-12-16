"""Contract tests for HeaterLink against a fake ESPHome proxy."""

from __future__ import annotations

import asyncio
import logging
import re
from datetime import time
from types import SimpleNamespace

import pytest
from bleak.exc import BleakError
from conftest import (
    ADDRESS,
    PIN,
    PROXY,
    FakeProxy,
    FakeServices,
    gatt_failure,
    heater_services,
    pair_failure,
)
from fakes.gatt import FakeChar, FakeService
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError

from custom_components.dimplex_ble import link as link_module
from custom_components.dimplex_ble.errors import (
    CREDENTIAL_REJECTED_CODES,
    CharacteristicError,
    HeaterAuthError,
    HeaterNotSeenError,
    HeaterUnavailableError,
    ProxyUnavailableError,
    ResponderMissingError,
    pair_error_code,
    to_homeassistant_error,
)
from custom_components.dimplex_ble.link import (
    CONNECT_TIMEOUT,
    LINK_DOWN_TIMES,
    PROXY_LINK_LEASES,
    SECURITY_LOCKS,
    HeaterLink,
)
from custom_components.dimplex_ble.protocol import (
    CLOCK,
    DISPLAY_UNIT,
    OTA_COMMAND_UUID,
    ROOM_TEMPERATURE,
    SCHEDULE,
    SOUND,
    TRAC,
    UI_VERSION,
    DimplexProtocolError,
    SchedulePeriod,
    gatt_uuid_candidates,
)
from custom_components.dimplex_ble.responder import async_arm, has_responder

SETPOINT = (0, 0x1023)


def make_link(hass, passkey: str | None = PIN) -> HeaterLink:
    return HeaterLink(hass, ADDRESS.lower(), PROXY, passkey)


def first_connect(proxy):
    return next(e for e in proxy.events if isinstance(e, tuple) and e[0] == "connect")


def kinds(events):
    return [e if isinstance(e, str) else e[0] for e in events]


async def test_connect_then_pair_then_gatt_in_order(hass, fake_bt) -> None:
    proxy = fake_bt.add()
    link = make_link(hass)

    snapshot, _, _ = await link.async_snapshot()

    assert snapshot.model == "QRAD100E"
    assert snapshot.setpoint_c == 21
    assert snapshot.display_unit == 0
    first_read = kinds(proxy.events).index("read")
    # The heater starts SMP as soon as the link is up, so the responder is
    # targeted before connect (hardware 2026-11-24 16:13).
    assert kinds(proxy.events)[:first_read] == [
        "action",
        "connect",
        "pair_start",
        "pair_end",
        "action",
        # Once per link, after the pairing released the proxy's security lock.
        "connection_params",
    ]
    assert proxy.events[1] == ("connect", False, True)
    assert proxy.actions == [
        ("dimplex_pin_arm", {"address": ADDRESS, "passkey": 12345}),
        ("dimplex_pin_clear", {}),
    ]
    assert proxy.clients[0].timeout == CONNECT_TIMEOUT
    assert proxy.events[-1] == "disconnect"  # released once the work is done
    assert not link.connected


async def test_every_operation_connects_pairs_and_disconnects(hass, fake_bt) -> None:
    proxy = fake_bt.add()
    link = make_link(hass)
    await link.async_snapshot()
    await link.async_snapshot()

    assert kinds(proxy.events).count("connect") == 2
    assert kinds(proxy.events).count("pair_start") == 2
    assert kinds(proxy.events).count("disconnect") == 2


async def read(link: HeaterLink, address: tuple[int, int]) -> bytes | None:
    """Read one setting the way every poll does."""
    _, values, _ = await link.async_snapshot((address,))
    return values.get(address)


async def test_proxy_api_reconnect_invalidates_the_cached_client(hass, fake_bt) -> None:
    """The setup flow pairs and keeps the link for its verification read."""
    proxy = fake_bt.add()
    link = make_link(hass)
    await link.async_pair(int(PIN))

    proxy.reconnect_api()
    proxy.disconnect_error = BleakError("API connection is gone")
    await read(link, (2, 0x0005))

    assert len(proxy.clients) == 2
    assert "disconnect" in proxy.events
    assert kinds(proxy.events).count("pair_start") == 2


async def test_proxy_is_resolved_after_waiting_for_the_pairing_lock(
    hass, fake_bt
) -> None:
    proxy = fake_bt.add()
    old_scanner = proxy.scanner
    lock = link_module._security_lock(hass, PROXY)
    async with lock:
        poll = hass.async_create_task(make_link(hass).async_snapshot())
        await asyncio.sleep(0)
        proxy.reconnect_api()
        old_scanner.connector.client = lambda *a, **kw: pytest.fail(
            "connection went to the replaced proxy"
        )
    assert (await poll)[0].model == "QRAD100E"


async def test_no_advertisement_on_the_pinned_proxy_means_no_connect(
    hass, fake_bt
) -> None:
    proxy = fake_bt.add()
    proxy.sees_heater = False
    other = fake_bt.add(FakeProxy("AA:AA:AA:AA:AA:AA"))
    link = make_link(hass)

    with pytest.raises(HeaterUnavailableError):
        await link.async_snapshot()

    assert proxy.events == [] and other.events == []
    assert link.route() is None


async def test_missing_scanner_means_no_connect(hass, fake_bt) -> None:
    with pytest.raises(ProxyUnavailableError):
        await make_link(hass).async_snapshot()


async def test_connect_failure_is_transient(hass, fake_bt) -> None:
    proxy = fake_bt.add()
    proxy.connect_error = TimeoutError()

    with pytest.raises(HeaterUnavailableError):
        await make_link(hass).async_snapshot()

    assert "pair_start" not in proxy.events


@pytest.mark.parametrize("code", sorted(CREDENTIAL_REJECTED_CODES))
async def test_rejected_pin_codes_are_auth_errors(hass, fake_bt, code) -> None:
    proxy = fake_bt.add()
    proxy.pair_errors = [pair_failure(code)]

    with pytest.raises(HeaterAuthError):
        await make_link(hass).async_snapshot()

    assert kinds(proxy.events)[-3:] == ["pair_end", "disconnect", "action"]


@pytest.mark.parametrize(
    "error",
    [
        # Never observed on hardware; only 81 is a confirmed wrong PIN (H8).
        pair_failure(78),
        pair_failure(80),
        pair_failure(88),
        pair_failure(99),
        pair_failure(102),
        TimeoutError(),
        BleakError("BLE device disconnected during pair operation"),
        NotImplementedError("Pairing is not available"),
    ],
)
async def test_other_pair_failures_are_transient(hass, fake_bt, error) -> None:
    proxy = fake_bt.add()
    proxy.pair_errors = [error]

    with pytest.raises(HeaterUnavailableError):
        await make_link(hass).async_snapshot()

    assert kinds(proxy.events)[-2:] == ["disconnect", "action"]
    assert proxy.actions[-1] == ("dimplex_pin_clear", {})


@pytest.mark.parametrize(
    ("att", "drops_link"),
    [
        (0x05, False),
        (0x08, False),
        (0x0C, False),
        (0x0F, False),
        (0x0E, False),
        (0x02, True),
    ],
)
async def test_gatt_errors_after_pairing_are_transient(
    hass, fake_bt, att, drops_link
) -> None:
    proxy = fake_bt.add()
    error = gatt_failure(att)
    proxy.fail_read(DISPLAY_UNIT, error, drops_link=drops_link)
    link = make_link(hass)

    with pytest.raises(HeaterUnavailableError) as err:
        await link.async_snapshot()

    assert err.value.__cause__ is error
    assert proxy.events[-1] == "disconnect"
    assert not link.connected


@pytest.mark.parametrize("att", [0x02, 0x06, 0x0A])
async def test_optional_field_read_refusal_does_not_fail_snapshot(
    hass, fake_bt, att
) -> None:
    proxy = fake_bt.add()
    proxy.fail_read(DISPLAY_UNIT, gatt_failure(att))
    link = make_link(hass)

    snapshot, values, _ = await link.async_snapshot((SETPOINT, DISPLAY_UNIT, SOUND))

    assert snapshot.display_unit is None
    assert snapshot.model == "QRAD100E"
    assert snapshot.setpoint_c == 21
    assert snapshot.preemptive_heating is True
    assert values == {SETPOINT: b"\x15\x00", DISPLAY_UNIT: None, SOUND: b"\x01\x00\x00"}
    assert not link.connected


@pytest.mark.parametrize("address", [SOUND, SCHEDULE])
@pytest.mark.parametrize(
    "make_error",
    [
        pytest.param(lambda: gatt_failure(0x05), id="auth"),
        pytest.param(lambda: gatt_failure(0x0E), id="unlikely-error"),
        pytest.param(TimeoutError, id="timeout"),
        pytest.param(lambda: BleakError("proxy read failed"), id="statusless"),
    ],
)
async def test_slow_read_errors_fail_snapshot_on_a_live_link(
    hass, fake_bt, address, make_error
) -> None:
    proxy = fake_bt.add()
    if address == SCHEDULE:
        proxy.services.add(SCHEDULE)
        proxy.values[SCHEDULE] = bytes(31)
    error = make_error()
    proxy.fail_read(address, error)

    link = make_link(hass)
    settings = (SOUND,) if address == SOUND else ()
    programmes = ((1, 0),) if address == SCHEDULE else ()
    with pytest.raises(HeaterUnavailableError) as err:
        await link.async_snapshot(settings, programmes)

    assert err.value.__cause__ is error
    assert proxy.events[-1] == "disconnect"
    assert not link.connected


async def test_responder_missing_blocks_pairing(hass, fake_bt) -> None:
    proxy = fake_bt.add(FakeProxy(responder=False))

    with pytest.raises(
        ResponderMissingError, match=exact("The pinned proxy has no PIN responder")
    ):
        await make_link(hass).async_snapshot()

    # Arming precedes connect, so a proxy without the responder is never
    # connected to at all.
    assert "connect" not in kinds(proxy.events)


async def test_proxy_api_down_blocks_pairing(hass, fake_bt) -> None:
    proxy = fake_bt.add()
    proxy.api_connected = False

    with pytest.raises(HeaterUnavailableError):
        await make_link(hass).async_snapshot()

    assert "pair_start" not in proxy.events


async def test_no_stored_pin_arms_target_only(hass, fake_bt) -> None:
    proxy = fake_bt.add()
    await make_link(hass, passkey=None).async_pair(None)

    assert proxy.actions[0] == (
        "dimplex_pin_arm",
        {"address": ADDRESS, "passkey": 1_000_000},
    )
    assert first_connect(proxy) == ("connect", False, False)


async def test_cancel_during_pair_never_disconnects_before_pair_ends(
    hass, fake_bt
) -> None:
    proxy = fake_bt.add()
    proxy.pair_gate = hass.loop.create_future()
    link = make_link(hass)
    task = hass.async_create_task(link.async_snapshot())
    await asyncio.sleep(0)
    assert proxy.events[-1] == "pair_start"

    task.cancel()
    await asyncio.sleep(0)
    task.cancel()  # a second cancel must not abort the wait either
    await asyncio.sleep(0)
    assert "disconnect" not in proxy.events

    proxy.pair_errors = [pair_failure(99)]
    proxy.pair_gate.set_result(None)
    with pytest.raises(asyncio.CancelledError):
        await task
    assert kinds(proxy.events)[-3:] == ["pair_end", "disconnect", "action"]


async def test_cancel_after_pair_success_disconnects(hass, fake_bt) -> None:
    proxy = fake_bt.add()
    proxy.pair_gate = hass.loop.create_future()
    task = hass.async_create_task(make_link(hass).async_snapshot())
    await asyncio.sleep(0)
    task.cancel()
    await asyncio.sleep(0)
    proxy.pair_gate.set_result(None)

    with pytest.raises(asyncio.CancelledError):
        await task
    assert "read" not in kinds(proxy.events)
    assert kinds(proxy.events)[-2:] == ["disconnect", "action"]


async def test_cancel_during_gatt_disconnects_and_reraises(hass, fake_bt) -> None:
    proxy = fake_bt.add()
    proxy.read_gate = hass.loop.create_future()
    task = hass.async_create_task(make_link(hass).async_snapshot())
    await asyncio.sleep(0)
    task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await task
    assert proxy.events[-1] == "disconnect"


async def test_close_waits_for_in_flight_pair_then_closes_once(hass, fake_bt) -> None:
    proxy = fake_bt.add()
    proxy.pair_gate = hass.loop.create_future()
    link = make_link(hass)
    poll = hass.async_create_task(link.async_snapshot())
    await asyncio.sleep(0)
    close = hass.async_create_task(link.async_close())
    await asyncio.sleep(0)
    assert "disconnect" not in proxy.events

    proxy.pair_gate.set_result(None)
    await poll
    await close
    await link.async_close()

    assert proxy.events.count("disconnect") == 1
    assert kinds(proxy.events).index("disconnect") > kinds(proxy.events).index("read")
    with pytest.raises(HeaterUnavailableError):
        await link.async_snapshot()


async def test_disconnect_errors_are_swallowed(hass, fake_bt) -> None:
    proxy = fake_bt.add()
    proxy.disconnect_error = TimeoutError()
    link = make_link(hass)
    await link.async_snapshot()

    await link.async_close()

    assert proxy.events[-1] == "disconnect"


async def test_snapshot_and_write_are_serialized(hass, fake_bt) -> None:
    proxy = fake_bt.add()
    proxy.read_gate = hass.loop.create_future()
    link = make_link(hass)
    snapshot = hass.async_create_task(link.async_snapshot())
    await asyncio.sleep(0)
    write = hass.async_create_task(link.async_write(SETPOINT, b"\x16\x00"))
    await asyncio.sleep(0)
    # The snapshot's own selector writes may go out; the setpoint write waits.
    assert not [e for e in proxy.events if e[:1] == ("write",) and e[2] == b"\x16\x00"]

    proxy.read_gate.set_result(None)
    await snapshot
    await write
    setpoint_write = next(
        i for i, e in enumerate(proxy.events) if e[0] == "write" and e[1][4:8] == "1023"
    )
    assert setpoint_write > proxy.events.index("disconnect")  # after the snapshot
    assert proxy.events[-1] == "disconnect"


async def test_one_proxy_runs_one_pairing_at_a_time(hass, fake_bt) -> None:
    proxy = fake_bt.add()
    proxy.pair_gate = hass.loop.create_future()
    first = hass.async_create_task(make_link(hass).async_snapshot())
    await asyncio.sleep(0)
    second_link = HeaterLink(hass, "AA:BB:CC:DD:EE:21", PROXY, PIN)
    second = hass.async_create_task(second_link.async_snapshot())
    await asyncio.sleep(0)
    assert kinds(proxy.events).count("pair_start") == 1

    proxy.pair_gate.set_result(None)
    await first
    await second
    starts = [i for i, e in enumerate(proxy.events) if e == "pair_start"]
    ends = [i for i, e in enumerate(proxy.events) if e == "pair_end"]
    assert ends[0] < starts[1]


async def test_write_uses_the_characteristic_write_mode(hass, fake_bt) -> None:
    proxy = fake_bt.add()
    proxy.services.add((0, 0x1007), ("write-without-response",))
    link = make_link(hass)

    await link.async_write(SETPOINT, b"\x16\x00")
    await link.async_write((0, 0x1007), b"\x01")

    writes = [e for e in proxy.events if e[0] == "write"]
    assert writes[0][2:] == (b"\x16\x00", True)
    assert writes[1][2:] == (b"\x01", False)


async def test_write_rejects_missing_or_read_only_characteristics(
    hass, fake_bt
) -> None:
    proxy = fake_bt.add()
    proxy.services.add((0, 0x100B), ("read",))
    link = make_link(hass)

    with pytest.raises(CharacteristicError, match="^Characteristic was not found$"):
        await link.async_write((0, 0x102A), b"\x00")
    with pytest.raises(CharacteristicError, match="^Characteristic is not writable$"):
        await link.async_write((0, 0x100B), b"\x00")
    assert not link.connected  # released even when the write is refused


@pytest.mark.parametrize("selector_write", [False, True])
async def test_gatt_failure_during_write_drops_the_link(
    hass, fake_bt, selector_write
) -> None:
    proxy = fake_bt.add()
    link = make_link(hass)
    error = gatt_failure(0x02)

    def fail_write(_address, _payload):
        raise error

    proxy.on_write = fail_write
    with pytest.raises(HeaterUnavailableError) as err:
        if selector_write:
            await link.async_snapshot()
        else:
            await link.async_write(SETPOINT, b"\x16\x00")

    assert err.value.__cause__ is error
    assert proxy.events[-1] == "disconnect"
    assert not link.connected


async def test_optional_and_selector_reads_skip_unusable_characteristics(
    hass, fake_bt
) -> None:
    proxy = fake_bt.add()
    proxy.services.services.pop("00000000-0001-1000-8000-00805f9b34fb")
    proxy.services.add((1, 0x0002), ("read",))
    proxy.services.add((3, 0x2001), ("write",))
    proxy.services.add((0, 0x1007), ("write",))
    vendor = FakeService("00000000-0000-474c-4e44-494d504c4558")
    vendor.characteristics.append(
        FakeChar("0000102a-0000-474c-4e44-494d504c4558", ["read", "write"])
    )
    proxy.services.services[vendor.uuid] = vendor
    proxy.values[(0, 0x102A)] = bytes((0, 26, 11, 30, 0, 18, 7))
    proxy.services.add((1, 0x0008), ("read", "write-without-response"))

    snapshot, _, _ = await make_link(hass).async_snapshot()

    assert snapshot.away_active is False
    assert snapshot.current_temperature_c is not None
    assert snapshot.ui_version is None
    assert snapshot.heating_active is None


async def test_group_zero_null_service_is_found(hass, fake_bt) -> None:
    proxy = fake_bt.add()
    display = "00001005-0000-1000-8000-00805f9b34fb"
    standard = FakeService("00000000-0000-1000-8000-00805f9b34fb")
    standard.characteristics.append(FakeChar(display, ["write"]))
    null = FakeService("00000000-0000-0000-0000-000000000000")
    null.characteristics.append(FakeChar(display, ["read"]))
    proxy.services = FakeServices()
    proxy.services.services.update({standard.uuid: standard, null.uuid: null})

    assert await read(make_link(hass), DISPLAY_UNIT) == b"\x00"


async def test_group_zero_does_not_match_unrelated_service(hass, fake_bt) -> None:
    proxy = fake_bt.add()
    service = FakeService("00000000-0001-1000-8000-00805f9b34fb")
    service.characteristics.append(
        FakeChar("00001005-0000-1000-8000-00805f9b34fb", ["read"])
    )
    proxy.services = FakeServices()
    proxy.services.services[service.uuid] = service

    assert await read(make_link(hass), DISPLAY_UNIT) is None


async def test_gatt_services_metadata(hass, fake_bt) -> None:
    proxy = fake_bt.add()
    services = await make_link(hass).async_gatt_services()

    assert services[0]["uuid"] == "00000000-0003-1000-8000-00805f9b34fb"
    assert services[0]["characteristics"][0]["properties"] == ["read", "write"]

    proxy.services = None
    link = make_link(hass)
    assert await link.async_gatt_services() == []
    assert await read(link, (0, 0x1005)) is None


async def test_logs_name_the_heater_and_never_the_pin(hass, fake_bt, caplog) -> None:
    caplog.set_level(logging.DEBUG, logger="custom_components.dimplex_ble")
    proxy = fake_bt.add()
    proxy.pair_errors = [pair_failure(81)]
    link = make_link(hass)
    with pytest.raises(HeaterAuthError):
        await link.async_snapshot()
    await link.async_snapshot()
    proxy.clients[-1].disconnected_callback()
    await link.async_close()

    records = [
        r for r in caplog.records if r.name.startswith("custom_components.dimplex_ble")
    ]
    messages = [r.getMessage() for r in records]
    for tag in (
        "CONNECT_REQUEST",
        "CONNECT_RESULT",
        "PAIR_REQUEST",
        "PAIR_RESULT",
        "RESPONDER_ARM",
        "RESPONDER_CLEAR",
        "DISCONNECT",
        "GATT",
    ):
        assert any(m.startswith(tag) for m in messages), tag
    assert all(ADDRESS in m for m in messages)
    assert any("code=81" in m for m in messages)
    assert not any(PIN in m or "12345" in m for m in caplog.text.splitlines())


def test_pair_error_code_parses_only_the_bleak_esphome_message() -> None:
    assert pair_error_code(pair_failure(81)) == 81
    assert pair_error_code(BleakError("Pairing failed due to error: x")) is None
    assert pair_error_code(TimeoutError("Pairing failed due to error: 81")) is None


@pytest.mark.parametrize(
    ("error", "error_type", "key"),
    [
        (HeaterUnavailableError(), HomeAssistantError, "cannot_connect"),
        (ResponderMissingError(), HomeAssistantError, "responder_missing"),
        (HeaterAuthError(), HomeAssistantError, "reauth_required"),
        (CharacteristicError(), ServiceValidationError, "characteristic_unavailable"),
        (DimplexProtocolError(), ServiceValidationError, "invalid_gatt_request"),
    ],
)
def test_errors_translate_once(error, error_type, key) -> None:
    translated = to_homeassistant_error(error)
    assert type(translated) is error_type
    assert translated.translation_key == key


async def test_unknown_proxy_has_no_responder(hass, fake_bt) -> None:
    fake_bt.add(FakeProxy("AA:AA:AA:AA:AA:AA"))

    assert not has_responder(hass, PROXY)
    with pytest.raises(ResponderMissingError):
        await async_arm(hass, PROXY, ADDRESS, None)


async def test_failed_clear_does_not_fail_the_operation(hass, fake_bt) -> None:
    proxy = fake_bt.add()

    def drop_api(data) -> None:
        proxy.api_connected = False

    proxy.on_arm = drop_api

    assert (await make_link(hass).async_snapshot())[0].model == "QRAD100E"
    assert proxy.actions == [
        ("dimplex_pin_arm", {"address": ADDRESS, "passkey": 12345})
    ]


async def test_cancel_during_connect_waits_for_connect_then_closes(
    hass, fake_bt
) -> None:
    """RC-3: an abandoned connect orphans the forming link in IDF 5.5.5."""
    proxy = fake_bt.add()
    proxy.connect_gate = hass.loop.create_future()
    task = hass.async_create_task(make_link(hass).async_snapshot())
    await asyncio.sleep(0)
    assert kinds(proxy.events) == ["action", "connect"]

    task.cancel()
    await asyncio.sleep(0)
    task.cancel()
    await asyncio.sleep(0)
    assert kinds(proxy.events) == ["action", "connect"]

    proxy.connect_gate.set_result(None)
    with pytest.raises(asyncio.CancelledError):
        await task
    assert kinds(proxy.events) == ["action", "connect", "disconnect", "action"]


async def test_cancel_during_failing_connect_waits_for_a_fresh_sighting(
    hass, fake_bt
) -> None:
    proxy = fake_bt.add()
    proxy.scanner.sighting_time = link_module.time.monotonic() - 10
    proxy.connect_gate = hass.loop.create_future()
    proxy.connect_error = TimeoutError()
    link = make_link(hass)
    task = hass.async_create_task(link.async_snapshot())
    await asyncio.sleep(0)
    task.cancel()
    await asyncio.sleep(0)

    proxy.connect_gate.set_result(None)
    with pytest.raises(asyncio.CancelledError):
        await task
    assert kinds(proxy.events) == ["action", "connect", "action"]

    proxy.connect_error = None
    with pytest.raises(HeaterNotSeenError):
        await link.async_snapshot()
    assert kinds(proxy.events).count("connect") == 1

    proxy.scanner.sighting_time = link_module.time.monotonic() + 1
    snapshot, _, _ = await link.async_snapshot()
    assert snapshot.setpoint_c == 21
    assert kinds(proxy.events).count("connect") == 2


async def test_snapshot_reads_every_verified_setting(hass, fake_bt) -> None:
    """Regression: Adaptive Start (0x1008) was dropped from the snapshot reads."""
    fake_bt.add()

    snapshot, _, _ = await make_link(hass).async_snapshot()

    assert snapshot.preemptive_heating is True


def test_only_the_hardware_confirmed_wrong_pin_code_starts_reauth() -> None:
    assert CREDENTIAL_REJECTED_CODES == {81}


async def test_cancel_right_after_the_arm_was_sent_still_clears(hass, fake_bt) -> None:
    """The proxy applied the arm, HA had no reply yet: the PIN must not stay armed."""
    proxy = fake_bt.add()
    reply = hass.loop.create_future()
    execute = proxy.api.execute_service

    async def slow_arm_reply(service, data):
        await execute(service, data)
        if service.name == "dimplex_pin_arm":
            await reply

    proxy.api.execute_service = slow_arm_reply
    task = hass.async_create_task(make_link(hass).async_snapshot())
    await asyncio.sleep(0)
    assert proxy.actions == [
        ("dimplex_pin_arm", {"address": ADDRESS, "passkey": 12345})
    ]

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert proxy.actions[-1] == ("dimplex_pin_clear", {})
    assert "connect" not in kinds(proxy.events)


async def test_pin_reaches_only_a_pairing_that_owns_the_proxy_responder(
    hass, fake_bt
) -> None:
    """One responder state per proxy: a heater waiting for the lock must not
    retarget it away from the heater that is pairing (RC-2)."""
    proxy = fake_bt.add()
    proxy.pair_gate = hass.loop.create_future()
    other = HeaterLink(hass, "AA:BB:CC:DD:EE:21", PROXY, None)
    pairing = hass.async_create_task(other.async_pair(None))
    await asyncio.sleep(0)
    waiting = make_link(hass, None)
    waiting_pair = hass.async_create_task(waiting.async_pair(None))
    await asyncio.sleep(0)
    before = list(proxy.actions)

    with pytest.raises(HeaterUnavailableError):
        await waiting.async_deliver_pin(12345)
    assert proxy.actions == before

    await other.async_deliver_pin(54321)
    assert proxy.actions[-1] == (
        "dimplex_pin_arm",
        {"address": "AA:BB:CC:DD:EE:21", "passkey": 54321},
    )
    proxy.pair_gate.set_result(None)
    await pairing
    await waiting_pair
    # Each pairing cleared the responder only after its own pair() ended.
    clears = [i for i, a in enumerate(proxy.actions) if a[0] == "dimplex_pin_clear"]
    assert len(clears) == 2
    with pytest.raises(HeaterUnavailableError):
        await other.async_deliver_pin(54321)  # that pairing has ended


def exact(message: str) -> str:
    return f"^{re.escape(message)}$"


def writes_to(proxy: FakeProxy, address: tuple[int, int]) -> list[tuple]:
    uuids = {pair[1] for pair in gatt_uuid_candidates(*address)}
    return [e[2:] for e in proxy.events if e[0] == "write" and e[1] in uuids]


async def test_selector_reads_select_each_value_before_reading_it(
    hass, fake_bt
) -> None:
    """Room (1) and LCD (2) temperature, TRAC (1) and UI version (1) are selected."""
    proxy = fake_bt.add()
    proxy.services.add(TRAC)
    proxy.services.add(UI_VERSION)
    selected = {
        (ROOM_TEMPERATURE, 1): bytes((1, 20, 5)),
        (ROOM_TEMPERATURE, 2): bytes((2, 22, 3)),
        (TRAC, 1): bytes((1, 1, 40)),
        (UI_VERSION, 1): bytes((1, 4, 2)),
    }
    for address in (TRAC, UI_VERSION):
        proxy.values[address] = b""

    def heater(address, data) -> None:
        proxy.values[address] = selected.get((address, data[0]), b"")

    proxy.on_write = heater

    snapshot, _, _ = await make_link(hass).async_snapshot()

    assert snapshot.current_temperature_c == 20.5
    assert snapshot.lcd_temperature_c == 22.3
    assert snapshot.heating_active is True
    assert snapshot.ui_version == "4.2"
    assert writes_to(proxy, ROOM_TEMPERATURE) == [
        (b"\x01\x00\x00", True),
        (b"\x02\x00\x00", True),
    ]
    assert writes_to(proxy, TRAC) == [(b"\x01\x00\x00", True)]
    assert writes_to(proxy, UI_VERSION) == [(b"\x01\x00\x00", True)]


def heater_services_without(address: tuple[int, int]):
    services = heater_services()
    uuid = gatt_uuid_candidates(*address)[0][1]
    for service in services:
        service.characteristics = [c for c in service.characteristics if c.uuid != uuid]
    return services


@pytest.mark.parametrize("properties", [("read",), ("write",)])
async def test_schedule_snapshot_requires_readable_writable_selector(
    hass, fake_bt, properties
) -> None:
    """A one-way selector is unsupported and must never receive a write."""
    proxy = fake_bt.add()
    proxy.services = heater_services_without((0, 0x1002))
    proxy.services.add((0, 0x1002), properties)

    _, _, schedules = await make_link(hass).async_snapshot(programmes=((1, 0),))

    assert schedules == link_module.SchedulePoll({}, False)
    assert writes_to(proxy, (0, 0x1002)) == []


async def test_a_selector_without_write_response_is_selected_without_one(
    hass, fake_bt
) -> None:
    proxy = fake_bt.add()
    proxy.services = heater_services_without(ROOM_TEMPERATURE)
    proxy.services.add(ROOM_TEMPERATURE, ("read", "write-without-response"))

    _, _, schedules = await make_link(hass).async_snapshot()
    assert schedules == link_module.SchedulePoll({}, True)

    assert writes_to(proxy, ROOM_TEMPERATURE) == [
        (b"\x01\x00\x00", False),
        (b"\x02\x00\x00", False),
    ]


async def test_a_link_is_built_for_the_heater_seen_by_its_pinned_proxy(
    hass, fake_bt
) -> None:
    proxy = fake_bt.add()

    await make_link(hass).async_snapshot()

    assert proxy.clients[0].device.address == ADDRESS
    assert fake_bt.address_lookups == [(ADDRESS, True)]


async def test_link_state_lives_under_the_integration_data(hass, fake_bt) -> None:
    fake_bt.add()

    await make_link(hass).async_snapshot()

    assert list(hass.data[SECURITY_LOCKS]) == [PROXY]
    assert list(hass.data[LINK_DOWN_TIMES]) == [ADDRESS]
    assert list(hass.data[PROXY_LINK_LEASES]) == [PROXY]


def test_each_proxy_has_its_own_security_lock(hass) -> None:
    lock = link_module._security_lock(hass, PROXY)

    assert link_module._security_lock(hass, PROXY) is lock
    assert link_module._security_lock(hass, "AA:AA:AA:AA:AA:AA") is not lock
    assert hass.data[SECURITY_LOCKS][PROXY] is lock


def test_link_down_times_start_empty(hass) -> None:
    times = link_module._link_down_times(hass)

    assert times == {}
    assert hass.data[LINK_DOWN_TIMES] is times


async def test_heaters_on_different_proxies_pair_at_the_same_time(
    hass, fake_bt
) -> None:
    first_proxy = fake_bt.add()
    first_proxy.pair_gate = hass.loop.create_future()
    second_proxy = fake_bt.add(FakeProxy("AA:AA:AA:AA:AA:AA"))
    first = hass.async_create_task(make_link(hass).async_snapshot())
    await asyncio.sleep(0)
    second = HeaterLink(hass, ADDRESS, "AA:AA:AA:AA:AA:AA", PIN)

    await second.async_snapshot()  # not blocked by the other proxy's pairing

    assert "read" in kinds(second_proxy.events)
    first_proxy.pair_gate.set_result(None)
    await first


async def test_a_held_link_lost_by_the_heater_is_dropped_and_noted(
    hass, fake_bt
) -> None:
    proxy = fake_bt.add()
    link = make_link(hass)
    await link.async_pair(int(PIN))

    proxy.clients[-1].is_connected = False
    proxy.clients[-1].disconnected_callback()

    assert not link.connected
    assert ADDRESS in hass.data[LINK_DOWN_TIMES]


async def test_connect_pair_responder_and_disconnect_tasks_are_named_after_the_heater(
    hass, fake_bt, monkeypatch
) -> None:
    fake_bt.add()
    names: list[str | None] = []
    create = hass.async_create_task

    def named(target, name=None, *args, **kwargs):
        names.append(name)
        return create(target, name, *args, **kwargs)

    monkeypatch.setattr(hass, "async_create_task", named)

    await make_link(hass).async_snapshot()

    assert names == [
        f"dimplex_ble connect {ADDRESS}",
        f"dimplex_ble pair {ADDRESS}",
        f"dimplex_ble responder clear {ADDRESS}",
        f"dimplex_ble disconnect {ADDRESS}",
    ]


def test_a_new_link_does_not_sync_the_clock_by_default(hass) -> None:
    assert make_link(hass).sync_clock is False


async def test_errors_name_the_reason(hass, fake_bt) -> None:
    link = make_link(hass)
    with pytest.raises(
        ProxyUnavailableError,
        match=exact("The pinned proxy cannot open Bluetooth connections"),
    ):
        await link.async_snapshot()
    with pytest.raises(
        HeaterUnavailableError, match=exact("No pairing of this heater is waiting")
    ):
        await link.async_deliver_pin(12345)
    await link.async_close()
    with pytest.raises(HeaterUnavailableError, match=exact("The link is closed")):
        await link.async_snapshot()

    proxy = fake_bt.add()
    proxy.connect_error = TimeoutError()
    with pytest.raises(HeaterUnavailableError, match=exact("Connect failed")):
        await make_link(hass).async_snapshot()


async def test_a_failed_operation_names_itself(hass, fake_bt, monkeypatch) -> None:
    proxy = fake_bt.add()
    link = make_link(hass)

    proxy.read_error = gatt_failure(0x0E)
    with pytest.raises(HeaterUnavailableError, match=exact("GATT snapshot failed")):
        await link.async_snapshot()
    with pytest.raises(
        HeaterUnavailableError, match=exact("GATT update 0/0x1023 failed")
    ):
        await link.async_read_then_write(SETPOINT, lambda current: b"\x16\x00")
    proxy.read_error = None

    async def failing_write(client, address, payload):
        raise gatt_failure(0x0E)

    monkeypatch.setattr(link_module, "_write", failing_write)
    with pytest.raises(
        HeaterUnavailableError, match=exact("GATT write 0/0x1023,2/0x0005 failed")
    ):
        await link.async_write_many(((SETPOINT, b"\x16\x00"), ((2, 5), b"\x01")))
    with pytest.raises(
        HeaterUnavailableError, match=exact("GATT save schedule failed")
    ):
        await link.async_save_schedules(
            {1: {0: link_module.ScheduleWrite((), bytes(31), None)}},
            {},
            restore=False,
            ensure_writable=lambda: None,
        )


async def test_a_failed_services_listing_names_itself(hass, fake_bt) -> None:
    class Unlistable(FakeServices):
        def __iter__(self):
            raise BleakError("services gone")

    proxy = fake_bt.add()
    proxy.services = Unlistable()

    with pytest.raises(HeaterUnavailableError, match=exact("GATT services failed")):
        await make_link(hass).async_gatt_services()


async def test_gatt_services_list_each_characteristic_uuid(hass, fake_bt) -> None:
    proxy = fake_bt.add()
    proxy.services.add(CLOCK)
    proxy.values[CLOCK] = bytes.fromhex("14 1a 0b 19 01 0e 00")
    ota = FakeService("00060000-f8ce-11e4-abf4-0002a5d5c51d")
    command = FakeChar(OTA_COMMAND_UUID, ["write", "notify"])
    command.descriptors.append(
        SimpleNamespace(uuid="00002902-0000-1000-8000-00805f9b34fb")
    )
    ota.characteristics.append(command)
    proxy.services.services[ota.uuid] = ota

    services = await make_link(hass).async_gatt_services()

    assert services[0]["characteristics"][0] == {
        "uuid": "00002005-0000-1000-8000-00805f9b34fb",
        "properties": ["read", "write"],
        "ep4213_name": "heater_type",
    }
    assert services[-1] == {
        "uuid": ota.uuid,
        "characteristics": [
            {
                "uuid": OTA_COMMAND_UUID,
                "properties": ["write", "notify"],
                "ep4213_name": "ota_command",
                "descriptors": [
                    {
                        "uuid": "00002902-0000-1000-8000-00805f9b34fb",
                        "ep4213_name": "ota_reply_configuration",
                    },
                ],
            },
        ],
    }
    assert not any(event[0] in ("read", "write") for event in proxy.events)


async def test_read_then_write_returns_the_written_payload_unless_read_back(
    hass, fake_bt
) -> None:
    fake_bt.add()
    link = make_link(hass)
    seen: list[bytes | None] = []

    def build(current: bytes | None) -> bytes:
        seen.append(current)
        return b"\x16\x00"

    assert await link.async_read_then_write(SETPOINT, build) == b"\x16\x00"
    # The fake heater keeps its value: the read-back shows what it holds.
    assert await link.async_read_then_write(SETPOINT, build, read_back=True) == (
        b"\x15\x00"
    )
    assert seen == [b"\x15\x00", b"\x15\x00"]


async def test_schedule_read_refusal_preserves_other_days(hass, fake_bt) -> None:
    proxy = fake_bt.add()
    proxy.services.add(SCHEDULE)
    proxy.values[SCHEDULE] = bytes(31)
    proxy.schedule = {
        (1, 0): bytes.fromhex("000100 070008001500") + bytes(22),
        (1, 1): bytes.fromhex("000101 09000a001500") + bytes(22),
        (1, 2): bytes.fromhex("000102 110016001400") + bytes(22),
    }

    def select_day(address, payload):
        if address == SCHEDULE:
            if payload == b"\x00\x01\x01":
                proxy.fail_read(SCHEDULE, gatt_failure(0x02))
            else:
                proxy.heal_read(SCHEDULE)

    proxy.on_write = select_day
    _, _, schedules = await make_link(hass).async_snapshot(
        programmes=((1, 0), (1, 1), (1, 2))
    )

    assert writes_to(proxy, SCHEDULE) == [
        (b"\x00\x01\x00", True),
        (b"\x00\x01\x01", True),
        (b"\x00\x01\x02", True),
    ]
    assert schedules.supported
    assert schedules.schedules[1][:3] == [
        (SchedulePeriod(time(7), time(8), 21),),
        None,
        (SchedulePeriod(time(17), time(22), 20),),
    ]


@pytest.mark.parametrize("selector_write", [False, True], ids=["link-lost", "write"])
async def test_schedule_failure_stops_later_selectors(
    hass, fake_bt, selector_write
) -> None:
    proxy = fake_bt.add()
    proxy.services.add(SCHEDULE)
    proxy.values[SCHEDULE] = bytes(31)
    link = make_link(hass)
    error = gatt_failure(0x02)

    if selector_write:

        def fail_selection(address, _payload):
            if address == SCHEDULE:
                raise error

        proxy.on_write = fail_selection
    else:
        proxy.fail_read(SCHEDULE, error, drops_link=True)

    with pytest.raises(HeaterUnavailableError) as err:
        await link.async_snapshot(programmes=((1, 0), (1, 1), (1, 2)))

    assert err.value.__cause__ is error
    assert writes_to(proxy, SCHEDULE) == [(b"\x00\x01\x00", True)]
    assert not link.connected


def force_disconnects(proxy: FakeProxy) -> list[tuple[str, dict[str, str]]]:
    return [a for a in proxy.actions if a[0] == "dimplex_force_disconnect"]


async def test_a_failed_connect_force_disconnects_the_heater_on_the_proxy(
    hass, fake_bt
) -> None:
    """A connect given up mid-setup can leave a link ESPHome no longer tracks."""
    proxy = fake_bt.add(FakeProxy(force_disconnect=True))
    proxy.connect_error = TimeoutError()
    link = make_link(hass)

    with pytest.raises(HeaterUnavailableError, match=exact("Connect failed")):
        await link.async_snapshot()

    assert force_disconnects(proxy) == [
        ("dimplex_force_disconnect", {"address": link.address})
    ]
    force = ("action", "dimplex_force_disconnect", {"address": link.address})
    assert proxy.events.index(force) > proxy.events.index(first_connect(proxy))


@pytest.mark.parametrize("stage", ["open", "snapshot"])
async def test_transport_failure_waits_for_a_new_pinned_sighting(
    hass, fake_bt, stage
) -> None:
    """An old sighting cannot consume another open while the heater is silent."""
    proxy = fake_bt.add(FakeProxy(force_disconnect=True))
    proxy.scanner.sighting_time = link_module.time.monotonic() - 10
    error = BleakError("ESP_GATT_ERROR")
    if stage == "open":
        proxy.connect_error = error
    else:
        proxy.read_error = error
    link = make_link(hass)
    with pytest.raises(HeaterUnavailableError) as failure:
        await link.async_snapshot()
    assert failure.value.__cause__ is error
    proxy.connect_error = proxy.read_error = None

    assert link.route() is None
    with pytest.raises(HeaterNotSeenError):
        await link.async_snapshot()
    assert kinds(proxy.events).count("connect") == 1
    assert force_disconnects(proxy) == []

    proxy.scanner.sighting_time = link_module.time.monotonic() + 1
    snapshot, _, _ = await link.async_snapshot()
    assert snapshot.setpoint_c == 21
    assert kinds(proxy.events).count("connect") == 2


async def test_a_missing_advertisement_does_not_force_disconnect(hass, fake_bt) -> None:
    proxy = fake_bt.add(FakeProxy(force_disconnect=True))
    proxy.sees_heater = False

    with pytest.raises(HeaterNotSeenError):
        await make_link(hass).async_snapshot()

    assert proxy.events == []


@pytest.mark.parametrize(
    "failure", ["native_rejection", "slots_full", "api_replaced", "tracked", "no_slots"]
)
async def test_a_failed_open_without_leak_evidence_never_force_disconnects(
    hass, fake_bt, failure
) -> None:
    proxy = fake_bt.add(FakeProxy(force_disconnect=True))
    link = make_link(hass)
    if failure == "native_rejection":
        proxy.connect_error = BleakError("Error 133 while connecting")
    else:
        proxy.connect_error = TimeoutError()
        if failure == "slots_full":
            proxy.scanner.free = 0
        elif failure == "tracked":
            proxy.scanner.take_slot(ADDRESS.lower())
        elif failure == "no_slots":
            proxy.scanner.free = None
        else:
            proxy.connect_gate = hass.loop.create_future()

    poll = hass.async_create_task(link.async_snapshot())
    if proxy.connect_gate is not None:
        await proxy.connect_held.wait()
        proxy.reconnect_api()
        proxy.connect_gate.set_result(None)
    with pytest.raises(HeaterUnavailableError, match=exact("Connect failed")):
        await poll
    assert force_disconnects(proxy) == []


async def test_a_missing_scanner_does_not_force_disconnect(
    hass, fake_bt, monkeypatch
) -> None:
    proxy = fake_bt.add(FakeProxy(force_disconnect=True))
    # The proxy's API is up (its runtime exists) but its scanner is gone.
    monkeypatch.setattr(
        "homeassistant.components.bluetooth.async_scanner_by_source",
        lambda hass, source: None,
    )
    link = make_link(hass)

    with pytest.raises(HeaterUnavailableError):
        await link.async_snapshot()

    assert proxy.actions == []


async def test_a_successful_poll_never_force_disconnects(hass, fake_bt) -> None:
    proxy = fake_bt.add(FakeProxy(force_disconnect=True))

    await make_link(hass).async_snapshot()

    assert force_disconnects(proxy) == []


async def test_a_failed_connect_on_an_older_package_is_still_unavailable(
    hass, fake_bt
) -> None:
    proxy = fake_bt.add()
    proxy.connect_error = TimeoutError()

    with pytest.raises(HeaterUnavailableError, match=exact("Connect failed")):
        await make_link(hass).async_snapshot()

    assert force_disconnects(proxy) == []


async def test_a_cancelled_connect_that_then_fails_still_force_disconnects(
    hass, fake_bt
) -> None:
    """The caller's cancellation must not skip dropping the leaked link."""
    proxy = fake_bt.add(FakeProxy(force_disconnect=True))
    proxy.connect_gate = hass.loop.create_future()
    proxy.connect_error = TimeoutError()
    link = make_link(hass)
    task = hass.async_create_task(link.async_snapshot())
    await asyncio.sleep(0)
    task.cancel()
    await asyncio.sleep(0)
    assert force_disconnects(proxy) == []

    proxy.connect_gate.set_result(None)
    with pytest.raises(asyncio.CancelledError):
        await task
    await hass.async_block_till_done()

    assert force_disconnects(proxy) == [
        ("dimplex_force_disconnect", {"address": link.address})
    ]


async def test_a_cancelled_connect_that_then_succeeds_is_released_not_forced(
    hass, fake_bt
) -> None:
    proxy = fake_bt.add(FakeProxy(force_disconnect=True))
    proxy.connect_gate = hass.loop.create_future()
    task = hass.async_create_task(make_link(hass).async_snapshot())
    await asyncio.sleep(0)
    task.cancel()
    await asyncio.sleep(0)

    proxy.connect_gate.set_result(None)
    with pytest.raises(asyncio.CancelledError):
        await task
    await hass.async_block_till_done()

    assert force_disconnects(proxy) == []
    assert "disconnect" in proxy.events


@pytest.mark.parametrize("issue", ["offline", "passive", "no_connector"])
async def test_unusable_pinned_proxy_is_reported_without_connecting(
    hass, fake_bt, issue
) -> None:
    proxy = fake_bt.add(FakeProxy(force_disconnect=True))
    if issue == "offline":
        proxy.runtime.available = False
    elif issue == "passive":
        proxy.connectable = False
    else:
        proxy.scanner.connector = None
    link = make_link(hass)
    assert link.route() is None
    with pytest.raises(ProxyUnavailableError):
        await link.async_snapshot()
    assert proxy.events == []
