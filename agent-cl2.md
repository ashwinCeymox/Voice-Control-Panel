# MESSAGE TO THE AGENT: B4 closeout (do this before B5; no new features)

Your B2 to B4 work is accepted in principle: scope respected, no push, small commits, honest in-flight-decode note, host gate and loopback guard in place. Several things in the report are predicted or unverified, not measured. Close them now. Do not start B5.

## 1. Prove nothing else changed (run and show output)
- Run the **full** unit suite `.venv/bin/pytest tests/unit/ -q --tb=short` and compare the pass/fail counts with the B0 baseline recorded in `docs/EVIDENCE.md`. You only ran two files (21 tests); that is not parity. Report: baseline counts, current counts, any difference.
- `git diff --stat pre-bridge..HEAD` and list every file outside `services/streaming_bridge/`, `tests/unit/test_streaming_bridge_*`, `scripts/bridge-calibrate.sh`. Expected: only `app/core/config.py` and docs. If anything else changed, explain or revert.
- Show the exact diff of `app/core/config.py`. It must only add `STREAMING_BRIDGE_*` fields with the agreed defaults.

## 2. Internal token (security-critical, verify and show)
Your report says the token is "auto-generated securely if unset". If that is generated **per process at startup**, the gateway and the bridge will each get a different token and authentication will fail, or a token will end up logged.
- State where the token is generated and stored. Required behaviour: generated **once**, written only to `.env` (mode 600) by a script or setup step, never printed, never logged, never in git.
- Show (without printing the value) that: the server refuses to start when no token is configured, the token comparison uses `hmac.compare_digest`, and no log line or health response contains it.
- Fix it if it does not meet this.

## 3. Loopback guard
Confirm it uses the **socket peer address**, not `X-Forwarded-For` or `Host` headers. Add a test that a request with a spoofed forwarding header from a non-loopback peer is rejected (use the test client's client-address override).

## 4. Missing tests from the plan (add them, keep them small)
- bounded pause: partials held during `voice_busy`, released after the pause cap with the widened step (use a fake clock, no real sleeps)
- cancel and disconnect cleanup: no leaked decode slot, queued jobs removed
- partial and final timeouts (`final_degraded`)
- finals still run while `voice_busy` is true
- WebSocket auth failure (missing or wrong token) closes the socket
- loopback rejection (section 3)
- parity test: it must read the parameters from the **real batch STT provider code path** (import or inspect it), not compare against a copy of constants written in the test

## 5. Calibration: run it for real, do not predict it
Run on this pod, with the model that is actually installed:
`bash scripts/bridge-calibrate.sh --model parakeet-cpp-realtime-scene`
(Your plan used `parakeet-cpp-realtime_eou_120m-v1`; it is not installed. Do not install anything.)
Report the real output: baseline p50/p95, 1-stream p50/p95, decode times at 6 s and 15 s, host fingerprint, verdict, and the path of the JSON written. Then prove the gate: start the bridge, open a stream for that model, and show the `BRIDGE_NOT_CALIBRATED` error. If calibration unexpectedly **passes**, say so plainly and show the numbers; do not massage the threshold.
Also make sure of these details:
- The result file records `admitted_streams` (the highest stream count that passed; for a 1-stream test that is 1 at most). The server must enforce it, never admitting more than `min(admitted_streams, STREAMING_BRIDGE_MAX_STREAMS)`.
- The fingerprint changes when the host changes (CPU model, core count, quota, GPU present or not), so moving to a GPU pod forces a fresh calibration.
- The file lives under the data directory and is gitignored (show `git check-ignore`).

## 6. Native probe
"Operation not permitted" means the probe ran in the wrong environment or the sandbox blocked it. Run it once where LocalAI is reachable (the same shell that ran the benchmarks). One line of result. If it is still unknown, say why in one line and leave it.

## 7. Report format, then stop
Short table: item, evidence (command and output summary), status (done, fixed, not possible). End with the full-suite counts before and after. Wait for the owner. **Do not start B5.**

Standing boundaries remain: no push, no deleting `.env`, data, models, `arch` or `.venv`, no killing by port, no secrets in output, do not touch LocalAI config or restart it, do not touch Sherpa, batch STT or the voice pipeline.
