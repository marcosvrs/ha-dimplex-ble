"""A stateful model of one Dimplex panel heater's GATT contract and pairing."""

from __future__ import annotations

from collections.abc import Iterable
from datetime import datetime, time
from types import SimpleNamespace

from bleak.exc import BleakError
from homeassistant.util import dt as dt_util

from .gatt import FakeServices

ADDRESS = "AA:BB:CC:DD:EE:20"
PIN = "012345"

# GATT addresses (group, characteristic), docs/technical/protocol.md "Characteristic reference".
GattAddress = tuple[int, int]
CLOCK: GattAddress = (0, 0x0006)
HEATING_MODE: GattAddress = (0, 0x1001)
SCHEDULE: GattAddress = (0, 0x1002)
DISPLAY_UNIT: GattAddress = (0, 0x1005)
SETPOINT_RANGE: GattAddress = (0, 0x1006)
OPEN_WINDOW_DETECTION: GattAddress = (0, 0x1007)
PREEMPTIVE_HEATING: GattAddress = (0, 0x1008)
ADVANCE_HEATING: GattAddress = (0, 0x100D)
ERROR_STATUS: GattAddress = (0, 0x1011)
SETBACK: GattAddress = (0, 0x1016)
SETPOINT: GattAddress = (0, 0x1023)
BOOST_REMAINING: GattAddress = (0, 0x1027)
BOOST_TEMPERATURE: GattAddress = (0, 0x1028)
AWAY_MODE: GattAddress = (0, 0x102A)
TRAC: GattAddress = (1, 0x0002)
ROOM_TEMPERATURE: GattAddress = (1, 0x0008)
SOUND: GattAddress = (2, 0x0005)
ROOM_TEMPERATURE_OFFSET: GattAddress = (2, 0x1019)
POWER_LOADING: GattAddress = (3, 0x000A)
UI_VERSION: GattAddress = (3, 0x2001)
HEATER_TYPE: GattAddress = (3, 0x2005)
RF_VERSION: GattAddress = (3, 0x2009)
PRODUCT_CODE: GattAddress = (3, 0x200A)

# protocol.md "Boost": the heater ignores a length above 240 minutes.
BOOST_MAX_MINUTES = 240

# protocol.md "Heating mode and presets": byte 0 is the mode, byte 1 the programme
# while byte 0 is 01. Stored modes only; Boost and Away are shown over them.
_MODE_PAYLOADS = {
    "manual": bytes.fromhex("020000000000"),
    "eco": bytes.fromhex("030000000000"),
    "frost_protect": bytes.fromhex("040000000000"),
    "user_timer": bytes.fromhex("010300000000"),
    "home_all_day": bytes.fromhex("010200000000"),
    "out_all_day": bytes.fromhex("010100000000"),
}
_MODE_BY_BYTE = {1: "user_timer", 2: "manual", 3: "eco", 4: "frost_protect"}
_PROGRAMME_BY_BYTE = {1: "out_all_day", 2: "home_all_day", 3: "user_timer"}

# ATT errors the heater answers with.
ATT_INVALID_HANDLE = 0x01
ATT_INSUFFICIENT_AUTHENTICATION = 0x05
ATT_WRITE_NOT_PERMITTED = 0x03
ATT_INVALID_ATTRIBUTE_LENGTH = 0x0D
# SMP "confirm value failed": what a wrong PIN produced on hardware (errors.py).
SMP_CONFIRM_VALUE_FAILED = 81

# Characteristics the integration may only read.
_READ_ONLY = frozenset(
    {HEATER_TYPE, PRODUCT_CODE, RF_VERSION, POWER_LOADING, ERROR_STATUS}
)


def pair_failure(code: int) -> BleakError:
    """The exact error bleak-esphome 4.0.0 raises for a failed pairing."""
    return BleakError(f"Pairing failed due to error: {code}")


