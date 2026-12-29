from __future__ import annotations

import json
import subprocess
import time
from collections.abc import Callable
from functools import partial
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor.acceptance_contract import (
    MET,
    NOT_SHOWN_BY_DIFF,
    UNMET,
    CriterionVerdict,
    acceptance_record,
    acceptance_record_reusable,
    normalised_criterion,
)
from sandbox_executor.flow.criterion_evidence import (
    UNTICKED_WITHOUT_NEW_EVIDENCE_REASON,
    AskedIssueState,
    HeadEvalContext,
    bare_test_nodes,
    changed_paths_at_head,
    cited_test_exists,
    deleted_or_renamed_at_head,
    earlier_met_rows,
    earlier_resolution_body,
    exists_at_head,
    file_exists_at_head,
    read_earlier_reports,
    resolution_marker,
    tracked_paths_at_head,
)
from sandbox_executor.flow.review.acceptance_check import evaluate_record_at_head
from sandbox_executor.flow.review.acceptance_gate_rules import (
    NAMED_FILE_NOT_IN_DIFF_REASON,
    RECORDED_MET_REASON,
    SLICED_REASON,
    PullRequestEvidence,
    evaluate_boxes,
)
from sandbox_executor.flow.review.acceptance_verdict import (
    CI_DECIDED_NOT_GREEN_REASON,
    EMPTY_EVIDENCE_REASON,
    MISSING_EVIDENCE_REASON,
    MISSING_TEST_REASON,
    decide_not_shown_verdict,
    evidence_item_exists_at_head,
    is_ci_passing_criterion,
    path_matches_changed,
    repeats_earlier_met_report,
    validate_met_evidence,
)

from tests.repo_templates import shared_template


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True)
    return proc.stdout.strip()


def _build_evidence_repo(root: Path) -> str:
    repo = root / "repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test")
    (repo / "src").mkdir()
    (repo / "tests").mkdir()
    (repo / "src" / "keep.py").write_text("VALUE = 1\n", encoding="utf-8")
    (repo / "src" / "old.py").write_text("OLD = 1\n", encoding="utf-8")
    (repo / "src" / "rename_me.py").write_text("R = 1\n", encoding="utf-8")
    (repo / "tests" / "test_deleted.py").write_text("def test_deleted_file():\n    assert True\n", encoding="utf-8")
    (repo / "tests" / "test_before.py").write_text("def test_in_renamed_file():\n    assert True\n", encoding="utf-8")
    (repo / "tests" / "test_kept.py").write_text(
        "def test_kept():\n    assert True\n\n\ndef test_dropped_case():\n    assert True\n", encoding="utf-8"
    )
    (repo / "tests" / "test_untouched.py").write_text("def test_untouched():\n    assert True\n", encoding="utf-8")
    (repo / "app" / "tests" / "flow").mkdir(parents=True)
    (repo / "app" / "tests" / "unit").mkdir()
    (repo / "app" / "tests" / "unit" / "test_Stable.py").write_text(
        "def test_stable():\n    assert True\n", encoding="utf-8"
    )
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "base")

    _git(repo, "checkout", "-b", "feature")
    (repo / "src" / "feature.py").write_text("def run():\n    return 1\n", encoding="utf-8")
    (repo / "src" / "old.py").unlink()
    _git(repo, "mv", "src/rename_me.py", "src/renamed.py")
    (repo / "tests" / "test_deleted.py").unlink()
    (repo / "app" / "tests" / "flow" / "test_Nested.py").write_text(
        "def test_nested():\n    assert True\n", encoding="utf-8"
    )
    _git(repo, "mv", "tests/test_before.py", "tests/test_after.py")
    (repo / "tests" / "test_kept.py").write_text("def test_kept():\n    assert True\n", encoding="utf-8")
    (repo / "tests" / "test_feature.py").write_text(
        "class TestSuite:\n"
        "    def test_in_class(self):\n"
        "        assert True\n\n"
        "def test_feature_runs():\n"
        "    assert True\n\n"
        "async def test_async_runs():\n"
        "    assert True\n",
        encoding="utf-8",
    )
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "feature")
    return _git(repo, "rev-parse", "HEAD")


@pytest.fixture(scope="session")
def evidence_repo(tmp_path_factory: pytest.TempPathFactory, hermetic_git_config: str) -> tuple[Path, str]:
    root, head = shared_template(tmp_path_factory, "criterion-evidence-repo", _build_evidence_repo)
    return root / "repo", head


def _evidence_check(repo: Path, head: str) -> Callable[[str], bool]:
    return partial(
        evidence_item_exists_at_head,
        changed_paths=changed_paths_at_head(str(repo), "main", head) or (),
        deleted_or_renamed_paths=deleted_or_renamed_at_head(str(repo), "main", head) or (),
        file_exists_at_head=partial(file_exists_at_head, str(repo), head),
        test_exists_at_head=partial(cited_test_exists, str(repo), "main", head),
    )


def _repeats_earlier(evidence_repo: tuple[Path, str], earlier_item: str, cited: tuple[str, ...]) -> bool:
    repo, head = evidence_repo
    return repeats_earlier_met_report(
        "Feature works",
        cited,
        {"Feature works": [earlier_item]},
        evidence_exists_at_head=_evidence_check(repo, head),
        bare_test_nodes=partial(bare_test_nodes, str(repo), "main", head),
    )


