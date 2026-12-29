from __future__ import annotations

import json
from pathlib import Path

from sandbox_executor.orchestration import run_static_launch_check
from sandbox_executor.orchestration.static_launch_check import already_applied_new_files


def _write_module(repo: Path, relative_path: str) -> None:
    module_path = repo / relative_path
    module_path.parent.mkdir(parents=True, exist_ok=True)
    module_path.write_text("x = 1\n", encoding="utf-8")


def _write_intent(repo: Path, scope: list[str]) -> Path:
    intent = {"slug": "demo-flow", "scope": scope, "goal": "Rename helper so its behaviour is self-explaining"}
    intent_path = repo / "intent.json"
    intent_path.write_text(json.dumps(intent), encoding="utf-8")
    return intent_path


def test_scope_of_marked_new_files_that_all_exist_is_refused(tmp_path: Path) -> None:
    _write_module(tmp_path, "pkg/a.py")
    report = run_static_launch_check(_write_intent(tmp_path, ["pkg/a.py (new)"]), tmp_path)
    assert not report.ok
    assert len(report.errors) == 1
    assert report.errors[0].startswith("already_applied:")
    assert "pkg/a.py" in report.errors[0]


def test_mixed_scope_stays_launchable(tmp_path: Path) -> None:
    _write_module(tmp_path, "pkg/a.py")
    _write_module(tmp_path, "pkg/b.py")
    report = run_static_launch_check(_write_intent(tmp_path, ["pkg/a.py (new)", "pkg/b.py"]), tmp_path)
    assert not any(error.startswith("already_applied:") for error in report.errors)
    assert already_applied_new_files(["pkg/a.py (new)", "pkg/b.py"], tmp_path) == ("pkg/a.py",)


def test_marked_new_file_that_is_missing_stays_launchable(tmp_path: Path) -> None:
    report = run_static_launch_check(_write_intent(tmp_path, ["pkg/a.py (new)"]), tmp_path)
    assert not any(error.startswith("already_applied:") for error in report.errors)
    assert already_applied_new_files(["pkg/a.py (new)"], tmp_path) == ()


def test_existing_file_scope_without_new_markers_is_untouched(tmp_path: Path) -> None:
    _write_module(tmp_path, "pkg/a.py")
    report = run_static_launch_check(_write_intent(tmp_path, ["pkg/a.py"]), tmp_path)
    assert not any(error.startswith("already_applied:") for error in report.errors)
    assert report.ok
    assert already_applied_new_files(["pkg/a.py"], tmp_path) == ()
