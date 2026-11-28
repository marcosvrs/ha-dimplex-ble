"""Translation of native BLE errors into the integration's errors."""

from __future__ import annotations

import re
from types import SimpleNamespace

import pytest
from bleak.exc import BleakError
from conftest import gatt_failure, pair_failure

from custom_components.dimplex_ble.const import DOMAIN
from custom_components.dimplex_ble.errors import (
    HeaterAuthError,
    HeaterUnavailableError,
    ResponderMissingError,
    att_error_code,
    classify_pair_error,
    pair_error_code,
    to_homeassistant_error,
)
from custom_components.dimplex_ble.protocol import DimplexProtocolError


@pytest.mark.parametrize(
    ("message", "code"),
    [
        ("Pairing failed due to error: 81", 81),
        ("Pairing failed due to error: -3", -3),
        ("Pairing failed due to error: 102", 102),
        ("XXPairing failed due to error: 81", None),
        ("Pairing failed due to error: 81XX", None),
        ("Pairing failed due to error: ", None),
        ("pairing failed due to error: 81", None),
    ],
)
def test_pair_error_code_reads_only_the_exact_message(message, code) -> None:
    assert pair_error_code(BleakError(message)) == code


def test_att_error_code_reads_the_status_from_the_cause() -> None:
    assert att_error_code(gatt_failure(5)) == 5
    assert att_error_code(BleakError("no cause")) is None
    err = BleakError("text status")
    err.__cause__ = Exception()
    err.__cause__.error = SimpleNamespace(error="5")  # type: ignore[attr-defined]
    assert att_error_code(err) is None


def test_only_a_rejected_pin_needs_reauth() -> None:
    msg = "The heater rejected the PIN"
    rejected = classify_pair_error(pair_failure(81))
    assert type(rejected) is HeaterAuthError
    assert re.fullmatch(re.escape(msg), str(rejected))

    for err in (pair_failure(80), pair_failure(99), TimeoutError()):
        transient = classify_pair_error(err)
        assert type(transient) is HeaterUnavailableError
        assert str(transient) == "Pairing did not complete"


@pytest.mark.parametrize(
    "error",
    [HeaterUnavailableError(), ResponderMissingError(), DimplexProtocolError()],
)
def test_translated_errors_use_the_integrations_translations(error) -> None:
    assert to_homeassistant_error(error).translation_domain == DOMAIN