def test_evidence_item_and_validate_met_evidence(evidence_repo: tuple[Path, str]) -> None:
    repo, head = evidence_repo
    changed = changed_paths_at_head(str(repo), "main", head)
    deleted_or_renamed = deleted_or_renamed_at_head(str(repo), "main", head)
    check = _evidence_check(repo, head)

    assert "src/feature.py" in changed
    assert "src/old.py" in deleted_or_renamed
    assert "src/rename_me.py" in deleted_or_renamed
    assert check("src/feature.py")
    assert check("./src/feature.py:1-2")
    assert check("src/keep.py")
    assert check("src/old.py")
    assert check("src/rename_me.py")
    assert check("tests/test_feature.py::test_feature_runs")
    assert check("tests/test_feature.py::test_async_runs")
    assert check("tests/test_feature.py::TestSuite::test_in_class[case1]")
    assert check("test_feature_runs")
    assert check("TestSuite::test_in_class")

    assert not check("")
    assert not check("src")
    assert not check("tests/")
    assert not check("src/missing.py")
    assert not check("tests/test_nothing.py::test_nothing")
    assert not check("tests/test_feature.py::test_not_defined")
    assert not check("test_does_not_exist_anywhere")
    assert not check("all tests pass")

    path_exists = partial(exists_at_head, str(repo), head)
    empty = CriterionVerdict("c", MET, "ok", evidence=())
    ok_empty, reason_empty = validate_met_evidence(
        empty,
        evidence_exists_at_head=check,
        path_exists_at_head=path_exists,
    )
    assert not ok_empty
    assert reason_empty == EMPTY_EVIDENCE_REASON

    only_run_only = CriterionVerdict("c", MET, "ok", evidence=(), run_only_paths=("src/keep.py",))
    assert validate_met_evidence(only_run_only, evidence_exists_at_head=check, path_exists_at_head=path_exists) == (
        False,
        EMPTY_EVIDENCE_REASON,
    )
    missing_run_only = CriterionVerdict("c", MET, "ok", evidence=("src/keep.py",), run_only_paths=("src/missing.py",))
    assert validate_met_evidence(missing_run_only, evidence_exists_at_head=check, path_exists_at_head=path_exists) == (
        False,
        f"{MISSING_EVIDENCE_REASON}: src/missing.py",
    )

    missing = CriterionVerdict("c", MET, "ok", evidence=("tests/test_nothing.py::test_nothing",))
    ok_missing, reason_missing = validate_met_evidence(
        missing,
        evidence_exists_at_head=check,
        path_exists_at_head=path_exists,
    )
    assert not ok_missing
    assert MISSING_EVIDENCE_REASON in reason_missing
    assert "tests/test_nothing.py::test_nothing" in reason_missing

    valid = CriterionVerdict("c", MET, "ok", evidence=("src/feature.py", "tests/test_feature.py::test_feature_runs"))
    ok_valid, reason_valid = validate_met_evidence(
        valid,
        evidence_exists_at_head=check,
        path_exists_at_head=path_exists,
    )
    assert ok_valid
    assert reason_valid == ""


@pytest.mark.parametrize(
    ("item", "accepted"),
    [
        ("tests/test_deleted.py::test_deleted_file", True),
        ("test_deleted_file", True),
        ("tests/test_before.py::test_in_renamed_file", True),
        ("tests/test_after.py::test_in_renamed_file", True),
        ("tests/test_kept.py::test_dropped_case", True),
        ("tests/test_deleted.py::test_invented", False),
        ("tests/test_before.py::test_invented", False),
        ("test_invented", False),
    ],
)
def test_a_test_the_change_deletes_or_renames_is_evidence_and_an_invented_one_is_not(
    evidence_repo: tuple[Path, str], item: str, accepted: bool
) -> None:
    repo, head = evidence_repo

    assert _evidence_check(repo, head)(item) is accepted


def test_a_test_missing_at_the_head_is_no_evidence_when_the_base_is_unreadable(evidence_repo: tuple[Path, str]) -> None:
    repo, head = evidence_repo

    assert cited_test_exists(str(repo), "main", head, "test_deleted_file")
    assert not cited_test_exists(str(repo), "no-such-branch", head, "test_deleted_file")
    assert cited_test_exists(str(repo), "no-such-branch", head, "test_feature_runs")


def test_repeats_earlier_met_report_rejects_invented_test_and_accepts_existing(evidence_repo: tuple[Path, str]) -> None:
    assert _repeats_earlier(evidence_repo, "src/feature.py", ("src/feature.py", "test_does_not_exist_anywhere"))
    assert not _repeats_earlier(
        evidence_repo, "src/feature.py", ("src/feature.py", "tests/test_feature.py::test_feature_runs")
    )


