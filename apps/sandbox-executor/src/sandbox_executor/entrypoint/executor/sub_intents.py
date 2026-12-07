import json
import os
import sys
from datetime import UTC, datetime
from typing import Any

import sandbox_executor.entrypoint.executor.seams as seams
from sandbox_executor.decomposition_rule import (
    DECISION_DECOMPOSED,
    DECISION_EXECUTE,
    DecompositionDecision,
    InvalidPlanDecisionError,
    should_decompose,
)
from sandbox_executor.entrypoint.executor.commands import is_action_logging_enabled
from sandbox_executor.ledger import ActionRecord, generate_action_id, suppress_ledger_failures
from sandbox_executor.ledger.fragments import ledger_commit_paths

_LEDGER_DIR_REL = "holon-knowledge/ledger"
_DEFAULT_ACTION_ORIGIN = "initial_implementation"


def _recorded_decision(
    plan_data: dict[str, Any], plan_content: str, intent_data: dict[str, Any] | None
) -> DecompositionDecision:
    try:
        recorded = DecompositionDecision.from_plan_row(plan_data)
    except InvalidPlanDecisionError as exc:
        print(
            f"Error: the plan row of {plan_data.get('plan_id')} records an invalid decomposition decision: {exc}",
            file=sys.stderr,
        )
        sys.exit(1)
    return recorded if recorded is not None else should_decompose(plan_data, plan_content, intent_data)


class SubIntentRecorder:
    def __init__(self, run: Any) -> None:
        self._run = run

    def record_decision(self) -> bool:
        run = self._run
        run.timestamp_str = datetime.now(UTC).isoformat()
        run.ledger_dir = os.path.join(run.repo_dir, _LEDGER_DIR_REL)
        os.makedirs(run.ledger_dir, exist_ok=True)

        run._decision = _recorded_decision(run.plan_data, run.plan_content, run.intent_data)
        if run.decision.decision == DECISION_EXECUTE:
            return False
        self._record_non_execute_row(run.decision)
        return True

    def _record_non_execute_row(self, decision: DecompositionDecision) -> None:
        run = self._run
        run.exec_entry = {
            "entry_type": "summary",
            "execution_id": run.exec_id,
            "plan_branch": run.plan_branch,
            "agent": run.args.agent_name,
            "agent_version": run.runner.get_version(),
            "model": run.args.model_name,
            "status": decision.decision,
            "entropy": decision.entropy,
            "entropy_budget": decision.entropy_budget,
            "created_at": run.timestamp_str,
        }
        action_text = self._describe_non_execute_decision(decision)
        with seams.atomic_ledger_append(run.executions_ledger) as ef:
            ef.write(json.dumps(run.exec_entry) + "\n")

        if is_action_logging_enabled(run.intent_data):
            with suppress_ledger_failures():
                seams.append_action_record(
                    run.executions_ledger,
                    ActionRecord(
                        action_id=generate_action_id(),
                        execution_id=run.exec_id,
                        event_type="plan_decomposition",
                        action=action_text,
                        category="config",
                        labels=["decomposition", "workflow"],
                        target=run.plan_branch,
                        outcome="success" if decision.decision == DECISION_DECOMPOSED else "failure",
                        action_origin=_DEFAULT_ACTION_ORIGIN,
                    ),
                )

        run.repo.add(ledger_commit_paths(run.repo_dir, "executions.jsonl"))

    def _describe_non_execute_decision(self, decision: DecompositionDecision) -> str:
        run = self._run
        plan_branch = run.plan_branch
        if decision.decision == DECISION_DECOMPOSED:
            count = len(decision.sub_intents)
            print(f"The plan records an explicit sub-intent list of {count} item(s); referring to it.")
            # why: the plan row is the only record of the sub-intent list; this summary refers to it, never copies it
            run.exec_entry["plan_decision"] = {
                "plan_id": run.plan_data.get("plan_id"),
                "plan_branch": plan_branch,
                "decision": DECISION_DECOMPOSED,
                "sub_intent_count": count,
            }
            run.exec_entry["summary"] = (
                f"The plan {plan_branch} records {count} sub-intent(s); the flow runs each one through the full "
                "pipeline."
            )
            run.commit_msg = f"execute: the plan {plan_branch} records {count} sub-intent(s)"
            return f"The plan {plan_branch} records {count} sub-intent(s)"
        run.exec_entry["summary"] = (
            f"Plan entropy {decision.entropy} exceeds the entropy budget {decision.entropy_budget} and the "
            "plan lists no sub-intent list; the plan was not executed."
        )
        print(run.exec_entry["summary"])
        run.commit_msg = f"execute: plan {plan_branch} is over its entropy budget"
        return f"Refused over-budget plan {plan_branch}"
