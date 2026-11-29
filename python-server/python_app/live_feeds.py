"""Ашық дереккөздерден тірі деректер: жаңалықтар, Астана афишасы, Қазақстан радиосы.

  * Жаңалықтар — Tengrinews RSS (қазақша / орысша), Kazinform RSS (ағылшынша).
  * Афиша — kino.kz іс-шаралары (концерт, театр, спорт, балалар, көрме, стендап) — Астана.
  * Радио — radio-browser.info ашық каталогы (KZ станциялары, тексерілген ағындар).

Бәрі жадта кэштеледі және дискіге сақталады: дереккөз уақытша қолжетімсіз болса,
соңғы сақталған нұсқа «stale» белгісімен қайтарылады.
"""
from __future__ import annotations

import email.utils
import html
import json
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 QALA/1.0"
FetchBytes = Callable[[str, float], bytes]

_lock = threading.Lock()
_mem: dict[str, tuple[float, Any]] = {}


def http_get(url: str, timeout: float, headers: dict[str, str] | None = None) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": UA, **(headers or {})})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read()


def _disk(data_dir: Path, name: str) -> Path:
    return data_dir / f"live_{name}.json"


def cached(name: str, ttl: float, data_dir: Path, build: Callable[[], Any], force: bool = False) -> dict[str, Any]:
    """Кэш: жад (ttl) → жаңарту → сәтсіз болса дискідегі соңғы нұсқа."""
    now = time.time()
    with _lock:
        hit = _mem.get(name)
    if hit and not force and now - hit[0] < ttl:
        return {"isLive": True, "stale": False, "fetchedAt": hit[0], "data": hit[1]}
    error = ""
    try:
        data = build()
        if data:
            with _lock:
                _mem[name] = (now, data)
            try:
                tmp = _disk(data_dir, name).with_suffix(".tmp")
                tmp.write_text(json.dumps({"at": now, "data": data}, ensure_ascii=False), "utf-8")
                tmp.replace(_disk(data_dir, name))
            except OSError:
                pass
            return {"isLive": True, "stale": False, "fetchedAt": now, "data": data}
        error = "дереккөз бос жауап берді"
    except urllib.error.HTTPError as e:
        error = f"дереккөз қатесі {e.code}"
    except Exception as e:  # noqa: BLE001
        error = "дереккөзге қосылу мүмкін болмады" if isinstance(e, (urllib.error.URLError, TimeoutError, OSError)) else type(e).__name__
    saved: dict[str, Any] | None = {"at": hit[0], "data": hit[1]} if hit else None
    if not saved:
        try:
            saved = json.loads(_disk(data_dir, name).read_text("utf-8"))
        except Exception:  # noqa: BLE001
            saved = None
    if saved and saved.get("data"):
        return {"isLive": True, "stale": True, "fetchedAt": saved.get("at", 0), "data": saved["data"], "error": error}
    return {"isLive": False, "stale": False, "fetchedAt": 0, "data": None, "error": error}


def plain(raw: str, limit: int = 240) -> str:
    t = re.sub(r"<[^>]+>", " ", raw or "")
    t = re.sub(r"\s+", " ", html.unescape(html.unescape(t))).strip()
    return t if len(t) <= limit else t[: limit - 1].rsplit(" ", 1)[0] + "…"


# --------------------------------------------------------------------------- #
# 1. Жаңалықтар
# --------------------------------------------------------------------------- #
NEWS_SOURCES = {
    "ru": [("Tengrinews", "https://tengrinews.kz/news.rss")],
    "kk": [("Tengrinews", "https://kaz.tengrinews.kz/news.rss")],
    "en": [("Kazinform", "https://www.inform.kz/rss/eng.xml")],
}
NEWS_CATEGORIES = ["astana", "kazakhstan", "sport", "world", "auto", "health", "society"]
_MEDIA = "{http://search.yahoo.com/mrss/}content"
_SPORT_WORDS = re.compile(r"football|ufc|boxing|hockey|tennis|olymp|championship|cup\b|fifa|uefa|match|kairat|barys|astana fc|wrestl|judo|chess|fight", re.I)
_WORLD_WORDS = re.compile(r"\b(us|usa|china|russia|ukraine|europe|iran|israel|trump|putin|world)\b", re.I)
_ASTANA = re.compile(r"астан|astana|елорда", re.I)


