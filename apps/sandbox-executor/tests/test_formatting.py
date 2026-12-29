import json
import shutil
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace

import pytest
from sandbox_executor import calibration_format, formatting
from sandbox_executor.calibration_format import CI_MATCHING_PRETTIER, PRETTIER_PASSES
from sandbox_executor.flow.stages import plan_fast_path
from sandbox_executor.formatting import (
    DEFAULT_MAX_PASSES,
    PlanFormatError,
    converge_prettier,
    format_plan_markdown,
    is_prettier_available,
)
from sandbox_executor.plan_artifact_format import FenceFormatOutcome, FenceFormatStatus
from sandbox_executor.prettier_config_guard import NO_CONFIG_FLAG, NO_EDITORCONFIG_FLAG

# why: lines 109-120 of the PR #586 plan, verbatim; CI's Prettier reflowed them while the role image's 3.8.4 passed.
PR_586_NESTED_BACKTICK_PARAGRAPH = (
    "   `## Scope Expansion`, placed directly after `## Touch Set` and outside any code fence, one backticked\n"
    "   repository-relative file path per top-level bullet followed by a short reason; omit the section w"
    "hen every touch-set\n"
    "   path is in scope; a prose note in step text or elsewhere does not count, and without the section S"
    "tage 2 refuses the\n"
    "   plan as `plan_touch_set_out_of_scope`.\n"
    "2. In the same file's fenced plan format example, right after the `## Touch Set` block\n"
    "   (`- `{repository_relative_path_or_glob}``) and before the `---` separator, add a blank line, the l"
    "ine `## Scope Expansion`, a blank line, and the bullet ``-\n"
    "   `{repository_relative_path}` —\n"
    "   {reason}``(em dash, as the intent specifies). Both placeholders are complete single-line`{name}`g"
    "roups, so the brace lint stays green and`render_placeholders`\n"
    "   leaves them literal.\n"
    "3. In `apps/sandbox-executor/src/sandbox_executor/scaffold.py` `PLANNER_TEMPLATE`, add the same rule t"
    "ext after the\n"
    "   twin's touch-set bullet (compact wording, at most 5 lines), and extend the twin's \"touch set sect"
    'ion format" fenced\n'
    "   example with a blank line, `## Scope Expansion`, a blank line and ``- `{repository_relative_path}"
    "` — {reason}``.\n"
)


class _SubprocessStub:
    def __init__(self, responses: list[object]) -> None:
        self._responses = list(responses)
        self.calls: list[list[str]] = []

    def __call__(self, cmd: list[str], *_args: object, **_kwargs: object) -> object:
        self.calls.append(list(cmd))
        item = self._responses.pop(0)
        if isinstance(item, BaseException):
            raise item
        return item


