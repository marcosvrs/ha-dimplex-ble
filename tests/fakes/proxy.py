"""ESPHome Bluetooth proxy fakes: scanner, API client, GATT client and the bluetooth API."""

from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace
from typing import Any

from aioesphomeapi.core import APIConnectionError
from bleak.backends.device import BLEDevice
from bleak.exc import BleakError
from homeassistant.helpers import device_registry as dr
from pytest_homeassistant.common import MockConfigEntry

from custom_components.dimplex_ble.const import PASSKEY_REQUEST_EVENT
from custom_components.dimplex_ble.protocol import gatt_uuid_candidates
from custom_components.dimplex_ble.responder import (
    ARM_ACTION,
    CLEAR_ACTION,
    FORCE_DISCONNECT_ACTION,
    TARGET_ONLY,
)

from .gatt import HEATER_VALUES, FakeChar, FakeServices, heater_services
from .heater import (
    ADDRESS,
    ATT_INSUFFICIENT_AUTHENTICATION,
    SMP_CONFIRM_VALUE_FAILED,
    FakeHeater,
    gatt_failure,
    pair_failure,
)

PROXY = "14:C1:9F:21:0E:6A"
# ESP-IDF status of a refused or orphaned link (esphome-ble-findings.md, RC-3/RC-4).
GATT_CONNECT_FAILED = 133
# SMP failure reasons bleak-esphome reports for a pairing (errors.py): the
# passkey request went unanswered, or the link ended during the pairing.
SMP_TIMEOUT = 99
SMP_LINK_LOST = 102
# HCI "PIN or key missing": the heater has no key for the proxy's bond.
# Assumed from the Bluetooth spec; not captured on hardware.
HCI_KEY_MISSING = 0x06


def connect_failure(reason: str) -> BleakError:
    """A connect that did not complete, as the integration sees it."""
    return BleakError(f"Connect failed: {reason}")


