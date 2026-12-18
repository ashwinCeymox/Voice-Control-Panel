# Investigation: LocalAI Model API Endpoints & Filtering

## Context
Fresh RunPod pod with LocalAI running at `localhost:8080`. The Voice AI gateway (`:8000`) needs to correctly classify models from LocalAI into categories (LLM, STT, TTS, embedding) and determine streaming eligibility. Currently:

- An **embedding** model (`nemotron-3-embed-1b-q4`) is wrongly appearing in the STT dropdown
- A **parakeet-cpp** ASR model (`parakeet-cpp-nemotron-3.5-asr-streaming-0.6b`) shows STREAMING_UNAVAILABLE despite using the parakeet-cpp backend
- Need to understand what filtering/metadata LocalAI exposes so the gateway can classify correctly

Branch: `feat/docker-compose`

## ⛔ Constraints
- **DO NOT** push — commit locally only on `feat/docker-compose`
- **DO NOT** delete or modify: `.env`, `data/`, `models/`, `arch/.venv`
- **DO NOT** restart LocalAI or edit LocalAI config files
- **DO NOT** kill processes by port number
- **Investigation only** — no code changes in this task

---

## Phase 1 — Discover All LocalAI API Endpoints

### Task 1.1 — List every model-related endpoint

```bash
# 1a. The standard OpenAI-compatible endpoint
curl -s http://localhost:8080/v1/models | python3 -m json.tool > /tmp/localai-v1-models.json
echo "=== /v1/models ==="
python3 -c "
import json
with open('/tmp/localai-v1-models.json') as f:
    data = json.load(f)
print(f'Total models: {len(data.get(\"data\", []))}')
for m in data.get('data', []):
    print(f'  {m.get(\"id\", \"?\")}')" 

# 1b. LocalAI's own models endpoint (may differ from /v1/models)
curl -s http://localhost:8080/models | python3 -m json.tool > /tmp/localai-models.json 2>&1
echo "=== /models ==="
head -40 /tmp/localai-models.json

# 1c. Available/gallery models
curl -s http://localhost:8080/models/available | python3 -m json.tool > /tmp/localai-available.json 2>&1
echo "=== /models/available ==="
python3 -c "
import json
try:
    with open('/tmp/localai-available.json') as f:
        data = json.load(f)
    if isinstance(data, list):
        print(f'Total available: {len(data)}')
        for m in data[:10]:
            if isinstance(m, dict):
                print(f'  {m.get(\"name\", m.get(\"id\", \"?\"))}: {list(m.keys())}')
            else:
                print(f'  {m}')
    else:
        print(f'Type: {type(data)}, keys: {list(data.keys()) if isinstance(data, dict) else \"N/A\"}')
except Exception as e:
    print(f'Error or not available: {e}')
"

# 1d. System/status endpoint
curl -s http://localhost:8080/system | python3 -m json.tool > /tmp/localai-system.json 2>&1
echo "=== /system ==="
cat /tmp/localai-system.json | head -30

# 1e. Backend list
curl -s http://localhost:8080/v1/backends | python3 -m json.tool 2>&1 | head -20
echo "=== /v1/backends ==="

# 1f. Jobs endpoint
curl -s http://localhost:8080/models/jobs | python3 -m json.tool 2>&1 | head -20
echo "=== /models/jobs ==="
```

### Task 1.2 — Probe for filtering parameters

LocalAI may support query parameters on `/v1/models` for filtering. Test each:

```bash
echo "=== Filter by type ==="
for filter_type in "audio" "stt" "tts" "llm" "embedding" "transcription" "vision" "reranker"; do
    result=$(curl -s "http://localhost:8080/v1/models?type=$filter_type" 2>&1)
    count=$(echo "$result" | python3 -c "import sys,json; d=json.load(sys.stdin); print(len(d.get('data',[])))" 2>/dev/null || echo "ERROR")
    echo "  type=$filter_type -> $count models"
done

echo ""
echo "=== Filter by filter ==="
for filter_val in "audio" "stt" "tts" "llm" "embedding" "transcription"; do
    result=$(curl -s "http://localhost:8080/v1/models?filter=$filter_val" 2>&1)
    count=$(echo "$result" | python3 -c "import sys,json; d=json.load(sys.stdin); print(len(d.get('data',[])))" 2>/dev/null || echo "ERROR")
    echo "  filter=$filter_val -> $count models"
done

echo ""
echo "=== Filter by backend ==="
for backend in "parakeet-cpp" "nemo-speech-cpp" "whisper" "stablediffusion" "transformers"; do
    result=$(curl -s "http://localhost:8080/v1/models?backend=$backend" 2>&1)
    count=$(echo "$result" | python3 -c "import sys,json; d=json.load(sys.stdin); print(len(d.get('data',[])))" 2>/dev/null || echo "ERROR")
    echo "  backend=$backend -> $count models"
done

echo ""
echo "=== Other possible filters ==="
for param in "category=stt" "task=stt" "capability=transcription" "loaded=true"; do
    result=$(curl -s "http://localhost:8080/v1/models?$param" 2>&1)
    count=$(echo "$result" | python3 -c "import sys,json; d=json.load(sys.stdin); print(len(d.get('data',[])))" 2>/dev/null || echo "ERROR")
    echo "  $param -> $count models"
done
```

### Task 1.3 — Examine individual model metadata

For EACH model loaded in LocalAI, get the full metadata. This is the most important part — we need to know what fields LocalAI returns per model.

```bash
# Get all model IDs first
MODEL_IDS=$(curl -s http://localhost:8080/v1/models | python3 -c "
import sys, json
data = json.load(sys.stdin)
for m in data.get('data', []):
    print(m.get('id', ''))
")

# For each model, dump full metadata
for mid in $MODEL_IDS; do
    echo "=============================================="
    echo "MODEL: $mid"
    echo "=============================================="
    
    # Method 1: GET /v1/models/{id}
    echo "--- GET /v1/models/$mid ---"
    curl -s "http://localhost:8080/v1/models/$mid" | python3 -m json.tool 2>&1
    
    # Method 2: GET /models/{id} (LocalAI native)
    echo "--- GET /models/$mid ---"
    curl -s "http://localhost:8080/models/$mid" | python3 -m json.tool 2>&1
    
    echo ""
done
```

**Save all output** — if it's large, write to a file:
```bash
# Redirect everything to a file if output is huge
exec > /tmp/localai-model-investigation.md 2>&1
# (re-run the commands above)
# Then:
exec > /dev/tty 2>&1
cat /tmp/localai-model-investigation.md
```

---

## Phase 2 — Examine Model YAML Configs

### Task 2.1 — Read every YAML config on disk

```bash
echo "=== All YAML configs ==="
ls -la models/*.yaml models/*.yml 2>/dev/null

echo ""
echo "=== All model files (GGUF, ONNX, nemo, etc.) ==="
find models/ -type f \( -name "*.gguf" -o -name "*.onnx" -o -name "*.nemo" -o -name "*.bin" -o -name "*.safetensors" \) -exec ls -lh {} \;

echo ""
for f in models/*.yaml models/*.yml; do
    [ -f "$f" ] || continue
    echo "=============================================="
    echo "FILE: $f"
    echo "=============================================="
    cat "$f"
    echo ""
    echo ""
done
```

### Task 2.2 — Map YAML fields to model classification

For each YAML, extract the fields that determine classification:

```bash
python3 -c "
import yaml, os, json

results = []
for f in sorted(os.listdir('models')):
    if not f.endswith(('.yaml', '.yml')):
        continue
    path = os.path.join('models', f)
    try:
        with open(path) as fh:
            data = yaml.safe_load(fh) or {}
    except Exception as e:
        results.append({'file': f, 'error': str(e)})
        continue
    
    results.append({
        'file': f,
        'name': data.get('name', '?'),
        'backend': data.get('backend', '?'),
        'known_usecases': data.get('known_usecases', []),
        'type': data.get('type', '?'),
        'categories': data.get('categories', []),
        'tags': data.get('tags', []),
        'usage': data.get('usage', '?'),
        'parameters_model': (data.get('parameters', {}) or {}).get('model', '?'),
        'has_grpc': 'grpc' in str(data).lower(),
        'all_top_level_keys': list(data.keys()),
    })

for r in results:
    print(json.dumps(r, indent=2))
    print()
"
```

**Key questions to answer:**
1. Which YAML fields does LocalAI use to determine model type/category?
2. Does `known_usecases` exist in any YAML? What values?
3. Does `backend` name alone determine the category?
4. Is there a `type` or `categories` field?
5. How does `nemotron-3-embed-1b-q4` get classified — what does its YAML say?

