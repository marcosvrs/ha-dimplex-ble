"""The per-poll connection mode against a fake proxy."""

from __future__ import annotations

import asyncio
import logging
from datetime import timedelta

import pytest
from aioesphomeapi.api_pb2 import ExecuteServiceArgument, ExecuteServiceRequest
from conftest import ADDRESS, PIN, PROXY, add_settings
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.util import dt as dt_util
from pytest_homeassistant.common import (
    MockConfigEntry,
    async_fire_time_changed,
)

from custom_components.dimplex_ble.const import (
    CONF_ADDRESS,
    CONF_ASSIST_SCHEDULE_WRITES,
    CONF_ASSIST_SETTING_WRITES,
    CONF_BOOST_MINUTES,
    CONF_PASSKEY,
    CONF_PROXY_SOURCE,
    CONF_SYNC_CLOCK,
    DOMAIN,
    UPDATE_INTERVAL,
)
from custom_components.dimplex_ble.coordinator import DimplexCoordinator
from custom_components.dimplex_ble.link import HeaterLink
from custom_components.dimplex_ble.protocol import AWAY_MODE, CLOCK, SOUND, encode_clock
from custom_components.dimplex_ble.stall import FAILING_SINCE

pytestmark = pytest.mark.usefixtures("skip_dependencies")


def make_entry(hass, **options) -> MockConfigEntry:
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="Dimplex Panel Heater AM6532",
        unique_id=ADDRESS.lower(),
        data={CONF_ADDRESS: ADDRESS, CONF_PROXY_SOURCE: PROXY, CONF_PASSKEY: PIN},
        options=options,
    )
    entry.add_to_hass(hass)
    return entry


async def setup(hass, entry) -> DimplexCoordinator:
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    return entry.runtime_data


async def advance(hass, seconds: float) -> None:
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=seconds))
    await hass.async_block_till_done(wait_background_tasks=True)


def kinds(events):
    return [e if isinstance(e, str) else e[0] for e in events]


async def test_heater_assist_options_are_independent_and_default_off(
    hass, fake_bt, caplog
):
    fake_bt.add()
    shared = add_settings(hass)
    entry = make_entry(hass, retained="keep")
    await setup(hass, entry)
    shared_form = await hass.config_entries.options.async_init(shared.entry_id)
    assert shared_form["step_id"] == "init"
    # Current HA fills this in when omitted, but that fallback is deprecated.
    assert "calls async_show_form without passing a step_id" not in caplog.text
    assert CONF_ASSIST_SCHEDULE_WRITES not in shared_form["data_schema"]({})
    hass.config_entries.options.async_abort(shared_form["flow_id"])

    for enabled in (True, False):
        heater = await hass.config_entries.options.async_init(entry.entry_id)
        assert heater["step_id"] == "heater"
        defaults = heater["data_schema"]({})
        assert defaults[CONF_ASSIST_SCHEDULE_WRITES] is not enabled
        assert defaults[CONF_ASSIST_SETTING_WRITES] is not enabled
        result = await hass.config_entries.options.async_configure(
            heater["flow_id"],
            {CONF_ASSIST_SCHEDULE_WRITES: enabled, CONF_ASSIST_SETTING_WRITES: enabled},
        )
        assert result["type"] is FlowResultType.CREATE_ENTRY
        assert entry.options == {
            "retained": "keep",
            CONF_ASSIST_SCHEDULE_WRITES: enabled,
            CONF_ASSIST_SETTING_WRITES: enabled,
        }
        assert not shared.options


# --- Feature B: connection mode option -------------------------------------


async def test_shared_settings_apply_to_every_heater(hass, fake_bt) -> None:
    """Clock sync and Boost length live in the Dimplex entry; heaters reload."""
    fake_bt.add()
    settings = add_settings(hass)
    entry = make_entry(hass)
    coordinator = await setup(hass, entry)
    assert coordinator.update_interval == UPDATE_INTERVAL
    assert coordinator.link.sync_clock  # the default
    assert entry.supports_options

    result = await hass.config_entries.options.async_init(settings.entry_id)
    assert result["type"] is FlowResultType.FORM
    defaults = result["data_schema"]({})
    assert (defaults[CONF_SYNC_CLOCK], defaults[CONF_BOOST_MINUTES]) == (True, 60)

    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {CONF_SYNC_CLOCK: False, CONF_BOOST_MINUTES: 30.0}
    )
    await hass.async_block_till_done(wait_background_tasks=True)

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert settings.options == {CONF_SYNC_CLOCK: False, CONF_BOOST_MINUTES: 30}
    reloaded: DimplexCoordinator = entry.runtime_data
    assert reloaded is not coordinator
    assert not reloaded.link.sync_clock


