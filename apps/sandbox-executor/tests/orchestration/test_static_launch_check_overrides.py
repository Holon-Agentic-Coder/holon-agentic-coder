from __future__ import annotations

import json
from pathlib import Path

from sandbox_executor.orchestration import run_static_launch_check

BUDGET_FILE = "holon-config/hygiene/module_budgets.json"


def _write_package_file(repo: Path, line_count: int) -> None:
    module_dir = repo / "pkg"
    module_dir.mkdir(exist_ok=True)
    (module_dir / "__init__.py").write_text("", encoding="utf-8")
    (module_dir / "a.py").write_text("x = 1\n" * line_count, encoding="utf-8")


def _write_intent(repo: Path) -> Path:
    intent = {
        "slug": "demo-flow",
        "scope": ["pkg/a.py"],
        "goal": "Rename helper so its behaviour is self-explaining",
    }
    intent_path = repo / "intent.json"
    intent_path.write_text(json.dumps(intent), encoding="utf-8")
    return intent_path


def _write_budget_file(repo: Path, overrides: dict[str, int]) -> None:
    budget_path = repo / BUDGET_FILE
    budget_path.parent.mkdir(parents=True, exist_ok=True)
    budget_path.write_text(json.dumps({"default_max_lines": 350, "overrides": overrides}), encoding="utf-8")


def _seed_repo(tmp_path: Path, line_count: int, overrides: dict[str, int] | None = None) -> Path:
    _write_package_file(tmp_path, line_count)
    if overrides is not None:
        _write_budget_file(tmp_path, overrides)
    return tmp_path


def test_file_within_its_override_passes(tmp_path: Path) -> None:
    repo = _seed_repo(tmp_path, 400, {"pkg/a.py": 431})
    report = run_static_launch_check(_write_intent(repo), repo)
    assert report.ok
    assert report.errors == ()


def test_file_above_its_override_is_refused_with_the_override_in_the_message(tmp_path: Path) -> None:
    repo = _seed_repo(tmp_path, 440, {"pkg/a.py": 431})
    report = run_static_launch_check(_write_intent(repo), repo)
    assert not report.ok
    assert len(report.errors) == 1
    assert "431-line module budget" in report.errors[0]


def test_file_without_override_uses_the_recorded_default(tmp_path: Path) -> None:
    repo = _seed_repo(tmp_path, 351, {"pkg/b.py": 500})
    report = run_static_launch_check(_write_intent(repo), repo)
    assert not report.ok
    assert len(report.errors) == 1
    assert "350-line module budget" in report.errors[0]


def test_missing_budget_file_falls_back_to_350(tmp_path: Path) -> None:
    repo = _seed_repo(tmp_path, 351)
    assert not run_static_launch_check(_write_intent(repo), repo).ok
    _write_package_file(repo, 350)
    report = run_static_launch_check(_write_intent(repo), repo)
    assert report.ok
    assert report.errors == ()


def test_malformed_budget_file_falls_back_to_350(tmp_path: Path) -> None:
    repo = _seed_repo(tmp_path, 351)
    budget_path = repo / BUDGET_FILE
    budget_path.parent.mkdir(parents=True, exist_ok=True)
    budget_path.write_text('{"default_max_lines": "350"}', encoding="utf-8")
    report = run_static_launch_check(_write_intent(repo), repo)
    assert not report.ok
    assert len(report.errors) == 1
    assert "350-line module budget" in report.errors[0]


def test_explicit_limit_ignores_recorded_overrides(tmp_path: Path) -> None:
    repo = _seed_repo(tmp_path, 400, {"pkg/a.py": 431})
    report = run_static_launch_check(_write_intent(repo), repo, max_module_lines=350)
    assert not report.ok
    assert len(report.errors) == 1
    assert "350-line module budget" in report.errors[0]


def test_headroom_warning_uses_the_override(tmp_path: Path) -> None:
    repo = _seed_repo(tmp_path, 425, {"pkg/a.py": 431})
    report = run_static_launch_check(_write_intent(repo), repo)
    assert report.ok
    assert len(report.warnings) == 1
    assert "6 lines of headroom" in report.warnings[0]
