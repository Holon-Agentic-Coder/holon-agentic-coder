from __future__ import annotations

import subprocess
from pathlib import Path

import pytest
from sandbox_executor.flow.github import merge as merge_module
from sandbox_executor.flow.github.merge import (
    gh_runner,
    lookup_default_branch,
    merge_child_pr,
    merge_refusal_reason,
)

from tests.flow.fake_gh import FakeGitHub
from tests.flow.github.fake_github import FakeGitHub as AdapterFake
from tests.flow.helpers import _git
from tests.repo_templates import copy_template, shared_template

PLAN = "I-1-root/P-2-agent-model/_"
CHILD_EXEC = "I-1-root/P-2-agent-model--1-add-the-parser/P-3-agent-model/E-4-agent-model/_"
FORBIDDEN_FLAGS = ("--rebase", "--auto", "--admin", "--delete-branch")
TITLE = "feat: add the parser"
CO_AUTHOR = "Co-authored-by: Agent <agent@example.test>"


@pytest.mark.parametrize(
    ("base", "expected", "default", "fragment"),
    [
        ("main", PLAN, "main", "'main' is main, master or the repository default"),
        ("refs/heads/master", PLAN, "main", "'master' is main, master"),
        ("origin/trunk", PLAN, "trunk", "'trunk' is main, master or the repository default branch 'trunk'"),
        ("I-9-other/_", PLAN, "main", "is not the expected plan branch"),
        (PLAN, PLAN, None, "default branch could not be determined"),
        (PLAN, PLAN, "  ", "default branch could not be determined"),
        (PLAN, "main", "main", "expected base 'main'"),
        ("", PLAN, "main", "empty"),
    ],
    ids=["main", "master", "default", "unexpected", "lookup-failed", "lookup-blank", "expected-main", "empty"],
)
def test_merge_refusal_reason_refuses(base, expected, default, fragment):
    reason = merge_refusal_reason(base, expected, default)
    assert reason is not None and fragment in reason


@pytest.mark.parametrize("base", [PLAN, f"refs/heads/{PLAN}", f"origin/{PLAN}"])
def test_merge_refusal_reason_allows_the_expected_plan_branch(base):
    assert merge_refusal_reason(base, PLAN, "main") is None


def _commit(work: Path, branch: str, start: str, path: str, text: str) -> None:
    _git(work, "checkout", "-q", "-B", branch, start)
    target = work / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8")
    _git(work, "add", "-A")
    _git(work, "commit", "-q", "-m", f"{branch}: {path}")
    _git(work, "push", "-q", "origin", f"HEAD:refs/heads/{branch}")


def _build_merge_repos(root: Path) -> None:
    origin = root / "origin.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(origin)], check=True, capture_output=True)
    work = root / "seed"
    subprocess.run(["git", "init", "-q", "-b", "main", str(work)], check=True, capture_output=True)
    _git(work, "remote", "add", "origin", str(origin))
    (work / "README.md").write_text("seed\n", encoding="utf-8")
    _git(work, "add", "-A")
    _git(work, "commit", "-q", "-m", "seed")
    _git(work, "push", "-q", "origin", "main")
    _commit(work, PLAN, "main", "plans/P-2.md", "# Plan\n")
    _commit(work, CHILD_EXEC, PLAN, "src/parser.py", "PARSER = 1\n")
    host = root / "host"
    subprocess.run(["git", "clone", "-q", str(origin), str(host)], check=True, capture_output=True)


@pytest.fixture
def repos(
    tmp_path_factory: pytest.TempPathFactory, hermetic_git_config: str, tmp_path: Path
) -> tuple[Path, Path, Path]:
    template, _ = shared_template(tmp_path_factory, "merge-repos-template", _build_merge_repos)
    copy_template(template, tmp_path)
    return tmp_path / "origin.git", tmp_path / "host", tmp_path / "seed"


def _fake(tmp_path: Path, origin: Path, base: str = PLAN, title: str = TITLE) -> tuple[FakeGitHub, int]:
    gh = FakeGitHub(origin, tmp_path)
    return gh, gh.open_pr(CHILD_EXEC, base, title)


