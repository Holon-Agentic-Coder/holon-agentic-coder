from __future__ import annotations

import enum
import os
import re
from dataclasses import asdict, dataclass
from typing import Any

_MIN_REDACTED_SECRET_LENGTH = 4
_REDACTION_PLACEHOLDER = "***REDACTED***"
_SENSITIVE_ENV_VARS = (
    "HOLON_AGENT_KEY",
    "HOLON_AGENT_SETTINGS",
    "GITHUB_TOKEN",
    "GH_TOKEN",
    "CLAUDE_CODE_OAUTH_TOKEN",
    "ANTHROPIC_API_KEY",
    "HOLON_AGENT_OAUTH_TOKEN",
)
_ANTHROPIC_TOKEN_RE = re.compile(r"sk-ant-[A-Za-z0-9_\-]+")


class PreflightStatus(enum.StrEnum):
    OK = "ok"
    QUOTA_EXHAUSTED = "quota_exhausted"
    NOT_LOGGED_IN = "not_logged_in"
    EXPIRED_KEY = "expired_key"
    IMAGE_MISSING = "image_missing"
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class PreflightResult:
    status: PreflightStatus
    agent: str
    model: str
    image: str
    exit_code: int | None
    output_excerpt: str
    hint: str
    skipped: bool = False

    @property
    def ok(self) -> bool:
        return self.status is PreflightStatus.OK

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["status"] = self.status.value
        return data

    def format_report(self) -> str:
        lines = [
            f"Pre-flight {self.agent} ({self.model}) via {self.image}: {self.status.value.upper()}",
        ]
        if self.exit_code is not None:
            lines.append(f"  exit code: {self.exit_code}")
        if self.hint:
            lines.append(f"  hint: {self.hint}")
        if self.output_excerpt and not self.ok:
            lines.append("  output (redacted):")
            lines.extend(f"    {line}" for line in self.output_excerpt.splitlines())
        return "\n".join(lines)


def redact_output(text: str) -> str:
    from sandbox_executor.redaction import redact_agent_secrets

    redacted = text or ""
    for var in _SENSITIVE_ENV_VARS:
        value = os.getenv(var)
        if value and len(value) >= _MIN_REDACTED_SECRET_LENGTH:
            redacted = redacted.replace(value, _REDACTION_PLACEHOLDER)
    redacted = _ANTHROPIC_TOKEN_RE.sub(_REDACTION_PLACEHOLDER, redacted)
    return redact_agent_secrets(redacted)
