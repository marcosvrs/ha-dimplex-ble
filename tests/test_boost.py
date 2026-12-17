"""Boost (ConfigR Runback): RunbackTime minutes, then the setpoint; 0 ends it.

The fake heater below behaves as AM2086 did on 2026-11-25: Boost from a
continuous mode reads Manual with the duration code in byte 3, Boost from a timer
programme keeps the programme, and ending Boost restores the previous mode.
"""

from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock

import pytest
from conftest import FakeProxy, add_settings, gatt_failure
from homeassistant.components.climate import ClimateEntityFeature, HVACMode
from homeassistant.exceptions import ServiceValidationError
from homeassistant.util import dt as dt_util
from pytest_homeassistant.common import MockConfigEntry
from test_connection_mode import make_entry, setup
from test_entities import ADDRESS, PROXY, make_coordinator, snapshot

from custom_components.dimplex_ble import link as link_module
from custom_components.dimplex_ble.climate import (
    AUTO_PRESETS,
    HEAT_PRESETS,
    DimplexClimate,
)
from custom_components.dimplex_ble.const import (
    CONF_ADDRESS,
    CONF_BOOST_MINUTES,
    CONF_PROXY_SOURCE,
    CONF_SYNC_CLOCK,
    DOMAIN,
)
from custom_components.dimplex_ble.errors import HeaterUnavailableError
from custom_components.dimplex_ble.protocol import (
    AWAY_MODE,
    BOOST_REMAINING,
    BOOST_TEMPERATURE,
    CLOCK,
    HEATING_MODE,
    SETPOINT,
    DimplexProtocolError,
    encode_away_mode,
    encode_boost_minutes,
    encode_clock,
    parse_snapshot,
)

pytestmark = pytest.mark.usefixtures("skip_dependencies")

FROST = bytes((4, 0, 0, 0, 0, 0))
USER_TIMER = bytes((1, 3, 0, 0, 0, 0))


def test_minutes_encode_little_endian_up_to_240() -> None:
    assert encode_boost_minutes(30) == b"\x1e\x00"
    assert encode_boost_minutes(240) == b"\xf0\x00"
    assert encode_boost_minutes(0) == b"\x00\x00"
    for minutes in (241, -1, True):
        with pytest.raises(DimplexProtocolError):
            encode_boost_minutes(minutes)


@pytest.mark.parametrize(
    ("remaining", "temperature", "expected"),
    [
        (b"\x1d\x00", b"\x15\x00", (29, 21)),
        (b"\x1d", b"\x15\x01", (None, None)),
        (None, b"\x00\x00", (None, None)),
    ],
)
def test_snapshot_reads_boost(remaining, temperature, expected) -> None:
    values = {BOOST_TEMPERATURE: temperature}
    if remaining is not None:
        values[BOOST_REMAINING] = remaining
    snapshot = parse_snapshot(values)
    assert (snapshot.boost_minutes_left, snapshot.boost_temperature_c) == expected


def heater(
    proxy: FakeProxy, mode: bytes, boost_temperature: bytes = b"\x16\x00"
) -> FakeProxy:
    """Keep live register reads in sync with commands this fake applies."""
    for address in (BOOST_REMAINING, BOOST_TEMPERATURE):
        proxy.services.add(address)
    proxy.values[BOOST_REMAINING] = b"\x00\x00"
    proxy.values[BOOST_TEMPERATURE] = boost_temperature
    proxy.values[HEATING_MODE] = mode
    before = {"mode": mode}

    def on_write(address, payload) -> None:
        values = proxy.values
        if address == BOOST_REMAINING and payload != b"\x00\x00":
            before["mode"] = values[HEATING_MODE]
            values[BOOST_REMAINING] = payload
            timer = values[HEATING_MODE][0] == 1
            values[HEATING_MODE] = (
                values[HEATING_MODE][:3] if timer else bytes((2, 0, 0))
            ) + bytes((2, 0, 0))
        elif address == BOOST_REMAINING:
            values[BOOST_REMAINING] = payload
            values[HEATING_MODE] = before["mode"]
        elif address in (AWAY_MODE, BOOST_TEMPERATURE, SETPOINT, HEATING_MODE):
            values[address] = payload

    proxy.on_write = on_write
    return proxy


