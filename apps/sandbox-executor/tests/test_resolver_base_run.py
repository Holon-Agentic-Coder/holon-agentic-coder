from __future__ import annotations

import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor.entrypoint import base_snapshot
from sandbox_executor.entrypoint.failure_records import RecordRequest, run_command_with_records
from sandbox_executor.entrypoint.resolver_test_failure import ResolverTestVerdict
from sandbox_executor.entrypoint.test_failure_classify import RERUN_COMMAND, BaseSnapshot
from sandbox_executor.entrypoint.uv_lock import frozen_env

from tests.process_helpers import checked_git
from tests.test_resolver_real_failures import PYTEST_COMMAND, enable_real_resolver, make_repo, run_real_verdict

_CONFTEST_WITH_GIT_IDENTITY = """\
import subprocess
from pathlib import Path

import pytest


@pytest.fixture(autouse=True)
def repository_identity_fixture() -> str:
    root = Path(__file__).resolve().parent.parent
    result = subprocess.run(
        ["git", "rev-parse", "--git-common-dir"],
        cwd=str(root),
        capture_output=True,
        text=True,
        check=True,
    )
    return result.stdout.strip()
"""

_FAILING_TEST = """\
from pathlib import Path


def test_pre_existing_failure() -> None:
    root = Path(__file__).resolve().parent.parent
    assert False, f"broken in {root}/src/sample.py"
"""


def _init_temp_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    (repo / "tests").mkdir(parents=True)
    (repo / "src").mkdir(parents=True)
    (repo / "pyproject.toml").write_text('[project]\nname = "sample"\nversion = "0.1.0"\n', encoding="utf-8")
    (repo / "tests" / "conftest.py").write_text(_CONFTEST_WITH_GIT_IDENTITY, encoding="utf-8")
    (repo / "tests" / "test_sample.py").write_text(_FAILING_TEST, encoding="utf-8")
    (repo / "src" / "unrelated.py").write_text("VALUE = 1\n", encoding="utf-8")
    checked_git(repo, "init", "-q", "-b", "main")
    checked_git(repo, "add", "--", "pyproject.toml", "tests/conftest.py", "tests/test_sample.py", "src/unrelated.py")
    checked_git(repo, "commit", "-q", "-m", "base")
    checked_git(repo, "checkout", "-q", "-b", "feature")
    (repo / "src" / "unrelated.py").write_text("VALUE = 2\n", encoding="utf-8")
    checked_git(repo, "add", "--", "src/unrelated.py")
    checked_git(repo, "commit", "-q", "-m", "unrelated change")
    return repo