class TestFormattingConvergence:
    def test_is_prettier_available_true(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(
            calibration_format,
            "resolve_prettier_command",
            lambda _repo_dir: calibration_format.CI_MATCHING_PRETTIER,
        )
        assert is_prettier_available()

    def test_is_prettier_available_false(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(calibration_format, "resolve_prettier_command", lambda _repo_dir: None)
        assert not is_prettier_available()

    def test_formatting_module_has_no_hardcoded_prettier_pin(self) -> None:
        assert not hasattr(formatting, "PRETTIER_SPEC")
        source = Path(formatting.__file__).read_text(encoding="utf-8")
        assert "prettier@3.8.4" not in source

    def test_converge_prettier_empty_file_list(self, monkeypatch: pytest.MonkeyPatch) -> None:
        stub = _SubprocessStub([])
        monkeypatch.setattr(subprocess, "run", stub)
        assert converge_prettier([])
        assert stub.calls == []

    def test_converge_prettier_nonexistent_files(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        stub = _SubprocessStub([])
        monkeypatch.setattr(subprocess, "run", stub)
        assert converge_prettier(["nonexistent.md"], repo_dir=str(tmp_path))
        assert stub.calls == []

    def test_converge_prettier_clean_file(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        (tmp_path / "test.md").write_text("# Clean Markdown\n\nContent here.\n")
        stub = _SubprocessStub(
            [
                SimpleNamespace(returncode=0, stdout="", stderr=""),
                SimpleNamespace(returncode=0, stdout="", stderr=""),
            ]
        )
        monkeypatch.setattr(
            calibration_format,
            "resolve_prettier_command",
            lambda _repo_dir: calibration_format.CI_MATCHING_PRETTIER,
        )
        monkeypatch.setattr(subprocess, "run", stub)

        assert converge_prettier(["test.md"], repo_dir=str(tmp_path))
        assert len(stub.calls) == 2
        assert "--write" in stub.calls[0]
        assert "--check" in stub.calls[1]

    def test_converge_prettier_unpinned_repo_uses_ci_matching_prettier(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        repo = tmp_path / "repo"
        repo.mkdir()
        (repo / "doc.md").write_text("# Unpinned\n")
        home = tmp_path / "home"
        home.mkdir()
        stub = _SubprocessStub(
            [
                SimpleNamespace(returncode=0, stdout="", stderr=""),
                SimpleNamespace(returncode=0, stdout="", stderr=""),
            ]
        )
        monkeypatch.setattr(Path, "home", classmethod(lambda _cls: home))
        monkeypatch.setattr(
            calibration_format.shutil,
            "which",
            lambda name: "/usr/bin/npx" if name == "npx" else None,
        )
        monkeypatch.setattr(subprocess, "run", stub)

        assert converge_prettier(["doc.md"], repo_dir=repo)
        assert stub.calls == [
            [*calibration_format.CI_MATCHING_PRETTIER, NO_CONFIG_FLAG, NO_EDITORCONFIG_FLAG, "--write", "doc.md"],
            [*calibration_format.CI_MATCHING_PRETTIER, NO_CONFIG_FLAG, NO_EDITORCONFIG_FLAG, "--check", "doc.md"],
        ]
        assert all("prettier@3.8.4" not in arg for call in stub.calls for arg in call)

    def test_converge_prettier_repo_pinned_prettier_version(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        repo = tmp_path / "repo"
        workflows = repo / ".github" / "workflows"
        workflows.mkdir(parents=True)
        (workflows / "ci.yml").write_text("run: npx --yes prettier@3.9.1 --check .\n", encoding="utf-8")
        (repo / "doc.md").write_text("# Pinned\n")
        home = tmp_path / "home"
        home.mkdir()
        stub = _SubprocessStub(
            [
                SimpleNamespace(returncode=0, stdout="", stderr=""),
                SimpleNamespace(returncode=0, stdout="", stderr=""),
            ]
        )
        monkeypatch.setattr(Path, "home", classmethod(lambda _cls: home))
        monkeypatch.setattr(
            calibration_format.shutil,
            "which",
            lambda name: "/usr/bin/npx" if name == "npx" else None,
        )
        monkeypatch.setattr(subprocess, "run", stub)

        assert converge_prettier(["doc.md"], repo_dir=repo)
        expected_cmd = calibration_format.prettier_npx_command("3.9.1")
        assert stub.calls == [
            [*expected_cmd, NO_CONFIG_FLAG, NO_EDITORCONFIG_FLAG, "--write", "doc.md"],
            [*expected_cmd, NO_CONFIG_FLAG, NO_EDITORCONFIG_FLAG, "--check", "doc.md"],
        ]

    def test_converge_prettier_invokes_resolved_binary_directly(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        (tmp_path / "doc.md").write_text("# Binary\n")
        stub = _SubprocessStub(
            [
                SimpleNamespace(returncode=0, stdout="", stderr=""),
                SimpleNamespace(returncode=0, stdout="", stderr=""),
            ]
        )
        binary_path = str(tmp_path / "node_modules" / ".bin" / "prettier")
        monkeypatch.setattr(calibration_format, "resolve_prettier_command", lambda _repo_dir: (binary_path,))
        monkeypatch.setattr(subprocess, "run", stub)

        assert converge_prettier(["doc.md"], repo_dir=tmp_path)
        assert stub.calls == [
            [binary_path, NO_CONFIG_FLAG, NO_EDITORCONFIG_FLAG, "--write", "doc.md"],
            [binary_path, NO_CONFIG_FLAG, NO_EDITORCONFIG_FLAG, "--check", "doc.md"],
        ]

    def test_converge_prettier_oscillating_markdown(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        file_path = tmp_path / "oscillating.md"
        file_path.write_text("# Unformatted Markdown\n")
        stub = _SubprocessStub(
            [
                SimpleNamespace(returncode=0, stdout="", stderr=""),
                SimpleNamespace(returncode=1, stdout="", stderr=""),
                SimpleNamespace(returncode=0, stdout="", stderr=""),
                SimpleNamespace(returncode=0, stdout="", stderr=""),
            ]
        )
        monkeypatch.setattr(
            calibration_format,
            "resolve_prettier_command",
            lambda _repo_dir: calibration_format.CI_MATCHING_PRETTIER,
        )
        monkeypatch.setattr(subprocess, "run", stub)

        assert converge_prettier([file_path], repo_dir=str(tmp_path), max_passes=3)
        assert len(stub.calls) == 4

    def test_converge_prettier_exceeds_max_passes(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        (tmp_path / "unstable.md").write_text("# Unstable\n")
        stub = _SubprocessStub(
            [
                SimpleNamespace(returncode=0, stdout="", stderr=""),
                SimpleNamespace(returncode=1, stdout="", stderr=""),
            ]
            * DEFAULT_MAX_PASSES
        )
        monkeypatch.setattr(
            calibration_format,
            "resolve_prettier_command",
            lambda _repo_dir: calibration_format.CI_MATCHING_PRETTIER,
        )
        monkeypatch.setattr(subprocess, "run", stub)

        assert not converge_prettier(["unstable.md"], repo_dir=str(tmp_path), max_passes=DEFAULT_MAX_PASSES)
        assert len(stub.calls) == 2 * DEFAULT_MAX_PASSES

    def test_converge_prettier_npx_unavailable(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        (tmp_path / "test.md").write_text("# Hello\n")
        stub = _SubprocessStub([])
        monkeypatch.setattr(calibration_format, "resolve_prettier_command", lambda _repo_dir: None)
        monkeypatch.setattr(subprocess, "run", stub)

        assert not converge_prettier(["test.md"], repo_dir=str(tmp_path))
        assert stub.calls == []

    def test_converge_prettier_write_failure(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        (tmp_path / "syntax_error.md").write_text("# Invalid\n")
        stub = _SubprocessStub([SimpleNamespace(returncode=2, stdout="", stderr="SyntaxError")])
        monkeypatch.setattr(
            calibration_format,
            "resolve_prettier_command",
            lambda _repo_dir: calibration_format.CI_MATCHING_PRETTIER,
        )
        monkeypatch.setattr(subprocess, "run", stub)

        assert not converge_prettier(["syntax_error.md"], repo_dir=str(tmp_path))
        assert len(stub.calls) == 1

    def test_converge_prettier_timeout_handling(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        (tmp_path / "slow.md").write_text("# Slow\n")
        stub = _SubprocessStub([subprocess.TimeoutExpired(cmd="npx", timeout=5)])
        monkeypatch.setattr(
            calibration_format,
            "resolve_prettier_command",
            lambda _repo_dir: calibration_format.CI_MATCHING_PRETTIER,
        )
        monkeypatch.setattr(subprocess, "run", stub)

        assert not converge_prettier(["slow.md"], repo_dir=str(tmp_path), timeout_seconds=5)

    def test_converge_prettier_unexpected_exception(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        (tmp_path / "err.md").write_text("# Err\n")
        stub = _SubprocessStub([OSError("Disk failure")])
        monkeypatch.setattr(
            calibration_format,
            "resolve_prettier_command",
            lambda _repo_dir: calibration_format.CI_MATCHING_PRETTIER,
        )
        monkeypatch.setattr(subprocess, "run", stub)

        assert not converge_prettier(["err.md"], repo_dir=str(tmp_path))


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
        argv = [*CI_MATCHING_PRETTIER, mode, report_rel]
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


def _install_stub_path_prettier(root: Path, version: str) -> Path:
    package_dir = root / "lib" / "node_modules" / "prettier"
    entry_point = package_dir / "bin" / "prettier.cjs"
    entry_point.parent.mkdir(parents=True)
    entry_point.write_text("#!/bin/sh\n", encoding="utf-8")
    entry_point.chmod(0o755)
    (package_dir / "package.json").write_text(json.dumps({"name": "prettier", "version": version}), encoding="utf-8")
    installed = root / "bin" / "prettier"
    installed.parent.mkdir()
    installed.symlink_to(entry_point)
    return installed


@pytest.mark.usefixtures("no_real_npx")
class TestFormatPlanMarkdown:
    @pytest.fixture(autouse=True)
    def _bind_monkeypatch(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self._monkeypatch = monkeypatch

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
        self._monkeypatch.setattr(formatting, "format_plan_artifact", recording_fence)
        self._monkeypatch.setattr(calibration_format, "repository_prettier_failure", recording_prettier)
        self._monkeypatch.setattr(calibration_format, "_run_prettier", fake)
        format_plan_markdown(_PLAN_REL, str(tmp_path))

        assert events == ["fence", "prettier"]
        assert plan.read_text(encoding="utf-8") == _FORMATTED_PLAN
        assert [argv[-2] for argv, _ in fake.calls] == ["--write", "--check"]

    def test_converges_across_multiple_passes(self, tmp_path: Path) -> None:
        self._write_plan(tmp_path)
        fake = _FakePlanPrettier(failing_checks=1)
        unchanged = FenceFormatOutcome(_PLAN_REL, FenceFormatStatus.UNCHANGED)
        self._monkeypatch.setattr(formatting, "format_plan_artifact", lambda *_args, **_kwargs: unchanged)
        self._monkeypatch.setattr(calibration_format, "_run_prettier", fake)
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
        self._monkeypatch.setattr(formatting, "format_plan_artifact", lambda *_args, **_kwargs: unchanged)
        self._monkeypatch.setenv("HOME", str(tmp_path / "empty-home"))
        self._monkeypatch.setattr("sandbox_executor.calibration_format.shutil.which", lambda _name: which_value)
        self._monkeypatch.setattr(calibration_format, "_run_prettier", fake)
        with pytest.raises(PlanFormatError) as excinfo:
            format_plan_markdown(_PLAN_REL, str(tmp_path))

        message = str(excinfo.value)
        assert expected_reason in message
        assert _PLAN_REL in message
        assert f"reproduce with: npx --yes prettier@latest --no-config --no-editorconfig --check {_PLAN_REL}" in message
        if has_secret:
            assert secret not in message
            assert "*******" in message
        if expected_reason == "check exited 1":
            assert len(fake.calls) == 2 * PRETTIER_PASSES

    def test_reproduce_hint_names_the_installed_binary_matching_the_pin(self, tmp_path: Path) -> None:
        repo = tmp_path / "repo"
        self._write_plan(repo)
        workflow = repo / ".github" / "workflows" / "test-hygiene.yml"
        workflow.parent.mkdir(parents=True)
        workflow.write_text("run: npm install -g --no-audit --no-fund prettier@3.10.2\n", encoding="utf-8")
        installed = _install_stub_path_prettier(tmp_path / "global", "3.10.2")
        unchanged = FenceFormatOutcome(_PLAN_REL, FenceFormatStatus.UNCHANGED)
        self._monkeypatch.setattr(formatting, "format_plan_artifact", lambda *_args, **_kwargs: unchanged)
        self._monkeypatch.setenv("HOME", str(tmp_path / "empty-home"))
        self._monkeypatch.setattr(
            "sandbox_executor.calibration_format.shutil.which",
            lambda name: str(installed) if name == "prettier" else None,
        )
        self._monkeypatch.setattr(calibration_format, "_run_prettier", _FakePlanPrettier(check_returncode=1))
        with pytest.raises(PlanFormatError) as excinfo:
            format_plan_markdown(_PLAN_REL, str(repo))

        message = str(excinfo.value)
        assert message.endswith(f"reproduce with: {installed} --no-config --no-editorconfig --check {_PLAN_REL}")
        assert "npx" not in message


def test_pr_586_paragraph_reaches_a_fixed_point_under_the_resolved_prettier(tmp_path: Path) -> None:
    repo_root = Path(__file__).resolve().parents[3]
    pinned = calibration_format.detect_pinned_prettier_version(str(repo_root))
    assert pinned is not None
    shutil.copy(repo_root / ".prettierrc.json", tmp_path / ".prettierrc.json")
    workflow_dest = tmp_path / ".github" / "workflows" / "test-hygiene.yml"
    workflow_dest.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy(repo_root / ".github" / "workflows" / "test-hygiene.yml", workflow_dest)
    plan_rel = "plans/I-1-regression/P-2-AB.md"
    plan = tmp_path / plan_rel
    plan.parent.mkdir(parents=True)
    plan.write_text(PR_586_NESTED_BACKTICK_PARAGRAPH, encoding="utf-8")
    prettier_cmd = calibration_format._resolve_prettier_cmd(str(tmp_path))
    if prettier_cmd is None or prettier_cmd[0] == "npx":
        pytest.skip(f"no offline pinned prettier@{pinned} binary installed")

    format_plan_markdown(plan_rel, str(tmp_path))
    check = subprocess.run(
        [*prettier_cmd, "--check", plan_rel], cwd=tmp_path, capture_output=True, text=True, timeout=120, check=False
    )
    formatted = plan.read_bytes()
    format_plan_markdown(plan_rel, str(tmp_path))

    assert check.returncode == 0, check.stdout + check.stderr
    assert plan.read_bytes() == formatted


@pytest.fixture
def plan_below_strict_parent(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    parent = tmp_path / "parent"
    target = parent / "target"
    (target / _PLAN_REL).parent.mkdir(parents=True)
    (parent / ".prettierrc.json").write_text(json.dumps({"proseWrap": "always", "printWidth": 20}), encoding="utf-8")
    (target / _PLAN_REL).write_text(_FORMATTED_PLAN, encoding="utf-8")
    monkeypatch.setattr(calibration_format, "_resolve_prettier_cmd", lambda _repo_dir: ("prettier-stub",))
    return target


def _record_prettier_argvs(monkeypatch: pytest.MonkeyPatch) -> list[list[str]]:
    argvs: list[list[str]] = []

    def record_run(argv: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        argvs.append(argv)
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    monkeypatch.setattr(calibration_format.subprocess, "run", record_run)
    return argvs


def test_plan_fast_path_format_below_a_strict_parent_ignores_the_parent_config(
    plan_below_strict_parent: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    argvs = _record_prettier_argvs(monkeypatch)

    plan_fast_path._format_plan_with_repository_prettier(str(plan_below_strict_parent), _PLAN_REL)

    assert argvs == [
        ["prettier-stub", NO_CONFIG_FLAG, NO_EDITORCONFIG_FLAG, "--write", _PLAN_REL],
        ["prettier-stub", NO_CONFIG_FLAG, NO_EDITORCONFIG_FLAG, "--check", _PLAN_REL],
    ]


def test_planner_plan_format_below_a_strict_parent_ignores_the_parent_config(
    plan_below_strict_parent: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    argvs = _record_prettier_argvs(monkeypatch)
    unchanged = FenceFormatOutcome(_PLAN_REL, FenceFormatStatus.UNCHANGED)
    monkeypatch.setattr(formatting, "format_plan_artifact", lambda *_args, **_kwargs: unchanged)

    format_plan_markdown(_PLAN_REL, str(plan_below_strict_parent))

    assert [argv[1:3] for argv in argvs] == [[NO_CONFIG_FLAG, NO_EDITORCONFIG_FLAG]] * 2
    assert (plan_below_strict_parent / _PLAN_REL).read_text(encoding="utf-8") == _FORMATTED_PLAN


@pytest.fixture
def mixed_config_repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    repo = tmp_path / "parent" / "target"
    (repo / "docs").mkdir(parents=True)
    (tmp_path / "parent" / ".prettierrc.json").write_text(json.dumps({"printWidth": 20}), encoding="utf-8")
    (repo / "docs" / ".prettierrc").write_text("proseWrap: preserve\n", encoding="utf-8")
    for relative in ("README.md", "docs/a.md"):
        (repo / relative).write_text("# Title\n", encoding="utf-8")
    monkeypatch.setattr(calibration_format, "resolve_prettier_command", lambda _repo_dir: ("prettier-stub",))
    return repo


def test_converge_prettier_runs_one_invocation_per_config_group(
    mixed_config_repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stub = _SubprocessStub([SimpleNamespace(returncode=0, stdout="", stderr="")] * 4)
    monkeypatch.setattr(subprocess, "run", stub)

    assert converge_prettier(["README.md", "docs/a.md"], repo_dir=mixed_config_repo)
    assert stub.calls == [
        ["prettier-stub", NO_CONFIG_FLAG, NO_EDITORCONFIG_FLAG, "--write", "README.md"],
        ["prettier-stub", NO_CONFIG_FLAG, NO_EDITORCONFIG_FLAG, "--check", "README.md"],
        ["prettier-stub", NO_EDITORCONFIG_FLAG, "--write", "docs/a.md"],
        ["prettier-stub", NO_EDITORCONFIG_FLAG, "--check", "docs/a.md"],
    ]


def test_converge_prettier_checks_every_group_even_after_one_fails_to_converge(
    mixed_config_repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    written = SimpleNamespace(returncode=0, stdout="", stderr="")
    refused = SimpleNamespace(returncode=1, stdout="", stderr="")
    stub = _SubprocessStub([written, refused, written, refused, written, written])
    monkeypatch.setattr(subprocess, "run", stub)

    assert not converge_prettier(["README.md", "docs/a.md"], repo_dir=mixed_config_repo, max_passes=2)
    assert [call[-1] for call in stub.calls] == ["README.md"] * 4 + ["docs/a.md"] * 2
