from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor.agent_runner import SAVED_FIX_CHECK_ROLE
from sandbox_executor.entrypoint import saved_fix_check
from sandbox_executor.entrypoint.test_run_entries import RESOLVER_PRE_PUSH_RUNS
from sandbox_executor.flow.conflict_resolver_role import _CONTAINER_TRANSPORT
from sandbox_executor.flow.host_remote import HostRemoteError
from sandbox_executor.flow.review import resolver
from sandbox_executor.last_test_run import forget_test_runs
from sandbox_executor.saved_fix_handover import PATCH_RELATIVE_PATH, handover_waits

from tests.cli.test_flow_background_fail_closed_cli import ReviewResumeRun, flow, main
from tests.cli.test_flow_resolver_test_repair_cli import FAILING, ContainerResolver, _pushed_app
from tests.flow.helpers import _git
from tests.git_global_isolation import isolate_git_global_config

__all__ = ["flow"]

RECORD_KEY = "saved_resolver_fix"
DISPATCH = "sandbox_executor.launcher.role_dispatch.dispatch_role_agent"
EXECUTED, FIXED, BROKEN, REPAIRED = "print('executed')", "print('fixed')", "print('breaks')", "print('repaired')"
CHANGED, CHANGED_AGAIN = "print('changed')", "print('changed again')"
OLDER_IMAGE_EXIT_CODE = 127
LOG_MARK = "[Review Loop] Saved resolver fix at "
HANDOVER_HEADING = "## Saved fix of the stopped resolver did not pass the checks"
FIX_COMMIT = "fix(review): resolve findings saved-resolver-fix (iteration 1)"
FIRST_RUN = ([f"review of {EXECUTED}", "resolver stops"], 1, "failed")
APPROVED = (0, "approved")


@pytest.fixture(autouse=True)
def _own_git_config_and_test_runs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    isolate_git_global_config(monkeypatch, tmp_path / "git-global")
    RESOLVER_PRE_PUSH_RUNS.clear()
    forget_test_runs()
    yield
    RESOLVER_PRE_PUSH_RUNS.clear()
    forget_test_runs()


class SavedFixFlow(ContainerResolver):
    def __init__(
        self, run: ReviewResumeRun, monkeypatch: pytest.MonkeyPatch, saved_fix: str | None, later: str = REPAIRED
    ) -> None:
        super().__init__(run, monkeypatch, [f"{later}\n"] * 4)
        self.run, self.saved_fix = run, saved_fix
        self.events: list[str] = []
        self.prompts: list[str] = []
        self.older_image = self.stopped = False
        self._resolve_in_container = run.agents._resolve
        monkeypatch.setattr(run.agents, "_resolve", self._stop_once_then_resolve)
        monkeypatch.setattr(DISPATCH, self._dispatch)
        run.agents.objecting_reviews = 1
        run.arrange()

    def _agent(self, *turn: Any) -> list[dict[str, Any]]:
        self.prompts.append(turn[3])
        return super()._agent(*turn)

    def _stop_once_then_resolve(self, result_file: Path) -> int:
        if not self.stopped:
            self.stopped = True
            self.events.append("resolver stops")
            if self.saved_fix is not None:
                (self.host / "src" / "app.py").write_text(f"{self.saved_fix}\n", encoding="utf-8")
            return 1
        handed = " with the handover" if handover_waits(str(self.host)) else ""
        self.events.append(f"resolver{handed} on {_pushed_app(self.run)}")
        return self._resolve_in_container(result_file)

    def _dispatch(self, role: str, runner: str, model: str, role_args: list[str], **options: Any) -> int:
        if role != SAVED_FIX_CHECK_ROLE:
            if "--resolve" not in role_args:
                self.events.append(f"review of {_pushed_app(self.run)}")
            return self.run.agents(role, runner, model, role_args, **options)
        self.events.append("check")
        if self.older_image:
            return OLDER_IMAGE_EXIT_CODE
        check_args = [argument.replace(_CONTAINER_TRANSPORT, options["result_file"]) for argument in role_args]
        with pytest.raises(SystemExit) as ended:
            saved_fix_check.main([*check_args, "--target-worktree", options["target_worktree"]])
        return int(ended.value.code or 0)

    def record(self) -> str | None:
        checkpoint = json.loads(self.run.repo.checkpoint.read_bytes())
        return checkpoint["context"]["review_state"].get(RECORD_KEY)

    def resume(self) -> tuple[list[str], int, str]:
        before = len(self.events)
        seen = self.run.run(switch=False)
        return self.events[before:], seen.exit_code, seen.review_status


