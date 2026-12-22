"""Real streaming provider adapters (Collaps DASH/HLS, Filmix MP4) for Smart-Watch Mac lab."""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

_NO_WIN = getattr(subprocess, "CREATE_NO_WINDOW", 0)

USER_AGENT_WEB = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)
USER_AGENT_FILMIX = "okhttp/3.10.0"

COLLAPS_EMBEDS = (
    "https://api.kinogram.best/embed/",
    "https://api.ortified.ws/embed/",
)
FILMIX_API = "http://filmixapp.cyou/api/v2/"
_FILMIX_PRO_TOKEN = os.environ.get("FILMIX_TOKEN", "").strip()
FILMIX_MAX_QUALITY = 1080 if _FILMIX_PRO_TOKEN else 480
FILMIX_TOKEN = (
    "user_dev_id=1122334455667788&user_dev_name=Xiaomi"
    f"&user_dev_token={_FILMIX_PRO_TOKEN or 'aaaabbbbccccddddeeeeffffaaaabbbb'}"
    "&user_dev_vendor=Xiaomi&user_dev_os=14&user_dev_apk=2.2.0&app_lang=ru-rRU"
)

_CACHE_TTL = 120.0
_cache: dict[str, tuple[float, Any]] = {}
_cache_lock = threading.Lock()


def _cache_get(key: str) -> tuple[bool, Any]:
    now = time.monotonic()
    with _cache_lock:
        entry = _cache.get(key)
        if entry and now - entry[0] < _CACHE_TTL:
            return True, entry[1]
    return False, None


def _cache_set(key: str, value: Any) -> Any:
    if value is not None:
        with _cache_lock:
            _cache[key] = (time.monotonic(), value)
    return value


def _http_get(url: str, headers: dict[str, str], timeout: float = 4.2) -> str:
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read().decode("utf-8", "replace")


def _norm_title(value: str) -> str:
    text = (value or "").lower().replace("ё", "е")
    text = re.sub(r"[^\w\s]+", " ", text, flags=re.UNICODE)
    return re.sub(r"\s+", " ", text).strip()


def _has_cyrillic(value: str) -> bool:
    return bool(re.search(r"[а-яё]", (value or "").lower()))


def _is_non_russian_voice(name: str, allow_original: bool = False) -> bool:
    low = (name or "").strip().lower()
    if not low or low == "delete":
        return True
    if any(tok in low for tok in ("укр", "ukr", "dniprofilm", "ledoyen", "субтитр", "sub")):
        return True
    if any(tok in low for tok in ("eng.original", "english", "eng ", "(eng)", "[eng]")):
        return True
    if re.search(r"\b(en|uk|ua|fr|de|es|ja|ko)\b", low) and not _has_cyrillic(low):
        return True
    if not allow_original and low in ("original", "оригинал", "оригинальная"):
        return True
    return False


def _voice_rank(name: str) -> int:
    low = (name or "").lower()
    if any(k in low for k in ("дубляж", "невафильм", "пифагор", "мосфильм", "bravo records", "red head sound", "rhs")):
        return 0
    if any(k in low for k in ("lostfilm", "hdrezka", "tvshows", "newstudio", "alexfilm", "кубик", "jaskier")):
        return 1
    if any(k in low for k in ("многоголос", "mvo", "dub", "профессиональн")):
        return 2
    if _has_cyrillic(low):
        return 3
    return 4


def _pick_russian_audio_index(
    names: list[str], order: list[int] | None, allow_original: bool = False
) -> tuple[int, str] | None:
    if not names:
        return None
    order_rank = {idx: pos for pos, idx in enumerate(order or [])}
    candidates: list[tuple[int, int, int, str]] = []
    for idx, raw_name in enumerate(names):
        name = (raw_name or "").strip()
        if _is_non_russian_voice(name, allow_original=allow_original):
            continue
        candidates.append((_voice_rank(name), order_rank.get(idx, 1000 + idx), idx, name))
    if not candidates:
        return None
    candidates.sort()
    _, _, best_idx, best_name = candidates[0]
    return best_idx, best_name


def _extract_balanced_json(text: str, start_idx: int) -> Any:
    """Extract a JSON array or object starting at start_idx using json.JSONDecoder."""
    decoder = json.JSONDecoder()
    obj, _ = decoder.raw_decode(text, start_idx)
    return obj


def _parse_collaps_html(html: str) -> dict[str, Any] | None:
    m = re.search(r"makePlayer\(\s*(\{.*?\})\s*\);", html, re.S)
    if not m:
        return None
    block = m.group(1)
    if re.search(r"\bblocked\s*:\s*true\b", block):
        return None

    cid_match = re.search(r"\bid\s*:\s*(\d+)", block)
    cid = cid_match.group(1) if cid_match else "0"

    # TV series: playlist.seasons is valid JSON.
    seasons_match = re.search(r"\bseasons\s*:\s*\[", block)
    if seasons_match:
        try:
            seasons = _extract_balanced_json(block, seasons_match.end() - 1)
            return {"kind": "tv", "id": cid, "seasons": seasons}
        except Exception:
            return None

    # Movie: extract source block fields.
    src_match = re.search(r"\bsource\s*:\s*\{", block)
    if not src_match:
        return None
    src_tail = block[src_match.start() :]

    def grab_str(field: str) -> str:
        fm = re.search(rf'\b{field}\s*:\s*"([^"]+)"', src_tail)
        return fm.group(1) if fm else ""

    audio_obj: dict[str, Any] = {}
    audio_match = re.search(r"\baudio\s*:\s*\{", src_tail)
    if audio_match:
        try:
            audio_obj = _extract_balanced_json(src_tail, audio_match.end() - 1)
        except Exception:
            audio_obj = {}

    return {
        "kind": "movie",
        "id": cid,
        "source": {
            "dash": grab_str("dash"),
            "dasha": grab_str("dasha"),
            "hls": grab_str("hls"),
            "audio": audio_obj,
        },
    }


