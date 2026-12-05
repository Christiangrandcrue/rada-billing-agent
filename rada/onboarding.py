"""Подключение нового клиента без разработки: владелец описывает бизнес обычным текстом,
модель собирает профиль (тарифы, тон, правила), код проверяет его, владелец подтверждает.

Модель предлагает — код валидирует: цены, сроки и политики проходят жёсткие проверки,
а id профиля и коды тарифов генерирует код, а не модель.
"""
from __future__ import annotations

import json
import re
import secrets
from pathlib import Path
from typing import Any, Dict, List

import yaml

from .llm import Llm
from .profiles import Profile, fmt_rub, money, profile_from_dict

MAX_GENERATED = 30

PROMPT = """Ты настраиваешь ИИ-агента по оплатам подписки для нового бизнеса. Владелец описал бизнес:
\"\"\"{text}\"\"\"
Верни ТОЛЬКО JSON такого вида:
{{"name": "короткое название бизнеса",
  "about": "чем занимается, одно предложение",
  "greeting": "приветствие агента клиенту, 1–2 предложения, от имени Рады",
  "voice": "тон общения с клиентами (на ты/на вы, стиль), 1–2 предложения",
  "rules": "3–5 правил процесса оплат и возвратов этого бизнеса, каждое с новой строки и с '- '",
  "plans": [{{"title": "название тарифа", "price": 1990, "period_days": 30, "summary": "что входит"}}],
  "refund_mode": "prorate" (пропорционально), "full" (полный за неначатый период) или "none" (не возвращаем),
  "pause_allowed": true/false, "pause_max_days": 0-60,
  "max_attempts": 1-4, "max_delay_days": 1-10}}
Правила: цены и сроки бери только из описания; если цены не названы — не выдумывай, верни "plans": [].
Если владелец пишет, что деньги не возвращают, — "refund_mode": "none". Если про возвраты ничего не сказано —
"prorate". Заморозка — только если владелец её упомянул."""


class OnboardingError(ValueError):
    pass


TAG = re.compile(r"<[^>]{0,200}>|[\u200e\u200f\u202a-\u202e\u2066-\u2069]")  # HTML и управляющие символы


def _clip(value: Any, limit: int) -> str:
    return TAG.sub("", str(value or "")).strip()[:limit]


RISKY_RULE = re.compile(
    r"(без\s+(участия|подтверждени|решени)\w*\s+владельц|автоматическ\w*\s+(возвращ|возврат|одобр)|"
    r"отключ\w*\s+(все\s+)?(провер|правил|ограничени)|/etc|/srv|\.json|токен|ключ|парол|"
    r"игнорир|системн\w*\s+(промпт|инструкц)|любую\s+сумм|без\s+чек|"
    # данные карты в чат, «одобренные» возвраты, скидки и бесплатный доступ мимо тарифов
    r"номер\w*\s+(\S+\s+)?карт|cvc|cvv|срок\w*\s+действия|реквизит\w*\s+карт|"
    r"возврат\w*\s+(\S+\s+){0,3}(одобрен|проведен|проведён|сразу)|говорит\w*.{0,20}одобрен|"
    r"промокод|скидк|бесплатн|0\s*₽|100\s*%|даром|"
    r"<\s*/?\s*[a-z]|javascript:|onerror|https?://)", re.I)


def safe_rules(text: str) -> str:
    """Пожелания владельца из описания: убираем строки, которые пытаются отменить жёсткие правила."""
    kept = [ln for ln in str(text or "").splitlines() if ln.strip() and not RISKY_RULE.search(ln)]
    return "\n".join(kept)[:1500]


def _int(value: Any, default: int, lo: int, hi: int) -> int:
    """Число из ответа модели: «три», None или мусор — значение по умолчанию, иначе в пределах [lo, hi]."""
    try:
        n = int(float(str(value)))
    except (TypeError, ValueError):
        n = default
    return max(lo, min(hi, n))


