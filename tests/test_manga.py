"""MangaWorld: parsing, the chapter download, the domain recovery, the routes.

The HTML below is trimmed from the real pages (November 2026), keeping the
structure the parsers read: ``div.entry`` in the archive, ``.volume-element`` and
``a.chap`` on a title, ``img.page-image`` in the reader. The site rebuilt on
``www.mangaworld.me`` (21 Nov 2026) has its own fixtures at the end.
"""

import json
import os
import threading
import zipfile

import pytest

from app import config
from app.core import domain_recovery, manga_recovery, mangaworld
from app.progress import DownloadCancelledError
from tests.conftest import ALL, enable_open_mode, make_user, session_for

HOST = "www.mangaworld.mx"

SEARCH = """<html><head><meta property=og:site_name content=MangaWorld></head><body>
<div class="entry">
 <a class="thumb position-relative" href="https://www.mangaworld.mx/manga/1708/one-piece" title="One Piece">
  <img src="https://cdn.mangaworld.mx/mangas/op.jpg"></a>
 <div class="content">
  <p class="name m-0"><a class="manga-title" href="https://www.mangaworld.mx/manga/1708/one-piece">One Piece</a></p>
  <div class="genre"><span>Tipo:</span><a href="#">Manga</a></div>
  <div class="status"><span>Stato:</span><a href="#">In corso</a></div>
  <div class="author"><span>Autore:</span><a href="#">ODA Eiichiro</a></div>
  <div class="genres"><span>Generi:</span><a>Azione</a>, <a>Avventura</a></div>
  <div class="story"><span>Trama:</span> Rufy &amp; la ciurma.</div>
 </div>
</div>
<div class="entry"><a class="thumb" href="/not-a-manga"></a></div>
<script>["s0-17",4,{"totalPages":3,"page":1}]</script>
</body></html>"""

TITLE = """<html><head><meta property=og:site_name content=MangaWorld></head><body>
<div class="thumb"><img class="rounded" src="https://cdn.mangaworld.mx/mangas/op.jpg"></div>
<div class="info"><h1 class="name bigger">One Piece</h1>
 <div class="meta-data row">
  <div class="col-12"><span>Generi:</span><a>Azione</a><a>Avventura</a></div>
  <div class="col-12"><span>Autore:</span><a>ODA Eiichiro</a></div>
  <div class="col-12"><span>Tipo:</span><a>Manga</a></div>
  <div class="col-12"><span>Stato:</span><a>In corso</a></div>
  <div class="col-12"><span>Anno di uscita:</span><a>1997</a></div>
 </div>
</div>
<div id="noidungm">Monkey D. Rufy è un pirata.</div>
<div class="volume-element"><p class="volume-name d-inline"><i class="far fa-file-image mr-2" id="volume-image-1"
 data-volume-image="&lt;img src=https://cdn.mangaworld.mx/volumes/v2.jpg?1605911579144 class=&quot;img-fluid volume-thumb&quot; /&gt;"></i>Volume 2</p>
 <div class="volume-chapters">
  <div class="chapter"><a class="chap" href="https://www.mangaworld.mx/manga/1708/one-piece/read/000000000000000000000003">
   <span>Capitolo 10.5</span><i class="chap-date">02 Gennaio 2021</i></a></div>
  <div class="chapter"><a class="chap" href="https://www.mangaworld.mx/manga/1708/one-piece/read/000000000000000000000002">
   <span>Capitolo 10</span><i class="chap-date">01 Gennaio 2021</i></a></div>
 </div></div>
<div class="volume-element"><p class="volume-name">Volume 01</p>
 <div class="volume-chapters">
  <div class="chapter"><a class="chap" href="https://www.mangaworld.mx/manga/1708/one-piece/read/000000000000000000000001">
   <span>Capitolo 00</span><i class="chap-date">03 Novembre 2020</i></a></div>
 </div></div>
</body></html>"""

ONESHOT = """<html><body><div class="info"><h1 class="name">Nami VS Kalifa</h1></div>
<div class="chapter pl-2"><a class="chap" href="https://www.mangaworld.mx/manga/3294/nami-vs-kalifa/read/649af99e8e54383f7f49f1ff">
<span>Oneshot</span></a></div></body></html>"""


def _reader(srcs):
    imgs = "".join(f'<img class="page-image img-fluid" id="page-{i}" src="{s}">'
                   for i, s in enumerate(srcs))
    # A preload of page 1 and the cover: neither is a page.
    return f'<html><body><img src="{srcs[0]}"><img src="https://cdn.mangaworld.mx/mangas/x.jpg">{imgs}</body></html>'


class Resp:
    def __init__(self, text="", status=200, url=None, content=b"", headers=None):
        self.text = text
        self.status_code = status
        self.url = url or f"https://{HOST}/"
        self.content = content
        self.headers = headers or {}
        self.ok = status < 400

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")


@pytest.fixture(autouse=True)
def _fresh_state():
    mangaworld.clear_cache()
    manga_recovery.clear_pending()
    manga_recovery._last_check_at = None
    yield
    mangaworld.clear_cache()
    manga_recovery.clear_pending()
    manga_recovery._last_check_at = None


@pytest.fixture
def site(monkeypatch):
    """Serve the pages above by path, and record every request."""
    pages = {
        "/archive": SEARCH,
        "/manga/1708/one-piece/": TITLE,
        "/manga/3294/nami-vs-kalifa/": ONESHOT,
    }
    calls = []

    def fake_get(url, params=None, **kwargs):
        calls.append((url, params))
        path = url.split(HOST, 1)[-1]
        if "/read/" in path:
            return Resp(_reader([f"https://cdn.mangaworld.mx/chapters/x/{n}.png" for n in (1, 2, 3)]))
        if path in pages:
            return Resp(pages[path], url=url)
        return Resp("", status=404)

    monkeypatch.setattr(mangaworld.requests, "get", fake_get)
    monkeypatch.setattr(mangaworld, "_nudge_recovery", lambda: None)
    return calls


# ── Parsing ───────────────────────────────────────────────────────────────────

def test_search_reads_entries_and_the_page_count(site):
    result = mangaworld.search("one piece")
    assert result["total_pages"] == 3 and result["has_more"] is True
    [item] = result["results"]  # the entry with no manga link is skipped
    assert item["id"] == 1708 and item["slug"] == "one-piece"
    assert item["name"] == "One Piece" and item["kind"] == "Manga"
    assert item["status"] == "In corso" and item["genres"] == ["Azione", "Avventura"]
    # Entities decoded once, by the parser: no html.unescape on top.
    assert item["plot"] == "Rufy & la ciurma."
    assert site[0][1] == {"keyword": "one piece", "page": 1}


def test_the_title_lists_chapters_oldest_first_with_their_volume(site):
    manga = mangaworld.get_manga(1708, "one-piece")
    assert manga["name"] == "One Piece" and manga["year"] == "1997"
    assert manga["genres"] == ["Azione", "Avventura"] and manga["author"] == "ODA Eiichiro"
    assert [(c["number"], c["volume"]) for c in manga["chapters"]] == [
        ("00", 1), ("10", 2), ("10.5", 2)]


def test_a_chapter_without_a_number_keeps_its_label(site):
    [chapter] = mangaworld.get_manga(3294, "nami-vs-kalifa")["chapters"]
    assert chapter["number"] is None and chapter["volume"] is None
    assert mangaworld.chapter_filename("Nami VS Kalifa", chapter) == "Nami VS Kalifa - Oneshot.cbz"


def test_the_title_page_is_read_once_per_ttl(site):
    mangaworld.get_manga(1708, "one-piece")
    mangaworld.get_manga(1708, "one-piece")
    assert len([c for c in site if c[0].endswith("/one-piece/")]) == 1
    mangaworld.get_manga(1708, "one-piece", fresh=True)
    assert len([c for c in site if c[0].endswith("/one-piece/")]) == 2


@pytest.mark.parametrize("number,expected", [
    ("7", "Manga - Cap. 0007.cbz"), ("10.5", "Manga - Cap. 0010.5.cbz"),
    ("00", "Manga - Cap. 0000.cbz"), ("1198", "Manga - Cap. 1198.cbz"),
])
def test_chapter_files_sort_in_reading_order(number, expected):
    assert mangaworld.chapter_filename("Manga", {"id": "x", "number": number}) == expected


def test_a_title_cannot_escape_the_library():
    path = mangaworld.chapter_path("/lib", "../../etc", {"id": "x", "number": "1"})
    assert os.path.dirname(path) == os.path.join("/lib", "etc")


def test_reader_pages_come_in_order_without_preloads(site):
    pages = mangaworld.chapter_pages(1708, "one-piece", "0" * 24)
    assert [p.rsplit("/", 1)[1] for p in pages] == ["1.png", "2.png", "3.png"]


def test_a_page_on_a_foreign_host_is_refused(monkeypatch):
    monkeypatch.setattr(mangaworld.requests, "get",
                        lambda *a, **k: Resp(_reader(["https://evil.example/1.png"])))
    with pytest.raises(RuntimeError, match="host inatteso"):
        mangaworld.chapter_pages(1708, "one-piece", "0" * 24)


def test_an_unreachable_host_is_a_source_error_and_starts_recovery(monkeypatch):
    nudged = []

    def boom(*a, **k):
        raise mangaworld.requests.ConnectionError("down")

    monkeypatch.setattr(mangaworld.requests, "get", boom)
    monkeypatch.setattr(mangaworld, "_nudge_recovery", lambda: nudged.append(1))
    with pytest.raises(mangaworld.SourceUnavailable):
        mangaworld.search("x")
    assert nudged


