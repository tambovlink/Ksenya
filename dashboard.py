"""Веб-панель Tambov LINK: Telegram WebApp auth + read-only статистика."""
from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import time
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qsl

import aiohttp
from aiohttp import web
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup, WebAppInfo
from telegram.ext import CommandHandler, ContextTypes

import db
import top
import accounts
import premium
import sss

logger = logging.getLogger(__name__)
CHAT_ID = int(os.getenv("CHAT_ID", "0") or 0)
ADMIN_ID = int(os.getenv("ADMIN_ID", "0") or 0)
DASHBOARD_URL = (os.getenv("DASHBOARD_URL") or os.getenv("WEBHOOK_URL") or "").rstrip("/")
MSK = timezone(timedelta(hours=3))
HISTORY_DAYS = 14


def _today_utc() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


async def _names(user_ids: list) -> dict[int, str]:
    """Ники участников: имя в Telegram, а если его нет — @username."""
    ids = list(dict.fromkeys(int(u) for u in user_ids if int(u) > 0))
    result: dict[int, str] = {}
    for start in range(0, len(ids), 400):
        batch = ids[start:start + 400]
        placeholders = ",".join("?" for _ in batch)
        rs = await db._exec(
            f"SELECT user_id, username, first_name FROM users WHERE user_id IN ({placeholders})", batch)
        if getattr(rs, "error", False):
            continue
        for uid, username, first_name in rs.rows:
            first_name = (first_name or "").strip()
            username = (username or "").strip().lstrip("@")
            result[int(uid)] = first_name or (f"@{username}" if username else "Пользователь")
    return result


# ── Аватарки ───────────────────────────────────────────────────────────────
# Telegram ID наружу не отдаём: в ответе только непрозрачный токен, а картинку
# сервер сам забирает у Telegram и кэширует.
_AV_TOKENS: dict[str, int] = {}
_AV_CACHE: dict[int, tuple[float, bytes | None]] = {}
AV_TTL = 6 * 3600
AV_MISS_TTL = 30 * 60


def _av_token(uid: int) -> str | None:
    bot_token = os.getenv("BOT_TOKEN")
    if not bot_token:
        return None
    tok = hmac.new(bot_token.encode(), f"avatar:{int(uid)}".encode(), hashlib.sha256).hexdigest()[:20]
    if len(_AV_TOKENS) > 5000:
        _AV_TOKENS.clear()
    _AV_TOKENS[tok] = int(uid)
    return tok


async def _fetch_avatar(uid: int) -> bytes | None:
    bot_token = os.getenv("BOT_TOKEN")
    if not bot_token:
        return None
    base = f"https://api.telegram.org/bot{bot_token}"
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=10)) as http:
            async with http.get(f"{base}/getUserProfilePhotos", params={"user_id": uid, "limit": 1}) as r:
                photos = ((await r.json()).get("result") or {}).get("photos") or []
            if not photos:
                return None
            sizes = photos[0]
            pick = next((x for x in sizes if x.get("width", 0) >= 160), sizes[-1])
            async with http.get(f"{base}/getFile", params={"file_id": pick["file_id"]}) as r:
                path = ((await r.json()).get("result") or {}).get("file_path")
            if not path:
                return None
            async with http.get(f"https://api.telegram.org/file/bot{bot_token}/{path}") as r:
                data = await r.read()
            return data if 0 < len(data) <= 1_000_000 else None
    except Exception:
        logger.warning("Avatar fetch failed for user", exc_info=False)
        return None


