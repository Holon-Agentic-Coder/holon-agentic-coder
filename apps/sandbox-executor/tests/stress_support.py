import contextlib
import functools
import os
import shutil
import subprocess
import sys
import tempfile
import time
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from tests.hermetic_fixtures import (
    REPO_ROOT,
    describe_index_changes,
    knowledge_index_snapshot,
    pytest_suite_command,
    simulated_container_env,
)

_XDIST_IDENTITY_PREFIX = "PYTEST_XDIST_"
_XDIST_AUTO_NUM_WORKERS = "PYTEST_XDIST_AUTO_NUM_WORKERS"
_XDIST_KEPT_SETTINGS = frozenset({_XDIST_AUTO_NUM_WORKERS})
_XDIST_WORKER = "PYTEST_XDIST_WORKER"
_PYTEST_CURRENT_TEST = "PYTEST_CURRENT_TEST"
SURVIVAL_SHARD_FILES_VAR = "SURVIVAL_SHARD_FILES"
SURVIVAL_CHILD_JUNIT_VAR = "SURVIVAL_CHILD_JUNIT"

_SOURCE_DIR = os.path.join(REPO_ROOT, "apps", "sandbox-executor", "src")
_NO_BYTECODE = "PYTHONDONTWRITEBYTECODE"
_BYTECODE_PREFIX = "PYTHONPYCACHEPREFIX"

CANARY_MARKER_CONTENT = "canary-alive-guard-marker-2026"


@dataclass(frozen=True)
class ChildContext:
    label: str
    root: str
    home: str
    workspace: str
    tmpdir: str
    basetemp: str

    @classmethod
    def under(cls, label: str, root: str) -> "ChildContext":
        home = os.path.join(root, "home")
        tmpdir = os.path.join(root, "tmp")
        return cls(
            label=label,
            root=root,
            home=home,
            workspace=os.path.join(home, ".holon-sandbox", "workspace"),
            tmpdir=tmpdir,
            basetemp=os.path.join(tmpdir, "pytest-basetemp"),
        )


@contextlib.contextmanager
def child_context(label: str) -> Iterator[ChildContext]:
    root = tempfile.mkdtemp(prefix=f"holon-stress-{label}-")
    try:
        context = ChildContext.under(label, root)
        os.makedirs(os.path.dirname(context.workspace))
        os.makedirs(context.tmpdir)
        yield context
    finally:
        shutil.rmtree(root, ignore_errors=True)


def child_env(context: ChildContext, sentinel_var: str) -> dict[str, str]:
    env = simulated_container_env(context.home, sentinel_var)
    for name in ("TMPDIR", "TMP", "TEMP"):
        env[name] = context.tmpdir
    if _XDIST_WORKER in env and _XDIST_AUTO_NUM_WORKERS not in env:
        env[_XDIST_AUTO_NUM_WORKERS] = str(os.process_cpu_count() or 1)
    for name in list(env):
        if name.startswith(_XDIST_IDENTITY_PREFIX) and name not in _XDIST_KEPT_SETTINGS:
            del env[name]
    for name in (_PYTEST_CURRENT_TEST, SURVIVAL_SHARD_FILES_VAR, SURVIVAL_CHILD_JUNIT_VAR):
        env.pop(name, None)
    return env


def child_suite_command(context: ChildContext, *extra_args: str, targets: Sequence[str] | None = None) -> list[str]:
    if targets is None:
        return pytest_suite_command("--basetemp", context.basetemp, *extra_args)
    return pytest_suite_command("--basetemp", context.basetemp, *extra_args, targets=targets)


def _survival_targets(env: Mapping[str, str]) -> list[str] | None:
    list_path = env.get(SURVIVAL_SHARD_FILES_VAR)
    if list_path is None:
        return None
    # why: a shard without a usable list must turn red; the whole suite or an empty run would hide the lost list
    if not list_path or not os.path.isfile(list_path):
        raise ValueError(f"{SURVIVAL_SHARD_FILES_VAR} names no file: {list_path!r}")
    targets = [line.strip() for line in Path(list_path).read_text(encoding="utf-8").splitlines() if line.strip()]
    if not targets:
        raise ValueError(f"{SURVIVAL_SHARD_FILES_VAR} names a file without a test file: {list_path!r}")
    return targets


def survival_suite_command(context: ChildContext, env: Mapping[str, str]) -> list[str]:
    report_path = env.get(SURVIVAL_CHILD_JUNIT_VAR)
    report_option = () if report_path is None else (f"--junitxml={report_path}",)
    return child_suite_command(context, *report_option, targets=_survival_targets(env))


@dataclass(frozen=True)
class ChildRun:
    completed: subprocess.CompletedProcess
    wall_seconds: float
    summary: str


def _pytest_summary(stdout: str) -> str:
    lines = [line.strip("= ") for line in stdout.splitlines() if line.strip()]
    return lines[-1] if lines else "<no output>"


def _bytecode_failure(module: Sequence[str], root: str, env: Mapping[str, str]) -> str | None:
    cmd = [sys.executable, "-m", *module]
    try:
        stored = subprocess.run(cmd, cwd=root, env=env, check=False, capture_output=True, text=True, timeout=300)
    except subprocess.TimeoutExpired as expired:
        return f"{module[0]} timed out after {expired.timeout} seconds"
    return f"{module[0]} exited {stored.returncode}: {stored.stdout}{stored.stderr}" if stored.returncode else None


