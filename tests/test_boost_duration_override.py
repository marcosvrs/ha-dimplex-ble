"""Per-heater Boost requests through the Home Assistant options flow."""

from unittest.mock import AsyncMock, call

import pytest
from conftest import add_settings
from homeassistant.data_entry_flow import FlowResultType, InvalidData
from pytest_homeassistant.common import MockConfigEntry
from test_entities import ADDRESS, PROXY, make_coordinator, snapshot

from custom_components.dimplex_ble.climate import DimplexClimate
from custom_components.dimplex_ble.const import (
    CONF_ADDRESS,
    CONF_ASSIST_SCHEDULE_WRITES,
    CONF_ASSIST_SETTING_WRITES,
    CONF_BOOST_MINUTES,
    CONF_PROXY_SOURCE,
    DEFAULT_BOOST_MINUTES,
    DOMAIN,
)
from custom_components.dimplex_ble.settings import CONF_BOOST_MINUTES_OVERRIDE

pytestmark = pytest.mark.usefixtures("skip_dependencies")

_ASSIST_OPTIONS = {
    CONF_ASSIST_SCHEDULE_WRITES: True,
    CONF_ASSIST_SETTING_WRITES: True,
}


def add_heater(hass) -> MockConfigEntry:
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_ADDRESS: ADDRESS, CONF_PROXY_SOURCE: PROXY},
        options={CONF_ASSIST_SCHEDULE_WRITES: True, "unrelated_option": "keep"},
    )
    entry.add_to_hass(hass)
    return entry


@pytest.mark.parametrize("shared_minutes", [None, 42])
async def test_boost_requests_follow_override_changes_and_clearing(
    hass, fake_bt, shared_minutes
) -> None:
    if shared_minutes is not None:
        add_settings(hass, **{CONF_BOOST_MINUTES: shared_minutes})
    inherited = DEFAULT_BOOST_MINUTES if shared_minutes is None else shared_minutes
    entry = add_heater(hass)
    _, coordinator = make_coordinator(
        hass, entry=entry, data=snapshot(boost_minutes_left=0, boost_temperature_c=22)
    )
    coordinator.async_start_boost = AsyncMock()
    climate = DimplexClimate(coordinator)

    form = await hass.config_entries.options.async_init(entry.entry_id)
    schema = form["data_schema"]
    key = next(key for key in schema.schema if key == CONF_BOOST_MINUTES_OVERRIDE)
    assert "suggested_value" not in (key.description or {})
    assert CONF_BOOST_MINUTES_OVERRIDE not in schema(_ASSIST_OPTIONS)
    await climate.async_set_preset_mode("boost")

    for minutes in (1, 240):
        result = await hass.config_entries.options.async_configure(
            form["flow_id"],
            {
                CONF_BOOST_MINUTES_OVERRIDE: float(minutes),
                **_ASSIST_OPTIONS,
            },
        )
        assert result["type"] is FlowResultType.CREATE_ENTRY
        assert type(entry.options[CONF_BOOST_MINUTES_OVERRIDE]) is int
        await hass.async_block_till_done(wait_background_tasks=True)
        await climate.async_set_preset_mode("boost")

        form = await hass.config_entries.options.async_init(entry.entry_id)
        schema = form["data_schema"]
        key = next(key for key in schema.schema if key == CONF_BOOST_MINUTES_OVERRIDE)
        assert key.description["suggested_value"] == minutes
        assert CONF_BOOST_MINUTES_OVERRIDE not in schema(_ASSIST_OPTIONS)

    result = await hass.config_entries.options.async_configure(
        form["flow_id"], _ASSIST_OPTIONS
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done(wait_background_tasks=True)
    assert entry.options == {
        CONF_ASSIST_SCHEDULE_WRITES: True,
        CONF_ASSIST_SETTING_WRITES: True,
        "unrelated_option": "keep",
    }
    await climate.async_set_preset_mode("boost")

    assert coordinator.async_start_boost.await_args_list == [
        call(inherited, 22),
        call(1, 22),
        call(240, 22),
        call(inherited, 22),
    ]


@pytest.mark.parametrize("invalid_minutes", [0, 241, 1.5, True])
async def test_boost_override_rejects_invalid_minutes(
    hass, fake_bt, invalid_minutes
) -> None:
    entry = add_heater(hass)
    form = await hass.config_entries.options.async_init(entry.entry_id)

    with pytest.raises(InvalidData) as failure:
        await hass.config_entries.options.async_configure(
            form["flow_id"],
            {**_ASSIST_OPTIONS, CONF_BOOST_MINUTES_OVERRIDE: invalid_minutes},
        )
    if invalid_minutes in (1.5, True):
        assert failure.value.schema_errors == {
            CONF_BOOST_MINUTES_OVERRIDE: "Boost length must be a whole number of minutes"
        }

    assert CONF_BOOST_MINUTES_OVERRIDE not in entry.options
