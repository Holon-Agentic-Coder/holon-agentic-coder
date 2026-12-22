from __future__ import annotations

import difflib
import io
import json
import os
import subprocess
from pathlib import Path

import pytest
from sandbox_executor import cli
from sandbox_executor.intent_assumption_rules import default_assumptions_fields
from sandbox_executor.intent_prototype_reach import prototype_reach
from sandbox_executor.intent_scope_check import DraftIntent, ScopeEntry

_HELPER = (
    "def shared(value):\n    return value + 1\n\n\n"
    "def _private():\n    return 0\n\n\n"
    "def outer():\n    return shared(1)\n\n\n"
    "class Counter:\n    def step(self):\n        return 1\n"
)
_FILES = {
    "helper.py": _HELPER,
    "user.py": "import helper\nhelper.shared(2)\n",
    "outer_user.py": "from helper import outer\n\nouter()\n",
    "other.py": "def shared(value):\n    return value\n\n\nshared(3)\n",
    "writer.py": "VALUE = 1\n",
    "counter_user.py": "from helper import Counter\n\nCounter().step()\n",
}
_CALLER_LINE = (
    "Refused (prototype callers): user.py is out of scope, but it calls helpers whose behaviour the change alters: "
    "shared (at user.py:2). Scope it in, or name user.py in an intent assumption with the reason it is unaffected."
)
_WRITER_SCOPED = DraftIntent([ScopeEntry.parse("writer.py")], [], {"assumptions": []})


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


def _shared_changed() -> dict[str, str]:
    return {"helper.py": _HELPER.replace("value + 1", "value + 2")}


def _refusals(repo: Path, edits: dict[str, str], scope: list[str], statements: tuple[str, ...] = ()) -> list[str]:
    payload = {"assumptions": [{"id": f"A{n}", "statement": text} for n, text in enumerate(statements, 1)]}
    intent = DraftIntent([ScopeEntry.parse(path) for path in scope], [], payload)
    return list(prototype_reach(str(repo), "HEAD", _diff(repo, edits), intent).refusals)


def _for_module(refusals: list[str], path: str) -> list[str]:
    return [line for line in refusals if f"): {path} is out of scope" in line]


def test_changed_helper_with_an_out_of_scope_caller_is_refused(repo: Path) -> None:
    refusals = _refusals(repo, _shared_changed(), ["helper.py"])
    assert _CALLER_LINE in refusals
    assert not _for_module(refusals, "other.py")


def test_same_named_function_in_a_module_that_does_not_import_the_changed_module_is_ignored(repo: Path) -> None:
    refusals = _refusals(repo, _shared_changed(), ["helper.py", "user.py", "outer_user.py"])
    assert refusals == []


def test_transitive_same_file_caller_is_reported_with_the_changed_helper(repo: Path) -> None:
    [line] = _for_module(_refusals(repo, _shared_changed(), ["helper.py"]), "outer_user.py")
    assert line.startswith("Refused (prototype callers): outer_user.py is out of scope")
    assert ": outer (at outer_user.py:1)." in line


def test_changed_method_reaches_files_that_import_its_class_and_call_it(repo: Path) -> None:
    refusals = _refusals(repo, {"helper.py": _HELPER.replace("return 1", "return 2")}, ["helper.py"])
    assert [line.split(" is out of scope")[0] for line in refusals] == ["Refused (prototype callers): counter_user.py"]
    assert ": Counter.step (at counter_user.py:3)." in refusals[0]


def test_annotation_only_change_does_not_reach_callers(repo: Path) -> None:
    typed = _HELPER.replace("def shared(value):", "def shared(value: int) -> int:")
    typed = "from typing import cast\n\n\n" + typed.replace("return shared(1)", "return cast(int, shared(1))")
    assert _refusals(repo, {"helper.py": typed}, ["helper.py"]) == []


@pytest.mark.parametrize(
    "statement",
    [
        "user.py and outer_user.py only pass integers, so the new increment does not affect them.",
        "`helper.py` shared keeps its contract for every caller.",
    ],
)
def test_assumption_naming_the_caller_or_the_changed_path_and_helper_clears_the_refusal(
    repo: Path, statement: str
) -> None:
    refusals = _refusals(repo, _shared_changed(), ["helper.py"], (statement, "outer_user.py is unaffected."))
    assert refusals == []


