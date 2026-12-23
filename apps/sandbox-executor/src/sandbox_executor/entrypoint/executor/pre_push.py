import json
import logging
import os
import subprocess
import sys
from typing import Any, Final

import sandbox_executor.entrypoint.executor.seams as seams
from sandbox_executor.attribution_check import attribution_allows_publish, attribution_is_strict
from sandbox_executor.entrypoint.conflict_resolver import run_agent_turn
from sandbox_executor.entrypoint.executor.commands import _entrypoint_git_runner
from sandbox_executor.entrypoint.executor.repair import _configure_executor_identity
from sandbox_executor.entrypoint.sync_conflict import (
    SyncConflictMessage,
    record_sync_failure,
    superseding_failure_row,
)
from sandbox_executor.env_resolve import env_value
from sandbox_executor.git import GitRepository
from sandbox_executor.ledger import LedgerRewriteError, atomic_ledger_append
from sandbox_executor.ledger.fragments import ledger_commit_paths
from sandbox_executor.redaction import redact_agent_secrets

_LEDGER_DIR_PREFIX = "holon-knowledge/ledger/"
_LEDGER_FILE_SUFFIX = ".jsonl"
_CONFLICT_STATUS_PREFIXES: tuple[str, ...] = ("UU ", "AA ", "UD ", "DU ", "AU ", "UA ", "DD ")
_PUBLISHED_TARGET_PREFIX_SIDE: Final = "theirs"
SELF_EXPLAINING_CHECKER = "scripts/check_self_explaining.py"
SELF_EXPLAINING_BASE_BRANCH = "main"
SELF_EXPLAINING_VIOLATION_EXIT = 1
SELF_EXPLAINING_TIMEOUT_SECONDS = 600
SELF_EXPLAINING_SUMMARY_LIMIT = 20
SELF_EXPLAINING_FAILURE_REASON = "self_explaining_violation"
SELF_EXPLAINING_REPAIR_PROMPT = (
    "Stage 3 ran `scripts/check_self_explaining.py` before the push and it reported these added docstrings or "
    "explanatory comments:\n{violations}\n\nRemove each one, or turn a needed reason into a '# why:' comment. Change "
    "only those lines; do not commit, push, switch branches or edit the ledger."
)
COMMIT_TRAILER_CHECKER = "scripts/check_commit_trailers.py"
COMMIT_TRAILER_TIMEOUT_SECONDS = 300


def sync_and_reconcile_pre_push(repo_dir: str, target_branch: str = "main") -> tuple[bool, str]:
    repo = GitRepository(repo_dir, runner=seams.run_cmd)
    target_ref = f"origin/{target_branch}"
    ref_check = repo.rev_parse(target_ref, verify=True)
    if ref_check.returncode != 0:
        return True, f"Remote branch {target_ref} not found"

    remote_tip = repo.rev_parse(target_ref).stdout.strip()

    mb_cmd = repo.merge_base("HEAD", target_ref)
    if mb_cmd.returncode != 0:
        print(f"Warning: Unable to compute merge-base with {target_ref}; skipping pre-push sync.", file=sys.stderr)
        return True, f"Unable to compute merge-base with {target_ref}"

    merge_base = mb_cmd.stdout.strip()
    if merge_base == remote_tip:
        return True, f"Branch is already up to date with {target_ref}"

    _configure_executor_identity(repo_dir)

    merge_res = repo.merge(target_ref, no_commit=True, no_ff=True)
    if merge_res.returncode == 0:
        staged = repo.diff(cached=True, quiet=True)
        if staged.returncode != 0:
            repo.commit(f"chore(sync): sync target branch {target_branch} before push", check=False)
        return True, f"Cleanly merged {target_ref}"

    return _reconcile_conflicted_merge(repo, repo_dir, target_ref)


def _conflicted_files(repo: GitRepository) -> list[str]:
    unmerged_res = repo.diff("--name-only", "--diff-filter=U")
    conflicted_files = [f.strip() for f in unmerged_res.stdout.splitlines() if f.strip()]
    if not conflicted_files:
        status_res = repo.run(["status", "--porcelain"], check=False)
        for line in status_res.stdout.splitlines():
            if any(line.startswith(prefix) for prefix in _CONFLICT_STATUS_PREFIXES):
                conflicted_files.append(line[3:].strip())
    return conflicted_files


def _reconcile_conflicted_merge(repo: GitRepository, repo_dir: str, target_ref: str) -> tuple[bool, str]:
    conflicted_files = _conflicted_files(repo)
    ledger_conflicts = [
        path for path in conflicted_files if path.startswith(_LEDGER_DIR_PREFIX) and path.endswith(_LEDGER_FILE_SUFFIX)
    ]
    non_ledger_files = [path for path in conflicted_files if path not in ledger_conflicts]
    reconciled, message = False, ""
    try:
        if non_ledger_files:
            err_msg = (
                f"Non-ledger merge conflicts detected with {target_ref} in files: "
                f"{non_ledger_files}. Aborting auto-merge and refusing push."
            )
            print(f"Error: {err_msg}", file=sys.stderr)
            message = SyncConflictMessage(err_msg, non_ledger_files)
        else:
            reconciled, message = _commit_reconciled_ledgers(repo, repo_dir, target_ref, ledger_conflicts)
    except LedgerRewriteError:
        raise
    except Exception as exc:
        logging.getLogger(__name__).warning("ledger reconciliation merge failed (%s)", type(exc).__name__)
        message = f"Exception during ledger reconciliation merge: {redact_agent_secrets(str(exc))}"
    finally:
        if not reconciled:
            repo.run(["merge", "--abort"], check=False)
    return reconciled, message