@pytest.mark.parametrize(
    ("earlier_item", "respelled"),
    [
        ("src/feature.py", "src/feature.py:1-2"),
        ("src/feature.py", "./src/feature.py"),
        ("src/feature.py", "src/./feature.py:2"),
        ("./src/feature.py:1", "src/feature.py"),
        ("tests/test_feature.py::test_feature_runs", "./tests/test_feature.py::test_feature_runs"),
        ("test_feature_runs", "test_feature_runs[case]"),
        ("test_feature_runs", "tests/test_feature.py::test_feature_runs"),
        ("tests/test_feature.py::test_feature_runs", "test_feature_runs"),
        ("test_in_class", "tests/test_feature.py::TestSuite::test_in_class[case]"),
        ("tests/test_feature.py::TestSuite::test_in_class", "TestSuite::test_in_class"),
        ("tests/test_feature.py::test_feature_runs", "tests/test_feature.py"),
        ("tests/test_feature.py::TestSuite::test_in_class[case]", "./tests/test_feature.py:3"),
        ("tests/test_feature.py::TestSuite::test_in_class", "tests/test_feature.py::TestSuite"),
        ("test_feature_runs", "tests/test_feature.py"),
        ("test_feature_runs[case]", "./tests/test_feature.py:9"),
        ("./test_feature_runs", "tests/test_feature.py"),
        ("./TestSuite::test_in_class", "tests/test_feature.py::TestSuite"),
        ("test_in_class", "tests/test_feature.py"),
        ("test_in_class", "tests/test_feature.py::TestSuite"),
        ("TestSuite::test_in_class", "tests/test_feature.py"),
        ("TestSuite::test_in_class", "tests/test_feature.py::TestSuite"),
        ("test_deleted_file", "tests/test_deleted.py"),
        ("test_in_renamed_file", "tests/test_before.py"),
        ("test_in_renamed_file", "tests/test_after.py"),
    ],
)
def test_a_respelled_earlier_item_is_not_new_evidence(
    evidence_repo: tuple[Path, str], earlier_item: str, respelled: str
) -> None:
    repo, head = evidence_repo

    assert _evidence_check(repo, head)(respelled)
    assert _repeats_earlier(evidence_repo, earlier_item, (respelled,))
    assert not _repeats_earlier(evidence_repo, earlier_item, (respelled, "src/keep.py:1"))


@pytest.mark.parametrize(
    ("earlier_item", "unproven"),
    [
        ("tests/test_feature.py", "tests/test_feature.py::test_feature_runs"),
        ("tests/test_feature.py::TestSuite", "tests/test_feature.py::TestSuite::test_in_class"),
        ("tests/test_feature.py::test_feature_runs", "tests/test_feature.py::TestSuite"),
        ("test_feature_runs", "tests/test_feature.py::TestSuite"),
        ("test_feature_runs", "tests/test_feature.py::test_async_runs"),
        ("test_feature_runs", "tests/test_untouched.py"),
        ("TestSuite::test_in_class", "tests/test_feature.py::test_feature_runs"),
    ],
)
def test_a_test_or_file_the_earlier_item_does_not_prove_is_new_evidence(
    evidence_repo: tuple[Path, str], earlier_item: str, unproven: str
) -> None:
    assert not _repeats_earlier(evidence_repo, earlier_item, (unproven,))


@pytest.mark.parametrize(
    ("cited", "unmet"),
    [
        ("tests/test_feature.py", (("Feature works", UNTICKED_WITHOUT_NEW_EVIDENCE_REASON),)),
        ("tests/test_feature.py::test_async_runs", ()),
    ],
)
def test_the_review_loop_holds_a_box_whose_earlier_bare_test_name_is_in_the_cited_file(
    evidence_repo: tuple[Path, str], cited: str, unmet: tuple[tuple[str, str], ...]
) -> None:
    repo, head = evidence_repo
    box = {"source": "body", "comment_id": None, "line_index": 0, "checked": False, "text": "Feature works"}
    asked = AskedIssueState((box,), {"Feature works": ["test_feature_runs"]}, ())
    record = acceptance_record(head, ["Feature works"], [CriterionVerdict("Feature works", MET, "ok", (cited,))])

    outcome = evaluate_record_at_head(record, asked, HeadEvalContext(str(repo), "main", head, ci_green=True))

    assert outcome.unmet == unmet


def test_tracked_paths_are_those_of_the_head_and_none_for_an_unreadable_head(evidence_repo: tuple[Path, str]) -> None:
    repo, head = evidence_repo

    tracked = tracked_paths_at_head(str(repo), head)

    assert "app/tests/unit/test_Stable.py" in tracked
    assert "src/old.py" not in tracked
    assert tracked_paths_at_head(str(repo / "app"), head) == tracked
    assert tracked_paths_at_head(str(repo), "0" * 40) == ()
    assert tracked_paths_at_head(str(repo), f"-{head}") == ()


def test_a_cited_test_in_a_file_that_is_not_utf8_is_missing_evidence(tmp_path: Path) -> None:
    _git(tmp_path, "init", "-q", "-b", "main")
    legacy = "# na\u00efve\ndef test_legacy():\n    assert True\n".encode("latin-1")
    (tmp_path / "test_legacy.py").write_bytes(legacy)
    _git(tmp_path, "add", ".")
    _git(tmp_path, "-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-q", "-m", "base")
    head = _git(tmp_path, "rev-parse", "HEAD")

    assert not cited_test_exists(str(tmp_path), "main", head, "test_legacy.py::test_legacy")
    assert not cited_test_exists(str(tmp_path), "main", head, "test_legacy")
    assert file_exists_at_head(str(tmp_path), head, "test_legacy.py")


