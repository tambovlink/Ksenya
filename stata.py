"""
Статистика Tambov LINK.
Сохраняет агрегируемые события в Turso через существующий db.py.
Сообщения не сохраняются целиком — только тип, длина, число слов и метаданные.
"""
import logging
import re
from datetime import datetime, timedelta, timezone
from html import escape

import db
from telegram import Update
from telegram.constants import ChatMemberStatus, ParseMode
from telegram.ext import CommandHandler, ContextTypes, MessageHandler, ChatMemberHandler, filters

logger = logging.getLogger(__name__)

MSK = timezone(timedelta(hours=3), name="MSK")
_WORD_RE = re.compile(r"[^\W_]+(?:[-'][^\W_]+)*", re.UNICODE)
_INIT_DONE = False


def _now():
    return datetime.now(MSK)


def _day(ts=None):
    return datetime.fromtimestamp(ts, MSK).strftime("%Y-%m-%d") if ts else _now().strftime("%Y-%m-%d")


async def init_db():
    """Идемпотентная миграция: существующие таблицы бота не меняются."""
    global _INIT_DONE
    await db._exec_required("""
        CREATE TABLE IF NOT EXISTS link_stats_messages (
            chat_id INTEGER NOT NULL,
            message_id INTEGER NOT NULL,
            user_id INTEGER NOT NULL,
            day TEXT NOT NULL,
            ts INTEGER NOT NULL,
            username TEXT,
            first_name TEXT,
            kind TEXT NOT NULL,
            chars INTEGER NOT NULL DEFAULT 0,
            words INTEGER NOT NULL DEFAULT 0,
            is_command INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (chat_id, message_id)
        )
    """)
    await db._exec_required("""
        CREATE INDEX IF NOT EXISTS idx_link_stats_messages_day
        ON link_stats_messages(chat_id, day)
    """)
    await db._exec_required("""
        CREATE INDEX IF NOT EXISTS idx_link_stats_messages_user_day
        ON link_stats_messages(chat_id, user_id, day)
    """)
    await db._exec_required("""
        CREATE TABLE IF NOT EXISTS link_stats_members (
            chat_id INTEGER NOT NULL,
            day TEXT NOT NULL,
            ts INTEGER NOT NULL,
            member_count INTEGER NOT NULL,
            PRIMARY KEY (chat_id, day, ts)
        )
    """)
    await db._exec_required("""
        CREATE INDEX IF NOT EXISTS idx_link_stats_members_day
        ON link_stats_members(chat_id, day, ts)
    """)
    await db._exec_required("""
        CREATE TABLE IF NOT EXISTS link_stats_member_events (
            event_id TEXT PRIMARY KEY,
            chat_id INTEGER NOT NULL,
            user_id INTEGER NOT NULL,
            day TEXT NOT NULL,
            ts INTEGER NOT NULL,
            action TEXT NOT NULL,
            username TEXT,
            first_name TEXT
        )
    """)
    await db._exec_required("""
        CREATE INDEX IF NOT EXISTS idx_link_stats_member_events_day
        ON link_stats_member_events(chat_id, day, action)
    """)
    _INIT_DONE = True
    logger.info("link statistics tables ready")


def _message_kind(message):
    if message.text is not None:
        return "text"
    if message.photo:
        return "photo"
    if message.video:
        return "video"
    if message.animation:
        return "animation"
    if message.voice:
        return "voice"
    if message.video_note:
        return "video_note"
    if message.audio:
        return "audio"
    if message.document:
        return "document"
    if message.sticker:
        return "sticker"
    if message.location or message.venue:
        return "location"
    if message.contact:
        return "contact"
    if message.poll:
        return "poll"
    if message.dice:
        return "dice"
    if message.reply_to_message:
        return "other"
    return "other"


