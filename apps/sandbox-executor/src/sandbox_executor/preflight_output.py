from __future__ import annotations

import re
from typing import Any

from sandbox_executor.claude_json_output import extract_claude_error
from sandbox_executor.preflight_filesystem_denied import filesystem_denied_hint
from sandbox_executor.preflight_model_error import is_model_error
from sandbox_executor.preflight_result import PreflightResult, PreflightStatus, redact_output
from sandbox_executor.provider_limits import limit_scope_in_text, limit_text_of_probe

_EXPECTED_REPLY_RE = re.compile(r"^\s*OK[.!]?\s*$", re.MULTILINE | re.IGNORECASE)
_MAX_NOT_LOGGED_IN_RETRIES = 1
_MAX_LIMIT_TEXT_CHARS = 800

STALE_IMAGE_HINT = (
    "Commit any edits under src, entrypoint or the Dockerfile, then rebuild the Holon images from this checkout "
    "(make build-images) so the runner image matches the host engine, "
    "or pass --skip-preflight (HOLON_SKIP_PREFLIGHT=1) to launch anyway."
)

HINTS: dict[PreflightStatus, str] = {
    PreflightStatus.OK: "",
    PreflightStatus.QUOTA_EXHAUSTED: (
        "The provider reports exhausted quota or a rate limit. Wait for the quota to reset, or choose another runner "
        "with --agent or HOLON_AGENT."
    ),
    PreflightStatus.NOT_LOGGED_IN: (
        "No usable credential reached the container. Set HOLON_AGENT_KEY, or initialise and mount the runner's session "
        "(see docs/executor/agent_credentials_requirements.md), or choose another runner with --agent or HOLON_AGENT."
    ),
    PreflightStatus.EXPIRED_KEY: (
        "The provider rejected the credential as invalid or expired. Renew HOLON_AGENT_KEY or re-authorise the "
        "mounted session."
    ),
    PreflightStatus.IMAGE_MISSING: (
        "The runner image is missing locally and Holon never pulls it from a registry. Build it in a Holon checkout "
        "with make build-images."
    ),
    PreflightStatus.UNKNOWN: (
        "The probe failed for an unrecognised reason; check the output below. Check that the model name is valid "
        "for this runner (--model or HOLON_MODEL; run 'holon models' to inspect supported models) and that the image "
        "exists (make build). Use --skip-preflight to bypass this check."
    ),
}

_CREDENTIAL_PATTERNS: tuple[tuple[PreflightStatus, re.Pattern[str]], ...] = (
    (
        PreflightStatus.NOT_LOGGED_IN,
        re.compile(
            r"not\s+logged\s+in|please\s+(?:log\s*in|login|sign\s*in|authenticate)|run\s+\S+\s+login"
            r"|missing\s+(?:required\s+)?(?:api\s+)?credentials|no\s+(?:api\s+key|credentials)\s+(?:found|provided)"
            r"|session\s+(?:directory\s+)?(?:not\s+found|missing|does\s+not\s+exist)|authentication\s+required"
            r"|(?:api\s+key|token)\s+(?:is\s+)?(?:not\s+set|missing|required)",
            re.IGNORECASE,
        ),
    ),
    (
        PreflightStatus.EXPIRED_KEY,
        re.compile(
            r"(?:key|token|credential|session|login)s?\s+(?:has\s+|have\s+|is\s+)?expired"
            r"|invalid[\s_-]+(?:api[\s_-]+)?(?:key|token|x-api-key|credentials)"
            r"|(?:HTTP|status|code|error)[\s:=]*401\b|\b401\s+Unauthori[sz]ed|UNAUTHENTICATED"
            r"|unauthori[sz]ed|authentication[\s_]+(?:failed|error)",
            re.IGNORECASE,
        ),
    ),
)


def _probe_runner_error(output: str, stdout: Any) -> str | None:
    candidate = _decode(stdout) if stdout is not None else output
    return extract_claude_error(candidate)


def _limit_text(exit_code: int | None, output: str, stdout: Any, stderr: Any) -> str | None:
    # why: each stream ends with its own last word, so the error stream's final line is asked before the reply's.
    streams = (output,) if stdout is None and stderr is None else (_decode(stderr), _decode(stdout))
    return limit_text_of_probe(exit_code, *streams, runner_error=_probe_runner_error(output, stdout))


def classify_probe_output(
    exit_code: int | None, output: str, *, stdout: Any = None, stderr: Any = None
) -> PreflightStatus:
    from sandbox_executor.launcher import image_presence

    text = output or ""
    if image_presence.engine_refused_missing_image(exit_code, text):
        return PreflightStatus.IMAGE_MISSING
    if exit_code == 0 and _EXPECTED_REPLY_RE.search(text):
        return PreflightStatus.OK
    if _limit_text(exit_code, text, stdout, stderr) is not None:
        return PreflightStatus.QUOTA_EXHAUSTED
    for status, pattern in _CREDENTIAL_PATTERNS:
        if pattern.search(text):
            return status
    if exit_code == 0 and text.strip():
        return PreflightStatus.OK
    return PreflightStatus.UNKNOWN


# why: only the probe sees the streams apart, so a limit answer hands on the text that states the limit; the cooldown,
# why: the reset time and the step-down then read that text and never a warning or a cut payload from the other stream.
def answer_of_probe(status: PreflightStatus, exit_code: int | None, output: str, *, stdout: Any, stderr: Any) -> str:
    if status is not PreflightStatus.QUOTA_EXHAUSTED:
        return output
    # why: the text opens with the limit, so it is cut at its end and redacted before the cut can split a secret.
    return redact_output(_limit_text(exit_code, output, stdout, stderr) or output)[:_MAX_LIMIT_TEXT_CHARS]


def probe_failure_hint(status: PreflightStatus, output: str, image: str) -> str | None:
    if status is PreflightStatus.IMAGE_MISSING:
        from sandbox_executor.launcher import image_presence

        return image_presence.missing_image_message(image)
    if status is PreflightStatus.UNKNOWN:
        return filesystem_denied_hint(output)
    return None


def matching_statuses(text: str) -> set[PreflightStatus]:
    statuses = {status for status, pattern in _CREDENTIAL_PATTERNS if pattern.search(text)}
    if limit_scope_in_text(text) is not None:
        statuses.add(PreflightStatus.QUOTA_EXHAUSTED)
    return statuses


def _is_retryable_unknown(result: PreflightResult) -> bool:
    return result.status is PreflightStatus.UNKNOWN and not is_model_error(result.output_excerpt)


def _should_retry_probe(result: PreflightResult, not_logged_in_retries: int) -> bool:
    if _is_retryable_unknown(result):
        return True
    # why: host auth checks already passed, so one retry absorbs transient mount races while failing closed
    return result.status is PreflightStatus.NOT_LOGGED_IN and not_logged_in_retries < _MAX_NOT_LOGGED_IN_RETRIES


def _combine_streams(stdout: Any, stderr: Any) -> str:
    out = _decode(stdout)
    err = _decode(stderr)
    if out and err and not out.endswith("\n"):
        return f"{out}\n{err}"
    return out + err


def _decode(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return str(value)
