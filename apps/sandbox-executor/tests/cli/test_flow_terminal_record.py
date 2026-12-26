from __future__ import annotations

import json
import subprocess
from dataclasses import replace
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from sandbox_executor.acceptance_contract import (
    MET,
    NOT_SHOWN_BY_DIFF,
    UNMET,
    CriterionVerdict,
    acceptance_record,
    normalised_criterion,
    split_slice_annotation,
)
from sandbox_executor.cli.commands import _flow_terminal as terminal_mod
from sandbox_executor.cli.commands._flow_terminal import apply_terminal_gate
from sandbox_executor.cli.commands._flow_terminal_acceptance import verify_and_sync_acceptance
from sandbox_executor.cli.commands._flow_terminal_attestation import resolution_marker
from sandbox_executor.cli.commands._flow_terminal_evidence import (
    CI_NOT_GREEN_REASON,
    RECORDED_MET_REASON,
    PullRequestEvidence,
    criterion_verdict,
)
from sandbox_executor.cli.commands._flow_terminal_gate import TerminalVerdict
from sandbox_executor.cli.commands._flow_terminal_record import (
    NO_RECORD_REASON,
    exists_at_head,
    file_exists_at_head,
    slice_card_delivers,
)
from sandbox_executor.flow.context import FlowStage, StageResult, StageStatus
from sandbox_executor.flow.criterion_evidence import (
    UNTICKED_WITHOUT_NEW_EVIDENCE_REASON,
    AskedIssueState,
    HeadEvalContext,
)
from sandbox_executor.flow.github.adapter import GitHubAdapter
from sandbox_executor.flow.limit_wait import BEYOND_WINDOW, LIMIT_WAIT_KEY
from sandbox_executor.flow.review.acceptance_check import evaluate_record_at_head
from sandbox_executor.flow.review.acceptance_verdict import EMPTY_EVIDENCE_REASON, MISSING_EVIDENCE_REASON

from tests.cli.acceptance_record_support import JudgedCriteria, judged, with_review_record
from tests.cli.test_flow_terminal_card_move import CALIBRATION_PATH, CardMoveFakeGh, _make_context
from tests.repo_templates import shared_template

FEATURE = "Update `src/feature.py`"
CHECK_SCRIPT = "scripts/check.sh"
RUN_THE_CHECK = f"Run `{CHECK_SCRIPT}` before the release"
EVERY_CRITERION_MET = JudgedCriteria()
GREEN_CI = {"failed": 0, "pending": 0, "total": 1}
SECTION_OF_AN_EARLIER_RUN = (
    "## Pull request\n\nhttps://github.com/holon-org/holon-repo/pull/42 at head `0ld0000`\n\n"
    "All 1 acceptance criteria met\n\n<!-- holon-pull-request-section:end -->\n\n"
)


def _git(repo: Path, *args: str) -> str:
    identity = ["-c", "user.name=Holon Test", "-c", "user.email=holon@example.invalid", "-c", "commit.gpgsign=false"]
    completed = subprocess.run(["git", *identity, *args], cwd=repo, check=True, capture_output=True, text=True)
    return completed.stdout.strip()


