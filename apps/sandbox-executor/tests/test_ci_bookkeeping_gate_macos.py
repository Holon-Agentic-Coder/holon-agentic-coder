from __future__ import annotations

import json
from pathlib import Path

import pytest

from scripts.ci_bookkeeping_api import GateContext, context_from, load_event
from scripts.ci_bookkeeping_chain import Decision
from scripts.ci_bookkeeping_gate import main, safe_decide
from tests.ci_bookkeeping_fakes import (
    BRANCH,
    FULL_RUN_DONE,
    MACOS_SHARD_1_JOB,
    NEW_HEAD_SHA,
    PREVIOUS_HEAD_SHA,
    REPO,
    TOKEN,
    TREE_IDS,
    WORKFLOW,
    FakeGitHub,
    comparison,
    gate_job,
    job,
    job_skipped_at_job_level,
    merge_scene,
)
from tests.test_ci_bookkeeping_gate import (
    CODE_FILE,
    CURRENT_RUN,
    PLAN_FILE,
    REPORT_FILE,
    SHA_A,
    SHA_B,
    SHA_C,
    context,
)


def event_payload(action: str = "synchronize", **overrides: object) -> dict[str, object]:
    payload: dict[str, object] = {
        "action": action,
        "before": SHA_B,
        "after": SHA_C,
        "pull_request": {"number": 7, "head": {"sha": SHA_C, "ref": BRANCH}},
    }
    return {**payload, **overrides}


def gate_environ(tmp_path: Path, payload: object, **overrides: str) -> dict[str, str]:
    event_file = tmp_path / "event.json"
    event_file.write_text(json.dumps(payload), encoding="utf-8")
    environ = {
        "GITHUB_EVENT_NAME": "pull_request",
        "GITHUB_EVENT_PATH": str(event_file),
        "GITHUB_REPOSITORY": REPO,
        "GITHUB_TOKEN": TOKEN,
        "GITHUB_RUN_NUMBER": str(CURRENT_RUN),
        "GITHUB_RUN_ATTEMPT": "1",
        "GITHUB_WORKFLOW_REF": f"{REPO}/.github/workflows/{WORKFLOW}@refs/pull/7/merge",
        "GITHUB_OUTPUT": str(tmp_path / "output.txt"),
    }
    return {**environ, **overrides}


ARGV = ["--job-name", "unit", "--os", "ubuntu-latest"]


def test_context_is_read_from_the_environment_and_the_event(tmp_path: Path) -> None:
    environ = gate_environ(tmp_path, event_payload())

    built = context_from(environ, load_event(environ["GITHUB_EVENT_PATH"]), "unit", "ubuntu-latest")

    assert built == context()


def test_context_of_a_label_event_carries_the_label_name(tmp_path: Path) -> None:
    payload = event_payload("labeled", label={"name": "documentation"})
    del payload["before"]
    environ = gate_environ(tmp_path, payload)

    built = context_from(environ, load_event(environ["GITHUB_EVENT_PATH"]), "unit", "ubuntu-latest")

    assert built == context(action="labeled", label="documentation", before="")


@pytest.mark.parametrize(
    ("workflow_ref", "expected"),
    [
        ("acme/widgets/.github/workflows/make.yml@refs/heads/main", "make.yml"),
        ("acme/widgets/.github/workflows/make.yaml@refs/pull/7/merge", "make.yaml"),
        ("acme/widgets/.github/workflows/make.yml@refs/heads/feature/a.yml", "make.yml"),
        ("acme/widgets/.github/workflows/make@refs/heads/main", ""),
        ("", ""),
    ],
)
def test_workflow_file_is_the_last_part_of_the_workflow_reference(workflow_ref: str, expected: str) -> None:
    built = context_from({"GITHUB_WORKFLOW_REF": workflow_ref}, {}, "unit", "")

    assert built.workflow_file == expected


def test_context_of_an_empty_environment_is_empty_text_and_zero() -> None:
    built = context_from({}, {}, "unit", "")

    assert built == GateContext("", "", "", "", "", "", 0, 0, "", "unit", "")