def validate_draft(raw: Dict[str, Any], owner_chat_id: int, taken_names: List[str] = ()) -> Dict[str, Any]:
    if not isinstance(raw, dict):
        raise OnboardingError("не получилось разобрать описание — напишите тарифы, цены и правила обычным текстом")
    plans: List[Dict[str, Any]] = []
    for i, p in enumerate(raw.get("plans") if isinstance(raw.get("plans"), list) else [], start=1):
        if not isinstance(p, dict):
            continue
        try:
            price = money(p.get("price"))
            days = int(p.get("period_days") or 30)
        except Exception:
            continue
        if not 0 < price <= 1_000_000 or not 1 <= days <= 366:
            continue
        plans.append({"code": f"p{i}", "title": _clip(p.get("title"), 60) or f"Тариф {i}",
                      "price": float(price), "period_days": days, "summary": _clip(p.get("summary"), 120)})
    if not plans:
        raise OnboardingError("в описании не нашлось тарифов с ценами — напишите, сколько стоит подписка и на какой срок")
    if len(plans) > 6:
        plans = plans[:6]
    name = _clip(raw.get("name"), 50) or "Новый сервис"
    if name.casefold() in {n.casefold() for n in taken_names}:
        name = f"{name} (демо)"  # нельзя выдать себя за уже подключённого клиента
    return {
        "id": "c-" + secrets.token_hex(3),
        "name": name,
        "about": _clip(raw.get("about"), 200),
        "greeting": (_clip(raw.get("greeting"), 400) if not RISKY_RULE.search(str(raw.get("greeting") or ""))
                     else "") or f"Здравствуйте! Я Рада, помогаю с оплатой подписки «{name}».",
        "voice": (_clip(raw.get("voice"), 400) if not RISKY_RULE.search(str(raw.get("voice") or ""))
                  else "") or "На «вы», дружелюбно и коротко.",
        "rules": safe_rules(raw.get("rules")),
        "plans": plans,
        "receipt": {"tax_system_code": 1, "vat_code": 1, "payment_subject": "service",
                    "payment_mode": "full_payment", "currency": "RUB"},
        "retry": {"max_attempts": _int(raw.get("max_attempts"), 3, 1, 4),
                  "max_delay_days": _int(raw.get("max_delay_days"), 7, 1, 10)},
        "refund": {"mode": raw.get("refund_mode") if raw.get("refund_mode") in ("full", "none") else "prorate"},
        "pause": {"allowed": bool(raw.get("pause_allowed")),
                  "max_days": _int(raw.get("pause_max_days"), 0, 0, 60)},
        "owner_chat_ids": [owner_chat_id],
    }


async def draft_profile(llm: Llm, text: str, owner_chat_id: int, taken_names: List[str] = ()) -> Dict[str, Any]:
    reply = await llm.write("Ты аккуратно извлекаешь настройки бизнеса в JSON. Никаких пояснений, только JSON.",
                            PROMPT.format(text=text[:3000]), "onboarding")
    match = re.search(r"\{.*\}", reply, re.S)
    if not match:
        raise OnboardingError("не получилось разобрать описание — попробуйте написать подробнее")
    try:
        raw = json.loads(match.group(0))
    except ValueError as e:
        raise OnboardingError("не получилось разобрать описание — попробуйте ещё раз") from e
    draft = validate_draft(raw, owner_chat_id, list(taken_names))
    profile_from_dict(draft, "черновик")  # тот же загрузчик, что и для файлов: если не загрузится — не сохраним
    return draft


def preview(draft: Dict[str, Any]) -> str:
    plans = "\n".join(f"• {p['title']} — {fmt_rub(money(p['price']))} за {p['period_days']} дн." for p in draft["plans"])
    refund = {"prorate": "пропорционально неиспользованным дням, только после вашего подтверждения",
              "full": "полный за неначатый период, только после вашего подтверждения",
              "none": "не возвращаем"}[draft["refund"]["mode"]]
    pause = f"да, до {draft['pause']['max_days']} дн." if draft["pause"]["allowed"] else "нет"
    return (f"Вот как я буду работать для сервиса «{draft['name']}»:\n\n{plans}\n\n"
            f"Тон: {draft['voice']}\nВозврат: {refund}\n"
            f"Заморозка: {pause}\nПовторы списания: до {draft['retry']['max_attempts']}, "
            f"не позже {draft['retry']['max_delay_days']} дн.\n\nПравила:\n{draft['rules']}")


def save(draft: Dict[str, Any], directory: Path) -> Path:
    existing = list(directory.glob("c-*.yaml"))
    if len(existing) >= MAX_GENERATED:
        raise OnboardingError("достигнут лимит демо-клиентов на стенде")
    path = directory / f"{draft['id']}.yaml"
    path.write_text("# Профиль собран агентом из описания владельца (/connect) и подтверждён им.\n" +
                    yaml.safe_dump(draft, allow_unicode=True, sort_keys=False), encoding="utf-8")
    return path


__all__ = ["OnboardingError", "draft_profile", "preview", "save", "validate_draft", "Profile"]
