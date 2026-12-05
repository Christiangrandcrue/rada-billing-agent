"""Клиент языковой модели с вызовом инструментов (OpenAI-совместимый протокол).

Подходит DeepSeek, GigaChat/YandexGPT через совместимые шлюзы, локальные модели (vLLM, Ollama).
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
from typing import Any, Awaitable, Callable, Dict, List, Optional

import aiohttp

from .store import Store

log = logging.getLogger("rada.llm")

ToolFn = Callable[[Dict[str, Any]], Awaitable[Any]]


class LlmError(Exception):
    pass


class Llm:
    def __init__(self, base_url: str, api_key: str, model: str, session: aiohttp.ClientSession, store: Store):
        self.base_url = base_url
        self._key = api_key
        self.model = model
        self._http = session
        self._store = store

    async def _complete(self, messages: List[Dict[str, Any]], tools: Optional[List[Dict[str, Any]]],
                        purpose: str, temperature: float = 0.3) -> Dict[str, Any]:
        body: Dict[str, Any] = {"model": self.model, "messages": messages, "temperature": temperature}
        if tools:
            body["tools"] = tools
            body["tool_choice"] = "auto"
        headers = {"Content-Type": "application/json"}
        if self._key:
            headers["Authorization"] = f"Bearer {self._key}"
        started = time.monotonic()
        try:
            async with self._http.post(f"{self.base_url}/chat/completions", json=body, headers=headers,
                                       timeout=aiohttp.ClientTimeout(total=90)) as resp:
                text = await resp.text()
                if resp.status != 200:
                    raise LlmError(f"LLM HTTP {resp.status}: {text[:300]}")
                data = json.loads(text)
            message = data["choices"][0]["message"]
            usage = data.get("usage") or {}
        except (aiohttp.ClientError, asyncio.TimeoutError) as e:
            raise LlmError(f"LLM недоступна: {e}") from e
        except (ValueError, KeyError, IndexError, TypeError, AttributeError) as e:  # не JSON или нет choices
            raise LlmError(f"LLM вернула неожиданный ответ: {type(e).__name__}") from e
        if not isinstance(message, dict):
            raise LlmError("LLM вернула неожиданный ответ: message не объект")
        self._store.usage(purpose, int(usage.get("prompt_tokens", 0) or 0),
                          int(usage.get("completion_tokens", 0) or 0), started)
        return message

    async def run(self, system: str, history: List[Dict[str, str]], user: str,
                  tools: List[Dict[str, Any]], handlers: Dict[str, ToolFn],
                  purpose: str, max_steps: int = 6) -> Dict[str, Any]:
        """Цикл агента: модель думает → вызывает инструменты → получает результат → отвечает.

        Возвращает {"text": ответ, "actions": [какие инструменты вызваны], "buttons": [...]}.
        """
        messages: List[Dict[str, Any]] = [{"role": "system", "content": system}, *history,
                                          {"role": "user", "content": user}]
        actions: List[Dict[str, Any]] = []
        buttons: List[Dict[str, str]] = []
        for _ in range(max_steps):
            msg = await self._complete(messages, tools, purpose)
            calls = msg.get("tool_calls") or []
            if not calls:
                return {"text": (msg.get("content") or "").strip(), "actions": actions, "buttons": buttons}
            messages.append({"role": "assistant", "content": msg.get("content") or "", "tool_calls": calls})
            for call in calls:
                fn = call.get("function") or {}
                name = str(fn.get("name") or "")
                try:
                    args = json.loads(fn.get("arguments") or "{}")
                except (ValueError, TypeError):
                    args = {}
                if not isinstance(args, dict):  # "null", число или список вместо объекта
                    args = {}
                handler = handlers.get(name)
                if handler is None:
                    result: Any = {"error": f"Инструмента {name} нет. Используй только перечисленные инструменты."}
                else:
                    try:
                        result = await handler(args)
                    except Exception as e:  # ошибка — подсказка модели, а не падение
                        log.exception("инструмент %s упал", name)
                        result = {"error": f"{type(e).__name__}: {e}",
                                  "next": "Не повторяй тот же вызов. Объясни клиенту, что произошла заминка, "
                                          "и предложи вернуться к вопросу чуть позже."}
                if isinstance(result, dict) and result.get("_buttons"):
                    for b in result.pop("_buttons"):
                        if b not in buttons:  # модель могла вызвать один инструмент дважды — кнопка одна
                            buttons.append(b)
                ok = not (isinstance(result, dict) and "error" in result)
                done = isinstance(result, dict) and result.get("ok") is True  # действие реально выполнено
                log.info("инструмент %s(%s) → %s", name, ",".join(f"{k}" for k in args),
                         "выполнено" if done else ("ok" if ok else result.get("error")))
                actions.append({"tool": name, "args": args, "ok": ok, "done": done})
                messages.append({"role": "tool", "tool_call_id": call.get("id", ""),
                                 "content": json.dumps(result, ensure_ascii=False, default=str)[:6000]})
        return {"text": "Мне нужно чуть больше времени, чтобы разобраться. Напишите, пожалуйста, ещё раз.",
                "actions": actions, "buttons": buttons}

    async def write(self, system: str, prompt: str, purpose: str) -> str:
        """Один текст без инструментов: например, сообщение клиенту об отказе списания."""
        msg = await self._complete([{"role": "system", "content": system}, {"role": "user", "content": prompt}],
                                   None, purpose, temperature=0.5)
        return (msg.get("content") or "").strip()
