from __future__ import annotations

import re
import shutil
import subprocess
from collections.abc import Mapping
from functools import partial
from pathlib import Path
from types import SimpleNamespace

import pytest
from sandbox_executor.entrypoint import conflict_resolver, conflict_resolver_mechanical
from sandbox_executor.entrypoint.conflict_resolver import DECISION_PATH, ResolverInput
from sandbox_executor.entrypoint.conflict_resolver_mechanical import resolve_mechanical_paths
from sandbox_executor.entrypoint.conflict_resolver_verify import RESOLVED, Verdict
from sandbox_executor.ledger.reconcile import ConflictResolutionError

from tests.hermetic_fixtures import UV
from tests.process_helpers import checked_git

LEDGER_PATHS = [
    "holon-knowledge/ledger/intents.jsonl",
    "holon-knowledge/ledger/plans.jsonl",
    "holon-knowledge/ledger/executions.jsonl",
    "holon-knowledge/ledger/pending/2026/executions.jsonl",
]


def _write(repo: Path, rel: str, text: str) -> None:
    path = repo / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _commit(repo: Path, rel: str, text: str, message: str) -> None:
    _write(repo, rel, text)
    checked_git(repo, "add", rel)
    checked_git(repo, "commit", "-q", "-m", message)


def _init(repo: Path) -> None:
    repo.mkdir()
    checked_git(repo, "init", "-q", "-b", "main")
    checked_git(repo, "config", "user.email", "t@example.com")
    checked_git(repo, "config", "user.name", "T")


def _marked(ours: str, theirs: str) -> str:
    return f"<<<<<<< HEAD\n{ours}=======\n{theirs}>>>>>>> feature\n"


def _synthetic_conflict(tmp_path: Path, rel: str, base: str | None, ours: str, theirs: str) -> tuple[Path, str]:
    repo = tmp_path / "repo"
    _init(repo)
    _commit(repo, "README.md", "seed\n", "seed")
    if base is not None:
        _commit(repo, rel, base, "base")
    _write(repo, rel, _marked(ours, theirs))
    merge_base = checked_git(repo, "rev-parse", "HEAD")
    return repo, merge_base


def _merged_ledger_conflict(tmp_path: Path, rel: str, base: str, ours: str, theirs: str) -> tuple[Path, str]:
    repo = tmp_path / "repo"
    _init(repo)
    _commit(repo, rel, base, "base")
    checked_git(repo, "checkout", "-q", "-b", "feature")
    _commit(repo, rel, ours, "ours rows")
    checked_git(repo, "checkout", "-q", "main")
    _commit(repo, rel, theirs, "theirs rows")
    merge_base = checked_git(repo, "rev-parse", "HEAD~1")
    merge = subprocess.run(["git", "merge", "--no-commit", "feature"], cwd=repo, capture_output=True, text=True)
    assert merge.returncode != 0
    return repo, merge_base


def _row(row_id: str) -> str:
    return f'{{"execution_id":"{row_id}"}}\n'


BASE_ROWS = _row("A")
SHARED_ROW = _row("B")
HEAD_ROWS = BASE_ROWS + SHARED_ROW + _row("C")
MAIN_ROWS = BASE_ROWS + SHARED_ROW + _row("D")


@pytest.mark.parametrize("rel", LEDGER_PATHS)
def test_ledger_append_only_conflict_settles_by_deduplicated_union(tmp_path: Path, rel: str) -> None:
    repo, merge_base = _merged_ledger_conflict(tmp_path, rel, BASE_ROWS, HEAD_ROWS, MAIN_ROWS)
    settled, remaining = resolve_mechanical_paths(str(repo), (rel,), merge_base)
    assert settled == [rel] and remaining == []
    expected = BASE_ROWS + SHARED_ROW + _row("D") + _row("C")
    assert (repo / rel).read_text(encoding="utf-8") == expected


