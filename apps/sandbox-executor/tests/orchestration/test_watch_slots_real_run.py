from __future__ import annotations

import json
import os
import shlex
import subprocess
import sys
from pathlib import Path

import sandbox_executor.cli
from sandbox_executor.orchestration.launch_ledger import LaunchLedger
from sandbox_executor.orchestration.slot_stage_runner import STAGE_LOG_FILE, StageLog
from tests.process_helpers import checked_git

_CARD = "4242"
_SLOT = "slot-1"
_AGENT, _MODEL = "agent-1", "model-1"
_STAGES = frozenset({"draft", "readiness", "launch", "verify", "post_merge"})
_MAX_PASSES = 8
_PASS_TIMEOUT_SECONDS = 60
_GIT_IDENTITY = ("-c", "user.name=Holon Test", "-c", "user.email=test@holon.com", "-c", "commit.gpgsign=false")
_SOURCE_ROOT = Path(sandbox_executor.cli.__file__).resolve().parents[2]

_GH_SHIM = """
import json
import sys
from pathlib import Path

work = Path(__file__).resolve().parent.parent
state_path = work / "shim-state.json"
state = json.loads(state_path.read_text(encoding="utf-8"))
args = sys.argv[1:]
with (work / "gh.log").open("a", encoding="utf-8") as log:
    log.write(json.dumps(args) + "\\n")
OPTIONS = {"opt-ready": "Ready", "opt-progress": "In progress", "opt-done": "Done"}


def answer(payload):
    print(json.dumps(payload))
    sys.exit(0)


def field(name):
    return next(arg.split("=", 1)[1] for arg in args if arg.startswith(name + "="))


if args[:2] == ["project", "item-list"]:
    body = "## Acceptance\\n- [ ] the slot takes the card to merge\\n"
    content = {"type": "Issue", "number": 4242, "repository": "owner/repo", "body": body, "title": "Real run"}
    answer({"items": [{"id": "item-1", "status": state["status"], "labels": [], "content": content}]})
if args[:2] == ["api", "rate_limit"]:
    answer(5000)
if args[:2] == ["repo", "view"]:
    answer({"owner": {"login": "owner"}, "name": "repo"})
if args[:2] == ["api", "graphql"] and field("query").startswith("mutation"):
    state["status"] = OPTIONS[field("option")]
    state_path.write_text(json.dumps(state), encoding="utf-8")
    answer({"data": {"updateProjectV2ItemFieldValue": {"projectV2Item": {"id": "item-1"}}}})
if args[:2] == ["api", "graphql"]:
    options = [{"id": option_id, "name": name} for option_id, name in OPTIONS.items()]
    project = {"id": "project-1", "field": {"id": "field-1", "options": options}}
    items = {"nodes": [{"id": "item-1", "project": {"number": 2}}]}
    answer({"data": {"repository": {"issue": {"projectItems": items}, "owner": {"projectV2": project}}}})
if args[:2] == ["pr", "list"]:
    answer([])
if args[:2] == ["pr", "view"]:
    state["pr_views"] += 1
    state_path.write_text(json.dumps(state), encoding="utf-8")
    answer({"state": "OPEN" if state["pr_views"] == 1 else "MERGED"})
sys.exit(1)
"""

_HOLON_SHIM = """
import json
import os
import sys
from pathlib import Path

work = Path(__file__).resolve().parent.parent
args = sys.argv[1:]
with (work / "holon.log").open("a", encoding="utf-8") as log:
    log.write(json.dumps(args) + "\\n")
if args[0] == "watch-slots":
    os.execv(sys.executable, [sys.executable, "-m", "sandbox_executor.cli", *args])
if args[0] == "launch-check":
    print(json.dumps({"ok": True, "errors": [], "gates": []}))
    sys.exit(0)
if args[0] == "flow":
    slug = json.loads(Path(args[1]).read_text(encoding="utf-8"))["slug"]
    target = Path(args[args.index("--target-worktree") + 1])
    state = {"status": "ready", "pr_number": 77, "slug": slug}
    flow_dir = target.parent / f"flow-{slug}" / ".holon" / "flow"
    flow_dir.mkdir(parents=True)
    (flow_dir / f"state-{slug}.json").write_text(json.dumps(state), encoding="utf-8")
    sys.exit(0)
sys.exit(1)
"""

