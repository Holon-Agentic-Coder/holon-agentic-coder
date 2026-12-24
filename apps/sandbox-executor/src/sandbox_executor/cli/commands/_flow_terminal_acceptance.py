from __future__ import annotations

import re
from pathlib import PurePosixPath
from typing import Any

from sandbox_executor.cli.commands._flow_terminal_acceptance_failure import (
    changed_paths_not_read_result,
    issue_not_fetched_result,
    unreadable_patch_fields,
)
from sandbox_executor.cli.commands._flow_terminal_gate import TerminalVerdict
from sandbox_executor.flow.context import FlowContext
from sandbox_executor.flow.github.adapter import GitHubAdapter, parse_gh_json
from sandbox_executor.flow.github.pr_body_limit import file_list_within_body_limit
from sandbox_executor.flow.pr_changed_files import (
    PullRequestPatch,
    read_head_changed_paths,
    read_pull_request_patch,
)

_RESOLUTION_MARKER_PREFIX = "<!-- holon-acceptance-sync:"
_UNREADABLE_PATCH_REASON = "pr_diff_unavailable"
_CHECKBOX_RE = re.compile(r"^(\s*[-*]\s+\[)([ xX])(\]\s+)(.+)$")
_FENCE_RE = re.compile(r"^\s*(?:```|~~~)")
_URL_RE = re.compile(r"https?://[^\s)\]>\"'`]+")
_BACKTICK_PATH_RE = re.compile(r"(?:[A-Za-z0-9_.-]+/[A-Za-z0-9_./-]+|[A-Za-z0-9_.-]+\.(?:py|md|json|toml|yaml|yml|sh))")
_FILE_PATH_RE = re.compile(r"(?:[A-Za-z0-9_.-]+/)*[A-Za-z0-9_.-]+\.(?:py|md|json|toml|yaml|yml|sh)\b")
_BACKTICK_TOKEN_RE = re.compile(r"`([^`\n]+)`")
_REUSE_IMPORT_PATH_RE = re.compile(r"\b(?:reuses?|imports?)\s+`?([A-Za-z0-9_./-]+)`?", re.IGNORECASE)
_SYMBOL_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_.]*$")
_CLOSING_ISSUE_NUM_RE = re.compile(r"#?(\d+)\s*$")
_ISSUE_COMMENT_URL_RE = re.compile(r"issuecomment-(\d+)")
_WORD_RE = re.compile(r"[a-zA-Z_][a-zA-Z0-9_]*")
_TEST_CI_KEYWORDS = frozenset({"pytest", "tests", "test", "ci", "lint", "check"})
_COMMENTS_ENDPOINT = "repos/{owner}/{repo}/issues/comments"
_CLOSING_KEYWORDS = r"(?:close[sd]?|fix(?:e[sd])?|resolve[sd]?)"


def _resolve_issue_number(context: FlowContext) -> int | None:
    for raw in (context.closing_issue, context.intent_data.get("work_item")):
        if isinstance(raw, int) and not isinstance(raw, bool) and raw > 0:
            return raw
        if isinstance(raw, str) and (m := _CLOSING_ISSUE_NUM_RE.search(raw.strip())) and (val := int(m.group(1))) > 0:
            return val
    return None


def _is_ci_green(verdict: TerminalVerdict) -> bool:
    if isinstance(ci_green := getattr(verdict, "ci_green", None), bool):
        return ci_green
    ci = verdict.ci
    return isinstance(ci, dict) and ci.get("failed") == 0 and ci.get("pending") == 0 and int(ci.get("total") or 0) > 0


def _comment_numeric_id(comment: dict[str, Any]) -> str | None:
    for key in ("databaseId", "id"):
        value = comment.get(key)
        if isinstance(value, int) and not isinstance(value, bool) and value > 0:
            return str(value)
        if isinstance(value, str) and value.isdecimal() and int(value) > 0:
            return value
    url = comment.get("url")
    match = _ISSUE_COMMENT_URL_RE.search(url) if isinstance(url, str) else None
    return match.group(1) if match else None


