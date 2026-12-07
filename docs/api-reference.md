# Self-Hosted Voice AI Gateway — API Reference

Base URL: `http://127.0.0.1:8000` (or your deployed gateway host)  
Interactive Docs: `GET /docs` (Swagger UI) · `GET /redoc` (ReDoc) · `GET /openapi.json`

---

## 1. Authentication

All `/v1/*` endpoints require an API key unless otherwise noted.

### HTTP Headers
Pass your API key using either header:
- `Authorization: Bearer <API_KEY>`
- `xi-api-key: <API_KEY>`

### WebSocket Authentication
Browser clients cannot easily set custom headers on `new WebSocket(...)`. Two options are supported:
1. **Short-lived ticket (recommended for browsers):**
   Call `POST /v1/auth/ticket` with your API key header to get a 60-second single-use ticket, then connect with `?ticket=<ticket>`.
2. **Query parameter:**
   Connect with `?api_key=<API_KEY>` (or send `Authorization` / `xi-api-key` headers from non-browser clients).

---

## 2. Speech-to-Text (STT) Endpoints

### Batch Transcription
`POST /v1/audio/transcriptions` *(scope: `stt`)*

Multipart form upload (`audio/wav`, `audio/mpeg`, `audio/webm`, etc.):
- `file` (required): audio file upload
- `model` (optional): e.g. `whisper-base` or `parakeet-cpp-realtime_eou_120m-v1`
- `language` (optional): ISO language code (e.g. `en`)
- `response_format` (optional): `json` (default)

### Streaming Transcription
`WebSocket /v1/audio/transcriptions/stream` *(scope: `stt`)*

#### Client → Server Protocol
1. **Handshake JSON frame:**
```json
{
  "type": "stream.start",
  "model": "parakeet-cpp-realtime_eou_120m-v1",
  "language": "en",
  "format": "pcm_s16le",
  "sample_rate": 16000
}
```
2. **Audio frames:** Binary WebSocket messages containing raw 16 kHz, 16-bit signed little-endian mono PCM (`pcm_s16le`).
3. **End of speech / Cancel JSON frames:**
   - `{"type": "audio.commit"}` — flushes remaining audio and requests final transcript
   - `{"type": "stream.cancel"}` — aborts the stream

#### Server → Client Events
- `stream.ready`: `{"type": "stream.ready", "stream_id": "..."}`
- `transcript.partial`: `{"type": "transcript.partial", "seq": 1, "confirmed": "...", "tentative": "...", "text": "...", "segment_id": 0, "eou": false, "eob": false}`
- `segment.final`: `{"type": "segment.final", "segment_id": 0, "text": "..."}`
- `transcript.completed`: `{"type": "transcript.completed", "text": "...", "model_used": "...", "duration": 2.4}`
- `error`: `{"type": "error", "code": "...", "message": "..."}`

---

## 3. Text-to-Speech (TTS) Endpoints

### Streaming Synthesis
`POST /v1/text-to-speech/{voice_id}/stream` *(scope: `tts`)*  
(Also available at `POST /v1/text-to-speech/stream` using the default voice.)

Request JSON:
```json
{
  "text": "Hello from the local voice gateway!",
  "model_id": "kokoro",
  "voice_settings": {
    "speed": 1.0
  }
}
```
Returns streamed raw PCM audio (`24000` Hz, `s16le`, mono) with headers `x-audio-sample-rate: 24000`, `x-audio-format: s16le`, `x-audio-channels: 1`.

### Voice Preview
`POST /v1/voices/{id}/preview` *(scope: `tts`)*  
Synthesizes a short sample clip for the specified `voice_id`.

---

## 4. Voice Agent

### Full-Duplex Streaming Voice Agent
`WebSocket /v1/voice/stream` *(scope: `voice` / `voice_stream`)*  
Query parameters: `?ticket=<ticket>` or `?api_key=<API_KEY>`, optional `&vad_engine=silero`.  
Handles bidirectional audio streaming (STT → LLM → streaming TTS) with barge-in / interruption support.

### One-Shot Voice Turn
`POST /v1/voice/turn` *(scope: `voice`)*  
Multipart form (`file`, optional `session_id`, `llm_model`, `voice_id`, `tts_model`) returning a single turn's transcript, LLM response, and synthesized audio.

---

## 5. Model Management & Capabilities

