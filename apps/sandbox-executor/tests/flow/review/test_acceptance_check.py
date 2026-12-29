from __future__ import annotations

import inspect
import json
import subprocess
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor.acceptance_contract import (
    AcceptanceReplyFailure,
    CriterionVerdict,
    acceptance_record,
    acceptance_record_reusable,
    acceptance_request,
    read_acceptance_reply,
    unmet_criteria,
    validate_acceptance_reply,
)
from sandbox_executor.flow.issue_criteria import asked_criteria

from tests.review_fakes import FakeEnsemble, with_clean_peers
from tests.review_loop_stubs import EXEC_TARGET, _ensemble_ctx, _LoopStubs

HEAD = "a" * 40
OTHER_HEAD = "b" * 40
ASKED = ("Add `src/feature.py`.", "Document the flag in `docs/usage.md`")


def _entry(criterion: str, verdict: str = "met", **overrides: Any) -> dict[str, Any]:
    return {"criterion": criterion, "verdict": verdict, "reason": "the diff adds it", **overrides}


def _reply(criteria: Any, head_sha: Any = HEAD) -> dict[str, Any]:
    return {"head_sha": head_sha, "criteria": criteria}


def _valid_entries() -> list[dict[str, Any]]:
    return [_entry(text) for text in ASKED]


MALFORMED_REPLIES: dict[str, str | dict[str, Any]] = {
    "bad json": "{not json",
    "non-object reply": json.dumps(["met"]),
    "another head": _reply(_valid_entries(), OTHER_HEAD),
    "criteria not a list": _reply({"criterion": ASKED[0]}),
    "entry not an object": _reply(["met", _entry(ASKED[1])]),
    "missing criterion": _reply([_entry(ASKED[0])]),
    "repeated criterion": _reply([_entry(ASKED[0]), _entry(ASKED[0]), _entry(ASKED[1])]),
    "unknown criterion": _reply([*_valid_entries(), _entry("Delete the database")]),
    "capitalised verdict": _reply([_entry(ASKED[0], "Met"), _entry(ASKED[1])]),
    "partial verdict": _reply([_entry(ASKED[0], "partially"), _entry(ASKED[1])]),
    "empty verdict": _reply([_entry(ASKED[0], ""), _entry(ASKED[1])]),
    "unhashable verdict": _reply([_entry(ASKED[0], ["met"]), _entry(ASKED[1])]),
    "empty reason": _reply([_entry(ASKED[0], reason="  "), _entry(ASKED[1])]),
    "non-string reason": _reply([_entry(ASKED[0], reason=3), _entry(ASKED[1])]),
    "non-list evidence": _reply([_entry(ASKED[0], evidence="src/feature.py"), _entry(ASKED[1])]),
    "non-string run-only path": _reply([_entry(ASKED[0], run_only_paths=[1]), _entry(ASKED[1])]),
}


@pytest.mark.parametrize("reply", MALFORMED_REPLIES.values(), ids=MALFORMED_REPLIES.keys())
def test_a_malformed_reply_fails_closed_with_a_cause(reply: str | dict[str, Any]) -> None:
    reply_text = reply if isinstance(reply, str) else json.dumps(reply)

    validated = validate_acceptance_reply(reply_text, HEAD, ASKED)

    assert isinstance(validated, AcceptanceReplyFailure)
    assert validated.cause


def test_a_missing_reply_file_fails_closed(tmp_path: Path) -> None:
    validated = read_acceptance_reply(tmp_path / "reply.json", HEAD, ASKED)

    assert isinstance(validated, AcceptanceReplyFailure)
    assert "could not be read" in validated.cause


def test_a_reply_matching_through_normalisation_is_accepted(tmp_path: Path) -> None:
    reply_path = tmp_path / "reply.json"
    entries = [
        _entry("Add src/feature.py", evidence=["src/feature.py"]),
        _entry("Document the flag in docs/usage.md.", "unmet", reason="docs/usage.md is unchanged"),
    ]
    reply_path.write_text(json.dumps(_reply(entries)), encoding="utf-8")

    validated = read_acceptance_reply(reply_path, HEAD, ASKED)

    assert validated == (
        CriterionVerdict(ASKED[0], "met", "the diff adds it", ("src/feature.py",)),
        CriterionVerdict(ASKED[1], "unmet", "docs/usage.md is unchanged"),
    )
    assert unmet_criteria(validated) == [(ASKED[1], "docs/usage.md is unchanged")]


def test_the_request_carries_only_criteria_diff_and_head() -> None:
    request = acceptance_request(ASKED, "+added line", HEAD)

    assert list(inspect.signature(acceptance_request).parameters) == ["criteria", "diff", "head_sha"]
    assert set(request) == {"criteria", "diff", "head_sha"}
    assert request["criteria"][0] == {"text": ASKED[0], "key": "Add src/feature.py"}


