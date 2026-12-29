from __future__ import annotations

import json
import subprocess
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor.flow.context import FlowContext
from sandbox_executor.flow.github.ci_wait import CiWaitPolicy
from sandbox_executor.flow.review import fixed_run_failures
from sandbox_executor.flow.review.ci_failure_routing import DEFECT, NOISE_CANCELLED, NOISE_INFRA, NOISE_TIMING
from sandbox_executor.flow.review.ci_inspection import CiInspectionInputs
from sandbox_executor.flow.review.fixed_run_failures import (
    FIXED_RUN_SETTLE_BUDGET_SECONDS,
    fixed_run_handover,
    gh_failed_log_lookup,
    mark_handed_over,
    settle_fixed_run,
)

FIXED_HEAD = "f" * 40
RECORDED_AT = datetime(2026, 12, 1, 4, 50, 7, tzinfo=UTC)
HYGIENE, UNIT, LINT = "Test - Hygiene", "Test - Unit", "Lint"
UNIT_TEST_ID = "tests/x.py::test_y"
UNIT_LOG = f"Unit\tRun unit tests\t2026-12-01T04:50:07.1234567Z FAILED {UNIT_TEST_ID} - assert 1 == 2\n"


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


PASS_STATUS = _status(_check(HYGIENE, "fail", "101"), _check(UNIT, "pending"), _check(LINT, "pending"))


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
            "log_lookup": lambda check: UNIT_LOG if check.get("name") == UNIT else None,
        }
        return CiInspectionInputs(**{**fields, **overrides})

    def settle(self, context: FlowContext, ci_status: dict[str, Any] = PASS_STATUS, **overrides: Any) -> dict[str, Any]:
        settle_fixed_run(context, self.inputs(**overrides), ci_status, FIXED_HEAD, now=lambda: RECORDED_AT)
        return context.review_state.get("fixed_runs", {}).get(FIXED_HEAD, {})


@pytest.fixture
def context(tmp_path: Path) -> FlowContext:
    return FlowContext(repo_dir=str(tmp_path), agent="a", model="m", token_reduce=False)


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

    fakes.settle(context)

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
                "failing_test_ids": [],
                "log_tail": "",
            },
            {
                "name": UNIT,
                "run_id": "102",
                "conclusion": "fail",
                "failed_steps": ["Run unit tests"],
                "classification": DEFECT,
                "failing_test_ids": [UNIT_TEST_ID],
                "log_tail": f"FAILED {UNIT_TEST_ID} - assert 1 == 2",
            },
        ],
        "handed": [HYGIENE],
        "pending": [],
        "recorded_at": "2026-12-01T04:50:07Z",
    }


def test_spent_budget_logs_the_pending_checks_and_returns(context: FlowContext) -> None:
    fakes = Fakes(_status(_check(HYGIENE, "fail", "101"), _check(UNIT, "pending")), budget=20.0)

    record = fakes.settle(context)

    assert record["pending"] == [UNIT]
    assert any("still pending: Test - Unit" in line for line in context.logs)
    assert sum(fakes.sleeps) == pytest.approx(20.0)


MACOS_UNIT = "Test - Unit (macos-latest)"


def test_a_long_loop_budget_is_capped_so_a_queued_leg_never_holds_the_push(context: FlowContext) -> None:
    fakes = Fakes(_status(_check(HYGIENE, "fail", "101"), _check(MACOS_UNIT, "pending")), budget=1800.0)

    record = fakes.settle(context)

    assert sum(fakes.sleeps) == pytest.approx(FIXED_RUN_SETTLE_BUDGET_SECONDS)
    assert [entry["name"] for entry in record["checks"]] == [HYGIENE]
    assert record["pending"] == [MACOS_UNIT]
    assert any("settle budget (180s) spent" in line for line in context.logs)


