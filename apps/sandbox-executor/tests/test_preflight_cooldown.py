import ast
import json
import os
import subprocess
from datetime import UTC, datetime
from pathlib import Path

import pytest
from sandbox_executor import preflight, preflight_cooldown, preflight_image_commit, preflight_result
from sandbox_executor.cli.preflight import preflight_gate
from sandbox_executor.preflight import PreflightStatus, run_preflight_probe
from sandbox_executor.preflight_cooldown import (
    COOLDOWN_HINT_PREFIX,
    DEFAULT_COOLDOWN_SECONDS,
    MAX_COOLDOWN_SECONDS,
    MIN_COOLDOWN_SECONDS,
    active_cooldown_result,
    marker_path,
    model_marker_path,
    parse_cooldown_ttl,
    read_active_marker,
    record_cooldown,
    record_model_cooldown,
    sync_cooldown_for_result,
)
from sandbox_executor.preflight_quota_scope import QuotaScope, classify_quota_scope, is_account_wide_quota
from sandbox_executor.preflight_result import PreflightResult

from tests.test_provider_limits import (
    DAILY_LIMIT,
    FABLE_LIMIT,
    MELBOURNE,
    ORG_SPEND_LIMIT,
    SESSION_LIMIT,
    WEEKLY_LIMIT,
)


def _ok_probe(agent: str, model: str) -> PreflightResult:
    return PreflightResult(
        status=PreflightStatus.OK,
        agent=agent,
        model=model,
        image="holon/agent-claude",
        exit_code=0,
        output_excerpt="OK",
        hint="",
    )


class _CallRecorder:
    def __init__(self, return_value=None):
        self._return_value = return_value
        self.call_count = 0

    def __call__(self, *args, **kwargs):
        self.call_count += 1
        return self._return_value