def writes(proxy: FakeProxy) -> list[tuple[str, bytes]]:
    return [
        (e[1][4:8], e[2])
        for e in proxy.events
        if e[0] == "write" and e[1][4:8] in ("1027", "1023", "1001", "102a")
    ]


@pytest.fixture
def away_now(hass, freezer) -> datetime:
    freezer.move_to("2026-11-25T12:15:20+00:00")
    return dt_util.now()


def allow_away(proxy: FakeProxy, now: datetime) -> None:
    """Expose valid Away and RTC records independently of the HA snapshot."""
    proxy.services.add(AWAY_MODE)
    proxy.services.add(CLOCK)
    proxy.values[AWAY_MODE] = encode_away_mode(False, now, 12)
    proxy.values[CLOCK] = encode_clock(now)


@pytest.fixture(autouse=True)
def no_settle(monkeypatch) -> None:
    monkeypatch.setattr(link_module, "BOOST_STOP_SETTLE_S", 0)


# --- The writes, over the real link and coordinator -------------------------


@pytest.mark.parametrize(
    ("ceiling", "minutes", "expected"),
    [
        (None, 30, 30),
        (b"\x01\x6a", 60, 60),
        (b"\x01\x67", 15, 15),
        (b"\x01\x00", 60, 60),
        (b"\x00\x67", 60, 60),
        (b"\x01\x67\x00", 60, 60),
    ],
)
async def test_start_writes_minutes_then_the_setpoint_in_one_link(
    hass, fake_bt, ceiling, minutes, expected
) -> None:
    proxy = heater(fake_bt.add(), FROST)
    if ceiling is not None:
        proxy.services.add((0, 0x1017))
        proxy.values[(0, 0x1017)] = ceiling
    coordinator = await setup(hass, make_entry(hass))
    proxy.events.clear()

    await coordinator.async_start_boost(minutes, 22)

    transaction = [
        (e[0], e[1][4:8])
        for e in proxy.events
        if e[0] in ("read", "write") and e[1][4:8] in ("1017", "1027", "1023")
    ]
    first_write = transaction.index(("write", "1027"))
    assert ("read", "1027") in transaction[:first_write]
    if ceiling is not None:
        assert ("read", "1017") in transaction[:first_write]
    assert transaction[first_write : first_write + 3] == [
        ("write", "1027"),
        ("read", "1027"),
        ("write", "1023"),
    ]

    assert writes(proxy) == [
        ("1027", expected.to_bytes(2, "little")),
        ("1023", b"\x16\x00"),
    ]
    assert coordinator.data.boost_minutes_left == expected
    assert coordinator.data.boost_temperature_c == 22
    assert coordinator.data.operating_mode_hex == "020000020000"


async def test_start_above_the_heater_limit_never_writes(hass, fake_bt) -> None:
    proxy = heater(fake_bt.add(), FROST)
    proxy.services.add((0, 0x1017))
    proxy.values[(0, 0x1017)] = b"\x01\x7c"
    coordinator = await setup(hass, make_entry(hass))
    proxy.values[(0, 0x1017)] = b"\x01\x67"  # Changed on the heater since setup.
    proxy.events.clear()
    reported: list[int | None] = []
    remove_listener = coordinator.async_add_listener(
        lambda: reported.append(coordinator.data.boost_minutes_left)
    )

    try:
        with pytest.raises(ServiceValidationError) as err:
            await coordinator.async_start_boost(60, 22)
    finally:
        remove_listener()

    assert err.value.translation_key == "boost_exceeds_heater_limit"
    assert err.value.translation_domain == DOMAIN
    assert err.value.translation_placeholders == {"minutes": "30"}
    assert writes(proxy) == []
    assert 60 not in reported


async def test_direct_start_with_zero_minutes_does_not_stop_boost(hass, fake_bt):
    proxy = heater(fake_bt.add(), FROST)
    proxy.values[BOOST_REMAINING] = encode_boost_minutes(30)
    coordinator = await setup(hass, make_entry(hass))
    proxy.events.clear()

    with pytest.raises(DimplexProtocolError, match=r"^Boost lasts 1 to 240 minutes$"):
        await coordinator.link.async_start_boost(0, 22, lambda _: None)

    assert not [event for event in proxy.events if event[0] == "write"]
    assert proxy.values[BOOST_REMAINING] == encode_boost_minutes(30)


