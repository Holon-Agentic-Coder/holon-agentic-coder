from __future__ import annotations

import argparse
import json
import subprocess
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor.agent_defaults import MissingAgentRunnerError
from sandbox_executor.base_ci_gate import BaseCiVerdict
from sandbox_executor.base_ci_settle import FAILED, GREEN, PENDING
from sandbox_executor.cli.commands import _launch_check_gates as gates_module
from sandbox_executor.cli.commands import launch_check
from sandbox_executor.cli.commands._launch_check_gates import (
    BLOCKED,
    OK,
    REBUILDS,
    UNKNOWN,
    WAITS,
    GateProbes,
    LaunchGate,
    evaluate_launch_gates,
)
from sandbox_executor.orchestration import StaticLaunchReport
from sandbox_executor.preflight_image_commit import ImageCommitCheck
from sandbox_executor.runner_image_check import (
    InstalledImageCheck,
    RunnerImageCheck,
    installed_stale_message,
)

GATE_NAMES = ["overlap", "base_ci", "runner_image", "reserved_paths", "slug_length", "line_budget"]
STATIC_KEYS = ["intent_path", "ok", "errors", "warnings", "overlapping_files"]
HOST_SHA = "a" * 40
OLD_DIGEST = "sha256:" + "1" * 64
NEW_DIGEST = "sha256:" + "2" * 64
INTENT: dict[str, Any] = {"slug": "demo-flow", "scope": ["pkg/a.py", "pkg/b.py (new)"], "goal": "Rename helper"}
READY_REPORT = StaticLaunchReport(intent_path="intent.json", ok=True, errors=(), warnings=(), overlapping_files=())
GREEN_VERDICT = BaseCiVerdict(branch="main", head_sha="b" * 40, verdict=GREEN)
FRESH_IMAGE = ImageCommitCheck(
    image="holon/agent-claude", image_commit=HOST_SHA, host_commit=HOST_SHA, build_inputs_changed=False
)
STALE_IMAGE = ImageCommitCheck(
    image="holon/agent-claude", image_commit="c" * 40, host_commit=HOST_SHA, build_inputs_changed=True
)
INSTALLED_STALE_IMAGE = InstalledImageCheck(
    image="holon/agent-claude",
    runner="claude",
    image_digest=OLD_DIGEST,
    installed_digest=NEW_DIGEST,
    reason="it was built from other build inputs",
)


def _probes(
    overlap: str | None | BaseException = None,
    base_ci: BaseCiVerdict | BaseException = GREEN_VERDICT,
    image: RunnerImageCheck | None = FRESH_IMAGE,
) -> GateProbes:
    def overlap_probe(_intent: Mapping[str, Any], _repo_root: str) -> str | None:
        if isinstance(overlap, BaseException):
            raise overlap
        return overlap

    def base_ci_probe(_repo_root: str, _intent: Mapping[str, Any]) -> BaseCiVerdict:
        if isinstance(base_ci, BaseException):
            raise base_ci
        return base_ci

    return GateProbes(overlap=overlap_probe, base_ci=base_ci_probe, image=lambda _image: image)


def _gates(
    probes: GateProbes,
    intent: Mapping[str, Any] = INTENT,
    report: StaticLaunchReport = READY_REPORT,
    agent: str | None = "claude",
) -> dict[str, LaunchGate]:
    return {gate.name: gate for gate in evaluate_launch_gates(intent, report, "/repo", agent, probes)}


def test_gates_come_in_the_flow_gate_order() -> None:
    gates = evaluate_launch_gates(INTENT, READY_REPORT, "/repo", "claude", _probes())
    assert [gate.name for gate in gates] == GATE_NAMES
    assert all(gate.status == OK for gate in gates)


def test_gate_serialises_name_status_and_detail() -> None:
    assert LaunchGate("overlap", WAITS, "held").to_dict() == {"name": "overlap", "status": WAITS, "detail": "held"}


@pytest.mark.parametrize(
    ("overlap", "status", "detail"),
    [
        (None, OK, ""),
        ("Error: --issue launch-check cannot start", WAITS, "Error: --issue launch-check cannot start"),
        (OSError("gh not found"), UNKNOWN, "gh not found"),
        (subprocess.TimeoutExpired(["git", "fetch"], 10), UNKNOWN, "timed out"),
    ],
)
def test_overlap_gate_status(overlap: str | None | BaseException, status: str, detail: str) -> None:
    gate = _gates(_probes(overlap=overlap))["overlap"]
    assert gate.status == status
    assert detail in gate.detail


