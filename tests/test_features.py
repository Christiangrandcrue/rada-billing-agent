"""Удержание, смена тарифа, счета юрлицам, аудит потерь, выручка под риском, чат на сайте."""
from datetime import timedelta
from decimal import Decimal

import pytest

from rada.agent import Agent
from rada.audit import audit_text, run_audit
from rada.billing import Billing
from rada.metrics import risk_forecast
from rada.profiles import ProfileRegistry
from rada.store import Store, iso, now
from tests.fakes import FakeLlm, FakeGateways, InvoiceGateway, Outbox

CHAT = 303


def make(tmp_path, monkeypatch):
    monkeypatch.setenv("SECRETS_DIR", str(tmp_path))
    store = Store(str(tmp_path / "t.sqlite3"))
    profiles = ProfileRegistry("profiles")
    gw = InvoiceGateway()
    billing = Billing(store, FakeGateways(gw), profiles, FakeLlm(), Outbox(), owner_ids=[999])
    store.upsert_customer(CHAT, "assorta", "Тест")
    store.set_email(CHAT, "qa@example.com")
    return store, profiles, gw, billing, Agent(store, billing, profiles, FakeLlm())


async def subscribe(store, profiles, gw, billing, plan="start"):
    p = profiles.get("assorta")
    res = await billing.start(CHAT, p, p.plan(plan), "qa@example.com")
    gw.pay(res["payment_id"])
    await billing.tick()
    return store.current_subscription(CHAT, "assorta")


@pytest.mark.asyncio
async def test_cancel_offers_cheaper_plan_first_then_retains(tmp_path, monkeypatch):
    store, profiles, gw, billing, agent = make(tmp_path, monkeypatch)
    await subscribe(store, profiles, gw, billing, "start")
    h = agent._customer_handlers(CHAT, profiles.get("assorta"))
    first = await h["cancel_autorenew"]({})
    assert "offer" in first and first["offer"]["cheaper_plan"]["code"] == "ads"
    assert store.current_subscription(CHAT, "assorta")["autorenew"] == 1  # ещё не отменено
    res = await h["change_plan"]({"plan_code": "ads"})
    assert res["ok"]
    assert store.one("SELECT COUNT(*) n FROM events WHERE kind='retained'")["n"] == 1
    # следующее продление — уже по новому тарифу
    sub = store.current_subscription(CHAT, "assorta")
    store.update_subscription(sub["id"], period_end=iso(now() - timedelta(seconds=1)))
    await billing.tick()
    sub = store.current_subscription(CHAT, "assorta")
    assert sub["plan_code"] == "ads" and sub["pending_plan"] is None
    renewal = store.one("SELECT * FROM payments WHERE kind='renewal'")
    assert Decimal(renewal["amount"]) == Decimal("3990.00")


@pytest.mark.asyncio
async def test_cancel_confirmed_after_refusal(tmp_path, monkeypatch):
    store, profiles, gw, billing, agent = make(tmp_path, monkeypatch)
    await subscribe(store, profiles, gw, billing, "start")
    h = agent._customer_handlers(CHAT, profiles.get("assorta"))
    await h["cancel_autorenew"]({})
    done = await h["cancel_autorenew"]({"confirmed": True})
    assert done["ok"] and store.current_subscription(CHAT, "assorta")["autorenew"] == 0


@pytest.mark.asyncio
async def test_invoice_for_company_activates_and_renews_by_invoice(tmp_path, monkeypatch):
    store, profiles, gw, billing, agent = make(tmp_path, monkeypatch)
    h = agent._customer_handlers(CHAT, profiles.get("assorta"))
    bad = await h["issue_invoice"]({"plan_code": "start", "company_name": "ООО Ромашка", "inn": "123"})
    assert "error" in bad
    res = await h["issue_invoice"]({"plan_code": "start", "company_name": "ООО Ромашка", "inn": "7707083893"})
    assert res["ok"] and res["_buttons"][0]["url"].startswith("https://")
    gw.invoices["in-1"]["status"] = "succeeded"
    await billing.tick()
    sub = store.current_subscription(CHAT, "assorta")
    assert sub["status"] == "active" and sub["billing_mode"] == "invoice" and sub["autorenew"] == 1
    # за 3 дня до конца — новый счёт сам, без списания с карты
    store.update_subscription(sub["id"], period_end=iso(now() + timedelta(days=2)))
    await billing.tick()
    assert gw.calls.count("create_invoice") == 2 and "create_payment:autopay" not in gw.calls


@pytest.mark.asyncio
async def test_loss_audit_groups_reasons(tmp_path, monkeypatch):
    gw = InvoiceGateway()
    a = await run_audit(gw, 30)
    assert a["canceled"]["n"] == 3 and a["groups"]["retry"]["n"] == 1 and a["groups"]["new_card"]["n"] == 1
    text = audit_text(a, "Assorta")
    assert "отрабатываю сама: 2 отказа" in text


@pytest.mark.asyncio
async def test_risk_forecast_flags_expiring_card(tmp_path, monkeypatch):
    store, profiles, gw, billing, agent = make(tmp_path, monkeypatch)
    sub = await subscribe(store, profiles, gw, billing, "start_mini")
    store.update_subscription(sub["id"], period_end=iso(now() + timedelta(days=3)),
                              card_exp=(now() - timedelta(days=40)).strftime("%Y-%m"))  # срок карты кончился до продления
    r = risk_forecast(store, profiles, "assorta", 7)
    assert r["count"] == 1 and "карта истечёт до продления" in r["items"][0]["risks"]


