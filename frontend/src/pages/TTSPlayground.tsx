import React, { useState, useEffect, useMemo, useRef } from 'react';
import { Play, Square, RefreshCw, Volume2, AlertCircle, Search, ChevronDown, Download } from 'lucide-react';
import { StreamingPCMPlayer } from '../audio/pcmPlayer';
import { buildWavFromPcmChunks, formatWavFilename, parseSampleRateFromHeaders } from '../audio/wav';
import { Voice } from '../types/api';
import { fetchWithAuth } from '../api/client';
import { formatLanguageLabel, isFreeLanguageEngine, normalizeLangToIso } from '../utils/languageNames';

interface TTSModelOption {
  id: string;
  name: string;
  languages?: string[];
  language_selectable?: boolean;
}

export const TTSPlayground: React.FC = () => {
  const [text, setText] = useState(
    'Hello! This is a test of self-hosted text to speech synthesis using Kokoro on an Apple Silicon M2.'
  );
  const [installedModels, setInstalledModels] = useState<TTSModelOption[]>([]);
  const [selectedModel, setSelectedModel] = useState<string>('');
  const [selectedLanguage, setSelectedLanguage] = useState<string>('');
  const [langQuery, setLangQuery] = useState<string>('');
  const [langOpen, setLangOpen] = useState<boolean>(false);
  const [langActiveIdx, setLangActiveIdx] = useState<number>(0);
  const langBoxRef = useRef<HTMLDivElement | null>(null);
  const [voices, setVoices] = useState<Voice[]>([]);
  const [voiceId, setVoiceId] = useState<string>('af_heart');
  const [speed, setSpeed] = useState<number>(1.0);
  const [loading, setLoading] = useState<boolean>(false);
  const [previewingId, setPreviewingId] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);

  const [player] = useState(() => new StreamingPCMPlayer(24000));
  const abortControllerRef = useRef<AbortController | null>(null);
  const recordedChunksRef = useRef<Uint8Array[]>([]);
  const [canDownload, setCanDownload] = useState<boolean>(false);
  const [downloadSampleRate, setDownloadSampleRate] = useState<number>(24000);
  const [firstAudioMs, setFirstAudioMs] = useState<number | null>(null);

  const clearRecordedAudio = () => {
    recordedChunksRef.current = [];
    setCanDownload(false);
  };

  useEffect(() => {
    clearRecordedAudio();
  }, [selectedModel, voiceId, selectedLanguage, speed, text]);

  useEffect(() => {
    return () => {
      abortControllerRef.current?.abort();
      player.stop();
      recordedChunksRef.current = [];
    };
  }, [player]);

  useEffect(() => {
    fetchTTSOptions();
  }, []);

  const currentModelObj = useMemo(
    () => installedModels.find((m) => m.id === selectedModel),
    [installedModels, selectedModel]
  );
  const modelLanguages = useMemo(
    () => (currentModelObj?.languages && currentModelObj.languages.length > 0 ? currentModelObj.languages : ['en']),
    [currentModelObj]
  );

  // Reset language to a valid default when switching models
  useEffect(() => {
    if (!selectedModel) return;
    const langs = modelLanguages;
    const preferred =
      langs.find((l) => l.toLowerCase() === 'auto') ||
      langs.find((l) => l.toLowerCase() === 'en' || l.toLowerCase() === 'en-us') ||
      langs[0] ||
      '';
    setSelectedLanguage(preferred);
    setLangQuery('');
    setLangOpen(false);
    setLangActiveIdx(0);
    fetchVoicesForModel(selectedModel);
  }, [selectedModel, modelLanguages]);

  useEffect(() => {
    const handleClickOutside = (e: MouseEvent) => {
      if (langBoxRef.current && !langBoxRef.current.contains(e.target as Node)) {
        setLangOpen(false);
      }
    };
    document.addEventListener('mousedown', handleClickOutside);
    return () => document.removeEventListener('mousedown', handleClickOutside);
  }, []);

  const filteredLanguages = useMemo(() => {
    const q = langQuery.trim().toLowerCase();
    if (!q) return modelLanguages.slice(0, 100);
    return modelLanguages
      .filter((code) => formatLanguageLabel(code).toLowerCase().includes(q))
      .slice(0, 100);
  }, [modelLanguages, langQuery]);

  const displayedVoices = useMemo(() => {
    if (isFreeLanguageEngine(selectedModel) || !selectedLanguage) return voices;
    const selLower = selectedLanguage.toLowerCase();
    if (selLower === 'auto' || selLower === 'multilingual') return voices;
    const selIso = normalizeLangToIso(selectedLanguage);
    const matching = voices.filter((v) => {
      const vLang = (v.language || '').toLowerCase();
      if (vLang && vLang !== 'unknown' && vLang !== 'multilingual') {
        return vLang === selLower || normalizeLangToIso(vLang) === selIso || vLang.startsWith(`${selIso}-`);
      }
      if (selLower === 'en-us') return v.voice_id.startsWith('af_') || v.voice_id.startsWith('am_');
      if (selLower === 'en-gb') return v.voice_id.startsWith('bf_') || v.voice_id.startsWith('bm_');
      return true;
    });
    return matching.length > 0 ? matching : voices;
  }, [voices, selectedModel, selectedLanguage]);

  useEffect(() => {
    if (displayedVoices.length > 0 && !displayedVoices.some((v) => v.voice_id === voiceId)) {
      setVoiceId(displayedVoices[0].voice_id);
    }
  }, [displayedVoices, voiceId]);

  const fetchVoicesForModel = async (modelId?: string) => {
    try {
      const qs = modelId ? `?model_id=${encodeURIComponent(modelId)}` : '';
      const voicesRes = await fetchWithAuth(`/v1/voices${qs}`);
      if (voicesRes.ok) {
        const vData = await voicesRes.json();
        const vList: Voice[] = vData.voices || [];
        if (vList.length > 0) {
          setVoices(vList);
          setVoiceId((prev) => (prev && vList.some((v) => v.voice_id === prev) ? prev : vList[0].voice_id));
          return;
        }
      }
    } catch (err: any) {
      console.error('Error fetching TTS voices:', err);
    }
    const defaultVoice: Voice = {
      voice_id: 'af_heart',
      name: 'Heart (Default)',
      category: 'female',
      gender: 'female',
      settings: { speed: 1.0 },
    };
    setVoices([defaultVoice]);
    setVoiceId('af_heart');
  };

  const fetchTTSOptions = async () => {
    let initialModel = '';
    try {
      // 1. Fetch TTS models
      const modelsRes = await fetchWithAuth('/v1/tts/models');
      if (modelsRes.ok) {
        const mData = await modelsRes.json();
        if (mData.models && mData.models.length > 0) {
          setInstalledModels(mData.models);
          initialModel = mData.models[0].id;
          setSelectedModel(initialModel);
        }
      }
    } catch (err: any) {
      console.error('Error fetching TTS models:', err);
    }
    await fetchVoicesForModel(initialModel || undefined);
  };

  const handlePreviewVoice = async (vId: string) => {
    const targetVid = (vId || 'af_heart').trim();
    try {
      setPreviewingId(targetVid);
      setError(null);
      const previewQs = selectedModel ? `?model_id=${encodeURIComponent(selectedModel)}` : '';
      const res = await fetchWithAuth(`/v1/voices/${encodeURIComponent(targetVid)}/preview${previewQs}`, {
        method: 'POST',
      });
      if (!res.ok) {
        let errMsg = `Preview synthesis failed (HTTP ${res.status})`;
        try {
          const contentType = res.headers.get('content-type') || '';
          if (contentType.includes('application/json')) {
            const errJson = await res.json();
            errMsg = errJson.error?.message || errJson.detail || errJson.message || errMsg;
          } else {
            const textResp = await res.text();
            if (textResp && !textResp.includes('<!DOCTYPE') && !textResp.includes('<html')) {
              errMsg = textResp.slice(0, 160);
            } else {
              errMsg = `LocalTTS engine unreachable (HTTP ${res.status}). Verify local-tts process.`;
            }
          }
        } catch {}
        throw new Error(errMsg);
      }
      const contentType = res.headers.get('content-type') || '';
      if (contentType.includes('text/html')) {
        throw new Error('Received unexpected HTML response instead of audio stream.');
      }
      const rawPcm = await res.arrayBuffer();
      player.feed(rawPcm);
    } catch (err: any) {
      setError(err.message);
    } finally {
      setPreviewingId(null);
    }
  };

  const handleSynthesize = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!text.trim()) return;

    abortControllerRef.current?.abort();
    player.stop();
    clearRecordedAudio();
    setFirstAudioMs(null);

    const controller = new AbortController();
    abortControllerRef.current = controller;
    const reqStart = performance.now();

    const activeVoice = (voiceId || (voices.length > 0 ? voices[0].voice_id : 'af_heart')).trim() || 'af_heart';

    try {
      setLoading(true);
      setError(null);

      const res = await fetchWithAuth(`/v1/text-to-speech/${encodeURIComponent(activeVoice)}/stream`, {
        method: 'POST',
        signal: controller.signal,
        body: JSON.stringify({
          text,
          model_id: selectedModel || undefined,
          language:
            selectedLanguage && !['auto', 'multilingual'].includes(selectedLanguage.toLowerCase())
              ? selectedLanguage
              : undefined,
          voice_settings: { speed },
        }),
      });

      if (!res.ok) {
        let errMsg = `Synthesis failed (HTTP ${res.status})`;
        try {
          const contentType = res.headers.get('content-type') || '';
          if (contentType.includes('application/json')) {
            const errJson = await res.json();
            errMsg = errJson.error?.message || errJson.detail || errJson.message || errMsg;
          } else {
            const textResp = await res.text();
            if (textResp && !textResp.includes('<!DOCTYPE') && !textResp.includes('<html')) {
              errMsg = textResp.slice(0, 200);
            } else {
              errMsg = `LocalTTS engine unreachable (HTTP ${res.status}). Ensure local-tts is running on port 8880.`;
            }
          }
        } catch {
          // fallback
        }
        throw new Error(errMsg);
      }

      const contentType = res.headers.get('content-type') || '';
      if (contentType.includes('text/html')) {
        throw new Error('Received unexpected HTML response instead of audio stream. Check gateway routing.');
      }

      const sr = parseSampleRateFromHeaders(res.headers);
      setDownloadSampleRate(sr);

      const reader = res.body?.getReader();
      if (!reader) {
        throw new Error('Response stream is unavailable');
      }

      let gotFirstChunk = false;
      while (true) {
        const { done, value } = await reader.read();
        if (done) break;
        if (value && value.byteLength > 0) {
          if (!gotFirstChunk) {
            gotFirstChunk = true;
            setFirstAudioMs(Math.round(performance.now() - reqStart));
          }
          recordedChunksRef.current.push(value);
          player.feed(value);
        }
      }

      if (!controller.signal.aborted && recordedChunksRef.current.length > 0) {
        setCanDownload(true);
      }
    } catch (err: unknown) {
      clearRecordedAudio();
      if (err instanceof DOMException && err.name === 'AbortError') {
        return;
      }
      setError(err instanceof Error ? err.message : 'Error generating speech');
    } finally {
      if (abortControllerRef.current === controller) {
        abortControllerRef.current = null;
        setLoading(false);
      }
    }
  };

  const handleStop = () => {
    abortControllerRef.current?.abort();
    abortControllerRef.current = null;
    player.stop();
    clearRecordedAudio();
    setLoading(false);
  };

  const handleDownload = () => {
    if (recordedChunksRef.current.length === 0) return;
    const wavBytes = buildWavFromPcmChunks(recordedChunksRef.current, downloadSampleRate);
    const blob = new Blob([wavBytes.buffer as ArrayBuffer], { type: 'audio/wav' });
    const url = URL.createObjectURL(blob);
    const activeVoice = (voiceId || (voices.length > 0 ? voices[0].voice_id : 'default')).trim() || 'default';
    const filename = formatWavFilename(selectedModel || 'tts', activeVoice);
    const a = document.createElement('a');
    a.href = url;
    a.download = filename;
    document.body.appendChild(a);
    a.click();
    document.body.removeChild(a);
    URL.revokeObjectURL(url);
  };

  const getGenderBadge = (gender?: string) => {
    switch (gender) {
      case 'female':
        return (
          <span className="px-2 py-0.5 rounded text-[10px] font-medium bg-pink-500/10 text-pink-400 border border-pink-500/20">
            Female
          </span>
        );
      case 'male':
        return (
          <span className="px-2 py-0.5 rounded text-[10px] font-medium bg-sky-500/10 text-sky-400 border border-sky-500/20">
            Male
          </span>
        );
      default:
        return (
          <span className="px-2 py-0.5 rounded text-[10px] font-medium bg-slate-800 text-slate-400 border border-slate-700">
            Unknown
          </span>
        );
    }
  };

  const currentVoice = voices.find((v) => v.voice_id === voiceId);

  return (
    <div className="max-w-4xl mx-auto space-y-6">
      <div>
        <h1 className="text-2xl font-bold tracking-tight text-slate-100 flex items-center gap-2.5">
          <Volume2 className="w-7 h-7 text-emerald-400" />
          Text-to-Speech Playground
        </h1>
        <p className="text-sm text-slate-400 mt-1">
          Synthesize signed 16-bit 24kHz PCM audio with voice picker and gender metadata.
        </p>
      </div>

      {error && (
        <div className="p-3.5 bg-rose-500/10 border border-rose-500/30 rounded-xl flex items-center gap-2.5 text-sm text-rose-300">
          <AlertCircle className="w-4 h-4 text-rose-400 shrink-0" />
          <span>{error}</span>
        </div>
      )}

      {installedModels.length === 0 && (
        <div className="p-4 bg-amber-500/10 border border-amber-500/30 rounded-xl flex items-center justify-between gap-3 text-xs text-amber-300">
          <div className="flex items-center gap-2">
            <AlertCircle className="w-4 h-4 text-amber-400 shrink-0" />
            <span>No text-to-speech models installed. Install Kokoro from the Model Registry to enable speech synthesis.</span>
          </div>
        </div>
      )}

      <div className="grid grid-cols-1 md:grid-cols-3 gap-6">
        {/* Left Column: Voice Picker & Model Select */}
        <div className="bg-slate-950 border border-slate-800 rounded-xl p-5 space-y-4">
          <h2 className="text-xs font-semibold uppercase tracking-wider text-slate-400">
            Voice Configuration
          </h2>

          {/* Installed TTS Model Selector */}
          <div>
            <label className="text-xs text-slate-300 font-medium block mb-1.5">
              Installed TTS Model
            </label>
            <select
              value={selectedModel}
              onChange={(e) => setSelectedModel(e.target.value)}
              disabled={installedModels.length === 0}
              className="w-full bg-slate-900 border border-slate-800 rounded-lg px-3 py-2 text-xs text-slate-200 focus:outline-none focus:border-indigo-500 disabled:opacity-50"
            >
              {installedModels.length === 0 ? (
                <option value="" disabled>No TTS models installed</option>
              ) : (
                installedModels.map((m) => (
                  <option key={m.id} value={m.id}>
                    {m.name || m.id}
                  </option>
                ))
              )}
            </select>
          </div>

          {/* Language Selector: hidden for 1, dropdown for 2-20, searchable combobox for >20 */}
          {modelLanguages.length > 1 && (
            <div ref={langBoxRef} className="relative">
              <label className="text-xs text-slate-300 font-medium block mb-1.5">
                Language ({modelLanguages.length})
              </label>
              {modelLanguages.length <= 20 ? (
                <select
                  value={selectedLanguage}
                  onChange={(e) => setSelectedLanguage(e.target.value)}
                  className="w-full bg-slate-900 border border-slate-800 rounded-lg px-3 py-2 text-xs text-slate-200 focus:outline-none focus:border-indigo-500"
                >
                  {modelLanguages.map((code) => (
                    <option key={code} value={code}>
                      {formatLanguageLabel(code)}
                    </option>
                  ))}
                </select>
              ) : (
                <div>
                  <div className="relative">
                    <Search className="w-3.5 h-3.5 text-slate-500 absolute left-2.5 top-1/2 -translate-y-1/2 pointer-events-none" />
                    <input
                      type="text"
                      value={langOpen ? langQuery : formatLanguageLabel(selectedLanguage)}
                      onFocus={() => {
                        setLangOpen(true);
                        setLangQuery('');
                        setLangActiveIdx(0);
                      }}
                      onChange={(e) => {
                        setLangQuery(e.target.value);
                        setLangOpen(true);
                        setLangActiveIdx(0);
                      }}
                      onKeyDown={(e) => {
                        if (!langOpen) return;
                        if (e.key === 'ArrowDown') {
                          e.preventDefault();
                          setLangActiveIdx((i) => Math.min(i + 1, Math.max(0, filteredLanguages.length - 1)));
                        } else if (e.key === 'ArrowUp') {
                          e.preventDefault();
                          setLangActiveIdx((i) => Math.max(i - 1, 0));
                        } else if (e.key === 'Enter' && filteredLanguages[langActiveIdx]) {
                          e.preventDefault();
                          setSelectedLanguage(filteredLanguages[langActiveIdx]);
                          setLangQuery('');
                          setLangOpen(false);
                        } else if (e.key === 'Escape') {
                          setLangOpen(false);
                        }
                      }}
                      placeholder="Search language (e.g. Malayalam, hi, arb)..."
                      className="w-full bg-slate-900 border border-slate-800 rounded-lg pl-8 pr-7 py-2 text-xs text-slate-200 focus:outline-none focus:border-indigo-500"
                    />
                    <ChevronDown className="w-3.5 h-3.5 text-slate-500 absolute right-2.5 top-1/2 -translate-y-1/2 pointer-events-none" />
                  </div>
                  {langOpen && (
                    <div className="absolute z-30 mt-1 w-full max-h-52 overflow-y-auto bg-slate-900 border border-slate-700 rounded-lg shadow-xl text-xs">
                      {filteredLanguages.length === 0 ? (
                        <div className="px-3 py-2 text-slate-500">No matching languages</div>
                      ) : (
                        filteredLanguages.map((code, idx) => (
                          <button
                            key={code}
                            type="button"
                            onMouseDown={(e) => {
                              e.preventDefault();
                              setSelectedLanguage(code);
                              setLangQuery('');
                              setLangOpen(false);
                            }}
                            className={`w-full text-left px-3 py-1.5 transition ${
                              idx === langActiveIdx
                                ? 'bg-indigo-600/30 text-indigo-200'
                                : code === selectedLanguage
                                ? 'bg-emerald-950/40 text-emerald-300'
                                : 'text-slate-300 hover:bg-slate-800'
                            }`}
                          >
                            {formatLanguageLabel(code)}
                          </button>
                        ))
                      )}
                    </div>
                  )}
                </div>
              )}
            </div>
          )}

          {/* Voice Picker */}
          <div>
            <label className="text-xs text-slate-300 font-medium block mb-1.5">
              Select Voice ({displayedVoices.length})
            </label>
            <div className="space-y-1.5 max-h-56 overflow-y-auto pr-1 scrollbar-thin">
              {displayedVoices.length > 0 ? (
                displayedVoices.map((v) => {
                  const isSelected = v.voice_id === voiceId;
                  return (
                    <div
                      key={v.voice_id}
                      onClick={() => setVoiceId(v.voice_id)}
                      className={`p-2.5 rounded-lg border text-xs cursor-pointer flex items-center justify-between transition ${
                        isSelected
                          ? 'bg-emerald-950/30 border-emerald-500/40 text-emerald-300'
                          : 'bg-slate-900/60 border-slate-800/80 hover:bg-slate-900 text-slate-300'
                      }`}
                    >
                      <div className="flex items-center gap-2 truncate">
                        <span className="font-semibold truncate">{v.name}</span>
                        {(v.category === 'profile' || v.voice_id.startsWith('profile:')) && (
                          <span className="px-2 py-0.5 rounded text-[10px] font-medium bg-indigo-500/15 text-indigo-300 border border-indigo-500/30">
                            Profile
                          </span>
                        )}
                        {getGenderBadge(v.gender)}
                      </div>
                      <button
                        type="button"
                        onClick={(e) => {
                          e.stopPropagation();
                          handlePreviewVoice(v.voice_id);
                        }}
                        disabled={previewingId === v.voice_id}
                        className="p-1 hover:bg-slate-800 rounded text-slate-400 hover:text-slate-100 shrink-0"
                        title="Preview sample"
                      >
                        {previewingId === v.voice_id ? (
                          <RefreshCw className="w-3.5 h-3.5 animate-spin" />
                        ) : (
                          <Play className="w-3.5 h-3.5 fill-current" />
                        )}
                      </button>
                    </div>
                  );
                })
              ) : (
                <div className="text-xs text-slate-500 py-3 text-center">Loading voices...</div>
              )}
            </div>
          </div>

          {/* Speed Slider */}
          <div>
            <div className="flex justify-between text-xs text-slate-300 mb-1.5">
              <span>Speaking Speed</span>
              <span className="font-mono text-emerald-400">{speed}x</span>
            </div>
            <input
              type="range"
              min="0.5"
              max="2.0"
              step="0.05"
              value={speed}
              onChange={(e) => setSpeed(parseFloat(e.target.value))}
              className="w-full accent-emerald-500"
            />
          </div>
        </div>

        {/* Right Column: Text & Synthesizer */}
        <div className="md:col-span-2 bg-slate-950 border border-slate-800 rounded-xl p-5 flex flex-col justify-between space-y-4">
          <form onSubmit={handleSynthesize} className="space-y-4">
            <div>
              <div className="flex items-center justify-between mb-1.5">
                <label className="text-xs text-slate-300 font-medium">Text Input</label>
                {currentVoice && (
                  <span className="text-[11px] text-slate-400 flex items-center gap-1.5">
                    Active: <strong className="text-slate-200">{currentVoice.name}</strong> (
                    {currentVoice.voice_id})
                  </span>
                )}
              </div>
              <textarea
                rows={6}
                value={text}
                onChange={(e) => setText(e.target.value)}
                className="w-full bg-slate-900 border border-slate-800 rounded-lg p-3.5 text-sm text-slate-100 focus:outline-none focus:border-emerald-500 resize-none leading-relaxed"
                placeholder="Enter text to synthesize..."
              />
            </div>

            <div className="flex items-center gap-3">
              <button
                type="submit"
                disabled={loading || !text.trim()}
                className="flex items-center gap-2 bg-emerald-600 hover:bg-emerald-500 disabled:opacity-50 text-white px-5 py-2.5 rounded-lg text-sm font-medium transition shadow-sm"
              >
                {loading ? (
                  <>
                    <RefreshCw className="w-4 h-4 animate-spin" /> Synthesizing...
                  </>
                ) : (
                  <>
                    <Play className="w-4 h-4 fill-current" /> Generate Speech
                  </>
                )}
              </button>

              <button
                type="button"
                onClick={handleStop}
                className="flex items-center gap-2 bg-slate-900 hover:bg-slate-800 border border-slate-800 text-slate-300 px-4 py-2.5 rounded-lg text-sm font-medium transition"
              >
                <Square className="w-4 h-4" /> Stop Audio
              </button>

              {canDownload && (
                <button
                  type="button"
                  onClick={handleDownload}
                  className="flex items-center gap-2 bg-slate-900 hover:bg-slate-800 border border-emerald-500/40 text-emerald-300 px-4 py-2.5 rounded-lg text-sm font-medium transition"
                >
                  <Download className="w-4 h-4" /> Download WAV
                </button>
              )}
            </div>
          </form>

          <div className="p-3 bg-slate-900/40 border border-slate-800/80 rounded-lg text-[11px] text-slate-500 flex items-center justify-between">
            <span>Audio Format: 24kHz Mono 16-bit Signed PCM</span>
            <span>{firstAudioMs !== null ? `First audio: ${firstAudioMs} ms` : 'First audio: —'}</span>
          </div>
        </div>
      </div>
    </div>
  );
};
