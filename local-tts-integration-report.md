# local-tts Integration Report

> Investigated on 2026-12-11 (branch `feat/docker-compose`, read-only)  
> Note: `local-tts` (`https://github.com/saghul/local-tts`) is cloned externally on deployment pods (`../local-tts`) and is not present in this repository on macOS; `local-tts` engine details below combine observed gateway/Docker/script wiring with `github.com/saghul/local-tts` documentation.

---

## Summary

- **`local-tts` (`saghul/local-tts`) supports 4 engines** (`kokoro`, `pocket`, `kitten`, `qwen`), **but our deployment explicitly disables the other 3** via `--disable-pocket --disable-kitten --disable-qwen` in both `docker-compose.yml` and `scripts/lib/services.sh`.
- **Kokoro-only enforcement is hardcoded across 4 gateway layers**: `app/api/tts.py`, `app/providers/localtts_client.py`, `app/services/model_registry.py`, and `app/api/gallery.py` all reject or filter out any TTS model whose ID does not contain `"kokoro"`.
- **Voices are dynamic-first with hardcoded Kokoro fallbacks**: `LocalTTSClient.list_voices()` queries `GET http://127.0.0.1:8880/v1/voices?model_id=...` (falling back to `/v1/audio/voices` and then a hardcoded 10-voice Kokoro catalog), while `app/api/tts.py` also falls back to `af_heart` if empty, and `TTSPlayground.tsx` hardcodes `af_heart` as fallback/initial state.

---

## Current Configuration

### `docker-compose.yml` (`kokoro-tts` service)
- **Build:** `docker/Dockerfile.tts` (`COPY local-tts/ /app/local-tts/`, `uv sync` with optional `TTS_EXTRA`)
- **Command:**
  ```text
  local-tts server --host 0.0.0.0 --port 8880 --disable-pocket --disable-kitten --disable-qwen
  ```
- **Volumes:** `./models:/app/models` (note: Hugging Face weights default to `~/.cache/huggingface` inside the container unless overridden)
- **Port:** `8880` (internal `voice-net`, healthcheck `curl -f http://127.0.0.1:8880/v1/models`)
- **Gateway env (`docker-compose.yml`):** `LOCAL_TTS_HTTP_BASE_URL=http://kokoro-tts:8880`, `LOCAL_TTS_WS_BASE_URL=ws://kokoro-tts:8880`

### Local / Pod Startup (`scripts/lib/services.sh:147-243`, `scripts/lib/install.sh:530-651`)
- **Command:** `local-tts server --host 127.0.0.1 --port ${TTS_PORT} --disable-pocket --disable-kitten --disable-qwen`
- **Env:** `TTS_PORT=8880`, `PHONEMIZER_ESPEAK_LIBRARY=/usr/lib/x86_64-linux-gnu/libespeak-ng.so.1`, `HF_HUB_ENABLE_HF_TRANSFER=0`
- **Gateway Config (`app/core/config.py:35-40`):** `TTS_PORT=8880`, `LOCAL_TTS_HTTP_BASE_URL=http://127.0.0.1:8880`, `LOCAL_TTS_WS_BASE_URL=ws://127.0.0.1:8880`, `LOCAL_TTS_MODEL="kokoro"`, `LOCAL_TTS_VOICE_ID="af_heart"`, `LOCAL_TTS_SPEED=1.0`.

---

## Available TTS Engines in `local-tts` (`saghul/local-tts`)

| Engine (`model_id`) | Approx. Size | Languages | Notes & Current Status in Our Stack |
|---|---|---|---|
| `kokoro` (Kokoro-82M) | ~82M params (~350 MB) | English (`en-us`, `en-gb`) + `ja`, `zh`, `es`, `fr`, `hi`, `it`, `pt` prefixes | **Enabled** (only active engine) |
| `pocket` (Pocket TTS) | ~600M params | Multilingual (dynamically loads language sub-models on demand) | **Disabled** via `--disable-pocket` |
| `kitten` (KittenTTS) | ~15M–80M params | Primarily English | **Disabled** via `--disable-kitten` |
| `qwen` (Qwen3-TTS) | ~0.6B–1.7B params | Multilingual + voice cloning | **Disabled** via `--disable-qwen` |

CLI flags in `local-tts`: `--disable-kokoro`, `--disable-pocket`, `--disable-kitten`, `--disable-qwen`. (No separate config file is used; all engine selection is via CLI flags at startup and `model_id` per request.)