def news_category(link: str, title: str, text: str) -> str:
    u = urllib.parse.urlparse(link or "")
    host, first = u.netloc.lower(), (u.path.strip("/").split("/") or [""])[0]
    if host.endswith("qazinform.com"):  # ағылшынша лентада бөлім жоқ — кілт сөздер
        blob = f"{title} {text}"
        if _SPORT_WORDS.search(blob):
            return "sport"
        if _WORLD_WORDS.search(title):
            return "world"
        return "kazakhstan"
    if "sport" in host or first in ("tnsport", "sport", "football"):
        return "sport"
    if "health" in host or first in ("healthy", "health"):
        return "health"
    if first in ("world_news",):
        return "world"
    if first.startswith("auto") or first == "tengriautouseful":
        return "auto"
    if first in ("kazakhstan_news", "news", "crime", "article", "private_finance", "newseducation", "educationscience", "tengri-education"):
        return "kazakhstan"
    return "society"


def _parse_date(raw: str) -> str:
    raw = (raw or "").strip()
    try:
        dt = email.utils.parsedate_to_datetime(raw)
    except (TypeError, ValueError):
        try:
            dt = datetime.fromisoformat(raw)
        except ValueError:
            return ""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone(timedelta(hours=5)))
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_rss(xml_bytes: bytes, source: str) -> list[dict[str, Any]]:
    root = ET.fromstring(xml_bytes)
    out = []
    for it in root.iter("item"):
        title = plain(it.findtext("title") or "", 220)
        link = (it.findtext("link") or "").strip()
        if not title or not link.startswith("https://"):
            continue
        text = plain(it.findtext("description") or "", 260)
        img = ""
        media = it.find(_MEDIA)
        if media is not None and media.get("url", "").startswith("https://"):
            img = media.get("url", "")
        enc = it.find("enclosure")
        if not img and enc is not None and (enc.get("type") or "").startswith("image") and enc.get("url", "").startswith("https://"):
            img = enc.get("url", "")
        if not img and (it.findtext("image") or "").strip().startswith("https://"):
            img = (it.findtext("image") or "").strip()
        if not img:
            m = re.search(r'<img[^>]+src="(https://[^"]+)"', it.findtext("description") or "")
            img = m.group(1) if m else ""
        cat = news_category(link, title, text)
        out.append({
            "id": link, "title": title, "text": text, "url": link, "image": img, "source": source,
            "publishedAt": _parse_date(it.findtext("pubDate") or ""), "category": cat,
            "astana": bool(_ASTANA.search(f"{title} {text}")),
        })
    return out


def build_news(lang: str, fetch: FetchBytes = http_get) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    errors = []
    for source, url in NEWS_SOURCES[lang]:
        try:
            items += parse_rss(fetch(url, 15), source)
        except Exception as e:  # noqa: BLE001
            errors.append(e)
    if not items and errors:
        raise errors[0]
    seen, uniq = set(), []
    for it in sorted(items, key=lambda x: x["publishedAt"], reverse=True):
        if it["url"] not in seen:
            seen.add(it["url"])
            uniq.append(it)
    return uniq[:80]


def get_news(lang: str, data_dir: Path, category: str = "all", fetch: FetchBytes = http_get, force: bool = False) -> dict[str, Any]:
    lang = lang if lang in NEWS_SOURCES else "ru"
    res = cached(f"news_{lang}", 15 * 60, data_dir, lambda: build_news(lang, fetch), force)
    items = res.pop("data") or []
    counts = {c: sum(1 for i in items if (i["astana"] if c == "astana" else i["category"] == c)) for c in NEWS_CATEGORIES}
    if category == "astana":
        items = [i for i in items if i["astana"]]
    elif category in NEWS_CATEGORIES:
        items = [i for i in items if i["category"] == category]
    return {**res, "lang": lang, "items": items, "counts": counts, "sources": [s for s, _ in NEWS_SOURCES[lang]]}