async def test_per_poll_refresh_connects_pairs_reads_then_disconnects(
    hass, fake_bt, caplog
) -> None:
    proxy = fake_bt.add()
    entry = make_entry(hass)
    caplog.set_level(logging.DEBUG, "custom_components.dimplex_ble")
    coordinator = await setup(hass, entry)

    cycle = kinds(proxy.events)
    first_read = cycle.index("read")
    assert cycle[:first_read] == [
        "action",
        "connect",
        "pair_start",
        "pair_end",
        "action",
        "connection_params",
    ]
    # The first poll reads the due sound value inside its own connection.
    assert cycle.count("connect") == cycle.count("disconnect") == 1
    assert not coordinator.link.connected

    proxy.events.clear()
    await advance(hass, 11)  # nothing before the next update
    assert proxy.events == []
    await advance(hass, UPDATE_INTERVAL.total_seconds() + 1)
    assert kinds(proxy.events)[:5] == [
        "action",
        "connect",
        "pair_start",
        "pair_end",
        "action",
    ]
    assert kinds(proxy.events)[-1] == "disconnect"
    assert len(proxy.clients) == 2  # setup poll, this poll
    assert not coordinator.link.connected


SOUND_READ = ("read", "00000005-0000-1000-8000-00805f9b34fb")


async def test_per_poll_sound_due_is_read_inside_the_poll_connection(
    hass, fake_bt
) -> None:
    proxy = fake_bt.add()
    proxy.values[(2, 0x0005)] = b"\x01\x00\x00"
    entry = make_entry(hass)
    coordinator = await setup(hass, entry)

    # Setup: one connection carried the snapshot and the sound read.
    assert kinds(proxy.events).count("connect") == 1
    assert proxy.events.count(SOUND_READ) == 1
    assert coordinator.settings.get(SOUND) == b"\x01\x00\x00"
    assert proxy.events.index(SOUND_READ) < len(proxy.events) - 1
    assert proxy.events[-1] == "disconnect"

    # Sound not due: later polls do not read it.
    proxy.events.clear()
    await advance(hass, UPDATE_INTERVAL.total_seconds() + 1)
    assert kinds(proxy.events).count("connect") == 1
    assert SOUND_READ not in proxy.events

    # The slow schedule only marks it due; no connection of its own.
    proxy.events.clear()
    proxy.values[(2, 0x0005)] = b"\x00\x00\x00"
    coordinator.async_settings_due()
    assert proxy.events == []
    assert coordinator.settings.get(SOUND) == b"\x01\x00\x00"

    # The next poll reads it inside its single connection.
    await coordinator.async_refresh()
    assert kinds(proxy.events).count("connect") == 1
    assert proxy.events.count(SOUND_READ) == 1
    assert proxy.events[-1] == "disconnect"
    assert coordinator.settings.get(SOUND) == b"\x00\x00\x00"

    # And only once.
    proxy.events.clear()
    await coordinator.async_refresh()
    assert SOUND_READ not in proxy.events


async def test_per_poll_sound_failure_keeps_the_snapshot(hass, fake_bt) -> None:
    from conftest import gatt_failure

    from custom_components.dimplex_ble.protocol import SOUND

    proxy = fake_bt.add()
    proxy.fail_read(SOUND, gatt_failure(1))
    entry = make_entry(hass)
    coordinator = await setup(hass, entry)

    assert coordinator.last_update_success
    assert coordinator.settings.get(SOUND) is None
    assert kinds(proxy.events).count("connect") == 1
    assert proxy.events[-1] == "disconnect"
    # Nothing was confirmed, so the next poll reads the settings again.
    proxy.events.clear()
    await coordinator.async_refresh()
    assert proxy.events.count(SOUND_READ) == 1


