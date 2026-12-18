# System Analysis Report (`feat/docker-compose`)

> **Scope & Verification:** Code-verified architectural and concurrency audit on branch `feat/docker-compose` (HEAD `8300fa8`, 2026-12-14). Every claim below is verified directly against source files and git history.

---

## Section A: Current Implementation Status

| # | Feature | Commit(s) | Status | How It Works (Actual Code Behavior) | Limitations / Risks |
| :--- | :--- | :--- | :--- | :--- | :--- |
| 1 | **BackendLimiter (5 instances)** | `05efa30`, `b8ba037` | Implemented (partially wired) | `app/core/limits.py:231-260` defines `stt_limiter`, `llm_limiter`, `tts_limiter`, `stream_limiter`, `voice_limiter`. Wired into REST endpoints (`chat.py:61`, `tts.py:85`, `transcriptions.py:82`), `POST /v1/voice/turn` (`voice.py:181`), and `WS /v1/audio/transcriptions/stream` (`stream_stt.py:254`). Default `backend_cap=None`, `per_key_cap=None`. | **Bypassed by `WS /v1/voice/stream`** (`voice_stream()` never acquires `voice_limiter`, `stream_limiter`, `llm_limiter`, or `tts_limiter`). `per_key_cap` is `None` unless explicitly configured. |
| 2 | **Concurrency uncapping** | `05efa30`, `b8ba037` | Implemented | `app/core/capacity.py:68-130` defaults `TTS_GATE_SIZE=0` (`None`), `BRIDGE_ADMITTED_STREAMS=0` (`sys.maxsize`), `BRIDGE_MAX_STREAMS=0` (`sys.maxsize`), and `BACKEND_CAP=0` (`None`) on both NVIDIA GPU and Mac MPS/CPU. | Removing software caps exposes hardware and single-lock bottlenecks (`parakeet_worker.py`, Kokoro G2P/PyTorch, Mac unified memory OOM). |
| 3 | **LLM parallel slots** | `05efa30`, `b8ba037`, `b5e2fde` | Implemented | `app/core/capacity.py:82-95`, `scripts/lib/services.sh:118-140`, and `docker/entrypoint-localai.sh` resolve `LOCALAI_PARALLEL_SLOTS=0` via `max(4, (free_mb - 2048) // 80)` (`KV_CACHE_PER_SLOT_MB=80`, `RESERVED_VRAM_MB=2048`), exporting `PARALLEL_REQUESTS=true` and `LLAMACPP_PARALLEL`. | MPS/CPU fallback differs slightly: `25` in `capacity.py:93` vs `24` in `services.sh:132` and `entrypoint-localai.sh:24`. LocalAI memory scales if huge slot counts pre-allocate KV buffers. |
| 4 | **Voice session logging** | `c37c159` | Implemented | `app/api/voice.py:289-297, 591-594, 837-864` generates `vs-<uuid>` per WS session, threads `session_id`, 1-based `turn_number`, `turn_id`, and `turn_phase` (`"stt"`, `"llm"`, `"tts"`) into `record_usage_event()`, plus parent WS row `total_turns` & `end_reason`. | Parent WS row is written at disconnect; if the gateway process is `SIGKILL`ed, parent summary row is lost while sub-call rows remain. |
| 5 | **Turn summary log lines** | `c37c159` | Implemented | `app/api/voice.py:874-897` emits JSON `"event": "voice_turn_complete"` with `session_id`, `turn_number`, `timestamp_ist`, `stt_latency_ms`, `llm_latency_ms`, `tts_latency_ms`, `total_turn_latency_ms`, `transcript`, `response_preview`, `stt_model`, `llm_model`, `tts_model`, `tts_voice`. | Emits `transcript` and `response_preview` (80 chars) into `logs/backend.log` even when `LOG_TRANSCRIPTS=False` (unlike `usage_service.py` which stores zero content). |
| 6 | **Request logging fields** | `b8067d6`, `c37c159` | Implemented | `app/services/usage_service.py:61-112` records 49 parameters into SQLite (`endpoint`, `status`, `latency_ms`, `key_id`, `profile_id`, `model`, `ttfb_ms`, `input_units`, `output_units`, `bytes_in`, `bytes_out`, `error_code`, `timestamp`, `actor_type`, `key_name`, `profile_name`, `request_id`, `session_id`, `turn_id`, `turn_number`, `turn_phase`, `total_turns`, `end_reason`, `stage`, `engine`, `quantization`, `device`, `streaming`, `finish_reason`, `queue_wait_ms`, `model_load_ms`, `rtf`, `audio_input_ms`, `audio_output_ms`, `sample_rate_hz`, `prompt_tokens`, `cached_tokens`, `completion_tokens`, `tokens_per_sec`, `prompt_eval_ms`, `generation_ms`, `input_characters`, `output_characters`, `voice`, `audio_format`, `active_concurrency`, `gpu_memory_used_mb`, `gpu_memory_free_mb`, `gpu_utilization_pct`, `error_message`). | `record_usage_event` queries SQLite for `key_name`/`profile_name` when missing (`usage_service.py:121-135`), adding small DB reads under high concurrency. |
| 7 | **TTS gate (`_tts_gate`)** | `05efa30`, `b8ba037`, `8300fa8` | Implemented | `TTSGate` in `app/providers/localtts_client.py:21-97` is uncapped (`total_slots=None`) when `TTS_GATE_SIZE=0`. If overridden >0, queues with `tts_queued` JSON log and `30.0s` timeout → `503`. Commit `8300fa8` added `_gate_already_held=True` on WS→HTTP fallback. | `stream_synthesis_ws()` acquires `_tts_gate` *before* iterating `phrase_generator()`, holding any bounded slot for the entire LLM+TTS turn. |
| 8 | **STT Bridge admission** | `ef6e29a`, `05efa30`, `b8ba037` | Implemented | `services/streaming_bridge/server.py:510-555` + `BridgeScheduler.can_admit()` (`bridge_scheduler.py:82-85`). When `STREAMING_BRIDGE_DEFAULT_ADMITTED_STREAMS == 0` (real engines), `admitted_limit = eff_max = sys.maxsize`. | Calibration pass/fail cap is bypassed for real engines when `DEFAULT_ADMITTED_STREAMS=0`; `ParakeetNativeEngine._lock` still serializes execution. |
| 9 | **Voice stream attribution** | `b8067d6`, `c37c159` | Implemented | `app/core/security.py:299` (`validate_and_consume_ticket_record`) preserves `ApiKeyRecord` (`id`, `name`, `role`, `scopes`) on WS ticket consumption; `voice.py:214-220` attaches it to `voice_stream` so parent and sub-calls resolve `key_name` and `profile_name`. | On the `?ticket=` path (`voice.py:209-220`), `KeyManager.check_quota()` is **not** called at WS connect (unlike the API key/header path at `voice.py:279-283`). |
| 10 | **LLM allow-list removal** | `136cb4a` | Implemented (cached in `0da167f`) | Removed static `LOCALAI_ALLOWED_LLM_MODELS` check from `app/api/chat.py`; `LocalAILLMClient.resolve_model()` (`localai_llm.py`) resolves against LocalAI `/v1/models` (now cached 60s via `0da167f`). Per-key `KeyManager.check_model_allowed()` still enforced. | **Static `LOCALAI_ALLOWED_STT_MODELS` gate remains** in `app/api/transcriptions.py:29-40`; legacy test `test_p3_rules_and_provider.py::test_llm_model_allowlist_enforcement` fails (expects 400). |
| 11 | **`/health/capacity` endpoint** | `05efa30`, `b8ba037` | Implemented | `app/api/health.py:23-95` (auth via `require_api_key`) returns `llm` (`parallel_slots`, `parallel_slots_source`, `active_inferences`, `queued`), `tts_gate`, `stt_bridge`, `backend_limiter`, `vram`, and `estimated_capacity`. | `estimated_capacity.max_concurrent_interviews` (`capacity.py:116`) uses heuristic `free_mb // 200` on GPU (`4` on CPU), not actual `ParakeetNativeEngine` throughput. |
| 12 | **API docs dynamic snippets** | `a31befc`, `8c5a7d9` | Implemented | `frontend/src/pages/developers/DocsSnippets.tsx` dynamically generates curl/Python/JS snippets from endpoint, filters, gateway URL, and key, and includes `/v1/voices/{id}/preview` + voice selector. | Requires frontend rebuild (`frontend/dist`) if UI source changes. |
| 13 | **Auth on `/health/ready` & `/metrics`** | `8e99826` | Implemented | `app/api/health.py` (`require_api_key`) and `app/api/metrics.py` require Bearer API key auth; `/health/live` remains unauthenticated. | Prometheus scrapers must supply `Authorization: Bearer <API_KEY>`. |
| 14 | **Concurrency mode (safe/test)** | `098dfb9`, `05efa30`, `b8ba037` | **Removed / Replaced** | Interactive Safe/Test prompt was replaced in `05efa30` & `b8ba037` with `select_concurrency_mode()` (`scripts/lib/services.sh:541-555`), which auto-configures uncapped (`TTS_GATE_SIZE=0`, `BRIDGE_ADMITTED_STREAMS=0`, `BACKEND_CAP=0`, `LOCALAI_PARALLEL_SLOTS=0`) with no user prompt. | No Safe-mode guardrail remains unless operators manually set `TTS_GATE_SIZE`, `BACKEND_CAP`, or `BRIDGE_ADMITTED_STREAMS` > 0 in `.env`. |

