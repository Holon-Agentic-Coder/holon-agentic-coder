from __future__ import annotations

import argparse
import json
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor.cli.commands import _flow_amend_record as amend_record
from sandbox_executor.cli.commands._flow_amend import apply_intent_amendment
from sandbox_executor.cli.commands._flow_amend_record import amendment_row, amendment_scope_widening
from sandbox_executor.cli.commands._flow_checkpoint_revision import (
    CHECKPOINT_AMENDMENT_REVISION_KEY,
    amendment_revision_token,
)
from sandbox_executor.exit_errors import CliRefusal
from sandbox_executor.flow import FlowContext
from sandbox_executor.flow.stages.plan_amend import AMENDMENT_IN_PLACE_KEY, InPlaceAmendment
from sandbox_executor.intent_refresh import SELF_EXPLAINING_MARKER
from sandbox_executor.ledger.merged import read_merged_rows_at_ref

from tests.process_helpers import checked_git

_INTENT_PREFIX = "I-1797595029-amend-record"
_INTENT_BRANCH = f"{_INTENT_PREFIX}/_"
_EXECUTION_BRANCH = f"{_INTENT_PREFIX}/P-1797595056-CLA-X/E-1797596524-CLA-X/_"
_LEDGER_REL = "holon-knowledge/ledger/intents.jsonl"
_BRANCHES = (_INTENT_BRANCH, _EXECUTION_BRANCH)


def _user_fields() -> dict[str, Any]:
    return {
        "slug": "amend-record",
        "title": "Amend record",
        "goal": f"Record an amended intent on both branches; {SELF_EXPLAINING_MARKER}.",
        "target_branch": "main",
        "scope": ["src/app.py"],
        "out_of_scope": ["src/frozen.py", "docs/kept.md"],
        "reserved": ["src/held.py"],
    }


def _checkpoint_intent() -> dict[str, Any]:
    return {**_user_fields(), "status": "created", "created_at": "2026-12-14T15:53:20Z", "branch": _INTENT_PREFIX}


def _widened_fields() -> dict[str, Any]:
    return {
        **_user_fields(),
        "scope": ["src/app.py", "./src/extra.py (new)"],
        "out_of_scope": ["docs/kept.md"],
        "reserved": [],
    }


@dataclass(frozen=True)
class AmendRepos:
    host: Path
    origin: Path
    checkpoint: Path
    intent_file: Path
    original_ledger: bytes

    def origin_rows(self) -> dict[str, list[dict[str, Any]]]:
        return {
            branch: read_merged_rows_at_ref(str(self.origin), f"refs/heads/{branch}", "intents.jsonl")
            for branch in _BRANCHES
        }

    def origin_ledger(self, branch: str) -> bytes:
        shown = subprocess.run(
            ["git", "show", f"refs/heads/{branch}:{_LEDGER_REL}"], cwd=self.origin, check=True, capture_output=True
        )
        return shown.stdout

    def amend(self, fields: dict[str, Any]) -> argparse.Namespace:
        self.intent_file.write_text(json.dumps(fields), encoding="utf-8")
        args = argparse.Namespace(intent_file=str(self.intent_file), amend_intent=True, dry_run=False, from_stage=None)
        context = FlowContext.from_dict(json.loads(self.checkpoint.read_text(encoding="utf-8"))["context"])
        apply_intent_amendment(args, context, str(self.checkpoint))
        return args


