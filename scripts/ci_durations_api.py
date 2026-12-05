# why: standard library only, so the workflow runs on the runner's own python3.
from __future__ import annotations

import json
import urllib.parse
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date

from scripts.ci_timing_gate import API_ROOT, build_request, default_opener

PAGE_SIZE = 100
# why: the API answers 422 past the first 1000 results of a listing.
RESULT_CAP = 1000
REPORT_WORKFLOW = "ci-durations.yml"

Opener = Callable[[urllib.request.Request], bytes]


@dataclass(frozen=True)
class ApiClient:
    repo: str
    # why: the token travels only in build_request's unredirected header, never in a record or the client's repr.
    token: str = field(repr=False)
    # why: every network read goes through the opener, so tests replace it with a fake.
    opener: Opener = default_opener
    server: str = "https://github.com"

    def get_json(self, path: str) -> dict[str, object]:
        url = f"{API_ROOT}/repos/{self.repo}/actions/{path}"
        return json.loads(self.opener(build_request(url, self.token)))

    def web_url(self, suffix: str) -> str:
        return f"{self.server.rstrip('/')}/{self.repo}/{suffix}"


def _is_reported_run(run: dict[str, object]) -> bool:
    path = str(run.get("path", "")).split("@")[0]
    return run.get("status") == "completed" and not path.endswith(REPORT_WORKFLOW)


def list_runs(client: ApiClient, since: date, max_runs: int) -> tuple[list[dict[str, object]], bool]:
    created = urllib.parse.quote(f">={since.isoformat()}")
    runs: list[dict[str, object]] = []
    # why: a run created while paging shifts the listing, so the boundary run comes again and must not count twice.
    seen: set[object] = set()
    read = total = 0
    page = 1
    limit = min(max_runs, RESULT_CAP)
    while read < limit:
        listing = client.get_json(f"runs?created={created}&per_page={PAGE_SIZE}&page={page}")
        batch = listing.get("workflow_runs") or []
        total = max(total, int(listing.get("total_count") or 0))
        if not batch:
            break
        batch = batch[: limit - read]
        read += len(batch)
        for run in batch:
            if run.get("id") not in seen and _is_reported_run(run):
                seen.add(run.get("id"))
                runs.append(run)
        page += 1
    return runs, total > read


def list_jobs(client: ApiClient, run_id: int) -> list[dict[str, object]]:
    jobs: list[dict[str, object]] = []
    page = 1
    while True:
        # why: filter=all includes the jobs of earlier attempts, so re-runs are reported too.
        batch = client.get_json(f"runs/{run_id}/jobs?filter=all&per_page={PAGE_SIZE}&page={page}").get("jobs") or []
        jobs.extend(batch)
        if len(batch) < PAGE_SIZE:
            return jobs
        page += 1
