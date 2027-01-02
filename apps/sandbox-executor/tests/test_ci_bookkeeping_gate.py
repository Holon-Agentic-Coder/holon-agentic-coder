from __future__ import annotations

import urllib.error
from dataclasses import replace
from email.message import Message

import pytest

from scripts.ci_bookkeeping_api import COMPARE_FILE_CAP, GateContext
from scripts.ci_bookkeeping_chain import (
    CHAIN_RULES,
    RULE_PREVIOUS_RUN_MISSING,
    RULE_PREVIOUS_RUN_NOT_SUCCESSFUL,
    RULE_PREVIOUS_RUN_SUCCEEDED,
    RULE_PREVIOUS_RUN_UNVERIFIED,
    Decision,
    match_job,
)
from scripts.ci_bookkeeping_gate import (
    BOOKKEEPING_ROOTS,
    BOOKKEEPING_SUFFIXES,
    RESULT_AFFECTING_LABELS,
    RULE_NON_BOOKKEEPING_CHANGE,
    RUN_RULES,
    SKIP_RULES,
    decide,
    diff_rule,
    is_bookkeeping_path,
    safe_decide,
)
from tests.ci_bookkeeping_fakes import (
    BASE_HEAD_SHA,
    BASE_PUSH_RUN,
    BRANCH,
    FULL_RUN_DONE,
    FULL_RUN_SKIPPED,
    MACOS_JOB,
    NEW_HEAD_SHA,
    PREVIOUS_HEAD_SHA,
    PREVIOUS_RUN,
    TOKEN,
    UNIT_JOB,
    WORKFLOW,
    FakeGitHub,
    comparison,
    job,
    merge_scene,
    pull,
)
from tests.test_ci_bookkeeping_wiring import steps_of

SHA_A = "a" * 40
SHA_B = "b" * 40
SHA_C = "c" * 40
SHA_D = "d" * 40
ZERO_SHA = "0" * 40
CURRENT_RUN = 50
PLAN_FILE = "plans/P-1-plan.md"
REPORT_FILE = "executions/E-1-execution.md"
LEDGER_FILE = "holon-knowledge/ledger/plans.jsonl"
CODE_FILE = "apps/sandbox-executor/src/flow/engine.py"


def context(**overrides: object) -> GateContext:
    base = GateContext(
        event_name="pull_request",
        action="synchronize",
        label="",
        before=SHA_B,
        head_sha=SHA_C,
        branch=BRANCH,
        run_number=CURRENT_RUN,
        run_attempt=1,
        workflow_file=WORKFLOW,
        job_name="unit",
        os_name="ubuntu-latest",
    )
    return replace(base, **overrides)


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        ("plans/x.md", True),
        ("executions/a/b.md", True),
        (LEDGER_FILE, True),
        ("holon-knowledge/kb/index.json", True),
        ("plans/I-1-intent/P-1-plan.v2.md", True),
        ("plans/x.py", False),
        ("executions/run.sh", False),
        ("holon-knowledge/hooks/config.yml", False),
        ("plans/conftest.py", False),
        ("executions/Makefile", False),
        ("plans/x.MD", False),
        ("plans/x.md.py", False),
        ("plans/.md", False),
        ("plans/x.md/", False),
        ("plans_helper.py", False),
        ("src/holon-knowledge-tool.py", False),
        ("plans", False),
        ("plans/", False),
        ("Plans/x.md", False),
        ("docs/plans/x.md", False),
        ("/plans/x.md", False),
        ("", False),
    ],
)
def test_is_bookkeeping_path_matches_a_checked_file_type_under_a_whole_root_only(path: str, expected: bool) -> None:
    assert is_bookkeeping_path(path) is expected


def test_bookkeeping_roots_are_the_three_directories_the_flow_writes() -> None:
    assert BOOKKEEPING_ROOTS == ("plans", "executions", "holon-knowledge")


def test_bookkeeping_suffixes_are_the_file_types_the_skipped_hygiene_job_checks() -> None:
    assert BOOKKEEPING_SUFFIXES == (".md", ".json", ".jsonl")


def test_diff_rule_names_the_first_path_that_is_not_bookkeeping() -> None:
    assert diff_rule(FakeGitHub().add_comparison(SHA_B, SHA_C, PLAN_FILE, REPORT_FILE).client, SHA_B, SHA_C)[0] is None
    assert diff_rule(FakeGitHub().add_comparison(SHA_B, SHA_C).client, SHA_B, SHA_C)[0] is None
    assert diff_rule(FakeGitHub().add_comparison(SHA_B, SHA_C, PLAN_FILE, CODE_FILE, "README.md").client, SHA_B, SHA_C)[
        0
    ] == Decision(False, RULE_NON_BOOKKEEPING_CHANGE, CODE_FILE)
    assert diff_rule(
        FakeGitHub().add_comparison(SHA_B, SHA_C, PLAN_FILE, "plans/tool.py", CODE_FILE).client, SHA_B, SHA_C
    )[0] == Decision(False, RULE_NON_BOOKKEEPING_CHANGE, "plans/tool.py")


