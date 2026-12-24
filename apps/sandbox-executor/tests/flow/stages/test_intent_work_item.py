from __future__ import annotations

import functools
import json
import subprocess
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor.flow import FlowContext, StageResult, StageStatus
from sandbox_executor.flow.github.adapter_runner import GhResult
from sandbox_executor.flow.github.issues import GitHubIssues
from sandbox_executor.flow.github.pr_metadata import generate_semantic_pr_metadata
from sandbox_executor.flow.stages import intent as intent_module
from sandbox_executor.flow.stages.intent import IntentStage, release_flow_work_item
from sandbox_executor.intent_assumption_rules import default_assumptions_fields

from tests.flow.helpers import FakeRoleAgents, _dispatch_context, _git
from tests.test_intent_creator import _run_intent_creator

OPEN_ISSUE = {"state": "OPEN", "title": "Add work_item support", "body": "Drive issue #815 from the flow."}


class _ScriptedGh:
    def __init__(self, result: GhResult) -> None:
        self.result = result
        self.calls: list[list[str]] = []

    def __call__(self, args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        self.calls.append(list(args))
        return subprocess.CompletedProcess(args, self.result.returncode, self.result.stdout, self.result.stderr)


def _stage(tmp_path: Path, intent_data: dict[str, Any]) -> IntentStage:
    context = FlowContext(target_worktree=str(tmp_path), token_reduce=False, intent_data=intent_data)
    return IntentStage(context, "2026-12-14T13:03:51Z", intent_data)


ISSUES = functools.partial(GitHubIssues, "/tmp/repo", which=lambda name: "/usr/bin/gh")


def test_an_intent_without_work_item_never_contacts_github(tmp_path: Path) -> None:
    run = _ScriptedGh(GhResult(True, 0, "", ""))
    stage = _stage(tmp_path, {"goal": "Keep behaving as before"})

    assert stage.load_work_item(ISSUES(run=run)) is None
    assert run.calls == []
    assert "work_item_context" not in stage.intent_data


@pytest.mark.parametrize(("work_item",), [(True,), ("815",), (0,), (-3,)])
def test_invalid_work_item_values_fail_validation_cleanly(tmp_path: Path, work_item: Any) -> None:
    stage = _stage(tmp_path, {"goal": "g", "work_item": work_item})

    error = stage.validation_error()

    assert error is not None and "work_item" in error


def test_stage_one_populates_work_item_context_without_writing_labels(tmp_path: Path) -> None:
    run = _ScriptedGh(GhResult(True, 0, json.dumps(OPEN_ISSUE), ""))
    stage = _stage(tmp_path, {"goal": "g", "work_item": 815})

    assert stage.load_work_item(ISSUES(run=run)) is None
    assert stage.intent_data["work_item_context"] == {
        "number": 815,
        "title": OPEN_ISSUE["title"],
        "body": OPEN_ISSUE["body"],
    }
    assert run.calls == [["gh", "issue", "view", "815", "--json", "state,title,body"]]


@pytest.mark.parametrize(
    ("result", "expected"),
    [
        (GhResult(True, 0, json.dumps({**OPEN_ISSUE, "state": "CLOSED"}), ""), "closed"),
        (GhResult(True, 1, "", "could not resolve to an issue with number: 815"), "does not exist"),
    ],
)
def test_closed_or_missing_issues_fail_stage_one_naming_the_number(
    tmp_path: Path, result: GhResult, expected: str
) -> None:
    stage = _stage(tmp_path, {"goal": "g", "work_item": 815})

    failure = stage.load_work_item(ISSUES(run=_ScriptedGh(result)))

    assert failure is not None and failure.status is StageStatus.FAILED
    assert "#815" in (failure.error or "") and expected in (failure.error or "")


@pytest.mark.parametrize(
    "result",
    [
        GhResult(True, 1, "", "HTTP 401: Bad credentials"),
        GhResult(True, 127, "", "timed out after 60 seconds", error="timed out after 60 seconds"),
    ],
)
def test_github_outages_warn_without_failing_stage_one(tmp_path: Path, result: GhResult) -> None:
    stage = _stage(tmp_path, {"goal": "g", "work_item": 815})

    assert stage.load_work_item(ISSUES(run=_ScriptedGh(result))) is None
    assert "work_item_context" not in stage.intent_data


def test_a_missing_gh_cli_warns_without_failing_stage_one(tmp_path: Path) -> None:
    stage = _stage(tmp_path, {"goal": "g", "work_item": 815})
    issues = GitHubIssues(str(tmp_path), run=_ScriptedGh(GhResult(True, 0, "", "")), which=lambda name: None)

    assert stage.load_work_item(issues) is None
    assert "work_item_context" not in stage.intent_data


class _LabelledIssueGh:
    def __init__(self) -> None:
        self.calls: list[list[str]] = []

    def __call__(self, args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        self.calls.append(list(args))
        labels = json.dumps({"labels": [{"name": "in-progress"}, {"name": "type:task"}]})
        return subprocess.CompletedProcess(args, 0, labels if "view" in args else "", "")


def test_release_flow_work_item_removes_stale_column_labels_without_closing_the_issue(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run = _LabelledIssueGh()
    monkeypatch.setattr(
        intent_module,
        "GitHubIssues",
        lambda repo_dir, proxy_env: GitHubIssues(repo_dir, proxy_env, run=run, which=lambda name: "/usr/bin/gh"),
    )
    context = FlowContext(target_worktree=str(tmp_path), token_reduce=False, intent_data={"work_item": 815})

    assert release_flow_work_item(context) is True
    assert run.calls == [
        ["gh", "issue", "view", "815", "--json", "labels"],
        ["gh", "issue", "edit", "815", "--remove-label", "in-progress"],
    ]
    assert all("close" not in call for call in run.calls)


def test_an_invalid_work_item_never_emits_a_pr_issue_link() -> None:
    _, body = generate_semantic_pr_metadata({"goal": "g", "work_item": "815"})

    assert "Closes #" not in body and "Refs #" not in body


def test_the_intent_ledger_row_persists_only_the_integer_work_item(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    intent_json_data = {
        **default_assumptions_fields(),
        "branch": "I-1797253424",
        "slug": "hac-flow-github-issues-v2",
        "goal": "Drive issue #815 from the flow",
        "work_item": 815,
        "work_item_context": {"number": 815, "title": OPEN_ISSUE["title"], "body": OPEN_ISSUE["body"]},
    }

    _run_calls, _start_calls, file_contents = _run_intent_creator(monkeypatch, tmp_path, intent_json_data)
    row_path = next(key for key in file_contents if "ledger/pending/intents/" in key)
    row = json.loads(file_contents[row_path].writes[-1].strip())

    assert row["work_item"] == 815
    assert "work_item_context" not in row
    assert OPEN_ISSUE["title"] not in file_contents[row_path].writes[-1]


def test_the_intent_ledger_row_records_the_recut_object(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    recut = {"supersedes_intent": "I-1797253000-first-cut", "reason": "The earlier scope left out a needed file."}
    intent_json_data = {
        **default_assumptions_fields(),
        "branch": "I-1797253424",
        "slug": "hac-flow-github-issues-v2",
        "goal": "Drive issue #815 from the flow",
        "work_item": 815,
        "recut": recut,
    }

    _run_calls, _start_calls, file_contents = _run_intent_creator(monkeypatch, tmp_path, intent_json_data)
    row_path = next(key for key in file_contents if "ledger/pending/intents/" in key)

    assert json.loads(file_contents[row_path].writes[-1].strip())["recut"] == recut


def test_release_flow_work_item_ignores_intents_without_a_valid_work_item(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def _forbidden(repo_dir: str, proxy_env: Any) -> None:
        raise AssertionError("GitHub must not be contacted without a valid work_item")

    monkeypatch.setattr(intent_module, "GitHubIssues", _forbidden)
    context = FlowContext(target_worktree=str(tmp_path), token_reduce=False, intent_data={})

    assert release_flow_work_item(context) is False


_RECUT_REASON = "The earlier scope left out a file the change needs."


def _establish(
    host: Path, agents: FakeRoleAgents, slug: str, **intent_extra: Any
) -> tuple[IntentStage, StageResult | None]:
    context = _dispatch_context(host, agents)
    context.intent_data.update({"slug": slug, "work_item": 815, "scope": ["src/app.py"], **intent_extra})
    stage = IntentStage(context, "2026-12-18T09:00:00Z", dict(context.intent_data))
    assert stage.resolve_branch() is None
    return stage, stage.establish_branch()


def _unfinished_first_cut(host: Path, agents: FakeRoleAgents) -> str:
    first, failure = _establish(host, agents, "first-cut")
    assert failure is None and agents.roles() == ["intent-creator"]
    return first.branch


@pytest.fixture
def maintainer_token(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> str:
    token = "maintainer-token-for-the-recut-tests"
    token_file = tmp_path / "maintainer_auth"
    token_file.write_text(f"{token}\n", encoding="utf-8")
    monkeypatch.setenv("HOLON_MAINTAINER_AUTH_FILE", str(token_file))
    monkeypatch.setenv("HOLON_MAINTAINER_AUTH", token)
    return token


def _forbid_the_origin_listing(monkeypatch: pytest.MonkeyPatch) -> None:
    def _forbidden(repo_dir: str) -> list[str]:
        raise AssertionError("the origin branches must not be listed")

    monkeypatch.setattr(intent_module, "_origin_branch_names", _forbidden)


def test_an_unfinished_earlier_intent_for_the_work_item_refuses_before_any_dispatch(
    flow_repos: tuple[Path, Path], tmp_path: Path
) -> None:
    host, origin = flow_repos
    agents = FakeRoleAgents(tmp_path, origin)
    first_id = _unfinished_first_cut(host, agents)

    second, failure = _establish(host, agents, "second-cut", scope=["src/"])

    assert failure is not None and failure.status is StageStatus.FAILED
    error = failure.error or ""
    assert f"intent '{first_id}'" in error and "unfinished for the same work item #815" in error
    assert error.startswith("Intent stage failed: Amend the intent and resume the unfinished flow from its checkpoint")
    assert "Resume the unfinished intent from its checkpoint" in error and '"supersedes_intent"' in error
    assert agents.roles() == ["intent-creator"]
    assert second.dispatched is False
    assert second.branch not in _git(origin, "for-each-ref", "refs/heads")


def test_a_deliberate_recut_dispatches_and_hands_the_recut_object_to_the_intent_creator(
    flow_repos: tuple[Path, Path], tmp_path: Path, maintainer_token: str
) -> None:
    host, origin = flow_repos
    agents = FakeRoleAgents(tmp_path, origin)
    recut = {"supersedes_intent": _unfinished_first_cut(host, agents), "reason": _RECUT_REASON}

    second, failure = _establish(host, agents, "second-cut", scope=["src/"], recut=recut)

    assert failure is None and second.dispatched is True
    assert agents.roles() == ["intent-creator", "intent-creator"]
    assert agents.intent_payloads[-1]["recut"] == recut
    assert second.intent_data["recut"] == recut
    assert f"{second.branch}/_" in _git(origin, "for-each-ref", "refs/heads")


def test_a_second_recut_names_only_the_unfinished_successor_of_the_superseded_intent(
    flow_repos: tuple[Path, Path], tmp_path: Path, maintainer_token: str
) -> None:
    host, origin = flow_repos
    agents = FakeRoleAgents(tmp_path, origin)
    first_id = _unfinished_first_cut(host, agents)
    first_recut = {"supersedes_intent": first_id, "reason": _RECUT_REASON}
    second, failure = _establish(host, agents, "second-cut", scope=["src/"], recut=first_recut)
    assert failure is None and second.dispatched is True

    _unnamed, refusal = _establish(host, agents, "third-cut", scope=["src/"])

    error = (refusal.error if refusal is not None else None) or ""
    assert f"intent '{second.branch}'" in error and f"intent '{first_id}'" not in error
    assert "supersedes one intent" not in error

    second_recut = {"supersedes_intent": second.branch, "reason": _RECUT_REASON}
    third, failure = _establish(host, agents, "third-cut", scope=["src/"], recut=second_recut)

    assert failure is None and third.dispatched is True
    assert agents.roles() == ["intent-creator", "intent-creator", "intent-creator"]


def test_a_deliberate_recut_without_the_maintainer_token_is_refused_and_dispatches_nothing(
    flow_repos: tuple[Path, Path], tmp_path: Path, maintainer_token: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    host, origin = flow_repos
    agents = FakeRoleAgents(tmp_path, origin)
    recut = {"supersedes_intent": _unfinished_first_cut(host, agents), "reason": _RECUT_REASON}
    monkeypatch.delenv("HOLON_MAINTAINER_AUTH")

    second, failure = _establish(host, agents, "second-cut", scope=["src/"], recut=recut)

    assert failure is not None and failure.status is StageStatus.FAILED
    error = failure.error or ""
    assert error.startswith("Intent stage failed: Amend the intent") and "HOLON_MAINTAINER_AUTH" in error
    assert maintainer_token not in error and maintainer_token not in "\n".join(second.context.logs)
    assert agents.roles() == ["intent-creator"]
    assert second.dispatched is False
    assert second.branch not in _git(origin, "for-each-ref", "refs/heads")


def test_an_accepted_recut_writes_its_reason_into_the_intent_ledger_row(
    flow_repos: tuple[Path, Path], tmp_path: Path, maintainer_token: str
) -> None:
    host, origin = flow_repos
    agents = FakeRoleAgents(tmp_path, origin)
    first_id = _unfinished_first_cut(host, agents)
    recut = {"supersedes_intent": first_id, "reason": _RECUT_REASON}

    second, failure = _establish(host, agents, "second-cut", scope=["src/"], recut=recut)

    assert failure is None
    ledger = _git(origin, "show", f"{second.branch}/_:holon-knowledge/ledger/intents.jsonl")
    row = json.loads(ledger.strip().splitlines()[-1])
    assert row["recut"]["reason"] == _RECUT_REASON
    assert row["recut"]["supersedes_intent"] == first_id


def test_a_disjoint_slice_of_the_same_work_item_is_dispatched(flow_repos: tuple[Path, Path], tmp_path: Path) -> None:
    host, origin = flow_repos
    agents = FakeRoleAgents(tmp_path, origin)
    _unfinished_first_cut(host, agents)

    _second, failure = _establish(host, agents, "second-slice", scope=["docs/guide.md"])

    assert failure is None and agents.roles() == ["intent-creator", "intent-creator"]


def test_an_earlier_intent_with_a_calibrated_ref_is_finished(flow_repos: tuple[Path, Path], tmp_path: Path) -> None:
    host, origin = flow_repos
    agents = FakeRoleAgents(tmp_path, origin)
    first_id = _unfinished_first_cut(host, agents)
    _git(host, "push", "-q", "origin", f"HEAD:refs/heads/{first_id}/P-1-CLA-X/E-2-CLA-X/calibrated")

    _second, failure = _establish(host, agents, "second-cut")

    assert failure is None and agents.roles() == ["intent-creator", "intent-creator"]


def test_an_intent_branch_without_a_row_for_its_own_intent_is_skipped_and_logged(
    flow_repos: tuple[Path, Path], tmp_path: Path
) -> None:
    host, origin = flow_repos
    agents = FakeRoleAgents(tmp_path, origin)
    _git(host, "push", "-q", "origin", "origin/main:refs/heads/I-1797000000-stale/_")

    stage, failure = _establish(host, agents, "fresh-cut")

    assert failure is None and agents.roles() == ["intent-creator"]
    assert any("Re-cut guard skipped 'I-1797000000-stale/_'" in line for line in stage.context.logs)


@pytest.mark.parametrize(
    "intent_extra",
    [
        {"work_item": None},
        {"parent_intent_id": "I-1797000000-parent"},
        {"parent_intent_id": "I-1797000000-parent/P-1-CLA-X/_"},
    ],
)
def test_an_intent_without_work_item_and_a_child_intent_never_list_the_origin_branches(
    flow_repos: tuple[Path, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch, intent_extra: dict[str, Any]
) -> None:
    host, origin = flow_repos
    agents = FakeRoleAgents(tmp_path, origin)
    _unfinished_first_cut(host, agents)
    _forbid_the_origin_listing(monkeypatch)

    _second, failure = _establish(host, agents, "second-cut", **intent_extra)

    assert failure is None and agents.roles() == ["intent-creator", "intent-creator"]


@pytest.mark.parametrize("intent_id_key", ["branch", "intent_id"])
def test_a_reused_intent_branch_never_lists_the_origin_branches(
    flow_repos: tuple[Path, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch, intent_id_key: str
) -> None:
    host, origin = flow_repos
    agents = FakeRoleAgents(tmp_path, origin)
    first_id = _unfinished_first_cut(host, agents)
    _forbid_the_origin_listing(monkeypatch)

    resumed, failure = _establish(host, agents, "first-cut", **{intent_id_key: first_id})

    assert failure is None and resumed.dispatched is False
    assert resumed.branch == first_id and agents.roles() == ["intent-creator"]


def test_a_failing_origin_listing_refuses_with_the_named_cause(
    flow_repos: tuple[Path, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    host, origin = flow_repos
    agents = FakeRoleAgents(tmp_path, origin)
    real_run_git = intent_module.run_git

    def _listing_fails(args: list[str], **kwargs: Any) -> Any:
        if args[0] == "ls-remote":
            return subprocess.CompletedProcess(args, 128, "", "fatal: unable to access 'origin'\n")
        return real_run_git(args, **kwargs)

    monkeypatch.setattr(intent_module, "run_git", _listing_fails)

    stage, failure = _establish(host, agents, "fresh-cut")

    assert failure is not None and failure.status is StageStatus.FAILED
    error = failure.error or ""
    assert "the earlier intents of work item #815 could not be read" in error
    assert "the origin branches could not be listed: fatal: unable to access 'origin'" in error
    assert agents.roles() == [] and stage.dispatched is False


def test_a_failing_fetch_of_the_unfinished_intent_branches_refuses_with_the_named_cause(
    flow_repos: tuple[Path, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    host, origin = flow_repos
    agents = FakeRoleAgents(tmp_path, origin)
    first_id = _unfinished_first_cut(host, agents)
    unfinished_refspecs = [f"+refs/heads/{first_id}/_:refs/remotes/origin/{first_id}/_"]
    real_fetch = intent_module._fetch_refspecs_error
    fetched: list[list[str]] = []

    def _unfinished_fetch_fails(repo_dir: str, refspecs: list[str]) -> str | None:
        fetched.append(refspecs)
        if refspecs == unfinished_refspecs:
            return "fatal: the remote end hung up unexpectedly"
        return real_fetch(repo_dir, refspecs)

    monkeypatch.setattr(intent_module, "_fetch_refspecs_error", _unfinished_fetch_fails)

    _second, failure = _establish(host, agents, "second-cut")

    assert failure is not None and failure.status is StageStatus.FAILED
    assert "the unfinished intent branches could not be fetched: fatal: the remote end hung up" in (failure.error or "")
    assert fetched.count(unfinished_refspecs) == 1
    assert agents.roles() == ["intent-creator"]
