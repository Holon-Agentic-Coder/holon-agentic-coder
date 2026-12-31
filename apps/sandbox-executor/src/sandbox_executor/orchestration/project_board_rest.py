from __future__ import annotations

import json
import subprocess
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlparse

from sandbox_executor.flow.github.rest_client import _sanitize_error_text
from sandbox_executor.orchestration.superseded_pr_gh import GhRunner

STATUS_FIELD_NAME = "Status"
ITEMS_PER_PAGE = 100


@dataclass(frozen=True)
class RestBoardResult:
    items: list[dict[str, Any]] | None
    refusal_reason: str | None = None


def _sanitize_first_line(text: str) -> str:
    for line in text.splitlines():
        stripped = line.strip()
        if stripped:
            return _sanitize_error_text(stripped)
    return ""


def _error_reason(completed: subprocess.CompletedProcess[str]) -> str:
    for stream in (completed.stderr, completed.stdout):
        if reason := _sanitize_first_line(stream or ""):
            return reason
    return f"gh api exited with code {completed.returncode}"


def _run_gh_api(gh: GhRunner, args: Sequence[str]) -> tuple[str | None, str | None]:
    try:
        completed = gh(args)
    except (OSError, subprocess.SubprocessError) as exc:
        reason = _sanitize_first_line(str(exc)) or type(exc).__name__
        return None, reason
    if completed.returncode != 0:
        return None, _error_reason(completed)
    return completed.stdout, None


def _valid_field_id(value: object) -> str | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return str(value)
    if isinstance(value, str) and value:
        return value
    return None


def _find_status_field_id(raw: str) -> tuple[str | None, str | None]:
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError:
        return None, "invalid JSON from project fields"
    if not isinstance(payload, list):
        return None, "unexpected project fields response"
    for entry in payload:
        if not isinstance(entry, dict) or entry.get("name") != STATUS_FIELD_NAME:
            continue
        if field_id := _valid_field_id(entry.get("id")):
            return field_id, None
    return None, "Status field not found on project"


def _decode_paginated_items(raw: str) -> tuple[list[Any] | None, str | None]:
    decoder = json.JSONDecoder()
    length = len(raw)
    pos = 0
    while pos < length and raw[pos].isspace():
        pos += 1
    if pos == length:
        return None, "empty project items response"
    items: list[Any] = []
    while pos < length:
        try:
            chunk, pos = decoder.raw_decode(raw, pos)
        except json.JSONDecodeError:
            return None, "invalid or truncated JSON from project items"
        if not isinstance(chunk, list):
            return None, "unexpected project items response"
        items.extend(chunk)
        while pos < length and raw[pos].isspace():
            pos += 1
    return items, None


def _status_value_name(value: object) -> str | None:
    if not isinstance(value, dict):
        return None
    name = value.get("name")
    if isinstance(name, dict) and isinstance(name.get("raw"), str):
        return name["raw"]
    return name if isinstance(name, str) else None


def _extract_status(item: dict[str, Any], status_field_id: str) -> tuple[str | None, bool]:
    fields = item.get("fields")
    if not isinstance(fields, list):
        return None, False
    for entry in fields:
        if not isinstance(entry, dict):
            continue
        entry_id = _valid_field_id(entry.get("id"))
        if entry_id == status_field_id or entry.get("name") == STATUS_FIELD_NAME:
            return _status_value_name(entry.get("value")), True
    return None, False


def _normalize_labels(content: dict[str, Any]) -> list[str]:
    raw_labels = content.get("labels")
    if not isinstance(raw_labels, list):
        return []
    labels: list[str] = []
    for entry in raw_labels:
        if isinstance(entry, str):
            labels.append(entry)
        elif isinstance(entry, dict) and isinstance(entry.get("name"), str):
            labels.append(entry["name"])
    return labels


def _repository_from_url(value: object) -> str | None:
    if not isinstance(value, str) or not value:
        return None
    parsed = urlparse(value)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return None
    parts = [part for part in parsed.path.split("/") if part]
    for index, part in enumerate(parts):
        if part == "repos" and index + 3 == len(parts):
            return f"{parts[index + 1]}/{parts[index + 2]}"
    return None


def _normalize_repository(content: dict[str, Any]) -> str | None:
    repo = content.get("repository")
    if isinstance(repo, dict) and isinstance(repo.get("full_name"), str) and repo["full_name"]:
        return repo["full_name"]
    if isinstance(repo, str) and repo:
        return repo
    return _repository_from_url(content.get("repository_url"))


def _normalize_item(item: object, status_field_id: str) -> dict[str, Any] | None:
    if not isinstance(item, dict):
        return None
    status, has_status_column = _extract_status(item, status_field_id)
    if not has_status_column:
        return None
    raw_content = item.get("content")
    if not isinstance(raw_content, dict):
        return {"status": status, "labels": [], "content": {}}
    body = raw_content.get("body")
    content: dict[str, Any] = {
        "type": item.get("content_type"),
        "number": raw_content.get("number"),
        "repository": _normalize_repository(raw_content),
        "body": body if isinstance(body, str) else "",
    }
    if "state" in raw_content:
        content["state"] = raw_content["state"]
    return {"status": status, "labels": _normalize_labels(raw_content), "content": content}


def read_project_board_rest(gh: GhRunner, project: tuple[str, int]) -> RestBoardResult:
    owner, number = project
    fields_raw, fields_error = _run_gh_api(gh, ["api", f"/orgs/{owner}/projectsV2/{number}/fields"])
    if fields_error is not None or fields_raw is None:
        return RestBoardResult(items=None, refusal_reason=fields_error or "project fields read failed")
    status_field_id, field_error = _find_status_field_id(fields_raw)
    if field_error is not None or status_field_id is None:
        return RestBoardResult(items=None, refusal_reason=field_error or "Status field not found on project")
    items_path = f"/orgs/{owner}/projectsV2/{number}/items?per_page={ITEMS_PER_PAGE}&fields={status_field_id}"
    items_raw, items_error = _run_gh_api(gh, ["api", "--paginate", items_path])
    if items_error is not None or items_raw is None:
        return RestBoardResult(items=None, refusal_reason=items_error or "project items read failed")
    raw_items, decode_error = _decode_paginated_items(items_raw)
    if decode_error is not None or raw_items is None:
        return RestBoardResult(items=None, refusal_reason=decode_error or "invalid project items response")
    normalized: list[dict[str, Any]] = []
    for raw_item in raw_items:
        item = _normalize_item(raw_item, status_field_id)
        if item is None:
            return RestBoardResult(items=None, refusal_reason="project items missing Status column")
        normalized.append(item)
    return RestBoardResult(items=normalized, refusal_reason=None)
