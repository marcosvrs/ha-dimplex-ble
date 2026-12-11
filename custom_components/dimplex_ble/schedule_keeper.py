"""Keep a heater's timer programmes safe: a backup copy and changes not yet saved.

The heater runs its programmes on its own, so a change only has to reach it
once. If the heater cannot be reached, the change waits here (on disk, across
restarts) and is written after the next successful poll. The backup is seeded
from the first complete read and then follows only the changes saved through
Home Assistant, so a heater reset to its factory schedule never overwrites it.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import time
from typing import Any
from uuid import uuid4

from homeassistant.core import HomeAssistant
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.storage import Store

from .const import DOMAIN
from .protocol import SCHEDULE_DAYS, SchedulePeriod, UnconfirmedSchedule

STORAGE_VERSION = 1
SAVE_DELAY_S = 1

type Day = tuple[SchedulePeriod, ...]
type ScheduleChanges = dict[str, dict[int, Day]]
type DayKey = tuple[str, int]
type PendingIntent = tuple[str, bool, UnconfirmedSchedule | None]


@dataclass(slots=True)
class ScheduleBatch:
    """One request's outstanding days and the ones that might already be saved."""

    changes: ScheduleChanges = field(default_factory=dict)
    request_id: str | None = None
    restore: bool = False
    unconfirmed: dict[DayKey, UnconfirmedSchedule] = field(default_factory=dict)


def pending_issue_id(entry_id: str) -> str:
    """Return the repair issue id of one entry's waiting schedule change."""
    return f"schedule_pending_{entry_id}"


def day_to_json(periods: Day) -> list[list[Any]]:
    """Encode one day as ``[["06:30", "08:00", 21], ...]``."""
    return [[f"{p.start:%H:%M}", f"{p.end:%H:%M}", p.temperature_c] for p in periods]


def _day_from_json(raw: list[list[Any]]) -> Day:
    return tuple(
        SchedulePeriod(time.fromisoformat(start), time.fromisoformat(end), temp)
        for start, end, temp in raw
    )


def _intent_from_json(value: object, preset: str) -> PendingIntent:
    # Older queues could have been written before a disconnect. With no
    # pre-write day on record they may be confirmed, but must never be retried.
    if not isinstance(value, list) or not 2 <= len(value) <= 3:
        return (f"legacy:{preset}", True, UnconfirmedSchedule(None))
    request, restore, *previous = value
    if not isinstance(request, str) or not isinstance(restore, bool):
        return (f"legacy:{preset}", True, UnconfirmedSchedule(None))
    if not previous:
        return (request, restore, None)
    try:
        before = _day_from_json(previous[0]) if isinstance(previous[0], list) else None
    except TypeError, ValueError:
        before = None
    return (request, restore, UnconfirmedSchedule(before))


