"""Аудит потерь: при подключении агент проходит по истории платежей магазина через MCP
и показывает на реальных данных, сколько денег сорвалось и что из этого отработал бы агент."""
from __future__ import annotations

import asyncio
from datetime import timedelta
from decimal import Decimal
from typing import Any, Dict, List

from .profiles import REASON_HUMAN, fmt_rub, plural
from .store import iso, now
from .yookassa import Gateway

# что агент делает с отказом сам: повтор/договорённость, новая карта, или это не его случай
RETRYABLE = {"insufficient_funds", "payment_method_limit_exceeded", "issuer_unavailable", "internal_timeout",
             "general_decline", "call_issuer", "fraud_suspected"}
NEW_CARD = {"card_expired", "invalid_card_number", "invalid_csc", "payment_method_restricted", "country_forbidden",
            "3d_secure_failed", "permission_revoked"}
ABANDONED = {"expired_on_confirmation"}


async def run_audit(gw: Gateway, days: int = 30, max_reasons: int = 80) -> Dict[str, Any]:
    items = await gw.list_all_payments(created_at_gte=iso(now() - timedelta(days=days)), max_items=500)
    ok = [p for p in items if p.get("status") == "succeeded"]
    bad = [p for p in items if p.get("status") == "canceled"]
    # причины отказов — параллельно, но бережно к API
    sem = asyncio.Semaphore(5)

    async def reason(p: Dict[str, Any]) -> str:
        async with sem:
            try:
                info = await gw.cancellation(p["id"])
            except Exception:
                info = None
        return (info or {}).get("reason") or "unknown"

    reasons = await asyncio.gather(*(reason(p) for p in bad[:max_reasons]))
    groups: Dict[str, Dict[str, Any]] = {"retry": {"n": 0, "rub": Decimal("0")}, "new_card": {"n": 0, "rub": Decimal("0")},
                                         "abandoned": {"n": 0, "rub": Decimal("0")}, "other": {"n": 0, "rub": Decimal("0")}}
    by_reason: Dict[str, Dict[str, Any]] = {}
    for p, r in zip(bad, reasons):
        amount = Decimal(p["amount"]["value"])
        g = "retry" if r in RETRYABLE else "new_card" if r in NEW_CARD else "abandoned" if r in ABANDONED else "other"
        groups[g]["n"] += 1
        groups[g]["rub"] += amount
        br = by_reason.setdefault(r, {"n": 0, "rub": Decimal("0")})
        br["n"] += 1
        br["rub"] += amount
    return {
        "days": days,
        "succeeded": {"n": len(ok), "rub": sum((Decimal(p["amount"]["value"]) for p in ok), Decimal("0"))},
        "canceled": {"n": len(bad), "rub": sum((Decimal(p["amount"]["value"]) for p in bad), Decimal("0"))},
        "analyzed": len(reasons),
        "groups": groups,
        "top_reasons": sorted(({"reason": k, "human": REASON_HUMAN.get(k, k), **v} for k, v in by_reason.items()),
                              key=lambda x: x["rub"], reverse=True)[:5],
    }


def audit_text(a: Dict[str, Any], shop_name: str) -> str:
    g = a["groups"]
    agent_n = g["retry"]["n"] + g["new_card"]["n"]
    agent_rub = g["retry"]["rub"] + g["new_card"]["rub"]
    lines = [f"Аудит потерь · {shop_name} · за {a['days']} дн. (данные ЮKassa через MCP)",
             f"• Успешных оплат: {a['succeeded']['n']} на {fmt_rub(a['succeeded']['rub'])}",
             f"• Не прошло: {a['canceled']['n']} на {fmt_rub(a['canceled']['rub'])}"]
    if a["canceled"]["n"]:
        lines += [f"  — повторяемые отказы (нет денег, лимит, сбой банка): {g['retry']['n']} на {fmt_rub(g['retry']['rub'])}",
                  f"  — нужна другая карта (истекла, ограничена, нет 3-D Secure): {g['new_card']['n']} на "
                  f"{fmt_rub(g['new_card']['rub'])}",
                  f"  — клиент не дошёл до оплаты: {g['abandoned']['n']} на {fmt_rub(g['abandoned']['rub'])}"]
        if a["top_reasons"]:
            top = a["top_reasons"][0]
            lines.append(f"• Главная причина: {top['human']} — {top['n']} {plural(top['n'], 'раз', 'раза', 'раз')} "
                         f"на {fmt_rub(top['rub'])}")
        lines.append(f"Из этого я отрабатываю сама: {agent_n} {plural(agent_n, 'отказ', 'отказа', 'отказов')} на "
                     f"{fmt_rub(agent_rub)} — повтор в удобный клиенту "
                     "день или ссылка на другую карту, без участия менеджера.")
    else:
        lines.append("Отказов не было — я буду следить, чтобы так и оставалось.")
    if a["analyzed"] < a["canceled"]["n"]:
        lines.append(f"(причины разобраны по {a['analyzed']} последним отказам)")
    return "\n".join(lines)


__all__ = ["run_audit", "audit_text"]
