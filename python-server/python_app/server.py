#!/usr/bin/env python3
"""
QALA — Полноценный Python-сервер (Python 3.10+, только стандартная библиотека).
Обслуживает собранный интерфейс (dist/), SQLite (data/qala.db),
Админку ТВ и M3U/M3U8, сбор бесплатных каналов Казахстана, HLS-прокси,
карту/погоду/маршруты Астаны, Qala AI и экспорт ZIP-архива.
"""

from __future__ import annotations

import sys
import traceback

# Render (и похожие хостинги) захватывают stdout процесса как лог; если вывод
# не построчно-буферизован (по умолчанию так и есть, когда stdout — не терминал),
# ошибки, напечатанные через print(), могут неделями лежать во внутреннем буфере
# Python и никогда не попасть в логи хостинга. На это ушло отдельное
# расследование: 500-ответ воспроизводился стабильно, а строки
# "[QALA] ... қатесі: ..." в логах Render не появлялись вообще.
try:
    sys.stdout.reconfigure(line_buffering=True)
    sys.stderr.reconfigure(line_buffering=True)
except Exception:  # noqa: BLE001 — старые Python без reconfigure
    pass

import gzip
import ipaddress
import json
import hashlib
import math
import mimetypes
import os
import re
import sqlite3
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from datetime import datetime, timedelta, timezone
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import BytesIO
from pathlib import Path
from typing import Any

# Windows .exe ішіндегі embeddable Python `._pth` режимінде скрипт қалтасын
# sys.path-қа автоматты ҚОСПАЙДЫ, сондықтан жергілікті модульдер (qala_system т.б.)
# табылмай, сервер іске қосылмай қалады. Қолмен қосамыз — бұл барлық ортада қауіпсіз.
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import apartments_seed
import qala_assistant
import geocoder
import kino_afisha
import live_feeds
import qala_pay
import qala_telegram
import qala_system
import qala_wily
import qala_music
import qala_avtobys
from qala_system import HttpError, QalaSystem, SystemDB

ROOT_DIR = Path(os.environ.get("QALA_ROOT_DIR") or Path(__file__).resolve().parent.parent)
DIST_DIR = ROOT_DIR / "dist"
DATA_DIR = Path(os.environ.get("QALA_DATA_DIR") or ROOT_DIR / "data")
DB_PATH = DATA_DIR / "qala.db"
PORT = int(os.environ.get("PORT", "3000"))

DATA_DIR.mkdir(parents=True, exist_ok=True)

ACCENT_PALETTE = [
    "#2563EB",
    "#DC2626",
    "#0EA5E9",
    "#E11D48",
    "#EA580C",
    "#0F766E",
    "#16A34A",
    "#7C3AED",
    "#4F46E5",
    "#0284C7",
]

ASTANA_CENTER = (51.1282, 71.4304)

ASTANA_PLACES_MIN = [
    ("Байтерек", 51.1283, 71.4305),
    ("Хан Шатыр", 51.1325, 71.4038),
    ("Мега Силк Вей", 51.0894, 71.4079),
    ("Нурлы Жол", 51.1112, 71.5295),
    ("Абу-Даби Плаза", 51.1208, 71.4281),
    ("Ботанический сад", 51.1066, 71.4163),
    ("Аэропорт Нурсултан Назарбаев", 51.0222, 71.4669),
    ("Паркинг Нуржол", 51.1292, 71.4342),
    ("Парковка Барыс Арена", 51.1088, 71.4005),
    ("Паркинг Достык", 51.1251, 71.4258),
    ("Остановка Дом Министерств", 51.1264, 71.4418),
    ("Остановка Astana Opera", 51.1342, 71.4112),
]

PY_EXTRA_POIS_SEED = [
    {"id": "poi-warm-1", "name": "Тёплая остановка «Байтерек»", "category": "warm_stop", "address": "ул. Динмухамеда Кунаева, 14 (у Нұржол)", "phone": "109", "website": "cts.gov.kz", "hours": "06:00 – 23:30", "lat": 51.1286, "lng": 71.4319},
    {"id": "poi-warm-2", "name": "Тёплая остановка «Хан Шатыр»", "category": "warm_stop", "address": "пр. Туран, 37", "phone": "109", "website": "cts.gov.kz", "hours": "06:00 – 23:30", "lat": 51.1329, "lng": 71.4048},
    {"id": "poi-ev-1", "name": "ЭЗС Qazaq Energy · Абу-Даби Плаза", "category": "ev", "address": "ул. Сыганак, 60/5", "phone": "+7 (7172) 55-12-00", "website": "qazaqenergy.kz", "hours": "24/7 · CCS2", "lat": 51.1204, "lng": 71.4274},
    {"id": "poi-cowork-1", "name": "Astana Hub Coworking & Wi-Fi", "category": "coworking", "address": "пр. Мәңгілік Ел, 55/8", "phone": "+7 (7172) 79-97-50", "website": "astanahub.com", "hours": "09:00 – 21:00", "lat": 51.0906, "lng": 71.4165},
    {"id": "poi-eco-1", "name": "Экопункт вторсырья «Taza Qala · Нұржол»", "category": "eco", "address": "ул. Туркестан, 12", "phone": "109", "website": "recycle.kz", "hours": "09:00 – 20:00", "lat": 51.1235, "lng": 71.4265},
    {"id": "poi-acc-1", "name": "Дворец Мира и Согласия (безбарьерная среда)", "category": "accessible", "address": "пр. Тәуелсіздік, 57", "phone": "+7 (7172) 74-47-44", "website": "astana-piramida.kz", "hours": "10:00 – 19:00", "lat": 51.1231, "lng": 71.4636},
]

_QK_STORE_CACHE: dict[str, Any] | None = None
_QK_STORE_LOCK = threading.Lock()
_QK_LAT0, _QK_LON0 = 51.1283, 71.4305
_QK_MLAT = 111320.0
_QK_MLON = 111320.0 * math.cos(math.radians(_QK_LAT0))
_QK_ROAD_CLS = {
    "motorway": 0, "motorway_link": 0, "trunk": 0, "trunk_link": 0,
    "primary": 1, "primary_link": 1,
    "secondary": 2, "secondary_link": 2, "tertiary": 2, "tertiary_link": 2,
    "residential": 3, "unclassified": 3, "living_street": 3, "road": 3,
    "service": 4, "busway": 4,
    "pedestrian": 5, "footway": 5, "path": 5, "steps": 5, "cycleway": 5, "track": 5,
}
_QK_SIGN_NAMES = {
    "L": "Светофор", "C": "Пешеходный переход", "J": "Остановка транспорта",
    "K": "Камера «Сергек»", "F": "Парковочный знак", "R": "Ж/Д переезд",
    "P": "Пост / Рубеж", "S": "Знак «Стоп» (2.5)", "G": "«Уступи дорогу» (2.4)",
    "V": "Контроль скорости", "H": "Ограничение скорости", "U": "Разворот",
    "Z": "Пешеходная зона", "Y": "Одностороннее движение", "M": "Дорожная камера",
    "T": "Развязка / Светофор", "B": "Остановочный карман", "Q": "Инфо-указатель",
    "E": "Въезд запрещён",
}


_QK_KK_RE = re.compile("[әғқңөұүһіӘҒҚҢӨҰҮҺІ]")


def _qk_bbox(pts: list[list[float]]) -> tuple[float, float, float, float]:
    lats = [p[0] for p in pts]
    lngs = [p[1] for p in pts]
    return (min(lats), min(lngs), max(lats), max(lngs))


_QK_EMPTY_STORE: dict[str, Any] = {
    "areas": [], "waterways": [], "roads": [], "buildings": [], "places": [],
    "signs": [], "addresses": [],
    "stats": {"totalElements": 0, "buildings": 0, "roads": 0, "places": 0, "signs": 0, "addresses": 0, "isReady": False},
}


def get_qalakarta_store() -> dict[str, Any]:
    """QalaKarta.zip хранит толық OSM үзіндісін (Астана) — оны JSON ретінде жүктеу
    және өңдеу жадыны ~450 МБ+ дейін алады (тексерілді). Render-дің тегін
    жоспарында (512 МБ) бұл жалғыз өзі жады жеткіліксіздігіне (OOM) және
    процестің үнемі қайта іске қосылуына әкеледі — сервердің БАРЛЫҚ қалған
    бөліктерін де тоқтатады. Сондықтан бұл ауыр жүктеу әдепкімен ӨШІРУЛІ:
    іске қосу үшін QALA_ENABLE_QALAKARTA=1 қойыңыз (көбірек жады бар хостта)."""
    global _QK_STORE_CACHE
    if _QK_STORE_CACHE is not None:
        return _QK_STORE_CACHE
    with _QK_STORE_LOCK:
        if _QK_STORE_CACHE is not None:
            return _QK_STORE_CACHE
        if os.environ.get("QALA_ENABLE_QALAKARTA") != "1":
            _QK_STORE_CACHE = _QK_EMPTY_STORE
            return _QK_STORE_CACHE
        zip_path = ROOT_DIR / "python_app" / "assets" / "QalaKarta.zip"
        areas: list[dict[str, Any]] = []
        waterways: list[dict[str, Any]] = []
        roads: list[dict[str, Any]] = []
        buildings: list[dict[str, Any]] = []
        places: list[dict[str, Any]] = []
        signs: list[dict[str, Any]] = []
        addresses: list[dict[str, Any]] = []
        total_elements = 0

        if zip_path.exists():
            with zipfile.ZipFile(zip_path) as zf:
                names = set(zf.namelist())
                if "QalaKarta/bundled/astana_full.json.gz" in names:
                    full = json.loads(gzip.decompress(zf.read("QalaKarta/bundled/astana_full.json.gz")).decode("utf-8"))
                    elements = full.get("elements") or []
                    total_elements = len(elements)
                    for el in elements:
                        tags = el.get("tags") or {}
                        eid = int(el.get("id") or 0)
                        etype = el.get("type")
                        if etype == "node" and isinstance(el.get("lat"), (int, float)) and isinstance(el.get("lon"), (int, float)):
                            street, house = tags.get("addr:street", ""), tags.get("addr:housenumber", "")
                            name = tags.get("name:ru") or tags.get("name") or tags.get("name:kk") or ""
                            addr = f"{street}, {house}" if (street and house) else tags.get("addr:full", "")
                            if addr or (name and any(k in tags for k in ("amenity", "shop", "office", "tourism", "healthcare"))):
                                addresses.append({"id": f"qkn-{eid}", "name": name or addr, "address": addr or "Астана", "category": tags.get("amenity") or tags.get("shop") or "address", "lat": float(el["lat"]), "lng": float(el["lon"])})
                            continue
                        geom = el.get("geometry") or []
                        if etype != "way" or len(geom) < 2:
                            continue
                        pts = [[round(float(g["lat"]), 6), round(float(g["lon"]), 6)] for g in geom]
                        bb = _qk_bbox(pts)
                        name = tags.get("name:ru") or tags.get("name") or tags.get("name:kk") or ""
                        # Қазақша атау: name:kk тегі немесе қазақ әріптері бар негізгі атау
                        nkk = tags.get("name:kk") or (tags.get("name", "") if _QK_KK_RE.search(tags.get("name", "")) else "")
                        if "building" in tags:
                            street, house = tags.get("addr:street", ""), tags.get("addr:housenumber", "")
                            addr = f"{street}, {house}" if (street and house) else tags.get("addr:full", "")
                            h_val = 9.6 if tags.get("building") in ("apartments", "residential", "yes") else 6.4
                            try:
                                if tags.get("height"):
                                    h_val = max(1.0, float(str(tags["height"]).replace("m", "").strip()))
                                elif tags.get("building:levels"):
                                    h_val = max(1.0, float(tags["building:levels"])) * 3.2
                            except ValueError:
                                pass
                            buildings.append({
                                "id": eid, "name": name, "nkk": nkk, "addr": addr, "height": h_val,
                                "levels": tags.get("building:levels"), "amenity": tags.get("amenity"),
                                "shop": tags.get("shop"), "hours": tags.get("opening_hours"),
                                "phone": tags.get("phone") or tags.get("contact:phone"), "website": tags.get("website"),
                                "pts": pts, "bbox": bb,
                            })
                            if addr or name:
                                addresses.append({
                                    "id": f"qkb-{eid}", "name": name or addr, "address": addr or "Астана",
                                    "category": tags.get("amenity") or tags.get("shop") or "building",
                                    "lat": (bb[0] + bb[2]) / 2, "lng": (bb[1] + bb[3]) / 2,
                                })
                        elif "highway" in tags and tags.get("area") != "yes":
                            cls = _QK_ROAD_CLS.get(tags["highway"], 3)
                            ow = tags.get("oneway", "")
                            oneway = 1 if (ow in ("yes", "1", "true") or tags.get("junction") == "roundabout") else (-1 if ow == "-1" else 0)
                            roads.append({"id": eid, "cls": cls, "oneway": oneway, "bridge": bool(tags.get("bridge") and tags.get("bridge") != "no"), "name": name, "nkk": nkk, "pts": pts, "bbox": bb})
                        elif tags.get("waterway") in ("river", "canal", "stream"):
                            waterways.append({"id": eid, "wide": tags["waterway"] in ("river", "canal"), "name": name, "nkk": nkk, "pts": pts, "bbox": bb})
                        elif len(pts) >= 3:
                            ak = None
                            ww = tags.get("waterway")
                            lu = tags.get("landuse")
                            ls = tags.get("leisure")
                            nat = tags.get("natural")
                            if nat == "water" or ww == "riverbank" or lu == "reservoir":
                                ak = "water"
                            elif ls in ("park", "garden") or lu in ("recreation_ground", "grass"):
                                ak = "park"
                            elif nat == "wood" or lu == "forest":
                                ak = "wood"
                            elif ls in ("pitch", "stadium", "sports_centre"):
                                ak = "sport"
                            elif lu == "industrial":
                                ak = "industrial"
                            elif lu == "residential":
                                ak = "residential"
                            elif tags.get("place") in ("suburb", "quarter") or tags.get("district"):
                                ak = "district"
                            if ak:
                                areas.append({"id": eid, "kind": ak, "name": name, "nkk": nkk, "pts": pts, "bbox": bb, "span": max(bb[2] - bb[0], bb[3] - bb[1])})

                if "QalaKarta/bundled/places_extra.json" in names:
                    px = json.loads(zf.read("QalaKarta/bundled/places_extra.json").decode("utf-8"))
                    for i, row in enumerate(px.get("p") or []):
                        if not isinstance(row, list) or len(row) < 3:
                            continue
                        try:
                            x, y = float(row[0]), float(row[1])
                        except (TypeError, ValueError):
                            continue
                        nm = str(row[2] or "").strip()
                        if not nm:
                            continue
                        places.append({
                            "id": f"qkp-{i}", "name": nm,
                            "cat": str(row[3] or "place").strip() or "place",
                            "addr": str(row[4] or "").strip() if len(row) > 4 else "",
                            "phone": str(row[5] or "").strip() if len(row) > 5 else "",
                            "website": str(row[6] or "").strip() if len(row) > 6 else "",
                            "hours": str(row[8] or "").strip() if len(row) > 8 else "",
                            "lat": round(_QK_LAT0 - y / _QK_MLAT, 6),
                            "lng": round(_QK_LON0 + x / _QK_MLON, 6),
                        })

                if "QalaKarta/bundled/signs.json" in names:
                    raw_signs = json.loads(zf.read("QalaKarta/bundled/signs.json").decode("utf-8"))
                    for i, row in enumerate(raw_signs):
                        if not isinstance(row, list) or len(row) < 3:
                            continue
                        code = str(row[0] or "").strip()
                        try:
                            x, y = float(row[1]), float(row[2])
                        except (TypeError, ValueError):
                            continue
                        extra = row[3] if len(row) > 3 else None
                        item: dict[str, Any] = {
                            "id": f"qks-{i}", "code": code,
                            "name": _QK_SIGN_NAMES.get(code, f"Знак ({code})"),
                            "lat": round(_QK_LAT0 - y / _QK_MLAT, 6),
                            "lng": round(_QK_LON0 + x / _QK_MLON, 6),
                        }
                        if isinstance(extra, (int, float)):
                            item["hits"] = int(extra)
                        elif isinstance(extra, str) and extra:
                            item["label"] = extra
                        signs.append(item)

        _QK_STORE_CACHE = {
            "areas": areas, "waterways": waterways, "roads": roads,
            "buildings": buildings, "places": places, "signs": signs, "addresses": addresses,
            "stats": {
                "totalElements": total_elements, "buildings": len(buildings),
                "roads": len(roads), "places": len(places), "signs": len(signs),
                "addresses": len(addresses), "isReady": bool(zip_path.exists()),
            },
        }
        return _QK_STORE_CACHE


def query_qalakarta_viewport(
    min_lat: float, max_lat: float, min_lng: float, max_lng: float,
    zoom: float, inc_b: bool = True, inc_s: bool = True, inc_p: bool = True,
) -> dict[str, Any]:
    store = get_qalakarta_store()
    areas_out = []
    min_span = 0.004 if zoom < 12 else (0.001 if zoom < 13.5 else 0.0)
    for a in store["areas"]:
        if a["kind"] == "residential" and zoom < 13:
            continue
        if a["span"] < min_span and a["kind"] != "water":
            continue
        bb = a["bbox"]
        if bb[2] >= min_lat and bb[0] <= max_lat and bb[3] >= min_lng and bb[1] <= max_lng:
            areas_out.append({"id": a["id"], "kind": a["kind"], "name": a["name"], "nkk": a.get("nkk", ""), "pts": a["pts"]})
            if len(areas_out) >= 1600:
                break

    waterways_out = []
    for w in store["waterways"]:
        if not w["wide"] and zoom < 13.2:
            continue
        bb = w["bbox"]
        if bb[2] >= min_lat and bb[0] <= max_lat and bb[3] >= min_lng and bb[1] <= max_lng:
            waterways_out.append({"id": w["id"], "wide": w["wide"], "name": w["name"], "nkk": w.get("nkk", ""), "pts": w["pts"]})

    max_cls = 2 if zoom < 12.2 else (3 if zoom < 13.6 else (4 if zoom < 14.5 else 5))
    roads_out = []
    for r in store["roads"]:
        if r["cls"] > max_cls:
            continue
        bb = r["bbox"]
        if bb[2] >= min_lat and bb[0] <= max_lat and bb[3] >= min_lng and bb[1] <= max_lng:
            roads_out.append({"id": r["id"], "cls": r["cls"], "oneway": r["oneway"], "bridge": r["bridge"], "name": r["name"], "nkk": r.get("nkk", ""), "pts": r["pts"]})
            if len(roads_out) >= 4200:
                break

    buildings_out = []
    if inc_b and zoom >= 14.0:
        for b in store["buildings"]:
            bb = b["bbox"]
            if bb[2] >= min_lat and bb[0] <= max_lat and bb[3] >= min_lng and bb[1] <= max_lng:
                buildings_out.append({k: b[k] for k in ("id", "name", "nkk", "addr", "height", "levels", "amenity", "shop", "hours", "phone", "website", "pts") if b.get(k) is not None})
                if len(buildings_out) >= 2200:
                    break

    places_out = []
    if inc_p and zoom >= 12.6:
        lim = 420 if zoom >= 14.5 else 180
        for p in store["places"]:
            if min_lat <= p["lat"] <= max_lat and min_lng <= p["lng"] <= max_lng:
                places_out.append(p)
                if len(places_out) >= lim:
                    break

    signs_out = []
    if inc_s and zoom >= 13.2:
        maj = zoom < 14.6
        lim = 600 if zoom >= 15.2 else 260
        for s in store["signs"]:
            if maj and s["code"] not in ("K", "L", "R", "P"):
                continue
            if min_lat <= s["lat"] <= max_lat and min_lng <= s["lng"] <= max_lng:
                signs_out.append(s)
                if len(signs_out) >= lim:
                    break

    return {
        "areas": areas_out, "waterways": waterways_out, "roads": roads_out,
        "buildings": buildings_out, "places": places_out, "signs": signs_out,
        "stats": store["stats"],
    }


