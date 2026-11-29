"""Qala AI для обращений: категория, похожие обращения, черновик ответа исполнителю.

ИИ — Gemini (ключ GEMINI_API_KEY в .env). Если ключа нет или Gemini не ответил,
работают правила (ключевые слова и сходство текста), поэтому функции доступны всегда.

Перед отправкой во внешний сервис текст очищается от персональных данных
(почта, телефон, ИИН, номера карт) — закон РК «О персональных данных и их защите».
ИИ ничего не публикует сам: категорию подтверждает житель, ответ отправляет исполнитель.
"""
from __future__ import annotations

import json
import math
import re
import sqlite3
from typing import Any, Callable

REQUEST_CATEGORIES = ["road", "light", "garbage", "water", "heating", "transport", "other"]
REQUEST_KINDS = ["complaint", "statement", "proposal", "inquiry"]

# Ключевые слова (русский и казахский), основы слов — без окончаний
CATEGORY_RULES: list[tuple[str, re.Pattern[str]]] = [
    ("light", re.compile(r"фонар|освещ|свет(?!офор)|ламп|темн|шам|жарық|жарығ|қараңғы", re.I)),
    ("road", re.compile(r"яма|ямы|асфальт|дорог|тротуар|разметк|переход|бордюр|люк|жол|шұңқыр|өткел|асфальт", re.I)),
    ("garbage", re.compile(r"мусор|свалк|контейнер|отход|грязь|убор|қоқыс|контейнер|лас|тазала", re.I)),
    ("water", re.compile(r"вод[аыуе]|водопровод|канализ|протеч|течь|затоп|кран|су\b|суы|құбыр|ағып", re.I)),
    ("heating", re.compile(r"отоплен|батаре|тепл|холодно в квартир|градус|жылу|жылы|салқын|суық", re.I)),
    ("transport", re.compile(r"автобус|остановк|маршрут|светофор|проезд|транспорт|аялдама|бағдаршам|көлік", re.I)),
]
KIND_RULES: list[tuple[str, re.Pattern[str]]] = [
    ("proposal", re.compile(r"предлага|предложени|было бы хорошо|хорошо бы|прошу установить|ұсыныс|ұсынамын|орнатса", re.I)),
    ("inquiry", re.compile(r"прошу сообщить|прошу разъясн|когда будет|подскажите|почему|сұрау|қашан|неге|түсіндір", re.I)),
    ("statement", re.compile(r"прошу устранить|прошу провести|прошу принять|прошу|өтінемін|сұраймын", re.I)),
]

PII_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+"), "[почта]"),
    (re.compile(r"(?<!\d)(?:\d[ -]?){16,19}(?!\d)"), "[карта]"),
    (re.compile(r"(?<!\d)\d{12}(?!\d)"), "[ИИН]"),
    (re.compile(r"(?:\+?7|8)[\s(-]*\d{3}[\s)-]*\d{3}[\s-]*\d{2}[\s-]*\d{2}"), "[телефон]"),
]


def scrub_pii(text: str) -> str:
    """Удаляет почту, телефоны, ИИН и номера карт до отправки текста во внешний ИИ."""
    out = text or ""
    for pattern, repl in PII_PATTERNS:
        out = pattern.sub(repl, out)
    return out[:2000]


# --------------------------------------------------------------------------- #
# Вызов Gemini (подставляется из qala_system, чтобы тесты могли его заменить)
# --------------------------------------------------------------------------- #
AskFn = Callable[[str, str], "str | None"]


def _ask_json(ask: AskFn | None, prompt: str, system: str) -> dict[str, Any] | None:
    if ask is None:
        return None
    raw = ask(prompt, system)
    if not raw:
        return None
    m = re.search(r"\{.*\}", raw, re.S)
    if not m:
        return None
    try:
        data = json.loads(m.group(0))
    except json.JSONDecodeError:
        return None
    return data if isinstance(data, dict) else None


# --------------------------------------------------------------------------- #
# 1. Категория и вид обращения
# --------------------------------------------------------------------------- #
def classify_rules(text: str) -> dict[str, Any]:
    t = text or ""
    scores = {c: len(p.findall(t)) for c, p in CATEGORY_RULES}
    best = max(scores, key=lambda c: scores[c])
    category = best if scores[best] > 0 else "other"
    kind = next((k for k, p in KIND_RULES if p.search(t)), "complaint")
    total = sum(scores.values())
    confidence = round(scores[best] / total, 2) if total else 0.3
    return {"category": category, "kind": kind, "confidence": confidence, "source": "rules", "reason": ""}