def test_criteria_sharing_a_normalised_key_are_asked_once_and_judged_once() -> None:
    request = acceptance_request((ASKED[0], ASKED[1], "Add src/feature.py"), "+added line", HEAD)
    asked = [entry["text"] for entry in request["criteria"]]
    entries = [_entry(text) for text in asked]

    validated = validate_acceptance_reply(json.dumps(_reply(entries)), HEAD, asked)

    assert asked == list(ASKED)
    assert [verdict.criterion for verdict in validated] == list(ASKED)


def _record(head_sha: str = HEAD, criteria: tuple[str, ...] = ASKED) -> dict[str, Any]:
    verdicts = [CriterionVerdict(text, "met", "the diff adds it") for text in criteria]
    return acceptance_record(head_sha, criteria, verdicts)


def _covers(answer: bool) -> Any:
    return lambda _recorded, _current: answer


REUSE_CASES = {
    "same head": (_record(), HEAD, _covers(False), True),
    "ledger-only commit covered": (_record(), OTHER_HEAD, _covers(True), True),
    "code commit not covered": (_record(), OTHER_HEAD, _covers(False), False),
    "edited criterion": (_record(criteria=(ASKED[0], "Document another flag")), HEAD, _covers(True), False),
    "missing record": (None, HEAD, _covers(True), False),
    "record not a dict": (["met"], HEAD, _covers(True), False),
    "record without head": ({**_record(), "head_sha": None}, HEAD, _covers(True), False),
    "record with a bad verdict": (
        {**_record(), "verdicts": [_entry(ASKED[0], "Met"), _entry(ASKED[1])]},
        HEAD,
        _covers(True),
        False,
    ),
    "record without verdicts": ({"head_sha": HEAD, "criteria": list(ASKED)}, HEAD, _covers(True), False),
}


@pytest.mark.parametrize(("record", "head", "covers", "reusable"), REUSE_CASES.values(), ids=REUSE_CASES.keys())
def test_a_record_is_reused_only_for_the_same_criteria_and_a_covered_head(
    record: Any, head: str, covers: Any, reusable: bool
) -> None:
    assert acceptance_record_reusable(record, ASKED, head, covers) is reusable


def _box(text: str, checked: bool = False) -> dict[str, Any]:
    return {"source": "body", "comment_id": None, "line_index": 0, "checked": checked, "text": text}


def test_asked_criteria_leaves_out_boxes_judged_elsewhere() -> None:
    kept = [_box("Add `src/feature.py`"), _box("Ticked but never attested `src/b.py`", checked=True)]
    boxes = [
        *kept,
        _box("Add `src/later.py` (slice: #11)"),
        _box("~~Add `src/old.py`~~ superseded by #12"),
        _box("Attested earlier `src/a.py`", checked=True),
    ]

    assert asked_criteria(boxes, (), {"Attested earlier src/a.py"}) == kept


def test_asked_criteria_leaves_out_boxes_outside_the_intent_criteria() -> None:
    boxes = [_box("Add `src/feature.py`"), _box("Rewrite the scheduler")]

    assert asked_criteria(boxes, ("Add src/feature.py",), ()) == boxes[:1]


CRITERIA = (
    "The loop records the acceptance verdict",
    "Unmet criteria reach the resolver as findings",
    "A failed check halts the flow",
)
ISSUE_NUMBER = "#42"

Reply = Callable[[str, Sequence[str]], dict[str, Any]]


def _issue_body(lines: Sequence[str] = CRITERIA) -> str:
    return "## Acceptance\n\n" + "\n".join(f"- [ ] {line}" for line in lines)


def _issue_cli(body: str) -> Callable[[list[str], str], subprocess.CompletedProcess[str]]:
    def run(args: list[str], _cwd: str) -> subprocess.CompletedProcess[str]:
        assert args[:2] == ["issue", "view"]
        return subprocess.CompletedProcess(args, 0, json.dumps({"body": body, "comments": []}), "")

    return run


def verdicts_reply(*unmet: str, evidence: Sequence[str] = ("src/app.py",)) -> Reply:
    def reply(head_sha: str, criteria: Sequence[str]) -> dict[str, Any]:
        verdicts = [
            {
                "criterion": text,
                "verdict": "unmet" if text in unmet else "met",
                "reason": f"diff shows {text[:12]}",
                "evidence": [] if text in unmet else list(evidence),
            }
            for text in criteria
        ]
        return {"status": "ok", "head_sha": head_sha, "verdicts": verdicts}

    return reply


