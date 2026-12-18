# Current System Architecture — Local Voice AI Platform

> **Scope:** Comprehensive, code-verified architectural reference for analysis of the current repository state (`app/`, `services/`, `frontend/`, `deploy/`, `scripts/`).

---

## 1. Architectural Overview

The **Self-Hosted Voice AI Platform** is a modular, multi-process voice AI system that exposes OpenAI-compatible LLM/STT endpoints, ElevenLabs-style TTS APIs, real-time WebSocket voice & streaming-STT pipelines, and a built-in React Control Panel SPA (`/voicecontrolpanel`).

It separates **control-plane orchestration** (FastAPI Gateway) from **model inference runtimes** (LocalAI, `local-tts`, Sherpa-ONNX, and the Native Parakeet Streaming Bridge):

```mermaid
flowchart TB
    Client["External Clients\n(Browser SPA / API Consumers / WebSocket SDKs)"]

    subgraph Edge["Edge / Single-Port Ingress (:8000)"]
        Caddy["Optional Caddy Reverse Proxy (:8000 -> :8001)\nBasic Auth on /voicecontrolpanel/*, Blocks /metrics & /docs"]
        GW["FastAPI Public Gateway & Control Plane\n(app/main.py — :8000 direct or :8001 behind Caddy)"]
    end

    subgraph Internal["Private Loopback Services (127.0.0.1 only)"]
        LocalAI["LocalAI (mudler/LocalAI)\n:8080\nBatch STT + LLM Chat Completions + Model Gallery"]
        TTS["local-tts (saghul/local-tts)\n:8880\nKokoro / Pocket / Kitten / Qwen TTS (24kHz s16le)"]
        Sherpa["Sherpa-ONNX Streaming STT\n:8088\nservices/streaming_stt/server.py (Zipformer 20M)"]
        Bridge["Native Streaming STT Bridge\n:8089\nservices/streaming_bridge/server.py"]
        Worker["Isolated Parakeet Worker Subprocess\n(ld.so wrapper + libparakeet.so ABI 11)"]
    end

    subgraph Storage["Local Persistence & Assets"]
        DB["SQLite WAL\nvoice_platform.db"]
        Manifest["Model Manifest & Calibration JSON\ndata/installed_models_manifest.json\ndata/bridge_calibration_*.json"]
        Models["Model Weights & YAMLs\nmodels/**"]
    end

    Client -->|"HTTPS / WSS"| Edge
    Caddy --> GW
    GW -->|"HTTP / SSE"| LocalAI
    GW -->|"HTTP / WS"| TTS
    GW -->|"WS /ws"| Sherpa
    GW -->|"WS /ws + HTTP /internal/voice-signal"| Bridge
    Bridge -->|"stdin/stdout JSON-lines IPC"| Worker
    GW --> DB
    GW --> Manifest
    LocalAI --> Models
    Bridge --> Models
    Sherpa --> Models
```

### Core Design Principles
1. **Strict Inference Isolation:** The FastAPI Gateway never loads ML weights in-process; it delegates inference to dedicated loopback services (`127.0.0.1`).
2. **Subprocess & Runtime Isolation for Native C/C++ ASR:** `parakeet.cpp` (`libparakeet.so`) ships a bundled glibc (`ld.so`, `libc.so.6`, `libstdc++.so.6`, `libgomp.so.1`). `ParakeetNativeEngine` executes it inside a separate subprocess via the bundled `ld.so` wrapper, preventing symbol collisions (`CXXABI_1.3.15`, `GLIBC_PRIVATE`) and isolating native crashes from the bridge daemon.
3. **Single-Port Cloud Compatibility (RunPod / Hetzner):** The Gateway mounts the compiled React SPA at `/voicecontrolpanel` and resolves public URLs dynamically via `PUBLIC_BASE_URL` or `RUNPOD_POD_ID`, allowing full UI + API + WebSocket operation over a single exposed HTTP port (`8000`).
4. **Yield-to-Voice Resource Arbitration:** On CPU-bound hosts, active LLM+TTS voice turns signal the Streaming STT Bridge (`POST /internal/voice-signal`) so `BridgeScheduler` pauses live chunk feeding, buffers bounded audio, and catches up at a throttled rate (`<= 2.0x`) once the voice turn finishes.

