import concurrent.futures
import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from sandbox_executor.ledger import (
    LedgerLock,
    append_action_ledger,
    append_action_record,
    append_execution_record,
    atomic_ledger_append,
    try_append_action_record,
)


def test_ledger_lock_acquires_writes_and_releases_cleanly() -> None:
    with tempfile.TemporaryDirectory() as tmpdir:
        ledger_file = os.path.join(tmpdir, "test.jsonl")

        with LedgerLock(ledger_file) as f:
            f.write(json.dumps({"test": 1}) + "\n")

        assert os.path.exists(ledger_file)
        with open(ledger_file, encoding="utf-8") as f:
            lines = f.readlines()
        assert len(lines) == 1
        assert json.loads(lines[0]) == {"test": 1}


def test_ledger_lock_raises_timeout_error_while_lock_is_held() -> None:
    with tempfile.TemporaryDirectory() as tmpdir:
        ledger_file = os.path.join(tmpdir, "test.jsonl")

        with (
            LedgerLock(ledger_file) as _,
            pytest.raises(TimeoutError) as exc_info,
            LedgerLock(ledger_file, timeout=0.1, initial_delay=0.01),
        ):
            pass
        assert "Timed out waiting for exclusive lock" in str(exc_info.value)


def test_atomic_ledger_append_context_manager() -> None:
    with tempfile.TemporaryDirectory() as tmpdir:
        ledger_file = os.path.join(tmpdir, "test.jsonl")

        with atomic_ledger_append(ledger_file) as f:
            f.write(json.dumps({"action": "first"}) + "\n")

        with atomic_ledger_append(ledger_file) as f:
            f.write(json.dumps({"action": "second"}) + "\n")

        with open(ledger_file, encoding="utf-8") as f:
            lines = [json.loads(line) for line in f if line.strip()]

        assert len(lines) == 2
        assert lines[0]["action"] == "first"
        assert lines[1]["action"] == "second"


def test_canonical_append_aliases_write_action_and_execution_records() -> None:
    with tempfile.TemporaryDirectory() as tmpdir:
        actions_file = os.path.join(tmpdir, "actions.jsonl")
        executions_file = os.path.join(tmpdir, "executions.jsonl")

        act = append_action_ledger(
            actions_file,
            {
                "execution_id": "E-test-1",
                "action": "build_package",
                "category": "build",
                "target": "package",
                "outcome": "success",
            },
        )
        assert act["action"] == "build_package"
        assert act["entry_type"] == "action"

        summ = append_execution_record(
            executions_file,
            {
                "execution_id": "E-test-1",
                "plan_branch": "P-test",
                "agent": "test-agent",
                "model": "test-model",
                "status": "success",
            },
        )
        assert summ["execution_id"] == "E-test-1"
        assert summ["entry_type"] == "summary"

        with open(actions_file, encoding="utf-8") as f:
            act_lines = f.readlines()
        assert len(act_lines) == 1
        assert json.loads(act_lines[0])["action"] == "build_package"


def test_ledger_lock_concurrent_worker_writes_never_interleave_lines() -> None:
    num_workers = 10
    writes_per_worker = 20
    total_expected = num_workers * writes_per_worker

    with tempfile.TemporaryDirectory() as tmpdir:
        ledger_file = os.path.join(tmpdir, "concurrent_ledger.jsonl")

        def worker_task(worker_id: int) -> None:
            for i in range(writes_per_worker):
                rec = {
                    "worker_id": worker_id,
                    "seq": i,
                    "payload": f"worker-{worker_id}-seq-{i}-" + ("x" * 50),
                    "timestamp": time.time(),
                }
                with LedgerLock(ledger_file, timeout=15.0) as f:
                    f.write(json.dumps(rec) + "\n")

        with concurrent.futures.ThreadPoolExecutor(max_workers=num_workers) as executor:
            futures = [executor.submit(worker_task, wid) for wid in range(num_workers)]
            concurrent.futures.wait(futures)
            for fut in futures:
                fut.result()

        assert os.path.exists(ledger_file)
        with open(ledger_file, encoding="utf-8") as f:
            raw_lines = f.readlines()

        assert len(raw_lines) == total_expected, f"Expected {total_expected} lines, got {len(raw_lines)}"

        seen_records: set[tuple[int, int]] = set()
        for idx, line in enumerate(raw_lines):
            try:
                parsed = json.loads(line)
            except Exception as e:
                pytest.fail(f"Line {idx} corrupted or interleaved: {line!r} (error: {e})")
            wid = parsed["worker_id"]
            seq = parsed["seq"]
            assert (wid, seq) not in seen_records, f"Duplicate record detected: worker {wid}, seq {seq}"
            seen_records.add((wid, seq))

        assert len(seen_records) == total_expected


