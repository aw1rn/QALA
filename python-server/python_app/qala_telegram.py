"""QALA Telegram-бот: өтініш беру, мәртебені тексеру және хабарландырулар.

Жұмыс принципі
  * Long polling (getUpdates) — бот үй компьютерінде де жұмыс істейді, сыртқы URL керек емес.
  * Тек стандартты кітапхана (urllib), сыртқы пакет жоқ.
  * Токен .env файлында: TELEGRAM_BOT_TOKEN=123456:ABC... (BotFather береді).

Аккаунтты байланыстыру
  Сайт → Профиль → «Telegram-ды қосу» → бір реттік код (10 минут) →
  t.me/<бот>?start=<код> сілтемесі немесе ботқа /link <код>.

Командалар: /start, /new, /my, /status, /lang, /unlink, /cancel, /help.
"""
from __future__ import annotations

import hashlib
import hmac
import html
import json
import os
import queue
import re
import secrets
import sqlite3
import threading
import time
import urllib.error
import urllib.request
from typing import Any, Callable

LINK_CODE_TTL_MIN = 10
LOGIN_TTL_MIN = 5
TG_EMAIL_DOMAIN = "telegram.qala.kz"
POLL_TIMEOUT = 25

SCHEMA = """
CREATE TABLE IF NOT EXISTS tg_links (
  chat_id INTEGER PRIMARY KEY,
  user_id INTEGER NOT NULL UNIQUE REFERENCES sys_users(id) ON DELETE CASCADE,
  username TEXT NOT NULL DEFAULT '',
  lang TEXT NOT NULL DEFAULT 'kk',
  linked_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE TABLE IF NOT EXISTS tg_logins (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  token_hash TEXT NOT NULL UNIQUE,
  secret_hash TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending','approved','denied','used')),
  user_id INTEGER REFERENCES sys_users(id) ON DELETE CASCADE,
  ip TEXT NOT NULL DEFAULT '',
  agent TEXT NOT NULL DEFAULT '',
  created_at TEXT NOT NULL DEFAULT (datetime('now')),
  expires_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS tg_link_codes (
  code TEXT PRIMARY KEY,
  user_id INTEGER NOT NULL REFERENCES sys_users(id) ON DELETE CASCADE,
  expires_at TEXT NOT NULL
);
"""

# Бот туралы мәлімет (getMe), сайтта сілтеме жасау үшін
BOT_INFO: dict[str, Any] = {}
_bot: "TelegramBot | None" = None


def token() -> str:
    t = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    return t if re.fullmatch(r"\d{5,}:[\w-]{20,}", t) else ""


def configured() -> bool:
    return bool(token())


def init_tg(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA)


# --------------------------------------------------------------------------- #
# Сайт жағы: код жасау, байланыс күйі, ажырату
# --------------------------------------------------------------------------- #
def new_link_code(conn: sqlite3.Connection, user_id: int) -> dict[str, Any]:
    conn.execute("DELETE FROM tg_link_codes WHERE user_id = ? OR expires_at < datetime('now')", (user_id,))
    code = "".join(secrets.choice("ABCDEFGHJKLMNPQRSTUVWXYZ23456789") for _ in range(8))
    conn.execute(
        "INSERT INTO tg_link_codes (code, user_id, expires_at) VALUES (?, ?, datetime('now', ?))",
        (code, user_id, f"+{LINK_CODE_TTL_MIN} minutes"),
    )
    username = BOT_INFO.get("username")
    return {
        "code": code,
        "ttlMinutes": LINK_CODE_TTL_MIN,
        "botUsername": username or "",
        "url": f"https://t.me/{username}?start={code}" if username else "",
    }


def link_status(conn: sqlite3.Connection, user_id: int) -> dict[str, Any]:
    row = conn.execute("SELECT username, linked_at FROM tg_links WHERE user_id = ?", (user_id,)).fetchone()
    return {
        "configured": configured(),
        "running": bool(_bot and _bot.running),
        "botUsername": BOT_INFO.get("username", ""),
        "linked": bool(row),
        "tgUsername": row["username"] if row else "",
        "linkedAt": row["linked_at"] if row else "",
    }


def unlink(conn: sqlite3.Connection, user_id: int) -> int | None:
    row = conn.execute("SELECT chat_id, lang FROM tg_links WHERE user_id = ?", (user_id,)).fetchone()
    conn.execute("DELETE FROM tg_links WHERE user_id = ?", (user_id,))
    if row and _bot:
        _bot.enqueue(row["chat_id"], T[row["lang"] if row["lang"] in T else "kk"]["unlinked_site"])
    return row["chat_id"] if row else None


def _sha(v: str) -> str:
    return hashlib.sha256(v.encode("utf-8")).hexdigest()


def bot_ready() -> bool:
    return bool(configured() and _bot and _bot.running and BOT_INFO.get("username"))


def login_start(conn: sqlite3.Connection, ip: str, agent: str) -> dict[str, Any]:
    """Сайттағы «Telegram арқылы кіру»: бір реттік токен (ботқа) + құпия (тек осы браузерге)."""
    conn.execute("DELETE FROM tg_logins WHERE expires_at < datetime('now', '-1 hour')")
    pending = conn.execute("SELECT COUNT(*) FROM tg_logins WHERE ip = ? AND status = 'pending' AND expires_at >= datetime('now')", (ip,)).fetchone()[0]
    if pending >= 20:
        raise ValueError("too_many")
    token, secret = secrets.token_hex(16), secrets.token_hex(24)
    conn.execute(
        "INSERT INTO tg_logins (token_hash, secret_hash, ip, agent, expires_at) VALUES (?, ?, ?, ?, datetime('now', ?))",
        (_sha(token), _sha(secret), ip[:64], agent[:300], f"+{LOGIN_TTL_MIN} minutes"),
    )
    username = BOT_INFO.get("username", "")
    return {
        "token": token, "secret": secret, "expiresIn": LOGIN_TTL_MIN * 60, "botUsername": username,
        "url": f"https://t.me/{username}?start=login_{token}" if username else "",
    }


def login_poll(conn: sqlite3.Connection, token: str, secret: str) -> tuple[str, int | None]:
    """→ (pending|approved|denied|expired, user_id). approved бір рет қана қайтарылады."""
    row = conn.execute(
        "SELECT *, expires_at < datetime('now') AS expired FROM tg_logins WHERE token_hash = ?", (_sha(str(token or "")),)
    ).fetchone()
    if not row or not hmac.compare_digest(row["secret_hash"], _sha(str(secret or ""))):
        return "expired", None
    if row["status"] == "approved" and row["user_id"]:
        conn.execute("UPDATE tg_logins SET status = 'used' WHERE id = ?", (row["id"],))
        return "approved", int(row["user_id"])
    if row["status"] == "denied":
        return "denied", None
    if row["status"] == "used" or row["expired"]:
        return "expired", None
    return "pending", None


def describe_agent(agent: str) -> str:
    a = agent or ""
    browser = next((n for k, n in (("Edg/", "Edge"), ("OPR/", "Opera"), ("YaBrowser", "Yandex"), ("Firefox/", "Firefox"), ("Chrome/", "Chrome"), ("Safari/", "Safari")) if k in a), "")
    osname = next((n for k, n in (("Windows", "Windows"), ("Android", "Android"), ("iPhone", "iPhone"), ("iPad", "iPad"), ("Mac OS", "macOS"), ("Linux", "Linux")) if k in a), "")
    return " · ".join(x for x in (browser, osname) if x) or "—"