def _fetch_collaps_payload(imdb: str, kp: str, user_agent: str = USER_AGENT_WEB) -> dict[str, Any] | None:
    paths: list[str] = []
    if imdb:
        paths.append(f"imdb/{urllib.parse.quote(imdb)}")
    if kp and kp.isdigit():
        paths.append(f"kp/{kp}")
    if not paths:
        return None

    ua = user_agent or USER_AGENT_WEB
    cache_key = f"collaps:{imdb}:{kp}:{ua}"
    hit, cached = _cache_get(cache_key)
    if hit:
        return cached

    for path in paths:
        for base in COLLAPS_EMBEDS:
            url = base + path
            try:
                html = _http_get(
                    url,
                    headers={"User-Agent": ua, "Referer": base.split("/embed/")[0] + "/"},
                    timeout=3.8,
                )
                parsed = _parse_collaps_html(html)
                if parsed:
                    return _cache_set(cache_key, parsed)
            except Exception:
                continue
    return _cache_set(cache_key, None)


def _collaps_url(url: str) -> str:
    if not url:
        return ""
    return url if url.endswith("&vp") else url + "&vp"


def find_collaps(params: dict[str, str]) -> list[dict[str, Any]]:
    media_key = params.get("mediaKey", "")
    kind = params.get("kind", "")
    imdb = (params.get("imdb") or "").strip()
    kp = (params.get("kp") or "").strip()
    title = params.get("title", "")
    orig_title = params.get("originalTitle", "")
    allow_original = _has_cyrillic(orig_title or title) and (
        not orig_title or _norm_title(orig_title) == _norm_title(title)
    )

    if not media_key or kind not in ("movie", "tv") or (not imdb and not kp):
        return []

    payload = _fetch_collaps_payload(imdb, kp, params.get("_ua") or USER_AGENT_WEB)
    if not payload or payload.get("kind") != kind:
        return []

    cid = payload["id"]
    if kind == "movie":
        entry = payload["source"]
        edition_prefix = f"collaps:{cid}"
    else:
        try:
            want_season = int(params.get("season", ""))
            want_episode = int(params.get("episode", ""))
        except ValueError:
            return []
        entry = None
        for season_obj in payload.get("seasons") or []:
            if int(season_obj.get("season", -1)) != want_season:
                continue
            for ep_obj in season_obj.get("episodes") or []:
                try:
                    ep_num = int(str(ep_obj.get("episode", "")).strip())
                except ValueError:
                    continue
                if ep_num == want_episode:
                    entry = ep_obj
                    break
            if entry:
                break
        if not entry:
            return []
        edition_prefix = f"collaps:{cid}:s{want_season}e{want_episode}"

    audio = entry.get("audio") or {}
    names = audio.get("names") or []
    order = audio.get("order") or []
    picked = _pick_russian_audio_index(names, order, allow_original=allow_original)
    if not picked:
        return []
    audio_idx, voice_name = picked

    streams: list[dict[str, Any]] = []
    # Collaps DASH AdaptationSet ids can be shuffled; lang encodes the audio index (ru0..ru9, r10..).
    dash_lang_id = f"ru{audio_idx}" if audio_idx < 10 else f"r{audio_idx}"
    # Prefer dasha (compact MPD, same as online_plus.js), else dash; expose 1080p / 720p / 480p choices + HLS 720p reserve.
    dash_raw = entry.get("dasha") or entry.get("dash") or ""
    dash_tag = "dasha" if entry.get("dasha") else "dash"
    if dash_raw:
        base_dash = _collaps_url(dash_raw)
        for q, w, h in ((1080, 1920, 1080), (720, 1280, 720), (480, 854, 480)):
            streams.append({
                "mediaKey": media_key,
                "url": (
                    "/api/dash-1080/manifest.mpd?url="
                    + urllib.parse.quote(base_dash, safe="")
                    + "&ru="
                    + urllib.parse.quote(dash_lang_id, safe="")
                    + f"&q={q}"
                ),
                "format": "dash",
                "width": w,
                "height": h,
                "language": "ru",
                "voice": voice_name,
                "edition": f"{edition_prefix}:{dash_tag}:{q}",
                "audioTrackId": dash_lang_id,
            })
    hls_raw = entry.get("hls") or ""
    if hls_raw:
        streams.append({
            "mediaKey": media_key,
            "url": _collaps_url(hls_raw),
            "format": "hls",
            "width": 1280,
            "height": 720,
            "language": "ru",
            "voice": voice_name,
            "edition": f"{edition_prefix}:hls",
        })
    return streams


