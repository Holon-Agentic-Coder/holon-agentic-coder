from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from sandbox_executor import cli, git_flow
from sandbox_executor.flow.review.approval_fingerprint import approval_fingerprint_of

BRANCH = "feature/host-acc"
CRITERIA = ("Add feature implementation", "Keep existing behaviour")


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-c", "user.name=Test", "-c", "user.email=test@example.com", "-c", "commit.gpgsign=false", *args],
        cwd=repo,
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def _init_repo(
    tmp_path: Path,
    *,
    intent_mode: str = "linked",
    with_origin: bool = False,
) -> tuple[Path, str]:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    (repo / "base.py").write_text("value = 1\n", encoding="utf-8")
    _git(repo, "add", "base.py")
    _git(repo, "commit", "-q", "-m", "base")
    if with_origin:
        bare = tmp_path / "origin.git"
        _git(tmp_path, "init", "-q", "--bare", str(bare))
        _git(repo, "remote", "add", "origin", str(bare))
        _git(repo, "push", "-q", "-u", "origin", "main")
    _git(repo, "checkout", "-q", "-b", BRANCH)
    (repo / "feature.py").write_text("value = 2\n", encoding="utf-8")
    ledger_dir = repo / "holon-knowledge" / "ledger"
    ledger_dir.mkdir(parents=True, exist_ok=True)
    intents_path = ledger_dir / "intents.jsonl"
    if intent_mode == "linked":
        row = {"branch": BRANCH, "slug": "host-acc", "target_branch": "main", "work_item": 42}
        intents_path.write_text(json.dumps(row) + "\n", encoding="utf-8")
        _git(repo, "add", "holon-knowledge/ledger/intents.jsonl")
    elif intent_mode == "no_work_item":
        row = {"branch": BRANCH, "slug": "host-acc", "target_branch": "main"}
        intents_path.write_text(json.dumps(row) + "\n", encoding="utf-8")
        _git(repo, "add", "holon-knowledge/ledger/intents.jsonl")
    elif intent_mode == "other_branch":
        row = {"branch": "feature/other", "slug": "other", "target_branch": "main", "work_item": 99}
        intents_path.write_text(json.dumps(row) + "\n", encoding="utf-8")
        _git(repo, "add", "holon-knowledge/ledger/intents.jsonl")
    elif intent_mode == "malformed_intents":
        intents_path.write_text("{not valid json\n", encoding="utf-8")
        _git(repo, "add", "holon-knowledge/ledger/intents.jsonl")
    elif intent_mode == "unreadable_intents":
        intents_path.mkdir()
    _git(repo, "add", "feature.py")
    _git(repo, "commit", "-q", "-m", "feature")
    if with_origin:
        _git(repo, "push", "-q", "-u", "origin", BRANCH)
    return repo, _git(repo, "rev-parse", "HEAD")


def _approved_loop_payload(repo: Path, head_sha: str, target: str) -> dict[str, Any]:
    reviewers = [
        {
            "index": idx,
            "agent": "claude-agent",
            "model": "claude-opus-5-6",
            "status": "COMPLETED",
            "verdict": "APPROVED",
            "counts": {"critical": 0, "important": 0, "nit": 0},
            "findings": [],
            "failure_reason": None,
            "review_data": {"roles": [], "findings": [], "claims": []},
        }
        for idx in range(1, 4)
    ]
    return {
        "target": target,
        "approved": True,
        "ready_for_maintainer_merge": True,
        "ensemble_verdict": "APPROVED",
        "reviewers": reviewers,
        "findings": [],
        "severity": "clean",
        "ci_checks": {"source": "github_cli", "total": 1, "passed": 1, "failed": 0, "pending": 0},
        "mergeability": {"mergeable": "MERGEABLE", "merge_state_status": "CLEAN", "is_dirty": False},
        "pr": {"pr_number": 99, "pr_url": "https://github.com/org/repo/pull/99"},
        "consensus": {
            "approved": True,
            "status": "approved",
            "iterations": 1,
            "max_review_iterations": 3,
            "target_commit": head_sha,
            "base_branch": "main",
            "approval_fingerprint": approval_fingerprint_of(str(repo), head_sha, "main"),
        },
    }


