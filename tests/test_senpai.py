"""SenpaiReader's manga requests: token, API, search, Telegram, download.

No network: MangaWorld and the Bot API are replaced, and the service's worker
pool runs its work inline so every test reads the state it caused.
"""

import logging
from types import SimpleNamespace

import pytest

from app.core import mangaworld
from app.senpai import auth, models, service, telegram
from tests.conftest import ALL, enable_open_mode, make_user, session_for

BOT = "123456:" + "A" * 35
ADMIN = "1001"
BASE = "/api/integrations/senpai"


def _manga(manga_id=1708, name="One Piece", volumes=(1, 2), loose=1):
    chapters = []
    for v in volumes:
        for k in (1, 2):
            n = len(chapters) + 1
            chapters.append({"id": f"{n:024x}", "number": str(n), "label": f"Capitolo {n}",
                             "volume": v, "date": None})
    for _ in range(loose):
        n = len(chapters) + 1
        chapters.append({"id": f"{n:024x}", "number": str(n), "label": f"Capitolo {n}",
                         "volume": None, "date": None})
    return {"id": manga_id, "slug": name.lower().replace(" ", "-"), "name": name,
            "year": "1997", "status": "In corso", "url": f"https://www.mangaworld.me/manga/{manga_id}/x/",
            "chapters": chapters, "volume_covers": {}, "poster": None}


class FakeTelegram:
    """The Bot API, recorded. ``updates`` is what getUpdates hands out next."""

    def __init__(self):
        self.calls, self.updates, self.next_id = [], [], 42

    def __call__(self, method, token=None, http_timeout=None, **params):
        self.calls.append((method, params))
        if method == "sendMessage":
            self.next_id += 1
            return {"message_id": self.next_id}
        if method == "getMe":
            return {"username": "senpai_bot"}
        if method == "getUpdates":
            updates, self.updates = self.updates, []
            return updates
        return True

    def sent(self, method):
        return [p for m, p in self.calls if m == method]


@pytest.fixture
def tg(monkeypatch):
    fake = FakeTelegram()
    monkeypatch.setattr(telegram, "call", fake)
    telegram.save_config(BOT, ADMIN)
    return fake


@pytest.fixture
def source(monkeypatch, tmp_path):
    """MangaWorld: ``titles`` by id, ``results`` for every search."""
    state = SimpleNamespace(titles={1708: _manga(), 2278: _manga(2278, "Berserk", (1,), 0)},
                            results=None, estimate={"bytes": 6_550_000_000, "sampled": 5})
    state.results = [{"id": i, "slug": t["slug"], "name": t["name"]} for i, t in state.titles.items()]
    monkeypatch.setattr(mangaworld, "search", lambda q, page=1: {"results": state.results})
    monkeypatch.setattr(mangaworld, "get_manga",
                        lambda manga_id, slug, fresh=False: state.titles[manga_id])

    def estimate(manga):
        if isinstance(state.estimate, Exception):
            raise state.estimate
        return state.estimate

    monkeypatch.setattr(mangaworld, "estimate_size", estimate)
    monkeypatch.setattr(service, "_library", lambda: str(tmp_path / "lib"))
    monkeypatch.setattr(service, "_submit", lambda fn, *a: fn(*a))
    return state


@pytest.fixture
def senpai(client):
    """A client holding SenpaiReader's token, in open mode (the usual setup)."""
    enable_open_mode()
    client.headers["Authorization"] = f"Bearer {auth.generate_token()}"
    return client


def _post(client, ref="r1", query="one piece", requested_by="mario"):
    return client.post(f"{BASE}/requests", json={"ref": ref, "query": query,
                                                 "requested_by": requested_by})


def _click(data, sender=ADMIN, chat=ADMIN):
    return {"update_id": 7, "callback_query": {
        "id": "cb1", "data": data, "from": {"id": int(sender)},
        "message": {"message_id": 43, "chat": {"id": int(chat)}}}}


# ── The token ─────────────────────────────────────────────────────────────────