def _commit(repo: Path, files: dict[str, str], message: str) -> str:
    for name, content in files.items():
        (repo / name).parent.mkdir(parents=True, exist_ok=True)
        (repo / name).write_text(content, encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", message)
    return _git(repo, "rev-parse", "HEAD")


def _build_repository(repo: Path) -> dict[str, str]:
    _git(repo, "init", "-q", "-b", "main")
    base = _commit(
        repo,
        {
            "src/feature.py": "x = 1\n",
            "tests/test_feature.py": "def test_handler():\n    assert True\n",
            CHECK_SCRIPT: "exit 0\n",
        },
        "base",
    )
    ledger = _commit(repo, {"holon-knowledge/ledger/row.jsonl": "{}\n"}, "ledger")
    _git(repo, "checkout", "-q", base)
    code = _commit(repo, {"src/later.py": "y = 2\n"}, "code")
    return {"base": base, "ledger": ledger, "code": code}


@pytest.fixture
def repository(tmp_path_factory: pytest.TempPathFactory) -> tuple[Path, dict[str, str]]:
    root, commits = shared_template(tmp_path_factory, "terminal-record-repository", _build_repository)
    return root, commits


class HeadFakeGh(CardMoveFakeGh):
    def __init__(self, head_sha: str, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.head_sha = head_sha
        self.changed_paths = [CALIBRATION_PATH, "src/feature.py"]

    def __call__(self, cmd: list[str], **kwargs: Any) -> SimpleNamespace:
        if cmd[1:3] == ["pr", "diff"]:
            self.calls.append(list(cmd))
            return SimpleNamespace(returncode=0, stdout="\n".join(self.changed_paths) + "\n", stderr="")
        answer = super().__call__(cmd, **kwargs)
        if cmd[1:3] == ["pr", "view"]:
            answer.stdout = answer.stdout.replace('"abc1234"', f'"{self.head_sha}"')
        return answer


def _gate(
    monkeypatch: pytest.MonkeyPatch, repo: Path, gh: HeadFakeGh, context: Any, pipeline_exit: int = 0
) -> tuple[int, dict[str, Any]]:
    adapter = GitHubAdapter(repo_dir=str(repo), run=gh, which=lambda _: "/usr/bin/gh")
    monkeypatch.setattr(terminal_mod, "GitHubAdapter", lambda _repo, _proxy: adapter)
    monkeypatch.setattr(terminal_mod, "send_completion_notice", lambda _slug, _pr: None)
    monkeypatch.setattr(terminal_mod, "release_flow_work_item", lambda _context: None)
    result: dict[str, Any] = {}
    exit_code = apply_terminal_gate(context, pipeline_exit, result)
    return exit_code, json.loads(Path(result["state_file"]).read_text(encoding="utf-8"))


def _recorded_context(tmp_path: Path, head_sha: str, verdicts: list[CriterionVerdict]) -> Any:
    record = acceptance_record(head_sha, [verdict.criterion for verdict in verdicts], verdicts)
    return with_review_record(_make_context(tmp_path), record)


def _evidence(repo: Path, head_sha: str, verdict: CriterionVerdict, ci_green: bool = True) -> PullRequestEvidence:
    return PullRequestEvidence(
        changed_paths=(CALIBRATION_PATH, "src/feature.py"),
        ci_green=ci_green,
        recorded={normalised_criterion(verdict.criterion): verdict},
        path_exists_at_head=partial(exists_at_head, str(repo), head_sha),
        file_exists_at_head=partial(file_exists_at_head, str(repo), head_sha),
    )


@pytest.mark.parametrize(
    ("verdict", "met", "reason"),
    [
        (CriterionVerdict(RUN_THE_CHECK, MET, "ran it"), False, f"named file not in the diff: {CHECK_SCRIPT}"),
        (
            CriterionVerdict(RUN_THE_CHECK, MET, "ran it", run_only_paths=("scripts/absent.sh",)),
            False,
            f"named file not in the diff: {CHECK_SCRIPT}",
        ),
        (
            CriterionVerdict(RUN_THE_CHECK, MET, "ran it", (CHECK_SCRIPT,), run_only_paths=(CHECK_SCRIPT,)),
            True,
            RECORDED_MET_REASON,
        ),
        (
            CriterionVerdict(RUN_THE_CHECK, MET, "ran it", (CHECK_SCRIPT,), run_only_paths=(f"./{CHECK_SCRIPT}",)),
            True,
            RECORDED_MET_REASON,
        ),
        (
            CriterionVerdict(RUN_THE_CHECK, MET, "ran it", run_only_paths=(CHECK_SCRIPT,)),
            False,
            EMPTY_EVIDENCE_REASON,
        ),
        (CriterionVerdict(RUN_THE_CHECK, UNMET, "never ran", run_only_paths=(CHECK_SCRIPT,)), False, "never ran"),
    ],
    ids=[
        "not_listed",
        "listed_another_path",
        "listed_and_at_the_head",
        "listed_with_a_dot_prefix",
        "listed_without_evidence",
        "unmet_verdict",
    ],
)
def test_a_named_path_outside_the_diff_is_lifted_only_by_a_met_verdict_listing_it_as_run_only(
    repository: tuple[Path, dict[str, str]], verdict: CriterionVerdict, met: bool, reason: str
) -> None:
    repo, commits = repository

    assert criterion_verdict(RUN_THE_CHECK, False, _evidence(repo, commits["base"], verdict)) == (met, reason)


def test_a_run_only_path_absent_at_the_head_is_never_lifted(repository: tuple[Path, dict[str, str]]) -> None:
    repo, commits = repository
    criterion = "Run `src/later.py` once"
    verdict = CriterionVerdict(criterion, MET, "ran it", ("src/feature.py",), run_only_paths=("src/later.py",))

    assert criterion_verdict(criterion, False, _evidence(repo, commits["code"], verdict)) == (True, RECORDED_MET_REASON)
    assert criterion_verdict(criterion, False, _evidence(repo, commits["base"], verdict)) == (
        False,
        "named file not in the diff: src/later.py",
    )


@pytest.mark.parametrize("path", ["-src/feature.py", "../src/feature.py", "src/../src/feature.py", "/src/feature.py"])
def test_a_path_that_is_not_a_plain_repository_path_is_never_found_at_the_head(
    repository: tuple[Path, dict[str, str]], path: str
) -> None:
    repo, commits = repository

    assert exists_at_head(str(repo), commits["base"], "src/feature.py") is True
    assert exists_at_head(str(repo), commits["base"], path) is False
    assert exists_at_head(str(repo), f"-{commits['base']}", "src/feature.py") is False


def test_a_directory_is_lifted_as_a_run_only_path_but_is_no_evidence(
    repository: tuple[Path, dict[str, str]],
) -> None:
    repo, commits = repository
    criterion = "Run every script in `scripts/` once"
    run_only = CriterionVerdict(criterion, MET, "ran it", (CHECK_SCRIPT,), run_only_paths=("scripts/",))
    cited = CriterionVerdict(criterion, MET, "ran it", ("scripts/",), run_only_paths=("scripts/",))

    assert criterion_verdict(criterion, False, _evidence(repo, commits["base"], run_only)) == (
        True,
        RECORDED_MET_REASON,
    )
    assert criterion_verdict(criterion, False, _evidence(repo, commits["base"], cited)) == (
        False,
        f"{MISSING_EVIDENCE_REASON}: scripts/",
    )


def test_a_run_only_path_with_a_parent_segment_is_never_lifted(repository: tuple[Path, dict[str, str]]) -> None:
    repo, commits = repository
    criterion = "Run `scripts/../scripts/check.sh` before the release"
    verdict = CriterionVerdict(criterion, MET, "ran it", run_only_paths=("scripts/../scripts/check.sh",))

    met, reason = criterion_verdict(criterion, False, _evidence(repo, commits["base"], verdict))

    assert met is False and reason.startswith("named file not in the diff: ")


def test_a_changed_test_file_with_green_ci_and_no_recorded_verdict_is_not_met() -> None:
    evidence = PullRequestEvidence(changed_paths=("tests/test_feature.py",), ci_green=True)

    assert criterion_verdict("Tests via uv run pytest pass", False, evidence) == (False, NO_RECORD_REASON)


@pytest.mark.parametrize(
    ("criterion", "named_file"),
    [
        ("Document it in docs/guide.md", "docs/guide.md"),
        ("Document it in `docs/guide.md`", "docs/guide.md"),
        ("Write config/settings.json", "config/settings.json"),
        ("Write `config/settings.json`", "config/settings.json"),
    ],
)
def test_a_missing_markdown_or_json_path_demotes_a_met_verdict_with_or_without_backticks(
    criterion: str, named_file: str
) -> None:
    evidence = PullRequestEvidence(changed_paths=("src/feature.py",), ci_green=True, recorded=EVERY_CRITERION_MET)

    assert criterion_verdict(criterion, False, evidence) == (False, f"named file not in the diff: {named_file}")


def test_test_wording_demotes_a_met_verdict_while_ci_is_not_green() -> None:
    evidence = PullRequestEvidence(changed_paths=("src/feature.py",), ci_green=False, recorded=JudgedCriteria())

    assert criterion_verdict("The pytest suite passes", False, evidence) == (False, CI_NOT_GREEN_REASON)
    assert criterion_verdict(FEATURE, False, evidence) == (True, RECORDED_MET_REASON)


def _earlier_resolution(*rows: str) -> dict[str, Any]:
    body = "\n".join(["**All acceptance criteria met** — PR #42.", "", *rows, "", resolution_marker("42")])
    return {"id": 700, "body": body}


@pytest.mark.parametrize(
    ("evidence", "reason"),
    [
        (("src/feature.py",), UNTICKED_WITHOUT_NEW_EVIDENCE_REASON),
        (("src/feature.py", "src"), f"{MISSING_EVIDENCE_REASON}: src"),
        (("src/feature.py", "tests/test_feature.py::test_handler"), RECORDED_MET_REASON),
    ],
    ids=["same_evidence", "a_directory", "new_evidence"],
)
def test_an_unticked_criterion_reported_met_earlier_is_ticked_again_only_on_new_evidence(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    repository: tuple[Path, dict[str, str]],
    evidence: tuple[str, ...],
    reason: str,
) -> None:
    repo, commits = repository
    gh = HeadFakeGh(commits["base"], issue_body=f"- [ ] {FEATURE}\n")
    gh.issue_comments = [_earlier_resolution(f"- met: {FEATURE} (evidence: src/feature.py)")]
    context = _recorded_context(tmp_path, commits["base"], [CriterionVerdict(FEATURE, MET, "done", evidence)])

    exit_code, state = _gate(monkeypatch, repo, gh, context)

    assert exit_code == 0
    ticked = reason == RECORDED_MET_REASON
    assert (f"- [x] {FEATURE}" in gh.issue_body) is ticked
    assert state["acceptance_verification"]["boxes"][0]["reason"] == reason
    resolution = gh.issue_comments[0]["body"]
    if ticked:
        assert f"- met: {FEATURE} (evidence: src/feature.py, tests/test_feature.py::test_handler)" in resolution
    else:
        assert f"- unmet: {FEATURE} ({reason}" in resolution


@pytest.mark.parametrize("issue_body", ["Notes only\n", f"{SECTION_OF_AN_EARLIER_RUN}Notes only\n"])
def test_a_card_without_parsed_criteria_is_not_moved(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, repository: tuple[Path, dict[str, str]], issue_body: str
) -> None:
    repo, commits = repository
    gh = HeadFakeGh(commits["base"], issue_body=issue_body)

    exit_code, state = _gate(monkeypatch, repo, gh, _make_context(tmp_path))

    assert exit_code == 4
    assert state["status"] == "awaiting_independent_check" and "card_move" not in state
    assert "acceptance_criteria_not_parsed" in state["cause"]
    assert gh.mutations == [] and "api graphql" not in gh.subcommands()
    assert "All 1 acceptance criteria met" not in gh.issue_body


def test_no_recorded_acceptance_check_means_no_move(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, repository: tuple[Path, dict[str, str]]
) -> None:
    repo, commits = repository
    gh = HeadFakeGh(commits["base"], issue_body=f"- [ ] {FEATURE}\n")

    exit_code, state = _gate(monkeypatch, repo, gh, _make_context(tmp_path))

    assert exit_code == 1 and state["status"] == "not_ready" and gh.mutations == []
    assert state["cause"] == "acceptance_check_record_missing: the review loop recorded no acceptance check"
    assert state["acceptance_verification"]["unverified_boxes"] == [FEATURE]
    assert gh.issue_body == f"- [ ] {FEATURE}\n" and gh.issue_comments == []


@pytest.mark.parametrize(
    ("record_head", "moved"), [("ledger", True), ("code", False)], ids=["ledger_only_commit", "code_commit"]
)
def test_a_record_of_an_older_head_covers_only_a_bookkeeping_only_move(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    repository: tuple[Path, dict[str, str]],
    record_head: str,
    moved: bool,
) -> None:
    repo, commits = repository
    gh = HeadFakeGh(commits[record_head], issue_body=f"- [ ] {FEATURE}\n")
    context = _recorded_context(tmp_path, commits["base"], judged([FEATURE]))

    exit_code, state = _gate(monkeypatch, repo, gh, context)

    assert exit_code == (0 if moved else 1)
    assert "card_move" not in state
    assert (f"- [x] {FEATURE}" in gh.issue_body) is moved
    if not moved:
        assert f"does not cover head `{commits['code']}`" in state["cause"]


def test_a_criterion_edited_after_the_check_holds_the_card(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, repository: tuple[Path, dict[str, str]]
) -> None:
    repo, commits = repository
    gh = HeadFakeGh(commits["base"], issue_body="- [ ] Update `src/feature.py` and `src/later.py`\n")
    context = _recorded_context(tmp_path, commits["base"], judged([FEATURE]))

    exit_code, state = _gate(monkeypatch, repo, gh, context)

    assert exit_code == 1 and gh.mutations == [] and "card_move" not in state
    assert state["acceptance_verification"]["error"] == "acceptance_check_record_missing"
    assert "the issue criteria changed after the check" in state["cause"]


def test_a_sliced_criterion_is_unmet_with_its_slice_card_named_and_does_not_block(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, repository: tuple[Path, dict[str, str]]
) -> None:
    repo, commits = repository
    gh = HeadFakeGh(commits["base"], issue_body=f"- [ ] {FEATURE}\n- [ ] Add `src/later.py` (slice: #11)\n")
    context = _recorded_context(tmp_path, commits["base"], judged([FEATURE]))

    exit_code, state = _gate(monkeypatch, repo, gh, context)

    assert exit_code == 0 and "card_move" not in state
    assert [box["reason"] for box in state["acceptance_verification"]["boxes"]] == [
        RECORDED_MET_REASON,
        "delivered by its slice card: #11",
    ]
    assert "Partial: 1 of 2 acceptance criteria met" in gh.issue_body
    assert "- Add `src/later.py`: this pull request cannot meet it (delivered by its slice card: #11)" in gh.issue_body


@pytest.mark.parametrize("flow", ["without_a_linked_issue", "dry_run"])
def test_a_flow_without_a_linked_issue_and_a_dry_run_are_not_checked(tmp_path: Path, flow: str) -> None:
    gh = HeadFakeGh("abc1234")
    context = _make_context(tmp_path, work_item=None if flow == "without_a_linked_issue" else 1843)
    context = replace(context, dry_run=flow == "dry_run")
    verdict = TerminalVerdict(
        ready=True, pr_number="42", head_sha="abc1234", ci={"failed": 0, "pending": 0, "total": 1}
    )

    result = verify_and_sync_acceptance(GitHubAdapter(repo_dir="/repo", run=gh), context, verdict)

    assert result == {"checked": False, "all_met": True, "boxes": []}
    assert gh.calls == []


def _draft_gate(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, verdicts: list[Any]) -> tuple[int, dict[str, Any]]:
    body = "".join(f"- [ ] {verdict.criterion}\n" for verdict in verdicts)
    gh = HeadFakeGh("abc1234", issue_body=body)
    gh.is_draft = True
    return _gate(monkeypatch, tmp_path, gh, _recorded_context(tmp_path, "abc1234", verdicts))


@pytest.mark.parametrize(
    ("further_verdicts", "expected"),
    [
        ([], (4, "awaiting_independent_check")),
        ([CriterionVerdict("The retry count is logged", UNMET, "no log line")], (1, "not_ready")),
    ],
    ids=["only-open-for-a-person", "one-unmet-and-one-open-for-a-person"],
)
def test_a_draft_fails_on_an_unmet_criterion_and_waits_on_one_that_is_open_for_a_person(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    further_verdicts: list[CriterionVerdict],
    expected: tuple[int, str],
) -> None:
    live = CriterionVerdict("Verify the live staging deployment responds 200", NOT_SHOWN_BY_DIFF, "needs a live run")

    exit_code, state = _draft_gate(tmp_path, monkeypatch, [live, *further_verdicts])

    assert (exit_code, state["status"]) == expected


def test_third_verdict_decides_test_criterion_by_ci_and_marks_live_run_open_for_person(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, repository: tuple[Path, dict[str, str]]
) -> None:
    repo, commits = repository
    pytest_criterion = "`uv run pytest` passes"
    live_criterion = "Verify the live staging deployment responds 200"
    verdicts = [
        CriterionVerdict(pytest_criterion, NOT_SHOWN_BY_DIFF, "tests run in CI"),
        CriterionVerdict(live_criterion, NOT_SHOWN_BY_DIFF, "requires a live run"),
    ]
    gh = HeadFakeGh(commits["base"], issue_body=f"- [ ] {pytest_criterion}\n- [ ] {live_criterion}\n")
    context = _recorded_context(tmp_path, commits["base"], verdicts)

    exit_code, state = _gate(monkeypatch, repo, gh, context)

    assert exit_code == 0 and "card_move" not in state
    assert state["acceptance_verification"]["all_met"] is False
    assert f"- [x] {pytest_criterion}" in gh.issue_body
    assert f"- [ ] {live_criterion}" in gh.issue_body
    assert "Partial: 1 of 2 acceptance criteria met" in gh.issue_body
    assert f"- {live_criterion}: open for a person: requires a live run" in gh.issue_body
    pr_body_edits = [call[call.index("--body") + 1] for call in gh.calls if call[1:3] == ["pr", "edit"]]
    assert pr_body_edits and all("Refs #1843" in body and "Closes" not in body for body in pr_body_edits)

    red_ci = _evidence(repo, commits["base"], verdicts[0], ci_green=False)
    assert criterion_verdict(pytest_criterion, False, red_ci) == (False, CI_NOT_GREEN_REASON)


@pytest.mark.parametrize(
    ("annotation", "expected_repo", "expected_number"),
    [
        ("(slice: #11)", None, "11"),
        ("(slice: #11).", None, "11"),
        ("(slice: hac#12)", "holon-agentic-coder/holon-agentic-coder", "12"),
        ("(slice: hac#12).", "holon-agentic-coder/holon-agentic-coder", "12"),
        ("(slice: holon-agentic-coder#13)", "holon-agentic-coder/holon-agentic-coder", "13"),
        ("(slice: holon-agentic-coder#13).", "holon-agentic-coder/holon-agentic-coder", "13"),
        ("(slice: coh#14)", "holon-agentic-coder/holon-coherence", "14"),
        ("(slice: coh#14).", "holon-agentic-coder/holon-coherence", "14"),
        ("(slice: acme/widgets#15)", "acme/widgets", "15"),
        ("(slice: acme/widgets#15).", "acme/widgets", "15"),
    ],
)
def test_slice_parser_and_delivery_cover_all_five_forms_and_require_completed(
    annotation: str, expected_repo: str | None, expected_number: str
) -> None:
    criterion, target = split_slice_annotation(f"Deliver feature {annotation}")
    assert criterion == "Deliver feature" and target is not None
    seen_calls: list[list[str]] = []

    def _run_completed(cmd: list[str], **_kwargs: Any) -> SimpleNamespace:
        seen_calls.append(list(cmd))
        payload = {"state": "CLOSED", "stateReason": "COMPLETED", "body": "- [x] Deliver feature\n", "comments": []}
        return SimpleNamespace(returncode=0, stdout=json.dumps(payload), stderr="")

    adapter = GitHubAdapter("/no-repo", run=_run_completed, which=lambda _: "/usr/bin/gh")
    assert slice_card_delivers(adapter, target, criterion) is True
    expected_cmd = ["gh", "issue", "view", expected_number, "--json", "state,stateReason,body,comments"]
    if expected_repo is not None:
        expected_cmd.extend(["--repo", expected_repo])
    assert seen_calls == [expected_cmd]

    def _run_not_planned(cmd: list[str], **_kwargs: Any) -> SimpleNamespace:
        payload = {"state": "CLOSED", "stateReason": "NOT_PLANNED", "body": "- [x] Deliver feature\n", "comments": []}
        return SimpleNamespace(returncode=0, stdout=json.dumps(payload), stderr="")

    not_planned_adapter = GitHubAdapter("/no-repo", run=_run_not_planned, which=lambda _: "/usr/bin/gh")
    assert slice_card_delivers(not_planned_adapter, target, criterion) is False


def test_loop_and_terminal_gate_produce_identical_verdicts_at_same_head(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "parity-repo"
    _git(tmp_path, "init", "-q", "-b", "main", str(repo))
    _commit(repo, {"README.md": "base\n", "app/tests/test_kept.py": "def test_kept():\n    assert True\n"}, "base")
    _git(repo, "checkout", "-q", "-b", "feature")
    head = _commit(
        repo,
        {"src/feature.py": "x = 1\n", "tests/test_feature.py": "def test_handler():\n    assert True\n"},
        "feature",
    )
    criteria = [
        "Update `src/feature.py`",
        "`uv run pytest tests/test_kept.py` passes",
        "Add `src/missing.py` with the parser",
        "An interrupted re-run is never recorded as passed by CI",
        "The card is marked Done only after its tests pass",
        "On macOS a two hour sleep is recorded with its true length and the tests pass",
        "Criterion with empty evidence",
        "Criterion with missing test",
        "All tests pass via 'uv run pytest test_absent.py'.",
    ]
    verdicts = [
        CriterionVerdict(criteria[0], MET, "done", evidence=("src/feature.py", "tests/test_feature.py::test_handler")),
        CriterionVerdict(criteria[1], NOT_SHOWN_BY_DIFF, "runtime"),
        CriterionVerdict(criteria[2], MET, "done", evidence=("src/feature.py",)),
        *(CriterionVerdict(text, NOT_SHOWN_BY_DIFF, "runtime") for text in criteria[3:6]),
        CriterionVerdict(criteria[6], MET, "done", evidence=()),
        CriterionVerdict(criteria[7], MET, "done", evidence=("tests/test_nothing.py::test_nothing",)),
        CriterionVerdict(criteria[8], NOT_SHOWN_BY_DIFF, "runtime"),
    ]
    record = acceptance_record(head, criteria, verdicts)
    issue_body = "\n".join(f"- [ ] {c}" for c in criteria) + "\n"
    gh = HeadFakeGh(head, issue_body=issue_body)
    gh.changed_paths = [CALIBRATION_PATH, "src/feature.py", "tests/test_feature.py"]
    context = _recorded_context(tmp_path, head, verdicts)

    exit_code, state = _gate(monkeypatch, repo, gh, context)
    assert exit_code == 0
    gate_boxes = state["acceptance_verification"]["boxes"]
    gate_unmet = [(b["text"], b["reason"]) for b in gate_boxes if not b["met"]]

    issue_state = AskedIssueState(
        boxes=tuple(
            {"source": "body", "comment_id": None, "line_index": idx, "checked": False, "text": text}
            for idx, text in enumerate(criteria)
        ),
        earlier_met={},
        intent_criteria=(),
    )
    loop_outcome = evaluate_record_at_head(
        record,
        issue_state,
        HeadEvalContext(repo_dir=str(repo), base_branch="main", head_sha=head, ci_green=True),
    )

    assert list(loop_outcome.unmet) == gate_unmet
    assert [text for text, _reason in gate_unmet] == criteria[2:]


def _ticked_by_engine_at_base(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, repository: tuple[Path, dict[str, str]]
) -> tuple[HeadFakeGh, Any]:
    repo, commits = repository
    gh = HeadFakeGh(commits["base"], issue_body=f"- [ ] {FEATURE}\n")
    met_at_base = _recorded_context(
        tmp_path, commits["base"], [CriterionVerdict(FEATURE, MET, "ok", ("src/feature.py",))]
    )
    assert _gate(monkeypatch, repo, gh, met_at_base)[0] == 0
    assert f"- [x] {FEATURE}" in gh.issue_body
    return gh, met_at_base


@pytest.mark.parametrize("judged_at_new_head", ["unmet", "not_checked"])
def test_box_ticked_at_earlier_head_and_judged_unmet_at_new_head_is_unticked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, repository: tuple[Path, dict[str, str]], judged_at_new_head: str
) -> None:
    repo, commits = repository
    gh, met_at_base = _ticked_by_engine_at_base(tmp_path, monkeypatch, repository)

    gh.head_sha = commits["code"]
    unmet_at_code = _recorded_context(tmp_path, commits["code"], [CriterionVerdict(FEATURE, UNMET, "regressed", ())])
    context = unmet_at_code if judged_at_new_head == "unmet" else met_at_base
    exit_code, _state = _gate(monkeypatch, repo, gh, context)

    assert exit_code == (0 if judged_at_new_head == "unmet" else 1)
    assert f"- [ ] {FEATURE}" in gh.issue_body
    assert f"- [x] {FEATURE}" not in gh.issue_body
    assert f"- met: {FEATURE}" not in gh.issue_comments[0]["body"]


def _halted_in_review(context: Any, **payload: Any) -> Any:
    recorded = context.stage_results[FlowStage.REVIEW.value].payload["consensus"]
    review = StageResult(
        stage=FlowStage.REVIEW,
        status=StageStatus.FAILED,
        payload={"consensus": {**recorded, "pr_number": 42}, **payload},
        error="1 acceptance criteria unmet",
    )
    return replace(context, stage_results={FlowStage.REVIEW.value: review})


@pytest.mark.parametrize("judged_at_new_head", ["unmet", "not_checked"])
def test_halt_removes_the_engine_tick_and_met_row_of_an_earlier_head(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, repository: tuple[Path, dict[str, str]], judged_at_new_head: str
) -> None:
    repo, commits = repository
    gh, met_at_base = _ticked_by_engine_at_base(tmp_path, monkeypatch, repository)
    mutations_before_halt = list(gh.mutations)

    gh.head_sha = commits["code"]
    unmet_at_code = _recorded_context(tmp_path, commits["code"], [CriterionVerdict(FEATURE, UNMET, "regressed", ())])
    context = _halted_in_review(unmet_at_code if judged_at_new_head == "unmet" else met_at_base)
    exit_code, state = _gate(monkeypatch, repo, gh, context, pipeline_exit=1)

    assert (exit_code, state["status"]) == (1, "halted")
    assert "stale_tick_error" not in state
    assert f"- [ ] {FEATURE}" in gh.issue_body
    row = f"- unmet: {FEATURE} (regressed)" if judged_at_new_head == "unmet" else f"- not checked: {FEATURE}"
    assert row in gh.issue_comments[0]["body"]
    assert f"PR #42 at head `{commits['code']}`" in gh.issue_comments[0]["body"]
    assert f"- met: {FEATURE}" not in gh.issue_comments[0]["body"]
    assert gh.mutations == mutations_before_halt


@pytest.mark.parametrize("failure", [{}, {"acceptance_failure": "the judge gave no usable reply"}])
def test_halt_without_an_acceptance_record_removes_the_engine_tick_as_not_checked(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    repository: tuple[Path, dict[str, str]],
    failure: dict[str, str],
) -> None:
    repo, commits = repository
    gh, _met_at_base = _ticked_by_engine_at_base(tmp_path, monkeypatch, repository)
    gh.head_sha = commits["code"]
    halted = _halted_in_review(with_review_record(_make_context(tmp_path), None))
    halted.stage_results[FlowStage.REVIEW.value].payload["consensus"].update(failure)

    exit_code, state = _gate(monkeypatch, repo, gh, halted, pipeline_exit=1)

    assert (exit_code, state["status"]) == (1, "halted")
    assert "stale_tick_error" not in state
    assert f"- [ ] {FEATURE}" in gh.issue_body
    assert f"- not checked: {FEATURE}" in gh.issue_comments[0]["body"]
    assert f"PR #42 at head `{commits['code']}`" in gh.issue_comments[0]["body"]


def test_halt_on_an_issue_without_criteria_reports_no_stale_tick(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, repository: tuple[Path, dict[str, str]]
) -> None:
    repo, commits = repository
    gh = HeadFakeGh(commits["base"], issue_body="No list here\n")
    halted = _halted_in_review(with_review_record(_make_context(tmp_path), None))

    exit_code, state = _gate(monkeypatch, repo, gh, halted, pipeline_exit=1)

    assert exit_code == 1
    assert "stale_tick_error" not in state


def test_halt_keeps_a_tick_the_engine_never_wrote(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, repository: tuple[Path, dict[str, str]]
) -> None:
    repo, commits = repository
    gh = HeadFakeGh(commits["base"], issue_body=f"- [x] {FEATURE}\n")
    unmet = _recorded_context(tmp_path, commits["base"], [CriterionVerdict(FEATURE, UNMET, "missing case", ())])

    exit_code, _state = _gate(monkeypatch, repo, gh, _halted_in_review(unmet), pipeline_exit=1)

    assert exit_code == 1
    assert gh.issue_body == f"- [x] {FEATURE}\n"
    assert gh.issue_comments == []


def test_halt_that_cannot_remove_a_stale_tick_reports_it_and_keeps_its_exit_code(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, repository: tuple[Path, dict[str, str]]
) -> None:
    repo, commits = repository
    gh, _met_at_base = _ticked_by_engine_at_base(tmp_path, monkeypatch, repository)
    gh.failing_commands = (("issue", "edit"),)
    gh.head_sha = commits["code"]
    unmet = _recorded_context(tmp_path, commits["code"], [CriterionVerdict(FEATURE, UNMET, "regressed", ())])

    exit_code, state = _gate(monkeypatch, repo, gh, _halted_in_review(unmet), pipeline_exit=1)

    assert (exit_code, state["status"]) == (1, "halted")
    assert state["stale_tick_error"] == "the issue body edit failed"
    assert f"- met: {FEATURE}" in gh.issue_comments[0]["body"]


def test_quota_parked_flow_leaves_the_ticks_for_the_resumed_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, repository: tuple[Path, dict[str, str]]
) -> None:
    repo, commits = repository
    gh, met_at_base = _ticked_by_engine_at_base(tmp_path, monkeypatch, repository)
    gh.head_sha = commits["code"]
    marker = {"status": BEYOND_WINDOW, "resume_after": "2025-01-01T00:00:00+00:00", "max_wait_seconds": 3600}
    parked = _halted_in_review(met_at_base, **{LIMIT_WAIT_KEY: marker})

    exit_code, state = _gate(monkeypatch, repo, gh, parked, pipeline_exit=3)

    assert (exit_code, state["status"]) == (3, "parked")
    assert f"- [x] {FEATURE}" in gh.issue_body


def test_box_ticked_by_a_person_and_judged_unmet_keeps_its_tick(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, repository: tuple[Path, dict[str, str]]
) -> None:
    repo, commits = repository
    gh = HeadFakeGh(commits["base"], issue_body=f"- [x] {FEATURE}\n")
    context = _recorded_context(tmp_path, commits["base"], [CriterionVerdict(FEATURE, UNMET, "missing case", ())])

    _exit_code, state = _gate(monkeypatch, repo, gh, context)

    assert f"- [x] {FEATURE}" in gh.issue_body
    assert state["acceptance_verification"]["unmet_boxes"] == [FEATURE]
    assert f"- unmet: {FEATURE} (missing case)" in gh.issue_comments[0]["body"]


def test_engine_untick_is_rolled_back_when_resolution_comment_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, repository: tuple[Path, dict[str, str]]
) -> None:
    repo, commits = repository
    gh, _met_at_base = _ticked_by_engine_at_base(tmp_path, monkeypatch, repository)
    resolution_comment_id = gh.issue_comments[0]["id"]
    gh.failing_commands = (("api", "-X", "PATCH", f"repos/{{owner}}/{{repo}}/issues/comments/{resolution_comment_id}"),)

    gh.head_sha = commits["code"]
    unmet_at_code = _recorded_context(tmp_path, commits["code"], [CriterionVerdict(FEATURE, UNMET, "regressed", ())])
    exit_code, _state = _gate(monkeypatch, repo, gh, unmet_at_code)

    assert exit_code == 1
    assert f"- [x] {FEATURE}" in gh.issue_body
    assert f"- met: {FEATURE}" in gh.issue_comments[0]["body"]