def search_qalakarta(query: str, limit: int = 8) -> list[dict[str, Any]]:
    store = get_qalakarta_store()
    q = query.strip().lower()
    if len(q) < 2:
        return []
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for p in store["places"]:
        if q in p["name"].lower() or q in p["addr"].lower():
            k = f"{p['name'].lower()}|{p['lat']:.4f}|{p['lng']:.4f}"
            if k not in seen:
                seen.add(k)
                out.append({"id": p["id"], "name": p["name"], "address": p["addr"] or "Астана", "category": p["cat"], "lat": p["lat"], "lng": p["lng"]})
                if len(out) >= limit:
                    return out
    for a in store["addresses"]:
        if q in a["name"].lower() or q in a["address"].lower():
            k = f"{a['name'].lower()}|{a['lat']:.4f}|{a['lng']:.4f}"
            if k not in seen:
                seen.add(k)
                out.append(a)
                if len(out) >= limit:
                    return out
    return out


SEED_KZ_CHANNELS = [
    {
        "id": "qazaqstan",
        "name": "Qazaqstan HD",
        "category": "Национальный",
        "currentShow": "Прямой эфир · Главный канал страны",
        "nextShow": "Документальный цикл «Ұлы дала»",
        "accentColor": "#2563EB",
        "streamUrl": "https://qazaqstantv-stream.qazcdn.com/qazaqstantv/qazaqstantv/playlist.m3u8",
        "logoUrl": "https://i.imgur.com/oI8g396.png",
        "isRegional": False,
    },
    {
        "id": "abai-tv",
        "name": "Abai TV",
        "category": "Культура",
        "currentShow": "Классика казахской оперы и театра",
        "nextShow": "Диалоги о литературе и кино",
        "accentColor": "#DC2626",
        "streamUrl": "https://abaitv-stream.qazcdn.com/abaitv/abaitv/playlist.m3u8",
        "logoUrl": "https://i.imgur.com/Nw2R7Dq.png",
        "isRegional": False,
    },
    {
        "id": "jibek-joly",
        "name": "Jibek Joly HD",
        "category": "Информационный",
        "currentShow": "Прямой эфир: Городская среда",
        "nextShow": "Вечерняя аналитика",
        "accentColor": "#0EA5E9",
        "streamUrl": "https://stream.qazcdn.net/ex6r514/jjtv/playlist.m3u8",
        "logoUrl": "https://i.imgur.com/SqyXtgK.png",
        "isRegional": False,
    },
    {
        "id": "silk-way",
        "name": "Silk Way",
        "category": "Международный",
        "currentShow": "Central Asia Today · Прямой эфир",
        "nextShow": "Архитектура столицы",
        "accentColor": "#1E293B",
        "streamUrl": "https://hlspackager.akamaized.net/live/DB/SILKWAY/SILKWAY/SILKWAY.m3u8",
        "logoUrl": "https://i.imgur.com/SJNDksF.png",
        "isRegional": False,
    },
    {
        "id": "balapan",
        "name": "Балапан HD",
        "category": "Детский",
        "currentShow": "Умные сказки и анимация",
        "nextShow": "Весёлая математика",
        "accentColor": "#EA580C",
        "streamUrl": "https://balapantv-stream.qazcdn.com/balapantv/balapantv/playlist.m3u8",
        "logoUrl": "https://vote.rtrk.kz/img/balapan-logo.png",
        "isRegional": False,
    },
    {
        "id": "ktk",
        "name": "KTK HD",
        "category": "Развлекательный",
        "currentShow": "Вечерний выпуск событий",
        "nextShow": "Премьера недели",
        "accentColor": "#E11D48",
        "streamUrl": "https://wz-kt.ktk.kz/ktklive/smil:ktk-live.smil/playlist.m3u8",
        "logoUrl": "https://i.imgur.com/BurrNTo.png",
        "isRegional": False,
    },
    {
        "id": "qazsport",
        "name": "QazSport HD",
        "category": "Спорт",
        "currentShow": "Барыс Арена: Прямая трансляция",
        "nextShow": "Лёгкая атлетика и велоспорт",
        "accentColor": "#16A34A",
        "streamUrl": "https://qazsporttv-stream.qazcdn.com/qazsporttv/qazsporttv/playlist.m3u8",
        "logoUrl": "",
        "isRegional": False,
    },
    {
        "id": "silk-way-cinema",
        "name": "Silk Way Cinema",
        "category": "Кино",
        "currentShow": "Фестивальное кино Азии",
        "nextShow": "Ретроспектива 2000-х",
        "accentColor": "#6D28D9",
        "streamUrl": "https://stream.qazcdn.net/ex6r514/silkwaycinema/index.m3u8",
        "logoUrl": "",
        "isRegional": False,
    },
    {
        "id": "ulytau",
        "name": "Ulytau TV",
        "category": "Национальный",
        "currentShow": "Культурное наследие степи",
        "nextShow": "Документальные фильмы",
        "accentColor": "#7C3AED",
        "streamUrl": "https://ulytau.tv/hls/master.m3u8",
        "logoUrl": "",
        "isRegional": False,
    },
    {
        "id": "qazaqstan-intl",
        "name": "Qazaqstan International",
        "category": "Международный",
        "currentShow": "Новости и культура Казахстана",
        "nextShow": "Документальный проект",
        "accentColor": "#1D4ED8",
        "streamUrl": "https://stream8.cinerama.uz/1431/tracks-v1a1/mono.m3u8",
        "logoUrl": "https://cdn.qazaqstan.tv/qazaqstan.png",
        "isRegional": False,
    },
    {
        "id": "saryarqa",
        "name": "Saryarqa (Караганда)",
        "category": "Караганда",
        "currentShow": "Новости региона",
        "nextShow": "Промышленный фокус",
        "accentColor": "#4F46E5",
        "streamUrl": "https://stream.kaztrk.kz/regional/karagandytv/index.m3u8",
        "logoUrl": "",
        "isRegional": True,
    },
    {
        "id": "ertis",
        "name": "Ertis (Павлодар)",
        "category": "Павлодар",
        "currentShow": "Новости Прииртышья",
        "nextShow": "Вечерний эфир",
        "accentColor": "#0284C7",
        "streamUrl": "https://stream.kaztrk.kz/regional/pavlodartv/index.m3u8",
        "logoUrl": "",
        "isRegional": True,
    },
    {
        "id": "qyzyljar",
        "name": "Qyzyljar (Петропавловск)",
        "category": "СКО",
        "currentShow": "Северный Казахстан · Прямой эфир",
        "nextShow": "События дня",
        "accentColor": "#0EA5E9",
        "streamUrl": "https://stream.kaztrk.kz/regional/petropavltv/index.m3u8",
        "logoUrl": "",
        "isRegional": True,
    },
    {
        "id": "aqtobe",
        "name": "Aqtóbe TV",
        "category": "Актобе",
        "currentShow": "Региональный эфир · Актобе",
        "nextShow": "Итоги дня",
        "accentColor": "#0F766E",
        "streamUrl": "https://stream.kaztrk.kz/regional/aktobetv/index.m3u8",
        "logoUrl": "",
        "isRegional": True,
    },
    {
        "id": "rika-tv",
        "name": "Рика ТВ",
        "category": "Актобе",
        "currentShow": "Региональный эфир · Актобе",
        "nextShow": "Факт: новости города",
        "accentColor": "#0F766E",
        "streamUrl": "https://live-rikatv.cdnvideo.ru/rikatv/rikatv_tcode.sdp/playlist.m3u8",
        "logoUrl": "https://i.imgur.com/KJHWZ3B.png",
        "isRegional": True,
    },
    {
        "id": "qonaev-media",
        "name": "Qonaev Media",
        "category": "Алматинская обл.",
        "currentShow": "Региональный эфир",
        "nextShow": "Аналитика",
        "accentColor": "#F97316",
        "streamUrl": "https://s.qonaevtv.kz/live/qonaev/playlist.m3u8",
        "logoUrl": "",
        "isRegional": True,
    },
]

DB_LOCK = threading.Lock()


def get_db() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH, check_same_thread=False, timeout=10)
    conn.row_factory = sqlite3.Row
    # Сұраныс пайдаланушысы болса — жеке кестелер тек оның жазбаларын көрсетеді
    return qala_system.prepare_connection(conn)


def init_db() -> None:
    with DB_LOCK:
        conn = get_db()
        try:
            conn.executescript(
                """
                PRAGMA journal_mode = WAL;
                -- Qala Taxi / Food / Market модульдері алынып тасталды: ескі кестелерді тазалау
                DROP TABLE IF EXISTS market_items;
                DROP TABLE IF EXISTS food_orders;
                DROP TABLE IF EXISTS delivery_stops;

                CREATE TABLE IF NOT EXISTS profile (
                  id INTEGER PRIMARY KEY CHECK (id = 1),
                  name TEXT NOT NULL,
                  city TEXT NOT NULL,
                  address TEXT NOT NULL,
                  phone TEXT NOT NULL,
                  email TEXT NOT NULL,
                  avatar_initial TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS apartments (
                  id TEXT PRIMARY KEY,
                  title TEXT NOT NULL,
                  rent_type TEXT NOT NULL,
                  rooms INTEGER NOT NULL,
                  area REAL NOT NULL,
                  floor TEXT NOT NULL,
                  price INTEGER NOT NULL,
                  address TEXT NOT NULL,
                  district TEXT NOT NULL,
                  source TEXT NOT NULL,
                  lat REAL NOT NULL,
                  lng REAL NOT NULL,
                  added_at TEXT NOT NULL,
                  is_favorite INTEGER NOT NULL DEFAULT 0,
                  is_hidden INTEGER NOT NULL DEFAULT 0,
                  is_custom INTEGER NOT NULL DEFAULT 0,
                  description TEXT NOT NULL DEFAULT ''
                );

                CREATE TABLE IF NOT EXISTS wallet_transactions (
                  id TEXT PRIMARY KEY,
                  title TEXT NOT NULL,
                  category TEXT NOT NULL,
                  amount INTEGER NOT NULL,
                  created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS plans (
                  id TEXT PRIMARY KEY,
                  title TEXT NOT NULL,
                  date_label TEXT NOT NULL,
                  completed INTEGER NOT NULL DEFAULT 0,
                  created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS favorite_movies (
                  id TEXT PRIMARY KEY,
                  title TEXT NOT NULL,
                  year INTEGER NOT NULL DEFAULT 0,
                  genre TEXT NOT NULL DEFAULT 'Кино',
                  duration TEXT NOT NULL DEFAULT '',
                  rating TEXT NOT NULL DEFAULT '—',
                  director TEXT NOT NULL DEFAULT '',
                  description TEXT NOT NULL DEFAULT '',
                  poster_url TEXT NOT NULL DEFAULT '',
                  video_url TEXT NOT NULL,
                  source TEXT NOT NULL DEFAULT 'open-cinema',
                  added_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS tv_channels (
                  id TEXT PRIMARY KEY,
                  name TEXT NOT NULL,
                  category TEXT NOT NULL DEFAULT 'Общий',
                  current_show TEXT NOT NULL DEFAULT 'Прямой эфир',
                  next_show TEXT NOT NULL DEFAULT 'Программа передач',
                  accent_color TEXT NOT NULL DEFAULT '#2563EB',
                  stream_url TEXT NOT NULL,
                  logo_url TEXT NOT NULL DEFAULT '',
                  quality_auto TEXT NOT NULL DEFAULT '',
                  quality_720 TEXT NOT NULL DEFAULT '',
                  quality_1080 TEXT NOT NULL DEFAULT '',
                  is_regional INTEGER NOT NULL DEFAULT 0,
                  source_m3u TEXT NOT NULL DEFAULT '',
                  is_active INTEGER NOT NULL DEFAULT 1,
                  sort_order INTEGER NOT NULL DEFAULT 0,
                  created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS m3u_sources (
                  id TEXT PRIMARY KEY,
                  name TEXT NOT NULL,
                  url TEXT NOT NULL,
                  channel_count INTEGER NOT NULL DEFAULT 0,
                  last_synced_at TEXT NOT NULL,
                  created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS app_settings (
                  key TEXT PRIMARY KEY,
                  value TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS tv_favorites (
                  channel_id TEXT PRIMARY KEY,
                  added_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS tv_history (
                  channel_id TEXT PRIMARY KEY,
                  watched_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS reminders (
                  id TEXT PRIMARY KEY,
                  title TEXT NOT NULL,
                  remind_at TEXT NOT NULL,
                  category TEXT NOT NULL DEFAULT 'Город',
                  done INTEGER NOT NULL DEFAULT 0,
                  created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS cinema_booked_seats (
                  session_key TEXT NOT NULL,
                  seat_id TEXT NOT NULL,
                  ticket_type TEXT NOT NULL DEFAULT 'Взрослый',
                  booked_at TEXT NOT NULL,
                  PRIMARY KEY (session_key, seat_id)
                );

                CREATE TABLE IF NOT EXISTS map_bookmarks (
                  id TEXT PRIMARY KEY,
                  label TEXT NOT NULL,
                  kind TEXT NOT NULL DEFAULT 'favorite',
                  address TEXT NOT NULL,
                  lat REAL NOT NULL,
                  lng REAL NOT NULL,
                  created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS cinema_tickets (
                  id TEXT PRIMARY KEY,
                  session_key TEXT NOT NULL,
                  movie_title TEXT NOT NULL,
                  cinema_name TEXT NOT NULL,
                  hall_name TEXT NOT NULL,
                  time_label TEXT NOT NULL,
                  seats_json TEXT NOT NULL,
                  ticket_type TEXT NOT NULL,
                  total_price INTEGER NOT NULL,
                  code TEXT NOT NULL,
                  created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS route_history (
                  id TEXT PRIMARY KEY,
                  from_name TEXT NOT NULL,
                  to_name TEXT NOT NULL,
                  via_name TEXT NOT NULL DEFAULT '',
                  from_lat REAL NOT NULL,
                  from_lng REAL NOT NULL,
                  to_lat REAL NOT NULL,
                  to_lng REAL NOT NULL,
                  via_lat REAL,
                  via_lng REAL,
                  distance_km REAL NOT NULL,
                  duration_min INTEGER NOT NULL,
                  mode TEXT NOT NULL DEFAULT 'taxi',
                  created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS parking_sessions (
                  id TEXT PRIMARY KEY,
                  parking_title TEXT NOT NULL,
                  zone TEXT NOT NULL,
                  price_per_hour INTEGER NOT NULL,
                  duration_min INTEGER NOT NULL,
                  total_price INTEGER NOT NULL,
                  started_at TEXT NOT NULL,
                  ends_at TEXT NOT NULL,
                  active INTEGER NOT NULL DEFAULT 1
                );

                CREATE TABLE IF NOT EXISTS utility_readings (
                  id TEXT PRIMARY KEY,
                  period TEXT NOT NULL,
                  cold_water REAL NOT NULL,
                  hot_water REAL NOT NULL,
                  electricity_kwh REAL NOT NULL,
                  heating_area REAL NOT NULL,
                  total_kzt INTEGER NOT NULL,
                  created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS ikomek_reports (
                  id TEXT PRIMARY KEY,
                  category TEXT NOT NULL,
                  title TEXT NOT NULL,
                  address TEXT NOT NULL,
                  lat REAL NOT NULL,
                  lng REAL NOT NULL,
                  status TEXT NOT NULL DEFAULT 'Принято',
                  created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS garage_vehicles (
                  id TEXT PRIMARY KEY,
                  plate TEXT NOT NULL,
                  model TEXT NOT NULL,
                  year INTEGER NOT NULL DEFAULT 2021,
                  mileage_km INTEGER NOT NULL DEFAULT 45000,
                  tech_inspection_date TEXT NOT NULL DEFAULT '',
                  insurance_date TEXT NOT NULL DEFAULT '',
                  tire_season TEXT NOT NULL DEFAULT 'Зима (шипы)',
                  next_oil_change_km INTEGER NOT NULL DEFAULT 50000,
                  created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS map_notes (
                  id TEXT PRIMARY KEY,
                  title TEXT NOT NULL,
                  note TEXT NOT NULL DEFAULT '',
                  kind TEXT NOT NULL DEFAULT 'note',
                  rating INTEGER NOT NULL DEFAULT 5,
                  address TEXT NOT NULL DEFAULT 'Астана',
                  lat REAL NOT NULL,
                  lng REAL NOT NULL,
                  created_at TEXT NOT NULL
                );
                """
            )
            conn.execute("DELETE FROM tv_channels WHERE id = 'open-cinema-tv'")  # демо-ағын (Sintel) алынып тасталды

            conn.execute("INSERT OR IGNORE INTO app_settings (key, value) VALUES ('admin_pin', '1234')")
            conn.execute("INSERT OR IGNORE INTO app_settings (key, value) VALUES ('theme', 'light')")
            conn.execute("INSERT OR IGNORE INTO app_settings (key, value) VALUES ('wallet_budget', '150000')")
            conn.execute("INSERT OR IGNORE INTO app_settings (key, value) VALUES ('avtobys_balance', '2200')")
            conn.execute("INSERT OR IGNORE INTO app_settings (key, value) VALUES ('avtobys_card', '9643 1084 5512 0194')")
            conn.execute("INSERT OR IGNORE INTO app_settings (key, value) VALUES ('avtobys_trips', '[]')")

            if conn.execute("SELECT COUNT(*) FROM profile").fetchone()[0] == 0:
                conn.execute(
                    """
                    INSERT INTO profile (id, name, city, address, phone, email, avatar_initial)
                    VALUES (1, 'Амир', 'Астана', 'Нұржол желек жолы, 14', '+7 (701) 555-0142', 'amir@qala.kz', 'А')
                    """
                )

            now_iso = datetime.now(timezone.utc).isoformat()
            for idx, ch in enumerate(SEED_KZ_CHANNELS):
                conn.execute(
                    """
                    INSERT OR IGNORE INTO tv_channels (
                      id, name, category, current_show, next_show, accent_color,
                      stream_url, logo_url, quality_auto, quality_720, quality_1080,
                      is_regional, source_m3u, is_active, sort_order, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, '', '', '', ?, 'seed-kz', 1, ?, ?)
                    """,
                    (
                        ch["id"],
                        ch["name"],
                        ch["category"],
                        ch["currentShow"],
                        ch["nextShow"],
                        ch["accentColor"],
                        ch["streamUrl"],
                        ch.get("logoUrl", ""),
                        1 if ch.get("isRegional") else 0,
                        idx,
                        now_iso,
                    ),
                )
                conn.execute(
                    "UPDATE tv_channels SET stream_url = ? WHERE id = ? AND stream_url LIKE '%mcquack.net%'",
                    (ch["streamUrl"], ch["id"]),
                )
            conn.execute("DELETE FROM tv_channels WHERE stream_url LIKE '%mcquack.net%'")

            if conn.execute("SELECT COUNT(*) FROM reminders").fetchone()[0] == 0:
                conn.execute(
                    "INSERT INTO reminders (id, title, remind_at, category, done, created_at) VALUES (?, ?, ?, ?, 0, ?)",
                    ("rem-1", "Продлить ключ ЭЦП на egov.kz", "Завтра · 10:00", "Документы", now_iso),
                )
                conn.execute(
                    "INSERT INTO reminders (id, title, remind_at, category, done, created_at) VALUES (?, ?, ?, ?, 0, ?)",
                    ("rem-2", "Оплатить транспортную карту Avtobys", "Пятница · 18:00", "Город", now_iso),
                )

            if conn.execute("SELECT COUNT(*) FROM map_bookmarks").fetchone()[0] == 0:
                conn.execute(
                    "INSERT INTO map_bookmarks (id, label, kind, address, lat, lng, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                    ("bm-home", "Дом", "home", "Нұржол желек жолы, 14", 51.1282, 71.4304, now_iso),
                )
                conn.execute(
                    "INSERT INTO map_bookmarks (id, label, kind, address, lat, lng, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                    ("bm-work", "Работа · МФЦА", "work", "пр. Мәңгілік Ел, 55/18", 51.0899, 71.4136, now_iso),
                )
                conn.execute(
                    "INSERT INTO map_bookmarks (id, label, kind, address, lat, lng, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                    ("bm-park", "Парковка · Байтерек", "parking", "бульвар Нұржол, подземный паркинг", 51.1288, 71.4322, now_iso),
                )

            conn.commit()
        finally:
            conn.close()


