import dataclasses
import logging
import subprocess
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor import git_object_retry
from sandbox_executor.entrypoint import test_failure_classify
from sandbox_executor.entrypoint.test_failure_classify import (
    NOT_RUN,
    BaseSnapshot,
    Diagnosis,
    FailureClass,
    RerunResult,
    changed_paths_since_merge_base,
    classify,
    diagnose,
    failing_files_untouched,
    file_of_test_node,
    pre_existing_untouched,
    run_failing_ids,
    scrubbed_environment,
    signatures_match_base,
)

from tests.process_helpers import checked_git

IDS = ("tests/test_a.py::test_alpha",)
PASS = RerunResult(passed=True)
FAIL = RerunResult(passed=False, failing_ids=IDS, exit_code=1)


class ScriptedRerun:
    def __init__(self, *results: RerunResult) -> None:
        self.results = list(results)
        self.envs: list[Mapping[str, str]] = []

    def __call__(self, ids: tuple[str, ...], env: Mapping[str, str]) -> RerunResult:
        self.envs.append(dict(env))
        return self.results.pop(0)


class ScriptedBase:
    def __init__(self, result: RerunResult) -> None:
        self.result = result
        self.calls = 0

    def __call__(self, ids: tuple[str, ...]) -> RerunResult:
        self.calls += 1
        return self.result


@pytest.mark.parametrize(
    ("same_env", "scrubbed", "base", "expected"),
    [
        (PASS, NOT_RUN, NOT_RUN, FailureClass.FLAKY),
        (FAIL, PASS, NOT_RUN, FailureClass.ENVIRONMENT),
        (FAIL, FAIL, FAIL, FailureClass.PRE_EXISTING),
        (FAIL, FAIL, PASS, FailureClass.INTRODUCED),
        (FAIL, FAIL, RerunResult(passed=False, exit_code=4, output="ERROR: not found"), FailureClass.INTRODUCED),
        (FAIL, FAIL, NOT_RUN, FailureClass.INTRODUCED),
    ],
)
def test_decision_table(same_env, scrubbed, base, expected) -> None:
    assert classify(same_env, scrubbed, base, IDS) == expected


def test_base_failing_on_other_ids_is_not_pre_existing() -> None:
    base = RerunResult(passed=False, failing_ids=("tests/test_b.py::test_other",), exit_code=1)

    assert classify(FAIL, FAIL, base, IDS) == FailureClass.INTRODUCED


def test_leaked_git_identity_is_environment_in_one_diagnosis() -> None:
    def identity_sensitive(ids: tuple[str, ...], env: Mapping[str, str]) -> RerunResult:
        return FAIL if "GIT_AUTHOR_NAME" in env else PASS

    base = ScriptedBase(PASS)
    env = {"GIT_AUTHOR_NAME": "Reviewer", "GIT_COMMITTER_EMAIL": "r@example.com", "PATH": "/usr/bin"}

    diagnosis = diagnose(IDS, identity_sensitive, base, env)

    assert diagnosis.classification == FailureClass.ENVIRONMENT
    assert diagnosis.environment_suspects == ("GIT_AUTHOR_NAME", "GIT_COMMITTER_EMAIL")
    assert base.calls == 0


def test_flaky_stops_before_the_scrubbed_and_base_runs() -> None:
    rerun, base = ScriptedRerun(PASS), ScriptedBase(PASS)

    assert diagnose(IDS, rerun, base, {}).classification == FailureClass.FLAKY
    assert len(rerun.envs) == 1
    assert base.calls == 0


def test_scrubbed_run_gets_fresh_home_and_tmpdir() -> None:
    rerun = ScriptedRerun(FAIL, FAIL)

    diagnose(IDS, rerun, ScriptedBase(PASS), {"HOME": "/home/u", "TMPDIR": "/tmp/u", "GIT_AUTHOR_NAME": "x"})

    scrubbed = rerun.envs[1]
    assert scrubbed["HOME"] != "/home/u"
    assert scrubbed["TMPDIR"] != "/tmp/u"
    assert "GIT_AUTHOR_NAME" not in scrubbed


