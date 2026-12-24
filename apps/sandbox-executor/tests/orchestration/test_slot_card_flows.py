from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest
from sandbox_executor.orchestration import slot_card_flows
from sandbox_executor.orchestration.flow_exit import slot_state_path
from sandbox_executor.orchestration.launch_ledger import FAILED_OUTCOME, LAUNCHED_OUTCOME, LaunchRecord
from sandbox_executor.orchestration.slot_card_flows import (
    CardFlowEvidence,
    CardFlowPlaces,
    candidate_slugs,
    card_flow_evidence,
    card_flow_slug,
    content_fingerprint,
    describe_evidence,
    discovered_hold,
    flow_branches,
    slot_of,
)
from sandbox_executor.orchestration.slot_resume_parking import HOLD_FINGERPRINT_FORM
from sandbox_executor.orchestration.slot_resume_records import RESUME_PARKED, ResumeRecord
from sandbox_executor.orchestration.static_launch_check import MAX_SLUG_LENGTH
from sandbox_executor.orchestration.work_queue import WorkEntry
from tests.process_helpers import checked_git

_CARD = "42"
_ENTRY = WorkEntry(_CARD, "launch_ready", ("pkg/a.py",))


_TRACKED = ResumeRecord("slot-1", ("pkg/a.py",), 0, "", RESUME_PARKED)


def _places(tmp_path: Path) -> CardFlowPlaces:
    flows = tmp_path / "flows"
    places = CardFlowPlaces(
        tmp_path / "launch-intents", flows, tmp_path / "worktree", lambda slug: slot_state_path(flows, slug)
    )
    for directory in (places.launch_intents_dir, places.flow_state_dir, places.repo_dir):
        directory.mkdir(parents=True, exist_ok=True)
    return places


def _repository_with(repo_dir: Path, *refs: str) -> None:
    checked_git(repo_dir, "init", "-q")
    checked_git(repo_dir, "commit", "-q", "--allow-empty", "-m", "base")
    for ref in refs:
        checked_git(repo_dir, "update-ref", ref, "HEAD")


def test_a_card_that_never_ran_has_no_flow_evidence(tmp_path: Path) -> None:
    places = _places(tmp_path)
    _repository_with(places.repo_dir, "refs/heads/I-1-other-card/_")
    evidence = card_flow_evidence(_CARD, places, [], "drafted-slug", _TRACKED)
    assert (evidence, evidence.found, evidence.resumable) == (CardFlowEvidence(), False, False)


def test_a_checkpoint_beside_the_launch_slug_state_file_is_found_and_resumable(tmp_path: Path) -> None:
    places = _places(tmp_path)
    for other_card_copy in ("slot-2-c142", "slot-3-c4"):
        (places.launch_intents_dir / f"{other_card_copy}.json").write_text("{}", encoding="utf-8")
    checkpoint = places.flow_state_dir / "checkpoint-slot-1-c42.json"
    checkpoint.write_text("{}", encoding="utf-8")
    (places.launch_intents_dir / "slot-1-c42.json").write_text("{}", encoding="utf-8")
    evidence = card_flow_evidence(
        _CARD, places, [LaunchRecord("slot-1", _CARD, "launch_ready", LAUNCHED_OUTCOME, 1.0).to_row()], None, None
    )
    assert (evidence.checkpoint, evidence.slot_id, evidence.resumable) == (checkpoint, "slot-1", True)
    assert describe_evidence(evidence) == f"existing flow: checkpoint {checkpoint}"


def test_a_sub_intent_checkpoint_recording_the_drafted_slug_is_found(tmp_path: Path) -> None:
    places = _places(tmp_path)
    checkpoint = places.flow_state_dir / "checkpoint-I-9-drafted-slug-P-1.json"
    checkpoint.write_text(json.dumps({"intent_slug": "drafted-slug"}), encoding="utf-8")
    evidence = card_flow_evidence(_CARD, places, [], "drafted-slug", None)
    assert (evidence.checkpoint, evidence.resumable) == (checkpoint, False)
    assert describe_evidence(evidence) == f"existing flow: checkpoint {checkpoint}; no slot recorded"


def test_a_local_and_a_remote_flow_branch_are_found_without_a_checkpoint(tmp_path: Path) -> None:
    places = _places(tmp_path)
    local, remote = "refs/heads/I-123-slot-1-c42/_", "refs/remotes/origin/I-124-drafted-slug/P-1/_"
    _repository_with(places.repo_dir, local, remote, "refs/heads/I-125-slot-1-c4/_", "refs/heads/I-126-x-c142/_")
    evidence = card_flow_evidence(_CARD, places, [], "drafted-slug", None)
    assert (evidence.branches, evidence.found, evidence.resumable) == ((local, remote), True, False)
    assert describe_evidence(evidence) == f"existing flow: branch {local}; branch {remote}; no checkpoint to resume"


