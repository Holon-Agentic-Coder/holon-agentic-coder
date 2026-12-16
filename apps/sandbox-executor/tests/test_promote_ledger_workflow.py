import os
import re
import subprocess
import textwrap
from pathlib import Path

import pytest

from scripts.self_explaining_comments import find_comments_and_docstrings
from tests.git_global_isolation import isolate_git_global_config
from tests.test_workflow_triggers import parse_triggers

_KEY = re.compile(r"^([A-Za-z0-9_-]+):\s*(.*)$")
_TOKEN = "HOLON_LEDGER_BOT_TOKEN"
_TOKEN_SET = f"env.{_TOKEN} != ''"
_NO_OPEN_PROMOTION = "steps.open-promotion.outputs.open == 'false'"
_COMMIT_STEP = "Commit the promotion and open a pull request"
_FINDER_STEP = "Find an open ledger promotion pull request"
_WARNING_STEP = "Warn on missing bot token and pending backlog"
_PROMOTION_PATH = "post-merge promotion pull requests"
_FALLBACK = "optional fallback"
_OLD_DEMANDS = ("maintainer action required", "required maintainer secret action")
_STAND_IN_GH = """#!/usr/bin/env bash
printf '%s\\n' "$*" >> "${GH_CALL_LOG}"
if [ "$1 $2" = "pr list" ]; then
  cat "${GH_OPEN_HEADS}"
fi
"""
_LEDGER = "holon-knowledge/ledger"

Node = str | list[str]

_ROOT = next(parent for parent in Path(__file__).resolve().parents if (parent / ".github" / "workflows").is_dir())
_WORKFLOW = _ROOT / ".github" / "workflows" / "promote-ledger.yml"
_README = _ROOT / ".github" / "workflows" / "README.md"


def _indent(line: str) -> int:
    return len(line) - len(line.lstrip())


def _unquote(value: str) -> str:
    if len(value) > 1 and value[0] == value[-1] and value[0] in "'\"":
        return value[1:-1]
    return value


def _content(lines: list[str]) -> list[str]:
    return [line.rstrip() for line in lines if line.strip() and not line.strip().startswith("#")]


def _value(inline: str, children: list[str]) -> Node:
    if inline == "|":
        return textwrap.dedent("\n".join(children))
    return _unquote(inline) if inline else children


def mapping(lines: list[str]) -> dict[str, Node]:
    body = _content(lines)
    result: dict[str, Node] = {}
    if not body:
        return result
    level = _indent(body[0])
    key, inline, children = "", "", []
    for line in [*body, ""]:
        if line and _indent(line) > level:
            children.append(line)
            continue
        if key:
            result[key] = _value(inline, children)
        match = _KEY.match(line.strip())
        key, inline, children = (match.group(1), match.group(2), []) if match else ("", "", [])
    return result


def items(lines: list[str]) -> list[dict[str, Node]]:
    body = _content(lines)
    groups: list[list[str]] = []
    for line in body:
        if line.lstrip().startswith("- ") and _indent(line) == _indent(body[0]):
            groups.append([])
            line = line.replace("- ", "  ", 1)
        groups[-1].append(line)
    return [mapping(group) for group in groups]


def _child(node: dict[str, Node], key: str) -> dict[str, Node]:
    value = node[key]
    assert isinstance(value, list), f"{key} is not a block mapping"
    return mapping(value)


def _text(node: dict[str, Node], key: str) -> str:
    value = node.get(key, "")
    assert isinstance(value, str), f"{key} is not a scalar"
    return value


def _workflow() -> dict[str, Node]:
    return mapping(_WORKFLOW.read_text(encoding="utf-8").splitlines())


def _job() -> dict[str, Node]:
    return _child(_child(_workflow(), "jobs"), "promote")


def _steps() -> list[dict[str, Node]]:
    steps = _job()["steps"]
    assert isinstance(steps, list)
    return items(steps)


def _step(prefix: str) -> tuple[int, dict[str, Node]]:
    found = [(index, step) for index, step in enumerate(_steps()) if _text(step, "name").startswith(prefix)]
    assert len(found) == 1, f"expected one step named {prefix!r}"
    return found[0]


