"""QALA — «вау» функциялары: AI авто-санаттау, жылу картасы, аномалия дабылы,
QR-код, AI-чат, петиция агрегаты, өзгермейтін аудит журналы (hash-chain).

Таза стандартты кітапхана ғана — ешнәрсе орнатудың қажеті жоқ.
"""
from __future__ import annotations

import hashlib
import re
import sqlite3
from typing import Any

# ----------------------------------------------------------------------------
# 1) AI АВТО-САНАТТАУ — кілт сөздер + балл арқылы санат пен шұғылдықты анықтау
# ----------------------------------------------------------------------------
# Әр санатқа қазақша/орысша кілт сөздер (regex). Ең көп сәйкестік жеңеді.
APPEAL_KEYWORDS: list[tuple[str, re.Pattern[str]]] = [
    ("road",      re.compile(r"жол|асфальт|шұңқыр|ойық|бордюр|тротуар|переход|разметк|дорог|яма|люк|тксеру|покрыти", re.I)),
    ("light",     re.compile(r"жарық|шам|фонар|жарықтанд|освещен|лампа|тёмн|темно|не горит|жанбай", re.I)),
    ("garbage",   re.compile(r"қоқыс|қалдық|контейнер|мусор|свалк|помойк|отход|урна|уборк|тазалау|грязь", re.I)),
    ("water",     re.compile(r"\bсу\b|құбыр|труб|канализац|водопровод|прорыв|прорв|течь|течёт|потоп|затопи|наледь|вода|утечк", re.I)),
    ("heating",   re.compile(r"жылу|жылыту|батарея|радиатор|отоплен|тепло|холодн|замерз|салқын|котельн", re.I)),
    ("transport", re.compile(r"автобус|аялдама|көлік|маршрут|остановк|транспорт|расписан|интервал|кесте|павильон", re.I)),
]
# Шұғылдықты көтеретін сөздер (апат, қауіп, бала, т.б.)
URGENCY_WORDS = re.compile(
    r"апат|авари|қауіп|опасн|срочн|шұғыл|бала|реб[её]нок|детс|газ|прорыв|потоп|пожар|өрт|ток|электро|упал|құла|травм|оборв",
    re.I,
)


def classify_appeal(text: str) -> dict[str, Any]:
    """Мәтін бойынша санат + шұғылдықты болжау.

    Қайтарады: {category, category_confidence, urgency ('low'|'normal'|'high'),
                scores: {cat: n}}  — frontend формаға авто-толтыру үшін.
    """
    text = (text or "")[:4000]
    scores: dict[str, int] = {}
    for cat, rx in APPEAL_KEYWORDS:
        n = len(rx.findall(text))
        if n:
            scores[cat] = n
    if scores:
        best = max(scores, key=lambda k: scores[k])
        total = sum(scores.values())
        conf = round(scores[best] / total, 2)
    else:
        best, conf = "other", 0.0
    urg_hits = len(URGENCY_WORDS.findall(text))
    urgency = "high" if urg_hits >= 2 else ("normal" if urg_hits == 1 else "low")
    return {"category": best, "category_confidence": conf, "urgency": urgency, "scores": scores}


# ----------------------------------------------------------------------------
# 2) ЖЫЛУ КАРТАСЫ + 3) АУДАН «ДЕНСАУЛЫҚ ИНДЕКСІ»
# ----------------------------------------------------------------------------
def heatmap(conn: sqlite3.Connection, days: int = 90) -> dict[str, Any]:
    """Аудан × санат бойынша өтініш тығыздығы — картада дақтармен көрсетуге."""
    rows = conn.execute(
        "SELECT district, category, COUNT(*) AS n, "
        "SUM(CASE WHEN status='resolved' THEN 1 ELSE 0 END) AS solved, "
        "AVG(lat) AS lat, AVG(lng) AS lng "
        "FROM citizen_requests WHERE created_at >= datetime('now', ?) AND lat IS NOT NULL "
        "GROUP BY district, category",
        (f"-{days} days",),
    ).fetchall()
    cells = [
        {"district": r["district"], "category": r["category"], "count": r["n"],
         "solved": r["solved"], "lat": r["lat"], "lng": r["lng"]}
        for r in rows
    ]
    mx = max((c["count"] for c in cells), default=1)
    for c in cells:
        c["weight"] = round(c["count"] / mx, 3)  # 0..1 — дақтың қанықтығы
    return {"cells": cells, "max": mx, "days": days}


