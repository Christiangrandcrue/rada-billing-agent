"""Минимальный клиент MCP (Streamable HTTP, JSON-RPC 2.0).

Сервер ЮKassa отдаёт только инструменты (tools), без prompts и resources,
поэтому клиент умеет ровно три вещи: initialize, tools/list и tools/call.
Ответ может прийти как application/json или как text/event-stream — разбираем оба.
"""
from __future__ import annotations

import asyncio
import itertools
import json
import logging
from typing import Any, Dict, List, Optional

import aiohttp

log = logging.getLogger("rada.mcp")

PROTOCOL_VERSION = "2025-06-18"


class McpError(Exception):
    """Ошибка протокола или транспорта."""

    def __init__(self, message: str, code: Optional[int] = None):
        super().__init__(message)
        self.code = code


class McpToolError(Exception):
    """Инструмент выполнился, но вернул ошибку (isError=true).

    Текст ошибки — для модели: он объясняет, что пошло не так и что делать дальше.
    """

    def __init__(self, tool: str, text: str):
        super().__init__(f"{tool}: {text}")
        self.tool = tool
        self.text = text


def parse_sse(body: str, want_id: Any) -> Optional[Dict[str, Any]]:
    """Достаёт из потока SSE JSON-RPC сообщение с нужным id."""
    data_lines: List[str] = []
    found: Optional[Dict[str, Any]] = None

    def flush() -> None:
        nonlocal found
        if not data_lines:
            return
        try:
            msg = json.loads("\n".join(data_lines))
        except ValueError:
            msg = None
        data_lines.clear()
        if isinstance(msg, dict) and msg.get("id") == want_id:
            found = msg

    for line in body.splitlines():
        if line.startswith("data:"):
            data_lines.append(line[5:].lstrip())
        elif not line.strip():
            flush()
    flush()
    return found


def tool_result_payload(result: Dict[str, Any]) -> Any:
    """Превращает результат tools/call в данные: structuredContent или JSON из текста."""
    if "structuredContent" in result and result["structuredContent"] is not None:
        return result["structuredContent"]
    texts = [c.get("text", "") for c in result.get("content", []) if c.get("type") == "text"]
    text = "\n".join(t for t in texts if t)
    try:
        return json.loads(text)
    except ValueError:
        return text


class McpClient:
    def __init__(self, url: str, token: str, session: aiohttp.ClientSession, timeout: float = 30.0):
        self.url = url
        self._token = token
        self._http = session
        self._timeout = aiohttp.ClientTimeout(total=timeout)
        self._ids = itertools.count(1)
        self._session_id: Optional[str] = None
        self._init_lock = asyncio.Lock()
        self.tools: Dict[str, Dict[str, Any]] = {}

    def _headers(self) -> Dict[str, str]:
        h = {
            "Authorization": f"Bearer {self._token}",
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        }
        if self._session_id:
            h["Mcp-Session-Id"] = self._session_id
            h["MCP-Protocol-Version"] = PROTOCOL_VERSION
        return h

    async def _post(self, payload: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        try:
            return await self._post_raw(payload)
        except (aiohttp.ClientError, asyncio.TimeoutError) as e:  # сеть — это тоже ошибка MCP для вызывающих
            raise McpError(f"MCP недоступен: {type(e).__name__}: {e}") from e

    async def _post_raw(self, payload: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        async with self._http.post(self.url, json=payload, headers=self._headers(), timeout=self._timeout) as resp:
            sid = resp.headers.get("Mcp-Session-Id")
            if sid:
                self._session_id = sid
            if resp.status == 404 and self._session_id:
                raise McpError("session expired", code=404)
            if resp.status == 401:
                raise McpError("MCP: токен не принят (401)", code=401)
            if resp.status == 202 or "id" not in payload:
                return None
            body = await resp.text()
            if resp.status >= 400:
                raise McpError(f"MCP HTTP {resp.status}: {body[:300]}", code=resp.status)
            ctype = resp.headers.get("Content-Type", "")
            msg = parse_sse(body, payload["id"]) if "text/event-stream" in ctype else json.loads(body)
            if msg is None:
                raise McpError("MCP: пустой ответ")
            if "error" in msg:
                err = msg["error"]
                raise McpError(err.get("message", "MCP error"), code=err.get("code"))
            return msg.get("result", {})

    async def connect(self) -> None:
        async with self._init_lock:
            self._session_id = None
            await self._post({
                "jsonrpc": "2.0",
                "id": next(self._ids),
                "method": "initialize",
                "params": {
                    "protocolVersion": PROTOCOL_VERSION,
                    "capabilities": {},
                    "clientInfo": {"name": "rada-billing-agent", "version": "0.1.0"},
                },
            })
            await self._post({"jsonrpc": "2.0", "method": "notifications/initialized"})
            result = await self._post({"jsonrpc": "2.0", "id": next(self._ids), "method": "tools/list"})
            self.tools = {t["name"]: t for t in (result or {}).get("tools", [])}
            log.info("MCP подключён, инструменты: %s", ", ".join(sorted(self.tools)))

    async def call(self, name: str, arguments: Dict[str, Any]) -> Any:
        if not self.tools:
            await self.connect()
        payload = {
            "jsonrpc": "2.0",
            "id": next(self._ids),
            "method": "tools/call",
            "params": {"name": name, "arguments": arguments},
        }
        try:
            result = await self._post(payload)
        except McpError as e:
            if e.code != 404:
                raise
            await self.connect()  # сессия истекла — переподключаемся один раз
            payload["id"] = next(self._ids)
            result = await self._post(payload)
        result = result or {}
        data = tool_result_payload(result)
        if result.get("isError"):
            raise McpToolError(name, data if isinstance(data, str) else json.dumps(data, ensure_ascii=False))
        return data