def raising_reply(head_sha: str, criteria: Sequence[str]) -> dict[str, Any]:
    raise OSError("the transport file vanished")


def failed_reply(head_sha: str, criteria: Sequence[str]) -> dict[str, Any]:
    return {"status": "failed", "cause": "the judge wrote no reply"}


class ScriptedCheck:
    def __init__(self, *replies: Reply, ensemble: FakeEnsemble | None = None) -> None:
        self.replies = list(replies)
        self.ensemble = ensemble
        self.calls: list[dict[str, Any]] = []

    def __call__(self, context: Any, target: Any, criteria: list[str], target_branch: str) -> dict[str, Any]:
        passes = len(self.ensemble.calls) if self.ensemble is not None else None
        self.calls.append(
            {
                "head_sha": target.head_sha,
                "criteria": list(criteria),
                "ensemble_passes": passes,
                "base_branch": target_branch,
            }
        )
        reply = self.replies.pop(0) if len(self.replies) > 1 else self.replies[0]
        return reply(target.head_sha, criteria)


class RecordingResolver:
    def __init__(self, disposition: str = "applied", pushed_heads: Sequence[str] = ()) -> None:
        self.disposition = disposition
        self.pushed_heads = list(pushed_heads)
        self.findings: list[list[Any]] = []

    def __call__(self, target, iteration, findings, action_ids, rejected_findings) -> dict[str, Any]:
        self.findings.append(list(findings))
        dispositions = [
            {
                "id": f.id,
                "severity": f.severity,
                "path": f.path,
                "line": f.line,
                "summary": f.summary,
                "disposition": self.disposition,
                "rejection_reason": "the diff already meets it" if self.disposition == "rejected" else None,
                "evidence": "tests/test_app.py::test_ok passed",
            }
            for f in findings
        ]
        if self.pushed_heads:
            return {"dispositions": dispositions, "head_sha": self.pushed_heads.pop(0), "pushed": True}
        return {"dispositions": dispositions, "pushed": False}


