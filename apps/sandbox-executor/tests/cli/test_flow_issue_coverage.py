from __future__ import annotations

import argparse
import json
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest
from sandbox_executor import cli
from sandbox_executor.cli import build_parser
from sandbox_executor.cli.commands import flow as flow_command
from sandbox_executor.cli.commands._flow_issue_coverage import refuse_uncovered_issue
from sandbox_executor.exit_errors import CliRefusal
from sandbox_executor.orchestration import issue_coverage

TARGET_ORIGIN = "git@github.com:Owner/target.git"
ISSUE_BODY = "\n".join(
    [
        "## Acceptance",
        "- [ ] cover the first acceptance box",
        "- [ ] keep the baseline in test_broad_except_ratchet.py honest",
        "- [x] done box",
    ]
)
FIRST_ITEM = "cover the first acceptance box"
RATCHET_ITEM = "keep the baseline in test_broad_except_ratchet.py honest"
DONE_ITEM = "done box"
PASSING_FULL_SUITE = {"base_sha": "0123456789abcdef0", "exit_code": 0, "failed": 0, "passed": 42}


class FetchRecord:
    def __init__(self, body: str = ISSUE_BODY) -> None:
        self.body = body
        self.refs: list[str] = []

    def __call__(self, ref: str, **_kwargs: object) -> str:
        self.refs.append(ref)
        return self.body


@pytest.fixture(autouse=True)
def _stub_fetch(monkeypatch: pytest.MonkeyPatch) -> FetchRecord:
    fetch = FetchRecord()
    monkeypatch.setattr(issue_coverage, "fetch_issue_markdown", fetch)
    return fetch


def _forbid_record_reads(monkeypatch: pytest.MonkeyPatch) -> None:
    def _forbid(*_args: object, **_kwargs: object):
        raise AssertionError("the coverage record was read")

    monkeypatch.setattr(issue_coverage, "load_coverage_record", _forbid)


def _repo(root: Path) -> str:
    root.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    subprocess.run(["git", "-C", str(root), "remote", "add", "origin", TARGET_ORIGIN], check=True)
    return str(root)


def _write_record(tmp_path: Path, record: dict) -> str:
    path = tmp_path / "coverage.json"
    path.write_text(json.dumps(record), encoding="utf-8")
    return str(path)


def _args(tmp_path: Path, extra: list[str]) -> argparse.Namespace:
    intent = tmp_path / "intent.json"
    intent.write_text(json.dumps({"slug": "gate", "goal": "check the coverage gate"}), encoding="utf-8")
    return build_parser().parse_args(["flow", str(intent), *extra])


def _full_record(**overrides: object) -> dict:
    record = {
        FIRST_ITEM: "tests/cli/test_flow_issue_coverage.py covers it",
        RATCHET_ITEM: "the baseline is bumped in the same pull request",
        DONE_ITEM: "the repository already ships it",
        "maintainer_instruction": "bump the baseline with the change",
        "full_suite": PASSING_FULL_SUITE,
    }
    record.update(overrides)
    return record


def test_without_coverage_returns_and_reads_nothing(tmp_path, _stub_fetch: FetchRecord, monkeypatch) -> None:
    _forbid_record_reads(monkeypatch)
    args = _args(tmp_path, ["--issue", "Owner/target#5"])
    assert refuse_uncovered_issue(args, None) is None
    assert _stub_fetch.refs == []


def test_an_empty_coverage_value_is_refused_rather_than_skipped(tmp_path) -> None:
    args = _args(tmp_path, ["--issue", "Owner/target#5", "--coverage", ""])
    with pytest.raises(CliRefusal) as refused:
        refuse_uncovered_issue(args, None)
    assert refused.value.message.startswith("Error: --coverage")


def test_coverage_without_issue_is_refused(tmp_path) -> None:
    args = _args(tmp_path, ["--coverage", "record.json"])
    with pytest.raises(CliRefusal) as refused:
        refuse_uncovered_issue(args, None)
    assert refused.value.message == "Error: --coverage needs --issue."


def test_resume_context_never_reads_the_record_or_the_issue(tmp_path, _stub_fetch: FetchRecord, monkeypatch) -> None:
    _forbid_record_reads(monkeypatch)
    args = _args(tmp_path, ["--issue", "Owner/target#5", "--coverage", str(tmp_path / "missing.json")])
    assert refuse_uncovered_issue(args, object()) is None
    assert _stub_fetch.refs == []


def test_a_record_covering_every_item_with_a_passing_full_suite_passes(tmp_path) -> None:
    args = _args(tmp_path, ["--issue", "Owner/target#5", "--coverage", _write_record(tmp_path, _full_record())])
    assert refuse_uncovered_issue(args, None) is None


