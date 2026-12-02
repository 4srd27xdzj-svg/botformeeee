"""Private Telegram bot for video downloads and profile lookup by ID."""

import asyncio
import logging
import os
import re
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Optional
from urllib.parse import urlparse

from aiogram import Bot, Dispatcher, F
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest, TelegramForbiddenError, TelegramNotFound
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.types import BotCommand, FSInputFile, InlineKeyboardButton, InlineKeyboardMarkup, Message, ReplyKeyboardRemove
from dotenv import load_dotenv
from yt_dlp import YoutubeDL
from yt_dlp.utils import DownloadError

load_dotenv()

TOKEN = os.getenv("BOT_TOKEN") or os.getenv("TELEGRAM_BOT_TOKEN", "")
PROXY_URL = os.getenv("PROXY_URL")
ALLOWED_USERNAME = os.getenv("ALLOWED_USERNAME", "temachooo").lstrip("@").lower()
ALLOWED_USER_ID = int(os.getenv("ALLOWED_USER_ID") or "0")
MAX_FILE_SIZE_MB = int(os.getenv("MAX_FILE_SIZE_MB", "49"))
MAX_FILE_SIZE = MAX_FILE_SIZE_MB * 1024 * 1024
MAX_USER_ID = (1 << 40) - 1
VIDEO_HOSTS = {
    "tiktok.com", "www.tiktok.com", "vm.tiktok.com", "vt.tiktok.com",
    "youtube.com", "www.youtube.com", "m.youtube.com", "youtu.be",
}
URL_RE = re.compile(r"https?://[^\s<>]+", re.IGNORECASE)
NUMBER_RE = re.compile(r"[+-]?[0-9]+")
HELP = (
    "🎬 Пришли ссылку на TikTok или YouTube — отправлю видео файлом.\n"
    "🔎 Пришли Telegram ID отдельным сообщением или напиши /id 123456789 — "
    "попробую найти профиль."
)

dp = Dispatcher()
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
logger = logging.getLogger(__name__)


class VideoTooLarge(Exception):
    pass


def is_owner(message: Message) -> bool:
    user = message.from_user
    if user is None or message.chat.type != "private":
        return False
    if ALLOWED_USER_ID:
        return user.id == ALLOWED_USER_ID
    return bool(ALLOWED_USERNAME and (user.username or "").lower() == ALLOWED_USERNAME)


def get_supported_url(text: str) -> Optional[str]:
    for match in URL_RE.finditer(text):
        url = match.group().rstrip(".,!?)\"]}»")
        try:
            parsed = urlparse(url)
            if parsed.hostname in VIDEO_HOSTS and parsed.username is None and parsed.port in (None, 80, 443):
                return url
        except ValueError:
            continue
    return None


def download_video(url: str, destination: Path) -> tuple[Path, str]:
    options = {
        "outtmpl": str(destination / "%(id)s.%(ext)s"),
        "format": "bv*+ba/b",
        "merge_output_format": "mp4",
        "noplaylist": True,
        "quiet": True,
        "no_warnings": True,
        "max_filesize": MAX_FILE_SIZE,
        "socket_timeout": 30,
        "retries": 2,
    }
    if PROXY_URL:
        options["proxy"] = PROXY_URL
    with YoutubeDL(options) as ydl:
        info = ydl.extract_info(url, download=True)
        candidates = [
            path for path in destination.iterdir()
            if path.is_file() and path.stem == info["id"] and path.suffix not in {".part", ".ytdl", ".temp"}
        ]
        if not candidates:
            raise FileNotFoundError("yt-dlp did not create a complete video")
        video_path = max(candidates, key=lambda path: path.stat().st_size)
        if video_path.stat().st_size > MAX_FILE_SIZE:
            raise VideoTooLarge
        return video_path, info.get("title") or "video"


