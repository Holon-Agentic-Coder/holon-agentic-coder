# why: standard library only and Python 3.9 syntax, so the gate runs on the runner's own python3.
from __future__ import annotations

import base64
import json
import urllib.parse
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass, field

from scripts.ci_bookkeeping_context import GateContext, _text, context_from, load_event
from scripts.ci_bookkeeping_gate_job import with_gate_job_skips
from scripts.ci_timing_gate import API_ROOT, build_request, default_opener

# why: the compare API lists at most 300 changed files, whatever the size of the diff.
COMPARE_FILE_CAP = 300
PAGE_SIZE = 100

Opener = Callable[[urllib.request.Request], bytes]


# why: no network error or unexpected answer shape is caught here; the gate turns every exception into a full run.
@dataclass(frozen=True)
class GateClient:
    repo: str
    # why: the token travels only in build_request's unredirected header, never in a URL or the client's repr.
    token: str = field(repr=False)
    # why: every network read goes through the opener, so tests replace it with a fake.
    opener: Opener = default_opener

    def get_json(self, path: str) -> dict[str, object]:
        url = f"{API_ROOT}/repos/{self.repo}/{path}"
        answer = json.loads(self.opener(build_request(url, self.token)))
        if not isinstance(answer, dict):
            raise ValueError("the API answer is not a JSON object")
        return answer

    def get_list(self, path: str) -> list[object]:
        url = f"{API_ROOT}/repos/{self.repo}/{path}"
        answer = json.loads(self.opener(build_request(url, self.token)))
        if not isinstance(answer, list):
            raise ValueError("the API answer is not a JSON array")
        return answer


@dataclass(frozen=True)
class Comparison:
    status: str
    paths: tuple[str, ...]
    truncated: bool


@dataclass(frozen=True)
class RunRef:
    run_id: int
    run_number: int
    head_sha: str
    status: str
    pull_request_count: int
    pull_requests: tuple[tuple[int, str], ...] = ()


def _file_paths(entry: object) -> list[str]:
    if not isinstance(entry, dict) or not isinstance(entry.get("filename"), str):
        raise ValueError("a compare file entry has no text filename")
    previous = entry.get("previous_filename")
    if previous is None:
        return [entry["filename"]]
    if not isinstance(previous, str):
        raise ValueError("a compare file entry has a previous filename that is not text")
    return [entry["filename"], previous]


def compare(client: GateClient, base: str, head: str) -> Comparison:
    # why: no character is safe, because branch names here contain a slash.
    quoted_base = urllib.parse.quote(base, safe="")
    quoted_head = urllib.parse.quote(head, safe="")
    answer = client.get_json(f"compare/{quoted_base}...{quoted_head}")
    files = answer.get("files")
    if not isinstance(files, list):
        raise ValueError("the compare answer has no file list")
    paths = tuple(path for entry in files for path in _file_paths(entry))
    # why: the compare API answers status ahead only when head is a descendant of base.
    return Comparison(status=str(answer.get("status", "")), paths=paths, truncated=len(files) >= COMPARE_FILE_CAP)


def _run_pull(entry: object) -> tuple[int, str]:
    if not isinstance(entry, dict):
        raise ValueError("a workflow run names a pull request that is not an object")
    base = entry.get("base")
    base_ref = base.get("ref") if isinstance(base, dict) else None
    return int(entry["number"]), base_ref if isinstance(base_ref, str) else ""


def _run_ref(run: object) -> RunRef:
    if not isinstance(run, dict):
        raise ValueError("a workflow run entry is not an object")
    # why: the API answers null or an empty list when it knows no open pull request on the run's branch.
    pull_requests = run.get("pull_requests") or []
    if not isinstance(pull_requests, list):
        raise ValueError("a workflow run entry has a pull request list that is not a list")
    return RunRef(
        run_id=int(run["id"]),
        run_number=int(run["run_number"]),
        head_sha=str(run["head_sha"]),
        status=str(run.get("status", "")),
        pull_request_count=len(pull_requests),
        pull_requests=tuple(_run_pull(entry) for entry in pull_requests),
    )


