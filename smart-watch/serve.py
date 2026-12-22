"""Serve the Mac test app and support byte ranges for its MP4 fixtures."""

from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, urljoin, urlsplit
import argparse
import hashlib
import json
import re
import signal
import sys
import threading
import time
import urllib.request
import xml.etree.ElementTree as ET
from typing import BinaryIO

from adapters import (
    USER_AGENT_WEB,
    find_anilibria,
    find_collaps,
    find_filmix,
    find_rutube,
    find_torrents,
    find_trailer,
)
from torr_hls import build_vod_playlist, ensure_torrserver, render_ts_segment, resolve_torrent_media


PROVIDERS = {
    "/api/providers/collaps": find_collaps,
    "/api/providers/filmix": find_filmix,
    "/api/providers/anilibria": find_anilibria,
    "/api/providers/rutube": find_rutube,
    "/api/providers/torrents": find_torrents,
    "/api/trailer": find_trailer,
}

HLS_PROXY_ALLOWED_SUFFIXES = (".rutube.ru", ".rtbcdn.ru")
DASH_NS = "urn:mpeg:dash:schema:mpd:2011"
ET.register_namespace("", DASH_NS)

_DASH_LOCK = threading.Lock()
_DASH_MPD_CACHE: OrderedDict[str, tuple[float, bytes, str, str, list[tuple[str, str]]]] = OrderedDict()
_DASH_BASE_BY_TOKEN: OrderedDict[str, tuple[float, str]] = OrderedDict()
_DASH_SEG_CACHE: OrderedDict[tuple[str, str], tuple[float, bytes, str]] = OrderedDict()
_DASH_WARMING: set[str] = set()
_DASH_TTL = 180.0
_DASH_MAX_MPDS = 6
_DASH_MAX_SEGS = 24


def _is_allowed_dash_target(target_url: str) -> bool:
    parts = urlsplit(target_url)
    host = (parts.hostname or "").lower()
    if parts.scheme not in ("http", "https") or not host:
        return False
    if host in ("localhost", "127.0.0.1", "::1") or host.startswith(("10.", "192.168.", "169.254.")):
        return False
    return ".mpd" in (parts.path or "").lower()


def _dash_tag(name: str) -> str:
    return f"{{{DASH_NS}}}{name}"


def _filter_dash_mpd(
    mpd_bytes: bytes,
    target_url: str,
    ru_lang: str,
    local_base_prefix: str,
    target_q: int = 1080,
) -> tuple[bytes, str, str, list[tuple[str, str]]]:
    """Keep requested video resolution (default 1080p), prioritize Russian audio, and collect first segments to warm."""
    root = ET.fromstring(mpd_bytes)
    base_nodes = root.findall(_dash_tag("BaseURL"))
    orig_base = (base_nodes[0].text or "").strip() if base_nodes else urljoin(target_url, "./")
    token = hashlib.sha1(f"{orig_base}|{ru_lang}|{target_q}".encode("utf-8")).hexdigest()[:12]
    local_base = f"{local_base_prefix}/api/dash-seg/{token}/"

    if base_nodes:
        base_nodes[0].text = local_base
        for extra in base_nodes[1:]:
            root.remove(extra)
    else:
        b = ET.Element(_dash_tag("BaseURL"))
        b.text = local_base
        root.insert(0, b)

    warm_targets: list[tuple[str, str]] = []  # (rel_path_no_query, full_remote_url)

    def _collect_warm(rep: ET.Element, count: int = 2) -> None:
        st = rep.find(_dash_tag("SegmentTemplate"))
        if st is None:
            return
        init_tpl = st.attrib.get("initialization") or ""
        media_tpl = st.attrib.get("media") or ""
        start_num = int(st.attrib.get("startNumber") or "1")
        if init_tpl:
            rel_path = urlsplit(init_tpl).path.lstrip("/")
            warm_targets.append((rel_path, urljoin(orig_base, init_tpl)))
        if media_tpl and "$Number$" in media_tpl:
            for idx in range(start_num, start_num + count):
                rel_url = media_tpl.replace("$Number$", str(idx))
                rel_path = urlsplit(rel_url).path.lstrip("/")
                warm_targets.append((rel_path, urljoin(orig_base, rel_url)))

    for period in root.findall(_dash_tag("Period")):
        asets = period.findall(_dash_tag("AdaptationSet"))
        # 1) Prioritize Russian audio AdaptationSet first so dash.js selects it by default.
        if ru_lang:
            ru_set = next(
                (a for a in asets if (a.attrib.get("contentType") == "audio" or "audio" in (a.attrib.get("mimeType") or "")) and a.attrib.get("lang") == ru_lang),
                None,
            )
            if ru_set is not None:
                period.remove(ru_set)
                period.insert(0, ru_set)
                first_rep = ru_set.find(_dash_tag("Representation"))
                if first_rep is not None:
                    _collect_warm(first_rep, count=2)

        # 2) In video AdaptationSets, lock to requested resolution (default 1080p) so native dash.js starts at that quality immediately.
        for aset in period.findall(_dash_tag("AdaptationSet")):
            ctype = aset.attrib.get("contentType") or ""
            reps = aset.findall(_dash_tag("Representation"))
            is_video = ctype == "video" or any((r.attrib.get("mimeType") or "").startswith("video") for r in reps)
            if not is_video or not reps:
                continue
            scored = []
            for r in reps:
                w = int(r.attrib.get("width") or "0")
                h = int(r.attrib.get("height") or "0")
                bw = int(r.attrib.get("bandwidth") or "0")
                eff_h = max(h, int(w * 9 / 16))
                scored.append((eff_h, bw, w, h, r))
            if target_q >= 1000:
                best_item = max(scored, key=lambda x: (x[0], x[1]))
            else:
                best_item = min(scored, key=lambda x: (abs(x[0] - target_q), -x[1]))
            _, _, best_w, best_h, best_rep = best_item
            for _, _, w, h, r in scored:
                if r is not best_rep:
                    aset.remove(r)
            _collect_warm(best_rep, count=2)

    out_xml = ET.tostring(root, encoding="utf-8", xml_declaration=True)
    return out_xml, token, orig_base, warm_targets


