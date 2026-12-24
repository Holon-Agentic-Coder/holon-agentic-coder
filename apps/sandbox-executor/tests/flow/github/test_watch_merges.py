from __future__ import annotations

import json
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from sandbox_executor.cli.commands import watch_merges as watch_merges_command
from sandbox_executor.cli.main import build_parser
from sandbox_executor.flow.github import watch_merges
from sandbox_executor.flow.github.adapter import GitHubAdapter
from sandbox_executor.flow.github.watch_merges import (
    MergedPullRequest,
    MergeQueueWatcher,
    MergeWatchError,
    PollOutcome,
    WatchState,
    check_watch_status,
    default_state_file,
    guard_read_only_gh_args,
    load_watch_state,
    repo_from_remote,
    save_watch_state,
    utc_timestamp,
)
from sandbox_executor.module_budget_guard import MODULE_BUDGET_CONFIG
from sandbox_executor.orchestration import budget_recheck_trigger

from tests.flow.helpers import _git
from tests.ledger_conflict_repos import FLOW_BRANCH, build_flow_repos, commit_on
from tests.orchestration.test_budget_merge_recheck import FEATURE, LINE, _budgets

NOW = datetime(2026, 6, 1, 12, 0, 0, tzinfo=UTC)
WATERMARK = "2026-05-31T00:00:00Z"
STATE_KEYS = {"repo", "last_poll_at", "last_merged_at", "seen_pr_numbers", "merge_queue_length"}
MUTATING_GH_TOKENS = frozenset({"pr", "issue", "merge", "comment", "create", "edit", "close", "reopen", "review"})


