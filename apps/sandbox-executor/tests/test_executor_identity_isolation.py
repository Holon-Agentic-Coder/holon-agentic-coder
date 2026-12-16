import os
import subprocess
import sys
from pathlib import Path

from sandbox_executor.entrypoint import executor
from sandbox_executor.entrypoint.executor import seams

from tests.executor_fixtures import _workspace_is_mounted  # noqa: F401
from tests.test_executor_characterisation import _dirty_turn, _Run

TESTS_DIR = Path(__file__).parent
REPO_ROOT = TESTS_DIR.parents[2]
# why: the child takes about 22 s unloaded; over ten times that survives host load while a hung child still fails
NESTED_CHILD_CEILING_SECONDS = 600

# why: this is the worksteal schedule that put the executor identity on a worker and failed a merged-head CI run
LEAKING_THEN_SALVAGE_ORDER = (
    "test_executor_characterisation.py",
    "test_executor_run_salvage.py",
    "flow/test_review_resume_salvage.py::test_review_flow_start_salvages_in_scope_edits_and_merges_the_moved_target",
)


def _worker_config_bytes(worker_config: str) -> bytes:
    return Path(worker_config).read_bytes()


def _child_env() -> dict[str, str]:
    env = {name: value for name, value in os.environ.items() if not name.startswith("PYTEST_XDIST_")}
    env.pop("PYTEST_CURRENT_TEST", None)
    return env


def _global_git_user_name(cwd: Path) -> str:
    result = subprocess.run(
        ["git", "config", "--global", "--get", "user.name"], cwd=cwd, capture_output=True, text=True, check=True
    )
    return result.stdout.strip()


def test_a_mounted_identity_write_leaves_the_worker_git_config_unchanged(
    hermetic_git_config: str, tmp_path: Path
) -> None:
    worker_bytes_before = _worker_config_bytes(hermetic_git_config)
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)

    executor._configure_executor_identity(str(tmp_path))

    assert _global_git_user_name(tmp_path) == seams.EXECUTOR_GIT_NAME
    assert _worker_config_bytes(hermetic_git_config) == worker_bytes_before


def test_a_full_executor_run_leaves_the_worker_git_config_unchanged(hermetic_git_config: str, tmp_path: Path) -> None:
    worker_bytes_before = _worker_config_bytes(hermetic_git_config)

    code, _out, _err = _Run(tmp_path).main(_dirty_turn)

    assert code in (0, None)
    assert _worker_config_bytes(hermetic_git_config) == worker_bytes_before


def test_the_failing_worker_order_passes_in_one_process() -> None:
    command = [sys.executable, "-m", "pytest", "-p", "no:xdist", "-p", "no:randomly", "-p", "no:cacheprovider", "-q"]
    command += [str(TESTS_DIR / node) for node in LEAKING_THEN_SALVAGE_ORDER]
    result = subprocess.run(
        command,
        cwd=REPO_ROOT,
        env=_child_env(),
        capture_output=True,
        text=True,
        timeout=NESTED_CHILD_CEILING_SECONDS,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