def test_changed_deleted_and_renamed_paths_are_read_as_git_stores_them(tmp_path: Path) -> None:
    identity = ("-c", "user.name=t", "-c", "user.email=t@example.com")
    _git(tmp_path, "init", "-q", "-b", "main")
    (tmp_path / "gel\u00f6scht.md").write_text("removed later\n", encoding="utf-8")
    (tmp_path / "\u00fcber.md").write_text("moved later, with its own text\n", encoding="utf-8")
    _git(tmp_path, "add", ".")
    _git(tmp_path, *identity, "commit", "-q", "-m", "base")
    _git(tmp_path, "checkout", "-q", "-b", "feature")
    _git(tmp_path, "rm", "-q", "gel\u00f6scht.md")
    _git(tmp_path, "mv", "\u00fcber.md", "umbenannt \u00fc.md")
    _git(tmp_path, *identity, "commit", "-q", "-m", "feature")
    head = _git(tmp_path, "rev-parse", "HEAD")

    removed = deleted_or_renamed_at_head(str(tmp_path), "main", head)

    assert set(removed or ()) == {"gel\u00f6scht.md", "\u00fcber.md", "umbenannt \u00fc.md"}
    assert set(changed_paths_at_head(str(tmp_path), "main", head) or ()) == {
        "gel\u00f6scht.md",
        "umbenannt \u00fc.md",
    }
    assert _evidence_check(tmp_path, head)("gel\u00f6scht.md")


@pytest.mark.parametrize(
    ("named", "changed", "matches"),
    [
        (".github/workflows/ci.yml", ".github/workflows/ci.yml", True),
        ("./.github/workflows/ci.yml", ".github/workflows/ci.yml", True),
        (".github/", ".github/workflows/ci.yml", True),
        (".pre-commit-config.yaml", ".pre-commit-config.yaml", True),
        (".github/workflows/ci.yml", "github/workflows/ci.yml", False),
        ("./src/feature.py", "src/feature.py", True),
        ("/src/feature.py", "src/feature.py", True),
        ("../src/feature.py", "src/feature.py", True),
        ("../../src/", "src/feature.py", True),
        ("./", "src/feature.py", False),
    ],
)
def test_a_named_path_keeps_the_dot_of_its_first_directory(named: str, changed: str, matches: bool) -> None:
    assert path_matches_changed(named, [changed]) is matches


def test_an_unreadable_diff_is_not_reported_as_an_empty_one(evidence_repo: tuple[Path, str]) -> None:
    repo, head = evidence_repo

    assert changed_paths_at_head(str(repo), "no-such-branch", head) is None
    assert deleted_or_renamed_at_head(str(repo), "no-such-branch", head) is None
    assert changed_paths_at_head(str(repo), "feature", head) == ()
    assert deleted_or_renamed_at_head(str(repo), "feature", head) == ()


def test_earlier_met_rows_reads_legacy_comments() -> None:
    marker = resolution_marker("42")
    body = (
        "**Acceptance criteria partially met** — verified against PR #42 at head `abc1234`.\n\n"
        "- met: Feature works (evidence: src/feature.py)\n"
        f"- unmet: Held box ({UNTICKED_WITHOUT_NEW_EVIDENCE_REASON}; evidence: src/old.py)\n\n"
        f"{marker}\n"
    )
    issue_data = {"comments": [{"body": body}]}
    assert earlier_resolution_body(issue_data, "42") == body
    assert earlier_met_rows(body) == {"Feature works": ["src/feature.py"]}
    assert earlier_met_rows(body, with_held=True) == {
        "Feature works": ["src/feature.py"],
        "Held box": ["src/old.py"],
    }


def _engine_report(pr_number: str, order: int, **sections: dict[str, list[str]]) -> dict[str, str]:
    payload = json.dumps({"order": order, **sections})
    return {"body": f"<!-- holon-acceptance-evidence:{payload} -->\n{resolution_marker(pr_number)}"}


@pytest.mark.parametrize("own_pr", ["7", "42", "99"])
def test_earlier_reports_of_every_pull_request_are_read_in_report_order(own_pr: str) -> None:
    met_then_cleared = _engine_report("42", 2, cleared={"Feature works": ["src/feature.py"]})
    issue = {
        "comments": [
            met_then_cleared,
            _engine_report("7", 1, met={"Feature works": ["src/feature.py"], "Docs name it": ["docs/usage.md"]}),
            {"body": '<!-- holon-acceptance-evidence:{"order": 9, "met": {"Quoted": ["src/q.py"]}} -->'},
        ]
    }

    earlier = read_earlier_reports(issue, own_pr, ("Feature works", "Docs name it"))

    assert earlier.met == {"Docs name it": ["docs/usage.md"]}
    assert earlier.cleared == {"Feature works": ["src/feature.py"]}
    assert earlier.engine_ticks == {"Docs name it": ["docs/usage.md"]}


def test_a_report_of_another_pull_request_on_a_criterion_of_another_intent_is_not_read() -> None:
    issue = {"comments": [_engine_report("7", 1, met={"Write the release notes": ["docs/notes.md"]})]}

    assert read_earlier_reports(issue, "42", ("Feature works",)).met == {}
    assert read_earlier_reports(issue, "7", ("Feature works",)).met == {"Write the release notes": ["docs/notes.md"]}


def test_acceptance_record_reusable_rejects_legacy_met_without_evidence_key() -> None:
    legacy_record = {
        "head_sha": "abc1234",
        "criteria": ["Feature works"],
        "verdicts": [{"criterion": "Feature works", "verdict": MET, "reason": "ok"}],
    }
    fresh_empty_record = {
        "head_sha": "abc1234",
        "criteria": ["Feature works"],
        "verdicts": [{"criterion": "Feature works", "verdict": MET, "reason": "ok", "evidence": []}],
    }
    assert not acceptance_record_reusable(legacy_record, ["Feature works"], "abc1234", lambda _a, _b: False)
    assert acceptance_record_reusable(fresh_empty_record, ["Feature works"], "abc1234", lambda _a, _b: False)


