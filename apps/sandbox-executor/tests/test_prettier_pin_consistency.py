from __future__ import annotations

import re
import tomllib
from pathlib import Path

import pytest
from sandbox_executor import calibration_format
from sandbox_executor.calibration_format import detect_pinned_prettier_version

REPO_ROOT = Path(__file__).resolve().parents[3]
_WORKFLOW_INSTALL_PIN = re.compile(r"npm install -g [^\n]*\bprettier@(\d+\.\d+\.\d+)(?:\s|$)")
_DOCKERFILE_INSTALL_PIN = re.compile(
    r"^RUN npm install -g [^\n]*\bprettier@(\d+\.\d+\.\d+)(?:\s|$)",
    flags=re.MULTILINE,
)
_RUNNER_SCRIPT = "scripts/pinned_prettier.py"
_PRETTIER_OUTSIDE_RUNNER = re.compile(r"(?<![\w-])(?:npx\s+(?:-\S+\s+)*prettier\S*|prettier(?:@\S+)?\s+-\S+)")
_NAMED_PRETTIER_VERSION = re.compile(r"(?<![\w-])prettier@([0-9A-Za-z.+-]+)")
_MAKEFILE_RUNNER_CHECKS = {"lint-yaml": 1, "lint-md": 2}
_PYPROJECT_RUNNER_TASKS = {
    "lint-docs": f'python {_RUNNER_SCRIPT} --check "**/*.md"',
    "format-docs": f'python {_RUNNER_SCRIPT} --write "**/*.md"',
}


def _holon_base_stage(dockerfile_text: str) -> str:
    start = dockerfile_text.index("AS holon-base")
    end = dockerfile_text.find("\nFROM ", start)
    return dockerfile_text[start:] if end == -1 else dockerfile_text[start:end]


def _extract_workflow_prettier_pin(workflow_path: Path) -> str:
    matches = _WORKFLOW_INSTALL_PIN.findall(workflow_path.read_text(encoding="utf-8"))
    assert len(matches) == 1, f"expected one pinned prettier install in {workflow_path}, found {matches}"
    return matches[0]


def _extract_dockerfile_prettier_pin(dockerfile_path: Path) -> str:
    stage = _holon_base_stage(dockerfile_path.read_text(encoding="utf-8"))
    matches = _DOCKERFILE_INSTALL_PIN.findall(stage)
    assert len(matches) == 1, f"expected one pinned prettier install in {dockerfile_path}, found {matches}"
    return matches[0]


def _makefile_recipe(makefile_text: str, target: str) -> str:
    recipe = re.search(rf"^{re.escape(target)}:[^\n]*\n((?:\t[^\n]*\n?)*)", makefile_text, flags=re.MULTILINE)
    assert recipe is not None, f"Makefile has no {target} target"
    return recipe.group(1)


def _assert_only_the_runner_and_the_pin(file_name: str, text: str, detected: str) -> None:
    outside_runner = _PRETTIER_OUTSIDE_RUNNER.findall(text)
    assert not outside_runner, f"{file_name} runs Prettier outside {_RUNNER_SCRIPT}: {outside_runner}"
    drifted = [version for version in _NAMED_PRETTIER_VERSION.findall(text) if version != detected]
    assert not drifted, f"{file_name} names prettier@{drifted[0]}, not the detected pin {detected}"


def _assert_makefile_runs_the_pinned_runner(makefile_text: str, detected: str) -> None:
    _assert_only_the_runner_and_the_pin("Makefile", makefile_text, detected)
    for target, expected_checks in _MAKEFILE_RUNNER_CHECKS.items():
        runner_checks = _makefile_recipe(makefile_text, target).count(f"python3 {_RUNNER_SCRIPT} --check")
        assert runner_checks == expected_checks, (
            f"Makefile {target} runs the pinned runner {runner_checks} time(s), expected {expected_checks}"
        )


def _assert_pyproject_tasks_run_the_pinned_runner(pyproject_text: str, detected: str) -> None:
    _assert_only_the_runner_and_the_pin("pyproject.toml", pyproject_text, detected)
    tasks = tomllib.loads(pyproject_text)["tool"]["taskipy"]["tasks"]
    for task, expected_command in _PYPROJECT_RUNNER_TASKS.items():
        assert tasks.get(task) == expected_command, f"pyproject.toml {task} is {tasks.get(task)!r}"


