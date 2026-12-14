"""The coordinator's polling, error translation and write rules, on a fake link."""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, time, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest
from fakes.heater import FakeHeater
from homeassistant.exceptions import (
    ConfigEntryAuthFailed,
    HomeAssistantError,
    ServiceValidationError,
)
from homeassistant.helpers.update_coordinator import UpdateFailed
from homeassistant.util import dt as dt_util
from homeassistant.util.unit_system import US_CUSTOMARY_SYSTEM
from pytest_homeassistant.common import MockConfigEntry
from steps import given_paired_heater, given_proxy, when_service
from test_entities import snapshot

from custom_components.dimplex_ble import coordinator as coordinator_module
from custom_components.dimplex_ble.const import CONF_ADDRESS, CONF_PROXY_SOURCE, DOMAIN
from custom_components.dimplex_ble.coordinator import (
    SLOW_SETTINGS,
    DimplexCoordinator,
)
from custom_components.dimplex_ble.errors import (
    CharacteristicError,
    CommandCheckError,
    HeaterAuthError,
    HeaterUnavailableError,
)
from custom_components.dimplex_ble.link import SchedulePoll
from custom_components.dimplex_ble.protocol import (
    ADVANCE_HEATING,
    AWAY_MODE,
    BOOST_REMAINING,
    GDID,
    HEATING_MODE,
    ROOM_TEMPERATURE_OFFSET,
    SCHEDULE_DAYS,
    SCHEDULE_PROGRAMMES,
    SETBACK,
    SETPOINT,
    SOUND,
    DimplexProtocolError,
    SchedulePeriod,
    encode_away_mode,
    encode_boost_minutes,
    encode_schedule_day,
    encode_setpoint,
    parse_snapshot,
)
from custom_components.dimplex_ble.switch import DimplexAdvanceSwitch

ADDRESS = "AA:BB:CC:DD:EE:20"
PROXY = "esphome-proxy"
TITLE = "Dimplex Heater 1"
PERIOD = SchedulePeriod(time(7), time(9), 21)
# Valid raw values of every slow setting.
SETTINGS = {
    GDID: bytes.fromhex("3a00c0230401"),
    SOUND: b"\x01\x00\x00",
    SETBACK: b"\x00\x08",
    ROOM_TEMPERATURE_OFFSET: b"\x00",
}
WEEK = [(PERIOD,)] * 7
NOW = datetime(2026, 11, 28, 12, 0)


class FakeLink:
    """HeaterLink's surface; records what the coordinator asks of it."""

    def __init__(self) -> None:
        self.address = ADDRESS
        self.source = PROXY
        self.sync_clock = True
        self.clock_offset_s = None
        self.snapshot = snapshot()
        self.settings: dict = {}
        self.schedules: dict = {}
        self.error: Exception | None = None
        self.snapshot_calls: list[tuple] = []
        self.writes: list[tuple] = []
        self.boost_running = False
        self.boost_readback_minutes: int | None = None
        self.read_value: bytes | None = None
        self.keeps_writes = True
        self.save = AsyncMock()

    async def async_snapshot(self, settings, programmes):
        self.snapshot_calls.append((settings, programmes))
        if self.error is not None:
            raise self.error
        return (
            self.snapshot,
            dict(self.settings),
            SchedulePoll(dict(self.schedules), True),
        )

    async def async_write(self, address, payload):
        self.writes.append((address, payload))

    async def async_write_many(self, writes):
        self.writes.append(tuple(writes))

    async def async_start_boost(self, minutes, temperature_c, on_accepted):
        on_accepted(
            self.boost_readback_minutes
            if self.boost_readback_minutes is not None
            else minutes
        )
        await self.async_write_many(
            (
                (BOOST_REMAINING, encode_boost_minutes(minutes)),
                (SETPOINT, encode_setpoint(temperature_c)),
            )
        )

    async def async_end_boost(self):
        self.writes.append((BOOST_REMAINING, encode_boost_minutes(0)))
        self.boost_running = False

    async def async_start_away(self, until, fallback_target, *, on_boost_stop):
        if self.boost_running:
            on_boost_stop()
            await self.async_end_boost()
        self.writes.append((AWAY_MODE, encode_away_mode(True, until, fallback_target)))
        return until, fallback_target

    async def async_read_then_write(self, address, build, *, read_back=False):
        payload = build(self.read_value)
        self.writes.append((address, payload))
        if self.keeps_writes:
            self.read_value = payload
        return self.read_value if read_back else payload

    async def async_save_schedules(self, writes, readback, *, restore, ensure_writable):
        for programme, days in writes.items():
            ensure_writable()
            payloads = {day: write.payload for day, write in days.items()}
            await self.save(programme, payloads, readback.setdefault(programme, {}))


