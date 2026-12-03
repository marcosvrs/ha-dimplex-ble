#!/usr/bin/env bash
# Usage: run_mutation_testing.sh [mutmut-pattern...]
# Without patterns it tests every mutant and enforces the mutation score. With
# patterns (one CI shard) it only tests those mutants; the score is then checked
# after the shards' results are merged (scripts/merge_mutation_results.py).
set -euo pipefail

if [[ ! -x .venv/bin/mutmut ]]; then
  echo "Install test dependencies first: uv pip install --python .venv/bin/python -r requirements-test.txt" >&2
  exit 1
fi

# A stale mutants/ copy made mutmut test old code with new tests (every run
# failed with "failed to collect stats", November 2026): always start fresh.
rm -rf mutants
# Exit code 1 means surviving mutants: the score check below decides.
if .venv/bin/mutmut run "$@"; then
    :
else
    mutation_status=$?
    if (( mutation_status != 1 )); then
        exit "$mutation_status"
    fi
fi
if (( $# == 0 )); then
    .venv/bin/python scripts/check_mutation_score.py
else
    # mutmut also exits with 1 when its clean test run fails, having tested
    # nothing: fail here unless every mutant of this shard has a result.
    .venv/bin/python scripts/mutation_shards.py --verify "$@"
fi