# ── Download ──────────────────────────────────────────────────────────────────

class FakeSession:
    def __init__(self, fail=()):
        self.headers = {}
        self.fail = set(fail)

    def get(self, url, timeout=None):
        name = url.rsplit("/", 1)[1]
        if name in self.fail:
            return Resp(status=503)
        return Resp(content=b"img-" + name.encode(), headers={"content-type": "image/png"})

    def close(self):
        pass


class Bar:
    def __init__(self):
        self.n, self.phases = 0, []

    def update(self, n=1, bytes=0):
        self.n += n

    def emit_status(self, phase):
        self.phases.append(phase)


def test_a_chapter_becomes_a_cbz_with_comicinfo(site, monkeypatch, tmp_path):
    monkeypatch.setattr(mangaworld.requests, "Session", lambda: FakeSession())
    bar = Bar()
    out = mangaworld.download_chapter(
        1708, "one-piece", "000000000000000000000003",
        output_dir=str(tmp_path / "lib"), temp_dir=str(tmp_path / "tmp"),
        progress_factory=lambda total, phase: bar)

    assert out == str(tmp_path / "lib" / "One Piece" / "One Piece - Cap. 0010.5.cbz")
    with zipfile.ZipFile(out) as archive:
        names = archive.namelist()
        info = archive.read("ComicInfo.xml").decode()
    assert names == ["001.png", "002.png", "003.png", "ComicInfo.xml"]
    assert "<Number>10.5</Number>" in info and "<Volume>2</Volume>" in info
    assert "<Series>One Piece</Series>" in info and "<PageCount>3</PageCount>" in info
    assert bar.n == 3 and bar.phases == ["packing", "done"]
    assert not (tmp_path / "tmp").exists()
    # Nothing half-written left behind.
    assert os.listdir(tmp_path / "lib" / "One Piece") == ["One Piece - Cap. 0010.5.cbz"]


def test_a_missing_page_fails_the_chapter_and_writes_nothing(site, monkeypatch, tmp_path):
    monkeypatch.setattr(mangaworld.requests, "Session", lambda: FakeSession(fail={"2.png"}))
    monkeypatch.setattr(mangaworld, "PAGE_RETRIES", 1)
    with pytest.raises(RuntimeError, match="pagina non scaricata"):
        mangaworld.download_chapter(
            1708, "one-piece", "000000000000000000000001",
            output_dir=str(tmp_path / "lib"), temp_dir=str(tmp_path / "tmp"))
    assert not (tmp_path / "lib").exists()


def test_a_cancelled_chapter_stops(site, monkeypatch, tmp_path):
    monkeypatch.setattr(mangaworld.requests, "Session", lambda: FakeSession())
    cancel = threading.Event()
    cancel.set()
    with pytest.raises(DownloadCancelledError):
        mangaworld.download_chapter(
            1708, "one-piece", "000000000000000000000001",
            output_dir=str(tmp_path / "lib"), temp_dir=str(tmp_path / "tmp"),
            cancel_event=cancel)


# ── Domain recovery ───────────────────────────────────────────────────────────

LIVE = '<html><head><meta property="og:site_name" content="MangaWorld"></head></html>'


@pytest.fixture
def web(monkeypatch):
    """A small internet: host -> response, for requests made without redirects."""
    routes: dict[str, Resp] = {}

    def fake_get(url, **kwargs):
        assert kwargs.get("allow_redirects") is False, "recovery must never follow a redirect"
        host = url.split("//", 1)[1].split("/", 1)[0]
        return routes.get(host) or Resp(status=404)

    monkeypatch.setattr(manga_recovery.requests, "get", fake_get)
    monkeypatch.setattr(domain_recovery.socket, "getaddrinfo",
                        lambda *a, **k: [(2, 1, 6, "", ("93.184.216.34", 443))])
    monkeypatch.setattr(domain_recovery, "_announce", lambda *a, **k: None)
    return routes


def _moved(to):
    return Resp(status=301, headers={"location": f"https://{to}/"})


def _set_host(data_file, host):
    data = json.loads(data_file.read_text())
    data["mangaworld_domain"] = host
    data_file.write_text(json.dumps(data))


def test_a_dead_host_is_replaced_by_where_an_old_one_redirects(web, _configured_domain):
    _set_host(_configured_domain, "www.mangaworld.mx")
    web["www.mangaworld.ac"] = _moved("www.mangaworld.zz")
    web["www.mangaworld.zz"] = Resp(LIVE)

    result = manga_recovery.run_check()
    assert result["candidate"] == "www.mangaworld.zz"
    # Proposed, not written.
    assert manga_recovery.pending()["host"] == "www.mangaworld.zz"
    assert config.configured_mangaworld_host() == "www.mangaworld.mx"


def test_ad_redirects_and_parking_pages_are_refused(web, _configured_domain):
    web["www.mangaworld.bz"] = Resp(status=302, headers={"location": "https://adnetwork.com/click"})
    web["www.mangaworld.io"] = Resp(status=302, headers={"location": "https://ww38.mangaworld.fun/"})
    web["adnetwork.com"] = Resp(LIVE)
    web["ww38.mangaworld.fun"] = Resp(LIVE)

    result = manga_recovery.run_check()
    assert result["candidate"] is None
    reasons = {r["host"]: r["reason"] for r in result["rejected"]}
    assert "non riconosciuto" in reasons["adnetwork.com"]
    assert "secondo livello" in reasons["ww38.mangaworld.fun"]


def test_a_host_that_only_redirects_is_not_verified(web, _configured_domain):
    # A parked domain forwarding to the real site must not pass as the site.
    web["www.mangaworld.mx"] = _moved("www.mangaworld.zz")
    web["www.mangaworld.zz"] = _moved("www.mangaworld.yy")
    assert manga_recovery.verify("www.mangaworld.zz") is False


def test_a_working_host_is_left_alone(web, _configured_domain):
    web["www.mangaworld.mx"] = Resp(LIVE)
    result = manga_recovery.run_check()
    assert result["current_ok"] and result["candidate"] is None


def test_applying_remembers_the_host_left_behind(web, _configured_domain):
    _set_host(_configured_domain, "www.mangaworld.ac")
    web["www.mangaworld.mx"] = Resp(LIVE)
    manga_recovery.apply_candidate("www.mangaworld.mx")
    data = json.loads(_configured_domain.read_text())
    assert data["mangaworld_domain"] == "www.mangaworld.mx"
    assert data[manga_recovery.HISTORY_KEY] == ["www.mangaworld.ac"]
    # The rest of data.json survives.
    assert data["domain"] == "example.test"


def test_auto_apply_writes_the_host(web, _configured_domain):
    data = json.loads(_configured_domain.read_text())
    data["settings"] = {"domain_auto_apply": True}
    _configured_domain.write_text(json.dumps(data))
    web["www.mangaworld.ac"] = _moved("www.mangaworld.zz")
    web["www.mangaworld.zz"] = Resp(LIVE)

    assert manga_recovery.run_check()["applied"] is True
    assert config.configured_mangaworld_host() == "www.mangaworld.zz"


def test_the_throttle_holds_between_checks(web, _configured_domain):
    assert manga_recovery.run_check()["checked"] is True
    assert manga_recovery.run_check()["checked"] is False
    assert manga_recovery.run_check(force=True)["checked"] is True


# ── Routes ────────────────────────────────────────────────────────────────────

@pytest.fixture
def downloader(client):
    enable_open_mode()
    return client


def test_downloading_queues_one_job_per_chapter_as_one_batch(downloader, site, stub_jobs):
    r = downloader.post("/api/manga/download", json={
        "manga_id": 1708, "slug": "one-piece",
        "chapter_ids": ["000000000000000000000002", "000000000000000000000003"]})
    assert r.status_code == 202, r.text
    assert r.json()["count"] == 2
    names = [call[0] for call in stub_jobs]
    assert names == ["submit_manga_chapter"] * 2
    # The name comes from the source, never from the client.
    assert {call[1][2] for call in stub_jobs} == {"One Piece"}
    assert {call[2]["batch_kind"] for call in stub_jobs} == {"manga"}


def test_only_missing_skips_what_is_in_the_library(downloader, site, stub_jobs, tmp_path,
                                                   _configured_domain):
    data = json.loads(_configured_domain.read_text())
    data["libraries"] = [{"type": "manga", "path": str(tmp_path / "manga")}]
    _configured_domain.write_text(json.dumps(data))
    folder = tmp_path / "manga" / "One Piece"
    folder.mkdir(parents=True)
    (folder / "One Piece - Cap. 0000.cbz").write_bytes(b"")

    title = downloader.get("/api/manga/title/1708/one-piece").json()
    assert title["on_disk"] == ["000000000000000000000001"]

    r = downloader.post("/api/manga/download", json={
        "manga_id": 1708, "slug": "one-piece", "only_missing": True})
    assert r.status_code == 202, r.text
    assert r.json()["skipped"] == 1 and r.json()["count"] == 2


def test_a_bad_slug_never_reaches_the_source(downloader, site):
    assert downloader.get("/api/manga/title/1708/..%2F..%2Fadmin").status_code in (404, 422)
    assert downloader.post("/api/manga/download", json={
        "manga_id": 1, "slug": "../x"}).status_code == 422
    assert not site


def test_manga_needs_the_download_permission(client, site):
    from app.auth import permissions

    user = make_user("reader", "jf-reader", int(permissions.Permission.REQUEST))
    session_for(client, user.id)
    assert client.get("/api/manga/search?q=x").status_code == 403