def _valid_init_data(init_data: str) -> dict | None:
    if not init_data or not os.getenv("BOT_TOKEN"):
        return None
    try:
        pairs = dict(parse_qsl(init_data, keep_blank_values=True))
        received_hash = pairs.pop("hash", "")
        if not received_hash:
            return None
        check_string = "\n".join(f"{k}={v}" for k, v in sorted(pairs.items()))
        secret = hmac.new(b"WebAppData", os.environ["BOT_TOKEN"].encode(), hashlib.sha256).digest()
        calculated = hmac.new(secret, check_string.encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(calculated, received_hash):
            return None
        auth_date = int(pairs.get("auth_date", "0"))
        if auth_date <= 0 or time.time() - auth_date > 86400 or auth_date > time.time() + 60:
            return None
        user = json.loads(pairs.get("user", "{}"))
        if not isinstance(user, dict) or not int(user.get("id", 0)):
            return None
        return user
    except (ValueError, TypeError, json.JSONDecodeError):
        return None


async def dashboard_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message = update.effective_message
    if not message:
        return
    if not DASHBOARD_URL.startswith("https://"):
        await message.reply_text("Веб-панель пока не настроена: добавь DASHBOARD_URL или WEBHOOK_URL в Render.")
        return
    chat = update.effective_chat
    if chat and chat.type != "private":
        await message.reply_text("Для безопасного входа открой личный чат с ботом и отправь /dashboard.")
        return
    keyboard = InlineKeyboardMarkup([[
        InlineKeyboardButton("📊 Открыть Tambov LINK", web_app=WebAppInfo(url=DASHBOARD_URL))
    ]])
    await message.reply_text(
        "Личная аналитика Tambov LINK. Открой панель кнопкой ниже — вход подтвердится через Telegram.",
        reply_markup=keyboard,
    )


async def index(request: web.Request) -> web.StreamResponse:
    # no-store: после деплоя Telegram не должен показывать старую версию страницы.
    return web.FileResponse(request.app["dashboard_html"], headers={"Cache-Control": "no-store"})


async def api_data(request: web.Request) -> web.Response:
    auth = request.headers.get("Authorization", "")
    init_data = auth[4:] if auth.startswith("tma ") else ""
    tg_user = _valid_init_data(init_data)
    if not tg_user:
        return web.json_response({"error": "Telegram authorization expired. Reopen dashboard from bot."},
                                status=401)
    try:
        return await _collect(tg_user)
    except Exception:
        logger.exception("Dashboard data collection failed")
        return web.json_response({"error": "Не удалось получить данные. Попробуй позже."}, status=500)


async def _safe(coro, default):
    """Один сломанный блок профиля не должен ронять всю панель."""
    try:
        return await coro
    except Exception:
        logger.warning("Dashboard profile block failed", exc_info=True)
        return default


async def _collect_profile(uid: int, chat_id: int, user: dict) -> dict:
    """Всё, что бот знает об участнике: должность, награды, брак, аура, репутация и т.д."""
    role = await _safe(db.get_role(uid), None)
    sss_member = bool(user.get("sss_member")) or sss.is_sss_member(uid)
    prem = await _safe(premium.get(uid), None)

    # Должность — та же логика, что в /профиль в боте.
    if uid == ADMIN_ID:
        position, tier = "Создатель", "creator"
    elif role == "commissar":
        position, tier = "Комиссар", "commissar"
    elif role == "sheriff":
        position, tier = "Шериф", "sheriff"
    elif sss_member:
        position, tier = "Участник ССС", "sss"
    else:
        position, tier = "Участник", "member"

    badges = []
    if sss_member and tier in ("commissar", "sheriff"):
        badges.append({"icon": "shield", "label": "Служба ССС", "kind": "sss"})
    if prem:
        pro = prem.get("plan") == "pro"
        badges.append({
            "icon": "diamond" if pro else "coin",
            "label": "Premium Pro" if pro else "Premium Base",
            "kind": "pro" if pro else "base",
            "until": prem.get("expires_at"),
        })

    cosm = await _safe(db.cosmetics_get(uid), None) or {}
    login = await _safe(accounts.get_login_for_owner(uid), None)
    registered = await _safe(accounts.get_registration_date(uid), None)

    reputation = await _safe(db.reputation_get(uid), {"plus": 0, "minus": 0, "score": 5.5, "total": 0})

    aura_row = await _safe(db.aura_get(chat_id, uid), None) or {}
    aura_value = int(aura_row.get("value") or 0)
    aura_pos = await _safe(db.aura_rank(chat_id, uid), None) if aura_value > 0 else None
    aura = {
        "value": aura_value,
        "rank": int(aura_pos[1]) if aura_pos else None,
        "total": int(aura_pos[2]) if aura_pos else None,
    }

    # Награды: название, звёзды, кто выдал, когда.
    items = await _safe(db.list_awards(chat_id, uid), [])
    issuer_names = await _safe(
        _names([int(a["issued_by"]) for a in items if a.get("issued_by")]), {}
    )
    awards_list = [
        {
            "title": str(a.get("title") or "Без названия"),
            "stars": max(0, min(int(a.get("stars") or 0), 10)),
            "issued_by": issuer_names.get(int(a.get("issued_by") or 0)),
            "date": str(a.get("created_at") or ""),
        }
        for a in items
    ]
    awards = {
        "count": len(awards_list),
        "stars": sum(a["stars"] for a in awards_list),
        "best": max((a["stars"] for a in awards_list), default=0),
        "items": awards_list,
    }

    # Личное: брак / разводы.
    marriage = None
    divorces = 0
    m = await _safe(db.find_active_marriage(chat_id, uid), None)
    if m:
        partner_id = m["user1_id"] if m["user2_id"] == uid else m["user2_id"]
        pnames = await _safe(_names([int(partner_id)]), {})
        marriage = {
            "partner": pnames.get(int(partner_id), "Пользователь"),
            "since": str(m.get("married_at") or m.get("created_at") or ""),
            "forced": bool(m.get("forced")),
            "xp": int(await _safe(db.marriage_get_xp(chat_id, uid), 0) or 0),
        }
    else:
        divorces = int(await _safe(db.count_divorces(chat_id, uid), 0) or 0)

    warn_active = int(await _safe(db.count_active_warnings(chat_id, uid), 0) or 0)
    warn_total = int(await _safe(db.count_warnings_total(chat_id, uid), 0) or 0)
    compl_by = int(await _safe(db.count_complaints_by(chat_id, uid), 0) or 0)
    compl_against = int(await _safe(db.count_complaints_against(chat_id, uid), 0) or 0)

    wins = int(user.get("tictactoe_wins") or 0)
    losses = int(user.get("tictactoe_losses") or 0)
    draws = int(user.get("tictactoe_draws") or 0)

    return {
        "position": position,
        "tier": tier,
        "badges": badges,
        "custom_title": cosm.get("title"),
        "custom_badge": cosm.get("badge"),
        "login": login,
        "registered": registered,
        "reputation": {
            "score": float(reputation.get("score", 5.5)),
            "plus": int(reputation.get("plus", 0)),
            "minus": int(reputation.get("minus", 0)),
            "total": int(reputation.get("total", 0)),
        },
        "aura": aura,
        "awards": awards,
        "marriage": marriage,
        "divorces": divorces,
        "games": {"wins": wins, "losses": losses, "draws": draws},
        "service": {
            "mutes_issued": int(user.get("mutes_issued") or 0),
            "reports_made": int(user.get("reports_made") or 0),
            "courts_held": int(user.get("courts_held") or 0),
            "warn_active": warn_active,
            "warn_total": warn_total,
            "complaints_by": compl_by,
            "complaints_against": compl_against,
        },
        "finance": {
            "credit": int(user.get("credit") or 0),
            "savings": int(user.get("savings_balance") or 0),
            "ai_tokens": int(user.get("ai_tokens") or 0),
            "coins_created": int(user.get("coins_created") or 0),
        },
        "premium": {"plan": prem.get("plan"), "until": prem.get("expires_at")} if prem else None,
    }


async def _collect(tg_user: dict) -> web.Response:
    telegram_uid = int(tg_user["id"])
    # В группах бот учитывает сообщения/кошелёк по владельцу связанного аккаунта.
    identity = await accounts.get_identity(telegram_uid)
    uid = int(identity.owner_id) if identity else telegram_uid
    chat_id = CHAT_ID
    if not chat_id:
        return web.json_response({"error": "CHAT_ID is not configured"}, status=503)

    now_msk = datetime.now(MSK)
    msk_day = now_msk.strftime("%Y-%m-%d")      # «сегодня» для графиков (как в stata.py)
    day = top._today()                            # «сегодня» для зарплаты и «Топ день» (как в top.py)

    async def rows(sql: str, params: list) -> list:
        result = await db._exec(sql, params)
        if getattr(result, "error", False):
            raise RuntimeError("Database query failed")
        return list(result.rows or [])

    # --- Сообщения по дням (постоянная таблица stata.py, дни по МСК, без команд) ---
    start = now_msk.date() - timedelta(days=HISTORY_DAYS - 1)
    hist_rows = await rows(
        """SELECT day,COUNT(*),COUNT(DISTINCT user_id)
           FROM link_stats_messages
           WHERE chat_id=? AND day>=? AND is_command=0
           GROUP BY day""",
        [chat_id, start.isoformat()],
    )
    hist_map = {str(r[0]): (int(r[1] or 0), int(r[2] or 0)) for r in hist_rows}
    history = []
    for n in range(HISTORY_DAYS):  # дни без сообщений тоже попадают на график нулями
        d = (start + timedelta(days=n)).isoformat()
        msgs, active = hist_map.get(d, (0, 0))
        history.append({"day": d, "messages": msgs, "active": active})

    hour_rows = await rows(
        """SELECT CAST(strftime('%H', ts + 10800, 'unixepoch') AS INTEGER),COUNT(*)
           FROM link_stats_messages
           WHERE chat_id=? AND day=? AND is_command=0
           GROUP BY 1""",
        [chat_id, msk_day],
    )
    hour_map = {int(r[0]): int(r[1] or 0) for r in hour_rows}
    hours = [{"hour": h, "messages": hour_map.get(h, 0)} for h in range(24)]

    # --- Счётчики бота (top.py) ---
    total_rows = await rows("SELECT COALESCE(SUM(count),0) FROM messages WHERE chat_id=?", [chat_id])
    bot_today = await rows(
        "SELECT COALESCE(SUM(count),0),COUNT(DISTINCT user_id) FROM messages_day WHERE chat_id=? AND day=?",
        [chat_id, day],
    )
    member_rows = await rows(
        """SELECT member_count FROM link_stats_members
           WHERE chat_id=? ORDER BY ts DESC LIMIT 1""",
        [chat_id],
    )
    events = await rows(
        """SELECT action,COUNT(*) FROM link_stats_member_events
           WHERE chat_id=? AND day=? GROUP BY action""",
        [chat_id, msk_day],
    )
    event_map = {str(r[0]): int(r[1]) for r in events}

    # «Сегодня» берём из того же источника, что и график, чтобы цифры совпадали.
    today_point = history[-1]
    messages_today = today_point["messages"] or int(bot_today[0][0] or 0)
    active_today = today_point["active"] or int(bot_today[0][1] or 0)

    user = await db.get_user(uid) or {}
    rank = await db.user_rank(chat_id, uid)
    daily_salary = int(await db.get_salary_today(uid, day) or 0)
    salary_fraction = int(await db.get_salary_frac(uid, day) or 0)

    top_all = await db.top_messages(chat_id, 10)
    top_day = await db.top_messages_day(chat_id, day, 10)
    all_ids = [int(x[0]) for x in top_all + top_day]
    names = await _names(all_ids)
    personal_name = (await _names([uid])).get(uid) or (
        tg_user.get("first_name") or (tg_user.get("username") and "@" + tg_user["username"]) or "Участник"
    )

    words_user = await rows(
        "SELECT COALESCE(total_words,0) FROM word_totals WHERE chat_id=? AND user_id=?", [chat_id, uid])
    words_total = await rows(
        "SELECT COALESCE(SUM(total_words),0) FROM word_totals WHERE chat_id=?", [chat_id])
    frequent = await rows(
        """SELECT word,SUM(count) amount FROM word_frequencies
           WHERE chat_id=? GROUP BY word ORDER BY amount DESC LIMIT 12""",
        [chat_id],
    )
    words_top = await rows(
        """SELECT user_id,total_words FROM word_totals WHERE chat_id=?
           ORDER BY total_words DESC LIMIT 10""",
        [chat_id],
    )
    word_names = await _names([int(r[0]) for r in words_top])

    # Реальный буфер top.py (то, что ещё не записано в базу).
    buffer_messages = sum(v for (c, _u, _d), v in top._PENDING.items() if int(c) == chat_id)
    buffer_salary = sum(v for (c, _u, _d), v in top._PENDING_SALARY.items() if int(c) == chat_id)

    profile = await _collect_profile(uid, chat_id, user)

    def ranked(items: list, name_map: dict) -> list:
        return [
            {"name": name_map.get(int(r[0]), "Участник"), "count": int(r[1]), "me": int(r[0]) == uid,
             "av": _av_token(int(r[0]))}
            for r in items
        ]

    return web.json_response(
        {
            "user": {
                "id": uid,
                "name": personal_name,
                "av": _av_token(uid),
                "rank": int(rank[1]) if rank else None,
                "messages": int(rank[0]) if rank else 0,
                "words": int(words_user[0][0]) if words_user else 0,
                "balance": int(user.get("balance") or 0),
                "salary_today": daily_salary,
                "salary_fraction": salary_fraction,
            },
            "overview": {
                "messages_total": int(total_rows[0][0] or 0),
                "messages_today": messages_today,
                "active_today": active_today,
                "members": int(member_rows[0][0]) if member_rows else None,
                "joins_today": event_map.get("join", 0),
                "leaves_today": event_map.get("leave", 0),
                "words_total": int(words_total[0][0] or 0),
                "buffer_messages": buffer_messages,
                "buffer_salary_fraction": buffer_salary,
                "buffer_limit": top.FLUSH_MAX_KEYS,
                "flush_seconds": top.FLUSH_INTERVAL_SEC,
                "coin_name": os.getenv("BOT_COIN_NAME", "монет"),
            },
            "profile": profile,
            "history": history,
            "hours": hours,
            "rank_all": ranked(top_all, names),
            "rank_day": ranked(top_day, names),
            "word_frequency": [{"word": str(r[0]), "count": int(r[1])} for r in frequent],
            "word_rank": ranked(words_top, word_names),
            "today": msk_day,
            "updated_at": now_msk.strftime("%H:%M:%S МСК"),
        },
        headers={"Cache-Control": "no-store"},
    )


async def api_avatar(request: web.Request) -> web.Response:
    auth = request.headers.get("Authorization", "")
    if not _valid_init_data(auth[4:] if auth.startswith("tma ") else ""):
        return web.Response(status=401)
    uid = _AV_TOKENS.get(request.match_info.get("token", ""))
    if not uid:
        return web.Response(status=404)
    now = time.time()
    hit = _AV_CACHE.get(uid)
    if hit and hit[0] > now:
        data = hit[1]
    else:
        data = await _fetch_avatar(uid)
        if len(_AV_CACHE) > 2000:
            _AV_CACHE.clear()
        _AV_CACHE[uid] = (now + (AV_TTL if data else AV_MISS_TTL), data)
    if not data:
        return web.Response(status=404)
    return web.Response(body=data, content_type="image/jpeg", headers={"Cache-Control": "private, max-age=3600"})


def register(app) -> None:
    # Выше private_update_router (group=-2), иначе он перехватит личную команду.
    app.add_handler(CommandHandler("dashboard", dashboard_command), group=-3)
    app.add_handler(CommandHandler("panel", dashboard_command), group=-3)


def setup_routes(web_app: web.Application, html_path: str) -> None:
    web_app["dashboard_html"] = html_path
    web_app.router.add_get("/", index)
    web_app.router.add_get("/dashboard", index)
    web_app.router.add_get("/api/dashboard", api_data)
    web_app.router.add_get("/api/avatar/{token}", api_avatar)
