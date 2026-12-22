from __future__ import annotations

import contextlib
import os
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor.entrypoint.test_measurement import TestMeasurement
from sandbox_executor.flow import FlowContext
from sandbox_executor.flow.review import local_tests
from sandbox_executor.flow.stages import codemod_executor, codemod_ops_ast
from sandbox_executor.flow.stages.codemod_ops_ast import _Codemod
from sandbox_executor.flow.stages.execute import ExecuteStage

from tests.shallow_wrapper_helpers import checked_git

PLAN = "I-1-x/P-2-claude-agent-claude-opus-5-5/_"
PLAN_PREFIX = PLAN.removesuffix("/_")
EXECUTE = "sandbox_executor.flow.stages.execute"

DECORATED_SOURCE = """import deco


@deco.decorate
async def fetch(url):
    return url
"""

CLASS_SOURCE = """class Widget(Base):
    value = 1
"""

NESTED_SOURCE = """def outer():
    def helper():
        return 1

    return helper
"""


def _write(repo_dir: str, rel: str, content: str) -> None:
    path = Path(repo_dir) / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


def ok_gate(_repo_dir: str, _argv: tuple[str, ...]) -> int:
    return 0


@pytest.fixture(autouse=True)
def stub_codemod_test_gate(monkeypatch: pytest.MonkeyPatch) -> None:
    passing = TestMeasurement(1.0, 2, 0, 0, 0, None, "")
    monkeypatch.setattr(local_tests, "run_measurement", lambda _workspace: passing)


@pytest.fixture
def repo_dir(tmp_path: Path) -> str:
    root = str(tmp_path)
    checked_git(root, "init", "-q")
    _write(root, "src/a.py", DECORATED_SOURCE)
    checked_git(root, "add", "--", ".")
    checked_git(root, "commit", "-q", "-m", "seed")
    checked_git(root, "checkout", "-q", "-b", PLAN)
    return root


def context_for(
    repo_dir: str, codemods: list[Any] | None = None, scope: tuple[str, ...] = ("src/a.py",)
) -> FlowContext:
    intent: dict[str, Any] = {"slug": "x", "scope": list(scope)}
    if codemods is not None:
        intent["codemods"] = codemods
    return FlowContext(
        repo_dir=repo_dir,
        plan_branch=PLAN,
        intent_data=intent,
        agent="claude-agent",
        model="claude-opus-5-5",
    )


