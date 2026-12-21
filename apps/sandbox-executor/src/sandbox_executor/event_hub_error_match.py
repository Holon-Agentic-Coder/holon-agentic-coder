from __future__ import annotations


def is_event_hub_error(exc: BaseException) -> bool:
    # why: flow must not import orchestration (import-cycle ratchet); match EventHubClientError via MRO
    return any(cls.__name__ == "EventHubClientError" for cls in type(exc).__mro__)