class RecordingRun:
    def __init__(self, *answers: Any) -> None:
        self.answers = list(answers)
        self.calls: list[list[str]] = []

    def __call__(self, argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        self.calls.append(argv)
        item = self.answers.pop(0) if self.answers else _queue_answer(0)
        returncode, stdout = item if isinstance(item, tuple) else (0, json.dumps(item))
        return subprocess.CompletedProcess(argv, returncode, stdout, "")


def _node(number: int, merged_at: str, title: str | None = None) -> dict[str, Any]:
    return {"number": number, "title": title or f"PR {number}", "mergedAt": merged_at}


def _search_answer(nodes: list[dict[str, Any]], *, has_next: bool = False, end_cursor: str | None = None) -> dict:
    return {"data": {"search": {"pageInfo": {"hasNextPage": has_next, "endCursor": end_cursor}, "nodes": nodes}}}


def _queue_answer(queue: int = 2) -> dict:
    return {"data": {"repository": {"mergeQueue": {"entries": {"totalCount": queue}}}}}


def _variables(argv: list[str]) -> dict[str, Any]:
    pair = next(part for part in argv if part.startswith("variables="))
    return json.loads(pair[len("variables=") :])


def _state_file(tmp_path: Path) -> Path:
    return tmp_path / "state" / "watch-merges" / "o-r.json"


def _seeded_state(tmp_path: Path, watermark: str = WATERMARK, seen: tuple[int, ...] = ()) -> Path:
    path = _state_file(tmp_path)
    save_watch_state(WatchState("o/r", WATERMARK, watermark, seen, 0), path)
    return path


def _poll_at_now(tmp_path: Path, run: RecordingRun, state_file: Path | None = None) -> PollOutcome:
    github = GitHubAdapter("/repo", None, run=run, which=lambda _: "/usr/bin/gh")
    watcher = MergeQueueWatcher(github, "o/r", state_file=state_file or _state_file(tmp_path))
    return watcher.poll_once(now=NOW)


@pytest.mark.parametrize(
    "args",
    [
        ["api", "graphql", "-f", "query=query{}"],
        ["pr", "view", "main", "--json", "number"],
        ["pr", "list"],
        ["pr", "checks", "42"],
        ["repo", "view"],
    ],
)
def test_guard_accepts_only_read_only_gh_calls(args: list[str]):
    assert guard_read_only_gh_args(args) == args


@pytest.mark.parametrize(
    "args",
    [
        ["pr", "merge", "1", "--squash"],
        ["pr", "comment", "1", "--body", "lgtm"],
        ["pr", "review", "1", "--approve"],
        ["issue", "comment", "1", "--body", "x"],
        ["repo", "edit", "--add-team", "x"],
        ["api", "--method", "DELETE", "/repos/o/r"],
        ["api", "graphql", "-f", "query=mutation { addAssignee(input: {}) { clientMutationId } }"],
        ["api", "graphql", "-f", "query=query Watch($after: String) { viewer { login } }", "-F", "mutation=1"],
    ],
)
def test_guard_refuses_mutating_gh_calls(args: list[str]):
    with pytest.raises(MergeWatchError):
        guard_read_only_gh_args(args)


def test_poll_returns_every_newly_merged_pr_in_chronological_order(tmp_path: Path):
    run = RecordingRun(
        _search_answer(
            [
                _node(30, "2026-06-01T10:00:00Z"),
                _node(12, "2026-05-31T06:00:00Z"),
                _node(11, "2026-05-31T07:00:00Z"),
                _node(9, "2026-05-30T09:00:00Z"),
            ]
        ),
        _queue_answer(),
    )
    outcome = _poll_at_now(tmp_path, run, _seeded_state(tmp_path, seen=(11,)))
    assert [(pr.number, pr.merged_at) for pr in outcome.new_pull_requests] == [
        (12, "2026-05-31T06:00:00Z"),
        (30, "2026-06-01T10:00:00Z"),
    ]
    assert outcome.state.last_merged_at == "2026-06-01T10:00:00Z"
    assert _variables(run.calls[0])["search"] == "repo:o/r is:pr is:merged base:main merged:>=2026-05-31"
    assert outcome.state.seen_pr_numbers == (11, 12, 30)
    assert load_watch_state(_state_file(tmp_path)) == outcome.state


def test_seen_numbers_accumulate_so_same_second_late_arrivals_are_not_dropped(tmp_path: Path):
    run = RecordingRun(
        _search_answer([_node(30, "2026-06-01T10:00:00Z")]),
        _queue_answer(),
        _search_answer([_node(30, "2026-06-01T10:00:00Z"), _node(31, "2026-06-01T10:00:00Z")]),
        _queue_answer(),
    )
    github = GitHubAdapter("/repo", None, run=run, which=lambda _: "/usr/bin/gh")
    watcher = MergeQueueWatcher(github, "o/r", state_file=_seeded_state(tmp_path, seen=(11,)))
    watcher.poll_once(now=NOW)
    outcome = watcher.poll_once(now=NOW + timedelta(minutes=5))
    assert [(pr.number, pr.merged_at) for pr in outcome.new_pull_requests] == [(31, "2026-06-01T10:00:00Z")]
    assert outcome.state.seen_pr_numbers == (11, 30, 31)


def test_cursor_pagination_walks_every_page_with_the_end_cursor(tmp_path: Path):
    run = RecordingRun(
        _search_answer([_node(12, "2026-06-01T06:00:00Z")], has_next=True, end_cursor="CUR1"),
        _search_answer([_node(13, "2026-06-01T07:00:00Z")], has_next=True, end_cursor="CUR2"),
        _search_answer([], has_next=False),
        _queue_answer(),
    )
    outcome = _poll_at_now(tmp_path, run, _seeded_state(tmp_path))
    assert len(run.calls) == 4
    assert _variables(run.calls[0])["after"] is None
    assert _variables(run.calls[1])["after"] == "CUR1"
    assert _variables(run.calls[2])["after"] == "CUR2"
    assert [pr.number for pr in outcome.new_pull_requests] == [12, 13]


def test_merge_queue_length_is_read_alongside_the_merged_pr_walk(tmp_path: Path):
    run = RecordingRun(_search_answer([]), _queue_answer(7))
    outcome = _poll_at_now(tmp_path, run, _seeded_state(tmp_path))
    assert outcome.state.merge_queue_length == 7


def test_first_poll_seeds_the_watermark_and_reports_an_empty_batch(tmp_path: Path):
    run = RecordingRun(_search_answer([_node(8, "2026-05-01T00:00:00Z")]), _queue_answer())
    outcome = _poll_at_now(tmp_path, run)
    assert outcome.new_pull_requests == ()
    assert outcome.state.last_merged_at == utc_timestamp(NOW)
    assert outcome.state.last_poll_at == utc_timestamp(NOW)
    assert outcome.state.seen_pr_numbers == ()


def test_every_gh_call_is_a_read_only_graphql_query(tmp_path: Path):
    run = RecordingRun(_search_answer([], has_next=True, end_cursor="CUR1"), _search_answer([]), _queue_answer())
    _poll_at_now(tmp_path, run, _seeded_state(tmp_path))
    assert len(run.calls) == 3
    for argv in run.calls:
        assert argv[0] == "gh" and argv[1:3] == ["api", "graphql"]
        assert MUTATING_GH_TOKENS.isdisjoint(argv)


def test_failed_graphql_query_raises_merge_watch_error(tmp_path: Path):
    run = RecordingRun((1, ""))
    with pytest.raises(MergeWatchError, match="gh api graphql failed"):
        _poll_at_now(tmp_path, run, _seeded_state(tmp_path))


def test_default_state_file_lives_under_the_holon_home_directory(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    assert default_state_file("owner/repo") == tmp_path / ".holon" / "watch-merges" / "owner-repo.json"


def test_state_is_saved_atomically_outside_the_repository_tree(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    state_file = default_state_file("o/r")
    run = RecordingRun(_search_answer([_node(21, "2026-06-01T12:30:00Z")]), _queue_answer(3))
    outcome = _poll_at_now(tmp_path, run, state_file)
    assert [pr.number for pr in outcome.new_pull_requests] == [21]
    assert json.loads(state_file.read_text(encoding="utf-8")) == {
        "repo": "o/r",
        "last_poll_at": utc_timestamp(NOW),
        "last_merged_at": "2026-06-01T12:30:00Z",
        "seen_pr_numbers": [21],
        "merge_queue_length": 3,
    }
    assert sorted(p.name for p in state_file.parent.iterdir()) == ["o-r.json"]
    assert state_file.parent.is_relative_to(tmp_path)


def _report(tmp_path: Path, last_poll_at: str, **kwargs: Any):
    save_watch_state(WatchState("o/r", last_poll_at, WATERMARK, (), 1), _state_file(tmp_path))
    return check_watch_status(_state_file(tmp_path), **kwargs)


def test_status_reports_fresh_within_the_ten_minute_window(tmp_path: Path):
    report = _report(tmp_path, utc_timestamp(NOW - timedelta(seconds=90)), now=NOW)
    assert (report.fresh, report.reason, report.age_seconds) == (True, "fresh", 90.0)


def test_status_reports_stale_past_ten_minutes(tmp_path: Path):
    report = _report(tmp_path, utc_timestamp(NOW - timedelta(seconds=660)), now=NOW)
    assert (report.fresh, report.reason, report.age_seconds) == (False, "stale", 660.0)


def test_status_reports_missing_state(tmp_path: Path):
    report = check_watch_status(_state_file(tmp_path), now=NOW)
    assert (report.fresh, report.reason, report.age_seconds) == (False, "missing", None)


def test_status_reports_corrupt_state(tmp_path: Path):
    _state_file(tmp_path).parent.mkdir(parents=True)
    _state_file(tmp_path).write_text("{not json", encoding="utf-8")
    report = check_watch_status(_state_file(tmp_path), now=NOW)
    assert (report.fresh, report.reason) == (False, "corrupt")


def test_status_reports_corrupt_for_a_naive_last_poll_timestamp(tmp_path: Path):
    report = _report(tmp_path, "2026-06-01T11:58:30", now=NOW)
    assert (report.fresh, report.reason) == (False, "corrupt")


def test_repo_from_remote_parses_github_remote_urls(tmp_path: Path):
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True, capture_output=True)
    subprocess.run(
        ["git", "remote", "add", "origin", "git@github.com:owner/repo.git"],
        cwd=tmp_path,
        check=True,
        capture_output=True,
    )
    assert repo_from_remote(str(tmp_path)) == "owner/repo"
    subprocess.run(
        ["git", "remote", "set-url", "origin", "https://github.com/owner/repo"],
        cwd=tmp_path,
        check=True,
        capture_output=True,
    )
    assert repo_from_remote(str(tmp_path)) == "owner/repo"


def test_repo_from_remote_fails_without_a_github_remote(tmp_path: Path):
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True, capture_output=True)
    with pytest.raises(MergeWatchError):
        repo_from_remote(str(tmp_path))


def test_watch_merges_is_discovered_with_its_defaults():
    args = build_parser().parse_args(["watch-merges", "--status", "--state-file", "/tmp/x.json"])
    assert callable(args._run)
    defaults = build_parser().parse_args(["watch-merges", "--repo", "o/r"])
    assert (defaults.base, defaults.once, defaults.interval, defaults.max_age_seconds) == ("main", False, 240, 600)


def test_status_run_exits_zero_when_fresh_and_one_when_stale_or_missing(tmp_path: Path, capsys: pytest.CaptureFixture):
    fresh_path, stale_path, missing_path = (
        tmp_path / "state" / name for name in ("fresh.json", "stale.json", "gone.json")
    )
    real_now = datetime.now(UTC)
    save_watch_state(WatchState("o/r", utc_timestamp(real_now), WATERMARK, (), 0), fresh_path)
    save_watch_state(WatchState("o/r", utc_timestamp(real_now - timedelta(seconds=900)), WATERMARK, (), 0), stale_path)
    fresh_args = build_parser().parse_args(["watch-merges", "--status", "--state-file", str(fresh_path)])
    stale_args = build_parser().parse_args(["watch-merges", "--status", "--state-file", str(stale_path)])
    missing_args = build_parser().parse_args(["watch-merges", "--status", "--state-file", str(missing_path)])
    assert fresh_args._run(fresh_args) == 0
    assert stale_args._run(stale_args) == 1
    assert missing_args._run(missing_args) == 1
    assert capsys.readouterr().out.count("watch-merges:") == 3


class FakeWatcher:
    def __init__(self, adapter: GitHubAdapter, repo: str, *, base: str, state_file: Path) -> None:
        self.repo = repo
        self.base = base
        self.state_file = state_file
        self.poll_once = lambda now=None: PollOutcome(
            WatchState("o/r", utc_timestamp(NOW), "2026-06-01T11:00:00Z", (5,), 2),
            (MergedPullRequest(5, "Add guard", "2026-06-01T11:00:00Z"),),
        )


def test_once_run_polls_through_the_watcher_and_prints_json(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
):
    monkeypatch.setattr(watch_merges, "MergeQueueWatcher", FakeWatcher)
    args = build_parser().parse_args(
        [
            "watch-merges",
            "--repo",
            "o/r",
            "--state-file",
            str(_state_file(tmp_path)),
            "--target-worktree",
            str(tmp_path),
            "--once",
            "--json",
        ]
    )
    assert args._run(args) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload == {
        "repo": "o/r",
        "merge_queue_length": 2,
        "merged": [{"number": 5, "title": "Add guard", "merged_at": "2026-06-01T11:00:00Z"}],
    }


def _git_repo_without_a_remote(tmp_path: Path) -> Path:
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True, capture_output=True)
    return tmp_path


