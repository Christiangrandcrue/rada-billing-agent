"""Платёжный шлюз агента.

Все денежные действия (платёж, автоплатёж, возврат) и чтение данных идут через MCP ЮKassa.
Обычный API используется в одном месте и только на чтение: MCP пока не отдаёт причину
отказа платежа (cancellation_details), а без неё агент не может выбрать тактику спасения.
Ключ API — отдельный, токен MCP для API не подходит (и наоборот).
"""
from __future__ import annotations

import asyncio
import logging
from decimal import Decimal
from typing import Any, Dict, List, Optional

import aiohttp

from .mcp_client import McpClient
from typing import Callable

from .profiles import Plan, Profile, ShopConfig

log = logging.getLogger("rada.yookassa")


class CancellationReader:
    """Только чтение через API ЮKassa (GET /v3/payments/{id}): причина отказа и срок карты."""

    API = "https://api.yookassa.ru/v3/payments/"

    def __init__(self, shop_id: str, secret: str, session: aiohttp.ClientSession):
        self._auth = aiohttp.BasicAuth(shop_id, secret) if shop_id and secret else None
        self._http = session

    @property
    def enabled(self) -> bool:
        return self._auth is not None

    async def reason(self, payment_id: str) -> Optional[Dict[str, str]]:
        data = await self._get(payment_id)
        details = (data or {}).get("cancellation_details") or {}
        if not details:
            return None
        return {"reason": str(details.get("reason", "")), "party": str(details.get("party", ""))}

    async def card(self, payment_id: str) -> Optional[Dict[str, str]]:
        """Последние цифры и срок карты — чтобы предупредить клиента ДО того, как продление сорвётся."""
        data = await self._get(payment_id)
        card = ((data or {}).get("payment_method") or {}).get("card") or {}
        if not card.get("expiry_year"):
            return None
        return {"last4": str(card.get("last4", "")),
                "exp": f"{int(card['expiry_year']):04d}-{int(card.get('expiry_month', 12)):02d}"}

    async def _get(self, payment_id: str) -> Optional[Dict[str, Any]]:
        if not self._auth:
            return None
        try:
            async with self._http.get(self.API + payment_id, auth=self._auth,
                                      timeout=aiohttp.ClientTimeout(total=15)) as resp:
                if resp.status != 200:
                    log.warning("API ЮKassa %s для %s", resp.status, payment_id)
                    return None
                return await resp.json()
        except (aiohttp.ClientError, asyncio.TimeoutError) as e:  # детали — бонус, без них агент тоже работает
            log.warning("не удалось прочитать платёж из API: %s", e)
            return None


