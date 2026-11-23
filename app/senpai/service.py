"""SenpaiReader's manga requests, from search to library.

    searching ─► pending ─► approved ─► downloading ─► completed
        │           │           │             └──────► failed
        │           ├─► denied  └─► completed (nothing left to fetch) / failed
        │           └─► cancelled
        ├─► not_found / failed / cancelled
        └─► completed (already in the library)

Searching and the size estimate run in the background as soon as a request
arrives; the decision comes from a Telegram button; the download reuses the
panel's own jobs (one per volume, one per chapter not yet in a volume) as one
batch, so the downloads page, the Apprise batch summary and the hooks all see
it like any other. A request closes when its batch does.

Nothing here raises out of a worker thread: a Future nobody reads would swallow
the exception and leave the request in a state nothing ever leaves.
"""

import html
import logging
import os
import re
import shutil
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor

from app.core import mangaworld
from app.senpai import models, telegram

logger = logging.getLogger(__name__)

CANDIDATES = 3
NOT_FOUND_MESSAGE = "Non trovato su MangaWorld"
# The format a SenpaiReader request is filed in, whatever Settings say: chapter
# bookmarks and volume covers exist for CBZ only, and CBZ is what the reader reads.
FORMAT = "cbz"
MAX_MESSAGE = 300

_pool: ThreadPoolExecutor | None = None
_pool_lock = threading.Lock()


def _submit(fn, *args) -> None:
    global _pool
    with _pool_lock:
        if _pool is None:
            _pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="senpai")
    _pool.submit(_guarded, fn, *args)


def _guarded(fn, *args) -> None:
    try:
        fn(*args)
    except Exception:
        logger.exception("SenpaiReader request worker failed (%s)", getattr(fn, "__name__", fn))


def _library() -> str:
    from app.jobs import _get_library_path

    return _get_library_path("manga")


# ── Presentation ──────────────────────────────────────────────────────────────

def format_size(size: float) -> str:
    """``6,1 GB``: binary units, one decimal, the Italian comma."""
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if size < 1024 or unit == "TB":
            text = f"{size:.0f}" if unit == "B" else f"{size:.1f}"
            return f"{text.replace('.', ',')} {unit}"
        size /= 1024
    return ""


def _free_space(path: str) -> int | None:
    """Free bytes on the disk ``path`` is (or will be) on."""
    probe = os.path.abspath(path)
    while probe and not os.path.exists(probe):
        parent = os.path.dirname(probe)
        if parent == probe:
            break
        probe = parent
    try:
        return shutil.disk_usage(probe).free
    except OSError:
        return None


def _in_library(title: str) -> bool:
    """Whether the series' folder is in the library with a book in it."""
    folder = os.path.join(_library(), mangaworld.series_folder(title))
    try:
        return any(not n.startswith(".") and n.rsplit(".", 1)[-1].lower() in mangaworld.FORMATS
                   for n in os.listdir(folder))
    except OSError:
        return False


def _candidate(n: int, manga: dict) -> dict:
    chapters = manga["chapters"]
    volumes = {c["volume"] for c in chapters if c.get("volume") is not None}
    try:
        estimate = mangaworld.estimate_size(manga)
    except Exception as exc:
        logger.warning("Size estimate failed for %s: %s", manga.get("name"), exc)
        estimate = None
    return {
        "n": n, "manga_id": manga["id"], "slug": manga["slug"], "title": manga["name"],
        "year": manga.get("year"), "state": manga.get("status"), "url": manga.get("url"),
        "volumes": len(volumes), "chapters": len(chapters),
        "loose": sum(1 for c in chapters if c.get("volume") is None),
        "size": estimate["bytes"] if estimate else None,
        "sampled": estimate["sampled"] if estimate else 0,
    }


def _header(request: models.SenpaiRequest) -> str:
    who = html.escape(request.requested_by) if request.requested_by else "un utente"
    return (f"📚 <b>Richiesta manga da SenpaiReader</b>\n"
            f"Cercato: <i>{html.escape(request.query)}</i>\nDa: {who}")


