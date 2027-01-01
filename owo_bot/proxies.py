"""Verified HTTPS/SOCKS proxy pool for bypassing datacenter IP blocks."""

from __future__ import annotations

import asyncio
import logging
import time
from typing import List, Optional

import aiohttp

logger = logging.getLogger(__name__)

PROXY_SOURCES = (
    "https://api.proxyscrape.com/v2/?request=displayproxies&protocol=http&timeout=2500&country=all&ssl=yes&anonymity=all",
    "https://raw.githubusercontent.com/TheSpeedX/PROXY-List/master/http.txt",
    "https://raw.githubusercontent.com/monosans/proxy-list/main/proxies/http.txt",
)


class ProxyPool:
    """Maintains a latency-sorted cache of verified HTTPS-capable proxies."""

    def __init__(
        self,
        custom_proxies: Optional[List[str]] = None,
        enable_free_proxies: bool = True,
        ttl_seconds: int = 900,
    ) -> None:
        self.custom_proxies = [p.strip() for p in (custom_proxies or []) if p.strip()]
        self.enable_free_proxies = enable_free_proxies
        self.ttl_seconds = ttl_seconds
        self._verified: List[str] = []
        self._last_refresh: float = 0.0
        self._lock = asyncio.Lock()

    async def get_proxies(self, limit: int = 5) -> List[str]:
        """Return custom proxies followed by latency-sorted verified free proxies."""
        if self.custom_proxies:
            return list(self.custom_proxies[:limit])
        if not self.enable_free_proxies:
            return []

        now = time.monotonic()
        if self._verified and (now - self._last_refresh) < self.ttl_seconds:
            return list(self._verified[:limit])

        async with self._lock:
            now = time.monotonic()
            if self._verified and (now - self._last_refresh) < self.ttl_seconds:
                return list(self._verified[:limit])
            await self.refresh()
            return list(self._verified[:limit])

    def invalidate(self, bad_proxy: str) -> None:
        """Remove a failing proxy from the cached verified list."""
        self._verified = [p for p in self._verified if p != bad_proxy]

    async def refresh(self, max_candidates: int = 45) -> List[str]:
        """Fetch public proxy candidates and health-check them concurrently."""
        if not self.enable_free_proxies:
            return []

        candidates: List[str] = []
        timeout = aiohttp.ClientTimeout(total=6)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            fetch_tasks = [self._fetch_source(session, src) for src in PROXY_SOURCES]
            source_results = await asyncio.gather(*fetch_tasks, return_exceptions=True)
            seen = set()
            for res in source_results:
                if isinstance(res, list):
                    for proxy in res:
                        if proxy not in seen:
                            seen.add(proxy)
                            candidates.append(proxy)
                            if len(candidates) >= max_candidates:
                                break
                if len(candidates) >= max_candidates:
                    break

            if not candidates:
                return []

            check_tasks = [self._probe_proxy(session, p) for p in candidates]
            probed = await asyncio.gather(*check_tasks, return_exceptions=True)
            working = sorted(
                [item for item in probed if isinstance(item, tuple)],
                key=lambda x: x[0],
            )
            self._verified = [proxy for _, proxy in working[:12]]
            self._last_refresh = time.monotonic()
            logger.info("ProxyPool refreshed: %d/%d verified proxies", len(self._verified), len(candidates))
            return list(self._verified)

    @staticmethod
    async def _fetch_source(session: aiohttp.ClientSession, url: str) -> List[str]:
        try:
            async with session.get(url) as resp:
                if resp.status != 200:
                    return []
                text = await resp.text(errors="ignore")
                proxies = []
                for line in text.splitlines():
                    ln = line.strip()
                    if ":" in ln and not ln.startswith("#"):
                        if "://" not in ln:
                            ln = f"http://{ln}"
                        proxies.append(ln)
                        if len(proxies) >= 20:
                            break
                return proxies
        except Exception:
            return []

    @staticmethod
    async def _probe_proxy(session: aiohttp.ClientSession, proxy_url: str) -> Optional[tuple[float, str]]:
        t0 = time.monotonic()
        try:
            async with session.get(
                "https://www.youtube.com/generate_204",
                proxy=proxy_url,
                timeout=aiohttp.ClientTimeout(total=3.5),
            ) as resp:
                if resp.status in {200, 204}:
                    return (time.monotonic() - t0, proxy_url)
        except Exception:
            pass
        return None
