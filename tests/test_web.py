"""HTTP-слой стенда: кривой ввод не роняет сервер в 500, профили не переключаются молча, ссылки не кешируются."""
import asyncio
from decimal import Decimal
from pathlib import Path

import pytest
from aiohttp.test_utils import TestClient, TestServer

from rada.profiles import ProfileRegistry
from rada.store import Store
from rada.telegram import WebOutbox
from rada.web import build_app, query_int, web_chat_id
from rada.web import describe as describe_raw

SESS = "b" * 32


class FakeBot:
    def __init__(self, outbox):
        self.outbox = outbox
        self.seen = []

    async def _handle(self, upd):
        self.seen.append(upd)
        chat = (upd.get("message") or upd.get("callback_query", {}).get("message", {}))["chat"]
        self.outbox.push(chat["id"], "ответ: https://pay.test/x")


def make(tmp_path, monkeypatch, public=True):
    monkeypatch.setenv("SECRETS_DIR", str(tmp_path))
    monkeypatch.setenv("PUBLIC_DASHBOARD", "1" if public else "0")
    monkeypatch.delenv("DEFAULT_PROFILE", raising=False)
    gen = tmp_path / "gen"
    gen.mkdir()
    # профиль тестировщиков qa-* — копия школы под другим id
    src = Path("profiles/school.yaml").read_text(encoding="utf-8")
    (gen / "qa-tester.yaml").write_text(src.replace("id: school", "id: qa-tester", 1), encoding="utf-8")
    profiles = ProfileRegistry("profiles", str(gen))
    assert "qa-tester" in profiles.profiles
    store = Store(str(tmp_path / "t.sqlite3"))
    outbox = WebOutbox()
    bot = FakeBot(outbox)
    app = build_app(store, profiles, ["radabot"], bot=bot, outbox=outbox)
    return app, store, bot


async def settle():
    await asyncio.sleep(0.02)


# ---------------------------------------------------------------- п.1: JSON не объект
@pytest.mark.asyncio
@pytest.mark.parametrize("url", ["/api/chat", "/api/action"])
@pytest.mark.parametrize("body", ["[]", "null", '"x"', "1", "true", '[{"session": "bbbb"}]'])
async def test_non_object_json_is_400_not_500(tmp_path, monkeypatch, url, body):
    app, _, _ = make(tmp_path, monkeypatch)
    async with TestClient(TestServer(app)) as client:
        r = await client.post(url, data=body, headers={"Content-Type": "application/json"})
        assert r.status == 400


@pytest.mark.asyncio
@pytest.mark.parametrize("url", ["/api/chat", "/api/action"])
async def test_broken_json_is_400(tmp_path, monkeypatch, url):
    app, _, _ = make(tmp_path, monkeypatch)
    async with TestClient(TestServer(app)) as client:
        r = await client.post(url, data="{not json", headers={"Content-Type": "application/json"})
        assert r.status == 400
        r = await client.post(url, data=b"\xff\xfe", headers={"Content-Type": "application/json"})
        assert r.status == 400


# ---------------------------------------------------------------- п.3: только application/json
@pytest.mark.asyncio
@pytest.mark.parametrize("url", ["/api/chat", "/api/action"])
@pytest.mark.parametrize("ctype", ["text/plain", "application/x-www-form-urlencoded", "multipart/form-data", None])
async def test_cross_site_simple_post_rejected(tmp_path, monkeypatch, url, ctype):
    app, _, bot = make(tmp_path, monkeypatch)
    body = '{"session": "%s", "text": "привет", "data": "x"}' % SESS
    headers = {"Content-Type": ctype} if ctype else {}
    async with TestClient(TestServer(app)) as client:
        r = await client.post(url, data=body.encode(), headers=headers, skip_auto_headers=["Content-Type"])
        assert r.status == 415
    assert bot.seen == []


@pytest.mark.asyncio
async def test_json_with_charset_accepted(tmp_path, monkeypatch):
    app, _, bot = make(tmp_path, monkeypatch)
    async with TestClient(TestServer(app)) as client:
        r = await client.post("/api/chat", data=('{"session": "%s", "text": "привет", "profile": "assorta"}' % SESS).encode(),
                              headers={"Content-Type": "application/json; charset=utf-8"})
        assert r.status == 200
        await settle()
    assert bot.seen and bot.seen[0]["message"]["text"] == "привет"


# ---------------------------------------------------------------- п.2: числа из query
@pytest.mark.parametrize("raw,expected", [
    ("²", 7), ("٣", 7), ("³⁴", 7), ("1e3", 7), ("-5", 7), (" 5", 7), ("5\n", 7), ("", 7), (None, 7),
    ("9" * 30, 7), ("12", 12), ("0", 0),
])
def test_query_int(raw, expected):
    assert query_int(raw, 7) == expected


