from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from typing import Any

from sandbox_executor.flow.github.issues import GitHubIssues
from sandbox_executor.orchestration.card_moves import COLUMN_IN_REVIEW
from sandbox_executor.orchestration.slot_lifecycle import READY_TO_MERGE_HEADING

PROJECT_NUMBER = 2
STATUS_FIELD = "Status"
HOLD_CLEARED_HEADING = "Hold cleared: flow finished, do not merge yet"
_PR_VIEW_FIELDS = "number,state,isDraft,headRefOid,statusCheckRollup,reviews,reviewDecision,comments,files"
_PR_LIST_FIELDS = "number,state,isDraft,headRefOid,title,body,closingIssuesReferences"
_GREEN_CONCLUSIONS = frozenset({"SUCCESS", "NEUTRAL", "SKIPPED"})
_GREEN_STATES = frozenset({"SUCCESS"})
_FAILED_CALIBRATION_WORDS = ("failed", "failure", "error", "incomplete", "not green", "not complete", "stale")
_PENDING_CALIBRATION_WORDS = ("will be added", "pending", "not yet", "in progress", "waiting")
_COMPLETED_CALIBRATION_RE = re.compile(
    r"\bcalibrat(?:ion|ed)\b[^\n.!?]{0,40}\b(?:complete(?:d)?|passed|green|verified|refreshed|generated)\b"
    r"|\b(?:complete(?:d)?|passed|green|verified)\b[^\n.!?]{0,20}\bcalibrat(?:ion|ed)\b"
)
_BACKTICK_TOKEN = re.compile(r"`([^`\n]+)`")
_PATH_TOKEN = re.compile(r"(?<![A-Za-z0-9_./-])([A-Za-z0-9_.-]+/[A-Za-z0-9_./-]+\.[A-Za-z0-9]+)")
_SYMBOL_TOKEN = re.compile(r"^[A-Za-z_][A-Za-z0-9_.]*(?:\(\))?$")
_BOARD_QUERY = (
    "query($owner: String!, $name: String!, $number: Int!, $project: Int!, $status: String!) {"
    " repository(owner: $owner, name: $name) {"
    " issue(number: $number) { projectItems(first: 50) { nodes { id project { number } } } }"
    " owner { ... on Organization { projectV2(number: $project) { id"
    " field(name: $status) { ... on ProjectV2SingleSelectField { id options { id name } } } } } } } }"
)
_SET_STATUS_MUTATION = (
    "mutation($project: ID!, $item: ID!, $field: ID!, $option: String!) {"
    " updateProjectV2ItemFieldValue(input: {projectId: $project, itemId: $item, fieldId: $field,"
    " value: {singleSelectOptionId: $option}}) { projectV2Item { id } } }"
)


class AcceptanceVerificationError(ValueError):
    pass


def render_ready_to_merge_comment(head_sha: str, issue_number: int) -> str:
    return (
        f"**{READY_TO_MERGE_HEADING}**\n\n"
        f"Acceptance criteria, CI, review approval, and calibration are verified at head `{head_sha}` "
        f"for issue #{issue_number}.\n\n"
        f'This comment supersedes "{HOLD_CLEARED_HEADING}".'
    )


def _comment_body(comment: Any) -> str:
    if isinstance(comment, str):
        return comment
    return str(comment.get("body") or "") if isinstance(comment, Mapping) else ""


def has_ready_to_merge_comment(comments: Sequence[Any], head_sha: str) -> bool:
    if not head_sha:
        return False
    return any(READY_TO_MERGE_HEADING in body and head_sha in body for body in (_comment_body(c) for c in comments))


def _gh_json(issues: GitHubIssues, args: list[str], subject: str) -> Any:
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


def _nested(payload: Any, *keys: str) -> Any:
    for key in keys:
        if not isinstance(payload, Mapping):
            return None
        payload = payload.get(key)
    return payload


def _required_str(payload: Any, keys: tuple[str, ...], missing: str) -> str:
    value = _nested(payload, *keys)
    if not isinstance(value, str) or not value:
        raise AcceptanceVerificationError(missing)
    return value