@pytest.mark.parametrize("unreadable", [False, True], ids=["truncated", "read-refused"])
async def test_unknown_pre_write_countdown_never_writes_boost(
    hass, fake_bt, unreadable
):
    proxy = heater(fake_bt.add(), FROST)
    coordinator = await setup(hass, make_entry(hass))
    if unreadable:
        proxy.fail_read(BOOST_REMAINING, gatt_failure(2))
    else:
        proxy.values[BOOST_REMAINING] = b"\xff"
    proxy.events.clear()

    with pytest.raises(ServiceValidationError) as err:
        await coordinator.async_start_boost(30, 22)

    assert err.value.translation_key == "boost_not_started"
    assert writes(proxy) == []


@pytest.mark.parametrize(
    ("old_minutes", "readback"), [(0, 0), (0, 17), (18, 18), (30, 30), (31, 30)]
)
async def test_unconfirmed_countdown_never_writes_target(
    hass, fake_bt, old_minutes, readback
) -> None:
    proxy = heater(fake_bt.add(), FROST)
    proxy.values[BOOST_REMAINING] = encode_boost_minutes(old_minutes)

    def ignore_boost_write(address, _payload):
        if address == BOOST_REMAINING:
            # The heater may return the old countdown or an unexpected count.
            proxy.values[address] = encode_boost_minutes(readback)

    proxy.on_write = ignore_boost_write
    coordinator = await setup(hass, make_entry(hass))
    proxy.events.clear()

    with pytest.raises(ServiceValidationError) as err:
        await coordinator.async_start_boost(30, 22)

    assert err.value.translation_key == "boost_not_started"
    assert err.value.translation_domain == DOMAIN
    assert writes(proxy) == [("1027", b"\x1e\x00")]
    assert coordinator.data.boost_minutes_left == readback


@pytest.mark.parametrize("readback", [29, 30])
async def test_start_replaces_an_existing_countdown(hass, fake_bt, readback) -> None:
    proxy = heater(fake_bt.add(), FROST)
    proxy.values[BOOST_REMAINING] = encode_boost_minutes(18)
    apply = proxy.on_write

    def on_write(address, payload) -> None:
        apply(address, payload)
        if address == BOOST_REMAINING:
            proxy.values[address] = encode_boost_minutes(readback)

    proxy.on_write = on_write
    coordinator = await setup(hass, make_entry(hass))
    proxy.events.clear()

    await coordinator.async_start_boost(30, 22)

    assert writes(proxy) == [("1027", b"\x1e\x00"), ("1023", b"\x16\x00")]
    assert coordinator.data.boost_minutes_left == readback


async def test_unreadable_live_ceiling_reports_the_boost_operation(hass, fake_bt):
    proxy = heater(fake_bt.add(), FROST)
    proxy.services.add((0, 0x1017))
    proxy.values[(0, 0x1017)] = b"\x01\x7c"
    proxy.fail_read((0, 0x1017), gatt_failure(5))
    coordinator = await setup(hass, make_entry(hass))
    proxy.events.clear()

    with pytest.raises(HeaterUnavailableError, match="^GATT start boost failed$"):
        await coordinator.link.async_start_boost(30, 22, lambda _: None)

    assert writes(proxy) == []


async def test_a_mode_write_ends_boost_first_and_reads_the_result(
    hass, fake_bt
) -> None:
    proxy = heater(fake_bt.add(), USER_TIMER)
    coordinator = await setup(hass, make_entry(hass))
    await coordinator.async_start_boost(60, 22)
    assert coordinator.data.operating_mode_hex == "010300020000"
    proxy.events.clear()

    await coordinator.async_set_heating_mode(bytes((2, 0, 0, 0, 0, 0)))

    assert writes(proxy) == [("1027", b"\x00\x00"), ("1001", bytes((2, 0, 0, 0, 0, 0)))]
    assert coordinator.data.boost_minutes_left == 0
    assert coordinator.data.operating_mode_hex == "020000000000"


