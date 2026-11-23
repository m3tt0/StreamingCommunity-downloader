"""MangaWorld: search, the title page, a chapter's pages, and the chapter download.

Everything is server-rendered HTML: no API, no token, no session, no anti-bot
page. The archive (``/archive?keyword=``) lists sixteen titles per page and
carries the page count in its own hydration data; a title page lists every
chapter, grouped by volume when the site knows the volumes; the reader in list
mode (``/read/<id>/1?style=list``) holds every page of a chapter as an
``img.page-image``, in order. Images live on the source's own CDN, as static
files that need no Referer.

A chapter becomes one ``.cbz`` (a zip of the images plus a ``ComicInfo.xml``),
which is what Komga, Kavita and most readers file as one book — or a ``.zip``
(the same archive) or a ``.pdf`` (``manga_pdf``), per ``manga_format``. The archive is
written beside its final name under a dot-prefixed temporary name and moved into
place only once whole, so a library scan running meanwhile never indexes half a
chapter — the same reason the video remux stages a dot-prefixed sibling.

The host rotates TLD like the other sources. It is read per call from
``config.configured_mangaworld_host()``, never from the client, and a host that
stops answering nudges ``manga_recovery`` to look for the new one.
"""

import logging
import os
import re
import shutil
import threading
import time
import zipfile
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urlparse
from xml.etree import ElementTree
from xml.sax.saxutils import escape

import requests
from bs4 import BeautifulSoup

from app import config
from app.core import network
from app.core.headers import get_headers, sanitize_filename
from app.progress import DownloadCancelledError

logger = logging.getLogger(__name__)

SOURCE = "mangaworld"

TIMEOUT = 20
# Pages of one chapter fetched at once. Chapters themselves run under the
# panel's download slots, so the ceiling against the CDN is this times
# max_concurrent_downloads — small on purpose, images are a few hundred KB.
PAGE_WORKERS = 4
PAGE_RETRIES = 3

_MANGA_URL = re.compile(r"/manga/(\d+)/([a-z0-9-]+)")
_CHAPTER_URL = re.compile(r"/read/([0-9a-f]{24})")
_NUMBER = re.compile(r"(\d+(?:\.\d+)?)")
_TOTAL_PAGES = re.compile(r'"totalPages":(\d+)')
_IMAGE_EXT = re.compile(r"\.(jpe?g|png|webp|gif|avif)$", re.I)

# What the router accepts as identifiers, kept beside the parsers that produce
# them so the two cannot drift.
SLUG_PATTERN = r"^[a-z0-9-]{1,200}$"
CHAPTER_ID_PATTERN = r"^[0-9a-f]{24}$"


class SourceUnavailable(RuntimeError):
    """The configured host did not answer. The cue for the domain recovery."""


def host() -> str:
    return config.configured_mangaworld_host()


def _registrable(hostname: str) -> str:
    labels = hostname.split(".")
    return ".".join(labels[-2:])


def _nudge_recovery() -> None:
    """Look for the source's new domain, in the background and throttled.

    Fires on every failed read while the host is dead, which is exactly what
    the throttle inside ``manga_recovery.run_check`` absorbs.
    """
    if not config.get_settings().get("domain_auto_check_enabled", True):
        return
    from app.core import manga_recovery

    threading.Thread(target=manga_recovery.run_check, daemon=True,
                     name="manga-domain-check").start()


def _fetch(path: str, params: dict | None = None) -> str:
    current = host()
    try:
        r = requests.get(f"https://{current}{path}", params=params,
                         headers={"user-agent": get_headers()}, timeout=TIMEOUT)
    except requests.RequestException as exc:
        _nudge_recovery()
        raise SourceUnavailable(network.explain(exc, current)) from exc
    if r.status_code >= 500:
        _nudge_recovery()
    r.raise_for_status()
    final = (urlparse(r.url).hostname or "").lower()
    if final and _registrable(final) != _registrable(current):
        # It still answered, through a redirect: the old domain pointing at the
        # new one. Worth proposing, not worth failing the read over.
        _nudge_recovery()
    return r.text


def looks_like_mangaworld(html: str) -> bool:
    """Whether a page is MangaWorld's own, by the site name it declares."""
    soup = BeautifulSoup(html, "lxml")
    meta = soup.find("meta", attrs={"property": "og:site_name"})
    return bool(meta and (meta.get("content") or "").strip().lower() == "mangaworld")


# ── Parsing ───────────────────────────────────────────────────────────────────

def _labelled(el) -> str:
    """The text of a "<span>Label:</span> value" block, without its label."""
    if el is None:
        return ""
    label = el.find("span")
    text = el.get_text(" ", strip=True)
    if label is not None:
        prefix = label.get_text(" ", strip=True)
        if text.startswith(prefix):
            text = text[len(prefix):]
    return text.strip(" :")


def _links(el) -> list[str]:
    return [a.get_text(strip=True) for a in el.find_all("a")] if el is not None else []


def _ids(href: str) -> tuple[int, str] | None:
    match = _MANGA_URL.search(href or "")
    return (int(match.group(1)), match.group(2)) if match else None


def _facts(el) -> dict:
    """A ``<dl>`` of "<dt>Label:</dt><dd>value</dd>" pairs (the November 2026
    site), by lower-case label without the colon, each its ``<dd>``."""
    facts = {}
    for dt in el.select("dt") if el is not None else []:
        dd = dt.find_next_sibling("dd")
        if dd is not None:
            facts[dt.get_text(" ", strip=True).rstrip(":").strip().lower()] = dd
    return facts


def _text(el) -> str:
    return el.get_text(" ", strip=True) if el is not None else ""


def _card(el) -> dict | None:
    """An archive card of the site rebuilt in November 2026."""
    link = el.select_one("h3.card-title a") or el.select_one("a.card-cover")
    ids = _ids(link.get("href") if link else "")
    if not ids:
        return None
    image = el.select_one("a.card-cover img")
    facts = _facts(el.select_one("dl.fact-list"))
    return {
        "id": ids[0],
        "slug": ids[1],
        "name": (_text(el.select_one("h3.card-title")) or link.get("title", "")).strip(),
        "poster": image.get("src") if image else None,
        "kind": _text(el.select_one(".card-tags .tag")) or None,
        "status": _text(el.select_one(".card-tags .status")) or None,
        "author": _text(facts.get("autore")) or None,
        "genres": _links(facts.get("generi")),
        "plot": _text(el.select_one(".archive-plot")) or None,
        "source": SOURCE,
    }


