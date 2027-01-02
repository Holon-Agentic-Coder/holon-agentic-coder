from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
from contextlib import chdir
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor import flow_watchdog
from sandbox_executor.cli import main
from sandbox_executor.cli.commands import _flow_amend as flow_amend
from sandbox_executor.cli.commands import _flow_amend_record as amend_record
from sandbox_executor.cli.commands._flow_checkpoint_revision import (
    CHECKPOINT_AMENDMENT_REVISION_KEY,
    amendment_revision_token,
)
from sandbox_executor.exit_errors import CliRefusal
from sandbox_executor.flow import FlowContext, FlowStage, StageResult, StageStatus
from sandbox_executor.flow.checkpoint import load_checkpoint, save_checkpoint
from sandbox_executor.flow.child_progress import FAILED, MERGED, PENDING, PROGRESS_KEY, REVIEW_DONE
from sandbox_executor.ledger.merged import read_merged_rows_at_ref
from sandbox_executor.orchestration import slot_resume
from sandbox_executor.orchestration.slot_table import SlotRow

from tests.cli import test_flow_amend_in_place as in_place
from tests.cli.test_flow_amend_in_place import InPlaceRepos, repos
from tests.flow.decomposition_fakes import AGENT, MODEL
from tests.flow.test_amended_split_resume import (
    AMENDED_CONSTRAINTS,
    GRANDCHILD,
    HALTED_CHILD,
    _default_checkpoint,
    _write_default_checkpoint,
    approved_child_results,
    split,
)
from tests.process_helpers import checked_git
from tests.test_resolver_prompt_delivery import stubbed_credentials

__all__ = ["repos", "split", "stubbed_credentials"]

_ALL_REFS = ("for-each-ref", "--format=%(refname) %(objectname)")
_AMENDED_FIELDS = {
    "goal": in_place._AMENDED_GOAL,
    "constraints": AMENDED_CONSTRAINTS,
    "acceptance_criteria": in_place._AMENDED_CRITERIA,
}
_FAKE_CLAUDE = """#!{python}
import sys
from pathlib import Path
with (Path({records!r}) / "calls").open("a", encoding="utf-8") as log:
    log.write("claude " + " ".join(sys.argv[1:]) + "\\n")
sys.exit(1)
"""
_FAKE_GH = """#!{python}
import json, sys
from pathlib import Path
with (Path({records!r}) / "calls").open("a", encoding="utf-8") as log:
    log.write("gh " + " ".join(sys.argv[1:]) + "\\n")
print(json.dumps({{"state": "OPEN", "number": 7}}))
"""


@pytest.fixture
def gh_write_guard() -> list[str]:
    # why: the fake gh binary on PATH intercepts every gh call in these real-git CLI tests
    return []


@pytest.fixture
def fake_tools(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, stubbed_credentials: None) -> Path:
    records = tmp_path / "records"
    records.mkdir()
    calls_log = records / "calls"
    calls_log.write_text("", encoding="utf-8")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name, source in (("claude", _FAKE_CLAUDE), ("gh", _FAKE_GH)):
        tool = bin_dir / name
        tool.write_text(source.format(python=sys.executable, records=str(records)), encoding="utf-8")
        tool.chmod(0o755)
    monkeypatch.setenv("PATH", str(bin_dir), prepend=os.pathsep)
    monkeypatch.setenv("HOLON_IN_SANDBOX", "1")
    return calls_log


def _tree_snapshot(*roots: Path) -> dict[str, str]:
    files: dict[str, str] = {}
    for root in roots:
        if root.is_file():
            files[str(root)] = hashlib.sha256(root.read_bytes()).hexdigest()
            continue
        if root.is_dir():
            for path in sorted(root.rglob("*")):
                if path.is_file():
                    files[str(path)] = hashlib.sha256(path.read_bytes()).hexdigest()
    return files


def _refs_and_checkpoint(flow: InPlaceRepos, checkpoint: Path) -> tuple[str, str, bytes]:
    return (
        checked_git(flow.origin, *_ALL_REFS),
        checked_git(flow.host, *_ALL_REFS),
        checkpoint.read_bytes(),
    )


def _run_cli(flow: InPlaceRepos, *argv: str) -> int:
    log_dir = str(flow.host.parent / "run-logs")
    with pytest.raises(SystemExit) as exited:
        main(["--flow-log-dir", log_dir, *argv])
    return int(exited.value.code)


