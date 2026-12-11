"""The schedule backup and the waiting changes, kept on disk per heater."""

from __future__ import annotations

from datetime import time, timedelta

from homeassistant.const import EVENT_HOMEASSISTANT_FINAL_WRITE
from homeassistant.helpers import issue_registry as ir
from homeassistant.util import dt as dt_util
from pytest_homeassistant.common import (
    async_fire_time_changed_exact,
)

from custom_components.dimplex_ble.const import DOMAIN
from custom_components.dimplex_ble.protocol import SchedulePeriod
from custom_components.dimplex_ble.schedule_keeper import (
    ScheduleKeeper,
    day_to_json,
    pending_issue_id,
)

ENTRY = "entry1"
KEY = f"{DOMAIN}.{ENTRY}.schedules"
EARLY = (SchedulePeriod(time(6, 5), time(8), 21),)
LATE = (SchedulePeriod(time(17, 30), time(22, 45), 19),)
WEEK = [EARLY] * 7


def keeper(hass) -> ScheduleKeeper:
    return ScheduleKeeper(hass, ENTRY, "Hall heater")


def issue(hass):
    return ir.async_get(hass).async_get_issue(DOMAIN, f"schedule_pending_{ENTRY}")


async def saved(hass, hass_storage) -> dict | None:
    """What is on disk once the pending save is flushed (as at shutdown)."""
    hass.bus.async_fire(EVENT_HOMEASSISTANT_FINAL_WRITE)
    await hass.async_block_till_done()
    stored = hass_storage.get(KEY)
    return None if stored is None else stored["data"]


def test_the_pending_issue_is_named_after_the_entry() -> None:
    assert pending_issue_id("abc") == "schedule_pending_abc"


def test_a_day_is_stored_as_hours_minutes_and_degrees() -> None:
    assert day_to_json(EARLY + LATE) == [["06:05", "08:00", 21], ["17:30", "22:45", 19]]


async def test_nothing_on_disk_loads_empty(hass) -> None:
    kept = keeper(hass)
    await kept.async_load()

    assert kept.backup == {}
    assert kept.pending == {}
    assert issue(hass) is None


async def test_flushing_an_unchanged_keeper_does_not_create_storage(
    hass, hass_storage
) -> None:
    kept = keeper(hass)
    await kept.async_load()

    await kept.async_flush()

    assert KEY not in hass_storage


async def test_an_old_flushed_keeper_cannot_overwrite_a_newer_backup(
    hass, hass_storage
) -> None:
    first = keeper(hass)
    first.note_saved("user_timer", 0, EARLY)
    await first.async_flush()
    successor = keeper(hass)
    await successor.async_load()
    successor.note_saved("user_timer", 0, LATE)
    await successor.async_flush()

    await first.async_flush()

    assert hass_storage[KEY]["data"]["backup"]["user_timer"][0] == day_to_json(LATE)


async def test_legacy_requests_stay_separate_by_programme(hass, hass_storage) -> None:
    hass_storage[KEY] = {
        "version": 1,
        "key": KEY,
        "data": {
            "pending": {
                "user_timer": {"0": day_to_json(EARLY)},
                "home_all_day": {"0": day_to_json(LATE)},
            },
        },
    }
    kept = keeper(hass)
    await kept.async_load()

    assert [batch.changes for batch in kept.pending_batches()] == [
        {"user_timer": {0: EARLY}},
        {"home_all_day": {0: LATE}},
    ]


async def test_a_waiting_change_loads_with_its_repair(hass, hass_storage) -> None:
    hass_storage[KEY] = {
        "version": 1,
        "key": KEY,
        "data": {
            "backup": {"user_timer": [[["06:05", "08:00", 21]], None]},
            "pending": {"home_all_day": {"3": [["17:30", "22:45", 19]]}},
        },
    }
    kept = keeper(hass)
    await kept.async_load()

    assert kept.backup == {"user_timer": [EARLY, None]}
    assert kept.pending == {"home_all_day": {3: LATE}}
    repair = issue(hass)
    assert repair is not None
    assert repair.is_fixable is False
    assert repair.severity is ir.IssueSeverity.WARNING
    assert repair.translation_key == "schedule_pending"
    assert repair.translation_placeholders == {"name": "Hall heater"}


