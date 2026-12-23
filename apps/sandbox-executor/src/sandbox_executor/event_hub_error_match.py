from __future__ import annotations


def is_event_hub_error(exc: BaseException) -> bool:
    # why: flow must not import orchestration (import-cycle ratchet); match EventHubClientError via MRO
    return "EventHubClientError" in {cls.__name__ for cls in type(exc).__mro__}
