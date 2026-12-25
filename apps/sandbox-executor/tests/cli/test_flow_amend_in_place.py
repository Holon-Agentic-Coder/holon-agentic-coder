from __future__ import annotations

import argparse
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor.cli.commands import _flow_amend_record as amend_record
from sandbox_executor.cli.commands._flow_amend import apply_intent_amendment
from sandbox_executor.exit_errors import CliRefusal
from sandbox_executor.flow import FlowContext, FlowStage, StageResult, StageStatus
from sandbox_executor.flow.checkpoint import load_checkpoint
from sandbox_executor.flow.stages.plan_amend import AMENDMENT_IN_PLACE_KEY
from sandbox_executor.flow.stages.split_amendment import _SPLIT_AMENDMENT_KEY
from sandbox_executor.intent_refresh import SELF_EXPLAINING_MARKER
from sandbox_executor.ledger.merged import read_merged_rows_at_ref

from tests.process_helpers import assert_log_lines, checked_git, write_json_lines

_INTENT_PREFIX = "I-1797595029-amend-in-place"
_INTENT_BRANCH = f"{_INTENT_PREFIX}/_"
_PLAN_ID = "P-1797595056-CLA-X"
_PLAN_BRANCH = f"{_INTENT_PREFIX}/{_PLAN_ID}/_"
_EXECUTION_ID = "E-1797596524-CLA-X"
_EXECUTION_BRANCH = f"{_INTENT_PREFIX}/{_PLAN_ID}/{_EXECUTION_ID}/_"
_FLOW_BRANCHES = (_INTENT_BRANCH, _PLAN_BRANCH, _EXECUTION_BRANCH)
_LEDGER_DIR = "holon-knowledge/ledger"
_PLAN_FILE = f"plans/{_PLAN_ID}.md"
_ALL_REFS = ("for-each-ref", "--format=%(refname) %(objectname)")
_RECORDED_BASELINE = {
    "plan_branch": _PLAN_BRANCH,
    "plan_revision": 1,
    "execution_branch": _EXECUTION_BRANCH,
    "execution_summaries": 1,
}


def _user_fields() -> dict[str, Any]:
    return {
        "slug": "amend-in-place",
        "title": "Amend in place",
        "goal": f"Apply an amended intent on the existing branches; {SELF_EXPLAINING_MARKER}.",
        "acceptance_criteria": ["The handler returns the greeting"],
        "target_branch": "main",
        "scope": ["src/app.py", "src/handler.py"],
        "out_of_scope": ["src/frozen.py"],
    }


def _checkpoint_intent() -> dict[str, Any]:
    return {**_user_fields(), "status": "created", "created_at": "2026-12-14T15:53:20Z", "branch": _INTENT_PREFIX}


def _amended(**changes: Any) -> dict[str, Any]:
    return {**_user_fields(), **changes}


_AMENDED_GOAL = f"Apply the amendment and also greet by name; {SELF_EXPLAINING_MARKER}."
_AMENDED_CRITERIA = ["The handler returns the greeting", "The greeting names the caller"]


@dataclass(frozen=True)
class InPlaceRepos:
    host: Path
    origin: Path
    checkpoint: Path
    intent_file: Path

    def newest_intent_row(self, branch: str) -> dict[str, Any]:
        rows = read_merged_rows_at_ref(str(self.origin), f"refs/heads/{branch}", "intents.jsonl")
        return rows[-1]

    def row_counts(self) -> list[int]:
        origin = str(self.origin)
        return [
            len(read_merged_rows_at_ref(origin, f"refs/heads/{branch}", "intents.jsonl")) for branch in _FLOW_BRANCHES
        ]

    def written_state(self) -> tuple[str, str, bytes]:
        return checked_git(self.origin, *_ALL_REFS), checked_git(self.host, *_ALL_REFS), self.checkpoint.read_bytes()

    def write_checkpoint(self, context: FlowContext) -> None:
        payload = {"context": context.to_dict(), "current_stage": "review"}
        self.checkpoint.write_text(json.dumps(payload), encoding="utf-8")

    def checkpoint_context(self) -> FlowContext:
        saved = json.loads(self.checkpoint.read_text(encoding="utf-8"))
        return FlowContext.from_dict(saved["context"])

    def amend(self, fields: dict[str, Any], amend_intent: bool = True, dry_run: bool = False) -> FlowContext:
        self.intent_file.write_text(json.dumps(fields), encoding="utf-8")
        args = argparse.Namespace(
            intent_file=str(self.intent_file), amend_intent=amend_intent, dry_run=dry_run, from_stage=None
        )
        context = self.checkpoint_context()
        apply_intent_amendment(args, context, str(self.checkpoint))
        return context