def test_a_failure_completing_inside_the_window_is_recorded_beside_the_still_queued_leg(context: FlowContext) -> None:
    fakes = Fakes(
        _status(_check(HYGIENE, "fail", "101"), _check(UNIT, "pending"), _check(MACOS_UNIT, "pending")),
        _status(_check(HYGIENE, "fail", "101"), _check(UNIT, "pending"), _check(MACOS_UNIT, "pending")),
        _status(_check(HYGIENE, "fail", "101"), _check(UNIT, "fail", "102"), _check(MACOS_UNIT, "pending")),
        budget=1800.0,
    )

    record = fakes.settle(context)

    assert sum(fakes.sleeps) == pytest.approx(FIXED_RUN_SETTLE_BUDGET_SECONDS)
    assert [entry["name"] for entry in record["checks"]] == [HYGIENE, UNIT]
    assert record["pending"] == [MACOS_UNIT]


@pytest.mark.parametrize("budget", [20.0, 0.0])
def test_a_loop_budget_shorter_than_the_cap_is_kept(context: FlowContext, budget: float) -> None:
    fakes = Fakes(_status(_check(HYGIENE, "fail", "101"), _check(MACOS_UNIT, "pending")), budget=budget)

    record = fakes.settle(context)

    assert sum(fakes.sleeps) == pytest.approx(budget)
    assert record["pending"] == [MACOS_UNIT]


def test_a_status_not_from_github_records_nothing_and_never_probes(context: FlowContext) -> None:
    fakes = _two_failure_fakes()

    fakes.settle(context, {**PASS_STATUS, "source": "local"})

    assert (fakes.probes, fakes.sleeps, context.review_state) == (0, [], {})


def test_a_probe_that_does_not_reach_github_records_nothing(context: FlowContext) -> None:
    fakes = Fakes({"source": "unavailable", "pending": 0, "failed": 0, "checks": []})

    fakes.settle(context)

    assert context.review_state == {}
    assert any("did not reach GitHub" in line for line in context.logs)


def test_a_raising_probe_is_logged_and_never_escapes(context: FlowContext) -> None:
    fakes = Fakes()

    def broken_probe() -> dict[str, Any]:
        raise RuntimeError("gh exploded")

    fakes.settle(context, probe_ci=broken_probe)

    assert context.review_state == {}
    assert any("Pre-push CI settle failed (gh exploded); pushing anyway." in line for line in context.logs)


def test_a_raising_lookup_records_the_check_as_a_defect_without_steps(context: FlowContext) -> None:
    fakes = _two_failure_fakes()

    def broken_lookup(_check: dict[str, Any]) -> dict[str, Any] | None:
        raise RuntimeError("lookup exploded")

    checks = fakes.settle(context, detail_lookup=broken_lookup)["checks"]

    assert [(entry["failed_steps"], entry["classification"]) for entry in checks] == [([], DEFECT), ([], DEFECT)]


def test_each_failed_run_is_looked_up_once(context: FlowContext) -> None:
    fakes = _two_failure_fakes()

    fakes.settle(context)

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

    checks = fakes.settle(context, _status(_check(HYGIENE, "fail", "101")))["checks"]

    assert {entry["name"]: entry["classification"] for entry in checks} == {
        HYGIENE: DEFECT,
        "Timing": NOISE_TIMING,
        "Runner": NOISE_INFRA,
        "Cancelled": NOISE_CANCELLED,
    }
    assert fixed_run_handover(context, 2, _status()) == []


def test_handover_names_each_unseen_defect_with_run_and_failed_steps(context: FlowContext) -> None:
    _two_failure_fakes().settle(context)

    [row] = fixed_run_handover(context, 2, _status(_check(HYGIENE, "pass"), _check(UNIT, "pending")))

    assert (row.id, row.severity, row.path, row.line, row.reviewers) == ("FIND-CI-002-RUN", "important", "", None, ())
    assert f"Test - Unit (run 102; failed steps: Run unit tests; failing tests: {UNIT_TEST_ID})" in row.summary
    assert f"log tail:\nFAILED {UNIT_TEST_ID} - assert 1 == 2" in row.summary
    assert HYGIENE not in row.summary
    assert "without weakening, skipping or deleting" in row.recommendation


@pytest.mark.parametrize("unit_bucket", ["pass", "fail"])
def test_handover_skips_a_check_already_settled_on_the_current_head(context: FlowContext, unit_bucket: str) -> None:
    _two_failure_fakes().settle(context)

    assert fixed_run_handover(context, 2, _status(_check(UNIT, unit_bucket, "202"))) == []


