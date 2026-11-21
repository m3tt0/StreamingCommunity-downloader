"""A few minutes of a title in the browser, before deciding to download it.

The point is to judge the *real* picture, so a preview plays exactly the
rendition a download would take — the highest-bandwidth variant of the same
master playlist, resolved the same way — and nothing is ever re-encoded.

How the bytes travel was decided by measurement on a Raspberry Pi 4
(``design/preview.md``). Four shapes were built and timed on the same workload:
a server-side clip (download, decrypt, FFmpeg remux), a proxy that decrypts,
a proxy that passes bytes through, and the browser reading the CDN directly.
The video host answers ``Access-Control-Allow-Origin: *`` on playlists,
segments and ``enc.key``, and checks no referer, so the direct shape works and
costs the panel one stream resolution and a few hundred bytes of playlist;
everything else costs CPU per minute watched.

So there are two ways to play, both from one session:

- ``direct`` (default): the panel serves the playlists — read once, when the
  session opens, so the browser starts without its own round trips to the
  host — and they name the host's segments and key, which hls.js fetches and
  decrypts itself.
- ``panel``: the fallback for a browser that cannot reach the host (an ISP
  block the panel itself gets round with a proxy or VPN). Playlists, key and
  segments come through the panel, still encrypted — hls.js decrypts — so the
  panel only relays bytes, and each segment holds a slot of the process-wide
  ``segment_budget()``, so a preview cannot starve a running download.

Either way a preview can be a *window* — ``minutes`` from ``start`` — rather
than the whole title: the media playlists are cut to the segments covering it,
so the player sees a ten-minute video with an end, buffers inside it and
fetches nothing past it. The window does not make the first frame come
sooner (the host answers every segment in about a second, whatever its size),
it bounds what a glance costs.

The client never names a URL. A session holds every upstream address the
panel will fetch for it, read from the host's own playlists, and the client
addresses them by index. The key URL is additionally pinned to the video host
(``_KEY_HOSTS``), the same allowlist downloads use.
"""

import logging
import secrets
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from urllib.parse import urljoin, urlparse

import requests
from m3u8 import M3U8 as M3U8_Lib

from app.config import get_settings
from app.core._shared import _KEY_HOSTS, _get_m3u8_url, _parse_content, embed_referer
from app.core.headers import get_headers

logger = logging.getLogger(__name__)

KINDS = ("movie", "episode", "anime")

# Long enough to watch, pause and come back; short enough that the table of
# live sessions stays small. The host's own token outlives this by far.
SESSION_TTL = 30 * 60
MAX_SESSIONS = 32
# The longest window a preview may ask for; 0 means the whole title.
MAX_WINDOW_MINUTES = 60

_sessions: dict[str, "PreviewSession"] = {}
_sessions_lock = threading.Lock()
_http = None
_http_lock = threading.Lock()


class PreviewError(RuntimeError):
    """Something the person asking can be told about."""


class PreviewNotFound(PreviewError):
    """No such session, or not theirs, or expired."""


@dataclass
class PreviewSession:
    id: str
    owner: int
    created: float
    master_url: str
    referer: str
    video: dict
    audio: list[dict]
    # Index 0 is the video rendition, 1.. the audio ones, in master order.
    playlists: list[str]
    # The media playlists as read when the session opened, by the same index.
    texts: dict[int, str] = field(default_factory=dict)
    # Seconds, from the video playlist; 0 when it could not be read.
    duration: float = 0.0
    # Filled when a media playlist is served: segment addresses by original index.
    segments: dict[int, list[str]] = field(default_factory=dict)
    key_urls: dict[int, str] = field(default_factory=dict)
    lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    @property
    def expired(self) -> bool:
        return time.monotonic() - self.created > SESSION_TTL

    def summary(self) -> dict:
        return {
            "id": self.id,
            "video": {k: v for k, v in self.video.items() if k != "uri"},
            "audio": [{k: a[k] for k in ("name", "language", "default")} for a in self.audio],
            "duration": int(self.duration),
            "expires_in": max(0, int(SESSION_TTL - (time.monotonic() - self.created))),
        }


def _session_http() -> requests.Session:
    """One pooled session for every preview fetch: one DNS lookup, kept-alive TLS."""
    global _http
    with _http_lock:
        if _http is None:
            from app.core.m3u8 import _new_session

            workers = max(1, int(get_settings().get("max_segment_workers", 16)))
            _http = _new_session(workers)
        return _http


def _headers(referer: str) -> dict:
    return {"user-agent": get_headers(), "referer": referer}


