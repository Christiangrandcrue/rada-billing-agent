"""Замер на стенде: что произошло с каждым сорвавшимся продлением и сколько времени это заняло.

    DB_PATH=/srv/rada-hack/data/rada.sqlite3 python -m scripts.stand_report

Условия сравнения (печатаются вместе с цифрами): ручной процесс — те же шаги, которые агент делает сам.
"""
from __future__ import annotations

import json
import os
import sqlite3
from datetime import datetime
from statistics import median

MANUAL_STEPS = [
    "заметить отказ автосписания в кабинете ЮKassa",
    "найти клиента и причину отказа",
    "написать клиенту, что случилось и что сделать",
    "создать новую ссылку на оплату с чеком",
    "дождаться и проверить оплату",
    "продлить доступ и проверить чек",
]


def ts(s: str) -> datetime:
    return datetime.fromisoformat(s)


def main() -> None:
    db = sqlite3.connect(os.environ.get("DB_PATH", "data/rada.sqlite3"))
    db.row_factory = sqlite3.Row
    events = db.execute("SELECT * FROM events ORDER BY id").fetchall()
    by_chat = {}
    for e in events:
        by_chat.setdefault((e["profile_id"], e["chat_id"]), []).append(e)

    notify_secs, rescue_mins, rescued, failed = [], [], 0, 0
    for key, evs in by_chat.items():
        first_fail, notified = None, False
        for e in evs:
            d = json.loads(e["data"]) if e["data"] else {}
            if e["kind"] == "failed" and d.get("pay_kind") in ("renewal", "retry") and first_fail is None:
                first_fail, notified = e, False
                failed += 1
            elif e["kind"] == "tactic" and first_fail is not None and not notified:
                notify_secs.append((ts(e["ts"]) - ts(first_fail["ts"])).total_seconds())
                notified = True
            elif e["kind"] == "rescued" and first_fail is not None:
                rescued += 1
                rescue_mins.append((ts(e["ts"]) - ts(first_fail["ts"])).total_seconds() / 60)
                first_fail = None

    llm = db.execute("SELECT purpose, COUNT(*) n, AVG(tokens_in+tokens_out) t, AVG(ms) ms FROM llm_usage "
                     "GROUP BY purpose").fetchall()
    receipts = db.execute("SELECT receipt_status, COUNT(*) n FROM payments WHERE status='succeeded' "
                          "GROUP BY receipt_status").fetchall()

    print("ЗАМЕР НА СТЕНДЕ")
    print(f"Сорвавшихся продлений: {failed}, спасено: {rescued}"
          + (f" ({round(rescued / failed * 100)}%)" if failed else ""))
    if notify_secs:
        print(f"От отказа банка до сообщения клиенту с причиной и выходом: медиана {median(notify_secs):.0f} с")
    if rescue_mins:
        print(f"От отказа до оплаты: медиана {median(rescue_mins):.1f} мин (минимум {min(rescue_mins):.1f})")
    print("Действий человека на один отказ: 0 (возвраты — 1 кнопка владельца)")
    print("Чеки по успешным платежам:", ", ".join(f"{r['receipt_status'] or 'ещё не проверен'}: {r['n']}" for r in receipts))
    for r in llm:
        print(f"Модель, {r['purpose']}: {r['n']} обращений, ~{r['t']:.0f} токенов, ~{r['ms'] / 1000:.1f} с")
    print("\nУСЛОВИЯ СРАВНЕНИЯ — ручной процесс на один отказ:")
    for i, step in enumerate(MANUAL_STEPS, 1):
        print(f"  {i}. {step}")
    print("Время ручного процесса зависит от того, когда менеджер заглянет в кабинет; агент реагирует в тот же тик.")


if __name__ == "__main__":
    main()
