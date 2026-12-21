from __future__ import annotations

from pathlib import Path

import pytest
from sandbox_executor.flow.review.widen_decision import review_widen_decision
from sandbox_executor.out_of_touch_set_evidence import OutOfTouchSetRequest
from sandbox_executor.touch_set import TouchSet, TouchSetEntry

from tests.flow.review.test_loop_out_of_touch_set import (
    NEEDS_TEST_FILE,
    PLAN_ROW,
    _plan_rows_on_origin,
    _run_loop,
    _seed_plan_rows,
)
from tests.review_flow_repo import flow_worktree_copy

NO_SCOPE_REFUSAL = "the intent declares no scope to widen the touch set from"
SUB_INTENT = {"root_scope": ["apps/x/a.py", "apps/x/b.py"], "out_of_scope": ["apps/x/secret.py"]}
EFFECTIVE = TouchSet((TouchSetEntry("apps/x/a.py"),))


def _request(*paths: str) -> OutOfTouchSetRequest:
    return OutOfTouchSetRequest(paths, ("F1",), tuple((path, "needed") for path in paths), ())


def test_a_sub_intent_widens_to_a_root_scope_file() -> None:
    decision = review_widen_decision(SUB_INTENT, _request("apps/x/b.py"), EFFECTIVE, frozenset())

    assert decision.action == "widen"
    assert decision.paths_to_add == ("apps/x/b.py",)


@pytest.mark.parametrize("marked", ["new: apps/x/c.py", "apps/x/c.py (new)"])
def test_a_sub_intent_widens_to_a_new_marked_root_scope_file(marked: str) -> None:
    intent = {"root_scope": ["apps/x/a.py", marked]}

    decision = review_widen_decision(intent, _request("apps/x/c.py"), EFFECTIVE, frozenset())

    assert decision.action == "widen"
    assert decision.paths_to_add == ("apps/x/c.py",)


def test_a_sub_intent_is_refused_a_file_outside_the_root_scope() -> None:
    decision = review_widen_decision(SUB_INTENT, _request("apps/y/other.py"), EFFECTIVE, frozenset())

    assert decision.action == "halt"
    assert decision.reason != NO_SCOPE_REFUSAL
    assert "apps/y/other.py" in decision.reason and "outside the root scope" in decision.reason


def test_a_sub_intent_is_refused_an_excluded_file() -> None:
    decision = review_widen_decision(SUB_INTENT, _request("apps/x/secret.py"), EFFECTIVE, frozenset())

    assert decision.action == "halt"
    assert "excluded by the intent" in decision.reason


def test_a_root_intent_still_widens_beyond_its_scope() -> None:
    intent = {"scope": ["apps/x/a.py"], "root_scope": ["apps/x/a.py"]}

    decision = review_widen_decision(intent, _request("apps/y/other.py"), EFFECTIVE, frozenset())

    assert decision.action == "widen"
    assert decision.paths_to_add == ("apps/y/other.py",)


def test_an_intent_without_scope_or_root_scope_still_halts_for_no_scope() -> None:
    decision = review_widen_decision({}, _request("apps/x/b.py"), EFFECTIVE, frozenset())

    assert decision.action == "halt"
    assert decision.reason == NO_SCOPE_REFUSAL


@pytest.fixture
def work(tmp_path: Path, tmp_path_factory: pytest.TempPathFactory) -> Path:
    _, worktree = flow_worktree_copy(tmp_path_factory, tmp_path)
    _seed_plan_rows(worktree, [PLAN_ROW])
    return worktree


def test_the_review_loop_widens_a_root_scope_only_sub_intent(work: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    intent = {"root_scope": ["src/app.py", "tests/test_app.py"]}

    res, _ctx, resolver = _run_loop(work, monkeypatch, [NEEDS_TEST_FILE, None], intent, max_iterations=1)

    assert resolver.calls[1]["touch_set"] == ["src/app.py", "tests/test_app.py"]
    assert not res.get("blocked_on")


def test_the_review_loop_halts_a_sub_intent_outside_its_root_scope(work: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    res, _ctx, resolver = _run_loop(work, monkeypatch, [NEEDS_TEST_FILE], {"root_scope": ["src/app.py"]})

    assert len(resolver.calls) == 1
    assert "outside the root scope" in res["blocked_on"]["reason"]
    assert _plan_rows_on_origin(work) == [PLAN_ROW]
