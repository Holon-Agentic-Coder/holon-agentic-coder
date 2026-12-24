from __future__ import annotations

import json
import select
import subprocess
import sys
from collections.abc import Generator
from pathlib import Path
from typing import IO

import pytest
from sandbox_executor.orchestration.flow_lease import flow_slot_id
from sandbox_executor.orchestration.flow_registry import RECORD_SUFFIX
from sandbox_executor.orchestration.slot_keeper import active_leases

HANG_GUARD_SECONDS = 60.0

_CHILD_LAUNCH = """
import functools, json, sys
from types import SimpleNamespace
from sandbox_executor.cli.commands import _flow_registry_launch
from sandbox_executor.exit_errors import CliRefusal
from sandbox_executor.orchestration.flow_lease import FlowLeaseRefused, flow_lease_scope

spec = json.loads(sys.argv[1])


def report(line):
    print(line, flush=True)


def wait_for_parent(_seconds):
    report("waiting")
    sys.stdin.readline()


if spec["parent_releases_each_poll"]:
    _flow_registry_launch._sleep = wait_for_parent
args = SimpleNamespace(
    lease_dir=spec["lease_dir"],
    no_wait_on_overlap=not spec["parent_releases_each_poll"],
    overlap_poll_seconds=1,
    allow_overlap=False,
    dry_run=False,
    intent_file="intents/" + spec["slug"] + ".json",
)
context = SimpleNamespace(intent_data={"scope": spec["scope"]}, closing_issue=None, target_worktree="", dry_run=False)
lease = functools.partial(flow_lease_scope, spec["lease_dir"], spec["slug"], 50, dry_run=False)
if spec["parent_starts_the_claim"]:
    report("ready")
    sys.stdin.readline()
try:
    with _flow_registry_launch.leased_flow_record(args, context, spec["slug"], resumed=False, lease=lease):
        report("recorded")
        sys.stdin.readline()
except (CliRefusal, FlowLeaseRefused) as refused:
    print(refused, file=sys.stderr)
    sys.exit(1)
"""


class _Launches:
    def __init__(self, tmp_path: Path) -> None:
        self.lease_dir = tmp_path / "leases"
        self.home = tmp_path / "home"
        self.home.mkdir()
        self.children: list[subprocess.Popen[bytes]] = []

    def start(
        self,
        slug: str,
        *scope: str,
        parent_releases_each_poll: bool = False,
        parent_starts_the_claim: bool = False,
    ) -> subprocess.Popen[bytes]:
        spec = {
            "lease_dir": str(self.lease_dir),
            "slug": slug,
            "scope": list(scope),
            "parent_releases_each_poll": parent_releases_each_poll,
            "parent_starts_the_claim": parent_starts_the_claim,
        }
        child = subprocess.Popen(
            [sys.executable, "-c", _CHILD_LAUNCH, json.dumps(spec)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            cwd=self.home,
            env={"HOME": str(self.home)},
            bufsize=0,
        )
        self.children.append(child)
        return child

    def record_path(self, slug: str) -> Path:
        return self.lease_dir / f"{flow_slot_id(slug)}{RECORD_SUFFIX}"

    def leased_slugs(self) -> set[str]:
        return {lease.slot_id.removeprefix("flow-") for lease in active_leases(self.lease_dir)}

    def kill_all(self) -> None:
        for child in self.children:
            if child.poll() is None:
                child.kill()
            child.communicate(timeout=HANG_GUARD_SECONDS)


@pytest.fixture
def launches(tmp_path: Path) -> Generator[_Launches]:
    spawned = _Launches(tmp_path)
    try:
        yield spawned
    finally:
        spawned.kill_all()


def _pipe(stream: IO[bytes] | None) -> IO[bytes]:
    assert stream is not None
    return stream


def _next_line(child: subprocess.Popen[bytes]) -> str:
    stdout = _pipe(child.stdout)
    line = b""
    while not line.endswith(b"\n"):
        ready, _writable, _failed = select.select([stdout], [], [], HANG_GUARD_SECONDS)
        assert ready, "the child process produced no line"
        if not (byte := stdout.read(1)):
            break
        line += byte
    return line.decode().strip()


def _tell(child: subprocess.Popen[bytes]) -> None:
    stdin = _pipe(child.stdin)
    stdin.write(b"go\n")
    stdin.flush()


def _finish(child: subprocess.Popen[bytes]) -> tuple[int, str]:
    # why: communicate tolerates the broken pipe of a child that already exited on its own
    _stdout, stderr = child.communicate(input=b"go\n", timeout=HANG_GUARD_SECONDS)
    return child.returncode, stderr.decode()


def test_a_refused_duplicate_keeps_the_running_record_and_a_third_overlap_is_still_refused(
    launches: _Launches,
) -> None:
    running = launches.start("shared", "pkg/")
    assert _next_line(running) == "recorded"
    record_before = launches.record_path("shared").read_bytes()

    duplicate_exit, duplicate_err = _finish(launches.start("shared", "other.py"))
    assert duplicate_exit == 1
    assert "a live flow already holds shared" in duplicate_err
    assert launches.record_path("shared").read_bytes() == record_before

    third_exit, third_err = _finish(launches.start("third", "pkg/a.py"))
    assert third_exit == 1
    assert "running flow shared" in third_err
    assert "which holds pkg/a.py" in third_err
    assert not launches.record_path("third").exists()

    assert _finish(running) == (0, "")
    assert not launches.record_path("shared").exists()
    assert launches.leased_slugs() == set()


def test_a_launch_waiting_on_an_overlap_holds_no_lease_and_records_once_the_overlap_ends(
    launches: _Launches,
) -> None:
    running = launches.start("first", "pkg/")
    assert _next_line(running) == "recorded"
    waiting = launches.start("second", "pkg/a.py", parent_releases_each_poll=True)
    assert _next_line(waiting) == "waiting"
    assert launches.leased_slugs() == {"first"}
    assert not launches.record_path("second").exists()

    assert _finish(running)[0] == 0
    _tell(waiting)
    assert _next_line(waiting) == "recorded"
    assert launches.leased_slugs() == {"second"}
    assert launches.record_path("second").exists()
    assert _finish(waiting)[0] == 0
    assert launches.leased_slugs() == set()


def test_two_concurrent_overlapping_launches_record_exactly_one(launches: _Launches) -> None:
    contenders = [
        launches.start("left", "pkg/a.py", parent_starts_the_claim=True),
        launches.start("right", "pkg/", parent_starts_the_claim=True),
    ]
    assert [_next_line(child) for child in contenders] == ["ready", "ready"]
    for child in contenders:
        _tell(child)
    outcomes = [_next_line(child) for child in contenders]
    assert sorted(outcomes) == ["", "recorded"]
    winner, loser = contenders if outcomes[0] == "recorded" else contenders[::-1]
    loser_exit, loser_err = _finish(loser)
    assert loser_exit == 1
    assert "running flow" in loser_err
    assert _finish(winner)[0] == 0
    assert launches.leased_slugs() == set()
