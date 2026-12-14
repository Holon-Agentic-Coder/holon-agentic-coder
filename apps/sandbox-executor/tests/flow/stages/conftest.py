import pytest


@pytest.fixture
def no_origin_reconcile(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("sandbox_executor.flow.stages.children.reconcile_with_origin", lambda *_a, **_kw: [])
