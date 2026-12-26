from __future__ import annotations

import os
import re
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from typing import Any, Protocol
from urllib.parse import urlsplit

from sandbox_executor.approval_stamp import SHORT_SHA_CHARS
from sandbox_executor.base_ci_capacity import CapacityRerun, capacity_rerun_probe, rerun_log
from sandbox_executor.base_ci_settle import (
    CANCELLED,
    FAILED,
    GREEN,
    GREEN_STARTING_VERDICTS,
    NO_CI_RECORDED,
    NOT_GITHUB,
    PENDING,
    PROCEED_REASONS,
    UNREADABLE,
    VERDICT_BY_CHECKS_CLASS,
    proceeds,
    settled_verdict,
)
from sandbox_executor.git import run_git

BASE_CI_WAIT_SECONDS = 1200
BASE_CI_PENDING_ENV = "HOLON_BASE_CI_PENDING_SECONDS"
BASE_CI_POLL_SECONDS = 30
DEFAULT_BASE = "main"
STRIPPED_BASE_PREFIXES = ("refs/heads/", "refs/remotes/origin/", "origin/")
REPAIRS_BASE_FIELD = "repairs_base"

_GITHUB_HOST = "github.com"
_GITHUB_URL_SCHEMES = frozenset({"https", "http", "ssh", "git"})
_SCP_GITHUB_ORIGIN = re.compile(r"^(?:[^@/\s]+@)?github\.com:[^/\s]+/\S+$")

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


def _git_stdout(repo_dir: str, args: list[str]) -> str | None:
    try:
        result = run_git(args, cwd=repo_dir, check=False)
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


def pending_wait_seconds(env: Mapping[str, str] | None = None) -> int:
    raw = ((os.environ if env is None else env).get(BASE_CI_PENDING_ENV) or "").strip()
    try:
        value = int(raw)
    except ValueError:
        return BASE_CI_WAIT_SECONDS
    return value if value > 0 else BASE_CI_WAIT_SECONDS


@dataclass(frozen=True)
class BaseCiSeams:
    origin_url: OriginUrlReader = lambda repo_dir: _git_stdout(repo_dir, ["remote", "get-url", "origin"])
    fetch: BaseFetcher = fetch_origin_base
    head_sha: BaseHeadReader = lambda repo_dir, branch: _git_stdout(
        repo_dir, ["rev-parse", "--verify", "--quiet", f"refs/remotes/origin/{branch}^{{commit}}"]
    )
    probe: HeadChecksProbe | None = None
    clock: Callable[[], float] = time.monotonic
    sleep: Callable[[float], None] = time.sleep
    starting_base_sha: BaseHeadReader = lambda repo_dir, branch: _git_stdout(
        repo_dir, ["merge-base", "HEAD", f"refs/remotes/origin/{branch}"]
    )
    pending_seconds: Callable[[], int] = pending_wait_seconds
    capacity: CapacityRerun | None = None


@dataclass(frozen=True)
class BaseCiVerdict:
    branch: str
    head_sha: str | None
    verdict: str
    failing_checks: tuple[str, ...] = ()
    pending_checks: tuple[str, ...] = ()
    repairs_base: bool = False
    proceed: bool = True
    wait_seconds: int = BASE_CI_WAIT_SECONDS
    starting_base_sha: str | None = None
    waited_seconds: float = 0.0
    red_wait_seconds: float = 0.0
    runs: tuple[str, ...] = ()

    def message(self, *, waited: bool = True) -> str:
        names = self.pending_checks if self.verdict == PENDING else self.failing_checks
        waited_note = f" after {self.wait_seconds} s" if self.verdict == PENDING and waited else ""
        if self.red_wait_seconds and waited:
            waited_note = f" after waiting {self.red_wait_seconds:.0f} s for it to turn green"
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


def _classified_verdict(head_checks: HeadChecksAdapter, checks: list[HeadCheck]) -> str:
    classified = head_checks.classify_head_checks(checks)
    if classified == "failed":
        return FAILED
    if any(head_checks.is_cancelled(c) for c in checks):
        return CANCELLED
    verdict = VERDICT_BY_CHECKS_CLASS.get(classified, PENDING)
    if verdict == PENDING:
        return settled_verdict(checks, head_checks.classify_head_checks, head_checks.is_pending) or PENDING
    return verdict


def _checks_verdict(head_checks: HeadChecksAdapter, branch: str, sha: str, checks: list[HeadCheck]) -> BaseCiVerdict:
    failing = tuple(str(c.get("name")) for c in checks if head_checks.is_failed(c) or head_checks.is_cancelled(c))
    pending = tuple(str(c.get("name")) for c in checks if head_checks.is_pending(c) or head_checks.suite_pending(c))
    verdict = _classified_verdict(head_checks, checks)
    awaited = pending if verdict == PENDING else failing
    runs = dict.fromkeys(str(c["run_id"]) for c in checks if c.get("run_id") and str(c.get("name")) in awaited)
    return BaseCiVerdict(branch, sha, verdict, failing, pending, runs=tuple(runs))


