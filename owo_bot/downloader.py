"""Multi-tier universal media downloader engine for OWO Downloader Bot.

Tier 1: yt-dlp (1000+ sites: YouTube, TikTok, Instagram, Facebook, X, Reddit, etc.)
Tier 2: Cobalt API fallback (configurable instances)
Tier 3: Platform-specific & OpenGraph fallbacks (TikWM for TikTok, og:video for generic web)
"""

from __future__ import annotations

import asyncio
import html
import logging
import os
import re
import shutil
import subprocess
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib.parse import urljoin

import aiohttp
import yt_dlp

from .config import Settings
from .proxies import ProxyPool
from .utils import Platform, detect_platform, format_bytes, sanitize_filename

logger = logging.getLogger(__name__)

DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)
BOT_CRAWLER_UA = "TelegramBot (like TwitterBot)"


@dataclass
class DownloadResult:
    success: bool
    file_path: Optional[Path] = None
    extra_files: List[Path] = field(default_factory=list)
    work_dir: Optional[Path] = None
    media_type: str = "video"  # "video", "audio", "photo", or "photos"
    title: str = "Video"
    engine: str = "yt-dlp"
    file_size: int = 0
    duration: Optional[int] = None
    width: Optional[int] = None
    height: Optional[int] = None
    direct_url: Optional[str] = None
    error: Optional[str] = None

    def cleanup(self) -> None:
        """Remove temporary download directory and all files inside it."""
        if self.work_dir and self.work_dir.exists():
            shutil.rmtree(self.work_dir, ignore_errors=True)