@pytest.mark.parametrize(
    ("criterion", "expected"),
    [
        ("`uv run pytest` passes", True),
        ("All tests pass", True),
        ("The lint task passes", True),
        ("CI checks pass", True),
        ("Tests and lint pass", True),
        ("`uv run task check` passes", True),
        ("`uv run pytest apps/sandbox-executor/tests/flow -q --maxfail=1` passes", True),
        ("`pytest tests/test_app.py::TestSuite::test_ok[case]` passes", True),
        ("`pytest -k resolver -n 4 tests` passes", True),
        ("`pytest -m 'not slow'` and ruff pass", True),
        ("uv run pytest apps/sandbox-executor/tests/flow/test_app.py passes", True),
        ("The full test suite passes", True),
        ("All tests must pass", True),
        ("Every existing test still passes", True),
        ("All unit and lint tasks pass cleanly via 'uv run pytest'.", True),
        ("All tests pass via 'uv run pytest', and 'uv run task lint' and 'uv run task lint-docs' pass.", True),
        ("All tests pass via 'uv run pytest -m \"not slow\"' and 'uv run task lint'.", True),
        ("All tests pass under uv run pytest and uv run task lint passes.", True),
        ("uv run pytest, uv run task lint and uv run task typecheck pass.", True),
        ("All tests pass with 'uv run pytest' and linting passes with zero errors.", True),
        ("Tests run with `uv run pytest`; CI green.", True),
        ("All tests pass. CI is green.", True),
        ("`uv run pytest tests/test_app.py`/`ruff` pass", True),
        ("All tests pass via 'uv run pytest tests/test_app.py'/'ruff'.", True),
        ("All tests pass via '`uv run pytest`'.", True),
        ("All tests pass via `'uv run pytest'`.", True),
        ('All tests pass via "`uv run pytest tests/test_app.py`" and "`ruff`".', True),
        ("The full `uv run pytest` suite, `ruff check`, `ruff format --check` and `mypy` pass.", True),
        ("All unit and integration tests pass cleanly with `uv run pytest` and linting passes.", True),
        ("CI tests pass", True),
        ("All CI tests are green.", True),
        ("All unit and CLI tests pass", True),
        ("All unit, CLI and flow tests pass cleanly via 'uv run pytest'.", True),
        ("All unit and CLI test suites pass cleanly via 'uv run pytest'.", True),
        ("All unit and CLI tests pass cleanly via 'uv run pytest' without regressions.", True),
        ("`uv run task lint && uv run pytest` pass", True),
        ("`uv run task lint` && `uv run pytest` pass", True),
        ("All tests pass via 'uv run pytest && uv run task lint'.", True),
        ("All tests in `apps/sandbox-executor` pass", True),
        ("`uv run pytest` in `apps/sandbox-executor` passes", True),
        ("`uv run pytest` passes in `apps/sandbox-executor`", True),
        ("All unit tests in apps/sandbox-executor pass via 'uv run pytest'.", True),
        ("All unit and flow tests in apps/sandbox-executor pass via 'uv run pytest'.", True),
        ("uv run pytest passes for the flow suites.", True),
        ("All tests pass via 'uv run pytest', and lint passes for the changed files.", True),
        ("All tests pass via 'uv run pytest', and ruff lint passes for the changed files.", True),
        ("All tests pass ('uv run pytest')", True),
        ("The test suite (`uv run pytest`) passes.", True),
        ("All tests pass (via 'uv run pytest', 'uv run task lint').", True),
        ("All tests pass: `uv run pytest` and `uv run task lint`.", True),
        ("All tests pass (uv run pytest) on the judged head, and CI is green.", True),
        ("CI passes on the judged head", True),
        ("CI is green on the final head of this pull request.", True),
        ("All CI checks pass for this PR", True),
        ("All CI checks on this PR pass.", True),
        ("All tests in CI pass", True),
        ("Unit tests, lint and docs lint pass", True),
        ("Unit tests, lint and docs lint all pass.", True),
        ("Tests, linting and formatting pass", True),
        ("The format check and the docs lint check pass", True),
        ("All existing tests continue to pass.", True),
        ("Every existing test continues to pass", True),
        ("The existing tests keep passing", True),
        ("Full uv run pytest and uv run task lint pass.", True),
        ("uv run pytest and uv run task lint both pass", True),
        ("`uv run pytest` and `uv run task lint` are both green.", True),
        ("Both uv run pytest and uv run task lint pass", True),
        ("All new and existing tests pass", True),
        ("All existing and new unit tests pass via 'uv run pytest'.", True),
        ("The new, updated and existing tests pass", True),
        ("All new tests and all existing tests pass", True),
        ("CI is green at the head SHA", True),
        ("CI is green on the PR head commit", True),
        ("CI is green at head", True),
        ("All CI checks at the head SHA of this PR have passed.", True),
        ("The CI checks of this pull request are all green", True),
        ("All unit and lint tasks pass cleanly via 'uv run pytest' and 'make lint'.", True),
        ("The new and existing cards both pass", False),
        ("New and existing pass", False),
        ("The new card passes", False),
        ("The code is new and existing tests pass", False),
        ("The tests and the parked card both pass", False),
        ("Both cards are green", False),
        ("CI is green at the head SHA of main", False),
        ("CI passes on an earlier head SHA", False),
        ("CI is green at the merged head commit", False),
        ("All tests pass via 'make release'.", False),
        ("All tests pass (see the parked card)", False),
        ("All tests pass ('uv run pytest' on the parked card)", False),
        ("All tests pass: the card is moved", False),
        ("All tests pass: pytest failures in the resolver are named", False),
        ("The parked card (uv run pytest) passes", False),
        ("CI passes on the head of main", False),
        ("CI passes on the merged head", False),
        ("CI passes on an earlier head", False),
        ("CI passes for this card", False),
        ("The docs pass", False),
        ("The format passes", False),
        ("Formatting of the card passes", False),
        ("The parked cards continue to pass", False),
        ("All unit and CLI pass", False),
        ("The CLI and lint pass", False),
        ("The CLI passes", False),
        ("The flow and the tests pass", False),
        ("The flow passes for the listed files", False),
        ("Tests in the resolver pass", False),
        ("All tests in apps/sandbox-executor and the card pass", False),
        ("uv run pytest passes for the parked card", False),
        ("uv run pytest passes on macOS", False),
        ("uv run task lint && the card is moved pass", False),
        ("CI green on main && all tests pass", False),
        ("uv run pytest and uv run task lint pass with self-explaining code.", False),
        ("The `uv run pytest` suite covers the resolver and `ruff check` passes.", False),
        ("All integration pass", False),
        ("All tests pass via 'uv run pytest tests/test_app.py'/'the parked card'.", False),
        ("All tests pass via '`the parked card`'.", False),
        ("Tests run with uv run pytest", False),
        ("Tests and lint", False),
        ("All tests pass via the parked card", False),
        ("All tests pass with errors", False),
        ("CI on the pull request passes uv run pytest", True),
        ("CI must not pass", False),
        ("No tests pass", False),
        ("All tests pass and the card is moved", False),
        ("All tests pass; the README names the flag", False),
        ("Unit tests cover the resolver; uv run pytest passes", False),
        ("CI green on main", False),
        ("All unit pass", False),
        ("Pytest failures in the resolver are never reported as passed", False),
        ("Pytest against staging passes", False),
        ("Pytest against the live staging deployment passes", False),
        ("Pytest runs on macOS are recorded as passed", False),
        ("Pytest -q against a parked card passes", False),
        ("`pytest --target=staging` passes", False),
        ("An interrupted re-run is never recorded as passed by CI", False),
        ("The card is marked Done only after its tests pass", False),
        ("On macOS a two hour sleep is recorded with its true length and the tests pass", False),
        ("Run a live smoke test against staging", False),
        ("Live smoke test passes", False),
        ("A parked card is never launched fresh; a test proves it", False),
    ],
)
def test_is_ci_passing_criterion_counterexamples(criterion: str, expected: bool) -> None:
    assert is_ci_passing_criterion(criterion) is expected
    met, reason = decide_not_shown_verdict(criterion, "needs runtime", ci_green=True)
    assert met is expected
    if expected:
        assert reason == MET
        assert decide_not_shown_verdict(criterion, "needs runtime", ci_green=False) == (
            False,
            CI_DECIDED_NOT_GREEN_REASON,
        )
    else:
        assert "open for a person" in reason