async def test_acknowledged_but_ignored_cancel_does_not_confirm_zero(
    hass, fake_bt
) -> None:
    proxy = heater(fake_bt.add(), USER_TIMER)
    coordinator = await setup(hass, make_entry(hass))
    await coordinator.async_start_boost(30, 22)
    proxy.on_write = lambda *_: None  # The countdown survives the cancel ACK.
    proxy.events.clear()
    reported = []
    remove_listener = coordinator.async_add_listener(
        lambda: reported.append(coordinator.data.boost_minutes_left)
    )

    try:
        with pytest.raises(ServiceValidationError) as err:
            await coordinator.async_set_heating_mode(bytes((2, 0, 0, 0, 0, 0)))
    finally:
        remove_listener()

    assert err.value.translation_key == "boost_not_stopped"
    assert err.value.translation_domain == DOMAIN
    assert writes(proxy) == [("1027", b"\x00\x00")]
    assert 0 not in reported
    assert coordinator.data.boost_minutes_left == 30


@pytest.mark.parametrize("operation", ["end boost", "start away"])
async def test_transport_failure_names_the_command(hass, fake_bt, away_now, operation):
    proxy = heater(fake_bt.add(), FROST)
    allow_away(proxy, away_now)
    coordinator = await setup(hass, make_entry(hass))

    def fail_write(_address, _payload):
        raise gatt_failure(0x0E)

    proxy.on_write = fail_write
    with pytest.raises(HeaterUnavailableError, match=rf"^GATT {operation} failed$"):
        if operation == "end boost":
            await coordinator.link.async_end_boost()
        else:
            until = (away_now + timedelta(hours=1)).replace(second=0, tzinfo=None)
            await coordinator.link.async_start_away(
                until, 7, on_boost_stop=lambda: None
            )


# --- The climate entity -------------------------------------------------------


def climate(hass, *, minutes=0, mode_hex="040000000000", boost_temperature=22, **kw):
    if options := kw.pop("options", None):
        add_settings(hass, **options)
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_ADDRESS: ADDRESS, CONF_PROXY_SOURCE: PROXY},
    )
    _, coordinator = make_coordinator(
        hass,
        entry=entry,
        data=snapshot(
            mode_hex=mode_hex,
            boost_minutes_left=minutes,
            boost_temperature_c=boost_temperature,
            **kw,
        ),
    )
    coordinator.async_start_boost = AsyncMock()
    coordinator.async_set_heating_mode = AsyncMock()
    coordinator.async_write = AsyncMock()
    coordinator.async_request_refresh = AsyncMock()
    coordinator.async_set_away_mode = AsyncMock()
    return coordinator, DimplexClimate(coordinator)


def test_boost_is_a_preset_of_both_modes() -> None:
    assert "boost" in HEAT_PRESETS
    assert "boost" in AUTO_PRESETS


async def test_boost_starts_with_the_option_length_and_heater_temperature(
    hass,
) -> None:
    coordinator, entity = climate(hass, options={CONF_BOOST_MINUTES: 30})

    await entity.async_set_preset_mode("boost")

    coordinator.async_start_boost.assert_awaited_once_with(30, 22)


async def test_boost_defaults_to_an_hour(hass) -> None:
    coordinator, entity = climate(hass)
    await entity.async_set_preset_mode("boost")
    coordinator.async_start_boost.assert_awaited_once_with(60, 22)


async def test_boost_from_a_continuous_mode_is_heat_with_a_target(hass) -> None:
    coordinator, entity = climate(hass, minutes=29, mode_hex="020000010000")

    assert entity.preset_mode == "boost"
    assert entity.hvac_mode == HVACMode.HEAT
    assert entity.preset_modes == HEAT_PRESETS
    assert entity.native_target_temperature == 21

    await entity.async_set_preset_mode("boost")
    coordinator.async_start_boost.assert_not_awaited()  # already running


@pytest.mark.parametrize("mode", [None, HVACMode.AUTO])
async def test_boost_from_a_timer_programme_stays_auto_with_a_target(hass, mode) -> None:
    coordinator, entity = climate(hass, minutes=29, mode_hex="010300010000")

    assert entity.hvac_mode == HVACMode.AUTO
    assert entity.preset_modes == AUTO_PRESETS
    assert entity.supported_features & ClimateEntityFeature.TARGET_TEMPERATURE
    assert entity.native_target_temperature == 21

    coordinator.link.async_write = AsyncMock()
    await entity.async_set_temperature(temperature=23, hvac_mode=mode)
    coordinator.link.async_write.assert_awaited_once()  # the setpoint, in Boost
    with pytest.raises(ServiceValidationError):
        await entity.async_set_temperature(temperature=23, hvac_mode=HVACMode.HEAT)


