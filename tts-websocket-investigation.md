# TTS WebSocket Streaming Investigation

> Investigated on 2026-12-10 (branch `feat/docker-compose`, read-only)  
> Note: `local-tts` (`saghul/local-tts`) is an external repository cloned on the deployment pod (`../local-tts`) and is not present in this repo or on this macOS host; `local-tts` server internals are marked where not locally inspectable.

---

## Summary

- **Does a TTS WebSocket endpoint exist?** **Yes, on `local-tts` (`:8880`)** at `ws://127.0.0.1:8880/v1/text-to-speech/{voice_id}/stream-input?model_id={model_id}`, following the ElevenLabs `stream-input` JSON protocol (`app/providers/localtts_client.py:97-212`).
- **Is it exposed publicly on the Gateway (`:8000`)?** **No.** `app/api/tts.py` has **no WebSocket route**; it only exposes HTTP `POST /v1/text-to-speech/{voice_id}/stream` (and `/stream`).
- **How is it used?** Only **internally** by the full-duplex Voice Agent (`WS /v1/voice/stream` in `app/api/voice.py:600,704`), which streams LLM text chunks into `LocalTTSClient.stream_synthesis_ws()` and forwards decoded 24 kHz `s16le` mono PCM binary frames to the browser.
- **Frontend UI:** `frontend/src/pages/TTSPlayground.tsx` has **no "Streaming Protocol" toggle** in this codebase; it exclusively calls HTTP `POST /v1/text-to-speech/{voice_id}/stream`.

---

## Endpoint Details

- **Upstream URL (`local-tts` `:8880`):**
  `ws://127.0.0.1:8880/v1/text-to-speech/{voice_id}/stream-input?model_id={model_id}` (`app/providers/localtts_client.py:108`, configured via `LOCAL_TTS_WS_BASE_URL` in `app/core/config.py:37`).
- **Public Gateway URL (`:8000`):** None for standalone TTS. (Voice pipeline is `ws://<host>:8000/v1/voice/stream`.)
- **Authentication:** None on the internal `:8880` loopback WebSocket. Public gateway HTTP TTS uses `require_scope("tts")` (`Authorization: Bearer` / `xi-api-key`); `WS /v1/voice/stream` uses `?ticket=<ticket>`, `?api_key=`, or auth headers.

---

## Message Format (`local-tts` `:8880/v1/text-to-speech/{voice_id}/stream-input`)

Observed in `LocalTTSClient.stream_synthesis_ws()` (`app/providers/localtts_client.py:114-158`):

### Client → Server (JSON text frames)

1. **Beginning of Stream (BOS):**
```json
{
  "text": " ",
  "voice_settings": { "speed": 1.0 }
}
```
2. **Incremental Text Chunks** (streamed with `flush: true` to trigger immediate synthesis per phrase/chunk):
```json
{
  "text": "Hello! This is a streamed chunk.",
  "flush": true
}
```
3. **End of Stream (EOS):**
```json
{
  "text": ""
}
```

### Server → Client (JSON text frames)

`local-tts` sends **JSON text frames** containing base64-encoded PCM (not raw binary frames):
```json
{
  "audio": "<base64-encoded 24kHz 16-bit signed little-endian mono PCM>",
  "isFinal": false
}
```
- The gateway decodes `base64.b64decode(data["audio"])` (`line 148`) and yields raw PCM `bytes`.
- Synthesis ends when `data.get("isFinal")` is truthy (`lines 151-152`).
- **Lifecycle:** One synthesis stream per WebSocket connection (`BOS` → N × `{text, flush: true}` → `EOS` → `isFinal`), guarded by `_tts_gate = asyncio.Semaphore(1)` (`lines 19, 105`).
- **Internal `local-tts` chunk size / cancellation behavior:** `SOURCE NOT AVAILABLE HERE` (`../local-tts` is not present in this repository).

---

## Gateway Integration

