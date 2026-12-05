"""Двигатель подписки: что и когда списывать, как реагировать на отказ.

Расписание, повторы и защита от двойных списаний — детерминированный код (MCP расписание
не ведёт, а деньги не место для импровизации). ИИ подключается там, где нужен разговор:
объяснить клиенту причину отказа его языком, договориться о дате повтора, выбрать тактику
в рамках правил профиля.
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any, Awaitable, Callable, Dict, List, Optional, Sequence

from .llm import Llm, LlmError
from .metrics import metrics
from .mcp_client import McpError, McpToolError
from .profiles import REASON_HUMAN, Plan, Profile, ProfileRegistry, fmt_rub
from .store import Store, iso, now, parse
from .yookassa import Gateway, Gateways

log = logging.getLogger("rada.billing")

Button = Dict[str, str]  # {"text": ..., "data": ...} или {"text": ..., "url": ...}
Notify = Callable[[int, str, Optional[Sequence[Sequence[Button]]]], Awaitable[None]]

PREDUNNING_DAYS = 3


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
        local = now() + timedelta(hours=3)
        # первая сводка — следующим утром, а не при каждом перезапуске
        self._digest_day: Optional[str] = local.strftime("%Y-%m-%d") if local.hour >= 9 else None

    # ---------------------------------------------------------------- helpers
    def gw(self, profile: Profile) -> Gateway:
        return self.gateways.get(profile)

    def gw_for_payment(self, payment_row) -> Gateway:
        sub = self.store.subscription(payment_row["subscription_id"])
        return self.gw(self.profiles.get(sub["profile_id"]))

    def owners(self, profile: Profile) -> List[int]:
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
        self.store.update_subscription(sub_id, plan_code=plan.code)
        pay = await self.gw(profile).create_subscription_payment(profile, plan, email)
        self.store.add_payment(pay["id"], sub_id, "initial", plan.price, pay.get("status", "pending"))
        self.store.event(profile.id, "checkout", chat_id, plan.price, plan=plan.code)
        return {"payment_id": pay["id"], "url": pay.get("confirmation_url"), "amount": fmt_rub(plan.price)}

    async def new_link(self, sub_id: int) -> Dict[str, Any]:
        """Ссылка на оплату другой картой — когда повтор по сохранённой бесполезен."""
        sub, profile, plan, customer = self._sub_context(sub_id)
        pay = await self.gw(profile).create_link_payment(profile, plan, customer["email"])
        self.store.add_payment(pay["id"], sub_id, "link", plan.price, pay.get("status", "pending"))
        self.store.event(profile.id, "link_sent", sub["chat_id"], plan.price, reason=sub["last_reason"])
        return {"payment_id": pay["id"], "url": pay.get("confirmation_url"), "amount": fmt_rub(plan.price)}

    async def charge(self, sub_id: int, kind: str) -> Optional[Dict[str, Any]]:
        """Автоплатёж по сохранённой карте с защитой от двойного списания."""
        sub, profile, plan, customer = self._sub_context(sub_id)
        period_key = f"{sub['period_end']}#{kind}#{sub['attempts']}"
        if self.store.attempt_exists(sub_id, period_key, kind):
            log.info("подписка %s: попытка %s уже была — не списываем повторно", sub_id, period_key)
            return None
        pay = await self.gw(profile).charge_saved_card(profile, plan, customer["email"], sub["payment_method_id"])
        # пишем как pending: итоговый статус обработает _settle (автоплатёж часто завершается сразу)
        self.store.add_payment(pay["id"], sub_id, kind, plan.price, "pending", period_key)
        self.store.event(profile.id, "autopay", sub["chat_id"], plan.price, pay_kind=kind)
        await self._settle(pay["id"], pay)
        return pay

    # --------------------------------------------------------------- исходы
    async def _settle(self, payment_id: str, data: Dict[str, Any]) -> None:
        status = data.get("status", "pending")
        row = self.store.payment(payment_id)
        if row is None or row["status"] == status:
            return
        self.store.update_payment(payment_id, status=status)
        if status == "succeeded":
            await self._paid(row, data)
        elif status == "canceled":
            await self._failed(row)

    async def _paid(self, pay, data: Dict[str, Any]) -> None:
        sub, profile, plan, customer = self._sub_context(pay["subscription_id"])
        start = now()
        if pay["kind"] in ("renewal", "retry", "link") and sub["period_end"]:
            start = max(parse(sub["period_end"]) or start, start) if sub["status"] == "active" else start
        period_end = start + timedelta(days=plan.period_days)
        method = data.get("payment_method_id") or sub["payment_method_id"]
        was_failed = sub["status"] == "past_due"
        fields: Dict[str, Any] = dict(status="active", period_end=iso(period_end), payment_method_id=method,
                                      attempts=0, next_retry_at=None, last_reason=None, failed_at=None,
                                      agreed_at=None)
        card = await self.gw(profile).card(pay["id"])
        if card:
            fields.update(card_last4=card["last4"], card_exp=card["exp"], warned_at=None)
        self.store.update_subscription(sub["id"], **fields)

        amount = Decimal(pay["amount"])
        if was_failed:
            minutes = int((now() - (parse(sub["failed_at"]) or now())).total_seconds() // 60)
            self.store.event(profile.id, "rescued", sub["chat_id"], amount, via=pay["kind"],
                             reason=sub["last_reason"], minutes=minutes)
            text = (f"Оплата прошла ✅ Подписка «{plan.title}» снова активна до {human_date(period_end)}. "
                    "Спасибо, что не потерялись!")
            await self.tell_owners(profile, f"Спасли продление: {customer['name'] or sub['chat_id']}, "
                                            f"{fmt_rub(amount)} (причина была: {REASON_HUMAN.get(sub['last_reason'] or '', 'неизвестна')}).")
        elif pay["kind"] == "initial":
            self.store.event(profile.id, "subscribed", sub["chat_id"], amount, plan=plan.code)
            text = (f"Оплата прошла ✅ Тариф «{plan.title}» подключён до {human_date(period_end)}. "
                    "Продлю его сама по сохранённой карте, а если что-то пойдёт не так — сразу напишу.")
        else:
            self.store.event(profile.id, "renewed", sub["chat_id"], amount, plan=plan.code)
            text = f"Продлила «{plan.title}» до {human_date(period_end)} ✅ Чек придёт на почту."
        await self.notify(sub["chat_id"], text, None)
        if card:
            await self._maybe_warn_card(sub["id"])

    async def _failed(self, pay) -> None:
        sub, profile, plan, customer = self._sub_context(pay["subscription_id"])
        info = await self.gw(profile).cancellation(pay["id"]) or {}
        reason = info.get("reason") or "unknown"
        self.store.update_payment(pay["id"], reason=reason)
        amount = Decimal(pay["amount"])
        self.store.event(profile.id, "failed", sub["chat_id"], amount, pay_kind=pay["kind"], reason=reason)

        if pay["kind"] in ("initial", "link"):
            # клиент сам был на странице оплаты — коротко объясняем и даём новую попытку
            human = REASON_HUMAN.get(reason, "банк не провёл платёж")
            await self.notify(sub["chat_id"],
                              f"Оплата не прошла: {human}. Можно попробовать ещё раз или другой картой.",
                              [[{"text": "Оплатить ещё раз", "data": f"link:{sub['id']}"}]])
            return

        attempts = int(sub["attempts"]) + 1
        tactic, delays = profile.retry.for_reason(reason)
        next_retry: Optional[datetime] = None
        if tactic == "retry" and attempts <= min(len(delays), profile.retry.max_attempts):
            next_retry = now() + timedelta(hours=delays[attempts - 1])
        elif tactic == "retry":
            tactic = "new_link"  # повторы исчерпаны — дальше только другая карта
        self.store.update_subscription(sub["id"], status="past_due", attempts=attempts, last_reason=reason,
                                       failed_at=sub["failed_at"] or iso(now()),
                                       next_retry_at=iso(next_retry) if next_retry else None)
        self.store.event(profile.id, "tactic", sub["chat_id"], amount, reason=reason, tactic=tactic,
                         attempt=attempts, retry_at=iso(next_retry) if next_retry else None)
        await self._explain_failure(sub["id"], reason, tactic, next_retry)

    async def _explain_failure(self, sub_id: int, reason: str, tactic: str, next_retry: Optional[datetime]) -> None:
        sub, profile, plan, customer = self._sub_context(sub_id)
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
                  f"Последние сообщения клиента: {[h['content'] for h in history if h['role'] == 'user'][-3:]}. "
                  "Напиши клиенту одно короткое сообщение: что случилось (без кодов и без обвинений), "
                  "что будет дальше и что он может сделать. Не придумывай суммы и даты, используй только эти.")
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
        await self.notify(sub["chat_id"], text, rows)
        await self.tell_owners(profile, f"Сорвалось продление: {customer['name'] or sub['chat_id']}, "
                                        f"{fmt_rub(plan.price)}. Причина: {human}. Тактика агента: {tactic}"
                                        + (f", повтор {human_date(next_retry)}" if next_retry else "") + ".")

    async def _maybe_warn_card(self, sub_id: int) -> None:
        """Проактивно: карта истечёт раньше следующего продления — предупредить заранее."""
        sub, profile, plan, customer = self._sub_context(sub_id)
        if not sub["card_exp"] or sub["warned_at"]:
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
                "Можно сразу привязать новую карту — займёт минуту.")
        await self.notify(sub["chat_id"], text, [[{"text": "💳 Привязать новую карту", "data": f"link:{sub_id}"}]])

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
        pending = len(self.store.pending_approvals())
        lines.append(f"• Возвратов: {m['refunds']} на {fmt_rub(Decimal(str(m['refunds_rub'])))}"
                     + (f", ждут вашего решения: {pending}" if pending else ""))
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
    async def tick(self) -> None:
        """Раз в TICK_SECONDS: статусы платежей, продления, повторы, чеки."""
        for pay in self.store.open_payments():
            try:
                await self._settle(pay["id"], await self.gw_for_payment(pay).get_payment(pay["id"]))
            except (McpError, McpToolError) as e:
                log.warning("статус платежа %s: %s", pay["id"], e)
        for sub in self.store.due_renewals(now()):
            await self._safe_charge(sub["id"], "renewal")
        for sub in self.store.due_retries(now()):
            await self._safe_charge(sub["id"], "retry")
        for sub in self.store.expiring_cards(now() + timedelta(days=PREDUNNING_DAYS)):
            await self._maybe_warn_card(sub["id"])
        await self.check_receipts()
        await self.morning_digest()

    async def _safe_charge(self, sub_id: int, kind: str) -> None:
        try:
            await self.charge(sub_id, kind)
        except (McpError, McpToolError) as e:
            log.error("автоплатёж подписки %s не создан: %s", sub_id, e)
            sub, profile, _, _ = self._sub_context(sub_id)
            self.store.event(profile.id, "autopay_error", sub["chat_id"], error=str(e)[:200])

    async def check_receipts(self) -> None:
        for pay in self.store.receipts_to_check():
            try:
                items = await self.gw_for_payment(pay).receipts(payment_id=pay["id"])
            except (McpError, McpToolError) as e:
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
            if src is None:
                continue
            try:
                items = await self.gw_for_payment(src).receipts(refund_id=ref["id"])
            except (McpError, McpToolError):
                continue
            if items:
                self.store.update_refund(ref["id"], receipt_status=items[0].get("status", "pending"))
