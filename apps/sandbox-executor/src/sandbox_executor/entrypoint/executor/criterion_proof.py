from __future__ import annotations

import subprocess
import sys
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

import sandbox_executor.entrypoint.executor.criterion_proof_runs as proof_runs
from sandbox_executor.acceptance_contract import normalised_criterion
from sandbox_executor.entrypoint.conflict_resolver import run_agent_turn
from sandbox_executor.entrypoint.executor.commands import _entrypoint_git_runner
from sandbox_executor.entrypoint.executor.criterion_proof_notes import (
    PROOF_SECTION_HEADING,
    ProofEntry,
    criteria_needing_proof,
    is_valid_unchanged_quote,
    normalise_selector,
    parse_proof_entries,
    tracked_and_added_files,
    validate_test_selector,
)
from sandbox_executor.entrypoint.executor.criterion_proof_runs import (
    BASE_STATUS_NOT_MEASURED,
    BASE_STATUS_NOT_PASSING,
    BASE_STATUS_PASSED,
    BaseProofRun,
    HeadProofRun,
)
from sandbox_executor.entrypoint.test_run_entries import printed_test_runs
from sandbox_executor.redaction import redact_agent_secrets
from sandbox_executor.resolver_result import TEST_RUNS_KEY
from sandbox_executor.turn_identity import EXECUTOR_SELF_CHECK_REPAIR, turn_identity

CRITERION_PROOF_CHECKED_FIELD = "criterion_proof_checked"
CRITERION_PROOF_PROVEN_FIELD = "criterion_proof_proven"
CRITERION_PROOF_UNPROVEN_FIELD = "criterion_proof_unproven"
CRITERION_PROOF_NOT_MEASURED_FIELD = "criterion_proof_not_measured"
CRITERION_PROOF_RUNS_FIELD = "criterion_proof_runs"
CRITERION_PROOF_SECONDS_FIELD = "criterion_proof_seconds"

_HEAD_BRANCH = ["rev-parse", "--abbrev-ref", "HEAD"]
_PROOF_ERRORS = (OSError, RuntimeError, ValueError, subprocess.SubprocessError)

REPAIR_PROMPT = (
    "Stage 3 ran its deterministic acceptance-criterion proof check on `{notes_rel}`, before test measurement, "
    "and found these criteria without an accepted proof:\n{issues}\n"
    "{unmatched_block}"
    "\nFix the code, tests, or `{notes_rel}` `{heading}` section so every listed criterion names at least one "
    "passing test (`path/to/test_file.py::test_name`) that drives the real entry point and fails on the target "
    "branch code (or quotes the criterion's exact preservation words in `Unchanged quote:` when existing behaviour "
    "stays unchanged). Do not commit, push, switch branches or edit the ledger."
)


@dataclass(frozen=True)
class CriterionVerdictItem:
    criterion: str
    status: str
    reason: str = ""
    selectors: tuple[str, ...] = ()


@dataclass(frozen=True)
class ProofEvaluation:
    proven: tuple[CriterionVerdictItem, ...]
    unproven: tuple[CriterionVerdictItem, ...]
    not_measured: tuple[CriterionVerdictItem, ...]
    unmatched_entries: tuple[str, ...]


@dataclass(frozen=True)
class _CandidateCriterion:
    criterion: str
    entry: ProofEntry
    valid_selectors: tuple[str, ...]
    invalid_reasons: tuple[str, ...]


def _read_notes_text(notes_path: str) -> str:
    if not notes_path:
        return ""
    try:
        with open(notes_path, encoding="utf-8") as handle:
            return handle.read()
    except (OSError, UnicodeDecodeError):
        return ""


def _match_entries(
    required: tuple[str, ...], entries: tuple[ProofEntry, ...]
) -> tuple[dict[str, ProofEntry], tuple[str, ...]]:
    required_keys = {normalised_criterion(text): text for text in required}
    matched: dict[str, ProofEntry] = {}
    unmatched: list[str] = []
    for entry in entries:
        key = normalised_criterion(entry.criterion)
        if key in required_keys and key not in matched:
            matched[key] = entry
        elif key not in required_keys:
            unmatched.append(entry.criterion)
    return matched, tuple(unmatched)