def classify(text: str, ask: AskFn | None) -> dict[str, Any]:
    text = (text or "").strip()
    rules = classify_rules(text)
    if len(text) < 10:
        return rules
    system = (
        "Ты классифицируешь обращения жителей Астаны в акимат (аналог eOtinish). "
        f"Категории: {', '.join(REQUEST_CATEGORIES)} (road — дороги и тротуары, light — освещение, garbage — мусор, "
        "water — вода и канализация, heating — отопление, transport — общественный транспорт и светофоры, other — другое). "
        f"Виды: {', '.join(REQUEST_KINDS)} (complaint — жалоба, statement — заявление/просьба, proposal — предложение, inquiry — запрос информации). "
        'Ответь только JSON: {"category": "...", "kind": "...", "confidence": 0..1, "reason": "одно короткое предложение на языке обращения"}.'
    )
    data = _ask_json(ask, f"Текст обращения:\n{scrub_pii(text)}", system)
    if not data or data.get("category") not in REQUEST_CATEGORIES:
        return rules
    try:
        conf = max(0.0, min(1.0, float(data.get("confidence", 0.7))))
    except (TypeError, ValueError):
        conf = 0.7
    return {
        "category": data["category"],
        "kind": data.get("kind") if data.get("kind") in REQUEST_KINDS else rules["kind"],
        "confidence": round(conf, 2),
        "source": "gemini",
        "reason": str(data.get("reason") or "")[:200],
    }


# --------------------------------------------------------------------------- #
# 2. Похожие обращения рядом (поиск дублей)
# --------------------------------------------------------------------------- #
_WORD = re.compile(r"[a-zа-яёәғқңөұүһі]{3,}", re.I)
_STOP = {"что", "как", "это", "для", "при", "уже", "все", "нет", "очень", "около", "возле", "есть", "был", "была", "были",
         "және", "мен", "бұл", "жоқ", "бар", "өте", "үшін", "жанында"}


def _stems(text: str) -> set[str]:
    return {w.lower()[:5] for w in _WORD.findall(text or "") if w.lower() not in _STOP}


def _km(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    r = 6371.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lng2 - lng1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(a))


def find_similar(conn: sqlite3.Connection, text: str, lat: float | None, lng: float | None, category: str | None,
                 user_id: int, ask: AskFn | None, radius_km: float = 0.4, limit: int = 3) -> dict[str, Any]:
    if lat is None or lng is None:
        return {"items": [], "source": "rules"}
    dlat, dlng = radius_km / 111.0, radius_km / 70.0  # широта Астаны ~51°
    rows = conn.execute(
        "SELECT id, reg_no, category, status, description, address, lat, lng, created_at, user_id, "
        "(SELECT COUNT(*) FROM request_votes v WHERE v.request_id = r.id) AS votes "
        "FROM citizen_requests r WHERE status IN ('review','in_progress') AND is_public = 1 AND lat BETWEEN ? AND ? "
        "AND lng BETWEEN ? AND ? AND created_at >= datetime('now', '-90 days') ORDER BY created_at DESC LIMIT 60",
        (lat - dlat, lat + dlat, lng - dlng, lng + dlng),
    ).fetchall()
    mine = _stems(text)
    candidates = []
    for r in rows:
        dist = _km(lat, lng, r["lat"], r["lng"])
        if dist > radius_km:
            continue
        other = _stems(r["description"])
        overlap = len(mine & other) / max(1, len(mine | other))
        score = overlap + (0.35 if category and r["category"] == category else 0) + max(0.0, 0.25 * (1 - dist / radius_km))
        candidates.append({"row": r, "dist": dist, "score": score})
    candidates.sort(key=lambda c: c["score"], reverse=True)
    top = [c for c in candidates if c["score"] >= 0.45][:6]
    source = "rules"

    # Gemini уточняет, какие кандидаты — та же самая проблема
    if top and ask is not None and len((text or "").strip()) >= 10:
        listing = "\n".join(f"{i + 1}. [{c['row']['category']}] {scrub_pii(c['row']['description'])}" for i, c in enumerate(top))
        data = _ask_json(
            ask,
            f"Новое обращение:\n{scrub_pii(text)}\n\nОбращения рядом:\n{listing}",
            "Определи, какие из обращений рядом описывают ту же самую проблему, что и новое (тот же объект и та же неисправность). "
            'Ответь только JSON: {"same": [номера]}.',
        )
        if data and isinstance(data.get("same"), list):
            picked = {int(n) - 1 for n in data["same"] if str(n).isdigit()}
            top = [c for i, c in enumerate(top) if i in picked]
            source = "gemini"
    items = [
        {
            "id": c["row"]["id"], "reg_no": c["row"]["reg_no"], "category": c["row"]["category"], "status": c["row"]["status"],
            "description": c["row"]["description"], "address": c["row"]["address"], "votes": c["row"]["votes"],
            "distance_m": int(round(c["dist"] * 1000)), "mine": c["row"]["user_id"] == user_id,
            "created_at": c["row"]["created_at"],
        }
        for c in top[:limit]
    ]
    return {"items": items, "source": source}


