"""Точка входа: бот, двигатель подписок и страница с цифрами в одном процессе.

    python -m rada.main
"""
from __future__ import annotations

import asyncio
import logging
import os
import signal
from pathlib import Path
from typing import List

import aiohttp
from aiohttp import web

from .agent import Agent
from .billing import Billing
from .bot import Bot
from .config import Settings, _secret
from .llm import Llm
from .mcp_client import McpClient
from .profiles import ProfileRegistry
from .store import Store
from .telegram import Messenger, Telegram, WebOutbox
from .web import build_app
from .profiles import ShopConfig
from .yookassa import CancellationReader, Gateway, Gateways

log = logging.getLogger("rada")


async def tick_loop(billing: Billing, seconds: int) -> None:
    while True:
        try:
            await billing.tick()
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("тик двигателя подписок упал — продолжаю")
        await asyncio.sleep(seconds)


async def main() -> None:
    logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO"),
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    s = Settings.from_env()
    missing = s.missing()
    if missing:
        raise SystemExit(f"Не задан {missing} (см. .env.example)")

    store = Store(s.db_path)
    profiles = ProfileRegistry(s.profiles_dir, os.path.join(os.path.dirname(s.db_path) or ".", "profiles"))
    async with aiohttp.ClientSession() as http:
        mcp = McpClient(s.mcp_url, s.mcp_token, http)
        await mcp.connect()
        gateway = Gateway(mcp, CancellationReader(s.shop_id, s.api_secret, http))

        def shop_gateway(shop: ShopConfig) -> Gateway:
            token = Path(shop.mcp_token_file).read_text(encoding="utf-8").strip()
            secret = Path(shop.api_secret_file).read_text(encoding="utf-8").strip() if shop.api_secret_file else ""
            return Gateway(McpClient(shop.mcp_url or s.mcp_url, token, http),
                           CancellationReader(shop.shop_id, secret, http))

        gateways = Gateways(gateway, shop_gateway)
        llm = Llm(s.llm_base_url, s.llm_api_key, s.llm_model, http, store)
        tg = Telegram(s.telegram_token, http)
        me = await tg.me()
        await tg.set_commands()
        outbox = WebOutbox()
        messenger = Messenger(tg, outbox)  # один интерфейс: Telegram и чат на сайте
        billing = Billing(store, gateways, profiles, llm, messenger.send, s.owner_chat_ids)
        agent = Agent(store, billing, profiles, llm, s.demo_mode)
        owner_code = _secret("OWNER_CODE")
        if owner_code and len(owner_code) < 12:
            log.warning("OWNER_CODE короче 12 символов — задайте длинный код")
        bot = Bot(messenger, store, profiles, agent, billing, s.default_profile, owner_code, s.demo_mode)

        username: List[str] = [me.get("username", "")]
        runner = web.AppRunner(build_app(store, profiles, username, bot=bot, outbox=outbox))
        await runner.setup()
        await web.TCPSite(runner, s.web_host, s.web_port).start()
        log.info("Рада запущена: бот @%s, профили %s, страница http://%s:%s/, причина отказа через API: %s",
                 me.get("username"), ", ".join(profiles.profiles), s.web_host, s.web_port,
                 "да" if gateway.reader.enabled else "нет")

        tasks = [asyncio.create_task(bot.run()), asyncio.create_task(tick_loop(billing, s.tick_seconds))]
        stop = asyncio.Event()
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                loop.add_signal_handler(sig, stop.set)
            except NotImplementedError:
                pass
        await stop.wait()
        for t in tasks:
            t.cancel()
        await runner.cleanup()


if __name__ == "__main__":
    asyncio.run(main())
