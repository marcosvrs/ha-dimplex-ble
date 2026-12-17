import importlib
import os
import select
import shutil
import signal
import subprocess
import sys
import tarfile
from contextlib import suppress
from pathlib import Path

import pytest


@pytest.fixture
def gate(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "scripts"))
    return importlib.import_module("local_mutation_gate")


def test_result_valid_accepts_mutmut_39_scored_statuses(gate):
    from check_mutation_score import EQUIVALENT_MUTANTS

    survivor = next(iter(EQUIVALENT_MUTANTS))
    stats = {"total": 100, "killed": 98, "timeout": 1, "survived": 1}
    verdicts = {f"killed-{i}": 1 for i in range(98)}
    verdicts.update(timeout=-24, **{survivor: 0})

    assert gate.result_valid(
        {"key": "exact", "stats": stats, "verdicts": verdicts}, "exact"
    )


def test_result_valid_rejects_missing_or_unrecognized_status(gate):
    report = {
        "key": "exact",
        "stats": {"total": 1, "killed": 1, "timeout": 0, "survived": 0},
        "verdicts": {"mutant": True},
    }

    assert not gate.result_valid(report, "exact")


def test_pre_push_snapshot_uses_only_outgoing_target(gate, monkeypatch):
    calls = []

    def fake_git(*args):
        calls.append(args)
        if args[:2] == ("rev-parse", "--verify"):
            return "tree" if "{tree}" in args[2] else "commit"
        return "tree"

    monkeypatch.setattr(gate, "git", fake_git)
    monkeypatch.setattr(gate.subprocess, "run", lambda *args, **kwargs: None)

    assert gate.snapshot_tree("origin/main", "HEAD") == "tree"
    assert all(call[0] != "diff" for call in calls)


def test_fingerprint_rejects_unrecorded_dependency_for_fresh_fallback(
    gate, monkeypatch
):
    class Distribution:
        metadata = {"Name": "unrecorded"}
        version = "1.0"
        files = None

        def read_text(self, name):
            return None

    monkeypatch.setattr(
        gate.importlib.metadata, "distributions", lambda: [Distribution()]
    )

    with pytest.raises(ValueError, match="noneditable, recorded dependencies"):
        gate.fingerprint("tree", {})


def test_fingerprint_changes_for_unrecorded_site_runtime_file(
    gate, monkeypatch, tmp_path
):
    site = tmp_path / "venv" / "lib" / "python" / "site-packages"
    site.mkdir(parents=True)
    runtime = site / "sitecustomize.py"
    runtime.write_text("VALUE = 1\n")

    class Distribution:
        metadata = {"Name": "recorded"}
        version = "1.0"
        files = []

        def read_text(self, name):
            return None

    monkeypatch.setattr(
        gate.importlib.metadata, "distributions", lambda: [Distribution()]
    )
    monkeypatch.setattr(gate.sys, "path", [str(site)])
    monkeypatch.setattr(gate.sys, "executable", str(runtime))
    monkeypatch.setattr(gate, "file_hash", lambda path: path.read_bytes())

    first = gate.fingerprint("tree", {})
    runtime.write_text("VALUE = 2\n")
    assert gate.fingerprint("tree", {}) != first


def test_python_environment_disables_reuse(gate, monkeypatch):
    monkeypatch.setenv("PYTHONPATH", "/external")
    assert not gate.reuse_environment_is_safe()


def test_fresh_fallback_uses_sanitized_child_environment(gate, monkeypatch):
    monkeypatch.setenv("PYTHONHOME", "/external")
    assert not gate.reuse_environment_is_safe()