def _stopped_run(
    flow: ReviewResumeRun, monkeypatch: pytest.MonkeyPatch, saved_fix: str | None = FIXED, later: str = REPAIRED
) -> SavedFixFlow:
    fix = SavedFixFlow(flow, monkeypatch, saved_fix, later)
    assert fix.resume() == FIRST_RUN
    return fix


def _fix_log(capsys: pytest.CaptureFixture[str]) -> list[str]:
    printed = capsys.readouterr()
    return [line.split(LOG_MARK, 1)[1] for line in (printed.out + printed.err).splitlines() if LOG_MARK in line]


def _change_the_same_lines(run: ReviewResumeRun, content: str) -> None:
    (run.host / "src" / "app.py").write_text(f"{content}\n", encoding="utf-8")
    _git(run.host, "commit", "-q", "-am", "change the same lines")
    _git(run.host, "push", "-q", "origin", "HEAD")


def _pushed_subjects(run: ReviewResumeRun) -> list[str]:
    branch = _git(run.host, "rev-parse", "--abbrev-ref", "HEAD")
    return _git(run.repo.origin, "log", "--format=%s", f"refs/heads/{branch}").splitlines()


def test_a_stopped_resolver_leaves_its_patch_in_the_git_directory_and_the_record_in_the_checkpoint(
    flow, monkeypatch
) -> None:
    fix = _stopped_run(flow, monkeypatch)

    patch = Path(fix.record() or "")
    assert patch.parent == flow.host / ".git" / "holon-resolver-partial"
    assert f"+{FIXED}" in patch.read_text(encoding="utf-8")
    assert _git(flow.host, "status", "--porcelain") == ""
    assert _pushed_app(flow) == EXECUTED


def test_a_resumed_review_has_the_saved_fix_on_origin_before_any_agent_turn(flow, monkeypatch, capsys) -> None:
    fix = _stopped_run(flow, monkeypatch, later=FIXED)
    patch = Path(fix.record() or "")

    events, *ended = fix.resume()

    assert events == ["check", f"resolver on {FIXED}", f"review of {FIXED}"]
    assert tuple(ended) == APPROVED
    assert FIX_COMMIT in _pushed_subjects(flow) and _pushed_app(flow) == FIXED
    assert fix.record() is None and patch.is_file()
    assert [HANDOVER_HEADING in prompt for prompt in fix.prompts] == [False]
    applied, passed = _fix_log(capsys)
    assert applied.endswith("applied to 1 file(s); checking it before any agent runs.")
    assert "passed the checks and is pushed as" in passed


def test_a_resumed_review_without_a_record_starts_with_the_call_of_today(flow, monkeypatch, capsys) -> None:
    fix = _stopped_run(flow, monkeypatch, saved_fix=None)
    record = fix.record()

    events, *ended = fix.resume()

    assert record is None
    assert events == [f"resolver on {EXECUTED}", f"review of {REPAIRED}"]
    assert tuple(ended) == APPROVED
    assert FIX_COMMIT not in _pushed_subjects(flow) and _fix_log(capsys) == []


ONCE = {
    "push": (FIXED, ["check", f"resolver on {FIXED}", f"review of {REPAIRED}"], "passed the checks and is pushed as"),
    "handover": (
        BROKEN,
        ["check", f"resolver with the handover on {EXECUTED}", f"review of {REPAIRED}"],
        "did not pass the checks and is not pushed",
    ),
    "non-applying-patch": (
        FIXED,
        [f"resolver on {CHANGED}", f"review of {REPAIRED}"],
        "is not used: the patch does not apply to the current head",
    ),
}


