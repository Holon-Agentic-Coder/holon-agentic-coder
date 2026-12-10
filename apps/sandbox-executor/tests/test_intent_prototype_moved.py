from __future__ import annotations

import difflib
import json
import os
import subprocess
from pathlib import Path

import pytest
from sandbox_executor import cli
from sandbox_executor.intent_assumption_rules import default_assumptions_fields
from sandbox_executor.intent_prototype_imports import module_index
from sandbox_executor.intent_prototype_moved import moved_name_references
from sandbox_executor.intent_prototype_patch import build_prototype_tree
from sandbox_executor.intent_prototype_reach import PrototypeReach, prototype_reach
from sandbox_executor.intent_scope_check import DraftIntent, ScopeEntry

_UNCHANGED = "def unchanged():\n    return 0\n"
_MOVED = (
    "LIMIT = 3\n\n\n"
    "class Probe:\n    def run(self):\n        return LIMIT\n\n\n"
    "def build_probe_docker_cmd():\n    return ['docker']\n"
)
_FILES = {
    "preflight.py": f"{_MOVED}\n\n{_UNCHANGED}",
    "test_url_authority.py": "import preflight\n\n\ndef test_cmd():\n    assert preflight.build_probe_docker_cmd()\n",
    "other.py": "def build_probe_docker_cmd():\n    return []\n",
    "other_user.py": "from other import build_probe_docker_cmd\n\nbuild_probe_docker_cmd()\n",
    "unchanged_user.py": "import preflight\n\npreflight.unchanged()\n",
}
_SPLIT_SCOPE = ["preflight.py", "preflight_docker.py"]
_FULL_PATH_ASSUMPTION = "test_url_authority.py only calls the builder, so the split does not affect it."
_STRICT_LINE = (
    "Refused (prototype moved-names): test_url_authority.py is out of scope, but it references names the change "
    "removes from their module with no re-export: build_probe_docker_cmd from preflight.py "
    "(at test_url_authority.py:5). Scope test_url_authority.py in; an assumption cannot waive a reference to a name "
    "its module no longer defines."
)
_WAIVER_WARNING = (
    "Waived (prototype moved-names): test_url_authority.py:5 references build_probe_docker_cmd through preflight.py, "
    "which the change moves and keeps there only as a re-export; an assumption names test_url_authority.py, so check "
    "that the reference still reaches the moved definition."
)
_REFERENCE_FORMS = [
    ("from preflight import build_probe_docker_cmd as build\n\nbuild()\n", "build_probe_docker_cmd", 1),
    ("import preflight\n\nrunner = preflight.build_probe_docker_cmd\n", "build_probe_docker_cmd", 3),
    ("import preflight as pf\n\npf.build_probe_docker_cmd()\n", "build_probe_docker_cmd", 3),
    ("import preflight\n\nsetattr(preflight, 'build_probe_docker_cmd', None)\n", "build_probe_docker_cmd", 3),
    ("import preflight\n\ngetattr(preflight, 'build_probe_docker_cmd')\n", "build_probe_docker_cmd", 3),
    (
        "from unittest import mock\n\nimport preflight\n\n"
        "with mock.patch.object(preflight, 'build_probe_docker_cmd'):\n    pass\n",
        "build_probe_docker_cmd",
        5,
    ),
    (
        "from unittest import mock\n\nwith mock.patch('preflight.build_probe_docker_cmd'):\n    pass\n",
        "build_probe_docker_cmd",
        3,
    ),
    (
        "def test_cmd(monkeypatch):\n    monkeypatch.setattr('preflight.build_probe_docker_cmd', None)\n",
        "build_probe_docker_cmd",
        2,
    ),
    ("from preflight import LIMIT\n", "LIMIT", 1),
    ("import preflight\n\npreflight.Probe()\n", "Probe", 3),
]


def _git(repo: Path, *args: str) -> str:
    env = {**os.environ, "GIT_OPTIONAL_LOCKS": "0"}
    return subprocess.run(["git", *args], cwd=repo, env=env, check=True, capture_output=True, text=True).stdout


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    path = tmp_path / "repo"
    path.mkdir()
    _git(path, "init", "-b", "main", "-q")
    for rel, text in _FILES.items():
        (path / rel).write_text(text, encoding="utf-8")
    _git(path, "add", ".")
    _git(path, "commit", "-q", "-m", "base")
    return path


