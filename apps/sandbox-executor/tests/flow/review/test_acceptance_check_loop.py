from __future__ import annotations

import json
import subprocess
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor.acceptance_contract import ACCEPTANCE_RECORD_KEY, unmet_in_record

from tests.flow.review.test_acceptance_check import (
    CRITERIA,
    LoopSetup,
    RecordingResolver,
    ScriptedCheck,
    _issue_body,
    _issue_cli,
    failed_reply,
    raising_reply,
    run_loop,
    verdicts_reply,
)
from tests.review_fakes import FakeEnsemble, objecting_reviewer, with_clean_peers
from tests.review_loop_stubs import EXEC_TARGET, _LoopStubs
from tests.test_review_loop import _real_git

pytestmark = pytest.mark.usefixtures("sandboxed_clean_reviewers")


def test_all_met_on_the_first_check_records_consensus_and_the_record(tmp_path):
    check = ScriptedCheck(verdicts_reply())

    res, _ctx = run_loop(tmp_path, check)

    assert res["consensus"]["approved"] is True
    record = res["consensus"][ACCEPTANCE_RECORD_KEY]
    assert record["head_sha"] == check.calls[0]["head_sha"]
    assert record["criteria"] == list(CRITERIA)
    assert [v["verdict"] for v in record["verdicts"]] == ["met", "met", "met"]
    assert len(check.calls) == 1


def test_unmet_criteria_reach_the_resolver_and_a_later_met_check_clears_them(tmp_path):
    check = ScriptedCheck(verdicts_reply(CRITERIA[1], CRITERIA[2]), verdicts_reply())
    resolver = RecordingResolver(pushed_heads=["fixed-head-1"])

    res, ctx = run_loop(tmp_path, check, LoopSetup(resolver=resolver))

    acceptance_rows = [row for row in resolver.findings[0] if row.id.startswith("ACC-")]
    assert [row.severity for row in acceptance_rows] == ["important", "important"]
    assert [row.summary for row in acceptance_rows] == [f"Acceptance criterion unmet: {c}" for c in CRITERIA[1:]]
    assert all("diff shows" in row.recommendation and row.path == "" for row in acceptance_rows)
    assert "Acceptance check: 2 acceptance criteria unmet" in "\n".join(ctx.logs)
    assert [call["head_sha"] for call in check.calls][1] == "fixed-head-1"
    assert res["consensus"]["approved"] is True
    assert res["consensus"][ACCEPTANCE_RECORD_KEY]["head_sha"] == "fixed-head-1"


def test_a_rejected_acceptance_finding_stays_unmet_without_a_new_check(tmp_path):
    check = ScriptedCheck(verdicts_reply(CRITERIA[0]))
    resolver = RecordingResolver(disposition="rejected")

    res, _ctx = run_loop(tmp_path, check, LoopSetup(resolver=resolver, max_iterations=2))

    assert len(check.calls) == 1
    assert len(resolver.findings) == 2
    assert all(any(row.id.startswith("ACC-") for row in batch) for batch in resolver.findings)
    assert res["consensus"]["approved"] is False


def test_unmet_at_the_iteration_cap_names_each_criterion_in_the_halt_reasons(tmp_path):
    from tests.review_loop_stubs import ledger_rows

    check = ScriptedCheck(verdicts_reply(CRITERIA[0], CRITERIA[2]))

    res, _ctx = run_loop(tmp_path, check, LoopSetup(max_iterations=1))

    assert res["consensus"]["approved"] is False
    assert res["approved"] is False
    summary = ledger_rows(tmp_path, entry_type="summary")[0]["summary"]
    assert f"Acceptance criterion unmet: {CRITERIA[0]}" in summary
    assert f"Acceptance criterion unmet: {CRITERIA[2]}" in summary
    assert CRITERIA[1] not in summary


