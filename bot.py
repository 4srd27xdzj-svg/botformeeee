"""Private Telegram bot: video downloads, profile lookup by ID and a block puzzle widget."""

import asyncio
import json
import logging
import os
import re
import sqlite3
import threading
import time
from contextlib import contextmanager, suppress
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Optional
from urllib.parse import urlparse

from aiohttp import ClientSession, ClientTimeout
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
GAME_DB = Path(os.getenv("GAME_DB") or "data/game_best.json")
GAME_CAPTION = (
    "🧩 Блок-пазл. Тапни фигуру внизу, потом клетку на поле, и тапни ещё раз, чтобы поставить. "
    "Собирай полные строки и столбцы."
)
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
    "🧩 /game — игра Блок-пазл прямо в сообщении.\n"
    "Чтобы подключить свою супергруппу, добавь туда бота как администратора "
    "и отправь /groupsearch_on в самой группе."
)

dp = Dispatcher()
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
logger = logging.getLogger(__name__)


class VideoTooLarge(Exception):
    pass


# ---------- Block puzzle HTML widget (Bot API 10.4) ----------
# The widget is drawn inside the message and has no network access. Its only way out is
# TelegramWidget.request(): at game over it sends "best:<score>", the bot keeps the record
# and writes it back into the widget's chat_data. Limit: 4096 bytes after zlib level 9.
GAME_WIDGET_HTML = """<style>
body{margin:0;padding:8px 10px max(10px,env(safe-area-inset-bottom));font:600 1em system-ui;user-select:none;-webkit-user-select:none}
#h{display:flex;justify-content:space-between;align-items:baseline;margin:0 2px 8px}
#h small,#m{color:var(--tg-theme-hint-color);font-weight:500}
#m{text-align:center;height:1.3em;margin-top:6px;font-size:.9em}
#m.y{color:var(--tg-theme-accent-text-color);font-weight:700}
#r{color:var(--tg-theme-link-color);font-size:.85em;padding:4px 0 4px 12px}
#b{display:grid;grid-template-columns:repeat(8,1fr);gap:3px;padding:4px;border-radius:12px;background:var(--tg-theme-secondary-bg-color);touch-action:none}
i{display:block;aspect-ratio:1;border-radius:5px;background:var(--tg-theme-bg-color)}
#b .f{background:var(--c);box-shadow:inset 0 -3px rgba(0,0,0,.22)}
#b .g{background:var(--c);box-shadow:inset 0 0 0 2px var(--tg-theme-text-color)}
#b .n{box-shadow:inset 0 0 0 2px var(--tg-theme-destructive-text-color)}
#b .w{box-shadow:inset 0 0 0 3px var(--tg-theme-text-color)}
#b .x{animation:z .3s forwards}
@keyframes z{to{transform:scale(0)}}
#t{display:flex;justify-content:space-around;align-items:center;height:92px;touch-action:none}
#t>div{display:grid;gap:2px;padding:7px;min-width:40px;min-height:40px;border-radius:10px;border:2px solid transparent}
#t .s{border-color:var(--tg-theme-button-color)}
#t i{width:12px;border-radius:3px;background:none}
#t i.f{background:var(--c)}
#t .u i.f{background:var(--tg-theme-hint-color)}
#o{display:none;text-align:center}
#o p{margin:4px 0 8px}
button{width:100%}
</style>
<div id=h><span>Счёт <span id=s>0</span></span><small>Рекорд <span id=bs>0</span><span id=r>↻</span></small></div>
<div id=b></div>
<div id=m></div>
<div id=t></div>
<div id=o><p id=ot></p><button onclick=ng()>Играть ещё</button></div>
<script>
const T=window.TelegramWidget||{},N=8,
C=['#f25f5c','#ff9f43','#f6c445','#4cd07d','#2ec4b6','#4d9de0','#9b6dff','#f06595'],
S=[[0],[0,1],[0,1,2],[0,1,2,3],[0,1,2,3,4],[0,1,10,11],[0,1,2,10,11,12,20,21,22],[0,1,2,10,11,12],[0,10,11],[0,10,20,21],[1,11,20,21],[0,1,2,11],[1,2,10,11],[0,1,11,12],[0,10,20,21,22],[0,11]],
$=d=>document.getElementById(d),b=$('b'),t=$('t'),cells=[],
R=n=>Math.random()*n|0,
hap=(f,v)=>{try{T.HapticFeedback[f](v)}catch(e){}};
let g,p,s,k,sel,gh,over,best=0,tm;
function ls(key,v){try{return v==null?localStorage.getItem(key):localStorage.setItem(key,v)}catch(e){}}
function cd(){try{return JSON.parse(T.chatData).best|0}catch(e){return 0}}
const dim=q=>[Math.max(...q.c.map(v=>v/10|0))+1,Math.max(...q.c.map(v=>v%10))+1],
fit=(q,r,c)=>q.c.every(v=>{const y=r+(v/10|0),x=c+v%10;return y>=0&&x>=0&&y<N&&x<N&&!g[y*N+x]}),
any=q=>{for(let i=0;i<64;i++)if(fit(q,i>>3,i&7))return 1};
function P(){let c=S[R(S.length)];for(let i=R(4);i--;){const q=c.map(v=>[v%10,-(v/10|0)]),a=Math.min(...q.map(x=>x[0])),m=Math.min(...q.map(x=>x[1]));c=q.map(([y,x])=>(y-a)*10+x-m)}return{c,k:R(8)}}
function deal(){for(let i=0;i<30;i++){p=[P(),P(),P()];if(p.some(any))return}}
function lines(a){const o=new Set;o.n=0;for(let i=0;i<N;i++){let r=1,c=1;for(let j=0;j<N;j++){if(!a[i*N+j])r=0;if(!a[j*N+i])c=0}if(r){o.n++;for(let j=0;j<N;j++)o.add(i*N+j)}if(c){o.n++;for(let j=0;j<N;j++)o.add(j*N+i)}}return o}
function save(){ls('g',JSON.stringify({g,p,s,k}))}
function next(){sel=p.findIndex(v=>v&&any(v));if(sel<0)sel=p.findIndex(v=>v);over=!p.some(v=>v&&any(v))}
function msg(x,y){const m=$('m');m.textContent=x;m.className=y?'y':'';clearTimeout(tm);if(y)tm=setTimeout(()=>msg(''),1500)}
function ng(){g=Array(64).fill(0);s=k=0;deal();gh=null;next();save();msg('Выбери фигуру и тапни клетку');draw()}
function draw(){
best=Math.max(best,cd(),s);$('s').textContent=s;$('bs').textContent=best;
const q=p[sel],gc={};let ok=0,cl=new Set;
if(gh&&q){ok=fit(q,gh[0],gh[1]);for(const v of q.c){const y=gh[0]+(v/10|0),x=gh[1]+v%10;if(y<N&&x<N)gc[y*N+x]=1}
if(ok){const a=g.slice();for(const i in gc)a[i]=1;cl=lines(a)}}
for(let i=0;i<64;i++){const e=cells[i],v=g[i];let c=v?'f':'',col=v?C[v-1]:'';
if(gc[i]){c=ok?'g':'n';if(ok)col=C[q.k]}if(cl.has(i))c+=' w';e.className=c;e.style.cssText=col?'--c:'+col:''}
t.innerHTML='';
p.forEach((q,j)=>{const d=document.createElement('div');if(q){const[h,w]=dim(q);d.style.cssText='grid-template-columns:repeat('+w+',12px)';
for(let i=0;i<h*10;i++)if(i%10<w){const e=document.createElement('i');if(q.c.includes(i)){e.className='f';e.style.cssText='--c:'+C[q.k]}d.appendChild(e)}
d.className=(j==sel?'s':'')+(any(q)?'':' u')}d.onclick=()=>pick(j);t.appendChild(d)});
t.style.display=over?'none':'';$('o').style.display=over?'block':'none';
if(over)$('ot').textContent='Ходов больше нет. Счёт: '+s}
function pick(j){if(over||!p[j])return;sel=j;gh=null;hap('selectionChanged');msg('Тапни клетку на поле');draw()}
function tap(i){const q=p[sel];if(over||!q)return;const[h,w]=dim(q);let r=i>>3,c=i&7;
if(gh&&q.c.some(v=>gh[0]+(v/10|0)==r&&gh[1]+v%10==c)&&fit(q,gh[0],gh[1]))return put();
gh=[Math.min(Math.max(r-(h-1>>1),0),N-h),Math.min(Math.max(c-(w-1>>1),0),N-w)];
hap('selectionChanged');msg(fit(q,gh[0],gh[1])?'Тапни ещё раз, чтобы поставить':'Сюда не помещается');draw()}
function put(){const q=p[sel];for(const v of q.c)g[(gh[0]+(v/10|0))*N+gh[1]+v%10]=q.k+1;p[sel]=null;gh=null;
let add=q.c.length;const L=lines(g),old={};
if(L.n){k++;add+=Math.round(10*L.n*L.n*(1+(k-1)/2));for(const i of L){old[i]=g[i];g[i]=0}if(g.every(v=>!v))add+=300;hap('notificationOccurred','success')}else{k=0;hap('impactOccurred','light')}
s+=add;if(p.every(v=>!v))deal();next();draw();
for(const i in old){cells[i].className='f x';cells[i].style.cssText='--c:'+C[old[i]-1]}
if(L.n){setTimeout(draw,320);msg(k>1?'Комбо ×'+k+'  +'+add:'+'+add,1)}else msg('')
if(over){hap('notificationOccurred','error');if(best>cd())try{T.request('best:'+best).catch(()=>{})}catch(e){}}
ls('b',best);save()}
for(let i=0;i<64;i++){const e=document.createElement('i');e.onclick=()=>tap(i);b.appendChild(e);cells.push(e)}
$('r').onclick=()=>{const r=$('r');if(r.textContent=='↻'){r.textContent='Точно?';setTimeout(()=>r.textContent='↻',3000)}else{r.textContent='↻';ng()}};
best=+ls('b')||0;
try{({g,p,s,k}=JSON.parse(ls('g')));if(g.length!=64)throw 0;next();draw()}catch(e){ng()}
T.onEvent&&T.onEvent('chatDataChanged',draw);T.ready&&T.ready()
</script>"""

