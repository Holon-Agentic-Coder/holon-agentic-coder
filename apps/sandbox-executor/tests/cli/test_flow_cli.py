from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest
from sandbox_executor.cli import main
from sandbox_executor.cli.commands._flow_measurement_options import add_background_measurement_option
from sandbox_executor.cli.commands._flow_targeted_options import add_targeted_test_options
from sandbox_executor.flow import SKIP_PUSH_DISPATCH_ERROR, FlowContext, FlowStage, StageResult, StageStatus
from sandbox_executor.review_convergence import DEFAULT_MAX_REVIEW_ITERATIONS

from tests.leak_assertions import assert_no_fragment, make_probe

pytestmark = pytest.mark.usefixtures("feature_worktree_cwd")


@pytest.fixture(autouse=True)
def _default_holon_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOLON_AGENT", "antigravity-agent")
    monkeypatch.setenv("HOLON_MODEL", "gemini-3.8-flash-medium")


def _reset_env(monkeypatch: pytest.MonkeyPatch, values: dict[str, str]) -> None:
    for key in list(os.environ):
        monkeypatch.delenv(key, raising=False)
    for key, value in values.items():
        monkeypatch.setenv(key, value)


def _write_json(path: Path, payload: dict[str, object]) -> str:
    path.write_text(json.dumps(payload), encoding="utf-8")
    return str(path)


def _assert_flow_fails_fast(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    argv: list[str],
    expected_error: str,
) -> None:
    _reset_env(monkeypatch, {"HOLON_IN_SANDBOX": "1"})
    monkeypatch.setattr(sys, "argv", argv)
    with pytest.raises(SystemExit) as exc_info:
        main()
    assert exc_info.value.code == 1
    assert expected_error in capsys.readouterr().err


