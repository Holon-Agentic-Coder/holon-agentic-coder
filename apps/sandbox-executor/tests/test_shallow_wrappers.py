from __future__ import annotations

import json
import textwrap
import tomllib
from pathlib import Path

import pytest
from sandbox_executor import preflight_cooldown

from scripts import check_shallow_wrappers


def test_detects_single_expression_pass_through_wrappers(tmp_path: Path) -> None:
    module = tmp_path / "wrappers.py"
    module.write_text(
        textwrap.dedent(
            """\
            def return_call_wrapper(x):
                return helper(x)


            def expr_call_wrapper(x):
                helper(x)


            async def async_return_wrapper(x):
                return await async_helper(x)


            async def async_expr_wrapper(x):
                await async_helper(x)


            def subscript_wrapper(a, b):
                return compute(a, b)[0]


            def fallback_wrapper(name):
                return clean(name).strip() or "unknown"
            """
        ),
        encoding="utf-8",
    )

    report = check_shallow_wrappers.evaluate_ratchet(tmp_path, max_count=10, max_ratio=1.0)

    assert report.files_scanned == 1
    assert report.total_functions == 6
    assert report.wrapper_count == 6
    assert [finding.name for finding in report.wrappers] == [
        "return_call_wrapper",
        "expr_call_wrapper",
        "async_return_wrapper",
        "async_expr_wrapper",
        "subscript_wrapper",
        "fallback_wrapper",
    ]


def test_ignores_non_wrappers_decorators_stubs_and_long_functions(tmp_path: Path) -> None:
    module = tmp_path / "non_wrappers.py"
    module.write_text(
        textwrap.dedent(
            """\
            import abc
            import typing


            def multi_statement(x):
                value = transform(x)
                return helper(value)


            def spans_more_than_five_lines(
                a,
                b,
                c,
                d,
            ):
                return helper(a, b, c, d)


            def pass_stub():
                pass


            def ellipsis_stub():
                ...


            @typing.overload
            def overloaded(x: int) -> int:
                return helper(x)


            class Example(abc.ABC):
                @property
                def prop_value(self):
                    return self._fetch()

                @abc.abstractmethod
                def abstract_method(self):
                    return self._fetch()
            """
        ),
        encoding="utf-8",
    )

    report = check_shallow_wrappers.evaluate_ratchet(tmp_path, max_count=0, max_ratio=0.0)

    assert report.files_scanned == 1
    assert report.total_functions == 7
    assert report.wrapper_count == 0
    assert report.wrapper_ratio == 0.0
    assert report.passed


def test_count_ratchet_failure_reports_location_and_exits_nonzero(tmp_path: Path, capsys) -> None:
    module = tmp_path / "sample.py"
    module.write_text(
        textwrap.dedent(
            """\
            def first_wrapper(x):
                return helper(x)


            def second_wrapper(x):
                return helper(x)
            """
        ),
        encoding="utf-8",
    )

    exit_code = check_shallow_wrappers.main(["--root", str(tmp_path), "--max-count", "1", "--max-ratio", "1.0"])

    captured = capsys.readouterr()
    assert exit_code == 1
    assert "count 2 > max 1" in captured.err
    assert "sample.py:1 first_wrapper" in captured.err
    assert "sample.py:5 second_wrapper" in captured.err


def test_ratio_ratchet_failure_exits_nonzero_when_count_within_limit(tmp_path: Path, capsys) -> None:
    module = tmp_path / "ratio.py"
    module.write_text(
        textwrap.dedent(
            """\
            def wrapped(x):
                return helper(x)


            def real_work(x):
                step = x + 1
                return step * 2
            """
        ),
        encoding="utf-8",
    )

    exit_code = check_shallow_wrappers.main(["--root", str(tmp_path), "--max-count", "5", "--max-ratio", "0.25"])

    captured = capsys.readouterr()
    assert exit_code == 1
    assert "ratio 0.5000 > max 0.2500" in captured.err
    assert "ratio.py:1 wrapped" in captured.err