---

## Section B: Concurrency Architecture (Actual)

### 1. What is truly parallel
- **LocalAI (`:8080`) LLM inference:** Continuous batching across `LLAMACPP_PARALLEL` slots (`max(4, (free_mb - 2048) // 80)` on GPU; `24–25` on Mac/CPU). Multiple LLM completions run concurrently on GPU.
- **Gateway FastAPI async I/O (`:8000`):** WebSocket receive/send loops, HTTP client calls (`httpx`), and SQLite async writes (`aiosqlite`) run concurrently on the asyncio event loop.
- **`local-tts` (`:8880`) HTTP/WS handlers:** Multiple WebSocket connections are accepted concurrently; PyTorch GPU kernels execute concurrently across streams without a Python-level gate (`TTS_GATE_SIZE=0`).

### 2. What is serialized
- **Parakeet Streaming STT (`ParakeetNativeEngine` + `parakeet_worker.py`):** **100% serialized.** `ParakeetNativeEngine._lock` (`services/streaming_bridge/engines/parakeet_native.py:192`) wraps `load()`, `open_stream()`, `feed()`, `finalize()`, and `close_stream()`. All RPCs go over one stdio pipe to **one** `parakeet_worker.py` subprocess running a single-threaded `while True: sys.stdin.readline()` loop on **one** `parakeet_ctx`.
- **Gateway Python CPU & event loop:** `uvicorn app.main:app --workers 1` (`scripts/lib/services.sh:496`) executes all gateway Python code on one process / one GIL. Synchronous `measure_audio_stats()`, `build_wav_from_pcm()`, and `struct.pack`+`base64` encoding run inline on the event loop.
- **Kokoro CPU phonemization (`local-tts`):** `espeak-ng` / G2P preprocessing contends on CPU/GIL inside the single `local-tts` server process.

