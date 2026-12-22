import { findStreams, jsonSource, mediaKey } from './sources.mjs';
import { qualityTier } from './quality.mjs';

const trailerSource = jsonSource({
  id: 'trailer',
  name: 'Трейлер',
  endpoint: new URL('/api/trailer', import.meta.url)
});

const ICONS = {
  play: '<svg viewBox="0 0 24 24" fill="currentColor" aria-hidden="true"><path d="M8 5v14l11-7z"/></svg>',
  episodes: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><line x1="8" y1="6" x2="21" y2="6"/><line x1="8" y1="12" x2="21" y2="12"/><line x1="8" y1="18" x2="21" y2="18"/><circle cx="4" cy="6" r="1" fill="currentColor"/><circle cx="4" cy="12" r="1" fill="currentColor"/><circle cx="4" cy="18" r="1" fill="currentColor"/></svg>',
  sources: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M12 2 2 7l10 5 10-5-10-5z"/><path d="m2 17 10 5 10-5"/><path d="m2 12 10 5 10-5"/></svg>',
  trailer: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="12" cy="12" r="10"/><polygon points="10 8 16 12 10 16 10 8" fill="currentColor" stroke="none"/></svg>'
};

function epCode(item) {
  return `S${String(item.season).padStart(2, '0')}E${String(item.episode).padStart(2, '0')}`;
}

function lastEpStorageKey(seriesId) {
  return `sw_last_ep_v1:${seriesId}`;
}

function loadLastEpisode(seriesId) {
  if (!seriesId) return null;
  try {
    const raw = localStorage.getItem(lastEpStorageKey(seriesId));
    if (!raw) return null;
    const parsed = JSON.parse(raw);
    const season = Number(parsed?.season);
    const episode = Number(parsed?.episode);
    if (Number.isInteger(season) && season >= 0 && Number.isInteger(episode) && episode >= 1) {
      return { season, episode };
    }
  } catch {}
  return null;
}

function saveLastEpisode(item) {
  if (!item || item.kind !== 'tv' || !item.id) return;
  try {
    localStorage.setItem(
      lastEpStorageKey(item.id),
      JSON.stringify({ season: item.season, episode: item.episode, ts: Date.now() })
    );
  } catch {}
}

function isTorrentUrl(url) {
  return /\/api\/torr-hls\/master\.m3u8\b/i.test(String(url || ''));
}

function cleanEpisodeName(name, epNum) {
  const s = String(name || '').trim();
  if (!s) return '';
  if (new RegExp(`^(эпизод|серия|episode|ep\\.?)[\\s#№-]*0*${epNum}$`, 'i').test(s)) return '';
  return s;
}

function epLabel(item) {
  if (item.kind !== 'tv') return item.title;
  const base = `Серия ${item.episode} Сезон ${item.season}`;
  const name = cleanEpisodeName(item.episodeName, item.episode);
  return name ? `${base} — ${name}` : base;
}

function itemTitle(item) {
  return epLabel(item);
}

function cardItems(movie, method) {
  const kind = movie.media_type || method || (movie.name ? 'tv' : 'movie');
  const id = movie.tmdb_id || (movie.source === 'tmdb' ? movie.id : null);
  if (!id) return [];
  const item = {
    kind, id: `tmdb:${id}`, title: movie.title || movie.name,
    originalTitle: movie.original_title || movie.original_name,
    imdb: movie.imdb_id || movie.external_ids?.imdb_id, kp: movie.kinopoisk_id,
    year: Number((movie.release_date || movie.first_air_date || '').slice(0, 4)) || undefined
  };
  if (kind === 'movie') return [{ ...item, duration: Number(movie.runtime) * 60 || undefined }];
  if (kind !== 'tv') return [];
  return (movie.seasons ?? []).filter(season => season.season_number > 0).flatMap(season =>
    Array.from({ length: season.episode_count }, (_, i) =>
      ({ ...item, season: season.season_number, episode: i + 1 })));
}

async function configuredSources() {
  try {
    const response = await fetch(new URL('providers.json', import.meta.url), { cache: 'no-store' });
    if (!response.ok) return [];
    const settings = await response.json();
    return settings.map(jsonSource);
  } catch {
    return [];
  }
}

