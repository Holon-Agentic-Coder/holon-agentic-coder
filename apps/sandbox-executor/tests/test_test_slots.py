import io
import json
import os
import subprocess
import threading
from collections.abc import Callable
from pathlib import Path

import pytest
from sandbox_executor.entrypoint.test_measurement import run_test_task
from sandbox_executor.flow.review import consolidated_verification
from sandbox_executor.test_slots import SLOT_DIR_NAME, SlotSettings, _discard, _holder, full_suite_slot

HOST = "host-a"


class FakeClock:
    def __init__(self, now: float = 1_000_000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


def _workspace(tmp_path: Path) -> Path:
    (tmp_path / "repo" / ".git").mkdir(parents=True)
    return tmp_path / "repo"


def _slot_root(workspace: Path) -> Path:
    return workspace / ".git" / SLOT_DIR_NAME


def _settings(clock: FakeClock, **overrides: object) -> SlotSettings:
    values: dict[str, object] = {
        "count": 2,
        "wait_seconds": 60.0,
        "clock": clock,
        "sleep": lambda seconds: setattr(clock, "now", clock.now + seconds),
        "hostname": HOST,
        "pid": 4242,
        "pid_alive": lambda pid: True,
        "stream": io.StringIO(),
    }
    values.update(overrides)
    return SlotSettings(**values)  # type: ignore[arg-type]


def _stderr_of(settings: SlotSettings) -> str:
    assert isinstance(settings.stream, io.StringIO)
    return settings.stream.getvalue()


def _plant_slot(root: Path, index: int, owner: dict[str, object] | str) -> Path:
    slot = root / f"slot-{index}"
    slot.mkdir(parents=True)
    (slot / "owner.json").write_text(owner if isinstance(owner, str) else json.dumps(owner), encoding="utf-8")
    return slot


def _owner(clock: FakeClock, *, hostname: str = HOST, pid: int = 99, expires_in: float = 600.0) -> dict[str, object]:
    return {
        "pid": pid,
        "hostname": hostname,
        "token": "other",
        "acquired_at": clock.now,
        "expires_at": clock.now + expires_in,
    }


def test_third_run_waits_until_a_holder_releases(tmp_path: Path) -> None:
    workspace = _workspace(tmp_path)
    clock = FakeClock()
    first = full_suite_slot(str(workspace), 900, _settings(clock))
    second = full_suite_slot(str(workspace), 900, _settings(clock))
    assert first.__enter__() == str(_slot_root(workspace) / "slot-0")
    assert second.__enter__() == str(_slot_root(workspace) / "slot-1")

    def release_first(seconds: float) -> None:
        clock.now += seconds
        first.__exit__(None, None, None)

    third_settings = _settings(clock, sleep=release_first)
    with full_suite_slot(str(workspace), 900, third_settings) as slot:
        assert slot == str(_slot_root(workspace) / "slot-0")
    second.__exit__(None, None, None)

    assert _stderr_of(third_settings).splitlines() == [
        "step start: tests:slot-wait",
        "step end: tests:slot-wait (slot-0, 2 s)",
    ]
    assert sorted(os.listdir(_slot_root(workspace))) == []


def test_owner_record_carries_the_lease(tmp_path: Path) -> None:
    workspace = _workspace(tmp_path)
    clock = FakeClock()
    with full_suite_slot(str(workspace), 900, _settings(clock)) as slot:
        assert slot is not None
        owner = json.loads(Path(slot, "owner.json").read_text(encoding="utf-8"))
    assert (owner["pid"], owner["hostname"], owner["acquired_at"]) == (4242, HOST, clock.now)
    assert owner["expires_at"] == clock.now + 960
    assert owner["token"]


def test_slot_is_released_when_the_run_raises(tmp_path: Path) -> None:
    workspace = _workspace(tmp_path)
    with pytest.raises(RuntimeError, match="boom"), full_suite_slot(str(workspace), 900, _settings(FakeClock())):
        raise RuntimeError("boom")
    assert os.listdir(_slot_root(workspace)) == []


@pytest.mark.parametrize(
    ("owner_of", "pid_alive"),
    [
        (lambda clock: _owner(clock, expires_in=-1.0), lambda pid: True),
        (lambda clock: _owner(clock, pid=99), lambda pid: pid != 99),
        (lambda clock: "{not json", lambda pid: True),
    ],
    ids=["expired-lease", "same-host-dead-pid", "unreadable-owner-past-grace"],
)
def test_stale_slot_left_by_a_crashed_holder_is_reclaimed(
    tmp_path: Path, owner_of: Callable[[FakeClock], object], pid_alive: Callable[[int], bool]
) -> None:
    workspace = _workspace(tmp_path)
    clock = FakeClock()
    stale = _plant_slot(_slot_root(workspace), 0, owner_of(clock))  # type: ignore[arg-type]
    os.utime(stale, (clock.now - 120, clock.now - 120))
    _plant_slot(_slot_root(workspace), 1, _owner(clock, pid=100))

    settings = _settings(clock, pid_alive=pid_alive)
    with full_suite_slot(str(workspace), 900, settings) as slot:
        assert slot == str(stale)
        assert json.loads((stale / "owner.json").read_text(encoding="utf-8"))["pid"] == 4242
    assert "(slot-0, 0 s)" in _stderr_of(settings)
    assert sorted(os.listdir(_slot_root(workspace))) == ["slot-1"]


def test_fresh_slot_without_owner_and_live_foreign_holder_are_kept(tmp_path: Path) -> None:
    workspace = _workspace(tmp_path)
    unowned = _slot_root(workspace) / "slot-0"
    unowned.mkdir(parents=True)
    clock = FakeClock(now=os.stat(unowned).st_mtime)
    _plant_slot(_slot_root(workspace), 1, _owner(clock, hostname="host-b"))

    settings = _settings(clock, wait_seconds=4.0, pid_alive=lambda pid: False)
    with full_suite_slot(str(workspace), 900, settings) as slot:
        assert slot is None
    assert sorted(os.listdir(_slot_root(workspace))) == ["slot-0", "slot-1"]


def test_wait_deadline_runs_without_a_slot(tmp_path: Path) -> None:
    workspace = _workspace(tmp_path)
    clock = FakeClock()
    for index in (0, 1):
        _plant_slot(_slot_root(workspace), index, _owner(clock))
    ran = []

    settings = _settings(clock, wait_seconds=10.0)
    with full_suite_slot(str(workspace), 900, settings) as slot:
        ran.append(slot)
    assert ran == [None]
    assert _stderr_of(settings).splitlines()[-1] == "step end: tests:slot-wait (timeout, ran without a slot, 10 s)"
    assert sorted(os.listdir(_slot_root(workspace))) == ["slot-0", "slot-1"]


def test_a_cancelled_wait_returns_no_slot_and_leaves_no_lease(tmp_path: Path) -> None:
    workspace = _workspace(tmp_path)
    clock = FakeClock()
    for index in (0, 1):
        _plant_slot(_slot_root(workspace), index, _owner(clock))
    cancelled = threading.Event()
    polls: list[float] = []

    def cancel_on_second_poll(seconds: float) -> None:
        polls.append(seconds)
        if len(polls) == 2:
            cancelled.set()

    settings = _settings(clock, wait_seconds=3600.0, sleep=cancel_on_second_poll)
    with full_suite_slot(str(workspace), 900, settings, cancelled=cancelled) as slot:
        assert slot is None
    assert len(polls) == 2
    assert _stderr_of(settings).splitlines()[-1] == "step end: tests:slot-wait (cancelled, 0 s)"
    assert sorted(os.listdir(_slot_root(workspace))) == ["slot-0", "slot-1"]


def test_an_already_cancelled_request_never_takes_a_free_slot(tmp_path: Path) -> None:
    workspace = _workspace(tmp_path)
    cancelled = threading.Event()
    cancelled.set()

    with full_suite_slot(str(workspace), 900, _settings(FakeClock()), cancelled=cancelled) as slot:
        assert slot is None
    assert os.listdir(_slot_root(workspace)) == []


def test_disabled_limit_takes_no_slot_and_logs_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    workspace = _workspace(tmp_path)
    monkeypatch.setenv("HOLON_TEST_SLOTS", "0")
    with full_suite_slot(str(workspace), 900) as slot:
        assert slot is None
    assert not _slot_root(workspace).exists()
    assert capsys.readouterr().err == ""


def test_invalid_settings_keep_the_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOLON_TEST_SLOTS", "two")
    monkeypatch.setenv("HOLON_TEST_SLOT_WAIT_SECONDS", "-5")
    settings = SlotSettings.from_environment()
    assert (settings.count, settings.wait_seconds) == (2, 3600.0)


def _unresolvable(tmp_path: Path) -> Path:
    return tmp_path


def _unwritable(tmp_path: Path) -> Path:
    workspace = _workspace(tmp_path)
    _slot_root(workspace).write_text("occupied", encoding="utf-8")
    return workspace


def _dangling_pointer(tmp_path: Path) -> Path:
    (tmp_path / ".git").write_text("gitdir: missing/worktrees/w\n", encoding="utf-8")
    return tmp_path


@pytest.mark.parametrize("make_workspace", [_unresolvable, _unwritable, _dangling_pointer])
def test_unavailable_slot_dir_runs_without_a_slot(tmp_path: Path, make_workspace: Callable[[Path], Path]) -> None:
    workspace = make_workspace(tmp_path)
    settings = _settings(FakeClock())
    with full_suite_slot(str(workspace), 900, settings) as slot:
        assert slot is None
    assert _stderr_of(settings).splitlines() == [
        "step start: tests:slot-wait",
        "step end: tests:slot-wait (slot dir unavailable, ran without a slot, 0 s)",
    ]
    assert not (tmp_path / "missing").exists()


def test_linked_worktree_shares_the_common_dir_slots(tmp_path: Path) -> None:
    common = tmp_path / "main" / ".git"
    git_dir = common / "worktrees" / "linked"
    git_dir.mkdir(parents=True)
    (git_dir / "commondir").write_text("../..\n", encoding="utf-8")
    linked = tmp_path / "linked"
    linked.mkdir()
    (linked / ".git").write_text(f"gitdir: {git_dir}\n", encoding="utf-8")

    with full_suite_slot(str(linked), 900, _settings(FakeClock())) as slot:
        assert slot == str(common / SLOT_DIR_NAME / "slot-0")


def test_release_keeps_a_slot_whose_owner_token_changed(tmp_path: Path) -> None:
    workspace = _workspace(tmp_path)
    clock = FakeClock()
    with full_suite_slot(str(workspace), 900, _settings(clock)) as slot:
        assert slot is not None
        Path(slot, "owner.json").write_text(json.dumps(_owner(clock)), encoding="utf-8")
    assert os.listdir(_slot_root(workspace)) == ["slot-0"]


def test_racing_reclaimer_hands_back_a_slot_re_taken_after_it_was_judged_stale(tmp_path: Path) -> None:
    clock = FakeClock()
    root = _slot_root(_workspace(tmp_path))
    stale = _plant_slot(root, 0, _owner(clock, expires_in=-1.0))
    judged = _holder(str(stale))
    assert judged is not None
    stale.rename(root / "reclaimed-by-the-other-waiter")
    retaken = {**_owner(clock), "token": "fresh-token"}
    _plant_slot(root, 0, retaken)

    _discard(str(stale), judged)

    assert json.loads((stale / "owner.json").read_text(encoding="utf-8"))["token"] == "fresh-token"
    assert sorted(os.listdir(root)) == ["reclaimed-by-the-other-waiter", "slot-0"]


def test_run_test_task_holds_a_slot_in_a_real_git_repository(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    monkeypatch.setenv("HOLON_TEST_SLOTS", "2")
    slots_during_run: list[list[str]] = []

    def runner(argv: list[str], cwd: str, limit: float) -> subprocess.CompletedProcess[str]:
        slots_during_run.append(sorted(os.listdir(_slot_root(Path(cwd)))))
        return subprocess.CompletedProcess(argv, 0, stdout="===== 3 passed in 1.00s =====\n", stderr="")

    measurement = run_test_task(str(tmp_path), runner, timeout=30)

    assert slots_during_run == [["slot-0"]]
    assert os.listdir(_slot_root(tmp_path)) == []
    assert (measurement.passed, measurement.rate) == (3, 1.0)
    assert "step end: tests:slot-wait (slot-0, " in capsys.readouterr().err


def _active_slots(repo: Path) -> list[str]:
    root = _slot_root(repo)
    return sorted(os.listdir(root)) if root.exists() else []


def test_consolidated_verification_holds_and_releases_a_slot_for_tests_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    monkeypatch.setenv("HOLON_TEST_SLOTS", "2")
    slots_by_command: dict[tuple[str, ...], list[str]] = {}

    def fake_runner(args: tuple[str, ...], cwd: str, env: dict[str, str]) -> subprocess.CompletedProcess[str]:
        slots_by_command[tuple(args)] = _active_slots(Path(cwd))
        return subprocess.CompletedProcess(list(args), 0, stdout="", stderr="")

    monkeypatch.setattr(consolidated_verification, "_runner", fake_runner)
    verdict = consolidated_verification._verify_consolidated_tree(str(tmp_path))

    assert verdict.lint_passed and verdict.tests_passed
    assert slots_by_command[consolidated_verification._LINT_COMMAND] == []
    assert slots_by_command[consolidated_verification._TEST_COMMAND] == ["slot-0"]
    assert _active_slots(tmp_path) == []


def test_consolidated_verification_releases_slot_on_error_and_skips_on_lint_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    monkeypatch.setenv("HOLON_TEST_SLOTS", "2")

    monkeypatch.setattr(
        consolidated_verification,
        "_runner",
        lambda args, cwd, env: subprocess.CompletedProcess(list(args), 1, stdout="", stderr="lint error"),
    )
    verdict = consolidated_verification._verify_consolidated_tree(str(tmp_path))
    assert not verdict.lint_passed
    assert not _slot_root(tmp_path).exists()

    slots_during_test: list[list[str]] = []

    def exploding_tests(args: tuple[str, ...], cwd: str, env: dict[str, str]) -> subprocess.CompletedProcess[str]:
        if tuple(args) == consolidated_verification._TEST_COMMAND:
            slots_during_test.append(_active_slots(Path(cwd)))
            raise RuntimeError("boom")
        return subprocess.CompletedProcess(list(args), 0, stdout="", stderr="")

    monkeypatch.setattr(consolidated_verification, "_runner", exploding_tests)
    with pytest.raises(RuntimeError, match="boom"):
        consolidated_verification._verify_consolidated_tree(str(tmp_path))
    assert slots_during_test == [["slot-0"]]
    assert _active_slots(tmp_path) == []