- **`app/api/tts.py`:** HTTP-only (`POST /v1/text-to-speech/stream`, `POST /v1/text-to-speech/{voice_id}/stream`, `GET /v1/voices`, `PUT /v1/voices/{id}/meta`, `POST /v1/voices/{id}/preview`, `GET /v1/tts/models`). No `@router.websocket` route exists.
- **`tts_limiter` (`app/core/limits.py:87`):** Applied to `POST /v1/text-to-speech/{voice_id}/stream` (`app/api/tts.py:82-84`), **not** to `WS /v1/voice/stream` (which only calls `KeyManager.check_quota(key_record, cost_type="audio")` at `app/api/voice.py:280`).
- **Automatic HTTP Fallback (`app/providers/localtts_client.py:167-211`):** If `stream_synthesis_ws()` fails or disconnects before yielding any PCM, it joins `buffered_text` and falls back to `synthesize_http()`.

---

## HTTP vs WebSocket Comparison

| Aspect | HTTP (`POST /v1/text-to-speech/{voice_id}/stream`) | WebSocket (`local-tts` `/stream-input`, via `WS /v1/voice/stream`) |
|---|---|---|
| **Publicly exposed on `:8000`** | Yes | No (internal `:8880` only; used by `WS /v1/voice/stream`) |
| **Input** | Full text string in one JSON POST body | Incremental text chunks (`flush: true`) overlapped with LLM token streaming (`TextChunker`) |
| **Gateway response** | `Response(content=pcm_bytes, media_type="audio/pcm")` — buffers full synthesis before returning (`app/api/tts.py:98-100`, `localtts_client.py:60`) | Streams decoded 24 kHz `s16le` PCM as binary WS frames as each chunk arrives (`app/api/voice.py:613,719`) |
| **Time to first audio** | Higher for long text (waits for full HTTP `resp.content`) | Lower during voice turns (starts speaking on first `TextChunker` phrase) |
| **Concurrency** | `tts_limiter` (5) + `_tts_gate` (`Semaphore(1)`) | `_tts_gate` (`Semaphore(1)`) |
| **Fallback** | OpenAI `/v1/audio/speech` on 404 (`localtts_client.py:61-73`) | Falls back to `synthesize_http()` if WS fails before first PCM byte |

---

## Frontend Integration

- **`frontend/src/pages/TTSPlayground.tsx`:**
  - **No "Streaming Protocol" toggle exists in the current component.**
  - `handleSynthesize()` (`lines 132-167`) calls HTTP `POST /v1/text-to-speech/${activeVoice}/stream`, awaits `res.arrayBuffer()`, and feeds `StreamingPCMPlayer(24000)` (`line 20`).
  - `handlePreviewVoice()` (`lines 88-115`) calls HTTP `POST /v1/voices/${targetVid}/preview`.
- **`frontend/src/pages/Assistant.tsx`:** Connects to `WS /v1/voice/stream` (`line 233`), which uses `local-tts` WebSocket streaming on the backend and sends binary 24 kHz PCM frames to the browser.

---

## Gaps / Issues Found

1. **No standalone public TTS WebSocket endpoint on Gateway (`:8000`):** Developers cannot connect directly to a gateway `/v1/text-to-speech/{voice_id}/stream-input` WebSocket; only HTTP TTS and full-duplex `WS /v1/voice/stream` exist.
2. **Gateway HTTP `/v1/text-to-speech/{voice_id}/stream` buffers the full audio:** `LocalTTSClient.synthesize_http()` reads `resp.content` (`localtts_client.py:60`) and `app/api/tts.py:98` returns `Response(content=pcm_bytes)` instead of a `StreamingResponse` chunked iterator.
3. **No "Streaming Protocol" toggle in `TTSPlayground.tsx`:** If an external doc or older UI mockup references an HTTP vs. WS toggle for standalone TTS, it is not implemented in `frontend/src/pages/TTSPlayground.tsx`.
4. **Global `_tts_gate = asyncio.Semaphore(1)`:** Both HTTP and WS TTS share a single-slot global semaphore (`localtts_client.py:19`), serializing all TTS synthesis across users.