def test_bookkeeping_only_push_after_a_real_success_skips_with_three_api_calls() -> None:
    fake = (
        FakeGitHub()
        .add_comparison(SHA_B, SHA_C, PLAN_FILE, REPORT_FILE, LEDGER_FILE)
        .add_run(49, SHA_B, job(marker=FULL_RUN_DONE))
    )

    decision = safe_decide(context(), fake.client)

    assert decision == Decision(True, "bookkeeping-only", f"3 changed paths since the real success on {SHA_B[:12]}")
    assert len(fake.urls) == 3
    assert len(fake.calls("compare/")) == len(fake.calls("/runs?")) == len(fake.calls("/jobs?")) == 1
    assert fake.auth == [f"Bearer {TOKEN}"] * 3


def test_empty_commit_after_a_real_success_skips() -> None:
    decision = safe_decide(
        context(), FakeGitHub().add_comparison(SHA_B, SHA_C).add_run(49, SHA_B, job(marker=FULL_RUN_DONE)).client
    )

    assert (decision.skip, decision.rule) == (True, "bookkeeping-only")
    assert decision.detail.startswith("0 changed paths")


def test_mixed_change_runs_names_the_path_and_does_not_ask_for_runs() -> None:
    fake = FakeGitHub().add_comparison(SHA_B, SHA_C, PLAN_FILE, CODE_FILE).add_run(49, SHA_B, job(marker=FULL_RUN_DONE))

    assert safe_decide(context(), fake.client) == Decision(False, "non-bookkeeping-change", CODE_FILE)
    assert fake.calls("actions/") == []


@pytest.mark.parametrize("path", ["plans/tool.py", "executions/run.sh", "holon-knowledge/hooks/config.yml"])
def test_file_of_another_type_under_a_bookkeeping_root_runs(path: str) -> None:
    fake = FakeGitHub().add_comparison(SHA_B, SHA_C, PLAN_FILE, path).add_run(49, SHA_B, job(marker=FULL_RUN_DONE))

    assert safe_decide(context(), fake.client) == Decision(False, "non-bookkeeping-change", path)
    assert fake.calls("actions/") == []


def test_rename_to_another_file_type_inside_a_bookkeeping_root_runs() -> None:
    decision = safe_decide(
        context(),
        FakeGitHub()
        .add_comparison(SHA_B, SHA_C, ("plans/notes.md", "plans/notes.py"))
        .add_run(49, SHA_B, job(marker=FULL_RUN_DONE))
        .client,
    )

    assert decision == Decision(False, "non-bookkeeping-change", "plans/notes.py")


@pytest.mark.parametrize(
    "rename",
    [
        pytest.param(("src/notes.md", "plans/notes.md"), id="into a bookkeeping root"),
        pytest.param(("plans/notes.md", "src/notes.md"), id="out of a bookkeeping root"),
    ],
)
def test_rename_across_the_boundary_runs_in_both_directions(rename: tuple[str, str]) -> None:
    decision = safe_decide(
        context(),
        FakeGitHub()
        .add_comparison(SHA_B, SHA_C, PLAN_FILE, rename)
        .add_run(49, SHA_B, job(marker=FULL_RUN_DONE))
        .client,
    )

    assert (decision.skip, decision.rule, decision.detail) == (False, "non-bookkeeping-change", "src/notes.md")


def test_rename_inside_the_bookkeeping_roots_skips() -> None:
    decision = safe_decide(
        context(),
        FakeGitHub()
        .add_comparison(SHA_B, SHA_C, ("plans/a.md", "executions/a.md"))
        .add_run(49, SHA_B, job(marker=FULL_RUN_DONE))
        .client,
    )

    assert (decision.skip, decision.rule) == (True, "bookkeeping-only")
    assert decision.detail.startswith("2 changed paths")


@pytest.mark.parametrize("status", ["diverged", "behind", "identical", ""])
def test_head_that_is_not_strictly_ahead_runs(status: str) -> None:
    fake = (
        FakeGitHub()
        .add_comparison(SHA_B, SHA_C, PLAN_FILE, status=status)
        .add_run(49, SHA_B, job(marker=FULL_RUN_DONE))
    )

    assert safe_decide(context(), fake.client) == Decision(False, "force-push-or-diverged", f"compare status {status}")
    assert fake.calls("actions/") == []


def test_file_list_at_the_api_cap_runs() -> None:
    files = [f"plans/P-{index}.md" for index in range(COMPARE_FILE_CAP)]

    decision = safe_decide(
        context(),
        FakeGitHub().add_comparison(SHA_B, SHA_C, *files).add_run(49, SHA_B, job(marker=FULL_RUN_DONE)).client,
    )

    assert (decision.skip, decision.rule) == (False, "diff-too-large")


def test_file_list_just_below_the_api_cap_skips() -> None:
    files = [f"plans/P-{index}.md" for index in range(COMPARE_FILE_CAP - 1)]

    assert (
        safe_decide(
            context(),
            FakeGitHub().add_comparison(SHA_B, SHA_C, *files).add_run(49, SHA_B, job(marker=FULL_RUN_DONE)).client,
        ).skip
        is True
    )


