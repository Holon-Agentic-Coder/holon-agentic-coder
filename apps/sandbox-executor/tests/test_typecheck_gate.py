from __future__ import annotations

import re
import tomllib
from pathlib import Path
from typing import Any

import pytest
from mypy import api

from tests.test_ci_bookkeeping_wiring import GUARD, Step, steps_of

REPO_ROOT = Path(__file__).resolve().parents[3]
PYPROJECT = REPO_ROOT / "pyproject.toml"
TYPECHECK_STEP = "Type check with mypy"
INSTALL_STEP = "Install dependencies"
RUFF_STEP = "Lint with Ruff"
ACL_PROBE_MODULE = "sandbox_executor.git_flow"


def pyproject() -> dict[str, Any]:
    return tomllib.loads(PYPROJECT.read_text(encoding="utf-8"))


def mypy_settings() -> dict[str, Any]:
    return pyproject()["tool"]["mypy"]


def taskipy_tasks() -> dict[str, str]:
    return pyproject()["tool"]["taskipy"]["tasks"]


def hygiene_step_names() -> list[str]:
    return [step.name for step in steps_of("test-hygiene.yml")]


def typecheck_step() -> Step:
    [step] = [step for step in steps_of("test-hygiene.yml") if step.name == TYPECHECK_STEP]
    return step


def test_mypy_is_pinned_exactly_in_the_dev_group() -> None:
    pins = [spec for spec in pyproject()["dependency-groups"]["dev"] if re.match(r"mypy\b", spec)]
    assert len(pins) == 1
    assert re.fullmatch(r"mypy==\d+\.\d+\.\d+", pins[0])


def test_mypy_checks_the_sandbox_executor_package_from_its_source_root() -> None:
    settings = mypy_settings()
    assert settings["python_version"] == "3.13"
    assert settings["mypy_path"] == "apps/sandbox-executor/src"
    assert settings["packages"] == ["sandbox_executor"]


def test_typecheck_task_runs_mypy() -> None:
    assert taskipy_tasks()["typecheck"] == "mypy"


def test_lint_task_ends_by_running_mypy() -> None:
    assert taskipy_tasks()["lint"].split("&&")[-1].strip() == "mypy"


def test_hygiene_job_type_checks_between_install_and_ruff() -> None:
    names = hygiene_step_names()
    assert names.index(INSTALL_STEP) < names.index(TYPECHECK_STEP) < names.index(RUFF_STEP)


def test_hygiene_type_check_runs_mypy_under_the_bookkeeping_guard() -> None:
    step = typecheck_step()
    assert step.condition == GUARD
    assert "        run: uv run mypy" in step.text.splitlines()


def test_no_mypy_override_silences_errors() -> None:
    assert not [override for override in mypy_settings().get("overrides", []) if override.get("ignore_errors")]


@pytest.mark.parametrize("platform", ["darwin", "linux"])
def test_git_flow_type_checks_on_every_developer_platform(
    platform: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # why: mypy_path in pyproject.toml resolves against the cwd, so mypy cannot find the module from elsewhere
    monkeypatch.chdir(REPO_ROOT)
    cache_dir = tmp_path / "mypy-cache"
    report, _, exit_status = api.run(
        ["--config-file", str(PYPROJECT), "--platform", platform, "--cache-dir", str(cache_dir), "-m", ACL_PROBE_MODULE]
    )
    assert exit_status == 0, report
    assert not [line for line in report.splitlines() if "error:" in line]
