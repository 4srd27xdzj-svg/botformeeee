"""Private Telegram bot for video downloads and profile lookup by ID."""

import asyncio
import logging
import os
import re
import sqlite3
import time
from contextlib import contextmanager, suppress
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Optional
from urllib.parse import urlparse

from aiogram import Bot, Dispatcher, F
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest, TelegramForbiddenError, TelegramNotFound
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.types import (
    BotCommand, BotCommandScopeAllPrivateChats, ChatMemberUpdated, FSInputFile,
    InlineKeyboardButton, InlineKeyboardMarkup, LinkPreviewOptions, Message, ReplyKeyboardRemove,
)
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
GROUP_SEARCH_DB = Path(os.getenv("GROUP_SEARCH_DB") or "data/group_search.sqlite3")
GROUP_SEARCH_DAYS = 30
GROUP_SEARCH_LIMIT = 15
GROUP_TYPES = {"group", "supergroup"}
VIDEO_HOSTS = {
    "tiktok.com", "www.tiktok.com", "vm.tiktok.com", "vt.tiktok.com",
    "youtube.com", "www.youtube.com", "m.youtube.com", "youtu.be",
}
URL_RE = re.compile(r"https?://[^\s<>]+", re.IGNORECASE)
NUMBER_RE = re.compile(r"[+-]?[0-9]+")
HELP = (
    "🎬 Пришли ссылку на TikTok или YouTube — отправлю видео файлом.\n"
    "🔎 Пришли Telegram ID отдельным сообщением или напиши /id 123456789 — "
    "попробую найти профиль.\n"
    "🔗 /find 123456789 — найти участника и его сообщения в подключённых группах.\n"
    "Чтобы подключить свою супергруппу, добавь туда бота как администратора "
    "и отправь /groupsearch_on в самой группе."
)

dp = Dispatcher()
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
logger = logging.getLogger(__name__)


class VideoTooLarge(Exception):
    pass


def is_owner(message: Message, *, private: bool = True) -> bool:
    user = message.from_user
    if user is None or message.sender_chat is not None or (private and message.chat.type != "private"):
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
        text = (f"Telegram не показал боту профиль с ID {user_id}. Это не значит, что аккаунт не существует.\n"
                f"Поиск в подключённых группах: /find {user_id}")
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


