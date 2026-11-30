#!/usr/bin/env bash
# ==============================================================================
# start-docker.sh
# Docker Compose launcher & pre-flight wrapper for Local Voice AI Platform
# ==============================================================================
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$SCRIPT_DIR"

load_env() {
    if [ -f .env ]; then
        set -a
        # shellcheck disable=SC1091
        source .env
        set +a
    fi
}

preflight_checks() {
    # 1. Check Docker & Docker Compose
    if ! command -v docker >/dev/null 2>&1; then
        echo "[docker] Error: 'docker' command not found. Install Docker before running this script." >&2
        exit 1
    fi
    if ! docker compose version >/dev/null 2>&1; then
        echo "[docker] Error: 'docker compose' plugin not available. Install Docker Compose v2." >&2
        exit 1
    fi

    # 2. Check .env exists
    if [ ! -f .env ]; then
        if [ ! -f .env.template ]; then
            echo "[docker] Error: Neither .env nor .env.template found." >&2
            exit 1
        fi
        cp .env.template .env
        chmod 600 .env
        echo "[docker] Created .env from template — review and edit before starting."
    fi

    load_env

    # 3. Generate bridge token if empty or unset
    if [ -z "${STREAMING_BRIDGE_INTERNAL_TOKEN:-}" ]; then
        if [ ! -x ./scripts/generate-bridge-token.sh ] && [ ! -f ./scripts/generate-bridge-token.sh ]; then
            echo "[docker] Error: scripts/generate-bridge-token.sh not found." >&2
            exit 1
        fi
        bash ./scripts/generate-bridge-token.sh >/dev/null
        load_env
        echo "[docker] Generated STREAMING_BRIDGE_INTERNAL_TOKEN in .env"
    fi

    # 4. Check local-tts/ directory exists (required by docker/Dockerfile.tts)
    if [ ! -d local-tts ]; then
        echo "[docker] Error: local-tts/ directory not found. Run ./scripts/setup.sh first or clone local-tts." >&2
        exit 1
    fi

    # 5. Check backends/ directory exists (warning only)
    if [ ! -d backends/cpu-parakeet-cpp/lib ]; then
        echo "[docker] Warning: backends/cpu-parakeet-cpp/lib/ not found — native bridge worker will be unavailable, other services will still start."
    fi

    # 6. Check models/ directory exists (warning only)
    if [ ! -d models ]; then
        echo "[docker] Warning: models/ directory not found — mount or download models before running inference."
    fi
}

run_compose_up() {
    local foreground="false"
    local gpu="false"
    local extra_args=()

    while [ $# -gt 0 ]; do
        case "$1" in
            --foreground|-f)
                foreground="true"
                shift
                ;;
            --gpu)
                gpu="true"
                shift
                ;;
            *)
                extra_args+=("$1")
                shift
                ;;
        esac
    done

    local compose_files=(-f docker-compose.yml)
    if [ "$gpu" = "true" ]; then
        compose_files+=(-f docker-compose.gpu.yml)
    fi

    local up_args=(up --build)
    if [ "$foreground" = "false" ]; then
        up_args+=(-d)
    fi
    if [ ${#extra_args[@]} -gt 0 ]; then
        up_args+=("${extra_args[@]}")
    fi

    echo "[docker] Starting stack (gpu=${gpu}, foreground=${foreground})..."
    docker compose "${compose_files[@]}" "${up_args[@]}"
}

load_env

CMD="${1:-help}"
shift || true

case "$CMD" in
    up)
        preflight_checks
        run_compose_up "$@"
        ;;
    down)
        docker compose down "$@"
        ;;
    logs)
        docker compose logs -f "$@"
        ;;
    status)
        docker compose ps "$@"
        ;;
    restart)
        docker compose down
        preflight_checks
        run_compose_up "$@"
        ;;
    calibrate)
        docker compose exec gateway python -m services.streaming_bridge.calibrate --mode stream-only "$@"
        ;;
    help|--help|-h|*)
        echo "Usage: ./start-docker.sh <command> [flags]"
        echo ""
        echo "Commands:"
        echo "  up [--foreground] [--gpu]  Start all services (detached by default)"
        echo "  down                       Stop all services"
        echo "  logs [service]             Follow logs"
        echo "  status                     Show running services"
        echo "  restart [--gpu]            Stop and restart all services"
        echo "  calibrate                  Run streaming calibration inside gateway"
        echo "  help                       Show this message"
        ;;
esac
