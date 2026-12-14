"""Qala Avtobys — Астана аялдамалары (OpenStreetMap) және «қалай жетуге болады».

Деректер: DATA_DIR/astana_layers.json → busStops (OSM, ODbL). Астана бағыттарының
ашық тізімі жоқ (OSM-да route relation жоқ, cts.gov.kz бос), сондықтан нақты
автобус нөмірлерін Яндекс/2ГИС сілтемесі арқылы ұсынамыз.
"""
from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Any

GENERIC_NAMES = {"остановка", "аялдама", "bus stop", ""}
WALK_M_PER_MIN = 75.0  # ~4.5 км/сағ
BUS_M_PER_MIN = 300.0  # ~18 км/сағ қала ішінде, аялдамалармен
ROAD_FACTOR = 1.35  # түзу сызықтан жол ұзындығына
WAIT_MIN = 7

_stops: list[dict[str, Any]] = []


def init(data_dir: Path | str, stops: list[dict[str, Any]] | None = None) -> None:
    """Аялдамаларды жүктеу. Тесттер үшін stops тікелей берілуі мүмкін."""
    global _stops
    if stops is None:
        p = Path(data_dir) / "astana_layers.json"
        try:
            stops = json.loads(p.read_text(encoding="utf-8")).get("busStops") or []
        except Exception:
            stops = []
    out = []
    for s in stops:
        try:
            lat, lng = float(s["lat"]), float(s["lng"])
        except Exception:
            continue
        name = str(s.get("name") or "").strip()
        out.append({
            "id": str(s.get("id") or f"bs-{lat:.5f}-{lng:.5f}"),
            "name": name or "Остановка",
            "nameKk": str(s.get("nameKk") or "").strip(),
            "named": name.lower() not in GENERIC_NAMES,
            "routes": str(s.get("routes") or "").strip(),
            "lat": lat,
            "lng": lng,
        })
    _stops = out


def count() -> int:
    return len(_stops)


def haversine_m(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    r = 6371000.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lng2 - lng1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(a))


def _public(s: dict[str, Any], lat: float | None = None, lng: float | None = None) -> dict[str, Any]:
    d = {k: s[k] for k in ("id", "name", "nameKk", "named", "routes", "lat", "lng")}
    if lat is not None and lng is not None:
        m = haversine_m(lat, lng, s["lat"], s["lng"])
        d["distanceM"] = round(m)
        d["walkMin"] = max(1, round(m * 1.2 / WALK_M_PER_MIN))
    return d


def near(lat: float, lng: float, limit: int = 8, radius_m: float = 1500.0) -> list[dict[str, Any]]:
    """Ең жақын аялдамалар. Атауы бар аялдамалар тең қашықтықта алдымен шығады."""
    limit = max(1, min(int(limit), 30))
    scored = []
    for s in _stops:
        m = haversine_m(lat, lng, s["lat"], s["lng"])
        if m <= radius_m:
            scored.append((m + (0 if s["named"] else 60), s))
    scored.sort(key=lambda x: x[0])
    return [_public(s, lat, lng) for _, s in scored[:limit]]


def search(q: str, limit: int = 20, lat: float | None = None, lng: float | None = None) -> list[dict[str, Any]]:
    """Атауы бойынша іздеу; бір атаулы аялдамалар (екі жағы) біріктіріледі."""
    q = (q or "").strip().lower()
    if len(q) < 2:
        return []
    groups: dict[str, list[dict[str, Any]]] = {}
    for s in _stops:
        if not s["named"]:
            continue
        if q in s["name"].lower() or q in s["nameKk"].lower():
            groups.setdefault(s["name"].lower(), []).append(s)
    res = []
    for items in groups.values():
        first = items[0]
        if lat is not None and lng is not None:
            first = min(items, key=lambda s: haversine_m(lat, lng, s["lat"], s["lng"]))
        d = _public(first, lat, lng)
        d["platforms"] = len(items)
        d["startsWith"] = first["name"].lower().startswith(q) or first["nameKk"].lower().startswith(q)
        res.append(d)
    res.sort(key=lambda d: (not d["startsWith"], d.get("distanceM", 0), d["name"]))
    for d in res:
        d.pop("startsWith", None)
    return res[: max(1, min(int(limit), 50))]


def links(a_lat: float, a_lng: float, b_lat: float, b_lng: float) -> dict[str, str]:
    return {
        "yandex": f"https://yandex.kz/maps/163/astana/?rtext={a_lat:.6f}%2C{a_lng:.6f}~{b_lat:.6f}%2C{b_lng:.6f}&rtt=mt",
        "twoGis": f"https://2gis.kz/astana/directions/tab/bus/points/{a_lng:.6f}%2C{a_lat:.6f}%7C{b_lng:.6f}%2C{b_lat:.6f}",
    }


def plan(a_lat: float, a_lng: float, b_lat: float, b_lng: float) -> dict[str, Any]:
    """Қалай жетуге болады: жақын аялдамалар, жаяу жүру және шамамен уақыт."""
    direct = haversine_m(a_lat, a_lng, b_lat, b_lng)
    walk_all = max(1, round(direct * ROAD_FACTOR / WALK_M_PER_MIN))
    from_stops = near(a_lat, a_lng, 3, 1200)
    to_stops = near(b_lat, b_lng, 3, 1200)
    res: dict[str, Any] = {
        "directM": round(direct),
        "walkOnlyMin": walk_all,
        "fromStops": from_stops,
        "toStops": to_stops,
        "links": links(a_lat, a_lng, b_lat, b_lng),
        "recommend": "walk" if direct < 1100 else "bus",
        "estimate": None,
    }
    if from_stops and to_stops:
        fs, ts = from_stops[0], to_stops[0]
        ride_m = haversine_m(fs["lat"], fs["lng"], ts["lat"], ts["lng"]) * ROAD_FACTOR
        ride = max(2, round(ride_m / BUS_M_PER_MIN))
        total = fs["walkMin"] + WAIT_MIN + ride + ts["walkMin"]
        res["estimate"] = {
            "walkToStopMin": fs["walkMin"],
            "waitMin": WAIT_MIN,
            "rideMin": ride,
            "walkFromStopMin": ts["walkMin"],
            "totalMin": total,
        }
        if total >= walk_all:
            res["recommend"] = "walk"
    elif direct >= 1100:
        res["recommend"] = "taxi"
    return res
