from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor.cli.commands import _flow_amend_record as amend_record
from sandbox_executor.cli.commands._flow_amend_record import amendment_row, record_amendment_row
from sandbox_executor.exit_errors import CliRefusal
from sandbox_executor.flow import FlowContext
from sandbox_executor.flow.github.merge import merge_into_branch
from sandbox_executor.flow.stages.plan_amend import AMENDMENT_IN_PLACE_KEY, InPlaceAmendment
from sandbox_executor.ledger.merged import read_merged_rows_at_ref

from scripts.check_ledger_rows_append_only import check_append_only
from tests.process_helpers import checked_git

_INTENT_PREFIX = "I-1797595029-written-once"
_INTENT_BRANCH = f"{_INTENT_PREFIX}/_"
_PLAN_BRANCH = f"{_INTENT_PREFIX}/P-1797595056-CLA-X/_"
_EXECUTION_BRANCH = f"{_INTENT_PREFIX}/P-1797595056-CLA-X/E-1797596524-CLA-X/_"
_FLOW_BRANCHES = (_INTENT_BRANCH, _PLAN_BRANCH, _EXECUTION_BRANCH)
_LEDGER_DIR = "holon-knowledge/ledger"
_INTENT_LEDGER = f"{_LEDGER_DIR}/intents.jsonl"
_PENDING_INTENTS = f"{_LEDGER_DIR}/pending/intents"


def _seed_intent() -> dict[str, Any]:
    return {
        "slug": "written-once",
        "goal": "Record one amendment row once",
        "target_branch": "main",
        "scope": ["src/app.py"],
        "status": "created",
        "created_at": "2026-12-14T15:53:20Z",
        "branch": _INTENT_PREFIX,
    }


def _amended_row(amended_at: str) -> dict[str, Any]:
    in_place = InPlaceAmendment(("goal",), _PLAN_BRANCH, 1).as_metadata()
    fields = {**_seed_intent(), "goal": "A changed goal", AMENDMENT_IN_PLACE_KEY: in_place}
    for attempt_key in ("status", "created_at", "branch"):
        fields.pop(attempt_key)
    return amendment_row(_INTENT_BRANCH, _seed_intent(), fields, amended_at)


@dataclass(frozen=True)
class FlowRepos:
    host: Path
    origin: Path
    seed_commit: str

    def context(self) -> FlowContext:
        context = FlowContext(target_worktree=str(self.host), intent_data=_seed_intent())
        context.intent_branch, context.execution_branch = _INTENT_BRANCH, _EXECUTION_BRANCH
        return context

    def newest_rows(self) -> list[dict[str, Any]]:
        rows_by_branch = [
            read_merged_rows_at_ref(str(self.origin), f"refs/heads/{branch}", "intents.jsonl")
            for branch in _FLOW_BRANCHES
        ]
        return [rows[-1] for rows in rows_by_branch]

    def amended_row_count(self, branch: str) -> int:
        rows = read_merged_rows_at_ref(str(self.origin), f"refs/heads/{branch}", "intents.jsonl")
        return sum(row["status"] == "amended" for row in rows)

    def last_ledger_line(self, branch: str) -> str:
        ref = f"refs/heads/{branch}"
        fragments = checked_git(self.origin, "ls-tree", "-r", "--name-only", ref, "--", _PENDING_INTENTS).split()
        lines = [line for path in fragments for line in checked_git(self.origin, "show", f"{ref}:{path}").splitlines()]
        return lines[-1]

    def tips(self) -> list[str]:
        return [checked_git(self.origin, "rev-parse", f"refs/heads/{branch}") for branch in _FLOW_BRANCHES]

    def merge_plan_into_execution(self) -> str:
        merged_tip, reason = merge_into_branch(str(self.host), _PLAN_BRANCH, _EXECUTION_BRANCH, "merge plan")
        assert merged_tip, reason
        return merged_tip

    def append_problems(self, head: str) -> list[str]:
        problems, _ = check_append_only(self.origin, base=self.seed_commit, head=head)
        return problems


