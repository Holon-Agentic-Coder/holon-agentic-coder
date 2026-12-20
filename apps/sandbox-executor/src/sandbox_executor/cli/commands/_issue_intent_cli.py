from __future__ import annotations

import argparse
import contextlib
import json
import tempfile
from collections.abc import Generator, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from sandbox_executor.flow.github.issues import GitHubIssues, load_open_issue
from sandbox_executor.flow.github.pr_links import IssueReference, parse_issue_reference, qualify_issue_reference
from sandbox_executor.flow.github.watch_merges import MergeWatchError, repo_from_remote
from sandbox_executor.intent_scope_check import DraftIntent, ScopeEntry
from sandbox_executor.issue_assumptions import issue_assumption_fields
from sandbox_executor.issue_intent import intent_from_issue
from sandbox_executor.issue_scope import infer_scope, scope_fields, tracked_paths
from sandbox_executor.ref_names import root_intent_slug


@dataclass(frozen=True)
class ResolvedIssueIntent:
    qualified_ref: str
    intent: dict[str, Any]


def _origin_slug(repo_root: str | Path) -> str | None:
    try:
        return repo_from_remote(str(repo_root))
    except MergeWatchError:
        return None


def qualify_cli_issue(issue_ref: str, repo_root: str | Path) -> tuple[IssueReference, str]:
    parsed = parse_issue_reference(issue_ref)
    origin = _origin_slug(repo_root)
    qualified = qualify_issue_reference(parsed, origin if parsed.owner is None else None)
    repository = qualified.partition("#")[0]
    if origin is not None and repository.casefold() != origin.casefold():
        raise ValueError(f"--issue names {qualified} but the target repository's origin is {origin}")
    return parsed, qualified


def resolve_issue_intent(issue_ref: str, repo_root: str | Path) -> ResolvedIssueIntent:
    parsed, qualified = qualify_cli_issue(issue_ref, repo_root)
    root = str(repo_root)
    issues = GitHubIssues(root)
    issue_context, failure = load_open_issue(issues, parsed.number)
    if failure is not None:
        raise ValueError(f"--issue {failure}")
    if issue_context is None:
        raise ValueError(f"--issue {qualified} could not be read from the target repository")
    intent = intent_from_issue(issue_context)
    body = str(issue_context.get("body") or "")
    inferred_files = infer_scope(body, tracked_paths(root))
    inferred_scope = scope_fields(inferred_files)
    slug = root_intent_slug(intent, intent["goal"] or "task") or f"issue-{parsed.number}"
    seeded = {
        **intent,
        "slug": slug,
        **inferred_scope,
        **issue_assumption_fields(inferred_files, intent["acceptance_criteria"]),
    }
    return ResolvedIssueIntent(qualified_ref=qualified, intent=seeded)


@contextlib.contextmanager
def temporary_intent_file(intent: Mapping[str, Any]) -> Generator[Path]:
    with tempfile.TemporaryDirectory(prefix="holon-issue-intent-") as tmp_dir:
        intent_path = Path(tmp_dir) / "intent.json"
        intent_path.write_text(json.dumps(dict(intent), indent=2), encoding="utf-8")
        yield intent_path


def draft_from_intent(intent: Mapping[str, Any], label: str) -> DraftIntent:
    raw_scope = intent.get("scope")
    if not isinstance(raw_scope, list):
        raise ValueError(f"intent {label} has no 'scope' list")
    criteria = intent.get("acceptance_criteria") or []
    if not isinstance(criteria, list):
        raise ValueError(f"intent {label} has an 'acceptance_criteria' value that is not a list")
    scope = [ScopeEntry.parse(str(entry)) for entry in raw_scope if str(entry).strip()]
    return DraftIntent(scope=scope, acceptance_criteria=[str(item) for item in criteria], payload=dict(intent))


def _non_empty_slug(mapping: Any) -> str | None:
    if not isinstance(mapping, Mapping):
        return None
    value = mapping.get("slug")
    if isinstance(value, str):
        stripped = value.strip()
        if stripped:
            return stripped
    return None


def stage1_slug_from_flow(context: Any, result_dict: Mapping[str, Any]) -> str | None:
    stage_results = getattr(context, "stage_results", None)
    if isinstance(stage_results, Mapping):
        intent_res = stage_results.get("intent")
        if slug := _non_empty_slug(getattr(intent_res, "payload", None)):
            return slug
    if slug := _non_empty_slug(getattr(context, "intent_data", None)):
        return slug
    return _non_empty_slug(result_dict.get("intent_data"))


def report_issue_stage1_slug(args: argparse.Namespace, context: Any, result_dict: dict[str, Any]) -> None:
    is_issue_flow = getattr(args, "issue", None) is not None or bool(getattr(context, "closing_issue", None))
    if not is_issue_flow:
        return
    slug = stage1_slug_from_flow(context, result_dict)
    if not slug:
        return
    result_dict["slug"] = slug
    if not getattr(args, "json", False):
        print(f"STAGE1_SLUG: {slug}")