_LARGE_PAYLOAD = "p" * 8192
# why: multi-worker CPU/I/O load with per-append fsync needs lock wait headroom above the 10.0s production default
_CONTENTION_LOCK_TIMEOUT = 60.0


def _review_record(worker_id: int, seq: int) -> dict:
    return {
        "action_id": f"ACT-REV-{worker_id}-{seq:04d}",
        "execution_id": f"REV-ITR-{seq + 1}-{worker_id}",
        "action": f"Review Loop iteration {seq + 1} evaluation for worker {worker_id}",
        "category": "code",
        "target": "I-1/P-2/E-3/_",
        "outcome": "success",
        "entry_type": "action",
        "action_origin": "pr_review",
        "review_severity": None,
        "review_iteration": seq + 1,
        "review_finding_ids": None,
        "labels": ["review", "review-loop", f"iteration-{seq + 1}"],
        "error_context": _LARGE_PAYLOAD,
        "created_at": "2026-10-23T00:00:00+00:00",
    }


def _process_append_worker(ledger_file: str, worker_id: int, count: int) -> None:
    for seq in range(count):
        append_action_record(
            ledger_file, _review_record(worker_id, seq), preserve_shape=True, timeout=_CONTENTION_LOCK_TIMEOUT
        )


_CHILD_APPEND_SCRIPT = (
    "import json, sys\n"
    "from pathlib import Path\n"
    "from sandbox_executor.ledger import append_action_record\n"
    "timeout = float(sys.argv[3])\n"
    "for record in json.loads(Path(sys.argv[2]).read_text(encoding='utf-8')):\n"
    "    append_action_record(sys.argv[1], record, preserve_shape=True, timeout=timeout)\n"
)


def _assert_clean_ledger(ledger_file: str, expected: int) -> None:
    with open(ledger_file, encoding="utf-8") as f:
        raw_lines = f.read().splitlines()
    assert len(raw_lines) == expected
    ids: set[str] = set()
    for idx, line in enumerate(raw_lines):
        try:
            row = json.loads(line)
        except json.JSONDecodeError as exc:
            pytest.fail(f"Line {idx} corrupted or interleaved: {line[:120]!r} ({exc})")
        assert row["error_context"] == _LARGE_PAYLOAD
        ids.add(row["action_id"])
    assert len(ids) == expected


def test_preserve_shape_keeps_key_order_and_extra_keys(tmp_path: Path) -> None:
    ledger_file = tmp_path / "executions.jsonl"
    record = {
        "action_id": "ACT-CAL-1-abcdef12",
        "execution_id": "CAL-P-1-1",
        "action": "Calibration report generated",
        "category": "doc",
        "target": "I-1/P-1/E-1/calibrated",
        "outcome": "success",
        "entry_type": "action",
        "action_origin": "calibration",
        "predicted_metrics": {"p_success": 0.8},
        "calibration_report_path": "plans/P-1_calibration.md",
    }
    written = append_action_record(str(ledger_file), record, preserve_shape=True)
    assert written == record
    assert ledger_file.read_text(encoding="utf-8") == json.dumps(record) + "\n"


def test_default_append_action_record_shape_unchanged(tmp_path: Path) -> None:
    ledger_file = tmp_path / "executions.jsonl"
    written = append_action_record(
        str(ledger_file),
        {"execution_id": "E-1", "action": "a", "category": "code", "target": "t", "outcome": "success", "x": 1},
    )
    assert "x" not in written
    assert written["event_type"] == "command_execution"
    assert list(written)[:6] == ["action_id", "execution_id", "action", "category", "target", "outcome"]


