from __future__ import annotations

import json
from functools import partial
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor.entrypoint import review_loop, review_loop_commit, review_loop_prepare, review_loop_prompt
from sandbox_executor.entrypoint.review_loop_commit import CommitCallbacks, CommitOptions
from sandbox_executor.entrypoint.review_loop_prepare import ReviewPreparationError
from sandbox_executor.module_budget_guard import MODULE_BUDGET_CONFIG
from sandbox_executor.review_report import FindingDisposition, FindingRow
from sandbox_executor.review_target import ReviewTarget
from sandbox_executor.touch_set import TouchSet
from sandbox_executor.worktree_head import ReattachOutcome, ReattachStatus

from tests.process_helpers import ProcessResult


def _callbacks(run: Any, log: Any = None) -> CommitCallbacks:
    return CommitCallbacks(
        run_cmd=run,
        verify_before_push=lambda _r, _i: (True, True, None),
        checked=lambda _a, _r, _s: ProcessResult(),
        restore_budget_config=lambda _r, _i: None,
        log_stderr=log or (lambda _m: None),
    )


_applied = partial(FindingDisposition, path="a.py", line=1, summary="fix", disposition="applied")


def test_prompt_parsing_helpers(tmp_path: Path) -> None:
    missing = str(tmp_path / "missing.json")
    invalid = tmp_path / "invalid.json"
    invalid.write_text("{broken", encoding="utf-8")
    valid = tmp_path / "valid.json"
    valid.write_text(json.dumps({"ok": True}), encoding="utf-8")

    assert review_loop_prompt._read_json_payload(None) is None
    assert review_loop_prompt._read_json_payload(missing) is None
    assert review_loop_prompt._read_json_payload(str(invalid)) is None
    assert review_loop_prompt._read_json_payload(str(valid)) == {"ok": True}

    assert review_loop_prompt._parse_positive_int(True) is None
    assert review_loop_prompt._parse_positive_int(0) is None
    assert review_loop_prompt._parse_positive_int(-3) is None
    assert review_loop_prompt._parse_positive_int(7) == 7

    assert review_loop_prompt._parse_reviewers("not-a-list") == (1,)
    assert review_loop_prompt._parse_reviewers([]) == (1,)
    assert review_loop_prompt._parse_reviewers(["x", 2, 4]) == (2, 4)


def test_load_findings_touch_set_and_build_prompt(tmp_path: Path) -> None:
    dict_file = tmp_path / "findings_dict.json"
    dict_file.write_text(
        json.dumps(
            {
                "findings": [
                    {
                        "id": "FIND-CI-1",
                        "severity": "CRITICAL",
                        "file": "a.py",
                        "line": 12,
                        "reviewers": [1, 2],
                        "summary": "lint failed",
                        "recommendation": "fix it",
                        "introduced_by_action_id": "ACT-1",
                    },
                    "skip-non-dict",
                ],
                "touch_set": ["a.py", "b.py"],
            }
        ),
        encoding="utf-8",
    )
    list_file = tmp_path / "findings_list.json"
    list_file.write_text(json.dumps([{"summary": "nit item"}]), encoding="utf-8")

    rows, action_ids = review_loop_prompt._load_resolver_findings(str(dict_file))
    assert len(rows) == 1
    assert rows[0] == FindingRow("FIND-CI-1", "critical", "a.py", 12, (1, 2), "lint failed", "fix it")
    assert action_ids == {"FIND-CI-1": "ACT-1"}
    assert review_loop_prompt._load_resolver_touch_set(str(dict_file)) == ("a.py", "b.py")

    list_rows, list_actions = review_loop_prompt._load_resolver_findings(str(list_file))
    assert len(list_rows) == 1
    assert list_rows[0].id == "R1-F1"
    assert list_actions == {}
    assert review_loop_prompt._load_resolver_touch_set(str(list_file)) == ()

    parsed_ts = review_loop_prompt._parse_touch_set(TouchSet.from_row(["a.py"]))
    assert parsed_ts is not None and [e.path for e in parsed_ts.entries] == ["a.py"]
    assert review_loop_prompt._parse_touch_set("a.py") is None
    assert review_loop_prompt._touch_set_prompt_section(()) == ""

    prompt = review_loop_prompt._build_resolver_prompt(
        "/repo", "branch-1", 2, rows, "/repo/dispositions.json", touch_set=("a.py",)
    )
    assert "FIND-CI" in prompt
    assert "## Allowed Touch Set" in prompt
    assert "`a.py`" in prompt


