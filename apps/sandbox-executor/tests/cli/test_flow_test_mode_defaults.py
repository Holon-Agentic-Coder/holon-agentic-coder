from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest
from sandbox_executor.cli import main
from sandbox_executor.flow import FlowContext

pytestmark = pytest.mark.usefixtures("feature_worktree_cwd")


@pytest.fixture(autouse=True)
def _default_holon_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOLON_AGENT", "antigravity-agent")
    monkeypatch.setenv("HOLON_MODEL", "gemini-3.8-flash-medium")


def _write_json(path: Path, payload: dict[str, object]) -> str:
    path.write_text(json.dumps(payload), encoding="utf-8")
    return str(path)


def _captured_context(monkeypatch: pytest.MonkeyPatch, argv: list[str]) -> FlowContext:
    captured: list[FlowContext] = []

    def fake_pipeline(*, context: FlowContext, **_kwargs: object) -> dict[str, str]:
        captured.append(context)
        return {"status": "ok"}

    monkeypatch.setattr("sandbox_executor.cli.run_flow_pipeline", fake_pipeline)
    monkeypatch.setattr(sys, "argv", ["holon", "flow", *argv])
    with pytest.raises(SystemExit) as exc_info:
        main()
    assert exc_info.value.code == 0
    assert len(captured) == 1
    return captured[0]