def test_card_4_does_not_match_the_flow_branch_of_card_42(tmp_path: Path) -> None:
    places = _places(tmp_path)
    _repository_with(places.repo_dir, "refs/heads/I-123-slot-1-c42/_")
    assert flow_branches(places.repo_dir, ("slot-1-c4",), "4") == ((), "")


def test_a_state_file_counts_only_for_a_card_that_already_has_a_record(tmp_path: Path) -> None:
    places = _places(tmp_path)
    state_file = places.flow_state_dir / "state-slot-1-c42.json"
    state_file.write_text("{}", encoding="utf-8")
    rows = [LaunchRecord("slot-1", _CARD, "launch_ready", FAILED_OUTCOME, 1.0).to_row()]
    assert card_flow_evidence(_CARD, places, rows, None, None).found is False
    tracked = card_flow_evidence(_CARD, places, rows, None, _TRACKED)
    assert describe_evidence(tracked) == f"existing flow: state file {state_file}; no checkpoint to resume"


def test_a_directory_outside_any_repository_has_no_flow_branches(tmp_path: Path) -> None:
    assert flow_branches(tmp_path / "missing", ("slot-1-c42",), _CARD) == ((), "")
    assert flow_branches(_places(tmp_path).repo_dir, ("slot-1-c42",), _CARD) == ((), "")


@pytest.mark.parametrize(
    ("git_result", "cause"),
    [
        (subprocess.CompletedProcess([], 128, "", "fatal: bad object\nmore"), "fatal: bad object"),
        (subprocess.CompletedProcess([], 1, "", ""), "exit 1"),
        (TimeoutError("timed out"), "timed out"),
    ],
    ids=["failed", "silent", "timeout"],
)
def test_a_git_failure_inside_a_repository_reads_as_unreadable_evidence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, git_result: object, cause: str
) -> None:
    repo_dir = _places(tmp_path).repo_dir
    (repo_dir / ".git").mkdir()

    def failing_git(args: list[str], cwd: str | None = None, check: bool = True) -> object:
        if isinstance(git_result, Exception):
            raise git_result
        return git_result

    monkeypatch.setattr(slot_card_flows, "run_git", failing_git)
    assert flow_branches(repo_dir, ("slot-1-c42",), _CARD) == ((), f"git for-each-ref failed in {repo_dir}: {cause}")
    evidence = card_flow_evidence(_CARD, _places(tmp_path), [], None, None)
    assert (evidence.found, evidence.resumable) == (True, False)


def test_candidate_slugs_come_from_ledger_rows_launch_copies_and_the_drafted_slug() -> None:
    long_slot = "s" * MAX_SLUG_LENGTH
    launches = [("slot-1", _CARD), (long_slot, _CARD), ("slot-9", "draft:42"), ("x", "43")]
    rows = [LaunchRecord(slot, entry, "launch_ready", LAUNCHED_OUTCOME, 1.0).to_row() for slot, entry in launches]
    digest_slug = card_flow_slug(long_slot, _CARD)
    assert not digest_slug.endswith("-c42")
    assert candidate_slugs(_CARD, ["slot-2-c42", "slot-1-c42"], rows, "drafted-slug") == (
        digest_slug,
        "slot-1-c42",
        "slot-2-c42",
        "drafted-slug",
    )
    assert slot_of(_CARD, rows, ["slot-2-c42"]) == long_slot
    assert slot_of(_CARD, [], ["slot-2-c42"]) == "slot-2"
    assert slot_of(_CARD, [], []) == ""


def test_the_hold_fingerprint_follows_file_contents_and_not_their_modification_time(tmp_path: Path) -> None:
    intent, coverage = tmp_path / "intent.json", tmp_path / "coverage.json"
    intent.write_text("{}", encoding="utf-8")
    coverage.write_text("{}", encoding="utf-8")
    paths = (str(intent), str(coverage))
    first = content_fingerprint(_ENTRY, "body", paths)
    assert first.startswith(HOLD_FINGERPRINT_FORM)
    os.utime(intent, ns=(1, 1))
    assert content_fingerprint(_ENTRY, "body", paths) == first
    assert content_fingerprint(_ENTRY, "amended body", paths) != first
    coverage.write_text('{"covered": true}', encoding="utf-8")
    assert content_fingerprint(_ENTRY, "body", paths) != first
    coverage.unlink()
    assert content_fingerprint(_ENTRY, "body", paths) != first


