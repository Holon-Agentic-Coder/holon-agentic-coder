from __future__ import annotations

import json
import subprocess
from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path

import pytest
from sandbox_executor.flow import parent_branch_refresh
from sandbox_executor.flow.conflict_classes import classify_merge_conflicts
from sandbox_executor.flow.conflict_classes_resolve import resolve_mechanical
from sandbox_executor.flow.ledger_interleave import resolve_ledger_only_conflicts
from sandbox_executor.flow.ledger_reconcile import ConflictResolutionError
from sandbox_executor.flow.review.conflict_merge import _merge_target_ledger_only
from sandbox_executor.flow.target_probe import TargetProbe
from sandbox_executor.flow.target_sync import sync_with_target
from sandbox_executor.flow.target_sync_result import CodeResolution, SyncBoundary, SyncRequest
from sandbox_executor.ledger.promoted_fragment import PromotedFragmentRefused

from tests.flow.helpers import _git
from tests.ledger_conflict_repos import (
    EXECUTIONS_FRAGMENT,
    FLOW_BRANCH,
    LEDGER,
    LedgerStageRepos,
    blob_bytes,
)

LINE_SEPARATOR = chr(0x2028)


def _row(name: str, day: str, note: str = "") -> bytes:
    row = {"execution_id": f"E-{name}", "created_at": f"2026-11-{day}T00:00:00Z"} | ({"note": note} if note else {})
    return json.dumps(row, separators=(",", ":"), ensure_ascii=False).encode() + b"\n"


B1, B2 = _row("b1", "01"), _row("b2", "02")
A1, A2, A3 = _row("a1", "05"), _row("a2", "06"), _row("a3", "07")
SEPARATED = _row("sep", "05", f"before{LINE_SEPARATOR}after")
BASE = B1 + B2
CRLF_BASE = BASE.replace(b"\n", b"\r\n")


@dataclass(frozen=True)
class Merged:
    data: bytes | None = None
    refusal: str = ""


@dataclass(frozen=True)
class Case:
    base: bytes
    ours: bytes
    theirs: bytes
    path: str = EXECUTIONS_FRAGMENT


def _in_progress(work: Path) -> bool:
    return subprocess.run(["git", "rev-parse", "-q", "--verify", "MERGE_HEAD"], cwd=work).returncode == 0


def _start_merge(work: Path) -> None:
    merge = subprocess.run(["git", "merge", "--no-ff", "--no-commit", "origin/main"], cwd=work, capture_output=True)
    assert merge.returncode == 1, merge.stdout


def _unmerged_stage_numbers(work: Path, path: str) -> set[str]:
    return {line.split()[2] for line in _git(work, "ls-files", "-u", "--", path).splitlines()}


def _through_integration(work: Path, path: str) -> Merged:
    _start_merge(work)
    try:
        assert resolve_ledger_only_conflicts(str(work)) is True
    except ConflictResolutionError as exc:
        return Merged(refusal=str(exc))
    return Merged(data=blob_bytes(work, f":0:{path}"))


def _through_mechanical(work: Path, path: str) -> Merged:
    _start_merge(work)
    classified = classify_merge_conflicts(str(work), [path])
    try:
        outcome = resolve_mechanical(str(work), classified)
    except PromotedFragmentRefused as exc:
        assert _unmerged_stage_numbers(work, path) >= {"2", "3"}
        return Merged(refusal=str(exc))
    if outcome.code_paths:
        return Merged(refusal=f"handed to the code resolver: {outcome.code_paths}")
    return Merged(data=blob_bytes(work, f":0:{path}"))


def _through_gate(work: Path, path: str) -> Merged:
    outcome = _merge_target_ledger_only(str(work), "refs/remotes/origin/main", "gate merge")
    if not outcome.merged:
        assert not _in_progress(work)
        return Merged(refusal=outcome.error)
    return Merged(data=blob_bytes(work, f"HEAD:{path}"))


DRIVERS: dict[str, Callable[[Path, str], Merged]] = {
    "integration": _through_integration,
    "mechanical": _through_mechanical,
    "gate": _through_gate,
}


def _merged(repos: LedgerStageRepos, tmp_path: Path, driver: str, case: Case) -> tuple[Path, Merged]:
    tmp_path.mkdir(parents=True, exist_ok=True)
    work = repos(tmp_path, case.path, case.base, case.ours, case.theirs)
    return work, DRIVERS[driver](work, case.path)


REFUSED_CASES = {
    "crlf-ours": Case(BASE, CRLF_BASE + A1, BASE + A2),
    "crlf-theirs": Case(BASE, BASE + A1, CRLF_BASE + A2),
    "blank-ours": Case(BASE, BASE + b"\n" + A1, BASE + A2),
    "blank-theirs": Case(BASE, BASE + A1, BASE + b"  \n" + A2),
    "broken-json-base": Case(B1 + b"not json\n", B1 + b"not json\n" + A1, B1 + b"not json\n" + A2),
    "broken-json-ours": Case(BASE, BASE + b"{broken\n", BASE + A2),
    "broken-json-theirs": Case(BASE, BASE + A1, BASE + b"[1, 2]\n"),
    "ours-removed-base-rows": Case(BASE, A1, BASE + A2),
    "theirs-removed-base-rows": Case(BASE, BASE + A1, A2),
    "crlf-canonical": Case(BASE, CRLF_BASE + A1, BASE + A2, LEDGER),
    "removed-canonical": Case(BASE, A1, BASE + A2, LEDGER),
}


