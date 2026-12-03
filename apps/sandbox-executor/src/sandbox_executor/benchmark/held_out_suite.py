from __future__ import annotations

from collections.abc import Callable, Mapping
from types import MappingProxyType

from sandbox_executor.benchmark.pass_at_1 import (
    BenchmarkTask,
    Clock,
    PassAtOneReport,
    run_pass_at_1,
    utc_now,
)
from sandbox_executor.credential_redactor import CredentialRedactor
from sandbox_executor.plan_ev_sync import PlanMetrics, rounded_plan_ev
from sandbox_executor.redaction import redact_url_value
from sandbox_executor.review_ensemble import (
    ConsensusVerdict,
    ReviewCounts,
    ReviewerResult,
    ReviewerStatus,
    ReviewerVerdict,
    decide_consensus,
)
from sandbox_executor.touch_set import parse_touch_set_section, score_touch_set

TaskHandler = Callable[[BenchmarkTask], str]

HELD_OUT_TASKS: tuple[BenchmarkTask, ...] = (
    BenchmarkTask(
        task_id="ev-negative-high-cost",
        prompt="Compute rounded_plan_ev for a high-cost, high-entropy plan with ev_lambda=0.3 and ev_mu=0.5.",
        expected="-5.1000",
    ),
    BenchmarkTask(
        task_id="ev-positive-nominal",
        prompt="Compute rounded_plan_ev for a nominal positive-EV plan with ev_lambda=0.3 and ev_mu=0.5.",
        expected="48.4100",
    ),
    BenchmarkTask(
        task_id="redaction-api-token",
        prompt="Redact a synthetic API key token with CredentialRedactor.redact_text.",
        expected="token=[REDACTED_SECRET]",
    ),
    BenchmarkTask(
        task_id="redaction-url-credentials",
        prompt="Redact embedded URL userinfo credentials with redact_url_value.",
        expected="https://*******@example.com/repo.git",
    ),
    BenchmarkTask(
        task_id="review-consensus-approved",
        prompt="Evaluate review ensemble consensus when all reviewers approve with green CI and mergeable PR.",
        expected=ConsensusVerdict.APPROVED.value,
    ),
    BenchmarkTask(
        task_id="review-consensus-blocked",
        prompt="Evaluate review ensemble consensus for a nit finding, unknown CI state, and a failed reviewer.",
        expected=(
            f"{ConsensusVerdict.CHANGES_REQUESTED.value},"
            f"{ConsensusVerdict.CHANGES_REQUESTED.value},"
            f"{ConsensusVerdict.FAILED.value}"
        ),
    ),
    BenchmarkTask(
        task_id="touch-set-parse-filters-metadata",
        prompt="Parse a markdown Touch Set section ignoring fenced code blocks and metadata paths.",
        expected="apps/sandbox-executor/src/a.py,apps/sandbox-executor/tests/test_a.py",
    ),
    BenchmarkTask(
        task_id="touch-set-score-precision-recall",
        prompt="Score a touch set against changed files to compute precision, recall, and unpredicted paths.",
        expected="precision=0.50;recall=0.50;unpredicted=src/c.py",
    ),
)


def _eval_ev_negative_high_cost(_task: BenchmarkTask) -> str:
    metrics = PlanMetrics(p_success=0.4, impact=20.0, learning_value=1.0, entropy=12.0, cost=10.0)
    return f"{rounded_plan_ev(metrics, ev_lambda=0.3, ev_mu=0.5):.4f}"


def _eval_ev_positive_nominal(_task: BenchmarkTask) -> str:
    metrics = PlanMetrics(p_success=0.86, impact=65.0, learning_value=3.0, entropy=3.3, cost=8.0)
    return f"{rounded_plan_ev(metrics, ev_lambda=0.3, ev_mu=0.5):.4f}"


def _eval_redaction_api_token(_task: BenchmarkTask) -> str:
    synthetic_secret = "sk-" + "test0" * 5
    return CredentialRedactor.redact_text(f"token={synthetic_secret}")


def _eval_redaction_url_credentials(_task: BenchmarkTask) -> str:
    synthetic_url = "https://" + "user:pass123" + "@example.com/repo.git"
    return redact_url_value(synthetic_url)