def test_a_discovered_hold_keeps_the_resume_count_and_names_what_was_found(tmp_path: Path) -> None:
    checkpoint, copy = tmp_path / "checkpoint.json", tmp_path / "slot-1-c42.json"
    earlier = ResumeRecord("slot-1", ("pkg/a.py",), 2, "tests failed", "idle")
    resumable = CardFlowEvidence(checkpoint=checkpoint, launch_copy=copy, slot_id="slot-1")
    hold = discovered_hold(resumable, earlier, ("pkg/a.py",), "fingerprint")
    found = f"existing flow: checkpoint {checkpoint}"
    assert hold == ResumeRecord(
        "slot-1", ("pkg/a.py",), 2, "tests failed", RESUME_PARKED, found, str(checkpoint), "fingerprint", found
    )
    no_copy = discovered_hold(CardFlowEvidence(checkpoint=checkpoint, slot_id="slot-1"), None, (), "")
    assert (no_copy.checkpoint, no_copy.resumes) == ("", 0)
    assert no_copy.reason == f"existing flow: checkpoint {checkpoint}; no launch copy for slot slot-1"


_CARD_BODY = """Goal: keep parked cards parked.

## Acceptance criteria

- [ ] a parked card is never launched fresh
- [x] a release queues the resume

Blocked by #7

```text
- [ ] a box inside a code block is text
```
"""


@pytest.mark.parametrize(
    "edited_body",
    [
        _CARD_BODY.replace("- [ ] a parked", "- [x] a parked"),
        _CARD_BODY.replace("- [x] a release", "- [ ] a release"),
        _CARD_BODY.replace("- [x] a release", "- [X] a release"),
        _CARD_BODY + "\n## Pull request\n\n- #2100\n",
        _CARD_BODY.replace("Blocked by #7", "Blocked by #7\n\n"),
        _CARD_BODY.replace("## Acceptance", "## Pull requests\n\n- #2100\n- [x] merged\n\n## Acceptance"),
    ],
    ids=["ticked", "unticked", "capital-tick", "pull-request-section", "blank", "pull-requests-before-another-section"],
)
def test_an_edit_that_changes_no_launch_input_keeps_the_hold_fingerprint(edited_body: str) -> None:
    assert content_fingerprint(_ENTRY, edited_body, ()) == content_fingerprint(_ENTRY, _CARD_BODY, ())


@pytest.mark.parametrize(
    "edited_body",
    [
        _CARD_BODY.replace("Goal: keep parked cards parked.", "Goal: keep every card parked."),
        _CARD_BODY.replace("never launched fresh", "never launched twice"),
        _CARD_BODY.replace(
            "- [ ] a parked card is never launched fresh", "- [x] a parked card is never launched twice"
        ),
        _CARD_BODY.replace("Blocked by #7", "Blocked by #8"),
        _CARD_BODY.replace("- [ ] a box inside", "- [x] a box inside"),
        _CARD_BODY.replace("## Acceptance criteria", "## Pull request criteria").replace("## Pull", "### Pull"),
    ],
    ids=["goal", "criterion-text", "criterion-text-and-tick", "blocker", "code-block", "nested-pull-request-heading"],
)
def test_an_edit_to_a_launch_input_changes_the_hold_fingerprint(edited_body: str) -> None:
    assert content_fingerprint(_ENTRY, edited_body, ()) != content_fingerprint(_ENTRY, _CARD_BODY, ())


def test_a_redrafted_intent_or_coverage_file_changes_the_hold_fingerprint_whatever_the_body(tmp_path: Path) -> None:
    intent, coverage = tmp_path / "intent.json", tmp_path / "coverage.json"
    intent.write_text('{"acceptance_criteria": ["a", "b"]}', encoding="utf-8")
    coverage.write_text("{}", encoding="utf-8")
    paths = (str(intent), str(coverage))
    first = content_fingerprint(_ENTRY, _CARD_BODY, paths)
    ticked = _CARD_BODY.replace("- [ ] a parked", "- [x] a parked")
    assert content_fingerprint(_ENTRY, ticked, paths) == first
    intent.write_text('{"acceptance_criteria": ["b"]}', encoding="utf-8")
    assert content_fingerprint(_ENTRY, ticked, paths) != first


def test_an_unrelated_intent_branch_does_not_hold_the_card(tmp_path: Path) -> None:
    places = _places(tmp_path)
    unrelated = ("refs/heads/I-5-drafted-slug-two/_", "refs/heads/I-6-other-drafted-slug/_", "refs/heads/I-7-c42/_")
    _repository_with(places.repo_dir, *unrelated)
    assert flow_branches(places.repo_dir, ("drafted-slug", "slot-1-c42"), _CARD) == ((), "")
