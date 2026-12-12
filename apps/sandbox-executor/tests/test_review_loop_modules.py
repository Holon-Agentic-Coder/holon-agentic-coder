from __future__ import annotations

import json
import subprocess
from datetime import UTC
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from sandbox_executor.entrypoint import review_loop, review_loop_commit, review_loop_prompt
from sandbox_executor.entrypoint.review_loop import ReviewPreparationError
from sandbox_executor.entrypoint.review_loop_commit import CommitCallbacks, CommitOptions
from sandbox_executor.flow import FlowContext
from sandbox_executor.flow.review import loop_finalize, loop_resolver_step
from sandbox_executor.flow.review.approval_carry_over import CarryOver, carry_over_record
from sandbox_executor.flow.review.ci_failure_routing import _routing_row
from sandbox_executor.flow.review.conflict_gate import _ConflictGateResult, _gate_record
from sandbox_executor.flow.review.loop_runtime import _build_iteration_action_record
from sandbox_executor.flow.review.loop_state import _ReviewLoopState
from sandbox_executor.flow.review.posting import PostRequest, _posting_action_record
from sandbox_executor.flow.review.records import _review_row
from sandbox_executor.flow.review.resolver import _build_disposition_action_row
from sandbox_executor.ledger.order import parse_created_at
from sandbox_executor.module_budget_guard import MODULE_BUDGET_CONFIG
from sandbox_executor.out_of_touch_set_evidence import OutOfTouchSetRequest, WidenDecision
from sandbox_executor.resolver_evidence import OPEN
from sandbox_executor.review_report import FindingDisposition, FindingRow
from sandbox_executor.review_target import ReviewTarget
from sandbox_executor.touch_set import TouchSet
from sandbox_executor.worktree_head import ReattachOutcome, ReattachStatus


def _proc(returncode: int = 0, stdout: str = "", stderr: str = "") -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(args=["git"], returncode=returncode, stdout=stdout, stderr=stderr)


def _callbacks(run: Any, log: Any = None) -> CommitCallbacks:
    return CommitCallbacks(
        run_cmd=run,
        verify_before_push=lambda _r, _i: (True, True, None),
        checked=lambda _a, _r, _s: _proc(0),
        restore_budget_config=lambda _r, _i: None,
        log_stderr=log or (lambda _m: None),
    )


