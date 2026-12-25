from __future__ import annotations

import http.client
import io
import json
import urllib.request
from collections.abc import Callable

import pytest
from sandbox_executor import cli
from sandbox_executor.agent_capabilities import is_valid_model_for_runner, normalise_model_and_effort
from sandbox_executor.claude_credential import API_KEY_ENV, OAUTH_TOKEN_ENV
from sandbox_executor.model_tiers import tier_ladder
from sandbox_executor.runners import claude, claude_models

FAKE_OAUTH_TOKEN = "sk-ant-oat01-FAKE-discovery-test-token"
FAKE_API_KEY = "sk-ant-api-FAKE-discovery-test-key"

ACCEPTANCE_LISTING = (
    "claude-fable-5-2",
    "claude-haiku-5-5",
    "claude-sonnet-5-5",
    "claude-opus-5-5",
    "claude-fable-5-1",
    "claude-sonnet-4-6",
    "claude-haiku-4-5-20251001",
)


def listing_payload(models: list[tuple[object, str, str | None]]) -> dict[str, object]:
    return {
        "data": [
            {"id": model_id, "created_at": created_at, "deprecated_at": deprecated_at}
            for model_id, created_at, deprecated_at in models
        ],
        "has_more": False,
    }


def newest_first(model_ids: tuple[str, ...]) -> list[tuple[object, str, str | None]]:
    return [(model_id, f"2026-{12 - index:02d}-01T00:00:00Z", None) for index, model_id in enumerate(model_ids)]


class FakeModelsEndpoint:
    def __init__(self) -> None:
        self.body: bytes = json.dumps({"data": []}).encode()
        self.failure: Exception | None = None
        self.requests: list[tuple[urllib.request.Request, float | None]] = []

    def serve(self, payload: object) -> None:
        self.body = json.dumps(payload).encode()

    def urlopen(self, request: urllib.request.Request, timeout: float | None = None) -> io.BytesIO:
        self.requests.append((request, timeout))
        if self.failure is not None:
            raise self.failure
        return io.BytesIO(self.body)


@pytest.fixture
def endpoint(monkeypatch: pytest.MonkeyPatch) -> FakeModelsEndpoint:
    fake = FakeModelsEndpoint()
    monkeypatch.setattr(claude_models.urllib.request, "urlopen", fake.urlopen)
    return fake


@pytest.fixture
def use_credential(monkeypatch: pytest.MonkeyPatch) -> Callable[[tuple[str, str] | None], None]:
    def install(credential: tuple[str, str] | None) -> None:
        monkeypatch.setattr(claude_models, "resolve_claude_credential", lambda: credential)
        claude_models.served_models.cache_clear()

    return install


@pytest.fixture
def acceptance_listing(endpoint: FakeModelsEndpoint, use_credential) -> FakeModelsEndpoint:
    use_credential((OAUTH_TOKEN_ENV, FAKE_OAUTH_TOKEN))
    endpoint.serve(listing_payload(newest_first(ACCEPTANCE_LISTING)))
    return endpoint


def listed(models: list[tuple[object, str, str | None]]) -> list[tuple[str, list[str]]]:
    rows = claude_models.family_listing(listing_payload(models)["data"], claude.SPEC.model_capabilities)
    return [(row.canonical_model, row.aliases) for row in rows]


def header_map(request: urllib.request.Request) -> dict[str, str]:
    return {name.lower(): value for name, value in request.header_items()}


