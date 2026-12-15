"""Entry lifecycle, coordinator, diagnostics and services against a fake proxy."""

from __future__ import annotations

import asyncio
import logging
import time
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import probatio as vol
import pytest
from conftest import ADDRESS, PIN, PROXY, FakeProxy, add_settings, pair_failure
from homeassistant.config_entries import (
    SOURCE_BLUETOOTH,
    SOURCE_REAUTH,
    ConfigEntryDisabler,
    ConfigEntryState,
)
from homeassistant.const import EVENT_CALL_SERVICE, EVENT_HOMEASSISTANT_STOP
from homeassistant.core import Context
from homeassistant.exceptions import HomeAssistantError, Unauthorized
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util
from pytest_homeassistant.common import (
    MockConfigEntry,
    async_fire_time_changed,
)

from custom_components.dimplex_ble import (
    _SETUP_RETRY_AFTER,
    async_remove_config_entry_device,
    async_remove_entry,
)
from custom_components.dimplex_ble.const import (
    CONF_ADDRESS,
    CONF_BOOST_MINUTES,
    CONF_PASSKEY,
    CONF_PROXY_SOURCE,
    CONF_SYNC_CLOCK,
    DOMAIN,
)
from custom_components.dimplex_ble.coordinator import DimplexCoordinator
from custom_components.dimplex_ble.diagnostics import (
    async_get_config_entry_diagnostics,
)
from custom_components.dimplex_ble.errors import (
    HeaterAuthError,
    HeaterUnavailableError,
)
from custom_components.dimplex_ble.protocol import (
    BOOST_REMAINING,
    CLOCK,
    SCHEDULE,
    SOUND,
)
from custom_components.dimplex_ble.schedule_keeper import pending_issue_id
from custom_components.dimplex_ble.settings import CONF_REFRESH_TOKEN
from custom_components.dimplex_ble.stall import FAILING_SINCE, stall_issue_id

UNIT = "select.dimplex_panel_heater_am6532_display_temperature_unit"


pytestmark = pytest.mark.usefixtures("skip_dependencies")


def make_entry(hass, **data) -> MockConfigEntry:
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="Dimplex Panel Heater AM6532",
        unique_id=ADDRESS.lower(),
        # Entries created before the refactor stored a lower-case address and
        # an address_type; both must keep working without a migration.
        data={
            CONF_ADDRESS: ADDRESS.lower(),
            CONF_PROXY_SOURCE: PROXY,
            CONF_PASSKEY: PIN,
            "address_type": 0,
            **data,
        },
    )
    entry.add_to_hass(hass)
    return entry


async def setup(hass, entry) -> bool:
    result = await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    return result


def reauth_flows(hass) -> list:
    return [
        flow
        for flow in hass.config_entries.flow.async_progress_by_handler(DOMAIN)
        if flow["context"]["source"] == SOURCE_REAUTH
    ]


async def test_setup_polls_through_the_pinned_proxy(hass, fake_bt) -> None:
    proxy = fake_bt.add()
    entry = make_entry(hass)
    service_calls = []
    hass.bus.async_listen(EVENT_CALL_SERVICE, service_calls.append)

    assert await setup(hass, entry)

    assert entry.state is ConfigEntryState.LOADED
    assert hass.states.get(UNIT).state == "celsius"
    assert hass.states.get("switch.dimplex_panel_heater_am6532_sound").state == "on"
    device = dr.async_get(hass).async_get_device_by_identifier(
        (DOMAIN, ADDRESS.lower()), entry.entry_id
    )
    assert device is not None and device.model == "QRAD100E"
    # Every advertisement, not only changed ones: a released heater re-sends
    # identical data.
    assert [address for _, address in fake_bt.callbacks] == [ADDRESS]
    # The PIN goes through the proxy's API client, never through a service call.
    assert ("dimplex_pin_arm", {"address": ADDRESS, "passkey": 12345}) in (
        proxy.actions
    )
    assert service_calls == []