def test_base_ids_absent_is_introduced_with_absent_base_check() -> None:
    absent = RerunResult(passed=False, exit_code=4, output="ERROR: file or directory not found")

    diagnosis = diagnose(IDS, ScriptedRerun(FAIL, FAIL), ScriptedBase(absent), {})

    assert diagnosis.classification == FailureClass.INTRODUCED
    assert diagnosis.base_check == "absent"


def test_base_unavailable_is_introduced_with_unavailable_base_check() -> None:
    diagnosis = diagnose(IDS, ScriptedRerun(FAIL, FAIL), ScriptedBase(NOT_RUN), {})

    assert diagnosis.classification == FailureClass.INTRODUCED
    assert diagnosis.base_check == "unavailable"


def test_pre_existing_runs_all_three_reruns() -> None:
    rerun, base = ScriptedRerun(FAIL, FAIL), ScriptedBase(FAIL)

    diagnosis = diagnose(IDS, rerun, base, {})

    assert diagnosis.classification == FailureClass.PRE_EXISTING
    assert diagnosis.base_check == "failed"
    assert (len(rerun.envs), base.calls) == (2, 1)


def test_no_failing_ids_skips_every_rerun() -> None:
    rerun, base = ScriptedRerun(), ScriptedBase(PASS)

    diagnosis = diagnose((), rerun, base, {})

    assert diagnosis.classification == FailureClass.INTRODUCED
    assert diagnosis.base_check == "not_run"
    assert (len(rerun.envs), base.calls) == (0, 0)


def test_scrubbed_environment_keeps_everything_else_and_does_not_mutate_its_input() -> None:
    env = {
        "PATH": "/usr/bin",
        "HOME": "/home/u",
        "UV_PROJECT_ENVIRONMENT": "/w/.venv",
        "GIT_COMMITTER_NAME": "x",
        "GIT_DIR": "/w/.git",
    }
    original = dict(env)

    scrubbed = scrubbed_environment(env, "/fresh/home", "/fresh/tmp")

    assert env == original
    assert scrubbed["UV_CACHE_DIR"] == "/home/u/.cache/uv"
    assert scrubbed["UV_PROJECT_ENVIRONMENT"] == "/w/.venv"
    assert scrubbed["PATH"] == "/usr/bin"
    assert scrubbed["GIT_DIR"] == "/w/.git"
    assert "GIT_COMMITTER_NAME" not in scrubbed
    assert diagnose((), ScriptedRerun(), ScriptedBase(PASS), env).environment_suspects == ("GIT_COMMITTER_NAME",)


def test_scrubbed_environment_keeps_an_explicit_uv_cache() -> None:
    assert scrubbed_environment({"UV_CACHE_DIR": "/cache"}, "/h", "/t")["UV_CACHE_DIR"] == "/cache"


def test_a_failing_base_output_mentioning_not_found_is_not_absent():
    from sandbox_executor.entrypoint.test_failure_classify import base_check_of

    real = RerunResult(passed=False, exit_code=1, output="E   KeyError: user not found\n1 failed in 0.1s")
    assert base_check_of(real) == "failed"
    missing = RerunResult(passed=False, exit_code=1, output="ERROR: not found: /repo/tests/test_x.py::test_y")
    assert base_check_of(missing) == "absent"


@pytest.mark.parametrize(
    ("node_id", "expected"),
    [
        ("tests/test_a.py::test_alpha", "tests/test_a.py"),
        ("tests/test_a.py::TestGroup::test_alpha[1-2]", "tests/test_a.py"),
        ("./tests/test_a.py::test_alpha", "tests/test_a.py"),
        ("tests/test_a.py", None),
        ("::test_alpha", None),
        ("/abs/tests/test_a.py::test_alpha", None),
        ("../tests/test_a.py::test_alpha", None),
        (".::test_alpha", None),
        ("..::test_alpha", None),
    ],
)
def test_file_of_test_node_extracts_relative_path_or_fails_closed(node_id: str, expected: str | None) -> None:
    assert file_of_test_node(node_id) == expected