def test_handover_is_empty_without_a_record(context: FlowContext) -> None:
    assert fixed_run_handover(context, 2, _status()) == []


def test_handover_tolerates_a_malformed_record(context: FlowContext) -> None:
    context.review_state.update({"last_fixed_head": FIXED_HEAD, "fixed_runs": {FIXED_HEAD: {"checks": "x"}}})

    assert fixed_run_handover(context, 2, _status()) == []


def test_a_handed_over_check_is_not_handed_again(context: FlowContext) -> None:
    _two_failure_fakes().settle(context)

    assert len(fixed_run_handover(context, 2, _status(_check(UNIT, "pending")))) == 1
    mark_handed_over(context)
    assert fixed_run_handover(context, 3, _status(_check(UNIT, "pending"))) == []
    assert context.review_state["fixed_runs"][FIXED_HEAD]["handed"] == [HYGIENE, UNIT]


def test_a_hand_over_no_pass_took_is_handed_again(context: FlowContext) -> None:
    _two_failure_fakes().settle(context)

    assert len(fixed_run_handover(context, 2, _status())) == 1

    assert context.review_state["fixed_runs"][FIXED_HEAD]["handed"] == [HYGIENE]
    assert len(fixed_run_handover(context, 3, _status())) == 1


def test_the_mark_keeps_the_record_the_hand_over_was_built_from(context: FlowContext) -> None:
    _two_failure_fakes().settle(context)
    fixed_run_handover(context, 2, _status())
    context.review_state["last_fixed_head"] = "c" * 40

    mark_handed_over(context)

    assert context.review_state["fixed_runs"][FIXED_HEAD]["handed"] == [HYGIENE, UNIT]
    mark_handed_over(context)
    assert context.review_state["fixed_runs"][FIXED_HEAD]["handed"] == [HYGIENE, UNIT]


def test_the_record_survives_a_checkpoint_round_trip(context: FlowContext) -> None:
    _two_failure_fakes().settle(context)

    restored = FlowContext.from_dict(json.loads(json.dumps(context.to_dict())))

    assert restored.review_state["fixed_runs"] == context.review_state["fixed_runs"]
    assert restored.review_state["last_fixed_head"] == FIXED_HEAD
    [row] = fixed_run_handover(restored, 2, _status())
    assert f"Test - Unit (run 102; failed steps: Run unit tests; failing tests: {UNIT_TEST_ID})" in row.summary
    assert f"log tail:\nFAILED {UNIT_TEST_ID} - assert 1 == 2" in row.summary


def _unit_entry(context: FlowContext) -> dict[str, Any]:
    checks = context.review_state["fixed_runs"][FIXED_HEAD]["checks"]
    return next(entry for entry in checks if entry["name"] == UNIT)


def test_a_long_log_keeps_a_bounded_tail_of_its_last_lines(context: FlowContext) -> None:
    lines = [f"line {index:03d} " + "x" * 80 for index in range(40)]
    log = "\n\n".join(lines) + "\n"

    _two_failure_fakes().settle(context, log_lookup=lambda _check: log)

    tail = _unit_entry(context)["log_tail"]
    assert len(tail) == fixed_run_failures._LOG_TAIL_CHARS
    assert tail.endswith(lines[-1])
    assert "line 014" not in tail
    assert "\n\n" not in tail


def test_a_secret_in_the_log_never_reaches_the_tail(context: FlowContext) -> None:
    token = "ghp_" + "A1b2C3d4" * 5
    log = f"FAILED {UNIT_TEST_ID} - auth\nAuthorization: token {token}\n"

    _two_failure_fakes().settle(context, log_lookup=lambda _check: log)

    entry = _unit_entry(context)
    assert entry["failing_test_ids"] == [UNIT_TEST_ID]
    assert token not in entry["log_tail"]
    assert token not in json.dumps(context.review_state)


def _raising_log_lookup(_check: dict[str, Any]) -> str | None:
    raise subprocess.TimeoutExpired(["gh"], 30.0)


