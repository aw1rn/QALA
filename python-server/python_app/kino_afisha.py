"""Qala Qino: kino.kz киноафишасы (Астана) — сеанстар, трейлерлер, сипаттама.

Сенімділік:
  * kino.kz-ке сұраулар параллель (ThreadPool) және қайталаумен жіберіледі;
  * сәтті афиша жадта (20 мин) және дискіде сақталады — kino.kz уақытша қолжетімсіз болса,
    соңғы сақталған афиша «stale» белгісімен көрсетіледі;
  * фильм туралы мәлімет (трейлер, сипаттама, режиссер, рейтингтер) 6 сағатқа кэштеледі.
"""
from __future__ import annotations

import html
import json
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Callable

BASE = "https://kino.kz"
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
    "Accept": "application/json",
    "Referer": "https://kino.kz/ru",
    "Cookie": "city=1; city_id=1",  # 1 — Астана
}
MAX_MOVIES = 30
MEM_TTL = 20 * 60
DETAILS_TTL = 6 * 3600

Fetch = Callable[[str, float], Any]

_lock = threading.Lock()
_mem: dict[str, dict[str, Any]] = {}
_details: dict[int, tuple[float, dict[str, Any]]] = {}


def trpc_url(proc: str, payload: dict[str, Any]) -> str:
    inp = json.dumps({"0": {"json": payload}}, separators=(",", ":"))
    return f"{BASE}/api/trpc/{proc}?batch=1&input={urllib.parse.quote(inp, safe='')}"


def http_fetch(url: str, timeout: float) -> Any:
    req = urllib.request.Request(url, headers=HEADERS)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _trpc(fetch: Fetch, proc: str, payload: dict[str, Any], timeout: float = 10, tries: int = 2) -> Any:
    last: Exception | None = None
    for i in range(tries):
        try:
            batch = fetch(trpc_url(proc, payload), timeout)
            return (((batch or [{}])[0].get("result") or {}).get("data") or {}).get("json")
        except Exception as e:  # noqa: BLE001 — желі/JSON қатесі: қайталаймыз
            last = e
            time.sleep(0.4 * (i + 1))
    raise last or RuntimeError(proc)


def poster_proxy(url: str) -> str:
    return f"/api/cinema/poster?url={urllib.parse.quote(url, safe='')}" if url else ""


def youtube_id(raw: str) -> str:
    raw = (raw or "").strip()
    m = re.search(r"(?:youtu\.be/|v=|embed/|shorts/)([\w-]{11})", raw)
    if m:
        return m.group(1)
    return raw if re.fullmatch(r"[\w-]{11}", raw) else ""


def plain_text(raw: str, limit: int = 600) -> str:
    t = re.sub(r"<[^>]+>", " ", raw or "")
    t = re.sub(r"\s+", " ", html.unescape(t)).strip()
    return t if len(t) <= limit else t[: limit - 1].rsplit(" ", 1)[0] + "…"


def _num(v: Any) -> float | None:
    try:
        f = float(v)
        return round(f, 1) if f > 0 else None
    except (TypeError, ValueError):
        return None


def movie_details(fetch: Fetch, mid: int) -> dict[str, Any]:
    now = time.time()
    with _lock:
        hit = _details.get(mid)
    if hit and now - hit[0] < DETAILS_TTL:
        return hit[1]
    m = _trpc(fetch, "movies.getMovie", {"id": mid}, timeout=8) or {}
    videos = [v for v in (m.get("videos") or []) if isinstance(v, str) and v.startswith("https://")]
    posters = m.get("posters") or {}
    big = next((posters.get(k) for k in ("p1200x1730", "p1000x1100", "p258x372") if posters.get(k)), "")
    out = {
        "trailerUrl": videos[0] if videos else "",
        "youtubeId": youtube_id(str(m.get("movie_youtube") or "")),
        "description": plain_text(str(m.get("description") or "")),
        "director": str(m.get("director") or "").strip(),
        "actors": plain_text(str(m.get("actors") or ""), 160),
        "production": str(m.get("production") or "").strip(),
        "imdb": _num(m.get("imdb_rating")),
        "kinopoisk": _num(m.get("kinopoisk_rating")),
        "bigPosterUrl": poster_proxy(big),
    }
    with _lock:
        _details[mid] = (now, out)
    return out


def movie_sessions(fetch: Fetch, mid: int, day: str) -> list[dict[str, Any]]:
    data = _trpc(fetch, "sessions.getSessions", {"id": mid, "date": day}, timeout=8) or {}
    out = []
    for it in (data.get("sessions") or [])[:18]:
        s, c, h = it.get("session") or {}, it.get("cinema") or {}, it.get("hall") or {}
        tm = re.search(r"T(\d{2}:\d{2})", str(s.get("session_date_tz") or ""))
        fmt = "IMAX" if (s.get("is_imax") or h.get("imax")) else ("4DX" if s.get("is_fdx") else ("3D" if s.get("is_3_d") else "2D"))
        if s.get("is_atmos"):
            fmt += " Atmos"
        hname = (h.get("name_i18n") or {}).get("ru") or h.get("name") or "Зал 1"
        out.append({
            "id": int(s.get("id") or 0),
            "time": tm.group(1) if tm else "19:00",
            "cinema": str(c.get("name") or "Кинотеатр Астаны").strip(),
            "address": str(c.get("address") or "Астана").strip(),
            "hall": str(hname).strip(),
            "format": fmt,
            "lang": str(s.get("lang_label") or "RU"),
            "adultPrice": int(s.get("adult") or 2200),
            "studentPrice": int(s.get("student") or 0),
            "childPrice": int(s.get("child") or 0),
            "vipPrice": int(s.get("vip") or 0),
            "lat": float(c.get("latitude") or 51.1282),
            "lng": float(c.get("longitude") or 71.4304),
        })
    return out


