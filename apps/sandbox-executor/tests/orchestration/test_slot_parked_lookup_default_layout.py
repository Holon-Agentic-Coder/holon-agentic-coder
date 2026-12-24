from __future__ import annotations

import argparse
import functools
from pathlib import Path

import pytest
from sandbox_executor.cli.commands.watch_slots_cards import flow_state_dir, launched_state_path
from sandbox_executor.git_flow_worktrees import derive_worktree_layout
from sandbox_executor.orchestration.flow_exit import slot_state_path
from sandbox_executor.orchestration.slot_card_launcher import FlowTarget
from sandbox_executor.ref_names import MAX_SLUG_LENGTH, root_intent_slug
from tests.worktree_repo_templates import build_checkout_behind_origin, copy_of

_AWKWARD_SLUGS = ("plain-slug", "two  spaces", "dot.ted.slug", "under_score--x")


@pytest.fixture
def checkout(tmp_path: Path, tmp_path_factory: pytest.TempPathFactory) -> Path:
    root = copy_of(tmp_path_factory, tmp_path / "git", "default-branch-checkout", build_checkout_behind_origin)
    return (root / "checkout").resolve()


def _default_layout_target(checkout: Path) -> FlowTarget:
    args = argparse.Namespace(target_worktree=str(checkout), flow_state_dir=None)
    return FlowTarget(checkout, flow_state_dir(args), functools.partial(launched_state_path, args))


@pytest.mark.parametrize("slug", _AWKWARD_SLUGS)
def test_a_default_layout_launch_writes_its_state_in_the_sibling_flow_worktree_named_from_the_raw_slug(
    checkout: Path, slug: str
) -> None:
    target = _default_layout_target(checkout)
    flow_worktree, _ = derive_worktree_layout(str(checkout), slug)
    state_path = target.state_path_of({"slug": slug, "target_branch": "main"})
    assert state_path == slot_state_path(Path(flow_worktree) / ".holon" / "flow", slug)
    assert state_path.parent != target.flow_state_dir


@pytest.mark.parametrize(
    ("slug", "branch_segment"),
    [("plain-slug", "plain-slug"), ("two  spaces", "two-spaces"), ("dot.ted.slug", "dot-ted-slug")],
)
def test_the_intent_branch_collapses_separators_and_turns_underscores_into_dashes_unlike_the_state_file(
    slug: str, branch_segment: str
) -> None:
    assert root_intent_slug({"slug": slug}, slug) == branch_segment
    assert root_intent_slug({"slug": "under_score--x"}, "") == "under-score-x"
    assert slot_state_path(Path("flows"), "under_score--x").name == "state-under_score--x.json"


def test_the_intent_branch_keeps_a_supplied_slug_of_the_longest_accepted_length_whole() -> None:
    longest = "s" * MAX_SLUG_LENGTH
    assert root_intent_slug({"slug": longest}, longest) == longest
