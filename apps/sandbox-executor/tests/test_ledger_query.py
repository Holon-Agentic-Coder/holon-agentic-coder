import dataclasses
import json
import logging
import os
import subprocess
import sys
import threading

import pytest
from sandbox_executor.cli import main as cli_main
from sandbox_executor.ledger import (
    ActionRecord,
    SummaryRecord,
    append_action_record,
    append_summary_record,
    atomic_ledger_append,
    extract_action_provenance_from_commit,
    format_commit_trailers,
    format_query_results_table,
    generate_action_id,
    parse_commit_trailers,
    query_ledger,
    read_merged_rows,
)
from sandbox_executor.ledger.query import LedgerQuery
from sandbox_executor.ledger.query_filters import (
    FILTER_PREDICATES,
    match_category,
    match_entry_type,
    match_labels,
    match_origin,
    match_outcome,
    match_review_severity,
    match_target,
    match_text,
    parse_labels,
)


def test_action_record_creation_and_to_dict():
    record = ActionRecord(
        action_id="ACT-100-abc",
        execution_id="E-100",
        action="Run test suite",
        category="test",
        target="apps/sandbox-executor/tests",
        outcome="success",
        labels=["unit", "ci"],
        action_origin="pr_review",
        review_severity="critical",
        review_iteration=2,
        review_finding_ids=["FIND-01", "FIND-02"],
        review_disposition="applied",
    )
    d = record.to_dict()
    assert d["entry_type"] == "action"
    assert d["action_id"] == "ACT-100-abc"
    assert d["execution_id"] == "E-100"
    assert d["action"] == "Run test suite"
    assert d["category"] == "test"
    assert d["target"] == "apps/sandbox-executor/tests"
    assert d["outcome"] == "success"
    assert d["labels"] == ["unit", "ci"]
    assert d["action_origin"] == "pr_review"
    assert d["review_severity"] == "critical"
    assert d["review_iteration"] == 2
    assert d["review_finding_ids"] == ["FIND-01", "FIND-02"]
    assert d["review_disposition"] == "applied"


def test_action_record_from_dict_and_labels_string():
    raw = {
        "action_id": "ACT-200-xyz",
        "execution_id": "E-200",
        "action": "Update configuration",
        "category": "config",
        "target": "settings.json",
        "outcome": "success",
        "labels": "config, core, deploy",
        "action_origin": "operator",
    }
    record = ActionRecord.from_dict(raw)
    assert record.entry_type == "action"
    assert record.labels == ["config", "core", "deploy"]
    assert record.action_origin == "operator"


def test_action_record_validation_errors():
    with pytest.raises(ValueError):
        ActionRecord("", "E-1", "act", "code", "target", "success").validate()

    with pytest.raises(ValueError):
        ActionRecord("ACT-1", "", "act", "code", "target", "success").validate()

    with pytest.raises(ValueError):
        ActionRecord("ACT-1", "E-1", "", "code", "target", "success").validate()

    with pytest.raises(ValueError):
        ActionRecord("ACT-1", "E-1", "act", "invalid_cat", "target", "success").validate()

    with pytest.raises(ValueError):
        ActionRecord("ACT-1", "E-1", "act", "code", "target", "invalid_outcome").validate()

    with pytest.raises(ValueError):
        ActionRecord("ACT-1", "E-1", "act", "code", "target", "success", action_origin="invalid_origin").validate()

    with pytest.raises(ValueError):
        ActionRecord("ACT-1", "E-1", "act", "code", "target", "success", review_severity="super_high").validate()

    with pytest.raises(ValueError):
        ActionRecord("ACT-1", "E-1", "act", "code", "target", "success", review_disposition="maybe").validate()


def test_summary_record_creation_and_to_dict():
    summary = SummaryRecord(
        execution_id="E-300",
        plan_branch="I-intent/P-plan/_",
        agent="antigravity-agent",
        model="gemini-3.8-flash-medium",
        status="success",
        summary="Completed plan successfully",
    )
    d = summary.to_dict()
    assert d["entry_type"] == "summary"
    assert d["execution_id"] == "E-300"
    assert d["status"] == "success"

    reconstructed = SummaryRecord.from_dict(d)
    assert reconstructed.execution_id == "E-300"
    assert reconstructed.entry_type == "summary"


