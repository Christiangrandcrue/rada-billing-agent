"""Агент Рада: разговор с клиентом и с владельцем.

Модель решает, ЧТО сделать, но не может нарушить правила денег:
- сумму никогда не задаёт модель — только тариф из профиля или расчёт кода;
- автосписание — только по согласию клиента, данному при первой оплате;
- возврат — только после кнопки владельца;
- ошибки инструментов возвращаются модели с подсказкой, что делать дальше.
"""
from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from decimal import ROUND_DOWN, Decimal
from typing import Any, Dict, List, Optional

from .billing import Billing, human_date
from .llm import Llm
from .profiles import REASON_HUMAN, Profile, ProfileRegistry, fmt_rub
from .store import Store, iso, now, parse
from .yookassa import Gateway

EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[a-zA-Zа-яА-Я]{2,}$")


def _fn(name: str, description: str, properties: Optional[Dict[str, Any]] = None,
        required: Optional[List[str]] = None) -> Dict[str, Any]:
    return {"type": "function", "function": {
        "name": name, "description": description,
        "parameters": {"type": "object", "properties": properties or {}, "required": required or []}}}


CUSTOMER_TOOLS = [
    _fn("get_status", "Текущая подписка клиента: тариф, статус, до какого числа, карта, последняя ошибка оплаты."),
    _fn("list_plans", "Тарифы сервиса с ценами. Цены называй только из этого списка."),
    _fn("save_email", "Сохранить почту клиента для чеков (обязательна перед оплатой).",
        {"email": {"type": "string"}}, ["email"]),
    _fn("start_subscription", "Создать оплату тарифа с чеком и сохранением карты для автопродления. "
        "Сумма берётся из тарифа автоматически — не передавай её.",
        {"plan_code": {"type": "string", "description": "код тарифа из list_plans"}}, ["plan_code"]),
    _fn("pay_now", "Клиент просит списать оплату прямо сейчас по сохранённой карте (после отказа)."),
    _fn("new_payment_link", "Ссылка для оплаты другой картой (истекла карта, банк отказал, нужен родитель и т.п.)."),
    _fn("schedule_retry", "Договориться о дате повторного списания по сохранённой карте. "
        "Дата не позже допустимого срока из правил.",
        {"date": {"type": "string", "description": "ГГГГ-ММ-ДД"}}, ["date"]),
    _fn("request_refund", "Оформить заявку на возврат. Сумму рассчитает система по правилам сервиса; "
        "решение принимает владелец. Не обещай клиенту, что возврат одобрят.",
        {"reason": {"type": "string", "description": "причина словами клиента"}}, ["reason"]),
    _fn("pause_subscription", "Заморозить подписку (если сервис разрешает): срок продления сдвигается.",
        {"days": {"type": "integer"}}, ["days"]),
    _fn("cancel_autorenew", "Отключить автопродление: подписка доработает до конца оплаченного срока."),
    _fn("resume_autorenew", "Снова включить автопродление."),
]

OWNER_TOOLS = [
    _fn("find_payments", "Поиск платежей в ЮKassa по фильтрам (MCP get_payments). Возвращает компактный список "
        "с именами клиентов. Нечёткие критерии («крупные», «вчерашние неудачные») переводи в фильтры сам.",
        {"status": {"type": "string", "enum": ["pending", "succeeded", "canceled"]},
         "days": {"type": "integer", "description": "за сколько последних дней, по умолчанию 7"},
         "min_amount": {"type": "number"}, "max_amount": {"type": "number"}}),
    _fn("overview", "Сводка за период: продления, сорвавшиеся и спасённые оплаты в рублях, возвраты, чеки.",
        {"days": {"type": "integer", "description": "по умолчанию 30"}}),
    _fn("subscribers", "Список подписчиков со статусами (кто активен, у кого просрочка и почему)."),
    _fn("pending_approvals", "Заявки на возврат, ждущие решения владельца."),
    _fn("failure_reason", "Причина отказа конкретного платежа по его id.", {"payment_id": {"type": "string"}},
        ["payment_id"]),
]