def _commit_all(host: Path, message: str) -> None:
    checked_git(host, "add", "-A")
    checked_git(host, "commit", "-q", "-m", message)


def _commit_plan_revision(host: Path, revision: int) -> None:
    ledger = host / _LEDGER_DIR / "plans.jsonl"
    row = {"plan_id": _PLAN_ID, "intent_branch": _INTENT_BRANCH, "plan_file": _PLAN_FILE, "status": "proposed"}
    earlier = ledger.read_text(encoding="utf-8")
    ledger.write_text(earlier + json.dumps({**row, "ledger_revision": revision}) + "\n", encoding="utf-8")
    (host / "plans").mkdir(exist_ok=True)
    (host / _PLAN_FILE).write_text(f"# Plan revision {revision}\n", encoding="utf-8")
    _commit_all(host, f"plan: revision {revision}")


@pytest.fixture
def repos(tmp_path: Path) -> InPlaceRepos:
    origin, host = tmp_path / "origin.git", tmp_path / "host"
    checked_git(tmp_path, "init", "-q", "--bare", "-b", "main", str(origin))
    checked_git(tmp_path, "init", "-q", "-b", "main", str(host))
    for ledger_name in ("intents.jsonl", "plans.jsonl", "executions.jsonl"):
        write_json_lines(host / _LEDGER_DIR / ledger_name, [])
    (host / "src").mkdir()
    (host / "src" / "app.py").write_text("print('hi')\n", encoding="utf-8")
    _commit_all(host, "seed")
    checked_git(host, "remote", "add", "origin", str(origin))
    checked_git(host, "push", "-q", "origin", "main")
    checked_git(host, "checkout", "-q", "-b", _INTENT_BRANCH)
    write_json_lines(host / _LEDGER_DIR / "intents.jsonl", [_checkpoint_intent()])
    _commit_all(host, "intent")
    checked_git(host, "checkout", "-q", "-b", _PLAN_BRANCH)
    _commit_plan_revision(host, 1)
    checked_git(host, "checkout", "-q", "-b", _EXECUTION_BRANCH)
    (host / "src" / "app.py").write_text("print('executed')\n", encoding="utf-8")
    summary = {"entry_type": "summary", "execution_id": _EXECUTION_ID, "plan_branch": _PLAN_BRANCH, "status": "success"}
    write_json_lines(host / _LEDGER_DIR / "executions.jsonl", [summary])
    _commit_all(host, "execute")
    checked_git(host, "push", "-q", "origin", *_FLOW_BRANCHES)
    context = FlowContext(target_worktree=str(host), intent_data=_checkpoint_intent())
    context.intent_branch, context.plan_branch, context.execution_branch = _FLOW_BRANCHES
    flow_repos = InPlaceRepos(host, origin, tmp_path / "checkpoint.json", tmp_path / "intent.json")
    flow_repos.write_checkpoint(context)
    return flow_repos


