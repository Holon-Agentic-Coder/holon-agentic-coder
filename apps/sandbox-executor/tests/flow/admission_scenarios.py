from __future__ import annotations

import functools
import json
import subprocess
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest
from sandbox_executor.flow import FlowContext, StageResult, admission
from sandbox_executor.flow.admission import AdmissionDecision, check_admission
from sandbox_executor.flow.admission_lock import AdmissionLockError, admission_lock
from sandbox_executor.flow.github.merge import GhRunner
from sandbox_executor.flow.in_flight import PULL_REQUEST_OPEN, GitRunner
from sandbox_executor.github_rate_limit_wait import GRAPHQL_RESOURCE, REST_RESOURCE, GitHubRateLimitWait

from tests.flow.helpers import OTHER_HEAD, FakeGh, no_worktrees, patch_of
from tests.flow.test_pr_changed_files_retry import DIFF_TOO_LARGE
from tests.test_github_rate_limit_wait import (
    GRAPHQL_REFUSAL,
    NOW,
    RESET,
    REST_REFUSAL,
    SECONDS_UNTIL_RESET,
    WallClock,
    gh_answer,
    quota_headers,
)

OWN_PLAN = "I-100-own/P-101-cccccccc-claude-agent-claude-opus-5-5/_"
OTHER_PULL_REQUEST = {"number": 7, "headRefName": OTHER_HEAD, "baseRefName": "main"}

own_context = functools.partial(FlowContext, plan_branch=OWN_PLAN, intent_branch="I-100-own/_", token_reduce=False)


def decide_against_pull_request(
    host: Path, diff: list[str] | str, run_git: GitRunner | None = no_worktrees, **overrides: Any
) -> AdmissionDecision:
    context = own_context(target_worktree=str(host), **overrides)
    return check_admission(context, FakeGh([OTHER_PULL_REQUEST], {7: diff}), run_git)


def run_stage_admission(
    monkeypatch: pytest.MonkeyPatch, host: Path, gh: FakeGh, **overrides: Any
) -> tuple[FlowContext, StageResult | None]:
    real_check = functools.partial(check_admission, run_gh=gh, run_git=no_worktrees)
    monkeypatch.setattr(admission, "check_admission", real_check)
    context = own_context(target_worktree=str(host), **overrides)
    return context, admission.admission_stage_failure(context, "2026-11-14T00:00:00Z")


PULL_REQUEST_MERGED = "MERGED"
OPEN_PULL_REQUESTS_READ = ["pr", "list", "--state", "open"]
BOTH_QUOTAS_EXHAUSTED = {GRAPHQL_RESOURCE: float(RESET), REST_RESOURCE: float(RESET)}
_QUOTA_WINDOW_SECONDS = 3600
_HUNK = "@@ -1 +1 @@\n-old\n+new\n"


class SleepHookClock(WallClock):
    def __init__(self, instant: float = NOW) -> None:
        super().__init__(instant)
        self.during_sleep: list[Callable[[], object]] = []

    def sleep(self, seconds: float) -> None:
        for hook in self.during_sleep:
            hook()
        super().sleep(seconds)


@dataclass(frozen=True)
class RemotePullRequest:
    number: int
    head: str
    files: tuple[str, ...] = ()
    previous_names: Mapping[str, str] = field(default_factory=dict)
    base: str = "main"
    state: str = PULL_REQUEST_OPEN

    def patch(self) -> str:
        file_patches: list[str] = []
        for name in self.files:
            previous = self.previous_names.get(name)
            if previous is None:
                file_patches.append(patch_of([name]))
                continue
            renamed = f"diff --git a/{previous} b/{name}\nrename from {previous}\nrename to {name}\n"
            file_patches.append(f"{renamed}--- a/{previous}\n+++ b/{name}\n{_HUNK}")
        return "".join(file_patches)

    def rest_row(self) -> dict[str, Any]:
        return {
            "number": self.number,
            "state": "open" if self.state == PULL_REQUEST_OPEN else "closed",
            "merged_at": "2026-12-01T00:00:00Z" if self.state == PULL_REQUEST_MERGED else None,
            "head": {"ref": self.head},
            "base": {"ref": self.base},
        }

    def rest_files(self) -> list[dict[str, Any]]:
        return [
            {
                "filename": name,
                "status": "renamed" if name in self.previous_names else "modified",
                "changes": 2,
                "patch": _HUNK,
                **({"previous_filename": self.previous_names[name]} if name in self.previous_names else {}),
            }
            for name in self.files
        ]


