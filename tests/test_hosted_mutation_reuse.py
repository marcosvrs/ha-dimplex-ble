import importlib
import json
from io import BytesIO
from pathlib import Path
from zipfile import ZipFile

import pytest


@pytest.fixture
def gates(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "scripts"))
    return tuple(
        importlib.import_module(name)
        for name in ("local_mutation_gate", "hosted_mutation_reuse", "mutation_shadow")
    )


def proof():
    return {
        "key": "evaluated-tree-and-environment",
        "stats": {"total": 2, "killed": 1, "timeout": 1, "survived": 0},
        "verdicts": {"first": 1, "second": -24},
    }


@pytest.mark.parametrize("invalid", ["tree", "missing", "unchecked", "survivor", None])
def test_local_proof_must_cover_the_exact_inputs_with_no_unexpected_survivors(
    gates, invalid
):
    local, _, _ = gates
    report = proof()
    if invalid == "tree":
        report["key"] = "different-inputs"
    elif invalid == "missing":
        del report["verdicts"]["second"]
    elif invalid == "unchecked":
        report["verdicts"]["second"] = None
    elif invalid == "survivor":
        report["verdicts"]["second"] = 0
        report["stats"].update(timeout=0, survived=1)
    assert local.result_valid(report, "evaluated-tree-and-environment") is (
        invalid is None
    )


@pytest.mark.parametrize(
    "invalid",
    [
        "fork",
        "unreviewed-head",
        "old-attempt",
        "other-workflow",
        "incomplete-jobs",
        "trusted-input-change",
        "missing-association",
        "untrusted-reviewer",
        "late-approval",
        "outstanding-request",
        "unknown-association",
        None,
    ],
)
def test_hosted_reuse_is_only_an_advisory_for_reviewed_same_repo_complete_reports(
    gates, monkeypatch, invalid
):
    _, hosted, _ = gates
    repo = {"full_name": "owner/repo"}
    head = {
        "ref": "branch",
        "sha": "reviewed",
        "repo": {"full_name": "fork/repo"} if invalid == "fork" else repo,
    }
    pr = {
        "merge_commit_sha": "merged",
        "merged_at": "2026-01-02T00:00:00Z",
        "number": 19,
        "base": {"ref": "main", "repo": repo},
        "head": head,
    }
    run = {
        "id": 80,
        "path": ".github/workflows/other.yml"
        if invalid == "other-workflow"
        else ".github/workflows/ci.yml",
        "head_repository": repo,
        "head_sha": "reviewed",
        "head_branch": "branch",
        "event": "pull_request",
        "conclusion": "success",
        "pull_requests": []
        if invalid == "missing-association"
        else [{"number": 20 if invalid == "missing-association" else 19}],
        "run_attempt": 2,
    }

    report = proof()
    buffer = BytesIO()
    with ZipFile(buffer, "w") as archive:
        archive.writestr(hosted.REPORT, json.dumps(report))
    artifact = {
        "id": 21,
        "name": "hosted-mutation-report-1"
        if invalid == "old-attempt"
        else "hosted-mutation-report-2",
        "expired": False,
        "size_in_bytes": len(buffer.getvalue()),
    }
    association = {
        "untrusted-reviewer": "NONE",
        "unknown-association": "UNKNOWN",
    }.get(invalid, "MEMBER")
    reviews = [
        {
            "state": "APPROVED",
            "user": {"id": 7},
            "author_association": association,
            "commit_id": "old" if invalid == "unreviewed-head" else "reviewed",
            "submitted_at": "2026-01-03T00:00:00Z"
            if invalid == "late-approval"
            else "2025-12-30T00:00:00Z",
        }
    ]
    if invalid == "outstanding-request":
        reviews.append(
            {
                "state": "CHANGES_REQUESTED",
                "user": {"id": 8},
                "author_association": "OWNER",
                "commit_id": "reviewed",
                "submitted_at": "2025-12-31T00:00:00Z",
            }
        )
    responses = {
        "commits/merged/pulls": [pr],
        "pulls/19/reviews?per_page=100": reviews,
        "actions/workflows/ci.yml/runs?event=pull_request&status=success&head_sha=reviewed": {
            "workflow_runs": [run],
            "total_count": 1,
        },
        "actions/runs/80/artifacts?name=hosted-mutation-report-2": {
            "artifacts": [artifact]
        },
        "actions/artifacts/21/zip": buffer.getvalue(),
        "actions/runs/80/attempts/2/jobs?per_page=100": {
            "jobs": []
            if invalid == "incomplete-jobs"
            else [
                {"name": f"Mutation testing (shard {shard})", "conclusion": "success"}
                for shard in range(1, 7)
            ]
            + [
                {"name": "Generate mutation plan", "conclusion": "success"},
                {"name": "Mutation score", "conclusion": "success"},
            ],
            "total_count": 0 if invalid == "incomplete-jobs" else 8,
        },
    }

    def api(path):
        value = responses[path.removeprefix("repos/owner/repo/")]
        return value if isinstance(value, bytes) else json.dumps(value).encode()

    monkeypatch.setattr(
        hosted.subprocess, "check_output", lambda *_args, **_kwargs: "parent\n"
    )
    monkeypatch.setattr(
        hosted.subprocess,
        "run",
        lambda *_args, **_kwargs: __import__("subprocess").CompletedProcess(
            [], 1 if invalid == "trusted-input-change" else 0
        ),
    )
    monkeypatch.setattr(hosted, "api", api)
    monkeypatch.setattr(
        hosted,
        "successful_run_uses_trusted_logic",
        lambda *_: invalid != "incomplete-jobs",
    )
    assert hosted.reusable(
        "owner/repo", "merged", report["key"] if invalid is None else proof()["key"]
    ) is (invalid is None)


