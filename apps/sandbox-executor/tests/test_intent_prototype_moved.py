from __future__ import annotations

import difflib
import os
import subprocess
from pathlib import Path

import pytest
from sandbox_executor.intent_prototype_imports import module_index
from sandbox_executor.intent_prototype_moved import moved_name_references
from sandbox_executor.intent_prototype_patch import build_prototype_tree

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