def test_flow_fails_fast_without_agent_or_model(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    intent_file = _write_json(tmp_path / "intent.json", {"slug": "test", "goal": "test"})
    _assert_flow_fails_fast(monkeypatch, capsys, ["holon", "flow", intent_file], "Agent runner is mandatory")
    _assert_flow_fails_fast(
        monkeypatch,
        capsys,
        ["holon", "flow", intent_file, "--agent", "antigravity-agent"],
        "Model is mandatory",
    )


def test_flow_rejects_the_removed_skip_review_flag(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    intent_file = _write_json(tmp_path / "intent.json", {"slug": "test-skip-rev"})
    pipeline_calls: list[object] = []
    dispatch_calls: list[object] = []
    monkeypatch.setattr(
        "sandbox_executor.cli.run_flow_pipeline", lambda *args, **kwargs: pipeline_calls.append((args, kwargs))
    )
    monkeypatch.setattr(
        "sandbox_executor.cli.dispatch_role_agent", lambda *args, **kwargs: dispatch_calls.append((args, kwargs))
    )
    monkeypatch.setattr(sys, "argv", ["holon", "flow", intent_file, "--skip-review"])

    with pytest.raises(SystemExit) as exc_info:
        main()
    assert exc_info.value.code == 2
    assert "unrecognized arguments: --skip-review" in capsys.readouterr().err
    assert not pipeline_calls
    assert not dispatch_calls


def test_flow_skip_calibrate_flag(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    intent_file = _write_json(tmp_path / "intent.json", {"slug": "test-skip-cal"})
    captured: list[FlowContext] = []

    def fake_pipeline(*, context: FlowContext, **_kwargs: object) -> dict[str, str]:
        captured.append(context)
        return {"status": "ok"}

    monkeypatch.setattr("sandbox_executor.cli.run_flow_pipeline", fake_pipeline)
    monkeypatch.setattr(sys, "argv", ["holon", "flow", intent_file, "--skip-calibrate"])

    with pytest.raises(SystemExit) as exc_info:
        main()
    assert exc_info.value.code == 0
    assert len(captured) == 1
    assert captured[0].skip_calibrate is True
    assert captured[0].auto_calibrate is False


def _captured_flow_context(monkeypatch: pytest.MonkeyPatch, argv: list[str]) -> FlowContext:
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


@pytest.mark.parametrize(
    ("flags", "expected"),
    [
        ([], (True, True)),
        (["--targeted-execute-tests"], (True, True)),
        (["--targeted-review-tests"], (True, True)),
        (["--full-execute-tests"], (False, True)),
        (["--full-review-tests"], (True, False)),
        (["--full-execute-tests", "--full-review-tests"], (False, False)),
    ],
)
def test_flow_targeted_test_flags_are_independent_and_default_on(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, flags: list[str], expected: tuple[bool, bool]
) -> None:
    intent_file = _write_json(tmp_path / "intent.json", {"slug": "test-targeted"})

    context = _captured_flow_context(monkeypatch, [intent_file, *flags])

    assert (context.targeted_execute_tests, context.targeted_review_tests) == expected
    assert context.targeted_tests_for(FlowStage.EXECUTE) is expected[0]
    assert context.targeted_tests_for("review") is expected[1]
    assert context.targeted_tests_for(FlowStage.CALIBRATE) is (expected[0] or expected[1])


def test_targeted_test_switches_round_trip_through_the_checkpoint() -> None:
    context = FlowContext(token_reduce=False, targeted_execute_tests=True, targeted_review_tests=True)

    stored = context.to_dict()
    restored = FlowContext.from_dict(stored)

    assert (stored["targeted_execute_tests"], stored["targeted_review_tests"]) == (True, True)
    assert (restored.targeted_execute_tests, restored.targeted_review_tests) == (True, True)


def test_checkpoint_without_the_targeted_test_switches_loads_with_both_off() -> None:
    stored = FlowContext(token_reduce=False).to_dict()
    del stored["targeted_execute_tests"], stored["targeted_review_tests"]

    restored = FlowContext.from_dict(stored)
    not_boolean = FlowContext.from_dict({**stored, "targeted_execute_tests": "yes", "targeted_review_tests": 1})

    assert (restored.targeted_execute_tests, restored.targeted_review_tests) == (False, False)
    assert (not_boolean.targeted_execute_tests, not_boolean.targeted_review_tests) == (False, False)


def test_resume_applies_the_given_targeted_switch_and_keeps_the_stored_one(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    subprocess.run(["git", "init", "-q", "-b", "feature-x", str(tmp_path)], check=True, capture_output=True)
    stored = FlowContext(target_worktree=str(tmp_path), intent_data={"slug": "test-resume"}, targeted_review_tests=True)
    checkpoint_file = _write_json(
        tmp_path / "checkpoint.json", {"context": stored.to_dict(), "current_stage": "execute"}
    )

    context = _captured_flow_context(monkeypatch, ["--checkpoint", checkpoint_file, "--targeted-execute-tests"])

    assert (context.targeted_execute_tests, context.targeted_review_tests) == (True, True)
    assert not any("Resume dropped the stored targeted_review_tests" in line for line in context.logs)


@pytest.mark.parametrize(("flags", "expected"), [([], False), (["--background-test-measurement"], True)])
def test_flow_background_test_measurement_flag_defaults_off(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, flags: list[str], expected: bool
) -> None:
    intent_file = _write_json(tmp_path / "intent.json", {"slug": "test-background"})

    context = _captured_flow_context(monkeypatch, [intent_file, *flags])

    assert context.background_test_measurement is expected
    assert FlowContext.from_dict(context.to_dict()).background_test_measurement is expected


def test_resume_keeps_the_stored_background_test_measurement_switch(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    subprocess.run(["git", "init", "-q", "-b", "feature-x", str(tmp_path)], check=True, capture_output=True)
    stored = FlowContext(target_worktree=str(tmp_path), intent_data={"slug": "test-resume"})
    stored.background_test_measurement = True
    checkpoint_file = _write_json(
        tmp_path / "checkpoint.json", {"context": stored.to_dict(), "current_stage": "execute"}
    )

    context = _captured_flow_context(monkeypatch, ["--checkpoint", checkpoint_file])

    assert context.background_test_measurement is True


def test_readme_flow_section_documents_the_registered_background_switch() -> None:
    parser = argparse.ArgumentParser()
    add_background_measurement_option(parser, "")
    registered = {option for action in parser._actions for option in action.option_strings if "background" in option}
    readme = (Path(__file__).resolve().parents[2] / "README.md").read_text(encoding="utf-8")
    flow_section = readme.split("### `holon flow`\n", 1)[1].split("\n### ", 1)[0]

    assert registered == {"--background-test-measurement"}
    assert set(re.findall(r"--background-[a-z-]+", flow_section)) == registered


def test_readme_flow_section_documents_exactly_the_registered_targeted_switches() -> None:
    parser = argparse.ArgumentParser()
    add_targeted_test_options(parser, "")
    registered = {option for action in parser._actions for option in action.option_strings if "targeted" in option}
    readme = (Path(__file__).resolve().parents[2] / "README.md").read_text(encoding="utf-8")
    flow_section = " ".join(readme.split("### `holon flow`\n", 1)[1].split("\n### ", 1)[0].split())

    assert registered == {"--targeted-execute-tests", "--targeted-review-tests"}
    assert set(re.findall(r"--targeted-[a-z-]+", flow_section)) == registered
    assert "Merge-request CI stays the full-suite gate" in flow_section
    assert "never a pass and never falls back to the full suite" in flow_section


def test_flow_max_review_iterations_flag(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    intent_file = _write_json(tmp_path / "intent.json", {"slug": "test-max-iter"})
    captured: list[FlowContext] = []

    def fake_pipeline(*, context: FlowContext, **_kwargs: object) -> dict[str, str]:
        captured.append(context)
        return {"status": "ok"}

    monkeypatch.setattr("sandbox_executor.cli.run_flow_pipeline", fake_pipeline)
    monkeypatch.setattr(sys, "argv", ["holon", "flow", intent_file, "--max-review-iterations", "5"])

    with pytest.raises(SystemExit) as exc_info:
        main()
    assert exc_info.value.code == 0
    assert len(captured) == 1
    assert captured[0].max_review_iterations == 5


def test_flow_without_max_review_iterations_uses_the_documented_default(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    intent_file = _write_json(tmp_path / "intent.json", {"slug": "test-default-iter"})
    captured: list[FlowContext] = []

    def fake_pipeline(*, context: FlowContext, **_kwargs: object) -> dict[str, str]:
        captured.append(context)
        return {"status": "ok"}

    monkeypatch.setattr("sandbox_executor.cli.run_flow_pipeline", fake_pipeline)
    monkeypatch.setattr(sys, "argv", ["holon", "flow", intent_file])

    with pytest.raises(SystemExit) as exc_info:
        main()
    assert exc_info.value.code == 0
    assert len(captured) == 1
    assert captured[0].max_review_iterations == 25 == DEFAULT_MAX_REVIEW_ITERATIONS


def test_flow_help_shows_the_max_review_iterations_default(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(sys, "argv", ["holon", "flow", "--help"])

    with pytest.raises(SystemExit) as exc_info:
        main()
    assert exc_info.value.code == 0
    help_text = " ".join(capsys.readouterr().out.split())
    assert "--max-review-iterations" in help_text
    assert "default: 25" in help_text


def test_flow_skip_push_rejected_outside_dry_run_for_any_resume(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    intent_file = _write_json(tmp_path / "intent.json", {"slug": "test-skip-push", "goal": "g"})
    ckpt_ctx = FlowContext(target_worktree=str(tmp_path), intent_data={"slug": "cp"}, dry_run=True, skip_push=True)
    checkpoint_file = _write_json(
        tmp_path / "checkpoint.json",
        {"context": ckpt_ctx.to_dict(), "current_stage": "calibrate"},
    )

    argvs = [
        ["holon", "flow", intent_file, "--skip-push"],
        ["holon", "flow", intent_file, "--skip-push", "--from-stage", "review"],
        ["holon", "flow", intent_file, "--skip-push", "--from-stage", "calibrate"],
        # why: a checkpoint that recorded a dry run must not stand in for --dry-run on resume
        ["holon", "flow", "--checkpoint", checkpoint_file, "--skip-push"],
    ]
    pipeline_calls: list[object] = []
    preflight_calls: list[object] = []
    monkeypatch.setattr(
        "sandbox_executor.cli.run_flow_pipeline", lambda *args, **kwargs: pipeline_calls.append((args, kwargs))
    )
    monkeypatch.setattr(
        "sandbox_executor.cli.preflight_gate", lambda *args, **kwargs: preflight_calls.append((args, kwargs))
    )
    for argv in argvs:
        pipeline_calls.clear()
        preflight_calls.clear()
        monkeypatch.setattr(sys, "argv", argv)
        with pytest.raises(SystemExit) as exc_info:
            main()
        assert exc_info.value.code == 1
        assert SKIP_PUSH_DISPATCH_ERROR in capsys.readouterr().err
        assert not pipeline_calls
        assert not preflight_calls


def test_flow_skip_push_accepted_with_dry_run_resume(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    intent_file = _write_json(tmp_path / "intent.json", {"slug": "test-skip-push-dry", "goal": "g"})
    captured: list[FlowContext] = []

    def fake_pipeline(*, context: FlowContext, **_kwargs: object) -> dict[str, str]:
        captured.append(context)
        return {"status": "ok"}

    monkeypatch.setattr("sandbox_executor.cli.run_flow_pipeline", fake_pipeline)
    monkeypatch.setattr(
        sys, "argv", ["holon", "flow", intent_file, "--dry-run", "--skip-push", "--from-stage", "calibrate"]
    )

    with pytest.raises(SystemExit) as exc_info:
        main()
    assert exc_info.value.code == 0
    assert len(captured) == 1
    assert captured[0].skip_push is True


def test_flow_invalid_max_review_iterations(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    intent_file = _write_json(tmp_path / "intent.json", {"slug": "test-invalid-iter"})
    for invalid_val in ("0", "-1"):
        monkeypatch.setattr(sys, "argv", ["holon", "flow", intent_file, "--max-review-iterations", invalid_val])
        with pytest.raises(SystemExit) as exc_info:
            main()
        assert exc_info.value.code == 1
        assert "--max-review-iterations must be at least 1" in capsys.readouterr().err


def test_flow_token_reduce_and_mitm_web_flags(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    intent_file = _write_json(tmp_path / "intent.json", {"slug": "test-mitm"})
    captured: list[FlowContext] = []

    def fake_pipeline(*, context: FlowContext, **_kwargs: object) -> dict[str, str]:
        captured.append(context)
        return {"status": "ok"}

    monkeypatch.setattr("sandbox_executor.cli.run_flow_pipeline", fake_pipeline)
    monkeypatch.setattr(sys, "argv", ["holon", "flow", intent_file, "--token-reduce", "--mitm-web"])
    with pytest.raises(SystemExit) as exc_info:
        main()
    assert exc_info.value.code == 0
    assert len(captured) == 1
    assert captured[0].token_reduce is True
    assert captured[0].mitm_web is True

    # why: --mitm-web alone enables token_reduce, because the dashboard needs the token-reduce proxy
    captured.clear()
    monkeypatch.setattr(sys, "argv", ["holon", "flow", intent_file, "--mitm-web"])
    with pytest.raises(SystemExit) as exc_info:
        main()
    assert exc_info.value.code == 0
    assert len(captured) == 1
    assert captured[0].token_reduce is True
    assert captured[0].mitm_web is True


def test_flow_combined_flags(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    intent_file = _write_json(tmp_path / "intent.json", {"slug": "test-combined"})
    captured: list[FlowContext] = []

    def fake_pipeline(*, context: FlowContext, **_kwargs: object) -> dict[str, str]:
        captured.append(context)
        return {"status": "ok"}

    monkeypatch.setattr("sandbox_executor.cli.run_flow_pipeline", fake_pipeline)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "holon",
            "flow",
            intent_file,
            "--dry-run",
            "--skip-calibrate",
            "--max-review-iterations",
            "4",
            "--token-reduce",
            "--mitm-web",
        ],
    )
    with pytest.raises(SystemExit) as exc_info:
        main()
    assert exc_info.value.code == 0
    assert len(captured) == 1
    ctx = captured[0]
    assert ctx.dry_run is True
    assert ctx.skip_calibrate is True
    assert ctx.auto_calibrate is False
    assert ctx.max_review_iterations == 4
    assert ctx.token_reduce is True
    assert ctx.mitm_web is True


def test_flow_json_output_with_skipped_stages(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    intent_file = _write_json(tmp_path / "intent.json", {"slug": "test-json"})

    def fake_run(context: FlowContext, **_kwargs: object) -> dict[str, object]:
        context.stage_results["calibrate"] = StageResult(
            stage=FlowStage.CALIBRATE,
            status=StageStatus.SKIPPED,
            payload={"skipped_by_flag": True},
        )
        return context.to_dict()

    monkeypatch.setattr("sandbox_executor.cli.run_flow_pipeline", fake_run)
    monkeypatch.setattr(sys, "argv", ["holon", "flow", intent_file, "--skip-calibrate", "--json"])

    with pytest.raises(SystemExit) as exc_info:
        main()
    assert exc_info.value.code == 0
    parsed = json.loads(capsys.readouterr().out)
    assert parsed["stage_results"]["calibrate"]["status"] == "skipped"
    assert "skip_review" not in parsed
    assert parsed["skip_calibrate"] is True


def test_flow_summary_lists_merged_child_prs_and_the_combined_pr(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    intent_file = _write_json(tmp_path / "intent.json", {"slug": "test-decomposed"})

    def fake_run(context: FlowContext, **_kwargs: object) -> dict[str, object]:
        context.stage_results["execute"] = StageResult(
            stage=FlowStage.EXECUTE,
            status=StageStatus.SUCCESS,
            payload={
                "decomposed": True,
                "plan_branch": "I-1-parent/P-2/_",
                "execution_branch": "I-1-parent/P-2/E-3/_",
                "parent_target_branch": "main",
                "children": [
                    {"slug": "add-the-parser", "pr_url": "https://example.test/pull/7", "merged": True},
                    {
                        "slug": "add-the-cli-flag",
                        "execution_branch": "I-2-add-the-cli-flag/P-2/E-2/_",
                        "status": "skipped",
                    },
                ],
            },
        )
        return context.to_dict()

    monkeypatch.setattr("sandbox_executor.cli.run_flow_pipeline", fake_run)
    monkeypatch.setattr(sys, "argv", ["holon", "flow", intent_file])

    with pytest.raises(SystemExit) as exc_info:
        main()
    assert exc_info.value.code == 0
    output = capsys.readouterr().out
    assert (
        "\nDecomposed into 2 sub-intent(s); each child PR was merged into 'I-1-parent/P-2/_':\n"
        "  1. add-the-parser: https://example.test/pull/7 (merged into 'I-1-parent/P-2/_')\n" in output
    )
    assert "2. add-the-cli-flag: I-2-add-the-cli-flag/P-2/E-2/_ (skipped)" in output
    assert (
        "Combined PR: Stage 4 raises and reviews 'I-1-parent/P-2/E-3/_' (with 'I-1-parent/P-2/_' merged "
        "in) into 'main'.\n\n" in output
    )


def test_flow_exit_code_on_failure_vs_success(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    intent_file = _write_json(tmp_path / "intent.json", {"slug": "test-exit-code"})

    def failing_run(context: FlowContext, **_kwargs: object) -> dict[str, object]:
        context.stage_results["intent"] = StageResult(
            stage=FlowStage.INTENT,
            status=StageStatus.FAILED,
            error="Stage failed intentionally",
        )
        return context.to_dict()

    monkeypatch.setattr("sandbox_executor.cli.run_flow_pipeline", failing_run)
    monkeypatch.setattr(sys, "argv", ["holon", "flow", intent_file])

    with pytest.raises(SystemExit) as exc_info:
        main()
    assert exc_info.value.code == 1


def test_flow_checkpoint_resumption_flag_overrides(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    subprocess.run(["git", "init", "-q", "-b", "feature-x", str(tmp_path)], check=True, capture_output=True)
    orig_ctx = FlowContext(
        target_worktree=str(tmp_path),
        intent_data={"slug": "test-resume"},
        skip_calibrate=False,
        max_review_iterations=5,
    )
    checkpoint_file = _write_json(
        tmp_path / "checkpoint.json",
        {"context": orig_ctx.to_dict(), "current_stage": "execute"},
    )
    captured: list[FlowContext] = []

    def fake_pipeline(*, context: FlowContext, **_kwargs: object) -> dict[str, str]:
        captured.append(context)
        return {"status": "ok"}

    monkeypatch.setattr("sandbox_executor.cli.run_flow_pipeline", fake_pipeline)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "holon",
            "flow",
            "--checkpoint",
            checkpoint_file,
            "--skip-calibrate",
            "--max-review-iterations",
            "10",
            "--mitm-web",
        ],
    )

    with pytest.raises(SystemExit) as exc_info:
        main()
    assert exc_info.value.code == 0
    assert len(captured) == 1
    ctx = captured[0]
    assert ctx.skip_calibrate is True
    assert ctx.auto_calibrate is False
    assert ctx.max_review_iterations == 10
    assert ctx.token_reduce is True
    assert ctx.mitm_web is True


def test_review_loop_cli_subcommand_registration(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(sys, "argv", ["holon", "--help"])
    with pytest.raises(SystemExit) as exc_info:
        main()
    assert exc_info.value.code == 0
    assert "review-loop" in capsys.readouterr().out


def test_review_loop_cli_argument_parsing(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: list[object] = []

    def fake_runner(args: object, **_kwargs: object) -> int:
        captured.append(args)
        return 0

    monkeypatch.setattr("sandbox_executor.cli.detect_holon_coherence", lambda *_args, **_kwargs: False)
    monkeypatch.setattr("sandbox_executor.flow.run_review_loop_cli", fake_runner)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "holon",
            "review-loop",
            "my-exec-branch",
            "--max-iterations",
            "15",
            "--ensemble-size",
            "2",
            "--dry-run",
        ],
    )

    with pytest.raises(SystemExit) as exc_info:
        main()
    assert exc_info.value.code == 0
    assert len(captured) == 1
    call_args = captured[0]
    assert call_args.command == "review-loop"
    assert call_args.target == "my-exec-branch"
    assert call_args.max_iterations == 15
    assert call_args.ensemble_size == 2
    assert call_args.dry_run is True


def test_review_loop_cli_alias_invocations(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("sandbox_executor.cli.detect_holon_coherence", lambda *_args, **_kwargs: False)
    for alias in ("review", "pr-review-loop"):
        captured: list[object] = []

        def fake_runner(args: object, _captured: list[object] = captured, **_kwargs: object) -> int:
            _captured.append(args)
            return 0

        monkeypatch.setattr("sandbox_executor.flow.run_review_loop_cli", fake_runner)
        monkeypatch.setattr(sys, "argv", ["holon", alias, "branch-123", "--local"])
        with pytest.raises(SystemExit) as exc_info:
            main()
        assert exc_info.value.code == 0
        assert len(captured) == 1
        assert captured[0].target == "branch-123"


def test_review_loop_cli_validation(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    runner_calls: list[object] = []
    monkeypatch.setattr(
        "sandbox_executor.flow.run_review_loop_cli", lambda *args, **kwargs: runner_calls.append((args, kwargs))
    )
    for invalid_arg in (["--max-iterations", "0"], ["--ensemble-size", "0"]):
        runner_calls.clear()
        monkeypatch.setattr(sys, "argv", ["holon", "review-loop", "target-branch", *invalid_arg])
        with pytest.raises(SystemExit) as exc_info:
            main()
        assert exc_info.value.code == 1
        assert not runner_calls
        assert "Error:" in capsys.readouterr().err


def test_review_loop_local_exits_one_when_not_approved(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    fake_result = {
        "target": "my-branch",
        "consensus": {"approved": False, "status": "post_failed", "iterations": 1},
        "error": "Posting the review consensus for 'my-branch' failed: HTTP 502",
    }
    monkeypatch.setattr("sandbox_executor.flow.review.cli.run_review_loop", lambda *_args, **_kwargs: fake_result)
    monkeypatch.setattr("sandbox_executor.cli.detect_holon_coherence", lambda *_args, **_kwargs: False)
    monkeypatch.setattr(sys, "argv", ["holon", "review-loop", "my-branch", "--local"])

    with pytest.raises(SystemExit) as exc_info:
        main()
    assert exc_info.value.code == 1
    output = capsys.readouterr().out
    assert "POST_FAILED" in output
    assert "HTTP 502" in output


def test_review_loop_cli_json_output(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    fake_result = {
        "target": "my-branch",
        "consensus": {"approved": True, "status": "approved", "iterations": 1},
        "ensemble_verdict": "APPROVED",
        "halted_for_human": True,
        "human_merge_gate_enforced": True,
        "human_approval_command": "holon review approve my-branch",
    }
    monkeypatch.setattr("sandbox_executor.flow.review.cli.run_review_loop", lambda *_args, **_kwargs: fake_result)
    monkeypatch.setattr("sandbox_executor.cli.detect_holon_coherence", lambda *_args, **_kwargs: False)
    monkeypatch.setattr(sys, "argv", ["holon", "review-loop", "my-branch", "--json"])

    with pytest.raises(SystemExit) as exc_info:
        main()
    assert exc_info.value.code == 0
    parsed = json.loads(capsys.readouterr().out)
    assert parsed["target"] == "my-branch"
    assert parsed["consensus"]["approved"] is True


@pytest.mark.parametrize("delim", ["/", "?", "#"])
def test_review_loop_handler_masks_a_quoted_password_head(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], delim: str
) -> None:
    head, tail = make_probe("a"), make_probe("b")
    monkeypatch.setenv("HOLON_PROXY_URL", f"http://alice:{head}{delim}{tail}@127.0.0.1:3128")
    monkeypatch.setattr(sys, "argv", ["holon", "review-loop", "1"])

    def fail_coherence(*_args: object, **_kwargs: object) -> bool:
        raise ValueError(f"Port could not be cast to integer value as '{head}'")

    monkeypatch.setattr("sandbox_executor.cli.detect_holon_coherence", fail_coherence)
    with pytest.raises(SystemExit) as exit_info:
        main()

    assert exit_info.value.code == 1
    captured = capsys.readouterr()
    assert "Error during review-loop execution" in captured.err
    for text in (captured.out, captured.err):
        assert_no_fragment(text, head)
        assert_no_fragment(text, tail)


def test_flow_handler_masks_a_quoted_password_head(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    head, tail = make_probe("a"), make_probe("b")
    monkeypatch.setenv("HOLON_PROXY_URL", f"alice:{head}/{tail}@127.0.0.1:3128")
    checkpoint = tmp_path / "checkpoint.json"
    checkpoint.write_text("{}", encoding="utf-8")
    monkeypatch.setattr(sys, "argv", ["holon", "flow", "--checkpoint", str(checkpoint)])

    def fail_load_checkpoint(*_args: object, **_kwargs: object) -> object:
        raise ValueError(f"Port could not be cast to integer value as '{head}'")

    monkeypatch.setattr("sandbox_executor.cli.load_checkpoint", fail_load_checkpoint)
    with pytest.raises(SystemExit) as exit_info:
        main()

    assert exit_info.value.code == 1
    captured = capsys.readouterr()
    assert "Error during flow execution" in captured.err
    for text in (captured.out, captured.err):
        assert_no_fragment(text, head)


def test_calibrate_handler_masks_a_quoted_password_head(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    head, tail = make_probe("a"), make_probe("b")
    monkeypatch.setenv("HOLON_LOCAL_BASE_URL", f"socks5://alice:{head}#{tail}@127.0.0.1:3128")
    monkeypatch.setattr(sys, "argv", ["holon", "calibrate", "I-x/P-y/E-z/_"])

    def fail_calibrate(*_args: object, **_kwargs: object) -> object:
        raise RuntimeError(f"bad value {head}#{tail}")

    monkeypatch.setattr("sandbox_executor.cli.run_calibrate", fail_calibrate)
    with pytest.raises(SystemExit) as exit_info:
        main()

    assert exit_info.value.code == 1
    captured = capsys.readouterr()
    assert "Error during calibration" in captured.err
    for text in (captured.out, captured.err):
        assert_no_fragment(text, head)
        assert_no_fragment(text, tail)