def _parse_checkboxes(markdown: str, source: str, comment_id: str | None) -> list[dict[str, Any]]:
    boxes: list[dict[str, Any]] = []
    in_fence = False
    for idx, line in enumerate(markdown.splitlines()):
        if _FENCE_RE.match(line):
            in_fence = not in_fence
        elif not in_fence and (m := _CHECKBOX_RE.match(line)):
            row = {"source": source, "comment_id": comment_id, "line_index": idx}
            boxes.append({**row, "checked": m.group(2).lower() == "x", "text": m.group(4).strip()})
    return boxes


def _collect_issue_boxes(issue_data: dict[str, Any]) -> list[dict[str, Any]]:
    boxes = _parse_checkboxes(str(issue_data.get("body") or ""), "body", None)
    for comment in issue_data.get("comments") or []:
        if isinstance(comment, dict) and _RESOLUTION_MARKER_PREFIX not in (body := str(comment.get("body") or "")):
            boxes.extend(_parse_checkboxes(body, "comment", _comment_numeric_id(comment)))
    return boxes


def _extract_path_tokens(text: str) -> list[str]:
    cleaned = _URL_RE.sub(" ", text)
    tokens = [
        tok
        for raw in _BACKTICK_TOKEN_RE.findall(cleaned)
        if (tok := raw.strip().rstrip(".")) and _BACKTICK_PATH_RE.fullmatch(tok)
    ]
    unquoted = _BACKTICK_TOKEN_RE.sub(" ", cleaned)
    tokens.extend(raw.rstrip(".") for raw in _FILE_PATH_RE.findall(unquoted))
    return list(dict.fromkeys(tok for tok in tokens if tok))


def _extract_symbol_tokens(text: str, path_tokens: list[str]) -> list[str]:
    path_set = set(path_tokens)
    tokens = [
        tok
        for raw in _BACKTICK_TOKEN_RE.findall(_URL_RE.sub(" ", text))
        if (tok := raw.strip()) not in path_set
        and "/" not in tok
        and not _BACKTICK_PATH_RE.fullmatch(tok)
        and _SYMBOL_RE.fullmatch(tok)
    ]
    return list(dict.fromkeys(tokens))


def _extract_reused_path_tokens(text: str, path_tokens: list[str]) -> set[str]:
    path_set = set(path_tokens)
    cleaned = _URL_RE.sub(" ", text)
    return {tok for raw in _REUSE_IMPORT_PATH_RE.findall(cleaned) if (tok := raw.rstrip(".")) in path_set}


def _needs_full_diff(raw_boxes: list[dict[str, Any]]) -> bool:
    for box in raw_boxes:
        if box["checked"]:
            continue
        text = str(box["text"])
        paths = _extract_path_tokens(text)
        if paths and _extract_reused_path_tokens(text, paths):
            return True
        if (
            not paths
            and _TEST_CI_KEYWORDS.isdisjoint(map(str.lower, _WORD_RE.findall(text)))
            and _extract_symbol_tokens(text, paths)
        ):
            return True
    return False


def _path_matches_changed(tok: str, changed_paths: list[str]) -> bool:
    clean = tok.lstrip("./")
    if tok.endswith("/"):
        dir_base = clean.rstrip("/")
        if not dir_base:
            return False
        dir_prefix = f"{dir_base}/"
        return any(p.startswith(dir_prefix) or f"/{dir_prefix}" in p for p in changed_paths)
    return any(p == clean or p.endswith(f"/{clean}") for p in changed_paths)


def _reused_path_in_diff(tok: str, diff_text: str) -> bool:
    if not diff_text:
        return False
    clean = tok.lstrip("./")
    stem = PurePosixPath(clean).stem
    return clean in diff_text or (bool(stem) and stem != "__init__" and stem in diff_text)


def _unproven_paths(
    path_tokens: list[str], changed_paths: list[str], reused_paths: set[str], diff_text: str
) -> list[str]:
    return [
        tok
        for tok in path_tokens
        if not _path_matches_changed(tok, changed_paths)
        and not (tok in reused_paths and _reused_path_in_diff(tok, diff_text))
    ]


def _missing_symbol(symbols: list[str], diff_text: str, changed_paths: list[str]) -> str | None:
    haystack = f"{diff_text}\n" + "\n".join(changed_paths)
    return next((sym for sym in symbols if sym not in haystack), None)


