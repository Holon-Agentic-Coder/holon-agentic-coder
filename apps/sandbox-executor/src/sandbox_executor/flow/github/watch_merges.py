from __future__ import annotations

import json
import os
import re
import subprocess
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from sandbox_executor.flow.github.adapter import GitHubAdapter, parse_gh_json

DEFAULT_BASE_BRANCH = "main"
PAGE_SIZE = 25
STATUS_MAX_AGE_SECONDS = 600
HOLON_STATE_DIR_NAME = ".holon"
WATCH_MERGES_DIR_NAME = "watch-merges"

REASON_FRESH = "fresh"
REASON_STALE = "stale"
REASON_MISSING = "missing"
REASON_CORRUPT = "corrupt"

GITHUB_REMOTE_NAME = "origin"
_REMOTE_URL_PATTERN = re.compile(r"github\.com[:/](?P<owner>[^/]+)/(?P<name>[^/]+?)(?:\.git)?/?$")

_READ_ONLY_GH_CALLS = (
    ("api", "graphql"),
    ("pr", "view"),
    ("pr", "list"),
    ("pr", "checks"),
    ("repo", "view"),
)

_MUTATION_PATTERN = re.compile(r"\bmutation\b")

# why: GraphQL cannot order pull requests by mergedAt, so the walk filters server-side by merged date.
_WATCH_SEARCH_QUERY = (
    "query WatchMerges($search: String!, $after: String) {"
    " search(query: $search, type: ISSUE, first: " + str(PAGE_SIZE) + ", after: $after) {"
    " pageInfo { hasNextPage endCursor }"
    " nodes { ... on PullRequest { number title mergedAt } }"
    " } }"
)
_WATCH_QUEUE_QUERY = (
    "query WatchQueue($owner: String!, $name: String!) {"
    " repository(owner: $owner, name: $name) {"
    " mergeQueue(entryTypes: [ALL]) { entries { totalCount } }"
    " } }"
)


class MergeWatchError(RuntimeError):
    pass


def guard_read_only_gh_args(args: Sequence[str]) -> list[str]:
    for prefix in _READ_ONLY_GH_CALLS:
        if tuple(args[: len(prefix)]) == prefix:
            if prefix == ("api", "graphql") and any(_MUTATION_PATTERN.search(part) for part in args[2:]):
                raise MergeWatchError(f"refusing a GraphQL mutation in: {' '.join(args)}")
            return list(args)
    raise MergeWatchError(f"refusing non-read-only gh invocation: {' '.join(args)}")


@dataclass(frozen=True)
class MergedPullRequest:
    number: int
    title: str
    merged_at: str


@dataclass(frozen=True)
class WatchState:
    repo: str
    last_poll_at: str
    last_merged_at: str
    seen_pr_numbers: tuple[int, ...]
    merge_queue_length: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "repo": self.repo,
            "last_poll_at": self.last_poll_at,
            "last_merged_at": self.last_merged_at,
            "seen_pr_numbers": list(self.seen_pr_numbers),
            "merge_queue_length": self.merge_queue_length,
        }

    @staticmethod
    def from_dict(data: dict[str, Any]) -> WatchState:
        return WatchState(
            repo=str(data["repo"]),
            last_poll_at=str(data["last_poll_at"]),
            last_merged_at=str(data["last_merged_at"]),
            seen_pr_numbers=tuple(int(number) for number in data["seen_pr_numbers"]),
            merge_queue_length=int(data["merge_queue_length"]),
        )


@dataclass(frozen=True)
class PollOutcome:
    state: WatchState
    new_pull_requests: tuple[MergedPullRequest, ...]


@dataclass(frozen=True)
class WatchStatusReport:
    fresh: bool
    reason: str
    age_seconds: float | None
    state: WatchState | None


def utc_timestamp(moment: datetime | None = None) -> str:
    moment = moment or datetime.now(UTC)
    return moment.astimezone(UTC).isoformat().replace("+00:00", "Z")


def parse_timestamp(stamp: str) -> datetime:
    return datetime.fromisoformat(stamp.replace("Z", "+00:00"))


def default_state_file(repo: str) -> Path:
    return Path.home() / HOLON_STATE_DIR_NAME / WATCH_MERGES_DIR_NAME / f"{repo.replace('/', '-')}.json"


def load_watch_state(path: Path) -> WatchState | None:
    if not path.exists():
        return None
    try:
        return WatchState.from_dict(json.loads(path.read_text(encoding="utf-8")))
    except (OSError, KeyError, TypeError, ValueError) as error:
        raise MergeWatchError(f"watch state at {path} is corrupt: {error}") from error


