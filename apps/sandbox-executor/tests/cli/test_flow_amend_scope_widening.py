from __future__ import annotations

import contextlib
import json
import logging
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor.cli import main
from sandbox_executor.cli.commands import _flow_amend_record as amend_record
from sandbox_executor.flow import FlowContext, FlowStage, StageResult, StageStatus
from sandbox_executor.flow.checkpoint import load_checkpoint
from sandbox_executor.flow.checkpoint_discovery import get_default_checkpoint_path
from sandbox_executor.flow.child_progress import IN_PROGRESS, PROGRESS_KEY
from sandbox_executor.flow.git_refs import _append_ledger_row
from sandbox_executor.flow.pipeline import PipelineEngine
from sandbox_executor.flow.stages.parent_takeover import _take_over_child_files
from sandbox_executor.flow.stages.recorded_touch_sets import _plan_key
from sandbox_executor.flow.stages.split_amendment import _SPLIT_AMENDMENT_KEY, _decomposition_payload
from sandbox_executor.flow.stages.touch_set_guard import (
    _advisory_touch_set,
    _resolve_effective_touch_set,
    touch_set_violation,
)
from sandbox_executor.flow.stages.touch_set_widening import try_preserve_passing_widening
from sandbox_executor.flow.trusted_widenings import (
    _record_accepted,
    _record_widening,
    _repository_key,
    _trusted_state_dir,
)
from sandbox_executor.flow.whole_tree_ratchets import WHOLE_TREE_RATCHETS_CONFIG
from sandbox_executor.intent_refresh import SELF_EXPLAINING_MARKER
from sandbox_executor.ledger import read_merged_rows_at_ref
from sandbox_executor.module_budget_guard import MODULE_BUDGET_CONFIG
from sandbox_executor.out_of_touch_set_evidence import OutOfTouchSetRequest, WidenDecision, widened_plan_row

from tests.process_helpers import checked_git, write_json_lines

_INTENT_PREFIX = "I-1798371787-scope-widening"
_INTENT_BRANCH = f"{_INTENT_PREFIX}/_"
_PLAN_ID = "P-1798371846-ANA-G4N"
_PLAN_BRANCH = f"{_INTENT_PREFIX}/{_PLAN_ID}/_"
_EXEC_BRANCH = f"{_INTENT_PREFIX}/{_PLAN_ID}/E-1798372116-ANA-G4N/_"
_CHILD_PLAN_ID = "P-1798371900-SUB-1"
_CHILD_PLAN_BRANCH = f"{_INTENT_PREFIX}/{_PLAN_ID}/{_CHILD_PLAN_ID}/_"
_CHILD_EXEC = f"{_INTENT_PREFIX}/{_PLAN_ID}/{_CHILD_PLAN_ID}/E-1798371901-SUB-1/_"
_OTHER_BRANCH = "I-1798371787-other/P-1798371846-OTH-1/E-1798372116-OTH-1/_"
_LEDGER_DIR = "holon-knowledge/ledger"
_RATCHET_GATE = "scripts/ratchet_gate.py"
_ALL_REFS = ("for-each-ref", "--format=%(refname) %(objectname)")


def _base_fields(**overrides: Any) -> dict[str, Any]:
    return {
        "slug": "scope-widening",
        "title": "Scope widening",
        "goal": f"Widen scope on amendment; {SELF_EXPLAINING_MARKER}.",
        "acceptance_criteria": ["Stage 5 accepts amended scope files"],
        "target_branch": "main",
        "scope": ["src/app.py"],
        "out_of_scope": ["src/excluded.py"],
        "reserved": ["src/reserved.py"],
        **overrides,
    }


def _commit_all(repo: Path, message: str) -> None:
    checked_git(repo, "add", "-A")
    checked_git(repo, "commit", "-q", "-m", message)


@dataclass
class ScopeWideningEnv:
    origin: Path
    host: Path
    home: Path
    checkpoint: Path
    intent_file: Path
    open_prs: list[dict[str, Any]]
    monkeypatch: pytest.MonkeyPatch

    def state_file(self) -> Path:
        return Path(_trusted_state_dir(str(self.host))) / f"{_repository_key(str(self.host))}.json"

    def run_amend(self, fields: dict[str, Any], *extra_flags: str) -> int:
        self.intent_file.write_text(json.dumps(fields), encoding="utf-8")
        argv = [
            "holon",
            "flow",
            str(self.intent_file),
            "--checkpoint",
            str(self.checkpoint),
            "--amend-intent",
            *extra_flags,
        ]
        self.monkeypatch.setattr(sys, "argv", argv)
        with pytest.raises(SystemExit) as exited:
            main()
        return int(exited.value.code)

    def snapshot(self) -> tuple[str, str, bytes, bytes | None]:
        sf = self.state_file()
        return (
            checked_git(self.origin, *_ALL_REFS),
            checked_git(self.host, *_ALL_REFS),
            self.checkpoint.read_bytes(),
            sf.read_bytes() if sf.exists() else None,
        )