@pytest.mark.parametrize(
    "bad_flag", ["--force", "-f", "--force-with-lease", "--amend", "rebase", "--force-if-includes"]
)
def test_assert_safe_git_args_rejects_forbidden_flags(bad_flag: str) -> None:
    review_loop_commit._assert_safe_git_args(["git", "commit", "-m", "ok"])
    with pytest.raises(ValueError, match="Forbidden"):
        review_loop_commit._assert_safe_git_args(["git", "push", bad_flag])


def test_worktree_changed_paths_and_touch_set_refusal() -> None:
    normal = ProcessResult(0, " M a.py\0?? b.py\0")
    assert review_loop_commit._worktree_changed_paths("/repo", callbacks=_callbacks(lambda *a, **k: normal)) == [
        "a.py",
        "b.py",
    ]
    renamed = ProcessResult(0, "R  new.py\0old.py\0C  copy.py\0src.py\0")
    assert review_loop_commit._worktree_changed_paths("/repo", callbacks=_callbacks(lambda *a, **k: renamed)) == [
        "new.py",
        "old.py",
        "copy.py",
        "src.py",
    ]
    failed = ProcessResult(1, "", "fatal")
    assert review_loop_commit._worktree_changed_paths("/repo", callbacks=_callbacks(lambda *a, **k: failed)) is None

    assert (
        review_loop_commit._touch_set_commit_refusal(
            "/repo", ("a.py", "b.py"), callbacks=_callbacks(lambda *a, **k: normal)
        )
        is None
    )
    refusal = review_loop_commit._touch_set_commit_refusal(
        "/repo", ("a.py",), callbacks=_callbacks(lambda *a, **k: normal)
    )
    assert refusal is not None and "b.py" in refusal
    err_refusal = review_loop_commit._touch_set_commit_refusal(
        "/repo", ("a.py",), callbacks=_callbacks(lambda *a, **k: failed)
    )
    assert err_refusal is not None and "failed to inspect" in err_refusal


def test_resolver_commit_message_and_head_reset() -> None:
    msg = review_loop_commit._resolver_commit_message(
        3, [_applied("F1", "nit"), _applied("F2", "critical"), _applied("F3", "important")]
    )
    assert "Review-Finding-Ids: F1, F2, F3" in msg
    assert "Review-Severity: critical" in msg
    fallback = review_loop_commit._resolver_commit_message(2, [])
    assert "Review-Finding-Ids: ITER-2" in fallback
    assert "Review-Severity: nit" in fallback

    calls: list[list[str]] = []

    def fake_run(args: list[str], **_kwargs: Any) -> ProcessResult:
        calls.append(args)
        return ProcessResult()

    cb = CommitCallbacks(
        run_cmd=fake_run,
        verify_before_push=lambda _r, _i: (True, True, None),
        checked=lambda _a, _r, _s: ProcessResult(0, "abc123\n"),
        restore_budget_config=lambda _r, _i: None,
        log_stderr=lambda _m: None,
    )
    assert review_loop_commit._reset_to_pre_resolver_head("/repo", "abc123", callbacks=cb) == "abc123"
    assert calls == []
    assert review_loop_commit._reset_to_pre_resolver_head("/repo", "def456", callbacks=cb) == "def456"
    assert calls == [["git", "reset", "--soft", "def456"]]


def test_stage_and_commit_resolution_success_and_failure() -> None:
    cb_ok = CommitCallbacks(
        run_cmd=lambda _args, **_kwargs: ProcessResult(),
        verify_before_push=lambda _r, _i: (True, True, None),
        checked=lambda _a, _r, _s: ProcessResult(0, "deadbeef\n"),
        restore_budget_config=lambda _r, _i: None,
        log_stderr=lambda _m: None,
    )
    updated, new_head, err = review_loop_commit._stage_and_commit_resolution(
        "/repo", "branch-1", 1, (_applied("F1", "important"),), callbacks=cb_ok
    )
    assert err is None
    assert new_head == "deadbeef"
    assert updated[0].commit_sha == "deadbeef"

    def run_fail(args: list[str], **_kwargs: Any) -> ProcessResult:
        return ProcessResult(1, "", "hook rejected") if args[:2] == ["git", "commit"] else ProcessResult()

    cb_fail = CommitCallbacks(
        run_cmd=run_fail,
        verify_before_push=lambda _r, _i: (True, True, None),
        checked=lambda _a, _r, _s: ProcessResult(0, "deadbeef\n"),
        restore_budget_config=lambda _r, _i: None,
        log_stderr=lambda _m: None,
    )
    _, failed_head, fail_err = review_loop_commit._stage_and_commit_resolution(
        "/repo", "branch-1", 1, (_applied("F1", "important"),), callbacks=cb_fail
    )
    assert failed_head is None
    assert fail_err is not None and "hook rejected" in fail_err


