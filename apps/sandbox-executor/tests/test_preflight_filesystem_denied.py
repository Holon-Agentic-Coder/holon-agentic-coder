import subprocess

import pytest
from sandbox_executor import preflight
from sandbox_executor.preflight import PreflightStatus, run_preflight_probe
from sandbox_executor.preflight_filesystem_denied import filesystem_denied_hint
from sandbox_executor.preflight_model_error import is_model_error
from sandbox_executor.preflight_outage import connectivity_reason
from sandbox_executor.preflight_output import HINTS, classify_probe_output, matching_statuses

_DENIED_PATH = "/home/holon/.pi/agent/sessions/--home-holon--"
_NODE_MKDIR_TRACE = (
    f"EACCES, mkdir '{_DENIED_PATH}'\n"
    "    at Object.mkdirSync (file:///usr/lib/node_modules/pi/dist/fs.js:12:3)\n"
    "    at main (file:///usr/lib/node_modules/pi/dist/cli.js:44:9)\n"
)
_MODEL_ERROR_LINE = "Error: model not found: m"
_DOCKER_SOCKET_DIAL = "dial unix /var/run/docker.sock: connect: permission denied"
_DOCKER_DAEMON_SOCKET_DENIED = (
    "docker: permission denied while trying to connect to the Docker daemon socket at unix:///var/run/docker.sock: "
    f'Head "http://%2Fvar%2Frun%2Fdocker.sock/_ping": {_DOCKER_SOCKET_DIAL}.'
)
_DOCKER_API_DENIED = (
    "permission denied while trying to connect to the docker API at unix:///var/run/docker.sock: "
    f'Get "http://%2Fvar%2Frun%2Fdocker.sock/v1.47/containers/json": {_DOCKER_SOCKET_DIAL}'
)
_MISSING_CREDENTIAL_LINE = "No API key found for anthropic."
_SECRET = "sk-test-very-secret-value"


