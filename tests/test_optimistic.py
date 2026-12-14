"""Optimistic UI: a change shows at once, and a failed write shows the heater's."""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
from collections.abc import Iterator
from datetime import datetime
from unittest.mock import AsyncMock

import pytest
from bleak.exc import BleakError
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from pytest_homeassistant.common import MockConfigEntry
from test_connection_mode import make_entry, setup
from test_coordinator import FakeLink
from test_entities import snapshot

from custom_components.dimplex_ble.climate import DimplexClimate
from custom_components.dimplex_ble.const import CONF_ADDRESS, CONF_PROXY_SOURCE, DOMAIN
from custom_components.dimplex_ble.coordinator import DimplexCoordinator
from custom_components.dimplex_ble.diagnostics import (
    async_get_config_entry_diagnostics,
)
from custom_components.dimplex_ble.errors import HeaterUnavailableError
from custom_components.dimplex_ble.protocol import (
    AWAY_MODE,
    DISPLAY_UNIT,
    SETBACK,
    SOUND,
    encode_away_mode,
    encode_preset_mode,
)
from custom_components.dimplex_ble.requested import Requested
from custom_components.dimplex_ble.switch import DimplexOpenWindowDetectionSwitch

pytestmark = pytest.mark.usefixtures("skip_dependencies")

UNIT = "select.dimplex_panel_heater_am6532_display_temperature_unit"
SOUND_SWITCH = "switch.dimplex_panel_heater_am6532_sound"


def requested_setpoint(
    requested: Requested[str], value: int, reported: int = 20
) -> dict[str, object]:
    return requested.request({"setpoint": value}, lambda _: reported)


def test_a_written_request_stays_shown_until_the_next_poll() -> None:
    requested: Requested[str] = Requested()
    tokens = requested_setpoint(requested, 21)
    assert requested.report("setpoint", 20) == 21  # a poll before the write
    assert requested.settle(tokens, {"setpoint": 21}, kept=True) == {}
    assert requested.report("setpoint", 20) == 20  # settled: the heater decides


def test_a_failed_request_shows_the_heaters_last_report() -> None:
    requested: Requested[str] = Requested()
    tokens = requested_setpoint(requested, 21)
    requested.report("setpoint", 19)  # changed on the heater meanwhile
    assert requested.settle(tokens, {"setpoint": 21}, kept=False) == {"setpoint": 19}


def test_a_newer_request_outlives_the_older_one() -> None:
    requested: Requested[str] = Requested()
    first = requested_setpoint(requested, 21)
    second = requested_setpoint(requested, 22, reported=21)  # 21 isn't the heater's
    assert requested.settle(first, {"setpoint": 21}, kept=False) == {}
    assert list(requested) == ["setpoint"]
    assert requested.settle(second, {"setpoint": 22}, kept=False) == {"setpoint": 20}


def test_an_older_write_that_lands_becomes_the_report() -> None:
    """21 then 22: if 21 is written and 22 fails, the heater holds 21."""
    requested: Requested[str] = Requested()
    first = requested_setpoint(requested, 21)
    second = requested_setpoint(requested, 22)
    assert requested.settle(first, {"setpoint": 21}, kept=True) == {}
    assert requested.settle(second, {"setpoint": 22}, kept=False) == {"setpoint": 21}


def test_each_key_settles_on_its_own() -> None:
    requested: Requested[str] = Requested()
    tokens = requested.request({"mode": "eco", "setpoint": 21}, lambda _: None)
    requested.request({"mode": "manual"}, lambda _: None)  # newer, still writing
    assert requested.settle(tokens, {"mode": "eco", "setpoint": 21}, kept=False) == {
        "setpoint": None
    }
    assert list(requested) == ["mode"]


def test_the_same_value_requested_twice_settles_by_request() -> None:
    requested: Requested[str] = Requested()
    first = requested_setpoint(requested, 21)
    second = requested_setpoint(requested, 21)
    assert requested.settle(first, {"setpoint": 21}, kept=False) == {}  # still writing
    assert requested.report("setpoint", 20) == 21
    assert requested.settle(second, {"setpoint": 21}, kept=True) == {}


