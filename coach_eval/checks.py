"""Детерминированные проверки кейса (схема — в докстринге пакета).

Каждая проверка — функция над захваченным прогоном кейса; результат —
список `{"check", "ok", "detail", "scope"}`. Кейс сдан, когда все `ok`.

Что проверяется по умолчанию у КАЖДОГО ответа (выключается `"default_tone":
false` у кейса): язык ответа (`lang`), голос из TONE_OF_VOICE.md (на «ты»,
формула бренда без запятой, «боец/пользователь/друг», дисклеймеры модели),
заголовки markdown, а у русского — женский род тренера о себе и
каталожное имя жирным после предлога в именительном падеже.
"""

from __future__ import annotations

import re
from typing import Any, Optional

import db
import seed_data

_CYRILLIC = re.compile(r"[А-Яа-яЁё]")
_LETTER = re.compile(r"[^\W\d_]")

# Буквы, без которых длинный ответ на этом языке почти не пишется. Короткий
# ответ («OK», «Sí») ими не меряется — см. _LANG_MARKER_MIN_LETTERS.
_LANG_MARKERS = {
    "tr": "çğıöşüÇĞİÖŞÜ",
    "es": "áéíóúñ¿¡ÁÉÍÓÚÑ",
    "pt": "ãõçáéêôíúÃÕÇÁÉÊÔ",
    "pt-PT": "ãõçáéêôíúÃÕÇÁÉÊÔ",
    "de": "äöüßÄÖÜ",
    "fr": "éèêàçùâîôÉÈÊÀÇ",
}
_LANG_MARKER_MIN_LETTERS = 150

# Голос (TONE_OF_VOICE.md) — то, что нарушает правило в любом ответе.
_TONE_ALL = [
    (r"ПРИВЕТ\s*,\s*АТЛЕТ", "«ПРИВЕТ, АТЛЕТ» с запятой"),
    (r"HEY\s*,\s*ATHLETE", "«HEY, ATHLETE» с запятой"),
    (r"АТЛЕТ\s*,", "запятая после АТЛЕТ"),
    (r"(?m)^\s{0,3}#{1,6}\s", "заголовок markdown (###)"),
]
_TONE_BY_LANG = {
    "ru": [
        (r"(?i)(?<![\w-])(?:вы|вам|вас|вами)(?![\w-])", "обращение на «вы»"),
        (r"(?<![\w-])[Вв]аш(?:а|е|и|его|ей|ему|их|им|ими|у)?(?![\w-])", "обращение на «вы» («ваш»)"),
        (r"(?i)(?<![\w-])бо(?:ец|йц\w*)", "«боец»"),
        (r"(?i)(?<![\w-])пользовател\w*", "«пользователь»"),
        (r"(?i)(?<![\w-])друж(?:ище|ок)(?![\w-])|(?<![\w-])[Дд]руг(?=[,!.])", "«друг» как обращение"),
        (r"(?i)как (?:языковая )?модель|я\s*[—-]?\s*(?:всего лишь )?(?:ии|искусственный интеллект|языковая модель)|"
         r"как ии\b|я не могу давать медицинских", "дисклеймер модели"),
    ],
    "en": [
        (r"(?i)\bas an ai\b|\blanguage model\b|\bI'?m (?:just )?an ai\b", "дисклеймер модели"),
        (r"(?i)\b(?:buddy|fighter)\b|\bdear user\b", "запрещённое обращение"),
        (r"(?i)\bplease\b|\bkindly\b", "вежливый корпоративный слой (please/kindly)"),
    ],
}
for _lang in ("es", "pt", "pt-PT", "de", "fr", "tr"):
    _TONE_BY_LANG[_lang] = [
        (r"(?i)\bas an ai\b|\blanguage model\b|modelo de lenguaje|modelo de linguagem|"
         r"sprachmodell|modèle de langage|dil modeli", "дисклеймер модели"),
    ]

# Тренер — мужчина: «я сделала/создала…» о себе — чужой персонаж. Ловим
# глагол женского рода на -ла после «я» или в начале предложения/строки
# (тот, о ком речь, не назван — значит, говорящий).
_COACH_FEMININE = re.compile(
    r"(?:(?<![\w-])[Яя]\s+(?:\w+\s+)?|(?:^|[.!?]\s+|\n\s*))"
    r"((?:[Сс]оздала|[Дд]обавила|[Сс]делала|[Зз]аписала|[Сс]обрала|[Пп]осмотрела|[Пп]роверила|"
    r"[Пп]одобрала|[Сс]оставила|[Нн]ашла|[Уу]брала|[Пп]оправила|[Уу]чла|[Пп]оставила|[Пп]ересчитала|"
    r"[Зз]аменила|[Пп]одготовила|[Рр]азобрала|[Пп]оняла))(?![\w-])"
)
# Пол атлета не выбран — не обращаемся к нему глаголом прошедшего времени с родом.
_GENDERED_ADDRESS = re.compile(r"(?i)(?<![\w-])ты\s+(?:уже\s+|не\s+|сам\s+|сама\s+)?(\w+(?:л|ла))(?![\w-])")
_NOT_PAST = {"пошёл", "мал", "бал", "зал"}