def test_generate_action_id():
    act_id = generate_action_id()
    assert act_id.startswith("ACT-")
    assert len(act_id.split("-")) == 3


def test_parse_commit_trailers_standard():
    msg = (
        "fix: handle missing key in ledger reader\n\n"
        "Action-Origin: pr_review\n"
        "Review-Severity: critical\n"
        "Review-Iteration: 3\n"
        "Review-Finding-Ids: FIND-101, FIND-102\n"
    )
    res = parse_commit_trailers(msg)
    assert res["action_origin"] == "pr_review"
    assert res["review_severity"] == "critical"
    assert res["review_iteration"] == 3
    assert res["review_finding_ids"] == ["FIND-101", "FIND-102"]


def test_parse_commit_trailers_no_trailers_defaults():
    msg = "chore: regular commit message with no metadata"
    res = parse_commit_trailers(msg)
    assert res["action_origin"] == "initial_implementation"
    assert res["review_severity"] is None
    assert res["review_iteration"] is None
    assert res["review_finding_ids"] is None


def test_parse_commit_trailers_messy_mixed_case():
    msg = (
        "refactor: optimize parser\n\n"
        "\n"
        "action-origin: CI_FIX\n"
        "review-severity: NIT\n"
        "review-iteration: 1\n"
        "review-finding-ids: F-01  F-02,  F-03\n"
    )
    res = parse_commit_trailers(msg)
    assert res["action_origin"] == "ci_fix"
    assert res["review_severity"] == "nit"
    assert res["review_iteration"] == 1
    assert res["review_finding_ids"] == ["F-01", "F-02", "F-03"]


def test_parse_commit_trailers_invalid_falls_back():
    msg = (
        "fix: something\n\n"
        "Action-Origin: unknown_origin\n"
        "Review-Severity: unknown_severity\n"
        "Review-Iteration: not_a_number\n"
    )
    res = parse_commit_trailers(msg)
    assert res["action_origin"] == "initial_implementation"
    assert res["review_severity"] is None
    assert res["review_iteration"] is None


def test_parse_commit_trailers_all_fields():
    msg = (
        "fix: resolve reviewer comments\n\n"
        "Action-Origin: pr_review\n"
        "Review-Severity: critical\n"
        "Review-Iteration: 2\n"
        "Review-Finding-Ids: FIND-01, FIND-02\n"
        "Review-Disposition: applied\n"
        "Rejection-Reason: Not applicable\n"
        "Introduced-By-Action-Id: ACT-12345\n"
    )
    res = parse_commit_trailers(msg)
    assert res["action_origin"] == "pr_review"
    assert res["review_severity"] == "critical"
    assert res["review_iteration"] == 2
    assert res["review_finding_ids"] == ["FIND-01", "FIND-02"]
    assert res["review_disposition"] == "applied"
    assert res["rejection_reason"] == "Not applicable"
    assert res["introduced_by_action_id"] == "ACT-12345"


def test_format_commit_trailers():
    formatted = format_commit_trailers(
        action_origin="pr_review",
        review_severity="important",
        review_iteration=2,
        review_finding_ids=["FIND-1", "FIND-2"],
        review_disposition="applied",
        rejection_reason=None,
        introduced_by_action_id="ACT-999",
    )
    assert "Action-Origin: pr_review" in formatted
    assert "Review-Severity: important" in formatted
    assert "Review-Iteration: 2" in formatted
    assert "Review-Finding-Ids: FIND-1, FIND-2" in formatted
    assert "Review-Disposition: applied" in formatted
    assert "Introduced-By-Action-Id: ACT-999" in formatted


