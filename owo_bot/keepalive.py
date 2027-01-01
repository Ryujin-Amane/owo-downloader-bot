"""Render free-tier keep-alive HTTP server and multi-target self-pinger."""

from __future__ import annotations

import asyncio
import logging
import random
import time
from dataclasses import dataclass, field
from typing import Awaitable, Callable, Dict, Optional

import aiohttp
from aiohttp import web

from .config import Settings

logger = logging.getLogger(__name__)


@dataclass
class KeepAliveStats:
    bot_name: str
    started_at: float = field(default_factory=time.time)
    total_pings: int = 0
    successful_pings: int = 0
    failed_pings: int = 0
    last_ping_at: Optional[float] = None
    last_ping_target: Optional[str] = None
    last_ping_status: Optional[str] = None
    downloads_completed: int = 0
    downloads_failed: int = 0

    @property
    def uptime_seconds(self) -> int:
        return max(0, int(time.time() - self.started_at))

    def to_dict(self) -> Dict[str, object]:
        return {
            "status": "ok",
            "bot": self.bot_name,
            "uptime_seconds": self.uptime_seconds,
            "total_pings": self.total_pings,
            "successful_pings": self.successful_pings,
            "failed_pings": self.failed_pings,
            "last_ping_target": self.last_ping_target,
            "last_ping_status": self.last_ping_status,
            "downloads_completed": self.downloads_completed,
            "downloads_failed": self.downloads_failed,
        }


class KeepAliveServer:
    """Lightweight aiohttp web server for Render health checks, webhooks, and self-pinging."""

    def __init__(
        self,
        settings: Settings,
        stats: Optional[KeepAliveStats] = None,
        webhook_handler: Optional[Callable[[web.Request], Awaitable[web.Response]]] = None,
    ) -> None:
        self.settings = settings
        self.stats = stats or KeepAliveStats(bot_name=settings.bot_name)
        self.webhook_handler = webhook_handler
        self._runner: Optional[web.AppRunner] = None
        self._ping_task: Optional[asyncio.Task[None]] = None
        self._stop_event = asyncio.Event()

    def build_app(self) -> web.Application:
        app = web.Application()
        app.router.add_get("/", self._handle_root)
        app.router.add_get("/health", self._handle_health)
        app.router.add_get("/ping", self._handle_ping)
        app.router.add_get("/stats", self._handle_stats)
        if self.webhook_handler is not None:
            app.router.add_post("/webhook", self.webhook_handler)
        return app

    async def _handle_root(self, _request: web.Request) -> web.Response:
        return web.json_response(
            {
                "service": self.settings.bot_name,
                "status": "running",
                "uptime_seconds": self.stats.uptime_seconds,
            }
        )

    async def _handle_health(self, _request: web.Request) -> web.Response:
        return web.json_response({"status": "ok", "bot": self.settings.bot_name})

    async def _handle_ping(self, _request: web.Request) -> web.Response:
        return web.Response(text="pong")

    async def _handle_stats(self, _request: web.Request) -> web.Response:
        return web.json_response(self.stats.to_dict())

    async def start(self, start_self_pinger: bool = True) -> None:
        app = self.build_app()
        self._runner = web.AppRunner(app)
        await self._runner.setup()
        site = web.TCPSite(self._runner, host="0.0.0.0", port=self.settings.port)
        await site.start()
        logger.info("Keep-alive HTTP server listening on 0.0.0.0:%d", self.settings.port)

        if start_self_pinger:
            self._stop_event.clear()
            self._ping_task = asyncio.create_task(self._self_ping_loop())

    async def stop(self) -> None:
        self._stop_event.set()
        if self._ping_task and not self._ping_task.done():
            self._ping_task.cancel()
            try:
                await self._ping_task
            except asyncio.CancelledError:
                pass
        if self._runner:
            await self._runner.cleanup()
            self._runner = None

    async def ping_once(self) -> None:
        """Ping all configured health URLs once (rotating endpoints) and update stats."""
        targets = self.settings.effective_ping_urls
        headers = {"User-Agent": f"{self.settings.bot_name}/1.0 KeepAlive"}
        timeout = aiohttp.ClientTimeout(total=10)
        async with aiohttp.ClientSession(timeout=timeout, headers=headers) as session:
            for base_target in targets:
                # Rotate between /health, /ping, and / on our own endpoints
                url = base_target
                if base_target.endswith("/health"):
                    suffix = random.choice(["/health", "/ping", "/"])
                    url = base_target[: -len("/health")] + suffix

                self.stats.total_pings += 1
                self.stats.last_ping_at = time.time()
                self.stats.last_ping_target = url
                try:
                    async with session.get(url) as resp:
                        if 200 <= resp.status < 400:
                            self.stats.successful_pings += 1
                            self.stats.last_ping_status = f"HTTP {resp.status}"
                        else:
                            self.stats.failed_pings += 1
                            self.stats.last_ping_status = f"HTTP {resp.status}"
                except Exception as exc:
                    self.stats.failed_pings += 1
                    self.stats.last_ping_status = f"ERR: {exc}"
                    logger.debug("Self-ping failed for %s: %s", url, exc)

    async def _self_ping_loop(self) -> None:
        """Periodically ping external & local URLs with jitter to prevent Render idle spin-down."""
        # Wait briefly after boot so the HTTP server is ready
        await asyncio.sleep(5)
        while not self._stop_event.is_set():
            await self.ping_once()
            jitter = random.uniform(-15.0, 15.0)
            wait_seconds = max(30.0, float(self.settings.self_ping_interval) + jitter)
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=wait_seconds)
            except asyncio.TimeoutError:
                continue