async def test_unavailable_heater_retries_setup_without_connecting(
    hass, fake_bt
) -> None:
    proxy = fake_bt.add()
    proxy.sees_heater = False
    entry = make_entry(hass)

    await setup(hass, entry)

    assert entry.state is ConfigEntryState.SETUP_RETRY
    assert proxy.events == []
    # The device is registered before the first refresh: a retrying entry
    # still offers its name and area.
    device = dr.async_get(hass).async_get_device_by_identifier(
        (DOMAIN, ADDRESS.lower()), entry.entry_id
    )
    assert device is not None
    assert device.identifiers == {(DOMAIN, ADDRESS.lower())}
    assert device.connections == {(dr.CONNECTION_BLUETOOTH, ADDRESS.lower())}
    assert device.manufacturer == "Dimplex"
    assert device.name == entry.title


async def test_a_startup_miss_recovers_only_on_a_fresh_pinned_advertisement(
    hass, fake_bt
) -> None:
    proxy = fake_bt.add()
    other = fake_bt.add(FakeProxy("14:C1:9F:22:4C:DA"))
    proxy.sees_heater = False
    entry = make_entry(hass)
    assert not await setup(hass, entry)
    assert entry.state is ConfigEntryState.SETUP_RETRY

    # A cached pinned sighting must not turn generic discovery from another
    # proxy into an unbounded or early reload.
    proxy.sees_heater = True

    discovery = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": SOURCE_BLUETOOTH},
        data=SimpleNamespace(name="AM6532<Dimplex>", address=ADDRESS, source=other.source),
    )
    assert discovery["reason"] == "already_configured"
    fake_bt.advertise(other.source)
    fake_bt.advertise(PROXY, observed_at=time.monotonic() - 10)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert entry.state is ConfigEntryState.SETUP_RETRY
    assert proxy.clients == []

    for _ in range(5):
        fake_bt.advertise(PROXY)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert entry.state is ConfigEntryState.LOADED
    assert len(proxy.clients) == 1
    assert hass.states.get(UNIT).state == "celsius"

    # Success ends the previous outage's retry budget. A new missed setup
    # can recover even when it happens less than a minute later.
    proxy.sees_heater = False
    assert not await hass.config_entries.async_reload(entry.entry_id)
    fake_bt.advertise(PROXY)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert entry.state is ConfigEntryState.LOADED
    assert len(proxy.clients) == 2


async def test_a_failed_startup_recovery_leaves_the_native_retry_in_charge(
    hass, fake_bt
) -> None:
    proxy = fake_bt.add()
    proxy.sees_heater = False
    entry = make_entry(hass)
    assert not await setup(hass, entry)
    proxy.pair_errors = [pair_failure(99)]
    fake_bt.advertise(PROXY)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert entry.state is ConfigEntryState.SETUP_RETRY
    assert len(proxy.clients) == 1

    fake_bt.advertise(PROXY)  # a new watcher does not reset the retry budget
    await hass.async_block_till_done(wait_background_tasks=True)
    assert len(proxy.clients) == 1

    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=61))
    await hass.async_block_till_done(wait_background_tasks=True)
    assert entry.state is ConfigEntryState.LOADED


async def test_disabling_a_startup_retry_prevents_advertisement_recovery(
    hass, fake_bt
) -> None:
    proxy = fake_bt.add()
    proxy.sees_heater = False
    entry = make_entry(hass)
    assert not await setup(hass, entry)
    await hass.config_entries.async_set_disabled_by(
        entry.entry_id, ConfigEntryDisabler.USER
    )
    fake_bt.advertise(PROXY)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert entry.state is ConfigEntryState.NOT_LOADED
    assert proxy.clients == []