def _entry(el) -> dict | None:
    if "archive-card" in (el.get("class") or []):
        return _card(el)
    link = el.select_one("a.thumb") or el.select_one("a.manga-title")
    ids = _ids(link.get("href") if link else "")
    if not ids:
        return None
    title = el.select_one("a.manga-title")
    image = el.select_one("a.thumb img")
    return {
        "id": ids[0],
        "slug": ids[1],
        "name": (title.get_text(strip=True) if title else link.get("title", "")).strip(),
        "poster": image.get("src") if image else None,
        "kind": _labelled(el.select_one(".genre")) or None,
        "status": _labelled(el.select_one(".status")) or None,
        "author": _labelled(el.select_one(".author")) or None,
        "genres": _links(el.select_one(".genres")),
        "plot": _labelled(el.select_one(".story")) or None,
        "source": SOURCE,
    }


def search(query: str, page: int = 1) -> dict:
    """One page of the archive for ``query``: sixteen titles and the page count."""
    text = _fetch("/archive", {"keyword": query, "page": page})
    soup = BeautifulSoup(text, "lxml")
    cards = soup.select("div.entry") or soup.select("article.archive-card")
    results = [item for item in (_entry(e) for e in cards) if item]
    match = _TOTAL_PAGES.search(text)
    if match:
        total = int(match.group(1))
    else:
        # The rebuilt site prints a pager instead of a JSON page count: the
        # highest page it links to, or this one when it links to none.
        numbers = [int(a.get_text(strip=True)) for a in soup.select("nav.pager a.pg")
                   if a.get_text(strip=True).isdigit()]
        total = max([page, *numbers]) if results else 0
    return {"results": results, "page": page, "total_pages": total,
            "has_more": page < total}


# The home page's own sections, by the heading the site gives them. Read by
# heading rather than by position or class: the headings are what a visitor
# sees, and the least likely part of the markup to be shuffled.
HOME_SECTIONS = (
    ("trending", "Capitoli di tendenza"),
    ("latest", "Ultimi capitoli aggiunti"),
    ("monthly", "Manga del mese"),
    ("new", "Ultime aggiunte"),
)
# Other headings a section has gone by. The rebuilt site (Nov 2026) ranks the
# day, not the month, and puts its tabs and "Vedi tutte" inside the heading,
# so a heading matches when it is the name or starts with it.
_HOME_ALIASES = {"monthly": ("Manga del giorno",)}


def _is_heading(text: str, key: str, heading: str) -> bool:
    return any(text == name or text.startswith(name + " ")
               for name in (heading, *_HOME_ALIASES.get(key, ())))


def _home_items(box) -> list[dict]:
    items: dict[int, dict] = {}
    for anchor in box.select('a[href*="/manga/"]'):
        href = anchor.get("href") or ""
        ids = None if "/read/" in href else _ids(href)
        if not ids:
            continue
        item = items.get(ids[0])
        if item is None:
            item = items[ids[0]] = {"id": ids[0], "slug": ids[1], "name": "",
                                    "poster": None, "note": None, "source": SOURCE}
            rank = anchor.find_previous_sibling(class_="indi") or \
                (anchor.parent.select_one(".indi") if anchor.parent else None) or \
                anchor.select_one(".top-rank")
            if rank and rank.get_text(strip=True).isdigit():
                item["rank"] = int(rank.get_text(strip=True))
        image = anchor.find("img")
        # A ranked row's text carries its position and view count, a cover
        # link has none: the name is whatever says only the name.
        named = anchor.select_one(".top-name")
        item["name"] = item["name"] or (
            anchor.get("title") or _text(named) or (image.get("alt") if image is not None else "")
            or anchor.get_text(" ", strip=True)).strip()
        if image is not None and not item["poster"]:
            src = image.get("src") or ""
            item["poster"] = src if src.startswith("http") else None
        if not item["note"]:
            card = anchor.find_parent(["article", "li"])
            note = anchor.select_one(".chapter") or (
                card.select_one(".ch-name, .slide-chapter") if card else None)
            if note is not None:
                short = note.select_one(".ch-short")
                if short is not None:          # "Capitolo"/"Cap." for two widths
                    short.extract()
                item["note"] = note.get_text(" ", strip=True)
    return [i for i in items.values() if i["name"]]


def home_shelves() -> list[dict]:
    """The sections of MangaWorld's front page, as ``{key, title, items}``.

    A section is the nearest ancestor of its heading holding at least three
    titles: close enough not to swallow the next section, far enough to reach
    past the heading's own wrapper.
    """
    soup = BeautifulSoup(_fetch("/"), "lxml")
    shelves = []
    for key, heading in HOME_SECTIONS:
        node = next((h for h in soup.find_all(["h1", "h2", "h3", "h4"])
                     if _is_heading(h.get_text(" ", strip=True), key, heading)), None)
        box = node
        for _ in range(6):
            box = box.parent if box is not None else None
            if box is None:
                break
            items = _home_items(box)
            if len(items) >= 3:
                shelves.append({"key": key, "title": heading, "items": items[:30]})
                break
    return shelves


def _chapter(anchor, volume: int | None) -> dict | None:
    match = _CHAPTER_URL.search(anchor.get("href") or "")
    if not match:
        return None
    span = anchor.select_one(".ch-name") or anchor.find("span")
    label = (span or anchor).get_text(" ", strip=True)
    number = None
    if label.lower().startswith("capitolo"):
        found = _NUMBER.search(label)
        number = found.group(1) if found else None
    date = anchor.select_one(".chap-date") or anchor.select_one(".ch-date")
    return {
        "id": match.group(1),
        "label": label,
        "number": number,
        "volume": volume,
        "date": date.get_text(strip=True) if date else None,
    }


def _volume_blocks(soup) -> list:
    # Old site: .volume-element. Rebuilt (Nov 2026): .volume-list .volume.
    return soup.select(".volume-element") or soup.select(".volume-list .volume")


def _volume_number(block) -> int | None:
    name = block.select_one(".volume-name")
    found = _NUMBER.search(name.get_text(strip=True)) if name else None
    return int(float(found.group(1))) if found else None


