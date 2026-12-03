# Mutation testing runtime: where the time goes and what can be cut

Question: how to shorten the mutation step of `scripts/run_quality_gates.sh`
(about 85 min per CI run on `ubuntu-latest`, 15-20 min on a 14-core Mac) without
weakening the guarantee in `scripts/check_mutation_score.py` (99% caught,
timeouts count as caught, survivors only if listed in `EQUIVALENT_MUTANTS`).

Evidence labels: **VERIFIED** = read in the installed source or an official doc
or measured from the local `mutants/` directory; **OPEN** = inferred, not run.
Paths below `mutmut/` are under
`.venv/lib/python3.14/site-packages/mutmut/` (mutmut 3.8.1). The 3.8.1 README
(`https://github.com/boxed/mutmut/blob/3.8.1/README.rst`) documents wildcards,
`on_dependency_change`, `cache_invalidation_files`, `mutate_only_covered_lines`,
`type_check_command`, `forkserver_warmup`; it says nothing about CI caching,
`max_children` or sharding.

## 1. What mutmut already does

### Only the covering tests run per mutant (VERIFIED)

- Stats pass: each mutated function's trampoline records its name on every call
  (`stats.py:171`, `state()._stats.add(name)`). `PytestRunner.run_stats` flushes
  that set into `tests_by_mangled_function_name[function]` at each test's
  teardown (`runners/harness.py:154-157`) and sums per-test durations
  (`harness.py:160-165`).
- Per mutant, `_run` looks up that set (`__main__.py:1023-1025`), sums the
  durations as `estimated_time_of_tests`, and sends only those node ids to
  pytest (`runner.submit(...)`, `__main__.py:1053`). Pytest runs them with `-x`
  (`harness.py:140`), so the first failing test ends the mutant.
- A mutant with no covering test is marked 33 "no tests" without a process
  (`__main__.py:1032-1035`). Mutants are scheduled cheapest-first by estimated
  time (`__main__.py:1014`).
- Local data (`mutants/mutmut-stats.json`): 242 mapped functions, median 33
  covering tests, max 396, 903 tests, all tests under 0.45 s each.

### Incremental mode (VERIFIED)

- Per-function content hashes (`hash_by_function_name` in each `.meta`) decide
  which mutants get a fresh `None` verdict (`__main__.py:208-212`); unchanged
  functions keep their exit code. Unchanged files short-circuit on mtime
  (`__main__.py:165`).
- `config_fingerprint()` (`configuration.py:257-278`) hashes
  `pytest_add_cli_args`, the test selection, the timeout settings and the
  type-check command. A change to the first two forces a full reset and a full
  stats pass (`__main__.py:638-643`). A timeout change resets only timeouts.
- `cache_invalidation_files` plus the defaults (`pyproject.toml`,
  `requirements*.txt`, `uv.lock`, ...; `__main__.py:406-415`) are compared against
  the baseline of the last full run, first through `git diff <old commit>`,
  falling back to content hashes if git cannot answer (`__main__.py:531-550`).
  With `on_dependency_change = "rerun"` any change there resets every verdict
  and recollects all stats (`__main__.py:600-621`, `634-643`).
- Consequence for this repo: `cache_invalidation_files = ["tests/*.py"]` is
  required (an edited test can stop killing a mutant and mutmut has no
  per-test invalidation), and it means a cached `mutants/` helps only runs where
  no test file, `pyproject.toml` or `requirements-test.txt` changed. Most pull
  requests change tests, so they get a full rerun. **VERIFIED** logic, **OPEN**
  hit rate.

### Is caching `mutants/` across CI runs safe? (VERIFIED mechanism, OPEN in practice)

- Safe in principle: regeneration is hash-driven (above), so a restored
  directory plus fresh checkout (mtime newer than the cache) regenerates every
  file and keeps verdicts only for byte-identical functions.
