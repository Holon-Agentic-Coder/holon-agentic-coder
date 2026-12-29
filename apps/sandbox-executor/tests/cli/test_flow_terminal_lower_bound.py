from __future__ import annotations

import json
import re
import subprocess
import time
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor.acceptance_contract import MET, CriterionVerdict, acceptance_record
from sandbox_executor.cli.commands._flow_terminal import apply_terminal_gate
from sandbox_executor.cli.commands._flow_terminal_evidence import (
    RECORDED_MET_REASON,
    PullRequestEvidence,
    _extract_path_tokens,
    _target_branch_file_paths,
    criterion_verdict,
)
from sandbox_executor.cli.commands._flow_terminal_record import recorded_verdicts
from sandbox_executor.flow.context import FlowStage
from sandbox_executor.flow.review.acceptance_verdict import OPEN_FOR_PERSON_REASON

from tests.cli.acceptance_record_support import JudgedCriteria, judged, with_review_record
from tests.cli.test_flow_terminal_acceptance import RecordingGh, _make_context, _wire_gate
from tests.cli.test_flow_terminal_card_move import CALIBRATION_PATH
from tests.cli.test_flow_terminal_record import HeadFakeGh, _gate, _recorded_context

TARGET_BRANCH_URL_RE = re.compile(r"https?://[^\s)\]>\"'`]+")
TARGET_BRANCH_BACKTICK_TOKEN_RE = re.compile(r"`([^`\n]+)`")
TARGET_BRANCH_BACKTICK_PATH_RE = re.compile(
    r"(?:[A-Za-z0-9_.-]+/[A-Za-z0-9_./-]+|[A-Za-z0-9_.-]+\.(?:py|md|json|toml|yaml|yml|sh))"
)
TARGET_BRANCH_FILE_PATH_RE = re.compile(r"(?:[A-Za-z0-9_.-]+/)*[A-Za-z0-9_.-]+\.(?:py|md|json|toml|yaml|yml|sh)\b")
CHANGED_PATHS = ("src/other.py", "tests/test_other.py")
EVIDENCE = PullRequestEvidence(
    changed_paths=CHANGED_PATHS, ci_green=True, recorded=JudgedCriteria(evidence=CHANGED_PATHS)
)
LOWER_BOUND_CASES = [
    "src/missing.py:12",
    "src/missing.py-based",
    "src/other.py;src/missing.py",
    "[the guide](docs/missing.md)",
    "src/other.py->src/missing.py",
    "config=src/missing.json",
    "src/[id]/page.py",
    "src/*/missing.py",
    "(src/missing.py)",
    '"src/missing.py"',
    "src/missing.py.",
    "a.py-b.py",
    "`src/missing/`",
    "src/missing.py[1]",
    "**src/missing.py**",
    "x.py/a/b",
]


def target_branch_path_tokens(text: str) -> list[str]:
    cleaned = TARGET_BRANCH_URL_RE.sub(" ", text)
    tokens = [
        tok
        for raw in TARGET_BRANCH_BACKTICK_TOKEN_RE.findall(cleaned)
        if (tok := raw.strip().rstrip(".")) and TARGET_BRANCH_BACKTICK_PATH_RE.fullmatch(tok)
    ]
    unquoted = TARGET_BRANCH_BACKTICK_TOKEN_RE.sub(" ", cleaned)
    tokens.extend(raw.rstrip(".") for raw in TARGET_BRANCH_FILE_PATH_RE.findall(unquoted))
    return list(dict.fromkeys(tok for tok in tokens if tok))


@pytest.mark.parametrize("case", LOWER_BOUND_CASES)
def test_the_gate_names_every_path_the_target_branch_patterns_find_except_the_tail_of_a_glob(case: str) -> None:
    named = _extract_path_tokens(f"Update {case}")
    unnamed = set(target_branch_path_tokens(f"Update {case}")) - set(named.paths)

    assert unnamed == ({"missing.py"} if case == "src/*/missing.py" else set())
    assert (case in named.globs) is (case == "src/*/missing.py")


