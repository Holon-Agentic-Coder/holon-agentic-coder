from __future__ import annotations

import glob
import hashlib
import json
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

from sandbox_executor.git import run_git
from sandbox_executor.orchestration.flow_exit import slot_state_path
from sandbox_executor.orchestration.launch_ledger import LAUNCH_ROW
from sandbox_executor.orchestration.slot_resume_parking import (
    HOLD_FINGERPRINT_FORM,
    RESUME_PARKED,
    ResumeRecord,
    checkpoint_beside,
    sub_intent_checkpoint,
)
from sandbox_executor.orchestration.static_launch_check import MAX_SLUG_LENGTH
from sandbox_executor.orchestration.work_queue import WorkEntry

EXISTING_FLOW = "existing flow"
_SLUG_SEPARATORS = re.compile(r"[^a-z0-9]+")
_SLUG_DIGEST_LENGTH = 8
_HEADS_PREFIX = "refs/heads/"
_REMOTES_PREFIX = "refs/remotes/"
_LIST_FLOW_REFS = ["for-each-ref", "--format=%(refname)", "refs/heads", "refs/remotes"]


def card_flow_slug(slot_id: str, entry_id: str) -> str:
    card_on_slot = f"{slot_id}-c{entry_id}"
    # why: the engine names the flow worktree from the raw slug but the state file from its normalised form, so only
    # why: a slug that is already normalised names both alike
    normalised = _SLUG_SEPARATORS.sub("-", card_on_slot.lower()).strip("-")
    if normalised == card_on_slot and len(normalised) <= MAX_SLUG_LENGTH:
        return normalised
    digest = hashlib.sha256(card_on_slot.encode("utf-8")).hexdigest()[:_SLUG_DIGEST_LENGTH]
    head = normalised[: MAX_SLUG_LENGTH - _SLUG_DIGEST_LENGTH - 1].rstrip("-")
    return f"{head}-{digest}"


@dataclass(frozen=True)
class CardFlowEvidence:
    checkpoint: Path | None = None
    branches: tuple[str, ...] = ()
    state_files: tuple[Path, ...] = ()
    launch_copy: Path | None = None
    slot_id: str = ""
    unreadable: str = ""

    @property
    def found(self) -> bool:
        return bool(self.checkpoint or self.branches or self.state_files or self.unreadable)

    @property
    def resumable(self) -> bool:
        return self.checkpoint is not None and self.launch_copy is not None and bool(self.slot_id)


@dataclass(frozen=True)
class CardFlowPlaces:
    launch_intents_dir: Path
    flow_state_dir: Path
    repo_dir: Path


@runtime_checkable
class CardFlowFinder(Protocol):
    def existing_flow(
        self, entry: WorkEntry, launch_rows: Sequence[Mapping[str, Any]], has_record: bool
    ) -> CardFlowEvidence: ...

    def hold_fingerprint(self, entry: WorkEntry, card_payload: Mapping[str, object] | None) -> str: ...


def _missing_parts(evidence: CardFlowEvidence) -> list[str]:
    if evidence.checkpoint is None:
        return ["no checkpoint to resume"]
    if not evidence.slot_id:
        return ["no slot recorded"]
    if evidence.launch_copy is None:
        return [f"no launch copy for slot {evidence.slot_id}"]
    return []


def describe_evidence(evidence: CardFlowEvidence) -> str:
    found = [f"checkpoint {evidence.checkpoint}"] if evidence.checkpoint is not None else []
    found.extend(f"branch {branch}" for branch in evidence.branches)
    found.extend(f"state file {state_file}" for state_file in evidence.state_files)
    unreadable = [evidence.unreadable] if evidence.unreadable else []
    return f"{EXISTING_FLOW}: " + "; ".join([*found, *unreadable, *_missing_parts(evidence)])


def _card_launch_rows(card_id: str, launch_rows: Iterable[Mapping[str, Any]]) -> list[Mapping[str, Any]]:
    return [
        row
        for row in launch_rows
        if row.get("kind") == LAUNCH_ROW and row.get("entry_id") == card_id and isinstance(row.get("slot_id"), str)
    ]


def launch_copy_slugs(card_id: str, launch_intents_dir: Path) -> list[str]:
    return sorted(copy.stem for copy in launch_intents_dir.glob(f"*-c{glob.escape(card_id)}.json"))


def candidate_slugs(
    card_id: str, launch_intents_dir: Path, launch_rows: Sequence[Mapping[str, Any]], drafted_slug: object
) -> tuple[str, ...]:
    newest_first = reversed(_card_launch_rows(card_id, launch_rows))
    launched = [card_flow_slug(str(row["slot_id"]), card_id) for row in newest_first]
    drafted = [drafted_slug] if isinstance(drafted_slug, str) and drafted_slug else []
    return tuple(dict.fromkeys([*launched, *launch_copy_slugs(card_id, launch_intents_dir), *drafted]))