@pytest.fixture
def repos(tmp_path: Path) -> AmendRepos:
    origin, host = tmp_path / "origin.git", tmp_path / "host"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(origin)], check=True, capture_output=True)
    subprocess.run(["git", "init", "-q", "-b", "main", str(host)], check=True, capture_output=True)
    ledger = host / _LEDGER_REL
    ledger.parent.mkdir(parents=True)
    ledger.write_text("", encoding="utf-8")
    (host / "src").mkdir()
    (host / "src" / "app.py").write_text("print('hi')\n", encoding="utf-8")
    checked_git(host, "add", "-A")
    checked_git(host, "commit", "-q", "-m", "seed")
    checked_git(host, "remote", "add", "origin", str(origin))
    checked_git(host, "push", "-q", "origin", "main")
    checked_git(host, "checkout", "-q", "-b", _INTENT_BRANCH)
    original_ledger = (json.dumps(_checkpoint_intent()) + "\n").encode()
    ledger.write_bytes(original_ledger)
    checked_git(host, "commit", "-q", "-am", "intent")
    checked_git(host, "checkout", "-q", "-b", _EXECUTION_BRANCH)
    (host / "src" / "app.py").write_text("print('executed')\n", encoding="utf-8")
    checked_git(host, "commit", "-q", "-am", "execute")
    checked_git(host, "push", "-q", "origin", *_BRANCHES)
    context = FlowContext(target_worktree=str(host), intent_data=_checkpoint_intent())
    context.intent_branch, context.execution_branch = _INTENT_BRANCH, _EXECUTION_BRANCH
    checkpoint = tmp_path / "checkpoint.json"
    checkpoint.write_text(json.dumps({"context": context.to_dict(), "current_stage": "review"}), encoding="utf-8")
    return AmendRepos(host, origin, checkpoint, tmp_path / "intent.json", original_ledger)


def test_amendment_row_is_committed_and_pushed_on_both_branches(repos: AmendRepos) -> None:
    list_origin_branches = ("for-each-ref", "--format=%(refname:short)", "refs/heads/")
    branches_before = checked_git(repos.origin, *list_origin_branches)

    args = repos.amend(_widened_fields())

    for branch, rows in repos.origin_rows().items():
        assert len(rows) == 2
        assert repos.origin_ledger(branch) == repos.original_ledger
        assert rows[0] == _checkpoint_intent()
        assert rows[-1]["status"] == "amended"
        assert rows[-1]["branch"] == _INTENT_PREFIX
        assert rows[-1]["intent_id"] == _INTENT_PREFIX
        assert rows[-1]["intent_branch"] == _INTENT_BRANCH
        assert rows[-1]["scope"] == ["src/app.py", "./src/extra.py (new)"]
        assert rows[-1]["ledger_revision"] == 2
        assert rows[-1]["amended_at"].endswith("Z")
    intent_row, execution_row = (rows[-1] for rows in repos.origin_rows().values())
    assert intent_row == execution_row
    assert checked_git(repos.host, "status", "--porcelain") == ""
    assert checked_git(repos.origin, *list_origin_branches) == branches_before
    assert checked_git(repos.host, "rev-parse", "HEAD") == checked_git(
        repos.origin, "rev-parse", f"refs/heads/{_EXECUTION_BRANCH}"
    )
    assert args.from_stage is None
    saved = json.loads(repos.checkpoint.read_text(encoding="utf-8"))["context"]
    assert saved["intent_data"]["scope"] == ["src/app.py", "./src/extra.py (new)"]
    assert saved["intent_data"][CHECKPOINT_AMENDMENT_REVISION_KEY] == amendment_revision_token(intent_row)
    assert saved["intent_branch"] == _INTENT_BRANCH
    assert saved["intent_data"]["branch"] == _INTENT_PREFIX


def test_row_of_a_plan_revised_in_place_is_also_pushed_on_that_plan_branch(repos: AmendRepos) -> None:
    plan_branch = f"{_INTENT_PREFIX}/P-1797595056-CLA-X/_"
    checked_git(repos.host, "push", "-q", "origin", f"refs/heads/{_INTENT_BRANCH}:refs/heads/{plan_branch}")
    context = FlowContext.from_dict(json.loads(repos.checkpoint.read_text(encoding="utf-8"))["context"])
    in_place = InPlaceAmendment(("goal",), plan_branch, 1).as_metadata()
    amended_fields = {**_user_fields(), "goal": "A changed goal", AMENDMENT_IN_PLACE_KEY: in_place}
    row = amendment_row(_INTENT_BRANCH, _checkpoint_intent(), amended_fields, "2026-12-18T00:00:00Z")

    recorded = amend_record.record_amendment_row(context, row)

    assert recorded is not None
    assert recorded["ledger_revision"] == 2
    plan_rows = read_merged_rows_at_ref(str(repos.origin), f"refs/heads/{plan_branch}", "intents.jsonl")
    assert [plan_row["status"] for plan_row in plan_rows] == ["created", "amended"]
    assert plan_rows[-1]["branch"] == _INTENT_PREFIX
    assert plan_rows[-1]["intent_id"] == _INTENT_PREFIX
    assert plan_rows[-1]["intent_branch"] == _INTENT_BRANCH
    assert plan_rows[-1][AMENDMENT_IN_PLACE_KEY] == in_place
    assert [len(rows) for rows in repos.origin_rows().values()] == [2, 2]
    assert checked_git(repos.host, "status", "--porcelain") == ""