def _expected_message(number: int, head: str) -> tuple[str, str]:
    return f"{TITLE} (#{number})", f"Merges pull request #{number} from {CHILD_EXEC} at {head}."


def _expected_merge_call(number: int, flag: str, head: str) -> list[str]:
    subject, body = _expected_message(number, head)
    return ["pr", "merge", str(number), flag, "--subject", subject, "--body", body, "--match-head-commit", head]


def test_a_pr_whose_base_is_main_is_refused_and_never_merged(repos, tmp_path):
    origin, host, _ = repos
    gh, number = _fake(tmp_path, origin, base="main")
    main_before = gh.tips()["main"]

    result = merge_child_pr(str(host), number, PLAN, runner=gh)

    assert result.merged is False
    assert "'main' is main, master or the repository default" in (result.reason or "")
    assert gh.merge_calls() == []
    assert gh.tips()["main"] == main_before


@pytest.mark.parametrize(
    ("base", "default", "fragment"),
    [
        ("master", "main", "'master'"),
        ("develop", "develop", "'develop' is main, master or the repository default"),
        ("I-9-other/_", "main", "not the expected plan branch"),
        (PLAN, None, "could not be determined"),
    ],
    ids=["master", "default-branch", "unexpected-base", "lookup-failed"],
)
def test_unsafe_bases_and_a_failed_lookup_are_refused_before_any_git_write(repos, tmp_path, base, default, fragment):
    origin, host, _ = repos
    gh, number = _fake(tmp_path, origin, base=base)
    gh.default_branch = default
    head_before = gh.tips()[CHILD_EXEC]

    result = merge_child_pr(str(host), number, PLAN, runner=gh)

    assert result.merged is False and fragment in (result.reason or "")
    assert gh.merge_calls() == []
    assert gh.tips()[CHILD_EXEC] == head_before


@pytest.mark.parametrize(
    "case",
    [
        ("main", "main", None, "the PR head 'main' is empty, main, master or the repository default branch"),
        ("master", "main", None, "the PR head 'master'"),
        ("trunk", "trunk", None, "the PR head 'trunk' is empty, main, master or the repository default branch"),
        ("main", "main", "main", "the PR head 'main'"),
        (CHILD_EXEC, "main", "I-9-other/E-1-agent-model/_", "is not the child's execution branch"),
        (CHILD_EXEC, "main", "", "is not the child's execution branch ''"),
    ],
    ids=["head-main", "head-master", "head-default", "recorded-main", "other-branch", "nothing-recorded"],
)
def test_a_protected_or_unexpected_pr_head_is_refused_before_any_push(repos, tmp_path, case):
    head, default, expected_head, fragment = case
    origin, host, _ = repos
    gh = FakeGitHub(origin, tmp_path, default_branch=default)
    if head in ("master", "trunk"):
        _git(origin, "branch", head, "main")
    number = gh.open_pr(head, PLAN)
    tips = gh.tips()

    result = merge_child_pr(str(host), number, PLAN, runner=gh, expected_head=expected_head)

    assert result.merged is False and fragment in (result.reason or "")
    assert gh.merge_calls() == []
    assert gh.tips() == tips


def test_the_recorded_execution_branch_as_head_is_merged(repos, tmp_path):
    origin, host, _ = repos
    gh, number = _fake(tmp_path, origin)

    assert merge_child_pr(str(host), number, PLAN, runner=gh, expected_head=f"origin/{CHILD_EXEC}").merged is True


@pytest.mark.parametrize(("target", "default"), [("main", None), ("master", None), ("trunk", "trunk"), ("", None)])
def test_merge_into_branch_refuses_a_protected_or_default_target(repos, target, default):
    origin, host, _ = repos
    main_before = _git(origin, "rev-parse", "refs/heads/main")

    sha, reason = merge_module.merge_into_branch(str(host), PLAN, target, "merge", default_branch=default)

    assert sha is None and f"refusing to push to '{target}'" in reason
    assert _git(origin, "rev-parse", "refs/heads/main") == main_before