class AdvancingClock:
    def __init__(self) -> None:
        self.now = 0.0

    def clock(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds


@dataclass
class LoopSetup:
    ensemble: FakeEnsemble | None = None
    resolver: RecordingResolver | None = None
    body: str | None = None
    cli: Callable[[list[str], str], subprocess.CompletedProcess[str]] | None = None
    max_iterations: int = 3
    stubs: _LoopStubs | None = None
    checkpoint: dict[str, Any] | None = None
    synthetic_changed_paths: tuple[str, ...] = ("src/app.py",)
    auto_pr: bool = False


def run_loop(
    tmp_path, check: ScriptedCheck | None, setup: LoopSetup | None = None, **ctx_kwargs: Any
) -> tuple[dict[str, Any], Any]:
    from sandbox_executor.flow import run_review_loop
    from sandbox_executor.flow.review import acceptance_check

    setup = setup or LoopSetup()
    ctx_kwargs.setdefault("closing_issue", ISSUE_NUMBER)
    ctx = _ensemble_ctx(tmp_path, **ctx_kwargs)
    if setup.checkpoint is not None:
        _checkpointed_review(ctx, setup.checkpoint)
    stubs = setup.stubs or _LoopStubs()
    stubs.github.available = True
    stubs.github.cli = setup.cli or _issue_cli(_issue_body() if setup.body is None else setup.body)
    timing = AdvancingClock()
    with stubs, pytest.MonkeyPatch.context() as mp:
        if not (tmp_path / ".git").exists():
            mp.setattr(acceptance_check, "changed_paths_at_head", lambda *_a, **_k: setup.synthetic_changed_paths)
            mp.setattr(acceptance_check, "deleted_or_renamed_at_head", lambda *_a, **_k: ())
        res = run_review_loop(
            ctx,
            target=EXEC_TARGET,
            max_iterations=setup.max_iterations,
            ensemble_size=3,
            auto_pr=setup.auto_pr,
            run_ensemble_fn=setup.ensemble or FakeEnsemble(lambda _size: with_clean_peers([])),
            run_resolver_fn=setup.resolver or RecordingResolver(),
            run_acceptance_check_fn=check,
            clock=timing.clock,
            sleep=timing.sleep,
            ci_wait_budget=30.0,
        )
    return res, ctx


def _checkpointed_review(ctx: Any, consensus: dict[str, Any]) -> None:
    from sandbox_executor.flow import FlowStage, StageResult, StageStatus

    ctx.stage_results["review"] = StageResult(
        stage=FlowStage.REVIEW, status=StageStatus.FAILED, payload={"consensus": consensus}
    )


def _git_run(repo: Path, *args: str) -> str:
    identity = ["-c", "user.name=Test", "-c", "user.email=test@example.com", "-c", "commit.gpgsign=false"]
    return subprocess.run(
        ["git", *identity, *args], cwd=repo, check=True, capture_output=True, text=True
    ).stdout.strip()


@pytest.mark.parametrize(
    ("new_item", "reticks"),
    [
        ("src/rename_me.py", False),
        ("src/old.py", False),
        ("tests/test_deleted.py::test_deleted_file", False),
        ("test_deleted_file", False),
        ("tests/test_kept.py::test_dropped_case", False),
        ("test_dropped_case", False),
        ("src/renamed.py", True),
        ("tests/test_feature.py::test_feature_runs", True),
    ],
    ids=[
        "renamed_old_name",
        "deleted_file",
        "deleted_test_node",
        "deleted_bare_test",
        "dropped_test_node",
        "dropped_bare_test",
        "renamed_new_name",
        "head_test",
    ],
)
def test_unticked_box_hold_requires_new_evidence_present_at_head_while_fresh_box_accepts_deleted_or_renamed(
    tmp_path: Path, new_item: str, reticks: bool
) -> None:
    from functools import partial

    from sandbox_executor.acceptance_contract import MET, normalised_criterion
    from sandbox_executor.flow.criterion_evidence import (
        UNTICKED_WITHOUT_NEW_EVIDENCE_REASON,
        bare_test_nodes,
        changed_paths_at_head,
        cited_test_exists,
        deleted_or_renamed_at_head,
        exists_at_head,
        file_exists_at_head,
    )
    from sandbox_executor.flow.criterion_evidence import test_exists_at_head as head_test_exists
    from sandbox_executor.flow.review.acceptance_gate_rules import (
        RECORDED_MET_REASON,
        PullRequestEvidence,
        evaluate_boxes,
    )

    repo = tmp_path / "repo"
    (repo / "src").mkdir(parents=True)
    (repo / "tests").mkdir()
    _git_run(repo, "init", "-q", "-b", "main")
    (repo / "src" / "old.py").write_text("OLD = 1\n", encoding="utf-8")
    (repo / "src" / "rename_me.py").write_text("R = 1\n", encoding="utf-8")
    (repo / "tests" / "test_deleted.py").write_text("def test_deleted_file():\n    assert True\n", encoding="utf-8")
    (repo / "tests" / "test_kept.py").write_text(
        "def test_kept():\n    assert True\n\n\ndef test_dropped_case():\n    assert True\n", encoding="utf-8"
    )
    _git_run(repo, "add", ".")
    _git_run(repo, "commit", "-q", "-m", "base")
    _git_run(repo, "checkout", "-q", "-b", "feature")
    (repo / "src" / "feature.py").write_text("X = 1\n", encoding="utf-8")
    (repo / "src" / "old.py").unlink()
    _git_run(repo, "mv", "src/rename_me.py", "src/renamed.py")
    (repo / "tests" / "test_deleted.py").unlink()
    (repo / "tests" / "test_kept.py").write_text("def test_kept():\n    assert True\n", encoding="utf-8")
    (repo / "tests" / "test_feature.py").write_text("def test_feature_runs():\n    assert True\n", encoding="utf-8")
    _git_run(repo, "add", "-A")
    _git_run(repo, "commit", "-q", "-m", "feature")
    head = _git_run(repo, "rev-parse", "HEAD")

    criterion = "Feature works"
    verdict = CriterionVerdict(criterion, MET, "ok", evidence=("src/feature.py", new_item))
    evidence = PullRequestEvidence(
        changed_paths=changed_paths_at_head(str(repo), "main", head) or (),
        ci_green=True,
        recorded={normalised_criterion(criterion): verdict},
        path_exists_at_head=partial(exists_at_head, str(repo), head),
        file_exists_at_head=partial(file_exists_at_head, str(repo), head),
        cited_test_exists=partial(cited_test_exists, str(repo), "main", head),
        test_exists_at_head=partial(head_test_exists, str(repo), head),
        bare_test_nodes=partial(bare_test_nodes, str(repo), "main", head),
        deleted_or_renamed_paths=deleted_or_renamed_at_head(str(repo), "main", head) or (),
    )
    box = {"source": "body", "comment_id": None, "line_index": 0, "checked": False, "text": criterion}

    (fresh,) = evaluate_boxes([box], evidence, {})
    assert fresh["met"] is True and fresh["reason"] == RECORDED_MET_REASON

    (held_or_met,) = evaluate_boxes([box], evidence, {criterion: ["src/feature.py"]})
    assert held_or_met["met"] is reticks
    assert held_or_met["reason"] == (RECORDED_MET_REASON if reticks else UNTICKED_WITHOUT_NEW_EVIDENCE_REASON)
