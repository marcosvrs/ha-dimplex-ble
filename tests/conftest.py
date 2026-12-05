"""Shared fixtures; the fakes of the BLE and ESPHome boundary live in ``fakes``."""

from __future__ import annotations

import logging

import pytest
from fakes.gatt import (  # noqa: F401  (re-exported for the tests)
    HEATER_VALUES,
    FakeChar,
    FakeService,
    FakeServices,
    heater_services,
)
from fakes.heater import (  # noqa: F401  (re-exported for the tests)
    ADDRESS,
    PIN,
    FakeHeater,
    gatt_failure,
    pair_failure,
)
from fakes.proxy import (  # noqa: F401  (re-exported for the tests)
    PROXY,
    FakeApiClient,
    FakeBluetooth,
    FakeClient,
    FakeProxy,
    FakeScanner,
)


@pytest.fixture(autouse=True)
def enable_local_custom_integrations(enable_custom_integrations: None) -> None:
    """Make the local integration available to Home Assistant's loader."""


@pytest.fixture(autouse=True)
def no_heater_settle(monkeypatch) -> None:
    """Skip the 10 s heater settle wait; test_link_settle enables it."""
    monkeypatch.setattr("custom_components.dimplex_ble.link.HEATER_SETTLE_S", 0.0)


@pytest.fixture(autouse=True)
def esphome_connection_logger_at_info():
    """Keep aioesphomeapi's PIN-revealing debug logging off, as users should."""
    logger = logging.getLogger("aioesphomeapi.connection")
    level = logger.level
    logger.setLevel(logging.INFO)
    yield logger
    logger.setLevel(level)


@pytest.fixture(autouse=True)
def no_usb_integration(request) -> None:
    """Never set up Home Assistant's usb integration (a bluetooth dependency).

    On Linux it starts an inotify watcher task, which lingered into another
    test and failed CI (2026-12-03). The integration needs no USB.
    """
    if "hass" in request.fixturenames:
        request.getfixturevalue("hass").config.components.add("usb")


@pytest.fixture
def skip_dependencies(hass) -> None:
    """The fakes replace the bluetooth and esphome integrations."""
    hass.config.components.update({"bluetooth", "bluetooth_adapters", "esphome"})


@pytest.fixture
def fake_bt(hass, monkeypatch) -> FakeBluetooth:
    """Bluetooth with a configurable set of fake ESPHome proxies."""
    return FakeBluetooth(hass, monkeypatch)


def add_settings(hass, data=None, **options):
    """The integration-level Dimplex entry (shared settings, optional sign-in)."""
    from pytest_homeassistant.common import MockConfigEntry

    from custom_components.dimplex_ble.const import DOMAIN
    from custom_components.dimplex_ble.settings import SETTINGS_UNIQUE_ID

    entry = MockConfigEntry(
        domain=DOMAIN,
        title="Dimplex",
        unique_id=SETTINGS_UNIQUE_ID,
        data=data or {},
        options=options,
    )
    entry.add_to_hass(hass)
    return entry
