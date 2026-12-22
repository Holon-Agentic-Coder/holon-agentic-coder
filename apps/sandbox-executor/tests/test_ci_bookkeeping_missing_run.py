from __future__ import annotations

import urllib.error
from email.message import Message

import pytest

from scripts.ci_bookkeeping_api import COMPARE_FILE_CAP, GateContext
from scripts.ci_bookkeeping_chain import (
    MAX_CHAIN_HOPS,
    RULE_PREVIOUS_RUN_MISSING,
    RULE_PREVIOUS_RUN_SUCCEEDED,
    ChainResult,
    Decision,
    JobQuery,
    find_real_success,
)
from scripts.ci_bookkeeping_gate import diff_rule, safe_decide
from tests.ci_bookkeeping_fakes import (
    BRANCH,
    FULL_RUN_DONE,
    FULL_RUN_SKIPPED,
    WORKFLOW,
    FakeGitHub,
    comparison,
    job,
)
from tests.test_ci_bookkeeping_gate import (
    CODE_FILE,
    CURRENT_RUN,
    PLAN_FILE,
    REPORT_FILE,
    SHA_A,
    SHA_B,
    SHA_C,
    SHA_D,
    context,
)

SHA_E = "e" * 40
TREE_SHA = "9" * 40
REVIEW_FILE = "executions/E-1-review.md"
CALIBRATION_FILE = "holon-knowledge/ledger/calibration.jsonl"


def describe_history(fake: FakeGitHub, ancestor: str, *commits: tuple[str, tuple[str, ...]]) -> FakeGitHub:
    parent = ancestor
    for sha, files in commits:
        fake.commits[sha] = (TREE_SHA, [parent])
        fake.compares[(parent, sha)] = comparison(*files)
        parent = sha
    return fake


def coalesced_review_push(*intermediate_files: str) -> FakeGitHub:
    fake = FakeGitHub().add_comparison(SHA_B, SHA_C, CALIBRATION_FILE).add_run(49, SHA_A, job(marker=FULL_RUN_DONE))
    fake.compares[(SHA_A, SHA_C)] = comparison(REVIEW_FILE, CALIBRATION_FILE)
    return describe_history(fake, SHA_A, (SHA_B, intermediate_files))


def chain_for(fake: FakeGitHub, walk_cancelled: bool = True, with_diff_rule: bool = True) -> ChainResult:
    query = JobQuery(WORKFLOW, BRANCH, "unit", "ubuntu-latest", CURRENT_RUN, SHA_B)
    rule = diff_rule if with_diff_rule else None
    return find_real_success(fake.client, query, walk_cancelled, diff_rule=rule)


def test_a_coalesced_bookkeeping_commit_is_walked_past_to_the_real_success() -> None:
    assert chain_for(coalesced_review_push(REVIEW_FILE)) == ChainResult(SHA_A, RULE_PREVIOUS_RUN_SUCCEEDED, "run 49")


def test_a_calibration_push_after_a_coalesced_review_commit_skips() -> None:
    fake = coalesced_review_push(REVIEW_FILE)

    decision = safe_decide(context(), fake.client)

    assert decision == Decision(True, "bookkeeping-only", f"2 changed paths since the real success on {SHA_A[:12]}")
    assert fake.calls(f"compare/{SHA_A}...{SHA_C}")


def test_several_coalesced_commits_and_a_gate_skipped_run_are_walked_past() -> None:
    fake = (
        FakeGitHub()
        .add_comparison(SHA_B, SHA_C, CALIBRATION_FILE)
        .add_run(49, SHA_A, job(marker=FULL_RUN_SKIPPED))
        .add_run(48, SHA_E, job(marker=FULL_RUN_DONE))
    )
    fake.compares[(SHA_E, SHA_C)] = comparison(PLAN_FILE, REVIEW_FILE, CALIBRATION_FILE)
    describe_history(fake, SHA_A, (SHA_D, (PLAN_FILE,)), (SHA_B, (REVIEW_FILE,)))

    decision = safe_decide(context(), fake.client)

    assert decision == Decision(True, "bookkeeping-only", f"3 changed paths since the real success on {SHA_E[:12]}")


def test_a_cancelled_run_before_the_coalesced_commit_is_walked_past() -> None:
    fake = (
        FakeGitHub()
        .add_comparison(SHA_B, SHA_C, CALIBRATION_FILE)
        .add_run(49, SHA_A, job(conclusion="cancelled"))
        .add_run(48, SHA_E, job(marker=FULL_RUN_DONE))
    )
    fake.compares[(SHA_E, SHA_C)] = comparison(REVIEW_FILE, CALIBRATION_FILE)
    describe_history(fake, SHA_A, (SHA_B, (REVIEW_FILE,)))

    decision = safe_decide(context(), fake.client)

    assert decision == Decision(True, "bookkeeping-only", f"2 changed paths since the real success on {SHA_E[:12]}")


def test_a_code_change_since_the_walked_past_real_success_runs() -> None:
    fake = coalesced_review_push(REVIEW_FILE)
    fake.compares[(SHA_A, SHA_C)] = comparison(REVIEW_FILE, CODE_FILE)

    assert safe_decide(context(), fake.client) == Decision(False, "non-bookkeeping-change", CODE_FILE)


def test_a_coalesced_execute_commit_that_touches_code_runs() -> None:
    fake = coalesced_review_push(REPORT_FILE, CODE_FILE)

    assert chain_for(fake) == ChainResult(
        None, RULE_PREVIOUS_RUN_MISSING, f"run 49 is on another commit ({'non-bookkeeping-change'})"
    )
    assert safe_decide(context(), fake.client) == Decision(
        False, "previous-run-missing", "run 49 is on another commit (non-bookkeeping-change)"
    )


