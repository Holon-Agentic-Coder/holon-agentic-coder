from __future__ import annotations

import re
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from typing import Any, Protocol
from urllib.parse import urlsplit

from sandbox_executor.approval_stamp import SHORT_SHA_CHARS
from sandbox_executor.git import run_git

BASE_CI_WAIT_SECONDS = 600
BASE_CI_POLL_SECONDS = 30
DEFAULT_BASE = "main"
STRIPPED_BASE_PREFIXES = ("refs/heads/", "refs/remotes/origin/", "origin/")
REPAIRS_BASE_FIELD = "repairs_base"

GREEN = "green"
FAILED = "failed"
CANCELLED = "cancelled"
PENDING = "pending"
UNREADABLE = "unreadable"
NO_CI_RECORDED = "no_ci_recorded"
NOT_GITHUB = "not_github"

_GITHUB_HOST = "github.com"
_GITHUB_URL_SCHEMES = frozenset({"https", "http", "ssh", "git"})
_SCP_GITHUB_ORIGIN = re.compile(r"^(?:[^@/\s]+@)?github\.com:[^/\s]+/\S+$")
_VERDICT_BY_CHECKS_CLASS = {"passed": GREEN, "failed": FAILED, "cancelled": CANCELLED}
_ALWAYS_PROCEEDS = frozenset({GREEN, NOT_GITHUB, NO_CI_RECORDED})
_REPAIR_EXEMPT = frozenset({FAILED, CANCELLED, PENDING})
_PROCEED_REASONS = {
    NOT_GITHUB: "not a GitHub origin; no CI service to read",
    NO_CI_RECORDED: "no CI recorded on base head",
}

HeadCheck = dict[str, Any]
HeadChecksProbe = Callable[[str], "list[HeadCheck] | None"]
OriginUrlReader = Callable[[str], "str | None"]
BaseFetcher = Callable[[str, str], bool]
BaseHeadReader = Callable[[str, str], "str | None"]


class HeadChecksAdapter(Protocol):
    def gh_head_checks_probe(self, repo_dir: str) -> HeadChecksProbe: ...

    def classify_head_checks(self, checks: list[HeadCheck]) -> str: ...

    def is_failed(self, check: Mapping[str, Any]) -> bool: ...

    def is_cancelled(self, check: Mapping[str, Any]) -> bool: ...

    def is_pending(self, check: Mapping[str, Any]) -> bool: ...

    def suite_pending(self, check: Mapping[str, Any]) -> bool: ...


class GatedContext(Protocol):
    target_worktree: str
    intent_data: dict[str, Any]
    dry_run: bool

    def log(self, message: str) -> None: ...


def git_origin_url(repo_dir: str) -> str | None:
    try:
        result = run_git(["remote", "get-url", "origin"], cwd=repo_dir, check=False)
    except OSError:
        return None
    output = result.stdout.strip() if result.returncode == 0 else ""
    return output or None


def fetch_origin_base(repo_dir: str, branch: str) -> bool:
    refspec = f"+refs/heads/{branch}:refs/remotes/origin/{branch}"
    try:
        return run_git(["fetch", "--quiet", "origin", refspec], cwd=repo_dir, check=False).returncode == 0
    except OSError:
        return False


def origin_base_head_sha(repo_dir: str, branch: str) -> str | None:
    ref = f"refs/remotes/origin/{branch}^{{commit}}"
    try:
        result = run_git(["rev-parse", "--verify", "--quiet", ref], cwd=repo_dir, check=False)
    except OSError:
        return None
    output = result.stdout.strip() if result.returncode == 0 else ""
    return output or None


@dataclass(frozen=True)
class BaseCiSeams:
    origin_url: OriginUrlReader = git_origin_url
    fetch: BaseFetcher = fetch_origin_base
    head_sha: BaseHeadReader = origin_base_head_sha
    probe: HeadChecksProbe | None = None
    clock: Callable[[], float] = time.monotonic
    sleep: Callable[[float], None] = time.sleep


