# PLAN FOR THE AGENT: new branch `feat/stt-stream-native` (port 8089, native streaming STT)

Owner requirement (fixed):
1. The models are **STT models** that are **downloaded through LocalAI** (the gallery install flow stays as it is).
2. These models get their **own WebSocket (WSS) streaming endpoint**, served by the service on port 8089, behind the gateway.
3. Roll back what is **unnecessary** from the relay-bridge work. Build the new branch for `:8089`.

This plan wins over earlier bridge plans for this branch. `port-stt.md` still applies for safety rules and anything this plan does not change.

## 0. Standing boundaries (unchanged, read first)
- No push. No force operations. No `git reset --hard`, no deleting branches or tags, no deleting `.env`, data, models, `arch` or `.venv`. No killing by port (recorded PIDs only).
- No secrets in output, logs or git. Credentials only at the terminal.
- Do not touch Sherpa service code, batch STT behavior, or the voice pipeline. With the new flag off, the platform behaves exactly as it does today.
- Do not edit LocalAI config and do not restart LocalAI.
- One change per commit; tests passing before each commit.
- Stop after each phase gate below and report.

## 1. Architecture decisions
- **Port 8089 is internal only** (loopback). On RunPod only port 8000 is public, so "a separate WSS endpoint" means a **separate gateway path** that forwards to `:8089`. Clients never connect to `:8089` directly.
- **Public route:** keep `WS /v1/audio/transcriptions/stream` as the one public route; the gateway picks the backend from the model's registry `transports` (`ws_stream_native` goes to Sherpa `:8088` or the new service `:8089`, depending on which engine the model uses). Existing clients do not change.
  - If the owner wants a distinct path for these models as well, add `WS /v1/stt/stream` as an alias that requires the same auth, scope (`stt_stream`) and limits. Ask the owner; default is **no new public path**.
- **Engine:** the new service uses the model's own **streaming session** (parakeet.cpp: begin, feed 16 kHz audio, finalize). No re-sending of growing audio. Nothing goes through LocalAI's batch route.
- **Model source:** read-only access to LocalAI's model folder (path from `.env`, see `../LocalAI/models/` in the data pack). Discover models from LocalAI's model config files where the backend is `parakeet-cpp`. The service never downloads, deletes or edits model files. Installing from the gallery stays on the existing admin route.
- **Eligible models:** only those the engine supports. Known candidates: `parakeet-cpp-realtime_eou_120m-v1`, `parakeet-cpp-nemotron-3.5-asr-streaming-0.6b`. `parakeet-cpp-realtime-scene`: unknown, test it before listing. Whisper has no streaming mode and is not eligible.
- **Keep the host gate idea, simplified:** calibration decides how many streams a host can serve (`admitted_streams`); the service refuses beyond that with `BRIDGE_BUSY`.

## 2. Phase S0: feasibility on the pod (read-only, NO repo changes, then STOP)
Run on the RunPod pod, in the same shell that reaches LocalAI. Put scripts under `tmp/agent/s0/` only.
Answer each question with a measured result:
1. Is the parakeet.cpp streaming interface usable here? Find the shared library LocalAI already loads (`libparakeet.so`) and the header with the `stream_begin / stream_feed / stream_finalize / stream_free` functions. Report the paths and the model-loading call. Try, in this order: ctypes on the existing library; the `parakeet-cli ... --stream` command if present. Do not build or install anything without owner approval; if nothing runs, say exactly what is missing.
2. Does it run on the **installed** EOU and Nemotron files? Feed `tests/fixtures/audio/quiet_normal_speech.wav` in 100 to 200 ms chunks. Print each partial and the final. Check the text is correct and partials grow over time.
3. Latency: time from the chunk that contains a word to the partial that includes it.
4. **Concurrency:** can one loaded model serve several streams at once (shared context, separate sessions), or does each stream need its own loaded copy? Test 1, 2, 3 streams in parallel threads. Report correctness and timing. This decides how many streams one process can host.
5. CPU and memory per stream (RSS before, with 1 stream, with 3 streams).
6. Interference: run the voice-turn test (LLM then TTS, 20 turns) with 0 and with 1 native stream running. Report median, p95, max. Compare with the earlier relay numbers.
7. `parakeet-cpp-realtime-scene`: does streaming work, yes or no.
8. LocalAI model config format: show how to find, for each installed STT model, its backend and model file name (paths only, no secrets).

Report as a table with a verdict per question and a recommendation (GO, CONDITIONAL GO, NO-GO) with numbers. **Stop. Do not create the branch or change the repo until the owner approves S0.**