@contextmanager
def group_db():
    GROUP_SEARCH_DB.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(GROUP_SEARCH_DB)
    try:
        with conn:
            conn.execute("PRAGMA foreign_keys = ON")
            conn.execute("""
                CREATE TABLE IF NOT EXISTS search_groups (
                    chat_id INTEGER PRIMARY KEY,
                    owner_id INTEGER NOT NULL,
                    enabled_at INTEGER NOT NULL
                )
            """)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS search_messages (
                    chat_id INTEGER NOT NULL REFERENCES search_groups(chat_id) ON DELETE CASCADE,
                    message_id INTEGER NOT NULL,
                    user_id INTEGER NOT NULL,
                    sent_at INTEGER NOT NULL,
                    thread_id INTEGER,
                    PRIMARY KEY (chat_id, message_id)
                )
            """)
            conn.execute("""
                CREATE INDEX IF NOT EXISTS search_by_author
                ON search_messages (chat_id, user_id, message_id DESC)
            """)
            yield conn
    finally:
        conn.close()


def register_group(chat_id: int, owner_id: int) -> bool:
    with group_db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        if conn.execute(
            "SELECT COUNT(*) FROM search_groups WHERE owner_id = ? AND chat_id != ?", (owner_id, chat_id)
        ).fetchone()[0] >= GROUP_SEARCH_LIMIT:
            return False
        conn.execute(
            "DELETE FROM search_groups WHERE chat_id = ? AND owner_id != ?", (chat_id, owner_id)
        )
        conn.execute(
            "INSERT OR IGNORE INTO search_groups VALUES (?, ?, ?)", (chat_id, owner_id, int(time.time()))
        )
        return True


def remove_group(chat_id: int, owner_id: int) -> bool:
    with group_db() as conn:
        return bool(conn.execute(
            "DELETE FROM search_groups WHERE chat_id = ? AND owner_id = ?", (chat_id, owner_id)
        ).rowcount)


def cutoff() -> int:
    return int(time.time()) - GROUP_SEARCH_DAYS * 86400


def record_group_message(chat_id, message_id, user_id, sent_at, thread_id) -> None:
    with group_db() as conn:
        conn.execute(
            """INSERT OR IGNORE INTO search_messages
               SELECT chat_id, ?, ?, ?, ? FROM search_groups
               WHERE chat_id = ? AND enabled_at <= ? AND ? >= ?""",
            (message_id, user_id, sent_at, thread_id, chat_id, sent_at, sent_at, cutoff()),
        )


def query_group_messages(owner_id: int, user_id: int):
    with group_db() as conn:
        groups = {}
        for (chat_id,) in conn.execute(
            "SELECT chat_id FROM search_groups WHERE owner_id = ? ORDER BY enabled_at DESC",
            (owner_id,),
        ):
            groups[chat_id] = conn.execute(
                """SELECT message_id, thread_id FROM search_messages
                   WHERE chat_id = ? AND user_id = ? AND sent_at >= ?
                   ORDER BY message_id DESC LIMIT 3""",
                (chat_id, user_id, cutoff()),
            ).fetchall()
        return groups


async def prune_group_messages() -> None:
    def prune():
        with group_db() as conn:
            conn.execute("DELETE FROM search_messages WHERE sent_at < ?", (cutoff(),))

    while True:
        try:
            if GROUP_SEARCH_DB.exists():
                await asyncio.to_thread(prune)
        except sqlite3.Error:
            logger.warning("Could not prune expired group message references")
        await asyncio.sleep(3600)


def is_admin(member) -> bool:
    return member.status in {"creator", "administrator"}


def is_member(member) -> bool:
    return member.status in {"creator", "administrator", "member"} or (
        member.status == "restricted" and member.is_member
    )


def group_links(chat, posts):
    public = f"https://t.me/{chat.username}" if chat.username else None
    # Telegram encodes supergroup IDs for the Bot API by subtracting 10^12.
    base = public or f"https://t.me/c/{-chat.id - 10**12}"
    return public, [
        f"{base}/{thread_id}/{message_id}" if thread_id and thread_id != message_id
        else f"{base}/{message_id}"
        for message_id, thread_id in posts
    ]


@dp.message(F.chat.type.in_(GROUP_TYPES), Command("groupsearch_on", "groupsearch_off"))
async def configure_group_search(message: Message, command: CommandObject) -> None:
    if not is_owner(message, private=False):
        return
    chat_id, owner_id = message.chat.id, message.from_user.id
    if command.command == "groupsearch_off":
        if await asyncio.to_thread(remove_group, chat_id, owner_id):
            await message.answer("Поиск выключен. Сохранённые ссылки этой группы удалены.")
        return
    if message.chat.type != "supergroup":
        await message.answer("Подключить можно только супергруппу: Telegram не даёт ссылок на сообщения обычных групп.")
        return
    try:
        bot_member = await message.bot.get_chat_member(chat_id, message.bot.id)
        owner_member = await message.bot.get_chat_member(chat_id, owner_id) if is_admin(bot_member) else None
        chat = await message.bot.get_chat(chat_id) if owner_member and is_admin(owner_member) else None
    except TelegramAPIError:
        owner_member = None
        chat = None
    if owner_member is None or not is_admin(owner_member) or chat is None:
        await message.answer("Для подключения администратором группы должен быть и ты, и бот.")
        return
    if chat.has_protected_content:
        await message.answer("Эта группа защищает сообщения от пересылки. Поиск здесь не включён.")
        return
    # Explain indexing in the group before retaining any references.
    await message.answer(
        "Администратор запрашивает поиск по ID в этой группе. "
        "Бот сохраняет только ID и ссылки на новые сообщения на 30 дней, без текста и файлов. "
        "Результаты доступны подключившему администратору. Отключение: /groupsearch_off."
    )
    if not await asyncio.to_thread(register_group, chat_id, owner_id):
        await message.answer(f"Уже подключено {GROUP_SEARCH_LIMIT} групп. Сначала отключи одну.")


@dp.message(F.chat.type == "supergroup")
async def capture_group_message(message: Message) -> None:
    user = message.from_user
    if (
        user is None or user.is_bot or message.sender_chat is not None
        or message.has_protected_content or message.message_id <= 0
        or not (message.text or message.caption or message.photo or message.video
                or message.document or message.animation or message.audio
                or message.voice or message.video_note or message.sticker)
    ):
        return
    if not GROUP_SEARCH_DB.exists():
        return
    await asyncio.to_thread(
        record_group_message, message.chat.id, message.message_id, user.id,
        int(message.date.timestamp()), message.message_thread_id if message.is_topic_message else None,
    )


@dp.my_chat_member(F.chat.type == "supergroup")
async def revoke_group_search(update: ChatMemberUpdated) -> None:
    if is_admin(update.new_chat_member) or not GROUP_SEARCH_DB.exists():
        return

    def remove():
        with group_db() as conn:
            conn.execute("DELETE FROM search_groups WHERE chat_id = ?", (update.chat.id,))

    await asyncio.to_thread(remove)


@dp.message(Command("find"))
async def find_command(message: Message, command: CommandObject) -> None:
    if not is_owner(message):
        return
    raw_id = (command.args or "").strip()
    if not re.fullmatch(r"[0-9]{1,13}", raw_id) or not 1 <= int(raw_id) <= MAX_USER_ID:
        await message.answer("Укажи числовой ID: /find 123456789")
        return
    user_id = int(raw_id)
    owner_id = message.from_user.id
    groups = await asyncio.to_thread(query_group_messages, owner_id, user_id) if GROUP_SEARCH_DB.exists() else {}
    if not groups:
        await message.answer("Нет подключённых групп. Добавь бота в свою супергруппу как администратора "
                             "и отправь там /groupsearch_on.")
        return

    async def find_in_group(chat_id, posts):
        async with concurrency:
            try:
                bot_member = await message.bot.get_chat_member(chat_id, message.bot.id)
                if not is_admin(bot_member):
                    return None, False
                owner_member = await message.bot.get_chat_member(chat_id, owner_id)
                if not is_admin(owner_member):
                    return None, False
                chat = await message.bot.get_chat(chat_id)
                if chat.type != "supergroup" or chat.has_protected_content:
                    return None, False
                try:
                    member = is_member(await message.bot.get_chat_member(chat_id, user_id))
                except (TelegramBadRequest, TelegramForbiddenError, TelegramNotFound):
                    member = False
                if member or posts:
                    return (chat, member, posts), False
                return None, False
            except (TelegramBadRequest, TelegramForbiddenError, TelegramNotFound):
                return None, False
            except TelegramAPIError:
                return None, True

    concurrency = asyncio.Semaphore(3)
    results = await asyncio.gather(*(find_in_group(chat_id, posts) for chat_id, posts in groups.items()))
    found = False
    for match, _ in results:
        if match is None:
            continue
        found = True
        chat, member, posts = match
        public, links = group_links(chat, posts)
        status = "Сейчас участник" if member else "Есть сообщения; текущее участие не подтверждено"
        lines = [chat.title or "Супергруппа", status]
        if public:
            lines.append(f"Чат: {public}")
        elif links:
            lines.append("Закрытая группа: ссылка на сообщение откроет чат, если у тебя есть доступ.")
        else:
            lines.append("У закрытой группы нет публичной ссылки.")
        lines.extend(f"Сообщение {number}: {link}" for number, link in enumerate(links, 1))
        if not links:
            lines.append("Бот пока не видел сообщений этого пользователя.")
        await message.answer("\n".join(lines), link_preview_options=LinkPreviewOptions(is_disabled=True))
    partial = any(failed for _, failed in results)
    if not found:
        await message.answer("Нет совпадений в доступных подключённых группах." + (
            " Часть групп временно не удалось проверить." if partial else ""
        ))
    elif partial:
        await message.answer("Часть групп временно не удалось проверить.")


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
            commands = [
                BotCommand(command="start", description="Как пользоваться ботом"),
                BotCommand(command="id", description="Найти профиль по Telegram ID"),
                BotCommand(command="find", description="Найти сообщения в подключённых группах"),
            ]
            await bot.set_my_commands(commands[:2])
            await bot.set_my_commands(commands, scope=BotCommandScopeAllPrivateChats())
        except TelegramAPIError as exc:
            logger.warning("Could not update Telegram command menu: %s", type(exc).__name__)
        cleanup = asyncio.create_task(prune_group_messages())
        try:
            await dp.start_polling(bot, close_bot_session=False)
        finally:
            cleanup.cancel()
            with suppress(asyncio.CancelledError):
                await cleanup


if __name__ == "__main__":
    asyncio.run(main())
