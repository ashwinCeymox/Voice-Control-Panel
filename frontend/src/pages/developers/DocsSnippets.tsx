import React, { useState, useEffect } from 'react';
import { Copy, Check, Play, Code2, Cpu, Volume2, Activity, Layers } from 'lucide-react';
import { fetchAdminJson, getAdminHeaders } from './api';

type EndpointId =
  | 'llm_chat'
  | 'tts_stream'
  | 'voices_kokoro'
  | 'stt_batch'
  | 'stt_stream'
  | 'voice_stream'
  | 'models_registry'
  | 'health_system';
type LangId = 'python' | 'curl' | 'javascript' | 'openai';
type ModelsSubEndpoint = '/v1/models' | '/v1/models/stt' | '/v1/capabilities' | '/v1/models/installed';
type VoicesSubEndpoint = '/v1/voices' | '/v1/tts/models' | '/v1/voices/{id}/preview';
type HealthSubEndpoint = '/health/live' | '/health/ready' | '/resources' | '/metrics';

interface InstalledModel {
  id: string;
  name: string;
  category: string;
  kind?: string | null;
}

interface VoiceItem {
  id: string;
  name: string;
  gender?: string;
  language?: string;
}

// Kokoro-specific fallback voices used only when GET /v1/voices is unreachable
const FALLBACK_VOICES: VoiceItem[] = [
  { id: 'af_heart', name: 'Heart', gender: 'female', language: 'en' },
  { id: 'af_bella', name: 'Bella', gender: 'female', language: 'en' },
  { id: 'af_sarah', name: 'Sarah', gender: 'female', language: 'en' },
  { id: 'af_nicole', name: 'Nicole', gender: 'female', language: 'en' },
  { id: 'af_sky', name: 'Sky', gender: 'female', language: 'en' },
  { id: 'am_adam', name: 'Adam', gender: 'male', language: 'en' },
  { id: 'am_michael', name: 'Michael', gender: 'male', language: 'en' },
  { id: 'bf_emma', name: 'Emma', gender: 'female', language: 'en-gb' },
  { id: 'bf_isabella', name: 'Isabella', gender: 'female', language: 'en-gb' },
  { id: 'bm_george', name: 'George', gender: 'male', language: 'en-gb' },
  { id: 'bm_lewis', name: 'Lewis', gender: 'male', language: 'en-gb' },
];