def test_engine_tick_is_rolled_back_when_resolution_comment_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, repository: tuple[Path, dict[str, str]]
) -> None:
    repo, commits = repository
    gh = HeadFakeGh(commits["base"], issue_body=f"- [ ] {FEATURE}\n")
    gh.failing_commands = (("issue", "comment", "1843"),)
    ctx = _recorded_context(tmp_path, commits["base"], [CriterionVerdict(FEATURE, MET, "ok", ("src/feature.py",))])

    exit_code, _state = _gate(monkeypatch, repo, gh, ctx)

    assert exit_code == 1
    assert f"- [ ] {FEATURE}" in gh.issue_body
    assert f"- [x] {FEATURE}" not in gh.issue_body


def test_earlier_met_then_unticked_then_unmet_then_met_with_same_evidence_stays_unticked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, repository: tuple[Path, dict[str, str]]
) -> None:
    repo, commits = repository
    gh, ctx_met = _ticked_by_engine_at_base(tmp_path, monkeypatch, repository)
    gh.issue_body = gh.issue_body.replace(f"- [x] {FEATURE}", f"- [ ] {FEATURE}")

    ctx_unmet = _recorded_context(tmp_path, commits["base"], [CriterionVerdict(FEATURE, UNMET, "missing case", ())])
    assert _gate(monkeypatch, repo, gh, ctx_unmet)[0] == 0
    assert f"- [ ] {FEATURE}" in gh.issue_body

    assert _gate(monkeypatch, repo, gh, ctx_met)[0] == 0
    assert f"- [ ] {FEATURE}" in gh.issue_body
    assert f"- unmet: {FEATURE} (unticked after an earlier met report" in gh.issue_comments[0]["body"]


