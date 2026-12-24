from __future__ import annotations

import argparse
import subprocess
from pathlib import Path

import pytest
from sandbox_executor.cli import build_parser
from sandbox_executor.cli.commands._flow_context import _build_flow_context, _update_flow_context
from sandbox_executor.exit_errors import CliRefusal
from sandbox_executor.flow import FlowContext
from sandbox_executor.flow.constants import CURRENT_CONTEXT_SCHEMA_VERSION
from sandbox_executor.flow.github.pr_links import IssueReference
from sandbox_executor.launcher import coherence
from sandbox_executor.launcher.coherence import FlowProxyChoice

NO_PROXY = FlowProxyChoice(spawn_sidecar=False, attach_running_proxy=False)
HAC_ORIGIN = "git@github.com:Holon-Agentic-Coder/holon-agentic-coder.git"


def _repo(tmp_path: Path, origin: str | None) -> str:
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    if origin is not None:
        subprocess.run(["git", "-C", str(tmp_path), "remote", "add", "origin", origin], check=True)
    return str(tmp_path)


def _args(target_worktree: str, issue: str | None) -> argparse.Namespace:
    argv = ["flow", "--target-worktree", target_worktree]
    return build_parser().parse_args([*argv, *(["--issue", issue] if issue else [])])


def _fresh_context(monkeypatch: pytest.MonkeyPatch, target_worktree: str, issue: str | None) -> FlowContext:
    monkeypatch.setattr(coherence, "resolve_flow_proxy_choice", lambda *_args, **_kwargs: NO_PROXY)
    return _build_flow_context(_args(target_worktree, issue), None, {"slug": "s"}, "agent", "model")


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("#7", IssueReference(None, None, 7)),
        ("widgets#7", IssueReference(None, "widgets", 7)),
        ("octo/widgets#7", IssueReference("octo", "widgets", 7)),
    ],
)
def test_issue_option_parses_the_three_forms(value, expected):
    assert build_parser().parse_args(["flow", "intent.json", "--issue", value]).issue == expected


@pytest.mark.parametrize("value", ["7", "#0", "a/b/c#1", "https://github.com/octo/widgets/issues/7"])
def test_malformed_issue_is_rejected_at_parse_time(value, capsys):
    with pytest.raises(SystemExit) as exited:
        build_parser().parse_args(["flow", "intent.json", "--issue", value])
    assert exited.value.code == 2
    assert "<repo>#<number>, <owner>/<repo>#<number> or #<number>" in capsys.readouterr().err


def test_issue_defaults_to_none():
    assert build_parser().parse_args(["flow", "intent.json"]).issue is None


def test_full_form_needs_no_origin(tmp_path, monkeypatch):
    context = _fresh_context(monkeypatch, _repo(tmp_path, None), "octo/widgets#7")
    assert context.closing_issue == "octo/widgets#7"


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("#7", "Holon-Agentic-Coder/holon-agentic-coder#7"),
        ("holon-coherence#7", "Holon-Agentic-Coder/holon-coherence#7"),
    ],
)
def test_short_forms_take_the_owner_from_origin(tmp_path, monkeypatch, value, expected):
    assert _fresh_context(monkeypatch, _repo(tmp_path, HAC_ORIGIN), value).closing_issue == expected


@pytest.mark.parametrize("origin", [None, "https://gitlab.com/octo/widgets.git"])
def test_short_form_without_github_origin_is_refused_naming_the_fix(tmp_path, monkeypatch, origin):
    with pytest.raises(CliRefusal) as refused:
        _fresh_context(monkeypatch, _repo(tmp_path, origin), "#7")
    assert "add a github.com 'origin' remote" in refused.value.message
    assert "--issue <owner>/<repo>#<number>" in refused.value.message


def test_fresh_context_without_issue_has_none(tmp_path, monkeypatch):
    assert _fresh_context(monkeypatch, _repo(tmp_path, None), None).closing_issue is None


def test_resume_keeps_the_checkpointed_issue_unless_the_flag_is_repeated(tmp_path):
    target = _repo(tmp_path, HAC_ORIGIN)
    context = FlowContext(token_reduce=False, target_worktree=target, closing_issue="octo/widgets#7")
    _update_flow_context(context, _args(target, None), "agent", "model", NO_PROXY)
    assert context.closing_issue == "octo/widgets#7"
    _update_flow_context(context, _args(target, "#9"), "agent", "model", NO_PROXY)
    assert context.closing_issue == "Holon-Agentic-Coder/holon-agentic-coder#9"


def test_resume_with_a_namespace_lacking_issue_keeps_it():
    context = FlowContext(token_reduce=False, closing_issue="octo/widgets#7")
    namespace = argparse.Namespace(max_review_iterations=None, ensemble_size=None, mitm_web=False, token_reduce=False)
    _update_flow_context(context, namespace, "agent", "model", NO_PROXY)
    assert context.closing_issue == "octo/widgets#7"


def test_checkpoint_round_trip_keeps_the_closing_issue():
    context = FlowContext(token_reduce=False, closing_issue="octo/widgets#7")
    assert FlowContext.from_dict(context.to_dict()).closing_issue == "octo/widgets#7"


@pytest.mark.parametrize("stored", [None, "", 7])
def test_old_or_malformed_checkpoint_loads_without_a_closing_issue(stored):
    data = FlowContext(token_reduce=False).to_dict()
    if stored is None:
        del data["closing_issue"]
    else:
        data["closing_issue"] = stored
    loaded = FlowContext.from_dict(data)
    assert loaded.closing_issue is None
    assert loaded.schema_version == CURRENT_CONTEXT_SCHEMA_VERSION