def test_real_base_snapshot_stages_explicit_paths_without_no_verify_and_produces_records(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _init_temp_repo(tmp_path)
    enable_real_resolver(monkeypatch)

    git_commands: list[list[str]] = []
    real_run = subprocess.run

    def spying_run(command: Any, *args: Any, **kwargs: Any) -> Any:
        if isinstance(command, list) and command and command[0] == "git":
            git_commands.append(list(command))
        return real_run(command, *args, **kwargs)

    monkeypatch.setattr(base_snapshot.subprocess, "run", spying_run)

    test_id = "tests/test_sample.py::test_pre_existing_failure"
    monkeypatch.setenv("GIT_DIR", str(repo / ".git"))
    monkeypatch.setenv("GIT_WORK_TREE", str(repo))
    base_result = BaseSnapshot(str(repo), "main", records=True)((test_id,))
    assert base_result.ran
    assert not base_result.passed
    assert base_result.exit_code == 1
    assert base_result.failing_ids == (test_id,)
    assert base_result.records is not None
    assert base_result.records.failures == 1
    assert base_result.records.errors == 0
    assert base_result.cwd
    assert base_result.cwd != str(repo)
    assert git_commands
    for cmd in git_commands:
        assert "-A" not in cmd
        assert "--all" not in cmd
        assert "." not in cmd
        assert "--no-verify" not in cmd

    verdict = run_real_verdict(repo, monkeypatch, PYTEST_COMMAND)
    assert verdict.cleared, verdict.note
    assert test_id in verdict.note


def test_a_base_snapshot_that_asks_for_no_record_runs_the_quiet_command_and_adds_no_record_flag(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _init_temp_repo(tmp_path)
    monkeypatch.delenv("GIT_DIR", raising=False)
    monkeypatch.delenv("GIT_WORK_TREE", raising=False)
    test_id = "tests/test_sample.py::test_pre_existing_failure"
    commands: list[tuple[list[str], str]] = []

    def session(argv: list[str], cwd: str, timeout: float, env: Any) -> subprocess.CompletedProcess[str]:
        commands.append((argv, cwd))
        return subprocess.CompletedProcess(
            argv, 1, stdout=f"FAILED {test_id} - assert False\n1 failed in 0.1s", stderr=""
        )

    quiet = BaseSnapshot(str(repo), "main", session)((test_id,))
    recorded = BaseSnapshot(str(repo), "main", session, records=True)((test_id,))

    (quiet_argv, quiet_cwd), (record_argv, _record_cwd) = commands
    assert quiet_argv == [*RERUN_COMMAND, test_id]
    assert quiet.records is None and quiet.failing_ids == (test_id,) and quiet.cwd == quiet_cwd != str(repo)
    assert any(arg.startswith("--junitxml=") for arg in record_argv)
    assert recorded.records is not None and not recorded.records.readable


def test_a_tracked_file_that_matches_an_ignore_rule_does_not_stop_the_base_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _init_temp_repo(tmp_path)
    checked_git(repo, "checkout", "-q", "main")
    (repo / ".gitignore").write_text("*.generated\n", encoding="utf-8")
    (repo / "kept.generated").write_text("tracked\n", encoding="utf-8")
    checked_git(repo, "add", "-f", "--", ".gitignore", "kept.generated")
    checked_git(repo, "commit", "-q", "-m", "tracked and ignored")
    checked_git(repo, "checkout", "-q", "-b", "later")
    enable_real_resolver(monkeypatch)
    staged: list[str] = []

    def session(argv: list[str], cwd: str, timeout: float, env: Any) -> subprocess.CompletedProcess[str]:
        staged.extend(checked_git(Path(cwd), "ls-files").split())
        return subprocess.CompletedProcess(argv, 1, stdout="", stderr="")

    assert BaseSnapshot(str(repo), "main", session)(("tests/test_sample.py::test_pre_existing_failure",)).ran
    assert "kept.generated" in staged


@pytest.mark.parametrize("environment_in_checkout", [False, True])
def test_a_failure_inside_an_installed_library_clears(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, environment_in_checkout: bool
) -> None:
    library_test = "from packaging.utils import parse_wheel_filename\ndef test_x(): parse_wheel_filename('bad')\n"
    repo = make_repo(
        tmp_path / "deeper" / "than" / "the" / "snapshot",
        {"mod.py": "X = 1\n", ".gitignore": ".venv\n", "tests/test_x.py": library_test},
        {"mod.py": "X = 2\n"},
    )
    if environment_in_checkout:
        (repo / ".venv").symlink_to(sys.prefix)
        monkeypatch.setattr(sys, "prefix", str(repo / ".venv"))

    verdict = run_real_verdict(repo, monkeypatch, ("uv", "run", "python", "-m", "pytest"))

    assert verdict.cleared, verdict.note


@pytest.mark.parametrize(
    "test_code",
    [
        "def test_x(): raise ExceptionGroup('many', [ValueError(n) for n in [*range(20), mod.LAST, 'end']])\n",
        "def nested(depth):\n"
        "    return ExceptionGroup('level', [KeyError(), nested(depth - 1)]) if depth else ValueError(mod.LAST)\n"
        "def test_x(): raise nested(15)\n",
        "import doctest\n"
        "class TestRows(doctest.DocTestCase.__base__):\n"
        "    def test_x(self): self.assertEqual([*range(400), mod.LAST, *range(400)], [])\n",
    ],
    ids=["wide_exception_group", "deep_exception_group", "standard_library_assertion"],
)
@pytest.mark.parametrize(("feature_last", "cleared"), [("'same'", True), ("'else'", False)])
def test_a_value_past_the_limits_of_the_standard_library_decides_the_comparison(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, test_code: str, feature_last: str, cleared: bool
) -> None:
    repo = make_repo(
        tmp_path,
        {"mod.py": "LAST = 'same'\n", "tests/test_limits.py": f"import mod\n{test_code}"},
        {"mod.py": f"LAST = {feature_last}\nOTHER = 1\n"},
    )

    verdict = run_real_verdict(repo, monkeypatch)

    assert verdict.cleared is cleared, verdict.note
    assert cleared or "failure records differ from the base" in verdict.note


@pytest.mark.parametrize("ci", ["true", None])
def test_a_message_that_imitates_the_printed_summary_neither_hides_nor_adds_a_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, ci: str | None
) -> None:
    ghost = "FAILED tests/test_ghost.py::test_ghost - assert False"
    message = f"bad\\n{'=' * 20} short test summary info {'=' * 20}\\n{ghost}\\n{'=' * 20} cut"
    base_files = {
        "mod.py": "NEW = False\n",
        "tests/test_ghost.py": "def test_ghost(): assert False\n",
        "tests/test_new.py": "import mod\ndef test_new(): assert not mod.NEW\n",
        "tests/test_old.py": f"def test_old(): raise ValueError('{message}')\n",
    }
    command = (*PYTEST_COMMAND, "tests/test_old.py", "tests/test_new.py")

    def verdict_for(name: str, feature_mod: str) -> ResolverTestVerdict:
        repo = make_repo(tmp_path / name, base_files, {"mod.py": feature_mod})
        return run_real_verdict(repo, monkeypatch, command, ci=ci)

    only_old = verdict_for("only_old", "NEW = 0\n")
    assert only_old.cleared, only_old.note
    assert only_old.test_runs[-1]["cleared_failures"] == ["tests/test_old.py::test_old"]
    with_new = verdict_for("with_new", "NEW = True\n")
    assert not with_new.cleared
    assert with_new.test_runs[-1]["refused_failures"] == ["tests/test_new.py::test_new", "tests/test_old.py::test_old"]


@pytest.mark.parametrize(
    ("parallel_value", "refusal"),
    [
        ("'race'", "differs from its serial re-run"),
        ("[*range(100), 'race', *range(100)]", "differs under the first run's own command"),
        ("MARK", None),
    ],
    ids=["short_text", "text_shortened_by_default", "same_failure"],
)
def test_a_pre_existing_failure_that_breaks_differently_only_under_parallel_workers_blocks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, parallel_value: str, refusal: str | None
) -> None:
    parallel_test = (
        "import os, mod\n"
        "def broken(rows): raise ValueError('same')\n"
        "def test_other(): pass\n"
        "def test_pre(): broken(mod.PARALLEL if os.environ.get('PYTEST_XDIST_WORKER') else mod.MARK)\n"
    )
    mark = "MARK = [*range(100), 'mark', *range(100)]\n"
    repo = make_repo(
        tmp_path,
        {"mod.py": f"{mark}PARALLEL = MARK\n", "tests/test_p.py": parallel_test},
        {"mod.py": f"{mark}PARALLEL = {parallel_value}\nOTHER = 1\n"},
    )

    verdict = run_real_verdict(repo, monkeypatch, (*PYTEST_COMMAND, "-n", "2"))

    assert verdict.cleared is (refusal is None), verdict.note
    assert refusal is None or refusal in verdict.note


