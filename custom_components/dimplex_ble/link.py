"""One authenticated BLE link to a panel heater through its pinned proxy.

Every operation connects, pairs, runs its GATT sequence and disconnects, like
the Dimplex app: the heaters are not made for long-held Bluetooth links.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections import deque
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, NotRequired, TypedDict

from bleak.backends.characteristic import BleakGATTCharacteristic
from bleak.backends.client import BaseBleakClient
from bleak.backends.device import BLEDevice
from bleak.exc import BleakError
from habluetooth import BaseHaScanner
from homeassistant.components import bluetooth
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util
from homeassistant.util.hass_dict import HassKey

from . import ep4213, ota, responder
from .const import DOMAIN, PROXY_LINKS
from .errors import (
    BoostNotStartedError,
    CharacteristicError,
    CommandCheckError,
    HeaterNotSeenError,
    HeaterUnavailableError,
    ProxyUnavailableError,
    ResponderMissingError,
    ScheduleCheckError,
    att_error_code,
    classify_pair_error,
    pair_error_code,
)
from .protocol import (
    AWAY_MODE,
    AWAY_TEMPERATURE_MAX_C,
    AWAY_TEMPERATURE_MIN_C,
    BOOST_REMAINING,
    CLOCK,
    MAX_BOOST_DURATION,
    OTA_COMMAND_UUID,
    OTA_ENABLE,
    ROOM_TEMPERATURE,
    SCHEDULE,
    SCHEDULE_DAYS,
    SETPOINT,
    SETPOINT_RANGE,
    SNAPSHOT_FIELDS,
    TRAC,
    UI_VERSION,
    DimplexProtocolError,
    GattAddress,
    HeaterSnapshot,
    SchedulePeriod,
    UnconfirmedSchedule,
    encode_away_mode,
    encode_boost_minutes,
    encode_clock,
    encode_schedule_request,
    encode_setpoint,
    gatt_uuid_candidates,
    parse_away_mode,
    parse_boost_minutes,
    parse_clock_record,
    parse_max_boost_minutes,
    parse_schedule_day,
    parse_setpoint_range,
    parse_snapshot,
)

# Above ESPHome's esp32_ble connection_timeout (20 s by default), which bounds
# only link establishment: the proxy ends a link that never forms first, so a
# connect given up here keeps no slot. The slowest measured connect, uncached,
# took 24.8 s (proxy-capacity-benchmark.md).
CONNECT_TIMEOUT = 25.0
OTA_SUBSCRIBE_WAIT_S = 2.0
BOOST_STOP_SETTLE_S = 1.5
_GATT_ERRORS = (BleakError, TimeoutError, OSError)
_ATT_SECURITY_ERRORS = frozenset({0x05, 0x08, 0x0C, 0x0F})
# ATT Read Not Permitted, Request Not Supported, and Attribute Not Found.
_ATT_READ_REFUSALS = frozenset({0x02, 0x06, 0x0A})
# Quiet time a heater needs after a link ends before it accepts a new one.
# Evidence: reconnecting 20-23 ms after a disconnect made the heater accept and
# then drop the link within ~7 ms (HCI 0x13) or answer "Invalid handle"
# (hardware 2026-11-24 17:58:41 and 18:24:23); Dimplex's ConfigR help text tells
# users to wait about 10 s after a link ends so the product can go to sleep
# (docs/technical/research/configr-firmware-analysis.md).
HEATER_SETTLE_S = 10.0
# Connection parameters asked for once per link, in the ESPHome API's units
# (1.25 ms, 1.25 ms, events, 10 ms): a 7.5-15 ms interval, no slave latency and
# a 4 s supervision timeout. The heater asks for slave latency 4, which lets it
# skip 4 connection events per request; with these parameters the GATT part of
# a poll took 3.0 s instead of 5.2 s (proxy-capacity-benchmark.md, section 2).
CONNECTION_PARAMS = (6, 12, 0, 400)
# A refusal only costs speed, so the poll waits at most this long for the reply.
CONNECTION_PARAMS_TIMEOUT_S = 5.0

_LOGGER = logging.getLogger(__name__)


class GattDescriptorInfo(TypedDict):
    """Descriptor metadata; never reads values."""

    uuid: str
    ep4213_name: str | None


class GattCharacteristicInfo(TypedDict):
    """Characteristic metadata returned by the get_gatt_services action."""

    uuid: str
    properties: list[str]
    ep4213_name: NotRequired[str]
    descriptors: NotRequired[list[GattDescriptorInfo]]


def _characteristic_info(
    service_uuid: str, char: BleakGATTCharacteristic
) -> GattCharacteristicInfo:
    info: GattCharacteristicInfo = {
        "uuid": char.uuid,
        "properties": list(char.properties),
    }
    key = (service_uuid.lower(), char.uuid.lower())
    if name := ep4213.GATT_NAMES.get(key):
        info["ep4213_name"] = name
    if char.descriptors:
        info["descriptors"] = [
            {
                "uuid": descriptor.uuid,
                "ep4213_name": ep4213.DESCRIPTOR_NAMES.get(
                    (*key, descriptor.uuid.lower())
                ),
            }
            for descriptor in char.descriptors
        ]
    return info


class GattServiceInfo(TypedDict):
    """Service metadata returned by the get_gatt_services action."""

    uuid: str
    characteristics: list[GattCharacteristicInfo]


# Shared by every HeaterLink, config-flow links included.
SECURITY_LOCKS: HassKey[dict[str, asyncio.Lock]] = HassKey(f"{DOMAIN}_security_locks")
LINK_DOWN_TIMES: HassKey[dict[str, float]] = HassKey(f"{DOMAIN}_link_down")


def _security_lock(hass: HomeAssistant, source: str) -> asyncio.Lock:
    """Serialize SMP per proxy: the ESP serializes connects, not pairing."""
    return hass.data.setdefault(SECURITY_LOCKS, {}).setdefault(source, asyncio.Lock())


class _ProxyLinks:
    """FIFO lease on one proxy's links, so it never holds more than PROXY_LINKS.

    The proxy's reported slots cap the limit, and connections of other BLE
    devices (its slot allocations that no lease holds) lower it, never below
    one link. A waiter is woken when a lease is returned. Each lease has its
    own owner token, so a lease handed to a cleanup task stays apart from the
    heater's next one.
    """

    def __init__(self, hass: HomeAssistant, source: str) -> None:
        self._hass = hass
        self._source = source
        self._held: dict[object, str] = {}
        self._waiters: deque[tuple[object, str, asyncio.Future[None]]] = deque()

    def _limit(self) -> int:
        scanner = bluetooth.async_scanner_by_source(self._hass, self._source)
        allocations = scanner.get_allocations() if scanner is not None else None
        if allocations is None or allocations.slots <= 0:
            return PROXY_LINKS  # the proxy does not report its slots
        ours = set(self._held.values())
        others = sum(
            1 for address in allocations.allocated if address.upper() not in ours
        )
        # Never below one link: a device that keeps its connections would
        # otherwise lock every heater out. A refused connect recovers.
        return max(1, min(PROXY_LINKS, allocations.slots) - others)

    def _has_room(self) -> bool:
        return len(self._held) < self._limit()

    async def acquire(self, owner: object, address: str) -> None:
        """Wait in line for a link; a cancelled waiter leaves the line."""
        if not self._waiters and self._has_room():
            self._held[owner] = address
            return
        waiter = self._hass.loop.create_future()
        entry = (owner, address, waiter)
        self._waiters.append(entry)
        try:
            await waiter
        except asyncio.CancelledError:
            if waiter.cancelled():
                with suppress(ValueError):
                    self._waiters.remove(entry)
            else:
                self.release(owner)  # granted, but the owner gave up
            raise

    def release(self, owner: object) -> None:
        """Return ``owner``'s lease and wake the next in line."""
        del self._held[owner]
        while self._waiters and self._has_room():
            owner, address, waiter = self._waiters.popleft()
            if waiter.done():
                continue  # cancelled; acquire() is unwinding
            self._held[owner] = address
            waiter.set_result(None)


