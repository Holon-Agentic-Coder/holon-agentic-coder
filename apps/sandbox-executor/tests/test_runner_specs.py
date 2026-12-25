import dataclasses
import os
import re
import signal
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from sandbox_executor import agent_defaults, claude_keychain
from sandbox_executor.agent_capabilities import credential_kind
from sandbox_executor.agent_defaults import get_model_capabilities, normalise_model_and_effort
from sandbox_executor.launcher import antigravity_mounts as launcher_antigravity_mounts
from sandbox_executor.launcher import pi_mounts as launcher_pi_mounts
from sandbox_executor.launcher.mounts import get_agent_session_mounts
from sandbox_executor.model_tiers import fallback_ladder, next_fallback_model
from sandbox_executor.runners import RUNNER_SPECS, ModelCapability, SessionMountSpec
from sandbox_executor.runners import antigravity as antigravity_runner
from sandbox_executor.runners import pi as pi_runner
from sandbox_executor.runners.spec import build_declarative_session_mounts

APP_ROOT = Path(__file__).resolve().parent.parent
DOCS = APP_ROOT.parents[1] / "docs"

GENERIC_TAIL = (
    "Please set 'HOLON_AGENT_KEY', mount session credentials, or select a host-local model with "
    "'HOLON_LOCAL_LLM=1' plus a reachable endpoint."
)

EXPECTED_MESSAGES = {
    "antigravity": (
        "Error: Missing required API credentials for agent 'antigravity'.\n"
        "Please set 'HOLON_AGENT_KEY' or mount active session to '/home/holon/.gemini'."
    ),
    "claude": (
        "Error: Missing required credentials for agent 'claude'.\n"
        "Please store a token or API key from 'claude setup-token' in the host's OS keychain "
        f"({claude_keychain.store_commands_text()}), set 'CLAUDE_CODE_OAUTH_TOKEN' (sk-ant-oat...) or "
        "'ANTHROPIC_API_KEY' (sk-ant-api...), or mount a session. 'HOLON_AGENT_KEY' is not used for claude."
    ),
    "pi": "Error: Missing required API credentials for agent 'pi'.\n" + GENERIC_TAIL,
    "codex": (
        "Error: Missing required credentials for agent 'codex'.\n"
        "Please set 'HOLON_AGENT_KEY', set 'HOLON_AGENT_OSS_MODE=true', "
        "or mount active credentials to '/home/holon/.codex'."
    ),
    "opencode": "Error: Missing required API credentials for agent 'opencode'.\n" + GENERIC_TAIL,
}

SESSION_PATHS = [
    ("antigravity", "/home/holon/.gemini/antigravity-cli"),
    ("antigravity", "~/.gemini/antigravity-cli"),
    ("antigravity", "/home/holon/.gemini"),
    ("antigravity", "~/.gemini"),
    ("antigravity", "/home/holon/.config/gcloud"),
    ("antigravity", "~/.config/gcloud"),
    ("antigravity", "~/.holon/sessions/antigravity"),
    ("claude", "/home/holon/.config/claude"),
    ("claude", "~/.config/claude"),
    ("pi", "/home/holon/.pi/agent/models.json"),
    ("pi", "~/.pi/agent/models.json"),
    ("pi", "/home/holon/.config/pi/models.json"),
    ("pi", "~/.config/pi/models.json"),
    ("codex", "/home/holon/.codex"),
    ("codex", "~/.codex"),
]


