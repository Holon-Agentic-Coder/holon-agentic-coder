from __future__ import annotations

import json
from pathlib import Path

import pytest
from sandbox_executor.flow import FlowContext, FlowStage, StageResult, StageStatus
from sandbox_executor.flow.admission import AdmissionDecision, check_admission, format_refusal
from sandbox_executor.flow.admission_decision import AdmissionConflict
from sandbox_executor.flow.checkpoint import save_checkpoint
from sandbox_executor.flow.in_flight import AdmissionUnavailable
from sandbox_executor.flow.run_lock import acquire_flow_run_lock, release_flow_run_lock
from sandbox_executor.flow.whole_tree_ratchets import (
    WHOLE_TREE_RATCHETS_CONFIG,
    WholeTreeRatchets,
    load_whole_tree_ratchets,
    parse_whole_tree_ratchets,
)
from sandbox_executor.touch_set import TouchSet, TouchSetEntry
from sandbox_executor.touch_set_overlap import TouchSetOnBase, changed_files_overlap, declared_overlap

from tests.flow.helpers import OTHER_HEAD, FakeGh, _git, make_plan_branch, no_worktrees, seed_base_files

OWN_PLAN = "I-100-own/P-101-cccccccc-claude-agent-claude-opus-5-5/_"
SECOND_OWN_PLAN = "I-100-own/P-102-dddddddd-claude-agent-claude-opus-5-5/_"
THIRD_PLAN = "I-300-third/P-301-eeeeeeee-claude-agent-claude-opus-5-5/_"
RATCHET_TEST = "apps/sandbox-executor/tests/test_complexity_gate.py"
RATCHET_SCRIPT = "scripts/check_module_budgets.py"
SAMPLE_CONFIG = {
    "scan_roots": [
        "apps/sandbox-executor/src/",
        "apps/sandbox-executor/tests/",
        "scripts/",
    ],
    "ratchet_paths": [
        RATCHET_TEST,
        RATCHET_SCRIPT,
        "holon-config/hygiene/module_budgets.json",
    ],
}


@pytest.fixture(autouse=True)
def _release_run_locks():
    yield
    release_flow_run_lock()


def _own_context(host: Path, plan_branch: str = OWN_PLAN, **overrides) -> FlowContext:
    return FlowContext(
        target_worktree=str(host),
        plan_branch=plan_branch,
        intent_branch="I-100-own/_",
        token_reduce=False,
        **overrides,
    )


def _other_pr(diff: list[str] | str) -> FakeGh:
    return FakeGh([{"number": 7, "headRefName": OTHER_HEAD, "baseRefName": "main"}], {7: diff})


def _write_config_on_main(host: Path, content: str) -> None:
    _git(host, "checkout", "-q", "main")
    config_file = host / WHOLE_TREE_RATCHETS_CONFIG
    config_file.parent.mkdir(parents=True, exist_ok=True)
    config_file.write_text(content, encoding="utf-8")
    _git(host, "add", WHOLE_TREE_RATCHETS_CONFIG)
    _git(host, "commit", "-q", "-m", "add whole-tree ratchets config")
    _git(host, "push", "-q", "origin", "main")


def _setup_repo(
    flow_repos: tuple[Path, Path],
    own_touch_set: list[dict],
    base_paths: list[str] | None = None,
    config_text: str | None = None,
) -> Path:
    host, _origin = flow_repos
    if base_paths:
        seed_base_files(host, base_paths)
    if config_text is not None:
        _write_config_on_main(host, config_text)
    make_plan_branch(host, OWN_PLAN, own_touch_set)
    _git(host, "push", "-q", "origin", OWN_PLAN)
    _git(host, "push", "-q", "origin", f"main:refs/heads/{OTHER_HEAD}")
    return host


def _second_worktree_flow(
    host: Path,
    tmp_path: Path,
    touch_set: list[dict],
    admission_data: dict | None = None,
) -> Path:
    make_plan_branch(host, THIRD_PLAN, touch_set)
    _git(host, "push", "-q", "origin", THIRD_PLAN)
    second = tmp_path / "second"
    _git(host, "worktree", "add", "-q", "--detach", str(second), "main")
    context = FlowContext(
        target_worktree=str(second),
        intent_data={"slug": "third"},
        plan_branch=THIRD_PLAN,
        admission=admission_data,
    )
    for stage in (FlowStage.INTENT, FlowStage.PLAN):
        context.stage_results[stage.value] = StageResult(stage=stage, status=StageStatus.SUCCESS)
    save_checkpoint(context)
    assert acquire_flow_run_lock(str(second), "third", "live-third") is not None
    return second