def test_status_with_a_state_file_needs_no_github_remote(tmp_path: Path, capsys: pytest.CaptureFixture):
    worktree = _git_repo_without_a_remote(tmp_path)
    state_path = tmp_path / "state.json"
    save_watch_state(WatchState("o/r", utc_timestamp(datetime.now(UTC)), WATERMARK, (), 0), state_path)
    args = build_parser().parse_args(
        ["watch-merges", "--status", "--state-file", str(state_path), "--target-worktree", str(worktree)]
    )
    assert args._run(args) == 0
    assert "watch-merges: fresh" in capsys.readouterr().out


def test_once_without_a_github_remote_exits_one_with_a_clean_error(tmp_path: Path, capsys: pytest.CaptureFixture):
    worktree = _git_repo_without_a_remote(tmp_path)
    args = build_parser().parse_args(
        ["watch-merges", "--once", "--state-file", str(tmp_path / "s.json"), "--target-worktree", str(worktree)]
    )
    assert args._run(args) == 1
    assert "Error:" in capsys.readouterr().err


POLL_PAYLOAD = {
    "repo": "o/r",
    "merge_queue_length": 2,
    "merged": [{"number": 5, "title": "Add guard", "merged_at": "2026-06-01T11:00:00Z"}],
}
FAILED_RECHECK = budget_recheck_trigger.TriggerOutcome(failures=("the fetch of main failed",))