def test_no_wrong_or_revoked_token_means_401(client, source, tg):
    enable_open_mode()                          # open mode lets everyone in, but not here
    assert client.get(f"{BASE}/requests?ids=x").status_code == 401   # no token stored at all
    token = auth.generate_token()
    assert client.get(f"{BASE}/requests").status_code == 401
    assert client.get(f"{BASE}/requests", headers={"Authorization": "Bearer nope"}).status_code == 401
    assert client.get(f"{BASE}/requests", headers={"Authorization": f"Basic {token}"}).status_code == 401
    assert client.get(f"{BASE}/requests", headers={"Authorization": f"Bearer {token}"}).status_code == 200
    auth.revoke_token()
    assert client.get(f"{BASE}/requests", headers={"Authorization": f"Bearer {token}"}).status_code == 401


def test_a_panel_session_is_not_the_token(client, source, tg):
    auth.generate_token()
    user = make_user("admin2", "jf-admin2", ALL)
    session_for(client, user.id)
    assert client.get(f"{BASE}/requests").status_code == 401
    assert _post(client).status_code == 401
    assert client.delete(f"{BASE}/requests/{'0' * 12}").status_code == 401


def test_the_token_is_stored_hashed_and_shown_once(client, tg):
    enable_open_mode()
    r = client.post("/api/senpai/token")
    token = r.json()["token"]
    from app.auth import models as auth_models
    assert token not in (auth_models.get_setting(auth.SETTING_TOKEN_HASH) or "")
    status = client.get("/api/senpai/status").json()
    assert status["has_token"] is True and token not in str(status) and BOT not in str(status)


# ── The API ───────────────────────────────────────────────────────────────────

def test_posting_the_same_ref_is_the_same_request(senpai, source, tg):
    first = _post(senpai)
    assert first.status_code == 202
    again = _post(senpai, query="something else entirely")
    assert again.status_code == 202 and again.json()["id"] == first.json()["id"]
    assert len(tg.sent("sendMessage")) == 1          # searched and proposed once


@pytest.mark.parametrize("query", ["x", "y" * 81, "   "])
def test_a_query_must_be_2_to_80_characters(senpai, source, tg, query):
    assert _post(senpai, query=query).status_code == 422


def test_reading_mixed_ids_omits_the_unknown(senpai, source, tg):
    a = _post(senpai, ref="a").json()["id"]
    b = _post(senpai, ref="b", query="berserk").json()["id"]
    r = senpai.get(f"{BASE}/requests", params={"ids": f"{b},ffffffffffff,{a},not-an-id"})
    items = r.json()["items"]
    assert [i["id"] for i in items] == [b, a]
    assert set(items[0]) == {"id", "ref", "status", "title", "url", "folder", "message"}
    assert items[0]["status"] == "pending" and items[0]["folder"] is None


def test_cancelling_204_409_404(senpai, source, tg, stub_jobs):
    rid = _post(senpai).json()["id"]
    assert senpai.delete(f"{BASE}/requests/{rid}").status_code == 204
    assert senpai.delete(f"{BASE}/requests/{rid}").status_code == 204     # already cancelled
    assert models.get(rid).status == models.CANCELLED
    assert senpai.delete(f"{BASE}/requests/{'f' * 12}").status_code == 404

    other = _post(senpai, ref="r2").json()["id"]
    service.approve(other, 1)
    assert senpai.delete(f"{BASE}/requests/{other}").status_code == 409


# ── Search and estimate ───────────────────────────────────────────────────────

def test_nothing_found_is_not_found_with_a_message_and_no_buttons(senpai, source, tg):
    source.results = []
    rid = _post(senpai).json()["id"]
    item = senpai.get(f"{BASE}/requests", params={"ids": rid}).json()["items"][0]
    assert (item["status"], item["message"]) == ("not_found", "Non trovato su MangaWorld")
    [message] = tg.sent("sendMessage")
    assert "reply_markup" not in message and "Nessun risultato" in message["text"]


