"""Клиентские профили: всё, что отличает один сервис от другого, живёт здесь, а не в коде.

Новый клиент = новый YAML-файл в папке profiles/: тарифы, тон, правила процесса
обычным языком, политика повторов и возвратов, данные для чека.
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import yaml

KOPECK = Decimal("0.01")


def money(value: Any) -> Decimal:
    return Decimal(str(value)).quantize(KOPECK, rounding=ROUND_HALF_UP)


def fmt_rub(value: Decimal) -> str:
    whole, _, frac = f"{value:.2f}".partition(".")
    whole = f"{int(whole):,}".replace(",", " ")
    return f"{whole} ₽" if frac == "00" else f"{whole},{frac} ₽"


def plural(n: int, one: str, few: str, many: str) -> str:
    """Склонение: 1 отказ, 2 отказа, 5 отказов."""
    n = abs(int(n))
    if n % 10 == 1 and n % 100 != 11:
        return one
    if 2 <= n % 10 <= 4 and not 12 <= n % 100 <= 14:
        return few
    return many


@dataclass(frozen=True)
class Plan:
    code: str
    title: str
    price: Decimal
    period_days: int
    summary: str = ""

    def receipt_item(self, receipt_cfg: "ReceiptConfig", amount: Optional[Decimal] = None) -> Dict[str, Any]:
        value = amount if amount is not None else self.price
        return {
            "description": f"Подписка «{self.title}», {self.period_days} дн."[:128],
            "quantity": 1,
            "amount": {"value": f"{value:.2f}", "currency": receipt_cfg.currency},
            "vat_code": receipt_cfg.vat_code,
            "measure": "piece",
            "payment_subject": receipt_cfg.payment_subject,
            "payment_mode": receipt_cfg.payment_mode,
        }


@dataclass(frozen=True)
class ReceiptConfig:
    tax_system_code: int = 1
    vat_code: int = 1
    payment_subject: str = "service"
    payment_mode: str = "full_payment"
    currency: str = "RUB"


@dataclass(frozen=True)
class ShopConfig:
    """Свой магазин ЮKassa у клиента. Нет секции shop — работает магазин из настроек установки."""

    mcp_token_file: str
    shop_id: str = ""
    api_secret_file: str = ""
    mcp_url: str = ""


@dataclass(frozen=True)
class RetryPolicy:
    """Как поступать при отказе автосписания — по коду причины от ЮKassa."""

    max_attempts: int = 3
    max_delay_days: int = 7
    # причина -> (тактика, задержки повторов в часах)
    tactics: Dict[str, Tuple[str, Tuple[int, ...]]] = field(default_factory=dict)

    def for_reason(self, reason: Optional[str]) -> Tuple[str, Tuple[int, ...]]:
        if reason and reason in self.tactics:
            return self.tactics[reason]
        return self.tactics.get("default", ("new_link", ()))


@dataclass(frozen=True)
class Profile:
    id: str
    name: str
    about: str
    voice: str
    rules: str
    plans: Dict[str, Plan]
    receipt: ReceiptConfig
    retry: RetryPolicy
    refund_mode: str = "prorate"  # prorate | full | none
    allow_pause: bool = False
    pause_max_days: int = 0
    owner_chat_ids: Tuple[int, ...] = ()
    greeting: str = ""
    faq: str = ""  # дополнительные частые вопросы сервиса (что входит в тарифы, особые условия)
    shop: Optional[ShopConfig] = None

    def plan(self, code: str) -> Plan:
        if code not in self.plans:
            raise KeyError(f"нет тарифа «{code}» в профиле {self.id}; доступны: {', '.join(self.plans)}")
        return self.plans[code]

    def build_receipt(self, email: str, plan: Plan, amount: Optional[Decimal] = None) -> Dict[str, Any]:
        """Чек 54-ФЗ: сумма позиций всегда равна сумме операции."""
        return {
            "customer": {"email": email},
            "internet": True,
            "tax_system_code": self.receipt.tax_system_code,
            "items": [plan.receipt_item(self.receipt, amount)],
        }

    def plans_text(self) -> str:
        lines = [f"• {p.title} — {fmt_rub(p.price)} за {p.period_days} дн." + (f" — {p.summary}" if p.summary else "")
                 for p in self.plans.values()]
        return "\n".join(lines)


# Тактики по умолчанию: их можно переопределить в профиле.
DEFAULT_TACTICS: Dict[str, Tuple[str, Tuple[int, ...]]] = {
    # денег не хватило — подождать и повторить, потом прислать ссылку
    "insufficient_funds": ("retry", (24, 72)),
    "payment_method_limit_exceeded": ("retry", (24,)),
    # технический сбой у банка — повторить быстро
    "issuer_unavailable": ("retry", (1, 6)),
    "internal_timeout": ("retry", (1, 6)),
    # с картой что-то не так — повтор бесполезен, нужна другая карта
    "card_expired": ("new_link", ()),
    "invalid_card_number": ("new_link", ()),
    "invalid_csc": ("new_link", ()),
    "payment_method_restricted": ("new_link", ()),
    "country_forbidden": ("new_link", ()),
    "3d_secure_failed": ("new_link", ()),
    # банк заподозрил мошенничество — клиенту позвонить в банк, потом новая ссылка
    "fraud_suspected": ("call_bank", ()),
    "call_issuer": ("call_bank", ()),
    "general_decline": ("call_bank", ()),
    # клиент сам отозвал разрешение на автосписание — не списываем, спрашиваем
    "permission_revoked": ("ask_consent", ()),
    "default": ("new_link", ()),
}

REASON_HUMAN = {
    "insufficient_funds": "на карте не хватило денег",
    "payment_method_limit_exceeded": "превышен лимит по карте",
    "issuer_unavailable": "банк карты временно не ответил",
    "internal_timeout": "банк не ответил вовремя",
    "card_expired": "у карты истёк срок действия",
    "invalid_card_number": "карта больше не действует",
    "invalid_csc": "банк не принял данные карты",
    "payment_method_restricted": "банк ограничил операции по карте",
    "country_forbidden": "банк не разрешает такие платежи",
    "3d_secure_failed": "платёж не подтвердили кодом из банка",
    "fraud_suspected": "банк заподозрил подозрительную операцию и остановил её",
    "call_issuer": "банк просит связаться с ним",
    "general_decline": "банк отклонил платёж без объяснения причины",
    "permission_revoked": "автосписание отключено в банке или кошельке",
    "expired_on_confirmation": "платёж не подтвердили вовремя",
    "canceled_by_merchant": "платёж отменён магазином",
}


def _tactics(raw: Optional[Dict[str, Any]]) -> Dict[str, Tuple[str, Tuple[int, ...]]]:
    out = dict(DEFAULT_TACTICS)
    for reason, spec in (raw or {}).items():
        out[reason] = (str(spec.get("tactic", "new_link")), tuple(int(h) for h in spec.get("retry_hours", [])))
    return out


def load_profile(path: Path) -> Profile:
    return profile_from_dict(yaml.safe_load(path.read_text(encoding="utf-8")), path.name)


def profile_from_dict(raw: Dict[str, Any], source: str = "profile") -> Profile:
    rc = raw.get("receipt", {})
    plans: Dict[str, Plan] = {}
    for p in raw["plans"]:
        plan = Plan(
            code=str(p["code"]),
            title=str(p["title"]),
            price=money(p["price"]),
            period_days=int(p.get("period_days", 30)),
            summary=str(p.get("summary", "")),
        )
        if plan.price <= 0:
            raise ValueError(f"{source}: цена тарифа {plan.code} должна быть больше нуля")
        plans[plan.code] = plan
    retry = raw.get("retry", {})
    refund = raw.get("refund", {})
    pause = raw.get("pause", {})
    shop_raw = raw.get("shop") or None
    shop = ShopConfig(mcp_token_file=os.path.expandvars(str(shop_raw["mcp_token_file"])),
                      shop_id=str(shop_raw.get("shop_id", "")),
                      api_secret_file=os.path.expandvars(str(shop_raw.get("api_secret_file", ""))),
                      mcp_url=str(shop_raw.get("mcp_url", ""))) if shop_raw else None
    return Profile(
        id=str(raw["id"]),
        name=str(raw["name"]),
        about=str(raw.get("about", "")),
        voice=str(raw.get("voice", "")),
        rules=str(raw.get("rules", "")),
        plans=plans,
        receipt=ReceiptConfig(
            tax_system_code=int(rc.get("tax_system_code", 1)),
            vat_code=int(rc.get("vat_code", 1)),
            payment_subject=str(rc.get("payment_subject", "service")),
            payment_mode=str(rc.get("payment_mode", "full_payment")),
            currency=str(rc.get("currency", "RUB")),
        ),
        retry=RetryPolicy(
            max_attempts=int(retry.get("max_attempts", 3)),
            max_delay_days=int(retry.get("max_delay_days", 7)),
            tactics=_tactics(retry.get("tactics")),
        ),
        refund_mode=str(refund.get("mode", "prorate")),
        allow_pause=bool(pause.get("allowed", False)),
        pause_max_days=int(pause.get("max_days", 0)),
        owner_chat_ids=tuple(int(x) for x in raw.get("owner_chat_ids", []) or []),
        greeting=str(raw.get("greeting", "")),
        faq=str(raw.get("faq", "") or "").strip(),
        shop=shop,
    )


class ProfileRegistry:
    """Все профили из папок. Подключить клиента = положить файл (или собрать его в боте через /connect)."""

    def __init__(self, directory: str, generated_dir: Optional[str] = None):
        self.directory = Path(directory)
        self.generated = Path(generated_dir) if generated_dir else None
        if self.generated:
            self.generated.mkdir(parents=True, exist_ok=True)
        self.profiles: Dict[str, Profile] = {}
        self.reload()

    def reload(self) -> List[str]:
        found: Dict[str, Profile] = {}
        dirs = [self.directory] + ([self.generated] if self.generated else [])
        for d in dirs:
            for path in sorted(d.glob("*.yaml")):
                prof = load_profile(path)
                found[prof.id] = prof
        if not found:
            raise RuntimeError(f"в {self.directory} нет ни одного профиля")
        self.profiles = found
        return list(found)

    def get(self, profile_id: str) -> Profile:
        return self.profiles[profile_id]
