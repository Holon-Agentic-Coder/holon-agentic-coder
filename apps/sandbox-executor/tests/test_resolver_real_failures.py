from __future__ import annotations

import subprocess
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor.entrypoint import resolver_doc_only, resolver_test_failure, review_loop, review_loop_verify
from sandbox_executor.entrypoint.executor_impacted_tests import FULL_SUITE_COMMAND
from sandbox_executor.entrypoint.review_failure_detail import with_short_summary
from sandbox_executor.entrypoint.review_markdown_gate import MarkdownGateOutcome
from sandbox_executor.entrypoint.targeted_test_mode import ReviewTestRun
from sandbox_executor.entrypoint.uv_lock import frozen_env

from tests.process_helpers import checked_git

_PYPROJECT = """\
[project]
name = "sample"
version = "0.1.0"

[tool.pytest.ini_options]
pythonpath = ["."]

[tool.taskipy.tasks]
test = "pytest"
"""
PYTEST_COMMAND = ("uv", "run", "pytest", "-q")
_RUNNER_PHRASES = "INTERNALERROR> x\nno tests ran\n!!! Exit: x !!!\n=== ERRORS ===\nERROR: not found: x"


def _write_files(repo: Path, files: Mapping[str, str | None]) -> list[str]:
    touched: list[str] = []
    for rel, content in files.items():
        target = repo / rel
        if content is None:
            if target.exists():
                target.unlink()
            touched.append(rel)
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
        touched.append(rel)
    return touched


def _stage_and_commit(repo: Path, paths: list[str], message: str) -> None:
    if paths:
        checked_git(repo, "add", "--", *paths)
    checked_git(repo, "commit", "-q", "-m", message)


def make_repo(tmp_path: Path, base_files: Mapping[str, str], feature_files: Mapping[str, str | None]) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir(parents=True)
    checked_git(repo, "init", "-q", "-b", "main")
    checked_git(repo, "config", "user.name", "Resolver Test")
    checked_git(repo, "config", "user.email", "resolver@example.com")
    base_all = {"pyproject.toml": _PYPROJECT, **base_files}
    _stage_and_commit(repo, _write_files(repo, base_all), "base")
    checked_git(repo, "checkout", "-q", "-b", "feature")
    if feature_files:
        _stage_and_commit(repo, _write_files(repo, feature_files), "feature")
    return repo