def _warm_dash_segments(token: str, warm_targets: list[tuple[str, str]], ua: str) -> None:
    def _fetch_one(item: tuple[str, str]) -> None:
        rel_path, full_url = item
        key = (token, rel_path)
        with _DASH_LOCK:
            if key in _DASH_SEG_CACHE:
                return
        try:
            req = urllib.request.Request(full_url, headers={"User-Agent": ua})
            with urllib.request.urlopen(req, timeout=8) as resp:
                data = resp.read()
                ctype = resp.headers.get("Content-Type") or "application/octet-stream"
            if data:
                with _DASH_LOCK:
                    _DASH_SEG_CACHE[key] = (time.time() + _DASH_TTL, data, ctype)
                    _DASH_SEG_CACHE.move_to_end(key)
                    while len(_DASH_SEG_CACHE) > _DASH_MAX_SEGS:
                        _DASH_SEG_CACHE.popitem(last=False)
        except Exception:
            pass

    try:
        with ThreadPoolExecutor(max_workers=4) as pool:
            list(pool.map(_fetch_one, warm_targets))
    finally:
        with _DASH_LOCK:
            _DASH_WARMING.discard(token)


def _is_allowed_hls_target(target_url: str) -> bool:
    parts = urlsplit(target_url)
    host = (parts.hostname or "").lower()
    return parts.scheme in ("http", "https") and any(
        host.endswith(suffix) for suffix in HLS_PROXY_ALLOWED_SUFFIXES
    )


def _rewrite_m3u8(text: str, base_url: str) -> str:
    def wrap(raw_uri: str) -> str:
        absolute = urljoin(base_url, raw_uri.strip())
        if not _is_allowed_hls_target(absolute):
            return raw_uri
        return "/api/hls-proxy?url=" + quote(absolute, safe="")

    out_lines: list[str] = []
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped:
            out_lines.append(line)
        elif stripped.startswith("#"):
            out_lines.append(re.sub(r'URI="([^"]+)"', lambda m: f'URI="{wrap(m.group(1))}"', line))
        else:
            out_lines.append(wrap(stripped))
    return "\n".join(out_lines) + "\n"