@pytest.mark.parametrize(
    ("field", "value"),
    [
        pytest.param("goal", _AMENDED_GOAL, id="goal"),
        pytest.param("acceptance_criteria", _AMENDED_CRITERIA, id="acceptance-criteria-only"),
    ],
)
def test_replanning_amendment_is_recorded_in_place_on_every_flow_branch(
    repos: InPlaceRepos, field: str, value: Any
) -> None:
    branches_before = checked_git(repos.origin, "for-each-ref", "--format=%(refname)")
    recorded = {"amended_fields": [field], **_RECORDED_BASELINE}

    repos.amend(_amended(**{field: value}))

    saved = load_checkpoint(str(repos.checkpoint))
    assert saved.context.intent_data[AMENDMENT_IN_PLACE_KEY] == recorded
    assert saved.context.intent_data[field] == value
    assert saved.current_stage is FlowStage.PLAN
    for branch in _FLOW_BRANCHES:
        newest = repos.newest_intent_row(branch)
        assert (newest["status"], newest[field], newest[AMENDMENT_IN_PLACE_KEY]) == ("amended", value, recorded)
        assert checked_git(repos.host, "rev-parse", f"refs/heads/{branch}") == checked_git(
            repos.origin, "rev-parse", f"refs/heads/{branch}"
        )
    assert repos.row_counts() == [2, 2, 2]
    assert checked_git(repos.origin, "for-each-ref", "--format=%(refname)") == branches_before
    assert checked_git(repos.host, "status", "--porcelain") == ""


def test_dry_run_takes_the_same_decision_and_writes_nothing(repos: InPlaceRepos) -> None:
    written_before = repos.written_state()

    context = repos.amend(_amended(goal=_AMENDED_GOAL), dry_run=True)

    assert context.intent_data[AMENDMENT_IN_PLACE_KEY] == {"amended_fields": ["goal"], **_RECORDED_BASELINE}
    assert repos.written_state() == written_before


@pytest.mark.parametrize("dry_run", [pytest.param(True, id="dry-run"), pytest.param(False, id="real-run")])
def test_unpublished_local_plan_revision_is_refused_alike_in_both_modes(repos: InPlaceRepos, dry_run: bool) -> None:
    checked_git(repos.host, "checkout", "-q", _PLAN_BRANCH)
    _commit_plan_revision(repos.host, 2)
    checked_git(repos.host, "checkout", "-q", _EXECUTION_BRANCH)
    written_before = repos.written_state()

    with pytest.raises(CliRefusal) as refusal:
        repos.amend(_amended(goal=_AMENDED_GOAL), dry_run=dry_run)

    assert f"'{_PLAN_BRANCH}' holds an unpublished plan revision (revision 2)" in refusal.value.message
    assert "Nothing was written" in refusal.value.message
    assert repos.written_state() == written_before


@pytest.mark.parametrize(
    ("narrowing", "named"),
    [
        pytest.param({"scope": ["src/app.py"]}, "scope removes src/handler.py", id="scope-path-removed"),
        pytest.param(
            {"out_of_scope": ["src/frozen.py", "src/more.py"]}, "out_of_scope adds src/more.py", id="out-of-scope-added"
        ),
    ],
)
def test_replanning_amendment_that_narrows_the_scope_is_refused_before_any_write(
    repos: InPlaceRepos, narrowing: dict[str, Any], named: str
) -> None:
    written_before = repos.written_state()

    with pytest.raises(CliRefusal) as refusal:
        repos.amend(_amended(goal=_AMENDED_GOAL, **narrowing))

    assert "replanning field(s) goal" in refusal.value.message
    assert named in refusal.value.message
    assert "Nothing was written" in refusal.value.message
    assert repos.written_state() == written_before


def test_replanning_amendment_of_a_decomposed_plan_is_recorded_as_a_split_amendment(repos: InPlaceRepos) -> None:
    context = repos.checkpoint_context()
    progress = [{"index": 1, "slug": "child", "intent_branch": f"{_INTENT_PREFIX}/P-1797596000-CLA-X/_"}]
    context.stage_results[FlowStage.EXECUTE.value] = StageResult(
        FlowStage.EXECUTE,
        StageStatus.FAILED,
        payload={"decomposed": True, "children_progress": progress, "plan_branch": _PLAN_BRANCH},
    )
    repos.write_checkpoint(context)

    amended = repos.amend(_amended(acceptance_criteria=_AMENDED_CRITERIA))

    assert amended.intent_data[_SPLIT_AMENDMENT_KEY]["amended_fields"] == ["acceptance_criteria"]
    assert AMENDMENT_IN_PLACE_KEY not in amended.intent_data
    assert _SPLIT_AMENDMENT_KEY in repos.newest_intent_row(_EXECUTION_BRANCH)
    assert AMENDMENT_IN_PLACE_KEY not in repos.newest_intent_row(_EXECUTION_BRANCH)


