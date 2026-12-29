from __future__ import annotations

import ast
import contextlib
import json
import logging
import os
import subprocess
from collections.abc import Iterable, Sequence
from pathlib import Path

from sandbox_executor.entrypoint.base_snapshot import RerunResult
from sandbox_executor.entrypoint.review_loop_commit_status import parse_porcelain_z_paths
from sandbox_executor.entrypoint.test_failure_classify import (
    BaseSnapshot,
    _merge_base,
    base_check_of,
    file_of_test_node,
)
from sandbox_executor.env_resolve import env_value
from sandbox_executor.git import run_git
from sandbox_executor.out_of_touch_set_evidence import (
    CONTRADICTING_TEST_PROOF_FILE,
    CONTRADICTING_TEST_PROOF_VERSION,
    collect_requests,
    is_test_file_path,
)
from sandbox_executor.review_report_dispositions import FindingDisposition
from sandbox_executor.touch_set import TouchSet, out_of_set_files

logger = logging.getLogger(__name__)

MAX_PROVEN_FILES = 5
_REGULAR_FILE_MODES = ("100644 ", "100755 ")
_TESTS_FAILED = 1
_RUN_INTERRUPTED = 2


def remove_contradicting_test_proof(repo_dir: str) -> None:
    with contextlib.suppress(FileNotFoundError):
        os.remove(os.path.join(repo_dir, CONTRADICTING_TEST_PROOF_FILE))


class UncheckableTestError(Exception):
    pass


def source_on_main(repo_dir: str, merge_base: str, path: str) -> str | None:
    listed = run_git(["ls-tree", merge_base, "--", path], cwd=repo_dir, check=False)
    if listed.returncode != 0:
        raise UncheckableTestError("the file on main cannot be read")
    if not listed.stdout.strip():
        return None
    shown = run_git(["show", f"{merge_base}:{path}"], cwd=repo_dir, check=False)
    if shown.returncode != 0 or not listed.stdout.startswith(_REGULAR_FILE_MODES):
        raise UncheckableTestError("the file on main cannot be read")
    return shown.stdout


def repaired_source(repo_dir: str, path: str) -> str:
    root = Path(repo_dir).resolve()
    target = root / path
    if not os.path.lexists(target):
        raise UncheckableTestError("the file is deleted or renamed")
    if target.resolve() != target or not target.is_file():
        raise UncheckableTestError("the file is no longer a regular file")
    try:
        return target.read_text(encoding="utf-8")
    except (OSError, UnicodeError) as exc:
        raise UncheckableTestError("the file cannot be read") from exc


def parsed_test(source: str) -> ast.Module:
    try:
        return ast.parse(source)
    except (SyntaxError, ValueError, RecursionError) as exc:
        raise UncheckableTestError("the file cannot be parsed") from exc


def _named_files(
    repo_dir: str, touch_set: TouchSet, dispositions: Iterable[FindingDisposition], failed_tests: Iterable[str]
) -> list[str]:
    request = collect_requests(dispositions)
    status = run_git(["status", "--porcelain", "-z", "--untracked-files=all"], cwd=repo_dir, check=False)
    # why: a file that cannot be imported is reported by its path alone, without the id of a test.
    named = [*(file_of_test_node(test) or test for test in failed_tests), *(request.paths if request else ())]
    refused = out_of_set_files(touch_set, [*named, *parse_porcelain_z_paths(status.stdout or "")])
    return [path for path in dict.fromkeys(refused) if is_test_file_path(path)]


def _regular_file_at(repo_dir: str, commit: str, path: str) -> str:
    listed = run_git(["ls-tree", commit, "--", path], cwd=repo_dir, check=False)
    entry = listed.stdout.strip() if listed.returncode == 0 else ""
    return entry if entry.startswith(_REGULAR_FILE_MODES) else ""


def _unchanged_since(repo_dir: str, merge_base: str, path: str) -> bool:
    on_main = _regular_file_at(repo_dir, merge_base, path)
    return bool(on_main) and on_main == _regular_file_at(repo_dir, "HEAD", path)


def _ran_a_test(run: RerunResult) -> bool:
    records = run.records
    return records is not None and records.readable and not records.ended_early and records.tests > records.skipped


def _cannot_be_collected(run: RerunResult) -> bool:
    records = run.records
    if run.exit_code != _RUN_INTERRUPTED or records is None or not records.readable or not records.records:
        return False
    return all(record.outcome == "error" and record.phase == "collect" for record in records.records)


def _passes_on_main_and_fails_at_head(repo_dir: str, target_branch: str, head_sha: str, path: str) -> bool:
    on_main = BaseSnapshot(repo_dir, target_branch, records=True)((path,))
    if base_check_of(on_main) != "passed" or not _ran_a_test(on_main):
        return False
    # why: the merge base of HEAD and its own commit is that commit, so this measures the committed branch head.
    at_head = BaseSnapshot(repo_dir, head_sha, records=True)((path,))
    if not at_head.ran:
        return False
    # why: the file passed on main, so an error in its import, set-up or teardown comes from the branch as well.
    return _cannot_be_collected(at_head) or (at_head.exit_code == _TESTS_FAILED and _ran_a_test(at_head))


def _write_proof(repo_dir: str, iteration: int, head_sha: str, files: Sequence[str]) -> None:
    target = os.path.join(repo_dir, CONTRADICTING_TEST_PROOF_FILE)
    atomic_tmp_path = target + ".tmp"
    proof = {
        "version": CONTRADICTING_TEST_PROOF_VERSION,
        "iteration": iteration,
        "head_sha": head_sha,
        "files": list(files),
    }
    os.makedirs(os.path.dirname(target), exist_ok=True)
    with open(atomic_tmp_path, "w", encoding="utf-8") as handle:
        json.dump(proof, handle, indent=2)
    os.replace(atomic_tmp_path, target)


def _prove(repo_dir: str, iteration: int, candidates: Sequence[str]) -> None:
    target_branch = env_value("HOLON_TARGET_BRANCH") or "main"
    merge_base = _merge_base(repo_dir, target_branch)
    head = run_git(["rev-parse", "HEAD"], cwd=repo_dir, check=False)
    head_sha = head.stdout.strip()
    if merge_base is None or head.returncode != 0 or not head_sha:
        return
    unchanged = [path for path in candidates if _unchanged_since(repo_dir, merge_base, path)][:MAX_PROVEN_FILES]
    proven = [path for path in unchanged if _passes_on_main_and_fails_at_head(repo_dir, target_branch, head_sha, path)]
    if proven:
        logger.info("Resolver: %s pass(es) on main and fail(s) with the branch.", ", ".join(proven))
        _write_proof(repo_dir, iteration, head_sha, proven)


def record_contradicting_tests(
    repo_dir: str,
    iteration: int,
    touch_set_paths: Sequence[str],
    dispositions: Iterable[FindingDisposition],
    failed_tests: Iterable[str],
) -> None:
    try:
        # why: only the runs below may prove a file, so whatever the agent left at this path is dropped first.
        remove_contradicting_test_proof(repo_dir)
        touch_set = TouchSet.from_row(list(touch_set_paths))
        if touch_set is None or not touch_set.entries:
            return
        if candidates := _named_files(repo_dir, touch_set, dispositions, failed_tests):
            _prove(repo_dir, iteration, candidates)
    except (OSError, subprocess.SubprocessError) as exc:
        logger.warning("Resolver: contradicting tests could not be measured (%s).", type(exc).__name__)