def _write_executable(path: Path, body: str) -> None:
    path.write_text(body, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


def _install_fake_docker(bin_dir: Path, scenario_path: Path, events_path: Path) -> None:
    script = f"""#!{sys.executable} -S
import json, pathlib, subprocess, sys
args = sys.argv[1:]
if args[:2] == ["image", "inspect"]:
    sys.exit(1 if any("holon-coherence" in tok for tok in args) else 0)
if args[:1] != ["run"]:
    sys.exit(0)
cfg = json.loads(pathlib.Path({str(scenario_path)!r}).read_text(encoding="utf-8"))
events = pathlib.Path({str(events_path)!r})
def log(entry):
    with events.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(entry) + "\\n")

result_host_path = None
for i, tok in enumerate(args):
    if tok == "-v" and i + 1 < len(args):
        mount = args[i + 1]
        if ":/tmp/review_result.json" in mount:
            result_host_path = mount.split(":/tmp/review_result.json", 1)[0]
image_idx = next((idx for idx, tok in enumerate(args) if tok.startswith("holon/agent-")), len(args))
cargs = args[image_idx + 1:]

if "--resolve" in cargs:
    log({{"event": "resolver_start", "args": cargs}})
    sys.exit(1)

if "--acceptance-check" in cargs:
    log({{"event": "acceptance_start", "args": cargs}})
    req = json.loads(pathlib.Path(result_host_path).read_text(encoding="utf-8"))
    mode = cfg["acceptance_mode"]
    if mode == "crash":
        log({{"event": "acceptance_end", "status": "crash"}})
        sys.exit(1)
    if mode == "empty":
        pathlib.Path(result_host_path).write_text("", encoding="utf-8")
        log({{"event": "acceptance_end", "status": "empty"}})
        sys.exit(0)
    verdicts = []
    for idx, criterion in enumerate(req.get("criteria") or []):
        text = criterion["text"] if isinstance(criterion, dict) else criterion
        if mode == "unmet" and idx == 0:
            verdicts.append({{"criterion": text, "verdict": "unmet", "reason": "missing implementation"}})
        else:
            verdicts.append(
                {{"criterion": text, "verdict": "met", "reason": "verified in diff", "evidence": ["feature.py"]}}
            )
    reply = {{"status": "ok", "head_sha": req["head_sha"], "verdicts": verdicts}}
    pathlib.Path(result_host_path).write_text(json.dumps(reply), encoding="utf-8")
    log({{"event": "acceptance_end", "status": mode}})
    sys.exit(0)

log({{"event": "review_start", "args": cargs}})
mode = cfg["review_mode"]
if mode == "old_image":
    if any(tok.startswith("--host-result-file") for tok in cargs):
        print("review_loop: error: unrecognized arguments: --host-result-file", file=sys.stderr)
        log({{"event": "review_end", "status": "old_image"}})
        sys.exit(2)
if mode == "unapproved_exit1":
    log({{"event": "review_end", "status": "unapproved_exit1"}})
    sys.exit(1)
if mode == "unapproved_exit0":
    bad = dict(cfg["approved_payload"])
    bad["approved"] = False
    bad["ensemble_verdict"] = "CHANGES_REQUESTED"
    bad["consensus"] = dict(bad["consensus"], approved=False, status="changes_requested")
    pathlib.Path(result_host_path).write_text(json.dumps(bad), encoding="utf-8")
    log({{"event": "review_end", "status": "unapproved_exit0"}})
    sys.exit(0)
if mode == "missing_result":
    pathlib.Path(result_host_path).unlink(missing_ok=True)
    log({{"event": "review_end", "status": "missing_result"}})
    sys.exit(0)
if mode == "empty_result":
    pathlib.Path(result_host_path).write_text("", encoding="utf-8")
    log({{"event": "review_end", "status": "empty_result"}})
    sys.exit(0)
if mode == "invalid_json":
    pathlib.Path(result_host_path).write_text("{{invalid json", encoding="utf-8")
    log({{"event": "review_end", "status": "invalid_json"}})
    sys.exit(0)

pathlib.Path(result_host_path).write_text(json.dumps(cfg["approved_payload"]), encoding="utf-8")
repo = pathlib.Path(cfg["repo"])
if mode == "approved_with_ledger_row":
    ledger = repo / "holon-knowledge" / "ledger" / "executions.jsonl"
    with ledger.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps({{"entry_type": "action", "action": "container-review"}}) + "\\n")
elif mode == "approved_then_head_moves":
    (repo / "extra.py").write_text("changed = True\\n", encoding="utf-8")
    git = ["git", "-c", "user.name=Test", "-c", "user.email=test@example.com", "-c", "commit.gpgsign=false"]
    subprocess.run([*git, "add", "extra.py"], cwd=repo, check=True)
    subprocess.run([*git, "commit", "-q", "-m", "post-review code change"], cwd=repo, check=True)
log({{"event": "review_end", "status": mode}})
sys.exit(0)
"""
    _write_executable(bin_dir / "docker", script)


def _install_fake_gh(bin_dir: Path, scenario_path: Path, events_path: Path) -> None:
    script = f"""#!{sys.executable} -S
import json, pathlib, subprocess, sys
args = sys.argv[1:]
cfg = json.loads(pathlib.Path({str(scenario_path)!r}).read_text(encoding="utf-8"))
events = pathlib.Path({str(events_path)!r})
with events.open("a", encoding="utf-8") as handle:
    handle.write(json.dumps({{"event": "gh", "args": args}}) + "\\n")

if args[:2] == ["issue", "view"]:
    mode = cfg["issue_mode"]
    if mode == "fail":
        print("issue not found", file=sys.stderr)
        sys.exit(1)
    if mode == "no_criteria":
        print(json.dumps({{"body": "Plain description with no checklist.", "comments": []}}))
        sys.exit(0)
    body = "## Acceptance\\n\\n" + "\\n".join(f"- [ ] {{c}}" for c in cfg["criteria"]) + "\\n"
    print(json.dumps({{"body": body, "comments": []}}))
    sys.exit(0)

if args[:2] == ["pr", "view"]:
    head_sha = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=cfg["repo"], capture_output=True, text=True, check=True
    ).stdout.strip()
    payload = {{
        "number": 99,
        "url": "https://github.com/org/repo/pull/99",
        "title": "Feature PR",
        "state": "OPEN",
        "headRefName": cfg["branch"],
        "baseRefName": "main",
        "headRefOid": head_sha,
        "mergeable": cfg["mergeable"],
        "mergeStateStatus": cfg["merge_state"],
        "statusCheckRollup": [{{"name": "ci", "status": "COMPLETED", "conclusion": "SUCCESS"}}],
    }}
    print(json.dumps(payload))
    sys.exit(0)

if args[:2] == ["pr", "checks"]:
    print(json.dumps([{{"name": "ci", "state": "SUCCESS", "bucket": "pass"}}]))
    sys.exit(0)

if args[:2] == ["pr", "review"]:
    if cfg["post_mode"] == "fail":
        print("review submission rejected", file=sys.stderr)
        sys.exit(1)
    print("approved")
    sys.exit(0)

if args[:2] == ["pr", "comment"]:
    if cfg["post_mode"] == "fail":
        print("comment submission rejected", file=sys.stderr)
        sys.exit(1)
    print("commented")
    sys.exit(0)

print("ok")
sys.exit(0)
"""
    _write_executable(bin_dir / "gh", script)


_DEFAULT_CLI_OPTIONS: dict[str, Any] = {
    "command": "review",
    "target": BRANCH,
    "intent_mode": "linked",
    "review_mode": "approved",
    "acceptance_mode": "pass",
    "issue_mode": "criteria",
    "post_mode": "ok",
    "mergeable": "MERGEABLE",
    "merge_state": "CLEAN",
    "with_origin": False,
}


@pytest.fixture
def gh_write_guard() -> list[str]:
    # why: the suite guard refuses every gh write verb, and here the gh first on the search path is the fake one
    return []


def _run_cli(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capfd: pytest.CaptureFixture[str],
    **overrides: Any,
) -> tuple[SimpleNamespace, list[dict[str, Any]]]:
    opts = {**_DEFAULT_CLI_OPTIONS, **overrides}
    command = str(opts["command"])
    target = str(opts["target"])
    repo, head_sha = _init_repo(tmp_path, intent_mode=str(opts["intent_mode"]), with_origin=bool(opts["with_origin"]))
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    scenario_path = tmp_path / "scenario.json"
    events_path = tmp_path / "events.jsonl"
    scenario = {
        "repo": str(repo),
        "branch": BRANCH,
        "criteria": list(CRITERIA),
        "review_mode": opts["review_mode"],
        "acceptance_mode": opts["acceptance_mode"],
        "issue_mode": opts["issue_mode"],
        "post_mode": opts["post_mode"],
        "mergeable": opts["mergeable"],
        "merge_state": opts["merge_state"],
        "approved_payload": _approved_loop_payload(repo, head_sha, target),
    }
    scenario_path.write_text(json.dumps(scenario), encoding="utf-8")
    _install_fake_docker(bin_dir, scenario_path, events_path)
    _install_fake_gh(bin_dir, scenario_path, events_path)

    for key in list(os.environ):
        if key.startswith("HOLON_"):
            monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("PATH", f"{bin_dir}:{os.environ.get('PATH', '')}")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / "gitconfig"))
    monkeypatch.setattr(git_flow, "SANDBOX_CONTAINER_UID", os.getuid())
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "holon",
            command,
            target,
            "--agent",
            "claude",
            "--model",
            "opus",
            "--max-iterations=3",
            "--ensemble-size=3",
            "--no-auto-pr",
            "--skip-push",
            f"--target-worktree={repo}",
        ],
    )
    capfd.readouterr()
    try:
        cli.main()
        returncode = 0
    except SystemExit as exc:
        returncode = int(exc.code) if isinstance(exc.code, int) else (1 if exc.code else 0)
    captured = capfd.readouterr()
    proc = SimpleNamespace(returncode=returncode, stdout=captured.out, stderr=captured.err)
    events = (
        [json.loads(line) for line in events_path.read_text(encoding="utf-8").splitlines() if line.strip()]
        if events_path.exists()
        else []
    )
    return proc, events