# why: a child may write no bytecode, so without this every pytest it starts rewrites the hypothesis plugin again,
# why: which more than doubles the start of each of its many pytest processes.
# why: the changed environment reaches three child processes: compileall, pytest and the xdist worker of that pytest.
# why: each runs without PYTHONDONTWRITEBYTECODE, which would stop the storing, and without PYTEST_*, which would hand
# why: over the options and worker identity of the outer run; PYTHONPYCACHEPREFIX is set only when the child has it.
@functools.cache
def _store_bytecode_for_children(bytecode_prefix: str | None) -> None:
    env = {name: value for name, value in os.environ.items() if name != _NO_BYTECODE and not name.startswith("PYTEST_")}
    if bytecode_prefix is not None:
        env[_BYTECODE_PREFIX] = bytecode_prefix
    # why: a pytest stopped by the timeout can leave a worker that still writes here, which must not fail the guard.
    with tempfile.TemporaryDirectory(prefix="holon-stress-bytecode-", ignore_cleanup_errors=True) as root:
        Path(root, "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
        Path(root, "test_start.py").write_text("def test_start():\n    assert True\n", encoding="utf-8")
        pytest_start = ["pytest", "-q", "-n", "1", "-p", "no:cacheprovider", "--basetemp", os.path.join(root, "tmp")]
        for module in (["compileall", "-q", _SOURCE_DIR], pytest_start):
            # why: a child without stored bytecode is slower but still valid, so the guard goes on and says so.
            if failure := _bytecode_failure(module, root, env):
                print(f"stress-child bytecode not stored, {failure}")


def run_child(cmd: list[str], *, label: str, cwd: str, env: dict[str, str], timeout: int) -> ChildRun:
    _store_bytecode_for_children(env.get(_BYTECODE_PREFIX))
    start = time.monotonic()
    completed = subprocess.run(cmd, cwd=cwd, env=env, capture_output=True, text=True, timeout=timeout)
    run = ChildRun(completed, time.monotonic() - start, _pytest_summary(completed.stdout))
    print(f"stress-child {label}: {run.summary} in {run.wall_seconds:.1f}s")
    return run


@dataclass(frozen=True)
class CanarySeed:
    marker: str
    content: str
    dummy_file: str
    git_dir: str


def seed_canary_workspace(context: ChildContext) -> CanarySeed:
    os.makedirs(context.workspace, exist_ok=True)
    seed = CanarySeed(
        marker=os.path.join(context.workspace, "canary.txt"),
        content=CANARY_MARKER_CONTENT,
        dummy_file=os.path.join(context.workspace, "important_code.py"),
        git_dir=os.path.join(context.workspace, ".git"),
    )
    with open(seed.marker, "w") as f:
        f.write(seed.content)
    with open(seed.dummy_file, "w") as f:
        f.write("# important code\n")
    os.makedirs(seed.git_dir, exist_ok=True)
    return seed


def _read(path: str) -> str | None:
    if not os.path.exists(path):
        return None
    with open(path) as f:
        return f.read()


def canary_violations(
    context: ChildContext, seed: CanarySeed, index_root: str, index_before: dict[str, tuple[int, int]]
) -> list[str]:
    violations: list[str] = []
    index_changes = describe_index_changes(index_before, knowledge_index_snapshot(index_root))
    if index_changes:
        violations.append(
            "A test in the child suite wrote the checkout's holon-knowledge/.index/: " + ", ".join(index_changes)
        )
    if not os.path.exists(context.workspace):
        violations.append("Simulated sandbox workspace was deleted during entrypoint test runs!")
    marker = _read(seed.marker)
    if marker is None:
        violations.append("Canary marker file was deleted during entrypoint test runs!")
    elif marker != seed.content:
        violations.append("Canary marker content was modified during entrypoint test runs!")
    if not os.path.exists(seed.dummy_file):
        violations.append("Dummy workspace file was deleted during entrypoint test runs!")
    if not os.path.exists(seed.git_dir):
        violations.append("Dummy .git directory was deleted during entrypoint test runs!")
    return violations


def _history_violations(workspace: str, head_sha: str) -> list[str]:
    if not os.path.isdir(os.path.join(workspace, ".git")):
        return [
            "The workspace .git disappeared, which is what drives executor.py into its "
            "destructive git re-initialisation fallback."
        ]
    head_after = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=workspace, capture_output=True, text=True, timeout=60, check=False
    )
    if head_after.returncode != 0:
        return [f"git can no longer resolve the workspace repository: {head_after.stderr}"]
    if head_after.stdout.strip() != head_sha:
        return ["The workspace commit history changed during the suite run."]
    return []


def survival_violations(workspace: str, canary_path: str, canary_content: str, head_sha: str) -> list[str]:
    if not os.path.isdir(workspace):
        return [
            "The executor workspace was deleted by a suite run -- the workspace-deletion incident is "
            "back, and a real execution would now wipe its own commit history."
        ]
    violations: list[str] = []
    canary = _read(canary_path)
    if canary is None:
        violations.append("A file inside the workspace was deleted.")
    elif canary != canary_content:
        violations.append("A file inside the workspace changed.")
    return violations + _history_violations(workspace, head_sha)