PROXY_LINK_LEASES: HassKey[dict[str, _ProxyLinks]] = HassKey(f"{DOMAIN}_proxy_links")


def _proxy_links(hass: HomeAssistant, source: str) -> _ProxyLinks:
    leases = hass.data.setdefault(PROXY_LINK_LEASES, {})
    return leases.setdefault(source, _ProxyLinks(hass, source))


async def _sleep(seconds: float) -> None:
    """Sleep seam for the settle wait."""
    await asyncio.sleep(seconds)


def _link_down_times(hass: HomeAssistant) -> dict[str, float]:
    """Monotonic time of each heater's last link-down, shared by all HeaterLinks."""
    return hass.data.setdefault(LINK_DOWN_TIMES, {})


async def _await_to_end(task: asyncio.Task[Any]) -> None:
    """Await ``task`` to its native end, then re-raise a caller cancellation.

    Disconnecting while the proxy runs SMP fails AUTH_CMPL, and IDF then deletes
    the bond (RC-2); cancelling a forming link orphans it (RC-3). A pending
    ``connect()`` or ``pair()`` must therefore never be abandoned.
    """
    cancelled = False
    while not task.done():
        try:
            await asyncio.wait((task,))
        except asyncio.CancelledError:
            cancelled = True
    if cancelled:
        if not task.cancelled():
            task.exception()  # retrieved; the caller's cancellation wins
        raise asyncio.CancelledError from None
    task.result()


def _find_characteristic(
    client: BaseBleakClient, address: GattAddress
) -> BleakGATTCharacteristic | None:
    """Find a mapped characteristic across observed UUID forms."""
    services = client.services
    if services is None:
        return None
    for service_id, characteristic_id in gatt_uuid_candidates(*address):
        service = services.get_service(service_id)
        if service is not None:
            characteristic = service.get_characteristic(characteristic_id)
            if characteristic is not None:
                return characteristic
    return None


def _selector_characteristic(
    client: BaseBleakClient, address: GattAddress
) -> BleakGATTCharacteristic | None:
    """Return a selector characteristic only when it supports read and write."""
    characteristic = _find_characteristic(client, address)
    if characteristic is None:
        return None
    properties = characteristic.properties
    if "read" not in properties or not (
        "write" in properties or "write-without-response" in properties
    ):
        return None
    return characteristic


async def _read_optional(client: BaseBleakClient, address: GattAddress) -> bytes | None:
    """Read an optional field; omit only a recognized refusal on a live link."""
    characteristic = _find_characteristic(client, address)
    if characteristic is None or "read" not in characteristic.properties:
        return None
    try:
        return bytes(await client.read_gatt_char(characteristic))
    except BleakError as err:
        if client.is_connected and att_error_code(err) in _ATT_READ_REFUSALS:
            return None
        raise


def _is_local_slow_read_error(client: BaseBleakClient, err: BleakError) -> bool:
    """Keep earlier results for a connected slow read, but not a security failure."""
    return client.is_connected and att_error_code(err) not in _ATT_SECURITY_ERRORS


async def _write(
    client: BaseBleakClient,
    address: GattAddress,
    payload: bytes,
    *,
    on_write: Callable[[], None] | None = None,
) -> None:
    """Write one present, writable characteristic."""
    characteristic = _find_characteristic(client, address)
    if characteristic is None:
        raise CharacteristicError("Characteristic was not found")
    properties = characteristic.properties
    if "write" not in properties and "write-without-response" not in properties:
        raise CharacteristicError("Characteristic is not writable")
    if on_write is not None:
        on_write()
    await client.write_gatt_char(
        characteristic, payload, response="write" in properties
    )


