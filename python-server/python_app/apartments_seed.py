"""Qala Үй: нақты мекенжайлардағы ҮЛГІ хабарландырулар.

krisha.kz бұлттан/боттан қорғалған, сондықтан хабарландыруларды тікелей алу мүмкін емес.
Орнына: QalaKarta (OpenStreetMap) базасындағы Астананың нақты тұрғын үй мекенжайлары +
аудан бойынша шамамен алынған жалдау бағасы. Әр жазба source='QALA үлгі' белгісімен,
сипаттамасында бұл үлгі екені жазылған. Нақты ұсыныстар — krisha.kz сілтемесі арқылы.
"""
from __future__ import annotations

import json
import math
import random
from pathlib import Path
import re
from datetime import datetime, timedelta
from typing import Any, Callable

SOURCE = "QALA үлгі"
PER_DISTRICT = 12
# Айлық жалдау, мың ₸ (1 бөлмелі баға диапазоны) және аудан коэффициенті — шамамен, үлгі үшін
BASE_1ROOM = (170, 240)
DISTRICT_K = {"yesil": 1.25, "almaty": 1.0, "saryarka": 0.95, "baikonur": 1.05, "nura": 1.1, "sarayshyk": 0.9}
ROOM_K = {1: 1.0, 2: 1.45, 3: 1.95, 4: 2.5}
AREA = {1: (34, 46), 2: (52, 70), 3: (75, 98), 4: (105, 140)}
_STREET_OK = re.compile(r"(улица|проспект|көшесі|даңғылы|шоссе|бульвар)", re.I)


# ---------------------------------------------------------------------------
# НАҚТЫ хабарландырулар (QalaKarta / Qala Үй жиынтығы, kn.kz, 2026-11-13).
# Координаттар Бәйтеректен (51.1283, 71.4305) метрмен берілген (x — шығысқа,
# y — оңтүстікке) — QalaKarta-ның Projection класымен бірдей формула.
# ---------------------------------------------------------------------------
REAL_FILE = Path(__file__).resolve().parent / "assets" / "homes_seed.json"
LAT0, LON0 = 51.1283, 71.4305
M_PER_DEG_LAT = 111320.0
M_PER_DEG_LON = 111320.0 * math.cos(math.radians(LAT0))
DEAL_TYPE = {"rent": "Аренда", "daily": "Посуточно", "sale": "Продажа"}


def xy_to_latlon(x: float, y: float) -> tuple[float, float]:
    return LAT0 - y / M_PER_DEG_LAT, LON0 + x / M_PER_DEG_LON


def ensure_url_column(conn) -> None:
    cols = {r[1] for r in conn.execute("PRAGMA table_info(apartments)").fetchall()}
    if "url" not in cols:
        conn.execute("ALTER TABLE apartments ADD COLUMN url TEXT NOT NULL DEFAULT ''")


def seed_real_listings(conn, nearest_district: Callable[[float, float], str], district_names: dict[str, str]) -> int:
    """Нақты хабарландыруларды (бағасы, ауданы, қабаты, сілтемесі бар) бір рет жүктейді.
    Бұрынғы үлгі жазбаларды (қолмен қосылмағандарын) алып тастайды."""
    ensure_url_column(conn)
    if not REAL_FILE.exists():
        return -1
    if conn.execute("SELECT COUNT(*) FROM apartments WHERE id LIKE 'kn-%'").fetchone()[0]:
        return 0
    conn.execute("DELETE FROM apartments WHERE source = ? AND is_custom = 0", (SOURCE,))
    items = json.loads(REAL_FILE.read_text(encoding="utf-8"))
    rows = 0
    for h in items:
        deal = DEAL_TYPE.get(str(h.get("deal") or ""))
        price = int(h.get("price_num") or 0)
        if not deal or price <= 0:
            continue
        lat, lng = xy_to_latlon(float(h["x"]), float(h["y"]))
        if not (51.0 < lat < 51.3 and 71.2 < lng < 71.7):
            continue
        found = str(h.get("found") or "")
        added = f"{found[8:10]}.{found[5:7]}.{found[0:4]}" if len(found) == 10 else datetime.now().strftime("%d.%m.%Y")
        src = str(h.get("src") or "kn.kz")
        note = str(h.get("note") or "").strip()
        desc = f"Нақты хабарландыру ({src}, {found}). Толық ақпарат пен байланыс — түпнұсқа сілтемеде." + (f" {note}" if note else "")
        floor = str(h.get("floor") or "")
        conn.execute(
            "INSERT OR IGNORE INTO apartments (id, title, rent_type, rooms, area, floor, price, address, district, source, lat, lng, "
            "added_at, is_favorite, is_hidden, is_custom, description, url) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, 0, 0, ?, ?)",
            (
                "kn-" + str(h["id"]).removeprefix("kn"), str(h.get("title") or "Пәтер"), deal, int(h.get("rooms") or 1),
                float(h.get("area") or 0), (floor + " эт.") if floor and "эт" not in floor else floor, price,
                str(h.get("addr") or ""), district_names.get(nearest_district(lat, lng), ""), src, round(lat, 6), round(lng, 6),
                added, desc, str(h.get("url") or ""),
            ),
        )
        rows += 1
    conn.commit()
    return rows


