from __future__ import annotations

from typing import Any

import pytest
from sandbox_executor import issue_overlap
from sandbox_executor.flow.admission_decision import AdmissionConflict, AdmissionDecision
from sandbox_executor.flow.context import FlowContext
from sandbox_executor.flow.in_flight import PULL_REQUEST_OPEN
from sandbox_executor.flow.in_flight_liveness import FOUND_ON_REMOTE, BlockerProvenance
from sandbox_executor.touch_set import TouchSet

QUALIFIED = "Owner/target#7"
SCOPE = ["src/widget.py", "src/util/helper.py"]


class _DecisionRecorder:
    def __init__(self, decision: AdmissionDecision) -> None:
        self.decision = decision
        self.calls: list[tuple[FlowContext, TouchSet | None]] = []

    def __call__(
        self, context: FlowContext, run_gh: Any, run_git: Any, *, own: TouchSet | None = None
    ) -> AdmissionDecision:
        self.calls.append((context, own))
        return self.decision


def _stub_decision(monkeypatch: pytest.MonkeyPatch, decision: AdmissionDecision) -> _DecisionRecorder:
    recorder = _DecisionRecorder(decision)
    monkeypatch.setattr(issue_overlap, "decide_admission", recorder)
    return recorder


def _conflict(label: str, files: tuple[str, ...], pull_request_number: int) -> AdmissionConflict:
    return AdmissionConflict(
        label=label,
        files=files,
        direct_files=files,
        provenance=BlockerProvenance(
            f"refs/heads/{label.rsplit('/', 1)[-1]}", FOUND_ON_REMOTE, pull_request_number, PULL_REQUEST_OPEN
        ),
    )


def test_an_intent_with_no_scope_key_is_never_checked(monkeypatch: pytest.MonkeyPatch) -> None:
    recorder = _stub_decision(monkeypatch, AdmissionDecision(admitted=True))

    assert issue_overlap.overlap_refusal(QUALIFIED, {"goal": "no scope"}, "/tmp/repo") is None
    assert recorder.calls == []


def test_an_empty_scope_list_is_never_checked(monkeypatch: pytest.MonkeyPatch) -> None:
    recorder = _stub_decision(monkeypatch, AdmissionDecision(admitted=True))

    assert issue_overlap.overlap_refusal(QUALIFIED, {"scope": []}, "/tmp/repo") is None
    assert recorder.calls == []


def test_a_scope_that_is_not_a_path_list_is_never_checked(monkeypatch: pytest.MonkeyPatch) -> None:
    recorder = _stub_decision(monkeypatch, AdmissionDecision(admitted=True))

    assert issue_overlap.overlap_refusal(QUALIFIED, {"scope": "src/widget.py"}, "/tmp/repo") is None
    assert recorder.calls == []


def test_an_admitted_decision_returns_none(monkeypatch: pytest.MonkeyPatch) -> None:
    recorder = _stub_decision(monkeypatch, AdmissionDecision(admitted=True))

    assert issue_overlap.overlap_refusal(QUALIFIED, {"scope": SCOPE}, "/tmp/repo") is None
    assert len(recorder.calls) == 1


def test_a_refusal_names_every_blocker_and_every_overlapping_file(monkeypatch: pytest.MonkeyPatch) -> None:
    decision = AdmissionDecision(
        False,
        conflicts=(
            _conflict("Owner/target/flow-a", ("src/widget.py",), 21),
            _conflict("Owner/target/flow-b", ("src/util/helper.py",), 22),
        ),
    )
    _stub_decision(monkeypatch, decision)

    message = issue_overlap.overlap_refusal(QUALIFIED, {"scope": SCOPE}, "/tmp/repo")

    assert message is not None
    assert message.startswith(f"Error: --issue {QUALIFIED} cannot start: ")
    refusal_line, provenance_a, provenance_b = message.split("\n")
    assert "Owner/target/flow-a" in refusal_line
    assert "Owner/target/flow-b" in refusal_line
    assert "src/widget.py" in refusal_line
    assert "src/util/helper.py" in refusal_line
    assert provenance_a.startswith("Stage 3 admission: blocker Owner/target/flow-a: ")
    assert provenance_b.startswith("Stage 3 admission: blocker Owner/target/flow-b: ")
    assert "pull request #21 OPEN" in provenance_a
    assert "pull request #22 OPEN" in provenance_b


def test_a_refusal_with_only_a_reason_names_the_reason(monkeypatch: pytest.MonkeyPatch) -> None:
    _stub_decision(monkeypatch, AdmissionDecision(False, reason="the remote could not be fetched: offline"))

    message = issue_overlap.overlap_refusal(QUALIFIED, {"scope": SCOPE}, "/tmp/repo")

    assert message is not None
    assert message == (
        f"Error: --issue {QUALIFIED} cannot start: Stage 3 refused: the remote could not be fetched: offline; "
        "or rerun with --allow-overlap to admit it anyway."
    )


def test_the_check_context_carries_allow_overlap(monkeypatch: pytest.MonkeyPatch) -> None:
    recorder = _stub_decision(monkeypatch, AdmissionDecision(admitted=True))

    issue_overlap.overlap_refusal(QUALIFIED, {"scope": SCOPE}, "/tmp/repo", allow_overlap=True)

    context, _own = recorder.calls[0]
    assert context.allow_overlap is True


def test_the_check_context_omits_allow_overlap_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    recorder = _stub_decision(monkeypatch, AdmissionDecision(admitted=True))

    issue_overlap.overlap_refusal(QUALIFIED, {"scope": SCOPE}, "/tmp/repo")

    context, _own = recorder.calls[0]
    assert context.allow_overlap is False


def test_the_check_context_supersedes_the_named_pull_requests(monkeypatch: pytest.MonkeyPatch) -> None:
    recorder = _stub_decision(monkeypatch, AdmissionDecision(admitted=True))

    issue_overlap.overlap_refusal(QUALIFIED, {"scope": SCOPE}, "/tmp/repo", supersedes=(22, 21, 21))

    context, _own = recorder.calls[0]
    assert context.superseded_pull_requests == [21, 22]


def test_allow_overlap_admits_a_seed_time_refusal(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    from sandbox_executor.flow import admission_decision
    from sandbox_executor.flow.in_flight import AdmissionUnavailable

    # why: the fetch failure is the smallest real refusal decide_admission can produce without a live remote
    monkeypatch.setattr(
        admission_decision, "fetch_origin", lambda _worktree, _run_gh: AdmissionUnavailable("the remote is offline")
    )

    assert issue_overlap.overlap_refusal(QUALIFIED, {"scope": SCOPE}, str(tmp_path)) is not None
    assert issue_overlap.overlap_refusal(QUALIFIED, {"scope": SCOPE}, str(tmp_path), allow_overlap=True) is None


def test_the_context_is_a_dry_run_whose_own_touch_set_lists_the_scope_paths(monkeypatch: pytest.MonkeyPatch) -> None:
    recorder = _stub_decision(monkeypatch, AdmissionDecision(admitted=True))
    intent = {"goal": "scoped", "scope": SCOPE}

    issue_overlap.overlap_refusal(QUALIFIED, intent, "/tmp/repo")

    context, own = recorder.calls[0]
    assert context.dry_run is True
    assert context.token_reduce is False
    assert context.target_worktree == "/tmp/repo"
    assert context.intent_data == intent
    assert isinstance(own, TouchSet)
    assert TouchSet.from_row(SCOPE) is not None
    assert [entry.path for entry in own.entries] == SCOPE
