"""Enforce mutation score while excluding only confirmed equivalent mutants."""

import json
import re
import subprocess
import sys
from pathlib import Path

THRESHOLD = 99.0
STATS_PATH = Path("mutants/mutmut-cicd-stats.json")

EQUIVALENT_MUTANTS = frozenset(
    {
        # A flag set to None instead of False is only ever tested for truth.
        "custom_components.dimplex_ble.config_flow.xǁDimplexBleConfigFlowǁ__init____mutmut_1",
        "custom_components.dimplex_ble.config_flow.xǁDimplexBleConfigFlowǁ__init____mutmut_2",
        "custom_components.dimplex_ble.config_flow.xǁDimplexBleConfigFlowǁ__init____mutmut_6",
        "custom_components.dimplex_ble.config_flow.xǁDimplexBleConfigFlowǁ__init____mutmut_8",
        "custom_components.dimplex_ble.config_flow.xǁDimplexBleConfigFlowǁ__init____mutmut_10",
        "custom_components.dimplex_ble.config_flow.xǁDimplexBleConfigFlowǁ__init____mutmut_11",
        "custom_components.dimplex_ble.config_flow.xǁDimplexBleConfigFlowǁasync_step_heater__mutmut_9",
        "custom_components.dimplex_ble.config_flow.x__settings_schema__mutmut_32",
        "custom_components.dimplex_ble.coordinator.xǁDimplexCoordinatorǁ_apply_settings__mutmut_1",
        "custom_components.dimplex_ble.schedules.xǁTimerProgrammesǁ__init____mutmut_16",
        "custom_components.dimplex_ble.schedules.xǁTimerProgrammesǁ__init____mutmut_21",
        "custom_components.dimplex_ble.schedules.xǁTimerProgrammesǁ_async_apply_pending__mutmut_20",
        "custom_components.dimplex_ble.schedules.xǁTimerProgrammesǁ_reconcile__mutmut_2",
        "custom_components.dimplex_ble.schedule_keeper.xǁScheduleKeeperǁ__init____mutmut_14",
        "custom_components.dimplex_ble.schedule_keeper.xǁScheduleKeeperǁasync_flush__mutmut_2",
        "custom_components.dimplex_ble.schedule_keeper.xǁScheduleKeeperǁnote_read__mutmut_13",
        "custom_components.dimplex_ble.firmware.xǁDimplexAccountǁ__init____mutmut_5",
        "custom_components.dimplex_ble.link.x__await_to_end__mutmut_1",
        "custom_components.dimplex_ble.link.x__together__mutmut_1",
        "custom_components.dimplex_ble.link.xǁHeaterLinkǁ__init____mutmut_18",
        "custom_components.dimplex_ble.link.xǁHeaterLinkǁ__init____mutmut_22",
        "custom_components.dimplex_ble.link.xǁHeaterLinkǁ_release_responder__mutmut_1",
        # A cleared context cannot match a HA-generated nonempty context ID:
        # the empty-string mutants and None both disarm the Auto replay guard.
        "custom_components.dimplex_ble.climate.xǁDimplexClimateǁasync_set_hvac_mode__mutmut_9",
        "custom_components.dimplex_ble.climate.xǁDimplexClimateǁasync_set_preset_mode__mutmut_4",
        "custom_components.dimplex_ble.climate.xǁDimplexClimateǁasync_set_temperature__mutmut_6",
        # Replay has no work after its loop; return and break both exit the
        # lock and execute the same finally block.
        "custom_components.dimplex_ble.schedules.xǁTimerProgrammesǁ_async_apply_pending__mutmut_1",
        "custom_components.dimplex_ble.schedules.xǁTimerProgrammesǁ_async_apply_pending__mutmut_4",
        # A fresh poll sets the recovery flag and the polled Advance sample
        # before the refresh hook reads either. The visible Advance sample is
        # set by that hook, or an accepted Advance write.
        "custom_components.dimplex_ble.coordinator.xǁDimplexCoordinatorǁ__init____mutmut_35",
        "custom_components.dimplex_ble.coordinator.xǁDimplexCoordinatorǁ__init____mutmut_36",
        "custom_components.dimplex_ble.coordinator.xǁDimplexCoordinatorǁ__init____mutmut_37",
        "custom_components.dimplex_ble.coordinator.xǁDimplexCoordinatorǁ__init____mutmut_38",
        # A counter only ever compared for a change: its start value and its
        # step do not matter.
        "custom_components.dimplex_ble.coordinator.xǁDimplexCoordinatorǁ__init____mutmut_41",
        "custom_components.dimplex_ble.coordinator.xǁDimplexCoordinatorǁ_new_mode_targets_epoch__mutmut_2",
        "custom_components.dimplex_ble.coordinator.xǁDimplexCoordinatorǁ_new_mode_targets_epoch__mutmut_3",
        "custom_components.dimplex_ble.schedules.xǁTimerProgrammesǁ__init____mutmut_20",
        "custom_components.dimplex_ble.schedules.xǁTimerProgrammesǁ_async_save__mutmut_7",
        "custom_components.dimplex_ble.schedules.xǁTimerProgrammesǁ_restart_cycle__mutmut_6",
        # A two-step generation advance is still monotonic; consumers only test equality.
        "custom_components.dimplex_ble.schedules.xǁTimerProgrammesǁasync_edit_day__mutmut_99",
        # Assist never asks for a restore; this parameter is only tested by truthiness.
        "custom_components.dimplex_ble.schedules.xǁTimerProgrammesǁasync_edit_day__mutmut_66",
        # The type cast returns the same object regardless of the annotation.
        "custom_components.dimplex_ble.llm.x__target__mutmut_10",
        # An initial value every path overwrites before reading it.
        # A first accepted poll sets stale days before the entry becomes usable.
        "custom_components.dimplex_ble.schedules.xǁTimerProgrammesǁ__init____mutmut_8",
        # Initial link state is replaced before the first use.
        "custom_components.dimplex_ble.link.xǁHeaterLinkǁ__init____mutmut_24",
        "custom_components.dimplex_ble.link.xǁHeaterLinkǁ__init____mutmut_12",
        "custom_components.dimplex_ble.link.xǁHeaterLinkǁ__init____mutmut_13",
        "custom_components.dimplex_ble.link.xǁHeaterLinkǁ__init____mutmut_14",
        "custom_components.dimplex_ble.link.xǁHeaterLinkǁ__init____mutmut_15",
        "custom_components.dimplex_ble.link.xǁHeaterLinkǁ__init____mutmut_19",
        # Valid non-overlapping periods cannot tie on UTC starts after
        # gap-only events are dropped.
        "custom_components.dimplex_ble.calendar.xǁDimplexScheduleCalendarǁ_events__mutmut_57",
        # Combined schedule times and arithmetic midpoints have fold=0.
        "custom_components.dimplex_ble.calendar.xǁDimplexScheduleCalendarǁ_resolve_wall_time__mutmut_5",
        "custom_components.dimplex_ble.calendar.xǁDimplexScheduleCalendarǁ_resolve_wall_time__mutmut_25",
        "custom_components.dimplex_ble.calendar.xǁDimplexScheduleCalendarǁ_resolve_wall_time__mutmut_36",
        # A different probe fold still detects the same nonexistent times;
        # a one-third search step still converges to the same gap boundary.
        "custom_components.dimplex_ble.calendar.xǁDimplexScheduleCalendarǁ_resolve_wall_time__mutmut_20",
        "custom_components.dimplex_ble.calendar.xǁDimplexScheduleCalendarǁ_resolve_wall_time__mutmut_26",
        # Inside a DST gap the intermediate host conversion preserves the
        # instant. At its unambiguous end, either fold gives the same instant.
        "custom_components.dimplex_ble.calendar.xǁDimplexScheduleCalendarǁ_resolve_wall_time__mutmut_29",
        "custom_components.dimplex_ble.calendar.xǁDimplexScheduleCalendarǁ_resolve_wall_time__mutmut_37",
        # HA fills a missing step_id with the running step, and a reauth form's name
        # with the entry title: the same values.
        "custom_components.dimplex_ble.config_flow.xǁDimplexBleConfigFlowǁasync_step_user__mutmut_3",
        "custom_components.dimplex_ble.config_flow.xǁDimplexBleConfigFlowǁasync_step_user__mutmut_5",
        "custom_components.dimplex_ble.config_flow.xǁDimplexBleConfigFlowǁasync_step_settings__mutmut_23",
        "custom_components.dimplex_ble.config_flow.xǁDimplexBleConfigFlowǁasync_step_settings__mutmut_27",
        "custom_components.dimplex_ble.config_flow.xǁDimplexBleConfigFlowǁasync_step_reconfigure__mutmut_8",
        "custom_components.dimplex_ble.config_flow.xǁDimplexBleConfigFlowǁasync_step_pin_ready__mutmut_1",
        "custom_components.dimplex_ble.config_flow.xǁDimplexBleConfigFlowǁ_show_pin_form__mutmut_1",
        "custom_components.dimplex_ble.config_flow.xǁDimplexBleConfigFlowǁ_show_pin_form__mutmut_5",
        "custom_components.dimplex_ble.config_flow.xǁDimplexOptionsFlowǁasync_step_init__mutmut_23",
        "custom_components.dimplex_ble.config_flow.xǁDimplexOptionsFlowǁasync_step_init__mutmut_27",
        "custom_components.dimplex_ble.config_flow.xǁDimplexBleConfigFlowǁasync_step_reauth__mutmut_8",
        "custom_components.dimplex_ble.config_flow.xǁDimplexBleConfigFlowǁasync_step_reauth__mutmut_11",
        # A dropped argument equal to the API default (connectable=True, step=1).
        "custom_components.dimplex_ble.config_flow.x__survey_proxies__mutmut_23",
        "custom_components.dimplex_ble.config_flow.x__settings_schema__mutmut_26",
        # The pairing step runs only after _start_pairing set what the assert
        # checks; a repeat progress screen keeps the first screen's waiter.
        "custom_components.dimplex_ble.config_flow.xǁDimplexBleConfigFlowǁasync_step_pairing__mutmut_2",
        "custom_components.dimplex_ble.config_flow.xǁDimplexBleConfigFlowǁasync_step_pairing__mutmut_3",
        "custom_components.dimplex_ble.config_flow.xǁDimplexBleConfigFlowǁasync_step_pairing__mutmut_8",
        # Free slots are only compared with <= 0, and the RSSI fallback only
        # orders proxies without a reading, which the signal class already
        # sorts together: the comparison gives the same result.
        "custom_components.dimplex_ble.config_flow.x__survey_proxies__mutmut_58",
        "custom_components.dimplex_ble.config_flow.xǁ_Candidateǁsort_key__mutmut_4",
        "custom_components.dimplex_ble.config_flow.xǁ_Candidateǁsort_key__mutmut_5",
        # The fallback is the lower bound itself, so excluding it returns the same.
        "custom_components.dimplex_ble.coordinator.xǁDimplexCoordinatorǁ_away_target__mutmut_8",
        # With PROXY_LINKS = 2 and a floor of one link, counting each other
        # device twice gives the same limit: max(1, 2 - k) == max(1, 2 - 2k).
        "custom_components.dimplex_ble.link.xǁ_ProxyLinksǁ_limit__mutmut_18",
        # Both sequences come from SNAPSHOT_FIELDS, so zip's strict check never fires.
        "custom_components.dimplex_ble.link.x__read_snapshot__mutmut_32",
        "custom_components.dimplex_ble.link.x__read_snapshot__mutmut_35",
        "custom_components.dimplex_ble.link.x__read_snapshot__mutmut_36",
        # Codec names ignore case: "ASCII" decodes as "ascii".
        "custom_components.dimplex_ble.ota.x_enter_frame__mutmut_8",
        "custom_components.dimplex_ble.protocol.x_parse_snapshot__mutmut_13",
        "custom_components.dimplex_ble.protocol.x_parse_snapshot__mutmut_30",
        # Whole-minute clocks: an offset is a multiple of 60 s, and a float error of
        # exactly 1e-6 tenths can't come from a 0.1 degC step.
        "custom_components.dimplex_ble.link.xǁHeaterLinkǁ_check_clock__mutmut_34",
        "custom_components.dimplex_ble.protocol.x_encode_temperature_offset__mutmut_20",
        # Firmware file names: every changed default fails the EP#### pattern the
        # same way, and split's limit doesn't change its first part.
        "custom_components.dimplex_ble.ota.x_load_release__mutmut_29",
        "custom_components.dimplex_ble.ota.x_load_release__mutmut_31",
        "custom_components.dimplex_ble.ota.x_load_release__mutmut_34",
        "custom_components.dimplex_ble.ota.x_load_release__mutmut_66",
        "custom_components.dimplex_ble.ota.x_load_release__mutmut_69",
        # Nothing to show: None and {} both show no Setback record.
        "custom_components.dimplex_ble.coordinator.xǁDimplexCoordinatorǁ_async_write_setback__mutmut_24",
        # A base64 SHA-256 digest never ends in X, so stripping "XX=XX" strips "=".
        "custom_components.dimplex_ble.cloud.x__pkce__mutmut_9",
        # end == start is the empty-slot filler, skipped before this check.
        "custom_components.dimplex_ble.protocol.x_parse_schedule_day__mutmut_40",
        # None and False both skip the clock check during metadata, capture,
        # and Away. Before reading Boost, both values mean no stop required.
        "custom_components.dimplex_ble.link.xǁHeaterLinkǁasync_gatt_services__mutmut_2",
        "custom_components.dimplex_ble.link.xǁHeaterLinkǁasync_capture_protocol__mutmut_7",
        "custom_components.dimplex_ble.link.xǁHeaterLinkǁasync_start_away__mutmut_2",
        "custom_components.dimplex_ble.link.xǁHeaterLinkǁasync_start_away__mutmut_30",
        # Away's stop-attempt flag is only tested for truth before the callback.
        "custom_components.dimplex_ble.coordinator.xǁDimplexCoordinatorǁasync_set_away_mode__mutmut_53",
        # The admitted whole-degree setpoints are positive. Their differences
        # from nearby floats are multiples of at least 2**-53, unlike 1e-12.
        "custom_components.dimplex_ble.coordinator.x_whole_degrees__mutmut_10",
        # Advance ignores the sample while off or while a write is pending;
        # an accepted enable supplies its own sample.
        "custom_components.dimplex_ble.coordinator.xǁDimplexCoordinatorǁ_async_update_data__mutmut_77",
        # At zero elapsed, adding zero watts-hours leaves the estimate unchanged.
        "custom_components.dimplex_ble.sensor.xǁDimplexEstimatedEnergySensorǁ_advance__mutmut_11",
        # A never-loaded entry builds a keeper solely to delete its Store
        # and repair. Neither deletion reads the heater's display name.
        "custom_components.dimplex_ble.x_async_remove_entry__mutmut_21",
        # A private hass.data key every read and write share.
        "custom_components.dimplex_ble.responder.x_async_force_disconnect__mutmut_27",
    }
)
_SURVIVED_MUTANT_PATTERN = re.compile(r"^[ \t]*(\S+): survived$", re.MULTILINE)
_UNCHECKED_MUTANT_PATTERN = re.compile(r"^[ \t]*(\S+): not checked$", re.MULTILINE)