@pytest.fixture
def probe_env(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    for name in (
        "HOLON_ROLE",
        "HOLON_IN_SANDBOX",
        "HOLON_SKIP_PREFLIGHT",
        "HOLON_AGENT_SETTINGS",
        "HOLON_LOCAL_LLM",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("HOLON_AGENT_KEY", _SECRET)
    monkeypatch.setattr(preflight, "DEFAULT_RETRY_DELAY_SECONDS", 0.0)
    return tmp_path


def _probe(stderr):
    calls = []

    def runner_fn(cmd, **_kwargs):
        calls.append(cmd)
        return subprocess.CompletedProcess(args=cmd, returncode=1, stdout="", stderr=stderr)

    return run_preflight_probe("pi", "m", timeout=5, runner_fn=runner_fn), calls


@pytest.mark.parametrize(
    "template",
    [
        "EACCES, mkdir '{path}'",
        "Error: EACCES: permission denied, mkdir '{path}'",
        "Error: EPERM: operation not permitted, open '{path}'",
        "Error: EROFS: read-only file system, mkdir '{path}'",
        "PermissionError: [Errno 13] Permission denied: '{path}'",
        "Permission denied: '{path}'",
        "OSError: [Errno 30] Read-only file system: '{path}'",
        "mkdir: cannot create directory '{path}': Permission denied",
        f"mkdir: cannot create directory {chr(0x2018)}{{path}}{chr(0x2019)}: Permission denied",
        "bash: {path}: Permission denied",
        "open {path}: permission denied",
        "/usr/lib/pi/cli.js:44 Error: EACCES: permission denied, mkdir '{path}'",
        "starting pi\nloading settings\nError: EACCES: permission denied, mkdir '{path}'\n    at mkdirSync (node:fs:1)",
        "npm ERR! code EACCES\nnpm ERR! syscall mkdir\nnpm ERR! path {path}\nnpm ERR! errno -13\n"
        "npm ERR! Error: EACCES: permission denied, mkdir '{path}'",
    ],
    ids=[
        "node-bare-eacces",
        "node-eacces",
        "node-eperm",
        "node-erofs",
        "python-errno-13",
        "python-phrase-only",
        "python-errno-30",
        "coreutils",
        "coreutils-typographic-quotes",
        "shell",
        "go",
        "script-path-before-marker",
        "multi-line",
        "npm-pathless-line-first",
    ],
)
def test_hint_names_the_denied_path(template):
    hint = filesystem_denied_hint(template.format(path=_DENIED_PATH))

    assert hint is not None
    assert f"'{_DENIED_PATH}'" in hint
    assert "mounts" in hint
    assert "tmpfs" in hint


@pytest.mark.parametrize(
    "output",
    ["touch: cannot touch 'sessions/x': Read-only file system", "write EACCES"],
    ids=["relative-path", "no-path"],
)
def test_hint_without_a_path_still_points_at_the_mounts(output):
    hint = filesystem_denied_hint(output)

    assert hint is not None
    assert "filesystem permission failure inside" in hint
    assert "mounts" in hint
    assert "tmpfs" in hint


@pytest.mark.parametrize(
    "output",
    [
        "",
        "boom",
        '{"error": {"code": 403, "message": "Permission denied on resource project demo"}}',
        '{"error": {"code": 403, "status": "PERMISSION_DENIED"}}',
        "git@github.com: Permission denied (publickey).",
        _DOCKER_DAEMON_SOCKET_DENIED,
        _DOCKER_API_DENIED,
        _DOCKER_SOCKET_DIAL,
        "POST /v1/messages returned 403: permission denied",
        "permission denied for request POST /v1/messages",
        "Error: kill EPERM",
        "fetch https://example.com/docs failed: operation not permitted",
        f"{_MODEL_ERROR_LINE}\n{_NODE_MKDIR_TRACE}",
        _MISSING_CREDENTIAL_LINE,
    ],
    ids=[
        "empty",
        "unrelated",
        "provider-message",
        "provider-status",
        "git-publickey",
        "docker-daemon-socket",
        "docker-api",
        "docker-socket-dial",
        "request-path-before-phrase",
        "request-path-after-phrase",
        "kill-eperm",
        "https-url",
        "model-error",
        "missing-credential",
    ],
)
def test_output_without_a_filesystem_denial_gets_no_hint(output):
    assert filesystem_denied_hint(output) is None


@pytest.mark.parametrize(
    "path",
    [_DENIED_PATH, "/home/holon/session", "/run/token", "/home/holon/login", "/x/quota"],
)
def test_hint_wording_matches_no_status_or_model_pattern(path):
    hint = filesystem_denied_hint(f"EACCES, mkdir '{path}'")

    assert hint is not None
    assert matching_statuses(hint) == set()
    assert not is_model_error(hint)
    assert "--skip-preflight" not in hint


def test_probe_keeps_unknown_status_and_names_the_denied_path(probe_env):
    result, calls = _probe(_NODE_MKDIR_TRACE)

    assert result.status is PreflightStatus.UNKNOWN
    assert result.exit_code == 1
    assert result.skipped is False
    assert result.hint == filesystem_denied_hint(_NODE_MKDIR_TRACE)
    assert result.hint != HINTS[PreflightStatus.UNKNOWN]
    assert len(calls) == preflight.DEFAULT_MAX_ATTEMPTS
    assert connectivity_reason(result) is None
    report = result.format_report()
    assert "UNKNOWN" in report
    assert f"hint: The probe hit a filesystem permission failure at '{_DENIED_PATH}'" in report


def test_probe_hint_names_a_path_the_excerpt_no_longer_shows(probe_env):
    stack_frames = "".join(f"    at frame{index} (file:///usr/lib/pi/dist/cli.js:{index}:1)\n" for index in range(40))

    result, _calls = _probe(f"EACCES, mkdir '{_DENIED_PATH}'\n{stack_frames}")

    assert _DENIED_PATH not in result.output_excerpt
    assert f"'{_DENIED_PATH}'" in result.hint


def test_probe_hint_never_carries_an_unredacted_secret(probe_env):
    result, _calls = _probe(f"EACCES, mkdir '/home/holon/{_SECRET}/sessions'\n")

    assert result.status is PreflightStatus.UNKNOWN
    assert _SECRET not in result.hint
    assert "mounts" in result.hint


def test_probe_outage_detection_still_reads_the_output(probe_env):
    result, _calls = _probe(f"connect ECONNREFUSED 127.0.0.1:443\n{_NODE_MKDIR_TRACE}")

    assert result.status is PreflightStatus.UNKNOWN
    assert connectivity_reason(result) == "connection refused"


def test_probe_keeps_the_generic_hint_for_other_unknown_failures(probe_env):
    result, calls = _probe("boom")

    assert result.status is PreflightStatus.UNKNOWN
    assert result.hint == HINTS[PreflightStatus.UNKNOWN]
    assert len(calls) == preflight.DEFAULT_MAX_ATTEMPTS


def test_probe_keeps_the_generic_hint_and_single_attempt_for_a_model_error(probe_env):
    result, calls = _probe(f"{_MODEL_ERROR_LINE}\n{_NODE_MKDIR_TRACE}")

    assert result.status is PreflightStatus.UNKNOWN
    assert result.hint == HINTS[PreflightStatus.UNKNOWN]
    assert len(calls) == 1


def test_missing_credential_line_still_classifies_as_not_logged_in():
    assert classify_probe_output(1, _MISSING_CREDENTIAL_LINE) is PreflightStatus.NOT_LOGGED_IN


@pytest.mark.parametrize(
    "stderr",
    [_MISSING_CREDENTIAL_LINE, f"{_MISSING_CREDENTIAL_LINE}\n{_NODE_MKDIR_TRACE}"],
    ids=["credential-only", "credential-then-filesystem-denial"],
)
def test_probe_keeps_not_logged_in_status_and_hint(probe_env, stderr):
    result, calls = _probe(stderr)

    assert result.status is PreflightStatus.NOT_LOGGED_IN
    assert result.exit_code == 1
    assert result.hint == HINTS[PreflightStatus.NOT_LOGGED_IN]
    assert len(calls) == 2
