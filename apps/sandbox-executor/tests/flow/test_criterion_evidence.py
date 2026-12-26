from __future__ import annotations

import subprocess
from functools import partial
from pathlib import Path

from sandbox_executor.acceptance_contract import (
    MET,
    CriterionVerdict,
    acceptance_record_reusable,
)
from sandbox_executor.flow.criterion_evidence import (
    EMPTY_EVIDENCE_REASON,
    MISSING_EVIDENCE_REASON,
    UNTICKED_WITHOUT_NEW_EVIDENCE_REASON,
    changed_paths_at_head,
    deleted_or_renamed_at_head,
    earlier_met_rows,
    earlier_resolution_body,
    evidence_item_exists_at_head,
    exists_at_head,
    repeats_earlier_met_report,
    resolution_marker,
    validate_met_evidence,
)
from sandbox_executor.flow.criterion_evidence import (
    test_exists_at_head as check_test_exists_at_head,
)


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True)
    return proc.stdout.strip()


def _init_repo(tmp_path: Path) -> tuple[Path, str]:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test")
    (repo / "src").mkdir()
    (repo / "tests").mkdir()
    (repo / "src" / "keep.py").write_text("VALUE = 1\n", encoding="utf-8")
    (repo / "src" / "old.py").write_text("OLD = 1\n", encoding="utf-8")
    (repo / "src" / "rename_me.py").write_text("R = 1\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "base")

    _git(repo, "checkout", "-b", "feature")
    (repo / "src" / "feature.py").write_text("def run():\n    return 1\n", encoding="utf-8")
    (repo / "src" / "old.py").unlink()
    _git(repo, "mv", "src/rename_me.py", "src/renamed.py")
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
    head_sha = _git(repo, "rev-parse", "HEAD")
    return repo, head_sha


def test_evidence_item_and_validate_met_evidence(tmp_path: Path) -> None:
    repo, head = _init_repo(tmp_path)
    changed = changed_paths_at_head(str(repo), "main", head)
    deleted_or_renamed = deleted_or_renamed_at_head(str(repo), "main", head)
    path_exists = partial(exists_at_head, str(repo), head)
    test_exists = partial(check_test_exists_at_head, str(repo), head)

    def check(item: str) -> bool:
        return evidence_item_exists_at_head(
            item,
            changed_paths=changed,
            deleted_or_renamed_paths=deleted_or_renamed,
            path_exists_at_head=path_exists,
            test_exists_at_head=test_exists,
        )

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
    assert not check("src/missing.py")
    assert not check("tests/test_nothing.py::test_nothing")
    assert not check("tests/test_feature.py::test_not_defined")
    assert not check("test_does_not_exist_anywhere")
    assert not check("all tests pass")

    empty = CriterionVerdict("c", MET, "ok", evidence=())
    ok_empty, reason_empty = validate_met_evidence(
        empty,
        changed_paths=changed,
        deleted_or_renamed_paths=deleted_or_renamed,
        path_exists_at_head=path_exists,
        test_exists_at_head=test_exists,
    )
    assert not ok_empty
    assert reason_empty == EMPTY_EVIDENCE_REASON

    missing = CriterionVerdict("c", MET, "ok", evidence=("tests/test_nothing.py::test_nothing",))
    ok_missing, reason_missing = validate_met_evidence(
        missing,
        changed_paths=changed,
        deleted_or_renamed_paths=deleted_or_renamed,
        path_exists_at_head=path_exists,
        test_exists_at_head=test_exists,
    )
    assert not ok_missing
    assert MISSING_EVIDENCE_REASON in reason_missing
    assert "tests/test_nothing.py::test_nothing" in reason_missing

    valid = CriterionVerdict("c", MET, "ok", evidence=("src/feature.py", "tests/test_feature.py::test_feature_runs"))
    ok_valid, reason_valid = validate_met_evidence(
        valid,
        changed_paths=changed,
        deleted_or_renamed_paths=deleted_or_renamed,
        path_exists_at_head=path_exists,
        test_exists_at_head=test_exists,
    )
    assert ok_valid
    assert reason_valid == ""


def test_repeats_earlier_met_report_rejects_invented_test_and_accepts_existing(tmp_path: Path) -> None:
    repo, head = _init_repo(tmp_path)
    changed = changed_paths_at_head(str(repo), "main", head)
    deleted_or_renamed = deleted_or_renamed_at_head(str(repo), "main", head)
    exists = partial(
        evidence_item_exists_at_head,
        changed_paths=changed,
        deleted_or_renamed_paths=deleted_or_renamed,
        path_exists_at_head=partial(exists_at_head, str(repo), head),
        test_exists_at_head=partial(check_test_exists_at_head, str(repo), head),
    )
    earlier = {"Feature works": ["src/feature.py"]}

    assert repeats_earlier_met_report(
        "Feature works",
        ("src/feature.py", "test_does_not_exist_anywhere"),
        earlier,
        evidence_exists_at_head=exists,
    )
    assert not repeats_earlier_met_report(
        "Feature works",
        ("src/feature.py", "tests/test_feature.py::test_feature_runs"),
        earlier,
        evidence_exists_at_head=exists,
    )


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
