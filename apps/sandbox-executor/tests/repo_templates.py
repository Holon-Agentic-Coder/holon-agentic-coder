import contextlib
import fcntl
import os
import pickle
import shutil
import stat
import subprocess
from collections.abc import Callable, Iterable, Iterator
from pathlib import Path
from typing import Any

import pytest


def set_user_write(root: Path, enabled: bool) -> None:
    for dirpath, _dirnames, filenames in os.walk(root):
        for path in [dirpath, *(os.path.join(dirpath, name) for name in filenames)]:
            if os.path.islink(path):
                continue
            mode = os.stat(path).st_mode
            os.chmod(path, mode | stat.S_IWUSR if enabled else mode & ~(stat.S_IWUSR | stat.S_IWGRP | stat.S_IWOTH))


def remove_sample_hooks(root: Path) -> None:
    for sample in root.glob("**/hooks/*.sample"):
        sample.unlink()


def pack_objects(root: Path) -> None:
    for git_dir in list(_git_dirs(root)):
        command = ["git", "--git-dir", str(git_dir), "repack", "-a", "-d", "-n", "-q"]
        subprocess.run(command, check=True, capture_output=True)


def finish_template(root: Path) -> Path:
    remove_sample_hooks(root)
    pack_objects(root)
    set_user_write(root, enabled=False)
    return root


@contextlib.contextmanager
def _one_builder(lock_file: Path) -> Iterator[None]:
    with open(lock_file, "w", encoding="utf-8") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        yield


def shared_template(
    tmp_path_factory: pytest.TempPathFactory, name: str, build: Callable[[Path], Any]
) -> tuple[Path, Any]:
    base = tmp_path_factory.getbasetemp()
    shared = base.parent if os.environ.get("PYTEST_XDIST_WORKER") else base
    root, built = shared / f"shared-{name}", shared / f"shared-{name}.built"
    with _one_builder(shared / f"shared-{name}.lock"):
        if not built.exists():
            root.mkdir()
            try:
                value = pickle.dumps(build(root))
                finish_template(root)
            except BaseException:
                set_user_write(root, enabled=True)
                shutil.rmtree(root)
                raise
            unfinished = built.with_suffix(".unfinished")
            unfinished.write_bytes(value)
            unfinished.replace(built)
        return root, pickle.loads(built.read_bytes())


def _git_dirs(root: Path) -> Iterable[Path]:
    for dirpath, dirnames, filenames in os.walk(root):
        if "HEAD" in filenames and "config" in filenames and "objects" in dirnames:
            dirnames.clear()
            yield Path(dirpath)


def _reroot_git_dir(git_dir: Path, template: Path, target: Path) -> None:
    if (git_dir / "worktrees").is_dir():
        raise ValueError(
            f"{template} has a linked worktree ({git_dir.relative_to(target)}/worktrees): it stores absolute paths "
            "that copy_template does not rewrite, so build this repository per test instead"
        )
    (git_dir / "FETCH_HEAD").unlink(missing_ok=True)
    config = git_dir / "config"
    text = config.read_text(encoding="utf-8")
    template_roots = sorted({str(template), os.path.realpath(template)}, key=len, reverse=True)
    for template_root in template_roots:
        text = text.replace(template_root, str(target))
    config.write_text(text, encoding="utf-8")
    reread = config.read_text(encoding="utf-8")
    assert not any(root in reread for root in template_roots), f"{config} still names the shared template {template}"


def copy_template(template: Path, target: Path, names: Iterable[str] = ()) -> Path:
    target.mkdir(parents=True, exist_ok=True)
    for name in names or sorted(os.listdir(template)):
        copied = target / name
        shutil.copytree(template / name, copied, symlinks=True)
        set_user_write(copied, enabled=True)
        for git_dir in _git_dirs(copied):
            _reroot_git_dir(git_dir, template, target)
    return target