class TriggerRecorder:
    def __init__(self) -> None:
        self.triggers: list[budget_recheck_trigger.RecheckTrigger] = []

    def __call__(self, trigger: budget_recheck_trigger.RecheckTrigger) -> budget_recheck_trigger.TriggerOutcome:
        self.triggers.append(trigger)
        return FAILED_RECHECK


@pytest.fixture
def recorder(monkeypatch: pytest.MonkeyPatch) -> TriggerRecorder:
    trigger_recorder = TriggerRecorder()
    monkeypatch.setattr(watch_merges, "MergeQueueWatcher", FakeWatcher)
    monkeypatch.setattr(watch_merges, "repo_from_remote", lambda _worktree=None: "O/R")
    monkeypatch.setattr(budget_recheck_trigger, "run_budget_recheck", trigger_recorder)
    return trigger_recorder


def _watch_args(tmp_path: Path, *options: str):
    worktree_and_state = ["--target-worktree", str(tmp_path), "--state-file", str(_state_file(tmp_path))]
    return build_parser().parse_args(["watch-merges", *worktree_and_state, "--json", *options])


def test_budget_recheck_is_on_by_default_and_the_help_says_it_may_comment(capsys: pytest.CaptureFixture):
    assert build_parser().parse_args(["watch-merges"]).no_budget_recheck is False
    with pytest.raises(SystemExit):
        build_parser().parse_args(["watch-merges", "--help"])
    command_help = capsys.readouterr().out
    assert "--no-budget-recheck" in command_help and "comment" in command_help