async def test_a_reload_names_the_device_after_the_current_title(hass, fake_bt) -> None:
    """Codex review: the first setup alone can't show a lost or stale name."""
    proxy = fake_bt.add()
    proxy.sees_heater = False
    entry = make_entry(hass)
    await setup(hass, entry)

    hass.config_entries.async_update_entry(entry, title="Bedroom heater")
    assert await hass.config_entries.async_reload(entry.entry_id) is False
    await hass.async_block_till_done(wait_background_tasks=True)

    device = dr.async_get(hass).async_get_device_by_identifier(
        (DOMAIN, ADDRESS.lower()), entry.entry_id
    )
    assert device is not None
    assert device.name == "Bedroom heater"


async def test_rejected_pin_at_setup_starts_reauth(hass, fake_bt) -> None:
    proxy = fake_bt.add()
    proxy.pair_errors = [pair_failure(81)]
    entry = make_entry(hass)

    await setup(hass, entry)

    assert entry.state is ConfigEntryState.SETUP_ERROR
    assert len(reauth_flows(hass)) == 1


async def test_runtime_rejection_starts_reauth_and_stops_polling(hass, fake_bt) -> None:
    proxy = fake_bt.add()
    entry = make_entry(hass)
    await setup(hass, entry)
    proxy.clients[0].is_connected = False
    proxy.pair_errors = [pair_failure(99), pair_failure(81)]
    await entry.runtime_data.async_refresh()

    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=61))
    await hass.async_block_till_done(wait_background_tasks=True)
    pairings = proxy.events.count("pair_start")
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(minutes=5))
    await hass.async_block_till_done(wait_background_tasks=True)

    assert len(reauth_flows(hass)) == 1
    assert hass.states.get(UNIT).state == "unavailable"
    assert proxy.events.count("pair_start") == pairings
    # Advertisements must not restart pairing with the rejected PIN either.
    fake_bt.advertise(PROXY)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert proxy.events.count("pair_start") == pairings


async def test_boost_time_remaining_follows_the_heater_poll(hass, fake_bt) -> None:
    proxy = fake_bt.add()
    proxy.services.add(BOOST_REMAINING)
    proxy.values[BOOST_REMAINING] = b"\x07\x00"
    entry = make_entry(hass)
    await setup(hass, entry)
    coordinator: DimplexCoordinator = entry.runtime_data
    entity_id = "sensor.dimplex_panel_heater_am6532_boost_time_remaining"
    state = hass.states.get(entity_id)
    assert state.state == "7"
    assert state.attributes["unit_of_measurement"] == "min"

    # An optimistic cancel must not tell automations the heater has stopped.
    with coordinator.async_show({"boost_minutes_left": 0}):
        assert hass.states.get(entity_id).state == "7"

    # A missed poll intentionally preserves the thermostat's last state,
    # but does not publish an old countdown as if it were current.
    proxy.sees_heater = False
    await coordinator.async_refresh()
    assert hass.states.get(entity_id).state == "unknown"
    proxy.sees_heater = True

    for payload, expected in (
        (b"\x03\x00", "3"),
        (b"\x00\x00", "0"),
        (b"\x00", "unknown"),
    ):
        proxy.values[BOOST_REMAINING] = payload
        proxy.events.clear()
        await coordinator.async_refresh()
        assert hass.states.get(entity_id).state == expected
        assert [
            event[0]
            for event in proxy.events
            if event[0] in ("read", "write") and event[1][4:8] == "1027"
        ] == ["read"]


async def test_transient_failure_recovers_on_the_next_poll(hass, fake_bt) -> None:
    proxy = fake_bt.add()
    entry = make_entry(hass)
    await setup(hass, entry)
    proxy.clients[0].is_connected = False
    proxy.pair_errors = [pair_failure(99), pair_failure(99)]

    # One missed poll keeps the last state; the second in a row does not.
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=61))
    await hass.async_block_till_done(wait_background_tasks=True)
    assert hass.states.get(UNIT).state == "celsius"
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=122))
    await hass.async_block_till_done(wait_background_tasks=True)
    assert hass.states.get(UNIT).state == "unavailable"
    assert reauth_flows(hass) == []

    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=183))
    await hass.async_block_till_done(wait_background_tasks=True)
    assert hass.states.get(UNIT).state == "celsius"


