from __future__ import annotations

import re
import subprocess
from pathlib import Path

import pytest
from sandbox_executor.flow.ledger_interleave import resolve_ledger_only_conflicts
from sandbox_executor.ledger.promoted_fragment import (
    PromotedFragmentRefusal,
    git_blob_bytes,
    resolve_promoted_fragment,
)

from tests.flow.helpers import _git
from tests.ledger_conflict_repos import (
    FLOW_BRANCH,
    PromotedFragment,
    PromotedFragmentRepos,
    _row,
    build_flow_repos,
    build_promoted_fragment_repos,
    commit_on,
)

EXECUTIONS = "holon-knowledge/ledger/pending/executions/I-1.jsonl"
PLANS = "holon-knowledge/ledger/pending/plans/I-1.jsonl"
MERGED_IN = "the side merged in"
MERGED_INTO = "the side merged into"


UNMERGED = ("diff", "--name-only", "--diff-filter=U")
BASE_INSTANT, APPENDED_INSTANT = "2026-11-01T00:00:00Z", "2026-11-05T00:00:00Z"
B1, B2, B3, PLAN_B1, PLAN_B2, PLAN_B3 = (
    _row(execution_id, BASE_INSTANT).encode() for execution_id in ("E-b1", "E-b2", "E-b3", "P-b1", "P-b2", "P-b3")
)
N1, N2, PLAN_N1, PLAN_N2 = (
    _row(execution_id, APPENDED_INSTANT).encode() for execution_id in ("E-n1", "E-n2", "P-n1", "P-n2")
)
BASE = (B1, B2, B3)


def _merge(repos: PromotedFragmentRepos, deleted_on: str = MERGED_IN) -> Path:
    work = repos.work
    if deleted_on == MERGED_INTO:
        _git(work, "checkout", "-q", "main")
    source = "main" if deleted_on == MERGED_IN else FLOW_BRANCH
    merge = subprocess.run(["git", "merge", "--no-ff", "--no-edit", source], cwd=work, capture_output=True)
    assert merge.returncode == 1, merge.stdout
    return work


@pytest.mark.parametrize("deleted_on", [MERGED_IN, MERGED_INTO])
def test_two_promoted_fragments_keep_only_the_two_appended_rows(tmp_path, deleted_on):
    plan_rows, appended_plan_rows = (PLAN_B1, PLAN_B2, PLAN_B3), (PLAN_N1, PLAN_N2)
    fragments = [
        PromotedFragment(EXECUTIONS, BASE, (*BASE, N1, N2)),
        PromotedFragment(PLANS, plan_rows, (*plan_rows, *appended_plan_rows)),
    ]
    repos = build_promoted_fragment_repos(tmp_path, fragments)
    work = _merge(repos, deleted_on)

    assert resolve_ledger_only_conflicts(str(work)) is True

    assert (work / EXECUTIONS).read_bytes() == N1 + N2
    assert (work / PLANS).read_bytes() == b"".join(appended_plan_rows)
    assert git_blob_bytes(str(work), f":0:{EXECUTIONS}") == N1 + N2
    for fragment in fragments:
        promoted = git_blob_bytes(str(work), f"{repos.main_sha}:{fragment.canonical_path}")
        assert (work / fragment.canonical_path).read_bytes() == promoted
        assert git_blob_bytes(str(work), f":0:{fragment.canonical_path}") == promoted
    assert _git(work, *UNMERGED) == ""


def test_one_appended_row_is_the_only_row_the_fragment_keeps(tmp_path):
    work = _merge(build_promoted_fragment_repos(tmp_path, [PromotedFragment(EXECUTIONS, BASE, (*BASE, N1))]))

    assert resolve_promoted_fragment(str(work), EXECUTIONS) is True

    assert (work / EXECUTIONS).read_bytes() == N1
    assert _git(work, *UNMERGED) == ""


def test_a_fragment_whose_rows_are_all_canonical_is_removed(tmp_path):
    work = _merge(
        build_promoted_fragment_repos(tmp_path, [PromotedFragment(EXECUTIONS, BASE, (*BASE, N1), (*BASE, N1))])
    )

    assert resolve_promoted_fragment(str(work), EXECUTIONS) is True

    assert not (work / EXECUTIONS).exists()
    assert _git(work, "ls-files", "--", EXECUTIONS) == ""
    assert _git(work, *UNMERGED) == ""


def test_a_row_sharing_an_execution_id_with_different_content_is_kept(tmp_path):
    same_id = _row("E-b1", "2026-11-09T00:00:00Z").encode()
    work = _merge(build_promoted_fragment_repos(tmp_path, [PromotedFragment(EXECUTIONS, BASE, (*BASE, same_id))]))

    assert resolve_promoted_fragment(str(work), EXECUTIONS) is True

    assert (work / EXECUTIONS).read_bytes() == same_id


