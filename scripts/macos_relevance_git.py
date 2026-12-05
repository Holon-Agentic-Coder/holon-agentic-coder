# why: standard library only and Python 3.9 syntax, so the gate runs on the runner's own python3.
from __future__ import annotations

import subprocess
from collections.abc import Callable, Sequence
from dataclasses import dataclass

GIT_TIMEOUT_SECONDS = 60
NEW, OLD = "new", "old"
TWO_PATH_STATUSES = ("R", "C")
# why: every git call goes through one runner, so tests can point it at a temporary repository.
GitRunner = Callable[[Sequence[str]], bytes]


def default_runner(args: Sequence[str]) -> bytes:
    completed = subprocess.run(
        ["git", *args], check=True, capture_output=True, timeout=GIT_TIMEOUT_SECONDS, stdin=subprocess.DEVNULL
    )
    return completed.stdout


@dataclass(frozen=True)
class ChangedFile:
    status: str
    path: str
    old_path: str = ""

    def sides(self) -> tuple[tuple[str, str], ...]:
        if self.status == "A":
            return ((NEW, self.path),)
        if self.status == "D":
            return ((OLD, self.path),)
        return ((NEW, self.path), (OLD, self.old_path or self.path))


def parse_name_status(output: bytes) -> list[ChangedFile]:
    fields = output.decode("utf-8", errors="surrogateescape").split("\0")
    if fields and fields[-1] == "":
        fields.pop()
    changes: list[ChangedFile] = []
    index = 0
    while index < len(fields):
        status = fields[index][:1]
        if status in TWO_PATH_STATUSES:
            if index + 2 >= len(fields):
                raise ValueError("truncated rename or copy record")
            changes.append(ChangedFile(status, fields[index + 2], fields[index + 1]))
            index += 3
        else:
            if not status or index + 1 >= len(fields):
                raise ValueError("truncated status record")
            changes.append(ChangedFile(status, fields[index + 1]))
            index += 2
    return changes


def changed_files(runner: GitRunner, base: str, head: str) -> list[ChangedFile]:
    return parse_name_status(runner(["diff", "--name-status", "-z", "-M", "--no-ext-diff", base, head, "--"]))


def blob_text(runner: GitRunner, rev: str, path: str, cap: int) -> str | None:
    spec = f"{rev}:{path}"
    try:
        if int(runner(["cat-file", "-s", spec]).strip()) > cap:
            return None
        return runner(["cat-file", "blob", spec]).decode("utf-8")
    except (subprocess.SubprocessError, OSError, ValueError):
        return None


def commit_parents(runner: GitRunner, rev: str) -> tuple[str, tuple[str, ...]]:
    shas = runner(["rev-list", "--parents", "-n", "1", rev, "--"]).decode("ascii").split()
    if not shas:
        raise ValueError(f"no commit {rev}")
    return shas[0], tuple(shas[1:])


def first_parent_commits(runner: GitRunner, rev_range: str) -> list[tuple[str, str]]:
    output = runner(["log", "--first-parent", "--reverse", "--format=%H%x00%s%x00", rev_range, "--"])
    fields = output.decode("utf-8", errors="replace").split("\0")
    return [(fields[i].strip(), fields[i + 1]) for i in range(0, len(fields) - 1, 2)]