def _volume_cover(block) -> str | None:
    """The full-size cover a volume block points at, or None.

    Rebuilt site: ``img[data-cover]`` in the volume's head (its ``src`` is a
    site-relative 30-pixel thumbnail, not the cover). Old site: an icon whose
    ``data-volume-image`` holds an ``<img>`` as markup, shown on hover.
    """
    image = block.select_one("img[data-cover]")
    if image is not None:
        return (image.get("data-cover") or "").strip() or None
    icon = block.select_one("[data-volume-image]")
    if icon is None:
        return None
    # The attribute is markup already unescaped once by the parser; parsed
    # again as markup, not unescaped again.
    inner = BeautifulSoup(icon.get("data-volume-image") or "", "lxml").find("img")
    return ((inner.get("src") or "").strip() or None) if inner is not None else None


def _volume_covers(soup) -> dict[int, str]:
    """Each volume's cover URL, by volume number. A volume the site has no
    cover for yet (the newest, usually) is simply absent."""
    covers: dict[int, str] = {}
    for block in _volume_blocks(soup):
        number, url = _volume_number(block), _volume_cover(block)
        if number is not None and url:
            covers.setdefault(number, url)
    return covers


def _chapters(soup) -> list[dict]:
    """Every chapter, oldest first, each knowing its volume when the site does."""
    chapters: list[dict] = []
    # Old site: .volume-element / .chapter a.chap. Rebuilt (Nov 2026): .volume /
    # .ch-row a.ch. Either way, newest first.
    links = ".chapter a.chap, .ch-row a.ch"
    volumes = _volume_blocks(soup)
    if volumes:
        for block in volumes:
            volume = _volume_number(block)
            chapters += [c for c in (_chapter(a, volume) for a in block.select(links)) if c]
        # A chapter not yet in a volume sits outside every block.
        loose = [a for a in soup.select(links)
                 if not a.find_parent(class_=["volume-element", "volume"])]
        chapters = [c for c in (_chapter(a, None) for a in loose) if c] + chapters
    else:
        chapters = [c for c in (_chapter(a, None) for a in soup.select(links)) if c]

    seen, ordered = set(), []
    for chapter in reversed(chapters):  # the site lists newest first
        if chapter["id"] not in seen:
            seen.add(chapter["id"])
            ordered.append(chapter)
    return ordered


# The title page, kept briefly. A batch of N chapters is N jobs, each of which
# re-reads the title (see download_chapter): for a long series that page is
# well over a megabyte, so without this a whole-series download would fetch it
# once per chapter. Keyed on the host too, so a domain change is a miss.
MANGA_TTL = 600
_manga_cache: dict[tuple, tuple[float, dict]] = {}
_manga_lock = threading.Lock()


def clear_cache() -> None:
    with _manga_lock:
        _manga_cache.clear()


def get_manga(manga_id: int, slug: str, fresh: bool = False) -> dict:
    """The title page: details, and every chapter. Treat the result as read-only."""
    key = (host(), manga_id, slug)
    now = time.monotonic()
    if not fresh:
        with _manga_lock:
            hit = _manga_cache.get(key)
        if hit and now - hit[0] < MANGA_TTL:
            return hit[1]
    manga = _parse_manga(manga_id, slug)
    with _manga_lock:
        for stale in [k for k, (at, _) in _manga_cache.items() if now - at >= MANGA_TTL]:
            del _manga_cache[stale]
        _manga_cache[key] = (now, manga)
    return manga


def _parse_manga(manga_id: int, slug: str) -> dict:
    soup = BeautifulSoup(_fetch(f"/manga/{manga_id}/{slug}/"), "lxml")
    if soup.select_one(".manga-info") is not None:
        return _parse_rebuilt(soup, manga_id, slug)
    info = soup.select_one(".info")
    if info is None:
        raise LookupError(f"Manga {manga_id} non trovato")

    meta: dict[str, object] = {}
    for row in info.select(".meta-data > div"):
        label = row.find("span")
        if label is None:
            continue
        key = label.get_text(strip=True).rstrip(":").strip().lower()
        meta[key] = _links(row) if key == "generi" else _labelled(row)

    title = info.select_one("h1.name")
    cover = soup.select_one(".thumb img")
    plot = soup.select_one("#noidungm")
    year = _NUMBER.search(str(meta.get("anno di uscita") or ""))
    return {
        "id": manga_id,
        "slug": slug,
        "source": SOURCE,
        "name": title.get_text(strip=True) if title else slug,
        "poster": cover.get("src") if cover else None,
        "plot": plot.get_text(" ", strip=True) if plot else None,
        "kind": meta.get("tipo") or None,
        "status": meta.get("stato") or None,
        "author": meta.get("autore") or None,
        "artist": meta.get("artista") or None,
        "genres": meta.get("generi") or [],
        "year": year.group(1) if year else None,
        "url": f"https://{host()}/manga/{manga_id}/{slug}/",
        "chapters": _chapters(soup),
        "volume_covers": _volume_covers(soup),
    }


def _parse_rebuilt(soup, manga_id: int, slug: str) -> dict:
    """The title page of the site rebuilt in November 2026."""
    info = soup.select_one(".manga-info")
    facts = _facts(info.select_one("dl.manga-facts"))
    cover = soup.select_one(".manga-cover img")
    year = _NUMBER.search(_text(facts.get("anno di uscita")))
    return {
        "id": manga_id,
        "slug": slug,
        "source": SOURCE,
        "name": _text(info.select_one("h1.manga-title")) or slug,
        "poster": cover.get("src") if cover else None,
        "plot": _text(soup.select_one(".manga-plot")) or None,
        "kind": _text(facts.get("tipo")) or None,
        "status": _text(facts.get("stato")) or None,
        "author": _text(facts.get("autore")) or None,
        "artist": _text(facts.get("artista")) or None,
        "genres": _links(info.select_one(".hero-chips")),
        "year": year.group(1) if year else None,
        "url": f"https://{host()}/manga/{manga_id}/{slug}/",
        "chapters": _chapters(soup),
        "volume_covers": _volume_covers(soup),
    }


def _on_source(url: str) -> bool:
    """Whether an image URL is https on the source's own registrable domain:
    the only images the panel fetches, since every URL comes from a page we do
    not control."""
    parsed = urlparse(url)
    hostname = (parsed.hostname or "").lower()
    return parsed.scheme == "https" and bool(hostname) and \
        _registrable(hostname) == _registrable(host())


