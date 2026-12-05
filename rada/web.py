"""Страница с цифрами для владельца и жюри: сколько денег агент спас и почему он так решил."""
from __future__ import annotations

import hashlib
import json
import re
import time
from collections import defaultdict, deque
from datetime import timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional

from aiohttp import web

from .metrics import last_audit, metrics, risk_forecast
from .billing import human_date
from .profiles import REASON_HUMAN, ProfileRegistry, fmt_rub
from .store import Store, parse

TACTIC = {"retry": "повторить позже", "new_link": "попросить другую карту", "call_bank": "позвонить в банк",
          "ask_consent": "спросить согласие"}


def describe(e: Dict[str, Any], profiles: ProfileRegistry) -> Optional[str]:
    d = json.loads(e["data"]) if e["data"] else {}
    amount = fmt_rub(__import__("decimal").Decimal(e["amount"])) if e["amount"] else ""
    reason = REASON_HUMAN.get(d.get("reason", ""), d.get("reason", ""))
    k = e["kind"]
    if k == "checkout":
        return f"Выставлена ссылка на оплату тарифа ({amount}) с чеком и сохранением карты"
    if k == "subscribed":
        return f"Оформлена подписка на {amount}, карта сохранена для автопродления"
    if k == "renewed":
        return f"Автопродление прошло: {amount} списано по сохранённой карте, без участия человека"
    if k == "failed" and d.get("pay_kind") in ("renewal", "retry"):
        return f"Автосписание {amount} отклонено банком: {reason}"
    if k == "tactic":
        when = f", повтор {human_date(parse(d['retry_at']))}" if d.get("retry_at") else ""
        return f"Агент выбрал тактику «{TACTIC.get(d.get('tactic'), d.get('tactic'))}» по причине «{reason}»{when}"
    if k == "agreement":
        return f"Договорились с клиентом о дате повтора: {human_date(parse(d.get('date')))}"
    if k == "link_sent":
        return f"Отправлена ссылка на оплату другой картой ({amount})"
    if k == "rescued":
        return f"Спасено продление: {amount} вернулись через {d.get('minutes', 0)} мин после отказа"
    if k == "card_warning":
        return f"Проактивно: карта истекает ({d.get('card_exp')}) раньше продления — клиент предупреждён заранее"
    if k == "refund_requested":
        return f"Заявка на возврат {amount} — ждёт решения владельца"
    if k == "refunded":
        return f"Владелец подтвердил — возврат {amount} проведён с чеком возврата"
    if k == "refund_declined":
        return f"Владелец отклонил возврат {amount}"
    if k == "receipt_ok":
        return f"Чек зарегистрирован в ФНС (ФД № {d.get('fiscal', '—')})"
    if k == "receipt_failed":
        return "Чек не зарегистрирован — владелец получил предупреждение"
    if k == "paused":
        return f"Подписка заморожена на {d.get('days')} дн. вместо возврата"
    if k == "autorenew_off":
        return "Клиент отключил автопродление"
    if k == "retention_offered":
        return "Клиент хотел отключить продление — агент предложил остаться: тариф дешевле или заморозку"
    if k == "retained":
        return f"Удержан клиент ({d.get('how')}): сохранено {amount} в месяц"
    if k == "plan_changed":
        return f"Тариф со следующего продления сменён: {d.get('frm')} → {d.get('to')}"
    if k == "invoice_issued":
        return f"Выставлен счёт юрлицу на {amount} (MCP create_invoice)"
    if k == "invoice_expired":
        return f"Счёт на {amount} не оплачен в срок"
    if k == "audit":
        return (f"Аудит потерь: не прошло {d.get('canceled')} оплат на {amount}; агент отработал бы {d.get('agent_n')} "
                f"на {d.get('agent_rub')} ₽")
    if k == "injection_marked":
        return "Защита: клиент вставил текст под видом служебных данных — агент не принял его за факты"
    if k == "leak_blocked":
        return "Защита: ответ с внутренними инструкциями не отправлен клиенту"
    if k == "self_check":
        return ("Самопроверка: агент заявил о действии без вызова инструмента — ответ пересобран"
                + (" и действие выполнено" if d.get("fixed") else ""))
    if k == "client_connected":
        n = int(d.get("plans") or 0)
        word = "тариф" if n % 10 == 1 and n % 100 != 11 else "тарифа" if 2 <= n % 10 <= 4 and not 12 <= n % 100 <= 14 else "тарифов"
        return f"Подключён новый клиент по описанию владельца: {n} {word}, без изменения кода"
    if k == "demo_fast_forward":
        return "Демо: время промотано до даты продления"
    return None


