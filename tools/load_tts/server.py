"""Standalone FastAPI server for a single sherpa-onnx TTS model.

Launched by cli.py's `start` command as a subprocess.
Usage: python -m tools.load_tts.server --model-dir <path> --model-type <type> --port <port>
"""

from __future__ import annotations

import argparse
import io
import logging
from pathlib import Path
import wave

from fastapi import FastAPI, HTTPException
from fastapi.responses import Response
import numpy as np
from pydantic import BaseModel
import sherpa_onnx
import uvicorn

logger = logging.getLogger("load_tts.server")

app = FastAPI(title="load-tts")

tts = None
MODEL_NAME = ""
MODEL_TYPE = ""
SAMPLE_RATE = 0


class TTSRequest(BaseModel):
    model: str = ""
    input: str
    voice: str = "default"
    response_format: str = "wav"  # wav or pcm
    speed: float = 1.0


@app.post("/v1/audio/speech")
async def synthesize(request: TTSRequest):
    """OpenAI-compatible TTS endpoint."""
    if not request.input.strip():
        raise HTTPException(400, "input is empty")
    if tts is None:
        raise HTTPException(503, "TTS engine not initialized")

    audio = tts.generate(request.input, sid=0, speed=request.speed)
    if audio.samples is None or len(audio.samples) == 0 or audio.sample_rate <= 0:
        raise HTTPException(
            500,
            "TTS generation produced empty audio (model may require lexicon.txt or an espeak-ng frontend)",
        )
    samples_int16 = (np.clip(np.array(audio.samples), -1.0, 1.0) * 32767).astype(np.int16)

    if request.response_format.lower() == "pcm":
        return Response(content=samples_int16.tobytes(), media_type="audio/pcm")

    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(audio.sample_rate)
        wf.writeframes(samples_int16.tobytes())
    buf.seek(0)
    return Response(content=buf.read(), media_type="audio/wav")


@app.get("/v1/voices")
async def list_voices():
    """List available voices for this model."""
    return {"voices": [{"id": "default", "name": "Default"}]}


@app.get("/health")
async def health():
    return {
        "status": "ok",
        "model": MODEL_NAME,
        "type": MODEL_TYPE,
        "sample_rate": SAMPLE_RATE,
        "temporary": True,
    }


def _find_first(root: Path, pattern: str) -> str:
    matches = sorted(p for p in root.rglob(pattern) if ".cache" not in p.parts)
    return str(matches[0]) if matches else ""


def build_tts_config(model_dir: str, model_type: str) -> sherpa_onnx.OfflineTtsConfig:
    """Build sherpa-onnx OfflineTtsConfig for the given model directory and type."""
    root = Path(model_dir)
    mtype = model_type.strip().lower()
    model_cfg = sherpa_onnx.OfflineTtsModelConfig()

    tokens = _find_first(root, "tokens.txt")
    lexicon = _find_first(root, "lexicon.txt")
    espeak_dirs = sorted(p for p in root.rglob("espeak-ng-data") if p.is_dir() and ".cache" not in p.parts)
    data_dir = str(espeak_dirs[0]) if espeak_dirs else ""
    onnx_files = sorted(p for p in root.rglob("*.onnx") if ".cache" not in p.parts)

    if mtype in ("piper", "vits"):
        if not onnx_files:
            raise FileNotFoundError(f"No .onnx file found in {model_dir}")
        model_cfg.vits.model = str(onnx_files[0])
        model_cfg.vits.tokens = tokens
        if lexicon:
            model_cfg.vits.lexicon = lexicon
        if data_dir:
            model_cfg.vits.data_dir = data_dir
    elif mtype == "kokoro":
        if not onnx_files:
            raise FileNotFoundError(f"No .onnx file found in {model_dir}")
        model_cfg.kokoro.model = str(onnx_files[0])
        voices_bin = _find_first(root, "voices.bin")
        if voices_bin:
            model_cfg.kokoro.voices = voices_bin
        if tokens:
            model_cfg.kokoro.tokens = tokens
        if lexicon:
            model_cfg.kokoro.lexicon = lexicon
        if data_dir:
            model_cfg.kokoro.data_dir = data_dir
    elif mtype == "matcha":
        vocoder = _find_first(root, "*vocoder*.onnx")
        acoustic = next(
            (str(p) for p in onnx_files if "vocoder" not in p.name.lower()),
            "",
        )
        if not acoustic or not vocoder:
            raise FileNotFoundError(f"Matcha requires acoustic and vocoder .onnx files in {model_dir}")
        model_cfg.matcha.acoustic_model = acoustic
        model_cfg.matcha.vocoder = vocoder
        if tokens:
            model_cfg.matcha.tokens = tokens
        if lexicon:
            model_cfg.matcha.lexicon = lexicon
        if data_dir:
            model_cfg.matcha.data_dir = data_dir
    else:
        raise ValueError(
            f"Model type '{model_type}' is not supported by installed sherpa-onnx {sherpa_onnx.__version__}."
        )

    return sherpa_onnx.OfflineTtsConfig(model=model_cfg)


def main() -> int:
    parser = argparse.ArgumentParser(description="load-tts FastAPI server")
    parser.add_argument("--model-dir", required=True)
    parser.add_argument("--model-type", required=True)
    parser.add_argument("--port", type=int, required=True)
    args = parser.parse_args()

    global tts, MODEL_NAME, MODEL_TYPE, SAMPLE_RATE

    MODEL_NAME = Path(args.model_dir).name
    MODEL_TYPE = args.model_type

    config = build_tts_config(args.model_dir, args.model_type)
    tts = sherpa_onnx.OfflineTts(config)
    SAMPLE_RATE = tts.sample_rate

    logger.info("Model loaded: %s (%s), sample_rate=%s", MODEL_NAME, MODEL_TYPE, SAMPLE_RATE)
    uvicorn.run(app, host="0.0.0.0", port=args.port)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
