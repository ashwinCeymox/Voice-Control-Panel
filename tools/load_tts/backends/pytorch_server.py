"""Standalone FastAPI server for PyTorch-based HuggingFace TTS models (e.g. OmniVoice).

Launched by cli.py's `start` command as a subprocess.
Usage:
    python -m tools.load_tts.backends.pytorch_server \
        --model-name omnivoice \
        --hf-repo k2-fsa/OmniVoice \
        --backend omnivoice \
        --pip-package omnivoice \
        --port 8890
"""

from __future__ import annotations

import argparse
import importlib
import io
import logging
import subprocess
import sys
from typing import Any, Dict, List, Optional
import wave

from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import Response
import numpy as np
from pydantic import BaseModel
import uvicorn

logger = logging.getLogger("load_tts.pytorch_server")

app = FastAPI(title="load-tts-pytorch")

model: Any = None
MODEL_NAME = ""
HF_REPO = ""
BACKEND_TYPE = ""
SAMPLE_RATE = 24000

OMNIVOICE_VOICES: List[Dict[str, str]] = [
    {"voice_id": "auto", "id": "auto", "name": "Auto Voice", "category": "auto", "language": "multilingual"},
    {"voice_id": "design_female_young", "id": "design_female_young", "name": "Design: Female Young", "category": "design", "language": "multilingual"},
    {"voice_id": "design_male_young", "id": "design_male_young", "name": "Design: Male Young", "category": "design", "language": "multilingual"},
    {"voice_id": "design_female_old", "id": "design_female_old", "name": "Design: Female Old", "category": "design", "language": "multilingual"},
    {"voice_id": "design_male_old", "id": "design_male_old", "name": "Design: Male Old", "category": "design", "language": "multilingual"},
    {"voice_id": "clone", "id": "clone", "name": "Voice Clone (requires ref_audio)", "category": "clone", "language": "multilingual"},
]

_DESIGN_PRESETS: Dict[str, str] = {
    "design_female_young": "female, young",
    "design_male_young": "male, young",
    "design_female_old": "female, old",
    "design_male_old": "male, old",
}


class VoiceSettings(BaseModel):
    speed: float = 1.0


class StreamTTSRequest(BaseModel):
    text: str
    model_id: str = ""
    voice_settings: Optional[VoiceSettings] = None


class OpenAITTSRequest(BaseModel):
    model: str = ""
    model_id: str = ""
    input: str = ""
    text: str = ""
    voice: str = ""
    voice_id: str = ""
    response_format: str = "wav"
    speed: float = 1.0
    voice_settings: Optional[VoiceSettings] = None


def resolve_omnivoice_mode(voice_id: str) -> Dict[str, str]:
    """Map a voice_id string to OmniVoice generation mode and instruct text."""
    vid = (voice_id or "auto").strip()
    lower = vid.lower()
    if lower in ("", "auto", "default"):
        return {"mode": "auto"}
    if lower == "clone":
        raise HTTPException(
            status_code=400,
            detail="Voice cloning ('clone') requires ref_audio upload, which is not yet supported.",
        )
    if lower in _DESIGN_PRESETS:
        return {"mode": "design", "instruct": _DESIGN_PRESETS[lower]}
    if lower.startswith("design:"):
        instruct = vid[len("design:") :].strip()
        if not instruct:
            return {"mode": "auto"}
        return {"mode": "design", "instruct": instruct}
    return {"mode": "auto"}


def tensor_to_pcm16(audio_output: Any) -> bytes:
    """Convert OmniVoice tensor/list output to 16-bit signed mono PCM bytes."""
    item = audio_output[0] if isinstance(audio_output, (list, tuple)) else audio_output
    if hasattr(item, "detach"):
        arr = item.detach().cpu().float().numpy()
    else:
        arr = np.asarray(item, dtype=np.float32)
    arr = np.atleast_1d(np.squeeze(arr))
    if arr.ndim > 1:
        arr = arr[0]
    if arr.size == 0:
        raise RuntimeError("PyTorch TTS model returned empty audio")
    samples_int16 = (np.clip(arr, -1.0, 1.0) * 32767.0).astype(np.int16)
    return samples_int16.tobytes()


def pcm_to_wav_bytes(pcm_bytes: bytes, sample_rate: int = 24000) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(pcm_bytes)
    buf.seek(0)
    return buf.read()