def test_evidence_of_any_earlier_met_report_never_ticks_a_box_a_person_unticked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, repository: tuple[Path, dict[str, str]]
) -> None:
    repo, commits = repository
    gh, met_with_feature = _ticked_by_engine_at_base(tmp_path, monkeypatch, repository)
    met_with_script = _recorded_context(
        tmp_path, commits["base"], [CriterionVerdict(FEATURE, MET, "ok", (CHECK_SCRIPT,))]
    )
    assert _gate(monkeypatch, repo, gh, met_with_script)[0] == 0
    assert f"- [x] {FEATURE}" in gh.issue_body
    gh.issue_body = gh.issue_body.replace(f"- [x] {FEATURE}", f"- [ ] {FEATURE}")

    for already_named in (met_with_feature, met_with_script, met_with_feature):
        assert _gate(monkeypatch, repo, gh, already_named)[0] == 0
        assert f"- [ ] {FEATURE}" in gh.issue_body

    met_with_test = _recorded_context(
        tmp_path, commits["base"], [CriterionVerdict(FEATURE, MET, "ok", ("tests/test_feature.py::test_handler",))]
    )
    assert _gate(monkeypatch, repo, gh, met_with_test)[0] == 0
    assert f"- [x] {FEATURE}" in gh.issue_body


