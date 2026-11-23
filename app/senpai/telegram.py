"""Telegram Bot API: messages with buttons out, button clicks in.

Clicks arrive by long polling (``getUpdates`` held open ~50 s), not by webhook:
the panel runs on a Raspberry Pi behind NAT, and polling needs no open port, no
public name and no certificate. Plain ``requests``, as everywhere else in the
panel: the Bot API is a handful of JSON POSTs.

The bot token is a secret with the power to speak as the bot and read its
chats. It lives in panel.db (``jf_setting``), is never returned by an API, and
never reaches a log: it is part of every URL here, so every error that could
carry the URL is scrubbed before it is raised (``_scrub``), and raised ``from
None`` so a traceback cannot carry the original either.

One poller per panel. The panel is single-process by design (CLAUDE.md), but a
second worker or a second container on the same volume would otherwise both
consume the same updates and each process half the clicks: an exclusive file
lock beside the database decides, and the loser stays quiet.
"""

import logging
import re
import threading

import requests
from filelock import FileLock, Timeout

from app import db
from app.auth import models

logger = logging.getLogger(__name__)

API = "https://api.telegram.org"
SETTING_BOT_TOKEN = "telegram_bot_token"
SETTING_CHAT_ID = "telegram_chat_id"
SETTING_OFFSET = "telegram_update_offset"

POLL_TIMEOUT = 50          # seconds Telegram holds getUpdates open
HTTP_TIMEOUT = 20          # every other call
IDLE_WAIT = 30             # no bot configured: look again this often
ERROR_WAIT = 15            # after a failed poll

CHAT_ID_PATTERN = r"^-?\d{1,20}$"
_BOT_TOKEN = re.compile(r"^\d{3,20}:[A-Za-z0-9_-]{20,100}$")


class TelegramError(RuntimeError):
    """A Bot API call failed. The message never contains the bot token."""


def _scrub(text: str, token: str | None) -> str:
    text = str(text)
    if token:
        text = text.replace(token, "<token>")
    # A token shape anywhere, configured or not (a URL from a previous token).
    return re.sub(r"bot\d{3,20}:[A-Za-z0-9_-]{20,100}", "bot<token>", text)


def valid_bot_token(token: str) -> bool:
    return bool(_BOT_TOKEN.match(token or ""))


def config() -> tuple[str, str] | None:
    """``(bot_token, chat_id)``, or None while the bot is not set up."""
    token = models.get_setting(SETTING_BOT_TOKEN) or ""
    chat = models.get_setting(SETTING_CHAT_ID) or ""
    return (token, chat) if token and chat else None


def chat_id() -> str:
    return models.get_setting(SETTING_CHAT_ID) or ""


def save_config(bot_token: str | None, chat: str) -> None:
    """Store the chat id, and the bot token when one is given. A new token is
    a new bot, whose updates start from zero."""
    with db.tx() as conn:
        if bot_token is not None:
            models.set_setting(SETTING_BOT_TOKEN, bot_token, conn=conn)
            models.set_setting(SETTING_OFFSET, "0", conn=conn)
        models.set_setting(SETTING_CHAT_ID, chat, conn=conn)


def clear_config() -> None:
    with db.tx() as conn:
        for key in (SETTING_BOT_TOKEN, SETTING_CHAT_ID, SETTING_OFFSET):
            models.set_setting(key, "", conn=conn)


def call(method: str, token: str | None = None, http_timeout: float = HTTP_TIMEOUT, **params):
    """One Bot API call; its ``result``, or TelegramError."""
    if token is None:
        conf = config()
        if conf is None:
            raise TelegramError("Bot Telegram non configurato")
        token = conf[0]
    try:
        r = requests.post(f"{API}/bot{token}/{method}", json=params, timeout=http_timeout)
        body = r.json()
    except (requests.RequestException, ValueError) as exc:
        raise TelegramError(_scrub(f"{type(exc).__name__}: {exc}", token)) from None
    if not body.get("ok"):
        raise TelegramError(_scrub(body.get("description") or f"HTTP {r.status_code}", token))
    return body.get("result")


def bot_username(token: str | None = None) -> str:
    return (call("getMe", token=token) or {}).get("username") or ""


def keyboard(rows: list[list[tuple[str, str]]]) -> dict:
    return {"inline_keyboard": [[{"text": text, "callback_data": data} for text, data in row]
                                for row in rows]}


