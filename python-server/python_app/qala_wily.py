"""Qala Qino ↔ Wily интеграциясы (толық: QALA өзі кіреді және токенді жаңартады).

Wily API (пайдаланушының тіркелгісі, каталогы тегін ашық):
  POST /v1/auth/request-code  {email}                       → поштаға код
  POST /v1/auth/verify-code   {email, code, device{...}}     → access_token, refresh_token, expires_in
  POST /v1/auth/refresh       {refresh_token}                → жаңа токендер
  GET  /v1/catalog                                           → каталог
  POST /v1/catalog/search/grouped {query}                    → іздеу

Токендер серверде ғана сақталады (DATA_DIR/wily_auth.json), браузерге берілмейді.
WILY_TOKEN=.env — қолмен берілген access_token (қосымша нұсқа, жаңартылмайды).
"""
from __future__ import annotations

import json
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path
from typing import Any

API_HOSTS = [h.strip() for h in (os.environ.get("WILY_API_BASE") or "https://wily-aaa.com,https://wily-aaa.org").split(",") if h.strip()]
DEVICE_NAME = "QALA Qino"
DEVICE_PLATFORM = "web"

_lock = threading.Lock()
_cache: dict[str, tuple[float, Any]] = {}
_DATA_DIR: Path = Path(".")


def init(data_dir: Path) -> None:
    global _DATA_DIR
    _DATA_DIR = data_dir


def _auth_path() -> Path:
    return _DATA_DIR / "wily_auth.json"


def _load_auth() -> dict[str, Any]:
    try:
        return json.loads(_auth_path().read_text("utf-8"))
    except Exception:  # noqa: BLE001
        return {}


def _save_auth(d: dict[str, Any]) -> None:
    try:
        tmp = _auth_path().with_suffix(".tmp")
        tmp.write_text(json.dumps(d, ensure_ascii=False), "utf-8")
        tmp.replace(_auth_path())
    except OSError:
        pass


def device_id() -> str:
    p = _DATA_DIR / "wily_device.txt"
    try:
        hw = p.read_text("utf-8").strip()
        if hw:
            return hw
    except OSError:
        pass
    hw = f"qala-{uuid.uuid4().hex}"
    try:
        p.write_text(hw, "utf-8")
    except OSError:
        pass
    return hw


def configured() -> bool:
    return bool(os.environ.get("WILY_TOKEN", "").strip()) or bool(_load_auth().get("access_token"))


def status() -> dict[str, Any]:
    env = os.environ.get("WILY_TOKEN", "").strip()
    auth = _load_auth()
    return {
        "connected": bool(env or auth.get("access_token")),
        "mode": "manual" if env else ("login" if auth.get("access_token") else "none"),
        "email": auth.get("email", ""),
        "connectedAt": auth.get("connected_at", ""),
    }