def _validate_candidate(
    criterion: str, entry: ProofEntry | None, repo_dir: str, known_files: frozenset[str]
) -> tuple[_CandidateCriterion | None, CriterionVerdictItem | None]:
    if entry is None:
        return None, CriterionVerdictItem(criterion, "unproven", "missing proof entry in execution notes")
    if not entry.entry_point:
        return None, CriterionVerdictItem(criterion, "unproven", "proof entry has no entry point")
    if not entry.tests:
        return None, CriterionVerdictItem(criterion, "unproven", "proof entry names no test")
    valid: list[str] = []
    invalid: list[str] = []
    for raw_selector in entry.tests:
        error = validate_test_selector(raw_selector, repo_dir, known_files)
        if error is None:
            valid.append(normalise_selector(raw_selector))
        else:
            invalid.append(f"{raw_selector}: {error}")
    if not valid:
        return None, CriterionVerdictItem(criterion, "unproven", "; ".join(invalid), entry.tests)
    return _CandidateCriterion(criterion, entry, tuple(dict.fromkeys(valid)), tuple(invalid)), None


def _head_passing_for(
    candidate: _CandidateCriterion, head_run: HeadProofRun
) -> tuple[tuple[str, ...], CriterionVerdictItem | None]:
    passing: list[str] = []
    reasons: list[str] = list(candidate.invalid_reasons)
    for selector in candidate.valid_selectors:
        result = head_run.results.get(selector)
        if result is not None and result.passed:
            passing.append(selector)
        else:
            detail = result.reason if result is not None else "no result from head test run"
            reasons.append(f"{selector}: {detail}")
    if not passing:
        return (), CriterionVerdictItem(candidate.criterion, "unproven", "; ".join(reasons), candidate.valid_selectors)
    return tuple(passing), None


def _classify_with_base(
    candidate: _CandidateCriterion, passing_head: tuple[str, ...], base_run: BaseProofRun
) -> CriterionVerdictItem:
    quote = candidate.entry.unchanged_quote
    if quote and is_valid_unchanged_quote(candidate.criterion, quote):
        return CriterionVerdictItem(candidate.criterion, "proven", "unchanged behaviour quote accepted", passing_head)
    statuses = [base_run.results.get(selector) for selector in passing_head]
    status_kinds = {res.status if res is not None else BASE_STATUS_NOT_MEASURED for res in statuses}
    if BASE_STATUS_NOT_PASSING in status_kinds:
        return CriterionVerdictItem(candidate.criterion, "proven", "failed on target branch code", passing_head)
    if BASE_STATUS_NOT_MEASURED in status_kinds:
        detail = next(
            (res.reason for res in statuses if res is not None and res.status == BASE_STATUS_NOT_MEASURED),
            "target branch run was not measured",
        )
        return CriterionVerdictItem(candidate.criterion, "not_measured", detail, passing_head)
    if status_kinds == {BASE_STATUS_PASSED}:
        quote_note = " (unchanged quote was not accepted)" if quote else ""
        listed = ", ".join(passing_head)
        return CriterionVerdictItem(
            candidate.criterion,
            "unproven",
            f"all named tests passed on target branch code too ({listed}){quote_note}",
            passing_head,
        )
    return CriterionVerdictItem(candidate.criterion, "not_measured", "target branch run was not measured", passing_head)


def _collect_candidates(
    required: tuple[str, ...], matched: Mapping[str, ProofEntry], repo_dir: str, known_files: frozenset[str]
) -> tuple[list[_CandidateCriterion], list[CriterionVerdictItem]]:
    candidates: list[_CandidateCriterion] = []
    unproven: list[CriterionVerdictItem] = []
    for criterion in required:
        candidate, immediate = _validate_candidate(
            criterion, matched.get(normalised_criterion(criterion)), repo_dir, known_files
        )
        if immediate is not None:
            unproven.append(immediate)
        elif candidate is not None:
            candidates.append(candidate)
    return candidates, unproven