def assert_prettier_pins_consistent(repo_root: Path) -> str:
    detected = detect_pinned_prettier_version(str(repo_root))
    assert detected is not None, f"no pinned prettier version detected in {repo_root}"
    workflow_pin = _extract_workflow_prettier_pin(repo_root / ".github" / "workflows" / "test-hygiene.yml")
    dockerfile_pin = _extract_dockerfile_prettier_pin(repo_root / "apps" / "sandbox-executor" / "Dockerfile")
    assert workflow_pin == detected, f"workflow pin {workflow_pin} != detected pin {detected}"
    assert dockerfile_pin == detected, f"dockerfile pin {dockerfile_pin} != detected pin {detected}"
    _assert_makefile_runs_the_pinned_runner((repo_root / "Makefile").read_text(encoding="utf-8"), detected)
    _assert_pyproject_tasks_run_the_pinned_runner((repo_root / "pyproject.toml").read_text(encoding="utf-8"), detected)
    assert not hasattr(calibration_format, "LINT_DOCS_PRETTIER"), "calibration_format still defines LINT_DOCS_PRETTIER"
    return detected


_STUB_MAKEFILE = (
    "check-prerequisites:\n"
    '\t@printf "%-32s " "Checking npx (Prettier)..."; \\\n'
    '\techo "Missing: npx not found"; \\\n'
    '\techo "Node/npm is needed only to install the Prettier that scripts/pinned_prettier.py runs."\n'
    "\n"
    "lint-yaml:\n"
    '\t@echo "Validating YAML files with Prettier..."; \\\n'
    '\techo "$$FILES" | xargs python3 scripts/pinned_prettier.py --check >/dev/null\n'
    "\n"
    "lint-md:\n"
    '\t@if [ "$(LINT_TARGET)" = "." ]; then \\\n'
    '\t\tpython3 scripts/pinned_prettier.py --check "**/*.md"; \\\n'
    "\telse \\\n"
    '\t\tpython3 scripts/pinned_prettier.py --check "$(LINT_TARGET)"; \\\n'
    "\tfi\n"
)
_STUB_PYPROJECT = (
    "[tool.taskipy.tasks]\n"
    "lint-docs = 'python scripts/pinned_prettier.py --check \"**/*.md\"'\n"
    "format-docs = 'python scripts/pinned_prettier.py --write \"**/*.md\"'\n"
)


def _write_stub_repo(repo_root: Path, *, workflow_pin: str, dockerfile_pin: str) -> None:
    workflow = repo_root / ".github" / "workflows" / "test-hygiene.yml"
    workflow.parent.mkdir(parents=True, exist_ok=True)
    workflow.write_text(
        f"steps:\n  - name: Install Prettier\n    run: npm install -g --no-audit --no-fund prettier@{workflow_pin}\n",
        encoding="utf-8",
    )
    dockerfile = repo_root / "apps" / "sandbox-executor" / "Dockerfile"
    dockerfile.parent.mkdir(parents=True, exist_ok=True)
    dockerfile.write_text(
        f"FROM python:3.13-slim AS holon-base\n"
        f"RUN npm install -g --no-audit --no-fund prettier@{dockerfile_pin}\n"
        f"FROM holon-base AS agent-codex\n",
        encoding="utf-8",
    )
    (repo_root / "Makefile").write_text(_STUB_MAKEFILE, encoding="utf-8")
    (repo_root / "pyproject.toml").write_text(_STUB_PYPROJECT, encoding="utf-8")


def _rewrite(path: Path, old: str, new: str) -> None:
    text = path.read_text(encoding="utf-8")
    assert old in text, f"{path} does not contain {old!r}"
    path.write_text(text.replace(old, new), encoding="utf-8")


def test_repository_prettier_pins_match_detected_version() -> None:
    assert assert_prettier_pins_consistent(REPO_ROOT) == "3.10.2"


def test_consistency_check_fails_when_dockerfile_pin_drifts(tmp_path: Path) -> None:
    _write_stub_repo(tmp_path, workflow_pin="3.10.2", dockerfile_pin="3.9.0")

    with pytest.raises(AssertionError, match=re.escape("dockerfile pin 3.9.0 != detected pin 3.10.2")):
        assert_prettier_pins_consistent(tmp_path)


def test_consistency_check_fails_when_workflow_pin_drifts_from_detected_pin(tmp_path: Path) -> None:
    _write_stub_repo(tmp_path, workflow_pin="3.10.2", dockerfile_pin="3.9.0")
    earlier = tmp_path / ".github" / "workflows" / "a-lint.yml"
    earlier.write_text("run: npx --yes prettier@3.9.0 --check .\n", encoding="utf-8")

    with pytest.raises(AssertionError, match=re.escape("workflow pin 3.10.2 != detected pin 3.9.0")):
        assert_prettier_pins_consistent(tmp_path)


def test_consistent_stub_repository_passes_with_npx_advisory_text_outside_the_lint_targets(tmp_path: Path) -> None:
    _write_stub_repo(tmp_path, workflow_pin="3.10.2", dockerfile_pin="3.10.2")

    assert assert_prettier_pins_consistent(tmp_path) == "3.10.2"


