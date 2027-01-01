"""Telegram bot handlers for OWO Downloader Bot."""

from __future__ import annotations

import html
import logging
import uuid
from typing import Dict, Optional

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, InputMediaPhoto, Update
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
from .utils import Platform, detect_platform, extract_first_url, format_bytes

logger = logging.getLogger(__name__)

DEVELOPER_ID = 8679906883
DEVELOPER_KEYBOARD = InlineKeyboardMarkup(
    [[InlineKeyboardButton("👨‍💻 Developer", url=f"tg://user?id={DEVELOPER_ID}")]]
)

WELCOME_TEXT = (
    "🎬 <b>{bot_name}</b>\n"
    "━━━━━━━━━━━━━━━━━━━━\n"
    "Drop any video link and I'll send it right back.\n\n"
    "<b>Supported Platforms</b>\n"
    "▸ YouTube &amp; Shorts\n"
    "▸ TikTok (no watermark)\n"
    "▸ Instagram Reels &amp; Posts\n"
    "▸ Facebook &amp; Reels\n"
    "▸ X / Twitter, Pinterest, Reddit &amp; 1000+ sites\n\n"
    "<b>Commands</b>\n"
    "▸ Paste any URL — instant download\n"
    "▸ <code>/quality &lt;url&gt;</code> — pick resolution or MP3\n"
    "▸ <code>/audio &lt;url&gt;</code> — extract MP3 audio\n"
    "▸ <code>/help</code> — usage guide"
)