- Unsafe path: `copy_src_dir` skips any file already present in `mutants/`
  (`utils/file_utils.py:55`), while `tests/` is re-copied every run
  (`copytree(..., dirs_exist_ok=True)`, `file_utils.py:77`). If a source file's
  mtime is not newer than its mutated copy (`__main__.py:165`), mutmut keeps
  the old mutated code and runs new tests against it. The stats pass then
  fails with `-x` and prints `failed to collect stats. runner returned N`
  (`__main__.py:333`). That is the mechanism behind the November failure; the
  exact event that left an older mtime is **OPEN**.
- Mitigation if a cache is ever added: touch every `custom_components/**/*.py`
  after checkout so source mtime always wins, and key on the source and test
  hashes.
- GitHub cache rules (`https://docs.github.com/en/actions/reference/workflows-and-actions/dependency-caching`):
  entries are immutable, so each save needs a new key and a `restore-keys`
  prefix to find it; a run restores only from its own branch, the default
  branch, and for pull requests the base branch, never siblings; a pull request
  cache is scoped to its merge ref; entries unused for 7 days are evicted; 10 GB
  per repo by default. Also (from `actions/cache` behaviour, not re-verified
  here) the post step does not save when the job fails, and this gate fails on
  survivors; `actions/cache/save` with `if: always()` would be needed.
  `mutants/` is 21 MB locally.

## 2. Where the time goes (measured from local `mutants/`)

4,669 mutants: 4,441 killed, 165 timeouts, 63 survivors (all in
`EQUIVALENT_MUTANTS`).

- **Timeouts dominate.** The forkserver gives each mutant
  `cpu_time_limit = ceil((est + timeout_constant) * timeout_multiplier * 2)`
  (`__main__.py:1046`; defaults 15.0 and 1.0, `configuration.py:203-204`) and
  a wall timeout of half of it (`workers/isolation.py:571`), so about
  `(est + 1) * 15` s. `est` is the summed duration of all covering tests. A
  hung mutant occupies a worker slot for the whole wall time.
- Applying that formula to the 165 recorded timeouts and their stored
  `estimated_durations_by_key`: **7,396 slot-seconds** (16-158 s each).
  `config_flow.py` holds 129 of them (about 4,660 slot-seconds), `link.py` 16,
  `responder.py` 16. Divided over workers: about 9 min on 14 cores, about 31
  min on 4 vCPU. That is roughly half of the local runtime and over a third of
  the CI runtime. Upper bound; the real wait is the wall limit exactly because
  the process hangs or runs past it.
- Worker count is `os.cpu_count()` unless `--max-children` is given
  (`__main__.py:950-951`), so CI uses all vCPUs already. More workers than
  cores does not help CPU-bound pytest.
- Public repos get 4 vCPU / 16 GB on `ubuntu-latest`, private repos 2 vCPU /
  8 GB (`https://docs.github.com/en/actions/reference/runners/github-hosted-runners`).
  This repo is public (`gh repo view`): 4 vCPU. Standard runners are free and
  unlimited for public repos. Larger runners need a Team or Enterprise Cloud
  plan; the page gives no public-repo pricing (**OPEN**).
- The forkserver passes the test list unsorted (`__main__.py:1053` passes
  `list(tests)` from a set), whereas the `fork` runner sorts fastest first
  (`isolation.py:860`). With `-x` an early failing test matters. Whether
  `process_isolation = "fork"` is faster and safe with the Home Assistant
  fixtures is **OPEN**.

## 3. Knobs

