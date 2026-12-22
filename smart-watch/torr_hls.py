"""On-demand TorrServer -> HLS VOD (H.264 copy + Russian AAC) bridge for Smart-Watch Mac lab."""

from __future__ import annotations

from collections import OrderedDict
import atexit
import json
import math
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

TORRSERVER_PORT = 8090
TORRSERVER_URL = f"http://127.0.0.1:{TORRSERVER_PORT}"
TORRSERVER_BIN = Path(__file__).parent / "bin" / ("TorrServer.exe" if os.name == "nt" else "TorrServer")
TORRSERVER_DATA = (
    Path(os.environ.get("LOCALAPPDATA") or os.path.expanduser("~")) / "Lampa-SmartWatch" / "torrserver"
    if os.name == "nt"
    else Path(os.path.expanduser("~/.config/kinoflix/torrserver"))
)
VIDEO_EXTS = (".mkv", ".mp4", ".avi", ".ts", ".m4v", ".mov")
SEG_SECONDS = 6
_NO_WIN = getattr(subprocess, "CREATE_NO_WINDOW", 0)

_ts_proc: subprocess.Popen[bytes] | None = None
_ts_lock = threading.Lock()
_meta_cache: dict[str, tuple[float, dict[str, Any]]] = {}
_meta_lock = threading.Lock()
_seg_cache: OrderedDict[tuple[str, int, str, str, int, str], tuple[float, bytes]] = OrderedDict()
_seg_lock = threading.Lock()
_SEG_CACHE_TTL = 90.0
_SEG_CACHE_MAX = 6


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


def _is_port_open(port: int) -> bool:
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.settimeout(0.2)
    try:
        return s.connect_ex(("127.0.0.1", port)) == 0
    finally:
        s.close()


def _stop_torrserver() -> None:
    global _ts_proc
    if _ts_proc and _ts_proc.poll() is None:
        _ts_proc.terminate()
        try:
            _ts_proc.wait(timeout=3)
        except Exception:
            _ts_proc.kill()
    _ts_proc = None


atexit.register(_stop_torrserver)


def ensure_torrserver() -> bool:
    global _ts_proc
    if _is_port_open(TORRSERVER_PORT):
        return True
    with _ts_lock:
        if _is_port_open(TORRSERVER_PORT):
            return True
        if not TORRSERVER_BIN.is_file():
            return False
        TORRSERVER_DATA.mkdir(parents=True, exist_ok=True)
        log_path = Path(tempfile.gettempdir()) / "smart_watch_torrserver.log"
        log_file = open(log_path, "ab")
        _ts_proc = subprocess.Popen(
            [str(TORRSERVER_BIN), "-d", str(TORRSERVER_DATA), "-p", str(TORRSERVER_PORT)],
            stdout=log_file,
            stderr=subprocess.STDOUT,
            creationflags=_NO_WIN,
        )
        for _ in range(30):
            if _is_port_open(TORRSERVER_PORT):
                return True
            time.sleep(0.2)
    return _is_port_open(TORRSERVER_PORT)


def _pick_video_file(files: list[dict[str, Any]], kind: str, season: int, episode: int) -> dict[str, Any] | None:
    vids = [
        f
        for f in files
        if str(f.get("path", "")).lower().endswith(VIDEO_EXTS)
        and "sample" not in str(f.get("path", "")).lower()
    ]
    if not vids:
        return None
    if kind == "movie" or len(vids) == 1:
        vids.sort(key=lambda f: int(f.get("length") or 0), reverse=True)
        return vids[0]

    # TV episode matching: try explicit SxxExx / NxNN, then Exx / episode number.
    s_pat = re.compile(rf"(?:s0?{season}\s*[._ -]?\s*e0?{episode}\b|{season}x0?{episode}\b)", re.I)
    for f in vids:
        if s_pat.search(f.get("path", "")):
            return f

    e_pat = re.compile(rf"(?:\be0?{episode}\b|(?<!\d)0?{episode}\s*(?:серия|ep))", re.I)
    e_hits = [f for f in vids if e_pat.search(f.get("path", ""))]
    if len(e_hits) == 1:
        return e_hits[0]

    # Fallback: sort naturally by path and pick 1-based episode index if within bounds.
    vids.sort(key=lambda f: f.get("path", ""))
    if 1 <= episode <= len(vids):
        return vids[episode - 1]
    return vids[0]


def _pick_russian_audio_stream(streams: list[dict[str, Any]]) -> int:
    audios = [s for s in streams if s.get("codec_type") == "audio"]
    if not audios:
        return -1

    def score(s: dict[str, Any]) -> tuple[int, int]:
        tags = s.get("tags") or {}
        lang = str(tags.get("language") or "").lower()
        title = str(tags.get("title") or "").lower()
        if any(bad in title for bad in ("укр", "ukr", "commentary", "комментар")):
            return (5, s["index"])
        if lang in ("rus", "ru") or any(k in title for k in ("рус", "дубляж", "dub", "mvo", "lostfilm", "rhs", "amedia", "кубик")):
            if any(k in title for k in ("дубляж", "dub", "невафильм", "пифагор", "мосфильм")):
                return (0, s["index"])
            return (1, s["index"])
        if lang in ("eng", "en", "ukr", "uk", "jpn", "ja"):
            return (4, s["index"])
        # Untagged first track on Russian trackers is usually Russian.
        return (2, s["index"])

    audios.sort(key=score)
    return int(audios[0]["index"])


