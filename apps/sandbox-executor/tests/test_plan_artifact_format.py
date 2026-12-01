from __future__ import annotations

import json
import logging
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from sandbox_executor import plan_artifact_format
from sandbox_executor.plan_artifact_format import (
    PREVIEW_REFUSAL_MARKER,
    RUFF_NOT_FOUND_REASON,
    FenceFormatStatus,
    format_own_plan_artifacts,
    format_plan_artifact,
    is_own_plan_artifact,
)

RUFF_PYPROJECT = '[tool.ruff]\nline-length = 120\ntarget-version = "py313"\n'
OVERLONG_STATEMENT = "result = combine(" + ", ".join(f"argument_{index}=value_{index}" for index in range(10)) + ")"
PROSE = "# Demo plan\n\nSome prose   with  odd spacing that only Prettier may touch.\n\n"
UNLABELLED_FENCE = "```\nx  =   1\n```\n"
BROKEN_FENCE = "```python\ndef broken(:\n    pass\n```\n"
SECRET_SHAPED_TOKEN = "ghp_" + "F" * 36

FLOW_BRANCH = "I-1-demo/P-1/E-1/_"
OWN_PLAN = "plans/I-1-demo/P-1.md"
OWN_REPORT = "plans/I-1-demo/P-1_calibration.md"
SIBLING_PLAN = "plans/I-1-demo/P-2.md"
OTHER_INTENT_PLAN = "plans/I-2-other/P-9.md"
CHILD_FLOW_BRANCH = "I-1-demo/P-1--2-child/P-3/E-4/_"
CHILD_PLAN = "plans/I-1-demo/P-1--2-child/P-3.md"
CHILD_REPORT = "plans/I-1-demo/P-1--2-child/P-3_calibration.md"


def python_fence(body: str) -> str:
    return f"```python\n{body}\n```\n"


def python_fence_body(markdown: str) -> str:
    return markdown.split("```python\n", 1)[1].split("```", 1)[0]


UNFORMATTED_ARTIFACT = PROSE + python_fence(OVERLONG_STATEMENT) + "\n" + UNLABELLED_FENCE


def write_artifact(repo: Path, artifact_rel: str, content: str = UNFORMATTED_ARTIFACT) -> Path:
    artifact = repo / artifact_rel
    artifact.parent.mkdir(parents=True, exist_ok=True)
    artifact.write_text(content, encoding="utf-8")
    return artifact


def _ruff_format_check(artifact_rel: str, repo: Path, *preview: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [shutil.which("ruff") or "ruff", "format", *preview, "--check", artifact_rel],
        cwd=repo,
        capture_output=True,
        text=True,
        check=False,
    )


def passes_ruff_format_check(artifact_rel: str, repo: Path) -> bool:
    check = _ruff_format_check(artifact_rel, repo)
    if check.returncode != 0 and PREVIEW_REFUSAL_MARKER in check.stderr:
        check = _ruff_format_check(artifact_rel, repo, "--preview")
    return check.returncode == 0


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    (tmp_path / "pyproject.toml").write_text(RUFF_PYPROJECT, encoding="utf-8")
    return tmp_path


@pytest.fixture
def no_ruff_process(monkeypatch: pytest.MonkeyPatch) -> None:
    def fail_on_ruff_process(*_args: object, **_kwargs: object) -> None:
        pytest.fail("a ruff process was started")

    monkeypatch.setattr(plan_artifact_format, "_run_ruff_format", fail_on_ruff_process)


def test_formats_an_overlong_python_fence_with_the_real_ruff(repo: Path) -> None:
    artifact = write_artifact(repo, OWN_PLAN)
    assert not passes_ruff_format_check(OWN_PLAN, repo)

    outcome = format_plan_artifact(OWN_PLAN, str(repo))

    formatted = artifact.read_text(encoding="utf-8")
    assert (outcome.artifact, outcome.status, outcome.reason) == (OWN_PLAN, FenceFormatStatus.FORMATTED, "")
    assert OVERLONG_STATEMENT not in formatted
    assert len(python_fence_body(formatted).splitlines()) > 1
    assert passes_ruff_format_check(OWN_PLAN, repo)
    assert formatted.startswith(PROSE)
    assert formatted.endswith("\n" + UNLABELLED_FENCE)


def test_formatted_file_stays_byte_identical(repo: Path) -> None:
    artifact = write_artifact(repo, OWN_PLAN)
    format_plan_artifact(OWN_PLAN, str(repo))
    formatted_bytes = artifact.read_bytes()

    outcome = format_plan_artifact(OWN_PLAN, str(repo))

    assert outcome.status is FenceFormatStatus.UNCHANGED
    assert artifact.read_bytes() == formatted_bytes


