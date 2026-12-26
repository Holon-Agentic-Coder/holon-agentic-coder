from __future__ import annotations

import subprocess
from dataclasses import replace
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
from sandbox_executor.ledger.promoted_fragment import (
    FragmentConflict,
    PromotedFragmentRefused,
    canonical_ledger_of,
    kept_fragment_rows,
)

from tests.flow.helpers import _git
from tests.ledger_conflict_repos import (
    CANONICAL_OF_FRAGMENT,
    EXECUTIONS_FRAGMENT,
    FLOW_BRANCH,
    LEDGER,
    PLANS_FRAGMENT,
    _row,
    blob_bytes,
    build_promoted_fragment_repos,
)

DAYS = {"old": "01", "b1": "02", "b2": "03", "b3": "04", "a1": "05", "a2": "06"}
PREFIXES = {EXECUTIONS_FRAGMENT: "E-", PLANS_FRAGMENT: "P-"}
SIDE_WORDS = {"ours": "deleted on the side merged into (ours)", "theirs": "deleted on the side merged in (theirs)"}
BASE_NAMES = ("b1", "b2", "b3")
FEATURE = "src/feature.py"
UNMERGED = ("diff", "--name-only", "--diff-filter=U")


def _rows(prefix: str, *names: str) -> str:
    stamps = [f"2026-11-{DAYS[name]}T00:00:00Z" for name in names]
    return "".join(_row(f"{prefix}{name}", stamp) for name, stamp in zip(names, stamps, strict=True))


def _shape(appended: tuple[str, ...], canonical_names: tuple[str, ...] = ("old", *BASE_NAMES)) -> tuple[dict, ...]:
    base: dict[str, str] = {FEATURE: "x = 0\n"}
    flow: dict[str, str | None] = {}
    target: dict[str, str | None] = {}
    for fragment, canonical in CANONICAL_OF_FRAGMENT.items():
        prefix = PREFIXES[fragment]
        base[canonical], base[fragment] = _rows(prefix, "old"), _rows(prefix, *BASE_NAMES)
        flow[fragment] = _rows(prefix, *BASE_NAMES, *appended)
        target[canonical], target[fragment] = _rows(prefix, *canonical_names), None
    return base, flow, target


def _start_merge(work: Path, deleted_on: str) -> None:
    source = "origin/main"
    if deleted_on == "ours":
        _git(work, "checkout", "-q", "main")
        source = f"origin/{FLOW_BRANCH}"
    merge = subprocess.run(["git", "merge", "--no-ff", "--no-edit", source], cwd=work, capture_output=True)
    assert merge.returncode == 1


def _merge_in_progress(work: Path) -> bool:
    return subprocess.run(["git", "rev-parse", "-q", "--verify", "MERGE_HEAD"], cwd=work).returncode == 0


def _resolve_through_integration(work: Path) -> None:
    assert resolve_ledger_only_conflicts(str(work)) is True


def _resolve_through_mechanical(work: Path) -> None:
    outcome = resolve_mechanical(str(work), classify_merge_conflicts(str(work), _git(work, *UNMERGED).splitlines()))
    assert outcome.code_paths == [] and len(outcome.resolved) == len(CANONICAL_OF_FRAGMENT)


RESOLVERS = {"integration": _resolve_through_integration, "mechanical": _resolve_through_mechanical}


@pytest.mark.parametrize("deleted_on", ["ours", "theirs"])
@pytest.mark.parametrize("appended", [("a1", "a2"), ("a1",)], ids=["two-appended", "one-appended"])
@pytest.mark.parametrize("path_name", RESOLVERS)
def test_a_promoted_fragment_keeps_only_the_appended_rows_on_both_files(tmp_path, path_name, appended, deleted_on):
    shape = _shape(appended)
    work = build_promoted_fragment_repos(tmp_path, *shape)
    _start_merge(work, deleted_on)

    RESOLVERS[path_name](work)

    assert _git(work, *UNMERGED) == ""
    for fragment, canonical in CANONICAL_OF_FRAGMENT.items():
        expected = _rows(PREFIXES[fragment], *appended).encode()
        assert (work / fragment).read_bytes() == expected
        assert blob_bytes(work, f":0:{fragment}") == expected
        assert (work / canonical).read_bytes() == shape[2][canonical].encode()


