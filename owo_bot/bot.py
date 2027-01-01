"""Telegram bot handlers for OWO Downloader Bot."""

from __future__ import annotations

import logging
import uuid
from typing import Dict, Optional

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ChatAction
from telegram.ext import (
    Application,
    ApplicationBuilder,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

from .cache import FileIdCache
from .config import Settings
from .downloader import UniversalDownloader
from .keepalive import KeepAliveStats
from .utils import detect_platform, extract_first_url, format_bytes

logger = logging.getLogger(__name__)

WELCOME_TEXT = (
    "👋 Welcome to *{bot_name}*!\n\n"
    "Send me any video link from:\n"
    "• YouTube & YouTube Shorts\n"
    "• TikTok (no watermark)\n"
    "• Instagram Reels & Posts\n"
    "• Facebook Videos & Reels\n"
    "• X / Twitter, Reddit & 1000+ other sites\n\n"
    "*Commands:*\n"
    "• Just paste a URL to auto-download\n"
    "• `/quality <url>` — choose resolution or MP3\n"
    "• `/audio <url>` — extract MP3 audio\n"
    "• `/status` — check bot health & uptime\n"
    "• `/help` — show usage guide"
)

HELP_TEXT = (
    "📖 *{bot_name} Help*\n\n"
    "1. *Quick Download:* Paste any video URL directly in chat.\n"
    "2. *Choose Quality:* Use `/quality <url>` to pick 720p, 480p, 360p, or Audio MP3.\n"
    "3. *Audio Only:* Use `/audio <url>` to download MP3 audio.\n\n"
    "ℹ️ *Note:* Telegram's Bot API limits uploads to 50 MB. "
    "If a video is larger, the bot automatically selects a smaller stream or compresses it."
)


class OwoBot:
    """Encapsulates Telegram bot application, handlers, cache, and downloader."""

    def __init__(
        self,
        settings: Settings,
        downloader: Optional[UniversalDownloader] = None,
        cache: Optional[FileIdCache] = None,
        stats: Optional[KeepAliveStats] = None,
    ) -> None:
        self.settings = settings
        self.downloader = downloader or UniversalDownloader(settings)
        self.cache = cache or FileIdCache(settings.cache_db_path)
        self.stats = stats or KeepAliveStats(bot_name=settings.bot_name)
        self._pending_urls: Dict[str, str] = {}

    def build_application(self) -> Application:
        if not self.settings.bot_token:
            raise ValueError("BOT_TOKEN is required to start OWO Downloader Bot.")

        app = ApplicationBuilder().token(self.settings.bot_token).build()
        app.add_handler(CommandHandler("start", self.cmd_start))
        app.add_handler(CommandHandler("help", self.cmd_help))
        app.add_handler(CommandHandler("status", self.cmd_status))
        app.add_handler(CommandHandler("audio", self.cmd_audio))
        app.add_handler(CommandHandler("quality", self.cmd_quality))
        app.add_handler(CallbackQueryHandler(self.handle_quality_callback, pattern=r"^dl\|"))
        app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, self.handle_text_message))
        return app

    async def cmd_start(self, update: Update, _context: ContextTypes.DEFAULT_TYPE) -> None:
        if not update.message:
            return
        await update.message.reply_text(
            WELCOME_TEXT.format(bot_name=self.settings.bot_name),
            parse_mode="Markdown",
        )

    async def cmd_help(self, update: Update, _context: ContextTypes.DEFAULT_TYPE) -> None:
        if not update.message:
            return
        await update.message.reply_text(
            HELP_TEXT.format(bot_name=self.settings.bot_name),
            parse_mode="Markdown",
        )

    async def cmd_status(self, update: Update, _context: ContextTypes.DEFAULT_TYPE) -> None:
        if not update.message:
            return
        s = self.stats
        text = (
            f"🤖 *{self.settings.bot_name} Status*\n"
            f"• Uptime: `{s.uptime_seconds}s`\n"
            f"• Downloads OK: `{s.downloads_completed}`\n"
            f"• Downloads Failed: `{s.downloads_failed}`\n"
            f"• Self-Pings: `{s.successful_pings}/{s.total_pings}`\n"
            f"• Last Ping: `{s.last_ping_status or 'pending'}`"
        )
        await update.message.reply_text(text, parse_mode="Markdown")

    async def cmd_audio(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not update.message:
            return
        raw_text = " ".join(context.args) if context.args else ""
        url = extract_first_url(raw_text)
        if not url:
            await update.message.reply_text("Usage: `/audio <url>`", parse_mode="Markdown")
            return
        await self._process_download(update, url, quality="audio")

    async def cmd_quality(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not update.message:
            return
        raw_text = " ".join(context.args) if context.args else ""
        url = extract_first_url(raw_text)
        if not url:
            await update.message.reply_text("Usage: `/quality <url>`", parse_mode="Markdown")
            return

        token = uuid.uuid4().hex[:10]
        self._pending_urls[token] = url
        # Keep pending map bounded
        if len(self._pending_urls) > 500:
            oldest_key = next(iter(self._pending_urls))
            self._pending_urls.pop(oldest_key, None)

        keyboard = InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton("⚡ Best (≤49MB)", callback_data=f"dl|{token}|best"),
                    InlineKeyboardButton("🎬 720p", callback_data=f"dl|{token}|720"),
                ],
                [
                    InlineKeyboardButton("📱 480p", callback_data=f"dl|{token}|480"),
                    InlineKeyboardButton("🪶 360p", callback_data=f"dl|{token}|360"),
                ],
                [
                    InlineKeyboardButton("🎵 Audio (MP3)", callback_data=f"dl|{token}|audio"),
                ],
            ]
        )
        platform = detect_platform(url).value
        await update.message.reply_text(
            f"Select download quality for *{platform}* link:",
            reply_markup=keyboard,
            parse_mode="Markdown",
        )

    async def handle_quality_callback(
        self, update: Update, _context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        query = update.callback_query
        if not query or not query.data:
            return
        await query.answer()

        parts = query.data.split("|", 2)
        if len(parts) != 3:
            await query.edit_message_text("⚠️ Invalid selection.")
            return

        _, token, quality = parts
        url = self._pending_urls.pop(token, None)
        if not url:
            await query.edit_message_text("⚠️ This selection expired. Please send `/quality <url>` again.", parse_mode="Markdown")
            return

        await query.edit_message_text(f"⏳ Starting `{quality}` download...", parse_mode="Markdown")
        await self._process_download(update, url, quality=quality, target_message=query.message)

    async def handle_text_message(
        self, update: Update, _context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        if not update.message or not update.message.text:
            return
        url = extract_first_url(update.message.text)
        if not url:
            return
        await self._process_download(update, url, quality="best")

    async def _process_download(
        self,
        update: Update,
        url: str,
        quality: str = "best",
        target_message=None,
    ) -> None:
        message = target_message or update.message
        if not message:
            return

        platform = detect_platform(url).value
        cached = self.cache.get(url, quality)
        if cached:
            try:
                caption = f"✅ *{cached.title}*\n📦 Cached ({platform} • {cached.engine})"
                if cached.media_type == "audio":
                    await message.reply_audio(audio=cached.file_id, caption=caption, parse_mode="Markdown")
                else:
                    await message.reply_video(
                        video=cached.file_id,
                        caption=caption,
                        supports_streaming=True,
                        parse_mode="Markdown",
                    )
                self.stats.downloads_completed += 1
                return
            except Exception as exc:
                logger.debug("Cached file_id send failed, re-downloading: %s", exc)

        status_msg = await message.reply_text(
            f"🔍 Fetching *{platform}* media (`{quality}`)...",
            parse_mode="Markdown",
        )

        result = None
        try:
            await message.chat.send_action(
                ChatAction.UPLOAD_VOICE if quality == "audio" else ChatAction.UPLOAD_VIDEO
            )
            result = await self.downloader.download(url, quality=quality)

            if not result.success or not result.file_path:
                self.stats.downloads_failed += 1
                await status_msg.edit_text(
                    f"❌ Could not download from {platform}.\n"
                    f"Reason: `{result.error or 'Unknown error'}`",
                    parse_mode="Markdown",
                )
                return

            size_label = format_bytes(result.file_size)
            caption = f"✅ *{result.title}*\n📦 {platform} • {size_label} • via `{result.engine}`"

            await status_msg.edit_text(f"⬆️ Uploading ({size_label}) to Telegram...")

            with open(result.file_path, "rb") as media_fp:
                if result.media_type == "audio":
                    sent = await message.reply_audio(
                        audio=media_fp,
                        title=result.title,
                        caption=caption,
                        parse_mode="Markdown",
                    )
                    if sent.audio:
                        self.cache.set(url, quality, sent.audio.file_id, "audio", result.title, result.engine)
                else:
                    sent = await message.reply_video(
                        video=media_fp,
                        caption=caption,
                        supports_streaming=True,
                        parse_mode="Markdown",
                    )
                    if sent.video:
                        self.cache.set(url, quality, sent.video.file_id, "video", result.title, result.engine)

            self.stats.downloads_completed += 1
            await status_msg.delete()

        except Exception as exc:
            self.stats.downloads_failed += 1
            logger.exception("Error processing %s", url)
            try:
                await status_msg.edit_text(f"⚠️ Unexpected error: `{exc}`", parse_mode="Markdown")
            except Exception:
                pass
        finally:
            if result is not None:
                result.cleanup()