class TestApplyMoveSymbolDirect:
    def test_moves_a_decorated_async_function_verbatim_and_creates_the_target(self, tmp_path):
        _write(tmp_path, "src/a.py", DECORATED_SOURCE)
        refusal = codemod_ops_ast._apply_move_symbol(
            str(tmp_path), _Codemod(op="move_symbol", path="src/a.py", target="pkg/dest.py", symbol="fetch")
        )
        assert refusal is None
        assert (tmp_path / "src/a.py").read_text(encoding="utf-8") == "import deco\n"
        assert (tmp_path / "pkg/dest.py").read_text(
            encoding="utf-8"
        ) == "@deco.decorate\nasync def fetch(url):\n    return url\n"

    def test_appends_a_class_into_an_existing_target_with_blank_line_separation(self, tmp_path):
        _write(tmp_path, "src/keep.py", "import os\n\n\nvalue = os\n")
        _write(tmp_path, "src/move.py", CLASS_SOURCE)
        _write(tmp_path, "src/dest.py", "import sys\n")
        refusal = codemod_ops_ast._apply_move_symbol(
            str(tmp_path), _Codemod(op="move_symbol", path="src/move.py", target="src/dest.py", symbol="Widget")
        )
        assert refusal is None
        assert (tmp_path / "src/move.py").read_text(encoding="utf-8") == ""
        assert (tmp_path / "src/dest.py").read_text(
            encoding="utf-8"
        ) == "import sys\n\n\nclass Widget(Base):\n    value = 1\n"

    def test_leaves_a_reexport_import_after_the_source_imports_when_requested(self, tmp_path):
        _write(
            tmp_path,
            "src/a.py",
            "from __future__ import annotations\n\nimport os\n\n\ndef helper():\n    return os\n",
        )
        refusal = codemod_ops_ast._apply_move_symbol(
            str(tmp_path),
            _Codemod(op="move_symbol", path="src/a.py", target="pkg/other.py", symbol="helper", reexport=True),
        )
        assert refusal is None
        assert (tmp_path / "src/a.py").read_text(
            encoding="utf-8"
        ) == "from __future__ import annotations\n\nimport os\n\nfrom pkg.other import helper\n"
        assert (tmp_path / "pkg/other.py").read_text(encoding="utf-8") == "def helper():\n    return os\n"

    def test_places_a_same_package_reexport_adjacent_without_a_blank_line(self, tmp_path):
        _write(tmp_path, "src/a.py", "from pkg.a import Alpha\n\n\ndef helper():\n    return Alpha\n")
        refusal = codemod_ops_ast._apply_move_symbol(
            str(tmp_path),
            _Codemod(op="move_symbol", path="src/a.py", target="pkg/other.py", symbol="helper", reexport=True),
        )
        assert refusal is None
        assert (tmp_path / "src/a.py").read_text(
            encoding="utf-8"
        ) == "from pkg.a import Alpha\nfrom pkg.other import helper\n"

    def test_separates_a_reexport_from_module_code_that_follows_it(self, tmp_path):
        _write(tmp_path, "src/a.py", "import os\n\nCONSTANT = 1\n\n\ndef helper():\n    return os\n")
        refusal = codemod_ops_ast._apply_move_symbol(
            str(tmp_path),
            _Codemod(op="move_symbol", path="src/a.py", target="pkg/other.py", symbol="helper", reexport=True),
        )
        assert refusal is None
        assert (tmp_path / "src/a.py").read_text(
            encoding="utf-8"
        ) == "import os\n\nfrom pkg.other import helper\n\nCONSTANT = 1\n"

    def test_separates_a_reexport_from_code_when_the_source_has_no_imports(self, tmp_path):
        _write(tmp_path, "src/a.py", "CONSTANT = 1\n\n\ndef helper():\n    return 2\n")
        refusal = codemod_ops_ast._apply_move_symbol(
            str(tmp_path),
            _Codemod(op="move_symbol", path="src/a.py", target="pkg/other.py", symbol="helper", reexport=True),
        )
        assert refusal is None
        assert (tmp_path / "src/a.py").read_text(encoding="utf-8") == "from pkg.other import helper\n\nCONSTANT = 1\n"

    def test_inserts_a_reexport_at_its_sorted_position_within_the_import_section(self, tmp_path):
        _write(tmp_path, "src/a.py", "from pkg.a import A\nfrom pkg.z import Z\n\n\ndef helper():\n    return Z\n")
        refusal = codemod_ops_ast._apply_move_symbol(
            str(tmp_path),
            _Codemod(op="move_symbol", path="src/a.py", target="pkg/other.py", symbol="helper", reexport=True),
        )
        assert refusal is None
        assert (tmp_path / "src/a.py").read_text(
            encoding="utf-8"
        ) == "from pkg.a import A\nfrom pkg.other import helper\nfrom pkg.z import Z\n"

    def test_inserts_a_capitalised_reexport_at_its_case_insensitive_sorted_position(self, tmp_path):
        _write(tmp_path, "src/a.py", "from pkg.a import A\n\n\ndef helper():\n    return A\n")
        refusal = codemod_ops_ast._apply_move_symbol(
            str(tmp_path),
            _Codemod(op="move_symbol", path="src/a.py", target="pkg/Zed.py", symbol="helper", reexport=True),
        )
        assert refusal is None
        assert (tmp_path / "src/a.py").read_text(
            encoding="utf-8"
        ) == "from pkg.a import A\nfrom pkg.Zed import helper\n"

    def test_refuses_an_unparsable_source_without_touching_either_file(self, tmp_path):
        _write(tmp_path, "src/a.py", "def broken(:\n    pass\n")
        refusal = codemod_ops_ast._apply_move_symbol(
            str(tmp_path), _Codemod(op="move_symbol", path="src/a.py", target="src/dest.py", symbol="broken")
        )
        assert refusal is not None
        assert "cannot parse src/a.py" in refusal
        assert (tmp_path / "src/a.py").read_text(encoding="utf-8") == "def broken(:\n    pass\n"
        assert not (tmp_path / "src/dest.py").exists()

    def test_refuses_an_unparsable_target_without_touching_the_source(self, tmp_path):
        _write(tmp_path, "src/a.py", "def helper():\n    return 1\n")
        _write(tmp_path, "src/dest.py", "def broken(:\n")
        refusal = codemod_ops_ast._apply_move_symbol(
            str(tmp_path), _Codemod(op="move_symbol", path="src/a.py", target="src/dest.py", symbol="helper")
        )
        assert refusal is not None
        assert "cannot parse src/dest.py" in refusal
        assert (tmp_path / "src/a.py").read_text(encoding="utf-8") == "def helper():\n    return 1\n"

    def test_leaves_a_distant_blank_run_untouched_when_moving_a_symbol(self, tmp_path):
        _write(
            tmp_path,
            "src/a.py",
            "def keep_a():\n    return 1\n\n\n\n\ndef keep_b():\n    return 2\n\n\ndef helper():\n    return 3\n",
        )
        refusal = codemod_ops_ast._apply_move_symbol(
            str(tmp_path), _Codemod(op="move_symbol", path="src/a.py", target="src/dest.py", symbol="helper")
        )
        assert refusal is None
        assert (tmp_path / "src/a.py").read_text(
            encoding="utf-8"
        ) == "def keep_a():\n    return 1\n\n\n\n\ndef keep_b():\n    return 2\n"

    def test_refuses_a_missing_symbol_without_touching_either_file(self, tmp_path):
        _write(tmp_path, "src/a.py", CLASS_SOURCE)
        refusal = codemod_ops_ast._apply_move_symbol(
            str(tmp_path), _Codemod(op="move_symbol", path="src/a.py", target="src/dest.py", symbol="absent")
        )
        assert refusal is not None
        assert "no top-level definition" in refusal
        assert (tmp_path / "src/a.py").read_text(encoding="utf-8") == CLASS_SOURCE
        assert not (tmp_path / "src/dest.py").exists()

    def test_refuses_a_symbol_defined_more_than_once_at_top_level(self, tmp_path):
        _write(tmp_path, "src/a.py", "def helper():\n    return 1\n\n\ndef helper():\n    return 2\n")
        refusal = codemod_ops_ast._apply_move_symbol(
            str(tmp_path), _Codemod(op="move_symbol", path="src/a.py", target="src/dest.py", symbol="helper")
        )
        assert refusal is not None
        assert "2 top-level definitions" in refusal
        assert (tmp_path / "src/a.py").read_text(encoding="utf-8").count("def helper()") == 2
        assert not (tmp_path / "src/dest.py").exists()

    def test_refuses_a_nested_function_that_is_not_top_level(self, tmp_path):
        _write(tmp_path, "src/a.py", NESTED_SOURCE)
        refusal = codemod_ops_ast._apply_move_symbol(
            str(tmp_path), _Codemod(op="move_symbol", path="src/a.py", target="src/dest.py", symbol="helper")
        )
        assert refusal is not None
        assert "no top-level definition" in refusal
        assert (tmp_path / "src/a.py").read_text(encoding="utf-8") == NESTED_SOURCE

    def test_refuses_a_symbol_already_defined_in_the_target(self, tmp_path):
        _write(tmp_path, "src/a.py", CLASS_SOURCE)
        _write(tmp_path, "src/dest.py", "class Widget(Base):\n    value = 2\n")
        refusal = codemod_ops_ast._apply_move_symbol(
            str(tmp_path), _Codemod(op="move_symbol", path="src/a.py", target="src/dest.py", symbol="Widget")
        )
        assert refusal is not None
        assert "already defined" in refusal
        assert (tmp_path / "src/a.py").read_text(encoding="utf-8") == CLASS_SOURCE
        assert (tmp_path / "src/dest.py").read_text(encoding="utf-8") == "class Widget(Base):\n    value = 2\n"


