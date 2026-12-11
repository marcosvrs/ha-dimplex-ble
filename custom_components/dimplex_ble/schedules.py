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
from typing import TYPE_CHECKING
from uuid import uuid4

from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.util import dt as dt_util

from .const import DOMAIN
from .errors import HeaterUnavailableError, ScheduleCheckError
from .link import (
    HeaterLink,
    SchedulePoll,
    ScheduleReadback,
    ScheduleWrite,
    ScheduleWrites,
    WeekSchedule,
)
from .protocol import (
    SCHEDULE_DAYS,
    SCHEDULE_PROGRAMMES,
    DimplexProtocolError,
    UnconfirmedSchedule,
    encode_schedule_day,
)
from .schedule_keeper import Day, ScheduleBatch, ScheduleKeeper

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigEntry

_LOGGER = logging.getLogger(__name__)
_SCHEDULE_RECORDS = tuple(
    (programme, day)
    for programme in SCHEDULE_PROGRAMMES.values()
    for day in range(SCHEDULE_DAYS)
)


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
        # Timer programme -> 7 days (Monday first); None means unread.
        self.weeks: dict[str, WeekSchedule] = {}
        self.read_at: datetime | None = None
        self._stale: set[tuple[int, int]] = set()
        self.keeper = ScheduleKeeper(hass, entry.entry_id, entry.title)
        self._applying_pending = False
        self._cycle_remaining = _SCHEDULE_RECORDS
        self._generation = 0
        self._closing = False
        # Saves and the flush of waiting changes never interleave, so a newer
        # save cannot be overwritten by an older waiting one.
        self._lock = asyncio.Lock()

    async def async_close(self) -> None:
        """Stop new saves and flush any completed readbacks before unload."""
        self._closing = True
        async with self._lock:
            await self.keeper.async_flush()

    @property
    def generation(self) -> int:
        """Return the full-refresh generation for associating an in-flight poll."""
        return self._generation

    def records_due(self) -> tuple[tuple[int, int], ...]:
        """Return transient misses each poll, or all days on a full refresh."""
        return self._cycle_remaining

    def async_poll_read(
        self,
        poll: SchedulePoll,
        requested: tuple[tuple[int, int], ...],
        generation: int,
    ) -> None:
        """Merge confirmed days from the captured request, ignoring obsolete polls."""
        if (
            self._writes_blocked
            or self._lock.locked()
            or generation != self._generation
        ):
            return
        pairs = set(requested)
        if not pairs:
            return
        if not poll.supported:
            self._stale = set(self._cycle_remaining)
            self._cycle_remaining = ()
            return
        obtained = {
            (programme, day)
            for programme, week in poll.schedules.items()
            for day, periods in enumerate(week)
            if periods is not None
        } & pairs
        self._cycle_remaining = tuple(
            pair for pair in self._cycle_remaining if pair not in obtained
        )
        self._stale = set(self._cycle_remaining)
        if not self._cycle_remaining:
            self.read_at = dt_util.utcnow()
        self._apply(poll.schedules, obtained)

    @callback
    def async_poll_ok(self) -> None:
        """The heater answers again: write the changes that waited for it."""
        if (
            not self._writes_blocked
            and self.keeper.pending
            and not self._applying_pending
        ):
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
                # A save that took the lock first has already superseded its days.
                for batch in self.keeper.pending_batches():
                    if self._writes_blocked:
                        break
                    try:
                        if not await self._async_save(batch):
                            break  # the link is down again
                    except HomeAssistantError as err:
                        log = (
                            _LOGGER.warning
                            if err.translation_key == "schedule_not_saved"
                            else _LOGGER.debug
                        )
                        log(
                            "Pending schedule for %s not written: %s",
                            self.link.address,
                            err,
                        )
        finally:
            self._applying_pending = False

    async def async_save(self, preset: str, days: dict[int, Day]) -> None:
        """Replace whole days as an explicit user edit."""
        async with self._lock:
            self._require_open()
            await self._async_save(ScheduleBatch({preset: days}))

    def observed_day(self, preset: str, day: int) -> Day | None:
        """Return a known day only while its cached observation is fresh."""
        week = self.weeks.get(preset)
        if (
            week is None
            or not 0 <= day < SCHEDULE_DAYS
            or (SCHEDULE_PROGRAMMES[preset], day) in self._stale
        ):
            return None
        return week[day]

    async def async_edit_day(
        self,
        preset: str,
        day: int,
        expected: Day,
        periods: Day,
        *,
        authorize: Callable[[], None],
    ) -> None:
        """Replace one day only if its fresh heater value still matches expected."""
        async with self._lock:
            self._require_open()
            authorize()
            if day in self.keeper.pending.get(preset, {}):
                raise HomeAssistantError(
                    translation_domain=DOMAIN, translation_key="assist_schedule_pending"
                )
            previous = self.observed_day(preset, day)
            if previous is None:
                raise HomeAssistantError(
                    translation_domain=DOMAIN, translation_key="assist_schedule_unknown"
                )
            if previous != expected:
                raise HomeAssistantError(
                    translation_domain=DOMAIN, translation_key="assist_schedule_changed"
                )
            programme = SCHEDULE_PROGRAMMES[preset]
            try:
                write = ScheduleWrite(
                    tuple(sorted(periods, key=lambda p: p.start)),
                    encode_schedule_day(programme, day, periods),
                    expected=expected,
                )
            except DimplexProtocolError as err:
                raise ServiceValidationError(
                    translation_domain=DOMAIN,
                    translation_key="invalid_schedule",
                    translation_placeholders={"reason": str(err)},
                ) from err
            observed: ScheduleReadback = {}

            def ensure_writable() -> None:
                self._require_open()
                authorize()

            try:
                await self._command(
                    self.link.async_save_schedules(
                        {programme: {day: write}},
                        observed,
                        restore=False,
                        ensure_writable=ensure_writable,
                    )
                )
            except HomeAssistantError as err:
                if isinstance(
                    observed.get(programme, {}).get(day), UnconfirmedSchedule
                ):
                    raise HomeAssistantError(
                        translation_domain=DOMAIN,
                        translation_key="assist_schedule_unconfirmed",
                    ) from err
                raise
            finally:
                readback = observed.get(programme, {})
                actual = readback.get(day)
                if actual == write.periods:
                    self.keeper.note_saved(preset, day, write.periods)
                self._store_days(preset, readback)
                # Only this day can have changed. Discard overlapping poll results
                # and re-read that day if we did not get a reply.
                self._generation += 1
                if not isinstance(actual, tuple):
                    pair = (programme, day)
                    self._stale.add(pair)
                    if pair not in self._cycle_remaining:
                        self._cycle_remaining += (pair,)
            if actual != write.periods:
                raise HomeAssistantError(
                    translation_domain=DOMAIN,
                    translation_key="assist_schedule_unconfirmed",
                )

    @property
    def _writes_blocked(self) -> bool:
        return self._closing or self._entry.state in (
            ConfigEntryState.UNLOAD_IN_PROGRESS,
            ConfigEntryState.FAILED_UNLOAD,
        )

    def _require_open(self) -> None:
        if self._writes_blocked:
            raise HomeAssistantError(
                translation_domain=DOMAIN, translation_key="schedule_entry_unloading"
            )

    async def _async_save(self, batch: ScheduleBatch) -> bool:
        refresh_was_partial = bool(self._cycle_remaining) and (
            self._cycle_remaining != _SCHEDULE_RECORDS
        )
        self._generation += 1
        writes: ScheduleWrites = {}
        try:
            for preset, days in batch.changes.items():
                programme = SCHEDULE_PROGRAMMES[preset]
                prepared = writes[programme] = {}
                for day, periods in days.items():
                    if batch.restore and any(
                        not float(p.temperature_c).is_integer() for p in periods
                    ):
                        raise ServiceValidationError(
                            translation_domain=DOMAIN,
                            translation_key="fractional_schedule_restore",
                        )
                    prepared[day] = ScheduleWrite(
                        tuple(sorted(periods, key=lambda p: p.start)),
                        encode_schedule_day(programme, day, periods),
                        batch.unconfirmed.get((preset, day)),
                    )
        except DimplexProtocolError as err:
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="invalid_schedule",
                translation_placeholders={"reason": str(err)},
            ) from err
        observed: ScheduleReadback = {}
        try:
            await self._command(
                self.link.async_save_schedules(
                    writes,
                    observed,
                    restore=batch.restore,
                    ensure_writable=self._require_open,
                )
            )
        except asyncio.CancelledError:
            self._reconcile(batch, writes, observed)
            self._restart_cycle()
            raise
        except HomeAssistantError as err:
            unavailable = isinstance(err.__cause__, HeaterUnavailableError)
            refused = self._reconcile(batch, writes, observed, queue_unsent=unavailable)
            if not isinstance(err.__cause__, ScheduleCheckError) or (
                refresh_was_partial and any(observed.values())
            ):
                self._restart_cycle()
            if not unavailable:
                raise
            if not refused:
                return False
        else:
            failed = self._reconcile(batch, writes, observed)
            if refresh_was_partial and any(observed.values()):
                self._restart_cycle()
            if not failed:
                return True
        raise HomeAssistantError(
            translation_domain=DOMAIN, translation_key="schedule_not_saved"
        )

    def _reconcile(
        self,
        batch: ScheduleBatch,
        writes: ScheduleWrites,
        readback: ScheduleReadback,
        *,
        queue_unsent: bool = False,
    ) -> bool:
        """Keep confirmed saves and retry uncertain ones only after a fresh read."""
        failed = False
        for preset in batch.changes:
            programme = SCHEDULE_PROGRAMMES[preset]
            observed = readback.get(programme, {})
            self._store_days(preset, observed)
            waiting: dict[int, Day] = {}
            unconfirmed: dict[int, UnconfirmedSchedule] = {}
            for day, write in writes[programme].items():
                if day not in observed:
                    if queue_unsent:
                        waiting[day] = write.periods
                        if write.unconfirmed is not None:
                            unconfirmed[day] = write.unconfirmed
                    continue
                actual = observed[day]
                if isinstance(actual, UnconfirmedSchedule):
                    waiting[day] = write.periods
                    unconfirmed[day] = actual
                    if not queue_unsent:
                        failed = True
                elif actual == write.periods:
                    self.keeper.note_saved(preset, day, actual)
                else:
                    self.keeper.drop(preset, day)
                    failed = True
            if waiting:
                if batch.request_id is None:
                    batch.request_id = uuid4().hex
                self.keeper.queue(
                    preset,
                    waiting,
                    request_id=batch.request_id,
                    restore=batch.restore,
                    unconfirmed=unconfirmed,
                )
        return failed

    def _restart_cycle(self) -> None:
        """Invalidate the refresh after a save changed or may have changed a day."""
        self._cycle_remaining = _SCHEDULE_RECORDS
        self._stale = set(_SCHEDULE_RECORDS)
        self._generation += 1

    async def async_restore(self, preset: str | None = None) -> None:
        """Write the backup copy of one programme (or all) back to the heater."""
        async with self._lock:
            self._require_open()
            backup = self.keeper.backup
            presets = [preset] if preset is not None else list(backup)
            if not presets or any(
                p not in backup or len(backup[p]) != SCHEDULE_DAYS or None in backup[p]
                for p in presets
            ):
                raise ServiceValidationError(
                    translation_domain=DOMAIN, translation_key="no_schedule_backup"
                )
            await self._async_save(
                ScheduleBatch(
                    {
                        name: {
                            d: p for d, p in enumerate(backup[name]) if p is not None
                        }
                        for name in presets
                    },
                    restore=True,
                )
            )

    def _store_days(
        self, preset: str, readback: dict[int, Day | UnconfirmedSchedule]
    ) -> None:
        """Show the read-back days in the calendars."""
        if not readback:
            return
        week: WeekSchedule = list(self.weeks.get(preset, [None] * SCHEDULE_DAYS))
        for day, periods in readback.items():
            week[day] = None if isinstance(periods, UnconfirmedSchedule) else periods
        self.weeks = {**self.weeks, preset: week}
        self._notify()

    @callback
    def async_mark_due(self, now: datetime | None = None) -> None:
        """Read the timer programmes on the next poll.

        Schedules change only on the heater, in the Dimplex app or through the
        set_schedule action.
        """
        del now
        self._cycle_remaining = _SCHEDULE_RECORDS
        self._stale = set(_SCHEDULE_RECORDS)
        self._generation += 1

    def _apply(
        self,
        schedules: dict[int, WeekSchedule],
        obtained: set[tuple[int, int]],
    ) -> None:
        """Merge confirmed days; seed backups only from a complete request."""
        for preset, programme in SCHEDULE_PROGRAMMES.items():
            if programme not in schedules:
                continue
            week = list(self.weeks.get(preset, [None] * SCHEDULE_DAYS))
            for day in range(SCHEDULE_DAYS):
                if (programme, day) in obtained:
                    week[day] = schedules[programme][day]
            if all((programme, day) in obtained for day in range(SCHEDULE_DAYS)):
                self.keeper.note_read(preset, schedules[programme])
            if self.weeks.get(preset) != week:
                self.weeks = {**self.weeks, preset: week}
                self._notify()