async def _check_away_deadline(client: BaseBleakClient, until: datetime) -> None:
    """Compare the encoded deadline to freshly sampled heater and host minutes."""
    clock = parse_clock_record(await _read_optional(client, CLOCK))
    if clock is None:
        raise CommandCheckError("away_clock_unavailable")
    heater_minute, _ = clock
    host_minute = dt_util.now().replace(second=0, microsecond=0, tzinfo=None)
    if until <= max(heater_minute, host_minute):
        raise CommandCheckError("invalid_away_until")


async def _stop_boost(
    client: BaseBleakClient, *, on_write: Callable[[], None] | None = None
) -> None:
    """Write zero and confirm the countdown after the heater's settle interval."""
    await _write(client, BOOST_REMAINING, encode_boost_minutes(0), on_write=on_write)
    await _sleep(BOOST_STOP_SETTLE_S)
    remaining = parse_boost_minutes(await _read_optional(client, BOOST_REMAINING))
    if remaining != 0:
        raise CommandCheckError("boost_not_stopped")


async def _read_selector(
    client: BaseBleakClient, address: GattAddress, selector: int | bytes
) -> bytes | None:
    """Write a read-only selector, then read the selected value."""
    characteristic = _selector_characteristic(client, address)
    if characteristic is None:
        return None
    payload = bytes((selector, 0, 0)) if isinstance(selector, int) else selector
    await client.write_gatt_char(
        characteristic, payload, response="write" in characteristic.properties
    )
    return await _read_optional(client, address)


type WeekSchedule = list[tuple[SchedulePeriod, ...] | None]
type ScheduleReadback = dict[
    int, dict[int, tuple[SchedulePeriod, ...] | UnconfirmedSchedule]
]
type ScheduleWrites = dict[int, dict[int, ScheduleWrite]]


@dataclass(frozen=True, slots=True)
class SchedulePoll:
    """Selected schedule days and whether the selector is supported."""

    schedules: dict[int, WeekSchedule]
    supported: bool


@dataclass(frozen=True, slots=True)
class ScheduleWrite:
    """Encoded day with the expected readback and any pending confirmation."""

    periods: tuple[SchedulePeriod, ...]
    payload: bytes
    unconfirmed: UnconfirmedSchedule | None = None
    expected: tuple[SchedulePeriod, ...] | None = None


async def _read_schedule_day(
    client: BaseBleakClient, programme: int, day: int
) -> tuple[SchedulePeriod, ...] | None:
    """Select one programme day, then read and decode it."""
    return parse_schedule_day(
        await _read_selector(client, SCHEDULE, encode_schedule_request(programme, day)),
        programme,
        day,
    )


async def _read_schedules(
    client: BaseBleakClient, pairs: tuple[tuple[int, int], ...]
) -> SchedulePoll:
    """Read only due programme/day pairs; an absent selector is unsupported."""
    if not pairs:
        return SchedulePoll({}, True)
    if _selector_characteristic(client, SCHEDULE) is None:
        return SchedulePoll({}, False)
    schedules: dict[int, WeekSchedule] = {}
    for programme, day in pairs:
        try:
            periods = await _read_schedule_day(client, programme, day)
        except BleakError as err:
            if not _is_local_slow_read_error(client, err):
                raise
            # A connected selector failure is local to this day; keep earlier
            # results and continue trying the remaining selectors.
            continue
        week = schedules.setdefault(programme, [None] * SCHEDULE_DAYS)
        week[day] = periods
    return SchedulePoll(schedules, True)


async def _together(tasks: list[asyncio.Task[Any]]) -> None:
    """Wait for GATT operations sent together; one failure cancels the rest.

    The proxy queues them on the link, so their round trips overlap instead of
    waiting for each other (proxy-capacity-benchmark.md, section 2).
    """
    try:
        await asyncio.gather(*tasks)
    except BaseException:
        for task in tasks:
            task.cancel()
        # The others end before the caller disconnects and returns the lease,
        # also when the caller is cancelled meanwhile (as in _await_to_end).
        cancelled = False
        while not all(task.done() for task in tasks):
            try:
                await asyncio.shield(asyncio.gather(*tasks, return_exceptions=True))
            except asyncio.CancelledError:
                cancelled = True
        if cancelled:
            raise asyncio.CancelledError from None
        raise


async def _read_room_temperatures(
    client: BaseBleakClient,
) -> tuple[bytes | None, bytes | None]:
    """Both room temperature records: one selector, so one after the other."""
    room = await _read_selector(client, ROOM_TEMPERATURE, 1)
    return room, await _read_selector(client, ROOM_TEMPERATURE, 2)


async def _read_snapshot(client: BaseBleakClient) -> HeaterSnapshot:
    """Read every mapped field on an authenticated link, all reads together."""
    plain = [
        asyncio.ensure_future(_read_optional(client, address))
        for address in SNAPSHOT_FIELDS
    ]
    rooms = asyncio.ensure_future(_read_room_temperatures(client))
    trac = asyncio.ensure_future(_read_selector(client, TRAC, 1))
    ui_version = asyncio.ensure_future(_read_selector(client, UI_VERSION, 1))
    await _together([*plain, rooms, trac, ui_version])
    values = {
        address: raw
        for address, task in zip(SNAPSHOT_FIELDS, plain, strict=True)
        if (raw := task.result()) is not None
    }
    room, lcd_temperature = rooms.result()
    if room is not None:
        values[ROOM_TEMPERATURE] = room
    return parse_snapshot(
        values,
        lcd_temperature=lcd_temperature,
        ui_version=ui_version.result(),
        trac=trac.result(),
    )


