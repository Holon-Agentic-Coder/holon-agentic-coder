from __future__ import annotations

import json
import logging
from typing import Any

from sandbox_executor.flow.context import FlowContext
from sandbox_executor.redaction import redact_agent_secrets

__all__ = [
    "emit_flow_event",
    "log_flow_event",
]


def _needs_quoting(text: str) -> bool:
    return not text or any(ch.isspace() or ch in ('"', "'", "\\", "=") for ch in text)


def _format_value(value: Any) -> str:
    raw = str(value)
    if _needs_quoting(raw):
        return json.dumps(raw)
    return raw


def _format_flow_event(event: str, fields: dict[str, Any]) -> str:
    tokens = [f"event={_format_value(event)}"]
    for key, value in fields.items():
        if value is None:
            continue
        tokens.append(f"{key}={_format_value(value)}")
    return redact_agent_secrets(" ".join(tokens))


def log_flow_event(target_logger: logging.Logger, event: str, **fields: Any) -> str:
    line = _format_flow_event(event, fields)
    target_logger.info("%s", line)
    return line


def emit_flow_event(context: FlowContext, event: str, **fields: Any) -> str:
    line = _format_flow_event(event, fields)
    context.log(line)
    return line
