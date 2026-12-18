from __future__ import annotations

import re

from sandbox_executor.preflight_model_error import is_model_error

_FILESYSTEM_ERRNO_RE = re.compile(r"\b(?:EACCES|EROFS)\b|\[Errno (?:13|30)\]|read-only file system", re.IGNORECASE)
_PERMISSION_PHRASE_RE = re.compile(r"\bEPERM\b|permission denied|operation not permitted", re.IGNORECASE)
_ABSOLUTE_PATH_RE = re.compile(r"(?<![\w/:.])/[\w.@%+=~-]+(?:/[\w.@%+=~-]+)*")

_MOUNT_REMEDIATION = (
    " inside the runner container. Check the runner's mounts: every directory the runner writes must sit under a "
    "writable tmpfs parent owned by the container user, and a read-only bind mount must not leave its parent "
    "directories owned by root. The full output is below."
)


def _path_near(line: str, marker: re.Match[str]) -> str | None:
    after_marker = _ABSOLUTE_PATH_RE.search(line, marker.end())
    if after_marker is not None:
        return after_marker.group(0)
    before_marker = _ABSOLUTE_PATH_RE.findall(line[: marker.start()])
    return before_marker[-1] if before_marker else None


def _denied_line(line: str) -> tuple[bool, str | None]:
    errno_marker = _FILESYSTEM_ERRNO_RE.search(line)
    if errno_marker is not None:
        return True, _path_near(line, errno_marker)
    phrase_marker = _PERMISSION_PHRASE_RE.search(line)
    if phrase_marker is None:
        return False, None
    path = _path_near(line, phrase_marker)
    return path is not None, path


def filesystem_denied_hint(output: str) -> str | None:
    if is_model_error(output):
        return None
    for line in output.splitlines():
        denied, path = _denied_line(line)
        if denied:
            location = f" at '{path}'" if path else ""
            return f"The probe hit a filesystem permission failure{location}{_MOUNT_REMEDIATION}"
    return None