def make(hass, data=None) -> tuple[DimplexCoordinator, FakeLink]:
    entry = MockConfigEntry(
        domain=DOMAIN,
        title=TITLE,
        data={CONF_ADDRESS: ADDRESS, CONF_PROXY_SOURCE: PROXY},
    )
    entry.add_to_hass(hass)
    link = FakeLink()
    coordinator = DimplexCoordinator(hass, entry, link)  # type: ignore[arg-type]
    coordinator.data = data
    return coordinator, link


def domain_error(err: pytest.ExceptionInfo, key: str) -> None:
    assert err.value.translation_domain == DOMAIN
    assert err.value.translation_key == key


def test_a_new_coordinator_is_named_after_its_heater_and_fresh(hass) -> None:
    coordinator, _ = make(hass)

    assert coordinator.name == TITLE
    assert coordinator.always_update is False
    assert coordinator.fresh is True
    assert coordinator.timers.read_at is None


async def test_a_rejected_pin_in_a_poll_asks_for_reauth(hass) -> None:
    coordinator, link = make(hass)
    link.error = HeaterAuthError("rejected")

    await coordinator.async_refresh()

    error = coordinator.last_exception
    assert isinstance(error, ConfigEntryAuthFailed)
    assert error.translation_domain == DOMAIN
    assert error.translation_key == "reauth_required"


async def test_the_second_missed_poll_reports_the_translated_link_error(hass) -> None:
    coordinator, link = make(hass)
    await coordinator.async_refresh()
    link.error = HeaterUnavailableError("gone")

    await coordinator.async_refresh()
    assert coordinator.last_update_success is True  # one miss keeps the state
    await coordinator.async_refresh()

    error = coordinator.last_exception
    assert isinstance(error, UpdateFailed)
    assert error.translation_domain == DOMAIN
    assert error.translation_key == "cannot_connect"


def pending_tasks() -> list[asyncio.Task]:
    return [
        task
        for task in asyncio.all_tasks()
        if task.get_name() == "dimplex_ble pending schedule" and not task.done()
    ]


async def test_waiting_changes_are_written_by_one_task_at_a_time(hass) -> None:
    coordinator, link = make(hass)
    coordinator.timers.keeper.queue("user_timer", {0: (PERIOD,)})
    gate = asyncio.Event()

    async def unreachable(programme, payloads, readback):
        await gate.wait()
        raise HeaterUnavailableError("still away")

    link.save.side_effect = unreachable

    await coordinator.async_refresh()
    await coordinator.async_refresh()  # the first write still runs
    tasks = pending_tasks()
    assert len(tasks) == 1
    gate.set()
    await asyncio.gather(*tasks)
    assert link.save.await_count == 1

    # The heater stayed away: the change waits, and the next poll tries again.
    assert coordinator.timers.keeper.pending == {"user_timer": {0: (PERIOD,)}}
    await coordinator.async_refresh()
    await asyncio.gather(*pending_tasks())
    assert link.save.await_count == 2


@pytest.mark.parametrize(
    "error", [HeaterUnavailableError("away"), HeaterAuthError("rejected")]
)
async def test_a_failed_poll_writes_no_waiting_change(hass, error) -> None:
    coordinator, link = make(hass)
    coordinator.timers.keeper.queue("user_timer", {0: (PERIOD,)})
    link.error = error

    await coordinator.async_refresh()

    assert pending_tasks() == []
    assert link.save.await_count == 0


async def test_a_waiting_day_the_heater_refuses_is_a_warning(hass, caplog) -> None:
    coordinator, link = make(hass)
    coordinator.timers.keeper.queue("user_timer", {0: (PERIOD,)})

    async def refused(programme, payloads, readback):
        readback[0] = ()

    link.save.side_effect = refused
    caplog.set_level(logging.WARNING, "custom_components.dimplex_ble")

    await coordinator.async_refresh()
    await asyncio.gather(*pending_tasks())

    [record] = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert record.msg == "Pending schedule for %s not written: %s"
    assert record.args[0] == ADDRESS
    assert record.args[1].translation_key == "schedule_not_saved"


