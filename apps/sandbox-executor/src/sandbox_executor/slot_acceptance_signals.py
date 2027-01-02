from __future__ import annotations

import json
import re
from collections.abc import Callable, Mapping, Sequence
from typing import TYPE_CHECKING, Any

from sandbox_executor.orchestration.slot_card_moves import card_id_for_entry
from sandbox_executor.orchestration.slot_lifecycle import PromotionState
from sandbox_executor.orchestration.superseded_pr_gh import GhRunner
from sandbox_executor.orchestration.work_queue import WorkEntry

if TYPE_CHECKING:
    from sandbox_executor.flow.github.issues import GitHubIssues

PROJECT_NUMBER = 2
STATUS_FIELD = "Status"
PR_LIST_FIELDS = "number,state,isDraft,headRefOid,title,body,closingIssuesReferences"
_BOOKKEEPING_PREFIXES = ("plans/", "executions/", "holon-knowledge/")
_WITHDRAWAL_MARKERS = (
    "Ensemble Consensus Approval withdrawn",
    "Ensemble Consensus Approval no longer stands",
    "<!-- holon-consensus-withdrawn:",
    "<!-- holon-approval-invalidated:",
)
_APPROVED_BODY_RE = re.compile(
    r"Ensemble Consensus Review\s*[\u2014\u2013-]\s*APPROVED\b"
    r"|Ensemble Consensus Verdict(?:\*\*|__)?\s*:\s*`?APPROVED`?\b"
)
_CHANGES_REQUESTED_BODY_RE = re.compile(
    r"Ensemble Consensus Review\s*[\u2014\u2013-]\s*CHANGES REQUESTED\b"
    r"|Ensemble Consensus Verdict(?:\*\*|__)?\s*:\s*`?CHANGES_REQUESTED`?\b"
)
_DIFF_HEADER_RE = re.compile(r"^diff --git a/.+ b/(.+)$")
_EVALUATED_SHA_RE = re.compile(
    r"Evaluated Commit SHA(?:\s*(?:\*\*|__)?\s*:\s*(?:\*\*|__)?)\s*`?([0-9a-fA-F]{7,40})`?\b"
)
_CARD_COLUMN_QUERY = (
    "query($owner: String!, $name: String!, $number: Int!, $status: String!) {"
    " repository(owner: $owner, name: $name) {"
    " issue(number: $number) { projectItems(first: 50) { nodes {"
    " project { number }"
    " fieldValueByName(name: $status) { ... on ProjectV2ItemFieldSingleSelectValue { name } }"
    " } } } } }"
)


class AcceptanceVerificationError(ValueError):
    pass


def comment_body(comment: Any) -> str:
    if isinstance(comment, str):
        return comment
    return str(comment.get("body") or "") if isinstance(comment, Mapping) else ""


def nested(payload: Any, *keys: str) -> Any:
    for key in keys:
        if not isinstance(payload, Mapping):
            return None
        payload = payload.get(key)
    return payload


def required_str(payload: Any, keys: tuple[str, ...], missing: str) -> str:
    value = nested(payload, *keys)
    if not isinstance(value, str) or not value:
        raise AcceptanceVerificationError(missing)
    return value


def gh_json(issues: GitHubIssues, args: list[str], subject: str) -> Any:
    result = issues._spawn(args)
    if not result.ok:
        raise AcceptanceVerificationError(f"could not read {subject}: {result.output or f'exit {result.returncode}'}")
    try:
        payload = json.loads(result.stdout)
    except (json.JSONDecodeError, TypeError):
        raise AcceptanceVerificationError(f"{subject} returned invalid JSON") from None
    if isinstance(payload, dict) and payload.get("errors"):
        raise AcceptanceVerificationError(f"{subject} returned GraphQL errors")
    return payload


