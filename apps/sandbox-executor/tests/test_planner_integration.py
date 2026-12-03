import json
import re
import shutil
import subprocess
import time
from pathlib import Path

import pytest
from sandbox_executor.intent_assumption_rules import default_assumptions_fields

from tests.hermetic_fixtures import (
    create_seeded_remote,
    remote_path,
    remote_volume_args,
    remove_remote_volume,
)

_AGENT_IMAGES = {
    "pi-agent": "holon/agent-pi",
    "claude-agent": "holon/agent-claude",
    "opencode-agent": "holon/agent-opencode",
    "codex-agent": "holon/agent-codex",
    "antigravity-agent": "holon/agent-antigravity",
}


def _is_docker_available() -> bool:
    if not shutil.which("docker"):
        return False
    try:
        res = subprocess.run(["docker", "info"], capture_output=True, timeout=5)
        return res.returncode == 0
    except Exception:
        return False


def _assert_agent_fails_fast(volume: str, intent_branch: str, agent: str) -> None:
    time.sleep(1)
    image_name = _AGENT_IMAGES.get(agent, "holon/orchestrator")
    cmd = [
        "docker",
        "run",
        "--rm",
        "--network",
        "none",
        "-e",
        "HOLON_ROLE=planner",
        "-e",
        f"HOLON_TARGET_WORKTREE={remote_path(volume)}",
        *remote_volume_args(volume),
        image_name,
        intent_branch,
        agent,
        "gemini-3.5-flash",
    ]
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
    except subprocess.TimeoutExpired:
        pytest.fail(f"Docker run command for {agent} timed out after 60 seconds.")
    except Exception as e:
        pytest.fail(f"Failed to execute docker run command for {agent}: {e}")

    assert result.returncode != 0, (
        f"Docker run for {agent} should have failed but returned 0.\nStdout:\n{result.stdout}\nStderr:\n{result.stderr}"
    )
    combined_output = result.stdout + "\n" + result.stderr
    has_error = (
        "Error: agent command failed" in combined_output
        or "Error: Exception running agent" in combined_output
        or "Error: Missing required API credentials" in combined_output
        or "Error: Missing required credentials" in combined_output
        or "Error: Missing required environment variable" in combined_output
    )
    assert has_error, (
        f"Combined output did not contain expected fail-fast error message for {agent}.\n"
        f"Stdout:\n{result.stdout}\nStderr:\n{result.stderr}"
    )
    assert "successfully created and committed" not in result.stdout


@pytest.mark.integration_test
def test_planner_docker_usage() -> None:
    if not _is_docker_available():
        pytest.skip("Docker daemon is not available in test environment.")

    cmd = ["docker", "run", "--rm", "-e", "HOLON_ROLE=planner", "holon/orchestrator"]

    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
    except (subprocess.SubprocessError, FileNotFoundError) as e:
        pytest.fail(f"Failed to execute docker run command: {e}")

    assert result.returncode == 1
    assert "Usage: planner.py" in result.stdout


@pytest.mark.integration_test
def test_planner_docker_execution_all_agents_fail_fast(tmp_path: Path) -> None:
    if not _is_docker_available():
        pytest.skip("Docker daemon is not available in test environment.")

    # why: a named volume owns its own uid, so the container can commit into the fixture without host/container uid negotiation.
    volume = create_seeded_remote()
    try:
        intent_json_path = tmp_path / "intent.json"
        intent_data = {
            **default_assumptions_fields(),
            "slug": "test-planner-integration",
            "description": "Integration test description for planner",
            "goal": "Verify planner fail-fast via docker",
            "target_branch": "main",
        }
        intent_json_path.write_text(json.dumps(intent_data), encoding="utf-8")

        creator_cmd = [
            "docker",
            "run",
            "--rm",
            "--network",
            "none",
            "-e",
            "HOLON_ROLE=intent-creator",
            "-e",
            f"HOLON_TARGET_WORKTREE={remote_path(volume)}",
            *remote_volume_args(volume),
            "-v",
            f"{intent_json_path}:/tmp/intent.json",
            "holon/orchestrator",
        ]

        try:
            creator_result = subprocess.run(creator_cmd, capture_output=True, text=True, timeout=60)
        except Exception as e:
            pytest.fail(f"Failed to execute intent-creator: {e}")

        assert creator_result.returncode == 0, f"Failed to create intent branch: {creator_result.stderr}"

        match = re.search(
            r"Intent branch '(I-\d+-test-planner-integration/_)' created and intent logged",
            creator_result.stdout,
        )
        assert match, f"Could not find success message in output:\n{creator_result.stdout}"
        intent_branch = match.group(1)

        for agent in _AGENT_IMAGES:
            _assert_agent_fails_fast(volume, intent_branch, agent)
    finally:
        remove_remote_volume(volume)
