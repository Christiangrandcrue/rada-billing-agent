"""Тонкий клиент Telegram Bot API (long polling, без сторонних библиотек)."""
from __future__ import annotations

import logging
from typing import Any, Dict, List, Optional, Sequence

import aiohttp

log = logging.getLogger("rada.tg")


def keyboard(rows: Optional[Sequence[Sequence[Dict[str, str]]]]) -> Optional[Dict[str, Any]]:
    if not rows:
        return None
    out: List[List[Dict[str, str]]] = []
    for row in rows:
        line = []
        for b in row:
            if b.get("url"):
                line.append({"text": b["text"], "url": b["url"]})
            else:
                line.append({"text": b["text"], "callback_data": b["data"][:64]})
        out.append(line)
    return {"inline_keyboard": out}


class Telegram:
    def __init__(self, token: str, session: aiohttp.ClientSession):
        self._base = f"https://api.telegram.org/bot{token}/"
        self._http = session
        self.username = ""

    async def call(self, method: str, **params: Any) -> Any:
        params = {k: v for k, v in params.items() if v is not None}
        async with self._http.post(self._base + method, json=params,
                                   timeout=aiohttp.ClientTimeout(total=40)) as resp:
            data = await resp.json(content_type=None)
        if not data.get("ok"):
            raise RuntimeError(f"Telegram {method}: {data.get('description')}")
        return data["result"]

    async def me(self) -> Dict[str, Any]:
        info = await self.call("getMe")
        self.username = info.get("username", "")
        return info

    async def updates(self, offset: int) -> List[Dict[str, Any]]:
        return await self.call("getUpdates", offset=offset, timeout=25,
                               allowed_updates=["message", "callback_query"])

    async def send(self, chat_id: int, text: str,
                   buttons: Optional[Sequence[Sequence[Dict[str, str]]]] = None) -> None:
        try:
            await self.call("sendMessage", chat_id=chat_id, text=text[:4000],
                            reply_markup=keyboard(buttons), disable_web_page_preview=True)
        except Exception as e:  # клиент мог заблокировать бота — это не повод падать
            log.warning("не отправила сообщение %s: %s", chat_id, e)

    async def typing(self, chat_id: int) -> None:
        try:
            await self.call("sendChatAction", chat_id=chat_id, action="typing")
        except Exception:
            pass

    async def answer(self, callback_id: str, text: str = "") -> None:
        try:
            await self.call("answerCallbackQuery", callback_query_id=callback_id, text=text[:190])
        except Exception:
            pass

    async def set_commands(self) -> None:
        await self.call("setMyCommands", commands=[
            {"command": "start", "description": "Начать"},
            {"command": "status", "description": "Моя подписка"},
            {"command": "plans", "description": "Тарифы"},
            {"command": "demo", "description": "Демо: промотать время до продления"},
            {"command": "connect", "description": "Подключить свой сервис за минуту"},
        ])


WEB_CHAT_BASE = -(2 ** 53)  # id веб-сессий: далеко за пределами id Telegram (включая супергруппы -100…)


def is_web_chat(chat_id: int) -> bool:
    return chat_id <= WEB_CHAT_BASE


class WebOutbox:
    """Сообщения для чата на сайте: агент пишет сюда, страница забирает опросом."""

    def __init__(self, keep: int = 60):
        self._keep = keep
        import time
        self._seq = time.time_ns() // 1000  # растёт и после перезапуска — открытые вкладки не теряют ответы
        self._boxes: Dict[int, List[Dict[str, Any]]] = {}

    def push(self, chat_id: int, text: str, buttons: Optional[Sequence[Sequence[Dict[str, str]]]] = None) -> None:
        self._seq += 1
        box = self._boxes.setdefault(chat_id, [])
        box.append({"id": self._seq, "text": text[:4000],
                    "buttons": [dict(b) for row in (buttons or []) for b in row]})
        del box[:-self._keep]

    def since(self, chat_id: int, after: int) -> List[Dict[str, Any]]:
        return [m for m in self._boxes.get(chat_id, []) if m["id"] > after]


class Messenger:
    """Один интерфейс отправки для Telegram и чата на сайте — логика бота общая."""

    def __init__(self, tg: Telegram, web: WebOutbox):
        self.tg = tg
        self.web = web

    @property
    def username(self) -> str:
        return self.tg.username

    async def send(self, chat_id: int, text: str,
                   buttons: Optional[Sequence[Sequence[Dict[str, str]]]] = None) -> None:
        if is_web_chat(chat_id):
            self.web.push(chat_id, text, buttons)
        else:
            await self.tg.send(chat_id, text, buttons)

    async def typing(self, chat_id: int) -> None:
        if not is_web_chat(chat_id):
            await self.tg.typing(chat_id)

    async def answer(self, callback_id: str, text: str = "") -> None:
        if not callback_id.startswith("web"):
            await self.tg.answer(callback_id, text)

    async def updates(self, offset: int):
        return await self.tg.updates(offset)
