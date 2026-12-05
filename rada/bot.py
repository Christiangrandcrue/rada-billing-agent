"""Telegram-бот: клиенты, владелец, кнопки."""
from __future__ import annotations

import asyncio
import hmac
import json
import logging
import time
from collections import defaultdict, deque
from datetime import timedelta
from decimal import Decimal
from typing import Any, Deque, Dict, Set

from . import onboarding
from .agent import EMAIL_RE, Agent, days_arg
from .billing import Billing, human_date
from .llm import LlmError
from .mcp_client import McpError, McpToolError
from .profiles import REASON_HUMAN, ProfileRegistry, fmt_rub
from .store import Store, iso, now, parse
from .telegram import Telegram

log = logging.getLogger("rada.bot")


class Bot:
    def __init__(self, tg: Telegram, store: Store, profiles: ProfileRegistry, agent: Agent, billing: Billing,
                 default_profile: str, owner_code: str, demo_mode: bool):
        self.tg = tg
        self.store = store
        self.profiles = profiles
        self.agent = agent
        self.billing = billing
        self.default_profile = default_profile
        self._owner_code = owner_code
        self.demo_mode = demo_mode
        self._locks: Dict[int, asyncio.Lock] = defaultdict(asyncio.Lock)
        self._owner_mode: Dict[int, str] = {}  # chat -> профиль, в котором включён режим владельца
        self._tasks: Set[asyncio.Task] = set()
        self._hits: Dict[int, Deque[float]] = defaultdict(deque)
        self._code_fails: Dict[int, Deque[float]] = defaultdict(deque)
        self._wanted_plan: Dict[int, str] = {}  # выбрал тариф кнопкой, ждём почту
        self._connect_wait: Dict[int, bool] = {}  # /connect: ждём описание бизнеса
        self._drafts: Dict[int, Dict[str, Any]] = {}  # черновики профилей на подтверждение

    # ---------------------------------------------------------------- цикл
    async def run(self) -> None:
        offset = 0
        while True:
            try:
                for upd in await self.tg.updates(offset):
                    offset = upd["update_id"] + 1
                    task = asyncio.create_task(self._handle(upd))
                    self._tasks.add(task)
                    task.add_done_callback(self._tasks.discard)
            except asyncio.CancelledError:
                raise
            except Exception as e:
                log.warning("getUpdates: %s", e)
                await asyncio.sleep(3)

    def _too_fast(self, chat_id: int, per_minute: int = 15, per_day: int = 400) -> bool:
        if len(self._hits) > 5000:  # счётчики тех, кто молчит больше суток, не держим в памяти
            cutoff = time.monotonic() - 86400
            for key in [k for k, v in self._hits.items() if not v or v[-1] < cutoff]:
                del self._hits[key]
        q, t = self._hits[chat_id], time.monotonic()
        q.append(t)
        while q and t - q[0] > 86400:
            q.popleft()
        return sum(1 for x in q if t - x < 60) > per_minute or len(q) > per_day

    async def _handle(self, upd: Dict[str, Any]) -> None:
        try:
            chat = (upd.get("message") or (upd.get("callback_query") or {}).get("message") or {}).get("chat") or {}
            if chat and chat.get("type") != "private":
                return  # работаем только в личных чатах: права привязаны к человеку, а не к группе
            if chat and self._too_fast(chat["id"]):
                if len(self._hits[chat["id"]]) % 20 == 1:
                    await self.tg.send(chat["id"], "Слишком много сообщений подряд — давайте чуть медленнее 🙂")
                return
            if "callback_query" in upd:
                await self._on_button(upd["callback_query"])
            elif "message" in upd and upd["message"].get("text"):
                await self._on_message(upd["message"])
        except Exception:
            log.exception("обработка обновления упала")

    # ------------------------------------------------------------- сообщения
    def _profile_of(self, chat_id: int):
        c = self.store.customer(chat_id)
        pid = c["profile_id"] if c and c["profile_id"] in self.profiles.profiles else self.default_profile
        return self.profiles.get(pid)

    async def _on_message(self, msg: Dict[str, Any]) -> None:
        chat_id = msg["chat"]["id"]
        text = msg["text"].strip()
        name = " ".join(x for x in (msg["from"].get("first_name"), msg["from"].get("last_name")) if x)
        if text.startswith("/"):
            await self._command(chat_id, name, text)
            return
        if not self.store.customer(chat_id):
            self.store.upsert_customer(chat_id, self.default_profile, name)
        profile = self._profile_of(chat_id)
        async with self._locks[chat_id]:
            await self.tg.typing(chat_id)
            if self._connect_wait.pop(chat_id, False):
                await self._connect_draft(chat_id, text)
                return
            owner_mode = self._owner_mode.get(chat_id) == profile.id and self._is_owner(chat_id, profile)
            if not owner_mode:
                self._owner_mode.pop(chat_id, None)
            if EMAIL_RE.match(text) and not owner_mode:
                # почта — без модели: быстро и надёжно
                self.store.set_email(chat_id, text)
                self.store.remember(chat_id, "user", text)
                self.store.remember(chat_id, "assistant", "Сохранила почту для чеков.")
                plan_code = self._wanted_plan.pop(chat_id, None)
                if plan_code and plan_code in profile.plans:
                    await self._safely(chat_id, self._checkout(chat_id, profile, plan_code))
                    return
                # тариф могли выбрать словами — пусть агент продолжит разговор с уже сохранённой почтой
                text = f"Моя почта для чека: {text}"
            try:
                if owner_mode:
                    res = await self.agent.reply_owner(chat_id, profile, text)
                else:
                    res = await self.agent.reply_customer(chat_id, profile, text)
            except (LlmError, McpError, McpToolError) as e:
                # модель недоступна — деньги не должны ждать модель: даём действия кнопками
                log.error("агент: %s", e)
                await self.tg.send(chat_id, "Сейчас отвечаю в упрощённом режиме — выберите действие кнопкой:",
                                   self._fallback_rows(chat_id, profile))
                return
            rows = [[b] for b in res["buttons"]] or None
            await self.tg.send(chat_id, res["text"] or "Готово.", rows)

    async def _safely(self, chat_id: int, coro) -> None:
        """Действие с деньгами из кнопки: при сбое ЮKassa клиент получает понятный ответ, а не тишину."""
        try:
            await coro
        except (McpError, McpToolError, asyncio.TimeoutError) as e:
            log.error("действие для %s: ЮKassa не ответила: %s", chat_id, e)
            await self.tg.send(chat_id, "ЮKassa сейчас не ответила — денег не списано. Попробуйте ещё раз через "
                                        "минуту.", self._fallback_rows(chat_id, self._profile_of(chat_id)))
        except Exception:
            log.exception("действие для %s упало", chat_id)
            await self.tg.send(chat_id, "Что-то пошло не так с моей стороны — денег не списано. Попробуйте ещё раз "
                                        "через минуту или напишите, что нужно.")

    async def _command(self, chat_id: int, name: str, text: str) -> None:
        cmd, _, arg = text.partition(" ")
        cmd = cmd.split("@")[0].lower()
        arg = arg.strip()
        if cmd == "/start":
            pid = arg if arg in self.profiles.profiles else (
                self.store.customer(chat_id)["profile_id"] if self.store.customer(chat_id) else self.default_profile)
            self.store.upsert_customer(chat_id, pid, name)
            self.store.forget(chat_id)
            self._owner_mode.pop(chat_id, None)
            profile = self.profiles.get(pid)
            await self.tg.send(chat_id, profile.greeting.strip() + "\n\nТарифы:\n" + profile.plans_text(),
                               self._plan_rows(profile))
        elif cmd == "/status":
            await self.tg.send(chat_id, self._status_text(chat_id))
        elif cmd == "/plans":
            profile = self._profile_of(chat_id)
            await self.tg.send(chat_id, profile.plans_text(), self._plan_rows(profile))
        elif cmd == "/demo":
            await self._demo_fast_forward(chat_id)
        elif cmd == "/owner":
            fails, t = self._code_fails[chat_id], time.monotonic()
            while fails and t - fails[0] > 3600:
                fails.popleft()
            if len(fails) >= 5:
                await self.tg.send(chat_id, "Слишком много попыток. Попробуйте через час.")
                return
            if self._owner_code and len(arg) == len(self._owner_code) and hmac.compare_digest(arg, self._owner_code):
                if not self.store.customer(chat_id):
                    self.store.upsert_customer(chat_id, self.default_profile, name)
                self.store.set_owner(chat_id)
                self._owner_mode[chat_id] = self._profile_of(chat_id).id
                log.warning("владелец установки подтверждён: chat %s", chat_id)
                await self.tg.send(chat_id, "Вы владелец: сюда будут приходить заявки на возврат и сводки. "
                                            "Сейчас режим владельца — спрашивайте про оплаты свободным текстом. "
                                            "/client — вернуться в режим клиента, /admin — снова владелец.")
            else:
                fails.append(t)
                log.warning("неверный код владельца: chat %s (%s попыток за час)", chat_id, len(fails))
                await self.tg.send(chat_id, "Код не подошёл.")
        elif cmd == "/digest":
            profile = self._profile_of(chat_id)
            if self._is_owner(chat_id, profile):
                await self.tg.send(chat_id, self.billing.digest_text(profile, days_arg({"days": arg}, 1)))
            else:
                await self.tg.send(chat_id, "Сводка доступна владельцу сервиса.")
        elif cmd in ("/audit", "/risk"):
            profile = self._profile_of(chat_id)
            if not self._is_owner(chat_id, profile):
                await self.tg.send(chat_id, "Эта команда для владельца сервиса.")
                return
            await self.tg.typing(chat_id)
            h = self.agent._owner_handlers(profile)
            try:
                if cmd == "/audit":
                    res = await h["loss_audit"]({"days": arg or None})
                    await self.tg.send(chat_id, res.get("report") or res.get("error", "Аудит недоступен"))
                else:
                    r = await h["revenue_at_risk"]({"days": arg or None})
                    if not r["count"]:
                        await self.tg.send(chat_id, f"На ближайшие {r['days']} дн. продлений под риском нет ✅")
                    else:
                        lines = [f"Под риском {r['count']} продл. на {fmt_rub(Decimal(str(r['rub'])))} за {r['days']} дн.:"]
                        lines += [f"• {i['renew']} · {i['plan']} · {', '.join(i['risks'])}"
                                  + (" — уже работаю" if i["handled"] else "") for i in r["items"][:10]]
                        await self.tg.send(chat_id, "\n".join(lines))
            except Exception as e:  # владелец должен получить ответ, а не тишину
                log.exception("отчёт %s", cmd)
                await self.tg.send(chat_id, f"Не получилось собрать отчёт: ЮKassa не ответила ({type(e).__name__}). "
                                            "Попробуйте через минуту.")
        elif cmd == "/connect":
            if not self._may_connect(chat_id):
                await self.tg.send(chat_id, "Подключение новых сервисов доступно владельцу установки "
                                            "(в демо — до двух сервисов на человека).")
                return
            if not self.store.customer(chat_id):
                self.store.upsert_customer(chat_id, self.default_profile, name)
            self._connect_wait[chat_id] = True
            await self.tg.send(chat_id, "Подключим ваш сервис за минуту, без программиста. Опишите одним сообщением:\n"
                                        "• что продаёте по подписке;\n• тарифы — цена и срок;\n"
                                        "• как поступать с возвратами и можно ли заморозить;\n"
                                        "• каким тоном общаться с клиентами.\n\n"
                                        "Например: «Студия йоги. Абонемент 8 занятий — 4 500 ₽ на месяц, безлимит — "
                                        "7 900 ₽. Деньги не возвращаем, но можно заморозить до 14 дней. Общаемся на ты, тепло».")
        elif cmd in ("/admin", "/client"):
            profile = self._profile_of(chat_id)
            if not self._is_owner(chat_id, profile):
                await self.tg.send(chat_id, "Эта команда для владельца сервиса.")
                return
            if cmd == "/admin":
                self._owner_mode[chat_id] = profile.id
                await self.tg.send(chat_id, f"Режим владельца · {profile.name}. Спрашивайте про оплаты.")
            else:
                self._owner_mode.pop(chat_id, None)
                await self.tg.send(chat_id, f"Режим клиента · {profile.name}.")
        elif cmd == "/reload":
            c = self.store.customer(chat_id)
            if c and c["is_owner"]:
                ids = self.profiles.reload()
                await self.tg.send(chat_id, "Профили перечитаны: " + ", ".join(ids))
        else:
            await self.tg.send(chat_id, "Не знаю такой команды. Просто напишите, что нужно, — разберусь.")

    def _may_connect(self, chat_id: int) -> bool:
        if chat_id in self.store.owners():
            return True
        if not self.demo_mode:
            return False
        mine = sum(1 for p in self.profiles.profiles.values() if p.id.startswith("c-") and chat_id in p.owner_chat_ids)
        return mine < 2

    def _is_owner(self, chat_id: int, profile=None) -> bool:
        profile = profile or self._profile_of(chat_id)
        return chat_id in self.billing.owners(profile)

    @staticmethod
    def _plan_rows(profile):
        return [[{"text": f"{p.title} — {fmt_rub(p.price)}", "data": f"plan:{p.code}"}] for p in profile.plans.values()]

    def _fallback_rows(self, chat_id: int, profile):
        s = self.store.current_subscription(chat_id, profile.id)
        rows = [[{"text": "Моя подписка", "data": "status:0"}]]
        if s and s["status"] == "past_due":
            rows.insert(0, [{"text": "💳 Оплатить другой картой", "data": f"link:{s['id']}"}])
            rows.insert(0, [{"text": "🔁 Повторить списание", "data": f"retry:{s['id']}"}])
        elif not s or s["status"] == "pending":
            rows = self._plan_rows(profile) + rows
        return rows

    async def _checkout(self, chat_id: int, profile, plan_code: str) -> None:
        c = self.store.customer(chat_id)
        plan = profile.plan(plan_code)
        res = await self.billing.start(chat_id, profile, plan, c["email"])
        if "error" in res:
            await self.tg.send(chat_id, "У вас уже есть подписка — посмотрите /status. Чтобы сменить тариф, "
                                        "напишите мне.")
            return
        self.store.remember(chat_id, "assistant", f"Создала оплату тарифа «{plan.title}» на {res['amount']}.")
        await self.tg.send(chat_id, f"Тариф «{plan.title}» — {res['amount']} за {plan.period_days} дн. Карта "
                                    "сохранится для автопродления, чек придёт на почту. Отключить продление "
                                    "можно в любой момент — просто напишите мне.",
                           [[{"text": f"💳 Оплатить {res['amount']}", "url": res["url"]}]])

    def _status_text(self, chat_id: int) -> str:
        profile = self._profile_of(chat_id)
        s = self.store.current_subscription(chat_id, profile.id)
        if not s:
            return f"Подписки на «{profile.name}» пока нет. Напишите, какой тариф интересен, или /plans."
        plan = profile.plan(s["plan_code"])
        status = {"active": "активна", "past_due": "продление не оплачено", "pending": "ждёт первой оплаты"}
        lines = [f"«{plan.title}» — {fmt_rub(plan.price)}", f"Статус: {status.get(s['status'], s['status'])}",
                 f"Оплачено до: {human_date(parse(s['period_end']))}",
                 f"Автопродление: {'включено' if s['autorenew'] else 'выключено'}"
                 + (" (по счёту)" if s["billing_mode"] == "invoice" else "")]
        nxt = profile.plans.get(s["pending_plan"] or "")
        if nxt:
            lines.append(f"Со следующего продления: «{nxt.title}» — {fmt_rub(nxt.price)}")
        if s["card_last4"]:
            lines.append(f"Карта: •••• {s['card_last4']} (до {s['card_exp']})")
        if s["last_reason"]:
            lines.append(f"Последний отказ: {REASON_HUMAN.get(s['last_reason'], s['last_reason'])}")
        if s["next_retry_at"]:
            lines.append(f"Повтор списания: {human_date(parse(s['next_retry_at']))}")
        if int(s["paused_days"] or 0):
            lines.append(f"Заморозка в этом периоде: {s['paused_days']} дн.")
        req = self.store.open_refund_request(s["id"])
        if req:
            lines.append(f"Заявка на возврат №{req['id']} — у владельца")
        return "\n".join(lines)

    async def _demo_fast_forward(self, chat_id: int) -> None:
        """Демо для жюри: «промотать» месяц, чтобы увидеть автопродление прямо сейчас."""
        if not self.demo_mode:
            await self.tg.send(chat_id, "Демо-режим выключен.")
            return
        profile = self._profile_of(chat_id)
        s = self.store.current_subscription(chat_id, profile.id)
        if not s or s["status"] != "active":
            await self.tg.send(chat_id, "Сначала оформите подписку — потом можно промотать время до продления.")
            return
        renew = human_date(parse(s["period_end"]))
        self.store.event(profile.id, "demo_fast_forward", chat_id)
        if not s["autorenew"]:
            # продлевать не нужно — показываем, что подписка спокойно заканчивается без списания
            self.store.update_subscription(s["id"], period_end=iso(now() - timedelta(seconds=1)))
            await self.tg.send(chat_id, f"⏩ Промотала время до {renew}. Автопродление выключено — списывать не буду, "
                                        "подписка закончится.")
            return
        if s["billing_mode"] == "invoice":
            await self.tg.send(chat_id, "Подписка оплачивается по счёту: новый счёт приходит сам за 3 дня до конца "
                                        "периода — списаний с карты нет.")
            return
        if self.store.open_refund_request(s["id"]):
            await self.tg.send(chat_id, "По подписке открыта заявка на возврат — пока владелец решает, продление не "
                                        "списываю.")
            return
        if not s["reminded_at"]:  # как в жизни: сначала напоминание за 3 дня с кнопкой «Отключить»
            await self.billing._remind_renewal(s["id"])
        await self.tg.send(chat_id, f"⏩ Промотала время до {renew}: продление наступило. Списываю по сохранённой "
                                    "карте — срок продлится от текущей даты окончания.")
        await self._safely(chat_id, self._demo_charge(chat_id, s["id"]))

    async def _demo_charge(self, chat_id: int, sub_id: int) -> None:
        if await self.billing.charge(sub_id, "renewal", force=True) is None:
            await self.tg.send(chat_id, "Это продление уже списывалось — посмотрите /status.")

    # --------------------------------------------------------------- кнопки
    async def _on_button(self, cq: Dict[str, Any]) -> None:
        chat_id = cq["message"]["chat"]["id"]
        data = cq.get("data", "")
        kind, _, rest = data.partition(":")
        await self.tg.answer(cq["id"])
        async with self._locks[chat_id]:
            if kind == "plan":
                profile = self._profile_of(chat_id)
                if rest not in profile.plans:
                    return
                c = self.store.customer(chat_id)
                if c and c["email"]:
                    await self._safely(chat_id, self._checkout(chat_id, profile, rest))
                else:
                    self._wanted_plan[chat_id] = rest
                    await self.tg.send(chat_id, f"Отличный выбор — «{profile.plan(rest).title}». "
                                                "Напишите почту, на неё придёт чек.")
            elif kind == "status":
                await self.tg.send(chat_id, self._status_text(chat_id))
            elif kind in ("link", "retry", "stop"):
                sub = self.store.subscription(int(rest))
                if not sub or sub["chat_id"] != chat_id:
                    return
                if kind == "link":
                    if sub["status"] not in ("active", "past_due", "pending"):
                        await self.tg.send(chat_id, "Эта подписка закрыта. Чтобы подключить тариф заново — /start")
                        return
                    await self._safely(chat_id, self._send_link(chat_id, sub["id"]))
                elif kind == "retry":
                    if sub["status"] != "past_due":
                        await self.tg.send(chat_id, "Сейчас списывать нечего — подписка в порядке. /status")
                        return
                    await self._safely(chat_id, self._retry_now(chat_id, sub["id"]))
                else:
                    await self._stop_autorenew(chat_id, sub)
            elif kind == "cn":
                if rest in ("ok", "redo") and self._may_connect(chat_id):
                    await self._connect_confirm(chat_id, rest == "ok")
            elif kind == "ap":
                approval_id, _, verdict = rest.partition(":")
                row = self.store.approval(int(approval_id))
                sub = self.store.subscription(int(json.loads(row["payload"])["sub_id"])) if row else None
                if not sub or not self._is_owner(chat_id, self.profiles.get(sub["profile_id"])):
                    await self.tg.send(chat_id, "Решение по возвратам принимает только владелец.")
                    return
                await self.tg.send(chat_id, await self.agent.decide_refund(int(approval_id), chat_id, verdict == "yes"))

    async def _send_link(self, chat_id: int, sub_id: int) -> None:
        res = await self.billing.new_link(sub_id)
        await self.tg.send(chat_id, f"Вот ссылка на оплату {res['amount']}. Карта сохранится для следующих продлений.",
                           [[{"text": f"💳 Оплатить {res['amount']}", "url": res["url"]}]])

    async def _retry_now(self, chat_id: int, sub_id: int) -> None:
        sub = self.store.subscription(sub_id)
        if not self.billing.can_retry_card(sub, self.profiles.get(sub["profile_id"])):
            await self.tg.send(chat_id, "Повтор с этой карты уже не поможет — лучше оплатить другой картой.",
                               [[{"text": "💳 Оплатить другой картой", "data": f"link:{sub_id}"}]])
            return
        pay = await self.billing.charge(sub_id, "retry")
        if pay is None:
            await self.tg.send(chat_id, "Эту попытку я уже делала — лучше оплатить другой картой.",
                               [[{"text": "💳 Оплатить другой картой", "data": f"link:{sub_id}"}]])

    async def _stop_autorenew(self, chat_id: int, sub) -> None:
        """Кнопка «Нет, отключить»: оплаченный срок не отнимаем — закрываем только просрочку."""
        async with self.billing.lock(sub["id"]):
            sub = self.store.subscription(sub["id"])
            if sub["status"] == "past_due":
                self.store.update_subscription(sub["id"], autorenew=0, status="canceled", next_retry_at=None)
                text = "Хорошо, продлевать не буду — подписка закрыта. Если передумаете — просто напишите."
            elif sub["status"] == "active":
                self.store.update_subscription(sub["id"], autorenew=0, next_retry_at=None, pending_plan=None)
                text = (f"Хорошо, автопродление отключено. Подписка доработает до "
                        f"{human_date(parse(sub['period_end']))}. Если передумаете — просто напишите.")
            else:
                await self.tg.send(chat_id, "Автопродление уже отключено. /status")
                return
        self.store.event(sub["profile_id"], "autorenew_off", chat_id)
        await self.tg.send(chat_id, text)

    # -------------------------------------------------- подключение клиента
    async def _connect_draft(self, chat_id: int, text: str) -> None:
        try:
            taken = [p.name for p in self.profiles.profiles.values()]
            draft = await onboarding.draft_profile(self.agent.llm, text, chat_id, taken)
        except onboarding.OnboardingError as e:
            self._connect_wait[chat_id] = True
            await self.tg.send(chat_id, f"Не получилось: {e}. Опишите, пожалуйста, ещё раз.")
            return
        except LlmError:
            await self.tg.send(chat_id, "Модель сейчас недоступна — попробуйте /connect через пару минут.")
            return
        except Exception:  # неожиданный ответ модели не должен оставлять владельца без ответа
            log.exception("черновик профиля для %s", chat_id)
            self._connect_wait[chat_id] = True
            await self.tg.send(chat_id, "Не получилось разобрать описание. Опишите сервис ещё раз: тарифы с ценами, "
                                        "правила возвратов и заморозки, как обращаться к клиентам.")
            return
        self._drafts[chat_id] = draft
        await self.tg.send(chat_id, onboarding.preview(draft),
                           [[{"text": "✅ Подключить", "data": "cn:ok"}],
                            [{"text": "✏️ Описать заново", "data": "cn:redo"}]])

    async def _connect_confirm(self, chat_id: int, ok: bool) -> None:
        if not ok:
            self._drafts.pop(chat_id, None)
            self._connect_wait[chat_id] = True
            await self.tg.send(chat_id, "Хорошо, опишите сервис ещё раз — учту всё, что напишете.")
            return
        draft = self._drafts.pop(chat_id, None)
        if not draft or self.profiles.generated is None:
            await self.tg.send(chat_id, "Черновик устарел — начните заново: /connect")
            return
        try:
            onboarding.save(draft, self.profiles.generated)
        except onboarding.OnboardingError as e:
            await self.tg.send(chat_id, f"Не получилось сохранить: {e}.")
            return
        self.profiles.reload()
        name = (self.store.customer(chat_id) or {"name": ""})["name"]
        self.store.upsert_customer(chat_id, draft["id"], name)
        self.store.forget(chat_id)
        self.store.event(draft["id"], "client_connected", chat_id, plans=len(draft["plans"]))
        link = f"https://t.me/{self.tg.username}?start={draft['id']}"
        await self.tg.send(chat_id, f"Готово ✅ «{draft['name']}» подключён — без единой строки кода.\n\n"
                                    f"Ссылка для ваших клиентов: {link}\n\n"
                                    "Вы — владелец: сюда придут заявки на возврат и сводки. Сейчас вы в режиме "
                                    "клиента своего сервиса — попробуйте оплатить тариф. /admin — режим владельца.",
                           self._plan_rows(self.profiles.get(draft["id"])))