class ScheduleKeeper:
    """The backup copy and the pending changes of one heater."""

    def __init__(self, hass: HomeAssistant, entry_id: str, name: str) -> None:
        """Bind to one config entry's storage file and repair issue."""
        self._hass = hass
        self._entry_id = entry_id
        self._name = name
        self._store: Store[dict[str, Any]] = Store(
            hass, STORAGE_VERSION, f"{DOMAIN}.{entry_id}.schedules"
        )
        # Programme -> 7 days (Monday first); a day is None while unknown.
        self.backup: dict[str, list[Day | None]] = {}
        # Programme -> day -> periods still to be written to the heater.
        self.pending: ScheduleChanges = {}
        self._intents: dict[DayKey, PendingIntent] = {}
        self._changed = False

    async def async_load(self) -> None:
        """Load the backup and the pending changes saved before a restart."""
        data = await self._store.async_load() or {}
        self.backup = {
            preset: [None if day is None else _day_from_json(day) for day in week]
            for preset, week in data.get("backup", {}).items()
        }
        self.pending = {
            preset: {int(day): _day_from_json(periods) for day, periods in days.items()}
            for preset, days in data.get("pending", {}).items()
        }
        self._intents = {}
        intents = data.get("pending_intents", {})
        for preset, days in self.pending.items():
            saved = intents.get(preset, {})
            for day in days:
                self._intents[preset, day] = _intent_from_json(
                    saved.get(str(day)), preset
                )
        self._update_issue()

    def pending_batches(self) -> list[ScheduleBatch]:
        """Replay independent requests independently, even within a programme."""
        batches: dict[tuple[str, bool], ScheduleBatch] = {}
        for preset, days in self.pending.items():
            for day, periods in days.items():
                request, restore, unconfirmed = self._intents[preset, day]
                key = (request, restore)
                if key not in batches:
                    batches[key] = ScheduleBatch(request_id=request, restore=restore)
                batch = batches[key]
                batch.changes.setdefault(preset, {})[day] = periods
                if unconfirmed is not None:
                    batch.unconfirmed[preset, day] = unconfirmed
        return list(batches.values())

    def note_read(self, preset: str, week: list[Day | None]) -> None:
        """Seed the backup from a complete read: only days it does not know yet.

        Days saved through Home Assistant are never replaced by a read, so a
        reset heater cannot overwrite them. A partial read seeds nothing: its
        missing days could later be filled from a reset heater, mixing weeks.
        """
        if any(periods is None for periods in week):
            return
        backup = self.backup.setdefault(preset, [None] * SCHEDULE_DAYS)
        filled = False
        for index, periods in enumerate(week):
            if backup[index] is None and periods is not None:
                backup[index] = periods
                filled = True
        if filled:
            self._save()

    def note_saved(self, preset: str, day: int, periods: Day) -> None:
        """A day was written and verified: back it up, drop it from pending."""
        week = self.backup.setdefault(preset, [None] * SCHEDULE_DAYS)
        week[day] = periods
        self._discard(preset, day)
        self._save()

    def drop(self, preset: str, day: int) -> None:
        """Forget a pending day the heater refused (it would never be kept)."""
        if self._discard(preset, day):
            self._save()

    def _discard(self, preset: str, day: int) -> bool:
        self._intents.pop((preset, day), None)
        days = self.pending.get(preset, {})
        removed = days.pop(day, None) is not None
        if not days:
            self.pending.pop(preset, None)
        return removed

    def queue(
        self,
        preset: str,
        days: dict[int, Day],
        *,
        request_id: str | None = None,
        restore: bool = False,
        unconfirmed: dict[int, UnconfirmedSchedule] | None = None,
    ) -> None:
        """Keep only the newest intent for each affected day."""
        request = request_id if request_id is not None else uuid4().hex
        self.pending.setdefault(preset, {}).update(days)
        for day in days:
            previous = unconfirmed.get(day) if unconfirmed is not None else None
            self._intents[preset, day] = (request, restore, previous)
        self._save()

    async def async_flush(self) -> None:
        """Finish this keeper's delayed save before replacing the config entry."""
        if self._changed:
            await self._store.async_save(self._data())
            self._changed = False

    async def async_remove(self) -> None:
        """Cancel this keeper's own writer before deleting its backup."""
        await self._store.async_remove()
        ir.async_delete_issue(self._hass, DOMAIN, pending_issue_id(self._entry_id))

    def _save(self) -> None:
        self._changed = True
        self._store.async_delay_save(self._data, SAVE_DELAY_S)
        self._update_issue()

    def _data(self) -> dict[str, Any]:
        intents: dict[str, dict[str, list[Any]]] = {}
        for (preset, day), (request, restore, previous) in self._intents.items():
            saved: list[Any] = [request, restore]
            if previous is not None:
                saved.append(
                    None if previous.before is None else day_to_json(previous.before)
                )
            intents.setdefault(preset, {})[str(day)] = saved
        return {
            "backup": {
                preset: [None if day is None else day_to_json(day) for day in week]
                for preset, week in self.backup.items()
            },
            "pending": {
                preset: {
                    str(day): day_to_json(periods) for day, periods in days.items()
                }
                for preset, days in self.pending.items()
            },
        } | ({"pending_intents": intents} if intents else {})

    def _update_issue(self) -> None:
        """Show a waiting change as a repair until the heater has it."""
        issue_id = pending_issue_id(self._entry_id)
        if not self.pending:
            ir.async_delete_issue(self._hass, DOMAIN, issue_id)
            return
        ir.async_create_issue(
            self._hass,
            DOMAIN,
            issue_id,
            is_fixable=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key="schedule_pending",
            translation_placeholders={"name": self._name},
        )
