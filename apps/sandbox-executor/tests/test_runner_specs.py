import dataclasses
import functools
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest
from sandbox_executor import claude_keychain
from sandbox_executor.agent_defaults import is_valid_model_for_runner, normalise_model_and_effort
from sandbox_executor.launcher import antigravity_mounts as launcher_antigravity_mounts
from sandbox_executor.launcher import pi_mounts as launcher_pi_mounts
from sandbox_executor.launcher.mounts import get_agent_session_mounts
from sandbox_executor.model_tiers import fallback_ladder, next_fallback_model
from sandbox_executor.runners import RUNNER_SPECS, ModelCapability, SessionMountSpec, runner_spec_for
from sandbox_executor.runners import antigravity as antigravity_runner
from sandbox_executor.runners import pi as pi_runner
from sandbox_executor.runners.spec import build_declarative_session_mounts

APP_ROOT = Path(__file__).resolve().parent.parent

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


def test_runner_spec_for_normalises_agent_names() -> None:
    assert runner_spec_for("claude-agent") is RUNNER_SPECS["claude"]
    assert runner_spec_for("Agent-Pi") is RUNNER_SPECS["pi"]
    assert runner_spec_for("test-agent") is None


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


@pytest.fixture
def no_agy(monkeypatch: pytest.MonkeyPatch) -> None:
    # why: RUNNER_CAPABILITIES was built from the shared cache at import, so clearing it would let later tests diverge.
    fresh_cache = functools.cache(antigravity_runner._agy_listed_models.__wrapped__)
    monkeypatch.setattr(antigravity_runner, "_agy_listed_models", fresh_cache)
    monkeypatch.setattr(antigravity_runner.shutil, "which", lambda name: None)


class _FakeAgyProcess:
    def __init__(self, outcome: BaseException | tuple[int, str]) -> None:
        self.pid = -1
        self.returncode: int | None = None
        self.killed = False
        self._outcome = outcome

    def __enter__(self) -> "_FakeAgyProcess":
        return self

    def __exit__(self, *exc_info: object) -> None:
        return None

    def communicate(self, timeout: float | None = None) -> tuple[str, None]:
        if isinstance(self._outcome, BaseException):
            raise self._outcome
        self.returncode, stdout = self._outcome
        return stdout, None

    def kill(self) -> None:
        self.killed = True

    def wait(self) -> int:
        return -9


def _stub_agy_models(monkeypatch: pytest.MonkeyPatch, popen) -> None:
    monkeypatch.setattr(antigravity_runner.shutil, "which", lambda name: "/usr/bin/agy")
    monkeypatch.setattr(antigravity_runner, "_check_credentials", lambda spec: None)
    monkeypatch.setattr(antigravity_runner.subprocess, "Popen", popen)


@pytest.mark.parametrize("agent_id", list(RUNNER_SPECS))
@pytest.mark.usefixtures("no_agy")
def test_every_spec_discovers_its_declared_models(agent_id: str) -> None:
    spec = RUNNER_SPECS[agent_id]
    discovered = spec.discovered_models()
    assert discovered
    assert discovered == spec.model_capabilities
    assert {capability.runner for capability in discovered} == {f"{agent_id}-agent"}
    assert spec.default_model in {capability.canonical_model for capability in discovered}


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
        ("gemini-4-neon-high", "LOW ", ("gemini-4-neon-low", "low")),
        ("gemini-4-neon", "max", ("gemini-4-neon", None)),
        ("gemini-4-neon-medium", None, ("gemini-4-neon-medium", "medium")),
        ("gemini-4-carbon", "high", ("gemini-4-carbon-high", "high")),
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


CLAUDE_LADDER = ("claude-fable-5-2", "claude-opus-5-5", "claude-sonnet-4-6", "claude-haiku-4-5")
ANTIGRAVITY_LADDER = ("gemini-4-neon", "gemini-4-argon", "gemini-4-hydrogen", "gemini-3.8-flash")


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


def test_next_fallback_model_walks_the_ladder() -> None:
    assert next_fallback_model("claude-agent", "claude-fable-5-2") == "claude-opus-5-5"
    assert next_fallback_model("claude-agent", "opus") == "claude-sonnet-4-6"
    assert next_fallback_model("antigravity-agent", "gemini-4-argon") == "gemini-4-hydrogen"


def test_next_fallback_model_skips_unavailable_rungs() -> None:
    assert next_fallback_model("claude-agent", "claude-opus-5-5", is_available=lambda m: m != "claude-sonnet-4-6") == (
        "claude-haiku-4-5"
    )
    assert next_fallback_model("claude-agent", "claude-opus-5-5", is_available=lambda m: False) is None


def test_next_fallback_model_stops_at_the_last_rung_and_off_ladder() -> None:
    assert next_fallback_model("claude-agent", "claude-haiku-4-5") is None
    assert next_fallback_model("antigravity-agent", "gemini-3.8-flash-medium") is None
    assert next_fallback_model("pi-agent", "local-model") is None


@pytest.mark.usefixtures("no_agy")
def test_antigravity_fallback_covers_gemini_4_and_legacy_flash_models() -> None:
    canonical = {cap.canonical_model for cap in RUNNER_SPECS["antigravity"].discovered_models()}
    assert {
        "gemini-3.8-flash",
        "gemini-3.8-flash-medium",
        "gemini-3.8-flash-high",
        "gemini-4-neon",
        "gemini-4-argon",
        "gemini-4-carbon",
        "gemini-4-hydrogen",
    } <= canonical
    assert set(ANTIGRAVITY_LADDER) <= canonical