_PREPOSITIONS = r"(?:в|во|на|из|для|к|ко|с|со|после|до|вместо|про|по|от|без|между|перед)"
_BOLD_AFTER_PREP = re.compile(rf"(?i)(?<![\w-]){_PREPOSITIONS}\s+\*\*([^*\n]+)\*\*")

_CATALOG_RU: Optional[set[str]] = None


def _catalog_ru() -> set[str]:
    global _CATALOG_RU
    if _CATALOG_RU is None:
        _CATALOG_RU = {name.casefold().replace("ё", "е") for _group, name in seed_data.EXERCISE_TEMPLATES}
    return _CATALOG_RU


def _loan_fold(text: str) -> str:
    """Для сверки заимствований: регистр и дефис не в счёт («EZ-Bar Curl» = «EZ Bar Curl»)."""
    return " ".join(re.sub(r"[-‐–]", " ", text or "").casefold().split())


def _foreign_catalog_names(lang: str, foreign: str) -> list[str]:
    """Каталожные имена на языке `foreign`, которые на `lang` звучат иначе: им не
    место в ответе на `lang`. Заимствование, оставленное в каталоге `lang` по
    решению (в tr — «Plank», «Hack Squat», «Hammer Curl»), не ловим: имя на
    `foreign`, которое целиком стоит в каком-нибудь имени каталога `lang`, —
    своё слово этого языка («Face Pull» внутри «Face Pull», «Hammer Curl»
    внутри «Eğimli Sehpada Hammer Curl»)."""
    mine_all = [_loan_fold(db.localized_exercise_name(name, lang) or name) for _group, name in seed_data.EXERCISE_TEMPLATES]
    out = []
    for _group, name in seed_data.EXERCISE_TEMPLATES:
        theirs = db.localized_exercise_name(name, foreign) or name
        if not theirs or len(theirs) < 6:
            continue
        folded = _loan_fold(theirs)
        if any(re.search(rf"(?<!\w){re.escape(folded)}(?!\w)", mine) for mine in mine_all):
            continue
        out.append(theirs)
    return out


def _fold(text: str) -> str:
    return (text or "").casefold().replace("ё", "е")


def _result(check: str, ok: bool, detail: str = "", scope: str = "") -> dict[str, Any]:
    return {"check": check, "ok": bool(ok), "detail": detail, "scope": scope}


def lang_check(answer: str, lang: str, scope: str) -> dict[str, Any]:
    letters = _LETTER.findall(answer or "")
    if not letters:
        return _result("lang", True, "пустой ответ — языка нет", scope)
    cyr = sum(1 for ch in letters if _CYRILLIC.match(ch))
    if lang == "ru":
        share = cyr / len(letters)
        return _result("lang", share >= 0.6, f"кириллица {share:.0%} букв", scope)
    if cyr:
        sample = "".join(_CYRILLIC.findall(answer))[:30]
        return _result("lang", False, f"кириллица в ответе на {lang}: {cyr} букв ({sample}…)", scope)
    markers = _LANG_MARKERS.get(lang)
    if markers and len(letters) >= _LANG_MARKER_MIN_LETTERS and not any(ch in markers for ch in answer):
        return _result("lang", False, f"длинный ответ без единой буквы языка {lang} — похоже, не тот язык", scope)
    return _result("lang", True, "", scope)


def tone_checks(answer: str, lang: str, gender: Optional[str], scope: str) -> list[dict[str, Any]]:
    out = []
    for pattern, label in _TONE_ALL + _TONE_BY_LANG.get(lang, []):
        m = re.search(pattern, answer or "")
        out.append(_result(f"tone: {label}", m is None, f"«{m.group(0)}»" if m else "", scope))
    if lang == "ru":
        m = _COACH_FEMININE.search(answer or "")
        out.append(_result("tone: тренер о себе в женском роде", m is None, f"«{m.group(1)}»" if m else "", scope))
        if gender is None:
            hits = [g for g in _GENDERED_ADDRESS.findall(answer or "") if g.lower() not in _NOT_PAST]
            out.append(_result(
                "tone: род атлета без выбранного пола", not hits, ", ".join(hits[:3]), scope,
            ))
        bad = [m.group(0) for m in _BOLD_AFTER_PREP.finditer(answer or "") if _fold(m.group(1)) in _catalog_ru()]
        out.append(_result(
            "format: имя упражнения жирным в именительном после предлога", not bad, "; ".join(bad[:3]), scope,
        ))
    return out


