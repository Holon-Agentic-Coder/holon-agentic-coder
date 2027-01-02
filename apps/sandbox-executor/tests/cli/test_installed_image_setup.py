from __future__ import annotations

import argparse
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor import agent_defaults, cli
from sandbox_executor.agent_defaults import Resolution
from sandbox_executor.cli.commands import _installed_image_setup as image_setup_helper
from sandbox_executor.cli.commands import _role, intent, review
from sandbox_executor.exit_errors import CliRefusal
from sandbox_executor.image_build_context import PACKAGED_INPUTS_DIRNAME
from sandbox_executor.image_setup import EVERY_IMAGE, ORCHESTRATOR_IMAGE, ImageSelection
from sandbox_executor.runner_image_check import InstalledImageCheck, RunnerImageCheck

_RUNNER_IMAGE = "holon/agent-claude"
_OLD_DIGEST = "sha256:" + "1" * 64
_NEW_DIGEST = "sha256:" + "2" * 64
_STALE_RUNNER = InstalledImageCheck(
    _RUNNER_IMAGE, "claude", _OLD_DIGEST, _NEW_DIGEST, reason="it was built from other build inputs"
)
_FRESH_RUNNER = InstalledImageCheck(_RUNNER_IMAGE, "claude", _NEW_DIGEST, _NEW_DIGEST, reason="")
_STALE_ORCHESTRATOR = InstalledImageCheck(
    ORCHESTRATOR_IMAGE, "orchestrator", _OLD_DIGEST, _NEW_DIGEST, reason="it was built from other build inputs"
)
_FRESH_ORCHESTRATOR = InstalledImageCheck(ORCHESTRATOR_IMAGE, "orchestrator", _NEW_DIGEST, _NEW_DIGEST, reason="")


@pytest.fixture(autouse=True)
def without_skip_preflight_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("HOLON_SKIP_PREFLIGHT", raising=False)
    monkeypatch.delenv("HOLON_AGENT", raising=False)
    monkeypatch.delenv("HOLON_ROLE", raising=False)
    monkeypatch.delenv("HOLON_IN_SANDBOX", raising=False)


def _installed_dir(tmp_path: Path) -> Path:
    (tmp_path / PACKAGED_INPUTS_DIRNAME).mkdir()
    return tmp_path


class _SequenceCheck:
    def __init__(self, responses: dict[str, list[RunnerImageCheck | None]]) -> None:
        self._responses = {image: list(values) for image, values in responses.items()}
        self.calls: list[str] = []

    def __call__(self, image: str) -> RunnerImageCheck | None:
        self.calls.append(image)
        values = self._responses[image]
        return values.pop(0) if len(values) > 1 else values[0]


class _FakeStream:
    def __init__(self, tty: bool) -> None:
        self._tty = tty

    def isatty(self) -> bool:
        return self._tty


def _make_deps(
    tmp_path: Path,
    *,
    check: Any,
    is_missing: Any = None,
    prompt: Any = None,
    build: Any = None,
) -> image_setup_helper.InstalledImageDeps:
    return image_setup_helper.InstalledImageDeps(
        check=check,
        is_missing=is_missing or (lambda _image: False),
        is_tty=lambda: True,
        prompt=prompt or (lambda _msg: "n"),
        build=build or (lambda _selection: None),
        package_dir=_installed_dir(tmp_path),
    )


@pytest.mark.parametrize("answer", ["y", "yes", " YES "])
def test_interactive_accept_builds_and_rechecks_cleanly(tmp_path: Path, answer: str) -> None:
    check = _SequenceCheck({_RUNNER_IMAGE: [_STALE_RUNNER, _FRESH_RUNNER]})
    prompts: list[str] = []
    builds: list[ImageSelection] = []
    deps = _make_deps(
        tmp_path,
        check=check,
        prompt=lambda msg: (prompts.append(msg), answer)[1],
        build=builds.append,
    )

    image_setup_helper.ensure_installed_images("claude-agent", deps=deps)

    assert len(prompts) == 1
    assert builds == [ImageSelection("claude")]
    assert check.calls == [_RUNNER_IMAGE, _RUNNER_IMAGE]