@pytest.mark.parametrize(
    ("previous", "rule", "detail"),
    [
        pytest.param(job(conclusion="failure"), "previous-run-not-successful", "failure in run 49", id="failed"),
        pytest.param(job(conclusion="cancelled"), "previous-run-not-successful", "cancelled in run 49", id="cancelled"),
        pytest.param(
            job(marker="success", status="in_progress", conclusion=None),
            "previous-run-not-successful",
            "in_progress in run 49",
            id="the job is still running",
        ),
        pytest.param(
            job(),
            "previous-run-unverified",
            "no 'Full run completed' step in run 49",
            id="a success from before the gate",
        ),
        pytest.param(
            job(MACOS_JOB, marker=FULL_RUN_DONE),
            "previous-run-missing",
            "no single matching job in run 49",
            id="only the other runner's job",
        ),
    ],
)
def test_previous_run_without_a_real_success_runs(previous: dict[str, object], rule: str, detail: str) -> None:
    assert safe_decide(
        context(), FakeGitHub().add_comparison(SHA_B, SHA_C, PLAN_FILE).add_run(49, SHA_B, previous).client
    ) == Decision(False, rule, detail)


def test_no_previous_run_runs() -> None:
    decision = safe_decide(context(), FakeGitHub().add_comparison(SHA_B, SHA_C, PLAN_FILE).client)

    assert (decision.skip, decision.rule) == (False, "previous-run-missing")


def test_previous_run_on_another_commit_runs() -> None:
    fake = FakeGitHub().add_comparison(SHA_B, SHA_C, PLAN_FILE).add_run(49, SHA_A, job(marker=FULL_RUN_DONE))
    fake.commits[SHA_B] = ("9" * 40, [SHA_A])
    fake.compares[(SHA_A, SHA_B)] = comparison(PLAN_FILE, CODE_FILE)

    decision = safe_decide(context(), fake.client)

    assert decision == Decision(False, "previous-run-missing", "run 49 is on another commit (non-bookkeeping-change)")


def test_previous_run_still_in_progress_runs() -> None:
    fake = (
        FakeGitHub()
        .add_comparison(SHA_B, SHA_C, PLAN_FILE)
        .add_run(49, SHA_B, job(marker=FULL_RUN_DONE), status="in_progress")
    )

    assert safe_decide(context(), fake.client) == Decision(False, "previous-run-not-finished", "run 49")


def test_previous_run_that_names_two_pull_requests_runs() -> None:
    both = [{"number": 7}, {"number": 8}]
    fake = (
        FakeGitHub()
        .add_comparison(SHA_B, SHA_C, PLAN_FILE)
        .add_run(49, SHA_B, job(marker=FULL_RUN_DONE), pull_requests=both)
    )

    assert safe_decide(context(), fake.client) == Decision(False, "shared-head-branch", "run 49 names 2 pull requests")
    assert fake.calls("/jobs?") == []


def test_run_of_another_workflow_or_branch_is_not_a_previous_run() -> None:
    fake = FakeGitHub().add_comparison(SHA_B, SHA_C, PLAN_FILE)
    fake.add_run(49, SHA_B, job(marker=FULL_RUN_DONE), path=".github/workflows/make.yml")
    fake.add_run(48, SHA_B, job(marker=FULL_RUN_DONE), head_branch="another-branch")

    assert safe_decide(context(), fake.client).rule == "previous-run-missing"


def test_later_run_of_the_same_workflow_is_ignored() -> None:
    fake = (
        FakeGitHub()
        .add_comparison(SHA_B, SHA_C, PLAN_FILE)
        .add_run(51, SHA_D, job(conclusion="failure"))
        .add_run(49, SHA_B, job(marker=FULL_RUN_DONE))
    )

    assert safe_decide(context(), fake.client).skip is True
    assert fake.calls("actions/runs/1051/") == []


def chain_of_two_skips(last_job: dict[str, object], *files_since_real: str) -> FakeGitHub:
    fake = FakeGitHub().add_comparison(SHA_B, SHA_C, PLAN_FILE)
    fake.compares[(SHA_D, SHA_C)] = comparison(*files_since_real)
    fake.add_run(49, SHA_B, job(marker=FULL_RUN_SKIPPED)).add_run(48, SHA_A, job(marker=FULL_RUN_SKIPPED)).add_run(
        47, SHA_D, last_job
    )
    return fake


def test_two_skipped_runs_then_a_real_success_skip_after_a_second_compare() -> None:
    fake = chain_of_two_skips(job(marker=FULL_RUN_DONE), PLAN_FILE, REPORT_FILE, LEDGER_FILE)

    decision = safe_decide(context(), fake.client)

    assert decision == Decision(True, "bookkeeping-only", f"3 changed paths since the real success on {SHA_D[:12]}")
    assert [url.rpartition("compare/")[2] for url in fake.calls("compare/")] == [
        f"{SHA_B}...{SHA_C}",
        f"{SHA_D}...{SHA_C}",
    ]
    assert len(fake.calls("/jobs?")) == 3


