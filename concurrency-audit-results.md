# Concurrency & Rate Limiting Audit

> Audited on 2026-12-09 (branch `feat/docker-compose`)

## Summary

The gateway implements **per-key and global concurrency limiting** via `BackendLimiter` (`asyncio.Semaphore` + bounded wait timeout) and **24-hour rolling token/audio quotas** in `KeyManager.check_quota()`, alongside **bridge-level admission control** in `BridgeScheduler`. However, **per-minute request rate limiting (`rate_limit` RPM) is defined in the schema and DB but never enforced anywhere**, `WS /v1/voice/stream` bypasses `voice_limiter`, `app_error_handler` drops `Retry-After` headers on `503` responses, and `metrics_collector.inc_request()` is never wired into request middleware.

---

## What's Implemented

### Rate Limiting

- **No per-minute / token-bucket / sliding-window RPM limiter exists.**
  - `pyproject.toml` has no `slowapi`, `fastapi-limiter`, or `redis` dependency.
  - `app/storage/database.py:75-76,106-107`: `api_keys.rate_limit` (default `60`) and `dashboard_settings.default_rate_limit` (default `60`) are persisted in SQLite.
  - `app/core/security.py:19,184,214`: `ApiKeyRecord.rate_limit` is populated (`60` default, `1000` for panel admin session, `10000` for `ADMIN_API_KEY`).
  - `app/api/admin_keys.py:26,44,61,80,127,240`: Admin API exposes `rate_limit` and `default_rate_limit` CRUD, **but no middleware, dependency, or route ever enforces `rate_limit`**.
- **24-Hour Rolling Usage Quotas (enforced):**
  - `app/services/key_manager.py:803-849` (`KeyManager.check_quota`): Queries the `usage` table over a 24h window (`now - 86400.0`) for `max_daily_tokens` (`cost_type="tokens"`) and `max_daily_audio_seconds` (`cost_type="audio"`). Raises `AppError(status_code=429, code="QUOTA_EXCEEDED")` when exceeded. `admin` role keys are exempt.
  - Wired into: `app/api/chat.py:25`, `app/api/transcriptions.py:27`, `app/api/tts.py:69`, `app/api/stream_stt.py:207`, and `app/api/voice.py:280` (closes WS with code `4429`).

### Concurrency Controls

- **Gateway `BackendLimiter` (`app/core/limits.py:36-89`):**
  - Combines a per-key active counter (`_key_counts` protected by `asyncio.Lock`) with a global `asyncio.Semaphore(backend_cap)` and `asyncio.wait_for(..., timeout=queue_timeout)`.
  - Per-key overflow raises `ConcurrencyLimitExceededError` (`429 RATE_LIMIT_EXCEEDED`, `app/core/limits.py:13-19`).
  - Global semaphore wait timeout raises `BackendOverloadedError` (`503 SERVICE_UNAVAILABLE`, `app/core/limits.py:22-33`).
  - Five global instances are initialized with hardcoded values (`backend_cap=5, per_key_cap=5, queue_timeout=5.0`):
    - `stt_limiter` → `app/api/transcriptions.py:75-77` (`POST /v1/audio/transcriptions`)
    - `llm_limiter` → `app/api/chat.py:85-87` (`POST /v1/chat/completions`)
    - `tts_limiter` → `app/api/tts.py:82-84` (`POST /v1/text-to-speech/{voice_id}/stream` and `/stream`)
    - `stream_limiter` → `app/api/stream_stt.py:231-235` (`WS /v1/audio/transcriptions/stream`)
    - `voice_limiter` → `app/api/voice.py:181-185` (`POST /v1/voice/turn`)
- **TTS Serialization Gate (`app/providers/localtts_client.py:19`):**
  - `_tts_gate = asyncio.Semaphore(1)` serializes all Kokoro TTS synthesis calls to `:8880` to 1 concurrent request globally.
- **Streaming Bridge Admission (`services/streaming_bridge/scheduler/bridge_scheduler.py:82-84`):**
  - `BridgeScheduler.can_admit(admitted_limit, current_active)` caps active Parakeet streams at `min(admitted_limit, max_streams)`, where `admitted_limit` comes from host calibration or `settings.STREAMING_BRIDGE_DEFAULT_ADMITTED_STREAMS` (default `1`) and `max_streams` defaults to `5` (`STREAMING_BRIDGE_MAX_STREAMS`).
  - Exceeding admission rejects the WebSocket handshake with `BRIDGE_BUSY` and `retry_after_ms`.
- **Single-Worker Subprocess Lock (`services/streaming_bridge/engines/parakeet_native.py:191,350,373,396,419`):**
  - `ParakeetNativeEngine._lock` (`asyncio.Lock`) serializes all RPCs (`load`, `open_stream`, `feed`, `finalize`, `close_stream`) to the single `parakeet_worker` subprocess.

### Queue / Backpressure