def _prepare_split_state(
    flow: InPlaceRepos,
    statuses: tuple[str, str, str] = (MERGED, REVIEW_DONE, PENDING),
    child_kind: str = "split-reviewed",
) -> Path:
    context = flow.checkpoint_context()
    context.agent, context.model = AGENT, MODEL
    payload = context.stage_results[FlowStage.EXECUTE.value].payload
    for entry, status in zip(payload[PROGRESS_KEY], statuses, strict=True):
        entry["status"] = status
        entry["pr_number"] = 9 if status in (MERGED, REVIEW_DONE) else None
    context.stage_results[FlowStage.EXECUTE.value] = StageResult(FlowStage.EXECUTE, StageStatus.FAILED, payload=payload)
    _write_default_checkpoint(flow, child_kind)
    text = json.dumps({"context": context.to_dict(), "current_stage": FlowStage.EXECUTE.value})
    flow.checkpoint.write_text(text, encoding="utf-8")
    flow.intent_file.write_text(json.dumps(in_place._amended(**_AMENDED_FIELDS)), encoding="utf-8")
    return flow.checkpoint


def _stop_on_branch(target_branch: str, message: str) -> Any:
    real_record = amend_record.record_amendment_row

    def wrapped(context: Any, row: Any) -> dict[str, Any] | None:
        if context.intent_branch == target_branch:
            raise CliRefusal(message)
        return real_record(context, row)

    return wrapped


def _stop_before_parent_save(context: Any, *args: Any, **kwargs: Any) -> str:
    if context.intent_branch == in_place._INTENT_BRANCH:
        raise OSError("simulated stop before parent checkpoint save")
    return save_checkpoint(context, *args, **kwargs)


def _stop_patch(stop_point: str) -> tuple[Any, str, Any]:
    real_append = amend_record._append_ledger_row

    def stop_on_execution(context: Any, branch: str, *rest: Any) -> str | None:
        if branch == in_place._EXECUTION_BRANCH:
            return "simulated stop after first branch"
        return real_append(context, branch, *rest)

    patches = {
        "after-first-branch": (amend_record, "_append_ledger_row", stop_on_execution),
        "between-parent-and-children": (
            flow_amend,
            "record_amendment_row",
            _stop_on_branch(HALTED_CHILD, "simulated stop between parent and child rows"),
        ),
        "between-two-subintents": (
            flow_amend,
            "record_amendment_row",
            _stop_on_branch(GRANDCHILD, "simulated stop between two sub-intent rows"),
        ),
        "before-checkpoint-save": (flow_amend, "save_checkpoint", _stop_before_parent_save),
    }
    return patches[stop_point]


def _simulate_interrupted_amendment(flow: InPlaceRepos, checkpoint: Path, stop_point: str) -> None:
    target, attr, replacement = _stop_patch(stop_point)
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(target, attr, replacement)
        code = _run_cli(
            flow,
            "flow",
            str(flow.intent_file),
            "--checkpoint",
            str(checkpoint),
            "--amend-intent",
            "--target-worktree",
            str(flow.host),
        )
        assert code != 0


def _amended_rows(flow: InPlaceRepos, branch: str) -> list[dict[str, Any]]:
    rows = read_merged_rows_at_ref(str(flow.origin), f"refs/heads/{branch}", "intents.jsonl")
    return [row for row in rows if row.get("status") == "amended"]