async def test_only_misses_in_a_row_make_the_heater_unavailable(
    hass, fake_bt, caplog
) -> None:
    """An isolated connect timeout (1-2 % of polls) must not flash unavailable."""
    proxy = fake_bt.add()
    entry = make_entry(hass)
    await setup(hass, entry)
    coordinator: DimplexCoordinator = entry.runtime_data
    kept = coordinator.data

    proxy.sees_heater = False
    with caplog.at_level(logging.DEBUG):
        await coordinator.async_refresh()
    assert coordinator.last_update_success and coordinator.data is kept
    assert (
        f"POLL_MISSED {coordinator.link.address} kept last state: "
        "The pinned proxy does not see the heater"
    ) in [record.getMessage() for record in caplog.records]

    proxy.sees_heater = True  # a good poll resets the count
    await coordinator.async_refresh()
    proxy.sees_heater = False
    await coordinator.async_refresh()
    assert coordinator.last_update_success

    await coordinator.async_refresh()  # the second miss in a row
    assert not coordinator.last_update_success


async def test_advertisement_on_the_pinned_proxy_refreshes_an_unavailable_heater(
    hass, fake_bt
) -> None:
    proxy = fake_bt.add()
    other = fake_bt.add(FakeProxy("14:C1:9F:22:4C:DA"))
    entry = make_entry(hass)
    await setup(hass, entry)
    coordinator: DimplexCoordinator = entry.runtime_data
    proxy.clients[0].is_connected = False
    proxy.sees_heater = False
    for seconds in (61, 122):  # the second missed poll in a row
        async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=seconds))
        await hass.async_block_till_done(wait_background_tasks=True)
    assert hass.states.get(UNIT).state == "unavailable"  # ROUTE_NOT_SEEN
    refreshes = []
    request_refresh = coordinator.async_request_refresh

    async def counted_refresh() -> None:
        refreshes.append(None)
        await request_refresh()

    coordinator.async_request_refresh = counted_refresh

    fake_bt.advertise(other.source)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert refreshes == []

    # The heater re-advertises identical data on the pinned proxy.
    fake_bt.advertise(PROXY)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert len(refreshes) == 1
    assert hass.states.get(UNIT).state == "celsius"

    fake_bt.advertise(PROXY)  # available again: no refresh storm
    await hass.async_block_till_done(wait_background_tasks=True)
    assert len(refreshes) == 1

    assert await hass.config_entries.async_unload(entry.entry_id)
    assert fake_bt.callbacks == []


async def test_a_new_connectable_advertisement_recovers_after_the_first_miss(
    hass, fake_bt
) -> None:
    proxy = fake_bt.add()
    other = fake_bt.add(FakeProxy("14:C1:9F:22:4C:DA"))
    entry = make_entry(hass)
    await setup(hass, entry)
    coordinator: DimplexCoordinator = entry.runtime_data
    proxy.sees_heater = False
    old_sighting = time.monotonic() - 1
    await coordinator.async_refresh()
    assert not coordinator.fresh
    assert hass.states.get(UNIT).state == "celsius"

    fake_bt.advertise(other.source)
    fake_bt.advertise(PROXY, observed_at=old_sighting)
    proxy.connectable = False
    fake_bt.advertise(PROXY)
    proxy.connectable = True
    await hass.async_block_till_done(wait_background_tasks=True)
    assert len(proxy.clients) == 1
    assert not coordinator.fresh

    for _ in range(5):
        fake_bt.advertise(PROXY)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert len(proxy.clients) == 2
    assert coordinator.fresh