- **Bounded Wait Queue in `BackendLimiter`:** Callers wait up to `queue_timeout=5.0`s on `asyncio.Semaphore.acquire()`; there is no explicit `asyncio.Queue` with max depth—excess callers pile onto `Semaphore` waiters until their 5s timeout fires.
- **Bridge Bounded Pause Buffer (`services/streaming_bridge/scheduler/bridge_scheduler.py:172-207`):**
  - During `voice_busy`, incoming PCM chunks are buffered up to `STREAMING_NATIVE_PAUSE_MAX_CHUNKS` (`40`). Overflow increments `overflow_count` and raises `PauseBufferOverflowError`, which closes the bridge WebSocket with `1013` (`BUFFER_OVERFLOW`).
- **Backend Timeouts:**
  - LocalAI LLM/STT: `LOCALAI_REQUEST_TIMEOUT_SECONDS = 120` (`app/core/config.py:30`, `app/providers/localai_llm.py:22`, `app/providers/localai_stt.py:18,170`).
  - Kokoro TTS: `httpx.Timeout(connect=15.0, read=120.0, write=15.0, pool=15.0)` (`app/providers/localtts_client.py:56`).
  - Streaming Bridge client: `open_timeout=5.0`, `timeout=15.0` (`app/services/streaming_bridge_client.py:298,351`).
  - Streaming Bridge server: `STREAMING_BRIDGE_IDLE_TIMEOUT_S = 30.0`, `STREAMING_BRIDGE_MAX_STREAM_S = 600.0`, `STREAMING_BRIDGE_READY_TIMEOUT_S = 10.0` (`app/core/config.py:109-111`).
- **No circuit breaker:** Neither `LocalAILLMClient`, `LocalAISTTClient`, `LocalTTSClient`, nor `streaming_bridge_client` implements fail-fast circuit breaking when a backend is degraded.
- **No container resource limits:** `docker-compose.yml` defines no CPU/memory limits, `deploy.replicas`, or Gunicorn/Uvicorn worker counts.

### Monitoring

- **Prometheus `/metrics` (`app/api/metrics.py:12-21`, `app/services/metrics.py:13-155`):**
  - Exposes `voice_agent_requests_total`, `voice_agent_active_streams{type="voice"|"stt"}`, `voice_agent_tokens_total`, `voice_agent_audio_seconds_total`, `voice_agent_stt_fallbacks_total`, and `voice_agent_turn_latency_seconds`.
  - **Gap:** `metrics_collector.inc_request()` (`app/services/metrics.py:35`) is **never called** anywhere in `app/` (neither in `app/main.py` `request_id_middleware` nor in routers), so `voice_agent_requests_total` stays at `0` at runtime.
  - **Gap:** No metrics exist for `BackendLimiter` queue depth, semaphore occupancy, `429` rate-limit rejections, or `503` overload rejections.
- **Readiness (`/health/ready`):** Reports backend reachability and bridge `active_streams` / `max_streams` (`app/api/health.py:100-104`), but does not reflect gateway limiter saturation.

---

## What's Missing (Ranked by Risk)

1. **HIGH — `rate_limit` (RPM) is completely unenforced:** API keys and dashboard settings configure `rate_limit` (requests/minute), but no sliding-window or token-bucket check runs on any endpoint. A key with `max_concurrent=5` can flood short requests without hitting its RPM cap.
2. **HIGH — `WS /v1/voice/stream` bypasses `voice_limiter`:** `POST /v1/voice/turn` acquires `voice_limiter`, and `WS /v1/audio/transcriptions/stream` acquires `stream_limiter`, but `WS /v1/voice/stream` (`app/api/voice.py:198+`) never acquires `voice_limiter` or enforces `MAX_ACTIVE_VOICE_TURNS`.
3. **MEDIUM — `Retry-After` header is dropped on `503`:** `BackendOverloadedError` sets `self.headers = {"Retry-After": "5"}` (`app/core/limits.py:33`), but `app_error_handler` (`app/core/errors.py:131-140`) does not pass `headers=getattr(exc, "headers", None)` to `JSONResponse`.
4. **MEDIUM — Dead/unwired config settings:**
   - `settings.MAX_ACTIVE_VOICE_TURNS` (`app/core/config.py:192`) is never referenced anywhere.
   - `settings.MAX_ACTIVE_STT_STREAMS` (`app/core/config.py:86`, mutable via `PUT /v1/admin/settings/stt`) is never wired into `stream_limiter.backend_cap` (which stays hardcoded at `5`).
   - All five `BackendLimiter` instances hardcode `backend_cap=5, per_key_cap=5, queue_timeout=5.0` instead of reading `settings`.
5. **MEDIUM — `POST /v1/voices/{id}/preview` bypasses `tts_limiter`:** `app/api/tts.py:192-215` calls `tts_client.synthesize_http()` directly without acquiring `tts_limiter` (though it still hits `_tts_gate`).
6. **LOW — Unbounded `asyncio.Semaphore` waiter pileup & missing circuit breakers:** Under sustained overload, callers wait up to `5.0s` each with no max-waiters cap and no fail-fast circuit breaker when LocalAI/Kokoro/Bridge is down.
7. **LOW — `voice_agent_requests_total` is dead:** `metrics_collector.inc_request()` is never invoked in middleware, and limiter rejection/wait metrics are absent.