export const DocsSnippets: React.FC = () => {
  const [endpoint, setEndpoint] = useState<EndpointId>('llm_chat');
  const [lang, setLang] = useState<LangId>('python');
  const getInitialBaseUrl = (): string => {
    if (typeof window !== 'undefined' && window.location.hostname) {
      if (window.location.hostname !== 'localhost' && window.location.hostname !== '127.0.0.1') {
        return window.location.origin;
      }
    }
    return 'http://127.0.0.1:8000';
  };
  const [baseUrl, setBaseUrl] = useState<string>(getInitialBaseUrl());
  const [apiKey, setApiKey] = useState<string>('va_live_your_api_key_here');

  const [models, setModels] = useState<InstalledModel[]>([]);
  const [modelsError, setModelsError] = useState<string | null>(null);
  const [selectedModel, setSelectedModel] = useState<string>('llama-3.2-1b-instruct');
  const [voices, setVoices] = useState<VoiceItem[]>([]);
  const [voicesError, setVoicesError] = useState<string | null>(null);
  const [selectedVoice, setSelectedVoice] = useState<string>('af_bella');

  const [copied, setCopied] = useState<boolean>(false);
  const [testing, setTesting] = useState<boolean>(false);
  const [testOutput, setTestOutput] = useState<string | null>(null);
  const [testMeta, setTestMeta] = useState<{ status: number; elapsedMs: number } | null>(null);
  const [previewAudioUrl, setPreviewAudioUrl] = useState<string | null>(null);

  // Sub-endpoint selectors and filters for new tabs
  const [modelsSubEndpoint, setModelsSubEndpoint] = useState<ModelsSubEndpoint>('/v1/models/stt');
  const [filterTask, setFilterTask] = useState<string>('');
  const [filterKind, setFilterKind] = useState<string>('');
  const [filterBackend, setFilterBackend] = useState<string>('');

  const [voicesSubEndpoint, setVoicesSubEndpoint] = useState<VoicesSubEndpoint>('/v1/voices');
  const [previewVoiceId, setPreviewVoiceId] = useState<string>('af_heart');

  const [healthSubEndpoint, setHealthSubEndpoint] = useState<HealthSubEndpoint>('/health/ready');

  const selectEndpointTab = (next: EndpointId) => {
    setEndpoint(next);
    if (next !== 'llm_chat' && lang === 'openai') {
      setLang('python');
    }
    setTestOutput(null);
    setTestMeta(null);
  };

  useEffect(() => {
    // Load dashboard base url from server
    fetchAdminJson<any>('/v1/admin/settings/dashboard')
      .then((data) => {
        if (data.base_url) {
          const isRemoteClient =
            typeof window !== 'undefined' &&
            window.location.hostname &&
            window.location.hostname !== 'localhost' &&
            window.location.hostname !== '127.0.0.1';
          const isLoopback =
            data.base_url.includes('127.0.0.1') || data.base_url.includes('localhost');

          // If browser is accessing remotely (e.g. RunPod / cloud proxy), prioritize the real browser origin
          if (isRemoteClient && isLoopback) {
            setBaseUrl(window.location.origin);
          } else {
            setBaseUrl(data.base_url);
          }
        }
      })
      .catch(() => {});
  }, []);

  // Load endpoint-specific models from the unified model registry
  useEffect(() => {
    if (endpoint === 'models_registry' || endpoint === 'health_system') {
      return;
    }
    let query = '';
    if (endpoint === 'llm_chat' || endpoint === 'voice_stream') {
      query = '?task=llm&available=true';
    } else if (endpoint === 'stt_batch') {
      query = '?task=stt&kind=batch&available=true';
    } else if (endpoint === 'stt_stream') {
      query = '?task=stt&kind=streaming&available=true';
    } else if (endpoint === 'tts_stream' || endpoint === 'voices_kokoro') {
      query = '?task=tts&available=true';
    }

    setModelsError(null);
    fetchAdminJson<any>(`/v1/models${query}`)
      .then((data) => {
        const rawList = data.models || (Array.isArray(data) ? data : []);
        const mods = rawList.map((m: any) => ({
          id: m.id,
          name: m.display_name || m.name || m.id,
          category: m.task || m.category || '',
          kind: m.kind,
        }));
        setModels(mods);
        if (mods.length > 0) {
          if (!mods.some((m: any) => m.id === selectedModel)) {
            setSelectedModel(mods[0].id);
          }
        } else {
          setSelectedModel('');
        }
      })
      .catch((err) => {
        setModels([]);
        setSelectedModel('');
        setModelsError(`Couldn't load models (${err?.message || 'request failed'})`);
      });
  }, [endpoint]);

  // Load voices for chosen TTS engine or Voices tab
  useEffect(() => {
    if (endpoint !== 'tts_stream' && endpoint !== 'voices_kokoro') return;
    setVoicesError(null);
    const engineQuery = selectedModel ? `?model_id=${encodeURIComponent(selectedModel)}` : '';
    fetch(`/v1/voices${engineQuery}`, { headers: getAdminHeaders() })
      .then((r) => {
        if (!r.ok) {
          throw new Error(`HTTP ${r.status}`);
        }
        return r.json();
      })
      .then((data) => {
        const raw = data.voices || [];
        const vList: VoiceItem[] =
          raw.length > 0
            ? raw.map((v: any) => ({
                id: v.voice_id || v.id,
                name: v.name || v.voice_id || v.id,
                gender: v.gender,
                language: v.language,
              }))
            : FALLBACK_VOICES;
        setVoices(vList);
        if (vList.length > 0) {
          if (!vList.some((v) => v.id === selectedVoice)) {
            setSelectedVoice(vList[0].id);
          }
          if (!vList.some((v) => v.id === previewVoiceId)) {
            setPreviewVoiceId(vList[0].id);
          }
        }
      })
      .catch((err) => {
        setVoices(FALLBACK_VOICES);
        setVoicesError(`Couldn't load voices (${err?.message || 'request failed'}) — showing fallback`);
      });
  }, [endpoint, selectedModel]);

  const toWsUrl = (httpUrl: string): string => {
    const clean = httpUrl.replace(/\/+$/, '');
    if (clean.startsWith('https://')) {
      return clean.replace(/^https:\/\//, 'wss://');
    }
    return clean.replace(/^http:\/\//, 'ws://');
  };

  const buildModelsPath = (): string => {
    if (modelsSubEndpoint !== '/v1/models') return modelsSubEndpoint;
    const params = new URLSearchParams();
    if (filterTask) params.set('task', filterTask);
    if (filterKind) params.set('kind', filterKind);
    if (filterBackend.trim()) params.set('backend', filterBackend.trim());
    const qs = params.toString();
    return qs ? `/v1/models?${qs}` : '/v1/models';
  };

  const pcmToWavBlob = (pcmBuffer: ArrayBuffer, sampleRate = 24000): Blob => {
    const pcmBytes = new Uint8Array(pcmBuffer);
    const wavHeader = new ArrayBuffer(44);
    const view = new DataView(wavHeader);
    const writeStr = (offset: number, s: string) => {
      for (let i = 0; i < s.length; i++) view.setUint8(offset + i, s.charCodeAt(i));
    };
    writeStr(0, 'RIFF');
    view.setUint32(4, 36 + pcmBytes.byteLength, true);
    writeStr(8, 'WAVE');
    writeStr(12, 'fmt ');
    view.setUint32(16, 16, true);
    view.setUint16(20, 1, true); // PCM
    view.setUint16(22, 1, true); // mono
    view.setUint32(24, sampleRate, true);
    view.setUint32(28, sampleRate * 2, true);
    view.setUint16(32, 2, true);
    view.setUint16(34, 16, true);
    writeStr(36, 'data');
    view.setUint32(40, pcmBytes.byteLength, true);
    return new Blob([wavHeader, pcmBytes], { type: 'audio/wav' });
  };

  const playPcm24k = async (pcmBuffer: ArrayBuffer): Promise<void> => {
    try {
      const AudioCtx = window.AudioContext || (window as any).webkitAudioContext;
      if (!AudioCtx) return;
      const ctx = new AudioCtx({ sampleRate: 24000 });
      const int16 = new Int16Array(pcmBuffer);
      const float32 = new Float32Array(int16.length);
      for (let i = 0; i < int16.length; i++) {
        float32[i] = int16[i] / 32768.0;
      }
      const audioBuf = ctx.createBuffer(1, float32.length, 24000);
      audioBuf.getChannelData(0).set(float32);
      const src = ctx.createBufferSource();
      src.buffer = audioBuf;
      src.connect(ctx.destination);
      src.start();
    } catch {
      // Browser autoplay policy or unsupported AudioContext; <audio> element still works
    }
  };

  // Generate code snippet text
  const renderSnippet = (): string => {
    const bUrl = baseUrl.replace(/\/+$/, '');
    const key = apiKey || 'va_live_••••••••';
    const mod = selectedModel || 'llama-3.2-1b-instruct';
    const vc = selectedVoice || 'af_bella';

    if (endpoint === 'llm_chat') {
      if (lang === 'openai') {
        return `from openai import OpenAI

# Compatible with OpenAI official SDK by pointing base_url to local gateway
client = OpenAI(
    base_url="${bUrl}/v1",
    api_key="${key}",
)

response = client.chat.completions.create(
    model="${mod}",
    messages=[{"role": "user", "content": "Hello! Introduce yourself."}],
    stream=True,
)

for chunk in response:
    content = chunk.choices[0].delta.content or ""
    print(content, end="", flush=True)
print()`;
      }

      if (lang === 'python') {
        return `import json
import httpx

url = "${bUrl}/v1/chat/completions"
headers = {"Authorization": f"Bearer ${key}"}
payload = {
    "model": "${mod}",
    "messages": [{"role": "user", "content": "Hello! Introduce yourself."}],
    "stream": True,
}

with httpx.stream("POST", url, json=payload, headers=headers, timeout=120) as r:
    r.raise_for_status()
    for line in r.iter_lines():
        if line.startswith("data: ") and line != "data: [DONE]":
            chunk = json.loads(line[6:])
            print(chunk["choices"][0]["delta"].get("content", ""), end="", flush=True)
print()`;
      }

      if (lang === 'curl') {
        return `curl -N -X POST "${bUrl}/v1/chat/completions" \\
  -H "Authorization: Bearer ${key}" \\
  -H "Content-Type: application/json" \\
  -d '{
    "model": "${mod}",
    "messages": [{"role": "user", "content": "Hello!"}],
    "stream": true
  }'`;
      }

      if (lang === 'javascript') {
        return `const response = await fetch("${bUrl}/v1/chat/completions", {
  method: "POST",
  headers: {
    "Authorization": "Bearer ${key}",
    "Content-Type": "application/json",
  },
  body: JSON.stringify({
    model: "${mod}",
    messages: [{ role: "user", content: "Hello!" }],
    stream: true,
  }),
});

const reader = response.body.getReader();
const decoder = new TextDecoder();
while (true) {
  const { done, value } = await reader.read();
  if (done) break;
  console.log(decoder.decode(value));
}`;
      }
    }

    if (endpoint === 'stt_batch') {
      if (lang === 'python') {
        return `import httpx

url = "${bUrl}/v1/audio/transcriptions"
headers = {"Authorization": f"Bearer ${key}"}

with open("audio.wav", "rb") as f:
    resp = httpx.post(
        url,
        headers=headers,
        files={"file": ("audio.wav", f, "audio/wav")},
        data={"model": "${mod}", "temperature": "0"},
        timeout=120,
    )
resp.raise_for_status()
print("Transcript:", resp.json()["text"])`;
      }

      if (lang === 'curl') {
        return `curl -X POST "${bUrl}/v1/audio/transcriptions" \\
  -H "Authorization: Bearer ${key}" \\
  -F "file=@audio.wav" \\
  -F "model=${mod}"`;
      }

      if (lang === 'javascript') {
        return `const formData = new FormData();
formData.append("file", audioBlob, "audio.wav");
formData.append("model", "${mod}");

const res = await fetch("${bUrl}/v1/audio/transcriptions", {
  method: "POST",
  headers: { "Authorization": "Bearer ${key}" },
  body: formData,
});
const data = await res.json();
console.log("Transcript:", data.text);`;
      }
    }

    if (endpoint === 'tts_stream') {
      if (lang === 'python') {
        return `import httpx

# Optional: query GET /v1/tts/models to see each model's supported "languages" list
url = "${bUrl}/v1/text-to-speech/${vc}/stream"
headers = {"Authorization": f"Bearer ${key}"}
payload = {
    "text": "Hello! Welcome to the local voice AI gateway running fully offline.",
    "model_id": "${mod}",
    # "language": "ml",  # optional; valid values vary per model (see GET /v1/tts/models)
    "voice_settings": {"speed": 1.0},
}

with httpx.stream("POST", url, json=payload, headers=headers, timeout=60) as resp:
    resp.raise_for_status()
    with open("output.pcm", "wb") as f:
        for chunk in resp.iter_bytes():
            f.write(chunk)

print("Saved output.pcm (24 kHz, 16-bit PCM mono)")
# Play command: ffplay -f s16le -ar 24000 -ac 1 output.pcm`;
      }

      if (lang === 'curl') {
        return `# Optional "language" varies per model; check GET /v1/tts/models for supported values
curl -X POST "${bUrl}/v1/text-to-speech/${vc}/stream" \\
  -H "Authorization: Bearer ${key}" \\
  -H "Content-Type: application/json" \\
  -d '{
    "text": "Hello world from offline speech synthesis.",
    "model_id": "${mod}"
  }' \\
  --output output.pcm`;
      }

      if (lang === 'javascript') {
        return `// Optional "language" varies per model; fetch GET /v1/tts/models for each model's supported languages
const res = await fetch("${bUrl}/v1/text-to-speech/${vc}/stream", {
  method: "POST",
  headers: {
    "Authorization": "Bearer ${key}",
    "Content-Type": "application/json",
  },
  body: JSON.stringify({
    text: "Hello from local voice agent.",
    model_id: "${mod}",
    // language: "ml", // optional
  }),
});

const audioData = await res.arrayBuffer();
console.log("Received PCM bytes:", audioData.byteLength);`;
      }
    }

    if (endpoint === 'stt_stream') {
      return `import asyncio
import websockets
import json

ws_url = "${toWsUrl(bUrl)}/v1/audio/transcriptions/stream?model=${mod}"
headers = {"Authorization": f"Bearer ${key}"}

async def stream_audio():
    async with websockets.connect(ws_url, extra_headers=headers) as ws:
        # 1. Send start event
        await ws.send(json.dumps({
            "type": "start",
            "sample_rate": 16000,
            "channels": 1,
            "language": "en"
        }))
        
        # 2. Stream raw 16-bit PCM chunks as binary
        with open("stream.raw", "rb") as f:
            while chunk := f.read(3200):  # 100ms chunks
                await ws.send(chunk)
                await asyncio.sleep(0.1)

        # 3. Listen for real-time partial & final events
        async for msg in ws:
            event = json.loads(msg)
            print("STT Event:", event)

asyncio.run(stream_audio())`;
    }

    if (endpoint === 'voice_stream') {
      return `// Connect to bidirectional conversational voice WebSocket
const wsUrl = "${toWsUrl(bUrl)}/v1/voice/stream";
const ws = new WebSocket(wsUrl);

ws.onopen = () => {
  // Direct API Key authentication handshake
  ws.send(JSON.stringify({
    type: "auth",
    api_key: "${key}",
  }));
};

ws.onmessage = (event) => {
  if (typeof event.data === "string") {
    const msg = JSON.parse(event.data);
    console.log("Voice Event:", msg.type, msg);
  } else {
    // Binary chunk: 24 kHz 16-bit PCM audio from TTS
    console.log("Audio PCM chunk:", event.data.byteLength);
  }
};`;
    }

    if (endpoint === 'models_registry') {
      const targetPath = buildModelsPath();
      const activeFilters: Record<string, string> = {};
      if (modelsSubEndpoint === '/v1/models') {
        if (filterTask) activeFilters.task = filterTask;
        if (filterKind) activeFilters.kind = filterKind;
        if (filterBackend.trim()) activeFilters.backend = filterBackend.trim();
      }
      const hasFilters = Object.keys(activeFilters).length > 0;

      if (lang === 'python') {
        if (hasFilters) {
          return `import httpx

url = "${bUrl}/v1/models"
headers = {"Authorization": f"Bearer ${key}"}
params = ${JSON.stringify(activeFilters)}

r = httpx.get(url, headers=headers, params=params, timeout=15)
r.raise_for_status()
print(r.json())`;
        }
        return `import httpx

url = "${bUrl}${targetPath}"
headers = {"Authorization": f"Bearer ${key}"}

r = httpx.get(url, headers=headers, timeout=15)
r.raise_for_status()
print(r.json())`;
      }
      if (lang === 'curl') {
        return `curl -s -H "Authorization: Bearer ${key}" \\
  "${bUrl}${targetPath}" | python3 -m json.tool`;
      }
      if (lang === 'javascript') {
        if (hasFilters) {
          return `const params = new URLSearchParams(${JSON.stringify(activeFilters)});
const res = await fetch(\`${bUrl}/v1/models?\${params}\`, {
  headers: { "Authorization": "Bearer ${key}" },
});
console.log(await res.json());`;
        }
        return `const res = await fetch("${bUrl}${targetPath}", {
  headers: { "Authorization": "Bearer ${key}" },
});
console.log(await res.json());`;
      }
    }

    if (endpoint === 'voices_kokoro') {
      const vid = previewVoiceId.trim() || 'af_heart';
      const engine = selectedModel || 'kokoro';
      const engineQs = `?model_id=${encodeURIComponent(engine)}`;
      if (voicesSubEndpoint === '/v1/voices/{id}/preview') {
        if (lang === 'python') {
          return `import httpx

url = "${bUrl}/v1/voices/${vid}/preview${engineQs}"
headers = {"Authorization": f"Bearer ${key}"}

r = httpx.post(url, headers=headers, timeout=30)
r.raise_for_status()
with open("preview.pcm", "wb") as f:
    f.write(r.content)
print(f"Saved {len(r.content)} bytes of 24kHz s16le PCM")`;
        }
        if (lang === 'curl') {
          return `curl -s -X POST -H "Authorization: Bearer ${key}" \\
  "${bUrl}/v1/voices/${vid}/preview${engineQs}" --output preview.pcm
# Play: ffplay -f s16le -ar 24000 -ac 1 preview.pcm`;
        }
        if (lang === 'javascript') {
          return `const res = await fetch("${bUrl}/v1/voices/${vid}/preview${engineQs}", {
  method: "POST",
  headers: { "Authorization": "Bearer ${key}" },
});
const pcm = await res.arrayBuffer();
console.log(\`Received \${pcm.byteLength} bytes of 24kHz s16le PCM\`);`;
        }
      }

      const subPath = voicesSubEndpoint === '/v1/voices' ? `/v1/voices${engineQs}` : voicesSubEndpoint;
      if (lang === 'python') {
        return `import httpx

url = "${bUrl}${subPath}"
headers = {"Authorization": f"Bearer ${key}"}

r = httpx.get(url, headers=headers, timeout=15)
r.raise_for_status()
print(r.json())`;
      }
      if (lang === 'curl') {
        return `curl -s -H "Authorization: Bearer ${key}" \\
  "${bUrl}${subPath}" | python3 -m json.tool`;
      }
      if (lang === 'javascript') {
        return `const res = await fetch("${bUrl}${subPath}", {
  headers: { "Authorization": "Bearer ${key}" },
});
console.log(await res.json());`;
      }
    }

    if (endpoint === 'health_system') {
      const needsAuth = healthSubEndpoint !== '/health/live';
      if (lang === 'python') {
        return needsAuth
          ? `import httpx

r = httpx.get(
    "${bUrl}${healthSubEndpoint}",
    headers={"Authorization": f"Bearer ${key}"},
    timeout=15,
)
r.raise_for_status()
print(r.json() if "json" in r.headers.get("content-type", "") else r.text)`
          : `import httpx

# No auth required for /health/live
r = httpx.get("${bUrl}/health/live", timeout=10)
r.raise_for_status()
print(r.json())`;
      }
      if (lang === 'curl') {
        if (needsAuth) {
          if (healthSubEndpoint === '/metrics') {
            return `curl -s -H "Authorization: Bearer ${key}" \\
  "${bUrl}/metrics" | head -30`;
          }
          return `curl -s -H "Authorization: Bearer ${key}" \\
  "${bUrl}${healthSubEndpoint}" | python3 -m json.tool`;
        }
        return `curl -s "${bUrl}/health/live" | python3 -m json.tool`;
      }
      if (lang === 'javascript') {
        return needsAuth
          ? `const res = await fetch("${bUrl}${healthSubEndpoint}", {
  headers: { "Authorization": "Bearer ${key}" },
});
const text = await res.text();
console.log(text);`
          : `const res = await fetch("${bUrl}/health/live");
console.log(await res.json());`;
      }
    }

    return '# Snippet template ready';
  };

  const handleCopy = () => {
    navigator.clipboard.writeText(renderSnippet());
    setCopied(true);
    setTimeout(() => setCopied(false), 3000);
  };

  const handleTryIt = async () => {
    setTesting(true);
    setTestOutput(null);
    setTestMeta(null);
    if (previewAudioUrl) {
      URL.revokeObjectURL(previewAudioUrl);
      setPreviewAudioUrl(null);
    }

    const startedAt = performance.now();
    try {
      if (endpoint === 'llm_chat') {
        const res = await fetch('/v1/chat/completions', {
          method: 'POST',
          headers: getAdminHeaders(),
          body: JSON.stringify({
            model: selectedModel,
            messages: [{ role: 'user', content: 'Say hello in 5 words.' }],
            stream: false,
          }),
        });
        setTestMeta({ status: res.status, elapsedMs: Math.round(performance.now() - startedAt) });
        const data = await res.json().catch(() => ({}));
        if (!res.ok) {
          setTestOutput(`Error (HTTP ${res.status}): ${data.detail || data.error?.message || JSON.stringify(data)}`);
        } else {
          setTestOutput(JSON.stringify(data, null, 2));
        }
      } else if (endpoint === 'tts_stream') {
        const res = await fetch(`/v1/text-to-speech/${selectedVoice}/stream`, {
          method: 'POST',
          headers: getAdminHeaders(),
          body: JSON.stringify({
            text: 'Testing text to speech synthesis.',
            model_id: selectedModel,
          }),
        });
        setTestMeta({ status: res.status, elapsedMs: Math.round(performance.now() - startedAt) });
        if (!res.ok) {
          const errData = await res.json().catch(() => ({ detail: `HTTP ${res.status}` }));
          setTestOutput(`Error (HTTP ${res.status}): ${errData.detail || JSON.stringify(errData)}`);
          return;
        }
        const buf = await res.arrayBuffer();
        setTestOutput(`Success! Received ${buf.byteLength} bytes of 24 kHz 16-bit PCM mono audio.`);
      } else if (endpoint === 'models_registry') {
        const path = buildModelsPath();
        const res = await fetch(path, { headers: getAdminHeaders() });
        setTestMeta({ status: res.status, elapsedMs: Math.round(performance.now() - startedAt) });
        const data = await res.json().catch(() => ({}));
        setTestOutput(JSON.stringify(data, null, 2));
      } else if (endpoint === 'voices_kokoro') {
        const engineQs = `?model_id=${encodeURIComponent(selectedModel || 'kokoro')}`;
        if (voicesSubEndpoint === '/v1/voices/{id}/preview') {
          const vid = encodeURIComponent(previewVoiceId.trim() || 'af_heart');
          const res = await fetch(`/v1/voices/${vid}/preview${engineQs}`, {
            method: 'POST',
            headers: getAdminHeaders(),
          });
          setTestMeta({ status: res.status, elapsedMs: Math.round(performance.now() - startedAt) });
          if (!res.ok) {
            const errData = await res.json().catch(() => ({ detail: `HTTP ${res.status}` }));
            setTestOutput(`Error (HTTP ${res.status}): ${errData.detail || JSON.stringify(errData)}`);
            return;
          }
          const buf = await res.arrayBuffer();
          const wavBlob = pcmToWavBlob(buf, 24000);
          setPreviewAudioUrl(URL.createObjectURL(wavBlob));
          void playPcm24k(buf);
          setTestOutput(`Playing preview for "${previewVoiceId || 'af_heart'}" (${buf.byteLength} bytes, 24 kHz s16le mono PCM).`);
        } else {
          const targetPath = voicesSubEndpoint === '/v1/voices' ? `/v1/voices${engineQs}` : voicesSubEndpoint;
          const res = await fetch(targetPath, { headers: getAdminHeaders() });
          setTestMeta({ status: res.status, elapsedMs: Math.round(performance.now() - startedAt) });
          const data = await res.json().catch(() => ({}));
          setTestOutput(JSON.stringify(data, null, 2));
        }
      } else if (endpoint === 'health_system') {
        const headers = healthSubEndpoint !== '/health/live' ? getAdminHeaders() : undefined;
        const res = await fetch(healthSubEndpoint, { headers });
        setTestMeta({ status: res.status, elapsedMs: Math.round(performance.now() - startedAt) });
        const text = await res.text();
        try {
          setTestOutput(JSON.stringify(JSON.parse(text), null, 2));
        } catch {
          setTestOutput(text);
        }
      } else if (endpoint === 'stt_batch') {
        setTestOutput('STT Batch requires uploading a WAV file. Use curl or Python snippet with your audio file.');
      } else {
        setTestOutput('WebSocket endpoints can be connected directly via your client or Python script.');
      }
    } catch (err: any) {
      setTestOutput(`Error executing call: ${err.message}`);
    } finally {
      setTesting(false);
    }
  };

  return (
    <div className="max-w-6xl mx-auto space-y-6">
      {/* Header */}
      <div>
        <h1 className="text-2xl font-bold tracking-tight text-slate-100">API Documentation & Code Snippets</h1>
        <p className="text-sm text-slate-400 mt-1 flex items-center gap-2">
          <span>Copy production-ready integration code pointing to your gateway at</span>
          <span className="font-mono text-indigo-300 bg-slate-900 border border-slate-800 rounded px-2 py-0.5 text-xs">
            {baseUrl}
          </span>
        </p>
      </div>

      {/* Endpoint Selector Tabs */}
      <div className="flex bg-slate-950 border border-slate-800 rounded-xl p-1 overflow-x-auto text-xs font-medium">
        {(
          [
            ['llm_chat', 'LLM Chat (Streaming)'],
            ['tts_stream', 'TTS Audio Stream'],
            ['voices_kokoro', 'Voices'],
            ['stt_batch', 'STT Batch'],
            ['stt_stream', 'STT Stream (WS)'],
            ['voice_stream', 'Voice Pipeline (WS)'],
            ['models_registry', 'Models & Registry'],
            ['health_system', 'Health & System'],
          ] as [EndpointId, string][]
        ).map(([id, label]) => (
          <button
            key={id}
            onClick={() => selectEndpointTab(id)}
            className={`flex-1 py-2 px-3 rounded-lg whitespace-nowrap transition-all ${
              endpoint === id ? 'bg-indigo-600 text-white shadow-sm' : 'text-slate-400 hover:text-slate-200'
            }`}
          >
            {label}
          </button>
        ))}
      </div>

      {/* Controls Bar: Model, Voice, Language & Key Customization */}
      <div className="bg-slate-950 border border-slate-800 rounded-xl p-4 flex flex-wrap items-center justify-between gap-4 text-xs">
        <div className="flex flex-wrap items-center gap-4">
          {/* Model picker (for LLM / TTS Stream / Voices / STT / Voice Pipeline) */}
          {endpoint !== 'models_registry' && endpoint !== 'health_system' && (
            <div className="flex items-center gap-2">
              <Cpu className="w-3.5 h-3.5 text-indigo-400" />
              <span className="text-slate-400 font-medium">Model:</span>
              <select
                value={selectedModel}
                onChange={(e) => setSelectedModel(e.target.value)}
                className="bg-slate-900 border border-slate-800 rounded-lg px-2.5 py-1.5 text-slate-200 outline-none font-mono"
              >
                {models.length === 0 ? (
                  <option value="">No models available for this task</option>
                ) : (
                  models.map((m) => (
                    <option key={m.id} value={m.id}>
                      {m.name} {m.kind ? `(${m.kind})` : ''}
                    </option>
                  ))
                )}
              </select>
              {modelsError && (
                <span className="text-rose-400 text-[11px]">{modelsError}</span>
              )}
            </div>
          )}

          {/* Models & Registry endpoint selector + filters */}
          {endpoint === 'models_registry' && (
            <>
              <div className="flex items-center gap-2">
                <Layers className="w-3.5 h-3.5 text-indigo-400" />
                <span className="text-slate-400 font-medium">Endpoint:</span>
                <select
                  value={modelsSubEndpoint}
                  onChange={(e) => setModelsSubEndpoint(e.target.value as ModelsSubEndpoint)}
                  className="bg-slate-900 border border-slate-800 rounded-lg px-2.5 py-1.5 text-slate-200 outline-none font-mono"
                >
                  <option value="/v1/models">/v1/models</option>
                  <option value="/v1/models/stt">/v1/models/stt</option>
                  <option value="/v1/capabilities">/v1/capabilities</option>
                  <option value="/v1/models/installed">/v1/models/installed</option>
                </select>
              </div>
              {modelsSubEndpoint === '/v1/models' && (
                <>
                  <div className="flex items-center gap-1.5">
                    <span className="text-slate-400 font-medium">task:</span>
                    <select
                      value={filterTask}
                      onChange={(e) => setFilterTask(e.target.value)}
                      className="bg-slate-900 border border-slate-800 rounded-lg px-2 py-1.5 text-slate-200 outline-none font-mono"
                    >
                      <option value="">all</option>
                      <option value="stt">stt</option>
                      <option value="tts">tts</option>
                      <option value="llm">llm</option>
                    </select>
                  </div>
                  <div className="flex items-center gap-1.5">
                    <span className="text-slate-400 font-medium">kind:</span>
                    <select
                      value={filterKind}
                      onChange={(e) => setFilterKind(e.target.value)}
                      className="bg-slate-900 border border-slate-800 rounded-lg px-2 py-1.5 text-slate-200 outline-none font-mono"
                    >
                      <option value="">all</option>
                      <option value="streaming">streaming</option>
                      <option value="batch">batch</option>
                    </select>
                  </div>
                  <div className="flex items-center gap-1.5">
                    <span className="text-slate-400 font-medium">backend:</span>
                    <input
                      type="text"
                      value={filterBackend}
                      onChange={(e) => setFilterBackend(e.target.value)}
                      placeholder="parakeet-cpp"
                      className="bg-slate-900 border border-slate-800 rounded-lg px-2 py-1.5 text-slate-300 font-mono text-[11px] w-28 outline-none"
                    />
                  </div>
                </>
              )}
            </>
          )}

          {/* Voices (Kokoro) endpoint selector + preview voice_id */}
          {endpoint === 'voices_kokoro' && (
            <>
              <div className="flex items-center gap-2">
                <Volume2 className="w-3.5 h-3.5 text-indigo-400" />
                <span className="text-slate-400 font-medium">Endpoint:</span>
                <select
                  value={voicesSubEndpoint}
                  onChange={(e) => setVoicesSubEndpoint(e.target.value as VoicesSubEndpoint)}
                  className="bg-slate-900 border border-slate-800 rounded-lg px-2.5 py-1.5 text-slate-200 outline-none font-mono"
                >
                  <option value="/v1/voices">/v1/voices</option>
                  <option value="/v1/tts/models">/v1/tts/models</option>
                  <option value="/v1/voices/{id}/preview">/v1/voices/{'{id}'}/preview</option>
                </select>
              </div>
              <div className="flex items-center gap-2">
                <span className="text-slate-400 font-medium">voice_id:</span>
                <select
                  value={previewVoiceId}
                  onChange={(e) => setPreviewVoiceId(e.target.value)}
                  className="bg-slate-900 border border-slate-800 rounded-lg px-2.5 py-1.5 text-slate-200 outline-none font-mono"
                >
                  {(voices.length > 0 ? voices : FALLBACK_VOICES).map((v) => (
                    <option key={v.id} value={v.id}>
                      {v.id} — {v.name}{v.gender || v.language ? ` (${[v.gender, v.language].filter(Boolean).join(', ')})` : ''}
                    </option>
                  ))}
                </select>
                {voicesError && (
                  <span className="text-amber-400 text-[11px]">{voicesError}</span>
                )}
              </div>
            </>
          )}

          {/* Health & System endpoint selector */}
          {endpoint === 'health_system' && (
            <div className="flex items-center gap-2">
              <Activity className="w-3.5 h-3.5 text-indigo-400" />
              <span className="text-slate-400 font-medium">Endpoint:</span>
              <select
                value={healthSubEndpoint}
                onChange={(e) => setHealthSubEndpoint(e.target.value as HealthSubEndpoint)}
                className="bg-slate-900 border border-slate-800 rounded-lg px-2.5 py-1.5 text-slate-200 outline-none font-mono"
              >
                <option value="/health/live">/health/live</option>
                <option value="/health/ready">/health/ready</option>
                <option value="/resources">/resources</option>
                <option value="/metrics">/metrics</option>
              </select>
            </div>
          )}

          {/* Voice picker for TTS */}
          {endpoint === 'tts_stream' && (
            <div className="flex items-center gap-2">
              <Volume2 className="w-3.5 h-3.5 text-indigo-400" />
              <span className="text-slate-400 font-medium">Voice:</span>
              <select
                value={selectedVoice}
                onChange={(e) => setSelectedVoice(e.target.value)}
                className="bg-slate-900 border border-slate-800 rounded-lg px-2.5 py-1.5 text-slate-200 outline-none font-mono"
              >
                {voices.map((v) => (
                  <option key={v.id} value={v.id}>
                    {v.name}
                  </option>
                ))}
              </select>
              {voicesError && (
                <span className="text-amber-400 text-[11px]">{voicesError}</span>
              )}
            </div>
          )}

          {/* Key placeholder input */}
          <div className="flex items-center gap-2">
            <span className="text-slate-400 font-medium">Test Key:</span>
            <input
              type="text"
              value={apiKey}
              onChange={(e) => setApiKey(e.target.value)}
              placeholder="va_live_••••••"
              className="bg-slate-900 border border-slate-800 rounded-lg px-2.5 py-1.5 text-slate-300 font-mono text-[11px] w-36 outline-none"
            />
          </div>

          {/* Gateway Base URL input */}
          <div className="flex items-center gap-2">
            <span className="text-slate-400 font-medium">Gateway URL:</span>
            <input
              type="text"
              value={baseUrl}
              onChange={(e) => setBaseUrl(e.target.value)}
              placeholder="http://127.0.0.1:8000"
              className="bg-slate-900 border border-slate-800 rounded-lg px-2.5 py-1.5 text-slate-300 font-mono text-[11px] w-56 outline-none focus:border-indigo-500"
              title="Gateway URL used across all code snippets"
            />
          </div>
        </div>

        {/* Language Tabs */}
        <div className="flex bg-slate-900 border border-slate-800 rounded-lg p-0.5">
          <button
            onClick={() => setLang('python')}
            className={`px-3 py-1 rounded text-xs font-medium transition-all ${
              lang === 'python' ? 'bg-indigo-600 text-white' : 'text-slate-400 hover:text-slate-200'
            }`}
          >
            Python
          </button>
          <button
            onClick={() => setLang('curl')}
            className={`px-3 py-1 rounded text-xs font-medium transition-all ${
              lang === 'curl' ? 'bg-indigo-600 text-white' : 'text-slate-400 hover:text-slate-200'
            }`}
          >
            curl
          </button>
          <button
            onClick={() => setLang('javascript')}
            className={`px-3 py-1 rounded text-xs font-medium transition-all ${
              lang === 'javascript' ? 'bg-indigo-600 text-white' : 'text-slate-400 hover:text-slate-200'
            }`}
          >
            JavaScript
          </button>
          {endpoint === 'llm_chat' && (
            <button
              onClick={() => setLang('openai')}
              className={`px-3 py-1 rounded text-xs font-medium transition-all ${
                lang === 'openai' ? 'bg-indigo-600 text-white' : 'text-slate-400 hover:text-slate-200'
              }`}
            >
              OpenAI SDK
            </button>
          )}
        </div>
      </div>

      {/* Snippet Code Window */}
      <div className="bg-slate-950 border border-slate-800 rounded-xl overflow-hidden shadow-sm">
        <div className="flex items-center justify-between px-4 py-2.5 bg-slate-900/90 border-b border-slate-800 text-xs">
          <div className="flex items-center gap-2 text-slate-400 font-mono text-[11px]">
            <Code2 className="w-3.5 h-3.5 text-indigo-400" />
            <span>
              {endpoint === 'voices_kokoro' ? `voices_${selectedModel || 'kokoro'}` : endpoint} · {lang}
            </span>
          </div>

          <div className="flex items-center gap-2">
            <button
              onClick={handleTryIt}
              disabled={testing}
              className="flex items-center gap-1.5 px-3 py-1 bg-emerald-600/15 border border-emerald-500/30 text-emerald-400 hover:bg-emerald-600/25 rounded-md font-semibold text-[11px] transition-all"
            >
              <Play className="w-3 h-3 fill-current" />
              <span>{testing ? 'Executing...' : 'Try It (Admin Session)'}</span>
            </button>

            <button
              onClick={handleCopy}
              className="flex items-center gap-1.5 px-3 py-1 bg-slate-800 hover:bg-slate-700 text-slate-200 rounded-md font-medium text-[11px] transition-all"
            >
              {copied ? <Check className="w-3 h-3 text-emerald-400" /> : <Copy className="w-3 h-3" />}
              <span>{copied ? 'Copied!' : 'Copy Code'}</span>
            </button>
          </div>
        </div>

        <pre className="p-4 text-xs font-mono text-slate-200 overflow-x-auto leading-relaxed bg-slate-950/60">
          <code>{renderSnippet()}</code>
        </pre>
      </div>

      {/* Try It Output Box */}
      {testOutput && (
        <div className="bg-slate-950 border border-slate-800 rounded-xl p-4 space-y-2 text-xs">
          <div className="flex items-center justify-between text-slate-400 font-semibold">
            <div className="flex items-center gap-2">
              <span>Execution Response</span>
              {testMeta && (
                <span className={`font-mono text-[10px] px-2 py-0.5 rounded border ${
                  testMeta.status >= 200 && testMeta.status < 300
                    ? 'text-emerald-400 border-emerald-500/30 bg-emerald-500/10'
                    : 'text-amber-400 border-amber-500/30 bg-amber-500/10'
                }`}>
                  HTTP {testMeta.status} · {testMeta.elapsedMs} ms
                </span>
              )}
            </div>
            <button
              onClick={() => {
                setTestOutput(null);
                setTestMeta(null);
                if (previewAudioUrl) {
                  URL.revokeObjectURL(previewAudioUrl);
                  setPreviewAudioUrl(null);
                }
              }}
              className="text-[10px] text-slate-500 hover:text-slate-300"
            >
              Clear
            </button>
          </div>
          <pre className="p-3 bg-slate-900 border border-slate-800 rounded-lg font-mono text-slate-300 overflow-x-auto text-[11px]">
            {testOutput}
          </pre>
          {previewAudioUrl && (
            <div className="pt-1">
              <audio controls src={previewAudioUrl} className="w-full h-9" />
            </div>
          )}
        </div>
      )}

      {/* Endpoint Specifications & Error Codes Table */}
      <div className="grid grid-cols-1 md:grid-cols-2 gap-6 text-xs">
        <div className="bg-slate-950 border border-slate-800 rounded-xl p-5 space-y-3">
          <h3 className="font-semibold text-slate-200 text-sm">Response Specs & Encodings</h3>
          <ul className="space-y-2 text-slate-400">
            <li className="flex justify-between py-1 border-b border-slate-900">
              <span>TTS Stream Audio Format:</span>
              <span className="text-slate-200 font-mono">24,000 Hz, 16-bit mono PCM</span>
            </li>
            <li className="flex justify-between py-1 border-b border-slate-900">
              <span>STT Input Format:</span>
              <span className="text-slate-200 font-mono">16,000 Hz mono WAV recommended</span>
            </li>
            <li className="flex justify-between py-1 border-b border-slate-900">
              <span>Chat Protocol:</span>
              <span className="text-slate-200 font-mono">Server-Sent Events (SSE) data: [DONE]</span>
            </li>
            <li className="flex justify-between py-1">
              <span>Gateway Port:</span>
              <span className="text-indigo-400 font-mono">8000 (Internal engines unreachable)</span>
            </li>
          </ul>
        </div>

        <div className="bg-slate-950 border border-slate-800 rounded-xl p-5 space-y-3">
          <h3 className="font-semibold text-slate-200 text-sm">Common Error Codes</h3>
          <div className="space-y-1.5 text-slate-400 font-mono text-[11px]">
            <div className="flex items-center justify-between">
              <span className="text-amber-400">401 UNAUTHORIZED</span>
              <span className="font-sans text-slate-400 text-[10px]">Missing, invalid, or expired key</span>
            </div>
            <div className="flex items-center justify-between">
              <span className="text-amber-400">403 FORBIDDEN</span>
              <span className="font-sans text-slate-400 text-[10px]">Model not in key allowlist or missing scope</span>
            </div>
            <div className="flex items-center justify-between">
              <span className="text-amber-400">429 QUOTA_EXCEEDED</span>
              <span className="font-sans text-slate-400 text-[10px]">Rate limit or daily quota cap reached</span>
            </div>
            <div className="flex items-center justify-between">
              <span className="text-rose-400">503 SERVICE_UNAVAILABLE</span>
              <span className="font-sans text-slate-400 text-[10px]">Backend concurrency queue full</span>
            </div>
          </div>
        </div>
      </div>
    </div>
  );
};