def test_assumption_naming_only_the_helper_does_not_clear_the_refusal(repo: Path) -> None:
    refusals = _refusals(repo, _shared_changed(), ["helper.py"], ("shared keeps its contract.", "my_user.py is fine."))
    assert _CALLER_LINE in refusals


def test_scoping_the_caller_in_clears_the_refusal(repo: Path) -> None:
    refusals = _refusals(repo, _shared_changed(), ["helper.py", "user.py", "outer_user.py"])
    assert refusals == []


@pytest.mark.parametrize(
    ("added", "check", "name"),
    [
        ("import helper\n\nVALUE = helper._private()\n", "private-names", "helper._private"),
        ("from helper import _private\n\nVALUE = _private()\n", "private-names", "_private"),
        ("import helper\n\nVALUE = vars(helper)['shared']\n", "type-checker-dodges", "vars(helper)['shared']"),
        ("import helper\n\nVALUE = getattr(helper, 'shared')\n", "type-checker-dodges", "getattr(helper, 'shared')"),
        (
            "import helper\n\nVALUE = helper.shared()  # type: ignore[call-arg]\n",
            "type-checker-dodges",
            "helper.shared()",
        ),
    ],
)
def test_reach_on_added_lines_of_an_out_of_scope_module_is_refused(
    repo: Path, added: str, check: str, name: str
) -> None:
    [line] = _refusals(repo, {"writer.py": added}, ["writer.py"])
    assert line.startswith(f"Refused (prototype {check}): helper.py is out of scope, but ")
    assert name in line
    assert f"(at writer.py:{1 if added.startswith('from') else 3})." in line


def test_unchanged_lines_produce_no_reach_findings(repo: Path) -> None:
    (repo / "writer.py").write_text("import helper\n\nVALUE = helper._private()\n", encoding="utf-8")
    _git(repo, "commit", "-qam", "private use already at base")
    assert (
        _refusals(repo, {"writer.py": "import helper\n\nVALUE = helper._private()\nOTHER = 2\n"}, ["writer.py"]) == []
    )


def test_hunk_that_does_not_apply_at_base_is_refused_naming_the_file_and_line(repo: Path) -> None:
    stale = _diff(repo, {"writer.py": "VALUE = 2\n"}).replace("-VALUE = 1", "-VALUE = 9")
    refusals = list(prototype_reach(str(repo), "HEAD", stale, _WRITER_SCOPED).refusals)
    assert refusals == [
        "Refused (prototype patch): writer.py cannot be read at --base: the hunk does not apply at --base "
        "(at writer.py:1). Fix the prototype diff so it applies at --base."
    ]


@pytest.mark.parametrize("trailer", ["\n", "-- \n2.43.0\n\n"])
def test_text_after_the_last_hunk_is_not_read_as_context(repo: Path, trailer: str) -> None:
    diff = _diff(repo, {"writer.py": "VALUE = 2\n"}) + trailer
    assert prototype_reach(str(repo), "HEAD", diff, _WRITER_SCOPED).refusals == ()


