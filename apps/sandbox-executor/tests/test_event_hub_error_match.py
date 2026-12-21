from __future__ import annotations

from sandbox_executor.event_hub_error_match import is_event_hub_error


class EventHubClientError(RuntimeError): ...


class EventHubClientErrorSubclass(EventHubClientError): ...


def test_event_hub_error_class_matches():
    assert is_event_hub_error(EventHubClientError("hub unavailable"))


def test_subclass_of_event_hub_error_matches():
    assert is_event_hub_error(EventHubClientErrorSubclass("hub unavailable"))


def test_unrelated_runtime_error_does_not_match():
    assert not is_event_hub_error(RuntimeError("unrelated"))
