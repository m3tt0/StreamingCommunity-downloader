"""SenpaiReader's API, and the panel's settings for it.

``/api/integrations/senpai/*`` is SenpaiReader's: bearer token only, outside the
session middleware (``deps.TOKEN_PREFIXES``), so neither a signed-in browser nor
an open-mode visitor reaches it without the token. ``/api/senpai/*`` is the
panel's own Settings pane, MANAGE_SETTINGS like the MCP token it mirrors.
"""

import asyncio
import re

from fastapi import APIRouter, Depends, HTTPException, Path, Query, Response
from pydantic import BaseModel, Field, field_validator

from app.auth.deps import require
from app.auth.permissions import Permission
from app.senpai import auth, models, service, telegram

ID_PATTERN = r"^[0-9a-f]{12}$"
MAX_IDS = 200

api = APIRouter(prefix="/api/integrations/senpai", tags=["senpai"],
                dependencies=[Depends(auth.require_token)])


class NewRequest(BaseModel):
    ref: str = Field(min_length=1, max_length=128)
    query: str
    requested_by: str = Field(default="", max_length=80)

    @field_validator("query")
    @classmethod
    def _query(cls, value: str) -> str:
        value = " ".join(value.split())
        if not 2 <= len(value) <= 80:
            raise ValueError("query: da 2 a 80 caratteri")
        return value

    @field_validator("ref", "requested_by")
    @classmethod
    def _printable(cls, value: str) -> str:
        if any(ord(ch) < 32 for ch in value):
            raise ValueError("caratteri di controllo non ammessi")
        return value.strip()


@api.post("/requests", status_code=202)
async def create_request(body: NewRequest):
    """File a request, or return the one already filed under ``ref``."""
    request, _ = await asyncio.to_thread(service.create, body.ref, body.query, body.requested_by)
    return {"id": request.id, "status": request.status}


@api.get("/requests")
async def list_requests(ids: str = Query(default="", max_length=MAX_IDS * 13)):
    wanted = [i for i in (part.strip() for part in ids.split(",")) if re.match(ID_PATTERN, i)]
    found = await asyncio.to_thread(models.get_many, wanted[:MAX_IDS])
    return {"items": [r.to_public() for r in found]}


@api.delete("/requests/{request_id}", status_code=204)
async def cancel_request(request_id: str = Path(..., pattern=ID_PATTERN)):
    try:
        await asyncio.to_thread(service.cancel, request_id)
    except LookupError:
        raise HTTPException(status_code=404, detail="Richiesta non trovata")
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=f"Richiesta non annullabile: {exc}")
    return Response(status_code=204)


# ── The panel's settings ──────────────────────────────────────────────────────

panel = APIRouter(prefix="/api/senpai", tags=["senpai"],
                  dependencies=[Depends(require(Permission.MANAGE_SETTINGS))])


@panel.get("/status")
async def status():
    """Never the tokens: the service token is stored hashed, the bot token is a
    secret the panel uses and does not show."""
    def read():
        conf = telegram.config()
        return {"has_token": auth.has_token(),
                "telegram": {"configured": conf is not None, "chat_id": telegram.chat_id() or None},
                "open": len(models.list_by_status(models.SEARCHING, models.PENDING))}
    return await asyncio.to_thread(read)


@panel.post("/token")
async def regenerate_token():
    return {"token": await asyncio.to_thread(auth.generate_token)}


@panel.delete("/token")
async def revoke_token():
    await asyncio.to_thread(auth.revoke_token)
    return {"ok": True}


class TelegramSettings(BaseModel):
    # None or empty: keep the bot token already stored.
    bot_token: str | None = Field(default=None, max_length=200)
    chat_id: str = Field(pattern=telegram.CHAT_ID_PATTERN)


@panel.put("/telegram")
async def save_telegram(body: TelegramSettings):
    """Verified with getMe before it is stored: a typo should fail here, not
    when the first request arrives."""
    token = (body.bot_token or "").strip() or None

    def save():
        check = token or (telegram.config() or ("", ""))[0]
        if not check:
            raise HTTPException(status_code=400, detail="Inserisci il token del bot")
        if token is not None and not telegram.valid_bot_token(token):
            raise HTTPException(status_code=400, detail="Il token del bot non ha il formato di @BotFather")
        try:
            name = telegram.bot_username(check)
        except telegram.TelegramError as exc:
            raise HTTPException(status_code=400, detail=f"Telegram rifiuta il token: {exc}")
        telegram.save_config(token, body.chat_id)
        return {"bot": name, "chat_id": body.chat_id}

    return await asyncio.to_thread(save)


@panel.post("/telegram/test")
async def test_telegram():
    def send():
        try:
            telegram.send("✅ SC Panel: le richieste di SenpaiReader arriveranno qui.")
        except telegram.TelegramError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        return {"ok": True}
    return await asyncio.to_thread(send)


@panel.delete("/telegram")
async def clear_telegram():
    await asyncio.to_thread(telegram.clear_config)
    return {"ok": True}