RESET_TEXT = {
    "kk": "🔑 <b>QALA құпиясөзін қалпына келтіру</b>\n\nРастау коды: <code>{code}</code>\nКод 15 минут жарамды.\n\nЕгер сіз сұрамасаңыз — бұл хабарды елемеңіз, құпиясөзіңіз өзгермейді.",
    "ru": "🔑 <b>Восстановление пароля QALA</b>\n\nКод подтверждения: <code>{code}</code>\nКод действует 15 минут.\n\nЕсли вы не запрашивали код — просто проигнорируйте это сообщение, пароль не изменится.",
    "en": "🔑 <b>QALA password reset</b>\n\nVerification code: <code>{code}</code>\nThe code is valid for 15 minutes.\n\nIf you did not request it, ignore this message — your password stays the same.",
}


def send_reset_code(conn: sqlite3.Connection, user_id: int, code: str) -> bool:
    """Құпиясөзді қалпына келтіру кодын байланыстырылған Telegram-ға жіберу (тегін SMS орнына)."""
    if not (_bot and _bot.running):
        return False
    row = conn.execute("SELECT chat_id, lang FROM tg_links WHERE user_id = ?", (user_id,)).fetchone()
    if not row:
        return False
    _bot.enqueue(row["chat_id"], RESET_TEXT.get(row["lang"], RESET_TEXT["kk"]).format(code=code))
    return True


def notify_status(conn: sqlite3.Connection, request_id: int, status: str, comment: str) -> bool:
    """Өтініш мәртебесі өзгергенде авторға Telegram-хабар (кезекке қойылады, желі DB lock-тан тыс)."""
    if not _bot:
        return False
    row = conn.execute(
        "SELECT r.id, r.reg_no, r.category, r.address, l.chat_id, l.lang FROM citizen_requests r "
        "JOIN tg_links l ON l.user_id = r.user_id WHERE r.id = ?",
        (request_id,),
    ).fetchone()
    if not row:
        return False
    lang = row["lang"] if row["lang"] in T else "kk"
    t = T[lang]
    text = t["notify"].format(
        reg=html.escape(row["reg_no"] or str(row["id"])),
        status=STATUS[status][lang] if status in STATUS else status,
        icon=STATUS_ICON.get(status, "🔔"),
        cat=CATS.get(row["category"], CATS["other"])[lang],
        addr=html.escape(row["address"] or ""),
    )
    if comment:
        text += "\n\n" + t["answer"].format(text=html.escape(comment[:1500]))
    markup = None
    if status in ("resolved", "rejected"):
        text += "\n\n" + t["rate_ask"]
        markup = {"inline_keyboard": [[{"text": "⭐" * n, "callback_data": f"rate:{row['id']}:{n}"} for n in range(1, 6)]]}
    _bot.enqueue(row["chat_id"], text, markup)
    return True


# --------------------------------------------------------------------------- #
# Мәтіндер (kk / ru / en)
# --------------------------------------------------------------------------- #
CATS = {
    "road": {"kk": "🛣 Жол", "ru": "🛣 Дорога", "en": "🛣 Road"},
    "light": {"kk": "💡 Жарық", "ru": "💡 Освещение", "en": "💡 Lighting"},
    "garbage": {"kk": "🗑 Қоқыс", "ru": "🗑 Мусор", "en": "🗑 Garbage"},
    "water": {"kk": "🚰 Су", "ru": "🚰 Вода", "en": "🚰 Water"},
    "heating": {"kk": "🔥 Жылу", "ru": "🔥 Отопление", "en": "🔥 Heating"},
    "transport": {"kk": "🚌 Көлік", "ru": "🚌 Транспорт", "en": "🚌 Transport"},
    "other": {"kk": "📌 Басқа", "ru": "📌 Другое", "en": "📌 Other"},
}
STATUS = {
    "review": {"kk": "Қаралуда", "ru": "На рассмотрении", "en": "Under review"},
    "in_progress": {"kk": "Орындалуда", "ru": "В работе", "en": "In progress"},
    "resolved": {"kk": "Шешілді", "ru": "Решено", "en": "Resolved"},
    "rejected": {"kk": "Қабылданбады", "ru": "Отклонено", "en": "Rejected"},
}
STATUS_ICON = {"review": "🟡", "in_progress": "🔵", "resolved": "🟢", "rejected": "🔴"}
DISTRICT_NAMES = {
    "almaty": {"kk": "Алматы", "ru": "Алматинский", "en": "Almaty"},
    "baikonur": {"kk": "Байқоңыр", "ru": "Байконур", "en": "Baikonur"},
    "yesil": {"kk": "Есіл", "ru": "Есиль", "en": "Yesil"},
    "saryarka": {"kk": "Сарыарқа", "ru": "Сарыарка", "en": "Saryarka"},
    "nura": {"kk": "Нұра", "ru": "Нура", "en": "Nura"},
    "sarayshyk": {"kk": "Сарайшық", "ru": "Сарайшык", "en": "Sarayshyk"},
}

