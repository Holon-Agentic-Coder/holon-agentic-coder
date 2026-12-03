"""Tests for the executor's command_execution ``error_context``: redaction runs before the 500-character cut."""

import pytest

from tests.executor_fixtures import (
    VALID_NOTES,
    IncrementalNotesHarness,
    _workspace_is_mounted,  # noqa: F401  (autouse fixture)
)
from tests.leak_assertions import make_gh_probe


class _HarnessAdapter(IncrementalNotesHarness):
    def __init__(self) -> None:
        self._cleanups: list[tuple[object, tuple[object, ...], dict[str, object]]] = []

    def assertTrue(self, expr: object, msg: str = "") -> None:
        assert expr, msg

    def addCleanup(self, fn: object, *args: object, **kwargs: object) -> None:
        self._cleanups.append((fn, args, kwargs))

    def run_cleanups(self) -> None:
        while self._cleanups:
            fn, args, kwargs = self._cleanups.pop()
            fn(*args, **kwargs)


@pytest.fixture
def harness():
    adapter = _HarnessAdapter()
    try:
        yield adapter
    finally:
        adapter.run_cleanups()


def test_error_context_redacts_a_token_straddling_the_500_character_cut(harness: _HarnessAdapter) -> None:
    # why: truncating first would leave a token prefix too short for the provider sweep; redaction runs first
    probe = make_gh_probe() + "0" * 4
    stderr = "e" * 490 + probe + " tail"
    run = harness.run_executor(
        [IncrementalNotesHarness.write_notes(VALID_NOTES, returncode=1, stderr=stderr)],
        env={"HOLON_ACTION_LOGGING": "1"},
    )
    (action,) = [e for e in run["entries"] if e.get("event_type") == "command_execution"]
    context = action["error_context"]
    assert len(context) <= 500
    assert probe[:8] not in context
    assert not [probe[i : i + 8] for i in range(4, len(probe) - 7) if probe[i : i + 8] in context]
