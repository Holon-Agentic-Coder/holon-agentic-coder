from __future__ import annotations

import subprocess
import sys
from collections.abc import Mapping
from pathlib import Path

import pytest
from sandbox_executor.entrypoint import resolver_doc_only, resolver_test_failure, review_loop_verify
from sandbox_executor.entrypoint.review_failure_detail import with_short_summary
from sandbox_executor.entrypoint.review_markdown_gate import MarkdownGateOutcome
from sandbox_executor.entrypoint.test_measurement import measure_from_result
from sandbox_executor.entrypoint.uv_lock import frozen_env

from tests.process_helpers import checked_git

_PYPROJECT = '[project]\nname = "sample"\nversion = "0.1.0"\n'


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


def _make_repo(tmp_path: Path, base_files: Mapping[str, str], feature_files: Mapping[str, str | None]) -> Path:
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


def _real_env(repo: Path) -> dict[str, str]:
    env = with_short_summary(frozen_env(cwd=str(repo)))
    env["UV_PROJECT_ENVIRONMENT"] = sys.prefix
    env.pop("GIT_DIR", None)
    env.pop("GIT_WORK_TREE", None)
    return env


def _enable_real_resolver(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("UV_PROJECT_ENVIRONMENT", sys.prefix)
    monkeypatch.setenv("UV_NO_SYNC", "1")
    monkeypatch.delenv("UV_FROZEN", raising=False)
    monkeypatch.delenv("GIT_DIR", raising=False)
    monkeypatch.delenv("GIT_WORK_TREE", raising=False)
    for seam in ("resolver_failure_loop", "resolver_serial_rerun"):
        monkeypatch.setattr(resolver_test_failure, seam, getattr(resolver_test_failure, f"_default_{seam}"))


def _run_real_first_and_verdict(
    repo: Path, monkeypatch: pytest.MonkeyPatch, *, pytest_args: tuple[str, ...] = ()
) -> resolver_test_failure.ResolverTestVerdict:
    _enable_real_resolver(monkeypatch)
    cmd = ["uv", "run", "--no-sync", "python", "-m", "pytest", *pytest_args]
    env = _real_env(repo)
    initial = subprocess.run(cmd, cwd=str(repo), env=env, capture_output=True, text=True, check=False)
    assert initial.returncode != 0

    def run_selection() -> tuple[object, str]:
        rerun = subprocess.run(cmd, cwd=str(repo), env=env, capture_output=True, text=True, check=False)
        out = "\n".join(part for part in (rerun.stdout, rerun.stderr) if part)
        return measure_from_result(rerun), out

    return resolver_test_failure.resolver_test_verdict(str(repo), initial, run_selection=run_selection)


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
    }
    repo = _make_repo(tmp_path, base_files, {"src/app.py": "VALUE = 2\n"})

    verdict = _run_real_first_and_verdict(repo, monkeypatch)

    assert verdict.cleared, verdict.note
    cleared_ids = [
        "tests/test_plain.py::test_plain",
        f"{deep_path}::test_nested",
        "tests/test_logged.py::test_logs_error",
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
    _enable_real_resolver(monkeypatch)

    def real_run_cmd(args: list[str], cwd: str | None = None, env: dict[str, str] | None = None, check: bool = True):
        base_env = env if env is not None else frozen_env(cwd=cwd)
        merged = {**base_env, "UV_PROJECT_ENVIRONMENT": sys.prefix}
        return subprocess.run(args, cwd=cwd, env=merged, capture_output=True, text=True, check=check)

    callbacks = review_loop_verify.VerifyCallbacks(
        run_cmd=real_run_cmd,
        check_lockfile=lambda _repo: None,
        run_markdown_gate=lambda *_a, **_k: MarkdownGateOutcome(),
    )

    clear_repo = _make_repo(
        tmp_path / "clear",
        {scan_rel: scan_code, "notes/existing.md": "BAD_MARKER\n", "notes/readme.md": "v1\n"},
        {},
    )
    (clear_repo / "notes" / "readme.md").write_text("v2\n", encoding="utf-8")
    assert review_loop_verify._verify_tests(str(clear_repo), 1, callbacks=callbacks) == (True, True, None)

    block_repo = _make_repo(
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
    repo = _make_repo(
        tmp_path / name,
        {"mod.py": base_mod, "tests/test_case.py": test_code},
        {"mod.py": feature_mod},
    )
    verdict = _run_real_first_and_verdict(repo, monkeypatch)
    assert not verdict.cleared, f"{name} unexpectedly cleared: {verdict.note}"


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
                "tests/conftest.py": ("def pytest_sessionfinish(session, exitstatus):\n    session.exitstatus = 2\n"),
                "tests/test_a.py": "def test_1(): assert False\n",
            },
        ),
    ],
)
def test_real_must_block_non_failure_session_terminations(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str, extra_files: Mapping[str, str]
) -> None:
    repo = _make_repo(tmp_path / name, {"src.py": "X = 1\n", **extra_files}, {"src.py": "X = 2\n"})
    verdict = _run_real_first_and_verdict(repo, monkeypatch)
    assert not verdict.cleared, f"{name} unexpectedly cleared: {verdict.note}"


