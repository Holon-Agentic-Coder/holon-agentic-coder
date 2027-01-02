from __future__ import annotations

from pathlib import Path

import pytest
from sandbox_executor.entrypoint.weakened_test_rules import CONSTANT_RULE

from tests.process_helpers import checked_git
from tests.test_repository_hygiene import STDLIB_TEST_RUNNER
from tests.test_widened_test_guard import GUARDED, ROWS, _ContainerRun, _repo

_FIRST_IMPORT = "import warnings\n"
_RENAMED_MOCK = f"from {STDLIB_TEST_RUNNER} import mock as m"
_RENAMED_SUBMODULE = f"import {STDLIB_TEST_RUNNER}.mock as m"
_RENAMED_ANY = f"from {STDLIB_TEST_RUNNER}.mock import ANY as anything"
_ROW_OF_THE_FIXTURE = 'return {"name": FIRST}'


def _with_import_and_title(added_import: str, title: str) -> str:
    assert ROWS.count(_FIRST_IMPORT) == ROWS.count(_ROW_OF_THE_FIXTURE) == 1
    imported = ROWS.replace(_FIRST_IMPORT, f"{_FIRST_IMPORT}{added_import}\n")
    return imported.replace(_ROW_OF_THE_FIXTURE, f'return {{"title": {title}}}')


@pytest.mark.parametrize(
    ("added_import", "title"),
    [
        (_RENAMED_MOCK, "m.ANY"),
        (_RENAMED_SUBMODULE, "m.ANY"),
        (_RENAMED_ANY, "anything"),
    ],
    ids=["module-renamed", "submodule-renamed", "name-renamed"],
)
def test_any_under_a_renamed_import_is_refused(
    added_import: str, title: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    container = _ContainerRun(_repo(tmp_path), monkeypatch)

    outcome = container.resolve({GUARDED: _with_import_and_title(added_import, title)})

    container.assert_refused(outcome, container.pushed)
    assert CONSTANT_RULE in outcome["error"]


def test_a_set_up_repair_with_a_renamed_mock_import_is_accepted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    container = _ContainerRun(_repo(tmp_path), monkeypatch)
    repaired = _with_import_and_title(_RENAMED_MOCK, "m.sentinel.title")

    outcome = container.resolve({GUARDED: repaired})

    assert outcome["error"] is None
    assert checked_git(container.repo, "rev-parse", "HEAD") == outcome["head_sha"] != container.pushed
    assert checked_git(container.repo, "show", f"HEAD:{GUARDED}") == repaired.strip()
