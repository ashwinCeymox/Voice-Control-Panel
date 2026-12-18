# Dockerize the Voice AI Stack

## Goal
Improve the existing `Dockerfile` + `docker-compose.yml` (see `deploy/` and repo root) so the **entire platform** starts with `docker compose up`.  
Must work on RunPod, Vast.ai, Lambda, or bare metal — both CPU-only and GPU hosts.

## ⛔ Constraints (read first)
- **DO NOT** push — commit locally only. Branch: `feat/docker-compose` off `feat/stt-stream-native`
- **DO NOT** change application code — Dockerfiles wrap what exists as-is
- **DO NOT** delete or modify: `.env`, `data/`, `models/`, `arch/.venv`
- **DO NOT** bake models into Docker images — they mount as volumes
- **EXCEPTION**: if a service bind address is hardcoded to `127.0.0.1` with no env override, **report it** as a required app-code fix — don't change it yourself
- **STOP after Phase 1** — report findings, wait for owner approval before writing Dockerfiles

---

## Known architecture (verified — do not re-derive)

### Services and ports (all bind `127.0.0.1` currently)

| Service | Port | Entrypoint | Protocol | External binary? |
|---------|------|-----------|----------|-----------------|
| FastAPI Gateway | 8000 (or 8001 behind Caddy) | `app/main.py` via uvicorn | HTTP/SSE/WS | No — Python |
| LocalAI | 8080 | `local-ai` binary | HTTP/SSE | Yes — separate Go binary |
| local-tts (Kokoro) | 8880 | `local-tts` binary | HTTP/WS | Yes — separate binary |
| Sherpa-ONNX STT | 8088 | `services/streaming_stt/server.py` | HTTP/WS | No — Python + sherpa-onnx |
| Native Parakeet Bridge | 8089 | `services/streaming_bridge/server.py` | HTTP/WS | No — Python, launches worker subprocess |
| Parakeet Worker | (child of bridge) | launched via `<ld.so> --library-path <lib_dir> <python> -m services.streaming_bridge.engines.parakeet_worker` | stdin/stdout JSON-lines IPC | Bundled C++ via ld.so wrapper |
| Caddy (optional) | 8000 → proxy to 8001 | `deploy/caddy/Caddyfile.runpod` | HTTP/WS | Yes — separate binary |
| React Frontend | — | `frontend/dist/` served by gateway at `/voicecontrolpanel` | Static | Build: `npm install` + `npm run build` → `frontend/dist/` |

### Startup dependency order
```
localai (8080)         — independent, starts first
kokoro-tts (8880)      — independent, starts first
sherpa (8088)          — independent, starts first
bridge (8089)          — needs: parakeet model file in models/
gateway (8000)         — needs: localai, kokoro-tts
                       — optional: bridge, sherpa
                       — runs prewarm task on startup (waits for localai /readyz)
caddy (optional)       — needs: gateway
```

### Existing scripts to read (replicate their logic in Docker entrypoints)
- `scripts/start-all.sh` — the main orchestrator
- `scripts/start-bridge.sh` — starts the native bridge
- `scripts/start-native-engines.sh` — starts native engines
- `scripts/setup.sh` — initial setup
- `scripts/preflight.sh` — pre-launch checks
- `scripts/generate-bridge-token.sh` — generates `STREAMING_BRIDGE_INTERNAL_TOKEN`
- `scripts/lib/ports.sh` — port resolution + `AUTO_PORTS` support

### Data paths that must persist as volumes
- `models/` — model weights + YAML configs (or `LOCALAI_MODELS_PATH`)
- `data/voice_platform.db` — SQLite WAL database
- `data/installed_models_manifest.json` — model registry
- `data/bridge_calibration_*.json` — calibration results (keyed to host fingerprint — re-run needed on new host)
- `backends/cpu-parakeet-cpp/lib/` — bundled ld.so, libc.so.6, libstdc++.so.6, libgomp.so.1

### Config system (`app/core/config.py`)
- `Settings(BaseSettings)` loads from `.env` + environment
- **`derive_ports_and_urls()`** auto-syncs `LOCALAI_BASE_URL`, `LOCAL_TTS_HTTP_BASE_URL`, `STREAMING_STT_URL`, `STREAMING_BRIDGE_URL` from port env vars
- ⚠️ **Docker networking issue**: these derived URLs default to `http://127.0.0.1:<port>`. In Docker Compose, services run in separate containers — the gateway must reach localai at `http://localai:8080`, not `http://127.0.0.1:8080`. Check whether these URLs can be overridden via env vars directly, or if `derive_ports_and_urls()` needs a host override.

### Existing health check endpoints
- Gateway: `GET /health/live`, `GET /health/ready`
- Sherpa: `GET /health`
- Bridge: check `server.py` for health endpoint
- LocalAI: `GET /readyz`

---

## Phase 1: Analysis (read-only)

Verify/fill in what's marked `?` below. Cite `file:line`.

### Task 1 — Read existing Docker files
Read the existing `Dockerfile` and `docker-compose.yml` in the repo root or `deploy/`. Report what they currently do — which services they cover, what's missing, what needs changing.

### Task 2 — Read startup scripts
Read these files and report step-by-step what each does:
- `scripts/start-all.sh`
- `scripts/start-bridge.sh`
- `scripts/setup.sh`
- `scripts/preflight.sh`
- `scripts/lib/ports.sh`

### Task 3 — Bind address audit
Every service currently binds `127.0.0.1`. For each, answer:
- Is the bind address configurable via env var? Which var?
- Or is it hardcoded? (cite file:line)

Fill in:

| Service | Bind address source | Env var override? | Hardcoded? (file:line) |
|---------|-------------------|-------------------|----------------------|
| Gateway (uvicorn) | ? | `GATEWAY_HOST`? | ? |
| LocalAI | ? | ? | ? |
| Kokoro TTS | ? | ? | ? |
| Sherpa STT | ? | ? | ? |
| Bridge | ? | ? | ? |

### Task 4 — URL derivation in Docker
`app/core/config.py` has `derive_ports_and_urls()` which builds URLs like `http://127.0.0.1:{port}`.  
**Question:** Can each service URL be overridden directly via env var (e.g., `LOCALAI_BASE_URL=http://localai:8080`), bypassing the auto-derivation? Or does the derivation always overwrite? Cite the exact logic at file:line.

### Task 5 — GPU support check
Answer YES or NO:
- [ ] Does `gpu-parakeet-cpp` or `cuda-parakeet-cpp` backend directory exist?
- [ ] Does `libparakeet.so` contain CUDA symbols? (`nm -D libparakeet.so | grep -i cuda` or `strings libparakeet.so | grep -i cuda`)
- [ ] Is there a GPU variant of parakeet-cpp in LocalAI's model gallery?
- [ ] Does LocalAI have an official GPU Docker image?
- [ ] Does local-tts (Kokoro) support GPU?

### Task 6 — Parakeet ld.so wrapper in Docker
The worker launches via: `<ld.so> --library-path <lib_dir> <python> -m services.streaming_bridge.engines.parakeet_worker`  
**Question:** Will this work inside a `python:3.11` Docker container as-is? Any conflicts with the container's own glibc?

### Phase 1 deliverable
Report: existing Docker file analysis, script summaries, filled bind-address table, URL derivation answer, GPU YES/NO list, ld.so compatibility answer. Then **stop and wait**.

---

## Phase 2: Docker Compose (only after owner approves Phase 1)

### Strategy
- **Extend** existing Dockerfile/compose, don't replace from scratch
- Gateway + Bridge + Sherpa share the same codebase → ONE base image, different `command:` per compose service
- LocalAI → use official Docker image (`quay.io/go-skynet/local-ai` or similar), mount models volume
- Kokoro TTS → use its own image or build from source, mount models volume
- Frontend → multi-stage build: Node stage builds `frontend/dist/`, Python stage serves via gateway

### Files to create/modify
1. `docker-compose.yml` — all services
2. `Dockerfile` — multi-stage (Node build + Python runtime) for gateway/bridge/sherpa
3. `docker/entrypoint.sh` — per-service startup logic (replicate start-all.sh)
4. `.env.template` — complete config template

### `.env.template` must include (learned from debugging)
```env
# === STREAMING (ALL THREE REQUIRED — missing STT_STREAM_ENABLED causes silent gateway failure) ===
STT_STREAM_ENABLED=true
STT_STREAM_NATIVE_ENABLED=true
STREAMING_BRIDGE_ENABLED=true

# Bridge auth — auto-generated by scripts/generate-bridge-token.sh if empty
STREAMING_BRIDGE_INTERNAL_TOKEN=

# Ports
GATEWAY_PORT=8000
LOCALAI_PORT=8080
TTS_PORT=8880
STT_PORT=8088
STREAMING_BRIDGE_PORT=8089

# Engine tuning
STREAMING_NATIVE_ENGINE_THREADS=4
STREAMING_NATIVE_OMP_NUM_THREADS=

# Docker inter-service URLs (override auto-derivation for container networking)
LOCALAI_BASE_URL=http://localai:8080
LOCAL_TTS_HTTP_BASE_URL=http://kokoro-tts:8880
STREAMING_STT_URL=http://sherpa:8088
STREAMING_BRIDGE_URL=http://bridge:8089

# NOTE: calibration is keyed to host fingerprint.
# New host/container = new fingerprint = must re-run calibration:
#   docker compose exec gateway python -m services.streaming_bridge.calibrate --mode stream-only
```

### Compose requirements checklist
- [ ] All services in one stack (gateway, localai, kokoro-tts, sherpa, bridge)
- [ ] Optional Caddy service (compose profile: `--profile caddy`)
- [ ] Single `.env` file via `env_file:`
- [ ] Named volumes: `models`, `data`, `backends`
- [ ] Ports exposed to host: 8000 (gateway or caddy)
- [ ] Internal ports between containers: no host exposure needed (use Docker network)
- [ ] All services bind `0.0.0.0` inside containers — override via env vars from Task 3
- [ ] `STREAMING_BRIDGE_INTERNAL_TOKEN` generated on first run if empty (use `scripts/generate-bridge-token.sh`)
- [ ] GPU via compose profiles: `docker compose --profile gpu up`
- [ ] NVIDIA runtime: `deploy.resources.reservations.devices` in gpu profile services
- [ ] Health checks using existing endpoints: gateway `/health/live`, localai `/readyz`, sherpa `/health`, bridge TBD
- [ ] `depends_on` with `condition: service_healthy` for startup ordering
- [ ] Frontend built in Docker multi-stage (Node → Python)
- [ ] Logs to stdout (`docker compose logs`)
- [ ] LocalAI official Docker image, models volume mounted

### Important notes
- **Only expose port 8000 to host** — internal services talk over Docker network, no need to expose 8080/8880/8088/8089 externally. This is cleaner and more secure than the current setup.
- **URL overrides are critical** — if `derive_ports_and_urls()` can be bypassed by setting the full URL env vars, the compose `.env` just sets `LOCALAI_BASE_URL=http://localai:8080` etc. If it can't, this is a required app-code fix to report.
- **Backends directory** — `backends/cpu-parakeet-cpp/lib/` must be in the gateway/bridge image or mounted as a volume. It's ~50MB of bundled glibc. Baking it into the image is fine (it's code, not model weights)..