def test_chain_with_a_file_outside_the_roots_since_the_real_success_runs() -> None:
    fake = chain_of_two_skips(job(marker=FULL_RUN_DONE), PLAN_FILE, CODE_FILE)

    assert safe_decide(context(), fake.client) == Decision(False, "non-bookkeeping-change", CODE_FILE)


def test_chain_whose_real_success_is_not_an_ancestor_runs() -> None:
    fake = chain_of_two_skips(job(marker=FULL_RUN_DONE))
    fake.compares[(SHA_D, SHA_C)] = comparison(PLAN_FILE, status="diverged")

    assert safe_decide(context(), fake.client).rule == "force-push-or-diverged"


def test_chain_that_ends_in_a_failure_runs() -> None:
    fake = chain_of_two_skips(job(conclusion="failure"), PLAN_FILE)

    assert safe_decide(context(), fake.client) == Decision(False, "previous-run-not-successful", "failure in run 47")
    assert len(fake.calls("compare/")) == 1


def test_chain_that_ends_before_the_gate_existed_runs() -> None:
    assert safe_decide(context(), chain_of_two_skips(job(), PLAN_FILE).client).rule == "previous-run-unverified"


def test_chain_of_skipped_runs_only_runs() -> None:
    fake = (
        FakeGitHub()
        .add_comparison(SHA_B, SHA_C, PLAN_FILE)
        .add_run(49, SHA_B, job(marker=FULL_RUN_SKIPPED))
        .add_run(48, SHA_A, job(marker=FULL_RUN_SKIPPED))
    )

    assert safe_decide(context(), fake.client) == Decision(
        False, "previous-run-missing", "only gate-skipped runs on the branch"
    )


def test_chain_longer_than_the_hop_limit_runs() -> None:
    fake = FakeGitHub().add_comparison(SHA_B, SHA_C, PLAN_FILE)
    for number in range(49, 20, -1):
        fake.add_run(number, SHA_B if number == 49 else SHA_A, job(marker=FULL_RUN_SKIPPED))

    assert safe_decide(context(), fake.client).rule == "chain-too-long"


API_CALLS = ["compare/", "/runs?", "/jobs?"]


@pytest.mark.parametrize("part", API_CALLS)
@pytest.mark.parametrize(
    ("error", "detail"),
    [
        pytest.param(OSError("secret text"), "OSError", id="network error"),
        pytest.param(TimeoutError("secret text"), "TimeoutError", id="timeout"),
        pytest.param(
            urllib.error.HTTPError("https://api.github.com/secret-url", 403, "secret reason", Message(), None),
            "HTTPError 403",
            id="forbidden",
        ),
    ],
)
def test_error_on_any_api_call_runs_without_the_error_text(part: str, error: Exception, detail: str) -> None:
    fake = FakeGitHub().add_comparison(SHA_B, SHA_C, PLAN_FILE).add_run(49, SHA_B, job(marker=FULL_RUN_DONE))
    fake.errors[part] = error

    assert safe_decide(context(), fake.client) == Decision(False, "api-error", detail)


@pytest.mark.parametrize("part", API_CALLS)
@pytest.mark.parametrize(
    ("body", "detail"),
    [
        pytest.param(b"<html>not json</html>", "JSONDecodeError", id="not JSON"),
        pytest.param(b"[]", "ValueError", id="JSON of another shape"),
        pytest.param(b"{}", "ValueError", id="an empty object"),
    ],
)
def test_unexpected_answer_on_any_api_call_runs(part: str, body: bytes, detail: str) -> None:
    fake = FakeGitHub().add_comparison(SHA_B, SHA_C, PLAN_FILE).add_run(49, SHA_B, job(marker=FULL_RUN_DONE))
    fake.bodies[part] = body

    assert safe_decide(context(), fake.client) == Decision(False, "api-error", detail)


def test_run_entry_without_its_number_runs() -> None:
    fake = FakeGitHub().add_comparison(SHA_B, SHA_C, PLAN_FILE).add_run(49, SHA_B, job(marker=FULL_RUN_DONE))
    del fake.runs[0]["run_number"]

    assert safe_decide(context(), fake.client) == Decision(False, "api-error", "KeyError")


def test_error_on_the_second_compare_of_a_chain_runs() -> None:
    fake = chain_of_two_skips(job(marker=FULL_RUN_DONE), PLAN_FILE)
    fake.errors[f"compare/{SHA_D}"] = OSError("secret text")

    assert safe_decide(context(), fake.client) == Decision(False, "api-error", "OSError")


