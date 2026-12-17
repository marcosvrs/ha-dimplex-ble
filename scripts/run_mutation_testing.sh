#!/usr/bin/env bash
# Run the full local mutation gate (hosted shards use run_mutation_shard.py).
set -euo pipefail

if (( $# != 0 )); then
    echo "Use mutmut run directly to investigate individual mutations." >&2
    exit 2
fi

if [[ ! -x .venv/bin/mutmut ]]; then
  echo "Install test dependencies first: uv pip install --python .venv/bin/python -r requirements-test.txt" >&2
  exit 1
fi

# A stale mutants/ copy made mutmut test old code with new tests (every run
# failed with "failed to collect stats", November 2026): always start fresh.
rm -rf mutants
# Exit code 1 means surviving mutants: the score check below decides.
if .venv/bin/mutmut run; then
    :
else
    mutation_status=$?
    if (( mutation_status != 1 )); then
        exit "$mutation_status"
    fi
fi
.venv/bin/python scripts/check_mutation_score.py
