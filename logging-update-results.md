# Request Logging Update Results

> Updated on 2026-12-10 (branch `feat/docker-compose`)

## Field Comparison

| Target Field | Previously Logged? | Where | Added? |
|---|---|---|---|
| Timestamp (IST) | Yes (UTC epoch / UTC ISO) | `app/core/logging.py`, `usage_events.ts` | Yes (IST `Asia/Kolkata` ISO-8601 via `LOG_TIMEZONE`) |
| Request ID | Header/log only | `app/main.py` (`request_id_middleware`) | Yes (`request_id` in telemetry + `usage_events`) |
| Session ID | Voice DB only | `app/api/voice.py` | Yes (`session_id` schema/telemetry field) |
| Turn ID | Voice WS events only | `app/api/voice.py` | Yes (`turn_id` schema/telemetry field) |
| Stage | No | — | Yes (`STT` / `LLM` / `TTS` in routes + telemetry) |
| Engine | No | — | Yes (`parakeet.cpp` / `sherpa-onnx` / `whisper.cpp` / `llama.cpp` / `kokoro`) |
| Model | Yes | `usage_events.model` | Kept & wired across all stages |
| Quantization | No | — | Yes (`quantization` telemetry/DB field, nullable) |
| Device | No | — | Yes (`device` telemetry/DB field, nullable) |
| Endpoint | Yes | `usage.endpoint`, `usage_events.endpoint` | Kept |
| Streaming | No | — | Yes (`streaming` boolean/int in routes + telemetry) |
| HTTP Status | Yes | `usage.status`, `usage_events.status` | Kept |
| Finish Reason | No | — | Yes (`stop` / `error` in routes + telemetry) |
| Queue Wait (ms) | No (only timeout raised) | `app/core/limits.py` | Yes (`LimiterLease.queue_wait_ms` wired into routes) |
| Model Load (ms) | No | — | Yes (`model_load_ms` schema/telemetry field, nullable) |
| TTFB (ms) | Partial (`voice.py` only) | `usage_events.ttfb_ms` | Yes (wired for streaming LLM & streaming STT) |
| Latency (ms) | Yes | `usage.duration_ms`, `usage_events.latency_ms` | Kept |
| RTF | No | — | Yes (computed for STT & TTS in routes) |
| Audio Input (ms) | Seconds only (`audio_sec`) | `usage_events.input_units` | Yes (`audio_input_ms` in STT routes) |
| Audio Output (ms) | Seconds only (`audio_sec`) | `usage_events.output_units` | Yes (`audio_output_ms` in TTS route) |
| Sample Rate (Hz) | No | — | Yes (`16000` for STT, `24000` for TTS) |
| Prompt Tokens | No | — | Yes (`prompt_tokens` from non-streaming LLM usage) |
| Cached Tokens | No | — | Yes (`cached_tokens` schema/telemetry field, nullable) |
| Completion Tokens | Partial (`token_count` only) | `usage_events.output_units` | Yes (`completion_tokens` in LLM routes) |
| Tokens/sec | No | — | Yes (`tokens_per_sec` computed in `chat.py`) |
| Prompt Eval (ms) | No | — | Yes (`prompt_eval_ms` schema/telemetry field, nullable) |
| Generation (ms) | No | — | Yes (`generation_ms` schema/telemetry field, nullable) |
| Input Characters | No | — | Yes (`input_characters` in `tts.py`) |
| Output Characters | No | — | Yes (`output_characters` in `transcriptions.py` & `stream_stt.py`) |
| Voice | Path only (`/v1/text-to-speech/{voice}/stream`) | `tts.py` | Yes (`voice` in `tts.py` telemetry) |
| Audio Format | No | — | Yes (`pcm_s16le` in `tts.py` & `stream_stt.py`) |
| Bytes In | Partial | `usage_events.bytes_in` | Yes (wired in `tts.py`, `transcriptions.py`, `stream_stt.py`) |
| Bytes Out | Partial | `usage_events.bytes_out` | Yes (wired in `tts.py`, `chat.py`, `stream_stt.py`) |
| Active Concurrency | Internal only (`BackendLimiter`) | `app/core/limits.py` | Yes (`LimiterLease.active_concurrency` wired into routes) |
| GPU Memory Used (MB) | No | — | Optional `null` field + TODO (no `pynvml`) |
| GPU Memory Free (MB) | No | — | Optional `null` field + TODO (no `pynvml`) |
| GPU Utilization (%) | No | — | Optional `null` field + TODO (no `pynvml`) |
| Error Code | Partial | `usage_events.error_code` | Yes (wired on exceptions in routes) |
| Error Message | No | — | Yes (`error_message` on exceptions in routes) |

