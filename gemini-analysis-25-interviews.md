# System Behavior Analysis: 25+ Concurrent Interviews (`/v1/voice/stream`)

> **Scope & Basis:** Read-only architectural analysis grounded in the actual codebase on branch `feat/docker-compose` (commit `b8ba037`).  
> **Note on Context Document:** `voice-platform-system-blueprint.md` was not present in the workspace, so all findings below are verified directly against the source files in `app/`, `services/streaming_bridge/`, `scripts/lib/services.sh`, `docker-compose.yml`, and `.env`.

---

## Executive Summary & Component Table

When 25 users simultaneously connect to `ws://<host>:8000/v1/voice/stream` and speak at the same time:
- **Gateway (`:8000`)** accepts all 25 WebSockets with **no software concurrency cap** (`voice_limiter` is not acquired by `voice_stream()`, and all `BackendLimiter` instances default to uncapped).
- **STT Bridge (`:8089`)** admits all 25 streams (`admitted_limit = sys.maxsize`), **but `ParakeetNativeEngine` serializes every `open_stream`, `feed`, and `finalize` call through a single `asyncio.Lock` and a single-threaded `parakeet_worker.py` stdio JSON-RPC subprocess**. This is the **#1 bottleneck and shared-fate failure point**.
- **LocalAI (`:8080`)** auto-configures `LLAMACPP_PARALLEL` from free VRAM (`max(4, (free_mb - 2048) // 80)`), giving **76–280+ slots on 8–24 GB GPUs** (24–25 on Mac MPS/CPU bash/Python fallback; `16` default in `docker-compose.yml` if `LOCALAI_PARALLEL_SLOTS` is unset).
- **local-tts (`:8880`)** has **`_tts_gate` uncapped by default (`TTS_GATE_SIZE=0`)**, so all 25 WebSocket syntheses hit the single-process Kokoro-82M server concurrently, contending on CPU phonemization (`espeak-ng` / G2P) and unbatched PyTorch inference.

| Component | Port | Process Model | Concurrency Control (Default) | Bottleneck / Contention Behavior at 25 Concurrent |
| :--- | :---: | :--- | :--- | :--- |
| **FastAPI Gateway** | `:8000` | Single process (`uvicorn --workers 1`) | `voice_limiter` **not called** on `/v1/voice/stream`; `BackendLimiter` uncapped (`None`) | Single Python asyncio event loop; CPU-bound audio/base64 work stalls all 25 WS tasks |
| **Streaming Bridge** | `:8089` | Single process (`services.streaming_bridge.server`) | `admitted_streams = sys.maxsize`, `max_streams = sys.maxsize` | Admits all 25 WS; on CPU hosts `pause_enabled=True` pauses other streams during any `voice_busy` |
| **Parakeet Worker** | stdio | **1 subprocess** (`parakeet_worker.py`), **1 `parakeet_ctx`** | **Single `asyncio.Lock` (`self._lock`)** + synchronous `stdin.readline()` loop | **Strictly serialized (1 call at a time)**; `15.0s` `rpc_timeout_s` crash kills all 25 streams |
| **LocalAI (llama.cpp)** | `:8080` | Single service, continuous batching | `PARALLEL_REQUESTS=true`, `LLAMACPP_PARALLEL = max(4, (free_mb - 2048) // 80)` | Parallel slots ≥ 25 on ≥8 GB GPU (queues 17–25 if `docker-compose.yml` default `16` is used) |
| **local-tts (Kokoro)** | `:8880` | Single process (`local-tts server`, Kokoro-82M only) | `_tts_gate` **uncapped** (`TTS_GATE_SIZE=0` → `None`) | Unbatched PyTorch + CPU `espeak-ng`/G2P contention across 25 concurrent WS connections |

---

## 1. Connection Phase

