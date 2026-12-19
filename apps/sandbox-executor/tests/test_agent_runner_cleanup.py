import os
from pathlib import Path

import pytest
from sandbox_executor.agent_runner import _rmtree, cleanup_repo_dir


def test_cleanup_invariant_descendant_of_fixture(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    test_subdir = tmp_path / "test_repo"
    test_subdir.mkdir()
    (test_subdir / "file.txt").write_text("test", encoding="utf-8")

    cleaned_paths = []

    def spy_rmtree(path, *args, **kwargs):
        cleaned_paths.append(os.path.abspath(path))
        return _rmtree(path, *args, **kwargs)

    monkeypatch.setattr("sandbox_executor.agent_runner_cleanup._rmtree", spy_rmtree)
    cleanup_repo_dir(str(test_subdir), raise_on_error=True)
    assert cleaned_paths
    for cleaned in cleaned_paths:
        assert cleaned.startswith(os.path.abspath(tmp_path)), (
            f"Invariant violated: cleanup called on {cleaned} outside {tmp_path}"
        )
