from __future__ import annotations


def is_event_hub_error(exc: BaseException) -> bool:
    # why: flow must not import orchestration (import-cycle ratchet); match EventHubClientError via MRO
    mro = type(exc).__mro__
    return any(cls.__name__ == "EventHubClientError" for cls in mro)