def test_models_json_lists_every_served_claude_model_newest_first_per_family(
    acceptance_listing: FakeModelsEndpoint, capsys: pytest.CaptureFixture[str]
) -> None:
    with pytest.raises(SystemExit) as exc_info:
        cli.main(["models", "--json", "--agent", "claude-agent"])
    assert exc_info.value.code == 0

    rows = [(row["canonical_model"], row["aliases"]) for row in json.loads(capsys.readouterr().out)]

    assert rows == [
        ("claude-fable-5-2", ["fable", "claude-fable"]),
        ("claude-fable-5-1", []),
        ("claude-opus-5-5", ["opus", "claude-opus"]),
        ("claude-opus-5-6", []),
        ("claude-sonnet-5-5", ["sonnet", "claude-sonnet"]),
        ("claude-sonnet-4-6", []),
        ("claude-haiku-5-5", ["haiku", "claude-haiku"]),
        ("claude-haiku-4-5-20251001", []),
        ("claude-haiku-4-5", []),
    ]


def test_a_new_family_member_takes_the_family_aliases() -> None:
    rows = listed(newest_first(("claude-sonnet-5-6", *ACCEPTANCE_LISTING)))

    sonnet_rows = [row for row in rows if row[0].startswith("claude-sonnet")]
    assert sonnet_rows == [
        ("claude-sonnet-5-6", ["sonnet", "claude-sonnet"]),
        ("claude-sonnet-5-5", []),
        ("claude-sonnet-4-6", []),
    ]


def test_a_new_family_follows_the_declared_families() -> None:
    rows = listed(newest_first(("claude-quill-1-0", *ACCEPTANCE_LISTING)))

    assert rows[-1] == ("claude-quill-1-0", ["quill", "claude-quill"])
    assert rows[-2] == ("claude-haiku-4-5", [])


def test_a_deprecated_newest_member_is_listed_without_the_aliases() -> None:
    models = newest_first(("claude-opus-6-0", *ACCEPTANCE_LISTING))
    models[0] = ("claude-opus-6-0", models[0][1], "2026-12-05T00:00:00Z")

    opus_rows = [row for row in listed(models) if row[0].startswith("claude-opus")]

    assert opus_rows == [
        ("claude-opus-6-0", []),
        ("claude-opus-5-5", ["opus", "claude-opus"]),
        ("claude-opus-5-6", []),
    ]


def test_an_all_deprecated_family_keeps_the_aliases_on_the_newest_member() -> None:
    deprecated = "2026-12-05T00:00:00Z"
    rows = listed(
        [
            ("claude-sonnet-5-5", "2026-11-01T00:00:00Z", deprecated),
            ("claude-sonnet-4-6", "2026-10-01T00:00:00Z", deprecated),
        ]
    )

    sonnet_rows = [row for row in rows if row[0].startswith("claude-sonnet")]
    assert sonnet_rows == [("claude-sonnet-5-5", ["sonnet", "claude-sonnet"]), ("claude-sonnet-4-6", [])]


def test_a_created_at_tie_keeps_the_listing_order() -> None:
    tie = "2026-06-01T00:00:00Z"
    rows = listed([("claude-sonnet-4-6", tie, None), ("claude-sonnet-5-5", tie, None)])

    sonnet_rows = [row for row in rows if row[0].startswith("claude-sonnet")]
    assert sonnet_rows == [("claude-sonnet-4-6", ["sonnet", "claude-sonnet"]), ("claude-sonnet-5-5", [])]


def test_unusable_and_duplicate_ids_are_skipped() -> None:
    models: list[tuple[object, str, str | None]] = [
        (42, "2026-12-01T00:00:00Z", None),
        ("claude-instant", "2026-12-01T00:00:00Z", None),
        ("gpt-5", "2026-12-01T00:00:00Z", None),
        ("claude-sonnet-5-5", "2026-11-01T00:00:00Z", None),
        ("claude-sonnet-5-5", "2026-10-01T00:00:00Z", None),
    ]

    model_ids = [model_id for model_id, _ in listed(models)]

    assert model_ids.count("claude-sonnet-5-5") == 1
    assert "claude-instant" not in model_ids
    assert "gpt-5" not in model_ids