def _evaluate_path_box(
    text: str, path_tokens: list[str], changed_paths: list[str], patch: PullRequestPatch
) -> tuple[bool, str]:
    reused_paths = _extract_reused_path_tokens(text, path_tokens)
    unproven = _unproven_paths(path_tokens, changed_paths, reused_paths, patch.text)
    definitely_missing = [tok for tok in unproven if patch.unread_reason is None or tok not in reused_paths]
    if definitely_missing:
        return False, f"missing changed path: {definitely_missing[0]}"
    return (False, _UNREADABLE_PATCH_REASON) if unproven else (True, "changed_path_matched")


def _evaluate_box(
    box: dict[str, Any], changed_paths: list[str], ci_green: bool, patch: PullRequestPatch
) -> tuple[bool, str]:
    if box["checked"]:
        return True, "already_checked"
    text = str(box["text"])
    if path_tokens := _extract_path_tokens(text):
        return _evaluate_path_box(text, path_tokens, changed_paths, patch)
    if not _TEST_CI_KEYWORDS.isdisjoint(map(str.lower, _WORD_RE.findall(text))):
        return (ci_green, "ci_green" if ci_green else "ci_not_green")
    if missing_sym := _missing_symbol(_extract_symbol_tokens(text, path_tokens), patch.text, changed_paths):
        patch_read_completely = patch.unread_reason is None
        return False, f"missing symbol in diff: {missing_sym}" if patch_read_completely else _UNREADABLE_PATCH_REASON
    return (True, "diff_and_ci_green") if (changed_paths and ci_green) else (False, "empty_diff_or_ci_not_green")


def _tick_markdown_lines(markdown: str, line_indices: set[int]) -> str:
    lines = markdown.splitlines(keepends=True)
    for index in line_indices:
        if 0 <= index < len(lines):
            lines[index] = lines[index].replace("[ ]", "[x]", 1)
    return "".join(lines)


def _newly_met_comment_indices(evaluated: list[dict[str, Any]]) -> dict[str, set[int]]:
    updates: dict[str, set[int]] = {}
    for box in evaluated:
        if box["source"] == "comment" and box["comment_id"] and not box["was_checked"] and box["met"]:
            updates.setdefault(box["comment_id"], set()).add(box["line_index"])
    return updates


def _sync_issue_ticks(
    adapter: GitHubAdapter, issue_number: int, issue_data: dict[str, Any], evaluated: list[dict[str, Any]]
) -> None:
    body_idx = {b["line_index"] for b in evaluated if b["source"] == "body" and not b["was_checked"] and b["met"]}
    if body_idx:
        updated = _tick_markdown_lines(str(issue_data.get("body") or ""), body_idx)
        adapter.gh(["issue", "edit", str(issue_number), "--body", updated])
    comment_updates = _newly_met_comment_indices(evaluated)
    for comment in issue_data.get("comments") or []:
        cid = _comment_numeric_id(comment) if isinstance(comment, dict) else None
        if cid and cid in comment_updates:
            ticked = _tick_markdown_lines(str(comment.get("body") or ""), comment_updates[cid])
            adapter.gh(["api", "-X", "PATCH", f"{_COMMENTS_ENDPOINT}/{cid}", "-f", f"body={ticked}"])


def _definitely_unmet_texts(evaluated: list[dict[str, Any]]) -> list[str]:
    return [b["text"] for b in evaluated if not b["met"] and b["reason"] != _UNREADABLE_PATCH_REASON]


def _resolution_row(box: dict[str, Any]) -> str:
    if box["met"]:
        return f"- met: {box['text']}"
    status = "not checked" if box["reason"] == _UNREADABLE_PATCH_REASON else "unmet"
    return f"- {status}: {box['text']} ({box['reason']})"


def _sync_resolution_comment(
    adapter: GitHubAdapter,
    issue_number: int,
    issue_data: dict[str, Any],
    verdict: TerminalVerdict,
    evaluated: list[dict[str, Any]],
) -> None:
    marker = f"{_RESOLUTION_MARKER_PREFIX}pr-{verdict.pr_number} -->"
    heading = "All acceptance criteria met" if all(b["met"] for b in evaluated) else "Acceptance criteria partially met"
    header = f"**{heading}** — verified against PR #{verdict.pr_number} at head `{verdict.head_sha}`."
    body = "\n".join([header, "", *map(_resolution_row, evaluated), "", marker])
    for comment in issue_data.get("comments") or []:
        if not isinstance(comment, dict) or marker not in str(comment.get("body") or ""):
            continue
        if str(comment.get("body") or "").strip() == body.strip():
            return
        if cid := _comment_numeric_id(comment):
            adapter.gh(["api", "-X", "PATCH", f"{_COMMENTS_ENDPOINT}/{cid}", "-f", f"body={body}"])
            return
        break
    adapter.gh(["issue", "comment", str(issue_number), "--body", body])