class LampaHandler(SimpleHTTPRequestHandler):
    """Serve static app, byte ranges for MP4 fixtures, and local provider adapters."""

    range_size: int | None = None

    def end_headers(self) -> None:
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "*")
        super().end_headers()

    def do_OPTIONS(self) -> None:
        self.send_response(204)
        self.end_headers()

    def _serve_dash_1080(self, query: str) -> None:
        params = {k: v[-1] for k, v in parse_qs(query).items() if v}
        target = params.get("url", "")
        ru_lang = params.get("ru", "")
        warm = params.get("warm", "") == "1"
        raw_q = params.get("q", "1080")
        target_q = int(raw_q) if raw_q.isdigit() else 1080
        if not target or not _is_allowed_dash_target(target):
            self.send_error(403, "Disallowed DASH target")
            return
        ua = self.headers.get("User-Agent") or USER_AGENT_WEB
        host_hdr = self.headers.get("Host") or "127.0.0.1:18765"
        local_base_prefix = f"http://{host_hdr}"
        cache_key = f"{target}|{ru_lang}|{target_q}|{ua}|{local_base_prefix}"
        now = time.time()

        xml_bytes: bytes | None = None
        token = ""
        orig_base = ""
        warm_targets: list[tuple[str, str]] = []

        with _DASH_LOCK:
            hit = _DASH_MPD_CACHE.get(cache_key)
            if hit and hit[0] > now:
                _, xml_bytes, token, orig_base, warm_targets = hit
                _DASH_MPD_CACHE.move_to_end(cache_key)
                _DASH_BASE_BY_TOKEN[token] = (now + _DASH_TTL, orig_base)
                _DASH_BASE_BY_TOKEN.move_to_end(token)

        if xml_bytes is None:
            try:
                req = urllib.request.Request(target, headers={"User-Agent": ua})
                with urllib.request.urlopen(req, timeout=8) as resp:
                    raw_mpd = resp.read()
                    final_url = resp.geturl()
                xml_bytes, token, orig_base, warm_targets = _filter_dash_mpd(
                    raw_mpd, final_url, ru_lang, local_base_prefix, target_q=target_q
                )
            except Exception as exc:
                self.send_error(502, f"DASH 1080p error: {exc}")
                return
            with _DASH_LOCK:
                _DASH_MPD_CACHE[cache_key] = (now + _DASH_TTL, xml_bytes, token, orig_base, warm_targets)
                _DASH_MPD_CACHE.move_to_end(cache_key)
                while len(_DASH_MPD_CACHE) > _DASH_MAX_MPDS:
                    _DASH_MPD_CACHE.popitem(last=False)
                _DASH_BASE_BY_TOKEN[token] = (now + _DASH_TTL, orig_base)
                _DASH_BASE_BY_TOKEN.move_to_end(token)
                while len(_DASH_BASE_BY_TOKEN) > _DASH_MAX_MPDS * 2:
                    _DASH_BASE_BY_TOKEN.popitem(last=False)

        if warm and token and warm_targets:
            with _DASH_LOCK:
                if token not in _DASH_WARMING:
                    _DASH_WARMING.add(token)
                    threading.Thread(
                        target=_warm_dash_segments,
                        args=(token, list(warm_targets), ua),
                        daemon=True,
                    ).start()

        self.send_response(200)
        self.send_header("Content-Type", "application/dash+xml; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(xml_bytes)))
        self.end_headers()
        self.wfile.write(xml_bytes)

    def _serve_dash_seg(self, full_path: str) -> None:
        # full_path: /api/dash-seg/<token>/<rel_path>?<query>
        tail = full_path[len("/api/dash-seg/"):]
        if "/" not in tail:
            self.send_error(404, "Bad DASH segment path")
            return
        token, rel_with_query = tail.split("/", 1)
        rel_path_only = urlsplit(rel_with_query).path.lstrip("/")
        now = time.time()
        with _DASH_LOCK:
            seg = _DASH_SEG_CACHE.get((token, rel_path_only))
            if seg and seg[0] > now:
                _, data, ctype = seg
                _DASH_SEG_CACHE.move_to_end((token, rel_path_only))
                self.send_response(200)
                self.send_header("Content-Type", ctype)
                self.send_header("Cache-Control", "public, max-age=60")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
                return
            base_entry = _DASH_BASE_BY_TOKEN.get(token)
        if not base_entry:
            self.send_error(410, "Expired DASH session")
            return
        remote_url = urljoin(base_entry[1], rel_with_query)
        self.send_response(302)
        self.send_header("Location", remote_url)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _serve_hls_proxy(self, query: str) -> None:
        target = (parse_qs(query).get("url") or [""])[-1]
        if not target or not _is_allowed_hls_target(target):
            self.send_error(403, "Disallowed HLS proxy target")
            return
        try:
            req = urllib.request.Request(
                target,
                headers={"User-Agent": self.headers.get("User-Agent") or USER_AGENT_WEB},
            )
            with urllib.request.urlopen(req, timeout=8) as resp:
                data = resp.read()
                content_type = resp.headers.get("Content-Type") or "application/octet-stream"
                final_url = resp.geturl()
        except Exception as exc:
            self.send_error(502, f"HLS proxy error: {exc}")
            return

        if data.startswith(b"#EXTM3U"):
            rewritten = _rewrite_m3u8(data.decode("utf-8", "replace"), final_url).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/vnd.apple.mpegurl; charset=utf-8")
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(rewritten)))
            self.end_headers()
            self.wfile.write(rewritten)
            return

        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Cache-Control", "public, max-age=60")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _serve_torr_master(self, query: str) -> None:
        params = {k: v[-1] for k, v in parse_qs(query).items() if v}
        magnet = params.get("magnet", "")
        kind = params.get("kind", "movie")
        season = int(params["season"]) if (params.get("season") or "").isdigit() else 0
        episode = int(params["episode"]) if (params.get("episode") or "").isdigit() else 0
        if not magnet.startswith("magnet:?"):
            self.send_error(400, "Missing magnet")
            return
        try:
            meta = resolve_torrent_media(magnet, kind, season, episode)
            playlist = build_vod_playlist(meta).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/vnd.apple.mpegurl; charset=utf-8")
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(playlist)))
            self.end_headers()
            self.wfile.write(playlist)
        except Exception as exc:
            self.send_error(502, f"Torrent HLS error: {exc}")

    def _serve_torr_seg(self, query: str) -> None:
        params = {k: v[-1] for k, v in parse_qs(query).items() if v}
        try:
            torr_hash = params["hash"]
            fid = int(params["index"])
            start = float(params["start"])
            dur = float(params["dur"])
            audio_idx = int(params.get("a", "-1"))
            vc = params.get("vc", "h264")
            data = render_ts_segment(torr_hash, fid, start, dur, audio_idx, vc)
            self.send_response(200)
            self.send_header("Content-Type", "video/mp2t")
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Cache-Control", "public, max-age=120")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
        except Exception as exc:
            self.send_error(502, f"Segment error: {exc}")

    def do_GET(self) -> None:
        parsed = urlsplit(self.path)
        if parsed.path == "/api/dash-1080/manifest.mpd":
            self._serve_dash_1080(parsed.query)
            return
        if parsed.path.startswith("/api/dash-seg/"):
            self._serve_dash_seg(self.path)
            return
        if parsed.path == "/api/hls-proxy":
            self._serve_hls_proxy(parsed.query)
            return
        if parsed.path == "/api/torr-hls/master.m3u8":
            self._serve_torr_master(parsed.query)
            return
        if parsed.path == "/api/torr-hls/seg.ts":
            self._serve_torr_seg(parsed.query)
            return
        handler = PROVIDERS.get(parsed.path)
        if handler is not None:
            params = {k: v[-1] for k, v in parse_qs(parsed.query).items() if v}
            if self.headers.get("User-Agent"):
                params["_ua"] = self.headers["User-Agent"]
            try:
                streams = handler(params)
                payload = json.dumps({"streams": streams}, ensure_ascii=False).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)
            except Exception as exc:
                err = json.dumps({"error": str(exc), "streams": []}, ensure_ascii=False).encode("utf-8")
                self.send_response(502)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", str(len(err)))
                self.end_headers()
                self.wfile.write(err)
            return
        super().do_GET()

    def send_head(self) -> BinaryIO | None:
        self.range_size = None
        range_header = self.headers.get("Range")
        path = Path(self.translate_path(self.path))
        if not range_header or path.suffix != ".mp4" or not path.is_file():
            return super().send_head()

        stream = path.open("rb")
        size = path.stat().st_size
        match = re.fullmatch(r"bytes=(\d*)-(\d*)", range_header)
        try:
            if not match or not any(match.groups()):
                raise ValueError
            first, last = match.groups()
            start = int(first) if first else max(0, size - int(last))
            end = min(size - 1, int(last)) if first and last else size - 1
            if end < start or start >= size:
                raise ValueError
            stream.seek(start)
        except ValueError:
            stream.close()
            self.send_response(416)
            self.send_header("Content-Range", f"bytes */{size}")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return None

        self.range_size = end - start + 1
        self.send_response(206)
        self.send_header("Content-Type", "video/mp4")
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        self.send_header("Content-Length", str(self.range_size))
        self.end_headers()
        return stream

    def copyfile(self, source: BinaryIO, outputfile: BinaryIO) -> None:
        remaining = self.range_size
        if remaining is None:
            super().copyfile(source, outputfile)
            return
        while remaining:
            block = source.read(min(remaining, 65536))
            if not block:
                break
            outputfile.write(block)
            remaining -= len(block)


def make_server(port: int, root: Path) -> ThreadingHTTPServer:
    """Bind the static test server on the Mac only."""
    return ThreadingHTTPServer(("127.0.0.1", port), partial(LampaHandler, directory=str(root)))


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("port", type=int)
    args = parser.parse_args()
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    signal.signal(signal.SIGINT, lambda *_: sys.exit(0))
    with make_server(args.port, Path(__file__).parent / "localapp") as server:
        server.serve_forever()
