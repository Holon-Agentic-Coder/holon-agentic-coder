from __future__ import annotations

import json
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor.cli.commands._flow_amend_record import amendment_row, record_amendment_row
from sandbox_executor.flow import FlowContext, in_flight, run_review_loop
from sandbox_executor.flow.in_flight import InFlightFlow
from sandbox_executor.flow.review import loop_resolver_step
from sandbox_executor.flow.review.out_of_touch_set_rounds import _MAX_WIDENINGS_PER_ITERATION
from sandbox_executor.flow.review.scope_gate import scope_gate_blockers
from sandbox_executor.flow.stages.touch_set_guard import _advisory_touch_set, _resolve_effective_touch_set
from sandbox_executor.flow.trusted_widenings import _read_plan_record
from sandbox_executor.out_of_touch_set_evidence import (
    CONTRADICTING_TEST_PROOF_FILE,
    CONTRADICTING_TEST_PROOF_VERSION,
    CONTRADICTING_TEST_REASON,
    CORRECTION_RECORDED_BY,
)
from sandbox_executor.review_target import ReviewTarget

from tests.flow.helpers import _REAL_RESOLVE_REVIEWED_TARGET, _git
from tests.review_fakes import FakeEnsemble, objecting_reviewer, with_clean_peers
from tests.review_flow_repo import append_row, flow_worktree_copy, plan_rows_on_origin
from tests.review_loop_stubs import EXEC_TARGET, _ensemble_ctx, _LoopStubs

PLANS = "holon-knowledge/ledger/plans.jsonl"
PLAN_BRANCH = "I-100-intent/P-200-plan/_"
INTENT_BRANCH = "I-100-intent/_"
PLAN_ROW = {
    "plan_id": "P-200-plan",
    "intent_branch": "I-100-intent",
    "plan_branch": "I-100-intent/P-200-plan/_",
    "ledger_revision": 1,
    "touch_set": [{"path": "src/app.py"}],
}
NEEDS_TEST_FILE = "requires out-of-touch-set edit: `tests/test_app.py:12`, tests/test_app.py"
GUIDE = "docs/guide.md"
NEEDS_GUIDE = f"requires out-of-touch-set edit: {GUIDE}"
IN_SCOPE = ["src/app.py", "tests/test_app.py (new)"]
Resolver = Callable[..., dict[str, Any]]


@dataclass(frozen=True)
class _PushThenAsk:
    evidence: str


@dataclass(frozen=True)
class _ProveThenAsk:
    evidence: str
    files: tuple[str, ...]


ScriptedPass = str | _PushThenAsk | _ProveThenAsk | None


def _seed_plan_rows(work: Path, rows: list[dict[str, Any]]) -> None:
    (work / PLANS).write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
    _git(work, "add", PLANS)
    _git(work, "commit", "-q", "-m", "plan rows")
    _git(work, "push", "-q", "origin", f"HEAD:refs/heads/{EXEC_TARGET}")
    _git(work, "fetch", "-q", "origin")


def _disposition(finding: Any, disposition: str, evidence: str | None = None) -> dict[str, Any]:
    return {
        "id": finding.id,
        "severity": finding.severity,
        "path": finding.path,
        "line": finding.line,
        "summary": finding.summary,
        "disposition": disposition,
        "evidence": evidence,
    }