def is_safe_external_url(raw_url: str) -> str | None:
    try:
        parsed = urllib.parse.urlparse(raw_url.strip())
        if parsed.scheme not in ("http", "https") or not parsed.hostname:
            return None
        host = parsed.hostname.lower()
        if host in ("localhost", "0.0.0.0", "::1") or host.endswith((".local", ".internal")):
            return None
        try:
            ip = ipaddress.ip_address(host)
            if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved:
                return None
        except ValueError:
            pass
        return urllib.parse.urlunparse(parsed)
    except Exception:
        return None


def parse_m3u_content(raw_text: str, source_label: str) -> list[dict[str, Any]]:
    category_ru = {
        "General": "Национальный",
        "News": "Новости",
        "Culture": "Культура",
        "Kids": "Детский",
        "Sports": "Спорт",
        "Movies": "Кино",
        "Business": "Бизнес",
        "Music": "Музыка",
        "Entertainment": "Развлекательный",
        "Undefined": "Региональный",
        "Travel": "Путешествия",
    }
    parsed: list[dict[str, Any]] = []
    pending: dict[str, str] | None = None

    for raw_line in raw_text.replace("\r\n", "\n").split("\n"):
        line = raw_line.strip()
        if not line:
            continue
        if line.startswith("#EXTINF:"):
            logo_m = re.search(r'tvg-logo="([^"]*)"', line, re.IGNORECASE)
            group_m = re.search(r'group-title="([^"]*)"', line, re.IGNORECASE)
            comma_idx = line.rfind(",")
            raw_name = line[comma_idx + 1 :].strip() if comma_idx >= 0 else "Канал ТВ"
            clean_name = re.sub(r"\s*\[Not 24/7\]|\s*\[Geo-blocked\]", "", raw_name, flags=re.I).strip() or "Канал ТВ"
            raw_group = (group_m.group(1) if group_m else "Общий").split(";")[0].strip()
            pending = {
                "name": clean_name,
                "category": category_ru.get(raw_group, raw_group or "Общий"),
                "logoUrl": logo_m.group(1).strip() if logo_m else "",
            }
        elif not line.startswith("#"):
            if re.match(r"^https?://", line, re.I):
                meta = pending or {
                    "name": f"{source_label} #{len(parsed) + 1}",
                    "category": "M3U канал",
                    "logoUrl": "",
                }
                is_regional = meta["category"] == "Региональный" or bool(
                    re.search(
                        r"alau|almaty|aqjaiyq|aqtobe|atyra|ertis|jambyl|kokshe|mangysta|mtrk|ontustik|qonaev|qostanai|qyzyl|rika|saryarqa|semei|tdk|ulytau",
                        meta["name"],
                        re.I,
                    )
                )
                parsed.append(
                    {
                        "name": meta["name"],
                        "category": meta["category"],
                        "logoUrl": meta["logoUrl"],
                        "streamUrl": line,
                        "isRegional": is_regional,
                    }
                )
            pending = None
    return parsed


def map_tv_row(row: sqlite3.Row) -> dict[str, Any]:
    q_streams: dict[str, str] = {}
    if row["quality_auto"]:
        q_streams["auto"] = row["quality_auto"]
    if row["quality_720"]:
        q_streams["720p"] = row["quality_720"]
    if row["quality_1080"]:
        q_streams["1080p"] = row["quality_1080"]
    return {
        "id": row["id"],
        "name": row["name"],
        "category": row["category"],
        "currentShow": row["current_show"],
        "nextShow": row["next_show"],
        "accentColor": row["accent_color"],
        "streamUrl": row["stream_url"],
        "logoUrl": row["logo_url"] or None,
        "qualityStreams": q_streams or None,
        "isRegional": bool(row["is_regional"]),
        "sourceM3u": row["source_m3u"] or None,
        "isActive": bool(row["is_active"]),
    }


def save_m3u_channels(source_id: str, source_name: str, source_url: str, parsed: list[dict[str, Any]]) -> str:
    now_iso = datetime.now(timezone.utc).isoformat()
    with DB_LOCK:
        conn = get_db()
        try:
            existing = conn.execute(
                "SELECT id FROM m3u_sources WHERE id = ? OR (url != '' AND url = ?)",
                (source_id, source_url),
            ).fetchone()
            final_id = existing["id"] if existing else source_id
            if existing:
                conn.execute(
                    "UPDATE m3u_sources SET name = ?, url = ?, channel_count = ?, last_synced_at = ? WHERE id = ?",
                    (source_name, source_url, len(parsed), now_iso, final_id),
                )
                conn.execute("DELETE FROM tv_channels WHERE source_m3u = ?", (final_id,))
            else:
                conn.execute(
                    "INSERT INTO m3u_sources (id, name, url, channel_count, last_synced_at, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                    (final_id, source_name, source_url, len(parsed), now_iso, now_iso),
                )

            max_order = conn.execute("SELECT COALESCE(MAX(sort_order), 0) FROM tv_channels").fetchone()[0] or 0
            order = max_order + 1
            for idx, ch in enumerate(parsed):
                slug = re.sub(r"[^a-z0-9а-яё]+", "-", ch["name"].lower(), flags=re.I).strip("-")[:28] or "ch"
                ch_id = f"{final_id}-{idx}-{slug}"
                color = ACCENT_PALETTE[idx % len(ACCENT_PALETTE)]
                conn.execute(
                    """
                    INSERT OR REPLACE INTO tv_channels (
                      id, name, category, current_show, next_show, accent_color,
                      stream_url, logo_url, quality_auto, quality_720, quality_1080,
                      is_regional, source_m3u, is_active, sort_order, created_at
                    ) VALUES (?, ?, ?, ?, 'Прямой эфир', ?, ?, ?, '', '', '', ?, ?, 1, ?, ?)
                    """,
                    (
                        ch_id,
                        ch["name"],
                        ch["category"],
                        f"Плейлист: {source_name}",
                        color,
                        ch["streamUrl"],
                        ch.get("logoUrl", ""),
                        1 if ch.get("isRegional") else 0,
                        final_id,
                        order,
                        now_iso,
                    ),
                )
                order += 1
            conn.commit()
            return final_id
        finally:
            conn.close()


def collect_project_files() -> list[tuple[str, Path, int]]:
    excluded_dirs = {"node_modules", "dist", "dev-dist", ".git", ".vite", ".cache", "data", "__pycache__"}
    excluded_files = {".env", ".DS_Store"}
    items: list[tuple[str, Path, int]] = []
    for dirpath, dirnames, filenames in os.walk(ROOT_DIR):
        dirnames[:] = [d for d in dirnames if d not in excluded_dirs]
        for fname in filenames:
            if fname in excluded_files:
                continue
            fpath = Path(dirpath) / fname
            rel = fpath.relative_to(ROOT_DIR).as_posix()
            items.append((rel, fpath, fpath.stat().st_size))
    items.sort(key=lambda x: x[0])
    return items


def haversine_km(a: tuple[float, float], b: tuple[float, float]) -> float:
    r = 6371.0
    dlat = math.radians(b[0] - a[0])
    dlon = math.radians(b[1] - a[1])
    h = (
        math.sin(dlat / 2) ** 2
        + math.cos(math.radians(a[0])) * math.cos(math.radians(b[0])) * math.sin(dlon / 2) ** 2
    )
    return 2 * r * math.asin(math.sqrt(h))


CACHED_ASTANA_LAYERS: dict[str, Any] | None = None


def load_astana_layers() -> dict[str, Any]:
    global CACHED_ASTANA_LAYERS
    if CACHED_ASTANA_LAYERS is not None:
        return CACHED_ASTANA_LAYERS
    layers_path = DATA_DIR / "astana_layers.json"
    if layers_path.exists():
        try:
            CACHED_ASTANA_LAYERS = json.loads(layers_path.read_text(encoding="utf-8"))
            return CACHED_ASTANA_LAYERS
        except Exception:
            pass
    return {
        "parkings": [],
        "osmParkings": [],
        "noParkingSigns": [],
        "busStops": [],
        "trafficLights": [],
        "sergekCameras": [],
        "speedCameras": [],
        "crossings": [],
        "placesExtra": [],
    }


def get_tomtom_key() -> str:
    key = os.environ.get("TOMTOM_API_KEY", "").strip()
    return key if key and key != "MY_TOMTOM_API_KEY" else ""


def get_baseline_booked_seats(session_key: str) -> list[str]:
    h = 0
    for ch in session_key:
        h = (h * 31 + ord(ch)) & 0xFFFFFFFF
    rows = ["B", "C", "D", "E", "F", "G"]
    res: list[str] = []
    seen: set[str] = set()
    count = 6 + (h % 7)
    for i in range(count):
        r = rows[(h + i * 3) % len(rows)]
        snum = 2 + ((h + i * 7) % 8)
        sid = f"{r}{snum}"
        if sid not in seen:
            seen.add(sid)
            res.append(sid)
    return res


