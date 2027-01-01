from __future__ import annotations

import json
import logging
import os
from dataclasses import replace
from functools import partial
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor import review_ensemble
from sandbox_executor.budget_limits import (
    DIFF_STALL_FREE_PATHS,
    DIFF_STALL_SECONDS_PER_PATH,
    MAX_DEFAULT_STALL_SECONDS,
    resolve_default_stall_seconds,
)
from sandbox_executor.budgets import ENV_TURN_STALL, ENV_TURN_TIMEOUT, Budgets, TurnBudgets, load_budgets
from sandbox_executor.budgets_timer import BudgetBreach
from sandbox_executor.git import run_git
from sandbox_executor.git_paths import worktree_git_dir
from sandbox_executor.review_ensemble import (
    ConsensusVerdict,
    ParsedTrailer,
    ReviewCounts,
    ReviewerStatus,
    ReviewerVerdict,
    ReviewRequest,
    decide_consensus,
    render_review_trailer,
    run_ensemble,
)
from sandbox_executor.review_ensemble_types import ReviewerResult
from sandbox_executor.review_report_data import collect_review_data, parse_reviewer_detail
from sandbox_executor.review_request import INLINED_DIFF_MAX_BYTES, build_scoped_diff, count_diff_paths
from sandbox_executor.review_stall_budget import PARTIAL_OUTPUT_MAX_BYTES, announce_saved_partial
from sandbox_executor.reviewer_result_store import reviewer_result_path
from sandbox_executor.turns import TurnResult

from tests.review_fakes import commit_reviewed_repo

FABLE_MODEL = "claude-fable-5-2"
NEON_MODEL = "gemini-4-neon"
UNLISTED_MODEL = "claude-haiku-4-5"
CLEAN_TRAILER = render_review_trailer(ParsedTrailer(ReviewerVerdict.APPROVED, ReviewCounts()))


def _synthetic_diff(path_count: int) -> str:
    return "".join(
        f"diff --git a/pkg/file_{i}.py b/pkg/file_{i}.py\n"
        f"--- a/pkg/file_{i}.py\n"
        f"+++ b/pkg/file_{i}.py\n"
        f"@@ -1 +1 @@\n-x = {i}\n+x = {i + 1}\n"
        for i in range(path_count)
    )


def _clear_holon_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in list(os.environ):
        if key.startswith("HOLON_"):
            monkeypatch.delenv(key)


class _StubRunner:
    uses_stdin = False

    def build_cmd(self, model: str, prompt_file: str, intent_file: str, prompt_text: str) -> list[str]:
        del model, prompt_file, intent_file, prompt_text
        return ["fake-reviewer"]


def _make_git_repo_with_paths(repo_dir: Path, count: int, *, line_bytes: int = 20) -> str:
    repo_dir.mkdir(parents=True, exist_ok=True)
    git = partial(run_git, cwd=str(repo_dir))
    git(["init", "--quiet", "--initial-branch=main"])
    (repo_dir / "README.md").write_text("base\n", encoding="utf-8")
    git(["add", "README.md"])
    git(["commit", "--quiet", "-m", "base"])
    git(["checkout", "--quiet", "-b", "feature"])
    payload = "a" * line_bytes + "\n"
    for i in range(count):
        target = repo_dir / "src" / f"mod_{i:03d}.py"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(f"v = '{payload.strip()}'\n", encoding="utf-8")
    git(["add", "src"])
    git(["commit", "--quiet", "-m", f"add {count} files"])
    return git(["rev-parse", "HEAD"]).stdout.strip()


def test_default_stall_budget_grows_monotonically_and_respects_caps() -> None:
    env = {"HOLON_MODEL": FABLE_MODEL}
    previous = 0.0
    for paths in (0, 1, 5, 10, 11, 20, 26, 50, 200, 500):
        value = resolve_default_stall_seconds(env, 3600.0, diff_paths=paths)
        assert value >= previous
        previous = value

    assert resolve_default_stall_seconds(env, 700.0, diff_paths=26) == 700.0
    assert resolve_default_stall_seconds(env, None, diff_paths=500) == MAX_DEFAULT_STALL_SECONDS == 3600.0


def test_small_and_large_diff_model_defaults() -> None:
    for paths in (0, 1, 5, DIFF_STALL_FREE_PATHS):
        assert load_budgets({"HOLON_MODEL": FABLE_MODEL}, diff_paths=paths).turn.stall_seconds == 600.0
        assert load_budgets({"HOLON_MODEL": NEON_MODEL}, diff_paths=paths).turn.stall_seconds == 300.0
        assert load_budgets({"HOLON_MODEL": UNLISTED_MODEL}, diff_paths=paths).turn.stall_seconds == 90.0

    expected_26 = 600.0 + (26 - DIFF_STALL_FREE_PATHS) * DIFF_STALL_SECONDS_PER_PATH
    actual_26 = load_budgets({"HOLON_MODEL": FABLE_MODEL}, diff_paths=26).turn.stall_seconds
    assert actual_26 == expected_26
    assert actual_26 > 842.0