# ── Resolution ────────────────────────────────────────────────────────────────

def _resolve(kind: str, title_id: int | None, episode_id: int | None, domain: str) -> tuple[str, str]:
    """(master playlist URL, referer), through the same embed a download reads."""
    if kind == "movie":
        from app.core.film import _get_iframe

        embed, url_embed = _get_iframe(title_id, domain)
        video, params = _parse_content(embed, url_embed)
        return _get_m3u8_url(video, params), embed_referer(video, params)
    if kind == "episode":
        from app.core import tv

        token = tv.get_token(title_id, domain)
        embed, url_embed = tv._get_iframe(title_id, episode_id, domain, token)
        video, params = _parse_content(embed, url_embed)
        return _get_m3u8_url(video, params), embed_referer(video, params)
    if kind == "anime":
        from app.core import animeunity

        # AnimeUnity 2.9: a video is addressed under its title, and the page
        # refuses one that is not that title's. ``episode_id`` is the video id —
        # one per language, the client picks the version being judged.
        embed, url_embed = animeunity._get_embed_content(title_id, episode_id)
        video, params = _parse_content(embed, url_embed)
        return _get_m3u8_url(video, params), url_embed
    raise PreviewError(f"Tipo non valido: {kind}")


def _fetch_text(url: str, referer: str) -> str:
    """A playlist, with the host's ``?b=1`` quirk handled the way downloads do."""
    http = _session_http()
    r = http.get(url, headers=_headers(referer), timeout=15)
    if r.status_code == 403 and "b=1" not in url:
        r = http.get(url + ("&b=1" if "?" in url else "?b=1"), headers=_headers(referer), timeout=15)
    if not r.ok:
        raise PreviewError(f"Playlist non raggiungibile: HTTP {r.status_code}")
    return r.text


def _pick(master_url: str, text: str) -> tuple[dict, list[dict]]:
    """The variant a download would take, and the audio renditions it plays with."""
    m = M3U8_Lib(text)
    if not m.playlists:
        raise PreviewError("La playlist non contiene varianti video")
    # Same rule as M3U8_Parser.get_best_quality(): the highest bandwidth.
    best = max(m.playlists, key=lambda p: p.stream_info.bandwidth or 0)
    info = best.stream_info
    res = info.resolution
    video = {
        "uri": urljoin(master_url, best.uri),
        "bandwidth": info.bandwidth or 0,
        "resolution": f"{res[0]}x{res[1]}" if res else None,
        "height": res[1] if res else None,
        "codecs": info.codecs,
        "variants": sorted({p.stream_info.resolution[1] for p in m.playlists if p.stream_info.resolution},
                           reverse=True),
    }
    group = info.audio
    audio = [
        {
            "uri": urljoin(master_url, media.uri),
            "name": media.name or media.language or "Audio",
            "language": media.language,
            "default": (media.default or "").upper() == "YES",
        }
        for media in m.media
        if media.type == "AUDIO" and media.uri and (group is None or media.group_id == group)
    ]
    return video, audio


def open_session(kind: str, owner: int, domain: str, *, title_id: int | None = None,
                 episode_id: int | None = None) -> PreviewSession:
    if kind not in KINDS:
        raise PreviewError(f"Tipo non valido: {kind}")
    master_url, referer = _resolve(kind, title_id, episode_id, domain)
    video, audio = _pick(master_url, _fetch_text(master_url, referer))
    playlists = [video["uri"]] + [a["uri"] for a in audio]
    # Read every media playlist now, side by side: it costs the open a tenth of
    # a second and spares the browser its own round trips before the first
    # frame. They are served from here for the life of the session.
    with ThreadPoolExecutor(max_workers=len(playlists)) as pool:
        texts = list(pool.map(lambda u: _fetch_text(u, referer), playlists))
    _, video_segments = _parse_media(playlists[0], texts[0])
    session = PreviewSession(
        id=secrets.token_urlsafe(18), owner=owner, created=time.monotonic(),
        master_url=master_url, referer=referer, video=video, audio=audio,
        playlists=playlists, texts=dict(enumerate(texts)),
        duration=sum(s.duration for s in video_segments),
    )
    with _sessions_lock:
        for sid in [s for s, v in _sessions.items() if v.expired]:
            del _sessions[sid]
        while len(_sessions) >= MAX_SESSIONS:
            del _sessions[min(_sessions, key=lambda s: _sessions[s].created)]
        _sessions[session.id] = session
    logger.info("Preview %s: %s %s, %s @ %d bps, %d audio",
                session.id[:6], kind, title_id or episode_id, video["resolution"],
                video["bandwidth"], len(audio))
    return session