@pytest.mark.parametrize(
    "criterion",
    [
        " and ".join(["pytest"] * 40) + " maybe",
        " and ".join(["pytest"] * 40) + " maybe passes!",
        "pytest" + " and pytest" * 2000 + " ? passes",
        "all " * 2000 + "? passes",
        "pytest / " * 2000 + "? passes",
        "pytest tests/a.py / " * 2000 + "? passes",
        "tests pass via pytest" + " / pytest a/pytest" * 2000 + " ?",
        "pytest a" + " a" * 2000 + " ? passes",
        "pytest" + " tests/test_a.py::test_b[c]" * 2000 + " ? passes",
        "pytest" + " -k a -q --b=c tests/tests/tests" * 1000 + " ? passes",
        "pytest " + "tests/" * 2000 + "? passes",
        "tests pass via pytest" + " and tests pass via pytest" * 2000 + " ?",
        "tests pass via pytest" + " tests/test_a.py" * 2000 + " ?",
        "tests pass" + " in ci" * 2000 + " ?",
        "'uv run pytest " * 2000,
        "tests in tests" + "/tests" * 2000 + " ? passes",
        "tests in a/b / " * 2000 + "? passes",
        "ci tests / " * 2000 + "? passes",
        "tests pass" + " in tests/flow for the full flow suite" * 1000 + " ?",
        "unit, " * 2000 + "cli ? pass",
        "tests" + " && tests" * 2000 + " ? pass",
        "tests pass " + "(pytest " * 2000,
        "tests pass" + " (pytest)" * 2000 + " ?",
        "tests pass" + ": pytest" * 2000 + " ?",
        "tests pass" + " on the head of this pr" * 2000 + " ?",
        "tests" + " on this pr" * 2000 + " ? pass",
        "new and " * 2000 + "existing ? pass",
        "both " * 2000 + "? pass",
        "ci green at the head" + " sha" * 2000 + " ?",
        "tests pass" + " on the pr head commit of this pr" * 2000 + " ?",
    ],
    ids=[
        "no_predicate",
        "broken_predicate",
        "long_and",
        "long_qualifiers",
        "long_slashes",
        "long_slashes_after_paths",
        "long_slash_joined_tools",
        "long_words",
        "long_node_ids",
        "long_mixed_arguments",
        "long_path",
        "long_clauses",
        "long_tool_arguments",
        "long_predicate_tail",
        "long_unclosed_quotes",
        "long_subject_path",
        "long_slash_joined_subject_paths",
        "long_slash_joined_ci_tests",
        "long_predicate_scopes",
        "long_test_kinds",
        "long_ampersands",
        "long_unclosed_brackets",
        "long_bracketed_tools",
        "long_colons",
        "long_heads",
        "long_subject_scopes",
        "long_test_ages",
        "long_both",
        "long_head_nouns",
        "long_head_commits",
    ],
)
def test_a_long_near_miss_ci_criterion_is_rejected_promptly(criterion: str) -> None:
    started = time.perf_counter()

    assert is_ci_passing_criterion(criterion) is False
    assert time.perf_counter() - started < 2.0


