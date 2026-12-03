"""Merge the per-file mutmut results of several shard runs into one mutants/.

Each argument is one shard's upload of its ``mutants/`` directory: the
``*.meta`` files at their paths below ``mutants/`` (nested modules included). Every shard generates all mutants but tests only its own,
so a mutant has a verdict in exactly one shard and none (null) in the others.
The merge fails unless that holds and the shard globs partition every mutant,
so a missing or duplicated shard cannot pass as a full run.
"""

import json
import sys
from pathlib import Path

from mutation_shards import SHARDS, check_partition

OUTPUT = Path("mutants")
SOURCE = Path("custom_components/dimplex_ble")
_PER_MUTANT = (
    "exit_code_by_key",
    "type_check_error_by_key",
    "durations_by_key",
    "estimated_durations_by_key",
)


def load_shard(directory: Path) -> dict[str, dict]:
    """Read a shard's meta files by their path below ``mutants/``."""
    metas = {
        path.relative_to(directory).as_posix(): json.loads(path.read_text())
        for path in directory.rglob("*.meta")
    }
    if not metas:
        raise ValueError(f"{directory} holds no .meta files")
    return metas


def merge(shards: list[dict[str, dict]]) -> dict[str, dict]:
    """Combine shard results, one verdict per mutant."""
    if len(shards) != len(SHARDS):
        raise ValueError(f"expected {len(SHARDS)} shards, got {len(shards)}")
    names = set(shards[0])
    if any(set(shard) != names for shard in shards):
        raise ValueError("the shards do not hold the same files")
    # mutmut writes a meta file for every source file, even one with no
    # mutants: a file missing here was not uploaded, so its mutants untested.
    expected = {f"{path.as_posix()}.meta" for path in SOURCE.rglob("*.py")}
    if names != expected:
        raise ValueError(
            "the shards' files do not match the sources: missing "
            f"{sorted(expected - names)}, unexpected {sorted(names - expected)}"
        )

    merged: dict[str, dict] = {}
    for name in sorted(names):
        keys = set(shards[0][name]["exit_code_by_key"])
        if any(set(shard[name]["exit_code_by_key"]) != keys for shard in shards):
            raise ValueError(f"{name}: the shards generated different mutants")
        result = {**shards[0][name]}
        for field in _PER_MUTANT:
            result[field] = {}
        for key in sorted(keys):
            judged = [s for s in shards if s[name]["exit_code_by_key"][key] is not None]
            if len(judged) > 1:
                raise ValueError(f"{key} has a verdict in {len(judged)} shards")
            source = judged[0][name] if judged else shards[0][name]
            for field in _PER_MUTANT:
                if key in source.get(field, {}):
                    result[field][key] = source[field][key]
        merged[name] = result
    return merged


def main(argv: list[str]) -> int:
    """Merge the shard directories named on the command line into mutants/."""
    try:
        merged = merge([load_shard(Path(argument)) for argument in argv[1:]])
        mutants = {key for meta in merged.values() for key in meta["exit_code_by_key"]}
        problems = check_partition(mutants)
        if problems:
            raise ValueError(
                "shard globs do not partition the mutants:\n" + "\n".join(problems)
            )
    except (ValueError, OSError, json.JSONDecodeError) as error:
        print(f"Cannot merge mutation results: {error}", file=sys.stderr)
        return 1
    for name, meta in merged.items():
        target = OUTPUT / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(json.dumps(meta, indent=4))
    print(
        f"Merged {len(argv) - 1} shards: {len(mutants)} mutants in {len(merged)} files"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