class QalaPythonHandler(BaseHTTPRequestHandler):
    server_version = "QALA-Python/1.0"

    def log_message(self, fmt: str, *args: Any) -> None:
        pass

    def _send_json(self, status: int, payload: Any) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _read_json(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length", "0") or 0)
        if length <= 0:
            return {}
        raw = self.rfile.read(length)
        return json.loads(raw.decode("utf-8"))

    def do_OPTIONS(self) -> None:
        self.send_response(HTTPStatus.NO_CONTENT)
        _send_cors_headers(self)
        self.end_headers()

    def _legacy_GET(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        qs = urllib.parse.parse_qs(parsed.query)

        if path == "/api/health":
            self._send_json(200, {"status": "ok", "runtime": "python", "dbPath": str(DB_PATH), "wily": qala_wily.configured()})
            return

        if path == "/api/weather":
            w = live_feeds.get_weather(DATA_DIR)
            w.pop("days", None)
            self._send_json(200, w)
            return

        if path == "/api/profile":
            with DB_LOCK:
                conn = get_db()
                row = conn.execute("SELECT * FROM profile WHERE id = 1").fetchone()
                conn.close()
            if not row:
                self._send_json(404, {"error": "Профиль не найден"})
                return
            self._send_json(
                200,
                {
                    "profile": {
                        "name": row["name"],
                        "city": row["city"],
                        "address": row["address"],
                        "phone": row["phone"],
                        "email": row["email"],
                        "avatarInitial": row["avatar_initial"],
                    }
                },
            )
            return

        if path == "/api/apartments":
            store = get_qalakarta_store()  # жүктеу DB_LOCK-тан тыс
            with DB_LOCK:
                conn = get_db()
                apartments_seed.seed_apartments(
                    conn, lambda: store, qala_system.nearest_district,
                    {d["id"]: {"yesil": "Есиль", "almaty": "Алматинский", "saryarka": "Сарыарка", "baikonur": "Байконур", "nura": "Нура", "sarayshyk": "Сарайшык"}[d["id"]] for d in qala_system.DISTRICTS},
                )
                rows = conn.execute("SELECT * FROM apartments WHERE is_hidden = 0 ORDER BY is_custom DESC, rowid ASC").fetchall()
                conn.close()
            self._send_json(
                200,
                {
                    "apartments": [
                        {
                            "id": r["id"],
                            "title": r["title"],
                            "rentType": r["rent_type"],
                            "rooms": r["rooms"],
                            "area": r["area"],
                            "floor": r["floor"],
                            "price": r["price"],
                            "address": r["address"],
                            "district": r["district"],
                            "source": r["source"],
                            "lat": r["lat"],
                            "lng": r["lng"],
                            "addedAt": r["added_at"],
                            "isFavorite": bool(r["is_favorite"]),
                            "isHidden": bool(r["is_hidden"]),
                            "isCustom": bool(r["is_custom"]),
                            "description": r["description"],
                            "url": r["url"] if "url" in r.keys() else "",
                        }
                        for r in rows
                    ]
                },
            )
            return

        if path == "/api/wallet":
            with DB_LOCK:
                conn = get_db()
                rows = conn.execute("SELECT * FROM wallet_transactions ORDER BY created_at DESC").fetchall()
                total = conn.execute("SELECT COALESCE(SUM(amount), 0) FROM wallet_transactions").fetchone()[0]
                conn.close()
            self._send_json(
                200,
                {
                    "transactions": [
                        {
                            "id": r["id"],
                            "title": r["title"],
                            "category": r["category"],
                            "amount": r["amount"],
                            "createdAt": r["created_at"],
                        }
                        for r in rows
                    ],
                    "total": total,
                },
            )
            return

        if path == "/api/plans":
            with DB_LOCK:
                conn = get_db()
                rows = conn.execute("SELECT * FROM plans ORDER BY created_at DESC").fetchall()
                conn.close()
            self._send_json(
                200,
                {
                    "plans": [
                        {
                            "id": r["id"],
                            "title": r["title"],
                            "dateLabel": r["date_label"],
                            "completed": bool(r["completed"]),
                            "createdAt": r["created_at"],
                        }
                        for r in rows
                    ]
                },
            )
            return

        if path == "/api/favorites":
            with DB_LOCK:
                conn = get_db()
                rows = conn.execute("SELECT * FROM favorite_movies ORDER BY added_at DESC").fetchall()
                conn.close()
            self._send_json(
                200,
                {
                    "favorites": [
                        {
                            "id": r["id"],
                            "title": r["title"],
                            "year": r["year"],
                            "genre": r["genre"],
                            "duration": r["duration"],
                            "rating": r["rating"],
                            "director": r["director"],
                            "description": r["description"],
                            "posterUrl": r["poster_url"],
                            "videoUrl": r["video_url"],
                            "source": r["source"],
                        }
                        for r in rows
                    ]
                },
            )
            return

        if path == "/api/tv/channels":
            include_all = qs.get("all", ["0"])[0] == "1"
            sql = (
                "SELECT * FROM tv_channels ORDER BY sort_order ASC, created_at DESC"
                if include_all
                else "SELECT * FROM tv_channels WHERE is_active = 1 ORDER BY sort_order ASC, created_at DESC"
            )
            with DB_LOCK:
                conn = get_db()
                rows = conn.execute(sql).fetchall()
                conn.close()
            self._send_json(200, {"channels": [map_tv_row(r) for r in rows]})
            return

        if path == "/api/tv/m3u":
            with DB_LOCK:
                conn = get_db()
                rows = conn.execute("SELECT * FROM m3u_sources ORDER BY created_at DESC").fetchall()
                conn.close()
            self._send_json(
                200,
                {
                    "sources": [
                        {
                            "id": r["id"],
                            "name": r["name"],
                            "url": r["url"],
                            "channelCount": r["channel_count"],
                            "lastSyncedAt": r["last_synced_at"],
                            "createdAt": r["created_at"],
                        }
                        for r in rows
                    ]
                },
            )
            return

        if path == "/api/tv/export.m3u":
            with DB_LOCK:
                conn = get_db()
                rows = conn.execute(
                    "SELECT * FROM tv_channels WHERE is_active = 1 ORDER BY sort_order ASC"
                ).fetchall()
                conn.close()
            lines = ["#EXTM3U"]
            for r in rows:
                logo = f' tvg-logo="{r["logo_url"]}"' if r["logo_url"] else ""
                lines.append(f'#EXTINF:-1{logo} group-title="{r["category"]}",{r["name"]}')
                lines.append(r["stream_url"])
            body = "\n".join(lines).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "audio/x-mpegurl; charset=utf-8")
            self.send_header("Content-Disposition", 'attachment; filename="qala-kz-tv.m3u"')
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return

        if path == "/api/tv/proxy":
            raw_target = qs.get("url", [""])[0]
            safe_url = is_safe_external_url(raw_target)
            if not safe_url:
                self._send_json(400, {"error": "Некорректный URL потока"})
                return
            try:
                req = urllib.request.Request(
                    safe_url,
                    headers={"User-Agent": "Mozilla/5.0 QALA-Python/1.0"},
                )
                with urllib.request.urlopen(req, timeout=12) as resp:
                    ctype = resp.headers.get("Content-Type", "application/octet-stream")
                    final_url = resp.geturl() or safe_url
                    data = resp.read()
                is_pl = ".m3u8" in urllib.parse.urlparse(safe_url).path.lower() or "mpegurl" in ctype.lower()
                if is_pl:
                    text = data.decode("utf-8", errors="replace")
                    out_lines = []
                    for line in text.split("\n"):
                        tr = line.strip()
                        if not tr:
                            out_lines.append(line)
                        elif tr.startswith("#"):
                            out_lines.append(
                                re.sub(
                                    r'URI="([^"]+)"',
                                    lambda m: f'URI="/api/tv/proxy?url={urllib.parse.quote(urllib.parse.urljoin(final_url, m.group(1)), safe="")}"',
                                    line,
                                )
                            )
                        else:
                            abs_u = urllib.parse.urljoin(final_url, tr)
                            out_lines.append(f"/api/tv/proxy?url={urllib.parse.quote(abs_u, safe='')}")
                    payload = "\n".join(out_lines).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/vnd.apple.mpegurl; charset=utf-8")
                    self.send_header("Content-Length", str(len(payload)))
                    self.end_headers()
                    self.wfile.write(payload)
                    return
                self.send_response(200)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
            except Exception as exc:
                self._send_json(502, {"error": str(exc)})
            return

        if path == "/api/radio/proxy":
            raw_target = qs.get("url", [""])[0]
            safe_url = is_safe_external_url(raw_target)
            if not safe_url:
                self._send_json(400, {"error": "Некорректный URL аудиопотока"})
                return
            try:
                req = urllib.request.Request(
                    safe_url,
                    headers={
                        "User-Agent": "QALA-Radio/1.0 (Astana SuperApp)",
                        "Accept": "audio/mpeg, audio/aac, audio/*, */*",
                    },
                )
                with urllib.request.urlopen(req, timeout=12) as resp:
                    ctype = resp.headers.get("Content-Type", "audio/mpeg")
                    self.send_response(200)
                    self.send_header("Content-Type", ctype)
                    self.send_header("Cache-Control", "no-cache, no-store")
                    self.end_headers()
                    while True:
                        chunk = resp.read(8192)
                        if not chunk:
                            break
                        self.wfile.write(chunk)
                        self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError):
                pass
            except Exception as exc:
                if not self.wfile.closed:
                    try:
                        self._send_json(502, {"error": str(exc)})
                    except Exception:
                        pass
            return

        if path == "/api/weather/weekly":
            w = live_feeds.get_weather(DATA_DIR)
            self._send_json(200, {"days": w.get("days") or [], "isLive": w.get("isLive"), "stale": w.get("stale"), "updatedAt": w.get("updatedAt")})
            return

        if path == "/api/rates":
            try:
                req = urllib.request.Request("https://open.er-api.com/v6/latest/USD", headers={"User-Agent": "QALA-Python/1.0"})
                with urllib.request.urlopen(req, timeout=4.5) as resp:
                    rates = json.loads(resp.read().decode("utf-8")).get("rates", {})
                kzt = float(rates.get("KZT") or 495.5)
                def to_kzt(code: str, fb: float) -> float:
                    v = float(rates.get(code) or 0)
                    return round(kzt / v, 2) if v > 0 else fb
                self._send_json(200, {
                    "base": "KZT",
                    "updatedAt": datetime.now(timezone.utc).isoformat(),
                    "isLive": True,
                    "rates": {
                        "USD": round(kzt, 2),
                        "EUR": to_kzt("EUR", 528.4),
                        "RUB": to_kzt("RUB", 5.05),
                        "CNY": to_kzt("CNY", 68.7),
                        "GBP": to_kzt("GBP", 628.2),
                        "TRY": to_kzt("TRY", 14.35),
                    },
                })
            except Exception:
                self._send_json(200, {
                    "base": "KZT",
                    "updatedAt": datetime.now(timezone.utc).isoformat(),
                    "isLive": False,
                    "rates": {"USD": 495.5, "EUR": 528.4, "RUB": 5.05, "CNY": 68.7, "GBP": 628.2, "TRY": 14.35},
                })
            return

        if path == "/api/traffic":
            hour = datetime.now().hour
            rush = 1 if (8 <= hour <= 10 or 17 <= hour <= 20) else 0
            segments = [
                {"id": "tr-turan", "street": "пр. Туран (Хан Шатыр — Барыс Арена)", "district": "Есиль", "score": min(10, 7 + rush), "speedKmh": max(14, 24 - rush * 5), "coords": [[51.1325, 71.4038], [51.1205, 71.402], [51.1088, 71.4005]]},
                {"id": "tr-mangilik", "street": "пр. Мәңгілік Ел (Дом Министерств — EXPO)", "district": "Есиль", "score": min(10, 5 + rush), "speedKmh": max(14, 38 - rush * 5), "coords": [[51.1264, 71.4418], [51.111, 71.441], [51.0915, 71.429]]},
                {"id": "tr-kabanbay", "street": "пр. Кабанбай батыра (Ботанический — Mega)", "district": "Есиль", "score": min(10, 2 + rush), "speedKmh": max(14, 56 - rush * 5), "coords": [[51.1066, 71.4163], [51.098, 71.412], [51.0894, 71.4079]]},
                {"id": "tr-syganak", "street": "ул. Сыганак (Абу-Даби Плаза — мост Есиль)", "district": "Есиль / Алматы", "score": min(10, 6 + rush), "speedKmh": max(14, 31 - rush * 5), "coords": [[51.1208, 71.4158], [51.1208, 71.4281], [51.1202, 71.454]]},
                {"id": "tr-respublika", "street": "пр. Республики — набережная", "district": "Сарыарка", "score": min(10, 8 + rush), "speedKmh": max(14, 19 - rush * 5), "coords": [[51.1645, 71.4212], [51.156, 71.428], [51.1475, 71.434]]},
            ]
            for s in segments:
                s["level"] = "busy" if s["score"] >= 7 else ("moderate" if s["score"] >= 4 else "free")
            cameras = [
                {"id": "cam-1", "name": "Сергек №104", "intersection": "пр. Туран / ул. Достык", "limitKmh": 60, "lat": 51.1312, "lng": 71.4041, "status": "active"},
                {"id": "cam-2", "name": "Сергек №218", "intersection": "пр. Мәңгілік Ел / ул. Сыганак", "limitKmh": 60, "lat": 51.1211, "lng": 71.4414, "status": "active"},
                {"id": "cam-3", "name": "Сергек №309", "intersection": "пр. Кабанбай батыра / ул. Керей-Жанибек хандар", "limitKmh": 60, "lat": 51.1045, "lng": 71.4151, "status": "monitoring"},
                {"id": "cam-4", "name": "Сергек №412", "intersection": "пр. Республики / ул. Абая", "limitKmh": 60, "lat": 51.1618, "lng": 71.4252, "status": "active"},
                {"id": "cam-5", "name": "Сергек №507", "intersection": "шоссе Каркаралы (поворот на Аэропорт)", "limitKmh": 80, "lat": 51.045, "lng": 71.448, "status": "active"},
            ]
            self._send_json(200, {
                "cityScore": round(sum(s["score"] for s in segments) / len(segments)),
                "updatedAt": datetime.now(timezone.utc).isoformat(),
                "segments": segments,
                "cameras": cameras,
            })
            return

        if path == "/api/reminders":
            with DB_LOCK:
                conn = get_db()
                rows = conn.execute("SELECT * FROM reminders ORDER BY done ASC, datetime(created_at) DESC").fetchall()
                conn.close()
            self._send_json(200, {
                "reminders": [
                    {
                        "id": r["id"],
                        "title": r["title"],
                        "remindAt": r["remind_at"],
                        "category": r["category"],
                        "done": bool(r["done"]),
                        "createdAt": r["created_at"],
                    }
                    for r in rows
                ]
            })
            return

        if path == "/api/tv/favorites":
            with DB_LOCK:
                conn = get_db()
                rows = conn.execute("SELECT channel_id FROM tv_favorites ORDER BY datetime(added_at) DESC").fetchall()
                conn.close()
            self._send_json(200, {"favoriteIds": [r["channel_id"] for r in rows]})
            return

        if path == "/api/tv/history":
            with DB_LOCK:
                conn = get_db()
                rows = conn.execute("SELECT channel_id FROM tv_history ORDER BY datetime(watched_at) DESC LIMIT 20").fetchall()
                conn.close()
            self._send_json(200, {"historyIds": [r["channel_id"] for r in rows]})
            return

        if path == "/api/admin/pin/status":
            with DB_LOCK:
                conn = get_db()
                row = conn.execute("SELECT value FROM app_settings WHERE key = 'admin_pin'").fetchone()
                conn.close()
            pin = row["value"] if row else "1234"
            self._send_json(200, {"hasPin": bool(pin), "isDefault": pin == "1234"})
            return

        if path == "/api/settings":
            with DB_LOCK:
                conn = get_db()
                row = conn.execute("SELECT value FROM app_settings WHERE key = 'theme'").fetchone()
                conn.close()
            self._send_json(200, {"theme": "dark" if (row and row["value"] == "dark") else "light"})
            return

        if path == "/api/map/layers":
            layers = dict(load_astana_layers())
            layers["placesExtra"] = [*PY_EXTRA_POIS_SEED, *(layers.get("placesExtra") or [])]
            layers["tomtomConfigured"] = bool(get_tomtom_key())
            self._send_json(200, layers)
            return

        tt_tile_m = re.match(r"^/api/map/tomtom/tile/(\d+)/(\d+)/(\d+)\.png$", path)
        if tt_tile_m:
            tt_key = get_tomtom_key()
            if not tt_key:
                self.send_response(204)
                self.end_headers()
                return
            z, x, y = tt_tile_m.groups()
            try:
                tile_url = f"https://api.tomtom.com/traffic/map/4/tile/flow/relative0/{z}/{x}/{y}.png?key={urllib.parse.quote(tt_key)}&tileSize=256"
                req = urllib.request.Request(tile_url, headers={"User-Agent": "QALA-Python/1.0"})
                with urllib.request.urlopen(req, timeout=5) as resp:
                    buf = resp.read()
                self.send_response(200)
                self.send_header("Content-Type", "image/png")
                self.send_header("Cache-Control", "public, max-age=120")
                self.send_header("Content-Length", str(len(buf)))
                self.end_headers()
                self.wfile.write(buf)
            except Exception:
                self.send_response(204)
                self.end_headers()
            return

        if path == "/api/map/tomtom/incidents":
            tt_key = get_tomtom_key()
            if not tt_key:
                self._send_json(200, {"isLive": False, "incidents": []})
                return
            try:
                inc_url = (
                    f"https://api.tomtom.com/traffic/services/5/incidentDetails?key={urllib.parse.quote(tt_key)}"
                    "&bbox=71.20,51.02,71.70,51.28&language=ru-RU"
                    "&fields=%7Bincidents%7Btype%2Cgeometry%7Btype%2Ccoordinates%7D%2Cproperties%7BiconCategory%2CmagnitudeOfDelay%2Cevents%7Bdescription%7D%2Cfrom%2Cto%2Cdelay%2Clength%7D%7D%7D"
                )
                req = urllib.request.Request(inc_url, headers={"User-Agent": "QALA-Python/1.0"})
                with urllib.request.urlopen(req, timeout=5) as resp:
                    raw_json = json.loads(resp.read().decode("utf-8"))
                incidents = []
                for idx, inc in enumerate(raw_json.get("incidents") or []):
                    props = inc.get("properties") or {}
                    geom = inc.get("geometry") or {}
                    gtype = geom.get("type")
                    rcoords = geom.get("coordinates")
                    coords: list[list[float]] = []
                    if gtype == "Point" and isinstance(rcoords, list) and len(rcoords) >= 2:
                        coords = [[float(rcoords[1]), float(rcoords[0])]]
                    elif gtype in ("LineString", "MultiPoint") and isinstance(rcoords, list):
                        coords = [[float(c[1]), float(c[0])] for c in rcoords if isinstance(c, list) and len(c) >= 2]
                    if coords:
                        events = [str(e.get("description") or "") for e in (props.get("events") or []) if e.get("description")]
                        incidents.append({
                            "id": f"tt-inc-{idx}",
                            "description": ", ".join(events) or "Дорожное событие",
                            "from": str(props.get("from") or "Астана"),
                            "to": str(props.get("to") or ""),
                            "delaySec": int(props.get("delay") or 0),
                            "magnitude": int(props.get("magnitudeOfDelay") or 0),
                            "iconCategory": int(props.get("iconCategory") or 0),
                            "coords": coords,
                        })
                    if len(incidents) >= 60:
                        break
                self._send_json(200, {"isLive": True, "incidents": incidents})
            except Exception:
                self._send_json(200, {"isLive": False, "incidents": []})
            return

        if path == "/api/cinema/poster":
            raw_target = qs.get("url", [""])[0]
            safe_url = is_safe_external_url(raw_target)
            if not safe_url:
                self.send_response(400)
                self.end_headers()
                return
            try:
                req = urllib.request.Request(
                    safe_url,
                    headers={
                        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
                        "Referer": "https://kino.kz/",
                    },
                )
                with urllib.request.urlopen(req, timeout=6) as resp:
                    ct = resp.headers.get("Content-Type", "image/jpeg")
                    data = resp.read()
                self.send_response(200)
                self.send_header("Content-Type", ct)
                self.send_header("Cache-Control", "public, max-age=3600")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
            except Exception:
                self.send_response(502)
                self.end_headers()
            return

        if path == "/api/news":
            lang = qs.get("lang", ["ru"])[0]
            cat = qs.get("cat", ["all"])[0]
            force = qs.get("refresh", ["0"])[0] == "1"
            res = live_feeds.get_news(lang, DATA_DIR, cat, force=force)
            if not res["isLive"]:
                # Желі жоқ және сақталған көшірме жоқ — QALA-ның өз хабарландырулары
                with DB_LOCK:
                    conn = get_db()
                    rows = conn.execute("SELECT * FROM city_news ORDER BY published_at DESC LIMIT 10").fetchall()
                    conn.close()
                kk = lang == "kk"
                res["items"] = [{
                    "id": f"qala-{r['id']}", "title": r["title_kk"] if kk else r["title_ru"], "text": r["body_kk"] if kk else r["body_ru"],
                    "url": "", "image": "", "source": "QALA", "publishedAt": str(r["published_at"]).replace(" ", "T") + "Z",
                    "category": "astana", "astana": True,
                } for r in rows]
            self._send_json(200, res)
            return

        if path == "/api/events/astana":
            self._send_json(200, live_feeds.get_events(DATA_DIR, force=qs.get("refresh", ["0"])[0] == "1"))
            return

        if path == "/api/radio/kz":
            self._send_json(200, live_feeds.get_radio(DATA_DIR))
            return

        if path == "/api/wily/catalog":
            if not qala_wily.configured():
                self._send_json(503, {"ok": False, "error": "Wily қосылмаған: .env файлына WILY_TOKEN қосыңыз"})
            else:
                self._send_json(200, qala_wily.catalog())
            return
        if path == "/api/wily/search":
            if not qala_wily.configured():
                self._send_json(503, {"ok": False, "error": "Wily қосылмаған: .env файлына WILY_TOKEN қосыңыз"})
            else:
                self._send_json(200, qala_wily.search((qs.get("q") or [""])[0]))
            return
        if path == "/api/wily/status":
            self._send_json(200, qala_wily.status())
            return
        if path.startswith("/api/wily/title/"):
            tid = urllib.parse.unquote(path.split("/api/wily/title/", 1)[1])
            self._send_json(200, {**qala_wily.title_detail(tid), "watchUrl": qala_wily.watch_url(tid)})
            return
        if path == "/api/wily/raw" and user is not None and user["role"] == "admin":
            st, data = qala_wily.raw((qs.get("path") or ["/v1/catalog"])[0])
            self._send_json(200, {"status": st, "data": data})
            return

        if path == "/api/cinema/afisha":
            req_date = qs.get("date", [datetime.now().strftime("%Y-%m-%d")])[0]
            if not re.match(r"^\d{4}-\d{2}-\d{2}$", req_date):
                req_date = datetime.now().strftime("%Y-%m-%d")
            force = qs.get("refresh", ["0"])[0] == "1"
            self._send_json(200, kino_afisha.get_afisha(req_date, DATA_DIR, force=force))
            return

        if path == "/api/cinema/seats":
            session_key = qs.get("sessionKey", [""])[0].strip()
            if not session_key:
                self._send_json(400, {"error": "sessionKey required"})
                return
            with DB_LOCK:
                conn = get_db()
                rows = conn.execute("SELECT seat_id FROM cinema_booked_seats WHERE session_key = ?", (session_key,)).fetchall()
                conn.close()
            user_seats = [r["seat_id"] for r in rows]
            merged = list(dict.fromkeys([*get_baseline_booked_seats(session_key), *user_seats]))
            self._send_json(200, {"sessionKey": session_key, "bookedSeats": merged, "userBookedSeats": user_seats})
            return

        if path == "/api/cinema/tickets":
            with DB_LOCK:
                conn = get_db()
                rows = conn.execute("SELECT * FROM cinema_tickets ORDER BY datetime(created_at) DESC LIMIT 40").fetchall()
                conn.close()
            self._send_json(200, {
                "tickets": [
                    {
                        "id": r["id"],
                        "sessionKey": r["session_key"],
                        "movieTitle": r["movie_title"],
                        "cinemaName": r["cinema_name"],
                        "hallName": r["hall_name"],
                        "time": r["time_label"],
                        "seats": json.loads(r["seats_json"] or "[]"),
                        "ticketType": r["ticket_type"],
                        "totalPrice": r["total_price"],
                        "code": r["code"],
                        "createdAt": r["created_at"],
                    }
                    for r in rows
                ]
            })
            return

        if path == "/api/map/bookmarks":
            with DB_LOCK:
                conn = get_db()
                rows = conn.execute("SELECT * FROM map_bookmarks ORDER BY datetime(created_at) ASC").fetchall()
                conn.close()
            self._send_json(200, {
                "bookmarks": [
                    {
                        "id": r["id"],
                        "label": r["label"],
                        "kind": r["kind"] if r["kind"] in ("home", "work", "parking", "favorite") else "favorite",
                        "address": r["address"],
                        "lat": r["lat"],
                        "lng": r["lng"],
                        "createdAt": r["created_at"],
                    }
                    for r in rows
                ]
            })
            return

        if path == "/api/map/routes/history":
            with DB_LOCK:
                conn = get_db()
                rows = conn.execute("SELECT * FROM route_history ORDER BY datetime(created_at) DESC LIMIT 12").fetchall()
                conn.close()
            self._send_json(200, {
                "routes": [
                    {
                        "id": r["id"],
                        "fromName": r["from_name"],
                        "toName": r["to_name"],
                        "viaName": r["via_name"] or "",
                        "fromLat": r["from_lat"],
                        "fromLng": r["from_lng"],
                        "toLat": r["to_lat"],
                        "toLng": r["to_lng"],
                        "viaLat": r["via_lat"],
                        "viaLng": r["via_lng"],
                        "distanceKm": r["distance_km"],
                        "durationMin": r["duration_min"],
                        "mode": r["mode"],
                        "createdAt": r["created_at"],
                    }
                    for r in rows
                ]
            })
            return

        if path == "/api/parking/sessions":
            with DB_LOCK:
                conn = get_db()
                rows = conn.execute("SELECT * FROM parking_sessions ORDER BY datetime(started_at) DESC LIMIT 15").fetchall()
                conn.close()
            self._send_json(200, {
                "sessions": [
                    {
                        "id": r["id"],
                        "parkingTitle": r["parking_title"],
                        "zone": r["zone"],
                        "pricePerHour": r["price_per_hour"],
                        "durationMin": r["duration_min"],
                        "totalPrice": r["total_price"],
                        "startedAt": r["started_at"],
                        "endsAt": r["ends_at"],
                        "active": bool(r["active"]),
                    }
                    for r in rows
                ]
            })
            return

        if path == "/api/utilities":
            with DB_LOCK:
                conn = get_db()
                rows = conn.execute("SELECT * FROM utility_readings ORDER BY datetime(created_at) DESC LIMIT 24").fetchall()
                conn.close()
            self._send_json(200, {
                "readings": [
                    {
                        "id": r["id"],
                        "period": r["period"],
                        "coldWater": r["cold_water"],
                        "hotWater": r["hot_water"],
                        "electricityKwh": r["electricity_kwh"],
                        "heatingArea": r["heating_area"],
                        "totalKzt": r["total_kzt"],
                        "createdAt": r["created_at"],
                    }
                    for r in rows
                ]
            })
            return

        if path == "/api/wallet/budget":
            with DB_LOCK:
                conn = get_db()
                row = conn.execute("SELECT value FROM app_settings WHERE key = 'wallet_budget'").fetchone()
                conn.close()
            budget = max(10000, int(float(row["value"]) if row else 150000))
            self._send_json(200, {"budget": budget})
            return

        if path == "/api/avtobys":
            with DB_LOCK:
                conn = get_db()
                bal_row = conn.execute("SELECT value FROM app_settings WHERE key = 'avtobys_balance'").fetchone()
                card_row = conn.execute("SELECT value FROM app_settings WHERE key = 'avtobys_card'").fetchone()
                trips_row = conn.execute("SELECT value FROM app_settings WHERE key = 'avtobys_trips'").fetchone()
                conn.close()
            try:
                trips = json.loads(trips_row["value"] if trips_row else "[]")
            except Exception:
                trips = []
            self._send_json(200, {
                "balance": int(float(bal_row["value"]) if bal_row else 2200),
                "cardNumber": card_row["value"] if card_row else "9643 1084 5512 0194",
                "trips": trips,
            })
            return

        if path == "/api/geo/current":
            fwd = str(self.headers.get("X-Forwarded-For") or "").split(",")[0].strip()
            raw_ip = fwd or (self.client_address[0] if self.client_address else "")
            clean_ip = raw_ip.replace("::ffff:", "")
            is_private = (
                not clean_ip
                or clean_ip in ("127.0.0.1", "::1")
                or clean_ip.startswith(("10.", "192.168.", "172."))
            )
            if not is_private:
                try:
                    req = urllib.request.Request(
                        f"https://ipwho.is/{urllib.parse.quote(clean_ip, safe='')}",
                        headers={"User-Agent": "QALA-Python/1.0"},
                    )
                    with urllib.request.urlopen(req, timeout=3.5) as resp:
                        d = json.loads(resp.read().decode("utf-8"))
                    if d.get("success") and isinstance(d.get("latitude"), (int, float)) and isinstance(d.get("longitude"), (int, float)):
                        self._send_json(200, {
                            "lat": float(d["latitude"]),
                            "lng": float(d["longitude"]),
                            "city": d.get("city") or "Астана",
                            "country": d.get("country") or "Казахстан",
                            "source": "ip",
                        })
                        return
                except Exception:
                    pass
            self._send_json(200, {
                "lat": ASTANA_CENTER[0],
                "lng": ASTANA_CENTER[1],
                "city": "Астана",
                "country": "Казахстан",
                "source": "default",
            })
            return

        if path == "/api/geo/reverse":
            try:
                lat = float(qs.get("lat", [""])[0])
                lng = float(qs.get("lng", [""])[0])
            except Exception:
                self._send_json(400, {"error": "Некорректные координаты"})
                return
            nearest_lm = ""
            min_km = float("inf")
            for name, plat, plng in ASTANA_PLACES_MIN:
                d = haversine_km((lat, lng), (plat, plng))
                if d < min_km:
                    min_km = d
                    nearest_lm = name
            layers = load_astana_layers()
            local_addr = ""
            local_dist = float("inf")
            for st in layers.get("busStops") or []:
                if st.get("name"):
                    d = haversine_km((lat, lng), (float(st["lat"]), float(st["lng"])))
                    if d < local_dist:
                        local_dist = d
                        local_addr = f"р-н ост. «{st['name']}»"
            for pk in layers.get("parkings") or []:
                if pk.get("addr"):
                    d = haversine_km((lat, lng), (float(pk["lat"]), float(pk["lng"])))
                    if d < local_dist:
                        local_dist = d
                        local_addr = str(pk["addr"])
            for ex in layers.get("placesExtra") or []:
                lbl = ex.get("address") or ex.get("name")
                if lbl:
                    d = haversine_km((lat, lng), (float(ex["lat"]), float(ex["lng"])))
                    if d < local_dist:
                        local_dist = d
                        local_addr = str(lbl)
            try:
                nom_url = f"https://nominatim.openstreetmap.org/reverse?format=jsonv2&lat={lat}&lon={lng}&accept-language=ru"
                req = urllib.request.Request(nom_url, headers={"User-Agent": "QALA-Astana-App/1.0"})
                with urllib.request.urlopen(req, timeout=3) as resp:
                    nom = json.loads(resp.read().decode("utf-8"))
                a = nom.get("address") or {}
                road = ", ".join(x for x in (a.get("road"), a.get("house_number")) if x)
                district = a.get("city_district") or a.get("suburb") or a.get("city") or a.get("town") or "Астана"
                resolved = road or local_addr or ", ".join(str(nom.get("display_name") or "").split(",")[:2]).strip()
                if resolved:
                    self._send_json(200, {
                        "address": resolved,
                        "district": district,
                        "nearestLandmark": nearest_lm if min_km < 2.5 else "",
                    })
                    return
            except Exception:
                pass
            district = "Есиль / Нура" if lat < 51.135 else ("Алматы район" if lng > 71.46 else "Сарыарка / Байконур")
            addr_out = (
                local_addr
                if (local_dist < 0.7 and local_addr)
                else (f"рядом с «{nearest_lm}»" if (min_km < 1.2 and nearest_lm) else f"Астана ({lat:.4f}, {lng:.4f})")
            )
            self._send_json(200, {
                "address": addr_out,
                "district": district,
                "nearestLandmark": nearest_lm if min_km < 3 else "",
            })
            return

        if path == "/api/geo/search":
            q_raw = str(qs.get("q", [""])[0]).strip()
            if len(q_raw) < 2:
                self._send_json(200, {"results": []})
                return
            q = q_raw.lower()
            results: list[dict[str, Any]] = []
            seen: set[str] = set()

            def push_res(item: dict[str, Any]) -> None:
                key = f"{item['name'].lower()}|{item['lat']:.4f}|{item['lng']:.4f}"
                if key not in seen:
                    seen.add(key)
                    results.append(item)

            for name, plat, plng in ASTANA_PLACES_MIN:
                if q in name.lower():
                    push_res({"id": f"pl-{name}", "name": name, "address": "Астана", "category": "place", "lat": plat, "lng": plng, "source": "local"})
            for ex in PY_EXTRA_POIS_SEED:
                if q in ex["name"].lower() or q in ex["address"].lower():
                    push_res({**ex, "source": "local"})
            layers = load_astana_layers()
            for bs in layers.get("busStops") or []:
                if len(results) >= 10:
                    break
                bn = str(bs.get("name") or "")
                if q in bn.lower():
                    push_res({"id": str(bs.get("id") or bn), "name": f"Остановка «{bn}»", "address": f"Маршруты: {bs.get('routes') or '—'}", "category": "bus", "lat": float(bs["lat"]), "lng": float(bs["lng"]), "source": "local"})
            for qk in search_qalakarta(q_raw, 8):
                if len(results) >= 10:
                    break
                push_res({**qk, "source": "local"})
            if len(results) < 6:
                try:
                    nom_url = f"https://nominatim.openstreetmap.org/search?format=jsonv2&q={urllib.parse.quote(q_raw + ', Астана, Казахстан')}&viewbox=71.15,51.32,71.75,50.95&bounded=1&limit=6&accept-language=ru"
                    req = urllib.request.Request(nom_url, headers={"User-Agent": "QALA-Astana-App/1.0"})
                    with urllib.request.urlopen(req, timeout=3) as resp:
                        arr = json.loads(resp.read().decode("utf-8"))
                    for it in arr:
                        parts = [s.strip() for s in str(it.get("display_name") or "").split(",") if s.strip()]
                        push_res({
                            "id": f"nom-{it.get('place_id')}",
                            "name": it.get("name") or (parts[0] if parts else q_raw),
                            "address": ", ".join(parts[:3]),
                            "category": it.get("type") or "address",
                            "lat": float(it["lat"]),
                            "lng": float(it["lon"]),
                            "source": "nominatim",
                        })
                except Exception:
                    pass
            self._send_json(200, {"results": results[:10]})
            return

        if path == "/api/air-quality":
            def classify_aq(val: int) -> tuple[str, str]:
                if val <= 25:
                    return "Отличный", "Воздух чистый — отлично подходит для пробежек у Ишима и прогулок."
                if val <= 50:
                    return "Хороший", "Комфортные условия для пеших маршрутов и спорта на улице."
                if val <= 85:
                    return "Умеренный", "Чувствительным людям лучше сократить интенсивные тренировки у магистралей."
                if val <= 130:
                    return "Повышенный", "Проветривайте помещения кратковременно, выберите парк или крытый спорткомплекс."
                return "Высокий", "Рекомендуется маска при длительном нахождении на улице."

            try:
                req = urllib.request.Request(
                    "https://air-quality-api.open-meteo.com/v1/air-quality?latitude=51.1694&longitude=71.4491&current=pm2_5,pm10,nitrogen_dioxide,european_aqi",
                    headers={"User-Agent": "QALA-Python/1.0"},
                )
                with urllib.request.urlopen(req, timeout=4) as resp:
                    cur = json.loads(resp.read().decode("utf-8")).get("current") or {}
                aqi = max(5, round(cur.get("european_aqi") or 28))
                lvl, adv = classify_aq(aqi)
                self._send_json(200, {
                    "aqi": aqi,
                    "level": lvl,
                    "pm25": round(float(cur.get("pm2_5") or 9.4), 1),
                    "pm10": round(float(cur.get("pm10") or 18.2), 1),
                    "no2": round(float(cur.get("nitrogen_dioxide") or 14.5), 1),
                    "advice": adv,
                    "updatedAt": datetime.now(timezone.utc).isoformat(),
                    "isLive": True,
                })
            except Exception:
                lvl, adv = classify_aq(29)
                self._send_json(200, {
                    "aqi": 29,
                    "level": lvl,
                    "pm25": 9.8,
                    "pm10": 19.4,
                    "no2": 15.2,
                    "advice": adv,
                    "updatedAt": datetime.now(timezone.utc).isoformat(),
                    "isLive": False,
                })
            return

        if path == "/api/prayer-times":
            now = datetime.now()
            date_lbl = now.strftime("%d.%m.%Y")
            ast_hm = (datetime.now(timezone.utc) + timedelta(hours=5)).strftime("%H:%M")

            def next_p(tm: dict[str, str]) -> str:
                for lbl, key in [("Фаджр", "fajr"), ("Восход", "sunrise"), ("Зухр", "dhuhr"), ("Аср", "asr"), ("Магриб", "maghrib"), ("Иша", "isha")]:
                    if tm[key] > ast_hm:
                        return f"{lbl} · {tm[key]}"
                return f"Фаджр · {tm['fajr']}"

            try:
                req = urllib.request.Request(
                    f"https://api.aladhan.com/v1/timings/{now.strftime('%d-%m-%Y')}?latitude=51.1694&longitude=71.4491&method=3",
                    headers={"User-Agent": "QALA-Python/1.0"},
                )
                with urllib.request.urlopen(req, timeout=4) as resp:
                    tm = (json.loads(resp.read().decode("utf-8")).get("data") or {}).get("timings") or {}
                out = {
                    "fajr": str(tm.get("Fajr") or "05:00")[:5],
                    "sunrise": str(tm.get("Sunrise") or "06:30")[:5],
                    "dhuhr": str(tm.get("Dhuhr") or "12:15")[:5],
                    "asr": str(tm.get("Asr") or "15:30")[:5],
                    "maghrib": str(tm.get("Maghrib") or "18:10")[:5],
                    "isha": str(tm.get("Isha") or "19:40")[:5],
                }
                self._send_json(200, {"date": date_lbl, "city": "Астана", **out, "nextPrayer": next_p(out), "isLive": True})
            except Exception:
                out = {"fajr": "04:46", "sunrise": "06:24", "dhuhr": "12:16", "asr": "15:36", "maghrib": "18:08", "isha": "19:38"}
                self._send_json(200, {"date": date_lbl, "city": "Астана", **out, "nextPrayer": next_p(out), "isLive": False})
            return

        if path == "/api/ikomek":
            with DB_LOCK:
                conn = get_db()
                rows = conn.execute("SELECT * FROM ikomek_reports ORDER BY datetime(created_at) DESC LIMIT 40").fetchall()
                conn.close()
            self._send_json(200, {
                "reports": [
                    {"id": r["id"], "category": r["category"], "title": r["title"], "address": r["address"], "lat": r["lat"], "lng": r["lng"], "status": r["status"], "createdAt": r["created_at"]}
                    for r in rows
                ]
            })
            return

        if path == "/api/garage":
            with DB_LOCK:
                conn = get_db()
                rows = conn.execute("SELECT * FROM garage_vehicles ORDER BY datetime(created_at) DESC").fetchall()
                conn.close()
            self._send_json(200, {
                "vehicles": [
                    {
                        "id": r["id"], "plate": r["plate"], "model": r["model"], "year": r["year"],
                        "mileageKm": r["mileage_km"], "techInspectionDate": r["tech_inspection_date"],
                        "insuranceDate": r["insurance_date"], "tireSeason": r["tire_season"],
                        "nextOilChangeKm": r["next_oil_change_km"], "createdAt": r["created_at"],
                    }
                    for r in rows
                ]
            })
            return

        if path == "/api/map/notes":
            with DB_LOCK:
                conn = get_db()
                rows = conn.execute("SELECT * FROM map_notes ORDER BY datetime(created_at) DESC").fetchall()
                conn.close()
            self._send_json(200, {
                "notes": [
                    {"id": r["id"], "title": r["title"], "note": r["note"], "kind": r["kind"], "rating": r["rating"], "address": r["address"], "lat": r["lat"], "lng": r["lng"], "createdAt": r["created_at"]}
                    for r in rows
                ]
            })
            return

        if path == "/api/backup/export":
            with DB_LOCK:
                conn = get_db()
                prof = conn.execute("SELECT * FROM profile WHERE id = 1").fetchone()
                data = {
                    "exportedAt": datetime.now(timezone.utc).isoformat(),
                    "app": "QALA Astana",
                    "profile": dict(prof) if prof else None,
                    "plans": [dict(r) for r in conn.execute("SELECT * FROM plans").fetchall()],
                    "reminders": [dict(r) for r in conn.execute("SELECT * FROM reminders").fetchall()],
                    "wallet_transactions": [dict(r) for r in conn.execute("SELECT * FROM wallet_transactions").fetchall()],
                    "map_bookmarks": [dict(r) for r in conn.execute("SELECT * FROM map_bookmarks").fetchall()],
                    "map_notes": [dict(r) for r in conn.execute("SELECT * FROM map_notes").fetchall()],
                    "garage_vehicles": [dict(r) for r in conn.execute("SELECT * FROM garage_vehicles").fetchall()],
                    "ikomek_reports": [dict(r) for r in conn.execute("SELECT * FROM ikomek_reports").fetchall()],
                    "utility_readings": [dict(r) for r in conn.execute("SELECT * FROM utility_readings").fetchall()],
                }
                conn.close()
            self._send_json(200, data)
            return

        if path == "/api/qalakarta/stats":
            store = get_qalakarta_store()
            self._send_json(200, store["stats"])
            return

        if path == "/api/qalakarta/viewport":
            try:
                min_lat = float(qs.get("minLat", [str(ASTANA_CENTER[0] - 0.03)])[0])
                max_lat = float(qs.get("maxLat", [str(ASTANA_CENTER[0] + 0.03)])[0])
                min_lng = float(qs.get("minLng", [str(ASTANA_CENTER[1] - 0.05)])[0])
                max_lng = float(qs.get("maxLng", [str(ASTANA_CENTER[1] + 0.05)])[0])
                zoom = float(qs.get("zoom", ["13"])[0])
            except ValueError:
                self._send_json(400, {"error": "Некорректные границы области"})
                return
            inc_b = qs.get("buildings", ["1"])[0] != "0"
            inc_s = qs.get("signs", ["1"])[0] != "0"
            inc_p = qs.get("places", ["1"])[0] != "0"
            self._send_json(
                200,
                query_qalakarta_viewport(min_lat, max_lat, min_lng, max_lng, zoom, inc_b, inc_s, inc_p),
            )
            return

        # Serve Vite static build (dist/) with SPA fallback
        self._serve_static(path)

    def _legacy_POST(self) -> None:
        path = urllib.parse.urlparse(self.path).path
        body = self._read_json()

        if path == "/api/tv/channels":
            name = str(body.get("name", "")).strip()
            stream_url = str(body.get("streamUrl", "")).strip()
            if not name or not re.match(r"^https?://", stream_url, re.I):
                self._send_json(400, {"error": "Укажите название канала и URL http(s)://"})
                return
            ch_id = f"tv-{int(time.time() * 1000)}"
            now_iso = datetime.now(timezone.utc).isoformat()
            q = body.get("qualityStreams") or {}
            with DB_LOCK:
                conn = get_db()
                max_o = conn.execute("SELECT COALESCE(MAX(sort_order), 0) FROM tv_channels").fetchone()[0] or 0
                conn.execute(
                    """
                    INSERT INTO tv_channels (
                      id, name, category, current_show, next_show, accent_color,
                      stream_url, logo_url, quality_auto, quality_720, quality_1080,
                      is_regional, source_m3u, is_active, sort_order, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'admin-manual', 1, ?, ?)
                    """,
                    (
                        ch_id,
                        name,
                        str(body.get("category") or "ТВ").strip(),
                        str(body.get("currentShow") or "Прямой эфир").strip(),
                        str(body.get("nextShow") or "Программа передач").strip(),
                        str(body.get("accentColor") or ACCENT_PALETTE[max_o % len(ACCENT_PALETTE)]),
                        stream_url,
                        str(body.get("logoUrl") or "").strip(),
                        str(q.get("auto") or "").strip(),
                        str(q.get("720p") or "").strip(),
                        str(q.get("1080p") or "").strip(),
                        1 if body.get("isRegional") else 0,
                        max_o + 1,
                        now_iso,
                    ),
                )
                conn.commit()
                row = conn.execute("SELECT * FROM tv_channels WHERE id = ?", (ch_id,)).fetchone()
                conn.close()
            self._send_json(201, {"channel": map_tv_row(row)})
            return

        if path == "/api/tv/m3u/import":
            url = str(body.get("url") or "").strip()
            raw_content = str(body.get("rawContent") or "").strip()
            name = str(body.get("name") or "").strip() or (url and "M3U плейлист" or "Локальный M3U")
            if not url and not raw_content:
                self._send_json(400, {"error": "Укажите ссылку M3U или текст #EXTM3U"})
                return
            text_to_parse = raw_content
            if not text_to_parse:
                safe = is_safe_external_url(url)
                if not safe:
                    self._send_json(400, {"error": "Некорректная ссылка M3U"})
                    return
                try:
                    req = urllib.request.Request(safe, headers={"User-Agent": "QALA-Python/1.0"})
                    with urllib.request.urlopen(req, timeout=10) as resp:
                        text_to_parse = resp.read().decode("utf-8", errors="replace")
                except Exception as exc:
                    self._send_json(502, {"error": f"Ошибка загрузки M3U: {exc}"})
                    return
            parsed = parse_m3u_content(text_to_parse, name)
            if not parsed:
                self._send_json(400, {"error": "Потоки http/https не найдены в M3U"})
                return
            src_id = save_m3u_channels(f"m3u-{int(time.time() * 1000)}", name, url, parsed)
            self._send_json(200, {"ok": True, "sourceId": src_id, "importedCount": len(parsed)})
            return

        if path == "/api/tv/m3u/import-kz-free":
            kz_url = "https://iptv-org.github.io/iptv/countries/kz.m3u"
            try:
                req = urllib.request.Request(kz_url, headers={"User-Agent": "QALA-Python/1.0"})
                with urllib.request.urlopen(req, timeout=10) as resp:
                    text = resp.read().decode("utf-8", errors="replace")
                parsed = parse_m3u_content(text, "Казахстан Free IPTV")
                if not parsed:
                    raise ValueError("Empty KZ playlist")
                src_id = save_m3u_channels("m3u-kz-free", "Казахстан Free IPTV (iptv-org)", kz_url, parsed)
                self._send_json(200, {"ok": True, "sourceId": src_id, "importedCount": len(parsed), "isLive": True})
            except Exception:
                src_id = save_m3u_channels("m3u-kz-free", "Казахстан Free IPTV (база)", kz_url, SEED_KZ_CHANNELS)
                self._send_json(200, {"ok": True, "sourceId": src_id, "importedCount": len(SEED_KZ_CHANNELS), "isLive": False})
            return

        if path == "/api/route":
            points = body.get("points") or []
            if len(points) < 2:
                self._send_json(400, {"error": "Нужно минимум 2 точки"})
                return
            # Жол бойынша маршрут: OSRM (OpenStreetMap). Байланыс жоқ болса — түзу сызық, isLiveOsrm=False
            try:
                coords = ";".join(f"{float(p[1]):.6f},{float(p[0]):.6f}" for p in points[:6])
                req = urllib.request.Request(
                    f"https://router.project-osrm.org/route/v1/driving/{coords}?overview=full&geometries=geojson",
                    headers={"User-Agent": "QALA/1.0 (Astana city app)"},
                )
                with urllib.request.urlopen(req, timeout=8) as resp:
                    osrm = json.loads(resp.read().decode("utf-8"))
                route = (osrm.get("routes") or [None])[0]
                if osrm.get("code") != "Ok" or not route:
                    raise ValueError(osrm.get("code"))
                hour = datetime.now().hour
                rush = 1.35 if (8 <= hour <= 10 or 17 <= hour <= 20) else 1.1  # OSRM — бос жол уақыты; қала қозғалысына түзету
                self._send_json(200, {
                    "distanceKm": round(route["distance"] / 1000, 1),
                    "durationMin": max(1, round(route["duration"] / 60 * rush)),
                    "coordinates": [[c[1], c[0]] for c in route["geometry"]["coordinates"]],
                    "isLiveOsrm": True,
                })
            except Exception:
                km = sum(haversine_km(tuple(points[i]), tuple(points[i + 1])) for i in range(len(points) - 1))
                self._send_json(200, {"distanceKm": round(km * 1.25, 1), "durationMin": max(3, round(km * 2.5)), "coordinates": points, "isLiveOsrm": False})
            return

        if path == "/api/reminders":
            title = str(body.get("title") or "").strip()
            if not title:
                self._send_json(400, {"error": "Введите текст напоминания"})
                return
            rid = f"rem-{int(time.time() * 1000)}"
            now_iso = datetime.now(timezone.utc).isoformat()
            with DB_LOCK:
                conn = get_db()
                conn.execute(
                    "INSERT INTO reminders (id, title, remind_at, category, done, created_at) VALUES (?, ?, ?, ?, 0, ?)",
                    (rid, title, str(body.get("remindAt") or "Сегодня").strip(), str(body.get("category") or "Город").strip(), now_iso),
                )
                conn.commit()
                conn.close()
            self._send_json(201, {"id": rid})
            return

        if path == "/api/tv/favorites":
            ch_id = str(body.get("channelId") or "").strip()
            if not ch_id:
                self._send_json(400, {"error": "channelId required"})
                return
            with DB_LOCK:
                conn = get_db()
                conn.execute("INSERT OR REPLACE INTO tv_favorites (channel_id, added_at) VALUES (?, ?)", (ch_id, datetime.now(timezone.utc).isoformat()))
                conn.commit()
                conn.close()
            self._send_json(200, {"ok": True})
            return

        if path == "/api/tv/history":
            ch_id = str(body.get("channelId") or "").strip()
            if not ch_id:
                self._send_json(400, {"error": "channelId required"})
                return
            with DB_LOCK:
                conn = get_db()
                conn.execute("INSERT OR REPLACE INTO tv_history (channel_id, watched_at) VALUES (?, ?)", (ch_id, datetime.now(timezone.utc).isoformat()))
                conn.commit()
                conn.close()
            self._send_json(200, {"ok": True})
            return

        if path == "/api/admin/pin/verify":
            pin = str(body.get("pin") or "").strip()
            with DB_LOCK:
                conn = get_db()
                row = conn.execute("SELECT value FROM app_settings WHERE key = 'admin_pin'").fetchone()
                conn.close()
            saved = row["value"] if row else "1234"
            if pin == saved:
                self._send_json(200, {"ok": True})
            else:
                self._send_json(401, {"ok": False, "error": "Неверный PIN-код"})
            return

        if path == "/api/map/bookmarks":
            label = str(body.get("label") or "").strip()
            address = str(body.get("address") or "Астана").strip()
            kind = str(body.get("kind") or "favorite")
            if kind not in ("home", "work", "parking", "favorite"):
                kind = "favorite"
            try:
                lat = float(body.get("lat"))
                lng = float(body.get("lng"))
            except Exception:
                self._send_json(400, {"error": "Укажите название и корректные координаты"})
                return
            if not label:
                self._send_json(400, {"error": "Укажите название и корректные координаты"})
                return
            bid = f"bm-{int(time.time() * 1000)}"
            now_iso = datetime.now(timezone.utc).isoformat()
            with DB_LOCK:
                conn = get_db()
                conn.execute(
                    "INSERT INTO map_bookmarks (id, label, kind, address, lat, lng, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (bid, label, kind, address, lat, lng, now_iso),
                )
                conn.commit()
                conn.close()
            self._send_json(201, {
                "bookmark": {
                    "id": bid,
                    "label": label,
                    "kind": kind,
                    "address": address,
                    "lat": lat,
                    "lng": lng,
                    "createdAt": now_iso,
                }
            })
            return

        if path == "/api/cinema/seats/book":
            session_key = str(body.get("sessionKey") or "").strip()
            ticket_type = str(body.get("ticketType") or "Взрослый").strip() or "Взрослый"
            raw_seats = body.get("seats") if isinstance(body.get("seats"), list) else []
            valid_seats = list(dict.fromkeys(
                s for s in (str(x).strip().upper() for x in raw_seats) if re.match(r"^[A-G](10|[1-9])$", s)
            ))
            if not session_key or not valid_seats:
                self._send_json(400, {"error": "Выберите хотя бы одно место для бронирования"})
                return
            with DB_LOCK:
                conn = get_db()
                rows = conn.execute("SELECT seat_id FROM cinema_booked_seats WHERE session_key = ?", (session_key,)).fetchall()
                existing_set = set(get_baseline_booked_seats(session_key)) | {r["seat_id"] for r in rows}
                conflict = [s for s in valid_seats if s in existing_set]
                if conflict:
                    conn.close()
                    self._send_json(409, {"error": f"Места {', '.join(conflict)} уже заняты", "conflict": conflict})
                    return
                now_iso = datetime.now(timezone.utc).isoformat()
                for s in valid_seats:
                    conn.execute(
                        "INSERT INTO cinema_booked_seats (session_key, seat_id, ticket_type, booked_at) VALUES (?, ?, ?, ?)",
                        (session_key, s, ticket_type, now_iso),
                    )
                conn.commit()
                conn.close()
            self._send_json(201, {"ok": True, "bookedSeats": list(existing_set | set(valid_seats)), "reserved": valid_seats})
            return

        if path == "/api/cinema/tickets":
            movie_title = str(body.get("movieTitle") or "").strip()
            seats = body.get("seats") if isinstance(body.get("seats"), list) else []
            if not movie_title or not seats:
                self._send_json(400, {"error": "Укажите фильм и выбранные места"})
                return
            tid = f"tkt-{int(time.time() * 1000)}"
            now_iso = datetime.now(timezone.utc).isoformat()
            code = str(body.get("code") or f"QINO-{tid[-4:]}").strip()
            skey = str(body.get("sessionKey") or tid)
            cname = str(body.get("cinemaName") or "Кинотеатр Астаны").strip()
            hname = str(body.get("hallName") or "Зал 1").strip()
            tlabel = str(body.get("time") or "19:00").strip()
            ttype = str(body.get("ticketType") or "Взрослый").strip()
            tprice = int(body.get("totalPrice") or 0)
            with DB_LOCK:
                conn = get_db()
                conn.execute(
                    """
                    INSERT INTO cinema_tickets (
                      id, session_key, movie_title, cinema_name, hall_name, time_label,
                      seats_json, ticket_type, total_price, code, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (tid, skey, movie_title, cname, hname, tlabel, json.dumps(seats, ensure_ascii=False), ttype, tprice, code, now_iso),
                )
                conn.commit()
                conn.close()
            self._send_json(201, {
                "ticket": {
                    "id": tid,
                    "sessionKey": skey,
                    "movieTitle": movie_title,
                    "cinemaName": cname,
                    "hallName": hname,
                    "time": tlabel,
                    "seats": seats,
                    "ticketType": ttype,
                    "totalPrice": tprice,
                    "code": code,
                    "createdAt": now_iso,
                }
            })
            return

        if path == "/api/map/routes/history":
            fname = str(body.get("fromName") or "").strip()
            tname = str(body.get("toName") or "").strip()
            if not fname or not tname:
                self._send_json(400, {"error": "Некорректные данные маршрута"})
                return
            rid = f"rh-{int(time.time() * 1000)}"
            now_iso = datetime.now(timezone.utc).isoformat()
            with DB_LOCK:
                conn = get_db()
                conn.execute(
                    """
                    INSERT INTO route_history (
                      id, from_name, to_name, via_name, from_lat, from_lng, to_lat, to_lng,
                      via_lat, via_lng, distance_km, duration_min, mode, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        rid,
                        fname,
                        tname,
                        str(body.get("viaName") or "").strip(),
                        float(body.get("fromLat") or ASTANA_CENTER[0]),
                        float(body.get("fromLng") or ASTANA_CENTER[1]),
                        float(body.get("toLat") or ASTANA_CENTER[0]),
                        float(body.get("toLng") or ASTANA_CENTER[1]),
                        float(body["viaLat"]) if body.get("viaLat") is not None else None,
                        float(body["viaLng"]) if body.get("viaLng") is not None else None,
                        float(body.get("distanceKm") or 0),
                        int(body.get("durationMin") or 0),
                        str(body.get("mode") or "taxi"),
                        now_iso,
                    ),
                )
                conn.execute("DELETE FROM route_history WHERE id NOT IN (SELECT id FROM route_history ORDER BY datetime(created_at) DESC LIMIT 12)")
                conn.commit()
                conn.close()
            self._send_json(201, {"id": rid})
            return

        if path == "/api/parking/sessions":
            title = str(body.get("parkingTitle") or "Парковка ЦОДД Астана").strip()
            zone = str(body.get("zone") or "Центр").strip()
            price_hr = max(0, int(body.get("pricePerHour") if body.get("pricePerHour") is not None else 100))
            dur_min = max(15, int(body.get("durationMin") if body.get("durationMin") is not None else 60))
            total_price = round((price_hr * dur_min) / 60)
            now_dt = datetime.now(timezone.utc)
            ends_dt = now_dt + timedelta(minutes=dur_min)
            pid = f"park-{int(time.time() * 1000)}"
            with DB_LOCK:
                conn = get_db()
                conn.execute("UPDATE parking_sessions SET active = 0 WHERE active = 1")
                conn.execute(
                    """
                    INSERT INTO parking_sessions (id, parking_title, zone, price_per_hour, duration_min, total_price, started_at, ends_at, active)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1)
                    """,
                    (pid, title, zone, price_hr, dur_min, total_price, now_dt.isoformat(), ends_dt.isoformat()),
                )
                if total_price > 0:
                    conn.execute(
                        "INSERT INTO wallet_transactions (id, title, category, amount, created_at) VALUES (?, ?, 'Транспорт', ?, ?)",
                        (f"tx-park-{int(time.time() * 1000)}", f"Парковка ЦОДД ({title}, {dur_min} мин)", total_price, now_dt.isoformat()),
                    )
                conn.commit()
                conn.close()
            self._send_json(201, {
                "session": {
                    "id": pid,
                    "parkingTitle": title,
                    "zone": zone,
                    "pricePerHour": price_hr,
                    "durationMin": dur_min,
                    "totalPrice": total_price,
                    "startedAt": now_dt.isoformat(),
                    "endsAt": ends_dt.isoformat(),
                    "active": True,
                }
            })
            return

        if path == "/api/utilities":
            uid = f"util-{int(time.time() * 1000)}"
            now_iso = datetime.now(timezone.utc).isoformat()
            period = str(body.get("period") or "Текущий месяц").strip()
            total_kzt = max(0, round(float(body.get("totalKzt") or 0)))
            with DB_LOCK:
                conn = get_db()
                conn.execute(
                    "INSERT INTO utility_readings (id, period, cold_water, hot_water, electricity_kwh, heating_area, total_kzt, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        uid,
                        period,
                        float(body.get("coldWater") or 0),
                        float(body.get("hotWater") or 0),
                        float(body.get("electricityKwh") or 0),
                        float(body.get("heatingArea") or 0),
                        total_kzt,
                        now_iso,
                    ),
                )
                if body.get("logToWallet") and total_kzt > 0:
                    conn.execute(
                        "INSERT INTO wallet_transactions (id, title, category, amount, created_at) VALUES (?, ?, 'Другое', ?, ?)",
                        (f"tx-util-{int(time.time() * 1000)}", f"ЖКХ Астана ({period})", total_kzt, now_iso),
                    )
                conn.commit()
                conn.close()
            self._send_json(201, {"id": uid})
            return

        if path == "/api/avtobys":
            action = body.get("action")
            now_iso = datetime.now(timezone.utc).isoformat()
            with DB_LOCK:
                conn = get_db()
                bal_row = conn.execute("SELECT value FROM app_settings WHERE key = 'avtobys_balance'").fetchone()
                card_row = conn.execute("SELECT value FROM app_settings WHERE key = 'avtobys_card'").fetchone()
                trips_row = conn.execute("SELECT value FROM app_settings WHERE key = 'avtobys_trips'").fetchone()
                balance = int(float(bal_row["value"]) if bal_row else 2200)
                try:
                    trips = json.loads(trips_row["value"] if trips_row else "[]")
                except Exception:
                    trips = []
                if action == "topup":
                    balance += max(100, round(float(body.get("amount") or 1000)))
                else:
                    fare = max(55, round(float(body.get("amount") or 110)))
                    if balance < fare:
                        conn.close()
                        self._send_json(400, {"error": "Недостаточно средств на карте Avtobys"})
                        return
                    balance -= fare
                    bus_num = str(body.get("busNumber") or "10").strip()
                    route_title = str(body.get("routeTitle") or f"Автобус №{bus_num}").strip()
                    trips = [{"id": f"avt-{int(time.time() * 1000)}", "busNumber": bus_num, "routeTitle": route_title, "fare": fare, "createdAt": now_iso}, *trips][:15]
                    conn.execute(
                        "INSERT INTO wallet_transactions (id, title, category, amount, created_at) VALUES (?, ?, 'Транспорт', ?, ?)",
                        (f"tx-avt-{int(time.time() * 1000)}", f"Avtobys: автобус №{bus_num}", fare, now_iso),
                    )
                conn.execute("INSERT OR REPLACE INTO app_settings (key, value) VALUES ('avtobys_balance', ?)", (str(balance),))
                conn.execute("INSERT OR REPLACE INTO app_settings (key, value) VALUES ('avtobys_trips', ?)", (json.dumps(trips, ensure_ascii=False),))
                conn.commit()
                conn.close()
            self._send_json(200, {
                "balance": balance,
                "cardNumber": card_row["value"] if card_row else "9643 1084 5512 0194",
                "trips": trips,
            })
            return

        if path == "/api/wallet":
            title = str(body.get("title") or "").strip()
            amount = int(body.get("amount") or 0)
            if not title or not amount:
                self._send_json(400, {"error": "Укажите назначение и сумму"})
                return
            tid = f"tx-{int(time.time() * 1000)}"
            with DB_LOCK:
                conn = get_db()
                conn.execute(
                    "INSERT INTO wallet_transactions (id, title, category, amount, created_at) VALUES (?, ?, ?, ?, ?)",
                    (tid, title, str(body.get("category") or "Другое"), amount, datetime.now(timezone.utc).isoformat()),
                )
                conn.commit()
                conn.close()
            self._send_json(201, {"id": tid})
            return

        if path == "/api/plans":
            title = str(body.get("title") or "").strip()
            if not title:
                self._send_json(400, {"error": "Укажите текст напоминания"})
                return
            pid = f"plan-{int(time.time() * 1000)}"
            with DB_LOCK:
                conn = get_db()
                conn.execute(
                    "INSERT INTO plans (id, title, date_label, completed, created_at) VALUES (?, ?, ?, 0, ?)",
                    (pid, title, str(body.get("dateLabel") or "Сегодня"), datetime.now(timezone.utc).isoformat()),
                )
                conn.commit()
                conn.close()
            self._send_json(201, {"id": pid})
            return

        if path == "/api/apartments":
            addr = str(body.get("address") or "").strip()
            price = int(body.get("price") or 0)
            if not addr or not price:
                self._send_json(400, {"error": "Укажите адрес и цену"})
                return
            aid = f"apt-custom-{int(time.time() * 1000)}"
            rooms = int(body.get("rooms") or 1)
            area = float(body.get("area") or 38)
            floor = str(body.get("floor") or "5/12 эт.")
            title = str(body.get("title") or f"{rooms}-комн. квартира, {area:g} м², {floor}")
            today = datetime.now().strftime("%d.%m.%Y")
            with DB_LOCK:
                conn = get_db()
                conn.execute(
                    """
                    INSERT INTO apartments (
                      id, title, rent_type, rooms, area, floor, price, address, district,
                      source, lat, lng, added_at, is_favorite, is_hidden, is_custom, description
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'Qala', ?, ?, ?, 0, 0, 1, ?)
                    """,
                    (
                        aid,
                        title,
                        str(body.get("rentType") or "Аренда"),
                        rooms,
                        area,
                        floor,
                        price,
                        addr,
                        str(body.get("district") or "Есиль"),
                        float(body.get("lat") or ASTANA_CENTER[0]),
                        float(body.get("lng") or ASTANA_CENTER[1]),
                        today,
                        str(body.get("description") or "Добавлено пользователем Qala Үй"),
                    ),
                )
                conn.commit()
                conn.close()
            self._send_json(201, {"id": aid})
            return

        if path == "/api/ikomek":
            title = str(body.get("title") or "").strip()
            if not title:
                self._send_json(400, {"error": "Опишите городскую проблему для заявки в iKomek 109"})
                return
            iid = f"ik-{int(time.time() * 1000)}"
            now_iso = datetime.now(timezone.utc).isoformat()
            cat = str(body.get("category") or "Дороги").strip()
            addr = str(body.get("address") or "Астана, Есильский район").strip()
            lat = float(body.get("lat") if body.get("lat") is not None else ASTANA_CENTER[0])
            lng = float(body.get("lng") if body.get("lng") is not None else ASTANA_CENTER[1])
            with DB_LOCK:
                conn = get_db()
                conn.execute(
                    "INSERT INTO ikomek_reports (id, category, title, address, lat, lng, status, created_at) VALUES (?, ?, ?, ?, ?, ?, 'Принято', ?)",
                    (iid, cat, title, addr, lat, lng, now_iso),
                )
                conn.commit()
                conn.close()
            self._send_json(201, {"report": {"id": iid, "category": cat, "title": title, "address": addr, "lat": lat, "lng": lng, "status": "Принято", "createdAt": now_iso}})
            return

        if path == "/api/garage":
            plate = str(body.get("plate") or "").strip().upper()
            model = str(body.get("model") or "").strip()
            if not plate or not model:
                self._send_json(400, {"error": "Укажите госномер и модель автомобиля"})
                return
            cid = f"car-{int(time.time() * 1000)}"
            now_iso = datetime.now(timezone.utc).isoformat()
            mileage = max(0, int(body.get("mileageKm") or 0))
            next_oil = max(mileage, int(body.get("nextOilChangeKm") or (mileage + 8000)))
            with DB_LOCK:
                conn = get_db()
                conn.execute(
                    "INSERT INTO garage_vehicles (id, plate, model, year, mileage_km, tech_inspection_date, insurance_date, tire_season, next_oil_change_km, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (cid, plate, model, int(body.get("year") or 2022), mileage, str(body.get("techInspectionDate") or "2027-04-15"), str(body.get("insuranceDate") or "2027-02-20"), str(body.get("tireSeason") or "Зима (шипы)"), next_oil, now_iso),
                )
                conn.commit()
                conn.close()
            self._send_json(201, {"id": cid})
            return

        if path == "/api/map/notes":
            title = str(body.get("title") or "").strip()
            try:
                lat = float(body.get("lat"))
                lng = float(body.get("lng"))
            except Exception:
                self._send_json(400, {"error": "Укажите название и координаты точки"})
                return
            if not title:
                self._send_json(400, {"error": "Укажите название и координаты точки"})
                return
            kind = str(body.get("kind") or "note")
            if kind not in ("note", "parked_car", "family_zone"):
                kind = "note"
            nid = f"mn-{int(time.time() * 1000)}"
            now_iso = datetime.now(timezone.utc).isoformat()
            rating = min(5, max(1, round(float(body.get("rating") or 5))))
            addr = str(body.get("address") or "Астана").strip()
            note = str(body.get("note") or "").strip()
            with DB_LOCK:
                conn = get_db()
                if kind == "parked_car":
                    conn.execute("DELETE FROM map_notes WHERE kind = 'parked_car'")
                conn.execute(
                    "INSERT INTO map_notes (id, title, note, kind, rating, address, lat, lng, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (nid, title, note, kind, rating, addr, lat, lng, now_iso),
                )
                conn.commit()
                conn.close()
            self._send_json(201, {"item": {"id": nid, "title": title, "note": note, "kind": kind, "rating": rating, "address": addr, "lat": lat, "lng": lng, "createdAt": now_iso}})
            return

        if path == "/api/backup/restore":
            if not isinstance(body, dict) or body.get("app") != "QALA Astana":
                self._send_json(400, {"error": "Некорректный формат резервной копии QALA"})
                return
            restored = 0
            now_iso = datetime.now(timezone.utc).isoformat()
            with DB_LOCK:
                conn = get_db()
                for r in body.get("reminders") or []:
                    if isinstance(r, dict) and r.get("id") and r.get("title"):
                        conn.execute("INSERT OR IGNORE INTO reminders (id, title, remind_at, category, done, created_at) VALUES (?, ?, ?, ?, ?, ?)", (r["id"], r["title"], r.get("remind_at") or "Сегодня", r.get("category") or "Город", int(r.get("done") or 0), r.get("created_at") or now_iso))
                        restored += 1
                for p in body.get("plans") or []:
                    if isinstance(p, dict) and p.get("id") and p.get("title"):
                        conn.execute("INSERT OR IGNORE INTO plans (id, title, date_label, completed, created_at) VALUES (?, ?, ?, ?, ?)", (p["id"], p["title"], p.get("date_label") or "Сегодня", int(p.get("completed") or 0), p.get("created_at") or now_iso))
                        restored += 1
                conn.commit()
                conn.close()
            self._send_json(200, {"ok": True, "restoredCount": restored})
            return

        self._send_json(404, {"error": "Not found"})

    def _legacy_PATCH(self) -> None:
        path = urllib.parse.urlparse(self.path).path
        body = self._read_json()

        if path.startswith("/api/reminders/"):
            rid = urllib.parse.unquote(path.split("/api/reminders/", 1)[1])
            done = 1 if body.get("done") else 0
            with DB_LOCK:
                conn = get_db()
                conn.execute("UPDATE reminders SET done = ? WHERE id = ?", (done, rid))
                conn.commit()
                conn.close()
            self._send_json(200, {"ok": True})
            return

        if path.startswith("/api/parking/sessions/"):
            pid = urllib.parse.unquote(path.split("/api/parking/sessions/", 1)[1])
            with DB_LOCK:
                conn = get_db()
                row = conn.execute("SELECT * FROM parking_sessions WHERE id = ?", (pid,)).fetchone()
                if not row:
                    conn.close()
                    self._send_json(404, {"error": "Сессия не найдена"})
                    return
                if body.get("action") == "stop":
                    conn.execute("UPDATE parking_sessions SET active = 0 WHERE id = ?", (pid,))
                    conn.commit()
                    conn.close()
                    self._send_json(200, {"ok": True})
                    return
                add_min = max(15, int(body.get("extraMin") or 30))
                prev_end = datetime.fromisoformat(str(row["ends_at"]).replace("Z", "+00:00"))
                base_dt = max(datetime.now(timezone.utc), prev_end)
                next_end = (base_dt + timedelta(minutes=add_min)).isoformat()
                extra_fee = round((int(row["price_per_hour"]) * add_min) / 60)
                next_dur = int(row["duration_min"]) + add_min
                next_tot = int(row["total_price"]) + extra_fee
                conn.execute(
                    "UPDATE parking_sessions SET duration_min = ?, total_price = ?, ends_at = ? WHERE id = ?",
                    (next_dur, next_tot, next_end, pid),
                )
                if extra_fee > 0:
                    conn.execute(
                        "INSERT INTO wallet_transactions (id, title, category, amount, created_at) VALUES (?, ?, 'Транспорт', ?, ?)",
                        (f"tx-park-ext-{int(time.time() * 1000)}", f"Продление парковки (+{add_min} мин)", extra_fee, datetime.now(timezone.utc).isoformat()),
                    )
                conn.commit()
                conn.close()
            self._send_json(200, {"ok": True, "endsAt": next_end, "durationMin": next_dur, "totalPrice": next_tot})
            return

        if path.startswith("/api/apartments/"):
            aid = urllib.parse.unquote(path.split("/api/apartments/", 1)[1])
            with DB_LOCK:
                conn = get_db()
                if "isFavorite" in body:
                    conn.execute("UPDATE apartments SET is_favorite = ? WHERE id = ?", (1 if body["isFavorite"] else 0, aid))
                if "isHidden" in body:
                    conn.execute("UPDATE apartments SET is_hidden = ? WHERE id = ?", (1 if body["isHidden"] else 0, aid))
                conn.commit()
                conn.close()
            self._send_json(200, {"ok": True})
            return

        if path.startswith("/api/plans/"):
            pid = urllib.parse.unquote(path.split("/api/plans/", 1)[1])
            if "completed" in body:
                with DB_LOCK:
                    conn = get_db()
                    conn.execute("UPDATE plans SET completed = ? WHERE id = ?", (1 if body["completed"] else 0, pid))
                    conn.commit()
                    conn.close()
            self._send_json(200, {"ok": True})
            return

        if path.startswith("/api/ikomek/"):
            iid = urllib.parse.unquote(path.split("/api/ikomek/", 1)[1])
            st = str(body.get("status") or "")
            if st in ("Принято", "В работе", "Решено"):
                with DB_LOCK:
                    conn = get_db()
                    conn.execute("UPDATE ikomek_reports SET status = ? WHERE id = ?", (st, iid))
                    conn.commit()
                    conn.close()
            self._send_json(200, {"ok": True})
            return

        self._send_json(404, {"error": "Not found"})

    def _legacy_PUT(self) -> None:
        path = urllib.parse.urlparse(self.path).path
        body = self._read_json()

        if path.startswith("/api/tv/channels/"):
            ch_id = urllib.parse.unquote(path.split("/api/tv/channels/", 1)[1])
            with DB_LOCK:
                conn = get_db()
                row = conn.execute("SELECT * FROM tv_channels WHERE id = ?", (ch_id,)).fetchone()
                if not row:
                    conn.close()
                    self._send_json(404, {"error": "Канал не найден"})
                    return
                is_active = 1 if body.get("isActive", bool(row["is_active"])) else 0
                is_regional = 1 if body.get("isRegional", bool(row["is_regional"])) else 0
                conn.execute(
                    "UPDATE tv_channels SET name = ?, category = ?, stream_url = ?, is_active = ?, is_regional = ? WHERE id = ?",
                    (
                        str(body.get("name", row["name"])).strip(),
                        str(body.get("category", row["category"])).strip(),
                        str(body.get("streamUrl", row["stream_url"])).strip(),
                        is_active,
                        is_regional,
                        ch_id,
                    ),
                )
                conn.commit()
                updated = conn.execute("SELECT * FROM tv_channels WHERE id = ?", (ch_id,)).fetchone()
                conn.close()
            self._send_json(200, {"channel": map_tv_row(updated)})
            return

        if path == "/api/profile":
            with DB_LOCK:
                conn = get_db()
                name = str(body.get("name") or "Амир").strip()
                conn.execute(
                    "UPDATE profile SET name = ?, city = ?, address = ?, phone = ?, email = ?, avatar_initial = ? WHERE id = 1",
                    (
                        name,
                        str(body.get("city") or "Астана").strip(),
                        str(body.get("address") or "").strip(),
                        str(body.get("phone") or "").strip(),
                        str(body.get("email") or "").strip(),
                        name[:1].upper() or "Q",
                    ),
                )
                conn.commit()
                conn.close()
            self._send_json(200, {"profile": body})
            return

        if path == "/api/admin/pin":
            cur_pin = str(body.get("currentPin") or "").strip()
            new_pin = str(body.get("newPin") or "").strip()
            with DB_LOCK:
                conn = get_db()
                row = conn.execute("SELECT value FROM app_settings WHERE key = 'admin_pin'").fetchone()
                saved = row["value"] if row else "1234"
                if cur_pin != saved:
                    conn.close()
                    self._send_json(401, {"error": "Текущий PIN-код указан неверно"})
                    return
                if not re.match(r"^\d{4,6}$", new_pin):
                    conn.close()
                    self._send_json(400, {"error": "Новый PIN должен состоять из 4–6 цифр"})
                    return
                conn.execute("INSERT OR REPLACE INTO app_settings (key, value) VALUES ('admin_pin', ?)", (new_pin,))
                conn.commit()
                conn.close()
            self._send_json(200, {"ok": True})
            return

        if path == "/api/settings":
            theme = "dark" if body.get("theme") == "dark" else "light"
            with DB_LOCK:
                conn = get_db()
                conn.execute("INSERT OR REPLACE INTO app_settings (key, value) VALUES ('theme', ?)", (theme,))
                conn.commit()
                conn.close()
            self._send_json(200, {"ok": True, "theme": theme})
            return

        if path == "/api/wallet/budget":
            budget = max(10000, round(float(body.get("budget") or 150000)))
            with DB_LOCK:
                conn = get_db()
                conn.execute("INSERT OR REPLACE INTO app_settings (key, value) VALUES ('wallet_budget', ?)", (str(budget),))
                conn.commit()
                conn.close()
            self._send_json(200, {"budget": budget})
            return

        self._send_json(404, {"error": "Not found"})

    def _legacy_DELETE(self) -> None:
        path = urllib.parse.urlparse(self.path).path
        if path.startswith("/api/tv/channels/"):
            ch_id = urllib.parse.unquote(path.split("/api/tv/channels/", 1)[1])
            with DB_LOCK:
                conn = get_db()
                conn.execute("DELETE FROM tv_channels WHERE id = ?", (ch_id,))
                conn.commit()
                conn.close()
            self._send_json(200, {"ok": True})
            return

        if path.startswith("/api/tv/m3u/"):
            src_id = urllib.parse.unquote(path.split("/api/tv/m3u/", 1)[1])
            with DB_LOCK:
                conn = get_db()
                conn.execute("DELETE FROM tv_channels WHERE source_m3u = ?", (src_id,))
                conn.execute("DELETE FROM m3u_sources WHERE id = ?", (src_id,))
                conn.commit()
                conn.close()
            self._send_json(200, {"ok": True})
            return

        if path.startswith("/api/tv/favorites/"):
            ch_id = urllib.parse.unquote(path.split("/api/tv/favorites/", 1)[1])
            with DB_LOCK:
                conn = get_db()
                conn.execute("DELETE FROM tv_favorites WHERE channel_id = ?", (ch_id,))
                conn.commit()
                conn.close()
            self._send_json(200, {"ok": True})
            return

        if path.startswith("/api/reminders/"):
            rid = urllib.parse.unquote(path.split("/api/reminders/", 1)[1])
            with DB_LOCK:
                conn = get_db()
                conn.execute("DELETE FROM reminders WHERE id = ?", (rid,))
                conn.commit()
                conn.close()
            self._send_json(200, {"ok": True})
            return

        if path.startswith("/api/map/bookmarks/"):
            bid = urllib.parse.unquote(path.split("/api/map/bookmarks/", 1)[1])
            with DB_LOCK:
                conn = get_db()
                conn.execute("DELETE FROM map_bookmarks WHERE id = ?", (bid,))
                conn.commit()
                conn.close()
            self._send_json(200, {"ok": True})
            return

        if path == "/api/map/routes/history":
            with DB_LOCK:
                conn = get_db()
                conn.execute("DELETE FROM route_history")
                conn.commit()
                conn.close()
            self._send_json(200, {"ok": True})
            return

        if path.startswith("/api/utilities/"):
            uid = urllib.parse.unquote(path.split("/api/utilities/", 1)[1])
            with DB_LOCK:
                conn = get_db()
                conn.execute("DELETE FROM utility_readings WHERE id = ?", (uid,))
                conn.commit()
                conn.close()
            self._send_json(200, {"ok": True})
            return

        if path.startswith("/api/wallet/"):
            tid = urllib.parse.unquote(path.split("/api/wallet/", 1)[1])
            with DB_LOCK:
                conn = get_db()
                conn.execute("DELETE FROM wallet_transactions WHERE id = ?", (tid,))
                conn.commit()
                conn.close()
            self._send_json(200, {"ok": True})
            return

        if path.startswith("/api/plans/"):
            pid = urllib.parse.unquote(path.split("/api/plans/", 1)[1])
            with DB_LOCK:
                conn = get_db()
                conn.execute("DELETE FROM plans WHERE id = ?", (pid,))
                conn.commit()
                conn.close()
            self._send_json(200, {"ok": True})
            return

        if path.startswith("/api/apartments/"):
            aid = urllib.parse.unquote(path.split("/api/apartments/", 1)[1])
            with DB_LOCK:
                conn = get_db()
                conn.execute("DELETE FROM apartments WHERE id = ?", (aid,))
                conn.commit()
                conn.close()
            self._send_json(200, {"ok": True})
            return

        if path.startswith("/api/ikomek/"):
            iid = urllib.parse.unquote(path.split("/api/ikomek/", 1)[1])
            with DB_LOCK:
                conn = get_db()
                conn.execute("DELETE FROM ikomek_reports WHERE id = ?", (iid,))
                conn.commit()
                conn.close()
            self._send_json(200, {"ok": True})
            return

        if path.startswith("/api/garage/"):
            cid = urllib.parse.unquote(path.split("/api/garage/", 1)[1])
            with DB_LOCK:
                conn = get_db()
                conn.execute("DELETE FROM garage_vehicles WHERE id = ?", (cid,))
                conn.commit()
                conn.close()
            self._send_json(200, {"ok": True})
            return

        if path.startswith("/api/map/notes/"):
            nid = urllib.parse.unquote(path.split("/api/map/notes/", 1)[1])
            with DB_LOCK:
                conn = get_db()
                conn.execute("DELETE FROM map_notes WHERE id = ?", (nid,))
                conn.commit()
                conn.close()
            self._send_json(200, {"ok": True})
            return

        self._send_json(404, {"error": "Not found"})

    def _serve_static(self, req_path: str) -> None:
        if not DIST_DIR.exists():
            msg = "Сначала соберите фронтенд: npm run build".encode("utf-8")
            self.send_response(503)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Content-Length", str(len(msg)))
            self.end_headers()
            self.wfile.write(msg)
            return

        clean = req_path.lstrip("/")
        dist_root = DIST_DIR.resolve()  # dist — символдық сілтеме (prebuilt-dist); барлық жерде шешілген жолды қолданамыз
        candidate = (DIST_DIR / clean).resolve()
        if candidate.is_dir() and (candidate / "index.html").is_file():
            candidate = candidate / "index.html"  # /app/ → app/index.html (Qala App)
        if not str(candidate).startswith(str(dist_root)) or not candidate.is_file():
            candidate = (DIST_DIR / "index.html").resolve()

        ctype, _ = mimetypes.guess_type(str(candidate))
        ctype = ctype or "application/octet-stream"
        if ctype.startswith("text/") or ctype in ("application/javascript", "application/json", "image/svg+xml", "application/manifest+json"):
            ctype += "; charset=utf-8" if "charset" not in ctype else ""
        raw, gz, etag = _static_bytes(candidate)

        # Кэш: хэш атаулы /assets/* — бір жылға өзгермейді; index.html және sw.js — әрдайым тексеріледі
        rel = candidate.relative_to(dist_root).as_posix()
        if rel.startswith("assets/"):
            cache = "public, max-age=31536000, immutable"
        elif rel in ("index.html", "sw.js", "registerSW.js", "manifest.webmanifest") or rel.startswith("workbox-"):
            cache = "no-cache"
        else:
            cache = "public, max-age=86400"

        if self.headers.get("If-None-Match") == etag:
            self.send_response(304)
            self.send_header("ETag", etag)
            self.send_header("Cache-Control", cache)
            self.end_headers()
            return

        use_gz = gz is not None and "gzip" in (self.headers.get("Accept-Encoding") or "")
        data = gz if use_gz else raw
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", cache)
        self.send_header("ETag", etag)
        self.send_header("Vary", "Accept-Encoding")
        self.send_header("X-Content-Type-Options", "nosniff")
        if use_gz:
            self.send_header("Content-Encoding", "gzip")
        self.end_headers()
        self.wfile.write(data)


