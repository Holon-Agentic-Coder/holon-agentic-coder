from __future__ import annotations

import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import PurePosixPath
from typing import Any

from sandbox_executor.acceptance_contract import (
    ACCEPTANCE_RECORD_KEY,
    AcceptanceReplyFailure,
    CriterionVerdict,
    acceptance_record_reusable,
    criteria_verdicts,
    normalised_criterion,
    parse_slice_reference,
)
from sandbox_executor.flow.context import FlowContext
from sandbox_executor.flow.github.adapter import GitHubAdapter, parse_gh_json
from sandbox_executor.flow.github.watch_merges import MergeWatchError, repo_from_remote
from sandbox_executor.flow.issue_criteria import asked_criteria, collect_issue_boxes, intent_criteria
from sandbox_executor.flow.review.acceptance_check import record_head_covers
from sandbox_executor.git_repository import GitCommandError, GitRepository

NO_RECORD_REASON = "no acceptance check verdict covers this head"
ACCEPTANCE_CHECK_RECORD_MISSING = "acceptance_check_record_missing"
ACCEPTANCE_CRITERIA_NOT_PARSED = "acceptance_criteria_not_parsed"
_NO_RECORD_CAUSE = "the review loop recorded no acceptance check"
_DEFAULT_SLICE_OWNER = "holon-agentic-coder"
_SOURCE_GLOBS = ("*.py", "*.rs", "*.ts", "*.tsx", "*.js", "*.jsx", "*.go", "*.java", "*.kt", "*.c", "*.cpp", "*.h")


@dataclass(frozen=True)
class RecordedVerdicts:
    by_criterion: Mapping[str, CriterionVerdict] = field(default_factory=dict)
    missing_cause: str | None = None


def asked_texts(context: FlowContext, issue_data: dict[str, Any], attested: Iterable[str]) -> list[str]:
    # why: the review loop reads the asked criteria the same way, so the record matches the issue at gate time
    boxes = asked_criteria(collect_issue_boxes(issue_data), intent_criteria(context), attested)
    return [str(box["text"]) for box in boxes]


def _as_dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def review_acceptance_record(context: FlowContext) -> Any:
    review = context.stage_results.get("review")
    payload = _as_dict(review.payload if review is not None else None)
    return _as_dict(payload.get("consensus")).get(ACCEPTANCE_RECORD_KEY)


def _not_covering_cause(head_sha: str) -> str:
    return f"the acceptance check record does not cover head `{head_sha}` or the issue criteria changed after the check"


def recorded_verdicts(context: FlowContext, repo_dir: str, head_sha: str, asked: Sequence[str]) -> RecordedVerdicts:
    if not asked:
        return RecordedVerdicts()
    record = review_acceptance_record(context)
    if not isinstance(record, dict):
        return RecordedVerdicts(missing_cause=_NO_RECORD_CAUSE)
    covers = record_head_covers(context, repo_dir)
    if not acceptance_record_reusable(record, asked, head_sha, covers):
        return RecordedVerdicts(missing_cause=_not_covering_cause(head_sha))
    verdicts = criteria_verdicts(record["verdicts"], asked)
    if isinstance(verdicts, AcceptanceReplyFailure):
        return RecordedVerdicts(missing_cause=verdicts.cause)
    return RecordedVerdicts(by_criterion={normalised_criterion(v.criterion): v for v in verdicts})


def is_plain_repository_path(path: str) -> bool:
    if not path or path.startswith(("-", "/")) or "\\" in path:
        return False
    return ".." not in PurePosixPath(path).parts


def exists_at_head(repo_dir: str, head_sha: str, path: str) -> bool:
    if not head_sha or head_sha.startswith("-") or not is_plain_repository_path(path):
        return False
    try:
        listed = GitRepository(repo_dir).run(["cat-file", "-e", f"{head_sha}:{path}"], check=False)
    except (OSError, GitCommandError):
        return False
    return listed.returncode == 0


def deleted_or_renamed_at_head(repo_dir: str, base_branch: str, head_sha: str) -> tuple[str, ...]:
    if not head_sha or head_sha.startswith("-") or not base_branch:
        return ()
    repo = GitRepository(repo_dir)
    for base_ref in (f"origin/{base_branch}", base_branch):
        try:
            proc = repo.run(["diff", "--name-status", "--diff-filter=DR", f"{base_ref}...{head_sha}"], check=False)
        except (OSError, GitCommandError):
            return ()
        if proc.returncode == 0:
            paths: list[str] = []
            for line in proc.stdout.splitlines():
                parts = line.split("\t")
                if len(parts) >= 2:
                    paths.extend(p.strip() for p in parts[1:] if p.strip())
            return tuple(dict.fromkeys(paths))
    return ()


def resolves_to_source_code_name(repo_dir: str, head_sha: str, token: str) -> bool:
    if not head_sha or head_sha.startswith("-"):
        return False
    left, dot, right = token.partition(".")
    if not dot or not left.isidentifier() or not right.isidentifier():
        return False
    try:
        proc = GitRepository(repo_dir).run(
            ["grep", "-F", "-h", token, head_sha, "--", *_SOURCE_GLOBS],
            check=False,
        )
    except (OSError, GitCommandError):
        return False
    if proc.returncode != 0:
        return False
    unquoted = re.compile(rf"(?<![\w\"'/`]){re.escape(left)}\.{re.escape(right)}(?![\w\"'/])")
    return any(unquoted.search(line) is not None for line in proc.stdout.splitlines())


def _slice_repo_slug(repo_dir: str, owner: str | None, repo: str | None) -> str | None:
    if owner is not None and repo is not None:
        return f"{owner}/{repo}"
    if repo is None:
        return None
    try:
        origin = repo_from_remote(repo_dir)
    except (MergeWatchError, OSError):
        origin = None
    resolved_owner = origin.split("/", 1)[0] if origin and "/" in origin else _DEFAULT_SLICE_OWNER
    return f"{resolved_owner}/{repo}"


def slice_card_delivers(adapter: GitHubAdapter, slice_target: str, criterion: str) -> bool:
    ref = parse_slice_reference(slice_target)
    if ref is None:
        return False
    args = ["issue", "view", str(ref.number), "--json", "state,stateReason,body,comments"]
    if (repo_slug := _slice_repo_slug(adapter.repo_dir, ref.owner, ref.repo)) is not None:
        args.extend(["--repo", repo_slug])
    proc = adapter.gh(args)
    data = parse_gh_json(proc.stdout) if proc.returncode == 0 else None
    if not isinstance(data, dict):
        return False
    if str(data.get("state") or "").upper() != "CLOSED":
        return False
    if str(data.get("stateReason") or "").upper() != "COMPLETED":
        return False
    wanted = normalised_criterion(criterion)
    boxes = collect_issue_boxes(data)
    return any(box["checked"] and normalised_criterion(str(box["text"])) == wanted for box in boxes)