def _approve_indices(events: list[dict[str, Any]]) -> list[int]:
    return [
        idx
        for idx, item in enumerate(events)
        if item.get("event") == "gh" and item["args"][:2] == ["pr", "review"] and "--approve" in item["args"]
    ]


@pytest.mark.parametrize("command", ["review", "review-loop", "pr-review-loop"])
@pytest.mark.parametrize("target", [BRANCH, "99"])
def test_host_runs_acceptance_once_then_posts_approval(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capfd: pytest.CaptureFixture[str],
    command: str,
    target: str,
) -> None:
    proc, events = _run_cli(tmp_path, monkeypatch, capfd, command=command, target=target)

    assert proc.returncode == 0, proc.stderr
    assert "[REVIEW APPROVED]" in proc.stdout
    review_starts = [i for i, e in enumerate(events) if e["event"] == "review_start"]
    review_ends = [i for i, e in enumerate(events) if e["event"] == "review_end"]
    acc_starts = [i for i, e in enumerate(events) if e["event"] == "acceptance_start"]
    acc_ends = [i for i, e in enumerate(events) if e["event"] == "acceptance_end"]
    approves = _approve_indices(events)

    assert len(review_starts) == 1
    assert len(acc_starts) == 1
    assert len(approves) == 1
    assert review_ends[0] < acc_starts[0] < acc_ends[0] < approves[0]


