from __future__ import annotations

import argparse
import json
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from sandbox_executor.flow.github.issues import GitHubIssues, load_open_issue
from sandbox_executor.issue_assumptions import issue_assumption_fields
from sandbox_executor.issue_blockers import load_open_blockers
from sandbox_executor.issue_intent import IssueIntentError, intent_from_issue
from sandbox_executor.issue_scope import infer_scope, scope_fields, tracked_paths
from sandbox_executor.orchestration.slot_model_jobs import JOB_DRAFT_INTENT

SELF_EXPLAINING_SENTENCE = (
    "Code must be self-explaining: no docstrings, no explanatory comments; "
    "the only allowed comment is a # why: comment recording a reason the code cannot show."
)
DRAFT_TARGET_BRANCH = "main"
_SLUG_MAX_LENGTH = 32
_COVERAGE_PREFIX_LENGTH = 80
_DRAFT_PATH_COUNT = 2
_TRAILING_ISSUE_NUMBER = re.compile(r"(\d+)$")
_SLUG_WORD = re.compile(r"[a-z0-9]+")


class JobRefusal(ValueError):
    pass


@dataclass(frozen=True)
class WorkerResult:
    ok: bool
    detail: str
    written_paths: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class DraftTarget:
    worktree: str
    issues: GitHubIssues


def _one_line(text: str) -> str:
    return " ".join(text.split())


def _draft_paths(job: Mapping[str, Any]) -> tuple[str, str]:
    payload = job.get("payload")
    paths = payload.get("writable_paths") if isinstance(payload, dict) else None
    if not isinstance(paths, list) or len(paths) != _DRAFT_PATH_COUNT or not all(isinstance(p, str) for p in paths):
        raise JobRefusal("draft job carries no two writable paths")
    return paths[0], paths[1]


def _issue_number(card_id: str) -> int:
    match = _TRAILING_ISSUE_NUMBER.search(card_id)
    if match is None:
        raise JobRefusal(f"card id {card_id} ends in no issue number")
    return int(match.group(1))


def _open_issue(issues: GitHubIssues, number: int) -> dict[str, Any]:
    context, failure = load_open_issue(issues, number)
    if failure is not None:
        raise JobRefusal(failure)
    if context is None:
        raise JobRefusal(f"GitHub issue #{number} could not be read")
    blockers = load_open_blockers(issues, number)
    if blockers:
        raise JobRefusal(f"GitHub issue #{number} is blocked by open {', '.join(blockers)}")
    return context


def card_slug(number: int, title: str) -> str:
    words = _SLUG_WORD.findall(title.lower())
    return "-".join([f"card-{number}", *words])[:_SLUG_MAX_LENGTH].rstrip("-")


def _draft_goal(title: str, criteria: Sequence[str]) -> str:
    return " ".join([title, SELF_EXPLAINING_SENTENCE, "Acceptance criteria: " + "; ".join(criteria)])


def _intent_document(context: Mapping[str, Any], number: int, worktree: str) -> dict[str, Any]:
    try:
        intent = intent_from_issue(context)
    except IssueIntentError as exc:
        raise JobRefusal(f"GitHub issue #{number}: {exc}") from None
    files = infer_scope(str(context.get("body") or ""), tracked_paths(worktree))
    if not files:
        raise JobRefusal(f"GitHub issue #{number} names no tracked file")
    title, criteria = intent["goal"], intent["acceptance_criteria"]
    return {
        **intent,
        **scope_fields(files),
        **issue_assumption_fields(files, criteria),
        "slug": card_slug(number, title),
        "target_branch": DRAFT_TARGET_BRANCH,
        "description": title,
        "required_files": [file.path for file in files],
        "out_of_scope": [],
        "goal": _draft_goal(title, criteria),
    }


def coverage_record(criteria: Sequence[str]) -> dict[str, Any]:
    covered: dict[str, Any] = {key: text for text in criteria for key in (text, text[:_COVERAGE_PREFIX_LENGTH])}
    return {**covered, "excluded": {}}


def _write_json(path: str, document: Mapping[str, Any]) -> None:
    try:
        Path(path).write_text(json.dumps(document, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    except OSError as exc:
        raise JobRefusal(f"could not write {path}: {exc}") from None


def draft_intent(job: Mapping[str, Any], target: DraftTarget) -> WorkerResult:
    intent_path, coverage_path = _draft_paths(job)
    number = _issue_number(str(job.get("card_id", "")))
    intent = _intent_document(_open_issue(target.issues, number), number, target.worktree)
    _write_json(intent_path, intent)
    _write_json(coverage_path, coverage_record(intent["acceptance_criteria"]))
    return WorkerResult(True, f"drafted on {job.get('agent')}/{job.get('model')}", [intent_path, coverage_path])


_JOB_HANDLERS: Mapping[str, Callable[[Mapping[str, Any], DraftTarget], WorkerResult]] = {
    JOB_DRAFT_INTENT: draft_intent,
}


# why: an ok false result parks the card in the lifecycle instead of launching it unscoped
def run_job(job: Mapping[str, Any], target: DraftTarget) -> WorkerResult:
    kind = str(job.get("kind"))
    handler = _JOB_HANDLERS.get(kind)
    if handler is None:
        return WorkerResult(False, f"unsupported job kind {kind}: the built-in worker only drafts intents")
    try:
        return handler(job, target)
    except JobRefusal as exc:
        return WorkerResult(False, _one_line(str(exc)))


def _read_job(path: str) -> Mapping[str, Any]:
    try:
        job = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise JobRefusal(f"job file {path} could not be read: {exc}") from None
    if not isinstance(job, dict):
        raise JobRefusal(f"job file {path} holds no JSON object")
    return job


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m sandbox_executor.slot_job_worker")
    parser.add_argument("--target-worktree", required=True)
    parser.add_argument("job_file")
    parser.add_argument("result_file")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    target = DraftTarget(args.target_worktree, GitHubIssues(args.target_worktree))
    try:
        result = run_job(_read_job(args.job_file), target)
    except JobRefusal as exc:
        result = WorkerResult(False, _one_line(str(exc)))
    Path(args.result_file).write_text(json.dumps(asdict(result)), encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