def test_commit_resolution_paths_with_injected_callbacks(tmp_path: Path) -> None:
    disps = (_applied("F1", "important"),)
    logs: list[str] = []

    def make_cb(
        status_out: str, verify_res: tuple[bool, bool, str | None] = (True, True, None), new_head: str = "sha2"
    ) -> CommitCallbacks:
        def fake_run(args: list[str], **_kwargs: Any) -> ProcessResult:
            if args[:2] == ["git", "status"]:
                return ProcessResult(0, status_out)
            return ProcessResult()

        heads = iter(["sha1", new_head])
        return CommitCallbacks(
            run_cmd=fake_run,
            verify_before_push=lambda _r, _i: verify_res,
            checked=lambda _a, _r, _s: ProcessResult(0, f"{next(heads)}\n"),
            format_own_plan_artifacts=lambda _r, _b: [],
            restore_budget_config=lambda _r, _i: None,
            log_stderr=logs.append,
        )

    _, head, lint_ok, tests_ok, err = review_loop_commit._commit_resolution(
        str(tmp_path), "b", 1, disps, CommitOptions(dry_run=True), callbacks=make_cb(" M a.py\n")
    )
    assert (head, lint_ok, tests_ok, err) == ("sha1", False, False, None)

    _, head, lint_ok, tests_ok, err = review_loop_commit._commit_resolution(
        str(tmp_path), "b", 1, disps, CommitOptions(), callbacks=make_cb("")
    )
    assert (head, lint_ok, tests_ok, err) == ("sha1", False, False, None)

    _, head, lint_ok, tests_ok, err = review_loop_commit._commit_resolution(
        str(tmp_path),
        "b",
        1,
        disps,
        CommitOptions(touch_set=("allowed.py",)),
        callbacks=make_cb(" M other.py\0"),
    )
    assert (head, lint_ok, tests_ok) == ("sha1", False, False)
    assert err is not None and "other.py" in err and logs

    _, head, lint_ok, tests_ok, err = review_loop_commit._commit_resolution(
        str(tmp_path),
        "b",
        1,
        disps,
        CommitOptions(),
        callbacks=make_cb(" M a.py\n", verify_res=(True, False, "tests failed")),
    )
    assert (head, lint_ok, tests_ok, err) == ("sha1", True, False, "tests failed")

    updated, head, lint_ok, tests_ok, err = review_loop_commit._commit_resolution(
        str(tmp_path), "b", 1, disps, CommitOptions(), callbacks=make_cb(" M a.py\n")
    )
    assert (head, lint_ok, tests_ok, err) == ("sha2", True, True, None)
    assert updated[0].commit_sha == "sha2"

    with pytest.raises(TypeError, match="callbacks"):
        review_loop_commit._commit_resolution(str(tmp_path), "b", 1, disps, CommitOptions())  # type: ignore[call-arg]