def _wait_while_pending(
    seams: BaseCiSeams, head_checks: HeadChecksAdapter, probe: HeadChecksProbe, first: BaseCiVerdict
) -> BaseCiVerdict:
    wait_seconds = seams.pending_seconds()
    verdict = replace(first, wait_seconds=wait_seconds)
    started = seams.clock()
    deadline = started + wait_seconds
    while verdict.verdict == PENDING and (remaining := deadline - seams.clock()) > 0:
        seams.sleep(min(BASE_CI_POLL_SECONDS, remaining))
        checks = probe(str(verdict.head_sha))
        if checks is None:
            verdict = replace(verdict, verdict=UNREADABLE, failing_checks=(), pending_checks=())
            break
        verdict = replace(
            _checks_verdict(head_checks, verdict.branch, str(verdict.head_sha), checks),
            wait_seconds=wait_seconds,
        )
    return replace(verdict, waited_seconds=round(seams.clock() - started, 1))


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
    factory = None if seams.probe else getattr(head_checks, "capacity_rerun", None)
    if wait and (capacity := seams.capacity or (factory and factory(repo_dir))):
        probe = capacity_rerun_probe(probe, capacity, head_checks.is_cancelled, head_checks.is_failed, rerun_log)
    checks = probe(sha)
    if checks is None:
        return replace(unreadable, head_sha=sha)
    if not checks and branch != DEFAULT_BASE:
        return BaseCiVerdict(branch=branch, head_sha=sha, verdict=NO_CI_RECORDED)
    first = _checks_verdict(head_checks, branch, sha, checks)
    return _wait_while_pending(seams, head_checks, probe, first) if wait else first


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
    return replace(verdict, repairs_base=exempt, proceed=proceeds(verdict.verdict, exempt))


def _is_already_planned(context: GatedContext) -> bool:
    if getattr(context, "plan_branch", None):
        return True
    stage_results = getattr(context, "stage_results", None)
    plan_result = stage_results.get("plan") if isinstance(stage_results, Mapping) else None
    status = getattr(plan_result, "status", None)
    return str(getattr(status, "value", status)).lower() == "success"


def _apply_starting_base_grace(
    repo_dir: str, verdict: BaseCiVerdict, head_checks: HeadChecksAdapter, seams: BaseCiSeams
) -> BaseCiVerdict:
    if verdict.verdict != PENDING or verdict.proceed or verdict.failing_checks:
        return verdict
    starting_sha = seams.starting_base_sha(repo_dir, verdict.branch)
    if not starting_sha or starting_sha == verdict.head_sha:
        return verdict
    probe = seams.probe or head_checks.gh_head_checks_probe(repo_dir)
    checks = probe(starting_sha)
    if checks and _checks_verdict(head_checks, verdict.branch, starting_sha, checks).verdict in GREEN_STARTING_VERDICTS:
        return replace(verdict, proceed=True, starting_base_sha=starting_sha)
    return verdict


def _gate_log_line(verdict: BaseCiVerdict, dry_run: bool, waited_out: frozenset[str]) -> str:
    sha = str(verdict.head_sha or "")[:SHORT_SHA_CHARS] or "unknown"
    head = f"Base CI gate: {verdict.branch} {sha} {verdict.verdict}"
    if verdict.verdict in PROCEED_REASONS:
        return f"{head}; {PROCEED_REASONS[verdict.verdict]}; proceeding"
    if verdict.verdict == GREEN:
        return f"{head}; proceeding"
    if dry_run:
        return f"Base CI gate: {verdict.message(waited=False)}; dry run; not refusing"
    if verdict.proceed and verdict.starting_base_sha and not verdict.repairs_base:
        base_short = verdict.starting_base_sha[:SHORT_SHA_CHARS]
        return f"Base CI gate: {verdict.message()}; proceeding because starting base {base_short} is green"
    if verdict.proceed:
        return f"Base CI gate: {verdict.message()}; proceeding because repairs_base is true"
    return f"Base CI gate: {verdict.message()}; {'waiting' if verdict.verdict in waited_out else 'refusing'}"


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
    context.log(_gate_log_line(verdict, context.dry_run, frozenset()))
    return replace(verdict, proceed=True) if context.dry_run else verdict


def read_base_ci(context: GatedContext, head_checks: HeadChecksAdapter, seams: BaseCiSeams) -> BaseCiVerdict:
    repo_dir = context.target_worktree
    verdict = evaluate_base_ci(repo_dir, context.intent_data, head_checks, seams, wait=not context.dry_run)
    if not context.dry_run and _is_already_planned(context):
        return _apply_starting_base_grace(repo_dir, verdict, head_checks, seams)
    return verdict


def check_base_ci(
    context: GatedContext,
    head_checks: HeadChecksAdapter,
    seams: BaseCiSeams | None = None,
    waited_out: frozenset[str] = frozenset(),
) -> BaseCiVerdict:
    verdict = read_base_ci(context, head_checks, seams or BaseCiSeams())
    context.log(_gate_log_line(verdict, context.dry_run, waited_out))
    return replace(verdict, proceed=True) if context.dry_run else verdict


def guard_stage_runner[GatedContextT, StageOutcomeT](
    runner: Callable[..., StageOutcomeT],
    gate: Callable[[GatedContextT], BaseCiVerdict],
    refuse: Callable[[GatedContextT, BaseCiVerdict], StageOutcomeT],
    record: Callable[[StageOutcomeT, BaseCiVerdict], StageOutcomeT] | None = None,
) -> Callable[..., StageOutcomeT]:
    def run_when_base_ci_allows(context: GatedContextT, **runner_options: Any) -> StageOutcomeT:
        verdict = gate(context)
        outcome = runner(context, **runner_options) if verdict.proceed else refuse(context, verdict)
        return record(outcome, verdict) if record else outcome

    return run_when_base_ci_allows
