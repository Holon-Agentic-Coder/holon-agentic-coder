from __future__ import annotations

import json
from dataclasses import InitVar, dataclass, field
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

from sandbox_executor.flow.github.adapter import (
    CI_CHECK_FIELDS,
    MERGEABILITY_FIELDS,
    PR_TIMEOUT_SECONDS,
    GitHubAdapter,
)
from sandbox_executor.flow.github.adapter_runner import GH_MISSING, GhResult

if TYPE_CHECKING:
    import subprocess
    from collections.abc import Iterable

    from sandbox_executor.flow.github.merge import GhRunner

Scripted = GhResult | tuple[int, str, str]


def _result(scripted: Scripted) -> GhResult:
    if isinstance(scripted, GhResult):
        return scripted
    returncode, stdout, stderr = scripted
    return GhResult(True, returncode, stdout, stderr)


def ci_checks_payload(
    passed: int = 0, failed: int = 0, pending: int = 0, names: list[str] | None = None
) -> list[dict[str, Any]]:
    buckets = ["pass"] * passed + ["fail"] * failed + ["pending"] * pending
    labels = list(names or []) + [f"check-{n}" for n in range(len(names or []) + 1, len(buckets) + 1)]
    states = {"pass": "SUCCESS", "fail": "FAILURE", "pending": "PENDING"}
    return [
        {
            "bucket": bucket,
            "name": labels[n],
            "state": states[bucket],
            "event": "pull_request",
            "workflow": "CI",
            "link": f"https://github.com/o/r/actions/runs/{100 + n}/job/{n}",
        }
        for n, bucket in enumerate(buckets)
    ]


def ci_check_row(name: str, run_id: str, bucket: str) -> dict[str, Any]:
    states = {"cancel": "CANCELLED", "fail": "FAILURE", "pending": "IN_PROGRESS", "pass": "SUCCESS"}
    return {
        "name": name,
        "bucket": bucket,
        "state": states[bucket],
        "link": f"https://github.com/o/r/actions/runs/{run_id}/job/{run_id}0",
    }


def merge_view(mergeable: str = "MERGEABLE", state: str = "CLEAN", number: int = 1) -> dict[str, Any]:
    return {"number": number, "mergeable": mergeable, "mergeStateStatus": state}


def view_for(merge: dict[str, Any]) -> dict[str, Any]:
    dirty = bool(merge.get("is_dirty"))
    return merge_view(
        str(merge.get("mergeable") or ("CONFLICTING" if dirty else "MERGEABLE")),
        str(merge.get("merge_state_status") or ("DIRTY" if dirty else "CLEAN")),
        int(merge.get("pr_number") or 1),
    )


def checks_for(status: dict[str, Any]) -> list[dict[str, Any]] | None:
    if status.get("source") != "github_cli":
        return None
    if isinstance(status.get("checks"), list) and status["checks"]:
        return [dict(check) for check in status["checks"]]
    failed, pending = int(status.get("failed") or 0), int(status.get("pending") or 0)
    passed = int(status.get("passed") or (1 if status.get("all_passed") and not failed and not pending else 0))
    return ci_checks_payload(passed=passed, failed=failed, pending=pending)


SPAWN_TIMED_OUT = GhResult(True, 127, "", "timed out after 60 seconds", error="timed out after 60 seconds")