@pytest.mark.parametrize(
    ("verdict", "status"),
    [
        (GREEN_VERDICT, OK),
        (BaseCiVerdict(branch="main", head_sha=None, verdict=PENDING, pending_checks=("ci",), proceed=False), WAITS),
        (BaseCiVerdict(branch="main", head_sha=None, verdict=FAILED, failing_checks=("ci",), proceed=False), BLOCKED),
    ],
)
def test_base_ci_gate_status_carries_the_unwaited_message(verdict: BaseCiVerdict, status: str) -> None:
    gate = _gates(_probes(base_ci=verdict))["base_ci"]
    assert gate.status == status
    assert gate.detail == verdict.message(waited=False)


def test_base_ci_gate_is_unknown_when_git_cannot_run() -> None:
    gate = _gates(_probes(base_ci=OSError("git missing")))["base_ci"]
    assert (gate.status, gate.detail) == (UNKNOWN, "git missing")


@pytest.mark.parametrize(("image", "status"), [(FRESH_IMAGE, OK), (STALE_IMAGE, REBUILDS)])
def test_runner_image_gate_describes_the_check(image: ImageCommitCheck, status: str) -> None:
    gate = _gates(_probes(image=image))["runner_image"]
    assert (gate.status, gate.detail) == (status, image.describe())


def test_runner_image_gate_is_unknown_when_the_image_cannot_be_inspected() -> None:
    assert _gates(_probes(image=None))["runner_image"].status == UNKNOWN


def test_runner_image_gate_is_unknown_without_a_runner(monkeypatch: pytest.MonkeyPatch) -> None:
    def missing_runner(*_args: object, **_kwargs: object) -> None:
        raise MissingAgentRunnerError("Agent runner is mandatory")

    monkeypatch.setattr(gates_module, "resolve_agent_runner", missing_runner)
    assert _gates(_probes(), agent=None)["runner_image"].status == UNKNOWN


def test_runner_image_gate_is_unknown_without_a_mapped_image(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(gates_module, "AGENT_IMAGE_MAPPING", {})
    assert _gates(_probes())["runner_image"].status == UNKNOWN


@pytest.mark.parametrize("list_name", ["out_of_scope", "reserved"])
def test_reserved_paths_gate_blocks_a_scope_path_the_intent_excludes(list_name: str) -> None:
    gate = _gates(_probes(), intent={**INTENT, list_name: ["pkg/a.py", "pkg/b.py"]})["reserved_paths"]
    assert gate.status == BLOCKED
    assert gate.detail == "; ".join(
        f"{path} matched the intent's {list_name} list; excluded by the intent" for path in ("pkg/a.py", "pkg/b.py")
    )


def test_reserved_paths_gate_passes_an_unexcluded_scope() -> None:
    assert _gates(_probes(), intent={**INTENT, "reserved": ["docs/"]})["reserved_paths"].status == OK


@pytest.mark.parametrize(("length", "status"), [(32, OK), (33, BLOCKED)])
def test_slug_length_gate_limit(length: int, status: str) -> None:
    assert _gates(_probes(), intent={**INTENT, "slug": "s" * length})["slug_length"].status == status


def test_line_budget_gate_reports_headroom_warnings_as_detail() -> None:
    warning = "pkg/a.py: only 4 lines of headroom under the budget"
    report = StaticLaunchReport("intent.json", True, (), (warning, "unrelated"), ())
    gate = _gates(_probes(), report=report)["line_budget"]
    assert (gate.status, gate.detail) == (OK, warning)


def test_line_budget_gate_blocks_a_module_over_budget() -> None:
    error = "pkg/a.py: 400 lines exceeds the 350-line module budget"
    report = StaticLaunchReport("intent.json", False, (error,), (), ())
    gate = _gates(_probes(), report=report)["line_budget"]
    assert (gate.status, gate.detail) == (BLOCKED, error)


@pytest.fixture
def fake_probes(monkeypatch: pytest.MonkeyPatch) -> list[GateProbes]:
    chosen = [_probes()]
    monkeypatch.setattr(
        launch_check,
        "evaluate_launch_gates",
        lambda intent, static_report, repo_root, agent: evaluate_launch_gates(
            intent, static_report, repo_root, agent, chosen[0]
        ),
    )
    return chosen


def _run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, intent: object = INTENT, as_json: bool = True) -> int:
    intent_path = tmp_path / "intent.json"
    intent_path.write_text(json.dumps(intent), encoding="utf-8")
    report = StaticLaunchReport(str(intent_path), True, (), (), ())
    monkeypatch.setattr(launch_check, "run_static_launch_check", lambda *_args, **_kwargs: report)
    args = argparse.Namespace(intent_file=str(intent_path), target_worktree=str(tmp_path), json=as_json, agent="claude")
    return launch_check.run(args)