---

## Phase 3 — Understand the Gateway's Classification Logic

### Task 3.1 — Read the model registry scanner

```bash
echo "=== model_registry.py — how it scans LocalAI ==="
cat app/services/model_registry.py
```

**Document:**
1. How does `scan_localai_models()` or equivalent determine if a model is STT vs LLM vs TTS vs embedding?
2. What fields from the LocalAI response does it use?
3. Where is the `kind` (streaming/batch) determined?
4. Where is `task` / `type` / `category` set?

### Task 3.2 — Read the streaming metadata resolver

```bash
echo "=== streaming_bridge_client.py — streaming eligibility ==="
cat app/services/streaming_bridge_client.py
```

**Document:**
1. What does `is_native_parakeet_eligible()` check?
2. What does `resolve_stt_streaming_metadata()` return for each model?
3. What is the full chain: model loaded → category assigned → streaming checked → badge shown?

### Task 3.3 — Read the model resolver

```bash
echo "=== model_resolver.py — GGUF path resolution ==="
cat services/streaming_bridge/model_resolver.py
```

**Document:**
1. How does `resolve_streaming_model_gguf()` work after the recent fixes?
2. Does `_find_gguf_file()` correctly handle the new model's GGUF path?
3. What happens for the diarization filter — is it too aggressive?

### Task 3.4 — Read the gallery model listing

```bash
echo "=== gallery.py — how gallery models are listed and categorized ==="
grep -n "def.*list_gallery\|def.*detect.*install\|category\|known_usecases\|stt\|llm\|tts\|embed" app/api/gallery.py | head -40

# Read the category assignment section specifically
grep -n -A5 "category\|cat_key\|model_type\|task.*=" app/api/gallery.py | head -60
```

---

## Phase 4 — Test Classification for Each Model

### Task 4.1 — Test the resolver directly on the pod

```bash
cd /agent/Voice-Control-Panel
python3 -c "
import sys; sys.path.insert(0, '.')
from services.streaming_bridge.model_resolver import resolve_streaming_model_gguf

# Test every model that LocalAI reports
import subprocess, json
result = subprocess.run(['curl', '-s', 'http://localhost:8080/v1/models'], capture_output=True, text=True)
data = json.loads(result.stdout)
for m in data.get('data', []):
    mid = m.get('id', '?')
    try:
        gguf = resolve_streaming_model_gguf(mid)
        print(f'{mid:50s} -> GGUF resolved: {gguf}')
    except Exception as e:
        print(f'{mid:50s} -> FAILED: {e}')
"
```

### Task 4.2 — Test streaming eligibility

```bash
python3 -c "
import sys; sys.path.insert(0, '.')
from app.services.streaming_bridge_client import (
    is_native_parakeet_eligible,
    resolve_stt_streaming_metadata,
    native_service_available,
    native_service_enabled,
)

print(f'Native service enabled: {native_service_enabled()}')

import subprocess, json
result = subprocess.run(['curl', '-s', 'http://localhost:8080/v1/models'], capture_output=True, text=True)
data = json.loads(result.stdout)
for m in data.get('data', []):
    mid = m.get('id', '?')
    eligible = is_native_parakeet_eligible(mid)
    meta = resolve_stt_streaming_metadata(mid)
    print(f'{mid:50s} eligible={eligible}  streaming_mode={meta.get(\"streaming_mode\")}  transports={meta.get(\"transports\")}')
"
```

### Task 4.3 — Test the full gateway classification

```bash
# What does the gateway actually return for each model?
# Use ADMIN_API_KEY from .env
API_KEY=$(python3 -c "
with open('.env') as f:
    for line in f:
        if line.startswith('ADMIN_API_KEY='):
            print(line.split('=',1)[1].strip())
            break
")

curl -s -H "Authorization: Bearer $API_KEY" "http://127.0.0.1:8000/v1/models" | python3 -c "
import sys, json
data = json.load(sys.stdin)
print(f'Total models from gateway: {len(data.get(\"data\", []))}')
for m in data.get('data', []):
    print(json.dumps({
        'id': m.get('id'),
        'task': m.get('task'),
        'kind': m.get('kind'),
        'type': m.get('type'),
        'engine': m.get('engine'),
        'runtime': m.get('runtime'),
        'streaming_mode': m.get('streaming_mode'),
        'available': m.get('available'),
        'installed': m.get('installed'),
        'install_status': m.get('install_status'),
        'unavailable_reason': m.get('unavailable_reason'),
        'transports': m.get('transports'),
    }, indent=2))
    print()
"
```