@pytest.mark.parametrize(
    ("overrides", "rule", "detail"),
    [
        pytest.param({"event_name": "push"}, "event-not-pull-request", "push", id="push to main"),
        pytest.param({"event_name": "workflow_dispatch"}, "event-not-pull-request", "workflow_dispatch", id="manual"),
        pytest.param({"event_name": "pull_request_target"}, "event-not-pull-request", "pull_request_target", id="prt"),
        pytest.param({"event_name": ""}, "event-not-pull-request", "", id="no event name"),
        pytest.param({"run_attempt": 2}, "rerun-attempt", "attempt 2", id="second attempt"),
        pytest.param({"action": "opened"}, "action-not-eligible", "opened", id="opened"),
        pytest.param({"action": "reopened"}, "action-not-eligible", "reopened", id="reopened"),
        pytest.param({"action": ""}, "action-not-eligible", "", id="no action"),
        pytest.param({"before": ""}, "missing-previous-head", "", id="no previous head"),
        pytest.param({"before": ZERO_SHA}, "missing-previous-head", ZERO_SHA, id="all-zero previous head"),
        pytest.param({"head_sha": ""}, "incomplete-event", "", id="no head"),
        pytest.param({"branch": ""}, "incomplete-event", "", id="no branch"),
        pytest.param({"workflow_file": ""}, "incomplete-event", "", id="no workflow file"),
        pytest.param({"job_name": ""}, "incomplete-event", "", id="no job name"),
        pytest.param({"run_number": 0}, "incomplete-event", "", id="no run number"),
        pytest.param({"run_attempt": 0}, "incomplete-event", "", id="no run attempt"),
        pytest.param({"action": "labeled", "label": ""}, "incomplete-event", "", id="label event without a label"),
    ],
)
def test_event_that_is_not_eligible_runs_without_an_api_call(
    overrides: dict[str, object], rule: str, detail: str
) -> None:
    fake = FakeGitHub().add_comparison(SHA_B, SHA_C, PLAN_FILE).add_run(49, SHA_B, job(marker=FULL_RUN_DONE))

    assert safe_decide(context(**overrides), fake.client) == Decision(False, rule, detail)
    assert fake.urls == []


def test_rerun_of_a_bookkeeping_only_push_runs_in_full() -> None:
    fake = FakeGitHub().add_comparison(SHA_B, SHA_C, PLAN_FILE).add_run(49, SHA_B, job(marker=FULL_RUN_DONE))

    assert safe_decide(context(), fake.client).skip is True
    assert safe_decide(context(run_attempt=2), fake.client).skip is False


@pytest.mark.parametrize("action", ["labeled", "unlabeled"])
@pytest.mark.parametrize(
    "label", ["timing-regression-accepted", "module-budget-change", "Module-Budget-Change", "ci-macos", "CI-MacOS"]
)
def test_result_affecting_label_runs_without_an_api_call(action: str, label: str) -> None:
    fake = FakeGitHub().add_run(49, SHA_C, job(marker=FULL_RUN_DONE))

    assert safe_decide(context(action=action, label=label, before=""), fake.client) == Decision(
        False, "result-affecting-label", label
    )
    assert fake.urls == []


def test_result_affecting_labels_are_the_ones_the_workflows_and_the_macos_relevance_gate_read() -> None:
    assert sorted(RESULT_AFFECTING_LABELS) == ["ci-macos", "module-budget-change", "timing-regression-accepted"]


@pytest.mark.parametrize("action", ["labeled", "unlabeled"])
def test_other_label_after_a_real_success_on_the_same_head_skips_without_a_compare(action: str) -> None:
    fake = FakeGitHub().add_run(49, SHA_C, job(marker=FULL_RUN_DONE))

    decision = safe_decide(context(action=action, label="documentation", before=""), fake.client)

    assert (decision.skip, decision.rule) == (True, "label-not-result-affecting")
    assert fake.calls("compare/") == []
    assert len(fake.urls) == 2


def test_other_label_after_a_failed_run_on_the_same_head_runs() -> None:
    fake = FakeGitHub().add_run(49, SHA_C, job(conclusion="failure"))

    assert (
        safe_decide(context(action="labeled", label="documentation", before=""), fake.client).rule
        == "previous-run-not-successful"
    )


def test_other_label_when_the_previous_run_was_on_an_older_head_runs() -> None:
    fake = FakeGitHub().add_run(49, SHA_B, job(marker=FULL_RUN_DONE))

    assert (
        safe_decide(context(action="labeled", label="documentation", before=""), fake.client).rule
        == "previous-run-missing"
    )


def test_other_label_after_a_skipped_run_compares_from_the_real_success() -> None:
    fake = FakeGitHub({(SHA_B, SHA_C): comparison(PLAN_FILE)})
    fake.add_run(49, SHA_C, job(marker=FULL_RUN_SKIPPED)).add_run(48, SHA_B, job(marker=FULL_RUN_DONE))

    assert (
        safe_decide(context(action="labeled", label="documentation", before=""), fake.client).rule
        == "label-not-result-affecting"
    )
    assert len(fake.calls("compare/")) == 1

    fake.compares[(SHA_B, SHA_C)] = comparison(PLAN_FILE, CODE_FILE)
    assert safe_decide(context(action="labeled", label="documentation", before=""), fake.client) == Decision(
        False, "non-bookkeeping-change", CODE_FILE
    )


def test_rule_sets_are_disjoint_and_hold_every_chain_rule_that_can_be_printed() -> None:
    assert set(SKIP_RULES) == {"bookkeeping-only", "label-not-result-affecting"}
    assert not set(SKIP_RULES) & set(RUN_RULES)
    assert len(set(RUN_RULES)) == len(RUN_RULES)
    assert set(CHAIN_RULES) - {RULE_PREVIOUS_RUN_SUCCEEDED} <= set(RUN_RULES)
    assert RULE_PREVIOUS_RUN_SUCCEEDED not in RUN_RULES + SKIP_RULES