def _seed_repo(tmp_path: Path) -> tuple[Path, Path, dict[str, Any]]:
    origin, host = tmp_path / "origin.git", tmp_path / "host"
    checked_git(tmp_path, "init", "-q", "--bare", "-b", "main", str(origin))
    checked_git(tmp_path, "init", "-q", "-b", "main", str(host))
    for ledger in ("intents.jsonl", "plans.jsonl", "executions.jsonl"):
        write_json_lines(host / _LEDGER_DIR / ledger, [])
    (host / "src" / "dir").mkdir(parents=True)
    for rel in ("src/app.py", "src/extra.py", "src/stray.py", "src/excluded.py", "src/reserved.py", "src/dir/mod.py"):
        (host / rel).write_text("x = 1\n", encoding="utf-8")
    (host / "scripts").mkdir()
    (host / _RATCHET_GATE).write_text("GATE = 1\n", encoding="utf-8")
    ratchet_path = host / WHOLE_TREE_RATCHETS_CONFIG
    ratchet_path.parent.mkdir(parents=True, exist_ok=True)
    ratchet_path.write_text(
        json.dumps({"scan_roots": ["src/"], "ratchet_paths": [_RATCHET_GATE, MODULE_BUDGET_CONFIG]}),
        encoding="utf-8",
    )
    (host / MODULE_BUDGET_CONFIG).write_text("{}\n", encoding="utf-8")
    _commit_all(host, "seed")
    checked_git(host, "remote", "add", "origin", str(origin))
    checked_git(host, "push", "-q", "origin", "main")
    checked_git(host, "checkout", "-q", "-b", _INTENT_BRANCH)
    intent_row = {**_base_fields(), "status": "created", "created_at": "2026-12-27T00:00:00Z", "branch": _INTENT_PREFIX}
    write_json_lines(host / _LEDGER_DIR / "intents.jsonl", [intent_row])
    _commit_all(host, "intent")
    checked_git(host, "checkout", "-q", "-b", _PLAN_BRANCH)
    plan_row = {
        "plan_id": _PLAN_ID,
        "intent_branch": _INTENT_BRANCH,
        "status": "proposed",
        "touch_set": ["src/app.py"],
        "ledger_revision": 1,
    }
    write_json_lines(host / _LEDGER_DIR / "plans.jsonl", [plan_row])
    _commit_all(host, "plan")
    checked_git(host, "checkout", "-q", "-b", _EXEC_BRANCH)
    (host / "src" / "app.py").write_text("x = 2\n", encoding="utf-8")
    _commit_all(host, "execute")
    checked_git(host, "push", "-q", "origin", _INTENT_BRANCH, _PLAN_BRANCH, _EXEC_BRANCH)
    # why: git 2.48 and newer creates refs/remotes/origin/HEAD on the first fetch, so it happens before any snapshot
    checked_git(host, "fetch", "-q", "origin")
    _record_accepted(str(host), _PLAN_ID, ["src/app.py"], "run-seed")
    return origin, host, intent_row


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> ScopeWideningEnv:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    origin, host, intent_row = _seed_repo(tmp_path)

    open_prs: list[dict[str, Any]] = []

    def fake_gh(args: list[str], cwd: str) -> subprocess.CompletedProcess[str]:
        if args[:2] == ["pr", "list"]:
            return subprocess.CompletedProcess(["gh", *args], 0, json.dumps(open_prs), "")
        if args[:2] == ["pr", "diff"]:
            num = int(args[2])
            head = next((pr["headRefName"] for pr in open_prs if pr["number"] == num), "")
            diff = checked_git(Path(cwd), "diff", f"origin/main...origin/{head}") if head else ""
            return subprocess.CompletedProcess(["gh", *args], 0, diff + "\n", "")
        return subprocess.CompletedProcess(["gh", *args], 0, "[]", "")

    monkeypatch.setattr("sandbox_executor.flow.github.merge.gh_runner", lambda *_a, **_kw: fake_gh)
    monkeypatch.setattr("sandbox_executor.cli.preflight_gate", lambda *_a, **_kw: None)
    monkeypatch.setattr("sandbox_executor.cli.commands.flow.refresh_stale_runner_image", lambda *_a, **_kw: None)
    monkeypatch.setattr("sandbox_executor.cli.commands.flow.refuse_overlapping_launch", lambda *_a, **_kw: None)
    monkeypatch.setattr("sandbox_executor.cli.commands.flow.redirect_default_branch_target", lambda *_a, **_kw: None)
    monkeypatch.setattr("sandbox_executor.cli.commands.flow.apply_terminal_gate", lambda _c, code, _r: code)
    monkeypatch.setattr(
        "sandbox_executor.cli.commands.flow.flow_lease_scope", lambda *_a, **_kw: contextlib.nullcontext()
    )
    monkeypatch.setattr(
        PipelineEngine,
        "run",
        lambda self, from_stage=None: {
            "status": "completed",
            "stages": {},
            "context": self.context.to_dict(),
            "exit_code": 0,
        },
    )

    context = FlowContext(target_worktree=str(host), intent_data=dict(intent_row))
    context.intent_branch = _INTENT_BRANCH
    context.plan_branch = _PLAN_BRANCH
    context.execution_branch = _EXEC_BRANCH
    env_obj = ScopeWideningEnv(
        origin, host, home, tmp_path / "checkpoint.json", tmp_path / "intent.json", open_prs, monkeypatch
    )
    env_obj.checkpoint.write_text(
        json.dumps({"context": context.to_dict(), "current_stage": FlowStage.REVIEW.value}), encoding="utf-8"
    )
    return env_obj


def _split_into_one_sub_intent(env: ScopeWideningEnv) -> None:
    checked_git(env.host, "checkout", "-q", "-b", _CHILD_EXEC, _PLAN_BRANCH)
    (env.host / "src" / "app.py").write_text("x = 3\n", encoding="utf-8")
    _commit_all(env.host, "sub-intent execution")
    checked_git(env.host, "push", "-q", "origin", f"{_PLAN_BRANCH}:refs/heads/{_CHILD_PLAN_BRANCH}", _CHILD_EXEC)
    checked_git(env.host, "checkout", "-q", _EXEC_BRANCH)
    env.open_prs.append({"number": 43, "headRefName": _CHILD_EXEC, "baseRefName": _EXEC_BRANCH})
    child = {
        "index": 1,
        "slug": "part-1",
        "intent_branch": _CHILD_PLAN_BRANCH,
        "execution_branch": _CHILD_EXEC,
        "pr_number": 43,
        "status": IN_PROGRESS,
    }
    split_ctx = load_checkpoint(str(env.checkpoint)).context
    split_ctx.stage_results[FlowStage.EXECUTE.value] = StageResult(
        FlowStage.EXECUTE,
        StageStatus.RUNNING,
        payload={
            "decomposed": True,
            "plan_branch": _PLAN_BRANCH,
            "execution_branch": _EXEC_BRANCH,
            "sub_intents": [{"slug": "part-1", "goal": "Add the first part"}],
            PROGRESS_KEY: [child],
        },
    )
    env.checkpoint.write_text(
        json.dumps({"context": split_ctx.to_dict(), "current_stage": FlowStage.EXECUTE.value}), encoding="utf-8"
    )