def get_session(sid: str, owner: int) -> PreviewSession:
    with _sessions_lock:
        session = _sessions.get(sid)
        if session is not None and session.expired:
            del _sessions[sid]
            session = None
    # The id is unguessable, but it is also a capability that lands in the
    # browser's history and devtools; tying it to the account costs nothing.
    if session is None or session.owner != owner:
        raise PreviewNotFound("Anteprima scaduta: riaprila")
    return session


def clear_sessions() -> None:
    with _sessions_lock:
        _sessions.clear()


# ── Playlists ─────────────────────────────────────────────────────────────────

def _quote(value) -> str:
    return '"' + str(value).replace('"', "'") + '"'


def _window_query(via: str, start: int, minutes: int) -> str:
    q = f"via={via}"
    if minutes:
        q += f"&start={start}&minutes={minutes}"
    return q


def master_playlist(session: PreviewSession, via: str, base: str,
                    start: int = 0, minutes: int = 0) -> str:
    """A master naming one video rendition and its audio, for hls.js.

    One variant on purpose: hls.js would otherwise start on whichever its
    bandwidth estimate liked and judge the picture by the 480p a download never
    takes. Subtitles are left out — not what a preview is for.

    The media playlists it names are always the panel's: already read when the
    session opened, and cut to the window when there is one. Whether segments
    and key then come from the host or through the panel is ``via``.
    """
    query = _window_query(via, start, minutes)

    def uri(n: int) -> str:
        return f"{base}/media/{n}.m3u8?{query}"

    v = session.video
    lines = ["#EXTM3U", "#EXT-X-VERSION:3"]
    for n, a in enumerate(session.audio, start=1):
        attrs = [
            'TYPE=AUDIO', 'GROUP-ID="audio"', f"NAME={_quote(a['name'])}",
            f"DEFAULT={'YES' if a['default'] else 'NO'}", "AUTOSELECT=YES",
        ]
        if a["language"]:
            attrs.append(f"LANGUAGE={_quote(a['language'])}")
        attrs.append(f"URI={_quote(uri(n))}")
        lines.append("#EXT-X-MEDIA:" + ",".join(attrs))
    inf = [f"BANDWIDTH={v['bandwidth']}"]
    if v["resolution"]:
        inf.append(f"RESOLUTION={v['resolution']}")
    if v["codecs"]:
        inf.append(f"CODECS={_quote(v['codecs'])}")
    if session.audio:
        inf.append('AUDIO="audio"')
    lines += ["#EXT-X-STREAM-INF:" + ",".join(inf), uri(0)]
    return "\n".join(lines) + "\n"


def _key_allowed(url: str) -> bool:
    parsed = urlparse(url)
    labels = (parsed.hostname or "").lower().split(".")
    return parsed.scheme == "https" and len(labels) >= 2 and labels[-2] in _KEY_HOSTS


# Playlist-wide tags: kept once, at the top, whatever the window.
_HEADER_TAGS = ("#EXTM3U", "#EXT-X-VERSION", "#EXT-X-TARGETDURATION", "#EXT-X-PLAYLIST-TYPE",
                "#EXT-X-INDEPENDENT-SEGMENTS", "#EXT-X-ALLOW-CACHE")


@dataclass
class _Segment:
    url: str
    duration: float
    tags: list[str]            # the lines before it: #EXTINF, #EXT-X-KEY, ...
    key: str | None            # the #EXT-X-KEY line in force for it


@dataclass
class _Media:
    header: list[str]
    sequence: int              # #EXT-X-MEDIA-SEQUENCE, 0 when absent
    segments: list[_Segment]


def _parse_media(url: str, text: str) -> tuple[_Media, list[_Segment]]:
    header, segments, pending = [], [], []
    sequence, key = 0, None
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        if line.startswith("#EXT-X-MAP"):
            # Not something this host emits (MPEG-TS segments carry their own
            # headers); refused rather than served half-rewritten.
            raise PreviewError("Formato della playlist non supportato")
        if line.startswith("#EXT-X-MEDIA-SEQUENCE:"):
            try:
                sequence = int(line.split(":", 1)[1])
            except ValueError:
                pass
        elif line.startswith("#EXT-X-ENDLIST"):
            continue
        elif line.startswith(_HEADER_TAGS):
            header.append(line)
        elif line.startswith("#"):
            if line.startswith("#EXT-X-KEY"):
                key = line
            pending.append(line)
        else:
            duration = 0.0
            for tag in pending:
                if tag.startswith("#EXTINF:"):
                    try:
                        duration = float(tag[8:].split(",", 1)[0])
                    except ValueError:
                        pass
            segments.append(_Segment(urljoin(url, line), duration, pending, key))
            pending = []
    media = _Media(header, sequence, segments)
    return media, segments


