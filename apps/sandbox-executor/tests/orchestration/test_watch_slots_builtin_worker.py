from __future__ import annotations

import json
import os
import shlex
import subprocess
import sys
from pathlib import Path

import sandbox_executor.cli
from sandbox_executor.git_repository import run_git
from sandbox_executor.orchestration.launch_ledger import LaunchLedger
from sandbox_executor.orchestration.slot_stage_runner import STAGE_LOG_FILE, StageLog
from tests.orchestration.slot_rigs import LEDGER_FILE

_CARD = "4242"
_SLOT = "slot-1"
_AGENT, _MODEL = "agent-1", "model-1"
_TRACKED_FILE = "pkg/target.py"
_MAX_PASSES = 4
_MAX_PASSES_TO_POST_MERGE = 8
_PASS_TIMEOUT_SECONDS = 60
_FAILURE_OUTCOMES = frozenset({"crashed", "error"})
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
TITLE = "Builtin worker card"
BODY = "Change pkg/target.py.\\n\\n## Acceptance\\n- [ ] the built-in worker drafts this card\\n"


def answer(payload):
    print(json.dumps(payload))
    sys.exit(0)


def field(name):
    return next(arg.split("=", 1)[1] for arg in args if arg.startswith(name + "="))


if args[:2] == ["project", "item-list"]:
    content = {"type": "Issue", "number": 4242, "repository": "owner/repo", "body": BODY, "title": TITLE}
    answer({"items": [{"id": "item-1", "status": state["status"], "labels": [], "content": content}]})
if args == ["issue", "view", "4242", "--json", "body,comments"]:
    mark = "x" if (work / "criteria-ticked").exists() else " "
    texts = [f"## Acceptance\\n- [{mark}] {name}\\n" for name in ("the body criterion", "the comment criterion")]
    answer({"body": texts[0], "comments": [{"body": texts[1]}]})
if args[:3] == ["issue", "view", "4242"]:
    answer({"state": "OPEN", "title": TITLE, "body": BODY})
if args[:1] == ["api"] and "/issues/4242/dependencies/blocked_by" in args[1]:
    answer([])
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
    answer({"state": "MERGED"})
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
    (work / "criteria-ticked").touch()
    state = {"status": "ready", "pr_number": 77, "slug": slug}
    (work / "flow-state" / f"state-{slug}.json").write_text(json.dumps(state), encoding="utf-8")
    sys.exit(0)
