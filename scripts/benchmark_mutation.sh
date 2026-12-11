#!/usr/bin/env bash
# Opt-in experiment. Usage: bash scripts/benchmark_mutation.sh /absolute/new/output-dir
set -euo pipefail
output=${1:?provide an absolute path for benchmark output}
[[ "$output" == /* ]]
mkdir "$output"
venv="$PWD/.venv"
sfw uv pip install --no-deps --python "$venv/bin/python" --target "$output/deps" pytest-gremlins==1.15.1

# Use the same selected pytest tests and two workers for both engines. Scope
# differs by design: mutmut selects a function; gremlins instruments the file.
for module in protocol schedule_keeper link; do
  case "$module" in
    protocol) test=tests/test_protocol_validation.py; selector='*encode_schedule_day*'; filter=period ;;
    schedule_keeper) test=tests/test_schedule_keeper.py; selector='*async_flush*'; filter=flushing ;;
    link) test=tests/test_link_settle.py; selector='*_settle__mutmut*'; filter='less_than_a_second or no_wait' ;;
  esac
  target="$output/$module"
  mkdir "$target"
  git archive HEAD | tar -xf - -C "$target"
  awk -v file="$test" -v filter="$filter" '
    /^pytest_add_cli_args_test_selection/ {printf "pytest_add_cli_args_test_selection = [\"%s\", \"-k\", \"%s\"]\n",file,filter;next}1
  ' "$target/pyproject.toml" > "$target/benchmark.toml"
  mv "$target/benchmark.toml" "$target/pyproject.toml"
  (
    cd "$target"
    for pass in cold warm; do
      "$venv/bin/python" - "$pass" "$venv" "$selector" "$output" "$module" "$test" "$filter" <<'PY'
import os, signal, subprocess, sys, threading, time
pass_name, venv, selector, output, module, test, expression = sys.argv[1:]
commands = {
    "mutmut": ([f"{venv}/bin/mutmut", "run", "--max-children", "2", selector], os.environ),
    "gremlins": ([f"{venv}/bin/python", "-m", "pytest", "-q", test, "-k", expression,
                  "--gremlins", f"--gremlin-targets=custom_components/dimplex_ble/{module}.py",
                  "--gremlin-cache", "--gremlin-workers=2"],
                 {**os.environ, "PYTHONPATH": f"{output}/deps:{os.getcwd()}"}),
}
for engine, (cmd, env) in commands.items():
    start = time.monotonic()
    expired = threading.Event()
    with open(f"{pass_name}-{engine}.log", "w") as log:
        with subprocess.Popen(cmd, env=env, stdout=log, stderr=subprocess.STDOUT, start_new_session=True) as child:
            def kill_group():
                try:
                    os.killpg(child.pid, signal.SIGKILL)
                except ProcessLookupError:
                    return
                expired.set()

            timer = threading.Timer(55, kill_group)
            timer.start()
            try:
                _, status, usage = os.wait4(child.pid, 0)
                child.returncode = os.waitstatus_to_exitcode(status)
            finally:
                timer.cancel()
                timer.join()
    # ru_maxrss reports bytes on macOS, KiB on Linux. Not aggregate worker RAM.
    rss_mib = usage.ru_maxrss / (1024**2 if sys.platform == "darwin" else 1024)
    verdict = "timeout" if expired.is_set() else child.returncode
    print(f"{module},{engine},{pass_name},{time.monotonic() - start:.2f},{verdict},{rss_mib:.1f}", flush=True)
PY
    done
  ) &
done
wait