@pytest.mark.parametrize("deleted_on", ["ours", "theirs"])
@pytest.mark.parametrize("path_name", RESOLVERS)
def test_a_fragment_whose_rows_are_all_canonical_is_removed_and_staged_as_deleted(tmp_path, path_name, deleted_on):
    work = build_promoted_fragment_repos(tmp_path, *_shape(("a1",), ("old", *BASE_NAMES, "a1")))
    _start_merge(work, deleted_on)

    RESOLVERS[path_name](work)

    assert _git(work, *UNMERGED) == ""
    for fragment in CANONICAL_OF_FRAGMENT:
        assert not (work / fragment).exists()
        assert _git(work, "ls-files", "--", fragment) == ""


@pytest.mark.parametrize("deleted_on", ["ours", "theirs"])
def test_the_refusal_names_the_file_the_row_and_the_side_that_deleted_the_fragment(tmp_path, deleted_on):
    work = build_promoted_fragment_repos(tmp_path, *_shape(("a1",), ("old", "b1", "b3")))
    _start_merge(work, deleted_on)

    with pytest.raises(ConflictResolutionError) as refused:
        resolve_ledger_only_conflicts(str(work))

    message = str(refused.value)
    assert message.startswith(f"{EXECUTIONS_FRAGMENT} refused: the fragment was {SIDE_WORDS[deleted_on]}; ")
    assert "not canonical" in message and '"execution_id":"E-b2"' in message
    assert EXECUTIONS_FRAGMENT in _git(work, *UNMERGED)


@pytest.mark.parametrize("deleted_on", ["ours", "theirs"])
def test_a_canonical_ledger_the_deleting_side_also_removed_cannot_be_read_and_refuses(tmp_path, deleted_on):
    base, flow, target = _shape(("a1",))
    target[CANONICAL_OF_FRAGMENT[EXECUTIONS_FRAGMENT]] = None
    work = build_promoted_fragment_repos(tmp_path, base, flow, target)
    _start_merge(work, deleted_on)

    with pytest.raises(ConflictResolutionError, match="cannot be read") as refused:
        resolve_ledger_only_conflicts(str(work))

    assert str(refused.value).startswith(f"{EXECUTIONS_FRAGMENT} refused: the fragment was {SIDE_WORDS[deleted_on]}")
    assert CANONICAL_OF_FRAGMENT[EXECUTIONS_FRAGMENT] in str(refused.value)


def _row_bytes(name: str, created_at: str | None = None) -> bytes:
    stamp = created_at or f"2026-11-{DAYS.get(name, '09')}T00:00:00Z"
    return _row(f"E-{name}", stamp).encode()


BASE_ROWS = b"".join(_row_bytes(name) for name in BASE_NAMES)
CANONICAL = _row_bytes("old") + BASE_ROWS


def test_rows_that_share_an_execution_id_but_differ_in_content_are_both_kept():
    first = b'{"execution_id": "E-a1", "created_at": "2026-11-05T00:00:00Z", "status": "running"}\n'
    second = b'{"execution_id": "E-a1", "created_at": "2026-11-05T00:00:00Z", "status": "success"}\n'

    kept = kept_fragment_rows(
        FragmentConflict(EXECUTIONS_FRAGMENT, BASE_ROWS, BASE_ROWS + first + second, CANONICAL, "theirs")
    )

    assert kept == [first.rstrip(b"\n"), second.rstrip(b"\n")]


def test_an_added_row_canonical_once_is_dropped_and_a_new_row_is_kept():
    kept = kept_fragment_rows(
        FragmentConflict(
            EXECUTIONS_FRAGMENT,
            BASE_ROWS,
            BASE_ROWS + _row_bytes("a1") + _row_bytes("a2"),
            CANONICAL + _row_bytes("a1"),
            "theirs",
        )
    )

    assert kept == [_row_bytes("a2").rstrip(b"\n")]