---

## Voice Profiles: Hardcoded vs Dynamic

- **Primary path (Dynamic):** `LocalTTSClient.list_voices()` (`app/providers/localtts_client.py:220-246`) calls `GET :8880/v1/voices?model_id={target_model}` (with fallback to `GET :8880/v1/audio/voices` at line 267) and caches results in `LocalTTSClient._cached_voices`.
- **Metadata inference (`app/api/tts.py:24-45`):** `infer_voice_metadata(voice_id)` parses Kokoro naming prefixes (`^[a-z][fm]_...`) for gender and language (`a`→`en-us`, `b`→`en-gb`, `j`→`ja`, `z`→`zh`, `e`→`es`, `f`→`fr`, `h`→`hi`, `i`→`it`, `p`→`pt`). In-memory `_VOICE_OVERRIDES` (`tts.py:21,209-219`) supports `PUT /v1/voices/{id}/meta` (not persisted to SQLite).
- **Every hardcoded voice / Kokoro-only location:**
  1. `app/api/tts.py:52,55-60` — defaults `voice_id="af_heart"`, rejects any `model_id` not in `("kokoro", "kokoro-82m", "default")`.
  2. `app/api/tts.py:156-175` — `GET /v1/voices` rejects non-Kokoro engines with `{"voices": []}` and falls back to `[Voice(voice_id="af_heart", name="Heart", ...)]`.
  3. `app/api/tts.py:232` — `POST /v1/voices/{id}/preview` hardcodes `model_id="kokoro"`.
  4. `app/api/tts.py:251-254` — `GET /v1/tts/models` filters `"kokoro" in m["id"].lower()` and falls back to `[{"id": "kokoro", "name": "Kokoro"}]`.
  5. `app/providers/localtts_client.py:217-218` — `list_voices()` returns `[]` if `target_model` not in `("kokoro", "kokoro-82m", "default")`.
  6. `app/providers/localtts_client.py:290-301` — hardcoded 10-voice fallback catalog (`af_heart`, `af_bella`, `af_nicole`, `af_sarah`, `am_adam`, `am_michael`, `bf_emma`, `bf_isabella`, `bm_george`, `bm_lewis`).
  7. `app/providers/localtts_client.py:323,329` — `list_models()` filters `"kokoro"` and falls back to `[{"id": "kokoro", "name": "Kokoro (Default)"}]`.
  8. `app/services/model_registry.py:72,88,473,508-518,625` — `probe_tts_engine()` rejects non-Kokoro engines, `list_models()` filters out non-Kokoro TTS models and injects synthetic `"kokoro"`.
  9. `app/core/config.py:38-39` — `LOCAL_TTS_MODEL = "kokoro"`, `LOCAL_TTS_VOICE_ID = "af_heart"`.
  10. `frontend/src/pages/TTSPlayground.tsx:14,49-80` — initial/fallback `af_heart`.
  11. `frontend/src/pages/developers/DocsSnippets.tsx:27-39` — `FALLBACK_KOKORO_VOICES` (11 Kokoro voices).

---

## Request Flow (per operation)

### HTTP TTS Synthesis
`Client → POST /v1/text-to-speech/{voice_id}/stream (app/api/tts.py:48-120, text_to_speech_stream)`  
→ validates `target_engine in ("kokoro", "kokoro-82m", "default")` & `model_registry.probe_tts_engine()`  
→ `KeyManager.check_quota(key, "audio")` + `tts_limiter.acquire()`  
→ `tts_client.synthesize_http()` (`app/providers/localtts_client.py:35-95`, serialized by `_tts_gate = asyncio.Semaphore(1)`)  
→ `POST http://127.0.0.1:8880/v1/text-to-speech/{voice_id}/stream` (falls back on 404 to `POST :8880/v1/audio/speech` with `response_format="pcm"`)  
→ returns `24000` Hz `s16le` mono PCM `Response`.

### WebSocket TTS (Internal, Voice Agent)
`WS /v1/voice/stream (app/api/voice.py:600,704)`  
→ `orchestrator.tts.stream_synthesis_ws(text_generator, ...)` (`app/providers/localtts_client.py:97-212`, serialized by `_tts_gate`)  
→ `WS ws://127.0.0.1:8880/v1/text-to-speech/{voice_id}/stream-input?model_id={model_id}`  
→ sends BOS `{"text": " ", "voice_settings": {"speed": speed}}`, chunks `{"text": chunk, "flush": true}`, EOS `{"text": ""}`; decodes base64 `"audio"` JSON frames until `"isFinal": true` (with `synthesize_http()` fallback if WS fails before first PCM byte).