@pytest.mark.parametrize(
    "bad",
    [
        {"execution_id": "E-1", "action": "a", "category": "code", "target": "t"},
        {"execution_id": "E-1", "action": "a", "category": "code", "target": "t", "outcome": "maybe"},
        {
            "execution_id": "E-1",
            "action": "a",
            "category": "code",
            "target": "t",
            "outcome": "success",
            "action_origin": "nowhere",
        },
    ],
)
def test_preserve_shape_rejects_invalid_records_before_writing(tmp_path: Path, bad: dict) -> None:
    ledger_file = tmp_path / "executions.jsonl"
    with pytest.raises(ValueError):
        append_action_record(str(ledger_file), bad, preserve_shape=True)
    assert not ledger_file.exists()


def test_try_append_action_record_warns_on_failure(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level("WARNING", logger="sandbox_executor.ledger")
    blocker = tmp_path / "not-a-directory"
    blocker.write_text("", encoding="utf-8")
    ledger_file = str(blocker / "executions.jsonl")
    mirrored: list[str] = []

    result = try_append_action_record(ledger_file, _review_record(1, 0), label="unit test", log_fn=mirrored.append)

    assert result is None
    messages = [rec.getMessage() for rec in caplog.records if rec.levelname == "WARNING"]
    assert any(ledger_file in msg and "unit test" in msg and "ACT-REV-1-0000" in msg for msg in messages)
    assert len(mirrored) == 1 and ledger_file in mirrored[0]
    assert sorted(p.name for p in tmp_path.iterdir()) == ["not-a-directory"]


def test_try_append_action_record_redacts_credentials(tmp_path: Path) -> None:
    ledger_file = tmp_path / "executions.jsonl"
    sample_value = "ghp_" + "W" * 36
    record = {**_review_record(1, 0), "outcome": "failure", "error_context": f"push rejected for {sample_value}"}

    written = try_append_action_record(str(ledger_file), record, label="unit test")

    assert written is not None
    assert written["error_context"] == "push rejected for [REDACTED_SECRET]"
    assert list(written) == list(record)
    assert sample_value not in ledger_file.read_text(encoding="utf-8")


def test_try_append_action_record_redacts_credentials_in_failure_warning(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    caplog.set_level("WARNING", logger="sandbox_executor.ledger")
    sample_value = "ghp_" + "V" * 36

    def _fail(*_args: object, **_kwargs: object) -> None:
        raise OSError(f"remote said {sample_value}")

    monkeypatch.setattr("sandbox_executor.ledger.rows.append_action_record", _fail)
    mirrored: list[str] = []

    result = try_append_action_record(
        str(tmp_path / "executions.jsonl"), _review_record(1, 0), label="unit test", log_fn=mirrored.append
    )

    assert result is None
    messages = [rec.getMessage() for rec in caplog.records]
    assert any("*******" in msg for msg in messages)
    assert all(sample_value not in msg for msg in [*messages, *mirrored])


def test_concurrent_process_appends_do_not_interleave(tmp_path: Path) -> None:
    ledger_file = str(tmp_path / "executions.jsonl")
    payload_paths = [tmp_path / f"worker_{wid}.json" for wid in range(8)]
    for wid, path in enumerate(payload_paths):
        path.write_text(json.dumps([_review_record(wid, seq) for seq in range(20)]), encoding="utf-8")
    # why: fresh interpreters importing only sandbox_executor; forking a threaded xdist worker can hang,
    # why: and spawn cannot import this module under --import-mode=importlib
    child_env = {**os.environ, "PYTHONPATH": os.pathsep.join(p for p in sys.path if p)}
    procs = [
        subprocess.Popen(
            [sys.executable, "-c", _CHILD_APPEND_SCRIPT, ledger_file, str(path), str(_CONTENTION_LOCK_TIMEOUT)],
            env=child_env,
            stderr=subprocess.PIPE,
            text=True,
        )
        for path in payload_paths
    ]
    deadline = time.monotonic() + 120.0
    try:
        for wid, proc in enumerate(procs):
            returncode = proc.wait(timeout=max(1.0, deadline - time.monotonic()))
            stderr = proc.stderr.read() if proc.stderr is not None else ""
            assert returncode == 0, f"worker {wid} exited {returncode}: {stderr}"
    finally:
        for proc in procs:
            if proc.poll() is None:
                proc.kill()
                proc.wait()
    _assert_clean_ledger(ledger_file, 160)


def _install_fake_lock_clock(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    from sandbox_executor.ledger import lock as lock_mod

    now = 0.0
    sleeps: list[float] = []

    def fake_monotonic() -> float:
        return now

    def fake_sleep(duration: float) -> None:
        nonlocal now
        sleeps.append(duration)
        now += duration

    monkeypatch.setattr(lock_mod, "time", SimpleNamespace(monotonic=fake_monotonic, sleep=fake_sleep))
    monkeypatch.setattr(lock_mod, "random", SimpleNamespace(uniform=lambda _low, _high: 1.0))
    return sleeps


def test_ledger_lock_clamps_backoff_sleep_to_timeout_deadline(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ledger_file = str(tmp_path / "test.jsonl")
    sleeps = _install_fake_lock_clock(monkeypatch)
    with (
        LedgerLock(ledger_file),
        pytest.raises(TimeoutError),
        LedgerLock(ledger_file, timeout=0.1, initial_delay=1.0, max_delay=2.0),
    ):
        pass
    assert sleeps == [pytest.approx(0.1)]


def test_ledger_lock_clamps_final_backoff_step_to_remaining_deadline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ledger_file = str(tmp_path / "test.jsonl")
    sleeps = _install_fake_lock_clock(monkeypatch)
    with (
        LedgerLock(ledger_file),
        pytest.raises(TimeoutError),
        LedgerLock(ledger_file, timeout=0.15, initial_delay=0.1, max_delay=2.0),
    ):
        pass
    assert sleeps == [pytest.approx(0.1), pytest.approx(0.05)]


def test_ledger_lock_resets_backoff_when_file_progresses(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from sandbox_executor.ledger import lock as lock_mod

    ledger_file = str(tmp_path / "test.jsonl")
    attempts = 0
    sizes = iter([0, 0, 0, 128])
    observed_delays: list[float] = []

    def fake_flock(_fd: int, op: int) -> None:
        nonlocal attempts
        if op == (lock_mod.fcntl.LOCK_EX | lock_mod.fcntl.LOCK_NB):
            attempts += 1
            if attempts <= 3:
                raise BlockingIOError

    def fake_sleep(self: LedgerLock, delay: float, _remaining: float) -> float:
        observed_delays.append(delay)
        return min(delay * 2, self.max_delay)

    monkeypatch.setattr(lock_mod.fcntl, "flock", fake_flock)
    monkeypatch.setattr(lock_mod, "_file_size", lambda _fd: next(sizes))
    monkeypatch.setattr(LedgerLock, "_sleep_with_backoff", fake_sleep)

    with LedgerLock(ledger_file, timeout=5.0, initial_delay=0.02, max_delay=0.5):
        pass
    assert observed_delays == [0.02, 0.04, 0.02]


def test_concurrent_thread_appends_do_not_interleave(tmp_path: Path) -> None:
    ledger_file = str(tmp_path / "executions.jsonl")
    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as executor:
        futures = [executor.submit(_process_append_worker, ledger_file, wid, 50) for wid in range(8)]
        for fut in futures:
            fut.result()
    _assert_clean_ledger(ledger_file, 400)


def test_append_action_record_forwards_explicit_timeout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ledger_file = str(tmp_path / "executions.jsonl")
    sleeps = _install_fake_lock_clock(monkeypatch)
    with LedgerLock(ledger_file), pytest.raises(TimeoutError):
        append_action_record(ledger_file, _review_record(1, 0), preserve_shape=True, timeout=0.05)
    assert sum(sleeps) == pytest.approx(0.05)
    assert all(duration > 0.0 for duration in sleeps)


def test_append_action_record_omitted_timeout_uses_default(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from sandbox_executor.ledger import rows as rows_mod

    ledger_file = str(tmp_path / "executions.jsonl")
    captured_kwargs: dict[str, object] = {}
    original_append = rows_mod.atomic_ledger_append

    def spy_atomic_ledger_append(path: str, **kwargs: object) -> object:
        captured_kwargs.update(kwargs)
        return original_append(path, **kwargs)

    monkeypatch.setattr(rows_mod, "atomic_ledger_append", spy_atomic_ledger_append)
    append_action_record(ledger_file, _review_record(1, 0), preserve_shape=True)
    assert "timeout" not in captured_kwargs
