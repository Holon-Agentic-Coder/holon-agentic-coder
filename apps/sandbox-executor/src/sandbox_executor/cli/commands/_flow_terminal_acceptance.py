from __future__ import annotations

import re
from typing import Any

from sandbox_executor.cli.commands._flow_terminal_gate import TerminalVerdict
from sandbox_executor.flow.context import FlowContext
from sandbox_executor.flow.github.adapter import GitHubAdapter, parse_gh_json

_RESOLUTION_MARKER_PREFIX = "<!-- holon-acceptance-sync:"
_CHECKBOX_RE = re.compile(r"^(\s*[-*]\s+\[)([ xX])(\]\s+)(.+)$")
_FENCE_RE = re.compile(r"^\s*(?:```|~~~)")
_PATH_TOKEN_RE = re.compile(r"(?:[A-Za-z0-9_.-]+/[A-Za-z0-9_./-]+|[A-Za-z0-9_.-]+\.(?:py|md|json|toml|yaml|yml|sh))")
_BACKTICK_TOKEN_RE = re.compile(r"`([^`\n]+)`")
_SYMBOL_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_.]*$")
_CLOSING_ISSUE_NUM_RE = re.compile(r"#?(\d+)\s*$")
_ISSUE_COMMENT_URL_RE = re.compile(r"issuecomment-(\d+)")
_WORD_RE = re.compile(r"[a-zA-Z_][a-zA-Z0-9_]*")
_TEST_CI_KEYWORDS = frozenset({"pytest", "tests", "test", "ci", "lint", "check"})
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
    tokens = [raw.rstrip(".") for raw in _PATH_TOKEN_RE.findall(text)]
    return list(dict.fromkeys(tok for tok in tokens if tok and not tok.startswith(("http://", "https://"))))


def _extract_symbol_tokens(text: str, path_tokens: list[str]) -> list[str]:
    path_set = set(path_tokens)
    tokens = [
        tok
        for raw in _BACKTICK_TOKEN_RE.findall(text)
        if (tok := raw.strip()) not in path_set
        and "/" not in tok
        and not _PATH_TOKEN_RE.fullmatch(tok)
        and _SYMBOL_RE.fullmatch(tok)
    ]
    return list(dict.fromkeys(tokens))


def _needs_full_diff(raw_boxes: list[dict[str, Any]]) -> bool:
    return any(
        not box["checked"]
        and not (paths := _extract_path_tokens(text := str(box["text"])))
        and not ({w.lower() for w in _WORD_RE.findall(text)} & _TEST_CI_KEYWORDS)
        and _extract_symbol_tokens(text, paths)
        for box in raw_boxes
    )


def _evaluate_box(
    box: dict[str, Any], changed_paths: list[str], ci_green: bool, diff_text: str | None
) -> tuple[bool, str]:
    if box["checked"]:
        return True, "already_checked"
    text = str(box["text"])
    if path_tokens := _extract_path_tokens(text):
        missing = [
            tok
            for tok in path_tokens
            if not any(p == (c := tok.lstrip("./")) or p.endswith(f"/{c}") for p in changed_paths)
        ]
        return (False, f"missing changed path: {missing[0]}") if missing else (True, "changed_path_matched")
    if {word.lower() for word in _WORD_RE.findall(text)} & _TEST_CI_KEYWORDS:
        return (ci_green, "ci_green" if ci_green else "ci_not_green")
    if (symbols := _extract_symbol_tokens(text, path_tokens)) and diff_text is not None:
        haystack = f"{diff_text}\n" + "\n".join(changed_paths)
        if missing_sym := [sym for sym in symbols if sym not in haystack]:
            return False, f"missing symbol in diff: {missing_sym[0]}"
    return (True, "diff_and_ci_green") if (changed_paths and ci_green) else (False, "empty_diff_or_ci_not_green")


def _tick_markdown_lines(markdown: str, line_indices: set[int]) -> str:
    lines = markdown.splitlines(keepends=True)
    for index in line_indices:
        if 0 <= index < len(lines):
            lines[index] = lines[index].replace("[ ]", "[x]", 1)
    return "".join(lines)


def _patch_comment(adapter: GitHubAdapter, comment_id: str, body: str) -> None:
    adapter.gh(["api", "-X", "PATCH", f"repos/{{owner}}/{{repo}}/issues/comments/{comment_id}", "-f", f"body={body}"])