def test_each_poll_runs_the_trigger_and_prints_its_lines_to_stderr_only(
    tmp_path: Path, recorder: TriggerRecorder, capsys: pytest.CaptureFixture
):
    args = _watch_args(tmp_path, "--repo", "o/r", "--once")
    assert args._run(args) == 0
    captured = capsys.readouterr()
    assert json.loads(captured.out) == POLL_PAYLOAD
    assert captured.err == "budget re-check failed: the fetch of main failed\n"
    [trigger] = recorder.triggers
    assert (trigger.repo_dir, trigger.repo, trigger.base) == (str(tmp_path), "O/R", "main")
    assert trigger.state_file == _state_file(tmp_path).with_name("o-r.budget-recheck.json")


def test_the_loop_runs_the_trigger_after_every_poll(
    tmp_path: Path, recorder: TriggerRecorder, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
):
    slept: list[int] = []

    def interrupt_the_second_sleep(seconds: int) -> None:
        slept.append(seconds)
        if len(slept) == 2:
            raise KeyboardInterrupt

    monkeypatch.setattr(watch_merges_command, "time", SimpleNamespace(sleep=interrupt_the_second_sleep))
    args = _watch_args(tmp_path, "--repo", "o/r")
    assert args._run(args) == 0
    assert (len(recorder.triggers), slept) == (2, [240, 240])
    assert capsys.readouterr().out.count('"merge_queue_length"') == 2


def test_no_budget_recheck_keeps_the_poll_read_only(
    tmp_path: Path, recorder: TriggerRecorder, capsys: pytest.CaptureFixture
):
    args = _watch_args(tmp_path, "--repo", "o/r", "--once", "--no-budget-recheck")
    assert args._run(args) == 0
    captured = capsys.readouterr()
    assert (json.loads(captured.out), captured.err, recorder.triggers) == (POLL_PAYLOAD, "", [])


def test_the_trigger_is_disabled_when_origin_is_not_the_watched_repository(
    tmp_path: Path, recorder: TriggerRecorder, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
):
    monkeypatch.setattr(watch_merges, "repo_from_remote", lambda _worktree=None: "other/fork")
    args = _watch_args(tmp_path, "--repo", "o/r", "--once")
    assert args._run(args) == 0
    captured = capsys.readouterr()
    assert json.loads(captured.out) == POLL_PAYLOAD
    assert captured.err == "budget re-check disabled: origin is other/fork, the watched repository is o/r\n"
    assert recorder.triggers == []


def test_a_budget_merge_is_flagged_through_the_command(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
):
    _, work = build_flow_repos(tmp_path, {MODULE_BUDGET_CONFIG: _budgets(10), FEATURE: LINE * 2})
    head = commit_on(work, FLOW_BRANCH, {FEATURE: LINE * 8}, "grow feature")
    _git(work, "push", "-q", "origin", f"{head}:refs/pull/7/head")
    base_commit = commit_on(work, "main", {MODULE_BUDGET_CONFIG: _budgets(5)}, "tighten budget")
    listing = [{"number": 7, "headRefName": FLOW_BRANCH, "baseRefName": "main", "headRefOid": head}]
    run = RecordingRun(listing, {"comments": []}, (0, ""))
    monkeypatch.setattr(watch_merges, "MergeQueueWatcher", FakeWatcher)
    monkeypatch.setattr(watch_merges, "repo_from_remote", lambda _worktree=None: "o/r")
    fake_gh_adapter = GitHubAdapter(str(work), None, run=run, which=lambda _: "/usr/bin/gh")
    monkeypatch.setattr(watch_merges_command, "GitHubAdapter", lambda _worktree: fake_gh_adapter)
    args = build_parser().parse_args(
        ["watch-merges", "--target-worktree", str(work), "--state-file", str(_state_file(tmp_path)), "--once", "--json"]
    )
    assert args._run(args) == 0
    captured = capsys.readouterr()
    assert json.loads(captured.out) == POLL_PAYLOAD
    assert "budget re-check: pull request #7 flagged rerun_from=review" in captured.err
    assert [argv[1:3] for argv in run.calls] == [["pr", "list"], ["pr", "view"], ["pr", "comment"]]
    comment = run.calls[2][run.calls[2].index("--body") + 1]
    assert f"`{FEATURE}`: 8 lines, limit 5" in comment and "rerun_from=review" in comment
    record = json.loads(_state_file(tmp_path).with_name("o-r.budget-recheck.json").read_text(encoding="utf-8"))
    assert record == {"base": "main", "base_commit": base_commit}
    assert sorted(path.name for path in _state_file(tmp_path).parent.iterdir()) == ["o-r.budget-recheck.json"]