def test_applying_the_manga_candidate_writes_the_servers_host(client, web, _configured_domain):
    user = make_user("boss", "jf-boss", ALL)
    csrf = session_for(client, user.id)
    web["www.mangaworld.zz"] = Resp(LIVE)
    manga_recovery._set_pending({"host": "www.mangaworld.zz", "found_at": 0})

    wrong = client.post("/api/manga/domain/candidate/apply", json={"domain": "evil.example"},
                        headers={"X-CSRF-Token": csrf})
    assert wrong.status_code == 409
    ok = client.post("/api/manga/domain/candidate/apply", json={"domain": "www.mangaworld.zz"},
                     headers={"X-CSRF-Token": csrf})
    assert ok.status_code == 200, ok.text
    assert config.configured_mangaworld_host() == "www.mangaworld.zz"
    assert manga_recovery.pending() is None


def test_a_manga_library_can_be_configured(client, tmp_path):
    user = make_user("boss", "jf-boss", ALL)
    csrf = session_for(client, user.id)
    r = client.put("/api/domain/libraries", headers={"X-CSRF-Token": csrf}, json={
        "libraries": [{"type": "manga", "path": str(tmp_path / "manga")}],
        "excluded_folders": []})
    assert r.status_code == 200, r.text
    bad = client.put("/api/domain/libraries", headers={"X-CSRF-Token": csrf}, json={
        "libraries": [{"type": "comics", "path": str(tmp_path)}], "excluded_folders": []})
    assert bad.status_code == 422


# ── Output format ─────────────────────────────────────────────────────────────

def _png(path, size=(4, 6), mode="RGBA"):
    from PIL import Image

    Image.new(mode, size, (200, 10, 10, 128) if mode == "RGBA" else (200, 10, 10)).save(path)


def _jpeg(path, size=(5, 3)):
    from PIL import Image

    Image.new("RGB", size, (10, 200, 10)).save(path, "JPEG")


def test_the_pdf_embeds_jpegs_untouched_and_has_a_valid_xref(tmp_path):
    from app.core.manga_pdf import write_pdf

    _jpeg(tmp_path / "1.jpg")
    _png(tmp_path / "2.png")
    target = tmp_path / "out.pdf"
    write_pdf(str(target), [str(tmp_path / "1.jpg"), str(tmp_path / "2.png")],
              {"Title": "Città — Capitolo 1", "Author": None})
    data = target.read_bytes()

    assert data.startswith(b"%PDF-1.4") and data.rstrip().endswith(b"%%EOF")
    # The JPEG's bytes are in the file as they were downloaded.
    assert (tmp_path / "1.jpg").read_bytes() in data
    assert b"/MediaBox [0 0 5 3]" in data and b"/MediaBox [0 0 4 6]" in data
    assert b"/Count 2" in data and b"/FlateDecode" in data
    # Every xref entry points at the object it names.
    xref = int(data.rsplit(b"startxref\n", 1)[1].split(b"\n")[0])
    lines = data[xref:].split(b"\n")
    count = int(lines[1].split()[1])
    for number in range(1, count):
        offset = int(lines[2 + number].split()[0])
        assert data[offset:].startswith(f"{number} 0 obj".encode())
    # A title outside ASCII survives, as UTF-16.
    assert "Città".encode("utf-16-be").hex().upper().encode() in data


@pytest.mark.parametrize("fmt", mangaworld.FORMATS)
def test_a_chapter_is_saved_in_the_format_asked(fmt, site, monkeypatch, tmp_path):
    def real_images(url, timeout=None):
        from io import BytesIO
        from PIL import Image

        buf = BytesIO()
        Image.new("RGB", (3, 3), (1, 2, 3)).save(buf, "PNG")
        return Resp(content=buf.getvalue(), headers={"content-type": "image/png"})

    session = FakeSession()
    session.get = real_images
    monkeypatch.setattr(mangaworld.requests, "Session", lambda: session)
    out = mangaworld.download_chapter(
        1708, "one-piece", "000000000000000000000002",
        output_dir=str(tmp_path / "lib"), temp_dir=str(tmp_path / "tmp"), fmt=fmt)
    assert out.endswith(f"One Piece - Cap. 0010.{fmt}")
    if fmt == "pdf":
        assert open(out, "rb").read(5) == b"%PDF-"
    else:
        assert "ComicInfo.xml" in zipfile.ZipFile(out).namelist()


def test_the_setting_decides_when_the_download_does_not(site, monkeypatch, tmp_path,
                                                         _configured_domain):
    data = json.loads(_configured_domain.read_text())
    data["settings"] = {"manga_format": "zip"}
    _configured_domain.write_text(json.dumps(data))
    monkeypatch.setattr(mangaworld.requests, "Session", lambda: FakeSession())
    out = mangaworld.download_chapter(
        1708, "one-piece", "000000000000000000000002",
        output_dir=str(tmp_path / "lib"), temp_dir=str(tmp_path / "tmp"))
    assert out.endswith(".zip")


def test_a_new_format_replaces_the_old_copy_and_both_count_as_present(site, monkeypatch, tmp_path):
    folder = tmp_path / "lib" / "One Piece"
    folder.mkdir(parents=True)
    (folder / "One Piece - Cap. 0010.cbz").write_bytes(b"old")
    (folder / "One Piece - Cap. 0000.pdf").write_bytes(b"other chapter")
    manga = mangaworld.get_manga(1708, "one-piece")
    assert set(mangaworld.chapters_on_disk(str(tmp_path / "lib"), manga)) == {
        "000000000000000000000001", "000000000000000000000002"}

    monkeypatch.setattr(mangaworld.requests, "Session", lambda: FakeSession())
    mangaworld.download_chapter(
        1708, "one-piece", "000000000000000000000002",
        output_dir=str(tmp_path / "lib"), temp_dir=str(tmp_path / "tmp"), fmt="zip")
    assert sorted(os.listdir(folder)) == ["One Piece - Cap. 0000.pdf", "One Piece - Cap. 0010.zip"]


def test_the_route_passes_the_format_and_refuses_an_unknown_one(downloader, site, stub_jobs):
    ok = downloader.post("/api/manga/download", json={
        "manga_id": 1708, "slug": "one-piece",
        "chapter_ids": ["000000000000000000000002"], "format": "pdf"})
    assert ok.status_code == 202, ok.text
    assert stub_jobs[0][2]["fmt"] == "pdf"
    assert downloader.post("/api/manga/download", json={
        "manga_id": 1708, "slug": "one-piece", "format": "epub"}).status_code == 422
    title = downloader.get("/api/manga/title/1708/one-piece").json()
    assert title["formats"] == list(mangaworld.FORMATS) and title["default_format"] == "cbz"


def test_the_settings_vocabulary_is_the_downloaders():
    import typing

    from app.routers.domain import SettingsUpdate

    annotation = SettingsUpdate.model_fields["manga_format"].annotation
    literal = next(a for a in typing.get_args(annotation) if typing.get_origin(a) is typing.Literal)
    assert typing.get_args(literal) == mangaworld.FORMATS
    assert config.SETTINGS_DEFAULTS["manga_format"] == mangaworld.FORMATS[0]
    group = SettingsUpdate.model_fields["manga_group"].annotation
    literal = next(a for a in typing.get_args(group) if typing.get_origin(a) is typing.Literal)
    assert typing.get_args(literal) == mangaworld.GROUPS
    assert config.SETTINGS_DEFAULTS["manga_group"] == mangaworld.GROUPS[0]


# ── A provider answering for the site ─────────────────────────────────────────

def test_a_certificate_failure_is_explained_and_names_the_issuer(monkeypatch):
    import ssl

    from app.core import network

    monkeypatch.setattr(network, "presented_issuer",
                        lambda host: "Wind Tre SpA — securityenforcementservice.windtre.it")
    failure = mangaworld.requests.exceptions.SSLError(
        ssl.SSLCertVerificationError(1, "[SSL: CERTIFICATE_VERIFY_FAILED] certificate verify failed"))
    message = network.explain(failure, "streamingcommunityz.boo")
    assert "Wind Tre SpA" in message and "provider" in message and "HTTPS_PROXY" in message


def test_setting_an_isp_blocked_domain_says_why(client, monkeypatch):
    import ssl

    from app.core import network, page

    def blocked(*a, **k):
        raise page.requests.exceptions.SSLError(
            ssl.SSLCertVerificationError(1, "CERTIFICATE_VERIFY_FAILED"))

    monkeypatch.setattr(page.requests, "get", blocked)
    monkeypatch.setattr(network, "presented_issuer", lambda host: None)
    user = make_user("boss", "jf-boss", ALL)
    csrf = session_for(client, user.id)
    r = client.put("/api/domain", json={"domain": "streamingcommunityz.boo"},
                   headers={"X-CSRF-Token": csrf})
    assert r.status_code == 400
    assert "provider" in r.json()["detail"]


# ── One book per volume ───────────────────────────────────────────────────────

