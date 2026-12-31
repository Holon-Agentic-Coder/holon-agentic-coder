from __future__ import annotations

import argparse
import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from sandbox_executor.cli.commands import _flow_runner_image as runner_image
from sandbox_executor.exit_errors import CliRefusal
from sandbox_executor.preflight_image_commit import ImageCommitCheck
from sandbox_executor.runner_image_check import IMAGE_CONTEXT_DIGEST_LABEL, InstalledImageCheck, RunnerImageCheck

_IMAGE = "holon/agent-claude"
_OLD_SHA = "a" * 40
_NEW_SHA = "b" * 40
_OLD_DIGEST = "sha256:" + "1" * 64
_NEW_DIGEST = "sha256:" + "2" * 64
_STALE = ImageCommitCheck(_IMAGE, _OLD_SHA, _NEW_SHA, build_inputs_changed=True)
_FRESH = ImageCommitCheck(_IMAGE, _NEW_SHA, _NEW_SHA, build_inputs_changed=False)
_INSTALLED_STALE = InstalledImageCheck(
    _IMAGE, "claude", _OLD_DIGEST, _NEW_DIGEST, reason="it was built from other build inputs"
)
_INSTALLED_UNLABELED = InstalledImageCheck(
    _IMAGE, "claude", None, _NEW_DIGEST, reason=f"it has no {IMAGE_CONTEXT_DIGEST_LABEL} label"
)


class _CheckRecord:
    def __init__(self, *results: RunnerImageCheck | None) -> None:
        self.results = list(results)
        self.images: list[str] = []

    def __call__(self, image: str) -> RunnerImageCheck | None:
        self.images.append(image)
        return self.results[len(self.images) - 1]


class _BuildRecord:
    def __init__(self, exit_code: int = 0) -> None:
        self.exit_code = exit_code
        self.calls = 0

    def __call__(self) -> int:
        self.calls += 1
        return self.exit_code


@pytest.fixture(autouse=True)
def without_skip_preflight_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("HOLON_SKIP_PREFLIGHT", raising=False)


def _args(**overrides: Any) -> argparse.Namespace:
    values: dict[str, Any] = {"dry_run": False, "skip_preflight": False, "from_stage": None}
    values.update(overrides)
    return argparse.Namespace(**values)


def _refresh(
    *results: RunnerImageCheck | None, args: argparse.Namespace | None = None, context: Any = None
) -> tuple[_CheckRecord, _BuildRecord]:
    check, build = _CheckRecord(*results), _BuildRecord()
    runner_image.refresh_stale_runner_image(args or _args(), context, "claude-agent", check=check, build=build)
    return check, build


@pytest.mark.parametrize(
    ("args", "context", "env"),
    [
        (_args(dry_run=True), None, None),
        (_args(), SimpleNamespace(dry_run=True), None),
        (_args(skip_preflight=True), None, None),
        (_args(), None, "1"),
        (_args(from_stage="calibrate"), None, None),
    ],
    ids=["args-dry-run", "context-dry-run", "skip-preflight", "skip-preflight-env", "agentless-resume"],
)
def test_dry_run_skip_preflight_and_agentless_resume_never_check(
    monkeypatch: pytest.MonkeyPatch, args: argparse.Namespace, context: Any, env: str | None
) -> None:
    if env is not None:
        monkeypatch.setenv("HOLON_SKIP_PREFLIGHT", env)
    check, build = _refresh(_STALE, args=args, context=context)
    assert check.images == []
    assert build.calls == 0


def test_a_fresh_image_is_not_rebuilt() -> None:
    check, build = _refresh(_FRESH)
    assert check.images == [_IMAGE]
    assert build.calls == 0


def test_an_uninspectable_image_is_left_to_preflight() -> None:
    _, build = _refresh(None)
    assert build.calls == 0


def test_a_stale_image_is_rebuilt_once_before_the_first_stage() -> None:
    check, build = _refresh(_STALE, _FRESH)
    assert build.calls == 1
    assert check.images == [_IMAGE, _IMAGE]