def test_normal_venv_paths_allow_reuse(gate, monkeypatch, tmp_path):
    prefix = tmp_path / ".venv"
    base = tmp_path / "python"
    scripts = tmp_path / "scripts"
    monkeypatch.setattr(gate.sys, "prefix", str(prefix))
    monkeypatch.setattr(gate.sys, "base_prefix", str(base))
    monkeypatch.setattr(
        gate.sys, "path", [str(prefix / "lib"), str(base / "lib"), str(scripts)]
    )
    monkeypatch.setattr(gate, "__file__", str(scripts / "local_mutation_gate.py"))
    for name in gate.UNSAFE_PYTHON_ENVIRONMENT:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("PYTHONPATH", "")
    monkeypatch.setenv("VIRTUAL_ENV", str(prefix))

    assert gate.reuse_environment_is_safe()


def test_environment_deduplicates_activated_venv_path(gate, monkeypatch, tmp_path):
    prefix = tmp_path / ".venv"
    monkeypatch.setattr(gate.sys, "prefix", str(prefix))
    monkeypatch.setenv("PATH", os.pathsep.join([str(prefix / "bin"), "/usr/bin"]))

    assert gate.environment()["PATH"].split(os.pathsep) == [
        str(prefix.resolve() / "bin"),
        "/usr/bin",
    ]


@pytest.mark.parametrize("export_default", [False, True])
def test_git_prepended_exec_path_normalizes_to_same_run_environment(
    gate, monkeypatch, tmp_path, export_default
):
    prefix = tmp_path / ".venv"
    monkeypatch.setattr(gate.sys, "prefix", str(prefix))
    git_path = shutil.which("git")
    exec_path = subprocess.check_output([git_path, "--exec-path"], text=True).strip()
    original = os.pathsep.join([str(prefix / "bin"), "/usr/bin", "/bin"])
    prepended = os.pathsep.join([str(prefix / "bin"), exec_path, "/usr/bin", "/bin"])

    monkeypatch.setenv("PATH", original)
    original_run_path = gate.environment()["PATH"]
    monkeypatch.setenv("PATH", prepended)
    if export_default:
        monkeypatch.setenv("GIT_EXEC_PATH", exec_path)
    assert gate.environment()["PATH"] == original_run_path


def test_git_exec_path_normalization_preserves_real_search_path_changes(
    gate, monkeypatch, tmp_path
):
    prefix = tmp_path / ".venv"
    monkeypatch.setattr(gate.sys, "prefix", str(prefix))
    exec_path = subprocess.check_output(["git", "--exec-path"], text=True).strip()
    original = os.pathsep.join([str(prefix / "bin"), "/usr/bin", "/bin"])
    changed = os.pathsep.join(
        [str(prefix / "bin"), exec_path, "/custom/bin", "/usr/bin", "/bin"]
    )

    assert gate.normalized_path(original) != gate.normalized_path(changed)


def test_git_exec_path_normalization_preserves_unrelated_leading_path(
    gate, monkeypatch, tmp_path
):
    prefix = tmp_path / ".venv"
    monkeypatch.setattr(gate.sys, "prefix", str(prefix))
    unrelated = str(tmp_path / "custom-bin")
    exec_path = subprocess.check_output(["git", "--exec-path"], text=True).strip()
    value = os.pathsep.join([str(prefix / "bin"), unrelated, exec_path, "/usr/bin"])

    assert gate.normalized_path(value).split(os.pathsep) == [
        str(prefix.resolve() / "bin"),
        unrelated,
        exec_path,
        "/usr/bin",
    ]


def test_git_exec_path_normalization_respects_explicit_override(
    gate, monkeypatch, tmp_path
):
    prefix = tmp_path / ".venv"
    monkeypatch.setattr(gate.sys, "prefix", str(prefix))
    exec_path = subprocess.check_output(["git", "--exec-path"], text=True).strip()
    value = os.pathsep.join([str(prefix / "bin"), exec_path, "/usr/bin"])
    monkeypatch.setenv("GIT_EXEC_PATH", str(tmp_path / "custom-git"))

    assert gate.normalized_path(value).split(os.pathsep) == [
        str(prefix.resolve() / "bin"),
        exec_path,
        "/usr/bin",
    ]