def _rerun_output(test_id: str, error_line: str) -> str:
    test_name = test_id.rsplit("::", 1)[-1]
    return f"___ {test_name} ___\nE   {error_line}\nFAILED {test_id} - {error_line}\n1 failed in 0.1s"


def test_signatures_match_base_handles_matching_normalised_and_fail_closed_cases() -> None:
    same = RerunResult(
        passed=False,
        failing_ids=IDS,
        exit_code=1,
        output=_rerun_output(IDS[0], "AssertionError: at 0x1234 in /tmp/run1/a.py line 42"),
    )
    base_matching = RerunResult(
        passed=False,
        failing_ids=IDS,
        exit_code=1,
        output=_rerun_output(IDS[0], "AssertionError: at 0xabcd in /tmp/run2/b.py line 99"),
    )
    base_different = RerunResult(
        passed=False,
        failing_ids=IDS,
        exit_code=1,
        output=_rerun_output(IDS[0], "ValueError: different root cause"),
    )
    empty = RerunResult(passed=False, failing_ids=IDS, exit_code=1, output="")

    assert signatures_match_base(IDS, Diagnosis(FailureClass.PRE_EXISTING, same_env=same, base=base_matching))
    assert not signatures_match_base(IDS, Diagnosis(FailureClass.PRE_EXISTING, same_env=same, base=base_different))
    assert not signatures_match_base(IDS, None)
    assert not signatures_match_base((), Diagnosis(FailureClass.PRE_EXISTING, same_env=same, base=base_matching))
    assert not signatures_match_base(IDS, Diagnosis(FailureClass.PRE_EXISTING, same_env=NOT_RUN, base=base_matching))
    assert not signatures_match_base(IDS, Diagnosis(FailureClass.PRE_EXISTING, same_env=same, base=NOT_RUN))
    assert not signatures_match_base(IDS, Diagnosis(FailureClass.PRE_EXISTING, same_env=PASS, base=base_matching))
    assert not signatures_match_base(IDS, Diagnosis(FailureClass.PRE_EXISTING, same_env=same, base=PASS))
    assert not signatures_match_base(IDS, Diagnosis(FailureClass.PRE_EXISTING, same_env=empty, base=empty))


def test_changed_paths_since_merge_base_and_untouched_check(tmp_path: Path) -> None:
    assert changed_paths_since_merge_base(str(tmp_path), "main") is None
    assert not failing_files_untouched(IDS, None)

    repo = tmp_path / "repo"
    (repo / "tests").mkdir(parents=True)
    (repo / "tests" / "test_a.py").write_text("def test_alpha(): assert False\n")
    (repo / "tests" / "test_b.py").write_text("def test_beta(): assert True\n")
    (repo / "tests" / "test_c.py").write_text("def test_gamma(): assert True\n")
    (repo / "other.py").write_text("X = 1\n")
    checked_git(repo, "init", "-q", "-b", "main")
    checked_git(repo, "config", "user.name", "Test")
    checked_git(repo, "config", "user.email", "test@example.com")
    checked_git(repo, "add", ".")
    checked_git(repo, "commit", "-q", "-m", "base")
    checked_git(repo, "checkout", "-q", "-b", "feature")

    (repo / "other.py").write_text("X = 2\n")
    checked_git(repo, "commit", "-q", "-am", "committed unrelated")

    paths = changed_paths_since_merge_base(str(repo), "main")
    assert paths == frozenset({"other.py"})
    assert failing_files_untouched(IDS, paths)

    (repo / "tests" / "test_b.py").write_text("def test_beta(): assert False\n")
    checked_git(repo, "add", "tests/test_b.py")
    (repo / "tests" / "test_c.py").write_text("def test_gamma(): assert False\n")
    (repo / "tests" / "test_new.py").write_text("def test_new(): assert False\n")

    paths = changed_paths_since_merge_base(str(repo), "main")
    assert paths == frozenset({"other.py", "tests/test_b.py", "tests/test_c.py", "tests/test_new.py"})
    assert failing_files_untouched(IDS, paths)
    assert not failing_files_untouched(("tests/test_b.py::test_beta",), paths)
    assert not failing_files_untouched(("tests/test_c.py::test_gamma",), paths)
    assert not failing_files_untouched(("tests/test_new.py::test_new",), paths)
    assert not failing_files_untouched(("unparseable",), paths)


