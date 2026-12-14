"""QALA Music ↔ Яндекс Музыка (перенесено из «Толқын»).

Только стандартная библиотека. Токен каждого пользователя QALA хранится на сервере
(DATA_DIR/yandex_music.json) и никогда не отдаётся в браузер.

Вход:
  * по коду (device flow): POST oauth.yandex.ru/device/code → пользователь вводит код на ya.ru/device,
    сервер опрашивает oauth.yandex.ru/token;
  * или вставкой готового OAuth-токена.

Музыка:
  GET  /account/status                         → uid, логин
  GET  /users/{uid}/likes/tracks               → все id «Мне нравится» (у вас 800+ — грузим постранично)
  POST /tracks  track-ids=…                    → данные треков
  GET  /search?type=track                      → поиск
  GET  /rotor/station/user:onyourwave/tracks   → «Моя волна»
  GET  /tracks/{id}/download-info              → ссылка на mp3 (подписывается md5)
"""
from __future__ import annotations

import hashlib
import json
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any, Callable

API = "https://api.music.yandex.net"
OAUTH = "https://oauth.yandex.ru"
# Публичные client_id/secret официального Android-клиента (их же использует библиотека yandex-music)
CLIENT_ID = "23cabbbdc6cd418abb4b39c32c41195d"
CLIENT_SECRET = "53bc75238f0c4d08a118e51fe9203300"
SIGN_SALT = "XGRlBW9FXlekgbPrRHuSiA"
HEADERS = {
    "User-Agent": "Yandex-Music-API",
    "X-Yandex-Music-Client": "YandexMusicAndroid/24023621",
    "Accept-Language": "ru",
}


class MusicError(Exception):
    def __init__(self, status: int, error: str, message: str):
        super().__init__(message)
        self.status, self.error, self.message = status, error, message


# Транспорт вынесен, чтобы тесты могли подменить сеть
Transport = Callable[[str, str, dict[str, str], bytes | None, int], tuple[int, bytes]]


