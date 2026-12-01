from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor.flow.context import FlowContext
from sandbox_executor.flow.github.ci_wait import CiWaitPolicy
from sandbox_executor.flow.review.ci_failure_routing import DEFECT, NOISE_CANCELLED, NOISE_INFRA, NOISE_TIMING
from sandbox_executor.flow.review.ci_inspection import CiInspectionInputs
from sandbox_executor.flow.review.fixed_run_failures import fixed_run_handover, mark_handed_over, settle_fixed_run

FIXED_HEAD = "f" * 40
RECORDED_AT = datetime(2026, 12, 1, 4, 50, 7, tzinfo=UTC)
HYGIENE, UNIT, LINT = "Test - Hygiene", "Test - Unit", "Lint"


def _check(name: str, bucket: str, run_id: str = "") -> dict[str, Any]:
    link = f"https://github.com/o/r/actions/runs/{run_id}/job/1" if run_id else ""
    return {"name": name, "bucket": bucket, "state": bucket.upper(), "link": link}


def _status(*checks: dict[str, Any]) -> dict[str, Any]:
    buckets = [check["bucket"] for check in checks]
    return {
        "source": "github_cli",
        "total": len(checks),
        "passed": buckets.count("pass"),
        "failed": buckets.count("fail") + buckets.count("cancel"),
        "pending": buckets.count("pending"),
        "checks": list(checks),
    }


class Fakes:
    def __init__(self, *statuses: dict[str, Any], steps: dict[str, list[str]] | None = None, budget: float = 600.0):
        self.statuses = list(statuses)
        self.probes = 0
        self.now = 0.0
        self.sleeps: list[float] = []
        self.steps = steps or {}
        self.lookups: list[str] = []
        self.budget = budget

    def probe(self) -> dict[str, Any]:
        self.probes += 1
        return self.statuses[min(self.probes, len(self.statuses)) - 1]

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds

    def lookup(self, check: dict[str, Any]) -> dict[str, Any] | None:
        self.lookups.append(str(check.get("name")))
        steps = self.steps.get(str(check.get("name")))
        if steps is None:
            return None
        gate = bool(steps) and all(step.startswith("CI Timing Gate") for step in steps)
        return {"name": check.get("name"), "failed_steps": steps, "timing_gate": gate}

    def inputs(self, **overrides: Any) -> CiInspectionInputs:
        policy = CiWaitPolicy(self.budget, 5.0, clock=lambda: self.now, sleep=self.sleep)
        fields: dict[str, Any] = {
            "repo_dir": "/nonexistent",
            "review_target": "feature",
            "proxy_env": {},
            "github": None,
            "test_gate": None,
            "ci_policy": policy,
            "probe_ci": self.probe,
            "wait_registration": lambda *_a, **_k: None,
            "pr_allowed": True,
            "ci_registration_timeout": None,
            "ci_poll_interval": 5.0,
            "clock": lambda: self.now,
            "sleep": self.sleep,
            "detail_lookup": self.lookup,
        }
        return CiInspectionInputs(**{**fields, **overrides})


@pytest.fixture
def context(tmp_path: Path) -> FlowContext:
    return FlowContext(repo_dir=str(tmp_path), agent="a", model="m", token_reduce=False)


PASS_STATUS = _status(_check(HYGIENE, "fail", "101"), _check(UNIT, "pending"), _check(LINT, "pending"))


def _settle(context: FlowContext, fakes: Fakes, ci_status: dict[str, Any] = PASS_STATUS, **overrides: Any) -> None:
    settle_fixed_run(context, fakes.inputs(**overrides), ci_status, FIXED_HEAD, now=lambda: RECORDED_AT)