async def track_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Фиксирует одно сообщение участника; PK защищает от дублей."""
    message = update.effective_message
    chat = update.effective_chat
    user = update.effective_user
    if not message or not chat or not user or user.is_bot:
        return
    if message.sender_chat:
        return
    content = (message.text or message.caption or "").strip()
    words = len(_WORD_RE.findall(content))
    is_command = bool(message.text and message.text.startswith("/"))
    kind = _message_kind(message)
    try:
        await db._exec(
            """INSERT OR IGNORE INTO link_stats_messages
               (chat_id,message_id,user_id,day,ts,username,first_name,kind,chars,words,is_command)
               VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
            [
                int(chat.id), int(message.message_id), int(user.id),
                _day(message.date.timestamp()), int(message.date.timestamp()),
                (user.username or "")[:64], (user.first_name or "")[:128],
                kind, len(content), words, 1 if is_command else 0,
            ],
        )
    except Exception:
        logger.exception("stats: failed to store message event")


async def track_service_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Подсчёт вступлений/выходов по сервисным сообщениям."""
    msg = update.effective_message
    chat = update.effective_chat
    if not msg or not chat:
        return
    now = int(msg.date.timestamp())
    people = []
    action = None
    if msg.new_chat_members:
        people = msg.new_chat_members
        action = "join"
    elif msg.left_chat_member:
        people = [msg.left_chat_member]
        action = "leave"
    if not action:
        return
    for person in people:
        if person.is_bot:
            continue
        event_id = f"member:{chat.id}:{person.id}:{action}:{_day(now)}"
        try:
            await db._exec(
                """INSERT OR IGNORE INTO link_stats_member_events
                   (event_id,chat_id,user_id,day,ts,action,username,first_name)
                   VALUES(?,?,?,?,?,?,?,?)""",
                [event_id, int(chat.id), int(person.id), _day(now), now, action,
                 (person.username or "")[:64], (person.first_name or "")[:128],
            ],
            )
        except Exception:
            logger.exception("stats: failed to store join/leave service event")
    # Service updates are recorded separately and are not message-counted.


async def track_chat_member(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Записывает переходы статусов, если Telegram прислал chat_member update."""
    change = update.chat_member
    if not change:
        return
    chat = change.chat
    user = change.new_chat_member.user
    if user.is_bot:
        return
    old = change.old_chat_member.status
    new = change.new_chat_member.status
    active = {ChatMemberStatus.MEMBER, ChatMemberStatus.ADMINISTRATOR, ChatMemberStatus.OWNER}
    action = None
    if old not in active and new in active:
        action = "join"
    elif old in active and new in {ChatMemberStatus.LEFT, ChatMemberStatus.BANNED}:
        action = "leave"
    if not action:
        return
    now = int(_now().timestamp())
    event_id = f"member:{chat.id}:{user.id}:{action}:{_day(now)}"
    try:
        await db._exec(
            """INSERT OR IGNORE INTO link_stats_member_events
               (event_id,chat_id,user_id,day,ts,action,username,first_name)
               VALUES(?,?,?,?,?,?,?,?)""",
            [event_id, int(chat.id), int(user.id), _day(now), now, action,
             (user.username or "")[:64], (user.first_name or "")[:128],
            ],
        )
    except Exception:
        logger.exception("stats: failed to store chat-member event")


async def snapshot_members_job(context: ContextTypes.DEFAULT_TYPE):
    chat_id = int(context.bot_data.get("link_stats_chat_id", 0))
    if not chat_id:
        return
    try:
        count = await context.bot.get_chat_member_count(chat_id)
        now = int(_now().timestamp())
        await db._exec(
            """INSERT OR IGNORE INTO link_stats_members(chat_id,day,ts,member_count)
               VALUES(?,?,?,?)""",
            [chat_id, _day(now), now, int(count)],
        )
    except Exception:
        logger.warning("stats: member count snapshot failed", exc_info=True)


async def _scalar(sql, params):
    result = await db._exec(sql, params)
    if getattr(result, "error", False) or not result.rows:
        return 0
    return int(result.rows[0][0] or 0)


async def _rows(sql, params):
    result = await db._exec(sql, params)
    if getattr(result, "error", False):
        return []
    return result.rows or []


