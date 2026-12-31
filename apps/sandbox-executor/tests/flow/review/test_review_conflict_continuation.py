from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor.entrypoint.test_measurement import TestMeasurement
from sandbox_executor.flow.review import local_tests, loop_iteration
from sandbox_executor.flow.review.carried_findings import serialize_open
from sandbox_executor.flow.review.ensemble import _resolve_reviewed_target
from sandbox_executor.git import run_git
from sandbox_executor.review_ensemble import ReviewerResult
from sandbox_executor.review_report import FindingRow
from sandbox_executor.review_target import ReviewTarget

from tests.flow.github.fake_github import FakeGitHub, ci_checks_payload, merge_view
from tests.flow.helpers import _git
from tests.flow.review.test_conflict_halt import ConflictResolver, ReviewRun, install_resolver
from tests.flow.sync_boundary_repos import APP, CODE_BASE, FLOW_CODE, LEDGER, ledger_conflict
from tests.flow_repo_templates import build_flow_history
from tests.ledger_conflict_repos import FLOW_BRANCH, commit_on
from tests.review_fakes import FakeEnsemble, objecting_reviewer, with_clean_peers
from tests.review_loop_stubs import _rows, ledger_rows
from tests.test_review_ci_wait import FakeTime


@dataclass
class OriginGitHub(FakeGitHub):
    origin: Path = Path()
    merged_after_conflict: bool = False

    def _mergeability(self, branch: str) -> Any:
        probe = run_git(["merge-tree", "--write-tree", "main", branch], cwd=str(self.origin), check=False)
        seen_conflict = (self.standing_view or {}).get("mergeable") == "CONFLICTING"
        self.standing_view = merge_view("CONFLICTING", "DIRTY") if probe.returncode else merge_view()
        if self.merged_after_conflict and seen_conflict:
            self.standing_view = {**merge_view("UNKNOWN", "UNKNOWN"), "state": "MERGED"}
        return super()._mergeability(branch)


@dataclass
class GateRace:
    run: ReviewRun
    peer: Path
    during_reviews: Sequence[Callable[[], object]] = ()
    reviews: Sequence[ReviewerResult | None] = ()
    origin_heads: list[str] = field(default_factory=list)

    def __post_init__(self) -> None:
        self.ensemble = FakeEnsemble(self._review)
        self.fake_time = FakeTime()

    def _review(self, size: int) -> list[ReviewerResult]:
        turn = len(self.origin_heads)
        self.origin_heads.append(self.run.origin_head)
        if turn < len(self.during_reviews):
            self.during_reviews[turn]()
        review = self.reviews[turn] if turn < len(self.reviews) else None
        return with_clean_peers([review] if review else [], size)

    def land(self, path: str, text: str, subject: str) -> Callable[[], object]:
        return lambda: commit_on(self.peer, "main", {path: text}, subject)

    def loop(self, **options: Any) -> dict[str, Any]:
        time_seams = {"clock": self.fake_time.clock, "sleep": self.fake_time.sleep}
        return self.run.loop(run_ensemble_fn=self.ensemble, **time_seams, **options)

    def reviewed_heads(self) -> list[str]:
        return [call["request"].head_sha for call in self.ensemble.calls]

    def approvals(self) -> list[str]:
        return [body for _target, flag, body in self.run.posts() if flag == "--approve"]


def _keep_both_sides(worktree: Path) -> None:
    target_text = _git(worktree, "show", f"origin/main:{APP}")
    (worktree / APP).write_text(f"x = 1\n{target_text}\n", encoding="utf-8")


@dataclass
class ReviewResolver:
    disposition: str
    heads: list[str] = field(default_factory=list)

    def __call__(self, target: ReviewTarget, findings: list[FindingRow], **_kwargs: Any) -> dict[str, Any]:
        self.heads.append(target.head_sha)
        answer = {"disposition": self.disposition, "rejection_reason": "inaccurate", "evidence": f"{APP}:1"}
        return {"dispositions": [{**asdict(finding), **answer} for finding in findings], "pushed": False}


