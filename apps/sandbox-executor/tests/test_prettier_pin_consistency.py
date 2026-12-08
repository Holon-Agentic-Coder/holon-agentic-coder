from __future__ import annotations

import re
from pathlib import Path

import pytest
from sandbox_executor.calibration_format import detect_pinned_prettier_version

REPO_ROOT = Path(__file__).resolve().parents[3]
_WORKFLOW_INSTALL_PIN = re.compile(r"npm install -g [^\n]*\bprettier@(\d+\.\d+\.\d+)(?:\s|$)")
_DOCKERFILE_INSTALL_PIN = re.compile(
    r"^RUN npm install -g [^\n]*\bprettier@(\d+\.\d+\.\d+)(?:\s|$)",
    flags=re.MULTILINE,
)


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


def assert_prettier_pins_consistent(repo_root: Path) -> str:
    detected = detect_pinned_prettier_version(str(repo_root))
    assert detected is not None, f"no pinned prettier version detected in {repo_root}"
    workflow_pin = _extract_workflow_prettier_pin(repo_root / ".github" / "workflows" / "test-hygiene.yml")
    dockerfile_pin = _extract_dockerfile_prettier_pin(repo_root / "apps" / "sandbox-executor" / "Dockerfile")
    assert workflow_pin == detected, f"workflow pin {workflow_pin} != detected pin {detected}"
    assert dockerfile_pin == detected, f"dockerfile pin {dockerfile_pin} != detected pin {detected}"
    return detected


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