@pytest.mark.parametrize(
    ("ci", "approved"),
    [
        ({"all_passed": True, "total": 1, "passed": 1, "source": "github_cli"}, True),
        ({"all_passed": True, "source": "local_tests"}, False),
    ],
    ids=["green_ci_of_the_head", "no_ci_result_for_the_head"],
)
def test_the_loop_decides_a_ci_only_criterion_from_a_measured_ci_result(tmp_path, ci, approved):
    check = ScriptedCheck(verdicts_reply())
    setup = LoopSetup(body="## Acceptance\n- [ ] CI checks pass\n", max_iterations=1, stubs=_LoopStubs(ci=ci))

    res, _ctx = run_loop(tmp_path, check, setup)

    assert res["consensus"]["approved"] is approved
    assert ("acceptance_failure" in res["consensus"]) is False


def test_green_ci_overrules_a_raw_unmet_verdict_on_a_ci_only_criterion_in_the_stored_unmet_list(tmp_path):
    green = {"all_passed": True, "total": 1, "passed": 1, "source": "github_cli"}
    setup = LoopSetup(body="## Acceptance\n- [ ] CI checks pass\n", max_iterations=1, stubs=_LoopStubs(ci=green))

    res, _ctx = run_loop(tmp_path, ScriptedCheck(verdicts_reply("CI checks pass")), setup)

    record = res["consensus"][ACCEPTANCE_RECORD_KEY]
    assert res["consensus"]["approved"] is True
    assert [entry["verdict"] for entry in record["verdicts"]] == ["unmet"]
    assert unmet_in_record(record) == []


@pytest.mark.parametrize(
    ("reply", "cause"),
    [(failed_reply, "the judge wrote no reply"), (raising_reply, "OSError: the transport file vanished")],
)
def test_a_failed_check_halts_without_consensus_or_resolver(tmp_path, reply, cause):
    resolver = RecordingResolver()

    res, ctx = run_loop(tmp_path, ScriptedCheck(reply), LoopSetup(resolver=resolver))

    assert res["consensus"]["approved"] is False
    assert resolver.findings == []
    assert res["consensus"]["acceptance_failure"] == cause
    assert f"Halting review loop without consensus: acceptance check failed: {cause}" in "\n".join(ctx.logs)
    assert cause in res["error"]


def test_a_check_reply_for_another_head_fails_closed(tmp_path):
    check = ScriptedCheck(lambda _head, criteria: verdicts_reply()("some-other-head", criteria))

    res, _ctx = run_loop(tmp_path, check)

    assert res["consensus"]["approved"] is False
    assert "some-other-head" in res["consensus"]["acceptance_failure"]


def test_an_unreadable_issue_fails_closed(tmp_path):
    check = ScriptedCheck(verdicts_reply())
    setup = LoopSetup(cli=lambda args, _cwd: subprocess.CompletedProcess(args, 1, "", "HTTP 502"))

    res, _ctx = run_loop(tmp_path, check, setup)

    assert check.calls == []
    assert res["consensus"]["approved"] is False
    assert "linked issue #42 could not be read" in res["consensus"]["acceptance_failure"]


def test_the_check_runs_only_after_an_approved_verdict(tmp_path):
    passes = {"count": 0}

    def objects_first(_size: int):
        passes["count"] += 1
        return with_clean_peers([objecting_reviewer(1)] if passes["count"] == 1 else [])

    ensemble = FakeEnsemble(objects_first)
    check = ScriptedCheck(verdicts_reply(), ensemble=ensemble)

    res, _ctx = run_loop(
        tmp_path, check, LoopSetup(ensemble=ensemble, resolver=RecordingResolver(pushed_heads=["fix-1"]))
    )

    assert [call["ensemble_passes"] for call in check.calls] == [2]
    assert res["consensus"]["approved"] is True