def test_review_approval_requires_premerge_trusted_association_and_no_request(gates):
    _, hosted, _ = gates
    valid = {
        "state": "APPROVED",
        "user": {"id": 1},
        "author_association": "OWNER",
        "commit_id": "head",
        "submitted_at": "2025-01-01T00:00:00Z",
    }
    assert hosted.approved([valid], "head", "2025-01-02T00:00:00Z")
    assert not hosted.approved([valid], "head", "2024-12-31T00:00:00Z")
    assert not hosted.approved(
        [
            valid,
            {
                "state": "CHANGES_REQUESTED",
                "user": {"id": 2},
                "author_association": "COLLABORATOR",
                "commit_id": "head",
                "submitted_at": "2025-01-01T12:00:00Z",
            },
        ],
        "head",
        "2025-01-02T00:00:00Z",
    )
    unknown = {**valid, "author_association": None}
    assert not hosted.approved([unknown], "head", "2025-01-02T00:00:00Z")


def test_review_approval_is_vetoed_by_latest_earlier_head_change_request(gates):
    _, hosted, _ = gates
    approved = {
        "state": "APPROVED",
        "user": {"id": 1},
        "author_association": "OWNER",
        "commit_id": "head",
        "submitted_at": "2025-01-02T00:00:00Z",
    }
    earlier_head_request = {
        "state": "CHANGES_REQUESTED",
        "user": {"id": 2},
        "author_association": "COLLABORATOR",
        "commit_id": "previous-head",
        "submitted_at": "2025-01-01T00:00:00Z",
    }
    assert not hosted.approved(
        [earlier_head_request, approved], "head", "2025-01-03T00:00:00Z"
    )
    withdrawn = {
        **earlier_head_request,
        "state": "DISMISSED",
        "submitted_at": "2025-01-02T12:00:00Z",
    }
    assert hosted.approved(
        [earlier_head_request, withdrawn, approved],
        "head",
        "2025-01-03T00:00:00Z",
    )


@pytest.mark.parametrize(
    "change", ["reports", "tests", "nested-fixture", "config", "ota-caller", "deleted"]
)
def test_shadow_falls_back_when_changes_can_affect_other_verdicts(gates, change):
    _, _, shadow = gates
    calendar = shadow.PACKAGE / "calendar.py"
    changes = [("M", calendar)]
    sources = {"calendar": "", "diagnostics": "def load():\n    from . import calendar"}
    if change in ("tests", "nested-fixture", "config"):
        changes.append(
            (
                "M",
                Path(
                    {
                        "tests": "tests/test_calendar.py",
                        "nested-fixture": "tests/fakes/heater.py",
                        "config": "pyproject.toml",
                    }[change]
                ),
            )
        )
    elif change == "ota-caller":
        sources["ota"] = "from .diagnostics import load"
    elif change == "deleted":
        changes = [("D", calendar)]
    assert shadow.scope(changes, sources) == (
        {"calendar", "diagnostics"} if change == "reports" else None
    )


def test_shadow_reports_full_gate_survivors_outside_the_proposed_scope(
    gates, monkeypatch, tmp_path
):
    _, _, shadow = gates
    monkeypatch.chdir(tmp_path)
    shadow.PACKAGE.mkdir(parents=True)
    results = Path("mutants") / shadow.PACKAGE
    results.mkdir(parents=True)
    for module, key, verdict in (
        ("calendar", "selected.killed", 1),
        ("protocol", "unselected.survived", 0),
    ):
        (shadow.PACKAGE / f"{module}.py").touch()
        (results / f"{module}.py.meta").write_text(
            json.dumps({"exit_code_by_key": {key: verdict}})
        )
    monkeypatch.setattr(shadow.sys, "argv", ["mutation_shadow.py", "base"])
    monkeypatch.setattr(
        shadow.subprocess,
        "check_output",
        lambda _: b"M\0custom_components/dimplex_ble/calendar.py\0",
    )
    assert shadow.main() == 0
    report = json.loads(Path("mutation-shadow.json").read_text())
    assert report["selected_modules"] == ["calendar"]
    assert report["scoped_mutants"] == 1
    assert report["missed_unexpected_survivors"] == ["unselected.survived"]