def _pr_ref_from_job(job: Mapping[str, Any]) -> str | None:
    payload = job.get("payload")
    if not isinstance(payload, Mapping):
        return None
    for key in ("pr_number", "pr_ref", "pr_url"):
        value = payload.get(key)
        if isinstance(value, int) and not isinstance(value, bool) and value > 0:
            return str(value)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


def _matches_issue(pr: Mapping[str, Any], issue_number: int) -> bool:
    refs = pr.get("closingIssuesReferences")
    if isinstance(refs, list) and any(
        isinstance(r, Mapping) and type(r.get("number")) is int and r.get("number") == issue_number for r in refs
    ):
        return True
    pattern = re.compile(rf"(?<!\d)#{issue_number}(?!\d)")
    return bool(pattern.search(str(pr.get("body") or "")) or pattern.search(str(pr.get("title") or "")))


def _resolve_pr_ref(issues: GitHubIssues, issue_number: int, job: Mapping[str, Any]) -> str:
    explicit = _pr_ref_from_job(job)
    if explicit is not None:
        return explicit
    prs = _gh_json(
        issues, ["pr", "list", "--state", "open", "--json", _PR_LIST_FIELDS], f"open PRs for issue #{issue_number}"
    )
    if not isinstance(prs, list):
        raise AcceptanceVerificationError(f"open PRs for issue #{issue_number} returned non-list")
    matched = [pr for pr in prs if isinstance(pr, Mapping) and _matches_issue(pr, issue_number)]
    if len(matched) != 1 or not matched[0].get("number"):
        raise AcceptanceVerificationError(f"no unique open pull request found for issue #{issue_number}")
    return str(matched[0]["number"])


def _load_pr(issues: GitHubIssues, issue_number: int, job: Mapping[str, Any]) -> dict[str, Any]:
    pr_ref = _resolve_pr_ref(issues, issue_number, job)
    data = _gh_json(issues, ["pr", "view", pr_ref, "--json", _PR_VIEW_FIELDS], f"PR {pr_ref}")
    if not isinstance(data, dict):
        raise AcceptanceVerificationError(f"PR {pr_ref} payload is not a JSON object")
    return data


def _criterion_targets(criterion: str) -> list[str]:
    targets = [
        token.rstrip("()")
        for raw in _BACKTICK_TOKEN.findall(criterion)
        if "_" in (token := raw.strip()) and _SYMBOL_TOKEN.fullmatch(token)
    ]
    for path in _PATH_TOKEN.findall(criterion):
        if path not in targets:
            targets.append(path)
    return targets


def _changed_files(pr: Mapping[str, Any]) -> set[str]:
    files = pr.get("files")
    if not isinstance(files, list):
        return set()
    return {str(item["path"]) for item in files if isinstance(item, Mapping) and isinstance(item.get("path"), str)}


def _verify_diff(issues: GitHubIssues, pr: Mapping[str, Any], criteria: Sequence[str], head_sha: str) -> None:
    pr_number = pr["number"]
    diff_result = issues._spawn(["pr", "diff", str(pr_number)])
    if not diff_result.ok:
        raise AcceptanceVerificationError(f"could not read diff for PR #{pr_number}: {diff_result.output}")
    diff_text = diff_result.stdout
    if criteria and not diff_text.strip():
        raise AcceptanceVerificationError(f"PR #{pr_number} diff at {head_sha} is empty")
    changed = _changed_files(pr)
    unmet = [
        f"{criterion} (missing {', '.join(missing)})"
        for criterion in criteria
        if (missing := [t for t in _criterion_targets(criterion) if t not in diff_text and t not in changed])
    ]
    if unmet:
        raise AcceptanceVerificationError(f"PR #{pr_number} diff at {head_sha} does not cover: {'; '.join(unmet)}")


def _commit_sha(entry: Mapping[str, Any]) -> str:
    oid = _nested(entry, "commit", "oid")
    if isinstance(oid, str) and oid:
        return oid
    for key in ("headSha", "commitOid"):
        if isinstance(entry.get(key), str) and entry[key]:
            return str(entry[key])
    return ""


def _check_is_green(check: Mapping[str, Any]) -> bool:
    if "conclusion" in check or "status" in check:
        status = str(check.get("status") or "").upper()
        conclusion = str(check.get("conclusion") or "").upper()
        return (not status or status == "COMPLETED") and conclusion in _GREEN_CONCLUSIONS
    return str(check.get("state") or "").upper() in _GREEN_STATES


