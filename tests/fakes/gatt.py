"""bleak's GATT surface (characteristics, services) and the plain heater defaults."""

from __future__ import annotations

from custom_components.dimplex_ble.protocol import gatt_uuid_candidates


class FakeChar:
    """A GATT characteristic with bleak's surface."""

    def __init__(self, uuid: str, properties: list[str]) -> None:
        self.uuid = uuid
        self.properties = properties
        self.descriptors: list = []


class FakeService:
    """A GATT service with bleak's surface."""

    def __init__(self, uuid: str) -> None:
        self.uuid = uuid
        self.characteristics: list[FakeChar] = []

    def get_characteristic(self, uuid: str) -> FakeChar | None:
        return next((c for c in self.characteristics if c.uuid == uuid), None)


class FakeServices:
    """A service collection with bleak's surface."""

    def __init__(self) -> None:
        self.services: dict[str, FakeService] = {}

    def add(self, address, properties=("read", "write"), *, vendor=False):
        service_id, char_id = gatt_uuid_candidates(*address)[int(vendor)]
        service = self.services.setdefault(service_id, FakeService(service_id))
        char = FakeChar(char_id, list(properties))
        service.characteristics.append(char)
        return char

    def get_service(self, uuid: str) -> FakeService | None:
        return self.services.get(uuid)

    def __iter__(self):
        return iter(self.services.values())


def heater_services() -> FakeServices:
    services = FakeServices()
    for address in (
        (3, 0x2005),
        (0, 0x1023),
        (0, 0x1006),
        (0, 0x1001),
        (0, 0x1005),
        (0, 0x1008),
        (1, 0x0008),
        (2, 0x0005),
    ):
        services.add(address)
    return services


HEATER_VALUES = {
    (3, 0x2005): b"QRAD100E",
    (0, 0x1023): b"\x15\x00",
    (0, 0x1006): bytes((5, 0, 30, 0)),
    (0, 0x1001): bytes((2, 0, 0, 0, 0, 0)),
    (0, 0x1005): b"\x00",
    (0, 0x1008): b"\x01",
    (1, 0x0008): b"\x01\xc3\x00",
    (2, 0x0005): b"\x01\x00\x00",
}