def test_empty_directory_passes_without_zero_division(tmp_path: Path, capsys) -> None:
    exit_code = check_shallow_wrappers.main(
        ["--root", str(tmp_path), "--max-count", "0", "--max-ratio", "0.0", "--json"]
    )

    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    assert exit_code == 0
    assert payload["files_scanned"] == 0
    assert payload["total_functions"] == 0
    assert payload["wrapper_count"] == 0
    assert payload["wrapper_ratio"] == 0.0
    assert payload["passed"] is True
    assert payload["wrappers"] == []


def test_json_cli_output_contains_expected_keys(tmp_path: Path, capsys) -> None:
    module = tmp_path / "pkg" / "mod.py"
    module.parent.mkdir(parents=True)
    module.write_text("def forward(x):\n    return target(x)\n", encoding="utf-8")

    exit_code = check_shallow_wrappers.main(
        ["--root", str(tmp_path), "--max-count", "1", "--max-ratio", "1.0", "--json"]
    )

    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    assert exit_code == 0
    assert set(payload.keys()) == {
        "files_scanned",
        "total_functions",
        "wrapper_count",
        "wrapper_ratio",
        "max_count",
        "max_ratio",
        "passed",
        "wrappers",
    }
    assert payload["wrappers"] == [
        {
            "path": "pkg/mod.py",
            "lineno": 1,
            "end_lineno": 2,
            "name": "forward",
            "line_count": 2,
        }
    ]


def test_syntax_error_file_is_skipped_cleanly(tmp_path: Path) -> None:
    broken = tmp_path / "broken.py"
    broken.write_text("def broken(:\n", encoding="utf-8")

    report = check_shallow_wrappers.evaluate_ratchet(tmp_path, max_count=0, max_ratio=0.0)

    assert report.files_scanned == 1
    assert report.total_functions == 0
    assert report.wrapper_count == 0
    assert report.passed


def test_missing_root_exits_nonzero_with_stderr_error(tmp_path: Path, capsys) -> None:
    missing = tmp_path / "missing"

    exit_code = check_shallow_wrappers.main(["--root", str(missing)])

    captured = capsys.readouterr()
    assert exit_code == 1
    assert captured.out == ""
    assert "does not exist or is not a directory" in captured.err
    assert str(missing) in captured.err
    with pytest.raises(FileNotFoundError):
        check_shallow_wrappers.scan_directory(missing)


def test_non_directory_root_exits_nonzero_with_stderr_error(tmp_path: Path, capsys) -> None:
    file_path = tmp_path / "single.py"
    file_path.write_text("def forward(x):\n    return helper(x)\n", encoding="utf-8")

    exit_code = check_shallow_wrappers.main(["--root", str(file_path)])

    captured = capsys.readouterr()
    assert exit_code == 1
    assert captured.out == ""
    assert "does not exist or is not a directory" in captured.err
    assert str(file_path) in captured.err
    with pytest.raises(NotADirectoryError):
        check_shallow_wrappers.scan_directory(file_path)


def test_current_sandbox_executor_tree_passes_ratchet_and_private_cooldown_wrappers_removed() -> None:
    assert check_shallow_wrappers.main([]) == 0
    for removed_helper in ("_safe_filename", "_canonical_model", "_is_valid_timestamp"):
        assert not hasattr(preflight_cooldown, removed_helper)


