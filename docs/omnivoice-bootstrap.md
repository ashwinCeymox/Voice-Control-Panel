# OmniVoice & Fresh-Pod Bootstrap Runbook

## Fresh Pod Setup (3 Commands)

> **Important:** The repo `.venv` has no `torch`. OmniVoice (`load-tts` PyTorch backend) runs under **system Python (`/usr/bin/python3`)**.

```bash
cd /agent/Voice-Control-Panel && git pull
/usr/bin/python3 scripts/bootstrap_pod.py
# Start the stack with your normal start script, then verify Qwen:
python scripts/diagnose_qwen.py
```

`bootstrap_pod.py` is idempotent: it installs `huggingface_hub` for system Python, aligns `torchaudio` to the `local-tts` venv's `torch` (`--no-deps`), ensures `qwen_tts` is installed, patches `local-tts/src/local_tts/server/models.py` (with `.bak` backup), registers OmniVoice (~3 GB) if missing, and pins `engine_source="pypi"`.

## Engine Selection & Benchmark Verdict (NVIDIA A40)

| Engine | EN Median | ML Median | Attention | Status |
| :--- | :---: | :---: | :---: | :--- |
| **PyPI `omnivoice 0.2.1`** | **1.09s** | **1.07s** | `sdpa` (bf16) | **Recommended / Default** |
| Fork `0.1.3` `@94c3710` | 1.33s (+22%) | 1.39s (+30%) | `eager` (flex-attn failed) | **Not recommended** |

- **Default:** `OMNIVOICE_ENGINE=pypi` (`omnivoice`)
- **Fork (not recommended):** `OMNIVOICE_ENGINE=fork` (`omnivoice @ git+https://github.com/groxaxo/omnivoice-streaming@94c3710a13247cc9dd46df55dbfab6d4fc5237da` + `--no-deps inflect pysbd`)

The `pytorch_server.py` startup path checks for the fork-only symbol `_build_block_mask_document_ids` in `omnivoice.models.omnivoice`. When switching sources, it runs:

```bash
pip install --no-deps --force-reinstall --break-system-packages <spec>
pip check
```

(`--no-deps` avoids re-resolving `torch` / `torchaudio` on the pod.)

## Pod Startup

```bash
# PyPI (default)
export OMNIVOICE_ENGINE=pypi
python -m tools.load_tts start omnivoice

# Or pinned fork (or pass --engine fork)
export OMNIVOICE_ENGINE=fork
python -m tools.load_tts start omnivoice --engine fork
```

## Pod Benchmark (`/tmp/bench.sh`)

```bash
# A: PyPI engine
export OMNIVOICE_ENGINE=pypi
python -m tools.load_tts stop omnivoice && python -m tools.load_tts start omnivoice
sleep 45 && bash /tmp/bench.sh pypi

# B: fork engine
export OMNIVOICE_ENGINE=fork
python -m tools.load_tts stop omnivoice && python -m tools.load_tts start omnivoice
sleep 60 && bash /tmp/bench.sh fork

paste /tmp/bench_pypi.txt /tmp/bench_fork.txt
```

## Automated A/B Benchmark (`scripts/bench_omnivoice.py`)

```bash
cd /agent/Voice-Control-Panel && git pull
python scripts/bench_omnivoice.py pypi
python scripts/bench_omnivoice.py fork
python scripts/bench_omnivoice.py compare
```

Then start the winning engine:
```bash
python -m tools.load_tts stop OmniVoice && python -m tools.load_tts start OmniVoice --engine <winner>
```

## Instant Rollback

```bash
export OMNIVOICE_ENGINE=pypi
python -m tools.load_tts stop omnivoice && python -m tools.load_tts start omnivoice
```