@dataclass
class FakeGitHub:
    available: bool = True
    prs: dict[str, int] = field(default_factory=dict)
    create_number: int | None = 1
    edit_ok: bool = True
    create_ok: bool = True
    open_error: str = ""
    checks: list[dict[str, Any]] | Scripted | None = None
    checks_sequence: list[list[dict[str, Any]] | Scripted | None] = field(default_factory=list)
    views: list[dict[str, Any] | Scripted] = field(default_factory=list)
    standing_view: dict[str, Any] | None = None
    review_results: list[Scripted] = field(default_factory=list)
    comment_result: Scripted = (0, "comment posted", "")
    head_sha: str | None = None
    rerun_ok: bool = True
    proxy_env: dict[str, str] = field(default_factory=dict)
    cli: GhRunner | None = None
    repo_dir: str = "/fake/repo"
    calls: list[tuple[str, tuple[Any, ...]]] = field(default_factory=list)
    probes: InitVar[Iterable[dict[str, Any]] | None] = None
    merge: InitVar[dict[str, Any] | None] = None

    def __post_init__(self, probes: Iterable[dict[str, Any]] | None, merge: dict[str, Any] | None) -> None:
        if probes is not None:
            self.checks_sequence = [checks_for(probe) for probe in probes]
        if merge is not None:
            self.standing_view = view_for(merge)

    def methods(self) -> list[str]:
        return [name for name, _ in self.calls]

    def _call(self, name: str, *args: Any) -> GhResult | None:
        self.calls.append((name, args))
        return None if self.available else GhResult(False, 127, "", GH_MISSING, error=GH_MISSING)

    def pr_view_number(self, branch: str) -> GhResult:
        if missing := self._call("pr_view_number", branch):
            return missing
        if branch not in self.prs:
            return GhResult(True, 1, "", "no pull requests found")
        return GhResult(True, 0, json.dumps({"number": self.prs[branch], "title": "Old"}), "")

    def open_or_update(
        self, branch: str, base: str, title: str, body: str, *, draft: bool = False
    ) -> tuple[str, int | None, GhResult]:
        if missing := self._call("open_or_update", branch, base, title, body):
            return "error", None, missing
        if self.open_error:
            return "error", None, GhResult(True, 127, "", self.open_error, error=self.open_error)
        if branch in self.prs:
            number = self.prs[branch]
            return "edit", number, GhResult(True, 0 if self.edit_ok else 1, f"https://github.com/o/r/pull/{number}", "")
        url = f"https://github.com/o/r/pull/{self.create_number}\n" if self.create_ok else ""
        return "create", self.create_number if self.create_ok else None, GhResult(True, 0 if url else 1, url, "")

    def gh_result(self, args: list[str], timeout: float = PR_TIMEOUT_SECONDS) -> GhResult:
        match args:
            case ["pr", "checks", target, "--json", fields] if fields == CI_CHECK_FIELDS:
                return self._ci_checks(target, timeout)
            case ["pr", "view", branch, "--json", fields] if fields == MERGEABILITY_FIELDS:
                return self._mergeability(branch)
            case ["pr", "review", target, flag, "--body", body]:
                return self._post_review(target, flag, body)
            case ["pr", "comment", target, "--body", body]:
                return self._post_comment(target, body)
        raise AssertionError(f"FakeGitHub has no scripted answer for gh {args}")

    def _ci_checks(self, target: str, timeout: float) -> GhResult:
        if missing := self._call("ci_checks", target, timeout):
            return missing
        if self.checks_sequence:
            self.checks = self.checks_sequence.pop(0) if len(self.checks_sequence) > 1 else self.checks_sequence[0]
        if self.checks is None:
            return GhResult(True, 1, "", f"no checks reported on the '{target}' branch")
        if isinstance(self.checks, list):
            return GhResult(True, 0, json.dumps(self.checks), "")
        return _result(self.checks)

    def _mergeability(self, branch: str) -> GhResult:
        if missing := self._call("mergeability", branch):
            return missing
        if not self.views and self.standing_view is None:
            return GhResult(True, 1, "", "no pull requests found")
        view = self.views.pop(0) if self.views else self.standing_view
        return GhResult(True, 0, json.dumps(view), "") if isinstance(view, dict) else _result(view)

    def _post_review(self, target: str, flag: str, body: str) -> GhResult:
        if missing := self._call("post_review", target, flag, body):
            return missing
        return _result(self.review_results.pop(0)) if self.review_results else GhResult(True, 0, "reviewed", "")

    def _post_comment(self, target: str, body: str) -> GhResult:
        if missing := self._call("post_comment", target, body):
            return missing
        return _result(self.comment_result)

    def pr_head_sha(self, target: str, timeout: float = 60) -> str | None:
        return None if self._call("pr_head_sha", target, timeout) or not target or timeout <= 0 else self.head_sha

    def rerun_run(self, run_id: str, timeout: float | None = None, *, failed_only: bool = False) -> bool:
        return not self._call("rerun_run", run_id, timeout, failed_only) and self.rerun_ok

    def gh(self, args: list[str], cwd: str | None = None, *, timeout: float = 120) -> subprocess.CompletedProcess[str]:
        self.calls.append(("gh", (list(args), cwd)))
        if self.cli is None:
            raise AssertionError(f"FakeGitHub has no cli backend for gh {args}")
        return self.cli(list(args), cwd or self.repo_dir)


@dataclass
class StoredPullRequestGitHub(FakeGitHub):
    stored_body: str = ""
    number: int = 7

    def _answer_gh(self, argv: list[str], **_kwargs: Any) -> SimpleNamespace:
        if argv[1:3] == ["pr", "edit"] and "--body" in argv:
            self.stored_body = argv[argv.index("--body") + 1]
        view = {"number": self.number, "title": "Old", "state": "OPEN", "body": self.stored_body}
        return SimpleNamespace(returncode=0, stdout=json.dumps(view), stderr="")

    def open_or_update(
        self, branch: str, base: str, title: str, body: str, *, draft: bool = False
    ) -> tuple[str, int | None, GhResult]:
        self._call("open_or_update", branch, base, title, body)
        adapter = GitHubAdapter("/repo", run=self._answer_gh, which=lambda _: "/usr/bin/gh")
        return adapter.open_or_update(branch, base, title, body, draft=draft)
