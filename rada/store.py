"""Хранилище агента (SQLite).

MCP не принимает metadata, поэтому связь «платёж ↔ клиент ↔ подписка» храним у себя.
Здесь же — журнал событий для страницы с цифрами и очередь решений владельца.
"""
from __future__ import annotations

import json
import sqlite3
import time
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional

SCHEMA = """
CREATE TABLE IF NOT EXISTS customers (
    chat_id     INTEGER PRIMARY KEY,
    profile_id  TEXT NOT NULL,
    name        TEXT NOT NULL DEFAULT '',
    email       TEXT NOT NULL DEFAULT '',
    is_owner    INTEGER NOT NULL DEFAULT 0,
    created_at  TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS subscriptions (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    chat_id           INTEGER NOT NULL,
    profile_id        TEXT NOT NULL,
    plan_code         TEXT NOT NULL,
    status            TEXT NOT NULL,          -- pending | active | past_due | paused | canceled
    period_end        TEXT,
    payment_method_id TEXT,
    autorenew         INTEGER NOT NULL DEFAULT 1,
    attempts          INTEGER NOT NULL DEFAULT 0,
    next_retry_at     TEXT,
    last_reason       TEXT,
    failed_at         TEXT,
    card_last4        TEXT,
    card_exp          TEXT,                   -- YYYY-MM, из API (MCP срок карты не отдаёт)
    warned_at         TEXT,                   -- когда предупредили об истекающей карте
    agreed_at         TEXT,                   -- дата повтора, о которой договорились с клиентом
    created_at        TEXT NOT NULL,
    updated_at        TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS payments (
    id              TEXT PRIMARY KEY,
    subscription_id INTEGER NOT NULL,
    kind            TEXT NOT NULL,            -- initial | renewal | retry | link
    period_key      TEXT,
    amount          TEXT NOT NULL,
    status          TEXT NOT NULL,
    reason          TEXT,
    receipt_status  TEXT,
    created_at      TEXT NOT NULL,
    updated_at      TEXT NOT NULL
);
-- защита от двойного списания: одна попытка каждого вида на период подписки
CREATE UNIQUE INDEX IF NOT EXISTS uq_payment_attempt ON payments(subscription_id, period_key, kind)
    WHERE period_key IS NOT NULL;
CREATE TABLE IF NOT EXISTS refunds (
    id             TEXT PRIMARY KEY,
    payment_id     TEXT NOT NULL,
    amount         TEXT NOT NULL,
    status         TEXT NOT NULL,
    receipt_status TEXT,
    created_at     TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS approvals (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    kind        TEXT NOT NULL,                -- refund
    chat_id     INTEGER NOT NULL,
    payload     TEXT NOT NULL,
    status      TEXT NOT NULL DEFAULT 'pending',
    decided_by  INTEGER,
    created_at  TEXT NOT NULL,
    decided_at  TEXT
);
CREATE TABLE IF NOT EXISTS events (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    ts          TEXT NOT NULL,
    profile_id  TEXT NOT NULL,
    chat_id     INTEGER,
    kind        TEXT NOT NULL,
    amount      TEXT,
    data        TEXT
);
CREATE TABLE IF NOT EXISTS history (
    id       INTEGER PRIMARY KEY AUTOINCREMENT,
    chat_id  INTEGER NOT NULL,
    role     TEXT NOT NULL,
    content  TEXT NOT NULL,
    ts       TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS llm_usage (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    ts         TEXT NOT NULL,
    purpose    TEXT NOT NULL,
    tokens_in  INTEGER NOT NULL,
    tokens_out INTEGER NOT NULL,
    ms         INTEGER NOT NULL
);
"""


def now() -> datetime:
    return datetime.now(timezone.utc)


def iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat(timespec="seconds")


def parse(ts: Optional[str]) -> Optional[datetime]:
    return datetime.fromisoformat(ts) if ts else None