def test_pushed_row_names_every_widened_path(repos: AmendRepos) -> None:
    repos.amend(_widened_fields())

    origin_rows = repos.origin_rows()
    widening = origin_rows[_INTENT_BRANCH][-1]["scope_widening"]

    assert widening == origin_rows[_EXECUTION_BRANCH][-1]["scope_widening"]
    assert {entry["stage"] for entry in widening} == {"amendment"}
    reasons = {entry["path"]: entry["reason"] for entry in widening}
    assert set(reasons) == {"src/extra.py", "src/frozen.py", "src/held.py"}
    assert "adds the path to the intent scope" in reasons["src/extra.py"]
    assert "out_of_scope" in reasons["src/frozen.py"]
    assert "reserved" in reasons["src/held.py"]


def test_failed_push_refuses_naming_branch_and_cause_and_keeps_the_checkpoint(repos: AmendRepos) -> None:
    checked_git(repos.host, "remote", "set-url", "--push", "origin", str(repos.origin.parent / "unreachable.git"))
    checkpoint_before = repos.checkpoint.read_bytes()

    with pytest.raises(CliRefusal) as refusal:
        repos.amend(_widened_fields())

    assert _INTENT_BRANCH in refusal.value.message
    assert "unreachable.git" in refusal.value.message
    assert "No amendment row was recorded" in refusal.value.message
    assert repos.checkpoint.read_bytes() == checkpoint_before
    assert [len(rows) for rows in repos.origin_rows().values()] == [1, 1]
    assert checked_git(repos.host, "status", "--porcelain") == ""


def test_unreachable_origin_refuses_before_any_row(repos: AmendRepos) -> None:
    checked_git(repos.host, "remote", "set-url", "origin", str(repos.origin.parent / "unreachable.git"))
    checkpoint_before = repos.checkpoint.read_bytes()

    with pytest.raises(CliRefusal) as refusal:
        repos.amend(_widened_fields())

    assert "could not fetch" in refusal.value.message
    assert _INTENT_PREFIX in refusal.value.message
    assert repos.checkpoint.read_bytes() == checkpoint_before
    assert [len(rows) for rows in repos.origin_rows().values()] == [1, 1]


def test_retry_after_a_half_failed_attempt_appends_no_duplicate(
    repos: AmendRepos, monkeypatch: pytest.MonkeyPatch
) -> None:
    append_row = amend_record._append_ledger_row
    checkpoint_before = repos.checkpoint.read_bytes()

    def refused_on_the_execution_branch(context: Any, branch: str, *rest: Any) -> str | None:
        if branch == _EXECUTION_BRANCH:
            return "remote rejected the push"
        return append_row(context, branch, *rest)

    with monkeypatch.context() as half_failing:
        half_failing.setattr(amend_record, "_append_ledger_row", refused_on_the_execution_branch)
        with pytest.raises(CliRefusal) as refusal:
            repos.amend(_widened_fields())

    assert _EXECUTION_BRANCH in refusal.value.message
    assert "remote rejected the push" in refusal.value.message
    assert f"'{_INTENT_BRANCH}' already holds the amendment row" in refusal.value.message
    assert "run the same command again" in refusal.value.message
    assert repos.checkpoint.read_bytes() == checkpoint_before
    assert [len(rows) for rows in repos.origin_rows().values()] == [2, 1]

    repos.amend(_widened_fields())

    assert [len(rows) for rows in repos.origin_rows().values()] == [2, 2]
    assert repos.origin_rows()[_EXECUTION_BRANCH][-1]["status"] == "amended"
    assert repos.origin_rows()[_EXECUTION_BRANCH][-1] == repos.origin_rows()[_INTENT_BRANCH][-1]
    assert checked_git(repos.host, "status", "--porcelain") == ""