def test_triggers_are_daily_schedule_and_dispatch_only() -> None:
    triggers = parse_triggers(_WORKFLOW.read_text(encoding="utf-8"))
    assert set(triggers) == {"schedule", "workflow_dispatch"}
    assert "push" not in triggers
    on = _child(_workflow(), "on")
    schedule = on["schedule"]
    assert isinstance(schedule, list)
    crons = [_text(entry, "cron") for entry in items(schedule)]
    assert len(crons) == 1 and len(crons[0].split()) == 5
    force = _child(_child(_child(on, "workflow_dispatch"), "inputs"), "force")
    assert (force["type"], force["default"]) == ("boolean", "false")


def test_runs_are_serialised_and_the_default_token_is_read_only() -> None:
    workflow = _workflow()
    concurrency = _child(workflow, "concurrency")
    assert _text(concurrency, "group")
    assert concurrency["cancel-in-progress"] == "false"
    assert _child(workflow, "permissions") == {"contents": "read"}


def test_a_missing_token_warns_with_pending_backlog_and_every_later_step_requires_it() -> None:
    assert _child(_job(), "env") == {_TOKEN: f"${{{{ secrets.{_TOKEN} }}}}"}
    steps = _steps()
    sparse_checkout, warning = steps[0], steps[1]
    assert sparse_checkout["if"] == f"env.{_TOKEN} == ''"
    sparse_with = _child(sparse_checkout, "with")
    assert sparse_with["sparse-checkout"] == f"{_LEDGER}/pending"
    assert "token" not in sparse_with
    assert warning["if"] == f"env.{_TOKEN} == ''"
    warning_run = _text(warning, "run")
    assert "::warning::" in warning_run
    assert "::notice::" not in warning_run
    assert f"{_LEDGER}/pending" in warning_run
    assert _TOKEN in warning_run
    assert "exit 1" not in warning_run
    assert _PROMOTION_PATH in warning_run.lower()
    assert _FALLBACK in warning_run.lower()
    assert "Maintainer action required" not in warning_run
    for step in steps[2:]:
        assert _TOKEN_SET in _text(step, "if"), f"{step['name']} runs without the bot token"


def test_the_bots_own_commit_does_not_trigger_another_promotion() -> None:
    assert "push" not in parse_triggers(_WORKFLOW.read_text(encoding="utf-8"))
    message = re.search(r'git commit -m "([^"]+)"', _text(_step(_COMMIT_STEP)[1], "run"))
    assert message and "[ledger-promote]" in message.group(1)


def test_the_path_guard_runs_before_the_commit_and_only_the_ledger_is_staged() -> None:
    guard_index, guard = _step("Fail on changes outside")
    commit_index, commit = _step(_COMMIT_STEP)
    assert guard_index < commit_index
    assert f"'^{_LEDGER}/'" in _text(guard, "run") and "exit 1" in _text(guard, "run")
    assert f"steps.{_text(guard, 'id')}.outputs.changed == 'true'" in _text(commit, "if")
    adds = [line.strip() for line in _text(commit, "run").splitlines() if line.strip().startswith("git add")]
    assert adds == [f"git add -A -- {_LEDGER}"]


def test_nothing_pushes_to_main_merges_or_rebases() -> None:
    text = _WORKFLOW.read_text(encoding="utf-8")
    for forbidden in ("HEAD:main", "gh pr merge", "--auto", "git rebase", "contents: write"):
        assert forbidden not in text


def test_promotion_waits_for_the_open_promotion_pull_request_to_close() -> None:
    install_index, _install = _step("Install dependencies")
    finder_index, finder = _step(_FINDER_STEP)
    promote_index, promote = _step("Promote pending ledger fragments")
    _guard_index, guard = _step("Fail on changes outside")
    assert install_index < finder_index < promote_index
    assert finder["id"] == "open-promotion"
    assert _NO_OPEN_PROMOTION in _text(promote, "if")
    assert _NO_OPEN_PROMOTION in _text(guard, "if")


def test_secrets_reach_only_the_job_environment_and_the_checkout_token() -> None:
    for step in _steps():
        assert "secrets." not in _text(step, "run")
        assert "secrets." not in str(step.get("env", ""))
    for name in (_FINDER_STEP, _COMMIT_STEP):
        assert _child(_step(name)[1], "env") == {"GH_TOKEN": f"${{{{ env.{_TOKEN} }}}}"}
    read_only_checkout = _child(_step("Checkout pending ledger directory")[1], "with")
    assert "secrets." not in str(read_only_checkout.get("token", ""))
    checkout = _child(_step("Checkout repository")[1], "with")
    assert checkout["token"] == f"${{{{ secrets.{_TOKEN} }}}}"
    assert checkout["ref"] == "main"


