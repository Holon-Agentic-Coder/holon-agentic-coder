import os
import shutil
from pathlib import Path

import pytest


# why: the executor's mounted-workspace `--global` writes would otherwise land in the worker-wide file every later test reads
def isolate_git_global_config(monkeypatch: pytest.MonkeyPatch, directory: Path) -> Path:
    worker_config = Path(os.environ["GIT_CONFIG_GLOBAL"])
    directory.mkdir(parents=True, exist_ok=True)
    test_config = directory / "gitconfig"
    shutil.copyfile(worker_config, test_config)
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(test_config))
    return test_config