@pytest.mark.parametrize(
    "case",
    [
        ("fail", "MERGEABLE", "checks red"),
        ("pending", "MERGEABLE", "checks pending"),
        (None, "MERGEABLE", "checks unmeasured"),
        ("pass", "CONFLICTING", "mergeable=CONFLICTING"),
        ("pass", "UNKNOWN", "mergeable=UNKNOWN"),
    ],
    ids=["red", "pending", "no-checks", "conflicting", "unknown"],
)
def test_red_pending_or_missing_ci_and_an_unmergeable_pr_are_refused(repos, tmp_path, monkeypatch, case):
    bucket, mergeable, fragment = case
    monkeypatch.setattr(merge_module, "MERGE_SETTLE_SECONDS", 0.0)
    origin, host, _ = repos
    gh, number = _fake(tmp_path, origin)
    gh.checks_bucket, gh.mergeable = bucket, mergeable

    result = merge_child_pr(str(host), number, PLAN, runner=gh)

    assert result.merged is False and fragment in (result.reason or "")
    assert gh.merge_calls() == []


def test_a_green_mergeable_pr_is_merged_with_a_merge_commit_only(repos, tmp_path):
    origin, host, _ = repos
    gh, number = _fake(tmp_path, origin)
    head = gh.tips()[CHILD_EXEC]

    result = merge_child_pr(str(host), number, PLAN, runner=gh)

    assert result.merged is True and result.already_merged is False
    assert result.merge_commit == gh.tips()[PLAN]
    assert _git(origin, "rev-list", "--parents", "-n", "1", gh.tips()[PLAN]).split()[1:] == [
        _git(origin, "rev-parse", f"{gh.tips()[PLAN]}^1"),
        head,
    ]
    (call,) = gh.merge_calls()
    assert call == _expected_merge_call(number, "--merge", head)
    assert not any(flag in call for flag in (*FORBIDDEN_FLAGS, "--squash"))


def test_a_repository_allowing_only_merge_commits_uses_a_merge_commit(repos, tmp_path):
    origin, host, _ = repos
    gh, number = _fake(tmp_path, origin)
    gh.allow_squash_merge = False
    head = gh.tips()[CHILD_EXEC]

    result = merge_child_pr(str(host), number, PLAN, runner=gh)

    assert result.merged is True
    assert len(_git(origin, "rev-list", "--parents", "-n", "1", gh.tips()[PLAN]).split()) == 3
    assert gh.merge_calls() == [_expected_merge_call(number, "--merge", head)]


def test_a_squash_only_repository_merges_the_child_with_a_squash(repos, tmp_path):
    origin, host, _ = repos
    gh, number = _fake(tmp_path, origin)
    gh.allow_merge_commit = False
    head, plan_before = gh.tips()[CHILD_EXEC], gh.tips()[PLAN]

    result = merge_child_pr(str(host), number, PLAN, runner=gh)

    assert result.merged is True and result.merge_commit == gh.tips()[PLAN]
    (call,) = gh.merge_calls()
    assert call == _expected_merge_call(number, "--squash", head)
    assert not any(flag in call for flag in (*FORBIDDEN_FLAGS, "--merge"))
    assert _git(origin, "rev-list", "--parents", "-n", "1", gh.tips()[PLAN]).split()[1:] == [plan_before]
    assert _git(origin, "show", f"refs/heads/{PLAN}:src/parser.py") == "PARSER = 1"


def _assert_refused_without_writes(gh: FakeGitHub, result, fragment: str, tips: dict[str, str]) -> None:
    assert result.merged is False and fragment in (result.reason or "")
    assert gh.merge_calls() == []
    assert gh.tips() == tips


@pytest.mark.parametrize(
    ("allow_merge", "allow_squash", "allow_rebase"),
    [(False, False, False), (False, False, True), (None, "true", True)],
    ids=["nothing-allowed", "rebase-only", "non-boolean-settings"],
)
def test_a_repository_allowing_neither_method_is_refused_before_any_push(
    repos, tmp_path, allow_merge, allow_squash, allow_rebase
):
    origin, host, work = repos
    _commit(work, PLAN, f"origin/{PLAN}", "src/sibling.py", "SIBLING = 1\n")
    gh, number = _fake(tmp_path, origin)
    gh.allow_merge_commit, gh.allow_squash_merge, gh.allow_rebase_merge = allow_merge, allow_squash, allow_rebase
    tips = gh.tips()

    result = merge_child_pr(str(host), number, PLAN, runner=gh)

    _assert_refused_without_writes(gh, result, "allows neither merge commits nor squash merges", tips)


