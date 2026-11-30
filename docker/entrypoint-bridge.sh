#!/usr/bin/env bash
set -euo pipefail

# Auto-generate STREAMING_BRIDGE_INTERNAL_TOKEN if not provided
if [ -z "${STREAMING_BRIDGE_INTERNAL_TOKEN:-}" ]; then
    if [ -f /app/scripts/generate-bridge-token.sh ] && [ -w /app ]; then
        echo "[bridge-entrypoint] Generating STREAMING_BRIDGE_INTERNAL_TOKEN via scripts/generate-bridge-token.sh..."
        bash /app/scripts/generate-bridge-token.sh >/dev/null 2>&1 || true
        if [ -f /app/.env ]; then
            set -a
            # shellcheck disable=SC1091
            source /app/.env 2>/dev/null || true
            set +a
        fi
    fi
    if [ -z "${STREAMING_BRIDGE_INTERNAL_TOKEN:-}" ]; then
        echo "[bridge-entrypoint] Generating ephemeral STREAMING_BRIDGE_INTERNAL_TOKEN..."
        STREAMING_BRIDGE_INTERNAL_TOKEN="$(python3 -c 'import secrets; print(secrets.token_hex(32))')"
        export STREAMING_BRIDGE_INTERNAL_TOKEN
    fi
fi

exec "$@"