def test_uncommitted_container_ledger_row_does_not_void_approval(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
) -> None:
    proc, events = _run_cli(tmp_path, monkeypatch, capfd, review_mode="approved_with_ledger_row")

    assert proc.returncode == 0, proc.stderr
    assert "[REVIEW APPROVED]" in proc.stdout
    assert len([e for e in events if e["event"] == "acceptance_start"]) == 1
    assert len(_approve_indices(events)) == 1


@pytest.mark.parametrize(
    ("intent_mode", "issue_mode"),
    [
        ("other_branch", "criteria"),
        ("no_work_item", "criteria"),
        ("linked", "no_criteria"),
    ],
)
def test_approves_without_acceptance_check_when_no_criteria_apply(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capfd: pytest.CaptureFixture[str],
    intent_mode: str,
    issue_mode: str,
) -> None:
    proc, events = _run_cli(tmp_path, monkeypatch, capfd, intent_mode=intent_mode, issue_mode=issue_mode)

    assert proc.returncode == 0, proc.stderr
    assert "[REVIEW APPROVED]" in proc.stdout
    assert not [e for e in events if e["event"] == "acceptance_start"]
    assert len(_approve_indices(events)) == 1


@pytest.mark.parametrize("review_mode", ["unapproved_exit1", "unapproved_exit0"])
def test_unapproved_container_skips_acceptance_and_exits_one(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capfd: pytest.CaptureFixture[str],
    review_mode: str,
) -> None:
    proc, events = _run_cli(tmp_path, monkeypatch, capfd, review_mode=review_mode)

    assert proc.returncode == 1
    assert "[REVIEW APPROVED]" not in proc.stdout
    assert not [e for e in events if e["event"] == "acceptance_start"]
    assert not _approve_indices(events)


