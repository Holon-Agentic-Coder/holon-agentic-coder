from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

from sandbox_executor.orchestration.issue_coverage import FULL_SUITE_DECLARED_DEFERRED, ISSUE_DOCUMENT_SEPARATOR
from sandbox_executor.orchestration.slot_stage_runner import STAGE_LOG_FILE, StageLog
from tests.orchestration.test_issue_coverage import GH_JSON_TAIL
from tests.orchestration.test_watch_slots_builtin_worker import (
    _CARD,
    _FAILURE_OUTCOMES,
    _MAX_PASSES_TO_POST_MERGE,
    _SOURCE_ROOT,
    _card_rows,
    _child_env,
    _logged_argvs,
    _run_one_pass,
    _watch_slots_argv,
    _workspace,
    _write_executable,
)

_CARD_REPO = "owner/repo"
_GH_GATE_LOG = "gh-gate.log"
_LAUNCH_CHECK_LOG = "launch-check.log"
_FLOW_VERDICT_FILE = "flow-verdict.json"

_GH_GATE_SHIM = """
import json
import os
import subprocess
import sys
from pathlib import Path

gates = Path(__file__).resolve().parent
args = sys.argv[1:]
rig_gh = [sys.executable, {rig_gh!r}]
coverage_gate_issue_read = ["issue", "view", {card!r}, "--repo", {repo!r}, *{gh_json_tail!r}]
if args != coverage_gate_issue_read:
    os.execv(sys.executable, [*rig_gh, *args])
with (gates / {gh_gate_log!r}).open("a", encoding="utf-8") as log:
    log.write(json.dumps(args) + "\\n")
jq_option_at = args.index("--jq")
answered = subprocess.run([*rig_gh, *args[:jq_option_at]], capture_output=True, text=True, check=False)
if answered.returncode != 0:
    sys.stderr.write(answered.stderr)
    sys.exit(answered.returncode)
issue = json.loads(answered.stdout)
documents = [issue["body"], *(comment["body"] for comment in issue.get("comments", []))]
print({separator!r}.join(documents))
"""

_HOLON_GATE_SHIM = """
import json
import os
import subprocess
import sys
from pathlib import Path

gates = Path(__file__).resolve().parent
args = sys.argv[1:]
rig_holon = [sys.executable, {rig_holon!r}]


def write_flow_verdict(verdict):
    pending = gates / ({flow_verdict_file!r} + ".pending")
    pending.write_text(json.dumps(verdict), encoding="utf-8")
    pending.replace(gates / {flow_verdict_file!r})


if args[:1] == ["launch-check"]:
    real_command = [sys.executable, "-m", "sandbox_executor.cli", *args]
    checked = subprocess.run(real_command, capture_output=True, text=True, check=False)
    run = {{"argv": args, "exit_code": checked.returncode, "stdout": checked.stdout, "stderr": checked.stderr}}
    with (gates / {launch_check_log!r}).open("a", encoding="utf-8") as log:
        log.write(json.dumps(run) + "\\n")
    sys.stdout.write(checked.stdout)
    sys.stderr.write(checked.stderr)
    sys.exit(checked.returncode)
if args[:1] == ["flow"]:
    # why: the slot child environment carries only PATH and HOME, so the shim pins the source tree under test itself
    sys.path.insert(0, {source_root!r})
    from sandbox_executor.cli.commands._flow_issue_coverage import refuse_uncovered_issue
    from sandbox_executor.cli.main import build_parser
    from sandbox_executor.exit_errors import CliRefusal

    try:
        refuse_uncovered_issue(build_parser().parse_args(args), None)
    except CliRefusal as refused:
        write_flow_verdict({{"admitted": False, "refusal": refused.message, "argv": args}})
        sys.exit(1)
    launched = subprocess.run([*rig_holon, *args], check=False)
    write_flow_verdict({{"admitted": True, "refusal": None, "argv": args, "rig_exit_code": launched.returncode}})
    sys.exit(launched.returncode)
os.execv(sys.executable, [*rig_holon, *args])
"""