def _verify_ci(pr: Mapping[str, Any], head_sha: str) -> list[Mapping[str, Any]]:
    checks = pr.get("statusCheckRollup")
    if not isinstance(checks, list) or not checks:
        raise AcceptanceVerificationError(f"PR #{pr['number']} has no CI checks at head {head_sha}")
    valid: list[Mapping[str, Any]] = []
    for item in checks:
        if not isinstance(item, Mapping):
            raise AcceptanceVerificationError(f"PR #{pr['number']} has unreadable CI check entry")
        name = str(item.get("name") or item.get("context") or "unnamed check")
        sha = _commit_sha(item)
        if sha and sha != head_sha:
            raise AcceptanceVerificationError(f"CI check {name!r} targets stale commit {sha} instead of {head_sha}")
        if not _check_is_green(item):
            raise AcceptanceVerificationError(f"CI check {name!r} is not green at head {head_sha}")
        valid.append(item)
    return valid


def _verify_review(pr: Mapping[str, Any], head_sha: str) -> None:
    pr_number = pr["number"]
    if str(pr.get("reviewDecision") or "").upper() == "CHANGES_REQUESTED":
        raise AcceptanceVerificationError(f"PR #{pr_number} has changes requested at head {head_sha}")
    reviews = pr.get("reviews")
    if not isinstance(reviews, list):
        raise AcceptanceVerificationError(f"PR #{pr_number} lacks review approval at head {head_sha}")
    latest_by_author: dict[str, tuple[str, str]] = {}
    for index, review in enumerate(reviews):
        if not isinstance(review, Mapping):
            continue
        state = str(review.get("state") or "").upper()
        if state in {"APPROVED", "CHANGES_REQUESTED"}:
            author = str(_nested(review, "author", "login") or f"reviewer-{index}")
            latest_by_author[author] = (state, _commit_sha(review))
    if any(state == "CHANGES_REQUESTED" for state, _ in latest_by_author.values()):
        raise AcceptanceVerificationError(f"PR #{pr_number} has changes requested at head {head_sha}")
    if not any(state == "APPROVED" and sha == head_sha for state, sha in latest_by_author.values()):
        raise AcceptanceVerificationError(f"PR #{pr_number} lacks review approval at head {head_sha}")


def _verify_calibration(pr: Mapping[str, Any], checks: Sequence[Mapping[str, Any]], head_sha: str) -> None:
    if any("calibrat" in str(check.get("name") or check.get("context") or "").lower() for check in checks):
        return
    comments = pr.get("comments")
    for comment in reversed(comments) if isinstance(comments, list) else ():
        body = _comment_body(comment)
        lowered = body.lower()
        if "calibrat" not in lowered or head_sha not in body:
            continue
        if any(word in lowered for word in _FAILED_CALIBRATION_WORDS):
            raise AcceptanceVerificationError(f"PR #{pr['number']} calibration failed at head {head_sha}")
        if any(word in lowered for word in _PENDING_CALIBRATION_WORDS):
            continue
        if _COMPLETED_CALIBRATION_RE.search(lowered):
            return
    raise AcceptanceVerificationError(f"PR #{pr['number']} lacks completed calibration at head {head_sha}")


def _promote_draft(issues: GitHubIssues, pr: Mapping[str, Any]) -> None:
    if not bool(pr.get("isDraft")):
        return
    result = issues._spawn(["pr", "ready", str(pr["number"])])
    if not result.ok:
        detail = result.output or f"exit {result.returncode}"
        raise AcceptanceVerificationError(f"failed to mark PR #{pr['number']} ready for review: {detail}")


def _post_ready_comment(issues: GitHubIssues, pr: Mapping[str, Any], head_sha: str, issue_number: int) -> None:
    comments = pr.get("comments")
    if isinstance(comments, list) and has_ready_to_merge_comment(comments, head_sha):
        return
    body = render_ready_to_merge_comment(head_sha, issue_number)
    result = issues._spawn(["pr", "comment", str(pr["number"]), "--body", body])
    if not result.ok:
        detail = result.output or f"exit {result.returncode}"
        raise AcceptanceVerificationError(
            f"failed to post {READY_TO_MERGE_HEADING} comment on PR #{pr['number']}: {detail}"
        )