def test_reused_revision_taken_by_another_row_is_renumbered_above_every_branch(
    repos: AmendRepos, monkeypatch: pytest.MonkeyPatch
) -> None:
    append_row = amend_record._append_ledger_row
    context = FlowContext.from_dict(json.loads(repos.checkpoint.read_text(encoding="utf-8"))["context"])

    def refused_on_the_execution_branch(context: Any, branch: str, *rest: Any) -> str | None:
        return "remote rejected the push" if branch == _EXECUTION_BRANCH else append_row(context, branch, *rest)

    with monkeypatch.context() as half_failing:
        half_failing.setattr(amend_record, "_append_ledger_row", refused_on_the_execution_branch)
        with pytest.raises(CliRefusal):
            repos.amend(_widened_fields())
    refreshed = {**_checkpoint_intent(), "status": "refreshed", "ledger_revision": 2}
    assert append_row(context, _EXECUTION_BRANCH, "intents.jsonl", refreshed, "intent: refresh") is None
    checked_git(repos.host, "merge", "-q", "--ff-only", f"origin/{_EXECUTION_BRANCH}")

    repos.amend(_widened_fields())

    rows = repos.origin_rows()
    assert [row["status"] for row in rows[_INTENT_BRANCH]] == ["created", "amended", "amended"]
    assert [row["status"] for row in rows[_EXECUTION_BRANCH]] == ["created", "refreshed", "amended"]
    assert rows[_EXECUTION_BRANCH][-1] == rows[_INTENT_BRANCH][-1]
    assert rows[_EXECUTION_BRANCH][-1]["ledger_revision"] == 3

    repos.amend(_widened_fields())

    assert repos.origin_rows() == rows


def test_deferred_push_refusal_on_a_retry_names_the_branch_already_holding_the_row(
    repos: AmendRepos, monkeypatch: pytest.MonkeyPatch
) -> None:
    append_row = amend_record._append_ledger_row

    def refused_on_the_execution_branch(context: Any, branch: str, *rest: Any) -> str | None:
        return "remote rejected the push" if branch == _EXECUTION_BRANCH else append_row(context, branch, *rest)

    with monkeypatch.context() as half_failing:
        half_failing.setattr(amend_record, "_append_ledger_row", refused_on_the_execution_branch)
        with pytest.raises(CliRefusal):
            repos.amend(_widened_fields())
    monkeypatch.setattr(amend_record, "_push_ledger_only_tip_error", lambda _context, _branch: "push timed out")

    with pytest.raises(CliRefusal) as refusal:
        repos.amend(_widened_fields())

    assert "push timed out" in refusal.value.message
    assert f"'{_INTENT_BRANCH}' already holds the amendment row" in refusal.value.message
    assert "No amendment row was recorded" not in refusal.value.message


def test_deferred_intent_row_on_the_execution_branch_is_pushed_before_numbering(repos: AmendRepos) -> None:
    refreshed = {**_checkpoint_intent(), "status": "refreshed", "ledger_revision": 2}
    with (repos.host / _LEDGER_REL).open("a", encoding="utf-8") as ledger:
        ledger.write(json.dumps(refreshed) + "\n")
    checked_git(repos.host, "commit", "-q", "-am", "intent: refresh")

    repos.amend(_widened_fields())

    rows = repos.origin_rows()
    assert [row["status"] for row in rows[_EXECUTION_BRANCH]] == ["created", "refreshed", "amended"]
    assert rows[_EXECUTION_BRANCH][-1] == rows[_INTENT_BRANCH][-1]
    assert rows[_INTENT_BRANCH][-1]["ledger_revision"] == 3
    assert checked_git(repos.host, "status", "--porcelain") == ""