def _gate_shims(tmp_path: Path, rig_shims: Path) -> Path:
    gates = tmp_path / "gates"
    gates.mkdir()
    gh_gate = _GH_GATE_SHIM.format(
        rig_gh=str(rig_shims / "gh"),
        card=_CARD,
        repo=_CARD_REPO,
        gh_json_tail=GH_JSON_TAIL,
        gh_gate_log=_GH_GATE_LOG,
        separator=ISSUE_DOCUMENT_SEPARATOR,
    )
    holon_gate = _HOLON_GATE_SHIM.format(
        rig_holon=str(rig_shims / "holon"),
        flow_verdict_file=_FLOW_VERDICT_FILE,
        launch_check_log=_LAUNCH_CHECK_LOG,
        source_root=str(_SOURCE_ROOT),
    )
    _write_executable(gates / "gh", gh_gate)
    _write_executable(gates / "holon", holon_gate)
    return gates


def _gates_first_env(tmp_path: Path, rig_shims: Path, gates: Path) -> dict[str, str]:
    rig_env = _child_env(tmp_path, rig_shims)
    return {**rig_env, "PATH": f"{gates}{os.pathsep}{rig_env['PATH']}"}


def _json_lines(path: Path) -> list[dict[str, Any]]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()] if path.exists() else []


def _option_value(argv: list[str], option: str) -> str:
    return argv[argv.index(option) + 1]


def test_watch_slots_launches_a_builtin_draft_through_the_real_readiness_and_flow_coverage_gates(
    tmp_path: Path,
) -> None:
    rig_shims = _workspace(tmp_path)
    gates = _gate_shims(tmp_path, rig_shims)
    env = _gates_first_env(tmp_path, rig_shims, gates)
    argv = [*_watch_slots_argv(tmp_path), "--flow-state-dir", str(tmp_path / "flow-state")]
    stage_log = StageLog(tmp_path / "slot-state" / STAGE_LOG_FILE)
    verdict_path = gates / _FLOW_VERDICT_FILE
    intent_path = tmp_path / "intents" / f"intent-{_CARD}.json"
    coverage_path = tmp_path / "intents" / f"intent-coverage-{_CARD}.json"
    passes = 0
    # why: a refused flow child can outlive the grace wait and still give an advanced launch row, so the passes run
    # why: until the flow gate itself has written its verdict
    while passes < _MAX_PASSES_TO_POST_MERGE and not verdict_path.exists():
        passes += 1
        _run_one_pass(tmp_path, argv, env)
    card_rows = _card_rows(stage_log)
    launch_checks = _json_lines(gates / _LAUNCH_CHECK_LOG)
    seen = (passes, card_rows, launch_checks, _logged_argvs(tmp_path / "holon.log"))
    assert verdict_path.exists(), seen
    verdict = json.loads(verdict_path.read_text(encoding="utf-8"))
    assert verdict["admitted"] is True, (verdict, *seen)
    assert verdict["rig_exit_code"] == 0, (verdict, *seen)
    flow_argv = verdict["argv"]
    assert flow_argv[0] == "flow"
    assert _option_value(flow_argv, "--issue") == f"{_CARD_REPO}#{_CARD}"
    assert _option_value(flow_argv, "--coverage") == str(coverage_path)
    assert "--full-suite" not in flow_argv
    drafted_criteria = json.loads(intent_path.read_text(encoding="utf-8"))["acceptance_criteria"]
    assert drafted_criteria, seen
    assert json.loads(coverage_path.read_text(encoding="utf-8")) == {
        **{criterion: criterion for criterion in drafted_criteria},
        "excluded": {},
        "full_suite": FULL_SUITE_DECLARED_DEFERRED,
    }
    assert launch_checks, seen
    for launch_check in launch_checks:
        assert _option_value(launch_check["argv"], "--full-suite") == "deferred", launch_check
        assert _option_value(launch_check["argv"], "--coverage") == str(coverage_path), launch_check
        assert launch_check["exit_code"] == 0, launch_check
        report = json.loads(launch_check["stdout"])
        assert report["ok"] is True, launch_check
        assert report["errors"] == [], launch_check
    coverage_gate_issue_reads = _logged_argvs(gates / _GH_GATE_LOG)
    assert len(coverage_gate_issue_reads) >= len(launch_checks) + 1, (coverage_gate_issue_reads, *seen)
    advanced_stages = [row["stage"] for row in card_rows if row["outcome"] == "advanced"]
    assert "readiness" in advanced_stages, seen
    assert "launch" in advanced_stages, seen
    assert advanced_stages.index("readiness") < advanced_stages.index("launch"), seen
    assert not [row for row in card_rows if row["outcome"] in _FAILURE_OUTCOMES], seen
    rig_flow_argvs = [logged for logged in _logged_argvs(tmp_path / "holon.log") if logged[0] == "flow"]
    assert rig_flow_argvs == [flow_argv], seen
