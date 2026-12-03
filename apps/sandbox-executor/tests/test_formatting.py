"""Hermetic unit tests for sandbox_executor.formatting (prettier convergence utility)."""

import os
import shutil
import subprocess
import tempfile
import unittest
from dataclasses import dataclass, field
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from sandbox_executor import calibration_format, formatting
from sandbox_executor.calibration_format import LINT_DOCS_PRETTIER, PRETTIER_PASSES
from sandbox_executor.formatting import (
    DEFAULT_MAX_PASSES,
    PlanFormatError,
    converge_prettier,
    format_plan_markdown,
    is_prettier_available,
)
from sandbox_executor.plan_artifact_format import FenceFormatOutcome, FenceFormatStatus


class TestFormattingConvergence(unittest.TestCase):
    """Test suite for prettier convergence utility."""

    def test_is_prettier_available_true(self):
        with patch("shutil.which", return_value="/usr/bin/npx"):
            self.assertTrue(is_prettier_available())

    def test_is_prettier_available_false(self):
        with patch("shutil.which", return_value=None):
            self.assertFalse(is_prettier_available())

    def test_converge_prettier_empty_file_list(self):
        with patch("subprocess.run") as mock_run:
            self.assertTrue(converge_prettier([]))
            mock_run.assert_not_called()

    def test_converge_prettier_nonexistent_files(self):
        with tempfile.TemporaryDirectory() as tmp_dir, patch("subprocess.run") as mock_run:
            self.assertTrue(converge_prettier(["nonexistent.md"], repo_dir=tmp_dir))
            mock_run.assert_not_called()

    def test_converge_prettier_clean_file(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            file_path = os.path.join(tmp_dir, "test.md")
            with open(file_path, "w") as f:
                f.write("# Clean Markdown\n\nContent here.\n")

            with (
                patch("sandbox_executor.formatting.is_prettier_available", return_value=True),
                patch("subprocess.run") as mock_run,
            ):
                # Pass 1: write returns 0, check returns 0
                mock_run.side_effect = [
                    MagicMock(returncode=0, stdout="", stderr=""),
                    MagicMock(returncode=0, stdout="", stderr=""),
                ]

                result = converge_prettier(["test.md"], repo_dir=tmp_dir)
                self.assertTrue(result)
                self.assertEqual(mock_run.call_count, 2)
                # First call was --write, second was --check
                self.assertIn("--write", mock_run.call_args_list[0][0][0])
                self.assertIn("--check", mock_run.call_args_list[1][0][0])

    def test_converge_prettier_oscillating_markdown(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            file_path = Path(tmp_dir) / "oscillating.md"
            file_path.write_text("# Unformatted Markdown\n")

            with (
                patch("sandbox_executor.formatting.is_prettier_available", return_value=True),
                patch("subprocess.run") as mock_run,
            ):
                # Pass 1: write -> 0, check -> 1 (not yet converged)
                # Pass 2: write -> 0, check -> 0 (converged)
                mock_run.side_effect = [
                    MagicMock(returncode=0, stdout="", stderr=""),
                    MagicMock(returncode=1, stdout="", stderr=""),
                    MagicMock(returncode=0, stdout="", stderr=""),
                    MagicMock(returncode=0, stdout="", stderr=""),
                ]

                result = converge_prettier([file_path], repo_dir=tmp_dir, max_passes=3)
                self.assertTrue(result)
                self.assertEqual(mock_run.call_count, 4)

    def test_converge_prettier_exceeds_max_passes(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            file_path = os.path.join(tmp_dir, "unstable.md")
            with open(file_path, "w") as f:
                f.write("# Unstable\n")

            with (
                patch("sandbox_executor.formatting.is_prettier_available", return_value=True),
                patch("subprocess.run") as mock_run,
            ):
                # In each pass: write -> 0, check -> 1
                mock_run.side_effect = [
                    MagicMock(returncode=0, stdout="", stderr=""),
                    MagicMock(returncode=1, stdout="", stderr=""),
                ] * DEFAULT_MAX_PASSES

                result = converge_prettier(["unstable.md"], repo_dir=tmp_dir, max_passes=DEFAULT_MAX_PASSES)
                self.assertFalse(result)
                self.assertEqual(mock_run.call_count, 2 * DEFAULT_MAX_PASSES)

    def test_converge_prettier_npx_unavailable(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            file_path = os.path.join(tmp_dir, "test.md")
            with open(file_path, "w") as f:
                f.write("# Hello\n")

            with (
                patch("sandbox_executor.formatting.is_prettier_available", return_value=False),
                patch("subprocess.run") as mock_run,
            ):
                result = converge_prettier(["test.md"], repo_dir=tmp_dir)
                self.assertFalse(result)
                mock_run.assert_not_called()

    def test_converge_prettier_write_failure(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            file_path = os.path.join(tmp_dir, "syntax_error.md")
            with open(file_path, "w") as f:
                f.write("# Invalid\n")

            with (
                patch("sandbox_executor.formatting.is_prettier_available", return_value=True),
                patch("subprocess.run") as mock_run,
            ):
                # Write command fails
                mock_run.return_value = MagicMock(returncode=2, stdout="", stderr="SyntaxError")

                result = converge_prettier(["syntax_error.md"], repo_dir=tmp_dir)
                self.assertFalse(result)
                self.assertEqual(mock_run.call_count, 1)

    def test_converge_prettier_timeout_handling(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            file_path = os.path.join(tmp_dir, "slow.md")
            with open(file_path, "w") as f:
                f.write("# Slow\n")

            with (
                patch("sandbox_executor.formatting.is_prettier_available", return_value=True),
                patch("subprocess.run", side_effect=subprocess.TimeoutExpired(cmd="npx", timeout=5)),
            ):
                result = converge_prettier(["slow.md"], repo_dir=tmp_dir, timeout_seconds=5)
                self.assertFalse(result)

    def test_converge_prettier_unexpected_exception(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            file_path = os.path.join(tmp_dir, "err.md")
            with open(file_path, "w") as f:
                f.write("# Err\n")

            with (
                patch("sandbox_executor.formatting.is_prettier_available", return_value=True),
                patch("subprocess.run", side_effect=OSError("Disk failure")),
            ):
                result = converge_prettier(["err.md"], repo_dir=tmp_dir)
                self.assertFalse(result)


_PLAN_REL = "plans/I-12345/P-1-test.md"
_MISALIGNED_PLAN = (
    "# Plan for I-12345\n\n"
    "| metric | value |\n"
    "|---|---|\n"
    "| p_success_pred | 0.8 |\n\n"
    "-  first item\n"
    "  -   nested item\n"
)
_FORMATTED_PLAN = (
    "# Plan for I-12345\n\n"
    "| metric         | value |\n"
    "| -------------- | ----- |\n"
    "| p_success_pred | 0.8   |\n\n"
    "- first item\n"
    "  - nested item\n"
)


@dataclass
class _FakePlanPrettier:
    write_returncode: int = 0
    write_stderr: str = "[error] SyntaxError"
    check_returncode: int = 0
    check_stderr: str = "[warn] Code style issues found"
    failing_checks: int = 0
    raises: BaseException | None = None
    calls: list[tuple[list[str], str]] = field(default_factory=list)

    def __call__(self, mode: str, report_rel: str, repo_dir: str) -> subprocess.CompletedProcess[str]:
        argv = [*LINT_DOCS_PRETTIER, mode, report_rel]
        self.calls.append((argv, repo_dir))
        if self.raises is not None:
            raise self.raises
        target = Path(repo_dir) / report_rel
        if mode == "--write":
            if self.write_returncode != 0:
                return subprocess.CompletedProcess(argv, self.write_returncode, stdout="", stderr=self.write_stderr)
            target.write_text(_FORMATTED_PLAN, encoding="utf-8")
            return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")
        if self.failing_checks > 0:
            self.failing_checks -= 1
            return subprocess.CompletedProcess(argv, 1, stdout="", stderr=self.check_stderr)
        if self.check_returncode != 0:
            return subprocess.CompletedProcess(argv, self.check_returncode, stdout="", stderr=self.check_stderr)
        if target.read_text(encoding="utf-8") != _FORMATTED_PLAN:
            return subprocess.CompletedProcess(argv, 1, stdout="", stderr=self.check_stderr)
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")


@pytest.fixture
def no_real_npx(monkeypatch: pytest.MonkeyPatch) -> None:
    real_run = subprocess.run

    def guarded_run(cmd, *args, **kwargs):
        if isinstance(cmd, (list, tuple)) and cmd and cmd[0] == "npx":
            raise AssertionError(f"real npx invoked: {cmd}")
        return real_run(cmd, *args, **kwargs)

    real_which = shutil.which
    monkeypatch.setattr(subprocess, "run", guarded_run)
    monkeypatch.setattr(
        "sandbox_executor.calibration_format.shutil.which",
        lambda name: "/usr/bin/npx" if name == "npx" else real_which(name),
    )


@pytest.mark.usefixtures("no_real_npx")
class TestFormatPlanMarkdown:
    def _write_plan(self, repo: Path, content: str = _MISALIGNED_PLAN) -> Path:
        plan = repo / _PLAN_REL
        plan.parent.mkdir(parents=True, exist_ok=True)
        plan.write_text(content, encoding="utf-8")
        return plan

    def test_formats_misaligned_table_and_list_after_python_fences(self, tmp_path: Path) -> None:
        plan = self._write_plan(tmp_path)
        events: list[str] = []
        fake = _FakePlanPrettier()

        def recording_fence(plan_rel: str, repo_dir: str) -> FenceFormatOutcome:
            events.append("fence")
            return FenceFormatOutcome(plan_rel, FenceFormatStatus.UNCHANGED)

        def recording_prettier(plan_rel: str, repo_dir: str) -> str | None:
            events.append("prettier")
            return real_prettier_failure(plan_rel, repo_dir)

        real_prettier_failure = calibration_format.repository_prettier_failure
        with (
            patch.object(formatting, "format_plan_artifact", side_effect=recording_fence),
            patch.object(calibration_format, "repository_prettier_failure", side_effect=recording_prettier),
            patch("sandbox_executor.calibration_format._run_prettier", side_effect=fake),
        ):
            format_plan_markdown(_PLAN_REL, str(tmp_path))

        assert events == ["fence", "prettier"]
        assert plan.read_text(encoding="utf-8") == _FORMATTED_PLAN
        assert [argv[-2] for argv, _ in fake.calls] == ["--write", "--check"]

    def test_converges_across_multiple_passes(self, tmp_path: Path) -> None:
        self._write_plan(tmp_path)
        fake = _FakePlanPrettier(failing_checks=1)
        unchanged = FenceFormatOutcome(_PLAN_REL, FenceFormatStatus.UNCHANGED)
        with (
            patch.object(formatting, "format_plan_artifact", return_value=unchanged),
            patch("sandbox_executor.calibration_format._run_prettier", side_effect=fake),
        ):
            format_plan_markdown(_PLAN_REL, str(tmp_path))

        assert [argv[-2] for argv, _ in fake.calls] == ["--write", "--check", "--write", "--check"]

    @pytest.mark.parametrize(
        ("fake_factory", "which_value", "expected_reason", "has_secret"),
        [
            (
                lambda secret: _FakePlanPrettier(write_returncode=2, write_stderr=f"SyntaxError token={secret}"),
                "/usr/bin/npx",
                "write exited 2",
                True,
            ),
            (
                lambda secret: _FakePlanPrettier(check_returncode=1, check_stderr=f"style mismatch token={secret}"),
                "/usr/bin/npx",
                "check exited 1",
                True,
            ),
            (
                lambda _secret: _FakePlanPrettier(),
                None,
                "npx is not on PATH",
                False,
            ),
            (
                lambda _secret: _FakePlanPrettier(raises=subprocess.TimeoutExpired(["npx"], 120)),
                "/usr/bin/npx",
                "Prettier could not run",
                False,
            ),
            (
                lambda secret: _FakePlanPrettier(raises=OSError(f"exec failed {secret}")),
                "/usr/bin/npx",
                "Prettier could not run",
                True,
            ),
        ],
        ids=["write-fails", "check-exhausted", "npx-missing", "timeout", "os-error"],
    )
    def test_fails_closed_with_redacted_diagnostics(
        self,
        tmp_path: Path,
        fake_factory,
        which_value: str | None,
        expected_reason: str,
        has_secret: bool,
    ) -> None:
        self._write_plan(tmp_path)
        secret = "ghp_" + "M" * 36
        fake = fake_factory(secret)
        unchanged = FenceFormatOutcome(_PLAN_REL, FenceFormatStatus.UNCHANGED)
        with (
            patch.object(formatting, "format_plan_artifact", return_value=unchanged),
            patch("sandbox_executor.calibration_format.shutil.which", return_value=which_value),
            patch("sandbox_executor.calibration_format._run_prettier", side_effect=fake),
            pytest.raises(PlanFormatError) as excinfo,
        ):
            format_plan_markdown(_PLAN_REL, str(tmp_path))

        message = str(excinfo.value)
        assert expected_reason in message
        assert _PLAN_REL in message
        assert f"npx prettier --check {_PLAN_REL}" in message
        if has_secret:
            assert secret not in message
            assert "*******" in message
        if expected_reason == "check exited 1":
            assert len(fake.calls) == 2 * PRETTIER_PASSES


if __name__ == "__main__":
    unittest.main()
