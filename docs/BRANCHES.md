# Branching & Release Workflow

## Branches

| Branch | Purpose |
|---|---|
| `live` | Production stack: Gateway, Control Panel, LocalAI (LLM/STT), streaming STT, and `local-tts` (Kokoro, Pocket, Kitten, Qwen) with install-time `torchaudio` alignment. |
| `develop` | Everything in `live`, plus `tools/load_tts`, OmniVoice, Maya 2, `voice_bank/`, and `scripts/bootstrap_pod.py`. |
| `feat/multi-engine-tts` | Pre-split rollback anchor (`pre-split-2026-12-30` tag). |

## Rules

- **Fix for live:** commit on `live`, then merge `live` into `develop` (`git switch develop && git merge live`).
- **New work:** commit on `develop` only.
- **Promoting a feature** (e.g. Maya 2) to `live`: do it as a separate reviewed task/PR. **Never merge all of `develop` into `live`**, because that would bring all `load-tts` tooling and spike scripts back onto `live`.
- **Release tags:** tag each release on `live` (for example `live-2026-12-30`) so rollback is a single `git checkout`.

## Pod Startup

- **New live pod:**
  ```bash
  git switch live && ./start.sh
  ```
- **New develop pod:**
  ```bash
  git switch develop && ./start.sh && python3 scripts/bootstrap_pod.py
  ```
