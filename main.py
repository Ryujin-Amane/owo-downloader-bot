"""Entrypoint for OWO Downloader Bot (polling or webhook + Render keep-alive server)."""

from __future__ import annotations

import asyncio
import logging
import signal
import sys

from aiohttp import web
from telegram import Update

from owo_bot.bot import OwoBot
from owo_bot.config import Settings
from owo_bot.keepalive import KeepAliveServer, KeepAliveStats

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)-8s | %(name)s | %(message)s",
)
logger = logging.getLogger("owo_bot.main")


async def run_bot() -> None:
    settings = Settings.from_env()
    if not settings.bot_token:
        logger.error("BOT_TOKEN environment variable is missing! Exiting.")
        sys.exit(1)

    stats = KeepAliveStats(bot_name=settings.bot_name)
    bot = OwoBot(settings=settings, stats=stats)
    app = bot.build_application()

    async def handle_telegram_webhook(request: web.Request) -> web.Response:
        if settings.webhook_secret:
            secret = request.headers.get("X-Telegram-Bot-Api-Secret-Token", "")
            if secret != settings.webhook_secret:
                return web.Response(status=403, text="Forbidden")
        data = await request.json()
        update = Update.de_json(data, app.bot)
        await app.update_queue.put(update)
        return web.Response(text="ok")

    use_webhook = settings.use_webhook and bool(settings.render_external_url)
    server = KeepAliveServer(
        settings=settings,
        stats=stats,
        webhook_handler=handle_telegram_webhook if use_webhook else None,
    )

    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop_event.set)
        except NotImplementedError:
            pass

    await app.initialize()
    await server.start(start_self_pinger=True)
    if settings.use_free_proxies and not settings.proxy_urls:
        asyncio.create_task(bot.downloader.proxy_pool.refresh())
    await app.start()

    if use_webhook:
        webhook_url = f"{settings.render_external_url}/webhook"
        logger.info("Starting %s in WEBHOOK mode: %s", settings.bot_name, webhook_url)
        await app.bot.set_webhook(
            url=webhook_url,
            secret_token=settings.webhook_secret or None,
            allowed_updates=Update.ALL_TYPES,
        )
    else:
        logger.info("Starting %s in POLLING mode", settings.bot_name)
        await app.bot.delete_webhook(drop_pending_updates=False)
        if app.updater:
            await app.updater.start_polling(allowed_updates=Update.ALL_TYPES)

    await stop_event.wait()

    logger.info("Shutting down %s...", settings.bot_name)
    if app.updater and app.updater.running:
        await app.updater.stop()
    await app.stop()
    await app.shutdown()
    await server.stop()


if __name__ == "__main__":
    asyncio.run(run_bot())
