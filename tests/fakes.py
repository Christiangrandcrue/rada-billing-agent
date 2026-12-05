"""Подделки шлюза ЮKassa и модели: тесты гоняют настоящую бизнес-логику без сети."""
from decimal import Decimal
from itertools import count
from typing import Any, Dict, List, Optional


class FakeGateway:
    def __init__(self):
        self.ids = count(1)
        self.payments: Dict[str, Dict[str, Any]] = {}
        self.next_autopay: List[Dict[str, Any]] = []  # [{"status": "canceled", "reason": "..."}]
        self.reasons: Dict[str, str] = {}
        self.cards: Dict[str, Dict[str, str]] = {}
        self.refunds: List[Dict[str, Any]] = []
        self.calls: List[str] = []

    def _new(self, amount: Decimal, status: str, **extra) -> Dict[str, Any]:
        pid = f"pay-{next(self.ids):04d}"
        p = {"id": pid, "status": status, "amount": {"value": f"{amount:.2f}", "currency": "RUB"},
             "confirmation_url": f"https://pay.test/{pid}", **extra}
        self.payments[pid] = p
        return dict(p)

    async def create_subscription_payment(self, profile, plan, email):
        self.calls.append("create_payment:save")
        assert profile.build_receipt(email, plan)["items"][0]["amount"]["value"] == f"{plan.price:.2f}"
        return self._new(plan.price, "pending")

    async def create_link_payment(self, profile, plan, email):
        return await self.create_subscription_payment(profile, plan, email)

    async def charge_saved_card(self, profile, plan, email, payment_method_id):
        self.calls.append("create_payment:autopay")
        outcome = self.next_autopay.pop(0) if self.next_autopay else {"status": "succeeded"}
        p = self._new(plan.price, outcome["status"], payment_method_id=payment_method_id)
        if outcome.get("reason"):
            self.reasons[p["id"]] = outcome["reason"]
        return p

    def pay(self, pid: str, method: str = "pm-1", card_exp: Optional[str] = None):
        self.payments[pid].update(status="succeeded", payment_method_id=method)
        if card_exp:
            self.cards[pid] = {"last4": "4444", "exp": card_exp}

    async def get_payment(self, pid):
        return dict(self.payments[pid])

    async def cancellation(self, pid):
        r = self.reasons.get(pid)
        return {"reason": r, "party": "payment_network"} if r else None

    async def card(self, pid):
        return self.cards.get(pid)

    async def receipts(self, payment_id=None, refund_id=None):
        return [{"status": "succeeded", "fiscal_document_number": "1"}]

    async def refunded_total(self, pid):
        return sum((r["amount"] for r in self.refunds if r["payment_id"] == pid), Decimal("0"))

    async def refund(self, profile, plan, email, payment_id, amount, reason):
        self.calls.append("create_refund")
        r = {"id": f"ref-{len(self.refunds) + 1}", "payment_id": payment_id, "amount": amount, "status": "succeeded"}
        self.refunds.append(r)
        return {"id": r["id"], "status": "succeeded"}

    async def list_payments(self, **kw):
        return [dict(p) for p in self.payments.values()]


class FakeGateways:
    def __init__(self, gw):
        self.gw = gw

    def get(self, profile):
        return self.gw


class FakeLlm:
    def __init__(self):
        self.prompts: List[str] = []

    async def write(self, system, prompt, purpose):
        self.prompts.append(prompt)
        return "Списание не прошло — подскажу, что сделать."


class Outbox:
    def __init__(self):
        self.sent: List[tuple] = []

    async def __call__(self, chat_id, text, buttons=None):
        self.sent.append((chat_id, text, buttons))


class LostResponseGateway(FakeGateway):
    """ЮKassa провела автоплатёж, но ответ потерялся (таймаут)."""

    async def charge_saved_card(self, profile, plan, email, payment_method_id):
        await super().charge_saved_card(profile, plan, email, payment_method_id)
        from rada.mcp_client import McpError
        raise McpError("timeout")


class InvoiceGateway(FakeGateway):
    def __init__(self):
        super().__init__()
        self.invoices = {}

    async def create_invoice(self, profile, plan, receipt, expires):
        self.calls.append("create_invoice")
        assert receipt["customer"].get("inn")
        iid = f"in-{len(self.invoices) + 1}"
        self.invoices[iid] = {"id": iid, "status": "pending", "url": f"https://pay.test/{iid}"}
        return dict(self.invoices[iid])

    async def get_invoice(self, iid):
        return dict(self.invoices[iid])

    async def list_all_payments(self, max_items=500, **kw):
        return [
            {"id": "a", "status": "succeeded", "amount": {"value": "1000.00"}},
            {"id": "b", "status": "canceled", "amount": {"value": "500.00"}},
            {"id": "c", "status": "canceled", "amount": {"value": "300.00"}},
            {"id": "d", "status": "canceled", "amount": {"value": "200.00"}},
        ]

    async def cancellation(self, pid):
        return {"b": {"reason": "insufficient_funds"}, "c": {"reason": "card_expired"},
                "d": {"reason": "expired_on_confirmation"}}.get(pid)