@pytest.mark.parametrize("log_lookup", [_raising_log_lookup, lambda _check: None])
def test_an_unreadable_log_keeps_the_rest_of_the_record(context: FlowContext, log_lookup: Any) -> None:
    _two_failure_fakes().settle(context, log_lookup=log_lookup)

    entry = _unit_entry(context)
    assert (entry["failing_test_ids"], entry["log_tail"]) == ([], "")
    assert (entry["failed_steps"], entry["classification"]) == (["Run unit tests"], DEFECT)
    assert not any("settle failed" in line for line in context.logs)


class GhRuns:
    def __init__(self, *results: tuple[int, str]):
        self.results = list(results)
        self.argvs: list[list[str]] = []

    def __call__(self, argv: list[str], repo_dir: str, proxy_env: Any) -> subprocess.CompletedProcess[str]:
        self.argvs.append(argv)
        returncode, stdout = self.results.pop(0)
        return subprocess.CompletedProcess(argv, returncode, stdout, "")


def test_the_default_log_lookup_reads_the_job_log_named_in_the_link(monkeypatch: pytest.MonkeyPatch) -> None:
    runs = GhRuns((0, UNIT_LOG))
    monkeypatch.setattr(fixed_run_failures, "_run_gh", runs)

    log = gh_failed_log_lookup("/repo", {})({"name": UNIT, "link": "https://g/o/r/actions/runs/102/job/77"})

    assert log == UNIT_LOG
    assert runs.argvs == [["gh", "run", "view", "102", "--job", "77", "--log-failed"]]


def test_the_default_log_lookup_joins_the_job_logs_of_every_red_shard(monkeypatch: pytest.MonkeyPatch) -> None:
    set_up_log = "Unit\tCheckout\t2026-12-01T04:50:07Z fatal: no remote\n"
    runs = GhRuns((0, UNIT_LOG), (0, ""), (0, set_up_log))
    monkeypatch.setattr(fixed_run_failures, "_run_gh", runs)
    links = [f"https://g/o/r/actions/runs/102/job/{job}" for job in (77, 78, 79)]

    log = gh_failed_log_lookup("/repo", {})({"name": UNIT, "link": links[0], "red_shard_links": links})

    assert log == f"{set_up_log}\n{UNIT_LOG}"
    assert [argv[5] for argv in runs.argvs] == ["77", "78", "79"]


@pytest.mark.parametrize("job_result", [(1, ""), (0, "  \n")])
def test_the_default_log_lookup_falls_back_to_the_run_log(
    monkeypatch: pytest.MonkeyPatch, job_result: tuple[int, str]
) -> None:
    runs = GhRuns(job_result, (0, UNIT_LOG))
    monkeypatch.setattr(fixed_run_failures, "_run_gh", runs)

    log = gh_failed_log_lookup("/repo", {})({"name": UNIT, "link": "https://g/o/r/actions/runs/102/job/77"})

    assert log == UNIT_LOG
    assert runs.argvs[1] == ["gh", "run", "view", "102", "--log-failed"]


def test_the_default_log_lookup_without_a_job_or_run_id(monkeypatch: pytest.MonkeyPatch) -> None:
    runs = GhRuns((1, ""))
    monkeypatch.setattr(fixed_run_failures, "_run_gh", runs)
    lookup = gh_failed_log_lookup("/repo", {})

    assert lookup({"name": UNIT, "link": ""}) is None
    assert lookup({"name": UNIT, "link": "https://g/o/r/actions/runs/102"}) is None
    assert runs.argvs == [["gh", "run", "view", "102", "--log-failed"]]


def test_an_older_record_without_log_evidence_still_hands_over(context: FlowContext) -> None:
    entry = {"name": UNIT, "run_id": "102", "conclusion": "fail", "failed_steps": ["Run"], "classification": DEFECT}
    record = {"checks": [entry], "handed": [], "pending": [], "recorded_at": "2026-12-01T00:00:00Z"}
    context.review_state.update({"fixed_runs": {FIXED_HEAD: record}, "last_fixed_head": FIXED_HEAD})

    [row] = fixed_run_handover(context, 2, _status())

    assert "Test - Unit (run 102; failed steps: Run)." in row.summary
    assert "log tail" not in row.summary
