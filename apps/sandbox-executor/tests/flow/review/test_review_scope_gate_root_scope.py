from __future__ import annotations

from pathlib import Path

from sandbox_executor.flow.review.scope_gate import scope_gate_blockers

from tests.flow.review.test_review_scope_gate import _ctx, _feature_commit, _init_repo


def test_a_root_scope_only_sub_intent_is_gated_by_its_root_scope(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    head = _feature_commit(repo, {"src/in_root.py": "x = 1\n", "src/extra.py": "y = 2\n"})
    ctx = _ctx(repo, {"root_scope": ["src/in_root.py"], "target_branch": "main"})

    expected = "changed file outside intent scope and plan touch set: src/extra.py"
    assert scope_gate_blockers(ctx, str(repo), head, base_branch="main") == (expected,)


def test_a_sub_intent_change_inside_the_root_scope_is_no_blocker(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    head = _feature_commit(repo, {"src/in_root.py": "x = 1\n", "src/also_root.py": "y = 2\n"})
    ctx = _ctx(repo, {"root_scope": ["src/in_root.py", "src/also_root.py"], "target_branch": "main"})

    assert scope_gate_blockers(ctx, str(repo), head, base_branch="main") == ()


def test_an_intent_scope_wins_over_its_root_scope(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    head = _feature_commit(repo, {"src/in_scope.py": "x = 1\n", "src/in_root.py": "y = 2\n"})
    intent = {"scope": ["src/in_scope.py"], "root_scope": ["src/in_scope.py", "src/in_root.py"]}
    ctx = _ctx(repo, {**intent, "target_branch": "main"})

    expected = "changed file outside intent scope and plan touch set: src/in_root.py"
    assert scope_gate_blockers(ctx, str(repo), head, base_branch="main") == (expected,)