@dataclass(frozen=True)
class BaseCiVerdict:
    branch: str
    head_sha: str | None
    verdict: str
    failing_checks: tuple[str, ...] = ()
    pending_checks: tuple[str, ...] = ()
    repairs_base: bool = False
    proceed: bool = True

    def message(self, *, waited: bool = True) -> str:
        names = self.pending_checks if self.verdict == PENDING else self.failing_checks
        waited_note = f" after {BASE_CI_WAIT_SECONDS} s" if self.verdict == PENDING and waited else ""
        named = f": {', '.join(names)}" if names else ""
        sha = str(self.head_sha or "")[:SHORT_SHA_CHARS] or "unknown"
        return f"base {self.branch} {sha} is {self.verdict}{waited_note}{named}"

    def as_record(self) -> dict[str, Any]:
        return {
            "branch": self.branch,
            "head_sha": self.head_sha,
            "verdict": self.verdict,
            "failing_checks": list(self.failing_checks),
            "pending_checks": list(self.pending_checks),
            "repairs_base": self.repairs_base,
        }


def base_branch(intent_data: Mapping[str, Any]) -> str:
    target = str(intent_data.get("target_branch") or "").strip()
    for prefix in STRIPPED_BASE_PREFIXES:
        if target.startswith(prefix):
            target = target.removeprefix(prefix)
            break
    return target or DEFAULT_BASE


def is_github_origin(url: str | None) -> bool:
    origin = (url or "").strip()
    if _SCP_GITHUB_ORIGIN.match(origin):
        return True
    parts = urlsplit(origin)
    return parts.scheme in _GITHUB_URL_SCHEMES and (parts.hostname or "").lower() == _GITHUB_HOST


def repairs_base(intent_data: Mapping[str, Any]) -> bool:
    return intent_data.get(REPAIRS_BASE_FIELD) is True


def child_repairs_base(parent_intent: Mapping[str, Any], item: Mapping[str, Any] | None = None) -> bool:
    if repairs_base(parent_intent):
        return True
    return item is not None and repairs_base(item)


def _checks_verdict(head_checks: HeadChecksAdapter, branch: str, sha: str, checks: list[HeadCheck]) -> BaseCiVerdict:
    failing = (c for c in checks if head_checks.is_failed(c) or head_checks.is_cancelled(c))
    pending = (c for c in checks if head_checks.is_pending(c) or head_checks.suite_pending(c))
    return BaseCiVerdict(
        branch=branch,
        head_sha=sha,
        verdict=_VERDICT_BY_CHECKS_CLASS.get(head_checks.classify_head_checks(checks), PENDING),
        failing_checks=tuple(str(check.get("name")) for check in failing),
        pending_checks=tuple(str(check.get("name")) for check in pending),
    )


def _wait_while_pending(
    seams: BaseCiSeams, head_checks: HeadChecksAdapter, probe: HeadChecksProbe, first: BaseCiVerdict
) -> BaseCiVerdict:
    verdict, deadline = first, seams.clock() + BASE_CI_WAIT_SECONDS
    while verdict.verdict == PENDING and (remaining := deadline - seams.clock()) > 0:
        seams.sleep(min(BASE_CI_POLL_SECONDS, remaining))
        checks = probe(str(verdict.head_sha))
        if checks is None:
            return replace(verdict, verdict=UNREADABLE, failing_checks=(), pending_checks=())
        verdict = _checks_verdict(head_checks, verdict.branch, str(verdict.head_sha), checks)
    return verdict