---

## Changes Made

- **`app/core/config.py`:** Added `LOG_TIMEZONE` setting defaulting to `"Asia/Kolkata"`.
- **`app/core/logging.py`:** Added `get_log_tz()`, `format_iso_timestamp()`, IST `RedactingFormatter.formatTime()`, and `log_request_telemetry()` emitting structured JSON (`REQUEST_TELEMETRY ...`) with IST timestamps.
- **`app/core/limits.py`:** Updated `BackendLimiter.acquire()` to measure `queue_wait_ms` and track `_active_total`, yielding `LimiterLease(queue_wait_ms, active_concurrency)`.
- **`app/storage/database.py`:** Added idempotent `ALTER TABLE usage_events ADD COLUMN ...` migrations for all new telemetry columns.
- **`app/services/usage_service.py`:** Extended `record_usage_event()` to persist the new telemetry columns and emit `log_request_telemetry()`, and updated `UsageService.get_requests_log()` `timestamp_iso` to use `format_iso_timestamp()` (IST) instead of `time.gmtime()` UTC. Kept `KeyManager.check_quota()` and `parse_time_window()` on epoch seconds internally.
- **`app/services/key_manager.py`:** Extended `KeyManager.log_usage()` to accept and forward `key_name`, `profile_name`, and `**telemetry`.
- **`app/core/security.py`, `app/api/health.py`, `app/api/stream_stt.py`, `app/api/voice.py`:** Preserved full `ApiKeyRecord` in WebSocket tickets and forwarded `key_name` / `profile_id`.
- **`app/api/chat.py`, `app/api/tts.py`, `app/api/transcriptions.py`, `app/api/stream_stt.py`:** Wired stage, engine, streaming, finish_reason, queue_wait_ms, active_concurrency, TTFB, RTF, sample_rate_hz, audio durations, character/token counts, bytes, and error fields.
- **`tests/unit/test_logging_and_ticket_profile.py`:** Added unit tests for IST formatting, telemetry fields, `LimiterLease`, ticket `ApiKeyRecord` preservation, and usage attribution.

---

## Profile Name Bug

- **Root Cause:** `POST /v1/auth/ticket` (`app/api/health.py`) previously used `Depends(require_api_key)`, which only returned a string (`record.name or record.role`), discarding `key_id`, `name`, and `profile_id`. In `app/api/stream_stt.py`, ticket auth then constructed a synthetic `ApiKeyRecord(id="ticket-admin" | f"ticket-{user}", ...)` and `KeyManager.log_usage()` did not pass `key_name` or `profile_id` to `record_usage_event()`. When `record_usage_event()` queried `api_keys` by synthetic `key_id`, no row matched, leaving `key_name` / `profile_name` as `NULL` (displayed as unattributed/system).
- **Fix:** `create_websocket_ticket()` now stores the authenticated `ApiKeyRecord` alongside the username, `POST /v1/auth/ticket` uses `Depends(get_authenticated_key)`, `stream_stt.py` (and `voice.py`) restore the full `ApiKeyRecord` via `validate_and_consume_ticket_record()`, and `KeyManager.log_usage()` passes `key_name=key_record.name` and `profile_id=key_record.profile_id` into `record_usage_event()`.

---

## Fields Not Added (with reason)

- **`gpu_memory_used_mb`, `gpu_memory_free_mb`, `gpu_utilization_pct`:** Emitted as `null` (`None`) with a `# TODO` in `app/core/logging.py` because `pynvml` is not installed in `pyproject.toml` and backend engines do not return per-request VRAM/utilization headers.
- **`prompt_eval_ms`, `generation_ms`, `cached_tokens`, `model_load_ms`, `quantization`, `device`:** Schema and telemetry fields are wired and nullable (`None`) because LocalAI/Kokoro/Parakeet responses do not currently expose those per-request timings/metadata fields.
