"""Raise a repair when a heater has not answered a poll for several minutes.

A leaked link can keep a heater from advertising, but silence does not tell
us whether that happened. Repair advice depends on the proxy and its current
sightings, not a presumed heater or bond failure.

The repair appears only after ``STALL_AFTER`` of failed polls in a row and
disappears with the next successful poll. One missed poll keeps the last
state (coordinator), so a single Bluetooth timeout never raises it.

The start of the failures lives in ``hass.data``: a heater that fails its
first poll after a restart leaves its entry retrying setup, and every retry
builds a new coordinator.
"""

from __future__ import annotations

import logging
import time
from datetime import datetime, timedelta

from homeassistant.components import bluetooth
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import issue_registry as ir
from homeassistant.util import dt as dt_util
from homeassistant.util.hass_dict import HassKey

from . import responder
from .const import DOMAIN, UPDATE_INTERVAL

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

    An unavailable pinned proxy is already reported by Home Assistant. Only
    suggest a different proxy when it recently heard the heater and the
    pinned proxy did not.
    """
    since = _failing_since(hass)
    if (
        not responder.is_available(hass, source)
        or (scanner := bluetooth.async_scanner_by_source(hass, source)) is None
        or not scanner.connectable
        or scanner.connector is None
        or not responder.has_responder(hass, source)
    ):
        # A proxy problem, not the heater: proxy unavailable, the responder
        # missing (reported on the heater), or no scanner that can connect
        # (as HeaterLink.route requires). The repair's advice would be wrong.
        async_forget(hass, entry_id)
        return
    now = dt_util.utcnow()
    if now - since.setdefault(entry_id, now) < STALL_AFTER:
        return
    cutoff = time.monotonic() - UPDATE_INTERVAL.total_seconds()
    heard_elsewhere = False
    for seen in bluetooth.async_scanner_devices_by_address(
        hass, address, connectable=True
    ):
        scanner_seen = seen.scanner
        if not responder.can_route(hass, scanner_seen):
            continue
        last_seen = scanner_seen.discovered_device_timestamps.get(address)
        if last_seen is None or last_seen < cutoff:
            continue
        if scanner_seen is scanner:
            # A recent pinned sighting plus repeated failures indicates
            # something other than a simple lack of range.
            heard_elsewhere = False
            break
        heard_elsewhere = True
    key = "heater_out_of_reach" if heard_elsewhere else "heater_stalled"
    issue_id = stall_issue_id(entry_id)
    issue = ir.async_get(hass).async_get_issue(DOMAIN, issue_id)
    if issue is not None and issue.active and issue.translation_key == key:
        return
    ir.async_create_issue(
        hass,
        DOMAIN,
        issue_id,
        config_entry_id=entry_id,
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
        f"another proxy saw it recently; check the pinned route {source}"
        if heard_elsewhere
        else f"check proxy {source} and the heater",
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