async def call(hass, proxy, domain: str, service: str, data: dict) -> asyncio.Task:
    """Start the service and return once it waits at the heater's held connect."""
    proxy.connect_held.clear()
    task = hass.async_create_task(
        hass.services.async_call(domain, service, data, blocking=True)
    )
    async with asyncio.timeout(5):
        await proxy.connect_held.wait()
    return task


@contextlib.contextmanager
def held_connect(hass, proxy) -> Iterator[asyncio.Future[None]]:
    """Hold the heater's connect; release it even when an assertion fails.

    A failed assertion with the connect still held would leave the service
    call pending, and the test would hang instead of failing.
    """
    proxy.connect_gate = gate = hass.loop.create_future()
    try:
        yield gate
    finally:
        if not gate.done():
            gate.set_result(None)


async def test_a_selected_unit_shows_before_the_heater_answers(hass, fake_bt) -> None:
    proxy = fake_bt.add()
    await setup(hass, make_entry(hass))
    assert hass.states.get(UNIT).state == "celsius"
    proxy.on_write = proxy.values.__setitem__  # the heater keeps what it gets

    with held_connect(hass, proxy):
        task = await call(
            hass,
            proxy,
            "select",
            "select_option",
            {"entity_id": UNIT, "option": "fahrenheit"},
        )
        assert not task.done()
        assert hass.states.get(UNIT).state == "fahrenheit"
    await task
    assert hass.states.get(UNIT).state == "fahrenheit"


async def test_a_failed_write_shows_the_heaters_value_again(hass, fake_bt) -> None:
    proxy = fake_bt.add()
    await setup(hass, make_entry(hass))
    with held_connect(hass, proxy):
        task = await call(
            hass, proxy, "switch", "turn_off", {"entity_id": SOUND_SWITCH}
        )
        assert hass.states.get(SOUND_SWITCH).state == "off"
        proxy.connect_error = BleakError("heater gone")
    with pytest.raises(HomeAssistantError):
        await task
    await hass.async_block_till_done()
    assert hass.states.get(SOUND_SWITCH).state == "on"  # the heater's last report


CLIMATE = "climate.dimplex_panel_heater_am6532"


def shown(hass) -> tuple[str, str]:
    state = hass.states.get(CLIMATE)
    return state.state, state.attributes["preset_mode"]


async def test_a_chosen_preset_shows_with_its_mode_before_the_heater_answers(
    hass, fake_bt
) -> None:
    proxy = fake_bt.add()
    await setup(hass, make_entry(hass))
    before = shown(hass)
    assert before != ("heat", "eco")
    proxy.on_write = proxy.values.__setitem__  # the heater keeps what it gets

    with held_connect(hass, proxy):
        task = await call(
            hass,
            proxy,
            "climate",
            "set_preset_mode",
            {"entity_id": CLIMATE, "preset_mode": "eco"},
        )
        assert not task.done()
        assert shown(hass) == ("heat", "eco")
    await task
    assert shown(hass) == ("heat", "eco")


async def test_a_failed_hvac_mode_shows_the_heaters_mode_and_preset_again(
    hass, fake_bt
) -> None:
    proxy = fake_bt.add()
    await setup(hass, make_entry(hass))
    before = shown(hass)
    assert before[0] == "heat"
    with held_connect(hass, proxy):
        task = await call(
            hass,
            proxy,
            "climate",
            "set_hvac_mode",
            {"entity_id": CLIMATE, "hvac_mode": "auto"},
        )
        assert shown(hass) == ("auto", "user_timer")
        proxy.connect_error = BleakError("heater gone")
    with pytest.raises(HomeAssistantError):
        await task
    await hass.async_block_till_done()
    assert shown(hass) == before


async def test_frost_protect_shows_its_7_degrees_before_the_heater_answers(
    hass, fake_bt
) -> None:
    proxy = fake_bt.add()
    await setup(hass, make_entry(hass))
    assert hass.states.get(CLIMATE).attributes["temperature"] != 7

    with held_connect(hass, proxy):
        await call(
            hass,
            proxy,
            "climate",
            "set_preset_mode",
            {"entity_id": CLIMATE, "preset_mode": "frost_protect"},
        )
        assert hass.states.get(CLIMATE).attributes["temperature"] == 7