---

## Recommendations (Priority Order)

1. **Enforce `ApiKeyRecord.rate_limit` (RPM):** Add an in-memory sliding-window or token-bucket `RateLimiter` in `app/core/limits.py` keyed by `key.id` (checking `key.rate_limit` per 60s) and invoke it in `require_api_key` / `require_scope` or a shared dependency, raising `429 RATE_LIMIT_EXCEEDED` with `Retry-After`.
2. **Wire `voice_limiter` into `WS /v1/voice/stream` and `tts_limiter` into `/v1/voices/{id}/preview`:** Reject excess `WS /v1/voice/stream` connections before `websocket.accept()` (or close cleanly with `4429`/`1013`) so concurrent voice sessions cannot bypass `BackendLimiter`.
3. **Forward `exc.headers` in `app_error_handler` (`app/core/errors.py:131`):** Pass `headers=getattr(exc, "headers", None)` to `JSONResponse` so `503 SERVICE_UNAVAILABLE` actually sends `Retry-After: 5`.
4. **Wire `BackendLimiter` caps/timeouts to `app/core/config.py`:** Replace hardcoded `5` / `5.0` in `app/core/limits.py` with `settings` values (including `MAX_ACTIVE_STT_STREAMS` and `MAX_ACTIVE_VOICE_TURNS`).
5. **Wire `metrics_collector.inc_request()` and limiter metrics:** Call `metrics_collector.inc_request(request.url.path, response.status_code)` in `app/main.py` `request_id_middleware`, and add counters for `429`/`503` rejections and active limiter slots.

---

## File Reference

| File Path | Relevance to Audit |
|-----------|--------------------|
| `app/core/limits.py` | `BackendLimiter` (`asyncio.Semaphore` + per-key `_key_counts` + `5.0s` wait), `ConcurrencyLimitExceededError` (429), `BackendOverloadedError` (503) |
| `app/core/errors.py` | `AppError` hierarchy & `app_error_handler` (omits `exc.headers` on `JSONResponse`) |
| `app/core/security.py` | `ApiKeyRecord` (`rate_limit`, `max_concurrent`, daily quotas); auth dependencies without RPM enforcement |
| `app/core/config.py` | `MAX_ACTIVE_STT_STREAMS`, `MAX_ACTIVE_VOICE_TURNS`, `STREAMING_BRIDGE_*` limits/timeouts, `TIMEOUT_*` |
| `app/services/key_manager.py` | `check_quota()` (24h token/audio enforcement); DB CRUD for `rate_limit` & `max_concurrent` |
| `app/services/metrics.py` | `MetricsCollector` Prometheus exporter (`inc_request` defined but unused in app) |
| `app/api/metrics.py` | `GET /metrics` (now requires `require_api_key`) |
| `app/api/chat.py` | Uses `KeyManager.check_quota` + `llm_limiter.acquire` |
| `app/api/transcriptions.py` | Uses `KeyManager.check_quota` + `stt_limiter.acquire` |
| `app/api/tts.py` | `/stream` uses `check_quota` + `tts_limiter.acquire`; `/preview` skips `tts_limiter` |
| `app/api/stream_stt.py` | Uses `check_quota` + `stream_limiter.acquire` + `metrics_collector` stream gauge |
| `app/api/voice.py` | `/turn` uses `voice_limiter`; `/stream` uses `check_quota` + gauge but skips `voice_limiter` |
| `app/api/admin_keys.py` | Exposes `rate_limit`, `max_concurrent`, `default_rate_limit`, `default_max_concurrent` |
| `app/providers/localtts_client.py` | Global `_tts_gate = asyncio.Semaphore(1)` serializing Kokoro synthesis |
| `app/providers/localai_llm.py` | `httpx.AsyncClient` timeouts (`2.0s` probe, `120s` inference); no circuit breaker |
| `app/providers/localai_stt.py` | `httpx.AsyncClient` timeouts (`>=120s` transcription); no circuit breaker |
| `app/main.py` | `request_id_middleware`, `app_error_handler`, router registration (no rate-limit middleware) |
| `services/streaming_bridge/scheduler/bridge_scheduler.py` | `can_admit()` stream admission cap + bounded `PauseBufferOverflowError` |
| `services/streaming_bridge/engines/parakeet_native.py` | Single `asyncio.Lock` serializing `parakeet_worker` RPCs |
| `app/storage/database.py` | `api_keys` and `dashboard_settings` columns for `rate_limit` / `max_concurrent` |
| `docker-compose.yml` | Service topology; no CPU/memory limits or replica caps |
| `tests/unit/test_p2_keys_and_limits.py` | Unit tests for `BackendLimiter` (429 & 503) |
| `tests/unit/test_m2_quotas.py` | Unit tests for `KeyManager.check_quota()` |
