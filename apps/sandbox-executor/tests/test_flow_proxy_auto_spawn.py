import argparse
import json
import logging
import shutil
import sys
from collections.abc import Iterator
from types import SimpleNamespace
from typing import Any

import pytest
from sandbox_executor import cli, github_token
from sandbox_executor.cli.commands.flow import _build_flow_context
from sandbox_executor.flow import FlowContext
from sandbox_executor.flow.dispatch import _dispatch_role
from sandbox_executor.flow.review.proxy_env import review_proxy_env
from sandbox_executor.launcher import coherence, containers, proxy_image, sidecar
from sandbox_executor.launcher.coherence import FlowProxyChoice, resolve_flow_proxy_choice

from tests.fake_docker import fake_docker_runs
from tests.sidecar_fixtures import FakeDocker, _completed, clean_sidecar_state, isolate_host_paths

_INTENT = {"slug": "proxy-auto-spawn", "goal": "Spawn a sidecar when the coherence image or CLI is installed"}
_OPT_OUT_VALUES = ("0", "false", "no", "off")
_PROXY_AND_CA_VARIABLES = (
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "http_proxy",
    "https_proxy",
    "SSL_CERT_FILE",
    "NODE_EXTRA_CA_CERTS",
    "REQUESTS_CA_BUNDLE",
)
_COHERENCE_CLI_PATH = "/usr/local/bin/holon-coherence"
_SIDECAR_NETWORK = "holon-net-auto"
_SIDECAR_PROXY_URL = "http://holon-proxy-auto:8080"
_HOST_SIDE_CHILD_TIMEOUT_SECONDS = 30.0
_SPAWN_ONLY = (True, False, False)
_ATTACH_ONLY = (False, False, True)
_ALL_OFF = (False, False, False)
_NO_ROUTING: tuple[list[str], dict[str, str]] = ([], {})


def _refused(*_args: Any, **_kwargs: Any) -> Any:
    raise ConnectionRefusedError("no proxy running")


def _must_not_run(name: str) -> Any:
    def fail(*_args: Any, **_kwargs: Any) -> Any:
        pytest.fail(f"{name} must not run on this path")

    return fail


