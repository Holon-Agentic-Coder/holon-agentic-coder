from __future__ import annotations

import hashlib
import json
import subprocess
from collections.abc import Callable, Mapping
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


def blob_bytes(work: Path, spec: str) -> bytes:
    shown = subprocess.run(["git", "cat-file", "blob", spec], cwd=work, capture_output=True, check=True)
    assert shown.returncode == 0, shown.stderr
    return shown.stdout


def refuse_test_runs(monkeypatch: pytest.MonkeyPatch) -> None:

    def refuse(*_args, **_kwargs):
        raise AssertionError("a ledger-only merge must not run the test suite")

    monkeypatch.setattr("sandbox_executor.flow.review.local_tests.run_measurement", refuse)
    monkeypatch.setattr("sandbox_executor.entrypoint.test_measurement.run_test_task", refuse)


FLOW_BRANCH = "I-1-x/P-2-y/E-3-z/_"


def _write_file(work: Path, rel: str, content: str | bytes) -> None:
    path = work / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content if isinstance(content, bytes) else content.encode("utf-8"))


def build_flow_repos(tmp_path: Path, base_files: Mapping[str, str | bytes] | None = None) -> tuple[Path, Path]:
    origin, work = tmp_path / "origin.git", tmp_path / "work"
    _git(tmp_path, "init", "-q", "--bare", "-b", "main", str(origin))
    _git(tmp_path, "clone", "-q", str(origin), str(work))
    for rel, text in (base_files or {"README.md": "base\n"}).items():
        _write_file(work, rel, text)
    _git(work, "add", "-A")
    _git(work, "commit", "-q", "-m", "base")
    _git(work, "push", "-q", "origin", "HEAD:refs/heads/main")
    _git(work, "checkout", "-q", "-b", FLOW_BRANCH)
    _git(work, "push", "-q", "origin", f"HEAD:refs/heads/{FLOW_BRANCH}")
    _git(work, "fetch", "-q", "origin")
    return origin, work


def commit_on(work: Path, branch: str, files: Mapping[str, str | bytes | None], message: str) -> str:
    current = _git(work, "rev-parse", "--abbrev-ref", "HEAD")
    if branch != current:
        _git(work, "checkout", "-q", "-B", branch, f"origin/{branch}")
    for rel, text in files.items():
        if text is None:
            _git(work, "rm", "-q", rel)
            continue
        _write_file(work, rel, text)
        _git(work, "add", rel)
    _git(work, "commit", "-q", "-m", message)
    sha = _git(work, "rev-parse", "HEAD")
    _git(work, "push", "-q", "origin", f"HEAD:refs/heads/{branch}")
    if branch != current:
        _git(work, "checkout", "-q", current)
    return sha


EXECUTIONS_FRAGMENT = "holon-knowledge/ledger/pending/executions/I-1-x.jsonl"
PLANS_FRAGMENT = "holon-knowledge/ledger/pending/plans/I-1-x.jsonl"
CANONICAL_OF_FRAGMENT = {
    EXECUTIONS_FRAGMENT: "holon-knowledge/ledger/executions.jsonl",
    PLANS_FRAGMENT: "holon-knowledge/ledger/plans.jsonl",
}


def build_promoted_fragment_repos(
    tmp_path: Path,
    base: Mapping[str, str | bytes],
    flow: Mapping[str, str | bytes | None],
    target: Mapping[str, str | bytes | None],
) -> Path:
    work = build_flow_repos(tmp_path, base)[1]
    commit_on(work, FLOW_BRANCH, flow, "flow appends rows")
    commit_on(work, "main", target, "target promotes the fragments")
    _git(work, "fetch", "-q", "origin")
    return work


def build_ledger_stage_repos(tmp_path: Path, path: str, base: bytes, ours: bytes, theirs: bytes) -> Path:
    work = build_promoted_fragment_repos(tmp_path, {path: base}, {path: ours}, {path: theirs})
    _git(work, "config", "core.autocrlf", "false")
    return work


LedgerStageRepos = Callable[[Path, str, bytes, bytes, bytes], Path]


def ledger_stage_repos_name(path: str, base: bytes, ours: bytes, theirs: bytes) -> str:
    digests = "".join(hashlib.sha256(part).hexdigest() for part in (path.encode(), base, ours, theirs))
    return f"ledger-stages-{hashlib.sha256(digests.encode()).hexdigest()}"


def ledger_tip_state(work: Path, path: str) -> dict[str, object]:
    refs = ("HEAD", FLOW_BRANCH, "origin/main")
    return {
        "checked_out": _git(work, "rev-parse", "--abbrev-ref", "HEAD"),
        "commits_and_ledger_blobs": _git(work, "rev-parse", *refs, *(f"{ref}:{path}" for ref in refs)),
    }
