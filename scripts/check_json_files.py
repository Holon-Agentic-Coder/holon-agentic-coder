#!/usr/bin/env python3
from __future__ import annotations

import json
import sys
from collections.abc import Iterator, Sequence
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
SKIPPED_DIRECTORY_NAMES = frozenset({".git", ".venv", "holon-coherence"})
JSON_SUFFIXES = frozenset({".json", ".jsonl"})


def iter_json_files(root: Path) -> Iterator[Path]:
    for entry in sorted(root.iterdir()):
        if entry.is_dir():
            if entry.name not in SKIPPED_DIRECTORY_NAMES:
                yield from iter_json_files(entry)
        elif entry.suffix in JSON_SUFFIXES:
            yield entry


def first_invalid_jsonl_line(path: Path) -> int | None:
    for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        if line.strip():
            try:
                json.loads(line)
            except json.JSONDecodeError:
                return number
    return None


def invalid_json_reason(path: Path) -> str | None:
    try:
        if path.suffix == ".jsonl":
            line = first_invalid_jsonl_line(path)
            return None if line is None else f"line {line} does not parse as JSON"
        # why: jq -e . rejects a document holding only false or null, which the json module accepts.
        json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, UnicodeDecodeError) as error:
        return str(error)
    return None


def report_invalid_json(root: Path, path: Path, reason: str) -> str:
    return f"invalid JSON at {path.relative_to(root)}: {reason}"


def main(argv: Sequence[str] | None = None) -> int:
    root = Path(argv[0]).resolve() if argv else REPO_ROOT
    for path in iter_json_files(root):
        reason = invalid_json_reason(path)
        if reason is not None:
            print(report_invalid_json(root, path, reason), file=sys.stderr)
            return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
