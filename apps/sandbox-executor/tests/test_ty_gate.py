from __future__ import annotations

import re
import subprocess
from typing import Any

from ty import find_ty_bin

from tests.test_ci_bookkeeping_wiring import GUARD, Step, steps_of
from tests.test_typecheck_gate import (
    INSTALL_STEP,
    REPO_ROOT,
    RUFF_STEP,
    TYPECHECK_STEP,
    hygiene_step_names,
    pyproject,
    taskipy_tasks,
)

TY_PIN = "ty==1.4.0"
TY_STEP = "Type check with ty"


def ty_settings() -> dict[str, Any]:
    return pyproject()["tool"]["ty"]


def ty_step() -> Step:
    [step] = [step for step in steps_of("test-hygiene.yml") if step.name == TY_STEP]
    return step


def test_ty_is_pinned_exactly_once_in_the_dev_group() -> None:
    pins = [spec for spec in pyproject()["dependency-groups"]["dev"] if re.match(r"ty\b", spec)]
    assert pins == [TY_PIN]


def test_ty_checks_the_same_package_and_python_as_mypy() -> None:
    mypy = pyproject()["tool"]["mypy"]
    environment = ty_settings()["environment"]
    assert environment["python-version"] == mypy["python_version"]
    assert environment["python-platform"] == "all"
    assert environment["extra-paths"] == [mypy["mypy_path"]]
    assert ty_settings()["src"]["include"] == ["apps/sandbox-executor/src/sandbox_executor"]


def test_ty_warnings_fail_the_check() -> None:
    assert ty_settings()["terminal"]["error-on-warning"] is True


def test_ty_has_no_rule_severities_or_overrides() -> None:
    assert "rules" not in ty_settings()
    assert "overrides" not in ty_settings()


def test_lint_task_runs_ty_right_before_mypy() -> None:
    commands = [command.strip() for command in taskipy_tasks()["lint"].split("&&")]
    assert commands[-2:] == ["ty check", "mypy"]


def test_typecheck_tasks_run_each_checker() -> None:
    assert taskipy_tasks()["typecheck-ty"] == "ty check"
    assert taskipy_tasks()["typecheck"] == "mypy"


def test_hygiene_job_runs_ty_after_mypy_and_before_ruff() -> None:
    names = hygiene_step_names()
    assert names.index(INSTALL_STEP) < names.index(TYPECHECK_STEP) < names.index(TY_STEP) < names.index(RUFF_STEP)


def test_hygiene_ty_step_runs_under_the_bookkeeping_guard() -> None:
    step = ty_step()
    assert step.condition == GUARD
    assert "        run: uv run ty check" in step.text.splitlines()


def test_ty_reports_no_diagnostics_on_the_package() -> None:
    result = subprocess.run(
        [find_ty_bin(), "check", "--project", str(REPO_ROOT)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
