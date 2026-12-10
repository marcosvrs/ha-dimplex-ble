"""The heater's timer programmes: read, shown in the calendars, saved, restored.

The coordinator asks which programme records the next poll reads
(:meth:`TimerProgrammes.records_due`), hands over what it read
(:meth:`TimerProgrammes.async_poll_read`) and starts the flush of changes that
waited for the heater after a good poll (:meth:`TimerProgrammes.async_poll_ok`).
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from datetime import datetime
from itertools import chain
from typing import TYPE_CHECKING

from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.util import dt as dt_util

from .const import DOMAIN
from .errors import HeaterUnavailableError
from .link import HeaterLink, WeekSchedule
from .protocol import (
    SCHEDULE_PROGRAMMES,
    DimplexProtocolError,
    SchedulePeriod,
    encode_schedule_day,
)
from .schedule_keeper import ScheduleKeeper

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigEntry

_LOGGER = logging.getLogger(__name__)


class TimerProgrammes:
    """The heater's timer programmes, by preset, with their backup on disk."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        link: HeaterLink,
        command: Callable[[Awaitable[None]], Awaitable[None]],
        notify: Callable[[], None],
    ) -> None:
        """Initialize; ``command`` maps link failures, ``notify`` updates entities."""
        self._hass = hass
        self._entry = entry
        self.link = link
        self._command = command
        self._notify = notify
        # Timer programme -> 7 days (Monday first); a day is None when unread.
        self.weeks: dict[str, WeekSchedule] = {}
        self.read_at: datetime | None = None
        self.keeper = ScheduleKeeper(hass, entry.entry_id, entry.title)
        self._due = True
        self._applying_pending = False
        # Saves and the flush of waiting changes never interleave, so a newer
        # save cannot be overwritten by an older waiting one.
        self._lock = asyncio.Lock()

    def records_due(self) -> tuple[int, ...]:
        """Return the programme records the next poll reads (none when not due)."""
        return tuple(SCHEDULE_PROGRAMMES.values()) if self._due else ()

    def async_poll_read(self, schedules: dict[int, WeekSchedule]) -> None:
        """Take the programmes a poll read; stay due until one poll read them."""
        if self._due and schedules:
            self._due = False
            self._apply(schedules)

    @callback
    def async_poll_ok(self) -> None:
        """The heater answers again: write the changes that waited for it."""
        if self.keeper.pending and not self._applying_pending:
            self._applying_pending = True
            self._entry.async_create_background_task(
                self._hass,
                self._async_apply_pending(),
                "dimplex_ble pending schedule",
            )

    async def _async_apply_pending(self) -> None:
        """Write the schedule changes saved while the heater was unreachable."""
        try:
            async with self._lock:
                # Read only now: a save that ran first has already cleared it.
                for preset, days in list(self.keeper.pending.items()):
                    await self._async_save(preset, dict(days))
        except HomeAssistantError as err:
            # A refused day is dropped (it would never be kept): say so.
            log = (
                _LOGGER.warning
                if err.translation_key == "schedule_not_saved"
                else _LOGGER.debug
            )
            log("Pending schedule for %s not written: %s", self.link.address, err)
        finally:
            self._applying_pending = False

    async def async_save(
        self, preset: str, days: dict[int, tuple[SchedulePeriod, ...]]
    ) -> None:
        """Save days of a programme (see :meth:`_async_save`)."""
        async with self._lock:
            await self._async_save(preset, days)

    async def _async_save(
        self, preset: str, days: dict[int, tuple[SchedulePeriod, ...]]
    ) -> None:
        """Save whole days of a programme and verify each by reading it back.

        Days are saved one by one. If the link fails part-way, the days already
        read back are kept, every programme is read again in the background,
        and the error says how many days were saved. Running the action again
        is safe: it replaces the same days. (No rollback: undoing would need
        more writes over the link that just failed.)
        """
        programme = SCHEDULE_PROGRAMMES[preset]
        try:
            payloads = {
                day: encode_schedule_day(programme, day, periods)
                for day, periods in days.items()
            }
        except DimplexProtocolError as err:
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="invalid_schedule",
                translation_placeholders={"reason": str(err)},
            ) from err
        expected = {
            day: tuple(sorted(periods, key=lambda period: period.start))
            for day, periods in days.items()
        }
        readback: dict[int, tuple[SchedulePeriod, ...] | None] = {}
        try:
            await self._command(
                self.link.async_save_schedule(programme, payloads, readback)
            )
        except HomeAssistantError as err:
            self._store_days(preset, readback)
            self._due = True  # every programme is read again
            saved = self._note_saved(preset, expected, readback)
            if err.translation_key != HeaterUnavailableError.translation_key:
                raise
            # Unreachable: the days not yet saved wait for the heater (on disk);
            # the heater runs its programme without Bluetooth meanwhile.
            self.keeper.queue(
                preset, {d: p for d, p in expected.items() if d not in saved}
            )
            return
        self._store_days(preset, readback)
        if self._note_saved(preset, expected, readback) != set(expected):
            raise HomeAssistantError(
                translation_domain=DOMAIN, translation_key="schedule_not_saved"
            )

    def _note_saved(
        self,
        preset: str,
        expected: dict[int, tuple[SchedulePeriod, ...]],
        readback: dict[int, tuple[SchedulePeriod, ...] | None],
    ) -> set[int]:
        """Back up the days the heater kept; a refused day is not retried."""
        saved = set()
        for day, periods in readback.items():
            if periods == expected[day]:
                self.keeper.note_saved(preset, day, periods)
                saved.add(day)
            else:
                self.keeper.drop(preset, day)
        return saved

    async def async_restore(self, preset: str | None = None) -> None:
        """Write the backup copy of one programme (or all) back to the heater."""
        backup = self.keeper.backup
        presets = [preset] if preset is not None else list(backup)
        # Restoring part of a week would leave the rest as the heater has it,
        # which after a reset is not what the user saved: only whole weeks.
        if not presets or any(p not in backup or None in backup[p] for p in presets):
            raise ServiceValidationError(
                translation_domain=DOMAIN, translation_key="no_schedule_backup"
            )
        restores = {
            name: {d: p for d, p in enumerate(backup[name]) if p is not None}
            for name in presets
        }
        # A legacy backup may have discarded tenths. Do not overwrite any
        # fractional values we can still see on the heater with that backup.
        if any(
            not float(period.temperature_c).is_integer()
            for name, days in restores.items()
            for periods in chain(days.values(), self.weeks.get(name, ()))
            if periods is not None
            for period in periods
        ):
            raise ServiceValidationError(
                translation_domain=DOMAIN, translation_key="fractional_schedule_restore"
            )
        for name, days in restores.items():
            await self.async_save(name, days)

    def _store_days(
        self, preset: str, readback: dict[int, tuple[SchedulePeriod, ...] | None]
    ) -> None:
        """Show the read-back days in the calendars."""
        if not readback:
            return
        week: WeekSchedule = list(self.weeks.get(preset, [None] * 7))
        for day, periods in readback.items():
            week[day] = periods
        self.weeks = {**self.weeks, preset: week}
        self._notify()

    @callback
    def async_mark_due(self, now: datetime | None = None) -> None:
        """Read the timer programmes on the next poll.

        Schedules change only on the heater, in the Dimplex app or through the
        set_schedule action.
        """
        del now
        self._due = True

    def _apply(self, schedules: dict[int, WeekSchedule]) -> None:
        """Store the programmes by preset and notify listeners on change."""
        by_preset = {
            preset: schedules[programme]
            for preset, programme in SCHEDULE_PROGRAMMES.items()
            if programme in schedules
        }
        self.read_at = dt_util.utcnow()
        for preset, week in by_preset.items():
            self.keeper.note_read(preset, week)
        if by_preset != self.weeks:
            self.weeks = by_preset
            self._notify()