def test_absent_config_defaults_to_zero_extra_conflicts_without_git_show(flow_repos):
    host = _setup_repo(
        flow_repos,
        [{"path": RATCHET_TEST}],
        base_paths=[RATCHET_TEST, "apps/sandbox-executor/src/sandbox_executor/existing.py"],
    )
    calls: list[list[str]] = []

    def recording_git(args, cwd):
        calls.append(args)
        return no_worktrees(args, cwd)

    decision = check_admission(
        _own_context(host),
        _other_pr(["apps/sandbox-executor/src/sandbox_executor/new_mod.py"]),
        recording_git,
    )
    assert decision == AdmissionDecision(admitted=True)
    assert not any(call[:1] == ["show"] for call in calls)


@pytest.mark.parametrize(
    ("own_ratchet", "pr_diff", "expected_guarded"),
    [
        (
            RATCHET_TEST,
            ["apps/sandbox-executor/src/sandbox_executor/new_mod.py"],
            "apps/sandbox-executor/src/sandbox_executor/new_mod.py",
        ),
        (
            RATCHET_SCRIPT,
            "diff --git a/apps/sandbox-executor/src/sandbox_executor/old.py "
            "b/apps/sandbox-executor/src/sandbox_executor/renamed.py\n"
            "similarity index 100%\n"
            "rename from apps/sandbox-executor/src/sandbox_executor/old.py\n"
            "rename to apps/sandbox-executor/src/sandbox_executor/renamed.py\n",
            "apps/sandbox-executor/src/sandbox_executor/old.py",
        ),
        (
            RATCHET_TEST,
            ["scripts/helper.py"],
            "scripts/helper.py",
        ),
    ],
)
def test_own_ratchet_edit_refuses_concurrent_pr_under_scan_root(flow_repos, own_ratchet, pr_diff, expected_guarded):
    host = _setup_repo(
        flow_repos,
        [{"path": own_ratchet}],
        base_paths=[RATCHET_TEST, RATCHET_SCRIPT, "apps/sandbox-executor/src/sandbox_executor/old.py"],
        config_text=json.dumps(SAMPLE_CONFIG),
    )
    decision = check_admission(_own_context(host), _other_pr(pr_diff), no_worktrees)
    assert not decision.admitted
    files = decision.conflicts[0].files
    assert own_ratchet in files and expected_guarded in files


@pytest.mark.parametrize(
    "own_touch_set",
    [
        [{"path": "apps/sandbox-executor/src/sandbox_executor/brand_new.py"}],
        [{"path": "apps/sandbox-executor/src/sandbox_executor/existing.py"}],
        [{"path": "apps/sandbox-executor/src/sandbox_executor/new_pkg/"}],
        [{"path": "apps/"}],
    ],
)
def test_pr_ratchet_edit_refuses_own_touch_set_under_scan_root(flow_repos, own_touch_set):
    host = _setup_repo(
        flow_repos,
        own_touch_set,
        base_paths=[RATCHET_TEST, "apps/sandbox-executor/src/sandbox_executor/existing.py"],
        config_text=json.dumps(SAMPLE_CONFIG),
    )
    decision = check_admission(_own_context(host), _other_pr([RATCHET_TEST]), no_worktrees)
    assert not decision.admitted
    files = decision.conflicts[0].files
    assert RATCHET_TEST in files and own_touch_set[0]["path"] in files


def test_local_in_flight_flow_serializes_under_whole_tree_ratchet_conflict(flow_repos, tmp_path):
    host = _setup_repo(
        flow_repos,
        [{"path": RATCHET_TEST}],
        base_paths=[RATCHET_TEST, "apps/sandbox-executor/src/sandbox_executor/existing.py"],
        config_text=json.dumps(SAMPLE_CONFIG),
    )
    _second_worktree_flow(host, tmp_path, [{"path": "apps/sandbox-executor/src/sandbox_executor/split_part.py"}])
    decision = check_admission(_own_context(host), FakeGh([], {}))
    assert not decision.admitted
    assert decision.conflicts[0].files == (
        "apps/sandbox-executor/src/sandbox_executor/split_part.py",
        RATCHET_TEST,
    )