T: dict[str, dict[str, str]] = {
    "kk": {
        "btn_new": "📝 Жаңа өтініш", "btn_my": "📋 Менің өтініштерім", "btn_status": "🔎 Мәртебені тексеру", "btn_lang": "🌐 Тіл",
        "btn_loc": "📍 Геолокацияны жіберу", "btn_cancel": "✖️ Болдырмау",
        "hello": "Сәлеметсіз бе! Бұл — <b>QALA Жүйе</b> боты 🏙\nМұнда әкімдікке өтініш беріп, оның қалай қаралып жатқанын бақылай аласыз.",
        "need_link": "Алдымен аккаунтты байланыстырыңыз:\n1. QALA сайтына кіріңіз → <b>Профиль</b> → «Telegram-ды қосу».\n2. Берілген сілтемені ашыңыз немесе ботқа <code>/link КОД</code> жіберіңіз.",
        "linked": "✅ Аккаунт байланыстырылды: <b>{name}</b>.\nЕнді өтініш бере аласыз және мәртебе өзгергенде хабар аласыз.",
        "bad_code": "❌ Код қате немесе мерзімі өткен. Сайттағы профильден жаңа код алыңыз.",
        "help": "Командалар:\n/new — жаңа өтініш\n/my — менің өтініштерім\n/status QJ-2026-000123 — мәртебені тексеру\n/lang — тілді ауыстыру\n/unlink — аккаунтты ажырату\n/cancel — әрекетті тоқтату",
        "ask_desc": "📝 Мәселені сипаттаңыз (кемінде 10 таңба).\nМысалы: <i>Тұран 37 үйінің жанында көше шамы жанбайды</i>",
        "short_desc": "Сипаттама тым қысқа — кемінде 10 таңба жазыңыз.",
        "ai_cat": "🤖 Санатты анықтадым: <b>{cat}</b>{reason}\nДұрыс па? Басқасын таңдауға болады:",
        "ask_addr": "📍 Мекенжайды жазыңыз (мысалы: <i>Тұран даңғылы 37</i>) немесе геолокацияны жіберіңіз.",
        "addr_found": "📍 Табылды: <b>{label}</b>",
        "addr_not_found": "Мекенжай базадан табылмады. Ауданды таңдаңыз — мекенжай жазғаныңыздай сақталады:",
        "confirm": "Өтінішті тексеріңіз:\n\n<b>Санаты:</b> {cat}\n<b>Мекенжайы:</b> {addr}\n<b>Ауданы:</b> {district}\n<b>Алушы:</b> {agency}\n\n{desc}",
        "send": "✅ Жіберу", "restart": "✏️ Қайта бастау", "cancel": "❌ Болдырмау",
        "created": "✅ Өтініш тіркелді!\n\n<b>Тіркеу нөмірі:</b> <code>{reg}</code>\n<b>Алушы:</b> {agency}\n<b>Жауап мерзімі:</b> {deadline} дейін\n\nМәртебе өзгергенде осы жерге хабар келеді.",
        "cancelled": "Әрекет тоқтатылды.",
        "my_empty": "Сізде әзірге өтініш жоқ. /new арқылы жаңасын беріңіз.",
        "my_title": "📋 Соңғы өтініштеріңіз:",
        "deadline": "мерзімі", "overdue": "⚠️ мерзімі өтті",
        "ask_reg": "Өтініштің тіркеу нөмірін жіберіңіз (мысалы: <code>QJ-2026-000123</code>).",
        "not_found": "Өтініш табылмады немесе ол жария емес.",
        "status_card": "{icon} <code>{reg}</code> — <b>{status}</b>\n{cat} · {addr}\n📅 Берілді: {created}\n🏢 {agency}",
        "answer": "💬 <b>Жауап:</b> {text}",
        "notify": "🔔 Өтінішіңіз <code>{reg}</code> жаңартылды\n{icon} Мәртебесі: <b>{status}</b>\n{cat} · {addr}",
        "rate_ask": "Жауапты бағалаңыз:",
        "rated": "Рақмет! Бағаңыз: {stars}",
        "rate_denied": "Бұл өтінішті бағалау мүмкін емес.",
        "lang_pick": "Тілді таңдаңыз / Выберите язык / Choose language:",
        "lang_set": "Тіл: қазақша 🇰🇿",
        "unlinked": "Аккаунт ажыратылды. Қайта қосу үшін сайттан жаңа код алыңыз.",
        "unlinked_site": "QALA аккаунтыңыз осы чаттан ажыратылды (сайттағы профильден).",
        "error": "Қате орын алды, кейінірек қайталап көріңіз.",
        "btn_contact": "📱 Нөмірімен бөлісу",
        "login_confirm": "🔐 <b>QALA сайтына кіру</b>\n\nАккаунт: <b>{name}</b>\nҚұрылғы: {device}\nIP: {ip}\n\nЕгер «Telegram арқылы кіру» батырмасын сіз баспасаңыз — «Бұл мен емеспін» деп басыңыз.",
        "login_yes": "✅ Иә, кіру",
        "login_no": "🚫 Бұл мен емеспін",
        "login_done": "✅ Кіру расталды. Сайтқа оралыңыз — бет өзі ашылады.",
        "login_denied": "🚫 Кіру тоқтатылды. Аккаунтыңызға ешкім кірген жоқ.",
        "login_expired": "⌛ Кіру сілтемесінің мерзімі өтті. Сайтта «Telegram арқылы кіру» батырмасын қайта басыңыз.",
        "ask_contact": "🔐 QALA сайтына кіру үшін телефон нөміріңізбен бөлісіңіз — аккаунтыңызды нөмір бойынша табамын, ал аккаунт жоқ болса — жаңасын ашамын.\nТөмендегі «📱 Нөмірімен бөлісу» батырмасын басыңыз.",
        "contact_not_own": "Тек өз нөміріңізбен бөлісіңіз (төмендегі батырма арқылы).",
        "bad_phone": "Тек Қазақстан нөмірі (+7 7XX…) қабылданады. Сайтқа поштамен кіріп, Профильден Telegram-ды қосыңыз.",
        "login_ambiguous": "Бұл нөмір бірнеше аккаунтқа тіркелген. Сайтқа поштамен кіріп, Профиль → «Telegram-ды қосу» арқылы байланыстырыңыз.",
        "login_staff": "Бұл нөмір қызметкер аккаунтына тиесілі. Қауіпсіздік үшін алдымен сайтқа поштамен кіріп, Профильден Telegram-ды қосыңыз.",
        "reg_district": "Бұл нөмірмен аккаунт табылмады — жаңасын ашамын 🙂\nАты-жөні: <b>{name}</b>\nТелефон: {phone}\n\nАуданыңызды таңдаңыз:",
        "registered_tg": "🎉 Аккаунт ашылды және Telegram-ға байланыстырылды!\nСайтқа Telegram арқылы кіресіз, құпиясөзді кейін Профильден орнатуға болады.",
        "phone_linked": "✅ Аккаунт табылды: <b>{name}</b> — Telegram байланыстырылды.",
        "unknown": "Түсінбедім 🤔 Төмендегі мәзірді пайдаланыңыз немесе /help жазыңыз.",
    },
    "ru": {
        "btn_new": "📝 Новое обращение", "btn_my": "📋 Мои обращения", "btn_status": "🔎 Проверить статус", "btn_lang": "🌐 Язык",
        "btn_loc": "📍 Отправить геолокацию", "btn_cancel": "✖️ Отмена",
        "hello": "Здравствуйте! Это бот <b>QALA Жүйе</b> 🏙\nЗдесь можно подать обращение в акимат и следить за его рассмотрением.",
        "need_link": "Сначала привяжите аккаунт:\n1. Войдите на сайт QALA → <b>Профиль</b> → «Подключить Telegram».\n2. Откройте ссылку или отправьте боту <code>/link КОД</code>.",
        "linked": "✅ Аккаунт привязан: <b>{name}</b>.\nТеперь можно подавать обращения и получать уведомления о статусе.",
        "bad_code": "❌ Код неверный или устарел. Получите новый код в профиле на сайте.",
        "help": "Команды:\n/new — новое обращение\n/my — мои обращения\n/status QJ-2026-000123 — проверить статус\n/lang — сменить язык\n/unlink — отвязать аккаунт\n/cancel — отменить действие",
        "ask_desc": "📝 Опишите проблему (не меньше 10 символов).\nНапример: <i>возле дома Туран 37 не горит фонарь</i>",
        "short_desc": "Слишком коротко — напишите не меньше 10 символов.",
        "ai_cat": "🤖 Определил категорию: <b>{cat}</b>{reason}\nВерно? Можно выбрать другую:",
        "ask_addr": "📍 Напишите адрес (например: <i>проспект Туран 37</i>) или отправьте геолокацию.",
        "addr_found": "📍 Найдено: <b>{label}</b>",
        "addr_not_found": "Адрес не найден в базе. Выберите район — адрес сохранится как вы написали:",
        "confirm": "Проверьте обращение:\n\n<b>Категория:</b> {cat}\n<b>Адрес:</b> {addr}\n<b>Район:</b> {district}\n<b>Получатель:</b> {agency}\n\n{desc}",
        "send": "✅ Отправить", "restart": "✏️ Заново", "cancel": "❌ Отмена",
        "created": "✅ Обращение зарегистрировано!\n\n<b>Рег. номер:</b> <code>{reg}</code>\n<b>Получатель:</b> {agency}\n<b>Срок ответа:</b> до {deadline}\n\nКогда статус изменится, уведомление придёт сюда.",
        "cancelled": "Действие отменено.",
        "my_empty": "У вас пока нет обращений. Подайте новое через /new.",
        "my_title": "📋 Ваши последние обращения:",
        "deadline": "срок", "overdue": "⚠️ срок истёк",
        "ask_reg": "Отправьте рег. номер обращения (например: <code>QJ-2026-000123</code>).",
        "not_found": "Обращение не найдено или оно не публичное.",
        "status_card": "{icon} <code>{reg}</code> — <b>{status}</b>\n{cat} · {addr}\n📅 Подано: {created}\n🏢 {agency}",
        "answer": "💬 <b>Ответ:</b> {text}",
        "notify": "🔔 Ваше обращение <code>{reg}</code> обновлено\n{icon} Статус: <b>{status}</b>\n{cat} · {addr}",
        "rate_ask": "Оцените ответ:",
        "rated": "Спасибо! Ваша оценка: {stars}",
        "rate_denied": "Это обращение нельзя оценить.",
        "lang_pick": "Тілді таңдаңыз / Выберите язык / Choose language:",
        "lang_set": "Язык: русский 🇷🇺",
        "unlinked": "Аккаунт отвязан. Чтобы подключить снова, получите новый код на сайте.",
        "unlinked_site": "Ваш аккаунт QALA отвязан от этого чата (в профиле на сайте).",
        "error": "Произошла ошибка, попробуйте позже.",
        "btn_contact": "📱 Поделиться номером",
        "login_confirm": "🔐 <b>Вход на сайт QALA</b>\n\nАккаунт: <b>{name}</b>\nУстройство: {device}\nIP: {ip}\n\nЕсли кнопку «Войти через Telegram» нажимали не вы — нажмите «Это не я».",
        "login_yes": "✅ Да, войти",
        "login_no": "🚫 Это не я",
        "login_done": "✅ Вход подтверждён. Вернитесь на сайт — страница откроется сама.",
        "login_denied": "🚫 Вход отменён. В ваш аккаунт никто не вошёл.",
        "login_expired": "⌛ Ссылка для входа устарела. Нажмите «Войти через Telegram» на сайте ещё раз.",
        "ask_contact": "🔐 Чтобы войти на сайт QALA, поделитесь номером телефона — я найду ваш аккаунт по номеру, а если его нет — создам новый.\nНажмите кнопку «📱 Поделиться номером» ниже.",
        "contact_not_own": "Поделитесь только своим номером (кнопкой ниже).",
        "bad_phone": "Принимаются только номера Казахстана (+7 7XX…). Войдите на сайт по почте и подключите Telegram в профиле.",
        "login_ambiguous": "Этот номер привязан к нескольким аккаунтам. Войдите на сайт по почте и подключите Telegram: Профиль → «Подключить Telegram».",
        "login_staff": "Этот номер принадлежит аккаунту сотрудника. Для безопасности сначала войдите на сайт по почте и подключите Telegram в профиле.",
        "reg_district": "Аккаунт с этим номером не найден — создам новый 🙂\nИмя: <b>{name}</b>\nТелефон: {phone}\n\nВыберите ваш район:",
        "registered_tg": "🎉 Аккаунт создан и привязан к Telegram!\nНа сайт вы входите через Telegram, пароль можно задать позже в профиле.",
        "phone_linked": "✅ Аккаунт найден: <b>{name}</b> — Telegram привязан.",
        "unknown": "Не понял 🤔 Воспользуйтесь меню ниже или напишите /help.",
    },
    "en": {
        "btn_new": "📝 New appeal", "btn_my": "📋 My appeals", "btn_status": "🔎 Check status", "btn_lang": "🌐 Language",
        "btn_loc": "📍 Send location", "btn_cancel": "✖️ Cancel",
        "hello": "Hello! This is the <b>QALA Жүйе</b> bot 🏙\nYou can send appeals to the akimat here and track how they are handled.",
        "need_link": "First link your account:\n1. Sign in to QALA → <b>Profile</b> → “Connect Telegram”.\n2. Open the link or send <code>/link CODE</code> to the bot.",
        "linked": "✅ Account linked: <b>{name}</b>.\nYou can now send appeals and get status notifications.",
        "bad_code": "❌ The code is wrong or expired. Get a new one in your profile on the website.",
        "help": "Commands:\n/new — new appeal\n/my — my appeals\n/status QJ-2026-000123 — check status\n/lang — change language\n/unlink — unlink account\n/cancel — cancel the current action",
        "ask_desc": "📝 Describe the problem (at least 10 characters).\nE.g.: <i>the street light near Turan 37 is off</i>",
        "short_desc": "Too short — please write at least 10 characters.",
        "ai_cat": "🤖 Detected category: <b>{cat}</b>{reason}\nCorrect? You can pick another one:",
        "ask_addr": "📍 Type the address (e.g. <i>Turan avenue 37</i>) or send your location.",
        "addr_found": "📍 Found: <b>{label}</b>",
        "addr_not_found": "Address not found in the database. Choose the district — the address is kept as you typed it:",
        "confirm": "Check your appeal:\n\n<b>Category:</b> {cat}\n<b>Address:</b> {addr}\n<b>District:</b> {district}\n<b>Recipient:</b> {agency}\n\n{desc}",
        "send": "✅ Send", "restart": "✏️ Start over", "cancel": "❌ Cancel",
        "created": "✅ Appeal registered!\n\n<b>Reg. number:</b> <code>{reg}</code>\n<b>Recipient:</b> {agency}\n<b>Reply due:</b> by {deadline}\n\nYou will be notified here when the status changes.",
        "cancelled": "Cancelled.",
        "my_empty": "You have no appeals yet. Send one with /new.",
        "my_title": "📋 Your latest appeals:",
        "deadline": "due", "overdue": "⚠️ overdue",
        "ask_reg": "Send the appeal's reg. number (e.g. <code>QJ-2026-000123</code>).",
        "not_found": "Appeal not found or it is not public.",
        "status_card": "{icon} <code>{reg}</code> — <b>{status}</b>\n{cat} · {addr}\n📅 Sent: {created}\n🏢 {agency}",
        "answer": "💬 <b>Reply:</b> {text}",
        "notify": "🔔 Your appeal <code>{reg}</code> was updated\n{icon} Status: <b>{status}</b>\n{cat} · {addr}",
        "rate_ask": "Rate the reply:",
        "rated": "Thank you! Your rating: {stars}",
        "rate_denied": "This appeal cannot be rated.",
        "lang_pick": "Тілді таңдаңыз / Выберите язык / Choose language:",
        "lang_set": "Language: English 🇬🇧",
        "unlinked": "Account unlinked. Get a new code on the website to connect again.",
        "unlinked_site": "Your QALA account was unlinked from this chat (from the website profile).",
        "error": "Something went wrong, please try again later.",
        "btn_contact": "📱 Share phone number",
        "login_confirm": "🔐 <b>Sign in to QALA</b>\n\nAccount: <b>{name}</b>\nDevice: {device}\nIP: {ip}\n\nIf you did not press “Sign in with Telegram”, tap “It wasn't me”.",
        "login_yes": "✅ Yes, sign in",
        "login_no": "🚫 It wasn't me",
        "login_done": "✅ Sign-in confirmed. Go back to the website — it will open by itself.",
        "login_denied": "🚫 Sign-in cancelled. Nobody signed in to your account.",
        "login_expired": "⌛ The sign-in link has expired. Press “Sign in with Telegram” on the website again.",
        "ask_contact": "🔐 To sign in to QALA, share your phone number — I'll find your account by number, or create a new one if there is none.\nTap “📱 Share phone number” below.",
        "contact_not_own": "Please share your own number (with the button below).",
        "bad_phone": "Only Kazakhstan numbers (+7 7XX…) are accepted. Sign in with email and connect Telegram in your profile.",
        "login_ambiguous": "This number belongs to several accounts. Sign in with email and connect Telegram: Profile → “Connect Telegram”.",
        "login_staff": "This number belongs to a staff account. For security, sign in with email first and connect Telegram in your profile.",
        "reg_district": "No account with this number — I'll create one 🙂\nName: <b>{name}</b>\nPhone: {phone}\n\nChoose your district:",
        "registered_tg": "🎉 Account created and linked to Telegram!\nYou sign in to the website with Telegram; you can set a password later in your profile.",
        "phone_linked": "✅ Account found: <b>{name}</b> — Telegram linked.",
        "unknown": "I didn't get that 🤔 Use the menu below or type /help.",
    },
}
# Мәзір батырмасы → команда (кез келген тілде)
BUTTONS = {T[lang][k]: cmd for lang in T for k, cmd in (("btn_new", "/new"), ("btn_my", "/my"), ("btn_status", "/status"), ("btn_lang", "/lang"), ("btn_cancel", "/cancel"))}
REG_RE = re.compile(r"QJ-\d{4}-\d{6}", re.I)