def _filmix_get_json(path: str, timeout: float = 3.8) -> Any:
    sep = "&" if "?" in path else "?"
    url = f"{FILMIX_API}{path}{sep}{FILMIX_TOKEN}"
    body = _http_get(url, headers={"User-Agent": USER_AGENT_FILMIX}, timeout=timeout)
    return json.loads(body)


def _filmix_matches_item(post: dict[str, Any], kind: str, title: str, orig_title: str, year: int | None) -> bool:
    section = post.get("section")
    is_tv = section == 7 or bool(post.get("serial_stats"))
    if kind == "movie" and is_tv:
        return False
    if kind == "tv" and not is_tv:
        return False

    post_year = post.get("year")
    if year:
        if not post_year:
            return False
        try:
            if abs(int(post_year) - year) > 1:
                return False
        except (TypeError, ValueError):
            return False

    want_titles = {t for t in (_norm_title(title), _norm_title(orig_title)) if t}
    post_titles = {
        t
        for t in (_norm_title(post.get("title", "")), _norm_title(post.get("original_title", "")))
        if t
    }
    return bool(want_titles & post_titles)


def _fetch_filmix_post(kind: str, title: str, orig_title: str, year: int | None) -> dict[str, Any] | None:
    cache_key = f"filmix:{kind}:{_norm_title(orig_title or title)}:{year or 0}"
    hit, cached = _cache_get(cache_key)
    if hit:
        return cached

    queries = []
    for q in (orig_title, title):
        q = (q or "").strip()
        if q and q not in queries:
            queries.append(q)

    matched_id: int | None = None
    for q in queries:
        try:
            results = _filmix_get_json(f"search?story={urllib.parse.quote(q)}")
        except Exception:
            continue
        if not isinstance(results, list):
            continue
        for post in results:
            if _filmix_matches_item(post, kind, title, orig_title, year):
                matched_id = int(post["id"])
                break
        if matched_id is not None:
            break

    if matched_id is None:
        return _cache_set(cache_key, None)

    try:
        full_post = _filmix_get_json(f"post/{matched_id}")
        if isinstance(full_post, dict):
            return _cache_set(cache_key, full_post)
    except Exception:
        pass
    return _cache_set(cache_key, None)


def _expand_filmix_movie_urls(template: str) -> list[tuple[int, str]]:
    m = re.search(r"\[([0-9,]+)\]", template)
    if not m:
        return [(720, template)]
    qualities = sorted(
        {int(q) for q in m.group(1).split(",") if q.strip().isdigit()},
        reverse=True,
    )
    allowed = [q for q in (1080, 720, 480) if q <= FILMIX_MAX_QUALITY]
    out: list[tuple[int, str]] = []
    for q in qualities:
        if q in allowed:
            out.append((q, template[: m.start()] + str(q) + template[m.end() :]))
    return out[:2]


def _dims_for_height(h: int) -> tuple[int, int]:
    if h >= 1080:
        return 1920, 1080
    if h >= 720:
        return 1280, 720
    return 854, 480


def find_filmix(params: dict[str, str]) -> list[dict[str, Any]]:
    media_key = params.get("mediaKey", "")
    kind = params.get("kind", "")
    title = (params.get("title") or "").strip()
    orig_title = (params.get("originalTitle") or "").strip()
    year_str = (params.get("year") or "").strip()
    year = int(year_str) if year_str.isdigit() else None
    allow_original = _has_cyrillic(orig_title or title) and (
        not orig_title or _norm_title(orig_title) == _norm_title(title)
    )

    if not media_key or kind not in ("movie", "tv") or (not title and not orig_title):
        return []

    post = _fetch_filmix_post(kind, title, orig_title, year)
    if not post:
        return []

    pid = post.get("id", 0)
    links = post.get("player_links") or {}
    streams: list[dict[str, Any]] = []

    if kind == "movie":
        movie_links = links.get("movie") or []
        if not isinstance(movie_links, list) or not movie_links:
            return []
        ranked: list[tuple[int, int, str, str]] = []
        for idx, entry in enumerate(movie_links):
            voice = (entry.get("translation") or "").strip()
            link = (entry.get("link") or "").strip()
            if not link or _is_non_russian_voice(voice, allow_original=allow_original):
                continue
            ranked.append((_voice_rank(voice), idx, voice, link))
        ranked.sort()
        for _, idx, voice, link in ranked[:2]:
            for q, url in _expand_filmix_movie_urls(link):
                w, h = _dims_for_height(q)
                streams.append(
                    {
                        "mediaKey": media_key,
                        "url": url,
                        "format": "file",
                        "width": w,
                        "height": h,
                        "language": "ru",
                        "voice": voice,
                        "edition": f"filmix:{pid}:{idx}:{q}",
                    }
                )
        return streams

    # TV series
    season_str = (params.get("season") or "").strip()
    episode_str = (params.get("episode") or "").strip()
    if not season_str.isdigit() or not episode_str.isdigit():
        return []

    playlist = links.get("playlist")
    if not isinstance(playlist, dict):
        return []
    season_map = playlist.get(season_str)
    if not isinstance(season_map, dict):
        return []

    ranked_tv: list[tuple[int, int, str, dict[str, Any]]] = []
    for idx, (voice, episodes) in enumerate(season_map.items()):
        if not isinstance(episodes, dict) or _is_non_russian_voice(voice, allow_original=allow_original):
            continue
        ep_entry = episodes.get(episode_str)
        if isinstance(ep_entry, dict) and ep_entry.get("link"):
            ranked_tv.append((_voice_rank(voice), idx, voice, ep_entry))
    ranked_tv.sort()

    allowed_tv = [q for q in (1080, 720, 480) if q <= FILMIX_MAX_QUALITY]
    for _, idx, voice, ep_entry in ranked_tv[:2]:
        template = ep_entry["link"]
        qualities = ep_entry.get("qualities") or []
        chosen_qs = [q for q in allowed_tv if q in qualities][:2]
        if not chosen_qs:
            continue
        for q in chosen_qs:
            url = template.replace("%s", str(q)) if "%s" in template else template
            w, h = _dims_for_height(q)
            streams.append(
                {
                    "mediaKey": media_key,
                    "url": url,
                    "format": "file",
                    "width": w,
                    "height": h,
                    "language": "ru",
                    "voice": voice,
                    "edition": f"filmix:{pid}:s{season_str}e{episode_str}:{idx}:{q}",
                }
            )
    return streams