_game_lock = threading.Lock()


class TelegramMethodError(Exception):
    pass


async def tg_call(method: str, **params):
    """Call a Bot API method directly: aiogram may not know the widget methods yet."""
    async with ClientSession(timeout=ClientTimeout(total=20)) as session:
        async with session.post(f"https://api.telegram.org/bot{TOKEN}/{method}", json=params) as response:
            payload = await response.json(content_type=None)
    if not payload.get("ok"):
        raise TelegramMethodError(payload.get("description") or f"HTTP {response.status}")
    return payload.get("result")


def read_best(user_id: int) -> int:
    with _game_lock:
        try:
            return int(json.loads(GAME_DB.read_text()).get(str(user_id), 0))
        except (OSError, ValueError, TypeError, AttributeError):
            return 0


def update_best(user_id: int, score: int) -> int:
    with _game_lock:
        try:
            records = json.loads(GAME_DB.read_text())
            if not isinstance(records, dict):
                records = {}
        except (OSError, ValueError):
            records = {}
        best = max(int(records.get(str(user_id), 0) or 0), score)
        records[str(user_id)] = best
        GAME_DB.parent.mkdir(parents=True, exist_ok=True)
        tmp = GAME_DB.with_suffix(".tmp")
        tmp.write_text(json.dumps(records))
        tmp.replace(GAME_DB)
        return best