def build_afisha(fetch: Fetch, day: str) -> list[dict[str, Any]]:
    raw = _trpc(fetch, "sessions.findMovies", {"startDate": day, "endDate": day}, timeout=12, tries=3) or []
    raw = [m for m in raw if int(m.get("id") or 0) > 0][:MAX_MOVIES]
    if not raw:
        return []

    def one(m: dict[str, Any]) -> dict[str, Any]:
        mid = int(m["id"])
        try:
            sessions = movie_sessions(fetch, mid, day)
        except Exception:  # noqa: BLE001 — сеанссыз да фильмді көрсетеміз
            sessions = []
        try:
            det = movie_details(fetch, mid)
        except Exception:  # noqa: BLE001
            det = {}
        mins = int(m.get("duration") or 0)
        sp = str(m.get("small_poster") or m.get("big_poster") or "")
        return {
            "id": f"kino-{mid}",
            "kinoId": mid,
            "title": str(m.get("name") or m.get("name_rus") or "Фильм").strip(),
            "originalTitle": str(m.get("name_origin") or "").strip(),
            "genres": [str(g.get("title") or "") for g in (m.get("genres") or []) if g.get("title")] or ["Кино"],
            "age": int(m.get("age_restriction") or 12),
            "duration": f"{mins // 60} ч {mins % 60:02d} мин" if mins > 0 else "",
            "posterUrl": poster_proxy(sp),
            "url": str(m.get("movie_path") or f"{BASE}/ru/movie/{mid}"),
            "presale": bool(m.get("is_pre_sales")),
            "premiere": str(m.get("premiere_kaz") or "")[:10],
            "sessions": sessions,
            **det,
        }

    with ThreadPoolExecutor(max_workers=12) as pool:
        movies = list(pool.map(one, raw))
    # Сеансы бар фильмдер алдымен (kino.kz тәртібі сақталады)
    return sorted(movies, key=lambda x: 0 if x["sessions"] else 1)


def _disk_path(data_dir: Path) -> Path:
    return data_dir / "kino_afisha_cache.json"


def _disk_load(data_dir: Path) -> dict[str, Any]:
    try:
        return json.loads(_disk_path(data_dir).read_text("utf-8"))
    except Exception:  # noqa: BLE001
        return {}


def _disk_save(data_dir: Path, day: str, movies: list[dict[str, Any]], at: float) -> None:
    try:
        store = _disk_load(data_dir)
        store[day] = {"at": at, "movies": movies}
        # тек соңғы 4 күн
        keep = dict(sorted(store.items(), key=lambda kv: kv[1].get("at", 0), reverse=True)[:4])
        tmp = _disk_path(data_dir).with_suffix(".tmp")
        tmp.write_text(json.dumps(keep, ensure_ascii=False), "utf-8")
        tmp.replace(_disk_path(data_dir))
    except OSError:
        pass


def get_afisha(day: str, data_dir: Path, fetch: Fetch = http_fetch, force: bool = False) -> dict[str, Any]:
    now = time.time()
    with _lock:
        hit = _mem.get(day)
    if hit and not force and now - hit["at"] < MEM_TTL:
        return {"isLive": True, "stale": False, "date": day, "fetchedAt": hit["at"], "movies": hit["movies"]}
    error = ""
    try:
        movies = build_afisha(fetch, day)
        if movies:
            with _lock:
                _mem[day] = {"at": now, "movies": movies}
            _disk_save(data_dir, day, movies, now)
            return {"isLive": True, "stale": False, "date": day, "fetchedAt": now, "movies": movies}
        error = "kino.kz: на эту дату сеансов нет"
    except urllib.error.HTTPError as e:
        error = f"kino.kz ответил ошибкой {e.code}"
    except Exception as e:  # noqa: BLE001
        error = "нет связи с kino.kz" if isinstance(e, (urllib.error.URLError, TimeoutError, OSError)) else f"kino.kz: {type(e).__name__}"
    # kino.kz қолжетімсіз — соңғы сақталған афиша (жадтан немесе дискіден)
    saved = hit or _disk_load(data_dir).get(day)
    if saved and saved.get("movies"):
        return {"isLive": True, "stale": True, "date": day, "fetchedAt": saved.get("at", 0), "movies": saved["movies"], "error": error}
    return {"isLive": False, "stale": False, "date": day, "movies": [], "error": error}