async def test_another_preset_is_a_mode_write(hass) -> None:
    """The coordinator ends Boost first (see the link-level test above)."""
    coordinator, entity = climate(hass, minutes=29, mode_hex="020000010000")

    await entity.async_set_preset_mode("eco")

    coordinator.async_set_heating_mode.assert_awaited_once_with(
        b"\x03\x00\x00\x00\x00\x00"
    )


async def test_away_during_boost_goes_to_the_away_write(hass) -> None:
    coordinator, entity = climate(hass, minutes=29, mode_hex="020000010000")
    await entity.async_set_preset_mode("away")
    coordinator.async_set_away_mode.assert_awaited_once_with()
    coordinator.async_set_heating_mode.assert_not_awaited()


async def test_a_mode_change_during_boost_is_a_mode_write(hass) -> None:
    coordinator, entity = climate(hass, minutes=29, mode_hex="010300010000")

    await entity.async_set_hvac_mode(HVACMode.HEAT)

    coordinator.async_set_heating_mode.assert_awaited_once()


async def test_the_same_mode_keeps_boost_running(hass) -> None:
    """Review round 8: set_hvac_mode to the current mode changes nothing."""
    coordinator, entity = climate(hass, minutes=29, mode_hex="020000010000")

    await entity.async_set_hvac_mode(HVACMode.HEAT)

    coordinator.async_set_heating_mode.assert_not_awaited()


def test_boost_is_not_offered_in_away(hass) -> None:
    _, entity = climate(hass, away_active=True)
    assert entity.preset_mode == "away"
    assert "boost" not in entity.preset_modes
    assert "away" in entity.preset_modes


@pytest.mark.parametrize(
    "kw",
    [
        {"boost_temperature": None},
        {"boost_temperature": 64},
        {"minimum": None},
    ],
)
async def test_boost_needs_a_valid_heater_temperature(hass, kw) -> None:
    coordinator, entity = climate(hass, **kw)

    with pytest.raises(ServiceValidationError) as err:
        await entity.async_set_preset_mode("boost")
    assert err.value.translation_domain == DOMAIN
    assert err.value.translation_key == "boost_unavailable"
    coordinator.async_start_boost.assert_not_awaited()


@pytest.mark.parametrize("temperature", [5, 30])
async def test_boost_may_use_the_ends_of_the_setpoint_range(hass, temperature) -> None:
    coordinator, entity = climate(hass, boost_temperature=temperature)

    await entity.async_set_preset_mode("boost")

    coordinator.async_start_boost.assert_awaited_once_with(60, temperature)


async def test_boost_without_data_is_unavailable(hass) -> None:
    coordinator, entity = climate(hass)
    coordinator.data = None
    with pytest.raises(ServiceValidationError):
        await entity.async_set_preset_mode("boost")


# --- Boost and Away never overlap (adversarial review 2026-11-25) -------------


async def test_away_started_meanwhile_stops_a_pending_boost(hass, fake_bt) -> None:
    """Away from the return-time entity runs outside the climate's call queue."""
    proxy = heater(fake_bt.add(), FROST)
    coordinator = await setup(hass, make_entry(hass))
    proxy.events.clear()

    async with coordinator._away_lock:  # an Away write is in progress
        start = hass.async_create_task(coordinator.async_start_boost(30, 22))
        await asyncio.sleep(0)
        coordinator.data = replace(coordinator.data, away_active=True)

    with pytest.raises(ServiceValidationError) as err:
        await start
    assert err.value.translation_key == "boost_not_in_away"
    assert writes(proxy) == []


async def test_entering_away_ends_a_running_boost_first(
    hass, fake_bt, away_now
) -> None:
    proxy = heater(fake_bt.add(), FROST)
    allow_away(proxy, away_now)
    coordinator = await setup(hass, make_entry(hass))
    await coordinator.async_start_boost(30, 22)
    proxy.events.clear()

    await coordinator.async_set_away_mode(until=away_now + timedelta(hours=13))

    boost_and_away = [
        (e[1][4:8], e[2][:1])
        for e in proxy.events
        if e[0] == "write" and e[1][4:8] in ("1027", "102a")
    ]
    assert boost_and_away == [("1027", b"\x00"), ("102a", b"\x01")]


