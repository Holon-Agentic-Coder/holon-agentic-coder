from __future__ import annotations

import json
import subprocess
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any

import pytest
from sandbox_executor.acceptance_contract import ACCEPTANCE_RECORD_KEY

from tests.review_fakes import FakeEnsemble, objecting_reviewer, with_clean_peers
from tests.review_loop_stubs import EXEC_TARGET, _ensemble_ctx, _LoopStubs

pytestmark = pytest.mark.usefixtures("sandboxed_clean_reviewers")

CRITERIA = (
    "The loop records the acceptance verdict",
    "Unmet criteria reach the resolver as findings",
    "A failed check halts the flow",
)
ISSUE_NUMBER = "#42"

Reply = Callable[[str, Sequence[str]], dict[str, Any]]


def _issue_body(lines: Sequence[str] = CRITERIA) -> str:
    return "## Acceptance\n\n" + "\n".join(f"- [ ] {line}" for line in lines)


def _issue_cli(body: str) -> Callable[[list[str], str], subprocess.CompletedProcess[str]]:
    def run(args: list[str], _cwd: str) -> subprocess.CompletedProcess[str]:
        assert args[:2] == ["issue", "view"]
        return subprocess.CompletedProcess(args, 0, json.dumps({"body": body, "comments": []}), "")

    return run


def verdicts_reply(*unmet: str) -> Reply:
    def reply(head_sha: str, criteria: Sequence[str]) -> dict[str, Any]:
        verdicts = [
            {"criterion": text, "verdict": "unmet" if text in unmet else "met", "reason": f"diff shows {text[:12]}"}
            for text in criteria
        ]
        return {"status": "ok", "head_sha": head_sha, "verdicts": verdicts}

    return reply


def raising_reply(head_sha: str, criteria: Sequence[str]) -> dict[str, Any]:
    raise OSError("the transport file vanished")


def failed_reply(head_sha: str, criteria: Sequence[str]) -> dict[str, Any]:
    return {"status": "failed", "cause": "the judge wrote no reply"}


class ScriptedCheck:
    def __init__(self, *replies: Reply, ensemble: FakeEnsemble | None = None) -> None:
        self.replies = list(replies)
        self.ensemble = ensemble
        self.calls: list[dict[str, Any]] = []

    def __call__(self, context: Any, target: Any, criteria: list[str], target_branch: str) -> dict[str, Any]:
        passes = len(self.ensemble.calls) if self.ensemble is not None else None
        self.calls.append({"head_sha": target.head_sha, "criteria": list(criteria), "ensemble_passes": passes})
        reply = self.replies.pop(0) if len(self.replies) > 1 else self.replies[0]
        return reply(target.head_sha, criteria)


class RecordingResolver:
    def __init__(self, disposition: str = "applied", pushed_heads: Sequence[str] = ()) -> None:
        self.disposition = disposition
        self.pushed_heads = list(pushed_heads)
        self.findings: list[list[Any]] = []

    def __call__(self, target, iteration, findings, action_ids, rejected_findings) -> dict[str, Any]:
        self.findings.append(list(findings))
        dispositions = [
            {
                "id": f.id,
                "severity": f.severity,
                "path": f.path,
                "line": f.line,
                "summary": f.summary,
                "disposition": self.disposition,
                "rejection_reason": "the diff already meets it" if self.disposition == "rejected" else None,
                "evidence": "tests/test_app.py::test_ok passed",
            }
            for f in findings
        ]
        if self.pushed_heads:
            return {"dispositions": dispositions, "head_sha": self.pushed_heads.pop(0), "pushed": True}
        return {"dispositions": dispositions, "pushed": False}


class AdvancingClock:
    def __init__(self) -> None:
        self.now = 0.0

    def clock(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds


@dataclass
class LoopSetup:
    ensemble: FakeEnsemble | None = None
    resolver: RecordingResolver | None = None
    body: str | None = None
    cli: Callable[[list[str], str], subprocess.CompletedProcess[str]] | None = None
    max_iterations: int = 3
    stubs: _LoopStubs | None = None
    checkpoint: dict[str, Any] | None = None


def run_loop(
    tmp_path, check: ScriptedCheck | None, setup: LoopSetup | None = None, **ctx_kwargs: Any
) -> tuple[dict[str, Any], Any]:
    from sandbox_executor.flow import run_review_loop

    setup = setup or LoopSetup()
    ctx_kwargs.setdefault("closing_issue", ISSUE_NUMBER)
    ctx = _ensemble_ctx(tmp_path, **ctx_kwargs)
    if setup.checkpoint is not None:
        _checkpointed_review(ctx, setup.checkpoint)
    stubs = setup.stubs or _LoopStubs()
    stubs.github.available = True
    stubs.github.cli = setup.cli or _issue_cli(_issue_body() if setup.body is None else setup.body)
    timing = AdvancingClock()
    with stubs:
        res = run_review_loop(
            ctx,
            target=EXEC_TARGET,
            max_iterations=setup.max_iterations,
            ensemble_size=3,
            auto_pr=False,
            run_ensemble_fn=setup.ensemble or FakeEnsemble(lambda _size: with_clean_peers([])),
            run_resolver_fn=setup.resolver or RecordingResolver(),
            run_acceptance_check_fn=check,
            clock=timing.clock,
            sleep=timing.sleep,
            ci_wait_budget=30.0,
        )
    return res, ctx


def logged(ctx: Any) -> str:
    return "\n".join(str(line) for line in ctx.logs)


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
    assert "Acceptance check: 2 acceptance criteria unmet" in logged(ctx)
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
    ("reply", "cause"),
    [(failed_reply, "the judge wrote no reply"), (raising_reply, "OSError: the transport file vanished")],
)
def test_a_failed_check_halts_without_consensus_or_resolver(tmp_path, reply, cause):
    resolver = RecordingResolver()

    res, ctx = run_loop(tmp_path, ScriptedCheck(reply), LoopSetup(resolver=resolver))

    assert res["consensus"]["approved"] is False
    assert resolver.findings == []
    assert res["consensus"]["acceptance_failure"] == cause
    assert f"Halting review loop without consensus: acceptance check failed: {cause}" in logged(ctx)
    assert cause in res["error"]


def test_a_check_reply_for_another_head_fails_closed(tmp_path):
    def stale_head(head_sha: str, criteria: Sequence[str]) -> dict[str, Any]:
        return verdicts_reply()("some-other-head", criteria)

    res, _ctx = run_loop(tmp_path, ScriptedCheck(stale_head))

    assert res["consensus"]["approved"] is False
    assert "some-other-head" in res["consensus"]["acceptance_failure"]


def test_an_unreadable_issue_fails_closed(tmp_path):
    def broken_cli(args: list[str], _cwd: str) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(args, 1, "", "HTTP 502")

    check = ScriptedCheck(verdicts_reply())

    res, _ctx = run_loop(tmp_path, check, LoopSetup(cli=broken_cli))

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


def _git(repo: Any, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=repo, capture_output=True, text=True, check=True).stdout.strip()


def _commit(repo: Any, path: str, text: str) -> str:
    target = repo / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8")
    _git(repo, "add", path)
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-q", "-m", path)
    return _git(repo, "rev-parse", "HEAD")


def _checkpointed_review(ctx: Any, consensus: dict[str, Any]) -> None:
    from sandbox_executor.flow import FlowStage, StageResult, StageStatus

    ctx.stage_results["review"] = StageResult(
        stage=FlowStage.REVIEW, status=StageStatus.FAILED, payload={"consensus": consensus}
    )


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
    _git(tmp_path, "init", "-q", "-b", "feature-x")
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