ANILIBRIA_API = "https://api.anilibria.app/api/v1/"


def _fetch_anilibria_release(title: str, orig_title: str, year: int | None, season: int) -> dict[str, Any] | None:
    cache_key = f"anilibria:{_norm_title(orig_title or title)}:{year or 0}:{season}"
    hit, cached = _cache_get(cache_key)
    if hit:
        return cached

    want_titles = {t for t in (_norm_title(title), _norm_title(orig_title)) if t}
    queries = []
    for q in (orig_title, title):
        q = (q or "").strip()
        if q and q not in queries:
            queries.append(q)

    best_id: int | None = None
    for q in queries:
        try:
            raw = _http_get(
                f"{ANILIBRIA_API}app/search/releases?query={urllib.parse.quote(q)}",
                headers={"User-Agent": USER_AGENT_WEB, "Accept": "application/json"},
                timeout=3.8,
            )
            results = json.loads(raw)
        except Exception:
            continue
        if not isinstance(results, list):
            continue

        scored: list[tuple[int, int, int]] = []
        for item in results:
            name = item.get("name") or {}
            cand_titles = {
                _norm_title(name.get("main", "")),
                _norm_title(name.get("english", "")),
                _norm_title(name.get("alternative", "")),
            }
            cand_titles.discard("")
            exact = bool(want_titles & cand_titles)
            prefix = any(
                wt and any(ct.startswith(wt) for ct in cand_titles)
                for wt in want_titles
            )
            if not exact and not prefix:
                continue
            item_year = item.get("year")
            if season == 1 and year and item_year and abs(int(item_year) - year) > 1:
                continue
            # Prefer exact match for season 1, or explicit season number in title for season > 1.
            all_text = " ".join(cand_titles)
            season_hit = (season == 1 and exact) or (
                season > 1 and (f" {season}" in all_text or f"season {season}" in all_text or f"сезон {season}" in all_text)
            )
            score = (0 if season_hit else 1, 0 if exact else 1, abs(int(item_year or 0) - (year or 0)))
            scored.append((score[0], score[1], int(item["id"])))

        if scored:
            scored.sort()
            best_id = scored[0][2]
            break

    if best_id is None:
        return None

    try:
        raw = _http_get(
            f"{ANILIBRIA_API}anime/releases/{best_id}",
            headers={"User-Agent": USER_AGENT_WEB, "Accept": "application/json"},
            timeout=3.8,
        )
        rel = json.loads(raw)
        if isinstance(rel, dict):
            return _cache_set(cache_key, rel)
    except Exception:
        pass
    return None


def find_anilibria(params: dict[str, str]) -> list[dict[str, Any]]:
    media_key = params.get("mediaKey", "")
    kind = params.get("kind", "")
    title = (params.get("title") or "").strip()
    orig_title = (params.get("originalTitle") or "").strip()
    year_str = (params.get("year") or "").strip()
    year = int(year_str) if year_str.isdigit() else None

    if not media_key or kind not in ("movie", "tv") or (not title and not orig_title):
        return []

    season = int(params["season"]) if kind == "tv" and (params.get("season") or "").isdigit() else 1
    episode = int(params["episode"]) if kind == "tv" and (params.get("episode") or "").isdigit() else 1

    rel = _fetch_anilibria_release(title, orig_title, year, season)
    if not rel:
        return []

    episodes = rel.get("episodes") or []
    target_ep = None
    for ep in episodes:
        ordinal = ep.get("ordinal")
        sort_order = ep.get("sort_order")
        if ordinal == episode or sort_order == episode:
            target_ep = ep
            break
    if not target_ep:
        return []

    rid = rel.get("id", 0)
    streams: list[dict[str, Any]] = []
    for field, w, h, tag in (
        ("hls_1080", 1920, 1080, "1080"),
        ("hls_720", 1280, 720, "720"),
    ):
        url = (target_ep.get(field) or "").strip()
        if not url:
            continue
        streams.append(
            {
                "mediaKey": media_key,
                "url": url,
                "format": "hls",
                "width": w,
                "height": h,
                "language": "ru",
                "voice": "AniLibria",
                "edition": f"anilibria:{rid}:s{season}e{episode}:{tag}",
            }
        )
    return streams


