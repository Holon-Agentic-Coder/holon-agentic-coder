from __future__ import annotations

import argparse
import json
import subprocess
import sys
from collections import Counter
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path

from scripts.check_ledger_stores import LEDGER_DIR, REPO_ROOT, canonical_path, classify

MAX_PROBLEMS_PER_FILE = 20


class UnreadableBase(Exception):
    pass


def _git(repo: Path, *args: str, stdin: bytes | None = None) -> bytes:
    done = subprocess.run(["git", "-C", str(repo), *args], input=stdin, capture_output=True, check=False)
    if done.returncode != 0:
        stderr = done.stderr.decode("utf-8", "replace").strip()
        raise UnreadableBase(f"git {' '.join(args)} failed ({done.returncode}): {stderr}")
    return done.stdout


def ledger_paths_at(repo: Path, commit: str) -> list[str]:
    listing = _git(repo, "ls-tree", "-r", "-z", "--name-only", commit, "--", LEDGER_DIR).decode("utf-8")
    return [path for path in listing.split("\0") if _is_ledger_file(path)]


def _is_ledger_file(path: str) -> bool:
    hit = classify(path)
    return hit is not None and hit[0] in ("canonical", "fragment")


def read_blobs(repo: Path, commit: str, paths: list[str]) -> dict[str, bytes]:
    request = "".join(f"{commit}:{path}\n" for path in paths).encode("utf-8")
    output = _git(repo, "cat-file", "--batch", stdin=request) if paths else b""
    blobs: dict[str, bytes] = {}
    offset = 0
    for path in paths:
        header_end = output.index(b"\n", offset)
        header = output[offset:header_end].split()
        if header[-1] == b"missing" or header[1] != b"blob":
            raise UnreadableBase(f"cannot read {path} at {commit}")
        size = int(header[2])
        blobs[path] = output[header_end + 1 : header_end + 1 + size]
        offset = header_end + 2 + size
    return blobs


def rows(data: bytes) -> list[bytes]:
    # why: promotion adds a newline to an unterminated last line before appending, which is not an edit of that row.
    lines = data.split(b"\n")
    return lines[:-1] if lines[-1] == b"" else lines


def compare_rows(path: str, base_rows: list[bytes], head_rows: list[bytes]) -> list[str]:
    # why: the ledger conflict resolver inserts head rows by created_at between kept rows, so only their order is fixed.
    head_set, base_set = set(head_rows), set(base_rows)
    problems: list[str] = []
    cursor = 0
    for index, row in enumerate(base_rows):
        try:
            cursor = head_rows.index(row, cursor) + 1
        except ValueError:
            label = _missing_row_label(row, head_rows, cursor, head_set, base_set)
            problems.append(f"{path}:{index + 1}: {label}")
            # why: a replacement row pairs with the one base row it replaced, so the next base row is not also changed.
            cursor += label == "changed"
    return cap_problems(path, problems)


def cap_problems(path: str, problems: list[str]) -> list[str]:
    if len(problems) <= MAX_PROBLEMS_PER_FILE:
        return problems
    hidden = len(problems) - MAX_PROBLEMS_PER_FILE
    return [*problems[:MAX_PROBLEMS_PER_FILE], f"{path}: ... and {hidden} more"]


def out_of_order_rows(path: str, head_rows: list[bytes]) -> list[str]:
    problems: list[str] = []
    latest = datetime.min.replace(tzinfo=UTC)
    for number, row in enumerate(head_rows, start=1):
        instant = _created_at_instant(row)
        if instant is None:
            continue
        if instant < latest:
            problems.append(f"{path}:{number}: out of created_at order")
        else:
            latest = instant
    return cap_problems(path, problems)


def _created_at_instant(row: bytes) -> datetime | None:
    try:
        created_at = json.loads(row).get("created_at")
    except (ValueError, AttributeError):
        return None
    if not isinstance(created_at, str):
        return None
    try:
        instant = datetime.fromisoformat(created_at.replace("Z", "+00:00"))
    except ValueError:
        return None
    # why: the writers stamp Z, so a naive created_at already means a UTC instant.
    return instant if instant.tzinfo else instant.replace(tzinfo=UTC)


def _missing_row_label(
    row: bytes, head_rows: list[bytes], cursor: int, head_set: set[bytes], base_set: set[bytes]
) -> str:
    if row in head_set:
        return "moved"
    # why: a head row that is new where the base row stood is its edit; a base row there means this one was deleted.
    return "changed" if cursor < len(head_rows) and head_rows[cursor] not in base_set else "deleted"


def promoted(fragment_rows: list[bytes], head_canonical_rows: list[bytes]) -> bool:
    # why: `holon ledger promote` appends fragment rows verbatim to the canonical ledger and then deletes the fragment.
    canonical = set(head_canonical_rows)
    return all(row in canonical for row in fragment_rows if row.strip())