async def test_queued_days_are_saved_and_shown_until_saved(hass, hass_storage) -> None:
    kept = keeper(hass)
    kept.queue("user_timer", {0: EARLY, 2: EARLY})

    assert issue(hass) is not None
    async_fire_time_changed_exact(hass, dt_util.utcnow() + timedelta(seconds=0.5))
    await hass.async_block_till_done()
    assert hass_storage.get(KEY) is None  # written only after the save delay
    async_fire_time_changed_exact(hass, dt_util.utcnow() + timedelta(seconds=1))
    await hass.async_block_till_done()
    data = hass_storage[KEY]["data"]
    assert data["backup"] == {}
    assert data["pending"] == {
        "user_timer": {"0": [["06:05", "08:00", 21]], "2": day_to_json(EARLY)}
    }
    assert hass_storage[KEY]["version"] == 1

    kept.queue("user_timer", {2: LATE})  # a newer change of the same day wins
    assert kept.pending == {"user_timer": {0: EARLY, 2: LATE}}
    assert (await saved(hass, hass_storage))["pending"]["user_timer"]["2"] == (
        day_to_json(LATE)
    )

    kept.note_saved("user_timer", 0, EARLY)
    assert kept.pending == {"user_timer": {2: LATE}}
    assert issue(hass) is not None
    kept.note_saved("user_timer", 2, LATE)
    assert kept.pending == {}
    assert issue(hass) is None
    assert kept.backup == {"user_timer": [EARLY, None, LATE, None, None, None, None]}
    assert await saved(hass, hass_storage) == {
        "backup": {
            "user_timer": [
                day_to_json(EARLY),
                None,
                day_to_json(LATE),
                None,
                None,
                None,
                None,
            ]
        },
        "pending": {},
    }


async def test_a_saved_day_that_was_not_waiting_is_still_backed_up(
    hass, hass_storage
) -> None:
    kept = keeper(hass)
    kept.queue("home_all_day", {1: EARLY})
    await saved(hass, hass_storage)

    kept.note_saved("user_timer", 6, LATE)

    assert kept.pending == {"home_all_day": {1: EARLY}}
    assert (await saved(hass, hass_storage))["backup"]["user_timer"][6] == (
        day_to_json(LATE)
    )


async def test_a_complete_read_seeds_only_unknown_days(hass, hass_storage) -> None:
    kept = keeper(hass)
    kept.note_saved("user_timer", 3, LATE)
    await saved(hass, hass_storage)
    hass_storage.pop(KEY)

    kept.note_read("user_timer", WEEK)

    assert kept.backup["user_timer"] == [EARLY, EARLY, EARLY, LATE, EARLY, EARLY, EARLY]
    assert (await saved(hass, hass_storage))["backup"]["user_timer"][0] == (
        day_to_json(EARLY)
    )


async def test_a_read_that_adds_nothing_is_not_saved(hass, hass_storage) -> None:
    kept = keeper(hass)
    kept.note_read("user_timer", WEEK)
    await saved(hass, hass_storage)
    hass_storage.pop(KEY)

    kept.note_read("user_timer", [LATE] * 7)

    assert kept.backup["user_timer"] == WEEK
    assert await saved(hass, hass_storage) is None


async def test_a_partial_read_seeds_nothing(hass, hass_storage) -> None:
    kept = keeper(hass)

    kept.note_read("user_timer", [*WEEK[:6], None])

    assert kept.backup == {}
    assert await saved(hass, hass_storage) is None


async def test_a_refused_day_is_dropped(hass, hass_storage) -> None:
    kept = keeper(hass)
    kept.queue("user_timer", {0: EARLY, 1: EARLY})
    await saved(hass, hass_storage)
    hass_storage.pop(KEY)

    kept.drop("user_timer", 5)  # not waiting: nothing to save
    kept.drop("out_all_day", 0)
    assert await saved(hass, hass_storage) is None

    kept.drop("user_timer", 0)
    assert kept.pending == {"user_timer": {1: EARLY}}
    assert issue(hass) is not None
    assert (await saved(hass, hass_storage))["pending"] == {
        "user_timer": {"1": day_to_json(EARLY)}
    }

    kept.drop("user_timer", 1)
    assert kept.pending == {}
    assert issue(hass) is None
    assert (await saved(hass, hass_storage))["pending"] == {}
