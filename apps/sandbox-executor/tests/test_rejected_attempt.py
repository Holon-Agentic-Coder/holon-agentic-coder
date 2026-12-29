from __future__ import annotations

import json
import logging
import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from sandbox_executor import git_object_retry
from sandbox_executor.entrypoint import review_loop
from sandbox_executor.entrypoint.pytest_summary import counts_line, summary_excerpt
from sandbox_executor.entrypoint.rejected_attempt import (
    capture_rejected_attempt,
    clear_rejected_attempts,
    previous_failure_section,
    uncommitted_diff,
)
from sandbox_executor.flow.review import rejected_attempt_record
from sandbox_executor.flow.review.rejected_attempt_record import _record_rejected_attempt
from sandbox_executor.flow.review.resolver import ResolverOutcome
from sandbox_executor.resolver_result import read_container_resolver_result
from sandbox_executor.saved_fix_handover import (
    SavedFixHandover,
    handover_waits,
    read_handover,
    remove_handover,
    remove_handover_after_pass,
    remove_handover_of_another_branch,
    write_handover,
)

SECRET = "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8"
COUNTS = "2 failed, 198 passed in 12.34s"


def _pytest_output() -> str:
    lines = ["=== test session starts ===", "." * 80 + f" token {SECRET}"]
    lines += ["." * 80 for _ in range(100)]
    lines += ["=== short test summary info ==="]
    lines += [f"FAILED tests/x.py::test_{n} - AssertionError {SECRET}" for n in ("a", "b")]
    lines += [f"=== {COUNTS} ==="]
    return "\n".join(lines)


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-c", "user.name=Test", "-c", "user.email=t@example.com", *args],
        cwd=repo,
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    _git(tmp_path, "init", "-q", "-b", "feature-x")
    (tmp_path / "tracked.py").write_text("x = 1\n")
    (tmp_path / ".gitignore").write_text(".holon/\n")
    _git(tmp_path, "add", "tracked.py", ".gitignore")
    _git(tmp_path, "commit", "-q", "-m", "base")
    (tmp_path / "tracked.py").write_text(f"x = 2\nTOKEN = '{SECRET}'\n")
    (tmp_path / "new_file.py").write_text("y = 1\n")
    return tmp_path


def test_excerpt_keeps_summary_and_counts_when_dots_exceed_the_limit() -> None:
    excerpt = summary_excerpt(_pytest_output(), 2000)
    assert len(excerpt) <= 2000
    assert "short test summary info" in excerpt and "tests/x.py::test_b" in excerpt
    assert COUNTS in excerpt.splitlines()[-1] and "test session starts" not in excerpt
    assert counts_line(_pytest_output()).strip("= ") == COUNTS


def test_excerpt_without_a_summary_section_is_the_tail() -> None:
    text = "start\n" + "." * 5000 + "\nthe very end"
    excerpt = summary_excerpt(text, 500)
    assert len(excerpt) <= 500 and excerpt.endswith("the very end") and "start" not in excerpt


def test_capture_saves_a_redacted_patch_and_leaves_the_index_alone(repo: Path) -> None:
    before = _git(repo, "status", "--porcelain")
    attempt = capture_rejected_attempt(str(repo), 2, _pytest_output())
    assert attempt.patch_path == ".holon/review/rejected/iter-2.patch"
    patch_text = (repo / attempt.patch_path).read_text()
    assert "x = 2" in patch_text and "new_file.py" in patch_text and SECRET not in patch_text
    assert SECRET not in attempt.summary
    assert attempt.failed_tests == ("tests/x.py::test_a", "tests/x.py::test_b")
    assert COUNTS in attempt.summary.splitlines()[-1]
    assert _git(repo, "status", "--porcelain") == before
    assert SECRET not in (repo / ".holon/review/rejected/iter-2.json").read_text()


def test_capture_never_raises_outside_a_repository(tmp_path: Path) -> None:
    attempt = capture_rejected_attempt(str(tmp_path), 1, _pytest_output())
    assert attempt.patch_path is None and attempt.failed_tests


def _fake_run(args, cwd=None, env=None, check=True):
    if args[0] == "uv" and args[-1] == "test":
        return subprocess.CompletedProcess(args, 1, stdout=_pytest_output(), stderr="")
    return subprocess.CompletedProcess(args, 0, stdout="", stderr="")


