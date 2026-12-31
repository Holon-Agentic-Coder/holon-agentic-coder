from __future__ import annotations

import json
import re
import subprocess
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from sandbox_executor.orchestration.event_hub_client import BOARD, EventHubClient, EventHubClientError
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


def _discard_report(line: str) -> None:
    return None


def _extract_file_paths(entries: object) -> list[str]:
    if not isinstance(entries, list):
        return []
    paths: list[str] = []
    for entry in entries:
        if isinstance(entry, str) and entry:
            paths.append(entry)
        elif isinstance(entry, dict):
            path = entry.get("filename") or entry.get("path")
            if isinstance(path, str) and path:
                paths.append(path)
    return paths


def _pr_file_entries(pull_request: dict[str, Any], files_by_pr: dict[str, Any] | None) -> list[Any] | None:
    if files_by_pr is not None:
        number = pull_request.get("number")
        if isinstance(number, int) and not isinstance(number, bool):
            raw = files_by_pr.get(str(number))
            if raw is None and number in files_by_pr:
                raw = files_by_pr.get(number)
            if isinstance(raw, list):
                return raw
    inline = pull_request.get("files")
    return inline if isinstance(inline, list) else None


def _event_hub_open_pr_files(event_client: EventHubClient, repo: str) -> frozenset[str] | None:
    try:
        payload = event_client.read_prs(repo=repo)
    except EventHubClientError:
        return None
    if not isinstance(payload, dict):
        return None
    files_by_pr = payload.get("files_by_pr")
    prs = payload.get("prs")
    has_files_by_pr = isinstance(files_by_pr, dict)
    has_prs = isinstance(prs, list)
    if not has_files_by_pr and not has_prs:
        return None
    paths: list[str] = []
    if has_files_by_pr:
        for entries in files_by_pr.values():
            paths.extend(_extract_file_paths(entries))
    if has_prs:
        by_pr = files_by_pr if has_files_by_pr else None
        for pull_request in prs:
            if not isinstance(pull_request, dict):
                return None
            entries = _pr_file_entries(pull_request, by_pr)
            if entries is None:
                return None
            paths.extend(_extract_file_paths(entries))
    return frozenset(paths)


def _event_hub_board_items(event_client: EventHubClient, repo: str) -> list[Any] | None:
    try:
        payload = event_client.call(BOARD, repo=repo)
    except EventHubClientError:
        return None
    if not isinstance(payload, dict):
        return None
    items = payload.get("items")
    if items is None and isinstance(payload.get("snapshot"), dict):
        items = payload["snapshot"].get("items")
    return items if isinstance(items, list) else None


def _skip_reason(item: dict[str, Any]) -> str | None:
    status = item.get("status")
    if status != READY_STATUS:
        return f"status is {status}, not Ready"
    content = item["content"]
    if content.get("state", "OPEN") not in ("OPEN", "open"):
        return "not an open issue"
    body = content.get("body") if isinstance(content.get("body"), str) else ""
    if is_parent_card(body):
        return "parent card"
    refs = blocked_refs(body)
    if refs:
        return f"blocked by {', '.join(refs)}"
    return None


def _total_beyond_items(listing: object) -> int | None:
    if not isinstance(listing, dict):
        return None
    items = listing.get("items")
    total = listing.get("totalCount")
    if not isinstance(items, list) or not isinstance(total, int) or isinstance(total, bool):
        return None
    return total if total > len(items) else None


def project_items_from_gh(gh: GhRunner, project: tuple[str, int]) -> list[Any] | None:
    project_owner, project_number = project
    args = ["project", "item-list", str(project_number), "--owner", project_owner, "--format", "json", "--limit"]
    listing = gh_payload(gh, [*args, ITEM_LIMIT])
    total = _total_beyond_items(listing)
    if total is not None:
        listing = gh_payload(gh, [*args, str(total)])
        # why: items added between the two listings can cut the second one off as well
        if _total_beyond_items(listing) is not None and len(listing["items"]) >= total:
            return None
    items = listing.get("items") if isinstance(listing, dict) else None
    return items if isinstance(items, list) else None


