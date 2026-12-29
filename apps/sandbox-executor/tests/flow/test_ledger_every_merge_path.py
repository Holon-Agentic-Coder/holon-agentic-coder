from __future__ import annotations

import json
import re
from collections.abc import Callable
from dataclasses import dataclass, replace
from functools import partial
from pathlib import Path

import pytest
from sandbox_executor.entrypoint import conflict_resolver, conflict_resolver_verify, executor
from sandbox_executor.entrypoint.executor import seams, sync_and_reconcile_pre_push
from sandbox_executor.entrypoint.partial_resume import merge_plan_tip
from sandbox_executor.flow.conflict_classes import ConflictClass, classify_merge_conflicts
from sandbox_executor.flow.github.merge import _merge_in_worktree
from sandbox_executor.flow.ledger_reconcile import ConflictResolutionError
from sandbox_executor.flow.stage_conflict_resolution import ConflictKind, resolve_classified_conflicts
from sandbox_executor.flow.stage_conflicts import check_and_resolve_stage_conflicts
from sandbox_executor.flow.stages.codemod_continuation import _check_out_execution_branch, _ExecutionTarget
from sandbox_executor.flow.target_sync import sync_with_target
from sandbox_executor.flow.target_sync_result import SyncBoundary, SyncRequest
from sandbox_executor.git import GitRepository
from sandbox_executor.ledger.index_merge import is_ledger_path, ledger_name_of_path

from scripts.check_ledger_rows_append_only import check_append_only
from tests.executor_fixtures import _workspace_is_mounted  # noqa: F401
from tests.flow.helpers import _git
from tests.flow.test_ledger_merge_paths import (
    A1,
    A2,
    A3,
    B1,
    B2,
    BASE,
    CRLF_BASE,
    DRIVERS,
    SEPARATED,
    Case,
    Merged,
    _CodeResolverMustNotRun,
    _in_progress,
    _is_ordered_subsequence,
    _row,
    _start_merge,
)
from tests.git_global_isolation import isolate_git_global_config
from tests.ledger_conflict_repos import (
    EXECUTIONS_FRAGMENT,
    FLOW_BRANCH,
    LEDGER,
    LedgerStageRepos,
    blob_bytes,
    build_flow_repos,
    build_promoted_fragment_repos,
    commit_on,
    ledger_tip_state,
)
from tests.test_conflict_resolver_entrypoint import Harness

ROLE_MODEL = "claude-haiku-4-5"
EXECUTION_ID = "E-3-z"


def _through_pre_push(work: Path, path: str) -> Merged:
    synced, message = sync_and_reconcile_pre_push(str(work), "main")
    return Merged(data=blob_bytes(work, f"HEAD:{path}")) if synced else Merged(refusal=message)


def _through_plan_tip(work: Path, path: str) -> Merged:
    repo = GitRepository(str(work), runner=seams.run_cmd)
    refusal = merge_plan_tip(
        repo,
        _git(work, "rev-parse", "origin/main"),
        configure_identity=partial(executor._configure_executor_identity, str(work)),
        reconcile=partial(executor._reconcile_conflicted_merge, repo, str(work)),
    )
    return Merged(data=blob_bytes(work, f"HEAD:{path}")) if refusal is None else Merged(refusal=refusal)


def _through_codemod(work: Path, path: str) -> Merged:
    target = _ExecutionTarget(EXECUTION_ID, FLOW_BRANCH, continued=True)
    try:
        _check_out_execution_branch(str(work), target, "main")
    except ValueError as exc:
        return Merged(refusal=str(exc))
    return Merged(data=blob_bytes(work, f"HEAD:{path}"))


def _through_stage_check(work: Path, path: str) -> Merged:
    try:
        outcome = check_and_resolve_stage_conflicts(str(work), "main", "execute", None)
    except ConflictResolutionError as exc:
        return Merged(refusal=str(exc))
    assert outcome["status"] == "resolved", outcome
    return Merged(data=(work / path).read_bytes())


