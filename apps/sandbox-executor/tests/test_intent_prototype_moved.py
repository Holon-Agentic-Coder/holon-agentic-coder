from __future__ import annotations

import difflib
import json
import os
import subprocess
from pathlib import Path

import pytest
from sandbox_executor import cli
from sandbox_executor.intent_assumption_rules import default_assumptions_fields
from sandbox_executor.intent_prototype_reach import PrototypeReach, prototype_reach
from sandbox_executor.intent_scope_check import DraftIntent, ScopeEntry

_PREFLIGHT = (
    "LIMIT = 5\n"
    "\n"
    "\n"
    "def build_probe_docker_cmd(image):\n"
    "    return ['docker', 'run', image, 'limit=' + str(LIMIT)]\n"
    "\n"
    "\n"
    "class Probe:\n"
    "    def run(self):\n"
    "        return LIMIT\n"
)
_TUPLE_MODULE = "PROBE_IMAGE, *PROBE_TAGS = ('probe:1', 'v2')\n\nLABEL = 'probe'\n"
_FILES = {
    "preflight.py": _PREFLIGHT,
    "probe_bindings.py": _TUPLE_MODULE,
    "other.py": "def build_probe_docker_cmd(image):\n    return ['podman', 'run', image]\n",
    "other_user.py": "from other import build_probe_docker_cmd\n\nbuild_probe_docker_cmd('img')\n",
}
_MOVED_ALL = {"preflight.py": "PROBE_TAG = 'v2'\n"}
_MOVED_LIMIT_ONLY = {"preflight.py": _PREFLIGHT.replace("LIMIT = 5\n\n\n", "")}
_REEXPORT_ALL = {"preflight.py": "from probe_v2 import LIMIT, Probe, build_probe_docker_cmd\n"}
_REFERENCE_FILE = "test_url_authority.py"
_NAMES_FULL_PATH = ("test_url_authority.py only re-runs the probe command.",)


_MOVED_TUPLE = {"probe_bindings.py": "LABEL = 'probe'\n"}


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


def _diff(repo: Path, edits: dict[str, str]) -> str:
    sections = []
    for rel, after in edits.items():
        before = (repo / rel).read_text(encoding="utf-8")
        body = difflib.unified_diff(
            before.splitlines(keepends=True), after.splitlines(keepends=True), f"a/{rel}", f"b/{rel}"
        )
        sections.append(f"diff --git a/{rel} b/{rel}\n{''.join(body)}")
    return "".join(sections)


def _intent(scope: list[str], statements: tuple[str, ...] = ()) -> DraftIntent:
    payload = {"assumptions": [{"id": f"A{n}", "statement": text} for n, text in enumerate(statements, 1)]}
    return DraftIntent([ScopeEntry.parse(path) for path in scope], [], payload)


def _reach(repo: Path, edits: dict[str, str], scope: list[str], statements: tuple[str, ...] = ()) -> PrototypeReach:
    return prototype_reach(str(repo), "HEAD", _diff(repo, edits), _intent(scope, statements))


def _author_reference(repo: Path, content: str) -> None:
    (repo / _REFERENCE_FILE).write_text(content, encoding="utf-8")
    _git(repo, "add", _REFERENCE_FILE)
    _git(repo, "commit", "-q", "-m", "out-of-scope reference")


def _moved_refusals(reach: PrototypeReach) -> list[str]:
    return [line for line in reach.refusals if line.startswith("Refused (prototype moved-names)")]


REFERENCE_FORMS = [
    ("from preflight import build_probe_docker_cmd as probe_cmd\n\nVALUE = probe_cmd('img')\n", 1),
    ("import preflight\n\nVALUE = preflight.build_probe_docker_cmd\n", 3),
    ("import preflight\n\nVALUE = setattr(preflight, 'build_probe_docker_cmd', None)\n", 3),
    ("import preflight\n\nVALUE = getattr(preflight, 'build_probe_docker_cmd')\n", 3),
    ("import preflight\n\nVALUE = mock.patch.object(preflight, 'build_probe_docker_cmd')\n", 3),
    ("VALUE = mock.patch('preflight.build_probe_docker_cmd')\n", 1),
    ("def test_probe(monkeypatch):\n    monkeypatch.setattr('preflight.build_probe_docker_cmd', None)\n", 2),
]


