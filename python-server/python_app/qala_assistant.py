"""Qala AI-дің жергілікті режимі: Gemini кілті жоқ кезде QALA-ның нақты деректерінен жауап береді.

Сұрақ тілі анықталады (қазақша / орысша / ағылшынша), ниеті кілт сөздермен табылады,
жауап тек нақты дереккөздерден құрастырылады (ойдан шығарылған сан жоқ).
"""
from __future__ import annotations

import json
import re
import urllib.request
from datetime import date, datetime
from typing import Any, Callable

KK_LETTERS = re.compile(r"[әғқңөұүһі]", re.I)
LATIN = re.compile(r"[a-z]", re.I)
CYR = re.compile(r"[а-яё]", re.I)

INTENTS: list[tuple[str, re.Pattern[str]]] = [
    ("appeals", re.compile(r"өтініш|обращен|appeal|жалоб|шағым|заявк", re.I)),
    ("weather", re.compile(r"погод|ауа рай|weather|температур|аяз|мороз|қар жа|снег|жаңбыр|дожд|градус|°", re.I)),
    ("rates", re.compile(r"курс|валют|доллар|евро|рубл|юан|бағам|dollar|euro|exchange|\busd\b|\beur\b|\brub\b", re.I)),
    ("movies", re.compile(r"кино|фильм|сеанс|movie|cinema|film|трейлер", re.I)),
    ("events", re.compile(r"концерт|афиш|театр|іс-шара|шара|event|concert|show|стендап|выставк|көрме", re.I)),
    ("news", re.compile(r"жаңалық|новост|news|что нового|не жаңа", re.I)),
    ("prayer", re.compile(r"намаз|prayer|азан|ораза", re.I)),
    ("traffic", re.compile(r"пробк|кептеліс|traffic|затор|жол жағдай", re.I)),
    ("radio", re.compile(r"радио|radio", re.I)),
]

T = {
    "kk": {
        "src": "Дереккөз", "none": "Қазір дерек жоқ — интернетті тексеріңіз.",
        "weather": "Астанада қазір {t}°, сезіледі {f}°, жел {w} м/с. {d}.",
        "weather_days": "Алдағы күндер: {days}.",
        "rates": "Ұлттық бағам емес, нарықтық бағам (₸): {r}.",
        "movies": "Бүгін Астана кинотеатрларында {n} фильм. Мысалы: {m}. Толығы — Qino бөлімінде.",
        "events": "Жақын іс-шаралар: {e}. Барлығы {n} — «Афиша · Спорт» бөлімінде.",
        "news": "Соңғы жаңалықтар: {n}",
        "appeals": "Сізде {open} ашық өтініш бар (барлығы {total}). {last}",
        "appeals_last": "Соңғысы: {reg} — {status}.",
        "prayer": "Бүгінгі намаз уақыттары (Астана): {p}.",
        "traffic": "Кептеліс — QALA моделі (тәуліктің уақыты бойынша), қазір: {s}. Нақты жағдайды картадан қараңыз.",
        "radio": "Радио бөлімінде Қазақ радиосы, Шалқар, Love Radio және тағы {n} станция тікелей эфирде.",
        "help": "Мен QALA деректерінен жауап беремін: ауа райы, валюта бағамы, кино, афиша, жаңалықтар, өтініштеріңіз, намаз уақыты, кептеліс. "
                "Мысалы: «Ертең ауа райы қандай?», «Бүгін қандай фильмдер бар?», «Менің өтініштерім». "
                "Еркін сұрақтарға жауап беру үшін .env файлына GEMINI_API_KEY қосыңыз.",
        "status": {"review": "қаралуда", "in_progress": "орындалуда", "resolved": "шешілді", "rejected": "қабылданбады"},
    },
    "ru": {
        "src": "Источник", "none": "Сейчас нет данных — проверьте интернет.",
        "weather": "В Астане сейчас {t}°, ощущается {f}°, ветер {w} м/с. {d}.",
        "weather_days": "Ближайшие дни: {days}.",
        "rates": "Курс к тенге (₸): {r}.",
        "movies": "Сегодня в кинотеатрах Астаны {n} фильмов. Например: {m}. Полный список — в разделе Qino.",
        "events": "Ближайшие события: {e}. Всего {n} — в разделе «Афиша · Спорт».",
        "news": "Последние новости: {n}",
        "appeals": "У вас {open} открытых обращений (всего {total}). {last}",
        "appeals_last": "Последнее: {reg} — {status}.",
        "prayer": "Время намаза сегодня (Астана): {p}.",
        "traffic": "Пробки — модель QALA по времени суток, сейчас: {s}. Реальную ситуацию смотрите на карте.",
        "radio": "В разделе «Радио» в прямом эфире Қазақ радиосы, Шалқар, Love Radio и ещё {n} станций.",
        "help": "Я отвечаю по данным QALA: погода, курсы валют, кино, афиша, новости, ваши обращения, время намаза, пробки. "
                "Например: «Какая погода завтра?», «Какие фильмы сегодня?», «Мои обращения». "
                "Чтобы отвечать на любые вопросы, добавьте GEMINI_API_KEY в файл .env.",
        "status": {"review": "на рассмотрении", "in_progress": "в работе", "resolved": "решено", "rejected": "отклонено"},
    },
    "en": {
        "src": "Source", "none": "No data right now — check the internet connection.",
        "weather": "Astana now: {t}°, feels like {f}°, wind {w} m/s. {d}.",
        "weather_days": "Next days: {days}.",
        "rates": "Rates to tenge (₸): {r}.",
        "movies": "{n} films are showing in Astana today, e.g. {m}. See the Qino section for all.",
        "events": "Upcoming events: {e}. {n} in total — see “Events · Sport”.",
        "news": "Latest news: {n}",
        "appeals": "You have {open} open appeals ({total} in total). {last}",
        "appeals_last": "Latest: {reg} — {status}.",
        "prayer": "Prayer times today (Astana): {p}.",
        "traffic": "Traffic is a QALA model based on time of day, now: {s}. Check the map for details.",
        "radio": "The Radio section streams Qazaq Radiosy, Shalqar, Love Radio and {n} more stations live.",
        "help": "I answer from QALA data: weather, exchange rates, cinema, events, news, your appeals, prayer times, traffic. "
                "Try: “What's the weather tomorrow?”, “Which films are on today?”, “My appeals”. "
                "Add GEMINI_API_KEY to .env to answer any question.",
        "status": {"review": "under review", "in_progress": "in progress", "resolved": "resolved", "rejected": "rejected"},
    },
}