@pytest.mark.parametrize(
    ("file_name", "pinned_text", "floating_text", "failure"),
    [
        (
            "Makefile",
            'python3 scripts/pinned_prettier.py --check "**/*.md"',
            'npx prettier --check "**/*.md"',
            "Makefile runs Prettier outside scripts/pinned_prettier.py: ['npx prettier']",
        ),
        (
            "Makefile",
            "xargs python3 scripts/pinned_prettier.py --check",
            "xargs npx --yes prettier@3.10.2 --check",
            "Makefile runs Prettier outside scripts/pinned_prettier.py: ['npx --yes prettier@3.10.2']",
        ),
        (
            "Makefile",
            'python3 scripts/pinned_prettier.py --check "$(LINT_TARGET)"',
            'node_modules/.bin/prettier --check "$(LINT_TARGET)"',
            "Makefile runs Prettier outside scripts/pinned_prettier.py: ['prettier --check']",
        ),
        (
            "Makefile",
            'python3 scripts/pinned_prettier.py --check "$(LINT_TARGET)"',
            "true",
            "Makefile lint-md runs the pinned runner 1 time(s), expected 2",
        ),
        (
            "pyproject.toml",
            'python scripts/pinned_prettier.py --check "**/*.md"',
            "npx prettier .",
            "pyproject.toml runs Prettier outside scripts/pinned_prettier.py: ['npx prettier']",
        ),
        (
            "pyproject.toml",
            "python scripts/pinned_prettier.py --write",
            "prettier --write",
            "pyproject.toml runs Prettier outside scripts/pinned_prettier.py: ['prettier --write']",
        ),
        (
            "pyproject.toml",
            "python scripts/pinned_prettier.py --write",
            "uv run python scripts/pinned_prettier.py --write",
            "pyproject.toml format-docs is 'uv run python scripts/pinned_prettier.py --write \"**/*.md\"'",
        ),
    ],
    ids=[
        "makefile-lint-md-bare-npx",
        "makefile-lint-yaml-npx-exact-spec",
        "makefile-lint-md-local-binary",
        "makefile-lint-md-runner-dropped",
        "pyproject-lint-docs-bare-npx",
        "pyproject-format-docs-path-binary",
        "pyproject-format-docs-other-launcher",
    ],
)
def test_consistency_check_fails_when_prettier_runs_outside_the_pinned_runner(
    tmp_path: Path, file_name: str, pinned_text: str, floating_text: str, failure: str
) -> None:
    _write_stub_repo(tmp_path, workflow_pin="3.10.2", dockerfile_pin="3.10.2")
    _rewrite(tmp_path / file_name, pinned_text, floating_text)

    with pytest.raises(AssertionError, match=re.escape(failure)):
        assert_prettier_pins_consistent(tmp_path)


@pytest.mark.parametrize(
    ("file_name", "drifted_line", "named"),
    [
        ("Makefile", "\ninstall-prettier:\n\tnpm install -g prettier@3.9.0\n", "3.9.0"),
        ("Makefile", "\ninstall-prettier:\n\tnpm install -g prettier@latest\n", "latest"),
        ("pyproject.toml", 'install-prettier = "npm install -g prettier@3.9.0"\n', "3.9.0"),
    ],
    ids=["makefile-older-version", "makefile-latest", "pyproject-older-version"],
)
def test_consistency_check_fails_when_a_drifted_prettier_version_is_named(
    tmp_path: Path, file_name: str, drifted_line: str, named: str
) -> None:
    _write_stub_repo(tmp_path, workflow_pin="3.10.2", dockerfile_pin="3.10.2")
    with (tmp_path / file_name).open("a", encoding="utf-8") as stub_file:
        stub_file.write(drifted_line)

    with pytest.raises(AssertionError, match=re.escape(f"{file_name} names prettier@{named}, not the detected pin")):
        assert_prettier_pins_consistent(tmp_path)


def test_consistency_check_accepts_the_detected_pin_named_outside_a_prettier_run(tmp_path: Path) -> None:
    _write_stub_repo(tmp_path, workflow_pin="3.10.2", dockerfile_pin="3.10.2")
    with (tmp_path / "Makefile").open("a", encoding="utf-8") as makefile:
        makefile.write("\ninstall-prettier:\n\tnpm install -g prettier@3.10.2\n")

    assert assert_prettier_pins_consistent(tmp_path) == "3.10.2"


def test_consistency_check_fails_when_the_floating_constant_returns(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_stub_repo(tmp_path, workflow_pin="3.10.2", dockerfile_pin="3.10.2")
    monkeypatch.setattr(calibration_format, "LINT_DOCS_PRETTIER", ("npx", "--yes", "prettier"), raising=False)

    with pytest.raises(AssertionError, match="calibration_format still defines LINT_DOCS_PRETTIER"):
        assert_prettier_pins_consistent(tmp_path)
