from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path
from typing import Any, NamedTuple

import pytest
from sandbox_executor.acceptance_contract import ACCEPTANCE_RECORD_KEY, EVALUATED_UNMET_KEY, MET, UNMET
from sandbox_executor.flow.review import acceptance_check, acceptance_resume
from sandbox_executor.flow.review.acceptance_verdict import EMPTY_EVIDENCE_REASON, MISSING_EVIDENCE_REASON

from tests.cli.acceptance_record_support import with_review_record
from tests.cli.test_flow_open_for_person_cli import (
    CODE,
    EVERY_CRITERION_MET,
    WORK_ITEM,
    PersonReview,
    flow,
    person,
    review,
)
from tests.cli.test_flow_resumed_review_cli import ResumedReview
from tests.cli.test_flow_terminal_card_move import CALIBRATION_PATH, _make_context
from tests.cli.test_flow_terminal_record import HeadFakeGh, _gate
from tests.flow.helpers import _git

__all__ = ["flow", "person", "review"]

WORKFLOW = ".github/workflows/release.yml"
SCRIPT = "scripts/measure.sh"
ROOT_FILE = "greetings.toml"
TURNS = ".holon/observability/turns.jsonl"
SETTINGS = ".holon/settings.json"
UNCHANGED_FILES = (
    ROOT_FILE,
    WORKFLOW,
    SCRIPT,
    "src/jobs/__init__.py",
    "src/jobs/nightly.py",
    "src/jobs/nightly_test.py",
    "src/ledger/lock.py",
    "config/dev.json",
    "config/live.json",
)
IN_THE_DIFF = "The change to `src/app.py` prints the greeting"
AFTER_A_RELEASE = f"The greeting is printed after `{WORKFLOW}` ran"


class Judged(NamedTuple):
    criterion: str
    listed: tuple[str, ...] = ()
    evidence: tuple[str, ...] = ("src/app.py",)
    run_only: tuple[str, ...] = ()
    verdict: str = MET
    reason: str = "shown"

    def row(self) -> dict[str, Any]:
        return {
            "criterion": self.criterion,
            "verdict": self.verdict,
            "reason": self.reason,
            "evidence": list(self.evidence),
            "run_only_paths": list(self.run_only),
            "not_asked_names": list(self.listed),
        }


class NamedPathReview:
    def __init__(self, person: PersonReview, host: Path, tmp_path: Path) -> None:
        self.person, self.host, self.tmp_path = person, host, tmp_path
        self.rows: dict[str, dict[str, Any]] = {}

    def commit_unchanged_files_to_the_base(self) -> None:
        execution_branch = _git(self.host, "rev-parse", "--abbrev-ref", "HEAD")
        _git(self.host, "checkout", "-q", "main")
        for name in UNCHANGED_FILES:
            (self.host / name).parent.mkdir(parents=True, exist_ok=True)
            (self.host / name).write_text("", encoding="utf-8")
        _git(self.host, "add", *UNCHANGED_FILES)
        _git(self.host, "commit", "-q", "-m", "files the pull request leaves alone")
        _git(self.host, "checkout", "-q", execution_branch)
        _git(self.host, "merge", "-q", "--no-edit", "main")
        _git(self.host, "push", "-q", "origin", "--all")

    def judge(self, _context: Any, target: Any, criteria: Sequence[str], _base: str) -> dict[str, Any]:
        self.person.judged += 1
        return {"status": "ok", "head_sha": target.head_sha, "verdicts": [self.rows[text] for text in criteria]}

    def ask(self, *judged: Judged) -> None:
        self.rows = {answer.criterion: answer.row() for answer in judged}
        self.person.ask({answer.criterion: (answer.verdict, answer.reason) for answer in judged})

    def store_as_saved_before_the_list_existed(self, *, approved: bool) -> None:
        context = self.person._context
        review = context["stage_results"]["review"]
        for verdict in review["payload"]["consensus"][ACCEPTANCE_RECORD_KEY]["verdicts"]:
            del verdict["not_asked_names"]
        if not approved:
            review["status"] = "failed"
            review["payload"]["consensus"].update(approved=False, status="failed")
        self.person._save(context)

    def gate(self, monkeypatch: pytest.MonkeyPatch) -> tuple[dict[str, Any], HeadFakeGh]:
        record = self.person.record
        gh = HeadFakeGh(record["head_sha"], issue_body="".join(f"- [ ] {criterion}\n" for criterion in self.rows))
        changed = _git(self.host, "diff", "--name-only", f"main...{record['head_sha']}").splitlines()
        assert "src/app.py" in changed and not set(changed) & set(UNCHANGED_FILES)
        gh.changed_paths = [CALIBRATION_PATH, *changed]
        context = with_review_record(_make_context(self.tmp_path), record)
        exit_code, state = _gate(monkeypatch, self.host, gh, context)
        assert exit_code == 0
        return state["acceptance_verification"], gh