def test_older_blocked_waiter_defers_under_whole_tree_ratchet_conflict(flow_repos, tmp_path):
    host = _setup_repo(
        flow_repos,
        [{"path": "apps/sandbox-executor/src/sandbox_executor/split_part.py"}],
        base_paths=[RATCHET_TEST, "apps/sandbox-executor/src/sandbox_executor/existing.py"],
        config_text=json.dumps(SAMPLE_CONFIG),
    )
    older_waiter = {
        "state": "blocked",
        "blocked_since": "2026-11-20T01:00:00.000Z",
        "blocked_by": [{"kind": "pull_request", "number": 99, "branch": "I-99/_", "files": ["docs/other.md"]}],
    }
    _second_worktree_flow(host, tmp_path, [{"path": RATCHET_TEST}], admission_data=older_waiter)
    own_waiting = {
        "state": "blocked",
        "blocked_since": "2026-11-20T02:00:00.000Z",
        "blocked_by": [],
    }
    decision = check_admission(_own_context(host, admission=own_waiting), FakeGh([], {}))
    assert not decision.admitted
    assert decision.conflicts[0].files == (
        "apps/sandbox-executor/src/sandbox_executor/split_part.py",
        RATCHET_TEST,
    )


def test_a_low_risk_blocker_does_not_hide_a_strict_older_waiter(flow_repos, tmp_path):
    host = _setup_repo(
        flow_repos,
        [{"path": "apps/sandbox-executor/src/sandbox_executor/split_part.py"}, {"path": "docs/guide.md"}],
        base_paths=[RATCHET_TEST, "docs/guide.md", "apps/sandbox-executor/src/sandbox_executor/existing.py"],
        config_text=json.dumps(SAMPLE_CONFIG),
    )
    older_waiter = {
        "state": "blocked",
        "blocked_since": "2026-11-20T01:00:00.000Z",
        "blocked_by": [{"kind": "pull_request", "number": 99, "branch": "I-99/_", "files": ["docs/other.md"]}],
    }
    _second_worktree_flow(host, tmp_path, [{"path": RATCHET_TEST}], admission_data=older_waiter)
    own_waiting = {"state": "blocked", "blocked_since": "2026-11-20T02:00:00.000Z", "blocked_by": []}
    decision = check_admission(_own_context(host, admission=own_waiting), _other_pr(["docs/guide.md"]))
    assert not decision.admitted and decision.deferred_overlaps == ()
    assert [(c.label, c.overlap_class) for c in decision.conflicts] == [
        (f"pull request #7 (branch {OTHER_HEAD})", "low-risk"),
        (decision.conflicts[1].label, "strict"),
    ]
    assert decision.conflicts[1].label.startswith(f"an older waiting flow on branch {THIRD_PLAN}")


def test_a_markdown_file_guarded_by_a_ratchet_overlap_is_strict(flow_repos):
    notes = "apps/sandbox-executor/src/sandbox_executor/notes.md"
    host = _setup_repo(
        flow_repos,
        [{"path": RATCHET_TEST}],
        base_paths=[RATCHET_TEST, "apps/sandbox-executor/src/sandbox_executor/a.py"],
        config_text=json.dumps(SAMPLE_CONFIG),
    )
    decision = check_admission(_own_context(host), _other_pr([notes]), no_worktrees)
    assert not decision.admitted
    assert decision.conflicts[0].guarded_files == (notes,)
    assert decision.conflicts[0].overlap_class == "strict"
    assert format_refusal(decision).endswith(f" Overlap class: pull request #7 (branch {OTHER_HEAD}) is strict.")
    assert AdmissionConflict("a flow", (notes,), guarded_files=(notes,)).overlap_class == "strict"


