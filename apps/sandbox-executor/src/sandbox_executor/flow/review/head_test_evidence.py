from __future__ import annotations

import re
import subprocess
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from sandbox_executor.entrypoint.test_measurement import (
    TestMeasurement,
    checkout_identity,
    is_doc_or_record_only,
    record_finished_run,
)
from sandbox_executor.flow.review.local_test_excerpt import _pre_existing_detail
from sandbox_executor.flow.test_evidence import _recorded_failed_names
from sandbox_executor.last_test_run import KIND_STAGE_3, SuiteRun, record_suite_run
from sandbox_executor.resolver_evidence import names_checked_code

TEST_SOURCE_STAGE_3 = "stage_3"
TEST_SOURCE_CI_HEAD = "ci_head"
TEST_SOURCE_REVIEW_LOCAL = "review_local"
TEST_SOURCE_RESOLVER_EVIDENCE = "resolver_evidence"
TEST_SOURCE_CI = "ci"
_CI_WAIT_EXHAUSTED_KEY = "ci_wait_exhausted"
_paths_needing_a_test = is_doc_or_record_only


@dataclass(frozen=True)
class _MeasurementWithOutput(TestMeasurement):
    full_output: str = ""


@dataclass(frozen=True)
class _LocalTestOutcome:
    rate: float | None
    failed: bool
    measurement: TestMeasurement


def _record_tree_run(worktree: str, result: subprocess.CompletedProcess[str]) -> None:
    output = "\n".join(part for part in (result.stderr, result.stdout) if part)
    record_finished_run(checkout_identity(worktree), result.returncode == 0, output)


def _record_diagnosed_run(repo_dir: str, outcome: Any, failed: bool) -> None:
    if outcome is None or not outcome.failing_ids or outcome.measurement.run_error:
        return
    # why: the diagnosis decides, so its last re-run neither retires the names of a head it blocks nor keeps the rest.
    checkout, ids = checkout_identity(repo_dir), outcome.failing_ids
    judged = SuiteRun(checkout.kind, checkout.target, checkout.base, not failed, ids if failed else (), ids)
    record_suite_run(judged)


def _record_stage_3_failure(head: str, stage_3: Mapping[str, Any], failed: bool) -> None:
    if not failed:
        return
    stored = _recorded_failed_names(stage_3.get("test_failed_names")) or {"names": [], "omitted": 0}
    names, omitted = tuple(stored["names"]), stored["omitted"]
    record_suite_run(SuiteRun(KIND_STAGE_3, head, head, False, names, full_suite=True, omitted=omitted))


def _failed(measurement: TestMeasurement) -> bool:
    # why: an unrunnable run is unmeasured, not failed.
    if measurement.run_error:
        return False
    return measurement.exit_code != 0 or (measurement.rate is not None and measurement.rate < 1.0)


def _measured_failed(settled: Any, measurement: TestMeasurement, pre_existing: dict[str, Any], head: str) -> bool:
    if settled is None:
        return False if head in pre_existing else _failed(measurement)
    # why: a background result is judged by its verdict alone, so a pre-existing class neither exempts nor labels it.
    pre_existing.pop(head, None)
    return not settled.passed


@dataclass(frozen=True)
class HeadEvidenceDecisionInput:
    ci_status: dict[str, Any]
    stage_3_evidence: tuple[float | None, bool]
    stage_3_head: str
    current_head: str
    pr_head_sha: str | None = None
    resolver_heads: frozenset[str] = frozenset()
    background_current: bool = False


def _is_ci_head_passing(ci_status: dict[str, Any], current_head: str, pr_head_sha: str | None) -> bool:
    if ci_status.get("source") != "github_cli":
        return False
    if not current_head or not pr_head_sha or current_head != pr_head_sha:
        return False
    if not ci_status.get("all_passed"):
        return False
    return ci_status.get("pending", 0) == 0


def _is_ci_head_pending_undecided(ci_status: dict[str, Any], current_head: str, pr_head_sha: str | None) -> bool:
    if ci_status.get("source") != "github_cli":
        return False
    if not current_head or not pr_head_sha or current_head != pr_head_sha:
        return False
    # why: pending is a scheduling state, not evidence; the loop's bounded wait marks the bound spent.
    return ci_status.get("pending", 0) > 0 and ci_status.get("failed", 0) == 0