def _sync_issue_ticks(
    adapter: GitHubAdapter, issue_number: int, issue_data: dict[str, Any], evaluated: list[dict[str, Any]]
) -> None:
    body_idx = {b["line_index"] for b in evaluated if b["source"] == "body" and not b["was_checked"] and b["met"]}
    if body_idx:
        updated = _tick_markdown_lines(str(issue_data.get("body") or ""), body_idx)
        adapter.gh(["issue", "edit", str(issue_number), "--body", updated])
    comment_updates: dict[str, set[int]] = {}
    for box in evaluated:
        if box["source"] == "comment" and box["comment_id"] and not box["was_checked"] and box["met"]:
            comment_updates.setdefault(box["comment_id"], set()).add(box["line_index"])
    for comment in issue_data.get("comments") or []:
        cid = _comment_numeric_id(comment) if isinstance(comment, dict) else None
        if cid and cid in comment_updates:
            _patch_comment(adapter, cid, _tick_markdown_lines(str(comment.get("body") or ""), comment_updates[cid]))


def _sync_resolution_comment(
    adapter: GitHubAdapter,
    issue_number: int,
    issue_data: dict[str, Any],
    verdict: TerminalVerdict,
    evaluated: list[dict[str, Any]],
) -> None:
    marker = f"{_RESOLUTION_MARKER_PREFIX}pr-{verdict.pr_number} -->"
    heading = "All acceptance criteria met" if all(b["met"] for b in evaluated) else "Acceptance criteria partially met"
    rows = [f"- met: {b['text']}" if b["met"] else f"- unmet: {b['text']} ({b['reason']})" for b in evaluated]
    header = f"**{heading}** — verified against PR #{verdict.pr_number} at head `{verdict.head_sha}`."
    body = "\n".join([header, "", *rows, "", marker])
    for comment in issue_data.get("comments") or []:
        if not isinstance(comment, dict) or marker not in str(comment.get("body") or ""):
            continue
        if str(comment.get("body") or "").strip() == body.strip():
            return
        if cid := _comment_numeric_id(comment):
            _patch_comment(adapter, cid, body)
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
    return updated != body and adapter.gh(["pr", "edit", str(pr_number), "--body", updated]).returncode == 0


def _acceptance_result(issue_number: int, head_sha: str, evaluated: list[dict[str, Any]]) -> dict[str, Any]:
    boxes = [{"text": b["text"], "source": b["source"], "met": b["met"], "reason": b["reason"]} for b in evaluated]
    unmet = [b["text"] for b in evaluated if not b["met"]]
    meta = {"checked": True, "all_met": not unmet, "issue_number": issue_number, "head_sha": head_sha}
    return {**meta, "boxes": boxes, "unmet_boxes": unmet}


def verify_and_sync_acceptance(
    adapter: GitHubAdapter, context: FlowContext, verdict: TerminalVerdict
) -> dict[str, Any]:
    issue_number = _resolve_issue_number(context)
    if context.dry_run or not verdict.ready or issue_number is None:
        return {"checked": False, "all_met": True, "boxes": []}
    issue_proc = adapter.gh(["issue", "view", str(issue_number), "--json", "body,comments"])
    issue_data = parse_gh_json(issue_proc.stdout) if issue_proc.returncode == 0 else None
    if not isinstance(issue_data, dict):
        return {"checked": False, "all_met": True, "boxes": []}
    if not (raw_boxes := _collect_issue_boxes(issue_data)):
        return _acceptance_result(issue_number, verdict.head_sha, [])
    paths_proc = adapter.gh(["pr", "diff", str(verdict.pr_number), "--name-only"])
    raw_paths = str(paths_proc.stdout or "").splitlines() if paths_proc.returncode == 0 else []
    changed_paths = [s.strip() for s in raw_paths if s.strip()]
    diff_proc = adapter.gh(["pr", "diff", str(verdict.pr_number)]) if _needs_full_diff(raw_boxes) else None
    diff_text = str(diff_proc.stdout or "") if (diff_proc is not None and diff_proc.returncode == 0) else None
    ci_green = _is_ci_green(verdict)
    evaluated = [
        {**box, "was_checked": box["checked"], "met": met, "reason": reason}
        for box in raw_boxes
        for met, reason in [_evaluate_box(box, changed_paths, ci_green, diff_text)]
    ]
    _sync_issue_ticks(adapter, issue_number, issue_data, evaluated)
    _sync_resolution_comment(adapter, issue_number, issue_data, verdict, evaluated)
    if any(not item["met"] for item in evaluated):
        _rewrite_closing_to_refs(adapter, verdict.pr_number, issue_number)
    return _acceptance_result(issue_number, verdict.head_sha, evaluated)