def _commit_on_the_execution_branch(host: Path, rel_path: str, message: str) -> str:
    changed = host / rel_path
    changed.parent.mkdir(parents=True, exist_ok=True)
    changed.write_text('{"action_id": "ACT-REVIEW-1"}\n', encoding="utf-8")
    checked_git(host, "add", "-A")
    checked_git(host, "commit", "-q", "-m", message)
    return checked_git(host, "rev-parse", "HEAD")


def test_unpushed_ledger_commit_on_the_execution_branch_is_pushed_below_the_amendment_row(repos: AmendRepos) -> None:
    ledger_commit = _commit_on_the_execution_branch(
        repos.host, "holon-knowledge/ledger/pending/executions/review.jsonl", "chore(review): record review ledger rows"
    )

    repos.amend(_widened_fields())

    origin_head = checked_git(repos.origin, "rev-parse", f"refs/heads/{_EXECUTION_BRANCH}")
    assert checked_git(repos.host, "rev-parse", "HEAD") == origin_head
    assert checked_git(repos.origin, "rev-parse", f"{origin_head}~1") == ledger_commit
    assert [row["status"] for row in repos.origin_rows()[_EXECUTION_BRANCH]] == ["created", "amended"]
    assert checked_git(repos.host, "status", "--porcelain") == ""
    saved = json.loads(repos.checkpoint.read_text(encoding="utf-8"))["context"]
    assert saved["intent_data"]["scope"] == ["src/app.py", "./src/extra.py (new)"]


def test_unpushed_code_commit_on_the_execution_branch_refuses_before_any_row(repos: AmendRepos) -> None:
    _commit_on_the_execution_branch(repos.host, "src/unpushed.py", "unpushed code change")
    checkpoint_before = repos.checkpoint.read_bytes()

    with pytest.raises(CliRefusal) as refusal:
        repos.amend(_widened_fields())

    assert _EXECUTION_BRANCH in refusal.value.message
    assert "the local branch is ahead of origin" in refusal.value.message
    assert "commits beyond the ledger rows, which are never pushed" in refusal.value.message
    assert "No amendment row was recorded" in refusal.value.message
    assert repos.checkpoint.read_bytes() == checkpoint_before
    assert [len(rows) for rows in repos.origin_rows().values()] == [1, 1]


def test_local_branch_that_cannot_be_fast_forwarded_refuses_until_it_reaches_origin(
    repos: AmendRepos, tmp_path: Path
) -> None:
    other_worktree = tmp_path / "other"
    checked_git(repos.host, "worktree", "add", "-q", str(other_worktree), _INTENT_BRANCH)
    checkpoint_before = repos.checkpoint.read_bytes()

    with pytest.raises(CliRefusal) as refusal:
        repos.amend(_widened_fields())

    assert f"committed and pushed on '{_INTENT_BRANCH}'" in refusal.value.message
    assert "could not be fast-forwarded" in refusal.value.message
    assert repos.checkpoint.read_bytes() == checkpoint_before
    assert [len(rows) for rows in repos.origin_rows().values()] == [2, 1]

    checked_git(other_worktree, "merge", "-q", "--ff-only", f"origin/{_INTENT_BRANCH}")
    repos.amend(_widened_fields())

    assert [len(rows) for rows in repos.origin_rows().values()] == [2, 2]
    assert checked_git(repos.host, "rev-parse", "HEAD") == checked_git(
        repos.origin, "rev-parse", f"refs/heads/{_EXECUTION_BRANCH}"
    )
    assert repos.checkpoint.read_bytes() != checkpoint_before


def test_second_amendment_is_the_newest_row_on_both_branches(repos: AmendRepos) -> None:
    repos.amend(_widened_fields())
    repos.amend({**_widened_fields(), "scope": ["src/app.py", "src/extra.py", "src/third.py"]})

    for branch, rows in repos.origin_rows().items():
        assert [row.get("ledger_revision") for row in rows] == [None, 2, 3]
        assert rows[-1]["scope"] == ["src/app.py", "src/extra.py", "src/third.py"]
        assert [entry["path"] for entry in rows[-1]["scope_widening"]] == ["src/third.py"]
        assert repos.origin_ledger(branch) == repos.original_ledger


