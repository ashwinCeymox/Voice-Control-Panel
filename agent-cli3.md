# MESSAGE TO THE AGENT: B4 accepted, start B5 (gateway routing, bridge stays off by default)

Authoritative plan: `port-stt.md`. This message adds decisions on top of it.
B4 is accepted: 257 passed, 12 failed (same 12 as the B0 baseline), no regressions. Do B5 only. Stop after the report. No B6.

## 0. The one rule that matters most
**With `STREAMING_BRIDGE_ENABLED=false` (the default), the gateway must behave exactly as it does today**: same routes, same responses, same events, same fallbacks, same errors. Sherpa native streaming, batch STT and the voice pipeline must not change in any observable way. The bridge code path must not even be imported or opened when the flag is off.
Prove it with tests, not statements (section 5).

## 1. Standing boundaries (unchanged)
- No push. No deleting `.env`, data, models, `arch` or `.venv`. No killing by port. No secrets in output, logs or git.
- Do not edit LocalAI config or restart it. Do not touch Sherpa service code.
- One change per commit, tests passing before each commit.
- Work on the machine you are on; do not assume LocalAI is reachable. Use fakes for the bridge and LocalAI in tests.

## 2. What to build (B5)

### 2.1 Registry transports instead of name checks
- Each registry entry gets a `transports` list with values `batch_http`, `ws_stream_native`, `ws_stream_bridge`.
- Sherpa streaming models: `batch_http` is not claimed unless they already work in batch today; they get `ws_stream_native`.
- LocalAI STT models that work in batch today (Parakeet, Whisper and so on): keep `batch_http`; add `ws_stream_bridge` **only** when the bridge is enabled **and** a passing calibration file exists for this host and model (use the existing calibration check from B4; do not duplicate its logic).
- Routing in `streaming_stt_client.py` (or wherever the gateway chooses a backend) must read `transports`. **No model-name string matching** for routing decisions. If you find existing name-based checks, leave them as they are for the native path; do not widen them.
- Existing registry consumers (API responses, frontend) must still work if `transports` is absent. Keep the field additive. If the existing API response schema is frozen, add `transports` only where the schema allows it and say what you did.

### 2.2 Gateway to bridge path
When a client opens `/v1/audio/transcriptions/stream` for a model whose chosen transport is `ws_stream_bridge`:
- Connect to `STREAMING_BRIDGE_WS_URL` with the internal token (header, never in the URL, never logged).
- Forward audio and control messages; map bridge events to the **existing** public event schema in `app/schemas/events.py`. Do not invent new public event types. If a bridge field has no place in the public schema (for example `degraded`, `revised`), add it only as an optional field and say so.
- Respect the existing `MAX_ACTIVE_STT_STREAMS` and scope checks (`stt_stream`) exactly as today. Bridge admission (`admitted_streams`) is checked on top, not instead.
- On `BRIDGE_NOT_CALIBRATED`, `BRIDGE_BUSY`, connection failure or timeout: **explicit fallback only**.
  - If `STREAMING_BRIDGE_FALLBACK_TO_BATCH=true`: tell the client first with a clear event (`stream.fallback` with `reason`), then use batch.
  - If false (default): return a clear error to the client with the bridge's code. Never fall back silently.
- Clean up on client disconnect: close the bridge socket, no leaked streams.

### 2.3 voice_busy signal
- The gateway already knows when an LLM or TTS request is in flight. Send `voice_busy_start` and `voice_busy_end` to `POST /internal/voice-signal` (loopback plus token).
- **Only when the bridge is enabled.** When disabled, send nothing and do no extra work.
- It must be fire-and-forget with a short timeout. A bridge outage, slowness or error must **never** delay or fail a voice turn. Add a test for exactly that (bridge down, voice turn still succeeds with no added latency beyond a small constant).
- Make start and end robust: end must be sent even if the LLM or TTS call raises (use finally). Count overlapping turns (a counter, not a boolean) so one turn ending does not clear the flag for another.

### 2.4 Model listing and labels
- The model listing exposes a streaming mode field for the UI: `native`, `simulated`, or `none`.
  - `simulated` only when the bridge transport is actually available (enabled and calibrated).
- No frontend work in this phase. Just the data.

### 2.5 Config
- Use the existing `STREAMING_BRIDGE_*` settings. Do not add new defaults unless unavoidable; list any you add.
- Add a small helper `bridge_available(model)` (enabled flag, token present, calibration passing). Use it everywhere; no scattered checks.

## 3. Out of scope
Scripts (`start-all.sh`, `stop-all.sh`, `preflight.sh`), UI labels, soak tests, canary: those are B6 onward. Do not touch them.

## 4. Tests to add (small and focused)
- Flag off: routing for native Sherpa models and batch models is identical to before (assert the chosen transport and that no bridge client object is created).
- Flag on, calibration passing (stub the check): bridge transport chosen for a LocalAI STT model; native Sherpa still goes native.
- Flag on, calibration missing or failing: `ws_stream_bridge` is not offered; request gets the explicit error (or the announced fallback when the fallback flag is true).
- `BRIDGE_BUSY` and connection refused: explicit error or announced fallback, never silent.
- Event mapping: bridge partial, segment final and completed map to the existing public events; unknown bridge fields do not break the schema.
- Disconnect cleanup: bridge socket closed, no leaked task.
- Voice signal: sent only when enabled; sent in finally; counter handles overlap; bridge down does not fail or noticeably delay a voice turn.
- Token never appears in logs (capture log output in the test).
- Existing public API responses unchanged when the flag is off (compare against a stored snapshot of the response for the model list and the stream error shapes).

## 5. Parity evidence (required in the report)
- Full suite: `.venv/bin/pytest tests/unit/ -q --tb=short`. Required: the same 12 failures (list the names and show they match the B0 list), zero new failures, passed count = 257 + your new tests.
- `git diff --stat HEAD~N..HEAD` for B5: list every file touched. For each file outside the new bridge client code and tests, give one line on why.
- A before and after of the model listing and one native-stream request with the flag off, using fakes, showing identical output.

## 6. Run on the pod (give commands, the owner runs them)
At the end of your report, include the exact commands for the owner to run on the RunPod pod, in order, each with what output to expect:
1. generate the token (the script from B4)
2. run calibration: `bash scripts/bridge-calibrate.sh --model parakeet-cpp-realtime-scene`
3. start the bridge by hand (give the command; there is no start script until B6)
4. show the `BRIDGE_NOT_CALIBRATED` rejection from a test client
5. the read-only native probe, in the same shell that reaches LocalAI
Say explicitly that nothing is pushed and how the code gets onto the pod (the owner decides; do not push).

## 7. Report format, then stop
Table: item, evidence (command and output summary), status. Then the full-suite counts, the list of files touched, and anything you could not do and why. **Stop and wait for the owner. Do not start B6.**