_WORKER = """
import json
import sys

job_path, result_path = sys.argv[1:3]
with open(job_path, encoding="utf-8") as handle:
    job = json.load(handle)
written = []
if job["kind"] == "draft_intent":
    intent_path, coverage_path = job["payload"]["writable_paths"]
    intent = {"slug": "real-run-card", "goal": "Take the card to merge", "scope": ["pkg/a.py"]}
    with open(intent_path, "w", encoding="utf-8") as handle:
        json.dump(intent, handle)
    with open(coverage_path, "w", encoding="utf-8") as handle:
        json.dump({"items": []}, handle)
    written = [intent_path, coverage_path]
with open(result_path, "w", encoding="utf-8") as handle:
    json.dump({"ok": True, "detail": "", "written_paths": written}, handle)
"""


def _write_executable(path: Path, body: str) -> None:
    path.write_text(f"#!{sys.executable}\n{body}", encoding="utf-8")
    path.chmod(0o755)


def _workspace(tmp_path: Path) -> dict[str, Path]:
    shims = tmp_path / "shims"
    shims.mkdir()
    _write_executable(shims / "gh", _GH_SHIM)
    _write_executable(shims / "holon", _HOLON_SHIM)
    (tmp_path / "worker.py").write_text(_WORKER, encoding="utf-8")
    (tmp_path / "shim-state.json").write_text(json.dumps({"status": "Ready", "pr_views": 0}), encoding="utf-8")
    row = {"slot_id": _SLOT, "agent": _AGENT, "model": _MODEL, "runner_class": "local", "env_var_names": []}
    (tmp_path / "slots.json").write_text(json.dumps([row]), encoding="utf-8")
    for directory in ("worktree/.holon/flow", "intents", "home"):
        (tmp_path / directory).mkdir(parents=True)
    checked_git(tmp_path / "worktree", "init", "-q", "-b", "main")
    checked_git(tmp_path / "worktree", *_GIT_IDENTITY, "commit", "-q", "--allow-empty", "-m", "seed")
    return {"shims": shims, "state": tmp_path / "slot-state"}


def _child_env(tmp_path: Path, shims: Path) -> dict[str, str]:
    return {
        "PATH": f"{shims}{os.pathsep}{os.environ.get('PATH', '')}",
        "HOME": str(tmp_path / "home"),
        "PYTHONPATH": str(_SOURCE_ROOT),
        "HOLON_SKIP_PREFLIGHT": "1",
    }


def _watch_slots_argv(tmp_path: Path) -> list[str]:
    return [
        "holon",
        "watch-slots",
        "--slot-table",
        str(tmp_path / "slots.json"),
        "--job-command",
        shlex.join([sys.executable, str(tmp_path / "worker.py")]),
        "--intent-dir",
        str(tmp_path / "intents"),
        "--card-project",
        "owner/2",
        "--card-repo",
        "owner/repo",
        "--target-worktree",
        str(tmp_path / "worktree"),
        "--grace-seconds",
        "0.5",
        "--once",
        "--json",
    ]


def _logged_argvs(path: Path) -> list[list[str]]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()] if path.exists() else []


def test_one_watch_slots_run_takes_a_ready_card_from_pick_to_done(tmp_path: Path) -> None:
    paths = _workspace(tmp_path)
    env = _child_env(tmp_path, paths["shims"])
    stage_log = StageLog(paths["state"] / STAGE_LOG_FILE)
    passes = 0
    while passes < _MAX_PASSES and ("post_merge", "advanced") not in {
        (row["stage"], row["outcome"]) for row in stage_log.rows()
    }:
        passes += 1
        completed = subprocess.run(
            _watch_slots_argv(tmp_path),
            env=env,
            cwd=tmp_path,
            capture_output=True,
            text=True,
            timeout=_PASS_TIMEOUT_SECONDS,
            check=False,
        )
        assert completed.returncode == 0, completed.stderr
    card_rows = [row for row in stage_log.rows() if row["card_id"] == _CARD]
    assert {row["stage"] for row in card_rows} >= _STAGES, (passes, card_rows)
    assert {(row["agent"], row["model"]) for row in card_rows} == {(_AGENT, _MODEL)}
    card_moves = LaunchLedger(paths["state"] / "launch-ledger.jsonl").card_move_rows()
    assert [(row["column"], row["moved"]) for row in card_moves if row["card_id"] == _CARD][-1] == ("Done", True)
    holon_argvs = _logged_argvs(tmp_path / "holon.log")
    assert {argv[0] for argv in holon_argvs} == {"watch-slots", "launch-check", "flow"}
    assert not {"--skip-review", "--skip-preflight", "--allow-overlap"} & {arg for argv in holon_argvs for arg in argv}
    gh_argvs = _logged_argvs(tmp_path / "gh.log")
    assert not [argv for argv in gh_argvs if argv[:2] in (["pr", "merge"], ["pr", "comment"])]