def test_the_readme_describes_the_workflow_and_its_secret() -> None:
    text = _README.read_text(encoding="utf-8")
    assert "- `promote-ledger.yml`: " in text
    workflow_bullet = next(line for line in text.splitlines() if line.startswith("- `promote-ledger.yml`: "))
    assert "pushes to `main`" not in workflow_bullet
    assert "pull request" in workflow_bullet
    ledger_section = text.partition("\n## Ledger Promotion\n")[2]
    assert _TOKEN in ledger_section
    assert "::warning::" in ledger_section
    assert "no `push` trigger" in ledger_section
    assert "holon-ledger-promote/" in ledger_section
    assert "One promotion pull request at a time" in ledger_section
    assert "`Pull requests: Read and write`" in ledger_section
    assert "no ruleset bypass" in ledger_section


def _ledger_promotion_section(text: str) -> str:
    return text.partition("\n## Ledger Promotion\n")[2].partition("\n## ")[0]


def _workflow_bullet(text: str) -> str:
    lines = text.splitlines()
    start = next(i for i, line in enumerate(lines) if line.startswith("- `promote-ledger.yml`: "))
    bullet = [lines[start]]
    for line in lines[start + 1 :]:
        if not line.startswith("  "):
            break
        bullet.append(line.strip())
    return " ".join(bullet)


def test_the_readme_names_the_promotion_pull_requests_and_the_optional_fallback() -> None:
    text = _README.read_text(encoding="utf-8")
    section = _ledger_promotion_section(text).lower()
    workflow_bullet = _workflow_bullet(text)
    assert _PROMOTION_PATH in workflow_bullet
    assert _PROMOTION_PATH in section
    assert _FALLBACK in section
    for demand in _OLD_DEMANDS:
        assert demand not in section
        assert demand not in workflow_bullet.lower()


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


@pytest.fixture
def step_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, str]:
    isolate_git_global_config(monkeypatch, tmp_path / "git-global")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    gh = bin_dir / "gh"
    gh.write_text(_STAND_IN_GH, encoding="utf-8")
    gh.chmod(0o755)
    (tmp_path / "open-heads").write_text("", encoding="utf-8")
    return {
        "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
        "HOME": str(tmp_path),
        "GIT_CONFIG_GLOBAL": os.environ["GIT_CONFIG_GLOBAL"],
        "GIT_CONFIG_NOSYSTEM": "1",
        "GITHUB_RUN_ID": "42",
        "GITHUB_REPOSITORY": "owner/repo",
        "GITHUB_OUTPUT": str(tmp_path / "github-output"),
        "GH_TOKEN": "dummy",
        "GH_CALL_LOG": str(tmp_path / "gh-calls"),
        "GH_OPEN_HEADS": str(tmp_path / "open-heads"),
    }


