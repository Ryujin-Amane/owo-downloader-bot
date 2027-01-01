"""SQLite-backed Telegram file_id cache for instant repeat deliveries."""

from __future__ import annotations

import hashlib
import sqlite3
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Optional


@dataclass(frozen=True)
class CachedMedia:
    file_id: str
    media_type: str  # "video" or "audio"
    title: str
    engine: str


class FileIdCache:
    """Thread-safe SQLite cache mapping (normalized_url, quality_key) -> Telegram file_id."""

    def __init__(self, db_path: Path, ttl_seconds: int = 7 * 24 * 3600) -> None:
        self.db_path = Path(db_path)
        self.ttl_seconds = ttl_seconds
        self._lock = threading.Lock()
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        return sqlite3.connect(str(self.db_path), check_same_thread=False)

    def _init_db(self) -> None:
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS media_cache (
                    cache_key TEXT PRIMARY KEY,
                    url TEXT NOT NULL,
                    quality TEXT NOT NULL,
                    file_id TEXT NOT NULL,
                    media_type TEXT NOT NULL,
                    title TEXT NOT NULL,
                    engine TEXT NOT NULL,
                    created_at INTEGER NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS started_users (
                    user_id INTEGER PRIMARY KEY,
                    started_at INTEGER NOT NULL
                )
                """
            )
            conn.commit()

    def mark_user_started(self, user_id: int) -> None:
        now = int(time.time())
        with self._lock, self._connect() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO started_users (user_id, started_at) VALUES (?, ?)",
                (int(user_id), now),
            )
            conn.commit()

    def has_user_started(self, user_id: int) -> bool:
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT 1 FROM started_users WHERE user_id = ?",
                (int(user_id),),
            ).fetchone()
            return row is not None

    @staticmethod
    def make_key(url: str, quality: str) -> str:
        raw = f"{url.strip()}|{quality.strip().lower()}"
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()

    def get(self, url: str, quality: str = "best") -> Optional[CachedMedia]:
        key = self.make_key(url, quality)
        now = int(time.time())
        with self._lock, self._connect() as conn:
            row = conn.execute(
                """
                SELECT file_id, media_type, title, engine, created_at
                FROM media_cache
                WHERE cache_key = ?
                """,
                (key,),
            ).fetchone()
            if not row:
                return None
            file_id, media_type, title, engine, created_at = row
            if now - created_at > self.ttl_seconds:
                conn.execute("DELETE FROM media_cache WHERE cache_key = ?", (key,))
                conn.commit()
                return None
            return CachedMedia(
                file_id=file_id,
                media_type=media_type,
                title=title,
                engine=engine,
            )

    def set(
        self,
        url: str,
        quality: str,
        file_id: str,
        media_type: str,
        title: str,
        engine: str,
    ) -> None:
        key = self.make_key(url, quality)
        now = int(time.time())
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO media_cache
                (cache_key, url, quality, file_id, media_type, title, engine, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (key, url.strip(), quality.strip().lower(), file_id, media_type, title, engine, now),
            )
            conn.commit()