async def test_a_waiting_change_failing_otherwise_is_no_warning(hass, caplog) -> None:
    coordinator, link = make(hass)
    coordinator.timers.keeper.queue("user_timer", {0: (PERIOD,)})
    link.save.side_effect = CharacteristicError("no schedule characteristic")
    caplog.set_level(logging.DEBUG, "custom_components.dimplex_ble.schedules")

    await coordinator.async_refresh()
    await asyncio.gather(*pending_tasks())

    records = [
        r for r in caplog.records if r.msg == "Pending schedule for %s not written: %s"
    ]
    assert [r.levelno for r in records] == [logging.DEBUG]


async def test_boost_without_a_snapshot_is_refused(hass) -> None:
    coordinator, link = make(hass)

    with pytest.raises(ServiceValidationError) as err:
        await coordinator.async_start_boost(30, 22)

    domain_error(err, "boost_not_in_away")
    assert link.writes == []


@pytest.mark.parametrize(
    ("reported_minutes", "running", "shown_minutes"),
    [(None, True, 0), (30, False, 0), (None, False, None)],
)
async def test_away_reconciles_boost_with_the_heater(
    hass, reported_minutes, running, shown_minutes
) -> None:
    coordinator, link = make(hass, snapshot(boost_minutes_left=reported_minutes))
    link.boost_running = running
    coordinator.async_request_refresh = AsyncMock()

    await coordinator.async_set_away_mode(until=datetime(2099, 1, 1, 8, 0))

    assert ((BOOST_REMAINING, b"\x00\x00") in link.writes) is running
    assert coordinator.data.boost_minutes_left == shown_minutes
    assert coordinator.data.away_active is True


@pytest.mark.parametrize(
    ("failure", "stopped_boost"),
    [("invalid_away_until", True), ("away_not_confirmed", False)],
)
async def test_an_away_error_reports_what_the_heater_kept(
    hass, failure, stopped_boost
) -> None:
    coordinator, link = make(
        hass, snapshot(away_active=False, boost_minutes_left=30 if stopped_boost else 0)
    )
    until = datetime(2099, 1, 1, 8)

    async def start_away(_until, _target, *, on_boost_stop):
        if stopped_boost:
            on_boost_stop()
            await link.async_end_boost()
        # A deadline rejected after stopping Boost leaves Away inactive. An
        # unconfirmed Away write can nevertheless have reached the heater.
        link.snapshot = snapshot(
            boost_minutes_left=0,
            away_active=not stopped_boost,
            away_until=until if not stopped_boost else None,
        )
        raise CommandCheckError(failure)

    link.async_start_away = start_away
    with pytest.raises(HomeAssistantError) as err:
        await coordinator.async_set_away_mode(until=until)

    domain_error(err, failure)
    assert coordinator.data.boost_minutes_left == 0
    assert coordinator.data.away_active is not stopped_boost
    assert coordinator.data.away_until == (None if stopped_boost else until)


@pytest.mark.parametrize("advance_byte", [b"\x00", b"\x01"])
async def test_short_boost_makes_either_advance_flag_unknown(
    hass, advance_byte
) -> None:
    coordinator, link = make(hass, snapshot())
    advance = DimplexAdvanceSwitch(coordinator)
    raw = {
        HEATING_MODE: bytes.fromhex("010300000000"),
        ADVANCE_HEATING: advance_byte,
        BOOST_REMAINING: b"\x01\x00",
    }
    link.snapshot = parse_snapshot(raw)
    with coordinator.async_show({"boost_minutes_left": 0}):
        await coordinator.async_refresh()
        assert coordinator.data.reported_boost_minutes_left == 1
        assert advance.available is False
        assert advance.is_on is False

    raw.update({ADVANCE_HEATING: b"\x00", BOOST_REMAINING: b"\x00\x00"})
    link.snapshot = parse_snapshot(raw)
    await coordinator.async_refresh()
    assert advance.available is True
    assert advance.is_on is False


async def test_device_advance_flag_is_visible_outside_timer(hass) -> None:
    coordinator, link = make(hass)
    advance = DimplexAdvanceSwitch(coordinator)
    raw = {
        HEATING_MODE: bytes.fromhex("020100000000"),
        SETPOINT: encode_setpoint(21),
        ADVANCE_HEATING: b"\x01",
        BOOST_REMAINING: b"\x00\x00",
    }

    link.snapshot = parse_snapshot(raw)
    await coordinator.async_refresh()
    assert advance.available is True
    assert advance.is_on is True
    assert coordinator.target_temperature_c() == 21

    raw[ADVANCE_HEATING] = b"\x00"
    link.snapshot = parse_snapshot(raw)
    await coordinator.async_refresh()
    assert advance.available is True
    assert advance.is_on is False
    assert coordinator.target_temperature_c() == 21