@pytest.mark.parametrize("case", LOWER_BOUND_CASES)
def test_a_criterion_naming_a_path_missing_from_the_diff_is_unmet(case: str) -> None:
    met, reason = criterion_verdict(f"Update {case}", False, EVIDENCE)

    assert met is False
    assert reason.startswith(f"{OPEN_FOR_PERSON_REASON}: ")


@pytest.mark.parametrize("case", [*LOWER_BOUND_CASES, "x.py/" + "a/" * 5000, "a//b.py", "/.py x/..py é.py a.pyé"])
def test_the_linear_scanner_finds_what_the_target_branch_pattern_finds(case: str) -> None:
    expected = [raw.rstrip(".") for raw in TARGET_BRANCH_FILE_PATH_RE.findall(case)]

    assert [path.rstrip(".") for path in _target_branch_file_paths(case)] == expected


def test_a_long_line_of_path_characters_is_scanned_in_bounded_time() -> None:
    started = time.perf_counter()
    _target_branch_file_paths("a" * 50000 + "/b" * 25000)

    assert time.perf_counter() - started < 1.0


def test_a_bracketed_segment_is_part_of_the_path_name() -> None:
    criterion = "Update src/[id]/page.py"

    assert "src/[id]/page.py" in _extract_path_tokens(criterion).paths
    assert criterion_verdict(
        criterion,
        False,
        replace(EVIDENCE, changed_paths=("src/[id]/page.py",), recorded=JudgedCriteria(evidence=("src/[id]/page.py",))),
    ) == (
        True,
        RECORDED_MET_REASON,
    )
    assert criterion_verdict(criterion, False, replace(EVIDENCE, changed_paths=("src/id/page.py",)))[0] is False


@pytest.mark.parametrize(
    ("glob", "met"),
    [
        ("src/*.py", True),
        ("**/test_*.py", True),
        ("src/*/missing.py", False),
        ("*.json", False),
        ("config/?.yaml", False),
        ("./src/*.py", True),
        ("../src/*.py", True),
        (".src/*.py", False),
    ],
)
def test_a_glob_is_proven_only_when_a_changed_path_matches_it(glob: str, met: bool) -> None:
    met_actual, reason = criterion_verdict(f"Files matching {glob} stay sorted", False, EVIDENCE)

    assert met_actual is met
    assert met or reason.startswith(f"{OPEN_FOR_PERSON_REASON}: ")
    assert glob in _extract_path_tokens(f"Files matching {glob}").globs


def test_brackets_inside_a_glob_match_only_a_literal_segment() -> None:
    criterion = "Files matching src/[ab]*.py stay sorted"

    assert criterion_verdict(criterion, False, replace(EVIDENCE, changed_paths=("src/a.py",)))[0] is False
    assert criterion_verdict(
        criterion,
        False,
        replace(EVIDENCE, changed_paths=("src/[ab]x.py",), recorded=JudgedCriteria(evidence=("src/[ab]x.py",))),
    ) == (
        True,
        RECORDED_MET_REASON,
    )


def test_a_reused_path_exemption_never_applies_to_a_glob() -> None:
    criterion = "Gate reuses src/*_gate.py"

    assert criterion_verdict(criterion, False, EVIDENCE)[0] is False


def _git(repo: Path, *args: str) -> str:
    identity = ["-c", "user.name=t", "-c", "user.email=t@example.com"]
    done = subprocess.run(["git", *identity, *args], cwd=repo, capture_output=True, text=True, check=True)
    return done.stdout.strip()


def _commit_file(repo: Path, path: str, text: str) -> str:
    (repo / path).parent.mkdir(parents=True, exist_ok=True)
    (repo / path).write_text(text, encoding="utf-8")
    _git(repo, "add", path)
    _git(repo, "commit", "-q", "-m", path)
    return _git(repo, "rev-parse", "HEAD")