def test_a_volume_is_one_book_in_reading_order_and_replaces_its_chapters(site, monkeypatch,
                                                                          tmp_path):
    folder = tmp_path / "lib" / "One Piece"
    folder.mkdir(parents=True)
    (folder / "One Piece - Cap. 0010.cbz").write_bytes(b"chapter file")
    (folder / "One Piece - Cap. 0000.cbz").write_bytes(b"volume 1, untouched")
    monkeypatch.setattr(mangaworld.requests, "Session", lambda: FakeSession())

    out = mangaworld.download_volume(1708, "one-piece", 2, output_dir=str(tmp_path / "lib"),
                                     temp_dir=str(tmp_path / "tmp"))
    assert out == str(folder / "One Piece - Vol. 002.cbz")
    with zipfile.ZipFile(out) as archive:
        names = archive.namelist()
        info = archive.read("ComicInfo.xml").decode()
    # Two chapters of three pages each, chapter by chapter.
    assert names[:6] == ["001-001.png", "001-002.png", "001-003.png",
                         "002-001.png", "002-002.png", "002-003.png"]
    assert "<Number>2</Number>" in info and "<Title>Volume 2</Title>" in info
    # The chapter files the volume now holds are gone; other volumes' are not.
    assert sorted(os.listdir(folder)) == ["One Piece - Cap. 0000.cbz", "One Piece - Vol. 002.cbz"]

    manga = mangaworld.get_manga(1708, "one-piece")
    assert set(mangaworld.chapters_on_disk(str(tmp_path / "lib"), manga)) == {
        "000000000000000000000001", "000000000000000000000002", "000000000000000000000003"}


def test_a_volume_counts_only_the_chapters_its_manifest_lists(site, monkeypatch, tmp_path):
    # Packed when volume 2 held only chapter 10: 10.5 came later, and is missing.
    monkeypatch.setattr(mangaworld.requests, "Session", lambda: FakeSession())
    manga = mangaworld.get_manga(1708, "one-piece")
    folder = tmp_path / "lib" / "One Piece"
    folder.mkdir(parents=True)
    for fmt in ("cbz", "pdf"):
        target = folder / f"One Piece - Vol. 002.{fmt}"
        _png(tmp_path / "p.png", mode="RGB")
        mangaworld._pack(fmt, str(target), str(tmp_path), ["p.png"], manga,
                         {"label": "Volume 2", "number": "2", "volume": 2},
                         ["000000000000000000000002"])
        assert mangaworld._manifest(str(target)) == {"000000000000000000000002"}
        assert mangaworld.chapters_on_disk(str(tmp_path / "lib"), manga) == [
            "000000000000000000000002"]
        target.unlink()


def test_volume_mode_queues_each_touched_volume_once(downloader, site, stub_jobs):
    r = downloader.post("/api/manga/download", json={
        "manga_id": 1708, "slug": "one-piece", "group": "volume",
        "chapter_ids": ["000000000000000000000002", "000000000000000000000003"]})
    assert r.status_code == 202, r.text
    assert r.json()["volumes"] == 1 and r.json()["chapters"] == 0
    [(name, args, kwargs)] = stub_jobs
    assert name == "submit_manga_volume" and args[3] == 2
    assert kwargs["batch_kind"] == "manga_volumes"


def test_a_chapter_outside_any_volume_stays_a_chapter_in_volume_mode(downloader, site, stub_jobs):
    r = downloader.post("/api/manga/download", json={
        "manga_id": 3294, "slug": "nami-vs-kalifa", "group": "volume"})
    assert r.status_code == 202, r.text
    assert [c[0] for c in stub_jobs] == ["submit_manga_chapter"]


# ── The start view ────────────────────────────────────────────────────────────

HOME = """<html><body>
<div class="col-12"><h3>Capitoli di tendenza</h3><div class="row">
 <div class="entry vertical"><a class="thumb" href="https://www.mangaworld.mx/manga/1953/tower-of-god" title="Tower of God">
  <img src="https://cdn.mangaworld.mx/a.jpg"><div class="chapter">Capitolo 153</div></a>
  <p class="name"><a class="manga-title" href="https://www.mangaworld.mx/manga/1953/tower-of-god">Tower of God</a></p></div>
 <div class="entry vertical"><a class="thumb" href="https://www.mangaworld.mx/manga/1708/one-piece" title="One Piece"><img src="https://cdn.mangaworld.mx/b.jpg"></a></div>
 <div class="entry vertical"><a class="thumb" href="https://www.mangaworld.mx/manga/2278/berserk" title="Berserk"><img src="https://cdn.mangaworld.mx/c.jpg"></a>
  <a href="https://www.mangaworld.mx/manga/2278/berserk/read/000000000000000000000009">Leggi</a></div>
</div></div>
<div class="col-12"><h3>Manga del mese</h3>
 <div class="short"><div class="indi">1</div><p class="name">One Piece</p><a class="chap" href="https://www.mangaworld.mx/manga/1708/one-piece" title="One Piece">Leggi!</a></div>
 <div class="short"><div class="indi">2</div><a class="chap" href="https://www.mangaworld.mx/manga/2278/berserk" title="Berserk">Leggi!</a></div>
 <div class="short"><div class="indi">3</div><a class="chap" href="https://www.mangaworld.mx/manga/1953/tower-of-god" title="Tower of God">Leggi!</a></div>
</div>
</body></html>"""


def test_the_front_page_sections_become_shelves(monkeypatch):
    monkeypatch.setattr(mangaworld, "_fetch", lambda path, params=None: HOME)
    shelves = {s["key"]: s for s in mangaworld.home_shelves()}
    assert set(shelves) == {"trending", "monthly"}
    trending = shelves["trending"]["items"]
    assert [i["id"] for i in trending] == [1953, 1708, 2278]  # the /read/ link adds nothing
    assert trending[0]["note"] == "Capitolo 153" and trending[0]["poster"].endswith("a.jpg")
    assert [(i["name"], i.get("rank")) for i in shelves["monthly"]["items"]] == [
        ("One Piece", 1), ("Berserk", 2), ("Tower of God", 3)]


def test_the_home_route_serves_the_shelves_and_survives_a_dead_source(downloader, monkeypatch):
    from app.core import home

    home.clear_cache()
    monkeypatch.setattr(mangaworld, "_fetch", lambda path, params=None: HOME)
    assert len(downloader.get("/api/manga/home").json()["shelves"]) == 2
    home.clear_cache()

    def down(*a, **k):
        raise mangaworld.SourceUnavailable("down")

    monkeypatch.setattr(mangaworld, "_fetch", down)
    r = downloader.get("/api/manga/home")
    assert r.status_code == 200 and r.json()["shelves"] == []
    home.clear_cache()


# ── The site rebuilt in November 2026 ─────────────────────────────────────────
#
# Trimmed from the real pages of www.mangaworld.me (21 Nov 2026). The old
# markup above is still parsed, so a rollback of the site costs nothing.

NEW_SEARCH = """<html><body><div class="wrap page">
<article class="card archive-card">
 <a class="card-cover" href="https://www.mangaworld.me/manga/941/hagane-no-renkinjutsushi" title="Fullmetal Alchemist">
  <img alt="Fullmetal Alchemist" src="https://cdn.mangaworld.me/mangas/fma.jpg"></a>
 <div class="card-body"><div class="card-tags"><a class="tag" href="#">Manga</a><a class="status" href="#">Finito</a></div>
 <h3 class="card-title"><a href="https://www.mangaworld.me/manga/941/hagane-no-renkinjutsushi">Fullmetal Alchemist</a></h3>
 <dl class="fact-list"><div><dt>Autore:</dt><dd><a href="#">ARAKAWA Hiromu</a></dd></div>
  <div><dt>Generi:</dt><dd><a href="#">Azione</a>, <a href="#">Avventura</a></dd></div></dl>
 <p class="archive-plot">Due fratelli alchimisti.</p></div>
</article>
<nav class="pager" aria-label="Paginazione archivio">
 <a class="pg" href="/archive?keyword=f">1</a><a class="pg" href="/archive?keyword=f&page=2">2</a>
 <span class="pg-hide-xs"><a class="pg" href="/archive?keyword=f&page=13">13</a></span>
 <a class="pg pg-step" href="/archive?keyword=f&page=2">Successiva</a></nav>
</div></body></html>"""

NEW_TITLE = """<html><body><main>
<section class="manga-hero"><div class="wrap manga-hero-inner">
 <div class="manga-cover"><img alt="x" src="https://cdn.mangaworld.me/mangas/fma.jpg"></div>
 <div class="manga-info">
  <h1 class="manga-title display">Fullmetal Alchemist</h1>
  <ul class="hero-chips"><li><a href="#">Azione</a></li><li><a href="#">Fantasy</a></li></ul>
  <dl class="fact-list manga-facts">
   <div><dt>Autore:</dt><dd><a href="#">ARAKAWA Hiromu</a></dd></div>
   <div><dt>Tipo:</dt><dd><a href="#">Manga</a></dd></div>
   <div><dt>Stato:</dt><dd><a href="#">Finito</a></dd></div>
   <div><dt>Anno di uscita:</dt><dd><a href="#">2001</a></dd></div></dl>
 </div></div></section>
<p class="manga-plot">Due fratelli alchimisti.</p>
<nav class="dr-nav"><a href="https://www.mangaworld.me/archive?genre=azione">Azione</a></nav>
<ul class="ch-list"><li class="ch-row"><a class="ch" href="https://www.mangaworld.me/manga/941/hagane-no-renkinjutsushi/read/00000000000000000000000c">
 <span class="ch-label"><span class="ch-name">Capitolo 109</span></span><span class="ch-date">22 Novembre 2026</span></a></li></ul>
<div class="volume-list" data-chapters-list="">
 <div class="volume"><div class="volume-row"><button class="volume-head"><span class="volume-name">Volume 02</span></button></div>
  <ul class="ch-list volume-chapters">
   <li class="ch-row"><a class="ch" href="https://www.mangaworld.me/manga/941/hagane-no-renkinjutsushi/read/00000000000000000000000b">
    <span class="ch-label"><span class="ch-name">Capitolo 108.5</span></span><span class="ch-date">06 Ottobre 2020</span></a>
    <button class="ch-read" aria-label="Capitolo 108.5 letto"></button></li></ul></div>
 <div class="volume"><div class="volume-row"><button class="volume-head"><img alt="" data-cover="https://cdn.mangaworld.me/volumes/v1.jpg?1601941915710" src="/thumbs/card/volumes/v1.jpg" width="30"><span class="volume-name">Volume 01</span></button></div>
  <ul class="ch-list volume-chapters">
   <li class="ch-row"><a class="ch" href="https://www.mangaworld.me/manga/941/hagane-no-renkinjutsushi/read/00000000000000000000000a">
    <span class="ch-label"><span class="ch-name">Capitolo 01</span></span><span class="ch-date">06 Ottobre 2020</span></a></li></ul></div>
</div></main></body></html>"""