def _publish_other_flow(env: ScopeWideningEnv, *held_files: str) -> dict[str, Any]:
    checked_git(env.host, "checkout", "-q", "-b", _OTHER_BRANCH, "main")
    for held in held_files:
        (env.host / held).write_text("x = 99\n", encoding="utf-8")
    _commit_all(env.host, "other flow changes its files")
    checked_git(env.host, "push", "-q", "origin", _OTHER_BRANCH)
    checked_git(env.host, "checkout", "-q", _EXEC_BRANCH)
    return {"number": 99, "headRefName": _OTHER_BRANCH, "baseRefName": "main"}


def test_non_split_and_split_parent_take_over_amended_scope_for_stage5(env: ScopeWideningEnv) -> None:
    assert touch_set_violation(load_checkpoint(str(env.checkpoint)).context, ["src/app.py", "src/extra.py"]) == [
        "src/extra.py"
    ]
    assert env.run_amend(_base_fields(scope=["src/app.py", "src/extra.py"])) == 0
    ctx = load_checkpoint(str(env.checkpoint)).context
    assert touch_set_violation(ctx, ["src/app.py", "src/extra.py"]) == []
    assert touch_set_violation(ctx, ["src/app.py", "src/extra.py", "src/stray.py"]) == ["src/stray.py"]

    _split_into_one_sub_intent(env)
    assert _decomposition_payload(load_checkpoint(str(env.checkpoint)).context) is not None
    assert env.run_amend(_base_fields(scope=["src/app.py", "src/extra.py", "src/dir/mod.py"])) == 0
    split_parent = load_checkpoint(str(env.checkpoint)).context
    assert _decomposition_payload(split_parent) is not None
    assert touch_set_violation(split_parent, ["src/app.py", "src/extra.py", "src/dir/mod.py"]) == []
    assert touch_set_violation(split_parent, ["src/dir/mod.py", "src/stray.py"]) == ["src/stray.py"]

    amended_goal = f"Widen scope on amendment of a split flow; {SELF_EXPLAINING_MARKER}."
    widened_scope = ["src/app.py", "src/extra.py", "src/dir/mod.py", "src/new.py"]
    assert env.run_amend(_base_fields(scope=widened_scope, goal=amended_goal)) == 0
    replanned_parent = load_checkpoint(str(env.checkpoint)).context
    assert _SPLIT_AMENDMENT_KEY in replanned_parent.intent_data
    assert touch_set_violation(replanned_parent, widened_scope) == []
    assert touch_set_violation(replanned_parent, ["src/new.py", "src/stray.py"]) == ["src/stray.py"]


def test_ineligible_entries_are_skipped_with_reasons_and_unreadable_ratchet_fails(
    env: ScopeWideningEnv, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.WARNING)
    reason_of = {
        "src/excluded.py": "matched the intent's out_of_scope list",
        "src/reserved.py": "matched the intent's reserved list",
        MODULE_BUDGET_CONFIG: "module budget file without 'module_budget_change'",
        _RATCHET_GATE: "whole-tree ratchet or gate file",
        "src/dir/": "directory entry",
        "src/dir": "directory entry",
        "src/*.py": "glob pattern",
    }
    assert env.run_amend(_base_fields(scope=["src/app.py", *reason_of])) == 0
    messages = [record.getMessage() for record in caplog.records]
    for entry, reason in reason_of.items():
        assert any(f"did not take over '{entry}': " in message and reason in message for message in messages)
    ctx = load_checkpoint(str(env.checkpoint)).context
    changed_files = (
        "src/excluded.py",
        "src/reserved.py",
        MODULE_BUDGET_CONFIG,
        _RATCHET_GATE,
        "src/dir/mod.py",
        "src/stray.py",
    )
    for changed in changed_files:
        assert touch_set_violation(ctx, [changed]) == [changed]

    checked_git(env.host, "checkout", "-q", "main")
    (env.host / WHOLE_TREE_RATCHETS_CONFIG).write_text("{broken json", encoding="utf-8")
    _commit_all(env.host, "break ratchet config")
    checked_git(env.host, "push", "-q", "origin", "main")
    checked_git(env.host, "checkout", "-q", _EXEC_BRANCH)
    before = env.snapshot()
    assert env.run_amend(_base_fields(scope=["src/app.py", "src/extra.py"])) != 0
    assert env.snapshot() == before
    assert touch_set_violation(load_checkpoint(str(env.checkpoint)).context, ["src/extra.py"]) == ["src/extra.py"]


def test_directory_only_on_the_base_branch_is_skipped_and_a_link_to_a_directory_is_a_file(
    env: ScopeWideningEnv, caplog: pytest.LogCaptureFixture
) -> None:
    checked_git(env.host, "rm", "-q", "-r", "src/dir")
    (env.host / "src" / "link").symlink_to("../scripts")
    _commit_all(env.host, "remove the directory and add a link")
    checked_git(env.host, "push", "-q", "origin", _EXEC_BRANCH)
    assert env.run_amend(_base_fields(scope=["src/app.py", "src/dir", "src/link"])) == 0
    assert "did not take over 'src/dir': directory entry" in caplog.text
    ctx = load_checkpoint(str(env.checkpoint)).context
    assert touch_set_violation(ctx, ["src/link", "src/dir", "src/dir/mod.py"]) == ["src/dir", "src/dir/mod.py"]