REFUSALS = {
    "base-row-changed": (
        _row_bytes("b1") + _row_bytes("b2", "2026-11-03T00:00:01Z") + _row_bytes("b3") + _row_bytes("a1"),
        CANONICAL,
        "merge base row 2 was changed, removed or reordered",
        "E-b2",
    ),
    "base-row-removed": (
        _row_bytes("b1") + _row_bytes("b3") + _row_bytes("a1"),
        CANONICAL,
        "merge base row 2 was changed, removed or reordered",
        "E-b2",
    ),
    "base-row-reordered": (
        _row_bytes("b2") + _row_bytes("b1") + _row_bytes("b3") + _row_bytes("a1"),
        CANONICAL,
        "merge base row 1 was changed, removed or reordered",
        "E-b1",
    ),
    "base-row-not-canonical": (
        BASE_ROWS + _row_bytes("a1"),
        _row_bytes("b1") + _row_bytes("b3"),
        "merge base row is not canonical",
        "E-b2",
    ),
    "base-row-canonical-twice": (
        BASE_ROWS + _row_bytes("a1"),
        CANONICAL + _row_bytes("b3"),
        "merge base row is canonical more than once",
        "E-b3",
    ),
    "added-row-canonical-twice": (
        BASE_ROWS + _row_bytes("a1"),
        CANONICAL + _row_bytes("a1") + _row_bytes("a1"),
        "added row is canonical more than once",
        "E-a1",
    ),
    "added-row-normalised-timestamp": (
        BASE_ROWS + _row_bytes("a1", "2026-11-05T00:00:00Z"),
        CANONICAL + _row_bytes("a1", "2026-11-05T00:00:00+00:00"),
        "only after normalisation",
        "E-a1",
    ),
    "added-row-crlf": (
        BASE_ROWS + _row_bytes("a1").rstrip(b"\n") + b"\r\n",
        CANONICAL + _row_bytes("a1"),
        "only after normalisation",
        "E-a1",
    ),
    "unparseable-line": (BASE_ROWS + b'{"execution_id": "E-a1", \n', CANONICAL, "line 4 of the changed side", "E-a1"),
    "blank-line": (BASE_ROWS + b"\n" + _row_bytes("a1"), CANONICAL, "line 4 of the changed side cannot be parsed", ""),
    "unreadable-canonical": (BASE_ROWS + _row_bytes("a1"), None, "holon-knowledge/ledger/executions.jsonl", ""),
}


@pytest.mark.parametrize(("changed", "canonical", "reason", "row"), REFUSALS.values(), ids=REFUSALS.keys())
def test_every_doubtful_row_refuses_and_names_the_file_the_row_and_the_deleting_side(changed, canonical, reason, row):
    with pytest.raises(PromotedFragmentRefused) as refused:
        kept_fragment_rows(FragmentConflict(EXECUTIONS_FRAGMENT, BASE_ROWS, changed, canonical, "theirs"))

    message = str(refused.value)
    assert message.startswith(f"{EXECUTIONS_FRAGMENT} refused: the fragment was {SIDE_WORDS['theirs']}; ")
    assert reason in message and row in message


@pytest.mark.parametrize(
    ("path", "canonical"),
    [
        (EXECUTIONS_FRAGMENT, "holon-knowledge/ledger/executions.jsonl"),
        (PLANS_FRAGMENT, "holon-knowledge/ledger/plans.jsonl"),
        ("holon-knowledge/ledger/executions.jsonl", None),
        ("holon-knowledge/ledger/pending/notes/I-1-x.jsonl", None),
        ("holon-knowledge/ledger/pending/executions/deep/I-1-x.jsonl", None),
    ],
)
def test_only_a_pending_fragment_of_a_known_ledger_has_a_canonical_ledger(path, canonical):
    assert canonical_ledger_of(path) == canonical


