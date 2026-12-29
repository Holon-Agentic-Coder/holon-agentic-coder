from __future__ import annotations

import json
import os
import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any

from sandbox_executor.flow.github.adapter import GitHubAdapter, parse_gh_json
from sandbox_executor.flow.github.watch_merges import GITHUB_REMOTE_NAME, MergeWatchError, guard_read_only_gh_args
from sandbox_executor.flow.in_flight import MAX_LISTED_PULL_REQUESTS, _plan_branch_of_head
from sandbox_executor.git import GitCommandError, net_changed_paths, resolve_ref, run_git
from sandbox_executor.module_budget_guard import MODULE_BUDGET_CONFIG
from sandbox_executor.orchestration.budget_merge_recheck import (
    RERUN_FROM_REVIEW,
    RecheckError,
    RecheckResult,
    recheck_open_prs,
)

HYGIENE_CONFIG_PREFIX = "holon-config/hygiene/"
LINT_CONFIG_FILE_NAMES = frozenset(
    {
        "pyproject.toml",
        "ruff.toml",
        ".ruff.toml",
        ".pre-commit-config.yaml",
        ".prettierrc",
        ".prettierrc.json",
        ".prettierrc.json5",
        ".prettierrc.toml",
        ".prettierrc.yaml",
        ".prettierrc.yml",
        ".prettierignore",
    }
)
STATE_FILE_SUFFIX = ".budget-recheck.json"
MARKER_FORMAT = "<!-- holon-budget-recheck:{head}:{base} -->"
MAX_LISTED_VIOLATIONS = 50
NO_RECORDED_BASE = "no recorded base commit"

_LISTED_FIELDS = "number,headRefName,baseRefName,headRefOid"
_MAX_FAILURE_CHARS = 500
_STEP_PATH_ARGS = ("--name-only", "--no-renames", "-z")
_COMMIT = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
_MARKER = re.compile(MARKER_FORMAT.format(head="([0-9a-f]+)", base="([0-9a-f]+)"))
_PRINTABLE_PATH = re.compile(r"[A-Za-z0-9_./-]+")
_BASE_BRANCH = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/-]*")
_REPOSITORY = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*/[A-Za-z0-9_.-]+")
_TRIGGER_FAILURES = (RecheckError, GitCommandError, MergeWatchError, TimeoutError, OSError, UnicodeDecodeError)


@dataclass(frozen=True)
class RecheckTrigger:
    adapter: GitHubAdapter
    repo_dir: str
    repo: str
    base: str
    state_file: Path


@dataclass(frozen=True)
class TriggerOutcome:
    base_commit: str | None = None
    changed_paths: tuple[str, ...] = ()
    checked: int = 0
    flagged: tuple[int, ...] = ()
    conflicts: tuple[int, ...] = ()
    failures: tuple[str, ...] = ()

    @property
    def lines(self) -> tuple[str, ...]:
        change = (
            f"has {NO_RECORDED_BASE} before it"
            if NO_RECORDED_BASE in self.changed_paths
            else f"changed {_changed_config_text(self.changed_paths)}"
        )
        summary = f"budget re-check: base {self.base_commit} {change}"
        return (
            *((f"{summary}; flow pull requests checked: {self.checked}",) if self.changed_paths else ()),
            *(
                f"budget re-check: pull request #{number} flagged rerun_from={RERUN_FROM_REVIEW}"
                for number in self.flagged
            ),
            *(
                f"budget re-check: pull request #{number} conflicts with base {self.base_commit}; "
                "its budget was not checked"
                for number in self.conflicts
            ),
            *(f"budget re-check failed: {' '.join(failure.split())[:_MAX_FAILURE_CHARS]}" for failure in self.failures),
        )


def watched_config_paths(paths: Iterable[str]) -> tuple[str, ...]:
    watched = [
        path
        for path in paths
        if path == MODULE_BUDGET_CONFIG
        or path.startswith(HYGIENE_CONFIG_PREFIX)
        or PurePosixPath(path).name in LINT_CONFIG_FILE_NAMES
    ]
    return tuple(sorted(watched))


def _changed_config_text(changed: Sequence[str]) -> str:
    named = [path for path in changed if _PRINTABLE_PATH.fullmatch(path)]
    unnamed = len(changed) - len(named)
    return ", ".join([*named, *([f"{unnamed} with unprintable names"] if unnamed else [])])


