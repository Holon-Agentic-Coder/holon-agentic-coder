from __future__ import annotations

import pytest
from sandbox_executor.event_hub_error_match import reraise_unless_event_hub_error


class EventHubClientError(RuntimeError): ...


class EventHubClientErrorSubclass(EventHubClientError): ...


def test_only_event_hub_errors_and_their_subclasses_are_swallowed() -> None:
    reraise_unless_event_hub_error(EventHubClientError("hub unavailable"))
    reraise_unless_event_hub_error(EventHubClientErrorSubclass("hub unavailable"))
    unrelated = RuntimeError("unrelated")
    with pytest.raises(RuntimeError) as raised:
        reraise_unless_event_hub_error(unrelated)
    assert raised.value is unrelated