class _CodeResolverMustNotRun:
    def __init__(self) -> None:
        self.calls: list[list[str]] = []

    def __call__(self, worktree: str, code_paths: list[str], probe: TargetProbe) -> CodeResolution:
        self.calls.append(list(code_paths))
        return CodeResolution(resolved=False, tier="none")


def _sync(work: Path, resolver: _CodeResolverMustNotRun):
    boundary = SyncBoundary.STAGE_START
    request = SyncRequest(str(work), FLOW_BRANCH, "main", "execute", boundary, str(work / LEDGER), "E-3-z")
    return sync_with_target(replace(request, code_resolver=resolver))


def test_target_sync_keeps_only_the_rows_that_are_not_canonical(tmp_path):
    shape = _shape(("a1", "a2"))
    work = build_promoted_fragment_repos(tmp_path, *shape)
    resolver = _CodeResolverMustNotRun()

    result = _sync(work, resolver)

    assert result.status == "merged", result.error
    assert resolver.calls == []
    assert blob_bytes(work, f"HEAD:{PLANS_FRAGMENT}") == _rows("P-", "a1", "a2").encode()
    executions = blob_bytes(work, f"HEAD:{EXECUTIONS_FRAGMENT}")
    appended = _rows("E-", "a1", "a2").encode()
    assert executions.startswith(appended) and all(
        b'"target_sync"' in row for row in executions[len(appended) :].splitlines()
    )
    for canonical in CANONICAL_OF_FRAGMENT.values():
        assert blob_bytes(work, f"HEAD:{canonical}") == shape[2][canonical].encode()


def test_a_target_sync_refusal_aborts_the_merge_and_never_reaches_the_code_resolver(tmp_path):
    work = build_promoted_fragment_repos(tmp_path, *_shape(("a1",), ("old", "b1", "b3")))
    resolver = _CodeResolverMustNotRun()

    result = _sync(work, resolver)

    assert result.status == "blocked"
    assert f"{EXECUTIONS_FRAGMENT} refused: the fragment was {SIDE_WORDS['theirs']}" in (result.error or "")
    assert '"execution_id":"E-b2"' in (result.error or "")
    assert resolver.calls == []
    assert not _merge_in_progress(work)


def _refresh_from(work: Path, deleted_on: str) -> str | None:
    if deleted_on == "ours":
        _git(work, "checkout", "-q", "main")
        return parent_branch_refresh._merge_remote_tip(
            str(work), "main", _git(work, "rev-parse", f"origin/{FLOW_BRANCH}")
        )
    return parent_branch_refresh._merge_remote_tip(str(work), FLOW_BRANCH, _git(work, "rev-parse", "origin/main"))


@pytest.mark.parametrize("deleted_on", ["ours", "theirs"])
def test_parent_refresh_keeps_only_the_rows_that_are_not_canonical(tmp_path, deleted_on):
    work = build_promoted_fragment_repos(tmp_path, *_shape(("a1", "a2")))

    assert _refresh_from(work, deleted_on) is None

    assert len(_git(work, "rev-list", "--parents", "-n1", "HEAD").split()) == 3
    for fragment in CANONICAL_OF_FRAGMENT:
        assert blob_bytes(work, f"HEAD:{fragment}") == _rows(PREFIXES[fragment], "a1", "a2").encode()


def test_a_parent_refresh_refusal_aborts_the_merge_with_its_message(tmp_path):
    work = build_promoted_fragment_repos(tmp_path, *_shape(("a1",), ("old", "b1", "b3")))
    head = _git(work, "rev-parse", "HEAD")

    error = _refresh_from(work, "theirs")

    assert error is not None and "was aborted" in error
    assert f"{EXECUTIONS_FRAGMENT} refused: the fragment was {SIDE_WORDS['theirs']}" in error
    assert not _merge_in_progress(work)
    assert _git(work, "rev-parse", "HEAD") == head


def _gate_merge(work: Path, deleted_on: str):
    if deleted_on == "ours":
        _git(work, "checkout", "-q", "main")
        return _merge_target_ledger_only(str(work), f"origin/{FLOW_BRANCH}", "gate merge")
    return _merge_target_ledger_only(str(work), "origin/main", "gate merge")