def send(text: str, buttons: list[list[tuple[str, str]]] | None = None) -> int:
    """Send HTML ``text`` to the administrator's chat; the message id."""
    params = {"chat_id": chat_id(), "text": text, "parse_mode": "HTML",
              "disable_web_page_preview": True}
    if buttons:
        params["reply_markup"] = keyboard(buttons)
    return int(call("sendMessage", **params)["message_id"])


def edit(message_id: int, text: str) -> None:
    """Replace a message's text and remove its buttons."""
    try:
        call("editMessageText", chat_id=chat_id(), message_id=message_id, text=text,
             parse_mode="HTML", disable_web_page_preview=True,
             reply_markup={"inline_keyboard": []})
    except TelegramError as exc:
        # Unchanged text is an error to Telegram, and harmless.
        if "not modified" not in str(exc):
            raise


def answer(callback_id: str, text: str = "") -> None:
    try:
        call("answerCallbackQuery", callback_query_id=callback_id, text=text[:190])
    except TelegramError as exc:
        logger.warning("Telegram: answerCallbackQuery failed: %s", exc)


# ── Clicks ────────────────────────────────────────────────────────────────────

def authorised(callback: dict) -> bool:
    """Only the administrator, in their own chat with the bot.

    The configured chat id is the administrator's private chat, whose id is
    their user id: the click must come from that user *and* from that chat. A
    forwarded message or a group the bot was added to answers to neither.
    """
    admin = chat_id()
    sender = str((callback.get("from") or {}).get("id", ""))
    chat = str(((callback.get("message") or {}).get("chat") or {}).get("id", ""))
    return bool(admin) and sender == admin and chat == admin


def handle_update(update: dict, on_click) -> None:
    """Dispatch one update. Every callback is answered, authorised or not, so
    the button stops spinning; anything else is ignored."""
    callback = update.get("callback_query")
    if not callback:
        return
    if not authorised(callback):
        sender = (callback.get("from") or {}).get("id")
        logger.warning("Telegram: click ignored from user %s (not the configured chat)", sender)
        answer(callback["id"], "Non autorizzato")
        return
    try:
        reply = on_click(callback.get("data") or "")
    except Exception:
        logger.exception("Telegram: click handling failed")
        reply = "Errore: vedi i log del pannello"
    answer(callback["id"], reply or "")


def poll_once(on_click) -> int:
    """One getUpdates round; how many updates it processed. The offset is
    saved after each one, so a restart never replays a click."""
    offset = int(models.get_setting(SETTING_OFFSET) or 0)
    updates = call("getUpdates", http_timeout=POLL_TIMEOUT + 10, offset=offset,
                   timeout=POLL_TIMEOUT, allowed_updates=["callback_query"]) or []
    for update in updates:
        try:
            handle_update(update, on_click)
        finally:
            models.set_setting(SETTING_OFFSET, str(int(update["update_id"]) + 1))
    return len(updates)


class Poller:
    """The long-polling loop, on a thread of its own.

    ``on_click(data) -> reply`` decides a click; ``tick()`` runs before every
    poll (it resends messages that never went out). Both come from the service,
    which knows what a request is; this class knows only Telegram.
    """

    def __init__(self, on_click, tick=None):
        self.on_click, self.tick = on_click, tick
        self.stop = threading.Event()
        self.thread: threading.Thread | None = None
        self._lock: FileLock | None = None

    def start(self) -> bool:
        """Start polling unless another process already is. Never blocks."""
        lock = FileLock(f"{db.current_path()}.telegram.lock")
        try:
            lock.acquire(timeout=0)
        except Timeout:
            logger.warning("Telegram: another panel process is polling; this one will not")
            return False
        self._lock = lock
        self.thread = threading.Thread(target=self._run, name="telegram-poller", daemon=True)
        self.thread.start()
        return True

    def close(self) -> None:
        self.stop.set()
        if self._lock is not None:
            self._lock.release()
            self._lock = None

    def _run(self) -> None:
        while not self.stop.is_set():
            if config() is None:
                self.stop.wait(IDLE_WAIT)
                continue
            try:
                if self.tick:
                    self.tick()
                poll_once(self.on_click)
            except TelegramError as exc:
                logger.warning("Telegram: poll failed: %s", exc)
                self.stop.wait(ERROR_WAIT)
            except Exception:
                logger.exception("Telegram: poll loop error")
                self.stop.wait(ERROR_WAIT)