def test_evidence_named_before_the_engine_unticked_a_box_is_not_new_after_a_person_unticks_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, repository: tuple[Path, dict[str, str]]
) -> None:
    repo, commits = repository
    gh, met_with_feature = _ticked_by_engine_at_base(tmp_path, monkeypatch, repository)
    unmet = _recorded_context(tmp_path, commits["base"], [CriterionVerdict(FEATURE, UNMET, "regressed", ())])
    met_with_script = _recorded_context(
        tmp_path, commits["base"], [CriterionVerdict(FEATURE, MET, "ok", (CHECK_SCRIPT,))]
    )
    for context, box in ((unmet, "[ ]"), (unmet, "[ ]"), (met_with_script, "[x]")):
        assert _gate(monkeypatch, repo, gh, context)[0] == 0
        assert f"- {box} {FEATURE}" in gh.issue_body
    gh.issue_body = gh.issue_body.replace(f"- [x] {FEATURE}", f"- [ ] {FEATURE}")

    assert _gate(monkeypatch, repo, gh, met_with_feature)[0] == 0

    assert f"- [ ] {FEATURE}" in gh.issue_body
    assert f"- unmet: {FEATURE} ({UNTICKED_WITHOUT_NEW_EVIDENCE_REASON}" in gh.issue_comments[0]["body"]


