"""Qala Pay — QALA қосымшасының оқу (тестілік) төлем шлюзі.

Нақты төлем шлюзінің (Freedom Pay, CloudPayments, Halyk ePay) жұмыс схемасын толық қайталайды:

  1. Тұрғын «Толтыру 5 000 ₸» басады → сервер төлем жасап, шлюздің төлем бетіне сілтеме береді.
  2. Төлем беті (/pay/checkout/<id>) карта деректерін қабылдайды. Карта нөмірі сақталмайды —
     тек маскасы (4400 •••• 0000).
  3. Шлюз нәтижені HMAC-SHA256 қолтаңбасы бар webhook арқылы хабарлайды (/api/pay/webhook).
  4. Сервер қолтаңбаны және соманы тексеріп, ақшаны кітапқа (pay_ledger) бір рет қана жазады.

Баланс бір санмен сақталмайды — ол әрқашан pay_ledger жазбаларының қосындысы.
Ішкі аударымдар (тұрғыннан тұрғынға) бір транзакцияда екі жазбамен (−/+) жүргізіледі.

Нақты шлюзге көшу: Gateway класының орнына сол интерфейсті іске асыратын класс
(мысалы, FreedomPayGateway) жазып, PAY_PROVIDER және кілттерді .env-ке қою жеткілікті.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import secrets
import sqlite3
from datetime import datetime, timezone
from typing import Any

MIN_AMOUNT = 100
MAX_AMOUNT = 500_000
CURRENCY = "KZT"
SIGNATURE_HEADER = "X-QalaPay-Signature"

PAY_SCHEMA = """
CREATE TABLE IF NOT EXISTS pay_settings (
  key TEXT PRIMARY KEY,
  value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS pay_payments (
  id TEXT PRIMARY KEY,
  user_id INTEGER NOT NULL REFERENCES sys_users(id) ON DELETE CASCADE,
  amount INTEGER NOT NULL CHECK (amount > 0),
  currency TEXT NOT NULL DEFAULT 'KZT',
  status TEXT NOT NULL DEFAULT 'created' CHECK (status IN ('created','paid','failed','canceled')),
  provider TEXT NOT NULL DEFAULT 'qalapay',
  description TEXT NOT NULL DEFAULT '',
  card_mask TEXT NOT NULL DEFAULT '',
  fail_reason TEXT NOT NULL DEFAULT '',
  created_at TEXT NOT NULL DEFAULT (datetime('now')),
  paid_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_pay_payments_user ON pay_payments(user_id, created_at);
CREATE TABLE IF NOT EXISTS pay_ledger (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  user_id INTEGER NOT NULL REFERENCES sys_users(id) ON DELETE CASCADE,
  amount INTEGER NOT NULL,
  kind TEXT NOT NULL CHECK (kind IN ('topup','transfer_in','transfer_out')),
  ref TEXT NOT NULL,
  counterparty_id INTEGER,
  note TEXT NOT NULL DEFAULT '',
  created_at TEXT NOT NULL DEFAULT (datetime('now')),
  UNIQUE (ref, kind)
);
CREATE INDEX IF NOT EXISTS idx_pay_ledger_user ON pay_ledger(user_id, created_at);
CREATE TABLE IF NOT EXISTS pay_events (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  payment_id TEXT NOT NULL,
  event TEXT NOT NULL,
  verified INTEGER NOT NULL,
  result TEXT NOT NULL,
  created_at TEXT NOT NULL DEFAULT (datetime('now'))
);
"""

# Тестілік карталар: нақты шлюздердегідей әр карта белгілі нәтиже береді
TEST_CARDS: dict[str, dict[str, str]] = {
    "4400430000000000": {"result": "success", "brand": "Visa", "label": "Успешная оплата"},
    "5555555555554444": {"result": "success", "brand": "Mastercard", "label": "Успешная оплата"},
    "4000000000000002": {"result": "card_declined", "brand": "Visa", "label": "Банк отклонил карту"},
    "4000000000009995": {"result": "insufficient_funds", "brand": "Visa", "label": "Недостаточно средств"},
    "4000000000000069": {"result": "expired_card", "brand": "Visa", "label": "Срок карты истёк"},
}
FAIL_MESSAGES = {
    "card_declined": "Банк отклонил карту",
    "insufficient_funds": "Недостаточно средств на карте",
    "expired_card": "Срок действия карты истёк",
    "not_test_card": "Это тестовый шлюз: используйте одну из тестовых карт",
    "bad_card": "Проверьте номер карты, срок и CVC",
}


class PayError(Exception):
    def __init__(self, status: int, error: str, message: str, field: str | None = None):
        super().__init__(message)
        self.status, self.error, self.message, self.field = status, error, message, field


def init_pay(conn: sqlite3.Connection) -> None:
    conn.executescript(PAY_SCHEMA)


def now_sql() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


# --------------------------------------------------------------------------- #
# Шлюз: қолтаңба және карта өңдеу
# --------------------------------------------------------------------------- #
class QalaPayGateway:
    """Тестілік шлюз. Нақты шлюз дәл осы әдістерді іске асырады."""

    name = "qalapay"

    def __init__(self, conn: sqlite3.Connection):
        self.secret = self._secret(conn)

    @staticmethod
    def _secret(conn: sqlite3.Connection) -> bytes:
        env = os.environ.get("QALA_PAY_SECRET", "").strip()
        if env:
            return env.encode()
        row = conn.execute("SELECT value FROM pay_settings WHERE key = 'webhook_secret'").fetchone()
        if row:
            return row[0].encode()
        value = secrets.token_hex(32)
        conn.execute("INSERT INTO pay_settings (key, value) VALUES ('webhook_secret', ?)", (value,))
        return value.encode()

    def checkout_url(self, payment_id: str) -> str:
        return f"/pay/checkout/{payment_id}"

    def sign(self, raw: bytes) -> str:
        return hmac.new(self.secret, raw, hashlib.sha256).hexdigest()

    def verify(self, raw: bytes, signature: str | None) -> bool:
        return bool(signature) and hmac.compare_digest(self.sign(raw), str(signature))

    @staticmethod
    def charge(number: str, exp: str, cvc: str) -> tuple[str, str]:
        """(нәтиже, карта маскасы) қайтарады. Карта деректері еш жерде сақталмайды."""
        digits = re.sub(r"\D", "", number or "")
        if not (13 <= len(digits) <= 19) or not re.fullmatch(r"\d{3,4}", cvc or "") or not _exp_valid(exp):
            return "bad_card", ""
        mask = f"{digits[:4]} •••• {digits[-4:]}"
        card = TEST_CARDS.get(digits)
        if not card:
            return "not_test_card", mask
        return card["result"], mask


def _exp_valid(exp: str) -> bool:
    m = re.fullmatch(r"\s*(\d{2})\s*/\s*(\d{2})\s*", exp or "")
    if not m:
        return False
    month, year = int(m.group(1)), 2000 + int(m.group(2))
    if not 1 <= month <= 12:
        return False
    now = datetime.now(timezone.utc)
    return (year, month) >= (now.year, now.month)


# --------------------------------------------------------------------------- #
# Баланс, төлемдер, webhook
# --------------------------------------------------------------------------- #
def balance(conn: sqlite3.Connection, user_id: int) -> int:
    return int(conn.execute("SELECT COALESCE(SUM(amount), 0) FROM pay_ledger WHERE user_id = ?", (user_id,)).fetchone()[0])


def parse_amount(value: Any) -> int:
    try:
        amount = int(str(value).replace(" ", ""))
    except (TypeError, ValueError):
        raise PayError(400, "bad_amount", "Укажите сумму числом", "amount") from None
    if amount < MIN_AMOUNT or amount > MAX_AMOUNT:
        raise PayError(400, "bad_amount", f"Сумма от {MIN_AMOUNT} до {MAX_AMOUNT:,} ₸".replace(",", " "), "amount")
    return amount


def create_topup(conn: sqlite3.Connection, user_id: int, amount: int) -> dict[str, Any]:
    gw = QalaPayGateway(conn)
    pid = f"pay_{secrets.token_hex(12)}"
    conn.execute(
        "INSERT INTO pay_payments (id, user_id, amount, currency, provider, description, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
        (pid, user_id, amount, CURRENCY, gw.name, f"Пополнение баланса QALA на {amount} ₸", now_sql()),
    )
    return {"payment": payment_row(conn, pid), "checkoutUrl": gw.checkout_url(pid)}


def payment_row(conn: sqlite3.Connection, pid: str) -> dict[str, Any] | None:
    row = conn.execute("SELECT * FROM pay_payments WHERE id = ?", (pid,)).fetchone()
    return dict(row) if row else None


def build_webhook(conn: sqlite3.Connection, payment: dict[str, Any], result: str, mask: str) -> tuple[bytes, str]:
    """Шлюз жіберетін хабарлама: денесі + қолтаңба."""
    event = {
        "event": "payment.succeeded" if result == "success" else "payment.failed",
        "payment_id": payment["id"],
        "amount": payment["amount"],
        "currency": payment["currency"],
        "card_mask": mask,
        "reason": "" if result == "success" else result,
        "ts": now_sql(),
    }
    raw = json.dumps(event, ensure_ascii=False, separators=(",", ":")).encode()
    return raw, QalaPayGateway(conn).sign(raw)


def process_webhook(conn: sqlite3.Connection, raw: bytes, signature: str | None) -> dict[str, Any]:
    """Шлюз хабарламасын өңдеу. Қайталанған хабарлама ақшаны екінші рет жазбайды."""
    gw = QalaPayGateway(conn)
    try:
        event = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise PayError(400, "bad_json", "Некорректное уведомление") from None
    pid = str(event.get("payment_id") or "")
    if not gw.verify(raw, signature):
        conn.execute("INSERT INTO pay_events (payment_id, event, verified, result) VALUES (?, ?, 0, 'bad_signature')", (pid, str(event.get("event"))))
        raise PayError(401, "bad_signature", "Неверная подпись уведомления")
    payment = payment_row(conn, pid)
    if not payment:
        raise PayError(404, "not_found", "Платёж не найден")
    if int(event.get("amount") or 0) != payment["amount"] or event.get("currency") != payment["currency"]:
        conn.execute("INSERT INTO pay_events (payment_id, event, verified, result) VALUES (?, ?, 1, 'amount_mismatch')", (pid, event.get("event")))
        raise PayError(409, "amount_mismatch", "Сумма в уведомлении не совпадает с платежом")

    result = "ignored"
    if event.get("event") == "payment.succeeded":
        cur = conn.execute(
            "INSERT OR IGNORE INTO pay_ledger (user_id, amount, kind, ref, note, created_at) VALUES (?, ?, 'topup', ?, ?, ?)",
            (payment["user_id"], payment["amount"], pid, str(event.get("card_mask") or ""), now_sql()),
        )
        if cur.rowcount:
            conn.execute(
                "UPDATE pay_payments SET status = 'paid', paid_at = ?, card_mask = ?, fail_reason = '' WHERE id = ?",
                (now_sql(), str(event.get("card_mask") or ""), pid),
            )
            result = "credited"
        else:
            result = "duplicate"
    elif event.get("event") == "payment.failed" and payment["status"] == "created":
        conn.execute(
            "UPDATE pay_payments SET status = 'failed', fail_reason = ?, card_mask = ? WHERE id = ?",
            (str(event.get("reason") or "failed"), str(event.get("card_mask") or ""), pid),
        )
        result = "failed"
    conn.execute("INSERT INTO pay_events (payment_id, event, verified, result) VALUES (?, ?, 1, ?)", (pid, str(event.get("event")), result))
    return {"ok": True, "result": result, "payment": payment_row(conn, pid)}


def checkout_submit(conn: sqlite3.Connection, pid: str, body: dict[str, Any]) -> dict[str, Any]:
    """Төлем бетінен келген форма: картаны «шлюз» тексереді, нәтижені webhook арқылы хабарлайды."""
    payment = payment_row(conn, pid)
    if not payment:
        raise PayError(404, "not_found", "Платёж не найден")
    if payment["status"] == "paid":
        return {"status": "paid", "payment": payment}
    if body.get("cancel"):
        if payment["status"] == "created":
            conn.execute("UPDATE pay_payments SET status = 'canceled' WHERE id = ?", (pid,))
        return {"status": "canceled", "payment": payment_row(conn, pid)}
    if payment["status"] != "created":
        raise PayError(409, "closed", "Платёж уже завершён — создайте новый")
    result, mask = QalaPayGateway.charge(str(body.get("number", "")), str(body.get("exp", "")), str(body.get("cvc", "")))
    if result in ("bad_card", "not_test_card"):
        # Шлюз мұндай картаны банкке жібермейді — төлем ашық қалады, қайта енгізуге болады
        raise PayError(400, result, FAIL_MESSAGES[result], "number")
    raw, sig = build_webhook(conn, payment, result, mask)
    out = process_webhook(conn, raw, sig)
    p = out["payment"]
    return {"status": p["status"], "payment": p, "message": "" if result == "success" else FAIL_MESSAGES.get(result, "Оплата не прошла")}


# --------------------------------------------------------------------------- #
# Ішкі аударымдар
# --------------------------------------------------------------------------- #
def _digits(s: str) -> str:
    d = re.sub(r"\D", "", s or "")
    if len(d) == 11 and d.startswith("8"):
        d = "7" + d[1:]
    return d


def find_recipient(conn: sqlite3.Connection, query: str) -> sqlite3.Row | None:
    q = (query or "").strip()
    if not q:
        return None
    if "@" in q:
        return conn.execute("SELECT * FROM sys_users WHERE email = ? COLLATE NOCASE", (q,)).fetchone()
    d = _digits(q)
    if len(d) < 10:
        return None
    for u in conn.execute("SELECT * FROM sys_users").fetchall():
        if _digits(u["phone"]) == d:
            return u
    return None


def masked_name(full_name: str) -> str:
    parts = (full_name or "").split()
    if not parts:
        return ""
    return parts[0] + (f" {parts[1][0]}." if len(parts) > 1 else "")


def transfer(conn: sqlite3.Connection, sender: sqlite3.Row, to: str, amount: int, note: str) -> dict[str, Any]:
    recipient = find_recipient(conn, to)
    if not recipient:
        raise PayError(404, "no_recipient", "Получатель не найден — проверьте почту или телефон", "to")
    if recipient["id"] == sender["id"]:
        raise PayError(400, "self_transfer", "Нельзя перевести самому себе", "to")
    if balance(conn, sender["id"]) < amount:
        raise PayError(409, "insufficient_balance", "Недостаточно средств на балансе QALA", "amount")
    ref = f"tr_{secrets.token_hex(10)}"
    ts = now_sql()
    note = (note or "").strip()[:140]
    conn.execute(
        "INSERT INTO pay_ledger (user_id, amount, kind, ref, counterparty_id, note, created_at) VALUES (?, ?, 'transfer_out', ?, ?, ?, ?)",
        (sender["id"], -amount, ref, recipient["id"], note, ts),
    )
    conn.execute(
        "INSERT INTO pay_ledger (user_id, amount, kind, ref, counterparty_id, note, created_at) VALUES (?, ?, 'transfer_in', ?, ?, ?, ?)",
        (recipient["id"], amount, ref, sender["id"], note, ts),
    )
    return {"ok": True, "ref": ref, "to": masked_name(recipient["full_name"]), "balance": balance(conn, sender["id"])}


# --------------------------------------------------------------------------- #
# API: /api/sys/pay/*
# --------------------------------------------------------------------------- #
def handle(conn: sqlite3.Connection, method: str, path: str, q: Any, body: dict[str, Any], user: sqlite3.Row) -> tuple[int, Any]:
    uid = user["id"]
    if method == "GET" and path == "/api/sys/pay/balance":
        ledger = conn.execute(
            "SELECT l.*, u.full_name AS counterparty FROM pay_ledger l LEFT JOIN sys_users u ON u.id = l.counterparty_id "
            "WHERE l.user_id = ? ORDER BY l.id DESC LIMIT 50",
            (uid,),
        ).fetchall()
        payments = conn.execute("SELECT * FROM pay_payments WHERE user_id = ? ORDER BY created_at DESC LIMIT 20", (uid,)).fetchall()
        return 200, {
            "balance": balance(conn, uid),
            "currency": CURRENCY,
            "ledger": [{**dict(r), "counterparty": masked_name(r["counterparty"] or "")} for r in ledger],
            "payments": [dict(p) for p in payments],
            "limits": {"min": MIN_AMOUNT, "max": MAX_AMOUNT},
            "testCards": [{"number": n, **v} for n, v in TEST_CARDS.items()],
        }
    if method == "POST" and path == "/api/sys/pay/topup":
        return 201, create_topup(conn, uid, parse_amount(body.get("amount")))
    m = re.fullmatch(r"/api/sys/pay/payments/(pay_[0-9a-f]+)", path)
    if method == "GET" and m:
        p = payment_row(conn, m.group(1))
        if not p or p["user_id"] != uid:
            raise PayError(404, "not_found", "Платёж не найден")
        return 200, {"payment": p, "balance": balance(conn, uid)}
    if method == "GET" and path == "/api/sys/pay/recipient":
        r = find_recipient(conn, q("q"))
        if not r or r["id"] == uid:
            raise PayError(404, "no_recipient", "Получатель не найден — проверьте почту или телефон", "to")
        return 200, {"name": masked_name(r["full_name"])}
    if method == "POST" and path == "/api/sys/pay/transfer":
        return 200, transfer(conn, user, str(body.get("to", "")), parse_amount(body.get("amount")), str(body.get("note", "")))
    raise PayError(404, "not_found", "Маршрут не найден")