RUTUBE_SEARCH_API = "https://rutube.ru/api/search/video/?query="
RUTUBE_OPTIONS_API = "https://rutube.ru/api/play/options/{vid}/?format=json"
RUTUBE_OFFICIAL_STUDIOS = (
    "мосфильм",
    "ленфильм",
    "горького",
    "одесская киностудия",
    "союзмультфильм",
    "ств",
    "ctb",
    "централ партнершип",
    "беларусьфильм",
    "свердловская киностудия",
)
RUTUBE_REJECT_WORDS = (
    "разбор",
    "обзор",
    "трейлер",
    "тизер",
    "фрагмент",
    "отрывок",
    "реакция",
    "саундтрек",
    "клип",
    "интервью",
    "подкаст",
    "тифлокомментар",
)


def find_rutube(params: dict[str, str]) -> list[dict[str, Any]]:
    """Find official full-length 1080p movie releases on RUTUBE (e.g. Mosfilm)."""
    media_key = params.get("mediaKey", "")
    kind = params.get("kind", "")
    title = (params.get("title") or "").strip()
    orig_title = (params.get("originalTitle") or "").strip()
    year_str = (params.get("year") or "").strip()
    year = int(year_str) if year_str.isdigit() else None
    dur_str = (params.get("duration") or "").strip()
    expected_dur = int(float(dur_str)) if dur_str.replace(".", "", 1).isdigit() else 0

    # Strict: only full-length movies with known expected duration (>= 30 min) and Cyrillic title.
    if not media_key or kind != "movie" or not title or expected_dur < 1800 or not _has_cyrillic(title):
        return []

    cache_key = f"rutube:{_norm_title(title)}:{year or 0}:{expected_dur}"
    hit, cached = _cache_get(cache_key)
    if hit:
        return cached

    norm_want = _norm_title(title)
    query = f"{title} {year}" if year else title
    if _has_cyrillic(orig_title or title) and (not orig_title or _norm_title(orig_title) == norm_want):
        query = f"{query} фильм"

    try:
        raw = _http_get(
            RUTUBE_SEARCH_API + urllib.parse.quote(query),
            headers={"User-Agent": USER_AGENT_WEB, "Accept": "application/json"},
            timeout=3.8,
        )
        results = (json.loads(raw) or {}).get("results") or []
    except Exception:
        return []

    best: dict[str, Any] | None = None
    best_score = (99, 999999)
    for item in results:
        if item.get("is_paid") or item.get("is_locked"):
            continue
        dur = int(item.get("duration") or 0)
        if abs(dur - expected_dur) > max(60, expected_dur * 0.08):
            continue
        vid_title = item.get("title") or ""
        low_title = vid_title.lower()
        if any(bad in low_title for bad in RUTUBE_REJECT_WORDS):
            continue
        norm_vid = _norm_title(vid_title)
        if norm_want not in norm_vid:
            continue
        author = ((item.get("author") or {}).get("name") or "").strip()
        is_official = any(s in author.lower() for s in RUTUBE_OFFICIAL_STUDIOS)
        if not is_official:
            continue
        score = (0, abs(dur - expected_dur))
        if score < best_score:
            best_score = score
            best = item

    if not best or not best.get("id"):
        return []

    vid = best["id"]
    try:
        opt_raw = _http_get(
            RUTUBE_OPTIONS_API.format(vid=urllib.parse.quote(vid)),
            headers={"User-Agent": USER_AGENT_WEB, "Accept": "application/json"},
            timeout=3.8,
        )
        opt = json.loads(opt_raw) or {}
    except Exception:
        return []

    m3u8 = ((opt.get("video_balancer") or {}).get("m3u8") or "").strip()
    if not m3u8:
        return []

    # Parse max resolution advertised in guids=... (e.g. _1480x1080_ or _1920x1080_).
    dims = [(int(w), int(h)) for w, h in re.findall(r"_(\d{3,4})x(\d{3,4})_", m3u8)]
    if dims:
        w, h = max(dims, key=lambda pair: (pair[1], pair[0]))
    else:
        w, h = 1280, 720

    author = ((best.get("author") or {}).get("name") or "RUTUBE").strip()
    proxied = "/api/hls-proxy?url=" + urllib.parse.quote(m3u8, safe="")
    streams = [
        {
            "mediaKey": media_key,
            "url": proxied,
            "format": "hls",
            "width": w,
            "height": h,
            "duration": int(best.get("duration") or 0),
            "language": "ru",
            "voice": author[:80],
            "edition": f"rutube:{vid}",
        }
    ]
    return _cache_set(cache_key, streams)


JACRED_API = "https://jr.maxvol.pro/api/v1.0/torrents?search="


def _jacred_query(q: str) -> list[dict[str, Any]]:
    cache_key = f"jacred:{q.lower()}"
    hit, cached = _cache_get(cache_key)
    if hit:
        return cached
    url = JACRED_API + urllib.parse.quote(q)
    if os.name == "nt":
        try:
            out = _http_get(url, headers={"User-Agent": USER_AGENT_WEB, "Accept": "application/json"}, timeout=5.5)
            data = json.loads(out)
            if isinstance(data, list):
                return _cache_set(cache_key, data)
        except Exception:
            pass
    curl_bin = _find_bin("curl")
    attempts = ([],) if os.name == "nt" else (["--interface", "en0"], [])
    for extra in attempts:
        try:
            out = subprocess.check_output(
                [curl_bin, "-sS", "--max-time", "5", "-A", USER_AGENT_WEB, *extra, url],
                text=True,
                stderr=subprocess.DEVNULL,
                creationflags=_NO_WIN,
            )
            data = json.loads(out)
            if isinstance(data, list):
                return _cache_set(cache_key, data)
        except Exception:
            continue
    return []