@pytest.fixture(autouse=True)
def _no_proxy_running_and_no_proxy_environment(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    for name in ("HOLON_TOKEN_REDUCE", "HOLON_PASSIVE_MONITORING", "HOLON_PROXY_URL", *_PROXY_AND_CA_VARIABLES):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("HOLON_PROXY_PORT", "18080")
    monkeypatch.setattr(coherence.socket, "create_connection", _refused)
    yield from clean_sidecar_state()


@pytest.fixture(params=["image", "cli"])
def installed(
    request: pytest.FixtureRequest, real_coherence_install_probe: None, monkeypatch: pytest.MonkeyPatch
) -> str:
    image_ref = proxy_image.LOCAL_COHERENCE_IMAGE if request.param == "image" else None
    monkeypatch.setattr(proxy_image, "local_coherence_image", lambda: image_ref)
    cli_path = _COHERENCE_CLI_PATH if request.param == "cli" else None
    monkeypatch.setattr(shutil, "which", lambda cmd: cli_path if cmd == "holon-coherence" else None)
    return request.param


def _flow_args(token_reduce: bool = False, mitm_web: bool = False) -> argparse.Namespace:
    return argparse.Namespace(
        token_reduce=token_reduce,
        mitm_web=mitm_web,
        target_worktree=".",
        dry_run=False,
        skip_push=False,
        skip_calibrate=False,
        max_review_iterations=None,
        ensemble_size=None,
        allow_overlap=False,
    )


def _proxy_switches(context: Any) -> tuple[bool, bool, bool]:
    return (bool(context.token_reduce), bool(context.mitm_web), bool(context.proxy_attach))


def _default_context() -> FlowContext:
    return FlowContext(intent_data=_INTENT)


def _cli_built_context(token_reduce: bool = False, stored: FlowContext | None = None) -> Any:
    return _build_flow_context(_flow_args(token_reduce), stored, _INTENT, "codex", "gpt")


def _launcher_routing(context: Any) -> tuple[list[str], dict[str, str]]:
    token_reduce, mitm_web, proxy_attach = _proxy_switches(context)
    return sidecar.get_token_reduction_mounts_and_envs(
        token_reduce=token_reduce, mitm_web=mitm_web, proxy_attach=proxy_attach
    )


def test_the_suite_default_ignores_an_image_and_a_cli_on_the_host(monkeypatch):
    monkeypatch.setattr(proxy_image, "local_coherence_image", lambda: proxy_image.LOCAL_COHERENCE_IMAGE)
    monkeypatch.setattr(shutil, "which", lambda cmd: f"/usr/local/bin/{cmd}")

    assert resolve_flow_proxy_choice() == FlowProxyChoice(spawn_sidecar=False, attach_running_proxy=False)
    assert _proxy_switches(_default_context()) == _ALL_OFF


def test_an_installed_coherence_spawns_for_every_role_and_keeps_the_dashboard_off(installed):
    dispatched: list[dict[str, Any]] = []

    def dispatcher(*_args: Any, **kwargs: Any) -> int:
        dispatched.append(kwargs)
        return 0

    context = FlowContext(intent_data=_INTENT, dispatcher=dispatcher)
    assert _proxy_switches(context) == _SPAWN_ONLY
    assert _proxy_switches(_cli_built_context()) == _SPAWN_ONLY

    for role in ("planner", "executor", "reviewer"):
        _dispatch_role(context, role, ["I-1-x/_"])

    forwarded = [(kwargs["token_reduce"], kwargs["mitm_web"], "proxy_attach" in kwargs) for kwargs in dispatched]
    assert forwarded == [(True, False, False)] * 3


@pytest.mark.parametrize("opt_out", _OPT_OUT_VALUES)
def test_an_explicit_opt_out_keeps_an_installed_coherence_from_probing_or_spawning(installed, monkeypatch, opt_out):
    monkeypatch.setenv("HOLON_TOKEN_REDUCE", opt_out)
    monkeypatch.setattr(coherence, "_coherence_installed", _must_not_run("the install probe"))
    monkeypatch.setattr(sidecar, "setup_token_reduction_proxy", _must_not_run("setup_token_reduction_proxy"))

    assert _proxy_switches(_default_context()) == _ALL_OFF
    assert _proxy_switches(_cli_built_context()) == _ALL_OFF
    assert sidecar.get_token_reduction_mounts_and_envs(token_reduce=True) == _NO_ROUTING


@pytest.mark.parametrize("variable", ["HOLON_TOKEN_REDUCE", "HOLON_PASSIVE_MONITORING"])
def test_an_env_opt_in_attaches_before_the_install_probe_is_asked(installed, monkeypatch, variable):
    monkeypatch.setenv(variable, "1")
    monkeypatch.setattr(coherence, "_coherence_installed", _must_not_run("the install probe"))

    assert _proxy_switches(_default_context()) == _ATTACH_ONLY


@pytest.mark.parametrize("failure_type", [RuntimeError, OSError])
def test_an_auto_enabled_spawn_whose_sidecar_fails_continues_on_direct_egress(
    installed, monkeypatch, caplog, failure_type
):
    def failing_setup(*_args: Any, **_kwargs: Any) -> Any:
        raise failure_type("the sidecar never answered")

    monkeypatch.setattr(sidecar, "setup_token_reduction_proxy", failing_setup)
    context = _default_context()
    assert _proxy_switches(context) == _SPAWN_ONLY

    with caplog.at_level(logging.WARNING, logger="sandbox_executor.launcher"):
        routing = _launcher_routing(context)

    assert routing == _NO_ROUTING
    assert "DIRECT egress" in caplog.text
    assert failure_type.__name__ in caplog.text


def test_a_role_container_of_an_auto_enabled_flow_joins_the_sidecar_network_with_the_proxy_environment(
    installed, monkeypatch
):
    docker_only = SimpleNamespace(which=lambda name: "/usr/bin/docker" if name == "docker" else None)
    monkeypatch.setattr(containers, "shutil", docker_only)
    monkeypatch.setattr("sandbox_executor.launcher.mounts.resolve_github_token", lambda: (None, "none"))
    monkeypatch.setattr(cli.git_flow, "sandbox_worktree_mounts", lambda *args, **kwargs: [])
    started_sidecar = (["--network", _SIDECAR_NETWORK], {"HTTP_PROXY": _SIDECAR_PROXY_URL})
    monkeypatch.setattr(sidecar, "setup_token_reduction_proxy", lambda: started_sidecar)
    monkeypatch.setattr(sidecar, "teardown_token_reduction_proxy", lambda: None)
    docker_commands: list[list[str]] = []

    def recorded_docker(cmd: list[str], *_args: Any, **_kwargs: Any) -> SimpleNamespace:
        docker_commands.append(list(cmd))
        return _completed()

    fake_docker_runs(monkeypatch, recorded_docker)
    token_reduce, mitm_web, proxy_attach = _proxy_switches(_default_context())

    exit_code = cli.run_docker_container(
        "planner",
        "holon/agent-pi",
        [],
        agent_id="pi",
        token_reduce=token_reduce,
        mitm_web=mitm_web,
        proxy_attach=proxy_attach,
    )

    assert exit_code == 0
    (role_command,) = docker_commands
    assert role_command[:2] == ["docker", "run"]
    assert role_command[role_command.index("--network") + 1] == _SIDECAR_NETWORK
    assert f"HTTP_PROXY={_SIDECAR_PROXY_URL}" in role_command


def test_a_host_side_child_of_an_auto_enabled_flow_sees_no_proxy_environment_while_no_proxy_answers(installed):
    context = _default_context()
    assert _proxy_switches(context) == _SPAWN_ONLY
    overlay = review_proxy_env(context)
    assert overlay == {}
    print_visible_proxy_variables = (
        f"import json, os; print(json.dumps([name for name in {_PROXY_AND_CA_VARIABLES!r} if name in os.environ]))"
    )

    child = github_token.GhCli(_HOST_SIDE_CHILD_TIMEOUT_SECONDS)(
        [sys.executable, "-c", print_visible_proxy_variables], None, overlay
    )

    assert child.returncode == 0
    assert json.loads(child.stdout) == []


def test_a_cli_only_host_whose_image_cannot_be_pulled_continues_on_direct_egress(
    real_coherence_install_probe, tmp_path, monkeypatch, caplog
):
    isolate_host_paths(tmp_path, monkeypatch)
    host_which = shutil.which

    def coherence_cli_or_host_lookup(cmd: str, *args: Any, **kwargs: Any) -> str | None:
        return _COHERENCE_CLI_PATH if cmd == "holon-coherence" else host_which(cmd, *args, **kwargs)

    # why: the real sidecar setup generates the root CA with the host's openssl, so every other lookup stays real.
    monkeypatch.setattr(shutil, "which", coherence_cli_or_host_lookup)
    pull_denied = _completed(returncode=125, stderr="pull access denied for holon-coherence, repository does not exist")
    fake = FakeDocker(spawn=pull_denied)
    fake_docker_runs(monkeypatch, fake)
    context = _default_context()
    assert _proxy_switches(context) == _SPAWN_ONLY

    with caplog.at_level(logging.WARNING, logger="sandbox_executor.launcher"):
        routing = _launcher_routing(context)

    assert routing == _NO_ROUTING
    assert "DIRECT egress" in caplog.text
    assert "docker rm -f" in fake.joined()


def test_a_resume_keeps_an_auto_enabled_spawn_without_a_dropped_value_warning(installed, caplog):
    stored = _default_context()
    assert _proxy_switches(stored) == _SPAWN_ONLY

    with caplog.at_level(logging.WARNING):
        resumed = _cli_built_context(stored=stored)

    assert resumed is stored
    assert _proxy_switches(resumed) == _SPAWN_ONLY
    assert "stored token_reduce" not in caplog.text


def _resume_log_under_an_opt_out(monkeypatch, caplog, flag_passed: bool) -> str:
    stored = _default_context()
    assert _proxy_switches(stored) == _SPAWN_ONLY
    monkeypatch.setenv("HOLON_TOKEN_REDUCE", "0")

    with caplog.at_level(logging.WARNING):
        resumed = _cli_built_context(token_reduce=flag_passed, stored=stored)

    assert _proxy_switches(resumed) == _ALL_OFF
    return caplog.text


def test_a_resume_under_an_opt_out_without_the_flag_drops_an_auto_enabled_spawn(installed, monkeypatch, caplog):
    resume_log = _resume_log_under_an_opt_out(monkeypatch, caplog, flag_passed=False)

    assert "Resume dropped the stored token_reduce" in resume_log
    assert "opt-out overrides the stored token_reduce" not in resume_log


def test_a_resume_under_an_opt_out_with_the_flag_reports_the_override(installed, monkeypatch, caplog):
    resume_log = _resume_log_under_an_opt_out(monkeypatch, caplog, flag_passed=True)

    assert "opt-out overrides the stored token_reduce" in resume_log
    assert "Resume dropped the stored token_reduce" not in resume_log


def test_a_resume_re_resolves_an_older_checkpoint_that_stored_no_spawn(installed):
    stored = FlowContext(intent_data=_INTENT, token_reduce=False)

    resumed = _cli_built_context(stored=stored)

    assert _proxy_switches(resumed) == _SPAWN_ONLY


def test_a_resume_after_the_image_and_cli_were_removed_drops_the_stored_spawn(caplog):
    stored = FlowContext(intent_data=_INTENT, token_reduce=True)

    with caplog.at_level(logging.WARNING):
        resumed = _cli_built_context(stored=stored)

    assert _proxy_switches(resumed) == _ALL_OFF
    assert "dropped the stored token_reduce" in caplog.text