def test_changed_immutable_lineage_field_is_refused_with_nothing_written(repos: InPlaceRepos) -> None:
    written_before = repos.written_state()

    with pytest.raises(CliRefusal) as refusal:
        repos.amend(_amended(goal=_AMENDED_GOAL, target_branch="release"))

    assert "immutable lineage field(s): target_branch" in refusal.value.message
    assert repos.written_state() == written_before


def test_scope_only_amendment_records_no_metadata_and_leaves_the_plan_branch(repos: InPlaceRepos) -> None:
    plan_tip = checked_git(repos.origin, "rev-parse", f"refs/heads/{_PLAN_BRANCH}")

    repos.amend(_amended(scope=["src/app.py", "src/handler.py", "src/extra.py"]))

    saved = load_checkpoint(str(repos.checkpoint))
    assert AMENDMENT_IN_PLACE_KEY not in saved.context.intent_data
    assert saved.current_stage is not FlowStage.PLAN
    assert repos.row_counts() == [2, 1, 2]
    assert AMENDMENT_IN_PLACE_KEY not in repos.newest_intent_row(_EXECUTION_BRANCH)
    assert checked_git(repos.origin, "rev-parse", f"refs/heads/{_PLAN_BRANCH}") == plan_tip


def test_resume_without_an_amendment_writes_nothing(repos: InPlaceRepos) -> None:
    written_before = repos.written_state()

    context = repos.amend(_user_fields())

    assert AMENDMENT_IN_PLACE_KEY not in context.intent_data
    assert context.intent_amended is False
    assert repos.written_state() == written_before


def test_checkpoint_without_a_plan_branch_records_no_metadata(repos: InPlaceRepos) -> None:
    context = repos.checkpoint_context()
    context.plan_branch = None
    repos.write_checkpoint(context)

    repos.amend(_amended(goal=_AMENDED_GOAL))

    saved = load_checkpoint(str(repos.checkpoint))
    assert AMENDMENT_IN_PLACE_KEY not in saved.context.intent_data
    assert repos.row_counts() == [2, 1, 2]


def test_sub_intent_goal_amendment_is_refused_before_any_write(repos: InPlaceRepos) -> None:
    context = repos.checkpoint_context()
    context.intent_data["parent_intent_id"] = "I-1797595000-parent"
    repos.write_checkpoint(context)
    written_before = repos.written_state()

    with pytest.raises(CliRefusal) as refusal:
        repos.amend(_amended(goal=_AMENDED_GOAL, scope=["src/app.py"]))

    assert "field(s) goal of the sub-intent flow" in refusal.value.message
    assert "Nothing was written" in refusal.value.message
    assert repos.written_state() == written_before


def test_later_replanning_amendment_that_cannot_be_applied_in_place_drops_the_earlier_metadata(
    repos: InPlaceRepos,
) -> None:
    repos.amend(_amended(goal=_AMENDED_GOAL))
    context = repos.checkpoint_context()
    context.plan_branch = None
    repos.write_checkpoint(context)

    repos.amend(_amended(goal=_AMENDED_GOAL, acceptance_criteria=_AMENDED_CRITERIA))

    assert AMENDMENT_IN_PLACE_KEY not in load_checkpoint(str(repos.checkpoint)).context.intent_data


def test_scope_only_amendment_keeps_the_metadata_of_the_pending_amendment(repos: InPlaceRepos) -> None:
    repos.amend(_amended(goal=_AMENDED_GOAL))

    repos.amend(_amended(goal=_AMENDED_GOAL, scope=["src/app.py", "src/handler.py", "src/extra.py"]))

    saved = load_checkpoint(str(repos.checkpoint)).context.intent_data
    assert saved[AMENDMENT_IN_PLACE_KEY] == {"amended_fields": ["goal"], **_RECORDED_BASELINE}


