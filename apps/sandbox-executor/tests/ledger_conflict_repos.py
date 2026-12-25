from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path

import pytest

from tests.flow.helpers import _git

LEDGER = "holon-knowledge/ledger/executions.jsonl"
BRANCH = "I-1-x/P-2-y/E-3-z/_"


def _row(execution_id: str, created_at: str | None) -> str:
    row = {"execution_id": execution_id} | ({"created_at": created_at} if created_at else {})
    return json.dumps(row, separators=(",", ":")) + "\n"


def _commit(work: Path, rel: str, text: str, message: str) -> None:
    path = work / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    _git(work, "add", rel)
    _git(work, "commit", "-q", "-m", message)


def build_conflicting_repos(tmp_path: Path) -> tuple[Path, Path]:
    origin, work = tmp_path / "origin.git", tmp_path / "work"
    _git(tmp_path, "init", "-q", "--bare", "-b", "main", str(origin))
    _git(tmp_path, "clone", "-q", str(origin), str(work))
    base = _row("E-base", "2026-11-01T00:00:00Z")
    _commit(work, LEDGER, base, "base")
    _git(work, "push", "-q", "origin", "HEAD:refs/heads/main")
    _git(work, "checkout", "-q", "-b", BRANCH)
    head_rows = [_row("E-late", "2026-11-05T00:00:00Z"), _row("E-early", "2026-11-03T00:00:00+00:00")]
    _commit(work, LEDGER, base + "".join(head_rows), "head rows")
    _commit(work, "src/feature.py", "x = 1\n", "feature")
    _git(work, "push", "-q", "origin", f"HEAD:refs/heads/{BRANCH}")
    _git(work, "checkout", "-q", "main")
    _commit(work, LEDGER, base + _row("E-main", "2026-11-04T00:00:00Z"), "main row")
    _git(work, "push", "-q", "origin", "HEAD:refs/heads/main")
    _git(work, "fetch", "-q", "origin")
    return origin, work


def refuse_test_runs(monkeypatch: pytest.MonkeyPatch) -> None:

    def refuse(*_args, **_kwargs):
        raise AssertionError("a ledger-only merge must not run the test suite")

    monkeypatch.setattr("sandbox_executor.flow.review.local_tests.run_measurement", refuse)
    monkeypatch.setattr("sandbox_executor.entrypoint.test_measurement.run_test_task", refuse)


FLOW_BRANCH = "I-1-x/P-2-y/E-3-z/_"


def _write_file(path: Path, content: str | bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(content, bytes):
        path.write_bytes(content)
    else:
        path.write_text(content, encoding="utf-8")


def build_flow_repos(tmp_path: Path, base_files: dict[str, str | bytes] | None = None) -> tuple[Path, Path]:
    origin, work = tmp_path / "origin.git", tmp_path / "work"
    _git(tmp_path, "init", "-q", "--bare", "-b", "main", str(origin))
    _git(tmp_path, "clone", "-q", str(origin), str(work))
    for rel, content in (base_files or {"README.md": "base\n"}).items():
        _write_file(work / rel, content)
    _git(work, "add", "-A")
    _git(work, "commit", "-q", "-m", "base")
    _git(work, "push", "-q", "origin", "HEAD:refs/heads/main")
    _git(work, "checkout", "-q", "-b", FLOW_BRANCH)
    _git(work, "push", "-q", "origin", f"HEAD:refs/heads/{FLOW_BRANCH}")
    _git(work, "fetch", "-q", "origin")
    return origin, work


def commit_on(work: Path, branch: str, files: dict[str, str | bytes | None], message: str) -> str:
    current = _git(work, "rev-parse", "--abbrev-ref", "HEAD")
    if branch != current:
        _git(work, "checkout", "-q", "-B", branch, f"origin/{branch}")
    for rel, content in files.items():
        if content is None:
            _git(work, "rm", "-q", rel)
            continue
        _write_file(work / rel, content)
        _git(work, "add", rel)
    _git(work, "commit", "-q", "-m", message)
    sha = _git(work, "rev-parse", "HEAD")
    _git(work, "push", "-q", "origin", f"HEAD:refs/heads/{branch}")
    if branch != current:
        _git(work, "checkout", "-q", current)
    return sha


@dataclass(frozen=True)
class PromotedFragment:
    pending_path: str
    base_rows: tuple[bytes, ...]
    flow_rows: tuple[bytes, ...]
    promoted_rows: tuple[bytes, ...]

    @classmethod
    def appended(cls, pending_path: str, base_rows: tuple[bytes, ...], appended_rows: tuple[bytes, ...]):
        return cls(pending_path, base_rows, base_rows + appended_rows, base_rows)

    @property
    def canonical_path(self) -> str:
        kind = self.pending_path.split("/")[-2]
        return f"holon-knowledge/ledger/{kind}.jsonl"


@dataclass(frozen=True)
class PromotedFragmentRepos:
    work: Path
    flow_sha: str
    main_sha: str


def build_promoted_fragment_repos(tmp_path: Path, fragments: list[PromotedFragment]) -> PromotedFragmentRepos:
    canonical = {
        fragment.canonical_path: _row(f"seed-{fragment.canonical_path}", None).encode() for fragment in fragments
    }
    base = {fragment.pending_path: b"".join(fragment.base_rows) for fragment in fragments}
    _origin, work = build_flow_repos(tmp_path, {"README.md": "base\n", **canonical, **base})
    flow = {fragment.pending_path: b"".join(fragment.flow_rows) for fragment in fragments}
    flow_sha = commit_on(work, FLOW_BRANCH, flow, "flow rows")
    for fragment in fragments:
        canonical[fragment.canonical_path] += b"".join(fragment.promoted_rows)
    promotion: dict[str, str | bytes | None] = {**canonical, **dict.fromkeys(base)}
    main_sha = commit_on(work, "main", promotion, "promote pending fragments")
    _git(work, "fetch", "-q", "origin")
    return PromotedFragmentRepos(work, flow_sha, main_sha)
