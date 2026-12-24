from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor.flow.github.adapter import GitHubAdapter
from sandbox_executor.flow.github.watch_merges import guard_read_only_gh_args
from sandbox_executor.flow.in_flight import MAX_LISTED_PULL_REQUESTS
from sandbox_executor.git import resolve_ref
from sandbox_executor.module_budget_guard import MODULE_BUDGET_CONFIG
from sandbox_executor.orchestration.budget_merge_recheck import BudgetViolation, RecheckResult
from sandbox_executor.orchestration.budget_recheck_trigger import (
    MARKER_FORMAT,
    NO_RECORDED_BASE,
    STATE_FILE_SUFFIX,
    RecheckTrigger,
    TriggerOutcome,
    comment_body,
    run_budget_recheck,
    watched_config_paths,
)
from tests.flow.helpers import _git
from tests.ledger_conflict_repos import FLOW_BRANCH, build_flow_repos, commit_on
from tests.orchestration.test_budget_merge_recheck import FEATURE, LINE, _budgets

OTHER_FLOW_BRANCH = "I-1-x/P-2-y/E-4-z/_"
TIGHTER_BUDGET = {MODULE_BUDGET_CONFIG: _budgets(5)}
UNRELATED_PATHS = ["README.md", "holon-config/world/ruleset.md", "docs/pyproject.toml.md"]
HYGIENE_PATHS = [MODULE_BUDGET_CONFIG, "holon-config/hygiene/other.json", "holon-config/hygiene/nested/limits.json"]
PYTHON_LINT_PATHS = ["pyproject.toml", "apps/sandbox-executor/pyproject.toml", "ruff.toml", "apps/demo/.ruff.toml"]
OTHER_LINT_PATHS = [".pre-commit-config.yaml", ".prettierrc.json", ".prettierignore"]


