"""Telegram-бот: клиенты, владелец, кнопки."""
from __future__ import annotations

import asyncio
import hmac
import logging
from collections import defaultdict
from datetime import timedelta
from typing import Any, Dict

from .agent import Agent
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
        self._owner_mode: Dict[int, bool] = {}

    # ---------------------------------------------------------------- цикл
    async def run(self) -> None:
        offset = 0
        while True:
            try:
                for upd in await self.tg.updates(offset):
                    offset = upd["update_id"] + 1
                    asyncio.create_task(self._handle(upd))
            except asyncio.CancelledError:
                raise
            except Exception as e:
                log.warning("getUpdates: %s", e)
                await asyncio.sleep(3)

    async def _handle(self, upd: Dict[str, Any]) -> None:
        try:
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
            try:
                if self._owner_mode.get(chat_id):
                    res = await self.agent.reply_owner(chat_id, profile, text)
                else:
                    res = await self.agent.reply_customer(chat_id, profile, text)
            except (LlmError, McpError, McpToolError) as e:
                log.error("агент: %s", e)
                await self.tg.send(chat_id, "Секунду, у меня заминка со связью. Напишите, пожалуйста, ещё раз "
                                            "через минуту.")
                return
            rows = [[b] for b in res["buttons"]] or None
            await self.tg.send(chat_id, res["text"] or "Готово.", rows)

    async def _command(self, chat_id: int, name: str, text: str) -> None:
        cmd, _, arg = text.partition(" ")
        cmd = cmd.split("@")[0].lower()
        arg = arg.strip()
        if cmd == "/start":
            pid = arg if arg in self.profiles.profiles else (
                self.store.customer(chat_id)["profile_id"] if self.store.customer(chat_id) else self.default_profile)
            self.store.upsert_customer(chat_id, pid, name)
            self.store.forget(chat_id)
            profile = self.profiles.get(pid)
            rows = [[{"text": f"{p.title} — {fmt_rub(p.price)}", "data": f"plan:{p.code}"}]
                    for p in profile.plans.values()]
            await self.tg.send(chat_id, profile.greeting.strip() + "\n\nТарифы:\n" + profile.plans_text(), rows)
        elif cmd == "/status":
            await self.tg.send(chat_id, self._status_text(chat_id))
        elif cmd == "/plans":
            await self.tg.send(chat_id, self._profile_of(chat_id).plans_text())
        elif cmd == "/demo":
            await self._demo_fast_forward(chat_id)
        elif cmd == "/owner":
            if self._owner_code and hmac.compare_digest(arg, self._owner_code):
                if not self.store.customer(chat_id):
                    self.store.upsert_customer(chat_id, self.default_profile, name)
                self.store.set_owner(chat_id)
                self._owner_mode[chat_id] = True
                await self.tg.send(chat_id, "Вы владелец: сюда будут приходить заявки на возврат и сводки. "
                                            "Сейчас режим владельца — спрашивайте про оплаты свободным текстом. "
                                            "/client — вернуться в режим клиента, /admin — снова владелец.")
            else:
                await self.tg.send(chat_id, "Код не подошёл.")
        elif cmd in ("/admin", "/client"):
            c = self.store.customer(chat_id)
            if not c or not c["is_owner"]:
                await self.tg.send(chat_id, "Эта команда для владельца сервиса.")
                return
            self._owner_mode[chat_id] = cmd == "/admin"
            if cmd == "/client" and arg in self.profiles.profiles:
                self.store.upsert_customer(chat_id, arg, name)
            mode = "владельца" if self._owner_mode[chat_id] else f"клиента ({self._profile_of(chat_id).name})"
            await self.tg.send(chat_id, f"Режим {mode}.")
        elif cmd == "/reload":
            c = self.store.customer(chat_id)
            if c and c["is_owner"]:
                ids = self.profiles.reload()
                await self.tg.send(chat_id, "Профили перечитаны: " + ", ".join(ids))
        else:
            await self.tg.send(chat_id, "Не знаю такой команды. Просто напишите, что нужно, — разберусь.")

    def _status_text(self, chat_id: int) -> str:
        profile = self._profile_of(chat_id)
        s = self.store.current_subscription(chat_id, profile.id)
        if not s:
            return f"Подписки на «{profile.name}» пока нет. Напишите, какой тариф интересен, или /plans."
        plan = profile.plan(s["plan_code"])
        lines = [f"«{plan.title}» — {fmt_rub(plan.price)}", f"Статус: {s['status']}",
                 f"Оплачено до: {human_date(parse(s['period_end']))}",
                 f"Автопродление: {'включено' if s['autorenew'] else 'выключено'}"]
        if s["card_last4"]:
            lines.append(f"Карта: •••• {s['card_last4']} (до {s['card_exp']})")
        if s["last_reason"]:
            lines.append(f"Последний отказ: {REASON_HUMAN.get(s['last_reason'], s['last_reason'])}")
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
        self.store.update_subscription(s["id"], period_end=iso(now() - timedelta(seconds=1)))
        self.store.event(profile.id, "demo_fast_forward", chat_id)
        await self.tg.send(chat_id, "⏩ Промотала время: продление наступило. Через несколько секунд спишу оплату "
                                    "по сохранённой карте и расскажу, что получилось.")

    # --------------------------------------------------------------- кнопки
    async def _on_button(self, cq: Dict[str, Any]) -> None:
        chat_id = cq["message"]["chat"]["id"]
        data = cq.get("data", "")
        kind, _, rest = data.partition(":")
        await self.tg.answer(cq["id"])
        async with self._locks[chat_id]:
            if kind == "plan":
                profile = self._profile_of(chat_id)
                if rest in profile.plans:
                    res = await self.agent.reply_customer(chat_id, profile,
                                                          f"Хочу подключить тариф «{profile.plan(rest).title}».")
                    await self.tg.send(chat_id, res["text"], [[b] for b in res["buttons"]] or None)
            elif kind in ("link", "retry", "stop"):
                sub = self.store.subscription(int(rest))
                if not sub or sub["chat_id"] != chat_id:
                    return
                if kind == "link":
                    res = await self.billing.new_link(sub["id"])
                    await self.tg.send(chat_id, f"Вот ссылка на оплату {res['amount']}. Карта сохранится для "
                                                "следующих продлений.",
                                       [[{"text": f"💳 Оплатить {res['amount']}", "url": res["url"]}]])
                elif kind == "retry":
                    pay = await self.billing.charge(sub["id"], "retry")
                    if pay is None:
                        await self.tg.send(chat_id, "Эту попытку я уже делала — лучше оплатить другой картой.",
                                           [[{"text": "💳 Оплатить другой картой", "data": f"link:{sub['id']}"}]])
                else:
                    self.store.update_subscription(sub["id"], autorenew=0, status="canceled")
                    self.store.event(sub["profile_id"], "autorenew_off", chat_id)
                    await self.tg.send(chat_id, "Хорошо, автопродление отключено. Если передумаете — просто напишите.")
            elif kind == "ap":
                c = self.store.customer(chat_id)
                if not c or not c["is_owner"]:
                    await self.tg.send(chat_id, "Решение по возвратам принимает только владелец.")
                    return
                approval_id, _, verdict = rest.partition(":")
                await self.tg.send(chat_id, await self.agent.decide_refund(int(approval_id), chat_id, verdict == "yes"))