@pytest.fixture
def isolated_cooldown_home(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    for name in ("HOLON_ROLE", "HOLON_IN_SANDBOX", "HOLON_SKIP_PREFLIGHT", "HOLON_AGENT_SETTINGS"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("HOLON_AGENT_KEY", "sk-cooldown-secret-value")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-cooldown-secret-token")
    monkeypatch.delenv("CLAUDE_CODE_OAUTH_TOKEN", raising=False)
    monkeypatch.setattr(preflight, "DEFAULT_RETRY_DELAY_SECONDS", 0.0)
    monkeypatch.setattr(preflight_image_commit, "check_image_source_commit", lambda *_args, **_kwargs: None)
    return tmp_path


def test_record_cooldown_writes_atomic_redacted_marker_with_strict_permissions(isolated_cooldown_home):
    now = 1_700_000_000.0
    output = "Org spend limit reached for key sk-cooldown-secret-value and sk-ant-cooldown-secret-token"

    marker = record_cooldown("claude-agent", "claude-opus-5-5", output, now=now, ttl_seconds=120.0)

    assert marker is not None
    assert marker.provider == "claude"
    assert marker.recorded_at == now
    assert marker.expires_at == now + 120.0
    path = marker_path("claude-agent")
    assert path == str(isolated_cooldown_home / ".holon" / "preflight-cooldown" / "claude.json")
    assert os.stat(os.path.dirname(path)).st_mode & 0o777 == 0o700
    assert os.stat(path).st_mode & 0o777 == 0o600
    with open(path, encoding="utf-8") as fh:
        payload = json.load(fh)
    assert payload["provider"] == "claude"
    assert payload["expires_at"] == now + 120.0
    assert "sk-cooldown-secret-value" not in payload["output_excerpt"]
    assert "sk-ant-cooldown-secret-token" not in payload["output_excerpt"]


@pytest.mark.parametrize(
    ("output", "expected"),
    [
        ("HTTP 429 Retry-After: 120", 120.0),
        ("retry-after=45s", 45.0),
        ("Rate limit hit; retry in 5m", 300.0),
        ("Usage limit reached; resets in 15 minutes", 900.0),
        ("Quota exceeded; try again in 2 hours", MAX_COOLDOWN_SECONDS),
        ("Retry-After: 3", MIN_COOLDOWN_SECONDS),
        ("Retry-After: 99999", MAX_COOLDOWN_SECONDS),
        ("429 Too Many Requests", DEFAULT_COOLDOWN_SECONDS),
        ("Organization spending limit reached", DEFAULT_COOLDOWN_SECONDS),
        ("rate limited; retry after 30", 30.0),
        ("Retry after 45", 45.0),
        ("retryAfter: 30", 30.0),
        ("retryAfter=30", 30.0),
        ('"retry_after": 12.5', MIN_COOLDOWN_SECONDS),
        # why: a retry-after of zero names a reset that is already due, so the shortest cooldown is kept
        ("Retry-After: 0", MIN_COOLDOWN_SECONDS),
        ("Rate limit hit; try again in 20.5s", 20.5),
        ("Usage limit reached; resets in 2.5 minutes", 150.0),
        ("Quota exceeded; available in 0.5 hours", 1800.0),
        ("Quota exceeded; try again after 2h 5m", MAX_COOLDOWN_SECONDS),
        ("RESOURCE_EXHAUSTED. Please retry in 34.074824s.", pytest.approx(34.074824)),
        # why: a duration that says how long the failed request ran names no reset
        ("request failed after 30s: 429 rate limit", DEFAULT_COOLDOWN_SECONDS),
        ("completed in 12s; rate limit reached", DEFAULT_COOLDOWN_SECONDS),
        ("429 Too Many Requests (took 45 seconds)", DEFAULT_COOLDOWN_SECONDS),
    ],
)
def test_parse_cooldown_ttl_handles_retry_after_relative_clamping_and_default(output, expected):
    assert parse_cooldown_ttl(output, now=1_700_000_000.0) == expected


def test_parse_cooldown_ttl_handles_iso_utc_reset_timestamp():
    base = datetime(2026, 11, 27, 22, 0, 0, tzinfo=UTC).timestamp()
    assert parse_cooldown_ttl("Spend limit resets at 2026-11-27T22:10:00Z", now=base) == 600.0
    assert parse_cooldown_ttl("Spend limit resets at 2026-11-27T21:55:00Z", now=base) == DEFAULT_COOLDOWN_SECONDS
    assert parse_cooldown_ttl("Spend limit resets at 2026-11-28T05:00:00Z", now=base) == MAX_COOLDOWN_SECONDS


def test_parse_cooldown_ttl_handles_iso_reset_timestamp_with_fractional_seconds_and_an_offset():
    base = datetime(2026, 11, 27, 22, 0, 0, tzinfo=UTC).timestamp()
    assert parse_cooldown_ttl("resets 2026-11-28T08:10:00.123+10:00", now=base) == pytest.approx(600.123)
    assert parse_cooldown_ttl("retry after 2026-11-27T22:10:00.5Z", now=base) == pytest.approx(600.5)
    assert parse_cooldown_ttl("resets 2026-11-28T07:55:00.123+10:00", now=base) == DEFAULT_COOLDOWN_SECONDS


def test_read_active_cooldown_expires_and_cleans_up_marker(isolated_cooldown_home):
    now = 1_700_000_000.0
    record_cooldown("codex-agent", "gpt-5.4", "429 Too Many Requests", now=now, ttl_seconds=60.0)
    path = marker_path("codex-agent")
    assert os.path.exists(path)

    active = read_active_marker(marker_path("codex-agent"), now=now + 59.0)
    assert active is not None
    assert active.provider == "codex"

    assert read_active_marker(marker_path("codex-agent"), now=now + 60.0) is None
    assert not os.path.exists(path)


@pytest.mark.parametrize(
    "raw_content",
    [
        "{not valid json",
        json.dumps({"provider": "claude"}),
        json.dumps(
            {
                "provider": "claude",
                "model": "m",
                "recorded_at": 100.0,
                "expires_at": 50.0,
                "reason": "quota_exhausted",
                "output_excerpt": "",
            }
        ),
        json.dumps(["unexpected", "list"]),
    ],
    ids=["invalid-json", "missing-fields", "inverted-window", "non-dict"],
)
def test_read_active_cooldown_fails_open_on_corrupt_marker(isolated_cooldown_home, raw_content):
    path = marker_path("claude-agent")
    os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(raw_content)

    assert read_active_marker(marker_path("claude-agent"), now=1_700_000_000.0) is None
    assert not os.path.exists(path)


@pytest.mark.parametrize(
    "error_text",
    [
        "Error: org spend limit reached. Try again in 10m.",
        "HTTP 429 Too Many Requests",
    ],
    ids=["org-spend-limit", "http-429"],
)
def test_run_preflight_probe_records_short_circuits_resumes_and_clears(isolated_cooldown_home, monkeypatch, error_text):
    clock = [1_700_000_000.0]
    monkeypatch.setattr(preflight_cooldown.time, "time", lambda: clock[0])

    failing_runner = _CallRecorder(subprocess.CompletedProcess(args=[], returncode=1, stdout="", stderr=error_text))
    first = run_preflight_probe("claude-agent", "claude-opus-5-5", timeout=5, runner_fn=failing_runner)
    assert first.status is PreflightStatus.QUOTA_EXHAUSTED
    assert failing_runner.call_count == 1
    assert os.path.exists(marker_path("claude-agent"))

    second_runner = _CallRecorder(subprocess.CompletedProcess(args=[], returncode=0, stdout="OK\n", stderr=""))
    second = run_preflight_probe("claude-agent", "claude-sonnet-5", timeout=5, runner_fn=second_runner)
    assert second.status is PreflightStatus.QUOTA_EXHAUSTED
    assert second.exit_code is None
    assert second.hint.startswith(COOLDOWN_HINT_PREFIX)
    assert second_runner.call_count == 0

    clock[0] += MAX_COOLDOWN_SECONDS + 1.0
    third = run_preflight_probe("claude-agent", "claude-opus-5-5", timeout=5, runner_fn=second_runner)
    assert third.ok
    assert second_runner.call_count == 1
    assert not os.path.exists(marker_path("claude-agent"))


def test_cooldown_is_isolated_per_provider(isolated_cooldown_home):
    record_cooldown("claude-agent", "claude-opus-5-5", "org spend limit reached", ttl_seconds=300.0)
    ok_runner = _CallRecorder(subprocess.CompletedProcess(args=[], returncode=0, stdout="OK\n", stderr=""))

    codex_result = run_preflight_probe("codex-agent", "gpt-5.4", timeout=5, runner_fn=ok_runner)
    assert codex_result.ok
    assert ok_runner.call_count == 1
    assert read_active_marker(marker_path("claude-agent")) is not None
    sync_cooldown_for_result(_ok_probe("claude-agent", "claude-opus-5-5"))
    assert read_active_marker(marker_path("claude-agent")) is None


@pytest.mark.parametrize("bypass", ["flag", "env"])
def test_preflight_gate_skip_bypasses_active_cooldown(isolated_cooldown_home, monkeypatch, bypass):
    record_cooldown("claude-agent", "claude-opus-5-5", "org spend limit reached", ttl_seconds=300.0)
    if bypass == "env":
        monkeypatch.setenv("HOLON_SKIP_PREFLIGHT", "1")
    probe = _CallRecorder()
    monkeypatch.setattr("sandbox_executor.cli.preflight.run_preflight_probe", probe)
    result = preflight_gate("claude-agent", "claude-opus-5-5", skip=bypass == "flag")
    assert result is None
    assert probe.call_count == 0


def test_preflight_gate_exempts_host_local_pi_from_active_cooldown(isolated_cooldown_home, monkeypatch):
    record_cooldown("pi-agent", "claude-sonnet-5", "HTTP 429 Too Many Requests", ttl_seconds=300.0)
    record_cooldown("claude-agent", "claude-opus-5-5", "org spend limit reached", ttl_seconds=300.0)
    monkeypatch.setenv("HOLON_LOCAL_LLM", "1")

    run_stub = _CallRecorder()
    monkeypatch.setattr(preflight.subprocess, "run", run_stub)
    pi_result = preflight_gate("pi-agent", "local-model")
    claude_result = preflight_gate("claude-agent", "claude-opus-5-5")

    assert pi_result is not None
    assert pi_result.ok
    assert pi_result.skipped
    assert run_stub.call_count == 0
    assert read_active_marker(marker_path("pi-agent")) is not None

    assert claude_result is not None
    assert claude_result.status is PreflightStatus.QUOTA_EXHAUSTED
    assert claude_result.hint.startswith(COOLDOWN_HINT_PREFIX)

    monkeypatch.delenv("HOLON_LOCAL_LLM")
    cloud_pi_result = preflight_gate("pi-agent", "claude-sonnet-5")
    assert cloud_pi_result is not None
    assert cloud_pi_result.status is PreflightStatus.QUOTA_EXHAUSTED
    assert cloud_pi_result.hint.startswith(COOLDOWN_HINT_PREFIX)


def test_write_marker_atomic_closes_fd_and_unlinks_tmp_when_chmod_fails(isolated_cooldown_home, monkeypatch):
    path = marker_path("claude-agent")
    real_mkstemp = preflight_cooldown.tempfile.mkstemp
    real_chmod = os.chmod
    opened: list[tuple[int, str]] = []

    def tracking_mkstemp(*args, **kwargs):
        fd, tmp_path = real_mkstemp(*args, **kwargs)
        opened.append((fd, tmp_path))
        return fd, tmp_path

    def failing_chmod(target, mode):
        if opened and target == opened[-1][1]:
            raise OSError("chmod failed")
        return real_chmod(target, mode)

    monkeypatch.setattr(preflight_cooldown.tempfile, "mkstemp", tracking_mkstemp)
    monkeypatch.setattr(preflight_cooldown.os, "chmod", failing_chmod)

    assert record_cooldown("claude-agent", "claude-opus-5-5", "429 Too Many Requests", ttl_seconds=60.0) is None
    assert not os.path.exists(path)
    assert len(opened) == 1
    fd, tmp_path = opened[0]
    assert not os.path.exists(tmp_path)
    with pytest.raises(OSError):
        os.fstat(fd)


@pytest.mark.parametrize("name", ["PreflightResult", "PreflightStatus", "redact_output"])
def test_preflight_reexports_the_result_module_objects_by_identity(name):
    assert getattr(preflight, name) is getattr(preflight_result, name)


def _imported_dotted_names(module) -> set[str]:
    imported: set[str] = set()
    for node in ast.walk(ast.parse(Path(module.__file__).read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            imported.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module)
            imported.update(f"{node.module}.{alias.name}" for alias in node.names)
    return imported


@pytest.mark.parametrize("module", [preflight_cooldown, preflight_result], ids=lambda module: module.__name__)
def test_modules_below_preflight_never_import_preflight(module):
    assert "sandbox_executor.preflight" not in _imported_dotted_names(module)


def test_model_marker_path_shares_one_file_for_alias_and_canonical_name(isolated_cooldown_home):
    expected = os.path.join(str(isolated_cooldown_home), ".holon", "preflight-cooldown", "claude--claude-opus-5-6.json")
    assert model_marker_path("claude-agent", "claude-opus-5-6") == expected
    assert model_marker_path("claude", "opus") == expected
    assert marker_path("claude-agent") == os.path.join(os.path.dirname(expected), "claude.json")


def test_model_cooldown_blocks_only_its_own_model(isolated_cooldown_home):
    marker = record_model_cooldown("claude-agent", "opus", "quota (resets later)", ttl_seconds=300.0)
    assert marker is not None and marker.model == "claude-opus-5-6"
    assert read_active_marker(model_marker_path("claude-agent", "claude-opus-5-6")) is not None
    assert read_active_marker(model_marker_path("claude-agent", "claude-sonnet-4-6")) is None
    assert read_active_marker(marker_path("claude-agent")) is None
    assert not os.path.exists(marker_path("claude-agent"))
    sync_cooldown_for_result(_ok_probe("claude-agent", "claude-opus-5-6"))
    assert read_active_marker(model_marker_path("claude-agent", "opus")) is None


def test_provider_cooldown_still_blocks_every_model(isolated_cooldown_home):
    record_cooldown("claude-agent", "claude-opus-5-5", "org spend limit reached", ttl_seconds=300.0)
    for model in ("claude-opus-5-5", "claude-sonnet-4-6", "claude-haiku-4-5"):
        assert active_cooldown_result("claude-agent", model) is not None
    assert not os.path.exists(model_marker_path("claude-agent", "claude-opus-5-5"))


def test_model_cooldown_expires_and_corrupt_markers_are_unlinked(isolated_cooldown_home):
    now = 1_700_000_000.0
    record_model_cooldown("claude-agent", "claude-opus-5-5", "quota", now=now, ttl_seconds=120.0)
    path = model_marker_path("claude-agent", "claude-opus-5-5")
    assert read_active_marker(model_marker_path("claude-agent", "claude-opus-5-5"), now=now + 60.0) is not None
    assert read_active_marker(model_marker_path("claude-agent", "claude-opus-5-5"), now=now + 121.0) is None
    assert not os.path.exists(path)
    Path(path).write_text("{not json", encoding="utf-8")
    assert read_active_marker(model_marker_path("claude-agent", "claude-opus-5-5")) is None
    assert not os.path.exists(path)


def test_active_cooldown_result_reports_a_model_cooldown(isolated_cooldown_home):
    record_model_cooldown("claude-agent", "claude-opus-5-6", "quota", ttl_seconds=300.0)
    blocked = active_cooldown_result("claude-agent", "opus")
    assert blocked is not None
    assert blocked.status is PreflightStatus.QUOTA_EXHAUSTED
    assert blocked.hint.startswith(COOLDOWN_HINT_PREFIX)
    assert active_cooldown_result("claude-agent", "claude-sonnet-4-6") is None


def test_ok_preflight_clears_the_model_cooldown(isolated_cooldown_home):
    record_model_cooldown("claude-agent", "claude-opus-5-5", "quota", ttl_seconds=300.0)
    ok = PreflightResult(
        status=PreflightStatus.OK,
        agent="claude-agent",
        model="claude-opus-5-5",
        image="holon/agent-claude",
        exit_code=0,
        output_excerpt="OK",
        hint="",
    )
    sync_cooldown_for_result(ok)
    assert not os.path.exists(model_marker_path("claude-agent", "claude-opus-5-5"))


FABLE_MONTHLY_SPEND_LIMIT = "You've hit your monthly spend limit. Switch to another model to continue."
ORG_SPEND_LIMITS = ["You've hit your org's monthly spend limit", "Organization spending limit reached"]


def _quota_exhausted(model: str, output: str) -> PreflightResult:
    return PreflightResult(
        status=PreflightStatus.QUOTA_EXHAUSTED,
        agent="claude-agent",
        model=model,
        image="holon/agent-claude",
        exit_code=1,
        output_excerpt=output,
        hint="",
    )


@pytest.mark.parametrize(
    ("output", "expected"),
    [
        (FABLE_MONTHLY_SPEND_LIMIT, QuotaScope.MODEL),
        ("Rate limit for this model exceeded", QuotaScope.MODEL),
        ("Your account has reached the spend limit for this model", QuotaScope.MODEL),
        (ORG_SPEND_LIMITS[0], QuotaScope.PROVIDER),
        (ORG_SPEND_LIMITS[1], QuotaScope.PROVIDER),
        ("org's monthly spend limit. Switch to another model to continue.", QuotaScope.PROVIDER),
        ("HTTP 429 Too Many Requests", QuotaScope.PROVIDER),
        ("", QuotaScope.PROVIDER),
    ],
)
def test_classify_quota_scope_separates_model_limits_from_account_limits(output, expected):
    assert classify_quota_scope(output) is expected


@pytest.mark.parametrize(
    ("output", "expected"),
    [
        (ORG_SPEND_LIMITS[0], True),
        (ORG_SPEND_LIMITS[1], True),
        ("Your credit balance is too low to access the Anthropic API", True),
        ("error: Individual quota reached", True),
        ("Your account has reached the spend limit for this model", False),
        ("Rate limit for this model exceeded", False),
        (FABLE_MONTHLY_SPEND_LIMIT, False),
        ("API Error: 429 rate limit reached", False),
        ("", False),
    ],
)
def test_is_account_wide_quota_separates_explicit_account_limits_from_model_and_generic_limits(output, expected):
    assert is_account_wide_quota(output) is expected


def test_model_spend_limit_blocks_only_that_model(isolated_cooldown_home):
    sync_cooldown_for_result(_quota_exhausted("claude-fable-5-2", FABLE_MONTHLY_SPEND_LIMIT))

    assert read_active_marker(model_marker_path("claude-agent", "claude-fable-5-2")) is not None
    assert read_active_marker(marker_path("claude-agent")) is None
    assert active_cooldown_result("claude-agent", "claude-fable-5-2") is not None
    assert active_cooldown_result("claude-agent", "claude-opus-5-5") is None


@pytest.mark.parametrize("output", ORG_SPEND_LIMITS)
def test_org_spend_limit_blocks_every_model_of_the_provider(isolated_cooldown_home, output):
    sync_cooldown_for_result(_quota_exhausted("claude-fable-5-2", output))

    assert os.path.exists(marker_path("claude-agent"))
    for model in ("claude-fable-5-2", "claude-opus-5-5", "claude-sonnet-4-6"):
        assert active_cooldown_result("claude-agent", model) is not None


def test_run_preflight_probe_model_spend_limit_leaves_fallback_model_probeable(isolated_cooldown_home, monkeypatch):
    monkeypatch.setattr(preflight_cooldown.time, "time", lambda: 1_700_000_000.0)
    failing_runner = _CallRecorder(
        subprocess.CompletedProcess(args=[], returncode=1, stdout="", stderr=FABLE_MONTHLY_SPEND_LIMIT)
    )
    first = run_preflight_probe("claude-agent", "claude-fable-5-2", timeout=5, runner_fn=failing_runner)
    assert first.status is PreflightStatus.QUOTA_EXHAUSTED
    assert not os.path.exists(marker_path("claude-agent"))

    ok_runner = _CallRecorder(subprocess.CompletedProcess(args=[], returncode=0, stdout="OK\n", stderr=""))
    fallback = run_preflight_probe("claude-agent", "claude-opus-5-5", timeout=5, runner_fn=ok_runner)
    assert fallback.ok
    assert ok_runner.call_count == 1

    blocked_runner = _CallRecorder()
    retry = run_preflight_probe("claude-agent", "claude-fable-5-2", timeout=5, runner_fn=blocked_runner)
    assert retry.status is PreflightStatus.QUOTA_EXHAUSTED
    assert retry.hint.startswith(COOLDOWN_HINT_PREFIX)
    assert blocked_runner.call_count == 0


def test_an_expired_fable_cooldown_no_longer_blocks_fable_and_its_marker_is_removed(isolated_cooldown_home):
    now = 1_800_000_000.0
    record_model_cooldown("claude", "claude-fable-5-2", "quota", now=now, ttl_seconds=120.0)
    path = model_marker_path("claude", "claude-fable-5-2")
    assert active_cooldown_result("claude", "claude-fable-5-2", now=now + 60.0) is not None
    assert active_cooldown_result("claude", "claude-fable-5-2", now=now + 121.0) is None
    assert not os.path.exists(path)


def test_an_active_fable_cooldown_blocks_fable_and_leaves_opus_5_6_open(isolated_cooldown_home):
    record_model_cooldown("claude", "claude-fable-5-2", "quota", ttl_seconds=300.0)
    blocked = active_cooldown_result("claude", "fable")
    assert blocked is not None
    assert blocked.status is PreflightStatus.QUOTA_EXHAUSTED
    assert blocked.hint.startswith(COOLDOWN_HINT_PREFIX)
    assert active_cooldown_result("claude", "claude-opus-5-6") is None


@pytest.mark.parametrize("message", [SESSION_LIMIT, DAILY_LIMIT, WEEKLY_LIMIT])
def test_a_session_daily_or_weekly_limit_blocks_every_model_of_the_provider(isolated_cooldown_home, message):
    assert is_account_wide_quota(message)
    assert classify_quota_scope(message) is QuotaScope.PROVIDER

    sync_cooldown_for_result(_quota_exhausted("claude-fable-5-2", message))

    assert read_active_marker(marker_path("claude-agent")) is not None
    assert read_active_marker(model_marker_path("claude-agent", "claude-fable-5-2")) is None
    for model in ("claude-fable-5-2", "claude-opus-5-6", "claude-haiku-4-5"):
        assert active_cooldown_result("claude-agent", model) is not None


def test_a_fable_limit_blocks_only_fable(isolated_cooldown_home):
    assert not is_account_wide_quota(FABLE_LIMIT)
    assert classify_quota_scope(FABLE_LIMIT) is QuotaScope.MODEL

    sync_cooldown_for_result(_quota_exhausted("claude-fable-5-2", FABLE_LIMIT))

    assert read_active_marker(model_marker_path("claude-agent", "claude-fable-5-2")) is not None
    assert read_active_marker(marker_path("claude-agent")) is None
    assert active_cooldown_result("claude-agent", "claude-opus-5-6") is None


def test_run_preflight_probe_files_a_fable_limit_for_fable_and_a_session_limit_for_the_provider(
    isolated_cooldown_home, monkeypatch
):
    monkeypatch.setattr(preflight_cooldown.time, "time", lambda: 1_700_000_000.0)
    fable_runner = _CallRecorder(subprocess.CompletedProcess(args=[], returncode=1, stdout=FABLE_LIMIT, stderr=""))
    fable = run_preflight_probe("claude-agent", "claude-fable-5-2", timeout=5, runner_fn=fable_runner)
    assert fable.status is PreflightStatus.QUOTA_EXHAUSTED
    assert not os.path.exists(marker_path("claude-agent"))
    assert os.path.exists(model_marker_path("claude-agent", "claude-fable-5-2"))

    session_runner = _CallRecorder(subprocess.CompletedProcess(args=[], returncode=1, stdout=SESSION_LIMIT, stderr=""))
    session = run_preflight_probe("claude-agent", "claude-opus-5-6", timeout=5, runner_fn=session_runner)
    assert session.status is PreflightStatus.QUOTA_EXHAUSTED
    assert os.path.exists(marker_path("claude-agent"))
    assert not os.path.exists(model_marker_path("claude-agent", "claude-opus-5-6"))


def test_a_clock_reset_with_a_zone_sets_the_cooldown_ttl():
    five_pm_in_melbourne = datetime(2026, 12, 1, 17, 0, tzinfo=MELBOURNE).timestamp()
    reset_at = datetime(2026, 12, 1, 17, 40, tzinfo=MELBOURNE).timestamp()

    assert parse_cooldown_ttl(SESSION_LIMIT, now=five_pm_in_melbourne) == reset_at - five_pm_in_melbourne == 2400.0
    assert parse_cooldown_ttl(DAILY_LIMIT, now=five_pm_in_melbourne) == MAX_COOLDOWN_SECONDS
    assert parse_cooldown_ttl(ORG_SPEND_LIMIT, now=five_pm_in_melbourne) == MAX_COOLDOWN_SECONDS
    assert parse_cooldown_ttl(FABLE_LIMIT, now=five_pm_in_melbourne) == DEFAULT_COOLDOWN_SECONDS