# Статикалық файлдар кэші: (жол, mtime) → (бастапқы, gzip, etag). Сығылған нұсқа бір рет есептеледі.
_STATIC_CACHE: dict[str, tuple[float, bytes, bytes | None, str]] = {}
_STATIC_LOCK = threading.Lock()
_COMPRESSIBLE = (".js", ".css", ".html", ".svg", ".json", ".webmanifest", ".txt", ".xml", ".map")


def _static_bytes(path: Path) -> tuple[bytes, bytes | None, str]:
    key = str(path)
    mtime = path.stat().st_mtime
    with _STATIC_LOCK:
        hit = _STATIC_CACHE.get(key)
        if hit and hit[0] == mtime:
            return hit[1], hit[2], hit[3]
    raw = path.read_bytes()
    gz = gzip.compress(raw, compresslevel=6, mtime=0) if path.suffix in _COMPRESSIBLE and len(raw) > 1024 else None
    etag = '"' + hashlib.sha1(raw).hexdigest()[:16] + '"'
    with _STATIC_LOCK:
        _STATIC_CACHE[key] = (mtime, raw, gz, etag)
    return raw, gz, etag

# =========================================================================== #
# QALA Жүйе: авторизация, жеке деректер және қосымша маршруттар
# =========================================================================== #
SYS_DB = SystemDB(DB_PATH, DB_LOCK)
SYSTEM = QalaSystem(SYS_DB, ROOT_DIR)