@pytest.fixture
def race(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> GateRace:
    resolver = install_resolver(monkeypatch, ConflictResolver(edit=_keep_both_sides))
    monkeypatch.setattr(loop_iteration, "_resolve_reviewed_target", _resolve_reviewed_target)
    monkeypatch.setattr(local_tests, "run_git", run_git)
    green = TestMeasurement(1.0, 1, 1, 0, 0, None, "")
    monkeypatch.setattr(local_tests, "run_measurement", lambda _workspace: green)
    run = ReviewRun(build_flow_history(tmp_path, CODE_BASE, (FLOW_CODE,)), resolver)
    run.github = OriginGitHub(origin=run.repos.origin, checks=ci_checks_payload(passed=1))
    _git(tmp_path, "clone", "-q", str(run.repos.origin), "peer")
    return GateRace(run, tmp_path / "peer")


def test_the_merged_head_is_reviewed_again_in_the_same_run_and_approved_once(race: GateRace) -> None:
    race.during_reviews = [race.land(APP, "y = 2\n", "feat (#41)")]

    res = race.loop()

    first, merged = race.reviewed_heads()
    assert race.origin_heads[1] == merged != first
    _git(race.run.repos.origin, "merge-base", "--is-ancestor", "main", merged)
    assert res["approved"] is True and res["consensus"]["target_commit"] == merged
    assert len(race.approvals()) == len(race.run.posts()) == 1 and merged[:7] in race.approvals()[0]
    assert (
        len(_rows(race.run.repos.work, "ACT-GATE")) == len(ledger_rows(race.run.repos.work, entry_type="summary")) == 1
    )


def test_a_rejection_from_before_the_merge_is_recorded_once_and_still_counts(race: GateRace) -> None:
    race.reviews = [objecting_reviewer(1)]
    race.during_reviews = [lambda: None, race.land(APP, "y = 2\n", "feat (#41)")]
    resolver = ReviewResolver("rejected")

    res = race.loop(run_resolver_fn=resolver)

    assert len(race.reviewed_heads()) == 3 and len(resolver.heads) == 1
    assert res["approved"] is True and len(race.approvals()) == 1
    assert [row["review_disposition"] for row in _rows(race.run.repos.work, "ACT-RES")] == ["rejected"]


def test_a_carried_fix_recorded_with_the_merged_approval_blocks_no_later_approval(race: GateRace) -> None:
    finding = FindingRow("R1-F1", "important", APP, 1, (1,), "the handler drops an event", "keep it")
    race.run.context.carried_review_findings = serialize_open([finding], {})
    race.during_reviews = [race.land(APP, "y = 2\n", "feat (#41)")]
    resolver = ReviewResolver("applied")

    res = race.loop(run_resolver_fn=resolver)

    assert len(race.reviewed_heads()) == 2 and len(resolver.heads) == 1
    assert res["approved"] is True and len(race.approvals()) == 1 and res["open_findings"] == []
    assert [row["review_disposition"] for row in _rows(race.run.repos.work, "ACT-RES")] == ["applied"]


def test_an_objection_on_the_merged_head_posts_no_approval_and_starts_the_resolver(race: GateRace) -> None:
    race.reviews = [None, objecting_reviewer(1)]
    race.during_reviews = [race.land(APP, "y = 2\n", "feat (#41)")]
    resolver = ReviewResolver("rejected")

    res = race.loop(run_resolver_fn=resolver, max_iterations=2)

    assert res["approved"] is False and race.approvals() == []
    assert resolver.heads == [race.reviewed_heads()[1]]


def test_no_earlier_reviewer_is_reused_when_only_the_target_side_changed(
    race: GateRace, monkeypatch: pytest.MonkeyPatch
) -> None:
    for module in ("loop_iteration", "loop_finalize", "approval_carry_over", "approval_gates"):
        monkeypatch.setattr(
            f"sandbox_executor.flow.review.{module}.approval_fingerprint_of", lambda *_args, **_kwargs: "pf2:same"
        )
    race.during_reviews = [race.land(APP, "y = 2\n", "feat (#41)")]

    res = race.loop()

    first, merged = race.reviewed_heads()
    assert first != merged and res["consensus"]["target_commit"] == merged


def test_without_an_iteration_left_the_run_halts_naming_the_merged_head_and_the_budget(race: GateRace) -> None:
    race.during_reviews = [race.land(APP, "y = 2\n", "feat (#41)")]

    res = race.loop(max_iterations=1)

    merged_head = _git(race.run.repos.work, "rev-list", "--merges", "-1", "HEAD")
    assert res["approved"] is False and res["consensus"]["status"] == "conflict_gate"
    assert res["error"] == (
        f"conflict gate: target branch 'main' merged at {merged_head[:8]}, but the review budget of 1 iteration(s) is "
        "spent; a resume with --from-stage review and a higher --max-review-iterations reviews that head"
    )
    assert len(race.reviewed_heads()) == 1 and race.run.posts() == []


def test_a_resume_after_the_budget_halt_reviews_a_merged_head_that_differs_only_in_a_knowledge_file(
    race: GateRace,
) -> None:
    notes = "holon-knowledge/notes.md"
    race.run.resolver.edit = lambda worktree: (worktree / notes).write_text("own and target\n", encoding="utf-8")
    commit_on(race.run.repos.work, FLOW_BRANCH, {notes: "own\n"}, "own notes")
    race.during_reviews = [race.land(notes, "target\n", "docs (#41)")]
    halted = race.loop(max_iterations=1)

    race.reviews = [None, objecting_reviewer(1)]
    resumed = race.loop(max_iterations=1)

    assert "review budget of 1 iteration(s) is spent" in halted["error"] and len(race.reviewed_heads()) == 2
    assert _git(race.run.repos.work, "show", f"{race.reviewed_heads()[1]}:{notes}") == "own and target"
    assert resumed["approved"] is False and race.approvals() == []


def test_a_pull_request_merged_meanwhile_ends_the_run_as_merged(race: GateRace) -> None:
    race.run.github.merged_after_conflict = True
    race.during_reviews = [race.land(APP, "y = 2\n", "feat (#41)")]

    res = race.loop()

    assert res["merged"] is True and res["total_iterations"] == 1
    assert len(race.reviewed_heads()) == 1 and race.run.posts() == []


def test_a_merge_without_a_code_change_carries_the_approval_over_without_reviewers(race: GateRace) -> None:
    target_row, own_row = ledger_conflict(1)
    commit_on(race.run.repos.work, own_row.branch, own_row.files, own_row.message)
    race.during_reviews = [race.land(LEDGER, target_row.files[LEDGER], "rows (#41)")]

    res = race.loop()

    assert len(race.reviewed_heads()) == len(race.approvals()) == len(_rows(race.run.repos.work, "ACT-CARRY")) == 1
    assert res["approved"] is True and _rows(race.run.repos.work, "ACT-GATE") == []


@pytest.mark.parametrize(("option", "reviews"), [("skip_post", 1), ("dry_run", 0)])
def test_a_run_that_posts_nothing_merges_nothing_and_continues_nowhere(
    race: GateRace, option: str, reviews: int
) -> None:
    race.during_reviews = [race.land(APP, "y = 2\n", "feat (#41)")]
    head_before = _git(race.run.repos.work, "rev-parse", "HEAD")

    res = race.loop(**{option: True})

    assert len(race.reviewed_heads()) == reviews and res["total_iterations"] == 1
    assert race.run.posts() == [] and "error" not in res
    assert _git(race.run.repos.work, "rev-list", "--merges", f"{head_before}..HEAD") == ""


@pytest.mark.parametrize(("budget", "approved"), [(3, True), (2, False)])
def test_a_second_conflict_at_the_gate_is_handled_again_until_the_budget_is_spent(
    race: GateRace, budget: int, approved: bool
) -> None:
    race.during_reviews = [race.land(APP, "y = 2\n", "feat (#41)"), race.land(APP, "y = 3\n", "feat (#42)")]

    res = race.loop(max_iterations=budget)

    assert len(race.reviewed_heads()) == budget and len(_rows(race.run.repos.work, "ACT-GATE")) == 2
    assert res["approved"] is approved and len(race.approvals()) == int(approved)
    assert ("review budget of 2 iteration(s) is spent" in str(res.get("error"))) is not approved
