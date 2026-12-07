"""Tests for the ``holon intent-check`` scope rules on hermetic ``tmp_path`` git repositories."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest
from sandbox_executor.harness_reference_patterns import find_references, sample_reference
from sandbox_executor.intent_assumption_rules import default_assumptions_fields
from sandbox_executor.intent_scope_check import (
    DraftIntent,
    IntentScopeReport,
    ScopeEntry,
    check_intent_scope,
    load_intent,
    render_text,
    to_json,
)
from sandbox_executor.intent_scope_graph import imported_modules, module_name

_LAYOUT = {
    "src/pkg/__init__.py": "",
    "src/pkg/core.py": "def thing():\n    return 1\n",
    "src/pkg/util.py": "VALUE = 1\n",
    "tests/test_core.py": "import pytest\n\nfrom pkg.core import thing\n\nassert thing() == 1\n",
    "README.md": "# pkg\n",
}


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True, text=True).stdout


def _commit(repo: Path, message: str) -> None:
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", message)


def _make_repo(tmp_path: Path, overrides: dict[str, str] | None = None) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main", "-q")
    # One commit per file, so the setup itself adds no co-change pairs.
    for rel, text in {**_LAYOUT, **(overrides or {})}.items():
        (repo / rel).parent.mkdir(parents=True, exist_ok=True)
        (repo / rel).write_text(text, encoding="utf-8")
        _commit(repo, f"add {rel}")
    return repo


def _touch_together(repo: Path, paths: list[str], times: int) -> None:
    for round_number in range(times):
        for path in paths:
            target = repo / path
            target.parent.mkdir(parents=True, exist_ok=True)
            with target.open("a", encoding="utf-8") as handle:
                handle.write(f"# change {round_number}\n")
        _commit(repo, f"co-change {round_number}")


def _check(repo: Path, scope: list[str], criteria: list[str] | None = None) -> IntentScopeReport:
    intent = DraftIntent(
        scope=[ScopeEntry.parse(entry) for entry in scope],
        acceptance_criteria=criteria or [],
        payload={**default_assumptions_fields(), "scope": scope, "acceptance_criteria": criteria or []},
    )
    return check_intent_scope(intent, str(repo))


def _proposed(report: IntentScopeReport) -> dict[str, str]:
    return {item.path: item.reason for item in report.proposed}


def test_module_name_strips_src_and_maps_tests() -> None:
    assert module_name("apps/x/src/pkg/core.py") == "pkg.core"
    assert module_name("src/pkg/__init__.py") == "pkg"
    assert module_name("apps/x/tests/cli/test_a.py") == "tests.cli.test_a"
    assert module_name("README.md") is None


def test_relative_imports_resolve_against_the_package(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path, {"src/pkg/sub/mod.py": "from .. import core\nfrom . import sibling\n"})
    assert {"pkg", "pkg.core", "pkg.sub", "pkg.sub.sibling"} <= imported_modules(str(repo), "src/pkg/sub/mod.py")


def test_listed_source_proposes_the_test_that_imports_it(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path)
    report = _check(repo, ["src/pkg/core.py"])
    assert _proposed(report) == {"tests/test_core.py": "test imports listed module"}
    assert report.proposed[0].source == "src/pkg/core.py"


def test_listed_test_proposes_the_source_modules_it_imports(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path)
    report = _check(repo, ["tests/test_core.py"])
    assert _proposed(report) == {"src/pkg/core.py": "listed test imports this module"}


@pytest.mark.parametrize("init_text", ["from .core import thing\n", "from pkg import core\n"])
def test_reexporting_package_init_is_proposed(tmp_path: Path, init_text: str) -> None:
    repo = _make_repo(tmp_path, {"src/pkg/__init__.py": init_text})
    report = _check(repo, ["src/pkg/core.py", "tests/test_core.py"])
    assert _proposed(report) == {"src/pkg/__init__.py": "package __init__.py re-exports listed module"}


def test_package_init_that_does_not_import_the_module_is_not_proposed(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path, {"src/pkg/__init__.py": "from .util import VALUE\n"})
    assert _proposed(_check(repo, ["src/pkg/core.py", "tests/test_core.py"])) == {}


@pytest.mark.parametrize(
    ("times", "expected"), [(3, {"README.md": "co-changed 3x with src/pkg/util.py"}), (2, {})], ids=["three", "two"]
)
def test_partner_is_proposed_from_three_shared_commits(tmp_path: Path, times: int, expected: dict[str, str]) -> None:
    repo = _make_repo(tmp_path)
    _touch_together(repo, ["src/pkg/util.py", "README.md"], times=times)
    assert _proposed(_check(repo, ["src/pkg/util.py"])) == expected


def test_bookkeeping_partner_is_never_proposed(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path)
    _touch_together(repo, ["src/pkg/util.py", "plans/P-1.md"], times=4)
    assert _proposed(_check(repo, ["src/pkg/util.py"])) == {}


def test_repository_without_history_proposes_nothing(tmp_path: Path) -> None:
    repo = tmp_path / "empty"
    repo.mkdir()
    _git(repo, "init", "-b", "main", "-q")
    report = _check(repo, ["new: src/a.py"])
    assert (report.missing, report.proposed) == ([], [])


def test_missing_listed_path_is_reported(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path)
    report = _check(repo, ["src/pkg/absent.py", "/etc/passwd"])
    assert report.missing == ["/etc/passwd", "src/pkg/absent.py"]


@pytest.mark.parametrize("entry", ["src/pkg/absent.py (new)", "new: src/pkg/absent.py", "NEW:src/pkg/absent.py"])
def test_path_marked_new_is_not_missing(tmp_path: Path, entry: str) -> None:
    repo = _make_repo(tmp_path)
    parsed = ScopeEntry.parse(entry)
    assert (parsed.path, parsed.marked_new) == ("src/pkg/absent.py", True)
    assert _check(repo, [entry]).missing == []


def test_unnamed_listed_file_is_a_warning_and_not_a_proposal(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path)
    report = _check(repo, ["src/pkg/util.py"], ["The tool works."])
    assert report.warnings == ["src/pkg/util.py: no acceptance criterion names it by path, file name or module name"]
    assert report.proposed == []


@pytest.mark.parametrize(
    "criterion",
    ["src/pkg/util.py is updated", "util.py is updated", "the util helper is updated", "pkg.util exports VALUE"],
)
def test_naming_the_file_clears_the_warning(tmp_path: Path, criterion: str) -> None:
    repo = _make_repo(tmp_path)
    assert _check(repo, ["src/pkg/util.py"], [criterion]).warnings == []


def test_stem_inside_a_longer_word_does_not_clear_the_warning(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path)
    assert _check(repo, ["src/pkg/util.py"], ["utilities are updated"]).warnings != []


def test_proposals_skip_scope_paths_and_are_sorted_and_unique(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path, {"src/pkg/__init__.py": "from .core import thing\n"})
    _touch_together(repo, ["src/pkg/core.py", "tests/test_core.py", "src/pkg/util.py"], times=3)
    report = _check(repo, ["src/pkg/core.py", "src/pkg/util.py"])
    paths = [item.path for item in report.proposed]
    assert paths == ["src/pkg/__init__.py", "tests/test_core.py"]
    assert _proposed(report)["tests/test_core.py"] == "test imports listed module"


def test_load_intent_reads_scope_and_criteria(tmp_path: Path) -> None:
    intent_file = tmp_path / "intent.json"
    intent_file.write_text('{"scope": ["./a.py (new)"], "acceptance_criteria": ["a.py exists"]}', encoding="utf-8")
    intent = load_intent(str(intent_file))
    assert intent.scope == [ScopeEntry("a.py", True)]
    assert intent.acceptance_criteria == ["a.py exists"]


@pytest.mark.parametrize("text", ["not json", "[]", '{"scope": "a.py"}', '{"scope": [], "acceptance_criteria": "x"}'])
def test_load_intent_rejects_invalid_files(tmp_path: Path, text: str) -> None:
    intent_file = tmp_path / "intent.json"
    intent_file.write_text(text, encoding="utf-8")
    with pytest.raises(ValueError):
        load_intent(str(intent_file))


def test_render_text_and_json_show_every_section(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path)
    report = _check(repo, ["src/pkg/core.py", "src/pkg/absent.py"], ["core.py is changed"])
    text = render_text(report)
    assert "Missing:\n  - src/pkg/absent.py" in text
    assert "tests/test_core.py (test imports listed module; from src/pkg/core.py)" in text
    assert text.endswith("1 proposal(s).")
    assert set(to_json(report)) == {"missing", "proposed", "warnings"}
    assert render_text(IntentScopeReport([], [], [])).count("none") == 3


@pytest.mark.parametrize(
    ("entry", "problem"), [("src/pkg/", "ends in a slash"), ("src/pkg", "is an existing directory")]
)
def test_directory_entry_is_a_violation(tmp_path: Path, entry: str, problem: str) -> None:
    repo = _make_repo(tmp_path)
    report = _check(repo, [entry], ["pkg is changed"])
    assert len(report.violations) == 1
    assert f"scope entry '{entry}' {problem}" in report.violations[0]
    assert render_text(report).startswith("Violations:\n  - scope entry")
    assert to_json(report)["violations"] == report.violations


def test_hub_file_entry_adds_a_warning_only(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path, {"tests/conftest.py": ""})
    report = _check(repo, ["tests/conftest.py"], ["conftest.py is changed"])
    assert report.violations == []
    assert report.warnings == [
        "tests/conftest.py: hub file that shares fixtures with every test below it; "
        "expect overlap with other flows at Stage 3 admission"
    ]
    assert not render_text(report).startswith("Violations:")
    assert set(to_json(report)) == {"missing", "proposed", "warnings"}


def test_loaded_payload_text_fields_are_checked(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path)
    sample = sample_reference("task id")
    intent_file = tmp_path / "intent.json"
    intent_file.write_text(
        json.dumps(
            {
                **default_assumptions_fields(),
                "goal": f"Close {sample}.",
                "scope": ["src/pkg/core.py"],
                "acceptance_criteria": ["core.py"],
            }
        ),
        encoding="utf-8",
    )
    report = check_intent_scope(load_intent(str(intent_file)), str(repo))
    assert len(report.violations) == 1
    assert "intent field 'goal' names a control-plane task id" in report.violations[0]
    assert find_references(render_text(report)) == []


def _lines_text(count: int) -> str:
    return "".join(f"X_{idx} = {idx}\n" for idx in range(count))


@pytest.mark.parametrize(
    ("scope_entry", "existing_files", "expected"),
    [
        (
            ".github/workflows/ci.yml",
            {
                ".github/workflows/ci.yml": "name: ci\n",
                ".github/workflows/README.md": "# workflows\n",
                "apps/sandbox-executor/tests/test_ci_bookkeeping_wiring.py": "assert True\n",
            },
            {
                ".github/workflows/README.md": "GitHub workflow index README",
                "apps/sandbox-executor/tests/test_ci_bookkeeping_wiring.py": "GitHub workflow wiring test",
            },
        ),
        (
            ".github/workflows/release.yaml (new)",
            {
                ".github/workflows/README.md": "# workflows\n",
                "apps/sandbox-executor/tests/test_ci_bookkeeping_wiring.py": "assert True\n",
            },
            {
                ".github/workflows/README.md": "GitHub workflow index README",
                "apps/sandbox-executor/tests/test_ci_bookkeeping_wiring.py": "GitHub workflow wiring test",
            },
        ),
    ],
)
def test_rule_companions_are_proposed_when_present(
    tmp_path: Path,
    scope_entry: str,
    existing_files: dict[str, str],
    expected: dict[str, str],
) -> None:
    repo = _make_repo(tmp_path, existing_files)
    report = _check(repo, [scope_entry], [scope_entry])
    assert _proposed(report) == expected


@pytest.mark.parametrize(
    "scope_entry",
    [
        "apps/sandbox-executor/src/sandbox_executor/flow/stage.py",
        "apps/sandbox-executor/src/sandbox_executor/flow/stage.py (new)",
        "apps/sandbox-executor/src/sandbox_executor/flow/review/check.py",
        "apps/sandbox-executor/src/sandbox_executor/flow/review/check.py (new)",
    ],
)
def test_flow_modules_no_longer_propose_the_derived_lazy_export_map(tmp_path: Path, scope_entry: str) -> None:
    repo = _make_repo(
        tmp_path,
        {
            "apps/sandbox-executor/src/sandbox_executor/flow/stage.py": "VALUE = 1\n",
            "apps/sandbox-executor/src/sandbox_executor/flow/review/check.py": "VALUE = 1\n",
            "apps/sandbox-executor/src/sandbox_executor/flow/lazy_exports.py": "EXPORTS = {}\n",
            "apps/sandbox-executor/src/sandbox_executor/flow/lazy_exports.json": "{}\n",
        },
    )
    assert _proposed(_check(repo, [scope_entry], [scope_entry])) == {}


def test_rule_companions_skip_absent_already_scoped_and_self(tmp_path: Path) -> None:
    workflow = ".github/workflows/ci.yml"
    readme = ".github/workflows/README.md"
    wiring_test = "apps/sandbox-executor/tests/test_ci_bookkeeping_wiring.py"
    absent_dir = tmp_path / "absent"
    absent_dir.mkdir()
    absent_repo = _make_repo(absent_dir, {workflow: "name: ci\n"})
    assert _proposed(_check(absent_repo, [workflow])) == {}

    present_dir = tmp_path / "present"
    present_dir.mkdir()
    present_repo = _make_repo(
        present_dir,
        {workflow: "name: ci\n", readme: "# workflows\n", wiring_test: "assert True\n"},
    )
    already_scoped = _check(present_repo, [workflow, readme, wiring_test])
    assert _proposed(already_scoped) == {}
    self_only = _check(present_repo, [readme])
    assert _proposed(self_only) == {}


def test_module_budget_headroom_warnings_respect_default_override_and_boundaries(tmp_path: Path) -> None:
    budget_config = json.dumps({"default_max_lines": 350, "overrides": {"src/pkg/big.py": 500}})
    repo = _make_repo(
        tmp_path,
        {
            "holon-config/hygiene/module_budgets.json": budget_config,
            "src/pkg/near_default.py": _lines_text(311),
            "src/pkg/ok_default.py": _lines_text(310),
            "src/pkg/big.py": _lines_text(461),
        },
    )
    near_report = _check(repo, ["src/pkg/near_default.py"], ["near_default.py is updated"])
    assert len(near_report.warnings) == 1
    assert "311/350" in near_report.warnings[0]
    assert "39 lines headroom" in near_report.warnings[0]
    assert "(new) sibling helper modules" in near_report.warnings[0]
    assert near_report.warnings[0] in render_text(near_report)
    assert to_json(near_report)["warnings"] == near_report.warnings

    assert _check(repo, ["src/pkg/ok_default.py"], ["ok_default.py is updated"]).warnings == []

    override_near = _check(repo, ["src/pkg/big.py"], ["big.py is updated"])
    assert len(override_near.warnings) == 1
    assert "461/500" in override_near.warnings[0]
    assert "39 lines headroom" in override_near.warnings[0]

    (repo / "src/pkg/big.py").write_text(_lines_text(460), encoding="utf-8")
    assert _check(repo, ["src/pkg/big.py"], ["big.py is updated"]).warnings == []
    assert _check(repo, ["src/pkg/brand_new.py (new)"], ["brand_new.py is created"]).warnings == []


def test_module_budget_headroom_warning_skipped_without_budget_file(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path, {"src/pkg/near_default.py": _lines_text(340)})
    assert _check(repo, ["src/pkg/near_default.py"], ["near_default.py is updated"]).warnings == []


@pytest.mark.parametrize(("line_total", "expects_warning"), [(900, True), (899, False)])
def test_test_file_headroom_warning_boundary(tmp_path: Path, line_total: int, expects_warning: bool) -> None:
    repo = _make_repo(tmp_path, {"tests/test_large.py": _lines_text(line_total)})
    report = _check(repo, ["tests/test_large.py"], ["test_large.py is updated"])
    if expects_warning:
        assert len(report.warnings) == 1
        assert "900 lines" in report.warnings[0]
        assert "1,000-line test cap" in report.warnings[0]
    else:
        assert report.warnings == []


def test_import_time_callers_detect_module_level_calls_and_subscripts_only(tmp_path: Path) -> None:
    repo = _make_repo(
        tmp_path,
        {
            "src/pkg/core.py": 'TABLE = {"a": 1}\n\ndef thing():\n    return 1\n',
            "src/pkg/direct_call.py": "from pkg.core import thing\n\nRESULT = thing()\n",
            "src/pkg/subscript_use.py": 'from pkg.core import TABLE\n\nENTRY = TABLE["a"]\n',
            "src/pkg/aliased_call.py": "import pkg.core as core_mod\n\nX = core_mod.thing()\n",
            "src/pkg/inside_def.py": "from pkg.core import thing\n\ndef run():\n    return thing()\n",
            "src/pkg/inside_class.py": "from pkg.core import thing\n\nclass Box:\n    value = thing()\n",
            "src/pkg/inside_lambda.py": "from pkg.core import thing\n\nFACTORY = lambda: thing()\n",
            "src/pkg/inside_type_checking.py": (
                "from typing import TYPE_CHECKING\n\n"
                "if TYPE_CHECKING:\n"
                "    from pkg.core import thing\n"
                "    X = thing()\n"
            ),
        },
    )
    report = _check(repo, ["src/pkg/core.py"], ["core.py is updated"])
    assert _proposed(report) == {
        "src/pkg/aliased_call.py": "module-level import-time caller of listed module",
        "src/pkg/direct_call.py": "module-level import-time caller of listed module",
        "src/pkg/subscript_use.py": "module-level import-time caller of listed module",
        "tests/test_core.py": "test imports listed module",
    }


def test_private_symbol_importers_flag_underscore_imports_and_ignore_public_or_dunder(tmp_path: Path) -> None:
    repo = _make_repo(
        tmp_path,
        {
            "src/pkg/core.py": (
                '__version__ = "1.0"\n\n'
                "def thing():\n    return 1\n\n"
                "def _secret():\n    return 2\n\n"
                "def _helper():\n    return 3\n"
            ),
            "src/pkg/abs_private.py": "from pkg.core import _secret\n",
            "src/pkg/rel_private.py": "from .core import _helper\n",
            "src/pkg/public_only.py": "from pkg.core import thing\n",
            "src/pkg/dunder_only.py": "from pkg.core import __version__\n",
        },
    )
    report = _check(repo, ["src/pkg/core.py"], ["core.py is updated"])
    assert _proposed(report) == {
        "src/pkg/abs_private.py": "imports private symbol from listed module",
        "src/pkg/rel_private.py": "imports private symbol from listed module",
        "tests/test_core.py": "test imports listed module",
    }


def test_proposals_are_ranked_by_evidence_tier_and_path(tmp_path: Path) -> None:
    repo = _make_repo(
        tmp_path,
        {
            ".github/workflows/ci.yml": "name: ci\n",
            ".github/workflows/README.md": "# workflows\n",
            "src/z_pkg/__init__.py": "from .core import thing\n",
            "src/z_pkg/core.py": "def thing():\n    return 1\n\ndef _helper():\n    return 2\n",
            "src/m_private.py": "from z_pkg.core import _helper\n",
            "src/n_caller.py": "from z_pkg.core import thing\n\nVAL = thing()\n",
            "src/c_imported_mod.py": "CONST = 1\n",
            "tests/test_listed.py": "from c_imported_mod import CONST\n",
            "a_core_test.py": "from z_pkg.core import thing\n",
            "b_partner.md": "# partner\n",
        },
    )
    _touch_together(repo, ["src/z_pkg/core.py", "b_partner.md"], times=3)
    report = _check(
        repo,
        [
            ".github/workflows/ci.yml",
            "src/z_pkg/core.py",
            "tests/test_listed.py",
        ],
        ["ci.yml, z_pkg.core, and test_listed.py are updated"],
    )
    assert [item.path for item in report.proposed] == [
        ".github/workflows/README.md",
        "src/z_pkg/__init__.py",
        "src/m_private.py",
        "src/n_caller.py",
        "b_partner.md",
        "src/c_imported_mod.py",
        "a_core_test.py",
    ]


def _make_fanout_repo(tmp_path: Path, name: str, test_count: int) -> Path:
    repo = tmp_path / name
    repo.mkdir()
    _git(repo, "init", "-b", "main", "-q")
    for rel, text in {
        "src/pkg/core.py": "def thing():\n    return 1\n",
        "src/pkg/__init__.py": "from .core import thing\n",
        "src/pkg/caller.py": "from pkg.core import thing\n\nVAL = thing()\n",
    }.items():
        (repo / rel).parent.mkdir(parents=True, exist_ok=True)
        (repo / rel).write_text(text, encoding="utf-8")
        _commit(repo, f"add {rel}")
    for idx in range(test_count):
        target = repo / f"tests/test_{idx:02d}.py"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("from pkg.core import thing\n", encoding="utf-8")
    _commit(repo, "add fanout tests")
    return repo


def test_low_signal_importing_test_proposals_are_capped_with_warning(tmp_path: Path) -> None:
    capped_repo = _make_fanout_repo(tmp_path, "capped", 13)
    report = _check(capped_repo, ["src/pkg/core.py"], ["core.py is updated"])
    assert [item.path for item in report.proposed] == [
        "src/pkg/__init__.py",
        "src/pkg/caller.py",
        *(f"tests/test_{idx:02d}.py" for idx in range(10)),
    ]
    assert report.warnings == [
        "truncated 3 additional 'test imports listed module' proposal(s) beyond cap of 10 (showing 10 of 13)"
    ]
    assert set(to_json(report)) == {"missing", "proposed", "warnings"}
    rendered = render_text(report)
    assert report.warnings[0] in rendered
    assert rendered.endswith("12 proposal(s).")

    boundary_repo = _make_fanout_repo(tmp_path, "boundary", 10)
    boundary = _check(boundary_repo, ["src/pkg/core.py"], ["core.py is updated"])
    assert [item.path for item in boundary.proposed] == [
        "src/pkg/__init__.py",
        "src/pkg/caller.py",
        *(f"tests/test_{idx:02d}.py" for idx in range(10)),
    ]
    assert boundary.warnings == []


@pytest.mark.parametrize(
    ("scope_entry", "extra_files"),
    [
        (".github/workflows/ci.yml", {".github/workflows/ci.yml": "name: ci\n"}),
        (".github/workflows/release.yaml (new)", {}),
        (".github/actions/setup/action.yml", {".github/actions/setup/action.yml": "name: setup\n"}),
        ("Makefile", {"Makefile": "all:\n\t@true\n"}),
        ("Makefile.ci", {"Makefile.ci": "ci:\n\t@true\n"}),
        ("Dockerfile", {"Dockerfile": "FROM scratch\n"}),
        ("Dockerfile.dev", {"Dockerfile.dev": "FROM scratch\n"}),
        ("scripts/deploy.sh", {"scripts/deploy.sh": "#!/usr/bin/env bash\n"}),
        ("scripts/helper.py", {"scripts/helper.py": "VALUE = 1\n"}),
        ("scripts/sub/tool.py", {"scripts/sub/tool.py": "VALUE = 1\n"}),
    ],
)
def test_comment_guard_companions_are_proposed_for_triggering_scopes(
    tmp_path: Path,
    scope_entry: str,
    extra_files: dict[str, str],
) -> None:
    repo = _make_repo(
        tmp_path,
        {
            "tests/test_repo_self_doc.py": "assert True\n",
            "tests/test_scripts_self_doc.py": "assert True\n",
            "tests/test_comment_guard.py": "assert True\n",
            "tests/self_doc_scanner.py": "VALUE = 1\n",
            **extra_files,
        },
    )
    report = _check(repo, [scope_entry], [scope_entry])
    assert _proposed(report) == {
        "tests/test_comment_guard.py": "repository self-doc comment guard test",
        "tests/test_repo_self_doc.py": "repository self-doc comment guard test",
        "tests/test_scripts_self_doc.py": "repository self-doc comment guard test",
    }
    assert "tests/self_doc_scanner.py" not in _proposed(report)


@pytest.mark.parametrize("scope_entry", ["src/pkg/util.py", "README.md"])
def test_non_triggering_scopes_do_not_propose_comment_guard_tests(tmp_path: Path, scope_entry: str) -> None:
    repo = _make_repo(
        tmp_path,
        {
            "tests/test_repo_self_doc.py": "assert True\n",
            "tests/test_scripts_self_doc.py": "assert True\n",
        },
    )
    assert _proposed(_check(repo, [scope_entry], [scope_entry])) == {}


def test_comment_guard_proposals_skip_already_scoped_self_and_absent_guards(tmp_path: Path) -> None:
    workflow = ".github/workflows/ci.yml"
    guard = "tests/test_repo_self_doc.py"

    present_dir = tmp_path / "present"
    present_dir.mkdir()
    present_repo = _make_repo(present_dir, {workflow: "name: ci\n", guard: "assert True\n"})
    assert _proposed(_check(present_repo, [workflow, guard], [workflow, guard])) == {}
    assert _proposed(_check(present_repo, [guard], [guard])) == {}

    absent_dir = tmp_path / "absent"
    absent_dir.mkdir()
    absent_repo = _make_repo(absent_dir, {workflow: "name: ci\n"})
    assert _proposed(_check(absent_repo, [workflow], [workflow])) == {}
