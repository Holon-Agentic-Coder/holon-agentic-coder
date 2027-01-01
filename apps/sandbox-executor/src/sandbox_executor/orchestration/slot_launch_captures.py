from __future__ import annotations

import os
import re
from dataclasses import dataclass
from pathlib import Path

from sandbox_executor.orchestration.slot_card_flows import card_flow_slug

LAUNCH_STDERR_DIR = "launch-stderr"
MAX_CAPTURES_PER_CARD = 5
MAX_CAPTURE_BYTES = 1024 * 1024
_CAPTURE_SUFFIX = ".log"
_CAPTURE_NAME_RE = re.compile(rf"(.+)\.([0-9]+){re.escape(_CAPTURE_SUFFIX)}")
_CARD_SLUG_RE = re.compile(r"-c([0-9]+)(?:-[0-9a-f]{8})?$")


@dataclass(frozen=True)
class _CaptureFile:
    path: Path
    slug: str
    number: int
    card_key: str
    mtime_ns: int


def _card_key_for_slug(slug: str) -> str:
    match = _CARD_SLUG_RE.search(slug)
    return f"card:{match.group(1)}" if match is not None else f"slug:{slug}"


def _capture_mtime_ns(path: Path) -> int:
    try:
        return path.stat().st_mtime_ns
    except OSError:
        return 0


def _capture_numbers(captures_dir: Path, slug: str) -> list[int]:
    capture_name = re.compile(rf"{re.escape(slug)}\.([0-9]+){re.escape(_CAPTURE_SUFFIX)}")
    try:
        names = [capture.name for capture in captures_dir.iterdir()]
    except OSError:
        return []
    return sorted(int(numbered[1]) for name in names if (numbered := capture_name.fullmatch(name)))


def _capture_path(captures_dir: Path, slug: str, number: int) -> Path:
    return captures_dir / f"{slug}.{number}{_CAPTURE_SUFFIX}"


def newest_launch_capture(state_dir: str | Path, slot_id: str, entry_id: str) -> Path | None:
    captures_dir = Path(state_dir) / LAUNCH_STDERR_DIR
    slug = card_flow_slug(slot_id, entry_id)
    numbers = _capture_numbers(captures_dir, slug)
    return _capture_path(captures_dir, slug, numbers[-1]) if numbers else None


def next_launch_capture(captures_dir: Path, slug: str) -> Path:
    captures_dir.mkdir(parents=True, exist_ok=True)
    numbers = _capture_numbers(captures_dir, slug)
    return _capture_path(captures_dir, slug, numbers[-1] + 1 if numbers else 1)


def _list_captures(captures_dir: Path) -> list[_CaptureFile]:
    try:
        entries = list(captures_dir.iterdir())
    except OSError:
        return []
    captures: list[_CaptureFile] = []
    for path in entries:
        match = _CAPTURE_NAME_RE.fullmatch(path.name)
        if match is None:
            continue
        slug, number = match.group(1), int(match.group(2))
        captures.append(_CaptureFile(path, slug, number, _card_key_for_slug(slug), _capture_mtime_ns(path)))
    return captures


def _kept_capture_paths(captures: list[_CaptureFile], protected: frozenset[Path]) -> set[Path]:
    kept: set[Path] = set(protected)
    by_slug: dict[str, list[_CaptureFile]] = {}
    by_card: dict[str, list[_CaptureFile]] = {}
    for capture in captures:
        by_slug.setdefault(capture.slug, []).append(capture)
        by_card.setdefault(capture.card_key, []).append(capture)
    # why: keeping the newest capture per slot guarantees numbers never repeat and a live slot's file stays
    for slug_captures in by_slug.values():
        newest_for_slot = max(slug_captures, key=lambda item: item.number)
        kept.add(newest_for_slot.path)
    for card_captures in by_card.values():
        newest_for_card = sorted(
            card_captures, key=lambda item: (item.mtime_ns, item.number, item.path.name), reverse=True
        )
        kept.update(item.path for item in newest_for_card[:MAX_CAPTURES_PER_CARD])
    return kept


def _truncate_capture_in_place(path: Path) -> None:
    try:
        # why: truncating in place keeps the inode alive so a running child opened with O_APPEND keeps writing cleanly
        with path.open("r+b") as handle:
            handle.seek(0, os.SEEK_END)
            size = handle.tell()
            if size <= MAX_CAPTURE_BYTES:
                return
            handle.seek(size - MAX_CAPTURE_BYTES)
            tail = handle.read(MAX_CAPTURE_BYTES)
            handle.seek(0)
            handle.write(tail)
            handle.flush()
            handle.truncate(len(tail))
    except OSError:
        return


def bound_launch_captures(state_dir: str | Path, *, protected: frozenset[Path] = frozenset()) -> None:
    captures_dir = Path(state_dir) / LAUNCH_STDERR_DIR
    captures = _list_captures(captures_dir)
    if not captures:
        return
    kept = _kept_capture_paths(captures, protected)
    for capture in captures:
        if capture.path not in kept:
            try:
                capture.path.unlink()
            except OSError:
                continue
    for capture in captures:
        if capture.path in kept:
            _truncate_capture_in_place(capture.path)