def test_a_declared_family_the_listing_omits_keeps_its_declared_row() -> None:
    rows = listed(newest_first(("claude-sonnet-5-5",)))

    assert ("claude-fable-5-2", ["fable", "claude-fable"]) in rows
    assert ("claude-opus-5-6", ["opus", "claude-opus"]) in rows
    assert ("claude-opus-5-5", []) in rows
    assert ("claude-haiku-4-5", ["haiku", "claude-haiku"]) in rows
    assert ("claude-sonnet-4-6", []) in rows


def test_older_family_members_stay_valid_and_aliases_resolve_to_the_newest(
    acceptance_listing: FakeModelsEndpoint,
) -> None:
    assert is_valid_model_for_runner("claude-agent", "claude-sonnet-4-6")
    assert is_valid_model_for_runner("claude-agent", "claude-haiku-4-5")
    assert normalise_model_and_effort("claude-agent", "sonnet")[0] == "claude-sonnet-5-5"
    assert normalise_model_and_effort("claude-agent", "claude-sonnet-4-6")[0] == "claude-sonnet-4-6"


def test_tier_ladder_keeps_one_rung_per_family(acceptance_listing: FakeModelsEndpoint) -> None:
    assert tier_ladder("claude-agent", "claude-opus-5-5") == (
        "claude-haiku-5-5",
        "claude-sonnet-5-5",
        "claude-opus-5-5",
    )
    assert tier_ladder("claude-agent", "claude-sonnet-4-6") == (
        "claude-haiku-5-5",
        "claude-sonnet-4-6",
        "claude-opus-5-5",
    )


@pytest.fixture
def opus_5_6_listing(endpoint: FakeModelsEndpoint, use_credential) -> FakeModelsEndpoint:
    use_credential((OAUTH_TOKEN_ENV, FAKE_OAUTH_TOKEN))
    endpoint.serve(listing_payload(newest_first(("claude-opus-5-6", *ACCEPTANCE_LISTING))))
    return endpoint


def test_a_listing_that_serves_opus_5_6_gives_it_the_opus_aliases(opus_5_6_listing: FakeModelsEndpoint) -> None:
    opus_rows = [
        (row.canonical_model, row.aliases)
        for row in claude.SPEC.discovered_models()
        if row.canonical_model.startswith("claude-opus")
    ]

    assert opus_rows == [("claude-opus-5-6", ["opus", "claude-opus"]), ("claude-opus-5-5", [])]
    assert normalise_model_and_effort("claude-agent", "opus")[0] == "claude-opus-5-6"
    assert normalise_model_and_effort("claude-agent", "claude-opus")[0] == "claude-opus-5-6"
    assert is_valid_model_for_runner("claude-agent", "claude-opus-5-6")
    assert is_valid_model_for_runner("claude-agent", "claude-opus-5-5")


def test_the_declared_table_resolves_the_opus_aliases_to_opus_5_6(endpoint: FakeModelsEndpoint, use_credential) -> None:
    use_credential(None)

    assert normalise_model_and_effort("claude-agent", "opus")[0] == "claude-opus-5-6"
    assert normalise_model_and_effort("claude-agent", "claude-opus")[0] == "claude-opus-5-6"
    assert normalise_model_and_effort("claude-agent", "claude-opus-5-5")[0] == "claude-opus-5-5"
    assert is_valid_model_for_runner("claude-agent", "claude-opus-5-6")
    assert is_valid_model_for_runner("claude-agent", "claude-opus-5-5")
    assert endpoint.requests == []


def test_tier_ladder_accepts_opus_5_6_from_the_declared_table(use_credential) -> None:
    use_credential(None)

    assert tier_ladder("claude-agent", "claude-opus-5-6") == (
        "claude-haiku-4-5",
        "claude-sonnet-4-6",
        "claude-opus-5-6",
    )
    assert tier_ladder("claude-agent", "claude-opus-5-5")[-1] == "claude-opus-5-5"
    assert tier_ladder("claude-agent", "haiku")[-1] == "claude-opus-5-6"