def test_uncommitted_ledger_change_in_the_flow_worktree_is_refused(repos: AmendRepos) -> None:
    stray = repos.host / "holon-knowledge" / "ledger" / "pending" / "intents" / "stray.jsonl"
    stray.parent.mkdir(parents=True)
    stray.write_text("{}\n", encoding="utf-8")
    checkpoint_before = repos.checkpoint.read_bytes()

    with pytest.raises(CliRefusal) as refusal:
        repos.amend(_widened_fields())

    assert "holon-knowledge/ledger/pending/intents" in refusal.value.message
    assert "uncommitted" in refusal.value.message
    assert repos.checkpoint.read_bytes() == checkpoint_before


def test_goal_amendment_records_no_scope_widening_and_rewinds(repos: AmendRepos) -> None:
    args = repos.amend({**_user_fields(), "goal": f"A changed goal; {SELF_EXPLAINING_MARKER}."})

    assert args.from_stage == "plan"
    for rows in repos.origin_rows().values():
        assert rows[-1]["status"] == "amended"
        assert "scope_widening" not in rows[-1]


def test_scope_widening_compares_normalised_paths() -> None:
    checkpoint_intent = {"scope": ["src/app.py (new)"], "out_of_scope": ["./docs/a.md"], "reserved": ["src/held.py"]}
    amended = {"scope": ["./src/app.py"], "out_of_scope": ["docs/a.md"], "reserved": ["src/held.py"]}

    assert amendment_scope_widening(checkpoint_intent, amended) == []


def test_narrowing_amendment_is_no_widening() -> None:
    amended = {
        "scope": [],
        "out_of_scope": ["src/frozen.py", "docs/kept.md", "src/more.py"],
        "reserved": ["src/held.py"],
    }

    assert amendment_scope_widening(_checkpoint_intent(), amended) == []


def test_row_branch_falls_back_to_the_bare_intent_prefix() -> None:
    row = amendment_row(_INTENT_BRANCH, {"scope": ["src/app.py"]}, {"scope": ["src/app.py"]}, "2026-12-18T00:00:00Z")

    assert row == {
        "scope": ["src/app.py"],
        "status": "amended",
        "amended_at": "2026-12-18T00:00:00Z",
        "intent_id": _INTENT_PREFIX,
        "intent_branch": _INTENT_BRANCH,
        "branch": _INTENT_PREFIX,
    }


def test_row_names_strip_leaf_from_checkpoint_branch_and_keep_branch() -> None:
    checkpoint_intent = {"scope": ["src/app.py"], "branch": _INTENT_BRANCH}

    row = amendment_row(_INTENT_BRANCH, checkpoint_intent, {"scope": ["src/app.py"]}, "2026-12-18T00:00:00Z")

    assert row["intent_id"] == _INTENT_PREFIX
    assert not row["intent_id"].endswith("/_")
    assert row["intent_branch"] == _INTENT_BRANCH
    assert not row["intent_branch"].endswith("/_/_")
    assert row["branch"] == _INTENT_BRANCH


def test_row_names_follow_branch_over_other_intent_id() -> None:
    checkpoint_intent = {"scope": ["src/app.py"], "branch": _INTENT_PREFIX, "intent_id": "I-other-checkpoint"}
    user_fields = {"scope": ["src/app.py"], "intent_id": "I-other-file", "intent_branch": "I-other-file/_"}

    row = amendment_row(_INTENT_BRANCH, checkpoint_intent, user_fields, "2026-12-18T00:00:00Z")

    assert row["intent_id"] == _INTENT_PREFIX
    assert row["intent_branch"] == _INTENT_BRANCH
    assert row["branch"] == _INTENT_PREFIX