async def test_per_poll_commands_connect_and_disconnect(hass, fake_bt) -> None:
    proxy = fake_bt.add()
    entry = make_entry(hass)
    coordinator = await setup(hass, entry)
    proxy.events.clear()

    await coordinator.async_write((0, 0x1005), b"\x01", refresh=False)

    assert kinds(proxy.events) == [
        "action",
        "connect",
        "pair_start",
        "pair_end",
        "action",
        "connection_params",
        "write",
        "disconnect",
    ]
    assert not coordinator.link.connected


def per_poll_link(hass) -> HeaterLink:
    return HeaterLink(hass, ADDRESS, PROXY, PIN)


async def test_per_poll_cancel_during_connect_waits_for_connect(hass, fake_bt) -> None:
    """RC-3: the forming link runs to its end before the clean disconnect."""
    proxy = fake_bt.add()
    proxy.connect_gate = hass.loop.create_future()
    task = hass.async_create_task(per_poll_link(hass).async_snapshot())
    await asyncio.sleep(0)
    task.cancel()
    await asyncio.sleep(0)
    assert kinds(proxy.events) == ["action", "connect"]

    proxy.connect_gate.set_result(None)
    with pytest.raises(asyncio.CancelledError):
        await task
    assert kinds(proxy.events) == ["action", "connect", "disconnect", "action"]


async def test_per_poll_cancel_during_pair_waits_for_pair(hass, fake_bt) -> None:
    """RC-2: never disconnect while SMP runs; the bond would be deleted."""
    proxy = fake_bt.add()
    proxy.pair_gate = hass.loop.create_future()
    task = hass.async_create_task(per_poll_link(hass).async_snapshot())
    await asyncio.sleep(0)
    task.cancel()
    await asyncio.sleep(0)
    assert "disconnect" not in proxy.events

    proxy.pair_gate.set_result(None)
    with pytest.raises(asyncio.CancelledError):
        await task
    assert kinds(proxy.events)[-3:] == ["pair_end", "disconnect", "action"]
    assert "read" not in kinds(proxy.events)


# --- Review round 2 ------------------------------------------------------------