def test_pre_existing_untouched_decision(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    (repo / "tests").mkdir(parents=True)
    (repo / "tests" / "test_a.py").write_text("def test_alpha(): assert False\n")
    (repo / "other.py").write_text("X = 1\n")
    checked_git(repo, "init", "-q", "-b", "main")
    checked_git(repo, "config", "user.name", "Test")
    checked_git(repo, "config", "user.email", "test@example.com")
    checked_git(repo, "add", ".")
    checked_git(repo, "commit", "-q", "-m", "base")
    checked_git(repo, "checkout", "-q", "-b", "feature")
    (repo / "other.py").write_text("X = 2\n")
    checked_git(repo, "commit", "-q", "-am", "unrelated change")

    same = RerunResult(passed=False, failing_ids=IDS, exit_code=1, output=_rerun_output(IDS[0], "AssertionError: boom"))
    base_match = RerunResult(
        passed=False, failing_ids=IDS, exit_code=1, output=_rerun_output(IDS[0], "AssertionError: boom")
    )
    base_diff = RerunResult(
        passed=False, failing_ids=IDS, exit_code=1, output=_rerun_output(IDS[0], "ValueError: different")
    )
    base_other = RerunResult(
        passed=False,
        failing_ids=("tests/test_b.py::test_other",),
        exit_code=1,
        output=_rerun_output("tests/test_b.py::test_other", "AssertionError: boom"),
    )
    matching = Diagnosis(FailureClass.PRE_EXISTING, same_env=same, base=base_match)

    assert pre_existing_untouched(str(repo), "main", FailureClass.PRE_EXISTING.value, IDS, matching) is True
    assert pre_existing_untouched(str(repo), "main", FailureClass.INTRODUCED.value, IDS, matching) is False
    assert pre_existing_untouched(str(repo), "main", FailureClass.PRE_EXISTING.value, (), matching) is False
    assert pre_existing_untouched(str(repo), "main", FailureClass.PRE_EXISTING.value, IDS, None) is False
    assert (
        pre_existing_untouched(
            str(repo),
            "main",
            FailureClass.PRE_EXISTING.value,
            IDS,
            Diagnosis(FailureClass.PRE_EXISTING, same_env=same, base=base_other),
        )
        is False
    )
    assert (
        pre_existing_untouched(
            str(repo),
            "main",
            FailureClass.PRE_EXISTING.value,
            IDS,
            Diagnosis(FailureClass.PRE_EXISTING, same_env=same, base=base_diff),
        )
        is False
    )
    assert pre_existing_untouched(str(tmp_path), "main", FailureClass.PRE_EXISTING.value, IDS, matching) is False
    assert pre_existing_untouched(str(repo), "missing-ref", FailureClass.PRE_EXISTING.value, IDS, matching) is False

    (repo / "tests" / "test_a.py").write_text("def test_alpha(): assert 1 == 2\n")
    assert pre_existing_untouched(str(repo), "main", FailureClass.PRE_EXISTING.value, IDS, matching) is False


class _SteppingClock:
    def __init__(self, step: float) -> None:
        self.now, self.step = 0.0, step

    def monotonic(self) -> float:
        self.now += self.step
        return self.now


@pytest.mark.parametrize(
    ("returncode", "raised", "ran"),
    [(0, None, True), (1, None, True), (None, OSError("uv"), False)],
)
def test_a_failing_id_rerun_reports_the_seconds_of_its_own_process(
    monkeypatch: pytest.MonkeyPatch, returncode: int | None, raised: Exception | None, ran: bool
) -> None:
    monkeypatch.setattr(test_failure_classify, "time", _SteppingClock(4.0))

    def session(argv: list[str], cwd: str, timeout: float, env: Mapping[str, str]) -> subprocess.CompletedProcess:
        if raised is not None:
            raise raised
        return subprocess.CompletedProcess(argv, returncode, "", "")

    rerun = run_failing_ids(IDS, {}, "/nonexistent", session)

    assert (rerun.ran, rerun.seconds) == (ran, 4.0)


def test_rerun_equality_ignores_the_seconds() -> None:
    assert RerunResult(passed=True, seconds=4.0) == PASS
    assert dataclasses.replace(NOT_RUN, seconds=1.5) == NOT_RUN


def test_a_base_snapshot_without_a_merge_base_attempts_no_process(tmp_path: Path) -> None:
    checked_git(tmp_path, "init", "-q")

    assert BaseSnapshot(str(tmp_path), "no-such-branch")(IDS).seconds is None


UNREADABLE_OBJECT = "ce013625030ba8dba906f756967f9e9ca394464a"


@pytest.fixture
def base_commit(tmp_path: Path) -> tuple[Path, str]:
    repo = tmp_path / "repo"
    repo.mkdir()
    checked_git(repo, "init", "-q")
    (repo / "base.txt").write_text("base\n", encoding="utf-8")
    checked_git(repo, "add", "base.txt")
    checked_git(repo, "commit", "-q", "-m", "base")
    return repo, checked_git(repo, "rev-parse", "HEAD")


def _archive_fails(monkeypatch: pytest.MonkeyPatch, failures: int) -> list[list[str]]:
    real_run = subprocess.run
    failed: list[list[str]] = []
    stderr = f"error: unable to open loose object {UNREADABLE_OBJECT}: Permission denied\n"

    def run(command: list[str], *args: Any, **kwargs: Any) -> Any:
        if "archive" in command and len(failed) < failures:
            failed.append(list(command))
            return subprocess.CompletedProcess(command, 128, "", stderr)
        return real_run(command, *args, **kwargs)

    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.setattr(git_object_retry, "wait_before_retry", lambda _seconds: None)
    monkeypatch.setattr(git_object_retry, "retry_wait_budget", git_object_retry.WaitBudget())
    return failed


def test_base_snapshot_archive_retries_a_transient_unreadable_object(
    base_commit: tuple[Path, str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, commit = base_commit
    root = tmp_path / "snapshot"
    root.mkdir()
    failed = _archive_fails(monkeypatch, 1)
    assert test_failure_classify._extract_snapshot(str(repo), commit, str(root))
    assert len(failed) == 1
    assert (root / "base.txt").read_text(encoding="utf-8") == "base\n"


def test_base_snapshot_lasting_unreadable_object_is_not_run_and_logs_the_note(
    base_commit: tuple[Path, str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    repo, commit = base_commit
    root = tmp_path / "snapshot"
    root.mkdir()
    failed = _archive_fails(monkeypatch, 99)
    with caplog.at_level(logging.WARNING):
        assert not test_failure_classify._extract_snapshot(str(repo), commit, str(root))
    assert len(failed) == git_object_retry.MAX_ATTEMPTS
    assert list(root.iterdir()) == []
    expected_note = git_object_retry.lasting_failure_note(
        UNREADABLE_OBJECT, git_object_retry.MAX_ATTEMPTS, sum(git_object_retry.RETRY_WAITS_SECONDS)
    )
    assert any(expected_note in record.getMessage() for record in caplog.records)