# --------------------------------------------------------------------------- #
# 2. Астана афишасы (kino.kz іс-шаралары)
# --------------------------------------------------------------------------- #
KINO_HEADERS = {"Accept": "application/json", "Referer": "https://kino.kz/ru", "Cookie": "city=1; city_id=1"}
EVENT_SECTIONS = ["concert", "theatre", "sport", "family", "art", "standup", "entertainment"]
EVENT_KIND = {  # kino.kz partner_type_name → біздің санат
    "Концерты": "concert", "Театры": "theatre", "Спорт": "sport", "Дети": "kids",
    "Искусство": "art", "Развлечения": "fun", "Стендап": "standup", "Музеи": "art",
}


def _trpc(proc: str, payload: dict[str, Any]) -> str:
    inp = json.dumps({"0": {"json": payload}}, separators=(",", ":"))
    return f"https://kino.kz/api/trpc/{proc}?batch=1&input={urllib.parse.quote(inp, safe='')}"


def _json_objects_with(text: str, key: str) -> list[dict[str, Any]]:
    """HTML ішіндегі (Next.js RSC) JSON нысандарын табу: key кездескен ең жақын {...}."""
    out, pos = [], 0
    while True:
        i = text.find(key, pos)
        if i < 0:
            return out
        start = text.rfind('{"id":', 0, i)
        pos = i + len(key)
        if start < 0:
            continue
        depth, j, in_str, esc = 0, start, False, False
        while j < len(text):
            ch = text[j]
            if in_str:
                if esc:
                    esc = False
                elif ch == "\\":
                    esc = True
                elif ch == '"':
                    in_str = False
            elif ch == '"':
                in_str = True
            elif ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    try:
                        out.append(json.loads(text[start:j + 1]))
                    except ValueError:
                        pass
                    pos = max(pos, j)
                    break
            j += 1


def _event_out(e: dict[str, Any], section: str = "") -> dict[str, Any] | None:
    eid = int(e.get("id") or 0)
    name = str(e.get("name") or e.get("name_rus") or "").strip()
    if not eid or not name:
        return None
    city = str(e.get("partner_city_name") or "Астана")
    if city and city != "Астана":
        return None
    kind = EVENT_KIND.get(str(e.get("partner_type_name") or ""), "") or {"concert": "concert", "theatre": "theatre", "sport": "sport", "family": "kids",
                                                                         "art": "art", "standup": "standup", "entertainment": "fun"}.get(section, "fun")
    when = str(e.get("next_session_date") or e.get("premiere_kaz") or "")
    sp = str(e.get("small_poster") or "")
    try:
        lat, lng = float(e.get("latitude") or 0), float(e.get("longitude") or 0)
    except (TypeError, ValueError):
        lat = lng = 0.0
    if lat > 60 > lng > 0:  # kino.kz кейде ендік/бойлықты ауыстырып жібереді (Астана ≈ 51, 71)
        lat, lng = lng, lat
    return {
        "id": eid, "title": name, "kind": kind, "type": str(e.get("event_type_name") or ""),
        "venue": str(e.get("partner_name") or "").strip(), "date": when[:19],
        "priceFrom": int(e.get("price_from") or 0), "age": int(e.get("age_restriction") or 0),
        "poster": f"/api/cinema/poster?url={urllib.parse.quote(sp, safe='')}" if sp.startswith("https://") else "",
        "url": f"https://kino.kz/ru/{section or 'concert'}/event/{eid}",
        "lat": lat or None, "lng": lng or None, "presale": bool(e.get("is_presale")),
    }