---

## 2. Service Topology & Port Map

| Service | Default Bind | Code Entrypoint | Protocol | Role |
| :--- | :--- | :--- | :--- | :--- |
| **Caddy Proxy** *(optional)* | `:8000` | `deploy/caddy/Caddyfile.runpod`, `deploy/caddy/Caddyfile` | HTTP / WS | Security headers, Basic Auth on `/voicecontrolpanel/*`, blocks `/metrics`, `/docs`, `/redoc`, `/openapi.json`, proxies to `:8001` |
| **FastAPI Gateway** | `127.0.0.1:8000` (or `:8001` behind Caddy) | `app/main.py` (`app`) | HTTP / SSE / WS | Auth, RBAC, quotas, SQLite state, Voice Orchestrator, Model/Agent/Gallery management, SPA static hosting |
| **LocalAI** | `127.0.0.1:8080` | External binary (`local-ai`) | HTTP / SSE | LLM chat completions, batch Whisper/ASR transcriptions, `/models/available` gallery, model install/YAML management |
| **local-tts** | `127.0.0.1:8880` | External binary (`local-tts`) | HTTP / WS | Streaming TTS synthesis (`kokoro`, `pocket`, `kitten`, `qwen`) outputting 24 kHz mono `s16le` PCM |
| **Sherpa Streaming STT** | `127.0.0.1:8088` | `services/streaming_stt/server.py` | HTTP / WS | Real-time streaming ASR via `sherpa-onnx` (`sherpa-onnx-streaming-zipformer-en-20M`, FP32/INT8, CPU/CoreML) |
| **Native Streaming Bridge** | `127.0.0.1:8089` | `services/streaming_bridge/server.py` | HTTP / WS | Host-calibrated native streaming ASR daemon (`parakeet.cpp` via `ParakeetNativeEngine`), bounded pause/catch-up scheduler |
| **Frontend Dev Server** *(dev only)* | `127.0.0.1:5173` | `frontend/` (`npm run dev`) | HTTP | Vite React dev server; in production built into `frontend/dist/` and served directly by FastAPI at `/voicecontrolpanel` |

Port resolution and conflict handling for shell-managed deployments live in `scripts/lib/ports.sh` (`resolve_all_ports`, `is_port_free`, `is_port_our_own`), with `AUTO_PORTS` support for internal services and strict protection for public `GATEWAY_PORT` on RunPod.

---

## 3. FastAPI Gateway & Control Plane (`app/`)

### 3.1 Startup Lifespan & Middleware (`app/main.py`)
- **Lifespan (`lifespan`)**:
  1. Initializes structured logging (`app/core/logging.py`).
  2. Validates `ENVIRONMENT` (`development`, `staging`, `production`); in `staging`/`production` or non-loopback `GATEWAY_HOST`, auto-generates high-entropy `ADMIN_API_KEY` and `API_KEY_HASH_SECRET` if defaults are detected, and strips `"*"` from `CORS_ALLOWED_ORIGINS`.
  3. Initializes SQLite schema (`init_db()` in `app/storage/database.py`).
  4. Seeds the panel admin user (`AdminAuthService.seed_admin_user()`).
  5. Syncs the installed model manifest (`model_manifest.sync_manifest()`) and starts `residency_manager.initialize()`.
  6. Starts `hygiene_manager.start()`.
  7. Spawns background `_prewarm_models()` task (waits 1s, checks LocalAI `/readyz`, pre-warms default STT and LLM models).
- **Middleware**:
  - `CORSMiddleware` (allows configured origins + `https://.*\.proxy\.runpod\.net` regex).
  - `request_id_middleware` attaching `x-request-id: req-<8-hex>` to every HTTP response.
  - Custom `AppError` handler (`app/core/errors.py`).
- **Static SPA**: Mounts `frontend/dist/assets` at `/voicecontrolpanel/assets` and serves `frontend/dist/index.html` for `/voicecontrolpanel/{full_path:path}`.