def _season_matches_title(title: str, want_season: int) -> bool:
    low = title.lower()
    # Explicit season range like "1-2 сезон", "сезоны 1-3", "S01-S04", "S01E01"
    for m in re.finditer(r"(?:s0?(\d+)(?:\s*[-–]\s*s?0?(\d+))?|(\d+)\s*[-–]\s*(\d+)\s*сезон|сезон(?:ы)?\s*[:\s]*(\d+)(?:\s*[-–]\s*(\d+))?|(\d+)\s*сезон)", low):
        if m.group(1):
            a, b = int(m.group(1)), int(m.group(2) or m.group(1))
            if a <= want_season <= b:
                return True
        elif m.group(3):
            a, b = int(m.group(3)), int(m.group(4))
            if a <= want_season <= b:
                return True
        elif m.group(5):
            a, b = int(m.group(5)), int(m.group(6) or m.group(5))
            if a <= want_season <= b:
                return True
        elif m.group(7):
            if int(m.group(7)) == want_season:
                return True
    return False


def find_torrents(params: dict[str, str]) -> list[dict[str, Any]]:
    """Find verified 1080p Russian torrent releases via JacRed (RuTracker/Rutor/Kinozal/etc.)."""
    media_key = params.get("mediaKey", "")
    kind = params.get("kind", "")
    title = (params.get("title") or "").strip()
    orig_title = (params.get("originalTitle") or "").strip()
    year_str = (params.get("year") or "").strip()
    year = int(year_str) if year_str.isdigit() else None
    season = int(params["season"]) if kind == "tv" and (params.get("season") or "").isdigit() else 0
    episode = int(params["episode"]) if kind == "tv" and (params.get("episode") or "").isdigit() else 0

    if not media_key or kind not in ("movie", "tv") or (not title and not orig_title):
        return []

    want_ru = _norm_title(title)
    want_en = _norm_title(orig_title)
    queries: list[str] = []
    # For ambiguous short Russian titles (e.g. "Ведьма"), also query original title.
    for q in (title.replace("—", " "), orig_title):
        q = re.sub(r"\s+", " ", (q or "")).strip()
        if q and q not in queries:
            queries.append(q)

    all_rows: list[dict[str, Any]] = []
    seen_magnets: set[str] = set()
    for q in queries:
        for r in _jacred_query(q):
            mag = (r.get("magnet") or "").strip()
            if mag and mag not in seen_magnets:
                seen_magnets.add(mag)
                all_rows.append(r)
        if len(all_rows) >= 15:
            break

    by_tier: dict[int, list[tuple[tuple[int, int, int, int, int, int, int], dict[str, Any], list[str]]]] = {
        1080: [],
        1440: [],
        2160: [],
    }
    for r in all_rows:
        sid = int(r.get("sid") or 0)
        if sid < 1:
            continue
        t = r.get("title") or ""
        t_up = t.upper()
        q_num = int(r.get("quality") or 0)
        if q_num == 2160 or any(k in t_up for k in ("2160P", "4K", "UHD")):
            tier = 2160
        elif q_num == 1440 or "1440P" in t_up or re.search(r"\b2K\b", t_up):
            tier = 1440
        elif q_num == 1080 or "1080P" in t_up or "1080I" in t_up or "1O8OP" in t_up:
            tier = 1080
        else:
            continue
        # Skip raw Blu-ray discs / 3D that cannot stream cleanly.
        if any(bad in t_up for bad in ("BDMV", "ISO", "3D", "HALF-OU", "HALF-SBS")):
            continue
        nt = _norm_title(t)
        rel = int(r.get("relased") or 0)

        if kind == "movie":
            if year:
                if rel and abs(rel - year) > 1 and str(year) not in t:
                    continue
                if not rel and str(year) not in t:
                    continue
        else:
            if year and rel and rel < year - 1:
                continue
            if season and not _season_matches_title(t, season):
                continue

        # Strict title verification to avoid homonyms.
        title_ok = False
        if want_en and len(want_en) >= 4 and want_en in nt:
            title_ok = True
        elif want_ru and want_ru in nt and (not year or str(year) in t or (rel and abs(rel - year) <= 1)):
            title_ok = True
        if not title_ok:
            continue

        # Detect release defects instead of hiding them: sort clean/healthy releases first,
        # and label defective ones clearly in voice if they are the only option.
        defects: list[str] = []
        is_sound_ts = bool(re.search(r"ЗВУК\s*(?:С\s*)?TS\b|LINE\b", t_up))
        is_cam_video = bool(
            re.search(r"\b(CAMRIP|HDCAM|CAM|TELESYNC|TELECINE|SCREENER|WORKPRINT)\b", t_up)
            or (not is_sound_ts and re.search(r"\b(TS|TC|SCR)\b", t_up))
        )
        if is_cam_video:
            defects.append("экранка")
        elif is_sound_ts:
            defects.append("звук с TS")
        if sid < 3:
            defects.append("мало сидов")

        size_gb = (r.get("size") or 0) / 1e9
        is_h264 = not any(c in t_up for c in ("AV1", "HEVC", "X265", "H265", "H.265", "10BIT", "10-BIT"))
        is_remux = "REMUX" in t_up
        max_gb = (65.0 if tier >= 2160 else 28.0) if kind == "tv" else (35.0 if tier >= 2160 else 16.0)
        is_good_size = 0.4 <= size_gb <= max_gb
        tracker = (r.get("tracker") or "").lower()
        tracker_rank = 0 if tracker in ("rutracker", "kinozal", "rutor", "megapeer") else 1
        rank = (
            1 if is_cam_video else 0,
            1 if sid < 3 else 0,
            1 if is_sound_ts else 0,
            0 if is_h264 else 1,
            0 if not is_remux else 1,
            0 if is_good_size else 1,
            tracker_rank,
            -sid,
        )
        by_tier[tier].append((rank, r, defects))

    tier_dims = {
        # Advertise 1919x1079 (still qualityTier 1080!) so direct online 1920x1080 (Collaps/RUTUBE)
        # wins first with zero torrent overhead, while Torrents 1080p automatically beats any 720p!
        1080: (1919, 1079),
        1440: (2560, 1440),
        2160: (3840, 2160),
    }
    streams: list[dict[str, Any]] = []
    for tier in (1080, 2160, 1440):
        bucket = by_tier[tier]
        if not bucket:
            continue
        bucket.sort(key=lambda entry: entry[0])
        _, pick, defects = bucket[0]
        mag = pick["magnet"]
        ih_m = re.search(r"btih:([0-9a-fA-F]{32,40})", mag, re.I)
        ih = ih_m.group(1).lower() if ih_m else "torr"
        tracker = pick.get("tracker") or "JacRed"
        sid = int(pick.get("sid") or 0)
        size_gb = (pick.get("size") or 0) / 1e9
        qs = urllib.parse.urlencode(
            {
                "magnet": mag,
                "kind": kind,
                "season": season,
                "episode": episode,
                "duration": params.get("duration") or "",
            }
        )
        w, h = tier_dims[tier]
        size_txt = f", {size_gb:.1f} ГБ" if size_gb >= 0.1 else ""
        defect_txt = f" · ⚠️ {', '.join(defects)}" if defects else ""
        streams.append(
            {
                "mediaKey": media_key,
                "url": f"/api/torr-hls/master.m3u8?{qs}",
                "format": "hls",
                "width": w,
                "height": h,
                "language": "ru",
                "voice": f"{tracker} ({sid} сид.{size_txt}){defect_txt}",
                "edition": f"torr:{ih}:s{season}e{episode}:{tier}",
            }
        )
    return streams


