"""The fakes honour the heater's contract: the documented wire bytes, links and bonds."""

from __future__ import annotations

import asyncio
from datetime import datetime, time, timedelta

import pytest
from bleak.exc import BleakError

from custom_components.dimplex_ble.errors import att_error_code, pair_error_code
from custom_components.dimplex_ble.responder import TARGET_ONLY
from fakes.heater import (
    ADDRESS,
    ADVANCE_HEATING,
    AWAY_MODE,
    BOOST_REMAINING,
    BOOST_TEMPERATURE,
    CLOCK,
    HEATER_TYPE,
    HEATING_MODE,
    PIN,
    ROOM_TEMPERATURE,
    SCHEDULE,
    SETPOINT,
    SOUND,
    FakeHeater,
)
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

    heater.write(SETPOINT, bytes.fromhex("1700"))  # protocol.md 0/0x1023: 23 degC

    assert heater.target_temperature == 23
    assert heater.read(SETPOINT) == bytes.fromhex("1700")


def test_a_written_preset_is_the_heaters_preset() -> None:
    heater = FakeHeater()

    # protocol.md "Heating mode and presets": home_all_day is 01 02 00 00 00 00.
    heater.write(HEATING_MODE, bytes.fromhex("010200000000"))

    assert heater.preset == "home_all_day"
    assert heater.read(HEATING_MODE) == bytes.fromhex("010200000000")


def test_boost_shows_while_it_runs_and_ends_with_zero_minutes() -> None:
    heater = FakeHeater()

    heater.write(BOOST_REMAINING, bytes.fromhex("1e00"))  # 30 minutes, little-endian
    heater.write(BOOST_TEMPERATURE, bytes.fromhex("1800"))  # 24 degC
    running = (heater.preset, heater.boost_minutes, heater.boost_temperature)
    heater.write(BOOST_REMAINING, bytes.fromhex("0000"))

    assert running == ("boost", 30, 24)
    assert heater.preset == "manual"


def test_boost_counts_down_once_a_minute_and_ends_at_zero(freezer) -> None:
    heater = FakeHeater()
    heater.write(BOOST_REMAINING, bytes.fromhex("0300"))  # 3 minutes

    freezer.tick(timedelta(seconds=59))
    before_the_first_minute = heater.boost_minutes
    freezer.tick(timedelta(seconds=1))
    after_one_minute = (heater.boost_minutes, heater.read(BOOST_REMAINING))
    freezer.tick(timedelta(hours=1))

    assert before_the_first_minute == 3
    assert after_one_minute == (2, bytes.fromhex("0200"))
    assert (heater.preset, heater.boost_minutes) == ("manual", 0)


def test_boost_longer_than_240_minutes_is_ignored() -> None:
    heater = FakeHeater()

    heater.write(BOOST_REMAINING, bytes.fromhex("f100"))  # 241 minutes

    assert heater.boost_minutes == 0


def test_away_wins_over_the_stored_mode() -> None:
    heater = FakeHeater()
    # protocol.md "Away": active, 2026, December, 24th, minute 30, hour 9, 12 degC.
    record = bytes.fromhex("011a0c181e090c")

    heater.write(AWAY_MODE, record)

    assert heater.preset == "away"
    assert heater.read(AWAY_MODE) == record


def test_the_sound_advance_and_clock_settings_read_back() -> None:
    heater = FakeHeater(sound=True)

    heater.write(SOUND, bytes.fromhex("000000"))  # protocol.md 2/0x0005: off
    heater.write(ADVANCE_HEATING, bytes.fromhex("01"))
    # protocol.md "Clock": 2026-12-04 08:15, DST flag 0.
    heater.write(CLOCK, bytes.fromhex("141a0c04080f00"))

    assert heater.sound is False
    assert heater.advance is True
    assert heater.clock == datetime(2026, 12, 4, 8, 15)


def test_the_room_temperature_is_read_through_its_selector() -> None:
    heater = FakeHeater(room_temperature=19.5)

    heater.write(ROOM_TEMPERATURE, bytes.fromhex("010000"))

    assert heater.read(ROOM_TEMPERATURE) == bytes.fromhex("011305")


