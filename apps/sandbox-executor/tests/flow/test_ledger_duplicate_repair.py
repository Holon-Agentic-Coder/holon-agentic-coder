from __future__ import annotations

import json
import shutil
import subprocess
from collections.abc import Callable
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor.agent_runner import SANDBOX_WORKSPACE_MOUNT
from sandbox_executor.flow import FlowContext
from sandbox_executor.flow.ledger_duplicate_repair import _intent_row_signature, _repair_duplicate_intent_rows
from sandbox_executor.flow.stages.branch_checkout import _checkout_execution_branch

from scripts.check_ledger_rows_append_only import _intent_signature, check_append_only
from tests.process_helpers import checked_git

TARGET_BRANCH = "main"
PLAN_BRANCH = "I-1797000000-dup/P-1797000001-CLA-X/_"
EXECUTION_BRANCH = "I-1797000000-dup/P-1797000001-CLA-X/E-1797000002-CLA-X/_"
FRAGMENT = "holon-knowledge/ledger/pending/intents/I-1797000000-dup.jsonl"
CANONICAL_INTENTS = "holon-knowledge/ledger/intents.jsonl"
BASE_CREATED_AT = "2026-12-01T10:00:00Z"
PLAN_CREATED_AT = "2026-12-02T10:00:00Z"
EXECUTION_CREATED_AT = "2026-12-03T10:00:00Z"


def intent_row(created_at: str | None, **fields: Any) -> bytes:
    row: dict[str, Any] = {"intent_id": "I-1797000000-dup", "status": "amended", "goal": "Repair duplicates", **fields}
    if created_at is not None:
        row["created_at"] = created_at
    return json.dumps(row).encode("utf-8")


BASE_ROW = intent_row(BASE_CREATED_AT, status="created")
PLAN_ROW = intent_row(PLAN_CREATED_AT)
EXECUTION_ROW = intent_row(EXECUTION_CREATED_AT)


def _write_rows(repo: Path, path: str, rows: list[bytes]) -> None:
    target = repo / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(b"".join(row + b"\n" for row in rows))


def _commit_rows(repo: Path, path: str, rows: list[bytes], message: str) -> None:
    _write_rows(repo, path, rows)
    checked_git(repo, "add", path)
    checked_git(repo, "commit", "-q", "-m", message)


def _merge_with_both_rows(repo: Path, merged_rows: list[bytes]) -> None:
    subprocess.run(["git", "merge", "--no-ff", "--no-commit", PLAN_BRANCH], cwd=repo, capture_output=True, check=False)
    _write_rows(repo, FRAGMENT, merged_rows)
    checked_git(repo, "add", FRAGMENT)
    checked_git(repo, "commit", "-q", "-m", "merge plan branch")


@pytest.fixture(scope="module")
def duplicated_template(tmp_path_factory: pytest.TempPathFactory) -> Path:
    root = tmp_path_factory.mktemp("duplicated-template")
    origin = root / "origin.git"
    host = root / "host"
    checked_git(root, "init", "-q", "--bare", "-b", TARGET_BRANCH, str(origin))
    checked_git(root, "init", "-q", "-b", TARGET_BRANCH, str(host))
    checked_git(host, "config", "user.name", "Duplicate Repair Test")
    checked_git(host, "config", "user.email", "test@duplicate.local")
    checked_git(host, "remote", "add", "origin", "../origin.git")
    (host / "README.md").write_text("# repo\n", encoding="utf-8")
    checked_git(host, "add", "README.md")
    _commit_rows(host, FRAGMENT, [BASE_ROW], "seed intent row")
    checked_git(host, "push", "-q", "origin", TARGET_BRANCH)
    checked_git(host, "checkout", "-q", "-b", PLAN_BRANCH)
    _commit_rows(host, FRAGMENT, [BASE_ROW, PLAN_ROW], "plan amendment row")
    checked_git(host, "push", "-q", "origin", PLAN_BRANCH)
    checked_git(host, "checkout", "-q", "-b", EXECUTION_BRANCH, TARGET_BRANCH)
    _commit_rows(host, FRAGMENT, [BASE_ROW, EXECUTION_ROW], "execution amendment row")
    _merge_with_both_rows(host, [BASE_ROW, PLAN_ROW, EXECUTION_ROW])
    return root


