"""Raise a repair when a heater has not answered a poll for several minutes.

Bench 2026-12-03 (heater-firmware-ble-analysis.md): the stalls seen in
production were links the proxy leaked. The heater stays connected to the
proxy, so it stops advertising and refuses every other connection until the
proxy restarts; a power cycle of the heater ends it too. So the repair asks
for a proxy restart first and a power cycle only if that does not help.

The repair appears only after ``STALL_AFTER`` of failed polls in a row and
disappears with the next successful poll. One missed poll keeps the last
state (coordinator), so a single Bluetooth timeout never raises it.

The start of the failures lives in ``hass.data``: a heater that fails its
first poll after a restart leaves its entry retrying setup, and every retry
builds a new coordinator.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta

from homeassistant.components import bluetooth
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import issue_registry as ir
from homeassistant.util import dt as dt_util
from homeassistant.util.hass_dict import HassKey

from . import responder
from .const import DOMAIN

# Five missed polls at the 60 second update interval.
STALL_AFTER = timedelta(minutes=5)

_LOGGER = logging.getLogger(__name__)


def stall_issue_id(entry_id: str) -> str:
    """Return the repair issue id of one config entry's heater."""
    return f"heater_stalled_{entry_id}"


# Entry id -> when its polls started failing; outlives setup retries.
FAILING_SINCE: HassKey[dict[str, datetime]] = HassKey(f"{DOMAIN}_failing_since")


def _failing_since(hass: HomeAssistant) -> dict[str, datetime]:
    return hass.data.setdefault(FAILING_SINCE, {})


@callback
def async_poll_failed(
    hass: HomeAssistant, entry_id: str, name: str, address: str, source: str
) -> None:
    """Count a failed poll; raise the repair once the failures last long enough.

    While the pinned proxy's API is down, Home Assistant already shows the
    proxy as unavailable: that is a proxy problem, so the repair goes and the
    time starts again once the proxy is back. A heater another scanner still hears is
    advertising, so no proxy holds a link to it: the pinned proxy cannot reach
    it, and the repair says to move the heater instead, if Reconfigure could
    offer one of those proxies (Codex review).
    """
    since = _failing_since(hass)
    if not (
        responder.is_available(hass, source)
        and responder.has_responder(hass, source)
        and (scanner := bluetooth.async_scanner_by_source(hass, source)) is not None
        and scanner.connector is not None
    ):
        # A proxy problem, not the heater: proxy unavailable, the responder
        # missing (reported on the heater), or no scanner that can connect
        # (as HeaterLink.route requires). The repair's advice would be wrong.
        async_forget(hass, entry_id)
        return
    now = dt_util.utcnow()
    if now - since.setdefault(entry_id, now) < STALL_AFTER:
        return
    # Only a proxy Reconfigure offers counts: connectable, with the responder,
    # API connected, a connector. habluetooth drops connectable sightings
    # after ~195 s.
    heard_elsewhere = any(
        seen.scanner.source != source and responder.can_route(hass, seen.scanner)
        for seen in bluetooth.async_scanner_devices_by_address(
            hass, address, connectable=True
        )
    )
    key = "heater_out_of_reach" if heard_elsewhere else "heater_stalled"
    issue_id = stall_issue_id(entry_id)
    issue = ir.async_get(hass).async_get_issue(DOMAIN, issue_id)
    if issue is not None and issue.active and issue.translation_key == key:
        return
    ir.async_create_issue(
        hass,
        DOMAIN,
        issue_id,
        is_fixable=False,
        severity=ir.IssueSeverity.WARNING,
        translation_key=key,
        translation_placeholders={
            "name": name,
            "proxy": responder.proxy_name(hass, source) or source,
        },
    )
    _LOGGER.warning(
        "%s has not answered for %d minutes; %s",
        name,
        STALL_AFTER.total_seconds() // 60,
        f"other proxies hear it, move it from {source}"
        if heard_elsewhere
        else f"restart proxy {source}",
    )


@callback
def async_poll_ok(hass: HomeAssistant, entry_id: str, name: str) -> None:
    """The heater answered: forget the failures and clear the repair."""
    _failing_since(hass).pop(entry_id, None)
    issue_id = stall_issue_id(entry_id)
    if ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is not None:
        ir.async_delete_issue(hass, DOMAIN, issue_id)
        _LOGGER.info("%s answers again; repair cleared", name)


@callback
def async_forget(hass: HomeAssistant, entry_id: str) -> None:
    """Drop the repair and the failure start: the entry stops polling.

    Called on unload (disabled, reloaded, removed), not between setup retries,
    which never unload: time without polls must not count as failing.
    """
    _failing_since(hass).pop(entry_id, None)
    ir.async_delete_issue(hass, DOMAIN, stall_issue_id(entry_id))
