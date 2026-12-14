"""Coordinator for a single Dimplex panel heater."""

from __future__ import annotations

import asyncio
import dataclasses
import logging
import time
from collections.abc import Awaitable, Callable, Iterator, Mapping
from contextlib import ExitStack, contextmanager
from datetime import datetime, timedelta
from math import inf, isfinite
from typing import Any, Final

from homeassistant.components.bluetooth import BluetoothServiceInfoBleak
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import (
    ConfigEntryAuthFailed,
    HomeAssistantError,
    ServiceValidationError,
)
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from . import stall
from .const import (
    DOMAIN,
    UPDATE_INTERVAL,
)
from .errors import (
    DimplexError,
    HeaterAuthError,
    to_homeassistant_error,
)
from .link import HeaterLink
from .protocol import (
    ADVANCE_HEATING,
    AWAY_MODE,
    AWAY_TEMPERATURE_MAX_C,
    AWAY_TEMPERATURE_MIN_C,
    BOOST_TEMPERATURE,
    FROST_PROTECT_TEMPERATURE_C,
    GDID,
    HEATING_MODE,
    PRESET_AWAY,
    PRESET_FROST_PROTECT,
    PRESET_MANUAL,
    PRESET_USER_TIMER,
    ROOM_TEMPERATURE_OFFSET,
    SCHEDULE_DAYS,
    SETBACK,
    SETBACK_TEMPERATURE_MAX_C,
    SETBACK_TEMPERATURE_MIN_C,
    SETPOINT,
    SOUND,
    TEMPERATURE_OFFSET_LIMIT_C,
    TIMER_MODE_KEYS,
    DimplexProtocolError,
    GattAddress,
    HeaterSnapshot,
    encode_away_mode,
    encode_boost_temperature,
    encode_preset_mode,
    encode_setback,
    encode_setpoint,
    encode_sound,
    encode_temperature_offset,
    heating_mode_of,
    parse_away_mode,
    parse_gdid,
    parse_setback,
    parse_setback_temperature,
    parse_sound_enabled,
    parse_temperature_offset,
)
from .requested import Requested
from .schedules import TimerProgrammes

_LOGGER = logging.getLogger(__name__)

# Heating modes whose setpoint the heater keeps per mode (hardware 2026-12-03
# to 2026-12-08: Manual 21 degC, Eco 18 degC on the same heater).
REMEMBERED_TARGET_MODES: Final = frozenset({PRESET_MANUAL, "eco"})

type DimplexConfigEntry = ConfigEntry[DimplexCoordinator]

# Settings that only change when someone changes them: read on the slow
# schedule, each with the decoder that accepts its value.
SLOW_SETTINGS: dict[GattAddress, Callable[[bytes | None], object | None]] = {
    GDID: parse_gdid,  # the appliance id Dimplex's firmware lookup needs
    SOUND: parse_sound_enabled,
    SETBACK: parse_setback,
    ROOM_TEMPERATURE_OFFSET: parse_temperature_offset,
}


def whole_degrees(value: object, low: float, high: float) -> int:
    """Return ``value`` rounded to whole degrees within range, or refuse it."""
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not isfinite(value)
    ):
        raise ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key="invalid_setpoint",
            translation_placeholders={"min": str(low), "max": str(high)},
        )
    rounded = round(value)
    # Unit conversion through HA can leave a tiny binary-float error around an
    # integer Celsius value. Permit only that representation error, not a real
    # fractional degree.
    if abs(value - rounded) > 1e-12 or not low <= rounded <= high:
        raise ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key="invalid_setpoint",
            translation_placeholders={"min": str(low), "max": str(high)},
        )
    return int(rounded)