def gatt_failure(att: int) -> BleakError:
    """A GATT error carrying the ATT status in ``__cause__`` like bleak-esphome."""
    cause = Exception(f"GATT error {att}")
    cause.error = SimpleNamespace(error=att)  # type: ignore[attr-defined]
    err = BleakError(str(cause))
    err.__cause__ = cause
    return err


def _whole_degrees(raw: bytes) -> int:
    """protocol.md 0/0x1023 and 0/0x1028: [degC, 0]; anything else is a bad write."""
    assert raw[1] == 0, f"not a [degC, 0] temperature: {raw.hex()}"
    return raw[0]


def _temperature_record(selector: int, celsius: float) -> bytes:
    """``[selector, whole degC, tenths]``, the selected temperature read."""
    tenths = round(celsius * 10)
    return bytes((selector, tenths // 10, tenths % 10))


class FakeHeater:
    """One heater: registers, selector reads, schedule, bonds and injected faults.

    Every value is stored as the bytes the real heater holds and decoded here with
    literal layouts from docs/technical/ (never from the integration's code), so
    a wrong wire encoding in the integration fails the tests. Reads return what
    the last write left, except Boost minutes, which count down.
    """

    def __init__(
        self,
        address: str = ADDRESS,
        *,
        pin: str = PIN,
        preset: str = "manual",
        target_temperature: int = 21,
        room_temperature: float = 19.5,
        away: bool = False,
        boost_minutes: int = 0,
        sound: bool = True,
        bonded_with: Iterable[str] = (),
    ) -> None:
        self.address = address
        self.pin = pin
        # Proxy sources whose bond the heater holds; any other link must pair.
        self.bonded: set[str] = set(bonded_with)
        # A heater with a link up does not advertise (it does again after).
        self.advertising = True
        # The proxy source holding the link, tracked or leaked.
        self.linked_source: str | None = None
        self._ops_until_drop: int | None = None
        self._reject_next_write = False
        self.registers: dict[GattAddress, bytes] = {
            HEATER_TYPE: b"QRAD100E",
            PRODUCT_CODE: b"AM6532",
            RF_VERSION: b"\x02\x00",
            POWER_LOADING: (1000).to_bytes(2, "little") + b"\x00\x00",
            SETPOINT: bytes((target_temperature, 0)),  # protocol.md 0/0x1023: [degC, 0]
            SETPOINT_RANGE: bytes((5, 0, 30, 0)),
            ERROR_STATUS: b"\x00\x00",
            HEATING_MODE: _MODE_PAYLOADS[preset],
            OPEN_WINDOW_DETECTION: bytes(9),
            PREEMPTIVE_HEATING: b"\x01",
            # protocol.md "Away": [active, year-2000, month, day, minute, hour, degC].
            AWAY_MODE: bytes((int(away), 26, 12, 24, 0, 12, 7)),
            DISPLAY_UNIT: b"\x00",
            ADVANCE_HEATING: b"\x00",
            BOOST_REMAINING: boost_minutes.to_bytes(2, "little"),  # protocol.md "Boost"
            BOOST_TEMPERATURE: bytes((22, 0)),  # protocol.md 0/0x1028: [degC, 0]
            SETBACK: bytes((0, 15)),
            ROOM_TEMPERATURE_OFFSET: b"\x00",
            # protocol.md 2/0x0005: [on, tone, volume].
            SOUND: bytes((int(sound), 0, 0)),
            CLOCK: bytes((20, 26, 11, 25, 12, 0, 0)),  # protocol.md "Clock"
        }
        # Selector reads: write the selector, read its record.
        self._records: dict[GattAddress, dict[int, bytes]] = {
            ROOM_TEMPERATURE: {},
            TRAC: {1: bytes((1, 0, 0))},
            UI_VERSION: {1: bytes((1, 1, 7))},
        }
        # When the Boost minutes were written: (minutes, Home Assistant time).
        self._boost_written = (boost_minutes, dt_util.utcnow())
        self._selected: dict[GattAddress, int] = {}
        self.room_temperature = room_temperature
        # (programme, day) -> saved 31-byte record; reads of unsaved days are empty.
        self._schedules: dict[tuple[int, int], bytes] = {}
        self._schedule_selected = (0, 0)
        self.addresses: tuple[GattAddress, ...] = (
            *self.registers,
            *self._records,
            SCHEDULE,
        )
        self.services = FakeServices()
        for address_ in self.addresses:
            self.services.add(
                address_, ("read",) if address_ in _READ_ONLY else ("read", "write")
            )

    # --- Decoded state, for assertions ------------------------------------

    @property
    def product_code(self) -> str:
        """The product code, ASCII (protocol.md "Identity", 3/0x200A)."""
        return self.registers[PRODUCT_CODE].decode("ascii")

    @property
    def target_temperature(self) -> int:
        return _whole_degrees(self.registers[SETPOINT])

    @property
    def room_temperature(self) -> float:
        # protocol.md "Selector characteristics": [selector, whole degC, tenths].
        _, whole, tenths = self._records[ROOM_TEMPERATURE][1]
        return whole + tenths / 10

    @room_temperature.setter
    def room_temperature(self, celsius: float) -> None:
        """The room warms or cools; the next poll reads it."""
        self._records[ROOM_TEMPERATURE] = {
            1: _temperature_record(1, celsius),
            2: _temperature_record(2, celsius),
        }

    @property
    def lcd_temperature(self) -> float:
        """The temperature the display shows: selector 2 of the same characteristic."""
        _, whole, tenths = self._records[ROOM_TEMPERATURE][2]
        return whole + tenths / 10

    @lcd_temperature.setter
    def lcd_temperature(self, celsius: float) -> None:
        self._records[ROOM_TEMPERATURE][2] = _temperature_record(2, celsius)

    @property
    def preset(self) -> str:
        """Away and Boost win over the stored heating mode, as on the display."""
        if self.away:
            return "away"
        if self.boost_minutes:
            return "boost"
        mode, programme = self.registers[HEATING_MODE][:2]
        if mode == 1:
            return _PROGRAMME_BY_BYTE.get(programme, "user_timer")
        return _MODE_BY_BYTE[mode]

    @property
    def away(self) -> bool:
        # protocol.md "Away": byte 0 is 00 inactive, 01 active.
        return self.registers[AWAY_MODE][0] == 1

    @property
    def boost_minutes(self) -> int:
        """Minutes of Boost left; the heater counts down once a minute."""
        # protocol.md "Boost": 0/0x1027 counts down once a minute, ends at 0.
        minutes, written_at = self._boost_written
        elapsed = int((dt_util.utcnow() - written_at).total_seconds() // 60)
        return max(0, minutes - elapsed)

    @property
    def boost_temperature(self) -> int:
        return _whole_degrees(self.registers[BOOST_TEMPERATURE])

    @property
    def advance(self) -> bool:
        return self.registers[ADVANCE_HEATING][0] == 1  # protocol.md 0/0x100D

    @property
    def sound(self) -> bool:
        return self.registers[SOUND][0] == 1  # protocol.md 2/0x0005: [on, tone, volume]

    @property
    def clock(self) -> datetime:
        # protocol.md "Clock": [20, year % 100, month, day, hour, minute, DST flag].
        _, year, month, day, hour, minute, _ = self.registers[CLOCK]
        return datetime(2000 + year, month, day, hour, minute)

    def schedule(self, programme: int, day: int) -> tuple[tuple[time, time, int], ...]:
        """The (start, end, degC) periods saved for one timer day (empty if unsaved)."""
        record = self._schedule_record(programme, day)
        periods = []
        # protocol.md "Timer programmes": period i at 3 + 6i, a slot with
        # start == end is unused.
        for offset in range(3, 27, 6):
            start_h, start_m, end_h, end_m, degrees, _ = record[offset : offset + 6]
            if (start_h, start_m) != (end_h, end_m):
                periods.append((time(start_h, start_m), time(end_h, end_m), degrees))
        return tuple(periods)

    # --- Fault injection ---------------------------------------------------

    def drop_link_after(self, operations: int) -> None:
        """Lose the link once ``operations`` GATT reads and writes have worked."""
        self._ops_until_drop = operations

    def reject_next_write(self) -> None:
        """Answer the next write with an ATT "write not permitted" error."""
        self._reject_next_write = True

    # --- Link and pairing (driven by the proxy's client) -------------------

    def open_link(self, source: str) -> None:
        """Accept a link; a heater serves one central at a time."""
        if self.linked_source is not None:
            raise BleakError(f"{self.address}: the heater holds another link")
        self.linked_source = source
        self.advertising = False

    def close_link(self) -> None:
        """End the link; the heater advertises again."""
        self.linked_source = None
        self.advertising = True

    def accepts_pin(self, passkey: int) -> bool:
        return passkey == int(self.pin)

    def link_survives_operation(self) -> bool:
        """Count one GATT operation; False once an injected drop is due."""
        if self._ops_until_drop is None:
            return True
        if self._ops_until_drop == 0:
            self._ops_until_drop = None
            return False
        self._ops_until_drop -= 1
        return True

    # --- GATT ----------------------------------------------------------------

    def read(self, address: GattAddress) -> bytes:
        if address == BOOST_REMAINING:
            return self.boost_minutes.to_bytes(2, "little")
        if address in self._records:
            records = self._records[address]
            return records.get(self._selected.get(address, 1), bytes(3))
        if address == SCHEDULE:
            return self._schedule_record(*self._schedule_selected)
        if address not in self.registers:
            raise gatt_failure(ATT_INVALID_HANDLE)
        return self.registers[address]

    def write(self, address: GattAddress, data: bytes) -> None:
        """Apply a write the way the heater does; a read returns the result."""
        if self._reject_next_write:
            self._reject_next_write = False
            raise gatt_failure(ATT_WRITE_NOT_PERMITTED)
        payload = bytes(data)
        if address in self._records:
            # protocol.md "Selector characteristics": [selector, 0, 0].
            if len(payload) != 3:
                raise gatt_failure(ATT_INVALID_ATTRIBUTE_LENGTH)
            self._selected[address] = payload[0]
        elif address == SCHEDULE:
            # protocol.md "Timer programmes": select [0, p, d]; save 31 bytes.
            if len(payload) != (31 if payload[:1] == b"\x01" else 3):
                raise gatt_failure(ATT_INVALID_ATTRIBUTE_LENGTH)
            self._write_schedule(payload)
        elif address not in self.registers or address in _READ_ONLY:
            raise gatt_failure(ATT_INVALID_HANDLE)
        elif len(payload) != len(self.registers[address]):
            # Every register has the fixed length protocol.md gives it.
            raise gatt_failure(ATT_INVALID_ATTRIBUTE_LENGTH)
        elif address == BOOST_REMAINING:
            minutes = int.from_bytes(payload, "little")
            if minutes <= BOOST_MAX_MINUTES:  # longer lengths are ignored
                self._boost_written = (minutes, dt_util.utcnow())
        else:
            # Setpoint, mode, away, setback, offset, sound, display unit, advance,
            # Boost temperature, clock and the on/off settings read back as
            # written. Ending Boost leaves the stored mode untouched, so the
            # heater "returns" to it.
            self.registers[address] = payload

    def _schedule_record(self, programme: int, day: int) -> bytes:
        # protocol.md "Timer programmes": an empty day is four 00 00 00 00 15 00 slots.
        empty = (
            bytes((0, programme, day)) + bytes.fromhex("000000001500") * 4 + bytes(4)
        )
        return self._schedules.get((programme, day), empty)

    def _write_schedule(self, payload: bytes) -> None:
        """[0, p, d] selects a day to read; [1, p, d, ...] saves it (byte 0 reads 0)."""
        selector, programme, day = payload[:3]
        if selector == 1:
            record = b"\x00" + payload[1:]
            self._schedules[(programme, day)] = record
        self._schedule_selected = (programme, day)