### What happens when 25 WebSocket connections arrive simultaneously?
1. **Single-worker accept:** `scripts/lib/services.sh` (`lines 493-496`) launches the gateway with `uvicorn app.main:app --workers 1`. All 25 WebSocket handshakes land on one asyncio event loop in `voice_stream()` (`app/api/voice.py:198`).
2. **Auth (`app/api/voice.py:209-268`):**
   - **Ticket path (`?ticket=...`):** Calls `validate_and_consume_ticket_record(ticket)` (single-use in-memory lookup). Invalid/expired tickets close with `4401`.
   - **API key / session path:** Checks `Authorization: Bearer`, `xi-api-key`, `?api_key=`, or `admin_session` cookie via `KeyManager.authenticate()` / `verify_api_key()`.
3. **Scope check (`app/api/voice.py:270-276`):** Non-admin keys must have `"voice"` or `"voice_stream"` in `key_record.scopes` (else closes `4403`).
4. **Quota check (`app/api/voice.py:279-283`):** Calls `await KeyManager.check_quota(key_record, cost_type="audio")` **only on the non-ticket path** (closes `4429` if exceeded). Connections using `?ticket=` bypass `check_quota()` at WebSocket connect time.
5. **Rate limiting:** `api_keys.rate_limit` (default `60`) is stored in SQLite (`app/storage/database.py:75`, `app/core/security.py:19`), **but no runtime per-minute rate limiter is enforced anywhere in `app/`**.
6. **Concurrency semaphores:** `voice_limiter` (`app/core/limits.py:255`) is **not** acquired by `voice_stream()` (it is only acquired by `POST /v1/voice/turn` at `app/api/voice.py:179`). Even if it were, `BackendLimiter` defaults to `backend_cap=None, per_key_cap=None` (`app/core/capacity.py:111-113`).
7. **Session setup (`app/api/voice.py:287-337`):** All 25 sockets call `await websocket.accept()`, create `vs-<uuid>` rows in SQLite (`SessionRepository.get_or_create_session`), increment `metrics_collector.inc_active_streams("voice")`, and receive `SessionCreatedEvent`. If `vad_engine == "server_silero"`, each connection initializes a `ServerVAD()` instance.

**Does anything reject or queue?** No. Unless a client fails auth (`4401`), scope (`4403`), or non-ticket quota (`4429`), all 25 connections are accepted immediately without queuing.

---

## 2. STT Phase (All 25 Users Speaking)

### How 25 audio streams reach Parakeet
- When `get_stt_kind(agent)` (`app/api/voice.py:352-370`) resolves to `"streaming"` (requires `STT_STREAM_ENABLED=True`, a Parakeet-eligible model, and `STREAMING_BRIDGE_ENABLED=true`—note that `.env` has `STREAMING_BRIDGE_ENABLED=false`, which `scripts/lib/services.sh:397` overrides to `"true"` when launching the bridge):
  - On `vad.speech_start`, each session creates an `asyncio.Queue` (`stream_feed_queue`) and spawns `_run_stt_stream()` → `streaming_stt_client.stream()` (`app/providers/streaming_stt_client.py:228`) → `stream_via_bridge()` (`app/services/streaming_bridge_client.py:294`).
  - Note: `stream_limiter` (`app/core/limits.py:249`) is acquired by `/v1/audio/transcriptions/stream` (`app/api/stream_stt.py:254`), **not** by `/v1/voice/stream`.
  - Each session opens its own WebSocket to `ws://127.0.0.1:8089/ws` and sends `stream.start` (`pcm_s16le`, `16000 Hz`, mono).

### Admission control behavior on `:8089`
- In `services/streaming_bridge/server.py:510-555`:
  - `STREAMING_BRIDGE_DEFAULT_ADMITTED_STREAMS=0` and `STREAMING_BRIDGE_MAX_STREAMS=0` (`app/core/config.py:103-110`) resolve via `resolve_runtime_capacity()` (`app/core/capacity.py:100-110`) to `sys.maxsize`.
  - For real engines (`not is_fake_test_engine`), `server.py:541-542` sets `admitted_limit = eff_max = sys.maxsize`, bypassing any lower calibration cap. `BridgeScheduler.can_admit(admitted_limit, current_active)` returns `True` for all 25 streams.
