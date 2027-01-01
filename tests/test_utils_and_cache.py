"""Tests for URL utilities, configuration, and SQLite file_id cache."""

from __future__ import annotations

import time
from pathlib import Path

from owo_bot.cache import FileIdCache
from owo_bot.config import Settings
from owo_bot.utils import (
    Platform,
    detect_platform,
    extract_first_url,
    format_bytes,
    sanitize_filename,
)


def test_extract_first_url() -> None:
    assert extract_first_url("Check this https://youtu.be/dQw4w9WgXcQ!") == "https://youtu.be/dQw4w9WgXcQ"
    assert extract_first_url("https://www.tiktok.com/@user/video/12345.") == "https://www.tiktok.com/@user/video/12345"
    assert extract_first_url("hello world") is None
    assert extract_first_url("") is None


def test_detect_platform() -> None:
    assert detect_platform("https://www.youtube.com/watch?v=abc") == Platform.YOUTUBE
    assert detect_platform("https://youtu.be/abc") == Platform.YOUTUBE
    assert detect_platform("https://vm.tiktok.com/ZM123/") == Platform.TIKTOK
    assert detect_platform("https://www.instagram.com/reel/C123/") == Platform.INSTAGRAM
    assert detect_platform("https://fb.watch/xyz/") == Platform.FACEBOOK
    assert detect_platform("https://x.com/user/status/123") == Platform.TWITTER
    assert detect_platform("https://www.reddit.com/r/videos/comments/123/") == Platform.REDDIT
    assert detect_platform("https://vimeo.com/123456") == Platform.GENERIC


def test_format_bytes_and_sanitize() -> None:
    assert format_bytes(512) == "512 B"
    assert format_bytes(2048) == "2.0 KB"
    assert format_bytes(5 * 1024 * 1024) == "5.0 MB"
    assert sanitize_filename("My: Cool/Video*Name?") == "My_ Cool_Video_Name_"


def test_file_id_cache(tmp_path: Path) -> None:
    db_path = tmp_path / "cache.db"
    cache = FileIdCache(db_path=db_path, ttl_seconds=60)
    url = "https://www.youtube.com/watch?v=test123"

    assert cache.get(url, "best") is None

    cache.set(url, "best", "FILE_ID_1", "video", "Test Video", "yt-dlp")
    cached = cache.get(url, "best")
    assert cached is not None
    assert cached.file_id == "FILE_ID_1"
    assert cached.media_type == "video"
    assert cached.engine == "yt-dlp"

    # Different quality key should not collide
    assert cache.get(url, "audio") is None

    # Expired entry returns None
    expired_cache = FileIdCache(db_path=db_path, ttl_seconds=-1)
    assert expired_cache.get(url, "best") is None


def test_settings_effective_ping_urls(monkeypatch) -> None:
    monkeypatch.setenv("PORT", "8080")
    monkeypatch.setenv("RENDER_EXTERNAL_URL", "https://owo.onrender.com/")
    monkeypatch.setenv("SELF_PING_URL", "https://owo.onrender.com")
    monkeypatch.setenv("EXTRA_PING_URLS", "https://mirror.example.com/ping, https://owo.onrender.com/health")
    settings = Settings.from_env()
    assert settings.effective_ping_urls == [
        "https://owo.onrender.com/health",
        "http://127.0.0.1:8080/health",
        "https://mirror.example.com/ping",
    ]