class FakeGh:
    def __init__(self) -> None:
        self.rows: list[Any] = []
        self.comments: dict[int, list[str]] = {}
        self.calls: list[list[str]] = []
        self.failing_verbs: set[str] = set()

    def __call__(self, argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        args = argv[1:]
        self.calls.append(args)
        verb = " ".join(args[:2])
        if verb in self.failing_verbs:
            return subprocess.CompletedProcess(argv, 1, "", f"{verb} is down")
        if verb == "pr list":
            return subprocess.CompletedProcess(argv, 0, json.dumps(self.rows), "")
        if verb == "pr view":
            bodies = [{"body": body} for body in self.comments.get(int(args[2]), [])]
            return subprocess.CompletedProcess(argv, 0, json.dumps({"comments": bodies}), "")
        if verb == "pr comment":
            self.comments.setdefault(int(args[2]), []).append(args[args.index("--body") + 1])
            return subprocess.CompletedProcess(argv, 0, "", "")
        pytest.fail(f"unexpected gh call: {args}")

    @property
    def written(self) -> list[list[str]]:
        return [call for call in self.calls if call[:2] == ["pr", "comment"]]


@pytest.fixture
def work(tmp_path: Path) -> Path:
    base_files = {MODULE_BUDGET_CONFIG: _budgets(10), FEATURE: LINE * 2, "README.md": "base\n"}
    _, repository = build_flow_repos(tmp_path, base_files)
    return repository


def _fake_gh_and_trigger(repository: Path) -> tuple[FakeGh, RecheckTrigger]:
    gh = FakeGh()
    adapter = GitHubAdapter(str(repository), None, run=gh, which=lambda _: "/usr/bin/gh")
    state_file = repository.parent / "state" / f"o-r{STATE_FILE_SUFFIX}"
    return gh, RecheckTrigger(adapter, str(repository), "o/r", "main", state_file)


def _row(number: Any, head: str, branch: str = FLOW_BRANCH, base: str = "main") -> dict[str, Any]:
    return {"number": number, "headRefName": branch, "baseRefName": base, "headRefOid": head}


def _open_flow_pr(work: Path, gh: FakeGh, number: int, files: dict[str, str | None], **row: str) -> str:
    head = commit_on(work, FLOW_BRANCH, files, f"change of pull request {number}")
    _git(work, "push", "-q", "origin", f"{head}:refs/pull/{number}/head")
    gh.rows.append(_row(number, head, **row))
    return head


def test_without_a_record_every_flow_pr_is_rechecked_once_and_the_failing_one_is_flagged(work: Path):
    gh, trigger = _fake_gh_and_trigger(work)
    head = _open_flow_pr(work, gh, 7, {FEATURE: LINE * 8})
    base_commit = commit_on(work, "main", TIGHTER_BUDGET, "tighten budget")
    worktree_before = (_git(work, "rev-parse", "HEAD"), _git(work, "status", "--porcelain"))

    outcome = run_budget_recheck(trigger)

    assert outcome == TriggerOutcome(base_commit, (NO_RECORDED_BASE,), 1, flagged=(7,))
    assert outcome.lines == (
        f"budget re-check: base {base_commit} has no recorded base commit before it; flow pull requests checked: 1",
        "budget re-check: pull request #7 flagged rerun_from=review",
    )
    [body] = gh.comments[7]
    assert body.startswith(MARKER_FORMAT.format(head=head, base=base_commit))
    base_line = (
        f"Base commit `{base_commit}`; no recorded base commit before it, so the changed configuration is not known."
    )
    assert base_line in body.splitlines()
    for expected in (f"`{FEATURE}`: 8 lines, limit 5", f"`{head}`", f"`{base_commit}`", "rerun_from=review"):
        assert expected in body
    assert json.loads(trigger.state_file.read_text(encoding="utf-8")) == {"base": "main", "base_commit": base_commit}
    assert len(gh.written) == 1
    for call in gh.calls:
        assert call in gh.written or guard_read_only_gh_args(call) == call
        assert call[call.index("--repo") + 1] == "o/r"
    calls_of_the_first_run = list(gh.calls)
    assert run_budget_recheck(trigger) == TriggerOutcome(base_commit)
    assert gh.calls == calls_of_the_first_run
    assert (_git(work, "rev-parse", "HEAD"), _git(work, "status", "--porcelain")) == worktree_before


def test_a_merge_that_changes_no_watched_path_calls_no_gh_and_advances_the_record(work: Path):
    gh, trigger = _fake_gh_and_trigger(work)
    _open_flow_pr(work, gh, 7, {FEATURE: LINE * 8})
    assert run_budget_recheck(trigger).flagged == ()
    calls_of_the_first_run = list(gh.calls)
    base_commit = commit_on(work, "main", {"README.md": "changed\n"}, "unrelated merge")

    outcome = run_budget_recheck(trigger)

    assert outcome == TriggerOutcome(base_commit)
    assert outcome.lines == ()
    assert gh.calls == calls_of_the_first_run
    assert json.loads(trigger.state_file.read_text(encoding="utf-8"))["base_commit"] == base_commit


def test_a_budget_tightening_merge_flags_the_pr_and_the_marker_stops_a_repeat(work: Path):
    gh, trigger = _fake_gh_and_trigger(work)
    _open_flow_pr(work, gh, 7, {FEATURE: LINE * 8})
    assert run_budget_recheck(trigger).flagged == ()
    record_before_the_merge = trigger.state_file.read_text(encoding="utf-8")
    base_commit = commit_on(work, "main", TIGHTER_BUDGET, "tighten budget")

    outcome = run_budget_recheck(trigger)

    assert outcome == TriggerOutcome(base_commit, (MODULE_BUDGET_CONFIG,), 1, flagged=(7,))
    assert outcome.lines[0] == (
        f"budget re-check: base {base_commit} changed {MODULE_BUDGET_CONFIG}; flow pull requests checked: 1"
    )
    assert f"Base commit `{base_commit}`; changed configuration: `{MODULE_BUDGET_CONFIG}`." in gh.comments[7][0]
    trigger.state_file.write_text(record_before_the_merge, encoding="utf-8")
    assert run_budget_recheck(trigger) == outcome
    assert len(gh.comments[7]) == 1


def test_a_config_change_among_several_merges_is_seen(work: Path):
    _, trigger = _fake_gh_and_trigger(work)
    run_budget_recheck(trigger)
    commit_on(work, "main", {"README.md": "first\n"}, "unrelated merge")
    commit_on(work, "main", TIGHTER_BUDGET, "tighten budget")
    base_commit = commit_on(work, "main", {"docs/notes.md": "second\n"}, "another unrelated merge")

    outcome = run_budget_recheck(trigger)

    assert (outcome.base_commit, outcome.changed_paths) == (base_commit, (MODULE_BUDGET_CONFIG,))


def test_a_truncated_listing_is_a_failure_that_keeps_the_record(work: Path):
    gh, trigger = _fake_gh_and_trigger(work)
    head = _open_flow_pr(work, gh, 7, {FEATURE: LINE * 8})
    commit_on(work, "main", TIGHTER_BUDGET, "tighten budget")
    gh.rows = [_row(number, head) for number in range(1, MAX_LISTED_PULL_REQUESTS + 2)]

    outcome = run_budget_recheck(trigger)

    assert len(outcome.failures) == 1 and "not complete" in outcome.failures[0]
    assert outcome.lines[0].startswith("budget re-check failed:")
    assert (gh.comments, trigger.state_file.exists()) == ({}, False)


MALFORMED_ROWS = [_row(0, "a" * 40), _row(True, "a" * 40), _row(7, "refs/heads/main"), _row(7, None), "not an object"]


@pytest.mark.parametrize("row", MALFORMED_ROWS)
def test_a_malformed_flow_row_fails_closed(work: Path, row: Any):
    gh, trigger = _fake_gh_and_trigger(work)
    gh.rows = [row]

    outcome = run_budget_recheck(trigger)

    assert len(outcome.failures) == 1 and " row " in outcome.failures[0]
    assert (len(gh.calls), gh.written, trigger.state_file.exists()) == (1, [], False)


def test_pull_requests_from_other_branches_or_bases_are_not_rechecked(work: Path):
    gh, trigger = _fake_gh_and_trigger(work)
    head = _open_flow_pr(work, gh, 7, {FEATURE: LINE * 8})
    gh.rows.append(_row(8, head, branch="feature/hand-made"))
    gh.rows.append(_row(9, head, branch=OTHER_FLOW_BRANCH, base="release"))
    base_commit = commit_on(work, "main", TIGHTER_BUDGET, "tighten budget")

    outcome = run_budget_recheck(trigger)

    assert (outcome.checked, outcome.flagged, outcome.failures) == (1, (7,), ())
    assert list(gh.comments) == [7]
    assert json.loads(trigger.state_file.read_text(encoding="utf-8"))["base_commit"] == base_commit


def test_a_conflict_is_reported_but_not_flagged(work: Path):
    gh, trigger = _fake_gh_and_trigger(work)
    _open_flow_pr(work, gh, 7, {"README.md": "from the flow\n", FEATURE: LINE * 8})
    commit_on(work, "main", TIGHTER_BUDGET, "tighten budget")
    base_commit = commit_on(work, "main", {"README.md": "from main\n"}, "conflicting merge")

    outcome = run_budget_recheck(trigger)

    assert (outcome.checked, outcome.flagged, outcome.conflicts, outcome.failures) == (1, (), (7,), ())
    conflict_line = f"budget re-check: pull request #7 conflicts with base {base_commit}; its budget was not checked"
    assert outcome.lines[1:] == (conflict_line,)
    assert gh.written == []
    assert json.loads(trigger.state_file.read_text(encoding="utf-8"))["base_commit"] == base_commit


def test_a_comment_failure_keeps_the_record_so_the_next_poll_retries(work: Path):
    gh, trigger = _fake_gh_and_trigger(work)
    _open_flow_pr(work, gh, 7, {FEATURE: LINE * 8})
    base_commit = commit_on(work, "main", TIGHTER_BUDGET, "tighten budget")
    gh.failing_verbs.add("pr comment")

    failed = run_budget_recheck(trigger)

    assert (failed.flagged, len(failed.failures)) == ((), 1)
    assert "pull request #7: gh pr comment failed" in failed.lines[-1]
    assert trigger.state_file.exists() is False
    gh.failing_verbs.clear()
    assert run_budget_recheck(trigger).flagged == (7,)
    assert len(gh.comments[7]) == 1
    assert json.loads(trigger.state_file.read_text(encoding="utf-8"))["base_commit"] == base_commit


def test_a_held_back_record_repeats_the_comment_only_after_another_watched_change(work: Path):
    gh, trigger = _fake_gh_and_trigger(work)
    head = _open_flow_pr(work, gh, 7, {FEATURE: LINE * 8})
    gh.rows.append(_row(8, head, branch=OTHER_FLOW_BRANCH))
    flagged_base = commit_on(work, "main", TIGHTER_BUDGET, "tighten budget")
    assert run_budget_recheck(trigger).flagged == (7,)
    for number in range(2):
        commit_on(work, "main", {"README.md": f"unrelated {number}\n"}, "unrelated merge")

        outcome = run_budget_recheck(trigger)

        assert (outcome.flagged, len(outcome.failures)) == ((7,), 1)
        assert outcome.failures[0].startswith("pull request #8:")
    assert [body.splitlines()[0] for body in gh.comments[7]] == [MARKER_FORMAT.format(head=head, base=flagged_base)]
    assert trigger.state_file.exists() is False
    watched_base = commit_on(work, "main", {"ruff.toml": "line-length = 120\n"}, "lint config merge")
    assert run_budget_recheck(trigger).flagged == (7,)
    assert [body.splitlines()[0] for body in gh.comments[7]][1:] == [MARKER_FORMAT.format(head=head, base=watched_base)]


@pytest.mark.parametrize("held_back", [False, True])
def test_a_reverted_and_relanded_tightening_flags_the_unchanged_head_again(work: Path, held_back: bool):
    gh, trigger = _fake_gh_and_trigger(work)
    head = _open_flow_pr(work, gh, 7, {FEATURE: LINE * 8})
    if held_back:
        gh.rows.append(_row(8, head, branch=OTHER_FLOW_BRANCH))
    flagged_base = commit_on(work, "main", TIGHTER_BUDGET, "tighten budget")
    assert run_budget_recheck(trigger).flagged == (7,)
    commit_on(work, "main", {MODULE_BUDGET_CONFIG: _budgets(10)}, "revert the tightening")
    assert run_budget_recheck(trigger).flagged == ()
    relanded_base = commit_on(work, "main", TIGHTER_BUDGET, "re-land the tightening")

    outcome = run_budget_recheck(trigger)

    assert (outcome.base_commit, outcome.flagged) == (relanded_base, (7,))
    run_budget_recheck(trigger)
    markers = [MARKER_FORMAT.format(head=head, base=base) for base in (flagged_base, relanded_base)]
    assert [body.splitlines()[0] for body in gh.comments[7]] == markers
    assert f"Base commit `{relanded_base}`" in gh.comments[7][1]
    assert trigger.state_file.exists() is not held_back


def test_a_watched_change_that_lands_by_a_merge_commit_repeats_the_comment_of_a_held_back_record(work: Path):
    gh, trigger = _fake_gh_and_trigger(work)
    head = _open_flow_pr(work, gh, 7, {FEATURE: LINE * 8})
    gh.rows.append(_row(8, head, branch=OTHER_FLOW_BRANCH))
    commit_on(work, "main", TIGHTER_BUDGET, "tighten budget")
    assert run_budget_recheck(trigger).flagged == (7,)
    _git(work, "checkout", "-q", "-B", "side", "origin/main")
    side_commit = commit_on(work, "side", {"ruff.toml": "line-length = 120\n"}, "lint config on a side branch")
    _git(work, "checkout", "-q", "-B", "main", "origin/main")
    _git(work, "merge", "-q", "--no-ff", "-m", "merge the side branch", side_commit)
    merge_commit = _git(work, "rev-parse", "HEAD")
    _git(work, "push", "-q", "origin", "HEAD:refs/heads/main")
    _git(work, "checkout", "-q", FLOW_BRANCH)

    assert run_budget_recheck(trigger).flagged == (7,)

    assert len(gh.comments[7]) == 2
    assert gh.comments[7][1].startswith(MARKER_FORMAT.format(head=head, base=merge_commit))


def test_a_marker_of_another_head_or_an_unknown_base_does_not_stop_the_comment(work: Path):
    gh, trigger = _fake_gh_and_trigger(work)
    head = _open_flow_pr(work, gh, 7, {FEATURE: LINE * 8})
    base_commit = commit_on(work, "main", TIGHTER_BUDGET, "tighten budget")
    gh.comments[7] = [
        MARKER_FORMAT.format(head="a" * 40, base=base_commit),
        MARKER_FORMAT.format(head=head, base="b" * 40),
        MARKER_FORMAT.format(head=head, base="abc"),
    ]

    assert run_budget_recheck(trigger).flagged == (7,)

    assert len(gh.comments[7]) == 4
    assert gh.comments[7][3].startswith(MARKER_FORMAT.format(head=head, base=base_commit))


def test_a_pr_whose_merged_budget_is_malformed_is_a_named_failure_that_keeps_the_record(work: Path):
    gh, trigger = _fake_gh_and_trigger(work)
    _open_flow_pr(work, gh, 7, {FEATURE: LINE * 12})
    _open_flow_pr(work, gh, 8, {MODULE_BUDGET_CONFIG: "{not json"})

    outcome = run_budget_recheck(trigger)

    assert (outcome.checked, outcome.flagged, outcome.conflicts) == (2, (7,), ())
    [failure] = outcome.failures
    assert failure.startswith(f"pull request #8: {MODULE_BUDGET_CONFIG} in the merged tree is malformed")
    assert outcome.lines[-1].startswith("budget re-check failed: pull request #8:")
    assert (list(gh.comments), trigger.state_file.exists()) == ([7], False)


def test_a_malformed_budget_merged_to_the_base_fails_the_pr_without_a_flag(work: Path):
    gh, trigger = _fake_gh_and_trigger(work)
    _open_flow_pr(work, gh, 7, {FEATURE: LINE * 8})
    commit_on(work, "main", {MODULE_BUDGET_CONFIG: "{not json"}, "malformed budget")

    outcome = run_budget_recheck(trigger)

    assert (outcome.checked, outcome.flagged, outcome.conflicts) == (1, (), ())
    [failure] = outcome.failures
    assert failure.startswith("pull request #7:")
    assert (gh.written, trigger.state_file.exists()) == ([], False)


@pytest.mark.parametrize("verb", ["pr list", "pr view"])
def test_a_listing_or_comment_read_failure_keeps_the_record(work: Path, verb: str):
    gh, trigger = _fake_gh_and_trigger(work)
    _open_flow_pr(work, gh, 7, {FEATURE: LINE * 8})
    commit_on(work, "main", TIGHTER_BUDGET, "tighten budget")
    gh.failing_verbs.add(verb)

    outcome = run_budget_recheck(trigger)

    assert len(outcome.failures) == 1 and f"gh {verb} failed: {verb} is down" in outcome.failures[0]
    assert (outcome.flagged, gh.written, trigger.state_file.exists()) == ((), [], False)


def test_a_fetch_failure_is_reported_and_never_raises(tmp_path: Path):
    repository = tmp_path / "no-origin"
    _git(tmp_path, "init", "-q", "-b", "main", str(repository))
    gh, trigger = _fake_gh_and_trigger(repository)

    outcome = run_budget_recheck(trigger)

    assert (outcome.base_commit, len(outcome.failures)) == (None, 1)
    assert len(outcome.lines) == 1 and "\n" not in outcome.lines[0]
    assert (gh.calls, trigger.state_file.exists()) == ([], False)


@pytest.mark.parametrize(("base", "repo"), [("-main", "o/r"), ("main\n", "o/r"), ("main", "o/r/x"), ("main", "--x")])
def test_an_unlisted_base_or_repository_name_is_refused_before_any_command(work: Path, base: str, repo: str):
    gh, trigger = _fake_gh_and_trigger(work)
    refused = RecheckTrigger(trigger.adapter, trigger.repo_dir, repo, base, trigger.state_file)

    outcome = run_budget_recheck(refused)

    assert len(outcome.failures) == 1 and outcome.failures[0].startswith("refusing")
    assert (gh.calls, trigger.state_file.exists()) == ([], False)


def test_a_missing_pull_request_ref_fails_only_that_pull_request(work: Path):
    gh, trigger = _fake_gh_and_trigger(work)
    head = _open_flow_pr(work, gh, 7, {FEATURE: LINE * 8})
    gh.rows.append(_row(8, head, branch=OTHER_FLOW_BRANCH))
    commit_on(work, "main", TIGHTER_BUDGET, "tighten budget")

    outcome = run_budget_recheck(trigger)

    assert (outcome.checked, outcome.flagged, len(outcome.failures)) == (1, (7,), 1)
    assert outcome.failures[0].startswith("pull request #8:")
    assert list(gh.comments) == [7]
    assert trigger.state_file.exists() is False


@pytest.mark.parametrize(
    "record",
    ["{not json", "[]", '{"base": "release", "base_commit": "BASE"}', '{"base": "main", "base_commit": "UNKNOWN"}'],
)
def test_an_unusable_record_rechecks_once(work: Path, record: str):
    base_commit = _git(work, "rev-parse", "origin/main")
    gh, trigger = _fake_gh_and_trigger(work)
    trigger.state_file.parent.mkdir(parents=True)
    content = record.replace("BASE", base_commit).replace("UNKNOWN", "0" * 40)
    trigger.state_file.write_text(content, encoding="utf-8")

    outcome = run_budget_recheck(trigger)

    assert outcome == TriggerOutcome(base_commit, (NO_RECORDED_BASE,))
    assert [call[:2] for call in gh.calls] == [["pr", "list"]]
    assert json.loads(trigger.state_file.read_text(encoding="utf-8")) == {"base": "main", "base_commit": base_commit}


def test_a_watcher_clone_without_the_head_objects_fetches_them(work: Path, tmp_path: Path):
    watcher_clone = tmp_path / "watcher"
    gh, trigger = _fake_gh_and_trigger(watcher_clone)
    head = _open_flow_pr(work, gh, 7, {FEATURE: LINE * 8})
    commit_on(work, "main", TIGHTER_BUDGET, "tighten budget")
    origin = str(tmp_path / "origin.git")
    _git(tmp_path, "clone", "-q", "--no-local", "--single-branch", "--branch", "main", origin, str(watcher_clone))
    base_after_the_clone = commit_on(work, "main", {"docs/notes.md": "later\n"}, "merge after the clone")
    assert resolve_ref(str(watcher_clone), f"{head}^{{commit}}") is None

    outcome = run_budget_recheck(trigger)

    assert (outcome.base_commit, outcome.flagged, outcome.failures) == (base_after_the_clone, (7,), ())
    assert MARKER_FORMAT.format(head=head, base=base_after_the_clone) in gh.comments[7][0]


@pytest.mark.parametrize("watched", [*HYGIENE_PATHS, *PYTHON_LINT_PATHS, *OTHER_LINT_PATHS])
def test_watched_paths(watched: str):
    assert watched_config_paths([*UNRELATED_PATHS, watched]) == (watched,)
    assert watched_config_paths(UNRELATED_PATHS) == ()


def test_the_comment_lists_at_most_fifty_modules_and_leaves_out_unprintable_paths():
    printable = tuple(BudgetViolation(f"apps/demo/src/demo/module_{index}.py", 9, 5) for index in range(60))
    unprintable = BudgetViolation("apps/demo/src/demo/bad` name.py", 9, 5)
    result = RecheckResult(7, "a" * 40, "stale_budget", (unprintable, *printable), "review")

    body = comment_body(result, "b" * 40, (MODULE_BUDGET_CONFIG, "holon-config/hygiene/bad` name.json"))

    assert body.count("- `apps/demo/src/demo/module_") == 50
    assert "bad` name" not in body
    assert "- and 11 more modules over their limit" in body
    assert f"`{MODULE_BUDGET_CONFIG}, 1 with unprintable names`" in body
