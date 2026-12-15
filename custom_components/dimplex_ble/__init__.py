"""Home Assistant integration for Dimplex Bluetooth panel heaters."""

from __future__ import annotations

import logging
import time
from pathlib import Path

from homeassistant.components import bluetooth
from homeassistant.components.bluetooth import BluetoothServiceInfoBleak
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import EVENT_HOMEASSISTANT_STOP
from homeassistant.core import CoreState, Event, HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryNotReady
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.device_registry import DeviceEntry
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.helpers.typing import ConfigType
from homeassistant.util.hass_dict import HassKey

from . import responder, settings
from .const import (
    CONF_ADDRESS,
    CONF_PASSKEY,
    CONF_PROXY_SOURCE,
    DOMAIN,
    PASSKEY_REQUEST_EVENT,
    PLATFORMS,
    SCHEDULE_UPDATE_INTERVAL,
    SETTINGS_UPDATE_INTERVAL,
    UPDATE_INTERVAL,
)
from .coordinator import DimplexConfigEntry, DimplexCoordinator
from .entity import device_info_for_coordinator
from .link import HeaterLink
from .schedule_keeper import ScheduleKeeper
from .services import async_setup_services
from .settings import CONF_REFRESH_TOKEN, is_settings_entry
from .stall import async_forget as async_forget_stall
from .stall import async_poll_ok as async_poll_ok_stall

_LOGGER = logging.getLogger(__name__)
_SETUP_RETRY_AFTER: HassKey[dict[str, float]] = HassKey(f"{DOMAIN}_setup_retry_after")

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)

_THERMOSTAT_CARD_PATH = "/dimplex_ble/dimplex-thermostat-card.js"
_THERMOSTAT_CARD_FILE = (
    Path(__file__).parent / "frontend" / "dimplex-thermostat-card.js"
)


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Register the integration's actions and frontend resource."""
    del config
    async_setup_services(hass)
    if "http" in hass.config.components:
        from homeassistant.components.http import StaticPathConfig

        await hass.http.async_register_static_paths(
            [
                StaticPathConfig(
                    _THERMOSTAT_CARD_PATH,
                    str(_THERMOSTAT_CARD_FILE),
                    cache_headers=False,
                )
            ]
        )
    return True


async def async_setup_entry(hass: HomeAssistant, entry: DimplexConfigEntry) -> bool:
    """Set up one panel heater on its pinned proxy (the Dimplex entry: nothing)."""
    if is_settings_entry(entry):
        _async_watch_settings(hass, entry)
        return True
    link = HeaterLink(
        hass,
        entry.data[CONF_ADDRESS],
        entry.data[CONF_PROXY_SOURCE],
        entry.data.get(CONF_PASSKEY),
        sync_clock=settings.sync_clock(hass),
    )
    coordinator = DimplexCoordinator(hass, entry, link)
    entry.runtime_data = coordinator
    await coordinator.timers.keeper.async_load()

    async def _async_close_on_stop(event: Event) -> None:
        """Close the link cleanly so the proxy does not keep it (core#187087)."""
        del event
        await link.async_close()

    entry.async_on_unload(
        hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, _async_close_on_stop)
    )
    if not entry.data.get(CONF_PASSKEY):

        @callback
        def _on_passkey_request(event: Event) -> None:
            """No PIN is stored, so nothing can answer: ask the user for it.

            The entry was set up on a proxy that already held the bond; once
            that bond is gone the heater asks for its PIN on every connect.
            """
            if str(
                event.data.get("address", "")
            ).upper() == link.address and responder.is_proxy_device(
                hass, link.source, event.data.get("device_id")
            ):
                # The heater answered: a pairing it fails is not a stall.
                async_poll_ok_stall(hass, entry.entry_id, entry.title)
                entry.async_start_reauth(hass)

        entry.async_on_unload(
            hass.bus.async_listen(PASSKEY_REQUEST_EVENT, _on_passkey_request)
        )
    entry.async_on_unload(
        bluetooth.async_register_advertisement_callback(
            # habluetooth keys addresses upper-case, as HeaterLink stores it.
            hass,
            coordinator.async_handle_advertisement,
            link.address,
        )
    )
    entry.async_on_unload(
        async_track_time_interval(
            hass, coordinator.async_settings_due, SETTINGS_UPDATE_INTERVAL
        )
    )
    entry.async_on_unload(
        async_track_time_interval(
            hass, coordinator.timers.async_mark_due, SCHEDULE_UPDATE_INTERVAL
        )
    )

    # Register the device before the first refresh, so a setup retry after a
    # transient BLE outage still offers the device's name and area step.
    device_info = device_info_for_coordinator(coordinator)
    dr.async_get(hass).async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers=device_info.identifiers,
        connections=device_info.connections,
        manufacturer=device_info.manufacturer,
        name=device_info.name,
    )
    try:
        await coordinator.async_config_entry_first_refresh()
    except ConfigEntryNotReady:
        _async_watch_setup_retry(hass, entry, link.address, link.source)
        raise
    _async_forget_setup_retry(hass, entry.entry_id)
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    entry.async_on_unload(
        coordinator.async_add_listener(lambda: _async_sync_device(hass, coordinator))
    )
    return True


