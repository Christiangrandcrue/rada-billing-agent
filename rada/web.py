"""Страница с цифрами для владельца и жюри: сколько денег агент спас и почему он так решил."""
from __future__ import annotations

import json
from datetime import timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional

from aiohttp import web

from .metrics import metrics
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
    if k == "self_check":
        return ("Самопроверка: агент заявил о действии без вызова инструмента — ответ пересобран"
                + (" и действие выполнено" if d.get("fixed") else ""))
    if k == "client_connected":
        return f"Подключён новый клиент по описанию владельца: {d.get('plans')} тариф(а), без изменения кода"
    if k == "demo_fast_forward":
        return "Демо: время промотано до даты продления"
    return None


def build_app(store: Store, profiles: ProfileRegistry, bot_username_ref: List[str]) -> web.Application:
    app = web.Application()
    page = (Path(__file__).parent / "static" / "index.html").read_text(encoding="utf-8")

    async def index(_: web.Request) -> web.Response:
        return web.Response(text=page, content_type="text/html")

    async def api_metrics(req: web.Request) -> web.Response:
        pid = req.query.get("profile") or None
        if pid and pid not in profiles.profiles:
            pid = None
        raw_days = req.query.get("days", "30")
        days = min(365, max(1, int(raw_days))) if raw_days.isdigit() else 30
        m = metrics(store, pid, days)
        rows = store.all("SELECT * FROM events " + ("WHERE profile_id=? " if pid else "") +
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
                    "pause": p.allow_pause} for p in profiles.profiles.values()]
        return web.json_response({"metrics": m, "feed": feed, "clients": clients, "bot": bot})

    async def health(_: web.Request) -> web.Response:
        return web.json_response({"ok": True})

    app.router.add_get("/", index)
    app.router.add_get("/api/metrics", api_metrics)
    app.router.add_get("/health", health)
    return app
