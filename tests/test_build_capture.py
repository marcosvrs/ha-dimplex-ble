"""Optional firmware build records in the admin protocol capture."""

from __future__ import annotations

import pytest
from conftest import ADDRESS, PIN, PROXY

from custom_components.dimplex_ble.link import HeaterLink


@pytest.mark.parametrize("properties", [("read",), ("write",), None])
async def test_capture_firmware_build_metadata(hass, fake_bt, properties) -> None:
    proxy = fake_bt.add()
    if properties is not None:
        for register, value in (
            (0x200B, b"\x3a\x00\xfd\x81"),
            (0x200C, b"\x01\x24\x09"),
            (0x200D, b"\x6b\x00"),
        ):
            address = (3, register)
            proxy.services.add(address, properties)
            proxy.values[address] = value

    records = await HeaterLink(
        hass, ADDRESS.lower(), PROXY, PIN
    ).async_capture_protocol(3, 2)

    readable = properties == ("read",)
    assert records["software_checksum"] == ("3a 00 fd 81" if readable else None)
    assert records["firmware_build_date"] == ("01 24 09" if readable else None)
    assert records["software_modification"] == ("6b 00" if readable else None)
