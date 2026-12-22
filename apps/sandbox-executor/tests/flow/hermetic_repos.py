from __future__ import annotations

from pathlib import Path

from tests.shallow_wrapper_helpers import checked_git


def build_hermetic_repos(root_dir: Path) -> None:
    src_dir = root_dir / "src_repo"
    src_dir.mkdir()
    checked_git(src_dir, "init")
    checked_git(src_dir, "config", "user.name", "Hermetic Test")
    checked_git(src_dir, "config", "user.email", "test@hermetic.local")
    checked_git(src_dir, "checkout", "-B", "main")
    (src_dir / "README.md").write_text("# Hermetic Repository\n", encoding="utf-8")
    checked_git(src_dir, "add", "README.md")
    checked_git(src_dir, "commit", "-m", "Initial commit on main")
    checked_git(root_dir, "clone", "--bare", str(src_dir), str(root_dir / "bare.git"))
