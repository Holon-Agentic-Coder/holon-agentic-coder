import json
import logging
import os
import sys
from datetime import UTC, datetime
from typing import Any

import sandbox_executor.entrypoint.executor.seams as seams
from sandbox_executor.artefacts import ArtefactReport
from sandbox_executor.budgets import BudgetBreach
from sandbox_executor.entrypoint.empty_diff_excerpt import report_empty_diff_output
from sandbox_executor.entrypoint.execution_workspace import format_skipped_scratch_message, unstage_sidecar_scratch
from sandbox_executor.entrypoint.executor.commands import _entrypoint_git_runner, is_action_logging_enabled
from sandbox_executor.entrypoint.executor.criterion_proof import run_criterion_proof, with_criterion_proof_fields
from sandbox_executor.entrypoint.executor.failure_cause import execution_failure_cause
from sandbox_executor.entrypoint.executor.oom_reason import container_oom_cause
from sandbox_executor.entrypoint.executor.repair import _configure_executor_identity, _probe_git_repo, _repair_git_repo
from sandbox_executor.entrypoint.executor.self_check import run_self_check
from sandbox_executor.entrypoint.executor.self_check_test_runs import measured_and_self_check_fields
from sandbox_executor.entrypoint.executor_test_run import FixRunner
from sandbox_executor.git import GitRepository
from sandbox_executor.ledger import (
    ActionRecord,
    LedgerRewriteError,
    format_commit_trailers,
    generate_action_id,
    suppress_ledger_failures,
)
from sandbox_executor.ledger.fragments import PENDING_EXCLUDE_PATHSPEC
from sandbox_executor.redaction import redact_agent_secrets
from sandbox_executor.turns import AuthoringOutcome, TokenUsage, ToolCallStats

_DEFAULT_ACTION_ORIGIN = "initial_implementation"
_FAILURE_REASON_DIFF_UNVERIFIED = "diff_unverified"
_LEDGER_REVISION = 1
_MAX_ACTION_TARGET_MD_FILES = 3


def classify_execution_outcome(outcome: AuthoringOutcome) -> tuple[str, str, BudgetBreach | None, str]:
    first = outcome.first
    report = outcome.report
    if first.breach is not None:
        effective_breach = outcome.budget_failure or first.breach
        if outcome.follow_up == "resume" and outcome.budget_failure is not None:
            reason = "resume did not recover"
        else:
            reason = "the implementation turn did not finish (partial code and execution notes salvaged)"
        return "failure", f"Plan execution stopped: {effective_breach.describe()}; {reason}", effective_breach, reason
    if outcome.breach is not None:
        print(
            f"WARNING: the notes-only follow-up turn stopped ({outcome.breach.describe()}); the implementation turn "
            "finished, so the code changes are kept and the notes are reported as they are.",
            file=sys.stderr,
        )
    if first.returncode == 0:
        return "success", "Plan executed successfully", None, ""
    if first.truncated and report is not None and report.complete:
        print(
            f"Info: agent exited with code {first.returncode} (stop reason: {first.stop_reason}) after writing "
            "complete execution notes; treating the exit status as informational."
        )
        return "success", "Plan executed successfully", None, ""
    failure_cause = container_oom_cause(first.returncode) or execution_failure_cause(first, datetime.now(UTC))
    cause_suffix = f" ({failure_cause})" if failure_cause else ""
    return "failure", f"Plan execution failed with exit code {first.returncode}{cause_suffix}", None, ""


def finalise_execution_notes(notes_path: str, report: ArtefactReport | None) -> bool:
    if report is not None and report.exists:
        if not report.usable or report.missing_sections:
            print(f"WARNING: {report.describe()}", file=sys.stderr)
        return report.usable
    print(
        f"WARNING: agent did not write executions/{os.path.basename(notes_path)}; the execution ledger summary "
        "records execution_notes_valid=false and only the size of the agent output (agent_output_bytes), not its text.",
        file=sys.stderr,
    )
    return False


def _salvage_pathspec(notes_rel: str) -> list[str]:
    ledger_exclude = f":(exclude){seams.EXECUTIONS_LEDGER_REL}"
    return ["--", ".", ledger_exclude, PENDING_EXCLUDE_PATHSPEC, f":(exclude){notes_rel}"]