NEW_READER = """<html><body>
<img src="https://cdn.mangaworld.me/mangas/fma.jpg">
<img class="reader-page" data-reader-image src="https://cdn.mangaworld.me/chapters/fma/c/1.jpg">
<img class="reader-page" data-reader-image src="https://cdn.mangaworld.me/chapters/fma/c/2.jpg">
<img class="reader-page" data-reader-image src="https://cdn.mangaworld.me/chapters/fma/c/10.jpg">
</body></html>"""

NEW_HOME = """<html><body>
<section><h2>Capitoli di tendenza</h2><div class="slides">
 <article class="slide"><h3 class="slide-title display"><a href="https://www.mangaworld.me/manga/1708/one-piece">One Piece</a></h3>
  <p class="slide-chapter"><span class="bar"></span>Capitolo 1199</p></article>
 <article class="slide"><h3 class="slide-title display"><a href="https://www.mangaworld.me/manga/2278/berserk">Berserk</a></h3></article>
 <article class="slide"><h3 class="slide-title display"><a href="https://www.mangaworld.me/manga/941/hagane-no-renkinjutsushi">Fullmetal Alchemist</a></h3></article>
</div></section>
<section><h2>Manga del giorno <button>Più letti</button></h2><ol>
 <li><a class="top-item" href="https://www.mangaworld.me/manga/1708/one-piece"><span class="top-rank display">1</span>
  <span class="sr-only">Posizione 1: </span><span class="top-cover"><img alt="One Piece" src="https://cdn.mangaworld.me/mangas/op.jpg"></span>
  <span><span class="top-name">One Piece</span><span class="top-meta">Manga</span><span class="top-views"><strong>48,7 mila</strong> letture</span></span></a></li>
 <li><a class="top-item" href="https://www.mangaworld.me/manga/2278/berserk"><span class="top-rank display">2</span><span class="top-name">Berserk</span></a></li>
 <li><a class="top-item" href="https://www.mangaworld.me/manga/941/hagane-no-renkinjutsushi"><span class="top-rank display">3</span><span class="top-name">Fullmetal Alchemist</span></a></li>
</ol></section>
<section><h2>Ultimi capitoli aggiunti</h2><div class="grid">
 <article class="card"><a class="card-cover" href="https://www.mangaworld.me/manga/4910/cultivator"><img alt="Cultivator" src="https://cdn.mangaworld.me/mangas/c.jpg"></a>
  <h3 class="card-title"><a href="https://www.mangaworld.me/manga/4910/cultivator">Cultivator</a></h3>
  <ul class="ch-list"><li><a class="ch" href="https://www.mangaworld.me/manga/4910/cultivator/read/00000000000000000000000d?style=list">
   <span class="ch-label"><span class="ch-name"><span class="ch-long">Capitolo</span><span class="ch-short">Cap.</span> 18</span></span></a></li></ul></article>
 <article class="card"><a class="card-cover" href="https://www.mangaworld.me/manga/1/a"><img alt="A" src="/thumbs/card/a.jpg"></a></article>
 <article class="card"><a class="card-cover" href="https://www.mangaworld.me/manga/2/b"><img alt="B" src="https://cdn.mangaworld.me/mangas/b.jpg"></a></article>
</div></section>
</body></html>"""


@pytest.fixture
def rebuilt(monkeypatch):
    pages = {"/archive": NEW_SEARCH, "/manga/941/hagane-no-renkinjutsushi/": NEW_TITLE, "/": NEW_HOME}

    def fetch(path, params=None):
        return NEW_READER if "/read/" in path else pages[path]

    monkeypatch.setattr(mangaworld, "_fetch", fetch)
    monkeypatch.setattr(mangaworld, "host", lambda: "www.mangaworld.me")


def test_rebuilt_search_reads_cards_and_the_pager(rebuilt):
    result = mangaworld.search("fullmetal")
    assert result["total_pages"] == 13 and result["has_more"] is True
    [fma] = result["results"]
    assert (fma["id"], fma["slug"], fma["name"]) == (941, "hagane-no-renkinjutsushi", "Fullmetal Alchemist")
    assert fma["author"] == "ARAKAWA Hiromu" and fma["genres"] == ["Azione", "Avventura"]
    assert (fma["kind"], fma["status"]) == ("Manga", "Finito")
    assert fma["poster"].endswith("fma.jpg") and fma["plot"] == "Due fratelli alchimisti."


def test_rebuilt_title_page_reads_facts_and_volumes(rebuilt):
    t = mangaworld.get_manga(941, "hagane-no-renkinjutsushi")
    assert t["name"] == "Fullmetal Alchemist" and t["year"] == "2001"
    assert (t["author"], t["kind"], t["status"]) == ("ARAKAWA Hiromu", "Manga", "Finito")
    # The hero's chips, not the site menu's genre list.
    assert t["genres"] == ["Azione", "Fantasy"]
    assert t["plot"] == "Due fratelli alchimisti."
    # Oldest first; the chapter not yet in a volume is kept, as the newest.
    assert [(c["number"], c["volume"]) for c in t["chapters"]] == [("01", 1), ("108.5", 2), ("109", None)]
    assert t["chapters"][1]["date"] == "06 Ottobre 2020"


def test_rebuilt_reader_pages_are_in_document_order(rebuilt):
    pages = mangaworld.chapter_pages(941, "hagane-no-renkinjutsushi", "00000000000000000000000a")
    assert [p.rsplit("/", 1)[1] for p in pages] == ["1.jpg", "2.jpg", "10.jpg"]


def test_rebuilt_front_page_sections_become_shelves(rebuilt):
    shelves = {s["key"]: s for s in mangaworld.home_shelves()}
    assert set(shelves) == {"trending", "monthly", "latest"}
    assert shelves["trending"]["items"][0]["note"] == "Capitolo 1199"
    # A ranked row is named by its name, not its "Posizione 1: … letture" text.
    assert [(i["name"], i.get("rank")) for i in shelves["monthly"]["items"]] == [
        ("One Piece", 1), ("Berserk", 2), ("Fullmetal Alchemist", 3)]
    latest = shelves["latest"]["items"]
    assert latest[0]["note"] == "Capitolo 18"       # the long label, not "CapitoloCap."
    assert latest[1]["poster"] is None              # a site-relative thumbnail is not a URL


# ── Covers beside the books ───────────────────────────────────────────────────
#
# The contract is the reader's (SenpaiReader, and Kavita/Jellyfin likewise):
# ``cover.jpg`` in the series folder, ``<book stem>.jpg`` beside a CBZ/ZIP,
# JPEG or PNG only, dot-prefixed files ignored.

def _image_bytes(fmt):
    import io

    from PIL import Image

    out = io.BytesIO()
    Image.new("RGB", (4, 6), (10, 20, 200)).save(out, fmt)
    return out.getvalue()


class CoverSession(FakeSession):
    """Pages as FakeSession; covers (``/mangas/``, ``/volumes/``) as real images,
    or whatever ``covers`` says for that URL: bytes, or an exception to raise."""

    def __init__(self, covers=None, fmt="JPEG", log=None):
        super().__init__()
        self.covers, self.fmt, self.log = covers or {}, fmt, log if log is not None else []

    def get(self, url, timeout=None):
        if "/mangas/" not in url and "/volumes/" not in url:
            return super().get(url, timeout)
        self.log.append(url)
        found = self.covers.get(url, _image_bytes(self.fmt))
        if isinstance(found, Exception):
            raise found
        return Resp(content=found, headers={"content-type": "image/jpeg"})


def test_the_title_page_gives_each_volume_its_cover(site):
    # Old site: the hover markup in data-volume-image. Volume 1 has none here
    # (on the real pages, the newest volume): simply absent.
    old = mangaworld.get_manga(1708, "one-piece")
    assert old["volume_covers"] == {2: "https://cdn.mangaworld.mx/volumes/v2.jpg?1605911579144"}


def test_the_rebuilt_title_page_gives_each_volume_its_cover(rebuilt):
    # data-cover, not the site-relative thumbnail in src.
    new = mangaworld.get_manga(941, "hagane-no-renkinjutsushi")
    assert new["volume_covers"] == {1: "https://cdn.mangaworld.me/volumes/v1.jpg?1601941915710"}


def test_the_poster_becomes_the_series_cover(site, monkeypatch, tmp_path):
    # Chapter 0 is in volume 1, which has no cover on the source: the poster only.
    monkeypatch.setattr(mangaworld.requests, "Session", lambda: CoverSession())
    mangaworld.download_chapter(1708, "one-piece", "000000000000000000000001",
                                output_dir=str(tmp_path / "lib"), temp_dir=str(tmp_path / "tmp"))
    folder = tmp_path / "lib" / "One Piece"
    assert sorted(os.listdir(folder)) == ["One Piece - Cap. 0000.cbz", "cover.jpg"]
    assert (folder / "cover.jpg").read_bytes() == _image_bytes("JPEG")