### 3.2 Configuration (`app/core/config.py`)
`Settings(BaseSettings)` loads from `.env` and environment variables:
- **Dynamic URL Derivation (`derive_ports_and_urls`)**: Automatically syncs `LOCALAI_BASE_URL`, `LOCAL_TTS_HTTP_BASE_URL`/`WS_BASE_URL`, `STREAMING_STT_URL`/`WS_URL`, and `STREAMING_BRIDGE_URL`/`WS_URL` from `LOCALAI_PORT`, `TTS_PORT`, `STT_PORT`, and `STREAMING_BRIDGE_PORT`.
- **Public URL Resolution (`get_public_base_url`)**: Priority order: `PUBLIC_BASE_URL` -> `https://{RUNPOD_POD_ID}-{GATEWAY_PORT}.proxy.runpod.net` -> request host/scheme -> `http://{GATEWAY_HOST}:{GATEWAY_PORT}`.
- **Key Limits & Timeouts**:
  - `MAX_AUDIO_UPLOAD_MB = 20`, `MAX_AUDIO_DURATION_SECONDS = 120`, `MAX_TTS_TEXT_CHARS = 2000`
  - `MAX_SESSION_MESSAGES = 30`, `MAX_ACTIVE_VOICE_TURNS = 1`
  - `VOICE_TEXT_CHUNK_MAX_CHARS = 250`, `VOICE_TEXT_CHUNK_MAX_WAIT_MS = 500`
  - `TIMEOUT_STT_SECONDS = 30.0`, `TIMEOUT_LLM_SECONDS = 60.0`, `TIMEOUT_TTS_SECONDS = 20.0`, `TIMEOUT_VOICE_TURN_SECONDS = 45.0`
- **Native Bridge Tuning**: `STT_STREAM_NATIVE_ENABLED`, `STREAMING_NATIVE_LIB_PATH`, `STREAMING_NATIVE_EXPECTED_ABI` (default `11`), `STREAMING_NATIVE_ENGINE_THREADS`, `STREAMING_NATIVE_OMP_NUM_THREADS`, `STREAMING_NATIVE_GOMP_WAIT_POLICY`, `STREAMING_NATIVE_OMP_PROC_BIND`, `STREAMING_NATIVE_WORKER_NICE`, `STREAMING_NATIVE_CPU_AFFINITY`, `STREAMING_NATIVE_VOICE_PAUSE_ENABLED`, `STREAMING_NATIVE_PAUSE_MAX_CHUNKS` (`40`), `STREAMING_NATIVE_CATCHUP_RATE` (`2.0`).

### 3.3 Authentication, RBAC & Quotas (`app/core/security.py`, `app/services/admin_auth.py`, `app/services/key_manager.py`)
Three authentication mechanisms coexist cleanly:
1. **API Keys (`Authorization: Bearer <key>` or `xi-api-key`):**
   - Format `va-<urlsafe_32>`, stored as HMAC-SHA256 hash (`hash_api_key` using `API_KEY_HASH_SECRET`) in `api_keys`.
   - Supports roles (`admin`, `caller`), scopes (`llm`, `stt`, `stt_stream`, `tts`, `voice`, `voice_stream`, `admin`), per-key `rate_limit` (RPM), `max_concurrent`, `max_daily_tokens`, `max_daily_audio_seconds`, `model_allowlist`, `ip_allowlist`, expiration, revocation, and grace-period key rotation (`rotated_from`, `rotation_expires_at`).
   - Default dev key `dev-voice-key-12345` is explicitly rejected in `staging`/`production`, on non-loopback `GATEWAY_HOST`, or from non-loopback client IPs.
2. **WebSocket Connection Tickets (`POST /v1/auth/ticket`):**
   - Short-lived (60s TTL), single-use in-memory tickets (`_TICKETS`) used by browser WebSockets (`?ticket=...`) so long-lived API keys are not exposed in query strings.
3. **Control Panel Cookie Sessions (`admin_session`):**
   - Argon2-hashed admin credentials (`admin_user` table) with failed-attempt lockout, `must_change_password` enforcement, and `admin_session` DB-backed HTTP-only cookies.