async def lookup_user(message: Message, raw_id: str) -> None:
    if not re.fullmatch(r"[0-9]{1,13}", raw_id) or not 1 <= int(raw_id) <= MAX_USER_ID:
        await message.answer("Нужен положительный числовой ID пользователя. Пример: /id 123456789")
        return

    user_id = int(raw_id)
    try:
        chat = await message.bot.get_chat(user_id)
    except (TelegramBadRequest, TelegramForbiddenError, TelegramNotFound):
        chat = None
    except TelegramAPIError:
        await message.answer("Telegram временно не отвечает на запрос. Попробуй позже.")
        return

    if chat is None or chat.type != "private":
        text = f"Telegram не показал боту профиль с ID {user_id}. Это не значит, что аккаунт не существует."
        url = f"tg://user?id={user_id}"
    else:
        name = " ".join(part for part in (chat.first_name, chat.last_name) if part) or "Имя недоступно"
        username = f"@{chat.username}" if chat.username else "не указан"
        text = f"Имя: {name}\nID: {user_id}\nЮзернейм: {username}"
        url = f"https://t.me/{chat.username}" if chat.username else f"tg://user?id={user_id}"

    keyboard = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="Открыть профиль", url=url)]])
    try:
        await message.answer(text, reply_markup=keyboard)
    except TelegramBadRequest:
        await message.answer(text + "\nTelegram не разрешил добавить кнопку для этого ID.")


@dp.message(CommandStart())
@dp.message(Command("help"))
async def show_help(message: Message) -> None:
    if is_owner(message):
        await message.answer(f"{HELP}\n\nТвой Telegram ID: {message.from_user.id}", reply_markup=ReplyKeyboardRemove())


@dp.message(Command("id"))
async def id_command(message: Message, command: CommandObject) -> None:
    if is_owner(message):
        await lookup_user(message, (command.args or "").strip())


@dp.message(F.text)
async def handle_text(message: Message) -> None:
    if not is_owner(message):
        return
    text = (message.text or "").strip()
    if NUMBER_RE.fullmatch(text):
        await lookup_user(message, text)
        return

    url = get_supported_url(text)
    if not url:
        await message.answer(HELP, reply_markup=ReplyKeyboardRemove())
        return

    status = await message.answer("Скачиваю видео…")
    with TemporaryDirectory(prefix="media_bot_") as tmp_dir:
        try:
            path, title = await asyncio.to_thread(download_video, url, Path(tmp_dir))
        except VideoTooLarge:
            await status.edit_text(f"Видео слишком большое для отправки ботом (лимит {MAX_FILE_SIZE_MB} МБ).")
            return
        except (DownloadError, FileNotFoundError):
            logger.info("Download failed")
            await status.edit_text("Не удалось скачать видео. Проверь ссылку, доступ к ролику и его размер.")
            return
        except Exception as exc:
            logger.error("Unexpected download error: %s", type(exc).__name__)
            await status.edit_text("Не удалось обработать видео. Попробуй позже.")
            return

        clean_title = re.sub(r'[\\/:*?"<>|\n\r]+', "_", title).strip(" ._")[:80] or "video"
        try:
            await status.edit_text("Отправляю файл…")
            await message.answer_document(FSInputFile(path, filename=clean_title + path.suffix))
        except TelegramAPIError:
            await status.edit_text("Видео скачалось, но Telegram не принял файл.")
            return
        await status.edit_text("Готово.")


async def main() -> None:
    if not TOKEN or TOKEN == "123456789:replace_with_your_token":
        raise RuntimeError("Set BOT_TOKEN before starting the bot.")
    async with Bot(TOKEN) as bot:
        try:
            await bot.set_my_commands([
                BotCommand(command="start", description="Как пользоваться ботом"),
                BotCommand(command="id", description="Найти профиль по Telegram ID"),
            ])
        except TelegramAPIError as exc:
            logger.warning("Could not update Telegram command menu: %s", type(exc).__name__)
        await dp.start_polling(bot, close_bot_session=False)


if __name__ == "__main__":
    asyncio.run(main())
