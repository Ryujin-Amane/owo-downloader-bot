"""Configuration management for OWO Downloader Bot."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import List, Optional

try:
    from dotenv import load_dotenv

    load_dotenv()
except ImportError:
    pass


def _parse_bool(value: Optional[str], default: bool = False) -> bool:
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def _parse_int(value: Optional[str], default: int) -> int:
    if value is None or not value.strip():
        return default
    try:
        return int(value.strip())
    except ValueError:
        return default


def _parse_csv(value: Optional[str], default: List[str]) -> List[str]:
    if not value or not value.strip():
        return list(default)
    return [item.strip().rstrip("/") for item in value.split(",") if item.strip()]


@dataclass
class Settings:
    bot_token: str = ""
    bot_name: str = "OWO Downloader Bot"
    port: int = 10000
    render_external_url: str = ""
    self_ping_url: str = ""
    self_ping_interval: int = 480  # 8 minutes
    use_webhook: bool = False
    webhook_secret: str = "owo_webhook_secret"
    max_file_size_mb: int = 49
    download_dir: Path = field(default_factory=lambda: Path("/tmp/owo_downloads"))
    max_concurrent_downloads: int = 3
    cobalt_api_urls: List[str] = field(
        default_factory=lambda: ["https://api.cobalt.tools"]
    )
    extra_ping_urls: List[str] = field(default_factory=list)
    proxy_urls: List[str] = field(default_factory=list)
    use_free_proxies: bool = True
    cookies_file: Optional[str] = None
    cookies_text: Optional[str] = None
    cache_db_path: Path = field(default_factory=lambda: Path("/tmp/owo_cache.db"))

    @property
    def max_file_size_bytes(self) -> int:
        return self.max_file_size_mb * 1024 * 1024

    @property
    def effective_ping_urls(self) -> List[str]:
        """Return deduplicated list of URLs to ping for Render keep-alive."""
        urls: List[str] = []
        for candidate in (
            self.self_ping_url,
            self.render_external_url,
            f"http://127.0.0.1:{self.port}",
        ):
            cleaned = candidate.strip().rstrip("/")
            if cleaned:
                health_url = f"{cleaned}/health"
                if health_url not in urls:
                    urls.append(health_url)
        for extra in self.extra_ping_urls:
            cleaned = extra.strip().rstrip("/")
            if cleaned and cleaned not in urls:
                urls.append(cleaned)
        return urls

    @classmethod
    def from_env(cls) -> "Settings":
        return cls(
            bot_token=os.getenv("BOT_TOKEN", "").strip(),
            bot_name=os.getenv("BOT_NAME", "OWO Downloader Bot").strip() or "OWO Downloader Bot",
            port=_parse_int(os.getenv("PORT"), 10000),
            render_external_url=os.getenv("RENDER_EXTERNAL_URL", "").strip().rstrip("/"),
            self_ping_url=os.getenv("SELF_PING_URL", "").strip().rstrip("/"),
            self_ping_interval=max(60, _parse_int(os.getenv("SELF_PING_INTERVAL"), 480)),
            use_webhook=_parse_bool(os.getenv("USE_WEBHOOK"), False),
            webhook_secret=os.getenv("WEBHOOK_SECRET", "owo_webhook_secret").strip(),
            max_file_size_mb=max(1, min(50, _parse_int(os.getenv("MAX_FILE_SIZE_MB"), 49))),
            download_dir=Path(os.getenv("DOWNLOAD_DIR", "/tmp/owo_downloads")),
            max_concurrent_downloads=max(1, _parse_int(os.getenv("MAX_CONCURRENT_DOWNLOADS"), 3)),
            cobalt_api_urls=_parse_csv(
                os.getenv("COBALT_API_URLS"),
                ["https://api.cobalt.tools"],
            ),
            extra_ping_urls=_parse_csv(os.getenv("EXTRA_PING_URLS"), []),
            proxy_urls=_parse_csv(os.getenv("PROXY_URLS") or os.getenv("PROXY_URL"), []),
            use_free_proxies=_parse_bool(os.getenv("USE_FREE_PROXIES"), True),
            cookies_file=os.getenv("COOKIES_FILE") or None,
            cookies_text=os.getenv("COOKIES_TEXT") or None,
            cache_db_path=Path(os.getenv("CACHE_DB_PATH", "/tmp/owo_cache.db")),
        )
