import argparse
import contextlib
import functools
import io
import itertools
import logging
import os
import random
import re
import shutil
import socket
import subprocess
import tempfile
import urllib.error
from collections.abc import Callable, Iterator
from urllib.parse import urlsplit

import pytest
from sandbox_executor import cli, doctor_setup, local_llm, local_llm_container, local_llm_health
from sandbox_executor.cli import doctor as cli_doctor
from sandbox_executor.launcher import proxy_readiness, root_ca

from tests import seeded_secrets
from tests.doctor_replay import replayed_configuration_section, replayed_direct_report, replayed_environment_report
from tests.url_redaction_matrix import DOCTOR_ARGS, HEALTH_TIGHT_BYTES, probe_stand_in

FRAGMENT_LEN = 4
# why: no message the code builds holds these letters, so a 4-character match is a real leak
_LETTERS = "FGJQVZ"
_DIGITS = "2347"

PREFIXES = {"schemeless": "", "scheme-relative": "//", "http": "http://", "https": "https://", "socks5": "socks5://"}
HOSTS = {
    "loopback-port": "localhost:8081",
    "ipv4": "127.0.0.1",
    "ipv6": "[::1]:8081",
    "empty-host": "",
    "port-out-of-range": "localhost:99999",
    "port-not-digits": "localhost:x1",
}
SUFFIXES = {"none": "", "path": "/v1", "double-slash-path": "//v1"}
USERINFO = {"user-password": "alice:{c}", "token-only": "{c}"}


def _drawn(rng: random.Random, n: int = 12, alphabet: str = _LETTERS, first: str = "") -> str:
    head = rng.choice(first) if first else ""
    return head + "".join(rng.choice(alphabet) for _ in range(n - len(head)))


# why: the first digit keeps every head of 5 digits or fewer inside the valid port range
_digit_head = functools.partial(_drawn, alphabet=_DIGITS, first="234")


def _credential_shapes() -> dict[str, Callable[[random.Random], str]]:
    shapes: dict[str, Callable[[random.Random], str]] = {
        "plain": _drawn,
        "double-slash": lambda rng: _drawn(rng, 6) + "//" + _drawn(rng, 6),
        "percent-encoded": lambda rng: _drawn(rng, 6) + "%2F" + _drawn(rng, 6),
    }
    for n in range(1, 8):
        for name, delim in (("slash", "/"), ("query", "?"), ("fragment", "#"), ("colon", ":")):
            shapes[f"digits{n}-{name}"] = lambda rng, n=n, d=delim: _digit_head(rng, n) + d + _drawn(rng)
    return shapes


def matrix(rng: random.Random) -> Iterator[tuple[str, str, str]]:
    for p_id, prefix in PREFIXES.items():
        for u_id, userinfo in USERINFO.items():
            for c_id, make in _credential_shapes().items():
                for h_id, host in HOSTS.items():
                    for s_id, suffix in SUFFIXES.items():
                        credential = make(rng)
                        value = f"{prefix}{userinfo.format(c=credential)}@{host}{suffix}"
                        yield f"{p_id}/{u_id}/{c_id}/{h_id}/{s_id}", value, credential


MATRIX_SIZE = len(PREFIXES) * len(USERINFO) * len(_credential_shapes()) * len(HOSTS) * len(SUFFIXES)


class _Capture(logging.Handler):
    def __init__(self) -> None:
        super().__init__(level=logging.DEBUG)
        self.lines: list[str] = []
        self.emit = lambda record: self.lines.append(record.getMessage())


@contextlib.contextmanager
def _patched_env(values: dict[str, str], *, clear: bool = False) -> Iterator[None]:
    saved = dict(os.environ)
    if clear:
        os.environ.clear()
    os.environ.update(values)
    try:
        yield
    finally:
        os.environ.clear()
        os.environ.update(saved)


@contextlib.contextmanager
def _captured(env: dict[str, str]) -> Iterator[list[str]]:
    out: list[str] = []
    handler = _Capture()
    root = logging.getLogger("sandbox_executor")
    old_level = root.level
    root.addHandler(handler)
    root.setLevel(logging.DEBUG)
    stdout, stderr = io.StringIO(), io.StringIO()
    try:
        with (
            _patched_env(env, clear=True),
            contextlib.redirect_stdout(stdout),
            contextlib.redirect_stderr(stderr),
        ):
            yield out
            # why: the top-level CLI handlers render exceptions through redact_cli_error with this env set
            out[:] = [cli.redact_cli_error(text) for text in out] + out
    finally:
        root.removeHandler(handler)
        root.setLevel(old_level)
    out.extend(handler.lines)
    out.extend((stdout.getvalue(), stderr.getvalue()))


