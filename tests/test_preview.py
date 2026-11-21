"""Preview: a session per title, playlists the browser can play, nothing named by the client.

The shapes below were read off a real vixcloud master and media playlist
(Nov 2026): video and audio are separate renditions, the key is a relative
``/storage/enc.key`` on the video host, segments live on a CDN host.
"""

import pytest

from app.auth.permissions import Permission
from app.core import preview
from tests.conftest import do_setup, make_user, session_for

MASTER_URL = "https://vixcloud.test/playlist/1?token=t&expires=9"

MASTER = """#EXTM3U
#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="audio",NAME="Italian",DEFAULT=YES,AUTOSELECT=YES,LANGUAGE="ita",URI="https://vixcloud.test/playlist/1?type=audio&rendition=ita"
#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="audio",NAME="English",DEFAULT=NO,AUTOSELECT=NO,LANGUAGE="eng",URI="https://vixcloud.test/playlist/1?type=audio&rendition=eng"
#EXT-X-MEDIA:TYPE=SUBTITLES,GROUP-ID="subs",NAME="English",LANGUAGE="eng",URI="https://vixcloud.test/playlist/1?type=subtitle&rendition=eng"
#EXT-X-STREAM-INF:BANDWIDTH=1080000,CODECS="avc1.64001f,mp4a.40.2",RESOLUTION=854x480,AUDIO="audio",SUBTITLES="subs"
https://vixcloud.test/playlist/1?type=video&rendition=480p
#EXT-X-STREAM-INF:BANDWIDTH=1800000,CODECS="avc1.64001f,mp4a.40.2",RESOLUTION=1280x720,AUDIO="audio",SUBTITLES="subs"
https://vixcloud.test/playlist/1?type=video&rendition=720p
"""

MEDIA = """#EXTM3U
#EXT-X-VERSION:3
#EXT-X-TARGETDURATION:8
#EXT-X-PLAYLIST-TYPE:VOD
#EXT-X-KEY:METHOD=AES-128,URI="/storage/enc.key",IV=0x43A6D967D5C17290D98322F5C8F6660B
#EXTINF:8.008,
https://cdn.example/hls/video/720p/0000.html?token=a
#EXTINF:8.008,
https://cdn.example/hls/video/720p/0001.html?token=a
#EXT-X-ENDLIST
"""


@pytest.fixture(autouse=True)
def _clean_sessions():
    preview.clear_sessions()
    yield
    preview.clear_sessions()


class _Resp:
    def __init__(self, status=200, text="", content=b""):
        self.status_code, self.text, self.content = status, text, content

    @property
    def ok(self):
        return 200 <= self.status_code < 300


class _Http:
    """Records every URL the panel fetches, and answers from a table."""

    def __init__(self, table):
        self.table, self.seen = table, []

    def get(self, url, **_):
        self.seen.append(url)
        for prefix, resp in self.table.items():
            if url.startswith(prefix):
                return resp
        return _Resp(404)


@pytest.fixture
def upstream(monkeypatch):
    http = _Http({
        MASTER_URL: _Resp(text=MASTER),
        "https://vixcloud.test/playlist/1?type=video&rendition=720p": _Resp(text=MEDIA),
        "https://vixcloud.test/playlist/1?type=audio": _Resp(text=MEDIA),
        "https://vixcloud.test/storage/enc.key": _Resp(content=b"k" * 16),
        "https://cdn.example/": _Resp(content=b"segment-bytes"),
    })
    monkeypatch.setattr(preview, "_session_http", lambda: http)
    monkeypatch.setattr(preview, "_resolve", lambda *a: (MASTER_URL, "https://vixcloud.test/embed/1"))
    return http


def _open(owner=1):
    return preview.open_session("movie", owner, "example.test", title_id=7)


# ── The rendition ────────────────────────────────────────────────────────────

def test_the_preview_plays_the_variant_a_download_would_take(upstream):
    session = _open()

    assert session.video["resolution"] == "1280x720"
    assert session.video["variants"] == [720, 480]
    master = preview.master_playlist(session, "direct", "/api/preview/x")
    # One variant only: hls.js would otherwise start wherever its bandwidth
    # estimate liked, and the picture judged would not be the one downloaded.
    assert master.count("#EXT-X-STREAM-INF") == 1
    assert session.playlists[0].endswith("rendition=720p")
    assert not any("rendition=480p" in u for u in session.playlists)


