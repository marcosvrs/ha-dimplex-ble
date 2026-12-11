"""The schedule backup and the waiting changes, kept on disk per heater."""

from __future__ import annotations

from datetime import time, timedelta

import pytest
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
            "backup": {"user_timer": [[["06:05", "08:00", 21]], *([None] * 6)]},
            "pending": {"home_all_day": {"3": [["17:30", "22:45", 19]]}},
        },
    }
    kept = keeper(hass)
    await kept.async_load()

    assert kept.backup == {"user_timer": [EARLY, *([None] * 6)]}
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


@pytest.mark.parametrize(
    ("preset", "week"),
    [
        ("user_timer", [*WEEK[:6], None]),
        ("user_timer", WEEK[:6]),
        ("unknown", WEEK),
    ],
)
async def test_an_invalid_or_partial_read_seeds_nothing(
    hass, hass_storage, preset, week
) -> None:
    kept = keeper(hass)
    kept.note_read(preset, week)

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


async def test_corrupt_backup_days_are_unknown_without_discarding_siblings(
    hass, hass_storage
) -> None:
    damaged = [day_to_json(EARLY) for _ in range(7)]
    damaged[2] = [["bad", "08:00", 21]]
    damaged[3] = [["08:00", "06:05", 21]]
    damaged[4] = [["06:05", "08:00", 21.55]]
    damaged[5] = [["06:05", "08:00", 21], ["07:00", "09:00", 23]]
    hass_storage[KEY] = {
        "version": 1,
        "key": KEY,
        "data": {"backup": {"not_a_programme": damaged, "user_timer": damaged}},
    }

    kept = keeper(hass)
    await kept.async_load()

    assert kept.backup == {"user_timer": [EARLY, EARLY, None, None, None, None, EARLY]}


async def test_backup_requires_exact_week_length(hass, hass_storage) -> None:
    hass_storage[KEY] = {
        "version": 1,
        "key": KEY,
        "data": {"backup": {"user_timer": [day_to_json(EARLY)] * 6}},
    }

    kept = keeper(hass)
    await kept.async_load()

    assert kept.backup == {}


async def test_pending_rejects_bad_days_and_never_blindly_replays(
    hass, hass_storage
) -> None:
    hass_storage[KEY] = {
        "version": 1,
        "key": KEY,
        "data": {
            "pending": {
                "invalid": {"0": day_to_json(EARLY)},
                "user_timer": {
                    "7": day_to_json(LATE),
                    "bad": day_to_json(LATE),
                    "1": [["06:00", "08:00", 21.5]],
                    "2": [["06:00", "08:00", 256]],
                    "0": day_to_json(EARLY),
                    "5": day_to_json(LATE),
                    "6": day_to_json(EARLY),
                },
            },
            "pending_intents": {"user_timer": {"0": ["unfinished"]}},
        },
    }

    kept = keeper(hass)
    await kept.async_load()

    batches = kept.pending_batches()
    assert len(batches) == 1
    assert batches[0].changes == {"user_timer": {0: EARLY, 5: LATE, 6: EARLY}}
    assert batches[0].restore is True
    assert all(
        batches[0].unconfirmed["user_timer", day].before is None for day in (0, 5, 6)
    )


async def test_valid_partial_backup_and_fractional_observation_are_kept(
    hass, hass_storage
) -> None:
    observed = [["06:00", "08:00", 21.5]]
    hass_storage[KEY] = {
        "version": 1,
        "key": KEY,
        "data": {
            "backup": {"user_timer": [observed, None, *([day_to_json(LATE)] * 5)]}
        },
    }

    kept = keeper(hass)
    await kept.async_load()

    assert kept.backup["user_timer"][0][0].temperature_c == 21.5
    assert kept.backup["user_timer"][1] is None
    assert kept.backup["user_timer"][2:] == [LATE] * 5