def archive_movie_search(query: str, limit: int = 10) -> list[dict[str, Any]]:
    from concurrent.futures import ThreadPoolExecutor  # noqa: PLC0415

    safe = re.sub(r'[^\w\s-]', " ", query, flags=re.U).strip()
    if not safe:
        return []
    q = f"(title:({safe}) OR creator:({safe})) AND mediatype:movies AND (collection:feature_films OR collection:classic_cartoons OR collection:silent_films OR collection:sci-fi_horror)"
    params = [("q", q), ("rows", str(limit * 2)), ("output", "json"), ("sort[]", "downloads desc")]
    params += [("fl[]", f) for f in ("identifier", "title", "year", "description", "creator", "subject", "runtime")]
    try:
        with urllib.request.urlopen(urllib.request.Request("https://archive.org/advancedsearch.php?" + urllib.parse.urlencode(params), headers={"User-Agent": "QALA/1.0"}), timeout=10) as r:
            docs = json.loads(r.read().decode("utf-8")).get("response", {}).get("docs", [])
    except Exception:  # noqa: BLE001
        return []

    def video(doc: dict[str, Any]) -> dict[str, Any] | None:
        ident = doc.get("identifier")
        try:
            with urllib.request.urlopen(urllib.request.Request(f"https://archive.org/metadata/{urllib.parse.quote(ident)}/files", headers={"User-Agent": "QALA/1.0"}), timeout=8) as r:
                files = json.loads(r.read().decode("utf-8")).get("result", [])
        except Exception:  # noqa: BLE001
            return None
        mp4 = [f for f in files if str(f.get("name", "")).lower().endswith(".mp4")]
        if not mp4:
            return None
        mp4.sort(key=lambda f: (0 if "512kb" in f["name"].lower() or "h.264" in str(f.get("format", "")).lower() else 1, int(f.get("size") or 0)))
        desc = re.sub(r"<[^>]+>", " ", str(doc.get("description") or ""))
        desc = re.sub(r"\s+", " ", desc).strip()
        subj = doc.get("subject")
        genre = (subj[0] if isinstance(subj, list) and subj else subj) or "Классика кино"
        creator = doc.get("creator")
        return {
            "id": f"archive-{ident}", "title": str(doc.get("title") or ident), "year": int(str(doc.get("year") or "0")[:4] or 0) or 1950,
            "genre": str(genre)[:40], "duration": str(doc.get("runtime") or "Полный фильм"), "rating": "Public domain",
            "director": str(creator[0] if isinstance(creator, list) and creator else creator or "")[:60],
            "description": desc[:400] + ("…" if len(desc) > 400 else ""),
            "posterUrl": f"https://archive.org/services/img/{urllib.parse.quote(ident)}",
            "videoUrl": f"https://archive.org/download/{urllib.parse.quote(ident)}/{urllib.parse.quote(mp4[0]['name'])}",
            "source": "archive",
        }

    with ThreadPoolExecutor(max_workers=6) as pool:
        out = [m for m in pool.map(video, docs[: limit * 2]) if m]
    return out[:limit]


