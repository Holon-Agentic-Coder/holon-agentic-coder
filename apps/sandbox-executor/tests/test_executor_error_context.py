from tests.executor_fixtures import (
    VALID_NOTES,
    IncrementalNotesHarness,
    _workspace_is_mounted,  # noqa: F401  (autouse fixture)
)
from tests.leak_assertions import make_gh_probe


def test_error_context_redacts_a_token_straddling_the_500_character_cut() -> None:
    # why: truncating first would leave a token prefix too short for the provider sweep; redaction runs first
    probe = make_gh_probe() + "0" * 4
    stderr = "e" * 490 + probe + " tail"
    run = IncrementalNotesHarness().run_executor(
        [IncrementalNotesHarness.write_notes(VALID_NOTES, returncode=1, stderr=stderr)],
        env={"HOLON_ACTION_LOGGING": "1"},
    )
    (action,) = [e for e in run["entries"] if e.get("event_type") == "command_execution"]
    context = action["error_context"]
    assert len(context) <= 500
    assert probe[:8] not in context
    assert not [probe[i : i + 8] for i in range(4, len(probe) - 7) if probe[i : i + 8] in context]