def test_evaluate_boxes_enforces_general_rule_and_preserves_held_evidence(evidence_repo: tuple[Path, str]) -> None:
    repo, head = evidence_repo
    changed = changed_paths_at_head(str(repo), "main", head)
    deleted_or_renamed = deleted_or_renamed_at_head(str(repo), "main", head)

    def make_evidence(verdicts: list[CriterionVerdict], *, ci_green: bool = True) -> PullRequestEvidence:
        return PullRequestEvidence(
            changed_paths=changed,
            ci_green=ci_green,
            recorded={normalised_criterion(v.criterion): v for v in verdicts},
            path_exists_at_head=partial(exists_at_head, str(repo), head),
            file_exists_at_head=partial(file_exists_at_head, str(repo), head),
            cited_test_exists=partial(cited_test_exists, str(repo), "main", head),
            deleted_or_renamed_paths=deleted_or_renamed,
            slice_card_delivers=lambda _card, _c: True,
        )

    boxes = [
        {"source": "body", "comment_id": None, "line_index": 0, "checked": False, "text": "Empty evidence box"},
        {"source": "body", "comment_id": None, "line_index": 1, "checked": False, "text": "Missing test box"},
        {
            "source": "body",
            "comment_id": None,
            "line_index": 2,
            "checked": False,
            "text": "Add `src/missing.py` with the parser",
        },
        {"source": "body", "comment_id": None, "line_index": 3, "checked": False, "text": "Feature works"},
        {
            "source": "body",
            "comment_id": None,
            "line_index": 4,
            "checked": False,
            "text": "Delivered elsewhere (slice: #99)",
        },
    ]
    verdicts = [
        CriterionVerdict("Empty evidence box", MET, "ok", evidence=()),
        CriterionVerdict("Missing test box", MET, "ok", evidence=("tests/test_nothing.py::test_nothing",)),
        CriterionVerdict("Add `src/missing.py` with the parser", MET, "ok", evidence=("src/feature.py",)),
        CriterionVerdict("Feature works", MET, "ok", evidence=("src/feature.py",)),
    ]
    evaluated = evaluate_boxes(boxes, make_evidence(verdicts), {})
    assert evaluated[0]["met"] is False and evaluated[0]["reason"] == EMPTY_EVIDENCE_REASON
    assert evaluated[1]["met"] is False and MISSING_EVIDENCE_REASON in evaluated[1]["reason"]
    assert evaluated[2]["met"] is False and NAMED_FILE_NOT_IN_DIFF_REASON in evaluated[2]["reason"]
    assert evaluated[3]["met"] is True and evaluated[3]["reason"] == RECORDED_MET_REASON
    assert evaluated[4]["met"] is True and SLICED_REASON in evaluated[4]["reason"]

    earlier = {"Feature works": ["src/feature.py"]}
    intervening = evaluate_boxes(
        [boxes[3]],
        make_evidence([CriterionVerdict("Feature works", UNMET, "broken", evidence=())]),
        earlier,
    )
    assert intervening[0]["met"] is False
    assert intervening[0]["held_evidence"] == ("src/feature.py",)

    held_after_intervening = evaluate_boxes(
        [boxes[3]],
        make_evidence([CriterionVerdict("Feature works", MET, "ok", evidence=("src/feature.py",))]),
        {"Feature works": list(intervening[0]["held_evidence"])},
    )
    assert held_after_intervening[0]["met"] is False
    assert held_after_intervening[0]["reason"] == UNTICKED_WITHOUT_NEW_EVIDENCE_REASON
    assert held_after_intervening[0]["held_evidence"] == ("src/feature.py",)


def _evaluated_under_green_ci(evidence_repo: tuple[Path, str], criterion: str, judged: str) -> dict[str, Any]:
    repo, head = evidence_repo
    evidence = PullRequestEvidence(
        changed_paths=changed_paths_at_head(str(repo), "main", head) or (),
        ci_green=True,
        recorded={normalised_criterion(criterion): CriterionVerdict(criterion, judged, "not in the diff")},
        path_exists_at_head=partial(exists_at_head, str(repo), head),
        file_exists_at_head=partial(file_exists_at_head, str(repo), head),
        tracked_paths_at_head=partial(tracked_paths_at_head, str(repo), head),
        cited_test_exists=partial(cited_test_exists, str(repo), "main", head),
        deleted_or_renamed_paths=deleted_or_renamed_at_head(str(repo), "main", head) or (),
    )
    box = {"source": "body", "comment_id": None, "line_index": 0, "checked": False, "text": criterion}
    (evaluated,) = evaluate_boxes([box], evidence, {})
    return evaluated