async def cmd_stats(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = update.effective_message
    user = update.effective_user
    chat = update.effective_chat
    if not msg or not user:
        return
    admin_id = int(context.bot_data.get("link_stats_admin_id", 0))
    if not admin_id or user.id != admin_id:
        await msg.reply_text("⛔ Эта статистика доступна только администратору.")
        return
    chat_id = int(context.bot_data.get("link_stats_chat_id", chat.id if chat else 0))
    if not chat_id:
        await msg.reply_text("Не задан CHAT_ID.")
        return

    # /stat 2026-12-06 — дата; без аргумента — сегодня по Москве.
    day = _day()
    if context.args:
        requested = context.args[0]
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", requested):
            await msg.reply_text("Формат: /stat или /stat YYYY-MM-DD")
            return
        try:
            datetime.strptime(requested, "%Y-%m-%d")
        except ValueError:
            await msg.reply_text("Дата некорректна.")
            return
        day = requested

    total = await _scalar(
        "SELECT COUNT(*) FROM link_stats_messages WHERE chat_id=? AND day=?",
        [chat_id, day],
    )
    active = await _scalar(
        "SELECT COUNT(DISTINCT user_id) FROM link_stats_messages WHERE chat_id=? AND day=?",
        [chat_id, day],
    )
    texts = await _scalar(
        "SELECT COUNT(*) FROM link_stats_messages WHERE chat_id=? AND day=? AND kind='text'",
        [chat_id, day],
    )
    commands = await _scalar(
        "SELECT COUNT(*) FROM link_stats_messages WHERE chat_id=? AND day=? AND is_command=1",
        [chat_id, day],
    )
    chars = await _scalar(
        "SELECT COALESCE(SUM(chars),0) FROM link_stats_messages WHERE chat_id=? AND day=?",
        [chat_id, day],
    )
    words = await _scalar(
        "SELECT COALESCE(SUM(words),0) FROM link_stats_messages WHERE chat_id=? AND day=?",
        [chat_id, day],
    )
    joins = await _scalar(
        "SELECT COUNT(*) FROM link_stats_member_events WHERE chat_id=? AND day=? AND action='join'",
        [chat_id, day],
    )
    leaves = await _scalar(
        "SELECT COUNT(*) FROM link_stats_member_events WHERE chat_id=? AND day=? AND action='leave'",
        [chat_id, day],
    )
    member_rows = await _rows(
        "SELECT member_count FROM link_stats_members WHERE chat_id=? ORDER BY ts DESC LIMIT 1",
        [chat_id],
    )
    member_count = int(member_rows[0][0]) if member_rows else None
    kinds = await _rows(
        """SELECT kind,COUNT(*) n FROM link_stats_messages
           WHERE chat_id=? AND day=? GROUP BY kind ORDER BY n DESC""",
        [chat_id, day],
    )
    top = await _rows(
        """SELECT user_id,COALESCE(NULLIF(username,''),NULLIF(first_name,''),'Участник'),COUNT(*) n
           FROM link_stats_messages WHERE chat_id=? AND day=?
           GROUP BY user_id,username,first_name ORDER BY n DESC LIMIT 10""",
        [chat_id, day],
    )
    peak = await _rows(
        """SELECT strftime('%H',datetime(ts,'unixepoch','+3 hours')) hour,COUNT(*) n
           FROM link_stats_messages WHERE chat_id=? AND day=?
           GROUP BY hour ORDER BY n DESC LIMIT 1""",
        [chat_id, day],
    )
    kind_names = {
        "text": "Текст", "photo": "Фото", "video": "Видео", "animation": "GIF",
        "voice": "Голосовые", "video_note": "Видеокружки", "audio": "Аудио",
        "document": "Файлы", "sticker": "Стикеры", "location": "Геолокации",
        "contact": "Контакты", "poll": "Опросы", "dice": "Кубики", "other": "Другое",
    }
    lines = [
        f"📊 <b>TAMBOV LINK · СТАТИСТИКА</b>",
        f"📅 Дата: <b>{escape(day)}</b> (МСК)",
        "━━━━━━━━━━━━━━━━━━",
        f"💬 Сообщений: <b>{total:,}</b>",
        f"👥 Активных участников: <b>{active:,}</b>",
        f"📝 Текстовых: <b>{texts:,}</b> · команд: <b>{commands:,}</b>",
        f"🔤 Символов: <b>{chars:,}</b> · слов: <b>{words:,}</b>",
        f"➕ Вступили: <b>{joins:,}</b> · ➖ вышли: <b>{leaves:,}</b>",
        f"👤 Участников сейчас: <b>{member_count if member_count is not None else 'нет снимка'}</b>",
    ]
    if peak:
        lines.append(f"⏰ Пик активности: <b>{int(peak[0][0]):02d}:00</b> — {int(peak[0][1]):,} сообщений")
    if kinds:
        lines += ["", "📦 <b>По типам:</b>"]
        lines += [f"• {kind_names.get(str(row[0]), str(row[0]))}: {int(row[1]):,}" for row in kinds]
    if top:
        lines += ["", "🏆 <b>Самые активные:</b>"]
        for i, row in enumerate(top, 1):
            display = f"@{row[1]}" if str(row[1]).strip() and str(row[1]) != "Участник" else f"ID {row[0]}"
            lines.append(f"{i}. {escape(display)} — <b>{int(row[2]):,}</b>")
    await msg.reply_text("\n".join(lines), parse_mode=ParseMode.HTML)


async def cmd_stats_week(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = update.effective_message
    user = update.effective_user
    if not msg or not user:
        return
    admin_id = int(context.bot_data.get("link_stats_admin_id", 0))
    if not admin_id or user.id != admin_id:
        await msg.reply_text("⛔ Только администратор.")
        return
    chat_id = int(context.bot_data.get("link_stats_chat_id", 0))
    start = (_now().date() - timedelta(days=6)).isoformat()
    end = _now().date().isoformat()
    rows = await _rows(
        """SELECT day,COUNT(*) messages,COUNT(DISTINCT user_id) active,
                  COALESCE(SUM(words),0) words
           FROM link_stats_messages WHERE chat_id=? AND day BETWEEN ? AND ?
           GROUP BY day ORDER BY day""",
        [chat_id, start, end],
    )
    if not rows:
        await msg.reply_text("📊 За последнюю неделю данных пока нет.")
        return
    lines = ["📈 <b>СТАТИСТИКА ЗА 7 ДНЕЙ</b>", "━━━━━━━━━━━━━━━━━━"]
    for row in rows:
        lines.append(f"• {row[0]} — {int(row[1]):,} смс · {int(row[2]):,} активных · {int(row[3]):,} слов")
    await msg.reply_text("\n".join(lines), parse_mode=ParseMode.HTML)


def register(app, chat_id: int, admin_id: int):
    """Вызывается из main.py после создания Application."""
    app.bot_data["link_stats_chat_id"] = int(chat_id or 0)
    app.bot_data["link_stats_admin_id"] = int(admin_id or 0)
    app.add_handler(CommandHandler(["stat", "stata", "linkstats"], cmd_stats))
    app.add_handler(CommandHandler(["statweek", "linkweek"], cmd_stats_week))
    if chat_id:
        app.add_handler(
            MessageHandler(
                filters.Chat(chat_id=chat_id)
                & ~filters.StatusUpdate.ALL
                & ~filters.ChatType.CHANNEL,
                track_message,
            ),
            group=3,
        )
        app.add_handler(
            MessageHandler(
                filters.Chat(chat_id=chat_id)
                & (filters.StatusUpdate.NEW_CHAT_MEMBERS | filters.StatusUpdate.LEFT_CHAT_MEMBER),
                track_service_message,
            ),
            group=3,
        )
        # Telegram передаёт chat_member только при соответствующих правах бота.
        app.add_handler(ChatMemberHandler(track_chat_member, ChatMemberHandler.CHAT_MEMBER), group=3)
