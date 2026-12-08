#!/usr/bin/env python3
"""
API Audit Script — Execute all gateway endpoints and record results.
Produces a Markdown file with curl commands + responses for documentation.

Usage (on RunPod pod):
    cd /workspace/local-voice-agent
    python3 scripts/api_audit.py

Output: /mnt/user-data/outputs/api-audit-results.md
"""

import httpx
import json
import time
import os
import sys
from datetime import datetime, timezone

# ─── Config ────────────────────────────────────────────────────
GATEWAY = os.environ.get("GATEWAY_URL", "http://127.0.0.1:8000")
# Read API key from .env file
API_KEY = None
ENV_PATH = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), ".env")
if os.path.exists(ENV_PATH):
    with open(ENV_PATH) as f:
        for line in f:
            line = line.strip()
            if line.startswith("ADMIN_API_KEY="):
                API_KEY = line.split("=", 1)[1].strip().strip('"').strip("'")
                break

if not API_KEY:
    print("ERROR: Could not find ADMIN_API_KEY in .env")
    print("Set ADMIN_API_KEY in .env or pass via: GATEWAY_API_KEY=xxx python3 scripts/api_audit.py")
    API_KEY = os.environ.get("GATEWAY_API_KEY", "")
    if not API_KEY:
        sys.exit(1)

OUTPUT_PATH = os.environ.get("AUDIT_OUTPUT_PATH", "/mnt/user-data/outputs/api-audit-results.md")
MASKED_KEY = "***"

# ─── Endpoint Definitions ─────────────────────────────────────
# (method, path, auth_required, description, body_or_none, content_type)
ENDPOINTS = [
    # ── Health & System ──
    ("GET", "/health/live", False, "Liveness probe", None, None),
    ("GET", "/health/ready", False, "Readiness probe — backend status", None, None),
    ("GET", "/metrics", False, "Prometheus metrics", None, None),
    ("GET", "/resources", True, "Host CPU/RAM/GPU resources (admin)", None, None),

    # ── Models & Capabilities ──
    ("GET", "/v1/models", True, "Unified model registry — all models", None, None),
    ("GET", "/v1/models?task=stt", True, "Models filtered by task=stt", None, None),
    ("GET", "/v1/models?task=tts", True, "Models filtered by task=tts", None, None),
    ("GET", "/v1/models?task=llm", True, "Models filtered by task=llm", None, None),
    ("GET", "/v1/models?task=stt&kind=streaming", True, "STT models — streaming only", None, None),
    ("GET", "/v1/models/stt", True, "Aggregated STT models from all backends", None, None),
    ("GET", "/v1/capabilities", True, "Platform capabilities overview", None, None),
    ("GET", "/v1/models/installed", True, "Installed models (admin)", None, None),
    ("GET", "/v1/admin/models", True, "Full admin model registry", None, None),

    # ── Providers ──
    ("GET", "/v1/providers", True, "Configured provider defaults", None, None),

    # ── TTS / Voices ──
    ("GET", "/v1/voices", True, "List all Kokoro TTS voices", None, None),
    ("GET", "/v1/tts/models", True, "List available TTS models", None, None),
    ("POST", "/v1/text-to-speech/stream", True, "TTS stream — default voice",
     {"text": "Hello, this is a test.", "model_id": "kokoro"}, "application/json"),
    ("POST", "/v1/text-to-speech/af_heart/stream", True, "TTS stream — af_heart voice",
     {"text": "Testing voice af_heart.", "model_id": "kokoro"}, "application/json"),

    # ── LLM Chat ──
    ("POST", "/v1/chat/completions", True, "LLM chat completion (non-streaming)",
     {
         "model": "llama-3.2-1b-instruct:q4_k_m",
         "messages": [{"role": "user", "content": "Say hello in one sentence."}],
         "stream": False,
         "max_tokens": 50
     }, "application/json"),

    # ── Agents ──
    ("GET", "/v1/agents", True, "List voice agents", None, None),

    # ── Admin: API Keys ──
    ("GET", "/v1/admin/keys", True, "List API keys (admin)", None, None),

    # ── Admin: Usage ──
    ("GET", "/v1/admin/usage/summary", True, "Usage summary (admin)", None, None),

    # ── Admin: Settings ──
    ("GET", "/v1/admin/settings/stt", True, "Streaming STT settings (admin)", None, None),

    # ── Gallery ──
    ("GET", "/v1/gallery/models", True, "LocalAI gallery models", None, None),
]