class HeaterLink:
    """Own the heater's BLE client: route, connect, pair, GATT, close."""

    def __init__(
        self,
        hass: HomeAssistant,
        address: str,
        source: str,
        passkey: str | None,
        *,
        sync_clock: bool = False,
    ) -> None:
        """Pin the link to the proxy that holds the heater's bond."""
        self._hass = hass
        self.address = address.upper()
        self.source = source
        self._passkey = int(passkey) if passkey else None
        self.sync_clock = sync_clock
        # Heater clock minus host local minute (s), from the last valid RTC read.
        self.clock_offset_s: float | None = None
        self._clock_due = False
        self._params_due = False
        self._lock = asyncio.Lock()
        self._client: BaseBleakClient | None = None
        self._scanner: BaseHaScanner | None = None
        self._closed = False
        # Serializes this link's responder arm/deliver/clear; ``_owns_responder``
        # is set only while this link's pairing holds the proxy's security lock.
        self._responder_lock = asyncio.Lock()
        self._owns_responder = False
        # This link's lease on its proxy (see _ProxyLinks), while it holds one.
        self._lease: object | None = None

    @property
    def connected(self) -> bool:
        """Return whether a link is currently held."""
        return self._client is not None and self._client.is_connected

    def route(self) -> tuple[BaseHaScanner, BLEDevice] | None:
        """Return the pinned scanner and device if it currently sees the heater."""
        scanner = bluetooth.async_scanner_by_source(self._hass, self.source)
        if scanner is None or not responder.can_route(self._hass, scanner):
            return None
        device = self._device_seen_by(scanner)
        return (scanner, device) if device is not None else None

    def _device_seen_by(self, scanner: BaseHaScanner) -> BLEDevice | None:
        """Return the device recorded by this scanner, not another proxy."""
        for seen in bluetooth.async_scanner_devices_by_address(
            self._hass, self.address
        ):
            if seen.scanner is scanner:
                return seen.ble_device
        return None

    def _log_read_failure(self, what: str, err: BaseException) -> None:
        """Log a non-fatal slow-read failure (the snapshot still succeeded)."""
        # pragma: no mutate start
        _LOGGER.debug(
            "GATT %s %s read failed att=%s %s: %s",
            self.address,
            what,
            att_error_code(err),
            type(err).__name__,
            err,
        )
        # pragma: no mutate end

    async def async_snapshot(
        self,
        settings: tuple[GattAddress, ...] = (),
        programmes: tuple[tuple[int, int], ...] = (),
    ) -> tuple[HeaterSnapshot, dict[GattAddress, bytes | None], SchedulePoll]:
        """Read the snapshot and any due schedules in one operation."""
        started = time.monotonic()
        values: dict[GattAddress, bytes | None] = {}
        schedules = SchedulePoll({}, True)
        async with self._operation("snapshot") as client:
            snapshot = await _read_snapshot(client)
            try:
                for address in settings:
                    values[address] = await _read_optional(client, address)
            except BleakError as err:
                if not _is_local_slow_read_error(client, err):
                    raise
                self._log_read_failure("settings", err)
            try:
                schedules = await _read_schedules(client, programmes)
            except BleakError as err:
                if not _is_local_slow_read_error(client, err):
                    raise
                self._log_read_failure("schedules", err)
        _LOGGER.debug(
            "GATT %s snapshot+settings ok %.2fs",
            self.address,
            time.monotonic() - started,
        )
        return snapshot, values, schedules

    async def async_write(self, address: GattAddress, payload: bytes) -> None:
        """Write one characteristic; the next refresh is the readback."""
        await self.async_write_many(((address, payload),))

    async def async_read_then_write(
        self,
        address: GattAddress,
        build: Callable[[bytes | None], bytes],
        *,
        read_back: bool = False,
    ) -> bytes | None:
        """Write ``build(current)`` in one operation and return the payload.

        With ``read_back`` it returns the record as the heater then holds it:
        the heater acknowledges writes it doesn't apply (Setback 7 degC kept
        8 degC, hardware 2026-11-25).
        """
        async with self._operation(f"update {address[0]}/0x{address[1]:04x}") as client:
            payload = build(await _read_optional(client, address))
            await _write(client, address, payload)
            if read_back:
                return await _read_optional(client, address)
        return payload

    async def async_write_many(
        self, writes: tuple[tuple[GattAddress, bytes], ...]
    ) -> None:
        """Write characteristics in order inside one operation (one connection)."""
        op = "write " + ",".join(f"{a[0]}/0x{a[1]:04x}" for a, _ in writes)
        async with self._operation(op) as client:
            for address, payload in writes:
                await _write(client, address, payload)
        _LOGGER.debug("GATT %s %s ok", self.address, op)  # pragma: no mutate

    async def async_start_boost(
        self, minutes: int, temperature_c: int, on_accepted: Callable[[int], None]
    ) -> int | None:
        """Verify a new countdown before writing its target, or return the limit."""
        if minutes == 0:
            raise DimplexProtocolError("Boost lasts 1 to 240 minutes")
        duration = encode_boost_minutes(minutes)
        target = encode_setpoint(temperature_c)
        async with self._operation("start boost") as client:
            limit = parse_max_boost_minutes(
                await _read_optional(client, MAX_BOOST_DURATION)
            )
            if limit is not None and minutes > limit:
                return limit
            prior = parse_boost_minutes(await _read_optional(client, BOOST_REMAINING))
            if prior is None:
                raise BoostNotStartedError
            await _write(client, BOOST_REMAINING, duration)
            remaining = parse_boost_minutes(
                await _read_optional(client, BOOST_REMAINING)
            )
            # A matching count proves nothing if the old countdown could have
            # produced it without accepting the write.
            if (
                not remaining
                or remaining not in (minutes, minutes - 1)
                or remaining in (prior, prior - 1)
            ):
                raise BoostNotStartedError
            on_accepted(remaining)
            await _write(client, SETPOINT, target)
        return None

    async def async_end_boost(self) -> None:
        """Stop Boost and verify a zero countdown on the same connection."""
        async with self._operation("end boost") as client:
            await _stop_boost(client)

    async def async_start_away(
        self,
        until: datetime,
        fallback_target: int,
        *,
        on_boost_stop: Callable[[], None],
    ) -> tuple[datetime, int]:
        """Validate the deadline before changing modes, then confirm Away."""
        # A routine clock sync would mutate the heater before these checks.
        async with self._operation("start away", check_clock=False) as client:
            current = parse_away_mode(await _read_optional(client, AWAY_MODE))
            target = fallback_target
            if (
                current is not None
                and AWAY_TEMPERATURE_MIN_C <= current[2] <= AWAY_TEMPERATURE_MAX_C
            ):
                target = current[2]
            payload = encode_away_mode(True, until, target)

            remaining = 0
            if _find_characteristic(client, BOOST_REMAINING) is not None:
                count = parse_boost_minutes(
                    await _read_optional(client, BOOST_REMAINING)
                )
                if count is None:
                    raise CommandCheckError("boost_state_unavailable")
                remaining = count
            await _check_away_deadline(client, until)
            if remaining:
                await _stop_boost(client, on_write=on_boost_stop)
                await _check_away_deadline(client, until)

            await _write(client, AWAY_MODE, payload)
            raw = await _read_optional(client, AWAY_MODE)
            confirmed = parse_away_mode(raw)
            if raw is None or raw[:1] != b"\x01" or confirmed is None:
                raise CommandCheckError("away_not_confirmed")
            _, effective_until, effective_target = confirmed
            if (
                effective_until is None
                or effective_until != until
                or not (
                    AWAY_TEMPERATURE_MIN_C <= effective_target <= AWAY_TEMPERATURE_MAX_C
                )
            ):
                raise CommandCheckError("away_not_confirmed")
            return effective_until, effective_target

    async def async_save_schedules(
        self,
        writes: ScheduleWrites,
        readback: ScheduleReadback,
        *,
        restore: bool,
        ensure_writable: Callable[[], None],
    ) -> None:
        """Check live days and bounds, then save and verify on the same link.

        Missing readbacks mean no write was attempted. An unconfirmed write
        carries the preceding day so retries can protect intervening changes.
        """
        async with self._operation("save schedule", check_clock=not restore) as client:
            temperatures: set[float] = set()
            checked: dict[tuple[int, int], tuple[SchedulePeriod, ...]] = {}
            blocked: str | None = None
            for programme, days in writes.items():
                observed = readback.setdefault(programme, {})
                for day, write in days.items():
                    prior = write.unconfirmed
                    if write.expected is not None or restore or prior is not None:
                        periods = await _read_schedule_day(client, programme, day)
                        if periods is None:
                            blocked = blocked or "schedule_day_unreadable"
                            continue
                        if write.expected is not None and periods != write.expected:
                            raise ScheduleCheckError("assist_schedule_changed")
                        if prior is not None:
                            if periods == write.periods:
                                observed[day] = periods
                                continue
                            if periods != prior.before:
                                blocked = blocked or "schedule_write_conflict"
                                continue
                        if restore and any(
                            not float(p.temperature_c).is_integer() for p in periods
                        ):
                            blocked = blocked or "fractional_schedule_restore"
                            continue
                        checked[programme, day] = periods
                    temperatures.update(
                        period.temperature_c for period in write.periods
                    )
            if blocked is not None:
                raise ScheduleCheckError(blocked)
            if temperatures:
                bounds = parse_setpoint_range(
                    await _read_optional(client, SETPOINT_RANGE)
                )
                if bounds is None:
                    raise ScheduleCheckError("setpoint_unavailable")
                low, high = bounds
                if any(not low <= t <= high for t in temperatures):
                    raise ScheduleCheckError("schedule_temperature_out_of_range")
            for programme, days in writes.items():
                observed = readback[programme]
                for day, write in days.items():
                    if day in observed:
                        continue
                    key = (programme, day)
                    before = (
                        checked[key]
                        if key in checked
                        else await _read_schedule_day(client, programme, day)
                    )
                    ensure_writable()
                    observed[day] = UnconfirmedSchedule(before)
                    try:
                        await _write(client, SCHEDULE, write.payload)
                    except CharacteristicError:
                        del observed[day]
                        raise
                    current = await _read_schedule_day(client, programme, day)
                    if current is not None:
                        observed[day] = current

    async def async_gatt_services(self) -> list[GattServiceInfo]:
        """Return service metadata without reading characteristic values."""
        async with self._operation("services", check_clock=False) as client:
            return [
                {
                    "uuid": service.uuid,
                    "characteristics": [
                        _characteristic_info(service.uuid, char)
                        for char in service.characteristics
                    ],
                }
                for service in client.services or ()
            ]

    async def async_capture_protocol(
        self, programme: int, day: int
    ) -> dict[str, str | None]:
        """Return allowlisted raw records without changing heater settings."""
        selector = encode_schedule_request(programme, day)
        async with self._operation("capture protocol", check_clock=False) as client:
            records = {
                name: await _read_optional(client, address)
                for name, address in (
                    ("target_temperature", SETPOINT),
                    ("setpoint_range", SETPOINT_RANGE),
                    ("max_boost_duration", MAX_BOOST_DURATION),
                    ("backlight_timeout", (2, 0x100A)),
                    ("lcd_timeout", (2, 0x100B)),
                    ("backlight_configuration", (3, 0x1022)),
                    ("backlight_level", (3, 0x1029)),
                )
            }
            records["schedule_day"] = await _read_selector(client, SCHEDULE, selector)
        return {
            name: raw.hex(" ") if raw is not None else None
            for name, raw in records.items()
        }

    async def async_flash(
        self, image: ota.Image, progress: Callable[[float], None] | None = None
    ) -> None:
        """Update the heater's firmware on a fresh link (holds the link lock).

        A connect without the service cache makes the proxy exchange the MTU
        (517; with the cache it stays 23, 800+ connects on 2026-11-25), which
        rows of ConfigR's 236 bytes need.
        """
        async with self._lock:
            client = await self._ensure_link(self._passkey, fresh=True)
            try:
                target = next(
                    (
                        char
                        for service in client.services or ()
                        for char in service.characteristics
                        if char.uuid.lower() == OTA_COMMAND_UUID
                    ),
                    None,
                )
                mtu = getattr(client, "mtu_size", 23)
                if target is None or mtu < ota.MAX_ROW + 11:
                    raise ota.UpdateError(
                        f"Update channel missing or link too small (MTU {mtu})"
                    )
                replies: asyncio.Queue[bytes] = asyncio.Queue()
                await client.start_notify(
                    target, lambda *args: replies.put_nowait(bytes(args[-1]))
                )
                await asyncio.sleep(OTA_SUBSCRIBE_WAIT_S)  # ConfigR waits 2 s

                async def set_mode(on: bool) -> None:
                    await _write(client, OTA_ENABLE, bytes((1 if on else 0,)))

                async def send(data: bytes) -> None:
                    await client.write_gatt_char(target, data, response=True)

                async def reply(wait_s: float) -> bytes:
                    # Check for link loss each second, but allow a notification
                    # already sent by the heater to arrive after disconnect.
                    deadline = asyncio.get_running_loop().time() + wait_s
                    while True:
                        if not client.is_connected:
                            with suppress(TimeoutError):
                                return await asyncio.wait_for(replies.get(), 1.0)
                            raise ota.UpdateError("The heater dropped the link")
                        left = deadline - asyncio.get_running_loop().time()
                        if left <= 0:
                            raise TimeoutError
                        with suppress(TimeoutError):
                            return await asyncio.wait_for(replies.get(), min(left, 1.0))

                # pragma: no mutate start
                _LOGGER.info(
                    "Updating %s to %s %s (MTU %d)",
                    self.address,
                    image.ep,
                    image.version,
                    mtu,
                )
                # pragma: no mutate end
                try:
                    await ota.async_flash(
                        ota.Transport(set_mode, send, reply),
                        image,
                        ota.MAX_ROW,
                        progress,
                    )
                except _GATT_ERRORS as err:
                    # A rebooting heater fails the write in flight (GATT 133
                    # after the supervision timeout, rehearsal 2026-11-25).
                    raise ota.UpdateError("The heater dropped the link") from err
            finally:
                if self._client is not None:
                    await self._disconnect("ota")

    async def async_pair(self, passkey: int | None) -> None:
        """Commission: fresh connect and pair, answering with ``passkey``.

        ``None`` only targets the responder; the PIN is armed separately while
        this pairing waits. The link stays open for the verification read.
        """
        async with self._lock:
            await self._ensure_link(passkey, fresh=True)

    async def async_close(self) -> None:
        """Close the link once; waits for any in-flight operation (incl. pair)."""
        async with self._lock:
            self._closed = True
            await self._disconnect("close")

    @asynccontextmanager
    async def _operation(
        self, op: str, *, check_clock: bool = True
    ) -> AsyncIterator[BaseBleakClient]:
        """Run one GATT sequence on the link; drop the link on any failure."""
        async with self._lock:
            client = await self._ensure_link(self._passkey, fresh=False)
            try:
                if self._params_due:
                    self._params_due = False
                    await self._set_connection_params(client)
                if check_clock and self._clock_due:
                    self._clock_due = False
                    await self._check_clock(client)
                yield client
            except _GATT_ERRORS as err:
                _LOGGER.debug(
                    "GATT %s %s failed att=%s %s: %s",
                    self.address,
                    op,
                    att_error_code(err),
                    type(err).__name__,
                    err,
                )
                await self._disconnect("gatt_error")
                raise HeaterUnavailableError(f"GATT {op} failed") from err
            except asyncio.CancelledError:
                await self._disconnect("cancelled")
                raise
            finally:
                if self._client is not None:
                    # Connect and pair already ran to their native end
                    # (RC-2/RC-3); only the finished link is released here, on
                    # every outcome (a refused write must not hold the slot).
                    await self._disconnect("done")

    async def _set_connection_params(self, client: BaseBleakClient) -> None:
        """Ask for a fast link without slave latency; a refusal costs only speed.

        Outside the proxy's security lock, so a slow reply delays no other
        heater's pairing.
        """
        set_params = getattr(client, "set_connection_params", None)
        if set_params is None:  # not a bleak-esphome client
            return
        try:
            async with asyncio.timeout(CONNECTION_PARAMS_TIMEOUT_S):
                await set_params(*CONNECTION_PARAMS)
        except _GATT_ERRORS as err:
            # pragma: no mutate start
            _LOGGER.debug(
                "CONN_PARAMS %s failed %s: %s", self.address, type(err).__name__, err
            )
            # pragma: no mutate end

    async def _check_clock(self, client: BaseBleakClient) -> None:
        """Check the RTC and, when enabled, verify any time or DST correction."""
        try:
            record = parse_clock_record(await _read_optional(client, CLOCK))
            if record is None:
                _LOGGER.debug("CLOCK %s unreadable", self.address)
                return
            heater_minute, heater_dst = record
            now = dt_util.now()
            local = now.replace(second=0, microsecond=0, tzinfo=None)
            offset = (heater_minute - local).total_seconds()
            self.clock_offset_s = offset
            if not self.sync_clock:
                return
            local_dst = bool(now.dst())
            if abs(offset) <= 60 and heater_dst == local_dst:
                return
            await _write(client, CLOCK, encode_clock(now))
            confirmed = parse_clock_record(await _read_optional(client, CLOCK))
        except (*_GATT_ERRORS, CharacteristicError, DimplexProtocolError) as err:
            # pragma: no mutate start
            _LOGGER.debug(
                "CLOCK %s check failed %s: %s", self.address, type(err).__name__, err
            )
            # pragma: no mutate end
            return
        if confirmed is None:
            # No new measurement: keep the pre-write offset.
            _LOGGER.debug("CLOCK %s readback unreadable", self.address)
            return
        heater_minute, heater_dst = confirmed
        readback_local = dt_util.now().replace(second=0, microsecond=0, tzinfo=None)
        self.clock_offset_s = (heater_minute - readback_local).total_seconds()
        # Both clocks can tick into the next minute while the write is confirmed.
        rolled_over = heater_minute == readback_local == local + timedelta(minutes=1)
        if heater_dst != local_dst or (heater_minute != local and not rolled_over):
            _LOGGER.debug("CLOCK %s readback did not confirm the write", self.address)
            return
        _LOGGER.info(
            "Set the clock of %s; it was %+d min off",
            self.address,
            round(offset / 60),
        )

    async def _ensure_link(
        self, passkey: int | None, *, fresh: bool
    ) -> BaseBleakClient:
        """Reuse a live link or connect, then pair before any GATT operation."""
        if self._closed:
            raise HeaterUnavailableError("The link is closed")
        client = self._client
        scanner = bluetooth.async_scanner_by_source(self._hass, self.source)
        if client is not None:
            # The setup flow pairs, then verifies over the same link. A
            # reconnected proxy API registers a new scanner object; a client
            # built on the old one talks to a dead API connection.
            if client.is_connected and scanner is self._scanner:
                return client
            await self._disconnect("stale")
        await self._settle()
        # The lease first: the route is looked up after any wait in line, so a
        # proxy API that reconnected meanwhile is used through its new scanner.
        await self._take_link_lease()
        try:
            return await self._route_and_connect(passkey, fresh=fresh)
        except BaseException:
            if self._client is None:  # no link came up: nothing else returns it
                self._return_link_lease()
            raise

    async def _route_and_connect(
        self, passkey: int | None, *, fresh: bool
    ) -> BaseBleakClient:
        """Resolve the pinned proxy after both the lease and security wait."""
        async with _security_lock(self._hass, self.source):
            scanner = bluetooth.async_scanner_by_source(self._hass, self.source)
            if (
                scanner is None
                or not scanner.connectable
                or scanner.connector is None
                or not responder.is_available(self._hass, self.source)
            ):
                _LOGGER.debug("PROXY_UNAVAILABLE %s via %s", self.address, self.source)
                raise ProxyUnavailableError(
                    "The pinned proxy cannot open Bluetooth connections"
                )
            if not responder.has_responder(self._hass, self.source):
                raise ResponderMissingError("The pinned proxy has no PIN responder")
            device = self._device_seen_by(scanner)
            if device is None:
                _LOGGER.debug("ROUTE_NOT_SEEN %s via %s", self.address, self.source)
                raise HeaterNotSeenError("The pinned proxy does not see the heater")
            return await self._arm_connect_pair(scanner, device, passkey, fresh=fresh)

    async def _take_link_lease(self) -> None:
        """Wait for a free link on the proxy (FIFO; see _ProxyLinks)."""
        started = time.monotonic()
        lease = object()
        await _proxy_links(self._hass, self.source).acquire(lease, self.address)
        self._lease = lease
        waited = time.monotonic() - started
        if waited > 1:
            _LOGGER.debug(
                "PROXY_LINK_WAIT %s via %s %.1fs", self.address, self.source, waited
            )

    def _return_link_lease(self) -> None:
        lease, self._lease = self._lease, None
        if lease is not None:
            _proxy_links(self._hass, self.source).release(lease)

    async def _finish_timeout_cleanup(self, scanner: BaseHaScanner) -> None:
        """Keep the original lease and security lock through the cleanup request."""
        await _await_to_end(
            self._hass.async_create_task(self._try_disconnect_after_timeout(scanner))
        )

    async def _try_disconnect_after_timeout(self, scanner: BaseHaScanner) -> None:
        """Request cleanup only on the same live proxy after an unresolved open."""
        if bluetooth.async_scanner_by_source(self._hass, self.source) is not scanner:
            return
        allocations = scanner.get_allocations()
        if (
            allocations is None
            or allocations.free == 0
            or any(address.upper() == self.address for address in allocations.allocated)
        ):
            # Missing slot data cannot rule out another owner. A tracked
            # connection is not the untracked link this action is meant for.
            return
        if await responder.async_force_disconnect(
            self._hass, self.source, self.address
        ):
            # The request may have ended the link. Respect quiet time even
            # though the proxy cannot confirm link-down for an untracked link.
            self._note_link_down()

    async def _arm_connect_pair(
        self,
        scanner: BaseHaScanner,
        device: BLEDevice,
        passkey: int | None,
        *,
        fresh: bool,
    ) -> BaseBleakClient:
        """Arm and pair while the caller owns the proxy's security lock."""
        # The heater starts SMP the moment the link is up (Security Request), so
        # the responder must target it before connect, not after (hardware
        # 2026-11-24 16:13: armed 2 s after the link, passkey request missed).
        # The proxy holds ONE responder state for all its heaters, so only the
        # pairing holding the proxy's security lock may arm or clear it.
        try:
            # A cancellation after the proxy applied the arm but before its
            # reply arrived must still clear it.
            async with self._responder_lock:
                self._owns_responder = True
                await responder.async_arm(
                    self._hass, self.source, self.address, passkey
                )
            return await self._connect_and_pair(scanner, device, fresh=fresh)
        finally:
            await _await_to_end(
                self._hass.async_create_task(
                    self._release_responder(),
                    f"dimplex_ble responder clear {self.address}",
                )
            )

    async def async_deliver_pin(self, passkey: int) -> None:
        """Arm ``passkey`` for this link's pairing that waits for its PIN.

        Only a pairing of this link that holds the proxy's security lock owns
        the shared responder; otherwise another heater's pairing may be using
        it, and arming would retarget it away from that heater (RC-2).
        """
        async with self._responder_lock:
            if not self._owns_responder:
                raise HeaterUnavailableError("No pairing of this heater is waiting")
            await responder.async_arm(self._hass, self.source, self.address, passkey)

    async def _release_responder(self) -> None:
        """Clear the responder after any PIN delivery to this pairing ended."""
        async with self._responder_lock:
            self._owns_responder = False
            await responder.async_clear(self._hass, self.source, self.address)

    async def _settle(self) -> None:
        """Wait out the heater's quiet time after its last link-down.

        Runs before the responder is armed and the proxy lock is taken, so a
        cancellation here is safe (nothing is in flight) and other heaters on
        the proxy are not blocked. A command right after a per-poll disconnect
        therefore waits up to HEATER_SETTLE_S.
        """
        last = _link_down_times(self._hass).get(self.address)
        if last is None:
            return
        remaining = HEATER_SETTLE_S - (time.monotonic() - last)
        if remaining > 0:
            _LOGGER.debug("SETTLE %s waiting %.1fs", self.address, remaining)
            await _sleep(remaining)

    def _note_link_down(self) -> None:
        """Record that this heater's link just ended (ours or the heater's)."""
        _link_down_times(self._hass)[self.address] = time.monotonic()

    async def _connect_and_pair(
        self, scanner: BaseHaScanner, device: BLEDevice, *, fresh: bool
    ) -> BaseBleakClient:
        """Connect, then run native pair() to its end; caller holds the lock."""
        assert scanner.connector is not None  # checked by route()
        client = scanner.connector.client(
            device,
            # bleak-esphome calls back on every link-down, ours included.
            disconnected_callback=lambda: self._on_disconnected(client),
            timeout=CONNECT_TIMEOUT,
        )
        _LOGGER.debug(
            "CONNECT_REQUEST %s via %s cache=%s", self.address, self.source, not fresh
        )
        started = time.monotonic()
        # Cancelling a connect while the link is forming leaves IDF 5.5.5 with a
        # "closing" GATT record and an orphan link that rejects every later
        # connect with status 133 until the proxy reboots (RC-3), so the connect
        # also runs to its native end (bounded by CONNECT_TIMEOUT).
        connect = self._hass.async_create_task(
            client.connect(pair=False, dangerous_use_bleak_cache=not fresh),
            f"dimplex_ble connect {self.address}",
        )
        try:
            await _await_to_end(connect)
        except asyncio.CancelledError:
            # _await_to_end raises only once the connect task has ended.
            if not connect.cancelled():
                if connect.exception() is None:
                    self._client, self._scanner = client, scanner
                    await self._disconnect("cancelled_after_connect")
                elif isinstance(connect.exception(), TimeoutError):
                    await self._finish_timeout_cleanup(scanner)
            raise
        except _GATT_ERRORS as err:
            _LOGGER.debug(
                "CONNECT_RESULT %s failed %.2fs %s: %s",
                self.address,
                time.monotonic() - started,
                type(err).__name__,
                err,
            )
            if isinstance(err, TimeoutError):
                await self._finish_timeout_cleanup(scanner)
            raise HeaterUnavailableError("Connect failed") from err
        _LOGGER.debug(
            "CONNECT_RESULT %s ok %.2fs", self.address, time.monotonic() - started
        )
        self._client, self._scanner = client, scanner
        try:
            await self._pair(client)
        except BaseException:
            await self._disconnect("pair_failed")
            raise
        self._clock_due = True
        self._params_due = True
        return client

    async def _pair(self, client: BaseBleakClient) -> None:
        """Run native pair() to its native end (RC-2: never abandon SMP)."""
        _LOGGER.debug("PAIR_REQUEST %s via %s", self.address, self.source)
        started = time.monotonic()
        task = self._hass.async_create_task(
            client.pair(), f"dimplex_ble pair {self.address}"
        )
        try:
            await _await_to_end(task)
        except (BleakError, TimeoutError, NotImplementedError) as err:
            _LOGGER.debug(
                "PAIR_RESULT %s failed code=%s %.2fs %s",
                self.address,
                pair_error_code(err),
                time.monotonic() - started,
                type(err).__name__,
            )
            raise classify_pair_error(err) from err
        _LOGGER.debug(
            "PAIR_RESULT %s ok %.2fs", self.address, time.monotonic() - started
        )

    async def _disconnect(self, reason: str) -> None:
        """Release the client and the link lease; the caller holds the operation lock."""
        client, self._client, self._scanner = self._client, None, None
        if client is None:
            return
        _LOGGER.debug("DISCONNECT %s reason=%s", self.address, reason)
        # A client already down had its link-down recorded by the callback.
        was_up = client.is_connected
        try:
            # To its native end, so a cancellation never returns the lease of
            # a link still up.
            await _await_to_end(
                self._hass.async_create_task(
                    client.disconnect(), f"dimplex_ble disconnect {self.address}"
                )
            )
        except _GATT_ERRORS as err:
            _LOGGER.debug(
                "DISCONNECT %s failed %s: %s", self.address, type(err).__name__, err
            )
        finally:
            if was_up:
                self._note_link_down()
            # Only now: the link is down, so a waiter never makes one too many.
            # Also after a failed disconnect: a lost lease would block the
            # proxy, while a link too many is at worst one refused connect.
            self._return_link_lease()

    def _on_disconnected(self, client: BaseBleakClient) -> None:
        """Report a link-down we did not initiate; the next operation reconnects.

        ``_disconnect`` releases the client before it disconnects, so a
        link-down of the held client was ended by the heater or the proxy.
        """
        self._note_link_down()
        if client is not self._client:
            _LOGGER.debug("DISCONNECTED %s link down (released)", self.address)
            return
        _LOGGER.debug("DISCONNECTED %s link lost", self.address)