def scenes() -> list[tuple[FakeGitHub, GateContext]]:
    broken = FakeGitHub().add_comparison(SHA_B, SHA_C, PLAN_FILE)
    broken.errors["compare/"] = OSError("secret text")
    return [
        (FakeGitHub().add_comparison(SHA_B, SHA_C, PLAN_FILE).add_run(49, SHA_B, job(marker=FULL_RUN_DONE)), context()),
        (
            FakeGitHub().add_run(49, SHA_C, job(marker=FULL_RUN_DONE)),
            context(action="labeled", label="documentation", before=""),
        ),
        (FakeGitHub().add_comparison(SHA_B, SHA_C, PLAN_FILE, CODE_FILE), context()),
        (FakeGitHub().add_comparison(SHA_B, SHA_C, PLAN_FILE, status="diverged"), context()),
        (FakeGitHub().add_comparison(SHA_B, SHA_C, PLAN_FILE), context()),
        (FakeGitHub().add_comparison(SHA_B, SHA_C, PLAN_FILE).add_run(49, SHA_B, job(conclusion="failure")), context()),
        (FakeGitHub().add_comparison(SHA_B, SHA_C, PLAN_FILE).add_run(49, SHA_B, job()), context()),
        (
            FakeGitHub().add_comparison(SHA_B, SHA_C, PLAN_FILE).add_run(49, SHA_B, job(marker=FULL_RUN_SKIPPED)),
            context(),
        ),
        (
            FakeGitHub()
            .add_comparison(SHA_B, SHA_C, PLAN_FILE)
            .add_run(49, SHA_B, job(marker=FULL_RUN_DONE), pull_requests=[{"number": 7}, {"number": 8}]),
            context(),
        ),
        (
            FakeGitHub().add_comparison(SHA_B, SHA_C, "plans/tool.py").add_run(49, SHA_B, job(marker=FULL_RUN_DONE)),
            context(),
        ),
        (broken, context()),
        (FakeGitHub().add_comparison(SHA_B, SHA_C, PLAN_FILE), context(event_name="push")),
        (FakeGitHub().add_comparison(SHA_B, SHA_C, PLAN_FILE), context(run_attempt=2)),
        (FakeGitHub().add_comparison(SHA_B, SHA_C, PLAN_FILE), context(before=ZERO_SHA)),
        (FakeGitHub(), context(action="labeled", label="module-budget-change", before="")),
    ]


def test_skip_is_returned_only_under_the_two_skip_rules() -> None:
    decisions = [safe_decide(gate_context, fake.client) for fake, gate_context in scenes()]

    assert {decision.rule for decision in decisions if decision.skip} == set(SKIP_RULES)
    for decision in decisions:
        assert decision.rule in (SKIP_RULES if decision.skip else RUN_RULES)


def test_decide_leaves_exceptions_to_safe_decide() -> None:
    fake = FakeGitHub().add_comparison(SHA_B, SHA_C, PLAN_FILE)
    fake.errors["compare/"] = OSError("secret text")

    with pytest.raises(OSError, match="secret text"):
        decide(context(), fake.client)


def test_decision_line_names_the_rule_and_replaces_unprintable_characters() -> None:
    assert Decision(True, "bookkeeping-only").line() == "bookkeeping-gate: decision=SKIP rule=bookkeeping-only"
    assert (
        Decision(False, "non-bookkeeping-change", "src/a\nb::warning::\x1b[0m.py").line()
        == "bookkeeping-gate: decision=RUN rule=non-bookkeeping-change detail=src/a?b::warning::?[0m.py"
    )


def test_bookkeeping_only_head_skips_shards_only_when_every_shard_has_evidence() -> None:
    complete = FakeGitHub().add_comparison(SHA_B, SHA_C, PLAN_FILE)
    complete.add_run(
        49,
        SHA_B,
        job("unit-shard (ubuntu-latest, shard 1 of 3)", marker=FULL_RUN_DONE),
        job("unit-shard (ubuntu-latest, shard 2 of 3)", marker=FULL_RUN_DONE),
        job("unit-shard (ubuntu-latest, shard 3 of 3)", marker=FULL_RUN_DONE),
        job(UNIT_JOB),
    )
    for shard in (1, 2, 3):
        decision = safe_decide(context(job_name="unit-shard", os_name=f"shard {shard} of 3"), complete.client)
        assert decision.skip is True

    incomplete = FakeGitHub().add_comparison(SHA_B, SHA_C, PLAN_FILE)
    incomplete.add_run(
        49,
        SHA_B,
        job("unit-shard (ubuntu-latest, shard 1 of 3)", marker=FULL_RUN_DONE),
        job("unit-shard (ubuntu-latest, shard 2 of 3)", marker=FULL_RUN_DONE),
        job(UNIT_JOB),
    )
    for shard in (1, 2, 3):
        decision = safe_decide(context(job_name="unit-shard", os_name=f"shard {shard} of 3"), incomplete.client)
        assert decision.skip is False


