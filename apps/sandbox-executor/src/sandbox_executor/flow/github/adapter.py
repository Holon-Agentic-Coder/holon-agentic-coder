from __future__ import annotations

import json
import logging
import re
import shutil
import subprocess
from typing import Any, Protocol, TypedDict, Unpack

from sandbox_executor.event_hub_error_match import is_event_hub_error
from sandbox_executor.flow.github.adapter_runner import (
    GH_MISSING,
    GhResult,
    RunFn,
    WhichFn,
    gh_env,
    spawn_gh,
)
from sandbox_executor.flow.github.forge import GitForge
from sandbox_executor.flow.github.merge_message import MergeMessage, merge_message_refusal
from sandbox_executor.flow.github.rest_client import RestClient, RestClientError

logger = logging.getLogger(__name__)

PR_TIMEOUT_SECONDS = 60
MERGE_TIMEOUT_SECONDS = 120
RERUN_RUN_TIMEOUT_SECONDS = 30.0
CI_CHECK_FIELDS = "bucket,name,state,event,workflow,link"
MERGEABILITY_FIELDS = "number,state,mergeable,mergeStateStatus,statusCheckRollup"
# why: the only gh pr merge method flags allowed; never --rebase, --auto or --admin.
ALLOWED_MERGE_FLAGS = ("--merge", "--squash")

_PR_VIEW_FIELDS = "number,title,state"
_INACTIVE_PR_STATES = frozenset({"MERGED", "CLOSED"})
_PR_LIFECYCLE_FIELDS = "number,state,isDraft,comments"
_PR_HEAD_SHA_FIELD = "headRefOid"
_PULL_NUMBER_PATTERN = re.compile(r"/pull/(\d+)")
_MISSING_GH_EXIT_CODE = 127
_RERUN_REFUSED_WITHOUT_REASON = "gh gave no reason"
_ADAPTER_OPTION_KEYS = frozenset({"event_client", "rest_client", "repo"})


class _EventHubPrReader(Protocol):
    def get_pr(self, pr_number: int, repo: str | None = None) -> dict[str, Any]: ...
    def list_open_prs(self, repo: str | None = None) -> dict[str, Any]: ...


class _AdapterOptions(TypedDict, total=False):
    event_client: _EventHubPrReader | None
    rest_client: RestClient | None
    repo: str | None


def _parse_positive_pr_number(target: str) -> int | None:
    clean = target.strip()
    if clean.isascii() and clean.isdigit():
        num = int(clean)
        return num if num > 0 else None
    return None


def _extract_head_sha(data: Any) -> str | None:
    if not isinstance(data, dict):
        return None
    pr = data["pr"] if isinstance(data.get("pr"), dict) else data
    head = pr.get("head")
    raw = head.get("sha") if isinstance(head, dict) else None
    if not isinstance(raw, str) or not raw:
        raw = pr.get(_PR_HEAD_SHA_FIELD)
    return raw if isinstance(raw, str) and raw else None


def _extract_pr_head_branch(pr: dict[str, Any]) -> str:
    head = pr.get("head")
    if isinstance(head, dict) and isinstance(head.get("ref"), str):
        return head["ref"]
    ref = pr.get("headRefName")
    return ref if isinstance(ref, str) else ""


def _synthetic_pr_view_result(pr: dict[str, Any]) -> GhResult | None:
    number = pr.get("number")
    if not isinstance(number, int) or isinstance(number, bool) or number <= 0:
        return None
    payload = {
        "number": number,
        "title": str(pr.get("title") or ""),
        "state": str(pr.get("state") or "OPEN").upper(),
    }
    return GhResult(True, 0, json.dumps(payload), "", error="")


def parse_gh_json(stdout: str | None) -> Any:
    try:
        return json.loads(stdout) if stdout and stdout.strip() else None
    except (json.JSONDecodeError, TypeError):
        return None


def _build_pr_edit_args(branch: str, title: str, body: str) -> list[str]:
    return ["pr", "edit", branch, *(["--title", title] if title else []), *(["--body", body] if body else [])]


