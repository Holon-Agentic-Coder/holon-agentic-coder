from __future__ import annotations

import pytest
from sandbox_executor.orchestration.slot_drafting import DRAFTING_PICK_CLASS
from sandbox_executor.orchestration.work_queue import (
    PICK_ORDER,
    EligibilityContext,
    WorkEntry,
    build_eligibility_context,
    build_running_context,
    build_work_entries,
    pick_order_key,
    pick_ready,
    resumable_flows,
)


def _card(entry_id: str, **overrides: object) -> dict[str, object]:
    card = {"entry_id": entry_id, "files": [], "launch_ready": True}
    card.update(overrides)
    return card


def test_pick_order_constant_lists_the_six_classes_in_code_order() -> None:
    assert PICK_ORDER == (
        "unmet_acceptance",
        "resumable_halted",
        "launch_ready",
        "earlier_attempt",
        "untouched",
        "drafting",
    )
    assert PICK_ORDER[-1] == DRAFTING_PICK_CLASS


def test_a_card_that_needs_a_draft_classifies_as_drafting() -> None:
    (entry,) = build_work_entries([{"entry_id": "d", "needs_draft": True}], [])
    assert entry.pick_class == "drafting"


def test_drafting_entries_rank_after_untouched() -> None:
    entries = [WorkEntry("a", "drafting"), WorkEntry("z", "untouched")]
    assert [entry.entry_id for entry in sorted(entries, key=pick_order_key)] == ["z", "a"]


def test_a_launch_ready_card_that_needs_a_draft_stays_launch_ready() -> None:
    (entry,) = build_work_entries([_card("ready", needs_draft=True)], [])
    assert entry.pick_class == "launch_ready"


@pytest.mark.parametrize(
    ("overrides", "expected_class"),
    [({"acceptance_unmet": True}, "unmet_acceptance"), ({"attempt_count": 1}, "earlier_attempt")],
)
def test_an_earlier_class_wins_over_needs_draft(overrides: dict[str, object], expected_class: str) -> None:
    (entry,) = build_work_entries([_card("d", launch_ready=False, needs_draft=True, **overrides)], [])
    assert entry.pick_class == expected_class


def test_pick_order_key_puts_every_class_boundary_in_pick_order() -> None:
    entries = [
        WorkEntry("c", "untouched"),
        WorkEntry("b", "earlier_attempt", attempt_count=1),
        WorkEntry("a", "launch_ready"),
        WorkEntry("z", "resumable_halted"),
        WorkEntry("u", "unmet_acceptance"),
    ]
    assert [entry.entry_id for entry in sorted(entries, key=pick_order_key)] == ["u", "z", "a", "b", "c"]


def test_pick_order_key_ties_break_by_attempt_count_then_entry_id() -> None:
    entries = [WorkEntry("b1", "earlier_attempt", attempt_count=1), WorkEntry("a3", "earlier_attempt", attempt_count=3)]
    assert [entry.entry_id for entry in sorted(entries, key=pick_order_key)] == ["a3", "b1"]
    same = [WorkEntry("zeta", "untouched"), WorkEntry("alpha", "untouched")]
    assert [entry.entry_id for entry in sorted(same, key=pick_order_key)] == ["alpha", "zeta"]


def _pick_head(
    card_overrides: dict[str, object], context: EligibilityContext
) -> tuple[str | None, list[tuple[str, str]]]:
    result = pick_ready(build_work_entries([_card("head", **card_overrides)], []), context)
    skips = [(skip.entry_id, skip.reason) for skip in result.skipped]
    return (result.entry.entry_id if result.entry else None), skips


def test_eligible_head_is_picked_with_no_skips() -> None:
    assert _pick_head({}, EligibilityContext()) == ("head", [])


def test_overlap_with_running_flow_files_skips_the_entry() -> None:
    context = EligibilityContext(running_files=frozenset({"pkg/a.py"}))
    assert _pick_head({"files": ["pkg/a.py"]}, context) == (None, [("head", "overlap_running_flow")])


def test_unavailable_pull_request_files_yield_the_waiting_reason() -> None:
    context = EligibilityContext(open_pr_files=None)
    assert _pick_head({"files": ["pkg/a.py"]}, context) == (None, [("head", "github_unavailable")])


def test_overlap_with_open_pull_request_files_skips_the_entry() -> None:
    context = EligibilityContext(open_pr_files=frozenset({"pkg/a.py"}))
    assert _pick_head({"files": ["pkg/b.py"]}, context) == ("head", [])
    assert _pick_head({"files": ["pkg/a.py"]}, context) == (None, [("head", "overlap_open_pr")])