@pytest.mark.parametrize(
    "malformed",
    [
        ["T0605", "08:00", 21],
        ["06:05", "T0800", 21],
        ["06:05:01", "08:00", 21],
        ["06:05", "08:00:01", 21],
        ["06:05+01:00", "08:00", 21],
        ["06:05", "08:00+01:00", 21],
        [{"hour": 6}, "08:00", 21],
        ["06:05", {"hour": 8}, 21],
        ["06:05", "08:00", True],
        ["06:05", "08:00", 0],
        ["06:05", "06:05", 21],
    ],
)
async def test_storage_quarantines_each_invalid_period_without_losing_adjacent_days(
    hass, hass_storage, malformed
) -> None:
    touch = SchedulePeriod(time(8), time(9), 1)
    hass_storage[KEY] = {
        "version": 1,
        "key": KEY,
        "data": {
            "backup": {
                "user_timer": [[malformed], day_to_json((touch, *EARLY)), *([None] * 5)]
            }
        },
    }
    kept = keeper(hass)
    await kept.async_load()

    assert kept.backup["user_timer"][:2] == [None, (*EARLY, touch)]


@pytest.mark.parametrize("intents", [[1], {"user_timer": [1]}])
async def test_non_object_intents_do_not_authorize_replay(hass, hass_storage, intents):
    hass_storage[KEY] = {
        "version": 1,
        "key": KEY,
        "data": {
            "pending": {"user_timer": {"0": day_to_json(EARLY)}},
            "pending_intents": intents,
        },
    }
    kept = keeper(hass)
    await kept.async_load()

    batch = kept.pending_batches()[0]
    assert batch.changes == {"user_timer": {0: EARLY}}
    assert batch.restore and batch.unconfirmed["user_timer", 0].before is None


async def test_non_object_storage_has_no_restorable_days(hass, hass_storage):
    hass_storage[KEY] = {"version": 1, "key": KEY, "data": [1]}
    kept = keeper(hass)
    await kept.async_load()

    assert kept.backup == {}
    assert kept.pending_batches() == []


async def test_pending_intent_with_corrupt_prior_day_is_not_replayed_blindly(
    hass, hass_storage
) -> None:
    hass_storage[KEY] = {
        "version": 1,
        "key": KEY,
        "data": {
            "pending": {"user_timer": {"0": day_to_json(EARLY)}},
            "pending_intents": {
                "user_timer": {"0": ["request", False, [["bad", "08:00", 21]]]}
            },
        },
    }

    kept = keeper(hass)
    await kept.async_load()

    batch = kept.pending_batches()[0]
    assert batch.restore is True
    assert batch.unconfirmed[("user_timer", 0)].before is None


async def test_pending_intents_with_empty_request_ids_are_confirmation_only(
    hass, hass_storage
) -> None:
    prior = day_to_json(LATE)
    hass_storage[KEY] = {
        "version": 1,
        "key": KEY,
        "data": {
            "pending": {
                "user_timer": {
                    "0": day_to_json(EARLY),
                    "1": day_to_json(EARLY),
                }
            },
            "pending_intents": {
                "user_timer": {
                    "0": ["", False, prior],
                    "1": [" \t\n ", False, prior],
                }
            },
        },
    }

    kept = keeper(hass)
    await kept.async_load()

    batch = kept.pending_batches()[0]
    for day in (0, 1):
        assert batch.restore is True
        assert batch.unconfirmed[("user_timer", day)].before is None


async def test_observed_temperature_bounds_and_canonical_pending_indexes(
    hass, hass_storage
) -> None:
    week = [None] * 7
    week[0] = [["06:00", "07:00", 255.9]]
    week[1] = [["06:00", "07:00", 256]]
    week[2] = [["06:00", "07:00", 10**10000]]
    hass_storage[KEY] = {
        "version": 1,
        "key": KEY,
        "data": {
            "backup": {"user_timer": week},
            "pending": {
                "user_timer": {
                    "0": day_to_json(EARLY),
                    "01": day_to_json(LATE),
                    "６": day_to_json(LATE),
                }
            },
        },
    }

    kept = keeper(hass)
    await kept.async_load()

    assert kept.backup["user_timer"][0][0].temperature_c == 255.9
    assert kept.backup["user_timer"][1:3] == [None, None]
    assert kept.pending == {"user_timer": {0: EARLY}}
