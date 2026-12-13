from __future__ import annotations

import re
import subprocess
import tomllib
from pathlib import Path
from typing import Any

from ty import find_ty_bin

from tests.test_ci_bookkeeping_wiring import GUARD, Step, steps_of

REPO_ROOT = Path(__file__).resolve().parents[3]
PYPROJECT = REPO_ROOT / "pyproject.toml"
WORKFLOW = REPO_ROOT / ".github" / "workflows" / "test-hygiene.yml"
INSTALL_STEP = "Install dependencies"
RUFF_STEP = "Lint with Ruff"

TY_PIN = "ty==1.4.0"
TY_STEP = "Type check with ty"


def pyproject() -> dict[str, Any]:
    return tomllib.loads(PYPROJECT.read_text(encoding="utf-8"))


def taskipy_tasks() -> dict[str, str]:
    return pyproject()["tool"]["taskipy"]["tasks"]


def ty_settings() -> dict[str, Any]:
    return pyproject()["tool"]["ty"]


def hygiene_step_names() -> list[str]:
    return [step.name for step in steps_of("test-hygiene.yml")]


def ty_step() -> Step:
    [step] = [step for step in steps_of("test-hygiene.yml") if step.name == TY_STEP]
    return step


def test_ty_is_pinned_exactly_once_in_the_dev_group() -> None:
    pins = [spec for spec in pyproject()["dependency-groups"]["dev"] if re.match(r"ty\b", spec)]
    assert pins == [TY_PIN]


def test_mypy_is_retired_from_the_dev_group() -> None:
    assert not [spec for spec in pyproject()["dependency-groups"]["dev"] if re.match(r"mypy\b", spec)]


def test_ty_environment_matches_the_repository_target() -> None:
    environment = ty_settings()["environment"]
    assert environment["python-version"] == "3.13"
    assert environment["python-platform"] == "all"
    assert environment["extra-paths"] == ["apps/sandbox-executor/src"]


def test_ty_checks_only_the_sandbox_executor_package() -> None:
    assert ty_settings()["src"]["include"] == ["apps/sandbox-executor/src/sandbox_executor"]


def test_mypy_is_retired_from_the_tool_table_and_taskipy_tasks() -> None:
    assert "mypy" not in pyproject()["tool"]
    assert "mypy" not in pyproject()["tool"]["taskipy"]["tasks"]


def test_ty_warnings_fail_the_check() -> None:
    assert ty_settings()["terminal"]["error-on-warning"] is True


def test_ty_has_no_rule_severities_or_overrides() -> None:
    assert "rules" not in ty_settings()
    assert "overrides" not in ty_settings()


def test_lint_task_ends_at_ty_check() -> None:
    commands = [command.strip() for command in taskipy_tasks()["lint"].split("&&")]
    assert commands[-1] == "ty check"
    assert not [command for command in commands if "mypy" in command]


def test_typecheck_task_runs_ty_only() -> None:
    assert taskipy_tasks()["typecheck-ty"] == "ty check"


def test_hygiene_job_runs_ty_between_install_and_ruff() -> None:
    names = hygiene_step_names()
    assert names.index(INSTALL_STEP) < names.index(TY_STEP) < names.index(RUFF_STEP)


def test_hygiene_job_has_no_mypy_step() -> None:
    assert "Type check with mypy" not in hygiene_step_names()
    assert not [step for step in steps_of("test-hygiene.yml") if "uv run mypy" in step.text]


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