def detect_lang(text: str) -> str:
    if KK_LETTERS.search(text):
        return "kk"
    lat, cyr = len(LATIN.findall(text)), len(CYR.findall(text))
    return "en" if lat > cyr else "ru"


def detect_intent(text: str) -> str:
    for name, rx in INTENTS:
        if rx.search(text):
            return name
    return "help"


def _get_json(url: str, timeout: float = 6) -> Any:
    req = urllib.request.Request(url, headers={"User-Agent": "QALA/1.0"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


def answer(prompt: str, *, weather: Callable[[], dict], news: Callable[[str], dict], events: Callable[[], dict],
           movies: Callable[[], dict], appeals: Callable[[], dict | None], fetch_json: Callable[[str], Any] = _get_json) -> dict[str, Any]:
    lang = detect_lang(prompt)
    t = T[lang]
    intent = detect_intent(prompt)
    src = ""
    try:
        if intent == "weather":
            w = weather()
            if w.get("temperature") is None:
                return {"reply": t["none"], "intent": intent, "lang": lang}
            reply = t["weather"].format(t=w["temperature"], f=w["apparentTemperature"], w=w["windSpeed"], d=w["description"])
            days = [f"{d['dayLabel']} {d['tempMin']}…{d['tempMax']}°" for d in (w.get("days") or [])[1:4]]
            if days:
                reply += " " + t["weather_days"].format(days=", ".join(days))
            src = "Open-Meteo"
        elif intent == "rates":
            r = fetch_json("https://open.er-api.com/v6/latest/USD").get("rates", {})
            kzt = float(r["KZT"])
            parts = [f"USD {kzt:.2f}"] + [f"{c} {kzt / float(r[c]):.2f}" for c in ("EUR", "RUB", "CNY") if r.get(c)]
            reply, src = t["rates"].format(r=", ".join(parts)), "open.er-api.com"
        elif intent == "movies":
            m = movies().get("movies") or []
            if not m:
                return {"reply": t["none"], "intent": intent, "lang": lang}
            reply, src = t["movies"].format(n=len(m), m=", ".join(x["title"] for x in m[:4])), "kino.kz"
        elif intent == "events":
            ev = events().get("events") or []
            if not ev:
                return {"reply": t["none"], "intent": intent, "lang": lang}
            items = [f"{e['title']} ({e['date'][8:10]}.{e['date'][5:7]})" if e.get("date") else e["title"] for e in ev[:4]]
            reply, src = t["events"].format(e="; ".join(items), n=len(ev)), "kino.kz"
        elif intent == "news":
            n = news(lang).get("items") or []
            if not n:
                return {"reply": t["none"], "intent": intent, "lang": lang}
            reply = t["news"].format(n=" • ".join(x["title"] for x in n[:4]))
            src = ", ".join(sorted({x["source"] for x in n[:4]}))
        elif intent == "appeals":
            a = appeals()
            if not a:
                return {"reply": t["none"], "intent": intent, "lang": lang}
            last = t["appeals_last"].format(reg=a["last_reg"], status=t["status"].get(a["last_status"], a["last_status"])) if a.get("last_reg") else ""
            reply, src = t["appeals"].format(open=a["open"], total=a["total"], last=last), "Qala Жүйе"
        elif intent == "prayer":
            d = fetch_json(f"https://api.aladhan.com/v1/timingsByCity/{date.today():%d-%m-%Y}?city=Astana&country=Kazakhstan&method=3")
            tm = d["data"]["timings"]
            names = {"kk": ["Таң", "Бесін", "Екінті", "Ақшам", "Құтпан"], "ru": ["Фаджр", "Зухр", "Аср", "Магриб", "Иша"], "en": ["Fajr", "Dhuhr", "Asr", "Maghrib", "Isha"]}[lang]
            keys = ["Fajr", "Dhuhr", "Asr", "Maghrib", "Isha"]
            reply, src = t["prayer"].format(p=", ".join(f"{n} {tm[k]}" for n, k in zip(names, keys))), "aladhan.com"
        elif intent == "traffic":
            h = datetime.now().hour
            busy = 8 <= h <= 10 or 17 <= h <= 20
            s = {"kk": ("қарбалас уақыт", "орташа"), "ru": ("час пик", "умеренно"), "en": ("rush hour", "moderate")}[lang][0 if busy else 1]
            reply = t["traffic"].format(s=s)
        elif intent == "radio":
            reply = t["radio"].format(n=30)
        else:
            reply = t["help"]
    except Exception:  # noqa: BLE001 — дереккөз жауап бермесе, жалған дерек бермейміз
        return {"reply": t["none"], "intent": intent, "lang": lang}
    if src:
        reply += f"\n{t['src']}: {src}"
    return {"reply": reply, "intent": intent, "lang": lang}