@pytest.mark.parametrize("missing_branch", [None, ""])
def test_missing_intent_branch_without_checkpoint_branch_raises_no_error(
    tmp_path: Path, missing_branch: str | None
) -> None:
    row = amendment_row(missing_branch, {"scope": ["src/app.py"]}, {"scope": ["src/app.py"]}, "2026-12-18T00:00:00Z")

    assert row["branch"] == ""
    assert "intent_id" not in row
    assert "intent_branch" not in row
    context = FlowContext(target_worktree=str(tmp_path / "absent"), intent_data={})
    context.intent_branch = missing_branch
    amend_record.record_amendment_row(context, row)
    assert not (tmp_path / "absent").exists()


def _earlier_version_amendment_row(fields: dict[str, Any]) -> dict[str, Any]:
    row = amendment_row(_INTENT_BRANCH, _checkpoint_intent(), fields, "2026-12-18T00:00:00Z")
    row.pop("intent_id", None)
    row.pop("intent_branch", None)
    return {**row, "ledger_revision": 2, "created_at": "2026-12-18T00:00:00Z"}


def test_retry_matches_earlier_version_row_without_names_and_reuses_it_unchanged(repos: AmendRepos) -> None:
    context = FlowContext.from_dict(json.loads(repos.checkpoint.read_text(encoding="utf-8"))["context"])
    earlier_row = _earlier_version_amendment_row(_widened_fields())
    append_error = amend_record._append_ledger_row(
        context, _INTENT_BRANCH, "intents.jsonl", earlier_row, "intent: amend"
    )
    assert append_error is None

    repos.amend(_widened_fields())

    rows = repos.origin_rows()
    assert [len(branch_rows) for branch_rows in rows.values()] == [2, 2]
    assert rows[_INTENT_BRANCH][-1] == earlier_row
    assert rows[_EXECUTION_BRANCH][-1] == earlier_row
    assert "intent_id" not in rows[_EXECUTION_BRANCH][-1]
    assert "intent_branch" not in rows[_EXECUTION_BRANCH][-1]


def test_amendment_with_different_goal_after_earlier_version_row_appends_new_row(repos: AmendRepos) -> None:
    context = FlowContext.from_dict(json.loads(repos.checkpoint.read_text(encoding="utf-8"))["context"])
    earlier_row = _earlier_version_amendment_row(_widened_fields())
    append_error = amend_record._append_ledger_row(
        context, _INTENT_BRANCH, "intents.jsonl", earlier_row, "intent: amend"
    )
    assert append_error is None

    different_goal = {**_widened_fields(), "goal": f"A different goal; {SELF_EXPLAINING_MARKER}."}
    repos.amend(different_goal)

    rows = repos.origin_rows()
    assert [row.get("ledger_revision") for row in rows[_INTENT_BRANCH]] == [None, 2, 3]
    assert [row.get("ledger_revision") for row in rows[_EXECUTION_BRANCH]] == [None, 3]
    assert rows[_INTENT_BRANCH][-1] == rows[_EXECUTION_BRANCH][-1]
    assert rows[_EXECUTION_BRANCH][-1]["goal"] == different_goal["goal"]
    assert rows[_EXECUTION_BRANCH][-1]["intent_id"] == _INTENT_PREFIX
    assert rows[_EXECUTION_BRANCH][-1]["intent_branch"] == _INTENT_BRANCH


def test_row_keeps_all_five_sub_intent_lineage_fields_from_checkpoint() -> None:
    lineage = {
        "parent_intent_id": "I-1797595029-parent",
        "parent_intent_branch": "I-1797595029-parent/_",
        "deciding_branch": "I-1797595029-parent/P-1797595056-CLA-X/E-1797596524-CLA-X/_",
        "parent_plan_id": "P-1797595056-CLA-X",
        "parent_execution_id": "E-1797596524-CLA-X",
        "sub_intent_depth": 1,
        "repairs_base": "main",
    }
    checkpoint_intent = {"scope": ["src/app.py"], "created_at": "2026-12-14T15:53:20Z", **lineage}
    overwriting_fields = {
        "scope": ["src/app.py"],
        "parent_intent_id": "I-other",
        "parent_intent_branch": "I-other/_",
        "deciding_branch": "I-other/P-other/_",
        "parent_plan_id": "P-other",
        "parent_execution_id": "E-other",
    }

    row = amendment_row(_INTENT_BRANCH, checkpoint_intent, overwriting_fields, "2026-12-18T00:00:00Z")

    assert {key: row[key] for key in lineage} == lineage
    assert "created_at" not in row