def fmt_date(s: str) -> str:
    m = re.match(r"(\d{4})-(\d{2})-(\d{2})", s or "")
    return f"{m.group(3)}.{m.group(2)}.{m.group(1)}" if m else (s or "")


class TgError(Exception):
    pass


Transport = Callable[[str, dict[str, Any]], Any]


def http_transport(tok: str) -> Transport:
    base = (os.environ.get("TELEGRAM_API_BASE") or "https://api.telegram.org").rstrip("/")

    def call(method: str, params: dict[str, Any]) -> Any:
        data = json.dumps(params, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(f"{base}/bot{tok}/{method}", data=data, headers={"Content-Type": "application/json"}, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=int(params.get("timeout", 0)) + 15) as resp:
                out = json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            try:
                out = json.loads(e.read().decode("utf-8"))
            except Exception:  # noqa: BLE001
                raise TgError(f"HTTP {e.code}") from e
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            raise TgError(f"network: {e}") from e
        if not out.get("ok"):
            raise TgError(str(out.get("description") or "error"))
        return out.get("result")

    return call


# --------------------------------------------------------------------------- #
# Бот
# --------------------------------------------------------------------------- #
class TelegramBot:
    def __init__(self, db: Any, transport: Transport, geocoder: Callable[[], Any] | None = None,
                 classify: Callable[[str], dict[str, Any]] | None = None):
        self.db = db
        self.call = transport
        self.geocoder = geocoder
        self.classify = classify
        self.state: dict[int, dict[str, Any]] = {}
        self.guest_lang: dict[int, str] = {}
        self.outbox: "queue.Queue[tuple[int, str, dict | None]]" = queue.Queue()
        self.stop_event = threading.Event()
        self.running = False
        self.offset = 0

    # ----- DB көмекшілері (қысқа lock, желі lock-тан тыс) -----
    def q(self, fn: Callable[[sqlite3.Connection], Any]) -> Any:
        with self.db.lock:
            conn = self.db.connect()
            try:
                res = fn(conn)
                conn.commit()
                return res
            finally:
                conn.close()

    def link_of(self, chat_id: int) -> sqlite3.Row | None:
        return self.q(lambda c: c.execute(
            "SELECT l.*, u.full_name, u.role FROM tg_links l JOIN sys_users u ON u.id = l.user_id WHERE l.chat_id = ?", (chat_id,)
        ).fetchone())

    def lang_of(self, chat_id: int, link: sqlite3.Row | None = None) -> str:
        if link is not None and link["lang"] in T:
            return link["lang"]
        return self.guest_lang.get(chat_id, "kk")

    # ----- жіберу -----
    def send(self, chat_id: int, text: str, markup: dict | None = None) -> None:
        params: dict[str, Any] = {"chat_id": chat_id, "text": text, "parse_mode": "HTML", "disable_web_page_preview": True}
        if markup:
            params["reply_markup"] = markup
        try:
            self.call("sendMessage", params)
        except TgError as e:
            print(f"[QALA Telegram] sendMessage қатесі: {e}")

    def enqueue(self, chat_id: int, text: str, markup: dict | None = None) -> None:
        self.outbox.put((chat_id, text, markup))

    def flush(self) -> None:
        while True:
            try:
                chat_id, text, markup = self.outbox.get_nowait()
            except queue.Empty:
                return
            self.send(chat_id, text, markup)

    def menu(self, lang: str) -> dict:
        t = T[lang]
        return {"keyboard": [[{"text": t["btn_new"]}, {"text": t["btn_my"]}], [{"text": t["btn_status"]}, {"text": t["btn_lang"]}]], "resize_keyboard": True}

    # ----- кіріс жаңартулар -----
    def handle_update(self, upd: dict[str, Any]) -> None:
        try:
            if "callback_query" in upd:
                self.on_callback(upd["callback_query"])
            elif "message" in upd:
                self.on_message(upd["message"])
        except Exception as e:  # noqa: BLE001 — бір хабар қатесі ботты тоқтатпауы керек
            print(f"[QALA Telegram] өңдеу қатесі: {e!r}")
            chat = (upd.get("message") or upd.get("callback_query", {}).get("message") or {}).get("chat", {}).get("id")
            if chat:
                self.send(chat, T[self.guest_lang.get(chat, "kk")]["error"])

    def on_message(self, msg: dict[str, Any]) -> None:
        chat_id = msg["chat"]["id"]
        if msg["chat"].get("type") != "private":
            return
        frm = msg.get("from") or {}
        if chat_id not in self.guest_lang:
            lc = (frm.get("language_code") or "")[:2]
            self.guest_lang[chat_id] = lc if lc in ("ru", "en") else "kk"
        link = self.link_of(chat_id)
        lang = self.lang_of(chat_id, link)
        t = T[lang]
        text = (msg.get("text") or "").strip()
        text = BUTTONS.get(text, text)
        cmd, _, arg = text.partition(" ")
        cmd = cmd.split("@")[0].lower() if cmd.startswith("/") else ""
        arg = arg.strip()

        if cmd == "/start" and arg.startswith("login_"):
            return self.do_login(chat_id, arg[6:], link, lang)
        st0 = self.state.get(chat_id)
        if msg.get("contact") and st0 and st0.get("step") == "login_contact":
            return self.on_contact(chat_id, st0, msg["contact"], frm, lang)
        if cmd in ("/start", "/link"):
            if arg:
                return self.do_link(chat_id, arg, frm)
            if cmd == "/link" or not link:
                return self.send(chat_id, f"{t['hello']}\n\n{t['need_link']}", self.menu(lang))
            return self.send(chat_id, f"{t['hello']}\n\n{t['help']}", self.menu(lang))
        if cmd == "/help":
            return self.send(chat_id, t["help"], self.menu(lang))
        if cmd == "/lang":
            return self.send(chat_id, t["lang_pick"], {"inline_keyboard": [[
                {"text": "🇰🇿 Қазақша", "callback_data": "lang:kk"}, {"text": "🇷🇺 Русский", "callback_data": "lang:ru"}, {"text": "🇬🇧 English", "callback_data": "lang:en"},
            ]]})
        if cmd == "/cancel":
            self.state.pop(chat_id, None)
            return self.send(chat_id, t["cancelled"], self.menu(lang))
        if cmd == "/status":
            if arg:
                return self.show_status(chat_id, arg, link, lang)
            self.state[chat_id] = {"step": "status"}
            return self.send(chat_id, t["ask_reg"])

        # Төмендегілерге байланыстырылған аккаунт керек
        if cmd in ("/new", "/my", "/unlink") and not link:
            return self.send(chat_id, t["need_link"], self.menu(lang))
        if cmd == "/unlink":
            self.q(lambda c: c.execute("DELETE FROM tg_links WHERE chat_id = ?", (chat_id,)))
            self.state.pop(chat_id, None)
            return self.send(chat_id, t["unlinked"], {"remove_keyboard": True})
        if cmd == "/my":
            return self.show_my(chat_id, link, lang)
        if cmd == "/new":
            self.state[chat_id] = {"step": "desc"}
            return self.send(chat_id, t["ask_desc"], {"keyboard": [[{"text": t["btn_cancel"]}]], "resize_keyboard": True})

        st = self.state.get(chat_id)
        if st and st["step"] == "status" and text:
            self.state.pop(chat_id, None)
            return self.show_status(chat_id, text, link, lang)
        if st and link and st["step"] == "desc" and text:
            return self.on_desc(chat_id, st, text, lang)
        if st and link and st["step"] == "addr":
            if msg.get("location"):
                return self.on_location(chat_id, st, msg["location"], lang)
            if text:
                return self.on_address(chat_id, st, text, lang)
        if REG_RE.search(text):
            return self.show_status(chat_id, text, link, lang)
        return self.send(chat_id, t["unknown"] if link else t["need_link"], self.menu(lang))

    # ----- байланыстыру -----
    def do_link(self, chat_id: int, code: str, frm: dict[str, Any]) -> None:
        code = code.strip().upper()
        lang = self.guest_lang.get(chat_id, "kk")
        username = frm.get("username") or " ".join(x for x in (frm.get("first_name"), frm.get("last_name")) if x)

        def tx(c: sqlite3.Connection):
            row = c.execute("SELECT user_id FROM tg_link_codes WHERE code = ? AND expires_at >= datetime('now')", (code,)).fetchone()
            if not row:
                return None
            c.execute("DELETE FROM tg_link_codes WHERE code = ?", (code,))
            self._link_chat(c, chat_id, row["user_id"], username, lang)
            return c.execute("SELECT full_name FROM sys_users WHERE id = ?", (row["user_id"],)).fetchone()["full_name"]

        name = self.q(tx)
        t = T[lang]
        if not name:
            return self.send(chat_id, t["bad_code"])
        self.send(chat_id, t["linked"].format(name=html.escape(name)) + "\n\n" + t["help"], self.menu(lang))

    @staticmethod
    def _tg_name(frm: dict[str, Any]) -> str:
        return frm.get("username") or " ".join(x for x in (frm.get("first_name"), frm.get("last_name")) if x)

    @staticmethod
    def _link_chat(c: sqlite3.Connection, chat_id: int, user_id: int, username: str, lang: str) -> None:
        c.execute("DELETE FROM tg_links WHERE chat_id = ? OR user_id = ?", (chat_id, user_id))
        c.execute("INSERT INTO tg_links (chat_id, user_id, username, lang) VALUES (?, ?, ?, ?)", (chat_id, user_id, (username or "")[:64], lang))
        c.execute(
            "INSERT INTO action_history (user_id, kind, title, details) VALUES (?, 'auth', ?, ?)",
            (user_id, "Telegram байланыстырылды", json.dumps({"username": username}, ensure_ascii=False)),
        )

    @staticmethod
    def _approve(c: sqlite3.Connection, login_id: int, user_id: int) -> bool:
        cur = c.execute(
            "UPDATE tg_logins SET status = 'approved', user_id = ? WHERE id = ? AND status = 'pending' AND expires_at >= datetime('now')",
            (user_id, login_id),
        )
        if cur.rowcount:
            c.execute("INSERT INTO action_history (user_id, kind, title, details) VALUES (?, 'auth', 'Telegram арқылы кіру расталды', '{}')", (user_id,))
        return cur.rowcount > 0

    # ----- сайтқа Telegram арқылы кіру -----
    def do_login(self, chat_id: int, token: str, link: sqlite3.Row | None, lang: str) -> None:
        t = T[lang]
        row = self.q(lambda c: c.execute(
            "SELECT id, ip, agent FROM tg_logins WHERE token_hash = ? AND status = 'pending' AND expires_at >= datetime('now')", (_sha(token),)
        ).fetchone())
        if not row:
            return self.send(chat_id, t["login_expired"], self.menu(lang))
        if link:
            return self.send(
                chat_id,
                t["login_confirm"].format(name=html.escape(link["full_name"]), device=html.escape(describe_agent(row["agent"])), ip=html.escape(row["ip"] or "—")),
                {"inline_keyboard": [[{"text": t["login_yes"], "callback_data": f"login:ok:{row['id']}"}], [{"text": t["login_no"], "callback_data": f"login:no:{row['id']}"}]]},
            )
        self.state[chat_id] = {"step": "login_contact", "login_id": row["id"]}
        self.send(chat_id, t["ask_contact"], {
            "keyboard": [[{"text": t["btn_contact"], "request_contact": True}], [{"text": t["btn_cancel"]}]], "resize_keyboard": True, "one_time_keyboard": True,
        })

    def on_contact(self, chat_id: int, st: dict, contact: dict, frm: dict, lang: str) -> None:
        from qala_system import normalize_phone  # noqa: PLC0415

        t = T[lang]
        if not frm.get("id") or contact.get("user_id") != frm.get("id"):
            return self.send(chat_id, t["contact_not_own"])
        phone = normalize_phone(contact.get("phone_number"))
        if not phone:
            self.state.pop(chat_id, None)
            return self.send(chat_id, t["bad_phone"], self.menu(lang))
        users = self.q(lambda c: c.execute("SELECT id, full_name, role FROM sys_users WHERE phone = ?", (phone,)).fetchall())
        if any(u["role"] != "user" for u in users):
            self.state.pop(chat_id, None)
            return self.send(chat_id, t["login_staff"], self.menu(lang))
        if len(users) > 1:
            self.state.pop(chat_id, None)
            return self.send(chat_id, t["login_ambiguous"], self.menu(lang))
        name = " ".join(x for x in (contact.get("first_name"), contact.get("last_name")) if x).strip() or self._tg_name(frm) or "QALA"
        if not users:
            st.update(step="login_register", phone=phone, name=name[:80], tg=self._tg_name(frm))
            rows = [[{"text": DISTRICT_NAMES[d][lang], "callback_data": f"regd:{d}"} for d in list(DISTRICT_NAMES)[i:i + 2]] for i in range(0, 6, 2)]
            return self.send(chat_id, t["reg_district"].format(name=html.escape(st["name"]), phone=phone), {"inline_keyboard": rows})
        u = users[0]

        def tx(c: sqlite3.Connection) -> bool:
            self._link_chat(c, chat_id, u["id"], self._tg_name(frm), lang)
            return self._approve(c, st["login_id"], u["id"])

        approved = self.q(tx)
        self.state.pop(chat_id, None)
        self.send(chat_id, t["phone_linked"].format(name=html.escape(u["full_name"])), self.menu(lang))
        self.send(chat_id, t["login_done"] if approved else t["login_expired"])

    def register_via_tg(self, chat_id: int, st: dict, district: str, lang: str) -> None:
        import qala_system  # noqa: PLC0415

        t = T[lang]

        def tx(c: sqlite3.Connection) -> bool:
            email = f"tg{chat_id}@{TG_EMAIL_DOMAIN}"
            old = c.execute("SELECT id FROM sys_users WHERE email = ?", (email,)).fetchone()
            if old:
                uid = old["id"]
            else:
                cur = c.execute(
                    "INSERT INTO sys_users (full_name, email, phone, district, password_hash, password_set) VALUES (?, ?, ?, ?, ?, 0)",
                    (st["name"] if len(st["name"]) >= 3 else f"{st['name']} (Telegram)", email, st["phone"], district, qala_system.hash_password(secrets.token_urlsafe(24))),
                )
                uid = cur.lastrowid
                c.execute("INSERT INTO action_history (user_id, kind, title, details) VALUES (?, 'auth', 'Telegram арқылы тіркелу', '{}')", (uid,))
            self._link_chat(c, chat_id, uid, st.get("tg", ""), lang)
            return self._approve(c, st["login_id"], uid)

        approved = self.q(tx)
        self.state.pop(chat_id, None)
        self.send(chat_id, t["registered_tg"], self.menu(lang))
        self.send(chat_id, t["login_done"] if approved else t["login_expired"])

    def on_login_answer(self, chat_id: int, data: str, link: sqlite3.Row | None, lang: str) -> None:
        t = T[lang]
        try:
            _, answer, lid = data.split(":")
            login_id = int(lid)
        except ValueError:
            return None
        if not link:
            return self.send(chat_id, t["need_link"])
        if answer == "ok":
            ok_ = self.q(lambda c: self._approve(c, login_id, link["user_id"]))
            return self.send(chat_id, t["login_done"] if ok_ else t["login_expired"])
        self.q(lambda c: c.execute("UPDATE tg_logins SET status = 'denied' WHERE id = ? AND status = 'pending'", (login_id,)))
        return self.send(chat_id, t["login_denied"])

    # ----- өтініш беру қадамдары -----
    def on_desc(self, chat_id: int, st: dict, text: str, lang: str) -> None:
        t = T[lang]
        if len(text) < 10:
            return self.send(chat_id, t["short_desc"])
        st["desc"] = text[:2000]
        res = {"category": "other", "kind": "complaint", "reason": ""}
        if self.classify:
            try:
                res = self.classify(text) or res
            except Exception as e:  # noqa: BLE001
                print(f"[QALA Telegram] ЖИ жіктеу қатесі: {e!r}")
        st["category"] = res.get("category") if res.get("category") in CATS else "other"
        st["kind"] = res.get("kind") or "complaint"
        st["step"] = "cat"
        reason = f"\n<i>{html.escape(res['reason'])}</i>" if res.get("reason") else ""
        self.send(chat_id, t["ai_cat"].format(cat=CATS[st["category"]][lang], reason=reason), self.cat_keyboard(st["category"], lang))

    def cat_keyboard(self, current: str, lang: str) -> dict:
        rows, row = [], []
        for c in CATS:
            row.append({"text": ("✅ " if c == current else "") + CATS[c][lang], "callback_data": f"cat:{c}"})
            if len(row) == 2:
                rows.append(row)
                row = []
        if row:
            rows.append(row)
        return {"inline_keyboard": rows}

    def ask_address(self, chat_id: int, st: dict, lang: str) -> None:
        t = T[lang]
        st["step"] = "addr"
        self.send(chat_id, t["ask_addr"], {
            "keyboard": [[{"text": t["btn_loc"], "request_location": True}], [{"text": t["btn_cancel"]}]], "resize_keyboard": True,
        })

    def on_address(self, chat_id: int, st: dict, text: str, lang: str) -> None:
        from qala_system import nearest_district  # noqa: PLC0415 — циклдық импорттан қашу

        t = T[lang]
        hits = []
        if self.geocoder:
            try:
                hits = self.geocoder().search(text, limit=3)
            except Exception as e:  # noqa: BLE001
                print(f"[QALA Telegram] геокодер қатесі: {e!r}")
        hit = next((h for h in hits if h.get("precision") in ("house", "near_house", "street", "place")), None)
        if hit:
            st.update(address=hit["label"], lat=hit["lat"], lng=hit["lng"], district=nearest_district(hit["lat"], hit["lng"]))
            self.send(chat_id, t["addr_found"].format(label=html.escape(hit["label"])), self.menu(lang))
            return self.ask_confirm(chat_id, st, lang)
        st.update(address=text[:200], lat=None, lng=None, step="district")
        rows = [[{"text": DISTRICT_NAMES[d][lang], "callback_data": f"dist:{d}"} for d in list(DISTRICT_NAMES)[i:i + 2]] for i in range(0, 6, 2)]
        self.send(chat_id, t["addr_not_found"], {"inline_keyboard": rows})

    def on_location(self, chat_id: int, st: dict, loc: dict, lang: str) -> None:
        from qala_system import nearest_district  # noqa: PLC0415

        lat, lng = float(loc["latitude"]), float(loc["longitude"])
        label = None
        if self.geocoder:
            try:
                r = self.geocoder().reverse(lat, lng, max_km=0.3)
                label = r and r["label"]
            except Exception as e:  # noqa: BLE001
                print(f"[QALA Telegram] кері геокодер қатесі: {e!r}")
        st.update(address=label or f"{lat:.5f}, {lng:.5f}", lat=lat, lng=lng, district=nearest_district(lat, lng))
        self.send(chat_id, T[lang]["addr_found"].format(label=html.escape(st["address"])), self.menu(lang))
        self.ask_confirm(chat_id, st, lang)

    def ask_confirm(self, chat_id: int, st: dict, lang: str) -> None:
        from qala_system import REQUEST_AGENCY  # noqa: PLC0415

        t = T[lang]
        st["step"] = "confirm"
        self.send(chat_id, t["confirm"].format(
            cat=CATS[st["category"]][lang], addr=html.escape(st["address"]), district=DISTRICT_NAMES[st["district"]][lang],
            agency=html.escape(REQUEST_AGENCY[st["category"]]), desc=f"<i>{html.escape(st['desc'])}</i>",
        ), {"inline_keyboard": [[{"text": t["send"], "callback_data": "send"}], [{"text": t["restart"], "callback_data": "restart"}, {"text": t["cancel"], "callback_data": "cancel"}]]})

    def submit(self, chat_id: int, st: dict, link: sqlite3.Row, lang: str) -> None:
        import qala_system  # noqa: PLC0415

        def tx(c: sqlite3.Connection):
            rec = qala_system.insert_request(
                c, link["user_id"], {
                    "category": st["category"], "district": st["district"], "address": st["address"], "description": st["desc"],
                    "lat": st.get("lat"), "lng": st.get("lng"),
                }, st.get("kind") if st.get("kind") in qala_system.REQUEST_KINDS else "complaint", True, source="Telegram",
            )
            c.execute(
                "INSERT INTO action_history (user_id, kind, title, details) VALUES (?, 'request', ?, ?)",
                (link["user_id"], f"Жаңа өтініш {rec['reg_no']} (Telegram)", json.dumps({"category": st["category"], "district": st["district"]})),
            )
            return rec

        rec = self.q(tx)
        self.state.pop(chat_id, None)
        self.send(chat_id, T[lang]["created"].format(reg=rec["reg_no"], agency=html.escape(rec["recipient"]), deadline=fmt_date(rec["deadline"])), self.menu(lang))

    # ----- көру -----
    def show_my(self, chat_id: int, link: sqlite3.Row, lang: str) -> None:
        t = T[lang]
        rows = self.q(lambda c: c.execute(
            "SELECT id, reg_no, category, address, status, deadline, "
            "(status IN ('review','in_progress') AND deadline < datetime('now')) AS overdue "
            "FROM citizen_requests WHERE user_id = ? ORDER BY created_at DESC, id DESC LIMIT 7", (link["user_id"],)
        ).fetchall())
        if not rows:
            return self.send(chat_id, t["my_empty"], self.menu(lang))
        lines = [t["my_title"]]
        for r in rows:
            due = t["overdue"] if r["overdue"] else (f"📅 {t['deadline']}: {fmt_date(r['deadline'])}" if r["status"] in ("review", "in_progress") else "")
            lines.append(
                f"\n{STATUS_ICON.get(r['status'], '•')} <code>{r['reg_no']}</code> — <b>{STATUS[r['status']][lang]}</b>\n"
                f"{CATS.get(r['category'], CATS['other'])[lang]} · {html.escape(r['address'])}" + (f"\n{due}" if due else "")
            )
        buttons = [[{"text": f"🔎 {r['reg_no']}", "callback_data": f"show:{r['id']}"}] for r in rows[:3]]
        self.send(chat_id, "\n".join(lines), {"inline_keyboard": buttons})

    def show_status(self, chat_id: int, text: str, link: sqlite3.Row | None, lang: str, rid: int | None = None) -> None:
        t = T[lang]
        m = REG_RE.search(text or "")
        uid = link["user_id"] if link else -1
        if rid is None and not m:
            return self.send(chat_id, t["not_found"])
        row = self.q(lambda c: c.execute(
            "SELECT * FROM citizen_requests WHERE " + ("id = ?" if rid is not None else "upper(reg_no) = ?") + " AND (is_public = 1 OR user_id = ?)",
            (rid if rid is not None else m.group(0).upper(), uid),
        ).fetchone())
        if not row:
            return self.send(chat_id, t["not_found"])
        msg = t["status_card"].format(
            icon=STATUS_ICON.get(row["status"], "•"), reg=row["reg_no"], status=STATUS[row["status"]][lang],
            cat=CATS.get(row["category"], CATS["other"])[lang], addr=html.escape(row["address"]),
            created=fmt_date(row["created_at"]), agency=html.escape(row["recipient"] or ""),
        )
        if row["admin_comment"] and row["status"] in ("resolved", "rejected", "in_progress"):
            msg += "\n\n" + t["answer"].format(text=html.escape(row["admin_comment"][:1500]))
        self.send(chat_id, msg)

    # ----- inline батырмалар -----
    def on_callback(self, cq: dict[str, Any]) -> None:
        data = cq.get("data") or ""
        msg = cq.get("message") or {}
        chat_id = msg.get("chat", {}).get("id")
        try:
            self.call("answerCallbackQuery", {"callback_query_id": cq["id"]})
        except TgError:
            pass
        if chat_id is None:
            return
        link = self.link_of(chat_id)
        if data.startswith("lang:"):
            lang = data[5:] if data[5:] in T else "kk"
            self.guest_lang[chat_id] = lang
            if link:
                self.q(lambda c: c.execute("UPDATE tg_links SET lang = ? WHERE chat_id = ?", (lang, chat_id)))
            return self.send(chat_id, T[lang]["lang_set"], self.menu(lang))
        lang = self.lang_of(chat_id, link)
        t = T[lang]
        if data.startswith("show:"):
            return self.show_status(chat_id, "", link, lang, rid=int(data[5:]))
        if data.startswith("rate:"):
            return self.on_rate(chat_id, data, link, lang)
        if data.startswith("login:"):
            self.edit_markup(chat_id, msg, None)
            return self.on_login_answer(chat_id, data, link, lang)
        st = self.state.get(chat_id)
        if data.startswith("regd:") and st and st.get("step") == "login_register" and data[5:] in DISTRICT_NAMES:
            self.edit_markup(chat_id, msg, None)
            return self.register_via_tg(chat_id, st, data[5:], lang)
        if not link or not st:
            return self.send(chat_id, t["unknown"] if link else t["need_link"], self.menu(lang))
        if data.startswith("cat:") and st["step"] in ("cat", "addr") and data[4:] in CATS:
            st["category"] = data[4:]
            self.edit_markup(chat_id, msg, None)
            self.send(chat_id, f"✅ {CATS[st['category']][lang]}")
            return self.ask_address(chat_id, st, lang)
        if data.startswith("dist:") and st["step"] == "district" and data[5:] in DISTRICT_NAMES:
            from qala_system import DISTRICT_BY_ID  # noqa: PLC0415

            d = DISTRICT_BY_ID[data[5:]]
            st.update(district=d["id"], lat=d["lat"], lng=d["lng"])
            self.edit_markup(chat_id, msg, None)
            return self.ask_confirm(chat_id, st, lang)
        if st["step"] == "confirm":
            self.edit_markup(chat_id, msg, None)
            if data == "send":
                return self.submit(chat_id, st, link, lang)
            if data == "restart":
                self.state[chat_id] = {"step": "desc"}
                return self.send(chat_id, t["ask_desc"])
            if data == "cancel":
                self.state.pop(chat_id, None)
                return self.send(chat_id, t["cancelled"], self.menu(lang))
        return None

    def on_rate(self, chat_id: int, data: str, link: sqlite3.Row | None, lang: str) -> None:
        t = T[lang]
        try:
            _, rid_s, n_s = data.split(":")
            rid, n = int(rid_s), int(n_s)
        except ValueError:
            return None
        if not link or not 1 <= n <= 5:
            return self.send(chat_id, t["rate_denied"])

        def tx(c: sqlite3.Connection) -> bool:
            cur = c.execute(
                "UPDATE citizen_requests SET rating = ? WHERE id = ? AND user_id = ? AND status IN ('resolved','rejected')",
                (n, rid, link["user_id"]),
            )
            return cur.rowcount > 0

        if not self.q(tx):
            return self.send(chat_id, t["rate_denied"])
        return self.send(chat_id, t["rated"].format(stars="⭐" * n))

    def edit_markup(self, chat_id: int, msg: dict, markup: dict | None) -> None:
        if not msg.get("message_id"):
            return
        try:
            self.call("editMessageReplyMarkup", {"chat_id": chat_id, "message_id": msg["message_id"], "reply_markup": markup or {"inline_keyboard": []}})
        except TgError:
            pass

    # ----- циклдар -----
    def setup(self) -> None:
        me = self.call("getMe", {})
        BOT_INFO.update(me or {})
        try:
            self.call("deleteWebhook", {"drop_pending_updates": False})
            cmds = {
                "kk": [("new", "Жаңа өтініш"), ("my", "Менің өтініштерім"), ("status", "Мәртебені тексеру"), ("lang", "Тіл"), ("help", "Көмек")],
                "ru": [("new", "Новое обращение"), ("my", "Мои обращения"), ("status", "Проверить статус"), ("lang", "Язык"), ("help", "Помощь")],
                "en": [("new", "New appeal"), ("my", "My appeals"), ("status", "Check status"), ("lang", "Language"), ("help", "Help")],
            }
            for lc, items in cmds.items():
                p: dict[str, Any] = {"commands": [{"command": c, "description": d} for c, d in items]}
                if lc != "kk":
                    p["language_code"] = lc
                self.call("setMyCommands", p)
        except TgError as e:
            print(f"[QALA Telegram] баптау ескертуі: {e}")

    def poll_loop(self) -> None:
        delay = 2.0
        while not self.stop_event.is_set():
            try:
                if not BOT_INFO:
                    self.setup()
                    print(f"[QALA Telegram] бот іске қосылды: @{BOT_INFO.get('username')}")
                updates = self.call("getUpdates", {"offset": self.offset, "timeout": POLL_TIMEOUT, "allowed_updates": ["message", "callback_query"]})
                delay = 2.0
                for upd in updates or []:
                    self.offset = max(self.offset, int(upd["update_id"]) + 1)
                    self.handle_update(upd)
            except TgError as e:
                print(f"[QALA Telegram] байланыс қатесі: {e} (қайталау {int(delay)} с)")
                self.stop_event.wait(delay)
                delay = min(delay * 2, 60)

    def send_loop(self) -> None:
        while not self.stop_event.is_set():
            try:
                chat_id, text, markup = self.outbox.get(timeout=1)
            except queue.Empty:
                continue
            self.send(chat_id, text, markup)

    def start(self) -> None:
        self.running = True
        threading.Thread(target=self.poll_loop, name="qala-tg-poll", daemon=True).start()
        threading.Thread(target=self.send_loop, name="qala-tg-send", daemon=True).start()

    def stop(self) -> None:
        self.stop_event.set()
        self.running = False


def start(db: Any, geocoder: Callable[[], Any] | None = None) -> TelegramBot | None:
    """server.bootstrap() шақырады. Токен жоқ болса — ештеңе істемейді."""
    global _bot
    tok = token()
    if not tok or _bot:
        return _bot
    import qala_ai  # noqa: PLC0415
    import qala_system  # noqa: PLC0415

    def classify(text: str) -> dict[str, Any]:
        return qala_ai.classify(text, qala_system.ask_gemini if qala_system.gemini_configured() else None)

    _bot = TelegramBot(db, http_transport(tok), geocoder, classify)
    _bot.start()
    return _bot


def set_bot(bot: TelegramBot | None) -> None:
    """Тесттер үшін."""
    global _bot
    _bot = bot
