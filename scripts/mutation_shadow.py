"""Project a conservative PR scope against real, clean full-run verdicts."""

import ast
import json
import subprocess
import sys
from pathlib import Path

from check_mutation_score import EQUIVALENT_MUTANTS

PACKAGE = Path("custom_components/dimplex_ble")
# Start with presentation/projection modules. Writes, persistence, lifecycle,
# transport, shared inputs and any unrecognized future files take the full gate.
SCOPABLE = {"calendar", "diagnostics", "sensor"}


def dependencies(source: str) -> set[str]:
    modules = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.ImportFrom) and node.level == 1:
            if node.module:
                modules.add(node.module.split(".")[0])
            else:
                modules.update(alias.name for alias in node.names)
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            names = (
                [a.name for a in node.names]
                if isinstance(node, ast.Import)
                else [node.module or ""]
            )
            for name in names:
                if name.startswith("custom_components.dimplex_ble."):
                    modules.add(name.split(".")[2])
    return modules


def scope(changes: list[tuple[str, Path]], sources: dict[str, str]) -> set[str] | None:
    if not changes or any(
        status != "M"
        or path.parent != PACKAGE
        or path.suffix != ".py"
        or path.stem not in SCOPABLE
        for status, path in changes
    ):
        return None
    impacted = {path.stem for _, path in changes}
    graph = {name: dependencies(text) for name, text in sources.items()}
    while True:
        callers = {name for name, deps in graph.items() if deps & impacted} - impacted
        if not callers:
            return impacted if impacted <= SCOPABLE else None
        impacted |= callers


def main() -> int:
    base = sys.argv[1]
    output = subprocess.check_output(
        ["git", "diff", "--name-status", "--no-renames", "-z", base, "HEAD", "--"]
    )
    entries = output.decode().strip("\0").split("\0") if output else []
    changes = [
        (status, Path(path))
        for status, path in zip(entries[::2], entries[1::2], strict=True)
    ]
    sources = {path.stem: path.read_text() for path in PACKAGE.glob("*.py")}
    selected = scope(changes, sources)
    results = {
        path.name.removesuffix(".py.meta"): json.loads(path.read_text())[
            "exit_code_by_key"
        ]
        for path in (Path("mutants") / PACKAGE).glob("*.py.meta")
    }
    if not results or set(results) != set(sources):
        raise ValueError("full mutation inventory does not match the evaluated source")
    if not selected or not any(results.get(name) for name in selected):
        selected = None
    all_verdicts = {
        key: value for group in results.values() for key, value in group.items()
    }
    if any(v not in (0, 1, -24) for v in all_verdicts.values()):
        raise ValueError("shadow requires complete test verdicts from the full run")
    included = (
        all_verdicts.keys()
        if selected is None
        else {key for name in selected for key in results.get(name, {})}
    )
    unexpected = {
        key for key, value in all_verdicts.items() if value == 0
    } - EQUIVALENT_MUTANTS
    report = {
        "mode": "projection_only",
        "base": base,
        "selected_modules": sorted(selected) if selected else None,
        "full_mutants": len(all_verdicts),
        "scoped_mutants": len(included),
        "full_unexpected_survivors": sorted(unexpected),
        "missed_unexpected_survivors": sorted(unexpected - included),
    }
    Path("mutation-shadow.json").write_text(json.dumps(report, indent=2) + "\n")
    print(json.dumps(report))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
