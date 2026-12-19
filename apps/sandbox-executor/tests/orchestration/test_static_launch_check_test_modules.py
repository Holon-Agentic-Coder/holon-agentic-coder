from __future__ import annotations

import json
from pathlib import Path

import pytest
from sandbox_executor.orchestration import StaticLaunchReport, run_static_launch_check
from sandbox_executor.orchestration.static_launch_check import TEST_MODULE_MAX_LINES, is_test_module

from scripts.check_module_budgets import TEST_MODULE_MAX_LINES as CI_TEST_MODULE_MAX_LINES

BUDGET_FILE = "holon-config/hygiene/module_budgets.json"
TEST_MODULE = "apps/demo/tests/test_demo.py"
SOURCE_MODULE = "apps/demo/src/demo/core.py"


def _write_module(repo: Path, relative_path: str, line_count: int) -> None:
    module_path = repo / relative_path
    module_path.parent.mkdir(parents=True, exist_ok=True)
    module_path.write_text("x = 1\n" * line_count, encoding="utf-8")


def _write_intent(repo: Path, relative_path: str) -> Path:
    intent = {
        "slug": "demo-flow",
        "scope": [relative_path],
        "goal": "Rename helper so its behaviour is self-explaining",
    }
    intent_path = repo / "intent.json"
    intent_path.write_text(json.dumps(intent), encoding="utf-8")
    return intent_path


def _write_budget_file(repo: Path, overrides: dict[str, int]) -> None:
    budget_path = repo / BUDGET_FILE
    budget_path.parent.mkdir(parents=True, exist_ok=True)
    budget_path.write_text(json.dumps({"default_max_lines": 350, "overrides": overrides}), encoding="utf-8")


def _check_scoped_module(
    repo: Path,
    relative_path: str,
    line_count: int,
    overrides: dict[str, int] | None = None,
    max_module_lines: int | None = None,
) -> StaticLaunchReport:
    _write_module(repo, relative_path, line_count)
    if overrides is not None:
        _write_budget_file(repo, overrides)
    return run_static_launch_check(_write_intent(repo, relative_path), repo, max_module_lines=max_module_lines)


def test_test_module_over_the_source_default_passes_without_warning(tmp_path: Path) -> None:
    report = _check_scoped_module(tmp_path, TEST_MODULE, 353, overrides={})
    assert report.ok
    assert report.errors == ()
    assert report.warnings == ()


def test_test_module_over_the_test_limit_is_refused(tmp_path: Path) -> None:
    report = _check_scoped_module(tmp_path, TEST_MODULE, 901, overrides={})
    assert not report.ok
    assert report.errors == (f"{tmp_path / TEST_MODULE}: 901 lines exceeds the 900-line module budget",)


def test_test_module_near_the_test_limit_warns_about_headroom(tmp_path: Path) -> None:
    report = _check_scoped_module(tmp_path, TEST_MODULE, 820, overrides={})
    assert report.ok
    assert len(report.warnings) == 1
    assert "80 lines of headroom" in report.warnings[0]


def test_source_module_over_the_source_default_is_still_refused(tmp_path: Path) -> None:
    report = _check_scoped_module(tmp_path, SOURCE_MODULE, 353, overrides={})
    assert not report.ok
    assert len(report.errors) == 1
    assert "350-line module budget" in report.errors[0]


def test_override_for_a_test_module_wins_over_the_test_limit(tmp_path: Path) -> None:
    report = _check_scoped_module(tmp_path, TEST_MODULE, 450, overrides={TEST_MODULE: 400})
    assert not report.ok
    assert len(report.errors) == 1
    assert "400-line module budget" in report.errors[0]


def test_explicit_limit_still_refuses_a_test_module(tmp_path: Path) -> None:
    report = _check_scoped_module(tmp_path, TEST_MODULE, 353, overrides={}, max_module_lines=350)
    assert not report.ok
    assert len(report.errors) == 1
    assert "350-line module budget" in report.errors[0]


def test_test_module_without_budget_file_uses_the_test_limit(tmp_path: Path) -> None:
    report = _check_scoped_module(tmp_path, TEST_MODULE, 547)
    assert report.ok
    assert report.errors == ()


def test_test_module_limit_matches_the_repository_budget_check() -> None:
    assert TEST_MODULE_MAX_LINES == CI_TEST_MODULE_MAX_LINES


@pytest.mark.parametrize(
    ("entry", "expected"),
    [
        ("apps/x/tests/a.py", True),
        ("apps/x/tests/cli/b.py", True),
        ("./apps/x/tests/a.py", True),
        ("apps/x/src/a.py", False),
        ("scripts/tests/a.py", False),
        ("apps/x/tests/data.json", False),
        ("apps/tests/a.py", False),
    ],
)
def test_is_test_module_matches_only_app_test_modules(entry: str, expected: bool) -> None:
    assert is_test_module(entry) is expected