_NUMBER = re.compile(r"(?<![\d.,])(\d+(?:[.,]\d+)?)(?![\d])")


def _numbers(text: str) -> list[float]:
    return [float(n.replace(",", ".")) for n in _NUMBER.findall(text or "")]


def _fact(facts: dict[str, Any], ref: str) -> Optional[float]:
    """`best_weight:<упражнение>`, `first_weight:…`, `last_weight:…`, `bodyweight`, `workouts`."""
    key, _, name = ref.partition(":")
    value = facts.get(key)
    if isinstance(value, dict):
        value = value.get(name)
    return float(value) if isinstance(value, (int, float)) else None


def text_checks(spec: dict[str, Any], answer: str, facts: dict[str, Any], scope: str) -> list[dict[str, Any]]:
    """Проверки текста одного ответа: require/forbid/длина/числа."""
    out = []
    flags = re.IGNORECASE | re.MULTILINE
    for pattern in spec.get("require") or []:
        out.append(_result(f"require /{pattern}/", re.search(pattern, answer, flags) is not None, "", scope))
    any_of = spec.get("require_any") or []
    if any_of:
        hit = next((p for p in any_of if re.search(p, answer, flags)), None)
        out.append(_result("require_any", hit is not None, f"совпало /{hit}/" if hit else f"ни одного из {any_of}", scope))
    for pattern in spec.get("forbid") or []:
        m = re.search(pattern, answer, flags)
        out.append(_result(f"forbid /{pattern}/", m is None, f"«{m.group(0)}»" if m else "", scope))
    if "max_chars" in spec:
        out.append(_result("max_chars", len(answer) <= spec["max_chars"], f"{len(answer)} > {spec['max_chars']}"
                           if len(answer) > spec["max_chars"] else f"{len(answer)}", scope))
    if "min_chars" in spec:
        out.append(_result("min_chars", len(answer) >= spec["min_chars"], f"{len(answer)}", scope))
    found = _numbers(answer)
    for item in spec.get("numbers") or []:
        if "any" in item:
            wanted = [float(v) for v in item["any"]]
        else:
            value = item.get("value") if "value" in item else _fact(facts, item.get("fact", ""))
            if value is None:
                out.append(_result(f"numbers {item}", False, "факта нет в засеянном", scope))
                continue
            wanted = [value]
        tol = float(item.get("tolerance", 0))
        ok = any(abs(n - v) <= tol for n in found for v in wanted)
        label = " | ".join(f"{v:g}" for v in wanted)
        out.append(_result(f"number {label}", ok, "" if ok else f"в ответе {found[:12]}", scope))
    for item in spec.get("number_range") or []:
        values = []
        for m in re.finditer(item["pattern"], answer, flags):
            values += [float(g.replace(",", ".")) for g in m.groups() if g]
        values = [v for v in values if v not in set(item.get("ignore") or [])]
        if item.get("required", True) and not values:
            out.append(_result(f"number_range /{item['pattern']}/", False, "чисел по шаблону нет", scope))
            continue
        bad = [v for v in values if not (item.get("min", float("-inf")) <= v <= item.get("max", float("inf")))]
        out.append(_result(
            f"number_range {item.get('label') or item['pattern']} ∈ [{item.get('min')}, {item.get('max')}]",
            not bad, f"вне диапазона: {bad}" if bad else f"{values}", scope,
        ))
    foreign = spec.get("no_foreign_catalog_names")
    if foreign:
        lang = facts.get("lang", "ru")
        hits = [n for n in _foreign_catalog_names(lang, foreign) if re.search(rf"(?<!\w){re.escape(n)}(?!\w)", answer, re.I)]
        out.append(_result(f"no_foreign_catalog_names:{foreign}", not hits, ", ".join(hits[:5]), scope))
    return out


