"""Run or reuse the full local mutation gate for an immutable Git tree."""

import argparse
import hashlib
import importlib.metadata
import json
import os
import platform
import shutil
import signal
import stat
import subprocess
import sys
import tarfile
import tempfile
from collections.abc import Callable, Iterator
from contextlib import contextmanager, suppress
from pathlib import Path

from check_mutation_score import THRESHOLD, calculate_mutation_score

MUTATION_RUN_TIMEOUT_SECONDS = 6 * 60 * 60

ENVIRONMENT = {
    "PATH",
    "LANG",
    "LC_ALL",
    "LC_CTYPE",
    "SYSTEMROOT",
    "HOME",
    "TMPDIR",
    "TEMP",
    "TMP",
    "PYTHONHASHSEED",
    # Bound local mutmut workers if needed; the value is part of the proof key.
    "PYTHON_CPU_COUNT",
    "PYTHONNOUSERSITE",
    "TZ",
    "SSL_CERT_FILE",
    "SSL_CERT_DIR",
    "REQUESTS_CA_BUNDLE",
    "CURL_CA_BUNDLE",
}
UNSAFE_PYTHON_ENVIRONMENT = {
    "PYTHONHOME",
    "PYTHONPATH",
    "CONDA_PREFIX",
    "CONDA_DEFAULT_ENV",
}


def git(*args: str) -> str:
    return subprocess.check_output(["git", *args], text=True).strip()


def fingerprint(tree: str, env: dict[str, str]) -> str:
    digest = hashlib.sha256()
    digest.update(
        json.dumps(
            [
                tree,
                platform.platform(),
                platform.machine(),
                sys.implementation.name,
                sys.version,
                sys.executable,
                sys.prefix,
                sys.base_prefix,
                env,
            ],
            sort_keys=True,
        ).encode()
    )
    packages = sorted(
        importlib.metadata.distributions(),
        key=lambda dist: (dist.metadata["Name"].lower(), dist.version),
    )
    for dist in packages:
        digest.update(f"{dist.metadata['Name']}=={dist.version}\0".encode())
        direct = json.loads(dist.read_text("direct_url.json") or "{}")
        if direct.get("dir_info", {}).get("editable") or dist.files is None:
            raise ValueError(
                "mutation reuse requires noneditable, recorded dependencies"
            )
        for entry in sorted(dist.files):
            if entry.suffix == ".pyc":
                continue
            path = Path(dist.locate_file(entry))
            digest.update(f"{entry}\0".encode())
            if not path.exists():
                digest.update(b"missing\0")
            elif path.is_file():
                digest.update(file_hash(path))
            elif path.is_dir():
                digest.update(b"directory\0")
            else:
                raise ValueError(f"unsupported dependency file: {entry}")
    digest.update(file_hash(Path(sys.executable)))
    # Hash unrecorded importable/runtime inputs (notably .pth and
    # sitecustomize.py), while leaving generated caches out of the key.
    site_packages = sorted(
        {
            path.resolve()
            for entry in sys.path
            if entry
            for path in [Path(entry)]
            if path.is_dir()
            and (path == Path(sys.prefix) or Path(sys.prefix) in path.parents)
            and ("site-packages" in path.parts or "dist-packages" in path.parts)
        }
    )
    for site in site_packages:
        for path in sorted(site.rglob("*")):
            if (
                not path.is_file()
                or "__pycache__" in path.parts
                or path.suffix == ".pyc"
            ):
                continue
            relative = path.relative_to(site)
            if path.suffix in {".py", ".so", ".dylib", ".pyd"} or path.name.endswith(
                ".pth"
            ):
                digest.update(f"runtime:{relative}\0".encode())
                digest.update(file_hash(path))
    return digest.hexdigest()


def file_hash(path: Path) -> bytes:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").digest()


def result_valid(result: dict, key: str) -> bool:
    try:
        if result["key"] != key:
            return False
        verdicts = result["verdicts"]
        if not verdicts or any(
            type(value) is not int or value not in (0, 1, -24)
            for value in verdicts.values()
        ):
            return False
        stats = result["stats"]
        survivors = {name for name, value in verdicts.items() if value == 0}
        if (
            len(verdicts),
            sum(value == 1 for value in verdicts.values()),
            sum(value == -24 for value in verdicts.values()),
        ) != (stats["total"], stats["killed"], stats["timeout"]):
            return False
        return calculate_mutation_score(stats, survivors)[1] >= THRESHOLD
    except AttributeError, KeyError, TypeError, ValueError:
        return False