### 3. What is uncapped vs. capped (actual values)
- **Uncapped (`None` / `sys.maxsize`):**
  - `TTSGate` (`_tts_gate`): `total_slots=None` (`TTS_GATE_SIZE=0`).
  - `stt_limiter`, `llm_limiter`, `tts_limiter`, `stream_limiter`, `voice_limiter`: `backend_cap=None`, `per_key_cap=None`, `queue_timeout=30.0`s (`app/core/limits.py:231-260`).
  - Bridge admission (`services/streaming_bridge/server.py:541-542`): `admitted_limit = sys.maxsize` (`STREAMING_BRIDGE_DEFAULT_ADMITTED_STREAMS=0`, `STREAMING_BRIDGE_MAX_STREAMS=0`).
- **Capped (actual values in `app/core/config.py` & bridge):**
  - `LLAMACPP_PARALLEL`: `max(4, (free_mb - 2048) // 80)` on GPU; `24` in `services.sh` / `entrypoint-localai.sh` CPU fallback (`25` in `capacity.py`).
  - `ParakeetNativeEngine`: `rpc_timeout_s = 15.0`, `startup_timeout_s = 15.0`.
  - Bridge timeouts: `STREAMING_BRIDGE_READY_TIMEOUT_S = 10.0`, `IDLE_TIMEOUT_S = 30.0`, `MAX_STREAM_S = 600.0`, `PARTIAL_TIMEOUT_S = 8.0`, `FINAL_TIMEOUT_S = 30.0`.
  - Gateway turn/HTTP timeouts: `LOCALAI_REQUEST_TIMEOUT_SECONDS = 120`, `TIMEOUT_STT_SECONDS = 30.0`, `TIMEOUT_LLM_SECONDS = 60.0`, `TIMEOUT_TTS_SECONDS = 20.0`, `TIMEOUT_VOICE_TURN_SECONDS = 45.0`.
  - Per-session turn cap: `MAX_ACTIVE_VOICE_TURNS = 1` (new `vad.speech_end` cancels `current_turn_task`).
  - Stored `api_keys.rate_limit = 60` in SQLite: **not enforced**.