def test_the_check_is_not_called_while_ci_is_pending(tmp_path):
    pending = {"all_passed": False, "passed": 0, "failed": 0, "pending": 1, "total": 1, "source": "github_cli"}
    check = ScriptedCheck(verdicts_reply())

    res, _ctx = run_loop(tmp_path, check, LoopSetup(stubs=_LoopStubs(ci=pending), max_iterations=1))

    assert check.calls == []
    assert res["consensus"]["approved"] is False
    assert res["consensus"]["status"] == "pending_ci"


def test_no_linked_issue_never_calls_the_check_and_keeps_todays_result(tmp_path):
    check = ScriptedCheck(verdicts_reply(CRITERIA[0]))

    res, _ctx = run_loop(tmp_path, check, closing_issue=None)

    assert check.calls == []
    assert res["consensus"]["approved"] is True
    assert ACCEPTANCE_RECORD_KEY not in res["consensus"]


def test_a_dry_run_never_calls_the_check(tmp_path):
    check = ScriptedCheck(verdicts_reply(CRITERIA[0]))

    res, _ctx = run_loop(tmp_path, check, LoopSetup(max_iterations=1), dry_run=True)

    assert check.calls == []
    assert ACCEPTANCE_RECORD_KEY not in res["consensus"]


def test_an_issue_without_asked_criteria_records_an_empty_record_without_dispatch(tmp_path):
    check = ScriptedCheck(verdicts_reply())

    res, _ctx = run_loop(tmp_path, check, LoopSetup(body="No checklist here."))

    assert check.calls == []
    assert res["consensus"]["approved"] is True
    assert res["consensus"][ACCEPTANCE_RECORD_KEY]["criteria"] == []


def test_left_out_and_slice_annotated_criteria_are_not_asked(tmp_path):
    body = _issue_body([*CRITERIA[:2], "A criterion for a sibling slice (slice: child 3)", "An unrelated wish"])
    check = ScriptedCheck(verdicts_reply(CRITERIA[0]))
    resolver = RecordingResolver(pushed_heads=["fix-1"])
    check.replies.append(verdicts_reply())

    run_loop(
        tmp_path,
        check,
        LoopSetup(body=body, resolver=resolver),
        intent_data={"acceptance_criteria": list(CRITERIA[:2])},
    )

    assert check.calls[0]["criteria"] == list(CRITERIA[:2])
    summaries = [row.summary for batch in resolver.findings for row in batch]
    assert summaries == [f"Acceptance criterion unmet: {CRITERIA[0]}"]


def _commit(repo: Any, path: str, text: str) -> str:
    target = repo / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8")
    _real_git(repo, "add", path)
    _real_git(repo, "-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-q", "-m", path)
    return _real_git(repo, "rev-parse", "HEAD")


def _record_at(head_sha: str, *unmet: str) -> dict[str, Any]:
    reply = verdicts_reply(*unmet)(head_sha, CRITERIA)
    return {"head_sha": head_sha, "criteria": list(CRITERIA), "verdicts": reply["verdicts"]}


def run_loop_at_head(tmp_path, monkeypatch, check: ScriptedCheck, head_sha: str, consensus: dict[str, Any]):
    from sandbox_executor.flow.review import loop_iteration
    from sandbox_executor.review_target import ReviewTarget

    reviewed = ReviewTarget(raw=EXEC_TARGET, head_branch=EXEC_TARGET, head_sha=head_sha)
    monkeypatch.setattr(loop_iteration, "_resolve_reviewed_target", lambda *_a, **_k: (reviewed, None))
    return run_loop(tmp_path, check, LoopSetup(max_iterations=1, checkpoint=consensus))


def test_a_checkpointed_covering_record_is_reused_without_dispatch(tmp_path, monkeypatch):
    check = ScriptedCheck(verdicts_reply())

    res, _ctx = run_loop_at_head(
        tmp_path, monkeypatch, check, "resumed-head", {ACCEPTANCE_RECORD_KEY: _record_at("resumed-head")}
    )

    assert check.calls == []
    assert res["consensus"]["approved"] is True
    assert res["consensus"][ACCEPTANCE_RECORD_KEY]["head_sha"] == "resumed-head"