async def test_an_invalid_schedule_names_the_reason(hass) -> None:
    coordinator, link = make(hass, snapshot())
    backwards = (SchedulePeriod(time(9), time(8), 21),)
    with pytest.raises(DimplexProtocolError) as protocol:
        encode_schedule_day(3, 0, backwards)

    with pytest.raises(ServiceValidationError) as err:
        await coordinator.timers.async_save("user_timer", {0: backwards})

    domain_error(err, "invalid_schedule")
    assert err.value.translation_placeholders == {"reason": str(protocol.value)}
    link.save.assert_not_awaited()


async def test_a_failed_save_reads_every_programme_again(hass) -> None:
    coordinator, link = make(hass)
    link.settings = SETTINGS
    link.schedules = dict.fromkeys(SCHEDULE_PROGRAMMES.values(), WEEK)
    await coordinator.async_refresh()
    await coordinator.async_refresh()
    assert link.snapshot_calls[-1] == ((), ())
    link.save.side_effect = HeaterUnavailableError("gone")

    await coordinator.timers.async_save("user_timer", {0: (PERIOD,)})
    await coordinator.async_refresh()

    assert link.snapshot_calls[-1] == (
        (),
        tuple(
            (programme, day)
            for programme in SCHEDULE_PROGRAMMES.values()
            for day in range(SCHEDULE_DAYS)
        ),
    )


async def test_a_day_the_heater_did_not_keep_is_an_error(hass) -> None:
    coordinator, link = make(hass, snapshot())

    async def changed(programme, payloads, readback):
        readback[0] = ()

    link.save.side_effect = changed

    with pytest.raises(HomeAssistantError) as err:
        await coordinator.timers.async_save("user_timer", {0: (PERIOD,)})

    domain_error(err, "schedule_not_saved")


async def test_a_saved_day_shows_in_a_week_not_read_yet(hass) -> None:
    coordinator, link = make(hass, snapshot())

    async def kept(programme, payloads, readback):
        readback[2] = (PERIOD,)

    link.save.side_effect = kept

    await coordinator.timers.async_save("home_all_day", {2: (PERIOD,)})

    assert coordinator.timers.weeks == {
        "home_all_day": [None, None, (PERIOD,), None, None, None, None]
    }


async def test_restoring_without_a_backup_is_refused(hass) -> None:
    coordinator, _ = make(hass, snapshot())

    with pytest.raises(ServiceValidationError) as err:
        await coordinator.timers.async_restore("user_timer")

    domain_error(err, "no_schedule_backup")


async def test_a_target_in_away_changes_the_away_temperature(hass) -> None:
    """Never Manual: that would end Away (decided under the Away lock)."""
    coordinator, link = make(
        hass, snapshot(mode_hex="010500000000", away_active=True, away_until=NOW)
    )
    coordinator.async_request_refresh = AsyncMock()
    link.read_value = encode_away_mode(True, NOW, 8)

    await coordinator.async_set_target(12)

    assert link.writes == [(AWAY_MODE, encode_away_mode(True, NOW, 12))]


@pytest.mark.usefixtures("skip_dependencies")
@pytest.mark.parametrize(
    ("domain", "service", "entity", "field", "heater_attribute"),
    [
        ("climate", "set_temperature", "heater", "temperature", "target_temperature"),
        ("number", "set_value", "boost_temperature", "value", "boost_temperature"),
    ],
)
async def test_fahrenheit_services_accept_only_whole_celsius_degrees(
    hass, fake_bt, domain, service, entity, field, heater_attribute
) -> None:
    hass.config.units = US_CUSTOMARY_SYSTEM
    proxy = given_proxy(fake_bt)
    heater = FakeHeater(target_temperature=19)
    entities = await given_paired_heater(hass, fake_bt, proxy, heater)

    await when_service(
        hass, domain, service, entity_id=entities[entity], **{field: 71.6}
    )  # 22 °C, with conversion noise below the integer
    assert getattr(heater, heater_attribute) == 22

    with pytest.raises(ServiceValidationError) as err:
        await when_service(
            hass, domain, service, entity_id=entities[entity], **{field: 72.5}
        )  # 22.5 °C is a real fractional target
    domain_error(err, "invalid_setpoint")
    assert err.value.translation_placeholders == {"min": "5.0", "max": "30.0"}
    assert getattr(heater, heater_attribute) == 22