def test_a_stale_image_after_the_rebuild_is_refused_naming_the_image() -> None:
    check, build = _CheckRecord(_STALE, _STALE), _BuildRecord()
    with pytest.raises(CliRefusal) as refused:
        runner_image.refresh_stale_runner_image(_args(), None, "claude-agent", check=check, build=build)
    assert f"runner image {_IMAGE} is still stale after one rebuild" in refused.value.message
    assert build.calls == 1


def test_a_failed_build_is_refused_naming_the_exit_code() -> None:
    check, build = _CheckRecord(_STALE, _FRESH), _BuildRecord(exit_code=2)
    with pytest.raises(CliRefusal) as refused:
        runner_image.refresh_stale_runner_image(_args(), None, "claude-agent", check=check, build=build)
    assert "exit code 2" in refused.value.message
    assert _IMAGE in refused.value.message
    assert check.images == [_IMAGE]


def test_a_runner_without_an_image_is_skipped(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(runner_image, "AGENT_IMAGE_MAPPING", {})
    check, build = _refresh(_STALE)
    assert check.images == []
    assert build.calls == 0


def test_rebuild_runner_images_returns_minus_one_when_the_script_is_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runs: list[object] = []
    monkeypatch.setattr(runner_image, "ENGINE_SOURCE_DIR", tmp_path)
    monkeypatch.setattr(runner_image.subprocess, "run", lambda *args, **kwargs: runs.append(args))
    assert runner_image.rebuild_runner_images() == -1
    assert runs == []


@pytest.mark.parametrize("failure", [subprocess.TimeoutExpired(["bash"], 3600), OSError("no bash")])
def test_rebuild_runner_images_returns_minus_one_when_the_build_cannot_finish(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: Exception
) -> None:
    (tmp_path / "build_all_images.sh").write_text("exit 0\n", encoding="utf-8")
    monkeypatch.setattr(runner_image, "ENGINE_SOURCE_DIR", tmp_path)

    def fail(*args: Any, **kwargs: Any) -> Any:
        raise failure

    monkeypatch.setattr(runner_image.subprocess, "run", fail)
    assert runner_image.rebuild_runner_images() == -1


def test_rebuild_runner_images_returns_the_build_exit_code(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    script = tmp_path / "build_all_images.sh"
    script.write_text("exit 0\n", encoding="utf-8")
    runs: list[list[str]] = []
    monkeypatch.setattr(runner_image, "ENGINE_SOURCE_DIR", tmp_path)

    def record(command: list[str], **kwargs: Any) -> Any:
        runs.append(command)
        return subprocess.CompletedProcess(command, 3)

    monkeypatch.setattr(runner_image.subprocess, "run", record)
    assert runner_image.rebuild_runner_images() == 3
    assert runs == [["bash", str(script)]]


@pytest.mark.parametrize(
    ("stale_check", "expected_image_value"),
    [(_INSTALLED_STALE, _OLD_DIGEST), (_INSTALLED_UNLABELED, "none")],
    ids=["mismatched-digest", "missing-digest"],
)
def test_installed_stale_image_refuses_without_building(
    stale_check: InstalledImageCheck, expected_image_value: str
) -> None:
    check, build = _CheckRecord(stale_check), _BuildRecord()
    with pytest.raises(CliRefusal) as refused:
        runner_image.refresh_stale_runner_image(_args(), None, "claude-agent", check=check, build=build)
    message = refused.value.message
    assert build.calls == 0
    assert check.images == [_IMAGE]
    assert _IMAGE in message
    assert expected_image_value in message
    assert _NEW_DIGEST in message
    assert "holon setup --agent claude" in message
    assert "build_all_images.sh" not in message
    assert "make build-images" not in message


@pytest.mark.parametrize(
    ("args", "env"),
    [(_args(dry_run=True), None), (_args(skip_preflight=True), None), (_args(), "1")],
    ids=["dry-run", "skip-preflight", "skip-preflight-env"],
)
def test_installed_stale_image_respects_skip_preflight_and_dry_run(
    monkeypatch: pytest.MonkeyPatch, args: argparse.Namespace, env: str | None
) -> None:
    if env is not None:
        monkeypatch.setenv("HOLON_SKIP_PREFLIGHT", env)
    check, build = _refresh(_INSTALLED_STALE, args=args)
    assert check.images == []
    assert build.calls == 0