def test_a_checkpoint_without_the_record_runs_the_check(tmp_path, monkeypatch):
    check = ScriptedCheck(verdicts_reply())

    res, _ctx = run_loop_at_head(tmp_path, monkeypatch, check, "resumed-head", {"approved": False})

    assert [call["head_sha"] for call in check.calls] == ["resumed-head"]
    assert res["consensus"]["approved"] is True


def test_a_ledger_only_commit_reuses_the_record_and_a_code_commit_checks_again(tmp_path, monkeypatch):
    _real_git(tmp_path, "init", "-q", "-b", "main")
    _commit(tmp_path, "README.md", "base\n")
    _real_git(tmp_path, "checkout", "-q", "-b", "feature-x")
    checked = _commit(tmp_path, "src/app.py", "print('meets the criteria')\n")
    ledger_only = _commit(tmp_path, "executions/E-1.md", "# Execution\n")
    code_change = _commit(tmp_path, "src/app.py", "print('changed after the check')\n")
    consensus = {ACCEPTANCE_RECORD_KEY: _record_at(checked)}

    reuse_check = ScriptedCheck(verdicts_reply())
    reused, _ctx = run_loop_at_head(tmp_path, monkeypatch, reuse_check, ledger_only, consensus)
    fresh_check = ScriptedCheck(verdicts_reply())
    rechecked, _ctx = run_loop_at_head(tmp_path, monkeypatch, fresh_check, code_change, consensus)

    assert reuse_check.calls == []
    assert reused["consensus"][ACCEPTANCE_RECORD_KEY]["head_sha"] == checked
    assert reused["consensus"][ACCEPTANCE_RECORD_KEY]["covers_head_sha"] == ledger_only
    assert [call["head_sha"] for call in fresh_check.calls] == [code_change]
    assert rechecked["consensus"][ACCEPTANCE_RECORD_KEY]["head_sha"] == code_change


def test_a_mechanical_target_merge_keeps_the_fingerprint_and_reuses_the_record(tmp_path, monkeypatch):
    _real_git(tmp_path, "init", "-q", "-b", "main")
    _commit(tmp_path, "README.txt", "base\n")
    _real_git(tmp_path, "checkout", "-q", "-b", "feature-x")
    checked = _commit(tmp_path, "src/app.py", "print('meets the criteria')\n")
    _real_git(tmp_path, "checkout", "-q", "main")
    target_moved = _commit(tmp_path, "src/other.py", "print('landed on main')\n")
    _real_git(tmp_path, "update-ref", "refs/remotes/origin/main", target_moved)
    _real_git(tmp_path, "checkout", "-q", "feature-x")
    _real_git(tmp_path, "-c", "user.name=t", "-c", "user.email=t@example.com", "merge", "-q", "--no-edit", "main")
    merged = _real_git(tmp_path, "rev-parse", "HEAD")
    check = ScriptedCheck(verdicts_reply())

    reused, _ctx = run_loop_at_head(tmp_path, monkeypatch, check, merged, {ACCEPTANCE_RECORD_KEY: _record_at(checked)})

    assert check.calls == []
    assert reused["consensus"][ACCEPTANCE_RECORD_KEY]["covers_head_sha"] == merged