def chapter_pages(manga_id: int, slug: str, chapter_id: str) -> list[str]:
    """The image URLs of one chapter, in reading order.

    Only images on the source's own registrable domain are accepted: the list
    comes from a page we do not control, and the panel is about to fetch every
    URL in it.
    """
    text = _fetch(f"/manga/{manga_id}/{slug}/read/{chapter_id}/1", {"style": "list"})
    soup = BeautifulSoup(text, "lxml")

    def order(img):
        found = _NUMBER.search(img.get("id") or "")
        return float(found.group(1)) if found else 0.0

    urls: list[str] = []
    # Old reader: img.page-image with id="page-N". Rebuilt: img.reader-page in
    # reading order, no id — the stable sort keeps document order for those.
    for img in sorted(soup.select("img.page-image, img.reader-page"), key=order):
        src = (img.get("src") or img.get("data-src") or "").strip()
        if not _on_source(src):
            hostname = (urlparse(src).hostname or "").lower()
            raise RuntimeError(f"Pagina su un host inatteso: {hostname or src[:80]}")
        if src not in urls:
            urls.append(src)
    if not urls:
        raise RuntimeError("Il capitolo non ha pagine")
    return urls


# ── Size estimate ─────────────────────────────────────────────────────────────
#
# How much a whole series would take, before deciding to download it. Measured,
# not guessed: a few chapters spread over the series (start, middle, end — page
# counts and image sizes drift as a series goes on), a few pages of each. One
# request at a time, the gentlest the panel ever is with the source, and under a
# deadline: an estimate is a nicety and must never hold an approval up.

SIZE_SAMPLES = 5
SIZE_PAGES_PER_SAMPLE = 3
SIZE_DEADLINE = 60.0


def _spread(items: list, count: int) -> list:
    """``count`` items evenly spaced over ``items``, first and last included."""
    if len(items) <= count:
        return list(items)
    if count == 1:
        return [items[0]]
    return [items[round(i * (len(items) - 1) / (count - 1))] for i in range(count)]


def _image_size(session: requests.Session, url: str) -> int | None:
    """An image's size: Content-Length from a HEAD, or the body of a GET when
    the CDN gives none. Redirects are not followed — they could leave the host
    the URL was checked against."""
    try:
        r = session.head(url, timeout=TIMEOUT, allow_redirects=False)
        length = r.headers.get("content-length", "")
        if r.status_code == 200 and length.isdigit() and int(length) > 0:
            return int(length)
        r = session.get(url, timeout=TIMEOUT, allow_redirects=False)
        return len(r.content) if r.status_code == 200 and r.content else None
    except requests.RequestException:
        return None


def estimate_size(manga: dict, *, samples: int = SIZE_SAMPLES,
                  pages: int = SIZE_PAGES_PER_SAMPLE,
                  deadline: float = SIZE_DEADLINE) -> dict | None:
    """``{"bytes", "sampled", "pages_per_chapter", "bytes_per_page"}`` for the
    whole series, or None when nothing could be measured.

    ``sampled`` is how many chapters it rests on — what the estimate is worth,
    and what the message says. Page URLs come from ``chapter_pages``, so only
    the source's own images are ever asked for.
    """
    chapters = manga.get("chapters") or []
    if not chapters:
        return None
    end = time.monotonic() + deadline
    session = requests.Session()
    session.headers.update({"user-agent": get_headers(), "referer": f"https://{host()}/"})
    page_counts: list[int] = []
    sizes: list[int] = []
    try:
        for chapter in _spread(chapters, samples):
            if time.monotonic() > end:
                break
            try:
                urls = chapter_pages(manga["id"], manga["slug"], chapter["id"])
            except Exception as exc:
                logger.info("Size estimate: chapter %s unreadable: %s", chapter["id"], exc)
                continue
            page_counts.append(len(urls))
            for url in _spread(urls, pages):
                if time.monotonic() > end:
                    break
                size = _image_size(session, url)
                if size:
                    sizes.append(size)
    finally:
        session.close()
    if not page_counts or not sizes:
        return None
    per_page = sum(sizes) / len(sizes)
    per_chapter = sum(page_counts) / len(page_counts)
    return {"bytes": int(per_page * per_chapter * len(chapters)), "sampled": len(page_counts),
            "pages_per_chapter": per_chapter, "bytes_per_page": per_page}


# ── Paths ─────────────────────────────────────────────────────────────────────

def _padded(number: str) -> str:
    whole, _, fraction = number.partition(".")
    return whole.zfill(4) + (f".{fraction}" if fraction else "")


def series_folder(title: str) -> str:
    return sanitize_filename(title)


# What a chapter can be saved as. The first is the default. CBZ and ZIP are the
# same archive under two names (Komga and Kavita read both, a file manager
# opens only the second); PDF is for readers that know nothing about comics.
FORMATS = ("cbz", "zip", "pdf")

# How chapters become files: one file each, or one per volume. Komga's model is
# series -> books, with nothing in between, so a book per chapter is what makes
# a long series read as a long flat list, and a book per volume is what makes it
# read like the shelf of tankobon it is. A chapter the source has not put in a
# volume yet stays a file of its own either way.
GROUPS = ("chapter", "volume")

# The chapters a file holds, written into the file itself. A volume grows while
# it is the newest one, so "the volume file exists" is not "every chapter of it
# is here": the manifest is what the library check reads.
_MANIFEST = "sc-panel:chapters="
_PDF_MANIFEST = re.compile(rb"/SCPanelChapters \(([0-9a-f,]*)\)")
_ZIP_MANIFEST = re.compile(re.escape(_MANIFEST) + r"([0-9a-f,]*)")


def _setting(key: str, allowed: tuple) -> str:
    value = str(config.get_settings().get(key) or "").lower()
    return value if value in allowed else allowed[0]


def configured_format() -> str:
    """The format chosen in Settings, or the default for anything unknown."""
    return _setting("manga_format", FORMATS)


def configured_group() -> str:
    """Chapter or volume, as chosen in Settings."""
    return _setting("manga_group", GROUPS)


def chapter_stem(title: str, chapter: dict) -> str:
    """``Title - Cap. 0012``; a chapter without a number keeps its label.

    Padded so a plain name sort is reading order, which is what a reader falls
    back on when it ignores ComicInfo.
    """
    number = chapter.get("number")
    tail = f"Cap. {_padded(number)}" if number else chapter.get("label") or chapter["id"]
    return sanitize_filename(f"{title} - {tail}")


def volume_stem(title: str, volume: int) -> str:
    """``Title - Vol. 007``: three digits, because a series can pass a hundred."""
    return sanitize_filename(f"{title} - Vol. {int(volume):03d}")


def chapter_filename(title: str, chapter: dict, fmt: str = FORMATS[0]) -> str:
    return f"{chapter_stem(title, chapter)}.{fmt}"


