from datetime import timedelta
from decimal import Decimal

import pytest

from rada.agent import Agent
from rada.billing import Billing
from rada.profiles import ProfileRegistry
from rada.store import Store, iso, now, parse
from tests.fakes import FakeGateway, FakeGateways, FakeLlm, Outbox

CHAT = 101


@pytest.fixture()
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("SECRETS_DIR", str(tmp_path))
    store = Store(str(tmp_path / "t.sqlite3"))
    profiles = ProfileRegistry("profiles")
    gw, out = FakeGateway(), Outbox()
    billing = Billing(store, FakeGateways(gw), profiles, FakeLlm(), out, owner_ids=[999])
    store.upsert_customer(CHAT, "assorta", "Тест")
    store.set_email(CHAT, "qa@example.com")
    return store, profiles, gw, out, billing


async def subscribe(store, profiles, gw, billing, card_exp=None):
    profile = profiles.get("assorta")
    res = await billing.start(CHAT, profile, profile.plan("start_mini"), "qa@example.com")
    gw.pay(res["payment_id"], card_exp=card_exp)
    await billing.tick()
    return store.current_subscription(CHAT, "assorta")


@pytest.mark.asyncio
async def test_first_payment_saves_card_and_activates(env):
    store, profiles, gw, out, billing = env
    sub = await subscribe(store, profiles, gw, billing)
    assert sub["status"] == "active"
    assert sub["payment_method_id"] == "pm-1"
    assert parse(sub["period_end"]) > now() + timedelta(days=29)
    assert gw.calls[0] == "create_payment:save"


@pytest.mark.asyncio
async def test_renewal_succeeds_without_human(env):
    store, profiles, gw, out, billing = env
    sub = await subscribe(store, profiles, gw, billing)
    store.update_subscription(sub["id"], period_end=iso(now() - timedelta(seconds=1)))
    await billing.tick()
    sub = store.subscription(sub["id"])
    assert sub["status"] == "active"
    assert "create_payment:autopay" in gw.calls
    assert parse(sub["period_end"]) > now() + timedelta(days=29)


@pytest.mark.asyncio
async def test_insufficient_funds_schedules_retry_and_explains(env):
    store, profiles, gw, out, billing = env
    sub = await subscribe(store, profiles, gw, billing)
    store.update_subscription(sub["id"], period_end=iso(now() - timedelta(seconds=1)))
    gw.next_autopay.append({"status": "canceled", "reason": "insufficient_funds"})
    await billing.tick()
    sub = store.subscription(sub["id"])
    assert sub["status"] == "past_due"
    assert sub["last_reason"] == "insufficient_funds"
    retry_at = parse(sub["next_retry_at"])
    assert timedelta(hours=23) < retry_at - now() < timedelta(hours=25)  # тактика профиля: через 24 ч
    texts = [t for c, t, _ in out.sent if c == CHAT]
    assert any("Списание не прошло" in t for t in texts)
    assert any(c == 999 and "Сорвалось продление" in t for c, t, _ in out.sent)  # владелец в курсе


@pytest.mark.asyncio
async def test_expired_card_asks_new_card_without_retry(env):
    store, profiles, gw, out, billing = env
    sub = await subscribe(store, profiles, gw, billing)
    store.update_subscription(sub["id"], period_end=iso(now() - timedelta(seconds=1)))
    gw.next_autopay.append({"status": "canceled", "reason": "card_expired"})
    await billing.tick()
    sub = store.subscription(sub["id"])
    assert sub["next_retry_at"] is None  # повтор по истёкшей карте бесполезен
    buttons = [b for c, t, rows in out.sent if c == CHAT and rows for row in rows for b in row]
    assert any(b.get("data", "").startswith("link:") for b in buttons)


@pytest.mark.asyncio
async def test_no_double_charge_for_same_attempt(env):
    store, profiles, gw, out, billing = env
    sub = await subscribe(store, profiles, gw, billing)
    store.update_subscription(sub["id"], period_end=iso(now() - timedelta(seconds=1)))
    gw.next_autopay.append({"status": "pending"})
    first = await billing.charge(sub["id"], "renewal")
    second = await billing.charge(sub["id"], "renewal")
    assert first is not None and second is None
    assert gw.calls.count("create_payment:autopay") == 1


@pytest.mark.asyncio
async def test_rescue_is_counted_when_paid_after_failure(env):
    store, profiles, gw, out, billing = env
    sub = await subscribe(store, profiles, gw, billing)
    store.update_subscription(sub["id"], period_end=iso(now() - timedelta(seconds=1)))
    gw.next_autopay.append({"status": "canceled", "reason": "card_expired"})
    await billing.tick()
    link = await billing.new_link(sub["id"])
    gw.pay(link["payment_id"], method="pm-2")
    await billing.tick()
    sub = store.subscription(sub["id"])
    assert sub["status"] == "active" and sub["payment_method_id"] == "pm-2"
    rescued = store.all("SELECT * FROM events WHERE kind='rescued'")
    assert len(rescued) == 1 and Decimal(rescued[0]["amount"]) == Decimal("1990.00")


@pytest.mark.asyncio
async def test_warns_before_card_expires(env):
    store, profiles, gw, out, billing = env
    exp = (now() + timedelta(days=5)).strftime("%Y-%m")  # карта истекает раньше продления через 30 дней
    await subscribe(store, profiles, gw, billing, card_exp=exp)
    assert any("Оплатить заранее новой картой" in str(rows) for c, t, rows in out.sent if c == CHAT)
    assert store.one("SELECT COUNT(*) n FROM events WHERE kind='card_warning'")["n"] == 1


@pytest.mark.asyncio
async def test_refund_needs_owner_and_amount_is_computed(env):
    store, profiles, gw, out, billing = env
    await subscribe(store, profiles, gw, billing)
    agent = Agent(store, billing, profiles, FakeLlm())
    h = agent._customer_handlers(CHAT, profiles.get("assorta"))
    res = await h["request_refund"]({"reason": "не пользуюсь"})
    assert res["status"] == "передано владельцу на решение"
    assert "create_refund" not in gw.calls  # без владельца денег не возвращаем
    approval = store.pending_approvals()[0]
    msg = await agent.decide_refund(approval["id"], 999, True)
    assert "Готово" in msg and "create_refund" in gw.calls
    assert gw.refunds[0]["amount"] <= Decimal("1990.00")
    # повторное нажатие кнопки ничего не делает
    again = await agent.decide_refund(approval["id"], 999, True)
    assert "уже принято" in again and gw.calls.count("create_refund") == 1


@pytest.mark.asyncio
async def test_agent_cannot_choose_amount(env):
    store, profiles, gw, out, billing = env
    agent = Agent(store, billing, profiles, FakeLlm())
    h = agent._customer_handlers(CHAT, profiles.get("assorta"))
    res = await h["start_subscription"]({"plan_code": "start_mini", "amount": "1.00"})
    assert res["amount"].startswith("1 990")  # сумма из тарифа, а не из аргументов модели
    bad = await h["start_subscription"]({"plan_code": "free"})
    assert "error" in bad and "next" in bad  # ошибка с подсказкой модели
