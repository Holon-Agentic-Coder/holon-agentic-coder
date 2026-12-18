from __future__ import annotations

import re

from sandbox_executor.preflight_model_error import is_model_error

_FILESYSTEM_ERRNO_RE = re.compile(r"\b(?:EACCES|EROFS)\b|\[Errno (?:13|30)\]|read-only file system", re.IGNORECASE)
_PERMISSION_PHRASE = r"(?:\bEPERM\b|permission denied|operation not permitted)"
_ABSOLUTE_PATH = r"(?<![\w/:.])/[\w.@%+=~-]+(?:/[\w.@%+=~-]+)*"
_ABSOLUTE_PATH_RE = re.compile(_ABSOLUTE_PATH)
_PHRASE_BOUND_PATH_RE = re.compile(
    rf"(?P<before>{_ABSOLUTE_PATH})['\"\u2019]?:\s*{_PERMISSION_PHRASE}"
    rf"|{_PERMISSION_PHRASE}(?:,\s+\w+|:)\s+['\"\u2018]?(?P<after>{_ABSOLUTE_PATH})",
    re.IGNORECASE,
)

_MOUNT_REMEDIATION = (
    " inside the runner container. Check the runner's mounts: every directory the runner writes must sit under a "
    "writable tmpfs parent owned by the container user, and a read-only bind mount must not leave its parent "
    "directories owned by root. Check the output below."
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
    bound_path = _PHRASE_BOUND_PATH_RE.search(line)
    if bound_path is None:
        return False, None
    return True, bound_path.group("before") or bound_path.group("after")


def filesystem_denied_hint(output: str) -> str | None:
    if is_model_error(output):
        return None
    denied_paths = [path for denied, path in map(_denied_line, output.splitlines()) if denied]
    if not denied_paths:
        return None
    path = next((path for path in denied_paths if path), None)
    location = f" at '{path}'" if path else ""
    return f"The probe hit a filesystem permission failure{location}{_MOUNT_REMEDIATION}"