def test_extract_action_provenance_from_commit(monkeypatch):
    def fake_run(*_args, **_kwargs):
        return subprocess.CompletedProcess(
            args=[],
            returncode=0,
            stdout="feat: add ledger\n\nAction-Origin: operator\nReview-Severity: nit\n",
        )

    monkeypatch.setattr(subprocess, "run", fake_run)
    res = extract_action_provenance_from_commit(repo_dir="/mock/dir", commit_ref="HEAD")
    assert res["action_origin"] == "operator"
    assert res["review_severity"] == "nit"


def test_append_action_and_summary_records(tmp_path):
    ledger_file = str(tmp_path / "holon-knowledge" / "ledger" / "executions.jsonl")

    act = ActionRecord(
        action_id="ACT-001",
        execution_id="E-001",
        action="Execute unit test",
        category="test",
        target="test_ledger.py",
        outcome="success",
    )
    append_action_record(ledger_file, act)

    summ = SummaryRecord(
        execution_id="E-001",
        plan_branch="I-test/P-test/_",
        agent="antigravity-agent",
        model="gemini-3.8-flash",
        status="success",
    )
    append_summary_record(ledger_file, summ)

    lines = read_merged_rows(ledger_file)

    assert len(lines) == 2
    assert lines[0]["entry_type"] == "action"
    assert lines[0]["action_id"] == "ACT-001"
    assert lines[1]["entry_type"] == "summary"
    assert lines[1]["execution_id"] == "E-001"


@pytest.fixture
def sample_records():
    return [
        {
            "entry_type": "action",
            "action_id": "ACT-1",
            "execution_id": "E-10",
            "action": "Refactor query filter loop",
            "category": "code",
            "target": "apps/sandbox-executor/src/sandbox_executor/ledger.py",
            "outcome": "success",
            "labels": ["refactor", "core"],
            "action_origin": "initial_implementation",
            "created_at": "2026-10-12T10:00:00Z",
        },
        {
            "entry_type": "action",
            "action_id": "ACT-2",
            "execution_id": "E-10",
            "action": "Run unit test suite",
            "category": "test",
            "target": "test_ledger_query.py",
            "outcome": "failure",
            "error_context": "AssertionError: expected 1 got 2",
            "mistake_category": "off_by_one",
            "labels": ["ci", "tests"],
            "action_origin": "ci_fix",
            "created_at": "2026-10-12T10:05:00Z",
        },
        {
            "entry_type": "action",
            "action_id": "ACT-3",
            "execution_id": "E-11",
            "action": "Apply security null check",
            "category": "code",
            "target": "cli.py",
            "outcome": "success",
            "labels": ["security", "review"],
            "action_origin": "pr_review",
            "review_severity": "critical",
            "review_iteration": 2,
            "review_finding_ids": ["FIND-99"],
            "created_at": "2026-10-12T11:00:00Z",
        },
        {
            "entry_type": "action",
            "action_id": "ACT-4",
            "execution_id": "E-11",
            "action": "Update schema docs",
            "category": "doc",
            "target": "docs/ledger_schema.md",
            "outcome": "success",
            "labels": ["documentation"],
            "action_origin": "pr_review",
            "review_severity": "nit",
            "created_at": "2026-10-12T11:10:00Z",
        },
        {
            "execution_id": "E-10",
            "plan_branch": "I-test/P-test-10/_",
            "agent": "antigravity-agent",
            "model": "gemini-3.8-flash-medium",
            "status": "failure",
            "summary": "Plan execution failed",
            "created_at": "2026-10-12T10:06:00Z",
        },
        {
            "entry_type": "summary",
            "execution_id": "E-11",
            "plan_branch": "I-test/P-test-11/_",
            "agent": "antigravity-agent",
            "model": "gemini-3.8-flash-medium",
            "status": "success",
            "summary": "Plan executed successfully",
            "created_at": "2026-10-12T11:15:00Z",
        },
    ]


@pytest.fixture
def sample_ledger_file(tmp_path, sample_records):
    ledger_file = tmp_path / "executions.jsonl"
    ledger_file.write_text("".join(json.dumps(rec) + "\n" for rec in sample_records), encoding="utf-8")
    return str(ledger_file)