| Knob | Source | Effect | Guard |
|---|---|---|---|
| `timeout_multiplier` / `timeout_constant` | `configuration.py:203-204` | shrinks the hang wait linearly | **Weakens**: a slow survivor is reclassified as timeout and counted as caught (`check_mutation_score.py:123`). Do not use. |
| `pytest_add_cli_args = ["--timeout=N"]` (pytest-timeout 2.4.0, already installed as a dependency of `pytest-homeassistant-custom-component`) | `pytest_timeout.py:18-58`; default method is SIGALRM `signal` and the test is failed, not the process | a hung test fails after N s, `-x` ends the mutant, verdict "killed" instead of waiting ~45 s | Keeps: a hang is still caught. Risk is a slow runner failing a normal test, which would count a survivor as killed; tests run under 0.45 s locally, so N around 10 s leaves a wide margin. |
| `mutate_only_covered_lines` | `code_coverage.py` | skips uncovered lines | No gain: `fail_under = 100` already. |
| `do_not_mutate` / `do_not_mutate_patterns` | `configuration.py:158,183` | fewer mutants | **Weakens** by definition. |
| `type_check_command` (mypy) | `type_checking.py:17-40`, status 37 at `__main__.py:1039` | mutants that fail mypy skip the test run | Needs a change to the score script: `caught = killed + timeout` (`check_mutation_score.py:123`) would not count status 37. Strict mypy already runs in pre-commit. Saving **OPEN** (no data on how many mutants mypy rejects). |
| `forkserver_warmup` | `harness.py:97-125`, default `collect` | already preloads pytest and collects tests once | Already optimal. |
| `-p no:cacheprovider` | n/a | negligible; mutmut already passes `-x -q -p no:randomly -p no:random-order` (`harness.py:140`) | Keeps. |
| pytest-xdist inside mutants | xdist docs: each worker collects the full test set itself (`https://pytest-xdist.readthedocs.io/en/stable/how-it-works.html`) | per-mutant startup cost and CPU oversubscription, since mutmut already runs one mutant per core | Not recommended (reasoning, **OPEN**). Useful only for the 13 s coverage step. |

## 4. Sharding and subsets

- `mutmut run PATTERN...` filters mutants with exact match or `fnmatch`, union
  across patterns (`__main__.py:807-815`). Keys are full dotted names, for
  example `custom_components.dimplex_ble.link.xǁHeaterLinkǁ__init____mutmut_18`,
  so use `custom_components.dimplex_ble.link.*`. A bare `link*` matches 0 of
  4,669 keys and trips the assertion at `__main__.py:815`. Simulated against
  the local `.meta` keys: `link.*` selects 806; `link.*` plus `stall.*`
  selects 893. So the filter is honored by the source. **OPEN**: why the
  earlier run seemed to ignore it; the status line `print_stats` counts every
  mutant of every file (`stats.py:97-101`), which looks like no filtering.
- Named mutants are rerun even if cached (`__main__.py:1029`) and only their
  tests run for the clean check (`__main__.py:991`). Mutant generation and the
  full stats pass (about the 13 s test run plus instrumentation) still happen in
  every invocation, so each shard pays that fixed cost.
- No built-in shard or merge command. A merge by hand is possible because
  results live in per-file `.meta` files and `export-cicd-stats` and `results`
  only read `mutants/` (`__main__.py:730-751`): each shard uploads its files'
  `.meta` files, a final job overlays them into one `mutants/` and runs the
  existing score script. **OPEN**: untested; a file must be wholly owned by one
  shard.
- Balance is poor by file. By the slot-second model above `config_flow.py`
  alone is about 5,000 s of about 11,000, so a 4-way file split is bounded by
  that shard unless the timeouts are first removed (pytest-timeout) or the file
  is split by mutant-name range (`config_flow.*_mutmut_1*` style globs).
- Matrices: `strategy.matrix` jobs, `fail-fast`, and `fromJSON` for a dynamic
  matrix are documented at
  `https://docs.github.com/en/actions/how-tos/write-workflows/choose-what-workflows-do/run-job-variations`.
  On a public repo each shard is free, 4 vCPU each; runner concurrency limits
  are not checked here (**OPEN**).

## 5. Scoping to changed modules on pull requests

- Select mutants of changed `custom_components/dimplex_ble/*.py` files via the
  `module.*` globs; run everything on pushes to `main` and a nightly schedule.
- **Guard lost** for a pull request: a changed test (or changed shared fixture
  in `tests/conftest.py`) can stop killing mutants in modules the diff does not
  touch. A change to a helper module also changes behavior of its callers'
  mutants. mutmut tracks callers (`track_dependencies = True` default,
  `configuration.py:209`) and drops stale edges for changed functions
  (`__main__.py:380-397`), but only for stats, not verdicts.
