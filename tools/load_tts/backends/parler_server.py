"""Streaming server for Indic Parler-TTS (load-tts backend).

Must run under the isolated Parler venv (/agent/parler/.venv/bin/python).
The model outputs 44.1 kHz; this server resamples to 24 kHz, which the gateway and playground expect.
"""

from __future__ import annotations

import argparse
import asyncio
import base64
from contextlib import asynccontextmanager
import io
import json
import logging
import os
import re
import threading
import time
from typing import Any, AsyncIterator, Dict, Iterator, List, Optional
import wave

from fastapi import FastAPI, HTTPException, WebSocket, WebSocketDisconnect
from fastapi.responses import JSONResponse, Response, StreamingResponse
import numpy as np
from pydantic import BaseModel
import uvicorn

logger = logging.getLogger("load_tts.parler_server")

VOICES: Dict[str, Dict[str, str]] = {
    "Anjali": {"gender": "female", "language": "ml"},
    "Anju": {"gender": "female", "language": "ml"},
    "Harish": {"gender": "male", "language": "ml"},
    "Mary": {"gender": "female", "language": "en"},
    "Thoma": {"gender": "male", "language": "en"},
    "Divya": {"gender": "female", "language": "hi"},
    "Rohit": {"gender": "male", "language": "hi"},
}
DEFAULT_VOICE = "Anjali"
STYLE = os.environ.get(
    "PARLER_STYLE",
    "{voice} speaks in a friendly, conversational tone at a {pace} pace, "
    "in a close recording with very clear audio and no background noise.",
)
CHUNK_SECONDS = float(os.environ.get("PARLER_CHUNK_SECONDS", "0.4"))
MAX_CHARS = 220  # split long text; the model is trained on short utterances

_cfg: Dict[str, Any] = {
    "model_name": "indic-parler-tts",
    "hf_repo": "ai4bharat/indic-parler-tts",
    "sample_rate": 24000,
}
_model: Any = None
_tok: Any = None
_desc_tok: Any = None
_ready = False
_load_error: Optional[str] = None
_gpu_lock = threading.Lock()  # one generation at a time; other requests queue


class SpeechRequest(BaseModel):
    input: str
    voice: Optional[str] = None
    model: Optional[str] = None
    language: Optional[str] = None
    speed: float = 1.0
    response_format: str = "pcm"
    deterministic: bool = False


class StreamTTSRequest(BaseModel):
    text: str
    model_id: Optional[str] = None
    language: Optional[str] = None
    voice_settings: Optional[Dict[str, Any]] = None


def _resolve_voice(voice: Optional[str]) -> str:
    raw = (voice or "").strip()
    if not raw or raw.lower() == "default":
        return DEFAULT_VOICE
    for name in VOICES:
        if name.lower() == raw.lower():
            return name
    raise HTTPException(400, f"Unknown voice '{raw}'. Available voices: {', '.join(VOICES)}")


def _pace(speed: float) -> str:
    return "slow" if speed < 0.9 else "fast" if speed > 1.1 else "moderate"


def split_text(text: str, limit: int = MAX_CHARS) -> List[str]:
    """Split into sentences, joining short neighbours, never exceeding the limit."""
    out: List[str] = []
    for sent in re.split(r"(?<=[.!?\u0964])\s+|\n+", text.strip()):
        sent = sent.strip()
        while len(sent) > limit:
            cut = max(sent.rfind(", ", 0, limit), sent.rfind(" ", 0, limit))
            cut = limit if cut <= 0 else cut + 1
            out.append(sent[:cut].strip())
            sent = sent[cut:].strip()
        if not sent:
            continue
        if out and len(out[-1]) + len(sent) + 1 <= limit // 2:
            out[-1] += " " + sent
        else:
            out.append(sent)
    return out


