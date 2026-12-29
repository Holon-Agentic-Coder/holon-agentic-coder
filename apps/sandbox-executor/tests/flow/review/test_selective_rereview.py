from __future__ import annotations

import json
from pathlib import Path

import pytest
from sandbox_executor.flow import FlowContext
from sandbox_executor.flow.review.delta_review import (
    begin_review_pass,
    delta_state_of,
    deserialize_plan,
    prior_pass_reviewers,
    selective_rereview_plan,
    serialize_plan,
    set_pass_reviewers,
    take_selective_plan,
)
from sandbox_executor.flow.review.delta_review_forwarding import (
    FORWARDED_REL,
    forward_scoped_decision,
    load_forwarded_decision,
)
from sandbox_executor.flow.review.selective_rereview import (
    DEFAULT_SELECTIVE_DELTA_LINES,
    SelectiveDeltaScope,
    SelectiveRereviewPlan,
    decide_selective_rereview,
    dissenting_finding_paths,
    is_carriable_approval,
    merge_selective_results,
)
from sandbox_executor.flow.review.verdict import decide_returned_consensus
from sandbox_executor.review_ensemble import ConsensusVerdict, ReviewerStatus
from sandbox_executor.review_target import ReviewTarget

from tests.flow.helpers import _git
from tests.review_fakes import FakeEnsemble, clean_reviewer, failed_reviewers, objecting_reviewer

APP = "src/app.py"


def _prior_mixed() -> list:
    return [clean_reviewer(1), clean_reviewer(2), objecting_reviewer(3)]


def _decide(**overrides) -> SelectiveRereviewPlan:
    kwargs = {
        "iteration": 2,
        "prior_reviewers": _prior_mixed(),
        "scope": SelectiveDeltaScope(20, (APP,), (APP,)),
    }
    kwargs.update(overrides)
    return decide_selective_rereview(**kwargs)


class TestDecideSelectiveRereview:
    def test_the_selective_delta_threshold_is_60_lines(self):
        assert DEFAULT_SELECTIVE_DELTA_LINES == 60

    def test_small_in_scope_delta_carries_forward_the_clean_reviewers(self):
        plan = _decide()
        assert plan.selective is True
        assert tuple(r.index for r in plan.kept_reviewers) == (1, 2)
        assert plan.rerun_indices == (3,)
        assert "carried forward 2 approved reviewer(s)" in plan.reason

    def test_iteration_one_always_reviews_the_full_ensemble(self):
        assert _decide(iteration=1).selective is False

    def test_delta_at_the_threshold_stays_selective(self):
        assert _decide(scope=SelectiveDeltaScope(DEFAULT_SELECTIVE_DELTA_LINES, (APP,), (APP,))).selective is True

    def test_delta_over_the_threshold_falls_back_to_full(self):
        plan = _decide(scope=SelectiveDeltaScope(DEFAULT_SELECTIVE_DELTA_LINES + 1, (APP,), (APP,)))
        assert plan.selective is False
        assert "over the 60-line selective limit" in plan.reason

    def test_a_custom_threshold_overrides_the_default(self):
        assert _decide(scope=SelectiveDeltaScope(30, (APP,), (APP,)), max_delta_lines=10).selective is False
        assert _decide(scope=SelectiveDeltaScope(10, (APP,), (APP,)), max_delta_lines=30).selective is True

    def test_delta_touching_a_new_file_falls_back_to_full(self):
        plan = _decide(scope=SelectiveDeltaScope(20, (APP, "src/new.py"), (APP,)))
        assert plan.selective is False
        assert "src/new.py" in plan.reason

    def test_zero_line_delta_falls_back_to_full(self):
        assert _decide(scope=SelectiveDeltaScope(0, (APP,), (APP,))).selective is False

    def test_missing_prior_reviewers_fall_back_to_full(self):
        assert _decide(prior_reviewers=[]).selective is False

    def test_every_prior_reviewer_approved_falls_back_to_full(self):
        assert _decide(prior_reviewers=[clean_reviewer(1), clean_reviewer(2), clean_reviewer(3)]).selective is False

    def test_every_prior_reviewer_dissented_falls_back_to_full(self):
        prior = [objecting_reviewer(1), objecting_reviewer(2), objecting_reviewer(3)]
        assert _decide(prior_reviewers=prior).selective is False

    def test_a_failed_reviewer_is_never_carried_forward(self):
        plan = _decide(prior_reviewers=[clean_reviewer(1), *failed_reviewers(2), objecting_reviewer(3)])
        assert plan.selective is True
        assert tuple(r.index for r in plan.kept_reviewers) == (1,)
        assert plan.rerun_indices == (2, 3)

    def test_an_approved_reviewer_with_findings_is_not_carriable(self):
        assert not is_carriable_approval(objecting_reviewer(1))
        assert not is_carriable_approval(*failed_reviewers(1))
        assert is_carriable_approval(clean_reviewer(1))

    def test_dissenting_paths_come_from_the_dissenting_findings(self):
        prior = [clean_reviewer(1), objecting_reviewer(2), *failed_reviewers(3)]
        assert dissenting_finding_paths(prior) == (APP,)