@pytest.mark.parametrize("once", list(ONCE.values()), ids=list(ONCE))
def test_the_saved_fix_is_tried_by_one_resume_only(flow, monkeypatch, capsys, once) -> None:
    saved_fix, first_events, logged = once
    fix = _stopped_run(flow, monkeypatch, saved_fix)
    patch = Path(fix.record() or "")
    if CHANGED in first_events[0]:
        _change_the_same_lines(flow, CHANGED)

    first, *_ = fix.resume()
    first_log, record_after_first = _fix_log(capsys), fix.record()
    _change_the_same_lines(flow, CHANGED_AGAIN)
    second, *second_ended = fix.resume()

    assert first == first_events
    assert logged in first_log[-1] and record_after_first is None
    assert (second, tuple(second_ended)) == ([f"review of {CHANGED_AGAIN}"], APPROVED)
    assert _fix_log(capsys) == [] and fix.record() is None
    assert patch.is_file() and _git(flow.host, "status", "--porcelain") == ""
    assert [HANDOVER_HEADING in prompt for prompt in fix.prompts] == ["handover" in first[1]]
    assert _pushed_subjects(flow).count(FIX_COMMIT) == ("is pushed" in logged)


def _kill_the_next_resolver(flow: ReviewResumeRun, monkeypatch: pytest.MonkeyPatch) -> None:
    def killed(_result_file: Path) -> int:
        raise KeyboardInterrupt

    with monkeypatch.context() as stopped:
        stopped.setattr(flow.agents, "_resolve", killed)
        flow.start(switch=False)
        with pytest.raises(KeyboardInterrupt):
            main()


@pytest.mark.parametrize(
    ("saved_fix", "head_at_the_first_resume"),
    [(FIXED, EXECUTED), (BROKEN, EXECUTED), (FIXED, CHANGED)],
    ids=list(ONCE),
)
def test_a_saved_fix_is_not_tried_again_after_a_resume_that_was_killed(
    flow, monkeypatch, saved_fix, head_at_the_first_resume
) -> None:
    fix = _stopped_run(flow, monkeypatch, saved_fix)
    if head_at_the_first_resume == CHANGED:
        _change_the_same_lines(flow, CHANGED)
    _kill_the_next_resolver(flow, monkeypatch)
    record_after_the_kill, checks = fix.record(), fix.events.count("check")
    if saved_fix == FIXED:
        _change_the_same_lines(flow, EXECUTED)

    events, *ended = fix.resume()

    assert record_after_the_kill is None
    assert "check" not in events and tuple(ended) == APPROVED
    assert _pushed_subjects(flow).count(FIX_COMMIT) == (checks if saved_fix == FIXED else 0)


def test_a_saved_fix_that_fails_its_tests_reaches_the_next_resolver_with_the_failing_test(flow, monkeypatch) -> None:
    fix = _stopped_run(flow, monkeypatch, BROKEN)

    events, *ended = fix.resume()

    [prompt] = fix.prompts
    assert events == ["check", f"resolver with the handover on {EXECUTED}", f"review of {REPAIRED}"]
    assert tuple(ended) == APPROVED
    assert HANDOVER_HEADING in prompt and PATCH_RELATIVE_PATH in prompt and f"- `{FAILING}`" in prompt
    assert FIX_COMMIT not in _pushed_subjects(flow) and BROKEN not in _pushed_app(flow)
    assert handover_waits(str(flow.host)) is False


def test_an_older_image_without_the_role_hands_the_patch_over_and_the_flow_goes_on(flow, monkeypatch, capsys) -> None:
    fix = _stopped_run(flow, monkeypatch)
    fix.older_image = True

    events, *ended = fix.resume()

    [prompt] = fix.prompts
    assert events == ["check", f"resolver with the handover on {EXECUTED}", f"review of {REPAIRED}"]
    assert tuple(ended) == APPROVED
    assert HANDOVER_HEADING in prompt and "exited with code 127 and produced no resolver result" in prompt
    assert "did not pass the checks and is not pushed" in _fix_log(capsys)[-1]
    assert fix.record() is None and FIX_COMMIT not in _pushed_subjects(flow)


def test_a_fix_commit_that_cannot_be_pushed_halts_the_review_before_any_agent_turn(flow, monkeypatch, capsys) -> None:
    fix = _stopped_run(flow, monkeypatch)

    def refuse(_repo: str, _source: str, branch: str) -> None:
        raise HostRemoteError("push", branch, "origin", "remote hung up")

    with monkeypatch.context() as failing_remote:
        failing_remote.setattr(resolver, "push_commit", refuse)
        halted = fix.resume()

    assert halted == (["check"], 1, "failed")
    assert "is committed but not pushed" in _fix_log(capsys)[-1]
    assert fix.record() is None and _pushed_app(flow) == EXECUTED
    assert _git(flow.host, "log", "-1", "--format=%s", "--grep", "saved-resolver-fix") == FIX_COMMIT