def test_audio_renditions_come_along_and_subtitles_do_not(upstream):
    master = preview.master_playlist(_open(), "direct", "/api/preview/x")

    assert master.count("TYPE=AUDIO") == 2
    assert 'LANGUAGE="ita"' in master and "DEFAULT=YES" in master
    assert "SUBTITLES" not in master


def test_direct_mode_names_the_host_and_panel_mode_names_only_the_panel(upstream):
    session = _open()

    direct = preview.master_playlist(session, "direct", "/api/preview/x")
    relayed = preview.master_playlist(session, "panel", "/api/preview/x")

    # The playlists are the panel's either way; what differs is who fetches
    # segments and key.
    assert "vixcloud" not in direct and "vixcloud" not in relayed
    assert "/api/preview/x/media/0.m3u8?via=direct" in direct
    assert "/api/preview/x/media/1.m3u8?via=panel" in relayed

    host = preview.media_playlist(session, 0, "/api/preview/x", "direct")
    assert "https://cdn.example/hls/video/720p/0000.html?token=a" in host
    assert 'URI="https://vixcloud.test/storage/enc.key"' in host
    assert "/api/preview/x/" not in host


def test_the_playlists_are_read_once_when_the_session_opens(upstream):
    session = _open()
    read = len(upstream.seen)
    # master + video + two audio, read at open
    assert read == 4
    assert session.duration == pytest.approx(16.016)
    assert session.summary()["duration"] == 16

    preview.media_playlist(session, 0, "/api/preview/x", "direct")
    preview.media_playlist(session, 2, "/api/preview/x", "panel")
    assert len(upstream.seen) == read


# ── The window ───────────────────────────────────────────────────────────────

LONG = "#EXTM3U\n#EXT-X-VERSION:3\n#EXT-X-TARGETDURATION:60\n#EXT-X-MEDIA-SEQUENCE:3\n" \
       '#EXT-X-KEY:METHOD=AES-128,URI="/storage/enc.key"\n' + "".join(
           f"#EXTINF:60.0,\nhttps://cdn.example/s/{i:04}.ts\n" for i in range(20)) + "#EXT-X-ENDLIST\n"


def test_a_window_is_the_segments_covering_it_and_ends(upstream):
    upstream.table["https://vixcloud.test/playlist/1?type=video&rendition=720p"] = _Resp(text=LONG)
    session = _open()
    assert session.duration == 1200

    text = preview.media_playlist(session, 0, "/api/preview/x", "panel", start=330, minutes=5)

    segs = [line for line in text.splitlines() if not line.startswith("#")]
    # 330 s falls in segment 5 (300-360); five minutes on is 630 s, inside 10.
    assert segs == [f"/api/preview/x/seg/0/{i}" for i in range(5, 11)]
    assert text.rstrip().endswith("#EXT-X-ENDLIST")
    # The key declared before the cut still applies, and the sequence keeps
    # each segment's number — without an explicit IV it is the IV.
    assert 'URI="/api/preview/x/key/0"' in text
    assert "#EXT-X-MEDIA-SEQUENCE:8" in text
    # Relayed indexes are the original ones: segment 5 is 0005.ts.
    assert preview.fetch_segment(session, 0, 5) == b"segment-bytes"
    assert upstream.seen[-1] == "https://cdn.example/s/0005.ts"


def test_a_window_past_the_end_is_the_last_segment_and_none_is_everything(upstream):
    upstream.table["https://vixcloud.test/playlist/1?type=video&rendition=720p"] = _Resp(text=LONG)
    session = _open()

    tail = preview.media_playlist(session, 0, "/x", "direct", start=99999, minutes=10)
    whole = preview.media_playlist(session, 0, "/x", "direct")

    assert [l for l in tail.splitlines() if not l.startswith("#")] == ["https://cdn.example/s/0019.ts"]
    assert len([l for l in whole.splitlines() if not l.startswith("#")]) == 20
    assert "#EXT-X-MEDIA-SEQUENCE:3" in whole