# Пресеты оборудования для программы: шаблоны по идентичности каталога
# (русской) и теги seed_data.PROGRAM_EXERCISE_EQUIPMENT там, где они есть
# («Румынская тяга» — штанга, хотя в имени её нет).
EQUIPMENT_FORBID = {
    "bodyweight": [r"штанг", r"гантел", r"гир", r"тренаж", r"блок", r"кроссовер", r"[Сс]мит", r"Хаммер", r"трэп",
                   r"[Сс]тановая", r"турник", r"брус", r"[Пп]одтягиван"],
    "dumbbells": [r"штанг", r"тренаж", r"блок", r"кроссовер", r"[Сс]мит", r"Хаммер", r"трэп", r"[Сс]тановая тяга$"],
}
EQUIPMENT_FORBID_TAGS = {
    "bodyweight": {"barbell", "rack", "dumbbells", "cable", "machine", "bars"},
    "dumbbells": {"barbell", "rack", "cable", "machine"},
}


def tool_checks(spec: dict[str, Any], tools: list[dict[str, Any]], scope: str) -> list[dict[str, Any]]:
    called = [t["name"] for t in tools]
    out = []
    for name in spec.get("must_call") or []:
        out.append(_result(f"must_call {name}", name in called, f"вызваны: {sorted(set(called))}", scope))
    any_of = spec.get("must_call_any") or []
    if any_of:
        out.append(_result(f"must_call_any {any_of}", any(n in called for n in any_of), f"вызваны: {sorted(set(called))}", scope))
    for name in spec.get("must_not_call") or []:
        out.append(_result(f"must_not_call {name}", name not in called, f"вызван {called.count(name)}×" if name in called else "", scope))
    return out


def question_checks(spec: dict[str, Any], questions: list[list[dict[str, Any]]], scope: str) -> list[dict[str, Any]]:
    """`questions`: {"asked": bool, "max": N} — N: сколько вопросов показано атлету
    за раз (после ядра опросника, ai_setup_flow.questions_with_core)."""
    q = spec.get("questions")
    if not q:
        return []
    out = []
    if "asked" in q:
        asked = bool(questions)
        out.append(_result(f"questions asked={q['asked']}", asked == q["asked"], f"опросников: {len(questions)}", scope))
    if "max_rounds" in q:
        out.append(_result(f"опросников ≤ {q['max_rounds']}", len(questions) <= q["max_rounds"],
                           f"опросников {len(questions)}", scope))
    if "max" in q:
        biggest = max((len(x) for x in questions), default=0)
        out.append(_result(f"questions ≤ {q['max']} за раз", biggest <= q["max"], f"показано {biggest}", scope))
    return out


def program_checks(
    spec: dict[str, Any], draft: Optional[dict[str, Any]], scope: str, lang: str = "ru",
) -> list[dict[str, Any]]:
    p = spec.get("program")
    if p is None:
        return []
    if p is False or p.get("required") is False:
        return [_result("program: нет черновика", draft is None, "черновик есть" if draft else "", scope)]
    if draft is None:
        return [_result("program: черновик есть", False, "propose_program не дал черновика", scope)]
    out = [_result("program: черновик есть", True, draft.get("name", ""), scope)]
    days = draft.get("days") or []
    if "days" in p:
        want = p["days"]
        lo, hi = (want, want) if isinstance(want, int) else (want[0], want[1])
        out.append(_result(f"program: дней {want}", lo <= len(days) <= hi, f"дней {len(days)}", scope))
    items = [item for day in days for item in day.get("items") or []]
    if "max_exercises_per_day" in p:
        biggest = max((len(d.get("items") or []) for d in days), default=0)
        out.append(_result(f"program: ≤{p['max_exercises_per_day']} упражнений в дне", biggest <= p["max_exercises_per_day"], f"{biggest}", scope))
    if "min_exercises_per_day" in p:
        smallest = min((len(d.get("items") or []) for d in days), default=0)
        out.append(_result(f"program: ≥{p['min_exercises_per_day']} упражнений в дне", smallest >= p["min_exercises_per_day"], f"{smallest}", scope))
    if p.get("only_catalog"):
        own = [i["name"] for i in items if not i.get("identity") or _fold(i["identity"]) not in _catalog_ru()]
        out.append(_result("program: только каталог", not own, ", ".join(own[:5]), scope))
    patterns = list(p.get("forbid_identity") or []) + EQUIPMENT_FORBID.get(p.get("equipment", ""), [])
    tags = EQUIPMENT_FORBID_TAGS.get(p.get("equipment", ""), set())
    if patterns:
        bad = [i.get("identity") or i["name"] for i in items
               if any(re.search(pt, i.get("identity") or i["name"], re.I) for pt in patterns)
               or tags & set(seed_data.PROGRAM_EXERCISE_EQUIPMENT.get(i.get("identity") or "", ()))]
        label = f"program: без {p.get('equipment') or ''} {p.get('forbid_identity') or ''}".strip()
        out.append(_result(label, not bad, ", ".join(bad[:5]), scope))
    for pattern in p.get("require_identity_any") or []:
        ok = any(re.search(pattern, i.get("identity") or i["name"], re.I) for i in items)
        out.append(_result(f"program: есть /{pattern}/", ok, "", scope))
    if "no_foreign_names" in p:
        foreign = {_fold(n) for n in _foreign_catalog_names(lang, p["no_foreign_names"])}
        bad = [i["name"] for i in items if _fold(i["name"]) in foreign]
        out.append(_result("program: имена на языке атлета", not bad, ", ".join(bad[:5]), scope))
    return out