class TestMergeSelectiveResults:
    def test_results_are_ordered_by_slot_and_keep_their_reviewers(self):
        fresh = [objecting_reviewer(1)]
        merged = merge_selective_results([clean_reviewer(1), clean_reviewer(2)], fresh, 3)
        assert [r.index for r in merged] == [1, 2, 3]
        assert merged[0].verdict.value == "APPROVED"
        assert merged[1].verdict.value == "APPROVED"
        assert merged[2].verdict.value == "CHANGES_REQUESTED"
        assert merged[2].index == 3

    def test_unanimous_consensus_holds_when_the_rerun_approves(self):
        merged = merge_selective_results([clean_reviewer(1), clean_reviewer(2)], [clean_reviewer(1)], 3)
        assert decide_returned_consensus(merged, 3, True, True, ()) is ConsensusVerdict.APPROVED

    def test_consensus_blocks_when_a_rerun_reviewer_dissents(self):
        merged = merge_selective_results([clean_reviewer(1), clean_reviewer(2)], [objecting_reviewer(1)], 3)
        assert decide_returned_consensus(merged, 3, True, True, ()) is ConsensusVerdict.CHANGES_REQUESTED

    def test_a_missing_fresh_verdict_fails_the_slot_closed(self):
        merged = merge_selective_results([clean_reviewer(1), clean_reviewer(2)], [], 3)
        assert merged[2].status is ReviewerStatus.FAILED
        assert decide_returned_consensus(merged, 3, True, True, ()) is ConsensusVerdict.FAILED


class TestPlanTransport:
    def test_a_selective_plan_round_trips_through_json(self):
        plan = _decide()
        restored = deserialize_plan(json.loads(json.dumps(serialize_plan(plan))))
        assert restored is not None
        assert restored.selective is True
        assert tuple(r.index for r in restored.kept_reviewers) == (1, 2)
        assert restored.rerun_indices == (3,)
        assert restored.reason == plan.reason

    def test_a_non_selective_plan_does_not_deserialize(self):
        full = decide_selective_rereview(1, _prior_mixed(), SelectiveDeltaScope(20, (APP,), (APP,)))
        assert deserialize_plan(serialize_plan(full)) is None

    @pytest.mark.parametrize(
        "payload",
        [
            None,
            "tampered",
            {"selective": True, "kept_reviewers": "nope"},
            {"selective": True, "kept_reviewers": [{"status": "FAILED", "index": 1}], "rerun_indices": []},
        ],
    )
    def test_malformed_payloads_never_restore_a_plan(self, payload):
        assert deserialize_plan(payload) is None

    def test_a_tampered_kept_reviewer_is_rejected(self):
        plan = _decide()
        payload = serialize_plan(plan)
        payload["kept_reviewers"][0]["verdict"] = "CHANGES_REQUESTED"
        payload["kept_reviewers"][0]["counts"] = {"critical": 1, "important": 0, "nit": 0}
        assert deserialize_plan(payload) is None


