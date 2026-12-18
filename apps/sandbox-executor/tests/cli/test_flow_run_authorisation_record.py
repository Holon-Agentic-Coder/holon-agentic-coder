from __future__ import annotations

import argparse
import json
from pathlib import Path

import pytest
from sandbox_executor import cli, flow_authorisation, flow_run_rows
from sandbox_executor.cli import main
from sandbox_executor.cli.commands import flow as flow_command
from sandbox_executor.flow_authorisation import AUTHORISATION_RECORD_ATTRIBUTE, FlowAuthorisation, authorisation_record

from tests.leak_assertions import assert_no_fragment, make_probe

TOKEN_VARIABLE = "HOLON_MAINTAINER_AUTH"
TOKEN_FILE_VARIABLE = "HOLON_MAINTAINER_AUTH_FILE"


@pytest.fixture(autouse=True)
def no_ambient_maintainer_authorisation(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(TOKEN_VARIABLE, raising=False)
    monkeypatch.delenv(TOKEN_FILE_VARIABLE, raising=False)


def _write_token_file(tmp_path: Path, content: str) -> Path:
    token_file = tmp_path / "maintainer_auth"
    token_file.write_text(content, encoding="utf-8")
    return token_file


def _run_recorded_flow(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, gate_env: dict[str, str], *options: str
) -> tuple[object, Path]:
    log_directory = tmp_path / "logs"
    intent_file = tmp_path / "intent.json"
    intent_file.write_text(json.dumps({"slug": "authorisation-recorded"}), encoding="utf-8")

    def stub_run(args: argparse.Namespace) -> int:
        if not flow_authorisation.authorise_flow_run(args, gate_env):
            raise SystemExit(1)
        print("flow ran")
        return 0

    monkeypatch.setattr(flow_command, "run", stub_run)
    with pytest.raises(SystemExit) as flow_exit:
        main(["--flow-log-dir", str(log_directory), "flow", str(intent_file), *options])
    return flow_exit.value.code, log_directory


def test_allowed_gated_run_row_carries_authorisation_record(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    token_file = _write_token_file(tmp_path, f"{make_probe('m')}\n")
    gate_env = {TOKEN_FILE_VARIABLE: str(token_file), TOKEN_VARIABLE: token_file.read_text().strip()}
    exit_code, log_directory = _run_recorded_flow(tmp_path, monkeypatch, gate_env, "--allow-overlap")
    assert exit_code == 0
    (row,) = flow_run_rows.read_run_rows(str(log_directory))
    assert row["authorisation"] == {
        "decision": "allowed",
        "gated": ["--allow-overlap"],
        "credential_source": {"env_var": "HOLON_MAINTAINER_AUTH", "token_file": str(token_file)},
    }


def test_refused_gated_run_row_carries_refused_record(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    token_file = _write_token_file(tmp_path, f"{make_probe('m')}\n")
    exit_code, log_directory = _run_recorded_flow(
        tmp_path, monkeypatch, {TOKEN_FILE_VARIABLE: str(token_file)}, "--allow-overlap"
    )
    assert exit_code == 1
    (row,) = flow_run_rows.read_run_rows(str(log_directory))
    assert row["exit_code"] == 1
    assert row["authorisation"] == {
        "decision": "refused",
        "gated": ["--allow-overlap"],
        "credential_source": {"env_var": "HOLON_MAINTAINER_AUTH", "token_file": str(token_file)},
    }


def test_ungated_run_row_has_no_authorisation_key(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    token_file = _write_token_file(tmp_path, f"{make_probe('m')}\n")
    exit_code, log_directory = _run_recorded_flow(tmp_path, monkeypatch, {TOKEN_FILE_VARIABLE: str(token_file)})
    assert exit_code == 0
    (row,) = flow_run_rows.read_run_rows(str(log_directory))
    assert "authorisation" not in row


def test_old_rows_without_authorisation_still_read(tmp_path: Path) -> None:
    log_directory = tmp_path / "logs"
    record = {
        "decision": "allowed",
        "gated": ["--agent"],
        "credential_source": {"env_var": "HOLON_MAINTAINER_AUTH", "token_file": "/some/token/file"},
    }
    attempts = [
        flow_run_rows.RunAttempt(
            slug="recorded", pid=1, started_at="a", ended_at="b", exit_code=0, authorisation=record
        ),
        flow_run_rows.RunAttempt(slug="recorded", pid=1, started_at="a", ended_at="b", exit_code=0),
    ]
    for attempt in attempts:
        flow_run_rows.append_run_row(str(log_directory), attempt)
    rows = flow_run_rows.read_run_rows(str(log_directory))
    assert len(rows) == 2
    assert rows[0]["authorisation"] == record
    assert "authorisation" not in rows[1]


def test_authorisation_record_never_contains_the_token(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    token = make_probe("m")
    token_file = _write_token_file(tmp_path, f"{token}\n")
    decision = FlowAuthorisation(gated=("--allow-overlap",), allowed=True)
    record = authorisation_record(decision, token_file)
    assert_no_fragment(json.dumps(record), token)
    assert_no_fragment(repr(record), token)
    exit_code, log_directory = _run_recorded_flow(
        tmp_path, monkeypatch, {TOKEN_FILE_VARIABLE: str(token_file), TOKEN_VARIABLE: token}, "--allow-overlap"
    )
    assert exit_code == 0
    row_text = (log_directory / flow_run_rows.RUN_ROWS_FILENAME).read_text(encoding="utf-8")
    assert '"decision": "allowed"' in row_text
    assert_no_fragment(row_text, token)


def test_authorisation_record_attribute_set_only_for_gated_runs(tmp_path: Path) -> None:
    token = make_probe("m")
    token_file = _write_token_file(tmp_path, f"{token}\n")
    gate_env = {TOKEN_FILE_VARIABLE: str(token_file), TOKEN_VARIABLE: token}
    ungated_args = argparse.Namespace(agent=None, skip_preflight=False, allow_overlap=False)
    assert flow_authorisation.authorise_flow_run(ungated_args, gate_env) is True
    assert not hasattr(ungated_args, AUTHORISATION_RECORD_ATTRIBUTE)
    gated_args = argparse.Namespace(agent=None, skip_preflight=False, allow_overlap=True)
    assert flow_authorisation.authorise_flow_run(gated_args, gate_env) is True
    record = getattr(gated_args, AUTHORISATION_RECORD_ATTRIBUTE)
    assert record["decision"] == "allowed"
    assert record["gated"] == ["--allow-overlap"]
    assert_no_fragment(json.dumps(record), token)