def _approved_reviewer(index: int) -> ReviewerResult:
    return ReviewerResult(
        index=index,
        agent="stub-agent",
        model="stub-model",
        status=ReviewerStatus.COMPLETED,
        verdict=ReviewerVerdict.APPROVED,
        counts=ReviewCounts(),
        findings=(),
        report_path=f"tmp/review/iter-1/reviewer-{index}/report.md",
    )


def _eval_review_consensus_approved(_task: BenchmarkTask) -> str:
    results = (_approved_reviewer(1), _approved_reviewer(2))
    verdict = decide_consensus(results, configured_size=2, mergeable=True, ci_green=True)
    return verdict.value


def _eval_review_consensus_blocked(_task: BenchmarkTask) -> str:
    objecting = ReviewerResult(
        index=2,
        agent="stub-agent",
        model="stub-model",
        status=ReviewerStatus.COMPLETED,
        verdict=ReviewerVerdict.CHANGES_REQUESTED,
        counts=ReviewCounts(nit=1),
        findings=(),
        report_path="tmp/review/iter-1/reviewer-2/report.md",
    )
    failed = ReviewerResult.failed(
        index=2,
        agent="stub-agent",
        model="stub-model",
        report_path="tmp/review/iter-1/reviewer-2/report.md",
        reason="timeout",
    )
    verdict_with_finding = decide_consensus(
        (_approved_reviewer(1), objecting),
        configured_size=2,
        mergeable=True,
        ci_green=True,
    )
    verdict_unknown_ci = decide_consensus(
        (_approved_reviewer(1), _approved_reviewer(2)),
        configured_size=2,
        mergeable=True,
        ci_green=None,
    )
    verdict_failed = decide_consensus(
        (_approved_reviewer(1), failed),
        configured_size=2,
        mergeable=True,
        ci_green=True,
    )
    return f"{verdict_with_finding.value},{verdict_unknown_ci.value},{verdict_failed.value}"


def _eval_touch_set_parse_filters_metadata(_task: BenchmarkTask) -> str:
    plan_markdown = "\n".join(
        (
            "## Touch Set",
            "```markdown",
            "- `apps/sandbox-executor/src/ignored.py`",
            "```",
            "- `plans/example/P-1.md`",
            "- `holon-knowledge/ledger/plans.jsonl`",
            "- `apps/sandbox-executor/src/a.py`",
            "- `apps/sandbox-executor/tests/test_a.py`",
        )
    )
    parsed = parse_touch_set_section(plan_markdown)
    if parsed is None:
        return ""
    return ",".join(entry.path for entry in parsed.entries)


def _eval_touch_set_score_precision_recall(_task: BenchmarkTask) -> str:
    parsed = parse_touch_set_section("## Touch Set\n- `src/a.py`\n- `src/b.py`\n")
    if parsed is None:
        return ""
    score = score_touch_set(parsed, ["src/a.py", "src/c.py", "plans/P-1.md"])
    if score.precision is None or score.recall is None:
        return ""
    unpredicted = ",".join(score.unpredicted_paths)
    return f"precision={score.precision:.2f};recall={score.recall:.2f};unpredicted={unpredicted}"


_TASK_HANDLERS: Mapping[str, TaskHandler] = MappingProxyType(
    {
        "ev-negative-high-cost": _eval_ev_negative_high_cost,
        "ev-positive-nominal": _eval_ev_positive_nominal,
        "redaction-api-token": _eval_redaction_api_token,
        "redaction-url-credentials": _eval_redaction_url_credentials,
        "review-consensus-approved": _eval_review_consensus_approved,
        "review-consensus-blocked": _eval_review_consensus_blocked,
        "touch-set-parse-filters-metadata": _eval_touch_set_parse_filters_metadata,
        "touch-set-score-precision-recall": _eval_touch_set_score_precision_recall,
    }
)


def evaluate_held_out_task(task: BenchmarkTask) -> bool:
    handler = _TASK_HANDLERS.get(task.task_id)
    if handler is None:
        return False
    return handler(task) == task.expected


def run_held_out_suite(commit_sha: str, clock: Clock = utc_now) -> PassAtOneReport:
    missing = [task.task_id for task in HELD_OUT_TASKS if task.task_id not in _TASK_HANDLERS]
    if missing:
        raise RuntimeError(f"held-out suite missing handlers for: {', '.join(missing)}")
    return run_pass_at_1(HELD_OUT_TASKS, evaluate_held_out_task, commit_sha, clock=clock)