@pytest.mark.parametrize(
    ("conflict", "reason"),
    [(_merged_ledger_conflict, "not append-only"), (_synthetic_conflict, "no unmerged index entry")],
    ids=["real-merge", "markers-without-index-stages"],
)
def test_ledger_edit_of_a_base_row_is_refused_and_names_the_file(tmp_path: Path, conflict, reason: str) -> None:
    rel = "holon-knowledge/ledger/intents.jsonl"
    edited = BASE_ROWS + _row("B-edited")
    repo, merge_base = conflict(tmp_path, rel, BASE_ROWS + _row("B"), BASE_ROWS + _row("B") + _row("C"), edited)
    marked = (repo / rel).read_bytes()
    with pytest.raises(ConflictResolutionError, match=rf"{re.escape(rel)} refused: .*{reason}"):
        resolve_mechanical_paths(str(repo), (rel,), merge_base)
    assert b"<<<<<<<" in marked and (repo / rel).read_bytes() == marked


def test_unknown_merge_base_escalates_markdown_while_a_ledger_reads_its_base_from_the_index(tmp_path: Path) -> None:
    rel = "holon-knowledge/ledger/intents.jsonl"
    notes = "plans/notes.md"
    repo, _ = _merged_ledger_conflict(tmp_path, rel, BASE_ROWS, HEAD_ROWS, MAIN_ROWS)
    _write(repo, notes, _marked("base\nours\n", "base\ntheirs\n"))
    settled, remaining = resolve_mechanical_paths(str(repo), (rel, notes), "")
    assert settled == [rel] and remaining == [notes]


def test_non_mechanical_paths_stay_remaining(tmp_path: Path) -> None:
    repo, merge_base = _synthetic_conflict(tmp_path, "src/app.py", "base = 0\n", "ours = 1\n", "theirs = 2\n")
    settled, remaining = resolve_mechanical_paths(str(repo), ("src/app.py",), merge_base)
    assert settled == [] and remaining == ["src/app.py"]


def test_markdown_unchanged_side_is_replaced_by_the_other(tmp_path: Path) -> None:
    rel = "plans/P-1-y.md"
    base = "# Plan\n\nbody\n"
    repo, merge_base = _synthetic_conflict(tmp_path, rel, base, base, base + "## New section\n")
    settled, remaining = resolve_mechanical_paths(str(repo), (rel,), merge_base)
    assert settled == [rel] and remaining == []
    assert (repo / rel).read_text(encoding="utf-8") == base + "## New section\n"


def test_markdown_add_add_identical_copies_settle(tmp_path: Path) -> None:
    rel = "executions/E-1-z.md"
    repo, merge_base = _synthetic_conflict(tmp_path, rel, None, "# Record\n", "# Record\n")
    settled, remaining = resolve_mechanical_paths(str(repo), (rel,), merge_base)
    assert settled == [rel] and remaining == []
    assert (repo / rel).read_text(encoding="utf-8") == "# Record\n"


def test_markdown_non_overlapping_appends_concatenate(tmp_path: Path) -> None:
    rel = "executions/E-2-z.md"
    base = "| col |\n| --- |\n"
    ours = base + "| a |\n"
    theirs = base + "| b |\n"
    repo, merge_base = _synthetic_conflict(tmp_path, rel, base, ours, theirs)
    settled, remaining = resolve_mechanical_paths(str(repo), (rel,), merge_base)
    assert settled == [rel] and remaining == []
    assert (repo / rel).read_text(encoding="utf-8") == ours + theirs[len(base) :]


def test_markdown_overlapping_mid_file_edit_escalates(tmp_path: Path) -> None:
    rel = "plans/P-2-y.md"
    base = "one\ntwo\nthree\n"
    ours = "one\nOURS\ntwo\nthree\n"
    theirs = "one\nTHEIRS\ntwo\nthree\n"
    repo, merge_base = _synthetic_conflict(tmp_path, rel, base, ours, theirs)
    settled, remaining = resolve_mechanical_paths(str(repo), (rel,), merge_base)
    assert settled == [] and remaining == [rel]
    assert "<<<<<<<" in (repo / rel).read_text(encoding="utf-8")