def test_a_saved_schedule_day_reads_back_after_selecting_it() -> None:
    heater = FakeHeater()
    # protocol.md "Timer programmes": save (01), programme 3, day 2 (Wednesday),
    # 06:30-08:00 at 21 degC, then three unused slots repeating the last end time.
    saved = bytes.fromhex("010302061e08001500" + "080008001500" * 3 + "00000000")

    heater.write(SCHEDULE, saved)
    heater.write(SCHEDULE, bytes.fromhex("000303"))  # select programme 3, day 3

    assert heater.schedule(3, 2) == ((time(6, 30), time(8, 0), 21),)
    assert heater.schedule(3, 3) == ()
    assert heater.read(SCHEDULE)[1:3] == bytes.fromhex("0303")


def test_a_read_only_characteristic_refuses_a_write() -> None:
    heater = FakeHeater()

    with pytest.raises(BleakError) as refused:
        heater.write(HEATER_TYPE, b"x")

    assert att_error_code(refused.value) == 0x01


def test_a_write_of_the_wrong_length_is_refused() -> None:
    heater = FakeHeater()

    with pytest.raises(BleakError) as refused:
        heater.write(BOOST_TEMPERATURE, bytes.fromhex("19"))

    assert att_error_code(refused.value) == 0x0D


@pytest.mark.parametrize(
    ("address", "payload"),
    [
        (ROOM_TEMPERATURE, "01"),
        (SCHEDULE, "0003"),
        (SCHEDULE, "01030100"),
    ],
)
def test_a_selector_or_schedule_write_of_the_wrong_length_is_refused(
    address, payload
) -> None:
    heater = FakeHeater()

    with pytest.raises(BleakError) as refused:
        heater.write(address, bytes.fromhex(payload))

    assert att_error_code(refused.value) == 0x0D


def test_a_temperature_outside_the_documented_layout_does_not_decode() -> None:
    heater = FakeHeater()
    heater.write(BOOST_TEMPERATURE, bytes.fromhex("1901"))

    with pytest.raises(AssertionError):
        _ = heater.boost_temperature


def test_the_next_write_can_be_rejected_once() -> None:
    heater = FakeHeater()
    heater.reject_next_write()

    with pytest.raises(BleakError):
        heater.write(SETPOINT, bytes.fromhex("1700"))
    heater.write(SETPOINT, bytes.fromhex("1700"))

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


async def test_a_wrong_pin_fails_and_the_right_one_pairs_on_a_new_link() -> None:
    proxy = FakeProxy()
    heater = proxy.add_heater(FakeHeater())
    await arm(proxy, 1)
    client = await connect(proxy)
    with pytest.raises(BleakError) as wrong:
        await client.pair()
    await client.disconnect()

    await arm(proxy, int(PIN))
    await (await connect(proxy)).pair()

    assert pair_error_code(wrong.value) == 81
    assert proxy.bonded_on_both_sides(heater)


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


async def test_a_targeted_pairing_waits_for_the_pin() -> None:
    proxy = FakeProxy()
    heater = proxy.add_heater(FakeHeater())
    await arm(proxy, TARGET_ONLY)
    client = await connect(proxy)

    pairing = asyncio.ensure_future(client.pair())
    await asyncio.sleep(0)
    waiting = not pairing.done()
    await arm(proxy, int(PIN))
    await pairing

    assert waiting
    assert proxy.bonded_on_both_sides(heater)


async def test_a_pairing_no_responder_targets_times_out() -> None:
    """The heater asks for the passkey as the link opens: arming later is too late."""
    proxy = FakeProxy()
    heater = proxy.add_heater(FakeHeater())
    client = await connect(proxy)
    await asyncio.sleep(0)
    await arm(proxy, int(PIN))

    with pytest.raises(BleakError) as unanswered:
        await client.pair()

    assert pair_error_code(unanswered.value) == 99
    assert not proxy.bonded_on_both_sides(heater)


async def test_a_bonded_link_encrypts_without_a_pin() -> None:
    proxy = FakeProxy()
    heater = proxy.add_heater(FakeHeater(bonded_with=[proxy.source]))

    await (await connect(proxy)).pair()

    assert proxy.bonded_on_both_sides(heater)


