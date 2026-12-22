import { compareQuality } from './quality.mjs';

// Source adapters return streams for a canonical title and, for TV, an exact episode.
export function mediaKey(item) {
  if (!['movie', 'tv'].includes(item.kind) || !item.id) throw new Error('Нет ID карточки');
  if (item.kind === 'movie') return `movie:${item.id}`;
  if (!Number.isInteger(item.season) || item.season < 0 ||
      !Number.isInteger(item.episode) || item.episode < 1) {
    throw new Error('Выбери сезон и серию');
  }
  return `tv:${item.id}:${item.season}:${item.episode}`;
}

export function isRussian(value = '') {
  return /^(ru(?:s)?(?:[-_]|$)|russian(?:\b|$)|рус(?:ский|ская|ская дорожка|\.|$))/i.test(String(value).trim());
}

function normalize(row, source, item) {
  if (!row || row.mediaKey !== mediaKey(item) || typeof row.url !== 'string') return null;
  let url;
  try {
    url = new URL(row.url, source.baseUrl ?? location.href);
  } catch {
    return null;
  }
  if (!['http:', 'https:'].includes(url.protocol) || url.username || url.password) return null;
  const seconds = Number(row.duration) || 0;
  if (seconds < 0 || (item.duration && seconds && !durationFits(item.duration, seconds))) return null;
  const language = isRussian(row.language) ? 'ru' : row.language === 'none' ? 'none' : 'unknown';
  const format = row.format === 'dash' || /\.mpd$/i.test(url.pathname) ? 'dash' :
    row.format === 'hls' || /\.m3u8$/i.test(url.pathname) ? 'hls' : 'file';
  if (language === 'unknown' && format === 'file') return null;

  return {
    source: source.id,
    name: source.name,
    key: row.mediaKey,
    url: url.href,
    seconds,
    width: Math.max(0, Number(row.width) || 0),
    height: Math.max(0, Number(row.height) || 0),
    voice: typeof row.voice === 'string' ? row.voice.trim().slice(0, 128) : '',
    audioTrackId: typeof row.audioTrackId === 'string' ? row.audioTrackId.trim().slice(0, 128) : '',
    edition: typeof row.edition === 'string' ? row.edition.trim().slice(0, 128) : '',
    language,
    format
  };
}

export function durationFits(expected, measured) {
  return Number.isFinite(measured) && measured > 1 &&
    (!expected || Math.abs(expected - measured) <= Math.max(5, expected * 0.08));
}

export async function findStreams(item, sources, signal) {
  const wanted = sources.filter(source => source.supports?.(item) !== false);
  const results = await Promise.allSettled(wanted.map(async source => {
    const request = new AbortController();
    const cancel = () => request.abort();
    const timer = setTimeout(
      cancel,
      source.timeoutMs ?? (source.id === 'trailer' ? 18000 : source.id === 'torrents' ? 11000 : 8000)
    );
    signal.addEventListener('abort', cancel, { once: true });
    try {
      signal.throwIfAborted();
      const rows = await new Promise((resolve, reject) => {
        request.signal.addEventListener('abort', () => reject(new Error('Источник не ответил')), { once: true });
        Promise.resolve().then(() => source.find(item, request.signal)).then(resolve, reject);
      });
      return Array.isArray(rows) ? rows.map(row => normalize(row, source, item)).filter(Boolean) : [];
    } finally {
      clearTimeout(timer);
      signal.removeEventListener('abort', cancel);
    }
  }));
  signal.throwIfAborted();

  const unique = new Map();
  for (const candidate of results.flatMap(result => result.status === 'fulfilled' ? result.value : [])) {
    unique.set(`${candidate.source}\n${candidate.url}`, candidate);
  }
  return [...unique.values()].sort((a, b) => compareQuality(a, b) ||
    Number(b.language === 'ru') - Number(a.language === 'ru'));
}

// Each configured endpoint is a provider-specific adapter, supplied by the operator.
// It must return an array (or {streams: array}), with the actual matched mediaKey.
// Prefer the provider's verified external IDs when constructing that key.
export function jsonSource({ id, name, endpoint }) {
  const baseUrl = new URL(endpoint, import.meta.url);
  if (!id || !name || !['http:', 'https:'].includes(baseUrl.protocol) ||
      baseUrl.username || baseUrl.password) throw new Error('Неверный адрес источника');
  return {
    id, name, baseUrl,
    async find(item, signal) {
      const url = new URL(baseUrl);
      const fields = {
        mediaKey: mediaKey(item), id: item.id, kind: item.kind,
        season: item.season, episode: item.episode, title: item.title,
        originalTitle: item.originalTitle, year: item.year, duration: item.duration,
        imdb: item.imdb, kp: item.kp, ytKey: item.ytKey
      };
      for (const [key, value] of Object.entries(fields)) {
        if (value !== undefined && value !== null) url.searchParams.set(key, value);
      }
      const response = await fetch(url, { signal, cache: 'no-store' });
      if (!response.ok) throw new Error(`Источник ответил ${response.status}`);
      const body = await response.json();
      return body.streams ?? body;
    }
  };
}