@dataclass(frozen=True)
class DuplicatedBranch:
    host: Path
    origin: Path
    git: Callable[..., str]

    @classmethod
    def copied_from(cls, template: Path, root: Path) -> DuplicatedBranch:
        shutil.copytree(template, root, symlinks=True)
        host = root / "host"
        return cls(host=host, origin=root / "origin.git", git=partial(checked_git, host))

    def context(self, **overrides: Any) -> FlowContext:
        params: dict[str, Any] = {
            "target_worktree": str(self.host),
            "intent_data": {"target_branch": TARGET_BRANCH},
            "execution_branch": EXECUTION_BRANCH,
            "token_reduce": False,
            **overrides,
        }
        return FlowContext(**params)

    def commit_on_target(self, rows: list[bytes]) -> None:
        self.git("checkout", "-q", TARGET_BRANCH)
        _commit_rows(self.host, FRAGMENT, rows, "target ledger rows")
        self.git("push", "-q", "origin", TARGET_BRANCH)
        self.git("checkout", "-q", EXECUTION_BRANCH)

    def fragment_rows(self) -> list[bytes]:
        data = (self.host / FRAGMENT).read_bytes()
        assert data.endswith(b"\n")
        return data.splitlines()

    def append_problems(self, head: str = "HEAD") -> list[str]:
        problems, _ = check_append_only(self.host, TARGET_BRANCH, head)
        return problems

    def merge_base_rows(self) -> list[bytes]:
        start = self.git("merge-base", TARGET_BRANCH, "HEAD")
        return self.git("show", f"{start}:{FRAGMENT}").encode("utf-8").splitlines()

    def origin_tip(self) -> str | None:
        listed = checked_git(self.origin, "branch", "--list", "--format=%(objectname)", EXECUTION_BRANCH)
        return listed or None

    def add_unrelated_plan_commit(self) -> None:
        self.git("checkout", "-q", PLAN_BRANCH)
        (self.host / "plan-notes.md").write_text("plan notes\n", encoding="utf-8")
        self.git("add", "plan-notes.md")
        self.git("commit", "-q", "-m", "unrelated plan commit")
        self.git("checkout", "-q", EXECUTION_BRANCH)

    def plan_row_copies_after_merging_the_plan(self) -> int:
        self.git("merge", "-q", "--no-edit", PLAN_BRANCH)
        return self.signature_count(PLAN_ROW)

    def signature_count(self, row: bytes) -> int:
        wanted = _without_created_at(row)
        return sum(_without_created_at(line) == wanted for line in self.fragment_rows())


def _without_created_at(raw: bytes) -> dict[str, Any]:
    payload = json.loads(raw)
    payload.pop("created_at", None)
    return payload