@pytest.mark.asyncio
async def test_web_chat_goes_through_bot(tmp_path, monkeypatch, aiohttp_client=None):
    from aiohttp.test_utils import TestClient, TestServer
    from rada.telegram import WebOutbox
    from rada.web import build_app, web_chat_id
    store, profiles, gw, billing, agent = make(tmp_path, monkeypatch)
    outbox = WebOutbox()
    seen = []

    class FakeBot:
        async def _handle(self, upd):
            seen.append(upd)
            outbox.push(upd["message"]["chat"]["id"], "привет")

    app = build_app(store, profiles, ["bot"], bot=FakeBot(), outbox=outbox)
    async with TestClient(TestServer(app)) as client:
        sess = "a" * 32
        r = await client.post("/api/chat", json={"session": sess, "text": "Здравствуйте", "profile": "assorta"})
        assert r.status == 200
        import asyncio
        await asyncio.sleep(0.05)
        inbox = await (await client.get(f"/api/inbox?session={sess}&after=0")).json()
        assert inbox["messages"][0]["text"] == "привет"
        assert seen[0]["message"]["chat"]["id"] == web_chat_id(sess) < -10 ** 12
        bad = await client.post("/api/chat", json={"session": "../../etc", "text": "x"})
        assert bad.status == 400


@pytest.mark.asyncio
async def test_invoice_renewal_not_repeated_every_tick(tmp_path, monkeypatch):
    store, profiles, gw, billing, agent = make(tmp_path, monkeypatch)
    h = agent._customer_handlers(CHAT, profiles.get("assorta"))
    await h["issue_invoice"]({"plan_code": "start", "company_name": "ООО Ромашка", "inn": "7707083893"})
    gw.invoices["in-1"]["status"] = "succeeded"
    await billing.tick()
    sub = store.current_subscription(CHAT, "assorta")
    store.update_subscription(sub["id"], period_end=iso(now() + timedelta(days=2)))
    await billing.tick()               # выставлен счёт на продление
    gw.invoices["in-2"]["status"] = "canceled"  # не оплатили, истёк
    for _ in range(5):
        await billing.tick()
    assert gw.calls.count("create_invoice") == 2  # не чаще раза в сутки, а не на каждом тике


@pytest.mark.asyncio
async def test_retention_step_cannot_be_skipped(tmp_path, monkeypatch):
    store, profiles, gw, billing, agent = make(tmp_path, monkeypatch)
    await subscribe(store, profiles, gw, billing, "start")
    h = agent._customer_handlers(CHAT, profiles.get("assorta"))
    res = await h["cancel_autorenew"]({"confirmed": True})
    assert "offer" in res  # даже с confirmed=true сначала предложение остаться
    assert (await h["cancel_autorenew"]({"confirmed": True}))["ok"]
    assert store.current_subscription(CHAT, "assorta")["pending_plan"] is None


@pytest.mark.asyncio
async def test_new_link_uses_next_period_plan(tmp_path, monkeypatch):
    store, profiles, gw, billing, agent = make(tmp_path, monkeypatch)
    sub = await subscribe(store, profiles, gw, billing, "start")
    h = agent._customer_handlers(CHAT, profiles.get("assorta"))
    await h["cancel_autorenew"]({})
    await h["change_plan"]({"plan_code": "ads"})
    link = await billing.new_link(sub["id"])
    assert link["amount"].startswith("3 990")


@pytest.mark.asyncio
async def test_pagination_stops_on_repeated_cursor():
    from rada.yookassa import CancellationReader, Gateway

    class LoopMcp:
        calls = 0

        async def call(self, name, args):
            LoopMcp.calls += 1
            return {"items": [{"id": "x", "status": "succeeded", "amount": {"value": "1.00"}}], "next_cursor": "same"}

    gw = Gateway(LoopMcp(), CancellationReader("", "", None))
    items = await gw.list_all_payments(max_items=500)
    assert len(items) == 1 and LoopMcp.calls <= 2


@pytest.mark.asyncio
async def test_retention_counted_when_agent_offers_pause_itself(tmp_path, monkeypatch):
    monkeypatch.setenv("SECRETS_DIR", str(tmp_path))
    store = Store(str(tmp_path / "t.sqlite3"))
    profiles = ProfileRegistry("profiles")
    gw = InvoiceGateway()
    billing = Billing(store, FakeGateways(gw), profiles, FakeLlm(), Outbox(), owner_ids=[999])
    store.upsert_customer(CHAT, "school", "Ученик")
    store.set_email(CHAT, "qa@example.com")
    p = profiles.get("school")
    res = await billing.start(CHAT, p, p.plan("group"), "qa@example.com")
    gw.pay(res["payment_id"])
    await billing.tick()
    agent = Agent(store, billing, profiles, FakeLlm())
    store.remember(CHAT, "user", "Хочу отменить подписку, нет времени")
    h = agent._customer_handlers(CHAT, p, "Давай заморозим на 14 дней")
    assert (await h["pause_subscription"]({"days": 14}))["ok"]
    assert store.one("SELECT COUNT(*) n FROM events WHERE kind='retained'")["n"] == 1