def _find_filmix_trailer(media_key: str, kind: str, title: str, orig_title: str, year: int | None) -> list[dict[str, Any]]:
    post = _fetch_filmix_post(kind or "movie", title, orig_title, year)
    if not post:
        return []
    trailers = (post.get("player_links") or {}).get("trailer") or []
    if not isinstance(trailers, list):
        return []
    for entry in trailers:
        link = (entry.get("link") or "").strip()
        if not link:
            continue
        expanded = _expand_filmix_movie_urls(link)
        url = expanded[0][1] if expanded else link
        q = expanded[0][0] if expanded else 480
        w, h = _dims_for_height(q)
        return [
            {
                "mediaKey": media_key,
                "url": url,
                "format": "file",
                "width": w,
                "height": h,
                "language": "ru",
                "voice": "Трейлер (Filmix)",
                "edition": f"trailer:filmix:{post.get('id', 0)}",
            }
        ]
    return []


def _find_bin(name: str) -> str:
    exe = f"{name}.exe" if os.name == "nt" and not name.lower().endswith(".exe") else name
    local = Path(__file__).parent / "bin" / exe
    if local.is_file():
        return str(local)
    found = shutil.which(exe) or shutil.which(name)
    if found:
        return found
    for prefix in ("/opt/homebrew/bin", "/usr/local/bin", "/usr/bin"):
        cand = os.path.join(prefix, exe)
        if os.path.isfile(cand) and os.access(cand, os.X_OK):
            return cand
    return exe


def _find_youtube_trailer(
    media_key: str,
    title: str,
    orig_title: str,
    year: int | None,
    yt_key: str = "",
) -> list[dict[str, Any]]:
    yt_dlp = _find_bin("yt-dlp")
    targets: list[str] = []
    clean_key = (yt_key or "").strip()
    if re.fullmatch(r"[A-Za-z0-9_-]{11}", clean_key):
        targets.append(f"https://www.youtube.com/watch?v={clean_key}")
    query = f"{orig_title or title} {year or ''} official trailer".strip()
    if query:
        targets.append(f"ytsearch1:{query}")

    for target in targets:
        cmd = [
            yt_dlp,
            "--no-warnings",
            "--no-playlist",
            "--extractor-args",
            "youtube:player_client=android_vr",
            "-f",
            "best[ext=mp4][acodec!=none][vcodec!=none]/best[acodec!=none][vcodec!=none]/best",
            "-J",
            target,
        ]
        try:
            out = subprocess.check_output(
                cmd, timeout=11, stderr=subprocess.DEVNULL, creationflags=_NO_WIN
            ).decode("utf-8", "replace")
            data = json.loads(out)
            entries = data.get("entries") if isinstance(data, dict) else None
            vid = entries[0] if entries else data
            if not isinstance(vid, dict):
                continue
            url = (vid.get("url") or "").strip()
            dur = int(vid.get("duration") or 0)
            if not url or not (15 <= dur <= 360):
                continue
            fmt = "hls" if ".m3u8" in url else "file"
            return [
                {
                    "mediaKey": media_key,
                    "url": url,
                    "format": fmt,
                    "width": int(vid.get("width") or 640),
                    "height": int(vid.get("height") or 360),
                    "duration": dur,
                    "language": "ru",
                    "voice": "Трейлер (YouTube)",
                    "edition": f"trailer:yt:{vid.get('id', '0')}",
                }
            ]
        except Exception:
            continue
    return []