def _wrapped(gh: FakeGitHub, stdout: str):

    def runner(args: list[str], cwd: str) -> subprocess.CompletedProcess[str]:
        if args[:1] == ["api"]:
            gh.calls.append(list(args))
            return subprocess.CompletedProcess(["gh", *args], 0, stdout, "")
        return gh(args, cwd)

    return runner


@pytest.mark.parametrize(
    ("stdout", "fragment"),
    [
        (None, "gh api repos/{owner}/{repo} failed: HTTP 502"),
        ("not json", "did not return JSON"),
        ("[]", "could not be read"),
        ("{}", "allows neither merge commits nor squash merges"),
    ],
    ids=["http-error", "invalid-json", "not-an-object", "missing-fields"],
)
def test_a_failed_merge_method_lookup_is_refused_before_any_push(repos, tmp_path, stdout, fragment):
    origin, host, work = repos
    _commit(work, PLAN, f"origin/{PLAN}", "src/sibling.py", "SIBLING = 1\n")
    gh, number = _fake(tmp_path, origin)
    gh.repo_settings_fail = stdout is None
    runner = gh if stdout is None else _wrapped(gh, stdout)
    tips = gh.tips()

    result = merge_child_pr(str(host), number, PLAN, runner=runner)

    _assert_refused_without_writes(gh, result, fragment, tips)
    assert "no usable merge method" in (result.reason or "")
    assert ["api", "repos/{owner}/{repo}"] in gh.calls


@pytest.mark.parametrize(("base", "default"), [("main", "main"), ("trunk", "trunk")], ids=["main", "default-branch"])
def test_main_and_the_default_branch_are_still_refused_on_a_squash_only_repository(repos, tmp_path, base, default):
    origin, host, _ = repos
    if base != "main":
        _git(origin, "branch", base, "main")
    gh = FakeGitHub(origin, tmp_path, default_branch=default)
    gh.allow_merge_commit = False
    number = gh.open_pr(CHILD_EXEC, base)
    tips = gh.tips()

    result = merge_child_pr(str(host), number, PLAN, runner=gh)

    _assert_refused_without_writes(gh, result, f"'{base}' is main, master or the repository default branch", tips)


def test_an_already_merged_pr_is_an_idempotent_success(repos, tmp_path):
    origin, host, _ = repos
    gh, number = _fake(tmp_path, origin)
    first = merge_child_pr(str(host), number, PLAN, runner=gh)

    second = merge_child_pr(str(host), number, PLAN, runner=gh)

    assert second.merged is True and second.already_merged is True
    assert second.merge_commit == first.merge_commit
    assert len(gh.merge_calls()) == 1


@pytest.mark.parametrize("squash_only", [False, True], ids=["merge-commit", "squash"])
def test_the_message_on_origin_is_the_composed_one_and_is_read_back(repos, tmp_path, squash_only):
    origin, host, _ = repos
    gh, number = _fake(tmp_path, origin)
    gh.allow_merge_commit = not squash_only
    head = gh.tips()[CHILD_EXEC]

    result = merge_child_pr(str(host), number, PLAN, runner=gh)

    assert result.merged is True
    message_on_origin = _git(origin, "log", "-1", "--format=%B", gh.tips()[PLAN]).strip()
    assert message_on_origin == "\n\n".join(_expected_message(number, head))
    assert gh.commit_reads() == [result.merge_commit]


def test_a_title_that_is_an_attribution_line_is_refused_before_the_merge(repos, tmp_path):
    origin, host, _ = repos
    gh, number = _fake(tmp_path, origin, title=CO_AUTHOR)
    plan_before = gh.tips()[PLAN]

    result = merge_child_pr(str(host), number, PLAN, runner=gh)

    assert result.merged is False and f"the subject carries the attribution line '{CO_AUTHOR}" in (result.reason or "")
    assert gh.merge_calls() == []
    assert gh.tips()[PLAN] == plan_before