@pytest.fixture
def repos(tmp_path: Path) -> FlowRepos:
    origin, host = tmp_path / "origin.git", tmp_path / "host"
    checked_git(tmp_path, "init", "-q", "--bare", "-b", "main", str(origin))
    checked_git(tmp_path, "init", "-q", "-b", "main", str(host))
    (host / _LEDGER_DIR).mkdir(parents=True)
    (host / _INTENT_LEDGER).write_text("", encoding="utf-8")
    checked_git(host, "add", "-A")
    checked_git(host, "commit", "-q", "-m", "seed")
    checked_git(host, "remote", "add", "origin", str(origin))
    checked_git(host, "checkout", "-q", "-b", _INTENT_BRANCH)
    (host / _INTENT_LEDGER).write_text(json.dumps(_seed_intent()) + "\n", encoding="utf-8")
    checked_git(host, "commit", "-q", "-am", "intent")
    seed_commit = checked_git(host, "rev-parse", "HEAD")
    checked_git(host, "checkout", "-q", "-b", _PLAN_BRANCH)
    (host / "plan.md").write_text("plan\n", encoding="utf-8")
    checked_git(host, "add", "-A")
    checked_git(host, "commit", "-q", "-m", "plan")
    checked_git(host, "checkout", "-q", "-b", _EXECUTION_BRANCH)
    (host / "app.py").write_text("print('executed')\n", encoding="utf-8")
    checked_git(host, "add", "-A")
    checked_git(host, "commit", "-q", "-m", "execute")
    checked_git(host, "push", "-q", "origin", "main", *_FLOW_BRANCHES)
    return FlowRepos(host, origin, seed_commit)


def test_every_flow_branch_holds_one_byte_identical_amendment_row(repos: FlowRepos) -> None:
    record_amendment_row(repos.context(), _amended_row("2026-12-18T00:00:00Z"))

    lines = {repos.last_ledger_line(branch) for branch in _FLOW_BRANCHES}
    assert len(lines) == 1
    newest_rows = repos.newest_rows()
    assert {row["created_at"] for row in newest_rows} == {newest_rows[0]["created_at"]}
    assert {row["ledger_revision"] for row in newest_rows} == {2}
    assert newest_rows[0]["created_at"].endswith("Z")


def test_stage3_merge_of_the_plan_branch_passes_the_append_only_check(repos: FlowRepos) -> None:
    record_amendment_row(repos.context(), _amended_row("2026-12-18T00:00:00Z"))

    merged_tip = repos.merge_plan_into_execution()

    assert repos.append_problems(merged_tip) == []
    assert repos.amended_row_count(_EXECUTION_BRANCH) == 1


def test_retry_after_only_the_intent_branch_holds_the_row_reuses_it(
    repos: FlowRepos, monkeypatch: pytest.MonkeyPatch
) -> None:
    append_row = amend_record._append_ledger_row

    def refused_on_the_plan_branch(context: Any, branch: str, *rest: Any) -> str | None:
        return "remote rejected the push" if branch == _PLAN_BRANCH else append_row(context, branch, *rest)

    with monkeypatch.context() as half_failing:
        half_failing.setattr(amend_record, "_append_ledger_row", refused_on_the_plan_branch)
        with pytest.raises(CliRefusal):
            record_amendment_row(repos.context(), _amended_row("2026-12-18T00:00:00Z"))

    intent_row = repos.newest_rows()[0]
    record_amendment_row(repos.context(), _amended_row("2026-12-19T00:00:00Z"))

    assert {repos.last_ledger_line(branch) for branch in _FLOW_BRANCHES} == {repos.last_ledger_line(_INTENT_BRANCH)}
    assert repos.newest_rows() == [intent_row, intent_row, intent_row]
    assert intent_row["amended_at"] == "2026-12-18T00:00:00Z"
    merged_tip = repos.merge_plan_into_execution()
    assert repos.append_problems(merged_tip) == []
    assert repos.amended_row_count(_EXECUTION_BRANCH) == 1


def test_new_revision_is_above_every_branch(repos: FlowRepos) -> None:
    refreshed = {**_seed_intent(), "status": "refreshed", "ledger_revision": 2, "created_at": "2026-12-15T00:00:00Z"}
    failure = amend_record._append_ledger_row(
        repos.context(), _EXECUTION_BRANCH, "intents.jsonl", refreshed, "intent: refresh"
    )
    assert failure is None

    record_amendment_row(repos.context(), _amended_row("2026-12-18T00:00:00Z"))

    assert [row["ledger_revision"] for row in repos.newest_rows()] == [3, 3, 3]
    assert len({repos.last_ledger_line(branch) for branch in _FLOW_BRANCHES}) == 1


def test_a_plain_resume_after_the_amendment_appends_nothing(repos: FlowRepos) -> None:
    record_amendment_row(repos.context(), _amended_row("2026-12-18T00:00:00Z"))
    tips_after_the_amendment = repos.tips()

    record_amendment_row(repos.context(), _amended_row("2026-12-18T00:00:00Z"))

    assert repos.tips() == tips_after_the_amendment