def test_markdown_setext_rule_in_an_appended_block_escalates(tmp_path: Path) -> None:
    rel = "executions/E-3-z.md"
    base = "doc\n"
    ours = base + "Heading\n=======\n"
    theirs = base + "other\n"
    repo, merge_base = _synthetic_conflict(tmp_path, rel, base, ours, theirs)
    settled, remaining = resolve_mechanical_paths(str(repo), (rel,), merge_base)
    assert settled == [] and remaining == [rel]
    assert "<<<<<<<" in (repo / rel).read_text(encoding="utf-8")


class _FakeUvLockRunner:
    def __init__(self, exit_code: int, rewrites_lock: bool) -> None:
        self.exit_code = exit_code
        self.rewrites_lock = rewrites_lock
        self.calls: list[tuple[list[str], dict[str, str] | None]] = []

    def __call__(self, args, cwd, env=None):
        self.calls.append((list(args), env))
        if self.rewrites_lock and args == ["uv", "lock"]:
            (Path(cwd) / "uv.lock").write_text("version = 1\n", encoding="utf-8")
        return subprocess.CompletedProcess(args, self.exit_code, "", "")


def _uv_lock_conflict_repo(tmp_path: Path) -> tuple[Path, str]:
    repo = tmp_path / "repo"
    _init(repo)
    _commit(repo, "README.md", "seed\n", "seed")
    _write(repo, "uv.lock", "<<<<<<< HEAD\nours\n=======\ntheirs\n>>>>>>> feature\n")
    return repo, checked_git(repo, "rev-parse", "HEAD")