def test_a_merge_of_main_checks_again_when_the_pull_request_base_is_release(tmp_path, monkeypatch):
    repo, checked = _release_based_execution_branch(tmp_path)
    _real_git(repo, "checkout", "-q", "main")
    _commit(repo, "src/landed.py", "print('landed on main')\n")
    _real_git(repo, "checkout", "-q", EXEC_TARGET)
    _real_git(repo, "-c", "user.name=t", "-c", "user.email=t@example.com", "merge", "-q", "--no-edit", "main")
    _real_git(repo, "push", "-q", "origin", "--all")
    merged = _real_git(repo, "rev-parse", "HEAD")
    criteria = ["Update `src/app.py`"]
    verdicts = verdicts_reply()(checked, criteria)["verdicts"]
    record = {"head_sha": checked, "criteria": criteria, "verdicts": verdicts}

    res, check, _resolver = run_loop_with_the_real_branch_resolution(
        repo, monkeypatch, criteria, RELEASE_BASE_VIEW, {ACCEPTANCE_RECORD_KEY: record, "base_branch": "main"}
    )

    assert [call["head_sha"] for call in check.calls] == [merged]
    assert res["consensus"]["approved"] is True
    assert res["consensus"]["base_branch"] == "release"
    assert res["consensus"][ACCEPTANCE_RECORD_KEY]["head_sha"] == merged


def _release_based_execution_branch(tmp_path: Path) -> tuple[Path, str]:
    repo, origin = tmp_path / "repo", tmp_path / "origin.git"
    repo.mkdir()
    _real_git(tmp_path, "init", "-q", "--bare", "-b", "main", str(origin))
    _real_git(repo, "init", "-q", "-b", "main")
    _real_git(repo, "remote", "add", "origin", str(origin))
    _commit(repo, "README.md", "base\n")
    _real_git(repo, "checkout", "-q", "-b", "release")
    _commit(repo, "src/released.py", "print('already on the release branch')\n")
    _real_git(repo, "checkout", "-q", "-b", EXEC_TARGET)
    head = _commit(repo, "src/app.py", "print('the change')\n")
    _real_git(repo, "push", "-q", "origin", "--all")
    return repo, head


def _pull_request_base_cli(criteria: Sequence[str], view: subprocess.CompletedProcess[str]) -> Any:
    issue_cli = _issue_cli(_issue_body(criteria))

    def run(args: list[str], cwd: str) -> subprocess.CompletedProcess[str]:
        return view if args == ["pr", "view", "1", "--json", "baseRefName"] else issue_cli(args, cwd)

    return run


def run_loop_with_the_real_branch_resolution(
    repo: Path,
    monkeypatch: pytest.MonkeyPatch,
    criteria: Sequence[str],
    view: subprocess.CompletedProcess[str],
    checkpoint: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], ScriptedCheck, RecordingResolver]:
    from sandbox_executor.flow.review import ensemble, loop_iteration

    monkeypatch.setattr(loop_iteration, "_resolve_reviewed_target", ensemble._resolve_reviewed_target)
    check, resolver = ScriptedCheck(verdicts_reply()), RecordingResolver()
    cli = _pull_request_base_cli(criteria, view)
    setup = LoopSetup(cli=cli, resolver=resolver, max_iterations=1, auto_pr=True, checkpoint=checkpoint)
    res, _ctx = run_loop(repo, check, setup)
    return res, check, resolver


RELEASE_BASE_VIEW = subprocess.CompletedProcess([], 0, json.dumps({"baseRefName": "release"}), "")


def test_a_path_only_the_pull_request_base_holds_is_unmet_in_the_loop(tmp_path, monkeypatch):
    repo, _head = _release_based_execution_branch(tmp_path)
    criteria = ["Update `src/app.py`", "Update `src/released.py`"]

    res, check, resolver = run_loop_with_the_real_branch_resolution(repo, monkeypatch, criteria, RELEASE_BASE_VIEW)

    assert res["consensus"]["approved"] is False
    assert [call["base_branch"] for call in check.calls] == ["release"]
    assert [row.summary for row in resolver.findings[0]] == [f"Acceptance criterion unmet: {criteria[1]}"]


