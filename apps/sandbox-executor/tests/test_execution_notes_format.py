from __future__ import annotations

import logging
import subprocess
from pathlib import Path

import pytest
from sandbox_executor import execution_notes_format
from sandbox_executor.calibration_format import CI_MATCHING_PRETTIER, PRETTIER_PASSES
from sandbox_executor.execution_notes_format import (
    format_execution_notes,
    format_own_execution_notes,
    is_own_execution_notes,
    own_execution_notes_for_branch,
    resolver_stage_pathspec,
)
from sandbox_executor.plan_artifact_format import FenceFormatOutcome, FenceFormatStatus
from sandbox_executor.prettier_config_guard import NO_CONFIG_FLAG, NO_EDITORCONFIG_FLAG

FLOW_BRANCH = "I-1-x/P-1-y/E-1-z/_"
OWN_NOTES = "executions/E-1-z.md"
FOREIGN_NOTES = "executions/E-9-other.md"
UNCHANGED_FENCES = FenceFormatOutcome(OWN_NOTES, FenceFormatStatus.UNCHANGED)
MISALIGNED_NOTES = (
    "# Execution Record: E-1-x\n\n"
    "## Actual Metrics\n\n"
    "| metric | value |\n"
    "|---|---|\n"
    "| success_actual | 1.0 |\n"
    "| learning_value_actual | 2.0 |\n"
)
# why: verbatim output of `npx --yes prettier --write` on MISALIGNED_NOTES with the repository .prettierrc.json
REPOSITORY_PRETTIER_NOTES = (
    "# Execution Record: E-1-x\n\n"
    "## Actual Metrics\n\n"
    "| metric                | value |\n"
    "| --------------------- | ----- |\n"
    "| success_actual        | 1.0   |\n"
    "| learning_value_actual | 2.0   |\n"
)


class RepositoryPrettierStandIn:
    def __init__(self, write_returncode: int = 0, failing_checks: int = 0) -> None:
        self.write_returncode = write_returncode
        self.failing_checks = failing_checks
        self.calls: list[tuple[list[str], str]] = []

    def __call__(self, mode: str, notes_rel: str, repo_dir: str) -> subprocess.CompletedProcess[str]:
        argv = [*CI_MATCHING_PRETTIER, mode, notes_rel]
        self.calls.append((argv, repo_dir))
        notes = Path(repo_dir, notes_rel)
        if mode == "--write":
            if self.write_returncode == 0:
                notes.write_text(REPOSITORY_PRETTIER_NOTES, encoding="utf-8")
            return subprocess.CompletedProcess(argv, self.write_returncode, stdout="", stderr="[error] boom\n")
        returncode = 0 if passes_repository_prettier_check(notes.read_text(encoding="utf-8")) else 1
        if self.failing_checks > 0:
            self.failing_checks -= 1
            returncode = 1
        return subprocess.CompletedProcess(argv, returncode, stdout="Checking formatting...\n", stderr="")


def passes_repository_prettier_check(text: str) -> bool:
    return text == REPOSITORY_PRETTIER_NOTES


def write_notes(repo: Path, notes_rel: str = OWN_NOTES, content: str = MISALIGNED_NOTES) -> Path:
    notes = repo / notes_rel
    notes.parent.mkdir(parents=True, exist_ok=True)
    notes.write_text(content, encoding="utf-8")
    return notes


@pytest.fixture
def prettier(monkeypatch: pytest.MonkeyPatch) -> RepositoryPrettierStandIn:
    stand_in = RepositoryPrettierStandIn()
    monkeypatch.setattr(execution_notes_format, "_repository_prettier", stand_in)
    monkeypatch.setattr(execution_notes_format, "resolve_prettier_command", lambda _repo_dir: CI_MATCHING_PRETTIER)
    monkeypatch.setattr(execution_notes_format, "format_plan_artifact", lambda *_args: UNCHANGED_FENCES)
    return stand_in


@pytest.mark.parametrize(
    ("branch", "expected"),
    [
        (FLOW_BRANCH, OWN_NOTES),
        ("I-1-x/P-1--2-child/P-3/E-4-sub/_", "executions/E-4-sub.md"),
        ("I-1-x/P-1-y/_", None),
        ("I-1-x/P-1-y/E-1-z/calibrated", None),
        ("I-1-x/E-1-z/_", None),
        ("I-1-x/P-1-y/E-..z/_", None),
        ("", None),
    ],
)
def test_own_notes_are_derived_only_from_an_execution_branch(branch: str, expected: str | None) -> None:
    assert own_execution_notes_for_branch(branch) == expected


def test_only_the_flows_own_notes_count_as_own() -> None:
    assert is_own_execution_notes(OWN_NOTES, FLOW_BRANCH)
    assert is_own_execution_notes(f"./{OWN_NOTES}", FLOW_BRANCH)
    assert not is_own_execution_notes(FOREIGN_NOTES, FLOW_BRANCH)
    assert not is_own_execution_notes(OWN_NOTES, "I-1-x/P-1-y/_")


