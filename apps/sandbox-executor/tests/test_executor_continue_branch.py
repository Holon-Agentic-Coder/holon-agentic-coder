from __future__ import annotations

import json
import subprocess
from collections.abc import Callable
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from sandbox_executor.entrypoint import executor
from sandbox_executor.entrypoint.execution_args import (
    CONTINUE_EXECUTION_TOKEN,
    TARGETED_EXECUTE_TESTS_FLAG,
    ExecutionArgs,
    _read_intent_row,
)
from sandbox_executor.entrypoint.executor import continue_branch, seams
from sandbox_executor.entrypoint.executor.continue_branch import (
    ExecutionIdentity,
    amendment_note,
    execution_identity,
    start_continued_branch,
)
from sandbox_executor.entrypoint.executor.run import ExecutionRun
from sandbox_executor.entrypoint.partial_resume import merge_plan_tip
from sandbox_executor.entrypoint.taken_ids import taken_child_ids
from sandbox_executor.flow.stages import execute_amend
from sandbox_executor.git import GitRepository
from sandbox_executor.ledger import build_execution_id

from tests.git_global_isolation import isolate_git_global_config
from tests.repo_templates import copy_template, shared_template

AGENT = "claude-agent"
MODEL = "claude-opus-5-5"
INTENT = "I-1-x/_"
PREFIX = "I-1-x/P-2-CLA-CO5.5"
PLAN = f"{PREFIX}/_"
EXEC_ID = "E-100-CLA-CO5.5"
EXEC = f"{PREFIX}/{EXEC_ID}/_"
LEDGER_DIR = "holon-knowledge/ledger"
INTENTS = f"{LEDGER_DIR}/intents.jsonl"
NOTES = f"executions/{EXEC_ID}.md"
ALL_REFS = ("for-each-ref", "--format=%(refname) %(objectname)")
AMENDED_FIELDS = ["acceptance_criteria", "goal"]
MINT_SECOND = 4102444800


def git(repo: Path, *args: str) -> str:
    res = subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True, text=True)
    return res.stdout.strip()


def commit_file(repo: Path, path: str, text: str, message: str, mode: str = "a") -> str:
    target = repo / path
    target.parent.mkdir(parents=True, exist_ok=True)
    with open(target, mode, encoding="utf-8") as f:
        f.write(text)
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", message)
    return git(repo, "rev-parse", "HEAD")


def ledger_line(**fields: Any) -> str:
    return json.dumps(fields) + "\n"


def _build_amended_repos(root: Path) -> None:
    origin = root / "origin.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(origin)], check=True)
    repo = root / "host"
    subprocess.run(["git", "clone", "-q", str(origin), str(repo)], check=True, capture_output=True)
    for key, value in (("user.email", "t@holon.com"), ("user.name", "T"), ("commit.gpgsign", "false")):
        git(repo, "config", key, value)
    git(repo, "checkout", "-q", "-b", "main")
    commit_file(repo, "src/app.py", "APP = 1\n", "base")
    git(repo, "checkout", "-q", "-b", INTENT)
    commit_file(repo, INTENTS, ledger_line(branch=INTENT, intent_id="I-1-x", goal="first goal"), "intent")
    git(repo, "checkout", "-q", "-b", PLAN)
    commit_file(repo, "plans/I-1-x/P-2-CLA-CO5.5.md", "# plan\n", "plan")
    plan_row = ledger_line(plan_id="P-2-CLA-CO5.5", intent_branch=INTENT, plan_file="plans/I-1-x/P-2-CLA-CO5.5.md")
    commit_file(repo, f"{LEDGER_DIR}/plans.jsonl", plan_row, "plan row")
    git(repo, "checkout", "-q", "-b", EXEC)
    commit_file(repo, "src/app.py", "EARLIER = 2\n", "earlier run")
    commit_file(repo, NOTES, "# Execution Record\n", "notes")
    summary = ledger_line(entry_type="summary", execution_id=EXEC_ID, plan_branch=PLAN, status="success")
    commit_file(repo, f"{LEDGER_DIR}/executions.jsonl", summary, "summary row")
    git(repo, "checkout", "-q", PLAN)
    amended = ledger_line(
        branch=INTENT,
        intent_id="I-1-x",
        goal="amended goal",
        status="amended",
        ledger_revision=2,
        amendment_in_place={"amended_fields": AMENDED_FIELDS, "plan_branch": PLAN, "plan_revision": 1},
    )
    commit_file(repo, INTENTS, amended, "amended intent row")
    commit_file(repo, "plans/I-1-x/P-2-CLA-CO5.5.md", "revision 2\n", "plan revision 2")
    for branch in ("main", INTENT, PLAN, EXEC):
        git(repo, "push", "-q", "origin", branch)
    git(repo, "checkout", "-q", "main")