def _run_step(name: str, cwd: Path, env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    script = Path(env["GITHUB_OUTPUT"]).with_name("step.sh")
    script.write_text(_text(_step(name)[1], "run"), encoding="utf-8")
    return subprocess.run(
        ["bash", "-euo", "pipefail", str(script)],
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        check=True,
    )


def _gh_calls(env: dict[str, str]) -> list[str]:
    log = Path(env["GH_CALL_LOG"])
    return log.read_text(encoding="utf-8").splitlines() if log.exists() else []


def _promoted_clone(tmp_path: Path) -> tuple[Path, Path]:
    remote = tmp_path / "origin.git"
    _git(tmp_path, "init", "-q", "--bare", "-b", "main", str(remote))
    clone = tmp_path / "clone"
    _git(tmp_path, "clone", "-q", str(remote), str(clone))
    fragment = clone / _LEDGER / "pending" / "plans" / "I-1-a.jsonl"
    fragment.parent.mkdir(parents=True)
    fragment.write_text('{"plan_id": "P-1"}\n', encoding="utf-8")
    (clone / _LEDGER / "plans.jsonl").write_text('{"plan_id": "P-0"}\n', encoding="utf-8")
    _git(clone, "add", "-A")
    _git(clone, "commit", "-qm", "seed")
    _git(clone, "push", "-q", "origin", "HEAD:refs/heads/main")
    fragment.unlink()
    (clone / _LEDGER / "plans.jsonl").write_text('{"plan_id": "P-0"}\n{"plan_id": "P-1"}\n', encoding="utf-8")
    return remote, clone


def test_the_commit_step_opens_one_pull_request_and_leaves_main_alone(tmp_path: Path, step_env: dict[str, str]) -> None:
    remote, clone = _promoted_clone(tmp_path)
    main_before = _git(remote, "rev-parse", "refs/heads/main")
    _run_step(_COMMIT_STEP, clone, step_env)
    assert _git(remote, "rev-parse", "refs/heads/main") == main_before
    branch = "refs/heads/holon-ledger-promote/run-42"
    assert "[ledger-promote]" in _git(remote, "log", "-1", "--format=%s", branch)
    assert _git(remote, "log", "-1", "--format=%an", branch) == "holon-ledger-bot"
    assert _git(remote, "rev-parse", f"{branch}~1") == main_before
    creates = [call for call in _gh_calls(step_env) if call.startswith("pr create")]
    assert len(creates) == 1
    assert "--base main --head holon-ledger-promote/run-42" in creates[0]


@pytest.mark.parametrize(
    ("heads", "expected"),
    [
        (["holon-ledger-promote/run-7"], "open=true"),
        (["feature/x", "holon-ledger-promote/run-7"], "open=true"),
        ([], "open=false"),
        (["feature/holon-ledger-promote/x"], "open=false"),
    ],
)
def test_the_finder_reports_an_open_promotion_pull_request(
    tmp_path: Path, step_env: dict[str, str], heads: list[str], expected: str
) -> None:
    Path(step_env["GH_OPEN_HEADS"]).write_text("".join(f"{head}\n" for head in heads), encoding="utf-8")
    done = _run_step(_FINDER_STEP, tmp_path, step_env)
    assert Path(step_env["GITHUB_OUTPUT"]).read_text(encoding="utf-8").splitlines() == [expected]
    assert ("::notice::" in done.stdout) == (expected == "open=true")
    assert _gh_calls(step_env) == [
        "pr list --repo owner/repo --base main --state open --limit 1000 --json headRefName --jq .[].headRefName"
    ]


def _pending_fragments(work_dir: Path, fragment_count: int) -> None:
    plans = work_dir / _LEDGER / "pending" / "plans"
    plans.mkdir(parents=True)
    for index in range(fragment_count):
        (plans / f"I-{index}-a.jsonl").write_text('{"plan_id": "P-1"}\n', encoding="utf-8")
    (plans / "README.txt").write_text("not a fragment\n", encoding="utf-8")


@pytest.mark.parametrize("fragment_count", [2, None])
def test_the_warning_step_summary_names_the_promotion_pull_requests(
    tmp_path: Path, step_env: dict[str, str], fragment_count: int | None
) -> None:
    work_dir = tmp_path / "work"
    work_dir.mkdir()
    if fragment_count is not None:
        _pending_fragments(work_dir, fragment_count)
    summary = tmp_path / "step-summary"
    done = _run_step(_WARNING_STEP, work_dir, {**step_env, "GITHUB_STEP_SUMMARY": str(summary)})
    assert done.stdout.startswith("::warning::")
    assert f"({fragment_count or 0} pending fragment(s)" in done.stdout
    summary_text = summary.read_text(encoding="utf-8")
    assert summary_text == done.stdout.removeprefix("::warning::")
    assert _TOKEN in summary_text
    assert _PROMOTION_PATH in summary_text.lower()
    assert _FALLBACK in summary_text
    for forbidden in ("Maintainer action required", "configure"):
        assert forbidden not in summary_text


def test_workflow_yaml_is_self_explaining() -> None:
    findings = find_comments_and_docstrings(
        ".github/workflows/promote-ledger.yml",
        _WORKFLOW.read_text(encoding="utf-8"),
    )
    assert findings == []


_SNIPPET = """\
top: 'quoted'
job:
  # a comment
  steps:
    - name: One
      run: |
        echo one
          indented
    - name: Two
      with:
        token: x
"""


def test_mapping_reads_scalars_and_nested_blocks() -> None:
    top = mapping(_SNIPPET.splitlines())
    assert top["top"] == "quoted"
    assert set(_child(top, "job")) == {"steps"}


def test_items_split_steps_and_keep_literal_run_blocks() -> None:
    steps = _child(mapping(_SNIPPET.splitlines()), "job")["steps"]
    assert isinstance(steps, list)
    one, two = items(steps)
    assert one == {"name": "One", "run": "echo one\n  indented"}
    assert _child(two, "with") == {"token": "x"}