def test_bare_flow_context_keeps_false_defaults_while_cli_defaults_to_targeted(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    bare = FlowContext(token_reduce=False)
    assert (bare.targeted_execute_tests, bare.targeted_review_tests) == (False, False)

    intent_file = _write_json(tmp_path / "intent.json", {"slug": "cli-defaults"})
    context = _captured_context(monkeypatch, [intent_file])

    assert (context.targeted_execute_tests, context.targeted_review_tests) == (True, True)
    assert sum("Test mode (execute): targeted (source: default)." in line for line in context.logs) == 1
    assert sum("Test mode (review): targeted (source: default)." in line for line in context.logs) == 1


@pytest.mark.parametrize(
    ("flags", "expected_modes", "expected_sources"),
    [
        ([], (True, True), ("default", "default")),
        (["--targeted-execute-tests"], (True, True), ("switch", "default")),
        (["--targeted-review-tests"], (True, True), ("default", "switch")),
        (["--targeted-execute-tests", "--targeted-review-tests"], (True, True), ("switch", "switch")),
        (["--full-execute-tests"], (False, True), ("switch", "default")),
        (["--full-review-tests"], (True, False), ("default", "switch")),
        (["--full-execute-tests", "--full-review-tests"], (False, False), ("switch", "switch")),
        (["--targeted-execute-tests", "--full-review-tests"], (True, False), ("switch", "switch")),
        (["--full-execute-tests", "--targeted-review-tests"], (False, True), ("switch", "switch")),
    ],
)
def test_all_stage_test_switch_combinations_and_log_sources(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    flags: list[str],
    expected_modes: tuple[bool, bool],
    expected_sources: tuple[str, str],
) -> None:
    intent_file = _write_json(tmp_path / "intent.json", {"slug": "switch-matrix"})

    context = _captured_context(monkeypatch, [intent_file, *flags])

    assert (context.targeted_execute_tests, context.targeted_review_tests) == expected_modes
    exec_label = "targeted" if expected_modes[0] else "full"
    review_label = "targeted" if expected_modes[1] else "full"
    exec_line = f"Test mode (execute): {exec_label} (source: {expected_sources[0]})."
    review_line = f"Test mode (review): {review_label} (source: {expected_sources[1]})."
    assert sum(exec_line in line for line in context.logs) == 1
    assert sum(review_line in line for line in context.logs) == 1


@pytest.mark.parametrize(
    "conflicting_flags",
    [
        ["--targeted-execute-tests", "--full-execute-tests"],
        ["--full-execute-tests", "--targeted-execute-tests"],
        ["--targeted-review-tests", "--full-review-tests"],
        ["--full-review-tests", "--targeted-review-tests"],
    ],
)
def test_naming_both_switches_for_one_stage_is_refused(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
    conflicting_flags: list[str],
) -> None:
    intent_file = _write_json(tmp_path / "intent.json", {"slug": "conflict"})
    monkeypatch.setattr(sys, "argv", ["holon", "flow", intent_file, *conflicting_flags])

    with pytest.raises(SystemExit) as exc_info:
        main()

    assert exc_info.value.code == 2
    assert "not allowed with argument" in capsys.readouterr().err


@pytest.mark.parametrize(
    "case",
    [
        ((True, True), [], (True, True), ("checkpoint", "checkpoint")),
        ((False, False), [], (False, False), ("checkpoint", "checkpoint")),
        ((True, False), [], (True, False), ("checkpoint", "checkpoint")),
        ((False, False), ["--targeted-execute-tests"], (True, False), ("switch", "checkpoint")),
        ((True, True), ["--full-review-tests"], (True, False), ("checkpoint", "switch")),
        ((True, True), ["--full-execute-tests", "--full-review-tests"], (False, False), ("switch", "switch")),
    ],
)
def test_resume_keeps_checkpoint_mode_unless_overridden_by_a_switch(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    case: tuple[tuple[bool, bool], list[str], tuple[bool, bool], tuple[str, str]],
) -> None:
    stored_modes, flags, expected_modes, expected_sources = case
    subprocess.run(["git", "init", "-q", "-b", "feature-x", str(tmp_path)], check=True, capture_output=True)
    stored = FlowContext(
        target_worktree=str(tmp_path),
        intent_data={"slug": "resume-modes"},
        targeted_execute_tests=stored_modes[0],
        targeted_review_tests=stored_modes[1],
    )
    checkpoint_file = _write_json(
        tmp_path / "checkpoint.json", {"context": stored.to_dict(), "current_stage": "execute"}
    )

    context = _captured_context(monkeypatch, ["--checkpoint", checkpoint_file, *flags])

    assert (context.targeted_execute_tests, context.targeted_review_tests) == expected_modes
    exec_label = "targeted" if expected_modes[0] else "full"
    review_label = "targeted" if expected_modes[1] else "full"
    exec_line = f"Test mode (execute): {exec_label} (source: {expected_sources[0]})."
    review_line = f"Test mode (review): {review_label} (source: {expected_sources[1]})."
    assert sum(exec_line in line for line in context.logs) == 1
    assert sum(review_line in line for line in context.logs) == 1


def test_resume_from_pre_change_checkpoint_without_mode_fields_stays_in_full_mode(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    subprocess.run(["git", "init", "-q", "-b", "feature-x", str(tmp_path)], check=True, capture_output=True)
    stored = FlowContext(target_worktree=str(tmp_path), intent_data={"slug": "legacy-resume"}).to_dict()
    stored.pop("targeted_execute_tests", None)
    stored.pop("targeted_review_tests", None)
    checkpoint_file = _write_json(tmp_path / "checkpoint.json", {"context": stored, "current_stage": "review"})

    context = _captured_context(monkeypatch, ["--checkpoint", checkpoint_file])

    assert (context.targeted_execute_tests, context.targeted_review_tests) == (False, False)
    assert sum("Test mode (execute): full (source: checkpoint)." in line for line in context.logs) == 1
    assert sum("Test mode (review): full (source: checkpoint)." in line for line in context.logs) == 1


@pytest.mark.parametrize(
    ("extra_flags", "expected_active", "expect_inactive_log"),
    [
        ([], False, True),
        (["--full-execute-tests"], False, True),
        (["--full-review-tests"], False, True),
        (["--full-execute-tests", "--full-review-tests"], True, False),
    ],
)
def test_background_measurement_stays_inactive_unless_both_stages_use_full_mode(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    extra_flags: list[str],
    expected_active: bool,
    expect_inactive_log: bool,
) -> None:
    intent_file = _write_json(tmp_path / "intent.json", {"slug": "bg-mode"})

    context = _captured_context(monkeypatch, [intent_file, "--background-test-measurement", *extra_flags])

    assert context.background_test_measurement is True
    assert context.background_measurement_active() is expected_active
    logged_inactive = any("--full-execute-tests and --full-review-tests" in line for line in context.logs)
    assert logged_inactive is expect_inactive_log
