# OmniVoice Pod Bootstrap & Engine Switching

`tools/load_tts` supports switching the OmniVoice package source between upstream PyPI and the pinned `groxaxo/omnivoice-streaming` fork (`94c3710a13247cc9dd46df55dbfab6d4fc5237da`).

## Engine Selection

- **Default:** `OMNIVOICE_ENGINE=pypi` (`omnivoice`)
- **Fork:** `OMNIVOICE_ENGINE=fork` (`omnivoice @ git+https://github.com/groxaxo/omnivoice-streaming@94c3710a13247cc9dd46df55dbfab6d4fc5237da`)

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