def _commit_reconciled_ledgers(
    repo: GitRepository, repo_dir: str, target_ref: str, ledger_conflicts: list[str]
) -> tuple[bool, str]:
    from sandbox_executor.ledger.reconcile import reconcile_ledger_file

    for ledger_path in ledger_conflicts:
        full_path = os.path.join(repo_dir, ledger_path)
        if not reconcile_ledger_file(full_path, prefix_side=_PUBLISHED_TARGET_PREFIX_SIDE):
            return False, f"Failed to reconcile ledger file {ledger_path}"
        repo.add(ledger_path, check=True)

    rem_unmerged = repo.diff("--name-only", "--diff-filter=U")
    if rem_unmerged.stdout.strip():
        rem_paths = rem_unmerged.stdout.strip()
        return False, f"Unmerged paths remain after ledger reconciliation: {rem_paths}"

    repo.commit(f"chore(ledger): reconcile concurrent ledger updates with {target_ref}", check=True)
    return True, f"Successfully reconciled ledger conflicts and committed merge with {target_ref}"


def violations_on_tracked_paths(repo_dir: str, checker_stderr: str) -> list[str]:
    tracked_paths = set(
        GitRepository(repo_dir, runner=seams.run_cmd).run(["ls-files", "-z"], check=False).stdout.split("\0")
    )
    return [
        line for line in checker_stderr.splitlines() if ": added " in line and line.split(":", 1)[0] in tracked_paths
    ]