### 3.4 Resource, Residency & Hygiene Managers
- **Concurrency Limiter (`app/core/limits.py`):** Per-key and per-backend (`stream_stt`, `voice`, etc.) slot acquisition (`stream_limiter`) with active stream tracking.
- **Residency Manager (`app/services/residency_manager.py`):** Tracks model `Active`, `Idle` (default 300s), and `Stale` (default 420s) states with per-model `asyncio.Lock`, in-flight reference counting, `protected_models` exemption, optional auto-flush worker (600s), and manual flush endpoints.
- **Hygiene Manager (`app/services/hygiene_manager.py`):** Runs every 60s to reap orphaned concurrency slots (>300s), expired WS tickets, `data/tmp/vagent-*` temp files (>1h), ephemeral playground sessions (>24h), run SQLite WAL checkpoints, and monitor disk usage (`disk_state`).

---

## 4. API Surface (`app/api/`)

| Router File | Endpoints | Purpose |
| :--- | :--- | :--- |
| `health.py` | `GET /health/live`, `GET /health/ready`, `GET /v1/providers`, `POST /v1/auth/ticket` | Liveness/readiness probes, downstream provider status, WS ticket issuance |
| `voice.py` | `POST /v1/voice/turn`, `WS /v1/voice/stream` | Synchronous voice turn & full-duplex real-time voice WebSocket |
| `chat.py` | `POST /v1/chat/completions` | OpenAI-compatible chat completions (blocking & SSE streaming) via `LocalAILLMClient` |
| `transcriptions.py` | `POST /v1/audio/transcriptions` | OpenAI-compatible batch audio transcription via `LocalAISTTClient` |
| `stream_stt.py` | `WS /v1/audio/transcriptions/stream`, `GET/PUT /v1/admin/settings/stt` | Live streaming STT WebSocket gateway + admin streaming STT settings |
| `tts.py` | `POST /v1/text-to-speech/stream`, `POST /v1/text-to-speech/{voice_id}/stream`, `GET /v1/voices`, `PUT /v1/voices/{id}/meta`, `POST /v1/voices/{id}/preview`, `GET /v1/tts/models` | ElevenLabs-compatible streaming TTS & voice catalog/preview |
| `models.py` | `GET /v1/models`, `GET /v1/admin/models`, `PATCH /v1/admin/models/{id}/classification`, `POST /v1/admin/models/rescan` | Unified model listing, manual task/kind overrides, filesystem rescan |
| `gallery.py` | `GET /v1/gallery/models`, `POST /v1/models/install`, `GET /v1/models/install/{job_id}`, `DELETE /v1/models/{id}`, `GET /v1/models/installed` | LocalAI `/models/available` dynamic catalog, async model install jobs, uninstall |
| `agents.py` | `GET/POST /v1/agents`, `GET /v1/agents/active`, `GET /v1/agents/presets/vad`, `GET/PUT/DELETE /v1/agents/{id}`, `POST /v1/agents/{id}/duplicate`, `POST /v1/agents/{id}/load`, `POST /v1/agents/{id}/test-chat` | Voice Agent profile CRUD, active agent switching, VAD presets, test-chat |
| `admin_auth.py` | `POST /v1/panel/login`, `POST /v1/panel/logout`, `GET /v1/panel/me`, `POST /v1/panel/change-password` | Control Panel human authentication |
| `admin_keys.py` | `POST/GET /v1/admin/keys`, `PATCH/DELETE /v1/admin/keys/{key_id}`, `POST /v1/admin/keys/{key_id}/rotate`, `GET /v1/admin/keys/{key_id}/quota`, `GET /v1/admin/usage`, `GET/PUT /v1/admin/settings/dashboard`, `GET /v1/admin/audit`, `POST /v1/admin/backup`, `GET /v1/admin/backups` | API key lifecycle, quotas, dashboard settings, audit log, SQLite backups |
| `admin_profiles.py` | `POST/GET /v1/admin/profiles`, `GET/PATCH/DELETE /v1/admin/profiles/{profile_id}` | Caller profile management |
| `admin_usage.py` | `GET /v1/admin/usage/{summary,timeseries,requests,models}`, `GET /v1/admin/models/status`, `GET /v1/admin/residency`, `POST /v1/admin/residency/{model_id}/flush`, `POST /v1/admin/residency/flush-idle`, `GET/PUT /v1/admin/settings/residency`, `GET /v1/admin/stream/overview` | Usage analytics, residency controls, SSE overview stream |
| `system.py` | `GET /v1/system/resources` | Host CPU/RAM/GPU/disk telemetry |
| `metrics.py` | `GET /metrics` | Prometheus text exposition metrics |
| `api_testing.py` | `GET/POST /v1/api-testing` (+ aliases) | Built-in API testing diagnostics endpoint |