def district_health(conn: sqlite3.Connection, days: int = 180) -> list[dict[str, Any]]:
    """Әр ауданға «денсаулық индексі» (0–100): шешілу % мен жылдамдыққа негізделген."""
    rows = conn.execute(
        "SELECT district, COUNT(*) AS total, "
        "SUM(CASE WHEN status='resolved' THEN 1 ELSE 0 END) AS solved, "
        "AVG(CASE WHEN answered_at IS NOT NULL "
        "    THEN (julianday(answered_at)-julianday(created_at)) END) AS avg_days, "
        "SUM(CASE WHEN status NOT IN ('resolved','rejected') "
        "    AND deadline IS NOT NULL AND deadline < datetime('now') THEN 1 ELSE 0 END) AS overdue "
        "FROM citizen_requests WHERE created_at >= datetime('now', ?) GROUP BY district",
        (f"-{days} days",),
    ).fetchall()
    out = []
    for r in rows:
        total = r["total"] or 0
        if not total:
            continue
        solved_pct = (r["solved"] or 0) / total
        avg_days = r["avg_days"] or 0
        overdue_pct = (r["overdue"] or 0) / total
        # индекс: шешілу (60%) + жылдамдық (25%) + мерзімсақтау (15%)
        speed = max(0.0, 1 - (avg_days / 15)) if avg_days else 0.6
        index = round((solved_pct * 0.6 + speed * 0.25 + (1 - overdue_pct) * 0.15) * 100)
        out.append({
            "district": r["district"], "total": total, "solved": r["solved"] or 0,
            "solved_pct": round(solved_pct * 100), "avg_days": round(avg_days, 1),
            "overdue": r["overdue"] or 0, "index": index,
        })
    out.sort(key=lambda x: x["index"], reverse=True)
    return out


