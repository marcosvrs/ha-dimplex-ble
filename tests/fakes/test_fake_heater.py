"""The fakes honour the heater's contract: what is written reads back, decoded by protocol.py."""

from __future__ import annotations

import asyncio
from datetime import datetime, time

import pytest
from bleak.exc import BleakError

from custom_components.dimplex_ble.errors import att_error_code, pair_error_code
from custom_components.dimplex_ble.protocol import (
    ADVANCE_HEATING,
    AWAY_MODE,
    BOOST_REMAINING,
    BOOST_TEMPERATURE,
    CLOCK,
    HEATER_TYPE,
    PRESET_AWAY,
    PRESET_BOOST,
    PRESET_HOME_ALL_DAY,
    ROOM_TEMPERATURE,
    SCHEDULE,
    SETPOINT,
    SOUND,
    TIMER_SUBMODE_HOME,
    SchedulePeriod,
    encode_away_mode,
    encode_boost_minutes,
    encode_boost_temperature,
    encode_clock,
    encode_preset_mode,
    encode_schedule_day,
    encode_schedule_request,
    encode_setpoint,
    encode_sound,
    parse_away_mode,
)
from fakes.heater import ADDRESS, PIN, FakeHeater
from fakes.proxy import FakeProxy

PROXY_A = "14:C1:9F:21:0E:6A"
PROXY_B = "14:C1:9F:21:0E:6B"


def test_a_heater_starts_with_the_state_it_was_given() -> None:
    heater = FakeHeater(
        preset="eco", target_temperature=19, room_temperature=18.5, sound=False
    )

    assert (heater.preset, heater.target_temperature, heater.room_temperature) == (
        "eco",
        19,
        18.5,
    )
    assert heater.sound is False


def test_a_written_setpoint_reads_back() -> None:
    heater = FakeHeater()

    heater.write(SETPOINT, encode_setpoint(23))

    assert heater.target_temperature == 23
    assert heater.read(SETPOINT) == encode_setpoint(23)


def test_a_written_preset_is_the_heaters_preset() -> None:
    heater = FakeHeater()

    heater.write((0, 0x1001), encode_preset_mode(PRESET_HOME_ALL_DAY))

    assert heater.preset == PRESET_HOME_ALL_DAY
    assert heater.read((0, 0x1001))[1] == TIMER_SUBMODE_HOME


def test_boost_shows_while_it_runs_and_ends_with_zero_minutes() -> None:
    heater = FakeHeater()

    heater.write(BOOST_REMAINING, encode_boost_minutes(30))
    heater.write(BOOST_TEMPERATURE, encode_boost_temperature(24))
    running = (heater.preset, heater.boost_minutes, heater.boost_temperature)
    heater.write(BOOST_REMAINING, encode_boost_minutes(0))

    assert running == (PRESET_BOOST, 30, 24)
    assert heater.preset == "manual"


def test_boost_longer_than_240_minutes_is_ignored() -> None:
    heater = FakeHeater()

    heater.write(BOOST_REMAINING, (241).to_bytes(2, "little"))

    assert heater.boost_minutes == 0


def test_away_wins_over_the_stored_mode() -> None:
    heater = FakeHeater()

    heater.write(AWAY_MODE, encode_away_mode(True, datetime(2026, 12, 24, 9, 30), 12))

    assert heater.preset == PRESET_AWAY
    assert parse_away_mode(heater.read(AWAY_MODE)) == (
        True,
        datetime(2026, 12, 24, 9, 30),
        12,
    )


def test_the_sound_advance_and_clock_settings_read_back() -> None:
    heater = FakeHeater(sound=True)
    now = datetime(2026, 12, 4, 8, 15).astimezone()

    heater.write(SOUND, encode_sound(False))
    heater.write(ADVANCE_HEATING, b"\x01")
    heater.write(CLOCK, encode_clock(now))

    assert heater.sound is False
    assert heater.advance is True
    assert heater.clock == datetime(2026, 12, 4, 8, 15)


def test_the_room_temperature_is_read_through_its_selector() -> None:
    heater = FakeHeater(room_temperature=19.5)

    heater.write(ROOM_TEMPERATURE, bytes((1, 0, 0)))

    assert heater.read(ROOM_TEMPERATURE) == bytes((1, 19, 5))


def test_a_saved_schedule_day_reads_back_after_selecting_it() -> None:
    heater = FakeHeater()
    periods = (SchedulePeriod(time(6, 30), time(8, 0), 21),)

    heater.write(SCHEDULE, encode_schedule_day(3, 2, periods))
    heater.write(SCHEDULE, encode_schedule_request(3, 3))

    assert heater.schedule(3, 2) == periods
    assert heater.schedule(3, 3) == ()
    assert heater.read(SCHEDULE)[1:3] == bytes((3, 3))


def test_a_read_only_characteristic_refuses_a_write() -> None:
    heater = FakeHeater()

    with pytest.raises(BleakError) as refused:
        heater.write(HEATER_TYPE, b"x")

    assert att_error_code(refused.value) == 0x01


def test_the_next_write_can_be_rejected_once() -> None:
    heater = FakeHeater()
    heater.reject_next_write()

    with pytest.raises(BleakError):
        heater.write(SETPOINT, encode_setpoint(23))
    heater.write(SETPOINT, encode_setpoint(23))

    assert heater.target_temperature == 23


def test_the_link_drops_after_the_given_number_of_operations() -> None:
    heater = FakeHeater()
    heater.drop_link_after(2)

    survived = [heater.link_survives_operation() for _ in range(3)]

    assert survived == [True, True, False]