def role_verdict(
    work: Path, paths: list[str], role_env: dict[str, str] | None = None
) -> tuple[dict[str, object], Harness]:
    result_file = work.parent / "role-result.json"
    request = {"paths": paths, "merge_base": _git(work, "merge-base", "HEAD", "MERGE_HEAD"), "tier": ROLE_MODEL}
    result_file.write_text(json.dumps(request), encoding="utf-8")
    agent = Harness(work)
    argv = [str(result_file), "claude-agent", ROLE_MODEL, "--result-file", str(result_file), "--workspace", str(work)]
    with pytest.MonkeyPatch.context() as patched:
        for name, value in (role_env or {}).items():
            patched.setenv(name, value)
        patched.setattr(conflict_resolver_verify, "run_cmd", agent.run_cmd)
        patched.setattr(conflict_resolver, "run_cmd", agent.run_cmd)
        patched.setattr(conflict_resolver, "get_runner", lambda _name: agent)
        patched.setattr(conflict_resolver, "run_turn", agent.run_turn)
        assert conflict_resolver.main(argv) == 0
    return json.loads(result_file.read_text(encoding="utf-8")), agent


def _through_role(work: Path, path: str) -> Merged:
    index_before = _git(work, "ls-files", "-s")
    verdict, agent = role_verdict(work, [path])
    assert agent.prompts == [], "the ledger reached the agent turn"
    assert _git(work, "ls-files", "-s") == index_before
    if verdict["verdict"] != "resolved":
        return Merged(refusal=str(verdict["reason"]))
    return Merged(data=(work / path).read_bytes())


@dataclass(frozen=True)
class Route:
    enter: Callable[[Path, str], Merged]
    prepare: Callable[[Path], object] | None = None
    leaves_merge_to_caller: bool = False


ROUTES: dict[str, Route] = {
    "integration": Route(DRIVERS["integration"], leaves_merge_to_caller=True),
    "mechanical": Route(DRIVERS["mechanical"], leaves_merge_to_caller=True),
    "gate": Route(DRIVERS["gate"]),
    "pre-push": Route(_through_pre_push),
    "plan-tip": Route(_through_plan_tip),
    "codemod": Route(_through_codemod, prepare=lambda work: _git(work, "checkout", "-q", "main")),
    "stage-check": Route(_through_stage_check, prepare=_start_merge, leaves_merge_to_caller=True),
    "role": Route(_through_role, prepare=_start_merge, leaves_merge_to_caller=True),
}
PATHS = {"canonical": LEDGER, "fragment": EXECUTIONS_FRAGMENT}


@dataclass(frozen=True)
class RouteRun:
    work: Path
    tips_before: dict[str, object]
    index_and_file_before: tuple[str, bytes]
    merged: Merged


def index_and_file(work: Path, path: str) -> tuple[str, bytes]:
    return _git(work, "ls-files", "-s"), (work / path).read_bytes()


def run_route(repos: LedgerStageRepos, tmp_path: Path, route_name: str, case: Case) -> RouteRun:
    tmp_path.mkdir(parents=True, exist_ok=True)
    work = repos(tmp_path, case.path, case.base, case.ours, case.theirs)
    route = ROUTES[route_name]
    if route.prepare is not None:
        route.prepare(work)
    tips_before = ledger_tip_state(work, case.path)
    before = index_and_file(work, case.path)
    return RouteRun(work, tips_before, before, route.enter(work, case.path))


def assert_refused_and_nothing_changed(run: RouteRun, route_name: str, case: Case) -> None:
    route = ROUTES[route_name]
    assert run.merged.data is None
    assert f"{case.path} refused" in run.merged.refusal, run.merged.refusal
    if route.leaves_merge_to_caller:
        stages = [blob_bytes(run.work, f":{stage}:{case.path}") for stage in (1, 2, 3)]
        assert stages == [case.base, case.ours, case.theirs]
        if route.prepare is _start_merge:
            assert index_and_file(run.work, case.path) == run.index_and_file_before
        _git(run.work, "merge", "--abort")
    assert not _in_progress(run.work)
    assert _git(run.work, "status", "--porcelain") == ""
    assert ledger_tip_state(run.work, case.path) == run.tips_before