def test_editing_whole_tree_ratchets_config_itself_triggers_conflict_both_directions(flow_repos):
    host = _setup_repo(
        flow_repos,
        [{"path": WHOLE_TREE_RATCHETS_CONFIG}],
        base_paths=["apps/sandbox-executor/src/sandbox_executor/mod.py"],
        config_text=json.dumps(SAMPLE_CONFIG),
    )
    forward = check_admission(
        _own_context(host),
        _other_pr(["apps/sandbox-executor/src/sandbox_executor/added.py"]),
        no_worktrees,
    )
    assert not forward.admitted
    assert forward.conflicts[0].files == (
        "apps/sandbox-executor/src/sandbox_executor/added.py",
        WHOLE_TREE_RATCHETS_CONFIG,
    )

    make_plan_branch(host, SECOND_OWN_PLAN, [{"path": "apps/sandbox-executor/src/sandbox_executor/added.py"}])
    reverse = check_admission(
        _own_context(host, SECOND_OWN_PLAN), _other_pr([WHOLE_TREE_RATCHETS_CONFIG]), no_worktrees
    )
    assert not reverse.admitted
    assert reverse.conflicts[0].files == (
        "apps/sandbox-executor/src/sandbox_executor/added.py",
        WHOLE_TREE_RATCHETS_CONFIG,
    )


def test_non_conflicting_ratchet_and_disjoint_scan_root_flows_are_admitted(flow_repos):
    host = _setup_repo(
        flow_repos,
        [{"path": RATCHET_TEST}],
        base_paths=[RATCHET_TEST, "docs/guide.md", "apps/sandbox-executor/src/sandbox_executor/a.py"],
        config_text=json.dumps(SAMPLE_CONFIG),
    )
    non_guarded = check_admission(_own_context(host), _other_pr(["docs/guide.md"]), no_worktrees)
    assert non_guarded == AdmissionDecision(admitted=True)

    make_plan_branch(host, SECOND_OWN_PLAN, [{"path": "apps/sandbox-executor/src/sandbox_executor/a.py"}])
    disjoint_guarded = check_admission(
        _own_context(host, SECOND_OWN_PLAN),
        _other_pr(["apps/sandbox-executor/src/sandbox_executor/b.py"]),
        no_worktrees,
    )
    assert disjoint_guarded == AdmissionDecision(admitted=True)


def test_worktree_fallback_loads_config_when_absent_from_base(flow_repos):
    host = _setup_repo(
        flow_repos,
        [{"path": RATCHET_TEST}],
        base_paths=[RATCHET_TEST, "apps/sandbox-executor/src/sandbox_executor/a.py"],
    )
    config_file = host / WHOLE_TREE_RATCHETS_CONFIG
    config_file.parent.mkdir(parents=True, exist_ok=True)
    config_file.write_text(json.dumps(SAMPLE_CONFIG), encoding="utf-8")
    decision = check_admission(
        _own_context(host),
        _other_pr(["apps/sandbox-executor/src/sandbox_executor/new_mod.py"]),
        no_worktrees,
    )
    assert not decision.admitted
    assert decision.conflicts[0].files == (
        "apps/sandbox-executor/src/sandbox_executor/new_mod.py",
        RATCHET_TEST,
    )


@pytest.mark.parametrize(
    "bad_content",
    [
        "{not valid json",
        "[]",
        json.dumps({"scan_roots": "apps/", "ratchet_paths": []}),
        json.dumps({"scan_roots": [""], "ratchet_paths": []}),
        json.dumps({"scan_roots": ["apps/"], "ratchet_paths": [123]}),
    ],
)
def test_malformed_or_invalid_config_fails_closed(flow_repos, bad_content):
    assert isinstance(parse_whole_tree_ratchets(bad_content), AdmissionUnavailable)
    host = _setup_repo(
        flow_repos,
        [{"path": "apps/sandbox-executor/src/sandbox_executor/a.py"}],
        base_paths=["apps/sandbox-executor/src/sandbox_executor/a.py"],
        config_text=bad_content,
    )
    decision = check_admission(_own_context(host), _other_pr(["docs/other.md"]), no_worktrees)
    assert not decision.admitted
    assert "whole-tree ratchets config could not be loaded" in str(decision.reason)