def _rewrite_closing_to_refs(adapter: GitHubAdapter, pr_number: str, issue_number: int) -> bool:
    proc = adapter.gh(["pr", "view", str(pr_number), "--json", "body"])
    data = parse_gh_json(proc.stdout) if proc.returncode == 0 else None
    if not isinstance(data, dict):
        return False
    body = str(data.get("body") or "")
    updated = re.sub(rf"\b{_CLOSING_KEYWORDS}\s+#{issue_number}\b", f"Refs #{issue_number}", body, flags=re.IGNORECASE)
    if updated == body:
        return False
    bounded = file_list_within_body_limit(updated)
    return adapter.gh(["pr", "edit", str(pr_number), "--body", bounded]).returncode == 0


def _acceptance_result(
    issue_number: int, head_sha: str, evaluated: list[dict[str, Any]], unread_reason: str | None
) -> dict[str, Any]:
    boxes = [{"text": b["text"], "source": b["source"], "met": b["met"], "reason": b["reason"]} for b in evaluated]
    all_met = all(b["met"] for b in evaluated)
    meta = {"checked": True, "all_met": all_met, "issue_number": issue_number, "head_sha": head_sha}
    result = {**meta, "boxes": boxes, "unmet_boxes": _definitely_unmet_texts(evaluated)}
    unreadable = [b["text"] for b in evaluated if b["reason"] == _UNREADABLE_PATCH_REASON]
    if not unreadable or unread_reason is None:
        return result
    return {**result, **unreadable_patch_fields(unreadable, unread_reason)}


def _fetch_issue_data(adapter: GitHubAdapter, issue_number: int) -> dict[str, Any] | None:
    proc = adapter.gh(["issue", "view", str(issue_number), "--json", "body,comments"])
    data = parse_gh_json(proc.stdout) if proc.returncode == 0 else None
    return data if isinstance(data, dict) else None


def _evaluate_all_boxes(
    raw_boxes: list[dict[str, Any]], changed_paths: list[str], ci_green: bool, patch: PullRequestPatch
) -> list[dict[str, Any]]:
    results: list[dict[str, Any]] = []
    for box in raw_boxes:
        met, reason = _evaluate_box(box, changed_paths, ci_green, patch)
        results.append({**box, "was_checked": box["checked"], "met": met, "reason": reason})
    return results


def verify_and_sync_acceptance(
    adapter: GitHubAdapter, context: FlowContext, verdict: TerminalVerdict
) -> dict[str, Any]:
    issue_number = _resolve_issue_number(context)
    if context.dry_run or not verdict.ready or issue_number is None:
        return {"checked": False, "all_met": True, "boxes": []}
    issue_data = _fetch_issue_data(adapter, issue_number)
    if issue_data is None:
        return issue_not_fetched_result(issue_number, verdict.head_sha)
    if not (raw_boxes := _collect_issue_boxes(issue_data)):
        return _acceptance_result(issue_number, verdict.head_sha, [], None)
    changed_paths = read_head_changed_paths(adapter.gh, verdict.pr_number, adapter.repo_dir)
    if isinstance(changed_paths, str):
        return changed_paths_not_read_result(issue_number, verdict.head_sha, changed_paths)
    patch = PullRequestPatch("")
    if _needs_full_diff(raw_boxes):
        patch = read_pull_request_patch(adapter.gh, verdict.pr_number, adapter.repo_dir)
    evaluated = _evaluate_all_boxes(raw_boxes, list(changed_paths), _is_ci_green(verdict), patch)
    _sync_issue_ticks(adapter, issue_number, issue_data, evaluated)
    _sync_resolution_comment(adapter, issue_number, issue_data, verdict, evaluated)
    if _definitely_unmet_texts(evaluated):
        _rewrite_closing_to_refs(adapter, verdict.pr_number, issue_number)
    return _acceptance_result(issue_number, verdict.head_sha, evaluated, patch.unread_reason)