def _commit_reference(repo: Path, source: str) -> None:
    (repo / "ref_user.py").write_text(source, encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "reference")


def _diff(repo: Path, edits: dict[str, str]) -> str:
    sections = []
    for rel, after in edits.items():
        exists = (repo / rel).exists()
        before = (repo / rel).read_text(encoding="utf-8") if exists else ""
        body = difflib.unified_diff(
            before.splitlines(keepends=True),
            after.splitlines(keepends=True),
            f"a/{rel}" if exists else "/dev/null",
            f"b/{rel}",
        )
        new_file_mode = "" if exists else "new file mode 100644\n"
        sections.append(f"diff --git a/{rel} b/{rel}\n{new_file_mode}{''.join(body)}")
    return "".join(sections)


def _split(re_export: bool) -> dict[str, str]:
    head = "from preflight_docker import LIMIT, Probe, build_probe_docker_cmd\n\n\n" if re_export else ""
    return {"preflight.py": head + _UNCHANGED, "preflight_docker.py": _MOVED}


def _references(repo: Path, edits: dict[str, str]) -> list[tuple[str, int, str, bool]]:
    tree = build_prototype_tree(str(repo), "HEAD", _diff(repo, edits))
    index = module_index(str(repo), tree.base_sha, tree.files)
    return [
        (reference.finding.path, reference.finding.line, reference.finding.name, reference.re_exported)
        for reference in moved_name_references(str(repo), tree, index)
    ]


@pytest.mark.parametrize("re_export", [False, True])
def test_split_reports_the_out_of_module_reference_through_the_old_module(repo: Path, re_export: bool) -> None:
    assert _references(repo, _split(re_export)) == [("test_url_authority.py", 5, "build_probe_docker_cmd", re_export)]


@pytest.mark.parametrize(("source", "name", "line"), _REFERENCE_FORMS)
def test_each_reference_form_resolves_to_the_old_module(repo: Path, source: str, name: str, line: int) -> None:
    _commit_reference(repo, source)
    assert ("ref_user.py", line, name, False) in _references(repo, _split(False))


def test_name_moved_into_a_guarded_block_is_not_moved(repo: Path) -> None:
    guarded = "try:\n    from fast import build_probe_docker_cmd\nexcept ImportError:\n    pass\n"
    edits = {"preflight.py": _FILES["preflight.py"].replace("def build_probe_docker_cmd", "def _old")}
    assert _references(repo, edits) == [("test_url_authority.py", 5, "build_probe_docker_cmd", False)]
    edits = {"preflight.py": guarded + _FILES["preflight.py"].replace("def build_probe_docker_cmd", "def _old")}
    assert _references(repo, edits) == [("test_url_authority.py", 5, "build_probe_docker_cmd", True)]
    in_if = "if True:\n    def build_probe_docker_cmd():\n        return []\n"
    assert (
        _references(
            repo, {"preflight.py": in_if + _FILES["preflight.py"].replace("def build_probe_docker_cmd", "def _old")}
        )
        == []
    )


def test_reference_already_rewritten_in_the_prototype_is_not_reported(repo: Path) -> None:
    rewritten = (
        _FILES["test_url_authority.py"]
        .replace("preflight.build", "preflight_docker.build")
        .replace("import preflight", "import preflight_docker")
    )
    assert _references(repo, {**_split(False), "test_url_authority.py": rewritten}) == []


def _intent(scope: list[str], statements: tuple[str, ...] = ()) -> DraftIntent:
    payload = {"assumptions": [{"id": f"A{n}", "statement": text} for n, text in enumerate(statements, 1)]}
    return DraftIntent([ScopeEntry.parse(path) for path in scope], [], payload)


def _reach(repo: Path, re_export: bool, scope: list[str], statements: tuple[str, ...] = ()) -> PrototypeReach:
    return prototype_reach(str(repo), "HEAD", _diff(repo, _split(re_export)), _intent(scope, statements))


