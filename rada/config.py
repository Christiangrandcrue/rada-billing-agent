"""Настройки из переменных окружения.

Секреты (токен MCP, токен бота, ключ модели) можно передать либо напрямую
переменной, либо путём к файлу (`*_FILE`) — так они не светятся в списке
процессов и в логах окружения.
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional, Tuple


def _secret(name: str, default: str = "") -> str:
    path = os.environ.get(name + "_FILE")
    if path:
        return Path(path).read_text(encoding="utf-8").strip()
    return os.environ.get(name, default).strip()


def _ids(raw: str) -> Tuple[int, ...]:
    return tuple(int(x) for x in raw.replace(";", ",").split(",") if x.strip())


@dataclass(frozen=True)
class Settings:
    mcp_url: str
    mcp_token: str
    shop_id: str
    api_secret: str
    llm_base_url: str
    llm_api_key: str
    llm_model: str
    telegram_token: str
    owner_chat_ids: Tuple[int, ...]
    db_path: str
    profiles_dir: str
    default_profile: str
    web_host: str
    web_port: int
    public_url: str
    tick_seconds: int
    demo_mode: bool
    llm_price_in_per_m: float = 0.0
    llm_price_out_per_m: float = 0.0
    extra: dict = field(default_factory=dict)

    @staticmethod
    def from_env() -> "Settings":
        return Settings(
            mcp_url=os.environ.get("MCP_URL", "https://mcp.yookassa.ru/hackathon"),
            mcp_token=_secret("MCP_TOKEN"),
            # только для чтения причины отказа (MCP её пока не отдаёт)
            shop_id=os.environ.get("YOOKASSA_SHOP_ID", ""),
            api_secret=_secret("YOOKASSA_SECRET"),
            llm_base_url=os.environ.get("LLM_BASE_URL", "https://api.deepseek.com").rstrip("/"),
            llm_api_key=_secret("LLM_API_KEY"),
            llm_model=os.environ.get("LLM_MODEL", "deepseek-chat"),
            telegram_token=_secret("TELEGRAM_TOKEN"),
            owner_chat_ids=_ids(os.environ.get("OWNER_CHAT_IDS", "")),
            db_path=os.environ.get("DB_PATH", "data/rada.sqlite3"),
            profiles_dir=os.environ.get("PROFILES_DIR", "profiles"),
            default_profile=os.environ.get("DEFAULT_PROFILE", "assorta"),
            web_host=os.environ.get("WEB_HOST", "127.0.0.1"),
            web_port=int(os.environ.get("WEB_PORT", "8796")),
            public_url=os.environ.get("PUBLIC_URL", "").rstrip("/"),
            tick_seconds=int(os.environ.get("TICK_SECONDS", "15")),
            demo_mode=os.environ.get("DEMO_MODE", "1") == "1",
            # цена модели за 1 млн токенов, ₽ — для расчёта стоимости одной операции
            llm_price_in_per_m=float(os.environ.get("LLM_PRICE_IN_PER_M", "26")),
            llm_price_out_per_m=float(os.environ.get("LLM_PRICE_OUT_PER_M", "105")),
        )

    def missing(self) -> Optional[str]:
        for name, value in (("MCP_TOKEN", self.mcp_token), ("TELEGRAM_TOKEN", self.telegram_token)):
            if not value:
                return name
        return None
