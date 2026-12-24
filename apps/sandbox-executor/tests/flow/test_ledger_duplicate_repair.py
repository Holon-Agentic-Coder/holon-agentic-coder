from __future__ import annotations

import json
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

from scripts.check_ledger_rows_append_only import check_append_only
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


def build_duplicated_template(root: Path) -> Path:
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

    @classmethod
    def copied_from(cls, template: Path, root: Path) -> DuplicatedBranch:
        shutil.copytree(template, root, symlinks=True)
        return cls(host=root / "host", origin=root / "origin.git")

    def git(self, *args: str) -> str:
        return checked_git(self.host, *args)

    def fragment_rows(self) -> list[bytes]:
        return (self.host / FRAGMENT).read_bytes().splitlines()

    def rewrite_fragment(self, rows: list[bytes], message: str) -> None:
        _commit_rows(self.host, FRAGMENT, rows, message)

    def append_problems(self, head: str = "HEAD") -> list[str]:
        problems, _ = check_append_only(self.host, TARGET_BRANCH, head)
        return problems

    def merge_base_rows(self) -> list[bytes]:
        start = self.git("merge-base", TARGET_BRANCH, "HEAD")
        return self.git("show", f"{start}:{FRAGMENT}").encode("utf-8").splitlines()

    def push_execution(self) -> None:
        self.git("push", "-q", "origin", EXECUTION_BRANCH)

    def origin_tip(self, branch: str = EXECUTION_BRANCH) -> str:
        return checked_git(self.origin, "rev-parse", f"refs/heads/{branch}")

    def has_origin_branch(self, branch: str = EXECUTION_BRANCH) -> bool:
        listed = checked_git(self.origin, "branch", "--list", branch)
        return bool(listed)

    def add_unrelated_plan_commit(self) -> None:
        self.git("checkout", "-q", PLAN_BRANCH)
        (self.host / "plan-notes.md").write_text("plan notes\n", encoding="utf-8")
        self.git("add", "plan-notes.md")
        self.git("commit", "-q", "-m", "unrelated plan commit")
        self.git("checkout", "-q", EXECUTION_BRANCH)

    def merge_plan_again(self) -> None:
        self.git("merge", "-q", "--no-edit", PLAN_BRANCH)

    def signature_count(self, row: bytes) -> int:
        wanted = _without_created_at(row)
        return sum(_without_created_at(line) == wanted for line in self.fragment_rows())


def _without_created_at(raw: bytes) -> dict[str, Any]:
    payload = json.loads(raw)
    payload.pop("created_at", None)
    return payload


@pytest.fixture(scope="module")
def duplicated_template(tmp_path_factory: pytest.TempPathFactory) -> Path:
    return build_duplicated_template(tmp_path_factory.mktemp("duplicated-template"))


@pytest.fixture
def duplicated(duplicated_template: Path, tmp_path: Path) -> DuplicatedBranch:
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
        duplicated.push_execution()
    duplicated.rewrite_fragment([BASE_ROW, PLAN_ROW], "drop the later copy by hand")

    assert duplicated.append_problems() == []
    duplicated.push_execution()
    assert duplicated.origin_tip() == duplicated.git("rev-parse", "HEAD")

    duplicated.merge_plan_again()
    assert duplicated.signature_count(PLAN_ROW) == 1
    duplicated.add_unrelated_plan_commit()
    duplicated.merge_plan_again()
    assert duplicated.signature_count(PLAN_ROW) == 1
    assert duplicated.append_problems() == []