def _two_failure_fakes(**kwargs: Any) -> Fakes:
    return Fakes(
        _status(_check(HYGIENE, "fail", "101"), _check(UNIT, "pending"), _check(LINT, "pending")),
        _status(_check(HYGIENE, "fail", "101"), _check(UNIT, "pending"), _check(LINT, "pass")),
        _status(_check(HYGIENE, "fail", "101"), _check(UNIT, "fail", "102"), _check(LINT, "pass")),
        steps={HYGIENE: ["Run hygiene"], UNIT: ["Run unit tests"]},
        **kwargs,
    )


def test_settle_waits_past_the_first_failure_and_records_every_failed_check(context: FlowContext) -> None:
    fakes = _two_failure_fakes()

    _settle(context, fakes)

    assert fakes.probes == 3
    assert context.review_state["last_fixed_head"] == FIXED_HEAD
    assert context.review_state["fixed_runs"][FIXED_HEAD] == {
        "checks": [
            {
                "name": HYGIENE,
                "run_id": "101",
                "conclusion": "fail",
                "failed_steps": ["Run hygiene"],
                "classification": DEFECT,
            },
            {
                "name": UNIT,
                "run_id": "102",
                "conclusion": "fail",
                "failed_steps": ["Run unit tests"],
                "classification": DEFECT,
            },
        ],
        "handed": [HYGIENE],
        "pending": [],
        "recorded_at": "2026-12-01T04:50:07Z",
    }


def test_spent_budget_logs_the_pending_checks_and_returns(context: FlowContext) -> None:
    fakes = Fakes(_status(_check(HYGIENE, "fail", "101"), _check(UNIT, "pending")), budget=20.0)

    _settle(context, fakes)

    record = context.review_state["fixed_runs"][FIXED_HEAD]
    assert record["pending"] == [UNIT]
    assert any("still pending: Test - Unit" in line for line in context.logs)
    assert sum(fakes.sleeps) == pytest.approx(20.0)


def test_a_status_not_from_github_records_nothing_and_never_probes(context: FlowContext) -> None:
    fakes = _two_failure_fakes()

    _settle(context, fakes, {**PASS_STATUS, "source": "local"})

    assert (fakes.probes, fakes.sleeps, context.review_state) == (0, [], {})


def test_a_probe_that_does_not_reach_github_records_nothing(context: FlowContext) -> None:
    fakes = Fakes({"source": "unavailable", "pending": 0, "failed": 0, "checks": []})

    _settle(context, fakes)

    assert context.review_state == {}
    assert any("did not reach GitHub" in line for line in context.logs)


def test_a_raising_probe_is_logged_and_never_escapes(context: FlowContext) -> None:
    fakes = Fakes()

    def broken_probe() -> dict[str, Any]:
        raise RuntimeError("gh exploded")

    _settle(context, fakes, probe_ci=broken_probe)

    assert context.review_state == {}
    assert any("Pre-push CI settle failed (gh exploded); pushing anyway." in line for line in context.logs)


def test_a_raising_lookup_records_the_check_as_a_defect_without_steps(context: FlowContext) -> None:
    fakes = _two_failure_fakes()

    def broken_lookup(_check: dict[str, Any]) -> dict[str, Any] | None:
        raise RuntimeError("lookup exploded")

    _settle(context, fakes, detail_lookup=broken_lookup)

    checks = context.review_state["fixed_runs"][FIXED_HEAD]["checks"]
    assert [(entry["failed_steps"], entry["classification"]) for entry in checks] == [([], DEFECT), ([], DEFECT)]


def test_each_failed_run_is_looked_up_once(context: FlowContext) -> None:
    fakes = _two_failure_fakes()

    _settle(context, fakes)

    assert fakes.lookups == [HYGIENE, UNIT]


