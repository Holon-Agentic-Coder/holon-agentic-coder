#!/usr/bin/env bash
set -euo pipefail

export DOCKER_CLI_HINTS="false"
# why: stdout is a pipe to the host, so Python would block-buffer role output until the container exits.
export PYTHONUNBUFFERED=1

SECRET_BUNDLE="${HOLON_SECRET_BUNDLE_PATH:-/run/secrets/holon_auth.json}"
if [ -f "$SECRET_BUNDLE" ]; then
    if ! command -v jq &>/dev/null; then
        echo "role_dispatcher: WARNING: secret bundle detected at '$SECRET_BUNDLE' but 'jq' is not installed or available on PATH; skipping secret bundle ingestion (downstream agent authentication may fail)" >&2
    else
        if BUNDLE_AGENT=$(jq -r '.agent_id // ""' "$SECRET_BUNDLE" 2>/dev/null); then
            BUNDLE_AGENT="${BUNDLE_AGENT,,}"
            BUNDLE_AGENT_ID="${BUNDLE_AGENT//-agent/}"
            BUNDLE_AGENT_ID="${BUNDLE_AGENT_ID//agent-/}"
            
            TARGET_AGENT_ID=$(echo "${HOLON_AGENT_ID:-}" | tr '[:upper:]' '[:lower:]' | sed 's/-agent//g' | sed 's/agent-//g')
            
            if [ "$TARGET_AGENT_ID" != "claude" ] && { [ -z "$BUNDLE_AGENT_ID" ] || [ "$BUNDLE_AGENT_ID" = "$TARGET_AGENT_ID" ]; }; then
                API_KEY=$(jq -r '.api_key // .token // ""' "$SECRET_BUNDLE" 2>/dev/null || true)
                if [ -n "$API_KEY" ] && [ "$API_KEY" != "null" ]; then
                    export HOLON_AGENT_KEY="$API_KEY"
                fi
            fi
        else
            echo "role_dispatcher: WARNING: failed to parse secret bundle at '$SECRET_BUNDLE'; skipping secret bundle ingestion" >&2
        fi
    fi
fi

AGENT_ID=$(echo "${HOLON_AGENT_ID:-}" | tr '[:upper:]' '[:lower:]' | sed 's/-agent//g' | sed 's/agent-//g')

if [ -n "${HOLON_AGENT_KEY:-}" ] && [ -n "${HOLON_AGENT_ID:-}" ]; then
    case "${AGENT_ID}" in
        antigravity)
            export AGY_USER_TOKEN="${HOLON_AGENT_KEY}"
            export GOOGLE_API_KEY="${HOLON_AGENT_KEY}"
            ;;
        claude)
            ;;
        pi)
            export PI_API_KEY="${HOLON_AGENT_KEY}"
            ;;
        codex)
            export OPENAI_API_KEY="${HOLON_AGENT_KEY}"
            ;;
        opencode)
            export OPENCODE_API_KEY="${HOLON_AGENT_KEY}"
            ;;
    esac
fi

if [ -n "${HOLON_AGENT_OAUTH_TOKEN:-}" ] && [ "${AGENT_ID}" = "claude" ] \
    && [ -z "${CLAUDE_CODE_OAUTH_TOKEN:-}" ] && [ -z "${ANTHROPIC_API_KEY:-}" ]; then
    export CLAUDE_CODE_OAUTH_TOKEN="${HOLON_AGENT_OAUTH_TOKEN}"
fi

_holon_ca_log() { printf 'role_dispatcher: %s\n' "$*" >&2; }

HOLON_ROOT_CA_PATH="${HOLON_ROOT_CA_PATH:-/usr/local/share/ca-certificates/holon-root-ca.crt}"
HOLON_CA_BUNDLE_PATH="${HOLON_CA_BUNDLE_PATH:-/home/holon/.holon-ca-bundle.crt}"
SYSTEM_CA_BUNDLE="${SYSTEM_CA_BUNDLE:-/etc/ssl/certs/ca-certificates.crt}"

if [ -f "$HOLON_ROOT_CA_PATH" ]; then
    if [ -r "$SYSTEM_CA_BUNDLE" ]; then
        HOLON_CA_SOURCES=("$SYSTEM_CA_BUNDLE" "$HOLON_ROOT_CA_PATH")
    else
        _holon_ca_log "system CA bundle '$SYSTEM_CA_BUNDLE' is missing or unreadable; building '$HOLON_CA_BUNDLE_PATH' from the Holon Root CA only"
        HOLON_CA_SOURCES=("$HOLON_ROOT_CA_PATH")
    fi

    if cat "${HOLON_CA_SOURCES[@]}" > "$HOLON_CA_BUNDLE_PATH"; then
        chmod 600 "$HOLON_CA_BUNDLE_PATH" || _holon_ca_log "could not chmod 600 '$HOLON_CA_BUNDLE_PATH'"
        # why: SSL_CERT_FILE/REQUESTS_CA_BUNDLE/CURL_CA_BUNDLE replace the trust store, so they need the merged bundle, never the single-cert Holon mount, while NODE_EXTRA_CA_CERTS augments Node roots and stays on the single-cert mount.
        export SSL_CERT_FILE="$HOLON_CA_BUNDLE_PATH"
        export REQUESTS_CA_BUNDLE="$HOLON_CA_BUNDLE_PATH"
        export CURL_CA_BUNDLE="$HOLON_CA_BUNDLE_PATH"
        export NODE_EXTRA_CA_CERTS="$HOLON_ROOT_CA_PATH"
    else
        _holon_ca_log "could not write merged CA bundle to '$HOLON_CA_BUNDLE_PATH'; unsetting SSL_CERT_FILE/REQUESTS_CA_BUNDLE/CURL_CA_BUNDLE so clients use the image default store (Holon-signed traffic may fail verification)"
        unset SSL_CERT_FILE REQUESTS_CA_BUNDLE CURL_CA_BUNDLE
    fi
fi

ROLE="${HOLON_ROLE:-}"

case "$ROLE" in
    intent-creator)
        exec python3 -m sandbox_executor.entrypoint.intent_creator "$@"
        ;;
    planner)
        exec python3 -m sandbox_executor.entrypoint.planner "$@"
        ;;
    executor)
        exec python3 -m sandbox_executor.entrypoint.executor "$@"
        ;;
    review-loop)
        exec python3 -m sandbox_executor.entrypoint.review_loop "$@"
        ;;
    conflict-resolver)
        exec python3 -m sandbox_executor.entrypoint.conflict_resolver "$@"
        ;;
    saved-fix-check)
        exec python3 -m sandbox_executor.entrypoint.saved_fix_check "$@"
        ;;
    *)
        exec "$@"
        ;;
esac
