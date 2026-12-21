const SPECIAL_LABELS: Record<string, string> = {
  auto: 'Auto-detect',
  multilingual: 'Multilingual (Auto)',
  beijing_dialect: 'Beijing Dialect',
  sichuan_dialect: 'Sichuan Dialect',
  chinese: 'Chinese',
  english: 'English',
  japanese: 'Japanese',
  korean: 'Korean',
  german: 'German',
  french: 'French',
  russian: 'Russian',
  portuguese: 'Portuguese',
  spanish: 'Spanish',
  italian: 'Italian',
  arb: 'Standard Arabic',
};

const NAME_TO_ISO: Record<string, string> = {
  chinese: 'zh',
  beijing_dialect: 'zh',
  sichuan_dialect: 'zh',
  english: 'en',
  japanese: 'ja',
  korean: 'ko',
  german: 'de',
  french: 'fr',
  russian: 'ru',
  portuguese: 'pt',
  spanish: 'es',
  italian: 'it',
};

let displayNames: Intl.DisplayNames | null = null;
try {
  if (typeof Intl !== 'undefined' && typeof Intl.DisplayNames === 'function') {
    displayNames = new Intl.DisplayNames(['en'], { type: 'language' });
  }
} catch {
  displayNames = null;
}

export function getLanguageDisplayName(code: string): string {
  const raw = (code || '').trim();
  if (!raw) return '';
  const lower = raw.toLowerCase();
  if (SPECIAL_LABELS[lower]) {
    return SPECIAL_LABELS[lower];
  }
  if (displayNames) {
    try {
      const resolved = displayNames.of(raw);
      if (resolved && resolved.toLowerCase() !== lower) {
        return resolved;
      }
    } catch {
      // Fallback to bare code
    }
  }
  return raw;
}

export function formatLanguageLabel(code: string): string {
  const raw = (code || '').trim();
  if (!raw) return '';
  const name = getLanguageDisplayName(raw);
  if (name.toLowerCase() === raw.toLowerCase()) {
    return raw;
  }
  return `${name} (${raw})`;
}

export function isFreeLanguageEngine(modelId: string): boolean {
  return (modelId || '').trim().toLowerCase().startsWith('loadtts:');
}

export function normalizeLangToIso(lang: string): string {
  const lower = (lang || '').trim().toLowerCase();
  return NAME_TO_ISO[lower] || lower;
}
