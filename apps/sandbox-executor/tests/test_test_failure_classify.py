from collections.abc import Mapping
from pathlib import Path

import pytest
from sandbox_executor.entrypoint.test_failure_classify import (
    NOT_RUN,
    Diagnosis,
    FailureClass,
    RerunResult,
    changed_paths_since_merge_base,
    classify,
    diagnose,
    failing_files_untouched,
    file_of_test_node,
    pre_existing_untouched,
    scrubbed_environment,
    signatures_match_base,
)

from tests.shallow_wrapper_helpers import checked_git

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
