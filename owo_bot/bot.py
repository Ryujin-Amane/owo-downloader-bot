"""Telegram bot handlers for OWO Downloader Bot."""

from __future__ import annotations

import html
import logging
import uuid
from typing import Dict, Optional

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, InputMediaPhoto, Update
from telegram.constants import ChatAction
from telegram.error import Forbidden, TelegramError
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
from .utils import Platform, detect_platform, extract_first_url, extract_url_from_message, format_bytes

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
    "▸ <code>/dl &lt;url&gt;</code> — download in groups (even with Privacy Mode on)\n"
    "▸ <code>/quality &lt;url&gt;</code> — pick resolution or MP3\n"
    "▸ <code>/audio &lt;url&gt;</code> — extract MP3 audio\n"
    "▸ <code>/help</code> — usage guide"
)

HELP_TEXT = (
    "📖 <b>{bot_name} — Guide</b>\n"
    "━━━━━━━━━━━━━━━━━━━━\n"
    "1️⃣ <b>Instant Download:</b> Paste any link directly.\n"
    "2️⃣ <b>Group Chat Tip:</b> Make the bot Admin (or turn off Group Privacy in @BotFather) to auto-download pasted links, or use <code>/dl &lt;url&gt;</code> / reply to any link with <code>/dl</code>.\n"
    "3️⃣ <b>Pick Resolution:</b> <code>/quality &lt;url&gt;</code>\n"
    "4️⃣ <b>Audio Only:</b> <code>/audio &lt;url&gt;</code>\n\n"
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
        app.add_handler(CommandHandler(["dl", "download", "yt"], self.cmd_download))
        app.add_handler(CommandHandler("audio", self.cmd_audio))
        app.add_handler(CommandHandler("quality", self.cmd_quality))
        app.add_handler(CallbackQueryHandler(self.handle_quality_callback, pattern=r"^dl\|"))
        app.add_handler(
            MessageHandler((filters.TEXT | filters.CAPTION) & ~filters.COMMAND, self.handle_text_message)
        )
        return app

    def _store_pending_url(self, url: str) -> str:
        token = uuid.uuid4().hex[:10]
        self._pending_urls[token] = url
        if len(self._pending_urls) > 500:
            oldest_key = next(iter(self._pending_urls))
            self._pending_urls.pop(oldest_key, None)
        return token

    @staticmethod
    def _extract_command_or_reply_url(update: Update, context: ContextTypes.DEFAULT_TYPE) -> Optional[str]:
        raw_text = " ".join(context.args) if getattr(context, "args", None) else ""
        url = extract_first_url(raw_text)
        if url:
            return url
        msg = getattr(update, "message", None)
        reply = getattr(msg, "reply_to_message", None) if msg else None
        return extract_url_from_message(reply)

    async def cmd_start(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not update.message:
            return
        user = getattr(update, "effective_user", None) or getattr(update.message, "from_user", None)
        if user is not None and not getattr(user, "is_bot", False) and isinstance(getattr(user, "id", None), int):
            self.cache.mark_user_started(user.id)

        args = getattr(context, "args", None) or []
        if args:
            arg = str(args[0])
            if arg.startswith("dl_a_"):
                url = self._pending_urls.pop(arg[5:], None)
                if url:
                    await self._process_download(
                        update, url, quality="audio", explicit_command=True, context=context
                    )
                    return
            elif arg.startswith("dl_q_"):
                url = self._pending_urls.pop(arg[5:], None)
                if url:
                    await self._send_quality_picker(update.message, url)
                    return
            elif arg.startswith("dl_"):
                url = self._pending_urls.pop(arg[3:], None)
                if url:
                    await self._process_download(
                        update, url, quality="best", explicit_command=True, context=context
                    )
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

    async def _ensure_group_user_started(
        self,
        update: Update,
        context: Optional[ContextTypes.DEFAULT_TYPE],
        message,
        url: str,
        mode: str = "best",
    ) -> bool:
        """Require group users to have started the bot in DM first; prompt them if not."""
        chat_type = getattr(getattr(message, "chat", None), "type", "private")
        user = getattr(update, "effective_user", None) or getattr(message, "from_user", None)
        user_id = getattr(user, "id", None) if user is not None else None

        if chat_type == "private":
            if isinstance(user_id, int):
                self.cache.mark_user_started(user_id)
            return True

        if chat_type not in {"group", "supergroup"} or not isinstance(user_id, int):
            return True

        if self.cache.has_user_started(user_id):
            return True

        # Render free tier wipes /tmp SQLite on redeploy: verify via Telegram DM chat action
        bot = getattr(context, "bot", None) if context else None
        send_action_fn = getattr(bot, "send_chat_action", None) if bot else None
        if callable(send_action_fn):
            try:
                res = send_action_fn(chat_id=user_id, action=ChatAction.TYPING)
                if hasattr(res, "__await__"):
                    await res
                    self.cache.mark_user_started(user_id)
                    return True
            except Forbidden:
                pass
            except TelegramError as exc:
                err_txt = str(exc).lower()
                if "initiate" not in err_txt and "blocked" not in err_txt and "not found" not in err_txt:
                    # Transient network/timeout error -> don't block a potentially valid user
                    return True
            except TypeError:
                pass

        token = self._store_pending_url(url)
        prefix = "dl_a_" if mode == "audio" else ("dl_q_" if mode == "quality" else "dl_")
        bot_username = getattr(getattr(context, "bot", None), "username", None) if context else None
        if bot_username:
            kb = InlineKeyboardMarkup(
                [
                    [
                        InlineKeyboardButton(
                            "🚀 Start Bot & Download",
                            url=f"https://t.me/{bot_username}?start={prefix}{token}",
                        )
                    ]
                ]
            )
            await message.reply_text(
                "👋 Please start me in DM first so I can download videos for you!",
                reply_markup=kb,
            )
        else:
            await message.reply_text(
                "👋 Please open my DM and tap /start first, then send your link again!"
            )
        return False

    async def cmd_download(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not update.message:
            return
        url = self._extract_command_or_reply_url(update, context)
        if not url:
            await update.message.reply_text(
                "Usage: `/dl <url>` (or reply to a link with `/dl`)",
                parse_mode="Markdown",
            )
            return
        if not await self._ensure_group_user_started(update, context, update.message, url, mode="best"):
            return
        await self._process_download(
            update, url, quality="best", explicit_command=True, context=context
        )

    async def cmd_audio(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not update.message:
            return
        url = self._extract_command_or_reply_url(update, context)
        if not url:
            await update.message.reply_text("Usage: `/audio <url>`", parse_mode="Markdown")
            return
        if not await self._ensure_group_user_started(update, context, update.message, url, mode="audio"):
            return
        await self._process_download(
            update, url, quality="audio", explicit_command=True, context=context
        )

    async def _send_quality_picker(self, message, url: str) -> None:
        token = self._store_pending_url(url)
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
        await message.reply_text(
            f"Select download quality for *{platform}* link:",
            reply_markup=keyboard,
            parse_mode="Markdown",
        )

    async def cmd_quality(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not update.message:
            return
        url = self._extract_command_or_reply_url(update, context)
        if not url:
            await update.message.reply_text("Usage: `/quality <url>`", parse_mode="Markdown")
            return
        if not await self._ensure_group_user_started(update, context, update.message, url, mode="quality"):
            return
        await self._send_quality_picker(update.message, url)

    async def handle_quality_callback(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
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
            update,
            url,
            quality=quality,
            target_message=query.message,
            explicit_command=True,
            context=context,
        )

    async def handle_text_message(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        msg = getattr(update, "message", None)
        if not msg:
            return
        sender = getattr(update, "effective_user", None) or getattr(msg, "from_user", None)
        if sender is not None and getattr(sender, "is_bot", False) is True:
            return
        url = extract_url_from_message(msg)
        explicit = False
        if not url:
            # If user @mentioned the bot in a reply to a link message, extract from replied message
            reply = getattr(msg, "reply_to_message", None)
            bot_username = getattr(getattr(context, "bot", None), "username", None)
            raw_text = (getattr(msg, "text", None) or getattr(msg, "caption", None) or "").lower()
            if reply and bot_username and f"@{bot_username.lower()}" in raw_text:
                url = extract_url_from_message(reply)
                explicit = True
        if not url:
            return
        await self._process_download(update, url, quality="best", explicit_command=explicit, context=context)

    async def _process_download(
        self,
        update: Update,
        url: str,
        quality: str = "best",
        target_message=None,
        explicit_command: bool = False,
        context: Optional[ContextTypes.DEFAULT_TYPE] = None,
    ) -> None:
        message = target_message or update.message
        if not message:
            return

        detected = detect_platform(url)
        platform = detected.value
        chat_type = getattr(getattr(message, "chat", None), "type", "private")
        is_group = chat_type in {"group", "supergroup"}
        silent_group_generic = is_group and not explicit_command and detected == Platform.GENERIC

        if not silent_group_generic:
            if not await self._ensure_group_user_started(update, context, message, url, mode=quality):
                return

        cached = self.cache.get(url, quality)
        if cached:
            try:
                caption = f"✅ <b>{html.escape(cached.title)}</b>"
                await self._send_cached_to_chat(message, context, cached, caption, use_reply=True)
                self.stats.downloads_completed += 1
                return
            except TelegramError as exc:
                self.stats.last_error = f"CachedGroupSend: {exc}"
                logger.warning("Cached send failed in chat %s: %s", getattr(getattr(message, "chat", None), "id", "?"), exc)
                err_lower = str(exc).lower()
                # Expired/invalid file_id -> fall through and re-download
                if "wrong file identifier" in err_lower or "file_id" in err_lower:
                    pass
                elif is_group:
                    # Retry directly to group chat without reply_to_message_id (handles deleted msg / topic issues)
                    if not self._is_permission_error(exc):
                        try:
                            await self._send_cached_to_chat(message, context, cached, caption, use_reply=False)
                            self.stats.downloads_completed += 1
                            return
                        except TelegramError as direct_err:
                            self.stats.last_error = f"CachedDirectGroupSend: {direct_err}"
                            logger.warning("Cached direct group send failed: %s", direct_err)
                            exc = direct_err
                    if self._is_permission_error(exc) and await self._deliver_via_dm_fallback(
                        update, context, message, url, cached.file_id, cached.media_type, cached.title
                    ):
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
                try:
                    await message.chat.send_action(
                        ChatAction.UPLOAD_VOICE if quality == "audio" else ChatAction.UPLOAD_VIDEO
                    )
                except Exception:
                    pass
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
                try:
                    await status_msg.edit_text(f"⬆️ Sending ({size_label})...")
                except Exception:
                    pass

            try:
                await self._send_result_to_chat(message, context, result, url, quality, caption, use_reply=True)
            except TelegramError as send_err:
                self.stats.last_error = f"GroupSend: {send_err}"
                logger.warning("Upload failed in chat %s: %s", getattr(getattr(message, "chat", None), "id", "?"), send_err)
                if is_group:
                    final_err = send_err
                    if not self._is_permission_error(send_err):
                        try:
                            await self._send_result_to_chat(
                                message, context, result, url, quality, caption, use_reply=False
                            )
                            final_err = None
                        except TelegramError as direct_err:
                            self.stats.last_error = f"GroupDirectSend: {direct_err}"
                            logger.warning("Direct group upload failed: %s", direct_err)
                            final_err = direct_err

                    if final_err is not None:
                        if self._is_permission_error(final_err) and await self._deliver_file_via_dm_fallback(
                            update, context, message, url, result, caption, status_msg
                        ):
                            self.stats.downloads_completed += 1
                            return
                        raise final_err
                else:
                    raise send_err

            self.stats.downloads_completed += 1
            if status_msg is not None:
                try:
                    await status_msg.delete()
                except Exception:
                    pass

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

    @staticmethod
    def _is_permission_error(err: Exception) -> bool:
        msg = str(err).lower()
        return any(
            kw in msg
            for kw in (
                "right",
                "rights",
                "forbidden",
                "restricted",
                "permission",
                "chat_send_",
                "have no",
                "not enough",
            )
        )

    async def _send_cached_to_chat(
        self,
        message,
        context: Optional[ContextTypes.DEFAULT_TYPE],
        cached,
        caption: str,
        use_reply: bool = True,
    ) -> None:
        if use_reply:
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
            return

        bot = getattr(context, "bot", None) if context else None
        chat_id = getattr(getattr(message, "chat", None), "id", None)
        if not bot or chat_id is None:
            raise TelegramError("Cannot send direct message without bot/chat_id")
        thread_id = getattr(message, "message_thread_id", None)
        extra: Dict[str, object] = {"caption": caption, "parse_mode": "HTML"}
        if thread_id is not None:
            extra["message_thread_id"] = thread_id

        if cached.media_type == "audio":
            await bot.send_audio(chat_id=chat_id, audio=cached.file_id, **extra)
        elif cached.media_type == "photo":
            await bot.send_photo(chat_id=chat_id, photo=cached.file_id, **extra)
        else:
            await bot.send_video(chat_id=chat_id, video=cached.file_id, supports_streaming=True, **extra)

    async def _send_result_to_chat(
        self,
        message,
        context: Optional[ContextTypes.DEFAULT_TYPE],
        result,
        url: str,
        quality: str,
        caption: str,
        use_reply: bool = True,
    ) -> None:
        bot = getattr(context, "bot", None) if context else None
        chat_id = getattr(getattr(message, "chat", None), "id", None)
        thread_id = getattr(message, "message_thread_id", None)
        direct_extra: Dict[str, object] = {}
        if thread_id is not None:
            direct_extra["message_thread_id"] = thread_id

        if not use_reply and (not bot or chat_id is None):
            raise TelegramError("Cannot send direct message without bot/chat_id")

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
                if use_reply:
                    await message.reply_media_group(media=media_group)
                else:
                    await bot.send_media_group(chat_id=chat_id, media=media_group, **direct_extra)
            finally:
                for fp in opened_files:
                    fp.close()
            return

        if result.media_type == "photo":
            with open(result.file_path, "rb") as media_fp:
                if use_reply:
                    sent = await message.reply_photo(photo=media_fp, caption=caption, parse_mode="HTML")
                else:
                    sent = await bot.send_photo(
                        chat_id=chat_id, photo=media_fp, caption=caption, parse_mode="HTML", **direct_extra
                    )
                if sent.photo:
                    self.cache.set(url, quality, sent.photo[-1].file_id, "photo", result.title, result.engine)
            return

        with open(result.file_path, "rb") as media_fp:
            if result.media_type == "audio":
                if use_reply:
                    sent = await message.reply_audio(
                        audio=media_fp, title=result.title, caption=caption, parse_mode="HTML"
                    )
                else:
                    sent = await bot.send_audio(
                        chat_id=chat_id,
                        audio=media_fp,
                        title=result.title,
                        caption=caption,
                        parse_mode="HTML",
                        **direct_extra,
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

                if use_reply:
                    sent = await message.reply_video(**video_kwargs)
                else:
                    sent = await bot.send_video(chat_id=chat_id, **video_kwargs, **direct_extra)
                if sent.video:
                    self.cache.set(url, quality, sent.video.file_id, "video", result.title, result.engine)

    async def _deliver_via_dm_fallback(
        self,
        update: Update,
        context: Optional[ContextTypes.DEFAULT_TYPE],
        group_message,
        url: str,
        file_id: str,
        media_type: str,
        title: str,
    ) -> bool:
        """If a group forbids bot media, send cached file_id to user's DM or share a deep-link."""
        user = getattr(update, "effective_user", None)
        bot = getattr(context, "bot", None) if context else None
        if not bot or not user:
            return False
        caption = f"✅ <b>{html.escape(title)}</b>"
        try:
            if media_type == "audio":
                await bot.send_audio(chat_id=user.id, audio=file_id, caption=caption, parse_mode="HTML")
            elif media_type == "photo":
                await bot.send_photo(chat_id=user.id, photo=file_id, caption=caption, parse_mode="HTML")
            else:
                await bot.send_video(chat_id=user.id, video=file_id, caption=caption, supports_streaming=True, parse_mode="HTML")
            await group_message.reply_text("📩 Group media is restricted here — I sent it to your DM!")
            return True
        except Exception:
            bot_username = getattr(bot, "username", None)
            if bot_username:
                token = self._store_pending_url(url)
                kb = InlineKeyboardMarkup(
                    [[InlineKeyboardButton("📩 Get in DM", url=f"https://t.me/{bot_username}?start=dl_{token}")]]
                )
                await group_message.reply_text(
                    "🔒 This group restricts bot media uploads. Tap below to get it in DM:",
                    reply_markup=kb,
                )
                return True
            return False

    async def _deliver_file_via_dm_fallback(
        self,
        update: Update,
        context: Optional[ContextTypes.DEFAULT_TYPE],
        group_message,
        url: str,
        result,
        caption: str,
        status_msg,
    ) -> bool:
        """If a group forbids bot media, upload the downloaded file to user's DM instead."""
        user = getattr(update, "effective_user", None)
        bot = getattr(context, "bot", None) if context else None
        if not bot or not user or not result.file_path:
            return False
        try:
            with open(result.file_path, "rb") as media_fp:
                if result.media_type == "audio":
                    await bot.send_audio(chat_id=user.id, audio=media_fp, title=result.title, caption=caption, parse_mode="HTML")
                elif result.media_type == "photo":
                    await bot.send_photo(chat_id=user.id, photo=media_fp, caption=caption, parse_mode="HTML")
                else:
                    kwargs: Dict[str, object] = {
                        "chat_id": user.id,
                        "video": media_fp,
                        "caption": caption,
                        "supports_streaming": True,
                        "parse_mode": "HTML",
                    }
                    if result.width:
                        kwargs["width"] = result.width
                    if result.height:
                        kwargs["height"] = result.height
                    if result.duration:
                        kwargs["duration"] = result.duration
                    await bot.send_video(**kwargs)
            notice = "📩 Group media is restricted here — I sent the video to your DM!"
            if status_msg is not None:
                await status_msg.edit_text(notice)
            else:
                await group_message.reply_text(notice)
            return True
        except Exception:
            bot_username = getattr(bot, "username", None)
            if bot_username:
                token = self._store_pending_url(url)
                kb = InlineKeyboardMarkup(
                    [[InlineKeyboardButton("📩 Open in DM", url=f"https://t.me/{bot_username}?start=dl_{token}")]]
                )
                notice = "🔒 This group restricts bot media uploads. Start me in DM and tap below:"
                if status_msg is not None:
                    await status_msg.edit_text(notice, reply_markup=kb)
                else:
                    await group_message.reply_text(notice, reply_markup=kb)
                return True
            return False