def test_load_whole_tree_ratchets_reads_base_ref_over_worktree_copy(flow_repos):
    host = _setup_repo(
        flow_repos,
        [{"path": RATCHET_TEST}],
        base_paths=[RATCHET_TEST],
        config_text=json.dumps(SAMPLE_CONFIG),
    )
    (host / WHOLE_TREE_RATCHETS_CONFIG).write_text("{broken worktree copy", encoding="utf-8")
    loaded = load_whole_tree_ratchets(str(host), "main", frozenset({WHOLE_TREE_RATCHETS_CONFIG, RATCHET_TEST}))
    assert isinstance(loaded, WholeTreeRatchets) and loaded.active
    assert [entry.path for entry in loaded.scan_roots] == SAMPLE_CONFIG["scan_roots"]


def test_touch_set_overlap_primitives_with_and_without_ratchets():
    ratchets = WholeTreeRatchets(
        ratchet_paths=(TouchSetEntry(RATCHET_TEST),),
        scan_roots=(TouchSetEntry("apps/sandbox-executor/src/"),),
    )
    own = TouchSet((TouchSetEntry(RATCHET_TEST),))
    other = TouchSet((TouchSetEntry("apps/sandbox-executor/src/sandbox_executor/new_mod.py"),))
    base_files = frozenset({RATCHET_TEST})

    assert declared_overlap(own, other, base_files) == []
    assert declared_overlap(own, other, base_files, ratchets) == [
        "apps/sandbox-executor/src/sandbox_executor/new_mod.py",
        RATCHET_TEST,
    ]
    assert changed_files_overlap(own, ["apps/sandbox-executor/src/sandbox_executor/new_mod.py"], base_files) == []
    assert changed_files_overlap(
        own, ["apps/sandbox-executor/src/sandbox_executor/new_mod.py"], base_files, ratchets
    ) == [
        "apps/sandbox-executor/src/sandbox_executor/new_mod.py",
        RATCHET_TEST,
    ]
    plain = TouchSetOnBase(own, base_files)
    guarded = TouchSetOnBase(own, base_files, ratchets)
    assert declared_overlap(plain.touch_set, other, plain.base_files, plain.ratchets) == []
    assert declared_overlap(guarded.touch_set, other, guarded.base_files, guarded.ratchets) == [
        "apps/sandbox-executor/src/sandbox_executor/new_mod.py",
        RATCHET_TEST,
    ]


def test_whole_tree_ratchet_overlap_parts_separate_ratchets_and_deduplicate_guarded():
    ratchets = WholeTreeRatchets(
        ratchet_paths=(TouchSetEntry(RATCHET_TEST),),
        scan_roots=(TouchSetEntry("apps/sandbox-executor/src/"), TouchSetEntry("apps/sandbox-executor/tests/")),
    )
    guarded = "apps/sandbox-executor/src/sandbox_executor/new_mod.py"
    base_files = frozenset({RATCHET_TEST, WHOLE_TREE_RATCHETS_CONFIG})

    own_ratchet = TouchSet((TouchSetEntry(RATCHET_TEST),))
    other_guarded = TouchSet((TouchSetEntry(guarded),))
    assert ratchets.declared_overlap_parts(own_ratchet, other_guarded, base_files) == ((RATCHET_TEST,), (guarded,))
    assert ratchets.changed_files_overlap_parts(own_ratchet, [guarded], base_files) == ((RATCHET_TEST,), (guarded,))

    own_guarded = TouchSet((TouchSetEntry(guarded),))
    other_ratchet = TouchSet((TouchSetEntry(RATCHET_TEST),))
    assert ratchets.declared_overlap_parts(own_guarded, other_ratchet, base_files) == ((RATCHET_TEST,), (guarded,))
    assert ratchets.changed_files_overlap_parts(own_guarded, [RATCHET_TEST], base_files) == (
        (RATCHET_TEST,),
        (guarded,),
    )

    assert ratchets.changed_files_overlap_parts(own_guarded, [WHOLE_TREE_RATCHETS_CONFIG], base_files) == (
        (WHOLE_TREE_RATCHETS_CONFIG,),
        (guarded,),
    )
    assert ratchets.changed_files_overlap_parts(own_ratchet, [RATCHET_TEST, guarded], base_files) == (
        (RATCHET_TEST,),
        (guarded,),
    )