@pytest.mark.parametrize("target", [7, 18])
async def test_entering_away_without_boost_writes_only_away(
    hass, fake_bt, away_now, target
) -> None:
    proxy = heater(fake_bt.add(), FROST)
    allow_away(proxy, away_now)
    proxy.values[AWAY_MODE] = encode_away_mode(False, away_now, 12)
    coordinator = await setup(hass, make_entry(hass))
    proxy.events.clear()

    until = away_now + timedelta(hours=13)
    # The target changed on the heater since the last poll.
    proxy.values[AWAY_MODE] = encode_away_mode(False, away_now, target)
    await coordinator.async_set_away_mode(until=until)

    assert writes(proxy) == [("102a", encode_away_mode(True, until, target))]
    assert coordinator.data.away_active is True
    assert coordinator.data.away_until == until.replace(second=0, tzinfo=None)
    assert coordinator.data.away_target_temperature_c == target


@pytest.mark.parametrize("readback", ["inactive", "wrong-minute", "read-refused"])
async def test_away_ack_requires_matching_active_readback(
    hass, fake_bt, away_now, readback
) -> None:
    proxy = heater(fake_bt.add(), FROST)
    allow_away(proxy, away_now)
    coordinator = await setup(hass, make_entry(hass))
    until = away_now + timedelta(hours=1)
    wrong_minute = (until - timedelta(minutes=1)).replace(second=0, tzinfo=None)

    def on_write(address, payload) -> None:
        if address != AWAY_MODE:
            return
        if readback == "wrong-minute":
            proxy.values[address] = encode_away_mode(True, wrong_minute, payload[-1])
        elif readback == "inactive":
            proxy.values[address] = b"\x00" + payload[1:]
        else:
            proxy.fail_read(AWAY_MODE, gatt_failure(2))

    proxy.on_write = on_write
    proxy.events.clear()
    reported = []
    remove_listener = coordinator.async_add_listener(
        lambda: reported.append(
            (coordinator.data.away_active, coordinator.data.away_until)
        )
    )

    try:
        with pytest.raises(ServiceValidationError) as err:
            await coordinator.async_set_away_mode(until=until)
    finally:
        remove_listener()

    assert err.value.translation_key == "away_not_confirmed"
    assert err.value.translation_domain == DOMAIN
    assert [address for address, _ in writes(proxy)] == ["102a"]
    actual = (coordinator.data.away_active, coordinator.data.away_until)
    assert (True, until.replace(second=0, tzinfo=None)) not in reported
    if readback == "wrong-minute":
        assert actual == (True, wrong_minute)
        assert actual in reported
    else:
        assert not actual[0]
        assert not any(is_active for is_active, _ in reported)


async def test_boost_is_recorded_before_the_away_lock_is_released(
    hass, fake_bt
) -> None:
    heater(fake_bt.add(), FROST)
    coordinator = await setup(hass, make_entry(hass))
    coordinator.async_refresh = AsyncMock()  # the poll after Boost is slow

    await coordinator.async_start_boost(30, 22)

    assert coordinator.data.boost_minutes_left == 30


async def test_in_away_the_target_is_the_away_temperature(hass) -> None:
    coordinator, entity = climate(
        hass, mode_hex="010500000000", away_active=True, away_target_temperature_c=10
    )
    coordinator._async_write_away_temperature = AsyncMock()

    assert entity.native_target_temperature == 10
    await entity.async_set_temperature(temperature=12)

    coordinator._async_write_away_temperature.assert_awaited_once_with(12)
    coordinator.async_write.assert_not_awaited()


async def test_written_state_reaches_entities_before_the_poll(hass, fake_bt) -> None:
    """always_update=False: a poll reading the same values would notify no one."""
    heater(fake_bt.add(), FROST)
    coordinator = await setup(hass, make_entry(hass))
    coordinator.async_refresh = AsyncMock()
    updates: list[int] = []
    coordinator.async_add_listener(lambda: updates.append(1))

    await coordinator.async_start_boost(30, 22)

    assert updates


@pytest.mark.parametrize(
    "deadline",
    [
        timedelta(hours=-1),
        timedelta(seconds=20),
        datetime(2256, 1, 1),
        datetime.max.replace(tzinfo=timezone(timedelta(hours=-5))),
    ],
    ids=["past", "current-wire-minute", "unencodable-year", "local-time-overflow"],
)
async def test_a_refused_away_request_keeps_boost_running(
    hass, fake_bt, away_now, deadline
) -> None:
    """Validate the encoded return time before ending Boost."""
    proxy = heater(fake_bt.add(), FROST)
    allow_away(proxy, away_now)
    coordinator = await setup(hass, make_entry(hass))
    await coordinator.async_start_boost(30, 22)
    proxy.events.clear()
    until = away_now + deadline if isinstance(deadline, timedelta) else deadline

    with pytest.raises(ServiceValidationError) as err:
        await coordinator.async_set_away_mode(until=until)

    assert err.value.translation_key == "invalid_away_until"
    assert [e for e in proxy.events if e[0] == "write"] == []
    assert coordinator.data.boost_minutes_left == 30


