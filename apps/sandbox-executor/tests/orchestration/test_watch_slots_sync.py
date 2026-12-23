from __future__ import annotations

import argparse
import subprocess
from collections.abc import Sequence

import pytest
from sandbox_executor.orchestration.github_budget import DEFAULT_RESERVE_CALLS, GitHubRequestBudget
from sandbox_executor.orchestration.watch_slots_sync import (
    BOARD_SYNC_SKIPPED,
    DEFAULT_POLL_SECONDS,
    MINIMUM_POLL_SECONDS,
    BoardListingCache,
    poll_seconds,
)

LISTING = ["project", "item-list", "2", "--owner", "owner", "--format", "json", "--limit", "200"]
WIDER_LISTING = [*LISTING[:-1], "450"]
CARD_MOVE = ["api", "graphql", "-f", "query=mutation"]
MAX_AGE_SECONDS = 60.0


class RecordingGh:
    def __init__(self) -> None:
        self.calls: list[list[str]] = []
        self.returncode = 0

    def __call__(self, args: Sequence[str]) -> subprocess.CompletedProcess[str]:
        self.calls.append(list(args))
        return subprocess.CompletedProcess(list(args), self.returncode, stdout=f"listing {len(self.calls)}", stderr="")

    def listings(self) -> list[list[str]]:
        return [call for call in self.calls if call[:2] == ["project", "item-list"]]


class Quota:
    def __init__(self) -> None:
        self.remaining = 5_000
        self.readings = 0

    def read(self) -> int:
        self.readings += 1
        return self.remaining


class CacheRig:
    def __init__(self) -> None:
        self.gh = RecordingGh()
        self.quota = Quota()
        self.now = 1_000.0
        budget = GitHubRequestBudget(read_json=lambda key: None, remaining_calls=self.quota.read)
        self.cache = BoardListingCache(self.gh, budget, MAX_AGE_SECONDS, lambda: self.now)


@pytest.mark.parametrize("text", ["59.9", "0", "-60", "nan", "inf", "-inf", "soon", ""])
def test_the_poll_parser_refuses_a_value_that_is_not_a_finite_number_of_at_least_the_minimum(text: str) -> None:
    with pytest.raises(argparse.ArgumentTypeError) as refused:
        poll_seconds(text)
    assert f"at least {MINIMUM_POLL_SECONDS}" in str(refused.value)


@pytest.mark.parametrize(("text", "seconds"), [("60", 60.0), ("60.0", 60.0), ("120.5", 120.5)])
def test_the_poll_parser_accepts_the_minimum_and_larger_values(text: str, seconds: float) -> None:
    assert poll_seconds(text) == seconds


def test_the_default_poll_interval_is_the_sixty_second_minimum() -> None:
    assert (DEFAULT_POLL_SECONDS, MINIMUM_POLL_SECONDS) == (60.0, 60.0)


def test_a_second_read_inside_the_interval_makes_no_gh_call() -> None:
    rig = CacheRig()
    first = rig.cache.run(LISTING)
    rig.now += MAX_AGE_SECONDS - 0.1
    second = rig.cache.run(LISTING)
    assert rig.gh.calls == [LISTING]
    assert second is first
    assert first.stdout == "listing 1"


def test_a_read_at_exactly_the_maximum_age_lists_the_board_again() -> None:
    rig = CacheRig()
    rig.cache.run(LISTING)
    rig.now += MAX_AGE_SECONDS
    assert rig.cache.run(LISTING).stdout == "listing 2"
    assert rig.gh.calls == [LISTING, LISTING]


def test_invalidate_forces_the_next_read_to_list_the_board() -> None:
    rig = CacheRig()
    rig.cache.run(LISTING)
    rig.cache.invalidate()
    assert rig.cache.run(LISTING).stdout == "listing 2"
    assert rig.cache.run(LISTING).stdout == "listing 2"
    assert rig.gh.calls == [LISTING, LISTING]


def test_a_failed_read_is_returned_but_never_stored() -> None:
    rig = CacheRig()
    rig.gh.returncode = 1
    failed = rig.cache.run(LISTING)
    assert failed.returncode == 1
    rig.gh.returncode = 0
    assert rig.cache.run(LISTING).stdout == "listing 2"
    assert rig.gh.calls == [LISTING, LISTING]


def test_a_failed_read_does_not_replace_the_last_good_listing() -> None:
    rig = CacheRig()
    rig.cache.run(LISTING)
    rig.cache.invalidate()
    rig.gh.returncode = 1
    assert rig.cache.run(LISTING).returncode == 1
    rig.cache.note_slot_free(False)
    assert rig.cache.run(LISTING).stdout == "listing 1"


def test_listings_with_different_arguments_are_stored_separately() -> None:
    rig = CacheRig()
    assert rig.cache.run(LISTING).stdout == "listing 1"
    assert rig.cache.run(WIDER_LISTING).stdout == "listing 2"
    assert rig.cache.run(LISTING).stdout == "listing 1"
    assert rig.cache.run(WIDER_LISTING).stdout == "listing 2"
    assert rig.gh.calls == [LISTING, WIDER_LISTING]