# --------------------------------------------------------------------------- #
# Төмен деңгейлі HTTP
# --------------------------------------------------------------------------- #
def _http(method: str, path: str, body: dict | None = None, token: str | None = None, timeout: float = 12) -> tuple[int, Any]:
    data = json.dumps(body).encode("utf-8") if body is not None else None
    headers = {"Accept": "application/json", "User-Agent": "QALA/1.0", "Origin": "https://wily-app.com"}
    if data is not None:
        headers["Content-Type"] = "application/json"
    if token:
        headers["Authorization"] = token if token.lower().startswith("bearer ") else f"Bearer {token}"
    last: Exception | None = None
    for host in API_HOSTS:
        req = urllib.request.Request(host + path, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                raw = r.read().decode("utf-8")
                try:
                    return r.status, json.loads(raw)
                except json.JSONDecodeError:
                    return r.status, {"_raw": raw[:300]}
        except urllib.error.HTTPError as e:
            try:
                return e.code, json.loads(e.read().decode("utf-8"))
            except Exception:  # noqa: BLE001
                return e.code, {"error": f"HTTP {e.code}"}
        except Exception as e:  # noqa: BLE001
            last = e
    return 502, {"error": f"Wily API қолжетімсіз: {last}"}


def _current_token() -> str | None:
    env = os.environ.get("WILY_TOKEN", "").strip()
    if env:
        return env
    return _load_auth().get("access_token")


def _store_tokens(payload: dict[str, Any], email: str | None = None) -> None:
    auth = _load_auth()
    access = payload.get("access_token")
    if not access:
        return
    auth["access_token"] = access
    if payload.get("refresh_token"):
        auth["refresh_token"] = payload["refresh_token"]
    exp = payload.get("expires_in")
    auth["expires_at"] = time.time() + float(exp) - 60 if exp else 0
    if email:
        auth["email"] = email
        auth["connected_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    _save_auth(auth)


def _refresh() -> bool:
    auth = _load_auth()
    rt = auth.get("refresh_token")
    if not rt:
        return False
    st, data = _http("POST", "/v1/auth/refresh", {"refresh_token": rt})
    if st == 200 and isinstance(data, dict) and data.get("access_token"):
        _store_tokens(data)
        return True
    return False


def _api(method: str, path: str, body: dict | None = None) -> tuple[int, Any]:
    """Токенмен сұрау; 401 болса — бір рет жаңартып, қайталау."""
    token = _current_token()
    if not token:
        return 401, {"error": "Wily қосылмаған"}
    with _lock:
        # Мерзімі өткен болса — алдын ала жаңарту (env токен жаңартылмайды)
        if not os.environ.get("WILY_TOKEN", "").strip():
            auth = _load_auth()
            if auth.get("expires_at") and time.time() >= auth["expires_at"]:
                _refresh()
                token = _current_token()
    st, data = _http(method, path, body, token=token)
    if st == 401 and not os.environ.get("WILY_TOKEN", "").strip():
        with _lock:
            if _refresh():
                st, data = _http(method, path, body, token=_current_token())
    return st, data


# --------------------------------------------------------------------------- #
# Кіру (QALA өзі)
# --------------------------------------------------------------------------- #
def request_code(email: str) -> tuple[int, Any]:
    email = (email or "").strip()
    if "@" not in email:
        return 400, {"ok": False, "error": "Поштаны дұрыс енгізіңіз"}
    st, data = _http("POST", "/v1/auth/request-code", {"email": email})
    if st in (200, 201, 202, 204):
        return 200, {"ok": True}
    msg = data.get("message") if isinstance(data, dict) else None
    return (st if st >= 400 else 502), {"ok": False, "error": msg or "Wily код жібере алмады"}


def verify_code(email: str, code: str) -> tuple[int, Any]:
    email, code = (email or "").strip(), (code or "").strip()
    if not email or not code:
        return 400, {"ok": False, "error": "Пошта мен кодты енгізіңіз"}
    body = {
        "email": email,
        "code": code,
        "device": {"platform": DEVICE_PLATFORM, "name": DEVICE_NAME, "hardware_id": device_id()},
    }
    st, data = _http("POST", "/v1/auth/verify-code", body)
    if st == 200 and isinstance(data, dict) and data.get("access_token"):
        _store_tokens(data, email=email)
        _cache.clear()
        return 200, {"ok": True, "email": email}
    msg = data.get("message") if isinstance(data, dict) else None
    return (st if st >= 400 else 502), {"ok": False, "error": msg or "Код қате немесе мерзімі өтті"}


def disconnect() -> None:
    try:
        _auth_path().unlink()
    except OSError:
        pass
    _cache.clear()


# --------------------------------------------------------------------------- #
# Жауапты икемді талдау
# --------------------------------------------------------------------------- #
def _first(d: dict, *keys: str, default: Any = None) -> Any:
    for k in keys:
        if isinstance(d, dict) and d.get(k) not in (None, ""):
            return d[k]
    return default


def _poster(d: dict) -> str:
    pv = _first(d, "poster_variants", "posters", "images")
    if isinstance(pv, list) and pv:
        first = pv[0]
        if isinstance(first, str):
            return first
        if isinstance(first, dict):
            return str(_first(first, "url", "src", "href", default=""))
    if isinstance(pv, dict):
        return str(_first(pv, "md", "lg", "sm", "url", default=""))
    return str(_first(d, "poster", "poster_url", "posterUrl", "image", "cover", default=""))


def map_title(d: dict) -> dict[str, Any]:
    tid = _first(d, "id", "title_id", "titleId", "uuid")
    kind = str(_first(d, "type", "kind", "media_type", "mediaType", default="")).lower()
    is_series = "series" in kind or "serial" in kind or "tv" in kind or bool(_first(d, "seasons", "season_count", "seasons_count"))
    return {
        "id": str(tid) if tid is not None else "",
        "title": str(_first(d, "title", "name", "original_title", default="")),
        "originalTitle": str(_first(d, "original_title", "originalTitle", default="")),
        "year": _first(d, "year", "release_year", "year_of_release"),
        "kind": "series" if is_series else "movie",
        "genres": [g if isinstance(g, str) else str(_first(g, "title", "name", default="")) for g in (_first(d, "genres", default=[]) or [])][:4],
        "rating": _first(d, "rating", "imdb_rating", "score"),
        "ageRating": _first(d, "age", "age_rating", "ageRating"),
        "poster": _poster(d),
        "seasonCount": _first(d, "season_count", "seasons_count", "seasonCount"),
    }


def _collect(node: Any, out: list[dict], seen: set[str], limit: int) -> None:
    if len(out) >= limit:
        return
    if isinstance(node, list):
        for x in node:
            _collect(x, out, seen, limit)
    elif isinstance(node, dict):
        if any(k in node for k in ("id", "title_id", "titleId")) and any(k in node for k in ("title", "name", "original_title")):
            m = map_title(node)
            if m["id"] and m["id"] not in seen:
                seen.add(m["id"])
                out.append(m)
        for v in node.values():
            _collect(v, out, seen, limit)


def catalog(limit: int = 60, ttl: float = 300) -> dict[str, Any]:
    hit = _cache.get("catalog")
    if hit and time.time() - hit[0] < ttl:
        return hit[1]
    st, data = _api("GET", "/v1/catalog")
    if st != 200:
        return {"ok": False, "status": st, "error": _first(data if isinstance(data, dict) else {}, "message", "error", default="Wily: каталог қолжетімсіз"), "titles": []}
    titles: list[dict] = []
    _collect(data, titles, set(), limit)
    sections = []
    secs = (data.get("sections") or data.get("rails") or data.get("rows")) if isinstance(data, dict) else None
    if isinstance(secs, list):
        for sec in secs[:12]:
            st2: list[dict] = []
            _collect(sec.get("items") or sec.get("titles") or sec if isinstance(sec, dict) else sec, st2, set(), 30)
            if st2:
                sections.append({"title": str(_first(sec, "title", "name", default="")), "titles": st2})
    res = {"ok": True, "titles": titles, "sections": sections}
    _cache["catalog"] = (time.time(), res)
    return res


def search(query: str, limit: int = 30) -> dict[str, Any]:
    query = (query or "").strip()
    if len(query) < 2:
        return {"ok": True, "query": query, "movies": [], "series": []}
    # Wily-дің /v1/catalog/search/grouped эндпоинті GET (query string) күтеді, POST емес.
    # Параметр атын білмейміз — бірнешеуін сынап, НАҚТЫ нәтиже бергенінде тоқтаймыз
    # (жай 200 болса да бос болуы мүмкін).
    st, data = None, None
    for params in (
        {"query": query, "limit": limit},
        {"q": query, "limit": limit},
        {"search": query, "limit": limit},
        {"keyword": query, "limit": limit},
        {"term": query},
    ):
        qs = urllib.parse.urlencode(params)
        s2, d2 = _api("GET", f"/v1/catalog/search/grouped?{qs}")
        if s2 == 200:
            st, data = s2, d2
            probe: list[dict] = []
            _collect(d2, probe, set(), 1)
            if probe:
                break  # нақты нәтиже тапты — дұрыс параметр осы
        elif st is None:
            st, data = s2, d2

    def group(*keys: str) -> list[dict]:
        if not isinstance(data, dict):
            return []
        for k in keys:
            node = data.get(k)
            if node is None and isinstance(data.get("groups"), dict):
                node = data["groups"].get(k)
            if node:
                out: list[dict] = []
                _collect(node, out, set(), limit)
                if out:
                    return out
        return []

    movies = group("movies", "films")
    series = group("series", "shows", "tv")
    if not movies and not series and isinstance(data, dict):
        allt: list[dict] = []
        _collect(data, allt, set(), limit)
        movies = [t for t in allt if t["kind"] == "movie"]
        series = [t for t in allt if t["kind"] == "series"]

    # Wily іздеуі ештеңе таппаса — бүкіл каталогтан жергілікті сүземіз (сенімдірек).
    if not movies and not series:
        st3, cat = _api("GET", "/v1/catalog")
        if st3 == 200:
            allt = []
            _collect(cat, allt, set(), 3000)
            tokens = [t for t in re.split(r"[^\w]+", query.lower()) if t]
            def _match(title: str) -> bool:
                norm = title.lower()
                return all(tok in norm for tok in tokens) if tokens else False
            matched = [t for t in allt if _match(str(t.get("title", "")))]
            movies = [t for t in matched if t["kind"] == "movie"][:limit]
            series = [t for t in matched if t["kind"] == "series"][:limit]

    return {"ok": True, "query": query, "movies": movies, "series": series}


def title_detail(title_id: str) -> dict[str, Any]:
    for path in (f"/v1/catalog/titles/{urllib.parse.quote(title_id)}", f"/v1/titles/{urllib.parse.quote(title_id)}"):
        st, data = _api("GET", path)
        if st == 200 and isinstance(data, dict):
            return {"ok": True, "title": {**map_title(data), "description": str(_first(data, "description", "overview", "synopsis", default=""))}}
    return {"ok": False, "error": "Wily: тайтл табылмады"}


def watch_url(title_id: str) -> str:
    return f"https://wily-app.com/#/player?titleId={urllib.parse.quote(title_id)}"


def raw(path: str) -> tuple[int, Any]:
    if not path.startswith("/v1/"):
        return 400, {"error": "тек /v1/ жолдары"}
    return _api("GET", path)