- Mitigations: (a) any change under `tests/`, `pyproject.toml`,
  `requirements-test.txt` or `scripts/check_mutation_score.py` means the full
  run (this mirrors mutmut's own `rerun` rule); (b) otherwise select changed
  modules plus every module that imports them, from `git diff --name-only`;
  (c) keep the full run required on `main` and in the merge queue (`ci.yml`
  already triggers on `merge_group`), so a gap can never land unchecked.
  With (a) most test-changing pull requests stay full, so the saving applies
  to source-only pull requests, which `fail_under = 100` coverage makes rare
  (**OPEN**: share of such PRs, check `git log`).

## 6. Recommendation, ranked

| # | Option | Estimated saving | Guard |
|---|---|---|---|
| 1 | Add `pytest_add_cli_args = ["--timeout=10"]` (or similar) to `[tool.mutmut]`; the 165 timeouts become fast kills | up to ~7,400 -> ~1,650 slot-seconds: about 24 min of 85 on 4 vCPU, about 7 of 15-20 locally (**estimate**, assumes each timeout is a hung test and not many slow ones) | Keeps all: a hang is still counted as caught. Verify first on one timeout id (see below). |
| 2 | Sharded matrix, 3-4 jobs by `module.*` globs, then a merge job running the score script; split `config_flow` or do #1 first | near linear in shard count: 85 -> about 25-30 min with 4 shards, public repo so free | Keeps all, if the merge job sees every shard's `.meta` files. Adds fixed generation and stats cost per shard. |
| 3 | `type_check_command = ["mypy", ...]` with the score script counting status 37 | **unknown** until measured | Keeps (mypy strict is already a gate); needs the script change. |
| 4 | Full run only on `main`, merge queue and nightly; PRs run changed-module mutants, or everything when tests/config changed | large for source-only PRs, none for others | **Loses** the per-PR check on untouched modules for source-only PRs; the merge queue and main restore it. |
| 5 | Cache `mutants/` from `main` (save with `if: always()`, unique key, `restore-keys` prefix, touch sources after checkout) | only on runs with no test, pyproject or requirements change | Keeps, given the touch step; low hit rate, so last. |
| - | Lower `timeout_multiplier`, `do_not_mutate`, higher `max_children`, xdist | - | Reject: first two weaken the gate, last two give nothing. |

### Check for #1 before adopting it (OPEN, about 3 min)

On a throwaway copy of the repo, run one recorded timeout, for example
`mutmut run custom_components.dimplex_ble.link.x__await_to_end__mutmut_3`
(estimated 9.3 s, so about 150 s of wall time today), then add
`--timeout=10` and compare the result code and duration. Confirm it reports
"killed" and ends in about 10 s. If the child is stuck in a loop that SIGALRM
cannot interrupt, set `--timeout-method=thread` (`pytest_timeout.py:505-542`,
which calls `os._exit(1)` and would be classified by exit code, not as
timeout) and re-check that the status is still counted as caught.

## 7. Outcome (measured 2026-12-03)

- **Timeout flag (option 1): not adopted.** `--timeout=10` turned 2 of 3 sampled
  timeout mutants into fast kills (64 s → 28 s, 66 s → 27 s), but full runs
  took 1,032 s and 1,083 s with it against 1,098 s without, and timeouts stayed
  at about 150. The slowest test takes 0.40 s, so the flag would have been safe,
  but the saving did not appear.
- **Sharding (option 2): adopted.** Four shards balanced by mutant count took
  183 s, 200 s, 463 s and 238 s locally; the link.py shard sets the wall time.
  Merged shard results reproduce the full-run score line. Survivor sets differ
  between any two runs by a few listed equivalents (run-to-run noise).
- The score check now requires a test verdict for every mutant (killed, timed
  out or survived), and the merge requires one meta file per source file.