def test_fence_with_a_syntax_error_is_left_alone_without_raising(repo: Path) -> None:
    artifact = write_artifact(repo, OWN_PLAN, PROSE + BROKEN_FENCE)
    bytes_before = artifact.read_bytes()

    outcome = format_plan_artifact(OWN_PLAN, str(repo))

    assert outcome.status in (FenceFormatStatus.UNCHANGED, FenceFormatStatus.SKIPPED)
    assert artifact.read_bytes() == bytes_before


def test_missing_ruff_executable_is_reported_without_raising(
    repo: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    artifact = write_artifact(repo, OWN_PLAN)
    empty_bin = repo / "empty-bin"
    empty_bin.mkdir()
    monkeypatch.setenv("PATH", str(empty_bin))

    with caplog.at_level(logging.WARNING, logger=plan_artifact_format.__name__):
        outcome = format_plan_artifact(OWN_PLAN, str(repo))

    assert (outcome.status, outcome.reason) == (FenceFormatStatus.SKIPPED, RUFF_NOT_FOUND_REASON)
    assert [RUFF_NOT_FOUND_REASON in record.getMessage() for record in caplog.records] == [True]
    assert artifact.read_text(encoding="utf-8") == UNFORMATTED_ARTIFACT


UV_STAND_IN = """#!{python}
import json
import os
import subprocess
import sys

with open({record!r}, "w", encoding="utf-8") as record:
    json.dump({{"arguments": sys.argv[1:], "working_directory": os.getcwd()}}, record)
sys.exit(subprocess.run([{ruff!r}, *sys.argv[4:]], check=False).returncode)
"""


def test_falls_back_to_uv_run_when_ruff_is_not_on_path(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    artifact = write_artifact(repo, OWN_PLAN)
    real_ruff = shutil.which("ruff")
    assert real_ruff
    only_uv_bin = repo / "only-uv-bin"
    only_uv_bin.mkdir()
    record = repo / "uv-call.json"
    uv_stand_in = only_uv_bin / "uv"
    uv_stand_in.write_text(
        UV_STAND_IN.format(python=sys.executable, record=str(record), ruff=real_ruff), encoding="utf-8"
    )
    uv_stand_in.chmod(0o755)
    monkeypatch.setenv("PATH", str(only_uv_bin))

    outcome = format_plan_artifact(OWN_PLAN, str(repo))

    uv_call = json.loads(record.read_text(encoding="utf-8"))
    assert uv_call["arguments"][:4] == ["run", "--frozen", "ruff", "format"]
    assert uv_call["arguments"][-1] == OWN_PLAN
    assert uv_call["working_directory"] == os.path.realpath(repo)
    assert outcome.status is FenceFormatStatus.FORMATTED
    assert OVERLONG_STATEMENT not in artifact.read_text(encoding="utf-8")


def test_retries_with_preview_when_ruff_refuses_markdown(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    write_artifact(repo, OWN_PLAN)
    answers = [
        plan_artifact_format._RuffRun(succeeded=False, error_text=f"ruff exited 2: error: {PREVIEW_REFUSAL_MARKER}."),
        plan_artifact_format._RuffRun(succeeded=True),
    ]
    preview_flags: list[bool] = []

    def recording_run(_prefix: tuple[str, ...], _artifact_rel: str, _repo_dir: str, preview: bool) -> object:
        preview_flags.append(preview)
        return answers[len(preview_flags) - 1]

    monkeypatch.setattr(plan_artifact_format, "_ruff_command_prefix", lambda: ("ruff",))
    monkeypatch.setattr(plan_artifact_format, "_run_ruff_format", recording_run)

    outcome = format_plan_artifact(OWN_PLAN, str(repo))

    assert preview_flags == [False, True]
    assert outcome.status is FenceFormatStatus.UNCHANGED


def test_other_ruff_failure_is_not_retried_with_preview(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    write_artifact(repo, OWN_PLAN)
    preview_flags: list[bool] = []

    def failing_run(_prefix: tuple[str, ...], _artifact_rel: str, _repo_dir: str, preview: bool) -> object:
        preview_flags.append(preview)
        return plan_artifact_format._RuffRun(succeeded=False, error_text="ruff exited 2: unexpected argument")

    monkeypatch.setattr(plan_artifact_format, "_ruff_command_prefix", lambda: ("ruff",))
    monkeypatch.setattr(plan_artifact_format, "_run_ruff_format", failing_run)

    assert format_plan_artifact(OWN_PLAN, str(repo)).status is FenceFormatStatus.SKIPPED
    assert preview_flags == [False]


def _skip_outcome_when_subprocess_run_is(
    stand_in: object, repo: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> plan_artifact_format.FenceFormatOutcome:
    artifact = write_artifact(repo, OWN_PLAN)
    monkeypatch.setattr(plan_artifact_format, "_ruff_command_prefix", lambda: ("ruff",))
    monkeypatch.setattr(plan_artifact_format.subprocess, "run", stand_in)
    with caplog.at_level(logging.WARNING, logger=plan_artifact_format.__name__):
        outcome = format_plan_artifact(OWN_PLAN, str(repo))
    assert outcome.status is FenceFormatStatus.SKIPPED
    assert artifact.read_text(encoding="utf-8") == UNFORMATTED_ARTIFACT
    assert len(caplog.records) == 1
    assert SECRET_SHAPED_TOKEN not in caplog.text
    assert SECRET_SHAPED_TOKEN not in outcome.reason
    return outcome


def test_ruff_failure_is_a_skip_with_a_redacted_warning(
    repo: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, capsys: pytest.CaptureFixture[str]
) -> None:
    def failing_ruff(command: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(command, 2, stdout="", stderr=f"error: token {SECRET_SHAPED_TOKEN} " * 40)

    outcome = _skip_outcome_when_subprocess_run_is(failing_ruff, repo, monkeypatch, caplog)

    assert outcome.reason.startswith("ruff exited 2: error: token")
    assert len(outcome.reason) <= plan_artifact_format.WARNING_ERROR_TEXT_LIMIT
    assert SECRET_SHAPED_TOKEN not in capsys.readouterr().err


def test_spawn_error_is_a_skip(repo: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    def unspawnable_ruff(_command: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        raise PermissionError(f"cannot execute ruff with {SECRET_SHAPED_TOKEN}")

    outcome = _skip_outcome_when_subprocess_run_is(unspawnable_ruff, repo, monkeypatch, caplog)

    assert "ruff could not run" in outcome.reason


def test_timeout_is_a_skip(repo: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    def hanging_ruff(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        raise subprocess.TimeoutExpired([*command, SECRET_SHAPED_TOKEN], kwargs["timeout"])

    outcome = _skip_outcome_when_subprocess_run_is(hanging_ruff, repo, monkeypatch, caplog)

    assert "timed out" in outcome.reason


@pytest.mark.usefixtures("no_ruff_process")
@pytest.mark.parametrize(
    "artifact_rel",
    ["plans/I-1-demo/P-1.py", "plans/I-1-demo/missing.md", "plans/I-1-demo/../I-1-demo/P-1.md", "plans/linked.md"],
    ids=["not-markdown", "missing-file", "parent-directory-segment", "symbolic-link"],
)
def test_paths_that_are_not_markdown_files_inside_the_repository_start_no_process(
    repo: Path, artifact_rel: str, caplog: pytest.LogCaptureFixture
) -> None:
    plan = write_artifact(repo, OWN_PLAN)
    write_artifact(repo, "plans/I-1-demo/P-1.py")
    (repo / "plans" / "linked.md").symlink_to(plan)

    with caplog.at_level(logging.WARNING, logger=plan_artifact_format.__name__):
        outcome = format_plan_artifact(artifact_rel, str(repo))

    assert outcome.status is FenceFormatStatus.SKIPPED
    assert outcome.reason
    assert caplog.records == []
    assert plan.read_text(encoding="utf-8") == UNFORMATTED_ARTIFACT


@pytest.mark.usefixtures("no_ruff_process")
def test_absolute_path_and_directory_link_out_of_the_repository_start_no_process(repo: Path, tmp_path: Path) -> None:
    outside = tmp_path.parent / f"{tmp_path.name}-outside"
    outside_plan = write_artifact(outside, "P-1.md")
    (repo / "plans").mkdir()
    (repo / "plans" / "I-1-demo").symlink_to(outside, target_is_directory=True)

    assert format_plan_artifact(str(outside_plan), str(repo)).status is FenceFormatStatus.SKIPPED
    assert format_plan_artifact(OWN_PLAN, str(repo)).status is FenceFormatStatus.SKIPPED
    assert outside_plan.read_text(encoding="utf-8") == UNFORMATTED_ARTIFACT


@pytest.mark.parametrize(
    ("path", "flow_branch"),
    [
        (OWN_PLAN, FLOW_BRANCH),
        (OWN_REPORT, FLOW_BRANCH),
        (OWN_PLAN, f"origin/{FLOW_BRANCH}"),
        (OWN_REPORT, "I-1-demo/P-1/_"),
        (f"./{OWN_PLAN}", FLOW_BRANCH),
        (f"  {OWN_REPORT}\n", FLOW_BRANCH),
        (CHILD_PLAN, CHILD_FLOW_BRANCH),
        (CHILD_REPORT, CHILD_FLOW_BRANCH),
    ],
)
def test_plan_and_calibration_report_of_the_flow_are_own_artifacts(path: str, flow_branch: str) -> None:
    assert is_own_plan_artifact(path, flow_branch)


@pytest.mark.parametrize(
    ("path", "flow_branch"),
    [
        (SIBLING_PLAN, FLOW_BRANCH),
        ("plans/I-1-demo/P-2_calibration.md", FLOW_BRANCH),
        (OTHER_INTENT_PLAN, FLOW_BRANCH),
        ("plans/I-2-other/P-1.md", FLOW_BRANCH),
        (CHILD_PLAN, FLOW_BRANCH),
        (OWN_PLAN, CHILD_FLOW_BRANCH),
        ("plans/legacy/P-1.md", FLOW_BRANCH),
        ("plans/P-1.md", FLOW_BRANCH),
        ("plans/I-1-demo/P-1.py", FLOW_BRANCH),
        ("plans/I-1-demo/P-1.md.bak", FLOW_BRANCH),
        ("plans/I-1-demo/notes.md", FLOW_BRANCH),
        ("docs/I-1-demo/P-1.md", FLOW_BRANCH),
        ("I-1-demo/P-1.md", FLOW_BRANCH),
        ("allowed.py", FLOW_BRANCH),
        ("", FLOW_BRANCH),
        (OWN_PLAN, "I-1-demo/_"),
        (OWN_REPORT, "main"),
        ("", "main"),
        ("plans/feature/P-1.md", "feature/P-1/E-1/_"),
    ],
    ids=[
        "sibling-plan",
        "sibling-report",
        "other-intent-plan",
        "other-intent-same-plan-id",
        "nested-child-plan-for-the-parent-flow",
        "parent-plan-for-the-child-flow",
        "legacy-directory",
        "flat-legacy-location",
        "python-file-next-to-the-plan",
        "backup-file-next-to-the-plan",
        "other-markdown-in-the-intent-directory",
        "outside-plans",
        "without-plans-prefix",
        "code-path",
        "empty-path",
        "intent-branch-without-plan-segment",
        "main-branch",
        "empty-path-on-main",
        "branch-that-is-not-a-flow-branch",
    ],
)
def test_other_paths_are_not_own_artifacts(path: str, flow_branch: str) -> None:
    assert not is_own_plan_artifact(path, flow_branch)


def test_own_artifacts_of_a_branch_are_formatted_and_others_left_alone(repo: Path) -> None:
    artifacts = {
        artifact_rel: write_artifact(repo, artifact_rel)
        for artifact_rel in (OWN_PLAN, OWN_REPORT, SIBLING_PLAN, OTHER_INTENT_PLAN)
    }

    outcomes = format_own_plan_artifacts(str(repo), FLOW_BRANCH)

    assert [(outcome.artifact, outcome.status) for outcome in outcomes] == [
        (OWN_PLAN, FenceFormatStatus.FORMATTED),
        (OWN_REPORT, FenceFormatStatus.FORMATTED),
    ]
    assert passes_ruff_format_check(OWN_PLAN, repo)
    assert passes_ruff_format_check(OWN_REPORT, repo)
    assert artifacts[SIBLING_PLAN].read_text(encoding="utf-8") == UNFORMATTED_ARTIFACT
    assert artifacts[OTHER_INTENT_PLAN].read_text(encoding="utf-8") == UNFORMATTED_ARTIFACT


def test_only_the_existing_own_artifact_is_formatted(repo: Path) -> None:
    write_artifact(repo, OWN_PLAN)

    outcomes = format_own_plan_artifacts(str(repo), FLOW_BRANCH)

    assert [(outcome.artifact, outcome.status) for outcome in outcomes] == [(OWN_PLAN, FenceFormatStatus.FORMATTED)]


@pytest.mark.usefixtures("no_ruff_process")
def test_derived_paths_that_are_not_own_artifacts_are_not_formatted(repo: Path) -> None:
    branch_that_is_not_a_flow_branch = "feature/P-1/E-1/_"
    derived_plan = write_artifact(repo, "plans/feature/P-1.md")
    derived_report = write_artifact(repo, "plans/feature/P-1_calibration.md")

    assert format_own_plan_artifacts(str(repo), branch_that_is_not_a_flow_branch) == ()
    assert derived_plan.read_text(encoding="utf-8") == UNFORMATTED_ARTIFACT
    assert derived_report.read_text(encoding="utf-8") == UNFORMATTED_ARTIFACT


@pytest.mark.usefixtures("no_ruff_process")
@pytest.mark.parametrize("flow_branch", [FLOW_BRANCH, "I-1-demo/_", "main", ""])
def test_no_child_process_starts_when_no_own_artifact_exists(repo: Path, flow_branch: str) -> None:
    write_artifact(repo, SIBLING_PLAN)
    write_artifact(repo, OTHER_INTENT_PLAN)

    assert format_own_plan_artifacts(str(repo), flow_branch) == ()