SESSION_RE = re.compile(r"^[a-f0-9]{16,64}$")


def web_chat_id(session: str) -> int:
    from .telegram import WEB_CHAT_BASE
    return WEB_CHAT_BASE - int(hashlib.sha256(session.encode()).hexdigest()[:15], 16)  # 60 бит


def build_app(store: Store, profiles: ProfileRegistry, bot_username_ref: List[str], bot=None,
              outbox=None) -> web.Application:
    app = web.Application(client_max_size=16 * 1024)
    hits: Dict[str, deque] = defaultdict(deque)

    connects: Dict[str, deque] = defaultdict(deque)
    tasks: set = set()
    OWNER_ONLY = ("/owner", "/admin", "/client", "/reload", "/audit", "/risk", "/digest")

    def client_ip(req: web.Request) -> str:
        # X-Real-IP верим только от своего nginx; иначе любой подставит заголовок и обойдёт лимиты
        if req.remote in ("127.0.0.1", "::1") and req.headers.get("X-Real-IP"):
            return req.headers["X-Real-IP"]
        return req.remote or ""

    def spawn(coro) -> None:
        import asyncio
        task = asyncio.create_task(coro)
        tasks.add(task)
        task.add_done_callback(tasks.discard)

    def limited(req: web.Request, per_minute: int = 30, bucket: str = "chat") -> bool:
        ip = client_ip(req) + "|" + bucket
        q, t = hits[ip], time.monotonic()
        q.append(t)
        while q and t - q[0] > 60:
            q.popleft()
        return len(q) > per_minute

    async def chat_payload(req: web.Request):
        if bot is None or outbox is None:
            raise web.HTTPNotFound()
        if limited(req):
            raise web.HTTPTooManyRequests(text="слишком часто")
        try:
            data = await req.json()
        except ValueError:
            raise web.HTTPBadRequest(text="bad json")
        session = str(data.get("session", ""))
        if not SESSION_RE.match(session):
            raise web.HTTPBadRequest(text="bad session")
        return data, web_chat_id(session)

    async def api_chat(req: web.Request) -> web.Response:
        """Сообщение из чата на сайте идёт тем же путём, что из Telegram."""
        data, chat_id = await chat_payload(req)
        text = str(data.get("text", "")).strip()[:1000]
        profile = str(data.get("profile", ""))
        if not text:
            raise web.HTTPBadRequest(text="empty")
        if text == "/start" and profile in profiles.profiles:
            text = f"/start {profile}"
        elif profile in profiles.profiles and not text.startswith("/start"):
            c = store.customer(chat_id)
            if c is None or c["profile_id"] != profile:
                store.upsert_customer(chat_id, profile, "Гость сайта")  # выбранная на странице компания
                store.forget(chat_id)
        cmd = text.split()[0].lower() if text.startswith("/") else ""
        if cmd in OWNER_ONLY:
            outbox.push(chat_id, "Команды владельца доступны только в Telegram.")
            return web.json_response({"ok": True})
        if cmd == "/connect":
            q, t = connects[client_ip(req)], time.monotonic()
            while q and t - q[0] > 86400:
                q.popleft()
            if len(q) >= 2:
                outbox.push(chat_id, "На стенде можно подключить не больше двух демо-сервисов в сутки с одного "
                                     "подключения. Попробуйте завтра — или откройте уже созданный по ссылке.")
                return web.json_response({"ok": True})
            q.append(t)
        chat = {"id": chat_id, "type": "private"}
        upd = {"message": {"chat": chat, "from": {"first_name": "Гость сайта"}, "text": text}}
        spawn(bot._handle(upd))
        return web.json_response({"ok": True})

    async def api_action(req: web.Request) -> web.Response:
        data, chat_id = await chat_payload(req)
        action = str(data.get("data", ""))[:64]
        chat = {"id": chat_id, "type": "private"}
        if action.startswith("ap:"):
            outbox.push(chat_id, "Решения по возвратам принимаются в Telegram владельца.")
            return web.json_response({"ok": True})
        upd = {"callback_query": {"id": "web", "data": action, "message": {"chat": chat}}}
        spawn(bot._handle(upd))
        return web.json_response({"ok": True})

    async def api_inbox(req: web.Request) -> web.Response:
        if outbox is None:
            raise web.HTTPNotFound()
        if limited(req, per_minute=120, bucket="inbox"):
            raise web.HTTPTooManyRequests(text="слишком часто")
        session = req.query.get("session", "")
        if not SESSION_RE.match(session):
            raise web.HTTPBadRequest(text="bad session")
        after = int(req.query.get("after", "0")) if req.query.get("after", "0").isdigit() else 0
        return web.json_response({"messages": outbox.since(web_chat_id(session), after)})
    page = (Path(__file__).parent / "static" / "index.html").read_text(encoding="utf-8")

    async def index(_: web.Request) -> web.Response:
        return web.Response(text=page, content_type="text/html")

    import os
    public = os.environ.get("PUBLIC_DASHBOARD", "0") == "1"

    async def api_metrics(req: web.Request) -> web.Response:
        if not public:
            raise web.HTTPNotFound(text="страница цифр выключена (PUBLIC_DASHBOARD=0)")
        pid = req.query.get("profile") or None
        if pid and (pid not in profiles.profiles or pid.startswith("qa-")):
            pid = None
        raw_days = req.query.get("days", "30")
        days = min(365, max(1, int(raw_days))) if raw_days.isdigit() else 30
        m = metrics(store, pid, days)
        rows = store.all("SELECT * FROM events " + ("WHERE profile_id=? " if pid else "WHERE profile_id NOT LIKE 'qa-%' ") +
                         "ORDER BY id DESC LIMIT 60", *([pid] if pid else []))
        feed = []
        for r in rows:
            text = describe(dict(r), profiles)
            if text:
                ts = parse(r["ts"])
                feed.append({"time": (ts + timedelta(hours=3)).strftime("%d.%m %H:%M") if ts else "",
                             "client": profiles.profiles[r["profile_id"]].name if r["profile_id"] in profiles.profiles else r["profile_id"],
                             "kind": r["kind"], "text": text})
        bot = bot_username_ref[0] if bot_username_ref else ""
        clients = [{"id": p.id, "name": p.name + (" · демо через /connect" if p.id.startswith("c-") else ""),
                    "about": p.about, "plans": len(p.plans),
                    "link": f"https://t.me/{bot}?start={p.id}" if bot else None,
                    "refund": "пропорционально" if p.refund_mode == "prorate" else "полный",
                    "pause": p.allow_pause} for p in profiles.profiles.values() if not p.id.startswith("qa-")]
        risk = risk_forecast(store, profiles, pid, 7)
        return web.json_response({"metrics": m, "feed": feed, "clients": clients, "bot": bot, "risk": risk,
                                  "audit": last_audit(store, pid)})

    async def health(_: web.Request) -> web.Response:
        return web.json_response({"ok": True})

    app.router.add_get("/", index)
    app.router.add_get("/api/metrics", api_metrics)
    app.router.add_get("/health", health)
    app.router.add_post("/api/chat", api_chat)
    app.router.add_post("/api/action", api_action)
    app.router.add_get("/api/inbox", api_inbox)
    return app