@pytest.mark.parametrize("squash_only", [False, True], ids=["merge-commit", "squash"])
def test_an_attribution_line_github_appended_fails_the_merge_and_every_retry(repos, tmp_path, squash_only):
    origin, host, _ = repos
    gh, number = _fake(tmp_path, origin)
    gh.allow_merge_commit = not squash_only
    gh.appended_attribution_line = CO_AUTHOR

    first = merge_child_pr(str(host), number, PLAN, runner=gh)
    second = merge_child_pr(str(host), number, PLAN, runner=gh)

    commit = gh.tips()[PLAN]
    reason = f"PR #{number} is merged as {commit}, but its message carries the attribution line '{CO_AUTHOR}'"
    for result in (first, second):
        assert (result.merged, result.merge_commit, result.reason) == (False, commit, reason)
    assert len(gh.merge_calls()) == 1


def test_an_unreadable_message_fails_the_merge_until_a_retry_reads_it(repos, tmp_path):
    origin, host, _ = repos
    gh, number = _fake(tmp_path, origin)
    gh.commit_message_reads_fail = True

    after_the_merge = merge_child_pr(str(host), number, PLAN, runner=gh)
    already_merged = merge_child_pr(str(host), number, PLAN, runner=gh)

    for result in (after_the_merge, already_merged):
        assert result.merged is False
        assert f"PR #{number} is merged as {gh.tips()[PLAN]}" in (result.reason or "")
        assert "could not be read: HTTP 502" in (result.reason or "")
    gh.commit_message_reads_fail = False
    retried = merge_child_pr(str(host), number, PLAN, runner=gh)
    assert (retried.merged, retried.already_merged, retried.merge_commit) == (True, True, gh.tips()[PLAN])
    assert len(gh.merge_calls()) == 1


def test_a_stale_child_gets_the_plan_branch_merged_in_before_it_is_merged(repos, tmp_path):
    origin, host, work = repos
    _commit(work, PLAN, f"origin/{PLAN}", "src/sibling.py", "SIBLING = 1\n")
    sibling_tip = _git(origin, "rev-parse", f"refs/heads/{PLAN}")
    gh, number = _fake(tmp_path, origin)

    result = merge_child_pr(str(host), number, PLAN, runner=gh)

    assert result.merged is True
    child_head = gh.tips()[CHILD_EXEC]
    assert subprocess.run(["git", "merge-base", "--is-ancestor", sibling_tip, child_head], cwd=origin).returncode == 0
    assert gh.merge_calls()[0][-1] == child_head


def test_checks_that_register_late_on_the_pushed_child_head_are_waited_for(repos, tmp_path, monkeypatch):
    monkeypatch.setattr(merge_module, "MERGE_POLL_SECONDS", 0.0)
    origin, host, work = repos
    _commit(work, PLAN, f"origin/{PLAN}", "src/sibling.py", "SIBLING = 1\n")
    gh, number = _fake(tmp_path, origin)
    gh.unregistered_checks_calls = 2

    result = merge_child_pr(str(host), number, PLAN, runner=gh)

    assert result.merged is True
    assert [c[:2] for c in gh.calls].count(["pr", "checks"]) == 3
    assert gh.merge_calls()[0][-1] == gh.tips()[CHILD_EXEC]


def test_a_non_ledger_conflict_with_the_plan_branch_is_refused(repos, tmp_path):
    origin, host, work = repos
    _commit(work, PLAN, f"origin/{PLAN}", "src/parser.py", "PARSER = 2\n")
    gh, number = _fake(tmp_path, origin)
    head_before = gh.tips()[CHILD_EXEC]

    result = merge_child_pr(str(host), number, PLAN, runner=gh)

    assert result.merged is False
    assert "conflicts in src/parser.py (outside holon-knowledge/ledger" in (result.reason or "")
    assert "(outside holon-knowledge/ledger/*.jsonl: src/parser.py)" in (result.reason or "")
    assert gh.merge_calls() == []
    assert gh.tips()[CHILD_EXEC] == head_before


