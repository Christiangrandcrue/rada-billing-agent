"""Цифры для владельца и жюри: сколько денег спасено, за сколько, сколько стоит работа модели."""
from __future__ import annotations

from datetime import timedelta
from decimal import Decimal
from typing import Any, Dict, Optional

from .store import Store, iso, now


def metrics(store: Store, profile_id: Optional[str], days: int = 30) -> Dict[str, Any]:
    since = iso(now() - timedelta(days=days))
    # профили qa-* — для тестировщиков: в общие цифры не входят
    cond, args = ("ts>=? AND profile_id NOT LIKE 'qa-%'", [since]) if profile_id is None else \
        ("ts>=? AND profile_id=?", [since, profile_id])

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
        "retained": max(0, count("retained") - count("retention_lost")), "retained_rub": float(total("retained")),
        "retention_offered": count("retention_offered"),
        "invoices": count("invoice_issued"), "self_checks": count("self_check"),
        "llm_calls": int(llm["n"]), "llm_tokens_in": int(llm["ti"]), "llm_tokens_out": int(llm["to_"]),
        "llm_avg_ms": int(llm["ms"]),
    }


def last_audit(store: Store, profile_id: Optional[str]) -> Optional[Dict[str, Any]]:
    import json
    row = store.one("SELECT * FROM events WHERE kind='audit'" + (" AND profile_id=?" if profile_id else "") +
                    " ORDER BY id DESC LIMIT 1", *([profile_id] if profile_id else []))
    if not row:
        return None
    d = json.loads(row["data"] or "{}")
    return {"ts": row["ts"], "canceled_rub": float(row["amount"] or 0), **d}


def _card_expires_before(card_exp: Optional[str], when) -> bool:
    if not card_exp or not when:
        return False
    from datetime import datetime
    year, month = (int(x) for x in card_exp.split("-"))
    first_after = datetime(year + month // 12, month % 12 + 1, 1, tzinfo=when.tzinfo)
    return first_after <= when


def risk_forecast(store: Store, profiles, profile_id: Optional[str] = None, days: int = 7) -> Dict[str, Any]:
    """Выручка под риском: продления ближайших N дней и почему они могут сорваться."""
    from .store import parse
    items, total, warned = [], Decimal("0"), 0
    for s in store.upcoming_renewals(now() + timedelta(days=days), profile_id):
        prof = profiles.profiles.get(s["profile_id"])
        if prof is None or (profile_id is None and prof.id.startswith("qa-")):
            continue
        plan = prof.plans.get(s["pending_plan"] or s["plan_code"]) or prof.plans.get(s["plan_code"])
        if plan is None:
            continue
        renew = parse(s["period_end"])
        risks = []
        if s["status"] == "past_due":
            risks.append("уже был отказ — идёт спасение")
        if s["billing_mode"] != "invoice" and _card_expires_before(s["card_exp"], renew):
            risks.append("карта истечёт до продления")
        fails = store.failures_count(s["chat_id"], s["profile_id"])
        if fails and s["status"] != "past_due":
            risks.append(f"отказы за 90 дней: {fails}")
        if s["billing_mode"] == "invoice" and not store.open_invoice_for(s["id"]):
            risks.append("счёт ещё не выставлен")
        if not risks:
            continue
        if s["warned_at"] or s["agreed_at"]:
            warned += 1
        total += plan.price
        items.append({"plan": plan.title, "amount": float(plan.price), "renew": (renew or now()).date().isoformat(),
                      "risks": risks, "handled": bool(s["warned_at"] or s["agreed_at"] or s["status"] == "past_due"),
                      "profile": prof.name})
    return {"days": days, "count": len(items), "rub": float(total), "handled": warned, "items": items[:30]}