def _run_and_filter_head(
    repo_dir: str, candidates: list[_CandidateCriterion], runs_log: list[dict[str, Any]]
) -> tuple[list[tuple[_CandidateCriterion, tuple[str, ...]]], list[CriterionVerdictItem]]:
    head_selectors = tuple(dict.fromkeys(sel for cand in candidates for sel in cand.valid_selectors))
    head_run = proof_runs.run_head_proof_tests(repo_dir, head_selectors)
    if head_run.run_entry is not None:
        runs_log.append(head_run.run_entry)
    passing_list: list[tuple[_CandidateCriterion, tuple[str, ...]]] = []
    refused_list: list[CriterionVerdictItem] = []
    for candidate in candidates:
        passing, refused = _head_passing_for(candidate, head_run)
        if refused is not None:
            refused_list.append(refused)
        else:
            passing_list.append((candidate, passing))
    return passing_list, refused_list


def _classify_against_base(
    run: Any,
    head_passing: list[tuple[_CandidateCriterion, tuple[str, ...]]],
    runs_log: list[dict[str, Any]],
) -> tuple[list[CriterionVerdictItem], list[CriterionVerdictItem], list[CriterionVerdictItem]]:
    base_selectors = tuple(
        dict.fromkeys(
            sel
            for cand, passing in head_passing
            if not (cand.entry.unchanged_quote and is_valid_unchanged_quote(cand.criterion, cand.entry.unchanged_quote))
            for sel in passing
        )
    )
    target_branch = str(run.intent_data.get("target_branch") or "main")
    base_run = proof_runs.run_base_proof_tests(run.repo_dir, target_branch, base_selectors)
    if base_run.run_entry is not None:
        runs_log.append(base_run.run_entry)
    if base_run.failure_reason:
        print(redact_agent_secrets(f"Criterion proof target-branch failure: {base_run.failure_reason}"))
    buckets: dict[str, list[CriterionVerdictItem]] = {"proven": [], "unproven": [], "not_measured": []}
    for candidate, passing in head_passing:
        verdict = _classify_with_base(candidate, passing, base_run)
        buckets[verdict.status].append(verdict)
    return buckets["proven"], buckets["unproven"], buckets["not_measured"]


def _evaluate_proofs(run: Any, required: tuple[str, ...], runs_log: list[dict[str, Any]]) -> ProofEvaluation:
    entries = parse_proof_entries(_read_notes_text(run.notes_path))
    matched, unmatched = _match_entries(required, entries)
    known_files = tracked_and_added_files(run.repo_dir)
    candidates, unproven = _collect_candidates(required, matched, run.repo_dir, known_files)
    head_passing, head_refused = _run_and_filter_head(run.repo_dir, candidates, runs_log)
    unproven.extend(head_refused)
    proven, base_unproven, not_measured = _classify_against_base(run, head_passing, runs_log)
    unproven.extend(base_unproven)
    return ProofEvaluation(tuple(proven), tuple(unproven), tuple(not_measured), unmatched)


def _format_repair_prompt(run: Any, evaluation: ProofEvaluation) -> str:
    issue_lines = [f"- Criterion: {item.criterion}\n  Reason: {item.reason}" for item in evaluation.unproven]
    unmatched_block = ""
    if evaluation.unmatched_entries:
        stale = "\n".join(f"- {text}" for text in evaluation.unmatched_entries)
        unmatched_block = f"\nUnmatched proof entries in `{run.notes_rel}` (fit no current criterion):\n{stale}\n"
    return REPAIR_PROMPT.format(
        notes_rel=run.notes_rel or "executions/<exec_id>.md",
        issues="\n".join(issue_lines),
        unmatched_block=unmatched_block,
        heading=PROOF_SECTION_HEADING,
    )


def _restore_head_branch(repo_dir: str, expected_branch: str) -> None:
    if not expected_branch or expected_branch == "HEAD":
        return
    git = _entrypoint_git_runner(repo_dir)
    current = git(list(_HEAD_BRANCH)).strip()
    if current != expected_branch:
        print(
            f"Warning: the criterion proof repair turn moved HEAD to {current!r}; restoring {expected_branch!r}.",
            file=sys.stderr,
        )
        git(["checkout", expected_branch])