@pytest.mark.parametrize("parents", [[SHA_A, SHA_E], []], ids=["merge-commit", "root-commit"])
def test_a_coalesced_merge_or_root_commit_runs(parents: list[str]) -> None:
    fake = coalesced_review_push(REVIEW_FILE)
    fake.commits[SHA_B] = (TREE_SHA, parents)

    assert chain_for(fake) == ChainResult(
        None, RULE_PREVIOUS_RUN_MISSING, f"run 49 is on another commit ({'force-push-or-diverged'})"
    )
    assert safe_decide(context(), fake.client) == Decision(
        False, "previous-run-missing", "run 49 is on another commit (force-push-or-diverged)"
    )


def test_a_diverged_compare_of_a_coalesced_commit_runs() -> None:
    fake = coalesced_review_push(REVIEW_FILE)
    fake.compares[(SHA_A, SHA_B)] = comparison(REVIEW_FILE, status="diverged")

    assert chain_for(fake) == ChainResult(
        None, RULE_PREVIOUS_RUN_MISSING, f"run 49 is on another commit ({'force-push-or-diverged'})"
    )


def test_a_too_large_compare_of_a_coalesced_commit_runs() -> None:
    fake = coalesced_review_push(*(f"plans/P-{index}.md" for index in range(COMPARE_FILE_CAP)))

    assert chain_for(fake) == ChainResult(
        None, RULE_PREVIOUS_RUN_MISSING, f"run 49 is on another commit ({'diff-too-large'})"
    )
    assert safe_decide(context(), fake.client) == Decision(
        False, "previous-run-missing", "run 49 is on another commit (diff-too-large)"
    )


@pytest.mark.parametrize(
    ("walk_cancelled", "with_diff_rule"),
    [(False, True), (True, False), (False, False)],
    ids=["no-walk", "no-rule", "none"],
)
def test_a_coalesced_commit_is_not_walked_past_without_the_walk_and_the_diff_rule(
    walk_cancelled: bool, with_diff_rule: bool
) -> None:
    fake = coalesced_review_push(REVIEW_FILE)

    result = chain_for(fake, walk_cancelled, with_diff_rule)

    assert result == ChainResult(None, RULE_PREVIOUS_RUN_MISSING, "run 49 is on another commit")
    assert fake.calls("git/commits/") == []


def test_a_label_event_does_not_walk_past_a_run_on_another_commit() -> None:
    fake = coalesced_review_push(REVIEW_FILE)
    describe_history(fake, SHA_B, (SHA_C, (CALIBRATION_FILE,)))

    decision = safe_decide(context(action="labeled", label="documentation", before=""), fake.client)

    assert decision == Decision(False, "previous-run-missing", "run 49 is on another commit")
    assert fake.calls("git/commits/") == []


def test_more_coalesced_commits_than_the_hop_limit_run() -> None:
    fake = FakeGitHub().add_comparison(SHA_B, SHA_C, CALIBRATION_FILE).add_run(49, SHA_A, job(marker=FULL_RUN_DONE))
    history = [(f"{index + 1:040x}", (REVIEW_FILE,)) for index in range(MAX_CHAIN_HOPS)]
    describe_history(fake, SHA_A, *history, (SHA_B, (REVIEW_FILE,)))

    assert chain_for(fake) == ChainResult(
        None, RULE_PREVIOUS_RUN_MISSING, f"run 49 is on another commit ({'chain-too-long'})"
    )
    assert safe_decide(context(), fake.client) == Decision(
        False, "previous-run-missing", "run 49 is on another commit (chain-too-long)"
    )


def test_the_hop_limit_of_coalesced_commits_is_still_walked_past() -> None:
    fake = FakeGitHub().add_comparison(SHA_B, SHA_C, CALIBRATION_FILE).add_run(49, SHA_A, job(marker=FULL_RUN_DONE))
    history = [(f"{index + 1:040x}", (REVIEW_FILE,)) for index in range(MAX_CHAIN_HOPS - 1)]
    describe_history(fake, SHA_A, *history, (SHA_B, (REVIEW_FILE,)))

    assert chain_for(fake) == ChainResult(SHA_A, RULE_PREVIOUS_RUN_SUCCEEDED, "run 49")


@pytest.mark.parametrize(
    ("part", "error", "detail"),
    [
        ("git/commits/", OSError("secret text"), "OSError"),
        (
            f"compare/{SHA_A}...{SHA_B}",
            urllib.error.HTTPError("https://api.github.com/secret-url", 502, "secret reason", Message(), None),
            "HTTPError 502",
        ),
    ],
    ids=["commit", "compare"],
)
def test_an_api_error_during_the_missing_run_walk_runs(part: str, error: Exception, detail: str) -> None:
    fake = coalesced_review_push(REVIEW_FILE)
    fake.errors[part] = error

    with pytest.raises(type(error)):
        chain_for(fake)
    assert safe_decide(context(), fake.client) == Decision(False, "api-error", detail)


def test_a_blocked_missing_run_walk_still_tries_the_merge_chain(monkeypatch: pytest.MonkeyPatch) -> None:
    merged = Decision(True, "merge-push-clean-main-merge", "stub")
    asked: list[str] = []

    def decide_merge_push(gate_context: GateContext, client: object, rules: object) -> Decision:
        asked.append(gate_context.head_sha)
        return merged

    monkeypatch.setattr("scripts.ci_bookkeeping_gate.decide_merge_push", decide_merge_push)

    assert safe_decide(context(), coalesced_review_push(CODE_FILE).client) == merged
    assert asked == [SHA_C]