@pytest.fixture
def duplicated(duplicated_template: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> DuplicatedBranch:
    monkeypatch.delenv("HOLON_TARGET_WORKTREE", raising=False)
    return DuplicatedBranch.copied_from(duplicated_template, tmp_path / "repos")


def test_fixture_reproduces_the_duplicate_outside_the_merge_base(duplicated: DuplicatedBranch) -> None:
    assert duplicated.fragment_rows() == [BASE_ROW, PLAN_ROW, EXECUTION_ROW]
    assert duplicated.merge_base_rows() == [BASE_ROW]
    assert any("duplicate intent row differing only in created_at" in p for p in duplicated.append_problems())


@pytest.mark.parametrize("pushed_before_removal", [True, False], ids=["pushed", "local-only"])
def test_probe_hand_removal_passes_check_push_and_remerge(
    duplicated: DuplicatedBranch, pushed_before_removal: bool
) -> None:
    if pushed_before_removal:
        duplicated.git("push", "-q", "origin", EXECUTION_BRANCH)
    _commit_rows(duplicated.host, FRAGMENT, [BASE_ROW, PLAN_ROW], "drop the later copy by hand")

    assert duplicated.append_problems() == []
    duplicated.git("push", "-q", "origin", EXECUTION_BRANCH)
    assert duplicated.origin_tip() == duplicated.git("rev-parse", "HEAD")

    assert duplicated.plan_row_copies_after_merging_the_plan() == 1
    duplicated.add_unrelated_plan_commit()
    assert duplicated.plan_row_copies_after_merging_the_plan() == 1
    assert duplicated.append_problems() == []


def _repair_log_lines(context: FlowContext) -> list[str]:
    return [line for line in context.logs if "duplicate intent row" in line or "duplicate repair" in line]


def test_checkout_repairs_the_later_copy_in_one_ledger_only_commit(duplicated: DuplicatedBranch) -> None:
    before = duplicated.git("rev-parse", "HEAD")
    duplicated.git("checkout", "-q", TARGET_BRANCH)
    context = duplicated.context()

    assert _checkout_execution_branch(context) is None

    assert duplicated.fragment_rows() == [BASE_ROW, PLAN_ROW]
    assert duplicated.append_problems() == []
    assert duplicated.git("rev-list", f"{before}..HEAD").split() == [duplicated.git("rev-parse", "HEAD")]
    assert duplicated.git("rev-parse", "HEAD^") == before
    assert duplicated.git("diff-tree", "--no-commit-id", "--name-only", "-r", "HEAD").split() == [FRAGMENT]
    assert duplicated.git("log", "-1", "--format=%s") == (
        "ledger: drop 1 duplicate intent row(s) differing only in created_at"
    )
    expected = f"Repaired ledger: dropped 1 duplicate intent row(s) ({duplicated.git('rev-parse', 'HEAD')[:8]})"
    assert [line.endswith(expected) for line in _repair_log_lines(context)] == [True]


def test_repair_pushes_when_origin_already_has_the_duplicate(duplicated: DuplicatedBranch) -> None:
    duplicated.git("push", "-q", "origin", EXECUTION_BRANCH)

    repair = _repair_duplicate_intent_rows(duplicated.context())

    assert repair.removed == (f"{FRAGMENT}:3",)
    assert repair.commit_sha == duplicated.git("rev-parse", "HEAD")
    assert duplicated.origin_tip() == repair.commit_sha


def test_repair_of_a_local_only_branch_commits_without_pushing(duplicated: DuplicatedBranch) -> None:
    repair = _repair_duplicate_intent_rows(duplicated.context())

    assert repair.commit_sha == duplicated.git("rev-parse", "HEAD")
    assert duplicated.origin_tip() is None


def test_skip_push_leaves_the_repair_commit_local(duplicated: DuplicatedBranch) -> None:
    duplicated.git("push", "-q", "origin", EXECUTION_BRANCH)
    pushed_tip = duplicated.git("rev-parse", "HEAD")

    repair = _repair_duplicate_intent_rows(duplicated.context(skip_push=True))

    assert repair.commit_sha == duplicated.git("rev-parse", "HEAD") != pushed_tip
    assert duplicated.origin_tip() == pushed_tip


def test_copy_on_the_merge_base_stays(duplicated: DuplicatedBranch) -> None:
    duplicated.commit_on_target([BASE_ROW, PLAN_ROW, EXECUTION_ROW])
    duplicated.git("merge", "-q", "--no-edit", TARGET_BRANCH)
    before = duplicated.git("rev-parse", "HEAD")

    repair = _repair_duplicate_intent_rows(duplicated.context())

    assert (repair.removed, repair.skipped_reason) == ((), None)
    assert duplicated.git("rev-parse", "HEAD") == before
    assert duplicated.fragment_rows() == [BASE_ROW, PLAN_ROW, EXECUTION_ROW]


def test_copy_on_the_target_stays_with_a_reason(duplicated: DuplicatedBranch) -> None:
    duplicated.commit_on_target([BASE_ROW, EXECUTION_ROW])
    before = duplicated.git("rev-parse", "HEAD")

    repair = _repair_duplicate_intent_rows(duplicated.context())

    assert repair.removed == ()
    assert repair.skipped_reason == f"{FRAGMENT}: 1 copy(ies) not provably later"
    assert duplicated.git("rev-parse", "HEAD") == before
    assert duplicated.fragment_rows() == [BASE_ROW, PLAN_ROW, EXECUTION_ROW]


def test_crlf_copy_on_the_target_stays_with_a_reason(duplicated: DuplicatedBranch) -> None:
    duplicated.commit_on_target([BASE_ROW + b"\r", EXECUTION_ROW + b"\r"])
    crlf_rows = [BASE_ROW + b"\r", PLAN_ROW + b"\r", EXECUTION_ROW + b"\r"]
    _commit_rows(duplicated.host, FRAGMENT, crlf_rows, "crlf rows")
    before = duplicated.git("rev-parse", "HEAD")

    repair = _repair_duplicate_intent_rows(duplicated.context())

    assert repair.removed == ()
    assert repair.skipped_reason == f"{FRAGMENT}: 1 copy(ies) not provably later"
    assert duplicated.git("rev-parse", "HEAD") == before
    assert (duplicated.host / FRAGMENT).read_bytes() == b"".join(row + b"\n" for row in crlf_rows)


def test_rows_differing_in_another_field_stay_quietly(duplicated: DuplicatedBranch) -> None:
    other_goal = intent_row(EXECUTION_CREATED_AT, goal="Another goal")
    _commit_rows(duplicated.host, FRAGMENT, [BASE_ROW, PLAN_ROW, other_goal], "another goal")
    before = duplicated.git("rev-parse", "HEAD")
    context = duplicated.context()

    assert _checkout_execution_branch(context) is None

    assert duplicated.git("rev-parse", "HEAD") == before
    assert duplicated.fragment_rows() == [BASE_ROW, PLAN_ROW, other_goal]
    assert _repair_log_lines(context) == []


def test_earlier_copy_with_a_later_created_at_leaves_both_rows(duplicated: DuplicatedBranch) -> None:
    _commit_rows(duplicated.host, FRAGMENT, [BASE_ROW, EXECUTION_ROW, PLAN_ROW], "copies out of created_at order")
    before = duplicated.git("rev-parse", "HEAD")
    context = duplicated.context()

    assert _checkout_execution_branch(context) is None

    assert duplicated.git("rev-parse", "HEAD") == before
    assert duplicated.fragment_rows() == [BASE_ROW, EXECUTION_ROW, PLAN_ROW]
    assert any(
        line.endswith(f"Ledger duplicate repair skipped: {FRAGMENT}: 1 copy(ies) not provably later")
        for line in context.logs
    )


def test_dirty_ledger_worktree_refuses_the_repair(duplicated: DuplicatedBranch) -> None:
    (duplicated.host / FRAGMENT).with_name("I-1797000003-new.jsonl").write_bytes(BASE_ROW + b"\n")
    before = duplicated.git("rev-parse", "HEAD")

    repair = _repair_duplicate_intent_rows(duplicated.context())

    assert repair.skipped_reason == "dirty worktree"
    assert duplicated.git("rev-parse", "HEAD") == before
    assert duplicated.fragment_rows() == [BASE_ROW, PLAN_ROW, EXECUTION_ROW]


def test_missing_target_ref_refuses_the_repair(duplicated: DuplicatedBranch) -> None:
    before = duplicated.git("rev-parse", "HEAD")

    repair = _repair_duplicate_intent_rows(duplicated.context(intent_data={"target_branch": "no-such-target"}))

    assert repair.skipped_reason == "target branch 'no-such-target' not found"
    assert duplicated.git("rev-parse", "HEAD") == before
    assert duplicated.fragment_rows() == [BASE_ROW, PLAN_ROW, EXECUTION_ROW]


def test_branch_without_duplicates_stays_byte_identical_and_quiet(duplicated: DuplicatedBranch) -> None:
    _commit_rows(duplicated.host, FRAGMENT, [BASE_ROW, PLAN_ROW], "no duplicate")
    before_bytes = (duplicated.host / FRAGMENT).read_bytes()
    before = duplicated.git("rev-parse", "HEAD")
    context = duplicated.context()

    assert _checkout_execution_branch(context) is None

    assert (duplicated.host / FRAGMENT).read_bytes() == before_bytes
    assert duplicated.git("rev-parse", "HEAD") == before
    assert _repair_log_lines(context) == []


def test_dry_run_and_mounted_workspace_leave_the_duplicate(
    duplicated: DuplicatedBranch, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert _repair_duplicate_intent_rows(duplicated.context(dry_run=True)).skipped_reason is None
    monkeypatch.setenv("HOLON_TARGET_WORKTREE", SANDBOX_WORKSPACE_MOUNT)
    assert _repair_duplicate_intent_rows(duplicated.context()).skipped_reason is None
    assert duplicated.fragment_rows() == [BASE_ROW, PLAN_ROW, EXECUTION_ROW]


def test_repaired_copy_stays_removed_after_merging_the_plan_again(duplicated: DuplicatedBranch) -> None:
    _repair_duplicate_intent_rows(duplicated.context())

    assert duplicated.plan_row_copies_after_merging_the_plan() == 1
    duplicated.add_unrelated_plan_commit()
    assert duplicated.plan_row_copies_after_merging_the_plan() == 1
    assert duplicated.append_problems() == []


_PARITY_ROWS = (
    b'{"a":1,"b":2,"created_at":"2026-12-01T00:00:00Z"}',
    b'{"b":2,"a":1,"created_at":"2026-12-02T00:00:00Z"}',
    b'{"b": 2, "a": 1}',
    '{"goal":"\u00e9t\u00e9","created_at":"x"}'.encode(),
    '{"goal":"été"}'.encode(),
    b'{"nested":{"y":[1,{"z":null}],"x":true},"created_at":"2026-12-03T00:00:00Z"}',
    b'{"nested":{"x":true,"y":[1,{"z":null}]}}',
    b'["created_at"]',
    b'"plain string"',
    b"42",
    b"not json",
    b"",
)


def _groups(signature: Any) -> set[frozenset[int]]:
    by_signature: dict[str | None, set[int]] = {}
    for index, row in enumerate(_PARITY_ROWS):
        by_signature.setdefault(signature(row), set()).add(index)
    return {frozenset(indexes) for indexes in by_signature.values()}


def test_signature_groups_rows_exactly_as_the_append_only_checker() -> None:
    assert _groups(_intent_row_signature) == _groups(_intent_signature)
    assert [_intent_row_signature(row) for row in _PARITY_ROWS] == [_intent_signature(row) for row in _PARITY_ROWS]