@pytest.mark.parametrize(
    ("stop_point", "expected_counts_before"),
    [
        ("after-first-branch", [1, 0, 0, 0]),
        ("between-parent-and-children", [1, 1, 0, 0]),
        ("between-two-subintents", [1, 1, 1, 0]),
        ("before-checkpoint-save", [1, 1, 1, 1]),
    ],
)
def test_interrupted_amendment_stop_points_refuse_plain_resume_and_recover(
    split: InPlaceRepos,
    fake_tools: Path,
    capsys: pytest.CaptureFixture[str],
    stop_point: str,
    expected_counts_before: list[int],
) -> None:
    checkpoint = _prepare_split_state(split)
    _simulate_interrupted_amendment(split, checkpoint, stop_point)
    all_branches = (in_place._INTENT_BRANCH, in_place._EXECUTION_BRANCH, HALTED_CHILD, GRANDCHILD)
    assert [len(_amended_rows(split, branch)) for branch in all_branches] == expected_counts_before
    capsys.readouterr()
    fake_tools.write_text("", encoding="utf-8")
    before = _refs_and_checkpoint(split, checkpoint)

    code = _run_cli(split, "flow", "--checkpoint", str(checkpoint), "--target-worktree", str(split.host))

    err = capsys.readouterr().err
    assert code != 0
    assert "--amend-intent" in err
    assert fake_tools.read_text(encoding="utf-8") == ""
    assert _refs_and_checkpoint(split, checkpoint) == before

    _run_cli(
        split,
        "flow",
        str(split.intent_file),
        "--checkpoint",
        str(checkpoint),
        "--amend-intent",
        "--target-worktree",
        str(split.host),
    )

    assert [len(_amended_rows(split, branch)) for branch in all_branches] == [1, 1, 1, 1]
    newest = _amended_rows(split, in_place._INTENT_BRANCH)[-1]
    saved = load_checkpoint(str(checkpoint)).context
    assert saved.intent_data["goal"] == in_place._AMENDED_GOAL
    assert saved.intent_data[CHECKPOINT_AMENDMENT_REVISION_KEY] == amendment_revision_token(newest)
    capsys.readouterr()
    _run_cli(
        split,
        "flow",
        "--checkpoint",
        str(checkpoint),
        "--from-stage",
        "calibrate",
        "--skip-calibrate",
        "--dry-run",
        "--target-worktree",
        str(split.host),
    )
    dry_err = capsys.readouterr().err
    assert "Pipeline run initiated" in dry_err
    assert "older than the newest amendment row" not in dry_err