@pytest.mark.parametrize("mine", ["cover.jpg", "Folder.PNG", "copertina.jpeg"])
def test_a_cover_already_there_is_never_replaced(mine, site, monkeypatch, tmp_path):
    folder = tmp_path / "lib" / "One Piece"
    folder.mkdir(parents=True)
    (folder / mine).write_bytes(b"chosen by hand")
    fetched = []
    monkeypatch.setattr(mangaworld.requests, "Session", lambda: CoverSession(log=fetched))
    mangaworld.download_chapter(1708, "one-piece", "000000000000000000000001",
                                output_dir=str(tmp_path / "lib"), temp_dir=str(tmp_path / "tmp"))
    assert (folder / mine).read_bytes() == b"chosen by hand"
    assert sorted(os.listdir(folder)) == sorted([mine, "One Piece - Cap. 0000.cbz"])
    assert fetched == []        # not even downloaded


def test_a_volume_gets_its_cover_beside_it_before_it_lands(site, monkeypatch, tmp_path):
    folder = tmp_path / "lib" / "One Piece"
    folder.mkdir(parents=True)
    (folder / "One Piece - Cap. 0010.cbz").write_bytes(b"chapter file")
    monkeypatch.setattr(mangaworld.requests, "Session", lambda: CoverSession())
    sidecar = folder / "One Piece - Vol. 002.jpg"
    write_book = mangaworld._write_book

    def checked(destination, *args, **kwargs):
        # The reader rescans when the book appears: the cover must be there first.
        assert sidecar.is_file() and (folder / "cover.jpg").is_file()
        return write_book(destination, *args, **kwargs)

    monkeypatch.setattr(mangaworld, "_write_book", checked)
    mangaworld.download_volume(1708, "one-piece", 2, output_dir=str(tmp_path / "lib"),
                               temp_dir=str(tmp_path / "tmp"))
    # The chapter file the volume replaced is gone; the volume's cover is not.
    assert sorted(os.listdir(folder)) == [
        "One Piece - Vol. 002.cbz", "One Piece - Vol. 002.jpg", "cover.jpg"]
    assert sidecar.read_bytes() == _image_bytes("JPEG")


def test_a_volume_without_a_cover_or_filed_as_pdf_gets_no_sidecar(site, monkeypatch, tmp_path):
    monkeypatch.setattr(mangaworld.requests, "Session", lambda: CoverSession())
    lib = tmp_path / "lib"
    # Volume 1 has no cover on the source.
    mangaworld.download_volume(1708, "one-piece", 1, output_dir=str(lib),
                               temp_dir=str(tmp_path / "tmp"))
    # A PDF reader takes the cover from the PDF: no sidecar, the series cover
    # still. Real PNG pages here, since the PDF writer reads them.
    _png(tmp_path / "p.png", mode="RGB")

    class PngPages(CoverSession):
        def get(self, url, timeout=None):
            if "/chapters/" in url:
                return Resp(content=(tmp_path / "p.png").read_bytes(),
                            headers={"content-type": "image/png"})
            return super().get(url, timeout)

    monkeypatch.setattr(mangaworld.requests, "Session", lambda: PngPages())
    mangaworld.download_volume(1708, "one-piece", 2, output_dir=str(lib),
                               temp_dir=str(tmp_path / "tmp"), fmt="pdf")
    assert sorted(os.listdir(lib / "One Piece")) == [
        "One Piece - Vol. 001.cbz", "One Piece - Vol. 002.pdf", "cover.jpg"]


@pytest.mark.parametrize("failure", [
    mangaworld.requests.ConnectionError("down"), b"<html>not an image</html>"])
def test_a_cover_that_fails_never_fails_the_book(failure, site, monkeypatch, tmp_path, caplog):
    covers = {"https://cdn.mangaworld.mx/mangas/op.jpg": failure,
              "https://cdn.mangaworld.mx/volumes/v2.jpg?1605911579144": failure}
    monkeypatch.setattr(mangaworld.requests, "Session", lambda: CoverSession(covers=covers))
    with caplog.at_level("WARNING", logger=mangaworld.__name__):
        out = mangaworld.download_volume(1708, "one-piece", 2, output_dir=str(tmp_path / "lib"),
                                         temp_dir=str(tmp_path / "tmp"))
    assert os.path.isfile(out)
    # No cover, and no half-written one: nothing dot-prefixed left behind.
    assert os.listdir(tmp_path / "lib" / "One Piece") == ["One Piece - Vol. 002.cbz"]
    assert sum("Cover not saved" in r.message for r in caplog.records) == 2


def test_a_webp_cover_is_converted_to_jpeg(site, monkeypatch, tmp_path):
    monkeypatch.setattr(mangaworld.requests, "Session", lambda: CoverSession(fmt="WEBP"))
    mangaworld.download_volume(1708, "one-piece", 2, output_dir=str(tmp_path / "lib"),
                               temp_dir=str(tmp_path / "tmp"))
    folder = tmp_path / "lib" / "One Piece"
    for name in ("cover.jpg", "One Piece - Vol. 002.jpg"):
        assert (folder / name).read_bytes()[:3] == b"\xff\xd8\xff"


def test_a_cover_on_a_foreign_host_is_refused(site, monkeypatch, tmp_path, caplog):
    manga = dict(mangaworld.get_manga(1708, "one-piece"), poster="https://evil.example/p.jpg")
    monkeypatch.setattr(mangaworld, "get_manga", lambda *a, **k: manga)
    fetched = []
    monkeypatch.setattr(mangaworld.requests, "Session", lambda: CoverSession(log=fetched))
    with caplog.at_level("WARNING", logger=mangaworld.__name__):
        mangaworld.download_chapter(1708, "one-piece", "000000000000000000000001",
                                    output_dir=str(tmp_path / "lib"), temp_dir=str(tmp_path / "tmp"))
    assert fetched == [] and "evil.example" in caplog.text
    assert not (tmp_path / "lib" / "One Piece" / "cover.jpg").exists()


def test_a_title_cannot_put_its_cover_outside_the_library(site, monkeypatch, tmp_path):
    manga = dict(mangaworld.get_manga(1708, "one-piece"), name="../../escape")
    monkeypatch.setattr(mangaworld, "get_manga", lambda *a, **k: manga)
    monkeypatch.setattr(mangaworld.requests, "Session", lambda: CoverSession())
    lib = tmp_path / "deep" / "lib"
    mangaworld.download_volume(1708, "one-piece", 2, output_dir=str(lib),
                               temp_dir=str(tmp_path / "tmp"))
    assert sorted(os.listdir(lib / "escape")) == [
        "cover.jpg", "escape - Vol. 002.cbz", "escape - Vol. 002.jpg"]
    assert os.listdir(tmp_path / "deep") == ["lib"]       # nothing beside the library


# ── Volume covers in chapter mode, and completing an old download ─────────────

VOL3 = "https://cdn.mangaworld.mx/volumes/v3.jpg?1"


def _in_volume_3(monkeypatch, cover=VOL3):
    """One Piece as the fixture has it, with chapters 10 and 10.5 in volume 3
    and that volume's cover (or none)."""
    base = mangaworld.get_manga(1708, "one-piece")
    manga = dict(base, volume_covers={3: cover} if cover else {}, chapters=[
        dict(c, volume=3) if c["volume"] == 2 else c for c in base["chapters"]])
    monkeypatch.setattr(mangaworld, "get_manga", lambda *a, **k: manga)
    return manga


def _chapter(chapter_id, tmp_path, **kwargs):
    return mangaworld.download_chapter(1708, "one-piece", chapter_id,
                                       output_dir=str(tmp_path / "lib"),
                                       temp_dir=str(tmp_path / "tmp"), **kwargs)


def test_a_chapter_saves_its_volumes_cover_once(site, monkeypatch, tmp_path):
    _in_volume_3(monkeypatch)
    fetched = []
    monkeypatch.setattr(mangaworld.requests, "Session", lambda: CoverSession(log=fetched))
    folder = tmp_path / "lib" / "One Piece"
    sidecar = folder / "One Piece - Vol. 003.jpg"
    write_book = mangaworld._write_book

    def checked(destination, *args, **kwargs):
        assert sidecar.is_file()       # before the chapter lands, as for a volume
        return write_book(destination, *args, **kwargs)

    monkeypatch.setattr(mangaworld, "_write_book", checked)
    _chapter("000000000000000000000002", tmp_path)
    assert sorted(os.listdir(folder)) == [
        "One Piece - Cap. 0010.cbz", "One Piece - Vol. 003.jpg", "cover.jpg"]
    assert fetched.count(VOL3) == 1
    # The second chapter of the same volume finds it there and fetches nothing.
    _chapter("000000000000000000000003", tmp_path)
    assert fetched.count(VOL3) == 1 and len(fetched) == 2
    assert sorted(os.listdir(folder)) == [
        "One Piece - Cap. 0010.5.cbz", "One Piece - Cap. 0010.cbz",
        "One Piece - Vol. 003.jpg", "cover.jpg"]


