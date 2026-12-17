"""Tests for deterministic mutation-plan generation and validation."""

import json
from pathlib import Path

import pytest

from scripts.mutation_plan import _make_plan, _timings, load_plan


def test_plan_is_deterministic_and_partitions_inventory() -> None:
    ids = {
        f"custom_components.dimplex_ble.new.module.x__mutmut_{i}" for i in range(1, 21)
    }
    first = _make_plan(ids, {})
    second = _make_plan(set(reversed(sorted(ids))), {})

    assert first == second
    assert len(first) == 6
    assert all(first)
    flattened = [item for shard in first for item in shard]
    assert len(flattened) == len(set(flattened)) == 20
    assert set(flattened) == ids


def test_historical_timings_balance_the_slow_mutant_without_affecting_coverage(
    tmp_path,
) -> None:
    heavy = "custom_components.dimplex_ble.mod.xǁHeaterǁf__mutmut_1"
    ids = {
        heavy,
        *(f"custom_components.dimplex_ble.mod.f__mutmut_{i}" for i in range(2, 13)),
    }
    directory = tmp_path / "mutation-shard-1" / "custom_components" / "dimplex_ble"
    directory.mkdir(parents=True)
    (directory / "mod.py.meta").write_text(
        json.dumps(
            {
                "estimated_durations_by_key": dict.fromkeys(ids, 1),
                "durations_by_key": {heavy: 7},
                "exit_code_by_key": dict.fromkeys(ids, 1),
            }
        )
    )
    weights = _timings(tmp_path, ids)
    plan = _make_plan(ids, weights)
    assert next(shard for shard in plan if heavy in shard) == (heavy,)
    assert {key for shard in plan for key in shard} == ids


def test_load_plan_rejects_malformed_and_duplicate_manifest(tmp_path: Path) -> None:
    cases = [
        {"version": 2, "shards": [[]] * 6},
        {"version": True, "shards": [[]] * 6},
        {"version": 1, "shards": [[]] * 6},
        {"version": 1, "shards": [["custom_components.dimplex_ble.f__mutmut_1"]] * 6},
        {
            "version": 1,
            "shards": [
                ["custom_components.dimplex_ble.f__mutmut_1*"],
                *[
                    [f"custom_components.dimplex_ble.f__mutmut_{i}"]
                    for i in range(2, 7)
                ],
            ],
        },
    ]
    path = tmp_path / "plan.json"
    for value in cases:
        path.write_text(json.dumps(value), encoding="utf-8")
        with pytest.raises(ValueError):
            load_plan(path)
