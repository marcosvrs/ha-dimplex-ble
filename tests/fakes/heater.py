"""A stateful model of one Dimplex panel heater's GATT contract and pairing."""

from __future__ import annotations

from collections.abc import Iterable
from datetime import datetime
from types import SimpleNamespace

from bleak.exc import BleakError

from custom_components.dimplex_ble.protocol import (
    ADVANCE_HEATING,
    AWAY_MODE,
    BOOST_MAX_MINUTES,
    BOOST_REMAINING,
    BOOST_TEMPERATURE,
    CLOCK,
    DISPLAY_UNIT,
    ERROR_STATUS,
    HEATER_TYPE,
    HEATING_MODE,
    OPEN_WINDOW_DETECTION,
    POWER_LOADING,
    PREEMPTIVE_HEATING,
    PRESET_AWAY,
    PRESET_BOOST,
    PRODUCT_CODE,
    RF_VERSION,
    ROOM_TEMPERATURE,
    ROOM_TEMPERATURE_OFFSET,
    SCHEDULE,
    SCHEDULE_RECORD_LENGTH,
    SETBACK,
    SETPOINT,
    SETPOINT_RANGE,
    SOUND,
    TRAC,
    UI_VERSION,
    GattAddress,
    HeaterSnapshot,
    SchedulePeriod,
    encode_away_mode,
    encode_boost_minutes,
    encode_boost_temperature,
    encode_preset_mode,
    encode_schedule_day,
    encode_setpoint,
    encode_sound,
    heating_mode_of,
    parse_clock,
    parse_schedule_day,
    parse_snapshot,
    parse_sound_enabled,
)

from .gatt import FakeServices

ADDRESS = "AA:BB:CC:DD:EE:20"
PIN = "012345"

# ATT errors the heater answers with.
ATT_INVALID_HANDLE = 0x01
ATT_INSUFFICIENT_AUTHENTICATION = 0x05
ATT_WRITE_NOT_PERMITTED = 0x03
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


def _temperature_record(selector: int, celsius: float) -> bytes:
    """``[selector, whole degC, tenths]``, the selected temperature read."""
    tenths = round(celsius * 10)
    return bytes((selector, tenths // 10, tenths % 10))


class FakeHeater:
    """One heater: registers, selector reads, schedule, bonds and injected faults.

    Every value is stored as the bytes the real heater holds and decoded with
    protocol.py, so the fake and the integration share one wire contract. Reads
    return what the last write left, except where noted below.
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
        until = datetime(2026, 12, 24, 12, 0)
        self.registers: dict[GattAddress, bytes] = {
            HEATER_TYPE: b"QRAD100E",
            PRODUCT_CODE: b"AM6532",
            RF_VERSION: b"\x02\x00",
            POWER_LOADING: (1000).to_bytes(2, "little") + b"\x00\x00",
            SETPOINT: encode_setpoint(target_temperature),
            SETPOINT_RANGE: bytes((5, 0, 30, 0)),
            ERROR_STATUS: b"\x00\x00",
            HEATING_MODE: encode_preset_mode(preset),
            OPEN_WINDOW_DETECTION: bytes(9),
            PREEMPTIVE_HEATING: b"\x01",
            AWAY_MODE: encode_away_mode(away, until),
            DISPLAY_UNIT: b"\x00",
            ADVANCE_HEATING: b"\x00",
            BOOST_REMAINING: encode_boost_minutes(boost_minutes),
            BOOST_TEMPERATURE: encode_boost_temperature(22),
            SETBACK: bytes((0, 15)),
            ROOM_TEMPERATURE_OFFSET: b"\x00",
            SOUND: encode_sound(sound),
            CLOCK: bytes((20, 26, 11, 25, 12, 0, 0)),
        }
        # Selector reads: write the selector, read its record.
        self._records: dict[GattAddress, dict[int, bytes]] = {
            ROOM_TEMPERATURE: {},
            TRAC: {1: bytes((1, 0, 0))},
            UI_VERSION: {1: bytes((1, 1, 7))},
        }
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
    def snapshot(self) -> HeaterSnapshot:
        """Everything the integration decodes from one poll."""
        return parse_snapshot(
            {**self.registers, ROOM_TEMPERATURE: self._records[ROOM_TEMPERATURE][1]},
            lcd_temperature=self._records[ROOM_TEMPERATURE][2],
            ui_version=self._records[UI_VERSION][1],
            trac=self._records[TRAC][1],
        )

    @property
    def target_temperature(self) -> int | None:
        return self.snapshot.setpoint_c

    @property
    def room_temperature(self) -> float | None:
        return self.snapshot.current_temperature_c

    @room_temperature.setter
    def room_temperature(self, celsius: float) -> None:
        """The room warms or cools; the next poll reads it."""
        self._records[ROOM_TEMPERATURE] = {
            1: _temperature_record(1, celsius),
            2: _temperature_record(2, celsius),
        }

    @property
    def preset(self) -> str | None:
        """Away and Boost win over the stored heating mode, as on the display."""
        snapshot = self.snapshot
        if snapshot.away_active:
            return PRESET_AWAY
        if snapshot.boost_minutes_left:
            return PRESET_BOOST
        return heating_mode_of(snapshot.operating_mode_hex)

    @property
    def away(self) -> bool | None:
        return self.snapshot.away_active

    @property
    def boost_minutes(self) -> int | None:
        return self.snapshot.boost_minutes_left

    @property
    def boost_temperature(self) -> int | None:
        return self.snapshot.boost_temperature_c

    @property
    def advance(self) -> bool | None:
        return self.snapshot.advance_active

    @property
    def sound(self) -> bool | None:
        return parse_sound_enabled(self.registers[SOUND])

    @property
    def clock(self) -> datetime | None:
        return parse_clock(self.registers[CLOCK])

    def schedule(self, programme: int, day: int) -> tuple[SchedulePeriod, ...] | None:
        """The periods saved for one timer programme day (empty when unsaved)."""
        return parse_schedule_day(self._schedule_record(programme, day), programme, day)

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
            self._selected[address] = payload[0]
        elif address == SCHEDULE:
            self._write_schedule(payload)
        elif address not in self.registers or address in _READ_ONLY:
            raise gatt_failure(ATT_INVALID_HANDLE)
        elif address == BOOST_REMAINING and (
            int.from_bytes(payload, "little") > BOOST_MAX_MINUTES
        ):
            pass  # protocol.md: the heater ignores more than 240 minutes
        else:
            # Setpoint, mode, away, setback, offset, sound, display unit, advance,
            # boost minutes/temperature, clock and the on/off settings read back
            # as written. Simplest faithful model: ending Boost (0 minutes)
            # leaves the stored mode untouched, so the heater "returns" to it,
            # and remaining Boost minutes do not count down with time.
            self.registers[address] = payload

    def _schedule_record(self, programme: int, day: int) -> bytes:
        empty = b"\x00" + encode_schedule_day(programme, day, ())[1:]
        return self._schedules.get((programme, day), empty)

    def _write_schedule(self, payload: bytes) -> None:
        """[0, p, d] selects a day to read; [1, p, d, ...] saves it (byte 0 reads 0)."""
        selector, programme, day = payload[:3]
        if selector == 1:
            record = b"\x00" + payload[1:]
            assert len(record) == SCHEDULE_RECORD_LENGTH
            self._schedules[(programme, day)] = record
        self._schedule_selected = (programme, day)