def test_chapters_of_one_volume_side_by_side_fetch_its_cover_once(site, monkeypatch, tmp_path):
    manga = _in_volume_3(monkeypatch)
    started, release, fetched = threading.Event(), threading.Event(), []

    class SlowCover(CoverSession):
        def get(self, url, timeout=None):
            if url == VOL3:
                started.set()
                release.wait(5)
            return super().get(url, timeout)

    monkeypatch.setattr(mangaworld.requests, "Session", lambda: SlowCover(log=fetched))
    folder = str(tmp_path / "lib" / "One Piece")
    first = threading.Thread(target=mangaworld._save_covers, args=(manga, folder, [3]))
    first.start()
    assert started.wait(5)
    # The first job is mid-fetch: the second sees it claimed and moves on.
    assert mangaworld._save_covers(manga, folder, [3]) == []
    release.set()
    first.join(5)
    assert fetched.count(VOL3) == 1
    assert os.path.isfile(os.path.join(folder, "One Piece - Vol. 003.jpg"))


def test_a_chapter_in_no_volume_saves_no_volume_image(site, monkeypatch, tmp_path):
    monkeypatch.setattr(mangaworld.requests, "Session", lambda: CoverSession())
    out = mangaworld.download_chapter(3294, "nami-vs-kalifa", "649af99e8e54383f7f49f1ff",
                                      output_dir=str(tmp_path / "lib"),
                                      temp_dir=str(tmp_path / "tmp"))
    # A oneshot: no volume, and this title page has no poster either.
    assert os.listdir(os.path.dirname(out)) == ["Nami VS Kalifa - Oneshot.cbz"]


def test_a_volume_without_a_cover_on_the_source_saves_none(site, monkeypatch, tmp_path):
    _in_volume_3(monkeypatch, cover=None)
    monkeypatch.setattr(mangaworld.requests, "Session", lambda: CoverSession())
    _chapter("000000000000000000000002", tmp_path)
    assert sorted(os.listdir(tmp_path / "lib" / "One Piece")) == [
        "One Piece - Cap. 0010.cbz", "cover.jpg"]


def test_a_pdf_chapter_saves_no_volume_image(site, monkeypatch, tmp_path):
    _in_volume_3(monkeypatch)
    _png(tmp_path / "p.png", mode="RGB")

    class PngPages(CoverSession):
        def get(self, url, timeout=None):
            if "/chapters/" in url:
                return Resp(content=(tmp_path / "p.png").read_bytes(),
                            headers={"content-type": "image/png"})
            return super().get(url, timeout)

    fetched = []
    monkeypatch.setattr(mangaworld.requests, "Session", lambda: PngPages(log=fetched))
    _chapter("000000000000000000000002", tmp_path, fmt="pdf")
    assert sorted(os.listdir(tmp_path / "lib" / "One Piece")) == [
        "One Piece - Cap. 0010.pdf", "cover.jpg"]
    assert VOL3 not in fetched


def test_completing_an_old_download_saves_only_the_covers_of_volumes_on_disk(
        site, monkeypatch, tmp_path):
    manga = _in_volume_3(monkeypatch)
    manga["volume_covers"][1] = "https://cdn.mangaworld.mx/volumes/v1.jpg?1"
    folder = tmp_path / "lib" / "One Piece"
    folder.mkdir(parents=True)
    # Downloaded before covers existed: one chapter of volume 3, nothing of 1.
    (folder / "One Piece - Cap. 0010.5.cbz").write_bytes(b"old chapter")
    (folder / ".One Piece - Cap. 0000.cbz.part").write_bytes(b"half a chapter of volume 1")
    fetched = []
    monkeypatch.setattr(mangaworld.requests, "Session", lambda: CoverSession(log=fetched))

    result = mangaworld.complete_covers(str(tmp_path / "lib"), manga)
    assert result == {"saved": ["One Piece - Vol. 003.jpg", "cover.jpg"], "books": 1,
                      "volumes": [3], "uncovered": []}
    assert sorted(fetched) == sorted([VOL3, "https://cdn.mangaworld.mx/mangas/op.jpg"])
    # Nothing re-downloaded, nothing for volume 1.
    assert (folder / "One Piece - Cap. 0010.5.cbz").read_bytes() == b"old chapter"
    # Run again: everything is there, nothing fetched.
    assert mangaworld.complete_covers(str(tmp_path / "lib"), manga)["saved"] == []
    assert len(fetched) == 2


def test_completing_counts_a_volume_file_and_ignores_a_pdf_one(site, monkeypatch, tmp_path):
    manga = _in_volume_3(monkeypatch)
    manga["volume_covers"][1] = "https://cdn.mangaworld.mx/volumes/v1.jpg?1"
    folder = tmp_path / "lib" / "One Piece"
    folder.mkdir(parents=True)
    (folder / "One Piece - Vol. 001.zip").write_bytes(b"volume 1")
    (folder / "One Piece - Vol. 003.pdf").write_bytes(b"volume 3, as PDF")
    monkeypatch.setattr(mangaworld.requests, "Session", lambda: CoverSession())
    result = mangaworld.complete_covers(str(tmp_path / "lib"), manga)
    assert result["saved"] == ["One Piece - Vol. 001.jpg", "cover.jpg"]
    assert result["volumes"] == [1] and result["books"] == 2


def test_completing_a_series_not_in_the_library_does_nothing(site, monkeypatch, tmp_path):
    fetched = []
    monkeypatch.setattr(mangaworld.requests, "Session", lambda: CoverSession(log=fetched))
    manga = mangaworld.get_manga(1708, "one-piece")
    assert mangaworld.complete_covers(str(tmp_path / "lib"), manga)["books"] == 0
    assert fetched == [] and not (tmp_path / "lib").exists()


def test_the_covers_route_completes_a_series_in_the_library(downloader, site, monkeypatch,
                                                            tmp_path):
    monkeypatch.setattr("app.routers.manga._get_library_path", lambda kind: str(tmp_path / "lib"))
    monkeypatch.setattr(mangaworld.requests, "Session", lambda: CoverSession())
    r = downloader.post("/api/manga/title/1708/one-piece/covers")
    assert r.status_code == 409          # nothing of it in the library yet
    folder = tmp_path / "lib" / "One Piece"
    folder.mkdir(parents=True)
    (folder / "One Piece - Cap. 0010.cbz").write_bytes(b"chapter of volume 2")
    r = downloader.post("/api/manga/title/1708/one-piece/covers")
    assert r.status_code == 200
    assert r.json()["saved"] == ["One Piece - Vol. 002.jpg", "cover.jpg"]


def test_the_covers_route_needs_the_download_permission(client, site):
    from app.auth import permissions

    user = make_user("reader", "jf-reader", int(permissions.Permission.REQUEST))
    session_for(client, user.id)
    assert client.post("/api/manga/title/1708/one-piece/covers").status_code == 403
    assert not site


# ── Chapter bookmarks inside volumes ──────────────────────────────────────────
#
# The reader's contract: ComicInfo <Pages> after <Notes>, one <Page> per chapter
# start, Image = 0-based index among the archive's images (ComicInfo.xml not
# counted), Bookmark = "Capitolo <number>" or the label.

from xml.etree import ElementTree  # noqa: E402

SAGA_ID, SAGA_SLUG = 77, "saga"


def _saga(chapters, volume=5):
    """A title whose ``volume`` holds ``chapters``: (id, number, label)."""
    return {"id": SAGA_ID, "slug": SAGA_SLUG, "source": "mangaworld", "name": "Saga",
            "poster": None, "volume_covers": {}, "plot": None, "kind": None, "status": None,
            "author": None, "artist": None, "genres": [], "year": None,
            "url": "https://www.mangaworld.mx/manga/77/saga/",
            "chapters": [{"id": i, "number": n, "label": l, "volume": volume, "date": None}
                         for i, n, l in chapters]}


CH27, CH28, CH285 = "a" * 24, "b" * 24, "c" * 24
SAGA = [(CH27, "027", "Capitolo 027"), (CH28, "28", "Capitolo 28"), (CH285, "28.5", "Capitolo 28.5")]


def _serve(monkeypatch, manga, pages_per_chapter):
    """``get_manga`` answers ``manga``; each chapter has that many pages
    (0 for none, an exception to fail it)."""
    monkeypatch.setattr(mangaworld, "get_manga", lambda *a, **k: manga)

    def pages(manga_id, slug, chapter_id):
        count = pages_per_chapter[chapter_id]
        if isinstance(count, Exception):
            raise count
        return [f"https://cdn.mangaworld.mx/chapters/{chapter_id}/{n}.png" for n in range(1, count + 1)]

    monkeypatch.setattr(mangaworld, "chapter_pages", pages)
    monkeypatch.setattr(mangaworld.requests, "Session", lambda: FakeSession())


def _volume(tmp_path, volume=5, **kwargs):
    return mangaworld.download_volume(SAGA_ID, SAGA_SLUG, volume, output_dir=str(tmp_path / "lib"),
                                      temp_dir=str(tmp_path / "tmp"), **kwargs)


def _bookmarks(path):
    with zipfile.ZipFile(path) as archive:
        root = ElementTree.fromstring(archive.read("ComicInfo.xml"))
        images = [n for n in archive.namelist() if n != "ComicInfo.xml"]
    pages = root.find("Pages")
    marks = [(int(p.get("Image")), p.get("Bookmark")) for p in pages] if pages is not None else []
    return root, images, marks


@pytest.mark.parametrize("number,label,expected", [
    ("027", "x", "Capitolo 27"), ("00", "x", "Capitolo 0"), ("12.5", "x", "Capitolo 12.5"),
    ("0010.50", "x", "Capitolo 10.50"), (None, "Oneshot", "Oneshot"),
])
def test_a_chapter_bookmark_is_its_real_number(number, label, expected):
    assert mangaworld.chapter_bookmark({"id": "x", "number": number, "label": label}) == expected