def _window(segments: list[_Segment], start: int, minutes: int) -> tuple[int, int]:
    """[first, last) segment indexes covering ``minutes`` from ``start`` seconds."""
    if not minutes or not segments:
        return 0, len(segments)
    end = start + minutes * 60
    first, last, t = None, len(segments), 0.0
    for i, s in enumerate(segments):
        if first is None and t + s.duration > start:
            first = i
        if first is not None and t >= end:
            last = i
            break
        t += s.duration
    if first is None:                       # past the end: the last segment
        first = len(segments) - 1
    return first, max(last, first + 1)


def media_playlist(session: PreviewSession, n: int, base: str, via: str = "panel",
                   start: int = 0, minutes: int = 0) -> str:
    """The host's media playlist, cut to the window, its addresses for ``via``.

    ``panel``: key and segments point back at the panel. ``direct``: they are
    the host's own, absolute, for the browser to fetch. The key is checked
    against the allowlist either way: this playlist comes from the panel now,
    so whatever key it names, the panel vouched for.
    """
    if not 0 <= n < len(session.playlists):
        raise PreviewNotFound("Traccia inesistente")
    url = session.playlists[n]
    text = session.texts.get(n)
    if text is None:
        text = _fetch_text(url, session.referer)
    media, segments = _parse_media(url, text)
    first, last = _window(segments, start, minutes)

    def key_line(line: str) -> str:
        if 'URI="' not in line:
            return line
        head, rest = line.split('URI="', 1)
        key_uri, tail = rest.split('"', 1)
        key_url = urljoin(url, key_uri)
        if not _key_allowed(key_url):
            raise PreviewError("Chiave di cifratura su un host non consentito")
        if via == "direct":
            return f'{head}URI="{key_url}"{tail}'
        with session.lock:
            session.key_urls[n] = key_url
        return f'{head}URI="{base}/key/{n}"{tail}'

    # The sequence number moves with the cut: AES-128 without an explicit IV
    # takes it as the IV, so it must stay the segment's original one.
    out = media.header + [f"#EXT-X-MEDIA-SEQUENCE:{media.sequence + first}"]
    for i in range(first, last):
        s = segments[i]
        tags = s.tags
        if i == first and s.key and not any(t.startswith("#EXT-X-KEY") for t in tags):
            tags = [s.key] + tags          # the key in force, declared before the cut
        out += [key_line(t) if t.startswith("#EXT-X-KEY") else t for t in tags]
        out.append(s.url if via == "direct" else f"{base}/seg/{n}/{i}")
    out.append("#EXT-X-ENDLIST")
    with session.lock:
        session.segments[n] = [s.url for s in segments]
    return "\n".join(out) + "\n"


def fetch_key(session: PreviewSession, n: int) -> bytes:
    with session.lock:
        url = session.key_urls.get(n)
    if url is None:
        raise PreviewNotFound("Chiave sconosciuta")
    r = _session_http().get(url, headers=_headers(session.referer), timeout=15)
    if not r.ok or len(r.content) != 16:
        raise PreviewError(f"Chiave non disponibile: HTTP {r.status_code}")
    return r.content


def fetch_segment(session: PreviewSession, n: int, i: int) -> bytes:
    with session.lock:
        segments = session.segments.get(n) or []
    if not 0 <= i < len(segments):
        raise PreviewNotFound("Segmento sconosciuto")
    from app.core.m3u8 import RETRIABLE_SEGMENT_STATUS, segment_budget

    budget = segment_budget(max(1, int(get_settings().get("max_segment_workers", 16))))
    # The same process-wide ceiling every download segment holds: a preview is
    # one more consumer of the host's patience, not a second budget. It also
    # teaches the limiter the same way get_req_ts() does — no retry here,
    # hls.js owns that, and a failed fragment is just requested again.
    try:
        with budget:
            r = _session_http().get(segments[i], headers=_headers(session.referer), timeout=(10, 30))
    except requests.RequestException as e:
        budget.penalise()
        raise PreviewError(f"Segmento non disponibile: {type(e).__name__}") from e
    if r.ok:
        budget.reward()
        return r.content
    if r.status_code in RETRIABLE_SEGMENT_STATUS:
        budget.penalise()
    raise PreviewError(f"Segmento non disponibile: HTTP {r.status_code}")