@pytest.mark.parametrize(
    ("platform", "override", "expected"),
    [
        ("darwin", None, 2),
        ("darwin", "1", 1),
        ("linux", None, None),
        ("linux", "2", 2),
    ],
)
def test_fresh_mutation_process_honors_worker_cap(
    gate, monkeypatch, platform, override, expected
):
    monkeypatch.setattr(gate.sys, "platform", platform)
    if override is None:
        monkeypatch.delenv("PYTHON_CPU_COUNT", raising=False)
    else:
        monkeypatch.setenv("PYTHON_CPU_COUNT", override)
    command = [sys.executable, "-c", "import os; print(os.cpu_count())"]
    if expected is None:
        expected = int(subprocess.check_output(command))
    count = subprocess.check_output(
        command,
        env=gate.environment(),
        text=True,
    )
    assert int(count) == expected


def test_mutation_deadline_terminates_the_process_group(gate, tmp_path):
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    (scripts / "run_mutation_testing.sh").write_text("sleep 60 &\nwait\n")
    runner = """
import subprocess
from pathlib import Path
from local_mutation_gate import environment, mutation_runner
try:
    with mutation_runner() as run:
        run(Path.cwd(), environment(), 0.25)
except subprocess.TimeoutExpired:
    print("mutation deadline reached")
else:
    raise SystemExit("mutation runner did not time out")
"""
    # The descendant inherits stdout. communicate() also has to see EOF,
    # so killing only the shell cannot get this result.
    result = subprocess.run(
        [sys.executable, "-c", runner],
        cwd=tmp_path,
        env=os.environ
        | {"PYTHONPATH": str(Path(gate.__file__).resolve().parent)},
        capture_output=True,
        text=True,
        timeout=5,
        check=True,
    )
    assert result.stdout.strip() == "mutation deadline reached"


