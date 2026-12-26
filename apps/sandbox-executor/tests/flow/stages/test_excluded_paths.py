from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from sandbox_executor.excluded_paths import (
    entry_overlaps_excluded,
    excluded_file_refusals,
    file_system_folds_case,
    normalise_excluded_path,
)
from sandbox_executor.flow import FlowContext, StageStatus
from sandbox_executor.flow.stages import plan_scope_guard, touch_set_guard
from sandbox_executor.flow.stages.plan import PlanStage
from sandbox_executor.flow.stages.touch_set_guard import _TOUCH_SET_WIDENING_EXCLUDED, touch_set_violation_result
from sandbox_executor.touch_set import TouchSet

from tests.flow.stages.test_child_exclusions import CHILD, PLAN_BRANCH, _descendant_of, _plan_listing

EXCLUDED = "lib/x.py"
SIBLING = "lib/a.py"
SCOPE_FILE = "src/app.py"
EXEC_BRANCH = f"{PLAN_BRANCH.removesuffix('/_')}/E-6-a-m/_"
ENGINE_EXPANSION = {"path": "lib/", "reason": "execution changed the file", "stage": "execute"}
DEPTHS = [0, 1, 2]
DEPTH_IDS = ["root", "child", "grandchild"]
SPELLINGS = ["./lib/x.py", "lib/sub/../x.py", "lib/x.py:12", "lib/x.py:12:3", "lib//x.py"]
OVERLAPPING_ENTRIES = ["lib/", "lib/*.py", "**", "lib/**", "lib/**/*.py", EXCLUDED]


def _intent_at(depth: int, *, scope: list[str] | None = None, **lists: Any) -> dict[str, Any]:
    root = {"slug": "parent", "scope": scope or [SCOPE_FILE, SIBLING], "reserved": [EXCLUDED], **lists}
    return _descendant_of(root, depth) if depth else root


def _stage_3_result(monkeypatch: pytest.MonkeyPatch, intent_data: dict[str, Any], touch_set: list[str], changed):
    monkeypatch.setattr(touch_set_guard, "_resolve_effective_touch_set", lambda *_a, **_k: TouchSet.from_row(touch_set))
    monkeypatch.setattr(touch_set_guard, "_append_superseding_execution_row", lambda *_args, **_kwargs: None)
    context = FlowContext(
        token_reduce=False, intent_data=intent_data, plan_branch=PLAN_BRANCH, execution_branch=EXEC_BRANCH
    )
    base_payload = {"execution_branch": EXEC_BRANCH, "status": "success"}
    return touch_set_violation_result(context, "2026-12-25T00:00:00Z", {"execution_id": "E-6"}, changed, base_payload)


@pytest.mark.parametrize("spelling", SPELLINGS)
def test_every_spelling_resolves_to_the_real_path(spelling: str):
    assert normalise_excluded_path(spelling) == EXCLUDED


def test_a_case_difference_resolves_only_when_the_file_system_folds_case():
    assert normalise_excluded_path("LIB/X.py", fold_case=True) == EXCLUDED
    assert normalise_excluded_path("LIB/X.py", fold_case=False) != EXCLUDED


@pytest.mark.parametrize("climbing", ["../outside.py", "lib/../../outside.py", ".."])
def test_a_path_that_climbs_above_the_root_matches_nothing(climbing: str):
    assert normalise_excluded_path(climbing) == ""
    assert excluded_file_refusals({"out_of_scope": [climbing, "**"]}, ["outside.py"], fold_case=False) == {
        "outside.py": "outside.py matched the intent's out_of_scope list; excluded by the intent"
    }
    assert excluded_file_refusals({"out_of_scope": [climbing]}, ["outside.py", climbing], fold_case=False) == {}


def test_a_directory_entry_keeps_its_slash_and_a_root_directory_covers_everything():
    assert normalise_excluded_path("./lib/sub/../") == "lib/"
    assert normalise_excluded_path("lib/../") == "**"


@pytest.mark.parametrize("depth", DEPTHS, ids=DEPTH_IDS)
@pytest.mark.parametrize("spelling", SPELLINGS)
def test_each_excluded_entry_spelling_refuses_the_changed_file(depth: int, spelling: str):
    intent_data = _intent_at(depth, out_of_scope=[spelling])

    assert set(excluded_file_refusals(intent_data, [EXCLUDED], fold_case=False)) == {EXCLUDED}
    assert set(excluded_file_refusals(_intent_at(depth), [spelling], fold_case=False)) == {spelling}


@pytest.mark.parametrize("depth", DEPTHS, ids=DEPTH_IDS)
def test_a_case_spelling_is_refused_only_on_a_case_folding_file_system(depth: int):
    intent_data = _intent_at(depth, out_of_scope=["LIB/X.py"])

    assert set(excluded_file_refusals(intent_data, [EXCLUDED], fold_case=True)) == {EXCLUDED}
    assert excluded_file_refusals(intent_data, ["lib/b.py"], fold_case=True) == {}
    assert excluded_file_refusals({"out_of_scope": ["LIB/X.py"]}, [EXCLUDED], fold_case=False) == {}


@pytest.mark.parametrize("entry", OVERLAPPING_ENTRIES)
def test_a_touch_set_entry_that_covers_the_excluded_file_overlaps_it(entry: str):
    assert entry_overlaps_excluded(entry, EXCLUDED)


