"""SenpaiReader's manga requests: rows, states, transitions.

The states are SenpaiReader's vocabulary, the contract it polls. Transitions are
guarded in the UPDATE's WHERE clause, as in app/requests/models.py, so two
clicks on the same button — or a click racing a cancellation — produce exactly
one winner and one no-op.
"""

import json
import secrets
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from app import db

SEARCHING = "searching"
PENDING = "pending"
APPROVED = "approved"
DOWNLOADING = "downloading"
COMPLETED = "completed"
NOT_FOUND = "not_found"
DENIED = "denied"
FAILED = "failed"
CANCELLED = "cancelled"

ALLOWED_TRANSITIONS: dict[str, tuple[str, ...]] = {
    # completed straight from searching: the series is already in the library.
    SEARCHING: (PENDING, NOT_FOUND, COMPLETED, FAILED, CANCELLED),
    PENDING: (APPROVED, DENIED, CANCELLED),
    # approved is the claim; completed when nothing is left to fetch.
    APPROVED: (DOWNLOADING, COMPLETED, FAILED),
    DOWNLOADING: (COMPLETED, FAILED),
    COMPLETED: (),
    NOT_FOUND: (),
    DENIED: (),
    FAILED: (),
    CANCELLED: (),
}

# SenpaiReader may withdraw a request only while nobody has decided it.
CANCELLABLE = (SEARCHING, PENDING)
# From approval on the series has a folder.
WITH_FOLDER = (APPROVED, DOWNLOADING, COMPLETED, FAILED)


def _sources(target: str) -> tuple[str, ...]:
    return tuple(s for s, allowed in ALLOWED_TRANSITIONS.items() if target in allowed)


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


@dataclass(frozen=True)
class SenpaiRequest:
    id: str
    ref: str
    query: str
    requested_by: str
    status: str
    candidates: list[dict]
    chosen: int | None
    manga_id: int | None
    slug: str | None
    title: str | None
    url: str | None
    folder: str | None
    message: str | None
    tg_message_id: int | None
    batch_id: str | None
    jobs_expected: int
    jobs_done: int
    jobs_failed: int
    created_at: str
    updated_at: str

    def to_public(self) -> dict:
        """The item SenpaiReader polls for. Nothing else leaves the panel."""
        url = self.url if (self.url or "").startswith(("https://", "http://")) else None
        return {
            "id": self.id,
            "ref": self.ref,
            "status": self.status,
            "title": self.title,
            "url": url,
            "folder": self.folder if self.status in WITH_FOLDER else None,
            "message": self.message,
        }


def _row(row: sqlite3.Row | None) -> SenpaiRequest | None:
    if row is None:
        return None
    return SenpaiRequest(
        id=row["id"], ref=row["ref"], query=row["query"], requested_by=row["requested_by"],
        status=row["status"], candidates=json.loads(row["candidates"] or "[]"),
        chosen=row["chosen"], manga_id=row["manga_id"], slug=row["slug"], title=row["title"],
        url=row["url"], folder=row["folder"], message=row["message"],
        tg_message_id=row["tg_message_id"], batch_id=row["batch_id"],
        jobs_expected=row["jobs_expected"], jobs_done=row["jobs_done"],
        jobs_failed=row["jobs_failed"], created_at=row["created_at"],
        updated_at=row["updated_at"],
    )


def get(request_id: str) -> SenpaiRequest | None:
    return _row(db.query_one("SELECT * FROM senpai_request WHERE id = ?", (request_id,)))


def get_many(ids: list[str]) -> list[SenpaiRequest]:
    if not ids:
        return []
    rows = db.query(f"SELECT * FROM senpai_request WHERE id IN ({','.join('?' * len(ids))})",
                    tuple(ids))
    found = {r["id"]: _row(r) for r in rows}
    return [found[i] for i in dict.fromkeys(ids) if i in found]


def get_by_batch(batch_id: str) -> SenpaiRequest | None:
    return _row(db.query_one("SELECT * FROM senpai_request WHERE batch_id = ?", (batch_id,)))