def _synthesize_pcm(text: str, voice_id: str) -> bytes:
    if not text or not text.strip():
        raise HTTPException(status_code=400, detail="text/input is empty")
    if model is None:
        raise HTTPException(status_code=503, detail="PyTorch TTS model not initialized")

    mode_cfg = resolve_omnivoice_mode(voice_id)
    logger.info(
        "Synthesizing with %s (mode=%s, voice_id=%r, chars=%d)",
        MODEL_NAME,
        mode_cfg["mode"],
        voice_id,
        len(text),
    )
    try:
        if mode_cfg["mode"] == "design":
            audio = model.generate(text=text, instruct=mode_cfg["instruct"])
        else:
            audio = model.generate(text=text)
        return tensor_to_pcm16(audio)
    except HTTPException:
        raise
    except Exception as exc:
        logger.exception("PyTorch TTS synthesis failed (voice_id=%r): %s", voice_id, exc)
        raise HTTPException(status_code=500, detail=f"{type(exc).__name__}: {exc}")


@app.get("/health")
async def health():
    return {
        "status": "ok",
        "model": MODEL_NAME,
        "hf_repo": HF_REPO,
        "type": BACKEND_TYPE,
        "backend": "pytorch",
        "sample_rate": SAMPLE_RATE,
        "temporary": True,
    }


@app.get("/v1/models")
async def list_models():
    return {
        "models": [
            {
                "id": MODEL_NAME,
                "model_id": MODEL_NAME,
                "name": MODEL_NAME,
                "backend": BACKEND_TYPE,
                "hf_repo": HF_REPO,
            }
        ]
    }


@app.get("/v1/voices")
async def list_voices():
    return {"voices": OMNIVOICE_VOICES}


@app.post("/v1/text-to-speech/{voice_id}/stream")
async def stream_tts(
    voice_id: str,
    request: StreamTTSRequest,
    output_format: str = Query(default="pcm_24000"),
):
    pcm_bytes = _synthesize_pcm(request.text, voice_id)
    if output_format.startswith("wav"):
        return Response(content=pcm_to_wav_bytes(pcm_bytes, SAMPLE_RATE), media_type="audio/wav")
    return Response(
        content=pcm_bytes,
        media_type="audio/pcm",
        headers={
            "Content-Type": f"audio/pcm;rate={SAMPLE_RATE};encoding=signed-int;bits=16",
            "x-audio-sample-rate": str(SAMPLE_RATE),
            "x-audio-format": "s16le",
            "x-audio-channels": "1",
        },
    )


@app.post("/v1/audio/speech")
async def openai_speech(request: OpenAITTSRequest):
    resolved_text = request.input or request.text
    resolved_voice = request.voice or request.voice_id or "auto"
    pcm_bytes = _synthesize_pcm(resolved_text, resolved_voice)
    if request.response_format.lower() == "pcm":
        return Response(
            content=pcm_bytes,
            media_type="audio/pcm",
            headers={
                "Content-Type": f"audio/pcm;rate={SAMPLE_RATE};encoding=signed-int;bits=16",
                "x-audio-sample-rate": str(SAMPLE_RATE),
                "x-audio-format": "s16le",
                "x-audio-channels": "1",
            },
        )
    return Response(content=pcm_to_wav_bytes(pcm_bytes, SAMPLE_RATE), media_type="audio/wav")


def _ensure_package(pip_package: str, import_name: str) -> None:
    if not pip_package:
        return
    try:
        importlib.import_module(import_name)
    except ImportError:
        logger.info("Installing missing PyTorch TTS package: %s", pip_package)
        subprocess.check_call([sys.executable, "-m", "pip", "install", pip_package])


def _load_model(hf_repo: str, backend_type: str) -> Any:
    import torch

    if backend_type == "omnivoice":
        from omnivoice import OmniVoice

        device = "cuda:0" if torch.cuda.is_available() else "cpu"
        dtype = torch.float16 if torch.cuda.is_available() else torch.float32
        logger.info("Loading OmniVoice (%s) on %s (%s)...", hf_repo, device, dtype)
        return OmniVoice.from_pretrained(hf_repo, device_map=device, dtype=dtype)

    raise ValueError(f"Unsupported PyTorch TTS backend: {backend_type}")


def main() -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    parser = argparse.ArgumentParser(description="load-tts PyTorch FastAPI server")
    parser.add_argument("--model-name", required=True)
    parser.add_argument("--hf-repo", required=True)
    parser.add_argument("--backend", default="omnivoice")
    parser.add_argument("--pip-package", default="")
    parser.add_argument("--sample-rate", type=int, default=24000)
    parser.add_argument("--port", type=int, required=True)
    args = parser.parse_args()

    global model, MODEL_NAME, HF_REPO, BACKEND_TYPE, SAMPLE_RATE
    MODEL_NAME = args.model_name
    HF_REPO = args.hf_repo
    BACKEND_TYPE = args.backend
    SAMPLE_RATE = args.sample_rate

    _ensure_package(args.pip_package, args.backend)
    model = _load_model(args.hf_repo, args.backend)
    logger.info("PyTorch model loaded: %s (%s), sample_rate=%s", MODEL_NAME, BACKEND_TYPE, SAMPLE_RATE)
    uvicorn.run(app, host="0.0.0.0", port=args.port)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
