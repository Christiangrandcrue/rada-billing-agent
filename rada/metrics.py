"""Цифры для владельца и жюри: сколько денег спасено, за сколько, сколько стоит работа модели."""
from __future__ import annotations

from datetime import timedelta
from decimal import Decimal
from typing import Any, Dict, Optional

from .store import Store, iso, now


def metrics(store: Store, profile_id: Optional[str], days: int = 30) -> Dict[str, Any]:
    since = iso(now() - timedelta(days=days))
    cond, args = ("ts>=?", [since]) if profile_id is None else ("ts>=? AND profile_id=?", [since, profile_id])

    def total(kind: str) -> Decimal:
        r = store.one(f"SELECT COALESCE(SUM(CAST(amount AS REAL)),0) v FROM events WHERE {cond} AND kind=?", *args, kind)
        return Decimal(str(round(r["v"], 2)))

    def count(kind: str) -> int:
        return int(store.one(f"SELECT COUNT(*) n FROM events WHERE {cond} AND kind=?", *args, kind)["n"])

    # эпизод отказа = первая неудача подписки после активного периода (флаг first в событии tactic)
    ep = store.one(f"SELECT COUNT(*) n, COALESCE(SUM(CAST(amount AS REAL)),0) v FROM events WHERE {cond} "
                   f"AND kind='tactic' AND json_extract(data,'$.first')=1", *args)
    failed_subs, at_risk = ep["n"], ep["v"]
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
        "rescue_rate": min(100, round(float(rescued) / at_risk * 100)) if at_risk else None,
        "avg_rescue_minutes": round(mins) if mins else None,
        "card_warnings": count("card_warning"), "agreements": count("agreement"),
        "refunds": count("refunded"), "refunds_rub": float(total("refunded")),
        "refund_requests": count("refund_requested"),
        "receipts_ok": receipts_ok, "receipts_failed": receipts_bad,
        "llm_calls": int(llm["n"]), "llm_tokens_in": int(llm["ti"]), "llm_tokens_out": int(llm["to_"]),
        "llm_avg_ms": int(llm["ms"]),
    }