def test_merge_branch_detailed_names_every_conflicting_path_and_aborts(repos):
    origin, host, work = repos
    _commit(work, "main", "origin/main", "src/parser.py", "PARSER = main\n")
    _commit(work, CHILD_EXEC, f"origin/{CHILD_EXEC}", "README.md", "child\n")
    _commit(work, "main", "origin/main", "README.md", "main\n")
    before = _git(origin, "rev-parse", f"refs/heads/{CHILD_EXEC}").strip()

    merged = merge_module.merge_branch_detailed(str(host), "main", CHILD_EXEC, "merge main in")

    assert merged.target_sha is None and merged.conflicts == ("README.md", "src/parser.py")
    assert "conflicts in README.md, src/parser.py (outside holon-knowledge/ledger" in merged.reason
    assert _git(origin, "rev-parse", f"refs/heads/{CHILD_EXEC}").strip() == before
    assert len(_git(host, "worktree", "list").splitlines()) == 1


def test_merge_branch_detailed_reports_the_merged_source_commit(repos):
    origin, host, work = repos
    _commit(work, "main", "origin/main", "docs/new.md", "new\n")
    main_sha = _git(origin, "rev-parse", "refs/heads/main").strip()

    merged = merge_module.merge_branch_detailed(str(host), "main", PLAN, "merge main in")
    again = merge_module.merge_branch_detailed(str(host), "main", PLAN, "merge main in")

    assert merged.source_sha == main_sha and merged.target_sha == _git(origin, "rev-parse", PLAN).strip()
    assert merged.merge_commit == merged.target_sha
    assert again.source_sha == main_sha and again.target_sha == merged.target_sha
    assert again.merge_commit is None


def test_a_ledger_only_conflict_with_the_plan_branch_is_interleaved(repos, tmp_path):
    origin, host, work = repos
    ledger = "holon-knowledge/ledger/executions.jsonl"
    _commit(work, PLAN, f"origin/{PLAN}", ledger, '{"id": "plan", "created_at": "2026-11-01T00:00:00Z"}\n')
    _commit(work, CHILD_EXEC, f"origin/{CHILD_EXEC}", ledger, '{"id": "child", "created_at": "2026-11-02T00:00:00Z"}\n')
    gh, number = _fake(tmp_path, origin)

    result = merge_child_pr(str(host), number, PLAN, runner=gh)

    assert result.merged is True
    rows = _git(origin, "show", f"refs/heads/{PLAN}:{ledger}").splitlines()
    assert [r.split('"')[3] for r in rows] == ["plan", "child"]


def test_an_unreadable_pr_and_a_closed_pr_are_refused(repos, tmp_path):
    origin, host, _ = repos
    gh, number = _fake(tmp_path, origin)
    assert "could not be read" in (merge_child_pr(str(host), 999, PLAN, runner=gh).reason or "")
    gh.prs[number]["state"] = "CLOSED"
    assert "is CLOSED" in (merge_child_pr(str(host), number, PLAN, runner=gh).reason or "")
    assert gh.merge_calls() == []


def test_a_pr_already_merged_into_another_base_is_not_a_success(repos, tmp_path):
    origin, host, _ = repos
    gh, number = _fake(tmp_path, origin, base="I-9-other/_")
    gh.prs[number].update(state="MERGED", oid="abc")
    result = merge_child_pr(str(host), number, PLAN, runner=gh)
    assert result.merged is False and "merged into 'I-9-other/_'" in (result.reason or "")
    assert gh.commit_reads() == []


def test_the_default_branch_lookup_fails_closed(tmp_path):
    gh = FakeGitHub(tmp_path, tmp_path, default_branch=None)
    assert lookup_default_branch(str(tmp_path), runner=gh) is None
    gh.default_branch = "trunk"
    assert lookup_default_branch(str(tmp_path), runner=gh) == "trunk"