T_LATE, T_EARLY, T_OLD = _row("t-late", "08"), _row("t-early", "04"), _row("t-old", "01")
F_OLD, S_OLD = _row("f-old", "01"), _row("s-old", "01")
B_LATE, T_LATEST = _row("b-late", "09"), _row("t-latest", "10")
CR_BASE = B1[:-1] + b"\r\n" + B2
KEPT: dict[str, tuple[Case, bytes]] = {
    "rows-added-on-both-sides": (Case(BASE, BASE + A1 + A3, BASE + A2), BASE + A1 + A2 + A3),
    "line-separator-inside-a-row": (Case(BASE, BASE + SEPARATED, BASE + A2), BASE + SEPARATED + A2),
    "complete-last-row-without-final-newline": (Case(BASE, BASE + A1, BASE + A2[:-1]), BASE + A1 + A2),
    "same-row-added-by-both-sides": (Case(BASE, BASE + A1 + A2, BASE + A1 + A3), BASE + A1 + A2 + A3),
    "theirs-rows-out-of-created-at-order": (
        Case(BASE, BASE + A2, BASE + T_LATE + T_EARLY),
        BASE + A2 + T_LATE + T_EARLY,
    ),
    "theirs-row-older-than-the-base-tail": (Case(BASE, BASE + A2, BASE + T_OLD), BASE + T_OLD + A2),
    "theirs-row-ahead-of-a-base-row-as-old-as-the-tail": (
        Case(BASE + T_OLD, BASE + T_OLD + S_OLD, BASE + F_OLD + T_OLD + T_LATEST),
        BASE + F_OLD + T_OLD + S_OLD + T_LATEST,
    ),
    "theirs-row-ahead-of-a-base-row-older-than-the-row-above-it": (
        Case(B_LATE + A2, B_LATE + A2 + A3, B_LATE + A1 + A2 + T_LATEST),
        B_LATE + A1 + A2 + A3 + T_LATEST,
    ),
    "merge-base-row-ending-in-cr": (Case(CR_BASE, CR_BASE + A1, CR_BASE + A2), CR_BASE + A1 + A2),
}


@pytest.mark.parametrize("path", PATHS.values(), ids=PATHS)
@pytest.mark.parametrize("route", ROUTES)
@pytest.mark.parametrize("name", KEPT)
def test_every_route_keeps_each_row_once_and_in_order(ledger_stage_repos, tmp_path, name, route, path):
    case, expected = KEPT[name]

    run = run_route(ledger_stage_repos, tmp_path, route, replace(case, path=path))

    assert run.merged.data == expected, run.merged.refusal