def test_candidates_carry_their_shape_size_and_buttons(senpai, source, tg):
    rid = _post(senpai).json()["id"]
    request = models.get(rid)
    assert request.status == "pending" and request.tg_message_id == 43
    [message] = tg.sent("sendMessage")
    text = message["text"]
    assert "One Piece (1997)" in text and "2 volumi, 5 capitoli (1 non ancora in un volume)" in text
    assert "≈ 6,1 GB, stima su 5 capitoli" in text and "Spazio libero:" in text
    assert "https://www.mangaworld.me/manga/1708/x/" in text
    buttons = [b["callback_data"] for row in message["reply_markup"]["inline_keyboard"] for b in row]
    assert buttons == [f"a:{rid}:1", f"a:{rid}:2", f"d:{rid}"]
    assert all(len(b.encode()) <= 64 for b in buttons)


@pytest.mark.parametrize("estimate", [None, RuntimeError("cdn down")])
def test_a_failed_estimate_still_sends_the_proposal(senpai, source, tg, estimate):
    source.estimate = estimate
    _post(senpai)
    [message] = tg.sent("sendMessage")
    assert message["text"].count("dimensione non disponibile") == 2


def test_a_series_already_in_the_library_is_completed_without_asking(senpai, source, tg, tmp_path):
    folder = tmp_path / "lib" / "Berserk"
    folder.mkdir(parents=True)
    (folder / "Berserk - Vol. 001.cbz").write_bytes(b"x")
    rid = _post(senpai, query="berserk").json()["id"]
    item = senpai.get(f"{BASE}/requests", params={"ids": rid}).json()["items"][0]
    assert (item["status"], item["folder"], item["title"]) == ("completed", "Berserk", "Berserk")
    assert tg.sent("sendMessage") == []


def test_user_text_is_escaped_in_the_message(senpai, source, tg):
    _post(senpai, query='<b>One</b> & "Piece"', requested_by="<script>")
    text = tg.sent("sendMessage")[0]["text"]
    assert "&lt;b&gt;One&lt;/b&gt; &amp; &quot;Piece&quot;" in text
    assert "&lt;script&gt;" in text and "<script>" not in text


def test_without_a_bot_the_proposal_waits_and_goes_out_later(senpai, source, monkeypatch):
    fake = FakeTelegram()
    monkeypatch.setattr(telegram, "call", fake)
    rid = _post(senpai).json()["id"]
    assert models.get(rid).status == "pending" and fake.calls == []
    telegram.save_config(BOT, ADMIN)
    monkeypatch.setattr(models, "unsent", lambda older_than_seconds: [models.get(rid)])
    service.tick()
    assert len(fake.sent("sendMessage")) == 1 and models.get(rid).tg_message_id == 43


# ── Telegram clicks ───────────────────────────────────────────────────────────

def test_a_click_from_anyone_else_is_answered_and_ignored(senpai, source, tg, stub_jobs, caplog):
    rid = _post(senpai).json()["id"]
    tg.updates = [_click(f"a:{rid}:1", sender="666", chat="666"),
                  _click(f"a:{rid}:1", sender="666", chat=ADMIN)]
    with caplog.at_level(logging.WARNING):
        telegram.poll_once(service.on_click)
    assert models.get(rid).status == "pending" and stub_jobs == []
    assert [a["text"] for a in tg.sent("answerCallbackQuery")] == ["Non autorizzato"] * 2
    assert "click ignored from user 666" in caplog.text


def test_approving_downloads_volumes_and_loose_chapters(senpai, source, tg, stub_jobs):
    rid = _post(senpai).json()["id"]
    tg.updates = [_click(f"a:{rid}:1")]
    telegram.poll_once(service.on_click)

    item = senpai.get(f"{BASE}/requests", params={"ids": rid}).json()["items"][0]
    assert (item["status"], item["title"], item["folder"]) == ("downloading", "One Piece", "One Piece")
    kinds = [(name, args[3] if name == "submit_manga_volume" else args[3]["number"])
             for name, args, _ in stub_jobs]
    assert kinds == [("submit_manga_volume", 1), ("submit_manga_volume", 2),
                     ("submit_manga_chapter", "5")]
    assert {kw["fmt"] for _, _, kw in stub_jobs} == {"cbz"}
    assert {kw["batch_id"] for _, _, kw in stub_jobs} == {models.get(rid).batch_id}
    assert tg.sent("answerCallbackQuery")[0]["text"] == "Approvato"
    [edit] = tg.sent("editMessageText")
    assert "Approvato: <b>One Piece</b>, download avviato" in edit["text"]
    assert edit["reply_markup"] == {"inline_keyboard": []}