def test_scope_only_amendment_awaiting_the_re_plan_reaches_the_plan_branch_and_stays_at_planning(
    repos: InPlaceRepos,
) -> None:
    widened = ["src/app.py", "src/handler.py", "src/extra.py"]
    recorded = {"amended_fields": ["goal"], **_RECORDED_BASELINE}
    repos.amend(_amended(goal=_AMENDED_GOAL))

    repos.amend(_amended(goal=_AMENDED_GOAL, scope=widened))

    assert repos.row_counts() == [3, 3, 3]
    for branch in _FLOW_BRANCHES:
        newest = repos.newest_intent_row(branch)
        assert (newest["scope"], newest[AMENDMENT_IN_PLACE_KEY]) == (widened, recorded)
    assert load_checkpoint(str(repos.checkpoint)).current_stage is FlowStage.PLAN


def test_scope_only_amendment_awaiting_the_re_plan_that_narrows_the_scope_is_refused_before_any_write(
    repos: InPlaceRepos,
) -> None:
    repos.amend(_amended(goal=_AMENDED_GOAL))
    written_before = repos.written_state()

    with pytest.raises(CliRefusal) as refusal:
        repos.amend(_amended(goal=_AMENDED_GOAL, scope=["src/app.py"]))

    assert "amendment of goal still awaits its re-plan" in refusal.value.message
    assert "scope removes src/handler.py" in refusal.value.message
    assert "Nothing was written" in refusal.value.message
    assert repos.written_state() == written_before


def test_scope_only_amendment_after_the_re_plan_leaves_the_plan_branch(repos: InPlaceRepos) -> None:
    repos.amend(_amended(goal=_AMENDED_GOAL))
    checked_git(repos.host, "checkout", "-q", _PLAN_BRANCH)
    _commit_plan_revision(repos.host, 2)
    checked_git(repos.host, "push", "-q", "origin", _PLAN_BRANCH)
    checked_git(repos.host, "checkout", "-q", _EXECUTION_BRANCH)

    repos.amend(_amended(goal=_AMENDED_GOAL, scope=["src/app.py", "src/handler.py", "src/extra.py"]))

    assert repos.row_counts() == [3, 2, 3]
    assert load_checkpoint(str(repos.checkpoint)).current_stage is not FlowStage.PLAN


def test_later_resume_with_the_unchanged_intent_file_reports_no_difference(repos: InPlaceRepos) -> None:
    repos.amend(_amended(goal=_AMENDED_GOAL))
    written_before = repos.written_state()

    context = repos.amend(_amended(goal=_AMENDED_GOAL), amend_intent=False)

    assert context.intent_amended is False
    assert repos.written_state() == written_before


def test_repeated_command_completes_the_branches_the_first_attempt_did_not_reach(
    repos: InPlaceRepos, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    append_row = amend_record._append_ledger_row
    checkpoint_before = repos.checkpoint.read_bytes()

    def refused_on_the_plan_branch(context: Any, branch: str, *rest: Any) -> str | None:
        if branch == _PLAN_BRANCH:
            return "remote rejected the push"
        return append_row(context, branch, *rest)

    with monkeypatch.context() as half_failing:
        half_failing.setattr(amend_record, "_append_ledger_row", refused_on_the_plan_branch)
        with pytest.raises(CliRefusal) as refusal:
            repos.amend(_amended(goal=_AMENDED_GOAL))

    assert _PLAN_BRANCH in refusal.value.message
    assert repos.checkpoint.read_bytes() == checkpoint_before
    assert repos.row_counts() == [2, 1, 1]

    with caplog.at_level("INFO", logger=amend_record.__name__):
        repos.amend(_amended(goal=_AMENDED_GOAL))

    assert repos.row_counts() == [2, 2, 2]
    assert_log_lines(caplog.messages, f"Branch '{_INTENT_BRANCH}' already holds the intent amendment row")
    assert load_checkpoint(str(repos.checkpoint)).current_stage is FlowStage.PLAN