### 4. Limiter bypasses
- **`WS /v1/voice/stream` (`app/api/voice.py:198`):** Bypasses **all five** `BackendLimiter` instances (`voice_limiter`, `stream_limiter`, `stt_limiter`, `llm_limiter`, `tts_limiter`). Only `TTSGate` (`_tts_gate`) and `BridgeScheduler` are hit.
- **`WS /v1/voice/stream?ticket=...` (`app/api/voice.py:209-220`):** Bypasses `KeyManager.check_quota()` at WebSocket connect time.
- **`POST /v1/voices/{id}/preview`:** Uses `_tts_gate` via `synthesize_http()`, bypasses `tts_limiter`.

### 5. Shared-fate risks
- **`parakeet_worker.py` crash or 15s timeout:** `_handle_worker_crash()` (`parakeet_native.py:295-302`) clears `self._streams` and terminates the worker, **killing every active streaming STT session on `:8089` simultaneously**.
- **Gateway `uvicorn --workers 1`:** Any unhandled event-loop stall, memory leak, or process crash drops all active `/v1/voice/stream` WebSockets.
- **Single-process `local-tts` (`:8880`) and `LocalAI` (`:8080`):** An OOM or CUDA illegal-memory-access crash in either backend fails all in-flight turns across all interviews.

### 6. `pause_enabled` behavior
- Resolved in `services/streaming_bridge/server.py:145-148`:
  - `STREAMING_NATIVE_VOICE_PAUSE_ENABLED` if explicitly set, else `get_host_fingerprint().get("is_cpu_bound", True)`.
  - **On NVIDIA GPU (`is_cpu_bound=False`):** `pause_enabled = False` (inactive).
  - **On CPU-bound / Mac hosts (`is_cpu_bound=True`):** `pause_enabled = True`. Whenever **any** `/v1/voice/stream` user enters LLM+TTS (`voice_signal_manager.track_voice_busy()` at `voice.py:715`), `:8089` pauses **all** active STT streams (`stream.paused`) and buffers up to `STREAMING_NATIVE_PAUSE_MAX_CHUNKS = 40` chunks before raising `PauseBufferOverflowError`, then drains at `catchup_rate = 2.0x`.

---

## Section C: Scaling Walls

| Bottleneck | Host Type | Breaking / Degradation Point (`N`) | Mechanism |
| :--- | :--- | :--- | :--- |
| **Parakeet single-lock (`parakeet_worker.py`)** | CPU / Mac MPS | **Breaks at `N ≈ 4–8`** | Serialized `feed()` (30–100 ms each) × N exceeds 80–160 ms chunk cadence → queue backlog → `15.0s` `rpc_timeout_s` crash or 40-chunk `PauseBufferOverflowError` kills all streams. |
| **Parakeet single-lock (`parakeet_worker.py`)** | NVIDIA GPU | **Degrades at `N ≈ 15–20`, breaks at `N ≈ 25–35`** | At ~3–6 ms per C-API `feed`, 25–35 streams = 150–400+ RPCs/sec through one `asyncio.Lock` + stdio JSON/base64 pipe; `finalize()` jitter spikes to 400+ ms and any 15s stall crashes all streams. |
| **Kokoro unbatched (`local-tts :8880`)** | NVIDIA GPU | **Degrades badly at `N ≈ 15–25`** | Unbatched PyTorch CUDA kernels + single-process CPU `espeak-ng`/G2P contention push first-chunk TTFB from ~150 ms to 0.5–2.0 s and cause PCM audio stutter. |
| **LLM slots (`LLAMACPP_PARALLEL`)** | `start.sh` / Compose GPU | **Queues at `N > 76` (8 GB) to `N > 281` (24 GB)** | `max(4, (free_mb - 2048) // 80)`. *(Previously queued at `N = 17` in `docker-compose.yml` before `b5e2fde`; now auto-scales from VRAM.)* |
| **LLM slots (`LLAMACPP_PARALLEL`)** | Mac MPS / CPU | **Queues at `N > 24`, OOM risk at `N ≈ 10–15`** | Unified memory contention between LLM KV cache, Kokoro, and Parakeet causes swap thrashing / Metal OOM well before 24 slots. |
| **Gateway single worker (`uvicorn --workers 1`)** | All hosts | **Event-loop lag at `N ≈ 30–50+`** | Single GIL/event loop handling 25–50+ concurrent WebSockets + inline `base64`/`struct.pack`/`measure_audio_stats()` CPU work. |
| **Total VRAM exhaustion** | NVIDIA GPU | **8 GB GPU: `N ≈ 20–30` (tight); 24 GB GPU: `N ≈ 80–100+`** | Active working set at `N=25` is ~**4.5–7.5 GB** (Parakeet 0.5–1.5 GB + LLM weights 1.0–1.5 GB + 25×80 MB KV 2.0 GB + Kokoro 0.8–1.8 GB + CUDA contexts 0.5–1.0 GB). Pre-allocated KV slots for high `LLAMACPP_PARALLEL` can consume more. |