def test_stdlib_import_does_not_bind_a_same_named_repo_module(repo: Path) -> None:
    (repo / "pkg").mkdir()
    (repo / "pkg" / "__init__.py").write_text("", encoding="utf-8")
    (repo / "pkg" / "logging.py").write_text("def _hidden():\n    return 0\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "repo logging module")
    added = "import logging\n\nVALUE = getattr(logging, '_hidden')\nOTHER = logging._lock\n"
    assert _refusals(repo, {"writer.py": added}, ["writer.py"]) == []


def test_src_layout_namespace_package_resolves_and_does_not_bind_the_bare_name(repo: Path) -> None:
    package = repo / "app" / "src" / "nspkg"
    package.mkdir(parents=True)
    (package / "git.py").write_text("def _hidden():\n    return 0\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "namespace package")
    [line] = _refusals(repo, {"writer.py": "from nspkg.git import _hidden\n\n_hidden()\n"}, ["writer.py"])
    assert "Refused (prototype private-names): app/src/nspkg/git.py" in line
    assert _refusals(repo, {"writer.py": "import git\n\ngit._hidden()\n"}, ["writer.py"]) == []


def test_mode_only_entry_is_a_no_op(repo: Path) -> None:
    diff = "diff --git a/writer.py b/writer.py\nold mode 100644\nnew mode 100755\n"
    assert prototype_reach(str(repo), "HEAD", diff, _WRITER_SCOPED).refusals == ()


def test_deleting_a_module_reaches_its_out_of_scope_callers(repo: Path) -> None:
    body = difflib.unified_diff(_HELPER.splitlines(keepends=True), [], "a/helper.py", "/dev/null")
    diff = f"diff --git a/helper.py b/helper.py\ndeleted file mode 100644\n{''.join(body)}"
    intent = DraftIntent([ScopeEntry.parse("helper.py")], [], {"assumptions": []})
    refusals = list(prototype_reach(str(repo), "HEAD", diff, intent).refusals)
    assert _CALLER_LINE in refusals


def test_new_file_in_the_diff_is_read_from_the_patch(repo: Path) -> None:
    [line] = _refusals(repo, {"fresh.py": "import helper\n\nhelper._private()\n"}, ["fresh.py"])
    assert "Refused (prototype private-names): helper.py" in line
    assert "(at fresh.py:3)." in line
    assert not (repo / "fresh.py").exists()


def _intent_file(tmp_path: Path, scope: list[str]) -> str:
    intent_dir = tmp_path / "intents"
    intent_dir.mkdir(exist_ok=True)
    path = intent_dir / "intent.json"
    payload = {**default_assumptions_fields(), "goal": "", "scope": scope, "acceptance_criteria": ["helper.py"]}
    path.write_text(json.dumps(payload), encoding="utf-8")
    return str(path)


def _cli(repo: Path, tmp_path: Path, *options: str) -> int:
    argv = ["intent-check", _intent_file(tmp_path, ["helper.py"]), "--target-worktree", str(repo), *options]
    with pytest.raises(SystemExit) as exc_info:
        cli.main(argv)
    return int(exc_info.value.code or 0)


def _prototype_file(tmp_path: Path, text: str) -> str:
    path = tmp_path / "prototype.diff"
    path.write_text(text, encoding="utf-8")
    return str(path)


def test_intent_check_exits_2_and_names_the_caller_when_the_prototype_reaches_it(
    repo: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    prototype = _prototype_file(tmp_path, _diff(repo, _shared_changed()))
    assert _cli(repo, tmp_path, "--prototype", prototype) == 2
    out = capsys.readouterr().out
    assert out.startswith("Violations:\n  - Refused (prototype callers): outer_user.py")
    assert f"\n  - {_CALLER_LINE}\n" in out


def test_intent_check_without_prototype_output_is_unchanged(
    repo: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    plain_exit = _cli(repo, tmp_path)
    plain_out = capsys.readouterr().out
    prototype = _prototype_file(tmp_path, _diff(repo, {"helper.py": _HELPER + "\n\nEXTRA = 1\n"}))
    assert _cli(repo, tmp_path, "--prototype", prototype, "--base", "main") == plain_exit
    assert capsys.readouterr().out == plain_out
    assert "Violations" not in plain_out


def _snapshot(repo: Path) -> tuple[bytes, str, str, str, dict[str, str]]:
    status = _git(repo, "status", "--porcelain=v1", "--ignored", "--untracked-files=all")
    files = {path.name: path.read_text(encoding="utf-8") for path in repo.iterdir() if path.is_file()}
    return (
        (repo / ".git" / "index").read_bytes(),
        status,
        _git(repo, "rev-parse", "HEAD"),
        _git(repo, "for-each-ref"),
        files,
    )


def test_prototype_check_leaves_index_refs_and_files_unchanged(repo: Path, tmp_path: Path) -> None:
    before = _snapshot(repo)
    edits = {**_shared_changed(), "fresh.py": "import helper\n\nhelper._private()\n"}
    assert _cli(repo, tmp_path, "--prototype", _prototype_file(tmp_path, _diff(repo, edits))) == 2
    assert _snapshot(repo) == before


def test_unknown_base_exits_2(repo: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    prototype = _prototype_file(tmp_path, _diff(repo, _shared_changed()))
    assert _cli(repo, tmp_path, "--prototype", prototype, "--base", "no-such-commit") == 2
    assert "--base no-such-commit is not a commit" in capsys.readouterr().err


def test_prototype_reads_standard_input(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr("sys.stdin", io.StringIO(_diff(repo, _shared_changed())))
    assert _cli(repo, tmp_path, "--prototype", "-") == 2
    assert _CALLER_LINE in capsys.readouterr().out
