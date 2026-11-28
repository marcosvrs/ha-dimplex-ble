"""Payload limits: what the encoders accept, and why they refuse the rest."""

from __future__ import annotations

import re
from datetime import UTC, datetime, time

import pytest

from custom_components.dimplex_ble.protocol import (
    AWAY_MODE,
    DimplexProtocolError,
    SchedulePeriod,
    encode_away_mode,
    encode_boost_minutes,
    encode_clock,
    encode_schedule_day,
    encode_schedule_request,
    encode_setback,
    encode_temperature_offset,
    heating_mode_key,
    parse_schedule_day,
    parse_snapshot,
)

USER_TIMER = 3
MONDAY = 0


def period(start: str, end: str, temperature_c: int = 20) -> SchedulePeriod:
    return SchedulePeriod(
        time.fromisoformat(start), time.fromisoformat(end), temperature_c
    )


@pytest.mark.parametrize(
    ("encode", "reason"),
    [
        (
            lambda: encode_away_mode(True, datetime(1999, 12, 31)),
            "Away Mode year is outside the encodable range",
        ),
        (
            lambda: encode_away_mode(True, datetime(2256, 1, 1)),
            "Away Mode year is outside the encodable range",
        ),
        (
            lambda: encode_away_mode(True, datetime(2026, 1, 1), -1),
            "Away Mode target is outside the encodable range",
        ),
        (
            lambda: encode_away_mode(True, datetime(2026, 1, 1), 256),
            "Away Mode target is outside the encodable range",
        ),
        (
            lambda: encode_setback(True, None),
            "The current Setback value is unknown",
        ),
        (
            lambda: encode_setback(None, b"\x00\x08", 20),
            "Setback temperature out of range",
        ),
        (
            lambda: encode_temperature_offset(3.1),
            "Offset is outside the supported range",
        ),
        (
            lambda: encode_temperature_offset(0.05),
            "Offset must use 0.1 degC steps",
        ),
        (lambda: encode_boost_minutes(241), "Boost lasts 1 to 240 minutes"),
        (
            lambda: encode_clock(datetime(2026, 11, 28, 9)),
            "The clock needs a time zone",
        ),
        (
            lambda: encode_clock(datetime(2100, 1, 1, tzinfo=UTC)),
            "The heater clock covers 2000-2099 only",
        ),
        (
            lambda: encode_schedule_request(5, MONDAY),
            "Unsupported timer programme",
        ),
        (
            lambda: encode_schedule_request(USER_TIMER, 7),
            "Day must be 0 (Monday) to 6 (Sunday)",
        ),
    ],
)
def test_a_refused_value_names_its_reason(encode, reason: str) -> None:
    with pytest.raises(DimplexProtocolError, match=f"^{re.escape(reason)}$"):
        encode()


@pytest.mark.parametrize(
    ("periods", "reason"),
    [
        (
            tuple(period(f"0{h}:00", f"0{h}:30") for h in range(5)),
            "A day has at most 4 periods",
        ),
        ((period("07:00", "07:00"),), "A period must end after it starts"),
        ((period("07:00:30", "08:00"),), "Periods use whole minutes"),
        (
            (period("06:00", "07:30"), period("07:00", "08:00")),
            "Periods must not overlap",
        ),
        ((period("06:00", "07:00", 0),), "Invalid period temperature"),
        ((period("06:00", "07:00", 256),), "Invalid period temperature"),
    ],
)
def test_a_refused_schedule_names_its_reason(periods, reason: str) -> None:
    """The reason is shown to the user in the invalid_schedule error."""
    with pytest.raises(DimplexProtocolError, match=f"^{re.escape(reason)}$"):
        encode_schedule_day(USER_TIMER, MONDAY, periods)


def test_away_accepts_every_encodable_year_and_target() -> None:
    assert encode_away_mode(True, datetime(2000, 1, 1), 0)[1:2] == b"\x00"
    assert encode_away_mode(True, datetime(2255, 1, 1), 255)[1:2] == b"\xff"
    assert encode_away_mode(False, datetime(2026, 1, 1), 255)[-1] == 255


def test_snapshot_carries_the_away_return_and_temperature() -> None:
    snapshot = parse_snapshot({AWAY_MODE: bytes.fromhex("011a0c1f1e1610")})
    assert snapshot.away_active is True
    assert snapshot.away_until == datetime(2026, 12, 31, 22, 30)
    assert snapshot.away_target_temperature_c == 16


def test_a_two_byte_timer_payload_names_its_programme() -> None:
    assert heating_mode_key(b"\x01\x03") == "user_timer"


def test_a_period_may_start_when_the_previous_one_ends() -> None:
    payload = encode_schedule_day(
        USER_TIMER, MONDAY, (period("06:00", "07:00"), period("07:00", "08:00"))
    )
    assert parse_schedule_day(payload, USER_TIMER, MONDAY) == (
        period("06:00", "07:00"),
        period("07:00", "08:00"),
    )


def test_period_temperatures_cover_the_whole_byte() -> None:
    payload = encode_schedule_day(
        USER_TIMER, MONDAY, (period("06:00", "07:00", 1), period("08:00", "09:00", 255))
    )
    assert parse_schedule_day(payload, USER_TIMER, MONDAY) == (
        period("06:00", "07:00", 1),
        period("08:00", "09:00", 255),
    )


def test_an_empty_slot_before_a_period_is_skipped() -> None:
    record = bytearray(encode_schedule_day(USER_TIMER, MONDAY, ()))
    record[9:15] = bytes((6, 15, 7, 30, 20, 0))  # the second slot
    assert parse_schedule_day(bytes(record), USER_TIMER, MONDAY) == (
        period("06:15", "07:30"),
    )