def _applied(finding_id: str = "F1", severity: str = "important") -> FindingDisposition:
    return FindingDisposition(
        id=finding_id, severity=severity, path="a.py", line=1, summary="fix", disposition="applied"
    )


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
    normal = _proc(0, " M a.py\0?? b.py\0")
    assert review_loop_commit._worktree_changed_paths("/repo", callbacks=_callbacks(lambda *a, **k: normal)) == [
        "a.py",
        "b.py",
    ]
    renamed = _proc(0, "R  new.py\0old.py\0C  copy.py\0src.py\0")
    assert review_loop_commit._worktree_changed_paths("/repo", callbacks=_callbacks(lambda *a, **k: renamed)) == [
        "new.py",
        "old.py",
        "copy.py",
        "src.py",
    ]
    failed = _proc(1, "", "fatal")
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

    def fake_run(args: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append(args)
        return _proc(0)

    cb = CommitCallbacks(
        run_cmd=fake_run,
        verify_before_push=lambda _r, _i: (True, True, None),
        checked=lambda _a, _r, _s: _proc(0, "abc123\n"),
        restore_budget_config=lambda _r, _i: None,
        log_stderr=lambda _m: None,
    )
    assert review_loop_commit._reset_to_pre_resolver_head("/repo", "abc123", callbacks=cb) == "abc123"
    assert calls == []
    assert review_loop_commit._reset_to_pre_resolver_head("/repo", "def456", callbacks=cb) == "def456"
    assert calls == [["git", "reset", "--soft", "def456"]]


def test_stage_and_commit_resolution_success_and_failure() -> None:
    def run_ok(args: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        return _proc(0)

    cb_ok = CommitCallbacks(
        run_cmd=run_ok,
        verify_before_push=lambda _r, _i: (True, True, None),
        checked=lambda _a, _r, _s: _proc(0, "deadbeef\n"),
        restore_budget_config=lambda _r, _i: None,
        log_stderr=lambda _m: None,
    )
    updated, new_head, err = review_loop_commit._stage_and_commit_resolution(
        "/repo", "branch-1", 1, (_applied("F1"),), callbacks=cb_ok
    )
    assert err is None
    assert new_head == "deadbeef"
    assert updated[0].commit_sha == "deadbeef"

    def run_fail(args: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        return _proc(1, "", "hook rejected") if args[:2] == ["git", "commit"] else _proc(0)

    cb_fail = CommitCallbacks(
        run_cmd=run_fail,
        verify_before_push=lambda _r, _i: (True, True, None),
        checked=lambda _a, _r, _s: _proc(0, "deadbeef\n"),
        restore_budget_config=lambda _r, _i: None,
        log_stderr=lambda _m: None,
    )
    _, failed_head, fail_err = review_loop_commit._stage_and_commit_resolution(
        "/repo", "branch-1", 1, (_applied("F1"),), callbacks=cb_fail
    )
    assert failed_head is None
    assert fail_err is not None and "hook rejected" in fail_err


def test_commit_resolution_paths_with_injected_callbacks(tmp_path: Path) -> None:
    disps = (_applied("F1"),)
    logs: list[str] = []

    def make_cb(
        status_out: str, verify_res: tuple[bool, bool, str | None] = (True, True, None), new_head: str = "sha2"
    ) -> CommitCallbacks:
        def fake_run(args: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
            if args[:2] == ["git", "status"]:
                return _proc(0, status_out)
            return _proc(0)

        heads = iter(["sha1", new_head])
        return CommitCallbacks(
            run_cmd=fake_run,
            verify_before_push=lambda _r, _i: verify_res,
            checked=lambda _a, _r, _s: _proc(0, f"{next(heads)}\n"),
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
            str(tmp_path), {"module_budget_change": "maintainer"}, callbacks=_callbacks(lambda *a, **k: _proc(0))
        )
        is None
    )
    assert (
        review_loop_commit._restore_budget_config(str(tmp_path), {}, callbacks=_callbacks(lambda *a, **k: _proc(0, "")))
        is None
    )

    tracked_calls: list[list[str]] = []

    def run_tracked(args: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        tracked_calls.append(args)
        if args[:2] == ["git", "status"]:
            return _proc(0, f" M {MODULE_BUDGET_CONFIG}\n")
        return _proc(0)

    assert review_loop_commit._restore_budget_config(str(tmp_path), {}, callbacks=_callbacks(run_tracked)) is not None
    assert any(call[:2] == ["git", "restore"] for call in tracked_calls)

    cfg_path = tmp_path / MODULE_BUDGET_CONFIG
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    cfg_path.write_text("{}", encoding="utf-8")

    def run_untracked(args: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        if args[:2] == ["git", "status"]:
            return _proc(0, f"?? {MODULE_BUDGET_CONFIG}\n")
        if args[:2] == ["git", "cat-file"]:
            return _proc(1)
        return _proc(0)

    assert review_loop_commit._restore_budget_config(str(tmp_path), {}, callbacks=_callbacks(run_untracked)) is not None
    assert not cfg_path.exists()


def test_validate_mounted_workspace_helpers(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(review_loop, "run_cmd", lambda args, **_k: _proc(0, "abc123\n"))
    assert review_loop._resolve_mounted_head_sha(str(tmp_path)) == "abc123"

    monkeypatch.setattr(review_loop, "run_cmd", lambda args, **_k: _proc(1, "", "bad object"))
    with pytest.raises(ReviewPreparationError, match="bad object"):
        review_loop._resolve_mounted_head_sha(str(tmp_path))

    monkeypatch.setattr(review_loop, "run_cmd", lambda args, **_k: _proc(1, "", ""))
    with pytest.raises(ReviewPreparationError, match="not a valid git commit"):
        review_loop._resolve_mounted_head_sha(str(tmp_path))

    review_loop._validate_checked_out_branch(str(tmp_path), ReviewTarget(raw="x", head_branch="", head_sha=""))

    monkeypatch.setattr(review_loop, "run_cmd", lambda args, **_k: _proc(0, "feat\n"))
    review_loop._validate_checked_out_branch(str(tmp_path), ReviewTarget(raw="feat", head_branch="feat", head_sha=""))

    with pytest.raises(ReviewPreparationError, match="does not match"):
        review_loop._validate_checked_out_branch(
            str(tmp_path), ReviewTarget(raw="other", head_branch="other", head_sha="")
        )

    monkeypatch.setattr(review_loop, "run_cmd", lambda args, **_k: _proc(1, ""))
    monkeypatch.setattr(
        review_loop,
        "reattach_branch",
        lambda *_a, **_k: ReattachOutcome(ReattachStatus.REATTACHED, "reattached"),
    )
    review_loop._validate_checked_out_branch(str(tmp_path), ReviewTarget(raw="feat", head_branch="feat", head_sha=""))

    monkeypatch.setattr(
        review_loop,
        "reattach_branch",
        lambda *_a, **_k: ReattachOutcome(ReattachStatus.REFUSED, "diverged"),
    )
    with pytest.raises(ReviewPreparationError, match="detached HEAD: diverged"):
        review_loop._validate_checked_out_branch(
            str(tmp_path), ReviewTarget(raw="feat", head_branch="feat", head_sha="")
        )

    review_loop._validate_checked_out_branch(
        str(tmp_path), ReviewTarget(raw="#42", head_branch="feat", head_sha="", pr_number=42)
    )

    with pytest.raises(ReviewPreparationError, match="does not exist"):
        review_loop._validate_mounted_workspace(
            str(tmp_path / "nope"), ReviewTarget(raw="feat", head_branch="feat", head_sha="")
        )

    monkeypatch.setattr(review_loop, "_resolve_mounted_head_sha", lambda _r: "sha-actual")
    monkeypatch.setattr(review_loop, "_validate_checked_out_branch", lambda _r, _t: None)
    with pytest.raises(ReviewPreparationError, match="is not the review head"):
        review_loop._validate_mounted_workspace(
            str(tmp_path), ReviewTarget(raw="feat", head_branch="feat", head_sha="sha-expected")
        )
    updated = review_loop._validate_mounted_workspace(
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

    def fake_run_cmd(args: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        events.append(f"run:{args[1]}")
        if args[:2] == ["git", "status"]:
            return _proc(0, " M a.py\n")
        return _proc(0, "sha-new\n")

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
        str(tmp_path), "feat", 1, (_applied("F1"),), CommitOptions()
    )
    assert (head, lint_ok, tests_ok, err) == ("sha-new", True, True, None)
    assert updated[0].commit_sha == "sha-new"
    assert {"restore_budget", "format_plan", "verify", "run:status", "run:add", "run:commit"}.issubset(events)


def _assert_zulu_utc(value: Any) -> None:
    assert isinstance(value, str) and value.endswith("Z")
    instant = parse_created_at(value)
    assert instant is not None and instant.tzinfo is UTC


def test_preparation_failure_row_stamps_zulu_created_at(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    captured: list[dict[str, Any]] = []
    monkeypatch.setattr(
        review_loop, "try_append_action_record", lambda _path, record, **_kw: captured.append(record) or record
    )
    assert review_loop._record_preparation_failure(str(tmp_path), "PR#1", "prompt", "detail") is False
    assert (
        review_loop._record_preparation_failure(
            str(tmp_path), "PR#1", "prompt", "detail", ledger_file=str(tmp_path / "executions.jsonl")
        )
        is True
    )
    assert len(captured) == 1
    _assert_zulu_utc(captured[0]["created_at"])


def test_carry_over_record_stamps_zulu_created_at() -> None:
    carry = CarryOver(approved_head="a" * 40, merged_head="b" * 40, fingerprint="fp-1")
    _assert_zulu_utc(carry_over_record("PR#1", carry)["created_at"])


def test_conflict_gate_record_stamps_zulu_created_at() -> None:
    gate = _ConflictGateResult(conflicting=True, blocked_reason="the head conflicts with main")
    _assert_zulu_utc(_gate_record("PR#1", gate)["created_at"])


def test_ci_failure_routing_row_stamps_zulu_created_at(tmp_path: Path) -> None:
    context = FlowContext(repo_dir=str(tmp_path), execution_branch="I-1/P-1/E-1/_")
    last = {"head_sha": "a" * 40, "classification": "flaky", "decision": "rerun"}
    _assert_zulu_utc(_routing_row(context, last)["created_at"])


def test_posting_action_record_stamps_zulu_created_at(tmp_path: Path) -> None:
    request = PostRequest(
        repo_dir=str(tmp_path),
        review_target="PR#1",
        consensus_data={},
        proxy_env=None,
        reviewers=None,
        title="t",
        iteration=1,
    )
    record, posted = _posting_action_record(request, {"error": "boom"})
    assert posted is False
    _assert_zulu_utc(record["created_at"])


def test_review_action_row_stamps_zulu_created_at() -> None:
    row = _review_row(
        "ACT-FIND",
        "PR#1",
        1,
        "action",
        "failure",
        severity=None,
        finding_ids=None,
        labels=["review"],
        error_context=None,
    )
    _assert_zulu_utc(row["created_at"])


def test_disposition_action_row_stamps_zulu_created_at() -> None:
    disposition = FindingDisposition(id="F-1", severity="nit", path="a.py", line=None, summary="s", disposition=OPEN)
    _assert_zulu_utc(_build_disposition_action_row("PR#1", 1, disposition, "ACT-1")["created_at"])


def test_iteration_action_record_stamps_zulu_created_at() -> None:
    state = _ReviewLoopState(first_label=1, last_label=1, budget=1, iteration=1)
    record = _build_iteration_action_record(state, "PR#1", "", "ACT-1", "REV-1")
    _assert_zulu_utc(record["created_at"])


def test_loop_finalize_summary_row_stamps_zulu_created_at(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    captured: list[dict[str, Any]] = []
    monkeypatch.setattr(loop_finalize, "try_append_ledger_line", lambda _path, entry, **_kw: captured.append(entry))
    monkeypatch.setattr(loop_finalize, "append_action_event", lambda _row, **_kw: None)
    runtime = SimpleNamespace(
        context=FlowContext(repo_dir=str(tmp_path), agent="a", model="m"),
        review_target="PR#1",
        effective_dry_run=False,
        exec_file=str(tmp_path / "executions.jsonl"),
        repo_dir=str(tmp_path),
    )
    state = _ReviewLoopState(first_label=1, last_label=1, budget=1, iteration=1)
    loop_finalize._record_final_ledger_rows(runtime, state, [], None)
    assert len(captured) == 1
    _assert_zulu_utc(captured[0]["created_at"])


def test_widen_touch_set_row_stamps_zulu_created_at(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    captured: list[dict[str, Any]] = []
    monkeypatch.setattr(
        loop_resolver_step, "_append_ledger_row", lambda _ctx, _branch, _file, row, _msg: captured.append(row) or None
    )
    monkeypatch.setattr(loop_resolver_step, "_pushed_execution_head", lambda _rt, _branch: "")
    runtime = SimpleNamespace(context=FlowContext(repo_dir=str(tmp_path), execution_branch="I-1/P-1/E-1/_"))
    state = _ReviewLoopState(
        first_label=1,
        last_label=1,
        budget=1,
        iteration=1,
        resolved_target=ReviewTarget(raw="PR#1", head_branch="feature/x", head_sha="a" * 40),
    )
    request = OutOfTouchSetRequest(
        paths=("a.py",), finding_ids=("F-1",), reasons=(("a.py", "outside"),), rejected_tokens=()
    )
    decision = WidenDecision("widen", ("a.py",), "inside intent scope")
    facts = loop_resolver_step._PlanCorrectionFacts(rows=[{"plan_id": "P-1", "touch_set": []}], effective=None)
    assert loop_resolver_step._widen_touch_set(runtime, state, request, decision, facts) is not None
    assert len(captured) == 1
    _assert_zulu_utc(captured[0]["created_at"])