def test_json_payload_keeps_the_static_keys_and_adds_gates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fake_probes: list[GateProbes], capsys: pytest.CaptureFixture[str]
) -> None:
    assert _run(tmp_path, monkeypatch) == 0
    payload = json.loads(capsys.readouterr().out)
    assert list(payload) == [*STATIC_KEYS, "gates"]
    assert [gate["name"] for gate in payload["gates"]] == GATE_NAMES
    assert payload["ok"] is True


def test_blocked_base_ci_gate_exits_one_with_one_gate_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fake_probes: list[GateProbes], capsys: pytest.CaptureFixture[str]
) -> None:
    failed = BaseCiVerdict(branch="main", head_sha=None, verdict=FAILED, failing_checks=("ci",), proceed=False)
    fake_probes[0] = _probes(base_ci=failed)
    assert _run(tmp_path, monkeypatch) == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is False
    assert payload["errors"] == [f"gate base_ci blocked: {failed.message(waited=False)}"]


def test_blocked_slug_gate_adds_no_second_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fake_probes: list[GateProbes], capsys: pytest.CaptureFixture[str]
) -> None:
    assert _run(tmp_path, monkeypatch, intent={**INTENT, "slug": "s" * 33}) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["errors"] == []
    assert {gate["name"]: gate["status"] for gate in payload["gates"]}["slug_length"] == BLOCKED


def test_waiting_and_rebuilding_gates_do_not_block(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fake_probes: list[GateProbes], capsys: pytest.CaptureFixture[str]
) -> None:
    fake_probes[0] = _probes(overlap="held by #12", image=STALE_IMAGE)
    assert _run(tmp_path, monkeypatch) == 0
    assert json.loads(capsys.readouterr().out)["errors"] == []


def test_intent_that_is_not_an_object_yields_no_gates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fake_probes: list[GateProbes], capsys: pytest.CaptureFixture[str]
) -> None:
    assert _run(tmp_path, monkeypatch, intent=["not", "an", "object"]) == 0
    assert list(json.loads(capsys.readouterr().out)) == STATIC_KEYS


def test_human_report_prints_one_line_per_gate_that_is_not_ok(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fake_probes: list[GateProbes], capsys: pytest.CaptureFixture[str]
) -> None:
    fake_probes[0] = _probes(overlap="held by #12", image=None)
    assert _run(tmp_path, monkeypatch, as_json=False) == 0
    lines = capsys.readouterr().out.splitlines()
    assert lines[0].endswith(": ok")
    assert [line for line in lines if line.startswith("  gate ")] == [
        "  gate overlap: waits: held by #12",
        "  gate runner_image: unknown: image holon/agent-claude could not be compared with the host engine",
    ]


def test_installed_stale_image_blocks_launch_check_with_setup_fix(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fake_probes: list[GateProbes], capsys: pytest.CaptureFixture[str]
) -> None:
    fake_probes[0] = _probes(image=INSTALLED_STALE_IMAGE)
    expected_detail = installed_stale_message(INSTALLED_STALE_IMAGE)

    assert _run(tmp_path, monkeypatch, as_json=True) == 1
    payload = json.loads(capsys.readouterr().out)
    assert list(payload) == [*STATIC_KEYS, "gates"]
    assert payload["ok"] is False
    gate = next(item for item in payload["gates"] if item["name"] == "runner_image")
    assert gate["status"] == BLOCKED
    assert gate["detail"] == expected_detail
    assert payload["errors"] == [f"gate runner_image blocked: {expected_detail}"]
    assert "holon/agent-claude" in expected_detail
    assert OLD_DIGEST in expected_detail
    assert NEW_DIGEST in expected_detail
    assert "holon setup --agent claude" in expected_detail

    assert _run(tmp_path, monkeypatch, as_json=False) == 1
    human = capsys.readouterr().out
    assert f"  gate runner_image: blocked: {expected_detail}" in human