def comment_body(result: RecheckResult, base_commit: str, changed: Sequence[str]) -> str:
    printable = [violation for violation in result.violations if _PRINTABLE_PATH.fullmatch(violation.path)]
    listed = printable[:MAX_LISTED_VIOLATIONS]
    bullets = [f"- `{violation.path}`: {violation.lines} lines, limit {violation.limit}" for violation in listed]
    unlisted = len(result.violations) - len(listed)
    if unlisted:
        bullets.append(f"- and {unlisted} more modules over their limit")
    change = (
        f"{NO_RECORDED_BASE} before it, so the changed configuration is not known"
        if NO_RECORDED_BASE in changed
        else f"changed configuration: `{_changed_config_text(changed)}`"
    )
    return "\n".join(
        [
            MARKER_FORMAT.format(head=result.head_sha, base=base_commit),
            "**The module budget re-check failed on the merged result.**",
            "",
            f"Base commit `{base_commit}`; {change}.",
            "",
            f"Head commit `{result.head_sha}` merged with that base exceeds the module budget:",
            "",
            *bullets,
            "",
            f"The flow is to be re-run from review (`rerun_from={RERUN_FROM_REVIEW}`).",
        ]
    )


def _fetch_base_commit(trigger: RecheckTrigger) -> str:
    if not _BASE_BRANCH.fullmatch(trigger.base) or not _REPOSITORY.fullmatch(trigger.repo):
        raise RecheckError(f"refusing the base branch {trigger.base!r} of the repository {trigger.repo!r}")
    remote_ref = f"refs/remotes/{GITHUB_REMOTE_NAME}/{trigger.base}"
    refspec = f"+refs/heads/{trigger.base}:{remote_ref}"
    run_git(["fetch", "--no-tags", GITHUB_REMOTE_NAME, refspec], cwd=trigger.repo_dir)
    base_commit = resolve_ref(trigger.repo_dir, f"{remote_ref}^{{commit}}")
    if base_commit is None:
        raise RecheckError(f"cannot resolve {remote_ref} to a commit after the fetch")
    return base_commit