def _salvage_partial_work(
    repo_dir: str, exec_id: str, plan_branch: str, notes_rel: str, diff_base: str | None
) -> str | None:
    repo = GitRepository(repo_dir, runner=seams.run_cmd)
    repo.add(_salvage_pathspec(notes_rel), all_files=True, check=False)
    if skipped := unstage_sidecar_scratch(repo):
        print(format_skipped_scratch_message(skipped), file=sys.stderr)
    staged = repo.diff(cached=True, quiet=True)
    if staged.returncode != 0:
        _configure_executor_identity(repo_dir)
        commit = repo.commit(f"execute: {exec_id} partial work (failed) for plan {plan_branch}", check=False)
        if commit.returncode != 0:
            left = repo.diff("--name-only", cached=True).stdout or ""
            print(
                "Warning: could not commit the partial work; these files are left uncommitted: "
                f"{redact_agent_secrets(', '.join(left.split()))}; reason: "
                f"{redact_agent_secrets((commit.stderr or commit.stdout or '').strip())}",
                file=sys.stderr,
            )
            repo.reset(None, *_salvage_pathspec(notes_rel))
    head = repo.rev_parse("HEAD")
    sha = (head.stdout or "").strip() if head.returncode == 0 else ""
    return sha if sha and sha != diff_base else None


class WorkChecker:
    def __init__(self, run: Any) -> None:
        self._run = run

    def check_work(self) -> None:
        run = self._run
        run.notes_valid = finalise_execution_notes(run.notes_path, run.notes_report)
        self._require_healthy_repo()
        self._guard_empty_diff()
        self_check_fields = run_self_check(run, record_base_test_runs=True) if run.exec_status == "success" else {}
        proof_fields = run_criterion_proof(run) if run.exec_status == "success" else {}
        fixer = FixRunner(run.args.agent_name, run.args.model_name, run._stage_timer)
        combined = with_criterion_proof_fields(self_check_fields, proof_fields)
        run.test_fields = measured_and_self_check_fields(seams.measure_run_tests(run, fixer), combined)
        self._converge_markdown()

    def _require_healthy_repo(self) -> None:
        run = self._run
        is_healthy, probe_err = _probe_git_repo(run.repo_dir)
        if is_healthy:
            return
        repaired = _repair_git_repo(
            run.repo_dir, probe_err, default_branch=run.exec_branch, plan_branch=run.plan_branch
        )
        if not repaired:
            # why: the mounted worktree's .git pointer is read-only and points to the host git dir; never re-init
            raise RuntimeError(
                f"the mounted worktree's git repository is unusable after the agent ran ({probe_err}); its "
                "files are kept in the host worktree"
            )

    def _guard_empty_diff(self) -> None:
        run = self._run
        if run.exec_status != "success":
            return
        from sandbox_executor.git import (
            EMPTY_DIFF_FAILURE_REASON,
            EMPTY_DIFF_STATUS,
            empty_diff_summary,
            has_effective_diff,
        )

        diff_base = run.plan_tip
        try:
            if not diff_base:
                raise RuntimeError(f"tip of {run.plan_branch} is unknown")
            effective = has_effective_diff(run.repo_dir, diff_base, git_runner=_entrypoint_git_runner(run.repo_dir))
        except Exception as e:
            logging.getLogger(__name__).warning("execution diff verification failed (%s)", type(e).__name__)
            run.exec_status = EMPTY_DIFF_STATUS
            run.failure_reason = _FAILURE_REASON_DIFF_UNVERIFIED
            run.summary = (
                f"Could not verify the execution diff against {run.plan_branch}; treating it as a failure: "
                f"{redact_agent_secrets(str(e))}"
            )
        else:
            if not effective:
                run.exec_status = EMPTY_DIFF_STATUS
                run.failure_reason = EMPTY_DIFF_FAILURE_REASON
                run.summary = empty_diff_summary(run.plan_branch)
        if run.failure_reason:
            print(f"Error: {run.summary}", file=sys.stderr)
            report_empty_diff_output(run.failure_reason, run.agent_output_text, run.agent_output_bytes)

    def _markdown_to_converge(self) -> list[str]:
        run = self._run
        md_files = seams.markdown_to_format(run.repo, run.plan_tip)
        return [md_file for md_file in md_files if md_file != run.notes_rel]

    def _format_own_notes(self) -> list[str]:
        run = self._run
        if not run.notes_rel or not os.path.isfile(run.notes_path):
            return []
        return [run.notes_rel] if seams.format_execution_notes(run.notes_rel, run.repo_dir) else []

    def _record_markdown_formatting(self, md_files: list[str]) -> None:
        run = self._run
        if not md_files or not is_action_logging_enabled(run.intent_data):
            return
        with suppress_ledger_failures():
            seams.append_action_record(
                run.executions_ledger,
                ActionRecord(
                    action_id=generate_action_id(),
                    execution_id=run.exec_id,
                    event_type="doc_update",
                    action=f"Formatted {len(md_files)} markdown files with prettier",
                    category="doc",
                    labels=["formatting", "prettier"],
                    target=", ".join(md_files[:_MAX_ACTION_TARGET_MD_FILES]),
                    outcome="success",
                    action_origin=run.action_origin,
                ),
            )

    def _converge_markdown(self) -> None:
        formatted: list[str] = []
        try:
            if md_files := self._markdown_to_converge():
                seams.converge_prettier(md_files, repo_dir=self._run.repo_dir)
                formatted.extend(md_files)
        except LedgerRewriteError:
            raise
        except Exception as e:
            print(f"Warning: Prettier formatting failed: {redact_agent_secrets(str(e))}", file=sys.stderr)
        formatted.extend(self._format_own_notes())
        self._record_markdown_formatting(formatted)

    def salvage(self) -> None:
        run = self._run
        if run.exec_status != "success" and run.plan_tip:
            run.salvaged_head = _salvage_partial_work(
                run.repo_dir, run.exec_id, run.plan_branch, run.notes_rel, run.plan_tip
            )