def _proxy_detect(value: str) -> list[str]:
    with _captured({"HOLON_PROXY_URL": value}) as out:
        cli.detect_holon_coherence(token_reduce=False)
    return out


def _proxy_attach(value: str) -> list[str]:
    texts: list[str] = []
    for outcome in (False, OSError("probe refused")):

        def wait(*_args, outcome=outcome, **_kwargs):
            if isinstance(outcome, Exception):
                raise outcome
            return outcome

        with pytest.MonkeyPatch.context() as mp, _captured({"HOLON_PROXY_URL": value}) as out:
            mp.setattr(proxy_readiness, "wait_for_proxy", wait)
            cli._attach_external_proxy()
        texts.extend(out)
    return texts


def _local_base_url(value: str) -> list[str]:
    env = {"HOLON_LOCAL_LLM": "1", "HOLON_LOCAL_BASE_URL": value, "HOLON_LOCAL_MODELS": "m1"}
    with _captured(env) as out:
        try:
            config = local_llm_container.build_container_config(None)
            out.append(repr(local_llm_container.rewritten_local_hosts(config)))
        except local_llm.LocalLLMConfigError as exc:
            out.append(str(exc))
    return out


def _host_config_base_url(value: str) -> list[str]:
    host_config = {"providers": {"vmlx": {"baseUrl": value, "models": [{"id": "m"}]}}}
    env = {"HOLON_LOCAL_LLM": "1", "HOLON_LOCAL_BASE_URL": "http://localhost:8081/v1", "HOLON_LOCAL_MODELS": "m1"}
    with _captured(env) as out:
        try:
            local_llm_container.build_container_config(host_config)
        except local_llm.LocalLLMConfigError as exc:
            out.append(str(exc))
    return out


def _host_config(value: str) -> dict:
    return {"providers": {"vmlx": {"baseUrl": value, "models": [{"id": "m", "contextWindow": 65536}]}}}


def _fetchers(seen: list[str]) -> tuple[Callable[[str, float], bytes], ...]:
    def ok(url: str, timeout: float) -> bytes:
        seen.append(url)
        # why: `HEALTH_TIGHT_BYTES` drives every #94 doctor line: cache state, memory figures, envelope warnings
        return HEALTH_TIGHT_BYTES

    def fail(url: str, timeout: float) -> bytes:
        seen.append(url)
        raise OSError(f"connection refused by {url}")

    return ok, fail


def _doctor(value: str) -> list[str]:
    env = {"HOLON_LOCAL_LLM": "1", "HOLON_LOCAL_BASE_URL": value, "HOLON_LOCAL_MODELS": "m1"}
    texts: list[str] = []
    # why: the configuration section ignores host config, fetcher and `--json` (test_doctor_replay.py), so it replays
    with (
        replayed_configuration_section(),
        pytest.MonkeyPatch.context() as mp,
        _captured(env) as out,
    ):
        # why: plain stand-ins, not MagicMocks: building a mock per call dominated this matrix's runtime
        mp.setattr(cli_doctor, "run_preflight_probe", probe_stand_in)
        for host_config in (None, _host_config(value)):
            for fetch in _fetchers(texts):
                with (
                    pytest.MonkeyPatch.context() as inner,
                    # why: one block shares host config and fetcher, so its environment report runs once and replays
                    replayed_environment_report(),
                    replayed_direct_report(),
                ):
                    inner.setattr(local_llm, "host_models_json", lambda *_a, host_config=host_config, **_k: host_config)
                    cli_doctor.report_budgets_and_envelope(fetch=fetch)
                    for as_json in (False, True):
                        cli.run_doctor(argparse.Namespace(**DOCTOR_ARGS, json=as_json), fetch=fetch)
    texts.extend(out)
    return texts


class _RefusingOpener:
    def open(self, url: str, timeout: float):
        raise urllib.error.URLError(f"refused {url}")


_REFUSING_OPENER = _RefusingOpener()


def _refusing_opener(*_handlers) -> _RefusingOpener:
    return _REFUSING_OPENER