class TestApplyUvLockDirect:
    def test_runs_uv_lock_through_the_patchable_command_runner(self, tmp_path, monkeypatch):
        calls: list[tuple[str, tuple[str, ...]]] = []

        def runner(repo_dir: str, argv: tuple[str, ...]) -> int:
            calls.append((repo_dir, argv))
            return 0

        monkeypatch.setattr(codemod_executor, "run_command", runner)
        assert codemod_executor._apply_uv_lock(str(tmp_path), _Codemod(op="uv_lock", path="uv.lock")) is None
        assert calls == [(str(tmp_path), ("uv", "lock"))]

    def test_reports_a_nonzero_uv_lock_exit_code(self, tmp_path, monkeypatch):
        monkeypatch.setattr(codemod_executor, "run_command", lambda _repo, _argv: 2)
        refusal = codemod_executor._apply_uv_lock(str(tmp_path), _Codemod(op="uv_lock", path="uv.lock"))
        assert refusal is not None
        assert "uv lock failed with exit code 2" in refusal


class TestMoveSymbolThroughTheExecutor:
    def test_move_symbol_runs_on_a_new_execution_branch_and_commits_both_paths(self, repo_dir):
        _write(repo_dir, "src/a.py", "import deco\n\n\ndef helper():\n    return deco\n")
        codemods = [{"op": "move_symbol", "path": "src/a.py", "target_path": "src/b.py", "symbol": "helper"}]
        context = context_for(repo_dir, codemods, scope=("src/a.py", "src/b.py"))
        assert codemod_executor.run_codemod_execution(context, codemods, ok_gate) == 0
        assert Path(repo_dir, "src/b.py").read_text(encoding="utf-8") == "def helper():\n    return deco\n"
        assert Path(repo_dir, "src/a.py").read_text(encoding="utf-8") == "import deco\n"
        listed = checked_git(repo_dir, "ls-tree", "-r", "--name-only", "HEAD").splitlines()
        assert "src/b.py" in listed

    def test_refuses_a_source_outside_the_touch_set_before_any_mutation(self, repo_dir):
        codemods = [{"op": "move_symbol", "path": "src/a.py", "target_path": "src/b.py", "symbol": "fetch"}]
        context = context_for(repo_dir, codemods, scope=("src/b.py",))
        assert codemod_executor.run_codemod_execution(context, codemods, ok_gate) == 1
        assert Path(repo_dir, "src/a.py").read_text(encoding="utf-8") == DECORATED_SOURCE
        assert not os.path.exists(os.path.join(repo_dir, "src/b.py"))
        assert checked_git(repo_dir, "rev-parse", "--abbrev-ref", "HEAD") == PLAN
        assert any("outside the plan touch set" in line for line in context.logs)

    def test_refuses_a_target_outside_the_touch_set_before_any_mutation(self, repo_dir):
        codemods = [{"op": "move_symbol", "path": "src/a.py", "target_path": "src/b.py", "symbol": "fetch"}]
        context = context_for(repo_dir, codemods, scope=("src/a.py",))
        assert codemod_executor.run_codemod_execution(context, codemods, ok_gate) == 1
        assert Path(repo_dir, "src/a.py").read_text(encoding="utf-8") == DECORATED_SOURCE
        assert not os.path.exists(os.path.join(repo_dir, "src/b.py"))
        assert checked_git(repo_dir, "rev-parse", "--abbrev-ref", "HEAD") == PLAN
        assert any("outside the plan touch set" in line for line in context.logs)

    def test_rolls_back_the_source_when_the_moved_symbol_is_missing(self, repo_dir):
        codemods = [{"op": "move_symbol", "path": "src/a.py", "target_path": "src/b.py", "symbol": "absent"}]
        context = context_for(repo_dir, codemods, scope=("src/a.py", "src/b.py"))
        assert codemod_executor.run_codemod_execution(context, codemods, ok_gate) == 1
        assert Path(repo_dir, "src/a.py").read_text(encoding="utf-8") == DECORATED_SOURCE
        assert checked_git(repo_dir, "rev-parse", "--abbrev-ref", "HEAD") == PLAN
        assert any("no top-level definition" in line for line in context.logs)

    def test_refuses_an_unparsable_source_and_restores_the_plan_branch(self, repo_dir):
        broken = "import deco\n\n\ndef helper(:\n    pass\n"
        _write(repo_dir, "src/a.py", broken)
        codemods = [{"op": "move_symbol", "path": "src/a.py", "target_path": "src/b.py", "symbol": "helper"}]
        context = context_for(repo_dir, codemods, scope=("src/a.py", "src/b.py"))
        assert codemod_executor.run_codemod_execution(context, codemods, ok_gate) == 1
        assert Path(repo_dir, "src/a.py").read_text(encoding="utf-8") == broken
        assert not os.path.exists(os.path.join(repo_dir, "src/b.py"))
        assert checked_git(repo_dir, "rev-parse", "--abbrev-ref", "HEAD") == PLAN
        assert any("cannot parse" in line for line in context.logs)