@pytest.mark.parametrize("driver", DRIVERS)
@pytest.mark.parametrize("case", REFUSED_CASES.values(), ids=REFUSED_CASES)
def test_every_path_refuses_naming_the_file_and_keeps_the_branch_bytes(ledger_stage_repos, tmp_path, driver, case):
    work, merged = _merged(ledger_stage_repos, tmp_path, driver, case)

    assert merged.data is None
    assert merged.refusal.startswith(f"{case.path} refused"), merged.refusal
    assert blob_bytes(work, f"HEAD:{case.path}") == case.ours


@pytest.mark.parametrize("driver", DRIVERS)
def test_a_removed_base_row_is_never_put_back(ledger_stage_repos, tmp_path, driver):
    case = REFUSED_CASES["ours-removed-base-rows"]
    work, merged = _merged(ledger_stage_repos, tmp_path, driver, case)

    assert merged.data is None
    assert B1 not in blob_bytes(work, f"HEAD:{case.path}")


@pytest.mark.parametrize("driver", DRIVERS)
def test_a_raw_line_separator_stays_inside_its_row(ledger_stage_repos, tmp_path, driver):
    _, merged = _merged(ledger_stage_repos, tmp_path, driver, Case(BASE, BASE + SEPARATED, BASE + A2))

    assert merged.data == BASE + SEPARATED + A2, merged.refusal
    assert merged.data.count(b"\n") == 4
    assert LINE_SEPARATOR.encode() in merged.data


PLAIN_CASES = {
    "pending": Case(BASE, BASE + A1 + A3, BASE + A2),
    "canonical": Case(BASE, BASE + A1 + A3, BASE + A2, LEDGER),
}


def _is_ordered_subsequence(rows: list[bytes], merged_rows: list[bytes]) -> bool:
    remaining = iter(merged_rows)
    return all(row in remaining for row in rows)


@pytest.mark.parametrize("case", PLAIN_CASES.values(), ids=PLAIN_CASES)
def test_every_path_gives_the_same_rows_in_the_same_order(ledger_stage_repos, tmp_path, case):
    results = {name: _merged(ledger_stage_repos, tmp_path / name, name, case)[1] for name in DRIVERS}

    assert {name: merged.data for name, merged in results.items()} == dict.fromkeys(DRIVERS, BASE + A1 + A2 + A3)


@pytest.mark.parametrize("driver", DRIVERS)
@pytest.mark.parametrize("case", PLAIN_CASES.values(), ids=PLAIN_CASES)
def test_the_target_rows_stay_an_ordered_subsequence(ledger_stage_repos, tmp_path, driver, case):
    _, merged = _merged(ledger_stage_repos, tmp_path, driver, case)

    assert merged.data is not None, merged.refusal
    assert _is_ordered_subsequence(case.theirs.splitlines(), merged.data.splitlines())
    assert _is_ordered_subsequence(case.ours.splitlines(), merged.data.splitlines())


class _CodeResolverMustNotRun:
    def __init__(self) -> None:
        self.calls: list[list[str]] = []

    def __call__(self, worktree: str, code_paths: list[str], probe: TargetProbe) -> CodeResolution:
        self.calls.append(list(code_paths))
        return CodeResolution(resolved=False, tier="none")


@pytest.mark.parametrize("case", ["crlf-ours", "broken-json-base", "theirs-removed-base-rows"])
def test_a_target_sync_refusal_aborts_the_merge_before_the_code_resolver(ledger_stage_repos, tmp_path, case):
    refused = REFUSED_CASES[case]
    work = ledger_stage_repos(tmp_path, refused.path, refused.base, refused.ours, refused.theirs)
    resolver = _CodeResolverMustNotRun()
    request = SyncRequest(
        str(work), FLOW_BRANCH, "main", "execute", SyncBoundary.STAGE_START, str(work / LEDGER), "E-3-z"
    )

    result = sync_with_target(replace(request, code_resolver=resolver))

    assert result.status == "blocked"
    assert f"{refused.path} refused" in (result.error or "")
    assert resolver.calls == []
    assert not _in_progress(work)


@pytest.mark.parametrize("case", ["crlf-ours", "broken-json-base", "theirs-removed-base-rows"])
def test_a_parent_refresh_refusal_aborts_the_merge_and_names_the_file(ledger_stage_repos, tmp_path, case):
    refused = REFUSED_CASES[case]
    work = ledger_stage_repos(tmp_path, refused.path, refused.base, refused.ours, refused.theirs)
    head = _git(work, "rev-parse", "HEAD")

    error = parent_branch_refresh._merge_remote_tip(str(work), FLOW_BRANCH, _git(work, "rev-parse", "origin/main"))

    assert error is not None and "was aborted" in error
    assert f"{refused.path} refused" in error
    assert not _in_progress(work)
    assert _git(work, "rev-parse", "HEAD") == head