def _http(method: str, url: str, headers: dict[str, str], body: bytes | None, timeout: int) -> tuple[int, bytes]:
    req = urllib.request.Request(url, data=body, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()


_transport: Transport = _http
_lock = threading.Lock()
_DATA_DIR = Path(".")
_devices: dict[int, dict[str, Any]] = {}  # user_id → активный вход по коду
_likes_cache: dict[int, tuple[float, list[str]]] = {}
_track_cache: dict[str, dict[str, Any]] = {}
_stream_cache: dict[str, tuple[float, str]] = {}


def init(data_dir: Path, transport: Transport | None = None) -> None:
    global _DATA_DIR, _transport
    _DATA_DIR = data_dir
    if transport is not None:
        _transport = transport


# --------------------------------------------------------------------------- #
# Хранилище токенов
# --------------------------------------------------------------------------- #
def _store_path() -> Path:
    return _DATA_DIR / "yandex_music.json"


def _load() -> dict[str, Any]:
    try:
        d = json.loads(_store_path().read_text("utf-8"))
        return d if isinstance(d, dict) else {}
    except Exception:  # noqa: BLE001
        return {}


def _save(d: dict[str, Any]) -> None:
    tmp = _store_path().with_suffix(".tmp")
    tmp.write_text(json.dumps(d, ensure_ascii=False), "utf-8")
    tmp.replace(_store_path())


def _account(user_id: int) -> dict[str, Any] | None:
    with _lock:
        return _load().get(str(user_id))


def _require(user_id: int) -> dict[str, Any]:
    acc = _account(user_id)
    if not acc or not acc.get("token"):
        raise MusicError(409, "not_connected", "Яндекс Музыка не подключена")
    return acc


# --------------------------------------------------------------------------- #
# HTTP к Яндексу
# --------------------------------------------------------------------------- #
def _api(token: str, method: str, path: str, form: dict[str, str] | None = None, timeout: int = 15) -> Any:
    headers = dict(HEADERS)
    if token:
        headers["Authorization"] = f"OAuth {token}"
    body = None
    if form is not None:
        body = urllib.parse.urlencode(form).encode()
        headers["Content-Type"] = "application/x-www-form-urlencoded"
    try:
        status, raw = _transport(method, API + path, headers, body, timeout)
    except Exception as e:  # noqa: BLE001
        raise MusicError(502, "yandex_unreachable", f"Яндекс Музыка недоступна: {e}") from None
    if status in (401, 403):
        raise MusicError(401, "token_invalid", "Токен Яндекса недействителен или истёк — войдите заново")
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise MusicError(502, "yandex_bad_response", f"Яндекс ответил {status}") from None
    if status >= 400:
        err = data.get("error") if isinstance(data, dict) else None
        msg = (err or {}).get("message") if isinstance(err, dict) else None
        raise MusicError(502, "yandex_error", msg or f"Ошибка Яндекса ({status})")
    return data.get("result") if isinstance(data, dict) else data


def _oauth(path: str, form: dict[str, str]) -> tuple[int, dict[str, Any]]:
    body = urllib.parse.urlencode(form).encode()
    headers = {"Content-Type": "application/x-www-form-urlencoded", "User-Agent": HEADERS["User-Agent"]}
    try:
        status, raw = _transport("POST", OAUTH + path, headers, body, 15)
    except Exception as e:  # noqa: BLE001
        raise MusicError(502, "yandex_unreachable", f"oauth.yandex.ru недоступен: {e}") from None
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        data = {}
    return status, data if isinstance(data, dict) else {}


# --------------------------------------------------------------------------- #
# Подключение
# --------------------------------------------------------------------------- #
def _connect(user_id: int, token: str) -> dict[str, Any]:
    res = _api(token, "GET", "/account/status")
    acc = (res or {}).get("account") or {}
    if not acc.get("uid"):
        raise MusicError(400, "token_invalid", "Токен не подходит для Яндекс Музыки")
    plus = bool(((res or {}).get("plus") or {}).get("hasPlus"))
    rec = {
        "token": token,
        "uid": str(acc["uid"]),
        "login": str(acc.get("login") or ""),
        "name": str(acc.get("displayName") or acc.get("fullName") or acc.get("login") or ""),
        "plus": plus,
        "connected_at": int(time.time()),
    }
    with _lock:
        d = _load()
        d[str(user_id)] = rec
        _save(d)
    _likes_cache.pop(user_id, None)
    return status(user_id)


def status(user_id: int) -> dict[str, Any]:
    acc = _account(user_id)
    if not acc or not acc.get("token"):
        return {"connected": False}
    return {"connected": True, "login": acc.get("login", ""), "name": acc.get("name", ""), "plus": bool(acc.get("plus"))}


def set_token(user_id: int, token: str) -> dict[str, Any]:
    token = token.strip()
    if token.lower().startswith("oauth "):
        token = token[6:].strip()
    if len(token) < 20 or any(c.isspace() for c in token):
        raise MusicError(400, "bad_token", "Похоже, это не токен Яндекса")
    return _connect(user_id, token)


def disconnect(user_id: int) -> None:
    with _lock:
        d = _load()
        d.pop(str(user_id), None)
        _save(d)
    _likes_cache.pop(user_id, None)
    _devices.pop(user_id, None)


def device_start(user_id: int) -> dict[str, Any]:
    st, data = _oauth("/device/code", {"client_id": CLIENT_ID})
    if st >= 400 or not data.get("device_code"):
        raise MusicError(502, "device_failed", data.get("error_description") or "Яндекс не выдал код входа")
    _devices[user_id] = {
        "device_code": data["device_code"],
        "expires": time.time() + int(data.get("expires_in") or 300),
    }
    return {
        "userCode": data.get("user_code", ""),
        "verificationUrl": data.get("verification_url") or "https://ya.ru/device",
        "interval": int(data.get("interval") or 5),
        "expiresIn": int(data.get("expires_in") or 300),
    }


def device_poll(user_id: int) -> dict[str, Any]:
    dev = _devices.get(user_id)
    if not dev:
        raise MusicError(400, "no_device", "Сначала получите код входа")
    if time.time() > dev["expires"]:
        _devices.pop(user_id, None)
        return {"state": "expired"}
    st, data = _oauth("/token", {
        "grant_type": "device_code",
        "code": dev["device_code"],
        "client_id": CLIENT_ID,
        "client_secret": CLIENT_SECRET,
    })
    if st == 200 and data.get("access_token"):
        _devices.pop(user_id, None)
        return {"state": "ok", **_connect(user_id, str(data["access_token"]))}
    err = data.get("error")
    if err in ("authorization_pending", "slow_down"):
        return {"state": "pending"}
    _devices.pop(user_id, None)
    if err == "expired_token":
        return {"state": "expired"}
    return {"state": "denied", "message": data.get("error_description") or str(err or st)}


# --------------------------------------------------------------------------- #
# Треки
# --------------------------------------------------------------------------- #
def _cover(uri: str | None, size: int = 300) -> str:
    if not uri:
        return ""
    return "https://" + uri.replace("%%", f"{size}x{size}")


def normalize(t: dict[str, Any]) -> dict[str, Any]:
    albums = t.get("albums") or []
    alb = albums[0] if albums else {}
    tid = str(t.get("id") or t.get("realId") or "")
    out = {
        "id": tid,
        "albumId": str(alb.get("id") or ""),
        "title": str(t.get("title") or "Без названия") + (f" ({t['version']})" if t.get("version") else ""),
        "artists": ", ".join(str(a.get("name") or "") for a in (t.get("artists") or []) if a.get("name")) or "Неизвестный артист",
        "album": str(alb.get("title") or ""),
        "cover": _cover(t.get("coverUri") or alb.get("coverUri") or (t.get("ogImage") if t.get("ogImage") else None)),
        "durationMs": int(t.get("durationMs") or 0),
        "available": bool(t.get("available", True)),
        "explicit": (t.get("contentWarning") == "explicit"),
    }
    if tid:
        _track_cache[tid] = out
    return out


def _liked_ids(user_id: int, acc: dict[str, Any], force: bool = False) -> list[str]:
    cached = _likes_cache.get(user_id)
    if cached and not force and time.time() - cached[0] < 300:
        return cached[1]
    res = _api(acc["token"], "GET", f"/users/{acc['uid']}/likes/tracks?if-modified-since-revision=0")
    items = ((res or {}).get("library") or {}).get("tracks") or []
    ids = [str(i.get("id")) for i in items if i.get("id")]
    _likes_cache[user_id] = (time.time(), ids)
    return ids


def _tracks_by_ids(token: str, ids: list[str]) -> list[dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    missing = [i for i in ids if i not in _track_cache]
    for start in range(0, len(missing), 100):
        chunk = missing[start:start + 100]
        res = _api(token, "POST", "/tracks", {"track-ids": ",".join(chunk), "with-positions": "false"}, timeout=25)
        for t in res or []:
            n = normalize(t)
            out[n["id"]] = n
    return [out.get(i) or _track_cache[i] for i in ids if (i in out or i in _track_cache)]


def likes(user_id: int, offset: int = 0, limit: int = 100, force: bool = False) -> dict[str, Any]:
    acc = _require(user_id)
    ids = _liked_ids(user_id, acc, force)
    offset = max(0, offset)
    limit = max(1, min(limit, 200))
    page = ids[offset:offset + limit]
    return {"total": len(ids), "offset": offset, "tracks": _tracks_by_ids(acc["token"], page), "likedIds": ids if offset == 0 else None}


def search(user_id: int, query: str) -> dict[str, Any]:
    acc = _require(user_id)
    q = query.strip()[:100]
    if not q:
        return {"tracks": []}
    res = _api(acc["token"], "GET", "/search?" + urllib.parse.urlencode({"text": q, "type": "track", "page": 0, "nocorrect": "false"}))
    results = (((res or {}).get("tracks") or {}).get("results")) or []
    return {"tracks": [normalize(t) for t in results[:40]]}


def wave(user_id: int, after: str = "") -> dict[str, Any]:
    acc = _require(user_id)
    qs = {"settings2": "true"}
    if after:
        qs["queue"] = after
    res = _api(acc["token"], "GET", "/rotor/station/user:onyourwave/tracks?" + urllib.parse.urlencode(qs))
    seq = (res or {}).get("sequence") or []
    return {"tracks": [normalize(s["track"]) for s in seq if isinstance(s, dict) and s.get("track")]}


def set_like(user_id: int, track_id: str, liked: bool) -> dict[str, Any]:
    acc = _require(user_id)
    track_id = str(track_id).split(":")[0]
    if not track_id.isdigit():
        raise MusicError(400, "bad_track", "Неверный id трека")
    action = "add-multiple" if liked else "remove"
    _api(acc["token"], "POST", f"/users/{acc['uid']}/likes/tracks/{action}", {"track-ids": track_id})
    cached = _likes_cache.get(user_id)
    if cached:
        ids = [i for i in cached[1] if i != track_id]
        if liked:
            ids.insert(0, track_id)
        _likes_cache[user_id] = (cached[0], ids)
    return {"ok": True, "liked": liked}


def sign_download(host: str, path: str, ts: str, s: str) -> str:
    sign = hashlib.md5((SIGN_SALT + path[1:] + s).encode("utf-8")).hexdigest()
    return f"https://{host}/get-mp3/{sign}/{ts}{path}"


def _parse_download_xml(raw: bytes) -> dict[str, str]:
    text = raw.decode("utf-8", "replace").strip()
    if text.startswith("{"):
        d = json.loads(text)
        return {k: str(d.get(k) or "") for k in ("host", "path", "ts", "s")}
    root = ET.fromstring(text)
    return {k: (root.findtext(k) or "") for k in ("host", "path", "ts", "s")}


def stream_url(user_id: int, track_id: str) -> str:
    acc = _require(user_id)
    track_id = str(track_id).split(":")[0]
    if not track_id.isdigit():
        raise MusicError(400, "bad_track", "Неверный id трека")
    key = f"{user_id}:{track_id}"
    cached = _stream_cache.get(key)
    if cached and time.time() - cached[0] < 50:
        return cached[1]
    infos = _api(acc["token"], "GET", f"/tracks/{track_id}/download-info") or []
    mp3 = [i for i in infos if i.get("codec") == "mp3" and not i.get("preview")] or [i for i in infos if i.get("codec") == "mp3"]
    if not mp3:
        raise MusicError(404, "no_stream", "Трек недоступен для прослушивания")
    best = max(mp3, key=lambda i: int(i.get("bitrateInKbps") or 0))
    try:
        st, raw = _transport("GET", str(best["downloadInfoUrl"]), {"User-Agent": HEADERS["User-Agent"], "Authorization": f"OAuth {acc['token']}"}, None, 15)
        info = _parse_download_xml(raw)
    except Exception as e:  # noqa: BLE001
        raise MusicError(502, "stream_failed", f"Не удалось получить ссылку на трек: {e}") from None
    if not info["host"] or not info["path"]:
        raise MusicError(502, "stream_failed", "Яндекс не отдал ссылку на трек")
    url = sign_download(info["host"], info["path"], info["ts"], info["s"])
    _stream_cache[key] = (time.time(), url)
    return url
