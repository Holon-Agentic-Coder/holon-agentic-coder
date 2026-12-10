from __future__ import annotations

import functools
import http.client
import json
import re
import urllib.request
from collections.abc import Iterable, Mapping

from sandbox_executor.claude_credential import OAUTH_TOKEN_ENV, resolve_claude_credential
from sandbox_executor.runners.spec import ModelCapability, RunnerSpec

MODELS_URL = "https://api.anthropic.com/v1/models?limit=1000"
API_VERSION = "2023-06-01"
LISTING_TIMEOUT_SECONDS = 5.0
# why: the models endpoint refuses an OAuth token unless the request opts into this beta.
OAUTH_BETA = "oauth-2025-04-20"
CLAUDE_RUNNER = "claude-agent"
CLAUDE_FALLBACK_TIER = "Primary (Cloud/CLI)"
_FAMILY_PATTERN = re.compile(r"^claude-([a-z]+)-\d")

ServedModel = Mapping[str, object]


def listing_headers(credential: tuple[str, str]) -> dict[str, str]:
    env_name, value = credential
    headers = {"anthropic-version": API_VERSION}
    if env_name == OAUTH_TOKEN_ENV:
        headers["Authorization"] = f"Bearer {value}"
        headers["anthropic-beta"] = OAUTH_BETA
    else:
        headers["x-api-key"] = value
    return headers


def listed_entries(payload: object) -> tuple[ServedModel, ...]:
    data = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(data, list):
        return ()
    return tuple(entry for entry in data if isinstance(entry, dict))


@functools.cache
def served_models() -> tuple[ServedModel, ...]:
    credential = resolve_claude_credential()
    if credential is None:
        return ()
    request = urllib.request.Request(MODELS_URL, headers=listing_headers(credential))
    try:
        with urllib.request.urlopen(request, timeout=LISTING_TIMEOUT_SECONDS) as response:
            return listed_entries(json.load(response))
    except (OSError, ValueError, http.client.HTTPException):
        return ()


def model_family(model_id: object) -> str | None:
    if not isinstance(model_id, str):
        return None
    match = _FAMILY_PATTERN.match(model_id)
    return match.group(1) if match else None


def _served_by_family(entries: Iterable[object]) -> dict[str, list[ServedModel]]:
    families: dict[str, list[ServedModel]] = {}
    seen: set[str] = set()
    for entry in entries:
        if not isinstance(entry, Mapping):
            continue
        model_id = entry.get("id")
        family = model_family(model_id)
        if family is None or model_id in seen:
            continue
        seen.add(str(model_id))
        families.setdefault(family, []).append(entry)
    for members in families.values():
        members.sort(key=lambda member: str(member.get("created_at") or ""), reverse=True)
    return families


def _declared_by_family(declared: Iterable[ModelCapability]) -> dict[str, list[ModelCapability]]:
    families: dict[str, list[ModelCapability]] = {}
    for capability in declared:
        family = model_family(capability.canonical_model) or capability.canonical_model
        families.setdefault(family, []).append(capability)
    return families


def _claude_row(model_id: str, aliases: list[str]) -> ModelCapability:
    return ModelCapability(
        runner=CLAUDE_RUNNER,
        canonical_model=model_id,
        aliases=aliases,
        effort_levels=[],
        fallback_tier=CLAUDE_FALLBACK_TIER,
    )


def _listed_family_rows(
    family: str, served: list[ServedModel], declared: list[ModelCapability]
) -> list[ModelCapability]:
    alias_holder = next((member["id"] for member in served if not member.get("deprecated_at")), served[0]["id"])
    rows = [
        _claude_row(str(member["id"]), [family, f"claude-{family}"] if member["id"] == alias_holder else [])
        for member in served
    ]
    served_ids = {row.canonical_model for row in rows}
    rows.extend(_claude_row(cap.canonical_model, []) for cap in declared if cap.canonical_model not in served_ids)
    return rows


def family_listing(entries: Iterable[object], declared: Iterable[ModelCapability]) -> tuple[ModelCapability, ...]:
    served = _served_by_family(entries)
    declared_families = _declared_by_family(declared)
    family_order = [*declared_families, *(family for family in served if family not in declared_families)]
    rows: list[ModelCapability] = []
    for family in family_order:
        if family in served:
            rows.extend(_listed_family_rows(family, served[family], declared_families.get(family, [])))
        else:
            rows.extend(declared_families[family])
    return tuple(rows)


def discover_claude_models(spec: RunnerSpec) -> tuple[ModelCapability, ...]:
    entries = served_models()
    if not any(model_family(entry.get("id")) for entry in entries):
        return spec.model_capabilities
    return family_listing(entries, spec.model_capabilities)