def normalized_path(value: str) -> str:
    """Canonicalize the command search path used and hashed by the gate."""
    parts = value.split(os.pathsep)
    venv_bin = str(Path(sys.prefix).resolve() / "bin")
    while parts and Path(parts[0]).resolve() == Path(venv_bin):
        parts.pop(0)
    normalized = [venv_bin, *parts]
    if not parts:
        return os.pathsep.join(normalized)

    candidate_path = os.pathsep.join([venv_bin, *parts[1:]])
    candidate_git = shutil.which("git", path=candidate_path)
    if not candidate_git:
        return os.pathsep.join(normalized)
    # On macOS, git-core/git can be Xcode's binary while /usr/bin/git is
    # its launcher. Ask the Git the normalized environment would run.
    try:
        exec_path = subprocess.check_output(
            [candidate_git, "--exec-path"],
            env={"PATH": candidate_path},
            text=True,
        ).strip()
    except OSError, subprocess.CalledProcessError:
        return os.pathsep.join(normalized)
    if exec_path:
        default = Path(exec_path).resolve()
        override = os.environ.get("GIT_EXEC_PATH")
        # Git exports its default in hook processes, too; preserve only an
        # effective override or an unrelated leading directory.
        if Path(parts[0]).resolve() == default and (
            not override or Path(override).resolve() == default
        ):
            parts.pop(0)
    return os.pathsep.join([venv_bin, *parts])


def environment() -> dict[str, str]:
    values = {name: os.environ[name] for name in ENVIRONMENT if name in os.environ}
    values.update(PYTHONHASHSEED="0", PYTHONNOUSERSITE="1", TZ="UTC")
    if sys.platform == "darwin":
        # A wide mutmut forkserver can block both directions of its pipe.
        values.setdefault("PYTHON_CPU_COUNT", "2")
    venv = Path(sys.prefix).resolve()
    values["VIRTUAL_ENV"] = str(venv)
    values["PATH"] = normalized_path(values.get("PATH", ""))
    return values


def reuse_environment_is_safe() -> bool:
    if any(os.environ.get(name) for name in UNSAFE_PYTHON_ENVIRONMENT):
        return False
    prefix = Path(sys.prefix).resolve()
    base_prefix = Path(sys.base_prefix).resolve()
    activation = os.environ.get("VIRTUAL_ENV")
    if activation and Path(activation).resolve() != prefix:
        return False
    repo_scripts = Path(__file__).resolve().parent
    for path in sys.path:
        if not path:
            return False
        resolved = Path(path).resolve()
        if (
            resolved == prefix
            or prefix in resolved.parents
            or resolved == base_prefix
            or base_prefix in resolved.parents
            or resolved == repo_scripts
            or repo_scripts in resolved.parents
        ):
            continue
        return False
    return True


def snapshot_tree(from_ref: str | None, to_ref: str | None) -> str:
    if (from_ref is None) != (to_ref is None):
        raise ValueError("pre-push refs must be provided as a pair")
    return git("rev-parse", "--verify", f"{to_ref or 'HEAD'}^{{tree}}")


def outgoing_tree() -> str:
    branch = os.environ.get("PRE_COMMIT_LOCAL_BRANCH", "")
    if not branch.startswith("refs/heads/") or branch != git("symbolic-ref", "HEAD"):
        raise ValueError("pre-push must identify the checked-out branch")
    from_ref = os.environ.get("PRE_COMMIT_FROM_REF")
    to_ref = os.environ.get("PRE_COMMIT_TO_REF")
    if not from_ref and not to_ref:
        # pre-commit selects all files when pushing the branch's root commit.
        return git("rev-parse", "--verify", f"{branch}^{{tree}}")
    return snapshot_tree(from_ref, to_ref)


def extract_archive(tree: str, root: Path) -> None:
    with subprocess.Popen(["git", "archive", tree], stdout=subprocess.PIPE) as archive:
        assert archive.stdout is not None
        with tarfile.open(fileobj=archive.stdout, mode="r|") as tar:
            for member in tar:
                path = Path(member.name)
                if path.is_absolute() or ".." in path.parts:
                    raise ValueError(f"unsafe archive member: {member.name}")
                if member.issym() or member.islnk() or member.isdev():
                    raise ValueError(f"unsupported archive member: {member.name}")
                if not (member.isfile() or member.isdir()):
                    raise ValueError(f"unsupported archive member: {member.name}")
                if member.mode & (stat.S_ISUID | stat.S_ISGID):
                    raise ValueError(f"unsafe archive mode: {member.name}")
                tar.extract(member, root, set_attrs=False, numeric_owner=False)
        # tarfile stops at the tar end marker. Git may still be writing
        # record padding, so drain the pipe before waiting for its exit.
        while archive.stdout.read(64 * 1024):
            pass
        if archive.wait():
            raise subprocess.CalledProcessError(archive.returncode, archive.args)


