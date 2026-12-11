"""Calendars of the heater's timer programmes (User Timer, ...)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta, tzinfo

from homeassistant.components.calendar import CalendarEntity, CalendarEvent
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.util import dt as dt_util

from .coordinator import DimplexConfigEntry
from .entity import DimplexEntity
from .protocol import PRESET_HOME_ALL_DAY, PRESET_OUT_ALL_DAY, PRESET_USER_TIMER

PARALLEL_UPDATES = 0
# How far ahead the "next period" state looks (one week covers every day).
LOOKAHEAD = timedelta(days=8)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: DimplexConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up one calendar per timer programme."""
    del hass
    async_add_entities(
        cls(entry.runtime_data)
        for cls in (UserTimerCalendar, HomeAllDayCalendar, OutAllDayCalendar)
    )


class DimplexScheduleCalendar(DimplexEntity, CalendarEntity):
    """The heating periods of one timer programme, as stored on the heater.

    Not editable as events: programmes change on the heater, in the Dimplex
    app, or with the set_schedule action.
    Times are the heater's local times, shown in Home Assistant's time zone.
    """

    # Only the climate entity belongs on dashboards by default.
    _attr_entity_category = EntityCategory.CONFIG

    # The timer programme (a key of SCHEDULE_PROGRAMMES) this calendar shows.
    _preset: str

    @property
    def available(self) -> bool:
        """Available once at least one day of the programme was read."""
        week = self.coordinator.timers.weeks.get(self._preset)
        return (
            super().available
            and week is not None
            and any(day is not None for day in week)
        )

    @property
    def event(self) -> CalendarEvent | None:
        """Return the current or next heating period."""
        now = dt_util.now()
        upcoming = self._events(now, now + LOOKAHEAD)
        return upcoming[0] if upcoming else None

    async def async_get_events(
        self, hass: HomeAssistant, start_date: datetime, end_date: datetime
    ) -> list[CalendarEvent]:
        """Return the heating periods that overlap the requested window."""
        del hass
        return self._events(start_date, end_date)

    def _events(self, start: datetime, end: datetime) -> list[CalendarEvent]:
        """Project wall-clock periods conservatively across local-time transitions.

        Ambiguous endpoints use fold=0 (the earlier instant). A nonexistent
        endpoint is clipped to the transition boundary: gap-only intervals
        collapse and are omitted, while intervals crossing the gap retain only
        their representable portion. These display rules say nothing about the
        heater's physical handling of DST.
        """
        week = self.coordinator.timers.weeks.get(self._preset) or []
        start_utc = dt_util.as_utc(start)
        end_utc = dt_util.as_utc(end)
        if not week or start_utc >= end_utc:
            return []
        zone = dt_util.get_default_time_zone()
        scheduled_events: list[tuple[datetime, CalendarEvent]] = []
        day = start_utc.astimezone(zone).date()
        last = end_utc.astimezone(zone).date()
        while day <= last:
            for period in week[day.weekday()] or ():
                begins = self._resolve_wall_time(
                    datetime.combine(day, period.start), zone
                )
                ends = self._resolve_wall_time(datetime.combine(day, period.end), zone)
                begins_utc = dt_util.as_utc(begins)
                ends_utc = dt_util.as_utc(ends)
                if (
                    begins_utc < ends_utc
                    and begins_utc < end_utc
                    and ends_utc > start_utc
                ):
                    scheduled_events.append(
                        (
                            begins_utc,
                            CalendarEvent(
                                start=begins,
                                end=ends,
                                summary=f"{period.temperature_c:g} °C until "
                                f"{ends:%H:%M}",
                            ),
                        )
                    )
            day += timedelta(days=1)
        scheduled_events.sort(key=lambda item: item[0])
        return [event for _, event in scheduled_events]

    @staticmethod
    def _resolve_wall_time(wall: datetime, zone: tzinfo) -> datetime:
        """Resolve with fold=0; clip nonexistent times to the gap boundary."""
        candidate = wall.replace(tzinfo=zone, fold=0)
        roundtrip = candidate.astimezone(UTC).astimezone(zone)
        if roundtrip.replace(tzinfo=None) == wall:
            return candidate
        # A nonexistent wall time mapped by fold=0 round-trips forward. Clip
        # to its earliest representable wall time rather than shifting by gap.

        # Binary-search the forward round-trip interval to the first extant time.
        low, high = wall, roundtrip.replace(tzinfo=None)
        while (high - low) > timedelta(microseconds=1):
            middle = low + (high - low) / 2
            probe = middle.replace(tzinfo=zone, fold=0)
            actual = probe.astimezone(UTC).astimezone(zone)
            if actual.replace(tzinfo=None) == middle:
                high = middle
            else:
                low = middle
        return high.replace(tzinfo=zone, fold=0)


class UserTimerCalendar(DimplexScheduleCalendar):
    """User Timer programme (the only one enabled by default: 3 calendars per
    heater crowd the calendar view)."""

    _preset = PRESET_USER_TIMER
    _unique_suffix = _attr_translation_key = "schedule_user_timer"


class HomeAllDayCalendar(DimplexScheduleCalendar):
    """Home All Day programme."""

    _preset = PRESET_HOME_ALL_DAY
    _unique_suffix = _attr_translation_key = "schedule_home_all_day"
    _attr_entity_registry_enabled_default = False


class OutAllDayCalendar(DimplexScheduleCalendar):
    """Out All Day programme."""

    _preset = PRESET_OUT_ALL_DAY
    _unique_suffix = _attr_translation_key = "schedule_out_all_day"
    _attr_entity_registry_enabled_default = False
