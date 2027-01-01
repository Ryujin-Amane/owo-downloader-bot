"""Tests for verified ProxyPool."""

from __future__ import annotations

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from owo_bot.proxies import ProxyPool


@pytest.mark.asyncio
async def test_proxy_pool_custom_and_invalidate() -> None:
    pool = ProxyPool(custom_proxies=["http://127.0.0.1:9999"], enable_free_proxies=False)
    assert await pool.get_proxies() == ["http://127.0.0.1:9999"]


@pytest.mark.asyncio
async def test_proxy_pool_refresh_and_probe() -> None:
    app = web.Application()

    async def handle_list(_request: web.Request) -> web.Response:
        return web.Response(text="127.0.0.1:8888\n127.0.0.1:8889\n")

    app.router.add_get("/proxies.txt", handle_list)

    async with TestServer(app) as server:
        list_url = f"{str(server.make_url('')).rstrip('/')}/proxies.txt"

        from unittest.mock import patch

        async def fake_probe(_session, proxy_url: str):
            if proxy_url == "http://127.0.0.1:8889":
                return (0.1, proxy_url)
            if proxy_url == "http://127.0.0.1:8888":
                return (0.5, proxy_url)
            return None

        pool = ProxyPool(enable_free_proxies=True, ttl_seconds=60)
        with (
            patch("owo_bot.proxies.PROXY_SOURCES", (list_url,)),
            patch.object(ProxyPool, "_probe_proxy", side_effect=fake_probe),
        ):
            proxies = await pool.get_proxies()
            assert proxies == ["http://127.0.0.1:8889", "http://127.0.0.1:8888"]
            pool.invalidate("http://127.0.0.1:8889")
            assert await pool.get_proxies() == ["http://127.0.0.1:8888"]
