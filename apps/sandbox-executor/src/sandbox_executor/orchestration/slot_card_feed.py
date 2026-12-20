from __future__ import annotations

import json
import re
import subprocess
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

from sandbox_executor.orchestration.superseded_pr_gh import GhRunner, _json_output
from sandbox_executor.orchestration.work_queue import WorkEntry

IntentFilesIn = Callable[[Path, WorkEntry], tuple[str, str]]

READY_STATUS = "Ready"
UNMET_ACCEPTANCE_LABEL = "unmet-acceptance"
ITEM_LIMIT = "200"
_NEW_FILE_MARKER = " (new)"
_ISSUE_REF = re.compile(r"(?:[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)?#[1-9]\d*")
_STRUCK = re.compile(r"~~.*?~~")
_BLOCKED_HEADING = re.compile(r"^##\s+Blocked\b", re.IGNORECASE)
_ACCEPTANCE_BOX = re.compile(r"^\s*[-*] \[[ xX]\]\s*(?P<text>.*?)\s*$")
_SLICE_SUFFIX = re.compile(r"\(slice: [^)]*\)$")


def gh_payload(gh: GhRunner, args: Sequence[str]) -> Any:
    try:
        completed = gh(args)
    except (OSError, subprocess.SubprocessError):
        return None
    return _json_output(completed)


def blocked_refs(body: str) -> tuple[str, ...]:
    refs: list[str] = []
    in_blocked = False
    for line in body.splitlines():
        if line.startswith("## "):
            in_blocked = bool(_BLOCKED_HEADING.match(line))
            continue
        if in_blocked:
            refs.extend(_ISSUE_REF.findall(_STRUCK.sub("", line)))
    return tuple(refs)


def is_parent_card(body: str) -> bool:
    boxes = [match["text"] for line in body.splitlines() if (match := _ACCEPTANCE_BOX.match(line))]
    return bool(boxes) and all(text and _SLICE_SUFFIX.search(text) for text in boxes)


def _intent_scope(intent_path: str) -> list[str]:
    try:
        intent = json.loads(Path(intent_path).read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return []
    scope = intent.get("scope") if isinstance(intent, dict) else None
    if not isinstance(scope, list):
        return []
    return [entry.removesuffix(_NEW_FILE_MARKER) for entry in scope if isinstance(entry, str)]


def _labels(item: dict[str, Any]) -> frozenset[str]:
    labels = item.get("labels")
    return frozenset(label for label in labels if isinstance(label, str)) if isinstance(labels, list) else frozenset()


class ProjectCardFeed:
    def __init__(
        self,
        gh: GhRunner,
        project: tuple[str, int],
        repo: str,
        intent_dir: Path,
        intent_files: IntentFilesIn,
    ) -> None:
        self._gh = gh
        self._project_owner, self._project_number = project
        self._repo = repo
        self._intent_dir = intent_dir
        self._intent_files = intent_files

    def read_intent_cards(self) -> tuple[dict[str, object], ...]:
        args = ["project", "item-list", str(self._project_number), "--owner", self._project_owner]
        payload = gh_payload(self._gh, [*args, "--format", "json", "--limit", ITEM_LIMIT])
        items = payload.get("items") if isinstance(payload, dict) else None
        if not isinstance(items, list):
            return ()
        cards = (self._card_from_item(item) for item in items if self._ready_issue(item))
        return tuple(card for card in cards if card is not None)

    def read_open_pr_files(self) -> frozenset[str] | None:
        args = ["pr", "list", "--repo", self._repo, "--state", "open", "--limit", ITEM_LIMIT, "--json", "files"]
        payload = gh_payload(self._gh, args)
        if not isinstance(payload, list):
            return None
        return frozenset(
            str(changed["path"])
            for pull_request in payload
            if isinstance(pull_request, dict)
            for changed in pull_request.get("files") or ()
            if isinstance(changed, dict) and "path" in changed
        )

    def read_finished_flows(self) -> tuple[dict[str, object], ...]:
        return ()

    def _ready_issue(self, item: object) -> bool:
        if not isinstance(item, dict) or item.get("status") != READY_STATUS:
            return False
        content = item.get("content")
        if not isinstance(content, dict) or content.get("type") != "Issue":
            return False
        if content.get("repository") != self._repo or not isinstance(content.get("number"), int):
            return False
        return content.get("state", "OPEN") in ("OPEN", "open")

    def _card_from_item(self, item: dict[str, Any]) -> dict[str, object] | None:
        content = item["content"]
        body = content.get("body") if isinstance(content.get("body"), str) else ""
        if is_parent_card(body):
            return None
        entry_id = str(content["number"])
        intent_path, coverage_path = self._intent_files(self._intent_dir, WorkEntry(entry_id=entry_id, pick_class=""))
        launch_ready = Path(intent_path).is_file() and Path(coverage_path).is_file()
        return {
            "entry_id": entry_id,
            "files": _intent_scope(intent_path),
            "launch_ready": launch_ready,
            "needs_draft": not launch_ready,
            "acceptance_unmet": UNMET_ACCEPTANCE_LABEL in _labels(item),
            "blocked_by": list(blocked_refs(body)),
            "attempt_count": 0,
        }
