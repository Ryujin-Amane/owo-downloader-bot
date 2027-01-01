"""Tests for UniversalDownloader multi-tier fallback engine."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from owo_bot.config import Settings
from owo_bot.downloader import DownloadResult, UniversalDownloader


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    return Settings(
        bot_token="123:ABC",
        download_dir=tmp_path / "downloads",
        cache_db_path=tmp_path / "cache.db",
        max_file_size_mb=1,
        cobalt_api_urls=[],
    )


def test_build_ytdlp_format(settings: Settings) -> None:
    dl = UniversalDownloader(settings)
    assert "bestaudio" in dl._build_ytdlp_format("audio")
    assert "height<=720" in dl._build_ytdlp_format("720")
    assert "filesize<" in dl._build_ytdlp_format("best")


def test_extract_instagram_video_url() -> None:
    html_sample = '{"video_url":"https:\\/\\/scontent.cdninstagram.com\\/v\\/clip.mp4?a=1\\u0026b=2"}'
    assert (
        UniversalDownloader._extract_instagram_video_url(html_sample)
        == "https://scontent.cdninstagram.com/v/clip.mp4?a=1&b=2"
    )


@pytest.mark.asyncio
async def test_fallback_to_cobalt_when_ytdlp_fails(settings: Settings) -> None:
    app = web.Application()

    async def handle_cobalt_post(_request: web.Request) -> web.Response:
        return web.json_response(
            {
                "status": "stream",
                "url": f"{base_url}/cdn/video.mp4",
                "filename": "Cool Video",
            }
        )

    async def handle_cdn_video(_request: web.Request) -> web.Response:
        return web.Response(body=b"FAKE_MP4_BYTES_12345", content_type="video/mp4")

    app.router.add_post("/", handle_cobalt_post)
    app.router.add_get("/cdn/video.mp4", handle_cdn_video)

    async with TestServer(app) as server:
        base_url = str(server.make_url("")).rstrip("/")
        settings.cobalt_api_urls = [base_url]
        dl = UniversalDownloader(settings)

        with patch.object(
            dl,
            "_try_ytdlp",
            return_value=DownloadResult(success=False, error="yt-dlp simulated error"),
        ):
            result = await dl.download("https://www.instagram.com/reel/abc123/", quality="best")
            try:
                assert result.success is True
                assert result.engine == "cobalt"
                assert result.file_path is not None and result.file_path.exists()
                assert result.file_size == len(b"FAKE_MP4_BYTES_12345")
            finally:
                result.cleanup()


@pytest.mark.asyncio
async def test_fallback_to_tikwm_for_tiktok(settings: Settings) -> None:
    app = web.Application()

    async def handle_tikwm(_request: web.Request) -> web.Response:
        return web.json_response(
            {
                "code": 0,
                "data": {
                    "title": "TikTok Clip",
                    "hdplay": f"{base_url}/tikcdn/clip.mp4",
                    "duration": 15,
                },
            }
        )

    async def handle_clip(_request: web.Request) -> web.Response:
        return web.Response(body=b"TIKTOK_VIDEO_DATA", content_type="video/mp4")

    app.router.add_get("/tikwm", handle_tikwm)
    app.router.add_get("/tikcdn/clip.mp4", handle_clip)

    async with TestServer(app) as server:
        base_url = str(server.make_url("")).rstrip("/")
        dl = UniversalDownloader(settings)

        # Point _try_tikwm's endpoint to our local TestServer via patching aiohttp URL or testing _try_tikwm
        orig_get = None
        import aiohttp

        orig_get = aiohttp.ClientSession.get

        def patched_get(self, url, *args, **kwargs):
            if str(url).startswith("https://www.tikwm.com/api/"):
                url = f"{base_url}/tikwm"
            return orig_get(self, url, *args, **kwargs)

        with (
            patch.object(
                dl,
                "_try_ytdlp",
                return_value=DownloadResult(success=False, error="yt-dlp failed"),
            ),
            patch.object(
                dl,
                "_try_cobalt",
                return_value=DownloadResult(success=False, error="cobalt failed"),
            ),
            patch.object(aiohttp.ClientSession, "get", patched_get),
        ):
            result = await dl.download("https://www.tiktok.com/@user/video/1", quality="best")
            try:
                assert result.success is True
                assert result.engine == "tikwm"
                assert result.title == "TikTok Clip"
                assert result.duration == 15
                assert result.file_size == len(b"TIKTOK_VIDEO_DATA")
            finally:
                result.cleanup()


@pytest.mark.asyncio
async def test_fallback_to_opengraph_and_size_limit(settings: Settings) -> None:
    app = web.Application()

    async def handle_post(_request: web.Request) -> web.Response:
        return web.Response(
            text='<html><head><meta property="og:video" content="/media/vid.mp4"></head></html>',
            content_type="text/html",
        )

    async def handle_vid(_request: web.Request) -> web.Response:
        return web.Response(body=b"OG_VIDEO_BYTES", content_type="video/mp4")

    async def handle_big(_request: web.Request) -> web.Response:
        return web.Response(
            body=b"x" * (2 * 1024 * 1024),
            content_type="video/mp4",
        )

    async def handle_html_embed(_request: web.Request) -> web.Response:
        return web.Response(
            text="<html><body>YouTube Embed Page</body></html>",
            content_type="text/html",
        )

    app.router.add_get("/post", handle_post)
    app.router.add_get("/media/vid.mp4", handle_vid)
    app.router.add_get("/big", handle_big)
    app.router.add_get("/embed", handle_html_embed)

    async with TestServer(app) as server:
        base_url = str(server.make_url("")).rstrip("/")
        dl = UniversalDownloader(settings)

        with (
            patch.object(
                dl,
                "_try_ytdlp",
                return_value=DownloadResult(success=False, error="yt-dlp failed"),
            ),
            patch.object(
                dl,
                "_try_cobalt",
                return_value=DownloadResult(success=False, error="cobalt failed"),
            ),
        ):
            result = await dl.download(f"{base_url}/post", quality="best")
            try:
                assert result.success is True
                assert result.engine == "opengraph"
                assert result.file_size == len(b"OG_VIDEO_BYTES")
            finally:
                result.cleanup()

            oversized = await dl.download(f"{base_url}/big", quality="best")
            assert oversized.success is False

            # HTML responses (like YouTube /embed/ pages) must never be saved as video
            import aiohttp

            async with aiohttp.ClientSession() as session:
                bad_size = await dl._stream_to_file(
                    session, f"{base_url}/embed", settings.download_dir / "bad.mp4"
                )
                assert bad_size is None