def test_main_push_refuses_rollup_with_skipped_shards() -> None:
    tree_sha = "t" * 40
    fake = FakeGitHub().set_tip(SHA_C)
    fake.trees[SHA_C] = tree_sha
    fake.trees[SHA_B] = tree_sha
    fake.pulls[SHA_C] = [pull(99, SHA_B, SHA_C)]
    fake.add_run(
        49,
        SHA_B,
        job("unit (ubuntu-latest)", marker=FULL_RUN_DONE),
        job("unit-shard (ubuntu-latest, shard 1 of 4)", marker=FULL_RUN_SKIPPED),
        job("unit-shard (ubuntu-latest, shard 2 of 4)", marker=FULL_RUN_SKIPPED),
        job("unit-shard (ubuntu-latest, shard 3 of 4)", marker=FULL_RUN_SKIPPED),
        job("unit-shard (ubuntu-latest, shard 4 of 4)", marker=FULL_RUN_SKIPPED),
        pull_requests=[{"number": 99, "base": {"ref": "main"}}],
    )
    main_ctx = context(
        event_name="push",
        action="",
        before=SHA_A,
        head_sha="",
        sha=SHA_C,
        ref="refs/heads/main",
        branch="main",
        job_name="unit",
        os_name="ubuntu-latest",
    )
    decision = safe_decide(main_ctx, fake.client)
    assert decision.skip is False
    assert decision.rule == "main-push-head-skip-unproven"


UNIT_SHARD_JOBS = tuple(f"unit-shard (ubuntu-latest, shard {index} of 3)" for index in (1, 2, 3))
SHARD_1, SHARD_2, SHARD_3 = (job(name, marker=FULL_RUN_DONE) for name in UNIT_SHARD_JOBS)


@pytest.mark.parametrize(
    ("third", "rule"),
    [
        pytest.param({**SHARD_3, "conclusion": "failure"}, RULE_PREVIOUS_RUN_NOT_SUCCESSFUL, id="failed"),
        pytest.param({**SHARD_3, "conclusion": "cancelled"}, RULE_PREVIOUS_RUN_NOT_SUCCESSFUL, id="cancelled"),
        pytest.param(job(UNIT_SHARD_JOBS[2]), RULE_PREVIOUS_RUN_UNVERIFIED, id="no marker step"),
    ],
)
def test_one_shard_without_a_real_success_proves_nothing(third: dict[str, object], rule: str) -> None:
    fake = FakeGitHub().add_comparison(SHA_B, SHA_C, PLAN_FILE)
    fake.add_run(49, SHA_B, SHARD_1, SHARD_2, third, job(UNIT_JOB))

    decision = safe_decide(context(job_name="unit-shard", os_name="shard 1 of 3"), fake.client)

    assert (decision.skip, decision.rule) == (False, rule)


def test_a_bookkeeping_only_head_runs_every_shard_after_a_failed_roll_up() -> None:
    fake = FakeGitHub().add_comparison(SHA_B, SHA_C, PLAN_FILE)
    fake.add_run(49, SHA_B, SHARD_1, SHARD_2, SHARD_3, job(UNIT_JOB, conclusion="failure"))

    for shard in (1, 2, 3):
        decision = safe_decide(context(job_name="unit-shard", os_name=f"shard {shard} of 3"), fake.client)
        assert (decision.skip, decision.rule) == (False, RULE_PREVIOUS_RUN_NOT_SUCCESSFUL)


def test_evidence_of_three_shards_never_serves_a_four_shard_query() -> None:
    fake = FakeGitHub().add_comparison(SHA_B, SHA_C, PLAN_FILE)
    fake.add_run(49, SHA_B, SHARD_1, SHARD_2, SHARD_3, job(UNIT_JOB))

    decision = safe_decide(context(job_name="unit-shard", os_name="shard 1 of 4"), fake.client)

    assert (decision.skip, decision.rule) == (False, RULE_PREVIOUS_RUN_MISSING)


def sharded_merge_scene(*base_jobs: dict[str, object]) -> FakeGitHub:
    files = {"scripts/ci_x.py": "VALUE = 1\n", "docs/a.md": "a\n"}
    pushed, merged_in = {"scripts/ci_x.py": "VALUE = 2\n"}, {"docs/a.md": "b\n"}
    fake = merge_scene(files, {**files, **pushed}, {**files, **merged_in}, {**files, **pushed, **merged_in})
    fake.add_comparison(PREVIOUS_HEAD_SHA, NEW_HEAD_SHA, "scripts/ci_x.py")
    fake.jobs[1000 + PREVIOUS_RUN] = [SHARD_1, SHARD_2, SHARD_3, job(UNIT_JOB)]
    fake.jobs[1000 + BASE_PUSH_RUN] = list(base_jobs)
    return fake