---

## 5. Voice & Streaming Audio Pipelines

### 5.1 Full-Duplex Voice Pipeline (`app/api/voice.py`, `app/services/voice_orchestrator.py`)
- **Inbound:** Client connects to `WS /v1/voice/stream`, sends `session.start` (audio container `webm`/`wav`, model overrides), streams binary audio frames, and sends `audio.commit`.
- **STT Stage:** Buffered audio is transcribed via `LocalAISTTClient` (`POST /v1/audio/transcriptions`), emitting `transcript.completed`.
- **LLM + Chunker + TTS Stage:** Wrapped in `voice_signal_manager.track_voice_busy()` (notifies Native Streaming Bridge `:8089` that a voice turn is active):
  - `LocalAILLMClient` streams SSE deltas (`response.text.delta`).
  - `TextChunker` (`app/services/text_chunker.py`) buffers tokens up to sentence boundaries / `VOICE_TEXT_CHUNK_MAX_CHARS` (250) / `VOICE_TEXT_CHUNK_MAX_WAIT_MS` (500ms).
  - `LocalTTSClient` streams phrase chunks over `WS /v1/text-to-speech/{voice_id}/stream-input` to `local-tts` (`:8880`), forwarding binary 24 kHz `s16le` PCM frames to the client between `audio.started` and `audio.completed`.
- **Barge-In / Cancellation:** `turn.cancel` cancels the active `asyncio.Task` in `VoiceOrchestrator._active_stream_tasks`, aborting upstream LLM HTTP and TTS WS connections and emitting `turn.cancelled`.

### 5.2 Streaming STT Routing (`app/api/stream_stt.py`)
`WS /v1/audio/transcriptions/stream` authenticates (`ticket`, `Bearer`/`xi-api-key`, `api_key` query, or `admin_session` cookie), verifies scopes and audio quotas, acquires `stream_limiter`, and reads the `stream.start` handshake. Depending on the requested model and `STT_STREAM_NATIVE_ENABLED`, it dispatches to:
1. **Native Parakeet Bridge (`127.0.0.1:8089`)** via `services/streaming_bridge/` (when `STT_STREAM_NATIVE_ENABLED=true` and model matches native/parakeet streaming).
2. **Sherpa-ONNX Streaming STT (`127.0.0.1:8088`)** via `StreamingSTTClient` (`app/providers/streaming_stt_client.py`).
3. **Batch Fallback** (only if `STT_ALLOW_FALLBACK=true`) via `LocalAISTTClient`.

---

## 6. Native Streaming STT Bridge (`services/streaming_bridge/`)

Designed for low-latency native C/C++ ASR (`parakeet.cpp`) with CPU contention protection:

- **`server.py` (`:8089`)**:
  - Enforces loopback-only peer IP + constant-time `STREAMING_BRIDGE_INTERNAL_TOKEN` check.
  - Enforces host calibration gate (`is_host_calibrated_and_passing()` reading `data/bridge_calibration_<fingerprint>_<model>.json`) and `admitted_streams` concurrency cap (`BRIDGE_BUSY` / WS 1013).
  - Validates PCM16 16 kHz mono input (`UNSUPPORTED_FORMAT` otherwise) and emits standardized events: `stream.ready`, `transcript.partial`, `stream.paused`, `stream.resumed`, `segment.final`, `transcript.completed`, `error`.
  - Exposes `POST /internal/voice-signal` for yield-to-voice coordination.