def slot_of(card_id: str, launch_rows: Sequence[Mapping[str, Any]], copy_slugs: Sequence[str]) -> str:
    card_rows = _card_launch_rows(card_id, launch_rows)
    if card_rows:
        return str(card_rows[-1]["slot_id"])
    card_suffix = f"-c{card_id}"
    slots = [slug.removesuffix(card_suffix) for slug in copy_slugs if slug.endswith(card_suffix)]
    return slots[-1] if slots else ""


def find_checkpoint(flow_state_dir: Path, slugs: Iterable[str]) -> Path | None:
    for slug in slugs:
        beside = checkpoint_beside(slot_state_path(flow_state_dir, slug))
        if beside.is_file():
            return beside
        recording_slug = sub_intent_checkpoint(flow_state_dir, slug)
        if recording_slug is not None:
            return recording_slug
    return None


def state_files(flow_state_dir: Path, slugs: Iterable[str]) -> tuple[Path, ...]:
    return tuple(path for slug in slugs if (path := slot_state_path(flow_state_dir, slug)).is_file())


def _intent_segments(ref: str) -> tuple[str, ...]:
    if ref.startswith(_HEADS_PREFIX):
        return (ref.removeprefix(_HEADS_PREFIX).split("/")[0],)
    # why: a remote name may itself hold a slash, so every segment after the first may be the intent segment
    return tuple(ref.removeprefix(_REMOTES_PREFIX).split("/")[1:]) if ref.startswith(_REMOTES_PREFIX) else ()


def _flow_branch_pattern(slugs: Iterable[str], card_id: str) -> re.Pattern[str]:
    named_slugs = "|".join(re.escape(slug) for slug in slugs)
    launch_slug = rf"[^/]*-c{re.escape(card_id)}"
    return re.compile(rf"I-[0-9]+-(?:{named_slugs + '|' if named_slugs else ''}{launch_slug})")


def flow_branches(repo_dir: Path, slugs: Iterable[str], card_id: str) -> tuple[tuple[str, ...], str]:
    # why: a host without git has no repository to ask, so only a directory under a .git entry is read with git
    if not repo_dir.is_dir() or not any((folder / ".git").exists() for folder in (repo_dir, *repo_dir.parents)):
        return (), ""
    try:
        listed = run_git(_LIST_FLOW_REFS, cwd=str(repo_dir), check=False)
    except (OSError, TimeoutError) as exc:
        return (), f"git for-each-ref failed in {repo_dir}: {exc}"
    if listed.returncode != 0:
        cause = (listed.stderr.strip().splitlines() or [f"exit {listed.returncode}"])[0]
        return (), f"git for-each-ref failed in {repo_dir}: {cause}"
    pattern = _flow_branch_pattern(slugs, card_id)
    refs = listed.stdout.splitlines()
    return tuple(ref for ref in refs if any(pattern.fullmatch(segment) for segment in _intent_segments(ref))), ""


def card_flow_evidence(
    card_id: str,
    places: CardFlowPlaces,
    launch_rows: Sequence[Mapping[str, Any]],
    drafted_slug: object,
    has_record: bool,
) -> CardFlowEvidence:
    slugs = candidate_slugs(card_id, places.launch_intents_dir, launch_rows, drafted_slug)
    slot_id = slot_of(card_id, launch_rows, launch_copy_slugs(card_id, places.launch_intents_dir))
    launch_copy = places.launch_intents_dir / f"{card_flow_slug(slot_id, card_id)}.json" if slot_id else None
    branches, unreadable = flow_branches(places.repo_dir, slugs, card_id)
    return CardFlowEvidence(
        checkpoint=find_checkpoint(places.flow_state_dir, slugs),
        branches=branches,
        # why: every launch from this orchestrator leaves a state file, so only a card it already tracks reads one
        state_files=state_files(places.flow_state_dir, slugs) if has_record else (),
        launch_copy=launch_copy if launch_copy is not None and launch_copy.is_file() else None,
        slot_id=slot_id,
        unreadable=unreadable,
    )


def _content_digest(path: str) -> str | None:
    try:
        return hashlib.sha256(Path(path).read_bytes()).hexdigest()
    except OSError:
        return None


def content_fingerprint(entry: WorkEntry, card_body: object, file_paths: Iterable[str]) -> str:
    payload = {
        "entry_id": entry.entry_id,
        "files": list(entry.files),
        "body": card_body,
        "contents": [_content_digest(path) for path in file_paths],
    }
    encoded = json.dumps(payload, sort_keys=True, default=str).encode("utf-8")
    return HOLD_FINGERPRINT_FORM + hashlib.sha256(encoded).hexdigest()


def discovered_hold(
    evidence: CardFlowEvidence, earlier: ResumeRecord | None, files: tuple[str, ...], fingerprint: str
) -> ResumeRecord:
    description = describe_evidence(evidence)
    return ResumeRecord(
        slot_id=evidence.slot_id,
        files=files,
        resumes=earlier.resumes if earlier is not None else 0,
        halt_cause=earlier.halt_cause if earlier is not None else "",
        state=RESUME_PARKED,
        reason=description,
        checkpoint=str(evidence.checkpoint) if evidence.resumable else "",
        fingerprint=fingerprint,
        found=description,
    )
