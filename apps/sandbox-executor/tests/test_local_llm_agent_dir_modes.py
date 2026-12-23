import os
import stat
from pathlib import Path

from sandbox_executor import local_llm_container


def _host_config() -> dict:
    model = {"id": "m", "contextWindow": 32768}
    return {"providers": {"vmlx": {"baseUrl": "http://localhost:8081/v1", "models": [model]}}}


def _prepare_with_strict_umask(dest: Path) -> None:
    old_umask = os.umask(0o077)
    try:
        local_llm_container.prepare_agent_dir(str(dest), host_config=_host_config())
    finally:
        os.umask(old_umask)


def test_prepare_agent_dir_keeps_the_directory_writable_for_the_container_user(tmp_path: Path) -> None:
    dest = tmp_path / "agent"
    _prepare_with_strict_umask(dest)
    assert stat.S_IMODE(dest.stat().st_mode) == 0o777


def test_generated_config_files_are_world_readable_but_not_world_writable(tmp_path: Path) -> None:
    dest = tmp_path / "agent"
    _prepare_with_strict_umask(dest)
    for name in ("models.json", "settings.json"):
        mode = stat.S_IMODE((dest / name).stat().st_mode)
        assert mode == 0o644
        assert not mode & stat.S_IWOTH


def test_an_existing_narrow_directory_is_widened_to_the_documented_mode(tmp_path: Path) -> None:
    dest = tmp_path / "agent"
    os.mkdir(dest)
    os.chmod(dest, 0o700)
    _prepare_with_strict_umask(dest)
    assert stat.S_IMODE(dest.stat().st_mode) == 0o777