def _candidate_text(c: dict) -> str:
    title = html.escape(c["title"]) + (f" ({html.escape(str(c['year']))})" if c.get("year") else "")
    lines = [f"<b>{c['n']}. {title}</b>" + (f" — {html.escape(c['state'])}" if c.get("state") else "")]
    shape = f"{c['volumes']} volumi, {c['chapters']} capitoli"
    if c["loose"]:
        shape += f" ({c['loose']} non ancora in un volume)"
    lines.append(shape)
    if c.get("size"):
        lines.append(f"≈ {format_size(c['size'])}, stima su {c['sampled']} capitoli")
    else:
        lines.append("dimensione non disponibile")
    if c.get("url"):
        lines.append(html.escape(c["url"]))
    return "\n".join(lines)


def proposal_text(request: models.SenpaiRequest) -> str:
    parts = [_header(request)] + [_candidate_text(c) for c in request.candidates]
    free = _free_space(_library())
    parts.append(f"Spazio libero: {format_size(free)}" if free is not None
                 else "Spazio libero: non disponibile")
    return "\n\n".join(parts)


def proposal_buttons(request: models.SenpaiRequest) -> list[list[tuple[str, str]]]:
    rows = [[(f"Approva {c['n']}", f"a:{request.id}:{c['n']}") for c in request.candidates]]
    return rows + [[("Rifiuta", f"d:{request.id}")]]


def _outcome(request: models.SenpaiRequest, line: str) -> None:
    """Rewrite the request's Telegram message with how it ended, buttons gone."""
    if not request.tg_message_id or telegram.config() is None:
        return
    try:
        telegram.edit(request.tg_message_id, f"{_header(request)}\n\n{line}")
    except telegram.TelegramError as exc:
        logger.warning("Telegram: could not update the message of request %s: %s", request.id, exc)


def _inform(text: str) -> None:
    """A message without buttons, when there is a bot to send it with."""
    if telegram.config() is None:
        return
    try:
        telegram.send(text)
    except telegram.TelegramError as exc:
        logger.warning("Telegram: message not sent: %s", exc)


def _short(text: str | None) -> str:
    from app.downloads_notify import _clean_error

    return _clean_error(text)[:MAX_MESSAGE]


# ── Creation and search ───────────────────────────────────────────────────────

def create(ref: str, query: str, requested_by: str) -> tuple[models.SenpaiRequest, bool]:
    request, created = models.create(ref, query, requested_by)
    if created:
        _submit(search, request.id)
    return request, created


def search(request_id: str) -> None:
    """Candidates for a request in ``searching``, then the Telegram proposal."""
    request = models.get(request_id)
    if request is None or request.status != models.SEARCHING:
        return
    try:
        results = mangaworld.search(request.query)["results"][:CANDIDATES]
    except Exception as exc:
        logger.warning("SenpaiReader request %s: search failed: %s", request_id, exc)
        if models.transition(request_id, models.FAILED,
                             message="MangaWorld non raggiungibile: riprova più tardi"):
            _inform(f"{_header(request)}\n\n⚠️ Ricerca non riuscita: MangaWorld non risponde.")
        return
    if not results:
        if models.transition(request_id, models.NOT_FOUND, message=NOT_FOUND_MESSAGE):
            _inform(f"{_header(request)}\n\nℹ️ Nessun risultato su MangaWorld.")
        return

    candidates = []
    for result in results:
        if models.get(request_id).status != models.SEARCHING:
            return                                     # cancelled meanwhile
        try:
            manga = mangaworld.get_manga(result["id"], result["slug"])
        except Exception as exc:
            logger.warning("SenpaiReader request %s: %s unreadable: %s",
                           request_id, result.get("slug"), exc)
            continue
        if _in_library(manga["name"]):
            # Already here: answer without asking anyone.
            models.transition(request_id, models.COMPLETED, title=manga["name"],
                              url=manga.get("url"), manga_id=manga["id"], slug=manga["slug"],
                              folder=mangaworld.series_folder(manga["name"]),
                              message="Già in libreria")
            return
        candidates.append(_candidate(len(candidates) + 1, manga))
    if not candidates:
        models.transition(request_id, models.FAILED, message="MangaWorld non leggibile: riprova più tardi")
        return

    proposed = models.transition(request_id, models.PENDING, candidates=candidates)
    if proposed is not None:
        send_proposal(proposed)


