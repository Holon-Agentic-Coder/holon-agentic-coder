import os
import select
import sqlite3
import subprocess
import sys
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest
from sandbox_executor.flow.review import local_tests
from sandbox_executor.git import run_git
from sandbox_executor.knowledge import index as knowledge_index
from sandbox_executor.knowledge import ledger_sync

from tests.flow.helpers import StubIdReruns, StubSuiteSpawns, _git
from tests.flow.stage_templates import DEFAULT_SPEC, AgentsSpec, StageStart, StageTemplates, _point_consult_at
from tests.gh_probe_stub import stubbed_mergeability_read
from tests.process_helpers import checked_git
from tests.repo_templates import copy_template, shared_template


@pytest.fixture(autouse=True)
def _isolated_flow_reviews(sandboxed_clean_reviewers, monkeypatch):
    monkeypatch.setattr(
        "sandbox_executor.calibration_format.repository_prettier_failure", lambda report_rel, repo_dir: None
    )
    real_run = subprocess.run

    def guarded_run(cmd, *args, **kwargs):
        if isinstance(cmd, (list, tuple)) and cmd and cmd[0] == "npx":
            raise AssertionError(f"real npx invoked: {cmd}")
        stubbed = stubbed_mergeability_read(cmd)
        if stubbed is not None:
            return stubbed
        return real_run(cmd, *args, **kwargs)

    monkeypatch.setattr(subprocess, "run", guarded_run)


@pytest.fixture(autouse=True)
def _knowledge_index_without_disk_wait(monkeypatch) -> Callable[[str], sqlite3.Connection]:
    production_connect = ledger_sync.connect_wal

    def connect(path: str) -> sqlite3.Connection:
        conn = production_connect(path)
        conn.execute("PRAGMA synchronous=OFF;")
        return conn

    monkeypatch.setattr(ledger_sync, "connect_wal", connect)
    monkeypatch.setattr(knowledge_index, "connect_wal", connect)
    return production_connect


def _build_flow_repos(root: Path) -> None:
    origin = root / "origin.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(origin)], check=True, capture_output=True)
    seed = root / "seed"
    subprocess.run(["git", "init", "-q", "-b", "main", str(seed)], check=True, capture_output=True)
    for name in ("intents.jsonl", "plans.jsonl", "executions.jsonl"):
        (seed / "holon-knowledge" / "ledger").mkdir(parents=True, exist_ok=True)
        (seed / "holon-knowledge" / "ledger" / name).write_text("", encoding="utf-8")
    (seed / ".gitignore").write_text(".holon/\nholon-knowledge/.index/\n", encoding="utf-8")
    (seed / "src").mkdir()
    (seed / "src" / "app.py").write_text("print('hi')\n", encoding="utf-8")
    _git(seed, "add", "-A")
    _git(seed, "commit", "-q", "-m", "seed")
    _git(seed, "remote", "add", "origin", str(origin))
    _git(seed, "push", "-q", "origin", "main")
    subprocess.run(["git", "clone", "-q", str(origin), str(root / "host")], check=True, capture_output=True)


@pytest.fixture(scope="session")
def _flow_repos_template(tmp_path_factory, hermetic_git_config) -> Path:
    return shared_template(tmp_path_factory, "flow-template", _build_flow_repos)[0]


@pytest.fixture
def flow_repos(tmp_path, monkeypatch, _flow_repos_template):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    origin = tmp_path / "origin.git"
    host = tmp_path / "host"
    copy_template(_flow_repos_template, tmp_path, names=("origin.git", "host"))
    _point_consult_at(monkeypatch, host)
    return host, origin


@pytest.fixture
def stage_start(tmp_path_factory, tmp_path, monkeypatch, _flow_repos_template) -> Callable[..., StageStart]:
    templates = StageTemplates(tmp_path_factory, _flow_repos_template)

    def start(through: str, spec: AgentsSpec = DEFAULT_SPEC, target: Path | None = None) -> StageStart:
        root = target or tmp_path
        monkeypatch.setenv("HOME", str(root / "home"))
        started = templates.start(root, through, spec)
        _point_consult_at(monkeypatch, started.host)
        return started

    return start


_LOCK_HOLDER = """
import sys
from sandbox_executor.flow import run_lock
if sys.argv[3] == "hold":
    run_lock.hold_flow_run_lock(sys.argv[1], sys.argv[2])
else:
    run_lock.acquire_flow_run_lock(sys.argv[1], sys.argv[2], "holder0run")
print("ready", flush=True)
sys.stdin.readline()
"""


def child_python_env() -> dict[str, str]:
    return {**os.environ, "PYTHONPATH": os.pathsep.join(path for path in sys.path if path)}


def wait_for_line(proc: subprocess.Popen[str], timeout: float = 10.0) -> str:
    assert proc.stdout is not None
    ready, _, _ = select.select([proc.stdout], [], [], timeout)
    assert ready, f"no output from pid {proc.pid} within {timeout:g} s"
    return proc.stdout.readline().strip()


@pytest.fixture
def past_repo(tmp_path: Path) -> Path:
    # why: a commit dated long ago is older than any try's start, so only work done during a try looks new.
    past_date = "2020-01-01T00:00:00Z"
    repo = tmp_path / "repo"
    repo.mkdir()
    checked_git(repo, "init", "-q")
    checked_git(repo, "config", "user.name", "Retry Test")
    checked_git(repo, "config", "user.email", "retry@test.local")
    (repo / "tracked.txt").write_text("original\n", encoding="utf-8")
    checked_git(repo, "add", "tracked.txt")
    past_env = {**os.environ, "GIT_AUTHOR_DATE": past_date, "GIT_COMMITTER_DATE": past_date}
    checked_git(repo, "commit", "-q", "-m", "Initial commit", env=past_env)
    return repo


@pytest.fixture
def lock_holder() -> Iterator[Callable[..., subprocess.Popen[str]]]:
    spawned: list[subprocess.Popen[str]] = []

    def spawn(target: Path, slug: str, mode: str = "acquire") -> subprocess.Popen[str]:
        proc = subprocess.Popen(
            [sys.executable, "-c", _LOCK_HOLDER, str(target), slug, mode],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
            env=child_python_env(),
        )
        spawned.append(proc)
        assert wait_for_line(proc) == "ready"
        return proc

    yield spawn
    for proc in spawned:
        if proc.poll() is None:
            proc.kill()
        proc.wait(timeout=10)


@pytest.fixture
def background_suite_spawns(monkeypatch: pytest.MonkeyPatch) -> Iterator[StubSuiteSpawns]:
    spawns = StubSuiteSpawns()
    monkeypatch.setattr(local_tests, "background_suite", spawns.suite)
    monkeypatch.setattr(local_tests, "run_git", run_git)
    yield spawns
    spawns.finish()


@pytest.fixture
def failing_id_reruns(monkeypatch: pytest.MonkeyPatch) -> StubIdReruns:
    reruns = StubIdReruns()
    monkeypatch.setattr(local_tests, "run_failing_ids", reruns.rerun)
    monkeypatch.setattr(local_tests, "BaseSnapshot", reruns.base_snapshot)
    return reruns
