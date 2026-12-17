import hashlib
import importlib
import json
from pathlib import Path

import pytest


@pytest.mark.parametrize(
    "invalid", [None, "wrong-owner", "duplicate", "missing", "wrong-plan", "bool"]
)
def test_only_complete_results_from_the_assigned_shards_reach_scoring(
    tmp_path, monkeypatch, capsys, invalid
):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "scripts"))
    merge = importlib.import_module("merge_mutation_results")
    monkeypatch.chdir(tmp_path)

    source = Path("custom_components/dimplex_ble/example.py")
    source.parent.mkdir(parents=True)
    source.touch()
    ids = [
        f"custom_components.dimplex_ble.example.x_example__mutmut_{i}"
        for i in range(1, 7)
    ]
    plan = Path("mutation-plan.json")
    plan.write_text(json.dumps({"version": 1, "shards": [[key] for key in ids]}))
    digest = hashlib.sha256(plan.read_bytes()).hexdigest()
    actual = [1, -24, 0, 1, 1, 1]
    for i, key in enumerate(ids):
        root = Path("shards") / f"mutation-shard-{i + 1}"
        meta = root / source.with_suffix(".py.meta")
        meta.parent.mkdir(parents=True)
        codes = dict.fromkeys(ids)
        codes[key] = actual[i]
        if invalid == "wrong-owner" and i < 2:
            codes[key] = None
            codes[ids[1 - i]] = 1
        elif invalid == "duplicate" and i == 0:
            codes[ids[1]] = 1
        elif invalid == "missing" and i == 0:
            codes[key] = None
        elif invalid == "bool" and i == 0:
            codes[key] = True
        meta.write_text(json.dumps({"exit_code_by_key": codes}))
        (root / "mutation-plan.sha256").write_text(
            "wrong" if invalid == "wrong-plan" and i == 0 else digest
        )

    result = merge.main(["merge", str(plan), "shards"])
    if invalid:
        assert result == 1
        assert not Path("mutants").exists()
        assert "Cannot merge mutation results" in capsys.readouterr().err
        return

    assert result == 0
    merged = json.loads((Path("mutants") / source.with_suffix(".py.meta")).read_text())
    assert merged["exit_code_by_key"] == dict(zip(ids, actual, strict=True))