@pytest.mark.parametrize(("content", "line"), REFERENCE_FORMS)
def test_each_reference_form_to_a_removed_name_is_refused(repo: Path, content: str, line: int) -> None:
    _author_reference(repo, content)
    [moved] = _moved_refusals(_reach(repo, _MOVED_ALL, ["preflight.py"]))
    assert moved.startswith("Refused (prototype moved-names): test_url_authority.py is out of scope")
    assert "build_probe_docker_cmd from preflight.py (at test_url_authority.py:" in moved
    assert f"(at test_url_authority.py:{line})." in moved
    assert "an assumption cannot waive a reference to a name its module no longer defines." in moved


@pytest.mark.parametrize(
    ("content", "edits", "name"),
    [
        ("from preflight import LIMIT\n\nVALUE = LIMIT\n", _MOVED_LIMIT_ONLY, "LIMIT"),
        ("import preflight\n\nVALUE = preflight.Probe()\n", _MOVED_ALL, "Probe"),
    ],
)
def test_a_moved_constant_and_a_moved_class_are_refused(
    repo: Path, content: str, edits: dict[str, str], name: str
) -> None:
    _author_reference(repo, content)
    [moved] = _moved_refusals(_reach(repo, edits, ["preflight.py"]))
    assert f": {name} from preflight.py (at" in moved


def test_a_tuple_and_starred_bound_constant_are_refused_when_the_binding_is_removed(repo: Path) -> None:
    _author_reference(repo, "from probe_bindings import PROBE_IMAGE, PROBE_TAGS\n\nVALUE = PROBE_TAGS\n")
    moved = _moved_refusals(_reach(repo, _MOVED_TUPLE, ["probe_bindings.py"]))
    assert moved and all(line.startswith("Refused (prototype moved-names)") for line in moved)
    for name in ("PROBE_IMAGE", "PROBE_TAGS"):
        assert any(f"{name} from probe_bindings.py (at test_url_authority.py:1)." in line for line in moved)


def test_a_reference_to_a_removed_name_is_refused_even_against_a_full_path_assumption(repo: Path) -> None:
    _author_reference(repo, "import preflight\n\nVALUE = preflight.build_probe_docker_cmd\n")
    [moved] = _moved_refusals(_reach(repo, _MOVED_ALL, ["preflight.py"], _NAMES_FULL_PATH))
    assert "an assumption cannot waive" in moved


def test_a_reexported_reference_is_refused_without_an_assumption(repo: Path) -> None:
    _author_reference(repo, "import preflight\n\nVALUE = preflight.build_probe_docker_cmd\n")
    [moved] = _moved_refusals(_reach(repo, _REEXPORT_ALL, ["preflight.py"]))
    assert moved.startswith("Refused (prototype moved-names): test_url_authority.py is out of scope")
    assert "build_probe_docker_cmd (at test_url_authority.py:3)." in moved


def test_a_full_path_assumption_waives_a_reexported_reference_with_a_warning(repo: Path) -> None:
    _author_reference(repo, "import preflight\n\nVALUE = preflight.build_probe_docker_cmd\n")
    reach = _reach(repo, _REEXPORT_ALL, ["preflight.py"], _NAMES_FULL_PATH)
    assert _moved_refusals(reach) == []
    assert reach.warnings == (
        "Waived (prototype moved-names): test_url_authority.py:3 references build_probe_docker_cmd through "
        "preflight.py, which the change moves and keeps there only as a re-export; an assumption names "
        "test_url_authority.py, so check that the reference still reaches the moved definition.",
    )


def test_an_assumption_naming_only_the_old_module_and_the_symbol_waives_nothing(repo: Path) -> None:
    _author_reference(repo, "import preflight\n\nVALUE = preflight.build_probe_docker_cmd\n")
    reach = _reach(
        repo, _REEXPORT_ALL, ["preflight.py"], ("build_probe_docker_cmd in preflight.py keeps its contract.",)
    )
    assert _moved_refusals(reach)
    assert reach.warnings == ()