def _moved_lines(lines: list[str]) -> list[str]:
    return [line for line in lines if line.startswith("Refused (prototype moved-names)")]


@pytest.mark.parametrize(("source", "name", "line"), _REFERENCE_FORMS)
def test_each_reference_form_in_an_out_of_scope_file_is_refused(repo: Path, source: str, name: str, line: int) -> None:
    _commit_reference(repo, source)
    refused = [
        refusal
        for refusal in _moved_lines(_reach(repo, False, _SPLIT_SCOPE).refusals)
        if refusal.startswith("Refused (prototype moved-names): ref_user.py is out of scope")
    ]
    assert len(refused) == 1
    assert f": {name} from preflight.py (at ref_user.py:{line})." in refused[0]


@pytest.mark.parametrize("statements", [(), (_FULL_PATH_ASSUMPTION,)])
def test_split_removing_the_name_is_refused_even_with_a_full_path_assumption(
    repo: Path, statements: tuple[str, ...]
) -> None:
    reach = _reach(repo, False, _SPLIT_SCOPE, statements)
    assert _moved_lines(reach.refusals) == [_STRICT_LINE]
    assert reach.warnings == []


def test_split_re_exporting_the_name_is_refused_without_an_assumption(repo: Path) -> None:
    [line] = _moved_lines(_reach(repo, True, _SPLIT_SCOPE).refusals)
    assert line.startswith("Refused (prototype moved-names): test_url_authority.py is out of scope, but ")
    assert ": build_probe_docker_cmd (at test_url_authority.py:5)." in line


def test_split_re_exporting_the_name_is_waived_with_a_warning_by_a_full_path_assumption(repo: Path) -> None:
    reach = _reach(repo, True, _SPLIT_SCOPE, (_FULL_PATH_ASSUMPTION,))
    assert _moved_lines(reach.refusals) == []
    assert reach.warnings == [_WAIVER_WARNING]


def test_assumption_naming_only_the_old_module_and_the_symbol_waives_nothing(repo: Path) -> None:
    statement = "`preflight.py` build_probe_docker_cmd keeps its contract."
    reach = _reach(repo, True, _SPLIT_SCOPE, (statement,))
    assert len(_moved_lines(reach.refusals)) == 1
    assert reach.warnings == []


@pytest.mark.parametrize("re_export", [False, True])
def test_same_named_symbols_scoped_files_and_unchanged_names_produce_no_moved_names_line(
    repo: Path, re_export: bool
) -> None:
    assert _moved_lines(_reach(repo, re_export, [*_SPLIT_SCOPE, "test_url_authority.py"]).refusals) == []
    lines = "\n".join(_reach(repo, re_export, _SPLIT_SCOPE).refusals)
    for path in ("other.py", "other_user.py", "unchanged_user.py"):
        assert f"): {path} is out of scope" not in lines


def _cli(repo: Path, tmp_path: Path, re_export: bool) -> int:
    payload = {
        **default_assumptions_fields(),
        "goal": "",
        "scope": _SPLIT_SCOPE,
        "acceptance_criteria": ["preflight.py and preflight_docker.py split the builder"],
        "assumptions": [{"id": "A1", "statement": _FULL_PATH_ASSUMPTION}],
    }
    intent_path = tmp_path / "intent.json"
    intent_path.write_text(json.dumps(payload), encoding="utf-8")
    prototype = tmp_path / "prototype.diff"
    prototype.write_text(_diff(repo, _split(re_export)), encoding="utf-8")
    argv = ["intent-check", str(intent_path), "--target-worktree", str(repo), "--prototype", str(prototype)]
    with pytest.raises(SystemExit) as exc_info:
        cli.main(argv)
    return int(exc_info.value.code or 0)


def test_intent_check_prints_a_waived_reference_under_warnings_without_violations(
    repo: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert _cli(repo, tmp_path, True) != 2
    out = capsys.readouterr().out
    assert "Warnings:" in out
    assert f"  - {_WAIVER_WARNING}" in out
    assert "Violations" not in out


def test_intent_check_exits_2_for_a_removed_name_despite_the_assumption(
    repo: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert _cli(repo, tmp_path, False) == 2
    assert f"  - {_STRICT_LINE}" in capsys.readouterr().out
