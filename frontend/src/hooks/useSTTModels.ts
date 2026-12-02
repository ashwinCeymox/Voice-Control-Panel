import { useState, useEffect, useCallback, useMemo } from 'react';
import { apiClient } from '../api/client';
import { resolveSttStreamingUi } from '../utils/sttStreaming';

export interface STTModel {
  id: string;
  name: string;
  task: string;
  kind: 'batch' | 'streaming';
  streaming_mode: 'native' | 'none';
  streaming_backend: string | null;
  transports: string[];
  provider?: string;
  backend?: string | null;
  runtime?: string | null;
  isNative: boolean;
  available: boolean;
  unavailable_reason?: string;
  installed: boolean;
  install_status?: string;
}

export interface UseSTTModelsResult {
  streamingModels: STTModel[];
  batchModels: STTModel[];
  allSTTModels: STTModel[];
  loading: boolean;
  error: string | null;
  refresh: () => Promise<void>;
  setAllSTTModels: React.Dispatch<React.SetStateAction<STTModel[]>>;
}

function classifySTTModel(m: any): STTModel {
  const uiSpec = resolveSttStreamingUi(m);
  const idLow = (m.id || '').toLowerCase();
  const isCtc = idLow.includes('_ctc') || idLow.includes('-ctc') || idLow.includes('ctc_');
  const isSileroVad = idLow.includes('silero-vad') || idLow.includes('silero_vad');

  const isNative = uiSpec.isNative && !isCtc && !isSileroVad;
  const kind: 'batch' | 'streaming' =
    isNative && (m.kind === 'streaming' || uiSpec.streamingMode === 'native')
      ? 'streaming'
      : 'batch';

  return {
    id: m.id,
    name: m.display_name || m.name || m.id,
    task: m.task || 'stt',
    kind,
    streaming_mode: isNative ? 'native' : 'none',
    streaming_backend: isNative ? uiSpec.streamingBackend : null,
    transports: Array.isArray(m.transports) ? m.transports : [],
    provider: m.engine || m.provider,
    backend: m.backend || m.runtime || null,
    runtime: m.runtime || m.backend || null,
    isNative,
    available: m.available !== false,
    unavailable_reason: m.unavailable_reason,
    installed: m.installed !== false,
    install_status: m.install_status || 'installed',
  };
}

export function useSTTModels(refreshOnFocus = true): UseSTTModelsResult {
  const [allSTTModels, setAllSTTModels] = useState<STTModel[]>([]);
  const [loading, setLoading] = useState<boolean>(true);
  const [error, setError] = useState<string | null>(null);

  const refresh = useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      const data = await apiClient<any>('/v1/models?task=stt&available=true');
      const rawList = data.data || data.models || (Array.isArray(data) ? data : []);
      setAllSTTModels(rawList.map(classifySTTModel));
    } catch (err: any) {
      setError(err?.message || 'Failed to fetch STT models');
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    refresh();
    if (!refreshOnFocus) return;
    const onFocus = () => {
      refresh();
    };
    window.addEventListener('focus', onFocus);
    return () => window.removeEventListener('focus', onFocus);
  }, [refresh, refreshOnFocus]);

  const streamingModels = useMemo(
    () => allSTTModels.filter((m) => m.kind === 'streaming' && m.isNative && m.available !== false),
    [allSTTModels]
  );

  const batchModels = useMemo(
    () => allSTTModels.filter((m) => !(m.kind === 'streaming' && m.isNative && m.available !== false)),
    [allSTTModels]
  );

  return {
    streamingModels,
    batchModels,
    allSTTModels,
    loading,
    error,
    refresh,
    setAllSTTModels,
  };
}
