"""The mutmut shards CI runs in parallel, and the check that they partition."""

import fnmatch
import sys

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
SHARDS: tuple[tuple[str, ...], ...] = (
    tuple(f"{PREFIX}.{module}.*" for module in ("config_flow", "ota", "cloud")),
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
        )
    ),
    (
        f"{PREFIX}.x_*",
        f"{PREFIX}.xǁ*",
        *(
            f"{PREFIX}.{module}.*"
            for module in (
                "stall",
                "schedule_keeper",
                "protocol",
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
    (f"{LINK}.x_*", f"{METHOD}__*"),  # module functions and dunder methods
    (f"{METHOD}_[a-df-z]*",),  # private methods except _e...
    (f"{METHOD}_e*", f"{METHOD}[a-z]*"),  # _ensure_link and the public methods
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


def main(argv: list[str]) -> int:
    """Print the globs of the shard named by the one argument, one per line."""
    if len(argv) != 2 or not argv[1].isdigit() or not 1 <= int(argv[1]) <= len(SHARDS):
        print(f"usage: mutation_shards.py 1..{len(SHARDS)}", file=sys.stderr)
        return 2
    print("\n".join(SHARDS[int(argv[1]) - 1]))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
