from __future__ import annotations

from datetime import UTC, datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from homeassistant.const import EntityCategory
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.util import dt as dt_util
from pytest_homeassistant.common import MockConfigEntry
from test_entities import snapshot

from custom_components.dimplex_ble.const import CONF_ADDRESS, CONF_PROXY_SOURCE, DOMAIN
from custom_components.dimplex_ble.coordinator import DimplexCoordinator
from custom_components.dimplex_ble.datetime import DimplexAwayUntil, async_setup_entry
from custom_components.dimplex_ble.errors import HeaterUnavailableError

ADDRESS = "AA:BB:CC:DD:EE:20"
PROXY = "esphome-proxy"


def make_coordinator(hass, *, away_until=None, start_away=None, away_active=True):
    link = SimpleNamespace(
        address=ADDRESS, source=PROXY, async_start_away=start_away or AsyncMock()
    )
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="Dimplex Heater 1",
        data={CONF_ADDRESS: ADDRESS, CONF_PROXY_SOURCE: PROXY},
    )
    coordinator = DimplexCoordinator(hass, entry, link)
    coordinator.data = snapshot(
        away_active=away_active,
        away_until=away_until,
        away_target_temperature_c=7,
    )
    coordinator.last_update_success = True
    coordinator.async_request_refresh = AsyncMock()
    return coordinator


async def test_given_heater_snapshot_when_datetime_platform_loads_then_it_adds_away_control(
    hass,
) -> None:
    until = datetime(2026, 11, 22, 18, 53)
    coordinator = make_coordinator(hass, away_until=until)
    entities = []

    await async_setup_entry(
        hass,
        SimpleNamespace(runtime_data=coordinator),
        entities.extend,
    )

    assert len(entities) == 1
    assert entities[0].translation_key == "away_until"
    # Away needs it, so it is enabled for new installs, as a setting.
    assert entities[0].entity_registry_enabled_default is True
    assert entities[0].entity_category is EntityCategory.CONFIG
    assert entities[0].native_value == until.replace(
        tzinfo=dt_util.get_default_time_zone()
    )
    await coordinator.async_shutdown()


def test_given_no_heater_snapshot_when_away_datetime_is_read_then_it_is_unavailable(
    hass,
) -> None:
    coordinator = make_coordinator(hass)
    coordinator.data = None
    entity = DimplexAwayUntil(coordinator)

    assert entity.native_value is None
    assert entity.available is False


async def test_given_future_return_time_when_user_sets_it_then_away_is_activated(
    hass, freezer
) -> None:
    await hass.config.async_set_time_zone("Europe/Berlin")
    freezer.move_to(datetime(2026, 11, 22, tzinfo=UTC))
    value = datetime(2026, 11, 23, 23, 15, 59, tzinfo=UTC)
    deadline = datetime(2026, 11, 24, 0, 15)
    start_away = AsyncMock(return_value=(deadline, 7))
    coordinator = make_coordinator(hass, start_away=start_away, away_active=False)
    entity = DimplexAwayUntil(coordinator)

    await entity.async_set_value(value)

    assert start_away.await_args.args == (deadline, 7)
    local_zone = dt_util.get_default_time_zone()
    assert entity.native_value == deadline.replace(tzinfo=local_zone)
    coordinator.async_request_refresh.assert_awaited_once()


async def test_a_return_time_in_the_current_wall_minute_is_rejected(
    hass, freezer
) -> None:
    now = datetime(2026, 11, 22, 18, 53, 12, 123, tzinfo=UTC)
    freezer.move_to(now)
    entity = DimplexAwayUntil(make_coordinator(hass))
    value = now.replace(second=59)
    with pytest.raises(ServiceValidationError) as err:
        await entity.async_set_value(value)

    assert err.value.translation_domain == DOMAIN
    assert err.value.translation_key == "invalid_away_until"


async def test_a_return_time_overflowing_local_conversion_is_translated(hass) -> None:
    await hass.config.async_set_time_zone("Europe/Berlin")
    entity = DimplexAwayUntil(make_coordinator(hass))
    value = datetime.max.replace(tzinfo=timezone(-timedelta(hours=12)))

    with pytest.raises(ServiceValidationError) as err:
        await entity.async_set_value(value)

    assert err.value.translation_domain == DOMAIN
    assert err.value.translation_key == "invalid_away_until"
    assert isinstance(err.value.__cause__, OverflowError)


async def test_given_connection_failure_when_user_sets_return_time_then_error_is_translated(
    hass,
) -> None:
    failure = HeaterUnavailableError("offline")
    entity = DimplexAwayUntil(
        make_coordinator(hass, start_away=AsyncMock(side_effect=failure))
    )
    value = (dt_util.now() + timedelta(days=2)).replace(second=0, microsecond=0)

    with pytest.raises(HomeAssistantError) as err:
        await entity.async_set_value(value)

    assert err.value.translation_key == "cannot_connect"
    assert err.value.__cause__ is failure


async def test_inactive_away_hides_the_stale_deadline(hass) -> None:
    """The heater keeps its last deadline after Away ends; it must not show."""
    coordinator = make_coordinator(
        hass, away_until=datetime(2026, 11, 22, 18, 59), away_active=False
    )
    entities = []

    await async_setup_entry(
        hass, SimpleNamespace(runtime_data=coordinator), entities.extend
    )

    assert entities[0].native_value is None
    await coordinator.async_shutdown()