def graphql_args(query: str, variables: Mapping[str, str | int]) -> list[str]:
    args = ["api", "graphql", "-f", f"query={query}"]
    for key, value in variables.items():
        # why: -f keeps strings as strings, while -F coerces integers for GraphQL Int variables
        args.extend(["-F" if isinstance(value, int) else "-f", f"{key}={value}"])
    return args


def matches_issue(pr: Mapping[str, Any], issue_number: int) -> bool:
    refs = pr.get("closingIssuesReferences")
    if isinstance(refs, list) and any(
        isinstance(r, Mapping) and type(r.get("number")) is int and r.get("number") == issue_number for r in refs
    ):
        return True
    pattern = re.compile(rf"(?<!\d)#{issue_number}(?!\d)")
    return bool(pattern.search(str(pr.get("body") or "")) or pattern.search(str(pr.get("title") or "")))


def commit_sha(entry: Mapping[str, Any]) -> str:
    for candidate in (nested(entry, "commit", "oid"), entry.get("headSha"), entry.get("commitOid")):
        if isinstance(candidate, str) and candidate:
            return candidate
    return ""


def is_bookkeeping_path(path: str) -> bool:
    normalized = path.lstrip("/")
    while normalized.startswith("./"):
        normalized = normalized[2:]
    return normalized.startswith(_BOOKKEEPING_PREFIXES)


def _repo_slug(issues: GitHubIssues, repo_slug: str | None) -> str:
    if repo_slug:
        return repo_slug
    repo = gh_json(issues, ["repo", "view", "--json", "owner,name"], "repository")
    owner = required_str(repo, ("owner", "login"), "repository owner is missing")
    return f"{owner}/{required_str(repo, ('name',), 'repository name is missing')}"


def verify_zero_code_delta(
    issues: GitHubIssues, base_sha: str, head_sha: str, subject: str, repo_slug: str | None = None
) -> None:
    if not base_sha or not head_sha:
        raise AcceptanceVerificationError(f"{subject} is missing commit SHA for delta check")
    if base_sha == head_sha:
        return
    endpoint = f"repos/{_repo_slug(issues, repo_slug)}/compare/{base_sha}...{head_sha}"
    payload = gh_json(issues, ["api", endpoint], f"compare {base_sha}...{head_sha} for {subject}")
    if not isinstance(payload, Mapping):
        raise AcceptanceVerificationError(f"compare for {subject} returned non-object")
    if (status := str(payload.get("status") or "").lower()) in {"behind", "diverged"}:
        raise AcceptanceVerificationError(f"{subject} commit {base_sha} is {status} relative to {head_sha}")
    if not isinstance(files := payload.get("files"), list):
        raise AcceptanceVerificationError(f"compare for {subject} returned no file list")
    if any(not isinstance(e, Mapping) or not isinstance(e.get("filename"), str) or not e["filename"] for e in files):
        raise AcceptanceVerificationError(f"compare for {subject} returned unreadable file entry")
    if non_bookkeeping := [e["filename"] for e in files if not is_bookkeeping_path(e["filename"])]:
        changed = ", ".join(non_bookkeeping)
        raise AcceptanceVerificationError(f"{subject} has non-bookkeeping code commits after {base_sha}: {changed}")


def _verify_any_sha_zero_delta(
    issues: GitHubIssues, candidate_shas: Sequence[str], head_sha: str, subject: str, fallback_msg: str
) -> None:
    last_error: AcceptanceVerificationError | None = None
    for sha in candidate_shas:
        try:
            verify_zero_code_delta(issues, sha, head_sha, subject)
            return
        except AcceptanceVerificationError as error:
            last_error = error
    raise last_error or AcceptanceVerificationError(fallback_msg)


def _commented_review_verdict(body: str) -> str | None:
    if any(marker in body for marker in _WITHDRAWAL_MARKERS):
        return "WITHDRAWN"
    if _CHANGES_REQUESTED_BODY_RE.search(body):
        return "CHANGES_REQUESTED"
    if "PENDING CI" in body.upper():
        return None
    return "APPROVED" if _APPROVED_BODY_RE.search(body) else None