class UniversalDownloader:
    """Universal downloader orchestrating yt-dlp, Cobalt, and lightweight fallbacks."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self._semaphore = asyncio.Semaphore(settings.max_concurrent_downloads)
        self._cookies_path = self._prepare_cookies_file()
        self.proxy_pool = ProxyPool(
            custom_proxies=settings.proxy_urls,
            enable_free_proxies=settings.use_free_proxies,
        )

    def _prepare_cookies_file(self) -> Optional[str]:
        if self.settings.cookies_file and Path(self.settings.cookies_file).is_file():
            return self.settings.cookies_file
        if self.settings.cookies_text:
            target = self.settings.download_dir / "cookies.txt"
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(self.settings.cookies_text, encoding="utf-8")
            return str(target)
        return None

    async def download(self, url: str, quality: str = "best") -> DownloadResult:
        """Download media from any supported URL using tiered fallback engines + auto-retry."""
        async with self._semaphore:
            work_dir = self.settings.download_dir / uuid.uuid4().hex[:12]
            work_dir.mkdir(parents=True, exist_ok=True)

            platform = detect_platform(url)
            errors: List[str] = []

            result = await self._run_pipeline(url, quality, work_dir, platform, errors)
            if result.success:
                return result

            # Automatic second-pass retry for transient API / proxy / network hiccups
            await asyncio.sleep(0.8)
            retry_res = await self._retry_platform_fallbacks(url, quality, work_dir, platform, errors)
            if retry_res.success:
                return retry_res

            shutil.rmtree(work_dir, ignore_errors=True)
            return DownloadResult(
                success=False,
                work_dir=None,
                error=" | ".join(errors) if errors else "No downloadable media found.",
            )

    async def _run_pipeline(
        self,
        url: str,
        quality: str,
        work_dir: Path,
        platform: Platform,
        errors: List[str],
    ) -> DownloadResult:
        # Tier 1: yt-dlp
        result = await self._try_ytdlp(url, quality, work_dir)
        if result.success:
            return result
        if result.error:
            errors.append(f"yt-dlp: {result.error}")

        # Tier 1b: YouTube alternate pipelines (Invidious proxy first for datacenter IPs, then android_vr & pytubefix)
        if platform == Platform.YOUTUBE:
            result = await self._try_invidious(url, quality, work_dir)
            if result.success:
                return result
            if result.error:
                errors.append(f"Invidious: {result.error}")

            result = await self._try_ytdlp(
                url, quality, work_dir, player_clients=["android_vr"]
            )
            if result.success:
                return result
            if result.error:
                errors.append(f"yt-dlp(android_vr): {result.error}")

            result = await self._try_pytubefix(url, quality, work_dir)
            if result.success:
                return result
            if result.error:
                errors.append(f"pytubefix: {result.error}")

        # Tier 2: Cobalt API
        result = await self._try_cobalt(url, quality, work_dir)
        if result.success:
            return result
        if result.error:
            errors.append(f"Cobalt: {result.error}")

        # Tier 3a: TikTok TikWM fallback
        if platform == Platform.TIKTOK:
            result = await self._try_tikwm(url, quality, work_dir)
            if result.success:
                return result
            if result.error:
                errors.append(f"TikWM: {result.error}")

        # Tier 3b: Instagram embed / mirror fallback (for datacenter IPs)
        if platform == Platform.INSTAGRAM and quality != "audio":
            result = await self._try_instagram_fallback(url, work_dir)
            if result.success:
                return result
            if result.error:
                errors.append(f"InstagramFallback: {result.error}")

        # Tier 3c: X / Twitter fxtwitter & vxtwitter API fallback
        if platform == Platform.TWITTER and quality != "audio":
            result = await self._try_twitter_fallback(url, work_dir)
            if result.success:
                return result
            if result.error:
                errors.append(f"TwitterFallback: {result.error}")

        # Tier 3d: Pinterest video or image fallback
        if platform == Platform.PINTEREST and quality != "audio":
            result = await self._try_pinterest_fallback(url, work_dir)
            if result.success:
                return result
            if result.error:
                errors.append(f"PinterestFallback: {result.error}")

        # Tier 3e: Generic OpenGraph video fallback (skip major platforms whose og:video is an HTML embed)
        if quality != "audio" and platform == Platform.GENERIC:
            result = await self._try_opengraph(url, work_dir)
            if result.success:
                return result
            if result.error:
                errors.append(f"OpenGraph: {result.error}")

        # Tier 4: Last-resort proxy retry (for datacenter IP blocks on YouTube/Instagram)
        if self.settings.proxy_urls or self.settings.use_free_proxies:
            result = await self._try_ytdlp_with_proxy(url, quality, work_dir)
            if result.success:
                return result
            if result.error:
                errors.append(f"Proxy: {result.error}")

        return DownloadResult(success=False, work_dir=work_dir)

    async def _retry_platform_fallbacks(
        self,
        url: str,
        quality: str,
        work_dir: Path,
        platform: Platform,
        errors: List[str],
    ) -> DownloadResult:
        """Second-pass automatic retry for transient upstream/proxy failures."""
        if platform == Platform.YOUTUBE:
            res = await self._try_invidious(url, quality, work_dir)
            if res.success:
                return res
            if quality == "best":
                res = await self._try_invidious(url, "360", work_dir)
                if res.success:
                    return res
        elif platform == Platform.TIKTOK:
            res = await self._try_tikwm(url, quality, work_dir)
            if res.success:
                return res
        elif platform == Platform.INSTAGRAM and quality != "audio":
            res = await self._try_instagram_fallback(url, work_dir)
            if res.success:
                return res
        elif platform == Platform.TWITTER and quality != "audio":
            res = await self._try_twitter_fallback(url, work_dir)
            if res.success:
                return res
        elif platform == Platform.PINTEREST and quality != "audio":
            res = await self._try_pinterest_fallback(url, work_dir)
            if res.success:
                return res

        if self.settings.use_free_proxies and not self.settings.proxy_urls:
            await self.proxy_pool.refresh()
            res = await self._try_ytdlp_with_proxy(url, quality, work_dir)
            if res.success:
                return res
            if res.error:
                errors.append(f"RetryProxy: {res.error}")

        return DownloadResult(success=False, work_dir=work_dir)

    def _build_ytdlp_format(self, quality: str) -> str:
        max_mb = max(5, self.settings.max_file_size_mb - 1)
        if quality == "audio":
            return f"bestaudio[filesize<{max_mb}M]/bestaudio/best"
        if quality in {"720", "480", "360"}:
            return (
                f"bestvideo[height<={quality}][vcodec^=avc1][filesize<{max_mb}M]+bestaudio[ext=m4a][filesize<12M]/"
                f"bestvideo[height<={quality}][filesize<{max_mb}M]+bestaudio[filesize<12M]/"
                f"best[height<={quality}][ext=mp4][filesize<{max_mb}M]/"
                f"best[height<={quality}][filesize<{max_mb}M]/"
                f"best[height<={quality}][filesize_approx<{max_mb}M]/"
                f"best[height<={quality}]/best"
            )
        return (
            f"bestvideo[height<=1080][vcodec^=avc1][filesize<{max_mb}M]+bestaudio[ext=m4a][filesize<12M]/"
            f"bestvideo[filesize<{max_mb}M]+bestaudio[filesize<12M]/"
            f"best[ext=mp4][filesize<{max_mb}M]/"
            f"best[filesize<{max_mb}M]/"
            f"best[filesize_approx<{max_mb}M]/"
            f"best[height<=720]/best"
        )

    def _run_ytdlp_sync(
        self,
        url: str,
        quality: str,
        work_dir: Path,
        proxy_url: Optional[str] = None,
        player_clients: Optional[List[str]] = None,
    ) -> DownloadResult:
        outtmpl = str(work_dir / "%(title).60s_%(id)s.%(ext)s")
        is_audio = quality == "audio"

        ydl_opts: Dict[str, Any] = {
            "format": self._build_ytdlp_format(quality),
            "outtmpl": outtmpl,
            "noplaylist": True,
            "quiet": True,
            "no_warnings": True,
            "retries": 1,
            "fragment_retries": 2,
            "concurrent_fragment_downloads": 8,
            "socket_timeout": 10 if proxy_url else 12,
            "http_headers": {"User-Agent": DEFAULT_USER_AGENT},
        }
        if not proxy_url:
            ydl_opts["remote_components"] = ["ejs:github"]

        if player_clients:
            ydl_opts["extractor_args"] = {"youtube": {"player_client": player_clients}}

        effective_proxy = proxy_url or (self.settings.proxy_urls[0] if self.settings.proxy_urls else None)
        if effective_proxy:
            ydl_opts["proxy"] = effective_proxy

        js_runtimes: Dict[str, Dict[str, str]] = {}
        deno_path = shutil.which("deno")
        node_path = shutil.which("node")
        if deno_path:
            js_runtimes["deno"] = {"path": deno_path}
        if node_path:
            js_runtimes["node"] = {"path": node_path}
        if js_runtimes:
            ydl_opts["js_runtimes"] = js_runtimes

        if self._cookies_path:
            ydl_opts["cookiefile"] = self._cookies_path

        if is_audio:
            ydl_opts["postprocessors"] = [
                {
                    "key": "FFmpegExtractAudio",
                    "preferredcodec": "mp3",
                    "preferredquality": "192",
                }
            ]
        else:
            ydl_opts["merge_output_format"] = "mp4"

        try:
            with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                info = ydl.extract_info(url, download=True)
                if not info:
                    return DownloadResult(success=False, work_dir=work_dir, error="Empty metadata")

                if "entries" in info and info["entries"]:
                    info = info["entries"][0]

                title = sanitize_filename(info.get("title") or "Media")
                duration = info.get("duration")
                width = info.get("width")
                height = info.get("height")
                file_path = self._find_downloaded_file(work_dir, ydl.prepare_filename(info), is_audio)

                if not file_path or not file_path.exists():
                    return DownloadResult(
                        success=False,
                        work_dir=work_dir,
                        error="Downloaded file not found on disk",
                    )

                file_size = file_path.stat().st_size
                if file_size > self.settings.max_file_size_bytes and not is_audio:
                    compressed = self._compress_video_if_possible(file_path, work_dir)
                    if compressed and compressed.stat().st_size <= self.settings.max_file_size_bytes:
                        file_path = compressed
                        file_size = file_path.stat().st_size
                        width, height, duration = self._probe_video_metadata(file_path, width, height, duration)
                    else:
                        return DownloadResult(
                            success=False,
                            work_dir=work_dir,
                            error=(
                                f"File size ({format_bytes(file_size)}) exceeds Telegram's "
                                f"{self.settings.max_file_size_mb} MB limit. Try /quality 480 or 360."
                            ),
                        )

                if not is_audio and (not width or not height):
                    width, height, duration = self._probe_video_metadata(file_path, width, height, duration)

                if file_size > self.settings.max_file_size_bytes:
                    return DownloadResult(
                        success=False,
                        work_dir=work_dir,
                        error=f"File exceeds {self.settings.max_file_size_mb} MB limit.",
                    )

                return DownloadResult(
                    success=True,
                    file_path=file_path,
                    work_dir=work_dir,
                    media_type="audio" if is_audio else "video",
                    title=title,
                    engine="yt-dlp",
                    file_size=file_size,
                    duration=int(duration) if duration else None,
                    width=int(width) if width else None,
                    height=int(height) if height else None,
                )
        except Exception as exc:
            logger.debug("yt-dlp failed for %s: %s", url, exc)
            return DownloadResult(success=False, work_dir=work_dir, error=str(exc))

    async def _try_ytdlp(
        self,
        url: str,
        quality: str,
        work_dir: Path,
        proxy_url: Optional[str] = None,
        player_clients: Optional[List[str]] = None,
    ) -> DownloadResult:
        return await asyncio.to_thread(
            self._run_ytdlp_sync, url, quality, work_dir, proxy_url, player_clients
        )

    def _run_pytubefix_sync(self, url: str, quality: str, work_dir: Path) -> DownloadResult:
        try:
            from pytubefix import YouTube
        except ImportError:
            return DownloadResult(success=False, work_dir=work_dir, error="pytubefix not installed")

        is_audio = quality == "audio"
        max_bytes = self.settings.max_file_size_bytes

        for client in ("ANDROID_VR", "IOS"):
            try:
                yt = YouTube(url, client=client)
                title = sanitize_filename(yt.title or "YouTube Video")

                if is_audio:
                    audio_stream = yt.streams.get_audio_only()
                    if not audio_stream:
                        continue
                    out_file = Path(audio_stream.download(output_path=str(work_dir), filename="ptf_audio"))
                    if out_file.stat().st_size > max_bytes:
                        continue
                    mp3_path = work_dir / f"ptf_{uuid.uuid4().hex[:8]}.mp3"
                    if shutil.which("ffmpeg"):
                        proc = subprocess.run(
                            ["ffmpeg", "-y", "-i", str(out_file), "-vn", "-ab", "192k", str(mp3_path)],
                            stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL,
                            timeout=45,
                            check=False,
                        )
                        if proc.returncode == 0 and mp3_path.exists():
                            out_file = mp3_path
                    return DownloadResult(
                        success=True,
                        file_path=out_file,
                        work_dir=work_dir,
                        media_type="audio",
                        title=title,
                        engine="pytubefix",
                        file_size=out_file.stat().st_size,
                        duration=yt.length,
                    )

                # Try adaptive video + audio first for HD quality, then progressive
                max_h = int(quality) if quality in {"720", "480", "360"} else 720
                v_streams = (
                    yt.streams.filter(adaptive=True, file_extension="mp4", only_video=True)
                    .order_by("resolution")
                    .desc()
                )
                selected_v = None
                for vs in v_streams:
                    res_num = int((vs.resolution or "0p").rstrip("p") or 0)
                    if res_num <= max_h and (vs.filesize or 0) < max_bytes - 4 * 1024 * 1024:
                        selected_v = vs
                        break

                a_stream = yt.streams.get_audio_only()
                if selected_v and a_stream and shutil.which("ffmpeg"):
                    v_path = Path(selected_v.download(output_path=str(work_dir), filename="ptf_v.mp4"))
                    a_path = Path(a_stream.download(output_path=str(work_dir), filename="ptf_a.m4a"))
                    merged = work_dir / f"ptf_{uuid.uuid4().hex[:8]}.mp4"
                    proc = subprocess.run(
                        [
                            "ffmpeg", "-y", "-i", str(v_path), "-i", str(a_path),
                            "-c:v", "copy", "-c:a", "aac", "-movflags", "+faststart", str(merged),
                        ],
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        timeout=60,
                        check=False,
                    )
                    if proc.returncode == 0 and merged.exists() and merged.stat().st_size <= max_bytes:
                        w, h, d = self._probe_video_metadata(merged, None, None, yt.length)
                        return DownloadResult(
                            success=True,
                            file_path=merged,
                            work_dir=work_dir,
                            media_type="video",
                            title=title,
                            engine="pytubefix",
                            file_size=merged.stat().st_size,
                            duration=d,
                            width=w,
                            height=h,
                        )

                prog = (
                    yt.streams.filter(progressive=True, file_extension="mp4")
                    .order_by("resolution")
                    .desc()
                    .first()
                )
                if prog and (prog.filesize or 0) <= max_bytes:
                    out_file = Path(prog.download(output_path=str(work_dir), filename=f"ptf_{uuid.uuid4().hex[:8]}.mp4"))
                    if out_file.exists() and out_file.stat().st_size <= max_bytes:
                        w, h, d = self._probe_video_metadata(out_file, None, None, yt.length)
                        return DownloadResult(
                            success=True,
                            file_path=out_file,
                            work_dir=work_dir,
                            media_type="video",
                            title=title,
                            engine="pytubefix",
                            file_size=out_file.stat().st_size,
                            duration=d,
                            width=w,
                            height=h,
                        )
            except Exception as exc:
                logger.debug("pytubefix client %s failed: %s", client, exc)

        return DownloadResult(success=False, work_dir=work_dir, error="pytubefix failed")

    async def _try_pytubefix(self, url: str, quality: str, work_dir: Path) -> DownloadResult:
        try:
            return await asyncio.wait_for(
                asyncio.to_thread(self._run_pytubefix_sync, url, quality, work_dir),
                timeout=18,
            )
        except asyncio.TimeoutError:
            return DownloadResult(success=False, work_dir=work_dir, error="pytubefix timed out")

    @staticmethod
    def _extract_youtube_id(url: str) -> Optional[str]:
        patterns = [
            r"(?:v=|/shorts/|/embed/|youtu\.be/)([A-Za-z0-9_-]{11})",
        ]
        for pattern in patterns:
            m = re.search(pattern, url)
            if m:
                return m.group(1)
        return None

    @staticmethod
    def _parse_height_from_label(label: Optional[str]) -> int:
        if not label:
            return 0
        m = re.match(r"(\d+)", str(label))
        return int(m.group(1)) if m else 0

    async def _try_invidious(self, url: str, quality: str, work_dir: Path) -> DownloadResult:
        """Fetch YouTube streams via healthy public Invidious API instances with ?local=true proxy."""
        video_id = self._extract_youtube_id(url)
        if not video_id:
            return DownloadResult(success=False, work_dir=work_dir, error="Could not parse YouTube ID")

        instances = ["https://yt.chocolatemoo53.com"]
        timeout = aiohttp.ClientTimeout(total=120, sock_connect=10, sock_read=25)
        async with aiohttp.ClientSession(timeout=timeout, headers={"User-Agent": DEFAULT_USER_AGENT}) as session:
            try:
                async with session.get(
                    "https://api.invidious.io/instances.json?sort_by=health",
                    timeout=aiohttp.ClientTimeout(total=4),
                ) as resp:
                    if resp.status == 200:
                        data = await resp.json(content_type=None)
                        for item in data[:8]:
                            if isinstance(item, list) and len(item) >= 2 and isinstance(item[1], dict):
                                uri = (item[1].get("uri") or "").rstrip("/")
                                if item[1].get("api") and uri.startswith("https://") and uri not in instances:
                                    instances.append(uri)
            except Exception:
                pass

            is_audio = quality == "audio"
            max_h = int(quality) if quality in {"720", "480", "360"} else 720
            max_bytes = self.settings.max_file_size_bytes

            # Try direct Invidious instances first, then proxy-routed primary instance if blocked
            attempts: List[tuple[str, Optional[str]]] = [(b, None) for b in instances[:4]]
            for p_url in (await self.proxy_pool.get_proxies(limit=2)):
                attempts.append((instances[0], p_url))

            for base, proxy_url in attempts:
                try:
                    async with session.get(
                        f"{base}/api/v1/videos/{video_id}?local=true",
                        proxy=proxy_url,
                        timeout=aiohttp.ClientTimeout(total=15),
                    ) as resp:
                        if resp.status != 200:
                            continue
                        info = await resp.json(content_type=None)
                        title = sanitize_filename(info.get("title") or "YouTube Video")
                        length_sec = info.get("lengthSeconds")

                        auds = [
                            f for f in info.get("adaptiveFormats", [])
                            if str(f.get("type", "")).startswith("audio/mp4") and f.get("url")
                        ] or [
                            f for f in info.get("adaptiveFormats", [])
                            if str(f.get("type", "")).startswith("audio/") and f.get("url")
                        ]
                        auds.sort(key=lambda f: int(f.get("bitrate") or 0), reverse=True)

                        if is_audio:
                            if not auds:
                                continue
                            target = work_dir / f"inv_{video_id}.m4a"
                            size = await self._stream_to_file(session, auds[0]["url"], target, proxy_url=proxy_url)
                            if size is not None:
                                mp3_path = work_dir / f"inv_{video_id}.mp3"
                                if shutil.which("ffmpeg"):
                                    proc = subprocess.run(
                                        ["ffmpeg", "-y", "-i", str(target), "-vn", "-ab", "192k", str(mp3_path)],
                                        stdout=subprocess.DEVNULL,
                                        stderr=subprocess.DEVNULL,
                                        timeout=45,
                                        check=False,
                                    )
                                    if proc.returncode == 0 and mp3_path.exists():
                                        target = mp3_path
                                        size = target.stat().st_size
                                return DownloadResult(
                                    success=True,
                                    file_path=target,
                                    work_dir=work_dir,
                                    media_type="audio",
                                    title=title,
                                    engine="invidious",
                                    file_size=size,
                                    duration=length_sec,
                                )
                            continue

                        # Adaptive H.264 video + audio muxing (preferred: picks exact quality under 49MB)
                        vids = [
                            f for f in info.get("adaptiveFormats", [])
                            if str(f.get("type", "")).startswith("video/mp4") and f.get("url")
                        ]
                        # Sort: H.264 (avc1) first, then highest resolution <= max_h
                        vids.sort(
                            key=lambda f: (
                                1 if "avc1" in str(f.get("type", "")) else 0,
                                self._parse_height_from_label(f.get("qualityLabel")),
                            ),
                            reverse=True,
                        )

                        # Try up to 2 matching video formats (e.g. 720p, then lower res if 720p fails)
                        video_candidates = []
                        chosen_a = auds[0] if auds else None
                        aud_size = int(chosen_a.get("clen") or 0) if chosen_a else 0
                        for vf in vids:
                            h_val = self._parse_height_from_label(vf.get("qualityLabel"))
                            v_clen = int(vf.get("clen") or 0)
                            if (h_val == 0 or h_val <= max_h) and (v_clen == 0 or v_clen + aud_size <= max_bytes):
                                video_candidates.append(vf)
                                if len(video_candidates) >= 2:
                                    break

                        if chosen_a and shutil.which("ffmpeg"):
                            for chosen_v in video_candidates:
                                v_path = work_dir / "inv_v.mp4"
                                a_path = work_dir / "inv_a.m4a"
                                v_sz, a_sz = await asyncio.gather(
                                    self._stream_to_file(session, chosen_v["url"], v_path, proxy_url=proxy_url),
                                    self._stream_to_file(session, chosen_a["url"], a_path, proxy_url=proxy_url),
                                )
                                if v_sz and a_sz:
                                    merged = work_dir / f"inv_{video_id}.mp4"
                                    proc = subprocess.run(
                                        [
                                            "ffmpeg", "-y", "-i", str(v_path), "-i", str(a_path),
                                            "-c:v", "copy", "-c:a", "copy", "-movflags", "+faststart", str(merged),
                                        ],
                                        stdout=subprocess.DEVNULL,
                                        stderr=subprocess.DEVNULL,
                                        timeout=60,
                                        check=False,
                                    )
                                    if proc.returncode == 0 and merged.exists() and merged.stat().st_size <= max_bytes:
                                        w, h, d = self._probe_video_metadata(merged, None, None, length_sec)
                                        return DownloadResult(
                                            success=True,
                                            file_path=merged,
                                            work_dir=work_dir,
                                            media_type="video",
                                            title=title,
                                            engine="invidious",
                                            file_size=merged.stat().st_size,
                                            duration=d,
                                            width=w,
                                            height=h,
                                        )

                        prog = [f for f in info.get("formatStreams", []) if f.get("url")]
                        if prog:
                            target = work_dir / f"inv_{video_id}.mp4"
                            size = await self._stream_to_file(session, prog[0]["url"], target, proxy_url=proxy_url)
                            if size is not None:
                                w, h, d = self._probe_video_metadata(target, None, None, length_sec)
                                return DownloadResult(
                                    success=True,
                                    file_path=target,
                                    work_dir=work_dir,
                                    media_type="video",
                                    title=title,
                                    engine="invidious",
                                    file_size=size,
                                    duration=d,
                                    width=w,
                                    height=h,
                                )

                        # Direct progressive itag=18 fallback on Invidious
                        latest_url = f"{base}/latest_version?id={video_id}&itag=18&local=true"
                        target = work_dir / f"inv_{video_id}_18.mp4"
                        size = await self._stream_to_file(session, latest_url, target, proxy_url=proxy_url)
                        if size is not None:
                            w, h, d = self._probe_video_metadata(target, None, None, length_sec)
                            return DownloadResult(
                                success=True,
                                file_path=target,
                                work_dir=work_dir,
                                media_type="video",
                                title=title,
                                engine="invidious",
                                file_size=size,
                                duration=d,
                                width=w,
                                height=h,
                            )
                except Exception as exc:
                    logger.debug("Invidious instance %s failed: %s", base, exc)

        return DownloadResult(success=False, work_dir=work_dir, error="Invidious instances unavailable")

    async def _try_ytdlp_with_proxy(self, url: str, quality: str, work_dir: Path) -> DownloadResult:
        """Retry yt-dlp through pre-verified fast proxies as a last resort."""
        proxies = await self.proxy_pool.get_proxies(limit=4)
        for proxy_url in proxies:
            res = await self._try_ytdlp(url, quality, work_dir, proxy_url=proxy_url)
            if res.success:
                res.engine = "yt-dlp-proxy"
                return res
            self.proxy_pool.invalidate(proxy_url)
        return DownloadResult(success=False, work_dir=work_dir, error="No working proxy succeeded")

    @staticmethod
    def _find_downloaded_file(work_dir: Path, prepared: str, is_audio: bool) -> Optional[Path]:
        prepared_path = Path(prepared)
        if is_audio:
            mp3_candidate = prepared_path.with_suffix(".mp3")
            if mp3_candidate.exists():
                return mp3_candidate
        if prepared_path.exists():
            return prepared_path
        mp4_candidate = prepared_path.with_suffix(".mp4")
        if mp4_candidate.exists():
            return mp4_candidate
        files = [p for p in work_dir.iterdir() if p.is_file() and not p.name.endswith(".part")]
        if files:
            return max(files, key=lambda p: p.stat().st_size)
        return None

    @staticmethod
    def _probe_video_metadata(
        file_path: Path,
        width: Optional[Any],
        height: Optional[Any],
        duration: Optional[Any],
    ) -> tuple[Optional[int], Optional[int], Optional[int]]:
        """Read width, height, and duration from a video file using ffprobe if available."""
        if not shutil.which("ffprobe"):
            return (
                int(width) if width else None,
                int(height) if height else None,
                int(duration) if duration else None,
            )
        cmd = [
            "ffprobe",
            "-v",
            "error",
            "-select_streams",
            "v:0",
            "-show_entries",
            "stream=width,height:format=duration",
            "-of",
            "default=noprint_wrappers=1",
            str(file_path),
        ]
        try:
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=15, check=False)
            if proc.returncode == 0:
                parsed: Dict[str, str] = {}
                for line in proc.stdout.splitlines():
                    if "=" in line:
                        k, v = line.split("=", 1)
                        parsed[k.strip()] = v.strip()
                if parsed.get("width", "").isdigit():
                    width = int(parsed["width"])
                if parsed.get("height", "").isdigit():
                    height = int(parsed["height"])
                if parsed.get("duration") and parsed["duration"] != "N/A":
                    try:
                        duration = int(float(parsed["duration"]))
                    except ValueError:
                        pass
        except Exception as exc:
            logger.debug("ffprobe failed: %s", exc)
        return (
            int(width) if width else None,
            int(height) if height else None,
            int(duration) if duration else None,
        )

    def _compress_video_if_possible(self, input_path: Path, work_dir: Path) -> Optional[Path]:
        """Compress video using ffmpeg to fit under Telegram's 50MB limit."""
        if not shutil.which("ffmpeg"):
            return None
        output_path = work_dir / f"compressed_{input_path.stem}.mp4"
        cmd = [
            "ffmpeg",
            "-y",
            "-i",
            str(input_path),
            "-vf",
            "scale='min(854,iw)':-2,setsar=1",
            "-c:v",
            "libx264",
            "-preset",
            "veryfast",
            "-crf",
            "28",
            "-c:a",
            "aac",
            "-b:a",
            "96k",
            "-movflags",
            "+faststart",
            str(output_path),
        ]
        try:
            proc = subprocess.run(
                cmd,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=90,
                check=False,
            )
            if proc.returncode == 0 and output_path.exists():
                return output_path
        except Exception as exc:
            logger.debug("ffmpeg compression failed: %s", exc)
        return None

    async def _try_cobalt(self, url: str, quality: str, work_dir: Path) -> DownloadResult:
        """Fallback to Cobalt API instances."""
        if not self.settings.cobalt_api_urls:
            return DownloadResult(success=False, work_dir=work_dir, error="No Cobalt instances configured")

        is_audio = quality == "audio"
        payload: Dict[str, Any] = {
            "url": url,
            "videoQuality": quality if quality in {"720", "480", "360"} else "720",
            "downloadMode": "audio" if is_audio else "auto",
            "filenameStyle": "basic",
        }
        headers = {
            "Accept": "application/json",
            "Content-Type": "application/json",
            "User-Agent": DEFAULT_USER_AGENT,
        }

        timeout = aiohttp.ClientTimeout(total=30)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            for base_url in self.settings.cobalt_api_urls:
                try:
                    async with session.post(f"{base_url}/", json=payload, headers=headers) as resp:
                        if resp.status != 200:
                            continue
                        data = await resp.json(content_type=None)
                        status = data.get("status")
                        media_url: Optional[str] = None

                        if status in {"stream", "redirect", "tunnel", "success"}:
                            media_url = data.get("url")
                        elif status == "picker" and data.get("picker"):
                            first = data["picker"][0]
                            media_url = first.get("url")

                        if not media_url:
                            continue

                        ext = "mp3" if is_audio else "mp4"
                        target_path = work_dir / f"cobalt_{uuid.uuid4().hex[:8]}.{ext}"
                        size = await self._stream_to_file(session, media_url, target_path)
                        if size is not None:
                            return DownloadResult(
                                success=True,
                                file_path=target_path,
                                work_dir=work_dir,
                                media_type="audio" if is_audio else "video",
                                title=sanitize_filename(data.get("filename") or "Media"),
                                engine="cobalt",
                                file_size=size,
                                direct_url=media_url,
                            )
                except Exception as exc:
                    logger.debug("Cobalt instance %s failed: %s", base_url, exc)

        return DownloadResult(success=False, work_dir=work_dir, error="Cobalt instances unavailable")

    async def _try_tikwm(self, url: str, quality: str, work_dir: Path) -> DownloadResult:
        """Fallback for TikTok using TikWM API (no watermark)."""
        is_audio = quality == "audio"
        timeout = aiohttp.ClientTimeout(total=25)
        try:
            async with aiohttp.ClientSession(timeout=timeout) as session:
                async with session.get(
                    "https://www.tikwm.com/api/",
                    params={"url": url, "hd": "1"},
                    headers={"User-Agent": DEFAULT_USER_AGENT},
                ) as resp:
                    if resp.status != 200:
                        return DownloadResult(success=False, work_dir=work_dir, error=f"HTTP {resp.status}")
                    payload = await resp.json(content_type=None)
                    if payload.get("code") != 0 or not payload.get("data"):
                        return DownloadResult(
                            success=False,
                            work_dir=work_dir,
                            error=payload.get("msg", "TikWM returned no data"),
                        )

                    data = payload["data"]
                    images = data.get("images") or []
                    if images and not is_audio:
                        downloaded_paths: List[Path] = []
                        total_size = 0
                        for idx, img_url in enumerate(images[:10]):
                            img_path = work_dir / f"tikwm_img_{idx}_{uuid.uuid4().hex[:6]}.jpg"
                            size = await self._stream_to_file(session, img_url, img_path, allow_images=True)
                            if size is not None:
                                downloaded_paths.append(img_path)
                                total_size += size
                        if downloaded_paths:
                            return DownloadResult(
                                success=True,
                                file_path=downloaded_paths[0],
                                extra_files=downloaded_paths,
                                work_dir=work_dir,
                                media_type="photo" if len(downloaded_paths) == 1 else "photos",
                                title=sanitize_filename(data.get("title") or "TikTok Photos"),
                                engine="tikwm",
                                file_size=total_size,
                            )

                    media_url = (
                        data.get("music")
                        if is_audio
                        else (data.get("hdplay") or data.get("play"))
                    )
                    if not media_url:
                        return DownloadResult(success=False, work_dir=work_dir, error="No media URL in TikWM")

                    ext = "mp3" if is_audio else "mp4"
                    target_path = work_dir / f"tikwm_{uuid.uuid4().hex[:8]}.{ext}"
                    size = await self._stream_to_file(session, media_url, target_path)
                    if size is None:
                        return DownloadResult(
                            success=False,
                            work_dir=work_dir,
                            error="TikWM file exceeded size limit or failed to download",
                        )

                    w, h, d = self._probe_video_metadata(target_path, None, None, data.get("duration"))
                    return DownloadResult(
                        success=True,
                        file_path=target_path,
                        work_dir=work_dir,
                        media_type="audio" if is_audio else "video",
                        title=sanitize_filename(data.get("title") or "TikTok Video"),
                        engine="tikwm",
                        file_size=size,
                        duration=d,
                        width=w,
                        height=h,
                        direct_url=media_url,
                    )
        except Exception as exc:
            return DownloadResult(success=False, work_dir=work_dir, error=str(exc))

    async def _try_instagram_fallback(self, url: str, work_dir: Path) -> DownloadResult:
        """Fallback for Instagram Reels/Posts on datacenter IPs via InstaFix & embed endpoints."""
        match = re.search(r"instagram\.com/(?:reel|reels|p|tv)/([A-Za-z0-9_-]+)", url)
        if not match:
            return DownloadResult(success=False, work_dir=work_dir, error="Unrecognized Instagram URL")
        shortcode = match.group(1)

        candidates = [
            f"https://www.uuinstagram.com/reel/{shortcode}/",
            f"https://www.uuinstagram.com/p/{shortcode}/",
            f"https://www.kkinstagram.com/reel/{shortcode}/",
            f"https://www.instagram.com/reel/{shortcode}/embed/captioned/",
            f"https://www.instagram.com/p/{shortcode}/embed/captioned/",
        ]
        timeout = aiohttp.ClientTimeout(total=15)
        headers = {"User-Agent": BOT_CRAWLER_UA}

        async with aiohttp.ClientSession(timeout=timeout, headers=headers) as session:
            for candidate in candidates:
                try:
                    async with session.get(candidate, allow_redirects=True) as resp:
                        if resp.status != 200:
                            continue
                        content_type = resp.headers.get("Content-Type", "").lower()
                        if content_type.startswith("video/"):
                            target_path = work_dir / f"ig_{shortcode}.mp4"
                            size = await self._stream_response_to_file(resp, target_path)
                            if size is not None:
                                w, h, d = self._probe_video_metadata(target_path, None, None, None)
                                return DownloadResult(
                                    success=True,
                                    file_path=target_path,
                                    work_dir=work_dir,
                                    media_type="video",
                                    title="Instagram Video",
                                    engine="instagram-mirror",
                                    file_size=size,
                                    duration=d,
                                    width=w,
                                    height=h,
                                )
                            continue

                        page_html = await resp.text(errors="ignore")
                        raw_video_url = self._extract_instagram_video_url(page_html)
                        if not raw_video_url:
                            continue
                        video_url = urljoin(str(resp.url), raw_video_url)
                        target_path = work_dir / f"ig_{shortcode}.mp4"
                        size = await self._stream_to_file(session, video_url, target_path)
                        if size is not None:
                            w, h, d = self._probe_video_metadata(target_path, None, None, None)
                            return DownloadResult(
                                success=True,
                                file_path=target_path,
                                work_dir=work_dir,
                                media_type="video",
                                title="Instagram Video",
                                engine="instagram-mirror",
                                file_size=size,
                                duration=d,
                                width=w,
                                height=h,
                            )
                except Exception as exc:
                    logger.debug("Instagram fallback %s failed: %s", candidate, exc)

        return DownloadResult(success=False, work_dir=work_dir, error="Instagram fallbacks unavailable")

    @staticmethod
    def _extract_instagram_video_url(page_html: str) -> Optional[str]:
        patterns = [
            r'"video_url"\s*:\s*"([^"]+)"',
            r'<meta[^>]+(?:property|name)=["\']og:video:secure_url["\'][^>]+content=["\']([^"\']+)["\']',
            r'<meta[^>]+(?:property|name)=["\']og:video["\'][^>]+content=["\']([^"\']+)["\']',
            r'<meta[^>]+(?:property|name)=["\']twitter:player:stream["\'][^>]+content=["\']([^"\']+)["\']',
        ]
        for pattern in patterns:
            match = re.search(pattern, page_html, re.IGNORECASE)
            if match:
                raw = match.group(1).replace("\\u0026", "&").replace("\\/", "/")
                raw = html.unescape(raw).strip()
                if raw.startswith(("http", "/")):
                    return raw
        return None

    async def _try_twitter_fallback(self, url: str, work_dir: Path) -> DownloadResult:
        """Fallback for X / Twitter posts via d.fxtwitter, fxtwitter, & vxtwitter APIs."""
        match = re.search(r"(?:twitter\.com|x\.com)/([^/]+/status/\d+)", url)
        if not match:
            return DownloadResult(success=False, work_dir=work_dir, error="Unrecognized X/Twitter URL")
        status_path = match.group(1)

        timeout = aiohttp.ClientTimeout(total=15)
        headers = {"User-Agent": BOT_CRAWLER_UA}
        async with aiohttp.ClientSession(timeout=timeout, headers=headers) as session:
            # Fast path 1: direct MP4 redirect via d.fxtwitter.com
            try:
                async with session.get(f"https://d.fxtwitter.com/{status_path}", allow_redirects=True) as resp:
                    ct = resp.headers.get("Content-Type", "").lower()
                    if resp.status == 200 and ct.startswith("video/"):
                        target = work_dir / f"x_{uuid.uuid4().hex[:8]}.mp4"
                        size = await self._stream_response_to_file(resp, target)
                        if size is not None:
                            w, h, d = self._probe_video_metadata(target, None, None, None)
                            return DownloadResult(
                                success=True,
                                file_path=target,
                                work_dir=work_dir,
                                media_type="video",
                                title="X Video",
                                engine="fxtwitter",
                                file_size=size,
                                duration=d,
                                width=w,
                                height=h,
                            )
            except Exception as exc:
                logger.debug("d.fxtwitter failed: %s", exc)

            # Fast path 2: JSON APIs (fxtwitter & vxtwitter)
            for api_base in ("https://api.fxtwitter.com", "https://api.vxtwitter.com"):
                try:
                    async with session.get(f"{api_base}/{status_path}") as resp:
                        if resp.status != 200:
                            continue
                        data = await resp.json(content_type=None)
                        tweet = data.get("tweet") or data
                        title = sanitize_filename(tweet.get("text") or "X Post")

                        video_urls: List[str] = []
                        media = tweet.get("media") or {}
                        for v in media.get("videos") or []:
                            if v.get("url"):
                                video_urls.append(v["url"])
                        for m_ext in tweet.get("media_extended") or []:
                            if m_ext.get("type") in {"video", "gif"} and m_ext.get("url"):
                                video_urls.append(m_ext["url"])
                        for u in tweet.get("mediaURLs") or []:
                            if ".mp4" in str(u):
                                video_urls.append(u)

                        for v_url in video_urls:
                            target = work_dir / f"x_{uuid.uuid4().hex[:8]}.mp4"
                            size = await self._stream_to_file(session, v_url, target)
                            if size is not None:
                                w, h, d = self._probe_video_metadata(target, None, None, None)
                                return DownloadResult(
                                    success=True,
                                    file_path=target,
                                    work_dir=work_dir,
                                    media_type="video",
                                    title=title,
                                    engine="fxtwitter",
                                    file_size=size,
                                    duration=d,
                                    width=w,
                                    height=h,
                                )

                        photo_urls: List[str] = []
                        for p in media.get("photos") or []:
                            if p.get("url"):
                                photo_urls.append(p["url"])
                        for m_ext in tweet.get("media_extended") or []:
                            if m_ext.get("type") == "image" and m_ext.get("url"):
                                photo_urls.append(m_ext["url"])

                        if photo_urls:
                            paths: List[Path] = []
                            total = 0
                            for idx, p_url in enumerate(photo_urls[:10]):
                                target = work_dir / f"x_img_{idx}.jpg"
                                sz = await self._stream_to_file(session, p_url, target, allow_images=True)
                                if sz:
                                    paths.append(target)
                                    total += sz
                            if paths:
                                return DownloadResult(
                                    success=True,
                                    file_path=paths[0],
                                    extra_files=paths,
                                    work_dir=work_dir,
                                    media_type="photo" if len(paths) == 1 else "photos",
                                    title=title,
                                    engine="fxtwitter",
                                    file_size=total,
                                )
                except Exception as exc:
                    logger.debug("Twitter fallback %s failed: %s", api_base, exc)

        return DownloadResult(success=False, work_dir=work_dir, error="No media found in X/Twitter post")

    async def _try_pinterest_fallback(self, url: str, work_dir: Path) -> DownloadResult:
        """Fallback for Pinterest pins (supports both video pins and image pins)."""
        timeout = aiohttp.ClientTimeout(total=20)
        headers = {"User-Agent": DEFAULT_USER_AGENT}
        # Known Pinterest UI/CSS icon hashes that must never be treated as pin content
        blocked_hashes = {
            "d53b014d86a6b6761bf649a0ed813c2b",
            "31e8455b6b965b1b93b35c0b4466f836",
        }
        try:
            async with aiohttp.ClientSession(timeout=timeout, headers=headers) as session:
                async with session.get(url, allow_redirects=True) as resp:
                    if resp.status != 200:
                        return DownloadResult(success=False, work_dir=work_dir, error=f"HTTP {resp.status}")
                    final_url = str(resp.url)
                    if "show_error=true" in final_url or "/pin/" not in final_url:
                        return DownloadResult(
                            success=False,
                            work_dir=work_dir,
                            error="Pinterest pin not found or expired",
                        )

                    page_html = await resp.text(errors="ignore")
                    title_match = re.search(
                        r'<meta[^>]+(?:property|name)=["\']og:title["\'][^>]+content=["\']([^"\']+)["\']',
                        page_html,
                        re.IGNORECASE,
                    )
                    title = sanitize_filename(html.unescape(title_match.group(1))) if title_match else "Pinterest Pin"

                    # 1. Check for Pinterest MP4 video stream
                    video_match = re.search(
                        r'(https://v[0-9]*\.pinimg\.com/videos/[^"\'\s<>]+\.mp4)',
                        page_html,
                        re.IGNORECASE,
                    )
                    if video_match:
                        video_url = html.unescape(video_match.group(1))
                        target_path = work_dir / f"pin_{uuid.uuid4().hex[:8]}.mp4"
                        size = await self._stream_to_file(session, video_url, target_path)
                        if size is not None:
                            w, h, d = self._probe_video_metadata(target_path, None, None, None)
                            return DownloadResult(
                                success=True,
                                file_path=target_path,
                                work_dir=work_dir,
                                media_type="video",
                                title=title,
                                engine="pinterest",
                                file_size=size,
                                duration=d,
                                width=w,
                                height=h,
                                direct_url=video_url,
                            )

                    # 2. Fall back to high-res image pin from embedded JSON first, then og:image
                    img_patterns = [
                        r'"orig"\s*:\s*\{[^}]*"url"\s*:\s*"(https://i\.pinimg\.com/[^"]+)"',
                        r'"736x"\s*:\s*\{[^}]*"url"\s*:\s*"(https://i\.pinimg\.com/[^"]+)"',
                        r'(https://i\.pinimg\.com/originals/[0-9a-f]{2}/[0-9a-f]{2}/[0-9a-f]{2}/[0-9a-f]+\.(?:jpg|jpeg|png|webp))',
                        r'<meta[^>]+(?:property|name)=["\']og:image["\'][^>]+content=["\']([^"\']+)["\']',
                    ]
                    for pattern in img_patterns:
                        for match in re.finditer(pattern, page_html, re.IGNORECASE):
                            img_url = html.unescape(match.group(1).strip())
                            if any(bh in img_url for bh in blocked_hashes):
                                continue
                            ext = "png" if ".png" in img_url.lower() else "jpg"
                            target_path = work_dir / f"pin_{uuid.uuid4().hex[:8]}.{ext}"
                            size = await self._stream_to_file(session, img_url, target_path, allow_images=True)
                            if size is not None:
                                return DownloadResult(
                                    success=True,
                                    file_path=target_path,
                                    extra_files=[target_path],
                                    work_dir=work_dir,
                                    media_type="photo",
                                    title=title,
                                    engine="pinterest",
                                    file_size=size,
                                    direct_url=img_url,
                                )

                    return DownloadResult(success=False, work_dir=work_dir, error="No media found in Pinterest pin")
        except Exception as exc:
            return DownloadResult(success=False, work_dir=work_dir, error=str(exc))

    async def _try_opengraph(self, url: str, work_dir: Path) -> DownloadResult:
        """Fallback for generic web pages exposing og:video or direct video tags."""
        timeout = aiohttp.ClientTimeout(total=20)
        headers = {"User-Agent": DEFAULT_USER_AGENT}
        try:
            async with aiohttp.ClientSession(timeout=timeout) as session:
                async with session.get(url, headers=headers, allow_redirects=True) as resp:
                    if resp.status != 200:
                        return DownloadResult(success=False, work_dir=work_dir, error=f"HTTP {resp.status}")

                    content_type = resp.headers.get("Content-Type", "").lower()
                    if content_type.startswith("video/"):
                        target_path = work_dir / f"direct_{uuid.uuid4().hex[:8]}.mp4"
                        size = await self._stream_response_to_file(resp, target_path)
                        if size is not None:
                            return DownloadResult(
                                success=True,
                                file_path=target_path,
                                work_dir=work_dir,
                                media_type="video",
                                title="Direct Video",
                                engine="direct",
                                file_size=size,
                                direct_url=str(resp.url),
                            )
                        return DownloadResult(success=False, work_dir=work_dir, error="Direct video too large")

                    if "html" not in content_type:
                        return DownloadResult(success=False, work_dir=work_dir, error="Not an HTML or video response")

                    page_text = await resp.text(errors="ignore")
                    video_url = self._extract_og_video(page_text, str(resp.url))
                    if not video_url:
                        return DownloadResult(success=False, work_dir=work_dir, error="No og:video meta tag found")

                    target_path = work_dir / f"og_{uuid.uuid4().hex[:8]}.mp4"
                    size = await self._stream_to_file(session, video_url, target_path)
                    if size is None:
                        return DownloadResult(success=False, work_dir=work_dir, error="og:video download failed or too large")

                    return DownloadResult(
                        success=True,
                        file_path=target_path,
                        work_dir=work_dir,
                        media_type="video",
                        title="Web Video",
                        engine="opengraph",
                        file_size=size,
                        direct_url=video_url,
                    )
        except Exception as exc:
            return DownloadResult(success=False, work_dir=work_dir, error=str(exc))

    @staticmethod
    def _extract_og_video(page_html: str, base_url: str) -> Optional[str]:
        patterns = [
            r'<meta[^>]+(?:property|name)=["\']og:video:secure_url["\'][^>]+content=["\']([^"\']+)["\']',
            r'<meta[^>]+(?:property|name)=["\']og:video["\'][^>]+content=["\']([^"\']+)["\']',
            r'<meta[^>]+(?:property|name)=["\']twitter:player:stream["\'][^>]+content=["\']([^"\']+)["\']',
            r'<video[^>]+src=["\']([^"\']+)["\']',
            r'<source[^>]+src=["\']([^"\']+\.mp4[^"\']*)["\']',
        ]
        for pattern in patterns:
            match = re.search(pattern, page_html, re.IGNORECASE)
            if match:
                raw_url = html.unescape(match.group(1).strip())
                if raw_url:
                    return urljoin(base_url, raw_url)
        return None

    async def _stream_to_file(
        self,
        session: aiohttp.ClientSession,
        url: str,
        target_path: Path,
        allow_images: bool = False,
        proxy_url: Optional[str] = None,
    ) -> Optional[int]:
        async with session.get(
            url, headers={"User-Agent": DEFAULT_USER_AGENT}, proxy=proxy_url
        ) as resp:
            if resp.status != 200:
                return None
            return await self._stream_response_to_file(resp, target_path, allow_images=allow_images)

    async def _stream_response_to_file(
        self,
        resp: aiohttp.ClientResponse,
        target_path: Path,
        allow_images: bool = False,
    ) -> Optional[int]:
        content_length = resp.headers.get("Content-Length")
        if content_length and content_length.isdigit():
            if int(content_length) > self.settings.max_file_size_bytes:
                return None

        content_type = resp.headers.get("Content-Type", "").split(";")[0].strip().lower()
        is_allowed = (
            not content_type
            or content_type.startswith("video/")
            or content_type.startswith("audio/")
            or (allow_images and content_type.startswith("image/"))
            or content_type in {"application/octet-stream", "binary/octet-stream"}
        )
        if not is_allowed:
            logger.debug("Rejecting non-media Content-Type: %s", content_type)
            return None

        total = 0
        target_path.parent.mkdir(parents=True, exist_ok=True)
        with open(target_path, "wb") as f:
            async for chunk in resp.content.iter_chunked(262144):
                total += len(chunk)
                if total > self.settings.max_file_size_bytes:
                    f.close()
                    target_path.unlink(missing_ok=True)
                    return None
                f.write(chunk)
        return total if total > 0 else None
