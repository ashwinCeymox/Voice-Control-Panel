"""Standalone FastAPI + WebSocket streaming server for Maya 2 Native (maya3).

Must be launched under the isolated Maya 2 venv (/agent/maya2/.venv/bin/python):
    /agent/maya2/.venv/bin/python -m tools.load_tts.backends.maya2_server \
        --model-name maya2-native \
        --hf-repo maya-research/maya2-native \
        --port 8891
"""

from __future__ import annotations

import argparse
import asyncio
import base64
from collections import OrderedDict
from contextlib import asynccontextmanager
import io
import json
import logging
import os
from pathlib import Path
import threading
import time
from typing import Any, Dict, List, Optional, Tuple
import wave

from fastapi import FastAPI, HTTPException, WebSocket, WebSocketDisconnect
from fastapi.responses import JSONResponse, Response, StreamingResponse
import numpy as np
from pydantic import BaseModel
import uvicorn

from tools.load_tts.voice_bank import (
    list_bank_profiles,
    resolve_profile_dir,
)

logger = logging.getLogger("load_tts.maya2_server")

SUPPORTED_LANGS = {"as", "bn", "en", "gu", "hi", "kn", "ml", "mr", "or", "pa", "ta", "te"}
PROFILE_CACHE_MAX = 32

_tts: Any = None
_ready = False
_load_error: Optional[str] = None
_cfg: Dict[str, Any] = {
    "model_name": "maya2-native",
    "hf_repo": "maya-research/maya2-native",
    "sample_rate": 24000,
    "max_seats": int(os.environ.get("MAYA2_MAX_SEATS", "16")),
}

# Bounded LRU cache: (profile_id, mtime_wav_ns, mtime_txt_ns) -> registered maya3 voice id
_profile_cache: "OrderedDict[Tuple[str, int, int], str]" = OrderedDict()
_profile_cache_lock = threading.Lock()


class SpeechRequest(BaseModel):
    input: str
    voice: Optional[str] = "Ahana"
    model: Optional[str] = None
    language: Optional[str] = None
    speed: float = 1.0
    response_format: str = "pcm"
    normalize: bool = True


class StreamTTSRequest(BaseModel):
    text: str
    model_id: Optional[str] = None
    language: Optional[str] = None
    voice_settings: Optional[Dict[str, Any]] = None
    normalize: bool = True


def _normalize_lang(language: Optional[str]) -> str:
    if not language:
        return "en"
    code = language.strip().lower().split("-")[0].split("_")[0]
    return code if code in SUPPORTED_LANGS else "en"


def _pcm_to_wav(pcm_bytes: bytes, sample_rate: int = 24000) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(pcm_bytes)
    return buf.getvalue()


def _resolve_maya_voice(voice_id: Optional[str]) -> str:
    """Resolve a built-in Maya voice (case-insensitive) or profile:<id> reference."""
    if _tts is None:
        raise HTTPException(status_code=503, detail="Maya 2 engine not loaded")

    raw = (voice_id or "").strip()
    builtin = list(_tts.voices)
    by_lower = {v.lower(): v for v in builtin}

    if not raw or raw.lower() == "default":
        return by_lower.get("ahana") or (builtin[0] if builtin else "plain")

    if raw.lower() in by_lower:
        return by_lower[raw.lower()]

    if raw.startswith("profile:"):
        pid = raw.split(":", 1)[1].strip()
        try:
            pdir = resolve_profile_dir(pid)
        except (ValueError, FileNotFoundError) as exc:
            raise HTTPException(status_code=404, detail=f"Unknown voice profile '{raw}': {exc}")

        ref_wav = pdir / "ref.wav"
        ref_txt_path = pdir / "ref.txt"
        meta_path = pdir / "meta.json"
        mtime_wav = ref_wav.stat().st_mtime_ns
        mtime_txt = ref_txt_path.stat().st_mtime_ns
        cache_key = (pid, mtime_wav, mtime_txt)

        with _profile_cache_lock:
            cached_vid = _profile_cache.get(cache_key)
            if cached_vid and cached_vid in _tts.voices:
                _profile_cache.move_to_end(cache_key)
                return cached_vid

        ref_text = ref_txt_path.read_text(encoding="utf-8").strip()
        ref_lang = "en"
        if meta_path.is_file():
            try:
                lang_val = json.loads(meta_path.read_text(encoding="utf-8")).get("language")
                if lang_val:
                    ref_lang = _normalize_lang(str(lang_val))
            except Exception:
                pass

        reg_vid = f"bank_{pid}_{mtime_wav}"
        _tts.register_voice(reg_vid, ref_audio=str(ref_wav), ref_text=ref_text, lang=ref_lang)

        with _profile_cache_lock:
            _profile_cache[cache_key] = reg_vid
            _profile_cache.move_to_end(cache_key)
            while len(_profile_cache) > PROFILE_CACHE_MAX:
                _, evicted_vid = _profile_cache.popitem(last=False)
                try:
                    _tts.remove_voice(evicted_vid)
                except Exception:
                    pass
        return reg_vid

    raise HTTPException(
        status_code=400,
        detail=f"Unknown voice '{raw}'. Available voices: {', '.join(sorted(builtin))}",
    )


