"""Generate and validate the deterministic six-way mutation-test plan."""

from __future__ import annotations

import argparse
import json
import re
import statistics
import sys
from collections import defaultdict
from pathlib import Path
from typing import Any

from mutmut.__main__ import create_mutants_for_file
from mutmut.configuration import get_mutants_dir
from mutmut.mutation.data import SourceFileMutationData
from mutmut.utils.file_utils import walk_mutatable_files

SHARD_COUNT = 6
MUTANT_SUFFIX = re.compile(r"__mutmut_\d+$")
FORBIDDEN_ID_CHARS = frozenset("*?[]!\\")


def is_terminal_verdict(code: object) -> bool:
    """Only killed, survived, and test-timeout results reach scoring."""
    return type(code) is int and code in (0, 1, -24)


def _valid_id(mutant_id: str) -> bool:
    return (
        isinstance(mutant_id, str)
        and mutant_id.startswith("custom_components.dimplex_ble.")
        and not any(
            char in FORBIDDEN_ID_CHARS or char.isspace() or ord(char) < 32
            for char in mutant_id
        )
        and MUTANT_SUFFIX.search(mutant_id) is not None
    )


def generate_inventory() -> dict[str, set[str]]:
    """Regenerate fresh metadata and return source-relative meta paths to exact IDs."""
    mutants_dir = get_mutants_dir()
    inventory: dict[str, set[str]] = {}
    all_ids: set[str] = set()

    for relative in sorted(walk_mutatable_files()):
        mutant_source = mutants_dir / relative
        meta_path = mutant_source.with_suffix(mutant_source.suffix + ".meta")
        if meta_path.exists():
            raise FileExistsError(f"refusing stale mutmut metadata: {meta_path}")
        mutant_source.parent.mkdir(parents=True, exist_ok=True)
        result = create_mutants_for_file(relative, mutant_source)
        if result.error is not None:
            raise RuntimeError(
                f"mutmut failed generating {relative}: {result.error}"
            ) from result.error
        if result.warnings:
            raise RuntimeError(
                f"mutmut warnings generating {relative}: {result.warnings}"
            )
        if not meta_path.is_file():
            raise RuntimeError(f"mutmut did not generate metadata for {relative}")
        data = SourceFileMutationData(path=relative)
        data.load()
        ids = set(data.exit_code_by_key)
        for mutant_id in ids:
            if not _valid_id(mutant_id):
                raise ValueError(f"invalid mutant ID generated: {mutant_id!r}")
            if mutant_id in all_ids:
                raise ValueError(f"duplicate mutant ID generated: {mutant_id}")
            all_ids.add(mutant_id)
        inventory[relative.as_posix() + ".meta"] = ids
    if not all_ids:
        raise ValueError("mutmut generated no mutants")
    return inventory


def _read_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"cannot read JSON {path}: {exc}") from exc


def load_plan(path: Path) -> tuple[tuple[str, ...], ...]:
    """Read a canonical plan and enforce its exact six-shard partition invariant."""
    data = _read_json(path)
    if (
        not isinstance(data, dict)
        or set(data) != {"version", "shards"}
        or type(data.get("version")) is not int
        or data["version"] != 1
    ):
        raise ValueError("plan must contain exactly version=1 and shards")
    shards = data["shards"]
    if not isinstance(shards, list) or len(shards) != SHARD_COUNT:
        raise ValueError(f"plan must contain exactly {SHARD_COUNT} shards")
    seen: set[str] = set()
    result: list[tuple[str, ...]] = []
    for index, shard in enumerate(shards, start=1):
        if not isinstance(shard, list) or not shard:
            raise ValueError(f"shard {index} must be a nonempty list")
        if any(not _valid_id(item) for item in shard):
            raise ValueError(f"shard {index} contains an invalid mutant ID")
        if shard != sorted(shard) or len(shard) != len(set(shard)):
            raise ValueError(f"shard {index} must be sorted and duplicate-free")
        duplicates = seen.intersection(shard)
        if duplicates:
            raise ValueError(
                f"mutants assigned more than once: {sorted(duplicates)[:3]}"
            )
        seen.update(shard)
        result.append(tuple(shard))
    return tuple(result)


def _timings(directory: Path | None, mutant_ids: set[str]) -> dict[str, float]:
    """Read positive timings from historical shard results, never their verdicts."""
    if directory is None:
        return {}
    values: dict[str, float] = {}
    for path in sorted(directory.glob("mutation-shard-*/**/*.meta")):
        try:
            data = _read_json(path)
        except ValueError:
            continue
        if not isinstance(data, dict):
            continue
        for field in ("estimated_durations_by_key", "durations_by_key"):
            times = data.get(field)
            if not isinstance(times, dict):
                continue
            for key, value in times.items():
                if (
                    key in mutant_ids
                    and type(value) in (float, int)
                    and 0 < value <= 3600
                ):
                    values[key] = float(value)
    if len(values) < 5:
        return {}
    median = statistics.median(values.values())
    # Clamp extreme hints so one untrusted value cannot materially skew a shard.
    return {
        key: min(max(value, median / 10), median * 10) for key, value in values.items()
    }


def _estimate_weights(
    mutant_ids: set[str], hints: dict[str, float]
) -> dict[str, float]:
    by_function: dict[str, list[float]] = defaultdict(list)
    by_module: dict[str, list[float]] = defaultdict(list)
    for mutant_id, value in hints.items():
        function = MUTANT_SUFFIX.sub("", mutant_id)
        by_function[function].append(value)
        by_module[function.rpartition(".")[0]].append(value)
    function_medians = {
        key: statistics.median(values) for key, values in by_function.items()
    }
    module_medians = {
        key: statistics.median(values) for key, values in by_module.items()
    }
    global_median = statistics.median(hints.values()) if hints else 1.0
    weights = hints.copy()
    for mutant_id in mutant_ids - hints.keys():
        function = MUTANT_SUFFIX.sub("", mutant_id)
        weights[mutant_id] = (
            function_medians.get(function)
            or module_medians.get(function.rpartition(".")[0])
            or global_median
        )
    return weights


def _make_plan(ids: set[str], hints: dict[str, float]) -> tuple[tuple[str, ...], ...]:
    if len(ids) < SHARD_COUNT:
        raise ValueError("inventory must contain at least six mutants")
    weights = _estimate_weights(ids, hints)
    bins: list[list[str]] = [[] for _ in range(SHARD_COUNT)]
    loads = [0.0] * SHARD_COUNT
    for mutant_id in sorted(ids, key=lambda item: (-weights[item], item)):
        index = min(range(SHARD_COUNT), key=lambda shard: (loads[shard], shard))
        bins[index].append(mutant_id)
        loads[index] += weights[mutant_id]
    plan = tuple(tuple(sorted(shard)) for shard in bins)
    if any(not shard for shard in plan):
        raise ValueError("planner produced an empty shard")
    return plan


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--timings", type=Path)
    args = parser.parse_args(argv)
    try:
        inventory = generate_inventory()
        all_ids = set().union(*inventory.values())
        plan = _make_plan(all_ids, _timings(args.timings, all_ids))
        payload = {"version": 1, "shards": [list(shard) for shard in plan]}
        args.output.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        load_plan(args.output)
    except (OSError, RuntimeError, ValueError) as exc:
        print(f"mutation plan: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
