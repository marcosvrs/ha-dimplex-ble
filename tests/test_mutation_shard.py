import importlib
import json
from pathlib import Path

import pytest


@pytest.fixture
def shard(monkeypatch, tmp_path):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "scripts"))
    worker = importlib.import_module("run_mutation_shard")
    ids = tuple(
        f"custom_components.dimplex_ble.example.x_f__mutmut_{i}" for i in range(1, 8)
    )
    plan = tmp_path / "plan.json"
    plan.write_text(
        json.dumps({"version": 1, "shards": [ids[:2], *((item,) for item in ids[2:])]})
    )
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(worker, "clean_tree", lambda: "tree")
    monkeypatch.setattr(worker, "fingerprint", lambda tree, env: tree)
    monkeypatch.setattr(worker, "reuse_environment_is_safe", lambda: True)
    monkeypatch.setenv("GITHUB_RUN_ID", "125")
    monkeypatch.setenv("ImageOS", "ubuntu24")
    monkeypatch.setenv("ImageVersion", "20261211.0")
    monkeypatch.setenv("RUNNER_ARCH", "X64")

    def generate():
        root = worker.get_mutants_dir()
        root.mkdir()
        inventory = {"one.meta": {ids[0]}, "two.meta": set(ids[1:])}
        for name, members in inventory.items():
            (root / name).write_text(
                json.dumps({"exit_code_by_key": dict.fromkeys(members)})
            )
        return inventory

    monkeypatch.setattr(worker, "generate_inventory", generate)
    return worker, plan, ids, tmp_path / "state.json"


def test_deadline_saves_intact_progress_and_retry_runs_only_missing(shard, monkeypatch):
    worker, plan, ids, checkpoint = shard
    first, second = ids[:2]
    first_run = Path("original")
    monkeypatch.setattr(worker, "get_mutants_dir", lambda: first_run)

    def interrupted(pending, env, seconds):
        assert pending == {first, second}
        (first_run / "one.meta").write_text(
            json.dumps({"exit_code_by_key": {first: 1}})
        )
        (first_run / "two.meta").write_text('{"exit_code_by_key":')
        raise worker.subprocess.TimeoutExpired("mutmut", seconds)

    monkeypatch.setattr(worker, "run_mutmut", interrupted)
    with pytest.raises(RuntimeError, match="1 missing, 1 judged"):
        worker.run_shard(plan, 1, checkpoint, checkpoint, 1)
    assert not (first_run / "mutation-plan.sha256").exists()

    retry = Path("retry")
    monkeypatch.setattr(worker, "get_mutants_dir", lambda: retry)

    def completed(pending, env, seconds):
        assert pending == {second}
        (retry / "two.meta").write_text(
            json.dumps({"exit_code_by_key": dict.fromkeys(ids[1:]) | {second: -24}})
        )

    monkeypatch.setattr(worker, "run_mutmut", completed)
    worker.run_shard(plan, 1, checkpoint, checkpoint, 1)
    assert json.loads((retry / "one.meta").read_text())["exit_code_by_key"] == {
        first: 1
    }
    assert (
        json.loads((retry / "two.meta").read_text())["exit_code_by_key"][second] == -24
    )
    assert (retry / "mutation-plan.sha256").is_file()

    # A results-upload failure after a successful retry must not run tests again.
    publish_retry = Path("publish-retry")
    monkeypatch.setattr(worker, "get_mutants_dir", lambda: publish_retry)

    def no_missing(pending, env, seconds):
        assert not pending

    monkeypatch.setattr(worker, "run_mutmut", no_missing)
    worker.run_shard(plan, 1, checkpoint, checkpoint, 1)
    merged = {}
    for name in ("one.meta", "two.meta"):
        merged.update(json.loads((publish_retry / name).read_text())["exit_code_by_key"])
    assert merged[first] == 1
    assert merged[second] == -24
    assert (publish_retry / "mutation-plan.sha256").is_file()


@pytest.mark.parametrize(
    "invalid", ["plan", "tree", "runner", "run", "foreign", "bool"]
)
def test_retry_discards_checkpoints_that_do_not_prove_its_exact_inputs(
    shard, monkeypatch, invalid
):
    worker, plan, ids, checkpoint = shard
    root = Path("mutants")
    monkeypatch.setattr(worker, "get_mutants_dir", lambda: root)
    key = worker.checkpoint_key(
        "tree",
        worker.hashlib.sha256(plan.read_bytes()).hexdigest(),
        1,
        worker.environment(),
    )
    assert key
    codes = {ids[0]: 1}
    if invalid == "plan":
        plan.write_bytes(plan.read_bytes() + b"\n")
    elif invalid == "tree":
        monkeypatch.setattr(worker, "clean_tree", lambda: "other-tree")
    elif invalid == "runner":
        monkeypatch.setenv("ImageVersion", "other-image")
    elif invalid == "run":
        monkeypatch.setenv("GITHUB_RUN_ID", "126")
    elif invalid == "foreign":
        codes[ids[2]] = 1
    else:
        codes[ids[0]] = True
    worker.save_checkpoint(checkpoint, key, codes)
    pending_sets = []
    monkeypatch.setattr(
        worker, "run_mutmut", lambda pending, *_args: pending_sets.append(pending)
    )
    with pytest.raises(RuntimeError, match="2 missing, 0 judged"):
        worker.run_shard(plan, 1, checkpoint, checkpoint, 1)
    assert pending_sets == [set(ids[:2])]
    assert not (root / "mutation-plan.sha256").exists()
