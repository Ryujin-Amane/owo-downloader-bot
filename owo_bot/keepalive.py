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
    last_error: Optional[str] = None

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
            "last_error": self.last_error,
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
        s = self.stats
        html_page = f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>{s.bot_name}</title>
  <style>
    :root {{
      --bg: #090d16;
      --card: #111827;
      --border: #1f2937;
      --text: #f3f4f6;
      --muted: #9ca3af;
      --accent: #38bdf8;
      --green: #34d399;
    }}
    * {{ box-sizing: border-box; margin: 0; padding: 0; }}
    body {{
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
      background: radial-gradient(circle at top, #111b2e 0%, var(--bg) 60%);
      color: var(--text);
      min-height: 100vh;
      display: flex;
      align-items: center;
      justify-content: center;
      padding: 24px;
    }}
    .card {{
      width: 100%;
      max-width: 540px;
      background: rgba(17, 24, 39, 0.88);
      border: 1px solid var(--border);
      border-radius: 20px;
      padding: 28px;
      box-shadow: 0 24px 60px rgba(0, 0, 0, 0.55);
      backdrop-filter: blur(12px);
    }}
    .header {{
      display: flex;
      align-items: center;
      justify-content: space-between;
      margin-bottom: 18px;
    }}
    .title {{ font-size: 1.4rem; font-weight: 700; letter-spacing: -0.02em; }}
    .badge {{
      display: inline-flex;
      align-items: center;
      gap: 6px;
      padding: 5px 12px;
      border-radius: 999px;
      font-size: 0.78rem;
      font-weight: 600;
      background: rgba(52, 211, 153, 0.14);
      color: var(--green);
      border: 1px solid rgba(52, 211, 153, 0.3);
    }}
    .dot {{
      width: 8px;
      height: 8px;
      border-radius: 50%;
      background: var(--green);
    }}
    .sub {{ color: var(--muted); font-size: 0.92rem; line-height: 1.5; margin-bottom: 22px; }}
    .grid {{
      display: grid;
      grid-template-columns: repeat(2, 1fr);
      gap: 12px;
      margin-bottom: 22px;
    }}
    .stat {{
      background: #0b1220;
      border: 1px solid var(--border);
      border-radius: 14px;
      padding: 14px;
    }}
    .stat-label {{ font-size: 0.76rem; color: var(--muted); text-transform: uppercase; letter-spacing: 0.05em; }}
    .stat-value {{ font-size: 1.25rem; font-weight: 700; margin-top: 4px; color: var(--accent); }}
    .platforms {{
      display: flex;
      flex-wrap: wrap;
      gap: 8px;
    }}
    .pill {{
      font-size: 0.8rem;
      padding: 6px 11px;
      border-radius: 10px;
      background: #0b1220;
      border: 1px solid var(--border);
      color: var(--text);
    }}
  </style>
</head>
<body>
  <main class="card">
    <div class="header">
      <div class="title">🎬 {s.bot_name}</div>
      <div class="badge"><span class="dot"></span>Online</div>
    </div>
    <p class="sub">
      Universal Telegram video &amp; audio downloader. Paste any link in Telegram for instant downloads.
    </p>
    <div class="grid">
      <div class="stat">
        <div class="stat-label">Uptime</div>
        <div class="stat-value">{s.uptime_seconds}s</div>
      </div>
      <div class="stat">
        <div class="stat-label">Completed</div>
        <div class="stat-value">{s.downloads_completed}</div>
      </div>
      <div class="stat">
        <div class="stat-label">Keep-Alive Pings</div>
        <div class="stat-value">{s.successful_pings}/{s.total_pings}</div>
      </div>
      <div class="stat">
        <div class="stat-label">Last Ping</div>
        <div class="stat-value">{s.last_ping_status or "Ready"}</div>
      </div>
    </div>
    <div class="platforms">
      <span class="pill">YouTube</span>
      <span class="pill">TikTok</span>
      <span class="pill">Instagram</span>
      <span class="pill">Facebook</span>
      <span class="pill">X / Twitter</span>
      <span class="pill">Pinterest</span>
      <span class="pill">Reddit</span>
      <span class="pill">1000+ Sites</span>
    </div>
  </main>
</body>
</html>"""
        return web.Response(text=html_page, content_type="text/html")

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