async def test_a_poll_during_the_write_keeps_showing_the_request(hass, fake_bt) -> None:
    proxy = fake_bt.add()
    coordinator = await setup(hass, make_entry(hass))
    proxy.values[DISPLAY_UNIT] = b"\x00"

    with pytest.raises(RuntimeError):
        with coordinator.async_show({"display_unit": 1}):
            await coordinator.async_refresh()
            assert coordinator.data.display_unit == 1
            proxy.values[DISPLAY_UNIT] = b"\x01"  # changed on the heater
            await coordinator.async_refresh()
            raise RuntimeError("write failed")
    assert coordinator.data.display_unit == 1  # the last poll's report


async def test_a_failed_new_setting_is_removed_again(hass, fake_bt) -> None:
    proxy = fake_bt.add()
    coordinator = await setup(hass, make_entry(hass))
    address = (9, 0x9999)
    del proxy  # nothing is written

    with pytest.raises(RuntimeError):
        with coordinator.async_show(settings={address: b"\x01"}):
            assert coordinator.settings[address] == b"\x01"
            raise RuntimeError("write failed")
    assert address not in coordinator.settings


class GatedLink(FakeLink):
    """FakeLink whose writes wait for ``gate`` and may fail per method."""

    def __init__(self) -> None:
        super().__init__()
        self.gate = asyncio.Event()
        self.fail: dict[str, Exception] = {}
        # One gate per call, in call order, when given.
        self.gates: list[asyncio.Event] = []
        # Holds the next poll after it started, when set.
        self.snapshot_gate: asyncio.Event | None = None

    async def _wait(self, method: str) -> None:
        await (self.gates.pop(0) if self.gates else self.gate).wait()
        if method in self.fail:
            raise self.fail[method]

    async def async_write(self, address, payload):
        await self._wait("write")
        await super().async_write(address, payload)

    async def async_write_many(self, writes):
        await self._wait("write_many")
        await super().async_write_many(writes)

    async def async_end_boost(self):
        await self._wait("end_boost")
        await super().async_end_boost()

    async def async_start_away(self, until, fallback_target, *, on_boost_stop):
        await self._wait("start_away")
        return await super().async_start_away(
            until, fallback_target, on_boost_stop=on_boost_stop
        )

    async def async_read_then_write(self, address, build, *, read_back=False):
        await self._wait("read_then_write")
        return await super().async_read_then_write(address, build, read_back=read_back)

    async def async_snapshot(self, settings, programmes):
        report = self.snapshot  # read when the poll starts
        gate, self.snapshot_gate = self.snapshot_gate, None  # holds one poll
        if gate is not None:
            await gate.wait()
        self.snapshot, kept = report, self.snapshot
        try:
            return await super().async_snapshot(settings, programmes)
        finally:
            self.snapshot = kept


def gated(hass, data) -> tuple[DimplexCoordinator, GatedLink]:
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="Dimplex Heater 1",
        data={CONF_ADDRESS: "AA:BB:CC:DD:EE:20", CONF_PROXY_SOURCE: "proxy"},
    )
    entry.add_to_hass(hass)
    link = GatedLink()
    coordinator = DimplexCoordinator(hass, entry, link)  # type: ignore[arg-type]
    coordinator.data = data
    coordinator.async_refresh = AsyncMock()  # type: ignore[method-assign]
    coordinator.async_request_refresh = AsyncMock()  # type: ignore[method-assign]
    return coordinator, link


async def started(hass, action) -> asyncio.Task:
    task = hass.async_create_task(action)
    for _ in range(5):
        await asyncio.sleep(0)
    assert not task.done()
    return task


MANUAL = "0201"
ECO = encode_preset_mode("eco")
UNTIL = datetime(2030, 1, 1, 8, 0)


async def test_a_new_target_shows_while_it_is_written(hass) -> None:
    coordinator, link = gated(hass, snapshot(mode_hex=MANUAL, setpoint=20))
    task = await started(
        hass, DimplexClimate(coordinator).async_set_temperature(temperature=23)
    )
    assert coordinator.data.setpoint_c == 23
    link.gate.set()
    await task
    assert coordinator.data.setpoint_c == 23