def _is_stage_3_measured(stage_3_evidence: tuple[float | None, bool], stage_3_head: str, current_head: str) -> bool:
    rate, failed = stage_3_evidence
    if rate is None and not failed:
        return False
    return bool(stage_3_head) and current_head == stage_3_head


def _needs_pr_head(ci_status: dict[str, Any], current_head: str, resolver_heads: frozenset[str] | set[str]) -> bool:
    if not current_head or current_head in resolver_heads:
        return False
    if ci_status.get("source") != "github_cli":
        return False
    if ci_status.get("pending", 0) > 0 and ci_status.get("failed", 0) == 0:
        return True
    return bool(ci_status.get("all_passed")) and ci_status.get("pending", 0) == 0


def _attach_local_counts(ci_status: dict[str, Any], outcome: _LocalTestOutcome) -> None:
    m = outcome.measurement
    ci_status["test_counts"] = {"passed": m.passed, "failed": m.failed, "errored": m.errored}
    if m.run_error:
        ci_status["test_run_error"] = m.run_error


def _attach_stage_3_counts(ci_status: dict[str, Any], stage_3: dict[str, Any] | None) -> None:
    if stage_3 and (stage_3.get("test_pass_rate") is not None or stage_3.get("test_run_error")):
        ci_status["test_counts"] = {
            "passed": stage_3.get("tests_passed"),
            "failed": stage_3.get("tests_failed"),
            "errored": stage_3.get("tests_errored"),
        }


def attach_stage_3_evidence(
    ci_status: dict[str, Any], stage_3: dict[str, Any], evidence: tuple[float | None, bool], pre_existing: list[str]
) -> str:
    rate, failed = evidence
    _attach_stage_3_counts(ci_status, stage_3)
    if not pre_existing:
        return f"rate {rate}, failed={failed}"
    ci_status["pre_existing_test_failures"] = list(pre_existing)
    return _pre_existing_detail(rate, pre_existing)


def _attach_failure_outcome(
    blocked_classifications: Collection[str],
    ci_status: dict[str, Any],
    outcome: Any,
    *,
    checkpoint_path: str | None = None,
) -> None:
    if outcome is None:
        return
    payload: dict[str, Any] = {
        "classification": outcome.classification,
        "status": outcome.status,
        "failing_ids": list(outcome.failing_ids),
        "excerpts": dict(outcome.excerpts),
        "signature": outcome.signature,
        "rows": [row.get("action_id") for row in outcome.rows],
    }
    if outcome.status == "blocked" and outcome.classification in blocked_classifications:
        payload["blocked_evidence"] = outcome.evidence_text
    if outcome.parked and (record := outcome.parked_record()) is not None:
        record["checkpoint_path"] = record.get("checkpoint_path") or checkpoint_path
        payload["blocked_on"] = record["blocked_on"]
        payload["parked_record"] = record
    ci_status["test_failure"] = payload


class PrHeadLookup:
    def __init__(self, read: Callable[[str], str | None], target: str) -> None:
        self._read = read
        self._target = target
        self._matched: dict[str, str | None] = {}

    def __call__(self, local_head: str) -> str | None:
        if local_head and self._matched.get(local_head) == local_head:
            return local_head
        # why: only a lookup matched to the local head is cached, so stale or failed lookups retry.
        if (sha := self._read(self._target)) == local_head and local_head:
            self._matched[local_head] = sha
        return sha


def require_green_head_ci(ci_status: dict[str, Any], current_head: str, pr_head_sha: str | None) -> None:
    # why: a pass judged from re-runs of the failing ids never stands in for green CI checks of this head.
    if ci_status.get("all_passed") and not _is_ci_head_passing(ci_status, current_head, pr_head_sha):
        ci_status["measured"] = False


def choose_evidence(inp: HeadEvidenceDecisionInput) -> str:
    current_head = inp.current_head
    # why: the background suite run of this code state gates it even over green CI, so a pending run is waited for.
    if current_head and inp.background_current:
        return TEST_SOURCE_REVIEW_LOCAL

    if current_head and current_head in inp.resolver_heads:
        return TEST_SOURCE_RESOLVER_EVIDENCE

    if _is_ci_head_passing(inp.ci_status, current_head, inp.pr_head_sha):
        return TEST_SOURCE_CI_HEAD

    # why: after the loop's bounded wait the bound is spent, so a still-pending head takes the host-run fallback
    # why: even when measured stage-3 evidence exists; before the wait, pending just falls through to stage-3.
    if _is_ci_head_pending_undecided(inp.ci_status, current_head, inp.pr_head_sha) and bool(
        inp.ci_status.get(_CI_WAIT_EXHAUSTED_KEY)
    ):
        return TEST_SOURCE_REVIEW_LOCAL

    if _is_stage_3_measured(inp.stage_3_evidence, inp.stage_3_head, current_head):
        return TEST_SOURCE_STAGE_3

    return TEST_SOURCE_REVIEW_LOCAL