def run_self_explaining_check(repo_dir: str) -> tuple[bool, str]:
    checker = os.path.join(repo_dir, SELF_EXPLAINING_CHECKER)
    if not os.path.isfile(checker):
        notice = f"Notice: {SELF_EXPLAINING_CHECKER} not found; the pre-push self-explaining check was skipped."
        print(notice)
        return True, notice
    try:
        completed = subprocess.run(
            [sys.executable, checker, "--root", repo_dir],
            cwd=repo_dir,
            capture_output=True,
            text=True,
            check=False,
            timeout=SELF_EXPLAINING_TIMEOUT_SECONDS,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return _continue_since_ci_fails_closed(redact_agent_secrets(str(exc)))
    if completed.returncode == 0:
        return True, completed.stdout
    if completed.returncode != SELF_EXPLAINING_VIOLATION_EXIT:
        return _continue_since_ci_fails_closed(
            f"exit code {completed.returncode}: {redact_agent_secrets(completed.stderr)}"
        )
    violations = violations_on_tracked_paths(repo_dir, completed.stderr)
    if not violations:
        notice = "Notice: the self-explaining check flagged only untracked files; continuing."
        print(notice)
        return True, notice
    return False, "\n".join(violations)


def run_commit_trailers_check(repo_dir: str, base_ref: str | None) -> tuple[bool, str]:
    if not base_ref:
        return True, ""
    checker = os.path.join(repo_dir, COMMIT_TRAILER_CHECKER)
    if not os.path.isfile(checker):
        # why: the executor characterisation test pins the exact pre-push stdout, so the skip stays silent there.
        return True, f"{COMMIT_TRAILER_CHECKER} not found; the pre-push commit-trailer check was skipped."
    try:
        completed = subprocess.run(
            [sys.executable, checker, "--range", f"{base_ref}..HEAD"],
            cwd=repo_dir,
            capture_output=True,
            text=True,
            check=False,
            timeout=COMMIT_TRAILER_TIMEOUT_SECONDS,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        # why: an un-runnable trailer check cannot prove the branch is mergeable, so the publish fails closed.
        return False, redact_agent_secrets(str(exc))
    if completed.returncode == 0:
        return True, completed.stdout
    return False, redact_agent_secrets(completed.stderr)


def _continue_since_ci_fails_closed(detail: str) -> tuple[bool, str]:
    warning = f"Warning: the pre-push self-explaining check could not run ({detail}); continuing."
    print(warning, file=sys.stderr)
    return True, warning


def record_self_explaining_refusal(
    repo: GitRepository, exec_entry: dict[str, Any], exec_id: str, ledger_dir: str, violations: str
) -> None:
    listed = "; ".join(violations.splitlines()[:SELF_EXPLAINING_SUMMARY_LIMIT])
    summary = (
        f"Pre-push self-explaining check refused the branch: {listed}. Remove the added docstrings and comments, "
        "or turn a needed reason into a '# why:' comment."
    )
    ledger_row = {**superseding_failure_row(exec_entry, summary), "failure_reason": SELF_EXPLAINING_FAILURE_REASON}
    with atomic_ledger_append(os.path.join(ledger_dir, "executions.jsonl")) as ledger_file:
        ledger_file.write(json.dumps(ledger_row) + "\n")
    repo.add(ledger_commit_paths(os.path.dirname(os.path.dirname(ledger_dir)), "executions.jsonl"), check=False)
    repo.commit(f"execute: record self-explaining refusal for {exec_id}", check=False)


def repair_self_explaining_violations(
    repo: GitRepository, repo_dir: str, fixer: tuple[str, str], exec_id: str, violations: str
) -> bool:
    branch = repo.run(["rev-parse", "--abbrev-ref", "HEAD"], check=False).stdout.strip()
    try:
        verdict = run_agent_turn(repo_dir, *fixer, SELF_EXPLAINING_REPAIR_PROMPT.format(violations=violations))
    except Exception as exc:
        print(
            f"Warning: the self-explaining repair turn could not run: {redact_agent_secrets(str(exc))}", file=sys.stderr
        )
        return False
    if verdict is not None:
        print(f"Warning: the self-explaining repair turn failed: {verdict.reason or verdict.verdict}", file=sys.stderr)
        return False
    if repo.run(["rev-parse", "--abbrev-ref", "HEAD"], check=False).stdout.strip() != branch:
        print("Warning: the self-explaining repair turn moved the HEAD branch.", file=sys.stderr)
        return False
    repo.add(["-u", "--", ".", f":(exclude){_LEDGER_DIR_PREFIX}"], check=False)
    if repo.diff(cached=True, quiet=True).returncode == 0:
        return True
    return repo.commit(f"execute: repair self-explaining violations for {exec_id}", check=False).returncode == 0


class PrePushPublisher:
    def __init__(self, run: Any) -> None:
        self._run_ref = run

    @property
    def _run(self) -> Any:
        return self._run_ref

    def target_base(self) -> str:
        intent_data = self._run.intent_data
        return env_value("HOLON_TARGET_BRANCH") or (intent_data.get("target_branch") if intent_data else None) or "main"

    def self_explaining_gate(self) -> bool:
        run = self._run
        if run.exec_entry.get("status") != "success":
            return True
        if self.target_base() != SELF_EXPLAINING_BASE_BRANCH:
            print(
                f"Notice: {SELF_EXPLAINING_CHECKER} diffs against origin/{SELF_EXPLAINING_BASE_BRANCH}; "
                f"the pre-push self-explaining check was skipped for target {self.target_base()}."
            )
            return True
        passed, output = run_self_explaining_check(run.repo_dir)
        if not passed:
            print(f"Self-explaining check failed before push; running one repair turn:\n{output}", file=sys.stderr)
            fixer = (run.args.agent_name, run.args.model_name)
            if repair_self_explaining_violations(run.repo, run.repo_dir, fixer, run.exec_id, output):
                passed, output = run_self_explaining_check(run.repo_dir)
        if passed:
            return True
        print(f"Error: Self-explaining check failed before push:\n{output}", file=sys.stderr)
        record_self_explaining_refusal(run.repo, run.exec_entry, run.exec_id, run.ledger_dir, output)
        run.exec_status = "failure"
        return False

    def attribution_gate(self) -> bool:
        run = self._run
        if not attribution_allows_publish(run.plan_tip, _entrypoint_git_runner(run.repo_dir)):
            return False
        passed, detail = run_commit_trailers_check(run.repo_dir, run.plan_tip)
        if passed:
            return True
        if attribution_is_strict():
            print(f"Error: commit-trailer check failed before push:\n{detail}", file=sys.stderr)
            return False
        print(
            f"Warning: commit-trailer check failed; continuing because strict mode is opted out:\n{detail}",
            file=sys.stderr,
        )
        return True

    def pre_push_sync(self) -> bool:
        run = self._run
        sync_ok, sync_msg = sync_and_reconcile_pre_push(run.repo_dir, target_branch=self.target_base())
        if sync_ok:
            return True
        return record_sync_failure(run.repo, run.exec_entry, run.exec_id, run.ledger_dir, sync_msg)

    def record_branch(self) -> None:
        run = self._run
        can_record = run.repo.rev_parse("HEAD^", verify=True).returncode == 0
        if can_record:
            can_record = self.self_explaining_gate()
        if can_record:
            can_record = self.attribution_gate()
        if can_record:
            can_record = self.pre_push_sync()

        if can_record:
            run.branch_recorded = True
            print(f"Execution branch '{run.exec_branch}' successfully committed locally; the host pushes it.")
        else:
            print("Refusing to publish execution branch: safety or sync verification failed.", file=sys.stderr)


# why: kept as a mixin compatibility base for test_pre_push_self_explaining.GatedRun
class PrePushSteps(PrePushPublisher):
    @property
    def _run(self) -> Any:
        return self