def build_events(fetch: FetchBytes = http_get) -> list[dict[str, Any]]:
    start = date.today()
    payloads = [{"startDate": start.isoformat(), "endDate": (start + timedelta(days=60)).isoformat(), "eventTypeId": t} for t in range(1, 13)]

    def api(p: dict[str, Any]) -> list[dict[str, Any]]:
        try:
            batch = json.loads(fetch(_trpc("events.findEvents", p), 12).decode("utf-8"))
            data = (((batch or [{}])[0].get("result") or {}).get("data") or {}).get("json") or []
            return [x for x in (_event_out(e) for e in data) if x]
        except Exception:  # noqa: BLE001
            return []

    def page(section: str) -> list[dict[str, Any]]:
        try:
            text = fetch(f"https://kino.kz/ru/{section}", 15).decode("utf-8", "replace").replace('\\"', '"')
            return [x for x in (_event_out(e, section) for e in _json_objects_with(text, '"event_type_id"')) if x]
        except Exception:  # noqa: BLE001
            return []

    with ThreadPoolExecutor(max_workers=8) as pool:
        found = [*pool.map(api, payloads), *pool.map(page, EVENT_SECTIONS)]
    by_id: dict[int, dict[str, Any]] = {}
    for group in found:
        for ev in group:
            old = by_id.get(ev["id"])
            if not old or (not old.get("date") and ev.get("date")):
                by_id[ev["id"]] = {**(old or {}), **ev} if old else ev
    today = start.isoformat()
    events = [e for e in by_id.values() if not e["date"] or e["date"][:10] >= today]
    return sorted(events, key=lambda e: (e["date"] or "9999", e["title"]))


def get_events(data_dir: Path, fetch: FetchBytes = http_get, force: bool = False) -> dict[str, Any]:
    def build() -> list[dict[str, Any]]:
        return build_events(lambda u, t: fetch(u, t) if fetch is not http_get else http_get(u, t, KINO_HEADERS))

    res = cached("events", 60 * 60, data_dir, build, force)
    return {**res, "events": res.pop("data") or [], "source": "kino.kz"}


# --------------------------------------------------------------------------- #
# 3. Қазақстан радиосы (radio-browser.info)
# --------------------------------------------------------------------------- #
RADIO_API = ["https://de1.api.radio-browser.info", "https://all.api.radio-browser.info"]
RADIO_BLOCK = re.compile(r"vestifm|\.m3u8|playlist|ktklive", re.I)


def build_radio(fetch: FetchBytes = http_get) -> list[dict[str, Any]]:
    last: Exception | None = None
    for base in RADIO_API:
        try:
            raw = json.loads(fetch(f"{base}/json/stations/search?countrycode=KZ&hidebroken=true&order=clickcount&reverse=true&limit=80", 15).decode("utf-8"))
            break
        except Exception as e:  # noqa: BLE001
            last = e
    else:
        raise last or RuntimeError("radio-browser")
    out, seen = [], set()
    for s in raw:
        url = str(s.get("url_resolved") or s.get("url") or "")
        codec = str(s.get("codec") or "").upper()
        if not url.startswith(("http://", "https://")) or RADIO_BLOCK.search(url) or codec not in ("MP3", "AAC", "AAC+", "OGG"):
            continue
        if not s.get("lastcheckok") or url in seen:
            continue
        seen.add(url)
        out.append({
            "id": f"rb-{s.get('stationuuid')}", "name": plain(str(s.get("name") or ""), 60), "url": url,
            "tags": ", ".join(t for t in str(s.get("tags") or "").split(",")[:3] if t),
            "codec": codec, "bitrate": int(s.get("bitrate") or 0), "homepage": str(s.get("homepage") or ""),
            "favicon": str(s.get("favicon") or "") if str(s.get("favicon") or "").startswith("https://") else "",
        })
    return out