ARCHIVE_FALLBACK_MOVIES = [
    {
        "id": "archive-charade-1963", "title": "Шарада", "originalTitle": "Charade", "year": 1963, "genre": "Триллер / Детектив",
        "duration": "1 ч 53 мин", "rating": "7.9", "director": "Стэнли Донен",
        "description": "Классический детектив в Париже с Одри Хепбёрн и Кэри Грантом.",
        "posterUrl": "https://archive.org/services/img/Charade1963",
        "videoUrl": "https://archive.org/download/Charade1963/Charade1963_512kb.mp4", "source": "archive",
    },
    {
        "id": "archive-metropolis-1927", "title": "Метрополис", "originalTitle": "Metropolis", "year": 1927, "genre": "Фантастика / Классика",
        "duration": "2 ч 28 мин", "rating": "8.3", "director": "Фриц Ланг",
        "description": "Культовый научно-фантастический шедевр о городе будущего.",
        "posterUrl": "https://archive.org/services/img/Metropolis1927_201809",
        "videoUrl": "https://archive.org/download/Metropolis1927_201809/Metropolis%20%281927%29.mp4", "source": "archive",
    },
]


def load_env_file(path: Path) -> None:
    """.env файлын оқиды (python-dotenv қажет емес). Жүйе айнымалылары басым."""
    if not path.is_file():
        return
    for line in path.read_text("utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        value = value.strip().strip('"').strip("'")
        os.environ.setdefault(key.strip(), value)


def _profile_payload(user: Any) -> dict[str, Any]:
    d = qala_system.DISTRICT_BY_ID.get(user["district"], {})
    return {
        "name": user["full_name"],
        "city": "Астана",
        "address": f"{d.get('ru', '')} район" if d else "",
        "phone": user["phone"],
        "email": user["email"],
        "avatarInitial": (user["full_name"][:1] or "Q").upper(),
    }


def _extra_routes(handler: "QalaPythonHandler", method: str, path: str, qs: dict[str, list[str]], user: Any) -> bool:
    """Бұрын тек Node-серверде болған маршруттар және біріккен профиль. True — өңделді."""
    # Офлайн-база адресов Астаны (QalaKarta): адрес → точка, точка → адрес
    if path == "/api/geo/address" and method == "GET":
        q = (qs.get("q") or [""])[0][:120]
        handler._send_json(200, {"results": geocoder.get_geocoder(get_qalakarta_store).search(q)})
        return True
    if path == "/api/geo/address/reverse" and method == "GET":
        try:
            lat, lng = float((qs.get("lat") or [""])[0]), float((qs.get("lng") or [""])[0])
        except ValueError:
            raise HttpError(400, "bad_coords", "Некорректные координаты") from None
        handler._send_json(200, {"result": geocoder.get_geocoder(get_qalakarta_store).reverse(lat, lng)})
        return True
    if path == "/api/profile" and method == "GET":
        handler._send_json(200, {"profile": _profile_payload(user)})
        return True
    if path == "/api/profile" and method == "PUT":
        body = handler._body
        name = re.sub(r"\s+", " ", str(body.get("name") or "")).strip() or user["full_name"]
        phone = qala_system.normalize_phone(body.get("phone")) or user["phone"]
        with DB_LOCK:
            conn = SYS_DB.connect()
            conn.execute("UPDATE sys_users SET full_name = ?, phone = ? WHERE id = ?", (name[:120], phone, user["id"]))
            conn.commit()
            row = conn.execute("SELECT * FROM sys_users WHERE id = ?", (user["id"],)).fetchone()
            conn.close()
        handler._send_json(200, {"profile": _profile_payload(row)})
        return True

    if path == "/api/favorites" and method == "POST":
        m = handler._body
        if not m.get("id") or not m.get("title") or not m.get("videoUrl"):
            handler._send_json(400, {"error": "Неверные данные фильма"})
            return True
        with DB_LOCK:
            conn = get_db()
            conn.execute(
                "INSERT OR REPLACE INTO favorite_movies (id, title, year, genre, duration, rating, director, description, poster_url, video_url, source, added_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (str(m["id"]), str(m["title"]), int(m.get("year") or 2024), str(m.get("genre") or "Кино"), str(m.get("duration") or ""),
                 str(m.get("rating") or "HD"), str(m.get("director") or ""), str(m.get("description") or ""), str(m.get("posterUrl") or ""),
                 str(m["videoUrl"]), str(m.get("source") or "open-cinema"), datetime.now(timezone.utc).isoformat()),
            )
            conn.commit()
            conn.close()
        handler._send_json(201, {"ok": True})
        return True
    if path.startswith("/api/favorites/") and method == "DELETE":
        movie_id = urllib.parse.unquote(path.split("/api/favorites/", 1)[1])
        with DB_LOCK:
            conn = get_db()
            conn.execute("DELETE FROM favorite_movies WHERE id = ?", (movie_id,))
            conn.commit()
            conn.close()
        handler._send_json(200, {"ok": True})
        return True

    if path == "/api/apartments/reset-hidden" and method == "POST":
        with DB_LOCK:
            conn = get_db()
            conn.execute("UPDATE apartments SET is_hidden = 0")
            conn.commit()
            conn.close()
        handler._send_json(200, {"ok": True})
        return True

    if path == "/api/movies/search" and method == "GET":
        query = (qs.get("q") or [""])[0].strip()
        if not query:
            handler._send_json(200, {"results": ARCHIVE_FALLBACK_MOVIES})
            return True
        # Internet Archive — заңды түрде онлайн көруге болатын фильмдер (public domain). Табылмаса — бос тізім, бөтен фильм жоқ.
        handler._send_json(200, {"results": archive_movie_search(query), "source": "archive.org"})
        return True

    if path.startswith("/api/music/yandex/"):
        return _music_routes(handler, method, path, qs, user)

    if path.startswith("/api/avtobys/") and method == "GET":
        return _avtobys_routes(handler, path, qs)

    if path == "/api/wily/connect/request" and method == "POST":
        st, data = qala_wily.request_code(str(handler._body.get("email") or ""))
        handler._send_json(st if st >= 400 else 200, data)
        return True
    if path == "/api/wily/connect/verify" and method == "POST":
        st, data = qala_wily.verify_code(str(handler._body.get("email") or ""), str(handler._body.get("code") or ""))
        handler._send_json(st if st >= 400 else 200, data)
        return True
    if path == "/api/wily/disconnect" and method == "POST":
        qala_wily.disconnect()
        handler._send_json(200, {"ok": True})
        return True
    if path == "/api/ai/ask" and method == "POST":
        prompt = str(handler._body.get("prompt") or "").strip()
        if not prompt:
            handler._send_json(400, {"error": "Введите вопрос для Qala AI"})
            return True
        with DB_LOCK:
            conn = get_db()
            wallet_total = conn.execute("SELECT COALESCE(SUM(amount), 0) FROM wallet_transactions").fetchone()[0]
            active_plans = conn.execute("SELECT COUNT(*) FROM plans WHERE completed = 0").fetchone()[0]
            apts = conn.execute("SELECT COUNT(*) FROM apartments WHERE is_hidden = 0").fetchone()[0]
            conn.close()
        context = (
            "Контекст пользователя в Астане (приложение QALA):\n"
            f"- Расходы за месяц: {wallet_total} ₸\n- Активных планов: {active_plans}\n"
            f"- Доступно квартир в Qala Үй: {apts}"
        )
        if not qala_system.gemini_configured():
            # Кілтсіз режим: QALA-ның нақты деректерінен жауап (ауа райы, бағам, кино, афиша, жаңалық, өтініштер…)
            uid = qala_system._ctx.user_id

            def my_appeals() -> dict | None:
                if uid is None:
                    return None
                with SYS_DB.lock:
                    c = SYS_DB.connect()
                    try:
                        total = c.execute("SELECT COUNT(*) FROM citizen_requests WHERE user_id = ?", (uid,)).fetchone()[0]
                        open_ = c.execute("SELECT COUNT(*) FROM citizen_requests WHERE user_id = ? AND status IN ('review','in_progress')", (uid,)).fetchone()[0]
                        last = c.execute("SELECT reg_no, status FROM citizen_requests WHERE user_id = ? ORDER BY created_at DESC, id DESC LIMIT 1", (uid,)).fetchone()
                    finally:
                        c.close()
                return {"total": total, "open": open_, "last_reg": last["reg_no"] if last else "", "last_status": last["status"] if last else ""}

            res = qala_assistant.answer(
                prompt,
                weather=lambda: live_feeds.get_weather(DATA_DIR),
                news=lambda lang: live_feeds.get_news(lang, DATA_DIR),
                events=lambda: live_feeds.get_events(DATA_DIR),
                movies=lambda: kino_afisha.get_afisha(datetime.now().strftime("%Y-%m-%d"), DATA_DIR),
                appeals=my_appeals,
            )
            handler._send_json(200, {**res, "source": "local"})
            return True
        reply = qala_system.ask_gemini(
            f"{context}\n\nЗапрос пользователя: {prompt}",
            "Ты — Qala AI, умный городской ассистент супер-приложения QALA в Астане (Казахстан). Отвечай кратко, дружелюбно и по делу на русском языке. "
            "Помогай с маршрутами по Астане, подбором жилья, расчётом бюджета в тенге (₸), выбором досуга и планированием дня.",
        )
        if reply is None:
            handler._send_json(502, {"error": "Не удалось получить ответ от Gemini API"})
        else:
            handler._send_json(200, {"reply": reply})
        return True
    return False


