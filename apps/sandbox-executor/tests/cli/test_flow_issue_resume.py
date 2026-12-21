from __future__ import annotations

import argparse
import json
import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from sandbox_executor import cli, flow_authorisation
from sandbox_executor.cli import build_parser
from sandbox_executor.cli.commands import _flow_context, _flow_worktree, flow
from sandbox_executor.flow import FlowContext, FlowStage, StageResult, StageStatus
from sandbox_executor.flow.checkpoint import FlowCheckpoint, save_checkpoint
from sandbox_executor.flow.stages.intent import IntentStage
from sandbox_executor.intent_refresh import SELF_EXPLAINING_SENTENCE, goal_states_self_explaining_code
from sandbox_executor.ref_names import MAX_SLUG_LENGTH, root_intent_slug

TARGET_ORIGIN = "git@github.com:Owner/target.git"
ISSUE_BODY = "## Acceptance\n- [ ] first box\n- [ ] second box"
NORMAL_TITLE = "Fix issue-only worktree resume"
LONG_TITLE = "Ensure issue only launches redirect into a dedicated slugged worktree instead of main"
PUNCTUATION_TITLE = "!!! --- ???"


def _seeded_goal(title: str) -> str:
    return f"{title} {SELF_EXPLAINING_SENTENCE}"


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True)


def _init_repo_with_origin(tmp_path: Path, branch: str = "main") -> Path:
    repo = tmp_path / "main"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", "-b", branch, str(repo)], check=True)
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test User")
    _git(repo, "remote", "add", "origin", TARGET_ORIGIN)
    (repo / "README.md").write_text("hello\n", encoding="utf-8")
    _git(repo, "add", "README.md")
    _git(repo, "commit", "-q", "-m", "initial")
    return repo


def _init_repo_with_bare_origin(tmp_path: Path) -> Path:
    bare = tmp_path / "origin.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(bare)], check=True)
    work = tmp_path / "main"
    work.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main", str(work)], check=True)
    _git(work, "config", "user.email", "test@example.com")
    _git(work, "config", "user.name", "Test User")
    _git(work, "remote", "add", "origin", str(bare))
    (work / "README.md").write_text("hello\n", encoding="utf-8")
    _git(work, "add", "README.md")
    _git(work, "commit", "-q", "-m", "initial")
    _git(work, "push", "-q", "-u", "origin", "main")
    return work


def _stub_issue_launch(monkeypatch: pytest.MonkeyPatch, issue_number: int, title: str) -> None:
    resolved = SimpleNamespace(value="antigravity-agent")
    monkeypatch.setattr(cli, "resolve_runner_and_model", lambda *_args: (resolved, resolved))
    monkeypatch.setattr(
        _flow_context,
        "load_open_issue",
        lambda _issues, _num: ({"number": issue_number, "title": title, "body": ISSUE_BODY}, None),
    )
    monkeypatch.setattr(_flow_context, "load_open_blockers", lambda _issues, _num: [])
    monkeypatch.setattr(_flow_context, "overlap_refusal", lambda *_args, **_kwargs: None)


def _flow_args(target_worktree: str, *extra: str) -> argparse.Namespace:
    return build_parser().parse_args(["flow", "--target-worktree", target_worktree, *extra])


@pytest.mark.parametrize(
    ("issue_number", "title"),
    [
        (42, NORMAL_TITLE),
        (42, LONG_TITLE),
        (42, PUNCTUATION_TITLE),
    ],
)
def test_issue_only_launch_seeds_slug_matching_stage1_resolve_branch(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    issue_number: int,
    title: str,
) -> None:
    _stub_issue_launch(monkeypatch, issue_number, title)
    repo = _init_repo_with_origin(tmp_path)
    context, intent_data, *_ = _flow_context._resolve_checkpoint_and_intent(
        _flow_args(str(repo), "--issue", f"#{issue_number}")
    )
    assert context is None
    seeded_goal = _seeded_goal(title)
    assert intent_data["goal"] == seeded_goal
    assert goal_states_self_explaining_code(intent_data["goal"])
    expected_slug = root_intent_slug({"goal": seeded_goal}, seeded_goal)
    assert intent_data["slug"] == expected_slug
    assert len(intent_data["slug"]) <= MAX_SLUG_LENGTH

    stage_context = FlowContext(
        target_worktree=str(repo),
        intent_data=dict(intent_data),
        agent="antigravity-agent",
        model="gemini-3.8-flash-medium",
    )
    stage = IntentStage(stage_context, "2026-12-20T00:00:00Z", dict(intent_data))
    assert stage.resolve_branch() is None
    assert stage.slug == intent_data["slug"]