@pytest.mark.parametrize(
    ("model", "expected"),
    [
        ("neon", ("gemini-4-neon", None)),
        ("carbon", ("gemini-4-carbon", None)),
        ("hydrogen", ("gemini-4-hydrogen", None)),
        ("gemini-4-neon-high", ("gemini-4-neon-high", "high")),
    ],
)
def test_antigravity_resolves_gemini_4_aliases_without_inventing_effort(
    model: str, expected: tuple[str, str | None]
) -> None:
    assert normalise_model_and_effort("antigravity", model) == expected


@pytest.mark.parametrize(
    "model", ["gemini-4-neon", "gemini-4-neon-high", "gemini-4-carbon-low", "gemini-4-hydrogen", "neon"]
)
def test_antigravity_accepts_gemini_4_models(model: str) -> None:
    assert is_valid_model_for_runner("antigravity-agent", model)


@pytest.mark.usefixtures("no_agy")
def test_antigravity_discovery_adds_listed_gemini_models(monkeypatch: pytest.MonkeyPatch) -> None:
    listing = (
        "MODEL  DESCRIPTION\ngemini-4-neon  default\ngemini-4-neon-pro-high  new\ngemini-4-neon-pro  new\n"
        "warning: gemini-x is slow\n\n"
    )
    calls: list[list[str]] = []

    def popen(cmd: list[str], **kwargs: object) -> _FakeAgyProcess:
        calls.append(cmd)
        assert kwargs["stdin"] is subprocess.DEVNULL
        assert kwargs["start_new_session"] is True
        return _FakeAgyProcess((0, listing))

    _stub_agy_models(monkeypatch, popen)
    spec = RUNNER_SPECS["antigravity"]
    discovered = spec.discovered_models()
    assert discovered[: len(spec.model_capabilities)] == spec.model_capabilities
    assert [cap.canonical_model for cap in discovered[len(spec.model_capabilities) :]] == ["gemini-4-neon-pro"]
    spec.discovered_models()
    assert calls == [["agy", "models"]]


@pytest.mark.parametrize(
    "outcome",
    [
        subprocess.TimeoutExpired(["agy", "models"], 5),
        (1, "gemini-4-neon-pro\n"),
    ],
)
@pytest.mark.usefixtures("no_agy")
def test_antigravity_discovery_falls_back_when_agy_fails(
    monkeypatch: pytest.MonkeyPatch, outcome: BaseException | tuple[int, str]
) -> None:
    _stub_agy_models(monkeypatch, lambda cmd, **kwargs: _FakeAgyProcess(outcome))
    spec = RUNNER_SPECS["antigravity"]
    assert spec.discovered_models() == spec.model_capabilities


@pytest.mark.usefixtures("no_agy")
def test_antigravity_discovery_falls_back_when_agy_cannot_start(monkeypatch: pytest.MonkeyPatch) -> None:
    def popen(cmd: list[str], **kwargs: object) -> _FakeAgyProcess:
        raise OSError("agy vanished")

    _stub_agy_models(monkeypatch, popen)
    spec = RUNNER_SPECS["antigravity"]
    assert spec.discovered_models() == spec.model_capabilities


@pytest.mark.usefixtures("no_agy")
def test_antigravity_discovery_kills_the_agy_process_group_on_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    process = _FakeAgyProcess(subprocess.TimeoutExpired(["agy", "models"], 5))
    process.pid = 4242
    killed_groups: list[tuple[int, int]] = []
    _stub_agy_models(monkeypatch, lambda cmd, **kwargs: process)
    monkeypatch.setattr(antigravity_runner.os, "killpg", lambda pgid, sig: killed_groups.append((pgid, sig)))
    spec = RUNNER_SPECS["antigravity"]
    assert spec.discovered_models() == spec.model_capabilities
    assert killed_groups == [(4242, antigravity_runner.signal.SIGKILL)]


@pytest.mark.usefixtures("no_agy")
def test_antigravity_discovery_never_spawns_agy_without_credentials(monkeypatch: pytest.MonkeyPatch) -> None:
    def popen(cmd: list[str], **kwargs: object) -> _FakeAgyProcess:
        raise AssertionError("agy models must not run without antigravity credentials")

    _stub_agy_models(monkeypatch, popen)
    monkeypatch.setattr(antigravity_runner, "_check_credentials", lambda spec: "Error: missing credentials")
    spec = RUNNER_SPECS["antigravity"]
    assert spec.discovered_models() == spec.model_capabilities


@pytest.mark.usefixtures("no_agy")
def test_antigravity_discovery_is_stable_when_credentials_vanish_later(monkeypatch: pytest.MonkeyPatch) -> None:
    _stub_agy_models(monkeypatch, lambda cmd, **kwargs: _FakeAgyProcess((0, "gemini-4-neon-pro\n")))
    spec = RUNNER_SPECS["antigravity"]
    first = spec.discovered_models()
    monkeypatch.setattr(antigravity_runner, "_check_credentials", lambda spec: "Error: missing credentials")
    assert spec.discovered_models() == first
    assert first[-1].canonical_model == "gemini-4-neon-pro"