def _avtobys_routes(handler: "QalaPythonHandler", path: str, qs: dict[str, list[str]]) -> bool:
    """Qala Avtobys: аялдамалар (OSM) және «қалай жетуге болады»."""
    def num(key: str) -> float | None:
        try:
            v = float((qs.get(key) or [""])[0])
            return v if math.isfinite(v) else None
        except ValueError:
            return None

    def point(key: str) -> tuple[float, float] | None:
        raw = (qs.get(key) or [""])[0]
        try:
            la, ln = (float(x) for x in raw.split(",", 1))
        except ValueError:
            return None
        return (la, ln) if math.isfinite(la) and math.isfinite(ln) else None

    if path == "/api/avtobys/near":
        lat, lng = num("lat"), num("lng")
        if lat is None or lng is None:
            handler._send_json(400, {"error": "lat, lng керек"})
            return True
        limit = int(num("limit") or 8)
        handler._send_json(200, {"stops": qala_avtobys.near(lat, lng, limit), "total": qala_avtobys.count(), "source": "OpenStreetMap"})
        return True
    if path == "/api/avtobys/stops":
        q = (qs.get("q") or [""])[0]
        handler._send_json(200, {"stops": qala_avtobys.search(q, int(num("limit") or 20), num("lat"), num("lng")), "total": qala_avtobys.count()})
        return True
    if path == "/api/avtobys/plan":
        a, b = point("from"), point("to")
        if not a or not b:
            handler._send_json(400, {"error": "from=lat,lng және to=lat,lng керек"})
            return True
        handler._send_json(200, qala_avtobys.plan(a[0], a[1], b[0], b[1]))
        return True
    handler._send_json(404, {"error": "not found"})
    return True


def _music_routes(handler: "QalaPythonHandler", method: str, path: str, qs: dict[str, list[str]], user: Any) -> bool:
    """QALA Music: Яндекс Музыка (вход по коду/токену, «Мне нравится», поиск, «Моя волна», поток)."""
    uid = int(user["id"])
    sub = path[len("/api/music/yandex/"):]
    body = handler._body
    q = lambda k, d="": (qs.get(k) or [d])[0]  # noqa: E731
    try:
        if sub == "status" and method == "GET":
            handler._send_json(200, qala_music.status(uid))
        elif sub == "token" and method == "POST":
            handler._send_json(200, qala_music.set_token(uid, str(body.get("token") or "")))
        elif sub == "device/start" and method == "POST":
            handler._send_json(200, qala_music.device_start(uid))
        elif sub == "device/poll" and method == "POST":
            handler._send_json(200, qala_music.device_poll(uid))
        elif sub == "disconnect" and method == "POST":
            qala_music.disconnect(uid)
            handler._send_json(200, {"ok": True})
        elif sub == "likes" and method == "GET":
            off = int(q("offset", "0")) if q("offset", "0").isdigit() else 0
            lim = int(q("limit", "100")) if q("limit", "100").isdigit() else 100
            handler._send_json(200, qala_music.likes(uid, off, lim, force=q("refresh") == "1"))
        elif sub == "search" and method == "GET":
            handler._send_json(200, qala_music.search(uid, q("q")))
        elif sub == "wave" and method == "GET":
            handler._send_json(200, qala_music.wave(uid, q("after")))
        elif sub == "like" and method == "POST":
            handler._send_json(200, qala_music.set_like(uid, str(body.get("id") or ""), bool(body.get("liked"))))
        elif sub.startswith("stream/") and method == "GET":
            url = qala_music.stream_url(uid, urllib.parse.unquote(sub[len("stream/"):]))
            handler.send_response(302)
            handler.send_header("Location", url)
            handler.send_header("Cache-Control", "no-store")
            handler.send_header("Content-Length", "0")
            handler.end_headers()
        else:
            handler._send_json(404, {"error": "not_found"})
    except qala_music.MusicError as e:
        handler._send_json(e.status, {"error": e.error, "message": e.message})
    return True


def _dispatch(self: "QalaPythonHandler", method: str) -> None:
    parsed = urllib.parse.urlparse(self.path)
    path = parsed.path
    qs = urllib.parse.parse_qs(parsed.query)
    self._extra_headers = []
    if path.startswith("/pay/checkout/"):
        _pay_checkout(self, method, path)
        return
    if not path.startswith("/api/"):
        if method == "GET":
            self._serve_static(path)
        else:
            self._send_json(405, {"error": "Method not allowed"})
        return

    length = int(self.headers.get("Content-Length") or 0)
    if length > qala_system.MAX_BODY_BYTES:
        self._send_json(413, {"error": "too_large", "message": "Сұраныс тым үлкен"})
        return

    user = SYSTEM.user_from(self.headers)
    try:
        if not qala_system.is_public(path) and user is None:
            raise HttpError(401, "auth_required", "Жүйеге кіру қажет")
        if user is not None and qala_system.is_admin_only(method, path) and user["role"] != "admin":
            raise HttpError(403, "forbidden", "Тек әкімшіге рұқсат етілген")

        # JSON денесін бір рет оқимыз; ескі өңдеушілер үшін қайта «ойнатамыз»
        raw = self.rfile.read(length) if length > 0 else b""
        try:
            self._body = json.loads(raw.decode("utf-8")) if raw else {}
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise HttpError(400, "bad_json", "JSON қате") from None
        if not isinstance(self._body, dict):
            self._body = {}
        self.rfile = BytesIO(raw)

        if path == "/api/pay/webhook" and method == "POST":
            # Шлюздің хабарламасы: сессия жоқ, тек HMAC қолтаңбасы тексеріледі
            with SYSTEM.db.lock:
                conn = SYSTEM.db.connect()
                try:
                    try:
                        result = qala_pay.process_webhook(conn, raw, self.headers.get(qala_pay.SIGNATURE_HEADER))
                    finally:
                        conn.commit()
                except qala_pay.PayError as e:
                    raise HttpError(e.status, e.error, e.message) from None
                finally:
                    conn.close()
            self._send_json(200, {"ok": True, "result": result["result"]})
            return

        if path.startswith("/api/sys/"):
            status, payload, headers = SYSTEM.handle(method, path, qs, self._body, self.headers, self.client_address[0], user)
            self._extra_headers = headers
            self._send_json(status, payload)
            return

        qala_system._ctx.user_id = int(user["id"]) if user is not None else None
        try:
            if _extra_routes(self, method, path, qs, user):
                return
            getattr(self, f"_legacy_{method}")()
        finally:
            qala_system._ctx.user_id = None
    except HttpError as e:
        payload = {"error": e.error, "message": e.message}
        if e.field:
            payload["field"] = e.field
        self._send_json(e.status, payload)
    except (BrokenPipeError, ConnectionResetError):
        pass
    except Exception as e:  # noqa: BLE001
        print(f"[QALA] {method} {path} қатесі: {e!r}")
        traceback.print_exc()
        try:
            self._send_json(500, {"error": "server_error", "message": "Сервер қатесі"})
        except Exception:  # noqa: BLE001
            pass


PAY_PAGE = Path(__file__).resolve().parent / "pay_checkout.html"


def _pay_checkout(self: "QalaPythonHandler", method: str, path: str) -> None:
    """Qala Pay төлем беті (шлюз жағы). Карта деректері тек осы жерде өңделеді және сақталмайды."""
    m = re.fullmatch(r"/pay/checkout/(pay_[0-9a-f]+)", path)
    if not m:
        self._send_json(404, {"error": "not_found"})
        return
    pid = m.group(1)
    if method == "GET":
        with SYSTEM.db.lock:
            conn = SYSTEM.db.connect()
            try:
                payment = qala_pay.payment_row(conn, pid)
            finally:
                conn.close()
        if not payment:
            self._send_json(404, {"error": "not_found", "message": "Платёж не найден"})
            return
        page = PAY_PAGE.read_text(encoding="utf-8")
        info = {k: payment[k] for k in ("id", "amount", "currency", "status", "description")}
        info["testCards"] = [{"number": n, **v} for n, v in qala_pay.TEST_CARDS.items()]
        body = page.replace("__PAYMENT_JSON__", json.dumps(info, ensure_ascii=False).replace("<", "\\u003c")).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)
        return
    if method != "POST":
        self._send_json(405, {"error": "Method not allowed"})
        return
    length = min(int(self.headers.get("Content-Length") or 0), 10_000)
    try:
        data = json.loads(self.rfile.read(length).decode("utf-8") or "{}")
    except (UnicodeDecodeError, json.JSONDecodeError):
        self._send_json(400, {"error": "bad_json"})
        return
    with SYSTEM.db.lock:
        conn = SYSTEM.db.connect()
        try:
            try:
                out = qala_pay.checkout_submit(conn, pid, data if isinstance(data, dict) else {})
                conn.commit()
                self._send_json(200, out)
            except qala_pay.PayError as e:
                conn.commit()
                self._send_json(e.status, {"error": e.error, "message": e.message, "field": e.field})
        finally:
            conn.close()


def _send_cors_headers(self: "QalaPythonHandler") -> None:
    """Разрешает сайту на другом адресе (например, GitHub Pages) обращаться к
    этому API. Сервер изначально обслуживал фронтенд и API с одного и того же
    источника, поэтому CORS тут не было вообще; добавлено отдельно для
    кросс-доменного развёртывания (сайт на Pages, этот сервер — на Render)."""
    origin = self.headers.get("Origin")
    self.send_header("Access-Control-Allow-Origin", origin or "*")
    if origin:
        self.send_header("Vary", "Origin")
    self.send_header("Access-Control-Allow-Methods", "GET, POST, PUT, PATCH, DELETE, OPTIONS")
    self.send_header(
        "Access-Control-Allow-Headers",
        self.headers.get("Access-Control-Request-Headers") or "Content-Type, Authorization",
    )
    self.send_header("Access-Control-Max-Age", "86400")


def _send_json(self: "QalaPythonHandler", status: int, payload: Any) -> None:
    body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    gz = len(body) > 1400 and "gzip" in (self.headers.get("Accept-Encoding") or "")
    if gz:
        body = gzip.compress(body, compresslevel=5, mtime=0)
    self.send_response(status)
    self.send_header("Content-Type", "application/json; charset=utf-8")
    self.send_header("Content-Length", str(len(body)))
    if gz:
        self.send_header("Content-Encoding", "gzip")
        self.send_header("Vary", "Accept-Encoding")
    self.send_header("Cache-Control", "no-store")
    self.send_header("X-Content-Type-Options", "nosniff")
    _send_cors_headers(self)
    for k, v in getattr(self, "_extra_headers", []):
        self.send_header(k, v)
    self.end_headers()
    self.wfile.write(body)


QalaPythonHandler._send_json = _send_json
for _m in ("GET", "POST", "PUT", "PATCH", "DELETE"):
    setattr(QalaPythonHandler, f"do_{_m}", (lambda m: lambda self: _dispatch(self, m))(_m))


def bootstrap() -> None:
    """.env оқу, дерекқорды дайындау (ескі кестелер + QALA Жүйе). main() және desktop лаунчері шақырады."""
    load_env_file(ROOT_DIR / ".env")
    init_db()
    qala_system.init_system(SYS_DB, ROOT_DIR)
    qala_wily.init(DATA_DIR)
    qala_music.init(DATA_DIR)
    qala_avtobys.init(DATA_DIR)
    # Индекс адресов строится в фоне (~3 с), чтобы первый поиск был мгновенным
    threading.Thread(target=lambda: geocoder.get_geocoder(get_qalakarta_store), daemon=True).start()
    # Telegram-бот (.env: TELEGRAM_BOT_TOKEN). Токен жоқ болса — іске қосылмайды.
    if qala_telegram.start(SYS_DB, lambda: geocoder.get_geocoder(get_qalakarta_store)):
        print("QALA Telegram-бот: Telegram серверіне қосылуда...")


def main() -> None:
    bootstrap()
    host = os.environ.get("HOST", "127.0.0.1")
    # PORT модуль жүктелгенде оқылады, ал .env кейін (bootstrap-та) жүктеледі —
    # сондықтан .env-тегі PORT-ты осында қайта оқимыз.
    port = int(os.environ.get("PORT", PORT))
    server = ThreadingHTTPServer((host, port), QalaPythonHandler)
    shown = "localhost" if host in ("127.0.0.1", "0.0.0.0") else host
    print(f"QALA Python-сервер запущен на http://{shown}:{port} (БД: {DB_PATH})")
    if host == "0.0.0.0":
        print("Внимание: сервер доступен всей локальной сети (HOST=0.0.0.0).")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
