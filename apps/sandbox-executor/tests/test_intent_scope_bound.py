from __future__ import annotations

from sandbox_executor.intent_scope_bound import inherited_root_scope, intent_scope_bound


def test_scope_only_returns_scope() -> None:
    assert intent_scope_bound({"scope": ["a.py"]}) == ["a.py"]


def test_root_scope_only_returns_root_scope() -> None:
    assert intent_scope_bound({"root_scope": ["r.py"]}) == ["r.py"]


def test_scope_wins_over_root_scope() -> None:
    assert intent_scope_bound({"scope": ["a.py"], "root_scope": ["r.py"]}) == ["a.py"]


def test_empty_scope_falls_back_to_root_scope() -> None:
    assert intent_scope_bound({"scope": [], "root_scope": ["r.py"]}) == ["r.py"]


def test_non_list_scope_falls_back_to_root_scope() -> None:
    assert intent_scope_bound({"scope": "a.py", "root_scope": ["r.py"]}) == ["r.py"]


def test_no_bound_returns_none() -> None:
    assert intent_scope_bound({}) is None
    assert intent_scope_bound(None) is None
    assert intent_scope_bound({"root_scope": []}) is None


def test_returned_bound_is_a_copy() -> None:
    intent_data = {"root_scope": ["r.py"]}
    bound = intent_scope_bound(intent_data)
    assert bound is not None
    bound.append("x.py")
    assert intent_data["root_scope"] == ["r.py"]


def test_inherited_root_scope_applies_only_without_a_scope() -> None:
    assert inherited_root_scope({"root_scope": ["r.py"]}) == ["r.py"]
    assert inherited_root_scope({"scope": [], "root_scope": ["r.py"]}) == ["r.py"]
    assert inherited_root_scope({"scope": ["a.py"], "root_scope": ["r.py"]}) is None
    assert inherited_root_scope({"scope": ["a.py"]}) is None
    assert inherited_root_scope(None) is None