async function resolveImdbId(movie, method) {
  const existing = movie.imdb_id || movie.external_ids?.imdb_id;
  if (existing) return existing;
  const kind = movie.media_type || method || (movie.name ? 'tv' : 'movie');
  const id = movie.tmdb_id || (movie.source === 'tmdb' ? movie.id : null);
  if (!id || !window.Lampa?.TMDB?.api || !window.Lampa?.TMDB?.key) return undefined;
  try {
    const url = Lampa.TMDB.api(`${kind}/${id}/external_ids?api_key=${Lampa.TMDB.key()}`);
    const response = await fetch(url, { signal: AbortSignal.timeout(3500) });
    if (!response.ok) return undefined;
    const data = await response.json();
    return data?.imdb_id || undefined;
  } catch {
    return undefined;
  }
}

async function resolveTmdbTrailerKey(movie, method) {
  const kind = movie.media_type || method || (movie.name ? 'tv' : 'movie');
  const id = movie.tmdb_id || (movie.source === 'tmdb' ? movie.id : null);
  if (!id || !window.Lampa?.TMDB?.api || !window.Lampa?.TMDB?.key) return undefined;
  for (const lang of ['ru-RU', 'en-US']) {
    try {
      const url = Lampa.TMDB.api(`${kind}/${id}/videos?api_key=${Lampa.TMDB.key()}&language=${lang}`);
      const response = await fetch(url, { signal: AbortSignal.timeout(2500) });
      if (!response.ok) continue;
      const data = await response.json();
      const vids = (data?.results || []).filter(v => v.site === 'YouTube' && v.key);
      const picked =
        vids.find(v => v.type === 'Trailer' && v.official) ||
        vids.find(v => v.type === 'Trailer') ||
        vids.find(v => v.type === 'Teaser') ||
        vids[0];
      if (picked?.key) return picked.key;
    } catch {}
  }
  return undefined;
}

async function fetchEpisodeNames(movie, items) {
  const id = movie.tmdb_id || (movie.source === 'tmdb' ? movie.id : null);
  if (!id || !items.length || items[0].kind !== 'tv' || !window.Lampa?.TMDB?.api || !window.Lampa?.TMDB?.key) return;
  const seasons = [...new Set(items.map(i => i.season))];
  await Promise.allSettled(seasons.map(async seasonNum => {
    try {
      const url = Lampa.TMDB.api(`tv/${id}/season/${seasonNum}?api_key=${Lampa.TMDB.key()}&language=ru-RU`);
      const response = await fetch(url, { signal: AbortSignal.timeout(4000) });
      if (!response.ok) return;
      const data = await response.json();
      const byEp = new Map((data?.episodes || []).map(e => [Number(e.episode_number), e.name]));
      for (const entry of items) {
        if (entry.season === seasonNum && byEp.has(entry.episode)) {
          entry.episodeName = cleanEpisodeName(byEp.get(entry.episode), entry.episode);
        }
      }
    } catch {}
  }));
}

function cleanSourceName(name) {
  return String(name || '').replace(/\s+1080p$/i, '').trim();
}

function tierLabel(tier) {
  if (tier >= 2160) return '4K';
  if (tier >= 1440) return '2K';
  return tier ? `${tier}p` : 'HD';
}

function listSourceOptions(candidates) {
  const seenUrl = new Set();
  const seenSourceTier = new Set();
  const out = [];
  for (const c of candidates) {
    if (seenUrl.has(c.url)) continue;
    seenUrl.add(c.url);
    const tier = qualityTier(c.width, c.height);
    const sourceTierKey = `${c.source}:${tier}:${c.voice || ''}`;
    if (seenSourceTier.has(sourceTierKey)) continue;
    seenSourceTier.add(sourceTierKey);
    out.push({
      source: c.source,
      name: cleanSourceName(c.name),
      tier,
      url: c.url,
      voice: c.voice || 'Русская дорожка'
    });
  }
  return out;
}

