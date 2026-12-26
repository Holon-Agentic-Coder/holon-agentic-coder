from __future__ import annotations

import argparse
import contextlib
import json
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from sandbox_executor.acceptance_contract import (
    ACCEPTANCE_VERDICTS,
    AcceptanceReplyFailure,
    CriterionVerdict,
    read_acceptance_reply,
    verdict_entry,
)
from sandbox_executor.entrypoint import review_loop_prepare as _prepare
from sandbox_executor.entrypoint.review_loop_resolver import ResolverTurnError, run_budgeted_turn
from sandbox_executor.worktree_head import head_guard

ACCEPTANCE_CHECK_ROLE = "Acceptance check"
REPLY_RELATIVE_PATH = Path(".holon", "review", "acceptance", "reply.json")
REPLY_SCHEMA = json.dumps(
    {
        "head_sha": "<the head SHA given above>",
        "criteria": [
            {
                "criterion": "<the criterion text exactly as listed>",
                "verdict": " or ".join(ACCEPTANCE_VERDICTS),
                "reason": "<a non-empty reason naming what in the diff decides the verdict>",
                "evidence": ["<diff paths or lines that support the verdict>"],
                "run_only_paths": ["<paths whose behaviour can only be confirmed by running them>"],
            }
        ],
    },
    indent=2,
)


@dataclass(frozen=True)
class AcceptanceRequest:
    criteria: list[str]
    diff: str
    head_sha: str


def _request_texts(raw_criteria: Any) -> list[str] | None:
    if not isinstance(raw_criteria, list):
        return None
    texts = [entry.get("text") for entry in raw_criteria if isinstance(entry, dict)]
    if len(texts) != len(raw_criteria) or not all(isinstance(text, str) and text.strip() for text in texts):
        return None
    return texts


def load_acceptance_request(request_file: str | None) -> AcceptanceRequest | AcceptanceReplyFailure:
    if not request_file:
        return AcceptanceReplyFailure("no --acceptance-request-file was given")
    try:
        raw = json.loads(Path(request_file).read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        return AcceptanceReplyFailure(f"the acceptance request could not be read: {type(exc).__name__}")
    texts = _request_texts(raw.get("criteria")) if isinstance(raw, dict) else None
    if texts is None or not isinstance(raw.get("diff"), str) or not isinstance(raw.get("head_sha"), str):
        return AcceptanceReplyFailure("the acceptance request is not a criteria, diff and head_sha object")
    return AcceptanceRequest(texts, raw["diff"], raw["head_sha"])


def acceptance_prompt(request: AcceptanceRequest, reply_path: Path) -> str:
    listed = "\n".join(f"- {criterion}" for criterion in request.criteria)
    return "\n\n".join(
        [
            "Judge whether the diff below meets each acceptance criterion. Judge from the diff alone.",
            f"Head SHA: {request.head_sha}",
            f"Acceptance criteria:\n{listed}",
            f"Diff against the base branch:\n```diff\n{request.diff}\n```",
            f"Write only this JSON object to {reply_path}, with one entry per criterion:\n{REPLY_SCHEMA}",
            (
                "Answer 'met' when the diff shows the criterion is met, 'unmet' when the diff fails to meet it, "
                "or 'not shown by a diff' when the criterion asks for something a diff alone cannot prove "
                "(such as tests or CI passing, or a live run)."
            ),
        ]
    )


def _judged_criteria(
    request: AcceptanceRequest, repo_dir: str, agent_model: tuple[str, str]
) -> tuple[CriterionVerdict, ...] | AcceptanceReplyFailure:
    reply_path = Path(repo_dir) / REPLY_RELATIVE_PATH
    reply_path.parent.mkdir(parents=True, exist_ok=True)
    with contextlib.suppress(FileNotFoundError):
        reply_path.unlink()
    agent_name, model_name = agent_model
    try:
        prompt = acceptance_prompt(request, reply_path)
        run_budgeted_turn(repo_dir, agent_name, model_name, prompt, ACCEPTANCE_CHECK_ROLE)
    except (ResolverTurnError, AttributeError) as exc:
        return AcceptanceReplyFailure(str(exc))
    try:
        return read_acceptance_reply(reply_path, request.head_sha, request.criteria)
    finally:
        with contextlib.suppress(OSError):
            reply_path.unlink()


def _check_result(
    request: AcceptanceRequest | AcceptanceReplyFailure, repo_dir: str, agent_model: tuple[str, str]
) -> dict[str, Any]:
    if isinstance(request, AcceptanceReplyFailure):
        return {"status": "failed", "cause": request.cause}
    judged = _judged_criteria(request, repo_dir, agent_model)
    if isinstance(judged, AcceptanceReplyFailure):
        return {"status": "failed", "cause": judged.cause}
    return {"status": "ok", "head_sha": request.head_sha, "verdicts": [verdict_entry(v) for v in judged]}


def run(args: argparse.Namespace, repo_dir: str, agent_name: str, model_name: str, head_branch: str) -> int:
    request = load_acceptance_request(args.acceptance_request_file)
    # why: the acceptance turn runs in the shared worktree and may leave HEAD off the branch
    with head_guard(repo_dir, head_branch, "acceptance check turn", lambda message: print(message, file=sys.stderr)):
        result = _check_result(request, repo_dir, (agent_name, model_name))
    _prepare._write_json_result_file(args.result_file, result)
    return 0 if result["status"] == "ok" else 1