@dataclass
class ProjectCardFeed:
    gh: GhRunner
    project: tuple[str, int]
    repo: str
    intent_dir: Path
    intent_files: IntentFilesIn
    only_cards: frozenset[int] | None = None
    report: Callable[[str], None] = _discard_report
    event_client: EventHubClient | None = None
    read_board_items: Callable[[], list[Any] | None] | None = None
    _reported: set[str] = field(default_factory=set, init=False, repr=False)

    def read_intent_cards(self) -> tuple[dict[str, object], ...]:
        items = _event_hub_board_items(self.event_client, self.repo) if self.event_client is not None else None
        if items is None:
            items = self.read_board_items() if self.read_board_items is not None else self._project_items()
        if not isinstance(items, list):
            return ()
        if self.only_cards is not None:
            return self._read_only_cards(items, self.only_cards)
        cards = (self._card_from_item(item) for item in items if self._ready_issue(item))
        return tuple(card for card in cards if card is not None)

    def read_open_pr_files(self) -> frozenset[str] | None:
        if self.event_client is not None:
            hub_files = _event_hub_open_pr_files(self.event_client, self.repo)
            if hub_files is not None:
                return hub_files
        args = ["pr", "list", "--repo", self.repo, "--state", "open", "--limit", ITEM_LIMIT, "--json", "files"]
        payload = gh_payload(self.gh, args)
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

    def _project_items(self) -> list[Any] | None:
        return project_items_from_gh(self.gh, self.project)

    def _read_only_cards(self, items: list[object], only_cards: frozenset[int]) -> tuple[dict[str, object], ...]:
        by_number = self._named_repo_issues(items, only_cards)
        cards: list[dict[str, object]] = []
        for number in sorted(only_cards):
            item = by_number.get(number)
            if item is None:
                self._report_once(number, "not on the project")
                continue
            reason = _skip_reason(item)
            if reason is not None:
                self._report_once(number, reason)
                continue
            card = self._card_from_item(item)
            if card is not None:
                cards.append(card)
        return tuple(cards)

    def _named_repo_issues(self, items: list[object], only_cards: frozenset[int]) -> dict[int, dict[str, Any]]:
        by_number: dict[int, dict[str, Any]] = {}
        for item in items:
            if not isinstance(item, dict):
                continue
            content = item.get("content")
            if not isinstance(content, dict) or content.get("type") != "Issue":
                continue
            number = content.get("number")
            if content.get("repository") != self.repo or not isinstance(number, int) or isinstance(number, bool):
                continue
            if number in only_cards:
                by_number[number] = item
        return by_number

    def _report_once(self, number: int, reason: str) -> None:
        line = f"watch-slots: --card {number} not picked: {reason}"
        if line not in self._reported:
            self._reported.add(line)
            self.report(line)

    def _ready_issue(self, item: object) -> bool:
        if not isinstance(item, dict) or item.get("status") != READY_STATUS:
            return False
        content = item.get("content")
        if not isinstance(content, dict) or content.get("type") != "Issue":
            return False
        if content.get("repository") != self.repo or not isinstance(content.get("number"), int):
            return False
        return content.get("state", "OPEN") in ("OPEN", "open")

    def _card_from_item(self, item: dict[str, Any]) -> dict[str, object] | None:
        content = item["content"]
        body = content.get("body") if isinstance(content.get("body"), str) else ""
        if is_parent_card(body):
            return None
        entry_id = str(content["number"])
        intent_path, coverage_path = self.intent_files(self.intent_dir, WorkEntry(entry_id=entry_id, pick_class=""))
        launch_ready = Path(intent_path).is_file() and Path(coverage_path).is_file()
        return {
            "entry_id": entry_id,
            **({"body": body} if body else {}),
            "files": _intent_scope(intent_path),
            "launch_ready": launch_ready,
            "needs_draft": not launch_ready,
            "acceptance_unmet": UNMET_ACCEPTANCE_LABEL in _labels(item),
            "blocked_by": list(blocked_refs(body)),
            "attempt_count": 0,
        }