def test_a_second_click_does_nothing(senpai, source, tg, stub_jobs):
    rid = _post(senpai).json()["id"]
    tg.updates = [_click(f"a:{rid}:1")]
    telegram.poll_once(service.on_click)
    tg.updates = [_click(f"a:{rid}:2"), _click(f"d:{rid}")]
    telegram.poll_once(service.on_click)
    assert len(stub_jobs) == 3 and models.get(rid).status == "downloading"
    assert [a["text"] for a in tg.sent("answerCallbackQuery")][1:] == ["Richiesta già decisa"] * 2
    assert len(tg.sent("editMessageText")) == 1


def test_denying(senpai, source, tg, stub_jobs):
    rid = _post(senpai).json()["id"]
    tg.updates = [_click(f"d:{rid}")]
    telegram.poll_once(service.on_click)
    assert models.get(rid).status == "denied" and stub_jobs == []
    assert "Rifiutato" in tg.sent("editMessageText")[0]["text"]


def test_cancelling_from_senpai_updates_the_message_and_drops_the_buttons(senpai, source, tg,
                                                                           stub_jobs):
    rid = _post(senpai).json()["id"]
    senpai.delete(f"{BASE}/requests/{rid}")
    [edit] = tg.sent("editMessageText")
    assert "Annullata da SenpaiReader" in edit["text"]
    assert edit["reply_markup"] == {"inline_keyboard": []} and edit["message_id"] == 43
    tg.updates = [_click(f"a:{rid}:1")]
    telegram.poll_once(service.on_click)
    assert stub_jobs == [] and models.get(rid).status == "cancelled"


def test_the_offset_is_saved_so_a_restart_replays_nothing(senpai, source, tg):
    rid = _post(senpai).json()["id"]
    tg.updates = [dict(_click(f"d:{rid}"), update_id=99)]
    telegram.poll_once(service.on_click)
    assert tg.sent("getUpdates")[0]["offset"] == 0
    telegram.poll_once(service.on_click)
    assert tg.sent("getUpdates")[1]["offset"] == 100


def test_unknown_button_data_is_refused(tg):
    assert service.on_click("a:../../x:1") == "Pulsante non valido"
    assert service.on_click(f"a:{'0' * 12}:1") == "Richiesta non trovata"


# ── Completion ────────────────────────────────────────────────────────────────

def _finish(request_id, *statuses):
    batch = models.get(request_id).batch_id
    for status in statuses:
        service.on_job_finished(SimpleNamespace(batch_id=batch, status=status,
                                                error="HTTP 503 su https://x/y?token=abc"))


def test_the_request_completes_with_its_batch(senpai, source, tg, stub_jobs):
    rid = _post(senpai).json()["id"]
    service.approve(rid, 1)
    _finish(rid, "done", "done")
    assert models.get(rid).status == "downloading"
    _finish(rid, "done")
    item = senpai.get(f"{BASE}/requests", params={"ids": rid}).json()["items"][0]
    assert (item["status"], item["folder"], item["message"]) == ("completed", "One Piece", None)
    assert "Completato" in tg.sent("editMessageText")[-1]["text"]


def test_one_failed_file_fails_the_request_with_a_readable_reason(senpai, source, tg, stub_jobs):
    rid = _post(senpai).json()["id"]
    service.approve(rid, 1)
    _finish(rid, "done", "error", "done")
    item = senpai.get(f"{BASE}/requests", params={"ids": rid}).json()["items"][0]
    assert item["status"] == "failed"
    assert item["message"] == "1 di 3 file non scaricati: HTTP 503 su https://x/y"   # no query string


def test_a_series_complete_on_disk_by_approval_time_needs_no_download(senpai, source, tg,
                                                                      stub_jobs, monkeypatch):
    rid = _post(senpai).json()["id"]
    monkeypatch.setattr(mangaworld, "chapters_on_disk",
                        lambda root, manga: [c["id"] for c in manga["chapters"]])
    service.approve(rid, 1)
    assert models.get(rid).status == "completed" and stub_jobs == []