## 3. Phase S1: archive and branch (after S0 approval)
Non-destructive. Do exactly this:
1. `git status` must be clean. Show it.
2. `git tag bridge-relay-v1 HEAD` (archives the whole relay work).
3. `git switch -c feat/stt-stream-native` from the current HEAD.
4. Produce a table from `git diff --name-status pre-bridge..HEAD`: every file, with a classification **KEEP / REMOVE / ADAPT** and a one-line reason. Use the guide below; verify each against the real code. Show the table to the owner before removing anything.

Classification guide:
| Area | Decision |
|---|---|
| Server skeleton (FastAPI app, loopback guard, internal token, health), token script | KEEP |
| Gateway client and routing by registry transports, explicit fallback rules | KEEP (ADAPT labels: `native` for these models) |
| Start/stop/preflight scripts, PID handling, `.env` keys | KEEP (ADAPT names if needed) |
| Admin kill switch route and UI toggle | KEEP |
| Registry fields and UI badges | KEEP (ADAPT: no "simulated" for these models) |
| Calibration (host fingerprint, admitted_streams, gate) | ADAPT to measure native streams |
| Scheduler | ADAPT: keep max-streams admission, voice-busy signal and idle timeouts; remove re-decode priority and stale-partial logic |
| Relay engine: window re-decode loop, text aligner (confirmed vs tentative), energy-based segmenting, FakeLocalAI, LocalAI HTTP client inside the bridge | REMOVE from this branch (stays in tag `bridge-relay-v1`) |
| Spike and benchmark scripts for relay (`measure_bridge_latency.py`, B1 reports) | REMOVE from the branch tree; keep reports under `docs/reports/` only if small and useful |
| Tests tied to removed code | REMOVE with the code; keep tests for kept parts |
| Docs | KEEP the changes doc and operator guide; mark the relay design as archived in the tag |

After the owner approves the table, remove files in small commits (`git rm`), one group per commit, running the full unit suite after each. Required: the same pass counts as the last known good run minus only tests that were deleted with their code; zero new failures; the same 12 known live-Sherpa failures (list names).

## 4. Phase S2: native engine
- `engines/` interface: `load(model)`, `open_stream()`, `feed(pcm16)`, `finalize()`, `close()`. One real engine: `parakeet_native` (ctypes over the library found in S0, or the command-line process, whichever S0 proved).
- Convert incoming 16-bit PCM to the format the engine expects. Reject other sample rates with a clear error.
- Events map to the existing public event schema (`app/schemas/events.py`): partial, final segment, completed, end-of-utterance marker if exposed. New fields only as optional, documented.
- Concurrency per S0 findings: a hard stream cap (`admitted_streams`), per-stream task, `BRIDGE_BUSY` with `retry_after_ms` when full, close code 1013. Idle and maximum stream time limits. Clean shutdown frees sessions (no leaks; add a test).
- Voice-turn protection: if S0 showed interference, buffer audio during the voice turn and catch up afterward (the engine decodes much faster than real time); never drop audio. Make it configurable.
- Fake engine for tests, no model needed.

## 5. Phase S3: gateway and registry
- `transports` for eligible models: `ws_stream_native` plus a way to say which backend (Sherpa or new service). Routing by registry, never by model-name string.
- Models page and agent settings show **Live (native)** for these models. No "simulated" wording for them.
- Flag `STT_STREAM_NATIVE_ENABLED` (default false) plus the existing admin runtime toggle. With the flag off the platform is unchanged (prove with a before/after of the model list and a native-stream request).

## 6. Phase S4: scripts and docs
- Start/stop integrated with the existing scripts, PID-only; preflight passes when the flag is off.
- Update `docs/STREAMING_BRIDGE_CHANGES.md` (or a new file) with the corrected facts: what is archived, what is new, how to enable, calibrate, roll back (`git switch` to the previous branch or tag, flag off).

## 7. Phase S5: tests, soak, canary
- Unit tests with the fake engine (protocol, auth, limits, cleanup, voice-busy catch-up, idle timeouts).
- A soak run on the pod with real models, N streams for 10 minutes: memory flat, no leaked sessions, partial latency and CPU numbers reported.
- Canary: flag on for one model, one stream, real speech from a browser through the gateway over WSS; show the events received.

## 8. Report format at each gate
Table: item, evidence (command and output summary), status. State what you could not run and why. List files touched. Show full-suite counts versus the last good run. Then stop and wait for the owner.
