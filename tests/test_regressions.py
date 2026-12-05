"""Регрессии по находкам ревью: деньги и права."""
from datetime import timedelta
from decimal import Decimal

import pytest

from rada.agent import Agent
from rada.billing import Billing
from rada.metrics import metrics
from rada.profiles import ProfileRegistry
from rada.store import Store, iso, now
from tests.fakes import FakeGateway, FakeGateways, FakeLlm, LostResponseGateway, Outbox

CHAT, OTHER = 101, 202


def make(tmp_path, monkeypatch, gw=None):
    monkeypatch.setenv("SECRETS_DIR", str(tmp_path))
    store = Store(str(tmp_path / "t.sqlite3"))
    profiles = ProfileRegistry("profiles")
    gw = gw or FakeGateway()
    billing = Billing(store, FakeGateways(gw), profiles, FakeLlm(), Outbox(), owner_ids=[999])
    for chat in (CHAT, OTHER):
        store.upsert_customer(chat, "assorta", f"Клиент {chat}")
        store.set_email(chat, f"qa{chat}@example.com")
    return store, profiles, gw, billing


async def subscribe(store, profiles, gw, billing, chat=CHAT, profile_id="assorta", plan="start_mini"):
    profile = profiles.get(profile_id)
    store.upsert_customer(chat, profile_id, f"Клиент {chat}")
    res = await billing.start(chat, profile, profile.plan(plan), "qa@example.com")
    gw.pay(res["payment_id"])
    await billing.tick()
    return store.current_subscription(chat, profile_id)


@pytest.mark.asyncio
async def test_lost_response_does_not_charge_again(tmp_path, monkeypatch):
    gw = LostResponseGateway()
    store, profiles, gw, billing = make(tmp_path, monkeypatch, gw)
    sub = await subscribe(store, profiles, gw, billing)
    store.update_subscription(sub["id"], period_end=iso(now() - timedelta(seconds=1)))
    for _ in range(3):
        await billing.tick()
    assert gw.calls.count("create_payment:autopay") == 1  # одно списание, а не три


@pytest.mark.asyncio
async def test_retry_refused_on_active_subscription(tmp_path, monkeypatch):
    store, profiles, gw, billing = make(tmp_path, monkeypatch)
    sub = await subscribe(store, profiles, gw, billing)
    assert await billing.charge(sub["id"], "retry") is None
    assert "create_payment:autopay" not in gw.calls


@pytest.mark.asyncio
async def test_no_retries_after_autorenew_off(tmp_path, monkeypatch):
    store, profiles, gw, billing = make(tmp_path, monkeypatch)
    sub = await subscribe(store, profiles, gw, billing)
    store.update_subscription(sub["id"], status="past_due", next_retry_at=iso(now() - timedelta(minutes=1)),
                              autorenew=0)
    await billing.tick()
    assert "create_payment:autopay" not in gw.calls


@pytest.mark.asyncio
async def test_one_refund_request_and_recompute_on_decision(tmp_path, monkeypatch):
    store, profiles, gw, billing = make(tmp_path, monkeypatch)
    await subscribe(store, profiles, gw, billing)
    agent = Agent(store, billing, profiles, FakeLlm())
    h = agent._customer_handlers(CHAT, profiles.get("assorta"))
    first = await h["request_refund"]({"reason": "a"})
    second = await h["request_refund"]({"reason": "b"})
    assert first["ok"] and "error" in second  # вторая заявка не создаётся
    # пока заявка ждала, подписку продлили новым платежом — старая заявка устарела
    sub = store.current_subscription(CHAT, "assorta")
    store.update_subscription(sub["id"], period_end=iso(now() - timedelta(seconds=1)))
    await billing.tick()
    approval = store.pending_approvals()[0]
    msg = await agent.decide_refund(approval["id"], 999, True)
    assert "устарела" in msg and "create_refund" not in gw.calls