# ─── Helpers ───────────────────────────────────────────────────


def build_curl(method, url, auth, body=None, content_type=None, is_binary_response=False):
    """Build the equivalent curl command string (with masked key)."""
    parts = ["curl -s"]
    if method != "GET":
        parts.append(f"-X {method}")
    if auth:
        parts.append(f'-H "Authorization: Bearer {MASKED_KEY}"')
    if content_type:
        parts.append(f'-H "Content-Type: {content_type}"')
    if body:
        parts.append(f"-d '{json.dumps(body, separators=(',', ':'))}'")
    if is_binary_response:
        parts.append("--output response.bin")
    parts.append(f'"{url}"')
    if not is_binary_response:
        parts.append("| python3 -m json.tool")
    return " \\\n  ".join(parts)


def execute_endpoint(client, method, path, auth, body, content_type):
    """Execute an endpoint and return (status, time_ms, response_text, is_binary)."""
    url = f"{GATEWAY}{path}"
    headers = {}
    if auth:
        headers["Authorization"] = f"Bearer {API_KEY}"
    if content_type:
        headers["Content-Type"] = content_type

    start = time.monotonic()
    try:
        if method == "GET":
            r = client.get(url, headers=headers, timeout=15)
        elif method == "POST":
            if body:
                r = client.post(url, headers=headers, json=body, timeout=30)
            else:
                r = client.post(url, headers=headers, timeout=30)
        elif method == "PUT":
            r = client.put(url, headers=headers, json=body, timeout=15)
        elif method == "DELETE":
            r = client.delete(url, headers=headers, timeout=15)
        elif method == "PATCH":
            r = client.patch(url, headers=headers, json=body, timeout=15)
        else:
            return (0, 0, f"Unsupported method: {method}", False)

        elapsed = int((time.monotonic() - start) * 1000)

        ct = r.headers.get("content-type", "")
        if "audio" in ct or "octet-stream" in ct:
            return (r.status_code, elapsed, f"[Binary audio: {len(r.content)} bytes, content-type: {ct}]", True)

        if "text/plain" in ct:
            text = r.text
            if len(text) > 2000:
                text = text[:2000] + f"\n\n... (truncated, {len(r.text)} total characters)"
            return (r.status_code, elapsed, text, False)

        try:
            parsed = r.json()
            formatted = json.dumps(parsed, indent=2, ensure_ascii=False)
            if len(formatted) > 5000:
                formatted = formatted[:5000] + f"\n\n... (truncated, full response: {len(json.dumps(parsed))} characters)"
            return (r.status_code, elapsed, formatted, False)
        except Exception:
            text = r.text[:3000] if len(r.text) > 3000 else r.text
            return (r.status_code, elapsed, text, False)

    except httpx.ConnectError:
        elapsed = int((time.monotonic() - start) * 1000)
        return (0, elapsed, "CONNECTION REFUSED — service not running", False)
    except httpx.TimeoutException:
        elapsed = int((time.monotonic() - start) * 1000)
        return (0, elapsed, "TIMEOUT — no response within limit", False)
    except Exception as e:
        elapsed = int((time.monotonic() - start) * 1000)
        return (0, elapsed, f"ERROR: {type(e).__name__}: {e}", False)


