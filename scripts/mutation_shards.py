"""The mutmut shards CI runs in parallel, and the check that they partition."""

import fnmatch
import json
import sys
from pathlib import Path

PREFIX = "custom_components.dimplex_ble"

# Every mutant key is "<PREFIX>.<module>.<function>__mutmut_<n>", except those of
# the top-level functions in __init__.py, which have no module part. CI waits
# for the slowest shard, so shards are balanced by time, not by count. link.py
# is the slowest module per mutant (on CI 2026-12-03 its shard took over an
# hour, the others 2-23 min), so its functions are split over three shards by
# the first letters of their names; a function added later falls into one of
# them, and a new class in link.py fails the partition check until it is added.
LINK = f"{PREFIX}.link"
METHOD = f"{LINK}.xǁHeaterLinkǁ"
PROTOCOL_FUNCTION = f"{PREFIX}.protocol.x"
SHARDS: tuple[tuple[str, ...], ...] = (
    (
        *(f"{PREFIX}.{module}.*" for module in ("config_flow", "ota", "cloud")),
        # The parse group includes parse_snapshot; run the other protocol
        # functions on shard 5 rather than put both on the critical path.
        f"{PROTOCOL_FUNCTION}_p*",
    ),
    tuple(
        f"{PREFIX}.{module}.*"
        for module in (
            "coordinator",
            "responder",
            "update",
            "sensor",
            "select",
            "number",
            "datetime",
            "llm",
        )
    ),
    (
        *(
            f"{PREFIX}.{module}.*"
            for module in (
                "stall",
                "climate",
                "calendar",
                "diagnostics",
                "discovery",
                "entity",
                "errors",
                "firmware",
                "requested",
                "services",
                "settings",
                "switch",
                "const",
            )
        ),
    ),
    # Shard 4 had headroom; take integration entry setup/unload off shard 3.
    (
        f"{PREFIX}.x_*",
        f"{PREFIX}.xǁ*",
        f"{LINK}.x_*",
        f"{METHOD}__*",
        f"{LINK}.xǁ_ProxyLinksǁ*",
    ),
    (
        f"{METHOD}_[a-df-z]*",  # private methods except _e...
        f"{PROTOCOL_FUNCTION}_[!p]*",
        f"{PROTOCOL_FUNCTION}ǁ*",
    ),
    (
        f"{METHOD}_e*",
        f"{METHOD}[a-z]*",
        f"{PREFIX}.schedule_keeper.*",
        f"{PREFIX}.schedules.*",
    ),
)


def shard_of(mutant: str) -> list[int]:
    """Return the 1-based numbers of every shard whose globs select the mutant."""
    return [
        number
        for number, patterns in enumerate(SHARDS, start=1)
        if any(fnmatch.fnmatchcase(mutant, pattern) for pattern in patterns)
    ]


def check_partition(mutants: set[str]) -> list[str]:
    """Return a problem per mutant that does not belong to exactly one shard."""
    problems = []
    for mutant in sorted(mutants):
        owners = shard_of(mutant)
        if len(owners) != 1:
            problems.append(f"{mutant} belongs to shards {owners}")
    return problems


def unjudged(patterns: list[str], mutants: Path = Path("mutants")) -> list[str]:
    """Return the mutants the patterns select that have no result yet."""
    return sorted(
        key
        for path in mutants.rglob("*.meta")
        for key, code in json.loads(path.read_text())["exit_code_by_key"].items()
        if code is None
        and any(fnmatch.fnmatchcase(key, pattern) for pattern in patterns)
    )


def main(argv: list[str]) -> int:
    """Print a shard's globs, or with --verify fail if a selected mutant has no result.

    mutmut exits with 1 both for surviving mutants and when its clean test run
    fails, which tests nothing (CI 2026-12-03): a shard must check its results.
    """
    if len(argv) > 2 and argv[1] == "--verify":
        missing = unjudged(argv[2:])
        if missing:
            print(
                f"{len(missing)} mutants of this shard have no result, "
                f"e.g. {', '.join(missing[:3])}",
                file=sys.stderr,
            )
            return 1
        return 0
    if len(argv) != 2 or not argv[1].isdigit() or not 1 <= int(argv[1]) <= len(SHARDS):
        print(f"usage: mutation_shards.py 1..{len(SHARDS)}", file=sys.stderr)
        return 2
    print("\n".join(SHARDS[int(argv[1]) - 1]))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