def test_the_observed_module_split_shape_is_refused_when_the_name_is_removed(repo: Path) -> None:
    _author_reference(repo, "import preflight\n\nVALUE = preflight.build_probe_docker_cmd()\n")
    without_assumption = _moved_refusals(_reach(repo, _MOVED_ALL, ["preflight.py"]))
    with_assumption = _moved_refusals(_reach(repo, _MOVED_ALL, ["preflight.py"], _NAMES_FULL_PATH))
    assert without_assumption == with_assumption
    assert "build_probe_docker_cmd from preflight.py (at test_url_authority.py:3)." in without_assumption[0]


def test_the_observed_module_split_shape_is_waived_with_a_warning_when_reexported(repo: Path) -> None:
    _author_reference(repo, "import preflight\n\nVALUE = preflight.build_probe_docker_cmd()\n")
    assert _moved_refusals(_reach(repo, _REEXPORT_ALL, ["preflight.py"]))
    reach = _reach(repo, _REEXPORT_ALL, ["preflight.py"], _NAMES_FULL_PATH)
    assert _moved_refusals(reach) == []
    assert any(line.startswith("Waived (prototype moved-names): test_url_authority.py:3") for line in reach.warnings)


def test_a_same_named_symbol_in_another_module_is_not_reported(repo: Path) -> None:
    _author_reference(repo, "from other import build_probe_docker_cmd as probe_cmd\n\nVALUE = probe_cmd('img')\n")
    reach = _reach(repo, _MOVED_ALL, ["preflight.py"])
    assert not any("moved-names" in line for line in reach.refusals)
    assert reach.warnings == ()


def test_a_reference_in_a_scoped_file_is_not_reported(repo: Path) -> None:
    _author_reference(repo, "import preflight\n\nVALUE = preflight.build_probe_docker_cmd()\n")
    reach = _reach(repo, _MOVED_ALL, ["preflight.py", _REFERENCE_FILE])
    assert reach.refusals == ()
    assert reach.warnings == ()


def test_an_unchanged_name_produces_no_moved_names_line(repo: Path) -> None:
    _author_reference(repo, "import preflight\n\nVALUE = preflight.build_probe_docker_cmd()\n")
    reach = _reach(repo, {"preflight.py": _PREFLIGHT + "\n\nEXTRA = 1\n"}, ["preflight.py"])
    assert reach.refusals == ()
    assert reach.warnings == ()


def _intent_file(tmp_path: Path, scope: list[str], statement: str) -> str:
    intent_dir = tmp_path / "intents"
    intent_dir.mkdir(exist_ok=True)
    path = intent_dir / "intent.json"
    payload = {
        **default_assumptions_fields(),
        "assumptions": [{"id": "A1", "statement": statement, "impact": "medium"}],
        "goal": "",
        "scope": scope,
        "acceptance_criteria": ["preflight.py"],
    }
    path.write_text(json.dumps(payload), encoding="utf-8")
    return str(path)


def test_intent_check_prints_a_waived_moved_reference_under_warnings(
    repo: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    after = "from probe_v2 import LIMIT\n\n\n" + _MOVED_LIMIT_ONLY["preflight.py"]
    _author_reference(repo, "from preflight import LIMIT\n\nVALUE = LIMIT\n")
    prototype = tmp_path / "prototype.diff"
    prototype.write_text(_diff(repo, {"preflight.py": after}), encoding="utf-8")
    intent_file = _intent_file(tmp_path, ["preflight.py"], "test_url_authority.py only reads the probe limit.")
    argv = ["intent-check", intent_file, "--target-worktree", str(repo), "--prototype", str(prototype)]
    with pytest.raises(SystemExit) as exc_info:
        cli.main(argv)
    exit_code = int(exc_info.value.code or 0)
    out = capsys.readouterr().out
    assert exit_code != 2
    assert "Violations" not in out
    assert "Warnings:" in out
    assert (
        "  - Waived (prototype moved-names): test_url_authority.py:1 references LIMIT through preflight.py, "
        "which the change moves and keeps there only as a re-export; an assumption names test_url_authority.py, "
        "so check that the reference still reaches the moved definition." in out
    )