def chapter_path(root: str, title: str, chapter: dict, fmt: str = FORMATS[0]) -> str:
    return os.path.join(root, series_folder(title), chapter_filename(title, chapter, fmt))


def volume_path(root: str, title: str, volume: int, fmt: str = FORMATS[0]) -> str:
    return os.path.join(root, series_folder(title), f"{volume_stem(title, volume)}.{fmt}")


def _manifest(path: str) -> set[str]:
    """The chapter ids a file says it holds; empty when it says nothing."""
    try:
        if path.endswith(".pdf"):
            with open(path, "rb") as fh:
                # The info dictionary is written before any page, near the top.
                found = _PDF_MANIFEST.search(fh.read(256 * 1024))
            return set(found.group(1).decode().split(",")) - {""} if found else set()
        with zipfile.ZipFile(path) as archive:
            found = _ZIP_MANIFEST.search(archive.read("ComicInfo.xml").decode("utf-8", "replace"))
        return set(found.group(1).split(",")) - {""} if found else set()
    except (OSError, KeyError, zipfile.BadZipFile):
        return set()


def chapters_on_disk(root: str, manga: dict) -> list[str]:
    """Ids of the chapters already in the library, in any format or grouping.

    Every format counts: changing the setting must not make the library look
    empty and send a whole series to be downloaded again. A chapter inside a
    volume file counts when that file's manifest lists it.
    """
    folder = os.path.join(root, series_folder(manga["name"]))
    try:
        present = set(os.listdir(folder))
    except OSError:
        return []
    title = manga["name"]
    held: set[str] = set()
    for volume in {c["volume"] for c in manga["chapters"] if c.get("volume") is not None}:
        for fmt in FORMATS:
            name = f"{volume_stem(title, volume)}.{fmt}"
            if name in present:
                held |= _manifest(os.path.join(folder, name))
    return [c["id"] for c in manga["chapters"]
            if c["id"] in held
            or any(chapter_filename(title, c, f) in present for f in FORMATS)]


# ── Download ──────────────────────────────────────────────────────────────────

def chapter_bookmark(chapter: dict) -> str:
    """``Capitolo 27``, ``Capitolo 12.5``: the source's number without the
    zero padding it sometimes carries ("01"). A chapter with no number is its
    label, which a reader shows as the chapter's title."""
    number = chapter.get("number")
    if number:
        whole, dot, fraction = number.partition(".")
        return f"Capitolo {whole.lstrip('0') or '0'}{dot}{fraction}"
    return chapter.get("label") or chapter["id"]


def _pages_xml(bookmarks: list[tuple[int, str]]) -> str:
    """ComicInfo's ``<Pages>``: one ``<Page>`` per chapter start, ``Image`` the
    0-based index of that chapter's first page among the archive's images."""
    rows = "".join(f'    <Page Image="{index}" Bookmark="{escape(text, {chr(34): "&quot;"})}" />\n'
                   for index, text in bookmarks)
    return f"  <Pages>\n{rows}  </Pages>\n"


def _comic_info(manga: dict, book: dict, pages: int, chapter_ids: list[str],
                bookmarks: list[tuple[int, str]] | None = None) -> str:
    fields = {
        "Title": book.get("label"),
        "Series": manga.get("name"),
        "Number": book.get("number"),
        "Volume": book.get("volume"),
        "Summary": manga.get("plot"),
        "Year": manga.get("year"),
        "Writer": manga.get("author"),
        "Penciller": manga.get("artist"),
        "Genre": ", ".join(manga.get("genres") or []) or None,
        "Web": manga.get("url"),
        "PageCount": pages,
        "LanguageISO": "it",
        "Manga": "YesAndRightToLeft",
        "Notes": _MANIFEST + ",".join(chapter_ids),
    }
    body = "".join(f"  <{k}>{escape(str(v))}</{k}>\n" for k, v in fields.items()
                   if v not in (None, ""))
    if bookmarks:
        # Last, as the ComicInfo schema orders it: after Notes.
        body += _pages_xml(bookmarks)
    return ('<?xml version="1.0" encoding="utf-8"?>\n'
            '<ComicInfo xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance" '
            'xmlns:xsd="http://www.w3.org/2001/XMLSchema">\n' + body + "</ComicInfo>\n")


def _fetch_page(session: requests.Session, url: str, target: str,
                cancel_event) -> int:
    """Download one image to ``target``. Returns its size; raises after the retries."""
    last: Exception | None = None
    for attempt in range(PAGE_RETRIES):
        if cancel_event is not None and cancel_event.is_set():
            raise DownloadCancelledError("Download annullato dall'utente")
        try:
            r = session.get(url, timeout=TIMEOUT)
            r.raise_for_status()
            if not r.headers.get("content-type", "image/").startswith("image/"):
                raise RuntimeError(f"non è un'immagine ({r.headers.get('content-type')})")
            with open(target, "wb") as fh:
                fh.write(r.content)
            return len(r.content)
        except DownloadCancelledError:
            raise
        except Exception as exc:
            last = exc
            if cancel_event is not None and cancel_event.wait(1.5 * (attempt + 1)):
                raise DownloadCancelledError("Download annullato dall'utente")
    raise RuntimeError(f"pagina non scaricata: {last}")


def _pack(fmt: str, target: str, temp_dir: str, names: list[str],
          manga: dict, book: dict, chapter_ids: list[str],
          bookmarks: list[tuple[int, str]] | None = None) -> None:
    pages = [os.path.join(temp_dir, n) for n in names]
    if fmt == "pdf":
        from app.core.manga_pdf import write_pdf

        write_pdf(target, pages, {
            "Title": f"{manga.get('name')} - {book.get('label') or ''}",
            "Author": ", ".join(dict.fromkeys(
                a for a in (manga.get("author"), manga.get("artist")) if a)),
            "Subject": manga.get("name"),
            "Keywords": ", ".join(manga.get("genres") or []),
        }, raw={"SCPanelChapters": ",".join(chapter_ids)})
        return
    # Stored, not deflated: the images are already compressed, and a deflate
    # pass would cost CPU to save nothing.
    with zipfile.ZipFile(target, "w", compression=zipfile.ZIP_STORED) as archive:
        for name, path in zip(names, pages):
            archive.write(path, name)
        archive.writestr("ComicInfo.xml",
                         _comic_info(manga, book, len(names), chapter_ids, bookmarks))


