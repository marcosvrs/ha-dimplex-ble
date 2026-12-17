"""Run one planned mutmut shard, resuming only from an exact-input checkpoint."""

import argparse
import contextlib
import hashlib
import json
import os
import signal
import subprocess
import sys
import tempfile
from pathlib import Path

from local_mutation_gate import environment, fingerprint, reuse_environment_is_safe
from mutation_plan import generate_inventory, is_terminal_verdict, load_plan
from mutmut.configuration import get_mutants_dir


def checkpoint_key(
    tree: str, plan_digest: str, shard: int, env: dict[str, str]
) -> str | None:
    names = ("GITHUB_RUN_ID", "ImageOS", "ImageVersion", "RUNNER_ARCH")
    if (
        not all(os.environ.get(name) for name in names)
        or not reuse_environment_is_safe()
    ):
        return None
    try:
        runtime = fingerprint(tree, env)
    except (OSError, ValueError) as error:
        print(f"Shard checkpoint unavailable: {error}", file=sys.stderr)
        return None
    inputs = [runtime, plan_digest, shard, *(os.environ[name] for name in names)]
    return hashlib.sha256(
        json.dumps(inputs, separators=(",", ":")).encode()
    ).hexdigest()


def load_checkpoint(path: Path, key: str, owned: set[str]) -> dict[str, int]:
    """Reject the entire checkpoint if its identity or any verdict is invalid."""
    try:
        data = json.loads(path.read_text())
    except OSError, ValueError:
        return {}
    if (
        not isinstance(data, dict)
        or set(data) != {"key", "verdicts"}
        or data["key"] != key
        or not isinstance(data["verdicts"], dict)
    ):
        return {}
    verdicts = data["verdicts"]
    if any(
        key not in owned or not is_terminal_verdict(code)
        for key, code in verdicts.items()
    ):
        return {}
    return verdicts


def save_checkpoint(path: Path, key: str, verdicts: dict[str, int]) -> None:
    with tempfile.NamedTemporaryFile(
        mode="w", dir=path.parent, delete=False
    ) as pending:
        json.dump({"key": key, "verdicts": verdicts}, pending, sort_keys=True)
    Path(pending.name).replace(path)


def run_mutmut(pending: set[str], env: dict[str, str], seconds: int) -> None:
    if not pending:
        return  # mutmut interprets no selectors as the entire inventory.
    process = subprocess.Popen(
        [sys.executable, "-m", "mutmut", "run", *sorted(pending)],
        env=env,
        start_new_session=True,
    )
    try:
        status = process.wait(timeout=seconds)
    except subprocess.TimeoutExpired, KeyboardInterrupt:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(process.pid, signal.SIGINT)
        with contextlib.suppress(subprocess.TimeoutExpired):
            process.wait(timeout=10)
        with contextlib.suppress(ProcessLookupError):
            os.killpg(process.pid, signal.SIGKILL)
        process.wait()
        raise
    # mutmut can use exit 1 for an early clean-test failure as well as a
    # survivor. Only explicit, complete verdicts allow a shard to pass.
    if status not in (0, 1):
        raise RuntimeError(f"mutmut infrastructure failed with exit status {status}")


def read_meta(path: Path, ids: set[str]) -> dict:
    data = json.loads(path.read_text())
    if (
        not isinstance(data, dict)
        or not isinstance(data.get("exit_code_by_key"), dict)
        or data["exit_code_by_key"].keys() != ids
    ):
        raise ValueError(f"Mutation inventory changed in {path}")
    return data


def clean_tree() -> str:
    status = subprocess.check_output(
        [
            "git",
            "status",
            "--porcelain",
            "--untracked-files=all",
            "--",
            ".",
            ":(exclude,top)plan/",
            ":(exclude,top)checkpoints/",
        ],
        text=True,
    )
    if status:
        raise ValueError("a mutation shard needs an unmodified checkout")
    return subprocess.check_output(
        ["git", "rev-parse", "HEAD^{tree}"], text=True
    ).strip()


def run_shard(
    plan_path: Path, shard: int, checkpoint_in: Path, checkpoint_out: Path, seconds: int
) -> None:
    tree = clean_tree()
    plan = load_plan(plan_path)
    if not 1 <= shard <= len(plan):
        raise ValueError(f"--shard must be between 1 and {len(plan)}")
    root = get_mutants_dir()
    if root.exists():
        raise ValueError(f"a mutation shard needs a fresh {root}/ directory")
    inventory = generate_inventory()
    if {key for group in plan for key in group} != set().union(*inventory.values()):
        raise ValueError("plan does not exactly cover the generated mutant inventory")
    owned = set(plan[shard - 1])
    digest = hashlib.sha256(plan_path.read_bytes()).hexdigest()
    env = environment()
    key = checkpoint_key(tree, digest, shard, env)
    verdicts = load_checkpoint(checkpoint_in, key, owned) if key else {}
    pending = owned - verdicts.keys()
    print(f"Shard {shard}: {len(pending)} to run, {len(verdicts)} resumed", flush=True)

    interrupted = False
    try:
        run_mutmut(pending, env, seconds)
    except subprocess.TimeoutExpired, KeyboardInterrupt:
        interrupted = True

    if (
        not interrupted
        and {p.relative_to(root).as_posix() for p in root.rglob("*.meta")}
        != inventory.keys()
    ):
        raise ValueError("mutmut produced a different set of metadata files")
    for name, ids in inventory.items():
        try:
            exits = read_meta(root / name, ids)["exit_code_by_key"]
        except OSError, ValueError:
            if not interrupted:
                raise
            # Interrupted writes may leave a single truncated file. Keep the
            # proven results from other files and rerun that file's mutants.
            continue
        for mutant in pending & ids:
            code = exits[mutant]
            if is_terminal_verdict(code):
                verdicts[mutant] = code

    if key and verdicts:
        # Also keep complete verdicts if GitHub cannot publish the shard.
        save_checkpoint(checkpoint_out, key, verdicts)
    missing = len(owned) - len(verdicts)
    if interrupted or missing:
        raise RuntimeError(
            f"Shard {shard} incomplete: {missing} missing, {len(verdicts)} judged"
        )

    if pending != owned:
        saved = owned - pending
        for name, ids in inventory.items():
            if resumed := ids & saved:
                path = root / name
                meta = read_meta(path, ids)
                meta["exit_code_by_key"].update(
                    (mutant, verdicts[mutant]) for mutant in resumed
                )
                path.write_text(json.dumps(meta, indent=4))
    (root / "mutation-plan.sha256").write_text(digest + "\n")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--plan", required=True, type=Path)
    parser.add_argument("--shard", required=True, type=int)
    parser.add_argument("--checkpoint-in", required=True, type=Path)
    parser.add_argument("--checkpoint-out", required=True, type=Path)
    parser.add_argument("--deadline-seconds", required=True, type=int)
    args = parser.parse_args()
    if args.deadline_seconds <= 0:
        parser.error("--deadline-seconds must be positive")
    try:
        run_shard(
            args.plan,
            args.shard,
            args.checkpoint_in,
            args.checkpoint_out,
            args.deadline_seconds,
        )
    except (OSError, ValueError, RuntimeError) as error:
        print(error, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