class _ScriptedResolver:
    def __init__(self, ctx_box: list[FlowContext], work: Path, evidences: Sequence[ScriptedPass]) -> None:
        self.ctx_box, self.work, self.evidences = ctx_box, work, evidences
        self.calls: list[dict[str, Any]] = []
        self.pushed_heads: list[str] = []

    def _push_test_file_commit(self) -> str:
        content = f"def test_app():\n    assert {len(self.calls)}\n"
        (self.work / "tests").mkdir(exist_ok=True)
        (self.work / "tests" / "test_app.py").write_text(content, encoding="utf-8")
        _git(self.work, "add", "tests/test_app.py")
        _git(self.work, "commit", "-q", "-m", "test the fix")
        _git(self.work, "push", "-q", "origin", f"HEAD:refs/heads/{EXEC_TARGET}")
        self.pushed_heads.append(_git(self.work, "rev-parse", "HEAD"))
        return self.pushed_heads[-1]

    def _write_proof(self, iteration: int, head_sha: str, files: tuple[str, ...]) -> None:
        proof = {"version": CONTRADICTING_TEST_PROOF_VERSION, "iteration": iteration, "head_sha": head_sha}
        target = self.work / CONTRADICTING_TEST_PROOF_FILE
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(json.dumps({**proof, "files": list(files)}), encoding="utf-8")

    def __call__(self, target, iteration, findings, action_ids, rejected_findings) -> dict[str, Any]:
        touch_set = _advisory_touch_set(self.ctx_box[0], head_ref=target.head_sha)
        paths = [entry.path for entry in touch_set.entries] if touch_set else []
        origin_head = _git(self.work, "ls-remote", "origin", f"refs/heads/{EXEC_TARGET}").split()[0]
        heads = {"local_head": _git(self.work, "rev-parse", "HEAD"), "origin_head": origin_head}
        self.calls.append({"iteration": iteration, "ids": [f.id for f in findings], "touch_set": paths, **heads})
        evidence = self.evidences[min(len(self.calls), len(self.evidences)) - 1]
        if isinstance(evidence, _ProveThenAsk):
            self._write_proof(iteration, target.head_sha, evidence.files)
            evidence = evidence.evidence
        if isinstance(evidence, str):
            return {"dispositions": [_disposition(f, "open", evidence) for f in findings], "pushed": False}
        head = self._push_test_file_commit()
        if evidence is None:
            dispositions = [_disposition(f, "applied") for f in findings]
        else:
            dispositions = [_disposition(f, "open", evidence.evidence) for f in findings]
        return {"dispositions": dispositions, "head_sha": head, "pushed": True}


def _run_loop(
    work: Path,
    monkeypatch: pytest.MonkeyPatch,
    evidences: Sequence[ScriptedPass],
    intent: dict[str, Any],
    max_iterations: int = 2,
) -> tuple[dict[str, Any], FlowContext, _ScriptedResolver]:
    def real_head(repo_dir: str, review_target: str) -> tuple[ReviewTarget, None]:
        return ReviewTarget(review_target, review_target, _git(work, "rev-parse", "HEAD")), None

    ctx = _ensemble_ctx(work, intent_data=intent)
    resolver = _ScriptedResolver([ctx], work, evidences)
    first_pass = with_clean_peers([objecting_reviewer(1)])
    ensemble = FakeEnsemble(lambda size: first_pass if not ensemble.calls[1:] else with_clean_peers([]))
    monkeypatch.setattr("sandbox_executor.flow.review.loop_iteration._resolve_reviewed_target", real_head)
    with _LoopStubs():
        res = run_review_loop(
            ctx,
            target=EXEC_TARGET,
            max_iterations=max_iterations,
            ensemble_size=3,
            run_ensemble_fn=ensemble,
            run_resolver_fn=resolver,
        )
    return res, ctx, resolver


@pytest.fixture
def work(tmp_path: Path, tmp_path_factory: pytest.TempPathFactory) -> Path:
    _, worktree = flow_worktree_copy(tmp_path_factory, tmp_path)
    _seed_plan_rows(worktree, [PLAN_ROW])
    return worktree


def _assert_resolver_iterations(
    ctx: FlowContext, resolver: _ScriptedResolver, iterations: list[int], *, started: int
) -> None:
    assert [call["iteration"] for call in resolver.calls] == iterations
    assert sum("Starting review iteration" in line for line in ctx.logs) == started