async def test_a_boolean_target_reports_the_temperature_range(hass) -> None:
    coordinator, link = make(hass, snapshot(minimum=7, maximum=28))

    with pytest.raises(ServiceValidationError) as err:
        await coordinator.async_set_target(True)

    domain_error(err, "invalid_setpoint")
    assert err.value.translation_placeholders == {"min": "7", "max": "28"}
    assert link.writes == []


async def test_snapshot_age_is_published_on_equal_polls_and_recovery(
    hass, monkeypatch
) -> None:
    coordinator, link = make(hass)
    tick = 100.0
    monkeypatch.setattr(
        coordinator_module, "time", SimpleNamespace(monotonic=lambda: tick)
    )
    samples = []
    coordinator.async_add_listener(
        lambda: samples.append(
            (coordinator.last_successful_sample_at, coordinator.fresh)
        )
    )
    assert coordinator.last_successful_sample_at is None

    await coordinator.async_refresh()
    assert samples == [(100.0, True)]

    tick = 160.0
    await coordinator.async_refresh()
    assert coordinator.last_successful_sample_at == 160.0
    assert samples == [(100.0, True)]  # equal snapshots are not republished

    tick = 220.0
    link.error = HeaterUnavailableError("away")
    await coordinator.async_refresh()
    assert samples == [(100.0, True), (160.0, False)]

    tick = 280.0
    link.error = None
    await coordinator.async_refresh()
    assert samples == [(100.0, True), (160.0, False), (280.0, True)]


async def test_only_a_changed_setting_notifies_listeners(hass) -> None:
    coordinator, link = make(hass)
    await coordinator.async_refresh()
    listener = Mock()
    coordinator.async_add_listener(listener)

    link.settings = {SOUND: SETTINGS[SOUND]}
    await coordinator.async_refresh()
    assert listener.call_count == 1
    assert coordinator.settings == {SOUND: SETTINGS[SOUND]}

    coordinator.async_settings_due()
    await coordinator.async_refresh()  # read again, unchanged
    assert listener.call_count == 1


async def test_setback_needs_a_readable_record(hass) -> None:
    coordinator, link = make(hass, snapshot())
    link.read_value = None

    with pytest.raises(ServiceValidationError) as err:
        await coordinator.async_set_setback(True)

    domain_error(err, "setting_unavailable")


async def test_setback_the_heater_did_not_keep_is_an_error(hass) -> None:
    coordinator, link = make(hass, snapshot())
    link.read_value = b"\x00\x08"
    link.keeps_writes = False

    with pytest.raises(HomeAssistantError) as err:
        await coordinator.async_set_setback(True)

    domain_error(err, "setting_not_kept")
    assert coordinator.settings[SETBACK] == b"\x00\x08"


async def test_a_setback_write_is_confirmed_by_the_next_poll(hass) -> None:
    coordinator, link = make(hass)
    link.settings = SETTINGS
    await coordinator.async_refresh()
    await coordinator.async_refresh()
    assert link.snapshot_calls[-1][0] == ()
    link.read_value = SETTINGS[SETBACK]

    await coordinator.async_set_setback(True)
    await coordinator.async_refresh()

    assert link.snapshot_calls[-1][0] == tuple(SLOW_SETTINGS)


async def test_an_offset_out_of_range_names_the_limits(hass) -> None:
    coordinator, link = make(hass, snapshot())

    with pytest.raises(ServiceValidationError) as err:
        await coordinator.async_set_temperature_offset(99.0)

    domain_error(err, "invalid_temperature_offset")
    assert link.writes == []


async def test_away_temperature_needs_a_known_away_state(hass) -> None:
    coordinator, _ = make(hass, snapshot(away_active=None))

    with pytest.raises(ServiceValidationError) as err:
        await coordinator.async_set_away_temperature(10)

    domain_error(err, "setting_unavailable")


async def test_away_temperature_needs_away(hass) -> None:
    coordinator, _ = make(hass, snapshot(away_active=False))

    with pytest.raises(ServiceValidationError) as err:
        await coordinator.async_set_away_temperature(10)

    domain_error(err, "away_temperature_needs_away")