def test_the_default_gh_runner_reports_a_missing_binary_as_a_failed_process(tmp_path, monkeypatch):
    monkeypatch.setenv("PATH", str(tmp_path))
    proc = gh_runner(None)(["repo", "view"], str(tmp_path))
    assert proc.returncode == 127


def test_an_injected_adapter_drives_the_whole_merge(repos, tmp_path):
    origin, host, _ = repos
    cli, number = _fake(tmp_path, origin)
    github = AdapterFake(cli=cli, repo_dir=str(host))
    head = cli.tips()[CHILD_EXEC]

    result = merge_child_pr(str(host), number, PLAN, runner=github.gh)

    assert result.merged is True and result.merge_commit == cli.tips()[PLAN]
    assert cli.merge_calls() == [_expected_merge_call(number, "--merge", head)]
    assert {name for name, _ in github.calls} == {"gh"}
    assert not any(flag in call for call in cli.calls for flag in FORBIDDEN_FLAGS)


def test_an_injected_adapter_reaches_the_same_refusals_and_lookups(repos, tmp_path):
    origin, host, _ = repos
    cli, number = _fake(tmp_path, origin, base="main")
    github = AdapterFake(cli=cli, repo_dir=str(host))

    result = merge_child_pr(str(host), number, PLAN, runner=github.gh)

    assert result.merged is False
    assert "'main' is main, master or the repository default" in (result.reason or "")
    assert cli.merge_calls() == []
    assert lookup_default_branch(str(host), github=github) == "main"
    assert merge_module.view_pr(str(host), str(number), github=github)["baseRefName"] == "main"
    cli.default_branch = None
    assert lookup_default_branch(str(host), github=github) is None
    other = FakeGitHub(origin, tmp_path, default_branch="trunk")
    assert lookup_default_branch(str(host), runner=other, github=github) == "trunk"


PENDING_LEDGER = "holon-knowledge/ledger/pending/executions/E-4.jsonl"
LEDGER_LINES = {
    name: f'{{"id": "{name}", "created_at": "2026-10-0{day}T00:00:00Z"}}\n'
    for day, name in enumerate(("older", "b1", "b2", "b3", "o1", "t1"), start=1)
}


def _pending_ledger_conflict(work: Path, plan_names: tuple[str, ...]) -> None:
    _commit(work, PLAN, f"origin/{PLAN}", PENDING_LEDGER, "".join(LEDGER_LINES[n] for n in ("b1", "b2", "b3")))
    _git(work, "checkout", "-q", "-B", CHILD_EXEC, f"origin/{CHILD_EXEC}")
    _git(work, "merge", "-q", "--no-edit", PLAN)
    for branch, names in ((CHILD_EXEC, ("b1", "b2", "b3", "o1")), (PLAN, plan_names)):
        _commit(work, branch, branch, PENDING_LEDGER, "".join(LEDGER_LINES[n] for n in names))


def test_a_plan_side_older_row_above_the_base_is_united_into_the_execution_ledger(repos):
    origin, host, work = repos
    _pending_ledger_conflict(work, ("older", "b1", "b2", "b3", "t1"))

    merged = merge_module.merge_branch_detailed(str(host), PLAN, CHILD_EXEC, "merge plan in")

    assert merged.target_sha is not None and merged.reason == ""
    assert merged.target_sha == _git(origin, "rev-parse", f"refs/heads/{CHILD_EXEC}").strip()
    pushed = _git(origin, "show", f"{merged.target_sha}:{PENDING_LEDGER}")
    assert pushed.splitlines() == [LEDGER_LINES[n].strip() for n in ("older", "b1", "b2", "b3", "o1", "t1")]


def test_a_plan_side_reordered_base_row_is_refused_naming_the_ledger_file(repos):
    origin, host, work = repos
    _pending_ledger_conflict(work, ("b1", "b3", "b2", "t1"))
    before = _git(origin, "rev-parse", f"refs/heads/{CHILD_EXEC}").strip()

    merged = merge_module.merge_branch_detailed(str(host), PLAN, CHILD_EXEC, "merge plan in")

    assert merged.target_sha is None and merged.conflicts == (PENDING_LEDGER,)
    assert f"({PENDING_LEDGER} refused: ledger conflict is not append-only: theirs" in merged.reason
    assert _git(origin, "rev-parse", f"refs/heads/{CHILD_EXEC}").strip() == before
    assert len(_git(host, "worktree", "list").splitlines()) == 1