def _fetch_book(urls: list[str], names: list[str], temp_dir: str, bar, cancel_event) -> None:
    """Every page into ``temp_dir``, or an exception: never a partial set."""
    os.makedirs(temp_dir, exist_ok=True)
    session = requests.Session()
    session.headers.update({"user-agent": get_headers(), "referer": f"https://{host()}/"})

    def work(item):
        url, name = item
        size = _fetch_page(session, url, os.path.join(temp_dir, name), cancel_event)
        if bar:
            bar.update(1, bytes=size)

    try:
        with ThreadPoolExecutor(max_workers=max(1, min(PAGE_WORKERS, len(urls)))) as pool:
            # list() so the first failure surfaces here; the pool drains the rest.
            list(pool.map(work, zip(urls, names)))
    finally:
        session.close()
    missing = [n for n in names if not os.path.isfile(os.path.join(temp_dir, n))]
    if missing:
        raise RuntimeError(f"Pagine mancanti: {len(missing)} di {len(names)}")


def _page_name(prefix: str, index: int, width: int, url: str) -> str:
    ext = _IMAGE_EXT.search(urlparse(url).path)
    return f"{prefix}{index:0{width}d}.{(ext.group(1) if ext else 'jpg').lower()}"


def _write_book(destination: str, fmt: str, temp_dir: str, names: list[str],
                manga: dict, book: dict, chapter_ids: list[str], replaces: list[str],
                bookmarks: list[tuple[int, str]] | None = None) -> None:
    """Pack, move into place, then remove what the new file makes a duplicate.

    Staged under a dot-prefixed name beside the destination, so a library scan
    meanwhile never indexes half a book. ``replaces`` is removed only once the
    new file is whole: the same book in another format, or the chapter files a
    volume now holds — Komga would otherwise list both.
    """
    os.makedirs(os.path.dirname(destination), exist_ok=True)
    staging = os.path.join(os.path.dirname(destination),
                           "." + os.path.basename(destination) + ".part")
    try:
        _pack(fmt, staging, temp_dir, names, manga, book, chapter_ids, bookmarks)
        os.replace(staging, destination)
    except BaseException:
        try:
            os.remove(staging)
        except OSError:
            pass
        raise
    finally:
        shutil.rmtree(temp_dir, ignore_errors=True)
    for path in replaces:
        if path != destination:
            try:
                os.remove(path)
                logger.info("Replaced by %s: %s", os.path.basename(destination), path)
            except OSError:
                pass


# ── Covers ────────────────────────────────────────────────────────────────────
#
# A reader that picks a cover itself takes the first page of the first book, and
# the first page of a volume packed here is the first page of its first chapter,
# not the volume's cover. So the real covers are filed beside the books, under
# the names readers already look for: the series' as ``cover.jpg`` in its folder,
# a volume's as an image with the volume's own stem. Never inside the archive:
# that would add a page to the book.
#
# A cover is a nicety. Every failure below is a warning, and the book is filed
# regardless.

# Names a reader takes as the series' cover when they sit in its folder, any
# case, any of COVER_EXTS. One already there was put there by someone — a person,
# or an earlier download — and is never overwritten.
SERIES_COVER_NAMES = ("cover", "folder", "poster", "copertina")
SERIES_COVER = "cover"
# What readers decode. Anything else is converted to JPEG, or skipped.
COVER_EXTS = ("jpg", "jpeg", "png")
# Books a sidecar image is read beside. A PDF reader takes its cover from the
# PDF, so a volume filed as PDF gets no sidecar.
SIDECAR_FORMATS = ("cbz", "zip")


def _image_ext(data: bytes) -> str | None:
    """``jpg`` or ``png`` by the bytes themselves; None for anything else."""
    if data.startswith(b"\xff\xd8\xff"):
        return "jpg"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    return None


def _as_jpeg(data: bytes) -> bytes:
    """Re-encode an image readers cannot decode (WebP, AVIF…) as JPEG. Raises
    when Pillow cannot read it either."""
    import io

    from PIL import Image

    with Image.open(io.BytesIO(data)) as image:
        out = io.BytesIO()
        image.convert("RGB").save(out, "JPEG", quality=92)
    return out.getvalue()


def _existing_image(folder: str, stems: tuple[str, ...]) -> str | None:
    """An image already in ``folder`` named after one of ``stems``, any case."""
    wanted = {f"{s}.{e}".lower() for s in stems for e in COVER_EXTS}
    try:
        return next((n for n in os.listdir(folder) if n.lower() in wanted), None)
    except OSError:
        return None


def _save_cover(session: requests.Session, url: str, folder: str, stem: str) -> str | None:
    """Fetch ``url`` into ``folder/stem.jpg`` (or ``.png``). Returns the path,
    or None after logging why not. Never raises.

    Staged under a dot-prefixed name and moved into place whole, as the books
    are: a reader rescanning on the new file must never read half an image.
    """
    if not _on_source(url):
        hostname = (urlparse(url).hostname or "").lower()
        logger.warning("Cover not saved for %s: unexpected host %s", stem, hostname or url[:80])
        return None
    staging = None
    try:
        r = session.get(url, timeout=TIMEOUT)
        r.raise_for_status()
        data = r.content
        ext = _image_ext(data)
        if ext is None:
            data, ext = _as_jpeg(data), "jpg"
        target = os.path.join(folder, f"{stem}.{ext}")
        staging = os.path.join(folder, f".{stem}.{ext}.part")
        with open(staging, "wb") as fh:
            fh.write(data)
        os.replace(staging, target)
        logger.info("Cover saved: %s", target)
        return target
    except Exception as exc:
        logger.warning("Cover not saved for %s: %s", stem, exc)
        if staging:
            try:
                os.remove(staging)
            except OSError:
                pass
        return None


# Covers being fetched right now, by target. The chapters of one volume are
# separate jobs running side by side, each wanting the same volume cover: the
# first claims it, the others see it claimed and move on instead of fetching it
# again. Afterwards the file itself is the record.
_covers_busy: set[tuple[str, str]] = set()
_covers_lock = threading.Lock()


def _claim(folder: str, stem: str, taken: tuple[str, ...]) -> tuple[str, str] | None:
    key = (os.path.realpath(folder), stem.lower())
    with _covers_lock:
        if key in _covers_busy or _existing_image(folder, taken):
            return None
        _covers_busy.add(key)
    return key


