# Agent Task: Implement `load-tts` CLI Tool

## Branch
Work on the CURRENT branch (`feat/multi-engine-tts`).
Commit when all tests pass.

## Overview
Build a lightweight CLI tool called `load-tts` that lets us download ONNX TTS models
from HuggingFace and run them as temporary TTS services. This is for testing new models
quickly before promoting them to permanent Docker services.

The tool has 3 files and 6 CLI commands. Keep it minimal — this is a temporary/experimental feature.

## File Layout

```
tools/load_tts/
├── __init__.py       # empty
├── cli.py            # CLI entry point (6 commands)
├── inspector.py      # HuggingFace repo inspection + download
└── server.py         # Thin FastAPI server wrapping sherpa-onnx
```

Also create/update:
- `models/tts/` directory for downloaded models
- `models/tts/registry.json` for tracking installed models
- Add `huggingface_hub>=0.20.0` to `requirements.txt`

## 1. inspector.py — HuggingFace Inspection + Download

### Model Type Detection

Use filename pattern matching against known sherpa-onnx model families:

```python
SIGNATURES = {
    "omnivoice": ["omnivoice_backbone", "omnivoice_decoder"],
    "kokoro":    ["kokoro", "tokens.txt"],
    "piper":     ["MODEL_CARD"],         # + any .onnx file
    "vits":      ["vits", "tokens.txt"],
    "matcha":    ["matcha", "vocoder"],
    "cosyvoice": ["cosyvoice"],
}
```

### Functions to implement:

```python
from huggingface_hub import HfApi, hf_hub_download
from pathlib import Path
import json

def inspect_repo(hf_url: str) -> dict:
    """
    Given a HuggingFace URL like "https://huggingface.co/OpenVoiceOS/phoonnx-omnivoice"
    or just "OpenVoiceOS/phoonnx-omnivoice":
    
    1. Parse repo_id from URL
    2. Use HfApi().list_repo_files(repo_id) to get file list
    3. Run detect_type() against filenames
    4. Parse README for language info (look for `language:` in YAML frontmatter)
    5. Calculate total download size from HfApi().repo_info()
    
    Returns:
    {
        "repo_id": "OpenVoiceOS/phoonnx-omnivoice",
        "model_type": "omnivoice",           # or None if unknown
        "files": ["omnivoice_backbone.onnx", ...],
        "onnx_files": ["omnivoice_backbone.onnx", ...],  # only .onnx files
        "total_size_mb": 2600,
        "languages": ["multilingual"],        # from README frontmatter
        "license": "Apache-2.0",              # from repo info
        "is_onnx": True,                      # has at least one .onnx file
    }

def detect_type(repo_files: list[str]) -> str | None:
    """Match filenames against SIGNATURES. Return best match or None."""
    ...

def download_model(repo_id: str, target_dir: Path, onnx_only: bool = True) -> Path:
    """
    Download model files from HuggingFace to target_dir.
    If onnx_only=True, only download .onnx, .onnx_data, tokens.txt, 
    lexicon.txt, config.json, MODEL_CARD files. Skip READMEs, demos, etc.
    
    Use hf_hub_download() for each file (supports resume).
    Returns the model directory path.
    """
    ...
```

### Validation checks (run before download):

1. **Is ONNX?** — repo must contain at least one `.onnx` file. If not: print error and exit.
2. **Known type?** — if detect_type() returns None, ask user: "Could not auto-detect model type. What is it? [piper/kokoro/vits/omnivoice/matcha/cosyvoice/skip]"
3. **Size check** — print total download size and ask for confirmation if > 1GB.

---

## 2. cli.py — 6 Commands

Use Python's `argparse` (no extra dependencies). Entry point: `python -m tools.load_tts <command>`.

### Commands:

```python
def cmd_add(args):
    """
    Usage: python -m tools.load_tts add <huggingface-url> [--type TYPE] [--languages LANG]
    
    1. Call inspect_repo(url)
    2. Print inspection results (type, size, languages, license)
    3. If not ONNX: print "ERROR: No ONNX files found. Only ONNX models are supported." and exit
    4. If type unknown and --type not given: prompt user to pick type
    5. Ask confirmation: "Download X MB? [y/n]"
    6. Call download_model() → saves to models/tts/<model-name>/
    7. Create entry in registry.json with status "stopped"
    8. Print: "Installed. Run: python -m tools.load_tts start <name>"
    """

def cmd_list(args):
    """
    Usage: python -m tools.load_tts list
    
    Read registry.json and print table:
    
    NAME              TYPE        PORT   STATUS     SIZE
    phoonnx-omnivoice omnivoice   8891   running    2.6 GB
    piper-lessac      piper       -      stopped    75 MB
    """

def cmd_start(args):
    """
    Usage: python -m tools.load_tts start <name> [--port PORT]
    
    1. Read model from registry.json
    2. If already running: print "Already running on :PORT" and exit
    3. Auto-assign port from range 8890-8899 if --port not given
       (scan registry for used ports, pick next free one)
    4. Start server.py as a subprocess (subprocess.Popen, detached):
       python -m tools.load_tts.server --model-dir <path> --model-type <type> --port <port>
    5. Wait up to 30s for health check (GET http://localhost:PORT/health)
    6. Update registry.json with port, pid, status="running"
    7. Print: "Started <name> on :PORT"
    8. Print: "Endpoint: http://localhost:PORT/v1/audio/speech"
    """

def cmd_stop(args):
    """
    Usage: python -m tools.load_tts stop <name> [--force]
    
    1. Read model from registry.json
    2. If not running: print "Not running" and exit
    3. Send SIGTERM (or SIGKILL if --force) to PID
    4. Wait up to 10s for process to exit
    5. Update registry.json: status="stopped", pid=null
    6. Print: "Stopped <name> (was on :PORT)"
    """

def cmd_remove(args):
    """
    Usage: python -m tools.load_tts remove <name>
    
    1. If running: call cmd_stop first
    2. Delete model directory (models/tts/<name>/)
    3. Remove entry from registry.json
    4. Print: "Removed <name>"
    """

def cmd_info(args):
    """
    Usage: python -m tools.load_tts info <name>
    
    Print detailed model info from registry:
    - Name, type, HF URL, path, size
    - Languages, license
    - Status, port, PID (if running)
    - Endpoint URL (if running)
    """
```

### Registry format (`models/tts/registry.json`):

```json
{
  "phoonnx-omnivoice": {
    "repo_id": "OpenVoiceOS/phoonnx-omnivoice",
    "model_type": "omnivoice",
    "model_dir": "models/tts/phoonnx-omnivoice",
    "languages": ["multilingual"],
    "license": "Apache-2.0",
    "size_mb": 2600,
    "port": null,
    "pid": null,
    "status": "stopped",
    "installed_at": "2026-12-15T13:30:00Z"
  }
}
```

---

## 3. server.py — FastAPI TTS Server

A thin wrapper around sherpa-onnx that serves the OpenAI-compatible `/v1/audio/speech` endpoint.

```python
"""
Standalone FastAPI server for a single sherpa-onnx TTS model.
Launched by cli.py's `start` command as a subprocess.

Usage: python -m tools.load_tts.server --model-dir <path> --model-type <type> --port <port>
"""

import argparse
import io
import wave
import logging
import numpy as np
import sherpa_onnx
import uvicorn
from fastapi import FastAPI, HTTPException
from pydantic import BaseModel

logger = logging.getLogger("load_tts.server")

app = FastAPI(title="load-tts")

# Global — set during startup
tts = None
MODEL_NAME = ""
MODEL_TYPE = ""
SAMPLE_RATE = 0

class TTSRequest(BaseModel):
    model: str = ""
    input: str
    voice: str = "default"
    response_format: str = "wav"      # wav or pcm
    speed: float = 1.0

@app.post("/v1/audio/speech")
async def synthesize(request: TTSRequest):
    """OpenAI-compatible TTS endpoint"""
    if not request.input.strip():
        raise HTTPException(400, "input is empty")
    
    # sherpa-onnx generate
    # NOTE: use tts.generate(request.input, sid=0, speed=request.speed)
    # sid (speaker id) = 0 for default voice
    # The return is an object with .samples (numpy float32 array) and .sample_rate
    
    audio = tts.generate(request.input, sid=0, speed=request.speed)
    
    # Convert to WAV bytes
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)  # 16-bit
        wf.setframerate(audio.sample_rate)
        samples_int16 = (np.array(audio.samples) * 32767).astype(np.int16)
        wf.writeframes(samples_int16.tobytes())
    buf.seek(0)
    
    from fastapi.responses import Response
    return Response(content=buf.read(), media_type="audio/wav")

@app.get("/v1/voices")
async def list_voices():
    """List available voices for this model"""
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

def build_tts_config(model_dir: str, model_type: str) -> sherpa_onnx.OfflineTtsConfig:
    """
    Build sherpa-onnx config based on model type.
    
    IMPORTANT: Each model type needs different config fields.
    
    For VITS/Piper:
        config.model.vits.model = "<model_dir>/<name>.onnx"
        config.model.vits.tokens = "<model_dir>/tokens.txt"
        config.model.vits.lexicon = "<model_dir>/lexicon.txt"  # if exists
    
    For Kokoro:
        config.model.kokoro.model = "<model_dir>/<name>.onnx"
        config.model.kokoro.voices = "<model_dir>/voices.bin"  # if exists
        config.model.kokoro.tokens = "<model_dir>/tokens.txt"
    
    For OmniVoice:
        # Check sherpa-onnx docs for OmniVoice config — this was added in Apr 2026
        # Likely needs backbone + decoder ONNX paths
        # The agent should check sherpa-onnx source/docs for the exact field names
    
    For Matcha-
        config.model.matcha.acoustic_model = "<model_dir>/matcha-*.onnx"
        config.model.matcha.vocoder = "<model_dir>/vocoder.onnx"
        config.model.matcha.tokens = "<model_dir>/tokens.txt"
    
    The agent MUST check the installed sherpa-onnx version's Python API to get
    the exact config field names. Run:
        python -c "import sherpa_onnx; help(sherpa_onnx.OfflineTtsConfig)"
    to discover the available config fields.
    """
    ...

def main():
    parser = argparse.ArgumentParser()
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
    
    logger.info(f"Model loaded: {MODEL_NAME} ({MODEL_TYPE}), sample_rate={SAMPLE_RATE}")
    
    uvicorn.run(app, host="0.0.0.0", port=args.port)

if __name__ == "__main__":
    main()
```