def stage_3_pre_existing_ids(stage_3: Mapping[str, Any], pre_existing_classification: str) -> list[str]:
    ids = stage_3.get("test_pre_existing_failures")
    failed, errored = stage_3.get("tests_failed"), stage_3.get("tests_errored")
    if stage_3.get("test_failure_classification") != pre_existing_classification:
        return []
    if not isinstance(ids, list) or not ids or not all(isinstance(test_id, str) and test_id for test_id in ids):
        return []
    if not isinstance(failed, int) or isinstance(failed, bool):
        return []
    if not isinstance(errored, int) or isinstance(errored, bool):
        return []
    if failed + errored != len(ids):
        return []
    return list(ids)


def head_pre_existing_ids(
    repo_dir: str, loop: Any, outcome: Any, untouched: Callable[[str, str, str, tuple[str, ...], Any], bool]
) -> tuple[str, ...]:
    base_rerun = getattr(getattr(loop, "ports", None), "base_rerun", None)
    target_ref = getattr(base_rerun, "target_ref", None) or "main"
    failing_ids = outcome.failing_ids
    if not untouched(repo_dir, target_ref, outcome.classification, failing_ids, outcome.diagnosis):
        return ()
    failed, errored = outcome.measurement.failed, outcome.measurement.errored
    if failed is None or errored is None or failed + errored != len(failing_ids):
        return ()
    return failing_ids


def _discard_stale_github_pass(ci_status: dict[str, Any], source: str | None = None) -> None:
    if source is not None and source not in (TEST_SOURCE_STAGE_3, TEST_SOURCE_REVIEW_LOCAL):
        return
    if (
        ci_status.get("source") == "github_cli"
        and ci_status.get("all_passed")
        and not ci_status.get("pending", 0)
        and not ci_status.get("failed", 0)
    ):
        ci_status.update(
            source="local_tests",
            total=1,
            passed=1,
            failed=0,
            pending=0,
            skipped=0,
            all_passed=True,
            checks=[{"name": "local_tests", "bucket": "pass", "state": "SUCCESS"}],
        )


def _attribute_test_source(
    ci_status: dict[str, Any], stage_3: dict[str, Any] | None, review_local: _LocalTestOutcome | None
) -> None:
    if ci_status.get("source") == "github_cli":
        ci_status["test_source"] = TEST_SOURCE_CI
        return
    if review_local is not None:
        ci_status["test_source"] = TEST_SOURCE_REVIEW_LOCAL
        _attach_local_counts(ci_status, review_local)
    elif stage_3 and (stage_3.get("test_pass_rate") is not None or stage_3.get("test_run_error")):
        ci_status["test_source"] = TEST_SOURCE_STAGE_3
        _attach_stage_3_counts(ci_status, stage_3)


def has_pass_marker(text: str) -> bool:
    clean = text.lower()
    if re.search(r"\b(?:not|0)\s+passed\b", clean) or re.search(r"\b[1-9]\d*\s+(?:failed|errors?|errored)\b", clean):
        return False
    return bool(re.search(r"\bpassed\b", clean) or re.search(r"(?<!\d)0 failed\b", clean))


def _has_passing_ci_rejection(dispositions: Sequence[Any]) -> bool:
    for disp in dispositions:
        fallback = disp if isinstance(disp, dict) else {}
        ev = str(getattr(disp, "evidence", None) or fallback.get("evidence") or "")
        disp_id = str(getattr(disp, "id", None) or fallback.get("id") or "")
        disposition = str(getattr(disp, "disposition", None) or fallback.get("disposition") or "")
        if (
            disp_id.startswith("FIND-CI")
            and disposition == "rejected"
            and names_checked_code(ev)
            and has_pass_marker(ev)
        ):
            return True
    return False
