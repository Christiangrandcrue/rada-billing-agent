"""Двигатель подписки: что и когда списывать, как реагировать на отказ.

Расписание, повторы и защита от двойных списаний — детерминированный код (MCP расписание
не ведёт, а деньги не место для импровизации). ИИ подключается там, где нужен разговор:
объяснить клиенту причину отказа его языком, договориться о дате повтора, выбрать тактику
в рамках правил профиля.

Правила денег:
- намерение списать записывается ДО вызова ЮKassa; если ответ потерян, вслепую не повторяем: ищем платёж
  в истории магазина (get_payments) по карте и сумме и применяем найденный исход;
- операции над одной подпиской идут строго по очереди (lock на подписку);
- исход платежа применяется, только если он относится к текущему состоянию подписки;
  иначе — сигнал владельцу (например, клиент заплатил дважды), а не молчаливая порча состояния.
"""
from __future__ import annotations

import asyncio
import logging
import secrets
import sqlite3
from collections import defaultdict
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any, Awaitable, Callable, Dict, List, Optional, Sequence

from .llm import Llm, LlmError
from .mcp_client import McpError, McpToolError
from .metrics import metrics, risk_forecast
from .profiles import REASON_HUMAN, Plan, Profile, ProfileRegistry, fmt_rub
from .store import Store, iso, now, parse
from .yookassa import Gateway, Gateways

log = logging.getLogger("rada.billing")

Button = Dict[str, str]  # {"text": ..., "data": ...} или {"text": ..., "url": ...}
Notify = Callable[[int, str, Optional[Sequence[Sequence[Button]]]], Awaitable[None]]

PREDUNNING_DAYS = 3
REMIND_DAYS = 3  # предупреждаем о каждом автосписании не позже чем за 3 дня и даём способ отказаться
LINK_REUSE_MINUTES = 30
GATEWAY_ERRORS = (McpError, McpToolError, asyncio.TimeoutError)
LAPSE_GRACE_DAYS = 3        # продление не случилось за столько дней после конца периода — подписка истекает
PAST_DUE_CLOSE_DAYS = 7     # просрочка без запланированного повтора закрывается через столько дней
RECONCILE_GIVE_UP = timedelta(minutes=15)  # платёж не нашёлся в истории за это время — значит, создан не был
MAX_LOST_CHARGES = 3        # столько раз подряд ЮKassa не ответила — автосписание останавливаем до владельца


class ChargeOutcomeUnknown(Exception):
    """Запрос на списание ушёл, а ответа нет: платёж мог пройти. Повторять вслепую нельзя."""


class ShopConfigError(Exception):
    """Не удалось подключиться к магазину профиля (нет токена, файла секрета и т.п.). Списание не начиналось."""


def human_date(dt: Optional[datetime]) -> str:
    if not dt:
        return "—"
    months = ["января", "февраля", "марта", "апреля", "мая", "июня", "июля", "августа",
              "сентября", "октября", "ноября", "декабря"]
    local = dt + timedelta(hours=3)  # МСК
    return f"{local.day} {months[local.month - 1]}"