class TestUvLockThroughTheExecutor:
    def test_uv_lock_defaults_to_the_lockfile_and_runs_the_command(self, repo_dir, monkeypatch):
        calls: list[tuple[str, tuple[str, ...]]] = []

        def runner(repo: str, argv: tuple[str, ...]) -> int:
            calls.append((repo, argv))
            _write(repo, "uv.lock", "# generated\n")
            return 0

        monkeypatch.setattr(codemod_executor, "run_command", runner)
        codemods = [{"op": "uv_lock"}]
        context = context_for(repo_dir, codemods, scope=("uv.lock",))
        assert codemod_executor.run_codemod_execution(context, codemods, ok_gate) == 0
        assert calls == [(repo_dir, ("uv", "lock"))]
        assert Path(repo_dir, "uv.lock").read_text(encoding="utf-8") == "# generated\n"

    def test_refuses_a_failing_uv_lock_and_restores_the_plan_branch(self, repo_dir, monkeypatch):
        monkeypatch.setattr(codemod_executor, "run_command", lambda *_a: 1)
        codemods = [{"op": "uv_lock"}]
        context = context_for(repo_dir, codemods, scope=("uv.lock",))
        assert codemod_executor.run_codemod_execution(context, codemods, ok_gate) == 1
        assert checked_git(repo_dir, "rev-parse", "--abbrev-ref", "HEAD") == PLAN
        assert Path(repo_dir, "src/a.py").read_text(encoding="utf-8") == DECORATED_SOURCE
        assert not os.path.exists(os.path.join(repo_dir, "uv.lock"))
        assert any("uv lock failed" in line for line in context.logs)

    def test_refuses_uv_lock_when_the_lockfile_is_outside_the_touch_set(self, repo_dir):
        codemods = [{"op": "uv_lock"}]
        context = context_for(repo_dir, codemods, scope=("src/a.py",))
        assert codemod_executor.run_codemod_execution(context, codemods, ok_gate) == 1
        assert checked_git(repo_dir, "rev-parse", "--abbrev-ref", "HEAD") == PLAN
        assert any("outside the plan touch set" in line for line in context.logs)