async def test_away_checks_fresh_heater_clock_before_ending_boost(
    hass, fake_bt, away_now
) -> None:
    add_settings(hass, **{CONF_SYNC_CLOCK: True})
    proxy = heater(fake_bt.add(), FROST)
    allow_away(proxy, away_now)
    coordinator = await setup(hass, make_entry(hass))
    until = away_now + timedelta(minutes=2)
    # Changed since setup: the deadline is in the heater's current minute.
    proxy.values[CLOCK] = encode_clock(until)
    proxy.values[BOOST_REMAINING] = encode_boost_minutes(30)
    proxy.events.clear()

    with pytest.raises(ServiceValidationError) as err:
        await coordinator.async_set_away_mode(until=until)

    assert err.value.translation_key == "invalid_away_until"
    assert any(e[0] == "read" and e[1][4:8] == "0006" for e in proxy.events)
    assert not [e for e in proxy.events if e[0] == "write"]
    assert proxy.values[BOOST_REMAINING] == encode_boost_minutes(30)


@pytest.mark.parametrize(
    ("address", "error"),
    [(CLOCK, "away_clock_unavailable"), (BOOST_REMAINING, "boost_state_unavailable")],
)
async def test_away_does_not_write_when_a_required_read_is_invalid(
    hass, fake_bt, away_now, address, error
) -> None:
    proxy = heater(fake_bt.add(), FROST)
    allow_away(proxy, away_now)
    coordinator = await setup(hass, make_entry(hass))
    proxy.values[address] = b"\xff"
    proxy.events.clear()

    with pytest.raises(ServiceValidationError) as err:
        await coordinator.async_set_away_mode(until=away_now + timedelta(hours=1))

    assert err.value.translation_key == error
    assert not [e for e in proxy.events if e[0] == "write"]


@pytest.mark.parametrize("clock", ["heater", "host"])
async def test_away_rechecks_the_deadline_and_reports_a_confirmed_boost_stop(
    hass, fake_bt, away_now, freezer, clock
) -> None:
    add_settings(hass, **{CONF_SYNC_CLOCK: False})
    proxy = heater(fake_bt.add(), FROST)
    allow_away(proxy, away_now)
    coordinator = await setup(hass, make_entry(hass))
    await coordinator.async_start_boost(30, 22)
    until = away_now + timedelta(minutes=1)
    apply = proxy.on_write

    def on_write(address, payload) -> None:
        apply(address, payload)
        if address == BOOST_REMAINING and payload == b"\x00\x00":
            if clock == "heater":
                proxy.values[CLOCK] = encode_clock(until)
            else:
                freezer.move_to(until)

    proxy.on_write = on_write
    proxy.events.clear()
    reported = []
    remove_listener = coordinator.async_add_listener(
        lambda: reported.append(coordinator.data.boost_minutes_left)
    )

    try:
        with pytest.raises(ServiceValidationError) as err:
            await coordinator.async_set_away_mode(until=until)
    finally:
        remove_listener()

    assert err.value.translation_key == "invalid_away_until"
    assert writes(proxy) == [("1027", b"\x00\x00")]
    assert coordinator.data.away_active is False
    assert coordinator.data.boost_minutes_left == 0
    assert 0 in reported


async def test_a_boost_snapshot_keeps_the_programme_auto_resumes(hass) -> None:
    """Codex review: restart during a Home All Day Boost, then Heat -> Auto."""
    coordinator, entity = climate(hass, minutes=29, mode_hex="010200010000")
    assert entity.preset_mode == "boost"

    coordinator.data = snapshot(mode_hex="020000000000")  # now Heat
    await entity.async_set_hvac_mode(HVACMode.AUTO)

    coordinator.async_set_heating_mode.assert_awaited_once_with(
        b"\x01\x02\x00\x00\x00\x00"
    )
