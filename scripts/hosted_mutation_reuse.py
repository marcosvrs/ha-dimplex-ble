"""Report advisory mutation proof candidates; never authorize skipping gates."""

import importlib.metadata
import json
import os
import platform
import subprocess
import sys
import zipfile
from io import BytesIO
from pathlib import Path

from local_mutation_gate import result_valid

REPORT = "hosted-mutation-report.json"
STAMP = "mutation-environment.json"
TRUSTED_PATHS = (
    ".github/workflows",
    "scripts/hosted_mutation_reuse.py",
    "scripts/local_mutation_gate.py",
    "scripts/check_mutation_score.py",
    "scripts/merge_mutation_results.py",
    "scripts/mutation_plan.py",
    "scripts/run_mutation_shard.py",
    "scripts/run_mutation_testing.sh",
    "requirements-test.txt",
    "pyproject.toml",
)


def environment(tree: str | None = None) -> str:
    image = [os.environ[name] for name in ("ImageOS", "ImageVersion", "RUNNER_ARCH")]
    if not all(image):
        raise ValueError("missing runner image identity")
    packages = sorted(
        (dist.metadata["Name"].lower(), dist.version)
        for dist in importlib.metadata.distributions()
    )
    if tree is None:
        tree = subprocess.check_output(
            ["git", "rev-parse", "HEAD^{tree}"], text=True
        ).strip()
    return json.dumps([tree, platform.platform(), sys.version, image, packages])


def seal(shards: Path) -> None:
    key = environment()
    stamps = list(shards.glob(f"*/{STAMP}"))
    if len(stamps) != 6 or any(path.read_text() != key for path in stamps):
        raise ValueError("shard environments differ; cannot reuse this run")
    stats = json.loads(Path("mutants/mutmut-cicd-stats.json").read_text())
    verdicts = {}
    for path in Path("mutants").rglob("*.meta"):
        verdicts.update(json.loads(path.read_text())["exit_code_by_key"])
    report = {"key": key, "stats": stats, "verdicts": verdicts}
    if not result_valid(report, key):
        raise ValueError("incomplete mutation verdicts")
    Path(REPORT).write_text(json.dumps(report))


def api(path: str) -> bytes:
    return subprocess.check_output(["gh", "api", path], timeout=15)


def approved(reviews: list[dict], head: str, merged_at: str) -> bool:
    latest = {}
    try:
        for review in reviews:
            if review["state"] not in {"APPROVED", "CHANGES_REQUESTED", "DISMISSED"}:
                continue
            submitted_at = review.get("submitted_at")
            if not submitted_at or submitted_at > merged_at:
                continue
            user = review["user"]
            if user.get("type") == "Bot" or review.get("author_association") not in {
                "OWNER",
                "MEMBER",
                "COLLABORATOR",
            }:
                continue
            reviewer_id = user["id"]
            previous = latest.get(reviewer_id)
            if previous is None or submitted_at >= previous["submitted_at"]:
                latest[reviewer_id] = review
        states = {review["state"] for review in latest.values()}
        exact_head_approval = any(
            review["state"] == "APPROVED" and review.get("commit_id") == head
            for review in latest.values()
        )
    except KeyError, TypeError:
        return False
    return exact_head_approval and "CHANGES_REQUESTED" not in states


def successful_run_uses_trusted_logic(run: dict, repo: str) -> bool:
    """Check observable completeness; the producer/artifact is not trusted."""
    if run.get("event") != "pull_request" or run.get("conclusion") != "success":
        return False
    head_sha = run.get("head_sha")
    if not head_sha or run.get("head_repository", {}).get("full_name") != repo:
        return False
    jobs = json.loads(
        api(
            f"repos/{repo}/actions/runs/{run['id']}/attempts/{run['run_attempt']}/jobs?per_page=100"
        )
    )
    expected = {
        "Generate mutation plan",
        *(f"Mutation testing (shard {n})" for n in range(1, 7)),
        "Mutation score",
    }
    successful = {
        job.get("name")
        for job in jobs.get("jobs", [])
        if job.get("conclusion") == "success"
    }
    return (
        jobs.get("total_count") == len(jobs.get("jobs", [])) and expected <= successful
    )