---

## Phase 5 — Specific Model Deep-Dives

### Task 5.1 — Why is nemotron-3-embed classified as STT?

```bash
echo "=== nemotron-3-embed-1b-q4 ==="
# YAML config
find models/ -name "*nemotron*embed*" -exec echo "FILE: {}" \; -exec cat {} \;

# LocalAI metadata
curl -s "http://localhost:8080/v1/models/nemotron-3-embed-1b-q4" | python3 -m json.tool

# How the gateway classifies it
curl -s -H "Authorization: Bearer $API_KEY" "http://127.0.0.1:8000/v1/models" | python3 -c "
import sys, json
data = json.load(sys.stdin)
for m in data.get('data', []):
    if 'nemotron' in m.get('id', '').lower() and 'embed' in m.get('id', '').lower():
        print(json.dumps(m, indent=2))
"
```

**Root cause question:** Is the gateway misclassifying this because:
- The YAML has `known_usecases` including STT?
- The gateway defaults to STT when it can't determine the category?
- The `nemo-speech-cpp` or `parakeet-cpp` backend keyword triggers STT classification?
- Something else?

### Task 5.2 — Why is parakeet-cpp-nemotron-3.5-asr-streaming showing STREAMING_UNAVAILABLE?

```bash
echo "=== parakeet-cpp-nemotron-3.5-asr-streaming-0.6b ==="
# YAML config
find models/ -name "*nemotron*3.5*" -o -name "*nemotron*asr*" | xargs -I{} sh -c 'echo "FILE: {}"; cat "{}"'

# GGUF file
find models/ -name "*nemotron*3.5*" -o -name "*nemotron*asr*" | grep -E "\.gguf$"

# Check GGUF resolution
python3 -c "
import sys; sys.path.insert(0, '.')
from services.streaming_bridge.model_resolver import resolve_streaming_model_gguf
try:
    result = resolve_streaming_model_gguf('parakeet-cpp-nemotron-3.5-asr-streaming-0.6b')
    print(f'Resolved: {result}')
except Exception as e:
    print(f'Failed: {e}')
    import traceback; traceback.print_exc()
"

# Check calibration
find data/ -name "*calibrat*" -exec echo "FILE: {}" \; -exec cat {} \; 2>/dev/null
ls -la data/calibration* 2>/dev/null
```

---

## Deliverables

Save all findings to a single report file:

```bash
# After running all phases, compile into a report
cat > /tmp/localai-api-investigation-report.md << 'REPORT_EOF'
# LocalAI Model API Investigation Report

## 1. Available Endpoints
(List every endpoint that responded, with response format)

## 2. Filtering Parameters
(Which query params work on /v1/models? What do they filter by?)

## 3. Per-Model Metadata Fields
(What fields does LocalAI return per model? Which ones indicate type/category?)

## 4. YAML Config Fields
(What fields in the YAML configs determine classification?)

## 5. Model Inventory
(Table of every model: id, backend, category, YAML fields, GGUF status)

## 6. Classification Issues Found
- nemotron-3-embed-1b-q4: (why is it in STT?)
- parakeet-cpp-nemotron-3.5-asr-streaming: (why STREAMING_UNAVAILABLE?)

## 7. Gateway vs LocalAI Mismatch
(Where does the gateway's classification differ from what LocalAI reports?)

## 8. Recommended Fixes
(Prioritized list of changes needed to fix classification)
REPORT_EOF
```

## Success Criteria
1. Complete inventory of LocalAI API endpoints with response schemas
2. Know which filtering parameters LocalAI supports
3. Know exactly which YAML/metadata fields determine model type
4. Root cause for nemotron-3-embed misclassification
5. Root cause for parakeet-cpp-nemotron-3.5-asr STREAMING_UNAVAILABLE
6. Clear list of what the gateway needs to change to classify correctly
7. Report saved to `/tmp/localai-api-investigation-report.md`