function uniqueSourceCount(candidates) {
  return new Set((candidates || []).map(c => c.source)).size;
}

function buildQualityMap(candidates) {
  const quality = {};
  for (const entry of listSourceOptions(candidates)) {
    const defectTag = entry.voice && entry.voice.includes('⚠️')
      ? ` · ${entry.voice.slice(entry.voice.indexOf('⚠️')).trim()}`
      : '';
    let label = `${entry.name} · ${tierLabel(entry.tier)}${defectTag}`;
    if (quality[label]) label = `${label} · ${entry.voice}`;
    quality[label] = entry.url;
  }
  return quality;
}

function warmBestStream(candidates) {
  const best = (candidates || []).find(c => c?.url && !isTorrentUrl(c.url));
  if (!best?.url) return;
  try {
    const u = new URL(best.url);
    if (u.pathname === '/api/dash-1080/manifest.mpd') {
      u.searchParams.set('warm', '1');
      fetch(u.href, { cache: 'no-store' }).catch(() => {});
    } else if (u.pathname === '/api/hls-proxy') {
      fetch(u.href, { cache: 'no-store' }).catch(() => {});
    }
  } catch {}
}

function filterSearchTabs() {
  const keepHeader = el =>
    el.classList.contains('open--search') ||
    el.classList.contains('open--settings') ||
    el.classList.contains('open--profile') ||
    el.classList.contains('full--screen');

  let lastSearchInputAt = 0;
  let searchTextSnapshot = '';
  let searchResetTimer = null;

  const updateSearchPendingText = () => {
    const searchRoot = document.querySelector('.search, .search-box');
    if (!searchRoot) return;
    const input = searchRoot.querySelector('input, .search-box__input, .simple-keyboard-input');
    const curText = (input?.value ?? input?.textContent ?? '').trim();
    if (curText !== searchTextSnapshot) {
      searchTextSnapshot = curText;
      if (curText) {
        lastSearchInputAt = Date.now();
        clearTimeout(searchResetTimer);
        searchResetTimer = setTimeout(updateSearchPendingText, 2600);
      }
    }
    const isPending = Boolean(curText) && (Date.now() - lastSearchInputAt) < 2500;
    searchRoot.querySelectorAll('.empty__descr, .empty__title, .search-results').forEach(el => {
      if (el.children.length > 0 && !el.classList.contains('empty__descr') && !el.classList.contains('empty__title')) return;
      const txt = (el.textContent || '').trim();
      if (isPending && /ничего не найдено/i.test(txt)) {
        el.dataset.swOrigEmpty = txt;
        el.textContent = 'Ищем…';
      } else if (!isPending && el.dataset.swOrigEmpty && txt === 'Ищем…') {
        el.textContent = el.dataset.swOrigEmpty;
        delete el.dataset.swOrigEmpty;
      }
    });
  };

  document.addEventListener('input', () => {
    lastSearchInputAt = Date.now();
    clearTimeout(searchResetTimer);
    searchResetTimer = setTimeout(updateSearchPendingText, 2600);
    updateSearchPendingText();
  }, true);
  document.addEventListener('keydown', () => {
    if (document.querySelector('.search, .search-box')) {
      lastSearchInputAt = Date.now();
      clearTimeout(searchResetTimer);
      searchResetTimer = setTimeout(updateSearchPendingText, 2600);
    }
  }, true);

  const prune = () => {
    updateSearchPendingText();
    document.querySelectorAll('.search-source').forEach(el => {
      const label = (el.querySelector('.search-source__tab')?.textContent || el.textContent || '').trim();
      if (!label) return;
      if (!/^(tmdb|ai|ии)/i.test(label)) {
        el.style.display = 'none';
        el.classList.remove('selector');
      }
    });
    document.querySelectorAll('.head__actions .head__action').forEach(el => {
      if (!keepHeader(el)) {
        el.style.display = 'none';
        el.classList.remove('selector');
      }
    });
    document.querySelectorAll('.player-info__name').forEach(el => {
      const seriesTitle = window.__swActiveSeriesTitle || '';
      if (!seriesTitle) return;
      const txt = (el.textContent || '').trim();
      if (/^Серия\s+\d+\s+Сезон\s+\d+\b/.test(txt) && !txt.startsWith(`${seriesTitle} · `)) {
        el.textContent = `${seriesTitle} · ${txt}`;
      }
    });
    document.querySelectorAll('.selectbox__body').forEach(body => {
      if (body.dataset.swSeasonsDone) return;
      const rows = [...body.querySelectorAll('.selectbox-item')];
      let lastSeason = null;
      let matchedAny = false;
      for (const row of rows) {
        const txt = (row.querySelector('.selectbox-item__title')?.textContent || row.textContent || '').trim();
        const m = txt.match(/^Серия\s+\d+\s+Сезон\s+(\d+)\b/);
        if (!m) continue;
        matchedAny = true;
        const season = m[1];
        if (season !== lastSeason) {
          lastSeason = season;
          const div = document.createElement('div');
          div.className = 'sw-season-divider';
          div.textContent = `Сезон ${season}`;
          row.parentNode?.insertBefore(div, row);
        }
      }
      if (matchedAny) body.dataset.swSeasonsDone = '1';
    });
  };
  prune();
  new MutationObserver(prune).observe(document.body, { childList: true, subtree: true });
}