async def test_leaving_auto_shows_manual_at_the_new_target(hass) -> None:
    coordinator, link = gated(hass, snapshot(mode_hex="0103", setpoint=8))
    task = await started(hass, coordinator.async_set_target(22))
    assert coordinator.data.operating_mode_hex == encode_preset_mode("manual").hex()
    assert coordinator.data.setpoint_c == 22
    link.fail["write_many"] = HeaterUnavailableError("gone")
    link.gate.set()
    with pytest.raises(HomeAssistantError):
        await task
    assert (coordinator.data.operating_mode_hex, coordinator.data.setpoint_c) == (
        "0103",
        8,
    )


async def test_a_mode_change_shows_boost_ended_only_after_confirmation(hass) -> None:
    coordinator, link = gated(hass, snapshot(mode_hex=MANUAL, boost_minutes_left=30))
    task = await started(hass, coordinator.async_set_heating_mode(ECO))
    assert coordinator.data.operating_mode_hex == ECO.hex()
    assert coordinator.data.boost_minutes_left == 30
    link.fail["write_many"] = HeaterUnavailableError("gone")
    link.gate.set()
    with pytest.raises(HomeAssistantError):
        await task
    # Boost really ended before the mode write failed.
    assert coordinator.data.boost_minutes_left == 0
    assert coordinator.data.operating_mode_hex == MANUAL


async def test_a_mode_change_shows_away_left(hass) -> None:
    coordinator, link = gated(
        hass, snapshot(mode_hex="0105", away_active=True, away_until=UNTIL)
    )
    task = await started(hass, coordinator.async_set_heating_mode(ECO))
    assert coordinator.data.away_active is False
    assert coordinator.data.operating_mode_hex == ECO.hex()
    link.gate.set()
    await task
    assert coordinator.data.away_active is False
    assert link.writes[0][0][0] == AWAY_MODE


async def test_starting_away_waits_for_confirmation_before_showing_it(hass) -> None:
    coordinator, link = gated(
        hass, snapshot(mode_hex=MANUAL, away_active=False, boost_minutes_left=30)
    )
    link.boost_running = True
    task = await started(hass, coordinator.async_set_away_mode(until=UNTIL))
    assert DimplexClimate(coordinator).preset_mode == "boost"
    assert coordinator.data.away_active is False
    assert coordinator.data.away_until is None
    assert coordinator.data.boost_minutes_left == 30
    link.gate.set()
    await task
    assert DimplexClimate(coordinator).preset_mode == "away"
    assert coordinator.data.away_until == UNTIL
    assert coordinator.data.boost_minutes_left == 0


async def test_boost_shows_its_confirmed_minutes_at_once(hass) -> None:
    coordinator, link = gated(hass, snapshot(mode_hex=MANUAL, away_active=False))
    link.boost_readback_minutes = 44
    task = await started(hass, coordinator.async_start_boost(45, 25))
    assert coordinator.data.boost_minutes_left == 44
    assert coordinator.data.setpoint_c == 25  # Boost's target
    link.gate.set()
    await task
    assert coordinator.data.boost_minutes_left == 44


@pytest.mark.parametrize(
    ("data", "action", "field", "value"),
    [
        (
            snapshot(boost_temperature_c=22),
            lambda c: c.async_set_boost_temperature(25),
            "boost_temperature_c",
            25,
        ),
        (
            snapshot(away_active=True, away_until=UNTIL, away_target_temperature_c=8),
            lambda c: c.async_set_away_temperature(12),
            "away_target_temperature_c",
            12,
        ),
        (
            dataclasses.replace(snapshot(mode_hex="0103"), advance_active=False),
            lambda c: c.async_set_advance(True),
            "advance_active",
            True,
        ),
        (
            dataclasses.replace(snapshot(), open_window_detection=False),
            lambda c: DimplexOpenWindowDetectionSwitch(c).async_turn_on(),
            "open_window_detection",
            True,
        ),
    ],
)
async def test_a_setting_shows_while_written_and_reverts_on_failure(
    hass, data, action, field, value
) -> None:
    coordinator, link = gated(hass, data)
    link.read_value = encode_away_mode(True, UNTIL, 8)
    before = getattr(coordinator.data, field)
    task = await started(hass, action(coordinator))
    assert getattr(coordinator.data, field) == value
    link.fail = dict.fromkeys(
        ("write", "read_then_write"), HeaterUnavailableError("gone")
    )
    link.gate.set()
    with pytest.raises(HomeAssistantError):
        await task
    assert getattr(coordinator.data, field) == before