def test_box_the_engine_unticked_is_ticked_again_by_the_same_evidence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, repository: tuple[Path, dict[str, str]]
) -> None:
    repo, commits = repository
    gh, met_with_feature = _ticked_by_engine_at_base(tmp_path, monkeypatch, repository)
    unmet = _recorded_context(tmp_path, commits["base"], [CriterionVerdict(FEATURE, UNMET, "regressed", ())])
    assert _gate(monkeypatch, repo, gh, unmet)[0] == 0
    assert f"- [ ] {FEATURE}" in gh.issue_body

    assert _gate(monkeypatch, repo, gh, met_with_feature)[0] == 0

    assert f"- [x] {FEATURE}" in gh.issue_body


@pytest.mark.parametrize(("evidence", "box"), [("src/feature.py", "[ ]"), (CHECK_SCRIPT, "[x]")])
def test_new_run_only_path_is_no_new_evidence_for_a_box_a_person_unticked(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    repository: tuple[Path, dict[str, str]],
    evidence: str,
    box: str,
) -> None:
    repo, commits = repository
    gh, _met_at_base = _ticked_by_engine_at_base(tmp_path, monkeypatch, repository)
    gh.issue_body = gh.issue_body.replace(f"- [x] {FEATURE}", f"- [ ] {FEATURE}")
    verdict = CriterionVerdict(FEATURE, MET, "ok", (evidence,), run_only_paths=("tests/test_feature.py",))

    assert _gate(monkeypatch, repo, gh, _recorded_context(tmp_path, commits["base"], [verdict]))[0] == 0

    assert f"- {box} {FEATURE}" in gh.issue_body