def test_the_consensus_records_the_base_of_the_pull_request(tmp_path, monkeypatch):
    from sandbox_executor.flow.review.approval_fingerprint import approval_fingerprint_of

    repo, head = _release_based_execution_branch(tmp_path)

    res, _check, _resolver = run_loop_with_the_real_branch_resolution(
        repo, monkeypatch, ["Update `src/app.py`"], RELEASE_BASE_VIEW
    )

    assert res["consensus"]["approved"] is True
    assert res["consensus"]["base_branch"] == "release"
    against_main = approval_fingerprint_of(str(repo), head, "main")
    against_release = approval_fingerprint_of(str(repo), head, "release")
    assert res["consensus"]["approval_fingerprint"] == against_release != against_main


@pytest.mark.parametrize(
    ("view", "cause"),
    [
        (subprocess.CompletedProcess([], 1, "", "HTTP 502"), "the base branch of pull request #1 could not be read"),
        (
            subprocess.CompletedProcess([], 0, json.dumps({"baseRefName": "gone"}), ""),
            "base branch 'gone' could not be fetched from origin",
        ),
    ],
    ids=["unreadable_pull_request", "missing_branch"],
)
def test_a_pull_request_base_that_cannot_be_used_fails_the_check(tmp_path, monkeypatch, view, cause):
    repo, _head = _release_based_execution_branch(tmp_path)

    res, check, _resolver = run_loop_with_the_real_branch_resolution(repo, monkeypatch, ["Update `src/app.py`"], view)

    assert check.calls == []
    assert res["consensus"]["approved"] is False
    assert cause in res["consensus"]["acceptance_failure"]


def _attesting_issue_cli(merged_state: str | None) -> Any:
    body = _issue_body(CRITERIA).replace(f"- [ ] {CRITERIA[0]}", f"- [x] {CRITERIA[0]}")
    comments = [{"body": f"- met: {CRITERIA[0]}\n\n<!-- holon-acceptance-sync:pr-40 -->"}]

    def run(args: list[str], _cwd: str) -> subprocess.CompletedProcess[str]:
        if args[:3] == ["pr", "view", "40"]:
            state = {"state": merged_state} if merged_state else {}
            return subprocess.CompletedProcess(args, 0 if merged_state else 1, json.dumps(state), "")
        assert args[:2] == ["issue", "view"]
        return subprocess.CompletedProcess(args, 0, json.dumps({"body": body, "comments": comments}), "")

    return run


@pytest.mark.parametrize(("merged_state", "asked"), [("MERGED", CRITERIA[1:]), ("OPEN", CRITERIA), (None, CRITERIA)])
def test_a_ticked_box_an_earlier_merged_pull_request_attests_is_not_asked(tmp_path, merged_state, asked):
    check = ScriptedCheck(verdicts_reply())

    res, _ctx = run_loop(tmp_path, check, LoopSetup(cli=_attesting_issue_cli(merged_state)))

    assert check.calls[0]["criteria"] == list(asked)
    assert res["consensus"]["approved"] is True
    assert res["consensus"][ACCEPTANCE_RECORD_KEY]["criteria"] == list(asked)


def test_stale_unmet_acceptance_findings_are_dropped_when_a_new_head_is_pushed(tmp_path):
    passes = {"count": 0}

    def objects_on_second_head(_size: int):
        passes["count"] += 1
        return with_clean_peers([objecting_reviewer(2)] if passes["count"] == 2 else [])

    ensemble = FakeEnsemble(objects_on_second_head)
    check = ScriptedCheck(verdicts_reply(CRITERIA[0]), verdicts_reply(), ensemble=ensemble)
    resolver = RecordingResolver(pushed_heads=["fixed-head-1", "fixed-head-2"])

    res, _ctx = run_loop(tmp_path, check, LoopSetup(ensemble=ensemble, resolver=resolver, max_iterations=4))

    assert len(resolver.findings) == 2
    assert any(row.id.startswith("ACC-") for row in resolver.findings[0])
    assert not any(row.id.startswith("ACC-") for row in resolver.findings[1])
    assert [call["head_sha"] for call in check.calls][1] == "fixed-head-2"
    assert res["consensus"]["approved"] is True