def _gateway_probe(value: str) -> list[str]:
    texts: list[str] = []
    with pytest.MonkeyPatch.context() as mp, _captured({}) as out:
        mp.setattr(local_llm.urllib.request, "build_opener", _refusing_opener)
        for fetch in (*_fetchers(texts), None):
            health = local_llm_health.probe_gateway_health(value, fetch=fetch)
            if health is not None:
                out.extend((health.url, health.cache_line(), repr(health)))
        out.extend((repr(local_llm_health.health_url(value)), local_llm.redact_url(value)))
        try:
            scheme = urlsplit(value).scheme.lower()
        except ValueError:
            scheme = ""
        if scheme not in local_llm.HEALTH_SCHEMES:
            try:
                local_llm._default_fetch(value, 0.01)
            except (OSError, ValueError) as exc:
                out.append(str(exc))
    texts.extend(out)
    return texts


def _envelope(value: str) -> list[str]:
    env = {"HOLON_LOCAL_LLM": "1", "HOLON_LOCAL_BASE_URL": value, "HOLON_LOCAL_MODELS": "m1"}
    texts: list[str] = []
    for host_config in (None, _host_config(value)):
        with _captured(env) as out:
            try:
                _config, envelopes = local_llm_container.build_envelope_config(host_config, (), env)
                for envelope in envelopes:
                    out.extend((envelope.envelope_line(), envelope.reasoning_line()))
            except local_llm.LocalLLMConfigError as exc:
                out.append(str(exc))
        texts.extend(out)
    return texts


ENTRY_POINTS: dict[str, Callable[[str], list[str]]] = {
    "detect_holon_coherence": _proxy_detect,
    "attach_external_proxy": _proxy_attach,
    "local_base_url": _local_base_url,
    "host_config_base_url": _host_config_base_url,
    "doctor": _doctor,
    "gateway_probe": _gateway_probe,
    "envelope": _envelope,
}


def _leaks(texts: list[str], credential: str) -> bool:
    haystack = "\n".join(texts).lower()
    needle = credential.lower()
    return any(needle[i : i + FRAGMENT_LEN] in haystack for i in range(len(needle) - FRAGMENT_LEN + 1))