def _save_covers(manga: dict, folder: str, volumes=()) -> list[str]:
    """The series' cover, and the covers of ``volumes`` (numbers), each only
    when ``folder`` has none yet and nobody is fetching it. A volume's is
    ``<volume_stem>.jpg``: the name a reader matches by volume number, with no
    chapter number in it. Returns the paths written."""
    covers = manga.get("volume_covers") or {}
    wanted = [(manga.get("poster"), SERIES_COVER, SERIES_COVER_NAMES)]
    for number in dict.fromkeys(volumes):
        stem = volume_stem(manga["name"], number)
        if covers.get(number):
            wanted.append((covers[number], stem, (stem,)))
        else:
            logger.debug("No cover on the source for volume %s of %s", number, manga.get("name"))
    wanted = [(u, s, t) for u, s, t in wanted if u]
    if not wanted:
        return []
    try:
        os.makedirs(folder, exist_ok=True)
    except OSError as exc:
        logger.warning("Covers not saved in %s: %s", folder, exc)
        return []
    session = requests.Session()
    session.headers.update({"user-agent": get_headers(), "referer": f"https://{host()}/"})

    def one(item):
        url, stem, taken = item
        key = _claim(folder, stem, taken)
        if key is None:
            return None
        try:
            return _save_cover(session, url, folder, stem)
        finally:
            with _covers_lock:
                _covers_busy.discard(key)

    try:
        # A whole series' worth when completing an old download: a few at once.
        with ThreadPoolExecutor(max_workers=max(1, min(PAGE_WORKERS, len(wanted)))) as pool:
            return [path for path in pool.map(one, wanted) if path]
    finally:
        session.close()


def complete_covers(root: str, manga: dict) -> dict:
    """Covers for a series already in the library, without fetching a page.

    For downloads made before covers were saved, or with a cover deleted to
    get the source's again: the series' cover when any book of it is there,
    and a volume's when at least one CBZ/ZIP of that volume is — the volume's
    own file, or one of its chapters. Nothing is ever overwritten.
    """
    title = manga["name"]
    folder = os.path.join(root, series_folder(title))
    try:
        present = set(os.listdir(folder))
    except OSError:
        return {"saved": [], "books": 0, "volumes": [], "uncovered": []}
    books = [n for n in present
             if not n.startswith(".") and n.rsplit(".", 1)[-1].lower() in FORMATS]
    volumes = {c["volume"] for c in manga["chapters"] if c.get("volume") is not None}
    on_disk = sorted(v for v in volumes if any(
        f"{volume_stem(title, v)}.{f}" in present for f in SIDECAR_FORMATS) or any(
        chapter_filename(title, c, f) in present
        for c in manga["chapters"] if c.get("volume") == v for f in SIDECAR_FORMATS))
    saved = _save_covers(manga, folder, on_disk) if books else []
    covers = manga.get("volume_covers") or {}
    return {"saved": sorted(os.path.basename(p) for p in saved), "books": len(books),
            "volumes": on_disk, "uncovered": [v for v in on_disk if not covers.get(v)]}


def _start(progress_factory, total):
    return progress_factory(total=total, phase="pages") if progress_factory else None


def download_chapter(manga_id: int, slug: str, chapter_id: str, *,
                     output_dir: str, temp_dir: str, progress_factory=None,
                     cancel_event=None, fmt: str | None = None) -> str:
    """Fetch one chapter and file it as a ``.cbz``, ``.zip`` or ``.pdf``.

    ``fmt`` is the one asked for at submit time; None reads the setting when the
    job runs. Returns the file's path.

    Re-reads the title page rather than trusting anything the client sent: the
    name decides the path, and a retry hours later should use what the source
    says now. A chapter missing even one page fails, never packs: a book with a
    hole in it opens fine and is wrong, and nobody would know to fetch it again.
    """
    manga = get_manga(manga_id, slug)
    chapter = next((c for c in manga["chapters"] if c["id"] == chapter_id), None)
    if chapter is None:
        raise LookupError("Il capitolo non è più sulla fonte")
    fmt = fmt if fmt in FORMATS else configured_format()
    destination = chapter_path(output_dir, manga["name"], chapter, fmt)

    urls = chapter_pages(manga_id, slug, chapter_id)
    width = max(3, len(str(len(urls))))
    names = [_page_name("", i, width, u) for i, u in enumerate(urls, start=1)]
    bar = _start(progress_factory, len(urls))
    _fetch_book(urls, names, temp_dir, bar, cancel_event)
    if bar:
        bar.emit_status("packing")
    # Before the book moves into place, so the scan it sets off finds the
    # covers. A reader groups chapters by their ComicInfo <Volume> and takes
    # ``<volume_stem>.jpg`` in the series folder as that volume's cover: one
    # per volume, whichever of its chapters gets there first.
    volume = chapter.get("volume")
    _save_covers(manga, os.path.dirname(destination),
                 [volume] if volume is not None and fmt in SIDECAR_FORMATS else [])
    _write_book(destination, fmt, temp_dir, names, manga, chapter, [chapter_id],
                [chapter_path(output_dir, manga["name"], chapter, f) for f in FORMATS])
    if bar:
        bar.emit_status("done")
    logger.info("Manga chapter saved: %s", destination)
    return destination