async def send_game(message: Message) -> None:
    best = await asyncio.to_thread(read_best, message.from_user.id)
    try:
        await tg_call(
            "sendWidget", chat_id=message.chat.id, html=GAME_WIDGET_HTML, allow_queries=True,
            chat_data=json.dumps({"best": best}), caption=GAME_CAPTION,
        )
    except TelegramMethodError as exc:
        logger.warning("sendWidget failed: %s", exc)
        await message.answer(f"Telegram не принял виджет: {exc}")
    except Exception as exc:
        logger.error("sendWidget failed: %s", type(exc).__name__)
        await message.answer("Не удалось отправить игру. Попробуй позже.")


async def handle_widget_query(query: dict) -> None:
    query_id = query.get("id")
    if not query_id:
        return
    user = query.get("from") or {}
    answer = {"widget_query_id": query_id}
    match = re.fullmatch(r"best:([0-9]{1,7})", query.get("data") or "")
    best = None
    if match and is_allowed_user(int(user.get("id") or 0), user.get("username")):
        best = await asyncio.to_thread(update_best, int(user["id"]), int(match.group(1)))
        answer["data"] = str(best)
    try:
        await tg_call("answerWidgetQuery", **answer)
    except Exception as exc:
        logger.warning("answerWidgetQuery failed: %s", exc)
    chat_id = (query.get("chat") or {}).get("id")
    if best is not None and chat_id and query.get("message_id"):
        try:
            await tg_call(
                "editMessageWidgetData", chat_id=chat_id, message_id=query["message_id"],
                chat_data=json.dumps({"best": best}),
            )
        except Exception as exc:
            logger.warning("editMessageWidgetData failed: %s", exc)


@dp.update.outer_middleware()
async def widget_query_middleware(handler, update, data):
    query = getattr(update, "widget_query", None)
    if query is None:
        return await handler(update, data)
    if not isinstance(query, dict):  # newer aiogram versions parse it into an object
        query = query.model_dump(mode="json", by_alias=True, exclude_none=True)
    await handle_widget_query(query)


def is_allowed_user(user_id: int, username: Optional[str]) -> bool:
    if ALLOWED_USER_ID:
        return user_id == ALLOWED_USER_ID
    return bool(ALLOWED_USERNAME and (username or "").lower() == ALLOWED_USERNAME)


def is_owner(message: Message, *, private: bool = True) -> bool:
    user = message.from_user
    if user is None or message.sender_chat is not None or (private and message.chat.type != "private"):
        return False
    return is_allowed_user(user.id, user.username)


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


@dp.message(Command("game"))
async def game_command(message: Message) -> None:
    if is_owner(message):
        await send_game(message)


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
                BotCommand(command="game", description="Игра Блок-пазл"),
            ]
            await bot.set_my_commands(commands[:2])
            await bot.set_my_commands(commands, scope=BotCommandScopeAllPrivateChats())
        except TelegramAPIError as exc:
            logger.warning("Could not update Telegram command menu: %s", type(exc).__name__)
        cleanup = asyncio.create_task(prune_group_messages())
        try:
            allowed = [*dp.resolve_used_update_types(), "widget_query"]
            await dp.start_polling(bot, close_bot_session=False, allowed_updates=allowed)
        finally:
            cleanup.cancel()
            with suppress(asyncio.CancelledError):
                await cleanup


if __name__ == "__main__":
    asyncio.run(main())