async def test_advertisement_bursts_do_not_keep_retrying_after_a_failed_recovery(
    hass, fake_bt
) -> None:
    proxy = fake_bt.add()
    entry = make_entry(hass)
    await setup(hass, entry)
    coordinator: DimplexCoordinator = entry.runtime_data
    proxy.pair_errors = [pair_failure(99), pair_failure(99)]
    await coordinator.async_refresh()
    fake_bt.advertise(PROXY)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert not coordinator.fresh
    assert len(proxy.clients) == 3

    fake_bt.advertise(PROXY)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert len(proxy.clients) == 3

    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=61))
    await hass.async_block_till_done(wait_background_tasks=True)
    assert coordinator.fresh


async def test_an_advertisement_does_not_restart_disabled_polling(hass, fake_bt) -> None:
    proxy = fake_bt.add()
    entry = make_entry(hass)
    hass.config_entries.async_update_entry(entry, pref_disable_polling=True)
    await setup(hass, entry)
    coordinator: DimplexCoordinator = entry.runtime_data
    proxy.sees_heater = False
    await coordinator.async_refresh()  # a requested refresh, not a periodic poll
    assert not coordinator.fresh

    fake_bt.advertise(PROXY)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert len(proxy.clients) == 1
    assert not coordinator.fresh


async def test_command_rejection_starts_reauth(hass, fake_bt) -> None:
    fake_bt.add()
    entry = make_entry(hass)
    link = SimpleNamespace(
        address=ADDRESS,
        source=PROXY,
        async_write=AsyncMock(side_effect=HeaterAuthError()),
    )
    coordinator = DimplexCoordinator(hass, entry, link)

    with pytest.raises(HomeAssistantError) as err:
        await coordinator.async_write((0, 0x1005), b"\x01")

    assert err.value.translation_key == "reauth_required"
    await hass.async_block_till_done(wait_background_tasks=True)
    assert len(reauth_flows(hass)) == 1


async def test_unload_waits_for_in_flight_pairing_then_closes_once(
    hass, fake_bt
) -> None:
    proxy = fake_bt.add()
    entry = make_entry(hass)
    await setup(hass, entry)
    proxy.clients[0].is_connected = False
    proxy.pair_gate = hass.loop.create_future()
    poll = hass.async_create_task(entry.runtime_data.async_refresh())
    await asyncio.sleep(0)
    assert proxy.events[-1] == "pair_start"

    unload = hass.async_create_task(hass.config_entries.async_unload(entry.entry_id))
    for _ in range(5):
        await asyncio.sleep(0)
    assert proxy.events[-1] == "pair_start"

    proxy.pair_gate.set_result(None)
    await poll
    assert await unload
    assert proxy.events[-1] == "disconnect"
    assert proxy.events.count("disconnect") == 2  # the stale link, then the close
    assert entry.state is ConfigEntryState.NOT_LOADED


async def test_home_assistant_stop_closes_the_link(hass, fake_bt) -> None:
    proxy = fake_bt.add()
    entry = make_entry(hass)
    await setup(hass, entry)

    link = entry.runtime_data.link
    hass.bus.async_fire("some_other_event")
    await hass.async_block_till_done(wait_background_tasks=True)
    await link.async_write(SOUND, b"\x01\x00\x00")  # still open

    hass.bus.async_fire(EVENT_HOMEASSISTANT_STOP)
    await hass.async_block_till_done(wait_background_tasks=True)

    assert proxy.events[-1] == "disconnect"
    with pytest.raises(HeaterUnavailableError):
        await link.async_write(SOUND, b"\x01\x00\x00")


async def test_sound_is_read_on_its_own_slow_schedule(hass, fake_bt) -> None:
    proxy = fake_bt.add()
    entry = make_entry(hass)
    await setup(hass, entry)
    coordinator: DimplexCoordinator = entry.runtime_data
    reads = proxy.events.count(("read", "00000005-0000-1000-8000-00805f9b34fb"))
    proxy.values[(2, 0x0005)] = b"\x00\x00\x00"

    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(minutes=5, seconds=1))
    await hass.async_block_till_done(wait_background_tasks=True)
    # The timer marks the settings due; the next poll reads them.
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(minutes=5, seconds=12))
    await hass.async_block_till_done(wait_background_tasks=True)

    assert proxy.events.count(("read", "00000005-0000-1000-8000-00805f9b34fb")) > reads
    assert coordinator.settings.get(SOUND) == b"\x00\x00\x00"