@pytest.mark.parametrize(
    ("after_check", "missing_after"),
    [(_STALE_RUNNER, False), (None, True)],
    ids=["still-stale", "still-missing"],
)
def test_still_stale_or_missing_after_build_raises_refusal(
    tmp_path: Path,
    after_check: RunnerImageCheck | None,
    missing_after: bool,
) -> None:
    check = _SequenceCheck({_RUNNER_IMAGE: [_STALE_RUNNER, after_check]})
    builds: list[ImageSelection] = []
    deps = _make_deps(
        tmp_path,
        check=check,
        is_missing=lambda _image: missing_after,
        prompt=lambda _msg: "y",
        build=builds.append,
    )

    with pytest.raises(CliRefusal) as refused:
        image_setup_helper.ensure_installed_images("claude", deps=deps)

    assert builds == [ImageSelection("claude")]
    assert _RUNNER_IMAGE in refused.value.message
    assert "holon setup --agent claude" in refused.value.message
    assert "build_all_images.sh" not in refused.value.message
    assert "make build-images" not in refused.value.message


def test_both_runner_and_orchestrator_issues_prompt_once(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    check = _SequenceCheck(
        {
            _RUNNER_IMAGE: [None, _FRESH_RUNNER],
            ORCHESTRATOR_IMAGE: [_STALE_ORCHESTRATOR, _FRESH_ORCHESTRATOR],
        }
    )
    prompts: list[str] = []
    builds: list[ImageSelection] = []
    deps = _make_deps(
        tmp_path,
        check=check,
        is_missing=lambda image: image == _RUNNER_IMAGE,
        prompt=lambda msg: (prompts.append(msg), "yes")[1],
        build=builds.append,
    )

    image_setup_helper.ensure_installed_images("claude", include_orchestrator=True, deps=deps)

    captured = capsys.readouterr().out
    assert len(prompts) == 1
    assert _RUNNER_IMAGE in captured
    assert ORCHESTRATOR_IMAGE in captured
    assert builds == [ImageSelection("claude")]
    assert check.calls == [_RUNNER_IMAGE, ORCHESTRATOR_IMAGE, _RUNNER_IMAGE, ORCHESTRATOR_IMAGE]


@pytest.mark.parametrize("answer", ["", "n", "no", "maybe"])
def test_decline_inputs_refuse_without_building(tmp_path: Path, answer: str) -> None:
    check = _SequenceCheck({_RUNNER_IMAGE: [_STALE_RUNNER]})
    builds: list[ImageSelection] = []
    deps = _make_deps(tmp_path, check=check, prompt=lambda _msg: answer, build=builds.append)

    with pytest.raises(CliRefusal) as refused:
        image_setup_helper.ensure_installed_images("claude", deps=deps)

    assert builds == []
    assert _RUNNER_IMAGE in refused.value.message
    assert "holon setup --agent claude" in refused.value.message
    assert "build_all_images.sh" not in refused.value.message
    assert "make build-images" not in refused.value.message


@pytest.mark.parametrize("interrupt", [EOFError(), KeyboardInterrupt()])
def test_prompt_interrupt_refuses_without_building(tmp_path: Path, interrupt: BaseException) -> None:
    check = _SequenceCheck({_RUNNER_IMAGE: [_STALE_RUNNER]})
    builds: list[ImageSelection] = []

    def fail_prompt(_msg: str) -> str:
        raise interrupt

    deps = _make_deps(tmp_path, check=check, prompt=fail_prompt, build=builds.append)

    with pytest.raises(CliRefusal) as refused:
        image_setup_helper.ensure_installed_images("claude", deps=deps)

    assert builds == []
    assert _RUNNER_IMAGE in refused.value.message
    assert "holon setup --agent claude" in refused.value.message


@pytest.mark.parametrize(
    ("stdin_tty", "stdout_tty"),
    [(False, True), (True, False), (False, False)],
    ids=["stdin-not-tty", "stdout-not-tty", "neither-tty"],
)
def test_is_interactive_requires_both_stdin_and_stdout_tty(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    stdin_tty: bool,
    stdout_tty: bool,
) -> None:
    monkeypatch.setattr(image_setup_helper.sys, "stdin", _FakeStream(stdin_tty))
    monkeypatch.setattr(image_setup_helper.sys, "stdout", _FakeStream(stdout_tty))
    assert image_setup_helper.is_interactive() is False

    check = _SequenceCheck({_RUNNER_IMAGE: [None]})
    prompts: list[str] = []
    builds: list[ImageSelection] = []
    deps = image_setup_helper.InstalledImageDeps(
        check=check,
        is_missing=lambda _image: True,
        is_tty=image_setup_helper.is_interactive,
        prompt=lambda msg: (prompts.append(msg), "y")[1],
        build=builds.append,
        package_dir=_installed_dir(tmp_path),
    )

    with pytest.raises(CliRefusal) as refused:
        image_setup_helper.ensure_installed_images("claude", deps=deps)

    assert prompts == []
    assert builds == []
    assert _RUNNER_IMAGE in refused.value.message
    assert "holon setup --agent claude" in refused.value.message


def test_uninspectable_docker_neither_prompts_nor_builds(tmp_path: Path) -> None:
    check = _SequenceCheck({_RUNNER_IMAGE: [None]})
    prompts: list[str] = []
    builds: list[ImageSelection] = []
    deps = _make_deps(
        tmp_path,
        check=check,
        is_missing=lambda _image: False,
        prompt=lambda msg: (prompts.append(msg), "y")[1],
        build=builds.append,
    )

    image_setup_helper.ensure_installed_images("claude", deps=deps)

    assert prompts == []
    assert builds == []


def test_checkout_missing_image_neither_prompts_nor_builds(tmp_path: Path) -> None:
    check = _SequenceCheck({_RUNNER_IMAGE: [None]})
    prompts: list[str] = []
    builds: list[ImageSelection] = []
    deps = image_setup_helper.InstalledImageDeps(
        check=check,
        is_missing=lambda _image: True,
        is_tty=lambda: True,
        prompt=lambda msg: (prompts.append(msg), "y")[1],
        build=builds.append,
        package_dir=tmp_path,
    )

    image_setup_helper.ensure_installed_images("claude", deps=deps)

    assert check.calls == []
    assert prompts == []
    assert builds == []


@pytest.mark.parametrize(
    ("skip", "dry_run", "env_skip"),
    [(True, False, False), (False, True, False), (False, False, True)],
    ids=["skip-flag", "dry-run", "skip-env"],
)
def test_skip_guards_bypass_check_prompt_and_build(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    skip: bool,
    dry_run: bool,
    env_skip: bool,
) -> None:
    if env_skip:
        monkeypatch.setenv("HOLON_SKIP_PREFLIGHT", "1")
    check = _SequenceCheck({_RUNNER_IMAGE: [_STALE_RUNNER]})
    prompts: list[str] = []
    builds: list[ImageSelection] = []
    deps = _make_deps(
        tmp_path,
        check=check,
        prompt=lambda msg: (prompts.append(msg), "y")[1],
        build=builds.append,
    )

    image_setup_helper.ensure_installed_images("claude", skip=skip, dry_run=dry_run, deps=deps)

    assert check.calls == []
    assert prompts == []
    assert builds == []


def test_prepare_role_execution_refuses_before_preflight_gate(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(image_setup_helper, "PACKAGE_DIR", _installed_dir(tmp_path))
    monkeypatch.setattr(image_setup_helper, "check_runner_image", lambda _image: _STALE_RUNNER)
    monkeypatch.setattr(image_setup_helper, "is_interactive", lambda: False)
    monkeypatch.setattr(
        cli,
        "resolve_runner_and_model",
        lambda _agent, _model: (Resolution("claude-agent", "flag", "--agent"), Resolution("sonnet", "flag", "--model")),
    )
    preflight_calls: list[tuple[str, str]] = []
    monkeypatch.setattr(cli, "preflight_gate", lambda agent, model, skip=False: preflight_calls.append((agent, model)))

    args = argparse.Namespace(agent="claude", model="sonnet", skip_preflight=False)
    with pytest.raises(CliRefusal) as refused:
        _role.prepare_role_execution(args)

    assert preflight_calls == []
    assert "holon setup --agent claude" in refused.value.message


@pytest.mark.parametrize("skip_flag", [True, False], ids=["skip-preflight-flag", "skip-preflight-env"])
def test_prepare_role_execution_respects_skip_preflight(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, skip_flag: bool
) -> None:
    if not skip_flag:
        monkeypatch.setenv("HOLON_SKIP_PREFLIGHT", "1")
    monkeypatch.setattr(image_setup_helper, "PACKAGE_DIR", _installed_dir(tmp_path))
    checked: list[str] = []
    monkeypatch.setattr(image_setup_helper, "check_runner_image", lambda image: checked.append(image))
    monkeypatch.setattr(
        cli,
        "resolve_runner_and_model",
        lambda _agent, _model: (Resolution("claude-agent", "flag", "--agent"), Resolution("sonnet", "flag", "--model")),
    )
    monkeypatch.setattr(cli, "preflight_gate", lambda _agent, _model, skip=False: None)

    args = argparse.Namespace(agent="claude", model="sonnet", skip_preflight=skip_flag)
    result = _role.prepare_role_execution(args)

    assert checked == []
    assert result["token_reduce"] is False


def _review_args(**overrides: Any) -> argparse.Namespace:
    values: dict[str, Any] = {
        "target": "feature-branch",
        "max_iterations": 1,
        "ensemble_size": 1,
        "auto_pr": True,
        "dry_run": False,
        "target_worktree": ".",
        "json": False,
        "token_reduce": False,
        "agent": "claude",
        "model": "sonnet",
        "local": False,
        "skip_push": False,
        "mitm_web": False,
    }
    values.update(overrides)
    return argparse.Namespace(**values)


def test_review_container_refuses_before_worktree_fetch_or_docker(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(image_setup_helper, "PACKAGE_DIR", _installed_dir(tmp_path))
    monkeypatch.setattr(image_setup_helper, "check_runner_image", lambda _image: None)
    monkeypatch.setattr(image_setup_helper, "image_missing_locally", lambda _image: True)
    monkeypatch.setattr(image_setup_helper, "is_interactive", lambda: False)
    monkeypatch.setattr(review, "default_branch_worktree_allowed", lambda _wt, _cmd: True)
    monkeypatch.setattr(cli, "detect_holon_coherence", lambda flag: flag)
    monkeypatch.setattr(
        cli,
        "resolve_runner_and_model",
        lambda _agent, _model: (Resolution("claude-agent", "flag", "--agent"), Resolution("sonnet", "flag", "--model")),
    )
    side_effects: list[str] = []
    monkeypatch.setattr(review, "_container_review_worktree", lambda _args: side_effects.append("worktree"))
    monkeypatch.setattr(review, "fetch_review_branches", lambda *_args: side_effects.append("fetch"))
    monkeypatch.setattr(cli, "run_docker_container", lambda *_args, **_kwargs: side_effects.append("docker"))

    with pytest.raises(CliRefusal) as refused:
        review.run(_review_args())

    assert side_effects == []
    assert _RUNNER_IMAGE in refused.value.message
    assert "holon setup --agent claude" in refused.value.message


@pytest.mark.parametrize("overrides", [{"dry_run": True}, {"local": True}], ids=["dry-run", "local"])
def test_review_local_and_dry_run_never_check_installed_images(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, overrides: dict[str, Any]
) -> None:
    monkeypatch.setattr(image_setup_helper, "PACKAGE_DIR", _installed_dir(tmp_path))
    checked: list[str] = []
    monkeypatch.setattr(image_setup_helper, "check_runner_image", lambda image: checked.append(image))
    monkeypatch.setattr(review, "default_branch_worktree_allowed", lambda _wt, _cmd: True)
    monkeypatch.setattr(cli, "detect_holon_coherence", lambda flag: flag)
    monkeypatch.setattr(
        cli,
        "resolve_runner_and_model",
        lambda _agent, _model: (Resolution("claude-agent", "flag", "--agent"), Resolution("sonnet", "flag", "--model")),
    )
    local_runs: list[bool] = []
    monkeypatch.setattr(review, "_run_local_review", lambda _args, _tr: local_runs.append(True))

    review.run(_review_args(**overrides))

    assert checked == []
    assert local_runs == [True]


def test_review_container_respects_skip_preflight_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("HOLON_SKIP_PREFLIGHT", "1")
    monkeypatch.setattr(image_setup_helper, "PACKAGE_DIR", _installed_dir(tmp_path))
    checked: list[str] = []
    monkeypatch.setattr(image_setup_helper, "check_runner_image", lambda image: checked.append(image))
    monkeypatch.setattr(review, "default_branch_worktree_allowed", lambda _wt, _cmd: True)
    monkeypatch.setattr(cli, "detect_holon_coherence", lambda flag: flag)
    monkeypatch.setattr(
        cli,
        "resolve_runner_and_model",
        lambda _agent, _model: (Resolution("claude-agent", "flag", "--agent"), Resolution("sonnet", "flag", "--model")),
    )
    container_runs: list[bool] = []
    monkeypatch.setattr(review, "_run_container_review", lambda _args, _tr: container_runs.append(True))

    review.run(_review_args())

    assert checked == []
    assert container_runs == [True]


@pytest.mark.parametrize(
    ("env_agent", "expected_command"),
    [("claude", "holon setup --agent claude"), (None, EVERY_IMAGE.repeat_command)],
    ids=["configured-runner", "no-configured-runner"],
)
def test_intent_refuses_before_worktree_and_dispatch(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    env_agent: str | None,
    expected_command: str,
) -> None:
    if env_agent is not None:
        monkeypatch.setenv("HOLON_AGENT", env_agent)
    else:
        monkeypatch.setattr(agent_defaults, "detect_harness_agent", lambda _env=None: None)
    monkeypatch.setattr(image_setup_helper, "PACKAGE_DIR", _installed_dir(tmp_path))
    monkeypatch.setattr(image_setup_helper, "check_runner_image", lambda _image: _STALE_ORCHESTRATOR)
    monkeypatch.setattr(image_setup_helper, "is_interactive", lambda: False)
    side_effects: list[str] = []
    monkeypatch.setattr(intent, "prepare_worktree", lambda *_args: side_effects.append("worktree"))
    monkeypatch.setattr(cli, "dispatch_role_agent", lambda *_args, **_kwargs: side_effects.append("dispatch"))

    args = argparse.Namespace(intent_file=str(tmp_path / "intent.json"), target_worktree=None)
    with pytest.raises(CliRefusal) as refused:
        intent.run(args)

    assert side_effects == []
    assert ORCHESTRATOR_IMAGE in refused.value.message
    assert expected_command in refused.value.message
    assert "build_all_images.sh" not in refused.value.message
    assert "make build-images" not in refused.value.message


def test_intent_respects_skip_preflight_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("HOLON_SKIP_PREFLIGHT", "1")
    monkeypatch.setattr(image_setup_helper, "PACKAGE_DIR", _installed_dir(tmp_path))
    checked: list[str] = []
    monkeypatch.setattr(image_setup_helper, "check_runner_image", lambda image: checked.append(image))
    monkeypatch.setattr(intent, "prepare_worktree", lambda *_args: str(tmp_path))
    monkeypatch.setattr(cli, "dispatch_role_agent", lambda *_args, **_kwargs: 0)
    monkeypatch.setattr(intent, "push_checked_out_branch", lambda _wt: None)

    args = argparse.Namespace(intent_file=str(tmp_path / "intent.json"), target_worktree=None)
    with pytest.raises(SystemExit) as exited:
        intent.run(args)

    assert exited.value.code == 0
    assert checked == []