- **Voice-turn protection (`pause_enabled`):** `server.py:145-148` sets `pause_enabled = False` on GPU (`is_cpu_bound=False`) and `True` on CPU-bound hosts (`is_cpu_bound=True`). On CPU-bound hosts, as soon as **any 1 user** enters LLM+TTS (`voice_signal_manager.track_voice_busy()` at `app/api/voice.py:715`), all other active STT streams receive `stream.paused` and buffer up to `STREAMING_NATIVE_PAUSE_MAX_CHUNKS=40` chunks before raising `PauseBufferOverflowError`.

### Why Parakeet serializes all 25 streams
`ParakeetNativeEngine` (`services/streaming_bridge/engines/parakeet_native.py:192, 373-450`) runs **one** subprocess (`parakeet_worker.py`) holding **one** `parakeet_ctx`:
- Every `open_stream()`, `feed()`, `finalize()`, and `close_stream()` acquires the **same `asyncio.Lock` (`self._lock`)**.
- Inside `parakeet_worker.py` (`lines 204-268`), a **single-threaded synchronous loop** (`while True: line = sys.stdin.readline()`) decodes base64 float32 PCM and calls `libparakeet.so` sequentially.
- On the gateway/bridge side, each `feed()` converts `pcm16` → `float32` → `struct.pack` → `base64` → JSON over stdio.
- At 25 concurrent speakers sending 80–160 ms chunks, that is **~155–310 serialized RPC calls/sec** through one lock and one pipe.

### Estimated STT latency (solo vs 25-concurrent)
- **Solo (GPU):** `open_stream` < 10 ms; per-chunk `feed` ~2–5 ms; partial latency ~100–200 ms; `finalize` after speech end ~30–80 ms.
- **25 concurrent (GPU):** Every chunk waits behind up to 24 other `feed`/`finalize` calls in `self._lock`. At ~3–6 ms per C-API `feed`, queue wait is ~75–150 ms per chunk, and `finalize` at end-of-speech experiences ~150–400 ms jitter.
- **25 concurrent (CPU/MPS):** Per-feed CPU decode (30–100+ ms) × 25 = 0.75–2.5 s+ per chunk cycle; the queue falls behind real time, hits `rpc_timeout_s = 15.0s` (`parakeet_native.py:176`) or `stop_event.wait(timeout=15.0)` (`streaming_bridge_client.py:435`), and triggers `_handle_worker_crash()` (`parakeet_native.py:295-302`), which **kills all 25 active streams at once**.

---

## 3. LLM Phase (All 25 Transcripts Ready)

### Parallel inference slots & code formula
In `app/core/capacity.py:14-15, 81-94` (and mirrored in `scripts/lib/services.sh:118-140`):
```python
KV_CACHE_PER_SLOT_MB = 80
RESERVED_VRAM_MB = 2048

# When LOCALAI_PARALLEL_SLOTS == 0 (default):
available_for_slots = max(0, free_mb - RESERVED_VRAM_MB)
parallel_slots = max(4, available_for_slots // KV_CACHE_PER_SLOT_MB)
```
- **24 GB free VRAM (e.g., A40/A100/3090):** `(24576 - 2048) // 80 = 281` slots.
- **16 GB free VRAM:** `(16384 - 2048) // 80 = 179` slots.
- **8 GB free VRAM:** `(8192 - 2048) // 80 = 76` slots.
- **Mac MPS / CPU fallback:** `capacity.py:93` yields `max(4, (4096 - 2048) // 80) = 25` slots; `scripts/lib/services.sh` bash fallback sets `parallel_slots=24`; `docker-compose.yml:12` defaults `LLAMACPP_PARALLEL=${LOCALAI_PARALLEL_SLOTS:-16}`.
- LocalAI receives `PARALLEL_REQUESTS=true` and `LLAMACPP_PARALLEL=<N>`.