def test_ratchet_only_refusal_message_labels_ratchet_and_guarded_in_both_directions(flow_repos):
    guarded = "apps/sandbox-executor/src/sandbox_executor/new_mod.py"
    host = _setup_repo(
        flow_repos,
        [{"path": RATCHET_TEST}],
        base_paths=[RATCHET_TEST, guarded],
        config_text=json.dumps(SAMPLE_CONFIG),
    )
    forward = check_admission(_own_context(host), _other_pr([guarded]), no_worktrees)
    assert not forward.admitted
    conflict = forward.conflicts[0]
    assert conflict.direct_files == ()
    assert conflict.ratchet_files == (RATCHET_TEST,)
    assert conflict.guarded_files == (guarded,)
    forward_message = format_refusal(forward)
    assert forward_message.startswith("Stage 3 refused: blocked by pull request #7")
    assert "the touch set overlaps" not in forward_message
    assert f"via whole-tree ratchet {RATCHET_TEST} (guarded: {guarded});" in forward_message

    g1 = "apps/sandbox-executor/src/sandbox_executor/alpha.py"
    g2 = "apps/sandbox-executor/src/sandbox_executor/beta.py"
    make_plan_branch(host, SECOND_OWN_PLAN, [{"path": g1}, {"path": g2}])
    reverse = check_admission(
        _own_context(host, SECOND_OWN_PLAN),
        _other_pr([WHOLE_TREE_RATCHETS_CONFIG]),
        no_worktrees,
    )
    assert not reverse.admitted
    reverse_conflict = reverse.conflicts[0]
    assert reverse_conflict.direct_files == ()
    assert reverse_conflict.ratchet_files == (WHOLE_TREE_RATCHETS_CONFIG,)
    assert reverse_conflict.guarded_files == (g1, g2)
    reverse_message = format_refusal(reverse)
    assert reverse_message.startswith("Stage 3 refused: blocked by pull request #7")
    assert "the touch set overlaps" not in reverse_message
    assert f"via whole-tree ratchet {WHOLE_TREE_RATCHETS_CONFIG} (guarded: {g1}, {g2});" in reverse_message


def test_ratchet_refusal_keeps_ratchet_visible_when_more_than_twenty_guarded_files(flow_repos):
    guarded = [f"apps/sandbox-executor/src/sandbox_executor/m{n:02d}.py" for n in range(23)]
    host = _setup_repo(
        flow_repos,
        [{"path": path} for path in guarded],
        base_paths=[RATCHET_TEST, *guarded],
        config_text=json.dumps(SAMPLE_CONFIG),
    )
    decision = check_admission(_own_context(host), _other_pr([RATCHET_TEST]), no_worktrees)
    assert not decision.admitted
    conflict = decision.conflicts[0]
    assert conflict.ratchet_files == (RATCHET_TEST,)
    assert conflict.guarded_files == tuple(guarded)
    message = format_refusal(decision)
    assert f"via whole-tree ratchet {RATCHET_TEST} (guarded: {', '.join(guarded[:20])} and 3 more);" in message
    assert guarded[20] not in message


def test_mixed_direct_and_ratchet_refusal_separates_direct_overlap_from_ratchet_clause(flow_repos):
    guarded = "apps/sandbox-executor/src/sandbox_executor/unrelated.py"
    host = _setup_repo(
        flow_repos,
        [{"path": "docs/guide.md"}, {"path": guarded}],
        base_paths=["docs/guide.md", RATCHET_TEST, guarded],
        config_text=json.dumps(SAMPLE_CONFIG),
    )
    decision = check_admission(_own_context(host), _other_pr(["docs/guide.md", RATCHET_TEST]), no_worktrees)
    assert not decision.admitted
    conflict = decision.conflicts[0]
    assert conflict.direct_files == ("docs/guide.md",)
    assert conflict.ratchet_files == (RATCHET_TEST,)
    assert conflict.guarded_files == (guarded,)
    assert conflict.files == (guarded, RATCHET_TEST, "docs/guide.md")
    message = format_refusal(decision)
    assert message.startswith("Stage 3 refused: the touch set overlaps pull request #7")
    assert f"on docs/guide.md and via whole-tree ratchet {RATCHET_TEST} (guarded: {guarded});" in message
    assert conflict.overlap_class == "strict"
    assert message.endswith(f" Overlap class: pull request #7 (branch {OTHER_HEAD}) is strict.")