def test_empty_diff_counts_zero_and_keeps_model_default() -> None:
    assert count_diff_paths("") == 0
    assert count_diff_paths("   \n\t\n") == 0
    assert load_budgets({"HOLON_MODEL": FABLE_MODEL}, diff_paths=count_diff_paths("")).turn.stall_seconds == 600.0


def test_non_review_load_budgets_default_is_unchanged() -> None:
    assert load_budgets({"HOLON_MODEL": FABLE_MODEL}).turn.stall_seconds == 600.0
    assert load_budgets({"HOLON_MODEL": NEON_MODEL}).turn.stall_seconds == 300.0
    assert load_budgets({"HOLON_MODEL": UNLISTED_MODEL}).turn.stall_seconds == 90.0


def test_shortened_diff_counts_inlined_and_omitted_paths(tmp_path: Path) -> None:
    head_sha = _make_git_repo_with_paths(tmp_path / "repo", 26, line_bytes=25_000)
    diff_text, _ = build_scoped_diff(str(tmp_path / "repo"), "main", head_sha)
    assert len(diff_text.encode("utf-8")) <= INLINED_DIFF_MAX_BYTES + 10_000
    assert "# Review diff summary (not inlined)" in diff_text
    assert count_diff_paths(diff_text) == 26


def test_scoped_rereview_of_two_paths_gets_default_budget(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    head_sha = _make_git_repo_with_paths(repo, 26)
    full_diff, _ = build_scoped_diff(str(repo), "main", head_sha)
    scoped_diff, scoped = build_scoped_diff(
        str(repo), "main", head_sha, review_paths=["src/mod_000.py", "src/mod_001.py"]
    )
    assert scoped == ["src/mod_000.py", "src/mod_001.py"]
    assert count_diff_paths(full_diff) == 26
    assert count_diff_paths(scoped_diff) == 2
    scoped_stall = load_budgets({"HOLON_MODEL": FABLE_MODEL}, diff_paths=count_diff_paths(scoped_diff))
    assert scoped_stall.turn.stall_seconds == 600.0


def test_explicit_and_invalid_stall_env_values(caplog: pytest.LogCaptureFixture) -> None:
    assert load_budgets({"HOLON_MODEL": FABLE_MODEL, ENV_TURN_STALL: "45"}, diff_paths=26).turn.stall_seconds == 45.0
    assert load_budgets({"HOLON_MODEL": FABLE_MODEL, ENV_TURN_STALL: "0"}, diff_paths=26).turn.stall_seconds == 0.0
    assert (
        load_budgets({"HOLON_MODEL": FABLE_MODEL, ENV_TURN_TIMEOUT: "700"}, diff_paths=26).turn.stall_seconds == 700.0
    )
    assert (
        load_budgets({"HOLON_MODEL": FABLE_MODEL, ENV_TURN_TIMEOUT: "unlimited"}, diff_paths=500).turn.stall_seconds
        == 3600.0
    )

    caplog.set_level(logging.WARNING)
    resolved = load_budgets({"HOLON_MODEL": FABLE_MODEL, ENV_TURN_STALL: "abc"}, diff_paths=26).turn.stall_seconds
    assert resolved == 920.0
    assert any(ENV_TURN_STALL in record.message for record in caplog.records)


def test_run_ensemble_passes_diff_scaled_budget_and_preserves_caller_budgets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _clear_holon_env(monkeypatch)
    head_sha = commit_reviewed_repo(tmp_path)
    seen_stalls: list[float] = []

    def fake_turn(cmd: list[str], **kwargs: Any) -> TurnResult:
        del cmd
        seen_stalls.append(kwargs["turn_budgets"].stall_seconds)
        Path(kwargs["watch_path"]).write_text(f"Looks good.\n\n{CLEAN_TRAILER}\n", encoding="utf-8")
        return TurnResult(returncode=0, stdout="ok")

    request = ReviewRequest(str(tmp_path), head_sha, "main", "Big PR", "Body", _synthetic_diff(26), 1)
    results = run_ensemble(
        request,
        agent="claude-agent",
        model=FABLE_MODEL,
        size=2,
        concurrency=1,
        template_text="{diff}",
        turn_runner=fake_turn,
        runner_factory=lambda _agent: _StubRunner(),
    )
    assert [r.status for r in results] == [ReviewerStatus.COMPLETED, ReviewerStatus.COMPLETED]
    assert seen_stalls == [920.0, 920.0]
    assert [r.diff_paths for r in results] == [26, 26]

    seen_stalls.clear()
    custom = Budgets(turn=TurnBudgets(turn_seconds=500.0, stall_seconds=123.0))
    run_ensemble(
        request,
        agent="claude-agent",
        model=FABLE_MODEL,
        size=1,
        concurrency=1,
        template_text="{diff}",
        turn_runner=fake_turn,
        runner_factory=lambda _agent: _StubRunner(),
        budgets=custom,
    )
    assert seen_stalls == [123.0]


@pytest.mark.parametrize(
    "case",
    [
        (None, "920s", f"default (not set by {ENV_TURN_STALL})"),
        ("45", "45s", f"set by {ENV_TURN_STALL}"),
        ("abc", "920s", f"default (not set by {ENV_TURN_STALL})"),
    ],
)
def test_pass_log_appears_once_in_container_without_log_handlers(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    case: tuple[str | None, str, str],
) -> None:
    env_value, expected_stall, expected_source = case
    _clear_holon_env(monkeypatch)
    if env_value is not None:
        monkeypatch.setenv(ENV_TURN_STALL, env_value)
    head_sha = commit_reviewed_repo(tmp_path)

    def fake_turn(cmd: list[str], **kwargs: Any) -> TurnResult:
        del cmd
        Path(kwargs["watch_path"]).write_text(f"Clean.\n\n{CLEAN_TRAILER}\n", encoding="utf-8")
        return TurnResult(returncode=0, stdout="ok")

    request = ReviewRequest(str(tmp_path), head_sha, "main", "Big PR", "Body", _synthetic_diff(26), 1)
    monkeypatch.setattr(review_ensemble.logger, "handlers", [])
    monkeypatch.setattr(review_ensemble.logger, "propagate", False)
    capsys.readouterr()

    run_ensemble(
        request,
        agent="claude-agent",
        model=FABLE_MODEL,
        size=3,
        concurrency=1,
        template_text="{diff}",
        turn_runner=fake_turn,
        runner_factory=lambda _agent: _StubRunner(),
    )
    out = capsys.readouterr().out
    pass_lines = [line for line in out.splitlines() if "stall budget:" in line]
    assert len(pass_lines) == 1
    assert expected_stall in pass_lines[0]
    assert "26 changed paths" in pass_lines[0]
    assert expected_source in pass_lines[0]


@pytest.mark.parametrize("concurrency", [1, 3])
@pytest.mark.parametrize("breach_kind", ["stall", "turn", "stage"])
def test_budget_cut_reviewer_preserves_redacted_partial_report_and_output_tail(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    concurrency: int,
    breach_kind: str,
) -> None:
    _clear_holon_env(monkeypatch)
    head_sha = commit_reviewed_repo(tmp_path)
    secret = "ghp_" + "1234567890abcdef1234567890abcdef1234"
    head_marker = "BEGINNING_SHOULD_BE_DROPPED"
    tail_marker = "FINAL_DIAGNOSTIC_TAIL_LINE"
    huge_output = f"{head_marker}\n" + ("x" * 70_000) + f"\nsecret={secret}\n{tail_marker}\n"

    def fake_turn(cmd: list[str], **kwargs: Any) -> TurnResult:
        del cmd
        watch = Path(kwargs["watch_path"])
        if "reviewer-2" in str(watch):
            watch.write_text(f"Unfinished findings (no trailer) token={secret}\nAPPROVED\n", encoding="utf-8")
            breach = BudgetBreach("review", breach_kind, 920.0, 925.0)
            return TurnResult(returncode=124, stdout=huge_output, stderr="stderr tail", breach=breach)
        watch.write_text(f"Clean.\n\n{CLEAN_TRAILER}\n", encoding="utf-8")
        return TurnResult(returncode=0, stdout="ok")

    request = ReviewRequest(str(tmp_path), head_sha, "main", "Big PR", "Body", _synthetic_diff(26), 1)
    monkeypatch.setattr(review_ensemble.logger, "handlers", [])
    monkeypatch.setattr(review_ensemble.logger, "propagate", False)
    capsys.readouterr()

    results = run_ensemble(
        request,
        agent="claude-agent",
        model=FABLE_MODEL,
        size=3,
        concurrency=concurrency,
        template_text="{diff}",
        turn_runner=fake_turn,
        runner_factory=lambda _agent: _StubRunner(),
    )
    out = capsys.readouterr().out
    assert not (tmp_path / "tmp" / "review" / "iter-1").exists()

    assert [r.status for r in results] == [ReviewerStatus.COMPLETED, ReviewerStatus.FAILED, ReviewerStatus.COMPLETED]
    assert results[1].verdict is None
    assert decide_consensus(results, 3, mergeable=True, ci_green=True) is ConsensusVerdict.FAILED
    failed_detail = parse_reviewer_detail(results[1])
    assert failed_detail.roles == () and failed_detail.findings == () and failed_detail.verified == ()
    report_data = collect_review_data(results)
    assert report_data.findings == ()

    saved_path = reviewer_result_path(str(tmp_path), 1, 2)
    assert saved_path is not None and Path(saved_path).is_file()
    assert str(Path(saved_path)) in out
    assert worktree_git_dir(str(tmp_path)) is not None

    saved = json.loads(Path(saved_path).read_text(encoding="utf-8"))
    saved_text = saved["reviewer"]["report_text"]
    assert isinstance(saved_text, str) and saved_text
    assert len(saved_text.encode("utf-8")) <= PARTIAL_OUTPUT_MAX_BYTES
    assert "Unfinished findings (no trailer)" in saved_text
    assert tail_marker in saved_text
    assert "stderr tail" in saved_text
    assert head_marker not in saved_text
    assert secret not in saved_text


def test_output_only_breach_and_resume_dispatches_failed_reviewer_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _clear_holon_env(monkeypatch)
    head_sha = commit_reviewed_repo(tmp_path)
    dispatched: list[int] = []

    def first_pass_turn(cmd: list[str], **kwargs: Any) -> TurnResult:
        del cmd
        watch = Path(kwargs["watch_path"])
        if "reviewer-2" in str(watch):
            dispatched.append(2)
            breach = BudgetBreach("review", "stall", 920.0, 921.0)
            return TurnResult(returncode=124, stdout="thinking without report\nFINAL_STDOUT", breach=breach)
        idx = 1 if "reviewer-1" in str(watch) else 3
        dispatched.append(idx)
        watch.write_text(f"Clean.\n\n{CLEAN_TRAILER}\n", encoding="utf-8")
        return TurnResult(returncode=0, stdout="ok")

    request_1 = ReviewRequest(str(tmp_path), head_sha, "main", "Big PR", "Body", _synthetic_diff(26), 1)
    first = run_ensemble(
        request_1,
        agent="claude-agent",
        model=FABLE_MODEL,
        size=3,
        concurrency=1,
        template_text="{diff}",
        turn_runner=first_pass_turn,
        runner_factory=lambda _agent: _StubRunner(),
    )
    assert [r.status for r in first] == [ReviewerStatus.COMPLETED, ReviewerStatus.FAILED, ReviewerStatus.COMPLETED]
    saved_path = reviewer_result_path(str(tmp_path), 1, 2)
    assert saved_path is not None
    saved = json.loads(Path(saved_path).read_text(encoding="utf-8"))
    assert "FINAL_STDOUT" in saved["reviewer"]["report_text"]

    dispatched.clear()

    def second_pass_turn(cmd: list[str], **kwargs: Any) -> TurnResult:
        del cmd
        watch = Path(kwargs["watch_path"])
        idx = 2 if "reviewer-2" in str(watch) else (1 if "reviewer-1" in str(watch) else 3)
        dispatched.append(idx)
        watch.write_text(f"Recovered.\n\n{CLEAN_TRAILER}\n", encoding="utf-8")
        return TurnResult(returncode=0, stdout="ok")

    request_2 = ReviewRequest(str(tmp_path), head_sha, "main", "Big PR", "Body", _synthetic_diff(26), 2)
    second = run_ensemble(
        request_2,
        agent="claude-agent",
        model=FABLE_MODEL,
        size=3,
        concurrency=1,
        template_text="{diff}",
        turn_runner=second_pass_turn,
        runner_factory=lambda _agent: _StubRunner(),
    )
    assert dispatched == [2]
    assert [r.status for r in second] == [ReviewerStatus.COMPLETED, ReviewerStatus.COMPLETED, ReviewerStatus.COMPLETED]


def test_announce_saved_partial_skips_when_file_missing(tmp_path: Path) -> None:
    commit_reviewed_repo(tmp_path)
    failed = replace(
        ReviewerResult.failed(1, "claude-agent", FABLE_MODEL, "tmp/review/iter-1/reviewer-1/report.md", "cut"),
        report_text="partial output",
    )
    saved_path = reviewer_result_path(str(tmp_path), 1, 1)
    assert saved_path is not None

    messages: list[str] = []
    announce_saved_partial(str(tmp_path), 1, failed, messages.append)
    assert messages == []

    Path(saved_path).parent.mkdir(parents=True, exist_ok=True)
    Path(saved_path).write_text("{}", encoding="utf-8")
    announce_saved_partial(str(tmp_path), 1, failed, messages.append)
    assert len(messages) == 1
    assert saved_path in messages[0]