def test_all_six_cli_entries_refuse_stale_checkpoint(
    split: InPlaceRepos,
    fake_tools: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    checkpoint = _prepare_split_state(split)
    _simulate_interrupted_amendment(split, checkpoint, "after-first-branch")
    discovered = _default_checkpoint(split, checkpoint.read_text(encoding="utf-8"), "amend-in-place")
    finding = flow_watchdog.FlowFinding(
        slug="amend-in-place",
        state=flow_watchdog.FlowState.ORPHANED,
        lock_path=str(split.host.parent / "lock"),
        worktree=str(split.host),
        checkpoint=str(checkpoint),
    )
    watchdog_cmd = flow_watchdog.resume_command(finding)
    watchdog_argv = watchdog_cmd[watchdog_cmd.index("flow") :]
    slot_row = SlotRow("slot-1", AGENT, MODEL, "local", (), True)
    slot_argv = slot_resume.resume_argv(slot_row, split.intent_file, checkpoint, split.host)[1:]

    entries: list[tuple[str, list[str], bool]] = [
        ("checkpoint-only", ["flow", "--checkpoint", str(checkpoint), "--target-worktree", str(split.host)], False),
        (
            "intent-and-checkpoint",
            ["flow", str(split.intent_file), "--checkpoint", str(checkpoint), "--target-worktree", str(split.host)],
            False,
        ),
        (
            "from-stage-execute",
            [
                "flow",
                str(split.intent_file),
                "--checkpoint",
                str(checkpoint),
                "--from-stage",
                "execute",
                "--target-worktree",
                str(split.host),
            ],
            False,
        ),
        (
            "from-stage-review",
            [
                "flow",
                str(split.intent_file),
                "--checkpoint",
                str(checkpoint),
                "--from-stage",
                "review",
                "--target-worktree",
                str(split.host),
            ],
            False,
        ),
        (
            "from-stage-calibrate",
            [
                "flow",
                str(split.intent_file),
                "--checkpoint",
                str(checkpoint),
                "--from-stage",
                "calibrate",
                "--target-worktree",
                str(split.host),
            ],
            False,
        ),
        (
            "auto-discovered",
            ["flow", str(split.intent_file), "--from-stage", "review", "--target-worktree", str(split.host)],
            True,
        ),
        ("flow-watchdog", watchdog_argv, False),
        ("slot-keeper", slot_argv, False),
    ]

    for label, argv, uses_discovered in entries:
        capsys.readouterr()
        fake_tools.write_text("", encoding="utf-8")
        target_ckpt = discovered if uses_discovered else checkpoint
        before = _refs_and_checkpoint(split, target_ckpt)
        with chdir(split.host):
            code = _run_cli(split, *argv)
        err = capsys.readouterr().err
        assert code != 0, label
        assert "--amend-intent" in err, label
        assert fake_tools.read_text(encoding="utf-8") == "", label
        assert _refs_and_checkpoint(split, target_ckpt) == before, label


def test_reviewed_subintent_not_merged_and_pending_subintent_not_run_on_stale_checkpoint(
    split: InPlaceRepos,
    fake_tools: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    checkpoint = _prepare_split_state(split, statuses=(MERGED, REVIEW_DONE, PENDING), child_kind="completed")
    _simulate_interrupted_amendment(split, checkpoint, "after-first-branch")
    capsys.readouterr()
    fake_tools.write_text("", encoding="utf-8")
    before = _refs_and_checkpoint(split, checkpoint)

    code = _run_cli(split, "flow", "--checkpoint", str(checkpoint), "--target-worktree", str(split.host))

    assert code != 0
    assert "--amend-intent" in capsys.readouterr().err
    assert fake_tools.read_text(encoding="utf-8") == ""
    assert _refs_and_checkpoint(split, checkpoint) == before
    progress = load_checkpoint(str(checkpoint)).context.stage_results[FlowStage.EXECUTE.value].payload[PROGRESS_KEY]
    assert [entry["status"] for entry in progress] == [MERGED, REVIEW_DONE, PENDING]


def _push_origin_only_row(flow: InPlaceRepos, tmp_path: Path, branch: str, rel_path: str, line: str) -> str:
    side_clone = tmp_path / f"side-{abs(hash((branch, rel_path, line)))}"
    subprocess.run(
        ["git", "clone", "-q", "-b", branch, str(flow.origin), str(side_clone)],
        check=True,
        capture_output=True,
    )
    target = side_clone / rel_path
    target.parent.mkdir(parents=True, exist_ok=True)
    with target.open("a", encoding="utf-8") as handle:
        handle.write(line + "\n")
    checked_git(side_clone, "add", "-A")
    checked_git(side_clone, "commit", "-q", "-m", "origin-only intent row")
    checked_git(side_clone, "push", "-q", "origin", branch)
    return checked_git(side_clone, "rev-parse", "HEAD")


def test_origin_only_amendment_row_is_detected_without_mutating_repo(
    repos: InPlaceRepos,
    fake_tools: Path,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    row = {
        **in_place._amended(goal=in_place._AMENDED_GOAL),
        "status": "amended",
        "amended_at": "2027-01-02T01:00:00Z",
        "created_at": "2027-01-02T01:00:00Z",
        "ledger_revision": 2,
        "branch": in_place._INTENT_PREFIX,
        "intent_id": in_place._INTENT_PREFIX,
        "intent_branch": in_place._INTENT_BRANCH,
    }
    remote_sha = _push_origin_only_row(
        repos,
        tmp_path,
        in_place._INTENT_BRANCH,
        "holon-knowledge/ledger/pending/intents/origin-only.jsonl",
        json.dumps(row),
    )
    local_check = subprocess.run(
        ["git", "cat-file", "-e", f"{remote_sha}^{{commit}}"], cwd=repos.host, check=False, capture_output=True
    )
    assert local_check.returncode != 0
    files_before = _tree_snapshot(repos.host, repos.origin, repos.checkpoint)

    code = _run_cli(repos, "flow", "--checkpoint", str(repos.checkpoint), "--target-worktree", str(repos.host))

    err = capsys.readouterr().err
    assert code != 0
    assert "--amend-intent" in err
    assert fake_tools.read_text(encoding="utf-8") == ""
    assert _tree_snapshot(repos.host, repos.origin, repos.checkpoint) == files_before


@pytest.mark.parametrize("failure_mode", ["corrupt-canonical", "corrupt-fragment", "unreachable-origin"])
def test_unreadable_newest_row_fails_closed(
    repos: InPlaceRepos,
    fake_tools: Path,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    failure_mode: str,
) -> None:
    if failure_mode == "corrupt-canonical":
        _push_origin_only_row(
            repos, tmp_path, in_place._INTENT_BRANCH, "holon-knowledge/ledger/intents.jsonl", "{not valid json"
        )
    elif failure_mode == "corrupt-fragment":
        _push_origin_only_row(
            repos,
            tmp_path,
            in_place._INTENT_BRANCH,
            "holon-knowledge/ledger/pending/intents/corrupt.jsonl",
            "not-a-json-object",
        )
    else:
        checked_git(repos.host, "remote", "set-url", "origin", str(tmp_path / "missing-remote.git"))

    before = _refs_and_checkpoint(repos, repos.checkpoint)
    code = _run_cli(repos, "flow", "--checkpoint", str(repos.checkpoint), "--target-worktree", str(repos.host))

    err = capsys.readouterr().err
    assert code != 0
    assert "could not read the newest amendment row" in err
    assert "--amend-intent" in err
    assert fake_tools.read_text(encoding="utf-8") == ""
    assert _refs_and_checkpoint(repos, repos.checkpoint) == before


def test_dry_run_decides_identically_and_writes_no_files(
    repos: InPlaceRepos,
    fake_tools: Path,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    row = {
        **in_place._amended(goal=in_place._AMENDED_GOAL),
        "status": "amended",
        "amended_at": "2027-01-02T02:00:00Z",
        "created_at": "2027-01-02T02:00:00Z",
        "ledger_revision": 2,
        "branch": in_place._INTENT_PREFIX,
        "intent_id": in_place._INTENT_PREFIX,
        "intent_branch": in_place._INTENT_BRANCH,
    }
    _push_origin_only_row(
        repos,
        tmp_path,
        in_place._INTENT_BRANCH,
        "holon-knowledge/ledger/pending/intents/dry.jsonl",
        json.dumps(row),
    )
    files_before = _tree_snapshot(repos.host, repos.origin, repos.checkpoint)

    dry_code = _run_cli(
        repos, "flow", "--checkpoint", str(repos.checkpoint), "--dry-run", "--target-worktree", str(repos.host)
    )
    dry_err = capsys.readouterr().err
    real_code = _run_cli(repos, "flow", "--checkpoint", str(repos.checkpoint), "--target-worktree", str(repos.host))
    real_err = capsys.readouterr().err

    assert dry_code != 0
    assert dry_code == real_code
    assert "--amend-intent" in dry_err
    assert dry_err == real_err
    assert fake_tools.read_text(encoding="utf-8") == ""
    assert _tree_snapshot(repos.host, repos.origin, repos.checkpoint) == files_before


def test_plain_resume_after_completed_amendment_passes_guard(
    repos: InPlaceRepos,
    fake_tools: Path,
) -> None:
    repos.amend(in_place._amended(goal=in_place._AMENDED_GOAL))

    code = _run_cli(
        repos,
        "flow",
        "--checkpoint",
        str(repos.checkpoint),
        "--from-stage",
        "calibrate",
        "--skip-calibrate",
        "--dry-run",
        "--target-worktree",
        str(repos.host),
    )

    assert code == 0
    assert fake_tools.read_text(encoding="utf-8") == ""


def test_plain_resume_after_completed_split_amendment_with_halted_child_passes_guard(
    split: InPlaceRepos,
    fake_tools: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _prepare_split_state(split, statuses=(MERGED, FAILED, PENDING), child_kind=FlowStage.EXECUTE.value)
    child_ckpt = _default_checkpoint(split, name=HALTED_CHILD)
    child_goal_before = load_checkpoint(str(child_ckpt)).context.intent_data["goal"]

    split.amend(in_place._amended(**_AMENDED_FIELDS))

    assert load_checkpoint(str(child_ckpt)).context.intent_data["goal"] == child_goal_before
    capsys.readouterr()
    _run_cli(
        split,
        "flow",
        "--checkpoint",
        str(split.checkpoint),
        "--from-stage",
        "calibrate",
        "--skip-calibrate",
        "--dry-run",
        "--target-worktree",
        str(split.host),
    )
    err = capsys.readouterr().err
    assert "Pipeline run initiated" in err
    assert "older than the newest amendment row" not in err
    assert "claude" not in fake_tools.read_text(encoding="utf-8")


def test_flow_without_amendment_and_repo_without_origin_pass_guard(
    repos: InPlaceRepos,
    fake_tools: Path,
) -> None:
    code_with_origin = _run_cli(
        repos,
        "flow",
        "--checkpoint",
        str(repos.checkpoint),
        "--from-stage",
        "calibrate",
        "--skip-calibrate",
        "--dry-run",
        "--target-worktree",
        str(repos.host),
    )
    assert code_with_origin == 0

    checked_git(repos.host, "remote", "remove", "origin")
    code_without_origin = _run_cli(
        repos,
        "flow",
        "--checkpoint",
        str(repos.checkpoint),
        "--from-stage",
        "calibrate",
        "--skip-calibrate",
        "--dry-run",
        "--target-worktree",
        str(repos.host),
    )
    assert code_without_origin == 0
    assert fake_tools.read_text(encoding="utf-8") == ""


def test_amendment_row_of_other_flow_or_parent_intent_does_not_refuse(
    split: InPlaceRepos,
    fake_tools: Path,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    other_flow_row = {
        "slug": "other-flow",
        "goal": "Other flow amended goal",
        "status": "amended",
        "amended_at": "2027-01-02T03:00:00Z",
        "created_at": "2027-01-02T03:00:00Z",
        "ledger_revision": 2,
        "branch": "I-9999999999-other-flow",
        "intent_id": "I-9999999999-other-flow",
        "intent_branch": "I-9999999999-other-flow/_",
    }
    _push_origin_only_row(
        split,
        tmp_path,
        in_place._INTENT_BRANCH,
        "holon-knowledge/ledger/pending/intents/other.jsonl",
        json.dumps(other_flow_row),
    )
    capsys.readouterr()
    _run_cli(
        split,
        "flow",
        "--checkpoint",
        str(split.checkpoint),
        "--from-stage",
        "calibrate",
        "--skip-calibrate",
        "--dry-run",
        "--target-worktree",
        str(split.host),
    )
    other_err = capsys.readouterr().err
    assert "Pipeline run initiated" in other_err
    assert "older than the newest amendment row" not in other_err

    parent_row = {
        **in_place._amended(goal=in_place._AMENDED_GOAL),
        "status": "amended",
        "amended_at": "2027-01-02T03:05:00Z",
        "created_at": "2027-01-02T03:05:00Z",
        "ledger_revision": 2,
        "branch": in_place._INTENT_PREFIX,
        "intent_id": in_place._INTENT_PREFIX,
        "intent_branch": in_place._INTENT_BRANCH,
    }
    _push_origin_only_row(
        split,
        tmp_path,
        HALTED_CHILD,
        "holon-knowledge/ledger/pending/intents/parent.jsonl",
        json.dumps(parent_row),
    )
    child_ctx = FlowContext(
        target_worktree=str(split.host),
        intent_data={
            "slug": "halted-child",
            "goal": "Add the lexer",
            "branch": HALTED_CHILD.removesuffix("/_"),
            "parent_intent_branch": in_place._INTENT_BRANCH,
            "target_branch": in_place._PLAN_BRANCH,
        },
        agent=AGENT,
        model=MODEL,
    )
    child_ctx.intent_branch = HALTED_CHILD
    child_ctx.stage_results[FlowStage.REVIEW.value] = approved_child_results()["review"]
    child_ckpt = tmp_path / "child-checkpoint.json"
    child_ckpt.write_text(json.dumps({"context": child_ctx.to_dict(), "current_stage": "review"}), encoding="utf-8")

    child_code = _run_cli(
        split,
        "flow",
        "--checkpoint",
        str(child_ckpt),
        "--from-stage",
        "calibrate",
        "--skip-calibrate",
        "--dry-run",
        "--target-worktree",
        str(split.host),
    )
    assert child_code == 0
    assert fake_tools.read_text(encoding="utf-8") == ""


def test_legacy_checkpoint_without_revision_key_matching_amended_text_passes_guard(
    repos: InPlaceRepos,
    fake_tools: Path,
) -> None:
    repos.amend(in_place._amended(goal=in_place._AMENDED_GOAL))
    payload = json.loads(repos.checkpoint.read_text(encoding="utf-8"))
    assert payload["context"]["intent_data"].pop(CHECKPOINT_AMENDMENT_REVISION_KEY, None) is not None
    repos.checkpoint.write_text(json.dumps(payload), encoding="utf-8")

    code = _run_cli(
        repos,
        "flow",
        "--checkpoint",
        str(repos.checkpoint),
        "--from-stage",
        "calibrate",
        "--skip-calibrate",
        "--dry-run",
        "--target-worktree",
        str(repos.host),
    )

    assert code == 0
    assert fake_tools.read_text(encoding="utf-8") == ""