class Agent:
    def __init__(self, store: Store, gateway: Gateway, billing: Billing, profiles: ProfileRegistry, llm: Llm,
                 demo_mode: bool = True):
        self.store = store
        self.gw = gateway
        self.billing = billing
        self.profiles = profiles
        self.llm = llm
        self.demo_mode = demo_mode

    # ------------------------------------------------------------ промпты
    @staticmethod
    def _today() -> str:
        return (now() + timedelta(hours=3)).strftime("%Y-%m-%d")

    def customer_prompt(self, profile: Profile) -> str:
        return f"""Ты — Рада, ИИ-помощник по оплатам сервиса «{profile.name}» ({profile.about}).
Ты ведёшь подписку клиента: оплата тарифа, автопродление, отказы оплаты, возвраты.
Тон: {profile.voice}
Правила этого сервиса (обязательны):
{profile.rules}
Жёсткие правила:
- Суммы и цены называй только из инструментов. Никогда не придумывай суммы, даты и id.
- Перед оплатой нужна почта для чека: если её нет — спроси и сохрани через save_email.
- Списывать без согласия клиента нельзя. Возвраты решает владелец — не обещай одобрение.
- Если инструмент вернул ошибку, следуй подсказке в поле next или объясни клиенту по-человечески.
- Отвечай по-русски, коротко. Ссылки на оплату система добавит кнопкой — не вставляй URL в текст.
Сегодня {self._today()} (МСК)."""

    def owner_prompt(self, profile: Profile) -> str:
        return f"""Ты — Рада, ИИ-агент по оплатам сервиса «{profile.name}». С тобой говорит владелец.
Отвечай как финансовый ассистент: цифры, кто, сколько, почему, что делаем. Коротко, по-русски.
Данные бери только из инструментов, ничего не выдумывай. Суммы — в рублях.
Сегодня {self._today()} (МСК)."""

    # ------------------------------------------------------------ клиент
    async def reply_customer(self, chat_id: int, profile: Profile, text: str) -> Dict[str, Any]:
        h = self._customer_handlers(chat_id, profile)
        history = self.store.recall(chat_id)
        result = await self.llm.run(self.customer_prompt(profile), history, text, CUSTOMER_TOOLS, h, "customer")
        self.store.remember(chat_id, "user", text)
        self.store.remember(chat_id, "assistant", result["text"])
        return result

    def _customer_handlers(self, chat_id: int, profile: Profile):
        store, billing = self.store, self.billing

        def sub():
            return store.current_subscription(chat_id, profile.id)

        async def get_status(_: Dict[str, Any]) -> Dict[str, Any]:
            s = sub()
            if not s:
                return {"subscription": None, "hint": "подписки нет — предложи тарифы"}
            plan = profile.plan(s["plan_code"])
            return {"plan": plan.title, "price": fmt_rub(plan.price), "status": s["status"],
                    "paid_until": human_date(parse(s["period_end"])), "autorenew": bool(s["autorenew"]),
                    "card": f"•••• {s['card_last4']}" if s["card_last4"] else None,
                    "last_failure": REASON_HUMAN.get(s["last_reason"] or "", s["last_reason"]),
                    "next_retry": human_date(parse(s["next_retry_at"])) if s["next_retry_at"] else None}

        async def list_plans(_: Dict[str, Any]) -> Dict[str, Any]:
            return {"plans": [{"code": p.code, "title": p.title, "price": fmt_rub(p.price),
                               "period_days": p.period_days, "about": p.summary} for p in profile.plans.values()]}

        async def save_email(a: Dict[str, Any]) -> Dict[str, Any]:
            email = str(a.get("email", "")).strip()
            if not EMAIL_RE.match(email):
                return {"error": "почта выглядит неверно", "next": "попроси клиента написать почту ещё раз"}
            store.set_email(chat_id, email)
            return {"ok": True}

        async def start_subscription(a: Dict[str, Any]) -> Dict[str, Any]:
            customer = store.customer(chat_id)
            if not customer or not customer["email"]:
                return {"error": "нет почты для чека", "next": "спроси почту и вызови save_email"}
            code = str(a.get("plan_code", ""))
            if code not in profile.plans:
                return {"error": f"нет тарифа {code}", "next": "вызови list_plans и уточни выбор у клиента"}
            plan = profile.plan(code)
            res = await billing.start(chat_id, profile, plan, customer["email"])
            if "error" in res:
                return res
            return {"ok": True, "amount": res["amount"], "plan": plan.title,
                    "_buttons": [{"text": f"💳 Оплатить {res['amount']}", "url": res["url"]}],
                    "note": "кнопка оплаты уже прикреплена к сообщению; карта сохранится для автопродления"}

        async def pay_now(_: Dict[str, Any]) -> Dict[str, Any]:
            s = sub()
            if not s or s["status"] != "past_due":
                return {"error": "сейчас нечего списывать", "next": "уточни у клиента, что он хочет"}
            pay = await billing.charge(s["id"], "retry")
            if pay is None:
                return {"error": "эта попытка уже выполнялась", "next": "предложи оплату другой картой"}
            return {"status": pay.get("status"), "hint": "результат клиенту сообщит система отдельным сообщением"}

        async def new_payment_link(_: Dict[str, Any]) -> Dict[str, Any]:
            s = sub()
            if not s:
                return {"error": "подписки нет", "next": "предложи выбрать тариф"}
            res = await billing.new_link(s["id"])
            return {"ok": True, "amount": res["amount"],
                    "_buttons": [{"text": f"💳 Оплатить {res['amount']}", "url": res["url"]}]}

        async def schedule_retry(a: Dict[str, Any]) -> Dict[str, Any]:
            s = sub()
            if not s or s["status"] != "past_due":
                return {"error": "переносить нечего — просрочки нет"}
            try:
                day = datetime.strptime(str(a.get("date")), "%Y-%m-%d").replace(hour=9, tzinfo=timezone.utc)
            except ValueError:
                return {"error": "дата в формате ГГГГ-ММ-ДД", "next": "уточни дату у клиента"}
            limit = (parse(s["failed_at"]) or now()) + timedelta(days=profile.retry.max_delay_days)
            if day > limit:
                return {"error": f"позже {human_date(limit)} перенести нельзя",
                        "next": f"предложи дату до {human_date(limit)} или оплату другой картой"}
            if day < now():
                day = now() + timedelta(minutes=1)
            store.update_subscription(s["id"], next_retry_at=iso(day), agreed_at=iso(now()))
            store.event(profile.id, "agreement", chat_id, profile.plan(s["plan_code"]).price, date=iso(day))
            return {"ok": True, "retry_on": human_date(day)}

        async def request_refund(a: Dict[str, Any]) -> Dict[str, Any]:
            s = sub()
            if not s or s["status"] not in ("active", "past_due", "paused"):
                return {"error": "нет оплаченной подписки для возврата"}
            paid = store.last_paid(s["id"])
            if not paid:
                return {"error": "не нашла оплаченный платёж"}
            plan = profile.plan(s["plan_code"])
            already = await self.gw.refunded_total(paid["id"])
            available = Decimal(paid["amount"]) - already
            if profile.refund_mode == "prorate":
                left = max(0, ((parse(s["period_end"]) or now()) - now()).days)
                amount = (Decimal(paid["amount"]) * left / plan.period_days).quantize(Decimal("0.01"), ROUND_DOWN)
                calc = f"{left} из {plan.period_days} дн. не использовано"
            else:
                amount, calc = available, "полный возврат за неначатый период"
            amount = min(amount, available)
            if amount <= 0:
                return {"error": "возвращать нечего: период использован или уже возвращён"}
            approval_id = store.add_approval("refund", chat_id, {
                "sub_id": s["id"], "payment_id": paid["id"], "amount": f"{amount:.2f}",
                "reason": str(a.get("reason", ""))[:200], "calc": calc})
            store.event(profile.id, "refund_requested", chat_id, amount, approval=approval_id)
            customer = store.customer(chat_id)
            await billing.tell_owners(
                profile,
                f"Заявка на возврат №{approval_id}: {customer['name'] or chat_id}, {fmt_rub(amount)} "
                f"({calc}). Причина: «{a.get('reason', '')}». Уже возвращено: {fmt_rub(already)}.",
                [[{"text": f"✅ Вернуть {fmt_rub(amount)}", "data": f"ap:{approval_id}:yes"},
                  {"text": "✖️ Отказать", "data": f"ap:{approval_id}:no"}]])
            return {"ok": True, "amount": fmt_rub(amount), "calc": calc, "status": "передано владельцу на решение"}

        async def pause_subscription(a: Dict[str, Any]) -> Dict[str, Any]:
            if not profile.allow_pause:
                return {"error": "заморозка в этом сервисе не предусмотрена"}
            s = sub()
            days = int(a.get("days") or 0)
            if not s or s["status"] != "active":
                return {"error": "заморозить можно только активную подписку"}
            if not 1 <= days <= profile.pause_max_days:
                return {"error": f"заморозка от 1 до {profile.pause_max_days} дн.", "next": "уточни срок"}
            end = (parse(s["period_end"]) or now()) + timedelta(days=days)
            store.update_subscription(s["id"], period_end=iso(end))
            store.event(profile.id, "paused", chat_id, days=days)
            return {"ok": True, "new_renewal_date": human_date(end)}

        async def cancel_autorenew(_: Dict[str, Any]) -> Dict[str, Any]:
            s = sub()
            if not s:
                return {"error": "подписки нет"}
            store.update_subscription(s["id"], autorenew=0)
            store.event(profile.id, "autorenew_off", chat_id)
            return {"ok": True, "works_until": human_date(parse(s["period_end"]))}

        async def resume_autorenew(_: Dict[str, Any]) -> Dict[str, Any]:
            s = sub()
            if not s:
                return {"error": "подписки нет"}
            store.update_subscription(s["id"], autorenew=1)
            return {"ok": True}

        return {f.__name__: f for f in (get_status, list_plans, save_email, start_subscription, pay_now,
                                        new_payment_link, schedule_retry, request_refund, pause_subscription,
                                        cancel_autorenew, resume_autorenew)}

    # ------------------------------------------------------------ владелец
    async def reply_owner(self, chat_id: int, profile: Profile, text: str) -> Dict[str, Any]:
        h = self._owner_handlers(profile)
        history = self.store.recall(-chat_id, 6)  # отдельная история для режима владельца
        result = await self.llm.run(self.owner_prompt(profile), history, text, OWNER_TOOLS, h, "owner")
        self.store.remember(-chat_id, "user", text)
        self.store.remember(-chat_id, "assistant", result["text"])
        return result

    def _owner_handlers(self, profile: Profile):
        store = self.store

        def names_by_payment() -> Dict[str, str]:
            rows = store.all("SELECT p.id, c.name, c.email FROM payments p JOIN subscriptions s "
                             "ON s.id=p.subscription_id JOIN customers c ON c.chat_id=s.chat_id")
            return {r["id"]: (r["name"] or r["email"] or "клиент") for r in rows}

        async def find_payments(a: Dict[str, Any]) -> Dict[str, Any]:
            days = int(a.get("days") or 7)
            items = await self.gw.list_payments(status=a.get("status"),
                                                created_at_gte=iso(now() - timedelta(days=days)), limit=100)
            lo, hi = a.get("min_amount"), a.get("max_amount")
            names = names_by_payment()
            out = []
            for it in items:
                value = Decimal(it["amount"]["value"])
                if lo is not None and value < Decimal(str(lo)):
                    continue
                if hi is not None and value > Decimal(str(hi)):
                    continue
                local = store.payment(it["id"])
                out.append({"id": it["id"], "status": it["status"], "amount": fmt_rub(value),
                            "date": it.get("created_at", "")[:16].replace("T", " "),
                            "who": names.get(it["id"], "вне агента"),
                            "reason": REASON_HUMAN.get(local["reason"], local["reason"]) if local and local["reason"] else None,
                            "what": it.get("description", "")})
            return {"count": len(out), "payments": out[:40]}

        async def overview(a: Dict[str, Any]) -> Dict[str, Any]:
            return metrics(store, profile.id, int(a.get("days") or 30))

        async def subscribers(_: Dict[str, Any]) -> Dict[str, Any]:
            rows = store.all("SELECT s.*, c.name, c.email FROM subscriptions s JOIN customers c ON c.chat_id=s.chat_id "
                             "WHERE s.profile_id=? ORDER BY s.updated_at DESC LIMIT 50", profile.id)
            return {"subscribers": [{"who": r["name"] or r["email"], "plan": r["plan_code"], "status": r["status"],
                                     "until": human_date(parse(r["period_end"])),
                                     "problem": REASON_HUMAN.get(r["last_reason"] or "", r["last_reason"])}
                                    for r in rows]}

        async def pending_approvals(_: Dict[str, Any]) -> Dict[str, Any]:
            import json
            return {"approvals": [{"id": r["id"], **json.loads(r["payload"])} for r in store.pending_approvals()]}

        async def failure_reason(a: Dict[str, Any]) -> Dict[str, Any]:
            info = await self.gw.cancellation(str(a.get("payment_id")))
            if not info:
                return {"reason": None, "hint": "платёж не отменён или причина недоступна"}
            return {"reason": info["reason"], "human": REASON_HUMAN.get(info["reason"], info["reason"]),
                    "party": info["party"]}

        return {f.__name__: f for f in (find_payments, overview, subscribers, pending_approvals, failure_reason)}

    # ------------------------------------------------------------ решение владельца
    async def decide_refund(self, approval_id: int, owner_id: int, approve: bool) -> str:
        import json
        row = self.store.approval(approval_id)
        if row is None:
            return "Заявка не найдена."
        if not self.store.decide(approval_id, "approved" if approve else "declined", owner_id):
            return f"По заявке №{approval_id} решение уже принято ({row['status']})."
        data = json.loads(row["payload"])
        sub = self.store.subscription(int(data["sub_id"]))
        profile = self.profiles.get(sub["profile_id"])
        plan = profile.plan(sub["plan_code"])
        customer = self.store.customer(sub["chat_id"])
        amount = Decimal(data["amount"])
        if not approve:
            self.store.event(profile.id, "refund_declined", sub["chat_id"], amount)
            await self.billing.notify(sub["chat_id"], "Владелец сервиса не одобрил возврат. Если есть вопросы — "
                                                      "напишите, я передам.", None)
            return f"Возврат №{approval_id} отклонён, клиенту сообщила."
        try:
            refund = await self.gw.refund(profile, plan, customer["email"], data["payment_id"], amount,
                                          f"Возврат по заявке №{approval_id}: {data.get('reason', '')}")
        except Exception as e:  # ЮKassa отказала — владелец должен это увидеть, а не гадать
            self.store.set_approval_status(approval_id, "failed")
            self.store.event(profile.id, "refund_error", sub["chat_id"], amount, error=str(e)[:200])
            return f"Возврат №{approval_id} не прошёл в ЮKassa: {e}"
        self.store.add_refund(refund["id"], data["payment_id"], amount, refund.get("status", "pending"))
        self.store.update_subscription(sub["id"], autorenew=0, status="canceled")
        self.store.set_approval_status(approval_id, "done")
        self.store.event(profile.id, "refunded", sub["chat_id"], amount, refund=refund["id"])
        await self.billing.notify(sub["chat_id"], f"Возврат {fmt_rub(amount)} оформлен ✅ Деньги придут на карту, "
                                                  "чек возврата — на почту. Подписка закрыта.", None)
        return f"Готово: вернула {fmt_rub(amount)} (возврат {refund['id']}), чек возврата отправлен."