UNDECODABLE = b'{"execution_id":"E-raw","created_at":"2026-11-05T00:00:00Z","note":"\xff\xfe"}\n'
CR_ENDED = A1[:-1] + b"\r\n"
BROKEN = b"not json\n"
UNSORTED_BASE = B2 + B1
REFUSED: dict[str, Case] = {
    "crlf-ours": Case(BASE, CRLF_BASE + A1, BASE + A2),
    "crlf-theirs": Case(BASE, BASE + A1, CRLF_BASE + A2),
    "added-row-ends-in-cr-ours": Case(BASE, BASE + CR_ENDED, BASE + A2),
    "added-row-ends-in-cr-theirs": Case(BASE, BASE + A2, BASE + CR_ENDED),
    "blank-ours": Case(BASE, BASE + b"\n" + A1, BASE + A2),
    "blank-theirs": Case(BASE, BASE + A1, BASE + b"  \n" + A2),
    "broken-row-in-base": Case(B1 + BROKEN, B1 + BROKEN + A1, B1 + BROKEN + A2),
    "broken-row-ours": Case(BASE, BASE + b"{broken\n", BASE + A2),
    "broken-row-theirs": Case(BASE, BASE + A1, BASE + b"[1, 2]\n"),
    "half-written-last-row-ours": Case(BASE, BASE + A1[: len(A1) // 2], BASE + A2),
    "half-written-last-row-theirs": Case(BASE, BASE + A1, BASE + A2[: len(A2) // 2]),
    "undecodable-ours": Case(BASE, BASE + UNDECODABLE, BASE + A2),
    "undecodable-theirs": Case(BASE, BASE + A1, BASE + UNDECODABLE),
    "base-row-changed": Case(BASE, B1 + _row("b2", "02", "changed") + A1, BASE + A2),
    "base-row-removed-ours": Case(BASE, B1 + A1, BASE + A2),
    "base-row-removed-theirs": Case(BASE, BASE + A1, B1 + A2),
    "base-rows-moved": Case(BASE, B2 + B1 + A1, BASE + A2),
    "base-rows-sorted-ours": Case(UNSORTED_BASE, BASE + A1, UNSORTED_BASE + A2),
    "base-rows-sorted-theirs": Case(UNSORTED_BASE, UNSORTED_BASE + A1, BASE + A2),
    "shared-rows-added-in-a-different-order": Case(BASE, BASE + A1 + A2, BASE + A2 + A1),
}


@pytest.mark.parametrize("path", PATHS.values(), ids=PATHS)
@pytest.mark.parametrize("route", ROUTES)
@pytest.mark.parametrize("name", REFUSED)
def test_every_route_refuses_naming_the_file_and_changes_nothing(ledger_stage_repos, tmp_path, name, route, path):
    case = replace(REFUSED[name], path=path)

    run = run_route(ledger_stage_repos, tmp_path, route, case)

    assert_refused_and_nothing_changed(run, route, case)


@pytest.mark.parametrize("route", ROUTES)
def test_a_rewritten_row_is_never_kept_twice(ledger_stage_repos, tmp_path, route):
    case = replace(REFUSED["base-row-changed"], path=LEDGER)

    run = run_route(ledger_stage_repos, tmp_path, route, case)

    assert run.merged.data is None
    if ROUTES[route].leaves_merge_to_caller:
        _git(run.work, "merge", "--abort")
    for kept in ((run.work / LEDGER).read_bytes(), blob_bytes(run.work, f"HEAD:{LEDGER}")):
        execution_ids = [json.loads(row)["execution_id"] for row in kept.split(b"\n") if row]
        assert len(execution_ids) == len(set(execution_ids))


def test_the_integration_merge_aborts_on_a_refused_canonical_ledger(ledger_stage_repos, tmp_path):
    case = replace(REFUSED["half-written-last-row-theirs"], path=LEDGER)
    work = ledger_stage_repos(tmp_path, case.path, case.base, case.ours, case.theirs)
    head = _git(work, "rev-parse", "HEAD")

    reason, conflicts = _merge_in_worktree(str(work), "origin/main", "integration merge")

    assert conflicts == (LEDGER,)
    assert f"{LEDGER} refused" in (reason or "")
    assert not _in_progress(work)
    assert _git(work, "rev-parse", "HEAD") == head


@pytest.mark.parametrize("path", PATHS.values(), ids=PATHS)
@pytest.mark.parametrize("name", ["undecodable-ours", "undecodable-theirs"])
def test_an_undecodable_ledger_blocks_the_target_sync_before_the_code_resolver(
    ledger_stage_repos, tmp_path, name, path
):
    case = replace(REFUSED[name], path=path)
    work = ledger_stage_repos(tmp_path, case.path, case.base, case.ours, case.theirs)
    resolver = _CodeResolverMustNotRun()
    request = SyncRequest(
        str(work), FLOW_BRANCH, "main", "execute", SyncBoundary.STAGE_START, str(work / LEDGER), EXECUTION_ID
    )

    result = sync_with_target(replace(request, code_resolver=resolver))

    assert result.status == "blocked"
    assert f"{path} refused" in (result.error or "")
    assert resolver.calls == []
    assert not _in_progress(work)


LEDGER_NAMES_BY_PATH = {
    "holon-knowledge/ledger/executions.jsonl": "executions.jsonl",
    "holon-knowledge/ledger/pending/plans/I-1-x.jsonl": "plans.jsonl",
    "holon-knowledge/ledger/pending/intents/2026/I-1-x.jsonl": "intents.jsonl",
    "holon-knowledge/ledger/pending/unsorted.jsonl": "unsorted.jsonl",
}
NOT_LEDGER_PATHS = [
    "holon-knowledge/ledger/executions.json",
    "holon-knowledge/ledger/archive/executions.jsonl",
    "holon-knowledge/ledger/pending/plans/../../../../src/rows.jsonl",
    "holon-knowledge/ledger/../kb/rows.jsonl",
    "holon-knowledge/ledger-notes/executions.jsonl",
    "holon-knowledge/kb/executions.jsonl",
    "fixtures/holon-knowledge/ledger/executions.jsonl",
    "/holon-knowledge/ledger/executions.jsonl",
    "src/table.py",
]


@pytest.mark.parametrize("path", LEDGER_NAMES_BY_PATH)
def test_a_ledger_is_a_ledger_by_its_path_and_takes_the_name_of_its_ledger(path):
    assert is_ledger_path(path)
    assert ledger_name_of_path(path) == LEDGER_NAMES_BY_PATH[path]


@pytest.mark.parametrize("path", NOT_LEDGER_PATHS)
def test_a_path_outside_the_ledger_allow_list_is_not_a_ledger(path):
    assert not is_ledger_path(path)


def test_an_undecodable_source_file_is_still_a_code_conflict(ledger_stage_repos, tmp_path):
    source = "src/table.py"
    work = ledger_stage_repos(tmp_path, source, b"x = 1\n", b"x = '\xff'\n", b"x = 3\n")
    _start_merge(work)

    assert classify_merge_conflicts(str(work), [source]) == [(source, ConflictClass.CODE)]


MARKED_TAILS = {"utf-8": A2, "not-utf-8": UNDECODABLE}


@pytest.mark.parametrize("path", PATHS.values(), ids=PATHS)
@pytest.mark.parametrize("theirs_tail", MARKED_TAILS.values(), ids=MARKED_TAILS)
def test_a_ledger_with_conflict_markers_and_no_index_stages_stops_the_stage_check(tmp_path, theirs_tail, path):
    work = build_flow_repos(tmp_path, {path: BASE})[1]
    marked = BASE + b"<<<<<<< HEAD\n" + A1 + b"=======\n" + theirs_tail + b">>>>>>> origin/main\n"
    (work / path).write_bytes(marked)
    index_before = _git(work, "ls-files", "-s")
    probe_log: list[str] = []

    with pytest.raises(ConflictResolutionError, match=re.escape(f"{path} refused")):
        check_and_resolve_stage_conflicts(str(work), "main", "execute", None, log=probe_log.append)

    assert (work / path).read_bytes() == marked
    assert _git(work, "ls-files", "-s") == index_before
    assert "status=unresolved" in probe_log[-1]


@pytest.mark.parametrize("path", PATHS.values(), ids=PATHS)
def test_a_marked_ledger_only_the_upstream_probe_reported_stops_the_stage_check(tmp_path, path):
    work = build_flow_repos(tmp_path, {path: BASE})[1]
    marked = BASE + b"<<<<<<< HEAD\n" + A1 + b"=======\n" + UNDECODABLE + b">>>>>>> origin/main\n"
    (work / path).write_bytes(marked)
    index_before = _git(work, "ls-files", "-s")

    with pytest.raises(ConflictResolutionError, match=re.escape(f"{path} refused")):
        resolve_classified_conflicts(str(work), [(path, ConflictKind.LEDGER)])

    assert (work / path).read_bytes() == marked
    assert _git(work, "ls-files", "-s") == index_before


def test_an_unmarked_ledger_only_the_upstream_probe_reported_keeps_its_bytes(tmp_path):
    work = build_flow_repos(tmp_path, {EXECUTIONS_FRAGMENT: BASE})[1]

    resolved, unresolved = resolve_classified_conflicts(str(work), [(EXECUTIONS_FRAGMENT, ConflictKind.LEDGER)])

    assert (resolved, unresolved) == ([EXECUTIONS_FRAGMENT], [])
    assert (work / EXECUTIONS_FRAGMENT).read_bytes() == BASE
    assert _git(work, "status", "--porcelain") == ""


@pytest.mark.parametrize("path", PATHS.values(), ids=PATHS)
def test_a_pre_push_sync_keeps_both_sides_in_order_and_passes_the_append_only_check(ledger_stage_repos, tmp_path, path):
    case = Case(BASE, BASE + A1 + A3, BASE + A2, path)

    run = run_route(ledger_stage_repos, tmp_path, "pre-push", case)

    assert run.merged.data is not None, run.merged.refusal
    merged_rows = run.merged.data.splitlines()
    assert _is_ordered_subsequence(case.theirs.splitlines(), merged_rows)
    assert _is_ordered_subsequence(case.ours.splitlines(), merged_rows)
    assert check_append_only(run.work, "origin/main", "HEAD")[0] == []
    assert check_append_only(run.work, f"origin/{FLOW_BRANCH}", "HEAD")[0] == []


def _rows_moved_or_changed_since(work: Path, base: str) -> list[str]:
    # why: a canonical ledger whose target rows are out of created_at order stays so, since no merge may move them
    return [problem for problem in check_append_only(work, base, "HEAD")[0] if "created_at order" not in problem]


UNSORTED_TARGET_ROWS = {"out-of-created-at-order": T_LATE + T_EARLY, "older-than-the-base-tail": T_OLD}
COMMITTING_ROUTES = ("pre-push", "plan-tip", "codemod")


@pytest.mark.parametrize("path", PATHS.values(), ids=PATHS)
@pytest.mark.parametrize("route_name", COMMITTING_ROUTES)
@pytest.mark.parametrize("target_rows", UNSORTED_TARGET_ROWS.values(), ids=UNSORTED_TARGET_ROWS)
def test_a_merge_never_moves_unsorted_target_rows_and_the_next_merge_is_not_refused(
    ledger_stage_repos, tmp_path, target_rows, route_name, path
):
    case = Case(BASE, BASE + A1 + A3, BASE + target_rows, path)
    run = run_route(ledger_stage_repos, tmp_path, route_name, case)
    assert run.merged.data is not None, run.merged.refusal
    target_then = case.theirs + A2
    commit_on(run.work, "main", {path: target_then}, "target appends a row")
    _git(run.work, "fetch", "-q", "origin")
    route = ROUTES[route_name]
    if route.prepare is not None:
        route.prepare(run.work)

    merged_again = route.enter(run.work, path)

    assert merged_again.data is not None, merged_again.refusal
    for merged, target in ((run.merged.data, case.theirs), (merged_again.data, target_then)):
        assert _is_ordered_subsequence(target.splitlines(), merged.splitlines())
        assert _is_ordered_subsequence(case.ours.splitlines(), merged.splitlines())
    assert _rows_moved_or_changed_since(run.work, "origin/main") == []
    assert _rows_moved_or_changed_since(run.work, f"origin/{FLOW_BRANCH}") == []


SECOND_FLOW = "I-1-x/P-2-y/E-4-w/_"
ROWS_OF_TWO_FLOWS = {
    "older-than-the-shared-tail": (BASE, F_OLD, T_OLD, S_OLD),
    "under-a-base-row-newer-than-all-of-them": (B_LATE, A1, A2, A3),
}


@pytest.mark.parametrize("path", PATHS.values(), ids=PATHS)
@pytest.mark.parametrize("rows", ROWS_OF_TWO_FLOWS.values(), ids=ROWS_OF_TWO_FLOWS)
def test_a_ledger_one_flow_merged_and_landed_is_merged_by_the_pre_push_sync_of_the_next_flow(
    ledger_stage_repos, tmp_path, rows, path
):
    base, first_flow_row, target_row, second_flow_row = rows
    first = run_route(
        ledger_stage_repos, tmp_path, "pre-push", Case(base, base + first_flow_row, base + target_row, path)
    )
    landed = base + first_flow_row + target_row
    assert first.merged.data == landed, first.merged.refusal
    work = first.work
    _git(work, "checkout", "-q", "-b", SECOND_FLOW, "origin/main")
    commit_on(work, SECOND_FLOW, {path: base + target_row + second_flow_row}, "the second flow appends a row")
    _git(work, "push", "-q", "origin", f"{FLOW_BRANCH}:refs/heads/main")
    commit_on(work, "main", {path: landed + T_LATEST}, "the target appends a row")
    _git(work, "fetch", "-q", "origin")

    second = _through_pre_push(work, path)

    assert second.data == landed + second_flow_row + T_LATEST, second.refusal
    assert _rows_moved_or_changed_since(work, "origin/main") == []
    assert _rows_moved_or_changed_since(work, f"origin/{SECOND_FLOW}") == []


def test_a_pre_push_sync_merges_in_its_own_repository_when_git_dir_names_another(
    ledger_stage_repos, tmp_path, monkeypatch
):
    work = ledger_stage_repos(tmp_path, LEDGER, BASE, BASE + A1, BASE + A2)
    elsewhere = tmp_path / "elsewhere.git"
    _git(tmp_path, "init", "-q", "--bare", str(elsewhere))
    monkeypatch.setenv("GIT_DIR", str(elsewhere))

    synced, message = sync_and_reconcile_pre_push(str(work), "main")

    monkeypatch.delenv("GIT_DIR")
    assert synced, message
    assert blob_bytes(work, f"HEAD:{LEDGER}") == BASE + A1 + A2
    assert _git(elsewhere, "count-objects").startswith("0 objects")


def test_a_pre_push_sync_of_a_trusted_work_tree_writes_no_git_config(ledger_stage_repos, tmp_path, monkeypatch):
    work = ledger_stage_repos(tmp_path, LEDGER, BASE, BASE + A1, BASE + A2)
    configs = [work / ".git" / "config", isolate_git_global_config(monkeypatch, tmp_path / "git-global")]
    executor._configure_executor_identity(str(work))
    monkeypatch.setattr(seams, "_FALLBACK_SAFE_DIRECTORIES", {str(work.resolve())})
    before = [config.read_bytes() for config in configs]

    synced, message = sync_and_reconcile_pre_push(str(work), "main")

    assert synced, message
    assert blob_bytes(work, f"HEAD:{LEDGER}") == BASE + A1 + A2
    assert [config.read_bytes() for config in configs] == before


EXECUTOR_ROUTES = ("pre-push", "plan-tip")


@pytest.mark.parametrize("route", EXECUTOR_ROUTES)
def test_a_fragment_deleted_on_the_target_is_refused_on_the_executor_routes(tmp_path, route):
    promoted = B1 + B2 + A2
    work = build_promoted_fragment_repos(
        tmp_path,
        {EXECUTIONS_FRAGMENT: BASE, LEDGER: B1},
        {EXECUTIONS_FRAGMENT: BASE + A1},
        {EXECUTIONS_FRAGMENT: None, LEDGER: promoted},
    )
    tips = {ref: _git(work, "rev-parse", ref) for ref in ("HEAD", FLOW_BRANCH, "origin/main")}

    merged = ROUTES[route].enter(work, EXECUTIONS_FRAGMENT)

    assert merged.data is None
    assert f"{EXECUTIONS_FRAGMENT} refused" in merged.refusal, merged.refusal
    assert not _in_progress(work)
    assert {ref: _git(work, "rev-parse", ref) for ref in tips} == tips
    assert blob_bytes(work, f"HEAD:{EXECUTIONS_FRAGMENT}") == BASE + A1


def test_the_role_merges_a_ledger_of_a_work_tree_another_user_owns_and_writes_no_git_config(
    ledger_stage_repos, tmp_path, monkeypatch
):
    work = ledger_stage_repos(tmp_path, LEDGER, BASE, BASE + A1, BASE + A2)
    _start_merge(work)
    configs = [work / ".git" / "config", isolate_git_global_config(monkeypatch, tmp_path / "git-global")]
    before = [config.read_bytes() for config in configs]
    index_before = _git(work, "ls-files", "-s")

    verdict, agent = role_verdict(work, [LEDGER], {"GIT_TEST_ASSUME_DIFFERENT_OWNER": "1"})

    assert verdict["verdict"] == "resolved", verdict
    assert agent.prompts == []
    assert (work / LEDGER).read_bytes() == BASE + A1 + A2
    assert _git(work, "ls-files", "-s") == index_before
    assert [config.read_bytes() for config in configs] == before


def test_a_refused_ledger_next_to_a_code_conflict_ends_the_role_before_any_agent_turn(tmp_path):
    source = "src/table.py"
    work = build_promoted_fragment_repos(
        tmp_path,
        {LEDGER: BASE, source: b"x = 1\n"},
        {LEDGER: BASE + A1 + b'{"execution_id":', source: b"x = 2\n"},
        {LEDGER: BASE + A2, source: b"x = 3\n"},
    )
    _start_merge(work)
    before = (_git(work, "ls-files", "-s"), (work / LEDGER).read_bytes(), (work / source).read_bytes())

    verdict, agent = role_verdict(work, [source, LEDGER])

    assert verdict["verdict"] == "cannot_decide"
    assert f"{LEDGER} refused" in str(verdict["reason"])
    assert agent.prompts == [] and agent.uv_calls() == []
    assert (_git(work, "ls-files", "-s"), (work / LEDGER).read_bytes(), (work / source).read_bytes()) == before