class FakeClient:
    """ESPHomeClient stand-in: records every call into the shared event log.

    On a proxy that hosts FakeHeaters the link, the GATT operations and the
    pairing follow the heater model; on any other proxy the old single-heater
    byte map (``proxy.values`` / ``proxy.services``) answers.
    """

    def __init__(self, proxy: FakeProxy, device: BLEDevice, **kwargs: Any) -> None:
        self.proxy = proxy
        self.device = device
        self.disconnected_callback = kwargs["disconnected_callback"]
        self.timeout = kwargs["timeout"]
        self.is_connected = False
        self.services: FakeServices | None = None
        self.cached = True
        self.notify: dict[str, Any] = {}
        self.heater: FakeHeater | None = None
        self._holds_link = False
        # The link's encryption, started by the heater as the link opens.
        self._security: asyncio.Task[None] | None = None
        proxy.clients.append(self)

    @property
    def mtu_size(self) -> int:
        """bleak-esphome: a connect without the cache exchanges the MTU."""
        return 23 if self.cached else self.proxy.fresh_mtu

    async def start_notify(self, char: FakeChar, callback: Any) -> None:
        self.events.append(("notify", char.uuid))
        self.notify[char.uuid] = callback

    def notify_from_heater(self, uuid: str, data: bytes) -> None:
        self.notify[uuid](bytearray(data))

    @property
    def events(self) -> list[Any]:
        return self.proxy.events

    async def connect(self, pair: bool, dangerous_use_bleak_cache: bool) -> None:
        self.events.append(("connect", pair, dangerous_use_bleak_cache))
        self.cached = dangerous_use_bleak_cache
        address = self.device.address
        try:
            if self.proxy.connect_gate is not None:
                self.proxy.connect_held.set()
                await self.proxy.connect_gate
        except asyncio.CancelledError:
            # Giving up a connect while the link forms orphans it in the controller.
            self.proxy.leak_link(address)
            raise
        if self.proxy.connect_error is not None:
            raise self.proxy.connect_error
        if self.proxy.heaters:
            self.heater = self.proxy.open_link(
                address, cached=dangerous_use_bleak_cache
            )
            self._holds_link = True
            self.services = self.heater.services
            if self.heater is not None:
                self._security = self.proxy.start_security(self.heater)
        else:
            self.services = self.proxy.services
        self.is_connected = True

    async def pair(self) -> None:
        self.events.append("pair_start")
        try:
            if self.proxy.pair_gate is not None:
                await self.proxy.pair_gate
            if self.proxy.pair_errors:
                raise self.proxy.pair_errors.pop(0)
            if self._security is not None:
                await self._await_security(self._security)
        finally:
            self.events.append("pair_end")

    @staticmethod
    async def _await_security(security: asyncio.Task[None]) -> None:
        """Wait for the link's encryption; cancelling pair() does not stop it."""
        try:
            await asyncio.shield(security)
        except asyncio.CancelledError:
            if not security.cancelled():
                raise
            raise pair_failure(SMP_LINK_LOST) from None

    async def disconnect(self) -> None:
        self.events.append("disconnect")
        if self.proxy.disconnect_gate is not None:
            await self.proxy.disconnect_gate
        self.is_connected = False
        self._release_link()
        if self.proxy.disconnect_error is not None:
            raise self.proxy.disconnect_error

    def link_lost(self) -> None:
        """The heater or the proxy ended the link: tell the integration."""
        if not self.is_connected:
            return
        self.is_connected = False
        self._release_link()
        self.disconnected_callback()

    def _release_link(self) -> None:
        if self._security is not None:
            self._security.cancel()
        if self._holds_link:
            self._holds_link = False
            self.proxy.close_link(self.device.address, self.heater)

    def _address(self, char: FakeChar) -> tuple[int, int] | None:
        addresses = (
            self.heater.addresses if self.heater is not None else self.proxy.values
        )
        return next(
            (
                address
                for address in addresses
                if char.uuid in {pair[1] for pair in gatt_uuid_candidates(*address)}
            ),
            None,
        )

    def _begin_operation(self) -> None:
        """A heater's GATT operation needs a live, bonded link."""
        heater = self.heater
        if heater is None:
            return
        if not self.is_connected:
            raise BleakError("Not connected")
        if not heater.link_survives_operation():
            self.link_lost()
            raise BleakError("Not connected")
        if not self.proxy.bonded_on_both_sides(heater):
            raise gatt_failure(ATT_INSUFFICIENT_AUTHENTICATION)

    async def _in_flight(self) -> None:
        """One GATT operation's round trip: ``gatt_turns`` loop turns."""
        proxy = self.proxy
        proxy.in_flight += 1
        proxy.peak_in_flight = max(proxy.peak_in_flight, proxy.in_flight)
        try:
            for _ in range(proxy.gatt_turns):
                await asyncio.sleep(0)
        finally:
            proxy.in_flight -= 1

    async def set_connection_params(
        self,
        min_interval: int,
        max_interval: int,
        latency: int,
        timeout: int,  # noqa: ASYNC109 (the bleak-esphome signature)
    ) -> None:
        self.events.append(
            ("connection_params", min_interval, max_interval, latency, timeout)
        )
        if self.proxy.connection_params_gate is not None:
            await self.proxy.connection_params_gate
        if self.proxy.connection_params_error is not None:
            raise self.proxy.connection_params_error

    async def read_gatt_char(self, char: FakeChar) -> bytearray:
        self.events.append(("read", char.uuid))
        if self.proxy.read_error is not None:
            raise self.proxy.read_error
        failure = self.proxy.read_failures.get(self._address(char))
        if failure is not None:
            error, drops_link = failure
            if drops_link:
                self.link_lost()  # supervision timeout during this read
            raise error
        if self.proxy.read_gate is not None:
            try:
                await self.proxy.read_gate
            except asyncio.CancelledError:
                # A cancelled read may take a while to unwind (its API request).
                if self.proxy.read_unwind_gate is not None:
                    await self.proxy.read_unwind_gate
                self.events.append(("read_unwound", char.uuid))
                raise
        await self._in_flight()
        self._begin_operation()
        address = self._address(char)
        if self.heater is not None:
            assert address is not None
            return bytearray(self.heater.read(address))
        return bytearray(self.proxy.values.get(address, b""))

    async def write_gatt_char(self, char: FakeChar, data: bytes, response: bool):
        self.events.append(("write", char.uuid, bytes(data), response))
        await self._in_flight()
        self._begin_operation()
        address = self._address(char)
        if self.heater is not None:
            assert address is not None
            self.heater.write(address, bytes(data))
        else:
            schedule = (0, 0x1002)
            if schedule in self.proxy.values and address == schedule:
                if data[0] == 1 and self.proxy.saves_schedules:
                    # [1, p, d, ...] saves that day; it reads back with byte 0 = 0.
                    self.proxy.schedule[(data[1], data[2])] = b"\x00" + bytes(data[1:])
                # The heater returns the (programme, day) record a [0, p, d] write selects.
                self.proxy.values[schedule] = self.proxy.schedule.get(
                    (data[1], data[2]), bytes(31)
                )
        if self.proxy.on_write is not None:
            self.proxy.on_write(address, bytes(data))