def download_volume(manga_id: int, slug: str, volume: int, *,
                    output_dir: str, temp_dir: str, progress_factory=None,
                    cancel_event=None, fmt: str | None = None) -> str:
    """Fetch every chapter the source lists in ``volume`` into one book.

    The chapters come from the source when the job runs, not from the client:
    a volume still growing is packed with what it holds now, and its manifest
    says which chapters those were. Pages are named chapter-then-page, so the
    archive's own order is reading order. Once the book is whole, the chapter
    files it now contains leave the library.
    """
    manga = get_manga(manga_id, slug)
    chapters = [c for c in manga["chapters"] if c.get("volume") == volume]
    if not chapters:
        raise LookupError(f"Il volume {volume} non è più sulla fonte")
    fmt = fmt if fmt in FORMATS else configured_format()
    title = manga["name"]
    destination = volume_path(output_dir, title, volume, fmt)

    urls, names = [], []
    # The chapters actually packed, each with the archive index of its first
    # page — taken here, as the pages are laid out, for ComicInfo's <Pages>:
    # without it a reader splitting a volume by the 001-/002- prefixes can only
    # call them "chapter 1, 2…", not 27, 28. A chapter with no pages adds
    # neither a prefix nor a bookmark, so the next one's index stays right.
    # (chapter_pages refuses an empty chapter today, which fails the volume:
    # a book with a hole in it is never packed.)
    written: list[tuple[dict, int]] = []
    cw = max(3, len(str(len(chapters))))
    for chapter in chapters:
        if cancel_event is not None and cancel_event.is_set():
            raise DownloadCancelledError("Download annullato dall'utente")
        pages = chapter_pages(manga_id, slug, chapter["id"])
        if not pages:
            continue
        written.append((chapter, len(names)))
        prefix = f"{len(written):0{cw}d}-"
        pw = max(3, len(str(len(pages))))
        urls += pages
        names += [_page_name(prefix, pi, pw, u) for pi, u in enumerate(pages, start=1)]
    if not written:
        raise RuntimeError("Il volume non ha pagine")

    bar = _start(progress_factory, len(urls))
    _fetch_book(urls, names, temp_dir, bar, cancel_event)
    if bar:
        bar.emit_status("packing")
    book = {"label": f"Volume {volume}", "number": str(volume), "volume": volume}
    # Before the book moves into place, so the scan it sets off finds the
    # covers. ``replaces`` below names books only, never these images.
    _save_covers(manga, os.path.dirname(destination),
                 [volume] if fmt in SIDECAR_FORMATS else [])
    replaces = [volume_path(output_dir, title, volume, f) for f in FORMATS]
    # Only the chapters it holds: one left out stays a file of its own.
    replaces += [chapter_path(output_dir, title, c, f) for c, _ in written for f in FORMATS]
    _write_book(destination, fmt, temp_dir, names, manga, book,
                [c["id"] for c, _ in written], replaces,
                [(start, chapter_bookmark(c)) for c, start in written])
    if bar:
        bar.emit_status("done")
    logger.info("Manga volume saved: %s", destination)
    return destination


# ── Chapter bookmarks in volumes already in the library ───────────────────────
#
# Volumes packed before <Pages> was written. Everything the bookmarks need is in
# the file: the manifest says which chapters, in order; the 001-/002- prefixes
# say where each one starts. The numbers come from the source. When those do not
# agree the file is left alone — a wrong bookmark is worse than none.

_PAGE_PREFIX = re.compile(r"^(\d+)-")
_OK = "ok"


def _bookmarked_comic_info(archive: zipfile.ZipFile, manga: dict) -> tuple[str | None, str]:
    """``(None, ComicInfo with <Pages> added)``, or ``(outcome, "")``: ``_OK``
    when it has them already, else why it cannot be done (Italian: it reaches
    the page as is)."""
    try:
        text = archive.read("ComicInfo.xml").decode("utf-8")
    except KeyError:
        return "senza ComicInfo", ""
    if "<Pages" in text or "Bookmark=" in text:
        return _OK, ""
    found = _ZIP_MANIFEST.search(text)
    ids = [i for i in found.group(1).split(",") if i] if found else []
    if not ids:
        return "manifest assente", ""
    images = sorted(i.filename for i in archive.infolist()
                    if not i.is_dir() and i.filename != "ComicInfo.xml")
    prefixes, starts = [], []
    for index, name in enumerate(images):
        match = _PAGE_PREFIX.match(name)
        if not match:
            return "pagine senza prefisso di capitolo", ""
        if not prefixes or prefixes[-1] != match.group(1):
            prefixes.append(match.group(1))
            starts.append(index)
    if len(prefixes) != len(ids):
        return f"{len(prefixes)} gruppi di pagine per {len(ids)} capitoli nel manifest", ""
    by_id = {c["id"]: c for c in manga["chapters"]}
    if any(i not in by_id for i in ids):
        return "capitoli non più sulla fonte", ""
    head, closing, tail = text.rpartition("</ComicInfo>")
    if not closing:
        return "ComicInfo illeggibile", ""
    updated = head + _pages_xml([(start, chapter_bookmark(by_id[i]))
                                 for start, i in zip(starts, ids)]) + closing + tail
    try:
        ElementTree.fromstring(updated.encode("utf-8"))
    except ElementTree.ParseError:
        return "ComicInfo illeggibile", ""
    return None, updated


def _add_bookmarks(path: str, manga: dict) -> str:
    """Rewrite one volume's ComicInfo.xml in place. Returns ``updated``,
    ``_OK``, or the reason it was skipped.

    Every other entry is copied as it is — same bytes, same name, same order,
    same compression — into a dot-prefixed sibling that replaces the file
    whole, as ``_write_book`` does. A file changed meanwhile (a download
    replacing the volume) is left to that download.
    """
    staging = os.path.join(os.path.dirname(path), "." + os.path.basename(path) + ".part")
    try:
        before = os.stat(path)
        with zipfile.ZipFile(path) as source:
            outcome, comic_info = _bookmarked_comic_info(source, manga)
            if outcome is not None:
                return outcome
            with zipfile.ZipFile(staging, "w") as target:
                for info in source.infolist():
                    data = comic_info.encode("utf-8") if info.filename == "ComicInfo.xml" \
                        else source.read(info)
                    target.writestr(info, data)
        after = os.stat(path)
        if (after.st_size, after.st_mtime_ns) != (before.st_size, before.st_mtime_ns):
            os.remove(staging)
            return "cambiato durante l'aggiornamento"
        os.replace(staging, path)
        return "updated"
    except (OSError, zipfile.BadZipFile, UnicodeDecodeError) as exc:
        logger.warning("Bookmarks not added to %s: %s", path, exc)
        try:
            os.remove(staging)
        except OSError:
            pass
        return "archivio illeggibile"


def complete_bookmarks(root: str, manga: dict) -> dict:
    """Add chapter bookmarks to the series' CBZ/ZIP volumes that lack them.

    No page is downloaded. Returns the files updated, those already bookmarked,
    and those skipped with the reason.
    """
    title = manga["name"]
    folder = os.path.join(root, series_folder(title))
    volumes = sorted({c["volume"] for c in manga["chapters"] if c.get("volume") is not None})
    files = [n for n in (f"{volume_stem(title, v)}.{f}" for v in volumes for f in SIDECAR_FORMATS)
             if os.path.isfile(os.path.join(folder, n))]
    result: dict = {"volumes": len(files), "updated": [], "ok": [], "skipped": []}
    for name in files:
        outcome = _add_bookmarks(os.path.join(folder, name), manga)
        if outcome == "updated":
            result["updated"].append(name)
            logger.info("Chapter bookmarks added: %s", name)
        elif outcome == _OK:
            result["ok"].append(name)
        else:
            result["skipped"].append({"file": name, "reason": outcome})
    return result