class Store:
    def __init__(self, path: str):
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path, isolation_level=None, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.executescript(SCHEMA)

    @contextmanager
    def tx(self) -> Iterator[sqlite3.Connection]:
        self.db.execute("BEGIN IMMEDIATE")
        try:
            yield self.db
            self.db.execute("COMMIT")
        except Exception:
            self.db.execute("ROLLBACK")
            raise

    def one(self, sql: str, *args: Any) -> Optional[sqlite3.Row]:
        return self.db.execute(sql, args).fetchone()

    def all(self, sql: str, *args: Any) -> List[sqlite3.Row]:
        return self.db.execute(sql, args).fetchall()

    # --- клиенты ---------------------------------------------------------
    def customer(self, chat_id: int) -> Optional[sqlite3.Row]:
        return self.one("SELECT * FROM customers WHERE chat_id=?", chat_id)

    def upsert_customer(self, chat_id: int, profile_id: str, name: str) -> sqlite3.Row:
        self.db.execute(
            "INSERT INTO customers(chat_id, profile_id, name, created_at) VALUES(?,?,?,?) "
            "ON CONFLICT(chat_id) DO UPDATE SET profile_id=excluded.profile_id, name=excluded.name",
            (chat_id, profile_id, name, iso(now())),
        )
        return self.customer(chat_id)  # type: ignore[return-value]

    def set_email(self, chat_id: int, email: str) -> None:
        self.db.execute("UPDATE customers SET email=? WHERE chat_id=?", (email, chat_id))

    def set_owner(self, chat_id: int, flag: bool = True) -> None:
        self.db.execute("UPDATE customers SET is_owner=? WHERE chat_id=?", (1 if flag else 0, chat_id))

    def owners(self) -> List[int]:
        return [r["chat_id"] for r in self.all("SELECT chat_id FROM customers WHERE is_owner=1")]

    # --- подписки --------------------------------------------------------
    def subscription(self, sub_id: int) -> Optional[sqlite3.Row]:
        return self.one("SELECT * FROM subscriptions WHERE id=?", sub_id)

    def current_subscription(self, chat_id: int, profile_id: str) -> Optional[sqlite3.Row]:
        return self.one(
            "SELECT * FROM subscriptions WHERE chat_id=? AND profile_id=? AND status!='canceled' "
            "ORDER BY id DESC LIMIT 1", chat_id, profile_id)

    def create_subscription(self, chat_id: int, profile_id: str, plan_code: str) -> int:
        ts = iso(now())
        cur = self.db.execute(
            "INSERT INTO subscriptions(chat_id, profile_id, plan_code, status, created_at, updated_at) "
            "VALUES(?,?,?,?,?,?)", (chat_id, profile_id, plan_code, "pending", ts, ts))
        return int(cur.lastrowid)

    def update_subscription(self, sub_id: int, **fields: Any) -> None:
        fields["updated_at"] = iso(now())
        cols = ", ".join(f"{k}=?" for k in fields)
        self.db.execute(f"UPDATE subscriptions SET {cols} WHERE id=?", (*fields.values(), sub_id))

    def due_renewals(self, at: datetime) -> List[sqlite3.Row]:
        return self.all(
            "SELECT * FROM subscriptions WHERE status='active' AND autorenew=1 "
            "AND payment_method_id IS NOT NULL AND period_end<=?", iso(at))

    def expiring_cards(self, horizon: datetime) -> List[sqlite3.Row]:
        return self.all(
            "SELECT * FROM subscriptions WHERE status='active' AND autorenew=1 AND warned_at IS NULL "
            "AND card_exp IS NOT NULL AND period_end<=?", iso(horizon))

    def due_retries(self, at: datetime) -> List[sqlite3.Row]:
        return self.all(
            "SELECT * FROM subscriptions WHERE status='past_due' AND next_retry_at IS NOT NULL "
            "AND next_retry_at<=? AND payment_method_id IS NOT NULL", iso(at))

    # --- платежи ---------------------------------------------------------
    def add_payment(self, payment_id: str, sub_id: int, kind: str, amount: Decimal,
                    status: str, period_key: Optional[str] = None) -> None:
        ts = iso(now())
        self.db.execute(
            "INSERT OR IGNORE INTO payments(id, subscription_id, kind, period_key, amount, status, created_at, updated_at) "
            "VALUES(?,?,?,?,?,?,?,?)", (payment_id, sub_id, kind, period_key, f"{amount:.2f}", status, ts, ts))

    def attempt_exists(self, sub_id: int, period_key: str, kind: str) -> bool:
        return self.one("SELECT 1 FROM payments WHERE subscription_id=? AND period_key=? AND kind=?",
                        sub_id, period_key, kind) is not None

    def update_payment(self, payment_id: str, **fields: Any) -> None:
        fields["updated_at"] = iso(now())
        cols = ", ".join(f"{k}=?" for k in fields)
        self.db.execute(f"UPDATE payments SET {cols} WHERE id=?", (*fields.values(), payment_id))

    def payment(self, payment_id: str) -> Optional[sqlite3.Row]:
        return self.one("SELECT * FROM payments WHERE id=?", payment_id)

    def open_payments(self) -> List[sqlite3.Row]:
        return self.all("SELECT * FROM payments WHERE status IN ('pending','waiting_for_capture')")

    def receipts_to_check(self) -> List[sqlite3.Row]:
        return self.all("SELECT * FROM payments WHERE status='succeeded' AND "
                        "(receipt_status IS NULL OR receipt_status='pending')")

    def last_paid(self, sub_id: int) -> Optional[sqlite3.Row]:
        return self.one("SELECT * FROM payments WHERE subscription_id=? AND status='succeeded' "
                        "ORDER BY created_at DESC LIMIT 1", sub_id)

    # --- возвраты и решения владельца --------------------------------------
    def add_refund(self, refund_id: str, payment_id: str, amount: Decimal, status: str) -> None:
        self.db.execute("INSERT OR IGNORE INTO refunds(id, payment_id, amount, status, created_at) VALUES(?,?,?,?,?)",
                        (refund_id, payment_id, f"{amount:.2f}", status, iso(now())))

    def refunds_to_check(self) -> List[sqlite3.Row]:
        return self.all("SELECT * FROM refunds WHERE receipt_status IS NULL OR receipt_status='pending' "
                        "OR status='pending'")

    def update_refund(self, refund_id: str, **fields: Any) -> None:
        cols = ", ".join(f"{k}=?" for k in fields)
        self.db.execute(f"UPDATE refunds SET {cols} WHERE id=?", (*fields.values(), refund_id))

    def add_approval(self, kind: str, chat_id: int, payload: Dict[str, Any]) -> int:
        cur = self.db.execute("INSERT INTO approvals(kind, chat_id, payload, created_at) VALUES(?,?,?,?)",
                              (kind, chat_id, json.dumps(payload, ensure_ascii=False), iso(now())))
        return int(cur.lastrowid)

    def approval(self, approval_id: int) -> Optional[sqlite3.Row]:
        return self.one("SELECT * FROM approvals WHERE id=?", approval_id)

    def decide(self, approval_id: int, status: str, owner_id: int) -> bool:
        """Атомарно: решение принимается один раз, повторное нажатие кнопки ничего не делает."""
        cur = self.db.execute(
            "UPDATE approvals SET status=?, decided_by=?, decided_at=? WHERE id=? AND status='pending'",
            (status, owner_id, iso(now()), approval_id))
        return cur.rowcount == 1

    def set_approval_status(self, approval_id: int, status: str) -> None:
        self.db.execute("UPDATE approvals SET status=? WHERE id=?", (status, approval_id))

    def pending_approvals(self) -> List[sqlite3.Row]:
        return self.all("SELECT * FROM approvals WHERE status='pending' ORDER BY id")

    # --- журнал и история ----------------------------------------------------
    def event(self, profile_id: str, kind: str, chat_id: Optional[int] = None,
              amount: Optional[Decimal] = None, **data: Any) -> None:
        self.db.execute("INSERT INTO events(ts, profile_id, chat_id, kind, amount, data) VALUES(?,?,?,?,?,?)",
                        (iso(now()), profile_id, chat_id, kind, f"{amount:.2f}" if amount is not None else None,
                         json.dumps(data, ensure_ascii=False) if data else None))

    def remember(self, chat_id: int, role: str, content: str) -> None:
        self.db.execute("INSERT INTO history(chat_id, role, content, ts) VALUES(?,?,?,?)",
                        (chat_id, role, content[:4000], iso(now())))

    def recall(self, chat_id: int, limit: int = 12) -> List[Dict[str, str]]:
        rows = self.all("SELECT role, content FROM history WHERE chat_id=? ORDER BY id DESC LIMIT ?", chat_id, limit)
        return [{"role": r["role"], "content": r["content"]} for r in reversed(rows)]

    def forget(self, chat_id: int) -> None:
        self.db.execute("DELETE FROM history WHERE chat_id=?", (chat_id,))

    def usage(self, purpose: str, tokens_in: int, tokens_out: int, started: float) -> None:
        self.db.execute("INSERT INTO llm_usage(ts, purpose, tokens_in, tokens_out, ms) VALUES(?,?,?,?,?)",
                        (iso(now()), purpose, tokens_in, tokens_out, int((time.monotonic() - started) * 1000)))


def add_days(dt: datetime, days: int) -> datetime:
    return dt + timedelta(days=days)