@pytest.mark.parametrize("xdg_config_home_is_set", [False, True], ids=["xdg_unset", "xdg_set"])
def test_admission_overlap_switches_and_failure_atomicity(
    env: ScopeWideningEnv,
    capsys: pytest.CaptureFixture[str],
    caplog: pytest.LogCaptureFixture,
    tmp_path: Path,
    xdg_config_home_is_set: bool,
) -> None:
    caplog.set_level(logging.WARNING)
    if xdg_config_home_is_set:
        config_home_without_token = tmp_path / "xdg_config_home"
        config_home_without_token.mkdir()
        env.monkeypatch.setenv("XDG_CONFIG_HOME", str(config_home_without_token))
    else:
        env.monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    other_pr = _publish_other_flow(env, "src/extra.py", "src/stray.py")
    own_pr = {"number": 42, "headRefName": _EXEC_BRANCH, "baseRefName": "main"}
    env.open_prs.extend([own_pr, other_pr])
    ctx = load_checkpoint(str(env.checkpoint)).context
    ctx.allow_overlap = True
    env.checkpoint.write_text(
        json.dumps({"context": ctx.to_dict(), "current_stage": FlowStage.REVIEW.value}), encoding="utf-8"
    )
    before = env.snapshot()
    assert env.run_amend(_base_fields(scope=["src/app.py", "src/extra.py"])) != 0
    err = capsys.readouterr().err
    assert "src/extra.py" in err and "pull request #99" in err
    assert env.snapshot() == before
    assert touch_set_violation(load_checkpoint(str(env.checkpoint)).context, ["src/extra.py"]) == ["src/extra.py"]

    env.open_prs[:] = [own_pr]
    assert env.run_amend(_base_fields(scope=["src/app.py", "src/extra.py"])) == 0
    assert touch_set_violation(load_checkpoint(str(env.checkpoint)).context, ["src/extra.py"]) == []

    env.open_prs.append(other_pr)
    ctx = load_checkpoint(str(env.checkpoint)).context
    ctx.allow_overlap = False
    env.checkpoint.write_text(
        json.dumps({"context": ctx.to_dict(), "current_stage": FlowStage.REVIEW.value}), encoding="utf-8"
    )
    held_scope = ["src/app.py", "src/extra.py", "src/stray.py"]
    assert env.run_amend(_base_fields(scope=held_scope)) != 0
    assert touch_set_violation(load_checkpoint(str(env.checkpoint)).context, ["src/stray.py"]) == ["src/stray.py"]
    token_file = env.home / "maintainer_token_off_default_lookup_path"
    token_file.write_text("test-maintainer-token\n", encoding="utf-8")
    token_file.chmod(0o600)
    caplog.clear()
    with env.monkeypatch.context() as mp:
        mp.setenv("HOLON_MAINTAINER_AUTH", "test-maintainer-token")
        mp.setenv("HOLON_MAINTAINER_AUTH_FILE", str(token_file))
        assert env.run_amend(_base_fields(scope=held_scope), "--allow-overlap") == 0
    overridden = [
        message for record in caplog.records if "admitted by --allow-overlap" in (message := record.getMessage())
    ]
    assert len(overridden) == 1
    assert "src/stray.py" in overridden[0] and "pull request #99" in overridden[0]
    assert touch_set_violation(load_checkpoint(str(env.checkpoint)).context, ["src/stray.py"]) == []