def find_trailer(params: dict[str, str]) -> list[dict[str, Any]]:
    """Find a playable trailer: RUTUBE Russian -> Filmix -> YouTube (yt-dlp android_vr)."""
    media_key = params.get("mediaKey", "") or "trailer"
    kind = (params.get("kind") or "movie").strip()
    title = (params.get("title") or "").strip()
    orig_title = (params.get("originalTitle") or "").strip()
    year_str = (params.get("year") or "").strip()
    year = int(year_str) if year_str.isdigit() else None
    yt_key = (params.get("ytKey") or "").strip()
    if not title and not orig_title and not yt_key:
        return []

    cache_key = f"trailer:{_norm_title(title or orig_title)}:{year or 0}:{yt_key}"
    hit, cached = _cache_get(cache_key)
    if hit:
        return [{**row, "mediaKey": media_key} for row in cached]

    norm_ru = _norm_title(title)
    norm_en = _norm_title(orig_title)
    queries = []
    if title:
        queries.append(f"{title} {year} русский трейлер" if year else f"{title} русский трейлер")
    if orig_title and _norm_title(orig_title) != norm_ru:
        queries.append(f"{orig_title} {year} трейлер" if year else f"{orig_title} трейлер")

    best: dict[str, Any] | None = None
    best_score = (99, 999999)
    for q in queries:
        try:
            raw = _http_get(
                RUTUBE_SEARCH_API + urllib.parse.quote(q),
                headers={"User-Agent": USER_AGENT_WEB, "Accept": "application/json"},
                timeout=4.0,
            )
            results = (json.loads(raw) or {}).get("results") or []
        except Exception:
            continue

        for item in results[:15]:
            if item.get("is_paid") or item.get("is_locked"):
                continue
            dur = int(item.get("duration") or 0)
            if not (25 <= dur <= 300):
                continue
            vt = item.get("title") or ""
            low = vt.lower()
            if any(b in low for b in ("разбор", "обзор", "реакция", "мнение", "пасхалк", "подкаст", "интервью")):
                continue
            if not any(w in low for w in ("трейлер", "тизер", "trailer", "teaser")):
                continue
            nvt = _norm_title(vt)
            if not ((norm_ru and norm_ru in nvt) or (norm_en and len(norm_en) >= 4 and norm_en in nvt)):
                continue
            is_ru_tr = "русск" in low or "дублир" in low or "трейлер" in low
            has_year = bool(year and str(year) in vt)
            score = (0 if (is_ru_tr and has_year) else 1 if is_ru_tr else 2, abs(dur - 135))
            if score < best_score:
                best_score = score
                best = item
        if best and best_score[0] == 0:
            break

    if best and best.get("id"):
        vid = best["id"]
        try:
            opt_raw = _http_get(
                RUTUBE_OPTIONS_API.format(vid=urllib.parse.quote(vid)),
                headers={"User-Agent": USER_AGENT_WEB, "Accept": "application/json"},
                timeout=4.0,
            )
            opt = json.loads(opt_raw) or {}
            m3u8 = ((opt.get("video_balancer") or {}).get("m3u8") or "").strip()
            if m3u8:
                dims = [(int(w), int(h)) for w, h in re.findall(r"_(\d{3,4})x(\d{3,4})_", m3u8)]
                w, h = max(dims, key=lambda pair: (pair[1], pair[0])) if dims else (1280, 720)
                proxied = "/api/hls-proxy?url=" + urllib.parse.quote(m3u8, safe="")
                streams = [
                    {
                        "mediaKey": media_key,
                        "url": proxied,
                        "format": "hls",
                        "width": w,
                        "height": h,
                        "duration": int(best.get("duration") or 0),
                        "language": "ru",
                        "voice": "Трейлер (RUTUBE)",
                        "edition": f"trailer:rutube:{vid}",
                    }
                ]
                return _cache_set(cache_key, streams)
        except Exception:
            pass

    # Fallback 2: Filmix trailer
    filmix_streams = _find_filmix_trailer(media_key, kind, title, orig_title, year)
    if filmix_streams:
        return _cache_set(cache_key, filmix_streams)

    # Fallback 3: YouTube via yt-dlp (android_vr client, no login required)
    yt_streams = _find_youtube_trailer(media_key, title, orig_title, year, yt_key=yt_key)
    if yt_streams:
        return _cache_set(cache_key, yt_streams)

    return []