def _scoped_context(tmp_path: Path) -> tuple[FlowContext, ReviewTarget]:
    repo = tmp_path / "work"
    (repo / "src").mkdir(parents=True)
    _git(repo, "init", "-q", "-b", "main")
    (repo / "src" / "app.py").write_text("x = 1\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "base")
    reviewed = _git(repo, "rev-parse", "HEAD")
    (repo / "src" / "app.py").write_text("x = 2\n", encoding="utf-8")
    _git(repo, "commit", "-q", "-am", "fix")
    head = _git(repo, "rev-parse", "HEAD")
    context = FlowContext(repo_dir=str(repo), execution_branch="main")
    delta_state_of(context).update(
        last_reviewed_head=reviewed, anchor_head=reviewed, scoped_chain=0, last_critical=False
    )
    assert begin_review_pass(context, str(repo), head, 2).scoped
    return context, ReviewTarget(raw="main", head_branch="main", head_sha=head)


class TestEnsembleWiring:
    def test_only_the_dissenting_reviewer_is_rerun_and_the_verdicts_merge(self, tmp_path):
        from sandbox_executor.flow.review.ensemble import _ensemble_iteration

        context, target = _scoped_context(tmp_path)
        set_pass_reviewers(context, _prior_mixed())
        ensemble = FakeEnsemble(results=[objecting_reviewer(1)])

        results, error = _ensemble_iteration(context, target, "main", 2, ("T", "B"), ensemble, 3)

        assert error is None
        assert len(ensemble.calls) == 1
        assert ensemble.calls[0]["size"] == 1
        assert [r.index for r in results] == [1, 2, 3]
        assert [r.status for r in results[:2]] == [ReviewerStatus.COMPLETED, ReviewerStatus.COMPLETED]
        assert results[2].verdict.value == "CHANGES_REQUESTED"
        selective_lines = [line for line in context.logs if "Selective re-review" in line]
        assert selective_lines and "carried forward reviewer(s) 1, 2" in selective_lines[0]

    def test_the_full_ensemble_runs_when_no_prior_reviewers_exist(self, tmp_path):
        from sandbox_executor.flow.review.ensemble import _ensemble_iteration

        context, target = _scoped_context(tmp_path)
        ensemble = FakeEnsemble()

        results, error = _ensemble_iteration(context, target, "main", 2, ("T", "B"), ensemble, 3)

        assert error is None
        assert ensemble.calls[0]["size"] == 3
        assert len(results) == 3

    def test_a_forwarded_plan_is_consumed_instead_of_redecided(self, tmp_path, monkeypatch):
        from sandbox_executor.flow.review import ensemble as ensemble_module
        from sandbox_executor.flow.review.ensemble import _ensemble_iteration

        context, target = _scoped_context(tmp_path)
        set_pass_reviewers(context, _prior_mixed())
        stored = selective_rereview_plan(context, 2)
        assert stored.selective is True
        monkeypatch.setattr(
            ensemble_module, "selective_rereview_plan", lambda *_args: pytest.fail("the forwarded plan must be used")
        )
        ensemble = FakeEnsemble(results=[clean_reviewer(1)])

        results, error = _ensemble_iteration(context, target, "main", 2, ("T", "B"), ensemble, 3)

        assert error is None
        assert ensemble.calls[0]["size"] == 1
        assert [r.index for r in results] == [1, 2, 3]
        assert take_selective_plan(context) is None

    def test_a_stale_local_plan_does_not_carry_into_the_next_pass(self, tmp_path):
        repo = tmp_path / "work"
        context, _target = _scoped_context(tmp_path)
        set_pass_reviewers(context, _prior_mixed())
        assert selective_rereview_plan(context, 2).selective is True

        (repo / "src" / "app.py").write_text("x = 3\n", encoding="utf-8")
        _git(repo, "commit", "-q", "-am", "next")
        begin_review_pass(context, str(repo), _git(repo, "rev-parse", "HEAD"), 3)

        assert take_selective_plan(context) is None


class TestForwardingWiring:
    def test_the_selective_plan_rides_the_forwarded_delta_request(self, tmp_path):
        context, _target = _scoped_context(tmp_path)
        set_pass_reviewers(context, _prior_mixed())
        assert selective_rereview_plan(context, 2).selective is True

        assert forward_scoped_decision(context) == FORWARDED_REL
        forwarded = json.loads((Path(context.target_worktree) / FORWARDED_REL).read_text(encoding="utf-8"))
        assert forwarded["mode"] == "scoped"
        assert forwarded["selective"]["selective"] is True

    def test_the_container_restores_the_selective_plan(self, tmp_path):
        context, _target = _scoped_context(tmp_path)
        set_pass_reviewers(context, _prior_mixed())
        selective_rereview_plan(context, 2)
        forward_scoped_decision(context)

        container = FlowContext(repo_dir=str(tmp_path), execution_branch="main")
        assert load_forwarded_decision(container, str(tmp_path / "work"), FORWARDED_REL) is True
        restored = take_selective_plan(container)
        assert restored is not None and restored.selective is True
        assert tuple(r.index for r in restored.kept_reviewers) == (1, 2)
        assert restored.rerun_indices == (3,)

    def test_the_container_selective_pass_survives_begin_review_pass(self, tmp_path):
        from sandbox_executor.flow.review.ensemble import _ensemble_iteration

        context, target = _scoped_context(tmp_path)
        set_pass_reviewers(context, _prior_mixed())
        assert selective_rereview_plan(context, 2).selective is True
        assert forward_scoped_decision(context) == FORWARDED_REL

        repo = str(tmp_path / "work")
        container = FlowContext(repo_dir=repo, execution_branch="main")
        assert load_forwarded_decision(container, repo, FORWARDED_REL) is True
        assert begin_review_pass(container, repo, target.head_sha, 2).scoped
        ensemble = FakeEnsemble(results=[objecting_reviewer(3)])

        results, error = _ensemble_iteration(container, target, "main", 2, ("T", "B"), ensemble, 3)

        assert error is None
        assert ensemble.calls[0]["size"] == 1
        assert [r.index for r in results] == [1, 2, 3]
        assert results[2].verdict.value == "CHANGES_REQUESTED"
        assert [line for line in container.logs if "Selective re-review" in line]

    def test_a_moved_head_refuses_the_forwarded_plan_and_reviews_full(self, tmp_path):
        from sandbox_executor.flow.review.ensemble import _ensemble_iteration

        context, target = _scoped_context(tmp_path)
        set_pass_reviewers(context, _prior_mixed())
        assert selective_rereview_plan(context, 2).selective is True
        assert forward_scoped_decision(context) == FORWARDED_REL

        repo = tmp_path / "work"
        container = FlowContext(repo_dir=str(repo), execution_branch="main")
        assert load_forwarded_decision(container, str(repo), FORWARDED_REL) is True

        (repo / "src" / "app.py").write_text("x = 3\n", encoding="utf-8")
        _git(repo, "commit", "-q", "-am", "push")
        moved_head = _git(repo, "rev-parse", "HEAD")

        decision = begin_review_pass(container, str(repo), moved_head, 2)
        assert not decision.scoped
        assert decision.reason == "forwarded head mismatch"
        assert take_selective_plan(container) is None

        ensemble = FakeEnsemble()
        results, error = _ensemble_iteration(container, target, "main", 2, ("T", "B"), ensemble, 3)

        assert error is None
        assert ensemble.calls[0]["size"] == 3
        assert len(results) == 3

    def test_a_forwarded_request_without_a_selective_field_keeps_working(self, tmp_path):
        context, _target = _scoped_context(tmp_path)
        forward_scoped_decision(context)
        path = Path(context.target_worktree) / FORWARDED_REL
        payload = json.loads(path.read_text(encoding="utf-8"))
        assert "selective" not in payload

        container = FlowContext(repo_dir=str(tmp_path), execution_branch="main")
        assert load_forwarded_decision(container, str(tmp_path / "work"), FORWARDED_REL) is True
        assert take_selective_plan(container) is None

    def test_prior_reviewers_survive_the_state_round_trip(self, tmp_path):
        context = FlowContext(repo_dir=str(tmp_path), execution_branch="main")
        set_pass_reviewers(context, _prior_mixed())
        restored = prior_pass_reviewers(context)
        assert [r.index for r in restored] == [1, 2, 3]
        assert restored[2].verdict.value == "CHANGES_REQUESTED"