async def test_a_second_encryption_during_one_fails_and_loses_its_bond() -> None:
    proxy = FakeProxy(uncached_link_limit=None)
    first = proxy.add_heater(FakeHeater(bonded_with=[proxy.source]))
    second = proxy.add_heater(
        FakeHeater(address="AA:BB:CC:DD:EE:21", bonded_with=[proxy.source])
    )
    proxy.encryption_turns = 3
    first_client = await connect(proxy, first.address)
    await asyncio.sleep(0)
    second_client = await connect(proxy, second.address)

    with pytest.raises(BleakError) as overlapped:
        await second_client.pair()
    await first_client.pair()

    assert pair_error_code(overlapped.value) == 99
    assert proxy.bonded_on_both_sides(first)
    assert second.address not in proxy.bonds


async def test_a_heater_without_the_key_makes_the_proxy_drop_its_bond() -> None:
    proxy = FakeProxy()
    heater = proxy.add_heater(FakeHeater())
    proxy.bonds.add(heater.address)
    client = await connect(proxy)

    with pytest.raises(BleakError) as missing:
        await client.pair()

    assert pair_error_code(missing.value) == 0x06
    assert heater.address not in proxy.bonds


async def test_a_link_lost_while_pairing_fails_the_pairing() -> None:
    proxy = FakeProxy()
    proxy.add_heater(FakeHeater())
    await arm(proxy, TARGET_ONLY)
    client = await connect(proxy)
    pairing = asyncio.ensure_future(client.pair())
    await asyncio.sleep(0)

    client.link_lost()

    with pytest.raises(BleakError) as lost:
        await pairing
    assert pair_error_code(lost.value) == 102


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


async def test_a_leaked_link_encrypts_like_any_link_and_an_overlapping_one_fails() -> (
    None
):
    proxy = FakeProxy(force_disconnect=True)
    heater = proxy.add_heater(FakeHeater(bonded_with=[proxy.source]))
    proxy.encryption_turns = 10
    proxy.connect_gate = asyncio.get_running_loop().create_future()
    connecting = asyncio.ensure_future(connect(proxy))
    await asyncio.sleep(0)
    connecting.cancel()
    await asyncio.gather(connecting, return_exceptions=True)
    await asyncio.sleep(0)

    proxy.connect_gate = None
    other = proxy.add_heater(
        FakeHeater(address="AA:BB:CC:DD:EE:21", bonded_with=[proxy.source])
    )
    with pytest.raises(BleakError) as overlapped:
        await (await connect(proxy, other.address)).pair()
    for _ in range(10):
        await asyncio.sleep(0)
    proxy.force_disconnect(ADDRESS)

    assert pair_error_code(overlapped.value) == 99
    assert proxy.bonded_on_both_sides(heater)
    assert heater.advertising


async def test_a_leaked_link_holds_controller_capacity_until_force_disconnected() -> (
    None
):
    proxy = FakeProxy(force_disconnect=True)
    leaked, tracked, third = (
        proxy.add_heater(FakeHeater(f"AA:BB:CC:DD:EE:{n:02X}")) for n in (1, 2, 3)
    )
    proxy.leak_link(leaked.address)
    await connect(proxy, tracked.address)
    reported_free = proxy.scanner.get_allocations().free

    with pytest.raises(BleakError, match="133"):
        await connect(proxy, third.address, cached=False)
    proxy.force_disconnect(leaked.address)
    await connect(proxy, third.address, cached=False)

    assert reported_free == 2


async def test_force_disconnect_frees_a_leaked_link_and_ends_a_tracked_one() -> None:
    proxy = FakeProxy(force_disconnect=True)
    other = "AA:BB:CC:DD:EE:30"
    proxy.add_heater(FakeHeater())
    proxy.add_heater(FakeHeater(other))
    proxy.leak_link(ADDRESS)
    tracked = await connect(proxy, other)
    service = next(
        s
        for s in proxy.runtime.services.values()
        if s.name == "dimplex_force_disconnect"
    )

    await proxy.api.execute_service(service, {"address": other})
    await proxy.api.execute_service(service, {"address": ADDRESS})
    await asyncio.sleep(0)  # the heaters advertise again

    assert proxy.hears(other)
    assert proxy.hears(ADDRESS)
    assert not tracked.is_connected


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