@pytest.mark.parametrize("held", ["pkg/", "pkg", "pkg/*.py", "pkg/**"])
def test_a_directory_or_glob_held_by_a_running_flow_skips_the_files_it_covers(held: str) -> None:
    context = EligibilityContext(running_files=frozenset({held}), open_pr_files=frozenset())
    assert _pick_head({"files": ["pkg/a.py"]}, context) == (None, [("head", "overlap_running_flow")])
    assert _pick_head({"files": ["pkgx/a.py"]}, context) == ("head", [])


@pytest.mark.parametrize("held", ["pkg/", "pkg", "pkg/*.py", "pkg/**"])
def test_a_directory_or_glob_held_by_an_open_pull_request_skips_the_files_it_covers(held: str) -> None:
    context = EligibilityContext(open_pr_files=frozenset({held}))
    assert _pick_head({"files": ["pkg/a.py"]}, context) == (None, [("head", "overlap_open_pr")])
    assert _pick_head({"files": ["docs/a.md"]}, context) == ("head", [])


def test_solo_only_entries_wait_while_any_flow_runs() -> None:
    context = EligibilityContext(running_flow_count=1)
    assert _pick_head({"solo_only": True}, context) == (None, [("head", "solo_only")])
    assert _pick_head({"solo_only": True}, EligibilityContext()) == ("head", [])


def test_blocked_by_entries_never_launch() -> None:
    assert _pick_head({"blocked_by": ["I-1"]}, EligibilityContext()) == (None, [("head", "blocked_by")])


def test_rebuild_in_progress_entries_never_launch() -> None:
    assert _pick_head({"rebuild_in_progress": True}, EligibilityContext()) == (None, [("head", "rebuild_in_progress")])


def test_an_ineligible_head_never_blocks_a_later_eligible_entry() -> None:
    entries = build_work_entries([_card("blocked-head", blocked_by=["I-9"]), _card("free-second")], [])
    result = pick_ready(entries, EligibilityContext())
    assert result.entry is not None and result.entry.entry_id == "free-second"
    assert [skip.reason for skip in result.skipped] == ["blocked_by"]


def test_unmet_acceptance_entries_sort_before_resume_and_launch_entries() -> None:
    entries = build_work_entries([_card("accept", acceptance_unmet=True)], [{"entry_id": "flow-1"}])
    assert [entry.entry_id for entry in sorted(entries, key=pick_order_key)] == ["accept", "resume:flow-1"]


def test_resumable_flows_collect_only_halted_and_not_ready_states() -> None:
    flows = resumable_flows(
        [
            ("flow-1", {"status": "halted"}),
            ("flow-2", {"status": "ready"}),
            ("flow-3", None),
            ("flow-4", {"status": "not_ready", "files": ["a.py"]}),
        ]
    )
    assert [flow["entry_id"] for flow in flows] == ["flow-1", "flow-4"]
    assert flows[1]["files"] == ["a.py"]


def test_build_running_context_reads_the_live_running_set_per_pick() -> None:
    running = {"slot-1": WorkEntry("card-1", "launch_ready", files=("a.py",))}
    context = build_running_context(running, frozenset({"b.py"}))
    assert context.running_files == frozenset({"a.py"})
    assert context.running_flow_count == 1
    assert context.open_pr_files == frozenset({"b.py"})
    running["slot-2"] = WorkEntry("card-2", "launch_ready", files=("c.py",))
    grown = build_running_context(running, None)
    assert grown.running_files == frozenset({"a.py", "c.py"})
    assert grown.running_flow_count == 2


def test_build_work_entries_classes_cards_and_resume_entries() -> None:
    cards = [
        _card("accept", acceptance_unmet=True),
        _card("retry", attempt_count=2),
        _card("plain", launch_ready=False),
    ]
    entries = build_work_entries(cards, resumable_flows([("flow-1", {"status": "halted"})]))
    classes = {entry.entry_id: entry.pick_class for entry in entries}
    assert classes == {
        "accept": "unmet_acceptance",
        "retry": "earlier_attempt",
        "plain": "untouched",
        "resume:flow-1": "resumable_halted",
    }


def test_the_pull_request_reader_is_called_once_when_the_context_is_built() -> None:
    calls: list[int] = []

    def read_pr_files() -> frozenset[str]:
        calls.append(1)
        return frozenset()

    context = build_eligibility_context(
        running_flow_files=["pkg/a.py"], running_flow_count=1, read_open_pr_files=read_pr_files
    )
    assert context.open_pr_files == frozenset()
    entries = build_work_entries([_card("head", files=["pkg/a.py"])], [])
    pick_ready(entries, context)
    pick_ready(entries, context)
    assert len(calls) == 1