def test_failed_pre_push_run_saves_patch_and_next_prompt_carries_it(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(review_loop, "run_cmd", _fake_run)
    _, tests_ok, message = review_loop._verify_before_push(str(repo), 1)
    assert not tests_ok and message is not None and SECRET not in message
    head = _git(repo, "rev-parse", "HEAD").strip()
    section = previous_failure_section(str(repo), head)
    assert "Previous attempt failed verification" in section and "`tests/x.py::test_a`" in section
    assert "x = 2" in section and SECRET not in section and COUNTS in section
    assert previous_failure_section(str(repo), "0" * 40) == ""
    monkeypatch.setattr(review_loop, "run_cmd", lambda *a, **k: subprocess.CompletedProcess(a[0], 0, "", ""))
    assert review_loop._verify_before_push(str(repo), 2)[1] is True
    assert previous_failure_section(str(repo), head) == ""


def test_no_prior_failure_adds_nothing_to_the_prompt(tmp_path: Path) -> None:
    assert previous_failure_section(str(tmp_path), "abc") == ""


def test_result_fields_are_optional_and_ledger_row_points_at_the_patch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    older = read_container_resolver_result({"resolver": True, "dispositions": []}, 0, "h")
    assert older.rejected_patch is None and older.failed_tests == ()
    data = {
        "resolver": True,
        "error": "boom",
        "exit_code": 1,
        "rejected_patch": ".holon/review/rejected/iter-1.patch",
        "failed_tests": ["tests/x.py::test_a", 5],
        "test_summary": f"FAILED {SECRET}",
    }
    parsed = read_container_resolver_result(data, 1, "h")
    assert parsed.failed_tests == ("tests/x.py::test_a",) and SECRET not in (parsed.test_summary or "")
    rows: list[dict] = []
    outcome = ResolverOutcome(
        error="boom",
        rejected_patch=parsed.rejected_patch,
        failed_tests=parsed.failed_tests,
        test_summary=parsed.test_summary,
    )
    monkeypatch.setattr(rejected_attempt_record, "record_review_action", lambda _c, _f, row: rows.append(row))
    _record_rejected_attempt(object(), "ledger", "PR#1", 1, outcome)  # type: ignore[arg-type]
    _record_rejected_attempt(object(), "ledger", "PR#1", 1, ResolverOutcome())  # type: ignore[arg-type]
    assert len(rows) == 1
    assert rows[0]["rejected_patch"] == ".holon/review/rejected/iter-1.patch"
    assert rows[0]["failed_tests"] == ["tests/x.py::test_a"] and json.dumps(rows[0])


def test_non_positive_budget_yields_an_empty_excerpt() -> None:
    assert summary_excerpt(_pytest_output(), 0) == ""
    assert summary_excerpt("abc", -1) == ""


def test_ledger_row_goes_through_the_real_writer(tmp_path: Path) -> None:
    ledger = tmp_path / "executions.jsonl"
    context = SimpleNamespace(log=lambda *a, **k: None)
    outcome = ResolverOutcome(
        error="boom",
        rejected_patch=".holon/review/rejected/iter-1.patch",
        failed_tests=("tests/x.py::test_a",),
        test_summary=f"FAILED tests/x.py::test_a {SECRET}",
    )
    _record_rejected_attempt(context, str(ledger), "PR#1", 1, outcome)  # type: ignore[arg-type]
    rows = [json.loads(line) for line in ledger.read_text().splitlines()]
    assert len(rows) == 1
    assert rows[0]["rejected_patch"] == ".holon/review/rejected/iter-1.patch"
    assert rows[0]["failed_tests"] == ["tests/x.py::test_a"]
    assert "test_a" in rows[0]["error_context"] and SECRET not in ledger.read_text()


UNREADABLE_OBJECT = "ce013625030ba8dba906f756967f9e9ca394464a"


def _unreadable_git(monkeypatch: pytest.MonkeyPatch, subcommand: str, failures: int) -> list[list[str]]:
    real_run = subprocess.run
    failed: list[list[str]] = []
    stderr = f"error: unable to open loose object {UNREADABLE_OBJECT}: Permission denied\n"

    def run(command: list[str], *args: Any, **kwargs: Any) -> Any:
        if subcommand in command and len(failed) < failures:
            failed.append(list(command))
            return subprocess.CompletedProcess(command, 128, "", stderr)
        return real_run(command, *args, **kwargs)

    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.setattr(git_object_retry, "wait_before_retry", lambda _seconds: None)
    monkeypatch.setattr(git_object_retry, "retry_wait_budget", git_object_retry.WaitBudget())
    return failed


def test_capture_retries_a_transient_unreadable_object_against_the_scratch_index(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    failed = _unreadable_git(monkeypatch, "add", 1)
    diff = uncommitted_diff(str(repo))
    assert len(failed) == 1
    assert diff is not None and "new_file.py" in diff and "x = 2" in diff


def test_capture_lasting_unreadable_object_logs_the_note_and_captures_nothing(
    repo: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    failed = _unreadable_git(monkeypatch, "diff", 99)
    with caplog.at_level(logging.WARNING, logger="sandbox_executor.entrypoint.rejected_attempt"):
        assert uncommitted_diff(str(repo)) is None
    assert len(failed) == git_object_retry.MAX_ATTEMPTS
    message = caplog.records[-1].getMessage()
    assert (
        git_object_retry.lasting_failure_note(
            UNREADABLE_OBJECT, git_object_retry.MAX_ATTEMPTS, sum(git_object_retry.RETRY_WAITS_SECONDS)
        )
        in message
    )
    assert "resumable" in message


HANDOVER_BRANCH = "I-1-saved-fix/P-1/E-1/_"
HANDOVER_PATCH = ".holon/review/rejected/saved-fix.patch"
HANDOVER_RECORD = ".holon/review/rejected/saved-fix.json"
PATCH_BYTES = b"diff --git a/tracked.py b/tracked.py\n\x00\xff binary tail\r\n"
HANDOVER_TESTS = ("tests/x.py::test_a", "tests/x.py::test_b")
HANDOVER_REASON = "Pre-push tests failed: 2 failed, 198 passed"
HANDOVER_FIELDS: dict[str, Any] = {
    "head_branch": HANDOVER_BRANCH,
    "patch_path": HANDOVER_PATCH,
    "failed_tests": [],
    "reason": "r",
}


def _waiting_handover(workspace: Path, reason: str = HANDOVER_REASON) -> Path:
    source = workspace.parent / f"{workspace.name}-saved.patch"
    source.write_bytes(PATCH_BYTES)
    assert write_handover(str(workspace), HANDOVER_BRANCH, str(source), HANDOVER_TESTS, reason) is True
    return source


def test_a_written_handover_reads_back_with_the_patch_bytes_unchanged(tmp_path: Path) -> None:
    source = _waiting_handover(tmp_path)

    assert (tmp_path / HANDOVER_PATCH).read_bytes() == PATCH_BYTES
    assert source.read_bytes() == PATCH_BYTES
    expected = SavedFixHandover(HANDOVER_BRANCH, HANDOVER_PATCH, HANDOVER_TESTS, HANDOVER_REASON)
    assert read_handover(str(tmp_path)) == expected
    assert handover_waits(str(tmp_path)) is True
    assert sorted(path.name for path in (tmp_path / ".holon/review/rejected").iterdir()) == [
        "saved-fix.json",
        "saved-fix.patch",
    ]


def test_a_handover_without_a_source_patch_is_not_written(tmp_path: Path) -> None:
    _waiting_handover(tmp_path)

    assert write_handover(str(tmp_path), HANDOVER_BRANCH, str(tmp_path / "missing.patch"), (), "reason") is False
    assert handover_waits(str(tmp_path)) is False


@pytest.mark.parametrize(
    "record",
    [
        "not json",
        json.dumps(["a", "list"]),
        json.dumps({**HANDOVER_FIELDS, "failed_tests": "tests/x.py::test_a"}),
        json.dumps({**HANDOVER_FIELDS, "reason": 7}),
        json.dumps({**HANDOVER_FIELDS, "patch_path": "../outside.patch"}),
        json.dumps({**HANDOVER_FIELDS, "patch_path": 3}),
        json.dumps({**HANDOVER_FIELDS, "head_branch": None}),
        *(
            json.dumps({key: HANDOVER_FIELDS[key] for key in HANDOVER_FIELDS if key != left_out})
            for left_out in HANDOVER_FIELDS
        ),
    ],
)
def test_a_handover_record_of_another_shape_is_no_handover(tmp_path: Path, record: str) -> None:
    _waiting_handover(tmp_path)
    (tmp_path / HANDOVER_RECORD).write_text(json.dumps(HANDOVER_FIELDS), encoding="utf-8")
    assert handover_waits(str(tmp_path)) is True
    (tmp_path / HANDOVER_RECORD).write_text(record, encoding="utf-8")

    assert read_handover(str(tmp_path)) is None
    assert handover_waits(str(tmp_path)) is False
    assert previous_failure_section(str(tmp_path), "abc") == ""


def test_a_handover_needs_its_record_and_its_patch_file(tmp_path: Path) -> None:
    assert read_handover(str(tmp_path)) is None
    _waiting_handover(tmp_path)
    (tmp_path / HANDOVER_PATCH).unlink()

    assert read_handover(str(tmp_path)) is None


def test_only_string_test_names_and_listed_keys_are_read(tmp_path: Path) -> None:
    _waiting_handover(tmp_path)
    record = {
        "head_branch": HANDOVER_BRANCH,
        "patch_path": HANDOVER_PATCH,
        "failed_tests": ["tests/x.py::test_a", 5, None, {"name": "x"}],
        "reason": "r",
        "command": "ignored",
    }
    (tmp_path / HANDOVER_RECORD).write_text(json.dumps(record), encoding="utf-8")

    expected = SavedFixHandover(HANDOVER_BRANCH, HANDOVER_PATCH, ("tests/x.py::test_a",), "r")
    assert read_handover(str(tmp_path)) == expected


def test_clearing_rejected_attempts_keeps_the_handover(repo: Path) -> None:
    capture_rejected_attempt(str(repo), 2, _pytest_output())
    _waiting_handover(repo)

    clear_rejected_attempts(str(repo))

    assert sorted(path.name for path in (repo / ".holon/review/rejected").iterdir()) == [
        "saved-fix.json",
        "saved-fix.patch",
    ]
    assert handover_waits(str(repo)) is True


def test_a_waiting_handover_is_the_prompt_section_for_every_head(repo: Path) -> None:
    capture_rejected_attempt(str(repo), 2, _pytest_output())
    head = _git(repo, "rev-parse", "HEAD").strip()
    _waiting_handover(repo, f"{HANDOVER_REASON} {SECRET}")

    section = previous_failure_section(str(repo), head)

    assert section == previous_failure_section(str(repo), "0" * 40)
    assert section.startswith("\n## Saved fix of the stopped resolver did not pass the checks\n")
    assert f"`{HANDOVER_PATCH}`" in section
    assert "It is your starting point: apply it with `git apply`, then repair it until the checks pass." in section
    assert "- `tests/x.py::test_a`\n- `tests/x.py::test_b`" in section
    assert HANDOVER_REASON in section and SECRET not in section
    assert "Do not repeat that change" not in section
    assert "Previous attempt failed verification" not in section


def test_without_a_handover_the_prompt_section_is_the_text_of_the_rejected_attempt(repo: Path) -> None:
    head = _git(repo, "rev-parse", "HEAD").strip()
    record = {"patch_path": None, "failed_tests": ["tests/x.py::test_a"], "summary": "1 failed", "head_sha": head}
    rejected = repo / ".holon/review/rejected"
    rejected.mkdir(parents=True)
    (rejected / "iter-4.json").write_text(json.dumps(record), encoding="utf-8")
    expected = (
        "\n## Previous attempt failed verification (iteration 4)\n\n"
        "Your earlier change broke the tests, so it was not committed. Do not repeat that change.\n\n"
        "Failing tests:\n- `tests/x.py::test_a`\n\n"
        "Test summary:\n```text\n1 failed\n```\n"
    )

    assert previous_failure_section(str(repo), head) == expected
    _waiting_handover(repo)
    assert previous_failure_section(str(repo), head) != expected
    remove_handover(str(repo))
    assert previous_failure_section(str(repo), head) == expected


@pytest.mark.parametrize(
    ("error", "dry_run", "still_waits"),
    [(None, False, False), ("", False, False), ("resolver failed", False, True), (None, True, True)],
)
def test_only_a_real_pass_without_error_removes_the_handover(
    tmp_path: Path, error: str | None, dry_run: bool, still_waits: bool
) -> None:
    source = _waiting_handover(tmp_path)

    remove_handover_after_pass(str(tmp_path), error, dry_run)

    assert handover_waits(str(tmp_path)) is still_waits
    assert (tmp_path / HANDOVER_PATCH).exists() is still_waits
    assert source.read_bytes() == PATCH_BYTES


@pytest.mark.parametrize(("branch", "removed"), [(HANDOVER_BRANCH, False), ("I-2-other/P-1/E-1/_", True)])
def test_only_a_handover_of_another_branch_is_removed(tmp_path: Path, branch: str, removed: bool) -> None:
    source = _waiting_handover(tmp_path)

    assert remove_handover_of_another_branch(str(tmp_path), branch) is removed

    assert handover_waits(str(tmp_path)) is not removed
    assert (tmp_path / HANDOVER_PATCH).exists() is not removed
    assert source.read_bytes() == PATCH_BYTES


def test_removing_a_handover_that_is_not_there_changes_nothing(tmp_path: Path) -> None:
    remove_handover(str(tmp_path))
    assert remove_handover_of_another_branch(str(tmp_path), HANDOVER_BRANCH) is False
    remove_handover_after_pass(str(tmp_path), None, False)

    assert not (tmp_path / ".holon").exists()