@pytest.mark.asyncio
async def test_full_refund_only_before_period_starts(tmp_path, monkeypatch):
    store, profiles, gw, billing = make(tmp_path, monkeypatch)
    sub = await subscribe(store, profiles, gw, billing, profile_id="school", plan="group")
    store.update_subscription(sub["id"], period_end=iso(now() + timedelta(days=2)))  # 28 дней уже прошло
    agent = Agent(store, billing, profiles, FakeLlm())
    res = await agent._customer_handlers(CHAT, profiles.get("school"))["request_refund"]({"reason": "x"})
    assert "error" in res


@pytest.mark.asyncio
async def test_pause_limited_per_period(tmp_path, monkeypatch):
    store, profiles, gw, billing = make(tmp_path, monkeypatch)
    await subscribe(store, profiles, gw, billing, profile_id="school", plan="group")
    h = Agent(store, billing, profiles, FakeLlm())._customer_handlers(CHAT, profiles.get("school"))
    assert (await h["pause_subscription"]({"days": 20}))["ok"]
    assert "error" in await h["pause_subscription"]({"days": 20})  # лимит 30 дн. на период
    assert (await h["pause_subscription"]({"days": 10}))["ok"]
    assert "error" in await h["pause_subscription"]({"days": 1})


@pytest.mark.asyncio
async def test_owner_tools_see_only_own_profile(tmp_path, monkeypatch):
    store, profiles, gw, billing = make(tmp_path, monkeypatch)
    await subscribe(store, profiles, gw, billing, chat=CHAT, profile_id="assorta")
    store.upsert_customer(OTHER, "school", "Ученик")
    await subscribe(store, profiles, gw, billing, chat=OTHER, profile_id="school", plan="group")
    agent = Agent(store, billing, profiles, FakeLlm())
    found = await agent._owner_handlers(profiles.get("assorta"))["find_payments"]({"days": 7})
    assert all(p["who"] != "Ученик" for p in found["payments"])


@pytest.mark.asyncio
async def test_tick_survives_broken_subscription(tmp_path, monkeypatch):
    store, profiles, gw, billing = make(tmp_path, monkeypatch)
    good = await subscribe(store, profiles, gw, billing, chat=CHAT)
    bad = await subscribe(store, profiles, gw, billing, chat=OTHER)
    store.update_subscription(bad["id"], plan_code="deleted_plan", period_end=iso(now() - timedelta(seconds=1)))
    store.update_subscription(good["id"], period_end=iso(now() - timedelta(seconds=1)))
    await billing.tick()
    assert gw.calls.count("create_payment:autopay") == 1  # хорошая подписка продлена, несмотря на сломанную


@pytest.mark.asyncio
async def test_rescue_rate_never_above_100(tmp_path, monkeypatch):
    store, profiles, gw, billing = make(tmp_path, monkeypatch)
    sub = await subscribe(store, profiles, gw, billing)
    for _ in range(2):  # два цикла «отказ → спасение»
        store.update_subscription(sub["id"], period_end=iso(now() - timedelta(seconds=1)))
        gw.next_autopay.append({"status": "canceled", "reason": "card_expired"})
        await billing.tick()
        link = await billing.new_link(sub["id"])
        gw.pay(link["payment_id"])
        await billing.tick()
    m = metrics(store, "assorta", 30)
    assert m["failed_renewals"] == 2 and m["rescued"] == 2 and m["rescue_rate"] == 100


@pytest.mark.asyncio
async def test_link_reused_instead_of_new_payment(tmp_path, monkeypatch):
    store, profiles, gw, billing = make(tmp_path, monkeypatch)
    profile = profiles.get("assorta")
    a = await billing.start(CHAT, profile, profile.plan("start_mini"), "q@e.ru")
    b = await billing.start(CHAT, profile, profile.plan("start_mini"), "q@e.ru")
    assert a["payment_id"] == b["payment_id"] and gw.calls.count("create_payment:save") == 1