class Gateway:
    """Обёртка над инструментами MCP с жёсткими правилами: сумму берём только из профиля."""

    def __init__(self, mcp: McpClient, reader: CancellationReader):
        self.mcp = mcp
        self.reader = reader

    @staticmethod
    def _amount(value: Decimal, currency: str = "RUB") -> Dict[str, str]:
        return {"value": f"{value:.2f}", "currency": currency}

    async def create_subscription_payment(self, profile: Profile, plan: Plan, email: str) -> Dict[str, Any]:
        """Первая оплата тарифа: с чеком и обязательным сохранением карты для автопродления."""
        return await self.mcp.call("create_payment", {
            "amount": self._amount(plan.price, profile.receipt.currency),
            "description": f"{profile.name}: «{plan.title}», {plan.period_days} дн."[:128],
            "save_payment_method": "required",
            "receipt": profile.build_receipt(email, plan),
        })

    async def create_link_payment(self, profile: Profile, plan: Plan, email: str) -> Dict[str, Any]:
        """Новая ссылка (другая карта) — тоже сохраняем карту, чтобы автопродление продолжилось."""
        return await self.create_subscription_payment(profile, plan, email)

    async def charge_saved_card(self, profile: Profile, plan: Plan, email: str, payment_method_id: str) -> Dict[str, Any]:
        """Автоплатёж по сохранённой карте. Клиент дал согласие при первой оплате."""
        return await self.mcp.call("create_payment", {
            "amount": self._amount(plan.price, profile.receipt.currency),
            "description": f"{profile.name}: продление «{plan.title}»"[:128],
            "payment_method_id": payment_method_id,
            "receipt": profile.build_receipt(email, plan),
        })

    async def get_payment(self, payment_id: str) -> Dict[str, Any]:
        return await self.mcp.call("get_payment", {"id": payment_id})

    async def list_payments(self, **filters: Any) -> List[Dict[str, Any]]:
        args = {k: v for k, v in filters.items() if v not in (None, "")}
        args.setdefault("limit", 50)
        data = await self.mcp.call("get_payments", args)
        return list((data or {}).get("items", [])) if isinstance(data, dict) else []

    async def list_all_payments(self, max_items: int = 500, **filters: Any) -> List[Dict[str, Any]]:
        """Все платежи за период, с переходом по страницам (next_cursor)."""
        args = {k: v for k, v in filters.items() if v not in (None, "")}
        args["limit"] = 100
        out: List[Dict[str, Any]] = []
        seen_ids, seen_cursors = set(), set()
        for _ in range(max_items // 100 + 1):
            data = await self.mcp.call("get_payments", args)
            if not isinstance(data, dict):
                break
            page = [p for p in data.get("items", []) if p.get("id") not in seen_ids]
            if not page:
                break
            seen_ids.update(p.get("id") for p in page)
            out.extend(page)
            cursor = data.get("next_cursor")
            if not cursor or cursor in seen_cursors or len(out) >= max_items:
                break
            seen_cursors.add(cursor)
            args["cursor"] = cursor
        return out[:max_items]

    async def refunded_total(self, payment_id: str) -> Decimal:
        data = await self.mcp.call("get_refunds", {"payment_id": payment_id, "limit": 100})
        items = (data or {}).get("items", []) if isinstance(data, dict) else []
        return sum((Decimal(r["amount"]["value"]) for r in items if r.get("status") != "canceled"), Decimal("0"))

    async def refund(self, profile: Profile, plan: Plan, email: str, payment_id: str,
                     amount: Decimal, reason: str) -> Dict[str, Any]:
        """Возврат с чеком возврата. Вызывается только после подтверждения владельца."""
        return await self.mcp.call("create_refund", {
            "payment_id": payment_id,
            "amount": self._amount(amount, profile.receipt.currency),
            "description": reason[:250],
            "receipt": profile.build_receipt(email, plan, amount),
        })

    async def create_invoice(self, profile: Profile, plan: Plan, receipt: Dict[str, Any], expires) -> Dict[str, Any]:
        """Счёт со ссылкой (юрлица, ИП): корзина и чек на организацию."""
        return await self.mcp.call("create_invoice", {
            "amount": self._amount(plan.price, profile.receipt.currency),
            "cart": [{"description": f"Подписка «{plan.title}», {plan.period_days} дн."[:128],
                      "price": self._amount(plan.price, profile.receipt.currency), "quantity": 1}],
            "description": f"{profile.name}: счёт за «{plan.title}»"[:128],
            "expires_at": expires.strftime("%Y-%m-%dT%H:%M:%S.000Z"),
            "receipt": receipt,
        })

    async def get_invoice(self, invoice_id: str) -> Dict[str, Any]:
        return await self.mcp.call("get_invoice", {"id": invoice_id})

    async def get_refund(self, refund_id: str) -> Dict[str, Any]:
        return await self.mcp.call("get_refund", {"id": refund_id})

    async def receipts(self, payment_id: Optional[str] = None, refund_id: Optional[str] = None) -> List[Dict[str, Any]]:
        args: Dict[str, Any] = {"limit": 10}
        if payment_id:
            args["payment_id"] = payment_id
        if refund_id:
            args["refund_id"] = refund_id
        data = await self.mcp.call("get_receipts", args)
        return list((data or {}).get("items", [])) if isinstance(data, dict) else []

    async def cancellation(self, payment_id: str) -> Optional[Dict[str, str]]:
        return await self.reader.reason(payment_id)

    async def card(self, payment_id: str) -> Optional[Dict[str, str]]:
        return await self.reader.card(payment_id)


class Gateways:
    """Одна установка — много магазинов: у каждого клиента может быть свой MCP-токен и свой магазин."""

    def __init__(self, default: Gateway, factory: Callable[[ShopConfig], Gateway]):
        self.default = default
        self._factory = factory
        self._cache: Dict[str, Gateway] = {}

    def get(self, profile: Profile) -> Gateway:
        if profile.shop is None:
            return self.default
        if profile.id not in self._cache:
            self._cache[profile.id] = self._factory(profile.shop)
        return self._cache[profile.id]
