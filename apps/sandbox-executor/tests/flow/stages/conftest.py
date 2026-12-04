"""Shared fixtures for the stage tests."""

import pytest


@pytest.fixture
def no_origin_reconcile(monkeypatch: pytest.MonkeyPatch) -> None:
    """Stub the post-fetch origin reconcile so decomposed-plan flows never touch a real remote."""
    monkeypatch.setattr("sandbox_executor.flow.stages.children.reconcile_with_origin", lambda *_a, **_kw: [])