class TestLlmFallbackUnchanged:
    def _stub_dispatch_environment(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(f"{EXECUTE}.replan_feedback_env", lambda *_a: contextlib.nullcontext())
        monkeypatch.setattr(f"{EXECUTE}.consume_target_merge_notice", lambda *_a: "")
        monkeypatch.setattr(f"{EXECUTE}.hold_unrecorded_executions", lambda _c, _p, before: set(before))
        monkeypatch.setattr(f"{EXECUTE}._record_execution_before_push", lambda *_a: None)
        monkeypatch.setattr(f"{EXECUTE}.publish_new_child_branches", lambda *_a, **_k: None)
        monkeypatch.setattr(f"{EXECUTE}.remote_error", lambda *_a: None)
        monkeypatch.setattr(f"{EXECUTE}.rejected_push_recovery", lambda *_a: None)
        monkeypatch.setattr(f"{EXECUTE}.held_execution_failure", lambda *_a: None)
        monkeypatch.setattr(f"{EXECUTE}.rejected_push_failure", lambda *_a: None)
        monkeypatch.setattr(f"{EXECUTE}._local_executions_before_dispatch", lambda *_a: set())

    def test_intents_without_codemods_keep_the_llm_dispatch(self, repo_dir, monkeypatch):
        self._stub_dispatch_environment(monkeypatch)
        dispatched: list[str] = []
        monkeypatch.setattr(f"{EXECUTE}._dispatch_role", lambda _c, role, _args: dispatched.append(role) or 0)
        monkeypatch.setattr(
            codemod_executor,
            "run_codemod_execution",
            lambda *_a, **_k: pytest.fail("the codemod fast path must not run without declared codemods"),
        )
        stage = ExecuteStage(context_for(repo_dir))
        assert stage.dispatch_executor() is None
        assert dispatched == ["executor"]
