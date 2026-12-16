from __future__ import annotations

import json
import subprocess
from pathlib import Path

from sandbox_executor.flow.admission import format_blocker_provenance, format_refusal
from sandbox_executor.flow.admission_decision import AdmissionDecision, decide_admission
from sandbox_executor.flow.context import FlowContext
from sandbox_executor.flow.whole_tree_ratchets import WHOLE_TREE_RATCHETS_CONFIG
from sandbox_executor.touch_set import TouchSet, TouchSetEntry

from tests.flow.helpers import OTHER_HEAD, FakeGh, _git, make_plan_branch, no_worktrees, seed_base_files

OWN_PLAN = "I-100-own/P-101-cccccccc-claude-agent-claude-opus-5-5/_"
RATCHET_TEST = "apps/sandbox-executor/tests/test_complexity_gate.py"
GUARDED_SOURCE = "apps/sandbox-executor/src/sandbox_executor/new_mod.py"
RATCHETS_CONFIG = {
    "scan_roots": ["apps/sandbox-executor/src/", "apps/sandbox-executor/tests/", "scripts/"],
    "ratchet_paths": [RATCHET_TEST, "scripts/check_module_budgets.py", "holon-config/hygiene/module_budgets.json"],
}
WRITING_GIT_COMMANDS = (["commit"], ["push"], ["checkout"], ["branch"], ["update-ref"], ["worktree", "add"])


class RecordingGitWithoutFetch:
    def __init__(self, fetch_fails: bool = False):
        self.fetch_fails = fetch_fails
        self.calls: list[list[str]] = []

    def __call__(self, args: list[str], cwd: str) -> subprocess.CompletedProcess[str]:
        self.calls.append(list(args))
        # why: no test may run 'git fetch'; the setup pushes from the host already updated its remote-tracking refs
        if args[:1] == ["fetch"]:
            if self.fetch_fails:
                return subprocess.CompletedProcess(["git", *args], 128, "", "fatal: unable to access the remote")
            return subprocess.CompletedProcess(["git", *args], 0, "", "")
        return no_worktrees(args, cwd)


def _draft_context(host: Path, **overrides) -> FlowContext:
    return FlowContext(
        target_worktree=str(host),
        intent_data={"target_branch": "main"},
        dry_run=True,
        token_reduce=False,
        **overrides,
    )


def _scope(*paths: str) -> TouchSet:
    return TouchSet(tuple(TouchSetEntry(path) for path in paths))


def _other_pr(diff: list[str]) -> FakeGh:
    return FakeGh([{"number": 7, "headRefName": OTHER_HEAD, "baseRefName": "main"}], {7: diff})


def _host_with_other_flow_head(flow_repos: tuple[Path, Path], base_paths: tuple[str, ...] = ()) -> Path:
    host, _origin = flow_repos
    if base_paths:
        seed_base_files(host, list(base_paths))
    _git(host, "push", "-q", "origin", f"main:refs/heads/{OTHER_HEAD}")
    return host


def _publish_ratchets_config(host: Path) -> None:
    config_file = host / WHOLE_TREE_RATCHETS_CONFIG
    config_file.parent.mkdir(parents=True, exist_ok=True)
    config_file.write_text(json.dumps(RATCHETS_CONFIG), encoding="utf-8")
    _git(host, "add", WHOLE_TREE_RATCHETS_CONFIG)
    _git(host, "commit", "-q", "-m", "add whole-tree ratchets config")
    _git(host, "push", "-q", "origin", "main")


def _repository_state(host: Path) -> tuple[str, str, str, list[str]]:
    worktree_files = sorted(
        path.relative_to(host).as_posix() for path in host.rglob("*") if ".git" not in path.relative_to(host).parts
    )
    return (
        _git(host, "status", "--porcelain", "--untracked-files=all"),
        _git(host, "rev-parse", "HEAD"),
        _git(host, "for-each-ref"),
        worktree_files,
    )


def test_a_scope_sharing_a_file_with_an_open_pull_request_is_refused_and_names_the_blocker(flow_repos):
    host = _host_with_other_flow_head(flow_repos)
    decision = decide_admission(
        _draft_context(host),
        _other_pr(["src/app.py", "lib/x.py"]),
        RecordingGitWithoutFetch(),
        own=_scope("src/app.py", "src/brand_new.py"),
    )
    assert not decision.admitted and not decision.overridden
    assert [(conflict.label, conflict.files) for conflict in decision.conflicts] == [
        (f"pull request #7 (branch {OTHER_HEAD})", ("src/app.py",))
    ]
    message = format_refusal(decision)
    assert "pull request #7" in message and "src/app.py" in message
    assert message.endswith(f" Overlap class: pull request #7 (branch {OTHER_HEAD}) is strict.")
    provenance_lines = format_blocker_provenance(decision)
    assert len(provenance_lines) == 1 and OTHER_HEAD in provenance_lines[0]


