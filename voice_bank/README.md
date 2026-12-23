# Persistent Voice Bank (`voice_bank/`)

This directory stores **designed (synthetic)** speaker reference profiles so they survive RunPod pod recreations.

## Layout
```
voice_bank/<profile_id>/
  ref.wav     # 3-10 s clean 24 kHz mono PCM WAV
  ref.txt     # exact transcript of ref.wav
  meta.json   # {"name", "language", "gender", "source": "designed", "instruct", "created_at"}
```

Both `tools/load_tts/backends/pytorch_server.py` (OmniVoice) and `tools/load_tts/backends/maya2_server.py` (Maya 2) read `voice_bank/` and `models/tts/voices/` (with `models/tts/voices/` taking precedence for local overrides).

## Privacy Rule
- **NEVER commit recorded real-person voices (`"source": "recorded"`)** to git.
- Keep recorded voices in `models/tts/voices/` only, backed by a persistent volume if needed across pod recreations.