- **`engines/parakeet_native.py` & `engines/parakeet_worker.py`**:
  - On Linux, `build_worker_command()` locates the bundled `ld.so` and `lib/` directory next to `libparakeet.so` and launches `parakeet_worker.py` via `<ld.so> --library-path <lib_dir> <python> -m services.streaming_bridge.engines.parakeet_worker`.
  - `ParakeetWorkerBinding` binds ABI 11 C symbols (`parakeet_capi_load`, `parakeet_capi_set_concurrency`, `parakeet_capi_stream_begin[_lang]`, `parakeet_capi_stream_feed_json`, `parakeet_capi_stream_finalize_json`, etc.).
  - `build_worker_env()` applies CPU-bound protections (`OMP_NUM_THREADS=1` unless overridden by `STREAMING_NATIVE_OMP_NUM_THREADS`, `GOMP_WAIT_POLICY=PASSIVE`, `OMP_PROC_BIND=false`) and OS `nice` (`19` on CPU-bound hosts).
  - Communicates over stdin/stdout JSON-lines IPC; worker crashes fail only affected streams and trigger controlled restart.
- **`scheduler/bridge_scheduler.py`**:
  - When `pause_enabled=True` and a voice turn is active, buffers incoming PCM chunks up to `max_buffered_chunks` (`PauseBufferOverflowError` if exceeded), emits `stream.paused`, then drains buffered chunks at `catchup_rate` (default `2.0x`) upon voice turn completion (`stream.resumed`).
- **`model_resolver.py`**: Resolves a LocalAI model name (e.g., `parakeet-cpp-realtime_eou_120m-v1`) to its `.gguf` path by parsing `models/<name>.yaml` (`parameters.model`) with path-traversal protection.
- **`calibrate.py`**: Benchmarks host performance in `unpaused`, `paused`, or `stream-only` mode (with `--engine-threads` and `--omp-threads` / `STREAMING_NATIVE_OMP_NUM_THREADS` overrides) and writes `data/bridge_calibration_<fingerprint>_<model>.json`.

---

## 7. Sherpa-ONNX Streaming STT (`services/streaming_stt/server.py`)

- Standalone FastAPI daemon on `127.0.0.1:8088`.
- Loads `sherpa_onnx.OnlineRecognizer` (default: `models/streaming-stt/sherpa-onnx-streaming-zipformer-en-20M-2023-02-17`).
- Configurable via `STREAMING_STT_PRECISION` (`fp32`/`int8`), `STREAMING_STT_PROVIDER` (`cpu`/`coreml`), `STREAMING_STT_CHUNK_MS` (`560`), `STREAMING_STT_THREADS` (`4`), and `STREAMING_STT_LANGUAGE` (`en`).
- Exposes `GET /health`, `GET /v1/models`, and `WS /ws` for real-time partial/final transcription.

---

## 8. Data & Persistence Layer (`app/storage/`)

SQLite (`voice_platform.db`, `aiosqlite`, WAL mode, `busy_timeout=5000ms`, `foreign_keys=ON`):

| Table | Purpose |
| :--- | :--- |
| `sessions`, `messages`, `turns` | Conversation sessions, bounded message history, per-turn latency metrics (`stt_ms`, `llm_ms`, `tts_ms`, `total_ms`) |
| `agents` | Agent configurations (`system_prompt`, `llm_json`, `stt_json`, `tts_json`, `vad_json`, `audio_json`, `is_active`) |
| `installed_models`, `model_overrides` | Installed model registry & manual task/kind/display_name classification overrides |
| `api_keys`, `profiles` | Hashed API keys, RBAC scopes, quotas, allowlists, rotation metadata, caller profiles |
| `usage`, `usage_events` | Legacy usage table + granular per-request telemetry (`latency_ms`, `ttfb_ms`, `input_units`, `output_units`, `bytes_in/out`, `error_code`) |
| `dashboard_settings`, `residency_settings` | Global gateway defaults, kill switches, CORS, residency idle/stale/auto-flush thresholds |
| `admin_user`, `admin_session`, `admin_audit` | Control Panel admin credentials, HTTP-only sessions, and immutable admin audit trail |

---

## 9. Frontend Control Panel (`frontend/src/`)

Built with **React 18**, **TypeScript**, **Vite**, **Tailwind CSS**, `lucide-react`, `@ricky0123/vad-web` (Silero VAD v5/v6/legacy), and `onnxruntime-web`:

- **Pages (`frontend/src/pages/`):**
  - `Assistant.tsx` — Live voice assistant with Silero VAD + WebSocket audio streaming
  - `Agents.tsx` — Agent builder & VAD/LLM/STT/TTS profile manager
  - `STTPlayground.tsx` — Batch & live streaming STT tester (`sttStreaming.ts`)
  - `TTSPlayground.tsx` & `VoiceLibrary.tsx` — TTS synthesis & voice browsing/preview
  - `ModelsRegistry.tsx` — LocalAI Gallery browser, model install/uninstall, classification overrides, streaming readiness badges
  - `VadTest.tsx` — Browser Silero VAD diagnostics
  - `SystemHealth.tsx` — Live host CPU/RAM/GPU/disk & provider health
  - `developers/` (`Overview.tsx`, `ApiKeys.tsx`, `DocsSnippets.tsx`, `RequestLog.tsx`, `Settings.tsx`) — Developer portal, key management, usage analytics, residency controls
  - `Login.tsx`, `ChangePassword.tsx` — Panel auth flows
- **Audio Pipeline (`frontend/src/audio/`):** `vad.ts`, `vadController.ts`, `resampler.ts` (browser sample rate -> 16 kHz PCM16), `pcmPlayer.ts` (24 kHz `s16le` playback).

---

## 10. Deployment, Operations & Testing (`deploy/`, `scripts/`, `tests/`)

- **Containers:** `Dockerfile` + `docker-compose.yml` (port `8000`, `/app/data` volume, `./models` bind mount, `/health/live` healthcheck).
- **Reverse Proxy & Hardening:** `deploy/caddy/Caddyfile.runpod`, `deploy/caddy/Caddyfile`, `deploy/fail2ban/`, `deploy/nftables/voice.nft`.
- **Systemd & Monitoring:** `deploy/systemd/voice-{gateway,localai,tts,stt,cleanup}.{service,timer}`, `deploy/prometheus/{prometheus,alerts}.yml`.
- **Lifecycle & Verification Scripts (`scripts/`):**
  - Orchestration: `setup.sh`, `start-all.sh`, `stop-all.sh`, `start-bridge.sh`, `stop-bridge.sh`, `start-native-engines.sh`, `stop-native-engines.sh`, `preflight.sh`, `deploy-hetzner.sh`.
  - Calibration & Diagnostics: `bridge-calibrate.sh`, `engine-smoke.py`, `canary-stt-native.py`, `bridge-soak-test.py`, `parakeet-thread-sweep.py`, `auth_matrix_probe.py`, `ops-map.sh`.
  - Maintenance: `backup-db.sh`, `restore-db.sh`, `cleanup.py`, `generate-bridge-token.sh`, `download-streaming-stt-model.sh`.
- **Test Suite (`tests/`):** `pytest` (`asyncio_mode = "strict"`) covering unit tests for auth, residency, hygiene, model matching, `ParakeetNativeEngine`, `BridgeScheduler`, calibration modes, and S5 soak/canary checks.

---

## 11. Architectural Observations for Analysis

1. **CPU Contention & Threading:** On GPU-less CPU hosts (`is_cpu_bound=True`), LocalAI (`llama.cpp` / `ggml`), `local-tts` (`kokoro`/PyTorch), and `parakeet.cpp` compete for CPU cores. `parakeet_native.py` defaults to `OMP_NUM_THREADS=1`, `nice=19`, and `engine_threads=4`, while `calibrate.py` now supports `--omp-threads` / `STREAMING_NATIVE_OMP_NUM_THREADS` to measure `OMP_NUM_THREADS` scaling in `stream-only` mode.
2. **Single-Node State:** SQLite WAL, in-memory `_TICKETS`, and in-memory `stream_limiter` / `ResidencyManager` assume a single Gateway worker process (`uvicorn` workers = 1). Scaling horizontally would require moving tickets, rate-limit counters, and residency state to Redis/Postgres.
3. **Model Classification & Streaming Readiness:** Gallery models come dynamically from LocalAI (`/models/available`) merged with on-disk manifests and DB `model_overrides`, while native streaming eligibility is gated by calibration files (`data/bridge_calibration_<fingerprint>_<model>.json`) rather than static allowlists.