def _load_and_warm() -> None:
    global _tts, _ready, _load_error
    try:
        from maya3 import Maya3TTS

        logger.info("Loading Maya 2 (%s, max_seats=%d)...", _cfg["hf_repo"], _cfg["max_seats"])
        t0 = time.perf_counter()
        tts = Maya3TTS.from_pretrained(_cfg["hf_repo"], max_seats=int(_cfg["max_seats"]))
        warm_voice = "Ahana" if "Ahana" in tts.voices else (tts.voices[0] if tts.voices else "plain")
        for _ in tts.stream("Hello.", lang="en", voice=warm_voice, normalize=True):
            pass
        _tts = tts
        _ready = True
        logger.info("Maya 2 ready in %.2fs (%d built-in voices)", time.perf_counter() - t0, len(tts.voices))
    except Exception as exc:
        _load_error = str(exc)
        logger.exception("Failed to load Maya 2: %s", exc)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    threading.Thread(target=_load_and_warm, daemon=True).start()
    yield
    if _tts is not None:
        try:
            _tts.close()
        except Exception:
            pass


app = FastAPI(title="load-tts-maya2", lifespan=lifespan)


@app.get("/health")
async def health():
    if _load_error:
        return JSONResponse(status_code=503, content={"status": "error", "detail": _load_error, "ready": False})
    if not _ready or _tts is None:
        return JSONResponse(status_code=503, content={"status": "loading", "ready": False})
    return {
        "status": "ok",
        "engine": "maya2",
        "model_name": _cfg["model_name"],
        "sample_rate": _cfg["sample_rate"],
        "ready": True,
        "voices_count": len(_tts.voices),
    }


@app.get("/v1/voices")
async def list_voices():
    if not _ready or _tts is None:
        raise HTTPException(status_code=503, detail="Maya 2 engine warming up")
    items: List[Dict[str, Any]] = []
    for vid in sorted(_tts.voices):
        if vid.startswith("bank_") or vid.startswith("oneoff-"):
            continue
        v = _tts.engine.registry.get(vid)
        meta = getattr(v, "meta", {}) or {}
        langs = meta.get("languages") or meta.get("langs") or sorted(SUPPORTED_LANGS)
        items.append(
            {
                "id": vid,
                "voice_id": vid,
                "name": vid,
                "category": "premade",
                "gender": meta.get("gender", "unknown"),
                "age": meta.get("age", ""),
                "language": ",".join(langs) if isinstance(langs, list) else str(langs),
                "description": meta.get("description", ""),
            }
        )
    for prof in list_bank_profiles():
        items.append(prof)
    return {"voices": items}


