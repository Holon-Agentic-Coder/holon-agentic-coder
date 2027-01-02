from __future__ import annotations

from collections.abc import Sequence

from sandbox_executor.flow.context import FlowContext
from sandbox_executor.flow.review.approval_revision import _PASS_INTENT_REVISION_KEY
from sandbox_executor.flow.review.delta_review import addressed_findings, current_decision, set_current
from sandbox_executor.flow.review.delta_review_git import DeltaRepo, _pathspecs
from sandbox_executor.flow.review.delta_review_mode import FULL, ReviewMode
from sandbox_executor.redaction import redact_agent_secrets
from sandbox_executor.review_intent_section import intent_section_of, intent_section_revision, place_intent_section
from sandbox_executor.review_request import (
    ReviewRequest,
    ScopedDelta,
    ScopedInputs,
    bound_review_diff,
    format_delta_body,
)
from sandbox_executor.review_target import ReviewTarget

CONTEXT_FILES_FACTOR = 4


def _bounded_text(text: str, cap: int) -> str:
    data = text.encode("utf-8")
    if len(data) <= cap:
        return text
    kept = data[:cap].decode("utf-8", "ignore")
    return f"{kept}\n[... truncated: {len(data) - cap} more bytes not shown]"


def _context_files(
    git: DeltaRepo, head: str, paths: Sequence[str], cap: int
) -> tuple[tuple[tuple[str, str], ...], tuple[str, ...], tuple[str, ...]]:
    shown: list[tuple[str, str]] = []
    truncated: list[str] = []
    omitted: list[str] = []
    total = 0
    for path in paths:
        text = git.file_at(head, path)
        if text is None:
            continue
        if total >= cap * CONTEXT_FILES_FACTOR:
            omitted.append(path)
            continue
        redacted = redact_agent_secrets(text)
        bounded = _bounded_text(redacted, cap)
        if bounded != redacted:
            truncated.append(path)
        shown.append((path, bounded))
        total += len(bounded.encode("utf-8"))
    return tuple(shown), tuple(truncated), tuple(omitted)


def build_delta_request(
    context: FlowContext, target: ReviewTarget, decision: ReviewMode, iteration: int, pr_text: tuple[str, str]
) -> ReviewRequest:
    head, repo_dir = target.head_sha, context.target_worktree
    git = DeltaRepo(repo_dir)
    if not decision.scoped or not head or head != decision.head:
        raise RuntimeError("the scoped decision is not for the reviewed head")
    raw_diff = git.git_text(["diff", "--no-renames", decision.base, head, *_pathspecs(decision.paths)])
    diff_text = redact_agent_secrets(bound_review_diff(raw_diff))
    if not diff_text.strip():
        raise RuntimeError("the scoped delta diff is empty")
    files, truncated, omitted = _context_files(git, head, decision.paths, decision.context_bytes)
    addressed = tuple(addressed_findings(context))
    # why: the body of an existing pull request wins over the given one, which alone carries the effective intent
    described = place_intent_section(target.body or pr_text[1], intent_section_of(pr_text[1]))
    context.review_state[_PASS_INTENT_REVISION_KEY] = intent_section_revision(intent_section_of(described))
    body = format_delta_body(described, ScopedDelta(decision.base, head, files, addressed, omitted))
    shown = tuple(path for path, _ in files)
    inputs = ScopedInputs(
        files_in_full=tuple(path for path in shown if path not in truncated),
        files_truncated=truncated,
        files_in_diff_only=tuple(path for path in decision.paths if path not in shown),
        finding_ids=tuple(str(row.get("id")) for row in addressed),
    )
    title = target.title or pr_text[0]
    return ReviewRequest(repo_dir, head, decision.base, title, body, diff_text, iteration, inputs)


def scoped_review_request(
    context: FlowContext, target: ReviewTarget, iteration: int, pr_text: tuple[str, str]
) -> ReviewRequest | None:
    decision = current_decision(context)
    if not decision.scoped:
        return None
    try:
        return build_delta_request(context, target, decision, iteration, pr_text)
    except Exception as exc:
        set_current(context, ReviewMode(FULL, "scoped request failed", decision.head))
        context.log(
            f"[Review Loop] Iteration {iteration}: scoped request failed; falling back to full: "
            f"{redact_agent_secrets(str(exc))}"
        )
        return None