function install() {
  if (window.smartWatchReady) return;
  window.smartWatchReady = true;
  filterSearchTabs();

  const sourcesPromise = configuredSources();
  const prefetchByKey = new Map();
  let activeCleanup = null;
  let activeUpgradeAbort = null;
  let playSessionSeq = 0;

  function cancelActiveUpgrade() {
    if (activeUpgradeAbort) {
      try { activeUpgradeAbort.abort(); } catch {}
      activeUpgradeAbort = null;
    }
  }

  try {
    Lampa.Player?.listener?.follow('destroy', () => {
      cancelActiveUpgrade();
      playSessionSeq += 1;
      window.__swActiveSeriesTitle = '';
    });
  } catch {}

  function findNearestTorrentSegment(m3u8Text, baseUrl, targetSec) {
    const lines = String(m3u8Text || '').split(/\r?\n/);
    let bestUrl = null;
    let bestDiff = Infinity;
    for (const raw of lines) {
      const line = raw.trim();
      if (!line || line.startsWith('#')) continue;
      try {
        const u = new URL(line, baseUrl);
        const start = Number(u.searchParams.get('start') || '0');
        const diff = Math.abs(start - targetSec);
        if (diff < bestDiff) {
          bestDiff = diff;
          bestUrl = u.href;
        }
      } catch {}
    }
    return bestUrl;
  }

  function restoreVideoPosition(targetTime, wasPaused, playbackRate) {
    if (!Number.isFinite(targetTime) || targetTime < 1) return;
    const startedAt = Date.now();
    const timer = setInterval(() => {
      if (Date.now() - startedAt > 9000) {
        clearInterval(timer);
        return;
      }
      const video = document.querySelector('.player-video__video, video');
      if (!video || video.readyState < 1) return;
      clearInterval(timer);
      try {
        if (Math.abs((video.currentTime || 0) - targetTime) > 1.5) {
          video.currentTime = targetTime;
        }
        if (playbackRate && playbackRate !== 1) video.playbackRate = playbackRate;
        if (wasPaused) video.pause();
      } catch {}
    }, 150);
  }

  function scheduleTorrentUpgrade({ sessionId, item, idx, candidates, torrent1080, playlist }) {
    cancelActiveUpgrade();
    const controller = new AbortController();
    activeUpgradeAbort = controller;
    const { signal } = controller;

    const isStillActive = () => {
      if (signal.aborted || sessionId !== playSessionSeq) return false;
      const video = document.querySelector('.player-video__video, video');
      return Boolean(video && document.body.contains(video));
    };

    (async () => {
      try {
        // Step 1: Resolve torrent metadata + Russian audio via TorrServer + ffprobe
        const res = await fetch(torrent1080.url, { signal, cache: 'no-store' });
        if (!res.ok || !isStillActive()) return;
        const m3u8Text = await res.text();
        if (!m3u8Text.includes('#EXTM3U') || !isStillActive()) return;

        // Step 2: Pre-warm the single 6s segment near current playback time into RAM cache
        const videoNow = document.querySelector('.player-video__video, video');
        const curSec = Number.isFinite(videoNow?.currentTime) ? videoNow.currentTime : 0;
        const segUrl = findNearestTorrentSegment(m3u8Text, torrent1080.url, curSec + 3);
        if (segUrl) {
          await fetch(segUrl, { signal, cache: 'no-store' }).catch(() => {});
        }
        if (!isStillActive()) return;

        // Step 3: Smoothly switch native Lampa player to 1080p torrent at the exact current second
        const video = document.querySelector('.player-video__video, video');
        if (!video) return;
        const resumeTime = Number.isFinite(video.currentTime) ? video.currentTime : 0;
        const duration = Number.isFinite(video.duration) ? video.duration : (item.duration || 0);
        const wasPaused = Boolean(video.paused);
        const playbackRate = video.playbackRate || 1;

        const upgradedEl = buildElement(item, candidates, torrent1080.url);
        if (resumeTime > 1 && duration > 0) {
          upgradedEl.timeline = {
            ...(upgradedEl.timeline || {}),
            time: resumeTime,
            duration,
            percent: Math.min(99, Math.round((resumeTime / duration) * 100))
          };
        }
        playlist[idx] = upgradedEl;
        Lampa.Player.play(upgradedEl);
        Lampa.Player.playlist(playlist);
        restoreVideoPosition(resumeTime, wasPaused, playbackRate);
        Lampa.Noty.show('Перешли на 1080p');
      } catch {
        // Aborted or torrent timed out — silently keep playing in 720p
      } finally {
        if (activeUpgradeAbort === controller) activeUpgradeAbort = null;
      }
    })();
  }

  function fetchCandidates(item, active, movie, method) {
    const key = mediaKey(item);
    let promise = prefetchByKey.get(key);
    if (!promise) {
      promise = (async () => {
        if (!item.imdb && movie) {
          const imdb = await resolveImdbId(movie, method);
          if (imdb) item.imdb = imdb;
        }
        const controller = new AbortController();
        const candidates = await findStreams(item, active, controller.signal);
        warmBestStream(candidates);
        return { key, candidates };
      })().catch(() => ({ key, candidates: [] }));
      prefetchByKey.set(key, promise);
    }
    return promise;
  }

  function orderCandidates(candidates, preferredUrl) {
    if (!preferredUrl) return candidates;
    const exact = candidates.filter(c => c.url === preferredUrl);
    const rest = candidates.filter(c => c.url !== preferredUrl);
    return exact.length ? [...exact, ...rest] : candidates;
  }

  function buildElement(item, candidates, preferredSource = null) {
    const ordered = orderCandidates(candidates, preferredSource);
    const best = ordered[0];
    return {
      title: itemTitle(item),
      url: best.url,
      quality: buildQualityMap(ordered),
      timeline: Lampa.Timeline?.view ? Lampa.Timeline.view(mediaKey(item)) : undefined
    };
  }

  function attachNextEpisodePrewarm(allItems, currentIdx, active, movie, method, playlist) {
    if (activeCleanup) {
      try { activeCleanup(); } catch {}
      activeCleanup = null;
    }
    const nextItem = allItems[currentIdx + 1];
    if (!nextItem || nextItem.kind !== 'tv') return;

    let prewarmed = false;
    const check = () => {
      if (prewarmed) return;
      const video = document.querySelector('.player-video__video, video');
      if (!video || !Number.isFinite(video.duration) || video.duration < 60) return;
      const remaining = video.duration - video.currentTime;
      if (remaining <= 95 || (video.currentTime / video.duration) >= 0.85) {
        prewarmed = true;
        fetchCandidates(nextItem, active, movie, method).then(pref => {
          if (pref.candidates?.length && playlist[currentIdx + 1]) {
            playlist[currentIdx + 1]._prewarmed = buildElement(nextItem, pref.candidates);
          }
        });
      }
    };
    const timer = setInterval(check, 5000);
    activeCleanup = () => clearInterval(timer);
  }

  function playEpisodeOrMovie(
    allItems,
    idx,
    candidates,
    active,
    movie,
    method,
    preferredSource = null,
    onEpisodeChange = null
  ) {
    const item = allItems[idx];
    if (!candidates?.length) {
      Lampa.Noty.show('Подходящих источников не найдено');
      return;
    }

    cancelActiveUpgrade();
    const sessionId = ++playSessionSeq;
    window.__swActiveSeriesTitle = item.kind === 'tv' ? (item.title || '') : '';
    saveLastEpisode(item);
    if (typeof onEpisodeChange === 'function') onEpisodeChange(idx);

    // Quick-start in 720p (or best online) -> silent upgrade to 1080p torrent when no online 1080p exists.
    let initialPreferred = preferredSource;
    let pendingTorrentUpgrade = null;
    if (!preferredSource) {
      const best = candidates[0];
      if (best && isTorrentUrl(best.url) && qualityTier(best.width, best.height) === 1080) {
        const quickFallback = candidates.find(c => c?.url && !isTorrentUrl(c.url));
        const hasDefect = Boolean(best.voice && best.voice.includes('⚠️'));
        if (quickFallback) {
          initialPreferred = quickFallback.url;
          if (!hasDefect) {
            pendingTorrentUpgrade = { torrent1080: best, quickFallback };
          }
        }
      }
    }

    const currentEl = buildElement(item, candidates, initialPreferred);
    const playlist = allItems.map((entry, i) => {
      if (i === idx) return currentEl;
      return {
        title: itemTitle(entry),
        timeline: Lampa.Timeline?.view ? Lampa.Timeline.view(mediaKey(entry)) : undefined,
        url: function(call) {
          cancelActiveUpgrade();
          playSessionSeq += 1;
          saveLastEpisode(entry);
          if (typeof onEpisodeChange === 'function') onEpisodeChange(i);
          if (this._prewarmed) {
            this.url = this._prewarmed.url;
            this.quality = this._prewarmed.quality;
            attachNextEpisodePrewarm(allItems, i, active, movie, method, playlist);
            if (typeof call === 'function') call();
            return;
          }
          Lampa.Noty.show(`Загружаем ${epCode(entry)}…`);
          fetchCandidates(entry, active, movie, method).then(pref => {
            if (!pref.candidates?.length) {
              Lampa.Noty.show(`Источники для ${epCode(entry)} не найдены`);
              return;
            }
            const ready = buildElement(entry, pref.candidates, preferredSource);
            this.url = ready.url;
            this.quality = ready.quality;
            attachNextEpisodePrewarm(allItems, i, active, movie, method, playlist);
            if (typeof call === 'function') call();
          });
        }
      };
    });

    Lampa.Player.play(currentEl);
    Lampa.Player.playlist(playlist);
    attachNextEpisodePrewarm(allItems, idx, active, movie, method, playlist);

    if (pendingTorrentUpgrade) {
      const qTier = tierLabel(qualityTier(
        pendingTorrentUpgrade.quickFallback.width,
        pendingTorrentUpgrade.quickFallback.height
      ));
      Lampa.Noty.show(`Старт в ${qTier} · подгружаем 1080p…`);
      scheduleTorrentUpgrade({
        sessionId,
        item,
        idx,
        candidates,
        torrent1080: pendingTorrentUpgrade.torrent1080,
        playlist
      });
    }
  }

  Lampa.Listener.follow('full', async event => {
    if (event.type !== 'complite' || !event.data?.movie) return;
    const active = await sourcesPromise;
    const items = cardItems(event.data.movie, event.object?.method);
    if (!active.length || !items.length || !event.body?.find) return;

    const container = event.body.find('.full-start-new__buttons, .full-start__buttons').first();
    if (!container.length || container.find('.view--smart-watch-play').length) return;
    container.addClass('smart-watch-card-buttons');

    let selectedIdx = 0;
    if (items.length > 1) {
      const saved = loadLastEpisode(items[0].id);
      if (saved) {
        const found = items.findIndex(e => e.season === saved.season && e.episode === saved.episode);
        if (found >= 0) selectedIdx = found;
      }
    }
    const epNamesPromise = items.length > 1 ? fetchEpisodeNames(event.data.movie, items) : Promise.resolve();

    // Resolve IMDb once for all episodes, then prefetch & warm the selected episode/movie.
    const ensureImdb = async () => {
      if (!items[0].imdb) {
        const imdb = await resolveImdbId(event.data.movie, event.object?.method);
        if (imdb) items.forEach(entry => { entry.imdb = imdb; });
      }
    };

    const loadIdx = async (idx) => {
      await ensureImdb();
      return fetchCandidates(items[idx], active, event.data.movie, event.object?.method);
    };

    let prefetchPromise = loadIdx(selectedIdx);

    const playBtn = $(`<div class="full-start__button selector view--smart-watch view--smart-watch-play" role="button">${ICONS.play}<span>Смотреть</span></div>`);
    const episodesBtn = items.length > 1
      ? $(`<div class="full-start__button selector view--smart-watch-episodes" role="button">${ICONS.episodes}<span>${epCode(items[selectedIdx])}</span></div>`)
      : null;
    const sourcesBtn = $(`<div class="full-start__button selector view--smart-watch-sources" role="button">${ICONS.sources}<span>Источники</span></div>`);
    const trailerBtn = $(`<div class="full-start__button selector view--smart-watch-trailer" role="button">${ICONS.trailer}<span>Трейлер</span></div>`);

    const onEpisodeChange = (newIdx) => {
      if (newIdx < 0 || newIdx >= items.length) return;
      selectedIdx = newIdx;
      if (episodesBtn) episodesBtn.find('span').text(epCode(items[selectedIdx]));
      prefetchPromise = loadIdx(selectedIdx);
      prefetchPromise.then(updateSourcesBadge);
    };

    const updateSourcesBadge = (pref) => {
      const count = uniqueSourceCount(pref.candidates);
      if (count) {
        sourcesBtn.find('span').text(`Источники (${count})`);
      }
      if (episodesBtn) {
        episodesBtn.find('span').text(epCode(items[selectedIdx]));
      }
    };

    prefetchPromise.then(updateSourcesBadge);

    const openEpisodePicker = async () => {
      await epNamesPromise;
      const seasons = [...new Set(items.map(i => i.season))];
      const showEpisodesForSeason = (seasonNum) => {
        const epItems = items
          .map((entry, idx) => ({ entry, idx }))
          .filter(x => x.entry.season === seasonNum);
        Lampa.Select.show({
          title: `Сезон ${seasonNum} · Выбери серию`,
          items: epItems.map(({ entry, idx }) => ({
            title: epLabel(entry),
            selected: idx === selectedIdx,
            epIdx: idx
          })),
          async onSelect(opt) {
            selectedIdx = opt.epIdx;
            saveLastEpisode(items[selectedIdx]);
            if (episodesBtn) episodesBtn.find('span').text(epCode(items[selectedIdx]));
            Lampa.Controller.toggle('full_start');
            Lampa.Noty.show(`Открываем ${epCode(items[selectedIdx])}…`);
            prefetchPromise = loadIdx(selectedIdx);
            const pref = await prefetchPromise;
            updateSourcesBadge(pref);
            playEpisodeOrMovie(
              items,
              selectedIdx,
              pref.candidates,
              active,
              event.data.movie,
              event.object?.method,
              null,
              onEpisodeChange
            );
          },
          onBack() {
            if (seasons.length > 1) openEpisodePicker();
            else Lampa.Controller.toggle('full_start');
          }
        });
      };

      if (seasons.length === 1) {
        showEpisodesForSeason(seasons[0]);
        return;
      }
      Lampa.Select.show({
        title: 'Выбери сезон',
        items: seasons.map(s => {
          const count = items.filter(i => i.season === s).length;
          return {
            title: `Сезон ${s}`,
            subtitle: `Серий: ${count}`,
            selected: items[selectedIdx]?.season === s,
            seasonNum: s
          };
        }),
        onSelect(opt) {
          showEpisodesForSeason(opt.seasonNum);
        },
        onBack() {
          Lampa.Controller.toggle('full_start');
        }
      });
    };

    playBtn.on('hover:enter', async () => {
      const [pref] = await Promise.all([
        prefetchPromise,
        Promise.race([epNamesPromise, new Promise(r => setTimeout(r, 300))])
      ]);
      playEpisodeOrMovie(
        items,
        selectedIdx,
        pref.candidates,
        active,
        event.data.movie,
        event.object?.method,
        null,
        onEpisodeChange
      );
    });

    if (episodesBtn) {
      episodesBtn.on('hover:enter', () => openEpisodePicker());
    }

    sourcesBtn.on('hover:enter', async () => {
      const pref = await prefetchPromise;
      const list = listSourceOptions(pref.candidates);
      if (!list.length) {
        Lampa.Noty.show('Источники для этой карточки не найдены');
        return;
      }
      Lampa.Select.show({
        title: items.length > 1 ? `Источники и качество · ${epCode(items[selectedIdx])}` : 'Источники и качество',
        items: list.map(entry => ({
          title: `${entry.name} · ${tierLabel(entry.tier)}`,
          subtitle: entry.voice,
          streamUrl: entry.url
        })),
        onSelect(option) {
          Lampa.Controller.toggle('full_start');
          playEpisodeOrMovie(
            items,
            selectedIdx,
            pref.candidates,
            active,
            event.data.movie,
            event.object?.method,
            option.streamUrl,
            onEpisodeChange
          );
        },
        onBack() {
          Lampa.Controller.toggle('full_start');
        }
      });
    });

    trailerBtn.on('hover:enter', async () => {
      Lampa.Noty.show('Ищем трейлер…');
      const ytKey = await resolveTmdbTrailerKey(event.data.movie, event.object?.method);
      const trailerItem = {
        id: `trailer:${items[0].id}`,
        kind: 'movie',
        title: items[0].title,
        originalTitle: items[0].originalTitle,
        year: items[0].year,
        ytKey
      };
      try {
        const controller = new AbortController();
        const streams = await findStreams(trailerItem, [trailerSource], controller.signal);
        if (!streams.length) {
          Lampa.Noty.show('Трейлер не найден');
          return;
        }
        Lampa.Player.play({
          title: `${items[0].title} · Трейлер`,
          url: streams[0].url
        });
      } catch {
        Lampa.Noty.show('Не удалось загрузить трейлер');
      }
    });

    container.prepend(trailerBtn);
    container.prepend(sourcesBtn);
    if (episodesBtn) container.prepend(episodesBtn);
    container.prepend(playBtn);

    const keepSelector = el =>
      el.classList.contains('view--smart-watch-play') ||
      el.classList.contains('view--smart-watch-episodes') ||
      el.classList.contains('view--smart-watch-sources') ||
      el.classList.contains('view--smart-watch-trailer') ||
      el.classList.contains('button--book');

    const syncButtonsFocus = (focusPlay = false) => {
      container[0].querySelectorAll('.full-start__button').forEach(el => {
        if (!keepSelector(el)) {
          el.classList.remove('selector');
          el.style.display = 'none';
        } else {
          el.classList.add('selector');
        }
      });
      if (focusPlay && window.Lampa?.Controller) {
        try {
          Lampa.Controller.toggle('full_start');
          Lampa.Controller.collectionFocus(playBtn[0], event.body);
        } catch {}
      }
    };

    syncButtonsFocus(true);
    const btnObserver = new MutationObserver(() => syncButtonsFocus(false));
    btnObserver.observe(container[0], { childList: true });
    setTimeout(() => {
      syncButtonsFocus(true);
      btnObserver.disconnect();
    }, 350);
  });
}

const css = document.createElement('link');
css.rel = 'stylesheet';
css.href = new URL('player.css', import.meta.url);
document.head.append(css);

if (window.appready) install();
else {
  const bind = setInterval(() => {
    if (!window.Lampa) return;
    clearInterval(bind);
    if (window.appready) install();
    else Lampa.Listener.follow('app', event => { if (event.type === 'ready') install(); });
  }, 50);
}