def _latest_review_verdicts(reviews: list[Any]) -> dict[str, tuple[str, str, str]]:
    latest: dict[str, tuple[str, str, str]] = {}
    for index, review in enumerate(reviews):
        if not isinstance(review, Mapping):
            continue
        state = str(review.get("state") or "").upper()
        verdict = (
            state
            if state in {"APPROVED", "CHANGES_REQUESTED", "DISMISSED"}
            else _commented_review_verdict(comment_body(review))
            if state == "COMMENTED"
            else None
        )
        if verdict is not None:
            author = str(nested(review, "author", "login") or f"reviewer-{index}")
            latest[author] = (
                verdict,
                commit_sha(review),
                str(review.get("submittedAt") or review.get("createdAt") or ""),
            )
    return latest


def _withdrawal_comments(pr: Mapping[str, Any]) -> list[tuple[str, str]]:
    comments = pr.get("comments")
    if not isinstance(comments, list):
        return []
    return [
        (body, str(comment.get("createdAt") or comment.get("updatedAt") or "") if isinstance(comment, Mapping) else "")
        for comment in comments
        if any(marker in (body := comment_body(comment)) for marker in _WITHDRAWAL_MARKERS)
    ]


def _surviving_approved_shas(
    latest: Mapping[str, tuple[str, str, str]], withdrawals: list[tuple[str, str]]
) -> tuple[list[str], bool]:
    had_withdrawn = any(verdict in {"WITHDRAWN", "DISMISSED"} for verdict, _, _ in latest.values())
    approved_shas: list[str] = []
    for verdict, sha, review_ts in latest.values():
        if verdict != "APPROVED":
            continue
        withdrawn = any(
            (sha and sha in body) or not review_ts or not comment_ts or comment_ts >= review_ts
            for body, comment_ts in withdrawals
        )
        if withdrawn:
            had_withdrawn = True
        elif sha:
            approved_shas.append(sha)
    return approved_shas, had_withdrawn


def verify_consensus_review(issues: GitHubIssues, pr: Mapping[str, Any], head_sha: str) -> None:
    pr_number = pr["number"]
    if str(pr.get("reviewDecision") or "").upper() == "CHANGES_REQUESTED":
        raise AcceptanceVerificationError(f"PR #{pr_number} has changes requested at head {head_sha}")
    if not isinstance(reviews := pr.get("reviews"), list):
        raise AcceptanceVerificationError(f"PR #{pr_number} lacks review approval at head {head_sha}")
    latest = _latest_review_verdicts(reviews)
    if any(verdict == "CHANGES_REQUESTED" for verdict, _, _ in latest.values()):
        raise AcceptanceVerificationError(f"PR #{pr_number} has changes requested at head {head_sha}")
    withdrawals = _withdrawal_comments(pr)
    approved_shas, had_withdrawn = _surviving_approved_shas(latest, withdrawals)
    if not approved_shas:
        reason = "review approval was withdrawn" if (had_withdrawn or withdrawals) else "lacks review approval"
        raise AcceptanceVerificationError(f"PR #{pr_number} {reason} at head {head_sha}")
    _verify_any_sha_zero_delta(
        issues,
        list(reversed(approved_shas)),
        head_sha,
        f"PR #{pr_number} review approval",
        f"PR #{pr_number} lacks review approval at head {head_sha}",
    )


def _added_lines_by_path(diff_text: str) -> dict[str, list[str]]:
    added: dict[str, list[str]] = {}
    current: str | None = None
    for line in diff_text.splitlines():
        if line.startswith("diff --git "):
            match = _DIFF_HEADER_RE.match(line)
            current = match.group(1).lstrip("/") if match else None
        elif current is not None and line.startswith("+") and not line.startswith("+++"):
            added.setdefault(current, []).append(line[1:])
    return added