@pytest.fixture
def host(tmp_path_factory: pytest.TempPathFactory, tmp_path: Path, hermetic_git_config: str) -> Path:
    template = shared_template(tmp_path_factory, "continued-execution-template", _build_amended_repos)[0]
    return copy_template(template, tmp_path) / "host"


def continued_args(branch: str = EXEC) -> ExecutionArgs:
    args = ExecutionArgs.from_argv(["executor.py", PLAN, AGENT, MODEL, f"{CONTINUE_EXECUTION_TOKEN}{branch}"])
    assert (args.plan_branch, args.continued_branch) == (PLAN, branch)
    return args


def start(repo: Path, branch: str = EXEC) -> str | None:
    git_repo = GitRepository(repo)
    merge = partial(
        merge_plan_tip,
        git_repo,
        configure_identity=partial(executor._configure_executor_identity, str(repo)),
        reconcile=partial(executor._reconcile_conflicted_merge, git_repo, str(repo)),
    )
    return start_continued_branch(git_repo, branch, git(repo, "rev-parse", f"refs/remotes/origin/{PLAN}"), merge)


def push_foreign_commit(repo: Path, branch: str, path: str, text: str, mode: str = "a") -> str:
    clone = repo.parent / "foreign"
    git(repo.parent, "clone", "-q", "--branch", branch, str(repo.parent / "origin.git"), str(clone))
    for key, value in (("user.email", "f@holon.com"), ("user.name", "F"), ("commit.gpgsign", "false")):
        git(clone, "config", key, value)
    sha = commit_file(clone, path, text, f"foreign commit on {branch}", mode)
    git(clone, "push", "-q", "origin", f"HEAD:refs/heads/{branch}")
    git(repo, "fetch", "-q", "origin")
    return sha


def execution_branches(repo: Path) -> list[str]:
    listed = git(repo, "for-each-ref", "--format=%(refname:short)", f"refs/heads/{PREFIX}/").splitlines()
    return [branch for branch in listed if "/E-" in branch]


@pytest.mark.parametrize("partial_branch", [None, f"{PREFIX}/E-90-CLA-CO5.5/_"])
@pytest.mark.parametrize("targeted", [False, True])
@pytest.mark.parametrize("token_position", [1, 2, 4, None])
def test_the_token_is_parsed_and_the_positional_arguments_stay(
    partial_branch: str | None, targeted: bool, token_position: int | None
) -> None:
    argv = ["executor.py", PLAN, AGENT, MODEL, *([partial_branch] if partial_branch else [])]
    if targeted:
        argv.append(TARGETED_EXECUTE_TESTS_FLAG)
    token = f"{CONTINUE_EXECUTION_TOKEN}{EXEC}"
    argv.insert(len(argv) if token_position is None else token_position, token)

    args = ExecutionArgs.from_argv(argv)

    assert args == ExecutionArgs(PLAN, AGENT, MODEL, partial_branch, targeted, EXEC)


def test_without_the_token_no_branch_is_continued() -> None:
    args = ExecutionArgs.from_argv(["executor.py", PLAN, AGENT, MODEL])

    assert args.continued_branch is None
    assert args == ExecutionArgs(PLAN, AGENT, MODEL, None)


def test_the_argument_list_of_the_host_step_names_the_same_branch() -> None:
    host_arguments = [PLAN, AGENT, MODEL, f"{execute_amend.CONTINUE_EXECUTION_TOKEN}{EXEC}"]

    args = ExecutionArgs.from_argv(["executor.py", *host_arguments])

    assert (args.plan_branch, args.agent_name, args.model_name) == (PLAN, AGENT, MODEL)
    assert args.continued_branch == EXEC
    assert args.partial_branch is None