def test_intent_row_and_restore_budget_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ledger_dir = tmp_path / "holon-knowledge" / "ledger"
    ledger_dir.mkdir(parents=True)
    intents = ledger_dir / "intents.jsonl"
    intents.write_text(
        json.dumps({"branch": "I-1", "id": "short"}) + "\n" + json.dumps({"branch": "I-10", "id": "ten"}) + "\n",
        encoding="utf-8",
    )
    assert review_loop_commit._intent_row(str(tmp_path), "I-1/P-1/E-1/_")["id"] == "short"
    assert review_loop_commit._intent_row(str(tmp_path), "I-10")["id"] == "ten"

    monkeypatch.setattr(review_loop_commit, "read_merged_rows", lambda _p: (_ for _ in ()).throw(OSError("boom")))
    assert review_loop_commit._intent_row(str(tmp_path), "I-1") == {}
    monkeypatch.setattr(review_loop_commit, "read_merged_rows", lambda _p: (_ for _ in ()).throw(ValueError("bad")))
    assert review_loop_commit._intent_row(str(tmp_path), "I-1") == {}
    # why: the narrowed catch lets an unexpected ledger bug surface instead of silently dropping the intent row
    monkeypatch.setattr(review_loop_commit, "read_merged_rows", lambda _p: (_ for _ in ()).throw(KeyError("bug")))
    with pytest.raises(KeyError):
        review_loop_commit._intent_row(str(tmp_path), "I-1")

    assert (
        review_loop_commit._restore_budget_config(
            str(tmp_path), {"module_budget_change": "maintainer"}, callbacks=_callbacks(lambda *a, **k: ProcessResult())
        )
        is None
    )
    assert (
        review_loop_commit._restore_budget_config(
            str(tmp_path), {}, callbacks=_callbacks(lambda *a, **k: ProcessResult(0, ""))
        )
        is None
    )

    tracked_calls: list[list[str]] = []

    def run_tracked(args: list[str], **_kwargs: Any) -> ProcessResult:
        tracked_calls.append(args)
        if args[:2] == ["git", "status"]:
            return ProcessResult(0, f" M {MODULE_BUDGET_CONFIG}\n")
        return ProcessResult()

    assert review_loop_commit._restore_budget_config(str(tmp_path), {}, callbacks=_callbacks(run_tracked)) is not None
    assert any(call[:2] == ["git", "restore"] for call in tracked_calls)

    cfg_path = tmp_path / MODULE_BUDGET_CONFIG
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    cfg_path.write_text("{}", encoding="utf-8")

    def run_untracked(args: list[str], **_kwargs: Any) -> ProcessResult:
        if args[:2] == ["git", "status"]:
            return ProcessResult(0, f"?? {MODULE_BUDGET_CONFIG}\n")
        if args[:2] == ["git", "cat-file"]:
            return ProcessResult(1)
        return ProcessResult()

    assert review_loop_commit._restore_budget_config(str(tmp_path), {}, callbacks=_callbacks(run_untracked)) is not None
    assert not cfg_path.exists()