PLANS_LEDGER = "holon-knowledge/ledger/plans.jsonl"
PROMOTED = "holon-knowledge/ledger/pending/plans/I-1.jsonl"


def _promote_on_plan(work: Path) -> None:
    _git(work, "checkout", "-q", "-B", PLAN, f"origin/{PLAN}")
    (work / PLANS_LEDGER).write_text(LEDGER_LINES["older"] + LEDGER_LINES["b1"], encoding="utf-8")
    _git(work, "rm", "-q", PROMOTED)
    _git(work, "add", "-A")
    _git(work, "commit", "-q", "-m", "promote pending fragments")
    _git(work, "push", "-q", "origin", f"HEAD:refs/heads/{PLAN}")


def test_parent_integration_keeps_only_the_promoted_fragment_rows_not_yet_canonical(repos):
    origin, host, work = repos
    _commit(work, PLAN, f"origin/{PLAN}", PLANS_LEDGER, LEDGER_LINES["older"])
    _commit(work, PLAN, PLAN, PROMOTED, LEDGER_LINES["b1"])
    _git(work, "checkout", "-q", "-B", CHILD_EXEC, f"origin/{CHILD_EXEC}")
    _git(work, "merge", "-q", "--no-edit", PLAN)
    _commit(work, CHILD_EXEC, CHILD_EXEC, PROMOTED, LEDGER_LINES["b1"] + LEDGER_LINES["o1"])
    _promote_on_plan(work)

    merged = merge_module.merge_branch_detailed(str(host), PLAN, CHILD_EXEC, "merge plan in")

    assert merged.target_sha is not None and merged.reason == ""
    assert _git(origin, "show", f"{merged.target_sha}:{PROMOTED}") == LEDGER_LINES["o1"].strip()
    plan_ledger = _git(origin, "show", f"refs/heads/{PLAN}:{PLANS_LEDGER}")
    assert _git(origin, "show", f"{merged.target_sha}:{PLANS_LEDGER}") == plan_ledger


def test_parent_integration_still_stops_on_a_code_file_modify_delete(repos):
    origin, host, work = repos
    _commit(work, CHILD_EXEC, f"origin/{CHILD_EXEC}", "README.md", "child\n")
    _git(work, "checkout", "-q", "-B", PLAN, f"origin/{PLAN}")
    _git(work, "rm", "-q", "README.md")
    _git(work, "commit", "-q", "-m", "drop the readme")
    _git(work, "push", "-q", "origin", f"HEAD:refs/heads/{PLAN}")
    before = _git(origin, "rev-parse", f"refs/heads/{CHILD_EXEC}").strip()

    merged = merge_module.merge_branch_detailed(str(host), PLAN, CHILD_EXEC, "merge plan in")

    assert merged.target_sha is None and merged.conflicts == ("README.md",)
    assert "(outside holon-knowledge/ledger/*.jsonl: README.md)" in merged.reason
    assert _git(origin, "rev-parse", f"refs/heads/{CHILD_EXEC}").strip() == before


def test_a_failed_merge_with_no_conflicted_file_reports_the_git_error(repos):
    _, _, work = repos
    _git(work, "fetch", "-q", "origin")
    _git(work, "checkout", "-q", "-B", PLAN, f"origin/{PLAN}")
    (work / "src").mkdir(exist_ok=True)
    (work / "src" / "parser.py").write_text("UNTRACKED = 1\n", encoding="utf-8")

    reason, conflicts = merge_module._merge_in_worktree(str(work), f"origin/{CHILD_EXEC}", "merge child in")

    assert conflicts == ()
    assert reason is not None and reason.startswith(f"merging 'origin/{CHILD_EXEC}' conflicts (")
    assert "untracked working tree files would be overwritten by merge" in reason
    assert "no unmerged path could be read" not in reason