def test_query_all(sample_ledger_file):
    res = query_ledger(sample_ledger_file)
    assert len(res) == 6


def test_query_filter_entry_type_action(sample_ledger_file):
    res = query_ledger(sample_ledger_file, entry_type="action")
    assert len(res) == 4
    for r in res:
        assert r["entry_type"] == "action"


def test_query_filter_entry_type_summary(sample_ledger_file):
    res = query_ledger(sample_ledger_file, entry_type="summary")
    assert len(res) == 2
    # why: legacy summary rows predate entry_type and must still count as summaries
    exec_ids = [r["execution_id"] for r in res]
    assert "E-10" in exec_ids
    assert "E-11" in exec_ids


def test_query_filter_category(sample_ledger_file):
    res = query_ledger(sample_ledger_file, category="code")
    assert len(res) == 2
    assert [r["action_id"] for r in res] == ["ACT-1", "ACT-3"]


def test_query_filter_labels(sample_ledger_file):
    res = query_ledger(sample_ledger_file, labels="core, security")
    assert len(res) == 2
    assert [r["action_id"] for r in res] == ["ACT-1", "ACT-3"]


def test_query_filter_target_substring(sample_ledger_file):
    res = query_ledger(sample_ledger_file, target="ledger_schema")
    assert len(res) == 1
    assert res[0]["action_id"] == "ACT-4"


def test_query_filter_outcome(sample_ledger_file):
    res = query_ledger(sample_ledger_file, outcome="failure")
    failed_rows = [(r.get("action_id"), r["execution_id"]) for r in res]
    assert failed_rows == [("ACT-2", "E-10"), (None, "E-10")]


def test_query_filter_origin(sample_ledger_file):
    res = query_ledger(sample_ledger_file, origin="pr_review")
    assert len(res) == 2
    assert [r["action_id"] for r in res] == ["ACT-3", "ACT-4"]


def test_query_filter_review_severity(sample_ledger_file):
    res = query_ledger(sample_ledger_file, review_severity="critical")
    assert len(res) == 1
    assert res[0]["action_id"] == "ACT-3"


def test_query_filter_keyword_search(sample_ledger_file):
    res = query_ledger(sample_ledger_file, query="AssertionError")
    assert len(res) == 1
    assert res[0]["action_id"] == "ACT-2"


def test_query_filter_limit(sample_ledger_file):
    res = query_ledger(sample_ledger_file, limit=2)
    assert len(res) == 2


def test_query_nonexistent_file():
    res = query_ledger("/nonexistent/file.jsonl")
    assert res == []


def test_query_corrupted_lines_resilience(tmp_path):
    ledger_path = tmp_path / "corrupted.jsonl"
    valid_row = json.dumps(
        {
            "entry_type": "action",
            "action_id": "ACT-OK",
            "action": "Valid action",
            "category": "code",
            "target": "a.py",
            "outcome": "success",
        }
    )
    ledger_path.write_text(f"\ncorrupted json {{ line\n{valid_row}\nanother bad line\n", encoding="utf-8")
    results = query_ledger(str(ledger_path))
    assert len(results) == 1
    assert results[0]["action_id"] == "ACT-OK"


def test_query_string_encoded_labels(tmp_path):
    ledger_path = tmp_path / "str_labels.jsonl"
    row = {
        "entry_type": "action",
        "action_id": "ACT-STR-LBL",
        "action": "String label action",
        "category": "code",
        "labels": "refactor, database",
        "target": "db.py",
        "outcome": "success",
    }
    ledger_path.write_text(json.dumps(row) + "\n", encoding="utf-8")
    results = query_ledger(str(ledger_path), labels="database")
    assert len(results) == 1
    assert results[0]["action_id"] == "ACT-STR-LBL"