def _recorded_base_commit(trigger: RecheckTrigger) -> str | None:
    try:
        record = json.loads(trigger.state_file.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(record, dict) or record.get("base") != trigger.base:
        return None
    recorded = record.get("base_commit")
    if not isinstance(recorded, str) or not _COMMIT.fullmatch(recorded):
        return None
    return resolve_ref(trigger.repo_dir, f"{recorded}^{{commit}}")


def _changed_watched_paths(trigger: RecheckTrigger, base_commit: str) -> tuple[str, ...] | None:
    recorded = _recorded_base_commit(trigger)
    if recorded == base_commit:
        return None
    if recorded is None:
        # why: without a usable record nothing proves the config is unchanged, so every flow PR is re-checked once
        return (NO_RECORDED_BASE,)
    return watched_config_paths(net_changed_paths(trigger.repo_dir, recorded, base_commit, exclude=()))


def _record_base_commit(trigger: RecheckTrigger, base_commit: str) -> None:
    record = {"base": trigger.base, "base_commit": base_commit}
    trigger.state_file.parent.mkdir(parents=True, exist_ok=True)
    staging = trigger.state_file.with_name(trigger.state_file.name + ".tmp")
    staging.write_text(json.dumps(record, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(staging, trigger.state_file)


def _read_gh_json(trigger: RecheckTrigger, args: list[str]) -> Any:
    answer = trigger.adapter.gh(guard_read_only_gh_args(args))
    parsed = parse_gh_json(answer.stdout) if answer.returncode == 0 else None
    if parsed is None:
        detail = answer.stderr.strip()[:300] or f"exit code {answer.returncode} without a JSON answer"
        raise RecheckError(f"gh {' '.join(args[:2])} failed: {detail}")
    return parsed


def _is_flow_pr_row(row: dict[str, Any], base: str) -> bool:
    head_branch = row.get("headRefName")
    targets_base = row.get("baseRefName") == base
    return targets_base and isinstance(head_branch, str) and _plan_branch_of_head(head_branch) is not None


def _flow_pr_target(row: dict[str, Any]) -> tuple[int, str]:
    number, head_commit = row.get("number"), row.get("headRefOid")
    if type(number) is not int or number < 1:
        raise RecheckError(f"a flow pull request row has no positive number: {str(row)[:200]}")
    if not isinstance(head_commit, str) or not _COMMIT.fullmatch(head_commit):
        raise RecheckError(f"a flow pull request row has no head commit: {str(row)[:200]}")
    return number, head_commit


def _open_flow_pr_targets(trigger: RecheckTrigger) -> list[tuple[int, str]]:
    listing = ["pr", "list", "--repo", trigger.repo, "--state", "open", "--base", trigger.base]
    limit = str(MAX_LISTED_PULL_REQUESTS + 1)
    rows = _read_gh_json(trigger, [*listing, "--limit", limit, "--json", _LISTED_FIELDS])
    if not isinstance(rows, list) or len(rows) > MAX_LISTED_PULL_REQUESTS:
        raise RecheckError(
            f"the listing of open pull requests is not complete (more than {MAX_LISTED_PULL_REQUESTS} or no list)"
        )
    if not all(isinstance(row, dict) for row in rows):
        raise RecheckError("the listing of open pull requests holds a row that is not an object")
    return [_flow_pr_target(row) for row in rows if _is_flow_pr_row(row, trigger.base)]


def _fetch_pr_head(trigger: RecheckTrigger, number: int, head_commit: str) -> None:
    run_git(["fetch", "--no-tags", GITHUB_REMOTE_NAME, f"refs/pull/{number}/head"], cwd=trigger.repo_dir)
    if resolve_ref(trigger.repo_dir, f"{head_commit}^{{commit}}") is None:
        raise RecheckError(f"the listed head {head_commit} is not in the fetched refs/pull/{number}/head")


def _fetch_flow_pr_heads(trigger: RecheckTrigger, failures: list[str]) -> list[tuple[int, str]]:
    fetched: list[tuple[int, str]] = []
    for number, head_commit in _open_flow_pr_targets(trigger):
        try:
            _fetch_pr_head(trigger, number, head_commit)
        except _TRIGGER_FAILURES as failure:
            failures.append(f"pull request #{number}: {failure}")
            continue
        fetched.append((number, head_commit))
    return fetched


def _has_no_watched_change_since(trigger: RecheckTrigger, marked_base: str, base_commit: str) -> bool:
    if not _COMMIT.fullmatch(marked_base) or resolve_ref(trigger.repo_dir, f"{marked_base}^{{commit}}") is None:
        return False
    ancestry = ["merge-base", "--is-ancestor", marked_base, base_commit]
    if run_git(ancestry, cwd=trigger.repo_dir, check=False).returncode != 0:
        return False
    # why: a net diff hides a watched change that was reverted and re-landed, so every first-parent step is read
    steps = ["log", "--first-parent", "--diff-merges=first-parent", "--format=", *_STEP_PATH_ARGS]
    listed = run_git([*steps, f"{marked_base}..{base_commit}", "--"], cwd=trigger.repo_dir).stdout
    return not watched_config_paths(path.strip("\n") for path in listed.split("\0"))


def _is_already_flagged(
    trigger: RecheckTrigger, comments: list[Any], head_commit: str | None, base_commit: str
) -> bool:
    bodies = [str(comment.get("body") or "") for comment in comments if isinstance(comment, dict)]
    marked_bases = {base for body in bodies for head, base in _MARKER.findall(body) if head == head_commit}
    if base_commit in marked_bases:
        return True
    # why: a failure holds the record back, so a later base with no watched change since must not repeat the comment
    return any(_has_no_watched_change_since(trigger, marked_base, base_commit) for marked_base in sorted(marked_bases))


def _flag_stale_pr(
    trigger: RecheckTrigger, number: int, result: RecheckResult, base_commit: str, changed: Sequence[str]
) -> None:
    viewed = _read_gh_json(trigger, ["pr", "view", str(number), "--repo", trigger.repo, "--json", "comments"])
    comments = viewed.get("comments") if isinstance(viewed, dict) else None
    if not isinstance(comments, list):
        raise RecheckError(f"gh pr view returned no comment list for pull request #{number}")
    if _is_already_flagged(trigger, comments, result.head_sha, base_commit):
        return
    body = comment_body(result, base_commit, changed)
    # why: this is the trigger's only write, so it is the one gh call that cannot pass guard_read_only_gh_args
    posted = trigger.adapter.gh(["pr", "comment", str(number), "--repo", trigger.repo, "--body", body])
    if posted.returncode != 0:
        detail = posted.stderr.strip()[:300] or f"exit code {posted.returncode}"
        raise RecheckError(f"gh pr comment failed for pull request #{number}: {detail}")


def _recheck_flow_prs(trigger: RecheckTrigger, base_commit: str, changed: tuple[str, ...]) -> TriggerOutcome:
    failures: list[str] = []
    targets = _fetch_flow_pr_heads(trigger, failures)
    results = recheck_open_prs(trigger.repo_dir, base_commit, targets).results
    numbered = [(number, result) for (number, _), result in zip(targets, results, strict=True)]
    failures.extend(
        f"pull request #{number}: {result.detail}" for number, result in numbered if result.status == "error"
    )
    flagged: list[int] = []
    for number, result in numbered:
        if result.status != "stale_budget":
            continue
        try:
            _flag_stale_pr(trigger, number, result, base_commit, changed)
        except _TRIGGER_FAILURES as failure:
            failures.append(f"pull request #{number}: {failure}")
            continue
        flagged.append(number)
    conflicts = tuple(number for number, result in numbered if result.status == "conflict")
    return TriggerOutcome(base_commit, changed, len(targets), tuple(flagged), conflicts, tuple(failures))


def run_budget_recheck(trigger: RecheckTrigger) -> TriggerOutcome:
    try:
        base_commit = _fetch_base_commit(trigger)
        changed = _changed_watched_paths(trigger, base_commit)
        if changed is None:
            return TriggerOutcome(base_commit)
        outcome = _recheck_flow_prs(trigger, base_commit, changed) if changed else TriggerOutcome(base_commit)
        if not outcome.failures:
            _record_base_commit(trigger, base_commit)
        return outcome
    except _TRIGGER_FAILURES as failure:
        return TriggerOutcome(failures=(str(failure),))
