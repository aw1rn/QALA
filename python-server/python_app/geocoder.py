"""Офлайн-геокодер Астаны: адрес → точка на карте и точка → ближайший адрес.

Источник — данные QalaKarta (OpenStreetMap, ~35 тыс. адресов зданий Астаны), без интернета.
Понимает русское и казахское написание улиц:
  «ул. Кенесары 81», «Кенесары көшесі, 81», «пр. Туран 24», «Тұран даңғылы 24», «Мангилик Ел 55».
"""
from __future__ import annotations

import math
import re
import threading
from collections import defaultdict
from typing import Any, Callable

# Казахские буквы → русские аналоги (для сравнения написаний)
KK_TO_RU = str.maketrans({"ә": "а", "ғ": "г", "қ": "к", "ң": "н", "ө": "о", "ұ": "у", "ү": "у", "һ": "х", "і": "и", "ё": "е"})

# Тип улицы: (слова, подпись по-русски)
STREET_TYPES: list[tuple[tuple[str, ...], str]] = [
    (("даңғылы", "даңғыл", "проспект", "пр-т", "пр", "просп"), "проспект"),
    (("тұйық", "тупик", "переулок", "пер"), "переулок"),
    (("тасжолы", "шоссе", "трасса"), "шоссе"),
    (("бульвары", "бульвар", "желек", "жолы", "бул", "б-р"), "бульвар"),
    (("алаңы", "площадь", "пл"), "площадь"),
    (("көшесі", "көше", "улица", "ул"), "улица"),
    (("шағын", "ауданы", "мкр", "микрорайон", "мкрн"), "мкр"),
]
GENERIC = {w for words, _ in STREET_TYPES for w in words} | {"г", "город", "астана", "қаласы", "қ", "дом", "үй", "д"}
GENERIC_NORM = {w.translate(KK_TO_RU) for w in GENERIC}


def _stem(word: str) -> str:
    # «Абая» и «Абай», «Кенесары» и «Кенесар» сводим к одной основе
    if len(word) >= 4 and word[-1] in "аяыийьео":
        return word[:-1]
    return word


def norm_street(text: str) -> str:
    t = (text or "").lower().translate(KK_TO_RU)
    t = re.sub(r"[«»\"'.,()№#]", " ", t)
    words = [w for w in re.split(r"[\s-]+", t) if w and w not in GENERIC_NORM and not w.isdigit()]
    return " ".join(_stem(w) for w in words)


def norm_house(text: str) -> str:
    return re.sub(r"\s+", "", (text or "").lower())


def _house_num(h: str) -> int:
    m = re.match(r"\d+", h or "")
    return int(m.group(0)) if m else -1