def test_an_uncovered_item_is_refused_and_named(tmp_path) -> None:
    record = _full_record(**{FIRST_ITEM: ""})
    args = _args(tmp_path, ["--issue", "Owner/target#5", "--coverage", _write_record(tmp_path, record)])
    with pytest.raises(CliRefusal) as refused:
        refuse_uncovered_issue(args, None)
    assert "Owner/target#5" in refused.value.message
    assert FIRST_ITEM in refused.value.message


def test_a_record_without_full_suite_is_refused_with_the_full_suite_message(tmp_path) -> None:
    record = _full_record()
    del record["full_suite"]
    args = _args(tmp_path, ["--issue", "Owner/target#5", "--coverage", _write_record(tmp_path, record)])
    with pytest.raises(CliRefusal) as refused:
        refuse_uncovered_issue(args, None)
    assert issue_coverage.NO_FULL_SUITE in refused.value.message


def test_a_record_declaring_its_full_suite_deferred_passes(tmp_path) -> None:
    record = _full_record(full_suite=issue_coverage.FULL_SUITE_DECLARED_DEFERRED)
    args = _args(tmp_path, ["--issue", "Owner/target#5", "--coverage", _write_record(tmp_path, record)])
    assert refuse_uncovered_issue(args, None) is None


def test_a_record_with_a_failing_full_suite_run_is_refused_naming_the_field(tmp_path) -> None:
    record = _full_record(full_suite={**PASSING_FULL_SUITE, "exit_code": 1})
    args = _args(tmp_path, ["--issue", "Owner/target#5", "--coverage", _write_record(tmp_path, record)])
    with pytest.raises(CliRefusal) as refused:
        refuse_uncovered_issue(args, None)
    assert "full_suite.exit_code must be 0, got 1" in refused.value.message


@pytest.mark.parametrize("near_miss", ["Deferred", " deferred", "deferred ", ""])
def test_a_near_miss_of_the_declared_deferral_is_refused(tmp_path, near_miss: str) -> None:
    record = _full_record(full_suite=near_miss)
    args = _args(tmp_path, ["--issue", "Owner/target#5", "--coverage", _write_record(tmp_path, record)])
    with pytest.raises(CliRefusal) as refused:
        refuse_uncovered_issue(args, None)
    assert "full_suite is not an object" in refused.value.message


def test_a_ratchet_item_without_maintainer_instruction_is_refused(tmp_path) -> None:
    record = _full_record()
    del record["maintainer_instruction"]
    args = _args(tmp_path, ["--issue", "Owner/target#5", "--coverage", _write_record(tmp_path, record)])
    with pytest.raises(CliRefusal) as refused:
        refuse_uncovered_issue(args, None)
    assert "ratchet or budget" in refused.value.message
    assert "apps/sandbox-executor/tests/test_broad_except_ratchet.py" in refused.value.message
    assert RATCHET_ITEM in refused.value.message


def test_an_unreadable_record_is_refused_naming_the_path(tmp_path) -> None:
    missing = tmp_path / "missing.json"
    args = _args(tmp_path, ["--issue", "Owner/target#5", "--coverage", str(missing)])
    with pytest.raises(CliRefusal) as refused:
        refuse_uncovered_issue(args, None)
    assert refused.value.message.startswith("Error: --coverage")
    assert "missing.json" in refused.value.message


def test_the_short_issue_form_is_qualified_from_the_origin_remote(tmp_path, _stub_fetch: FetchRecord) -> None:
    target = _repo(tmp_path / "repo")
    args = _args(
        tmp_path,
        ["--issue", "#7", "--target-worktree", target, "--coverage", _write_record(tmp_path, _full_record())],
    )
    assert refuse_uncovered_issue(args, None) is None
    assert _stub_fetch.refs == ["Owner/target#7"]


def test_the_parser_accepts_coverage_and_defaults_it_to_none() -> None:
    assert build_parser().parse_args(["flow", "intent.json"]).coverage is None
    args = build_parser().parse_args(["flow", "intent.json", "--coverage", "record.json"])
    assert args.coverage == "record.json"


def test_flow_run_refuses_before_any_stage_work(tmp_path, _stub_fetch: FetchRecord, monkeypatch) -> None:
    resolved = SimpleNamespace(value="agent")
    monkeypatch.setattr(cli, "resolve_runner_and_model", lambda *_args, **_kwargs: (resolved, resolved))

    def _never_reached(*_args: object, **_kwargs: object):
        raise AssertionError("the flow ran past the coverage gate")

    monkeypatch.setattr(flow_command, "_check_skip_push", _never_reached)
    record = _full_record()
    del record[FIRST_ITEM]
    args = _args(tmp_path, ["--issue", "Owner/target#7", "--coverage", _write_record(tmp_path, record)])
    with pytest.raises(CliRefusal) as refused:
        flow_command.run(args)
    assert refused.value.exit_code == 1
    assert refused.value.message.startswith("Error: --coverage Owner/target#7")
    assert FIRST_ITEM in refused.value.message
