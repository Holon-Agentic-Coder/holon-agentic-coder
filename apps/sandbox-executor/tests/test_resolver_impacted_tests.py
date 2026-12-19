from __future__ import annotations

import os
import subprocess
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor.entrypoint import review_loop_verify
from sandbox_executor.entrypoint.resolver_test_failure import ResolverTestVerdict
from sandbox_executor.entrypoint.review_loop_prompt import FindingRow, _build_resolver_prompt
from sandbox_executor.test_slots import SLOT_DIR_NAME

CHANGED_STATUS = " M pkg/widget.py\0"
FULL_SUITE = ["uv", "run", "task", "test"]
UNIT_MARKERS = ["-m", "not integration_test and not stress"]
IMPACTED_RUN = ["uv", "run", "pytest", *UNIT_MARKERS, "tests/test_widget.py"]
DISPOSITIONS_PATH = "/tmp/dispositions.json"


def _repo_with_impacted_test(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    (repo / "pkg").mkdir(parents=True)
    (repo / "tests").mkdir()
    (repo / "pkg" / "widget.py").write_text("VALUE = 1\n", encoding="utf-8")
    (repo / "tests" / "test_widget.py").write_text("import pkg.widget\n", encoding="utf-8")
    return repo


def _finding(path: str) -> FindingRow:
    return FindingRow(
        id="F1",
        severity="important",
        path=path,
        line=1,
        reviewers=(1,),
        summary="stale value",
        recommendation="bump the value",
    )


class _RecordingRunCmd:
    def __init__(self, *, status_output: str, test_returncode: int = 0, test_output: str = "") -> None:
        self.status_output = status_output
        self.test_returncode = test_returncode
        self.test_output = test_output
        self.calls: list[tuple[str, ...]] = []

    def __call__(self, args: list[str], **_: Any) -> subprocess.CompletedProcess[str]:
        self.calls.append(tuple(args))
        if tuple(args)[:2] == ("git", "status"):
            return subprocess.CompletedProcess(args, 0, stdout=self.status_output, stderr="")
        return subprocess.CompletedProcess(args, self.test_returncode, stdout=self.test_output, stderr="")

    def uv_runs(self) -> list[list[str]]:
        return [list(call) for call in self.calls if call[0] == "uv"]


def _callbacks(runner: _RecordingRunCmd) -> review_loop_verify.VerifyCallbacks:
    return review_loop_verify.VerifyCallbacks(
        run_cmd=runner,
        check_lockfile=lambda _repo: None,
        run_markdown_gate=lambda *args, **kwargs: None,
    )


def test_resolver_prompt_names_the_targeted_impacted_command(tmp_path: Path) -> None:
    repo = _repo_with_impacted_test(tmp_path)
    prompt = _build_resolver_prompt(
        str(repo), "intent-branch", 1, [_finding("pkg/widget.py")], DISPOSITIONS_PATH, touch_set=("pkg/widget.py",)
    )
    assert "uv run pytest -m 'not integration_test and not stress' tests/test_widget.py" in prompt


def test_resolver_prompt_is_unchanged_when_no_impacted_test_matches(tmp_path: Path) -> None:
    repo = _repo_with_impacted_test(tmp_path)
    empty = tmp_path / "empty"
    empty.mkdir()
    findings = [_finding("docs/readme.md")]
    with_unlinked_repo = _build_resolver_prompt(
        str(repo), "intent-branch", 1, findings, DISPOSITIONS_PATH, touch_set=("docs/readme.md",)
    )
    without_impacted_context = _build_resolver_prompt(
        str(empty), "intent-branch", 1, findings, DISPOSITIONS_PATH, touch_set=("docs/readme.md",)
    )
    assert with_unlinked_repo.replace(str(repo), str(empty)) == without_impacted_context
    assert "tests/test_widget.py" not in with_unlinked_repo


def test_verify_tests_runs_the_targeted_command_when_remote_ci_active(tmp_path: Path) -> None:
    repo = _repo_with_impacted_test(tmp_path)
    runner = _RecordingRunCmd(status_output=CHANGED_STATUS)
    outcome = review_loop_verify._verify_tests(str(repo), 1, callbacks=_callbacks(runner), remote_ci_enabled=True)
    assert outcome == (True, True, None)
    assert IMPACTED_RUN in runner.uv_runs()
    assert FULL_SUITE not in runner.uv_runs()


def test_impacted_run_carries_the_unit_marker_selection(tmp_path: Path) -> None:
    repo = _repo_with_impacted_test(tmp_path)
    runner = _RecordingRunCmd(status_output=CHANGED_STATUS)
    review_loop_verify._verify_tests(str(repo), 1, callbacks=_callbacks(runner), remote_ci_enabled=True)
    gate = runner.uv_runs()[0]
    assert gate[:3] == ["uv", "run", "pytest"]
    assert gate[3 : 3 + len(UNIT_MARKERS)] == UNIT_MARKERS


def test_impacted_path_discovery_shares_the_documentation_status_parser(tmp_path: Path) -> None:
    repo = _repo_with_impacted_test(tmp_path)
    runner = _RecordingRunCmd(status_output=CHANGED_STATUS)
    review_loop_verify._changed_worktree_paths(str(repo), runner)
    assert list(runner.calls[0][:6]) == ["git", "status", "--porcelain", "-z", "--untracked-files=all", "--no-renames"]


def test_changed_worktree_paths_keep_every_status_path_and_drop_duplicates(tmp_path: Path) -> None:
    repo = _repo_with_impacted_test(tmp_path)
    runner = _RecordingRunCmd(status_output=" M pkg/widget.py\0?? tests/test_widget.py\0 M pkg/widget.py\0")
    assert review_loop_verify._changed_worktree_paths(str(repo), runner) == ("pkg/widget.py", "tests/test_widget.py")


def test_verify_tests_falls_back_to_full_suite_when_nothing_matches(tmp_path: Path) -> None:
    repo = _repo_with_impacted_test(tmp_path)
    runner = _RecordingRunCmd(status_output="")
    outcome = review_loop_verify._verify_tests(str(repo), 1, callbacks=_callbacks(runner), remote_ci_enabled=True)
    assert outcome == (True, True, None)
    assert runner.uv_runs() == [FULL_SUITE]


def test_remote_ci_flag_off_falls_back_to_full_suite(tmp_path: Path, monkeypatch) -> None:
    repo = _repo_with_impacted_test(tmp_path)
    monkeypatch.setenv("HOLON_DISABLE_REMOTE_CI", "1")
    runner = _RecordingRunCmd(status_output=CHANGED_STATUS)
    outcome = review_loop_verify._verify_tests(str(repo), 1, callbacks=_callbacks(runner), remote_ci_enabled=None)
    assert outcome == (True, True, None)
    assert runner.uv_runs() == [FULL_SUITE]


def test_injected_remote_ci_disabled_falls_back_to_full_suite(tmp_path: Path) -> None:
    repo = _repo_with_impacted_test(tmp_path)
    runner = _RecordingRunCmd(status_output=CHANGED_STATUS)
    outcome = review_loop_verify._verify_tests(str(repo), 1, callbacks=_callbacks(runner), remote_ci_enabled=False)
    assert outcome == (True, True, None)
    assert runner.uv_runs() == [FULL_SUITE]


def test_targeted_failure_routes_through_resolver_test_verdict(tmp_path: Path, monkeypatch) -> None:
    repo = _repo_with_impacted_test(tmp_path)
    runner = _RecordingRunCmd(
        status_output=CHANGED_STATUS,
        test_returncode=1,
        test_output="FAILED tests/test_widget.py::test_widget - assert 1 == 2\n1 failed in 0.1s\n",
    )
    monkeypatch.setattr(
        review_loop_verify,
        "resolver_test_verdict",
        lambda _repo, _result: ResolverTestVerdict(False, "failure is pre-existing on the base"),
    )
    _, tests_ok, message = review_loop_verify._verify_tests(
        str(repo), 1, callbacks=_callbacks(runner), remote_ci_enabled=True
    )
    assert tests_ok is False
    assert "pre-existing on the base" in (message or "")
    assert IMPACTED_RUN in runner.uv_runs()


def _slots_in(repo: Path) -> list[str]:
    root = repo / ".git" / SLOT_DIR_NAME
    return sorted(os.listdir(root)) if root.exists() else []


def test_verify_tests_holds_and_releases_slot_for_full_suite(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _repo_with_impacted_test(tmp_path)
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    monkeypatch.setenv("HOLON_TEST_SLOTS", "2")
    slots_during_uv: list[list[str]] = []

    def run_cmd(args: list[str], **_: Any) -> subprocess.CompletedProcess[str]:
        if args[:2] == ["git", "status"]:
            return subprocess.CompletedProcess(args, 0, stdout=CHANGED_STATUS, stderr="")
        if args[0] == "uv":
            slots_during_uv.append(_slots_in(repo))
        return subprocess.CompletedProcess(args, 0, stdout="", stderr="")

    callbacks = review_loop_verify.VerifyCallbacks(
        run_cmd=run_cmd, check_lockfile=lambda _repo: None, run_markdown_gate=lambda *a, **k: None
    )
    outcome = review_loop_verify._verify_tests(str(repo), 1, callbacks=callbacks, remote_ci_enabled=False)

    assert outcome == (True, True, None)
    assert slots_during_uv == [["slot-0"]]
    assert _slots_in(repo) == []


def test_verify_tests_releases_slot_when_full_suite_raises(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _repo_with_impacted_test(tmp_path)
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    monkeypatch.setenv("HOLON_TEST_SLOTS", "2")
    slots_during_uv: list[list[str]] = []

    def run_cmd(args: list[str], **_: Any) -> subprocess.CompletedProcess[str]:
        if args[:2] == ["git", "status"]:
            return subprocess.CompletedProcess(args, 0, stdout=CHANGED_STATUS, stderr="")
        if args[0] == "uv":
            slots_during_uv.append(_slots_in(repo))
            raise RuntimeError("boom")
        return subprocess.CompletedProcess(args, 0, stdout="", stderr="")

    callbacks = review_loop_verify.VerifyCallbacks(
        run_cmd=run_cmd, check_lockfile=lambda _repo: None, run_markdown_gate=lambda *a, **k: None
    )
    with pytest.raises(RuntimeError, match="boom"):
        review_loop_verify._verify_tests(str(repo), 1, callbacks=callbacks, remote_ci_enabled=False)

    assert slots_during_uv == [["slot-0"]]
    assert _slots_in(repo) == []


def test_verify_tests_takes_no_slot_for_targeted_impacted_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _repo_with_impacted_test(tmp_path)
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    monkeypatch.setenv("HOLON_TEST_SLOTS", "2")
    slots_during_uv: list[list[str]] = []

    def run_cmd(args: list[str], **_: Any) -> subprocess.CompletedProcess[str]:
        if args[:2] == ["git", "status"]:
            return subprocess.CompletedProcess(args, 0, stdout=CHANGED_STATUS, stderr="")
        if args[0] == "uv":
            slots_during_uv.append(_slots_in(repo))
        return subprocess.CompletedProcess(args, 0, stdout="", stderr="")

    callbacks = review_loop_verify.VerifyCallbacks(
        run_cmd=run_cmd, check_lockfile=lambda _repo: None, run_markdown_gate=lambda *a, **k: None
    )
    outcome = review_loop_verify._verify_tests(str(repo), 1, callbacks=callbacks, remote_ci_enabled=True)

    assert outcome == (True, True, None)
    assert slots_during_uv == [[]]
    assert not (repo / ".git" / SLOT_DIR_NAME).exists()
