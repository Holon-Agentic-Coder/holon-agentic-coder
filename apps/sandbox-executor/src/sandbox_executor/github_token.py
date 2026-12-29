import logging
import os
import shutil
import subprocess
from collections.abc import Callable, Mapping
from dataclasses import dataclass

from sandbox_executor.github_rate_limit_wait import GitHubRateLimitWait

logger = logging.getLogger(__name__)

CommandRunner = Callable[[list[str]], subprocess.CompletedProcess[str]]
_GH_TIMEOUT = 10.0
GH_ERRORS = (OSError, ValueError, subprocess.SubprocessError)


# why: a standard-library leaf, so the token lookup and the flow share one gh runner without an import cycle
@dataclass(frozen=True)
class GhCli:
    timeout: float

    def __call__(
        self, argv: list[str], repo_dir: str | None = None, proxy_env: Mapping[str, str] | None = None
    ) -> subprocess.CompletedProcess[str]:
        return GitHubRateLimitWait(subprocess.run)(
            argv,
            cwd=repo_dir,
            capture_output=True,
            text=True,
            check=False,
            timeout=self.timeout,
            env={**os.environ, **(proxy_env or {}), "DOCKER_CLI_HINTS": "false"},
        )

    def stdout(
        self, argv: list[str], repo_dir: str | None = None, proxy_env: Mapping[str, str] | None = None
    ) -> str | None:
        try:
            result = self(argv, repo_dir, proxy_env)
        except GH_ERRORS:
            return None
        return result.stdout if result.returncode == 0 else None


_run_gh: CommandRunner = GhCli(_GH_TIMEOUT)


def resolve_github_token(
    environ: Mapping[str, str] | None = None, run: CommandRunner | None = None
) -> tuple[str | None, str]:
    env = os.environ if environ is None else environ
    for name in ("GITHUB_TOKEN", "GH_TOKEN"):
        if env.get(name):
            return env[name], name
    if run is None:
        if not shutil.which("gh"):
            return None, "none"
        run = _run_gh
    try:
        res = run(["gh", "auth", "token"])
    except (OSError, subprocess.SubprocessError) as e:
        logger.debug("Failed to retrieve token via gh CLI: %s", e)
        return None, "none"
    token = (res.stdout or "").strip() if res.returncode == 0 and isinstance(res.stdout, str) else ""
    return (token, "gh") if token else (None, "none")