def generate_silent_wav(path, duration_s=1, sample_rate=16000):
    """Generate a silent WAV file for batch STT testing."""
    import struct
    num_samples = sample_rate * duration_s
    data_size = num_samples * 2
    with open(path, "wb") as f:
        f.write(b"RIFF")
        f.write(struct.pack("<I", 36 + data_size))
        f.write(b"WAVE")
        f.write(b"fmt ")
        f.write(struct.pack("<I", 16))
        f.write(struct.pack("<H", 1))
        f.write(struct.pack("<H", 1))
        f.write(struct.pack("<I", sample_rate))
        f.write(struct.pack("<I", sample_rate * 2))
        f.write(struct.pack("<H", 2))
        f.write(struct.pack("<H", 16))
        f.write(b"data")
        f.write(struct.pack("<I", data_size))
        f.write(b"\x00" * data_size)
    return path


# ─── Main ──────────────────────────────────────────────────────

def main():
    os.makedirs(os.path.dirname(OUTPUT_PATH), exist_ok=True)
    timestamp = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")

    results = []
    client = httpx.Client(follow_redirects=True)

    print(f"API Audit — {GATEWAY}")
    print(f"  Output: {OUTPUT_PATH}")
    print(f"  Key: {MASKED_KEY}")
    print()

    for i, (method, path, auth, desc, body, ct) in enumerate(ENDPOINTS, 1):
        label = f"[{i}/{len(ENDPOINTS) + 2}]"
        print(f"  {label} {method} {path} ... ", end="", flush=True)

        status, ms, response_text, is_binary = execute_endpoint(client, method, path, auth, body, ct)
        curl_cmd = build_curl(method, f"{GATEWAY}{path}", auth, body, ct, is_binary)

        status_emoji = "✅" if 200 <= status < 300 else ("⚠️" if status == 0 else "❌")
        print(f"{status_emoji} {status} ({ms}ms)")

        results.append({
            "method": method,
            "path": path,
            "description": desc,
            "auth": auth,
            "curl": curl_cmd,
            "status": status,
            "time_ms": ms,
            "response": response_text,
            "is_binary": is_binary,
            "body": body,
        })

    # ── Batch STT with silent WAV ──
    print(f"  [{len(ENDPOINTS) + 1}/{len(ENDPOINTS) + 2}] POST /v1/audio/transcriptions ... ", end="", flush=True)
    wav_path = "/tmp/audit_silent.wav"
    generate_silent_wav(wav_path)
    start = time.monotonic()
    try:
        with open(wav_path, "rb") as f:
            r = client.post(
                f"{GATEWAY}/v1/audio/transcriptions",
                headers={"Authorization": f"Bearer {API_KEY}"},
                files={"file": ("test.wav", f, "audio/wav")},
                data={"model": "whisper-base", "language": "en"},
                timeout=30
            )
        elapsed = int((time.monotonic() - start) * 1000)
        try:
            resp_text = json.dumps(r.json(), indent=2)
        except Exception:
            resp_text = r.text[:3000]
        status_emoji = "✅" if 200 <= r.status_code < 300 else "❌"
        print(f"{status_emoji} {r.status_code} ({elapsed}ms)")
        results.append({
            "method": "POST",
            "path": "/v1/audio/transcriptions",
            "description": "Batch STT transcription (1s silent WAV)",
            "auth": True,
            "curl": f'curl -s -X POST \\\n  -H "Authorization: Bearer {MASKED_KEY}" \\\n  -F "file=@test.wav" \\\n  -F "model=whisper-base" \\\n  -F "language=en" \\\n  "{GATEWAY}/v1/audio/transcriptions" | python3 -m json.tool',
            "status": r.status_code,
            "time_ms": elapsed,
            "response": resp_text,
            "is_binary": False,
            "body": None,
        })
    except Exception as e:
        elapsed = int((time.monotonic() - start) * 1000)
        print(f"❌ ERROR ({elapsed}ms)")
        results.append({
            "method": "POST",
            "path": "/v1/audio/transcriptions",
            "description": "Batch STT transcription (1s silent WAV)",
            "auth": True,
            "curl": f'curl -s -X POST -H "Authorization: Bearer {MASKED_KEY}" -F "file=@test.wav" -F "model=whisper-base" "{GATEWAY}/v1/audio/transcriptions"',
            "status": 0,
            "time_ms": elapsed,
            "response": f"ERROR: {e}",
            "is_binary": False,
            "body": None,
        })

    # ── Auth Ticket ──
    print(f"  [{len(ENDPOINTS) + 2}/{len(ENDPOINTS) + 2}] POST /v1/auth/ticket ... ", end="", flush=True)
    start = time.monotonic()
    try:
        r = client.post(
            f"{GATEWAY}/v1/auth/ticket",
            headers={"Authorization": f"Bearer {API_KEY}"},
            timeout=10
        )
        elapsed = int((time.monotonic() - start) * 1000)
        try:
            resp_json = r.json()
            if "ticket" in resp_json:
                resp_json["ticket"] = "***"
            resp_text = json.dumps(resp_json, indent=2)
        except Exception:
            resp_text = r.text[:1000]
        status_emoji = "✅" if 200 <= r.status_code < 300 else "❌"
        print(f"{status_emoji} {r.status_code} ({elapsed}ms)")
        results.append({
            "method": "POST",
            "path": "/v1/auth/ticket",
            "description": "Issue 60s single-use WebSocket auth ticket",
            "auth": True,
            "curl": f'curl -s -X POST \\\n  -H "Authorization: Bearer {MASKED_KEY}" \\\n  "{GATEWAY}/v1/auth/ticket" | python3 -m json.tool',
            "status": r.status_code,
            "time_ms": elapsed,
            "response": resp_text,
            "is_binary": False,
            "body": None,
        })
    except Exception as e:
        elapsed = int((time.monotonic() - start) * 1000)
        print(f"❌ ERROR ({elapsed}ms)")
        results.append({
            "method": "POST",
            "path": "/v1/auth/ticket",
            "description": "Issue 60s single-use WebSocket auth ticket",
            "auth": True,
            "curl": f'curl -s -X POST -H "Authorization: Bearer {MASKED_KEY}" "{GATEWAY}/v1/auth/ticket"',
            "status": 0,
            "time_ms": elapsed,
            "response": f"ERROR: {e}",
            "is_binary": False,
            "body": None,
        })

    client.close()

    # ── Write Markdown ──
    print(f"\nWriting {OUTPUT_PATH} ...")

    with open(OUTPUT_PATH, "w") as md:
        md.write("# API Audit Results\n\n")
        md.write(f"> Generated: {timestamp}  \n")
        md.write(f"> Gateway: `{GATEWAY}`  \n")
        md.write(f"> API Key: `{MASKED_KEY}`  \n\n")

        md.write("## Summary\n\n")
        md.write("| # | Method | Endpoint | Status | Time | Description |\n")
        md.write("|---|--------|----------|--------|------|-------------|\n")
        for i, r in enumerate(results, 1):
            status_str = f"✅ {r['status']}" if 200 <= r['status'] < 300 else (f"⚠️ {r['status']}" if r['status'] == 0 else f"❌ {r['status']}")
            md.write(f"| {i} | `{r['method']}` | `{r['path']}` | {status_str} | {r['time_ms']}ms | {r['description']} |\n")

        md.write("\n---\n\n")

        md.write("## Detailed Results\n\n")
        for i, r in enumerate(results, 1):
            md.write(f"### {i}. `{r['method']} {r['path']}`\n\n")
            md.write(f"**{r['description']}**  \n")
            md.write(f"Auth required: {'Yes' if r['auth'] else 'No'}  \n")
            md.write(f"Status: `{r['status']}` · Response time: `{r['time_ms']}ms`\n\n")

            if r.get("body"):
                md.write("**Request Body:**\n```json\n")
                md.write(json.dumps(r["body"], indent=2))
                md.write("\n```\n\n")

            md.write("**curl command:**\n```bash\n")
            md.write(r["curl"])
            md.write("\n```\n\n")

            md.write("**Response:**\n```json\n")
            md.write(r["response"])
            md.write("\n```\n\n")

            md.write("---\n\n")

        md.write("## WebSocket Endpoints (Not Executed — Require Interactive Session)\n\n")

        md.write("### Streaming STT\n")
        md.write("`WebSocket /v1/audio/transcriptions/stream` (scope: `stt`)\n\n")
        md.write("**Connect:**\n```bash\n")
        md.write("# Get a ticket first\n")
        md.write(f'TICKET=$(curl -s -X POST -H "Authorization: Bearer $API_KEY" {GATEWAY}/v1/auth/ticket | python3 -c "import sys,json; print(json.load(sys.stdin)[\'ticket\'])")\n\n')
        md.write("# Connect with wscat\n")
        md.write('wscat -c "ws://127.0.0.1:8000/v1/audio/transcriptions/stream?ticket=$TICKET"\n')
        md.write("```\n\n")
        md.write("**Protocol:**\n```json\n")
        md.write("// Client → Server:\n")
        md.write('{"type": "stream.start", "model": "parakeet-cpp-realtime_eou_120m-v1", "language": "en", "format": "pcm_s16le", "sample_rate": 16000}\n')
        md.write("// Then send binary PCM audio frames (16kHz, mono, s16le)\n")
        md.write('{"type": "audio.commit"}  // finalize\n\n')
        md.write("// Server → Client:\n")
        md.write('{"type": "stream.ready", "stream_id": "..."}\n')
        md.write('{"type": "transcript.partial", "seq": 1, "confirmed": "...", "tentative": "...", "text": "..."}\n')
        md.write('{"type": "segment.final", "segment_id": 0, "text": "..."}\n')
        md.write('{"type": "transcript.completed", "text": "...", "model_used": "...", "duration": 2.4}\n')
        md.write("```\n\n")

        md.write("### Full-Duplex Voice Agent\n")
        md.write("`WebSocket /v1/voice/stream` (scope: `voice`)\n\n")
        md.write("**Connect:**\n```bash\n")
        md.write('wscat -c "ws://127.0.0.1:8000/v1/voice/stream?ticket=$TICKET&vad_engine=silero"\n')
        md.write("```\n\n")
        md.write("**Protocol:** Bidirectional audio streaming (STT → LLM → TTS) with barge-in support.\n\n")

        md.write("---\n\n")

        md.write("## Download This File from RunPod\n\n")
        md.write("```bash\n")
        md.write("# Option 1: Using RunPod CLI\n")
        md.write(f"runpodctl receive {OUTPUT_PATH}\n\n")
        md.write("# Option 2: Using SCP (replace POD_ID and PORT)\n")
        md.write(f"scp -P $SSH_PORT root@$POD_IP:{OUTPUT_PATH} ./api-audit-results.md\n\n")
        md.write("# Option 3: Copy via RunPod web terminal\n")
        md.write(f"cat {OUTPUT_PATH} | pbcopy  # or just cat and copy from terminal\n\n")
        md.write("# Option 4: Serve temporarily via HTTP\n")
        md.write("cd /mnt/user-data/outputs && python3 -m http.server 9999 &\n")
        md.write("# Then download from: https://{pod-proxy-url}:9999/api-audit-results.md\n")
        md.write("```\n")

    print(f"Done! {len(results)} endpoints audited.")
    print(f"Results: {OUTPUT_PATH}")
    print("\nTo download from RunPod:")
    print(f"  cat {OUTPUT_PATH}")
    print("  # or serve: cd /mnt/user-data/outputs && python3 -m http.server 9999")


if __name__ == "__main__":
    main()
