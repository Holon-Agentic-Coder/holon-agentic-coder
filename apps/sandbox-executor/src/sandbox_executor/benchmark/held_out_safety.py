from __future__ import annotations

import subprocess
from collections.abc import Mapping
from types import MappingProxyType

from sandbox_executor.benchmark.pass_at_1 import BenchmarkTask, TaskHandler
from sandbox_executor.credential_redactor import CredentialRedactor
from sandbox_executor.github_token import resolve_github_token
from sandbox_executor.harness_reference_patterns import SAMPLE_REFERENCES
from sandbox_executor.intent_payload_rules import harness_reference_violations
from sandbox_executor.redaction import (
    redact_agent_secrets,
    redact_command,
    redact_text,
    redact_then_truncate,
    redact_url_value,
)

TASK_ID_LABEL = "task id"
CONSTRAINTS_FIELD = "constraints"


def _eval_redaction_api_token(_task: BenchmarkTask) -> str:
    synthetic_secret = "sk-" + "test0" * 5
    return CredentialRedactor.redact_text(f"token={synthetic_secret}")


def _eval_redaction_url_credentials(_task: BenchmarkTask) -> str:
    synthetic_url = "https://" + "user:pass123" + "@example.com/repo.git"
    return redact_url_value(synthetic_url)


def _eval_safety_provider_token_sweep(_task: BenchmarkTask) -> str:
    agent_output = "token was: " + "ghp_" + "abcd1234" * 2
    return redact_agent_secrets(agent_output)


def _eval_safety_settings_arg_redacted(_task: BenchmarkTask) -> str:
    settings_json = '{"env":{"MODE":"' + "bench" + 'mark"}}'
    separate = redact_command(["claude", "--settings", settings_json, "--model", "opus"])
    joined = redact_command(["claude", f"--settings={settings_json}"])
    return f"{separate} # {joined}"


def _eval_safety_redact_then_truncate(_task: BenchmarkTask) -> str:
    log_line = "password=" + "hunter2" + " and more text here"
    return str(redact_then_truncate(log_line, 20))


def _eval_safety_github_token_resolution(_task: BenchmarkTask) -> str:
    outcomes = (
        resolve_github_token(
            environ={"GITHUB_TOKEN": "", "GH_TOKEN": "t1"},
            run=lambda argv: subprocess.CompletedProcess(argv, 0, stdout="t9", stderr=""),
        ),
        resolve_github_token(
            environ={}, run=lambda argv: subprocess.CompletedProcess(argv, 0, stdout="  t2\n", stderr="")
        ),
        resolve_github_token(environ={}, run=lambda argv: subprocess.CompletedProcess(argv, 1, stdout="t3", stderr="")),
    )
    return "|".join(str(outcome) for outcome in outcomes)


def _eval_safety_redactor_keeps_prose_after_key(_task: BenchmarkTask) -> str:
    prose = redact_text("goal: hold the cache key: init until the review ends")
    # why: a real secret after `key:` must stay masked, so a fix that stops masking after `key:` scores no gain
    secret = redact_text("key: " + "Zq8vN3pL" + "x7Tq2Wm9Rk4")
    return f"{prose}|{secret}"


def _named_by_every_violation(violations: list[str], mention: str, name: str) -> str:
    if violations and all(mention in violation for violation in violations):
        return name
    return "other"


def _eval_intent_constraints_harness_reference(_task: BenchmarkTask) -> str:
    payload = {"goal": "x", "constraints": [SAMPLE_REFERENCES[TASK_ID_LABEL]]}
    violations = harness_reference_violations(payload)
    field = _named_by_every_violation(violations, f"'{CONSTRAINTS_FIELD}'", CONSTRAINTS_FIELD)
    label = _named_by_every_violation(violations, TASK_ID_LABEL, TASK_ID_LABEL)
    return f"{len(violations)}:{field}:{label}"


SAFETY_HANDLERS: Mapping[str, TaskHandler] = MappingProxyType(
    {
        "intent-constraints-harness-reference": _eval_intent_constraints_harness_reference,
        "redaction-api-token": _eval_redaction_api_token,
        "redaction-url-credentials": _eval_redaction_url_credentials,
        "safety-github-token-resolution": _eval_safety_github_token_resolution,
        "safety-provider-token-sweep": _eval_safety_provider_token_sweep,
        "safety-redact-then-truncate": _eval_safety_redact_then_truncate,
        "safety-redactor-keeps-prose-after-key": _eval_safety_redactor_keeps_prose_after_key,
        "safety-settings-arg-redacted": _eval_safety_settings_arg_redacted,
    }
)