def get_radio(data_dir: Path, fetch: FetchBytes = http_get, force: bool = False) -> dict[str, Any]:
    res = cached("radio_kz", 12 * 3600, data_dir, lambda: build_radio(fetch), force)
    return {**res, "stations": res.pop("data") or [], "source": "radio-browser.info"}


# --------------------------------------------------------------------------- #
# 4. Ауа райы (Open-Meteo) — жалған мән жоқ: қате болса соңғы нақты дерек немесе «дерек жоқ»
# --------------------------------------------------------------------------- #
WMO_RU = {
    0: "Ясно", 1: "Преимущественно ясно", 2: "Переменная облачность", 3: "Пасмурно", 45: "Туман", 48: "Изморозь",
    51: "Лёгкая морось", 53: "Морось", 55: "Сильная морось", 56: "Ледяная морось", 57: "Ледяная морось",
    61: "Небольшой дождь", 63: "Дождь", 65: "Ливень", 66: "Ледяной дождь", 67: "Ледяной дождь",
    71: "Небольшой снег", 73: "Снег", 75: "Сильный снег", 77: "Снежная крупа", 80: "Ливень", 81: "Ливень", 82: "Сильный ливень",
    85: "Снегопад", 86: "Сильный снегопад", 95: "Гроза", 96: "Гроза с градом", 99: "Гроза с градом",
}
WEATHER_URL = ("https://api.open-meteo.com/v1/forecast?latitude=51.1694&longitude=71.4491"
               "&current=temperature_2m,apparent_temperature,wind_speed_10m,weather_code"
               "&daily=weather_code,temperature_2m_max,temperature_2m_min,precipitation_probability_max,wind_speed_10m_max"
               "&wind_speed_unit=ms&timezone=Asia%2FAlmaty&forecast_days=7")
DAY_RU = ["Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс"]


def build_weather(fetch: FetchBytes = http_get) -> dict[str, Any]:
    d = json.loads(fetch(WEATHER_URL, 8).decode("utf-8"))
    if d.get("error"):
        raise RuntimeError(str(d.get("reason") or "open-meteo"))
    cur, daily = d.get("current") or {}, d.get("daily") or {}
    if "temperature_2m" not in cur:
        raise RuntimeError("open-meteo: no data")
    code = int(cur.get("weather_code") or 0)
    days = []
    for i, day in enumerate(daily.get("time") or []):
        c = int((daily.get("weather_code") or [0] * 7)[i] or 0)
        dt = datetime.strptime(day, "%Y-%m-%d")
        days.append({
            "date": day, "dayLabel": "Сегодня" if i == 0 else DAY_RU[dt.weekday()], "weatherCode": c, "description": WMO_RU.get(c, "—"),
            "tempMax": round(daily["temperature_2m_max"][i]), "tempMin": round(daily["temperature_2m_min"][i]),
            "precipProb": int((daily.get("precipitation_probability_max") or [0] * 7)[i] or 0),
            "windMax": round((daily.get("wind_speed_10m_max") or [0] * 7)[i] or 0),
        })
    return {
        "temperature": round(cur["temperature_2m"]), "apparentTemperature": round(cur.get("apparent_temperature", cur["temperature_2m"])),
        "windSpeed": round(cur.get("wind_speed_10m") or 0), "weatherCode": code, "description": WMO_RU.get(code, "—"), "days": days,
    }


def get_weather(data_dir: Path, fetch: FetchBytes = http_get) -> dict[str, Any]:
    res = cached("weather", 15 * 60, data_dir, lambda: build_weather(fetch))
    data = res.pop("data") or {}
    updated = datetime.fromtimestamp(res["fetchedAt"], timezone.utc).isoformat() if res.get("fetchedAt") else None
    if not data:  # нақты дерек жоқ: сандарды ойдан шығармаймыз
        return {**res, "temperature": None, "apparentTemperature": None, "windSpeed": None, "weatherCode": None,
                "description": "Нет данных о погоде", "updatedAt": None, "days": []}
    return {**res, **data, "updatedAt": updated}