# --------------------------------------------------------------------------- #
# 3. Черновик ответа для исполнителя
# --------------------------------------------------------------------------- #
DRAFT_TEMPLATES = {
    "ru": {
        "in_progress": "Ваше обращение {reg} принято в работу. Ответственная организация: {agency}. Выезд специалистов запланирован в течение 3 рабочих дней, о результате сообщим дополнительно.",
        "resolved": "По вашему обращению {reg} проблема устранена: {fix}. Благодарим за обращение.",
        "rejected": "Ваше обращение {reg} рассмотрено. Вопрос не относится к компетенции организации «{agency}»; рекомендуем обратиться в акимат района или по номеру 109.",
    },
    "kk": {
        "in_progress": "Сіздің {reg} өтінішіңіз жұмысқа алынды. Жауапты мекеме: {agency}. Мамандар 3 жұмыс күні ішінде шығады, нәтижесі туралы қосымша хабарлаймыз.",
        "resolved": "Сіздің {reg} өтінішіңіз бойынша мәселе шешілді: {fix}. Өтінішіңізге рахмет.",
        "rejected": "Сіздің {reg} өтінішіңіз қаралды. Мәселе «{agency}» құзыретіне жатпайды; аудан әкімдігіне немесе 109 нөміріне хабарласуды ұсынамыз.",
    },
}
FIX_TEXT = {
    "ru": {"road": "участок дороги отремонтирован", "light": "освещение восстановлено", "garbage": "территория очищена, мусор вывезен",
           "water": "неисправность устранена, водоснабжение восстановлено", "heating": "теплоснабжение нормализовано",
           "transport": "перевозчику вынесено предупреждение, соблюдение графика взято на контроль", "other": "приняты необходимые меры"},
    "kk": {"road": "жол учаскесі жөнделді", "light": "жарық қалпына келтірілді", "garbage": "аумақ тазартылып, қоқыс шығарылды",
           "water": "ақау жойылып, сумен жабдықтау қалпына келтірілді", "heating": "жылу беру қалыпқа келтірілді",
           "transport": "тасымалдаушыға ескерту жасалып, кесте бақылауға алынды", "other": "қажетті шаралар қабылданды"},
}

KK_LETTERS = re.compile("[әғқңөұүһіӘҒҚҢӨҰҮҺІ]")


def appeal_lang(text: str) -> str:
    return "kk" if KK_LETTERS.search(text or "") else "ru"


def draft_answer(appeal: dict[str, Any], agency: str, status: str, ask: AskFn | None) -> dict[str, Any]:
    lang = appeal_lang(appeal.get("description", ""))
    status = status if status in ("in_progress", "resolved", "rejected") else "resolved"
    template = DRAFT_TEMPLATES[lang][status].format(reg=appeal.get("reg_no", ""), agency=agency, fix=FIX_TEXT[lang].get(appeal.get("category", "other"), FIX_TEXT[lang]["other"]))
    goal = {"in_progress": "обращение взято в работу (что и когда будет сделано)", "resolved": "проблема решена (что именно сделано)", "rejected": "вежливый мотивированный отказ и куда обратиться"}[status]
    system = (
        "Ты помогаешь исполнителю акимата Астаны написать официальный ответ жителю на обращение (как в eOtinish). "
        f"Пиши на {'казахском' if lang == 'kk' else 'русском'} языке, вежливо и конкретно, 2–4 предложения, без выдуманных дат и фамилий. "
        "Не обещай того, чего нет в данных. Укажи номер обращения. Ответь только текстом ответа."
    )
    prompt = (
        f"Номер: {appeal.get('reg_no')}\nКатегория: {appeal.get('category')}\nОрганизация: {agency}\n"
        f"Что нужно сообщить: {goal}\nТекст обращения:\n{scrub_pii(appeal.get('description', ''))}"
    )
    text = ask(prompt, system) if ask is not None else None
    if text and len(text.strip()) >= 20:
        return {"text": text.strip()[:2000], "source": "gemini", "lang": lang}
    return {"text": template, "source": "rules", "lang": lang}