def decide_merged_shard(fake: FakeGitHub, os_name: str = "shard 1 of 3") -> Decision:
    shard = context(
        before=PREVIOUS_HEAD_SHA,
        head_sha=NEW_HEAD_SHA,
        job_name="unit-shard",
        os_name=os_name,
        base_ref="main",
    )
    return safe_decide(shard, fake.client)


def test_a_merge_push_skips_a_shard_when_every_base_shard_really_ran() -> None:
    decision = decide_merged_shard(sharded_merge_scene(SHARD_1, SHARD_2, SHARD_3, job(UNIT_JOB)))

    assert (decision.skip, decision.rule) == (True, "merge-push-clean-main-merge")


@pytest.mark.parametrize(
    ("siblings", "rule"),
    [
        pytest.param([SHARD_2], "merge-push-base-run-missing", id="missing"),
        pytest.param([SHARD_2, SHARD_3, SHARD_3], "merge-push-base-run-missing", id="listed twice"),
        pytest.param(
            [SHARD_2, {**SHARD_3, "status": "in_progress", "conclusion": None}],
            "merge-push-base-run-not-finished",
            id="unfinished",
        ),
        pytest.param(
            [SHARD_2, {**SHARD_3, "conclusion": "failure"}], "merge-push-base-run-not-successful", id="failed"
        ),
        pytest.param(
            [SHARD_2, job(UNIT_SHARD_JOBS[2], marker=FULL_RUN_SKIPPED)],
            "merge-push-base-run-unverified",
            id="gate-skipped",
        ),
    ],
)
def test_a_merge_push_runs_a_shard_when_a_base_sibling_has_no_real_success(
    siblings: list[dict[str, object]], rule: str
) -> None:
    decision = decide_merged_shard(sharded_merge_scene(SHARD_1, *siblings, job(UNIT_JOB)))

    assert (decision.skip, decision.rule) == (False, rule)


@pytest.mark.parametrize(
    ("rollup", "rule"),
    [
        pytest.param([], "merge-push-base-run-missing", id="missing"),
        pytest.param([job(UNIT_JOB, conclusion="failure")], "merge-push-base-run-not-successful", id="failed"),
        pytest.param(
            [job(UNIT_JOB, status="queued", conclusion=None)], "merge-push-base-run-not-finished", id="unfinished"
        ),
    ],
)
def test_a_merge_push_runs_a_shard_when_the_base_roll_up_is_not_green(
    rollup: list[dict[str, object]], rule: str
) -> None:
    decision = decide_merged_shard(sharded_merge_scene(SHARD_1, SHARD_2, SHARD_3, *rollup))

    assert (decision.skip, decision.rule) == (False, rule)


def test_a_merge_push_runs_a_shard_when_the_previous_head_roll_up_failed() -> None:
    fake = sharded_merge_scene(SHARD_1, SHARD_2, SHARD_3, job(UNIT_JOB))
    fake.jobs[1000 + PREVIOUS_RUN] = [SHARD_1, SHARD_2, SHARD_3, job(UNIT_JOB, conclusion="failure")]

    decision = decide_merged_shard(fake)

    assert (decision.skip, decision.rule) == (False, RULE_PREVIOUS_RUN_NOT_SUCCESSFUL)


def test_the_answer_for_a_shard_changes_when_the_base_run_finishes_so_a_run_asks_only_once() -> None:
    fake = sharded_merge_scene(SHARD_1, SHARD_2, {**SHARD_3, "status": "in_progress", "conclusion": None})
    while_running = decide_merged_shard(fake)
    fake.jobs[1000 + BASE_PUSH_RUN] = [SHARD_1, SHARD_2, SHARD_3, job(UNIT_JOB)]
    after_the_end = decide_merged_shard(fake)
    asking = [
        (job_key, step.name)
        for job_key in ("unit", "unit-shard", "unit-ubuntu", "gate")
        for step in steps_of("test-unit.yml", job_key)
        if "          job-name: unit-shard\n" in step.text
    ]

    assert (while_running.skip, after_the_end.skip) == (False, True)
    assert asking == [("gate", "Bookkeeping gate (ubuntu shards)")]


def test_every_ubuntu_shard_gets_the_same_answer_from_the_gate() -> None:
    fake = sharded_merge_scene(SHARD_1, SHARD_2, SHARD_3, job(UNIT_JOB))

    decisions = {decide_merged_shard(fake, f"shard {index} of 3") for index in (1, 2, 3)}

    assert len(decisions) == 1


def test_base_shards_of_two_runs_never_add_up() -> None:
    fake = sharded_merge_scene(SHARD_1, SHARD_2, job(UNIT_JOB))
    fake.add_push_run(BASE_PUSH_RUN + 1, BASE_HEAD_SHA, SHARD_1, SHARD_3, job(UNIT_JOB))

    decision = decide_merged_shard(fake)

    assert (decision.skip, decision.rule) == (False, "merge-push-base-run-missing")


def test_the_unit_lookup_finds_only_the_roll_up_job_beside_the_shard_jobs() -> None:
    jobs = [SHARD_1, SHARD_2, SHARD_3, job(UNIT_JOB)]

    assert match_job(jobs, "unit", "ubuntu-latest") == job(UNIT_JOB)