def test_a_crlf_row_and_a_raw_line_separator_row_are_kept_byte_for_byte(tmp_path):
    crlf = b'{"execution_id":"E-crlf"}\r\n'
    separated = b'{"execution_id":"E-\xe2\x80\xa8-sep"}\n'
    work = _merge(
        build_promoted_fragment_repos(tmp_path, [PromotedFragment(EXECUTIONS, BASE, (*BASE, crlf, separated))])
    )

    assert resolve_promoted_fragment(str(work), EXECUTIONS) is True

    kept = (work / EXECUTIONS).read_bytes()
    assert kept == crlf + separated
    assert kept.count(b"\n") == 2


N1_OFFSET = _row("E-n1", "2026-11-05T00:00:00+00:00").encode()
B2_CHANGED = _row("E-b2", "2026-11-02T00:00:00Z").encode()
REFUSALS = {
    "base-row-changed": (
        (B1, B2_CHANGED, B3, N1),
        BASE,
        "removed, rewrote or reordered a row of the merge base: merge base row 2: " + B2.decode().strip(),
    ),
    "base-row-removed": ((B1, B3, N1), BASE, "removed, rewrote or reordered a row of the merge base: merge base row 2"),
    "base-rows-reordered": ((B1, B3, B2, N1), BASE, "removed, rewrote or reordered a row of the merge base"),
    "base-row-not-canonical": ((*BASE, N1), (B1, B3), "merge base row is not in the canonical ledger: row 2"),
    "base-row-canonical-twice": ((*BASE, N1), (B1, B2, B2, B3), "in the canonical ledger more than once: row 2"),
    "added-row-canonical-twice": ((*BASE, N1), (*BASE, N1, N1), "in the canonical ledger more than once: row 4"),
    "added-row-equal-only-after-normalisation": (
        (*BASE, N1_OFFSET),
        (*BASE, N1),
        "equals a canonical row only after normalisation: row 4: " + N1_OFFSET.decode().strip(),
    ),
    "blank-line": ((*BASE, b"\n", N1), BASE, "line 4 cannot be parsed"),
    "broken-json-line": ((*BASE, b'{"execution_id": "E-broken"\n'), BASE, 'line 4 cannot be parsed: {"execution_id"'),
}


@pytest.mark.parametrize(("flow_rows", "promoted_rows", "reason"), REFUSALS.values(), ids=REFUSALS.keys())
def test_a_doubtful_promoted_fragment_refuses_naming_the_file_the_row_and_the_side(
    tmp_path, flow_rows, promoted_rows, reason
):
    work = _merge(
        build_promoted_fragment_repos(tmp_path, [PromotedFragment(EXECUTIONS, BASE, flow_rows, promoted_rows)])
    )

    with pytest.raises(PromotedFragmentRefusal) as refusal:
        resolve_ledger_only_conflicts(str(work))

    assert str(refusal.value).startswith(f"{EXECUTIONS} refused (deleted on {MERGED_IN}): ")
    assert reason in str(refusal.value)
    assert _git(work, *UNMERGED) == EXECUTIONS
    assert _git(work, "rev-parse", "-q", "--verify", "MERGE_HEAD")


def test_a_refusal_names_the_side_merged_into_when_that_side_deleted_the_fragment(tmp_path):
    flow_rows = (B1, B3, N1)
    work = _merge(
        build_promoted_fragment_repos(tmp_path, [PromotedFragment(EXECUTIONS, BASE, flow_rows, BASE)]), MERGED_INTO
    )

    with pytest.raises(PromotedFragmentRefusal, match=re.escape(f"{EXECUTIONS} refused (deleted on {MERGED_INTO})")):
        resolve_promoted_fragment(str(work), EXECUTIONS)

    assert _git(work, *UNMERGED) == EXECUTIONS


def test_an_unreadable_canonical_ledger_on_the_deleting_side_refuses(tmp_path):
    fragment = PromotedFragment(EXECUTIONS, BASE, (*BASE, N1))
    repos = build_promoted_fragment_repos(tmp_path, [fragment])
    commit_on(repos.work, "main", {fragment.canonical_path: None}, "drop the canonical ledger")
    work = _merge(repos, MERGED_IN)

    with pytest.raises(PromotedFragmentRefusal) as refusal:
        resolve_promoted_fragment(str(work), EXECUTIONS)

    assert f"the canonical ledger {fragment.canonical_path} at MERGE_HEAD cannot be read" in str(refusal.value)
    assert _git(work, *UNMERGED) == EXECUTIONS


def test_a_conflict_with_both_sides_present_is_not_a_promoted_fragment(tmp_path):
    _origin, work = build_flow_repos(tmp_path, {EXECUTIONS: b"".join(BASE)})
    commit_on(work, FLOW_BRANCH, {EXECUTIONS: b"".join((*BASE, N1))}, "flow appends")
    commit_on(work, "main", {EXECUTIONS: b"".join((*BASE, N2))}, "main appends")
    _git(work, "fetch", "-q", "origin")
    merge = subprocess.run(["git", "merge", "--no-edit", "origin/main"], cwd=work, capture_output=True)
    assert merge.returncode == 1

    assert resolve_promoted_fragment(str(work), EXECUTIONS) is False
    assert _git(work, *UNMERGED) == EXECUTIONS