def test_query_int_bounds():
    assert query_int("0", 30, 1, 365) == 1
    assert query_int("100000", 30, 1, 365) == 365


@pytest.mark.asyncio
@pytest.mark.parametrize("value", ["²", "٣", "1e3", "-1", "", pytest.param("9" * 5000, id="5000-digits"), "%C2%B2"])
async def test_unicode_digits_in_query_not_500(tmp_path, monkeypatch, value):
    app, _, _ = make(tmp_path, monkeypatch)
    async with TestClient(TestServer(app)) as client:
        r = await client.get("/api/inbox", params={"session": SESS, "after": value})
        assert r.status == 200 and (await r.json())["messages"] == []
        r = await client.get("/api/metrics", params={"days": value})
        assert r.status == 200
        assert (await r.json())["metrics"]["days"] == 30


# ---------------------------------------------------------------- п.3: inbox не кешируется
@pytest.mark.asyncio
async def test_inbox_no_store(tmp_path, monkeypatch):
    app, _, _ = make(tmp_path, monkeypatch)
    async with TestClient(TestServer(app)) as client:
        await client.post("/api/chat", json={"session": SESS, "text": "привет", "profile": "assorta"})
        await settle()
        r = await client.get(f"/api/inbox?session={SESS}&after=0")
        assert r.status == 200
        assert r.headers.get("Cache-Control") == "no-store"
        assert "pay.test" in (await r.json())["messages"][0]["text"]
        bad = await client.get("/api/inbox?session=zzz")
        assert bad.status == 400 and bad.headers.get("Cache-Control") == "no-store"


@pytest.mark.asyncio
async def test_session_with_trailing_newline_rejected(tmp_path, monkeypatch):
    app, _, _ = make(tmp_path, monkeypatch)
    async with TestClient(TestServer(app)) as client:
        r = await client.get("/api/inbox", params={"session": SESS + "\n"})
        assert r.status == 400
        r = await client.post("/api/chat", json={"session": SESS + "\n", "text": "x"})
        assert r.status == 400


# ---------------------------------------------------------------- п.3: профиль сессии
@pytest.mark.asyncio
@pytest.mark.parametrize("bad_profile", ["", "nonexistent", None, 42, ["school"], "qa-tester"])
async def test_bad_profile_keeps_bound_company(tmp_path, monkeypatch, bad_profile):
    app, store, bot = make(tmp_path, monkeypatch)
    chat = web_chat_id(SESS)
    async with TestClient(TestServer(app)) as client:
        r = await client.post("/api/chat", json={"session": SESS, "text": "/start", "profile": "school"})
        assert r.status == 200
        await settle()
        assert bot.seen[-1]["message"]["text"] == "/start school"
        store.upsert_customer(chat, "school", "Гость сайта")  # так делает настоящий бот на /start
        body = {"session": SESS, "text": "сколько стоит?"}
        if bad_profile is not None:
            body["profile"] = bad_profile
        r = await client.post("/api/chat", json=body)
        assert r.status == 200
        await settle()
        assert store.customer(chat)["profile_id"] == "school"  # не стала молча Assorta
        body["text"] = "/start"
        r = await client.post("/api/chat", json=body)
        await settle()
        assert bot.seen[-1]["message"]["text"] == "/start school"


@pytest.mark.asyncio
async def test_valid_profile_switches_company(tmp_path, monkeypatch):
    app, store, bot = make(tmp_path, monkeypatch)
    chat = web_chat_id(SESS)
    store.upsert_customer(chat, "school", "Гость сайта")
    async with TestClient(TestServer(app)) as client:
        await client.post("/api/chat", json={"session": SESS, "text": "привет", "profile": "assorta"})
        await settle()
    assert store.customer(chat)["profile_id"] == "assorta"


@pytest.mark.asyncio
async def test_new_session_without_profile_gets_default(tmp_path, monkeypatch):
    app, store, bot = make(tmp_path, monkeypatch)
    async with TestClient(TestServer(app)) as client:
        await client.post("/api/chat", json={"session": SESS, "text": "/start", "profile": "nope"})
        await settle()
    assert bot.seen[-1]["message"]["text"] == "/start assorta"


@pytest.mark.asyncio
@pytest.mark.parametrize("text,profile", [
    ("/start qa-tester", "assorta"), ("/start", "qa-tester"), ("/START qa-tester", ""), ("/start@radabot qa-tester", ""),
])
async def test_qa_profiles_not_reachable_from_public_chat(tmp_path, monkeypatch, text, profile):
    app, store, bot = make(tmp_path, monkeypatch)
    async with TestClient(TestServer(app)) as client:
        await client.post("/api/chat", json={"session": SESS, "text": text, "profile": profile})
        await settle()
    sent = bot.seen[-1]["message"]["text"]
    assert "qa-" not in sent and sent == "/start assorta"


