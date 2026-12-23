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
        "exempted",
        "wrappers",
    }
    assert payload["exempted"] == []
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


def test_scan_directories_aggregates_roots_skips_missing_and_deduplicates(tmp_path: Path) -> None:
    src_root = tmp_path / "src"
    scripts_root = tmp_path / "scripts"
    nested_root = src_root / "nested"
    nested_root.mkdir(parents=True)
    scripts_root.mkdir(parents=True)
    (nested_root / "a.py").write_text("def wrap_a(x):\n    return helper(x)\n", encoding="utf-8")
    (scripts_root / "b.py").write_text("def wrap_b(x):\n    return helper(x)\n", encoding="utf-8")
    absent_root = tmp_path / "integration_test"

    report = check_shallow_wrappers.evaluate_ratchet(
        (src_root, nested_root, scripts_root, absent_root),
        max_count=5,
        max_ratio=1.0,
        base_root=tmp_path,
        skip_missing=True,
    )

    assert report.files_scanned == 2
    assert report.total_functions == 2
    assert report.wrapper_count == 2
    assert [(finding.path, finding.name) for finding in report.wrappers] == [
        ("src/nested/a.py", "wrap_a"),
        ("scripts/b.py", "wrap_b"),
    ]


def test_scan_directories_raises_on_missing_or_non_directory_root(tmp_path: Path) -> None:
    missing = tmp_path / "missing"
    file_root = tmp_path / "not_a_dir.py"
    file_root.write_text("x = 1\n", encoding="utf-8")

    with pytest.raises(FileNotFoundError):
        check_shallow_wrappers.scan_directories((missing,), skip_missing=False)
    with pytest.raises(NotADirectoryError):
        check_shallow_wrappers.scan_directories((file_root,), skip_missing=True)


def test_cli_accepts_repeatable_root_flags(tmp_path: Path, capsys) -> None:
    first = tmp_path / "first"
    second = tmp_path / "second"
    first.mkdir()
    second.mkdir()
    (first / "one.py").write_text("def wrap_one(x):\n    return target(x)\n", encoding="utf-8")
    (second / "two.py").write_text("def wrap_two(x):\n    return target(x)\n", encoding="utf-8")

    exit_code = check_shallow_wrappers.main(
        ["--root", str(first), "--root", str(second), "--max-count", "2", "--max-ratio", "1.0", "--json"]
    )

    payload = json.loads(capsys.readouterr().out)
    assert exit_code == 0
    assert payload["files_scanned"] == 2
    assert payload["wrapper_count"] == 2
    assert [entry["name"] for entry in payload["wrappers"]] == ["wrap_one", "wrap_two"]


def test_default_roots_ceilings_and_pyproject_lint_wiring() -> None:
    repo_root = check_shallow_wrappers.REPO_ROOT
    assert (
        repo_root / "apps" / "sandbox-executor" / "src",
        repo_root / "scripts",
        repo_root / "integration_test",
    ) == check_shallow_wrappers.DEFAULT_SCAN_ROOTS
    assert check_shallow_wrappers.DEFAULT_MAX_WRAPPER_COUNT == 0
    assert check_shallow_wrappers.DEFAULT_MAX_WRAPPER_RATIO == 0.0

    pyproject = tomllib.loads((repo_root / "pyproject.toml").read_text(encoding="utf-8"))
    lint_command = pyproject["tool"]["taskipy"]["tasks"]["lint"]
    assert "python scripts/check_shallow_wrappers.py" in lint_command


def test_current_sandbox_executor_tree_passes_ratchet_and_private_cooldown_wrappers_removed() -> None:
    assert check_shallow_wrappers.main([]) == 0
    files_scanned, total_functions, wrappers = check_shallow_wrappers.scan_directories(
        check_shallow_wrappers.DEFAULT_SCAN_ROOTS, base_root=check_shallow_wrappers.REPO_ROOT, skip_missing=True
    )
    assert files_scanned > 0
    assert total_functions > 0
    assert [f"{finding.path}:{finding.lineno} {finding.name}" for finding in wrappers] == []
    for removed_helper in ("_safe_filename", "_canonical_model", "_is_valid_timestamp"):
        assert not hasattr(preflight_cooldown, removed_helper)


def test_every_justified_seam_names_a_wrapper_the_checker_would_report(monkeypatch: pytest.MonkeyPatch) -> None:
    seams = dict(check_shallow_wrappers.JUSTIFIED_SEAMS)
    monkeypatch.setattr(check_shallow_wrappers, "JUSTIFIED_SEAMS", {})

    report = check_shallow_wrappers.evaluate_ratchet(
        check_shallow_wrappers.DEFAULT_SCAN_ROOTS, base_root=check_shallow_wrappers.REPO_ROOT, skip_missing=True
    )

    reported = sorted(f"{finding.path}::{finding.name}" for finding in report.wrappers)
    assert reported == sorted(f"{seam.split('::')[0]}::{seam.split('.')[-1].split('::')[-1]}" for seam in seams)
    assert all(reason.strip() for reason in seams.values())


def test_exempted_wrapper_count_is_pinned_and_reported(capsys: pytest.CaptureFixture[str]) -> None:
    # why: an exemption lowers the reported count, so adding one has to change this number as well
    assert len(check_shallow_wrappers.JUSTIFIED_SEAMS) == 9

    assert check_shallow_wrappers.main([]) == 0
    assert "0/0 wrappers + 9 exempted" in capsys.readouterr().out
    assert check_shallow_wrappers.main(["--json"]) == 0
    assert json.loads(capsys.readouterr().out)["exempted"] == list(check_shallow_wrappers.JUSTIFIED_SEAMS)


def test_failure_message_reports_the_exempted_count(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    (tmp_path / "sample.py").write_text("def forward(x):\n    return helper(x)\n", encoding="utf-8")
    exempted_module = check_shallow_wrappers.DEFAULT_SCAN_ROOT / "ledger"

    assert check_shallow_wrappers.main(["--root", str(tmp_path), "--root", str(exempted_module)]) == 1
    assert "count 1 > max 0" in (stderr := capsys.readouterr().err)
    assert "; 1 exempted):" in stderr


def test_a_justified_seam_exempts_only_its_own_class_member(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "seams.py").write_text(
        "class Kept:\n    def forward(self, x):\n        return helper(x)\n\n\n"
        "class Reported:\n    def forward(self, x):\n        return helper(x)\n\n\n"
        "def forward(x):\n    return helper(x)\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(check_shallow_wrappers, "JUSTIFIED_SEAMS", {"seams.py::Kept.forward": "framework hook"})

    report = check_shallow_wrappers.evaluate_ratchet(tmp_path)

    assert report.total_functions == 3
    assert [finding.lineno for finding in report.wrappers] == [7, 11]
    assert not report.passed