def parse_surviving_mutants(output: str) -> set[str]:
    """Extract surviving mutant IDs from mutmut's results output."""
    return set(_SURVIVED_MUTANT_PATTERN.findall(output))


def parse_unchecked_mutants(output: str) -> set[str]:
    """Extract the IDs of generated mutants that have no result."""
    return set(_UNCHECKED_MUTANT_PATTERN.findall(output))


def calculate_mutation_score(
    stats: dict[str, int], surviving_mutants: set[str]
) -> tuple[int, float]:
    """Return score denominator and percentage, excluding known equivalents."""
    if stats["survived"] != len(surviving_mutants):
        raise ValueError("Mutmut survivor count does not match its results")

    # Every mutant needs a test verdict: killed, timed out or survived. Any
    # other outcome (no tests, skipped, type check, suspicious, segfault, not
    # checked, a status a later mutmut adds) fails, whatever the percentage.
    verdicts = stats["killed"] + stats["timeout"] + stats["survived"]
    if verdicts != stats["total"]:
        others = {
            status: count
            for status, count in stats.items()
            if status not in ("total", "killed", "timeout", "survived") and count
        }
        raise ValueError(
            f"{stats['total'] - verdicts} mutants have no test verdict: "
            + ", ".join(f"{status}={count}" for status, count in others.items())
        )

    unexpected = surviving_mutants - EQUIVALENT_MUTANTS
    if unexpected:
        raise ValueError(
            f"Unexpected surviving mutants: {', '.join(sorted(unexpected))}"
        )

    denominator = stats["total"] - len(surviving_mutants)
    if denominator <= 0:
        raise ValueError("Mutation score unavailable: no scored mutants")
    # A mutant that makes the tests hang was caught, as mutmut counts it.
    caught = stats["killed"] + stats["timeout"]
    return denominator, 100 * caught / denominator


