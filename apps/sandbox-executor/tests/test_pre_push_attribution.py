import json
import pathlib
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest
from sandbox_executor.entrypoint.executor import pre_push
from sandbox_executor.entrypoint.executor.pre_push import PrePushPublisher
from sandbox_executor.git import GitRepository

REPO_ROOT = pathlib.Path(__file__).resolve().parents[3]
CHECKER_MODULES = (
    "check_self_explaining.py",
    "check_commit_trailers.py",
    "self_explaining_comments.py",
    "self_explaining_diff.py",
    "self_explaining_hash.py",
    "module_budget_freeze.py",
)
LEDGER = "holon-knowledge/ledger/executions.jsonl"
EXEC_ID = "E-4-attribution"
TRAILER = "Co-authored-by: Holon Executor Agent <executor@holon.local>"


def git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True, text=True).stdout.strip()


def write_lines(repo: Path, name: str, lines: list[str]) -> None:
    (repo / name).parent.mkdir(parents=True, exist_ok=True)
    (repo / name).write_text("\n".join(lines) + "\n", encoding="utf-8")


def commit_all(repo: Path, message: str) -> None:
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", message)


def make_run(work: Path) -> SimpleNamespace:
    return SimpleNamespace(
        repo_dir=str(work),
        repo=GitRepository(str(work)),
        exec_entry={"execution_id": EXEC_ID, "status": "success", "ledger_revision": 1},
        exec_id=EXEC_ID,
        ledger_dir=str(work / "holon-knowledge" / "ledger"),
        plan_tip=git(work, "rev-parse", "HEAD"),
        intent_data={"target_branch": "main"},
        exec_branch="feature",
        exec_status="success",
        branch_recorded=False,
        args=SimpleNamespace(agent_name="claude-agent", model_name="claude-opus-5-5"),
    )


def last_ledger_row(work: Path) -> dict:
    lines = (work / LEDGER).read_text(encoding="utf-8").splitlines()
    return json.loads(lines[-1])


@pytest.fixture
def attribution_repository(tmp_path: Path) -> Path:
    origin = tmp_path / "origin.git"
    work = tmp_path / "work"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(origin)], check=True)
    subprocess.run(["git", "init", "-q", "-b", "main", str(work)], check=True)
    for key, value in (("user.email", "t@holon.com"), ("user.name", "T"), ("commit.gpgsign", "false")):
        git(work, "config", key, value)
    (work / "scripts").mkdir()
    for module in CHECKER_MODULES:
        shutil.copy(REPO_ROOT / "scripts" / module, work / "scripts" / module)
    write_lines(work, LEDGER, [json.dumps({"execution_id": "E-base"})])
    commit_all(work, "base")
    git(work, "remote", "add", "origin", str(origin))
    git(work, "push", "-q", "origin", "main")
    git(work, "fetch", "-q", "origin")
    git(work, "checkout", "-q", "-b", "feature")
    return work


@pytest.fixture
def sync_calls(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    calls: list[str] = []
    monkeypatch.delenv("HOLON_TARGET_BRANCH", raising=False)
    monkeypatch.delenv("HOLON_ATTRIBUTION_STRICT", raising=False)

    def recording_sync(repo_dir: str, target_branch: str = "main") -> tuple[bool, str]:
        calls.append(repo_dir)
        return True, "ok"

    monkeypatch.setattr(pre_push, "sync_and_reconcile_pre_push", recording_sync)
    return calls


def commit_with_trailer(work: Path) -> None:
    write_lines(work, "pkg/feature.py", ["def feature() -> int:", "    return 1"])
    commit_all(work, f"feat: x\n\n{TRAILER}")


def test_pre_push_refuses_a_branch_carrying_a_holon_coauthor_trailer(
    attribution_repository: Path, sync_calls: list[str], capsys: pytest.CaptureFixture[str]
) -> None:
    run = make_run(attribution_repository)
    commit_with_trailer(attribution_repository)

    PrePushPublisher(run).record_branch()

    assert run.branch_recorded is False
    assert sync_calls == []
    assert git(attribution_repository, "ls-remote", "origin", "feature") == ""
    assert TRAILER in capsys.readouterr().err


def test_pre_push_runs_target_check_commit_trailers_script_and_fails_closed(
    attribution_repository: Path, sync_calls: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(pre_push, "attribution_allows_publish", lambda plan_tip, runner: True)
    run = make_run(attribution_repository)
    commit_with_trailer(attribution_repository)

    PrePushPublisher(run).record_branch()

    assert run.branch_recorded is False
    assert sync_calls == []


def test_pre_push_allows_a_clean_branch_through_both_gates(
    attribution_repository: Path, sync_calls: list[str]
) -> None:
    run = make_run(attribution_repository)
    write_lines(attribution_repository, "pkg/module.py", ["def answer() -> int:", "    return 42"])
    commit_all(attribution_repository, "add module")

    PrePushPublisher(run).record_branch()

    assert run.branch_recorded is True
    assert sync_calls == [str(attribution_repository)]


def test_pre_push_skips_the_target_script_when_absent(
    attribution_repository: Path, sync_calls: list[str], capsys: pytest.CaptureFixture[str]
) -> None:
    git(attribution_repository, "rm", "-q", "scripts/check_commit_trailers.py")
    commit_all(attribution_repository, "remove trailer checker")
    run = make_run(attribution_repository)

    PrePushPublisher(run).record_branch()

    assert run.branch_recorded is True
    assert "scripts/check_commit_trailers.py not found" in capsys.readouterr().out


@pytest.mark.parametrize("opt_out", ["0", "false", "no", "off"])
def test_pre_push_opt_out_publishes_with_attribution_strict_zero(
    attribution_repository: Path,
    sync_calls: list[str],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    opt_out: str,
) -> None:
    monkeypatch.setenv("HOLON_ATTRIBUTION_STRICT", opt_out)
    run = make_run(attribution_repository)
    commit_with_trailer(attribution_repository)

    PrePushPublisher(run).record_branch()

    assert run.branch_recorded is True
    assert sync_calls == [str(attribution_repository)]
    assert TRAILER in capsys.readouterr().err


def test_attribution_gate_refusal_does_not_record_a_ledger_row(
    attribution_repository: Path, sync_calls: list[str]
) -> None:
    run = make_run(attribution_repository)
    commit_with_trailer(attribution_repository)
    before = (attribution_repository / LEDGER).read_text(encoding="utf-8")

    PrePushPublisher(run).record_branch()

    assert run.branch_recorded is False
    assert (attribution_repository / LEDGER).read_text(encoding="utf-8") == before
    assert last_ledger_row(attribution_repository)["execution_id"] == "E-base"