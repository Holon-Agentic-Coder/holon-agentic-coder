from __future__ import annotations

import subprocess
import sys

from sandbox_executor.git_object_retry import run_completed_with_object_retry
from sandbox_executor.git_retry_state import subprocess_probe
from sandbox_executor.redaction import redact_agent_secrets, redact_command


# why: git's own error messages can carry the GitHub token when a remote URL embeds it
def run_cmd(
    args: list[str], cwd: str | None = None, env: dict[str, str] | None = None, check: bool = True
) -> subprocess.CompletedProcess[str]:
    print(f"Running: {redact_command(args)}")
    result = run_completed_with_object_retry(
        args, lambda: subprocess.run(args, cwd=cwd, env=env, capture_output=True, text=True), subprocess_probe(cwd, env)
    )
    if result.returncode != 0 and check:
        print(f"Command failed with code {result.returncode}")
        print(f"Stdout:\n{redact_agent_secrets(result.stdout)}")
        print(f"Stderr:\n{redact_agent_secrets(result.stderr)}")
        sys.exit(result.returncode)
    return result