def test_an_in_scope_out_of_touch_set_request_widens_and_re_dispatches_in_the_same_iteration(
    work: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    res, ctx, resolver = _run_loop(work, monkeypatch, [NEEDS_TEST_FILE, None], {"scope": IN_SCOPE}, max_iterations=1)

    assert [call["iteration"] for call in resolver.calls] == [1, 1]
    assert resolver.calls[0]["touch_set"] == ["src/app.py"]
    assert resolver.calls[1]["touch_set"] == ["src/app.py", "tests/test_app.py"]
    correction = plan_rows_on_origin(work)[-1]
    assert correction["ledger_revision"] == 2 and correction["replan_for"] == "P-200-plan"
    assert correction["touch_set"] == [{"path": "src/app.py"}, {"path": "tests/test_app.py"}]
    assert [item["path"] for item in correction["scope_expansion"]] == ["tests/test_app.py"]
    assert resolver.calls[0]["ids"][0] in correction["scope_expansion"][0]["reason"]
    assert any("Widened the touch set with tests/test_app.py" in line for line in ctx.logs)
    assert not res.get("blocked_on")
    assert "tests/test_app.py" in _git(work, "show", "--name-only", "--format=", f"refs/remotes/origin/{EXEC_TARGET}")


def _publish_plan_branch_row(work: Path, row: dict[str, Any]) -> None:
    plan_checkout = work.parent / "plan-checkout"
    _git(work, "worktree", "add", "-q", "-b", PLAN_BRANCH, str(plan_checkout), "HEAD")
    append_row(plan_checkout, row, PLANS)
    _git(plan_checkout, "add", PLANS)
    _git(plan_checkout, "commit", "-q", "-m", "re-plan row")
    _git(plan_checkout, "push", "-q", "origin", f"HEAD:refs/heads/{PLAN_BRANCH}")
    _git(work, "fetch", "-q", "origin")


def test_the_correction_row_is_numbered_above_a_revision_only_on_the_plan_branch(
    work: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _publish_plan_branch_row(work, {**PLAN_ROW, "ledger_revision": 2})

    _run_loop(work, monkeypatch, [NEEDS_TEST_FILE, None], {"scope": IN_SCOPE}, max_iterations=1)

    correction = plan_rows_on_origin(work)[-1]
    assert correction["ledger_revision"] == 3 and correction["correction_recorded_by"] == CORRECTION_RECORDED_BY


def test_the_correction_row_carries_the_metrics_of_an_amendment_only_on_the_plan_branch(
    work: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _seed_plan_rows(work, [{**PLAN_ROW, "ev": 10.9425, "created_at": "2026-12-24T00:00:00Z"}])
    amended = {**PLAN_ROW, "ledger_revision": 2, "ev": 10.59, "created_at": "2026-12-24T03:20:00Z"}
    _publish_plan_branch_row(work, amended)

    _run_loop(work, monkeypatch, [NEEDS_TEST_FILE, None], {"scope": IN_SCOPE}, max_iterations=1)

    correction = plan_rows_on_origin(work)[-1]
    assert (correction["ledger_revision"], correction["ev"]) == (3, 10.59)
    assert correction["touch_set"] == [{"path": "src/app.py"}, {"path": "tests/test_app.py"}]


def test_a_request_outside_the_intent_scope_widens_and_re_dispatches_in_the_same_iteration(
    work: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    res, ctx, resolver = _run_loop(
        work, monkeypatch, [NEEDS_TEST_FILE, None], {"scope": ["src/app.py"]}, max_iterations=1
    )

    assert [call["iteration"] for call in resolver.calls] == [1, 1]
    assert resolver.calls[0]["touch_set"] == ["src/app.py"]
    assert resolver.calls[1]["touch_set"] == ["src/app.py", "tests/test_app.py"]
    rows = plan_rows_on_origin(work)
    assert len(rows) == 2
    correction = rows[-1]
    assert correction["ledger_revision"] == 2 and correction["replan_for"] == "P-200-plan"
    assert [item["path"] for item in correction["scope_expansion"]] == ["tests/test_app.py"]
    assert correction["scope_widening"] == [
        {"path": "tests/test_app.py", "reason": correction["scope_expansion"][0]["reason"], "stage": "review"}
    ]
    assert resolver.calls[0]["ids"][0] in correction["scope_widening"][0]["reason"]
    assert not res.get("blocked_on") and "blocked_on" not in ctx.review_state
    assert any("Widened the touch set with tests/test_app.py" in line for line in ctx.logs)


@pytest.mark.parametrize("list_name", ["out_of_scope", "reserved"])
def test_a_request_for_an_excluded_file_halts_at_once_with_a_resumable_checkpoint(
    list_name: str, work: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    intent = {"scope": ["src/app.py"], list_name: ["tests/test_app.py"]}

    res, ctx, resolver = _run_loop(work, monkeypatch, [NEEDS_TEST_FILE], intent)

    finding_id = resolver.calls[0]["ids"][0]
    _assert_resolver_iterations(ctx, resolver, [1], started=1)
    blocked = res["blocked_on"]
    assert blocked["paths"] == ["tests/test_app.py"] and blocked["finding_ids"] == [finding_id]
    assert "tests/test_app.py" in blocked["reason"] and finding_id in blocked["reason"]
    assert list_name in blocked["reason"] and "excluded by the intent" in blocked["reason"]
    assert ctx.review_state["blocked_on"]["reason"] == blocked["reason"]
    assert ctx.review_state["blocked_on"]["paths"] == ["tests/test_app.py"]
    assert ctx.review_state["blocked_on"]["finding_ids"] == [finding_id]
    assert plan_rows_on_origin(work) == [PLAN_ROW]


@pytest.mark.parametrize("list_name", ["out_of_scope", "reserved"])
def test_a_request_for_a_scope_named_file_under_an_excluded_entry_widens(
    list_name: str, work: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    intent = {"scope": IN_SCOPE, list_name: ["tests/"]}

    res, _ctx, resolver = _run_loop(work, monkeypatch, [NEEDS_TEST_FILE, None], intent, max_iterations=1)

    assert resolver.calls[1]["touch_set"] == ["src/app.py", "tests/test_app.py"]
    assert not res.get("blocked_on")


def test_a_post_resolver_request_beside_an_unrelated_exclusion_still_widens(
    work: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    intent = {"scope": ["src/app.py"], "out_of_scope": ["docs/"], "reserved": ["holon-config/"]}

    res, _ctx, resolver = _run_loop(work, monkeypatch, [NEEDS_TEST_FILE, None], intent, max_iterations=1)

    assert resolver.calls[1]["touch_set"] == ["src/app.py", "tests/test_app.py"]
    assert [entry["stage"] for entry in plan_rows_on_origin(work)[-1]["scope_widening"]] == ["review"]
    assert not res.get("blocked_on")


def test_a_post_resolver_request_below_an_excluded_directory_halts_without_a_correction_row(
    work: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    intent = {"scope": ["src/app.py"], "out_of_scope": ["tests/"]}

    res, ctx, resolver = _run_loop(work, monkeypatch, [NEEDS_TEST_FILE], intent)

    _assert_resolver_iterations(ctx, resolver, [1], started=1)
    assert "tests/test_app.py matched the intent's out_of_scope list" in res["blocked_on"]["reason"]
    assert "excluded by the intent" in res["blocked_on"]["reason"]
    assert plan_rows_on_origin(work) == [PLAN_ROW]


def test_a_path_widened_before_halts_instead_of_widening_again(work: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    widened_before = {
        **PLAN_ROW,
        "ledger_revision": 2,
        "scope_expansion": [{"path": "tests/test_app.py", "reason": "finding R0-F1"}],
    }
    _seed_plan_rows(work, [PLAN_ROW, widened_before])

    res, ctx, resolver = _run_loop(work, monkeypatch, [NEEDS_TEST_FILE], {"scope": IN_SCOPE})

    _assert_resolver_iterations(ctx, resolver, [1], started=1)
    assert "widening already tried for tests/test_app.py" in res["blocked_on"]["reason"]
    assert len(plan_rows_on_origin(work)) == 2


def test_a_second_request_after_widening_halts_with_one_correction_row(
    work: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    res, ctx, resolver = _run_loop(work, monkeypatch, [NEEDS_TEST_FILE, NEEDS_TEST_FILE], {"scope": IN_SCOPE})

    _assert_resolver_iterations(ctx, resolver, [1, 1], started=1)
    assert "every named path is already in the effective touch set" in res["blocked_on"]["reason"]
    assert len(plan_rows_on_origin(work)) == 2


@pytest.mark.parametrize("second_pass", [NEEDS_GUIDE, _PushThenAsk(NEEDS_GUIDE)], ids=["plain", "pushing"])
def test_two_successive_allowed_requests_both_widen_in_the_same_iteration(
    second_pass: ScriptedPass, work: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    res, ctx, resolver = _run_loop(
        work, monkeypatch, [NEEDS_TEST_FILE, second_pass, None], {"scope": IN_SCOPE}, max_iterations=1
    )

    _assert_resolver_iterations(ctx, resolver, [1, 1, 1], started=1)
    third_call = resolver.calls[2]
    assert third_call["touch_set"] == ["src/app.py", "tests/test_app.py", GUIDE]
    assert third_call["local_head"] == third_call["origin_head"]
    rows = plan_rows_on_origin(work)
    assert len(rows) == 3 and rows[-1]["ledger_revision"] == 3
    assert [entry["path"] for entry in rows[-1]["touch_set"]] == ["src/app.py", "tests/test_app.py", GUIDE]
    assert [entry["path"] for entry in rows[-1]["scope_expansion"]] == ["tests/test_app.py", GUIDE]
    assert [entry["path"] for entry in rows[-1]["scope_widening"]] == ["tests/test_app.py", GUIDE]
    assert not res.get("blocked_on") and "blocked_on" not in ctx.review_state
    for pushed_head in resolver.pushed_heads[:-1]:
        assert _git(work, "merge-base", pushed_head, third_call["origin_head"]) == pushed_head
    assert len(resolver.pushed_heads) == (2 if isinstance(second_pass, _PushThenAsk) else 1)


@pytest.mark.parametrize(
    ("intent", "refusal"),
    [
        ({"scope": ["src/app.py"], "out_of_scope": ["docs/"]}, "excluded by the intent"),
        ({"root_scope": ["src/app.py", "tests/test_app.py"]}, "outside the root scope"),
    ],
    ids=["excluded", "outside-root-scope"],
)
def test_a_refused_second_request_halts_with_the_refusal_reason_at_the_current_head(
    intent: dict[str, Any], refusal: str, work: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    res, ctx, resolver = _run_loop(work, monkeypatch, [NEEDS_TEST_FILE, NEEDS_GUIDE], intent)

    _assert_resolver_iterations(ctx, resolver, [1, 1], started=1)
    assert len(plan_rows_on_origin(work)) == 2
    blocked = res["blocked_on"]
    assert refusal in blocked["reason"]
    assert blocked["kind"] == "out-of-touch-set" and blocked["paths"] == [GUIDE]
    assert blocked["finding_ids"] == resolver.calls[1]["ids"]
    assert blocked["head_sha"] == resolver.calls[1]["origin_head"]


PROVEN_TEST_FILE = _ProveThenAsk(NEEDS_TEST_FILE, ("tests/test_app.py",))
ROOT_SCOPE = {"root_scope": ["src/app.py"]}


@pytest.mark.parametrize("intent", [{"scope": ["src/app.py"]}, ROOT_SCOPE], ids=["root-intent", "sub-intent"])
def test_a_requested_test_that_the_engine_proved_is_added_with_its_own_reason(
    intent: dict[str, Any], work: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(in_flight, "discover_in_flight_flows", lambda *_args: [])

    res, _ctx, resolver = _run_loop(work, monkeypatch, [PROVEN_TEST_FILE, None], intent, max_iterations=1)

    assert not res.get("blocked_on")
    assert resolver.calls[1]["touch_set"] == ["src/app.py", "tests/test_app.py"]
    widening = plan_rows_on_origin(work)[-1]["scope_widening"]
    assert widening[0]["reason"] == f"finding {resolver.calls[0]['ids'][0]}: {CONTRADICTING_TEST_REASON}"


def test_a_requested_test_that_the_engine_proved_and_another_flow_holds_halts_naming_the_holder(
    work: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    holder = InFlightFlow("pull request #7 (branch other)", "other", changed_files=("tests/test_app.py",), number=7)
    monkeypatch.setattr(in_flight, "discover_in_flight_flows", lambda *_args: [holder])

    res, ctx, resolver = _run_loop(work, monkeypatch, [PROVEN_TEST_FILE], {"scope": IN_SCOPE})

    _assert_resolver_iterations(ctx, resolver, [1], started=1)
    assert f"tests/test_app.py: it is held by {holder.label}" in res["blocked_on"]["reason"]
    assert plan_rows_on_origin(work) == [PLAN_ROW]


def test_a_requested_test_without_a_proof_keeps_the_root_scope_limit(
    work: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    res, ctx, resolver = _run_loop(work, monkeypatch, [_ProveThenAsk(NEEDS_TEST_FILE, ())], ROOT_SCOPE)

    _assert_resolver_iterations(ctx, resolver, [1], started=1)
    assert "outside the root scope" in res["blocked_on"]["reason"]
    assert plan_rows_on_origin(work) == [PLAN_ROW]


def test_a_request_after_the_last_allowed_widening_halts_naming_the_limit(
    work: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    limit = _MAX_WIDENINGS_PER_ITERATION
    requested = [f"docs/page_{number}.md" for number in range(limit + 1)]
    evidences = [f"requires out-of-touch-set edit: {path}" for path in requested]

    res, ctx, resolver = _run_loop(work, monkeypatch, evidences, {"scope": IN_SCOPE})

    _assert_resolver_iterations(ctx, resolver, [1] * (limit + 1), started=1)
    rows = plan_rows_on_origin(work)
    assert len(rows) - 1 == limit
    assert [entry["path"] for entry in rows[-1]["touch_set"]] == ["src/app.py", *requested[:limit]]
    blocked = res["blocked_on"]
    assert f"limit of {limit} widenings per review iteration" in blocked["reason"]
    assert blocked["kind"] == "out-of-touch-set" and blocked["paths"] == requested[limit:]
    assert blocked["finding_ids"] == resolver.calls[-1]["ids"]
    assert blocked["head_sha"] == resolver.calls[-1]["origin_head"]


def test_a_failed_correction_row_write_halts_naming_the_paths(work: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(loop_resolver_step, "_append_ledger_row", lambda *_args: "push rejected")

    res, ctx, resolver = _run_loop(work, monkeypatch, [NEEDS_TEST_FILE], {"scope": IN_SCOPE})

    _assert_resolver_iterations(ctx, resolver, [1], started=1)
    assert "tests/test_app.py" in res["blocked_on"]["reason"]
    assert "push rejected" in res["blocked_on"]["reason"]


def test_an_open_disposition_without_the_marker_keeps_re_reviewing(work: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    res, ctx, resolver = _run_loop(work, monkeypatch, ["could not reproduce the failure"], {"scope": IN_SCOPE})

    _assert_resolver_iterations(ctx, resolver, [1, 2], started=2)
    assert not res.get("blocked_on") and "blocked_on" not in ctx.review_state
    assert plan_rows_on_origin(work) == [PLAN_ROW]


def _run_next_review(
    work: Path, monkeypatch: pytest.MonkeyPatch, ctx: FlowContext, resolver: _ScriptedResolver
) -> dict[str, Any]:
    monkeypatch.setattr(
        "sandbox_executor.flow.review.loop_iteration._resolve_reviewed_target", _REAL_RESOLVE_REVIEWED_TARGET
    )
    with _LoopStubs():
        return run_review_loop(
            ctx,
            target=EXEC_TARGET,
            max_iterations=1,
            ensemble_size=3,
            run_ensemble_fn=FakeEnsemble(),
            run_resolver_fn=resolver,
            first_iteration=2,
        )


def _origin_head(work: Path) -> str:
    _git(work, "fetch", "-q", "origin")
    return _git(work, "rev-parse", f"refs/remotes/origin/{EXEC_TARGET}")


def test_a_block_written_in_a_run_halts_that_run_once_and_is_decided_again_only_by_the_next_run(
    work: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    redecision = "Deciding the recorded out-of-touch-set block"
    with monkeypatch.context() as failing_push:
        failing_push.setattr(loop_resolver_step, "_append_ledger_row", lambda *_args: "push rejected")
        res, ctx, resolver = _run_loop(work, failing_push, [NEEDS_TEST_FILE, None], {"scope": ["src/app.py"]})

    _assert_resolver_iterations(ctx, resolver, [1], started=1)
    assert "push rejected" in res["blocked_on"]["reason"]
    assert not any(redecision in line for line in ctx.logs)
    assert plan_rows_on_origin(work) == [PLAN_ROW]
    assert res["blocked_on"]["head_sha"] == _origin_head(work)
    unpushed = _git(work, "log", "--format=%s", f"{_origin_head(work)}..HEAD").splitlines()
    assert len(unpushed) == 1 and "record review ledger rows" in unpushed[0]

    ctx.carried_review_findings = list(res["open_findings"])
    resumed = _run_next_review(work, monkeypatch, ctx, resolver)

    assert sum(redecision in line for line in ctx.logs) == 1
    assert len(resolver.calls) == 2
    assert resolver.calls[1]["touch_set"] == ["src/app.py", "tests/test_app.py"]
    assert [entry["stage"] for entry in plan_rows_on_origin(work)[-1]["scope_widening"]] == ["review"]
    assert not resumed.get("blocked_on") and "blocked_on" not in ctx.review_state
    assert not any("has diverged from origin" in line for line in ctx.logs)
    assert resolver.calls[1]["local_head"] == resolver.calls[1]["origin_head"]
    assert "tests/test_app.py" in _git(work, "ls-tree", "-r", "--name-only", _origin_head(work))
    assert all(
        "record review ledger rows" in subject
        for subject in _git(work, "log", "--format=%s", f"{_origin_head(work)}..HEAD").splitlines()
    )


def test_a_local_tip_holding_an_unpushed_code_commit_halts_the_resumed_widening_without_a_correction_row(
    work: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with monkeypatch.context() as failing_push:
        failing_push.setattr(loop_resolver_step, "_append_ledger_row", lambda *_args: "push rejected")
        res, ctx, resolver = _run_loop(work, failing_push, [NEEDS_TEST_FILE, None], {"scope": ["src/app.py"]})
    (work / "src" / "app.py").write_text("VALUE = 2\n", encoding="utf-8")
    _git(work, "commit", "-q", "-am", "unpushed code change")

    ctx.carried_review_findings = list(res["open_findings"])
    resumed = _run_next_review(work, monkeypatch, ctx, resolver)

    reason = resumed["blocked_on"]["reason"]
    assert "the local execution branch is ahead of origin and its ledger commits could not be pushed" in reason
    assert "it holds commits beyond the ledger rows, which are never pushed" in reason
    assert len(resolver.calls) == 1
    assert plan_rows_on_origin(work) == [PLAN_ROW]


def test_an_excluded_path_halt_is_decided_again_after_the_amendment_row_moves_the_execution_head(
    work: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    excluding = {"scope": ["src/app.py"], "out_of_scope": ["tests/"]}
    res, ctx, resolver = _run_loop(work, monkeypatch, [NEEDS_TEST_FILE, None], excluding)
    halted_head = res["blocked_on"]["head_sha"]
    assert "excluded by the intent" in res["blocked_on"]["reason"] and len(resolver.calls) == 1
    _git(work, "push", "-q", "origin", f"{halted_head}:refs/heads/{INTENT_BRANCH}")
    ctx.intent_branch = INTENT_BRANCH
    amended_fields = {"scope": IN_SCOPE, "out_of_scope": []}
    record_amendment_row(ctx, amendment_row(INTENT_BRANCH, excluding, amended_fields, "2026-12-18T00:00:00Z"))
    ctx.intent_data = {**excluding, **amended_fields}
    amended_head = _origin_head(work)
    assert amended_head != halted_head and _git(work, "rev-parse", "HEAD") == amended_head

    ctx.carried_review_findings = list(res["open_findings"])
    resumed = _run_next_review(work, monkeypatch, ctx, resolver)

    assert sum("Deciding the recorded out-of-touch-set block" in line for line in ctx.logs) == 1
    assert len(resolver.calls) == 2
    assert resolver.calls[1]["touch_set"] == ["src/app.py", "tests/test_app.py"]
    assert resolver.calls[1]["local_head"] == resolver.calls[1]["origin_head"]
    assert [item["path"] for item in plan_rows_on_origin(work)[-1]["scope_expansion"]] == ["tests/test_app.py"]
    assert not resumed.get("blocked_on") and "blocked_on" not in ctx.review_state


def _push_widened_file_change(work: Path) -> str:
    (work / "tests" / "test_app.py").write_text("def test_app():\n    assert True\n", encoding="utf-8")
    _git(work, "commit", "-q", "-am", "later round change")
    _git(work, "push", "-q", "origin", f"HEAD:refs/heads/{EXEC_TARGET}")
    return _origin_head(work)


def test_a_widened_file_passes_the_scope_gate_in_the_same_and_every_later_round(
    work: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    intent = {"scope": ["src/app.py"]}
    res, ctx, _resolver = _run_loop(work, monkeypatch, [NEEDS_TEST_FILE, None], intent, max_iterations=1)
    assert not res.get("blocked_on")
    assert _git(work, "ls-remote", "origin", f"refs/heads/{PLAN_BRANCH}") == ""
    record = _read_plan_record(str(work), "P-200-plan")
    assert record is not None and record.widened == ("tests/test_app.py",)

    widened_head = _origin_head(work)
    assert "tests/test_app.py" in _git(work, "diff", "--name-only", f"origin/main...{widened_head}")
    assert scope_gate_blockers(ctx, str(work), widened_head, base_branch="main") == ()
    assert scope_gate_blockers(ctx, str(work), _push_widened_file_change(work), base_branch="main") == ()


def test_a_resume_after_a_widening_reads_the_same_touch_set_as_the_run_that_made_it(
    work: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    intent = {"scope": ["src/app.py"]}
    _res, ctx, _resolver = _run_loop(work, monkeypatch, [NEEDS_TEST_FILE, None], intent, max_iterations=1)
    head = _push_widened_file_change(work)

    resumed_ctx = _ensemble_ctx(work, intent_data=intent)
    resumed_touch_set = _resolve_effective_touch_set(resumed_ctx, head_ref=head)

    assert resumed_touch_set is not None
    assert [entry.path for entry in resumed_touch_set.entries] == ["src/app.py", "tests/test_app.py"]
    resumed_blockers = scope_gate_blockers(resumed_ctx, str(work), head, base_branch="main")
    assert resumed_blockers == scope_gate_blockers(ctx, str(work), head, base_branch="main") == ()