def test_query_outcome_failed_maps_to_failure(tmp_path):
    ledger_path = tmp_path / "legacy_failed.jsonl"
    row = {
        "entry_type": "summary",
        "execution_id": "E-FAILED-LEGACY",
        "plan_branch": "I-test/P-test/_",
        "agent": "antigravity-agent",
        "model": "gemini",
        "status": "failed",
        "summary": "Old failed status",
    }
    ledger_path.write_text(json.dumps(row) + "\n", encoding="utf-8")
    results = query_ledger(str(ledger_path), outcome="failure")
    assert len(results) == 1
    assert results[0]["execution_id"] == "E-FAILED-LEGACY"


def test_format_query_results_table(sample_records):
    records = [sample_records[0], sample_records[1]]
    table = format_query_results_table(records)
    assert "Timestamp" in table
    assert "Action/Summary" in table
    assert "Refactor query filter loop" in table
    assert "Run unit test suite" in table


def test_format_query_results_table_empty():
    table = format_query_results_table([])
    assert table == "No matching ledger records found."


@pytest.fixture
def cli_ledger_file(tmp_path):
    ledger_file = tmp_path / "executions.jsonl"
    records = [
        {
            "entry_type": "action",
            "action_id": "ACT-CLI-1",
            "execution_id": "E-CLI-1",
            "action": "Run CLI integration",
            "category": "test",
            "target": "cli.py",
            "outcome": "success",
            "action_origin": "operator",
            "created_at": "2026-10-12T12:00:00Z",
        }
    ]
    ledger_file.write_text("".join(json.dumps(r) + "\n" for r in records), encoding="utf-8")
    return str(ledger_file)


def test_cli_ledger_query_json(cli_ledger_file, monkeypatch, capsys):
    argv = [
        "holon",
        "ledger",
        "query",
        "--ledger-file",
        cli_ledger_file,
        "--entry-type",
        "action",
        "--json",
    ]
    monkeypatch.setattr(sys, "argv", argv)
    with pytest.raises(SystemExit) as exc_info:
        cli_main()
    assert exc_info.value.code == 0

    output = json.loads(capsys.readouterr().out)
    assert len(output) == 1
    assert output[0]["action_id"] == "ACT-CLI-1"


def test_cli_ledger_query_table(cli_ledger_file, monkeypatch, capsys):
    argv = [
        "holon",
        "ledger",
        "query",
        "--ledger-file",
        cli_ledger_file,
        "--category",
        "test",
    ]
    monkeypatch.setattr(sys, "argv", argv)
    with pytest.raises(SystemExit) as exc_info:
        cli_main()
    assert exc_info.value.code == 0

    out_str = capsys.readouterr().out
    assert "Run CLI integration" in out_str


def test_cli_ledger_query_nonexistent_file(tmp_path, monkeypatch, capsys):
    argv = [
        "holon",
        "ledger",
        "query",
        "--ledger-file",
        str(tmp_path / "missing.jsonl"),
    ]
    monkeypatch.setattr(sys, "argv", argv)
    with pytest.raises(SystemExit) as exc_info:
        cli_main()
    assert exc_info.value.code == 1
    assert "does not exist" in capsys.readouterr().err


def test_cli_ledger_query_fragment_only_ledger(tmp_path, monkeypatch, capsys):
    ledger_file = tmp_path / "holon-knowledge" / "ledger" / "executions.jsonl"
    fragment = ledger_file.parent / "pending" / "executions" / "I-1.jsonl"
    fragment.parent.mkdir(parents=True)
    fragment.write_text(
        json.dumps({"execution_id": "E-FRAG-1", "created_at": "2026-11-01T00:00:00Z"}) + "\n",
        encoding="utf-8",
    )
    argv = ["holon", "ledger", "query", "--ledger-file", str(ledger_file), "--json"]
    monkeypatch.setattr(sys, "argv", argv)
    with pytest.raises(SystemExit) as exc_info:
        cli_main()
    assert exc_info.value.code == 0
    assert [row["execution_id"] for row in json.loads(capsys.readouterr().out)] == ["E-FRAG-1"]


def test_atomic_ledger_append_success(tmp_path):
    ledger_path = str(tmp_path / "sub" / "test_atomic.jsonl")
    with atomic_ledger_append(ledger_path) as f:
        f.write(json.dumps({"test": "value"}) + "\n")
    assert os.path.exists(ledger_path)
    with open(ledger_path, encoding="utf-8") as f:
        lines = [json.loads(line) for line in f if line.strip()]
    assert len(lines) == 1
    assert lines[0] == {"test": "value"}