async def test_setback_shows_the_record_it_writes(hass) -> None:
    coordinator, link = gated(hass, snapshot())
    coordinator.settings[SETBACK] = link.read_value = b"\x00\x08"
    task = await started(hass, coordinator.async_set_setback(True))
    assert coordinator.settings[SETBACK] == b"\x01\x08"
    link.gate.set()
    await task
    assert coordinator.settings[SETBACK] == b"\x01\x08"

    link.gate.clear()
    task = await started(hass, coordinator.async_set_setback_temperature(15))
    assert coordinator.settings[SETBACK] == b"\x01\x0f"
    link.gate.set()
    await task


async def test_a_failed_setback_write_shows_the_heaters_record(hass) -> None:
    coordinator, link = gated(hass, snapshot())
    coordinator.settings[SETBACK] = link.read_value = b"\x01\x0f"
    task = await started(hass, coordinator.async_set_setback(False))
    assert coordinator.settings[SETBACK] == b"\x00\x0f"
    link.fail["read_then_write"] = HeaterUnavailableError("gone")
    link.gate.set()
    with pytest.raises(HomeAssistantError):
        await task
    assert coordinator.settings[SETBACK] == b"\x01\x0f"


async def test_an_unknown_setback_record_shows_nothing_until_read(hass) -> None:
    coordinator, link = gated(hass, snapshot())
    link.read_value = b"\x00\x08"
    task = await started(hass, coordinator.async_set_setback(True))
    assert SETBACK not in coordinator.settings
    link.gate.set()
    await task
    assert coordinator.settings[SETBACK] == b"\x01\x08"


async def test_a_settings_poll_during_a_write_keeps_showing_it(hass) -> None:
    coordinator, link = gated(hass, snapshot())
    del coordinator.async_refresh  # the real poll
    coordinator.settings[SOUND] = b"\x01\x00\x00"
    link.settings = {SOUND: b"\x01\x00\x00"}
    link.snapshot = snapshot(setpoint=25)
    with coordinator.async_show({"display_unit": 1}, {SOUND: b"\x00\x00\x00"}):
        await coordinator.async_refresh()
        assert coordinator.last_update_success, coordinator.last_exception
        assert coordinator.data.setpoint_c == 25  # not requested: the heater's
        assert coordinator.data.display_unit == 1
        assert coordinator.settings[SOUND] == b"\x00\x00\x00"


async def test_diagnostics_list_what_is_still_being_written(hass, fake_bt) -> None:
    fake_bt.add()
    entry = make_entry(hass)
    coordinator = await setup(hass, entry)
    with coordinator.async_show({"display_unit": 1}, {SOUND: b"\x00\x00\x00"}):
        diagnostics = await async_get_config_entry_diagnostics(hass, entry)
    assert diagnostics["coordinator"]["requested"] == ["display_unit", "2/0x0005"]
    diagnostics = await async_get_config_entry_diagnostics(hass, entry)
    assert diagnostics["coordinator"]["requested"] == []


async def test_a_setback_readback_leaves_a_newer_request_shown(hass) -> None:
    """Switch Setback on, then change its temperature before the first lands."""
    coordinator, link = gated(hass, snapshot())
    coordinator.settings[SETBACK] = link.read_value = b"\x00\x08"
    link.keeps_writes = False  # the heater refuses the first write
    first, second = asyncio.Event(), asyncio.Event()
    link.gates = [first, second]
    switch_on = await started(hass, coordinator.async_set_setback(True))
    warmer = await started(hass, coordinator.async_set_setback_temperature(15))
    assert coordinator.settings[SETBACK] == b"\x01\x0f"

    first.set()
    with pytest.raises(HomeAssistantError):
        await switch_on  # not kept: the heater still holds 00 08
    assert coordinator.settings[SETBACK] == b"\x01\x0f"  # the newer request

    link.fail["read_then_write"] = HeaterUnavailableError("gone")
    second.set()
    with pytest.raises(HomeAssistantError):
        await warmer
    assert coordinator.settings[SETBACK] == b"\x00\x08"