def _build_pr_create_args(branch: str, base: str, title: str, body: str, *, draft: bool = False) -> list[str]:
    return [
        "pr",
        "create",
        *(["--draft"] if draft else []),
        *("--base", base, "--head", branch),
        *("--title", title or branch),
        *("--body", body or f"Automated PR for branch {branch}"),
    ]


def _is_inactive_pr_state(data: dict[str, Any]) -> bool:
    return str(data.get("state") or "").upper() in _INACTIVE_PR_STATES


def _parse_created_pr_number(result: GhResult) -> int | None:
    match = _PULL_NUMBER_PATTERN.search(f"{result.stdout}\n{result.stderr}")
    return int(match.group(1)) if match else None


class GitHubAdapter(GitForge):
    def __init__(
        self,
        repo_dir: str,
        proxy_env: dict[str, str] | None = None,
        *,
        run: RunFn | None = None,
        which: WhichFn | None = None,
        **options: Unpack[_AdapterOptions],
    ) -> None:
        unexpected = set(options) - _ADAPTER_OPTION_KEYS
        if unexpected:
            raise TypeError(f"GitHubAdapter() got unexpected keyword argument(s): {', '.join(sorted(unexpected))}")
        self.repo_dir = repo_dir
        self._proxy_env = proxy_env
        self._run = run
        self._which = which
        self._event_client = options.get("event_client")
        self._rest_client = options.get("rest_client")
        self._repo = options.get("repo")

    @property
    def proxy_env(self) -> dict[str, str] | None:
        return self._proxy_env

    @proxy_env.setter
    def proxy_env(self, value: dict[str, str] | None) -> None:
        self._proxy_env = value

    def _runner(self) -> RunFn:
        return self._run or subprocess.run

    @property
    def available(self) -> bool:
        return bool((self._which or shutil.which)("gh"))

    def _gh(self, args: list[str], timeout: float) -> GhResult:
        if not self.available:
            return GhResult(False, _MISSING_GH_EXIT_CODE, "", GH_MISSING, error=GH_MISSING)
        return spawn_gh(self._runner(), args, self.repo_dir, timeout, gh_env(self.proxy_env))

    def _pr_view_from_event_hub(self, branch: str) -> GhResult | None:
        if self._event_client is None:
            return None
        try:
            payload = self._event_client.list_open_prs(repo=self._repo)
        except RuntimeError as exc:
            if not is_event_hub_error(exc):
                raise
            logger.debug("event_hub pr_view_number fallback branch=%s", branch)
            return None
        prs = payload.get("prs") if isinstance(payload, dict) else None
        if not isinstance(prs, list):
            return None
        for pr in prs:
            if isinstance(pr, dict) and _extract_pr_head_branch(pr) == branch and not _is_inactive_pr_state(pr):
                return _synthetic_pr_view_result(pr)
        return None

    def pr_view_number(self, branch: str) -> GhResult:
        hub_result = self._pr_view_from_event_hub(branch)
        if hub_result is not None:
            return hub_result
        result = self._gh(["pr", "view", branch, "--json", _PR_VIEW_FIELDS], PR_TIMEOUT_SECONDS)
        if result.ok and result.stdout.strip():
            data = parse_gh_json(result.stdout)
            if isinstance(data, dict) and _is_inactive_pr_state(data):
                return GhResult(
                    result.available,
                    1,
                    "",
                    result.stderr or f"no open pull requests found for branch {branch}",
                    error="",
                )
        return result

    def open_or_update(
        self, branch: str, base: str, title: str, body: str, *, draft: bool = False
    ) -> tuple[str, int | None, GhResult]:
        view = self.pr_view_number(branch)
        if view.error:
            return "error", None, view
        if view.ok and view.stdout.strip():
            data = parse_gh_json(view.stdout)
            if not isinstance(data, dict):
                return (
                    "error",
                    None,
                    GhResult(view.available, 1, view.stdout, view.stderr, error="invalid gh pr view JSON"),
                )
            if not _is_inactive_pr_state(data):
                number = data.get("number")
                return "edit", number, self._gh(_build_pr_edit_args(branch, title, body), PR_TIMEOUT_SECONDS)
        created = self._gh(_build_pr_create_args(branch, base, title, body, draft=draft), PR_TIMEOUT_SECONDS)
        return "create", _parse_created_pr_number(created), created

    def ci_checks(self, target: str, timeout: float) -> GhResult:
        return self._gh(["pr", "checks", target, "--json", CI_CHECK_FIELDS], timeout)

    def mergeability(self, branch: str) -> GhResult:
        return self._gh(["pr", "view", branch, "--json", MERGEABILITY_FIELDS], PR_TIMEOUT_SECONDS)

    def post_review(self, target: str, flag: str, body: str) -> GhResult:
        return self._gh(["pr", "review", target, flag, "--body", body], PR_TIMEOUT_SECONDS)

    def post_comment(self, target: str, body: str) -> GhResult:
        return self._gh(["pr", "comment", target, "--body", body], PR_TIMEOUT_SECONDS)

    def rerun_failed(self, run_id: str, timeout: float = PR_TIMEOUT_SECONDS) -> bool:
        return self._rerun(run_id, ["--failed"], timeout)

    def rerun_run(self, run_id: str, timeout: float = RERUN_RUN_TIMEOUT_SECONDS) -> bool:
        return self._rerun(run_id, [], timeout)

    def _rerun(self, run_id: str, flags: list[str], timeout: float) -> bool:
        result = self._gh(["run", "rerun", run_id, *flags], timeout)
        if not result.ok:
            reason = result.stderr.strip() or result.error or _RERUN_REFUSED_WITHOUT_REASON
            logger.warning("gh run rerun %s failed (exit %s): %s", run_id, result.returncode, reason)
        return result.ok

    def gh(self, args: list[str], cwd: str | None = None) -> subprocess.CompletedProcess[str]:
        env = gh_env(self.proxy_env)
        result = spawn_gh(self._runner(), args, cwd or self.repo_dir, MERGE_TIMEOUT_SECONDS, env)
        return subprocess.CompletedProcess(["gh", *args], result.returncode, result.stdout, result.stderr)

    def _pr_head_sha_from_clients(self, pr_number: int) -> str | None:
        if self._event_client is not None:
            try:
                sha = _extract_head_sha(self._event_client.get_pr(pr_number, repo=self._repo))
                if sha is not None:
                    return sha
            except RuntimeError as exc:
                if not is_event_hub_error(exc):
                    raise
                logger.debug("event_hub pr_head_sha fallback pr=%s", pr_number)
        if self._rest_client is not None:
            try:
                sha = _extract_head_sha(self._rest_client.get_pr(pr_number).data)
                if sha is not None:
                    return sha
            except RestClientError:
                logger.debug("rest_client pr_head_sha fallback pr=%s", pr_number)
        return None

    def pr_head_sha(self, target: str, timeout: float = PR_TIMEOUT_SECONDS) -> str | None:
        if not target:
            return None
        num = _parse_positive_pr_number(target)
        if num is not None:
            sha = self._pr_head_sha_from_clients(num)
            if sha is not None:
                return sha
        result = self._gh(["pr", "view", target, "--json", _PR_HEAD_SHA_FIELD], timeout)
        data = parse_gh_json(result.stdout) if result.ok else None
        return (str(data.get(_PR_HEAD_SHA_FIELD) or "") or None) if isinstance(data, dict) else None


def merge_argv(number: int | str, flag: str, head_sha: str, message: MergeMessage) -> list[str]:
    if flag not in ALLOWED_MERGE_FLAGS or not head_sha:
        raise ValueError(f"refusing gh pr merge with flag {flag!r} and head {head_sha!r}")
    if refusal := merge_message_refusal(message):
        raise ValueError(refusal)
    explicit_message = ["--subject", message.subject, "--body", message.body]
    return ["pr", "merge", str(number), flag, *explicit_message, "--match-head-commit", head_sha]


def pr_lifecycle_view(adapter: GitHubAdapter, target: str) -> GhResult:
    return adapter._gh(["pr", "view", target, "--json", _PR_LIFECYCLE_FIELDS], PR_TIMEOUT_SECONDS)


def pr_set_draft_state(adapter: GitHubAdapter, target: str, *, draft: bool) -> GhResult:
    args = ["pr", "ready", "--undo", target] if draft else ["pr", "ready", target]
    return adapter._gh(args, PR_TIMEOUT_SECONDS)
