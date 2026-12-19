from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from sandbox_executor.agent_runner import INTENT_CREATOR_ROLE
from sandbox_executor.flow import StageStatus, run_intent_stage
from sandbox_executor.launcher.role_dispatch import INTENT_CREATOR_IMAGE, resolve_role_image
from sandbox_executor.preflight_cooldown import model_marker_path

from tests.flow.helpers import FakeRoleAgents, _dispatch_context


class _FailingIntentCreator(FakeRoleAgents):
    def _intent(self, work: Path, _args: list[str], kwargs: dict[str, Any]) -> int:
        return 1


def test_the_intent_creator_is_dispatched_without_a_model(flow_repos, tmp_path):
    host, origin = flow_repos
    agents = FakeRoleAgents(tmp_path, origin)
    ctx = _dispatch_context(host, agents)

    result = run_intent_stage(ctx)

    assert result.status == StageStatus.SUCCESS, result.error
    [intent_call] = [call for call in agents.calls if call["role"] == INTENT_CREATOR_ROLE]
    assert intent_call["args"] == []
    assert (ctx.agent, ctx.model) == ("claude-agent", "claude-opus-5-5")
    assert "model_step_downs" not in (result.payload or {})


def test_an_intent_creator_failure_is_not_a_quota_step_down(flow_repos, tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    host, origin = flow_repos
    ctx = _dispatch_context(host, _FailingIntentCreator(tmp_path, origin))

    result = run_intent_stage(ctx)

    assert result.status == StageStatus.FAILED
    assert "intent-creator agent exited with code 1" in (result.error or "")
    assert ctx.model == "claude-opus-5-5"
    cooldown_dir = Path(model_marker_path("claude-agent", "claude-opus-5-5")).parent
    assert cooldown_dir.is_relative_to(tmp_path)
    assert not cooldown_dir.exists() or not any(cooldown_dir.iterdir())


@pytest.mark.parametrize("agent_id", ["claude-agent", "pi-agent", "antigravity-agent"])
def test_the_intent_creator_role_never_resolves_a_runner_image(agent_id):
    assert resolve_role_image(INTENT_CREATOR_ROLE, agent_id) == INTENT_CREATOR_IMAGE
