import os
import sys
from typing import Any

import sandbox_executor.entrypoint.executor.seams as seams
from sandbox_executor.entrypoint.agent_output_block import get_agent_log_byte_budget
from sandbox_executor.entrypoint.execution_args import _parse_review_finding_ids, _parse_review_iteration
from sandbox_executor.entrypoint.executor.commands import is_action_logging_enabled
from sandbox_executor.env_resolve import env_value
from sandbox_executor.ledger import (
    ActionRecord,
    extract_action_provenance_from_commit,
    generate_action_id,
    suppress_ledger_failures,
)
from sandbox_executor.redaction import redact_agent_secrets, redact_then_truncate

_DEFAULT_ACTION_ORIGIN = "initial_implementation"
_ERROR_CONTEXT_MAX_CHARS = 500


def _combine_output_streams(stdout: str, stderr: str) -> str:
    if stdout and stderr:
        return f"{stdout}\n{stderr}" if not stdout.endswith("\n") else f"{stdout}{stderr}"
    return stdout or stderr


class AgentOutputRecorder:
    def __init__(self, run: Any) -> None:
        self._run = run

    def _merge_commit_provenance(self) -> None:
        run = self._run
        extracted_prov = extract_action_provenance_from_commit(repo_dir=run.repo_dir, commit_ref="HEAD")
        if extracted_prov.get("action_origin") == _DEFAULT_ACTION_ORIGIN:
            return
        run.action_origin = extracted_prov["action_origin"]
        run.review_severity = extracted_prov.get("review_severity") or run.review_severity
        run.review_iteration = (
            extracted_prov.get("review_iteration") if run.review_iteration is None else run.review_iteration
        )
        run.review_finding_ids = extracted_prov.get("review_finding_ids") or run.review_finding_ids

    def resolve_action_provenance(self) -> None:
        run = self._run
        intent_data = run.intent_data
        run.action_origin = (
            env_value("HOLON_ACTION_ORIGIN")
            or (intent_data.get("action_origin") or intent_data.get("origin") if intent_data else None)
            or _DEFAULT_ACTION_ORIGIN
        )
        run.review_severity = env_value("HOLON_REVIEW_SEVERITY") or (
            intent_data.get("review_severity") if intent_data else None
        )
        run.review_iteration = _parse_review_iteration(
            env_value("HOLON_REVIEW_ITERATION") or (intent_data.get("review_iteration") if intent_data else None)
        )
        run.review_finding_ids = _parse_review_finding_ids(
            env_value("HOLON_REVIEW_FINDING_IDS") or (intent_data.get("review_finding_ids") if intent_data else None)
        )
        if run.action_origin == _DEFAULT_ACTION_ORIGIN:
            self._merge_commit_provenance()

    def record_agent_action(self) -> None:
        run = self._run
        if not is_action_logging_enabled(run.intent_data):
            return
        res = run.agent_result
        agent_name, model_name = run.args.agent_name, run.args.model_name
        with suppress_ledger_failures():
            os.makedirs(run.ledger_dir, exist_ok=True)
            seams.append_action_record(
                run.executions_ledger,
                ActionRecord(
                    action_id=generate_action_id(),
                    execution_id=run.exec_id,
                    event_type="command_execution",
                    action=f"Executed agent {agent_name} with model {model_name}",
                    category="code",
                    labels=["agent", agent_name, "execution"],
                    target=f"{agent_name}:{model_name}",
                    outcome="success" if run.exec_status == "success" else "failure",
                    error_context=(
                        redact_then_truncate(res.stderr, _ERROR_CONTEXT_MAX_CHARS) if res.returncode != 0 else None
                    ),
                    action_origin=run.action_origin,
                    review_severity=run.review_severity,
                    review_iteration=run.review_iteration,
                    review_finding_ids=run.review_finding_ids,
                ),
            )

    def capture_agent_output(self) -> None:
        run = self._run
        res = run.agent_result
        try:
            combined = _combine_output_streams(res.stdout or "", res.stderr or "")
            max_bytes = get_agent_log_byte_budget()
            run.agent_output_text, run.agent_output_truncated, _dropped = seams.prepare_agent_output_block(
                combined, max_bytes
            )
            run.agent_output_bytes = len(run.agent_output_text.encode("utf-8"))
        except Exception as e:
            print(f"Warning: Failed to capture agent output: {redact_agent_secrets(str(e))}", file=sys.stderr)
            run.agent_output_text = ""
            run.agent_output_truncated = False
            run.agent_output_bytes = 0