def save_watch_state(state: WatchState, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    staging = path.with_name(path.name + ".tmp")
    staging.write_text(json.dumps(state.to_dict(), indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(staging, path)


def repo_from_remote(worktree: str | None = None) -> str:
    proc = subprocess.run(
        ["git", "remote", "get-url", GITHUB_REMOTE_NAME],
        cwd=worktree or None,
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        raise MergeWatchError(f"could not read the '{GITHUB_REMOTE_NAME}' remote: {proc.stderr.strip()}")
    match = _REMOTE_URL_PATTERN.search(proc.stdout.strip())
    if not match:
        raise MergeWatchError(f"'{proc.stdout.strip()}' is not a github.com owner/name remote")
    return f"{match['owner']}/{match['name']}"


def _child(data: dict[str, Any], key: str) -> dict[str, Any]:
    value = data.get(key)
    if not isinstance(value, dict):
        raise MergeWatchError(f"the GraphQL answer has no {key} object")
    return value


def _parse_graphql_answer(adapter: GitHubAdapter, query: str, variables: dict[str, str | None]) -> dict[str, Any]:
    args = ["api", "graphql", "-f", f"query={query}", "-f", "variables=" + json.dumps(variables)]
    guard_read_only_gh_args(args)
    proc = adapter.gh(args)
    if proc.returncode != 0:
        raise MergeWatchError(f"gh api graphql failed: {proc.stderr.strip() or proc.returncode}")
    answer = parse_gh_json(proc.stdout)
    if not isinstance(answer, dict):
        raise MergeWatchError("the GraphQL answer is not a JSON object")
    if isinstance(answer.get("errors"), list):
        raise MergeWatchError("the GraphQL query was refused by GitHub")
    return _child(answer, "data")


def _merged_since_search_query(repo: str, base: str, watermark: str) -> str:
    owner, _, name = repo.partition("/")
    return f"repo:{owner}/{name} is:pr is:merged base:{base} merged:>={watermark[:10]}"


def fetch_merged_pull_request_nodes(
    adapter: GitHubAdapter, repo: str, base: str, watermark: str
) -> list[dict[str, Any]]:
    search_query = _merged_since_search_query(repo, base, watermark)
    variables: dict[str, str | None] = {"search": search_query, "after": None}
    nodes: list[dict[str, Any]] = []
    while True:
        search = _child(_parse_graphql_answer(adapter, _WATCH_SEARCH_QUERY, dict(variables)), "search")
        nodes.extend(search.get("nodes") or [])
        page_info = _child(search, "pageInfo")
        after = page_info.get("endCursor") if page_info.get("hasNextPage") else None
        if not after:
            return nodes
        variables["after"] = after


def fetch_merge_queue_length(adapter: GitHubAdapter, repo: str) -> int:
    owner, _, name = repo.partition("/")
    answer = _parse_graphql_answer(adapter, _WATCH_QUEUE_QUERY, {"owner": owner, "name": name})
    return int(_child(_child(answer, "repository"), "mergeQueue")["entries"]["totalCount"])


def merged_pull_request_from_node(node: dict[str, Any]) -> MergedPullRequest:
    return MergedPullRequest(int(node["number"]), str(node.get("title") or ""), str(node.get("mergedAt") or ""))


def select_new_merged_pull_requests(
    nodes: Sequence[dict[str, Any]], watermark: str, seen: frozenset[int]
) -> tuple[MergedPullRequest, ...]:
    fresh: dict[int, MergedPullRequest] = {}
    for node in nodes:
        pull_request = merged_pull_request_from_node(node)
        if pull_request.merged_at >= watermark and pull_request.number not in seen:
            fresh.setdefault(pull_request.number, pull_request)
    return tuple(sorted(fresh.values(), key=lambda pr: (pr.merged_at, pr.number)))


def high_water_mark(previous: str, nodes: Sequence[dict[str, Any]]) -> str:
    return max([previous, *(str(node.get("mergedAt") or "") for node in nodes)])


class MergeQueueWatcher:
    def __init__(self, adapter: GitHubAdapter, repo: str, *, base: str = DEFAULT_BASE_BRANCH, state_file: Path) -> None:
        self.adapter = adapter
        self.repo = repo
        self.base = base
        self.state_file = state_file

    def poll_once(self, now: datetime | None = None) -> PollOutcome:
        state = load_watch_state(self.state_file)
        stamp = utc_timestamp(now)
        watermark = state.last_merged_at if state else stamp
        seen = frozenset(state.seen_pr_numbers if state else ())
        nodes = fetch_merged_pull_request_nodes(self.adapter, self.repo, self.base, watermark)
        batch = select_new_merged_pull_requests(nodes, watermark, seen)
        updated = WatchState(
            self.repo,
            stamp,
            high_water_mark(watermark, nodes),
            # why: mergedAt is second-granular, so an inclusive check needs seen numbers to persist across polls.
            tuple(sorted(seen | {pull_request.number for pull_request in batch})),
            fetch_merge_queue_length(self.adapter, self.repo),
        )
        save_watch_state(updated, self.state_file)
        return PollOutcome(updated, batch)


def check_watch_status(
    state_file: Path | str,
    *,
    max_age_seconds: float = STATUS_MAX_AGE_SECONDS,
    now: datetime | None = None,
) -> WatchStatusReport:
    try:
        state = load_watch_state(Path(state_file))
    except MergeWatchError:
        return WatchStatusReport(False, REASON_CORRUPT, None, None)
    if state is None:
        return WatchStatusReport(False, REASON_MISSING, None, None)
    try:
        age = (parse_timestamp(utc_timestamp(now)) - parse_timestamp(state.last_poll_at)).total_seconds()
    except (ValueError, TypeError):
        return WatchStatusReport(False, REASON_CORRUPT, None, state)
    fresh = age <= max_age_seconds
    return WatchStatusReport(fresh, REASON_FRESH if fresh else REASON_STALE, age, state)
