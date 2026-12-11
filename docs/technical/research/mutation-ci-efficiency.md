# Reducing mutation-test cost in Dimplex BLE CI

## Recommendation

Keep mutmut and the full zero-unexpected-survivor gate for now. **Run it once per genuinely new input, not once per Git event.** Reuse complete results for identical inputs locally and on `main`; run clean on any mismatch. This cuts duplication without narrowing what the gate checks. For substantially faster PR feedback, shadow a second policy: mutate affected functions on ordinary PRs, run full on high-risk changes, and keep a clean full gate for deployment plus a scheduled audit. Adopt that policy only after measuring what it misses. Neither change requires buying bigger runners or replacing pytest.

## Measured baseline

Durations come from the GitHub Actions job `startedAt`/`completedAt` timestamps. “Mutation runner-minutes” sums six parallel shards and the score job; it is **not** a billing statement. The slowest shard approximates mutation wall time before queueing and the final score job. In-progress PR #49 was excluded from the hosted sample.

| Completed run | Mutation runner-minutes | Slowest shard (min) | All jobs’ runner-minutes |
|---|---:|---:|---:|
| [Wire mapping PR](https://github.com/marcosvrs/ha-dimplex-ble/actions/runs/48525452737) | 193.6 | 62.4 | 194.9 |
| [Protocol capture PR](https://github.com/marcosvrs/ha-dimplex-ble/actions/runs/48568307841) | 165.9 | 48.7 | 167.7 |
| [Boost sensor PR](https://github.com/marcosvrs/ha-dimplex-ble/actions/runs/48602153043) | 177.2 | 41.1 | 178.7 |
| [Connection recovery PR](https://github.com/marcosvrs/ha-dimplex-ble/actions/runs/48654815049) | 156.9 | 39.1 | 158.8 |
| [Boost sensor on main](https://github.com/marcosvrs/ha-dimplex-ble/actions/runs/48610915501) | 204.2 | 62.5 | 205.8 |
| [Connection recovery on main](https://github.com/marcosvrs/ha-dimplex-ble/actions/runs/48662110989) | 208.8 | 67.3 | 210.6 |

- Mutation consumed about **99%** of sampled runner time. Four completed PR runs used **694 runner-minutes** for mutation alone. `uv` dependency caching and cancellation of superseded PR runs already exist; neither addresses the core cost. Shards 3 and 5 both led the critical path in different runs, so simply removing shards or reading one run's timing is not a good default.
- The full local run for [PR #49](https://github.com/marcosvrs/ha-dimplex-ble/pull/49) took **45.9 minutes** including shard-merge verification. The subsequent push operation took **44.2 minutes** including its normal pre-push rerun and PR creation. Of 5,297 mutants, 5,111 were killed by the runner, 109 timed out and received credit under the existing policy, and 77 documented equivalents survived. Count timeouts separately in future comparisons; more timeouts are not evidence of better tests.
- [`ci.yml`](../../../.github/workflows/ci.yml) runs the full matrix on PRs, `main`, and merge groups, subject to its path rules. [The pre-push hook](../../../.pre-commit-config.yaml) also runs the full matrix's equivalent locally. [The runner](../../../scripts/run_mutation_testing.sh) deletes generated state on purpose after stale reuse caused failed test collection. GitHub API tree comparison found identical **PR head and final squash** trees for [#45](https://github.com/marcosvrs/ha-dimplex-ble/pull/45) and [#48](https://github.com/marcosvrs/ha-dimplex-ble/pull/48), but not [#47](https://github.com/marcosvrs/ha-dimplex-ble/pull/47). This demonstrates opportunity, not eligibility: the hosted PR may have tested a synthetic merge tree, and environment/provenance were not compared.

## What other teams and tools do

| Source | Approach | Implication here |
|---|---|---|
| [Google’s production study](https://research.google/pubs/practical-mutation-testing-at-scale-a-view-from-google/) and [Google Testing Blog](https://testing.googleblog.com/2021/04/mutation-testing.html) | Mutate changed code in code review; filter and rank candidates. Reported use by more than 24,000 developers on more than 1,000 projects. | Strong precedent for a scoped PR check, **not** proof that a diff score equals a global score. |
| [StrykerJS incremental mode](https://stryker-mutator.io/docs/stryker-js/incremental/) | Carry forward prior verdicts when mutant and relevant test evidence match. Still performs a clean dry run. Documents environment, snapshot and static-mutant limitations. | A design reference, not a Python replacement. Test bodies alone are not all the inputs. |
| [PIT incremental analysis](https://pitest.org/quickstart/incremental_analysis/) | Tracks class/test history and prioritizes previous killing tests. Explicitly calls some reuse assumptions experimental or unproven for dependencies. | Fast prior-killer ordering is safer than silently carrying forward cross-revision verdicts; not a Python tool. |
| [Reddit: r/softwaretesting](https://www.reddit.com/r/softwaretesting/comments/mz63br/mutation_testing/) | A commenter identifying as a Stryker maintainer recommended periodic/nightly reports rather than blocking on every run. Others warned that purely manual runs get forgotten. | Automate scheduled reporting and assign ownership; anecdote, not a measured result for this repo. |
| [Hacker News practitioner discussion](https://news.ycombinator.com/item?id=39407828) | Developers describe full runs as too slow for interactive feedback and suggest a continuous/daily sweep plus changed-code checks. | Corroborates the cadence tradeoff; the timings are not transferable. |
| [pytest-gremlins docs](https://pytest-gremlins.readthedocs.io/en/latest/) and [r/Python release discussion](https://www.reddit.com/r/Python/comments/1rbesbe/pytestgremlins_v130_a_fast_mutation_testing/) | Python pytest plugin with mutation switching, coverage-directed selection, parallelism and incremental verdicts. The [operator set](https://pytest-gremlins.readthedocs.io/en/latest/guide/operators/) differs; maintainers fixed a [stale-verdict invalidation bug](https://github.com/mikelane/pytest-gremlins/issues/867). | Worth an isolated comparison; upstream speed claims and a greener percentage do not prove equal detection on Home Assistant. |
| [Cosmic Ray](https://cosmic-ray.readthedocs.io/en/latest/tutorials/intro/index.html) | Resumable SQLite session; the docs require reinitializing after source/test changes. | Good for same-snapshot resumption, no demonstrated speed win over mutmut’s relevant-test selection here. |

## Options, in order

### 1. Reuse an exact, complete result without changing the gate

- **Local:** one immutable snapshot for preflight and pre-push. Have the hook verify the existing full report when the pushed inputs and environment match; otherwise run the clean gate. A different platform is not an exact match. An interrupted run may resume within that same sealed snapshot, but cannot supply a passing report until complete. Do not remove the hook or silently skip a failing run.
- **GitHub:** keep the full mutation gate on the actual integration tree tested for merge. For a `main` run, accept a complete passing report only from the expected trusted workflow and successful run, using the *evaluated* tree or an equivalent content fingerprint—not the PR head SHA guessed from the API. Require the exact Python patch version, resolved dependency set, runner image/OS/architecture or a pinned execution image, test and runner configuration, and score rules. If the merge tree, toolchain, provenance, report or verdict inventory differs, run clean. Limit report provenance to eligible reviewed/merge-queue runs; a writable PR cache or attached JSON is not an attestation. [GitHub’s cache scope](https://docs.github.com/en/actions/reference/workflows-and-actions/dependency-caching#restrictions-for-accessing-a-cache) prevents `main` from restoring PR merge-ref caches with an ordinary cache lookup. Use verified workflow artifacts if implementing cross-event reuse, and do not restore executable copies of `mutants/` across revisions.
- **Impact:** expected to avoid about **44 minutes of local push delay** when an already-verified snapshot is identical, and eliminate the full mutation portion of a matching `main` run (about **204–209 runner-minutes** in the two measured examples). PR wall time stays roughly unchanged. These are potential avoided runs, not measured savings. Keep the existing local parity policy; never treat a hosted result as a substitute for the local gate.

### 2. Scope ordinary PRs; keep full runs where they matter

Use [mutmut 3.9.0’s name selectors](https://github.com/boxed/mutmut/tree/3.9.0) with a fresh inventory to mutate changed functions and affected callers, with a conservative dependency closure. Keep all relevant tests; do not pair touched source files with only same-named tests. **Full fallback:** test and fixture edits (including test-only PRs), shared helpers/constants or initialization, dependencies, mutation configuration, workflow/scorer changes, an ambiguous rename/deletion or empty/unmapped selection, and high-risk BLE transport, wire writes, security and persistent-state changes. A full fallback can become more selective later only with evidence from shadow runs. Report scoped counts as scoped, not as the global score, and fail if a selected mutant has no verdict. Keep a scheduled full audit and require a passing full result for the exact release/deployment tree.

Illustration: selecting only the seven changed production modules in PR #49 would have included **2,669 of 5,297** mutants, about 50%. That PR also touched five test files and schedule persistence and wire code; it should **fall back to full**. That is a population count, not a time projection. If every change deploys immediately, moving full mutation to “before deploy” improves early feedback but does not reduce total work unless the evidence is reused or releases are batched. Do not assume nightly is cheaper: at roughly 200 runner-minutes per full run, seven nightly runs cost about 1,400 runner-minutes per week before PR checks. Start with a cadence that matches actual merge/deploy volume.

### 3. Benchmark improvements without changing what counts

Use three small, reproducible slices: `protocol.py` codecs, `schedule_keeper.py` async persistence and a bounded `link.py` reconnect selection. Compare pinned mutmut with a candidate pytest-gremlins version under the same Python 3.14/HA environment. Run cold and warm, compare genuinely similar faults and known regression probes, record tool errors, timeouts, memory and elapsed/runner time, and exercise an edit to a fixture to verify old verdicts are not carried forward. The current tool already avoids many unrelated tests and has local resume support; its bundled test selection and dependency/fixture invalidation are not a proof of safe shared incremental reuse. Do not switch for a headline speedup with fewer or different operators. Profile slow fixtures and timeouts before adjusting parallelism or isolation. Lowering `max_stack_depth`, filtering mutation operators, or replacing assertion checks with line coverage can run faster **by looking at less**; none is a drop-in optimization.

## Acceptance before changing the workflow

1. Start with same-input reuse. In disposable snapshots prove a valid complete report is accepted, a missing/partial report is rejected, and changes to code, a nested fixture, the toolchain and the exception list force a clean run. Verify artifact provenance and use the exact checked-out integration tree on both events. Do not confuse a skipped job with a passing required check.
2. Compare candidate vs. existing policy on at least 10 representative runs, including a test-only weakening, cross-module behaviour, and a dependency/config change. Shadow scoped decisions against clean full results; require no missed unexpected survivors in the sample and publish any missed cases, not only speed. Test PR, `main`, `merge_group` when used, plus docs-only and cancellation behaviour on a non-protected test branch before rollout.
3. Compare median and slow-end PR wall time, total runner-minutes, local pre-push delay, reuse hit rate, and verdict/timeout breakdown. Keep scheduled and release audit results visible.

## Implementation and bounded engine comparison

The local gate validates a committed tree in a temporary archive and reuses a complete local proof only on exact identity. Hosted runs report potential reuse from an approved same-repository PR and compare the six shard environment stamps with the evaluated merge tree and environment. The hosted report is advisory: a PR can influence its own workflow artifacts, so it cannot replace the authoritative six-shard score. Weekly and manual runs execute clean. PR scope projections report omitted unexpected survivors without running a duplicate matrix. A hosted trust-boundary validation and ten representative shadow runs are required before narrowing anything.

The isolated comparison used mutmut 3.9.0, pytest-gremlins 1.15.1, CPython 3.14.11, the same selected pytest tests and two workers for each engine. Mutmut selected a function, while pytest-gremlins targeted the containing file; the mutant inventories are not equivalent. The reported RSS is process high-water, not aggregate worker memory.

| Slice | mutmut cold / warm (s) | pytest-gremlins cold / warm (s) | Cold peak RSS (MiB), mutmut / pytest-gremlins |
|---|---:|---:|---:|
| Schedule codec | 22.06 / 16.78 | timeout / timeout | 497.3 / 251.7 |
| Schedule storage flush | 13.84 / 8.83 | 48.56 / 4.38 | 499.7 / 249.4 |
| BLE reconnect settling | 15.64 / 10.92 | timeout / timeout | 502.2 / 245.9 |

Timeout was capped at 55 seconds per command. The storage warm run reused all 42 candidate verdicts, including its 40 survivors. A separate helper-only comparison changed one previously killed candidate mutant to a survivor; warm and forced-cold results agreed in that probe. This does not establish a safe general cache policy or equal fault detection. Retain mutmut.