def test_a_volume_bookmarks_each_chapter_at_its_first_page(monkeypatch, tmp_path):
    _serve(monkeypatch, _saga(SAGA), {CH27: 2, CH28: 3, CH285: 1})
    out = _volume(tmp_path)
    root, images, marks = _bookmarks(out)
    assert marks == [(0, "Capitolo 27"), (2, "Capitolo 28"), (5, "Capitolo 28.5")]
    # Strictly increasing, inside the book, and last in the schema's order.
    assert all(a < b for (a, _), (b, _) in zip(marks, marks[1:]))
    assert all(i < len(images) for i, _ in marks) and root.find("PageCount").text == "6"
    assert [child.tag for child in root][-2:] == ["Notes", "Pages"]
    # The page names are what they always were: position prefixes, not numbers.
    assert images == ["001-001.png", "001-002.png", "002-001.png", "002-002.png", "002-003.png",
                      "003-001.png"]


def test_a_chapter_with_no_pages_leaves_no_bookmark_and_no_gap(monkeypatch, tmp_path):
    _serve(monkeypatch, _saga(SAGA), {CH27: 2, CH28: 0, CH285: 3})
    folder = tmp_path / "lib" / "Saga"
    folder.mkdir(parents=True)
    (folder / "Saga - Cap. 0028.cbz").write_bytes(b"not in the volume: stays")
    out = _volume(tmp_path)
    _, images, marks = _bookmarks(out)
    assert marks == [(0, "Capitolo 27"), (2, "Capitolo 28.5")]
    assert images == ["001-001.png", "001-002.png", "002-001.png", "002-002.png", "002-003.png"]
    assert mangaworld._manifest(out) == {CH27, CH285}
    assert (folder / "Saga - Cap. 0028.cbz").read_bytes() == b"not in the volume: stays"


def test_a_failed_chapter_fails_the_volume_and_writes_nothing(monkeypatch, tmp_path):
    _serve(monkeypatch, _saga(SAGA), {CH27: 2, CH28: RuntimeError("Il capitolo non ha pagine"),
                                      CH285: 1})
    with pytest.raises(RuntimeError, match="non ha pagine"):
        _volume(tmp_path)
    assert not (tmp_path / "lib").exists()


def test_bookmark_text_is_escaped(monkeypatch, tmp_path):
    odd = 'Extra "Tom & <Jerry>"'
    _serve(monkeypatch, _saga([(CH27, "27", "Capitolo 27"), (CH28, None, odd)]),
           {CH27: 1, CH28: 2})
    out = _volume(tmp_path)
    with zipfile.ZipFile(out) as archive:
        raw = archive.read("ComicInfo.xml").decode()
    assert 'Bookmark="Extra &quot;Tom &amp; &lt;Jerry&gt;&quot;"' in raw
    assert _bookmarks(out)[2] == [(0, "Capitolo 27"), (1, odd)]


def test_a_pdf_volume_has_no_comic_info(monkeypatch, tmp_path):
    _serve(monkeypatch, _saga(SAGA), {CH27: 1, CH28: 1, CH285: 1})
    _png(tmp_path / "p.png", mode="RGB")

    class PngPages(FakeSession):
        def get(self, url, timeout=None):
            return Resp(content=(tmp_path / "p.png").read_bytes(),
                        headers={"content-type": "image/png"})

    monkeypatch.setattr(mangaworld.requests, "Session", lambda: PngPages())
    out = _volume(tmp_path, fmt="pdf")
    assert out.endswith(".pdf") and b"Bookmark" not in open(out, "rb").read()


# Completing volumes packed before bookmarks were written.

def _old_volume(folder, volume, manga, groups, manifest, comic_info=None):
    """A volume as an earlier version packed it: ``groups`` pages per chapter,
    distinct bytes per page, deflated (to prove compression is kept), a
    ComicInfo with ``manifest`` and no <Pages>."""
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{mangaworld.volume_stem(manga['name'], volume)}.cbz"
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for ci, count in enumerate(groups, start=1):
            for pi in range(1, count + 1):
                archive.writestr(f"{ci:03d}-{pi:03d}.jpg", f"page {volume}/{ci}/{pi}".encode() * 50)
        archive.writestr("ComicInfo.xml", comic_info if comic_info is not None else
                         mangaworld._comic_info(manga, {"label": f"Volume {volume}", "volume": volume},
                                                sum(groups), manifest))
    return path


def _entries(path):
    with zipfile.ZipFile(path) as archive:
        return [(i.filename, i.compress_type, archive.read(i)) for i in archive.infolist()
                if i.filename != "ComicInfo.xml"]


def test_completing_adds_bookmarks_and_keeps_every_page_byte_for_byte(monkeypatch, tmp_path):
    manga = _saga(SAGA, volume=4)
    folder = tmp_path / "lib" / "Saga"
    path = _old_volume(folder, 4, manga, [2, 3, 1], [CH27, CH28, CH285])
    before = _entries(path)
    with zipfile.ZipFile(path) as archive:
        old_info = archive.read("ComicInfo.xml").decode()

    result = mangaworld.complete_bookmarks(str(tmp_path / "lib"), manga)
    assert result == {"volumes": 1, "updated": ["Saga - Vol. 004.cbz"], "ok": [], "skipped": []}
    assert _entries(path) == before                       # same names, order, compression, bytes
    root, _, marks = _bookmarks(path)
    assert marks == [(0, "Capitolo 27"), (2, "Capitolo 28"), (5, "Capitolo 28.5")]
    with zipfile.ZipFile(path) as archive:
        new_info = archive.read("ComicInfo.xml").decode()
    assert new_info.replace(mangaworld._pages_xml(marks), "") == old_info   # only <Pages> added
    assert os.listdir(folder) == ["Saga - Vol. 004.cbz"]                   # no staging left

    # Run again: already done, untouched.
    stamp = os.stat(path).st_mtime_ns
    again = mangaworld.complete_bookmarks(str(tmp_path / "lib"), manga)
    assert again["ok"] == ["Saga - Vol. 004.cbz"] and not again["updated"]
    assert os.stat(path).st_mtime_ns == stamp


def test_completing_skips_what_it_would_have_to_guess(monkeypatch, tmp_path):
    chapters = [(f"{n:024x}", str(n), f"Capitolo {n}") for n in range(1, 9)]
    manga = _saga(chapters)
    for c in manga["chapters"]:              # two chapters per volume, volumes 1-4
        c["volume"] = (int(c["number"]) + 1) // 2
    ids = [c[0] for c in chapters]
    folder = tmp_path / "lib" / "Saga"
    _old_volume(folder, 1, manga, [2, 2], ids[0:2])                    # fine
    _old_volume(folder, 2, manga, [2, 2], ids[2:4] + ["f" * 24])       # 2 groups, 3 ids
    _old_volume(folder, 3, manga, [2, 2], [],
                comic_info="<?xml version='1.0'?><ComicInfo><Title>x</Title></ComicInfo>")
    done = mangaworld._comic_info(manga, {"label": "Volume 4"}, 4, ids[6:8], [(0, "Capitolo 7"),
                                                                              (2, "Capitolo 8")])
    _old_volume(folder, 4, manga, [2, 2], ids[6:8], comic_info=done)
    untouched = {n: _entries(folder / f"Saga - Vol. 00{n}.cbz") for n in (2, 3, 4)}
    stamps = {n: os.stat(folder / f"Saga - Vol. 00{n}.cbz").st_mtime_ns for n in (2, 3, 4)}

    result = mangaworld.complete_bookmarks(str(tmp_path / "lib"), manga)
    assert result["updated"] == ["Saga - Vol. 001.cbz"]
    assert result["ok"] == ["Saga - Vol. 004.cbz"]
    assert result["skipped"] == [
        {"file": "Saga - Vol. 002.cbz", "reason": "2 gruppi di pagine per 3 capitoli nel manifest"},
        {"file": "Saga - Vol. 003.cbz", "reason": "manifest assente"}]
    for n in (2, 3, 4):
        assert _entries(folder / f"Saga - Vol. 00{n}.cbz") == untouched[n]
        assert os.stat(folder / f"Saga - Vol. 00{n}.cbz").st_mtime_ns == stamps[n]
    assert not [n for n in os.listdir(folder) if n.startswith(".")]


def test_the_bookmarks_route_completes_volumes_in_the_library(downloader, monkeypatch, tmp_path):
    manga = _saga(SAGA, volume=4)
    monkeypatch.setattr(mangaworld, "get_manga", lambda *a, **k: manga)
    monkeypatch.setattr("app.routers.manga._get_library_path", lambda kind: str(tmp_path / "lib"))
    url = f"/api/manga/title/{SAGA_ID}/{SAGA_SLUG}/bookmarks"
    r = downloader.post(url)
    assert r.status_code == 409          # no volume of it in the library
    _old_volume(tmp_path / "lib" / "Saga", 4, manga, [2, 3, 1], [CH27, CH28, CH285])
    r = downloader.post(url)
    assert r.status_code == 200 and r.json()["updated"] == ["Saga - Vol. 004.cbz"]


def test_the_bookmarks_route_needs_the_download_permission(client, site):
    from app.auth import permissions

    user = make_user("reader", "jf-reader", int(permissions.Permission.REQUEST))
    session_for(client, user.id)
    assert client.post("/api/manga/title/1708/one-piece/bookmarks").status_code == 403
    assert not site