class DimplexCoordinator(DataUpdateCoordinator[HeaterSnapshot]):
    """Poll the heater through its link and map failures once."""

    config_entry: DimplexConfigEntry

    def __init__(
        self, hass: HomeAssistant, entry: DimplexConfigEntry, link: HeaterLink
    ) -> None:
        """Initialize the coordinator."""
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=entry.title,
            update_interval=UPDATE_INTERVAL,
            always_update=False,
        )
        self.link = link
        # Last verified raw value of each slow setting.
        self.settings: dict[GattAddress, bytes] = {}
        # Values shown while they are written (optimistic UI).
        self._requested: Requested[str] = Requested()
        self._requested_settings: Requested[GattAddress] = Requested()
        # Slow reads ride on the next poll's connection (both link modes).
        self._settings_due = True
        # Serializes every Away check-and-write with the writes that leave Away:
        # ANY write of the Away record makes the heater enter Away (ledger,
        # 2026-11-24 18:44/18:48), so a stale "active" check must never write
        # after Away was left. Routine refreshes run after it is released.
        self._away_lock = asyncio.Lock()
        self.timers = TimerProgrammes(
            hass, entry, link, self.async_command, self.async_update_listeners
        )
        self._missed_polls = 0
        self.last_successful_sample_at: float | None = None
        self._notify_unchanged_recovery = False
        # Programme and heater-local wall time behind the active Advance flag.
        self._advance_sample: tuple[str | None, datetime] | None = None
        self._polled_advance: tuple[str | None, datetime] | None = None
        # The setpoint each mode last reported: Manual and Eco keep their own
        # (the heater switches between them), so a mode change shows its target
        # before the heater confirms it.
        self._mode_targets: dict[str, float] = {}
        # Moves on before and after every setpoint write: a poll that started
        # before it ends may report the old target, so it teaches nothing.
        self._mode_targets_epoch = 0
        self._next_advertisement_retry = -inf

    @property
    def requested(self) -> list[str]:
        """Snapshot fields and settings shown while they are written."""
        return [
            *self._requested,
            *(f"{service}/0x{char:04x}" for service, char in self._requested_settings),
        ]

    @property
    def fresh(self) -> bool:
        """Return whether the last poll reached the heater (not a kept snapshot)."""
        return self.last_update_success and self._missed_polls == 0

    async def _async_update_data(self) -> HeaterSnapshot:
        """Read one snapshot; a rejected PIN starts reauth and stops polling.

        One failed poll after a good one keeps the last snapshot: an isolated
        Bluetooth connect timeout (1-2 % of polls, soak 2026-11-25) would
        otherwise flash every entity unavailable. The next failure in a row
        marks the heater unavailable.
        """
        epoch = self._mode_targets_epoch
        schedule_request = self.timers.records_due()
        schedule_generation = self.timers.generation
        try:
            (
                snapshot,
                settings,
                schedules,
            ) = await self.link.async_snapshot(
                tuple(SLOW_SETTINGS) if self._settings_due else (),
                schedule_request,
            )
            if self._settings_due:
                # Stay due until every setting was read (a failed read must not
                # confirm a value just written).
                self._settings_due = not set(SLOW_SETTINGS) <= set(settings)
                self._apply_settings(settings)
            self.timers.async_poll_read(
                schedules, schedule_request, schedule_generation
            )
        except HeaterAuthError as err:
            # The heater answered (it asked for a PIN): not a stall.
            stall.async_poll_ok(
                self.hass, self.config_entry.entry_id, self.config_entry.title
            )
            raise ConfigEntryAuthFailed(
                translation_domain=DOMAIN, translation_key=err.translation_key
            ) from err
        except DimplexError as err:
            self._missed_polls += 1
            self._next_advertisement_retry = max(
                self._next_advertisement_retry, time.monotonic()
            )
            stall.async_poll_failed(
                self.hass,
                self.config_entry.entry_id,
                self.config_entry.title,
                self.link.address,
                self.link.source,
            )
            if self.data is not None and self._missed_polls == 1:
                _LOGGER.debug(
                    "POLL_MISSED %s kept last state: %s", self.link.address, err
                )
                # The same snapshot notifies nobody; the energy sensor must
                # stop counting now, not at its next tick.
                self.async_update_listeners()
                return self.data
            raise UpdateFailed(
                translation_domain=DOMAIN, translation_key=err.translation_key
            ) from err
        if snapshot.boost_minutes_left and snapshot.advance_active is not None:
            # Short Boost can leave the preceding 0/1 byte in place (audit C5).
            snapshot = dataclasses.replace(snapshot, advance_active=None)
        self._polled_advance = (
            self._advance_scope(snapshot.operating_mode_hex)
            if snapshot.advance_active
            else None
        )
        if epoch == self._mode_targets_epoch:
            self._remember_mode_target(snapshot)
        snapshot = self._shown_over(snapshot)
        self._notify_unchanged_recovery = (
            self._missed_polls > 0
            and self.last_update_success
            and self.data == snapshot
        )
        self._missed_polls = 0
        stall.async_poll_ok(
            self.hass, self.config_entry.entry_id, self.config_entry.title
        )
        self.timers.async_poll_ok()
        return snapshot

    @callback
    def _async_refresh_finished(self) -> None:
        """Publish the new sample before listeners read it, even when unchanged."""
        super()._async_refresh_finished()
        if self.fresh:
            self.last_successful_sample_at = time.monotonic()
            self._advance_sample = self._polled_advance
            if self._notify_unchanged_recovery:
                # HA skips unchanged data, but consumers stopped on the miss.
                self._notify_unchanged_recovery = False
                self.async_update_listeners()

    @callback
    def async_handle_advertisement(
        self, service_info: BluetoothServiceInfoBleak
    ) -> None:
        """Recover after a miss when a new connectable advertisement arrives."""
        if (
            not self._missed_polls
            or self.data_or_none is None
            or service_info.source != self.link.source
            or not service_info.connectable
            or service_info.time < self._next_advertisement_retry
            or self.config_entry.pref_disable_polling
            or isinstance(self.last_exception, ConfigEntryAuthFailed)
        ):
            return
        # Claim the retry before scheduling it: a failed retry plus an
        # advertisement burst must not turn a single miss into a tight loop.
        self._next_advertisement_retry = (
            time.monotonic() + UPDATE_INTERVAL.total_seconds()
        )
        self.config_entry.async_create_task(
            self.hass,
            self.async_request_refresh(),
            name=f"{self.name} advertisement recovery",
        )

    async def async_write(
        self,
        address: GattAddress,
        payload: bytes,
        *,
        refresh: bool = True,
        show: Mapping[str, Any] | None = None,
    ) -> None:
        """Write a value, showing ``show`` (snapshot fields) while it is written."""
        with self.async_show(show):
            await self.async_command(self.link.async_write(address, payload))
        if refresh:
            await self.async_request_refresh()

    @contextmanager
    def async_show(
        self,
        fields: Mapping[str, Any] | None = None,
        settings: Mapping[GattAddress, bytes] | None = None,
    ) -> Iterator[None]:
        """Show requested values at once; show the heater's again if this fails.

        Call it in the event loop, after validation and after reading what the
        write depends on: the shown values are what ``self.data`` and
        ``self.settings`` return. A failed or cancelled write may still have
        reached the heater (connect and pair are never abandoned, and a write
        of several values can stop part way): the next poll shows it. It makes
        no extra poll, which would use up the one-miss tolerance.
        """
        data = self.data
        fields = dict(fields or {}) if isinstance(data, HeaterSnapshot) else {}
        settings = dict(settings or {})
        field_tokens = self._requested.request(
            fields, lambda field: getattr(data, field)
        )
        setting_tokens = self._requested_settings.request(settings, self.settings.get)
        self._show(fields, settings)
        kept = False
        try:
            yield
            kept = True
        finally:
            self._show(
                self._requested.settle(field_tokens, fields, kept=kept),
                self._requested_settings.settle(setting_tokens, settings, kept=kept),
            )

    @callback
    def _show(
        self,
        fields: dict[str, Any] | None = None,
        settings: dict[GattAddress, Any] | None = None,
    ) -> None:
        """Show snapshot fields and settings; a setting never read is removed."""
        if not fields and not settings:
            return
        if fields and isinstance(self.data, HeaterSnapshot):
            self.data = dataclasses.replace(self.data, **fields)
        for address, value in (settings or {}).items():
            if value is None:
                self.settings.pop(address, None)
            else:
                self.settings[address] = value
        self.async_update_listeners()

    def _remember_mode_target(self, snapshot: HeaterSnapshot) -> None:
        """Remember the setpoint the heater reports in Manual or Eco.

        Not during Boost, whose temperature is a record of its own.
        """
        mode = heating_mode_of(snapshot.operating_mode_hex)
        if (
            mode in REMEMBERED_TARGET_MODES
            and snapshot.setpoint_c is not None
            and snapshot.boost_minutes_left == 0
        ):
            self._mode_targets[mode] = snapshot.setpoint_c

    def _new_mode_targets_epoch(self) -> None:
        """Stop a poll already running from teaching a mode target."""
        self._mode_targets_epoch += 1

    def _forget_mode_targets(self) -> None:
        self._mode_targets.clear()
        self._new_mode_targets_epoch()

    def _mode_target_shown(self, payload: bytes) -> dict[str, Any]:
        """Return the target to show with a mode write: the new mode's own.

        7 degC for Frost Protect; for Manual and Eco their last report or
        accepted write, or no target until the heater confirms one, never the
        previous mode's. Nothing for an unchanged mode or a timer programme,
        whose target comes from its records. During Boost the setpoint is
        Boost's, so even the mode underneath shows its own target again.
        """
        mode = heating_mode_of(payload.hex())
        data = self.data
        if (
            data is not None
            and not data.boost_minutes_left
            and mode == heating_mode_of(data.operating_mode_hex)
        ):
            return {}
        if mode == PRESET_FROST_PROTECT:
            return {"setpoint_c": FROST_PROTECT_TEMPERATURE_C}
        if mode in REMEMBERED_TARGET_MODES:
            return {"setpoint_c": self._mode_targets.get(mode)}
        return {}

    def _shown_over(self, snapshot: HeaterSnapshot) -> HeaterSnapshot:
        """Record a polled snapshot; keep showing values still being written."""
        shown = {
            field: self._requested.report(field, getattr(snapshot, field))
            for field in self._requested
        }
        return dataclasses.replace(snapshot, **shown)

    def check_setpoint(self, value: object) -> int:
        """Return a whole-degree target within the heater's reported range."""
        data = self.data
        low = data.minimum_temperature_c if data is not None else None
        high = data.maximum_temperature_c if data is not None else None
        if low is None or high is None:
            raise ServiceValidationError(
                translation_domain=DOMAIN, translation_key="setpoint_unavailable"
            )
        return whole_degrees(value, low, high)

    async def async_command[T](self, command: Awaitable[T]) -> T:
        """Run a link command, mapping failures to Home Assistant errors."""
        try:
            return await command
        except HeaterAuthError as err:
            self.config_entry.async_start_reauth(self.hass)
            raise to_homeassistant_error(err) from err
        except (DimplexError, DimplexProtocolError) as err:
            raise to_homeassistant_error(err) from err

    async def async_start_boost(self, minutes: int, temperature_c: int) -> None:
        """Start Boost: the minutes first, then its setpoint (as ConfigR does).

        Under the Away lock, so an Away started meanwhile (for example from the
        Away return time entity) is seen: Boost during Away was never tested.
        """
        async with self._away_lock:
            if self.data is None or self.data.away_active:
                raise ServiceValidationError(
                    translation_domain=DOMAIN, translation_key="boost_not_in_away"
                )
            with ExitStack() as shown:

                def show_boost(confirmed_minutes: int) -> None:
                    # The link has confirmed that Boost is running.
                    shown.enter_context(
                        self.async_show(
                            {
                                "boost_minutes_left": confirmed_minutes,
                                "setpoint_c": temperature_c,
                            }
                        )
                    )

                try:
                    limit = await self.async_command(
                        self.link.async_start_boost(minutes, temperature_c, show_boost)
                    )
                except HomeAssistantError:
                    # The countdown may have landed before the target failed.
                    await self.async_refresh()
                    raise
                if limit is not None:
                    raise ServiceValidationError(
                        translation_domain=DOMAIN,
                        translation_key="boost_exceeds_heater_limit",
                        translation_placeholders={"minutes": str(limit)},
                    )
        await self.async_refresh()

    async def _async_end_boost(self) -> None:
        """Stop Boost and verify its countdown before publishing zero."""
        self._new_mode_targets_epoch()
        try:
            await self.async_command(self.link.async_end_boost())
        finally:
            self._new_mode_targets_epoch()
        self._apply_written(boost_minutes_left=0)

    @callback
    def _apply_written(self, **changes: Any) -> None:
        """Show what was just written until the next poll reads it back.

        Listeners are told now: with ``always_update=False`` a poll that reads
        the same values notifies no one.
        """
        if isinstance(self.data, HeaterSnapshot):
            shown = {
                field: self._requested.report(field, value)
                for field, value in changes.items()
            }
            self.data = dataclasses.replace(self.data, **shown)
            self.async_update_listeners()

    @callback
    def async_settings_due(self, now: datetime | None = None) -> None:
        """Read the slow settings on the next poll."""
        del now
        self._settings_due = True

    def _heater_time(self, now: datetime | None = None) -> datetime:
        """Project the last measured heater offset onto local wall time."""
        local = dt_util.as_local(now or dt_util.now()).replace(tzinfo=None)
        # Zero after a successful sync, kept while sync fails or is off.
        if (offset := self.link.clock_offset_s) is not None:
            local += timedelta(seconds=offset)
        return local

    def _advance_scope(
        self, operating_mode_hex: str | None
    ) -> tuple[str | None, datetime]:
        mode = heating_mode_of(operating_mode_hex)
        programme = PRESET_USER_TIMER if mode == "timer" else mode
        return programme, self._heater_time()

    def advance_is_on(self, *, heater_time: datetime | None = None) -> bool:
        """Return whether the Advance report still applies to this timer interval."""
        data = self.data
        if data is None or data.advance_active is not True:
            return False
        sample = self._advance_sample
        if sample is None or "advance_active" in self._requested:
            return True  # no timer sample to age, or still showing a request
        mode = heating_mode_of(data.operating_mode_hex)
        if mode not in TIMER_MODE_KEYS:
            return True  # retain the device flag outside timer programmes
        programme = PRESET_USER_TIMER if mode == "timer" else mode
        sampled_programme, sampled_at = sample
        if programme != sampled_programme:
            return False
        local = heater_time or self._heater_time()
        if local < sampled_at:
            return False
        week = self.timers.weeks.get(programme)
        if not week:
            return True

        # Midnight alone isn't a transition. Look for an actual start or end
        # between sample and now, including adjacent periods and week rollover.
        days = (local.date() - sampled_at.date()).days
        weekday = sampled_at.weekday()
        start, end = sampled_at.time(), local.time()
        for day in range(min(days, SCHEDULE_DAYS) + 1):
            periods = week[(weekday + day) % SCHEDULE_DAYS]
            if periods is None:
                return days == 0  # cannot carry Advance across an unread day
            for period in periods:
                for boundary in (period.start, period.end):
                    if (day > 0 or boundary > start) and (
                        day < days or boundary <= end
                    ):
                        return False
        return True

    def target_temperature_c(self, now: datetime | None = None) -> float | None:
        """Return the temperature the heater heats towards now (not in Boost or
        Away, which the climate entity shows from their own records), or None.

        In a timer programme the heater holds the period's temperature, the
        Setback temperature outside periods (AM6532 reported its 8 degC Setback
        as the setpoint, 2026-11-26), or nothing outside periods without
        Setback. Both come from the programme and Setback records, so a period
        boundary changes the target without a new snapshot. Advance swaps the
        current period until the next one (PLXE manual p. 17); heating it adds
        outside a period has no recorded temperature, so the setpoint is shown.
        The programme runs on the heater clock, so its last measured offset
        is applied. A programme changed on the heater's own
        buttons shows here after its next read (every 6 hours).
        """
        data = self.data
        if data is None:
            return None
        mode = heating_mode_of(data.operating_mode_hex)
        if mode not in TIMER_MODE_KEYS:
            return data.setpoint_c
        setback = self.settings.get(SETBACK)
        held = parse_setback_temperature(setback) if parse_setback(setback) else None
        week = self.timers.weeks.get(PRESET_USER_TIMER if mode == "timer" else mode)
        local = self._heater_time(now)
        periods = week[local.weekday()] if week else None
        if periods is None:  # programme not read yet: the heater's own value
            return data.setpoint_c if held is not None else None
        clock = local.time()
        period = next((p for p in periods if p.start <= clock < p.end), None)
        if self.advance_is_on(heater_time=local):
            return held if period is not None else data.setpoint_c
        return period.temperature_c if period is not None else held

    async def async_set_target(self, value: object) -> None:
        """Set the climate target where the heater holds it now.

        Decided under the Away lock, which every mode, Away and Boost write
        holds: there the shown mode is the one last written or reported, never
        a request still on its way. During Boost it is the setpoint; in Away the
        Away temperature; in a timer programme it leaves for Manual, because a
        setpoint written there is dropped (AM2086 2026-11-24).
        """
        async with self._away_lock:
            data = self.data
            mode = heating_mode_of(data.operating_mode_hex) if data else None
            away = (
                data is not None
                and not data.boost_minutes_left
                and (data.away_active or mode == PRESET_AWAY)
            )
            if away:
                await self._async_write_away_temperature(value)
            elif data is not None and data.boost_minutes_left:
                # Boost's own setpoint: the heater restores the mode's after.
                await self._async_write_setpoint(value)
            else:
                # The heater files a setpoint under the mode it then reports,
                # which can differ (Manual at 19 degC or less reads back as
                # Eco), and a failed write may still have arrived: forget the
                # targets until a poll that starts after the write reports them.
                self._forget_mode_targets()
                try:
                    if mode in TIMER_MODE_KEYS:
                        await self._async_write_manual(self.check_setpoint(value))
                    else:
                        await self._async_write_setpoint(value)
                finally:
                    self._forget_mode_targets()
        # After the lock: the refresh can poll at once.
        await self.async_request_refresh()

    async def _async_write_values(
        self, writes: tuple[tuple[GattAddress, bytes], ...]
    ) -> None:
        """Write values in one link operation, inside ``async_show``.

        The link writes them one by one, so a failure can leave the first ones
        written: polling before the error leaves ``async_show`` makes what the
        heater then holds the value shown again.
        """
        try:
            await self.async_command(self.link.async_write_many(writes))
        except HomeAssistantError:
            if len(writes) > 1:
                await self.async_refresh()
            raise

    async def _async_write_setpoint(self, value: object) -> None:
        """Write the setpoint where it is the target (Away lock held)."""
        temperature_c = self.check_setpoint(value)
        with self.async_show({"setpoint_c": temperature_c}):
            await self.async_command(
                self.link.async_write(SETPOINT, encode_setpoint(temperature_c))
            )

    async def _async_write_manual(self, temperature_c: int) -> None:
        """Write Manual and the setpoint in one link operation (Away lock held)."""
        manual = encode_preset_mode(PRESET_MANUAL)
        with self.async_show(
            {"operating_mode_hex": manual.hex(), "setpoint_c": temperature_c}
        ):
            await self._async_write_values(
                ((HEATING_MODE, manual), (SETPOINT, encode_setpoint(temperature_c)))
            )

    async def async_set_advance(self, enabled: bool) -> None:
        """Switch Advance; starting it needs a timer programme, checked under the
        Away lock so a mode change still on its way can't pass the check.
        """
        async with self._away_lock:
            data = self.data
            mode = heating_mode_of(data.operating_mode_hex) if data else None
            if enabled and (
                data is None or data.away_active or mode not in TIMER_MODE_KEYS
            ):
                raise ServiceValidationError(
                    translation_domain=DOMAIN, translation_key="advance_requires_timer"
                )
            with self.async_show({"advance_active": enabled}):
                await self.async_command(
                    self.link.async_write(ADVANCE_HEATING, bytes((int(enabled),)))
                )
                if enabled and isinstance(data, HeaterSnapshot):
                    self._advance_sample = self._advance_scope(data.operating_mode_hex)
        await self.async_request_refresh()

    @property
    def gdid(self) -> str | None:
        """Return the heater's Dimplex appliance id once read."""
        return parse_gdid(self.settings.get(GDID))

    def _apply_settings(self, values: dict[GattAddress, bytes | None]) -> None:
        """Store verified setting values and notify listeners on change."""
        changed = False
        for address, value in values.items():
            if value is None or SLOW_SETTINGS[address](value) is None:
                continue
            shown = self._requested_settings.report(address, value)
            if shown != self.settings.get(address):
                self.settings[address] = shown
                changed = True
        if changed:
            self.async_update_listeners()

    async def async_write_setting(self, address: GattAddress, payload: bytes) -> None:
        """Write a slow setting, shown at once; the next poll reads it back."""
        with self.async_show(settings={address: payload}):
            await self.async_command(self.link.async_write(address, payload))
        self._settings_due = True

    async def async_set_sound(self, enabled: bool) -> None:
        """Write the sound setting."""
        await self.async_write_setting(SOUND, encode_sound(enabled))

    async def async_set_setback(self, enabled: bool) -> None:
        """Switch Setback, keeping the heater's Setback temperature."""
        await self._async_write_setback(enabled, None)

    async def async_set_setback_temperature(self, value: object) -> None:
        """Set the Setback temperature (whole degC), keeping Setback on/off."""
        temperature = whole_degrees(
            value, SETBACK_TEMPERATURE_MIN_C, SETBACK_TEMPERATURE_MAX_C
        )
        await self._async_write_setback(None, temperature)

    async def _async_write_setback(
        self, enabled: bool | None, temperature: int | None
    ) -> None:
        """Change one part of the Setback record, keeping the other.

        The record is read, written and read back in one link operation, so a
        change made on the heater's menu since the last poll is kept, and a
        value the heater refuses is reported instead of shown.
        """
        written: list[bytes] = []

        def build(current: bytes | None) -> bytes:
            try:
                written.append(encode_setback(enabled, current, temperature))
            except DimplexProtocolError as err:
                raise ServiceValidationError(
                    translation_domain=DOMAIN, translation_key="setting_unavailable"
                ) from err
            return written[0]

        try:
            expected = {
                SETBACK: encode_setback(
                    enabled, self.settings.get(SETBACK), temperature
                )
            }
        except DimplexProtocolError:
            expected = {}  # unknown until the link reads it: nothing to show
        kept: bytes | None = None
        try:
            with self.async_show(settings=expected):
                kept = await self.async_command(
                    self.link.async_read_then_write(SETBACK, build, read_back=True)
                )
                if kept != written[0]:
                    raise HomeAssistantError(
                        translation_domain=DOMAIN, translation_key="setting_not_kept"
                    )
        finally:
            if kept is not None:  # what the heater holds; unreadable keeps the last
                shown = self._requested_settings.report(SETBACK, kept)
                self._show(settings={SETBACK: shown})
        self._settings_due = True  # confirmed by the next poll, as other writes

    async def async_set_temperature_offset(self, offset_c: float) -> None:
        """Write the room-temperature offset in 0.1 degC steps."""
        try:
            payload = encode_temperature_offset(offset_c)
        except DimplexProtocolError as err:
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="invalid_temperature_offset",
                translation_placeholders={
                    "min": f"{-TEMPERATURE_OFFSET_LIMIT_C:g}",
                    "max": f"{TEMPERATURE_OFFSET_LIMIT_C:g}",
                },
            ) from err
        await self.async_write_setting(ROOM_TEMPERATURE_OFFSET, payload)

    async def async_set_boost_temperature(self, temperature_c: float) -> None:
        """Set the Boost temperature within the heater's setpoint range.

        A Boost already running keeps its target; the next Boost uses this.
        """
        value = self.check_setpoint(temperature_c)
        await self.async_write(
            BOOST_TEMPERATURE,
            encode_boost_temperature(value),
            show={"boost_temperature_c": value},
        )

    async def async_set_away_temperature(self, temperature_c: object) -> None:
        """Change the Away target, keeping Away's state and return time."""
        async with self._away_lock:
            await self._async_write_away_temperature(temperature_c)
        await self.async_request_refresh()

    async def _async_write_away_temperature(self, temperature_c: object) -> None:
        """Write the Away target into the live Away record (Away lock held)."""
        value = whole_degrees(
            temperature_c, AWAY_TEMPERATURE_MIN_C, AWAY_TEMPERATURE_MAX_C
        )
        data = self.data
        if data is None or data.away_active is None:
            raise ServiceValidationError(
                translation_domain=DOMAIN, translation_key="setting_unavailable"
            )
        # Writing the Away record always makes the heater enter Away, whatever
        # the active byte or deadline (hardware 2026-11-24 18:44 and 18:48,
        # AM2086). Only an active Away can have its temperature changed.
        if not data.away_active:
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="away_temperature_needs_away",
            )

        def build(current: bytes | None) -> bytes:
            # The live record, read in the same operation: Away may have ended
            # on the heater since the last poll, and writing the record would
            # start it again.
            live = parse_away_mode(current)
            if live is None or not live[0] or live[1] is None:
                raise ServiceValidationError(
                    translation_domain=DOMAIN,
                    translation_key="away_temperature_needs_away",
                )
            return encode_away_mode(True, live[1], value)

        with self.async_show({"away_target_temperature_c": value}):
            await self.async_command(self.link.async_read_then_write(AWAY_MODE, build))

    async def async_set_away_mode(self, *, until: datetime | None = None) -> None:
        """Start Away until ``until`` (or the last return time still ahead)."""
        async with self._away_lock:
            now = dt_util.now().replace(tzinfo=None, second=0, microsecond=0)
            data = self.data
            if until is None and data is not None and data.away_until is not None:
                if data.away_until > now:
                    until = data.away_until
            if until is None:
                raise ServiceValidationError(
                    translation_domain=DOMAIN, translation_key="away_until_required"
                )
            try:
                if until.tzinfo is not None:
                    until = dt_util.as_local(until)
            except OverflowError as err:
                raise ServiceValidationError(
                    translation_domain=DOMAIN, translation_key="invalid_away_until"
                ) from err
            until = until.replace(tzinfo=None, second=0, microsecond=0)
            # Away encodes year minus 2000 in one byte and drops seconds.
            if not 2000 <= until.year <= 2255 or until <= now:
                raise ServiceValidationError(
                    translation_domain=DOMAIN, translation_key="invalid_away_until"
                )

            boost_stop_attempted = False

            def on_boost_stop() -> None:
                nonlocal boost_stop_attempted
                boost_stop_attempted = True
                self._new_mode_targets_epoch()

            try:
                try:
                    deadline, target = await self.async_command(
                        self.link.async_start_away(
                            until, self._away_target(), on_boost_stop=on_boost_stop
                        )
                    )
                finally:
                    if boost_stop_attempted:
                        self._new_mode_targets_epoch()
            except HomeAssistantError as err:
                if boost_stop_attempted or err.translation_key == "away_not_confirmed":
                    # A stop or Away write may already have changed the heater.
                    await self.async_refresh()
                raise

            shown: dict[str, Any] = {
                "away_active": True,
                "away_until": deadline,
                "away_target_temperature_c": target,
            }
            if boost_stop_attempted or (data is not None and data.boost_minutes_left):
                # The verified Away start cannot leave a running Boost.
                shown["boost_minutes_left"] = 0
            self._apply_written(**shown)
        await self.async_request_refresh()

    async def async_set_heating_mode(self, payload: bytes) -> None:
        """Write a heating mode, ending Boost and leaving Away first.

        Under the Away lock, so an Away temperature change cannot re-enter Away
        between the writes.
        """
        async with self._away_lock:
            data = self.data
            boosting = isinstance(data, HeaterSnapshot) and bool(
                data.boost_minutes_left
            )
            show: dict[str, Any] = {
                "operating_mode_hex": payload.hex(),
                **self._mode_target_shown(payload),
            }
            writes: tuple[tuple[GattAddress, bytes], ...] = ((HEATING_MODE, payload),)
            if data is not None and (
                data.away_active
                or heating_mode_of(data.operating_mode_hex) == PRESET_AWAY
            ):
                # One link operation: in per-poll mode separate writes would be
                # 10 s apart, and the Away write alone can leave the heater in
                # Away (any Away-record write enters it; the mode write ends it).
                until = data.away_until or dt_util.now().replace(tzinfo=None)
                leave = encode_away_mode(False, until, self._away_target())
                writes = ((AWAY_MODE, leave), *writes)
                show |= {"away_active": False, "away_until": until}
            with self.async_show(show):
                if boosting:
                    try:
                        await self._async_end_boost()
                    except HomeAssistantError:
                        await self.async_refresh()
                        raise
                await self._async_write_values(writes)
        # Not the debounced request: the next action of a script (a preset of
        # the new mode) is validated against the state, so it must be current.
        await self.async_refresh()

    def _away_target(self) -> int:
        """Return the last reported Away temperature within the supported range.

        Default to 7 degC so a malformed record never writes an unheated Away.
        """
        data = self.data
        value = data.away_target_temperature_c if data is not None else None
        if (
            value is not None
            and AWAY_TEMPERATURE_MIN_C <= value <= AWAY_TEMPERATURE_MAX_C
        ):
            return value
        return AWAY_TEMPERATURE_MIN_C