@pytest.mark.parametrize(
    "case",
    [(False, True, "[ ]"), (True, True, "[x]"), (False, False, "[x]")],
    ids=["unmerged", "merged", "criterion_of_another_intent"],
)
def test_tick_recorded_for_another_pull_request_is_removed_only_when_unmerged_and_asked_here(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    repository: tuple[Path, dict[str, str]],
    case: tuple[bool, bool, str],
) -> None:
    merged, asked_here, box = case
    listed_intent = [FEATURE] if asked_here else ["Write the release notes"]
    repo, commits = repository
    gh, _met_at_base = _ticked_by_engine_at_base(tmp_path, monkeypatch, repository)
    earlier = gh.issue_comments[0]
    gh.issue_comments = [{"id": 77, "body": earlier["body"].replace(resolution_marker("42"), resolution_marker("7"))}]
    gh.merged_pull_requests = frozenset({"7"}) if merged else frozenset()
    unmet = _recorded_context(tmp_path, commits["code"], [CriterionVerdict(FEATURE, UNMET, "regressed", ())])
    unmet = replace(unmet, intent_data={**unmet.intent_data, "acceptance_criteria": listed_intent})
    gh.head_sha = commits["code"]

    _gate(monkeypatch, repo, gh, unmet)

    assert f"- {box} {FEATURE}" in gh.issue_body