---

## 4. Dependencies

Add to `requirements.txt`:
```
huggingface_hub>=0.20.0
```

sherpa-onnx is already there (`sherpa-onnx>=1.10.35`).

---

## 5. Testing

After implementation, verify:

### Test 1: Inspect a repo (no download)
```bash
cd /path/to/local-voice-agent
python -c "from tools.load_tts.inspector import inspect_repo; import json; print(json.dumps(inspect_repo('csukuangfj/vits-piper-en_US-lessac-medium'), indent=2))"
```
Expected: should detect type "piper", list .onnx files, show size.

### Test 2: CLI list (empty)
```bash
python -m tools.load_tts list
```
Expected: empty table or "No models installed"

### Test 3: CLI add (small model — Piper, ~75MB)
```bash
python -m tools.load_tts add csukuangfj/vits-piper-en_US-lessac-medium
```
Expected: downloads to models/tts/vits-piper-en_US-lessac-medium/, entry in registry.json

### Test 4: CLI start
```bash
python -m tools.load_tts start vits-piper-en_US-lessac-medium
```
Expected: server starts on port 8890, health check passes

### Test 5: TTS synthesis
```bash
curl -X POST http://localhost:8890/v1/audio/speech \
  -H "Content-Type: application/json" \
  -d '{"input": "Hello world, this is a test.", "voice": "default"}' \
  --output test.wav
# Play or check: file test.wav should be audio/wav
```

### Test 6: CLI stop
```bash
python -m tools.load_tts stop vits-piper-en_US-lessac-medium
```
Expected: process stops, port freed, registry updated

### Test 7: CLI remove
```bash
python -m tools.load_tts remove vits-piper-en_US-lessac-medium
```
Expected: files deleted, registry entry removed

---

## Constraints

- **DO NOT** push — commit locally only
- **DO NOT** modify any existing files in `app/` or `services/` — this is a standalone tool
- **DO NOT** delete `.env`, `data/`, `models/weights/`, `.venv`
- **DO NOT** modify the gateway or localtts_client.py — this is independent
- Keep the tool self-contained in `tools/load_tts/`
- Port range: 8890-8899 (10 slots max for test models)
- Registry file: `models/tts/registry.json`
- Model downloads: `models/tts/<model-name>/`

## Commit Message
```
feat(tools): add load-tts CLI for testing ONNX TTS models from HuggingFace

Temporary tool to download, validate, and serve sherpa-onnx compatible
TTS models from HuggingFace repos. Supports auto-detection of model type
(piper, kokoro, vits, omnivoice, matcha, cosyvoice), port management
(range 8890-8899), and OpenAI-compatible /v1/audio/speech endpoint.

Commands: add, list, start, stop, remove, info
```