async def test_the_away_mode_byte_alone_routes_the_target_to_away(hass) -> None:
    coordinator, link = gated(
        hass, snapshot(mode_hex="010500000000", away_active=False)
    )
    link.gate.set()
    with pytest.raises(ServiceValidationError) as err:
        await coordinator.async_set_target(12)  # never a setpoint write
    assert err.value.translation_key == "away_temperature_needs_away"
    assert link.writes == []


async def test_a_half_written_boost_shows_what_the_heater_holds(hass) -> None:
    """Codex review: the minutes can land before the setpoint write fails."""
    coordinator, link = gated(hass, snapshot(mode_hex=MANUAL, away_active=False))
    del coordinator.async_refresh  # the real poll
    link.snapshot = snapshot(mode_hex=MANUAL, away_active=False, boost_minutes_left=45)
    link.fail["write_many"] = HeaterUnavailableError("dropped")
    link.gate.set()
    with pytest.raises(HomeAssistantError):
        await coordinator.async_start_boost(45, 25)
    assert coordinator.data.boost_minutes_left == 45  # polled: Boost runs
    assert coordinator.data.setpoint_c == 21  # the setpoint didn't land


async def test_a_failed_single_write_does_not_poll(hass) -> None:
    """A second miss would make the heater unavailable a minute early."""
    coordinator, link = gated(hass, snapshot(mode_hex=MANUAL, setpoint=20))
    link.fail["write"] = HeaterUnavailableError("gone")
    link.gate.set()
    with pytest.raises(HomeAssistantError):
        await coordinator.async_set_target(23)
    coordinator.async_refresh.assert_not_awaited()
    coordinator.async_request_refresh.assert_not_awaited()
    assert coordinator.data.setpoint_c == 20


async def test_a_failed_mode_change_alone_does_not_poll(hass) -> None:
    coordinator, link = gated(hass, snapshot(mode_hex=MANUAL))
    link.fail["write_many"] = HeaterUnavailableError("gone")
    link.gate.set()
    with pytest.raises(HomeAssistantError):
        await coordinator.async_set_heating_mode(ECO)
    coordinator.async_refresh.assert_not_awaited()
    assert coordinator.data.operating_mode_hex == MANUAL


def report(**fields):
    """A poll's snapshot outside Boost (the heater reports 0 minutes)."""
    return snapshot(**{"boost_minutes_left": 0, **fields})


FROST = encode_preset_mode("frost_protect")
MANUAL_PAYLOAD = encode_preset_mode("manual")


async def polled(hass, *reports) -> tuple[DimplexCoordinator, GatedLink]:
    """A gated coordinator that polled ``reports`` in order (polls are real)."""
    coordinator, link = gated(hass, reports[0])
    del coordinator.async_refresh  # the real poll, through the fake link
    for report in reports:
        link.snapshot = report
        await coordinator.async_refresh()
    return coordinator, link


async def test_frost_protect_shows_7_degrees_and_its_target_on_failure(hass) -> None:
    coordinator, link = gated(hass, report(mode_hex=MANUAL, setpoint=21))
    task = await started(hass, coordinator.async_set_heating_mode(FROST))
    assert coordinator.data.setpoint_c == 7
    link.fail["write_many"] = HeaterUnavailableError("gone")
    link.gate.set()
    with pytest.raises(HomeAssistantError):
        await task
    assert coordinator.data.setpoint_c == 21


async def test_manual_and_eco_show_the_targets_they_last_reported(hass) -> None:
    coordinator, link = await polled(
        hass,
        report(mode_hex=ECO.hex(), setpoint=18),
        report(mode_hex=MANUAL, setpoint=21),
    )
    task = await started(hass, coordinator.async_set_heating_mode(ECO))
    assert coordinator.data.setpoint_c == 18
    link.snapshot = report(mode_hex=ECO.hex(), setpoint=17)  # the heater decides
    link.gate.set()
    await task
    assert coordinator.data.setpoint_c == 17

    link.gate.clear()
    task = await started(hass, coordinator.async_set_heating_mode(MANUAL_PAYLOAD))
    assert coordinator.data.setpoint_c == 21
    link.gate.set()
    await task