### What happens when 25 requests hit llama.cpp simultaneously?
1. `process_turn()` (`app/api/voice.py:719`) calls `orchestrator.llm.stream_tokens()` (`app/providers/localai_llm.py:101`). (`llm_limiter` is **not** acquired in `voice_stream()`.)
2. **Per-turn overhead:** `LocalAILLMClient.resolve_model()` (`localai_llm.py:24-49`) executes `GET http://127.0.0.1:8080/v1/models` (2 s timeout) on **every turn** before `POST /v1/chat/completions` (`stream=True`, `LOCALAI_REQUEST_TIMEOUT_SECONDS = 120` s).
3. **Slot admission:**
   - Via `start.sh` / `services.sh` on ≥8 GB GPU (`76–281` slots): all 25 requests enter llama.cpp continuous batching immediately.
   - Via `docker-compose.yml` without `LOCALAI_PARALLEL_SLOTS` set (`LLAMACPP_PARALLEL=16`): 16 requests run, **9 queue** inside LocalAI until slots free.
4. **Compute behavior:** llama.cpp schedules prompt evaluation and token generation across the active slots. Aggregate throughput rises, but shared GPU HBM bandwidth lowers per-request token/s.

### Estimated LLM latency (solo vs 25-concurrent, `llama-3.2-1b-instruct` Q4 on GPU)
- **Solo:** TTFT ~50–120 ms; decode ~80–150 tok/s (~0.3–0.6 s for a 50-token reply).
- **25 concurrent:** Prompt-eval contention raises TTFT to ~250–800 ms; per-slot decode drops to ~15–35 tok/s (~1.5–3.5 s for 50 tokens). Well within the `120 s` HTTP timeout.

---

## 4. TTS Phase (All 25 LLM Responses Generating)

### Concurrency control on TTS
- `tts_limiter` (`app/core/limits.py:243`) is **not** acquired by `/v1/voice/stream`.
- `stream_synthesis_ws()` (`app/providers/localtts_client.py:183-191`) acquires `_tts_gate` (`TTSGate`). With `TTS_GATE_SIZE=0` (default), `_tts_gate` is **uncapped** (`total_slots=None`, `_semaphore=None`).
- *(Design quirk if overridden: `stream_synthesis_ws()` holds `_tts_gate` for the entire LLM stream + TTS duration, and its error fallback calls `synthesize_http()` which re-acquires `_tts_gate`, risking self-deadlock if `TTS_GATE_SIZE` is set to a small integer.)*

### How Kokoro (`local-tts` on `:8880`) handles 25 simultaneous requests
- `scripts/lib/services.sh:259-265` runs **one** `local-tts server` process with `--disable-pocket --disable-kitten --disable-qwen` (Kokoro-82M only, ~350 MB weights).
- All 25 turns open concurrent WebSockets to `ws://127.0.0.1:8880/v1/text-to-speech/{voice_id}/stream-input?model_id=kokoro`, feeding sentence chunks from `TextChunker` (`VOICE_TEXT_CHUNK_MAX_CHARS=250`, `VOICE_TEXT_CHUNK_MAX_WAIT_MS=500`).
- `local-tts` does not batch across independent WebSocket streams: 25 concurrent syntheses contend on **CPU phonemization (`espeak-ng` / Python G2P)** and **unbatched PyTorch CUDA kernel launches**.

### Estimated TTS latency (solo vs 25-concurrent)
- **Solo (GPU):** First-chunk TTFB ~120–250 ms after the first sentence chunk arrives; RTF ~0.05–0.15.
- **25 concurrent (GPU):** First-chunk TTFB degrades to ~500 ms–2.0 s; per-stream RTF approaches ~0.4–1.2x, producing occasional inter-chunk pauses during playback.

### Is TTS the bottleneck?
**No longer the primary software bottleneck** (since `_tts_gate` was uncapped from `Semaphore(1)` to `None`). However, it is the **secondary hardware/CPU bottleneck** behind `ParakeetNativeEngine`'s single-process serialization, because 25 unbatched Kokoro syntheses heavily contend on CPU G2P and PyTorch GPU scheduling.

---

## 5. Subsequent Turns

- **Do all 25 stay synchronized?** **No.** Turn 1 is a worst-case thundering herd because all 25 users connect and speak together. Over Turns 2–3, three natural sources of jitter desynchronize them:
  1. FIFO serialization of `finalize()` in `ParakeetNativeEngine._lock`,
  2. Varying LLM output lengths (e.g., 15 vs 80 tokens),
  3. Varying user speech durations and think times.