class FakeScanner:
    """habluetooth scanner stand-in whose connector builds FakeClients.

    ``allocated`` and ``free`` are the connection slots bleak-esphome reports;
    ``free`` is None when the proxy does not report them.
    """

    def __init__(self, proxy: FakeProxy, *, slots: int = 3) -> None:
        self._proxy = proxy
        self.sighting_time: float | None = None
        self.source = proxy.source
        self.name = f"proxy {proxy.source}"
        self.slots = slots
        self.free: int | None = slots
        self.allocated: list[str] = []
        self.connector = SimpleNamespace(
            client=lambda device, **kwargs: FakeClient(proxy, device, **kwargs)
        )

    @property
    def connectable(self) -> bool:
        return self._proxy.connectable

    @property
    def discovered_device_timestamps(self) -> dict[str, float]:
        seen = time.monotonic() if self.sighting_time is None else self.sighting_time
        return dict.fromkeys(self._proxy.heaters or (ADDRESS,), seen)

    def get_allocations(self):
        if self.free is None:
            return None
        return SimpleNamespace(
            slots=self.slots, free=self.free, allocated=list(self.allocated)
        )

    def take_slot(self, label: str) -> None:
        self.allocated.append(label)
        if self.free is not None:
            self.free -= 1

    def release_slot(self, label: str) -> None:
        if label in self.allocated:
            self.allocated.remove(label)
            if self.free is not None:
                self.free += 1


class FakeApiClient:
    """aioesphomeapi APIClient stand-in recording executed actions."""

    def __init__(self, proxy: FakeProxy) -> None:
        self.proxy = proxy
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def execute_service(self, service, data):
        if not self.proxy.api_connected:
            raise APIConnectionError("not connected")
        self.calls.append((service.name, dict(data)))
        self.proxy.events.append(("action", service.name, dict(data)))
        if service.name == ARM_ACTION:
            self.proxy.arm(data["address"], data["passkey"])
            if self.proxy.on_arm is not None:
                self.proxy.on_arm(data)
        elif service.name == CLEAR_ACTION:
            self.proxy.clear()
        elif service.name == FORCE_DISCONNECT_ACTION:
            if self.proxy.force_disconnect_gate is not None:
                await self.proxy.force_disconnect_gate
            self.proxy.force_disconnect(data["address"])