def reusable(repo: str, sha: str, key: str) -> bool:
    root = f"repos/{repo}"
    candidate = subprocess.check_output(
        ["git", "rev-parse", "--verify", f"{sha}^"], text=True
    ).strip()
    changed = subprocess.run(
        ["git", "diff", "--quiet", candidate, sha, "--", *TRUSTED_PATHS],
        check=False,
    )
    if changed.returncode != 0:
        return False
    pulls = json.loads(api(f"{root}/commits/{sha}/pulls"))
    for pr in pulls:
        if not (
            pr.get("merge_commit_sha") == sha
            and pr.get("merged_at")
            and pr.get("base", {}).get("ref") == "main"
            and pr.get("base", {}).get("repo", {}).get("full_name") == repo
            and pr.get("head", {}).get("repo", {}).get("full_name") == repo
            and pr.get("head", {}).get("sha")
        ):
            continue
        head = pr["head"]["sha"]
        number = pr["number"]
        reviews = json.loads(api(f"{root}/pulls/{number}/reviews?per_page=100"))
        if len(reviews) >= 100 or not approved(reviews, head, pr["merged_at"]):
            continue
        runs = json.loads(
            api(
                f"{root}/actions/workflows/ci.yml/runs?event=pull_request&status=success&head_sha={head}"
            )
        )
        if runs.get("total_count") != len(runs.get("workflow_runs", [])):
            continue
        for run in runs["workflow_runs"]:
            if not (
                run.get("path") == ".github/workflows/ci.yml"
                and run.get("event") == "pull_request"
                and run.get("conclusion") == "success"
                and run.get("head_sha") == head
                and run.get("head_branch") == pr["head"]["ref"]
                and run.get("head_repository", {}).get("full_name") == repo
                and run.get("pull_requests")
                and any(p.get("number") == number for p in run["pull_requests"])
                and successful_run_uses_trusted_logic(run, repo)
            ):
                continue
            name = f"hosted-mutation-report-{run['run_attempt']}"
            artifacts = json.loads(
                api(f"{root}/actions/runs/{run['id']}/artifacts?name={name}")
            )
            for artifact in artifacts.get("artifacts", []):
                if (
                    artifact.get("name") != name
                    or artifact.get("expired")
                    or not 0 < artifact.get("size_in_bytes", 0) < 2_000_000
                ):
                    continue
                with zipfile.ZipFile(
                    BytesIO(api(f"{root}/actions/artifacts/{artifact['id']}/zip"))
                ) as archive:
                    if archive.namelist() != [REPORT]:
                        continue
                    if archive.getinfo(REPORT).file_size > 2_000_000:
                        continue
                    if result_valid(json.loads(archive.read(REPORT)), key):
                        print(
                            f"Would reuse advisory full mutation report from reviewed PR #{number}, run {run['id']}; all six shards still run"
                        )
                        return True
    return False


def main() -> int:
    action = sys.argv[1]
    try:
        if action == "stamp":
            Path("mutants", STAMP).write_text(environment())
        elif action == "seal":
            seal(Path("shards"))
        elif action == "check":
            sha = sys.argv[2] if len(sys.argv) > 2 else os.environ["GITHUB_SHA"]
            if not reusable(os.environ["GITHUB_REPOSITORY"], sha, environment()):
                print(
                    "No advisory reuse candidate; full mutation gate remains required."
                )
    except (
        OSError,
        KeyError,
        TypeError,
        ValueError,
        subprocess.SubprocessError,
        zipfile.BadZipFile,
    ) as error:
        print(f"Mutation evidence {action}: {error}", file=sys.stderr)
        return int(action != "check")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