async def test_away_temperature_needs_away_still_running_on_the_heater(
    hass,
) -> None:
    coordinator, link = make(hass, snapshot(away_active=True))
    link.read_value = encode_away_mode(False, datetime(2099, 1, 1, 8, 0), 10)

    with pytest.raises(ServiceValidationError) as err:
        await coordinator.async_set_away_temperature(12)

    domain_error(err, "away_temperature_needs_away")
    assert link.writes == []


@pytest.mark.parametrize("cached", [NOW, NOW + timedelta(seconds=30, milliseconds=500)])
async def test_a_return_time_in_the_current_minute_is_not_reused(hass, cached) -> None:
    coordinator, link = make(hass, snapshot(away_active=False, away_until=cached))
    with patch.object(
        dt_util, "now", return_value=NOW.replace(tzinfo=dt_util.DEFAULT_TIME_ZONE)
    ):
        with pytest.raises(ServiceValidationError) as err:
            await coordinator.async_set_away_mode()

    domain_error(err, "away_until_required")
    assert link.writes == []


async def test_away_until_now_is_refused(hass) -> None:
    coordinator, link = make(hass, snapshot(away_active=False))
    with patch.object(
        dt_util, "now", return_value=NOW.replace(tzinfo=dt_util.DEFAULT_TIME_ZONE)
    ):
        with pytest.raises(ServiceValidationError) as err:
            await coordinator.async_set_away_mode(until=NOW)

    domain_error(err, "invalid_away_until")
    assert link.writes == []


@pytest.mark.parametrize(
    ("year", "encoded_year"),
    [(1999, None), (2000, 0), (2255, 255), (2256, None)],
)
async def test_away_with_no_snapshot_uses_the_encodable_year_range(
    hass, year, encoded_year
) -> None:
    coordinator, link = make(hass)
    coordinator.async_request_refresh = AsyncMock()
    until = datetime(year, 1, 2, 8, 35, 59)
    now = datetime(1999, 1, 1, tzinfo=dt_util.get_default_time_zone())

    with patch.object(dt_util, "now", return_value=now):
        if encoded_year is None:
            with pytest.raises(ServiceValidationError) as err:
                await coordinator.async_set_away_mode(until=until)
            domain_error(err, "invalid_away_until")
            assert link.writes == []
        else:
            await coordinator.async_set_away_mode(until=until)
            assert link.writes == [
                (AWAY_MODE, bytes((1, encoded_year, 1, 2, 35, 8, 7)))
            ]


@pytest.mark.parametrize("away_target", [18, 12])
async def test_a_mode_change_in_the_away_programme_leaves_away_first(
    hass, away_target
) -> None:
    until = datetime(2026, 12, 1, 8, 0)
    coordinator, link = make(
        hass,
        snapshot(
            mode_hex="010500000000",
            away_active=False,
            away_until=until,
            away_target_temperature_c=away_target,
        ),
    )
    coordinator.async_refresh = AsyncMock()
    manual = bytes((2, 0, 0, 0, 0, 0))

    await coordinator.async_set_heating_mode(manual)

    assert link.writes == [
        (
            (AWAY_MODE, encode_away_mode(False, until, away_target)),
            (HEATING_MODE, manual),
        )
    ]
    assert coordinator.data.away_active is False
    assert coordinator.data.away_until == until


async def test_leaving_away_without_a_return_time_records_now(hass) -> None:
    coordinator, link = make(hass, snapshot(away_active=True, away_until=None))
    coordinator.async_refresh = AsyncMock()
    manual = bytes((2, 0, 0, 0, 0, 0))

    with patch.object(
        dt_util, "now", return_value=NOW.replace(tzinfo=dt_util.DEFAULT_TIME_ZONE)
    ):
        await coordinator.async_set_heating_mode(manual)

    assert link.writes == [
        ((AWAY_MODE, encode_away_mode(False, NOW, 7)), (HEATING_MODE, manual))
    ]
    assert coordinator.data.away_active is False
    assert coordinator.data.away_until == NOW


async def test_a_plain_mode_change_refreshes_once_at_once(hass) -> None:
    coordinator, link = make(hass, snapshot())
    coordinator.async_refresh = AsyncMock()
    coordinator.async_request_refresh = AsyncMock()
    manual = bytes((2, 0, 0, 0, 0, 0))

    await coordinator.async_set_heating_mode(manual)

    assert link.writes == [((HEATING_MODE, manual),)]  # one write, one operation
    coordinator.async_request_refresh.assert_not_awaited()
    coordinator.async_refresh.assert_awaited_once()