def seed_apartments(conn, store_loader: Callable[[], dict[str, Any]], nearest_district: Callable[[float, float], str],
                    district_names: dict[str, str]) -> int:
    real = seed_real_listings(conn, nearest_district, district_names)
    if real >= 0:  # нақты жиынтық бар — үлгілер керек емес
        return real
    if conn.execute("SELECT COUNT(*) FROM apartments WHERE source = ?", (SOURCE,)).fetchone()[0]:
        return 0
    store = store_loader()
    rnd = random.Random(2026)
    by_d: dict[str, list[dict[str, Any]]] = {}
    for a in store.get("addresses", []):
        addr = str(a.get("address") or "")
        lat, lng = a.get("lat"), a.get("lng")
        if not (lat and lng and "," in addr and _STREET_OK.search(addr)):
            continue
        if not (51.0 < lat < 51.25 and 71.25 < lng < 71.65):
            continue
        by_d.setdefault(nearest_district(lat, lng), []).append(a)
    rows, today = 0, datetime.now()
    for did, pool in sorted(by_d.items()):
        rnd.shuffle(pool)
        for i, a in enumerate(pool[:PER_DISTRICT]):
            rooms = rnd.choices([1, 2, 3, 4], weights=[38, 36, 20, 6])[0]
            daily = i % 5 == 4
            area = round(rnd.uniform(*AREA[rooms]))
            total = rnd.choice([9, 10, 12, 14, 16, 18, 22])
            floor = f"{rnd.randint(2, total)}/{total} эт."
            k = DISTRICT_K.get(did, 1.0) * ROOM_K[rooms]
            if daily:
                price = int(round(rnd.uniform(11, 17) * (1 + (rooms - 1) * 0.35) * DISTRICT_K.get(did, 1.0)) * 1000)
            else:
                price = int(round(rnd.uniform(*BASE_1ROOM) * k / 5) * 5000)
            title = f"{rooms}-комн. квартира, {area} м², {floor}"
            conn.execute(
                "INSERT OR IGNORE INTO apartments (id, title, rent_type, rooms, area, floor, price, address, district, source, lat, lng, "
                "added_at, is_favorite, is_hidden, is_custom, description) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, 0, 0, ?)",
                (
                    f"apt-sample-{did}-{i}", title, "Посуточно" if daily else "Аренда", rooms, area, floor, price,
                    str(a["address"]), district_names.get(did, did), SOURCE, float(a["lat"]), float(a["lng"]),
                    (today - timedelta(days=rnd.randint(0, 20))).strftime("%d.%m.%Y"),
                    "Үлгі хабарландыру: мекенжай нақты (OpenStreetMap), бағасы — аудандағы шамамен деңгей. "
                    "Нақты ұсыныстар үшін «krisha.kz» батырмасын басыңыз.",
                ),
            )
            rows += 1
    conn.commit()
    return rows