async def test_dashboard_can_load_only_the_public_thermostat_module(
    hass, hass_client
) -> None:
    assert await async_setup_component(hass, "http", {})
    assert await setup(hass, add_settings(hass))
    client = await hass_client()

    response = await client.get("/dimplex_ble/dimplex-thermostat-card.js")
    assert response.status == 200
    assert response.content_type in ("text/javascript", "application/javascript")
    assert "dimplex-thermostat-card" in await response.text()
    assert "max-age" not in response.headers.get("Cache-Control", "")

    sibling = await client.get("/dimplex_ble/manifest.json")
    assert sibling.status == 404


async def test_settings_diagnostics_download_excludes_sign_in(hass, hass_client) -> None:
    credential = "test-refresh-token-must-not-be-exported"
    entry = add_settings(
        hass,
        data={CONF_REFRESH_TOKEN: credential, "future_private_setting": "never export"},
        **{CONF_SYNC_CLOCK: False, CONF_BOOST_MINUTES: 45},
    )
    assert await setup(hass, entry)
    assert await async_setup_component(hass, "diagnostics", {})
    await hass.async_block_till_done()

    client = await hass_client()
    response = await client.get(f"/api/diagnostics/config_entry/{entry.entry_id}")

    assert response.status == 200
    result = await response.json()
    assert result["data"] == {"settings": {"sync_clock": False, "boost_minutes": 45}}
    assert credential not in await response.text()


async def test_diagnostics_redact_the_pin_and_addresses(hass, fake_bt) -> None:
    fake_bt.add()
    entry = make_entry(hass)
    await setup(hass, entry)

    result = await async_get_config_entry_diagnostics(hass, entry)

    text = str(result)
    for secret in (PIN, ADDRESS, ADDRESS.lower(), PROXY):
        assert secret not in text
    # The model is not personal data; support needs it.
    assert result["coordinator"]["data"]["model"] == "QRAD100E"
    # Raw payloads are kept here instead of in entity attributes.
    assert result["coordinator"]["data"]["operating_mode_hex"] == "020000000000"
    assert result["link"] == {
        "route_seen": True,
        "connected": False,  # released after every update
        "responder": True,
        "sync_clock": True,
        "clock_offset_s": None,  # this heater has no clock characteristic
    }
    assert result["coordinator"]["last_exception"] is None
    assert result["coordinator"]["last_update_success"] is True
    assert result["coordinator"]["data"]["setpoint_c"] == 21
    assert result["entry"] == {
        CONF_ADDRESS: "**REDACTED**",
        CONF_PROXY_SOURCE: "**REDACTED**",
        CONF_PASSKEY: "**REDACTED**",
        "address_type": 0,
    }


async def test_diagnostics_before_the_first_snapshot(hass, fake_bt) -> None:
    fake_bt.add(FakeProxy(responder=False))
    entry = make_entry(hass)
    await setup(hass, entry)

    result = await async_get_config_entry_diagnostics(hass, entry)

    assert result["coordinator"]["data"] is None
    assert result["coordinator"]["last_exception"] == "UpdateFailed"
    assert result["link"]["responder"] is False