### List All STT Models
`GET /v1/models/stt`  
Aggregates STT models from the Parakeet streaming bridge (`:8089`), Sherpa-ONNX (`:8088`), and LocalAI/registry (`:8080`).

```json
{
  "models": [
    {
      "id": "parakeet-cpp-realtime_eou_120m-v1",
      "backend": "parakeet-native",
      "type": "streaming",
      "cache_aware": true,
      "languages": ["en"],
      "endpoint": "ws:///v1/audio/transcriptions/stream",
      "available": true
    }
  ],
  "total": 1
}
```

### List All TTS Voices
`GET /v1/voices` *(scope: `tts`)*  
Returns available Kokoro voices with inferred/overridden metadata (`voice_id`, `name`, `gender`, `language`, `backend`, `sample_rate`, `endpoint`).

### Platform Capabilities
`GET /v1/capabilities`  
Returns active STT/TTS streaming support, available engines, default models/voices, audio format requirements, and endpoint paths.

### Unified Model Registry
`GET /v1/models` — List all registered models (supports `?task=stt|tts|llm`, `?kind=streaming|batch`, `?backend=...`, `?streaming_mode=native|none`).

---

## 6. Code Examples

### curl
```bash
# List STT models
curl -s -H "Authorization: Bearer $API_KEY" http://127.0.0.1:8000/v1/models/stt | python3 -m json.tool

# List TTS voices
curl -s -H "xi-api-key: $API_KEY" http://127.0.0.1:8000/v1/voices | python3 -m json.tool

# Platform capabilities
curl -s -H "Authorization: Bearer $API_KEY" http://127.0.0.1:8000/v1/capabilities | python3 -m json.tool

# Batch STT
curl -s -X POST http://127.0.0.1:8000/v1/audio/transcriptions \
  -H "Authorization: Bearer $API_KEY" \
  -F "file=@sample.wav" \
  -F "model=whisper-base"

# Streaming TTS (save 24kHz s16le PCM)
curl -s -X POST http://127.0.0.1:8000/v1/text-to-speech/af_heart/stream \
  -H "Authorization: Bearer $API_KEY" \
  -H "Content-Type: application/json" \
  -d '{"text":"Hello world!","model_id":"kokoro"}' \
  --output out_24k.pcm
```

### Python (`httpx` + `websockets`)
```python
import asyncio
import json
import httpx
import websockets

API_KEY = "your-api-key"
BASE = "http://127.0.0.1:8000"

async def main():
    async with httpx.AsyncClient() as client:
        caps = (await client.get(f"{BASE}/v1/capabilities", headers={"Authorization": f"Bearer {API_KEY}"})).json()
        print("Default STT:", caps["stt"]["default_model"])

    ws_url = "ws://127.0.0.1:8000/v1/audio/transcriptions/stream"
    async with websockets.connect(ws_url, additional_headers={"Authorization": f"Bearer {API_KEY}"}) as ws:
        await ws.send(json.dumps({
            "type": "stream.start",
            "model": "parakeet-cpp-realtime_eou_120m-v1",
            "language": "en",
            "format": "pcm_s16le",
            "sample_rate": 16000,
        }))
        print("Ready:", await ws.recv())
        # Send 100ms of 16kHz PCM16 silence (replace with mic frames)
        await ws.send(b"\x00\x00" * 1600)
        await ws.send(json.dumps({"type": "audio.commit"}))
        async for msg in ws:
            evt = json.loads(msg)
            print(evt)
            if evt.get("type") in ("transcript.completed", "error"):
                break

asyncio.run(main())
```

### JavaScript / Browser
```javascript
const API_KEY = "your-api-key";

// 1. Exchange API key for a short-lived WebSocket ticket
const ticketRes = await fetch("/v1/auth/ticket", {
  method: "POST",
  headers: { "Authorization": `Bearer ${API_KEY}` },
});
const { ticket } = await ticketRes.json();

// 2. Open streaming STT WebSocket
const ws = new WebSocket(`ws://${location.host}/v1/audio/transcriptions/stream?ticket=${ticket}`);
ws.onopen = () => {
  ws.send(JSON.stringify({
    type: "stream.start",
    model: "parakeet-cpp-realtime_eou_120m-v1",
    language: "en",
    format: "pcm_s16le",
    sample_rate: 16000,
  }));
};
ws.onmessage = (e) => {
  const evt = JSON.parse(e.data);
  if (evt.type === "transcript.partial" || evt.type === "transcript.completed") {
    console.log(evt.type, evt.text);
  }
};
```