@pytest.mark.parametrize(
    ("entry", "excluded"),
    [("lib/", "lib/sub/"), ("lib/*.py", "lib/"), ("src/**/*.py", "src/gen/*.py"), ("lib/x.py", "lib/*.py")],
)
def test_an_entry_overlaps_an_excluded_directory_or_glob(entry: str, excluded: str):
    assert entry_overlaps_excluded(entry, excluded)


@pytest.mark.parametrize(("entry", "excluded"), [(SIBLING, EXCLUDED), ("src/", "lib/*.py"), ("lib/a*.py", EXCLUDED)])
def test_disjoint_entries_do_not_overlap(entry: str, excluded: str):
    assert not entry_overlaps_excluded(entry, excluded)


@pytest.mark.parametrize("depth", DEPTHS, ids=DEPTH_IDS)
@pytest.mark.parametrize("entry", OVERLAPPING_ENTRIES)
def test_stage_2_refuses_an_overlapping_touch_set_entry(depth: int, entry: str, tmp_path: Path):
    intent_data = {**_intent_at(depth), "scope_expansion": [dict(ENGINE_EXPANSION)]}
    plan_content = _plan_listing(SCOPE_FILE, entry)
    out_of_scope = plan_scope_guard._out_of_scope_touch_set_paths(intent_data, plan_content)
    stage = PlanStage(
        context=FlowContext(token_reduce=False, intent_data=intent_data),
        start_time="2026-12-25T00:00:00Z",
        intent_prefix=CHILD,
        repo_dir=str(tmp_path),
        plan_branch=PLAN_BRANCH,
        plan_content=plan_content,
    )

    refused = stage.widen_or_refuse(out_of_scope)

    assert entry in out_of_scope
    assert refused is not None and refused.status == StageStatus.FAILED
    assert "the intent excludes" in str(refused.error)
    assert intent_data["scope_expansion"] == [ENGINE_EXPANSION]
    assert stage.scope_widening == []


@pytest.mark.parametrize("depth", DEPTHS, ids=DEPTH_IDS)
@pytest.mark.parametrize("touch_set", [["lib/"], ["lib/*.py"], ["**"]])
def test_stage_3_refuses_an_excluded_file_a_touch_set_entry_covers(
    monkeypatch: pytest.MonkeyPatch, depth: int, touch_set: list[str]
):
    intent_data = _intent_at(depth)

    result = _stage_3_result(monkeypatch, intent_data, touch_set, [SIBLING, EXCLUDED])

    assert result is not None and result.status == StageStatus.FAILED
    assert result.payload[_TOUCH_SET_WIDENING_EXCLUDED] == [EXCLUDED]
    assert "scope_widening" not in result.payload and "scope_expansion" not in intent_data


@pytest.mark.parametrize("depth", DEPTHS, ids=DEPTH_IDS)
@pytest.mark.parametrize("spelling", ["./lib/x.py", "lib/sub/../x.py", "lib/x.py:12"])
def test_stage_3_refuses_every_spelling_of_the_changed_file(monkeypatch: pytest.MonkeyPatch, depth: int, spelling):
    result = _stage_3_result(monkeypatch, _intent_at(depth), ["lib/"], [spelling])

    assert result is not None and result.payload[_TOUCH_SET_WIDENING_EXCLUDED] == [spelling]


def test_a_scope_directory_does_not_admit_the_excluded_file():
    intent_data = {"scope": ["lib/"], "root_scope": ["lib/*.py"], "reserved": [EXCLUDED]}

    assert set(excluded_file_refusals(intent_data, [EXCLUDED, SIBLING], fold_case=False)) == {EXCLUDED}


@pytest.mark.parametrize("depth", DEPTHS, ids=DEPTH_IDS)
def test_a_file_named_exactly_in_scope_or_root_scope_stays_allowed(monkeypatch: pytest.MonkeyPatch, depth: int):
    intent_data = _intent_at(depth, scope=[SCOPE_FILE, "./lib/x.py"], out_of_scope=["lib/"])

    assert plan_scope_guard._out_of_scope_touch_set_paths(intent_data, _plan_listing(SCOPE_FILE, EXCLUDED)) == []
    assert _stage_3_result(monkeypatch, intent_data, [SCOPE_FILE, EXCLUDED], [EXCLUDED]) is None
    assert set(excluded_file_refusals(intent_data, [EXCLUDED, SIBLING], fold_case=False)) == {SIBLING}


@pytest.mark.parametrize("depth", [1, 2], ids=["child", "grandchild"])
def test_a_legitimate_child_naming_a_sibling_of_the_excluded_file_is_not_refused(
    monkeypatch: pytest.MonkeyPatch, depth: int
):
    descendant = _intent_at(depth, reserved=["lib/b.py"])

    assert plan_scope_guard._out_of_scope_touch_set_paths(descendant, _plan_listing(SIBLING)) == []
    assert _stage_3_result(monkeypatch, descendant, [SIBLING], [SIBLING]) is None


def test_the_case_probe_answers_without_raising(tmp_path: Path):
    assert isinstance(file_system_folds_case(str(tmp_path)), bool)
    assert file_system_folds_case(str(tmp_path / "missing")) is False


@pytest.mark.parametrize("scope_entry", ["lib/", "lib/*.py"])
def test_a_scope_directory_or_glob_does_not_admit_an_overlapping_touch_set_entry(scope_entry: str):
    intent_data = {"scope": [scope_entry], "reserved": [EXCLUDED]}

    assert plan_scope_guard._out_of_scope_touch_set_paths(intent_data, _plan_listing(scope_entry)) == [scope_entry]