def verify_calibration_artifact(issues: GitHubIssues, pr: Mapping[str, Any], diff_text: str, head_sha: str) -> None:
    pr_number = pr["number"]
    files = pr.get("files")
    cal_paths = [
        path
        for item in (files if isinstance(files, list) else ())
        if isinstance(item, Mapping)
        and isinstance(item.get("path"), str)
        and (path := item["path"].lstrip("/")).startswith("plans/")
        and path.endswith("_calibration.md")
    ]
    if not cal_paths:
        raise AcceptanceVerificationError(f"PR #{pr_number} lacks committed plans/.../*_calibration.md at {head_sha}")
    added_by_path = _added_lines_by_path(diff_text)
    evaluated_shas = [
        match.group(1)
        for path in cal_paths
        if (match := next((m for line in added_by_path.get(path, ()) if (m := _EVALUATED_SHA_RE.search(line))), None))
    ]
    if not evaluated_shas:
        raise AcceptanceVerificationError(f"PR #{pr_number} calibration lacks Evaluated Commit SHA at {head_sha}")
    _verify_any_sha_zero_delta(
        issues,
        evaluated_shas,
        head_sha,
        f"PR #{pr_number} calibration",
        f"PR #{pr_number} lacks valid calibration at head {head_sha}",
    )


def _run_gh_json(gh: GhRunner, args: list[str]) -> Any | None:
    completed = gh(args)
    if completed.returncode != 0:
        return None
    try:
        payload = json.loads(completed.stdout)
    except (json.JSONDecodeError, TypeError):
        return None
    return None if isinstance(payload, dict) and payload.get("errors") else payload


def _find_open_pr_number(gh: GhRunner, repo: str, issue_number: int) -> str | None:
    prs = _run_gh_json(
        gh, ["pr", "list", "--repo", repo, "--state", "open", "--limit", "100", "--json", PR_LIST_FIELDS]
    )
    if not isinstance(prs, list):
        return None
    matched = [pr for pr in prs if isinstance(pr, Mapping) and matches_issue(pr, issue_number)]
    return str(matched[0]["number"]) if len(matched) == 1 and matched[0].get("number") else None


def _read_card_column(gh: GhRunner, repo: str, issue_number: int, project_number: int) -> str | None:
    if "/" not in repo:
        return None
    owner, name = repo.split("/", 1)
    variables = {"owner": owner, "name": name, "number": issue_number, "status": STATUS_FIELD}
    board = _run_gh_json(gh, graphql_args(_CARD_COLUMN_QUERY, variables))
    nodes = nested(board, "data", "repository", "issue", "projectItems", "nodes")
    for node in nodes if isinstance(nodes, list) else []:
        if (
            nested(node, "project", "number") == project_number
            and isinstance(column := nested(node, "fieldValueByName", "name"), str)
            and column
        ):
            return column
    return None


def build_promotion_state_reader(
    gh: GhRunner, project: tuple[str, int], repo: str
) -> Callable[[WorkEntry], PromotionState | None]:
    _, project_number = project

    def _read(entry: WorkEntry) -> PromotionState | None:
        card_id = card_id_for_entry(entry.entry_id)
        if card_id is None or not card_id.isdigit():
            return None
        issue_number = int(card_id)
        if (pr_number := _find_open_pr_number(gh, repo, issue_number)) is None:
            return None
        pr = _run_gh_json(gh, ["pr", "view", pr_number, "--repo", repo, "--json", "isDraft,headRefOid,comments"])
        if not isinstance(pr, Mapping) or not (head_sha := str(pr.get("headRefOid") or "").strip()):
            return None
        if (column := _read_card_column(gh, repo, issue_number, project_number)) is None:
            return None
        raw_comments = pr.get("comments")
        comments = tuple(comment_body(c) for c in raw_comments) if isinstance(raw_comments, list) else ()
        return PromotionState(bool(pr.get("isDraft")), head_sha, comments, column)

    return _read