@pytest.fixture
def existing_paths(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> set[str]:
    for name in list(os.environ):
        monkeypatch.delenv(name)
    monkeypatch.setenv("HOME", str(tmp_path))
    paths: set[str] = set()
    monkeypatch.setattr(os.path, "exists", lambda p: p in paths)
    return paths


def test_registry_keys_match_agent_ids() -> None:
    assert list(RUNNER_SPECS) == ["antigravity", "claude", "pi", "codex", "opencode"]
    for agent_id, spec in RUNNER_SPECS.items():
        assert spec.agent_id == agent_id


def test_spec_lookups_normalise_agent_names() -> None:
    assert credential_kind("claude-agent") == "claude"
    assert fallback_ladder("Agent-Claude") == RUNNER_SPECS["claude"].quota_fallback_ladder
    assert credential_kind("test-agent") == "generic"
    assert fallback_ladder("test-agent") == ()


def test_specs_are_frozen() -> None:
    with pytest.raises(dataclasses.FrozenInstanceError):
        RUNNER_SPECS["claude"].image = "other"  # type: ignore[misc]


@pytest.mark.parametrize("agent_id", list(RUNNER_SPECS))
def test_every_spec_is_hashable(agent_id: str) -> None:
    spec = RUNNER_SPECS[agent_id]
    assert spec.model_capabilities
    assert hash(spec) == hash(dataclasses.replace(spec))
    assert {spec: agent_id}[spec] == agent_id


def test_session_detection_paths_keep_their_membership() -> None:
    assert RUNNER_SPECS["antigravity"].session_detection_paths == (
        "~/.gemini/antigravity-cli",
        "~/.gemini",
        "~/.holon/sessions/antigravity",
        "/home/holon/.gemini/antigravity-cli",
        "/home/holon/.gemini",
    )
    assert RUNNER_SPECS["claude"].session_detection_paths == (
        "~/.config/claude",
        "~/.claude",
        "/home/holon/.config/claude",
    )
    assert RUNNER_SPECS["codex"].session_detection_paths == ("~/.codex", "/home/holon/.codex")


def test_every_spec_image_is_built_by_docker_bake() -> None:
    bake = (APP_ROOT / "docker-bake.hcl").read_text()
    tags = set(re.findall(r'tags\s*=\s*\["([^"]+)"\]', bake))
    missing = sorted(spec.image for spec in RUNNER_SPECS.values() if spec.image not in tags)
    assert not missing, f"images missing from docker-bake.hcl: {missing}"


def test_every_spec_has_a_role_dispatcher_case() -> None:
    dispatcher = (APP_ROOT / "entrypoint" / "role_dispatcher.sh").read_text()
    labels = set(re.findall(r"^\s*([a-z0-9_-]+)\)\s*$", dispatcher, flags=re.MULTILINE))
    missing = sorted(agent_id for agent_id in RUNNER_SPECS if agent_id not in labels)
    assert not missing, f"agents missing from role_dispatcher.sh: {missing}"


def test_importing_runners_does_not_import_defaults_or_runner() -> None:
    code = (
        "import sys, sandbox_executor.runners\n"
        "forbidden = ('sandbox_executor.agent_defaults', 'sandbox_executor.agent_runner')\n"
        "forbidden += ('sandbox_executor.launcher',)\n"
        "leaked = [m for m in forbidden if m in sys.modules]\n"
        "assert not leaked, leaked\n"
    )
    subprocess.run([sys.executable, "-c", code], check=True)


@pytest.mark.parametrize("agent_id", list(EXPECTED_MESSAGES))
def test_missing_credentials_message(agent_id: str, existing_paths: set[str]) -> None:
    assert RUNNER_SPECS[agent_id].check_credentials() == EXPECTED_MESSAGES[agent_id]


@pytest.mark.parametrize("agent_id", ["antigravity", "pi", "codex", "opencode"])
def test_holon_agent_key_passes(agent_id: str, existing_paths: set[str], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOLON_AGENT_KEY", "k")
    assert RUNNER_SPECS[agent_id].check_credentials() is None


@pytest.mark.parametrize("variable", ["CLAUDE_CODE_OAUTH_TOKEN", "ANTHROPIC_API_KEY"])
def test_claude_accepts_its_own_credentials(
    variable: str, existing_paths: set[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(variable, "k")
    assert RUNNER_SPECS["claude"].check_credentials() is None


def test_claude_ignores_holon_agent_key(existing_paths: set[str], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOLON_AGENT_KEY", "k")
    assert RUNNER_SPECS["claude"].check_credentials() == EXPECTED_MESSAGES["claude"]


def test_empty_key_does_not_count(existing_paths: set[str], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOLON_AGENT_KEY", "")
    assert RUNNER_SPECS["opencode"].check_credentials() == EXPECTED_MESSAGES["opencode"]


@pytest.mark.parametrize(("agent_id", "path"), SESSION_PATHS)
def test_session_path_passes(agent_id: str, path: str, existing_paths: set[str]) -> None:
    existing_paths.add(os.path.expanduser(path))
    assert RUNNER_SPECS[agent_id].check_credentials() is None


def test_opencode_has_no_session_directory(existing_paths: set[str]) -> None:
    existing_paths.update(os.path.expanduser(p) for _, p in SESSION_PATHS)
    assert RUNNER_SPECS["opencode"].check_credentials() == EXPECTED_MESSAGES["opencode"]


@pytest.mark.parametrize(("value", "passes"), [("true", True), ("1", True), ("TRUE", False), ("yes", False)])
def test_codex_oss_mode_exemption(
    value: str, passes: bool, existing_paths: set[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOLON_AGENT_OSS_MODE", value)
    expected = None if passes else EXPECTED_MESSAGES["codex"]
    assert RUNNER_SPECS["codex"].check_credentials() == expected


@pytest.mark.parametrize(
    ("env", "passes"),
    [
        ({"HOLON_LOCAL_LLM": "1", "HOLON_LOCAL_BASE_URL": "http://host.docker.internal:11434/v1"}, True),
        ({"HOLON_LOCAL_LLM": "1", "PI_CODING_AGENT_DIR": "/tmp/pi-agent"}, True),
        ({"HOLON_LOCAL_LLM": "1"}, False),
        ({"HOLON_LOCAL_BASE_URL": "http://host.docker.internal:11434/v1"}, False),
    ],
)
def test_pi_local_llm_exemption(
    env: dict[str, str], passes: bool, existing_paths: set[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    expected = None if passes else EXPECTED_MESSAGES["pi"]
    assert RUNNER_SPECS["pi"].check_credentials() == expected


def test_local_llm_exemption_is_pi_only(existing_paths: set[str], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOLON_LOCAL_LLM", "1")
    monkeypatch.setenv("HOLON_LOCAL_BASE_URL", "http://host.docker.internal:11434/v1")
    assert RUNNER_SPECS["opencode"].check_credentials() == EXPECTED_MESSAGES["opencode"]


def test_pi_accepts_models_json_in_pi_coding_agent_dir(
    existing_paths: set[str], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    agent_dir = tmp_path / "pi-agent"
    monkeypatch.setenv("PI_CODING_AGENT_DIR", f" {agent_dir} ")
    assert RUNNER_SPECS["pi"].check_credentials() == EXPECTED_MESSAGES["pi"]
    existing_paths.add(str(agent_dir / "models.json"))
    assert RUNNER_SPECS["pi"].check_credentials() is None


def _stub_agy_models(
    monkeypatch: pytest.MonkeyPatch,
    *,
    binary: str | None = "/usr/bin/agy",
    stdout: str = "",
    returncode: int = 0,
    timeout: bool = False,
) -> SimpleNamespace:
    monkeypatch.setattr(antigravity_runner, "_DISCOVERY_CACHE", [])
    popen_calls: list[list[str]] = []
    killpg_calls: list[tuple[int, int]] = []
    sentinel_pid = 99999

    class _FakeProcess:
        def __init__(self) -> None:
            self.pid = sentinel_pid
            self.returncode = returncode
            self._timed_out = False

        def communicate(self, timeout: float | None = None) -> tuple[str, str]:
            if timeout is not None and not self._timed_out and should_timeout:
                self._timed_out = True
                raise subprocess.TimeoutExpired(["agy", "models"], timeout)
            return stdout, ""

    should_timeout = timeout

    def _fake_popen(cmd: list[str], **_kwargs: object) -> _FakeProcess:
        popen_calls.append(list(cmd))
        return _FakeProcess()

    monkeypatch.setattr(antigravity_runner.shutil, "which", lambda _name: binary)
    monkeypatch.setattr(antigravity_runner.subprocess, "Popen", _fake_popen)
    monkeypatch.setattr(antigravity_runner.os, "killpg", lambda pgid, sig: killpg_calls.append((pgid, sig)))
    return SimpleNamespace(popen_calls=popen_calls, killpg_calls=killpg_calls, sentinel_pid=sentinel_pid)


@pytest.mark.parametrize("agent_id", list(RUNNER_SPECS))
def test_every_spec_discovers_its_declared_models(agent_id: str, monkeypatch: pytest.MonkeyPatch) -> None:
    _stub_agy_models(monkeypatch, binary=None)
    spec = RUNNER_SPECS[agent_id]
    discovered = spec.discovered_models()
    assert discovered
    assert discovered == spec.model_capabilities
    assert {capability.runner for capability in discovered} == {f"{agent_id}-agent"}
    assert spec.default_model in {capability.canonical_model for capability in discovered}


def test_antigravity_discovers_live_agy_models_with_spinner_frames(monkeypatch: pytest.MonkeyPatch) -> None:
    live_stdout = (
        "\r\x1b[2K⠋ Fetching available models...\r\x1b[2Kstale-spinner-token\r\x1b[2K"
        "gemini-4-neon-high             Gemini 4 Neon (High)\r\n"
        "gemini-4-neon-xhigh            Gemini 4 Neon (XHigh)\n"
        "gemini-4-neon-medium           Gemini 4 Neon (Medium)\n"
        "gemini-4-neon-low              Gemini 4 Neon (Low)\n"
        "gemini-4-carbon-medium         Gemini 4 Carbon (Medium)\n"
        "gemini-4-carbon-high           Gemini 4 Carbon (High)\n"
        "gemini-4-carbon-low            Gemini 4 Carbon (Low)\n"
        "gemini-4-hydrogen-high         Gemini 4 Hydrogen (High)\n"
        "gemini-4-hydrogen-xhigh        Gemini 4 Hydrogen (XHigh)\n"
        "gemini-4-hydrogen-medium       Gemini 4 Hydrogen (Medium)\n"
        "gemini-4-hydrogen-low          Gemini 4 Hydrogen (Low)\n"
        "gemini-pro-orchestrator        Orchestrator (Carbon)\n"
    )
    stub = _stub_agy_models(monkeypatch, stdout=live_stdout)
    spec = RUNNER_SPECS["antigravity"]

    discovered = spec.discovered_models()
    by_model = {cap.canonical_model: cap for cap in discovered}

    assert "stale-spinner-token" not in by_model

    assert by_model["gemini-4-neon"].effort_levels == ["low", "medium", "high", "xhigh"]
    assert by_model["gemini-4-neon"].aliases == ["neon"]
    assert by_model["gemini-4-carbon"].effort_levels == ["low", "medium", "high"]
    assert by_model["gemini-4-carbon"].aliases == ["carbon"]
    assert by_model["gemini-4-hydrogen"].effort_levels == ["low", "medium", "high", "xhigh"]
    assert by_model["gemini-4-hydrogen"].aliases == ["hydrogen"]
    assert by_model["gemini-pro-orchestrator"].effort_levels == []
    assert spec.default_model == "gemini-3.8-flash-medium"
    assert {"gemini-3.8-flash", "gemini-3.8-flash-medium", "gemini-3.8-flash-high"}.issubset(by_model)

    assert spec.discovered_models() == discovered
    assert stub.popen_calls == [["agy", "models"]]


def test_antigravity_discovery_falls_back_on_missing_binary_and_nonzero_exit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    spec = RUNNER_SPECS["antigravity"]
    missing_stub = _stub_agy_models(monkeypatch, binary=None)
    assert spec.discovered_models() == spec.model_capabilities
    assert missing_stub.popen_calls == []

    failed_stub = _stub_agy_models(monkeypatch, stdout="error", returncode=1)
    assert spec.discovered_models() == spec.model_capabilities
    assert failed_stub.popen_calls == [["agy", "models"]]


def test_antigravity_discovery_timeout_kills_process_group_and_falls_back(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    spec = RUNNER_SPECS["antigravity"]
    stub = _stub_agy_models(monkeypatch, timeout=True)
    assert spec.discovered_models() == spec.model_capabilities
    assert stub.killpg_calls == [(stub.sentinel_pid, signal.SIGKILL)]


def test_importing_agent_defaults_and_models_cli_does_not_invoke_agy() -> None:
    code = (
        "import subprocess\n"
        "def _boom(*args, **kwargs):\n"
        "    raise AssertionError(f'unexpected subprocess call: {args}')\n"
        "subprocess.Popen = _boom\n"
        "import sandbox_executor.agent_defaults\n"
        "import sandbox_executor.cli.commands.models\n"
    )
    subprocess.run([sys.executable, "-c", code], check=True)


def test_get_model_capabilities_is_lazy_and_preserves_runner_capabilities_getattr(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stub = _stub_agy_models(monkeypatch, stdout="gemini-4-neon-high Gemini 4 Neon (High)\n")
    assert get_model_capabilities("claude")
    assert get_model_capabilities("local")
    assert stub.popen_calls == []

    all_caps = agent_defaults.RUNNER_CAPABILITIES
    assert isinstance(all_caps, tuple)
    assert all_caps[-1].canonical_model == "local-model"
    assert stub.popen_calls == [["agy", "models"]]
    with pytest.raises(AttributeError):
        _ = agent_defaults.NON_EXISTENT_CAPABILITY_ATTR


def test_model_discovery_hook_replaces_declared_capabilities() -> None:
    codex = RUNNER_SPECS["codex"]
    extra = ModelCapability(
        runner="codex-agent",
        canonical_model="discovered-model",
        aliases=[],
        effort_levels=[],
        fallback_tier="Secondary (Cloud/CLI)",
    )
    hooked = dataclasses.replace(codex, model_discovery_hook=lambda spec: (*spec.model_capabilities, extra))
    assert hooked.discovered_models() == (*codex.model_capabilities, extra)
    assert codex.discovered_models() == codex.model_capabilities


@pytest.mark.parametrize(
    ("canonical", "effort", "expected"),
    [
        ("gemini-3.8-flash", None, ("gemini-3.8-flash", None)),
        ("gemini-3.8-flash", "high", ("gemini-3.8-flash-high", "high")),
        ("gemini-3.8-flash-medium", None, ("gemini-3.8-flash-medium", "medium")),
        ("gemini-3.8-flash-medium", " LOW ", ("gemini-3.8-flash-low", "low")),
        ("gemini-3.8-flash-high", "unknown", ("gemini-3.8-flash-high", "high")),
        ("gemini-4-neon", None, ("gemini-4-neon", None)),
        ("gemini-4-neon", "   ", ("gemini-4-neon", None)),
        ("gemini-4-neon", "xhigh", ("gemini-4-neon-xhigh", "xhigh")),
        ("gemini-4-neon-high", None, ("gemini-4-neon-high", "high")),
        ("gemini-4-neon-xhigh", None, ("gemini-4-neon-xhigh", "xhigh")),
        ("gemini-4-neon-xhigh", "low", ("gemini-4-neon-low", "low")),
        ("gemini-4-carbon", None, ("gemini-4-carbon", None)),
        ("gemini-4-hydrogen", "high", ("gemini-4-hydrogen-high", "high")),
    ],
)
def test_antigravity_spec_coordinates_model_and_effort(
    canonical: str, effort: str | None, expected: tuple[str, str | None]
) -> None:
    assert RUNNER_SPECS["antigravity"].normalize_model(canonical, effort) == expected


@pytest.mark.parametrize("agent_id", ["claude", "pi", "codex", "opencode"])
def test_runners_without_a_normalizer_drop_the_effort(agent_id: str) -> None:
    spec = RUNNER_SPECS[agent_id]
    assert spec.model_normalizer is None
    assert spec.normalize_model(spec.default_model, "high") == (spec.default_model, None)


def test_declarative_session_mounts_honour_access_mode_and_tmpfs_options(
    existing_paths: set[str], tmp_path: Path
) -> None:
    home = str(tmp_path)
    present = os.path.join(home, ".present")
    existing_paths.add(present)
    mount_specs = (
        SessionMountSpec(
            ".present",
            "/container/present",
            writable_tmpfs_subdirs=("log",),
            read_only=False,
            tmpfs_options="mode=0700",
        ),
        SessionMountSpec(".absent", "/container/absent"),
    )
    assert build_declarative_session_mounts(home, mount_specs) == [
        "-v",
        f"{present}:/container/present:rw",
        "--tmpfs",
        "/container/present/log:mode=0700",
    ]


def test_claude_spec_mounts_its_session_read_only(existing_paths: set[str], tmp_path: Path) -> None:
    home = str(tmp_path)
    session = os.path.join(home, ".config/claude")
    assert RUNNER_SPECS["claude"].build_session_mounts(home) == []
    existing_paths.add(session)
    assert RUNNER_SPECS["claude"].build_session_mounts(home) == ["-v", f"{session}:/home/holon/.config/claude:ro"]


def test_codex_spec_mounts_its_session_with_writable_log_and_cache(existing_paths: set[str], tmp_path: Path) -> None:
    home = str(tmp_path)
    session = os.path.join(home, ".codex")
    assert RUNNER_SPECS["codex"].build_session_mounts(home) == []
    existing_paths.add(session)
    assert RUNNER_SPECS["codex"].build_session_mounts(home) == [
        "-v",
        f"{session}:/home/holon/.codex:ro",
        "--tmpfs",
        "/home/holon/.codex/log:uid=1000,gid=1000",
        "--tmpfs",
        "/home/holon/.codex/cache:uid=1000,gid=1000",
    ]


def test_opencode_spec_mounts_nothing(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(os.path, "exists", lambda p: True)
    assert RUNNER_SPECS["opencode"].build_session_mounts(str(tmp_path)) == []


def test_pi_spec_mounts_models_json_unless_local_llm_is_requested(
    existing_paths: set[str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = str(tmp_path)
    models_json = os.path.join(home, ".pi", "agent", "models.json")
    existing_paths.add(models_json)
    mounts = RUNNER_SPECS["pi"].build_session_mounts(home)
    assert mounts == pi_runner.get_pi_mounts(home)
    assert mounts[-2:] == ["-v", f"{models_json}:/home/holon/.pi/agent/models.json:ro"]
    monkeypatch.setenv("HOLON_LOCAL_LLM", "1")
    assert RUNNER_SPECS["pi"].build_session_mounts(home) == []


def test_antigravity_spec_prefers_the_dedicated_session_directory(
    existing_paths: set[str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    antigravity = RUNNER_SPECS["antigravity"]
    home = str(tmp_path)
    dedicated = os.path.join(home, ".holon", "sessions", "antigravity")
    host_cli = os.path.join(home, ".gemini", "antigravity-cli")
    existing_paths.update({dedicated, host_cli})
    assert antigravity.build_session_mounts(home) == antigravity_runner.antigravity_session_mounts(dedicated)

    overridden = os.path.join(home, "custom-session")
    existing_paths.add(overridden)
    monkeypatch.setenv("HOLON_ANTIGRAVITY_SESSION_DIR", overridden)
    assert antigravity.build_session_mounts(home) == antigravity_runner.antigravity_session_mounts(overridden)


def test_antigravity_spec_falls_back_to_the_host_cli_directory(
    existing_paths: set[str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = str(tmp_path)
    host_cli = os.path.join(home, ".gemini", "antigravity-cli")
    monkeypatch.setenv("HOLON_AGENT_KEY", "not-a-real-key")
    assert RUNNER_SPECS["antigravity"].build_session_mounts(home) == []
    existing_paths.add(host_cli)
    assert RUNNER_SPECS["antigravity"].build_session_mounts(home) == [
        "-v",
        f"{host_cli}:/home/holon/.gemini/antigravity-cli:ro",
        *(part for tmpfs in antigravity_runner.ANTIGRAVITY_WRITABLE_TMPFS for part in ("--tmpfs", tmpfs)),
    ]


def test_launcher_session_mounts_follow_the_registered_spec(
    existing_paths: set[str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    session = os.path.join(str(tmp_path), ".opencode")
    existing_paths.add(session)
    assert get_agent_session_mounts("opencode-agent") == []
    with_session_mount = dataclasses.replace(
        RUNNER_SPECS["opencode"],
        session_mount_specs=(SessionMountSpec(".opencode", "/home/holon/.opencode"),),
    )
    monkeypatch.setitem(RUNNER_SPECS, "opencode", with_session_mount)
    assert get_agent_session_mounts("opencode-agent") == ["-v", f"{session}:/home/holon/.opencode:ro"]
    assert get_agent_session_mounts("unregistered-agent") == []


def test_launcher_mount_modules_reexport_the_runner_objects() -> None:
    assert launcher_antigravity_mounts.ANTIGRAVITY_WRITABLE_TMPFS is antigravity_runner.ANTIGRAVITY_WRITABLE_TMPFS
    assert launcher_antigravity_mounts.antigravity_session_mounts is antigravity_runner.antigravity_session_mounts
    assert launcher_pi_mounts.CONTAINER_HOME is pi_runner.CONTAINER_HOME
    assert launcher_pi_mounts.OWNED_TMPFS_OPTIONS is pi_runner.OWNED_TMPFS_OPTIONS
    assert launcher_pi_mounts.get_pi_mounts is pi_runner.get_pi_mounts


CLAUDE_LADDER = ("claude-fable-5-2", "claude-opus-5-6", "claude-opus-5-5", "claude-sonnet-4-6", "claude-haiku-4-5")
ANTIGRAVITY_LADDER = ("gemini-4-neon", "gemini-4-carbon", "gemini-4-hydrogen")
AGY_1_5_23_MODELS_LISTING = (
    "\r\x1b[2K⠋ Fetching available models...\r\x1b[2K"
    "gemini-4-neon-high             Gemini 4 Neon (High)\r\n"
    "gemini-4-neon-xhigh            Gemini 4 Neon (XHigh)\n"
    "gemini-4-neon-medium           Gemini 4 Neon (Medium)\n"
    "gemini-4-neon-low              Gemini 4 Neon (Low)\n"
    "gemini-4-carbon-medium         Gemini 4 Carbon (Medium)\n"
    "gemini-4-carbon-high           Gemini 4 Carbon (High)\n"
    "gemini-4-carbon-low            Gemini 4 Carbon (Low)\n"
    "gemini-4-hydrogen-high         Gemini 4 Hydrogen (High)\n"
    "gemini-4-hydrogen-xhigh        Gemini 4 Hydrogen (XHigh)\n"
    "gemini-4-hydrogen-medium       Gemini 4 Hydrogen (Medium)\n"
    "gemini-4-hydrogen-low          Gemini 4 Hydrogen (Low)\n"
)


def test_quota_fallback_ladders_are_declared_on_the_claude_and_antigravity_specs() -> None:
    assert RUNNER_SPECS["claude"].quota_fallback_ladder == CLAUDE_LADDER
    assert RUNNER_SPECS["antigravity"].quota_fallback_ladder == ANTIGRAVITY_LADDER
    assert fallback_ladder("claude-agent") == CLAUDE_LADDER
    assert fallback_ladder("antigravity-agent") == ANTIGRAVITY_LADDER
    assert fallback_ladder("unknown-agent") == ()


@pytest.mark.parametrize("agent_id", ["pi", "codex", "opencode"])
def test_other_runners_declare_no_quota_fallback_ladder(agent_id: str) -> None:
    assert RUNNER_SPECS[agent_id].quota_fallback_ladder == ()


@pytest.mark.parametrize(
    ("runner", "rung"),
    [("claude-agent", rung) for rung in CLAUDE_LADDER] + [("antigravity-agent", rung) for rung in ANTIGRAVITY_LADDER],
)
def test_every_ladder_rung_normalises_to_itself(runner: str, rung: str) -> None:
    assert normalise_model_and_effort(runner, rung)[0] == rung


def test_every_claude_ladder_rung_is_a_canonical_capability() -> None:
    canonical = {cap.canonical_model for cap in RUNNER_SPECS["claude"].model_capabilities}
    assert set(CLAUDE_LADDER) <= canonical


def test_claude_declares_opus_5_6_before_opus_5_5_and_only_the_newer_holds_the_aliases() -> None:
    declared = [(cap.canonical_model, cap.aliases) for cap in RUNNER_SPECS["claude"].model_capabilities]
    newer_opus = declared.index(("claude-opus-5-6", ["opus", "claude-opus"]))
    assert declared[newer_opus + 1] == ("claude-opus-5-5", [])
    assert RUNNER_SPECS["claude"].default_model == "claude-opus-5-5"


def _backticked(text: str) -> list[str]:
    return re.findall(r"`([^`]+)`", text)


def _documented_quota_ladders() -> dict[str, tuple[str, ...]]:
    lines = (DOCS / "budgets.md").read_text(encoding="utf-8").splitlines()
    header = next(index for index, line in enumerate(lines) if "ladder, highest first" in line)
    ladders: dict[str, tuple[str, ...]] = {}
    for line in lines[header + 2 :]:
        if not line.startswith("|"):
            break
        runner_cell, ladder_cell = line.strip("|").split("|")
        [runner] = _backticked(runner_cell)
        ladders[runner] = tuple(_backticked(ladder_cell))
    return ladders


def test_the_budgets_doc_lists_every_declared_quota_ladder_in_order() -> None:
    declared = {
        runner: spec.quota_fallback_ladder for runner, spec in RUNNER_SPECS.items() if spec.quota_fallback_ladder
    }
    assert _documented_quota_ladders() == declared
    assert _documented_quota_ladders()["claude"] == CLAUDE_LADDER


def test_the_agents_doc_names_every_declared_claude_model_and_the_opus_alias_target() -> None:
    text = " ".join((DOCS / "agents.md").read_text(encoding="utf-8").split())
    capabilities = RUNNER_SPECS["claude"].model_capabilities
    declared_table_sentence = text.split("it falls back to its declared table:")[1].split(". ")[0]
    assert _backticked(declared_table_sentence) == [cap.canonical_model for cap in capabilities]
    [opus_target] = [cap.canonical_model for cap in capabilities if "opus" in cap.aliases]
    assert opus_target == "claude-opus-5-6"
    assert f"`opus` or `claude-opus` -> `{opus_target}`" in text
    assert "`claude-opus-5-5` stays a declared model without an alias" in text


def test_next_fallback_model_walks_the_ladder(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(antigravity_runner, "_DISCOVERY_CACHE", [()])
    assert next_fallback_model("claude-agent", "claude-fable-5-2") == "claude-opus-5-6"
    assert next_fallback_model("claude-agent", "opus") == "claude-opus-5-5"
    assert next_fallback_model("claude-agent", "claude-opus-5-6") == "claude-opus-5-5"
    assert next_fallback_model("claude-agent", "claude-opus-5-5") == "claude-sonnet-4-6"
    assert next_fallback_model("antigravity-agent", "gemini-4-carbon") == "gemini-4-hydrogen"
    assert next_fallback_model("antigravity-agent", "gemini-4-argon") is None


def test_antigravity_reports_the_model_bases_agy_listed(monkeypatch: pytest.MonkeyPatch) -> None:
    _stub_agy_models(monkeypatch, stdout=AGY_1_5_23_MODELS_LISTING)
    assert RUNNER_SPECS["antigravity"].reported_model_bases() == frozenset(ANTIGRAVITY_LADDER)


def test_antigravity_reports_no_model_bases_when_agy_is_unavailable(monkeypatch: pytest.MonkeyPatch) -> None:
    _stub_agy_models(monkeypatch, binary=None)
    monkeypatch.setattr(antigravity_runner, "_run_agy_models_output", lambda: None)
    assert RUNNER_SPECS["antigravity"].reported_model_bases() == frozenset()


@pytest.mark.parametrize("agent_id", ["claude", "pi", "codex", "opencode"])
def test_runners_without_model_listing_report_no_model_bases(agent_id: str) -> None:
    assert RUNNER_SPECS[agent_id].reported_model_bases() == frozenset()


def test_next_fallback_model_skips_unavailable_rungs() -> None:
    assert next_fallback_model("claude-agent", "claude-opus-5-5", is_available=lambda m: m != "claude-sonnet-4-6") == (
        "claude-haiku-4-5"
    )
    assert next_fallback_model("claude-agent", "claude-opus-5-5", is_available=lambda m: False) is None


def test_next_fallback_model_stops_at_the_last_rung_and_off_ladder(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(antigravity_runner, "_DISCOVERY_CACHE", [()])
    assert next_fallback_model("claude-agent", "claude-haiku-4-5") is None
    assert next_fallback_model("antigravity-agent", "gemini-3.8-flash-medium") is None
    assert next_fallback_model("pi-agent", "local-model") is None


def test_antigravity_static_spec_declares_gemini_4_argon_without_effort() -> None:
    by_model = {cap.canonical_model: cap for cap in antigravity_runner.SPEC.model_capabilities}
    argon = by_model["gemini-4-argon"]
    assert argon.aliases == ["argon"]
    assert argon.effort_levels == []


@pytest.mark.parametrize(
    ("model", "effort", "expected"),
    [
        ("gemini-4-argon", "medium", False),
        ("argon", "medium", False),
        ("gemini-pro-orchestrator", "medium", False),
        ("gemini-4-carbon", "xhigh", False),
        ("gemini-4-carbon", "medium", True),
        ("gemini-4-neon", "xhigh", True),
        ("gemini-4-neon-high", "medium", True),
        ("eval-model", "medium", True),
        ("test-model", "medium", True),
        ("eval-model", "", False),
        ("test-model", None, False),
    ],
)
def test_antigravity_supports_effort_checks_capabilities(
    monkeypatch: pytest.MonkeyPatch,
    model: str,
    effort: str | None,
    expected: bool,
) -> None:
    _stub_agy_models(
        monkeypatch,
        stdout="gemini-pro-orchestrator        Orchestrator (Carbon)\n",
    )
    assert antigravity_runner.supports_effort(model, effort) is expected


@pytest.mark.parametrize(
    ("canonical", "effort"),
    [
        ("gemini-4-argon", "medium"),
        ("gemini-pro-orchestrator", "high"),
    ],
)
def test_antigravity_normalizer_omits_effort_suffix_for_zero_effort_models(
    monkeypatch: pytest.MonkeyPatch,
    canonical: str,
    effort: str,
) -> None:
    _stub_agy_models(
        monkeypatch,
        stdout="gemini-pro-orchestrator        Orchestrator (Carbon)\n",
    )
    assert RUNNER_SPECS["antigravity"].normalize_model(canonical, effort) == (canonical, None)