def list_earlier_runs(client: GateClient, workflow_file: str, branch: str, before_run_number: int) -> list[RunRef]:
    # why: one page of 100 runs is enough, because the gate follows at most 20 of them.
    quoted_branch = urllib.parse.quote(branch, safe="")
    quoted_workflow = urllib.parse.quote(workflow_file, safe="")
    query = f"event=pull_request&branch={quoted_branch}&per_page={PAGE_SIZE}"
    answer = client.get_json(f"actions/workflows/{quoted_workflow}/runs?{query}")
    runs = answer.get("workflow_runs")
    if not isinstance(runs, list):
        raise ValueError("the runs answer has no run list")
    earlier = [ref for ref in map(_run_ref, runs) if ref.run_number < before_run_number]
    return sorted(earlier, key=lambda ref: ref.run_number, reverse=True)


def _runs_on(client: GateClient, workflow_file: str, query: str, head_sha: str) -> list[RunRef]:
    quoted_workflow = urllib.parse.quote(workflow_file, safe="")
    answer = client.get_json(f"actions/workflows/{quoted_workflow}/runs?{query}")
    runs = answer.get("workflow_runs")
    if not isinstance(runs, list):
        raise ValueError("the runs answer has no run list")
    on_head = [ref for ref in map(_run_ref, runs) if ref.head_sha == head_sha]
    return sorted(on_head, key=lambda ref: ref.run_number, reverse=True)


def list_head_runs(client: GateClient, workflow_file: str, head_sha: str) -> list[RunRef]:
    quoted_head = urllib.parse.quote(head_sha, safe="")
    query = f"event=pull_request&head_sha={quoted_head}&per_page={PAGE_SIZE}"
    return _runs_on(client, workflow_file, query, head_sha)


def list_push_runs(client: GateClient, workflow_file: str, branch: str, head_sha: str) -> list[RunRef]:
    quoted_branch = urllib.parse.quote(branch, safe="")
    quoted_head = urllib.parse.quote(head_sha, safe="")
    query = f"event=push&branch={quoted_branch}&head_sha={quoted_head}&per_page={PAGE_SIZE}"
    return _runs_on(client, workflow_file, query, head_sha)


def list_jobs(client: GateClient, run_id: int) -> list[dict[str, object]]:
    # why: without a filter the API lists the latest attempt of each job, which is the attempt the gate trusts.
    answer = client.get_json(f"actions/runs/{run_id}/jobs?per_page={PAGE_SIZE}")
    jobs = answer.get("jobs")
    if not isinstance(jobs, list) or not all(isinstance(job, dict) for job in jobs):
        raise ValueError("the jobs answer has no job list")
    return with_gate_job_skips(jobs)


@dataclass(frozen=True)
class PullRef:
    number: int
    merged: bool
    base_ref: str
    head_sha: str
    merge_commit_sha: str
    head_ref: str = ""


def _pull_ref(pull: object) -> PullRef:
    if not isinstance(pull, dict) or not isinstance(pull["base"], dict) or not isinstance(pull["head"], dict):
        raise ValueError("a pull request entry is not an object with a base and a head")
    merged_at = pull.get("merged_at")
    merge_commit = pull.get("merge_commit_sha")
    return PullRef(
        number=int(pull["number"]),
        merged=isinstance(merged_at, str) and bool(merged_at),
        base_ref=str(pull["base"]["ref"]),
        head_sha=str(pull["head"]["sha"]),
        merge_commit_sha=merge_commit if isinstance(merge_commit, str) else "",
        head_ref=_text(pull["head"].get("ref")),
    )


def pulls_for_commit(client: GateClient, sha: str) -> list[PullRef]:
    quoted_sha = urllib.parse.quote(sha, safe="")
    return [_pull_ref(pull) for pull in client.get_list(f"commits/{quoted_sha}/pulls?per_page={PAGE_SIZE}")]