def _generate(text: str, voice: str, speed: float, stop: threading.Event) -> Iterator[np.ndarray]:
    """Stream one piece of text as float32 audio at the model's own sample rate."""
    from parler_tts import ParlerTTSStreamer
    from transformers import StoppingCriteria, StoppingCriteriaList
    import torch

    class _Stop(StoppingCriteria):
        def __call__(self, input_ids, scores, **kw):
            return torch.full((input_ids.shape[0],), stop.is_set(), dtype=torch.bool, device=input_ids.device)

    dev = _model.device
    desc = _desc_tok(STYLE.format(voice=voice, pace=_pace(speed)), return_tensors="pt").to(dev)
    prompt = _tok(text, return_tensors="pt").to(dev)
    steps = max(int(_model.audio_encoder.config.frame_rate * CHUNK_SECONDS), _model.decoder.num_codebooks + 6)
    streamer = ParlerTTSStreamer(_model, device=dev, play_steps=steps, timeout=120)
    errors: List[Exception] = []

    def run() -> None:
        try:
            _model.generate(
                input_ids=desc.input_ids,
                attention_mask=desc.attention_mask,
                prompt_input_ids=prompt.input_ids,
                prompt_attention_mask=prompt.attention_mask,
                streamer=streamer,
                stopping_criteria=StoppingCriteriaList([_Stop()]),
                do_sample=True,
                temperature=1.0,
                min_new_tokens=10,
            )
        except Exception as exc:
            errors.append(exc)
            streamer.audio_queue.put(None)

    worker = threading.Thread(target=run, daemon=True)
    worker.start()
    try:
        for audio in streamer:
            if stop.is_set():
                break
            if audio.size:
                yield audio
    finally:
        worker.join()
    if errors:
        raise errors[0]


def _synthesize(text: str, voice: str, speed: float, deterministic: bool, stop: threading.Event) -> Iterator[bytes]:
    """Yield 16-bit mono PCM at the output sample rate."""
    import soxr
    from transformers import set_seed

    if deterministic:
        set_seed(42)
    resampler = soxr.ResampleStream(_model.config.sampling_rate, _cfg["sample_rate"], 1, dtype="float32")

    def pcm(x: np.ndarray, last: bool = False) -> bytes:
        y = resampler.resample_chunk(x.astype(np.float32), last=last)
        return (np.clip(y, -1.0, 1.0) * 32767).astype("<i2").tobytes()

    t0, first, total = time.perf_counter(), None, 0
    for part in split_text(text):
        for audio in _generate(part, voice, speed, stop):
            data = pcm(audio)
            if data:
                first = first or time.perf_counter() - t0
                total += len(data)
                yield data
        if stop.is_set():
            return
    tail = pcm(np.zeros(0, dtype=np.float32), last=True)
    if tail:
        total += len(tail)
        yield tail
    secs = total / 2 / _cfg["sample_rate"]
    took = time.perf_counter() - t0
    logger.info("voice=%s chars=%d first=%.0fms audio=%.2fs rtf=%.2f",
                voice, len(text), (first or 0) * 1000, secs, took / secs if secs else 0)


async def _stream(text: str, voice: str, speed: float, deterministic: bool = False) -> AsyncIterator[bytes]:
    loop, queue, stop = asyncio.get_running_loop(), asyncio.Queue(), threading.Event()

    def push(item: Any) -> None:
        try:
            loop.call_soon_threadsafe(queue.put_nowait, item)
        except RuntimeError:
            stop.set()

    def work() -> None:
        try:
            with _gpu_lock:
                if not stop.is_set():
                    for data in _synthesize(text, voice, speed, deterministic, stop):
                        push(data)
        except Exception as exc:
            logger.exception("Synthesis failed")
            push(exc)
        finally:
            push(None)

    threading.Thread(target=work, daemon=True).start()
    try:
        while (item := await queue.get()) is not None:
            if isinstance(item, Exception):
                raise item
            yield item
    finally:
        stop.set()  # client left: stop using the GPU


def _load() -> None:
    global _model, _tok, _desc_tok
    from huggingface_hub import snapshot_download
    from parler_tts import ParlerTTSForConditionalGeneration
    from transformers import AutoTokenizer
    import torch

    def load_from(path: str):
        model = ParlerTTSForConditionalGeneration.from_pretrained(path, torch_dtype=torch.bfloat16).to("cuda")
        return model, AutoTokenizer.from_pretrained(path)

    try:  # use the downloaded copy, so restarts don't need HF_TOKEN
        model, tok = load_from(snapshot_download(_cfg["hf_repo"], local_files_only=True))
    except Exception as exc:
        logger.info("No complete local copy (%s); downloading", type(exc).__name__)
        model, tok = load_from(_cfg["hf_repo"])
    model.audio_encoder.to(torch.float32)
    _desc_tok = AutoTokenizer.from_pretrained(model.config.text_encoder._name_or_path)
    _tok, _model = tok, model


