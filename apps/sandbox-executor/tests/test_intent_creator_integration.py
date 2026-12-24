import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest
from sandbox_executor.intent_assumption_rules import default_assumptions_fields

from tests.hermetic_fixtures import (
    remote_path,
    remote_show_file,
    remote_volume_args,
    seeded_remote,
)

pytestmark = pytest.mark.integration_test


def _is_docker_available() -> bool:
    if not shutil.which("docker"):
        return False
    try:
        res = subprocess.run(["docker", "info"], capture_output=True, timeout=5)
        return res.returncode == 0
    except Exception:
        return False


def test_intent_creator_docker_usage_no_file() -> None:
    if not _is_docker_available():
        pytest.skip("Docker daemon is not available in test environment.")

    cmd = ["docker", "run", "--pull=never", "--rm", "-e", "HOLON_ROLE=intent-creator", "holon/orchestrator"]

    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
    except (subprocess.SubprocessError, FileNotFoundError) as e:
        pytest.fail(f"Failed to execute docker run command: {e}")

    assert result.returncode == 1
    assert "Error: /tmp/intent.json does not exist" in result.stdout


def test_intent_creator_docker_execution(tmp_path: Path) -> None:
    if not _is_docker_available():
        pytest.skip("Docker daemon is not available in test environment.")

    # why: a named volume owns its own uid, avoiding host/container uid negotiation on commits
    with seeded_remote() as volume:
        intent_json_path = tmp_path / "intent.json"
        intent_data = {
            **default_assumptions_fields(),
            "slug": "test-intent-integration",
            "description": "Integration test description",
            "goal": "Verify intent creator via docker",
            "target_branch": "main",
        }
        intent_json_path.write_text(json.dumps(intent_data), encoding="utf-8")

        cmd = [
            "docker",
            "run",
            "--pull=never",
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
            result = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
        except subprocess.TimeoutExpired:
            pytest.fail("Docker run command timed out after 60 seconds.")
        except Exception as e:
            pytest.fail(f"Failed to execute docker run command: {e}")

        assert result.returncode == 0, (
            f"Docker run failed with code {result.returncode}.\nStdout:\n{result.stdout}\nStderr:\n{result.stderr}"
        )

        match = re.search(r"Intent branch '(I-\d+-test-intent-integration/_)' created and intent logged", result.stdout)
        assert match, f"Could not find success message in output:\n{result.stdout}"

        intent_branch = match.group(1)

        # why: the volume never surfaces on the host and intents land in pending fragments, so read via container
        fragment_rel = f"holon-knowledge/ledger/pending/intents/{intent_branch.split('/', 1)[0]}.jsonl"
        show_result = remote_show_file(intent_branch, fragment_rel, volume)

        assert show_result.returncode == 0, (
            f"Failed to show intents ledger fragment from branch {intent_branch}. Stderr:\n{show_result.stderr}"
        )

        ledger_lines = show_result.stdout.strip().splitlines()
        found = False
        for line in ledger_lines:
            if not line.strip():
                continue
            try:
                data = json.loads(line)
                if (
                    data.get("slug") == "test-intent-integration"
                    and data.get("goal") == "Verify intent creator via docker"
                ):
                    found = True
                    assert data.get("status") == "proposed"
                    assert data.get("intent_id") == intent_branch.removesuffix("/_")
                    assert data.get("intent_branch") == intent_branch
                    assert data.get("branch") == data.get("intent_id")
                    break
            except json.JSONDecodeError:
                continue

        assert found, f"Could not find intent with slug 'test-intent-integration' in ledger:\n{show_result.stdout}"