@pytest.mark.parametrize("signum", [signal.SIGTERM, signal.SIGHUP])
def test_mutation_cancellation_keeps_signal_status_and_stops_workers(
    gate, tmp_path, signum
):
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    (scripts / "run_mutation_testing.sh").write_text(
        'sleep 60 &\nprintf "%s\\n" "$$"\nwait\n'
    )
    process = subprocess.Popen(
        [
            sys.executable,
            "-c",
            "import signal\n"
            "from pathlib import Path\n"
            "from local_mutation_gate import MutationInterrupted, environment, mutation_runner\n"
            "signal.signal(signal.SIGHUP, signal.SIG_DFL)\n"
            "signal.signal(signal.SIGTERM, signal.SIG_DFL)\n"
            "try:\n"
            "    with mutation_runner() as run:\n"
            "        run(Path.cwd(), environment(), 30)\n"
            "except MutationInterrupted as error:\n"
            "    signal.raise_signal(error.signum)\n",
        ],
        cwd=tmp_path,
        env=os.environ
        | {"PYTHONPATH": str(Path(gate.__file__).resolve().parent)},
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    worker_group = None
    try:
        assert process.stdout is not None
        assert select.select([process.stdout], [], [], 5)[0]
        worker_group = int(process.stdout.readline())
        process.send_signal(signum)
        # A detached worker keeping stdout or stderr open prevents EOF.
        process.communicate(timeout=5)
        assert process.returncode == -signum
    except BaseException:
        if worker_group is not None:
            with suppress(ProcessLookupError):
                os.killpg(worker_group, signal.SIGKILL)
        process.kill()
        process.communicate(timeout=5)
        raise


@pytest.mark.parametrize("signum", [signal.SIGTERM, signal.SIGHUP])
def test_mutation_finalization_finishes_proof_and_cleans_snapshot(
    gate, tmp_path, signum
):
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    (scripts / "run_mutation_testing.sh").write_text("exit 0\n")
    runner = """
import signal
import sys
import tempfile
from pathlib import Path
from local_mutation_gate import MutationInterrupted, environment, mutation_runner
signal.signal(signal.SIGHUP, signal.SIG_DFL)
signal.signal(signal.SIGTERM, signal.SIG_DFL)
try:
    with mutation_runner() as run, tempfile.TemporaryDirectory(dir=Path.cwd()) as temp:
        assert run(Path.cwd(), environment(), 5) == 0
        print(temp, flush=True)
        assert sys.stdin.readline() == "finish\\n"
        Path("proof").write_text("complete\\n")
except MutationInterrupted as error:
    signal.raise_signal(error.signum)
"""
    with subprocess.Popen(
        [sys.executable, "-c", runner],
        cwd=tmp_path,
        env=os.environ
        | {"PYTHONPATH": str(Path(gate.__file__).resolve().parent)},
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    ) as process:
        try:
            assert process.stdout is not None
            assert select.select([process.stdout], [], [], 5)[0]
            snapshot = Path(process.stdout.readline().strip())
            assert snapshot.parent == tmp_path.resolve() and snapshot.is_dir()
            process.send_signal(signum)
            process.communicate("finish\n", timeout=5)
        finally:
            if process.poll() is None:
                process.kill()
    assert process.returncode == -signum
    assert (tmp_path / "proof").read_text() == "complete\n"
    assert not snapshot.exists()


def test_pre_push_main_rejects_missing_branch(gate, tmp_path):
    import os
    import subprocess
    import sys

    script = Path(gate.__file__).resolve()
    env = os.environ | {"PRE_COMMIT_LOCAL_BRANCH": ""}
    result = subprocess.run(
        [sys.executable, str(script), "--pre-push"],
        cwd=tmp_path,
        env=env,
        input="",
        text=True,
        capture_output=True,
    )

    assert result.returncode != 0
    assert "pre-push must identify the checked-out branch" in result.stderr


def test_pre_push_without_comparison_refs_uses_the_checked_out_branch(
    gate, monkeypatch
):
    monkeypatch.setenv("PRE_COMMIT_LOCAL_BRANCH", "refs/heads/topic")
    monkeypatch.delenv("PRE_COMMIT_FROM_REF", raising=False)
    monkeypatch.delenv("PRE_COMMIT_TO_REF", raising=False)
    git_calls = {
        ("symbolic-ref", "HEAD"): "refs/heads/topic",
        ("rev-parse", "--verify", "refs/heads/topic^{tree}"): "branch-tree",
    }
    monkeypatch.setattr(gate, "git", lambda *args: git_calls[args])

    assert gate.outgoing_tree() == "branch-tree"

    monkeypatch.setenv("PRE_COMMIT_LOCAL_BRANCH", "refs/tags/topic")
    with pytest.raises(ValueError, match="checked-out branch"):
        gate.outgoing_tree()


def test_snapshot_extraction_finishes_when_git_writes_trailing_padding(gate, tmp_path):
    source = tmp_path / "source.txt"
    source.write_text("verified source\n")
    archive_path = tmp_path / "snapshot.tar"
    with tarfile.open(archive_path, "w") as archive:
        archive.add(source, arcname="source.txt")
    with archive_path.open("ab") as archive_padding:
        archive_padding.write(bytes(1024 * 1024))

    git = tmp_path / "git"
    git.write_text('#!/bin/sh\nexec /bin/cat "$ARCHIVE_FIXTURE"\n')
    git.chmod(0o755)
    extracted = tmp_path / "extracted"
    extracted.mkdir()
    subprocess.run(
        [
            sys.executable,
            "-c",
            "from pathlib import Path; import sys; "
            "from local_mutation_gate import extract_archive; "
            "extract_archive('tree', Path(sys.argv[1]))",
            str(extracted),
        ],
        env=os.environ
        | {
            "PATH": f"{tmp_path}{os.pathsep}{os.environ.get('PATH', '')}",
            "PYTHONPATH": str(Path(gate.__file__).resolve().parent),
            "ARCHIVE_FIXTURE": str(archive_path),
        },
        check=True,
        timeout=5,
    )
    assert (extracted / "source.txt").read_text() == "verified source\n"
