from __future__ import annotations

import subprocess

from sandbox_executor.flow.in_flight import AdmissionUnavailable, open_flow_pull_requests

from tests.flow.helpers import OTHER_HEAD, OTHER_PLAN, FakeGh, _git, make_plan_branch

OWN_ROOT = "I-100-own"
PATCH_FILES = ["src/a.py", "src/b.py"]


class _UnreadablePatchGh(FakeGh):
    # why: HTTP 403 is permanent, so retry_transient_infra fails fast instead of sleeping through transient backoff
    def __call__(self, args: list[str], cwd: str) -> subprocess.CompletedProcess[str]:
        if args[:2] == ["pr", "diff"]:
            self.calls.append(list(args))
            return subprocess.CompletedProcess(["gh", *args], 1, "", "HTTP 403 Forbidden")
        return super().__call__(args, cwd)


def _one_open_flow_pull_request(host) -> FakeGh:
    make_plan_branch(host, OTHER_PLAN, [{"path": "docs/other.md"}])
    return FakeGh([{"number": 7, "headRefName": OTHER_HEAD, "baseRefName": "main"}], {7: PATCH_FILES})


def test_open_branch_files_are_exactly_the_pull_request_patch_files(flow_repos):
    host, _origin = flow_repos
    gh = _one_open_flow_pull_request(host)
    flows = open_flow_pull_requests(str(host), OWN_ROOT, gh)
    assert not isinstance(flows, AdmissionUnavailable)
    assert len(flows) == 1
    assert flows[0].changed_files == ("src/a.py", "src/b.py")


def test_a_file_that_only_arrived_from_main_is_not_attributed(flow_repos):
    host, _origin = flow_repos
    gh = _one_open_flow_pull_request(host)
    (host / "src/main_only.py").write_text("main only\n", encoding="utf-8")
    _git(host, "add", "-A")
    _git(host, "commit", "-q", "-m", "main only change")
    flows = open_flow_pull_requests(str(host), OWN_ROOT, gh)
    assert not isinstance(flows, AdmissionUnavailable)
    assert flows[0].changed_files == ("src/a.py", "src/b.py")
    assert "src/main_only.py" not in flows[0].changed_files


def test_overlap_inspection_runs_only_gh_pr_commands(flow_repos):
    host, _origin = flow_repos
    gh = _one_open_flow_pull_request(host)
    flows = open_flow_pull_requests(str(host), OWN_ROOT, gh)
    assert not isinstance(flows, AdmissionUnavailable)
    assert gh.calls and all(call[0] == "pr" for call in gh.calls)


def test_an_unreadable_patch_makes_admission_unavailable(flow_repos):
    host, _origin = flow_repos
    gh = _UnreadablePatchGh([{"number": 7, "headRefName": OTHER_HEAD, "baseRefName": "main"}], {})
    result = open_flow_pull_requests(str(host), OWN_ROOT, gh)
    assert isinstance(result, AdmissionUnavailable)
    assert "gh pr diff 7" in result.reason