def test_multi_root_evaluate_and_cli_aggregate_findings_with_distinct_paths(tmp_path: Path, capsys) -> None:
    root_a = tmp_path / "pkg_a"
    root_b = tmp_path / "pkg_b"
    root_a.mkdir()
    root_b.mkdir()
    (root_a / "mod.py").write_text("def wrap_a(x):\n    return target(x)\n", encoding="utf-8")
    (root_b / "mod.py").write_text(
        "def wrap_b(x):\n    return target(x)\n\ndef real_work(x):\n    y = x + 1\n    return y * 2\n",
        encoding="utf-8",
    )

    report = check_shallow_wrappers.evaluate_ratchet([root_a, root_b], max_count=5, max_ratio=1.0)
    assert report.files_scanned == 2
    assert report.total_functions == 3
    assert report.wrapper_count == 2
    assert [(finding.path, finding.name) for finding in report.wrappers] == [
        ("pkg_a/mod.py", "wrap_a"),
        ("pkg_b/mod.py", "wrap_b"),
    ]

    exit_code = check_shallow_wrappers.main(
        ["--root", str(root_a), "--root", str(root_b), "--max-count", "5", "--max-ratio", "1.0", "--json"]
    )
    payload = json.loads(capsys.readouterr().out)
    assert exit_code == 0
    assert payload["files_scanned"] == 2
    assert payload["total_functions"] == 3
    assert payload["wrapper_count"] == 2
    assert [item["path"] for item in payload["wrappers"]] == ["pkg_a/mod.py", "pkg_b/mod.py"]


def test_relative_multi_root_preserves_root_prefixes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    root_a = tmp_path / "pkg_a"
    root_b = tmp_path / "pkg_b"
    root_a.mkdir()
    root_b.mkdir()
    (root_a / "mod.py").write_text("def wrap_a(x):\n    return target(x)\n", encoding="utf-8")
    (root_b / "mod.py").write_text("def wrap_b(x):\n    return target(x)\n", encoding="utf-8")

    monkeypatch.chdir(tmp_path)

    report = check_shallow_wrappers.evaluate_ratchet([Path("pkg_a"), Path("pkg_b")], max_count=5, max_ratio=1.0)
    assert [(finding.path, finding.name) for finding in report.wrappers] == [
        ("pkg_a/mod.py", "wrap_a"),
        ("pkg_b/mod.py", "wrap_b"),
    ]

    exit_code = check_shallow_wrappers.main(
        ["--root", "pkg_a", "--root", "pkg_b", "--max-count", "5", "--max-ratio", "1.0", "--json"]
    )
    payload = json.loads(capsys.readouterr().out)
    assert exit_code == 0
    assert [item["path"] for item in payload["wrappers"]] == ["pkg_a/mod.py", "pkg_b/mod.py"]


def test_default_scan_roots_cover_non_test_trees_and_skip_absent_optional_roots(tmp_path: Path) -> None:
    repo_root = check_shallow_wrappers.REPO_ROOT
    expected_default_roots = (
        repo_root / "apps" / "sandbox-executor" / "src",
        repo_root / "scripts",
        repo_root / "integration_test",
    )
    assert expected_default_roots == check_shallow_wrappers.DEFAULT_SCAN_ROOTS

    present_src = tmp_path / "src"
    present_scripts = tmp_path / "scripts"
    absent_integration = tmp_path / "integration_test"
    present_src.mkdir()
    present_scripts.mkdir()
    resolved = check_shallow_wrappers.resolve_default_scan_roots((present_src, present_scripts, absent_integration))
    assert resolved == (present_src, present_scripts)

    with pytest.raises(FileNotFoundError):
        check_shallow_wrappers.resolve_default_scan_roots((absent_integration,))


def test_pyproject_lint_task_runs_shallow_wrapper_check() -> None:
    pyproject = tomllib.loads((check_shallow_wrappers.REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    assert "python scripts/check_shallow_wrappers.py" in pyproject["tool"]["taskipy"]["tasks"]["lint"]


def test_refactored_modules_report_zero_shallow_wrappers() -> None:
    repo_root = check_shallow_wrappers.REPO_ROOT
    refactored_modules = (
        repo_root / "scripts" / "check_shallow_wrappers.py",
        repo_root / "scripts" / "self_explaining_diff.py",
        repo_root / "apps" / "sandbox-executor" / "src" / "sandbox_executor" / "flow" / "ledger_reconcile.py",
    )
    for module_path in refactored_modules:
        _, findings = check_shallow_wrappers.scan_file(module_path, repo_root, repo_root)
        assert findings == []