HELP_TEXT = (
    "📖 <b>{bot_name} — Guide</b>\n"
    "━━━━━━━━━━━━━━━━━━━━\n"
    "1️⃣ <b>Instant Download:</b> Paste any link directly.\n"
    "2️⃣ <b>Pick Resolution:</b> <code>/quality &lt;url&gt;</code>\n"
    "3️⃣ <b>Audio Only:</b> <code>/audio &lt;url&gt;</code>\n\n"
    "<i>Note: Telegram limits bot uploads to 50 MB — larger videos are auto-fitted or can be downloaded at 480p/360p via /quality.</i>"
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

        app = (
            ApplicationBuilder()
            .token(self.settings.bot_token)
            .concurrent_updates(True)
            .read_timeout(60)
            .write_timeout(120)
            .connect_timeout(30)
            .pool_timeout(30)
            .build()
        )
        app.add_handler(CommandHandler("start", self.cmd_start))
        app.add_handler(CommandHandler("help", self.cmd_help))
        app.add_handler(CommandHandler("audio", self.cmd_audio))
        app.add_handler(CommandHandler("quality", self.cmd_quality))
        app.add_handler(CallbackQueryHandler(self.handle_quality_callback, pattern=r"^dl\|"))
        app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, self.handle_text_message))
        return app

    async def cmd_start(self, update: Update, _context: ContextTypes.DEFAULT_TYPE) -> None:
        if not update.message:
            return
        await update.message.reply_text(
            WELCOME_TEXT.format(bot_name=html.escape(self.settings.bot_name)),
            reply_markup=DEVELOPER_KEYBOARD,
            parse_mode="HTML",
        )

    async def cmd_help(self, update: Update, _context: ContextTypes.DEFAULT_TYPE) -> None:
        if not update.message:
            return
        await update.message.reply_text(
            HELP_TEXT.format(bot_name=html.escape(self.settings.bot_name)),
            reply_markup=DEVELOPER_KEYBOARD,
            parse_mode="HTML",
        )

    async def cmd_audio(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not update.message:
            return
        raw_text = " ".join(context.args) if context.args else ""
        url = extract_first_url(raw_text)
        if not url:
            await update.message.reply_text("Usage: `/audio <url>`", parse_mode="Markdown")
            return
        await self._process_download(update, url, quality="audio", explicit_command=True)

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
        await self._process_download(
            update, url, quality=quality, target_message=query.message, explicit_command=True
        )

    async def handle_text_message(
        self, update: Update, _context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        if not update.message or not update.message.text:
            return
        sender = getattr(update, "effective_user", None) or getattr(update.message, "from_user", None)
        if sender is not None and getattr(sender, "is_bot", False) is True:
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
        explicit_command: bool = False,
    ) -> None:
        message = target_message or update.message
        if not message:
            return

        detected = detect_platform(url)
        platform = detected.value
        chat_type = getattr(getattr(message, "chat", None), "type", "private")
        is_group = chat_type in {"group", "supergroup"}
        silent_group_generic = is_group and not explicit_command and detected == Platform.GENERIC

        cached = self.cache.get(url, quality)
        if cached:
            try:
                caption = f"✅ <b>{html.escape(cached.title)}</b>"
                if cached.media_type == "audio":
                    await message.reply_audio(audio=cached.file_id, caption=caption, parse_mode="HTML")
                elif cached.media_type == "photo":
                    await message.reply_photo(photo=cached.file_id, caption=caption, parse_mode="HTML")
                else:
                    await message.reply_video(
                        video=cached.file_id,
                        caption=caption,
                        supports_streaming=True,
                        parse_mode="HTML",
                    )
                self.stats.downloads_completed += 1
                return
            except Exception as exc:
                logger.debug("Cached file_id send failed, re-downloading: %s", exc)

        status_msg = None
        if not silent_group_generic:
            status_msg = await message.reply_text(
                f"⏳ Downloading from <b>{html.escape(platform)}</b>...",
                parse_mode="HTML",
            )

        result = None
        try:
            if not silent_group_generic:
                await message.chat.send_action(
                    ChatAction.UPLOAD_VOICE if quality == "audio" else ChatAction.UPLOAD_VIDEO
                )
            result = await self.downloader.download(url, quality=quality)

            if not result.success or not result.file_path:
                self.stats.downloads_failed += 1
                self.stats.last_error = f"[{platform}] {result.error or 'unknown'}"
                logger.warning("Download failed for %s: %s", url, result.error)
                if silent_group_generic or status_msg is None:
                    return
                if result.error and "not found or expired" in result.error.lower():
                    msg_text = f"❌ This {platform} link appears to be broken, deleted, or expired."
                else:
                    msg_text = (
                        f"❌ Couldn't download this {platform} link.\n"
                        "Please make sure it's public and try again, or use /quality <url> for a smaller resolution."
                    )
                await status_msg.edit_text(msg_text)
                return

            size_label = format_bytes(result.file_size)
            caption = f"✅ <b>{html.escape(result.title)}</b>"

            if status_msg is not None:
                await status_msg.edit_text(f"⬆️ Sending ({size_label})...")

            if result.media_type == "photos" and result.extra_files:
                media_group = []
                opened_files = []
                try:
                    for idx, img_path in enumerate(result.extra_files[:10]):
                        fp = open(img_path, "rb")
                        opened_files.append(fp)
                        media_group.append(
                            InputMediaPhoto(
                                media=fp,
                                caption=caption if idx == 0 else None,
                                parse_mode="HTML" if idx == 0 else None,
                            )
                        )
                    await message.reply_media_group(media=media_group)
                finally:
                    for fp in opened_files:
                        fp.close()
            elif result.media_type == "photo":
                with open(result.file_path, "rb") as media_fp:
                    sent = await message.reply_photo(
                        photo=media_fp,
                        caption=caption,
                        parse_mode="HTML",
                    )
                    if sent.photo:
                        self.cache.set(url, quality, sent.photo[-1].file_id, "photo", result.title, result.engine)
            else:
                with open(result.file_path, "rb") as media_fp:
                    if result.media_type == "audio":
                        sent = await message.reply_audio(
                            audio=media_fp,
                            title=result.title,
                            caption=caption,
                            parse_mode="HTML",
                        )
                        if sent.audio:
                            self.cache.set(url, quality, sent.audio.file_id, "audio", result.title, result.engine)
                    else:
                        video_kwargs: Dict[str, object] = {
                            "video": media_fp,
                            "caption": caption,
                            "supports_streaming": True,
                            "parse_mode": "HTML",
                        }
                        if result.width:
                            video_kwargs["width"] = result.width
                        if result.height:
                            video_kwargs["height"] = result.height
                        if result.duration:
                            video_kwargs["duration"] = result.duration

                        sent = await message.reply_video(**video_kwargs)
                        if sent.video:
                            self.cache.set(url, quality, sent.video.file_id, "video", result.title, result.engine)

            self.stats.downloads_completed += 1
            if status_msg is not None:
                await status_msg.delete()

        except Exception as exc:
            self.stats.downloads_failed += 1
            logger.exception("Error processing %s", url)
            if status_msg is not None:
                try:
                    await status_msg.edit_text("⚠️ Something went wrong. Please try again.")
                except Exception:
                    pass
        finally:
            if result is not None:
                result.cleanup()