def test_a_scope_sharing_only_markdown_with_an_open_pull_request_is_admitted_as_deferred(flow_repos):
    host = _host_with_other_flow_head(flow_repos)
    decision = decide_admission(
        _draft_context(host),
        _other_pr(["docs/new_guide.md"]),
        RecordingGitWithoutFetch(),
        own=_scope("docs/new_guide.md"),
    )
    assert decision.admitted and not decision.overridden
    assert [(c.files, c.overlap_class) for c in decision.deferred_overlaps] == [(("docs/new_guide.md",), "low-risk")]


def test_a_scope_disjoint_from_the_open_pull_request_is_admitted(flow_repos):
    host = _host_with_other_flow_head(flow_repos)
    decision = decide_admission(
        _draft_context(host), _other_pr(["src/app.py"]), RecordingGitWithoutFetch(), own=_scope("src/brand_new.py")
    )
    assert decision == AdmissionDecision(admitted=True)


def test_a_whole_tree_ratchet_path_in_scope_is_refused_only_while_another_flow_is_in_flight(flow_repos):
    host = _host_with_other_flow_head(flow_repos, base_paths=(RATCHET_TEST,))
    _publish_ratchets_config(host)
    refused = decide_admission(
        _draft_context(host), _other_pr([GUARDED_SOURCE]), RecordingGitWithoutFetch(), own=_scope(RATCHET_TEST)
    )
    assert not refused.admitted
    assert RATCHET_TEST in refused.conflicts[0].files and GUARDED_SOURCE in refused.conflicts[0].files
    assert format_refusal(refused).startswith("Stage 3 refused: blocked by")
    assert format_refusal(refused).endswith(" is strict.")
    alone = decide_admission(_draft_context(host), FakeGh([], {}), RecordingGitWithoutFetch(), own=_scope(RATCHET_TEST))
    assert alone == AdmissionDecision(admitted=True)


def test_a_given_scope_means_the_plan_branch_is_never_read(flow_repos, monkeypatch):
    host = _host_with_other_flow_head(flow_repos)
    make_plan_branch(host, OWN_PLAN, [{"path": "docs/guide.md"}])
    plan_reads: list[tuple[str, str]] = []

    def recording_plan_read(repo_dir: str, plan_branch: str) -> TouchSet | None:
        plan_reads.append((repo_dir, plan_branch))
        return _scope("docs/guide.md")

    monkeypatch.setattr("sandbox_executor.flow.admission_decision.read_plan_touch_set", recording_plan_read)
    decision = decide_admission(
        _draft_context(host, plan_branch=OWN_PLAN),
        _other_pr(["src/app.py"]),
        RecordingGitWithoutFetch(),
        own=_scope("src/app.py"),
    )
    assert plan_reads == []
    assert not decision.admitted
    assert [conflict.files for conflict in decision.conflicts] == [("src/app.py",)]


def test_without_a_given_scope_a_plan_that_records_no_touch_set_is_still_refused(flow_repos):
    host = _host_with_other_flow_head(flow_repos)
    make_plan_branch(host, OWN_PLAN, None)
    gh = _other_pr(["src/app.py"])
    decision = decide_admission(_draft_context(host, plan_branch=OWN_PLAN), gh, RecordingGitWithoutFetch())
    assert not decision.admitted and "records no touch set" in str(decision.reason)
    assert gh.calls == []


def test_without_a_given_scope_and_without_a_plan_branch_the_refusal_names_the_active_plan(flow_repos):
    host = _host_with_other_flow_head(flow_repos)
    gh = _other_pr(["src/app.py"])
    decision = decide_admission(_draft_context(host), gh, RecordingGitWithoutFetch())
    assert not decision.admitted and "the active plan" in str(decision.reason)
    assert gh.calls == []


def test_the_decision_fetches_once_and_writes_nothing(flow_repos):
    host = _host_with_other_flow_head(flow_repos)
    git = RecordingGitWithoutFetch()
    context = _draft_context(host)
    before = _repository_state(host)
    refused = decide_admission(context, _other_pr(["src/app.py"]), git, own=_scope("src/app.py"))
    admitted = decide_admission(context, _other_pr(["src/app.py"]), git, own=_scope("src/brand_new.py"))
    assert not refused.admitted and admitted.admitted
    assert _repository_state(host) == before
    assert [call for call in git.calls if call[:1] == ["fetch"]] == [["fetch", "--prune", "origin"]] * 2
    assert not any(call[: len(command)] == command for call in git.calls for command in WRITING_GIT_COMMANDS)
    assert context.admission is None and context.stage_results == {}


def test_a_failing_fetch_refuses_before_discovery(flow_repos):
    host = _host_with_other_flow_head(flow_repos)
    gh = _other_pr(["src/app.py"])
    git = RecordingGitWithoutFetch(fetch_fails=True)
    decision = decide_admission(_draft_context(host), gh, git, own=_scope("src/app.py"))
    assert not decision.admitted and "the remote could not be fetched" in str(decision.reason)
    assert gh.calls == [] and git.calls == [["fetch", "--prune", "origin"]]