def metrics(store: Store, profile_id: Optional[str], days: int = 30) -> Dict[str, Any]:
    since = iso(now() - timedelta(days=days))
    cond, args = ("ts>=?", [since]) if profile_id is None else ("ts>=? AND profile_id=?", [since, profile_id])

    def total(kind: str) -> Decimal:
        r = store.one(f"SELECT COALESCE(SUM(CAST(amount AS REAL)),0) v FROM events WHERE {cond} AND kind=?", *args, kind)
        return Decimal(str(round(r["v"], 2)))

    def count(kind: str) -> int:
        return int(store.one(f"SELECT COUNT(*) n FROM events WHERE {cond} AND kind=?", *args, kind)["n"])

    failed_subs = store.one(f"SELECT COUNT(DISTINCT chat_id) n FROM events WHERE {cond} AND kind='tactic'", *args)["n"]
    at_risk = store.one(f"SELECT COALESCE(SUM(CAST(amount AS REAL)),0) v FROM (SELECT chat_id, MAX(amount) amount "
                        f"FROM events WHERE {cond} AND kind='tactic' GROUP BY chat_id)", *args)["v"]
    rescued = total("rescued")
    mins = store.one(f"SELECT AVG(CAST(json_extract(data,'$.minutes') AS REAL)) m FROM events WHERE {cond} "
                     f"AND kind='rescued'", *args)["m"]
    receipts_ok, receipts_bad = count("receipt_ok"), count("receipt_failed")
    llm = store.one("SELECT COUNT(*) n, COALESCE(SUM(tokens_in),0) ti, COALESCE(SUM(tokens_out),0) to_, "
                    "COALESCE(AVG(ms),0) ms FROM llm_usage WHERE ts>=?", since)
    return {
        "days": days,
        "subscribed": count("subscribed"), "subscribed_rub": float(total("subscribed")),
        "renewed": count("renewed"), "renewed_rub": float(total("renewed")),
        "failed_renewals": int(failed_subs), "at_risk_rub": round(float(at_risk), 2),
        "rescued": count("rescued"), "rescued_rub": float(rescued),
        "rescue_rate": round(float(rescued) / at_risk * 100) if at_risk else None,
        "avg_rescue_minutes": round(mins) if mins else None,
        "card_warnings": count("card_warning"), "agreements": count("agreement"),
        "refunds": count("refunded"), "refunds_rub": float(total("refunded")),
        "refund_requests": count("refund_requested"),
        "receipts_ok": receipts_ok, "receipts_failed": receipts_bad,
        "llm_calls": int(llm["n"]), "llm_tokens_in": int(llm["ti"]), "llm_tokens_out": int(llm["to_"]),
        "llm_avg_ms": int(llm["ms"]),
    }