def test_atomic_ledger_append_fsync_called(tmp_path, monkeypatch):
    fsync_calls = []
    monkeypatch.setattr("sandbox_executor.ledger.lock.os.fsync", lambda fd: fsync_calls.append(fd))
    ledger_path = str(tmp_path / "test_fsync.jsonl")
    with atomic_ledger_append(ledger_path) as f:
        f.write(json.dumps({"fsync": True}) + "\n")
    assert len(fsync_calls) >= 1


@pytest.mark.skipif(sys.platform == "win32", reason="fcntl advisory locking requires POSIX")
def test_atomic_ledger_contention_and_backoff(tmp_path, monkeypatch):
    ledger_path = str(tmp_path / "test_contention.jsonl")
    calls = []

    import fcntl as real_fcntl

    original_flock = real_fcntl.flock

    def fake_flock(fd, op):
        if op & real_fcntl.LOCK_EX:
            calls.append(op)
            if len(calls) < 3:
                raise BlockingIOError(11, "Resource temporarily unavailable")
        return original_flock(fd, op)

    monkeypatch.setattr("sandbox_executor.ledger.lock.fcntl.flock", fake_flock)
    with atomic_ledger_append(ledger_path, timeout=5.0, initial_delay=0.01) as f:
        f.write(json.dumps({"retry": "success"}) + "\n")

    assert len(calls) >= 3
    with open(ledger_path, encoding="utf-8") as f:
        data = json.loads(f.readline())
    assert data == {"retry": "success"}


@pytest.mark.skipif(sys.platform == "win32", reason="fcntl advisory locking requires POSIX")
def test_atomic_ledger_timeout(tmp_path, monkeypatch):
    ledger_path = str(tmp_path / "test_timeout.jsonl")

    def fake_flock(fd, op):
        import fcntl as real_fcntl

        if op & real_fcntl.LOCK_EX:
            raise BlockingIOError(11, "Resource temporarily unavailable")

    monkeypatch.setattr("sandbox_executor.ledger.lock.fcntl.flock", fake_flock)
    with (
        pytest.raises(TimeoutError, match="Timed out waiting for exclusive lock"),
        atomic_ledger_append(ledger_path, timeout=0.1, initial_delay=0.01),
    ):
        pass


def test_atomic_ledger_non_posix_fallback(tmp_path, monkeypatch, caplog):
    ledger_path = str(tmp_path / "test_fallback.jsonl")
    monkeypatch.setattr("sandbox_executor.ledger.lock.fcntl", None)
    with (
        caplog.at_level(logging.WARNING, logger="sandbox_executor.ledger"),
        atomic_ledger_append(ledger_path) as f,
    ):
        f.write(json.dumps({"fallback": True}) + "\n")
    assert any("Advisory file locking" in rec.getMessage() for rec in caplog.records)
    with open(ledger_path, encoding="utf-8") as f:
        data = json.loads(f.readline())
    assert data == {"fallback": True}


def test_concurrent_multithreaded_appends(tmp_path):
    ledger_path = str(tmp_path / "test_threads.jsonl")
    num_threads = 10
    records_per_thread = 20
    barrier = threading.Barrier(num_threads)
    errors = []

    def worker(thread_idx: int):
        try:
            barrier.wait(timeout=5.0)
            for item_idx in range(records_per_thread):
                with atomic_ledger_append(ledger_path, timeout=10.0, initial_delay=0.005) as f:
                    record = {"thread": thread_idx, "item": item_idx, "payload": "x" * 100}
                    f.write(json.dumps(record) + "\n")
        except Exception as e:
            errors.append(e)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(num_threads)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=15.0)

    assert errors == []
    with open(ledger_path, encoding="utf-8") as f:
        lines = [line.strip() for line in f if line.strip()]

    assert len(lines) == num_threads * records_per_thread
    parsed = [json.loads(line) for line in lines]
    for t_idx in range(num_threads):
        t_items = [p["item"] for p in parsed if p["thread"] == t_idx]
        assert len(t_items) == records_per_thread
        assert sorted(t_items) == list(range(records_per_thread))