class FakeProxy:
    """One ESPHome Bluetooth proxy: config entry runtime data plus scanner.

    Two ways to use it. The old way: ``values``/``services`` are the byte map of
    one heater at any address. The new way: ``add_heater`` hosts stateful
    FakeHeaters by address, and slots, pairing and leaked links follow.

    A bond has two sides: ``bonds`` holds the heater addresses this proxy keeps
    keys for, and each heater's ``bonded`` the proxies it keeps keys for. The
    heater starts encryption as the link opens (heater-firmware-ghidra.md), so
    the PIN must be armed before connect. A failed or overlapping encryption
    deletes the proxy's side of the bond, as with ESP-IDF's
    ``CONFIG_BT_BLE_SMP_REMOVE_BOND_ON_PAIR_FAIL_AS_CENTRAL``
    (proxy-capacity-benchmark.md, section 4).

    ``connection_slots`` bounds simultaneous links. ``uncached_link_limit`` is
    the ESP32-S3 controller limit: with that many links up, a connect without
    the GATT cache is refused (None for a classic ESP32).
    """

    def __init__(
        self,
        source: str = PROXY,
        *,
        responder: bool = True,
        force_disconnect: bool = False,
        connection_slots: int = 3,
        uncached_link_limit: int | None = 2,
    ) -> None:
        self.source = source
        self.events: list[Any] = []
        self.clients: list[FakeClient] = []
        self.heaters: dict[str, FakeHeater] = {}
        self.bonds: set[str] = set()
        # Most links the controller held at once, and heaters it refuses.
        self.peak_links = 0
        self.refused: set[str] = set()
        self.uncached_link_limit = uncached_link_limit
        # Loop turns one encryption takes (0.45 s on hardware); above 0, a
        # second connect on the proxy can overlap it.
        self.encryption_turns = 0
        # Encryption of links the proxy no longer tracks, by heater address.
        self._leaked_security: dict[str, asyncio.Task[None]] = {}
        self._securing: str | None = None
        # The responder's single state: (heater address, armed PIN or None).
        self.armed: tuple[str, int | None] | None = None
        self._pin_armed = asyncio.Event()
        # Set by FakeBluetooth.add: advertisements and passkey requests need it.
        self.bluetooth: FakeBluetooth | None = None
        self.services = heater_services()
        self.values = dict(HEATER_VALUES)
        # (programme, day) -> 31-byte schedule record, once 0/0x1002 is added.
        self.schedule: dict[tuple[int, int], bytes] = {}
        self.saves_schedules = True
        # Called with (address, payload) after every write, to emulate a device.
        self.on_write: Any = None
        self.connect_error: BaseException | None = None
        self.connect_gate: asyncio.Future[None] | None = None
        # Set when a connect reaches the held ``connect_gate``.
        self.connect_held = asyncio.Event()
        self.pair_errors: list[BaseException] = []
        self.pair_gate: asyncio.Future[None] | None = None
        self.read_error: BaseException | None = None
        # Reads of one characteristic that fail (see fail_read); others are fine.
        self.read_failures: dict[tuple[int, int], tuple[BaseException, bool]] = {}
        # Loop turns each GATT read or write takes; above 0, operations sent
        # together overlap, and peak_in_flight counts how many did at most.
        self.read_unwind_gate: asyncio.Future[None] | None = None
        self.gatt_turns = 0
        self.in_flight = 0
        self.peak_in_flight = 0
        self.connection_params_error: BaseException | None = None
        self.connection_params_gate: asyncio.Future[None] | None = None
        self.read_gate: asyncio.Future[None] | None = None
        self.disconnect_error: BaseException | None = None
        self.disconnect_gate: asyncio.Future[None] | None = None
        self.force_disconnect_gate: asyncio.Future[None] | None = None
        self.api_connected = True
        self.on_arm = None
        self.sees_heater = True
        # A passive scanner hears advertisements but cannot hold a connection.
        self.connectable = True
        self.fresh_mtu = 517
        self.rssi = -60
        self.entry_id = f"esphome_{source}"
        self.scanner = FakeScanner(self, slots=connection_slots)
        # What the controller can hold, whatever the proxy reports.
        self.controller_links_limit = connection_slots
        self.api = FakeApiClient(self)
        names = [ARM_ACTION, CLEAR_ACTION] if responder else []
        if force_disconnect:
            names.append(FORCE_DISCONNECT_ACTION)
        self.runtime = SimpleNamespace(
            client=self.api,
            services={
                key: SimpleNamespace(name=name, key=key)
                for key, name in enumerate(names)
            },
            available=True,
            device_info=SimpleNamespace(bluetooth_mac_address=source, mac_address="x"),
        )

    @property
    def connection_slots(self) -> int:
        return self.scanner.slots

    @connection_slots.setter
    def connection_slots(self, slots: int) -> None:
        self.scanner.slots = slots
        self.scanner.free = slots - len(self.scanner.allocated)

    def fail_read(
        self,
        address: tuple[int, int],
        error: BaseException,
        *,
        drops_link: bool = False,
    ) -> None:
        """Make every read of ``address`` raise ``error``; the rest still work.

        With ``drops_link`` the link also ends during that read. ``heal_read``
        undoes it. Unlike ``read_error`` (every read fails), this isolates one
        characteristic, as a heater that errors on a single record does.
        """
        self.read_failures[address] = (error, drops_link)

    def heal_read(self, address: tuple[int, int]) -> None:
        """Let reads of ``address`` succeed again."""
        self.read_failures.pop(address, None)

    def reconnect_api(self) -> None:
        """Simulate an API reconnect: ESPHome registers a new scanner object."""
        old = self.scanner

        def dead_api(device: BLEDevice, **kwargs: Any) -> FakeClient:
            raise BleakError("the old API connection is closed")

        old.connector = SimpleNamespace(client=dead_api)
        self.scanner = FakeScanner(self, slots=old.slots)
        self.scanner.free = old.free
        self.scanner.allocated = list(old.allocated)

    @property
    def actions(self) -> list[tuple[str, dict[str, Any]]]:
        return self.api.calls

    # --- Hosted heaters ----------------------------------------------------

    def add_heater(self, heater: FakeHeater) -> FakeHeater:
        """Put a heater in this proxy's range, found by its address.

        A heater built ``bonded_with`` this proxy is bonded on both sides.
        """
        self.heaters[heater.address] = heater
        if self.source in heater.bonded:
            self.bonds.add(heater.address)
        return heater

    def bond_with(self, heater: FakeHeater) -> None:
        """Both sides keep the keys of an earlier pairing."""
        heater.bonded.add(self.source)
        self.bonds.add(heater.address)

    def bonded_on_both_sides(self, heater: FakeHeater) -> bool:
        return heater.address in self.bonds and self.source in heater.bonded

    def hears(self, address: str) -> bool:
        """Whether this proxy's scanner reports ``address`` right now."""
        if not self.sees_heater:
            return False
        if not self.heaters:
            return True
        heater = self.heaters.get(address)
        return heater is not None and heater.advertising

    def occupy_slot(self, name: str) -> None:
        """Another BLE device's connection uses one of this proxy's slots."""
        self.scanner.take_slot(name)

    def release_slot(self, name: str) -> None:
        self.scanner.release_slot(name)

    def restart(self) -> None:
        """Reboot: every link ends, leaked ones too; bonds survive in the heaters."""
        for client in list(self.clients):
            client.link_lost()
        for heater in self.heaters.values():
            if heater.linked_source == self.source:
                self.close_link(heater.address, heater)
        self.scanner.allocated.clear()
        if self.scanner.free is not None:
            self.scanner.free = self.scanner.slots
        self.armed = None

    def open_link(self, address: str, *, cached: bool) -> FakeHeater | None:
        """Take a slot and connect, or fail the way bleak-esphome does.

        Returns the hosted heater, or None on a proxy using the old byte map.
        """
        heater = self.heaters.get(address)
        if self.heaters and (heater is None or not heater.advertising):
            raise connect_failure("the heater is not connectable")
        if address in self.refused:
            raise connect_failure(f"status {GATT_CONNECT_FAILED}")
        scanner = self.scanner
        # slots == 0: the proxy does not report its slots (habluetooth).
        if scanner.slots > 0 and scanner.free is not None and scanner.free <= 0:
            raise connect_failure("no free connection slot")
        # The controller counts the links ESPHome no longer tracks too.
        controller_links = self.links
        if controller_links >= self.controller_links_limit:
            raise connect_failure(f"status {GATT_CONNECT_FAILED}")
        if (
            not cached
            and self.uncached_link_limit is not None
            and controller_links >= self.uncached_link_limit
        ):
            raise connect_failure(f"status {GATT_CONNECT_FAILED}")
        if heater is not None:
            heater.open_link(self.source)
        scanner.take_slot(address)
        self.peak_links = max(self.peak_links, self.links)
        return heater

    @property
    def links(self) -> int:
        """Links the controller holds now, tracked or leaked."""
        return len(self.scanner.allocated) + self.leaked_links

    def close_link(self, address: str, heater: FakeHeater | None = None) -> None:
        """A link ended (either side): free the slot, the heater advertises again."""
        self.scanner.release_slot(address)
        if (leaked := self._leaked_security.pop(address, None)) is not None:
            leaked.cancel()
        if heater is None:
            return
        heater.close_link()
        if self.bluetooth is not None:
            self.bluetooth.hass.loop.call_soon(
                self.bluetooth.advertise, self.source, address
            )

    @property
    def leaked_links(self) -> int:
        """Links the controller holds that ESPHome does not track or report."""
        tracked = set(self.scanner.allocated)
        return sum(
            1
            for heater in self.heaters.values()
            if heater.linked_source == self.source and heater.address not in tracked
        )

    def leak_link(self, address: str) -> None:
        """A cancelled connect leaves a link the proxy does not track."""
        heater = self.heaters.get(address)
        if heater is not None and heater.linked_source is None:
            heater.open_link(self.source)
            # The heater encrypts this link as it would any other.
            self._leaked_security[address] = self.start_security(heater)

    def force_disconnect(self, address: str) -> None:
        """``dimplex_force_disconnect``: drop any link to ``address``.

        Like ``esp_ble_gap_disconnect`` in the firmware, it ends a link ESPHome
        tracks too; bleak-esphome then reports the link-down.
        """
        for client in list(self.clients):
            if client.is_connected and client.device.address == address:
                client.link_lost()
                return
        heater = self.heaters.get(address)
        if heater is not None and heater.linked_source == self.source:
            self.close_link(address, heater)

    # --- PIN responder -----------------------------------------------------

    def arm(self, address: str, passkey: int) -> None:
        """``dimplex_pin_arm``: target a heater; a PIN below one million answers."""
        pin = None if passkey == TARGET_ONLY else passkey
        self.armed = (address, pin)
        self._pin_armed.set()

    def clear(self) -> None:
        """``dimplex_pin_clear``: the responder targets no heater."""
        self.armed = None
        self._pin_armed.set()

    def _targets(self, address: str) -> bool:
        return self.armed is not None and self.armed[0] == address

    def _armed_pin(self, address: str) -> int | None:
        if self.armed is None or self.armed[0] != address:
            return None
        return self.armed[1]

    def start_security(self, heater: FakeHeater) -> asyncio.Task[None]:
        """The heater opens encryption on a new link (``esp_ble_set_encryption``)."""
        task = asyncio.ensure_future(self._secure(heater))
        # pair() reports the outcome; a link closed before pair() just drops it.
        task.add_done_callback(lambda done: done.cancelled() or done.exception())
        return task

    async def _secure(self, heater: FakeHeater) -> None:
        address = heater.address
        if self._securing is not None:
            # A second encryption while one runs fails and costs its bond.
            self.bonds.discard(address)
            raise pair_failure(SMP_TIMEOUT)
        self._securing = address
        try:
            for _ in range(self.encryption_turns):
                await asyncio.sleep(0)
            if address in self.bonds:
                if self.source in heater.bonded:
                    return
                self.bonds.discard(address)
                raise pair_failure(HCI_KEY_MISSING)
            await self._pair_with_passkey(heater)
        finally:
            self._securing = None

    async def _pair_with_passkey(self, heater: FakeHeater) -> None:
        """A new pairing: the heater shows its PIN and asks for the passkey.

        Only a responder that targets this heater answers; a target without a
        PIN sends the passkey request to Home Assistant and waits for the PIN.
        """
        address = heater.address
        if not self._targets(address):
            raise pair_failure(SMP_TIMEOUT)
        if self._armed_pin(address) is None and self.bluetooth is not None:
            self.bluetooth.passkey_request(self, address)
        while (pin := self._armed_pin(address)) is None:
            if not self._targets(address):
                raise pair_failure(SMP_TIMEOUT)
            self._pin_armed.clear()
            await self._pin_armed.wait()
        if not heater.accepts_pin(pin):
            raise pair_failure(SMP_CONFIRM_VALUE_FAILED)
        self.bond_with(heater)


