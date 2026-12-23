/**
 * RIFF/WAVE header builder and filename helpers for 16-bit mono PCM streams.
 */

export function parseSampleRateFromHeaders(headers: Headers): number {
  const headerRate = headers.get('x-audio-sample-rate');
  if (headerRate) {
    const parsed = parseInt(headerRate, 10);
    if (Number.isFinite(parsed) && parsed > 0) {
      return parsed;
    }
  }
  const contentType = headers.get('content-type') || '';
  const match = contentType.match(/rate=(\d+)/i);
  if (match) {
    const parsed = parseInt(match[1], 10);
    if (Number.isFinite(parsed) && parsed > 0) {
      return parsed;
    }
  }
  return 24000;
}

export function sanitizeFilenamePart(value: string, fallback: string = 'default'): string {
  const cleaned = (value || '').replace(/[^A-Za-z0-9_-]/g, '');
  return cleaned || fallback;
}

export function formatWavFilename(model: string, voice: string, now: Date = new Date()): string {
  const pad2 = (n: number) => String(n).padStart(2, '0');
  const yyyy = now.getFullYear();
  const mm = pad2(now.getMonth() + 1);
  const dd = pad2(now.getDate());
  const hh = pad2(now.getHours());
  const mi = pad2(now.getMinutes());
  const ss = pad2(now.getSeconds());
  const safeModel = sanitizeFilenamePart(model, 'tts');
  const safeVoice = sanitizeFilenamePart(voice, 'default');
  return `tts_${safeModel}_${safeVoice}_${yyyy}${mm}${dd}-${hh}${mi}${ss}.wav`;
}

export function buildWavFromPcmChunks(chunks: Uint8Array[], sampleRate: number = 24000): Uint8Array {
  let dataByteLength = 0;
  for (const chunk of chunks) {
    dataByteLength += chunk.byteLength;
  }

  const out = new Uint8Array(44 + dataByteLength);
  const view = new DataView(out.buffer);

  const writeAscii = (offset: number, str: string) => {
    for (let i = 0; i < str.length; i++) {
      out[offset + i] = str.charCodeAt(i);
    }
  };

  // RIFF chunk descriptor
  writeAscii(0, 'RIFF');
  view.setUint32(4, 36 + dataByteLength, true);
  writeAscii(8, 'WAVE');

  // fmt sub-chunk (PCM, mono, 16-bit)
  writeAscii(12, 'fmt ');
  view.setUint32(16, 16, true);
  view.setUint16(20, 1, true);
  view.setUint16(22, 1, true);
  view.setUint32(24, sampleRate, true);
  view.setUint32(28, sampleRate * 2, true);
  view.setUint16(32, 2, true);
  view.setUint16(34, 16, true);

  // data sub-chunk
  writeAscii(36, 'data');
  view.setUint32(40, dataByteLength, true);

  let offset = 44;
  for (const chunk of chunks) {
    out.set(chunk, offset);
    offset += chunk.byteLength;
  }

  return out;
}
