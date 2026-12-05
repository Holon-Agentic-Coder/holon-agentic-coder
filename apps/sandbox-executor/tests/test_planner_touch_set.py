"""The planner records the plan's touch set on its plans.jsonl row, and the lazy imports never cycle."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest
from sandbox_executor.entrypoint import planner
from sandbox_executor.flow.stages.plan_scope_guard import _out_of_scope_touch_set_paths
from sandbox_executor.git import is_generated_path, is_metadata_path
from sandbox_executor.touch_set import TouchSet, TouchSetEntry, code_paths, out_of_set_files

GENERATED_MAP = "apps/sandbox-executor/src/sandbox_executor/flow/lazy_exports.json"
FLOW_LOADER = "apps/sandbox-executor/src/sandbox_executor/flow/lazy_exports.py"


def test_touch_set_field_with_the_section(tmp_path):
    plan = tmp_path / "P-1.md"
    plan.write_text(
        "# Plan\n\n## Touch Set\n\n- `src/a.py` symbols: run\n- `docs/`\n\n## Step 1: x\n", encoding="utf-8"
    )
    assert planner._touch_set_field(str(plan)) == {
        "touch_set": [{"path": "src/a.py", "symbols": ["run"]}, {"path": "docs/"}]
    }


def test_touch_set_field_without_the_section_is_null_with_a_warning(tmp_path, capsys):
    plan = tmp_path / "P-1.md"
    plan.write_text("# Plan\n\n## Step 1: x\n", encoding="utf-8")
    assert planner._touch_set_field(str(plan)) == {"touch_set": None}
    assert "no '## Touch Set' section" in capsys.readouterr().err


def test_touch_set_field_with_a_placeholder_is_an_empty_list(tmp_path):
    plan = tmp_path / "P-1.md"
    plan.write_text("## Touch Set\n\n- none\n", encoding="utf-8")
    assert planner._touch_set_field(str(plan)) == {"touch_set": []}


def test_touch_set_field_never_fails_the_plan(tmp_path, capsys):
    assert planner._touch_set_field(str(tmp_path / "missing.md")) == {"touch_set": None}
    assert "could not parse the plan's touch set" in capsys.readouterr().err


def test_touch_set_field_warns_about_folder_and_wildcard_entries_and_keeps_them(tmp_path, capsys):
    plan = tmp_path / "P-1.md"
    plan.write_text("## Touch Set\n\n- `src/a.py`\n- `docs/`\n- `tests/test_*.py`\n", encoding="utf-8")
    assert planner._touch_set_field(str(plan)) == {
        "touch_set": [{"path": "src/a.py"}, {"path": "docs/"}, {"path": "tests/test_*.py"}]
    }
    err = capsys.readouterr().err
    assert "folder or wildcard entries (docs/, tests/test_*.py)" in err and "prefer module paths" in err


def test_touch_set_field_with_literal_paths_only_prints_nothing(tmp_path, capsys):
    plan = tmp_path / "P-1.md"
    plan.write_text("## Touch Set\n\n- `src/a.py`\n- `app/[id]/page.tsx`\n", encoding="utf-8")
    assert planner._touch_set_field(str(plan)) == {"touch_set": [{"path": "src/a.py"}, {"path": "app/[id]/page.tsx"}]}
    assert capsys.readouterr().err == ""


BUDGET_PLAN = "## Touch Set\n\n- `src/a.py`\n- `holon-config/hygiene/module_budgets.json`\n- `holon-config/`\n"


def test_touch_set_field_drops_the_budget_configuration_without_authorisation(tmp_path, capsys):
    plan = tmp_path / "P-1.md"
    plan.write_text(BUDGET_PLAN, encoding="utf-8")
    assert planner._touch_set_field(str(plan), {"branch": "I-1-x"}) == {
        "touch_set": [{"path": "src/a.py"}, {"path": "holon-config/"}]
    }
    assert "holon-config/hygiene/module_budgets.json" in capsys.readouterr().err


def test_touch_set_field_keeps_the_budget_configuration_when_the_intent_quotes_the_maintainer(tmp_path, capsys):
    plan = tmp_path / "P-1.md"
    plan.write_text(BUDGET_PLAN, encoding="utf-8")
    intent = {"module_budget_change": "Maintainer: raise pipeline.py to 440 lines."}
    assert planner._touch_set_field(str(plan), intent) == {
        "touch_set": [
            {"path": "src/a.py"},
            {"path": "holon-config/hygiene/module_budgets.json"},
            {"path": "holon-config/"},
        ]
    }
    assert "dropped from the touch set" not in capsys.readouterr().err


def test_touch_set_field_without_the_section_stays_null_without_authorisation(tmp_path):
    plan = tmp_path / "P-1.md"
    plan.write_text("# Plan\n\n## Step 1: x\n", encoding="utf-8")
    assert planner._touch_set_field(str(plan), {}) == {"touch_set": None}


@pytest.mark.parametrize(
    "module",
    [
        "sandbox_executor.entrypoint.planner",
        "sandbox_executor.calibration",
        "sandbox_executor.touch_set",
        "sandbox_executor.touch_set_overlap",
    ],
)
def test_importing_first_in_a_fresh_interpreter_does_not_cycle(module):
    code = f"import {module}; from sandbox_executor.touch_set import parse_touch_set_section"
    src_dir = str(Path(planner.__file__).resolve().parents[2])
    env = {**os.environ, "PYTHONPATH": os.pathsep.join(filter(None, [src_dir, os.environ.get("PYTHONPATH")]))}
    result = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, timeout=60, env=env, check=False
    )
    assert result.returncode == 0, result.stderr


def test_the_touch_set_guard_never_counts_the_generated_map_as_out_of_set():
    declared = TouchSet((TouchSetEntry("src/declared.py"),))
    assert out_of_set_files(declared, [GENERATED_MAP, "src/real.py", "src/declared.py"]) == ["src/real.py"]


def test_code_paths_drop_the_generated_map_but_keep_its_loader():
    assert code_paths([GENERATED_MAP, FLOW_LOADER, f"./{GENERATED_MAP}"]) == [FLOW_LOADER]


@pytest.mark.parametrize(
    "path",
    [
        GENERATED_MAP,
        f"./{GENERATED_MAP}",
        f"/{GENERATED_MAP}",
        f"apps/sandbox-executor/src/sandbox_executor/flow/old.json => {GENERATED_MAP}",
    ],
)
def test_the_generated_map_is_generated_in_every_diff_form(path):
    assert is_generated_path(path)


@pytest.mark.parametrize(
    "path",
    [
        FLOW_LOADER,
        f"{GENERATED_MAP}x",
        "apps/sandbox-executor/src/sandbox_executor/flow/",
        "apps/sandbox-executor/src/sandbox_executor/flow",
        f"other/{GENERATED_MAP}",
    ],
)
def test_only_the_exact_generated_map_is_generated(path):
    assert not is_generated_path(path)


def test_the_generated_map_is_not_metadata():
    assert not is_metadata_path(GENERATED_MAP)


def test_the_plan_scope_guard_accepts_the_generated_map_without_a_scope_entry():
    intent = {"scope": ["src/real.py"]}
    plan = f"# Plan\n\n## Touch Set\n\n- `src/real.py`\n- `{GENERATED_MAP}`\n"
    assert _out_of_scope_touch_set_paths(intent, plan) == []
    unscoped_loader = f"# Plan\n\n## Touch Set\n\n- `src/real.py`\n- `{FLOW_LOADER}`\n"
    assert _out_of_scope_touch_set_paths(intent, unscoped_loader) == [FLOW_LOADER]