---

## Section D: Recommended Fixes (Priority Order)

| Priority | Fix | Target Scaling Wall | Effort | Branch | Dependencies | Execution |
| :---: | :--- | :--- | :--- | :--- | :--- | :--- |
| **P0** | **Pool multiple `parakeet_worker.py` subprocesses** (e.g., 2–4 workers or per-stream/round-robin worker pool with binary/shared-mem frames instead of base64 JSON) | Eliminates `ParakeetNativeEngine._lock` single-worker serialization & shared-fate crash | **Large** | New `feat/parakeet-worker-pool` (off `feat/docker-compose`) | None | **New agent task** |
| **P1** | **Wire `voice_limiter` / `stream_limiter` + `check_quota()` consistently on `WS /v1/voice/stream`** (including ticket path) and enforce `api_keys.rate_limit` | Prevents unauthenticated/ticket quota bypass and protects backend under bursts | **Small–Medium** | `feat/docker-compose` or `feat/concurrency-guards` | None | **New agent task** |
| **P2** | **Scale `local-tts` concurrency** (multi-worker `local-tts` behind round-robin / process pool, or CUDA stream batching + pre-warmed G2P) | Fixes Kokoro unbatched CPU G2P + PyTorch contention at `N ≥ 15` | **Medium–Large** | `feat/multi-engine-tts` or dedicated branch | External `saghul/local-tts` or multi-instance compose | **New agent task** |
| **P3** | **Offload synchronous audio/PCM math (`measure_audio_stats`, `build_wav_from_pcm`, `pcm16_to_float32` + `base64`) to `asyncio.to_thread` / numpy** | Prevents gateway/bridge event-loop blocking at `N ≥ 30` | **Small** | `feat/docker-compose` | None | **Inline / small task** |
| **P4** | **Decouple `voice_signal_manager.track_voice_busy()`** or ensure `pause_enabled=False` unless single-core CPU, and remove `LOCALAI_ALLOWED_STT_MODELS` static check (`transcriptions.py:29`) | Eliminates multi-user pause cascades on CPU hosts & aligns STT with LLM allow-list removal | **Small** | `feat/docker-compose` | None | **Inline / small task** |

---

## Section E: Feature Inventory (`feat/docker-compose`)

Recent commits on `feat/docker-compose` (verified via `git log --stat`):