def test_row_omits_unrecorded_lineage_fields_for_plan_split_and_root_intent() -> None:
    plan_split_lineage = {
        "parent_intent_id": "I-1797595029-parent",
        "parent_intent_branch": "I-1797595029-parent/_",
        "deciding_branch": "I-1797595029-parent/P-1797595056-CLA-X/_",
        "parent_plan_id": "P-1797595056-CLA-X",
    }
    checkpoint_intent = {"scope": ["src/app.py"], **plan_split_lineage}
    child_row = amendment_row(_INTENT_BRANCH, checkpoint_intent, {"scope": ["src/app.py"]}, "2026-12-18T00:00:00Z")
    root_row = amendment_row(_INTENT_BRANCH, _checkpoint_intent(), _user_fields(), "2026-12-18T00:00:00Z")

    assert {key: child_row[key] for key in plan_split_lineage} == plan_split_lineage
    assert "parent_execution_id" not in child_row
    for key in (*plan_split_lineage, "parent_execution_id"):
        assert key not in root_row


def test_row_keeps_the_lineage_keys_of_the_checkpoint_intent() -> None:
    lineage = {"parent_intent_id": "I-1797595029-parent", "sub_intent_depth": 1, "repairs_base": "main"}
    checkpoint_intent = {"scope": ["src/app.py"], "created_at": "2026-12-14T15:53:20Z", **lineage}

    row = amendment_row(_INTENT_BRANCH, checkpoint_intent, {"scope": ["src/app.py"]}, "2026-12-18T00:00:00Z")

    assert {key: row[key] for key in lineage} == lineage
    assert "created_at" not in row


def test_a_scope_only_amendment_marks_the_context_and_stays_out_of_the_checkpoint(tmp_path: Path) -> None:
    context = FlowContext(target_worktree=str(tmp_path / "absent"), intent_data=_checkpoint_intent())
    context.intent_branch = _INTENT_BRANCH
    checkpoint = tmp_path / "checkpoint.json"
    checkpoint.write_text(json.dumps({"context": context.to_dict(), "current_stage": "review"}), encoding="utf-8")
    intent_file = tmp_path / "intent.json"
    intent_file.write_text(json.dumps({**_user_fields(), "scope": ["src/app.py", "src/extra.py"]}), encoding="utf-8")
    args = argparse.Namespace(intent_file=str(intent_file), amend_intent=True, dry_run=True, from_stage=None)

    apply_intent_amendment(args, context, str(checkpoint))

    assert context.intent_amended is True
    assert "intent_amended" not in context.to_dict()


def test_a_refused_amendment_leaves_the_amendment_flag_unset(tmp_path: Path) -> None:
    context = FlowContext(target_worktree=str(tmp_path / "absent"), intent_data=_checkpoint_intent())
    context.intent_branch = _INTENT_BRANCH
    intent_file = tmp_path / "intent.json"
    intent_file.write_text(json.dumps({**_user_fields(), "title": "Amended title"}), encoding="utf-8")
    args = argparse.Namespace(intent_file=str(intent_file), amend_intent=False, dry_run=False, from_stage=None)

    with pytest.raises(CliRefusal):
        apply_intent_amendment(args, context, str(tmp_path / "checkpoint.json"))

    assert context.intent_amended is False


def test_checkpoint_without_an_intent_branch_records_no_row(tmp_path: Path) -> None:
    context = FlowContext(target_worktree=str(tmp_path / "absent"), intent_data={})

    recorded = amend_record.record_amendment_row(context, {"branch": _INTENT_PREFIX, "status": "amended"})

    assert recorded is None
    assert CHECKPOINT_AMENDMENT_REVISION_KEY not in context.intent_data
    assert not (tmp_path / "absent").exists()