- **Steady-state contention (Turns 2–3+):** At any given instant, roughly ~8–12 users are in STT, ~4–6 in LLM, and ~4–6 in TTS. GPU/CPU contention smooths out significantly compared to Turn 1, **except** on CPU-bound hosts where `pause_enabled=True` causes any active LLM/TTS turn to pause all concurrent speakers.

---

## 6. Breaking Points

### What breaks first and at what N?
1. **`ParakeetNativeEngine` + `parakeet_worker.py` single-lock stdio worker (FIRST to break):**
   - **CPU/MPS hosts:** Breaks at **~4–8 concurrent streams** when serialized `feed` time exceeds chunk cadence, hitting `rpc_timeout_s = 15.0s` or `PauseBufferOverflowError` (40 chunks).
   - **GPU hosts:** Handles ~20–30 concurrent streams if per-feed C-API latency stays <5 ms, but queue wait grows linearly with `N`. Any single `15.0s` timeout triggers `_handle_worker_crash()`, **dropping all active STT streams simultaneously**.
2. **LocalAI `LLAMACPP_PARALLEL` (if `docker-compose.yml` default is used):**
   - With `docker-compose.yml`'s fallback `16`, requests **17–25 queue** inside LocalAI. On Mac MPS (`24/25` slots), 25 concurrent slots risk unified-memory exhaustion/OOM.
3. **Single-process `local-tts` + `uvicorn --workers 1` Gateway:**
   - Around **15–25+ simultaneous TTS bursts**, unbatched PyTorch + `espeak-ng`/GIL contention causes audible PCM chunk gaps and event-loop jitter.

### Total VRAM estimate at 25 concurrent (GPU pod)
- **Parakeet (`parakeet_ctx`):** ~0.5–1.5 GB (shared model + 25 lightweight stream caches).
- **LocalAI (`llama-3.2-1b-instruct` Q4):** ~1.0–1.5 GB weights + `25 × 80 MB` ≈ ~2.0 GB active KV cache (note: llama.cpp may pre-allocate memory for all `LLAMACPP_PARALLEL` slots at startup).
- **Kokoro-82M (`local-tts`):** ~0.35 GB weights + ~0.5–1.5 GB PyTorch CUDA workspace under 25 concurrent requests.
- **CUDA contexts (3 processes):** ~0.5–1.0 GB.
- **Total active working set:** **~4.5–7.5 GB VRAM** (comfortably fits on 24 GB+ GPUs like A40/A100; tight on 8 GB GPUs if many parallel KV slots are pre-allocated).

---

## 7. What Each User Experiences

- **Actual user experience at 25 concurrent (GPU):**
  - **Turn 1 (synchronized burst):** Noticeable **1.5–4.5 s** response latency (vs ~0.6–1.2 s solo) and occasional initial TTS audio stutter while Kokoro handles 25 unbatched streams.
  - **Turns 2+ (steady state):** Improves to **~1.0–2.5 s** turn latency with clean 24 kHz PCM playback.
  - **Failure mode:** If `parakeet_worker.py` hits a `15.0s` RPC timeout or crashes, **all 25 users experience an abrupt STT failure simultaneously**.
- **Is "ALL USERS GET SAME EXPERIENCE" true?** **No.**
  1. **FIFO lock ordering:** In `ParakeetNativeEngine._lock`, User #25 waits behind Users #1–#24 on every `feed` and `finalize`.
  2. **Variable LLM lengths / slot queuing:** Users with shorter responses finish sooner; under `docker-compose.yml`'s `16`-slot default, Users #17–#25 wait in queue behind #1–#16.
  3. **CPU-host pause asymmetry:** When `pause_enabled=True`, whichever user hits LLM/TTS first pauses the other 24 speakers.
  4. **Shared-fate single processes:** One `uvicorn --workers 1` gateway and one `parakeet_worker.py` mean one heavy synchronous operation or worker crash degrades or drops all 25 sessions together.