def test_tier_ladder_accepts_a_served_opus_5_6(opus_5_6_listing: FakeModelsEndpoint) -> None:
    assert tier_ladder("claude-agent", "claude-opus-5-6") == (
        "claude-haiku-5-5",
        "claude-sonnet-5-5",
        "claude-opus-5-6",
    )
    assert tier_ladder("claude-agent", "claude-opus-5-5")[-1] == "claude-opus-5-5"
    assert tier_ladder("claude-agent", "haiku")[-1] == "claude-opus-5-6"


def test_an_oauth_token_is_sent_as_a_bearer_with_the_oauth_beta(
    acceptance_listing: FakeModelsEndpoint,
) -> None:
    claude.SPEC.discovered_models()

    [(request, timeout)] = acceptance_listing.requests
    headers = header_map(request)
    assert request.full_url == claude_models.MODELS_URL
    assert timeout == claude_models.LISTING_TIMEOUT_SECONDS
    assert headers["authorization"] == f"Bearer {FAKE_OAUTH_TOKEN}"
    assert headers["anthropic-beta"] == claude_models.OAUTH_BETA == "oauth-2025-04-20"
    assert headers["anthropic-version"] == claude_models.API_VERSION == "2023-06-01"
    assert "x-api-key" not in headers


def test_an_api_key_is_sent_as_x_api_key(endpoint: FakeModelsEndpoint, use_credential) -> None:
    use_credential((API_KEY_ENV, FAKE_API_KEY))
    endpoint.serve(listing_payload(newest_first(ACCEPTANCE_LISTING)))

    claude.SPEC.discovered_models()

    [(request, timeout)] = endpoint.requests
    headers = header_map(request)
    assert request.full_url == claude_models.MODELS_URL
    assert timeout == claude_models.LISTING_TIMEOUT_SECONDS
    assert headers["x-api-key"] == FAKE_API_KEY
    assert headers["anthropic-version"] == "2023-06-01"
    assert "authorization" not in headers
    assert "anthropic-beta" not in headers


def test_no_credential_asks_nothing_and_keeps_the_declared_table(endpoint: FakeModelsEndpoint, use_credential) -> None:
    use_credential(None)

    assert claude.SPEC.discovered_models() == claude.SPEC.model_capabilities
    assert endpoint.requests == []


@pytest.mark.parametrize(
    "configure",
    [
        pytest.param(lambda fake: setattr(fake, "failure", OSError("unreachable")), id="unreachable"),
        pytest.param(lambda fake: setattr(fake, "failure", http.client.IncompleteRead(b"{")), id="truncated-response"),
        pytest.param(lambda fake: fake.serve({"models": []}), id="no-data-list"),
        pytest.param(lambda fake: fake.serve({"data": "claude-sonnet-5-5"}), id="data-not-a-list"),
        pytest.param(lambda fake: setattr(fake, "body", b"{not json"), id="invalid-json"),
        pytest.param(lambda fake: fake.serve({"data": []}), id="empty-listing"),
        pytest.param(lambda fake: fake.serve({"data": [{"id": "gpt-5"}, "claude-opus-6-0"]}), id="no-usable-entry"),
    ],
)
def test_a_failed_or_unusable_listing_keeps_the_declared_table(
    endpoint: FakeModelsEndpoint, use_credential, configure: Callable[[FakeModelsEndpoint], None]
) -> None:
    use_credential((OAUTH_TOKEN_ENV, FAKE_OAUTH_TOKEN))
    configure(endpoint)

    assert claude.SPEC.discovered_models() == claude.SPEC.model_capabilities
    assert len(endpoint.requests) == 1


def test_two_registry_reads_ask_the_endpoint_once(acceptance_listing: FakeModelsEndpoint) -> None:
    first = claude.SPEC.discovered_models()
    second = claude.SPEC.discovered_models()

    assert first == second
    assert len(acceptance_listing.requests) == 1