### Voice Listing
`Client → GET /v1/voices (app/api/tts.py:123-206, get_voices)`  
→ checks `target_engine` is Kokoro & `model_registry.probe_tts_engine()`  
→ `tts_client.list_voices()` (`GET :8880/v1/voices?model_id=...` → fallback `/v1/audio/voices` → fallback 10-voice Kokoro list)  
→ enriches with `infer_voice_metadata()` + `_VOICE_OVERRIDES`.

### TTS Model Listing
`Client → GET /v1/tts/models (app/api/tts.py:248-255, get_tts_models)`  
→ `model_registry.list_models(task="tts", available=True)` (which queries `:8880/v1/models` and filters for `"kokoro"`, falling back to `[{"id": "kokoro", "name": "Kokoro"}]`).

### Voice Preview
`Client → POST /v1/voices/{id}/preview (app/api/tts.py:222-245, preview_voice)`  
→ calls `tts_client.synthesize_http(text="Hello! This is a preview...", voice_id=id, model_id="kokoro")` (bypasses `tts_limiter`, still uses `_tts_gate`).

---

## `local-tts` API Endpoints (`:8880`)

Observed from `app/providers/localtts_client.py`, `app/services/model_registry.py`, `docker-compose.yml`, and `saghul/local-tts`:
- `POST /v1/text-to-speech/{voice_id}/stream` — Streaming HTTP PCM synthesis (`audio/pcm;rate=24000;encoding=signed-int;bits=16`)
- `POST /v1/audio/speech` — OpenAI-compatible speech endpoint (fallback on 404 in `localtts_client.py:63`)
- `WS /v1/text-to-speech/{voice_id}/stream-input?model_id={model_id}` — ElevenLabs-style text-chunk WebSocket
- `GET /v1/voices?model_id={model_id}` (and `/v1/audio/voices`) — List voices for an engine
- `GET /v1/models` — List loaded TTS engines (used by `docker-compose.yml` healthcheck and `model_registry.probe_tts_engine()`)

---

## Model Storage & Loading

- **Storage:** `local-tts` downloads/caches Hugging Face model weights in `~/.cache/huggingface` (`scripts/lib/services.sh:212`, `app/providers/localtts_client.py:55,93`). In `docker-compose.yml`, only `./models:/app/models` is mounted (not `~/.cache/huggingface`, so container rebuilds re-download weights unless cached in a named volume).
- **Loading:** Lazy-loaded on first synthesis (`--preload` is not passed, `localtts_client.py:55` uses a `120s` read timeout for initial HF download). Multiple engines can run simultaneously in `local-tts` if `--disable-*` flags are removed; no dynamic load/unload API is used by the gateway.
- **Database (`app/storage/database.py`):** No `voices` table exists (`_VOICE_OVERRIDES` is in-memory only); `installed_models` / `model_overrides` track models.

---

## Gaps & Recommendations for Multi-Engine Scaling

1. **Remove `--disable-pocket` / `--disable-kitten` / `--disable-qwen` flags** (make them configurable via env vars in `docker-compose.yml` and `scripts/lib/services.sh` instead of hardcoding all 3 disabled).
2. **Remove Kokoro-only allowlist checks** across `app/api/tts.py`, `app/providers/localtts_client.py`, `app/services/model_registry.py`, and `app/api/gallery.py` (accept any engine reported by `:8880/v1/models`).
3. **Pass `model_id` through `POST /v1/voices/{id}/preview` and `GET /v1/voices?engine=...`** instead of hardcoding `model_id="kokoro"` in `preview_voice()` and `kokoro`-prefix regex in `infer_voice_metadata()`.
4. **Persist `~/.cache/huggingface` in `docker-compose.yml`** (e.g. a named volume) so multi-engine weights (`pocket`, `qwen`, `kokoro`) survive container recreation.
5. **Revisit `_tts_gate = asyncio.Semaphore(1)`** (`app/providers/localtts_client.py:19`) on CUDA GPU pods where `local-tts` can handle concurrent requests or per-engine locks instead of a single global lock.