def test_uv_lock_conflict_regenerates_and_settles(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo, merge_base = _uv_lock_conflict_repo(tmp_path)
    runner = _FakeUvLockRunner(0, rewrites_lock=True)
    monkeypatch.setattr(conflict_resolver_mechanical, "run_cmd", runner)
    settled, remaining = resolve_mechanical_paths(str(repo), ("uv.lock",), merge_base)
    assert settled == ["uv.lock"] and remaining == []
    assert (repo / "uv.lock").read_text(encoding="utf-8") == "version = 1\n"


def test_uv_lock_child_runs_under_an_env_that_allows_rewriting(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo, merge_base = _uv_lock_conflict_repo(tmp_path)
    runner = _FakeUvLockRunner(0, rewrites_lock=True)
    monkeypatch.setattr(conflict_resolver_mechanical, "run_cmd", runner)
    resolve_mechanical_paths(str(repo), ("uv.lock",), merge_base)
    lock_env = runner.calls[0][1]
    assert lock_env is not None and "UV_FROZEN" not in lock_env


@pytest.mark.skipif(not shutil.which(UV), reason="uv is not available to run a real lock child")
def test_uv_lock_child_really_rewrites_the_lockfile_marker_free(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # why: the stubbed tests only inspect the env dict handed to run_cmd; this executes a real uv
    # why: lock child so the marker-free rewrite of uv.lock is proven, not just the environment overlay
    monkeypatch.setenv("UV_PYTHON_DOWNLOADS", "never")
    repo, merge_base = _uv_lock_conflict_repo(tmp_path)
    _write(repo, "pyproject.toml", '[project]\nname = "fixture"\nversion = "0.1.0"\nrequires-python = ">=3.11"\n')
    settled, remaining = resolve_mechanical_paths(str(repo), ("uv.lock",), merge_base)
    assert settled == ["uv.lock"] and remaining == []
    lockfile = (repo / "uv.lock").read_text(encoding="utf-8")
    assert 'name = "fixture"' in lockfile
    markers = conflict_resolver_mechanical.GIT_MARKERS
    assert not any(line.startswith(marker) for line in lockfile.splitlines() for marker in markers)


def test_uv_lock_regeneration_failure_escalates_and_restores(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    conflicted = "<<<<<<< HEAD\nours\n=======\ntheirs\n>>>>>>> feature\n"
    repo, merge_base = _uv_lock_conflict_repo(tmp_path)
    runner = _FakeUvLockRunner(2, rewrites_lock=False)
    monkeypatch.setattr(conflict_resolver_mechanical, "run_cmd", runner)
    settled, remaining = resolve_mechanical_paths(str(repo), ("uv.lock",), merge_base)
    assert settled == [] and remaining == ["uv.lock"]
    assert (repo / "uv.lock").read_text(encoding="utf-8") == conflicted


_mechanical_request = partial(
    ResolverInput,
    ours_sha="HEAD",
    theirs_sha="HEAD",
    target_ref="origin/main",
    intent={"intent_id": "I-1"},
    plan_path="",
    tier="claude-haiku-4-5",
)


def test_mixed_paths_send_only_the_code_path_to_the_agent_turn(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    rel = "holon-knowledge/ledger/intents.jsonl"
    repo, merge_base = _merged_ledger_conflict(tmp_path, rel, BASE_ROWS, HEAD_ROWS, MAIN_ROWS)
    _write(repo, "src/app.py", _marked("ours = 1\n", "theirs = 2\n"))
    prompts: list[str] = []

    def fake_turn(
        repo_dir: str, runner_name: str, model: str, prompt: str, *, env: Mapping[str, str] | None = None
    ) -> None:
        assert env is None
        prompts.append(prompt)
        return None

    monkeypatch.setattr(conflict_resolver, "run_agent_turn", fake_turn)
    monkeypatch.setattr(conflict_resolver, "verify_resolution", lambda *_a: Verdict(RESOLVED))
    request = _mechanical_request((rel, "src/app.py"), merge_base)
    verdict = conflict_resolver.resolve(str(repo), request, "claude-agent", "m")
    assert verdict.verdict == RESOLVED
    assert len(prompts) == 1
    assert "- `src/app.py`" in prompts[0] and rel not in prompts[0]
    assert (repo / rel).read_text(encoding="utf-8") == BASE_ROWS + SHARED_ROW + _row("D") + _row("C")


def test_all_mechanical_paths_bypass_the_agent_turn(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    rel = "holon-knowledge/ledger/executions.jsonl"
    repo, merge_base = _merged_ledger_conflict(tmp_path, rel, BASE_ROWS, HEAD_ROWS, MAIN_ROWS)

    def refuse_turn(*_args) -> None:
        raise AssertionError("an all-mechanical request must not run an agent turn")

    monkeypatch.setattr(conflict_resolver, "run_agent_turn", refuse_turn)
    monkeypatch.setattr(conflict_resolver, "verify_resolution", lambda *_a: Verdict(RESOLVED, reason="bypassed"))
    verdict = conflict_resolver.resolve(str(repo), _mechanical_request((rel,), merge_base), "claude-agent", "m")
    assert verdict.verdict == RESOLVED and verdict.reason == "bypassed"
    assert (repo / rel).read_text(encoding="utf-8") == BASE_ROWS + SHARED_ROW + _row("D") + _row("C")


def test_resolve_leaves_the_decision_file_untouched_on_bypass(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    rel = "holon-knowledge/ledger/plans.jsonl"
    repo, merge_base = _merged_ledger_conflict(tmp_path, rel, BASE_ROWS, HEAD_ROWS, MAIN_ROWS)
    monkeypatch.setattr(conflict_resolver, "run_agent_turn", lambda *_a: None)
    monkeypatch.setattr(conflict_resolver, "verify_resolution", lambda *_a: SimpleNamespace())
    conflict_resolver.resolve(str(repo), _mechanical_request((rel,), merge_base), "claude-agent", "m")
    assert not (repo / DECISION_PATH).exists()