def test_a_master_with_no_variant_is_refused(upstream):
    upstream.table[MASTER_URL] = _Resp(text="#EXTM3U\n")
    with pytest.raises(preview.PreviewError):
        _open()


# ── Panel relay ──────────────────────────────────────────────────────────────

def test_relayed_media_playlist_points_every_address_at_the_panel(upstream):
    session = _open()
    text = preview.media_playlist(session, 0, "/api/preview/x")

    assert "cdn.example" not in text and "enc.key" not in text
    assert 'URI="/api/preview/x/key/0"' in text
    assert "IV=0x43A6D967D5C17290D98322F5C8F6660B" in text   # still hls.js's to decrypt
    assert "/api/preview/x/seg/0/0" in text and "/api/preview/x/seg/0/1" in text


def test_segments_and_key_are_fetched_from_what_the_session_read(upstream):
    session = _open()
    preview.media_playlist(session, 0, "/api/preview/x")

    assert preview.fetch_segment(session, 0, 1) == b"segment-bytes"
    assert upstream.seen[-1] == "https://cdn.example/hls/video/720p/0001.html?token=a"
    assert preview.fetch_key(session, 0) == b"k" * 16
    assert upstream.seen[-1] == "https://vixcloud.test/storage/enc.key"


def test_an_index_outside_the_playlist_fetches_nothing(upstream):
    session = _open()
    preview.media_playlist(session, 0, "/api/preview/x")
    before = len(upstream.seen)

    with pytest.raises(preview.PreviewNotFound):
        preview.fetch_segment(session, 0, 2)
    with pytest.raises(preview.PreviewNotFound):
        preview.fetch_segment(session, 1, 0)          # audio playlist never relayed
    with pytest.raises(preview.PreviewNotFound):
        preview.media_playlist(session, 9, "/api/preview/x")
    assert len(upstream.seen) == before


def test_a_key_on_a_host_outside_the_allowlist_is_refused(upstream):
    upstream.table["https://vixcloud.test/playlist/1?type=video&rendition=720p"] = _Resp(
        text=MEDIA.replace('URI="/storage/enc.key"', 'URI="https://evil.example/enc.key"'))
    session = _open()

    with pytest.raises(preview.PreviewError):
        preview.media_playlist(session, 0, "/api/preview/x")
    with pytest.raises(preview.PreviewNotFound):
        preview.fetch_key(session, 0)


def test_relayed_segments_hold_the_process_wide_budget(upstream, monkeypatch):
    from app.core import m3u8

    entered = []

    class Budget:
        def __enter__(self): entered.append(1)
        def __exit__(self, *a): pass
        def reward(self): entered.append("reward")
        def penalise(self): entered.append("penalise")

    monkeypatch.setattr(m3u8, "segment_budget", lambda size: Budget())
    session = _open()
    preview.media_playlist(session, 0, "/api/preview/x")
    preview.fetch_segment(session, 0, 0)

    assert entered == [1, "reward"]


# ── Sessions ─────────────────────────────────────────────────────────────────

def test_a_session_belongs_to_whoever_opened_it(upstream):
    session = _open(owner=1)

    assert preview.get_session(session.id, 1) is session
    with pytest.raises(preview.PreviewNotFound):
        preview.get_session(session.id, 2)


def test_an_expired_session_is_gone(upstream, monkeypatch):
    session = _open()
    monkeypatch.setattr(preview, "SESSION_TTL", -1)

    with pytest.raises(preview.PreviewNotFound):
        preview.get_session(session.id, 1)


def test_the_session_table_is_bounded(upstream, monkeypatch):
    monkeypatch.setattr(preview, "MAX_SESSIONS", 3)
    first = _open()
    for _ in range(3):
        _open()

    with pytest.raises(preview.PreviewNotFound):
        preview.get_session(first.id, 1)


# ── Routes ───────────────────────────────────────────────────────────────────

