from __future__ import annotations


def reraise_unless_event_hub_error(exc: BaseException) -> None:
    # why: flow must not import orchestration (import-cycle ratchet); match EventHubClientError via MRO
    if not any(cls.__name__ == "EventHubClientError" for cls in type(exc).__mro__):
        raise exc