def main() -> int:
    """Export and enforce mutmut's CI statistics."""
    subprocess.run([sys.executable, "-m", "mutmut", "export-cicd-stats"], check=True)
    try:
        stats = json.loads(STATS_PATH.read_text())
    except (OSError, json.JSONDecodeError) as error:
        print(
            f"Unable to read mutation statistics at {STATS_PATH}: {error}",
            file=sys.stderr,
        )
        return 1

    total = stats["total"]
    if total <= 0:
        print("Mutation score unavailable: no mutants were generated", file=sys.stderr)
        return 1

    result = subprocess.run(
        [sys.executable, "-m", "mutmut", "results", "--all", "true"],
        check=True,
        capture_output=True,
        text=True,
    )
    unchecked_mutants = parse_unchecked_mutants(result.stdout)
    if unchecked_mutants:
        print(
            f"{len(unchecked_mutants)} mutants have no result (a shard did not run?): "
            + ", ".join(sorted(unchecked_mutants)[:5]),
            file=sys.stderr,
        )
        return 1
    surviving_mutants = parse_surviving_mutants(result.stdout)
    try:
        scored_total, score = calculate_mutation_score(stats, surviving_mutants)
    except ValueError as error:
        print(f"Invalid mutation results: {error}", file=sys.stderr)
        return 1

    print(
        f"Mutation score: {stats['killed'] + stats['timeout']}/{scored_total} "
        f"= {score:.2f}% "
        f"({len(surviving_mutants)} equivalent mutants excluded; "
        f"required {THRESHOLD:.2f}%)"
    )
    return 0 if score >= THRESHOLD else 1


if __name__ == "__main__":
    raise SystemExit(main())
