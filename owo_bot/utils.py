"""URL parsing, platform detection, and formatting helpers."""

from __future__ import annotations

import re
from enum import Enum
from typing import Optional
from urllib.parse import urlparse

URL_REGEX = re.compile(
    r"(https?://[^\s<>\"'\)\]]+)",
    re.IGNORECASE,
)


class Platform(str, Enum):
    YOUTUBE = "YouTube"
    TIKTOK = "TikTok"
    INSTAGRAM = "Instagram"
    FACEBOOK = "Facebook"
    TWITTER = "X / Twitter"
    REDDIT = "Reddit"
    PINTEREST = "Pinterest"
    GENERIC = "Web"


_PLATFORM_DOMAINS = {
    Platform.YOUTUBE: ("youtube.com", "youtu.be", "music.youtube.com"),
    Platform.TIKTOK: ("tiktok.com", "vm.tiktok.com", "vt.tiktok.com"),
    Platform.INSTAGRAM: ("instagram.com", "instagr.am", "ddinstagram.com"),
    Platform.FACEBOOK: ("facebook.com", "fb.watch", "fb.com", "m.facebook.com"),
    Platform.TWITTER: ("twitter.com", "x.com", "fxtwitter.com", "vxtwitter.com"),
    Platform.REDDIT: ("reddit.com", "redd.it", "v.redd.it"),
    Platform.PINTEREST: ("pinterest.com", "pin.it", "pinterest.co.uk", "pinterest.ca"),
}


def extract_first_url(text: Optional[str]) -> Optional[str]:
    """Extract the first valid HTTP/HTTPS URL from a message string."""
    if not text:
        return None
    match = URL_REGEX.search(text.strip())
    if not match:
        return None
    url = match.group(1).rstrip(".,;:!?")
    parsed = urlparse(url)
    if parsed.scheme in {"http", "https"} and parsed.netloc:
        return url
    return None


def detect_platform(url: str) -> Platform:
    """Identify the source platform from a URL."""
    try:
        host = urlparse(url).netloc.lower()
    except Exception:
        return Platform.GENERIC

    if host.startswith("www."):
        host = host[4:]

    for platform, domains in _PLATFORM_DOMAINS.items():
        if any(host == d or host.endswith(f".{d}") for d in domains):
            return platform
    return Platform.GENERIC


def format_bytes(num_bytes: Optional[int]) -> str:
    """Format a byte count into a human-readable string."""
    if not num_bytes or num_bytes < 0:
        return "0 B"
    units = ["B", "KB", "MB", "GB"]
    size = float(num_bytes)
    for unit in units:
        if size < 1024.0 or unit == units[-1]:
            return f"{size:.1f} {unit}" if unit != "B" else f"{int(size)} B"
        size /= 1024.0
    return f"{size:.1f} GB"


def sanitize_filename(name: str, max_length: int = 80) -> str:
    """Sanitize a string for safe filesystem and Telegram caption usage."""
    cleaned = re.sub(r"[^\w\s\-.]", "_", name or "video").strip()
    cleaned = re.sub(r"\s+", " ", cleaned)
    return (cleaned[:max_length] or "video").strip()