def _token_usage_fields(usage: TokenUsage | None) -> dict[str, int]:
    if not isinstance(usage, TokenUsage):
        return {}
    pairs = (
        ("input_tokens", usage.input_tokens),
        ("output_tokens", usage.output_tokens),
        ("cached_tokens", usage.cached_tokens),
        ("cache_write_tokens", usage.cache_write_tokens),
        ("tokens", usage.total_tokens),
    )
    return {key: value for key, value in pairs if value is not None}


def _tool_call_stats_fields(stats: ToolCallStats | None) -> dict[str, int]:
    if not isinstance(stats, ToolCallStats):
        return {}
    pairs = (
        ("tool_call_count", stats.tool_call_count),
        ("tool_call_failure_count", stats.tool_call_failure_count),
    )
    return {key: value for key, value in pairs if value is not None}


class OutcomeRecorder:
    def __init__(self, run: Any) -> None:
        self._run = run

    def record_ledger(self) -> None:
        run = self._run
        run.exec_entry = self._summary_row()
        try:
            os.makedirs(run.ledger_dir, exist_ok=True)
            with seams.atomic_ledger_append(run.executions_ledger) as ef:
                ef.write(json.dumps(run.exec_entry) + "\n")
        except LedgerRewriteError:
            raise
        except Exception as e:
            print(f"Warning: Failed to write execution ledger row: {redact_agent_secrets(str(e))}", file=sys.stderr)

        run.commit_msg = self._execution_commit_message()
        self._record_commit_action()

    def _summary_row(self) -> dict[str, Any]:
        run = self._run
        stage_timer = run.stage_timer
        exec_entry = {
            "entry_type": "summary",
            "execution_id": run.exec_id,
            "plan_branch": run.plan_branch,
            "agent": run.args.agent_name,
            "agent_version": run.runner.get_version(),
            "model": run.args.model_name,
            "status": run.exec_status,
            "summary": run.summary,
            "created_at": run.timestamp_str,
            "agent_output_truncated": run.agent_output_truncated,
            "agent_output_bytes": run.agent_output_bytes,
            "ledger_revision": _LEDGER_REVISION,
            "execution_notes": run.notes_rel,
            "execution_notes_valid": run.notes_valid,
            "elapsed_seconds": round(stage_timer.elapsed(), 1),
            **stage_timer.ledger_fields(),
        }
        exec_entry.update(run.test_fields)
        exec_entry.update(_token_usage_fields(getattr(run, "token_usage", None)))
        exec_entry.update(_tool_call_stats_fields(getattr(run, "tool_call_stats", None)))
        if run.failure_reason:
            exec_entry["failure_reason"] = run.failure_reason
        if run.salvaged_head:
            exec_entry["partial_head"] = run.salvaged_head
        return exec_entry

    def _execution_commit_message(self) -> str:
        run = self._run
        if run.exec_status == "success":
            commit_msg = f"execute: {run.exec_id} completed for plan {run.plan_branch}"
        else:
            # why: the failure commit (ledger row and notes after partial work) must never read as completed
            commit_msg = f"execute: {run.exec_id} failed for plan {run.plan_branch}"
        trailers = format_commit_trailers(
            action_origin=run.action_origin,
            review_severity=run.review_severity,
            review_iteration=run.review_iteration,
            review_finding_ids=run.review_finding_ids,
        )
        if (
            run.action_origin != _DEFAULT_ACTION_ORIGIN
            or run.review_severity
            or run.review_iteration
            or run.review_finding_ids
        ):
            commit_msg = f"{commit_msg}\n\n{trailers}"
        return commit_msg

    def _record_commit_action(self) -> None:
        run = self._run
        if not is_action_logging_enabled(run.intent_data):
            return
        with suppress_ledger_failures():
            seams.append_action_record(
                run.executions_ledger,
                ActionRecord(
                    action_id=generate_action_id(),
                    execution_id=run.exec_id,
                    event_type="git_mutation",
                    action=f"Committed execution changes: {run.commit_msg.splitlines()[0]}",
                    category="code",
                    labels=["commit", "git"],
                    target="HEAD",
                    outcome="success",
                    action_origin=run.action_origin,
                    review_severity=run.review_severity,
                    review_iteration=run.review_iteration,
                    review_finding_ids=run.review_finding_ids,
                ),
            )