@pytest.mark.parametrize("deleted_on", ["ours", "theirs"])
def test_the_conflict_gate_keeps_only_the_rows_that_are_not_canonical(tmp_path, deleted_on):
    work = build_promoted_fragment_repos(tmp_path, *_shape(("a1", "a2")))

    outcome = _gate_merge(work, deleted_on)

    assert outcome.merged and outcome.ledger_only, outcome.error
    for fragment in CANONICAL_OF_FRAGMENT:
        assert blob_bytes(work, f"HEAD:{fragment}") == _rows(PREFIXES[fragment], "a1", "a2").encode()


def test_a_conflict_gate_refusal_aborts_the_merge_with_its_message(tmp_path):
    work = build_promoted_fragment_repos(tmp_path, *_shape(("a1",), ("old", "b1", "b3")))

    outcome = _gate_merge(work, "theirs")

    assert not outcome.merged
    assert outcome.error.startswith(f"{EXECUTIONS_FRAGMENT} refused: the fragment was {SIDE_WORDS['theirs']}")
    assert not _merge_in_progress(work)


def _other_modify_delete(target_deletes: str) -> tuple[dict, ...]:
    canonical = CANONICAL_OF_FRAGMENT[EXECUTIONS_FRAGMENT]
    base = {canonical: _rows("E-", "old"), FEATURE: "x = 0\n"}
    flow = {canonical: _rows("E-", "old", "a1"), FEATURE: "x = 1\n"}
    return base, {target_deletes: flow[target_deletes]}, {target_deletes: None}


MODIFY_DELETES = [CANONICAL_OF_FRAGMENT[EXECUTIONS_FRAGMENT], FEATURE]


@pytest.mark.parametrize("deleted", MODIFY_DELETES)
def test_another_modify_delete_still_stops_the_integration(tmp_path, deleted):
    work = build_promoted_fragment_repos(tmp_path, *_other_modify_delete(deleted))
    _start_merge(work, "theirs")

    with pytest.raises(ConflictResolutionError, match=r"modify/delete conflict|outside holon-knowledge"):
        resolve_ledger_only_conflicts(str(work))

    assert deleted in _git(work, *UNMERGED)


def test_a_canonical_ledger_modify_delete_is_refused_by_the_target_sync(tmp_path):
    canonical = CANONICAL_OF_FRAGMENT[EXECUTIONS_FRAGMENT]
    work = build_promoted_fragment_repos(tmp_path, *_other_modify_delete(canonical))

    result = _sync(work, _CodeResolverMustNotRun())

    assert result.status == "blocked"
    assert (result.error or "").startswith(f"{canonical} refused: modify/delete")
    assert not _merge_in_progress(work)


def test_a_code_modify_delete_is_handed_to_the_code_resolver_by_the_target_sync(tmp_path):
    work = build_promoted_fragment_repos(tmp_path, *_other_modify_delete(FEATURE))

    result = _sync(work, _CodeResolverMustNotRun())

    assert result.status == "blocked"
    assert FEATURE in result.code_paths
    assert not _merge_in_progress(work)


@pytest.mark.parametrize("deleted", MODIFY_DELETES)
def test_another_modify_delete_still_stops_the_parent_refresh(tmp_path, deleted):
    work = build_promoted_fragment_repos(tmp_path, *_other_modify_delete(deleted))

    error = _refresh_from(work, "theirs")

    assert error is not None and deleted in error and "was aborted" in error
    assert not _merge_in_progress(work)


@pytest.mark.parametrize("deleted", MODIFY_DELETES)
def test_another_modify_delete_still_stops_the_conflict_gate(tmp_path, deleted):
    work = build_promoted_fragment_repos(tmp_path, *_other_modify_delete(deleted))

    outcome = _gate_merge(work, "theirs")

    assert not outcome.merged and deleted in outcome.conflicting_paths
    assert not _merge_in_progress(work)