@pytest.fixture
def named(
    person: PersonReview, review: ResumedReview, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> NamedPathReview:
    gate_directory = tmp_path / "terminal-gate"
    gate_directory.mkdir()
    named = NamedPathReview(person, review.flow.host, gate_directory)
    named.commit_unchanged_files_to_the_base()
    for module in (acceptance_check, acceptance_resume):
        monkeypatch.setattr(module, "dispatch_acceptance_check", named.judge)
    return named


def assert_met_in_stage_4_and_at_the_gate(
    named: NamedPathReview, exit_code: int, criterion: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    person = named.person
    assert (exit_code, person.status, person.calibrated) == (0, "approved", [True])
    assert (person.agents.reviews, person.agents.handed, person.held()) == (1, [], [])
    assert person.record[EVALUATED_UNMET_KEY] == []
    assert len(person.lines(EVERY_CRITERION_MET)) == 1 and person.named_on_the_pull_request() == []
    verification, gh = named.gate(monkeypatch)
    assert verification["all_met"] is True
    assert f"- [x] {criterion}\n" in gh.issue_body


def assert_open_in_stage_4_and_at_the_gate(
    named: NamedPathReview, exit_code: int, criterion: str, name: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    person, reason = named.person, f"open for a person: {name}"
    assert (exit_code, person.status, person.calibrated[-1]) == (0, "approved", True)
    assert (person.agents.handed, person.held()) == ([], [])
    assert person.record[EVALUATED_UNMET_KEY] == [{"criterion": criterion, "reason": reason}]
    assert any(f"1 left open for a person: {criterion} ({reason})" in line for line in person.lines("left open"))
    comment = person.named_on_the_pull_request()[-1]
    assert f"- {criterion}: {reason}; to be confirmed by a person on #{WORK_ITEM}\n" in comment
    assert "Closes" not in comment
    verification, gh = named.gate(monkeypatch)
    assert [(box["met"], box["reason"]) for box in verification["boxes"] if box["text"] == criterion] == [
        (False, reason)
    ]
    assert f"- [ ] {criterion}\n" in gh.issue_body
    assert f"- {criterion}: {reason}; to be confirmed by a person on #1843\n" in gh.issue_body
    assert "Refs #1843" in gh.pr_body and "Closes" not in gh.pr_body


@pytest.mark.parametrize(
    "judged",
    [
        Judged(f"A push to main starts `{WORKFLOW}` and prints the greeting", (WORKFLOW,)),
        Judged(f"The greeting has the format that `{SCRIPT}` reads", (SCRIPT,)),
        Judged(f"The greeting is the one `{ROOT_FILE}` holds", (ROOT_FILE,)),
        Judged(f"Running `{SCRIPT}` shows the greeting", (SCRIPT,)),
        Judged(f"Running `{SCRIPT}` shows the greeting", (SCRIPT,), run_only=(SCRIPT,)),
        Judged("The greeting is the one `jobs/nightly.py` expects", ("jobs/nightly.py",)),
        Judged("The greeting is printed when `jobs.nightly` calls the handler", ("jobs.nightly",)),
        Judged("The greeting is the same for every `config/*.json` file", ("config/*.json",)),
        Judged("The greeting is the one every *_test.py file **must** expect", ("*_test.py",)),
        Judged("The greeting is the one every `*nightly.py` file expects", ("*nightly.py",)),
        Judged("The greeting is the one every `**_test.py` file expects", ("**_test.py",)),
    ],
    ids=[
        "trigger",
        "read-file",
        "root-file",
        "run-script",
        "run-only-script",
        "short-path",
        "dotted-module",
        "pattern",
        "unquoted-pattern",
        "quoted-pattern-that-ends-with-a-file-name",
        "quoted-pattern-with-two-asterisks",
    ],
)
def test_a_listed_name_of_a_tracked_file_leaves_the_criterion_met(
    named: NamedPathReview, monkeypatch: pytest.MonkeyPatch, judged: Judged
) -> None:
    named.ask(judged)

    exit_code = named.person.run()

    assert_met_in_stage_4_and_at_the_gate(named, exit_code, judged.criterion, monkeypatch)


@pytest.mark.parametrize("run_only", [(), (TURNS,)], ids=["named", "named-and-run-only"])
def test_a_listed_file_the_repository_ignores_leaves_the_criterion_met(
    named: NamedPathReview, monkeypatch: pytest.MonkeyPatch, run_only: tuple[str, ...]
) -> None:
    judged = Judged(f"Each turn of the greeting adds a row to `{TURNS}`", (TURNS,), run_only=run_only)
    named.ask(judged)

    exit_code = named.person.run()

    assert_met_in_stage_4_and_at_the_gate(named, exit_code, judged.criterion, monkeypatch)


@pytest.mark.parametrize(
    ("judged", "name"),
    [
        (Judged("The greeting is printed by get-greeting.sh too", ("get-greeting.sh",)), "get-greeting.sh"),
        (Judged("The greeting is sent to `10.0.0.0/8` alone", ("10.0.0.0/8",)), "10.0.0.0/8"),
        (Judged(f"`{SCRIPT}` prints the greeting"), SCRIPT),
        (Judged("The new `src/parser.py` reads the greeting", ("src/parser.py",)), "src/parser.py"),
        (
            Judged("Running `measure.sh` shows the greeting", ("measure.sh",), run_only=("measure.sh",)),
            "measure.sh",
        ),
        (Judged(f"Each turn of the greeting adds a row to `{TURNS}`"), TURNS),
        (Judged(f"A new file {SETTINGS} is added"), SETTINGS),
        (Judged("A new script `nightly.py` in the root folder prints the greeting", ("nightly.py",)), "nightly.py"),
        (Judged("**nightly.py is added in the root folder**", ("**nightly.py",)), "**nightly.py"),
        (Judged("*nightly.py is added in the root folder*", ("*nightly.py",)), "*nightly.py"),
        (Judged("**`nightly.py is added in the root folder**", ("**nightly.py",)), "**nightly.py"),
        (Judged("A new file `ledger.lock` is added", ("ledger.lock",)), "ledger.lock"),
    ],
    ids=[
        "installer-script",
        "address-range",
        "file-to-change-not-listed",
        "file-to-add-missing-at-the-head",
        "run-only-bare-name-of-a-file-in-a-folder",
        "ignored-file-not-listed",
        "ignored-file-to-add-not-listed",
        "root-file-to-add-with-the-name-of-a-file-in-a-folder",
        "root-file-to-add-that-opens-a-bold-text",
        "root-file-to-add-that-opens-an-italic-text",
        "root-file-to-add-after-a-backtick-without-a-partner",
        "root-file-to-add-spelled-like-a-module",
    ],
)
def test_a_name_nothing_settles_is_left_open_for_a_person_on_every_run(
    named: NamedPathReview, monkeypatch: pytest.MonkeyPatch, judged: Judged, name: str
) -> None:
    named.ask(Judged(CODE), judged)

    first = named.person.run()

    assert named.person.agents.reviews == 1
    assert_open_in_stage_4_and_at_the_gate(named, first, judged.criterion, name, monkeypatch)

    rerun = named.person.run()

    assert (named.person.agents.reviews, named.person.judged, named.person.calibrated) == (0, 1, [True, True])
    assert len(named.person.named_on_the_pull_request()) == 1
    assert_open_in_stage_4_and_at_the_gate(named, rerun, judged.criterion, name, monkeypatch)


@pytest.mark.parametrize(
    ("judged", "reason"),
    [
        (
            Judged(f"`{SCRIPT}` prints the greeting", (SCRIPT,), (), verdict=UNMET, reason="the script is unchanged"),
            "the script is unchanged",
        ),
        (Judged(AFTER_A_RELEASE, (WORKFLOW,), ()), EMPTY_EVIDENCE_REASON),
        (Judged(AFTER_A_RELEASE, (WORKFLOW,), ("src/absent.py",)), f"{MISSING_EVIDENCE_REASON}: src/absent.py"),
    ],
    ids=["judge-says-unmet", "no-evidence", "evidence-that-does-not-exist"],
)
def test_a_listed_name_never_keeps_an_unmet_or_unproven_criterion_from_the_resolver(
    named: NamedPathReview, judged: Judged, reason: str
) -> None:
    named.ask(judged)
    person = named.person

    exit_code = person.run(1)

    assert (exit_code, person.status, person.calibrated) == (1, "failed", [])
    assert person.agents.handed == [[f"Acceptance criterion unmet: {judged.criterion}"]]
    (hold,) = person.held()
    assert [line for line in hold.splitlines() if line.startswith("  - ")] == [f"  - {judged.criterion}: {reason}"]
    assert person.named_on_the_pull_request() == []


def test_a_record_saved_before_the_list_existed_leaves_the_unproven_name_open_when_stage_4_reads_it(
    named: NamedPathReview, monkeypatch: pytest.MonkeyPatch
) -> None:
    named.ask(Judged(IN_THE_DIFF), Judged(AFTER_A_RELEASE, (WORKFLOW,)))
    assert named.person.run() == 0
    named.store_as_saved_before_the_list_existed(approved=False)

    exit_code = named.person.run()

    assert (named.person.agents.reviews, named.person.judged) == (0, 1)
    assert all("not_asked_names" not in verdict for verdict in named.person.record["verdicts"])
    assert_open_in_stage_4_and_at_the_gate(named, exit_code, AFTER_A_RELEASE, WORKFLOW, monkeypatch)


def test_an_approved_record_saved_before_the_list_existed_ticks_only_the_name_in_the_diff(
    named: NamedPathReview, monkeypatch: pytest.MonkeyPatch
) -> None:
    person = named.person
    named.ask(Judged(IN_THE_DIFF), Judged(AFTER_A_RELEASE, (WORKFLOW,)))
    assert person.run() == 0
    named.store_as_saved_before_the_list_existed(approved=True)

    exit_code = person.run()

    assert (exit_code, person.status, person.agents.reviews, person.judged) == (0, "approved", 0, 1)
    assert person.agents.handed == []
    verification, gh = named.gate(monkeypatch)
    assert [box["met"] for box in verification["boxes"]] == [True, False]
    assert verification["boxes"][1]["reason"] == f"open for a person: {WORKFLOW}"
    assert f"- [x] {IN_THE_DIFF}\n- [ ] {AFTER_A_RELEASE}\n" in gh.issue_body


@pytest.mark.parametrize(
    ("judged", "name"),
    [
        (Judged(f"Add `{SETTINGS}`", (SETTINGS,)), SETTINGS),
        (Judged(f"A new file {SETTINGS} is added", (SETTINGS,)), SETTINGS),
        (Judged("Add `jobs/nightly.py` in the root folder", ("jobs/nightly.py",)), "jobs/nightly.py"),
        (Judged("Add a new module `jobs.nightly`", ("jobs.nightly",)), "jobs.nightly"),
        (Judged("Add `config/*.json` files", ("config/*.json",)), "config/*.json"),
        (Judged("Add `*_test.py` files in the root folder", ("*_test.py",)), "*_test.py"),
        (Judged(f"Update `{SCRIPT}`", (SCRIPT,)), SCRIPT),
        (Judged(f"`{ROOT_FILE}` is updated", (ROOT_FILE,)), ROOT_FILE),
        (Judged("The greeting is sent to 10.0.0.0/8 alone", ("10.0.0.0/8",)), "10.0.0.0/8"),
        (Judged("The greeting is sent to 10.0.0.0/8 alone"), "10.0.0.0/8"),
        (Judged("The greeting is sent to 10.0.0.0/8, not elsewhere", ("10.0.0.0/8",)), "10.0.0.0/8"),
        (Judged("The greeting is sent to 10.0.0.0/8. Nothing else receives it", ("10.0.0.0/8",)), "10.0.0.0/8"),
        (Judged("The greeting is sent to (10.0.0.0/8) alone", ("10.0.0.0/8",)), "10.0.0.0/8"),
        (Judged("The greeting is sent to [10.0.0.0/8] alone", ("10.0.0.0/8",)), "10.0.0.0/8"),
    ],
    ids=[
        "ignored-file-imperative",
        "ignored-file-new-passive",
        "root-file-asked",
        "root-module-asked",
        "root-pattern-asked",
        "root-glob-asked",
        "tracked-file-imperative",
        "tracked-file-passive",
        "unquoted-cidr-listed",
        "unquoted-cidr-unlisted",
        "unquoted-cidr-comma",
        "unquoted-cidr-full-stop",
        "unquoted-cidr-parentheses",
        "unquoted-cidr-square-brackets",
    ],
)
def test_a_listed_asked_name_or_unquoted_cidr_stays_open_on_every_run(
    named: NamedPathReview, monkeypatch: pytest.MonkeyPatch, judged: Judged, name: str
) -> None:
    named.ask(Judged(CODE), judged)

    first = named.person.run()

    assert named.person.agents.reviews == 1
    assert_open_in_stage_4_and_at_the_gate(named, first, judged.criterion, name, monkeypatch)

    rerun = named.person.run()

    assert (named.person.agents.reviews, named.person.judged, named.person.calibrated) == (0, 1, [True, True])
    assert_open_in_stage_4_and_at_the_gate(named, rerun, judged.criterion, name, monkeypatch)


@pytest.mark.parametrize(
    "judged",
    [
        Judged(f"Each turn of the greeting adds a row to `{TURNS}`", (TURNS,)),
        Judged("The greeting is the one `jobs/nightly.py` expects", ("jobs/nightly.py",)),
        Judged("The greeting is printed when `jobs.nightly` calls the handler", ("jobs.nightly",)),
        Judged("The greeting is the same for every `config/*.json` file", ("config/*.json",)),
        Judged(f"A push to main starts `{WORKFLOW}` and prints the greeting", (WORKFLOW,)),
        Judged(f"When `{SCRIPT}` is changed, the greeting refreshes", (SCRIPT,)),
        Judged("Update `src/app.py` to print the greeting", ("src/app.py",)),
        Judged("See https://example.com/10.0.0.0/8 for the greeting format"),
        Judged("The greeting was updated on 2026/01/02"),
        Judged("At least 3/4 of greetings succeed"),
        Judged("Requires greeting format 1.2.3"),
        Judged("The greeting connects to 10.0.0.1 alone"),
        Judged("The greeting supports read/write mode"),
    ],
    ids=[
        "ignored-turn-log-mentioned",
        "short-path-mentioned",
        "dotted-module-mentioned",
        "pattern-mentioned",
        "tracked-file-trigger",
        "tracked-file-condition-clause",
        "asked-file-changed-in-diff",
        "web-address-not-cidr",
        "date-not-cidr",
        "fraction-not-cidr",
        "version-not-cidr",
        "bare-ipv4-not-cidr",
        "slash-words-not-cidr",
    ],
)
def test_a_mentioned_changed_or_non_cidr_criterion_stays_met_on_every_run(
    named: NamedPathReview, monkeypatch: pytest.MonkeyPatch, judged: Judged
) -> None:
    named.ask(judged)

    first = named.person.run()

    assert_met_in_stage_4_and_at_the_gate(named, first, judged.criterion, monkeypatch)

    rerun = named.person.run()

    assert (rerun, named.person.status, named.person.agents.reviews, named.person.judged) == (0, "approved", 0, 1)
    assert named.person.calibrated == [True, True]
    verification, gh = named.gate(monkeypatch)
    assert verification["all_met"] is True
    assert f"- [x] {judged.criterion}\n" in gh.issue_body