def test_issue_only_launch_redirects_default_branch_target_to_flow_slug_worktree(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _stub_issue_launch(monkeypatch, 42, NORMAL_TITLE)
    repo = _init_repo_with_bare_origin(tmp_path)
    monkeypatch.setattr(_flow_context, "_origin_slug", lambda _target: "Owner/target")
    args = _flow_args(str(repo), "--issue", "#42")
    _, intent_data, *_ = _flow_context._resolve_checkpoint_and_intent(args)
    expected_slug = root_intent_slug({"goal": _seeded_goal(NORMAL_TITLE)}, _seeded_goal(NORMAL_TITLE))
    assert intent_data["slug"] == expected_slug

    _flow_worktree.redirect_default_branch_target(args, None, intent_data)
    redirected = Path(args.target_worktree)
    assert redirected.name == f"flow-{expected_slug}"
    assert redirected.name != "flow-main"
    assert redirected.is_dir()


def test_flow_run_resumes_issue_only_checkpoint_without_intent_file(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = _init_repo_with_origin(tmp_path, branch="flow-fix-resume")
    stored_intent = {
        "work_item": 42,
        "goal": NORMAL_TITLE,
        "acceptance_criteria": ["first box", "second box"],
        "slug": "fix-issue-only-worktree-resume",
        "branch": "I-1797776914-fix-issue-only-worktree-resume",
    }
    saved_context = FlowContext(
        target_worktree=str(repo),
        intent_data=dict(stored_intent),
        agent="antigravity-agent",
        model="gemini-3.8-flash-medium",
        stage_results={
            FlowStage.INTENT.value: StageResult(
                stage=FlowStage.INTENT,
                status=StageStatus.SUCCESS,
                start_time="2026-12-20T00:00:00Z",
                end_time="2026-12-20T00:01:00Z",
            )
        },
    )
    cp_path = tmp_path / "checkpoint-fix-issue-only-worktree-resume.json"
    save_checkpoint(saved_context, str(cp_path))

    captured: list[dict[str, Any]] = []

    def fake_pipeline(*, context: FlowContext, from_stage: str | None, checkpoint_path: str | None) -> dict[str, Any]:
        captured.append(
            {
                "context": context,
                "from_stage": from_stage,
                "checkpoint_path": checkpoint_path,
            }
        )
        return {"status": "ok"}

    monkeypatch.setattr(cli, "run_flow_pipeline", fake_pipeline)
    monkeypatch.setattr(flow_authorisation, "authorise_flow_run", lambda _args: True)
    monkeypatch.setattr("sandbox_executor.cli.commands.flow.refresh_stale_runner_image", lambda *_args: None)
    monkeypatch.setattr(
        "sandbox_executor.cli.commands.flow.apply_terminal_gate",
        lambda _ctx, exit_code, _res: exit_code,
    )

    lease_dir = tmp_path / "leases"
    args = build_parser().parse_args(
        [
            "flow",
            "--checkpoint",
            str(cp_path),
            "--from-stage",
            "review",
            "--skip-preflight",
            "--lease-dir",
            str(lease_dir),
        ]
    )
    with pytest.raises(SystemExit) as exited:
        flow.run(args)

    assert exited.value.code == 0
    assert len(captured) == 1
    assert captured[0]["from_stage"] == "review"
    assert captured[0]["checkpoint_path"] == str(cp_path)
    assert captured[0]["context"].intent_data == stored_intent


def _write_raw_checkpoint(
    tmp_path: Path,
    repo: Path,
    *,
    intent_slug: Any,
    intent_data: dict[str, Any],
) -> Path:
    ctx = FlowContext(
        target_worktree=str(repo),
        intent_data=intent_data,
        agent="antigravity-agent",
        model="gemini-3.8-flash-medium",
    )
    checkpoint = FlowCheckpoint(
        intent_slug=intent_slug if isinstance(intent_slug, str) else "",
        current_stage=FlowStage.REVIEW,
        completed_stages=[FlowStage.INTENT.value, FlowStage.PLAN.value, FlowStage.EXECUTE.value],
        context=ctx,
    )
    payload = checkpoint.to_dict()
    payload["intent_slug"] = intent_slug
    cp_path = tmp_path / "prefix-checkpoint.json"
    cp_path.write_text(json.dumps(payload), encoding="utf-8")
    return cp_path


def test_prefix_checkpoint_restores_missing_slug_from_checkpoint_intent_slug(
    tmp_path: Path,
) -> None:
    repo = _init_repo_with_origin(tmp_path, branch="flow-real-slug")
    cp_path = _write_raw_checkpoint(
        tmp_path,
        repo,
        intent_slug="real-slug",
        intent_data={"work_item": 42, "goal": NORMAL_TITLE},
    )
    args = build_parser().parse_args(["flow", "--checkpoint", str(cp_path), "--from-stage", "review"])
    context, intent_data, *_ = _flow_context._resolve_checkpoint_and_intent(args)
    assert intent_data == {}
    assert context.intent_data["slug"] == "real-slug"


@pytest.mark.parametrize("placeholder_slug", ["unknown", "default", "", "   ", None])
def test_prefix_checkpoint_ignores_placeholder_intent_slug_and_recovers_from_branch(
    tmp_path: Path,
    placeholder_slug: Any,
) -> None:
    repo = _init_repo_with_origin(tmp_path, branch="flow-recovered")
    cp_path = _write_raw_checkpoint(
        tmp_path,
        repo,
        intent_slug=placeholder_slug,
        intent_data={
            "work_item": 42,
            "goal": NORMAL_TITLE,
            "branch": "I-1700000000-recovered",
        },
    )
    args = build_parser().parse_args(["flow", "--checkpoint", str(cp_path), "--from-stage", "review"])
    context, intent_data, *_ = _flow_context._resolve_checkpoint_and_intent(args)
    assert intent_data == {}
    assert context.intent_data["slug"] == "recovered"


def test_prefix_checkpoint_without_branch_or_real_slug_leaves_slug_unset(
    tmp_path: Path,
) -> None:
    repo = _init_repo_with_origin(tmp_path, branch="flow-unset")
    cp_path = _write_raw_checkpoint(
        tmp_path,
        repo,
        intent_slug="unknown",
        intent_data={"work_item": 42, "goal": NORMAL_TITLE},
    )
    args = build_parser().parse_args(["flow", "--checkpoint", str(cp_path), "--from-stage", "review"])
    context, *_ = _flow_context._resolve_checkpoint_and_intent(args)
    assert "slug" not in context.intent_data


def test_checkpoint_with_existing_slug_preserves_it_unchanged(
    tmp_path: Path,
) -> None:
    repo = _init_repo_with_origin(tmp_path, branch="flow-existing")
    cp_path = _write_raw_checkpoint(
        tmp_path,
        repo,
        intent_slug="different-slug",
        intent_data={
            "work_item": 42,
            "goal": NORMAL_TITLE,
            "slug": "existing-slug",
            "branch": "I-1700000000-branch-slug",
        },
    )
    args = build_parser().parse_args(["flow", "--checkpoint", str(cp_path), "--from-stage", "review"])
    context, *_ = _flow_context._resolve_checkpoint_and_intent(args)
    assert context.intent_data["slug"] == "existing-slug"