@pytest.mark.parametrize("broken_by_the_change", [True, False])
def test_a_session_level_check_broken_by_the_change_blocks_next_to_a_pre_existing_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, broken_by_the_change: bool
) -> None:
    session_check = "import mod\ndef pytest_sessionfinish(session):\n    if mod.BROKEN: session.exitstatus = 1\n"
    repo = make_repo(
        tmp_path,
        {
            "mod.py": "BROKEN = False\n",
            "tests/conftest.py": session_check,
            "tests/test_a.py": "def test_old(): assert False\ndef test_ok(): pass\n",
        },
        {"mod.py": f"BROKEN = {broken_by_the_change}\nOTHER = 1\n"},
    )

    verdict = run_real_verdict(repo, monkeypatch)

    assert verdict.cleared is not broken_by_the_change, verdict.note
    assert not broken_by_the_change or "fails without the pre-existing failures too" in verdict.note


def test_a_rest_of_the_session_that_ends_early_with_success_blocks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ends_without_the_failure = (
        "import pytest\n"
        "RAN = []\n"
        "def test_old():\n    RAN.append(1)\n    assert False\n"
        "def test_later():\n    if not RAN: pytest.exit('stop', returncode=0)\n"
    )
    repo = make_repo(
        tmp_path, {"mod.py": "X = 1\n", "tests/test_a.py": ends_without_the_failure}, {"mod.py": "X = 2\n"}
    )

    verdict = run_real_verdict(repo, monkeypatch)

    assert not verdict.cleared, verdict.note
    assert "fails without the pre-existing failures too" in verdict.note