def test_person_tick_set_after_the_engine_cleared_another_pull_requests_tick_is_kept(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, repository: tuple[Path, dict[str, str]]
) -> None:
    repo, commits = repository
    gh, met_with_feature = _ticked_by_engine_at_base(tmp_path, monkeypatch, repository)
    earlier = gh.issue_comments[0]
    gh.issue_comments = [{"id": 77, "body": earlier["body"].replace(resolution_marker("42"), resolution_marker("7"))}]
    unmet = _recorded_context(tmp_path, commits["base"], [CriterionVerdict(FEATURE, UNMET, "regressed", ())])
    assert _gate(monkeypatch, repo, gh, unmet)[0] == 0
    assert f"- [ ] {FEATURE}" in gh.issue_body
    gh.issue_body = gh.issue_body.replace(f"- [ ] {FEATURE}", f"- [x] {FEATURE}")

    assert _gate(monkeypatch, repo, gh, unmet)[0] == 0
    assert f"- [x] {FEATURE}" in gh.issue_body

    gh.issue_body = gh.issue_body.replace(f"- [x] {FEATURE}", f"- [ ] {FEATURE}")
    assert _gate(monkeypatch, repo, gh, met_with_feature)[0] == 0
    assert f"- [ ] {FEATURE}" in gh.issue_body


def _run_as_the_other_of_two_pull_requests(gh: HeadFakeGh) -> None:
    own, other, swapped = resolution_marker("42"), resolution_marker("7"), "<swapped>"
    for number, comment in enumerate(gh.issue_comments, start=70):
        body = comment["body"].replace(own, swapped).replace(other, own).replace(swapped, other)
        comment.update(id=number, body=body)


@pytest.mark.parametrize(
    "case", [("first_commenter", "[ ]"), ("second_commenter", "[ ]"), ("a_person", "[x]")], ids=lambda case: case[0]
)
def test_only_the_newest_report_of_two_pull_requests_tells_who_ticked_a_box(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, repository: tuple[Path, dict[str, str]], case: tuple[str, str]
) -> None:
    ticked_again_by, box = case
    repo, commits = repository
    gh, _met = _ticked_by_engine_at_base(tmp_path, monkeypatch, repository)
    unmet = _recorded_context(tmp_path, commits["base"], [CriterionVerdict(FEATURE, UNMET, "regressed", ())])
    newly_met = _recorded_context(tmp_path, commits["base"], [CriterionVerdict(FEATURE, MET, "ok", (CHECK_SCRIPT,))])
    _run_as_the_other_of_two_pull_requests(gh)
    assert _gate(monkeypatch, repo, gh, unmet)[0] == 0
    assert f"- [ ] {FEATURE}" in gh.issue_body and len(gh.issue_comments) == 2

    if ticked_again_by != "second_commenter":
        _run_as_the_other_of_two_pull_requests(gh)
    if ticked_again_by == "a_person":
        gh.issue_body = gh.issue_body.replace(f"- [ ] {FEATURE}", f"- [x] {FEATURE}")
    else:
        assert _gate(monkeypatch, repo, gh, newly_met)[0] == 0
    assert f"- [x] {FEATURE}" in gh.issue_body

    assert _gate(monkeypatch, repo, gh, unmet)[0] == 0

    assert f"- {box} {FEATURE}" in gh.issue_body