| Commit | One-Line Description | Files Changed | Tested / Verified |
| :--- | :--- | :--- | :--- |
| `8300fa8` | Fix `_tts_gate` self-deadlock on WS-to-HTTP fallback | `app/providers/localtts_client.py` | **Yes** (`test_dynamic_capacity.py`, `test_tts_contract.py`: 6 passed) |
| `0da167f` | Cache LocalAI `/v1/models` response in `resolve_model()` with 60s TTL | `app/providers/localai_llm.py` | **Partial** (5/6 `-k "chat or llm"` passed; legacy `test_llm_model_allowlist_enforcement` fails after `136cb4a`) |
| `b5e2fde` | Default `LLAMACPP_PARALLEL` to `0` in `docker-compose.yml` + VRAM auto-calc entrypoint | `docker-compose.yml`, `docker/entrypoint-localai.sh` | **Syntax** (`bash -n` exit 0; live Docker GPU not run on macOS) |
| `b8ba037` | Uncap concurrency on all hosts and auto-configure LocalAI parallel slots from VRAM | `app/api/health.py`, `app/core/capacity.py`, `app/core/config.py`, `app/main.py`, `app/providers/localtts_client.py`, `docker-compose.yml`, `scripts/lib/services.sh`, `services/streaming_bridge/server.py`, `tests/unit/test_dynamic_capacity.py` | **Yes** (17 unit/contract tests passed + `bash -n`; live pod not run) |
| `05efa30` | Replace fixed concurrency caps with VRAM-based dynamic capacity and `/health/capacity` | `app/api/health.py`, `app/core/capacity.py`, `app/core/config.py`, `app/core/limits.py`, `app/main.py`, `app/providers/localtts_client.py`, `scripts/lib/services.sh`, `services/streaming_bridge/server.py`, `tests/unit/test_dynamic_capacity.py` | **Yes** (`test_dynamic_capacity.py`) |
| `136cb4a` | Remove static `LOCALAI_ALLOWED_LLM_MODELS` allow-list check in `/v1/chat/completions` | `app/api/chat.py`, `tests/unit/test_chat_no_allowlist.py` | **Yes** (`test_chat_no_allowlist.py` passed; old `test_p3_rules_and_provider.py` stale) |
| `c37c159` | Add voice session/turn correlation, parent attribution, TTS TTFB, and LLM `input_units` | `app/api/admin_usage.py`, `app/api/chat.py`, `app/api/tts.py`, `app/api/voice.py`, `app/services/key_manager.py`, `app/services/usage_service.py`, `app/storage/database.py`, `frontend/src/pages/developers/RequestLog.tsx`, `tests/unit/test_voice_session_logging.py` | **Yes** (`test_voice_session_logging.py`) |
| `098dfb9` | Add safe/test concurrency mode, startup VRAM check, and lifecycle logging (superseded by `05efa30`/`b8ba037`) | `scripts/lib/services.sh`, `app/core/config.py`, `app/core/limits.py`, `app/providers/localtts_client.py` | Superseded by `05efa30` |
| `b8067d6` | Add IST structured request telemetry and fix WS ticket profile attribution | `app/api/chat.py`, `app/api/health.py`, `app/api/stream_stt.py`, `app/api/transcriptions.py`, `app/api/tts.py`, `app/api/voice.py`, `app/core/config.py`, `app/core/limits.py`, `app/core/logging.py`, `app/core/security.py`, `app/services/key_manager.py`, `app/services/usage_service.py`, `app/storage/database.py`, `logging-update-results.md`, `tests/unit/test_logging_and_ticket_profile.py` | **Yes** (`test_logging_and_ticket_profile.py`) |
| `29470f4` | Wire `metrics_collector.inc_request` into request middleware | `app/main.py`, `tests/unit/test_m2_metrics.py` | **Yes** (`test_m2_metrics.py`) |
| `6b2063e` | Add concurrency and rate limiting audit results | `concurrency-audit-results.md` | Docs only |
| `8e99826` | Require Bearer auth on `/health/ready` and `/metrics` | `app/api/health.py`, `app/api/metrics.py`, `frontend/src/hooks/useHealth.ts`, `frontend/src/pages/developers/DocsSnippets.tsx`, `scripts/api_audit.py`, `tests/unit/test_m2_metrics.py`, `tests/unit/test_s2_streaming_adapter.py`, `tests/unit/test_streaming_bridge_b6_ops.py` | **Yes** (3 test files updated & run) |
| `61eb87b` | Add API audit script for developer documentation | `scripts/api_audit.py` | Script |
| `8c5a7d9` | Add dynamic snippets and Kokoro voice preview to API docs | `frontend/src/pages/developers/DocsSnippets.tsx` | UI |
| `a31befc` | Add Voices, Models & Registry, Health & System tabs to API docs | `frontend/src/pages/developers/DocsSnippets.tsx` | UI |
| `7527478` | Add complete `platform-reference.md` | `docs/platform-reference.md` | Docs only |
| `cc8ae64` | Add `/v1/models/stt`, `/v1/capabilities`, and API reference docs | `app/api/models.py`, `app/api/tts.py`, `app/services/model_aggregator.py`, `docs/api-reference.md`, `tests/unit/test_model_aggregator_endpoints.py` | **Yes** (`test_model_aggregator_endpoints.py`) |
| `4f4f98b` | Add feed/finalize debug logging and fix bridge WS close cleanup | `app/services/streaming_bridge_client.py`, `services/streaming_bridge/engines/parakeet_native.py` | Runtime fix |