async def test_get_gatt_services_action(hass, fake_bt) -> None:
    proxy = fake_bt.add()
    entry = make_entry(hass)
    await setup(hass, entry)
    device = dr.async_get(hass).async_get_device_by_identifier(
        (DOMAIN, ADDRESS.lower()), entry.entry_id
    )

    response = await hass.services.async_call(
        DOMAIN,
        "get_gatt_services",
        {"device_id": device.id},
        blocking=True,
        return_response=True,
    )
    assert response["services"][0]["uuid"] == "00000000-0003-1000-8000-00805f9b34fb"
    assert response["services"][0]["characteristics"][0]["ep4213_name"] == "heater_type"

    proxy.clients[0].is_connected = False
    proxy.connect_error = TimeoutError()
    with pytest.raises(HomeAssistantError) as err:
        await hass.services.async_call(
            DOMAIN,
            "get_gatt_services",
            {"device_id": device.id},
            blocking=True,
            return_response=True,
        )
    assert err.value.translation_key == "cannot_connect"


@pytest.mark.parametrize("has_lcd_timeout", [True, False])
async def test_capture_protocol_restricts_reads_and_only_writes_a_selector(
    hass, fake_bt, hass_admin_user, hass_read_only_user, has_lcd_timeout
) -> None:
    proxy = fake_bt.add()
    captured = {
        (0, 0x1023): b"\x15\x05",
        (0, 0x1006): b"\x07\x00\x1e\x00",
        (0, 0x1017): b"\x01\x7c",
        (2, 0x100A): b"\x01",
        (3, 0x1022): b"\x00\x00\x00\x00",
        (3, 0x1029): b"\x9e\xff\x96",
    }
    if has_lcd_timeout:
        captured[(2, 0x100B)] = b"\x05"
    for address, value in captured.items():
        if address not in proxy.values:
            proxy.services.add(address)
        proxy.values[address] = value
    proxy.services.add(CLOCK)
    proxy.values[CLOCK] = bytes.fromhex("14 1a 0b 19 01 0e 00")
    proxy.services.add(SCHEDULE)
    day = bytes.fromhex("00 03 02 06 1e 09 1e 15 05") + bytes(22)
    proxy.schedule = {(3, 2): day}
    proxy.values[SCHEDULE] = bytes(31)
    entry = make_entry(hass)
    await setup(hass, entry)
    proxy.events.clear()
    device = dr.async_get(hass).async_get_device_by_identifier(
        (DOMAIN, ADDRESS.lower()), entry.entry_id
    )
    data = {"device_id": device.id, "programme": "user_timer", "day": "wed"}

    async def capture(args, user):
        return await hass.services.async_call(
            DOMAIN,
            "capture_protocol",
            args,
            blocking=True,
            return_response=True,
            context=Context(user_id=user.id),
        )

    with pytest.raises(Unauthorized):
        await capture(data, hass_read_only_user)
    with pytest.raises(vol.Invalid):
        await capture({**data, "day": "invalid"}, hass_admin_user)
    assert proxy.events == []

    response = await capture(data, hass_admin_user)
    assert response == {
        "records": {
            "target_temperature": "15 05",
            "setpoint_range": "07 00 1e 00",
            "max_boost_duration": "01 7c",
            "backlight_timeout": "01",
            "lcd_timeout": "05" if has_lcd_timeout else None,
            "backlight_configuration": "00 00 00 00",
            "backlight_level": "9e ff 96",
            "software_checksum": None,
            "firmware_build_date": None,
            "software_modification": None,
            "schedule_day": day.hex(" "),
        }
    }
    assert [event[1][4:8] for event in proxy.events if event[0] == "read"] == [
        "1023",
        "1006",
        "1017",
        "100a",
        *(["100b"] if has_lcd_timeout else []),
        "1022",
        "1029",
        "1002",
    ]
    assert [event[2] for event in proxy.events if event[0] == "write"] == [
        b"\x00\x03\x02"
    ]
    assert sum(event[0] == "connect" for event in proxy.events) == 1

    proxy.fail_read((0, 0x1017), TimeoutError())
    with pytest.raises(HomeAssistantError) as err:
        await capture(data, hass_admin_user)
    assert err.value.translation_key == "cannot_connect"
    assert str(err.value.__cause__) == "GATT capture protocol failed"