@pytest.mark.parametrize(
    ("kwargs", "expected_stderr"),
    [
        ({"issue_mode": "fail"}, "Acceptance check failed"),
        ({"intent_mode": "malformed_intents"}, "malformed"),
        ({"intent_mode": "unreadable_intents"}, "could not be read"),
        ({"acceptance_mode": "crash"}, "acceptance check failed"),
        ({"acceptance_mode": "empty"}, "acceptance check failed"),
        ({"acceptance_mode": "unmet"}, CRITERIA[0]),
        ({"review_mode": "missing_result"}, "could not be read"),
        ({"review_mode": "empty_result"}, "empty"),
        ({"review_mode": "invalid_json"}, "valid JSON"),
        ({"review_mode": "approved_then_head_moves"}, "does not cover"),
        ({"post_mode": "fail"}, "Posting the review consensus"),
        ({"review_mode": "old_image"}, "--host-result-file"),
    ],
)
def test_host_fails_closed_without_approval_on_every_error_case(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capfd: pytest.CaptureFixture[str],
    kwargs: dict[str, Any],
    expected_stderr: str,
) -> None:
    proc, events = _run_cli(tmp_path, monkeypatch, capfd, **kwargs)

    assert proc.returncode != 0
    assert "[REVIEW APPROVED]" not in proc.stdout
    assert expected_stderr.lower() in proc.stderr.lower(), proc.stderr
    assert not [e for e in events if e["event"] == "resolver_start"]
    if kwargs.get("post_mode") != "fail":
        assert not _approve_indices(events)


def test_host_conflict_gate_refuses_approval_without_starting_new_review(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
) -> None:
    proc, events = _run_cli(
        tmp_path,
        monkeypatch,
        capfd,
        mergeable="CONFLICTING",
        merge_state="DIRTY",
        with_origin=False,
    )

    assert proc.returncode == 1
    assert "[REVIEW APPROVED]" not in proc.stdout
    assert "conflict gate" in proc.stderr.lower(), proc.stderr
    assert len([e for e in events if e["event"] == "review_start"]) == 1
    assert not _approve_indices(events)