@pytest.mark.parametrize(
    "payload",
    [
        pytest.param({"action": 7, "before": None, "pull_request": "text", "label": []}, id="values of other types"),
        pytest.param({"pull_request": {"head": [SHA_C]}, "label": {"name": 1}}, id="children of other types"),
    ],
)
def test_context_treats_values_of_an_unexpected_type_as_missing(payload: dict[str, object]) -> None:
    built = context_from({"GITHUB_RUN_NUMBER": "-3", "GITHUB_RUN_ATTEMPT": "1.5"}, payload, "unit", "")

    assert built == GateContext("", "", "", "", "", "", 0, 0, "", "unit", "")


@pytest.mark.parametrize("content", ["", "not json", "[1, 2]", '"text"'])
def test_broken_event_file_is_an_empty_payload(tmp_path: Path, content: str) -> None:
    event_file = tmp_path / "event.json"
    event_file.write_text(content, encoding="utf-8")

    assert load_event(str(event_file)) == {}


def test_missing_event_file_is_an_empty_payload(tmp_path: Path) -> None:
    assert load_event(str(tmp_path / "absent.json")) == {}
    assert load_event("") == {}


def test_main_writes_skip_true_and_prints_the_rule(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    environ = gate_environ(tmp_path, event_payload())
    fake = (
        FakeGitHub().add_comparison(SHA_B, SHA_C, PLAN_FILE, REPORT_FILE).add_run(49, SHA_B, job(marker=FULL_RUN_DONE))
    )

    assert main(ARGV, environ, fake) == 0

    assert Path(environ["GITHUB_OUTPUT"]).read_text(encoding="utf-8") == "skip=true\n"
    printed = capsys.readouterr().out
    assert printed == (
        f"bookkeeping-gate: decision=SKIP rule=bookkeeping-only "
        f"detail=2 changed paths since the real success on {SHA_B[:12]}\n"
    )
    assert len(fake.urls) == 3


def test_main_writes_skip_false_and_prints_the_rule(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    environ = gate_environ(tmp_path, event_payload())
    fake = FakeGitHub().add_comparison(SHA_B, SHA_C, PLAN_FILE, CODE_FILE).add_run(49, SHA_B, job(marker=FULL_RUN_DONE))

    assert main(ARGV, environ, fake) == 0

    assert Path(environ["GITHUB_OUTPUT"]).read_text(encoding="utf-8") == "skip=false\n"
    assert capsys.readouterr().out == (
        f"bookkeeping-gate: decision=RUN rule=non-bookkeeping-change detail={CODE_FILE}\n"
    )


def test_main_skips_a_label_event_with_a_label_that_changes_no_result(tmp_path: Path) -> None:
    payload = event_payload("labeled", label={"name": "documentation"})
    del payload["before"]
    environ = gate_environ(tmp_path, payload)

    assert main(ARGV, environ, FakeGitHub().add_run(49, SHA_C, job(marker=FULL_RUN_DONE))) == 0

    assert Path(environ["GITHUB_OUTPUT"]).read_text(encoding="utf-8") == "skip=true\n"


def test_main_appends_to_the_step_output_file(tmp_path: Path) -> None:
    environ = gate_environ(tmp_path, event_payload())
    Path(environ["GITHUB_OUTPUT"]).write_text("earlier=1\n", encoding="utf-8")

    assert (
        main(
            ARGV,
            environ,
            FakeGitHub().add_comparison(SHA_B, SHA_C, PLAN_FILE).add_run(49, SHA_B, job(marker=FULL_RUN_DONE)),
        )
        == 0
    )

    assert Path(environ["GITHUB_OUTPUT"]).read_text(encoding="utf-8") == "earlier=1\nskip=true\n"


def test_main_adds_the_decision_line_to_the_step_summary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    summary = tmp_path / "summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    environ = gate_environ(tmp_path, event_payload())

    assert (
        main(
            ARGV,
            environ,
            FakeGitHub().add_comparison(SHA_B, SHA_C, PLAN_FILE).add_run(49, SHA_B, job(marker=FULL_RUN_DONE)),
        )
        == 0
    )

    assert summary.read_text(encoding="utf-8") == capsys.readouterr().out


def test_main_runs_in_full_when_the_event_file_is_missing(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    environ = gate_environ(tmp_path, event_payload(), GITHUB_EVENT_PATH=str(tmp_path / "absent.json"))
    fake = FakeGitHub().add_comparison(SHA_B, SHA_C, PLAN_FILE).add_run(49, SHA_B, job(marker=FULL_RUN_DONE))

    assert main(ARGV, environ, fake) == 0

    assert Path(environ["GITHUB_OUTPUT"]).read_text(encoding="utf-8") == "skip=false\n"
    assert capsys.readouterr().out == "bookkeeping-gate: decision=RUN rule=action-not-eligible\n"
    assert fake.urls == []


def test_main_runs_in_full_with_an_empty_environment(capsys: pytest.CaptureFixture[str]) -> None:
    fake = FakeGitHub()

    assert main(ARGV, {}, fake) == 0

    assert capsys.readouterr().out == "bookkeeping-gate: decision=RUN rule=event-not-pull-request\n"
    assert fake.urls == []


@pytest.mark.parametrize(
    "argv",
    [
        pytest.param([], id="no job name"),
        pytest.param(["--job-name", "unit", "--unknown"], id="an unknown option"),
        pytest.param(["--help"], id="help"),
    ],
)
def test_main_runs_in_full_on_a_bad_command_line(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], argv: list[str]
) -> None:
    environ = gate_environ(tmp_path, event_payload())
    fake = FakeGitHub().add_comparison(SHA_B, SHA_C, PLAN_FILE).add_run(49, SHA_B, job(marker=FULL_RUN_DONE))

    assert main(argv, environ, fake) == 0

    assert Path(environ["GITHUB_OUTPUT"]).read_text(encoding="utf-8") == "skip=false\n"
    assert "bookkeeping-gate: decision=RUN rule=api-error detail=SystemExit\n" in capsys.readouterr().out
    assert fake.urls == []


def test_main_runs_in_full_when_the_step_summary_cannot_be_written(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(tmp_path / "absent-directory" / "summary.md"))
    environ = gate_environ(tmp_path, event_payload())

    assert (
        main(
            ARGV,
            environ,
            FakeGitHub().add_comparison(SHA_B, SHA_C, PLAN_FILE).add_run(49, SHA_B, job(marker=FULL_RUN_DONE)),
        )
        == 0
    )

    assert Path(environ["GITHUB_OUTPUT"]).read_text(encoding="utf-8") == "skip=false\n"
    assert capsys.readouterr().out.endswith("bookkeeping-gate: decision=RUN rule=api-error detail=FileNotFoundError\n")


def test_main_returns_zero_when_the_step_output_cannot_be_written(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    environ = gate_environ(tmp_path, event_payload(), GITHUB_OUTPUT=str(tmp_path / "absent-directory" / "output.txt"))

    assert (
        main(
            ARGV,
            environ,
            FakeGitHub().add_comparison(SHA_B, SHA_C, PLAN_FILE).add_run(49, SHA_B, job(marker=FULL_RUN_DONE)),
        )
        == 0
    )

    assert capsys.readouterr().out.endswith("bookkeeping-gate: decision=RUN rule=api-error detail=FileNotFoundError\n")


def test_main_never_prints_the_token_or_the_error_text(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    environ = gate_environ(tmp_path, event_payload())
    fake = FakeGitHub().add_comparison(SHA_B, SHA_C, PLAN_FILE)
    fake.errors["compare/"] = OSError(f"secret text with {TOKEN}")

    assert main(ARGV, environ, fake) == 0

    captured = capsys.readouterr()
    assert captured.out == "bookkeeping-gate: decision=RUN rule=api-error detail=OSError\n"
    assert TOKEN not in captured.out + captured.err
    assert "secret text" not in captured.out + captured.err
    assert TOKEN not in Path(environ["GITHUB_OUTPUT"]).read_text(encoding="utf-8")
    assert all(TOKEN not in url for url in fake.urls)
    assert fake.auth == [f"Bearer {TOKEN}"]


def test_synchronize_bookkeeping_push_over_cancelled_clean_merge_skips() -> None:
    post_sha = "7" * 40
    base = {"scripts/a.py": "A = 1\n", "docs/b.md": "b\n"}
    previous = {"scripts/a.py": "A = 2\n", "docs/b.md": "b\n"}
    merged_in = {"scripts/a.py": "A = 1\n", "docs/b.md": "c\n"}
    merged = {"scripts/a.py": "A = 2\n", "docs/b.md": "c\n"}
    fake = merge_scene(base, previous, merged_in, merged)
    fake.commits[post_sha] = (TREE_IDS["merged"], [NEW_HEAD_SHA])
    fake.compares[(NEW_HEAD_SHA, post_sha)] = comparison(REPORT_FILE)
    fake.compares[(PREVIOUS_HEAD_SHA, post_sha)] = comparison("docs/b.md", REPORT_FILE)
    fake.add_run(50, NEW_HEAD_SHA, job(conclusion="cancelled"))

    decision = safe_decide(context(before=NEW_HEAD_SHA, head_sha=post_sha, run_number=51, base_ref="main"), fake.client)

    assert (decision.skip, decision.rule) == (True, "merge-push-clean-main-merge")


def test_non_merge_bookkeeping_push_after_cancelled_bookkeeping_run_skips() -> None:
    fake = (
        FakeGitHub()
        .add_comparison(SHA_B, SHA_C, PLAN_FILE)
        .add_run(48, SHA_A, job(marker=FULL_RUN_DONE))
        .add_run(49, SHA_B, job(conclusion="cancelled"))
    )
    fake.commits[SHA_C] = (TREE_IDS["merged"], [SHA_B])
    fake.commits[SHA_B] = (TREE_IDS["previous"], [SHA_A])
    fake.commits[SHA_A] = (TREE_IDS["base"], [])
    fake.compares[(SHA_A, SHA_B)] = comparison(REPORT_FILE)
    fake.compares[(SHA_A, SHA_C)] = comparison(PLAN_FILE, REPORT_FILE)

    assert safe_decide(context(), fake.client) == Decision(
        True, "bookkeeping-only", f"2 changed paths since the real success on {SHA_A[:12]}"
    )


def test_non_merge_bookkeeping_push_after_cancelled_non_bookkeeping_run_runs_in_full() -> None:
    fake = (
        FakeGitHub()
        .add_comparison(SHA_B, SHA_C, PLAN_FILE)
        .add_run(48, SHA_A, job(marker=FULL_RUN_DONE))
        .add_run(49, SHA_B, job(conclusion="cancelled"))
    )
    fake.commits[SHA_C] = (TREE_IDS["merged"], [SHA_B])
    fake.commits[SHA_B] = (TREE_IDS["previous"], [SHA_A])
    fake.commits[SHA_A] = (TREE_IDS["base"], [])
    fake.compares[(SHA_A, SHA_B)] = comparison(CODE_FILE)
    fake.compares[(SHA_A, SHA_C)] = comparison(CODE_FILE, PLAN_FILE)

    assert safe_decide(context(), fake.client) == Decision(False, "non-bookkeeping-change", CODE_FILE)


@pytest.mark.parametrize(
    ("older_job", "overrides", "expected_rule"),
    [
        pytest.param(job(conclusion="failure"), {}, "previous-run-not-successful", id="failure"),
        pytest.param(job(conclusion="timed_out"), {}, "previous-run-not-successful", id="timed_out"),
        pytest.param(job(conclusion="action_required"), {}, "previous-run-not-successful", id="action_required"),
        pytest.param(job(conclusion="skipped"), {}, "previous-run-not-successful", id="skipped"),
        pytest.param(
            job(status="in_progress", conclusion=None), {}, "previous-run-not-successful", id="in_progress_job"
        ),
        pytest.param(
            job(marker=FULL_RUN_DONE), {"status": "in_progress"}, "previous-run-not-successful", id="in_progress_run"
        ),
        pytest.param(
            job(marker=FULL_RUN_DONE), {"status": "stale"}, "previous-run-not-finished", id="unknown_non_completed_run"
        ),
        pytest.param(job(), {}, "previous-run-unverified", id="unverified"),
        pytest.param(
            job(marker=FULL_RUN_DONE),
            {"pull_requests": [{"number": 7}, {"number": 8}]},
            "shared-head-branch",
            id="shared_head_branch",
        ),
    ],
)
def test_synchronize_push_after_cancelled_run_behind_failed_or_untrusted_parent_runs_in_full(
    older_job: dict[str, object], overrides: dict[str, object], expected_rule: str
) -> None:
    fake = (
        FakeGitHub()
        .add_comparison(SHA_B, SHA_C, PLAN_FILE)
        .add_run(48, SHA_A, older_job, **overrides)
        .add_run(49, SHA_B, job(conclusion="cancelled"))
    )

    decision = safe_decide(context(), fake.client)

    assert (decision.skip, decision.rule) == (False, expected_rule)


def test_synchronize_push_after_all_cancelled_non_merge_history_runs_in_full() -> None:
    fake = (
        FakeGitHub()
        .add_comparison(SHA_B, SHA_C, PLAN_FILE)
        .add_run(48, SHA_A, job(conclusion="cancelled"))
        .add_run(49, SHA_B, job(conclusion="cancelled"))
    )
    fake.commits[SHA_C] = (TREE_IDS["merged"], [SHA_B])
    fake.commits[SHA_B] = (TREE_IDS["previous"], [SHA_A])
    fake.commits[SHA_A] = (TREE_IDS["base"], [])
    fake.compares[(SHA_A, SHA_B)] = comparison(REPORT_FILE)

    assert safe_decide(context(), fake.client) == Decision(False, "previous-run-not-successful", "cancelled in run 49")


def test_label_event_does_not_walk_past_cancelled_run() -> None:
    fake = FakeGitHub().add_run(48, SHA_A, job(marker=FULL_RUN_DONE)).add_run(49, SHA_C, job(conclusion="cancelled"))

    assert safe_decide(context(action="labeled", label="documentation", before=""), fake.client) == Decision(
        False, "previous-run-not-successful", "cancelled in run 49"
    )


MIXED_CODE_FILE = "scripts/ci_timing_gate.py"
MACOS_SHARD_1 = context(job_name="unit", os_name="shard 1 of 2")
MACOS_BUILD = context(workflow_file="make.yml", job_name="build", os_name="macos-latest")


def macos_shard_after_a_coalesced_commit(*intermediate_files: str) -> FakeGitHub:
    fake = (
        FakeGitHub()
        .add_comparison(SHA_B, SHA_C, PLAN_FILE)
        .add_run(49, SHA_A, job(MACOS_SHARD_1_JOB, marker=FULL_RUN_DONE))
    )
    fake.commits[SHA_B] = ("9" * 40, [SHA_A])
    fake.compares[(SHA_A, SHA_B)] = comparison(*intermediate_files)
    fake.compares[(SHA_A, SHA_C)] = comparison(REPORT_FILE, PLAN_FILE)
    return fake


def test_calibration_push_after_a_coalesced_bookkeeping_commit_skips_the_macos_shard() -> None:
    decision = safe_decide(MACOS_SHARD_1, macos_shard_after_a_coalesced_commit(REPORT_FILE).client)

    assert decision == Decision(True, "bookkeeping-only", f"2 changed paths since the real success on {SHA_A[:12]}")


def test_calibration_push_after_a_coalesced_code_commit_runs_the_macos_shard() -> None:
    decision = safe_decide(MACOS_SHARD_1, macos_shard_after_a_coalesced_commit(REPORT_FILE, MIXED_CODE_FILE).client)

    assert decision == Decision(False, "previous-run-missing", "run 49 is on another commit (non-bookkeeping-change)")


def macos_leg_after_a_job_level_skip(
    real_job_name: str, gate_skipped: bool, *files: str, workflow: str = WORKFLOW
) -> FakeGitHub:
    fake = FakeGitHub().add_comparison(SHA_B, SHA_C, *files)
    fake.compares[(SHA_A, SHA_C)] = comparison(*files)
    fake.add_run(48, SHA_A, job(real_job_name, marker=FULL_RUN_DONE), path=f".github/workflows/{workflow}")
    skipped_leg = job_skipped_at_job_level(real_job_name)
    fake.add_run(49, SHA_B, gate_job(gate_skipped), skipped_leg, path=f".github/workflows/{workflow}")
    return fake


def test_bookkeeping_only_push_after_a_proved_job_level_skip_skips_the_macos_shard() -> None:
    fake = macos_leg_after_a_job_level_skip(MACOS_SHARD_1_JOB, True, PLAN_FILE, REPORT_FILE)

    decision = safe_decide(MACOS_SHARD_1, fake.client)

    assert decision == Decision(True, "bookkeeping-only", f"2 changed paths since the real success on {SHA_A[:12]}")


def test_mixed_commit_after_a_proved_job_level_skip_runs_the_macos_shard() -> None:
    fake = macos_leg_after_a_job_level_skip(MACOS_SHARD_1_JOB, True, "plans/x.md", MIXED_CODE_FILE)

    decision = safe_decide(MACOS_SHARD_1, fake.client)

    assert decision == Decision(False, "non-bookkeeping-change", MIXED_CODE_FILE)


def test_bookkeeping_only_push_after_an_unproved_job_level_skip_runs_the_macos_shard() -> None:
    fake = macos_leg_after_a_job_level_skip(MACOS_SHARD_1_JOB, False, PLAN_FILE, REPORT_FILE)

    decision = safe_decide(MACOS_SHARD_1, fake.client)

    assert decision == Decision(False, "previous-run-not-successful", "skipped in run 49")


def test_bookkeeping_only_push_after_a_proved_job_level_skip_skips_the_macos_build() -> None:
    fake = macos_leg_after_a_job_level_skip("build (macos-latest)", True, PLAN_FILE, workflow="make.yml")

    decision = safe_decide(MACOS_BUILD, fake.client)

    assert decision == Decision(True, "bookkeeping-only", f"1 changed paths since the real success on {SHA_A[:12]}")


PRE_MATRIX_UNIT_JOB = "unit (${{ matrix.os }}, ${{ matrix.shard }})"


@pytest.mark.parametrize("active_status", ["in_progress", "queued"])
def test_synchronize_bookkeeping_push_skips_when_previous_run_is_active(active_status: str) -> None:
    fake = FakeGitHub().add_comparison(SHA_B, SHA_C, PLAN_FILE)
    fake.compares[(SHA_A, SHA_C)] = comparison(PLAN_FILE, REPORT_FILE)
    fake.add_run(48, SHA_A, job(marker=FULL_RUN_DONE))
    fake.add_run(49, SHA_B, status=active_status)

    decision = safe_decide(context(), fake.client)

    assert decision == Decision(True, "bookkeeping-only", f"2 changed paths since the real success on {SHA_A[:12]}")


def test_synchronize_bookkeeping_push_skips_macos_shard_after_pre_matrix_cancelled_run() -> None:
    fake = FakeGitHub().add_comparison(SHA_B, SHA_C, PLAN_FILE)
    fake.compares[(SHA_A, SHA_C)] = comparison(PLAN_FILE, REPORT_FILE)
    fake.add_run(48, SHA_A, job(MACOS_SHARD_1_JOB, marker=FULL_RUN_DONE))
    fake.add_run(49, SHA_B, job(PRE_MATRIX_UNIT_JOB, conclusion="cancelled"))

    decision = safe_decide(MACOS_SHARD_1, fake.client)

    assert decision == Decision(True, "bookkeeping-only", f"2 changed paths since the real success on {SHA_A[:12]}")


def test_synchronize_push_runs_in_full_when_active_run_has_no_earlier_real_success() -> None:
    fake = FakeGitHub().add_comparison(SHA_B, SHA_C, PLAN_FILE).add_run(49, SHA_B, status="in_progress")

    assert safe_decide(context(), fake.client) == Decision(False, "previous-run-not-finished", "run 49")


def test_synchronize_push_runs_in_full_when_active_run_has_shared_head_branch() -> None:
    fake = FakeGitHub().add_comparison(SHA_B, SHA_C, PLAN_FILE)
    fake.add_run(48, SHA_A, job(marker=FULL_RUN_DONE))
    fake.add_run(49, SHA_B, status="in_progress", pull_requests=[{"number": 7}, {"number": 8}])

    decision = safe_decide(context(), fake.client)

    assert (decision.skip, decision.rule) == (False, "shared-head-branch")


def test_label_event_runs_in_full_on_active_and_pre_matrix_cancelled_runs() -> None:
    active = FakeGitHub().add_run(48, SHA_A, job(marker=FULL_RUN_DONE)).add_run(49, SHA_C, status="in_progress")
    assert safe_decide(context(action="labeled", label="documentation", before=""), active.client) == Decision(
        False, "previous-run-not-finished", "run 49"
    )

    pre_matrix = (
        FakeGitHub()
        .add_run(48, SHA_A, job(marker=FULL_RUN_DONE))
        .add_run(49, SHA_C, job(PRE_MATRIX_UNIT_JOB, conclusion="cancelled"))
    )
    assert safe_decide(context(action="labeled", label="documentation", before=""), pre_matrix.client) == Decision(
        False, "previous-run-not-successful", "cancelled in run 49"
    )