def test_the_identity_of_a_continued_branch_is_the_id_in_its_name(host: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def minted(*_args: object, **_kwargs: object) -> str:
        raise AssertionError("an execution id was minted for a continued branch")

    monkeypatch.setattr(continue_branch, "build_execution_id", minted)

    identity = execution_identity(GitRepository(host), continued_args(), PREFIX)

    assert identity == ExecutionIdentity(100, EXEC_ID, EXEC)


def test_without_the_token_a_new_id_and_branch_are_minted_as_before(
    host: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(continue_branch, "time", SimpleNamespace(time=lambda: MINT_SECOND + 0.7))
    repo = GitRepository(host)
    args = ExecutionArgs.from_argv(["executor.py", PLAN, AGENT, MODEL])

    identity = execution_identity(repo, args, PREFIX)

    expected_id = build_execution_id(MINT_SECOND, PREFIX, AGENT, MODEL, taken=taken_child_ids(repo, PREFIX, "E"))
    assert identity == ExecutionIdentity(MINT_SECOND, expected_id, f"{PREFIX}/{expected_id}/_")
    assert identity.exec_id not in (EXEC_ID, "")


@pytest.mark.parametrize(
    "value",
    [
        f"I-1-x/P-9-CLA-CO5.5/{EXEC_ID}/_",
        f"{PREFIX}/E-90-CLA-CO5.5/{EXEC_ID}/_",
        f"{PREFIX}/{EXEC_ID}",
        f"{PREFIX}/{EXEC_ID}/../{EXEC_ID}/_",
        f"{PREFIX}/E-abc-CLA-CO5.5/_",
        f"{PREFIX}/P-100-CLA-CO5.5/_",
        f"refs/heads/{EXEC}",
        PLAN,
        "main",
        "",
    ],
)
def test_a_value_that_is_no_execution_branch_of_the_plan_is_refused(
    host: Path, capsys: pytest.CaptureFixture[str], value: str
) -> None:
    before = git(host, *ALL_REFS)

    with pytest.raises(SystemExit) as refused:
        execution_identity(GitRepository(host), continued_args(value), PREFIX)

    assert refused.value.code == 1
    assert f"'{value}' is not an execution branch of the plan '{PLAN}'" in capsys.readouterr().err
    assert git(host, *ALL_REFS) == before
    assert git(host, "rev-parse", "--abbrev-ref", "HEAD") == "main"


def test_a_well_formed_branch_that_the_repository_does_not_hold_is_refused(
    host: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    absent = f"{PREFIX}/E-555-CLA-CO5.5/_"
    before = git(host, *ALL_REFS)

    with pytest.raises(SystemExit) as refused:
        execution_identity(GitRepository(host), continued_args(absent), PREFIX)

    assert refused.value.code == 1
    assert f"the execution branch '{absent}'" in capsys.readouterr().err
    assert git(host, *ALL_REFS) == before


def test_the_existing_branch_is_checked_out_and_the_revised_plan_is_merged(host: Path) -> None:
    earlier_tip = git(host, "rev-parse", f"refs/heads/{EXEC}")
    plan_tip = git(host, "rev-parse", f"refs/remotes/origin/{PLAN}")

    guard_base = start(host)

    assert guard_base == git(host, "rev-parse", "HEAD")
    assert git(host, "rev-parse", "--abbrev-ref", "HEAD") == EXEC
    git(host, "merge-base", "--is-ancestor", earlier_tip, "HEAD")
    git(host, "merge-base", "--is-ancestor", plan_tip, "HEAD")
    assert git(host, "rev-parse", "HEAD^1") == earlier_tip
    assert "EARLIER = 2" in (host / "src/app.py").read_text(encoding="utf-8")
    assert "revision 2" in (host / "plans/I-1-x/P-2-CLA-CO5.5.md").read_text(encoding="utf-8")
    assert git(host, "status", "--porcelain") == ""
    assert execution_branches(host) == [EXEC]


def test_a_local_branch_behind_its_fetched_tip_is_fast_forwarded(host: Path) -> None:
    fetched_tip = push_foreign_commit(host, EXEC, "src/later.py", "LATER = 3\n")
    assert git(host, "rev-parse", f"refs/heads/{EXEC}") != fetched_tip

    start(host)

    git(host, "merge-base", "--is-ancestor", fetched_tip, "HEAD")
    assert git(host, "rev-parse", "HEAD^1") == fetched_tip


def test_a_branch_that_is_only_fetched_is_created_from_the_fetched_tip(host: Path) -> None:
    fetched_tip = git(host, "rev-parse", f"refs/remotes/origin/{EXEC}")
    git(host, "branch", "-q", "-D", EXEC)

    start(host)

    assert git(host, "rev-parse", "--abbrev-ref", "HEAD") == EXEC
    assert git(host, "rev-parse", "HEAD^1") == fetched_tip


def test_a_local_branch_ahead_of_its_fetched_tip_keeps_its_commits(host: Path) -> None:
    git(host, "checkout", "-q", EXEC)
    unpublished = commit_file(host, "src/unpublished.py", "KEPT = 4\n", "commit of a run that was not pushed")
    git(host, "checkout", "-q", "main")

    start(host)

    assert git(host, "rev-parse", "HEAD^1") == unpublished


def test_a_diverged_local_branch_is_refused_and_nothing_is_reset(
    host: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    git(host, "checkout", "-q", EXEC)
    local_tip = commit_file(host, "src/local.py", "LOCAL = 5\n", "local only")
    git(host, "checkout", "-q", "main")
    fetched_tip = push_foreign_commit(host, EXEC, "src/foreign.py", "FOREIGN = 6\n")
    before = git(host, *ALL_REFS)

    with pytest.raises(SystemExit) as refused:
        start(host)

    assert refused.value.code == 1
    error = capsys.readouterr().err
    assert f"the local execution branch '{EXEC}' and its fetched tip have diverged" in error
    assert local_tip in error and fetched_tip in error
    assert git(host, *ALL_REFS) == before
    assert git(host, "rev-parse", "--abbrev-ref", "HEAD") == "main"


def test_a_conflict_outside_the_ledgers_stops_the_run_and_leaves_the_branch(
    host: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    push_foreign_commit(host, PLAN, "src/app.py", "REVISED = 7\n")
    earlier_tip = git(host, "rev-parse", f"refs/heads/{EXEC}")

    with pytest.raises(SystemExit) as refused:
        start(host)

    assert refused.value.code == 1
    error = capsys.readouterr().err
    assert f"the revised plan does not merge into the existing execution branch '{EXEC}'" in error
    assert "src/app.py" in error
    assert git(host, "rev-parse", f"refs/heads/{EXEC}") == earlier_tip
    assert git(host, "rev-parse", "HEAD") == earlier_tip
    assert git(host, "status", "--porcelain") == ""
    assert not (Path(git(host, "rev-parse", "--absolute-git-dir")) / "MERGE_HEAD").exists()


def test_a_conflict_in_a_ledger_only_is_reconciled_and_the_run_starts(host: Path) -> None:
    git(host, "checkout", "-q", EXEC)
    own_row = ledger_line(branch="I-7-other/_", intent_id="I-7-other", goal="row of the execution branch")
    earlier_tip = commit_file(host, INTENTS, own_row, "intent row on the execution branch")
    git(host, "push", "-q", "origin", EXEC)
    git(host, "checkout", "-q", "main")

    start(host)

    git(host, "merge-base", "--is-ancestor", earlier_tip, "HEAD")
    assert git(host, "status", "--porcelain") == ""
    merged = (host / INTENTS).read_text(encoding="utf-8")
    assert "row of the execution branch" in merged and "amended goal" in merged
    newest = _read_intent_row(str(host), INTENT)
    assert newest is not None and newest["goal"] == "amended goal"


def test_the_amendment_note_names_the_fields_the_branch_and_the_notes() -> None:
    row = {"amendment_in_place": {"amended_fields": AMENDED_FIELDS}}

    note = amendment_note(EXEC, row, NOTES)

    assert "Amended intent field(s): acceptance_criteria, goal." in note
    assert f"on '{EXEC}'" in note
    assert "Implement only what the revised plan needs for the amendment" in note
    assert f"`{NOTES}`" in note and "instead of replacing them" in note
    assert "Amended intent field(s): not recorded" in amendment_note(EXEC, {"goal": "g"}, NOTES)


class _PromptCaptured(Exception):
    pass


def _prompt_of_a_run(host: Path, monkeypatch: pytest.MonkeyPatch, args: ExecutionArgs) -> tuple[ExecutionRun, str]:
    def capture(_build_cmd: Callable[[str], list[str]], full_prompt: str, **_kwargs: object) -> None:
        raise _PromptCaptured(full_prompt)

    isolate_git_global_config(monkeypatch, host.parent / "git-global")
    monkeypatch.setattr("sandbox_executor.flow.stage_conflicts.check_and_resolve_stage_conflicts", lambda **_kw: {})
    monkeypatch.setattr(seams, "supervise_authoring_turn", capture)
    run = ExecutionRun(args)
    run.repo_dir = str(host)
    run.runner = SimpleNamespace(uses_stdin=False)
    run.prepare_workspace()
    run.load_plan()
    with pytest.raises(_PromptCaptured) as captured:
        run.run_turns()
    return run, str(captured.value)


def test_a_continued_run_keeps_its_id_and_is_told_what_the_amendment_needs(
    host: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    earlier_tip = git(host, "rev-parse", f"refs/heads/{EXEC}")

    run, prompt = _prompt_of_a_run(host, monkeypatch, continued_args())

    assert (run.exec_id, run.exec_branch, run.exec_seq, run.notes_rel) == (EXEC_ID, EXEC, 100, NOTES)
    assert run.partial_head is None
    assert run.intent_data["goal"] == "amended goal"
    assert git(host, "rev-parse", "--abbrev-ref", "HEAD") == EXEC
    assert git(host, "rev-parse", "HEAD^1") == earlier_tip
    assert run.plan_tip == git(host, "rev-parse", "HEAD")
    assert amendment_note(EXEC, run.intent_data, NOTES) in prompt
    assert "Amended intent field(s): acceptance_criteria, goal." in prompt
    assert "revision 2" in prompt
    assert execution_branches(host) == [EXEC]


def test_a_continued_run_that_changes_nothing_is_an_empty_diff_whatever_the_earlier_run_changed(
    host: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run, _prompt = _prompt_of_a_run(host, monkeypatch, continued_args())
    assert "EARLIER = 2" in (host / "src/app.py").read_text(encoding="utf-8")
    commit_file(host, NOTES, "amended run notes\n", "notes of a run that changed no code")
    run.exec_status = "success"

    run.work_checker._guard_empty_diff()

    assert (run.exec_status, run.failure_reason) == ("failed", "empty_diff")


def test_a_continued_run_that_changes_code_passes_the_empty_diff_guard(
    host: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run, _prompt = _prompt_of_a_run(host, monkeypatch, continued_args())
    commit_file(host, "src/app.py", "AMENDED = 3\n", "amended run")
    run.exec_status = "success"

    run.work_checker._guard_empty_diff()

    assert (run.exec_status, run.failure_reason) == ("success", None)


def test_a_run_without_the_token_starts_a_new_branch_and_gets_no_amendment_note(
    host: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    args = ExecutionArgs.from_argv(["executor.py", PLAN, AGENT, MODEL])

    run, prompt = _prompt_of_a_run(host, monkeypatch, args)

    assert run.exec_id and run.exec_id != EXEC_ID
    assert run.exec_branch == f"{PREFIX}/{run.exec_id}/_"
    assert git(host, "rev-parse", "--abbrev-ref", "HEAD") == run.exec_branch
    assert git(host, "rev-parse", "HEAD") == git(host, "rev-parse", f"refs/remotes/origin/{PLAN}")
    assert "Amendment:" not in prompt
    assert git(host, "rev-parse", f"refs/heads/{EXEC}") == git(host, "rev-parse", f"refs/remotes/origin/{EXEC}")
