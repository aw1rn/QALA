"""
QALA Жүйе — тұрғындарға арналған қалалық жүйе (Python бэкенді).

Модульдер (бір файлда, бөлімдерге бөлінген):
  * data     — SQLite схемасы, бастапқы деректер, жеке кестелерді пайдаланушыға бөлу
  * auth     — тіркелу, кіру, сеанс (HttpOnly cookie + Bearer), шығу, құпиясөзді қалпына келтіру
  * map      — қалалық нысандар (емхана, мектеп, саябақ, ХҚКО, дәріхана, балабақша)
  * requests — тұрғын өтініштері
  * reports  — статистика, AHP / салмақталған қосынды, есепті поштаға жіберу (SMTP)
  * ai       — жақын нысандарды ұсыну, мәселелі аудандарды болжау, 3 деректер жиынында тексеру

Тек стандартты кітапхана қолданылады (pip қажет емес).
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import math
import os
import re
import secrets
import smtplib
import sqlite3
import ssl
import threading
import time
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta, timezone
from email.message import EmailMessage
from pathlib import Path
from typing import Any, Callable

import qala_ai
import qala_features
import qala_pay
import qala_telegram

# --------------------------------------------------------------------------- #
# Анықтамалықтар
# --------------------------------------------------------------------------- #
DISTRICTS = [
    {"id": "almaty", "kk": "Алматы", "ru": "Алматинский", "lat": 51.148, "lng": 71.49},
    {"id": "baikonur", "kk": "Байқоңыр", "ru": "Байконур", "lat": 51.172, "lng": 71.448},
    {"id": "yesil", "kk": "Есіл", "ru": "Есиль", "lat": 51.125, "lng": 71.425},
    {"id": "saryarka", "kk": "Сарыарқа", "ru": "Сарыарка", "lat": 51.183, "lng": 71.395},
    {"id": "nura", "kk": "Нұра", "ru": "Нура", "lat": 51.075, "lng": 71.41},
    {"id": "sarayshyk", "kk": "Сарайшық", "ru": "Сарайшык", "lat": 51.105, "lng": 71.468},
]
DISTRICT_IDS = [d["id"] for d in DISTRICTS]
DISTRICT_BY_ID = {d["id"]: d for d in DISTRICTS}
OBJECT_CATEGORIES = ["clinic", "school", "park", "con", "pharmacy", "kindergarten"]
REQUEST_CATEGORIES = ["road", "light", "garbage", "water", "heating", "transport", "other"]
REQUEST_STATUSES = ["review", "in_progress", "resolved", "rejected"]
# eOtinish сияқты: өтініш түрі, жауапты мекеме, қарау мерзімі
REQUEST_KINDS = ["complaint", "statement", "proposal", "inquiry"]
REQUEST_DEADLINE_DAYS = 15
REQUEST_AGENCY = {
    "road": "Жолаушылар көлігі және автомобиль жолдары басқармасы",
    "light": "Энергетика және ТКШ басқармасы",
    "garbage": "Экология және табиғатты пайдалану басқармасы",
    "water": "«Астана Су Арнасы» МКК",
    "heating": "«Астана-Энергия» АҚ",
    "transport": "«Astana LRT» / Қалалық көлік басқармасы",
    "other": "Аудан әкімдігі",
}
# Мерзімі өткен өтініштер үшін «мерзімі өтті» белгісі (SQL өрнегі)
OVERDUE_SQL = "(r.status IN ('review','in_progress') AND r.deadline < datetime('now'))"

HISTORY_KINDS = ["search", "compare", "ai", "export", "request", "auth"]

DEFAULT_ADMIN_EMAIL = "admin@qala.kz"
DEFAULT_ADMIN_PASSWORD = "Admin2026!"
SESSION_DAYS = 7
COOKIE_NAME = "qala_session"
MAX_BODY_BYTES = 15 * 1024 * 1024

EMAIL_RE = re.compile(r"^[^\s@]+@[^\s@]+\.[^\s@]{2,}$")

# Пайдаланушыға тиесілі (жеке) кестелер: әр тұрғын тек өз жазбаларын көреді
PERSONAL_TABLES = [
    "wallet_transactions",
    "plans",
    "favorite_movies",
    "tv_favorites",
    "tv_history",
    "reminders",
    "cinema_tickets",
    "map_bookmarks",
    "route_history",
    "parking_sessions",
    "utility_readings",
    "ikomek_reports",
    "garage_vehicles",
    "map_notes",
    "app_settings",
]


def normalize_phone(raw: Any) -> str | None:
    digits = re.sub(r"\D", "", str(raw or ""))
    if len(digits) == 11 and digits[0] in "78" and digits[1] == "7":
        return "+7" + digits[1:]
    if len(digits) == 10 and digits[0] == "7":
        return "+7" + digits
    return None


def is_strong_password(p: Any) -> bool:
    return isinstance(p, str) and len(p) >= 8 and any(ch.isalpha() for ch in p) and any(ch.isdigit() for ch in p)


def haversine_km(a: dict | tuple, b: dict | tuple) -> float:
    lat1, lng1 = (a["lat"], a["lng"]) if isinstance(a, dict) else a
    lat2, lng2 = (b["lat"], b["lng"]) if isinstance(b, dict) else b
    r = 6371.0
    d_lat = math.radians(lat2 - lat1)
    d_lng = math.radians(lng2 - lng1)
    s = math.sin(d_lat / 2) ** 2 + math.cos(math.radians(lat1)) * math.cos(math.radians(lat2)) * math.sin(d_lng / 2) ** 2
    return 2 * r * math.asin(math.sqrt(s))


def nearest_district(lat: float, lng: float) -> str:
    return min(DISTRICTS, key=lambda d: haversine_km((lat, lng), d))["id"]


def mulberry32(seed: int) -> Callable[[], float]:
    """Детерминирленген генератор — демо-деректер әр іске қосуда бірдей болуы үшін."""
    state = [seed & 0xFFFFFFFF]

    def rnd() -> float:
        state[0] = (state[0] + 0x6D2B79F5) & 0xFFFFFFFF
        t = state[0]
        t = ((t ^ (t >> 15)) * (1 | t)) & 0xFFFFFFFF
        t = (t + (((t ^ (t >> 7)) * (61 | t)) & 0xFFFFFFFF)) & 0xFFFFFFFF ^ t
        return ((t ^ (t >> 14)) & 0xFFFFFFFF) / 4294967296

    return rnd


# --------------------------------------------------------------------------- #
# Құпиясөз хэші (scrypt, Node нұсқасымен үйлесімді) және токендер
# --------------------------------------------------------------------------- #
def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(password.encode("utf-8"), salt=salt, n=16384, r=8, p=1, dklen=64, maxmem=64 * 1024 * 1024)
    return f"scrypt${salt.hex()}${digest.hex()}"


def verify_password(password: str, stored: str) -> bool:
    try:
        algo, salt_hex, hash_hex = str(stored or "").split("$")
    except ValueError:
        return False
    if algo != "scrypt":
        return False
    expected = bytes.fromhex(hash_hex)
    actual = hashlib.scrypt(password.encode("utf-8"), salt=bytes.fromhex(salt_hex), n=16384, r=8, p=1, dklen=len(expected), maxmem=64 * 1024 * 1024)
    return hmac.compare_digest(expected, actual)


def sha256(s: str) -> str:
    return hashlib.sha256(s.encode("utf-8")).hexdigest()


def now_sql() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


# --------------------------------------------------------------------------- #
# Ағымдағы пайдаланушы (әр сұраныс жеке ағында орындалады)
# --------------------------------------------------------------------------- #
_ctx = threading.local()


def current_user_id() -> int | None:
    return getattr(_ctx, "user_id", None)


# --------------------------------------------------------------------------- #
# DATA: схема
# --------------------------------------------------------------------------- #
SCHEMA = """
CREATE TABLE IF NOT EXISTS sys_users (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  full_name TEXT NOT NULL,
  email TEXT NOT NULL UNIQUE COLLATE NOCASE,
  phone TEXT NOT NULL,
  district TEXT NOT NULL,
  password_hash TEXT NOT NULL,
  role TEXT NOT NULL DEFAULT 'user' CHECK (role IN ('user','admin','executor')),
  created_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE TABLE IF NOT EXISTS sys_sessions (
  token_hash TEXT PRIMARY KEY,
  user_id INTEGER NOT NULL REFERENCES sys_users(id) ON DELETE CASCADE,
  created_at TEXT NOT NULL DEFAULT (datetime('now')),
  expires_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_sys_sessions_user ON sys_sessions(user_id);
CREATE TABLE IF NOT EXISTS sys_password_resets (
  email TEXT PRIMARY KEY COLLATE NOCASE,
  code_hash TEXT NOT NULL,
  expires_at TEXT NOT NULL,
  attempts INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS sys_districts (
  id TEXT PRIMARY KEY,
  name_kk TEXT NOT NULL,
  name_ru TEXT NOT NULL,
  lat REAL NOT NULL,
  lng REAL NOT NULL,
  infrastructure REAL NOT NULL,
  transport REAL NOT NULL,
  ecology REAL NOT NULL,
  price REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS city_objects (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  name TEXT NOT NULL,
  category TEXT NOT NULL,
  district TEXT NOT NULL REFERENCES sys_districts(id),
  address TEXT NOT NULL DEFAULT '',
  hours TEXT NOT NULL DEFAULT '',
  phone TEXT NOT NULL DEFAULT '',
  rating REAL NOT NULL DEFAULT 4.0,
  lat REAL NOT NULL,
  lng REAL NOT NULL,
  description TEXT NOT NULL DEFAULT '',
  created_at TEXT NOT NULL DEFAULT (datetime('now')),
  updated_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_city_objects_cat ON city_objects(category, district);
CREATE TABLE IF NOT EXISTS citizen_requests (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  user_id INTEGER NOT NULL REFERENCES sys_users(id) ON DELETE CASCADE,
  category TEXT NOT NULL,
  district TEXT NOT NULL REFERENCES sys_districts(id),
  address TEXT NOT NULL,
  description TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'review',
  admin_comment TEXT NOT NULL DEFAULT '',
  lat REAL,
  lng REAL,
  created_at TEXT NOT NULL DEFAULT (datetime('now')),
  updated_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_requests_user ON citizen_requests(user_id);
CREATE INDEX IF NOT EXISTS idx_requests_district ON citizen_requests(district, created_at);
CREATE TABLE IF NOT EXISTS request_events (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  request_id INTEGER NOT NULL REFERENCES citizen_requests(id) ON DELETE CASCADE,
  status TEXT NOT NULL,
  comment TEXT NOT NULL DEFAULT '',
  actor TEXT NOT NULL DEFAULT 'system',
  actor_name TEXT NOT NULL DEFAULT '',
  created_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_request_events ON request_events(request_id, created_at);
CREATE TABLE IF NOT EXISTS request_votes (
  request_id INTEGER NOT NULL REFERENCES citizen_requests(id) ON DELETE CASCADE,
  user_id INTEGER NOT NULL REFERENCES sys_users(id) ON DELETE CASCADE,
  created_at TEXT NOT NULL DEFAULT (datetime('now')),
  PRIMARY KEY (request_id, user_id)
);
CREATE TABLE IF NOT EXISTS action_history (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  user_id INTEGER NOT NULL REFERENCES sys_users(id) ON DELETE CASCADE,
  kind TEXT NOT NULL CHECK (kind IN ('search','compare','ai','export','request','auth')),
  title TEXT NOT NULL,
  details TEXT NOT NULL DEFAULT '{}',
  created_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_history_user ON action_history(user_id, created_at);
CREATE TABLE IF NOT EXISTS quiz_results (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  district TEXT NOT NULL,
  answers TEXT NOT NULL DEFAULT '{}',
  created_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE TABLE IF NOT EXISTS city_news (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  title_kk TEXT NOT NULL,
  title_ru TEXT NOT NULL,
  body_kk TEXT NOT NULL,
  body_ru TEXT NOT NULL,
  tag TEXT NOT NULL,
  published_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS sys_audit (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  actor_id INTEGER,
  actor_name TEXT NOT NULL DEFAULT '',
  action TEXT NOT NULL,
  target TEXT NOT NULL DEFAULT '',
  details TEXT NOT NULL DEFAULT '',
  created_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_audit_created ON sys_audit(created_at);
CREATE TABLE IF NOT EXISTS sys_petitions (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  user_id INTEGER NOT NULL,
  author_name TEXT NOT NULL DEFAULT '',
  title TEXT NOT NULL,
  body TEXT NOT NULL,
  district TEXT NOT NULL DEFAULT '',
  target_votes INTEGER NOT NULL DEFAULT 100,
  status TEXT NOT NULL DEFAULT 'open',
  created_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE TABLE IF NOT EXISTS sys_petition_votes (
  petition_id INTEGER NOT NULL,
  user_id INTEGER NOT NULL,
  created_at TEXT NOT NULL DEFAULT (datetime('now')),
  PRIMARY KEY (petition_id, user_id)
);
CREATE TABLE IF NOT EXISTS sys_ledger (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  actor_id INTEGER,
  actor_name TEXT NOT NULL DEFAULT '',
  action TEXT NOT NULL,
  target TEXT NOT NULL DEFAULT '',
  details TEXT NOT NULL DEFAULT '',
  created_at TEXT NOT NULL DEFAULT (datetime('now')),
  prev_hash TEXT NOT NULL DEFAULT 'GENESIS',
  hash TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_ledger_created ON sys_ledger(created_at);
"""


class SystemDB:
    """Дерекқорға қосылу. server.py-дегі DB_LOCK ортақ қолданылады."""

    def __init__(self, db_path: Path, lock: threading.Lock):
        self.db_path = db_path
        self.lock = lock

    def connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, check_same_thread=False, timeout=10)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        return conn


# --------------------------------------------------------------------------- #
# DATA: жеке кестелерді пайдаланушыға бөлу
# --------------------------------------------------------------------------- #
def _table_columns(conn: sqlite3.Connection, table: str, schema: str = "main") -> list[sqlite3.Row]:
    return conn.execute(f"PRAGMA {schema}.table_info({table})").fetchall()


def migrate_personal_tables(conn: sqlite3.Connection, owner_id: int) -> None:
    """Әр жеке кестеге user_id бағанын қосады (кестені қайта құрып, PRIMARY KEY (user_id, id)).
    Бұрынғы жазбалар иесіне (әкімшіге) беріледі; app_settings-тің көшірмесі әдепкі мән (user_id=0) болып қалады."""
    for table in PERSONAL_TABLES:
        cols = _table_columns(conn, table)
        if not cols or any(c["name"] == "user_id" for c in cols):
            continue
        pk_cols = [c["name"] for c in sorted(cols, key=lambda c: c["pk"]) if c["pk"] > 0]
        col_defs = []
        for c in cols:
            d = f'"{c["name"]}" {c["type"] or ""}'
            if c["notnull"]:
                d += " NOT NULL"
            if c["dflt_value"] is not None:
                d += f" DEFAULT ({c['dflt_value']})"
            col_defs.append(d)
        pk = ", ".join(["user_id"] + [f'"{p}"' for p in pk_cols]) if pk_cols else "user_id, rowid"
        names = ", ".join(f'"{c["name"]}"' for c in cols)
        conn.execute(f'CREATE TABLE "{table}__new" (user_id INTEGER NOT NULL DEFAULT 0, {", ".join(col_defs)}, PRIMARY KEY ({pk}))')
        conn.execute(f'INSERT INTO "{table}__new" (user_id, {names}) SELECT ?, {names} FROM "{table}"', (owner_id,))
        if table == "app_settings":
            conn.execute(f'INSERT OR IGNORE INTO "{table}__new" (user_id, {names}) SELECT 0, {names} FROM "{table}"')
        conn.execute(f'DROP TABLE "{table}"')
        conn.execute(f'ALTER TABLE "{table}__new" RENAME TO "{table}"')
    conn.commit()


_view_sql_cache: dict[int, str] = {}
_view_sql_lock = threading.Lock()


def _build_view_sql(conn: sqlite3.Connection, uid: int) -> str:
    parts: list[str] = []
    for table in PERSONAL_TABLES:
        cols = [c for c in _table_columns(conn, table) if c["name"] != "user_id"]
        if not cols:
            continue
        pk_cols = [c["name"] for c in cols if c["pk"] > 0] or [cols[0]["name"]]
        names = [c["name"] for c in cols]
        q = lambda n: f'"{n}"'  # noqa: E731
        col_list = ", ".join(q(n) for n in names)
        where_pk = " AND ".join(f"{q(p)} = OLD.{q(p)}" for p in pk_cols)
        if table == "app_settings":
            parts.append(
                f"CREATE TEMP VIEW app_settings AS SELECT {col_list} FROM main.app_settings WHERE user_id = {uid} "
                f"UNION ALL SELECT {', '.join('d.' + q(n) for n in names)} FROM main.app_settings d WHERE d.user_id = 0 "
                f"AND NOT EXISTS (SELECT 1 FROM main.app_settings x WHERE x.user_id = {uid} AND x.key = d.key);"
            )
        else:
            parts.append(f"CREATE TEMP VIEW {q(table)} AS SELECT {col_list} FROM main.{q(table)} WHERE user_id = {uid};")
        values = ", ".join(
            f"COALESCE(NEW.{q(c['name'])}, {c['dflt_value']})" if c["dflt_value"] is not None else f"NEW.{q(c['name'])}" for c in cols
        )
        parts.append(
            f"CREATE TEMP TRIGGER {q(table + '__ins')} INSTEAD OF INSERT ON {q(table)} BEGIN "
            f"INSERT INTO main.{q(table)} (user_id, {col_list}) VALUES ({uid}, {values}); END;"
        )
        if table == "app_settings":
            parts.append(
                f"CREATE TEMP TRIGGER app_settings__upd INSTEAD OF UPDATE ON app_settings BEGIN "
                f"INSERT OR REPLACE INTO main.app_settings (user_id, {col_list}) VALUES ({uid}, {', '.join('NEW.' + q(n) for n in names)}); END;"
            )
        else:
            sets = ", ".join(f"{q(n)} = NEW.{q(n)}" for n in names)
            parts.append(
                f"CREATE TEMP TRIGGER {q(table + '__upd')} INSTEAD OF UPDATE ON {q(table)} BEGIN "
                f"UPDATE main.{q(table)} SET {sets} WHERE user_id = {uid} AND {where_pk}; END;"
            )
        parts.append(
            f"CREATE TEMP TRIGGER {q(table + '__del')} INSTEAD OF DELETE ON {q(table)} BEGIN "
            f"DELETE FROM main.{q(table)} WHERE user_id = {uid} AND {where_pk}; END;"
        )
    return "\n".join(parts)


_shadow_broken = False  # noqa: PLW0603 — "qualified table names ... within triggers" тексерілгеннен кейін орнатылады


def prepare_connection(conn: sqlite3.Connection) -> sqlite3.Connection:
    """server.get_db() шақырады: сұраныс пайдаланушысы болса, жеке кестелерді
    TEMP VIEW арқылы «көлеңкелейді» — ескі SQL өзгеріссіз тек өз жазбаларын көреді.

    Кейбір SQLite нұсқаларында (мыс. Python 3.14 бумен келетін 3.53.x) TEMP VIEW
    үстіндегі INSTEAD OF триггер денесінде негізгі кестеге жазу мүмкін емес:
    "qualified table names are not allowed on INSERT, UPDATE, and DELETE
    statements within triggers". Бұл — ескі бір пайдаланушылық демо-кестелер
    үшін ғана қолданылатын үйлесімділік қабаты (profile, wallet_transactions,
    plans және т.б.) — негізгі жүйе (sys_users, sys_pay, sys_requests) мұны
    мүлде пайдаланбайды. Сондықтан мұндай SQLite-та дәл осы тетік ӨШІРІЛЕДІ
    (503 немесе дерек бұзу орнына): бір рет анықталады, содан соң бұл кестелер
    жеке пайдаланушыға бөлінбей, ортақ (ескі демо) күйінде қала береді —
    бүкіл сервердің құлауынан гөрі жақсы таңдау."""
    global _shadow_broken
    conn.execute("PRAGMA foreign_keys = ON")
    uid = current_user_id()
    if uid is None or _shadow_broken:
        return conn
    with _view_sql_lock:
        sql = _view_sql_cache.get(uid)
        if sql is None:
            sql = _build_view_sql(conn, int(uid))
            _view_sql_cache[uid] = sql
    try:
        conn.executescript(sql)
    except sqlite3.OperationalError as e:
        _shadow_broken = True
        print(f"[QALA Жүйе] Ескі кестелерді пайдаланушыға бөлу өшірілді (SQLite үйлесімсіздігі): {e!r}")
    return conn


# --------------------------------------------------------------------------- #
# DATA: бастапқы деректер
# --------------------------------------------------------------------------- #
def seed(conn: sqlite3.Connection, root_dir: Path) -> int:
    rnd = mulberry32(20261126)

    def count(sql: str) -> int:
        return conn.execute(sql).fetchone()[0]

    # 1) Әкімші және демо-тұрғын
    if not count("SELECT COUNT(*) FROM sys_users"):
        admin_email = os.environ.get("QALA_ADMIN_EMAIL") or DEFAULT_ADMIN_EMAIL
        admin_pass = os.environ.get("QALA_ADMIN_PASSWORD") or DEFAULT_ADMIN_PASSWORD
        conn.execute(
            "INSERT INTO sys_users (full_name, email, phone, district, password_hash, role, must_change_password) VALUES (?, ?, ?, ?, ?, 'admin', ?)",
            ("Qala Әкімші", admin_email, "+77010000000", "yesil", hash_password(admin_pass), 1 if admin_pass == DEFAULT_ADMIN_PASSWORD else 0),
        )
        conn.execute(
            "INSERT INTO sys_users (full_name, email, phone, district, password_hash, role) VALUES (?, ?, ?, ?, ?, 'user')",
            ("Демо Тұрғын", "demo@qala.kz", "+77020000000", "saryarka", hash_password("Demo2026!")),
        )
        print(f"[QALA Жүйе] Әкімші: {admin_email} (бірінші кіруде құпиясөзді ауыстыру талап етіледі) · Демо: demo@qala.kz / Demo2026!")

    # 2) Аудандар және критерийлер (демо, 1–10; баға — ₸/м² айына)
    if not count("SELECT COUNT(*) FROM sys_districts"):
        criteria = {
            "almaty": (6.5, 7.0, 6.0, 4300),
            "baikonur": (7.0, 7.5, 5.5, 4600),
            "yesil": (9.0, 8.0, 7.5, 7200),
            "saryarka": (7.5, 8.0, 6.5, 4800),
            "nura": (6.0, 5.5, 7.0, 5600),
            "sarayshyk": (6.5, 6.0, 8.0, 5900),
        }
        for d in DISTRICTS:
            conn.execute(
                "INSERT INTO sys_districts (id, name_kk, name_ru, lat, lng, infrastructure, transport, ecology, price) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (d["id"], d["kk"], d["ru"], d["lat"], d["lng"], *criteria[d["id"]]),
            )

    # 3) Қалалық нысандар
    if not count("SELECT COUNT(*) FROM city_objects"):
        rating = lambda: round(3.6 + rnd() * 1.3, 1)  # noqa: E731
        ins = "INSERT INTO city_objects (name, category, district, address, hours, phone, rating, lat, lng, description) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
        try:
            layers = json.loads((root_dir / "data" / "astana_layers.json").read_text("utf-8"))
            for p in layers.get("placesExtra", []):
                if p.get("category") not in ("clinic", "pharmacy"):
                    continue
                cat = p["category"]
                conn.execute(
                    ins,
                    (
                        p.get("name") or ("Емхана" if cat == "clinic" else "Дәріхана"),
                        cat,
                        nearest_district(p["lat"], p["lng"]),
                        p.get("address") or "",
                        p.get("hours") or ("Mo-Fr 08:00-20:00; Sa 09:00-14:00" if cat == "clinic" else ""),
                        p.get("phone") or "",
                        rating(),
                        p["lat"],
                        p["lng"],
                        "OpenStreetMap дерегі",
                    ),
                )
        except Exception as e:  # noqa: BLE001
            print("[QALA Жүйе] astana_layers.json оқылмады:", e)
        parks = [
            ("Орталық саябақ", 51.1555, 71.4165, "Түркістан көшесі"),
            ("Президенттік саябақ", 51.1205, 71.4405, "Мәңгілік Ел даңғылы"),
            ("Ғашықтар саябағы", 51.1295, 71.4185, "Нұржол бульвары"),
            ("Ботаникалық бақ", 51.1075, 71.4155, "Тұран даңғылы"),
            ("Жерұйық саябағы", 51.1625, 71.4975, "Жеңіс даңғылы"),
            ("Жастар саябағы", 51.1865, 71.4065, "Жеңіс даңғылы"),
            ("Триатлон саябағы", 51.1095, 71.4705, "Ұлы Дала даңғылы"),
            ("Арай саябағы", 51.0805, 71.4095, "Нұра ауданы"),
        ]
        for name, lat, lng, addr in parks:
            conn.execute(ins, (name, "park", nearest_district(lat, lng), addr, "24/7", "", rating(), lat, lng, "Қалалық саябақ"))
        school_no, kg_no = 1, 1
        for d in DISTRICTS:
            jitter = lambda k: (rnd() - 0.5) * k  # noqa: E731
            conn.execute(
                ins,
                (f"{d['kk']} ауданының ХҚКО", "con", d["id"], f"{d['kk']} ауданы, ХҚКО ғимараты", "Mo-Fr 09:00-20:00; Sa 09:00-13:00", "1414", rating(), d["lat"] + jitter(0.01), d["lng"] + jitter(0.015), "Халыққа қызмет көрсету орталығы (eGov қызметтері)"),
            )
            for _ in range(4):
                conn.execute(ins, (f"№{school_no * 3 + 7} мектеп-гимназия", "school", d["id"], f"{d['kk']} ауданы", "Mo-Sa 08:00-18:00", "", rating(), d["lat"] + jitter(0.03), d["lng"] + jitter(0.045), "Жалпы білім беретін мектеп"))
                school_no += 1
            for _ in range(2):
                conn.execute(ins, (f"№{kg_no * 5 + 11} балабақша", "kindergarten", d["id"], f"{d['kk']} ауданы", "Mo-Fr 07:30-19:00", "", rating(), d["lat"] + jitter(0.03), d["lng"] + jitter(0.045), "Мектепке дейінгі ұйым"))
                kg_no += 1

    # 4) Демо-өтініштер (соңғы 12 ай)
    if not count("SELECT COUNT(*) FROM citizen_requests"):
        demo = conn.execute("SELECT id FROM sys_users WHERE email = 'demo@qala.kz'").fetchone()
        if demo:
            streets = {
                "almaty": ["Тәуелсіздік даңғылы", "Абылай хан даңғылы", "Жеңіс даңғылы", "Бауыржан Момышұлы даңғылы"],
                "baikonur": ["Сарыарқа даңғылы", "Абай даңғылы", "Бөгенбай батыр даңғылы", "Сейфуллин көшесі"],
                "yesil": ["Мәңгілік Ел даңғылы", "Қабанбай батыр даңғылы", "Тұран даңғылы", "Сығанақ көшесі"],
                "saryarka": ["Республика даңғылы", "Жеңіс даңғылы", "Ш. Құдайбердіұлы даңғылы", "Ғабиден Мұстафин көшесі"],
                "nura": ["Ұлы Дала даңғылы", "Е. Рахмадиев көшесі", "Ақмешіт көшесі", "Түркістан көшесі"],
                "sarayshyk": ["Сарайшық көшесі", "Керей-Жәнібек хандар көшесі", "Тұран даңғылы", "Сауран көшесі"],
            }
            weight = {"almaty": 1.5, "baikonur": 1.0, "yesil": 0.8, "saryarka": 1.3, "nura": 0.7, "sarayshyk": 0.6}
            cat_weights = [("road", 0.28), ("light", 0.16), ("garbage", 0.2), ("water", 0.1), ("heating", 0.12), ("transport", 0.08), ("other", 0.06)]
            texts = {
                "road": ["Жолда терең шұңқыр пайда болды", "Асфальт бұзылған, көліктер зақымдануда", "Жаяу жүргіншілер өткелінің таңбасы өшіп қалған"],
                "light": ["Аулада көше шамдары жанбайды", "Аялдама жанындағы жарық сөнген", "Саябақтағы шамдар жыпылықтайды"],
                "garbage": ["Қоқыс контейнерлері уақытында шығарылмайды", "Аулада заңсыз қоқыс үйіндісі", "Контейнер алаңы толып кетті"],
                "water": ["Подъезд жанында су құбыры ағып жатыр", "Ыстық су жоқ", "Нөсер суы ағатын құдық бітелген"],
                "heating": ["Пәтерде жылу әлсіз", "Жылу құбыры ағып жатыр", "Подъезде жылу жоқ"],
                "transport": ["Автобус кестесі сақталмайды", "Аялдамада павильон жоқ", "Бағдаршам дұрыс жұмыс істемейді"],
                "other": ["Ойын алаңы жабдығы сынған", "Ағаштар кесілмеген, сымдарға тиіп тұр", "Қаңғыбас иттер көп"],
            }

            def pick_cat() -> str:
                r = rnd()
                for c, w in cat_weights:
                    r -= w
                    if r <= 0:
                        return c
                return "other"

            now = datetime.now(timezone.utc)
            for m in range(11, -1, -1):
                for d in DISTRICTS:
                    trend = (12 - m) * 0.35 if d["id"] == "nura" else (-0.12 * (12 - m) if d["id"] == "yesil" else 0)
                    n = max(0, round(weight[d["id"]] * 3 + trend + (rnd() - 0.5) * 2))
                    for _ in range(n):
                        cat = pick_cat()
                        created = now - timedelta(days=m * 30 + rnd() * 29)
                        age = (now - created).days
                        if age > 45:
                            status = "resolved" if rnd() < 0.85 else "rejected"
                        elif age > 12:
                            status = "resolved" if rnd() < 0.55 else "in_progress"
                        else:
                            status = "review" if rnd() < 0.7 else "in_progress"
                        iso = created.strftime("%Y-%m-%d %H:%M:%S")
                        conn.execute(
                            "INSERT INTO citizen_requests (user_id, category, district, address, description, status, lat, lng, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                            (
                                demo[0], cat, d["id"],
                                f"{streets[d['id']][int(rnd() * 4)]}, {int(rnd() * 80) + 1}",
                                texts[cat][int(rnd() * len(texts[cat]))],
                                status, d["lat"] + (rnd() - 0.5) * 0.03, d["lng"] + (rnd() - 0.5) * 0.045, iso, iso,
                            ),
                        )

    # 5) Қала жаңалықтары (демо)
    if not count("SELECT COUNT(*) FROM city_news"):
        news = [
            ("Қысқы тазалау кестесі жарияланды", "Опубликован график зимней уборки", "Аудандар бойынша қар шығару түнгі уақытта жүргізіледі.", "Вывоз снега по районам будет проходить в ночное время.", "city", "-1 hours"),
            ("Жаңа автобус бағыты іске қосылды", "Запущен новый автобусный маршрут", "Сарайшық ауданы мен орталықты байланыстыратын бағыт.", "Маршрут свяжет район Сарайшык с центром города.", "transport", "-6 hours"),
            ("ХҚКО демалыс күні де жұмыс істейді", "ЦОНы работают в субботу", "Сенбі күні 09:00–13:00 аралығында қабылдау.", "Приём в субботу с 09:00 до 13:00.", "egov", "-1 days"),
            ("Аулаларды абаттандыру жоспары", "План благоустройства дворов", "Тұрғындар өтініштері негізінде жаңа аулалар таңдалды.", "Новые дворы отобраны на основе обращений жителей.", "city", "-2 days"),
            ("Аязды күндері сабақ онлайн", "В морозы занятия онлайн", "-30°C-тан төмен ауа райында бастауыш сыныптар қашықтан оқиды.", "При температуре ниже -30°C начальные классы учатся дистанционно.", "education", "-3 days"),
        ]
        for n in news:
            conn.execute(
                "INSERT INTO city_news (title_kk, title_ru, body_kk, body_ru, tag, published_at) VALUES (?, ?, ?, ?, ?, datetime('now', ?))", n
            )
    conn.commit()
    owner = conn.execute("SELECT id FROM sys_users WHERE role = 'admin' ORDER BY id LIMIT 1").fetchone()
    return int(owner[0]) if owner else 1



REQUEST_EXTRA_COLUMNS = {
    "reg_no": "TEXT",
    "kind": "TEXT NOT NULL DEFAULT 'complaint'",
    "recipient": "TEXT NOT NULL DEFAULT ''",
    "is_public": "INTEGER NOT NULL DEFAULT 1",
    "deadline": "TEXT",
    "answered_at": "TEXT",
    "rating": "INTEGER",
    "rating_comment": "TEXT NOT NULL DEFAULT ''",
    "assigned_to": "INTEGER",
    "assigned_name": "TEXT NOT NULL DEFAULT ''",
    "urgency": "TEXT NOT NULL DEFAULT 'low'",
    "photo_before": "TEXT NOT NULL DEFAULT ''",
    "photo_after": "TEXT NOT NULL DEFAULT ''",
}


EXECUTOR_EMAIL = "executor@qala.kz"
EXECUTOR_PASSWORD = "Exec2026!"
STAFF_ROLES = ("admin", "executor")


def migrate_roles(conn: sqlite3.Connection) -> None:
    """Ескі дерекқорда sys_users.role тек 'user'/'admin' болды — 'executor' рөлін қосамыз."""
    sql = conn.execute("SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'sys_users'").fetchone()
    if not sql or "'executor'" in sql[0]:
        return
    conn.commit()
    conn.execute("PRAGMA foreign_keys = OFF")
    try:
        conn.execute("BEGIN")
        conn.execute(sql[0].replace("CREATE TABLE sys_users", "CREATE TABLE sys_users__new", 1).replace("('user','admin')", "('user','admin','executor')"))
        cols = ", ".join(c["name"] for c in _table_columns(conn, "sys_users"))
        conn.execute(f"INSERT INTO sys_users__new ({cols}) SELECT {cols} FROM sys_users")
        conn.execute("DROP TABLE sys_users")
        conn.execute("ALTER TABLE sys_users__new RENAME TO sys_users")
        conn.execute("COMMIT")
    except sqlite3.Error:
        conn.execute("ROLLBACK")
        raise
    finally:
        conn.execute("PRAGMA foreign_keys = ON")


def seed_executor(conn: sqlite3.Connection) -> None:
    if conn.execute("SELECT 1 FROM sys_users WHERE email = ?", (EXECUTOR_EMAIL,)).fetchone():
        return
    conn.execute(
        "INSERT INTO sys_users (full_name, email, phone, district, password_hash, role) VALUES (?, ?, ?, ?, ?, 'executor')",
        ("Ержан Нұрланов", EXECUTOR_EMAIL, "+77030000000", "yesil", hash_password(EXECUTOR_PASSWORD)),
    )
    print(f"[QALA Жүйе] Орындаушы: {EXECUTOR_EMAIL} / {EXECUTOR_PASSWORD}")


def migrate_requests(conn: sqlite3.Connection) -> None:
    """Ескі citizen_requests кестесіне eOtinish өрістерін қосу."""
    cols = {c["name"] for c in _table_columns(conn, "citizen_requests")}
    for name, ddl in REQUEST_EXTRA_COLUMNS.items():
        if name not in cols:
            conn.execute(f"ALTER TABLE citizen_requests ADD COLUMN {name} {ddl}")
    conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_requests_regno ON citizen_requests(reg_no)")
    ev_cols = {c["name"] for c in _table_columns(conn, "request_events")}
    if "actor_name" not in ev_cols:
        conn.execute("ALTER TABLE request_events ADD COLUMN actor_name TEXT NOT NULL DEFAULT ''")


def make_reg_no(rid: int, created_at: str) -> str:
    return f"QJ-{created_at[:4]}-{rid:06d}"


def ledger_write(conn: sqlite3.Connection, actor_id: int | None, actor_name: str, action: str, target: str = "", details: str = "") -> str:
    """Өзгермейтін журналға жазу: әр жазба алдыңғы хэшпен тізбектеледі (бұрмалау мүмкін емес)."""
    prev = conn.execute("SELECT hash FROM sys_ledger ORDER BY id DESC LIMIT 1").fetchone()
    prev_hash = prev["hash"] if prev and prev["hash"] else "GENESIS"
    created_at = conn.execute("SELECT datetime('now') AS t").fetchone()["t"]
    h = qala_features.audit_hash(prev_hash, actor_id, action, target, details, created_at)
    conn.execute(
        "INSERT INTO sys_ledger (actor_id, actor_name, action, target, details, created_at, prev_hash, hash) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (actor_id, actor_name, action, target, details, created_at, prev_hash, h),
    )
    return h


def insert_request(conn: sqlite3.Connection, uid: int, o: dict[str, Any], kind: str, is_public: bool, source: str = "") -> dict[str, Any]:
    """Өтінішті тіркеу: сайт API-і мен Telegram-бот ортақ қолданады."""
    d = DISTRICT_BY_ID[o["district"]]
    # AI авто-санаттау: мәтін бойынша шұғылдықты анықтаймыз (апат/қауіп сөздері)
    urgency = qala_features.classify_appeal(f"{o.get('address','')} {o['description']}")["urgency"]
    cur = conn.execute(
        "INSERT INTO citizen_requests (user_id, category, district, address, description, lat, lng, kind, recipient, is_public, deadline, urgency) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, datetime('now', ?), ?)",
        (
            uid, o["category"], o["district"], o["address"], o["description"], o.get("lat") or d["lat"], o.get("lng") or d["lng"],
            kind, REQUEST_AGENCY[o["category"]], 1 if is_public else 0, f"+{REQUEST_DEADLINE_DAYS} days", urgency,
        ),
    )
    rid = cur.lastrowid
    row = conn.execute("SELECT created_at, deadline FROM citizen_requests WHERE id = ?", (rid,)).fetchone()
    reg_no = make_reg_no(rid, row["created_at"])
    conn.execute("UPDATE citizen_requests SET reg_no = ? WHERE id = ?", (reg_no, rid))
    via = f" ({source})" if source else ""
    conn.execute(
        "INSERT INTO request_events (request_id, status, comment, actor, actor_name) VALUES (?, 'review', ?, 'system', '')",
        (rid, f"Өтініш тіркелді және жіберілді{via}: {REQUEST_AGENCY[o['category']]}"),
    )
    ledger_write(conn, uid, "", "request.create", reg_no, f"{o['category']}/{o['district']} urgency={urgency}{via}")
    return {"id": rid, "reg_no": reg_no, "recipient": REQUEST_AGENCY[o["category"]], "deadline": row["deadline"], "urgency": urgency}


ANSWER_TEMPLATES = {
    "resolved": {
        "road": "Өтінішіңіз бойынша жол учаскесі жөнделді. Жұмыстар мердігер ұйыммен орындалды.",
        "light": "Көше жарығы қалпына келтірілді, шамдар ауыстырылды.",
        "garbage": "Аумақ тазартылды, қоқыс шығару кестесі бойынша бақылау күшейтілді.",
        "water": "Апаттық бригада ақауды жойды, сумен жабдықтау қалпына келтірілді.",
        "heating": "Жылу желісі тексерілді, жылу беру қалыпқа келтірілді.",
        "transport": "Тасымалдаушыға ескерту жасалды, кесте сақталуы бақылауға алынды.",
        "other": "Өтінішіңіз бойынша қажетті шаралар қабылданды.",
    },
    "rejected": "Өтініш қаралды. Мәселе аталған мекеменің құзыретіне жатпайды, түсіндірме берілді.",
    "in_progress": "Өтініш жауапты орындаушыға жіберілді, жұмыс жоспарға енгізілді.",
}


def backfill_requests(conn: sqlite3.Connection) -> None:
    """Өрістері бос өтініштерге тіркеу нөмірін, мекемені, мерзімді және оқиғалар тарихын толтыру."""
    rows = conn.execute("SELECT * FROM citizen_requests WHERE reg_no IS NULL OR deadline IS NULL").fetchall()
    for r in rows:
        created = r["created_at"]
        conn.execute(
            "UPDATE citizen_requests SET reg_no = COALESCE(reg_no, ?), recipient = CASE WHEN recipient = '' THEN ? ELSE recipient END, deadline = COALESCE(deadline, datetime(?, ?)) WHERE id = ?",
            (make_reg_no(r["id"], created), REQUEST_AGENCY.get(r["category"], REQUEST_AGENCY["other"]), created, f"+{REQUEST_DEADLINE_DAYS} days", r["id"]),
        )
        has_events = conn.execute("SELECT 1 FROM request_events WHERE request_id = ?", (r["id"],)).fetchone()
        if has_events:
            continue
        ev = "INSERT INTO request_events (request_id, status, comment, actor, created_at) VALUES (?, ?, ?, ?, ?)"
        conn.execute(ev, (r["id"], "review", "Өтініш тіркелді және жауапты мекемеге жіберілді", "system", created))
        status = r["status"]
        if status in ("in_progress", "resolved", "rejected"):
            conn.execute(ev, (r["id"], "in_progress", ANSWER_TEMPLATES["in_progress"], "executor", created))
        if status in ("resolved", "rejected"):
            answer = r["admin_comment"] or (ANSWER_TEMPLATES["resolved"].get(r["category"], ANSWER_TEMPLATES["resolved"]["other"]) if status == "resolved" else ANSWER_TEMPLATES["rejected"])
            conn.execute(ev, (r["id"], status, answer, "executor", r["updated_at"]))
            conn.execute(
                "UPDATE citizen_requests SET admin_comment = ?, answered_at = COALESCE(answered_at, updated_at) WHERE id = ?",
                (answer, r["id"]),
            )


# Тестілік өтініштер: Астананың нақты нүктелері, әр түрлі мәртебе мен түр
TEST_APPEALS = [
    # (kind, category, district, address, lat, lng, description, status, days_ago, answer, rating)
    ("complaint", "road", "yesil", "пр. Мангилик Ел, 55 (у ТРЦ Хан Шатыр)", 51.1325, 71.4036, "На пешеходном переходе у Хан Шатыра провал асфальта глубиной около 15 см. Машины резко тормозят, пешеходы обходят по проезжей части.", "in_progress", 3, "", None),
    ("complaint", "light", "almaty", "ул. Жубанова, 23, двор", 51.1478, 71.4952, "Во дворе дома уже две недели не горят три фонаря. Вечером совершенно темно, дети возвращаются из школы в темноте.", "review", 1, "", None),
    ("complaint", "garbage", "saryarka", "ул. Сейфуллина, 31", 51.1859, 71.4097, "Контейнерная площадка переполнена, мусор не вывозили с понедельника. Вокруг разносит пакеты, появились бродячие собаки.", "resolved", 20, "Мусор вывезен 14 числа. Подрядчику ТОО «Clean City» выписан штраф, график вывоза изменён на ежедневный.", 5),
    ("statement", "water", "baikonur", "пр. Абая, 49", 51.1694, 71.4335, "Из люка у подъезда №2 течёт вода, образовалась наледь на тротуаре. Прошу устранить утечку.", "resolved", 35, "Аварийная бригада заменила участок трубы. Наледь обработана противогололёдным материалом.", 4),
    ("complaint", "heating", "nura", "ул. Ахмета Байтурсынова, 9", 51.0905, 71.4183, "В квартире температура 16 градусов, батареи еле тёплые. Соседи по стояку жалуются на то же самое.", "in_progress", 6, "", None),
    ("proposal", "transport", "nura", "остановка «EXPO» на пр. Кабанбай батыра", 51.0893, 71.4157, "Предлагаю установить на остановке «EXPO» закрытый тёплый павильон и электронное табло: зимой люди ждут автобус по 15–20 минут на ветру.", "review", 2, "", None),
    ("proposal", "other", "yesil", "Центральный парк, у главного входа", 51.1527, 71.4167, "Предлагаю установить в парке велопарковку и пункт проката самокатов у главного входа.", "resolved", 50, "Предложение принято. Велопарковка на 20 мест установлена, точка проката включена в план на весну.", 5),
    ("complaint", "road", "sarayshyk", "ул. Сарайшык, 34", 51.1153, 71.4511, "На перекрёстке стерлась разметка пешеходного перехода, водители не видят переход и не пропускают пешеходов.", "rejected", 28, "Разметка будет нанесена в весенний период: нанесение краски при отрицательной температуре невозможно по технологии. Обращение включено в план работ на апрель.", 2),
    ("inquiry", "other", "almaty", "пр. Тауелсиздик, 34", 51.1506, 71.4706, "Прошу сообщить, когда во дворе дома будет установлена новая детская площадка, обещанная по программе благоустройства.", "resolved", 15, "Установка площадки запланирована на июнь текущего года. Подрядчик определён по итогам конкурса.", 4),
    ("complaint", "transport", "saryarka", "ул. Богенбай батыра, 52, остановка", 51.1751, 71.4062, "Автобус №21 по утрам приходит с интервалом 40 минут вместо заявленных 12. Опаздываем на работу.", "in_progress", 9, "", None),
    ("complaint", "light", "nura", "ул. Е. Рахмадиева, 12", 51.0812, 71.4024, "Фонари вдоль пешеходной дорожки мигают и гаснут. Участок длиной около 200 метров.", "review", 0, "", None),
    ("complaint", "garbage", "baikonur", "ул. Ж. Омарова, 6", 51.1665, 71.4558, "Рядом с домом организована незаконная свалка строительного мусора.", "review", 18, "", None),
]


# Тестілік тұрғындар: картадағы өтініштер әр түрлі адамдардан болуы үшін
TEST_RESIDENTS = [
    ("Айгерім Сәрсенова", "aigerim.test@qala.kz", "almaty"),
    ("Нұрлан Жақыпов", "nurlan.test@qala.kz", "yesil"),
    ("Мадина Ахметова", "madina.test@qala.kz", "saryarka"),
    ("Ерлан Төлеуов", "erlan.test@qala.kz", "nura"),
    ("Дана Қасымова", "dana.test@qala.kz", "baikonur"),
    ("Тимур Оспанов", "timur.test@qala.kz", "sarayshyk"),
]


def seed_test_residents(conn: sqlite3.Connection) -> None:
    """Демо-өтініштерді тестілік тұрғындарға таратады (демо-тұрғында тек өз өтініштері қалады)."""
    if conn.execute("SELECT 1 FROM sys_users WHERE email = ?", (TEST_RESIDENTS[0][1],)).fetchone():
        return
    demo = conn.execute("SELECT id FROM sys_users WHERE email = 'demo@qala.kz'").fetchone()
    if not demo:
        return
    pw = hash_password(secrets.token_urlsafe(16))  # тестілік аккаунттарға кіру мүмкін емес
    ids = []
    for name, mail, dist in TEST_RESIDENTS:
        cur = conn.execute(
            "INSERT INTO sys_users (full_name, email, phone, district, password_hash, role) VALUES (?, ?, ?, ?, ?, 'user')",
            (name, mail, "+77000000000", dist, pw),
        )
        ids.append(cur.lastrowid)
    curated = [a[6] for a in TEST_APPEALS]
    rows = conn.execute(
        f"SELECT id FROM citizen_requests WHERE user_id = ? AND description NOT IN ({','.join('?' * len(curated))}) "
        "AND id NOT IN (SELECT request_id FROM request_events WHERE actor = 'author') ORDER BY id",
        (demo[0], *curated),
    ).fetchall()
    # әр 8-ші демо-өтініш демо-тұрғында қалады
    for i, r in enumerate(rows):
        if i % 8 == 0:
            continue
        conn.execute("UPDATE citizen_requests SET user_id = ? WHERE id = ?", (ids[i % len(ids)], r["id"]))


def seed_test_appeals(conn: sqlite3.Connection) -> None:
    seed_test_residents(conn)
    if conn.execute("SELECT 1 FROM citizen_requests WHERE description = ?", (TEST_APPEALS[0][6],)).fetchone():
        return
    demo = conn.execute("SELECT id FROM sys_users WHERE email = 'demo@qala.kz'").fetchone()
    if not demo:
        return
    now = datetime.now(timezone.utc)
    for kind, cat, dist, addr, lat, lng, desc, status, days, answer, rating in TEST_APPEALS:
        created = (now - timedelta(days=days, hours=3)).strftime("%Y-%m-%d %H:%M:%S")
        updated = (now - timedelta(days=max(0, days - 6))).strftime("%Y-%m-%d %H:%M:%S") if status in ("resolved", "rejected") else created
        cur = conn.execute(
            "INSERT INTO citizen_requests (user_id, category, district, address, description, status, admin_comment, lat, lng, kind, recipient, created_at, updated_at, rating) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (demo[0], cat, dist, addr, desc, status, answer, lat, lng, kind, REQUEST_AGENCY[cat], created, updated, rating),
        )
        if status in ("in_progress",):
            conn.execute(
                "INSERT INTO request_events (request_id, status, comment, actor, created_at) VALUES (?, 'review', 'Өтініш тіркелді және жауапты мекемеге жіберілді', 'system', ?)",
                (cur.lastrowid, created),
            )
            conn.execute(
                "INSERT INTO request_events (request_id, status, comment, actor, created_at) VALUES (?, 'in_progress', ?, 'executor', datetime(?, '+1 days'))",
                (cur.lastrowid, ANSWER_TEMPLATES["in_progress"], created),
            )


def request_row(r: sqlite3.Row | dict) -> dict:
    d = dict(r)
    d["overdue"] = bool(d.get("overdue"))
    d["is_public"] = bool(d.get("is_public", 1))
    return d


def init_system(db: SystemDB, root_dir: Path) -> None:
    with db.lock:
        conn = db.connect()
        try:
            conn.executescript(SCHEMA)
            qala_pay.init_pay(conn)
            qala_telegram.init_tg(conn)
            cols = [c["name"] for c in _table_columns(conn, "sys_users")]
            if "must_change_password" not in cols:
                conn.execute("ALTER TABLE sys_users ADD COLUMN must_change_password INTEGER NOT NULL DEFAULT 0")
            if "password_set" not in cols:  # Telegram арқылы ашылған аккаунтта құпиясөз әлі қойылмаған
                conn.execute("ALTER TABLE sys_users ADD COLUMN password_set INTEGER NOT NULL DEFAULT 1")
            migrate_roles(conn)
            migrate_requests(conn)
            owner_id = seed(conn, root_dir)
            seed_executor(conn)
            seed_test_appeals(conn)
            backfill_requests(conn)
            conn.commit()
            migrate_personal_tables(conn, owner_id)
        finally:
            conn.close()


# --------------------------------------------------------------------------- #
# SMTP
# --------------------------------------------------------------------------- #
_GMAIL_DOMAINS = ("gmail.com", "googlemail.com")


def _smtp_settings() -> dict:
    """SMTP параметрлерін шешеді. Gmail үшін: SMTP_USER@gmail.com берілсе,
    SMTP_HOST/SMTP_PORT автоматты түрде smtp.gmail.com:465 (SSL) болады —
    пайдаланушыға тек SMTP_USER + SMTP_PASS (қолданба құпиясөзі) жеткілікті."""
    user = (os.environ.get("SMTP_USER") or "").strip()
    password = os.environ.get("SMTP_PASS") or ""
    host = (os.environ.get("SMTP_HOST") or "").strip()
    domain = user.rpartition("@")[2].lower()
    is_gmail = domain in _GMAIL_DOMAINS
    if not host and is_gmail:
        host = "smtp.gmail.com"
    port_env = os.environ.get("SMTP_PORT")
    port = int(port_env) if port_env else 465
    secure = (os.environ.get("SMTP_SECURE") or ("true" if port == 465 else "false")).lower() == "true"
    return {"host": host, "port": port, "secure": secure, "user": user, "password": password}


def smtp_configured() -> bool:
    s = _smtp_settings()
    return bool(s["host"] and s["user"] and s["password"])


class SmtpError(Exception):
    pass


def reset_email_html(name: str, code: str) -> str:
    """Құпиясөзді қалпына келтіру хаты (HTML, пошта клиенттері үшін кестелі қарапайым белгілеу)."""
    import html as _h  # noqa: PLC0415

    n = _h.escape(name or "")
    return f"""<!doctype html><html><body style="margin:0;background:#f1f5f4;font-family:Arial,Helvetica,sans-serif;color:#0f172a">
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="padding:24px 12px"><tr><td align="center">
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="max-width:480px;background:#ffffff;border-radius:16px;overflow:hidden">
<tr><td style="background:#0f766e;padding:18px 24px;color:#ffffff;font-size:20px;font-weight:bold">QALA Жүйе</td></tr>
<tr><td style="padding:24px">
<p style="margin:0 0 12px;font-size:16px">Сәлеметсіз бе, <b>{n}</b>!</p>
<p style="margin:0 0 16px;font-size:14px;color:#334155">Құпиясөзді қалпына келтіру коды:<br><span style="color:#64748b">Код для восстановления пароля:</span></p>
<p style="margin:0 0 16px;text-align:center"><span style="display:inline-block;background:#ecfeff;border:1px solid #99f6e4;border-radius:12px;padding:12px 20px;font-size:32px;letter-spacing:8px;font-weight:bold;font-family:Consolas,monospace;color:#0f766e">{code}</span></p>
<p style="margin:0 0 8px;font-size:13px;color:#475569">Код 15 минут жарамды · Код действует 15 минут.</p>
<p style="margin:0;font-size:12px;color:#94a3b8">Егер сіз сұрамасаңыз — хатты елемеңіз, құпиясөзіңіз өзгермейді.<br>Если вы не запрашивали код — проигнорируйте письмо, пароль не изменится.</p>
</td></tr>
<tr><td style="padding:12px 24px;background:#f8fafc;font-size:11px;color:#94a3b8">QALA Жүйе · Астана</td></tr>
</table></td></tr></table></body></html>"""


def send_mail(to: str, subject: str, text: str, attachment: tuple[str, bytes, str] | None = None, html_body: str | None = None) -> None:
    cfg = _smtp_settings()
    host, port, secure = cfg["host"], cfg["port"], cfg["secure"]
    user, password = cfg["user"], cfg["password"]
    msg = EmailMessage()
    sender = (os.environ.get("SMTP_FROM") or "").strip()
    if not sender or "you@gmail.com" in sender:  # .env.example үлгісі қалып қойса
        sender = f"QALA Жүйе <{user}>"
    msg["From"] = sender
    msg["To"] = to
    msg["Subject"] = subject
    msg.set_content(text)
    if html_body:
        msg.add_alternative(html_body, subtype="html")
    if attachment:
        filename, data, mime = attachment
        maintype, _, subtype = (mime or "application/octet-stream").partition("/")
        msg.add_attachment(data, maintype=maintype, subtype=subtype or "octet-stream", filename=filename)
    try:
        if secure:
            with smtplib.SMTP_SSL(host, port, timeout=15, context=ssl.create_default_context()) as s:
                s.login(user, password)
                s.send_message(msg)
        else:
            with smtplib.SMTP(host, port, timeout=15) as s:
                s.ehlo()
                if s.has_extn("starttls"):
                    s.starttls(context=ssl.create_default_context())
                    s.ehlo()
                if s.has_extn("auth"):
                    s.login(user, password)
                s.send_message(msg)
    except smtplib.SMTPAuthenticationError as e:
        raise SmtpError("SMTP: логин немесе құпиясөз қате (EAUTH)") from e
    except smtplib.SMTPRecipientsRefused as e:
        raise SmtpError("Алушының поштасы қабылданбады") from e
    except (OSError, smtplib.SMTPConnectError, smtplib.SMTPServerDisconnected) as e:
        raise SmtpError("SMTP серверіне қосылу мүмкін болмады") from e
    except smtplib.SMTPException as e:
        raise SmtpError(f"SMTP қатесі: {e}") from e


# --------------------------------------------------------------------------- #
# Audit log (кім нені өзгертті)
# --------------------------------------------------------------------------- #
def write_audit(conn: sqlite3.Connection, actor_id: int | None, actor_name: str, action: str, target: str = "", details: str = "") -> None:
    """Әкімшілік әрекеттерді тіркейді (рөл беру, мәртебе өзгерту, тағайындау)."""
    try:
        conn.execute(
            "INSERT INTO sys_audit (actor_id, actor_name, action, target, details) VALUES (?, ?, ?, ?, ?)",
            (actor_id, (actor_name or "")[:120], action[:60], str(target)[:120], str(details)[:400]),
        )
    except sqlite3.Error:
        pass


_STATUS_LABEL = {
    "review": {"kk": "Қаралуда", "ru": "На рассмотрении"},
    "in_progress": {"kk": "Орындалуда", "ru": "В работе"},
    "resolved": {"kk": "Шешілді", "ru": "Решено"},
    "rejected": {"kk": "Қабылданбады", "ru": "Отклонено"},
}


def notify_status_email(conn: sqlite3.Connection, request_id: int, status: str, comment: str) -> bool:
    """Мәртебе өзгергенде өтініш авторына email жібереді (SMTP бапталса ғана)."""
    if not smtp_configured():
        return False
    row = conn.execute(
        "SELECT r.reg_no, r.id, r.address, u.email, u.full_name FROM citizen_requests r "
        "JOIN sys_users u ON u.id = r.user_id WHERE r.id = ?",
        (request_id,),
    ).fetchone()
    if not row or not (row["email"] or "").strip():
        return False
    reg = row["reg_no"] or str(row["id"])
    st = _STATUS_LABEL.get(status, {"kk": status, "ru": status})
    subject = f"QALA — өтініш {reg}: {st['kk']} / {st['ru']}"
    text = (
        f"Сәлеметсіз бе, {row['full_name']}!\n\n"
        f"Өтінішіңіздің ({reg}, {row['address']}) мәртебесі өзгерді: {st['kk']}.\n"
        + (f"\nЖауап: {comment}\n" if comment else "")
        + f"\n— — —\nЗдравствуйте, {row['full_name']}!\n\n"
        f"Статус вашего обращения ({reg}, {row['address']}) изменён: {st['ru']}.\n"
        + (f"\nОтвет: {comment}\n" if comment else "")
        + "\nQALA Жүйе · Астана"
    )
    try:
        send_mail(row["email"].strip(), subject, text)
        return True
    except SmtpError:
        return False


# --------------------------------------------------------------------------- #
# AHP және салмақталған қосынды
# --------------------------------------------------------------------------- #
CRITERIA = ["infrastructure", "transport", "ecology", "price"]
RANDOM_INDEX = {1: 0, 2: 0, 3: 0.58, 4: 0.9, 5: 1.12, 6: 1.24, 7: 1.32}


def ahp_weights(matrix: list[list[float]]) -> dict[str, Any]:
    n = len(matrix)
    geo = [math.prod(row) ** (1 / n) for row in matrix]
    total = sum(geo)
    w = [g / total for g in geo]
    aw = [sum(v * w[j] for j, v in enumerate(row)) for row in matrix]
    lambda_max = sum(aw[i] / w[i] for i in range(n)) / n
    ci = (lambda_max - n) / (n - 1) if n > 1 else 0.0
    cr = ci / RANDOM_INDEX[n] if RANDOM_INDEX.get(n) else 0.0
    return {"weights": w, "lambdaMax": lambda_max, "ci": ci, "cr": cr}


def score_alternatives(rows: list[dict[str, Any]], weights: dict[str, float]) -> list[dict[str, Any]]:
    mx = {c: max(r[c] for r in rows) for c in CRITERIA}
    mn = {c: min(r[c] for r in rows) for c in CRITERIA}

    def norm(r: dict, c: str) -> float:
        return mn[c] / r[c] if c == "price" else r[c] / mx[c]  # баға — шығын критерийі

    out = []
    for r in rows:
        parts = {c: round(norm(r, c) * weights[c], 3) for c in CRITERIA}
        score = sum(norm(r, c) * weights[c] for c in CRITERIA)
        out.append({**r, "parts": parts, "score": round(score, 3)})
    return sorted(out, key=lambda x: -x["score"])


# --------------------------------------------------------------------------- #
# ЖИ: мәселелі аудандарды болжау
# --------------------------------------------------------------------------- #
def linreg(ys: list[float]) -> tuple[float, float, float]:
    n = len(ys)
    mx = (n - 1) / 2
    my = sum(ys) / n if n else 0.0
    num = sum((i - mx) * (y - my) for i, y in enumerate(ys))
    den = sum((i - mx) ** 2 for i in range(n)) or 1.0
    slope = num / den
    return slope, my - slope * mx, my


def forecast_districts(series: dict[str, list[float]], unresolved: dict[str, float] | None = None) -> list[dict[str, Any]]:
    unresolved = unresolved or {}
    raw = []
    for district, ys in series.items():
        slope, intercept, mean = linreg(ys)
        fc = max(0.0, intercept + slope * len(ys))
        growth = slope / mean if mean > 0 else 0.0
        raw.append({
            "district": district, "history": ys, "slope": round(slope, 2), "forecast": round(fc, 1),
            "growth": growth, "unresolvedShare": unresolved.get(district, 0.0),
        })
    max_f = max([1.0] + [r["forecast"] for r in raw])
    for r in raw:
        risk = 0.55 * (r["forecast"] / max_f) + 0.25 * max(0.0, min(1.0, r["growth"] * 5)) + 0.2 * r["unresolvedShare"]
        r["risk"] = round(risk, 2)
        r["level"] = "high" if risk >= 0.6 else "medium" if risk >= 0.35 else "low"
    return sorted(raw, key=lambda r: -r["risk"])


AI_TEST_DATASETS = [
    {
        "id": "stable", "expectTop": "almaty",
        "kk": "1-жиын: тұрақты деңгей, Алматы ауданында өтініш көп",
        "ru": "Набор 1: стабильный уровень, в Алматинском больше обращений",
        "series": {"almaty": [12, 11, 13, 12, 12, 13], "baikonur": [6, 7, 6, 6, 7, 6], "yesil": [5, 5, 6, 5, 5, 5], "saryarka": [8, 8, 7, 8, 8, 8], "nura": [4, 4, 4, 5, 4, 4], "sarayshyk": [3, 3, 3, 3, 3, 3]},
    },
    {
        "id": "trend", "expectTop": "nura",
        "kk": "2-жиын: Нұрада өсу трендi (аз, бірақ тез өседі)",
        "ru": "Набор 2: в Нуре растущий тренд (мало, но быстро растёт)",
        "series": {"almaty": [9, 9, 8, 9, 8, 9], "baikonur": [7, 6, 7, 6, 7, 6], "yesil": [8, 7, 7, 6, 6, 5], "saryarka": [8, 8, 8, 8, 8, 8], "nura": [2, 4, 6, 8, 11, 14], "sarayshyk": [3, 3, 4, 3, 3, 4]},
    },
    {
        "id": "spike", "expectTop": "saryarka",
        "kk": "3-жиын: Сарыарқада соңғы айда кенет секіріс",
        "ru": "Набор 3: резкий всплеск в Сарыарке в последний месяц",
        "series": {"almaty": [7] * 6, "baikonur": [6] * 6, "yesil": [6] * 6, "saryarka": [5, 5, 6, 6, 9, 20], "nura": [4] * 6, "sarayshyk": [3] * 6},
    },
]

CATEGORY_KEYWORDS = [
    ("clinic", re.compile(r"емхана|аурухана|дәрігер|поликлиник|больниц|клиник|врач|clinic|hospital", re.I)),
    ("pharmacy", re.compile(r"дәріхана|аптек|дәрі|pharm", re.I)),
    ("school", re.compile(r"мектеп|школ|гимназ|лицей|school", re.I)),
    ("kindergarten", re.compile(r"балабақша|бала бақша|детск|садик|детсад|kindergarten", re.I)),
    ("park", re.compile(r"саябақ|парк|серуен|прогул|park", re.I)),
    ("con", re.compile(r"хқко|цон|egov|құжат|документ|анықтама|справк|прописк", re.I)),
]
CATEGORY_NAMES = {
    "clinic": ("емхана", "поликлиника"), "pharmacy": ("дәріхана", "аптека"), "school": ("мектеп", "школа"),
    "kindergarten": ("балабақша", "детский сад"), "park": ("саябақ", "парк"), "con": ("ХҚКО", "ЦОН"),
}


def gemini_configured() -> bool:
    key = os.environ.get("GEMINI_API_KEY", "").strip()
    return bool(key) and key != "MY_GEMINI_API_KEY"


def ask_gemini(prompt: str, system: str) -> str | None:
    if not gemini_configured():
        return None
    key = os.environ["GEMINI_API_KEY"].strip()
    model = os.environ.get("GEMINI_MODEL") or "gemini-4-hydrogen"
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{urllib.parse.quote(model)}:generateContent"
    payload = {"systemInstruction": {"parts": [{"text": system}]}, "contents": [{"role": "user", "parts": [{"text": prompt}]}]}
    req = urllib.request.Request(url, data=json.dumps(payload).encode("utf-8"), headers={"Content-Type": "application/json", "x-goog-api-key": key}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=25) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        parts = (data.get("candidates") or [{}])[0].get("content", {}).get("parts", [])
        return "".join(p.get("text", "") for p in parts).strip() or None
    except Exception:  # noqa: BLE001
        return None


# --------------------------------------------------------------------------- #
# ТЕСТ: «Қай аудан саған лайық?»
# --------------------------------------------------------------------------- #
# Әр жауап критерий салмақтарына (infrastructure, transport, ecology, price) және
# қосымша факторларға (балалар, жағалау, орталық, жаңа үйлер) әсер етеді.
LEFT_BANK = {"yesil", "nura", "sarayshyk"}
RIGHT_BANK = {"saryarka", "baikonur", "almaty"}
CENTRAL = {"yesil", "baikonur", "saryarka"}
NEW_BUILD = {"yesil", "nura", "sarayshyk"}

QUIZ_EFFECTS: dict[str, dict[str, dict[str, float]]] = {
    "household": {
        "single": {"transport": 2, "price": 2},
        "couple": {"infrastructure": 1, "transport": 1, "price": 1},
        "kids": {"infrastructure": 2, "ecology": 2, "kids": 3},
    },
    "budget": {
        "low": {"price": 4},
        "mid": {"price": 2},
        "high": {"infrastructure": 1, "ecology": 1},
    },
    "work": {
        "left": {"left": 3},
        "right": {"right": 3},
        "remote": {"ecology": 1, "price": 1},
    },
    "commute": {
        "bus": {"transport": 3},
        "car": {"ecology": 1, "newbuild": 1},
        "walk": {"infrastructure": 2, "central": 1},
    },
    "leisure": {
        "nature": {"ecology": 3},
        "city": {"infrastructure": 2, "central": 2},
        "home": {"price": 1, "ecology": 1},
    },
    "priority": {
        "quiet": {"ecology": 2},
        "modern": {"newbuild": 3},
        "center": {"central": 3},
        "cheap": {"price": 3},
    },
}
QUIZ_REASONS = {
    "infrastructure": ("Инфрақұрылымы дамыған", "Развитая инфраструктура"),
    "transport": ("Қоғамдық көлік ыңғайлы", "Удобный общественный транспорт"),
    "ecology": ("Саябақтар мен таза ауа", "Парки и чистый воздух"),
    "price": ("Баспана бағасы қолжетімді", "Доступные цены на жильё"),
    "kids": ("Мектептер мен балабақшалар көп", "Много школ и детских садов"),
    "left": ("Жұмысыңызға жақын — сол жағалау", "Близко к работе — левый берег"),
    "right": ("Жұмысыңызға жақын — оң жағалау", "Близко к работе — правый берег"),
    "central": ("Қала орталығына жақын", "Близко к центру города"),
    "newbuild": ("Жаңа тұрғын үй кешендері", "Новые жилые комплексы"),
}


def quiz_score(answers: dict[str, str], districts: list[dict[str, Any]], kids_counts: dict[str, int]) -> list[dict[str, Any]]:
    weights: dict[str, float] = {c: 1.0 for c in CRITERIA}
    extras = {"kids": 0.0, "left": 0.0, "right": 0.0, "central": 0.0, "newbuild": 0.0}
    for q, effects in QUIZ_EFFECTS.items():
        for k, v in effects.get(str(answers.get(q, "")), {}).items():
            if k in weights:
                weights[k] += v
            else:
                extras[k] += v
    mx = {c: max(d[c] for d in districts) for c in CRITERIA}
    mn = {c: min(d[c] for d in districts) for c in CRITERIA}
    max_kids = max([1] + list(kids_counts.values()))
    total_w = sum(weights.values()) + sum(extras.values())
    out = []
    for d in districts:
        parts = {c: weights[c] * (mn[c] / d[c] if c == "price" else d[c] / mx[c]) for c in CRITERIA}
        parts["kids"] = extras["kids"] * kids_counts.get(d["id"], 0) / max_kids
        parts["left"] = extras["left"] * (1 if d["id"] in LEFT_BANK else 0)
        parts["right"] = extras["right"] * (1 if d["id"] in RIGHT_BANK else 0)
        parts["central"] = extras["central"] * (1 if d["id"] in CENTRAL else 0)
        parts["newbuild"] = extras["newbuild"] * (1 if d["id"] in NEW_BUILD else 0)
        score = sum(parts.values()) / total_w
        # ең үлкен үлес қосқан екі фактор — түсіндірме
        top = [k for k, v in sorted(parts.items(), key=lambda kv: -kv[1]) if v > 0][:3]
        out.append({
            "id": d["id"], "kk": d["name_kk"], "ru": d["name_ru"],
            "match": round(55 + 44 * score),  # 55–99% шкаласы — оқуға түсінікті
            "score": round(score, 4),
            "reasons": [{"kk": QUIZ_REASONS[k][0], "ru": QUIZ_REASONS[k][1]} for k in top],
        })
    return sorted(out, key=lambda r: -r["score"])


# --------------------------------------------------------------------------- #
# НАҚТЫ ДЕРЕКТЕР: OpenStreetMap (Overpass API) импорты
# --------------------------------------------------------------------------- #
ASTANA_BBOX = (50.98, 71.20, 51.30, 71.65)  # оңтүстік, батыс, солтүстік, шығыс
OSM_QUERY = """
[out:json][timeout:90];
(
  nwr["amenity"="school"]({s},{w},{n},{e});
  nwr["amenity"="kindergarten"]({s},{w},{n},{e});
  nwr["amenity"~"^(clinic|hospital|doctors)$"]({s},{w},{n},{e});
  nwr["amenity"="pharmacy"]({s},{w},{n},{e});
  nwr["leisure"="park"]["name"]({s},{w},{n},{e});
  nwr["office"="government"]["name"~"ЦОН|ХҚКО|Халыққа қызмет|центр обслуживания населения",i]({s},{w},{n},{e});
);
out center tags;
"""
OVERPASS_URLS = ["https://overpass-api.de/api/interpreter", "https://overpass.kumi.systems/api/interpreter"]


def osm_category(tags: dict[str, str]) -> str | None:
    amenity, leisure = tags.get("amenity", ""), tags.get("leisure", "")
    if amenity == "school":
        return "school"
    if amenity == "kindergarten":
        return "kindergarten"
    if amenity in ("clinic", "hospital", "doctors"):
        return "clinic"
    if amenity == "pharmacy":
        return "pharmacy"
    if leisure == "park":
        return "park"
    if tags.get("office") == "government":
        return "con"
    return None


def parse_overpass(data: dict[str, Any]) -> list[dict[str, Any]]:
    """Overpass JSON → city_objects жолдары. Атауы жоқ және Астана шегінен тыс нысандар өткізіледі."""
    out, seen = [], set()
    s, w, n, e = ASTANA_BBOX
    for el in data.get("elements", []):
        tags = el.get("tags") or {}
        cat = osm_category(tags)
        lat = el.get("lat", (el.get("center") or {}).get("lat"))
        lng = el.get("lon", (el.get("center") or {}).get("lon"))
        name = (tags.get("name:kk") or tags.get("name") or tags.get("name:ru") or "").strip()
        if not cat or lat is None or lng is None or not name or not (s <= lat <= n and w <= lng <= e):
            continue
        key = (cat, name.lower(), round(lat, 3), round(lng, 3))
        if key in seen:
            continue
        seen.add(key)
        addr = ", ".join(x for x in (tags.get("addr:street", ""), tags.get("addr:housenumber", "")) if x)
        out.append({
            "name": name[:160], "category": cat, "district": nearest_district(lat, lng), "address": addr,
            "hours": tags.get("opening_hours", "")[:120], "phone": (tags.get("phone") or tags.get("contact:phone") or "")[:60],
            "rating": 0.0, "lat": float(lat), "lng": float(lng),
            "description": f"OpenStreetMap · {el.get('type', 'node')}/{el.get('id')}",
        })
    return out


def fetch_overpass(timeout: int = 120) -> dict[str, Any]:
    s, w, n, e = ASTANA_BBOX
    body = urllib.parse.urlencode({"data": OSM_QUERY.format(s=s, w=w, n=n, e=e)}).encode()
    last: Exception | None = None
    for url in OVERPASS_URLS:
        try:
            req = urllib.request.Request(url, data=body, headers={"User-Agent": "QALA/1.0 (Astana city app)"})
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except Exception as ex:  # noqa: BLE001
            last = ex
    raise RuntimeError(f"Overpass API қолжетімсіз: {last}")


def import_osm_objects(conn: sqlite3.Connection, objects: list[dict[str, Any]]) -> dict[str, int]:
    """Демо-нысандарды OSM деректерімен ауыстырады. Әкімші қолмен қосқан нысандар сақталады."""
    if not objects:
        raise ValueError("OSM деректерінде нысан табылмады")
    conn.execute("DELETE FROM city_objects WHERE description LIKE 'OpenStreetMap%' OR description IN ('Қалалық саябақ', 'Жалпы білім беретін мектеп', 'Мектепке дейінгі ұйым', 'Халыққа қызмет көрсету орталығы (eGov қызметтері)')")
    for o in objects:
        conn.execute(
            "INSERT INTO city_objects (name, category, district, address, hours, phone, rating, lat, lng, description) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (o["name"], o["category"], o["district"], o["address"], o["hours"], o["phone"], o["rating"], o["lat"], o["lng"], o["description"]),
        )
    conn.commit()
    counts: dict[str, int] = {}
    for o in objects:
        counts[o["category"]] = counts.get(o["category"], 0) + 1
    return counts


# --------------------------------------------------------------------------- #
# HTTP: көмекші
# --------------------------------------------------------------------------- #
class HttpError(Exception):
    def __init__(self, status: int, error: str, message: str, field: str | None = None):
        super().__init__(message)
        self.status, self.error, self.message, self.field = status, error, message, field


def bad(field: str, message: str, status: int = 400) -> HttpError:
    return HttpError(status, "validation", message, field)


def public_user(u: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": u["id"], "fullName": u["full_name"], "email": u["email"], "phone": u["phone"], "district": u["district"],
        "role": u["role"], "createdAt": u["created_at"], "mustChangePassword": bool(u["must_change_password"]),
        "passwordSet": bool(u["password_set"]) if "password_set" in u.keys() else True,
    }


def month_keys(n: int) -> list[str]:
    today = date.today().replace(day=1)
    keys = []
    for i in range(n - 1, -1, -1):
        y, m = today.year, today.month - i
        while m <= 0:
            m += 12
            y -= 1
        keys.append(f"{y}-{m:02d}")
    return keys


# Тіркелусіз қолжетімді API
PUBLIC_API = {
    "/api/health",
    "/api/sys/meta",
    "/api/sys/news",
    "/api/sys/auth/login",
    "/api/sys/auth/register",
    "/api/sys/auth/guest",
    "/api/sys/auth/forgot",
    "/api/sys/auth/reset",
    "/api/sys/auth/email-code",
    "/api/sys/auth/email-code/verify",
    "/api/sys/auth/telegram/start",
    "/api/sys/auth/telegram/poll",
    "/api/sys/quiz",
    "/api/sys/quiz/stats",
    "/api/pay/webhook",
    # Көпшілік қалалық мазмұн (тек оқу) — кіру қажет емес
    "/api/weather",
    "/api/weather/weekly",
    "/api/air-quality",
    "/api/rates",
    "/api/traffic",
    "/api/prayer-times",
    "/api/news",
    "/api/events/astana",
    "/api/radio/kz",
    "/api/radio/proxy",
    "/api/tv/channels",
    "/api/tv/m3u",
    "/api/tv/export.m3u",
    "/api/tv/proxy",
    "/api/cinema/afisha",
    "/api/wily/catalog",
    "/api/wily/search",
    "/api/wily/status",
    "/api/map/layers",
    "/api/map/tomtom/incidents",
    "/api/qalakarta/stats",
    "/api/qalakarta/viewport",
    # «Вау» функциялар — ашық (тек оқу/есептеу)
    "/api/sys/classify",
    "/api/sys/chat",
    "/api/sys/qr",
}

# Динамикалық (префикс) көпшілік жолдар — тек оқу
PUBLIC_API_PREFIXES = (
    "/api/wily/title/",
)


def is_public(path: str) -> bool:
    """Авторизациясыз қолжетімді көпшілік API (тек оқу мазмұны)."""
    return path in PUBLIC_API or path.startswith(PUBLIC_API_PREFIXES)


def is_admin_only(method: str, path: str) -> bool:
    if method == "GET":
        return False
    return path.startswith(("/api/tv/channels", "/api/tv/m3u", "/api/admin/pin", "/api/sys/users")) or path in ("/api/admin/settings",)


# --------------------------------------------------------------------------- #
# HTTP: QALA Жүйе маршруттары
# --------------------------------------------------------------------------- #
class QalaSystem:
    def __init__(self, db: SystemDB, root_dir: Path):
        self.db = db
        self.root_dir = root_dir
        self.login_fails: dict[str, tuple[int, float]] = {}

    # ---------- сеанс ----------
    def token_from(self, headers: Any) -> str:
        auth = str(headers.get("Authorization") or "")
        if auth.startswith("Bearer "):
            return auth[7:].strip()
        cookie = str(headers.get("Cookie") or "")
        for part in cookie.split(";"):
            k, _, v = part.strip().partition("=")
            if k == COOKIE_NAME:
                return urllib.parse.unquote(v)
        return ""

    def user_from(self, headers: Any) -> sqlite3.Row | None:
        token = self.token_from(headers)
        if not token:
            return None
        with self.db.lock:
            conn = self.db.connect()
            try:
                return conn.execute(
                    "SELECT u.* FROM sys_sessions s JOIN sys_users u ON u.id = s.user_id WHERE s.token_hash = ? AND s.expires_at > datetime('now')",
                    (sha256(token),),
                ).fetchone()
            finally:
                conn.close()

    def create_session(self, conn: sqlite3.Connection, user_id: int) -> str:
        token = secrets.token_hex(32)
        conn.execute("INSERT INTO sys_sessions (token_hash, user_id, expires_at) VALUES (?, ?, datetime('now', ?))", (sha256(token), user_id, f"+{SESSION_DAYS} days"))
        conn.execute("DELETE FROM sys_sessions WHERE expires_at < datetime('now')")
        return token

    @staticmethod
    def session_cookie(token: str, max_age: int = SESSION_DAYS * 86400) -> str:
        return f"{COOKIE_NAME}={token}; Path=/; HttpOnly; SameSite=Strict; Max-Age={max_age}"

    def log(self, conn: sqlite3.Connection, user_id: int, kind: str, title: str, details: Any = None) -> None:
        try:
            conn.execute(
                "INSERT INTO action_history (user_id, kind, title, details) VALUES (?, ?, ?, ?)",
                (user_id, kind, title[:200], json.dumps(details or {}, ensure_ascii=False)[:4000]),
            )
        except sqlite3.Error:
            pass

    # ---------- диспетчер ----------
    def handle(self, method: str, path: str, qs: dict[str, list[str]], body: dict[str, Any], headers: Any, ip: str, user: sqlite3.Row | None) -> tuple[int, Any, list[tuple[str, str]]]:
        """(status, payload, extra_headers) қайтарады."""
        q = lambda k, d="": (qs.get(k) or [d])[0]  # noqa: E731
        route = f"{method} {path}"
        with self.db.lock:
            conn = self.db.connect()
            try:
                result = self._route(conn, route, method, path, q, body, ip, user, headers)
                conn.commit()
                return result
            finally:
                conn.close()

    def _need(self, user: sqlite3.Row | None, admin: bool = False) -> sqlite3.Row:
        if user is None:
            raise HttpError(401, "auth_required", "Жүйеге кіру қажет")
        if admin and user["role"] != "admin":
            raise HttpError(403, "forbidden", "Тек әкімшіге рұқсат етілген")
        return user

    def _route(self, conn, route, method, path, q, body, ip, user, headers):  # noqa: C901, PLR0911, PLR0912
        ok = lambda payload, status=200, hdrs=None: (status, payload, hdrs or [])  # noqa: E731

        # ----- meta / news -----
        if route == "GET /api/sys/meta":
            return ok({
                "districts": [dict(r) for r in conn.execute("SELECT id, name_kk AS kk, name_ru AS ru, lat, lng FROM sys_districts ORDER BY name_kk")],
                "objectCategories": OBJECT_CATEGORIES, "requestCategories": REQUEST_CATEGORIES, "requestStatuses": REQUEST_STATUSES,
                "requestKinds": REQUEST_KINDS, "requestAgencies": REQUEST_AGENCY, "requestDeadlineDays": REQUEST_DEADLINE_DAYS,
                "smtp": smtp_configured(), "ai": gemini_configured(),
                "telegram": {"ready": qala_telegram.bot_ready(), "bot": qala_telegram.BOT_INFO.get("username", "")},
            })
        if route == "GET /api/sys/news":
            return ok({"news": [dict(r) for r in conn.execute("SELECT * FROM city_news ORDER BY published_at DESC LIMIT 10")]})

        # ----- «Вау» функциялар: ашық (тіркелусіз) -----
        if route == "POST /api/sys/classify":
            text = f"{body.get('title') or ''} {body.get('description') or body.get('text') or ''}"
            return ok(qala_features.classify_appeal(text))
        if route == "POST /api/sys/chat":
            return ok(qala_features.chat_answer(str(body.get("text") or body.get("message") or "")))
        if route == "GET /api/sys/qr":
            base = q("base") or "https://aw1rn.github.io/QALA/"
            params = {"qr": "1"}
            for k in ("lat", "lng", "loc", "category", "district"):
                if q(k):
                    params[k] = q(k)
            link = base + ("&" if "?" in base else "?") + urllib.parse.urlencode(params)
            try:
                svg = qala_features.qr_svg(link, scale=max(4, min(16, int(q("scale") or 8))))
            except ValueError as exc:
                raise bad("link", str(exc))
            return ok({"link": link, "svg": svg})

        # ----- тест (тіркелусіз қолжетімді) -----
        if route == "GET /api/sys/quiz/stats":
            total = conn.execute("SELECT COUNT(*) FROM quiz_results").fetchone()[0]
            top = conn.execute("SELECT district, COUNT(*) AS c FROM quiz_results GROUP BY district ORDER BY c DESC").fetchall()
            return ok({"total": total, "byDistrict": [dict(r) for r in top]})
        if route == "POST /api/sys/quiz":
            answers = {k: str(v) for k, v in (body.get("answers") or {}).items() if k in QUIZ_EFFECTS}
            if len(answers) < len(QUIZ_EFFECTS) or any(v not in QUIZ_EFFECTS[k] for k, v in answers.items()):
                raise bad("answers", "Барлық сұраққа жауап беріңіз")
            districts = [dict(r) for r in conn.execute("SELECT * FROM sys_districts")]
            kids = {r["district"]: r["c"] for r in conn.execute("SELECT district, COUNT(*) AS c FROM city_objects WHERE category IN ('school','kindergarten') GROUP BY district")}
            ranking = quiz_score(answers, districts, kids)
            conn.execute("INSERT INTO quiz_results (district, answers) VALUES (?, ?)", (ranking[0]["id"], json.dumps(answers)))
            if user is not None:
                self.log(conn, user["id"], "compare", f"Тест: маған лайық аудан — {ranking[0]['kk']} ({ranking[0]['match']}%)", {"answers": answers})
            same = conn.execute("SELECT COUNT(*) FROM quiz_results WHERE district = ?", (ranking[0]["id"],)).fetchone()[0]
            total = conn.execute("SELECT COUNT(*) FROM quiz_results").fetchone()[0]
            return ok({"ranking": ranking, "best": ranking[0], "sameShare": round(100 * same / total) if total else 0, "total": total})

        # ----- auth -----
        if route == "POST /api/sys/auth/register":
            name = re.sub(r"\s+", " ", str(body.get("fullName") or "")).strip()
            mail = str(body.get("email") or "").strip().lower()
            if len(name) < 3:
                raise bad("fullName", "Аты-жөніңізді толық енгізіңіз")
            if not EMAIL_RE.match(mail):
                raise bad("email", "Пошта форматы қате")
            tel = normalize_phone(body.get("phone"))
            if not tel:
                raise bad("phone", "Телефон форматы: +7 7XX XXX XX XX")
            if body.get("district") not in DISTRICT_IDS:
                raise bad("district", "Ауданды таңдаңыз")
            if not is_strong_password(body.get("password")):
                raise bad("password", "Құпиясөз кемінде 8 таңба, әріп пен сан болуы керек")
            if conn.execute("SELECT 1 FROM sys_users WHERE email = ?", (mail,)).fetchone():
                raise bad("email", "Бұл пошта тіркелген", 409)
            cur = conn.execute(
                "INSERT INTO sys_users (full_name, email, phone, district, password_hash) VALUES (?, ?, ?, ?, ?)",
                (name, mail, tel, body["district"], hash_password(body["password"])),
            )
            u = conn.execute("SELECT * FROM sys_users WHERE id = ?", (cur.lastrowid,)).fetchone()
            self.log(conn, u["id"], "auth", "Тіркелу")
            token = self.create_session(conn, u["id"])
            return ok({"token": token, "user": public_user(u)}, 201, [("Set-Cookie", self.session_cookie(token))])

        # ----- Гостевой вход: без email/пароля, одноразовый аккаунт -----
        if route == "POST /api/sys/auth/guest":
            suffix = secrets.token_hex(6)
            email = f"guest_{suffix}@guest.qala.kz"
            cur = conn.execute(
                "INSERT INTO sys_users (full_name, email, phone, district, password_hash, password_set) VALUES (?, ?, ?, ?, ?, 0)",
                ("Қонақ · Гость", email, f"+7000{suffix[:7]}", "yesil", hash_password(secrets.token_urlsafe(24))),
            )
            u = conn.execute("SELECT * FROM sys_users WHERE id = ?", (cur.lastrowid,)).fetchone()
            self.log(conn, u["id"], "auth", "Қонақ ретінде кіру")
            token = self.create_session(conn, u["id"])
            return ok({"token": token, "user": public_user(u), "guest": True}, 201, [("Set-Cookie", self.session_cookie(token))])

        if route == "POST /api/sys/auth/login":
            mail = str(body.get("email") or "").strip().lower()
            password = str(body.get("password") or "")
            if not mail or not password:
                raise bad("email", "Пошта мен құпиясөзді енгізіңіз")
            key = f"{mail}|{ip}"
            fails, until = self.login_fails.get(key, (0, 0.0))
            if until > time.time():
                raise HttpError(429, "locked", "Тым көп әрекет. 10 минуттан кейін қайталаңыз")
            u = conn.execute("SELECT * FROM sys_users WHERE email = ?", (mail,)).fetchone()
            if not u or not verify_password(password, u["password_hash"]):
                fails += 1
                self.login_fails[key] = (fails, time.time() + 600 if fails >= 5 else 0.0)
                raise HttpError(401, "invalid_credentials", "Пошта немесе құпиясөз қате")
            self.login_fails.pop(key, None)
            self.log(conn, u["id"], "auth", "Жүйеге кіру")
            token = self.create_session(conn, u["id"])
            return ok({"token": token, "user": public_user(u)}, 200, [("Set-Cookie", self.session_cookie(token))])

        # ----- Telegram арқылы кіру -----
        if route == "POST /api/sys/auth/telegram/start":
            if not qala_telegram.bot_ready():
                raise HttpError(503, "telegram_off", "Telegram-бот қосылмаған. Біраз күтіп, қайталап көріңіз")
            try:
                return ok(qala_telegram.login_start(conn, ip, str(headers.get("User-Agent") or "")))
            except ValueError:
                raise HttpError(429, "locked", "Тым көп әрекет. Кейінірек қайталаңыз") from None
        if route == "POST /api/sys/auth/telegram/poll":
            status, tg_uid = qala_telegram.login_poll(conn, str(body.get("token") or ""), str(body.get("secret") or ""))
            if status != "approved" or tg_uid is None:
                return ok({"status": status})
            u = conn.execute("SELECT * FROM sys_users WHERE id = ?", (tg_uid,)).fetchone()
            if not u:
                return ok({"status": "expired"})
            self.log(conn, u["id"], "auth", "Жүйеге кіру (Telegram)")
            token = self.create_session(conn, u["id"])
            return ok({"status": "approved", "token": token, "user": public_user(u)}, 200, [("Set-Cookie", self.session_cookie(token))])

        if route == "POST /api/sys/auth/logout":
            u = self._need(user)
            conn.execute("DELETE FROM sys_sessions WHERE token_hash = ?", (sha256(self.token_from(headers)),))
            self.log(conn, u["id"], "auth", "Жүйеден шығу")
            return ok({"ok": True}, 200, [("Set-Cookie", self.session_cookie("", 0))])

        if route == "GET /api/sys/auth/me":
            return ok({"user": public_user(self._need(user))})

        if route == "POST /api/sys/auth/forgot":
            mail = str(body.get("email") or "").strip().lower()
            if not EMAIL_RE.match(mail):
                raise bad("email", "Пошта форматы қате")
            u = conn.execute("SELECT * FROM sys_users WHERE email = ?", (mail,)).fetchone()
            generic = {"ok": True, "message": "Егер аккаунт тіркелген болса, растау коды поштаға және/немесе Telegram-ға жіберілді"}
            if not u:
                return ok(generic)
            code = f"{secrets.randbelow(900000) + 100000}"
            conn.execute(
                "INSERT OR REPLACE INTO sys_password_resets (email, code_hash, expires_at, attempts) VALUES (?, ?, datetime('now', '+15 minutes'), 0)",
                (mail, sha256(code)),
            )
            conn.commit()
            # Арналар: Telegram (байланыстырылса, тегін және бірден) + пошта (SMTP бапталса)
            delivered = qala_telegram.send_reset_code(conn, u["id"], code)
            smtp_error = None
            if smtp_configured():
                try:
                    send_mail(
                        mail, f"QALA — растау коды {code} / код восстановления",
                        f"Сәлеметсіз бе, {u['full_name']}!\n\nРастау коды: {code}\nКод 15 минут жарамды.\n\nКод подтверждения: {code} (действует 15 минут).\n\n"
                        "Егер сіз сұрамасаңыз — хатты елемеңіз. Если вы не запрашивали код — проигнорируйте письмо.",
                        html_body=reset_email_html(u["full_name"], code),
                    )
                    delivered = True
                except SmtpError as e:
                    smtp_error = e
            if delivered:
                return ok(generic)
            if smtp_error is not None:
                raise HttpError(502, "smtp", str(smtp_error)) from smtp_error
            print(f"[QALA Жүйе] {mail} үшін қалпына келтіру коды: {code}")
            if os.environ.get("QALA_ENV", "dev") != "production":
                return ok({**generic, "devCode": code, "message": "Пошта (SMTP) мен Telegram бапталмаған — демо-режим: код төменде көрсетілді"})
            raise HttpError(503, "smtp", "Кодты жіберу арнасы жоқ: SMTP бапталмаған және Telegram байланыстырылмаған")

        if route == "POST /api/sys/auth/reset":
            mail = str(body.get("email") or "").strip().lower()
            row = conn.execute("SELECT * FROM sys_password_resets WHERE email = ? AND expires_at > datetime('now')", (mail,)).fetchone()
            if not row or row["attempts"] >= 5:
                raise bad("code", "Код жарамсыз немесе мерзімі өтті")
            if not hmac.compare_digest(sha256(str(body.get("code") or "").strip()), row["code_hash"]):
                conn.execute("UPDATE sys_password_resets SET attempts = attempts + 1 WHERE email = ?", (mail,))
                conn.commit()
                raise bad("code", "Код қате")
            if not is_strong_password(body.get("newPassword")):
                raise bad("newPassword", "Құпиясөз кемінде 8 таңба, әріп пен сан болуы керек")
            u = conn.execute("SELECT * FROM sys_users WHERE email = ?", (mail,)).fetchone()
            conn.execute("UPDATE sys_users SET password_hash = ?, must_change_password = 0 WHERE id = ?", (hash_password(body["newPassword"]), u["id"]))
            conn.execute("DELETE FROM sys_password_resets WHERE email = ?", (mail,))
            conn.execute("DELETE FROM sys_sessions WHERE user_id = ?", (u["id"],))
            self.log(conn, u["id"], "auth", "Құпиясөз қалпына келтірілді")
            return ok({"ok": True})

        # ----- Email-код арқылы кіру (құпиясөзсіз) -----
        if route == "POST /api/sys/auth/email-code":
            mail = str(body.get("email") or "").strip().lower()
            if not EMAIL_RE.match(mail):
                raise bad("email", "Пошта форматы қате")
            u = conn.execute("SELECT * FROM sys_users WHERE email = ?", (mail,)).fetchone()
            generic = {"ok": True, "message": "Егер аккаунт тіркелген болса, кіру коды поштаға/Telegram-ға жіберілді"}
            if not u:
                return ok(generic)
            code = f"{secrets.randbelow(900000) + 100000}"
            conn.execute(
                "INSERT OR REPLACE INTO sys_password_resets (email, code_hash, expires_at, attempts) VALUES (?, ?, datetime('now', '+15 minutes'), 0)",
                (mail, sha256(code)),
            )
            conn.commit()
            delivered = qala_telegram.send_reset_code(conn, u["id"], code)
            smtp_error = None
            if smtp_configured():
                try:
                    send_mail(
                        mail, f"QALA — кіру коды {code} / код для входа",
                        f"Сәлеметсіз бе, {u['full_name']}!\n\nQALA-ға кіру коды: {code}\nКод 15 минут жарамды.\n\n"
                        f"Код для входа в QALA: {code} (действует 15 минут).\n\n"
                        "Егер сіз сұрамасаңыз — хатты елемеңіз. Если вы не запрашивали — проигнорируйте письмо.",
                        html_body=reset_email_html(u["full_name"], code),
                    )
                    delivered = True
                except SmtpError as e:
                    smtp_error = e
            if delivered:
                return ok(generic)
            if smtp_error is not None:
                raise HttpError(502, "smtp", str(smtp_error)) from smtp_error
            print(f"[QALA Жүйе] {mail} үшін кіру коды: {code}")
            if os.environ.get("QALA_ENV", "dev") != "production":
                return ok({**generic, "devCode": code, "message": "SMTP/Telegram бапталмаған — демо-режим: код төменде"})
            raise HttpError(503, "smtp", "Кодты жіберу арнасы жоқ: SMTP бапталмаған және Telegram байланыстырылмаған")

        if route == "POST /api/sys/auth/email-code/verify":
            mail = str(body.get("email") or "").strip().lower()
            row = conn.execute("SELECT * FROM sys_password_resets WHERE email = ? AND expires_at > datetime('now')", (mail,)).fetchone()
            if not row or row["attempts"] >= 5:
                raise bad("code", "Код жарамсыз немесе мерзімі өтті")
            if not hmac.compare_digest(sha256(str(body.get("code") or "").strip()), row["code_hash"]):
                conn.execute("UPDATE sys_password_resets SET attempts = attempts + 1 WHERE email = ?", (mail,))
                conn.commit()
                raise bad("code", "Код қате")
            u = conn.execute("SELECT * FROM sys_users WHERE email = ?", (mail,)).fetchone()
            if not u:
                raise bad("email", "Аккаунт табылмады")
            conn.execute("DELETE FROM sys_password_resets WHERE email = ?", (mail,))
            self.log(conn, u["id"], "auth", "Жүйеге кіру (email код)")
            token = self.create_session(conn, u["id"])
            return ok({"token": token, "user": public_user(u)}, 200, [("Set-Cookie", self.session_cookie(token))])

        # Төмендегі барлық маршрут — тек тіркелген пайдаланушыға
        u = self._need(user)
        uid = u["id"]

        # ----- Qala Pay: баланс, толтыру, аударымдар -----
        if path.startswith("/api/sys/pay/"):
            try:
                status, payload = qala_pay.handle(conn, method, path, q, body, u)
            except qala_pay.PayError as e:
                raise HttpError(e.status, e.error, e.message, e.field) from None
            if method == "POST" and path == "/api/sys/pay/transfer":
                self.log(conn, uid, "request", f"Qala Pay аударым {payload['ref']}", {"to": payload["to"]})
            return ok(payload, status)

        # ----- profile -----
        # ----- Telegram-бот -----
        if route == "GET /api/sys/telegram":
            return ok(qala_telegram.link_status(conn, uid))
        if route == "POST /api/sys/telegram/link":
            if not qala_telegram.configured():
                raise HttpError(503, "telegram_off", "Telegram-бот бапталмаған (.env: TELEGRAM_BOT_TOKEN)")
            return ok(qala_telegram.new_link_code(conn, uid))
        if route == "DELETE /api/sys/telegram":
            if qala_telegram.unlink(conn, uid) is not None:
                self.log(conn, uid, "auth", "Telegram ажыратылды")
            return ok(qala_telegram.link_status(conn, uid))

        if route == "PUT /api/sys/profile":
            name = re.sub(r"\s+", " ", str(body.get("fullName") or "")).strip()
            if len(name) < 3:
                raise bad("fullName", "Аты-жөніңізді толық енгізіңіз")
            tel = normalize_phone(body.get("phone"))
            if not tel:
                raise bad("phone", "Телефон форматы: +7 7XX XXX XX XX")
            if body.get("district") not in DISTRICT_IDS:
                raise bad("district", "Ауданды таңдаңыз")
            conn.execute("UPDATE sys_users SET full_name = ?, phone = ?, district = ? WHERE id = ?", (name, tel, body["district"], uid))
            return ok({"user": public_user(conn.execute("SELECT * FROM sys_users WHERE id = ?", (uid,)).fetchone())})

        if route == "PUT /api/sys/profile/password":
            first_password = not u["password_set"]  # Telegram арқылы тіркелген: ағымдағы құпиясөз жоқ
            if not first_password and not verify_password(str(body.get("currentPassword") or ""), u["password_hash"]):
                raise bad("currentPassword", "Ағымдағы құпиясөз қате", 401)
            new = body.get("newPassword")
            if not is_strong_password(new):
                raise bad("newPassword", "Құпиясөз кемінде 8 таңба, әріп пен сан болуы керек")
            if not first_password and verify_password(str(new), u["password_hash"]):
                raise bad("newPassword", "Жаңа құпиясөз ескісінен өзгеше болуы керек")
            conn.execute("UPDATE sys_users SET password_hash = ?, must_change_password = 0, password_set = 1 WHERE id = ?", (hash_password(new), uid))
            # басқа құрылғылардағы сеанстарды жабамыз
            conn.execute("DELETE FROM sys_sessions WHERE user_id = ? AND token_hash != ?", (uid, sha256(self.token_from(headers))))
            self.log(conn, uid, "auth", "Құпиясөз өзгертілді")
            return ok({"ok": True, "user": public_user(conn.execute("SELECT * FROM sys_users WHERE id = ?", (uid,)).fetchone())})

        # ----- objects -----
        if route == "GET /api/sys/objects":
            text = q("q").strip().lower()
            category, district, sort = q("category"), q("district"), q("sort", "name")
            where, params = [], []
            if category in OBJECT_CATEGORIES:
                where.append("category = ?")
                params.append(category)
            if district in DISTRICT_IDS:
                where.append("district = ?")
                params.append(district)
            rows = [dict(r) for r in conn.execute(f"SELECT * FROM city_objects {'WHERE ' + ' AND '.join(where) if where else ''}", params)]
            if text:
                rows = [r for r in rows if text in r["name"].lower() or text in r["address"].lower()]
            try:
                lat, lng = float(q("lat")), float(q("lng"))
                origin = {"lat": lat, "lng": lng} if lat else None
            except ValueError:
                origin = None
            if origin is None:
                d = DISTRICT_BY_ID.get(u["district"], DISTRICT_BY_ID["yesil"])
                origin = {"lat": d["lat"], "lng": d["lng"]}
            for r in rows:
                r["distanceKm"] = round(haversine_km(origin, r), 2)
            if sort == "distance":
                rows.sort(key=lambda r: r["distanceKm"])
            elif sort == "rating":
                rows.sort(key=lambda r: (-r["rating"], r["distanceKm"]))
            else:
                rows.sort(key=lambda r: r["name"].lower())
            if q("log") == "1" and (text or category or district):
                self.log(conn, uid, "search", f"Іздеу: «{text}»" if text else "Сүзгі бойынша іздеу", {"q": text, "category": category, "district": district, "sort": sort, "found": len(rows)})
            return ok({"objects": rows, "origin": origin})

        m = re.fullmatch(r"/api/sys/objects(?:/(\d+))?", path)
        if m and method in ("POST", "PUT", "DELETE"):
            self._need(user, admin=True)
            oid = int(m.group(1)) if m.group(1) else None
            if method == "DELETE":
                if not oid or not conn.execute("DELETE FROM city_objects WHERE id = ?", (oid,)).rowcount:
                    raise HttpError(404, "not_found", "Нысан табылмады")
                return ok({"ok": True})
            o = self._validate_object(body)
            vals = (o["name"], o["category"], o["district"], o["address"], o["hours"], o["phone"], o["rating"], o["lat"], o["lng"], o["description"])
            if method == "POST":
                cur = conn.execute("INSERT INTO city_objects (name, category, district, address, hours, phone, rating, lat, lng, description) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", vals)
                return ok({"object": dict(conn.execute("SELECT * FROM city_objects WHERE id = ?", (cur.lastrowid,)).fetchone())}, 201)
            if not oid or not conn.execute(
                "UPDATE city_objects SET name=?, category=?, district=?, address=?, hours=?, phone=?, rating=?, lat=?, lng=?, description=?, updated_at=datetime('now') WHERE id = ?",
                (*vals, oid),
            ).rowcount:
                raise HttpError(404, "not_found", "Нысан табылмады")
            return ok({"object": dict(conn.execute("SELECT * FROM city_objects WHERE id = ?", (oid,)).fetchone())})

        if route == "POST /api/sys/objects/import-osm":
            self._need(user, admin=True)
            try:
                objects = parse_overpass(fetch_overpass())
                counts = import_osm_objects(conn, objects)
            except (RuntimeError, ValueError) as ex:
                raise HttpError(502, "osm", str(ex)) from ex
            return ok({"ok": True, "imported": len(objects), "byCategory": counts})

        # ----- Qala AI для обращений (Gemini или правила) -----
        ask = ask_gemini if gemini_configured() else None
        if route == "GET /api/sys/ai/status":
            return ok({"provider": "gemini" if ask else "rules", "model": (os.environ.get("GEMINI_MODEL") or "gemini-4-hydrogen") if ask else ""})
        if route == "POST /api/sys/ai/classify":
            return ok(qala_ai.classify(str(body.get("text") or "")[:2000], ask))
        if route == "POST /api/sys/requests/similar":
            def fnum(k: str) -> float | None:
                try:
                    v = float(body.get(k))
                    return v if math.isfinite(v) else None
                except (TypeError, ValueError):
                    return None
            cat = str(body.get("category") or "")
            return ok(qala_ai.find_similar(conn, str(body.get("text") or "")[:2000], fnum("lat"), fnum("lng"), cat if cat in REQUEST_CATEGORIES else None, uid, ask))
        m = re.fullmatch(r"/api/sys/requests/(\d+)/draft", path)
        if m and method == "POST":
            if u["role"] not in STAFF_ROLES:
                raise HttpError(403, "forbidden", "Тек әкімшіге рұқсат етілген")
            row = conn.execute("SELECT * FROM citizen_requests WHERE id = ?", (int(m.group(1)),)).fetchone()
            if not row:
                raise HttpError(404, "not_found", "Өтініш табылмады")
            return ok(qala_ai.draft_answer(dict(row), REQUEST_AGENCY.get(row["category"], REQUEST_AGENCY["other"]), str(body.get("status") or "resolved"), ask))

        # ----- citizen requests (eOtinish үлгісі) -----
        sel = (
            "SELECT r.*, u.full_name AS author, "
            f"{OVERDUE_SQL} AS overdue, "
            "(SELECT COUNT(*) FROM request_votes v WHERE v.request_id = r.id) AS votes, "
            "EXISTS(SELECT 1 FROM request_votes v WHERE v.request_id = r.id AND v.user_id = ?) AS voted "
            "FROM citizen_requests r JOIN sys_users u ON u.id = r.user_id"
        )

        def load_request(rid: int) -> dict:
            row = conn.execute(f"{sel} WHERE r.id = ?", (uid, rid)).fetchone()
            if not row:
                raise HttpError(404, "not_found", "Өтініш табылмады")
            return request_row(row)

        def add_event(rid: int, status: str, comment: str, actor: str) -> None:
            conn.execute(
                "INSERT INTO request_events (request_id, status, comment, actor, actor_name) VALUES (?, ?, ?, ?, ?)",
                (rid, status, comment[:2000], actor, u["full_name"] if actor in ("executor", "author") else ""),
            )

        is_staff = u["role"] in STAFF_ROLES

        # ----- Жылу картасы + аудан денсаулығы (әкім/орындаушы) -----
        if route == "GET /api/sys/heatmap":
            if not is_staff:
                raise HttpError(403, "forbidden", "Тек қызметкерге")
            days = max(7, min(365, int(q("days") or 90)))
            return ok({**qala_features.heatmap(conn, days), "districts": qala_features.district_health(conn)})

        # ----- Аномалия дабылы (кенет көп өтініш) -----
        if route == "GET /api/sys/anomalies":
            if not is_staff:
                raise HttpError(403, "forbidden", "Тек қызметкерге")
            return ok({"alerts": qala_features.detect_anomalies(conn)})

        # ----- Өзгермейтін журнал (hash-chain) -----
        if route == "GET /api/sys/ledger":
            if not is_staff:
                raise HttpError(403, "forbidden", "Тек қызметкерге")
            rows = conn.execute(
                "SELECT id, actor_id, actor_name, action, target, details, created_at, prev_hash, hash "
                "FROM sys_ledger ORDER BY id DESC LIMIT 200"
            ).fetchall()
            return ok({"entries": [dict(r) for r in rows], "verify": qala_features.verify_audit_chain(conn)})

        # ----- «Дейін / кейін» галереясы (шешілген, фотосы бар) -----
        if route == "GET /api/sys/gallery":
            rows = conn.execute(
                "SELECT id, reg_no, category, district, address, description, status, photo_before, photo_after, updated_at "
                "FROM citizen_requests WHERE (photo_before != '' OR photo_after != '') AND is_public = 1 "
                "ORDER BY updated_at DESC LIMIT 60"
            ).fetchall()
            return ok({"items": [dict(r) for r in rows]})

        # ----- Фото тіркеу (дейін: автор; кейін: қызметкер) -----
        m_photo = re.fullmatch(r"/api/sys/requests/(\d+)/photo", path)
        if m_photo and method == "POST":
            rid = int(m_photo.group(1))
            row = conn.execute("SELECT user_id FROM citizen_requests WHERE id = ?", (rid,)).fetchone()
            if not row:
                raise HttpError(404, "not_found", "Өтініш табылмады")
            which = str(body.get("which") or "")
            data_url = str(body.get("dataUrl") or "")
            if which not in ("before", "after"):
                raise bad("which", "before/after")
            if not data_url.startswith("data:image/") or len(data_url) > 2_800_000:
                raise bad("dataUrl", "Сурет форматы/өлшемі жарамсыз (≤2МБ)")
            if which == "before" and row["user_id"] != uid and not is_staff:
                raise HttpError(403, "forbidden", "Тек автор немесе қызметкер")
            if which == "after" and not is_staff:
                raise HttpError(403, "forbidden", "«Кейін» фотосын тек қызметкер қояды")
            col = "photo_before" if which == "before" else "photo_after"
            conn.execute(f"UPDATE citizen_requests SET {col} = ? WHERE id = ?", (data_url, rid))
            ledger_write(conn, uid, u["full_name"], f"photo.{which}", str(rid), "")
            return ok({"ok": True})

        # ----- Петиция / азаматтық бастама -----
        if route == "GET /api/sys/petitions":
            rows = conn.execute(
                "SELECT p.*, (SELECT COUNT(*) FROM sys_petition_votes v WHERE v.petition_id = p.id) AS votes, "
                "EXISTS(SELECT 1 FROM sys_petition_votes v WHERE v.petition_id = p.id AND v.user_id = ?) AS signed "
                "FROM sys_petitions p ORDER BY p.created_at DESC LIMIT 100",
                (uid,),
            ).fetchall()
            return ok({"petitions": [{**dict(r), "signed": bool(r["signed"])} for r in rows]})
        if route == "POST /api/sys/petitions":
            title = str(body.get("title") or "").strip()
            text = str(body.get("body") or "").strip()
            if len(title) < 5 or len(text) < 10:
                raise bad("title", "Тақырып пен мәтінді толық жазыңыз")
            district = str(body.get("district") or "")
            target = max(10, min(100000, int(body.get("targetVotes") or 100)))
            cur = conn.execute(
                "INSERT INTO sys_petitions (user_id, author_name, title, body, district, target_votes) VALUES (?, ?, ?, ?, ?, ?)",
                (uid, u["full_name"], title[:200], text[:4000], district, target),
            )
            pid = cur.lastrowid
            ledger_write(conn, uid, u["full_name"], "petition.create", str(pid), title[:80])
            return ok({"id": pid}, 201)
        m_sign = re.fullmatch(r"/api/sys/petitions/(\d+)/sign", path)
        if m_sign and method == "POST":
            pid = int(m_sign.group(1))
            p = conn.execute("SELECT * FROM sys_petitions WHERE id = ?", (pid,)).fetchone()
            if not p:
                raise HttpError(404, "not_found", "Петиция табылмады")
            conn.execute("INSERT OR IGNORE INTO sys_petition_votes (petition_id, user_id) VALUES (?, ?)", (pid, uid))
            votes = conn.execute("SELECT COUNT(*) AS n FROM sys_petition_votes WHERE petition_id = ?", (pid,)).fetchone()["n"]
            if votes >= p["target_votes"] and p["status"] == "open":
                conn.execute("UPDATE sys_petitions SET status = 'forwarded' WHERE id = ?", (pid,))
                ledger_write(conn, None, "system", "petition.forwarded", str(pid), f"votes={votes} → әкімдікке жіберілді")
            return ok({"votes": votes, "forwarded": votes >= p["target_votes"]})

        if route == "GET /api/sys/requests":
            all_ = q("all") == "1" and is_staff
            status = q("status")
            where, params = [], [uid]
            if not all_:
                where.append("r.user_id = ?")
                params.append(uid)
            if status == "overdue":
                where.append(OVERDUE_SQL)
            elif status in REQUEST_STATUSES:
                where.append("r.status = ?")
                params.append(status)
            if q("category") in REQUEST_CATEGORIES:
                where.append("r.category = ?")
                params.append(q("category"))
            if q("assigned") == "me" and is_staff:
                where.append("r.assigned_to = ?")
                params.append(uid)
            text = q("q").strip()
            if text:
                where.append("(r.reg_no LIKE ? OR r.description LIKE ? OR r.address LIKE ?)")
                params += [f"%{text}%"] * 3
            rows = conn.execute(
                f"{sel} {'WHERE ' + ' AND '.join(where) if where else ''} ORDER BY r.created_at DESC LIMIT 500",
                params,
            ).fetchall()
            summary = conn.execute(
                f"SELECT COUNT(*) AS total, SUM(r.status = 'review') AS review, SUM(r.status = 'in_progress') AS in_progress, "
                f"SUM(r.status = 'resolved') AS resolved, SUM(r.status = 'rejected') AS rejected, SUM({OVERDUE_SQL}) AS overdue "
                f"FROM citizen_requests r {'' if all_ else 'WHERE r.user_id = ?'}",
                () if all_ else (uid,),
            ).fetchone()
            return ok({"requests": [request_row(r) for r in rows], "summary": {k: int(summary[k] or 0) for k in summary.keys()}})

        if route == "GET /api/sys/requests/map":
            # Қала картасы: барлық жария өтініштер (автордың аты көрсетілмейді)
            try:
                days = min(730, max(1, int(q("days", "90"))))
            except ValueError:
                days = 90
            where, params = ["r.lat IS NOT NULL", "(r.is_public = 1 OR r.user_id = ?)", "r.created_at >= datetime('now', ?)"], [uid, f"-{days} days"]
            if q("status") in REQUEST_STATUSES:
                where.append("r.status = ?")
                params.append(q("status"))
            if q("category") in REQUEST_CATEGORIES:
                where.append("r.category = ?")
                params.append(q("category"))
            rows = conn.execute(
                "SELECT r.id, r.reg_no, r.kind, r.category, r.district, r.address, r.description, r.status, r.lat, r.lng, r.created_at, "
                f"r.user_id = ? AS mine, {OVERDUE_SQL} AS overdue, "
                "(SELECT COUNT(*) FROM request_votes v WHERE v.request_id = r.id) AS votes "
                f"FROM citizen_requests r WHERE {' AND '.join(where)} ORDER BY r.created_at DESC LIMIT 1500",
                [uid, *params],
            ).fetchall()
            return ok({"points": [{**dict(r), "mine": bool(r["mine"]), "overdue": bool(r["overdue"])} for r in rows]})

        if route == "POST /api/sys/requests":
            o = self._validate_request(body)
            kind = str(body.get("kind") or "complaint")
            if kind not in REQUEST_KINDS:
                raise bad("kind", "Өтініш түрін таңдаңыз")
            rec = insert_request(conn, uid, o, kind, body.get("isPublic") is not False)
            rid = rec["id"]
            self.log(conn, uid, "request", f"Жаңа өтініш {rec['reg_no']}", {"category": o["category"], "district": o["district"]})
            return ok({"request": load_request(rid)}, 201)

        m = re.fullmatch(r"/api/sys/requests/(\d+)(?:/(vote|rate|assign))?", path)
        if m:
            rid = int(m.group(1))
            action = m.group(2)
            row = conn.execute("SELECT * FROM citizen_requests WHERE id = ?", (rid,)).fetchone()
            if not row:
                raise HttpError(404, "not_found", "Өтініш табылмады")
            is_admin = u["role"] == "admin"
            mine = row["user_id"] == uid

            if method == "GET" and not action:
                if not (mine or is_staff or row["is_public"]):
                    raise HttpError(403, "forbidden", "Бұл өтініш жария емес")
                data = load_request(rid)
                if not (mine or is_staff):
                    data["author"] = ""
                events = conn.execute("SELECT status, comment, actor, actor_name, created_at FROM request_events WHERE request_id = ? ORDER BY created_at, id", (rid,)).fetchall()
                return ok({"request": data, "events": [dict(e) for e in events], "mine": mine})

            if method == "POST" and action == "vote":
                if mine:
                    raise HttpError(409, "own", "Өз өтінішіңізді қолдай алмайсыз")
                if conn.execute("SELECT 1 FROM request_votes WHERE request_id = ? AND user_id = ?", (rid, uid)).fetchone():
                    conn.execute("DELETE FROM request_votes WHERE request_id = ? AND user_id = ?", (rid, uid))
                else:
                    conn.execute("INSERT INTO request_votes (request_id, user_id) VALUES (?, ?)", (rid, uid))
                return ok({"request": load_request(rid)})

            if method == "POST" and action == "rate":
                if not mine:
                    raise HttpError(403, "forbidden", "Бұл сіздің өтінішіңіз емес")
                if row["status"] not in ("resolved", "rejected"):
                    raise HttpError(409, "not_answered", "Жауап алынғаннан кейін бағалауға болады")
                try:
                    rating = int(body.get("rating"))
                except (TypeError, ValueError):
                    rating = 0
                if not 1 <= rating <= 5:
                    raise bad("rating", "Баға 1-ден 5-ке дейін")
                conn.execute(
                    "UPDATE citizen_requests SET rating = ?, rating_comment = ? WHERE id = ?",
                    (rating, str(body.get("comment") or "")[:500], rid),
                )
                return ok({"request": load_request(rid)})

            if method == "POST" and action == "assign":
                if not is_admin:
                    raise HttpError(403, "forbidden", "Тек әкімші тағайындай алады")
                raw = body.get("executorId")
                if raw in (None, "", 0, "0"):
                    conn.execute("UPDATE citizen_requests SET assigned_to = NULL, assigned_name = '' WHERE id = ?", (rid,))
                    add_event(rid, row["status"], "Тағайындау алынып тасталды", "executor")
                    write_audit(conn, uid, u["full_name"], "request_unassign", row["reg_no"] or str(rid), "")
                    return ok({"request": load_request(rid)})
                try:
                    ex_id = int(raw)
                except (TypeError, ValueError):
                    raise bad("executorId", "Орындаушы қате")
                ex = conn.execute("SELECT id, full_name, role FROM sys_users WHERE id = ?", (ex_id,)).fetchone()
                if not ex or ex["role"] not in ("executor", "admin"):
                    raise bad("executorId", "Орындаушы табылмады немесе рөлі сәйкес емес")
                conn.execute("UPDATE citizen_requests SET assigned_to = ?, assigned_name = ? WHERE id = ?", (ex_id, ex["full_name"], rid))
                add_event(rid, row["status"], f"Орындаушы тағайындалды: {ex['full_name']}", "executor")
                write_audit(conn, uid, u["full_name"], "request_assign", row["reg_no"] or str(rid), ex["full_name"])
                return ok({"request": load_request(rid)})

            if method == "DELETE" and not action:
                if not mine and not is_admin:
                    raise HttpError(403, "forbidden", "Бұл сіздің өтінішіңіз емес")
                if mine and not is_admin and row["status"] != "review":
                    raise HttpError(409, "locked", "Қаралып жатқан өтінішті кері шақыруға болмайды")
                conn.execute("DELETE FROM citizen_requests WHERE id = ?", (rid,))
                self.log(conn, uid, "request", f"Өтініш {row['reg_no'] or rid} кері шақырылды")
                return ok({"ok": True})

            if method == "PUT" and not action:
                if is_staff and "status" in body and not mine:
                    status = str(body.get("status"))
                    if status not in REQUEST_STATUSES:
                        raise bad("status", "Мәртебе қате")
                    comment = str(body.get("adminComment") or "").strip()[:2000]
                    if status in ("resolved", "rejected") and len(comment) < 10:
                        raise bad("adminComment", "Жауап мәтінін жазыңыз (кемінде 10 таңба)")
                    conn.execute(
                        "UPDATE citizen_requests SET status = ?, admin_comment = ?, updated_at = datetime('now'), "
                        "answered_at = CASE WHEN ? IN ('resolved','rejected') THEN datetime('now') ELSE answered_at END WHERE id = ?",
                        (status, comment, status, rid),
                    )
                    add_event(rid, status, comment, "executor")
                    ledger_write(conn, uid, u["full_name"], "request.status", row["reg_no"] or str(rid), f"{row['status']} → {status}")
                    if status != row["status"] or comment != (row["admin_comment"] or ""):
                        qala_telegram.notify_status(conn, rid, status, comment)
                        notify_status_email(conn, rid, status, comment)
                        write_audit(conn, uid, u["full_name"], "request_status", row["reg_no"] or str(rid), f"{row['status']} → {status}")
                    return ok({"request": load_request(rid)})
                if not mine:
                    raise HttpError(403, "forbidden", "Бұл сіздің өтінішіңіз емес")
                if row["status"] != "review":
                    raise HttpError(409, "locked", "Қаралып жатқан өтінішті өзгертуге болмайды")
                o = self._validate_request(body)
                kind = str(body.get("kind") or row["kind"])
                if kind not in REQUEST_KINDS:
                    raise bad("kind", "Өтініш түрін таңдаңыз")
                conn.execute(
                    "UPDATE citizen_requests SET category=?, district=?, address=?, description=?, kind=?, recipient=?, "
                    "is_public=?, lat=COALESCE(?, lat), lng=COALESCE(?, lng), updated_at=datetime('now') WHERE id = ?",
                    (o["category"], o["district"], o["address"], o["description"], kind, REQUEST_AGENCY[o["category"]],
                     0 if body.get("isPublic") is False else 1, o["lat"], o["lng"], rid),
                )
                add_event(rid, "review", "Өтініш авторы мәтінді өзгертті", "author")
                return ok({"request": load_request(rid)})

        # ----- statistics -----
        if route == "GET /api/sys/stats":
            try:
                months = min(24, max(3, int(q("months", "12"))))
            except ValueError:
                months = 12
            keys = month_keys(months)
            since = f"{keys[0]}-01"
            by_district = conn.execute(
                """SELECT district, COUNT(*) AS total,
                          SUM(CASE WHEN status = 'resolved' THEN 1 ELSE 0 END) AS resolved,
                          SUM(CASE WHEN status IN ('review','in_progress') THEN 1 ELSE 0 END) AS open
                   FROM citizen_requests WHERE created_at >= ? GROUP BY district""",
                (since,),
            ).fetchall()
            by_category = conn.execute("SELECT category, COUNT(*) AS total FROM citizen_requests WHERE created_at >= ? GROUP BY category ORDER BY total DESC", (since,)).fetchall()
            by_status = conn.execute("SELECT status, COUNT(*) AS total FROM citizen_requests WHERE created_at >= ? GROUP BY status", (since,)).fetchall()
            monthly_rows = {r["month"]: r["total"] for r in conn.execute("SELECT substr(created_at, 1, 7) AS month, COUNT(*) AS total FROM citizen_requests WHERE created_at >= ? GROUP BY month", (since,))}
            return ok({
                "months": keys,
                "byDistrict": [dict(r) for r in by_district],
                "byCategory": [dict(r) for r in by_category],
                "byStatus": [dict(r) for r in by_status],
                "monthly": [{"month": k, "total": monthly_rows.get(k, 0)} for k in keys],
            })

        # ----- пайдаланушыларды басқару (тек әкімші) -----
        if route == "GET /api/sys/users":
            if not user or user["role"] != "admin":
                raise HttpError(403, "forbidden", "Тек әкімшіге рұқсат етілген")
            rows = conn.execute(
                "SELECT id, full_name, email, phone, district, role, created_at FROM sys_users "
                "ORDER BY CASE role WHEN 'admin' THEN 0 WHEN 'executor' THEN 1 ELSE 2 END, id"
            ).fetchall()
            return ok({"users": [dict(r) for r in rows]})

        if route == "POST /api/sys/users":
            if not user or user["role"] != "admin":
                raise HttpError(403, "forbidden", "Тек әкімшіге рұқсат етілген")
            name = re.sub(r"\s+", " ", str(body.get("fullName") or "")).strip()
            mail = str(body.get("email") or "").strip().lower()
            role = str(body.get("role") or "user").strip()
            if len(name) < 3:
                raise bad("fullName", "Аты-жөнін толық енгізіңіз")
            if not EMAIL_RE.match(mail):
                raise bad("email", "Пошта форматы қате")
            if role not in ("user", "admin", "executor"):
                raise bad("role", "Жарамсыз рөл")
            tel = normalize_phone(body.get("phone")) or ""
            district = body.get("district") if body.get("district") in DISTRICT_IDS else DISTRICT_IDS[0]
            if conn.execute("SELECT 1 FROM sys_users WHERE email = ?", (mail,)).fetchone():
                raise bad("email", "Бұл пошта тіркелген", 409)
            pw = str(body.get("password") or "").strip()
            if not pw:
                pw = secrets.token_urlsafe(6)
            elif not is_strong_password(pw):
                raise bad("password", "Құпиясөз кемінде 8 таңба, әріп пен сан болуы керек")
            cur = conn.execute(
                "INSERT INTO sys_users (full_name, email, phone, district, password_hash, role, must_change_password) VALUES (?, ?, ?, ?, ?, ?, 1)",
                (name, mail, tel, district, hash_password(pw), role),
            )
            write_audit(conn, user["id"], user["full_name"], "user_create", name, f"{mail} · {role}")
            conn.commit()
            return ok({"ok": True, "id": cur.lastrowid, "tempPassword": pw}, 201)

        m_del = re.fullmatch(r"/api/sys/users/(\d+)", path)
        if m_del and method == "DELETE":
            if not user or user["role"] != "admin":
                raise HttpError(403, "forbidden", "Тек әкімшіге рұқсат етілген")
            target_id = int(m_del.group(1))
            if target_id == user["id"]:
                raise bad("id", "Өзіңізді жоя алмайсыз")
            target = conn.execute("SELECT id, full_name, role FROM sys_users WHERE id = ?", (target_id,)).fetchone()
            if not target:
                raise HttpError(404, "not_found", "Пайдаланушы табылмады")
            if target["role"] == "admin":
                admins = conn.execute("SELECT COUNT(*) FROM sys_users WHERE role = 'admin'").fetchone()[0]
                if admins <= 1:
                    raise bad("id", "Жүйеде кемінде бір әкімші қалуы керек")
            conn.execute("DELETE FROM sys_users WHERE id = ?", (target_id,))
            write_audit(conn, user["id"], user["full_name"], "user_delete", target["full_name"], target["role"])
            conn.commit()
            return ok({"ok": True, "id": target_id})

        m_reset = re.fullmatch(r"/api/sys/users/(\d+)/reset-password", path)
        if m_reset and method == "POST":
            if not user or user["role"] != "admin":
                raise HttpError(403, "forbidden", "Тек әкімшіге рұқсат етілген")
            target_id = int(m_reset.group(1))
            target = conn.execute("SELECT id, full_name FROM sys_users WHERE id = ?", (target_id,)).fetchone()
            if not target:
                raise HttpError(404, "not_found", "Пайдаланушы табылмады")
            pw = str(body.get("password") or "").strip()
            if not pw:
                pw = secrets.token_urlsafe(6)
            elif not is_strong_password(pw):
                raise bad("password", "Құпиясөз кемінде 8 таңба, әріп пен сан болуы керек")
            conn.execute("UPDATE sys_users SET password_hash = ?, must_change_password = 1, password_set = 1 WHERE id = ?", (hash_password(pw), target_id))
            write_audit(conn, user["id"], user["full_name"], "user_reset_pw", target["full_name"], "")
            conn.commit()
            return ok({"ok": True, "id": target_id, "tempPassword": pw})

        m_role = re.fullmatch(r"/api/sys/users/(\d+)/role", path)
        if m_role and method == "POST":
            if not user or user["role"] != "admin":
                raise HttpError(403, "forbidden", "Тек әкімшіге рұқсат етілген")
            target_id = int(m_role.group(1))
            new_role = str(body.get("role") or "").strip()
            if new_role not in ("user", "admin", "executor"):
                raise bad("role", "Жарамсыз рөл")
            target = conn.execute("SELECT id, full_name, role FROM sys_users WHERE id = ?", (target_id,)).fetchone()
            if not target:
                raise HttpError(404, "not_found", "Пайдаланушы табылмады")
            if target["role"] == "admin" and new_role != "admin":
                admins = conn.execute("SELECT COUNT(*) FROM sys_users WHERE role = 'admin'").fetchone()[0]
                if admins <= 1:
                    raise bad("role", "Жүйеде кемінде бір әкімші қалуы керек")
            conn.execute("UPDATE sys_users SET role = ? WHERE id = ?", (new_role, target_id))
            write_audit(conn, user["id"], user["full_name"], "user_role", target["full_name"], f"{target['role']} → {new_role}")
            conn.commit()
            return ok({"ok": True, "id": target_id, "role": new_role})

        if route == "GET /api/sys/audit":
            if not user or user["role"] != "admin":
                raise HttpError(403, "forbidden", "Тек әкімшіге рұқсат етілген")
            try:
                limit = min(500, max(1, int(q("limit", "200"))))
            except ValueError:
                limit = 200
            rows = conn.execute(
                "SELECT id, actor_id, actor_name, action, target, details, created_at FROM sys_audit ORDER BY id DESC LIMIT ?",
                (limit,),
            ).fetchall()
            return ok({"entries": [dict(r) for r in rows]})

        # ----- districts / compare -----
        if route == "GET /api/sys/districts":
            counts = conn.execute("SELECT district, category, COUNT(*) AS c FROM city_objects GROUP BY district, category").fetchall()
            out = []
            for r in conn.execute("SELECT * FROM sys_districts ORDER BY name_kk"):
                d = dict(r)
                d["objects"] = {c["category"]: c["c"] for c in counts if c["district"] == r["id"]}
                out.append(d)
            return ok({"districts": out})

        if route == "POST /api/sys/compare":
            base = [dict(r) for r in conn.execute("SELECT * FROM sys_districts")]
            selected = [s for s in (body.get("selected") or []) if s in DISTRICT_IDS] or DISTRICT_IDS
            if len(selected) < 2:
                raise bad("selected", "Кемінде екі аудан таңдаңыз")
            overrides = {str(x.get("id")): x for x in (body.get("districts") or []) if isinstance(x, dict)}
            rows = []
            for b in base:
                if b["id"] not in selected:
                    continue
                o = overrides.get(b["id"], {})

                def pick(c: str, b=b, o=o) -> float:
                    try:
                        v = float(o.get(c))
                        return v if v > 0 and math.isfinite(v) else b[c]
                    except (TypeError, ValueError):
                        return b[c]

                rows.append({"id": b["id"], "name": b["name_kk"], "nameRu": b["name_ru"], **{c: pick(c) for c in CRITERIA}})
            consistency = None
            method_name = "weighted" if body.get("method") == "weighted" else "ahp"
            if method_name == "weighted":
                raw = []
                for c in CRITERIA:
                    try:
                        raw.append(max(0.0, float((body.get("weights") or {}).get(c) or 0)))
                    except (TypeError, ValueError):
                        raw.append(0.0)
                s = sum(raw)
                if s <= 0:
                    raise bad("weights", "Салмақтардың қосындысы 0-ден үлкен болуы керек")
                weights = {c: raw[i] / s for i, c in enumerate(CRITERIA)}
            else:
                mtx = body.get("pairwise")
                try:
                    valid = len(mtx) == 4 and all(len(r) == 4 and all(float(v) > 0 for v in r) for r in mtx)
                except (TypeError, ValueError):
                    valid = False
                if not valid:
                    raise bad("pairwise", "Жұптық салыстыру матрицасы 4×4 болуы керек")
                a = ahp_weights([[float(v) for v in r] for r in mtx])
                weights = {c: a["weights"][i] for i, c in enumerate(CRITERIA)}
                consistency = {"lambdaMax": a["lambdaMax"], "ci": a["ci"], "cr": a["cr"], "ok": a["cr"] <= 0.1}
            ranking = score_alternatives(rows, weights)
            self.log(conn, uid, "compare", f"Салыстыру ({'салмақталған қосынды' if method_name == 'weighted' else 'AHP'}): {ranking[0]['name']}",
                     {"method": method_name, "weights": weights, "ranking": [{"id": r["id"], "score": r["score"]} for r in ranking]})
            return ok({"method": method_name, "weights": weights, "consistency": consistency, "ranking": ranking, "best": ranking[0]})

        # ----- AI -----
        if route == "POST /api/sys/ai/nearby":
            text = str(body.get("query") or "").strip()
            if len(text) < 2:
                raise bad("query", "Сұранысты енгізіңіз")
            ru = body.get("lang") == "ru"
            matched = [c for c, rx in CATEGORY_KEYWORDS if rx.search(text)]
            cats = matched or OBJECT_CATEGORIES
            ud = DISTRICT_BY_ID.get(u["district"], DISTRICT_BY_ID["yesil"])
            try:
                lat, lng = float(body.get("lat")), float(body.get("lng"))
                has_geo = bool(lat)
            except (TypeError, ValueError):
                has_geo = False
            origin = {"lat": lat, "lng": lng} if has_geo else {"lat": ud["lat"], "lng": ud["lng"]}
            objs = [dict(r) for r in conn.execute(f"SELECT * FROM city_objects WHERE category IN ({','.join('?' * len(cats))})", cats)]
            for o in objs:
                o["distanceKm"] = round(haversine_km(origin, o), 2)
                o["score"] = round(0.7 * (1 / (1 + o["distanceKm"])) + 0.3 * ((o["rating"] or 4.0) / 5), 3)  # бағасыз (OSM) — бейтарап 4.0  # жақындық 70% + рейтинг 30%
            objs = sorted(objs, key=lambda o: -o["score"])[:5]
            cat_text = ", ".join(CATEGORY_NAMES[c][1 if ru else 0] for c in matched)
            explanation = [
                (f"Категория определена по ключевым словам: {cat_text}." if matched else "Категория не найдена — показаны все категории.") if ru
                else (f"Санат кілт сөздер бойынша анықталды: {cat_text}." if matched else "Санат табылмады — барлық санат көрсетілді."),
                (f"Точка отсчёта: {'ваша геопозиция' if has_geo else 'центр района «' + ud['ru'] + '» из профиля'}.") if ru
                else (f"Бастапқы нүкте: {'сіздің геопозицияңыз' if has_geo else 'профильдегі «' + ud['kk'] + '» ауданының орталығы'}."),
                "Оценка = 70% близость (1/(1+км)) + 30% рейтинг/5." if ru else "Ұпай = 70% жақындық (1/(1+км)) + 30% рейтинг/5.",
            ]
            summary = ask_gemini(
                f"Сұраныс: {text}\nҰсынылған нысандар: " + "; ".join(f"{o['name']} ({o['distanceKm']} км, {o['rating']}★)" for o in objs),
                "Ты помощник городской системы QALA (Астана). Кратко (2-3 предложения) объясни жителю, какой объект из списка лучше выбрать и почему. Не придумывай объекты вне списка."
                if ru else "Сен QALA (Астана) қалалық жүйесінің көмекшісісің. Тізімнен қай нысанды таңдаған дұрыс екенін 2-3 сөйлеммен қазақша түсіндір. Тізімнен тыс нысан ойлап таппа.",
            )
            self.log(conn, uid, "ai", f"ЖИ: жақын нысандар — «{text}»", {"categories": cats, "top": [o["name"] for o in objs]})
            return ok({"query": text, "categories": cats, "origin": origin, "results": objs, "explanation": explanation, "summary": summary, "source": "rules+gemini" if summary else "rules"})

        if route == "GET /api/sys/ai/forecast":
            keys, series, unresolved = self._forecast_input(conn, 6)
            result = forecast_districts(series, unresolved)
            top = conn.execute(
                "SELECT district, category, COUNT(*) AS c FROM citizen_requests WHERE created_at >= date('now','-90 days') GROUP BY district, category ORDER BY c DESC"
            ).fetchall()
            for r in result:
                r["topCategory"] = next((t["category"] for t in top if t["district"] == r["district"]), None)
            self.log(conn, uid, "ai", "ЖИ: мәселелі аудандар болжамы", {"top": [r["district"] for r in result[:3]]})
            return ok({
                "months": keys, "districts": result, "method": "linear-regression + risk score",
                "limitations": [
                    "kk:Болжам тек жүйеге түскен өтініштерге негізделеді — тіркелмеген мәселелер ескерілмейді.|ru:Прогноз основан только на поданных в систему обращениях — незарегистрированные проблемы не учитываются.",
                    "kk:Сызықтық тренд маусымдық ауытқуларды (қыс/жаз) толық көрсетпейді.|ru:Линейный тренд не полностью отражает сезонность (зима/лето).",
                    "kk:Деректер аз болғанда (айына <5 өтініш) нәтиже тұрақсыз.|ru:При малом объёме данных (<5 обращений в месяц) результат неустойчив.",
                    "kk:Демо-деректер генерацияланған; нақты шешім қабылдау үшін ресми деректер қажет.|ru:Демо-данные сгенерированы; для реальных решений нужны официальные данные.",
                ],
            })

        if route == "GET /api/sys/ai/test":
            results = []
            for ds in AI_TEST_DATASETS:
                r = forecast_districts(ds["series"])
                results.append({
                    "id": ds["id"], "kk": ds["kk"], "ru": ds["ru"], "expectTop": ds["expectTop"], "predictedTop": r[0]["district"],
                    "pass": r[0]["district"] == ds["expectTop"],
                    "ranking": [{"district": x["district"], "forecast": x["forecast"], "risk": x["risk"], "level": x["level"]} for x in r],
                })
            return ok({"results": results, "passed": sum(1 for r in results if r["pass"]), "total": len(results)})

        # ----- history -----
        if route == "GET /api/sys/history":
            where, params = ["user_id = ?"], [uid]
            if q("kind") in HISTORY_KINDS:
                where.append("kind = ?")
                params.append(q("kind"))
            if q("q").strip():
                where.append("(title LIKE ? OR details LIKE ?)")
                params += [f"%{q('q').strip()}%"] * 2
            if re.fullmatch(r"\d{4}-\d{2}-\d{2}", q("from")):
                where.append("created_at >= ?")
                params.append(f"{q('from')} 00:00:00")
            if re.fullmatch(r"\d{4}-\d{2}-\d{2}", q("to")):
                where.append("created_at <= ?")
                params.append(f"{q('to')} 23:59:59")
            rows = conn.execute(f"SELECT * FROM action_history WHERE {' AND '.join(where)} ORDER BY created_at DESC, id DESC LIMIT 300", params).fetchall()
            return ok({"history": [dict(r) for r in rows]})
        if route == "POST /api/sys/history":
            if body.get("kind") not in ("search", "compare", "ai", "export") or not body.get("title"):
                raise bad("kind", "Қате тарих жазбасы")
            self.log(conn, uid, str(body["kind"]), str(body["title"]), body.get("details"))
            return ok({"ok": True}, 201)
        if route == "DELETE /api/sys/history":
            conn.execute("DELETE FROM action_history WHERE user_id = ?", (uid,))
            return ok({"ok": True})

        # ----- report e-mail -----
        if route == "GET /api/sys/smtp/status":
            _s = _smtp_settings()
            return ok({"configured": smtp_configured(), "host": _s["host"] or None, "from": os.environ.get("SMTP_FROM") or _s["user"] or None})
        if route == "POST /api/sys/report/email":
            to = str(body.get("to") or "").strip()
            filename = str(body.get("filename") or "")
            if not EMAIL_RE.match(to):
                raise bad("to", "Алушының поштасы қате")
            if not filename or not body.get("contentBase64"):
                raise bad("file", "Есеп файлы жоқ")
            if not re.fullmatch(r"[\w.\-() ]{1,120}\.(pdf|xlsx)", filename, re.I):
                raise bad("file", "Файл атауы қате")
            if not smtp_configured():
                raise HttpError(503, "smtp", "SMTP бапталмаған: .env файлында SMTP_HOST, SMTP_USER, SMTP_PASS орнатыңыз")
            try:
                data = base64.b64decode(str(body["contentBase64"]), validate=True)
            except ValueError as e:
                raise bad("file", "Есеп файлы бүлінген") from e
            try:
                send_mail(
                    to, str(body.get("subject") or "QALA есебі")[:200],
                    f"{str(body.get('message') or '')[:2000]}\n\n— {u['full_name']}, QALA Жүйе",
                    (filename, data, str(body.get("mime") or "application/octet-stream")),
                )
            except SmtpError as e:
                raise HttpError(502, "smtp", str(e)) from e
            self.log(conn, uid, "export", f"Есеп поштаға жіберілді: {to}", {"filename": filename})
            return ok({"ok": True})

        raise HttpError(404, "not_found", "Маршрут табылмады")

    # ---------- валидация ----------
    @staticmethod
    def _validate_object(body: dict) -> dict:
        name = str(body.get("name") or "").strip()
        category = str(body.get("category") or "")
        try:
            lat, lng = float(body.get("lat")), float(body.get("lng"))
        except (TypeError, ValueError):
            raise bad("lat", "Координаттар Астана шегінде болуы керек") from None
        rating_raw = body.get("rating")
        try:
            rating = 4.0 if rating_raw in (None, "") else float(rating_raw)
        except (TypeError, ValueError):
            rating = -1
        if len(name) < 2:
            raise bad("name", "Атауын енгізіңіз")
        if category not in OBJECT_CATEGORIES:
            raise bad("category", "Санатты таңдаңыз")
        if not (50.9 <= lat <= 51.35 and 71.1 <= lng <= 71.75):
            raise bad("lat", "Координаттар Астана шегінде болуы керек")
        if not 1 <= rating <= 5:
            raise bad("rating", "Рейтинг 1–5 аралығында")
        district = str(body.get("district") or "")
        return {
            "name": name, "category": category, "district": district if district in DISTRICT_IDS else nearest_district(lat, lng),
            "address": str(body.get("address") or "").strip(), "hours": str(body.get("hours") or "").strip(),
            "phone": str(body.get("phone") or "").strip(), "rating": round(rating, 1), "lat": lat, "lng": lng,
            "description": str(body.get("description") or "").strip(),
        }

    @staticmethod
    def _validate_request(body: dict) -> dict:
        category, district = str(body.get("category") or ""), str(body.get("district") or "")
        address, description = str(body.get("address") or "").strip(), str(body.get("description") or "").strip()
        if category not in REQUEST_CATEGORIES:
            raise bad("category", "Санатты таңдаңыз")
        if district not in DISTRICT_IDS:
            raise bad("district", "Ауданды таңдаңыз")
        if len(address) < 4:
            raise bad("address", "Мекенжайды енгізіңіз")
        if len(description) < 10:
            raise bad("description", "Сипаттама кемінде 10 таңба")
        if len(description) > 2000:
            raise bad("description", "Сипаттама тым ұзын (2000 таңбаға дейін)")

        def num(k: str) -> float | None:
            try:
                v = float(body.get(k))
                return v if v and math.isfinite(v) else None
            except (TypeError, ValueError):
                return None

        return {"category": category, "district": district, "address": address, "description": description, "lat": num("lat"), "lng": num("lng")}

    @staticmethod
    def _forecast_input(conn: sqlite3.Connection, months: int = 6):
        keys = month_keys(months + 1)[:months]  # ағымдағы толық емес айды есептемейміз
        since, until = f"{keys[0]}-01", f"{month_keys(1)[0]}-01"
        rows = conn.execute(
            "SELECT district, substr(created_at,1,7) AS month, COUNT(*) AS c FROM citizen_requests WHERE created_at >= ? AND created_at < ? GROUP BY district, month",
            (since, until),
        ).fetchall()
        counts = {(r["district"], r["month"]): r["c"] for r in rows}
        series = {d: [counts.get((d, k), 0) for k in keys] for d in DISTRICT_IDS}
        un = conn.execute(
            "SELECT district, AVG(CASE WHEN status IN ('review','in_progress') THEN 1.0 ELSE 0 END) AS share FROM citizen_requests WHERE created_at >= ? GROUP BY district",
            (since,),
        ).fetchall()
        return keys, series, {r["district"]: round(r["share"], 2) for r in un}