@app.post("/v1/audio/speech")
async def openai_speech(req: SpeechRequest):
    if not _ready or _tts is None:
        raise HTTPException(status_code=503, detail="Maya 2 engine warming up")
    if not req.input or not req.input.strip():
        raise HTTPException(status_code=400, detail="Input text must not be empty")

    voice = await asyncio.to_thread(_resolve_maya_voice, req.voice)
    lang = _normalize_lang(req.language)
    chunks: List[bytes] = []
    async for pcm in _tts.astream(req.input, lang=lang, voice=voice, normalize=req.normalize):
        chunks.append(np.asarray(pcm, dtype=np.int16).tobytes())
    pcm_bytes = b"".join(chunks)

    if req.response_format.lower() == "wav":
        return Response(content=_pcm_to_wav(pcm_bytes, _cfg["sample_rate"]), media_type="audio/wav")
    return Response(content=pcm_bytes, media_type="audio/pcm")


@app.post("/v1/text-to-speech/{voice_id}/stream")
async def stream_tts(voice_id: str, req: StreamTTSRequest):
    if not _ready or _tts is None:
        raise HTTPException(status_code=503, detail="Maya 2 engine warming up")
    if not req.text or not req.text.strip():
        raise HTTPException(status_code=400, detail="Text must not be empty")

    voice = await asyncio.to_thread(_resolve_maya_voice, voice_id)
    lang = _normalize_lang(req.language)

    async def _gen():
        async for pcm in _tts.astream(req.text, lang=lang, voice=voice, normalize=req.normalize):
            yield np.asarray(pcm, dtype=np.int16).tobytes()

    return StreamingResponse(
        _gen(),
        media_type="audio/pcm",
        headers={
            "x-audio-sample-rate": str(_cfg["sample_rate"]),
            "x-audio-format": "s16le",
            "x-audio-channels": "1",
        },
    )


@app.websocket("/v1/text-to-speech/{voice_id}/stream-input")
async def ws_stream_input(websocket: WebSocket, voice_id: str):
    await websocket.accept()
    if not _ready or _tts is None:
        await websocket.send_text(json.dumps({"error": "Maya 2 engine warming up", "isFinal": True}))
        await websocket.close(code=1013)
        return

    try:
        voice = await asyncio.to_thread(_resolve_maya_voice, voice_id)
    except HTTPException as exc:
        await websocket.send_text(json.dumps({"error": exc.detail, "isFinal": True}))
        await websocket.close(code=1008)
        return

    lang = _normalize_lang(websocket.query_params.get("language"))
    try:
        while True:
            raw = await websocket.receive_text()
            msg = json.loads(raw)
            text = msg.get("text", "")
            if msg.get("language"):
                lang = _normalize_lang(msg.get("language"))
            if text == "":
                await websocket.send_text(json.dumps({"audio": None, "isFinal": True}))
                break
            if not text.strip():
                continue
            async for pcm in _tts.astream(text, lang=lang, voice=voice, normalize=True):
                b64 = base64.b64encode(np.asarray(pcm, dtype=np.int16).tobytes()).decode("ascii")
                await websocket.send_text(json.dumps({"audio": b64, "isFinal": False}))
    except WebSocketDisconnect:
        return
    except Exception as exc:
        logger.warning("WS stream-input error: %s", exc)
        try:
            await websocket.send_text(json.dumps({"error": str(exc), "isFinal": True}))
        except Exception:
            pass


def main() -> int:
    parser = argparse.ArgumentParser(description="Maya 2 load-tts streaming server")
    parser.add_argument("--model-name", default="maya2-native")
    parser.add_argument("--hf-repo", default="maya-research/maya2-native")
    parser.add_argument("--backend", default="maya2")
    parser.add_argument("--pip-package", default="")
    parser.add_argument("--engine-source", default="local")
    parser.add_argument("--sample-rate", type=int, default=24000)
    parser.add_argument("--port", type=int, default=8891)
    parser.add_argument("--max-seats", type=int, default=int(os.environ.get("MAYA2_MAX_SEATS", "16")))
    args = parser.parse_args()

    _cfg["model_name"] = args.model_name
    _cfg["hf_repo"] = args.hf_repo
    _cfg["sample_rate"] = args.sample_rate
    _cfg["max_seats"] = args.max_seats

    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
    uvicorn.run(app, host="127.0.0.1", port=args.port, log_level="info")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