def make_entry_without_pin(hass) -> MockConfigEntry:
    """Set up on a proxy that already held the bond: no PIN was stored."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="Dimplex Panel Heater AM6532",
        unique_id=ADDRESS.lower(),
        data={CONF_ADDRESS: ADDRESS, CONF_PROXY_SOURCE: PROXY},
    )
    entry.add_to_hass(hass)
    return entry


async def test_a_pin_request_without_a_stored_pin_asks_the_user(hass, fake_bt) -> None:
    proxy = fake_bt.add()
    entry = make_entry_without_pin(hass)
    await setup(hass, entry)

    fake_bt.passkey_request(proxy, address="AA:BB:CC:DD:EE:99")  # another heater
    fake_bt.passkey_request(proxy, device_id="unknown-device")  # not our proxy
    await hass.async_block_till_done(wait_background_tasks=True)
    assert not hass.config_entries.flow.async_progress_by_handler(DOMAIN)

    failing_since = hass.data.setdefault(FAILING_SINCE, {})
    failing_since[entry.entry_id] = dt_util.utcnow() - timedelta(minutes=4)

    fake_bt.passkey_request(proxy)
    await hass.async_block_till_done(wait_background_tasks=True)
    [flow] = hass.config_entries.flow.async_progress_by_handler(DOMAIN)
    assert flow["context"]["source"] == "reauth"
    # The heater answered: the pairing failing next is no stall.
    assert entry.entry_id not in failing_since


async def test_a_stored_pin_answers_by_itself(hass, fake_bt) -> None:
    proxy = fake_bt.add()
    await setup(hass, make_entry(hass))

    fake_bt.passkey_request(proxy)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert not hass.config_entries.flow.async_progress_by_handler(DOMAIN)


# --- Review round 3 ------------------------------------------------------------


async def test_the_pin_never_reaches_the_esphome_debug_log(
    hass, fake_bt, caplog
) -> None:
    fake_bt.add()
    await setup(hass, make_entry(hass))  # arms the responder with the PIN
    logger = logging.getLogger("aioesphomeapi.connection")
    caplog.set_level(logging.DEBUG, "aioesphomeapi.connection")

    # As aioesphomeapi logs it on Linux: the protobuf request object.
    logger.debug(
        "%s: Sending %s: %s",
        "proxy",
        "ExecuteServiceRequest",
        ExecuteServiceRequest(
            key=0,
            args=[
                ExecuteServiceArgument(string_=ADDRESS),
                ExecuteServiceArgument(int_=int(PIN)),
            ],
        ),
    )
    # On Windows it is converted with MessageToDict first.
    logger.debug(
        "%s: Sending %s: %s",
        "proxy",
        "ExecuteServiceRequest",
        {"key": 0, "args": [{"string": ADDRESS}, {"int": int(PIN)}]},
    )
    logger.debug(
        "%s: Sending %s: %s",
        "proxy",
        "ExecuteServiceRequest",
        {"key": 7, "args": [{"int": 42}]},
    )

    assert PIN not in caplog.text
    assert caplog.text.count("**REDACTED**") == 2
    assert "42" in caplog.text  # other actions are logged unchanged


def _keep_setback(proxy):
    """The heater keeps a Setback write, as AM2086 did for 8 and 15 degC."""
    from custom_components.dimplex_ble.protocol import SETBACK

    def on_write(address, data):
        if address == SETBACK:
            proxy.values[SETBACK] = data

    return on_write


async def test_setback_keeps_the_heater_temperature_in_one_operation(
    hass, fake_bt
) -> None:
    from custom_components.dimplex_ble.protocol import SETBACK

    proxy = fake_bt.add()
    proxy.services.add(SETBACK)
    proxy.on_write = _keep_setback(proxy)
    proxy.values[SETBACK] = b"\x00\x0a"  # 10 degC, set on the heater's menu
    coordinator = await setup(hass, make_entry(hass))
    coordinator.settings[SETBACK] = b"\x00\x08"  # cached before the change
    proxy.events.clear()

    await coordinator.async_set_setback(True)

    assert [e[2] for e in proxy.events if e[0] == "write"][-1] == b"\x01\x0a"
    assert kinds(proxy.events).count("connect") == 1  # read and write: one link
    assert coordinator.settings[SETBACK] == b"\x01\x0a"


async def test_setback_temperature_keeps_setback_on_in_one_operation(
    hass, fake_bt
) -> None:
    from custom_components.dimplex_ble.protocol import SETBACK

    proxy = fake_bt.add()
    proxy.services.add(SETBACK)
    proxy.on_write = _keep_setback(proxy)
    proxy.values[SETBACK] = b"\x01\x08"  # Setback switched on at the heater
    coordinator = await setup(hass, make_entry(hass))
    coordinator.settings[SETBACK] = b"\x00\x08"  # cached before the change
    proxy.events.clear()

    await coordinator.async_set_setback_temperature(15.0)

    assert [e[2] for e in proxy.events if e[0] == "write"][-1] == b"\x01\x0f"
    assert kinds(proxy.events).count("connect") == 1
    assert coordinator.settings[SETBACK] == b"\x01\x0f"


async def test_setback_temperature_is_8_to_19(hass, fake_bt) -> None:
    """Heater menu 8-19 degC; AM2086 kept a written 19 (2026-11-25)."""
    from homeassistant.exceptions import ServiceValidationError

    from custom_components.dimplex_ble.protocol import SETBACK

    proxy = fake_bt.add()
    proxy.services.add(SETBACK)
    proxy.on_write = _keep_setback(proxy)
    proxy.values[SETBACK] = b"\x00\x08"
    coordinator = await setup(hass, make_entry(hass))
    proxy.events.clear()

    await coordinator.async_set_setback_temperature(19)

    assert [e[2] for e in proxy.events if e[0] == "write"] == [b"\x00\x13"]
    assert coordinator.settings[SETBACK] == b"\x00\x13"
    proxy.events.clear()
    for bad in (7, 20, 15.5):
        with pytest.raises(ServiceValidationError):
            await coordinator.async_set_setback_temperature(bad)
    assert not [e for e in proxy.events if e[0] == "write"]


async def test_per_poll_releases_the_link_after_a_refused_write(hass, fake_bt) -> None:
    """Review round 7: a non-GATT failure must not keep the proxy slot."""
    from custom_components.dimplex_ble.errors import CharacteristicError
    from custom_components.dimplex_ble.protocol import SETBACK

    proxy = fake_bt.add()
    coordinator = await setup(hass, make_entry(hass))
    proxy.events.clear()

    with pytest.raises(CharacteristicError):
        await coordinator.link.async_write(SETBACK, b"\x01\x08")  # not on this heater

    assert "connect" in kinds(proxy.events)
    assert kinds(proxy.events).count("disconnect") == 1
    assert not coordinator.link.connected


async def test_per_poll_leaves_away_and_sets_the_mode_in_one_connection(
    hass, fake_bt
) -> None:
    """Review round 10: two connections would be 10 s apart (settle)."""
    proxy = fake_bt.add()
    proxy.services.add(AWAY_MODE)
    proxy.values[AWAY_MODE] = bytes((1, 26, 11, 26, 30, 18, 7))  # Away on
    coordinator = await setup(hass, make_entry(hass))
    proxy.events.clear()

    await coordinator.async_set_heating_mode(bytes((2, 0, 0, 0, 0, 0)))

    writes = [e[1][4:8] for e in proxy.events if e[0] == "write"]
    assert writes[writes.index("102a") + 1] == "1001"
    first_poll = proxy.events.index("disconnect")
    assert kinds(proxy.events[:first_poll]).count("connect") == 1
    assert "102a" in [e[1][4:8] for e in proxy.events[:first_poll] if e[0] == "write"]
    assert "1001" in [e[1][4:8] for e in proxy.events[:first_poll] if e[0] == "write"]


@pytest.fixture
def away_proxy(fake_bt):
    """A raw-register proxy with an RTC that keeps Away writes."""
    proxy = fake_bt.add()
    proxy.services.add(CLOCK)
    proxy.services.add(AWAY_MODE)
    proxy.values[CLOCK] = encode_clock(dt_util.now())

    def keep_away(address, payload):
        if address == AWAY_MODE:
            proxy.values[AWAY_MODE] = payload

    proxy.on_write = keep_away
    return proxy


async def test_starting_away_keeps_the_temperature_set_on_the_heater(
    hass, away_proxy
) -> None:
    """Codex review: start Away from the live record, not the last poll."""
    proxy = away_proxy
    proxy.values[AWAY_MODE] = bytes((0, 26, 11, 26, 30, 18, 12))  # Away off, 12 C
    coordinator = await setup(hass, make_entry(hass))
    proxy.values[AWAY_MODE] = bytes((0, 26, 11, 26, 30, 18, 15))  # changed: 15 C
    proxy.events.clear()

    await coordinator.async_set_away_mode(
        until=dt_util.now().replace(tzinfo=None) + timedelta(hours=13)
    )

    [away] = [e[2] for e in proxy.events if e[0] == "write" and e[1][4:8] == "102a"]
    assert away[0] == 1 and away[6] == 15


async def test_a_malformed_away_record_never_writes_an_unheated_away(
    hass, away_proxy
) -> None:
    """Codex review: an Away target outside 7-18 C falls back to 7 C."""
    proxy = away_proxy
    proxy.values[AWAY_MODE] = bytes(7)  # all zeros: target 0 C
    coordinator = await setup(hass, make_entry(hass))
    proxy.events.clear()

    await coordinator.async_set_away_mode(
        until=dt_util.now().replace(tzinfo=None) + timedelta(hours=13)
    )

    [away] = [e[2] for e in proxy.events if e[0] == "write" and e[1][4:8] == "102a"]
    assert away[6] == 7


@pytest.mark.parametrize("failing", ["settings", "schedules"])
async def test_a_link_lost_in_a_slow_read_fails_the_poll(
    hass, fake_bt, monkeypatch, failing
) -> None:
    """The snapshot read before it must not count as the heater answering."""
    from conftest import gatt_failure

    from custom_components.dimplex_ble import link as link_module

    proxy = fake_bt.add()
    entry = make_entry(hass)
    coordinator = await setup(hass, entry)
    coordinator.async_settings_due()
    coordinator.timers.async_mark_due()

    async def lose_link(*args, **kwargs):
        proxy.clients[-1].is_connected = False  # supervision timeout
        raise gatt_failure(133)

    if failing == "settings":
        proxy.fail_read(
            SOUND, gatt_failure(133), drops_link=True
        )  # supervision timeout
    else:
        monkeypatch.setattr(link_module, "_read_schedules", lose_link)

    await coordinator.async_refresh()
    assert not coordinator.fresh  # one missed poll keeps the state
    await coordinator.async_refresh()

    assert not coordinator.last_update_success