def test_repository_prettier_argv_writes_then_checks_in_the_repository(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_notes(tmp_path)
    completed = subprocess.CompletedProcess([], 0, stdout="", stderr="")
    calls: list[tuple[list[str], dict[str, object]]] = []

    def record_run(argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append((argv, dict(kwargs)))
        return completed

    resolved_repo_dirs: list[str] = []

    def resolve_installed_binary(repo_dir: str) -> tuple[str, ...]:
        resolved_repo_dirs.append(repo_dir)
        return ("/opt/prettier/bin/prettier",)

    monkeypatch.setattr(execution_notes_format, "resolve_prettier_command", resolve_installed_binary)
    monkeypatch.setattr(execution_notes_format, "format_plan_artifact", lambda *_args: UNCHANGED_FENCES)
    monkeypatch.setattr(execution_notes_format.subprocess, "run", record_run)
    format_execution_notes(OWN_NOTES, str(tmp_path))
    argvs = [argv for argv, _ in calls]
    assert argvs == [
        ["/opt/prettier/bin/prettier", "--no-config", "--no-editorconfig", "--write", OWN_NOTES],
        ["/opt/prettier/bin/prettier", "--no-config", "--no-editorconfig", "--check", OWN_NOTES],
    ]
    assert set(resolved_repo_dirs) == {str(tmp_path)}
    assert {kwargs["cwd"] for _, kwargs in calls} == {str(tmp_path)}
    assert all("env" not in kwargs for _, kwargs in calls)


def test_notes_are_formatted_to_the_repository_style(tmp_path: Path, prettier: RepositoryPrettierStandIn) -> None:
    notes = write_notes(tmp_path)
    assert format_execution_notes(OWN_NOTES, str(tmp_path))
    assert notes.read_text(encoding="utf-8") == REPOSITORY_PRETTIER_NOTES
    assert not format_execution_notes(OWN_NOTES, str(tmp_path))


def test_convergence_stops_after_the_bounded_passes(
    tmp_path: Path, prettier: RepositoryPrettierStandIn, caplog: pytest.LogCaptureFixture
) -> None:
    write_notes(tmp_path)
    prettier.failing_checks = PRETTIER_PASSES + 1
    with caplog.at_level(logging.WARNING):
        format_execution_notes(OWN_NOTES, str(tmp_path))
    assert len(prettier.calls) == 2 * PRETTIER_PASSES
    assert [record.message for record in caplog.records if OWN_NOTES in record.message]


def test_missing_npx_warns_once_naming_the_notes(
    tmp_path: Path,
    prettier: RepositoryPrettierStandIn,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    capsys: pytest.CaptureFixture[str],
) -> None:
    write_notes(tmp_path)
    monkeypatch.setattr(execution_notes_format, "resolve_prettier_command", lambda _repo_dir: None)
    with caplog.at_level(logging.WARNING):
        assert not format_execution_notes(OWN_NOTES, str(tmp_path))
    warnings = [record.message for record in caplog.records if record.levelno == logging.WARNING]
    assert warnings == [
        f"Warning: Prettier formatting skipped for {OWN_NOTES}: no prettier binary found and npx is not on PATH"
    ]
    assert OWN_NOTES in capsys.readouterr().err
    assert prettier.calls == []


def test_resolver_losing_prettier_before_the_run_warns_once_and_starts_no_process(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    notes = write_notes(tmp_path)
    resolutions: list[tuple[str, ...] | None] = [("/opt/prettier/bin/prettier",), None]
    started: list[object] = []
    monkeypatch.setattr(execution_notes_format, "resolve_prettier_command", lambda _repo_dir: resolutions.pop(0))
    monkeypatch.setattr(execution_notes_format, "format_plan_artifact", lambda *_args: UNCHANGED_FENCES)
    monkeypatch.setattr(execution_notes_format.subprocess, "run", lambda *args, **_kwargs: started.append(args))
    with caplog.at_level(logging.WARNING):
        assert not format_execution_notes(OWN_NOTES, str(tmp_path))
    warnings = [record.message for record in caplog.records if record.levelno == logging.WARNING]
    assert warnings == [
        f"Warning: Prettier formatting skipped for {OWN_NOTES}: "
        "Prettier could not run: no prettier binary found and npx is not on PATH"
    ]
    assert resolutions == []
    assert started == []
    assert notes.read_text(encoding="utf-8") == MISALIGNED_NOTES


def test_failing_write_warns_once_and_skips_the_check(
    tmp_path: Path, prettier: RepositoryPrettierStandIn, caplog: pytest.LogCaptureFixture
) -> None:
    write_notes(tmp_path)
    prettier.write_returncode = 2
    with caplog.at_level(logging.WARNING):
        assert not format_execution_notes(OWN_NOTES, str(tmp_path))
    warnings = [record.message for record in caplog.records if record.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert OWN_NOTES in warnings[0]
    assert [argv[-2] for argv, _ in prettier.calls] == ["--write"]


def test_prettier_that_cannot_start_is_a_warning(
    tmp_path: Path,
    prettier: RepositoryPrettierStandIn,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    write_notes(tmp_path)

    def time_out(*_args: object) -> subprocess.CompletedProcess[str]:
        raise subprocess.TimeoutExpired("npx", 120)

    monkeypatch.setattr(execution_notes_format, "_repository_prettier", time_out)
    with caplog.at_level(logging.WARNING):
        assert not format_execution_notes(OWN_NOTES, str(tmp_path))
    assert any(OWN_NOTES in record.message for record in caplog.records)


def test_missing_notes_start_no_process(
    tmp_path: Path, prettier: RepositoryPrettierStandIn, monkeypatch: pytest.MonkeyPatch
) -> None:
    fences_calls: list[tuple[str, str]] = []
    monkeypatch.setattr(
        execution_notes_format,
        "format_plan_artifact",
        lambda notes_rel, repo_dir: fences_calls.append((notes_rel, repo_dir)),
    )
    assert not format_execution_notes(OWN_NOTES, str(tmp_path))
    assert not format_execution_notes("../outside.md", str(tmp_path))
    assert fences_calls == []
    assert prettier.calls == []


def test_fences_are_formatted_before_prettier(
    tmp_path: Path, prettier: RepositoryPrettierStandIn, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_notes(tmp_path)
    order: list[str] = []

    def record_fences(_notes_rel: str, _repo_dir: str) -> FenceFormatOutcome:
        order.append("fences")
        return UNCHANGED_FENCES

    def record_prettier(mode: str, notes_rel: str, repo_dir: str) -> subprocess.CompletedProcess[str]:
        order.append(mode)
        return prettier(mode, notes_rel, repo_dir)

    monkeypatch.setattr(execution_notes_format, "format_plan_artifact", record_fences)
    monkeypatch.setattr(execution_notes_format, "_repository_prettier", record_prettier)
    format_execution_notes(OWN_NOTES, str(tmp_path))
    assert order == ["fences", "--write", "--check"]


def test_own_notes_formatter_never_opens_another_flows_notes(
    tmp_path: Path, prettier: RepositoryPrettierStandIn
) -> None:
    write_notes(tmp_path)
    foreign = write_notes(tmp_path, FOREIGN_NOTES)
    assert format_own_execution_notes(str(tmp_path), FLOW_BRANCH)
    assert foreign.read_text(encoding="utf-8") == MISALIGNED_NOTES
    assert {argv[-1] for argv, _ in prettier.calls} == {OWN_NOTES}


def test_plan_branch_formats_no_notes(tmp_path: Path, prettier: RepositoryPrettierStandIn) -> None:
    write_notes(tmp_path)
    assert not format_own_execution_notes(str(tmp_path), "I-1-x/P-1-y/_")
    assert prettier.calls == []


def test_resolver_stages_only_the_own_notes_without_an_applied_finding() -> None:
    base = ["--", "."]
    assert resolver_stage_pathspec(FLOW_BRANCH, False, base) == ["--", OWN_NOTES]
    assert resolver_stage_pathspec(FLOW_BRANCH, True, base) == base
    assert resolver_stage_pathspec("I-1-x/P-1-y/_", False, base) == base


@pytest.fixture
def notes_repo_below_strict_parent(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    parent = tmp_path / "parent"
    repo = parent / "target"
    repo.mkdir(parents=True)
    (parent / ".prettierrc.json").write_text('{"proseWrap": "always", "printWidth": 20}\n', encoding="utf-8")
    write_notes(repo, content=REPOSITORY_PRETTIER_NOTES)
    monkeypatch.setattr(execution_notes_format, "resolve_prettier_command", lambda _repo_dir: ("prettier-stub",))
    monkeypatch.setattr(execution_notes_format, "format_plan_artifact", lambda *_args: UNCHANGED_FENCES)
    return repo


def record_notes_prettier_argvs(monkeypatch: pytest.MonkeyPatch) -> list[list[str]]:
    argvs: list[list[str]] = []

    def record_run(argv: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        argvs.append(argv)
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    monkeypatch.setattr(execution_notes_format.subprocess, "run", record_run)
    return argvs


def test_notes_below_a_strict_parent_ignore_the_parent_config(
    notes_repo_below_strict_parent: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    argvs = record_notes_prettier_argvs(monkeypatch)

    assert not format_execution_notes(OWN_NOTES, str(notes_repo_below_strict_parent))

    assert argvs == [
        ["prettier-stub", NO_CONFIG_FLAG, NO_EDITORCONFIG_FLAG, "--write", OWN_NOTES],
        ["prettier-stub", NO_CONFIG_FLAG, NO_EDITORCONFIG_FLAG, "--check", OWN_NOTES],
    ]


def test_notes_are_judged_by_a_config_in_the_executions_directory(
    notes_repo_below_strict_parent: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (notes_repo_below_strict_parent / "executions" / ".prettierrc.yaml").write_text(
        "proseWrap: never\n", encoding="utf-8"
    )
    argvs = record_notes_prettier_argvs(monkeypatch)

    format_execution_notes(OWN_NOTES, str(notes_repo_below_strict_parent))

    assert [argv[:-2] for argv in argvs] == [["prettier-stub", NO_EDITORCONFIG_FLAG]] * 2
