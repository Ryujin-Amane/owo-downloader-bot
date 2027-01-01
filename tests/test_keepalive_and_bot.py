"""Tests for KeepAliveServer, SelfPinger, and OwoBot handlers."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from aiohttp.test_utils import TestClient, TestServer

from owo_bot.bot import OwoBot
from owo_bot.config import Settings
from owo_bot.downloader import DownloadResult
from owo_bot.keepalive import KeepAliveServer, KeepAliveStats


@pytest.mark.asyncio
async def test_keepalive_endpoints_and_self_ping(tmp_path: Path) -> None:
    settings = Settings(
        bot_token="123:ABC",
        bot_name="OWO Downloader Bot",
        port=0,
        download_dir=tmp_path / "downloads",
        cache_db_path=tmp_path / "cache.db",
    )
    stats = KeepAliveStats(bot_name=settings.bot_name)
    server = KeepAliveServer(settings=settings, stats=stats)
    app = server.build_app()

    async with TestClient(TestServer(app)) as client:
        resp_root = await client.get("/")
        assert resp_root.status == 200
        assert "text/html" in resp_root.headers.get("Content-Type", "")
        html_body = await resp_root.text()
        assert "OWO Downloader Bot" in html_body

        resp_health = await client.get("/health")
        assert resp_health.status == 200
        assert (await resp_health.json())["status"] == "ok"

        resp_ping = await client.get("/ping")
        assert resp_ping.status == 200
        assert await resp_ping.text() == "pong"

        resp_stats = await client.get("/stats")
        assert resp_stats.status == 200
        assert (await resp_stats.json())["bot"] == "OWO Downloader Bot"

        # Test ping_once against the live test server URL
        live_url = str(client.make_url("")).rstrip("/")
        settings.self_ping_url = live_url
        await server.ping_once()
        assert stats.total_pings >= 1
        assert stats.successful_pings >= 1


@pytest.mark.asyncio
async def test_bot_handlers_and_cache_hit(tmp_path: Path) -> None:
    settings = Settings(
        bot_token="123:ABC",
        bot_name="OWO Downloader Bot",
        download_dir=tmp_path / "downloads",
        cache_db_path=tmp_path / "cache.db",
    )
    work_dir = tmp_path / "work"
    work_dir.mkdir(parents=True, exist_ok=True)
    video_file = work_dir / "sample.mp4"
    video_file.write_bytes(b"SAMPLE_VIDEO_DATA")

    mock_downloader = MagicMock()
    mock_downloader.download = AsyncMock(
        return_value=DownloadResult(
            success=True,
            file_path=video_file,
            work_dir=work_dir,
            media_type="video",
            title="Sample_Video *with* <special>",
            engine="yt-dlp",
            file_size=len(b"SAMPLE_VIDEO_DATA"),
            width=720,
            height=1280,
            duration=12,
        )
    )

    bot = OwoBot(settings=settings, downloader=mock_downloader)

    # /start includes Developer button linking to tg://user?id=8679906883
    start_msg = MagicMock()
    start_msg.reply_text = AsyncMock()
    await bot.cmd_start(SimpleNamespace(message=start_msg), SimpleNamespace(args=[]))
    assert "OWO Downloader Bot" in start_msg.reply_text.call_args.args[0]
    assert not hasattr(bot, "cmd_status")
    dev_markup = start_msg.reply_text.call_args.kwargs["reply_markup"]
    dev_btn = dev_markup.inline_keyboard[0][0]
    assert "Developer" in dev_btn.text
    assert dev_btn.url == "tg://user?id=8679906883"

    # /quality
    quality_msg = MagicMock()
    quality_msg.reply_text = AsyncMock()
    await bot.cmd_quality(
        SimpleNamespace(message=quality_msg),
        SimpleNamespace(args=["https://youtu.be/abc123"]),
    )
    assert len(bot._pending_urls) == 1
    assert "reply_markup" in quality_msg.reply_text.call_args.kwargs

    # Direct URL message -> downloads & caches file_id
    status_msg = MagicMock()
    status_msg.edit_text = AsyncMock()
    status_msg.delete = AsyncMock()

    sent_video_msg = SimpleNamespace(video=SimpleNamespace(file_id="TG_FILE_ID_999"))
    user_msg = MagicMock()
    user_msg.text = "https://youtu.be/abc123"
    user_msg.chat = MagicMock()
    user_msg.chat.send_action = AsyncMock()
    user_msg.reply_text = AsyncMock(return_value=status_msg)
    user_msg.reply_video = AsyncMock(return_value=sent_video_msg)

    await bot.handle_text_message(SimpleNamespace(message=user_msg), SimpleNamespace())
    assert mock_downloader.download.await_count == 1
    assert user_msg.reply_video.call_args.kwargs["width"] == 720
    assert user_msg.reply_video.call_args.kwargs["height"] == 1280
    assert user_msg.reply_video.call_args.kwargs["duration"] == 12
    assert "&lt;special&gt;" in user_msg.reply_video.call_args.kwargs["caption"]
    assert bot.stats.downloads_completed == 1
    assert not work_dir.exists()  # Cleaned up!

    # Second request for same URL -> served from cache without calling downloader again
    user_msg2 = MagicMock()
    user_msg2.text = "https://youtu.be/abc123"
    user_msg2.reply_video = AsyncMock()
    await bot.handle_text_message(SimpleNamespace(message=user_msg2), SimpleNamespace())
    assert mock_downloader.download.await_count == 1
    assert user_msg2.reply_video.call_args.kwargs["video"] == "TG_FILE_ID_999"
    assert bot.stats.downloads_completed == 2


@pytest.mark.asyncio
async def test_group_chat_filtering(tmp_path: Path) -> None:
    settings = Settings(
        bot_token="123:ABC",
        bot_name="OWO Downloader Bot",
        download_dir=tmp_path / "downloads",
        cache_db_path=tmp_path / "cache.db",
    )
    mock_downloader = MagicMock()
    mock_downloader.download = AsyncMock(
        return_value=DownloadResult(success=False, error="not a video")
    )
    bot = OwoBot(settings=settings, downloader=mock_downloader)

    # Normal message without URL -> ignored completely
    plain_msg = MagicMock()
    plain_msg.text = "hey everyone how's it going?"
    plain_msg.reply_text = AsyncMock()
    await bot.handle_text_message(
        SimpleNamespace(message=plain_msg, effective_user=SimpleNamespace(is_bot=False)),
        SimpleNamespace(),
    )
    assert mock_downloader.download.await_count == 0
    assert plain_msg.reply_text.await_count == 0

    # Generic non-video URL in a group -> stays silent on failure instead of spamming chat
    grp_msg = MagicMock()
    grp_msg.text = "check https://google.com"
    grp_msg.chat = MagicMock(type="supergroup")
    grp_msg.reply_text = AsyncMock()
    await bot.handle_text_message(
        SimpleNamespace(message=grp_msg, effective_user=SimpleNamespace(is_bot=False)),
        SimpleNamespace(),
    )
    assert mock_downloader.download.await_count == 1
    assert grp_msg.reply_text.await_count == 0

    # Message from another bot -> ignored
    bot_msg = MagicMock()
    bot_msg.text = "https://youtu.be/abc123"
    bot_msg.reply_text = AsyncMock()
    await bot.handle_text_message(
        SimpleNamespace(message=bot_msg, effective_user=SimpleNamespace(is_bot=True)),
        SimpleNamespace(),
    )
    assert mock_downloader.download.await_count == 1


@pytest.mark.asyncio
async def test_group_dl_reply_and_dm_fallback(tmp_path: Path) -> None:
    from telegram.error import Forbidden, TelegramError

    settings = Settings(
        bot_token="123:ABC",
        bot_name="OWO Downloader Bot",
        download_dir=tmp_path / "downloads",
        cache_db_path=tmp_path / "cache.db",
    )
    work_dir = tmp_path / "work2"
    work_dir.mkdir(parents=True, exist_ok=True)
    video_file = work_dir / "sample2.mp4"
    video_file.write_bytes(b"SAMPLE_VIDEO_DATA_2")

    mock_downloader = MagicMock()
    mock_downloader.download = AsyncMock(
        return_value=DownloadResult(
            success=True,
            file_path=video_file,
            work_dir=work_dir,
            media_type="video",
            title="Replied YouTube Video",
            engine="invidious",
            file_size=len(b"SAMPLE_VIDEO_DATA_2"),
            width=720,
            height=1280,
            duration=15,
        )
    )
    bot = OwoBot(settings=settings, downloader=mock_downloader)

    replied_msg = SimpleNamespace(text="https://youtube.com/shorts/PDGw5ZdBDlk", entities=[], caption=None, caption_entities=[])
    status_msg = MagicMock()
    status_msg.edit_text = AsyncMock()
    status_msg.delete = AsyncMock()

    grp_cmd_msg = MagicMock()
    grp_cmd_msg.text = "/dl"
    grp_cmd_msg.reply_to_message = replied_msg
    grp_cmd_msg.chat = MagicMock(id=-100999, type="supergroup")
    grp_cmd_msg.chat.send_action = AsyncMock()
    grp_cmd_msg.message_thread_id = None
    grp_cmd_msg.reply_text = AsyncMock(return_value=status_msg)

    fake_tg_bot = MagicMock()
    fake_tg_bot.username = "OwODownloaderBot"

    # 1. Group where reply fails ("Message to be replied not found") -> retries direct group send without DM prompt!
    grp_cmd_msg.reply_video = AsyncMock(side_effect=TelegramError("Message to be replied not found"))
    fake_tg_bot.send_video = AsyncMock(return_value=SimpleNamespace(video=SimpleNamespace(file_id="GRP_VID_1")))
    await bot.cmd_download(
        SimpleNamespace(message=grp_cmd_msg, effective_user=SimpleNamespace(id=12345, is_bot=False)),
        SimpleNamespace(args=[], bot=fake_tg_bot),
    )
    assert mock_downloader.download.await_count == 1
    assert fake_tg_bot.send_video.call_args.kwargs["chat_id"] == -100999

    # 2. Media-restricted group AND user hasn't started DM yet -> prompts with Start-in-DM button
    work_dir.mkdir(parents=True, exist_ok=True)
    video_file.write_bytes(b"SAMPLE_VIDEO_DATA_3")
    replied_msg2 = SimpleNamespace(text="https://youtube.com/shorts/OTHER_ID", entities=[], caption=None, caption_entities=[])
    grp_cmd_msg.reply_to_message = replied_msg2
    grp_cmd_msg.reply_video = AsyncMock(side_effect=TelegramError("Not enough rights to send videos"))
    fake_tg_bot.send_video = AsyncMock(side_effect=Forbidden("bot can't initiate conversation"))

    await bot.cmd_download(
        SimpleNamespace(message=grp_cmd_msg, effective_user=SimpleNamespace(id=12345, is_bot=False)),
        SimpleNamespace(args=[], bot=fake_tg_bot),
    )
    prompt_kb = status_msg.edit_text.call_args.kwargs["reply_markup"]
    start_url = prompt_kb.inline_keyboard[0][0].url
    assert "https://t.me/OwODownloaderBot?start=dl_" in start_url
    start_token = start_url.split("?start=")[1]

    # 3. User taps that button in DM -> downloads immediately via /start dl_<token>
    work_dir.mkdir(parents=True, exist_ok=True)
    video_file.write_bytes(b"SAMPLE_VIDEO_DATA_4")
    dm_start_msg = MagicMock()
    dm_start_msg.chat = MagicMock(type="private")
    dm_start_msg.chat.send_action = AsyncMock()
    dm_start_msg.reply_text = AsyncMock(return_value=status_msg)
    dm_start_msg.reply_video = AsyncMock(return_value=SimpleNamespace(video=SimpleNamespace(file_id="DM_VID_1")))
    await bot.cmd_start(
        SimpleNamespace(message=dm_start_msg, effective_user=SimpleNamespace(id=12345, is_bot=False)),
        SimpleNamespace(args=[start_token], bot=fake_tg_bot),
    )
    assert dm_start_msg.reply_video.await_count == 1

    # 4. Media-restricted group where user HAS started DM -> sends video straight to DM
    work_dir.mkdir(parents=True, exist_ok=True)
    video_file.write_bytes(b"SAMPLE_VIDEO_DATA_5")
    replied_msg3 = SimpleNamespace(text="https://youtube.com/shorts/THIRD_ID", entities=[], caption=None, caption_entities=[])
    grp_cmd_msg.reply_to_message = replied_msg3
    fake_tg_bot.send_video = AsyncMock()
    await bot.cmd_download(
        SimpleNamespace(message=grp_cmd_msg, effective_user=SimpleNamespace(id=12345, is_bot=False)),
        SimpleNamespace(args=[], bot=fake_tg_bot),
    )
    assert fake_tg_bot.send_video.call_args.kwargs["chat_id"] == 12345
    assert "sent the video to your DM" in status_msg.edit_text.call_args.args[0]


@pytest.mark.asyncio
async def test_loading_status_animation(tmp_path: Path) -> None:
    import asyncio

    settings = Settings(
        bot_token="123:ABC",
        download_dir=tmp_path / "downloads",
        cache_db_path=tmp_path / "cache.db",
    )
    bot = OwoBot(settings=settings, downloader=MagicMock())
    status_msg = MagicMock()
    status_msg.edit_text = AsyncMock()
    stop_event = asyncio.Event()

    task = asyncio.create_task(bot._animate_status(status_msg, "YouTube", stop_event, interval=0.02))
    await asyncio.sleep(0.09)
    stop_event.set()
    await task

    assert status_msg.edit_text.await_count >= 2
    first_text = status_msg.edit_text.call_args_list[0].args[0]
    assert "<code>[" in first_text
    assert "YouTube" in first_text