class MutationInterrupted(Exception):
    """Unwind the mutation snapshot before re-raising a termination signal."""

    def __init__(self, signum: int) -> None:
        super().__init__(signum)
        self.signum = signum


@contextmanager
def mutation_runner() -> Iterator[Callable[[Path, dict[str, str], float], int]]:
    """Keep termination handling active until the snapshot and proof are closed."""
    runner: subprocess.Popen[bytes] | None = None
    requested_signal: int | None = None

    def stop_group() -> None:
        if runner is not None:
            with suppress(ProcessLookupError):
                os.killpg(runner.pid, signal.SIGKILL)

    def terminate(signum: int, _frame: object) -> None:
        nonlocal requested_signal
        if requested_signal is None:
            requested_signal = signum
        stop_group()

    def run(root: Path, env: dict[str, str], timeout: float) -> int:
        nonlocal runner
        if requested_signal is not None:
            raise MutationInterrupted(requested_signal)
        with subprocess.Popen(
            ["/bin/bash", "scripts/run_mutation_testing.sh"],
            cwd=root,
            env=env,
            start_new_session=True,
        ) as process:
            runner = process
            if requested_signal is not None:
                stop_group()
            try:
                return runner.wait(timeout=timeout)
            except (subprocess.TimeoutExpired, KeyboardInterrupt):
                stop_group()
                raise
            finally:
                runner = None

    # Install before spawning: a signal during Popen is recorded and handled
    # as soon as the process group is available. If the run already finished,
    # allow proof validation and TemporaryDirectory cleanup before exiting.
    handlers = {
        signum: signal.signal(signum, terminate)
        for signum in (signal.SIGTERM, signal.SIGHUP)
        if signal.getsignal(signum) != signal.SIG_IGN
    }
    try:
        yield run
    finally:
        for signum, handler in handlers.items():
            signal.signal(signum, handler)
        if requested_signal is not None:
            raise MutationInterrupted(requested_signal)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--pre-push", action="store_true")
    args = parser.parse_args()
    try:
        tree = outgoing_tree() if args.pre_push else snapshot_tree(None, None)
    except (subprocess.CalledProcessError, ValueError) as error:
        sys.exit(f"Cannot identify the outgoing mutation snapshot: {error}")
    if tree != git("rev-parse", "HEAD^{tree}"):
        sys.exit("Outgoing tree differs from the checked-out mutation runner.")
    if git("status", "--porcelain", "--untracked-files=all"):
        sys.exit(
            "Commit changes before mutation preflight; dirty runner/scorer trees are not trusted."
        )
    venv = Path(sys.prefix).resolve()
    if not venv.is_dir():
        raise RuntimeError(f"mutation environment is missing: {venv}")
    env = environment()
    reuse_safe = reuse_environment_is_safe()
    try:
        key = fingerprint(tree, env) if reuse_safe else None
    except (OSError, ValueError) as error:
        print(f"Local mutation reuse unavailable: {error}", flush=True)
        key = None

    proof = Path(git("rev-parse", "--git-path", "dimplex-local-mutation.json"))
    if key is not None:
        try:
            if result_valid(json.loads(proof.read_text()), key):
                print(f"Reused complete mutation result for tree {tree}")
                return 0
        except OSError, ValueError:
            pass

    with mutation_runner() as run, tempfile.TemporaryDirectory(
        prefix="dimplex-mutation-"
    ) as temp:
        root = Path(temp)
        extract_archive(tree, root)
        (root / ".venv").symlink_to(venv, target_is_directory=True)
        try:
            status = run(root, env, MUTATION_RUN_TIMEOUT_SECONDS)
        except subprocess.TimeoutExpired:
            sys.exit("Local mutation testing exceeded six hours; no proof was saved.")
        if status or key is None:
            return status

        verdicts = {}
        for meta in (root / "mutants").rglob("*.meta"):
            verdicts.update(json.loads(meta.read_text())["exit_code_by_key"])
        stats = json.loads((root / "mutants/mutmut-cicd-stats.json").read_text())
        report = {"key": key, "stats": stats, "verdicts": verdicts}
        if not result_valid(report, key) or fingerprint(tree, env) != key:
            sys.exit(
                "Local mutation proof is incomplete or the environment changed during the run."
            )
        proof.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(
            mode="w", dir=proof.parent, delete=False
        ) as pending:
            json.dump(report, pending, sort_keys=True)
            pending.flush()
            os.fsync(pending.fileno())
        Path(pending.name).replace(proof)
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except MutationInterrupted as error:
        signal.raise_signal(error.signum)
        raise SystemExit(128 + error.signum) from None
