"""Given/when/then steps: the only way behaviour tests touch Home Assistant and the fakes.

Scope: every scenario starts from a heater entry the config flow already
created. The steps add that entry directly and do not run the flow; the flow's
own behaviour is tested in test_config_flow.py.
"""

from __future__ import annotations

import asyncio
from datetime import timedelta
from typing import Any

from fakes.heater import PIN, FakeHeater
from fakes.proxy import PROXY, FakeBluetooth, FakeProxy
from homeassistant.core import HomeAssistant, State
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.device_registry import format_mac
from pytest_homeassistant.common import (
    MockConfigEntry,
    async_fire_time_changed,
)

from custom_components.dimplex_ble.const import (
    CONF_ADDRESS,
    CONF_PASSKEY,
    CONF_PROXY_SOURCE,
    DOMAIN,
)

type EntityIds = dict[str, str]


def given_proxy(
    fake_bt: FakeBluetooth, source: str = PROXY, **options: Any
) -> FakeProxy:
    """An ESPHome Bluetooth proxy with the full PIN responder, known to Home Assistant."""
    options.setdefault("force_disconnect", True)
    return fake_bt.add(FakeProxy(source, **options))


async def given_heater_entry(
    hass: HomeAssistant,
    fake_bt: FakeBluetooth,
    proxy: FakeProxy,
    heater: FakeHeater,
    *,
    loads: bool = True,
    **options: Any,
) -> EntityIds:
    """Set up the heater's config entry as the config flow creates it, without the flow.

    The heater joins the proxy's range; whether it is bonded is the heater's
    own state. ``loads=False`` expects the first poll to fail (setup retries).
    Returns the entity ids by their unique-id suffix (``"sound"``).
    """
    proxy.add_heater(heater)
    if proxy not in fake_bt.proxies:
        fake_bt.add(proxy)
    hass.config.components.update({"bluetooth", "bluetooth_adapters", "esphome"})
    name = heater.product_code
    entry = MockConfigEntry(
        domain=DOMAIN,
        title=f"Dimplex Heater {name}",
        unique_id=format_mac(heater.address),
        data={
            CONF_ADDRESS: heater.address,
            CONF_PROXY_SOURCE: proxy.source,
            CONF_PASSKEY: PIN,
        },
        options=options,
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id) is loads
    await hass.async_block_till_done()
    registry = er.async_get(hass)
    return {
        item.unique_id.partition("_")[2]: item.entity_id
        for item in er.async_entries_for_config_entry(registry, entry.entry_id)
    }


async def given_paired_heater(
    hass: HomeAssistant,
    fake_bt: FakeBluetooth,
    proxy: FakeProxy,
    heater: FakeHeater,
    *,
    loads: bool = True,
    **options: Any,
) -> EntityIds:
    """Like :func:`given_heater_entry`, for a heater already bonded to the proxy."""
    proxy.bond_with(heater)
    return await given_heater_entry(
        hass, fake_bt, proxy, heater, loads=loads, **options
    )


async def when_service(
    hass: HomeAssistant, domain: str, service: str, **data: Any
) -> None:
    """Call a Home Assistant service and wait until it and its effects are done."""
    await hass.services.async_call(domain, service, data, blocking=True)
    await hass.async_block_till_done()


async def when_polls_start(hass: HomeAssistant, freezer: Any, **delta: float) -> None:
    """Move the clock past the next poll and let the polls run as far as they can.

    Unlike :func:`when_time_passes`, does not wait for polls held up by a fake.
    """
    freezer.tick(timedelta(**delta))
    async_fire_time_changed(hass)
    for _ in range(100):
        await asyncio.sleep(0)


async def when_the_polls_finish(hass: HomeAssistant) -> None:
    await hass.async_block_till_done(wait_background_tasks=True)


async def when_time_passes(hass: HomeAssistant, freezer: Any, **delta: float) -> None:
    """Move the clock forward and run what Home Assistant scheduled meanwhile."""
    freezer.tick(timedelta(**delta))
    async_fire_time_changed(hass)
    # Coordinator polls run as background tasks.
    await hass.async_block_till_done(wait_background_tasks=True)


def then_state(hass: HomeAssistant, entity_id: str) -> State:
    """The entity's state as Home Assistant shows it."""
    state = hass.states.get(entity_id)
    assert state is not None, f"{entity_id} is not in the state machine"
    return state
