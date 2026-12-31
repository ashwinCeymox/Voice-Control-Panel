#!/usr/bin/env bash
# Isolated venv for the Indic Parler-TTS test. Never touches system Python, Maya or local-tts.
set -euo pipefail
VENV="${PARLER_VENV:-/agent/parler/.venv}"
[ -x "${VENV}/bin/python" ] || python3 -m venv "${VENV}"
"${VENV}/bin/pip" install \
  "torch==2.8.0" "torchaudio==2.8.0" soundfile soxr "numba>=0.61" "llvmlite>=0.44" \
  "sentencepiece==0.2.0" hf_transfer fastapi "uvicorn[standard]" \
  "parler_tts @ git+https://github.com/huggingface/parler-tts.git@d108732cd57788ec86bc857d99a6cabd66663d68"
"${VENV}/bin/python" -c "import torch, soundfile, soxr, sentencepiece, fastapi, uvicorn, parler_tts; assert torch.cuda.is_available(), 'no GPU'; print('OK torch', torch.__version__)"