def test_swapping_a_contested_file_for_a_free_one_ignores_the_file_given_up(
    env: ScopeWideningEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    other_pr = _publish_other_flow(env, "src/extra.py")
    assert env.run_amend(_base_fields(scope=["src/app.py", "src/extra.py"])) == 0
    env.open_prs.append(other_pr)
    assert env.run_amend(_base_fields(scope=["src/app.py", "src/stray.py"])) == 0
    ctx = load_checkpoint(str(env.checkpoint)).context
    assert touch_set_violation(ctx, ["src/app.py", "src/stray.py", "src/extra.py"]) == ["src/extra.py"]

    env.open_prs.clear()
    assert env.run_amend(_base_fields(scope=["src/app.py", "src/extra.py"])) == 0
    _record_widening(str(env.host), _PLAN_ID, ["src/extra.py"], "review widening", "run-review")
    env.open_prs.append(other_pr)
    capsys.readouterr()
    assert env.run_amend(_base_fields(scope=["src/app.py", "src/stray.py"])) != 0
    err = capsys.readouterr().err
    assert "src/extra.py" in err and "pull request #99" in err


def test_supersedes_of_the_current_command_exempts_only_the_named_pull_request(env: ScopeWideningEnv) -> None:
    env.open_prs.append(_publish_other_flow(env, "src/extra.py"))
    widened = _base_fields(scope=["src/app.py", "src/extra.py"])
    assert env.run_amend(widened, "--supersedes", "98") != 0
    assert touch_set_violation(load_checkpoint(str(env.checkpoint)).context, ["src/extra.py"]) == ["src/extra.py"]
    assert env.run_amend(widened, "--supersedes", "99") == 0
    assert touch_set_violation(load_checkpoint(str(env.checkpoint)).context, ["src/extra.py"]) == []


def test_failed_host_record_write_leaves_no_trace_and_rerun_succeeds(
    env: ScopeWideningEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    def fail_write(*_a: Any, **_kw: Any) -> None:
        raise OSError("disk full")

    before = env.snapshot()
    with env.monkeypatch.context() as mp:
        mp.setattr("sandbox_executor.flow.stages.recorded_touch_sets._record_origin_widening", fail_write)
        assert env.run_amend(_base_fields(scope=["src/app.py", "src/stray.py"])) != 0
    assert "disk full" in capsys.readouterr().err
    assert env.snapshot() == before
    assert touch_set_violation(load_checkpoint(str(env.checkpoint)).context, ["src/stray.py"]) == ["src/stray.py"]
    assert env.run_amend(_base_fields(scope=["src/app.py", "src/stray.py"])) == 0
    assert touch_set_violation(load_checkpoint(str(env.checkpoint)).context, ["src/stray.py"]) == []


def test_failed_amendment_row_rolls_back_host_widening(
    env: ScopeWideningEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    before = env.snapshot()
    with env.monkeypatch.context() as mp:
        mp.setattr(amend_record, "_append_failure", lambda *_a, **_kw: "push rejected")
        assert env.run_amend(_base_fields(scope=["src/app.py", "src/extra.py"])) != 0
    assert "push rejected" in capsys.readouterr().err
    assert env.snapshot() == before
    assert touch_set_violation(load_checkpoint(str(env.checkpoint)).context, ["src/extra.py"]) == ["src/extra.py"]
    assert env.run_amend(_base_fields(scope=["src/app.py", "src/extra.py"])) == 0
    assert touch_set_violation(load_checkpoint(str(env.checkpoint)).context, ["src/extra.py"]) == []


def test_failed_sub_intent_amendment_row_rolls_back_host_widening(
    env: ScopeWideningEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    _split_into_one_sub_intent(env)
    child_intent = {"slug": "part-1", "branch": _CHILD_PLAN_BRANCH.removesuffix("/_"), "target_branch": _PLAN_BRANCH}
    child = FlowContext(target_worktree=str(env.host), intent_data=child_intent)
    child.intent_branch = child.plan_branch = _CHILD_PLAN_BRANCH
    child.execution_branch = _CHILD_EXEC
    child_checkpoint = Path(get_default_checkpoint_path(str(env.host), child_intent["branch"]))
    child_checkpoint.parent.mkdir(parents=True, exist_ok=True)
    child_checkpoint.write_text(
        json.dumps({"context": child.to_dict(), "current_stage": FlowStage.EXECUTE.value}), encoding="utf-8"
    )
    append_row = amend_record._append_failure

    def refuse_sub_intent_row(context: Any, branch: str, numbered: dict[str, Any]) -> str | None:
        return "push rejected" if context.intent_branch == _CHILD_PLAN_BRANCH else append_row(context, branch, numbered)

    amended = _base_fields(
        scope=["src/app.py", "src/extra.py"], goal=f"Widen a split flow on amendment; {SELF_EXPLAINING_MARKER}."
    )
    saved, host_record = env.checkpoint.read_bytes(), json.loads(env.state_file().read_text(encoding="utf-8"))
    with env.monkeypatch.context() as mp:
        mp.setattr(amend_record, "_append_failure", refuse_sub_intent_row)
        assert env.run_amend(amended) != 0
    err = capsys.readouterr().err
    assert "push rejected" in err and _CHILD_PLAN_BRANCH in err
    assert env.checkpoint.read_bytes() == saved
    restored = json.loads(env.state_file().read_text(encoding="utf-8"))
    assert restored["plans"][_PLAN_ID] == host_record["plans"][_PLAN_ID]
    assert touch_set_violation(load_checkpoint(str(env.checkpoint)).context, ["src/extra.py"]) == ["src/extra.py"]

    assert env.run_amend(amended) == 0
    assert touch_set_violation(load_checkpoint(str(env.checkpoint)).context, ["src/extra.py"]) == []

    def fail_save(*_a: Any, **_kw: Any) -> None:
        raise OSError("disk full")

    with env.monkeypatch.context() as mp:
        mp.setattr("sandbox_executor.cli.commands._flow_amend.save_checkpoint", fail_save)
        assert env.run_amend({**amended, "scope": ["src/app.py"]}) != 0
    kept_again = {**amended, "goal": f"Keep the file of the split flow after all; {SELF_EXPLAINING_MARKER}."}
    with env.monkeypatch.context() as mp:
        mp.setattr(amend_record, "_append_failure", refuse_sub_intent_row)
        assert env.run_amend(kept_again) != 0
    assert touch_set_violation(load_checkpoint(str(env.checkpoint)).context, ["src/extra.py"]) == ["src/extra.py"]
    assert env.run_amend(kept_again) == 0
    assert touch_set_violation(load_checkpoint(str(env.checkpoint)).context, ["src/extra.py"]) == []


def test_removal_exclusion_origin_separation_and_legacy_records(env: ScopeWideningEnv) -> None:
    _record_widening(str(env.host), _PLAN_ID, ["src/dir/mod.py"], "review widening", "run-legacy")
    assert env.run_amend(_base_fields(scope=["src/app.py", "src/extra.py", "src/stray.py", "src/dir/mod.py"])) == 0
    _record_widening(str(env.host), _CHILD_PLAN_ID, ["src/stray.py"], "child widening", "run-child")
    err, _taken = _take_over_child_files(
        load_checkpoint(str(env.checkpoint)).context,
        _PLAN_BRANCH,
        [{"slug": "part-1", "execution_branch": _CHILD_EXEC}],
    )
    assert err is None

    assert env.run_amend(_base_fields(scope=["src/app.py"])) == 0
    ctx = load_checkpoint(str(env.checkpoint)).context
    assert touch_set_violation(ctx, ["src/extra.py"]) == ["src/extra.py"]
    assert touch_set_violation(ctx, ["src/app.py", "src/stray.py", "src/dir/mod.py"]) == []

    assert env.run_amend(_base_fields(scope=["src/app.py", "src/extra.py"])) == 0
    assert touch_set_violation(load_checkpoint(str(env.checkpoint)).context, ["src/extra.py"]) == []

    assert (
        env.run_amend(
            _base_fields(scope=["src/app.py", "src/extra.py"], out_of_scope=["src/excluded.py", "src/extra.py"])
        )
        == 0
    )
    assert touch_set_violation(load_checkpoint(str(env.checkpoint)).context, ["src/extra.py"]) == ["src/extra.py"]

    assert env.run_amend(_base_fields(scope=["src/app.py"], out_of_scope=["src/excluded.py"])) == 0
    assert env.run_amend(_base_fields(scope=["src/app.py", "src/extra.py"], out_of_scope=["src/excluded.py"])) == 0
    assert touch_set_violation(load_checkpoint(str(env.checkpoint)).context, ["src/extra.py"]) == []
    assert (
        env.run_amend(_base_fields(scope=["src/app.py", "src/extra.py"], reserved=["src/reserved.py", "src/extra.py"]))
        == 0
    )
    assert touch_set_violation(load_checkpoint(str(env.checkpoint)).context, ["src/extra.py"]) == ["src/extra.py"]
    assert _plan_key(_PLAN_BRANCH) == _PLAN_ID


def _widen_by_passing_execution(env: ScopeWideningEnv, path: str) -> list[str]:
    ctx = load_checkpoint(str(env.checkpoint)).context
    ctx.checkpoint_path = str(env.checkpoint)
    passing = {"test_pass_rate": 1.0, "touch_set_expansion_requested": True}
    preserved, _widened, _decision = try_preserve_passing_widening(
        ctx, _resolve_effective_touch_set(ctx), [path], passing, execution_branch=_EXEC_BRANCH
    )
    assert preserved
    rows = read_merged_rows_at_ref(str(env.origin), f"refs/heads/{_PLAN_BRANCH}", "plans.jsonl")
    newest = max(rows, key=lambda row: row["ledger_revision"])
    assert newest["ledger_revision"] > 1
    return [entry["path"] if isinstance(entry, dict) else entry for entry in newest["touch_set"]]


def test_removed_file_is_refused_after_an_execution_widening_without_an_accepted_host_record(
    env: ScopeWideningEnv,
) -> None:
    env.state_file().unlink()
    assert env.run_amend(_base_fields(scope=["src/extra.py"])) == 0
    # why: the plan lists src/app.py itself, so the entry this amendment adds for it must not take it out of the row
    assert env.run_amend(_base_fields(scope=["src/extra.py", "src/app.py"])) == 0
    assert _widen_by_passing_execution(env, "src/dir/mod.py") == ["src/app.py", "src/dir/mod.py"]
    ctx = load_checkpoint(str(env.checkpoint)).context
    assert touch_set_violation(ctx, ["src/app.py", "src/extra.py", "src/dir/mod.py"]) == []

    assert env.run_amend(_base_fields(scope=["src/new.py"])) == 0
    ctx = load_checkpoint(str(env.checkpoint)).context
    assert touch_set_violation(ctx, ["src/app.py", "src/extra.py", "src/dir/mod.py"]) == ["src/extra.py"]


def _widen_by_review(env: ScopeWideningEnv, path: str) -> FlowContext:
    ctx = load_checkpoint(str(env.checkpoint)).context
    plan_rows = read_merged_rows_at_ref(str(env.host), f"refs/remotes/origin/{_PLAN_BRANCH}", "plans.jsonl")
    correction_rows = read_merged_rows_at_ref(str(env.host), f"refs/remotes/origin/{_EXEC_BRANCH}", "plans.jsonl")
    correction = widened_plan_row(
        [*plan_rows, *correction_rows],
        _advisory_touch_set(ctx),
        WidenDecision("widen", (path,), ""),
        OutOfTouchSetRequest((path,), ("R1-F1",), ((path, "R1-F1"),), ()),
        "2026-12-28T00:00:00Z",
    )
    assert correction is not None
    assert _append_ledger_row(ctx, _EXEC_BRANCH, "plans.jsonl", correction, "review: widen touch set") is None
    return ctx


def test_removed_file_stays_refused_when_a_review_widening_follows_an_execution_widening(
    env: ScopeWideningEnv,
) -> None:
    _record_widening(str(env.host), _PLAN_ID, ["src/stray.py"], "review widening", "run-review")
    assert env.run_amend(_base_fields(scope=["src/app.py", "src/extra.py", "src/stray.py"])) == 0
    assert _widen_by_passing_execution(env, "src/dir/mod.py") == ["src/app.py", "src/stray.py", "src/dir/mod.py"]
    assert env.run_amend(_base_fields(scope=["src/app.py"])) == 0

    ctx = _widen_by_review(env, "src/late.py")
    admitted = ["src/app.py", "src/stray.py", "src/dir/mod.py", "src/late.py"]
    assert touch_set_violation(ctx, [*admitted, "src/extra.py"]) == ["src/extra.py"]


@pytest.mark.parametrize("has_accepted_record", [True, False], ids=["accepted_record", "no_accepted_record"])
def test_removed_file_that_a_review_widening_row_lists_stays_refused_after_the_next_review_widening(
    env: ScopeWideningEnv, has_accepted_record: bool
) -> None:
    if not has_accepted_record:
        env.state_file().unlink()
    assert env.run_amend(_base_fields(scope=["src/extra.py"])) == 0
    # why: the plan lists src/app.py itself, so withdrawing the entry this amendment adds for it must not drop it
    assert env.run_amend(_base_fields(scope=["src/extra.py", "src/app.py"])) == 0
    _widen_by_review(env, "src/extra.py")
    assert env.run_amend(_base_fields(scope=["src/new.py"])) == 0

    ctx = _widen_by_review(env, "src/late.py")
    assert touch_set_violation(ctx, ["src/app.py", "src/late.py", "src/extra.py"]) == ["src/extra.py"]
    advisory = _advisory_touch_set(ctx)
    assert advisory is not None
    assert [entry.path for entry in advisory.entries] == ["src/app.py", "src/late.py"]

    ctx = _widen_by_review(env, "src/extra.py")
    assert touch_set_violation(ctx, ["src/app.py", "src/late.py", "src/extra.py"]) == []


@pytest.mark.parametrize(
    "later_fields",
    [
        {"scope": ["src/app.py", "src/stray.py"]},
        {"scope": ["src/app.py"]},
        {"scope": ["src/app.py", "src/extra.py"], "out_of_scope": ["src/excluded.py", "src/extra.py"]},
    ],
    ids=["other_scope", "checkpoint_scope", "excluded"],
)
def test_file_of_amendment_that_failed_at_checkpoint_save_is_refused_once_dropped(
    env: ScopeWideningEnv, later_fields: dict[str, Any]
) -> None:
    def fail_save(*_a: Any, **_kw: Any) -> None:
        raise OSError("disk full")

    _record_widening(str(env.host), _PLAN_ID, ["src/dir/mod.py"], "review widening", "run-review")
    saved = env.checkpoint.read_bytes()
    with env.monkeypatch.context() as mp:
        mp.setattr("sandbox_executor.cli.commands._flow_amend.save_checkpoint", fail_save)
        assert env.run_amend(_base_fields(scope=["src/app.py", "src/extra.py", "src/dir/mod.py"])) != 0
    assert env.checkpoint.read_bytes() == saved
    assert touch_set_violation(load_checkpoint(str(env.checkpoint)).context, ["src/extra.py"]) == []

    before = env.snapshot()
    assert env.run_amend(_base_fields(**later_fields), "--dry-run") == 0
    assert env.snapshot() == before

    assert env.run_amend(_base_fields(**later_fields)) == 0
    ctx = load_checkpoint(str(env.checkpoint)).context
    assert touch_set_violation(ctx, ["src/app.py", "src/extra.py", "src/dir/mod.py"]) == ["src/extra.py"]
    rows = read_merged_rows_at_ref(str(env.origin), f"refs/heads/{_INTENT_BRANCH}", "intents.jsonl")
    assert rows[-1]["scope"] == later_fields["scope"]


@pytest.mark.parametrize(
    ("unsaved_fields", "later_fields"),
    [
        ({"scope": ["src/app.py"]}, {"scope": ["src/app.py", "src/extra.py"]}),
        ({"scope": ["src/app.py"]}, {"scope": ["src/app.py", "src/extra.py", "src/stray.py"]}),
        ({"scope": ["src/app.py"]}, {"scope": ["src/app.py", "src/extra.py"], "title": "Scope widening retried"}),
        (
            {"scope": ["src/app.py", "src/extra.py"], "out_of_scope": ["src/excluded.py", "src/extra.py"]},
            {"scope": ["src/app.py", "src/extra.py"]},
        ),
    ],
    ids=["checkpoint_scope", "other_file_added", "other_field", "unsaved_exclusion"],
)
def test_file_of_removal_that_failed_at_checkpoint_save_is_taken_over_again_once_kept(
    env: ScopeWideningEnv,
    capsys: pytest.CaptureFixture[str],
    unsaved_fields: dict[str, Any],
    later_fields: dict[str, Any],
) -> None:
    def fail_save(*_a: Any, **_kw: Any) -> None:
        raise OSError("disk full")

    assert env.run_amend(_base_fields(scope=["src/app.py", "src/extra.py"])) == 0
    saved = env.checkpoint.read_bytes()
    with env.monkeypatch.context() as mp:
        mp.setattr("sandbox_executor.cli.commands._flow_amend.save_checkpoint", fail_save)
        assert env.run_amend(_base_fields(**unsaved_fields)) != 0
    assert env.checkpoint.read_bytes() == saved
    assert touch_set_violation(load_checkpoint(str(env.checkpoint)).context, ["src/extra.py"]) == ["src/extra.py"]

    env.open_prs.append(_publish_other_flow(env, "src/extra.py"))
    before = env.snapshot()
    capsys.readouterr()
    assert env.run_amend(_base_fields(**later_fields)) != 0
    err = capsys.readouterr().err
    assert "src/extra.py" in err and "pull request #99" in err
    env.open_prs.clear()
    assert env.run_amend(_base_fields(**later_fields), "--dry-run") == 0
    assert env.snapshot() == before

    assert env.run_amend(_base_fields(**later_fields)) == 0
    ctx = load_checkpoint(str(env.checkpoint)).context
    assert touch_set_violation(ctx, later_fields["scope"]) == []
    assert touch_set_violation(ctx, ["src/dir/mod.py"]) == ["src/dir/mod.py"]
    rows = read_merged_rows_at_ref(str(env.origin), f"refs/heads/{_INTENT_BRANCH}", "intents.jsonl")
    assert rows[-1]["scope"] == later_fields["scope"]
    widened = [(entry["path"], entry["stage"]) for entry in rows[-1]["scope_widening"]]
    assert sorted(widened) == [(path, "amendment") for path in later_fields["scope"] if path != "src/app.py"]


def test_unsaved_removal_is_detected_on_a_checkpoint_that_names_only_the_execution_branch(
    env: ScopeWideningEnv,
) -> None:
    def fail_save(*_a: Any, **_kw: Any) -> None:
        raise OSError("disk full")

    ctx = load_checkpoint(str(env.checkpoint)).context
    ctx.plan_branch = None
    env.checkpoint.write_text(
        json.dumps({"context": ctx.to_dict(), "current_stage": FlowStage.REVIEW.value}), encoding="utf-8"
    )
    kept = _base_fields(scope=["src/app.py", "src/extra.py"])
    assert env.run_amend(kept) == 0
    assert not load_checkpoint(str(env.checkpoint)).context.plan_branch
    with env.monkeypatch.context() as mp:
        mp.setattr("sandbox_executor.cli.commands._flow_amend.save_checkpoint", fail_save)
        assert env.run_amend(_base_fields(scope=["src/app.py"])) != 0
    assert touch_set_violation(load_checkpoint(str(env.checkpoint)).context, ["src/extra.py"]) == ["src/extra.py"]

    assert env.run_amend(kept) == 0
    ctx = load_checkpoint(str(env.checkpoint)).context
    assert touch_set_violation(ctx, ["src/extra.py", "src/stray.py"]) == ["src/stray.py"]


@pytest.mark.parametrize(
    "kept_fields",
    [
        {"scope": ["src/app.py", "src/extra.py"], "title": "Scope widening retried"},
        {"scope": ["src/app.py", "src/extra.py", "src/stray.py"]},
    ],
    ids=["other_field", "other_file_added"],
)
def test_retry_of_a_repeated_take_over_that_failed_at_checkpoint_save_reuses_its_row(
    env: ScopeWideningEnv, kept_fields: dict[str, Any]
) -> None:
    def fail_save(*_a: Any, **_kw: Any) -> None:
        raise OSError("disk full")

    assert env.run_amend(_base_fields(scope=["src/app.py", "src/extra.py"])) == 0
    with env.monkeypatch.context() as mp:
        mp.setattr("sandbox_executor.cli.commands._flow_amend.save_checkpoint", fail_save)
        assert env.run_amend(_base_fields(scope=["src/app.py"])) != 0
        assert env.run_amend(_base_fields(**kept_fields)) != 0
    recorded = read_merged_rows_at_ref(str(env.origin), f"refs/heads/{_INTENT_BRANCH}", "intents.jsonl")
    assert "src/extra.py" in [entry["path"] for entry in recorded[-1]["scope_widening"]]

    assert env.run_amend(_base_fields(**kept_fields)) == 0
    assert read_merged_rows_at_ref(str(env.origin), f"refs/heads/{_INTENT_BRANCH}", "intents.jsonl") == recorded
    ctx = load_checkpoint(str(env.checkpoint)).context
    assert touch_set_violation(ctx, [*kept_fields["scope"], "src/dir/mod.py"]) == ["src/dir/mod.py"]


def test_amendment_that_only_lifts_an_exclusion_leaves_the_file_refused(env: ScopeWideningEnv) -> None:
    scope = ["src/app.py", "src/extra.py"]
    assert env.run_amend(_base_fields(scope=scope)) == 0
    assert env.run_amend(_base_fields(scope=scope, out_of_scope=["src/excluded.py", "src/extra.py"])) == 0
    assert env.run_amend(_base_fields(scope=scope)) == 0
    assert touch_set_violation(load_checkpoint(str(env.checkpoint)).context, ["src/extra.py"]) == ["src/extra.py"]

    env.open_prs.append(_publish_other_flow(env, "src/extra.py"))
    before = env.snapshot()
    assert env.run_amend(_base_fields(scope=scope)) == 0
    assert env.snapshot() == before
    assert env.run_amend(_base_fields(scope=scope, title="Scope widening renamed")) == 0
    assert touch_set_violation(load_checkpoint(str(env.checkpoint)).context, ["src/extra.py"]) == ["src/extra.py"]
    rows = read_merged_rows_at_ref(str(env.origin), f"refs/heads/{_INTENT_BRANCH}", "intents.jsonl")
    assert rows[-1]["title"] == "Scope widening renamed" and "scope_widening" not in rows[-1]


def test_file_that_origin_made_a_ratchet_after_the_last_local_fetch_is_not_taken_over(
    env: ScopeWideningEnv, capsys: pytest.CaptureFixture[str], caplog: pytest.LogCaptureFixture, tmp_path: Path
) -> None:
    second_clone = tmp_path / "second_clone"
    checked_git(tmp_path, "clone", "-q", str(env.origin), str(second_clone))
    (second_clone / WHOLE_TREE_RATCHETS_CONFIG).write_text(
        json.dumps({"scan_roots": ["src/"], "ratchet_paths": [_RATCHET_GATE, "src/extra.py"]}), encoding="utf-8"
    )
    _commit_all(second_clone, "make a file a ratchet")
    checked_git(second_clone, "push", "-q", "origin", "main")
    amended = _base_fields(scope=["src/app.py", "src/extra.py", "src/stray.py"])

    before = env.snapshot()
    assert env.run_amend(amended, "--dry-run") == 0
    assert env.snapshot() == before
    unreachable = env.origin.rename(tmp_path / "unreachable.git")
    assert env.run_amend(amended) != 0
    assert "'git fetch --prune origin' failed" in capsys.readouterr().err
    unreachable.rename(env.origin)
    assert env.snapshot() == before

    caplog.clear()
    assert env.run_amend(amended) == 0
    assert "did not take over 'src/extra.py': whole-tree ratchet or gate file" in caplog.text
    ctx = load_checkpoint(str(env.checkpoint)).context
    assert touch_set_violation(ctx, ["src/app.py", "src/extra.py", "src/stray.py"]) == ["src/extra.py"]


def test_dry_run_writes_nothing_and_real_run_overrides_checkpoint_dry_run(env: ScopeWideningEnv) -> None:
    ctx = load_checkpoint(str(env.checkpoint)).context
    ctx.dry_run = False
    env.checkpoint.write_text(
        json.dumps({"context": ctx.to_dict(), "current_stage": FlowStage.REVIEW.value}), encoding="utf-8"
    )
    before = env.snapshot()
    assert env.run_amend(_base_fields(scope=["src/app.py", "src/extra.py"]), "--dry-run") == 0
    assert env.snapshot() == before
    assert touch_set_violation(load_checkpoint(str(env.checkpoint)).context, ["src/extra.py"]) == ["src/extra.py"]

    ctx.dry_run = True
    env.checkpoint.write_text(
        json.dumps({"context": ctx.to_dict(), "current_stage": FlowStage.REVIEW.value}), encoding="utf-8"
    )
    rows_before = len(read_merged_rows_at_ref(str(env.origin), f"refs/heads/{_INTENT_BRANCH}", "intents.jsonl"))
    assert env.run_amend(_base_fields(scope=["src/app.py", "src/extra.py"])) == 0
    assert (
        len(read_merged_rows_at_ref(str(env.origin), f"refs/heads/{_INTENT_BRANCH}", "intents.jsonl"))
        == rows_before + 1
    )
    assert touch_set_violation(load_checkpoint(str(env.checkpoint)).context, ["src/extra.py"]) == []


def test_authorised_module_budget_change_is_taken_over_when_listed_in_ratchets(env: ScopeWideningEnv) -> None:
    assert touch_set_violation(load_checkpoint(str(env.checkpoint)).context, [MODULE_BUDGET_CONFIG]) == [
        MODULE_BUDGET_CONFIG
    ]
    assert (
        env.run_amend(
            _base_fields(
                scope=["src/app.py", MODULE_BUDGET_CONFIG, _RATCHET_GATE],
                module_budget_change="maintainer approved",
            )
        )
        == 0
    )
    ctx = load_checkpoint(str(env.checkpoint)).context
    assert touch_set_violation(ctx, [MODULE_BUDGET_CONFIG]) == []
    assert touch_set_violation(ctx, [_RATCHET_GATE]) == [_RATCHET_GATE]


def test_retry_without_module_budget_change_withdraws_the_entry_of_the_unsaved_amendment(env: ScopeWideningEnv) -> None:
    def fail_save(*_a: Any, **_kw: Any) -> None:
        raise OSError("disk full")

    scope = ["src/app.py", "src/extra.py", MODULE_BUDGET_CONFIG]
    with env.monkeypatch.context() as mp:
        mp.setattr("sandbox_executor.cli.commands._flow_amend.save_checkpoint", fail_save)
        assert env.run_amend(_base_fields(scope=scope, module_budget_change="maintainer approved")) != 0
    ctx = load_checkpoint(str(env.checkpoint)).context
    assert touch_set_violation(ctx, scope) == []

    assert env.run_amend(_base_fields(scope=scope)) == 0
    assert touch_set_violation(load_checkpoint(str(env.checkpoint)).context, scope) == [MODULE_BUDGET_CONFIG]
    before = env.snapshot()
    assert env.run_amend(_base_fields(scope=scope)) == 0
    assert env.snapshot() == before