def send_proposal(request: models.SenpaiRequest) -> None:
    """The message with the buttons. Without a bot (or with Telegram down) it
    stays unsent, and the poller's tick sends it once it can."""
    if telegram.config() is None:
        logger.info("SenpaiReader request %s waits: no Telegram bot configured", request.id)
        return
    try:
        message_id = telegram.send(proposal_text(request), proposal_buttons(request))
    except telegram.TelegramError as exc:
        logger.warning("Telegram: proposal for request %s not sent: %s", request.id, exc)
        return
    models.update_fields(request.id, tg_message_id=message_id)


# ── Decisions ─────────────────────────────────────────────────────────────────

_CLICK = re.compile(r"^(?:a:([0-9a-f]{12}):(\d{1,2})|d:([0-9a-f]{12}))$")


def on_click(data: str) -> str:
    """A Telegram button, already known to come from the administrator. The
    reply is what the button shows for a moment."""
    match = _CLICK.match(data)
    if not match:
        logger.warning("Telegram: unknown button data ignored")
        return "Pulsante non valido"
    if match.group(3):
        return deny(match.group(3))
    return approve(match.group(1), int(match.group(2)))


def approve(request_id: str, n: int) -> str:
    request = models.get(request_id)
    if request is None:
        return "Richiesta non trovata"
    candidate = next((c for c in request.candidates if c["n"] == n), None)
    if request.status != models.PENDING:
        return "Richiesta già decisa"
    if candidate is None:
        return "Candidato non valido"
    claimed = models.transition(
        request_id, models.APPROVED, chosen=n, manga_id=candidate["manga_id"],
        slug=candidate["slug"], title=candidate["title"], url=candidate.get("url"),
        folder=mangaworld.series_folder(candidate["title"]), message=None)
    if claimed is None:                                # double click, or a race
        return "Richiesta già decisa"
    _outcome(claimed, f"✅ Approvato: <b>{html.escape(candidate['title'])}</b>, download avviato")
    _submit(start_download, request_id)
    return "Approvato"


def deny(request_id: str, reason: str | None = None) -> str:
    denied = models.transition(request_id, models.DENIED, message=reason)
    if denied is None:
        return "Richiesta già decisa" if models.get(request_id) else "Richiesta non trovata"
    _outcome(denied, "❌ Rifiutato")
    return "Rifiutato"


def cancel(request_id: str) -> models.SenpaiRequest:
    """Withdrawn by SenpaiReader. LookupError when unknown; ValueError with the
    state when it is past deciding."""
    request = models.get(request_id)
    if request is None:
        raise LookupError(request_id)
    if request.status == models.CANCELLED:
        return request
    cancelled = models.transition(request_id, models.CANCELLED, message="Annullata")
    if cancelled is None:
        raise ValueError(models.get(request_id).status)
    _outcome(cancelled, "🚫 Annullata da SenpaiReader")
    return cancelled


# ── Download ──────────────────────────────────────────────────────────────────