def test_a_record_carries_over_a_mechanical_target_merge_but_not_a_code_change(tmp_path: Path) -> None:
    _git(tmp_path, "init", "-q", "-b", "main")
    _commit_file(tmp_path, "README.txt", "base\n")
    _git(tmp_path, "checkout", "-q", "-b", "feature-x")
    checked = _commit_file(tmp_path, "src/feature.py", "print('meets it')\n")
    _git(tmp_path, "checkout", "-q", "main")
    _git(tmp_path, "update-ref", "refs/remotes/origin/main", _commit_file(tmp_path, "src/other.py", "landed\n"))
    _git(tmp_path, "checkout", "-q", "feature-x")
    _git(tmp_path, "merge", "-q", "--no-edit", "main")
    merged = _git(tmp_path, "rev-parse", "HEAD")
    changed = _commit_file(tmp_path, "src/feature.py", "print('changed after the check')\n")
    asked = ["Update `src/feature.py`"]
    ctx = with_review_record(_make_context(tmp_path), acceptance_record(checked, asked, judged(asked)))

    carried = recorded_verdicts(ctx, str(tmp_path), merged, asked)
    stale = recorded_verdicts(ctx, str(tmp_path), changed, asked)

    assert carried.missing_cause is None and list(carried.by_criterion) == ["Update src/feature.py"]
    assert stale.missing_cause is not None and not stale.by_criterion


def test_the_gate_finds_a_deleted_test_on_the_reviewed_pull_request_base(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "release-repo"
    _git(tmp_path, "init", "-q", "-b", "main", str(repo))
    _commit_file(repo, "README.txt", "base\n")
    _git(repo, "checkout", "-q", "-b", "release")
    _commit_file(repo, "tests/test_old.py", "def test_old():\n    assert True\n")
    _git(repo, "checkout", "-q", "-b", "feature-x")
    _git(repo, "rm", "-q", "tests/test_old.py")
    head = _commit_file(repo, "src/feature.py", "x = 1\n")
    criterion = "The old check is gone"
    verdict = CriterionVerdict(criterion, MET, "deleted", evidence=("tests/test_old.py::test_old",))
    gh = HeadFakeGh(head, issue_body=f"- [ ] {criterion}\n")
    gh.changed_paths = [CALIBRATION_PATH, "src/feature.py", "tests/test_old.py"]
    context = _recorded_context(tmp_path, head, [verdict])
    context.stage_results[FlowStage.REVIEW.value].payload["consensus"]["base_branch"] = "release"

    _exit_code, state = _gate(monkeypatch, repo, gh, context)

    boxes = state["acceptance_verification"]["boxes"]
    assert [(box["met"], box["reason"]) for box in boxes] == [(True, RECORDED_MET_REASON)]


@pytest.mark.usefixtures("asked_criteria_recorded_met")
@pytest.mark.parametrize(
    ("card_state", "card_box", "met"),
    [
        (("CLOSED", "COMPLETED"), "- [x] Update `src/feature.py`", True),
        (("CLOSED", "NOT_PLANNED"), "- [x] Update `src/feature.py`", False),
        (("OPEN", ""), "- [x] Update `src/feature.py`", False),
        (("CLOSED", "COMPLETED"), "- [ ] Update `src/feature.py`", False),
        (("CLOSED", "COMPLETED"), "- [x] Update `src/other.py`", False),
    ],
)
def test_a_sliced_criterion_is_met_only_when_its_closed_slice_card_holds_it_ticked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, card_state: tuple[str, str], card_box: str, met: bool
) -> None:
    state, state_reason = card_state
    gh = RecordingGh(issue_body="- [ ] Update `src/feature.py` (slice: #11)\n")
    gh.slice_cards["11"] = {
        "state": state,
        "stateReason": state_reason,
        "body": f"## Acceptance\n{card_box}\n",
        "comments": [],
    }
    _wire_gate(monkeypatch, gh)
    ctx = _make_context(tmp_path)
    ctx.intent_data["acceptance_criteria"] = ["Update src/feature.py."]
    result: dict[str, Any] = {}

    assert apply_terminal_gate(ctx, 0, result) == 0

    assert ["gh", "issue", "view", "11", "--json", "state,stateReason,body,comments"] in gh.calls
    assert ("- [x] Update `src/feature.py` (slice: #11)\n" in gh.issue_body) is met
    state_file = json.loads(Path(result["state_file"]).read_text(encoding="utf-8"))
    assert [(box["met"], box["reason"]) for box in state_file["acceptance_verification"]["boxes"]] == [
        (met, "delivered by its slice card: #11"),
    ]