def test_parse_labels_handles_strings_lists_and_other_values():
    assert parse_labels(" UI , ,db") == ["ui", "db"]
    assert parse_labels(["Api", " ", 7]) == ["api", "7"]
    assert parse_labels(None) == []
    assert parse_labels({"ui": 1}) == []


@pytest.mark.parametrize(
    ("rec", "wanted", "expected"),
    [
        ({}, "summary", True),
        ({}, "action", False),
        ({"entry_type": "Action"}, "ACTION", True),
        ({"entry_type": "action"}, "all", True),
        ({"entry_type": "action"}, None, True),
        ({"entry_type": "action"}, "", True),
    ],
)
def test_entry_type_defaults_to_summary_and_all_matches_everything(rec, wanted, expected):
    assert match_entry_type(rec, wanted) is expected


def test_entry_type_always_reads_the_record():
    with pytest.raises(AttributeError):
        match_entry_type(["not", "a", "mapping"], None)


@pytest.mark.parametrize(
    ("rec", "wanted", "expected"),
    [
        ({"labels": "ui, db"}, ["db"], True),
        ({"labels": ["UI", "api"]}, ["api", "x"], True),
        ({"labels": ["ui"]}, ["db"], False),
        ({"labels": 42}, ["42"], False),
        ({}, ["ui"], False),
    ],
)
def test_labels_match_any_of_string_or_list_labels(rec, wanted, expected):
    assert match_labels(rec, wanted) is expected


@pytest.mark.parametrize(
    ("rec", "wanted", "expected"),
    [
        ({"outcome": "failed"}, "failure", True),
        ({"outcome": "failure"}, "FAILED", True),
        ({"status": "Failed"}, "failure", True),
        ({"outcome": "success"}, "failure", False),
        ({"status": "success"}, "Success", True),
        ({"outcome": "failed"}, "success", False),
        ({}, "success", False),
    ],
)
def test_outcome_treats_failure_and_failed_as_synonyms(rec, wanted, expected):
    assert match_outcome(rec, wanted) is expected


def test_case_insensitive_field_predicates():
    assert match_category({"category": "Code"}, "code")
    assert not match_category({}, "code")
    assert match_origin({"action_origin": "pr_review"}, "PR_REVIEW")
    assert not match_origin({"action_origin": "ci_fix"}, "pr_review")
    assert match_review_severity({"review_severity": "Nit"}, "nit")
    with pytest.raises(AttributeError):
        match_review_severity({"review_severity": None}, "nit")


def test_target_matches_target_or_plan_branch_substring():
    assert match_target({"target": "src/App.py"}, "app")
    assert match_target({"plan_branch": "I-1/P-2/_"}, "p-2")
    assert not match_target({"target": "docs"}, "src")


@pytest.mark.parametrize(
    "field_name",
    [
        "action",
        "summary",
        "target",
        "error_context",
        "mistake_category",
        "execution_id",
        "action_id",
        "event_type",
        "plan_branch",
    ],
)
def test_text_searches_every_searchable_field(field_name):
    assert match_text({field_name: "Needle in hay"}, "NEEDLE")


def test_text_ignores_non_searchable_fields():
    assert not match_text({"agent": "needle"}, "needle")


def test_predicate_table_covers_every_filter_field_except_limit():
    query_fields = {f.name for f in dataclasses.fields(LedgerQuery)} - {"limit"}
    assert {name for name, _ in FILTER_PREDICATES} == query_fields


def test_ledger_query_activates_only_filters_in_use():
    spec = LedgerQuery(labels=" , ", outcome="success", limit=3)
    assert spec.predicates() == [(match_entry_type, None), (match_outcome, "success")]
    assert LedgerQuery(labels="A,b").predicates()[1] == (match_labels, ["a", "b"])