def start_download(request_id: str) -> None:
    """Every volume as a volume file, every chapter not yet in one as a chapter
    file — what is not in the library already — as one batch."""
    request = models.get(request_id)
    if request is None or request.status != models.APPROVED:
        return
    try:
        manga = mangaworld.get_manga(request.manga_id, request.slug, fresh=True)
        present = set(mangaworld.chapters_on_disk(_library(), manga))
        missing = [c for c in manga["chapters"] if c["id"] not in present]
        volumes = sorted({c["volume"] for c in missing if c.get("volume") is not None})
        loose = [c for c in missing if c.get("volume") is None]
    except Exception as exc:
        logger.warning("SenpaiReader request %s: title unreadable: %s", request_id, exc)
        failed = models.transition(request_id, models.FAILED,
                                   message=f"MangaWorld non leggibile: {_short(str(exc))}")
        if failed:
            _outcome(failed, f"⚠️ Download non avviato: {html.escape(failed.message or '')}")
        return

    folder = mangaworld.series_folder(manga["name"])
    if not volumes and not loose:
        done = models.transition(request_id, models.COMPLETED, folder=folder,
                                 title=manga["name"], message="Già in libreria")
        if done:
            _outcome(done, f"✅ <b>{html.escape(manga['name'])}</b>: già in libreria")
        return

    from app.jobs import job_manager
    from app.routers import downloads

    batch_id = uuid.uuid4().hex
    expected = len(volumes) + len(loose)
    # Recorded before the first job exists: a job can finish (or fail) in the
    # instant it is submitted, and its result must find this row.
    claimed = models.transition(request_id, models.DOWNLOADING, batch_id=batch_id,
                                jobs_expected=expected, folder=folder, title=manga["name"])
    if claimed is None:
        return
    common = dict(fmt=FORMAT, user_id=None, batch_kind="manga_volumes", batch_label=manga["name"])

    def volume_job(volume):
        return lambda bid: job_manager.submit_manga_volume(
            manga["id"], manga["slug"], manga["name"], volume, batch_id=bid, **common)

    def chapter_job(chapter):
        return lambda bid: job_manager.submit_manga_chapter(
            manga["id"], manga["slug"], manga["name"], chapter, batch_id=bid, **common)

    submits = [volume_job(v) for v in volumes] + [chapter_job(c) for c in loose]
    result = downloads._run_batch("manga_volumes", manga["name"], None, submits,
                                  batch_id=batch_id)
    if result["count"] < expected:
        _count(batch_id, ok=False, error="invio di alcuni download non riuscito",
               n=expected - result["count"])


def on_job_finished(job) -> None:
    """Job manager listener: count the job against its request's batch."""
    if not job.batch_id:
        return
    _count(job.batch_id, ok=job.status == "done",
           error=None if job.status == "done" else
           ("annullato dal pannello" if job.status == "cancelled" else _short(job.error)))


def _count(batch_id: str, ok: bool, error: str | None = None, n: int = 1) -> None:
    request = models.count_jobs(batch_id, ok, error, n)
    if request is None or request.jobs_done + request.jobs_failed < request.jobs_expected:
        return
    if not request.jobs_failed:
        done = models.transition(request.id, models.COMPLETED, message=None)
        if done:
            _submit(_outcome, done, f"📗 Completato: <b>{html.escape(done.title or '')}</b>")
        return
    message = (f"{request.jobs_failed} di {request.jobs_expected} file non scaricati: "
               f"{request.message or 'errore sconosciuto'}")[:MAX_MESSAGE]
    failed = models.transition(request.id, models.FAILED, message=message)
    if failed:
        _submit(_outcome, failed, f"⚠️ Download incompleto: {html.escape(message)}")


# ── Lifecycle ─────────────────────────────────────────────────────────────────

def tick() -> None:
    """Before each Telegram poll: send the proposals that never went out."""
    for request in models.unsent(older_than_seconds=120):
        send_proposal(request)


def reconcile() -> None:
    """At startup. Searches interrupted by a restart start again; an approval
    or a download in progress has no worker left and never will — the jobs
    live in memory — so it fails, with a message saying why."""
    for request in models.list_by_status(models.APPROVED, models.DOWNLOADING):
        failed = models.transition(request.id, models.FAILED,
                                   message="Interrotta da un riavvio del pannello: richiedila di nuovo")
        if failed:
            logger.warning("SenpaiReader request %s interrupted by a restart", request.id)
    for request in models.list_by_status(models.SEARCHING):
        _submit(search, request.id)


_listener_registered = False
_poller: telegram.Poller | None = None


def register_job_listener() -> None:
    global _listener_registered
    if not _listener_registered:
        from app.jobs import job_manager

        job_manager.add_listener(on_job_finished)
        _listener_registered = True


def start_poller() -> None:
    global _poller
    if _poller is None:
        _poller = telegram.Poller(on_click, tick)
        if not _poller.start():
            _poller = None


def stop_poller() -> None:
    global _poller
    if _poller is not None:
        _poller.close()
        _poller = None