async def test_a_mode_not_reported_yet_shows_no_target_until_confirmed(hass) -> None:
    coordinator, link = await polled(hass, report(mode_hex=MANUAL, setpoint=21))
    task = await started(hass, coordinator.async_set_heating_mode(ECO))
    assert coordinator.data.setpoint_c is None  # never Manual's 21
    link.snapshot = report(mode_hex=ECO.hex(), setpoint=18)
    link.gate.set()
    await task
    assert coordinator.data.setpoint_c == 18


async def test_an_unchanged_mode_or_a_programme_keeps_the_shown_target(hass) -> None:
    coordinator, link = gated(hass, report(mode_hex=MANUAL, setpoint=21))
    task = await started(hass, coordinator.async_set_heating_mode(MANUAL_PAYLOAD))
    assert coordinator.data.setpoint_c == 21
    link.gate.set()
    await task
    link.gate.clear()
    timer = encode_preset_mode("user_timer")
    task = await started(hass, coordinator.async_set_heating_mode(timer))
    assert coordinator.data.setpoint_c == 21
    link.gate.set()
    await task


async def switch_and_show(hass, coordinator, link, payload) -> int | None:
    """The target shown while ``payload`` is written."""
    link.gate.clear()
    task = await started(hass, coordinator.async_set_heating_mode(payload))
    shown = coordinator.data.setpoint_c
    link.gate.set()
    await task
    return shown


async def test_a_written_setpoint_forgets_the_mode_targets(hass) -> None:
    coordinator, link = await polled(
        hass,
        report(mode_hex=ECO.hex(), setpoint=18),
        report(mode_hex=MANUAL, setpoint=21),
    )
    link.gate.set()
    # Written in Manual, but the heater may file it under Eco (<= 19 degC).
    await coordinator.async_set_target(19)
    link.snapshot = report(mode_hex=ECO.hex(), setpoint=19)
    assert await switch_and_show(hass, coordinator, link, ECO) is None
    assert await switch_and_show(hass, coordinator, link, MANUAL_PAYLOAD) is None


async def test_a_failed_setpoint_write_forgets_them_too(hass) -> None:
    coordinator, link = await polled(
        hass,
        report(mode_hex=ECO.hex(), setpoint=18),
        report(mode_hex=MANUAL, setpoint=21),
    )
    link.fail["write"] = HeaterUnavailableError("gone")  # may have arrived
    link.gate.set()
    with pytest.raises(HomeAssistantError):
        await coordinator.async_set_target(19)
    del link.fail["write"]
    assert await switch_and_show(hass, coordinator, link, ECO) is None


async def test_an_away_temperature_keeps_the_mode_targets(hass) -> None:
    coordinator, link = await polled(
        hass,
        report(mode_hex=ECO.hex(), setpoint=18),
        report(mode_hex="0105", away_active=True, away_until=UNTIL),
    )
    link.read_value = encode_away_mode(True, UNTIL, 10)
    link.gate.set()
    await coordinator.async_set_target(12)
    assert await switch_and_show(hass, coordinator, link, ECO) == 18


async def test_ending_boost_in_its_mode_shows_that_modes_target(hass) -> None:
    coordinator, link = await polled(
        hass,
        report(mode_hex=MANUAL, setpoint=21),
        report(mode_hex=MANUAL, setpoint=25, boost_minutes_left=30),
    )
    link.snapshot = report(mode_hex=MANUAL, setpoint=21)
    assert await switch_and_show(hass, coordinator, link, MANUAL_PAYLOAD) == 21


async def test_a_poll_begun_before_a_setpoint_write_teaches_nothing(hass) -> None:
    coordinator, link = await polled(
        hass,
        report(mode_hex=ECO.hex(), setpoint=18),
        report(mode_hex=MANUAL, setpoint=21),
    )
    link.snapshot_gate = held = asyncio.Event()
    poll = hass.async_create_task(coordinator.async_refresh())  # reads Manual 21
    for _ in range(5):
        await asyncio.sleep(0)
    link.gate.set()
    await coordinator.async_set_target(19)
    held.set()
    await poll
    link.snapshot = report(mode_hex=ECO.hex(), setpoint=19)
    assert await switch_and_show(hass, coordinator, link, ECO) is None
    assert await switch_and_show(hass, coordinator, link, MANUAL_PAYLOAD) is None