class FakeBluetooth:
    """Patches HA's bluetooth API and the ESPHome entry lookup with FakeProxies."""

    def __init__(self, hass, monkeypatch) -> None:
        self.hass = hass
        self.proxies: list[FakeProxy] = []
        monkeypatch.setattr(
            "custom_components.dimplex_ble.config_flow.ADVERTISEMENT_WAIT", 0.05
        )
        monkeypatch.setattr(
            "custom_components.dimplex_ble.config_flow.DISCOVERY_WINDOW", 0.05
        )
        self.callbacks: list[Any] = []
        # Set when an advertisement callback is registered.
        self.registered = asyncio.Event()
        # (address, connectable) of every async_scanner_devices_by_address call.
        self.address_lookups: list[tuple[str, bool]] = []
        monkeypatch.setattr(
            "homeassistant.components.bluetooth.async_scanner_by_source",
            self.scanner_by_source,
        )
        monkeypatch.setattr(
            "homeassistant.components.bluetooth.async_scanner_devices_by_address",
            self.devices_by_address,
        )
        monkeypatch.setattr(
            "homeassistant.components.bluetooth.async_register_advertisement_callback",
            self.register_advertisement_callback,
        )
        monkeypatch.setattr(
            "homeassistant.components.bluetooth.async_current_scanners",
            self.current_scanners,
        )
        loaded_entries = hass.config_entries.async_loaded_entries
        monkeypatch.setattr(
            hass.config_entries,
            "async_loaded_entries",
            lambda domain: (
                [
                    SimpleNamespace(entry_id=proxy.entry_id, runtime_data=proxy.runtime)
                    for proxy in self.proxies
                ]
                if domain == "esphome"
                else loaded_entries(domain)
            ),
        )

    def add(self, proxy: FakeProxy | None = None) -> FakeProxy:
        proxy = proxy or FakeProxy()
        proxy.bluetooth = self
        self.proxies.append(proxy)
        return proxy

    def current_scanners(self, hass):
        assert hass is self.hass, "bluetooth lookups need the running hass"
        return [proxy.scanner for proxy in self.proxies]

    def scanner_by_source(self, hass, source):
        assert hass is self.hass, "bluetooth lookups need the running hass"
        return next((p.scanner for p in self.proxies if p.source == source), None)

    def devices_by_address(self, hass, address, connectable=True):
        assert hass is self.hass, "bluetooth lookups need the running hass"
        self.address_lookups.append((address, connectable))
        if address != address.upper():
            return []  # habluetooth keys devices by the upper-case address
        return [
            SimpleNamespace(
                scanner=p.scanner,
                ble_device=BLEDevice(
                    address, "AM6532", {"source": p.source, "address_type": 0}
                ),
                advertisement=SimpleNamespace(rssi=p.rssi),
            )
            for p in self.proxies
            if p.hears(address) and (p.connectable or not connectable)
        ]

    def register_advertisement_callback(self, hass, callback, address):
        """habluetooth: fire on every advertisement from ``address``."""
        assert hass is self.hass, "bluetooth lookups need the running hass"
        registration = (callback, address)
        self.callbacks.append(registration)
        self.registered.set()
        # A heater no link holds advertises continuously: every proxy that
        # can hear it reports it shortly after anyone starts listening.
        for proxy in self.proxies:
            if proxy.hears(address):
                self.hass.loop.call_soon(self.advertise, proxy.source, address)
        return lambda: self.callbacks.remove(registration)

    def advertise(
        self, source: str, address: str = ADDRESS, *, observed_at: float | None = None
    ) -> None:
        """One advertisement heard by ``source``, identical data included.

        Like habluetooth, the scanner records the sighting first (what
        async_scanner_devices_by_address reads), then the manager runs the
        per-advertisement callbacks before updating its own history.
        """
        proxy = next((p for p in self.proxies if p.source == source), None)
        if proxy is not None:
            proxy.sees_heater = True
        for callback, registered in list(self.callbacks):
            if registered == address:
                callback(
                    SimpleNamespace(
                        source=source,
                        address=address,
                        connectable=proxy is not None and proxy.connectable,
                        time=time.monotonic() if observed_at is None else observed_at,
                    )
                )

    def device_id(self, proxy: FakeProxy) -> str:
        """The device ESPHome registers for the proxy's config entry."""
        if self.hass.config_entries.async_get_entry(proxy.entry_id) is None:
            MockConfigEntry(domain="esphome", entry_id=proxy.entry_id).add_to_hass(
                self.hass
            )
        return (
            dr.async_get(self.hass)
            .async_get_or_create(
                config_entry_id=proxy.entry_id,
                identifiers={("esphome", proxy.source)},
            )
            .id
        )

    def passkey_request(
        self, proxy: FakeProxy, address: str = ADDRESS, device_id: str | None = None
    ) -> None:
        """The firmware's event: the heater asked this proxy for the passkey."""
        self.hass.bus.async_fire(
            PASSKEY_REQUEST_EVENT,
            {
                "address": address,
                "device_id": device_id or self.device_id(proxy),
            },
        )
