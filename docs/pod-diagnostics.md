# Pod Diagnostics (`scripts/diagnose_qwen.py`)

Read-only diagnostic script for Qwen TTS across `local-tts` (`:8880`) and the FastAPI gateway (`:8000`).

## Usage

```bash
cd /agent/Voice-Control-Panel && git pull
python scripts/diagnose_qwen.py
```

Optional gateway check (requires `VCP_API_KEY`; never printed):

```bash
export VCP_API_KEY="<your-api-key>"
python scripts/diagnose_qwen.py
```

Optional custom `local-tts` root (defaults to `/agent/local-tts`):

```bash
LOCAL_TTS_ROOT=../local-tts python scripts/diagnose_qwen.py
```

Exits `0` if all non-skipped checks pass (`PASS`/`WARN`/`SKIP`), or `1` if any check reports `FAIL`.