@pytest.mark.parametrize(
    ("body_lines", "reply"),
    [
        (
            ["Feature works"],
            lambda head, criteria: {
                "status": "ok",
                "head_sha": head,
                "verdicts": [{"criterion": c, "verdict": "met", "reason": "ok", "evidence": []} for c in criteria],
            },
        ),
        (
            ["Feature works"],
            lambda head, criteria: {
                "status": "ok",
                "head_sha": head,
                "verdicts": [
                    {
                        "criterion": c,
                        "verdict": "met",
                        "reason": "ok",
                        "evidence": ["tests/test_nothing.py::test_nothing"],
                    }
                    for c in criteria
                ],
            },
        ),
        (
            ["Add `src/missing.py` with the parser"],
            lambda head, criteria: {
                "status": "ok",
                "head_sha": head,
                "verdicts": [
                    {"criterion": c, "verdict": "met", "reason": "ok", "evidence": ["src/app.py"]} for c in criteria
                ],
            },
        ),
        (
            [
                "An interrupted re-run is never recorded as passed by CI",
                "The card is marked Done only after its tests pass",
                "On macOS a two hour sleep is recorded with its true length and the tests pass",
            ],
            lambda head, criteria: {
                "status": "ok",
                "head_sha": head,
                "verdicts": [
                    {"criterion": c, "verdict": "not shown by a diff", "reason": "runtime", "evidence": []}
                    for c in criteria
                ],
            },
        ),
    ],
)
def test_loop_routes_gate_rule_violations_to_resolver_and_records_no_consensus(tmp_path, body_lines, reply):
    resolver = RecordingResolver()
    check = ScriptedCheck(reply)

    res, _ctx = run_loop(
        tmp_path,
        check,
        LoopSetup(body=_issue_body(body_lines), resolver=resolver, max_iterations=1),
    )

    assert res["consensus"]["approved"] is False
    assert res["approved"] is False
    assert resolver.findings
    summaries = [row.summary for row in resolver.findings[0] if row.id.startswith("ACC-")]
    assert summaries == [f"Acceptance criterion unmet: {line}" for line in body_lines]
    assert [criterion for criterion, _ in unmet_in_record(res["consensus"][ACCEPTANCE_RECORD_KEY])] == body_lines


@pytest.mark.parametrize("reporting_pr", ["77", "40"], ids=["own_report", "report_of_another_pull_request"])
def test_loop_enforces_untick_hold_from_issue_comments(tmp_path, monkeypatch, reporting_pr):
    from sandbox_executor.flow.criterion_evidence import resolution_marker
    from sandbox_executor.flow.review import loop_iteration
    from sandbox_executor.review_target import ReviewTarget

    marker = resolution_marker(reporting_pr)
    comments = [{"body": f"- met: Feature works (evidence: src/app.py)\n\n{marker}"}]

    def cli(args: list[str], _cwd: str) -> subprocess.CompletedProcess[str]:
        assert args[:2] == ["issue", "view"]
        return subprocess.CompletedProcess(
            args, 0, json.dumps({"body": _issue_body(["Feature works"]), "comments": comments}), ""
        )

    reviewed = ReviewTarget(
        raw=EXEC_TARGET, head_branch=EXEC_TARGET, head_sha="head-77", pr_number=77, base_branch="main"
    )
    monkeypatch.setattr(loop_iteration, "_resolve_reviewed_target", lambda *_a, **_k: (reviewed, None))
    resolver = RecordingResolver()
    check = ScriptedCheck(verdicts_reply())

    res, _ctx = run_loop(tmp_path, check, LoopSetup(cli=cli, resolver=resolver, max_iterations=1))

    assert res["consensus"]["approved"] is False
    assert any(
        "unticked after an earlier met report" in row.recommendation
        for row in resolver.findings[0]
        if row.id.startswith("ACC-")
    )