@pytest.mark.asyncio
async def test_session_bound_to_qa_profile_moves_to_default(tmp_path, monkeypatch):
    app, store, bot = make(tmp_path, monkeypatch)
    chat = web_chat_id(SESS)
    store.upsert_customer(chat, "qa-tester", "Гость сайта")
    async with TestClient(TestServer(app)) as client:
        await client.post("/api/chat", json={"session": SESS, "text": "привет", "profile": "qa-tester"})
        await settle()
        assert store.customer(chat)["profile_id"] == "assorta"
        store.upsert_customer(chat, "qa-tester", "Гость сайта")
        await client.post("/api/chat", json={"session": SESS, "text": "/start"})
        await settle()
    assert bot.seen[-1]["message"]["text"] == "/start assorta"


@pytest.mark.asyncio
async def test_metrics_hide_qa_profile_and_raw_connect_ids(tmp_path, monkeypatch):
    app, store, _ = make(tmp_path, monkeypatch)
    store.event("c-048db8", "subscribed", 1, Decimal("1923.66"))  # демо-сервис из /connect уже удалён
    store.event("assorta", "rescued", 2, Decimal("990"), minutes=0)
    store.event("qa-tester", "subscribed", 3, Decimal("100"))
    async with TestClient(TestServer(app)) as client:
        d = await (await client.get("/api/metrics?profile=qa-tester")).json()
        assert all(c["id"] != "qa-tester" for c in d["clients"])
        assert all(f["client"] != "Онлайн-школа «Слово»" or "qa" not in f["text"] for f in d["feed"])
        assert {c["id"]: c["retries"] for c in d["clients"]} == {"assorta": 3, "school": 2}
        clients = {f["client"] for f in d["feed"]}
        assert "c-048db8" not in clients and "клиент из /connect" in clients
        texts = " ".join(f["text"] for f in d["feed"]).replace("\xa0", " ")
        assert "1 923,66 ₽" in texts and "меньше чем за минуту" in texts and "через 0 мин" not in texts


def test_describe_plurals():
    import json

    def ev(kind, amount=None, **data):
        return {"kind": kind, "amount": amount, "data": json.dumps(data)}

    def describe(e, profiles):
        return describe_raw(e, profiles).replace("\xa0", " ")  # тысячи — неразрывным пробелом

    assert "не прошла 1 оплата" in describe(ev("audit", "500", canceled=1, agent_n=1, agent_rub=500.0), None)
    assert "не прошли 2 оплаты на 1 500 ₽" in describe(ev("audit", "1500", canceled=2, agent_n=1, agent_rub=1923.66), None)
    assert "1 923,66 ₽" in describe(ev("audit", "1500", canceled=2, agent_n=1, agent_rub=1923.66), None)
    assert "через 5 минут" in describe(ev("rescued", "990", minutes=5), None)
    assert "через 1 минуту" in describe(ev("rescued", "990", minutes=1), None)
    assert "на 2 дня" in describe(ev("paused", days=2), None)
    assert "1 тариф," in describe(ev("client_connected", plans=1), None)


def test_describe_new_event_kinds():
    import json
    from rada.web import describe

    def ev(kind, col=None, **data):
        return {"kind": kind, "amount": col, "data": json.dumps(data) if data else None}

    def txt(e):
        return describe(e, None).replace("\xa0", " ")

    # как пишет billing: сумма в колонке amount, дата уже человеческая
    assert txt(ev("renewal_reminder", "990.00", date="8 декабря")) == \
        "Напомнила за 3 дня: 8 декабря продлю за 990 ₽, отключить — одной кнопкой (376-ФЗ)"
    # и вариант с amount/date в data (ISO-дата → «8 декабря»)
    assert txt(ev("renewal_reminder", None, amount="1923.66", date="2026-12-08T09:00:00+00:00")) == \
        "Напомнила за 3 дня: 8 декабря продлю за 1 923,66 ₽, отключить — одной кнопкой (376-ФЗ)"
    assert txt(ev("handoff")) == "Передала вопрос клиента владельцу"
    assert txt(ev("autopay_reconciled", "990.00")) == \
        "Ответ ЮKassa потерялся — нашла платёж в истории магазина, второго списания нет"
    assert txt(ev("autopay_unknown", error="timeout")) == \
        "ЮKassa не ответила на списание — сверяю по истории, вслепую не повторяю"
    assert txt(ev("autopay_error", "990.00", error="500")) == "Техническая ошибка ЮKassa — денег не списано, повтор позже"
    assert txt(ev("expired", "990.00", unpaid=True)) == "Подписка закрыта без оплаты"
    assert txt(ev("expired", "990.00", unpaid=False)) == "Подписка закончилась"
    assert txt(ev("demo_fast_forward")) == "Демо: время промотано до даты продления"
    assert describe(ev("tick_internal"), None) is None