def test_real_must_block_over_fifty_plus_one_new_and_mixed_and_renamed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    many_tests = "\n".join(f"def test_{i:03d}(): assert False, 'base'" for i in range(52))
    many_repo = _make_repo(
        tmp_path / "many",
        {
            "mod.py": "NEW = False\n",
            "tests/test_many.py": many_tests + "\nimport mod\ndef test_999_new(): assert not mod.NEW\n",
        },
        {"mod.py": "NEW = True\n"},
    )
    assert not _run_real_first_and_verdict(many_repo, monkeypatch).cleared

    mixed_repo = _make_repo(
        tmp_path / "mixed",
        {
            "mod.py": "OK = True\n",
            "tests/test_m.py": "import mod\ndef test_old(): assert False\ndef test_new(): assert mod.OK\n",
        },
        {"mod.py": "OK = False\n"},
    )
    assert not _run_real_first_and_verdict(mixed_repo, monkeypatch).cleared

    renamed_repo = _make_repo(
        tmp_path / "renamed",
        {"tests/test_r.py": "import pytest\n@pytest.mark.parametrize('x', [1])\ndef test_p(x): assert False\n"},
        {"tests/test_r.py": "import pytest\n@pytest.mark.parametrize('x', [2])\ndef test_p(x): assert False\n"},
    )
    assert not _run_real_first_and_verdict(renamed_repo, monkeypatch).cleared


def test_real_must_block_a_new_failure_that_prints_a_summary_banner_naming_a_base_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    banner = "print('=' * 20 + ' short test summary info ' + '=' * 20)"
    named = "print('FAILED tests/test_old.py::test_old - assert False')"
    repo = _make_repo(
        tmp_path,
        {"tests/test_old.py": "def test_old(): assert False\n"},
        {"tests/test_new.py": f"def test_new():\n    {banner}\n    {named}\n    assert False\n"},
    )
    verdict = _run_real_first_and_verdict(repo, monkeypatch, pytest_args=("tests/test_new.py",))
    assert not verdict.cleared, verdict.note
    assert verdict.test_runs[-1]["refused_failures"] == ["tests/test_new.py::test_new"]


def test_real_must_block_base_setup_error_and_parallel_only_regression(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    setup_err_repo = _make_repo(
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
    assert not _run_real_first_and_verdict(setup_err_repo, monkeypatch).cleared

    parallel_repo = _make_repo(
        tmp_path / "parallel",
        {
            "flag.py": "RACE = False\n",
            "tests/test_p.py": (
                "import os, flag\n"
                "def test_pre(): assert False, 'old'\n"
                "def test_parallel_only():\n"
                "    if flag.RACE and os.environ.get('PYTEST_XDIST_WORKER'):\n"
                "        assert False, 'parallel race'\n"
            ),
        },
        {"flag.py": "RACE = True\n"},
    )
    verdict = _run_real_first_and_verdict(parallel_repo, monkeypatch, pytest_args=("-n", "2"))
    assert not verdict.cleared, verdict.note
