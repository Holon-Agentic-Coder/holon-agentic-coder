from __future__ import annotations

from pathlib import Path

from sandbox_executor.touch_set import TouchSet, TouchSetEntry, out_of_set_files, score_touch_set
from sandbox_executor.touch_set_companions import companion_paths_for, is_companion_of_touch_set

_REPO_ROOT = Path(__file__).resolve().parents[3]


def test_package_companions_excluded_from_out_of_set_files() -> None:
    entry_path = "apps/sandbox-executor/src/sandbox_executor/flow/foo.py"
    touch_set = TouchSet((TouchSetEntry(entry_path),))
    companions = [
        "apps/sandbox-executor/src/sandbox_executor/flow/__init__.py",
        "apps/sandbox-executor/src/sandbox_executor/__init__.py",
        "apps/sandbox-executor/README.md",
    ]
    assert companion_paths_for(entry_path) == tuple(companions)
    assert out_of_set_files(touch_set, [entry_path, *companions]) == []
    assert "apps/sandbox-executor/src/__init__.py" not in companion_paths_for(entry_path)
    assert out_of_set_files(touch_set, ["apps/sandbox-executor/src/__init__.py"]) == [
        "apps/sandbox-executor/src/__init__.py"
    ]


def test_test_companions_excluded_from_out_of_set_files() -> None:
    entry_path = "apps/sandbox-executor/tests/flow/test_bar.py"
    touch_set = TouchSet((TouchSetEntry(entry_path),))
    companions = [
        "apps/sandbox-executor/tests/flow/conftest.py",
        "apps/sandbox-executor/tests/flow/helpers.py",
    ]
    assert companion_paths_for(entry_path) == tuple(companions)
    assert out_of_set_files(touch_set, [entry_path, *companions]) == []
    non_companions = [
        "apps/sandbox-executor/tests/flow/test_other.py",
        "apps/sandbox-executor/tests/conftest.py",
    ]
    assert out_of_set_files(touch_set, non_companions) == non_companions
    top_level_touch_set = TouchSet((TouchSetEntry("apps/sandbox-executor/tests/test_top.py"),))
    assert companion_paths_for("apps/sandbox-executor/tests/test_top.py") == ()
    assert out_of_set_files(top_level_touch_set, ["apps/sandbox-executor/tests/conftest.py"]) == [
        "apps/sandbox-executor/tests/conftest.py"
    ]


def test_unrelated_and_ratchet_files_remain_out_of_set() -> None:
    touch_set = TouchSet(
        (
            TouchSetEntry("apps/sandbox-executor/src/sandbox_executor/flow/foo.py"),
            TouchSetEntry("apps/sandbox-executor/tests/flow/test_bar.py"),
        )
    )
    disallowed = [
        "apps/sandbox-executor/src/sandbox_executor/other.py",
        "holon-config/hygiene/module_budgets.json",
        "holon-config/hygiene/whole_tree_ratchets.json",
        "scripts/check_module_budgets.py",
    ]
    assert out_of_set_files(touch_set, disallowed) == disallowed
    assert not any(is_companion_of_touch_set(touch_set, path) for path in disallowed)


def test_non_literal_entries_produce_no_companions() -> None:
    non_literal_entries = [
        "",
        "apps/sandbox-executor/src/sandbox_executor/flow/",
        "apps/sandbox-executor/src/sandbox_executor/flow/*.py",
        "apps/sandbox-executor/src/sandbox_executor/flow/foo_?.py",
        "apps/sandbox-executor/src/sandbox_executor/flow/[ab].py",
    ]
    for entry in non_literal_entries:
        assert companion_paths_for(entry) == ()


def test_score_touch_set_keeps_unlisted_companion_in_unpredicted_paths() -> None:
    entry_path = "apps/sandbox-executor/src/sandbox_executor/flow/foo.py"
    companion_path = "apps/sandbox-executor/src/sandbox_executor/flow/__init__.py"
    touch_set = TouchSet((TouchSetEntry(entry_path),))
    score = score_touch_set(touch_set, [entry_path, companion_path])
    assert score.precision == 1.0
    assert score.recall == 0.5
    assert score.unpredicted_paths == (companion_path,)


def test_planner_template_mentions_package_and_test_companions() -> None:
    template_text = (_REPO_ROOT / "holon-config/prompts/planner.template.md").read_text(encoding="utf-8")
    assert "__init__.py" in template_text
    assert "README" in template_text
    assert "conftest" in template_text
    assert "helpers" in template_text