async def test_a_boost_target_keeps_the_mode_targets(hass) -> None:
    coordinator, link = await polled(
        hass,
        report(mode_hex=ECO.hex(), setpoint=18),
        report(mode_hex=MANUAL, setpoint=25, boost_minutes_left=30),
    )
    link.gate.set()
    await coordinator.async_set_target(26)  # Boost's own setpoint
    link.snapshot = report(mode_hex=ECO.hex(), setpoint=18)
    assert await switch_and_show(hass, coordinator, link, ECO) == 18


async def test_a_poll_while_boost_ends_teaches_nothing(hass) -> None:
    coordinator, link = await polled(
        hass, report(mode_hex=MANUAL, setpoint=25, boost_minutes_left=30)
    )
    link.snapshot_gate = held = asyncio.Event()
    link.snapshot = report(mode_hex=MANUAL, setpoint=25)  # 0 minutes, Boost's 25
    poll = hass.async_create_task(coordinator.async_refresh())
    for _ in range(5):
        await asyncio.sleep(0)
    link.gate.set()
    link.snapshot = report(mode_hex=ECO.hex(), setpoint=18)
    task = hass.async_create_task(coordinator.async_set_heating_mode(ECO))
    for _ in range(20):  # Boost ends, then the mode is written
        await asyncio.sleep(0)
    assert len(link.writes) == 2
    held.set()  # the poll that overlapped them ends now
    await poll
    await task
    assert await switch_and_show(hass, coordinator, link, MANUAL_PAYLOAD) is None


async def test_a_poll_during_boost_stop_for_away_does_not_teach_its_target(
    hass,
) -> None:
    coordinator, link = await polled(
        hass,
        report(mode_hex=MANUAL, setpoint=21),
        report(mode_hex=MANUAL, setpoint=25, boost_minutes_left=30),
    )
    link.boost_running = True
    link.gate.set()
    link.snapshot_gate = release_poll = asyncio.Event()
    stopping = asyncio.Event()
    finish_stop = asyncio.Event()
    end_boost = link.async_end_boost

    async def stop_boost() -> None:
        await end_boost()
        stopping.set()
        await finish_stop.wait()

    link.async_end_boost = stop_boost
    away = hass.async_create_task(coordinator.async_set_away_mode(until=UNTIL))
    await stopping.wait()
    link.snapshot = report(mode_hex=MANUAL, setpoint=25)
    poll = await started(hass, coordinator.async_refresh())
    finish_stop.set()
    await away
    release_poll.set()
    await poll

    # Even though the poll showed 25 after Boost ended, the next switch back
    # to Manual should show the target reported before Boost.
    link.snapshot = report(mode_hex=ECO.hex(), setpoint=18)
    await coordinator.async_refresh()
    assert await switch_and_show(hass, coordinator, link, MANUAL_PAYLOAD) == 21


async def test_an_unknown_boost_counter_teaches_nothing(hass) -> None:
    coordinator, link = await polled(
        hass,
        snapshot(mode_hex=MANUAL, setpoint=25),  # minutes unread
        report(mode_hex=ECO.hex(), setpoint=18),
    )
    assert await switch_and_show(hass, coordinator, link, MANUAL_PAYLOAD) is None


async def test_a_poll_begun_during_a_setpoint_write_teaches_nothing(hass) -> None:
    coordinator, link = await polled(
        hass,
        report(mode_hex=ECO.hex(), setpoint=18),
        report(mode_hex=MANUAL, setpoint=21),
    )
    write = hass.async_create_task(coordinator.async_set_target(19))
    for _ in range(5):  # the write forgot the targets and waits on the heater
        await asyncio.sleep(0)
    link.snapshot_gate = held = asyncio.Event()
    poll = hass.async_create_task(coordinator.async_refresh())  # reads Manual 21
    for _ in range(5):
        await asyncio.sleep(0)
    link.gate.set()
    await write
    held.set()
    await poll
    link.snapshot = report(mode_hex=ECO.hex(), setpoint=19)
    assert await switch_and_show(hass, coordinator, link, ECO) is None
    assert await switch_and_show(hass, coordinator, link, MANUAL_PAYLOAD) is None
