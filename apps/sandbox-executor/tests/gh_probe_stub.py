import shutil
import subprocess
from typing import Any

from sandbox_executor.flow.github.adapter import MERGEABILITY_FIELDS

HOST_GH = shutil.which("gh")
STUB_STDERR = "gh_probe_stub: a test repository has no GitHub remote (stand-in for the host gh, no process started)"


def is_mergeability_read(cmd: Any) -> bool:
    if not isinstance(cmd, (list, tuple)) or len(cmd) != 6:
        return False
    return list(cmd[:3]) == ["gh", "pr", "view"] and list(cmd[4:]) == ["--json", MERGEABILITY_FIELDS]


def stubbed_mergeability_read(cmd: Any) -> subprocess.CompletedProcess[str] | None:
    if HOST_GH is None or not is_mergeability_read(cmd) or shutil.which("gh") != HOST_GH:
        return None
    return subprocess.CompletedProcess(list(cmd), 1, stdout="", stderr=STUB_STDERR)