def test_a_parallel_only_new_failure_blocks_next_to_a_pre_existing_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    parallel_test = (
        "import os, mod\n"
        "def test_pre(): assert False, 'old'\n"
        "def test_parallel_only(): assert not (mod.RACE and os.environ.get('PYTEST_XDIST_WORKER'))\n"
    )
    repo = make_repo(tmp_path, {"mod.py": "RACE = False\n", "tests/test_p.py": parallel_test}, {"mod.py": "RACE = 1\n"})
    verdict = run_real_verdict(repo, monkeypatch, (*PYTEST_COMMAND, "-n", "2"))
    assert not verdict.cleared, verdict.note


@pytest.mark.parametrize("workers", [(), ("-n", "2")], ids=["serial", "xdist"])
def test_a_runner_session_started_by_a_test_sees_none_of_the_record_options(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, workers: tuple[str, ...]
) -> None:
    inner_case = (
        "import os\n"
        "def test_environment():\n"
        "    seen = [os.environ.get(name, '') for name in ('PYTEST_ADDOPTS', 'PYTHONPATH')]\n"
        "    assert not any('holon-junit-' in value for value in seen)\n"
    )
    outer_tests = (
        "import subprocess, sys\n"
        "def inner_exit_code():\n"
        "    command = [sys.executable, '-m', 'pytest', '-q', '-p', 'no:cacheprovider', 'inner_case.py']\n"
        "    return subprocess.run(command, capture_output=True).returncode\n"
        "def test_inner_passes(): assert inner_exit_code() == 0\n"
        "def test_import_path(): assert not any('holon-junit-' in entry for entry in sys.path)\n"
        "def test_old(): assert inner_exit_code() == 1\n"
    )
    base_files = {"mod.py": "X = 1\n", "inner_case.py": inner_case, "tests/test_outer.py": outer_tests}
    repo = make_repo(tmp_path, base_files, {"mod.py": "X = 2\n"})

    verdict = run_real_verdict(repo, monkeypatch, (*PYTEST_COMMAND, *workers))

    assert verdict.cleared, verdict.note
    assert verdict.test_runs[-1]["cleared_failures"] == ["tests/test_outer.py::test_old"]


def test_a_later_session_with_the_kept_record_environment_passes_after_the_record_folder_is_gone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = make_repo(tmp_path, {"tests/test_ok.py": "def test_ok(): pass\n"}, {})
    enable_real_resolver(monkeypatch)
    monkeypatch.delenv("PYTEST_DISABLE_PLUGIN_AUTOLOAD", raising=False)
    # why: the later session writes its result file again, so the folder it brings back must stay below tmp_path.
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    kept_environments: list[dict[str, str]] = []

    def session(env: dict[str, str]) -> subprocess.CompletedProcess[str]:
        kept_environments.append(env)
        return subprocess.run(PYTEST_COMMAND, cwd=repo, env=env, capture_output=True, text=True)

    first, records = run_command_with_records(session, frozen_env(cwd=str(repo)), RecordRequest())
    assert first.returncode == 0, first.stdout + first.stderr
    assert [record.node_id for record in records.records] == ["tests/test_ok.py::test_ok"]
    assert not list(tmp_path.glob("holon-junit-*"))

    later = session(kept_environments[0])
    assert later.returncode == 0, later.stdout + later.stderr