sys.exit(1)
"""


def _write_executable(path: Path, body: str) -> None:
    path.write_text(f"#!{sys.executable}\n{body}", encoding="utf-8")
    path.chmod(0o755)


def _tracked_worktree(worktree: Path) -> None:
    (worktree / "pkg").mkdir(parents=True)
    (worktree / ".holon" / "flow").mkdir(parents=True)
    (worktree / _TRACKED_FILE).write_text("VALUE = 1\n", encoding="utf-8")
    run_git(["init", "-q"], cwd=str(worktree))
    run_git(["add", _TRACKED_FILE], cwd=str(worktree))


def _workspace(tmp_path: Path) -> Path:
    shims = tmp_path / "shims"
    shims.mkdir()
    _write_executable(shims / "gh", _GH_SHIM)
    _write_executable(shims / "holon", _HOLON_SHIM)
    (tmp_path / "shim-state.json").write_text(json.dumps({"status": "Ready"}), encoding="utf-8")
    row = {"slot_id": _SLOT, "agent": _AGENT, "model": _MODEL, "runner_class": "local", "env_var_names": []}
    (tmp_path / "slots.json").write_text(json.dumps([row]), encoding="utf-8")
    for directory in ("intents", "home", "flow-state"):
        (tmp_path / directory).mkdir()
    _tracked_worktree(tmp_path / "worktree")
    return shims


def _child_env(tmp_path: Path, shims: Path) -> dict[str, str]:
    return {
        "PATH": f"{shims}{os.pathsep}{os.environ.get('PATH', '')}",
        "HOME": str(tmp_path / "home"),
        "PYTHONPATH": str(_SOURCE_ROOT),
        "HOLON_SKIP_PREFLIGHT": "1",
    }


def _watch_slots_argv(tmp_path: Path) -> list[str]:
    worktree = str(tmp_path / "worktree")
    return [
        "holon",
        "watch-slots",
        "--slot-table",
        str(tmp_path / "slots.json"),
        "--job-command",
        shlex.join([sys.executable, "-m", "sandbox_executor.slot_job_worker", "--target-worktree", worktree]),
        "--intent-dir",
        str(tmp_path / "intents"),
        "--card-project",
        "owner/2",
        "--card-repo",
        "owner/repo",
        "--target-worktree",
        worktree,
        "--grace-seconds",
        "0.5",
        "--once",
        "--json",
    ]


def _card_rows(stage_log: StageLog) -> list[dict[str, object]]:
    return [row for row in stage_log.rows() if row["card_id"] == _CARD]


def _run_one_pass(tmp_path: Path, argv: list[str], env: dict[str, str]) -> None:
    completed = subprocess.run(
        argv, env=env, cwd=tmp_path, capture_output=True, text=True, timeout=_PASS_TIMEOUT_SECONDS, check=False
    )
    assert completed.returncode == 0, completed.stderr


def _logged_argvs(path: Path) -> list[list[str]]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()] if path.exists() else []


def test_watch_slots_with_the_builtin_worker_drafts_a_ready_card_and_reaches_readiness(tmp_path: Path) -> None:
    shims = _workspace(tmp_path)
    env = _child_env(tmp_path, shims)
    stage_log = StageLog(tmp_path / "slot-state" / STAGE_LOG_FILE)
    passes = 0
    # why: each --once pass advances the lifecycle a bounded amount, so draft and readiness may span passes
    while passes < _MAX_PASSES and "readiness" not in {row["stage"] for row in _card_rows(stage_log)}:
        passes += 1
        _run_one_pass(tmp_path, _watch_slots_argv(tmp_path), env)
    card_rows = _card_rows(stage_log)
    stages = [row["stage"] for row in card_rows]
    first_advanced_draft = [(row["stage"], row["outcome"]) for row in card_rows].index(("draft", "advanced"))
    assert first_advanced_draft < stages.index("readiness"), (passes, card_rows)
    assert not [row for row in card_rows if row["outcome"] in _FAILURE_OUTCOMES]
    intent = json.loads((tmp_path / "intents" / f"intent-{_CARD}.json").read_text(encoding="utf-8"))
    coverage = json.loads((tmp_path / "intents" / f"intent-coverage-{_CARD}.json").read_text(encoding="utf-8"))
    assert intent["scope"] == [_TRACKED_FILE]
    assert "maintainer_instruction" not in intent
    assert coverage["excluded"] == {}
    assert ["issue", "view", _CARD, "--json", "state,title,body"] in _logged_argvs(tmp_path / "gh.log")


def test_watch_slots_with_the_builtin_worker_takes_a_ready_flow_through_verify_to_post_merge(tmp_path: Path) -> None:
    env = _child_env(tmp_path, _workspace(tmp_path))
    argv = [*_watch_slots_argv(tmp_path), "--flow-state-dir", str(tmp_path / "flow-state")]
    stage_log = StageLog(tmp_path / "slot-state" / STAGE_LOG_FILE)
    passes = 0
    while passes < _MAX_PASSES_TO_POST_MERGE and "post_merge" not in {row["stage"] for row in _card_rows(stage_log)}:
        passes += 1
        _run_one_pass(tmp_path, argv, env)
    gh_argvs = _logged_argvs(tmp_path / "gh.log")
    outcomes = [(row["stage"], row["outcome"]) for row in _card_rows(stage_log)]
    assert outcomes[-2:] == [("verify", "advanced"), ("post_merge", "advanced")], (passes, stage_log.rows(), gh_argvs)
    (flow_argv,) = [logged for logged in _logged_argvs(tmp_path / "holon.log") if logged[0] == "flow"]
    assert flow_argv[flow_argv.index("--issue") + 1] == f"owner/repo#{_CARD}"
    ledger_entries = [
        str(row.get("entry_id", "")) for row in LaunchLedger(tmp_path / "slot-state" / LEDGER_FILE).rows()
    ]
    assert _CARD in ledger_entries
    assert not [entry_id for entry_id in ledger_entries if entry_id.startswith("acceptance:")]
    assert gh_argvs.count(["issue", "view", _CARD, "--json", "body,comments"]) == 1