@pytest.mark.parametrize(("present", "allowed"), [(True, False), (False, True)])
async def test_device_removal_only_when_absent(
    hass, monkeypatch, present, allowed
) -> None:
    present_mock = Mock(return_value=present)
    monkeypatch.setattr(
        "homeassistant.components.bluetooth.async_address_present", present_mock
    )
    entry = make_entry(hass)

    assert await async_remove_config_entry_device(hass, entry, Mock()) is allowed
    present_mock.assert_called_once_with(hass, ADDRESS, connectable=True)


@pytest.mark.parametrize("code", [78, 80, 88])
async def test_unconfirmed_smp_codes_at_setup_recover_without_reauth(
    hass, fake_bt, code
) -> None:
    """Only 81 is a hardware-confirmed wrong PIN (ledger H8)."""
    proxy = fake_bt.add()
    proxy.pair_errors = [pair_failure(code)]
    entry = make_entry(hass)

    await setup(hass, entry)

    # The next advertisement can complete setup without asking for a PIN.
    assert hass.states.get(UNIT).state == "celsius"
    assert reauth_flows(hass) == []


async def test_diagnostics_never_show_when_the_home_is_empty(hass, fake_bt) -> None:
    """Codex review: the Away return time is redacted like the schedule times."""
    from dataclasses import replace
    from datetime import datetime

    fake_bt.add()
    entry = make_entry(hass)
    await setup(hass, entry)
    coordinator = entry.runtime_data
    coordinator.data = replace(
        coordinator.data, away_active=True, away_until=datetime(2026, 11, 26, 18, 30)
    )

    result = await async_get_config_entry_diagnostics(hass, entry)

    assert result["coordinator"]["data"]["away_until"] == "**REDACTED**"
    assert "2026-11-26" not in str(result)


async def test_only_the_climate_entity_appears_on_dashboards(hass, fake_bt) -> None:
    """Every other entity is a setting or diagnostic, kept off auto dashboards."""
    fake_bt.add()
    entry = make_entry(hass)
    await setup(hass, entry)

    uncategorized = {
        e.domain
        for e in er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id)
        if e.entity_category is None
    }
    assert uncategorized <= {"climate"}


async def test_the_dimplex_settings_entry_unloads(hass) -> None:
    entry = add_settings(hass)
    assert await setup(hass, entry)

    assert await hass.config_entries.async_unload(entry.entry_id)
    assert entry.state is ConfigEntryState.NOT_LOADED


async def test_removing_an_entry_drops_its_retry_state_repairs_and_backup(
    hass, hass_storage
) -> None:
    entry = make_entry(hass)
    stall_id = stall_issue_id(entry.entry_id)
    pending_id = pending_issue_id(entry.entry_id)
    failing_since = hass.data.setdefault(FAILING_SINCE, {})
    failing_since[entry.entry_id] = dt_util.utcnow()
    setup_retry = hass.data.setdefault(_SETUP_RETRY_AFTER, {})
    setup_retry[entry.entry_id] = time.monotonic() + 60
    ir.async_create_issue(
        hass,
        DOMAIN,
        stall_id,
        is_fixable=False,
        severity=ir.IssueSeverity.WARNING,
        translation_key="heater_stalled",
    )
    ir.async_create_issue(
        hass,
        DOMAIN,
        pending_id,
        is_fixable=False,
        severity=ir.IssueSeverity.WARNING,
        translation_key="schedule_pending",
    )
    storage_key = f"{DOMAIN}.{entry.entry_id}.schedules"
    hass_storage[storage_key] = {"version": 1, "key": storage_key, "data": {}}

    await async_remove_entry(hass, entry)

    assert entry.entry_id not in failing_since
    assert entry.entry_id not in setup_retry
    assert ir.async_get(hass).async_get_issue(DOMAIN, stall_id) is None
    assert ir.async_get(hass).async_get_issue(DOMAIN, pending_id) is None
    assert storage_key not in hass_storage
    await async_remove_entry(hass, entry)  # nothing left: still fine