def commit_tree(client: GateClient, sha: str) -> str:
    quoted_sha = urllib.parse.quote(sha, safe="")
    tree = client.get_json(f"git/commits/{quoted_sha}").get("tree")
    tree_sha = tree.get("sha") if isinstance(tree, dict) else None
    if not isinstance(tree_sha, str) or not tree_sha:
        raise ValueError("the commit answer has no tree")
    return tree_sha


def _sha_of(entry: object) -> str:
    sha = entry.get("sha") if isinstance(entry, dict) else None
    if not isinstance(sha, str) or not sha:
        raise ValueError("an answer entry has no sha")
    return sha


@dataclass(frozen=True)
class CommitRef:
    sha: str
    tree_sha: str
    parents: tuple[str, ...]


def commit_ref(client: GateClient, sha: str) -> CommitRef:
    quoted_sha = urllib.parse.quote(sha, safe="")
    answer = client.get_json(f"git/commits/{quoted_sha}")
    parents = answer.get("parents")
    if not isinstance(parents, list):
        raise ValueError("the commit answer has no parent list")
    return CommitRef(sha, _sha_of(answer.get("tree")), tuple(map(_sha_of, parents)))


@dataclass(frozen=True)
class MergeBase:
    sha: str
    tree_sha: str
    base_tree_sha: str


def _compare_commit_tree(entry: object) -> str:
    commit = entry.get("commit") if isinstance(entry, dict) else None
    return _sha_of(commit.get("tree") if isinstance(commit, dict) else None)


def merge_base(client: GateClient, base: str, head: str) -> MergeBase | None:
    quoted_base = urllib.parse.quote(base, safe="")
    quoted_head = urllib.parse.quote(head, safe="")
    answer = client.get_json(f"compare/{quoted_base}...{quoted_head}")
    found = answer.get("merge_base_commit")
    if found is None:
        return None
    return MergeBase(_sha_of(found), _compare_commit_tree(found), _compare_commit_tree(answer.get("base_commit")))


@dataclass(frozen=True)
class Tree:
    entries: dict[str, tuple[str, str, str]]
    truncated: bool


def _tree_entry(item: object) -> tuple[str, str, str, str]:
    fields = [item.get(key) for key in ("path", "mode", "type", "sha")] if isinstance(item, dict) else []
    texts = [value for value in fields if isinstance(value, str) and value]
    if len(texts) != 4:
        raise ValueError("a tree entry is not an object with a path, mode, type and sha")
    return texts[0], texts[1], texts[2], texts[3]


def tree_entries(client: GateClient, tree_sha: str) -> Tree:
    quoted_tree = urllib.parse.quote(tree_sha, safe="")
    answer = client.get_json(f"git/trees/{quoted_tree}?recursive=1")
    items = answer.get("tree")
    if not isinstance(items, list):
        raise ValueError("the tree answer has no entry list")
    entries = {path: (mode, kind, sha) for path, mode, kind, sha in map(_tree_entry, items) if kind != "tree"}
    # why: a missing truncated flag counts as cut short, so an unexpected answer never skips a job.
    return Tree(entries, answer.get("truncated") is not False)


def blob_bytes(client: GateClient, sha: str) -> bytes:
    quoted_sha = urllib.parse.quote(sha, safe="")
    answer = client.get_json(f"git/blobs/{quoted_sha}")
    content = answer.get("content")
    if answer.get("encoding") != "base64" or not isinstance(content, str):
        raise ValueError("the blob answer has no base64 content")
    return base64.b64decode(content.replace("\n", ""), validate=True)


__all__ = [
    "COMPARE_FILE_CAP",
    "PAGE_SIZE",
    "CommitRef",
    "Comparison",
    "GateClient",
    "GateContext",
    "MergeBase",
    "Opener",
    "PullRef",
    "RunRef",
    "Tree",
    "blob_bytes",
    "commit_ref",
    "commit_tree",
    "compare",
    "context_from",
    "list_earlier_runs",
    "list_head_runs",
    "list_jobs",
    "list_push_runs",
    "load_event",
    "merge_base",
    "pulls_for_commit",
    "tree_entries",
]