# --- The proxy around the heater ----------------------------------------------


async def connect(proxy: FakeProxy, address: str = ADDRESS, *, cached: bool = True):
    device = proxy.scanner.connector.client
    client = device(
        type("Device", (), {"address": address})(),
        disconnected_callback=lambda: None,
        timeout=15.0,
    )
    await client.connect(pair=False, dangerous_use_bleak_cache=cached)
    return client


async def arm(proxy: FakeProxy, passkey: int, address: str = ADDRESS) -> None:
    service = next(
        s for s in proxy.runtime.services.values() if s.name == "dimplex_pin_arm"
    )
    await proxy.api.execute_service(service, {"address": address, "passkey": passkey})


async def test_pairing_succeeds_only_with_the_heaters_pin_armed() -> None:
    proxy = FakeProxy()
    heater = proxy.add_heater(FakeHeater())
    client = await connect(proxy)
    await arm(proxy, 1)

    with pytest.raises(BleakError) as wrong:
        await client.pair()
    await arm(proxy, int(PIN))
    await client.pair()

    assert pair_error_code(wrong.value) == 81
    assert proxy.source in heater.bonded


async def test_an_unbonded_link_cannot_read() -> None:
    proxy = FakeProxy()
    proxy.add_heater(FakeHeater())
    client = await connect(proxy)
    char = client.services.get_service(
        next(iter(client.services.services))
    ).characteristics[0]

    with pytest.raises(BleakError) as refused:
        await client.read_gatt_char(char)

    assert att_error_code(refused.value) == 0x05


async def test_a_pairing_waits_for_the_pin_to_be_armed() -> None:
    proxy = FakeProxy()
    heater = proxy.add_heater(FakeHeater())
    client = await connect(proxy)

    pairing = asyncio.ensure_future(client.pair())
    await asyncio.sleep(0)
    waiting = not pairing.done()
    await arm(proxy, int(PIN))
    await pairing

    assert waiting
    assert proxy.source in heater.bonded


async def test_a_proxy_refuses_a_connect_when_every_slot_is_taken() -> None:
    proxy = FakeProxy(connection_slots=1)
    proxy.add_heater(FakeHeater())
    proxy.occupy_slot("another device")

    with pytest.raises(BleakError):
        await connect(proxy)


async def test_a_slot_is_free_again_after_the_link_ends() -> None:
    proxy = FakeProxy(connection_slots=1)
    proxy.add_heater(FakeHeater())
    client = await connect(proxy)
    held = proxy.scanner.get_allocations().free

    await client.disconnect()

    assert (held, proxy.scanner.get_allocations().free) == (0, 1)


async def test_a_third_uncached_connect_is_refused_but_a_cached_one_is_not() -> None:
    proxy = FakeProxy()
    addresses = [f"AA:BB:CC:DD:EE:{n:02X}" for n in (1, 2, 3)]
    for address in addresses:
        proxy.add_heater(FakeHeater(address))
    await connect(proxy, addresses[0])
    await connect(proxy, addresses[1])

    with pytest.raises(BleakError, match="133"):
        await connect(proxy, addresses[2], cached=False)
    await connect(proxy, addresses[2], cached=True)


async def test_a_classic_esp32_has_no_uncached_link_limit() -> None:
    proxy = FakeProxy(uncached_link_limit=None)
    addresses = [f"AA:BB:CC:DD:EE:{n:02X}" for n in (1, 2, 3)]
    for address in addresses:
        proxy.add_heater(FakeHeater(address))

    clients = [await connect(proxy, a, cached=False) for a in addresses]

    assert all(client.is_connected for client in clients)


async def test_a_connect_cancelled_midway_leaves_the_heater_silent_until_restart() -> (
    None
):
    proxy = FakeProxy()
    heater = proxy.add_heater(FakeHeater())
    proxy.connect_gate = asyncio.get_running_loop().create_future()
    connecting = asyncio.ensure_future(connect(proxy))
    await asyncio.sleep(0)
    connecting.cancel()
    await asyncio.gather(connecting, return_exceptions=True)
    silent = not proxy.hears(ADDRESS)

    proxy.restart()

    assert silent
    assert proxy.hears(ADDRESS)
    assert heater.advertising


async def test_force_disconnect_frees_a_leaked_link_but_not_a_tracked_one() -> None:
    proxy = FakeProxy(force_disconnect=True)
    other = "AA:BB:CC:DD:EE:30"
    proxy.add_heater(FakeHeater())
    proxy.add_heater(FakeHeater(other))
    proxy.leak_link(ADDRESS)
    await connect(proxy, other)
    service = next(
        s
        for s in proxy.runtime.services.values()
        if s.name == "dimplex_force_disconnect"
    )

    await proxy.api.execute_service(service, {"address": other})
    await proxy.api.execute_service(service, {"address": ADDRESS})

    assert not proxy.hears(other)
    assert proxy.hears(ADDRESS)


async def test_a_heater_serves_one_proxy_at_a_time() -> None:
    first, second = FakeProxy(PROXY_A), FakeProxy(PROXY_B)
    heater = FakeHeater()
    first.add_heater(heater)
    second.add_heater(heater)
    await connect(first)

    with pytest.raises(BleakError):
        await connect(second)


async def test_a_restart_ends_every_link_and_keeps_the_bonds() -> None:
    proxy = FakeProxy()
    heater = proxy.add_heater(FakeHeater(bonded_with=[proxy.source]))
    client = await connect(proxy)

    proxy.restart()

    assert not client.is_connected
    assert proxy.scanner.get_allocations().free == 3
    assert proxy.source in heater.bonded