def _project_item_id(board: Any) -> str:
    nodes = _nested(board, "data", "repository", "issue", "projectItems", "nodes")
    for node in nodes if isinstance(nodes, list) else []:
        item_id = _nested(node, "id")
        if _nested(node, "project", "number") == PROJECT_NUMBER and isinstance(item_id, str) and item_id:
            return item_id
    raise AcceptanceVerificationError(f"issue has no item on project {PROJECT_NUMBER}")


def _column_option_id(project: Any, column: str) -> tuple[str, str]:
    field = _nested(project, "field")
    field_id = _required_str(field, ("id",), f"project has no single-select {STATUS_FIELD} field")
    options = _nested(field, "options")
    for option in options if isinstance(options, list) else []:
        option_id = _nested(option, "id")
        if _nested(option, "name") == column and isinstance(option_id, str) and option_id:
            return field_id, option_id
    raise AcceptanceVerificationError(f"{STATUS_FIELD} field has no option named {column}")


def _graphql_args(query: str, variables: Mapping[str, str | int]) -> list[str]:
    args = ["api", "graphql", "-f", f"query={query}"]
    for key, value in variables.items():
        # why: -f keeps strings as strings, while -F coerces integers for GraphQL Int variables
        flag = "-F" if isinstance(value, int) else "-f"
        args.extend([flag, f"{key}={value}"])
    return args


def _move_card_in_review(issues: GitHubIssues, issue_number: int) -> None:
    repo = _gh_json(issues, ["repo", "view", "--json", "owner,name"], "repository")
    owner = _required_str(repo, ("owner", "login"), "repository owner is missing")
    name = _required_str(repo, ("name",), "repository name is missing")
    board_vars: dict[str, str | int] = {"owner": owner, "name": name, "number": issue_number}
    board_vars.update({"project": PROJECT_NUMBER, "status": STATUS_FIELD})
    board = _gh_json(
        issues, _graphql_args(_BOARD_QUERY, board_vars), f"project {PROJECT_NUMBER} board for issue #{issue_number}"
    )
    project = _nested(board, "data", "repository", "owner", "projectV2")
    project_id = _required_str(project, ("id",), f"project {PROJECT_NUMBER} is not readable")
    item_id = _project_item_id(board)
    field_id, option_id = _column_option_id(project, COLUMN_IN_REVIEW)
    mutation_vars = {"project": project_id, "item": item_id, "field": field_id, "option": option_id}
    _gh_json(
        issues,
        _graphql_args(_SET_STATUS_MUTATION, mutation_vars),
        f"project {PROJECT_NUMBER} status update to {COLUMN_IN_REVIEW}",
    )


def verify_and_promote_acceptance(
    issue_number: int, criteria: Sequence[str], job: Mapping[str, Any], issues: GitHubIssues
) -> str:
    pr = _load_pr(issues, issue_number, job)
    state = str(pr.get("state") or "").upper()
    pr_number = pr.get("number")
    if state == "MERGED":
        return f"GitHub issue #{issue_number} PR #{pr_number or 'unknown'} is already merged"
    if state != "OPEN" or not pr_number:
        raise AcceptanceVerificationError(
            f"PR #{pr_number or 'unknown'} for issue #{issue_number} is not open (state={state or 'unknown'})"
        )
    head_sha = str(pr.get("headRefOid") or "").strip()
    if not head_sha:
        raise AcceptanceVerificationError(f"PR #{pr_number} has no readable head SHA")
    _verify_diff(issues, pr, criteria, head_sha)
    checks = _verify_ci(pr, head_sha)
    _verify_review(pr, head_sha)
    _verify_calibration(pr, checks, head_sha)
    _promote_draft(issues, pr)
    _post_ready_comment(issues, pr, head_sha, issue_number)
    _move_card_in_review(issues, issue_number)
    return f"verified issue #{issue_number} PR #{pr_number} at {head_sha}; promoted and moved to {COLUMN_IN_REVIEW}"