def _signed_in(client, admin_credentials, perms=Permission.REQUEST):
    do_setup(client, admin_credentials)
    client.cookies.clear()
    user = make_user("viewer", "jf-viewer", int(perms))
    return user, session_for(client, user.id)


def test_open_then_play_through_the_api(client, admin_credentials, upstream):
    _, csrf = _signed_in(client, admin_credentials)

    r = client.post("/api/preview", json={"kind": "movie", "id": 7}, headers={"X-CSRF-Token": csrf})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["video"]["resolution"] == "1280x720"
    assert [a["language"] for a in body["audio"]] == ["ita", "eng"]

    master = client.get(body["master"])
    assert master.status_code == 200
    assert master.headers["content-type"].startswith("application/vnd.apple.mpegurl")
    assert master.headers["cache-control"] == "no-store"

    relayed = client.get(body["master_via_panel"]).text
    media = client.get(f"/api/preview/{body['id']}/media/0.m3u8").text
    assert "/media/0.m3u8" in relayed and "/seg/0/0" in media
    assert body["duration"] == 16

    windowed = client.get(body["master"], params={"start": 8, "minutes": 10}).text
    assert "media/0.m3u8?via=direct&start=8&minutes=10" in windowed
    cut = client.get(f"/api/preview/{body['id']}/media/0.m3u8",
                     params={"via": "direct", "start": 9, "minutes": 10}).text
    assert [l for l in cut.splitlines() if not l.startswith("#")] == [
        "https://cdn.example/hls/video/720p/0001.html?token=a"]
    assert client.get(body["master"], params={"minutes": 61}).status_code == 422
    assert client.get(f"/api/preview/{body['id']}/seg/0/0").content == b"segment-bytes"
    assert client.get(f"/api/preview/{body['id']}/key/0").content == b"k" * 16


def test_episode_and_anime_need_an_episode_id(client, admin_credentials, upstream):
    _, csrf = _signed_in(client, admin_credentials)
    h = {"X-CSRF-Token": csrf}

    assert client.post("/api/preview", json={"kind": "episode", "id": 1}, headers=h).status_code == 422
    assert client.post("/api/preview", json={"kind": "anime"}, headers=h).status_code == 422
    # AnimeUnity addresses a video under its title: both ids, or nothing.
    assert client.post("/api/preview", json={"kind": "anime", "episode_id": 5}, headers=h).status_code == 422
    assert client.post("/api/preview", json={"kind": "anime", "id": 12, "episode_id": 5},
                       headers=h).status_code == 200


def test_an_anime_preview_resolves_the_video_under_its_title(monkeypatch):
    from app.core import animeunity

    seen = []
    monkeypatch.setattr(animeunity, "_get_embed_content",
                        lambda anime_id, video_id: seen.append((anime_id, video_id)) or ("s", "https://vixcloud.test/embed/9"))
    monkeypatch.setattr(preview, "_parse_content", lambda *a: ({}, {}))
    monkeypatch.setattr(preview, "_get_m3u8_url", lambda *a: MASTER_URL)

    assert preview._resolve("anime", 12, 345, "example.test") == (MASTER_URL, "https://vixcloud.test/embed/9")
    assert seen == [(12, 345)]


def test_another_users_session_is_not_found(client, admin_credentials, upstream):
    _, csrf = _signed_in(client, admin_credentials)
    sid = client.post("/api/preview", json={"kind": "movie", "id": 7},
                      headers={"X-CSRF-Token": csrf}).json()["id"]

    client.cookies.clear()
    other = make_user("other", "jf-other", int(Permission.REQUEST))
    session_for(client, other.id)

    assert client.get(f"/api/preview/{sid}/master.m3u8").status_code == 404


def test_a_source_failure_is_a_502_with_the_reason(client, admin_credentials, monkeypatch):
    _, csrf = _signed_in(client, admin_credentials)

    def boom(*a, **kw):
        raise RuntimeError("Cloudflare")
    monkeypatch.setattr(preview, "open_session", boom)

    r = client.post("/api/preview", json={"kind": "movie", "id": 7}, headers={"X-CSRF-Token": csrf})
    assert r.status_code == 502 and "Cloudflare" in r.json()["detail"]