def test_validate_mounted_workspace_helpers(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(review_loop_prepare, "run_cmd", lambda args, **_k: ProcessResult(0, "abc123\n"))
    assert review_loop_prepare._resolve_mounted_head_sha(str(tmp_path)) == "abc123"

    monkeypatch.setattr(review_loop_prepare, "run_cmd", lambda args, **_k: ProcessResult(1, "", "bad object"))
    with pytest.raises(ReviewPreparationError, match="bad object"):
        review_loop_prepare._resolve_mounted_head_sha(str(tmp_path))

    monkeypatch.setattr(review_loop_prepare, "run_cmd", lambda args, **_k: ProcessResult(1, "", ""))
    with pytest.raises(ReviewPreparationError, match="not a valid git commit"):
        review_loop_prepare._resolve_mounted_head_sha(str(tmp_path))

    review_loop_prepare._validate_checked_out_branch(str(tmp_path), ReviewTarget(raw="x", head_branch="", head_sha=""))

    monkeypatch.setattr(review_loop_prepare, "run_cmd", lambda args, **_k: ProcessResult(0, "feat\n"))
    review_loop_prepare._validate_checked_out_branch(
        str(tmp_path), ReviewTarget(raw="feat", head_branch="feat", head_sha="")
    )

    with pytest.raises(ReviewPreparationError, match="does not match"):
        review_loop_prepare._validate_checked_out_branch(
            str(tmp_path), ReviewTarget(raw="other", head_branch="other", head_sha="")
        )

    monkeypatch.setattr(review_loop_prepare, "run_cmd", lambda args, **_k: ProcessResult(1, ""))
    monkeypatch.setattr(
        review_loop_prepare,
        "reattach_branch",
        lambda *_a, **_k: ReattachOutcome(ReattachStatus.REATTACHED, "reattached"),
    )
    review_loop_prepare._validate_checked_out_branch(
        str(tmp_path), ReviewTarget(raw="feat", head_branch="feat", head_sha="")
    )

    monkeypatch.setattr(
        review_loop_prepare,
        "reattach_branch",
        lambda *_a, **_k: ReattachOutcome(ReattachStatus.REFUSED, "diverged"),
    )
    with pytest.raises(ReviewPreparationError, match="detached HEAD: diverged"):
        review_loop_prepare._validate_checked_out_branch(
            str(tmp_path), ReviewTarget(raw="feat", head_branch="feat", head_sha="")
        )

    review_loop_prepare._validate_checked_out_branch(
        str(tmp_path), ReviewTarget(raw="#42", head_branch="feat", head_sha="", pr_number=42)
    )

    with pytest.raises(ReviewPreparationError, match="does not exist"):
        review_loop_prepare._validate_mounted_workspace(
            str(tmp_path / "nope"), ReviewTarget(raw="feat", head_branch="feat", head_sha="")
        )

    monkeypatch.setattr(review_loop_prepare, "_resolve_mounted_head_sha", lambda _r, _f=None: "sha-actual")
    monkeypatch.setattr(review_loop_prepare, "_validate_checked_out_branch", lambda _r, _t, _f=None: None)
    with pytest.raises(ReviewPreparationError, match="is not the review head"):
        review_loop_prepare._validate_mounted_workspace(
            str(tmp_path), ReviewTarget(raw="feat", head_branch="feat", head_sha="sha-expected")
        )
    updated = review_loop_prepare._validate_mounted_workspace(
        str(tmp_path), ReviewTarget(raw="feat", head_branch="feat", head_sha="")
    )
    assert updated.head_sha == "sha-actual"


def test_review_loop_reexports_and_monkeypatch_forwarding(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    expected_symbols = (
        "_read_json_payload",
        "_parse_positive_int",
        "_parse_reviewers",
        "_parse_finding_row",
        "_load_resolver_findings",
        "_parse_touch_set",
        "_load_resolver_touch_set",
        "_touch_set_prompt_section",
        "_build_resolver_prompt",
        "_FORBIDDEN_GIT_FLAGS",
        "_SEVERITY_ORDER",
        "_RESOLVER_PATHSPEC",
        "CommitOptions",
        "_assert_safe_git_args",
        "_worktree_changed_paths",
        "_touch_set_commit_refusal",
        "_resolver_commit_message",
        "_reset_to_pre_resolver_head",
        "_stage_and_commit_resolution",
        "_commit_resolution",
        "_intent_row",
        "_restore_budget_config",
    )
    for name in expected_symbols:
        assert hasattr(review_loop, name), f"Missing compatibility symbol: {name}"

    events: list[str] = []

    def fake_run_cmd(args: list[str], **_kwargs: Any) -> ProcessResult:
        events.append(f"run:{args[1]}")
        if args[:2] == ["git", "status"]:
            return ProcessResult(0, " M a.py\n")
        return ProcessResult(0, "sha-new\n")

    def fake_verify(_repo: str, _iteration: int | None = None) -> tuple[bool, bool, str | None]:
        events.append("verify")
        return True, True, None

    def fake_format_plan(_repo: str, _branch: str) -> list[str]:
        events.append("format_plan")
        return []

    def fake_restore_budget(_repo: str, _intent: dict[str, Any]) -> str | None:
        events.append("restore_budget")
        return None

    monkeypatch.setattr(review_loop, "run_cmd", fake_run_cmd)
    monkeypatch.setattr(review_loop, "_verify_before_push", fake_verify)
    monkeypatch.setattr(review_loop, "format_own_plan_artifacts", fake_format_plan)
    monkeypatch.setattr(review_loop, "_restore_budget_config", fake_restore_budget)

    updated, head, lint_ok, tests_ok, err = review_loop._commit_resolution(
        str(tmp_path), "feat", 1, (_applied("F1", "important"),), CommitOptions()
    )
    assert (head, lint_ok, tests_ok, err) == ("sha-new", True, True, None)
    assert updated[0].commit_sha == "sha-new"
    assert {"restore_budget", "format_plan", "verify", "run:status", "run:add", "run:commit"}.issubset(events)


def test_commit_resolution_only_warns_on_foreign_plans_ledger_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    refusal = "plan_ledger_agent_edit: agent commit edits plans ledger rows in holon-knowledge/ledger/plans.jsonl"
    monkeypatch.setattr(review_loop_commit, "worktree_plan_ledger_refusal", lambda _r: refusal)
    logs: list[str] = []
    heads = iter(["sha1", "sha2"])

    def fake_run(args: list[str], **_kwargs: Any) -> ProcessResult:
        return ProcessResult(0, " M a.py\n") if args[:2] == ["git", "status"] else ProcessResult()

    cb = CommitCallbacks(
        run_cmd=fake_run,
        verify_before_push=lambda _r, _i: (True, True, None),
        checked=lambda _a, _r, _s: ProcessResult(0, f"{next(heads)}\n"),
        format_own_plan_artifacts=lambda _r, _b: [],
        restore_budget_config=lambda _r, _i: None,
        log_stderr=logs.append,
    )
    updated, head, lint_ok, tests_ok, err = review_loop_commit._commit_resolution(
        str(tmp_path), "b", 1, (_applied("F1", "important"),), CommitOptions(), callbacks=cb
    )
    assert (head, lint_ok, tests_ok, err) == ("sha2", True, True, None)
    assert updated[0].commit_sha == "sha2"
    assert any("warning" in line and refusal in line for line in logs)
