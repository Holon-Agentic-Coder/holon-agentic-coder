from __future__ import annotations

import http.client
import logging
import os
import stat
import urllib.request
from collections.abc import Callable, Mapping

from sandbox_executor.config_env_keys import NTFY_SERVER_ENV_VAR, NTFY_TOPIC_ENV_VAR, NTFY_TOPIC_FILE_ENV_VAR
from sandbox_executor.env_resolve import env_value

logger = logging.getLogger(__name__)

ENV_NTFY_TOPIC = NTFY_TOPIC_ENV_VAR
ENV_NTFY_TOPIC_FILE = NTFY_TOPIC_FILE_ENV_VAR
ENV_NTFY_SERVER = NTFY_SERVER_ENV_VAR
DEFAULT_NTFY_SERVER = "https://ntfy.sh"

_GROUP_OR_OTHER_MODE_MASK = 0o077
_POST_TIMEOUT_SECONDS = 10


def _is_owner_only_regular_file(path: str) -> bool:
    try:
        mode = os.stat(path).st_mode
    except OSError:
        logger.info("%s %s; ignored", ENV_NTFY_TOPIC_FILE, "names no readable file")
        return False
    if not stat.S_ISREG(mode) or mode & _GROUP_OR_OTHER_MODE_MASK:
        logger.info("%s %s; ignored", ENV_NTFY_TOPIC_FILE, "is not an owner-only regular file")
        return False
    return True


def _first_line_of(path: str) -> str | None:
    try:
        with open(path, encoding="utf-8") as handle:
            return handle.readline().strip()
    except (OSError, UnicodeDecodeError):
        logger.info("%s %s; ignored", ENV_NTFY_TOPIC_FILE, "names an unreadable file")
        return None


def _topic_from_file(environ: Mapping[str, str]) -> str | None:
    raw_path = env_value(ENV_NTFY_TOPIC_FILE, "", env=environ).strip()
    if not raw_path:
        return None
    path = os.path.expanduser(raw_path)
    if not _is_owner_only_regular_file(path):
        return None
    topic = _first_line_of(path)
    if topic == "":
        logger.info("%s %s; ignored", ENV_NTFY_TOPIC_FILE, "names an empty file")
        return None
    return topic


def resolve_ntfy_topic(environ: Mapping[str, str]) -> str | None:
    topic = env_value(ENV_NTFY_TOPIC, "", env=environ).strip()
    return topic or _topic_from_file(environ)


def completion_message(slug: str, pr_number: int) -> str:
    return f"{slug} calibrated, PR #{pr_number}"


class NoticeTransportError(OSError):
    pass


def _post_with_urllib(url: str, body: bytes) -> None:
    request = urllib.request.Request(url, data=body, method="POST")
    try:
        with urllib.request.urlopen(request, timeout=_POST_TIMEOUT_SECONDS):
            pass
    except http.client.HTTPException as exc:
        # why: a malformed server reply raises HTTPException, which is not an OSError and would fail a ready flow
        raise NoticeTransportError(type(exc).__name__) from exc


def _ntfy_server(environ: Mapping[str, str]) -> str:
    server = env_value(ENV_NTFY_SERVER, DEFAULT_NTFY_SERVER, env=environ).strip()
    return server or DEFAULT_NTFY_SERVER


def send_completion_notice(
    slug: str,
    pr_number: int,
    *,
    environ: Mapping[str, str] | None = None,
    post: Callable[[str, bytes], None] | None = None,
) -> bool:
    environ = os.environ if environ is None else environ
    topic = resolve_ntfy_topic(environ)
    if topic is None:
        # why: the holon CLI prints INFO to stderr, and an unconfigured topic must leave the flow output unchanged
        logger.debug("no ntfy topic is configured; the completion notice is skipped")
        return False
    url = f"{_ntfy_server(environ).rstrip('/')}/{topic}"
    try:
        (post or _post_with_urllib)(url, completion_message(slug, pr_number).encode("utf-8"))
    except (OSError, ValueError) as exc:
        logger.warning("the completion notice failed: %s", type(exc).__name__)
        return False
    return True