def _read_base_checks(
    repo_dir: str, branch: str, head_checks: HeadChecksAdapter, seams: BaseCiSeams, *, wait: bool = True
) -> BaseCiVerdict:
    unreadable = BaseCiVerdict(branch=branch, head_sha=None, verdict=UNREADABLE)
    if not seams.fetch(repo_dir, branch):
        return unreadable
    sha = seams.head_sha(repo_dir, branch)
    if not sha:
        return unreadable
    probe = seams.probe or head_checks.gh_head_checks_probe(repo_dir)
    checks = probe(sha)
    if checks is None:
        return replace(unreadable, head_sha=sha)
    if not checks and branch != DEFAULT_BASE:
        return BaseCiVerdict(branch=branch, head_sha=sha, verdict=NO_CI_RECORDED)
    first = _checks_verdict(head_checks, branch, sha, checks)
    return _wait_while_pending(seams, head_checks, probe, first) if wait else first


def _proceeds(verdict: str, exempt: bool) -> bool:
    return verdict in _ALWAYS_PROCEEDS or (exempt and verdict in _REPAIR_EXEMPT)


def evaluate_base_ci(
    repo_dir: str,
    intent_data: Mapping[str, Any],
    head_checks: HeadChecksAdapter,
    seams: BaseCiSeams,
    *,
    wait: bool = True,
) -> BaseCiVerdict:
    branch, exempt = base_branch(intent_data), repairs_base(intent_data)
    if is_github_origin(seams.origin_url(repo_dir)):
        verdict = _read_base_checks(repo_dir, branch, head_checks, seams, wait=wait)
    else:
        verdict = BaseCiVerdict(branch=branch, head_sha=None, verdict=NOT_GITHUB)
    return replace(verdict, repairs_base=exempt, proceed=_proceeds(verdict.verdict, exempt))


def _gate_log_line(verdict: BaseCiVerdict, dry_run: bool) -> str:
    sha = str(verdict.head_sha or "")[:SHORT_SHA_CHARS] or "unknown"
    head = f"Base CI gate: {verdict.branch} {sha} {verdict.verdict}"
    if verdict.verdict in _PROCEED_REASONS:
        return f"{head}; {_PROCEED_REASONS[verdict.verdict]}; proceeding"
    if verdict.verdict == GREEN:
        return f"{head}; proceeding"
    if dry_run:
        return f"Base CI gate: {verdict.message(waited=False)}; dry run; not refusing"
    if verdict.proceed:
        return f"Base CI gate: {verdict.message()}; proceeding because repairs_base is true"
    return f"Base CI gate: {verdict.message()}; refusing"


def check_branch_base_ci(
    context: GatedContext,
    branch: str,
    *,
    repair: bool,
    head_checks: HeadChecksAdapter,
    seams: BaseCiSeams | None = None,
) -> BaseCiVerdict:
    intent_data: dict[str, Any] = {"target_branch": branch}
    if repair is True:
        intent_data[REPAIRS_BASE_FIELD] = True
    verdict = evaluate_base_ci(
        context.target_worktree,
        intent_data,
        head_checks,
        seams or BaseCiSeams(),
        wait=not context.dry_run,
    )
    context.log(_gate_log_line(verdict, context.dry_run))
    return replace(verdict, proceed=True) if context.dry_run else verdict


def check_base_ci(
    context: GatedContext, head_checks: HeadChecksAdapter, seams: BaseCiSeams | None = None
) -> BaseCiVerdict:
    verdict = evaluate_base_ci(
        context.target_worktree,
        context.intent_data,
        head_checks,
        seams or BaseCiSeams(),
        wait=not context.dry_run,
    )
    context.log(_gate_log_line(verdict, context.dry_run))
    return replace(verdict, proceed=True) if context.dry_run else verdict


def guard_stage_runner[GatedContextT, StageOutcomeT](
    runner: Callable[..., StageOutcomeT],
    gate: Callable[[GatedContextT], BaseCiVerdict],
    refuse: Callable[[GatedContextT, BaseCiVerdict], StageOutcomeT],
) -> Callable[..., StageOutcomeT]:
    def run_when_base_ci_allows(context: GatedContextT, **runner_options: Any) -> StageOutcomeT:
        verdict = gate(context)
        if not verdict.proceed:
            return refuse(context, verdict)
        return runner(context, **runner_options)

    return run_when_base_ci_allows