def _run_repair_turn(run: Any, evaluation: ProofEvaluation) -> None:
    git = _entrypoint_git_runner(run.repo_dir)
    prompt = _format_repair_prompt(run, evaluation)
    expected_branch = ""
    try:
        expected_branch = run.exec_branch or git(list(_HEAD_BRANCH)).strip()
        with turn_identity(EXECUTOR_SELF_CHECK_REPAIR, "execute"):
            verdict = run_agent_turn(run.repo_dir, run.args.agent_name, run.args.model_name, prompt)
        if verdict is not None:
            reason = redact_agent_secrets(str(verdict.reason or verdict.verdict))
            print(f"Warning: the criterion proof repair turn failed: {reason}; continuing.", file=sys.stderr)
    except _PROOF_ERRORS as error:
        cause = redact_agent_secrets(f"{type(error).__name__}: {error}")
        print(f"Warning: the criterion proof repair turn could not run ({cause}); continuing.", file=sys.stderr)
    finally:
        try:
            _restore_head_branch(run.repo_dir, expected_branch)
        except _PROOF_ERRORS as restore_error:
            cause = redact_agent_secrets(f"{type(restore_error).__name__}: {restore_error}")
            print(f"Warning: could not restore HEAD branch after criterion proof repair ({cause}).", file=sys.stderr)


def _print_report(
    checked_count: int, evaluation: ProofEvaluation, runs_log: list[dict[str, Any]], total_seconds: float
) -> None:
    print(
        f"Criterion proof: {len(runs_log)} extra test run(s) in {total_seconds:.3f}s "
        f"({len(evaluation.proven)}/{checked_count} proven)"
    )
    for item in evaluation.unproven:
        print(redact_agent_secrets(f"Criterion proof not proven: {item.criterion} ({item.reason})"))
    for item in evaluation.not_measured:
        print(redact_agent_secrets(f"Criterion proof not measured: {item.criterion} ({item.reason})"))


def run_criterion_proof(run: Any) -> dict[str, Any]:
    try:
        required = criteria_needing_proof(run.repo_dir, run.intent_data)
        if not required:
            return {}
        runs_log: list[dict[str, Any]] = []
        evaluation = _evaluate_proofs(run, required, runs_log)
        if evaluation.unproven:
            _run_repair_turn(run, evaluation)
            evaluation = _evaluate_proofs(run, required, runs_log)
        total_seconds = round(sum(float(entry.get("test_seconds", 0.0)) for entry in runs_log), 3)
        _print_report(len(required), evaluation, runs_log, total_seconds)
        fields: dict[str, Any] = {
            CRITERION_PROOF_CHECKED_FIELD: len(required),
            CRITERION_PROOF_PROVEN_FIELD: len(evaluation.proven),
            CRITERION_PROOF_UNPROVEN_FIELD: [
                {"criterion": item.criterion, "reason": item.reason} for item in evaluation.unproven
            ],
            CRITERION_PROOF_RUNS_FIELD: len(runs_log),
            CRITERION_PROOF_SECONDS_FIELD: total_seconds,
            **printed_test_runs(runs_log),
        }
        if evaluation.not_measured:
            fields[CRITERION_PROOF_NOT_MEASURED_FIELD] = [
                {"criterion": item.criterion, "reason": item.reason} for item in evaluation.not_measured
            ]
        return fields
    except _PROOF_ERRORS as error:
        cause = redact_agent_secrets(f"{type(error).__name__}: {error}")
        print(f"Warning: the criterion proof check could not run ({cause}); continuing.", file=sys.stderr)
        return {}


def with_criterion_proof_fields(self_check: Mapping[str, Any], proof: Mapping[str, Any]) -> dict[str, Any]:
    merged = {**self_check, **{key: value for key, value in proof.items() if key != TEST_RUNS_KEY}}
    combined_runs = [*self_check.get(TEST_RUNS_KEY, []), *proof.get(TEST_RUNS_KEY, [])]
    if combined_runs:
        merged[TEST_RUNS_KEY] = combined_runs
    return merged