# ----------------------------------------------------------------------------
# 4) АНОМАЛИЯ ДАБЫЛЫ — бір аймақ/санатта кенет көп өтініш
# ----------------------------------------------------------------------------
def detect_anomalies(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    """Соңғы 24 сағаттағы аудан+санат көлемін алдыңғы 14 күннің орташасымен салыстыру.
    Орташадан 3 есе артса — аномалия (мыс. су құбыры жарылды)."""
    recent = conn.execute(
        "SELECT district, category, COUNT(*) AS n FROM citizen_requests "
        "WHERE created_at >= datetime('now','-1 day') GROUP BY district, category"
    ).fetchall()
    alerts = []
    for r in recent:
        base = conn.execute(
            "SELECT COUNT(*) AS n FROM citizen_requests "
            "WHERE district=? AND category=? AND created_at >= datetime('now','-15 day') "
            "AND created_at < datetime('now','-1 day')",
            (r["district"], r["category"]),
        ).fetchone()
        daily_avg = (base["n"] or 0) / 14.0
        if r["n"] >= 3 and r["n"] >= max(3, daily_avg * 3):
            alerts.append({
                "district": r["district"], "category": r["category"],
                "count_24h": r["n"], "daily_avg": round(daily_avg, 2),
                "ratio": round(r["n"] / daily_avg, 1) if daily_avg else None,
                "severity": "high" if r["n"] >= daily_avg * 5 or r["n"] >= 6 else "medium",
            })
    alerts.sort(key=lambda a: a["count_24h"], reverse=True)
    return alerts


# ----------------------------------------------------------------------------
# 5) AI-КӨМЕКШІ ЧАТ — азаматқа тиісті қызметті/қадамды ұсынады
# ----------------------------------------------------------------------------
CHAT_INTENTS: list[tuple[re.Pattern[str], dict[str, Any]]] = [
    (re.compile(r"\bсу\b|құбыр|труб|канализ|вода|течь|прорыв|прорв|водоснаб", re.I), {
        "category": "water",
        "answer_kk": "Сумен жабдықтау мәселесі бойынша «Астана су арнасы» жауапты. QALA арқылы «Су» санатымен өтініш беріңіз — апаттық жағдайда бригада 24 сағатта шығады.",
        "phone": "1109 / +7 (7172) 55-10-10",
    }),
    (re.compile(r"жарық|шам|фонар|освещ|электро|свет", re.I), {
        "category": "light",
        "answer_kk": "Көше жарығы «Астана жарық» мекемесінің құзыретінде. «Жарық» санатымен өтініш беріңіз, мекенжай мен бағаналар санын көрсетіңіз.",
        "phone": "109",
    }),
    (re.compile(r"қоқыс|мусор|свалк|контейнер|отход", re.I), {
        "category": "garbage",
        "answer_kk": "Қоқыс шығару мәселесін «Тазалық» операторы шешеді. «Қоқыс» санатымен өтініш беріп, фото тіркеңіз — тазалау кезекке қойылады.",
        "phone": "109",
    }),
    (re.compile(r"жол|шұңқыр|асфальт|дорог|яма|тротуар", re.I), {
        "category": "road",
        "answer_kk": "Жол ақауы бойынша «Астана жолдары» жауапты. «Жол» санатымен өтініш беріп, нақты нүктені картадан белгілеңіз.",
        "phone": "109",
    }),
    (re.compile(r"жылу|отоплен|батарея|тепло|холодн|салқын", re.I), {
        "category": "heating",
        "answer_kk": "Жылу бойынша «Астана жылу транзит» жауапты. «Жылу» санатымен өтініш беріңіз — пәтердегі температураны көрсетсеңіз, шұғыл қаралады.",
        "phone": "109",
    }),
    (re.compile(r"автобус|аялдама|транспорт|маршрут|остановк", re.I), {
        "category": "transport",
        "answer_kk": "Қоғамдық көлік мәселесін қалалық көлік басқармасы шешеді. «Көлік» санатымен өтініш беріңіз, бағдар нөмірі мен уақытын көрсетіңіз.",
        "phone": "109",
    }),
    (re.compile(r"пароль|кіру|войти|логин|парол", re.I), {
        "answer_kk": "QALA-ға email-код арқылы парольсіз кіре аласыз: кіру бетінде поштаңызды енгізіңіз, біз жіберген 6 таңбалы кодты теріңіз. Telegram арқылы да кіруге болады.",
    }),
    (re.compile(r"статус|қайда|тексер|проверить|где моё|узнать", re.I), {
        "answer_kk": "Өтінішіңіздің мәртебесін «Менің өтініштерім» бөлімінен немесе тіркеу нөмірі (QJ-…) бойынша картадан қадағалай аласыз. Мәртебе өзгергенде email/Telegram хабарлама келеді.",
    }),
]
CHAT_FALLBACK = {
    "answer_kk": "Мен — QALA-бот. Қала мәселесін (жол, жарық, су, қоқыс, жылу, көлік) сипаттаңыз — тиісті мекемені айтып, өтініш шаблонын дайындап беремін. Мысалы: «ауламда шам жанбайды».",
}


def chat_answer(text: str) -> dict[str, Any]:
    """Азаматтың сұрағына интентпен жауап: тиісті санат, кеңес, телефон."""
    text = (text or "")[:1000]
    for rx, data in CHAT_INTENTS:
        if rx.search(text):
            cls = classify_appeal(text)
            return {**data, "matched": True, "urgency": cls["urgency"]}
    return {**CHAT_FALLBACK, "matched": False}


# ----------------------------------------------------------------------------
# 9) ӨЗГЕРМЕЙТІН ЖУРНАЛ — hash-chain (блокчейн-тәрізді)
# ----------------------------------------------------------------------------
def audit_hash(prev_hash: str, actor_id: int | None, action: str, target: str, details: str, created_at: str) -> str:
    """Әр жазбаның хэшін алдыңғы хэшпен тізбектейміз — бұрмалау мүмкін емес."""
    payload = f"{prev_hash}|{actor_id or 0}|{action}|{target}|{details}|{created_at}"
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def verify_audit_chain(conn: sqlite3.Connection) -> dict[str, Any]:
    """Бүкіл тізбекті қайта есептеп, бұрмаланбағанын тексеру."""
    rows = conn.execute(
        "SELECT id, actor_id, action, target, details, created_at, prev_hash, hash "
        "FROM sys_ledger ORDER BY id ASC"
    ).fetchall()
    prev = "GENESIS"
    broken_at = None
    for r in rows:
        expect = audit_hash(prev, r["actor_id"], r["action"], r["target"], r["details"], r["created_at"])
        if r["hash"] != expect or (r["prev_hash"] or "GENESIS") != prev:
            broken_at = r["id"]
            break
        prev = r["hash"]
    return {"ok": broken_at is None, "count": len(rows),
            "broken_at": broken_at, "head": prev if rows else "GENESIS"}


# ----------------------------------------------------------------------------
# QR-КОД генераторы (таза Python): байт режимі, V1–5, ECC деңгейі L, маска 0.
#   URL ~100 таңбаға дейін сыяды — QR-код арқылы өтініш беруге жеткілікті.
# ----------------------------------------------------------------------------
# Галуа өрісі GF(256), примитив 0x11D
_EXP = [0] * 512
_LOG = [0] * 256
_x = 1
for _i in range(255):
    _EXP[_i] = _x
    _LOG[_x] = _i
    _x <<= 1
    if _x & 0x100:
        _x ^= 0x11D
for _i in range(255, 512):
    _EXP[_i] = _EXP[_i - 255]


def _gf_mul(a: int, b: int) -> int:
    if a == 0 or b == 0:
        return 0
    return _EXP[_LOG[a] + _LOG[b]]


def _rs_generator(n: int) -> list[int]:
    """Генератор көпмүшесі ∏(x + α^i), i=0..n-1. Монический, жоғары→төмен реті, ұзындығы n+1."""
    g = [1]
    for i in range(n):
        gx = g + [0]                                    # x·g
        ga = [0] + [_gf_mul(c, _EXP[i]) for c in g]     # α^i·g
        g = [gx[k] ^ ga[k] for k in range(len(gx))]
    return g


def _rs_ecc(data: list[int], n: int) -> list[int]:
    """RS қателік-түзету кодтық сөздері: (data·x^n) mod generator қалдығы."""
    gen = _rs_generator(n)                              # ұзындығы n+1, gen[0]=1
    res = list(data) + [0] * n
    for i in range(len(data)):
        coef = res[i]
        if coef:
            for j in range(n + 1):
                res[i + j] ^= _gf_mul(gen[j], coef)
    return res[len(data):]


# ECC L блок құрылымы: нұсқа -> (блоктағы ecc саны, [(блок саны, блоктағы data саны), ...])
_QR_L_BLOCKS = {
    1: (7, [(1, 19)]), 2: (10, [(1, 34)]), 3: (15, [(1, 55)]), 4: (20, [(1, 80)]),
    5: (26, [(1, 108)]), 6: (18, [(2, 68)]), 7: (20, [(2, 78)]), 8: (24, [(2, 97)]),
    9: (30, [(2, 116)]), 10: (18, [(2, 68), (2, 69)]), 11: (20, [(4, 81)]),
    12: (24, [(2, 92), (2, 93)]), 13: (26, [(4, 107)]),
}
_QR_MAX_V = max(_QR_L_BLOCKS)
# туралау үлгілерінің центрлері (V2+)
_ALIGN_POS = {
    1: [], 2: [6, 18], 3: [6, 22], 4: [6, 26], 5: [6, 30], 6: [6, 34], 7: [6, 22, 38],
    8: [6, 24, 42], 9: [6, 26, 46], 10: [6, 28, 50], 11: [6, 30, 54], 12: [6, 32, 58], 13: [6, 34, 62],
}
# format info биттері (ECC L=01, маска 0) — BCH(15,5) дайын мәні
_FORMAT_L0 = 0b111011111000100


def _data_codewords(v: int) -> int:
    return sum(n * d for n, d in _QR_L_BLOCKS[v][1])


def _cc_bits(v: int) -> int:
    """Байт-режимдегі ұзындық өрісінің биті: V1–9 → 8, V10+ → 16."""
    return 8 if v <= 9 else 16


def _capacity(v: int) -> int:
    return (_data_codewords(v) * 8 - 4 - _cc_bits(v)) // 8


def _pick_version(nbytes: int) -> int:
    for v in range(1, _QR_MAX_V + 1):
        if nbytes <= _capacity(v):
            return v
    raise ValueError(f"Мәтін тым ұзын (QR V{_QR_MAX_V} ECC-L > {_capacity(_QR_MAX_V)} байт)")


def _version_bits(v: int) -> int:
    """V7+ үшін 18-биттік нұсқа ақпараты: 6 бит нұсқа + BCH(18,6), генератор 0x1F25."""
    rem = v
    for _ in range(12):
        rem = (rem << 1) ^ ((rem >> 11) * 0x1F25)
    return (v << 12) | rem


def qr_matrix(text: str) -> list[list[int]]:
    """URL/мәтінді QR матрицасына айналдыру (V1–V13, ECC-L). Қайтарады: size×size (1=қара, 0=ақ)."""
    data = text.encode("utf-8")
    v = _pick_version(len(data))
    ecc_n, groups = _QR_L_BLOCKS[v]
    data_n = _data_codewords(v)
    size = 17 + 4 * v

    # --- деректер биттер тізбегі: режим(0100) + ұзындық + байттар ---
    bits: list[int] = [0, 1, 0, 0]
    cc = _cc_bits(v)
    for i in range(cc - 1, -1, -1):
        bits.append((len(data) >> i) & 1)
    for byte in data:
        for i in range(7, -1, -1):
            bits.append((byte >> i) & 1)
    # терминатор + байтқа туралау
    bits += [0] * min(4, data_n * 8 - len(bits))
    while len(bits) % 8:
        bits.append(0)
    codewords = [int("".join(str(b) for b in bits[i:i + 8]), 2) for i in range(0, len(bits), 8)]
    pad = [0xEC, 0x11]
    k = 0
    while len(codewords) < data_n:
        codewords.append(pad[k % 2])
        k += 1

    # --- блоктарға бөлу, әр блокқа RS, сосын бағаналап интерливтеу ---
    blocks: list[list[int]] = []
    pos = 0
    for count, dlen in groups:
        for _ in range(count):
            blocks.append(codewords[pos:pos + dlen])
            pos += dlen
    eccs = [_rs_ecc(b, ecc_n) for b in blocks]
    allcw: list[int] = []
    for i in range(max(len(b) for b in blocks)):
        for b in blocks:
            if i < len(b):
                allcw.append(b[i])
    for i in range(ecc_n):
        for e in eccs:
            allcw.append(e[i])

    # --- матрица дайындау ---
    m = [[None] * size for _ in range(size)]  # type: ignore
    reserved = [[False] * size for _ in range(size)]

    def put_finder(r0: int, c0: int) -> None:
        for dr in range(-1, 8):
            for dc in range(-1, 8):
                r, c = r0 + dr, c0 + dc
                if 0 <= r < size and 0 <= c < size:
                    inring = (0 <= dr <= 6 and dc in (0, 6)) or (0 <= dc <= 6 and dr in (0, 6))
                    incore = 2 <= dr <= 4 and 2 <= dc <= 4
                    m[r][c] = 1 if (inring or incore) else 0
                    reserved[r][c] = True

    put_finder(0, 0)
    put_finder(0, size - 7)
    put_finder(size - 7, 0)
    # timing patterns
    for i in range(size):
        if m[6][i] is None:
            m[6][i] = 1 if i % 2 == 0 else 0
            reserved[6][i] = True
        if m[i][6] is None:
            m[i][6] = 1 if i % 2 == 0 else 0
            reserved[i][6] = True
    # dark module
    m[size - 8][8] = 1
    reserved[size - 8][8] = True
    # туралау үлгілері (V2+): барлық центр жұптары, іздеу үлгілерімен қабаттасатындарынан басқа
    centers = _ALIGN_POS[v]
    last = len(centers) - 1
    for i, ar in enumerate(centers):
        for j, ac in enumerate(centers):
            if (i, j) in ((0, 0), (0, last), (last, 0)):
                continue
            for dr in range(-2, 3):
                for dc in range(-2, 3):
                    ring = max(abs(dr), abs(dc))
                    m[ar + dr][ac + dc] = 1 if ring != 1 else 0
                    reserved[ar + dr][ac + dc] = True
    # нұсқа ақпараты (V7+): 6×3 екі блок
    if v >= 7:
        vb = _version_bits(v)
        for i in range(18):
            bit = (vb >> i) & 1
            a, b = size - 11 + i % 3, i // 3
            m[a][b] = bit
            m[b][a] = bit
            reserved[a][b] = True
            reserved[b][a] = True
    # format info аймағын резервтеу
    for i in range(9):
        for (r, c) in [(8, i), (i, 8)]:
            if 0 <= r < size and 0 <= c < size:
                reserved[r][c] = True
    for i in range(8):
        reserved[8][size - 1 - i] = True
        reserved[size - 1 - i][8] = True

    # --- деректерді зигзагпен орналастыру + маска 0 ---
    bitstream = []
    for cw in allcw:
        for i in range(7, -1, -1):
            bitstream.append((cw >> i) & 1)
    idx = 0
    col = size - 1
    upward = True
    while col > 0:
        if col == 6:
            col -= 1
        rng = range(size - 1, -1, -1) if upward else range(size)
        for row in rng:
            for dc in (0, 1):
                c = col - dc
                if reserved[row][c] or m[row][c] is not None:
                    continue
                bit = bitstream[idx] if idx < len(bitstream) else 0
                idx += 1
                if (row + c) % 2 == 0:  # маска 0
                    bit ^= 1
                m[row][c] = bit
        col -= 2
        upward = not upward

    # --- format info жазу (ECC L, маска 0) ---
    fmt = _FORMAT_L0
    fbits = [(fmt >> i) & 1 for i in range(14, -1, -1)]
    # орналасу 1 (жоғарғы сол + таймингтер)
    coords1 = [(8, 0), (8, 1), (8, 2), (8, 3), (8, 4), (8, 5), (8, 7), (8, 8),
               (7, 8), (5, 8), (4, 8), (3, 8), (2, 8), (1, 8), (0, 8)]
    for bit, (r, c) in zip(fbits, coords1):
        m[r][c] = bit
    # орналасу 2 (айналық көшірме)
    coords2 = [(size - 1, 8), (size - 2, 8), (size - 3, 8), (size - 4, 8), (size - 5, 8),
               (size - 6, 8), (size - 7, 8), (8, size - 8), (8, size - 7), (8, size - 6),
               (8, size - 5), (8, size - 4), (8, size - 3), (8, size - 2), (8, size - 1)]
    for bit, (r, c) in zip(fbits, coords2):
        m[r][c] = bit

    return [[1 if m[r][c] else 0 for c in range(size)] for r in range(size)]


def qr_svg(text: str, scale: int = 10, quiet: int = 4) -> str:
    """QR-кодты SVG түрінде қайтару (кез келген браузерде көрсетіледі/басылады)."""
    mat = qr_matrix(text)
    n = len(mat)
    dim = (n + quiet * 2) * scale
    parts = [
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{dim}" height="{dim}" '
        f'viewBox="0 0 {dim} {dim}" shape-rendering="crispEdges">',
        f'<rect width="{dim}" height="{dim}" fill="#ffffff"/>',
    ]
    for r in range(n):
        for c in range(n):
            if mat[r][c]:
                x = (c + quiet) * scale
                y = (r + quiet) * scale
                parts.append(f'<rect x="{x}" y="{y}" width="{scale}" height="{scale}" fill="#0f172a"/>')
    parts.append("</svg>")
    return "".join(parts)