def list_by_status(*statuses: str) -> list[SenpaiRequest]:
    rows = db.query(
        f"SELECT * FROM senpai_request WHERE status IN ({','.join('?' * len(statuses))}) "
        "ORDER BY created_at", statuses)
    return [_row(r) for r in rows]


def unsent(older_than_seconds: int) -> list[SenpaiRequest]:
    """Pending requests whose Telegram message never went out (no bot yet, or
    Telegram down), old enough not to be the one being sent right now."""
    cutoff = (datetime.now(timezone.utc) - timedelta(seconds=older_than_seconds)).isoformat()
    rows = db.query("SELECT * FROM senpai_request WHERE status = ? AND tg_message_id IS NULL "
                    "AND updated_at < ? ORDER BY created_at", (PENDING, cutoff))
    return [_row(r) for r in rows]


def create(ref: str, query: str, requested_by: str) -> tuple[SenpaiRequest, bool]:
    """The request filed under ``ref``: a new one in ``searching``, or the one
    already there — same ref, same request, whatever the body says now."""
    timestamp = now_iso()
    with db.tx() as conn:
        existing = conn.execute("SELECT * FROM senpai_request WHERE ref = ?", (ref,)).fetchone()
        if existing is not None:
            return _row(existing), False
        for _ in range(5):
            request_id = secrets.token_hex(6)
            try:
                conn.execute(
                    "INSERT INTO senpai_request(id, ref, query, requested_by, status, "
                    "created_at, updated_at) VALUES(?,?,?,?,?,?,?)",
                    (request_id, ref, query, requested_by, SEARCHING, timestamp, timestamp))
                break
            except sqlite3.IntegrityError:
                # The ref raced in from a concurrent POST, or (vanishingly) the id.
                existing = conn.execute("SELECT * FROM senpai_request WHERE ref = ?",
                                        (ref,)).fetchone()
                if existing is not None:
                    return _row(existing), False
        row = conn.execute("SELECT * FROM senpai_request WHERE id = ?", (request_id,)).fetchone()
    return _row(row), True


def _encode(fields: dict) -> dict:
    return {k: json.dumps(v) if k == "candidates" else v for k, v in fields.items()}


def transition(request_id: str, target: str, **fields) -> SenpaiRequest | None:
    """Move to ``target`` if allowed from the current state, atomically; None
    when it was not (decided already, cancelled, unknown)."""
    sources = _sources(target)
    if not sources:
        return None
    fields = _encode(fields)
    columns = ", ".join(["status = ?", "updated_at = ?", *(f"{k} = ?" for k in fields)])
    cursor = db.execute(
        f"UPDATE senpai_request SET {columns} WHERE id = ? "
        f"AND status IN ({','.join('?' * len(sources))})",
        (target, now_iso(), *fields.values(), request_id, *sources))
    return get(request_id) if cursor.rowcount else None


def update_fields(request_id: str, **fields) -> None:
    fields = _encode(fields)
    if fields:
        db.execute(f"UPDATE senpai_request SET {', '.join(f'{k} = ?' for k in fields)} "
                   "WHERE id = ?", (*fields.values(), request_id))


def count_jobs(batch_id: str, ok: bool, error: str | None = None,
               n: int = 1) -> SenpaiRequest | None:
    """Count ``n`` finished jobs of a downloading request's batch. The first
    failure's reason is kept as the message."""
    if ok:
        cursor = db.execute("UPDATE senpai_request SET jobs_done = jobs_done + ? "
                            "WHERE batch_id = ? AND status = ?", (n, batch_id, DOWNLOADING))
    else:
        cursor = db.execute(
            "UPDATE senpai_request SET jobs_failed = jobs_failed + ?, "
            "message = COALESCE(message, ?) WHERE batch_id = ? AND status = ?",
            (n, error, batch_id, DOWNLOADING))
    return get_by_batch(batch_id) if cursor.rowcount else None
