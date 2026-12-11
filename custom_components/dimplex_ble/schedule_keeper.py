"""Keep a heater's timer programmes safe: a backup copy and changes not yet saved.

The heater can forget its schedules after a power cut. Keep the last known
week for restoring, and keep edits the heater has not yet confirmed across a
Home Assistant restart.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import time
from itertools import pairwise
from typing import Any
from uuid import uuid4

from homeassistant.core import HomeAssistant
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.storage import Store

from .const import DOMAIN
from .protocol import (
    SCHEDULE_DAYS,
    SCHEDULE_PERIODS,
    SCHEDULE_PROGRAMMES,
    SchedulePeriod,
    UnconfirmedSchedule,
)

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
    """Encode one day as ``[[\"06:30\", \"08:00\", 21], ...]``."""
    return [[f"{p.start:%H:%M}", f"{p.end:%H:%M}", p.temperature_c] for p in periods]


def _day_from_json(raw: object, *, writable: bool = False) -> Day:
    """Decode a day representable by the schedule byte codec."""
    if not isinstance(raw, list) or len(raw) > SCHEDULE_PERIODS:
        raise ValueError
    periods: list[SchedulePeriod] = []
    for slot in raw:
        if not isinstance(slot, list) or len(slot) != 3:
            raise ValueError
        start_raw, end_raw, temperature = slot
        if (
            not isinstance(start_raw, str)
            or not isinstance(end_raw, str)
            or type(temperature) not in (int, float)
            or not 0 < temperature <= (255 if writable else 255.9)
        ):
            raise ValueError
        start = time.fromisoformat(start_raw)
        end = time.fromisoformat(end_raw)
        if (
            start.tzinfo is not None
            or end.tzinfo is not None
            or start.isoformat(timespec="minutes") != start_raw
            or end.isoformat(timespec="minutes") != end_raw
            or start >= end
        ):
            raise ValueError
        scaled = temperature * (1 if writable else 10)
        if scaled != int(scaled):
            raise ValueError
        periods.append(SchedulePeriod(start, end, temperature))
    periods.sort(key=lambda period: period.start)
    if any(current.start < previous.end for previous, current in pairwise(periods)):
        raise ValueError
    return tuple(periods)


def _intent_from_json(value: object, preset: str) -> PendingIntent:
    """Decode persisted confirmation metadata, rejecting incomplete values."""
    # Older queues could have been written before a disconnect. With no
    # pre-write day on record they may be confirmed, but must never be retried.
    fallback = (f"legacy:{preset}", True, UnconfirmedSchedule(None))
    if not isinstance(value, list) or not 2 <= len(value) <= 3:
        return fallback
    request, restore, *previous = value
    if (
        not isinstance(request, str)
        or not request.strip()
        or not isinstance(restore, bool)
    ):
        return fallback
    if not previous:
        return (request, restore, None)
    if previous[0] is None:
        return (request, restore, UnconfirmedSchedule(None))
    try:
        before = _day_from_json(previous[0])
    except ValueError:
        return fallback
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
        self.backup: dict[str, list[Day | None]] = {}
        self.pending: ScheduleChanges = {}
        self._intents: dict[DayKey, PendingIntent] = {}
        self._changed = False

    async def async_load(self) -> None:
        """Load the backup and pending changes saved before a restart."""
        data = await self._store.async_load()
        if not isinstance(data, dict):
            data = {}
        self.backup = {}
        raw_backup = data.get("backup")
        if isinstance(raw_backup, dict):
            for preset, week in raw_backup.items():
                if (
                    preset not in SCHEDULE_PROGRAMMES
                    or not isinstance(week, list)
                    or len(week) != SCHEDULE_DAYS
                ):
                    continue
                decoded: list[Day | None] = []
                for raw_day in week:
                    if raw_day is None:
                        decoded.append(None)
                    else:
                        try:
                            decoded.append(_day_from_json(raw_day))
                        except ValueError:
                            decoded.append(None)
                self.backup[preset] = decoded

        self.pending = {}
        self._intents = {}
        raw_pending = data.get("pending")
        raw_intents = data.get("pending_intents")
        if isinstance(raw_pending, dict):
            for preset, days in raw_pending.items():
                if preset not in SCHEDULE_PROGRAMMES or not isinstance(days, dict):
                    continue
                for raw_index, raw_periods in days.items():
                    if raw_index not in ("0", "1", "2", "3", "4", "5", "6"):
                        continue
                    index = int(raw_index)
                    try:
                        periods = _day_from_json(raw_periods, writable=True)
                    except ValueError:
                        continue
                    self.pending.setdefault(preset, {})[index] = periods
                    saved = (
                        raw_intents.get(preset)
                        if isinstance(raw_intents, dict)
                        else None
                    )
                    value = saved.get(raw_index) if isinstance(saved, dict) else None
                    intent = _intent_from_json(value, preset)
                    self._intents[preset, index] = intent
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
        """Seed unknown backup days only from a complete, correctly sized week."""
        if (
            preset not in SCHEDULE_PROGRAMMES
            or len(week) != SCHEDULE_DAYS
            or any(periods is None for periods in week)
        ):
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