def enable_real_resolver(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("UV_PROJECT_ENVIRONMENT", sys.prefix)
    monkeypatch.setenv("UV_NO_SYNC", "1")
    for name in ("UV_FROZEN", "GIT_DIR", "GIT_WORK_TREE", "CI", "PYTEST_ADDOPTS", "PYTEST_XDIST_WORKER"):
        monkeypatch.delenv(name, raising=False)
    for seam in ("resolver_failure_loop", "resolver_serial_rerun"):
        monkeypatch.setattr(resolver_test_failure, seam, getattr(resolver_test_failure, f"_default_{seam}"))


def run_real_verdict(
    repo: Path, monkeypatch: pytest.MonkeyPatch, command: tuple[str, ...] = FULL_SUITE_COMMAND, *, ci: str | None = None
) -> resolver_test_failure.ResolverTestVerdict:
    enable_real_resolver(monkeypatch)
    if ci is not None:
        monkeypatch.setenv("CI", ci)
    verdicts: list[resolver_test_failure.ResolverTestVerdict] = []

    def kept_verdict(*args: Any, **selection: Any) -> resolver_test_failure.ResolverTestVerdict:
        verdicts.append(resolver_test_failure.resolver_test_verdict(*args, **selection))
        return verdicts[-1]

    monkeypatch.setattr(review_loop_verify, "resolver_test_verdict", kept_verdict)
    planned = review_loop_verify._PrePushTests(command, with_short_summary(frozen_env(cwd=str(repo))))
    outcome = review_loop_verify._run_pre_push_tests(str(repo), 1, review_loop.run_cmd, planned, ReviewTestRun())
    [verdict] = verdicts
    assert outcome[:2] == (True, verdict.cleared)
    return verdict


def test_real_must_clear_plain_assert_shortened_location_and_error_logging(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    deep_path = "tests/a/very/deeply/nested/directory/structure/for/shortened/paths/test_deep_fail.py"
    base_files = {
        "src/app.py": "VALUE = 1\n",
        "tests/test_plain.py": "def test_plain() -> None:\n    assert 1 == 2\n",
        deep_path: (
            "from pathlib import Path\n"
            "def test_nested() -> None:\n"
            "    assert False, f'missing {Path(__file__).resolve()}'\n"
        ),
        "tests/test_logged.py": (
            "import logging\n"
            "def test_logs_error() -> None:\n"
            "    logging.error('simulated error log line')\n"
            "    assert False, 'logged failure'\n"
        ),
        "tests/test_fixtures.py": (
            "import pytest\n"
            "def test_fixtures(monkeypatch, tmp_path, capsys) -> None:\n    assert 1 == 2\n"
            "class TestGroup:\n    def test_method(self) -> None:\n        assert 1 == 2\n"
            "@pytest.mark.parametrize('thing', [object()])\n"
            "def test_object(thing) -> None:\n    assert 1 == 2\n"
        ),
        "tests/test_phrases.py": f"def test_phrases(): print({_RUNNER_PHRASES!r}); assert False\n",
    }
    repo = make_repo(tmp_path, base_files, {"src/app.py": "VALUE = 2\n"})

    verdict = run_real_verdict(repo, monkeypatch)

    assert verdict.cleared, verdict.note
    cleared_ids = [
        "tests/test_plain.py::test_plain",
        f"{deep_path}::test_nested",
        "tests/test_logged.py::test_logs_error",
        "tests/test_phrases.py::test_phrases",
        "tests/test_fixtures.py::test_fixtures",
        "tests/test_fixtures.py::TestGroup::test_method",
        "tests/test_fixtures.py::test_object[thing0]",
    ]
    assert verdict.test_runs[-1]["cleared_failures"] == sorted(cleared_ids)


def test_real_doc_only_repo_scan_clears_existing_and_blocks_tmp_folder_swap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    scan_rel = resolver_doc_only._REPO_WIDE_SCAN_TESTS[0]
    scan_code = (
        "from pathlib import Path\n\n"
        "def test_markdown_scan() -> None:\n"
        "    root = Path(__file__).resolve().parents[3]\n"
        "    bad = sorted(str(p) for p in root.rglob('*.md') if 'BAD_MARKER' in p.read_text(encoding='utf-8'))\n"
        "    assert not bad, f'violations: {bad}'\n"
    )
    enable_real_resolver(monkeypatch)

    def real_run_cmd(args: list[str], cwd: str | None = None, env: dict[str, str] | None = None, check: bool = True):
        base_env = env if env is not None else frozen_env(cwd=cwd)
        merged = {**base_env, "UV_PROJECT_ENVIRONMENT": sys.prefix}
        return subprocess.run(args, cwd=cwd, env=merged, capture_output=True, text=True, check=check)

    callbacks = review_loop_verify.VerifyCallbacks(
        run_cmd=real_run_cmd,
        check_lockfile=lambda _repo: None,
        run_markdown_gate=lambda *_a, **_k: MarkdownGateOutcome(),
    )

    clear_repo = make_repo(
        tmp_path / "clear",
        {scan_rel: scan_code, "notes/existing.md": "BAD_MARKER\n", "notes/readme.md": "v1\n"},
        {},
    )
    (clear_repo / "notes" / "readme.md").write_text("v2\n", encoding="utf-8")
    assert review_loop_verify._verify_tests(str(clear_repo), 1, callbacks=callbacks) == (True, True, None)

    block_repo = make_repo(
        tmp_path / "block",
        {scan_rel: scan_code, "notes/tmp/old.md": "BAD_MARKER\n"},
        {},
    )
    (block_repo / "notes" / "tmp" / "old.md").unlink()
    (block_repo / "notes" / "tmp" / "new.md").write_text("BAD_MARKER\n", encoding="utf-8")
    lint_ok, tests_ok, message = review_loop_verify._verify_tests(str(block_repo), 1, callbacks=callbacks)
    assert lint_ok is True and tests_ok is False and message is not None


@pytest.mark.parametrize(
    ("name", "case"),
    [
        ("hex_value", ("VAL = '0x1111'\n", "VAL = '0x2222'\n", "import mod\ndef test_x(): assert False, mod.VAL\n")),
        (
            "tmp_path",
            ("VAL = '/tmp/a/x'\n", "VAL = '/tmp/b/x'\n", "import mod\ndef test_x(): assert False, mod.VAL\n"),
        ),
        ("digits", ("VAL = 'count 1'\n", "VAL = 'count 2'\n", "import mod\ndef test_x(): assert False, mod.VAL\n")),
        (
            "long_list",
            (
                "VAL = list(range(200))\n",
                "VAL = [*range(199), 999]\n",
                "import mod\ndef test_x(): assert mod.VAL == []\n",
            ),
        ),
        (
            "long_list_argument",
            (
                "VAL = list(range(200))\n",
                "VAL = [*range(100), 999, *range(101, 200)]\n",
                "import mod, pytest\n"
                "@pytest.fixture\n"
                "def rows(): return mod.VAL\n"
                "def test_x(rows): raise ValueError('same')\n",
            ),
        ),
        (
            "after_separator",
            (
                "VAL = 'line-a'\n",
                "VAL = 'line-b'\n",
                "import mod\ndef test_x():\n    print('=====\\n' + mod.VAL)\n    assert False, 'same'\n",
            ),
        ),
        (
            "extra_violation_line",
            (
                "VAL = 'err\\n- a.md'\n",
                "VAL = 'err\\n- a.md\\n- b.md'\n",
                "import mod\ndef test_x(): assert False, mod.VAL\n",
            ),
        ),
        (
            "deep_tb_exc_type",
            (
                "EXC = ValueError\n",
                "EXC = RuntimeError\n",
                "import mod\n"
                "def f(n):\n"
                "    if n <= 0:\n"
                "        raise mod.EXC('boom')\n"
                "    return f(n - 1)\n"
                f"def test_{'long_' * 20}case():\n"
                "    f(25)\n",
            ),
        ),
    ],
)
def test_real_must_block_value_path_list_separator_digit_and_exc_differences(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str, case: tuple[str, str, str]
) -> None:
    base_mod, feature_mod, test_code = case
    repo = make_repo(
        tmp_path / name,
        {"mod.py": base_mod, "tests/test_case.py": test_code},
        {"mod.py": feature_mod},
    )
    verdict = run_real_verdict(repo, monkeypatch)
    assert not verdict.cleared, f"{name} unexpectedly cleared: {verdict.note}"
    assert "failure records differ from the base" in verdict.note


@pytest.mark.parametrize(
    ("name", "extra_files"),
    [
        (
            "pytrace_false_plus_exit",
            {
                "tests/test_a.py": (
                    "import pytest\n"
                    "def test_1(): pytest.fail('no tb', pytrace=False)\n"
                    "def test_2(): pytest.exit('stop')\n"
                )
            },
        ),
        (
            "failure_plus_exit_with_the_code_of_failed_tests",
            {
                "tests/test_a.py": (
                    "import pytest\n"
                    "@pytest.fixture\n"
                    "def ends_session(): yield; pytest.exit('stop', 1)\n"
                    "def test_1(ends_session): assert False\n"
                )
            },
        ),
        ("pytest_exit", {"tests/test_a.py": "import pytest\ndef test_1(): pytest.exit('stop')\n"}),
        ("interrupt", {"tests/test_a.py": "def test_1(): raise KeyboardInterrupt()\n"}),
        (
            "internal_error",
            {
                "tests/conftest.py": "def pytest_runtest_makereport(item, call): raise RuntimeError('internal')\n",
                "tests/test_a.py": "def test_1(): assert False\n",
            },
        ),
        ("no_tests_found", {"tests/test_a.py": "X = 1\n"}),
        (
            "session_level_check",
            {
                "tests/conftest.py": ("def pytest_sessionfinish(session, exitstatus):\n    session.exitstatus = 1\n"),
                "tests/test_a.py": "def test_1(): assert False\n",
            },
        ),
    ],
)
def test_real_must_block_non_failure_session_terminations(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str, extra_files: Mapping[str, str]
) -> None:
    repo = make_repo(tmp_path / name, {"src.py": "X = 1\n", **extra_files}, {"src.py": "X = 2\n"})
    verdict = run_real_verdict(repo, monkeypatch)
    assert not verdict.cleared, f"{name} unexpectedly cleared: {verdict.note}"


def test_real_must_block_over_fifty_plus_one_new_and_mixed_and_renamed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    many_tests = "\n".join(f"def test_{i:03d}(): assert False, 'base'" for i in range(52))
    many_repo = make_repo(
        tmp_path / "many",
        {
            "mod.py": "NEW = False\n",
            "tests/test_many.py": many_tests + "\nimport mod\ndef test_999_new(): assert not mod.NEW\n",
        },
        {"mod.py": "NEW = True\n"},
    )
    assert not run_real_verdict(many_repo, monkeypatch).cleared

    mixed_repo = make_repo(
        tmp_path / "mixed",
        {
            "mod.py": "OK = True\n",
            "tests/test_m.py": "import mod\ndef test_old(): assert False\ndef test_new(): assert mod.OK\n",
        },
        {"mod.py": "OK = False\n"},
    )
    assert not run_real_verdict(mixed_repo, monkeypatch).cleared

    renamed_repo = make_repo(
        tmp_path / "renamed",
        {"tests/test_r.py": "import pytest\n@pytest.mark.parametrize('x', [1])\ndef test_p(x): assert False\n"},
        {"tests/test_r.py": "import pytest\n@pytest.mark.parametrize('x', [2])\ndef test_p(x): assert False\n"},
    )
    assert not run_real_verdict(renamed_repo, monkeypatch).cleared


def test_real_must_block_base_setup_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    setup_err_repo = make_repo(
        tmp_path / "setup_err",
        {
            "flag.py": "BROKEN_SETUP = True\n",
            "tests/conftest.py": (
                "import pytest, flag\n"
                "@pytest.fixture(autouse=True)\n"
                "def check_setup():\n"
                "    if flag.BROKEN_SETUP:\n"
                "        raise RuntimeError('base setup error')\n"
            ),
            "tests/test_s.py": "def test_fail(): assert False, 'real'\n",
        },
        {"flag.py": "BROKEN_SETUP = False\n"},
    )
    assert not run_real_verdict(setup_err_repo, monkeypatch).cleared


def test_real_must_clear_failure_printing_fatal_markers_and_not_found(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    test_code = (
        "def test_noisy() -> None:\n"
        "    print('INTERNALERROR> simulated\\n!!! Exit: fake\\nERROR: not found: fake')\n"
        "    assert False, 'no tests ran'\n"
    )
    repo = make_repo(tmp_path, {"mod.py": "X = 1\n", "tests/test_noisy.py": test_code}, {"mod.py": "X = 2\n"})
    verdict = run_real_verdict(repo, monkeypatch)
    assert verdict.cleared, verdict.note
    assert verdict.test_runs[-1]["cleared_failures"] == ["tests/test_noisy.py::test_noisy"]