def resolve_torrent_media(magnet: str, kind: str, season: int, episode: int) -> dict[str, Any]:
    if not ensure_torrserver():
        raise RuntimeError("TorrServer недоступен")

    cache_key = f"{magnet}:{kind}:{season}:{episode}"
    now = time.monotonic()
    with _meta_lock:
        hit = _meta_cache.get(cache_key)
        if hit and now - hit[0] < 300:
            return hit[1]

    stat_url = f"{TORRSERVER_URL}/stream?link={urllib.parse.quote(magnet, safe='')}&stat"
    with urllib.request.urlopen(stat_url, timeout=14) as resp:
        info = json.loads(resp.read().decode("utf-8", "replace"))

    torr_hash = info.get("hash") or ""
    files = info.get("file_stats") or []
    picked = _pick_video_file(files, kind, season, episode)
    if not torr_hash or not picked:
        raise RuntimeError("Файл серии/фильма не найден в торренте")

    fid = int(picked["id"])
    stream_url = f"{TORRSERVER_URL}/stream?link={torr_hash}&index={fid}&play"
    probe_raw = subprocess.check_output(
        [
            _find_bin("ffprobe"),
            "-v",
            "quiet",
            "-print_format",
            "json",
            "-show_format",
            "-show_streams",
            stream_url,
        ],
        timeout=14,
        creationflags=_NO_WIN,
    )
    probe = json.loads(probe_raw.decode("utf-8", "replace"))
    duration = float((probe.get("format") or {}).get("duration") or 0)
    if duration <= 1:
        raise RuntimeError("Не удалось определить длительность торрента")

    streams = probe.get("streams") or []
    v_streams = [s for s in streams if s.get("codec_type") == "video"]
    if not v_streams:
        raise RuntimeError("Видеодорожка не найдена")
    v = v_streams[0]
    a_idx = _pick_russian_audio_stream(streams)

    meta = {
        "hash": torr_hash,
        "index": fid,
        "duration": duration,
        "width": int(v.get("width") or 1920),
        "height": int(v.get("height") or 1080),
        "vc": str(v.get("codec_name") or "h264").lower(),
        "audio_index": a_idx,
    }
    with _meta_lock:
        _meta_cache[cache_key] = (time.monotonic(), meta)
    return meta


def build_vod_playlist(meta: dict[str, Any]) -> str:
    duration = meta["duration"]
    count = max(1, math.ceil(duration / SEG_SECONDS))
    lines = [
        "#EXTM3U",
        "#EXT-X-VERSION:3",
        "#EXT-X-PLAYLIST-TYPE:VOD",
        f"#EXT-X-TARGETDURATION:{SEG_SECONDS + 1}",
        "#EXT-X-MEDIA-SEQUENCE:0",
    ]
    for i in range(count):
        start = i * SEG_SECONDS
        seg_dur = min(SEG_SECONDS, max(0.5, duration - start))
        qs = urllib.parse.urlencode(
            {
                "hash": meta["hash"],
                "index": meta["index"],
                "start": f"{start:.3f}",
                "dur": f"{seg_dur:.3f}",
                "a": meta["audio_index"],
                "vc": meta["vc"],
            }
        )
        lines.append(f"#EXTINF:{seg_dur:.3f},")
        lines.append(f"/api/torr-hls/seg.ts?{qs}")
    lines.append("#EXT-X-ENDLIST")
    return "\n".join(lines) + "\n"


def render_ts_segment(
    torr_hash: str, fid: int, start: float, dur: float, audio_idx: int, vc: str
) -> bytes:
    seg_key = (torr_hash, fid, f"{start:.3f}", f"{dur:.3f}", audio_idx, vc)
    now = time.monotonic()
    with _seg_lock:
        hit = _seg_cache.get(seg_key)
        if hit and hit[0] > now:
            _seg_cache.move_to_end(seg_key)
            return hit[1]

    if not ensure_torrserver():
        raise RuntimeError("TorrServer недоступен")
    stream_url = f"{TORRSERVER_URL}/stream?link={torr_hash}&index={fid}&play"
    cmd = [
        _find_bin("ffmpeg"),
        "-hide_banner",
        "-loglevel",
        "error",
        "-ss",
        f"{start:.3f}",
        "-i",
        stream_url,
        "-t",
        f"{dur:.3f}",
        "-map",
        "0:v:0",
    ]
    if audio_idx >= 0:
        cmd += ["-map", f"0:{audio_idx}"]
    if vc == "h264":
        cmd += ["-c:v", "copy"]
    elif sys.platform == "darwin":
        cmd += ["-c:v", "h264_videotoolbox", "-b:v", "14M", "-pix_fmt", "yuv420p"]
    else:
        cmd += ["-c:v", "libx264", "-preset", "ultrafast", "-crf", "23", "-pix_fmt", "yuv420p"]
    if audio_idx >= 0:
        cmd += ["-c:a", "aac", "-ac", "2", "-b:a", "192k"]
    cmd += [
        "-output_ts_offset",
        f"{start:.3f}",
        "-f",
        "mpegts",
        "pipe:1",
    ]
    try:
        data = subprocess.check_output(cmd, timeout=22, creationflags=_NO_WIN)
    except Exception:
        if vc != "h264" and "h264_videotoolbox" in cmd:
            i = cmd.index("h264_videotoolbox")
            cmd[i : i + 3] = ["libx264", "-preset", "ultrafast", "-crf", "23"]
            data = subprocess.check_output(cmd, timeout=28, creationflags=_NO_WIN)
        else:
            raise
    if data:
        with _seg_lock:
            _seg_cache[seg_key] = (time.monotonic() + _SEG_CACHE_TTL, data)
            _seg_cache.move_to_end(seg_key)
            while len(_seg_cache) > _SEG_CACHE_MAX:
                _seg_cache.popitem(last=False)
    return data