def test_a_restart_fails_what_was_running_and_resumes_searches(senpai, source, tg, stub_jobs):
    downloading = _post(senpai, ref="d").json()["id"]
    service.approve(downloading, 1)
    searching, _ = models.create("s", "berserk", "")
    service.reconcile()
    assert models.get(downloading).status == "failed"
    assert "riavvio" in models.get(downloading).message
    assert models.get(searching.id).status == "pending"


# ── Telegram settings and secrecy ─────────────────────────────────────────────

def test_the_bot_token_is_checked_and_never_shown(client, tg):
    enable_open_mode()
    telegram.clear_config()
    r = client.put("/api/senpai/telegram", json={"bot_token": BOT, "chat_id": ADMIN})
    assert r.status_code == 200 and r.json()["bot"] == "senpai_bot"
    assert BOT not in r.text and BOT not in client.get("/api/senpai/status").text
    # Blank keeps the stored token; a malformed one is refused.
    assert client.put("/api/senpai/telegram", json={"chat_id": "2002"}).status_code == 200
    assert telegram.config() == (BOT, "2002")
    assert client.put("/api/senpai/telegram", json={"bot_token": "nope", "chat_id": ADMIN}).status_code == 400


def test_a_network_error_never_carries_the_bot_token(monkeypatch):
    import requests

    telegram.save_config(BOT, ADMIN)

    def boom(url, **kwargs):
        raise requests.ConnectionError(f"Max retries exceeded with url: {url}")

    monkeypatch.setattr(telegram.requests, "post", boom)
    with pytest.raises(telegram.TelegramError) as caught:
        telegram.call("getMe")
    assert BOT not in str(caught.value) and "<token>" in str(caught.value)
    assert caught.value.__cause__ is None and caught.value.__suppress_context__


def test_one_poller_per_panel(tmp_path):
    first, second = telegram.Poller(lambda d: ""), telegram.Poller(lambda d: "")
    first.stop.set()                     # the thread exits at once: only the lock matters
    assert first.start() is True
    try:
        assert second.start() is False
    finally:
        first.close()


# ── The size estimate itself ──────────────────────────────────────────────────

def test_the_estimate_samples_spread_chapters_and_measures_pages(monkeypatch):
    manga = _manga(volumes=range(1, 11), loose=0)            # 20 chapters
    asked = []

    def pages(manga_id, slug, chapter_id):
        asked.append(chapter_id)
        return [f"https://cdn.mangaworld.me/c/{chapter_id}/{n}.jpg" for n in range(1, 21)]

    class Session:
        headers = {}

        def head(self, url, **kw):
            assert kw["allow_redirects"] is False
            return SimpleNamespace(status_code=200, headers={"content-length": "500000"})

        def close(self):
            pass

    monkeypatch.setattr(mangaworld, "chapter_pages", pages)
    monkeypatch.setattr(mangaworld.requests, "Session", Session)
    result = mangaworld.estimate_size(manga)
    ids = [c["id"] for c in manga["chapters"]]
    assert asked == [ids[0], ids[5], ids[10], ids[14], ids[19]]   # start, middle, end
    assert result == {"bytes": 500000 * 20 * 20, "sampled": 5, "pages_per_chapter": 20.0,
                      "bytes_per_page": 500000.0}


def test_the_estimate_falls_back_to_get_and_gives_up_on_nothing(monkeypatch):
    manga = _manga(volumes=(1,), loose=0)
    monkeypatch.setattr(mangaworld, "chapter_pages",
                        lambda *a: ["https://cdn.mangaworld.me/c/1.jpg"])

    class NoLength:
        headers = {}

        def head(self, url, **kw):
            return SimpleNamespace(status_code=200, headers={})

        def get(self, url, **kw):
            return SimpleNamespace(status_code=200, content=b"x" * 1000)

        def close(self):
            pass

    monkeypatch.setattr(mangaworld.requests, "Session", NoLength)
    assert mangaworld.estimate_size(manga)["bytes_per_page"] == 1000

    def unreadable(*a):
        raise RuntimeError("Pagina su un host inatteso: evil.example")

    monkeypatch.setattr(mangaworld, "chapter_pages", unreadable)
    assert mangaworld.estimate_size(manga) is None