class Billing:
    def __init__(self, store: Store, gateways: Gateways, profiles: ProfileRegistry, llm: Llm,
                 notify: Notify, owner_ids: Sequence[int] = ()):
        self.store = store
        self.gateways = gateways
        self.profiles = profiles
        self.llm = llm
        self.notify = notify
        self._static_owners = tuple(owner_ids)
        self._locks: Dict[int, asyncio.Lock] = defaultdict(asyncio.Lock)
        self._error_notified: Dict[int, str] = {}
        self._reconciled_at: Dict[str, datetime] = {}
        local = now() + timedelta(hours=3)
        # первая сводка — следующим утром, а не при каждом перезапуске
        self._digest_day: Optional[str] = local.strftime("%Y-%m-%d") if local.hour >= 9 else None

    # ---------------------------------------------------------------- helpers
    def gw(self, profile: Profile) -> Gateway:
        return self.gateways.get(profile)

    def gw_for_payment(self, payment_row) -> Gateway:
        sub = self.store.subscription(payment_row["subscription_id"])
        return self.gw(self.profiles.get(sub["profile_id"]))

    def lock(self, sub_id: int) -> asyncio.Lock:
        return self._locks[sub_id]

    def owners(self, profile: Profile) -> List[int]:
        """Владельцы профиля: из его YAML, из настроек установки и подтверждённые кодом установки."""
        return sorted(set(self._static_owners) | set(profile.owner_chat_ids) | set(self.store.owners()))

    async def tell_owners(self, profile: Profile, text: str,
                          buttons: Optional[Sequence[Sequence[Button]]] = None) -> None:
        for chat_id in self.owners(profile):
            await self.notify(chat_id, f"👤 Владельцу · {profile.name}\n{text}", buttons)

    def _sub_context(self, sub_id: int):
        sub = self.store.subscription(sub_id)
        if sub is None:
            raise KeyError(f"подписка {sub_id} не найдена")
        profile = self.profiles.get(sub["profile_id"])
        plan = profile.plan(sub["plan_code"])
        customer = self.store.customer(sub["chat_id"])
        return sub, profile, plan, customer

    # ---------------------------------------------------------- оплата тарифа
    async def start(self, chat_id: int, profile: Profile, plan: Plan, email: str) -> Dict[str, Any]:
        """Первая оплата: платёж с чеком и сохранением карты. Возвращает ссылку."""
        current = self.store.current_subscription(chat_id, profile.id)
        if current and current["status"] in ("active", "past_due"):
            return {"error": "У клиента уже есть подписка. Для смены тарифа сначала отмени автопродление."}
        sub_id = current["id"] if current and current["status"] == "pending" else \
            self.store.create_subscription(chat_id, profile.id, plan.code)
        async with self.lock(sub_id):
            reuse = self.store.open_link(sub_id, plan.code, LINK_REUSE_MINUTES)
            if reuse:
                return {"payment_id": reuse["id"], "url": reuse["url"], "amount": fmt_rub(plan.price)}
            pay = await self.gw(profile).create_subscription_payment(profile, plan, email)
            self.store.add_payment(pay["id"], sub_id, "initial", plan.price, pay.get("status", "pending"),
                                   plan_code=plan.code, url=pay.get("confirmation_url"))
        self.store.event(profile.id, "checkout", chat_id, plan.price, plan=plan.code)
        return {"payment_id": pay["id"], "url": pay.get("confirmation_url"), "amount": fmt_rub(plan.price)}

    async def new_link(self, sub_id: int) -> Dict[str, Any]:
        """Ссылка на оплату другой картой. Для активной подписки — оплата следующего периода заранее."""
        sub, profile, plan, customer = self._sub_context(sub_id)
        plan = profile.plans.get(sub["pending_plan"] or "") or plan
        async with self.lock(sub_id):
            reuse = self.store.open_link(sub_id, plan.code, LINK_REUSE_MINUTES)
            if reuse:
                return {"payment_id": reuse["id"], "url": reuse["url"], "amount": fmt_rub(plan.price)}
            pay = await self.gw(profile).create_link_payment(profile, plan, customer["email"])
            self.store.add_payment(pay["id"], sub_id, "link", plan.price, pay.get("status", "pending"),
                                   plan_code=plan.code, url=pay.get("confirmation_url"))
        self.store.event(profile.id, "link_sent", sub["chat_id"], plan.price, reason=sub["last_reason"])
        return {"payment_id": pay["id"], "url": pay.get("confirmation_url"), "amount": fmt_rub(plan.price)}

    async def issue_invoice(self, sub_id: int, plan: Plan, period_key: Optional[str] = None) -> Dict[str, Any]:
        """Счёт для юрлица через MCP create_invoice: корзина, чек на организацию, срок оплаты 3 дня.

        Запись-намерение делается ДО вызова ЮKassa: повторный тик или потерянный ответ не создаст второй счёт."""
        sub, profile, _, customer = self._sub_context(sub_id)
        async with self.lock(sub_id):
            open_inv = self.store.open_invoice_for(sub_id)
            if open_inv and open_inv["plan_code"] == plan.code and open_inv["url"]:
                return {"invoice_id": open_inv["id"], "url": open_inv["url"], "amount": fmt_rub(plan.price)}
            if self.store.open_link(sub_id, plan.code, LINK_REUSE_MINUTES) or \
                    self.store.open_link(sub_id, sub["plan_code"], LINK_REUSE_MINUTES):
                return {"error": "уже есть неоплаченная ссылка на оплату картой — сначала завершите её или подождите 30 минут"}
            expires = now() + timedelta(days=3)
            temp_id = f"intent-inv:{sub_id}:{period_key or iso(now())}"
            try:
                self.store.add_invoice(temp_id, sub_id, plan.code, plan.price, "creating", None, iso(expires), period_key)
            except sqlite3.IntegrityError:
                return {"error": "счёт на этот период уже выставлялся"}
            receipt = profile.build_receipt(customer["email"], plan)
            receipt["customer"].update({k: v for k, v in (("full_name", sub["company"]), ("inn", sub["inn"])) if v})
            try:
                inv = await self.gw(profile).create_invoice(profile, plan, receipt, expires)
            except Exception:
                self.store.update_invoice(temp_id, status="failed")
                raise
            self.store.db.execute("UPDATE invoices SET id=?, status=?, url=?, updated_at=? WHERE id=?",
                                  (inv["id"], inv.get("status", "pending"), inv.get("url"), iso(now()), temp_id))
        self.store.event(profile.id, "invoice_issued", sub["chat_id"], plan.price, company=sub["company"])
        return {"invoice_id": inv["id"], "url": inv.get("url"), "amount": fmt_rub(plan.price)}

    async def _poll_invoice(self, inv) -> None:
        sub, profile, _, customer = self._sub_context(inv["subscription_id"])
        data = await self.gw(profile).get_invoice(inv["id"])
        status = data.get("status", "pending")
        if status == inv["status"]:
            return
        async with self.lock(sub["id"]):
            self.store.update_invoice(inv["id"], status=status)
            if status == "succeeded":
                await self._invoice_paid(inv, data)
            elif status == "canceled":
                self.store.event(profile.id, "invoice_expired", sub["chat_id"], Decimal(inv["amount"]))

    async def _invoice_paid(self, inv, data: Dict[str, Any]) -> None:
        sub, profile, _, customer = self._sub_context(inv["subscription_id"])
        plan = profile.plans.get(inv["plan_code"]) or profile.plan(sub["plan_code"])
        pay = data.get("payment_details") or data.get("payment") or {}
        pay_id = pay.get("id") or data.get("payment_id")
        first = sub["status"] == "pending"
        if sub["status"] == "active" and sub["billing_mode"] != "invoice":
            amount = Decimal(inv["amount"])
            self.store.event(profile.id, "double_payment", sub["chat_id"], amount, invoice=inv["id"])
            await self.tell_owners(profile, f"⚠️ Клиент оплатил и картой, и счётом {inv['id']} на {fmt_rub(amount)}. "
                                            "Предлагаю вернуть один из платежей.")
            return
        start = max(parse(sub["period_end"]) or now(), now()) if sub["status"] == "active" else now()
        period_end = start + timedelta(days=plan.period_days)
        upd: Dict[str, Any] = dict(status="active", period_end=iso(period_end), plan_code=plan.code,
                                   billing_mode="invoice", autorenew=1, paused_days=0)
        if sub["pending_plan"] == plan.code:
            upd["pending_plan"] = None
        self.store.update_subscription(sub["id"], **upd)
        if pay_id and not self.store.payment(pay_id):
            self.store.add_payment(pay_id, sub["id"], "invoice", plan.price, "succeeded", plan_code=plan.code)
        amount = Decimal(inv["amount"])
        self.store.event(profile.id, "subscribed" if first else "renewed", sub["chat_id"], amount,
                         plan=plan.code, via="invoice")
        await self._safe_notify(sub["chat_id"], f"Счёт оплачен ✅ «{plan.title}» активен до {human_date(period_end)}. "
                                                "Следующий счёт пришлю сама за 3 дня до окончания.")
        await self.tell_owners(profile, f"Оплачен счёт {sub['company'] or customer['name']}: {fmt_rub(amount)}.")

    async def _invoice_renewal(self, sub_id: int) -> None:
        """Юрлицо: за 3 дня до конца периода — новый счёт, без участия менеджера (не больше 2 счетов на период,
        не чаще раза в сутки)."""
        sub, profile, plan, customer = self._sub_context(sub_id)
        if self.store.open_invoice_for(sub_id):
            return
        last = self.store.last_paid(sub_id)
        cycle = f"renew#{last['id'] if last else sub['period_end']}"
        tries = self.store.all("SELECT * FROM invoices WHERE subscription_id=? AND period_key LIKE ? ORDER BY created_at",
                               sub_id, cycle + "#%")
        if len(tries) >= 2 or (tries and (now() - (parse(tries[-1]["created_at"]) or now())) < timedelta(days=1)):
            return
        plan = profile.plans.get(sub["pending_plan"] or "") or plan
        res = await self.issue_invoice(sub_id, plan, period_key=f"{cycle}#{len(tries)}")
        if "error" in res:
            return
        await self._safe_notify(sub["chat_id"], f"Подготовила счёт на продление «{plan.title}» — {res['amount']}. "
                                                f"Оплатить до {human_date(parse(sub['period_end']))}:",
                                [[{"text": f"🧾 Счёт на {res['amount']}", "url": res["url"]}]])

    def can_retry_card(self, sub, profile: Profile) -> bool:
        """Есть ли смысл повторять списание с той же карты: по тактике причины отказа и лимиту попыток профиля."""
        if sub["status"] != "past_due" or not sub["autorenew"] or not sub["payment_method_id"]:
            return False
        if sub["last_reason"] == "technical":
            return True
        tactic, _ = profile.retry.for_reason(sub["last_reason"])
        return tactic in ("retry", "call_bank") and int(sub["attempts"]) < profile.retry.max_attempts

    async def charge(self, sub_id: int, kind: str, force: bool = False) -> Optional[Dict[str, Any]]:
        """Автоплатёж по сохранённой карте. None — списывать нельзя или попытка уже была.

        force — только для /demo: продление «наступает» сейчас, срок продлевается от текущего конца периода."""
        async with self.lock(sub_id):
            sub, profile, plan, customer = self._sub_context(sub_id)
            if not sub["payment_method_id"] or not sub["autorenew"]:
                return None
            if self.store.open_refund_request(sub_id):
                return None  # клиент просит вернуть деньги — пока владелец решает, не списываем снова
            if kind == "renewal" and (sub["status"] != "active" or
                                      (not force and (parse(sub["period_end"]) or now()) > now())):
                return None
            if kind == "retry" and sub["status"] != "past_due":
                return None
            if sub["billing_mode"] == "invoice":
                return None  # юрлица продлеваются счётом, а не списанием с карты
            plan = profile.plans.get(sub["pending_plan"] or "") or plan
            try:  # магазин профиля — до записи намерения: ошибка настройки не должна «сжечь» попытку
                gw = self.gw(profile)
            except Exception as e:
                raise ShopConfigError(f"{type(e).__name__}: {e}") from e
            period_key = f"{self._cycle(sub)}#{kind}#{sub['attempts']}"
            temp_id = self.store.reserve_attempt(sub_id, kind, period_key, plan.price, plan.code)
            if temp_id is None:
                log.info("подписка %s: попытка %s уже была — не списываем повторно", sub_id, period_key)
                return None
            try:
                pay = await gw.charge_saved_card(profile, plan, customer["email"], sub["payment_method_id"])
            except GATEWAY_ERRORS as e:
                # платёж мог пройти: намерение остаётся «creating», его сверит _stuck_intent по истории магазина
                raise ChargeOutcomeUnknown(str(e)[:200]) from e
            self.store.bind_payment(temp_id, pay["id"])
            self.store.event(profile.id, "autopay", sub["chat_id"], plan.price, pay_kind=kind)
            await self._settle_locked(pay["id"], pay)
            return pay

    # --------------------------------------------------------------- исходы
    async def settle(self, payment_id: str, data: Dict[str, Any]) -> None:
        row = self.store.payment(payment_id)
        if row is None:
            return
        async with self.lock(row["subscription_id"]):
            await self._settle_locked(payment_id, data)

    async def _settle_locked(self, payment_id: str, data: Dict[str, Any]) -> None:
        status = data.get("status", "pending")
        row = self.store.payment(payment_id)
        if row is None or row["status"] == status or row["status"] in ("succeeded", "canceled"):
            return
        if status == "succeeded":
            await self._paid(row, data)
            self.store.update_payment(payment_id, status=status)  # идемпотентно: _paid уже пометил
        elif status == "canceled":
            self.store.update_payment(payment_id, status=status)
            await self._failed(row)
        else:
            self.store.update_payment(payment_id, status=status)

    def _cycle(self, sub) -> str:
        """Цикл оплаты = последний успешный платёж (или конец периода, если платежей ещё не было)."""
        last = self.store.last_paid(sub["id"])
        return str(last["id"] if last else sub["period_end"])

    async def _paid(self, pay, data: Dict[str, Any]) -> None:
        sub, profile, _, customer = self._sub_context(pay["subscription_id"])
        plan = profile.plans.get(pay["plan_code"] or sub["plan_code"]) or profile.plan(sub["plan_code"])
        amount = Decimal(pay["amount"])

        # Опоздавший исход: подписку уже продлили/активировали другим платежом — это двойная оплата.
        if sub["status"] == "active" and pay["kind"] in ("retry", "initial"):
            self.store.event(profile.id, "double_payment", sub["chat_id"], amount, payment=pay["id"])
            await self.tell_owners(profile, f"⚠️ {customer['name'] or sub['chat_id']} оплатил дважды за один период: "
                                            f"платёж {pay['id']} на {fmt_rub(amount)}. Предлагаю вернуть его.")
            return

        start = now()
        if sub["status"] in ("active", "past_due") and sub["period_end"]:
            # оплачено заранее (или в /demo) — продлеваем от конца оплаченного периода, дни не теряются
            start = max(parse(sub["period_end"]) or start, start)
        period_end = start + timedelta(days=plan.period_days)
        method = data.get("payment_method_id") or sub["payment_method_id"]
        was_failed = sub["status"] == "past_due"
        first_time = sub["status"] == "pending"
        fields: Dict[str, Any] = dict(status="active", period_end=iso(period_end), payment_method_id=method,
                                      plan_code=plan.code, attempts=0, next_retry_at=None, last_reason=None,
                                      failed_at=None, agreed_at=None, paused_days=0, reminded_at=None)
        if sub["pending_plan"] == plan.code:
            fields["pending_plan"] = None
        if not method and sub["billing_mode"] != "invoice":
            fields["autorenew"] = 0  # карта не сохранилась — автопродлевать нечем
        try:
            card = await self.gw(profile).card(pay["id"])
        except Exception as e:  # срок карты — бонус; без него подписку всё равно активируем
            log.warning("срок карты для %s: %s", pay["id"], e)
            card = None
        if card:
            fields.update(card_last4=card["last4"], card_exp=card["exp"], warned_at=None)
        # подписка и платёж обновляются вместе, без await между ними: сбой после этой точки не продлит дважды
        self.store.update_subscription(sub["id"], **fields)
        self.store.update_payment(pay["id"], status="succeeded")

        if was_failed:
            minutes = int((now() - (parse(sub["failed_at"]) or now())).total_seconds() // 60)
            self.store.event(profile.id, "rescued", sub["chat_id"], amount, via=pay["kind"],
                             reason=sub["last_reason"], minutes=minutes)
            text = (f"Оплата прошла ✅ Подписка «{plan.title}» снова активна до {human_date(period_end)}. "
                    "Спасибо, что остаётесь с нами!")
            owner_note = (f"Спасли продление: {customer['name'] or sub['chat_id']}, {fmt_rub(amount)} "
                          f"(причина была: {REASON_HUMAN.get(sub['last_reason'] or '', 'неизвестна')}).")
        elif first_time:
            self.store.event(profile.id, "subscribed", sub["chat_id"], amount, plan=plan.code)
            text = (f"Оплата прошла ✅ Тариф «{plan.title}» подключён до {human_date(period_end)}. "
                    "Продлю его сама по сохранённой карте, а если что-то пойдёт не так — сразу напишу.")
            owner_note = None
        else:
            self.store.event(profile.id, "renewed", sub["chat_id"], amount, plan=plan.code, via=pay["kind"])
            text = f"Продлила «{plan.title}» до {human_date(period_end)} ✅ Чек придёт на почту."
            owner_note = None
        if not method:
            text += " Карта не сохранилась, поэтому продлевать придётся вручную — я напомню заранее."
        await self._safe_notify(sub["chat_id"], text)
        if owner_note:
            await self.tell_owners(profile, owner_note)
        if card:
            await self._maybe_warn_card(sub["id"])

    async def _failed(self, pay) -> None:
        sub, profile, plan, customer = self._sub_context(pay["subscription_id"])
        plan = profile.plans.get(pay["plan_code"] or "") or plan  # сумма — та, что реально списывалась
        try:
            info = await self.gw(profile).cancellation(pay["id"]) or {}
        except Exception:
            info = {}
        reason = info.get("reason") or "unknown"
        self.store.update_payment(pay["id"], reason=reason)
        amount = Decimal(pay["amount"])
        if pay["kind"] in ("renewal", "retry"):
            cycle = (pay["period_key"] or "").split("#")[0]
            moved_on = bool(cycle) and self.store.last_paid(sub["id"]) is not None and cycle != self._cycle(sub)
            if sub["status"] not in ("active", "past_due") or not sub["autorenew"] or moved_on:
                # опоздавший отказ: клиент уже оплатил другим платежом, отключил продление или подписка закрыта
                log.info("отказ %s по подписке %s устарел — состояние не меняю", pay["id"], sub["id"])
                return
        self.store.event(profile.id, "failed", sub["chat_id"], amount, pay_kind=pay["kind"], reason=reason)

        if pay["kind"] in ("initial", "link"):
            if sub["status"] == "active" and pay["kind"] == "initial":
                return  # брошенная старая ссылка: клиент уже оплатил другой — молчим
            if sub["status"] == "active" and reason == "expired_on_confirmation":
                return
            human = REASON_HUMAN.get(reason, "банк не провёл платёж")
            await self._safe_notify(sub["chat_id"], f"Оплата не прошла: {human}. Можно попробовать ещё раз или "
                                                     "другой картой.",
                                    [[{"text": "Оплатить ещё раз", "data": f"link:{sub['id']}"}]])
            return

        if sub["status"] == "active" and pay["kind"] == "retry":
            return  # клиента уже вернули другим платежом — устаревший отказ ничего не меняет

        attempts = int(sub["attempts"]) + 1
        tactic, delays = profile.retry.for_reason(reason)
        next_retry: Optional[datetime] = None
        if tactic == "retry" and attempts <= min(len(delays), profile.retry.max_attempts):
            next_retry = now() + timedelta(hours=delays[attempts - 1])
        elif tactic == "retry":
            tactic = "new_link"  # повторы исчерпаны — дальше только другая карта
        first_failure = sub["status"] != "past_due"
        self.store.update_subscription(sub["id"], status="past_due", attempts=attempts, last_reason=reason,
                                       failed_at=sub["failed_at"] or iso(now()),
                                       next_retry_at=iso(next_retry) if next_retry else None)
        self.store.event(profile.id, "tactic", sub["chat_id"], amount, reason=reason, tactic=tactic,
                         attempt=attempts, first=first_failure, retry_at=iso(next_retry) if next_retry else None)
        await self._explain_failure(sub["id"], reason, tactic, next_retry, plan)

    async def _explain_failure(self, sub_id: int, reason: str, tactic: str, next_retry: Optional[datetime],
                               plan: Optional[Plan] = None) -> None:
        sub, profile, current, customer = self._sub_context(sub_id)
        plan = plan or profile.plans.get(sub["pending_plan"] or "") or current
        human = REASON_HUMAN.get(reason, "банк не провёл платёж без объяснения")
        options = {
            "retry": f"я сама повторю списание {human_date(next_retry)}; клиент может назвать удобную дату "
                     f"(не позже чем через {profile.retry.max_delay_days} дн.) или оплатить другой картой сейчас",
            "new_link": "повтор по этой карте бесполезен — нужна оплата другой картой по ссылке",
            "call_bank": "клиенту стоит позвонить в банк по номеру на карте, после этого можно повторить "
                         "или оплатить другой картой",
            "ask_consent": "клиент отключил автосписание — спроси, продлевать ли подписку; без согласия не списываем",
        }[tactic]
        history = self.store.recall(sub["chat_id"], 6)
        prompt = (f"Списание за продление «{plan.title}» ({fmt_rub(plan.price)}) не прошло. "
                  f"Причина от банка: {human}. Что делаем: {options}. "
                  f"Последние сообщения клиента: {[h['content'][:300] for h in history if h['role'] == 'user'][-3:]}. "
                  "Напиши клиенту одно короткое сообщение: что случилось (без кодов и без обвинений), "
                  "что будет дальше и что он может сделать. Не придумывай суммы и даты, используй только эти. "
                  "Не вставляй ссылки, скобки и заглушки — кнопки с действиями система добавит сама.")
        system = f"Ты Рада, помощник по оплатам сервиса «{profile.name}». Тон: {profile.voice}"
        try:
            text = await self.llm.write(system, prompt, "explain_failure")
        except LlmError:
            text = f"Не получилось продлить «{plan.title}»: {human}. " + (
                f"Повторю {human_date(next_retry)}." if next_retry else "Можно оплатить другой картой по кнопке ниже.")
        rows: List[List[Button]] = [[{"text": "💳 Оплатить другой картой", "data": f"link:{sub_id}"}]]
        if tactic in ("retry", "call_bank"):
            rows.insert(0, [{"text": "🔁 Повторить сейчас", "data": f"retry:{sub_id}"}])
        if tactic == "ask_consent":
            rows = [[{"text": "Да, продлить", "data": f"link:{sub_id}"}],
                    [{"text": "Нет, отключить", "data": f"stop:{sub_id}"}]]
        self.store.remember(sub["chat_id"], "assistant", text)
        await self._safe_notify(sub["chat_id"], text, rows)
        await self.tell_owners(profile, f"Сорвалось продление: {customer['name'] or sub['chat_id']}, "
                                        f"{fmt_rub(plan.price)}. Причина: {human}. Тактика агента: {tactic}"
                                        + (f", повтор {human_date(next_retry)}" if next_retry else "") + ".")

    async def _remind_renewal(self, sub_id: int) -> None:
        """За 3 дня до автосписания: когда, сколько, с какой карты и как отказаться — одной кнопкой."""
        sub, profile, plan, customer = self._sub_context(sub_id)
        plan = profile.plans.get(sub["pending_plan"] or "") or plan
        renew = parse(sub["period_end"])
        self.store.update_subscription(sub_id, reminded_at=iso(now()))
        self.store.event(profile.id, "renewal_reminder", sub["chat_id"], plan.price, date=human_date(renew))
        card = f" с карты •••• {sub['card_last4']}" if sub["card_last4"] else " с сохранённой карты"
        await self._safe_notify(sub["chat_id"], f"Напоминаю: {human_date(renew)} продлю «{plan.title}» — "
                                                f"{fmt_rub(plan.price)}{card}. Если продлевать не нужно — нажмите "
                                                "кнопку или напишите мне: подписка доработает до конца срока.",
                                [[{"text": "Отключить автопродление", "data": f"stop:{sub_id}"}]])

    async def _maybe_warn_card(self, sub_id: int) -> None:
        """Проактивно: карта истечёт раньше следующего продления — предупредить заранее."""
        sub, profile, plan, customer = self._sub_context(sub_id)
        if not sub["card_exp"] or sub["warned_at"] or not sub["autorenew"]:
            return
        year, month = (int(x) for x in sub["card_exp"].split("-"))
        expires = datetime(year + (month // 12), month % 12 + 1, 1, tzinfo=now().tzinfo)  # первое число после срока
        renew = parse(sub["period_end"])
        if not renew or expires > renew:
            return
        self.store.update_subscription(sub_id, warned_at=iso(now()))
        self.store.event(profile.id, "card_warning", sub["chat_id"], plan.price, card_exp=sub["card_exp"])
        text = (f"Заранее, чтобы ничего не сорвалось: карта •••• {sub['card_last4']} действует до "
                f"{month:02d}/{year % 100:02d}, а следующее продление {human_date(renew)}. "
                f"Можно оплатить следующий период заранее новой картой ({fmt_rub(plan.price)}) — тогда она "
                "сохранится для продлений, а срок подписки продлится от текущей даты окончания.")
        await self._safe_notify(sub["chat_id"], text,
                                [[{"text": "💳 Оплатить заранее новой картой", "data": f"link:{sub_id}"}]])

    async def _safe_notify(self, chat_id: int, text: str, rows=None) -> None:
        try:
            await self.notify(chat_id, text, rows)
        except Exception as e:  # сообщение — не повод терять состояние денег
            log.warning("уведомление %s не ушло: %s", chat_id, e)

    # ------------------------------------------------------------ сводка
    def digest_text(self, profile: Profile, days: int = 1) -> str:
        m = metrics(self.store, profile.id, days)
        period = "за сутки" if days == 1 else f"за {days} дн."
        lines = [f"Сводка {period} · {profile.name}",
                 f"• Продлено автоматически: {m['renewed']} на {fmt_rub(Decimal(str(m['renewed_rub'])))}",
                 f"• Новых подписок: {m['subscribed']} на {fmt_rub(Decimal(str(m['subscribed_rub'])))}"]
        if m["failed_renewals"]:
            lines.append(f"• Сорвалось продлений: {m['failed_renewals']} на {fmt_rub(Decimal(str(m['at_risk_rub'])))}, "
                         f"спасено {m['rescued']} на {fmt_rub(Decimal(str(m['rescued_rub'])))}")
        else:
            lines.append("• Сорвавшихся продлений нет")
        if m["card_warnings"]:
            lines.append(f"• Предупредила об истекающей карте: {m['card_warnings']}")
        pending = len(self.store.pending_approvals(profile.id))
        lines.append(f"• Возвратов: {m['refunds']} на {fmt_rub(Decimal(str(m['refunds_rub'])))}"
                     + (f", ждут вашего решения: {pending}" if pending else ""))
        if m.get("retained"):
            lines.append(f"• Удержала от отмены: {m['retained']} (сохранено {fmt_rub(Decimal(str(m['retained_rub'])))}/мес)")
        risk = risk_forecast(self.store, self.profiles, profile.id, 7)
        if risk["count"]:
            lines.append(f"• Под риском на неделе: {risk['count']} продл. на {fmt_rub(Decimal(str(risk['rub'])))}, "
                         f"по {risk['handled']} уже работаю")
        lines.append(f"• Чеков зарегистрировано: {m['receipts_ok']}" +
                     (f", не прошли: {m['receipts_failed']} ⚠️" if m["receipts_failed"] else " — все в порядке"))
        lines.append("Вам ничего делать не нужно." if not pending and not m["receipts_failed"]
                     else "Нужно ваше решение — кнопки в сообщениях выше.")
        return "\n".join(lines)

    async def morning_digest(self) -> None:
        """Каждое утро в 9:00 МСК — короткая сводка владельцу. Один раз в день."""
        local = now() + timedelta(hours=3)
        key = local.strftime("%Y-%m-%d")
        if local.hour < 9 or self._digest_day == key:
            return
        self._digest_day = key
        for profile in self.profiles.profiles.values():
            if self.owners(profile):
                await self.tell_owners(profile, self.digest_text(profile))

    # -------------------------------------------------------------- тик
    def _live(self, row) -> bool:
        """Запись относится к подключённому профилю (профиль из /connect могли отключить — его записи не трогаем)."""
        sub = row if "profile_id" in row.keys() else self.store.subscription(row["subscription_id"])
        return sub is not None and sub["profile_id"] in self.profiles.profiles

    async def tick(self) -> None:
        """Раз в TICK_SECONDS: статусы платежей, продления, повторы, чеки. Сбой одной записи не останавливает остальные."""
        live = self._live
        for pay in filter(live, self.store.open_payments()):
            await self._guard(f"статус платежа {pay['id']}", self._poll_payment(pay))
        for sub in filter(live, self.store.due_renewals(now())):
            await self._guard(f"продление {sub['id']}", self._safe_charge(sub["id"], "renewal"))
        for sub in filter(live, self.store.due_retries(now())):
            await self._guard(f"повтор {sub['id']}", self._safe_charge(sub["id"], "retry"))
        for sub in filter(live, self.store.lapsed(now(), LAPSE_GRACE_DAYS, PAST_DUE_CLOSE_DAYS)):
            await self._guard(f"истечение {sub['id']}", self._expire(sub["id"]))
        for sub in filter(live, self.store.renewal_reminders_due(now() + timedelta(days=REMIND_DAYS))):
            await self._guard(f"напоминание {sub['id']}", self._remind_renewal(sub["id"]))
        for sub in filter(live, self.store.expiring_cards(now() + timedelta(days=PREDUNNING_DAYS))):
            await self._guard(f"карта {sub['id']}", self._maybe_warn_card(sub["id"]))
        for inv in filter(live, self.store.open_invoices()):
            await self._guard(f"счёт {inv['id']}", self._poll_invoice(inv))
        for sub in filter(live, self.store.invoice_renewals_due(now() + timedelta(days=3))):
            await self._guard(f"счёт на продление {sub['id']}", self._invoice_renewal(sub["id"]))
        for intent in filter(live, self.store.stuck_intents()):
            await self._guard(f"намерение {intent['id']}", self._stuck_intent(intent))
        await self._guard("чеки", self.check_receipts())
        await self._guard("сводка", self.morning_digest())

    async def _guard(self, what: str, coro) -> None:
        try:
            await coro
        except Exception:
            log.exception("тик: %s — ошибка, продолжаю с остальными", what)

    async def _poll_payment(self, pay) -> None:
        await self.settle(pay["id"], await self.gw_for_payment(pay).get_payment(pay["id"]))

    async def _expire(self, sub_id: int) -> None:
        """Срок вышел, продлевать нечем или не нужно — закрываем подписку и говорим об этом клиенту и владельцу."""
        sub, profile, plan, customer = self._sub_context(sub_id)
        unpaid = sub["status"] == "past_due" or bool(sub["autorenew"])  # продление было включено, но оплаты нет
        self.store.update_subscription(sub_id, status="expired", next_retry_at=None)
        self.store.event(profile.id, "expired", sub["chat_id"], plan.price, unpaid=unpaid)
        await self._safe_notify(sub["chat_id"], f"Подписка «{plan.title}» закончилась. Захотите вернуться — "
                                                "напишите мне, подключу снова за минуту.")
        if unpaid:
            await self.tell_owners(profile, f"Подписка закрыта без оплаты: {customer['name'] or sub['chat_id']}, "
                                            f"«{plan.title}» {fmt_rub(plan.price)}.")

    async def _find_lost_charge(self, profile: Profile, sub, intent) -> Optional[Dict[str, Any]]:
        """Платёж по сохранённой карте на ту же сумму, созданный после намерения и ещё не известный нам."""
        since = (parse(intent["created_at"]) or now()) - timedelta(minutes=1)
        items = await self.gw(profile).list_payments(created_at_gte=iso(since), limit=100)
        want = Decimal(intent["amount"])
        for it in sorted(items, key=lambda x: x.get("created_at", "")):
            method = it.get("payment_method_id") or (it.get("payment_method") or {}).get("id")
            try:
                value = Decimal(str((it.get("amount") or {}).get("value")))
            except Exception:
                continue
            if method == sub["payment_method_id"] and value == want and not self.store.payment(it["id"]):
                return it
        return None

    async def _stuck_intent(self, intent) -> None:
        """Ответ ЮKassa на автосписание потерян. Вслепую не повторяем: ищем платёж в истории магазина.

        Нашёлся — применяем его исход. Не нашёлся за 15 минут — платёж создан не был: снимаем намерение
        и планируем повтор через час (не больше MAX_LOST_CHARGES раз подряд, дальше — решение владельца)."""
        last_check = self._reconciled_at.get(intent["id"])
        if last_check and now() - last_check < timedelta(minutes=1):
            return
        self._reconciled_at[intent["id"]] = now()
        sub, profile, plan, customer = self._sub_context(intent["subscription_id"])
        found = await self._find_lost_charge(profile, sub, intent)
        async with self.lock(sub["id"]):
            current = self.store.payment(intent["id"])
            if current is None or current["status"] != "creating":
                return
            if found:
                self.store.bind_payment(intent["id"], found["id"])
                self._reconciled_at.pop(intent["id"], None)
                self.store.event(profile.id, "autopay_reconciled", sub["chat_id"], Decimal(intent["amount"]),
                                 payment=found["id"])
                await self._settle_locked(found["id"], found)
                return
            if now() - (parse(intent["created_at"]) or now()) < RECONCILE_GIVE_UP:
                return  # подождём: вдруг платёж ещё появится в истории
            self._reconciled_at.pop(intent["id"], None)
            # ключ и id попытки освобождаем: списания не было, эту же попытку можно сделать снова
            mark = f"#lost{secrets.token_hex(3)}"
            self.store.db.execute("UPDATE payments SET id=?, period_key=?, status='not_created', updated_at=? WHERE id=?",
                                  (intent["id"] + mark, f"{intent['period_key']}{mark}", iso(now()), intent["id"]))
            lost = self.store.one("SELECT COUNT(*) AS n FROM payments WHERE subscription_id=? AND status='not_created' "
                                  "AND period_key LIKE ?", sub["id"], f"{self._cycle(sub)}#%")["n"]
            give_up = lost >= MAX_LOST_CHARGES
            self.store.update_subscription(sub["id"], status="past_due", last_reason="technical",
                                           failed_at=sub["failed_at"] or iso(now()),
                                           next_retry_at=None if give_up else iso(now() + timedelta(hours=1)))
            self.store.event(profile.id, "autopay_error", sub["chat_id"], Decimal(intent["amount"]),
                             error="нет ответа ЮKassa, платёж не создан", lost=lost)
        if give_up:
            await self.tell_owners(profile, f"⚠️ ЮKassa {lost} раза не ответила на автосписание "
                                            f"{fmt_rub(Decimal(intent['amount']))} ({customer['name'] or sub['chat_id']}). "
                                            "Платежей в истории магазина нет. Автосписание остановила — проверьте "
                                            "подключение к ЮKassa.")
        else:
            await self.tell_owners(profile, f"ЮKassa не ответила на автосписание {fmt_rub(Decimal(intent['amount']))} "
                                            f"({customer['name'] or sub['chat_id']}). Проверила историю магазина — "
                                            "платежа нет, денег не списано. Повторю через час.")

    async def _safe_charge(self, sub_id: int, kind: str) -> None:
        try:
            await self.charge(sub_id, kind)
        except ChargeOutcomeUnknown as e:
            # платёж мог пройти — состояние не трогаем, исход найдёт сверка по истории магазина (_stuck_intent)
            log.error("автоплатёж подписки %s: ответ ЮKassa потерян (%s) — сверю по истории", sub_id, e)
            sub, profile, _, customer = self._sub_context(sub_id)
            self.store.event(profile.id, "autopay_unknown", sub["chat_id"], error=str(e)[:200])
        except ShopConfigError as e:
            log.error("автоплатёж подписки %s не начат: %s", sub_id, e)
            sub, profile, _, customer = self._sub_context(sub_id)
            if self._error_notified.get(sub_id) != str(e)[:80]:  # владельцу — один раз, попытка не сгорела
                self._error_notified[sub_id] = str(e)[:80]
                self.store.event(profile.id, "autopay_error", sub["chat_id"], error=str(e)[:200])
                await self.tell_owners(profile, f"⚠️ Не могу подключиться к магазину ЮKassa этого сервиса: {e}. "
                                                "Автосписание не начато — проверьте настройки магазина в профиле.")

    async def check_receipts(self) -> None:
        for pay in filter(self._live, self.store.receipts_to_check()):
            try:
                items = await self.gw_for_payment(pay).receipts(payment_id=pay["id"])
            except GATEWAY_ERRORS as e:
                log.warning("чеки платежа %s: %s", pay["id"], e)
                continue
            if not items:
                continue
            status = items[0].get("status", "pending")
            self.store.update_payment(pay["id"], receipt_status=status)
            sub, profile, plan, customer = self._sub_context(pay["subscription_id"])
            if status == "succeeded":
                self.store.event(profile.id, "receipt_ok", sub["chat_id"], Decimal(pay["amount"]),
                                 fiscal=items[0].get("fiscal_document_number"))
            elif status == "canceled":
                self.store.event(profile.id, "receipt_failed", sub["chat_id"], Decimal(pay["amount"]))
                await self.tell_owners(profile, f"⚠️ Чек по платежу {pay['id']} ({fmt_rub(Decimal(pay['amount']))}) "
                                                "не зарегистрирован. Проверьте настройки онлайн-кассы.")
        for ref in self.store.refunds_to_check():
            src = self.store.payment(ref["payment_id"])
            if src is None or not self._live(src):
                continue
            gw = self.gw_for_payment(src)
            try:
                if ref["status"] == "pending":
                    info = await gw.get_refund(ref["id"])
                    status = info.get("status", "pending")
                    if status != "pending":
                        self.store.update_refund(ref["id"], status=status)
                        if status == "canceled":
                            sub, profile, _, customer = self._sub_context(src["subscription_id"])
                            self.store.event(profile.id, "refund_canceled", sub["chat_id"], Decimal(ref["amount"]))
                            await self.tell_owners(profile, f"⚠️ ЮKassa отменила возврат {ref['id']} на "
                                                            f"{fmt_rub(Decimal(ref['amount']))}. Проверьте в кабинете.")
                items = await gw.receipts(refund_id=ref["id"])
            except GATEWAY_ERRORS:
                continue
            if items:
                self.store.update_refund(ref["id"], receipt_status=items[0].get("status", "pending"))