@callback
def _async_forget_setup_retry(hass: HomeAssistant, entry_id: str) -> None:
    if attempts := hass.data.get(_SETUP_RETRY_AFTER):
        attempts.pop(entry_id, None)


@callback
def _async_watch_setup_retry(
    hass: HomeAssistant, entry: DimplexConfigEntry, address: str, source: str
) -> None:
    """Wake HA's pending setup retry once a fresh pinned advertisement arrives."""
    attempts = hass.data.setdefault(_SETUP_RETRY_AFTER, {})
    not_before = max(time.monotonic(), attempts.get(entry.entry_id, 0.0))

    @callback
    def _advertisement(info: BluetoothServiceInfoBleak) -> None:
        nonlocal not_before
        if (
            entry.state is not ConfigEntryState.SETUP_RETRY
            or entry.disabled_by
            or entry.pref_disable_polling
            or hass.is_stopping
            or info.source != source
            or not info.connectable
            or info.time < not_before
        ):
            return
        not_before = time.monotonic() + UPDATE_INTERVAL.total_seconds()
        attempts[entry.entry_id] = not_before
        hass.config_entries.async_schedule_reload(entry.entry_id)

    cancel_advertisements = bluetooth.async_register_advertisement_callback(
        hass, _advertisement, address
    )
    stopped = False

    @callback
    def _entry_changed() -> None:
        nonlocal stopped
        if not stopped and entry.state is not ConfigEntryState.SETUP_RETRY:
            stopped = True
            cancel_advertisements()
            # The dispatcher is iterating the entry's listeners.
            hass.loop.call_soon(cancel_state_listener)

    cancel_state_listener = entry.async_on_state_change(_entry_changed)


@callback
def _async_sync_device(hass: HomeAssistant, coordinator: DimplexCoordinator) -> None:
    """Keep the device page's software version current (e.g. after an update).

    HA only applies an entity's device info when the entity is added.
    """
    info = device_info_for_coordinator(coordinator)
    registry = dr.async_get(hass)
    for device in dr.async_entries_for_config_entry(
        registry, coordinator.config_entry.entry_id
    ):
        if info.sw_version and device.sw_version != info.sw_version:
            registry.async_update_device(device.id, sw_version=info.sw_version)


@callback
def _async_watch_settings(hass: HomeAssistant, entry: DimplexConfigEntry) -> None:
    """Heaters read the Dimplex entry directly; reload them when it changes.

    A renewed token alone changes nothing they use, so it reloads nothing.
    """

    def seen() -> tuple[dict[str, object], bool]:
        return dict(entry.options), bool(entry.data.get(CONF_REFRESH_TOKEN))

    last = seen()

    async def _async_changed(hass: HomeAssistant, entry: DimplexConfigEntry) -> None:
        nonlocal last
        if (now := seen()) != last:
            last = now
            settings.async_reload_heaters(hass)

    entry.async_on_unload(entry.add_update_listener(_async_changed))
    if hass.state is CoreState.running:  # just added or signed in again
        settings.async_reload_heaters(hass)


async def async_unload_entry(hass: HomeAssistant, entry: DimplexConfigEntry) -> bool:
    """Stop polling, wait for in-flight work, then close the link once."""
    if is_settings_entry(entry):
        return True
    unloaded = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unloaded:
        coordinator = entry.runtime_data
        await coordinator.async_shutdown()
        await coordinator.timers.async_close()
        await coordinator.link.async_close()
        async_forget_stall(hass, entry.entry_id)
    return unloaded


async def async_remove_entry(hass: HomeAssistant, entry: DimplexConfigEntry) -> None:
    """Drop the entry's repairs and its schedule backup together with the entry."""
    _async_forget_setup_retry(hass, entry.entry_id)
    async_forget_stall(hass, entry.entry_id)
    coordinator: DimplexCoordinator | None = getattr(entry, "runtime_data", None)
    if coordinator is None:
        keeper = ScheduleKeeper(hass, entry.entry_id, entry.title)
    else:
        # HA retains runtime_data when platform unload fails. Settle the
        # existing writer before deleting its Store, even on that path.
        await coordinator.timers.async_close()
        keeper = coordinator.timers.keeper
    await keeper.async_remove()


async def async_remove_config_entry_device(
    hass: HomeAssistant, entry: DimplexConfigEntry, device_entry: DeviceEntry
) -> bool:
    """Allow removing a panel heater device that no longer advertises."""
    del device_entry
    return not bluetooth.async_address_present(
        hass, str(entry.data[CONF_ADDRESS]).upper(), connectable=True
    )
