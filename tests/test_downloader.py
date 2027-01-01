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


@pytest.mark.asyncio
async def test_pinterest_image_and_tiktok_photos(settings: Settings) -> None:
    app = web.Application()

    async def handle_pin(_request: web.Request) -> web.Response:
        return web.Response(
            text=f'<html><head><meta property="og:title" content="Anime Pin"><meta property="og:image" content="{base_url}/pin.jpg"></head></html>',
            content_type="text/html",
        )

    async def handle_img(_request: web.Request) -> web.Response:
        return web.Response(body=b"JPEG_BYTES", content_type="image/jpeg")

    async def handle_tikwm_photos(_request: web.Request) -> web.Response:
        return web.json_response(
            {
                "code": 0,
                "data": {
                    "title": "TikTok Slideshow",
                    "images": [f"{base_url}/pin.jpg", f"{base_url}/pin.jpg"],
                },
            }
        )

    app.router.add_get("/pin/12345/", handle_pin)
    app.router.add_get("/pin.jpg", handle_img)
    app.router.add_get("/tikwm_photos", handle_tikwm_photos)

    async with TestServer(app) as server:
        base_url = str(server.make_url("")).rstrip("/")
        dl = UniversalDownloader(settings)

        # Pinterest image pin
        pin_res = await dl._try_pinterest_fallback(f"{base_url}/pin/12345/", settings.download_dir / "p")
        try:
            assert pin_res.success is True
            assert pin_res.media_type == "photo"
            assert pin_res.engine == "pinterest"
            assert pin_res.file_size == len(b"JPEG_BYTES")
        finally:
            pin_res.cleanup()

        # TikTok photo slideshow
        import aiohttp

        orig_get = aiohttp.ClientSession.get

        def patched_get(self, url, *args, **kwargs):
            if str(url).startswith("https://www.tikwm.com/api/"):
                url = f"{base_url}/tikwm_photos"
            return orig_get(self, url, *args, **kwargs)

        (settings.download_dir / "t").mkdir(parents=True, exist_ok=True)
        with patch.object(aiohttp.ClientSession, "get", patched_get):
            tik_res = await dl._try_tikwm("https://vm.tiktok.com/abc/", "best", settings.download_dir / "t")
            try:
                assert tik_res.success is True
                assert tik_res.media_type == "photos"
                assert len(tik_res.extra_files) == 2
            finally:
                tik_res.cleanup()


@pytest.mark.asyncio
async def test_proxy_last_resort_fallback(settings: Settings) -> None:
    settings.proxy_urls = ["http://127.0.0.1:8888"]
    dl = UniversalDownloader(settings)

    async def fake_ytdlp(url, quality, work_dir, proxy_url=None, player_clients=None):
        if proxy_url == "http://127.0.0.1:8888":
            return DownloadResult(success=True, engine="yt-dlp", work_dir=work_dir)
        return DownloadResult(success=False, error="IP blocked", work_dir=work_dir)

    with (
        patch.object(dl, "_try_ytdlp", side_effect=fake_ytdlp),
        patch.object(dl, "_try_pytubefix", return_value=DownloadResult(success=False, error="no")),
        patch.object(dl, "_try_invidious", return_value=DownloadResult(success=False, error="no")),
        patch.object(dl, "_try_cobalt", return_value=DownloadResult(success=False, error="no")),
    ):
        res = await dl.download("https://www.youtube.com/watch?v=abc", quality="best")
        assert res.success is True
        assert res.engine == "yt-dlp-proxy"


@pytest.mark.asyncio
async def test_youtube_pytubefix_and_invidious_fallbacks(settings: Settings) -> None:
    dl = UniversalDownloader(settings)

    with (
        patch.object(dl, "_try_ytdlp", return_value=DownloadResult(success=False, error="blocked")),
        patch.object(dl, "_try_pytubefix", return_value=DownloadResult(success=True, engine="pytubefix")),
    ):
        res = await dl.download("https://youtube.com/shorts/PDGw5ZdBDlk", quality="best")
        assert res.success is True
        assert res.engine == "pytubefix"

    app = web.Application()

    async def handle_inv_video(_request: web.Request) -> web.Response:
        return web.json_response(
            {
                "title": "Invidious Clip",
                "lengthSeconds": 10,
                "formatStreams": [{"url": f"{base_url}/stream.mp4"}],
            }
        )

    async def handle_stream(_request: web.Request) -> web.Response:
        return web.Response(body=b"INVIDIOUS_MP4", content_type="video/mp4")

    async def handle_fxtwitter(_request: web.Request) -> web.Response:
        return web.json_response(
            {
                "tweet": {
                    "text": "Cool X Video",
                    "media": {"videos": [{"url": f"{base_url}/stream.mp4"}]},
                }
            }
        )

    app.router.add_get("/api/v1/videos/PDGw5ZdBDlk", handle_inv_video)
    app.router.add_get("/stream.mp4", handle_stream)
    app.router.add_get("/user/status/12345", handle_fxtwitter)

    async with TestServer(app) as server:
        base_url = str(server.make_url("")).rstrip("/")
        import aiohttp

        orig_get = aiohttp.ClientSession.get

        def patched_get(self, url, *args, **kwargs):
            s_url = str(url)
            if "yt.chocolatemoo53.com" in s_url:
                url = f"{base_url}/api/v1/videos/PDGw5ZdBDlk"
            elif "api.invidious.io" in s_url:
                url = f"{base_url}/nonexistent"
            elif "api.fxtwitter.com" in s_url:
                url = f"{base_url}/user/status/12345"
            return orig_get(self, url, *args, **kwargs)

        (settings.download_dir / "inv").mkdir(parents=True, exist_ok=True)
        (settings.download_dir / "tw").mkdir(parents=True, exist_ok=True)
        with patch.object(aiohttp.ClientSession, "get", patched_get):
            inv_res = await dl._try_invidious("https://youtube.com/shorts/PDGw5ZdBDlk", "best", settings.download_dir / "inv")
            try:
                assert inv_res.success is True
                assert inv_res.engine == "invidious"
                assert inv_res.file_size == len(b"INVIDIOUS_MP4")
            finally:
                inv_res.cleanup()

            tw_res = await dl._try_twitter_fallback("https://x.com/user/status/12345", settings.download_dir / "tw")
            try:
                assert tw_res.success is True
                assert tw_res.engine == "fxtwitter"
                assert tw_res.file_size == len(b"INVIDIOUS_MP4")
            finally:
                tw_res.cleanup()


@pytest.mark.asyncio
async def test_automatic_second_pass_retry_succeeds(settings: Settings) -> None:
    dl = UniversalDownloader(settings)
    calls = {"invidious": 0}

    async def flaky_invidious(url, quality, work_dir):
        calls["invidious"] += 1
        if calls["invidious"] == 1:
            return DownloadResult(success=False, error="transient timeout", work_dir=work_dir)
        return DownloadResult(success=True, engine="invidious", work_dir=work_dir)

    with (
        patch.object(dl, "_try_ytdlp", return_value=DownloadResult(success=False, error="bot check")),
        patch.object(dl, "_try_invidious", side_effect=flaky_invidious),
        patch.object(dl, "_try_pytubefix", return_value=DownloadResult(success=False, error="sabr")),
        patch.object(dl, "_try_cobalt", return_value=DownloadResult(success=False, error="no")),
    ):
        res = await dl.download("https://www.youtube.com/watch?v=TQEKzDUAE5s", quality="best")
        assert res.success is True
        assert res.engine == "invidious"
        assert calls["invidious"] == 2