@pytest.mark.parametrize("prefix", sorted(PREFIXES))
@pytest.mark.parametrize("entry_point", sorted(ENTRY_POINTS))
def test_no_url_credential_fragment_in_any_message(entry_point, prefix, monkeypatch):
    # why: one prefix slice per test lets the parallel runner spread the matrix across workers
    monkeypatch.setattr(shutil, "which", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(socket, "create_connection", _refuse)
    monkeypatch.setattr(root_ca, "generate_root_ca", lambda: pytest.fail("must not generate a CA"))
    # why: `_captured` swaps in an exact environment per case; starting from an empty one keeps each swap cheap
    for name in list(os.environ):
        monkeypatch.delenv(name)
    run = ENTRY_POINTS[entry_point]
    rng = seeded_secrets.generator(f"url-redaction:{entry_point}-{prefix}")
    cases = [case for case in matrix(rng) if case[0].startswith(f"{prefix}/")]
    failures = [case_id for case_id, value, credential in cases if _leaks(run(value), credential)]
    assert not failures, (
        f"{len(failures)}/{len(cases)} cases leaked a credential fragment, e.g. {failures[:5]} ALL={failures} "
        f"{seeded_secrets.seed_note()}"
    )


def _refuse(*_args, **_kwargs):
    raise OSError("connection refused")


def test_url_credential_matrix_covers_every_shape():
    ids = [case_id for case_id, _, _ in matrix(seeded_secrets.generator("url-redaction:matrix"))]
    assert len(ids) == MATRIX_SIZE == len(set(ids))
    reached = [set(parts) for parts in zip(*(case_id.split("/") for case_id in ids), strict=True)]
    assert reached == [set(PREFIXES), set(USERINFO), set(_credential_shapes()), set(HOSTS), set(SUFFIXES)]


class _DockerRecorder:
    def __init__(self) -> None:
        self.argv: list[str] = []
        self.env_file: dict[str, str] = {}

    def __call__(self, cmd, *_args, **_kwargs):
        self.argv = list(cmd)
        if "--env-file" in cmd:
            with open(cmd[cmd.index("--env-file") + 1], encoding="utf-8") as fh:
                self.env_file = dict(line.rstrip("\n").split("=", 1) for line in fh)
        return subprocess.CompletedProcess(cmd, 0)


def _patch_docker_host(monkeypatch) -> None:
    monkeypatch.setattr(shutil, "which", lambda name: "/usr/bin/docker" if name == "docker" else None)
    monkeypatch.setattr("sandbox_executor.launcher.mounts.get_agent_session_mounts", lambda agent_id: [])
    monkeypatch.setattr(cli.git_flow, "sandbox_worktree_mounts", lambda *args, **kwargs: [])
    monkeypatch.setattr(
        "sandbox_executor.launcher.sidecar.get_token_reduction_mounts_and_envs", lambda **kwargs: ([], {})
    )


# why: a credential-bearing value may land in a non-URL envelope or budget setting by mistake
INVALID_VALUE_ENV = (
    "HOLON_CONTEXT_RESERVE_TOKENS",
    "HOLON_LOCAL_CONTEXT_WINDOW",
    "HOLON_REASONING_MODE",
    "HOLON_TURN_TIMEOUT_SECONDS",
    "HOLON_STAGE_BUDGET_SECONDS",
)
INVALID_VALUE_HOST_FIELDS = ("contextWindow", "maxTokens", "reasoning")
_LOCAL_ENV = {
    "HOLON_LOCAL_LLM": "1",
    "HOLON_LOCAL_BASE_URL": "http://localhost:8081/v1",
    "HOLON_LOCAL_MODELS": "m1",
    "HOLON_LOCAL_CONTEXT_WINDOW": "65536",
}


def _invalid_value_cases(rng: random.Random) -> Iterator[tuple[str, dict[str, str], dict | None, str]]:
    for case_id, value, credential in matrix(rng):
        if not case_id.endswith("/ipv4/path"):
            continue
        for name in INVALID_VALUE_ENV:
            yield f"env:{name}/{case_id}", {**_LOCAL_ENV, name: value}, None, credential
        for field in INVALID_VALUE_HOST_FIELDS:
            entry = {"id": "m", "contextWindow": 65536, field: value}
            host_config = {"providers": {"vmlx": {"baseUrl": "http://localhost:8081/v1", "models": [entry]}}}
            yield f"host:{field}/{case_id}", dict(_LOCAL_ENV), host_config, credential


def _empty_health(url: str, timeout: float) -> bytes:
    return b"{}"


def _isolate_invalid_value_process(monkeypatch) -> None:
    _patch_docker_host(monkeypatch)
    for name in list(os.environ):
        monkeypatch.delenv(name)


def _colliding_temp_names(credential: str, rng: random.Random) -> Callable[[], Iterator[str]]:
    # why: later draws come from `rng`, so a name already taken on disk is retried reproducibly
    name = re.search(r"[a-z0-9_]{4}", credential.lower()).group() * 2
    return lambda: itertools.chain([name], seeded_secrets.name_sequence(rng))


@contextlib.contextmanager
def _invalid_value_case(
    case_id: str, env: dict[str, str], host_config: dict | None, credential: str, home: str
) -> Iterator[tuple[list[str], _DockerRecorder]]:
    docker = _DockerRecorder()
    # why: each temp name first shares a run with the credential, so masking, not luck, keeps it from reading as a leak
    colliding = _colliding_temp_names(credential, seeded_secrets.generator(f"url-redaction:temp-names:{case_id}"))
    with pytest.MonkeyPatch.context() as mp, _captured({**env, "HOME": home}) as out:
        mp.setattr(tempfile, "_get_candidate_names", colliding)
        mp.setattr(local_llm, "host_models_json", lambda *_a, **_k: host_config)
        mp.setattr(cli_doctor, "run_preflight_probe", probe_stand_in)
        mp.setattr(
            doctor_setup,
            "collect_setup_report",
            lambda *_a, **_k: doctor_setup.SetupReport(
                items=(doctor_setup.SetupItem("docker", "ok", True, "ready", ""),)
            ),
        )
        mp.setattr(subprocess, "run", docker)
        yield out, docker


def _invalid_value_doctor(out: list[str]) -> list[int]:
    # why: all three reports share environment, host config and fetcher, so each replays (test_doctor_replay.py)
    with replayed_configuration_section(), replayed_environment_report():
        env_out = io.StringIO()
        codes = [cli_doctor.report_budgets_and_envelope(fetch=_empty_health, out=env_out)]
        out.append(env_out.getvalue())
        codes.extend(
            cli.run_doctor(argparse.Namespace(**DOCTOR_ARGS, json=as_json), fetch=_empty_health)
            for as_json in (False, True)
        )
    return codes