@pytest.mark.parametrize("judged", [MET, UNMET, NOT_SHOWN_BY_DIFF])
@pytest.mark.parametrize(
    "wording",
    [
        "{} passes.",
        "`{}` passes.",
        "All tests pass via '{}'.",
        'All tests pass via "{}", and CI is green.',
        "All tests pass via `{}`; CI is green.",
        "All tests pass via {}. CI is green.",
        "`{}`/`ruff` pass.",
        "All tests pass via '{}'/'ruff'.",
        "All tests pass via '`{}`'.",
    ],
)
@pytest.mark.parametrize(
    ("arguments", "missing"),
    [
        ("tests/test_untouched.py", None),
        ("./tests/test_untouched.py::test_untouched[case]", None),
        ("-q --maxfail=1 -n 4 tests/test_untouched.py tests/", None),
        ("tests", None),
        ("./", None),
        ("tests/test_deleted.py", None),
        ("tests/test_before.py::test_in_renamed_file", None),
        ("tests/test_kept.py::test_dropped_case", None),
        ("tests/flow", None),
        ("tests/flow/test_Nested.py", None),
        ("tests/flow/test_Nested.py::test_nested", None),
        ("tests/flow/test_Nested.py::test_absent", "tests/flow/test_Nested.py::test_absent"),
        ("tests/unit", None),
        ("tests/unit/test_Stable.py", None),
        ("../tests/unit/test_Stable.py", None),
        ("test_Stable.py", None),
        ("tests/unit/test_Stable.py::test_stable", None),
        ("tests/unit/test_Stable.py::test_absent", "tests/unit/test_Stable.py::test_absent"),
        ("ests/unit/test_Stable.py", "ests/unit/test_Stable.py"),
        ("test_absent.py", "test_absent.py"),
        ("tests/test_absent.py", "tests/test_absent.py"),
        ("tests/test_untouched.py tests/test_absent.py", "tests/test_absent.py"),
        ("tests/test_untouched.py::test_absent", "tests/test_untouched.py::test_absent"),
        ("tests/absent/", "tests/absent/"),
    ],
)
def test_ci_only_criterion_is_met_by_green_ci_only_when_each_test_it_names_exists(
    evidence_repo: tuple[Path, str], judged: str, wording: str, arguments: str, missing: str | None
) -> None:
    criterion = wording.format(f"uv run pytest {arguments}")

    evaluated = _evaluated_under_green_ci(evidence_repo, criterion, judged)

    expected = (True, RECORDED_MET_REASON) if missing is None else (False, f"{MISSING_TEST_REASON}: {missing}")
    assert (evaluated["met"], evaluated["reason"]) == expected


@pytest.mark.parametrize(
    "wording",
    [
        "All tests in {} pass.",
        "All tests in `{}` pass via 'uv run pytest'.",
        "`uv run pytest` passes in {}, and CI is green.",
        "All tests pass ('uv run pytest {}').",
        "All tests pass: `uv run pytest {}`.",
    ],
)
@pytest.mark.parametrize(
    ("path", "exists"),
    [
        ("tests/unit", True),
        ("tests/flow/test_Nested.py", True),
        ("test_Stable.py", True),
        ("tests/absent", False),
        ("tests/unit/test_absent.py", False),
    ],
)
def test_a_path_scoping_a_ci_only_criterion_must_exist(
    evidence_repo: tuple[Path, str], wording: str, path: str, exists: bool
) -> None:
    evaluated = _evaluated_under_green_ci(evidence_repo, wording.format(path), NOT_SHOWN_BY_DIFF)

    expected = (True, RECORDED_MET_REASON) if exists else (False, f"{MISSING_TEST_REASON}: {path}")
    assert (evaluated["met"], evaluated["reason"]) == expected


@pytest.mark.parametrize(
    ("judged", "ci_green", "expected"),
    [
        (MET, True, (True, RECORDED_MET_REASON)),
        (MET, False, (False, CI_DECIDED_NOT_GREEN_REASON)),
        (NOT_SHOWN_BY_DIFF, True, (True, RECORDED_MET_REASON)),
        (NOT_SHOWN_BY_DIFF, False, (False, CI_DECIDED_NOT_GREEN_REASON)),
        (UNMET, True, (True, RECORDED_MET_REASON)),
        (UNMET, False, (False, CI_DECIDED_NOT_GREEN_REASON)),
    ],
)
def test_criterion_asking_only_that_tests_pass_is_decided_by_ci_and_needs_no_cited_evidence(
    judged: str, ci_green: bool, expected: tuple[bool, str]
) -> None:
    asks_only_for_passing_tests = "All tests pass"
    asks_for_behaviour = "The card is marked Done only after its tests pass"
    verdicts = [
        CriterionVerdict(asks_only_for_passing_tests, judged, "the test files were deleted"),
        CriterionVerdict(asks_for_behaviour, MET, "ok"),
    ]
    evidence = PullRequestEvidence(
        changed_paths=("src/feature.py",),
        ci_green=ci_green,
        recorded={normalised_criterion(v.criterion): v for v in verdicts},
    )
    boxes = [
        {"source": "body", "comment_id": None, "line_index": index, "checked": False, "text": verdict.criterion}
        for index, verdict in enumerate(verdicts)
    ]

    only_tests, behaviour = evaluate_boxes(boxes, evidence, {})

    assert (only_tests["met"], only_tests["reason"]) == expected
    assert behaviour["met"] is False
    assert behaviour["reason"] == (EMPTY_EVIDENCE_REASON if ci_green else CI_DECIDED_NOT_GREEN_REASON)