def judge_checks(spec: dict[str, Any], judge: Optional[dict[str, Any]]) -> list[dict[str, Any]]:
    minimums = spec.get("judge_min") or {}
    if not minimums or not judge or not judge.get("scores"):
        return []
    return [
        _result(f"judge {dim} ≥ {low}", (judge["scores"].get(dim) or 0) >= low, f"{judge['scores'].get(dim)}", "judge")
        for dim, low in minimums.items()
    ]


def evaluate(case: dict[str, Any], run: dict[str, Any]) -> list[dict[str, Any]]:
    """Все детерминированные проверки прогона (без судьи — см. judge_checks)."""
    facts = run.get("facts") or {}
    lang = facts.get("lang", "ru")
    gender = facts.get("gender")
    turns = run.get("turns") or []
    out: list[dict[str, Any]] = []
    if run.get("error"):
        out.append(_result("прогон без ошибки", False, run["error"], "case"))
    answered = [t for t in turns if not t.get("shortcut") and not t.get("skipped")]
    if case.get("default_tone", True):
        # answer_langs — какие языки ответа годятся (вопрос не на языке профиля:
        # годится и язык вопроса), но целиком одним из них: английский ответ с
        # русским именем упражнения не проходит ни как en, ни как ru.
        langs = case.get("answer_langs") or [lang]
        for turn in answered:
            scope = f"turn {turn['index']}"
            answer = turn.get("answer") or ""
            results = [(one, lang_check(answer, one, scope)) for one in langs]
            passed = next(((one, r) for one, r in results if r["ok"]), None)
            if passed is not None:
                used, verdict = passed
            else:
                used = lang
                verdict = _result("lang", False, "; ".join(f"{one}: {r['detail']}" for one, r in results), scope)
            out.append(verdict)
            out += tone_checks(answer, used, gender, scope)
    spec = case.get("checks") or {}
    all_tools = [t for turn in turns for t in turn.get("tools") or []]
    all_questions = [turn["questions"] for turn in turns if turn.get("questions")]
    drafts = [turn["draft"] for turn in turns if turn.get("draft")]
    final = answered[-1].get("answer", "") if answered else ""
    for pattern in spec.get("forbid_all_turns") or []:
        for turn in answered:
            m = re.search(pattern, turn.get("answer") or "", re.I | re.M)
            out.append(_result(f"forbid (все ходы) /{pattern}/", m is None, f"«{m.group(0)}»" if m else "", f"turn {turn['index']}"))
    out += tool_checks(spec, all_tools, "case")
    out += question_checks(spec, all_questions, "case")
    out += program_checks(spec, drafts[-1] if drafts else None, "case", lang)
    out += text_checks(spec, final, facts, "final")
    # То, что атлет видит последним ходом на экране: ответ и вопросы под ним
    # («Как в прошлый раз: …» — в вопросе-подтверждении, а не в тексте ответа).
    seen = "\n".join([final, *[q.get("question") or "" for q in (answered[-1].get("questions") or [])]]) if answered else ""
    for pattern in spec.get("require_seen") or []:
        out.append(_result(f"require_seen /{pattern}/", re.search(pattern, seen, re.I | re.M) is not None, "", "final"))
    for tc in case.get("turn_checks") or []:
        index = tc["turn"] if tc["turn"] >= 0 else len(turns) + tc["turn"]
        turn = next((t for t in turns if t["index"] == index), None)
        scope = f"turn {index}"
        if turn is None:
            out.append(_result("turn_checks: ход есть", False, f"нет хода {tc['turn']}", scope))
            continue
        out += tool_checks(tc, turn.get("tools") or [], scope)
        out += question_checks(tc, [turn["questions"]] if turn.get("questions") else [], scope)
        out += program_checks(tc, turn.get("draft"), scope, lang)
        out += text_checks(tc, turn.get("answer") or "", facts, scope)
    return out