def test_noise_is_recorded_with_its_class_and_never_handed_over(context: FlowContext) -> None:
    fakes = Fakes(
        _status(
            _check(HYGIENE, "fail", "101"),
            _check("Timing", "fail", "103"),
            _check("Runner", "fail", "104"),
            _check("Cancelled", "cancel", "105"),
        ),
        steps={HYGIENE: ["Run hygiene"], "Timing": ["CI Timing Gate (unit)"], "Runner": ["Set up job"]},
    )

    _settle(context, fakes, _status(_check(HYGIENE, "fail", "101")))

    checks = context.review_state["fixed_runs"][FIXED_HEAD]["checks"]
    assert {entry["name"]: entry["classification"] for entry in checks} == {
        HYGIENE: DEFECT,
        "Timing": NOISE_TIMING,
        "Runner": NOISE_INFRA,
        "Cancelled": NOISE_CANCELLED,
    }
    assert fixed_run_handover(context, 2, _status()) == []


def test_handover_names_each_unseen_defect_with_run_and_failed_steps(context: FlowContext) -> None:
    _settle(context, _two_failure_fakes())

    [row] = fixed_run_handover(context, 2, _status(_check(HYGIENE, "pass"), _check(UNIT, "pending")))

    assert (row.id, row.severity, row.path, row.line, row.reviewers) == ("FIND-CI-002-RUN", "important", "", None, ())
    assert "Test - Unit (run 102; failed steps: Run unit tests)" in row.summary
    assert HYGIENE not in row.summary
    assert "without weakening, skipping or deleting" in row.recommendation


@pytest.mark.parametrize("unit_bucket", ["pass", "fail"])
def test_handover_skips_a_check_already_settled_on_the_current_head(context: FlowContext, unit_bucket: str) -> None:
    _settle(context, _two_failure_fakes())

    assert fixed_run_handover(context, 2, _status(_check(UNIT, unit_bucket, "202"))) == []


def test_handover_is_empty_without_a_record(context: FlowContext) -> None:
    assert fixed_run_handover(context, 2, _status()) == []


def test_handover_tolerates_a_malformed_record(context: FlowContext) -> None:
    context.review_state.update({"last_fixed_head": FIXED_HEAD, "fixed_runs": {FIXED_HEAD: {"checks": "x"}}})

    assert fixed_run_handover(context, 2, _status()) == []


def test_a_handed_over_check_is_not_handed_again(context: FlowContext) -> None:
    _settle(context, _two_failure_fakes())

    assert len(fixed_run_handover(context, 2, _status(_check(UNIT, "pending")))) == 1
    mark_handed_over(context)
    assert fixed_run_handover(context, 3, _status(_check(UNIT, "pending"))) == []
    assert context.review_state["fixed_runs"][FIXED_HEAD]["handed"] == [HYGIENE, UNIT]


def test_a_hand_over_no_pass_took_is_handed_again(context: FlowContext) -> None:
    _settle(context, _two_failure_fakes())

    assert len(fixed_run_handover(context, 2, _status())) == 1

    assert context.review_state["fixed_runs"][FIXED_HEAD]["handed"] == [HYGIENE]
    assert len(fixed_run_handover(context, 3, _status())) == 1


def test_the_mark_keeps_the_record_the_hand_over_was_built_from(context: FlowContext) -> None:
    _settle(context, _two_failure_fakes())
    fixed_run_handover(context, 2, _status())
    context.review_state["last_fixed_head"] = "c" * 40

    mark_handed_over(context)

    assert context.review_state["fixed_runs"][FIXED_HEAD]["handed"] == [HYGIENE, UNIT]
    mark_handed_over(context)
    assert context.review_state["fixed_runs"][FIXED_HEAD]["handed"] == [HYGIENE, UNIT]


def test_the_record_survives_a_checkpoint_round_trip(context: FlowContext) -> None:
    _settle(context, _two_failure_fakes())

    restored = FlowContext.from_dict(json.loads(json.dumps(context.to_dict())))

    assert restored.review_state["fixed_runs"] == context.review_state["fixed_runs"]
    assert restored.review_state["last_fixed_head"] == FIXED_HEAD
    [row] = fixed_run_handover(restored, 2, _status())
    assert "Test - Unit (run 102; failed steps: Run unit tests)" in row.summary