@dataclass
class FakeGitHubCli:
    now: Callable[[], float]
    pull_requests: list[RemotePullRequest] = field(default_factory=list)
    exhausted_until: dict[str, float] = field(default_factory=dict)
    quota_never_returns: bool = False
    reset_headers_hidden: bool = False
    quota_headers_show_quota_left: bool = False
    diffs_are_too_large: bool = False
    page_size: int = 100
    quotas_run_out_at_read: list[str] | None = None
    calls: list[list[str]] = field(default_factory=list)

    def __call__(self, argv: list[str], **_spawn_options: Any) -> subprocess.CompletedProcess[str]:
        args = list(argv[1:])
        self.calls.append(args)
        run_out_at = self.quotas_run_out_at_read
        if run_out_at is not None and args[: len(run_out_at)] == run_out_at:
            self.exhausted_until, self.quotas_run_out_at_read = dict(BOTH_QUOTAS_EXHAUSTED), None
        if args[:2] == ["api", "--include"]:
            return self._quota_answer(GRAPHQL_RESOURCE if args[2] == GRAPHQL_RESOURCE else REST_RESOURCE)
        if args[0] == "api":
            return self._rest_answer(args[-1])
        return self._graphql_answer(args)

    @property
    def decisions(self) -> int:
        return sum(1 for args in self.calls if args[:4] == OPEN_PULL_REQUESTS_READ)

    @property
    def rest_reads(self) -> list[str]:
        return [args[-1] for args in self.calls if args[0] == "api" and args[1] != "--include"]

    @property
    def _by_number(self) -> dict[int, RemotePullRequest]:
        return {pull_request.number: pull_request for pull_request in self.pull_requests}

    def _reset_of(self, resource: str) -> int | None:
        reset = self.exhausted_until.get(resource)
        if reset is None:
            return None
        if self.quota_never_returns:
            return int(self.now()) + SECONDS_UNTIL_RESET
        return int(reset) if self.now() < reset else None

    def _quota_answer(self, resource: str) -> subprocess.CompletedProcess[str]:
        if self.reset_headers_hidden:
            return gh_answer(0, stdout="{}\n")
        reset = None if self.quota_headers_show_quota_left else self._reset_of(resource)
        if reset is None:
            return quota_headers(4999, int(self.now()) + _QUOTA_WINDOW_SECONDS, resource)
        return quota_headers(0, reset, resource)

    def _graphql_answer(self, args: list[str]) -> subprocess.CompletedProcess[str]:
        if self._reset_of(GRAPHQL_RESOURCE) is not None:
            return gh_answer(1, stdout="", stderr=GRAPHQL_REFUSAL)
        if args[:2] == ["pr", "diff"] and self.diffs_are_too_large:
            return gh_answer(1, stdout="", stderr=DIFF_TOO_LARGE)
        if args[:2] == ["pr", "diff"]:
            return gh_answer(0, stdout=self._by_number[int(args[2])].patch(), stderr="")
        if "--head" in args:
            head = args[args.index("--head") + 1]
            rows = [
                {"number": pull_request.number, "state": pull_request.state, "headRefName": pull_request.head}
                for pull_request in self.pull_requests
                if pull_request.head == head
            ]
            return gh_answer(0, stdout=json.dumps(rows), stderr="")
        rows = [
            {"number": pull_request.number, "headRefName": pull_request.head, "baseRefName": pull_request.base}
            for pull_request in self.pull_requests
            if pull_request.state == PULL_REQUEST_OPEN
        ]
        return gh_answer(0, stdout=json.dumps(rows), stderr="")

    def _rest_answer(self, endpoint: str) -> subprocess.CompletedProcess[str]:
        if self._reset_of(REST_RESOURCE) is not None:
            return gh_answer(1, stdout="", stderr=REST_REFUSAL)
        url = urlsplit(endpoint)
        query = parse_qs(url.query)
        if "head" in query:
            head = query["head"][0].removeprefix("{owner}:")
            rows = [pull_request.rest_row() for pull_request in self.pull_requests if pull_request.head == head]
            return gh_answer(0, stdout=json.dumps(rows), stderr="")
        if url.path.endswith("/files"):
            rows = self._by_number[int(url.path.split("/")[-2])].rest_files()
        else:
            rows = [
                pull_request.rest_row()
                for pull_request in self.pull_requests
                if pull_request.state == PULL_REQUEST_OPEN
            ]
        pages = [rows[start : start + self.page_size] for start in range(0, len(rows), self.page_size)]
        return gh_answer(0, stdout=json.dumps(pages), stderr="")


def rate_limited_gh(cli: FakeGitHubCli, clock: WallClock) -> GhRunner:
    waiting_cli = GitHubRateLimitWait(cli, clock.rate_limit_clock)
    return lambda args, cwd: waiting_cli(["gh", *args], cwd=cwd)


def admission_lock_can_be_taken(repo_dir: Path) -> bool:
    try:
        with admission_lock(str(repo_dir), timeout_seconds=0.0, poll_seconds=0.0):
            return True
    except AdmissionLockError:
        return False
