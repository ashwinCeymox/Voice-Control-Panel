# ==============================================================================
# Multi-stage Dockerfile for Gateway, Sherpa STT, and Native Streaming Bridge
# Base: Debian Bookworm (glibc) required for parakeet.cpp bundled ld.so wrapper
# ==============================================================================

# Stage 1: Build React Control Panel SPA
FROM node:20-slim AS frontend-build

WORKDIR /build

COPY frontend/package*.json ./
RUN npm ci

COPY frontend/ ./
RUN npm run build


# Stage 2: Shared Python 3.12 runtime for gateway, sherpa, and bridge
FROM python:3.12-slim AS python-base

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

RUN apt-get update && apt-get install -y --no-install-recommends \
    espeak-ng \
    libespeak-ng1 \
    curl \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY requirements.txt ./
RUN pip install --no-cache-dir --break-system-packages -r requirements.txt

COPY app/ ./app/
COPY services/ ./services/
COPY scripts/ ./scripts/
COPY docker/entrypoint-bridge.sh /usr/local/bin/entrypoint-bridge.sh
COPY --from=frontend-build /build/dist/ ./frontend/dist/

RUN chmod +x /usr/local/bin/entrypoint-bridge.sh ./scripts/*.sh ./scripts/lib/*.sh 2>/dev/null || true \
    && mkdir -p /app/data /app/models /app/backends /app/logs /app/.run

EXPOSE 8000
