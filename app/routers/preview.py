"""Preview: play a title in the browser before downloading it.

``POST /api/preview`` resolves the stream and opens a session; everything else
is addressed by that session's id and by indexes into what it holds, never by
a URL from the client. See ``app/core/preview.py`` for why the browser plays
straight from the video host by default and how the panel relay works.
"""

import asyncio
import logging
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Path, Query, Request
from fastapi.responses import Response
from pydantic import BaseModel, Field

from app.auth.deps import current_user, require
from app.auth.permissions import Permission
from app.config import configured_domain
from app.core import preview

logger = logging.getLogger(__name__)

# The gate of search and metadata: a preview is part of deciding, and a
# requester has to see what they are asking for as much as a downloader does.
router = APIRouter(
    prefix="/api/preview",
    tags=["preview"],
    dependencies=[Depends(require(Permission.REQUEST, Permission.DOWNLOAD, mode="or"))],
)

M3U8 = "application/vnd.apple.mpegurl"
# Playlists change per session and carry upstream tokens: never cached.
NO_STORE = {"Cache-Control": "no-store"}
SID = Path(min_length=16, max_length=64, pattern=r"^[A-Za-z0-9_-]+$")
# The window: ``minutes`` of the title from ``start`` seconds; 0 minutes is all of it.
START = Query(0, ge=0, le=24 * 3600)
MINUTES = Query(0, ge=0, le=preview.MAX_WINDOW_MINUTES)


class PreviewRequest(BaseModel):
    kind: Literal["movie", "episode", "anime"]
    # movie: the film id. episode: the series id. anime: the AnimeUnity title id.
    id: int | None = Field(default=None, ge=1)
    # episode: the StreamingCommunity episode id. anime: the AnimeUnity *video*
    # id — an episode has one video per language.
    episode_id: int | None = Field(default=None, ge=1)


def _base(sid: str) -> str:
    return f"/api/preview/{sid}"


def _session(request: Request, sid: str) -> preview.PreviewSession:
    try:
        return preview.get_session(sid, current_user(request).id)
    except preview.PreviewNotFound as e:
        raise HTTPException(status_code=404, detail=str(e))


@router.post("")
async def open_preview(body: PreviewRequest, request: Request):
    if not body.id:
        raise HTTPException(status_code=422, detail="id obbligatorio")
    if body.kind in ("episode", "anime") and not body.episode_id:
        raise HTTPException(status_code=422, detail="episode_id obbligatorio")
    domain = configured_domain()
    if body.kind != "anime" and not domain:
        raise HTTPException(status_code=409, detail="Nessun dominio configurato")
    try:
        session = await asyncio.to_thread(
            preview.open_session, body.kind, current_user(request).id, domain,
            title_id=body.id, episode_id=body.episode_id,
        )
    except Exception as e:
        logger.warning("Preview of %s %s/%s failed: %s", body.kind, body.id, body.episode_id, e)
        raise HTTPException(status_code=502, detail=f"Anteprima non disponibile: {e}")
    base = _base(session.id)
    return {
        **session.summary(),
        "master": f"{base}/master.m3u8",
        "master_via_panel": f"{base}/master.m3u8?via=panel",
    }


@router.get("/{sid}/master.m3u8")
async def master(request: Request, sid: str = SID,
                 via: Literal["direct", "panel"] = Query("direct"),
                 start: int = START, minutes: int = MINUTES):
    session = _session(request, sid)
    text = preview.master_playlist(session, via, _base(sid), start, minutes)
    return Response(text, media_type=M3U8, headers=NO_STORE)


@router.get("/{sid}/media/{n}.m3u8")
async def media(request: Request, sid: str = SID, n: int = Path(ge=0, le=64),
                via: Literal["direct", "panel"] = Query("panel"),
                start: int = START, minutes: int = MINUTES):
    session = _session(request, sid)
    try:
        text = await asyncio.to_thread(preview.media_playlist, session, n, _base(sid),
                                       via, start, minutes)
    except preview.PreviewNotFound as e:
        raise HTTPException(status_code=404, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=502, detail=str(e))
    return Response(text, media_type=M3U8, headers=NO_STORE)


@router.get("/{sid}/key/{n}")
async def key(request: Request, sid: str = SID, n: int = Path(ge=0, le=64)):
    session = _session(request, sid)
    try:
        data = await asyncio.to_thread(preview.fetch_key, session, n)
    except preview.PreviewNotFound as e:
        raise HTTPException(status_code=404, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=502, detail=str(e))
    return Response(data, media_type="application/octet-stream", headers=NO_STORE)


@router.get("/{sid}/seg/{n}/{i}")
async def segment(request: Request, sid: str = SID, n: int = Path(ge=0, le=64),
                  i: int = Path(ge=0, le=100_000)):
    session = _session(request, sid)
    try:
        data = await asyncio.to_thread(preview.fetch_segment, session, n, i)
    except preview.PreviewNotFound as e:
        raise HTTPException(status_code=404, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=502, detail=str(e))
    # Still encrypted: hls.js decrypts with the key above.
    return Response(data, media_type="video/mp2t", headers={"Cache-Control": "private, max-age=3600"})
