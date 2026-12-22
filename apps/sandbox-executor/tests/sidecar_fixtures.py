import argparse
import os
import secrets
import subprocess
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor import cli
from sandbox_executor.launcher import proxy_image, proxy_paths, root_ca
from sandbox_executor.launcher.root_ca import generate_root_ca

from tests.leak_assertions import assert_no_fragment, make_probe


class FakeDocker:
    def __init__(self, spawn=(0, "containerid", ""), port_stdout="127.0.0.1:32768\n", network_stderr=""):
        self.calls: list[list[str]] = []
        self.envs: list[dict[str, str] | None] = []
        self.spawn = spawn
        self.port_stdout = port_stdout
        self.network_stderr = network_stderr

    def __call__(self, cmd, *args, **kwargs):
        self.calls.append(list(cmd))
        self.envs.append(kwargs.get("env"))
        head = cmd[:3] if len(cmd) >= 3 else list(cmd)
        exit_code, stdout, stderr = 0, "", ""
        if head == ["docker", "network", "create"]:
            exit_code, stderr = (1 if self.network_stderr else 0), self.network_stderr
        elif head[:2] == ["docker", "run"]:
            exit_code, stdout, stderr = self.spawn
        elif head[:2] == ["docker", "port"]:
            stdout = self.port_stdout
        return subprocess.CompletedProcess(cmd, exit_code, stdout, stderr)

    def assert_ran(self, *fragments: str) -> None:
        commands = [" ".join(call) for call in self.calls]
        for fragment in fragments:
            assert any(fragment in command for command in commands), f"{fragment!r} never ran, only {commands}"

    def assert_never_ran(self, *fragments: str) -> None:
        commands = [" ".join(call) for call in self.calls]
        for fragment in fragments:
            assert not any(fragment in command for command in commands), f"{fragment!r} ran in {commands}"


def clean_sidecar_state() -> Iterator[None]:
    cli._sidecar_state.container_name = None
    cli._sidecar_state.network_name = None
    cli._sidecar_state.network_created = False
    yield
    cli._sidecar_state.container_name = None
    cli._sidecar_state.network_name = None
    cli._sidecar_state.network_created = False


def refuse_connection(*_args: Any, **_kwargs: Any) -> Any:
    raise ConnectionRefusedError("no proxy running")


def must_not_run(name: str) -> Any:
    return lambda *_args, **_kwargs: pytest.fail(f"{name} must not run on this path")


def flow_args(token_reduce: bool = False, mitm_web: bool = False) -> argparse.Namespace:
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


def isolate_host_paths(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(os.path, "expanduser", lambda path: str(tmp_path / "home" / path.lstrip("~/")))
    monkeypatch.setattr(proxy_paths, "_find_git_root", lambda *a, **k: str(tmp_path / "repo"))
    ca_dir = tmp_path / "certs"
    monkeypatch.setattr(proxy_image, "local_coherence_image", lambda: None)
    monkeypatch.setattr(root_ca, "generate_root_ca", lambda *a, **k: generate_root_ca(cert_dir=str(ca_dir)))
    return tmp_path


_RAW_DELIMITER_PROXY_FORMS = [
    f"{prefix}alice:{{a}}{delim}{{b}}@127.0.0.1:3128"
    for prefix in ("", "//", "http://", "socks5://")
    for delim in ("/", "?", "#")
] + ["alice:{a}//{b}@127.0.0.1:3128"]


_DIGIT_HEAD_PROXY_FORMS = [
    f"{prefix}alice:{{head}}{delim}{{rest}}@127.0.0.1:3128"
    for prefix in ("", "//", "http://", "socks5://")
    for delim in ("/", "?", "#")
] + ["alice:{head}//{rest}@127.0.0.1:3128"]


def _digit_head_proxy_url(form: str, digits: int) -> tuple[str, str]:
    head = str(secrets.randbelow(9 * 10 ** (digits - 1)) + 10 ** (digits - 1))
    return head, form.format(head=head, rest=make_probe("r"))


def _assert_value_withheld(text: str, head: str, value: str) -> None:
    assert head not in text
    assert_no_fragment(text, value)