def _km(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    p1, p2 = math.radians(lat1), math.radians(lat2)
    a = math.sin((p2 - p1) / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(math.radians(lng2 - lng1) / 2) ** 2
    return 12742 * math.asin(math.sqrt(a))


class Geocoder:
    CELL = 0.002  # ~200 м ячейка сетки для обратного поиска

    def __init__(self, addresses: list[dict[str, Any]], places: list[dict[str, Any]]):
        self.streets: dict[str, dict[str, Any]] = {}
        self.grid: dict[tuple[int, int], list[tuple[float, float, str]]] = defaultdict(list)
        self.places = places
        for a in addresses:
            addr = a.get("address") or ""
            if "," not in addr:
                continue
            street, house = addr.rsplit(",", 1)
            key = norm_street(street)
            if not key:
                continue
            rec = self.streets.setdefault(key, {"name": street.strip(), "houses": {}, "lat": 0.0, "lng": 0.0, "n": 0})
            h = norm_house(house.strip())
            if h and h not in rec["houses"]:
                rec["houses"][h] = (a["lat"], a["lng"], house.strip())
                rec["lat"] += a["lat"]
                rec["lng"] += a["lng"]
                rec["n"] += 1
                self.grid[(int(a["lat"] / self.CELL), int(a["lng"] / self.CELL))].append((a["lat"], a["lng"], f"{street.strip()}, {house.strip()}"))
        for rec in self.streets.values():
            if rec["n"]:
                rec["lat"] /= rec["n"]
                rec["lng"] /= rec["n"]

    # ----- адрес → точка -----
    def search(self, query: str, limit: int = 6) -> list[dict[str, Any]]:
        q = (query or "").strip()
        if len(q) < 2:
            return []
        m = re.match(r"^(.*?)[\s,]+(?:д\.?\s*|үй\s*)?(\d+[а-яa-zәғқңөұүһі]?(?:\s*/\s*\d+)?)\s*$", q, re.I)
        street_q, house_q = (m.group(1), m.group(2)) if m else (q, "")
        key = norm_street(street_q)
        results: list[dict[str, Any]] = []
        if key:
            scored = []
            for skey, rec in self.streets.items():
                if skey == key:
                    s = 3.0
                elif skey.startswith(key) or f" {key}" in f" {skey}":
                    s = 2.0
                elif key in skey:
                    s = 1.2
                else:
                    continue
                scored.append((s + min(rec["n"], 200) / 1000, skey, rec))
            scored.sort(key=lambda x: x[0], reverse=True)
            for s, _skey, rec in scored[:limit]:
                if house_q:
                    h = norm_house(house_q)
                    hit = rec["houses"].get(h)
                    if hit:
                        results.append({"label": f"{rec['name']}, {hit[2]}", "lat": hit[0], "lng": hit[1], "precision": "house", "score": s + 1})
                        continue
                    # ближайший номер дома на этой улице
                    want = _house_num(h)
                    near = min(rec["houses"].values(), key=lambda v: abs(_house_num(v[2]) - want)) if rec["houses"] else None
                    if near and want >= 0:
                        results.append({"label": f"{rec['name']}, {near[2]}", "lat": near[0], "lng": near[1], "precision": "near_house", "score": s + 0.5})
                        continue
                results.append({"label": rec["name"], "lat": rec["lat"], "lng": rec["lng"], "precision": "street", "score": s})
        # ориентиры: Хан Шатыр, Байтерек, ТРЦ…
        ql = q.lower().translate(KK_TO_RU)
        if len(ql) >= 3 and not house_q:
            for p in self.places:
                name = (p.get("name") or "")
                if ql in name.lower().translate(KK_TO_RU):
                    results.append({"label": name, "lat": p["lat"], "lng": p["lng"], "precision": "place", "score": 2.5})
                    if len(results) >= limit * 2:
                        break
        results.sort(key=lambda r: r["score"], reverse=True)
        seen, out = set(), []
        for r in results:
            k = (r["label"], round(r["lat"], 4))
            if k in seen:
                continue
            seen.add(k)
            out.append({kk: v for kk, v in r.items() if kk != "score"})
            if len(out) >= limit:
                break
        return out

    # ----- точка → ближайший адрес -----
    def reverse(self, lat: float, lng: float, max_km: float = 0.2) -> dict[str, Any] | None:
        ci, cj = int(lat / self.CELL), int(lng / self.CELL)
        best: tuple[float, tuple[float, float, str]] | None = None
        for di in (-1, 0, 1):
            for dj in (-1, 0, 1):
                for item in self.grid.get((ci + di, cj + dj), ()):
                    d = _km(lat, lng, item[0], item[1])
                    if best is None or d < best[0]:
                        best = (d, item)
        if not best or best[0] > max_km:
            return None
        return {"label": best[1][2], "lat": best[1][0], "lng": best[1][1], "distance_m": int(best[0] * 1000)}


_lock = threading.Lock()
_instance: Geocoder | None = None


def get_geocoder(load_store: Callable[[], dict[str, Any]]) -> Geocoder:
    global _instance
    with _lock:
        if _instance is None:
            store = load_store()
            places = [{"name": p.get("name", ""), "lat": p["lat"], "lng": p["lng"]} for p in store.get("places", []) if p.get("name")]
            # названные здания и организации (ТРЦ, школы, ЦОНы) тоже ищутся по названию
            places += [
                {"name": a["name"], "lat": a["lat"], "lng": a["lng"]}
                for a in store.get("addresses", [])
                if a.get("name") and a["name"] != a.get("address")
            ]
            _instance = Geocoder(store.get("addresses", []), places)
        return _instance
