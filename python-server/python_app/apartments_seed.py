"""Qala Үй: нақты мекенжайлардағы ҮЛГІ хабарландырулар.

krisha.kz бұлттан/боттан қорғалған, сондықтан хабарландыруларды тікелей алу мүмкін емес.
Орнына: QalaKarta (OpenStreetMap) базасындағы Астананың нақты тұрғын үй мекенжайлары +
аудан бойынша шамамен алынған жалдау бағасы. Әр жазба source='QALA үлгі' белгісімен,
сипаттамасында бұл үлгі екені жазылған. Нақты ұсыныстар — krisha.kz сілтемесі арқылы.
"""
from __future__ import annotations

import random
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


def seed_apartments(conn, store_loader: Callable[[], dict[str, Any]], nearest_district: Callable[[float, float], str],
                    district_names: dict[str, str]) -> int:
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