def _load_and_warm() -> None:
    global _ready, _load_error
    try:
        t0 = time.perf_counter()
        _load()
        for _ in _synthesize("Hello, this is a warm up.", "Mary", 1.0, True, threading.Event()):
            pass
        _ready = True
        logger.info("Parler ready in %.1fs", time.perf_counter() - t0)
    except Exception as exc:
        _load_error = f"{type(exc).__name__}: {str(exc)[:300]}"
        logger.exception("Failed to load Parler")


def _require_ready() -> None:
    if not _ready:
        raise HTTPException(503, _load_error or "Parler is warming up")


@asynccontextmanager
async def lifespan(_app: FastAPI):
    threading.Thread(target=_load_and_warm, daemon=True).start()
    yield


app = FastAPI(title="load-tts-parler", lifespan=lifespan)


@app.get("/health")
async def health():
    if not _ready:
        return JSONResponse(status_code=503, content={
            "status": "error" if _load_error else "loading", "detail": _load_error, "ready": False})
    return {"status": "ok", "engine": "parler", "model_name": _cfg["model_name"],
            "sample_rate": _cfg["sample_rate"], "ready": True, "voices_count": len(VOICES)}


@app.get("/v1/voices")
async def list_voices():
    _require_ready()
    return {"voices": [{"id": n, "voice_id": n, "name": n, "category": "premade", **v} for n, v in VOICES.items()]}


@app.post("/v1/audio/speech")
async def openai_speech(req: SpeechRequest):
    _require_ready()
    if not req.input.strip():
        raise HTTPException(400, "Input text must not be empty")
    voice = _resolve_voice(req.voice)
    data = b"".join([c async for c in _stream(req.input, voice, req.speed, req.deterministic)])
    if req.response_format.lower() != "wav":
        return Response(content=data, media_type="audio/pcm")
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(_cfg["sample_rate"])
        wf.writeframes(data)
    return Response(content=buf.getvalue(), media_type="audio/wav")


@app.post("/v1/text-to-speech/{voice_id}/stream")
async def stream_tts(voice_id: str, req: StreamTTSRequest):
    _require_ready()
    if not req.text.strip():
        raise HTTPException(400, "Text must not be empty")
    voice = _resolve_voice(voice_id)
    speed = float((req.voice_settings or {}).get("speed") or 1.0)
    return StreamingResponse(_stream(req.text, voice, speed), media_type="audio/pcm", headers={
        "x-audio-sample-rate": str(_cfg["sample_rate"]), "x-audio-format": "s16le", "x-audio-channels": "1"})


@app.websocket("/v1/text-to-speech/{voice_id}/stream-input")
async def ws_stream_input(ws: WebSocket, voice_id: str):
    await ws.accept()
    try:
        _require_ready()
        voice = _resolve_voice(voice_id)
        while True:
            text = json.loads(await ws.receive_text()).get("text", "")
            if text == "":
                await ws.send_text(json.dumps({"audio": None, "isFinal": True}))
                return
            if text.strip():
                async for data in _stream(text, voice, 1.0):
                    await ws.send_text(json.dumps({"audio": base64.b64encode(data).decode(), "isFinal": False}))
    except WebSocketDisconnect:
        return
    except Exception as exc:
        detail = exc.detail if isinstance(exc, HTTPException) else str(exc)
        try:
            await ws.send_text(json.dumps({"error": detail, "isFinal": True}))
            await ws.close(code=1011)
        except Exception:
            pass


def main() -> int:
    p = argparse.ArgumentParser(description="Indic Parler-TTS load-tts server")
    p.add_argument("--model-name", default=_cfg["model_name"])
    p.add_argument("--hf-repo", default=_cfg["hf_repo"])
    p.add_argument("--sample-rate", type=int, default=24000)
    p.add_argument("--port", type=int, default=8892)
    args, _ = p.parse_known_args()  # load-tts also passes flags this server doesn't need
    _cfg.update(model_name=args.model_name, hf_repo=args.hf_repo, sample_rate=args.sample_rate)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
    uvicorn.run(app, host="127.0.0.1", port=args.port, log_level="info")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
