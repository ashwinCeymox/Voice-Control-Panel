# REQUEST TO THE AGENT: build `docs/PROJECT_REFERENCE.md` (one complete reference file, then stop)

## 1. Purpose
The owner works with a reviewer (Claude) who cannot see the repo or the machines. Today the reviewer has to ask for one fact at a time. Produce **one markdown file** that gives the reviewer everything needed to answer questions about this project without further lookups: structure, git state, services, configuration, scripts, tests, and open issues.

Output file: `docs/PROJECT_REFERENCE.md` (commit on the current branch). Also print the full file content in your final message so the owner can paste or attach it.

## 2. Rules (non-negotiable)
- **Read-only task.** No code changes, no config changes, no service restarts, no network calls except local read-only commands. Documentation and one new file only.
- **Never print secrets.** For `.env` and any config: list **key names only**, never values. No tokens, API keys, passwords, or key material. If a command could echo a secret, do not run it.
- **Write from the actual repo.** Open files and run commands; do not write from memory. Every fact that came from a command gets the command in a short "Source" note. Anything you could not verify is marked `UNVERIFIED` with the reason. Anything not run on this machine (for example the Linux pod) is marked `NOT RUN HERE`.
- **Use repo-relative paths.** No `/Users/...` paths in the file.
- No push, no merge, no tag, no deleting anything.

## 3. Required sections (in this order)

### 3.1 Snapshot
Date and time, machine (Mac or pod), OS, Python and Node versions, current branch, HEAD hash.

### 3.2 Git details
Run and paste the (trimmed) output of:
- `git remote -v` (note the remote is named `orgin` on the Mac and may be `origin` on the pod)
- `git branch -vv`, `git tag -n`, `git status --short`
- `git log --oneline -30` and `git log --oneline --decorate bridge-relay-v1..HEAD`
- `git diff --stat bridge-relay-v1..HEAD | tail -5`
- What is on the remote branch versus local (ahead/behind), and the list of everything ever pushed to `main` and to `feat/stt-stream-native` (hashes, dates, summary).
- Untracked files and whether each is intentionally untracked.
- `.gitignore` highlights (what is ignored and why it matters: `.env`, `data/`, `models/`, `tmp/`, `arch/`, `.venv/`).

### 3.3 Directory tree
Annotated tree to depth 3 for `app/`, `services/`, `scripts/`, `scripts/lib/`, `frontend/src/`, `tests/`, `docs/`, and the top-level folders (`models/`, `data/`, `backends/`, `tmp/`, `.run`, `.pids`, `logs`). Exclude `node_modules`, `.venv`, `.git`, `__pycache__`, `frontend/dist` internals and model weight files (list the folder and file names only). One line per important file saying what it does.

### 3.4 Architecture and request flow
Short text plus an ASCII diagram: browser / API client → gateway `:8000` → LocalAI `:8080`, local-tts `:8880`, Sherpa `:8088`, streaming bridge `:8089` → engine worker. Say which ports are public and which are loopback. Describe the three paths: batch STT, voice turn (LLM then TTS), native streaming STT (WebSocket `/v1/audio/transcriptions/stream`, with registry `transports` and the calibration gate).

### 3.5 Service table
For each of LocalAI, local-tts, Sherpa, the gateway (uvicorn), the streaming bridge, and the parakeet worker: port, start command and the script/function that runs it, stop mechanism (PID file path), log file location, health URL, config files, and thread/CPU settings (`threads:` in YAML, `OMP_*`, nice, affinity). Include how to restart **only one** service safely with the existing PID-file functions in `scripts/lib/services.sh`; if no script exists, say so.

### 3.6 Configuration reference
Table of every setting relevant to streaming: `STT_STREAM_NATIVE_ENABLED`, `STREAMING_BRIDGE_*`, `STREAMING_NATIVE_*`, the calibration thresholds and file location, default value, and which file defines it (`app/core/config.py` line numbers). `.env` key names present (names only). Where the model YAML files live and the relevant lines (`backend`, `threads`).

### 3.7 Scripts catalogue
Every file in `scripts/` and `scripts/lib/`: one-line purpose, arguments, whether it is safe to run (read-only / changes state), and whether it is pod-only.

### 3.8 Tests
Exact command and result of the latest full unit run (passed, failed, deselected). The names of the 12 known failures and why they fail. Test file list with counts per file. How the hermetic fixture works (`tests/conftest.py`).

### 3.9 Streaming engine details
Engine interface, the `ParakeetNativeEngine`, the worker (ld.so loader, ABI 11 check), library path resolution, model path, protocol events (`transcript.partial`, `transcript.completed`, `stream.paused`, `stream.resumed`, error and close codes), the join rule for token pieces, voice-busy pause and catch-up (buffer bound, catch-up rate), calibration method and pass rule with thresholds.

### 3.10 Evidence and decisions log
Table of all measured results with source file or command: S0, S0b, calibration runs (both pods), smoke test output, test counts. Then the list of design decisions with a one-line rationale each (port 8089 internal, registry-based routing, host-gated calibration, explicit fallback off by default, shared context with lock, separate worker process).

### 3.11 Known issues and risks
Honest list: what failed, what is unverified, what has never run on the pod (soak, canary, UI path), the security items (dev default keys in tests and canary fallback, `?api_key=` in the WebSocket URL, `.env.example` contents), the misspelled remote name, and anything you suspect is wrong.

### 3.12 Pod versus Mac differences
Paths, library folders, flags, which scripts only work on the pod, what you cannot run from the Mac.

### 3.13 Runbook pointers
Link to `docs/POD_VALIDATION.md`, `docs/STREAMING_BRIDGE.md`, `docs/STREAMING_BRIDGE_CHANGES.md`, `docs/REVIEW_PACK.md`, and say whether each is current.

### 3.14 Open questions for the owner
Anything you could not decide or verify.

## 4. Quality bar
- Accurate over complete: write `UNVERIFIED` rather than guess.
- Tables for lists of facts, short prose for explanations. No marketing language.
- Run a final check: `grep -nEi "(token|key|secret|password)=[^ ]{6,}" docs/PROJECT_REFERENCE.md` must print nothing, and `grep -n "/Users/" docs/PROJECT_REFERENCE.md` must print nothing. Show both results.

## 5. Companion script (also required)
Create `scripts/ops-map.sh`: read-only, safe on the pod. It prints the commit hash, `git status --short`, `nproc`, processes for LocalAI, local-tts, the gateway, the bridge and its workers (pid, ppid, start time, thread count, and the `OMP_*` / `GOMP_*` variables read from `/proc/<pid>/environ`), the PID files in `.run` and `.pids`, the model YAML folder listing with any `threads:` lines, the calibration file name with its `status`, `passed` and `admitted_streams` fields, listening ports (`ss -ltnp`), and `.env` key names only. It must never print values of tokens, keys or passwords, and must never kill, write or modify anything. Add a short test that the script passes `bash -n` and prints no `.env` values (use a temporary `.env` with a fake secret).

## 6. Report, then stop
Report: file paths, commit hash, the two grep results, a list of every `UNVERIFIED` and `NOT RUN HERE` item, and the full text of `docs/PROJECT_REFERENCE.md`. Do not push.