def _removed_file_problem(path: str, base_data: bytes, head: dict[str, bytes]) -> str | None:
    role, kind = classify(path) or ("", "")
    if role == "fragment" and promoted(rows(base_data), rows(head.get(canonical_path(kind), b""))):
        return None
    return f"{path}: {'fragment removed' if role == 'fragment' else 'deleted'}"


def _intent_signature(raw: bytes) -> str | None:
    try:
        payload = json.loads(raw)
    except ValueError:
        return None
    if not isinstance(payload, dict):
        return None
    payload.pop("created_at", None)
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _is_intent_ledger(path: str) -> bool:
    return classify(path) in {("canonical", "intents"), ("fragment", "intents")}


def _signature_index(raw_rows: Sequence[bytes]) -> dict[str, set[bytes]]:
    index: dict[str, set[bytes]] = {}
    for row in raw_rows:
        signature = _intent_signature(row)
        if signature is not None:
            index.setdefault(signature, set()).add(row)
    return index


def duplicate_intent_rows(
    path: str,
    base_rows: list[bytes],
    head_rows: list[bytes],
    canonical_head_rows: Sequence[bytes] = (),
    *,
    moved_rows: Counter[bytes] | None = None,
) -> list[str]:
    base_set = set(base_rows)
    unclaimed_moves = Counter(moved_rows)
    is_fragment = classify(path) == ("fragment", "intents")
    canonical_by_sig = _signature_index(canonical_head_rows) if is_fragment else {}
    seen_in_head = _signature_index([*base_rows, *unclaimed_moves.elements()])
    problems: list[str] = []
    for number, row in enumerate(head_rows, start=1):
        signature = _intent_signature(row)
        if signature is None:
            continue
        earlier = seen_in_head.setdefault(signature, set())
        if _newly_added(row, base_set, unclaimed_moves) and (earlier | canonical_by_sig.get(signature, set())) - {row}:
            problems.append(f"{path}:{number}: duplicate intent row differing only in created_at")
        earlier.add(row)
    return cap_problems(path, problems)


def _newly_added(row: bytes, base_set: set[bytes], unclaimed_moves: Counter[bytes]) -> bool:
    if row in base_set:
        return False
    if unclaimed_moves[row] > 0:
        # why: promotion moves each base fragment row verbatim, so each one excuses exactly one canonical occurrence.
        unclaimed_moves[row] -= 1
        return False
    return True


def _removed_fragment_intent_rows(base_blobs: dict[str, bytes], head_blobs: dict[str, bytes]) -> Counter[bytes]:
    removed_rows: Counter[bytes] = Counter()
    for path, data in base_blobs.items():
        if path not in head_blobs and classify(path) == ("fragment", "intents"):
            removed_rows.update(row for row in rows(data) if row.strip())
    return removed_rows


def check_append_only(repo: Path, base: str, head: str) -> tuple[list[str], int]:
    # why: rows that landed on the base branch after the branch point are not this pull request's edits.
    start = _git(repo, "merge-base", base, head).decode("ascii").strip()
    base_paths = ledger_paths_at(repo, start)
    base_blobs = read_blobs(repo, start, base_paths)
    head_blobs = read_blobs(repo, head, ledger_paths_at(repo, head))
    problems: list[str] = []
    for path in base_paths:
        if path not in head_blobs:
            removed = _removed_file_problem(path, base_blobs[path], head_blobs)
            problems += [removed] if removed else []
            continue
        problems += compare_rows(path, rows(base_blobs[path]), rows(head_blobs[path]))
    canonical_intents = canonical_path("intents")
    canonical_intent_rows = rows(head_blobs.get(canonical_intents, b""))
    removed_fragment_rows = _removed_fragment_intent_rows(base_blobs, head_blobs)
    for path, blob in head_blobs.items():
        if _is_canonical_ledger(path):
            problems += out_of_order_rows(path, rows(blob))
        if _is_intent_ledger(path):
            moved_rows = removed_fragment_rows if path == canonical_intents else None
            base_rows = rows(base_blobs.get(path, b""))
            problems += duplicate_intent_rows(path, base_rows, rows(blob), canonical_intent_rows, moved_rows=moved_rows)
    return problems, len(base_paths)


def _is_canonical_ledger(path: str) -> bool:
    hit = classify(path)
    return hit is not None and hit[0] == "canonical"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Fail when a ledger row of the base changed on the head.")
    parser.add_argument("--repo", type=Path, default=REPO_ROOT)
    parser.add_argument("--base", required=True)
    parser.add_argument("--head", required=True)
    args = parser.parse_args(argv)
    try:
        problems, checked = check_append_only(args.repo, args.base, args.head)
    except (UnreadableBase, OSError) as error:
        print(f"cannot read the ledgers: {error}", file=sys.stderr)
        return 2
    for problem in problems:
        print(problem, file=sys.stderr)
    if problems:
        return 1
    print(f"ledger rows append-only: {checked} files checked")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