def test_a_command_that_is_not_the_board_listing_always_passes_through() -> None:
    rig = CacheRig()
    rig.cache.note_slot_free(False)
    rig.quota.remaining = 0
    assert rig.cache.run(CARD_MOVE).stdout == "listing 1"
    assert rig.cache.run(CARD_MOVE).stdout == "listing 2"
    assert rig.cache.run(["project"]).stdout == "listing 3"
    assert rig.gh.calls == [CARD_MOVE, CARD_MOVE, ["project"]]
    assert rig.quota.readings == 0


def test_no_board_sync_happens_while_no_slot_is_free() -> None:
    rig = CacheRig()
    rig.cache.note_slot_free(False)
    skipped = rig.cache.run(LISTING)
    assert rig.gh.calls == []
    assert (skipped.returncode != 0, skipped.stdout, skipped.stderr) == (True, "", BOARD_SYNC_SKIPPED)
    assert rig.quota.readings == 0


def test_a_full_slot_skip_serves_the_last_good_listing_whatever_its_age() -> None:
    rig = CacheRig()
    first = rig.cache.run(LISTING)
    rig.cache.note_slot_free(False)
    rig.now += 10 * MAX_AGE_SECONDS
    assert rig.cache.run(LISTING) is first
    assert rig.gh.calls == [LISTING]
    assert rig.quota.readings == 1


@pytest.mark.parametrize("remaining", [0, 1, DEFAULT_RESERVE_CALLS - 1])
def test_no_board_sync_happens_while_the_budget_is_low_or_exhausted(remaining: int) -> None:
    rig = CacheRig()
    rig.quota.remaining = remaining
    skipped = rig.cache.run(LISTING)
    assert rig.gh.calls == []
    assert (skipped.returncode != 0, skipped.stdout, skipped.stderr) == (True, "", BOARD_SYNC_SKIPPED)


@pytest.mark.parametrize("remaining", [0, 1, DEFAULT_RESERVE_CALLS - 1])
def test_a_low_budget_skip_serves_the_last_good_listing(remaining: int) -> None:
    rig = CacheRig()
    first = rig.cache.run(LISTING)
    rig.cache.invalidate()
    rig.quota.remaining = remaining
    assert rig.cache.run(LISTING) is first
    assert rig.gh.calls == [LISTING]


def test_a_budget_at_the_reserve_threshold_still_syncs() -> None:
    rig = CacheRig()
    rig.quota.remaining = DEFAULT_RESERVE_CALLS
    assert rig.cache.run(LISTING).returncode == 0
    assert rig.gh.calls == [LISTING]


def test_a_recovered_budget_syncs_again() -> None:
    rig = CacheRig()
    rig.quota.remaining = 0
    assert rig.cache.run(LISTING).returncode != 0
    rig.quota.remaining = 5_000
    assert rig.cache.run(LISTING).stdout == "listing 1"


def test_the_budget_is_refreshed_once_per_sync_and_never_for_a_fresh_listing() -> None:
    rig = CacheRig()
    rig.cache.run(LISTING)
    assert rig.quota.readings == 1
    rig.cache.run(LISTING)
    rig.cache.run(LISTING)
    assert rig.quota.readings == 1
    rig.cache.invalidate()
    rig.cache.run(LISTING)
    assert rig.quota.readings == 2


def test_a_slot_that_frees_after_a_full_slot_skip_lists_the_board_afresh() -> None:
    rig = CacheRig()
    rig.cache.run(LISTING)
    rig.cache.note_slot_free(False)
    rig.cache.invalidate()
    assert rig.cache.run(LISTING).stdout == "listing 1"
    rig.cache.note_slot_free(True)
    assert rig.cache.run(LISTING).stdout == "listing 2"
    assert rig.gh.calls == [LISTING, LISTING]


def test_a_listing_still_fresh_through_a_full_slot_period_is_not_served_to_the_freed_slot() -> None:
    rig = CacheRig()
    rig.cache.run(LISTING)
    rig.cache.note_slot_free(False)
    assert rig.cache.run(LISTING).stdout == "listing 1"
    rig.cache.note_slot_free(True)
    assert rig.cache.run(LISTING).stdout == "listing 2"


def test_a_slot_that_frees_while_the_budget_is_low_gets_no_listing_instead_of_the_old_one() -> None:
    rig = CacheRig()
    rig.cache.run(LISTING)
    rig.cache.note_slot_free(False)
    rig.cache.run(LISTING)
    rig.cache.note_slot_free(True)
    rig.quota.remaining = DEFAULT_RESERVE_CALLS - 1
    skipped = rig.cache.run(LISTING)
    assert (skipped.returncode != 0, skipped.stdout) == (True, "")
    assert rig.gh.calls == [LISTING]


def test_a_slot_that_stays_free_keeps_its_listing() -> None:
    rig = CacheRig()
    rig.cache.run(LISTING)
    rig.cache.note_slot_free(True)
    rig.cache.run(LISTING)
    assert rig.gh.calls == [LISTING]


def test_the_invalidating_runner_invalidates_and_then_forwards_the_command() -> None:
    rig = CacheRig()
    mover_gh = RecordingGh()
    rig.cache.run(LISTING)
    moved = rig.cache.invalidating(mover_gh)(CARD_MOVE)
    assert (moved.args, moved.stdout) == (CARD_MOVE, "listing 1")
    assert mover_gh.calls == [CARD_MOVE]
    assert rig.cache.run(LISTING).stdout == "listing 2"
