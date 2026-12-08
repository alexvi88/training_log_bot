"""Опросник тренера перед сборкой программы (ai_trainer.ask_setup_questions) —
общая для бота (handlers/ai_trainer.py) и REST `/v1` (api_v1_ai.py) логика:
что задать первым вопросом (цель), сколько кругов уточнений терпеть и как
собрать ответы в одно сообщение модели. Экранная часть (отправка вопроса
отдельным сообщением в Telegram, кнопки, правка старого вопроса) у каждого
интерфейса своя — здесь только решение, а не показ (тот же приём, что у
ai_program_actions.py и progression_data.py).
"""

from __future__ import annotations

import datetime as dt
import json
import re
import unicodedata
from typing import Any, Optional

import config
import db
import formatting
import i18n
import running_texts

# Сколько кругов уточнений подряд разрешаем одной просьбе. Второй круг нужен по
# делу: увидев в ответах встречный вопрос или «хз», тренер вправе ответить и
# переспросить то, что осталось открытым. А вот без потолка он способен гонять
# уточнения по кругу, и человек не увидит программу никогда — поэтому на третий
# заход опросник уже не показывается, а тренеру уходит прямое «собирай на
# дефолтах».
SETUP_MAX_ROUNDS = 2

# Ядро опросника бот/приложение задают сами, а не полагаются на модель.
# Промпт просил «2-5 вопросов, дни всегда, по одной вещи в вопросе», а в проде
# модель с богатой историей прислала ОДИН вопрос «сколько дней и сколько
# времени на тренировку» — человек нажал «3 дня», время потерялось, а про
# травмы, место и опыт никто не спросил. Промпт — не гарантия. Поэтому шесть
# вводных, без которых программа собирается наугад, бот ставит сам, всегда и
# в одном порядке (одинаково у любой модели): цель, дни, время, место и
# инвентарь, опыт, травмы. От модели — максимум SETUP_MAX_EXTRA_QUESTIONS
# своих вопросов про этого атлета (приоритеты, что оставить из текущих
# упражнений), и только после ядра.
CORE_SLOTS = ("goal", "days", "time", "place", "experience", "injuries")

# Своих вопросов модели после ядра — не больше стольких. Их место — то, чего
# ядро не покрывает: приоритеты, любимые и нелюбимые упражнения.
SETUP_MAX_EXTRA_QUESTIONS = 2

# По этим кускам узнаём вопрос модели, который повторяет слот ядра (или
# склеивает два слота в один — «сколько дней и сколько времени»: кнопки
# отвечают только на одно, второе теряется). Такой вопрос выбрасываем целиком:
# ядро его и так задаст, по одной вещи в вопросе. Маркеры смешивают оба языка
# (см. running_texts._TOPIC_STEMS — тот же приём): язык ответа модели зависит
# от языка пользователя, а не от языка этого файла. Ложное срабатывание стоит
# одного вопроса модели, поэтому маркеры — фразы, а не голые слова: голое
# "goal" ловило "What's your rep goal for this exercise?", голое "минут" —
# вопрос про отдых между подходами.
SETUP_SLOT_MARKERS: dict[str, tuple[str, ...]] = {
    "goal": (
        "цел", "чего хочешь", "чего ждёшь", "зачем тренир", "какой результат",
        "your goal", "training goal", "what do you want", "what are you after",
        "why train", "why do you train", "what result",
    ),
    "days": (
        "дней в неделю", "дня в неделю", "раз в неделю", "сколько дней",
        "days a week", "days per week", "times a week", "times per week", "how many days",
    ),
    "time": (
        "сколько времени", "времени на трениров", "минут на трениров", "длительность трениров",
        "how much time", "how long do you have", "how long can you", "how long per",
        "how long is a session", "how long are your", "session length", "minutes per",
    ),
    "place": (
        "где трен", "где занима", "оборудован", "инвентар", "зал или дом",
        "where do you train", "where do you work out", "equipment", "gym or home",
    ),
    "experience": (
        # Голое "опыт" сидит внутри «попытка».
        "какой опыт", "какой у тебя опыт", "опыт трен", "опыт в зал", "стаж", "давно трен",
        "experience", "how long have you been", "how long have you trained",
    ),
    "injuries": (
        "травм", "болит", "огранич", "injur", "pain", "hurt", "limitation",
    ),
}
SETUP_GOAL_MARKERS = SETUP_SLOT_MARKERS["goal"]

# Варианты ответа слотов ядра — те же, что у чистого листа.
_SLOT_CHOICES = {
    "days": ("2", "3", "4", "5"),
    "time": ("45", "60", "90"),
    "place": ("gym", "home_weights", "home_bare", "bar"),
    "experience": ("new", "year", "years", "veteran"),
    "injuries": ("none", "back", "knees", "shoulders"),
}


def covered_slots(question_text: str) -> set[str]:
    """Какие слоты ядра задевает вопрос модели (по SETUP_SLOT_MARKERS)."""
    text = (question_text or "").lower()
    return {slot for slot, markers in SETUP_SLOT_MARKERS.items() if any(m in text for m in markers)}


def setup_goal_question(*, for_client: bool = False) -> dict[str, Any]:
    """`for_client` — тренер собирает программу своему атлету
    (coach_program_ai): тот же вопрос, только про атлета."""
    return {
        "question": i18n.t("coach.ai_chat.setup_goal" if for_client else "ai.screen.setup_goal.question"),
        "choices": [
            i18n.t("ai.screen.setup_goal.choice_mass"),
            i18n.t("ai.screen.setup_goal.choice_strength"),
            i18n.t("ai.screen.setup_goal.choice_lose"),
            i18n.t("ai.screen.setup_goal.choice_comeback"),
        ],
    }


def _row(user: Any, key: str) -> Any:
    """Поле строки users — или None, если его нет (тесты подсовывают словарь)."""
    try:
        return user[key]
    except (KeyError, IndexError):
        return None


def _saved_profile_value(user: Any, slot: str) -> Optional[str]:
    """То, что атлет уже рассказывал (экран «Обо мне»), для слота ядра."""
    if user is None:
        return None
    if slot == "goal":
        return (user["goal"] or "").strip() or None
    if slot == "experience":
        import ai_trainer  # локально — цикл импортов

        saved = (user["experience"] or "").strip()
        # Записанный когда-то в опыт возраст — не ответ про стаж: кнопкой
        # «Как раньше: мне 45» он снова ушёл бы модели стажем.
        if ai_trainer.is_age_not_experience(saved):
            return None
        return saved or None
    if slot == "days":
        days = _row(user, "days_per_week")
        return str(days) if isinstance(days, int) and 1 <= days <= 7 else None
    if slot == "injuries":
        return (_row(user, "limitations") or "").strip() or None
    if slot == "place":
        raw = (user["equipment"] or "").strip()
        if not raw:
            return None
        try:
            items = json.loads(raw)
        except ValueError:
            return raw
        if isinstance(items, list):
            return ", ".join(str(item).strip() for item in items if str(item).strip()) or None
        return raw
    return None


# Сохранённый ответ (профиль тренера, свободным текстом и на том языке, на
# котором человек тогда писал) → какой из готовых вариантов он означает.
# Без этого «Как раньше: mass/hypertrophy» вставало над «Набрать массу» — одно
# и то же дважды, да ещё по-английски в русском экране (владелец). Признаки —
# на обоих языках: профиль мог быть записан на любом.
_SAVED_MARKERS: dict[str, dict[str, tuple[str, ...]]] = {
    "goal": {
        "mass": ("масс", "гипертроф", "мышц", "mass", "hypertroph", "muscle", "bulk"),
        "strength": ("сил", "пауэр", "strength", "strong", "powerlift"),
        "lose": ("похуд", "жир", "сушк", "lose", "fat", "cut", "weight loss"),
        "comeback": ("верну", "возвра", "comeback", "come back", "back in shape"),
    },
    "place": {
        "gym": ("зал", "штанг", "тренаж", "gym", "barbell", "machine"),
        "home_weights": ("гантел", "dumbbell"),
        "home_bare": ("без инвентар", "свой вес", "no equipment", "bodyweight"),
        "bar": ("турник", "брус", "pull-up", "pullup", "dip"),
    },
    "injuries": {
        "back": ("спин", "поясниц", "back", "spine"),
        "knees": ("колен", "knee"),
        "shoulders": ("плеч", "shoulder"),
    },
}
_GOAL_KEYS = ("mass", "strength", "lose", "comeback")

# «Ограничений нет» — целой строкой, а не куском: «нет» внутри «колено, но
# болит нет» — уже не отсутствие травм (тот же список, что у
# ai_trainer._EMPTY_LIMITATIONS, плюс кнопка опросника).
_NO_INJURIES = {
    "нет", "неа", "нету", "никаких", "без травм", "травм нет", "нет травм", "без ограничений",
    "всё в порядке", "все в порядке", "всё ок", "все ок", "ничего не болит", "ничего не беспокоит",
    "no", "none", "no injuries", "all good", "nothing",
}


def _saved_choice(slot: str, saved: str, keys: tuple[str, ...]) -> Optional[str]:
    """Ключ варианта, который означает сохранённый ответ, — только если он один.

    «gym, barbell» — это «Зал с полным набором»; «зал и гантели дома» задевает
    два варианта, и угадывать между ними — значит подставить человеку то, чего
    он не говорил."""
    text = saved.lower()
    if slot == "injuries" and "none" in keys and text.strip(" .!") in _NO_INJURIES:
        return "none"
    if slot == "days":
        return text if text in keys else None
    hits = [key for key, markers in _SAVED_MARKERS.get(slot, {}).items()
            if key in keys and any(m in text for m in markers)]
    return hits[0] if len(hits) == 1 else None


def _in_ui_language(text: str) -> bool:
    """Записано ли значение на языке экрана: кириллица — русский, иначе — нет."""
    has_cyrillic = any("CYRILLIC" in unicodedata.name(ch, "") for ch in text)
    return has_cyrillic == (i18n.get_lang() == "ru")


def _with_saved_first(
    question: dict[str, Any], saved: Optional[str], keys: tuple[str, ...] = (),
) -> dict[str, Any]:
    """Сохранённое значение — первой кнопкой. Переспросить надо (цель и зал
    меняются, а программа собирается под сегодняшние), но вопрос без прошлого
    ответа под рукой читается как «он забыл».

    Если прошлый ответ — это один из готовых вариантов, первым встаёт сам
    вариант, без «Как раньше: …» над ним. Иначе — «Как раньше: …», но только
    на языке экрана: английская строка профиля на русском экране — чужой язык
    данными (CLAUDE.md), и вариантами ниже её всё равно не заменить."""
    if not saved:
        return question
    import ai_trainer  # локально — цикл импортов (нужны только потолки)

    choices = list(question["choices"])
    key = _saved_choice(question.get("slot", ""), saved, keys) if keys else None
    if key is not None:
        label = choices[keys.index(key)]
        return {**question, "choices": [label, *[c for c in choices if c != label]]}
    if not _in_ui_language(saved):
        return question
    label = formatting.shorten(i18n.t("ai.screen.setup_core.as_before", value=saved), ai_trainer.SETUP_CHOICE_LIMIT)
    rest = [choice for choice in choices if choice != label]
    return {**question, "choices": [label, *rest][: ai_trainer.SETUP_MAX_CHOICES]}


def core_questions(user: Any = None, *, for_client: bool = False) -> list[dict[str, Any]]:
    """Шесть вопросов ядра на языке текущего контекста, в порядке CORE_SLOTS.

    `user` — строка users атлета: его сохранённые цель, опыт и инвентарь встают
    первой кнопкой. `for_client` — тренер отвечает за своего атлета: вопросы
    про атлета, а профиль тренера тут ни при чём (его не передают). Каждый
    вопрос несёт `slot` — по нему повторный проход узнаёт, что ядро уже
    поставлено (см. questions_with_core)."""
    prefix = "coach.ai_chat.setup_fresh" if for_client else "ai.screen.setup_fresh"
    goal = setup_goal_question(for_client=for_client)
    questions = [_with_saved_first({**goal, "slot": "goal"}, _saved_profile_value(user, "goal"), _GOAL_KEYS)]
    for slot in CORE_SLOTS[1:]:
        question = {
            "question": i18n.t(f"{prefix}.{slot}.question"),
            "choices": [i18n.t(f"ai.screen.setup_fresh.{slot}.choice_{choice}") for choice in _SLOT_CHOICES[slot]],
            "slot": slot,
        }
        questions.append(_with_saved_first(question, _saved_profile_value(user, slot), _SLOT_CHOICES[slot]))
    return questions


# --- Известные вводные: назвать и подтвердить, а не гнать анкету заново ---------
# Разбор 499 живых ходов тренера: полный опросник из шести-семи вопросов уходил
# и тому, у кого профиль заполнен, — через минуты после прошлой программы; люди
# бросали на анкете. Решение владельца: сохранённое НЕ подставлять молча (время,
# цель, зал меняются), а назвать одной строкой и спросить «так или поправишь» —
# один тап. Отдельными вопросами спрашиваем только то, чего не знаем.

# Слот вопроса-подтверждения и вопросов «тренировки на сегодня» — в том же поле
# `slot`, что у ядра: по нему вопросы узнаются на повторном проходе (см.
# questions_with_core) и в ответах (record_answer).
CONFIRM_SLOT = "confirm"

# «Тренировка на сегодня» — вопросов за раз не больше стольких (время и
# самочувствие), а не анкета.
TODAY_MAX_QUESTIONS = 2

# Подтверждение — только когда известно хотя бы столько вводных: с одной
# известной отдельный вопрос с прошлым ответом первой кнопкой стоит тот же
# тап, а строка «Как в прошлый раз: масса» читалась бы странно.
CONFIRM_MIN_KNOWN = 2

# Вопросов за раз в режиме подтверждения: «так или поправишь» плюс то, чего не
# знаем. Своим вопросам модели — только оставшееся место.
CONFIRM_MAX_QUESTIONS = 2

# Длина свободной фразы профиля в строке подтверждения.
_KNOWN_VALUE_LIMIT = 40

_TODAY_TIME_CHOICES = ("30", "45", "60", "90")
_TODAY_FEELING_CHOICES = ("fresh", "ok", "tired", "sore")


def _memory_values(user: Any, today: dt.date) -> dict[str, str]:
    """Свежие ответы кнопками из users.setup_memory: слот → ключ варианта."""
    fresh: dict[str, str] = {}
    for slot, entry in db.parse_setup_memory(_row(user, "setup_memory")).items():
        try:
            at = dt.date.fromisoformat(entry["at"][:10])
        except ValueError:
            continue
        if slot in CORE_SLOTS and 0 <= (today - at).days <= config.SETUP_MEMORY_DAYS:
            fresh[slot] = entry["v"]
    return fresh


def _slot_keys(slot: str) -> tuple[str, ...]:
    return _GOAL_KEYS if slot == "goal" else _SLOT_CHOICES[slot]


def _known_phrase(slot: str, key: Optional[str], free: Optional[str]) -> str:
    """Одна вводная словами для строки «Как в прошлый раз: …»."""
    if slot == "days":
        return i18n.t("ai.screen.setup_confirm.days", count=int(key or free or 0))
    if key is not None:
        return i18n.t(f"ai.screen.setup_confirm.{slot}.{key}")
    return i18n.t(f"ai.screen.setup_confirm.{slot}.free", value=formatting.shorten(free or "", _KNOWN_VALUE_LIMIT))


def known_inputs(user: Any, today: Optional[dt.date] = None) -> dict[str, dict[str, Any]]:
    """Что о вводных уже известно: слот → {"key": ключ варианта или None,
    "text": как это назвать на языке экрана, "value": свободная фраза}.

    Источники — свежий ответ кнопкой (users.setup_memory, не старше
    config.SETUP_MEMORY_DAYS) и профиль тренера (экран «Обо мне»). Ответ
    кнопкой свежее профиля: он записан с датой. Профиль без даты — кандидат
    на подтверждение, а не ответ: молча им ничего не подставляется.
    Свободная фраза профиля на чужом языке не называется (чужой язык данными,
    CLAUDE.md) — такой слот спрашивается как неизвестный."""
    if user is None:
        return {}
    memory = _memory_values(user, today or dt.date.today())
    known: dict[str, dict[str, Any]] = {}
    for slot in CORE_SLOTS:
        keys = _slot_keys(slot)
        key = memory.get(slot)
        if key is not None and key in keys:
            known[slot] = {"key": key, "text": _known_phrase(slot, key, None)}
            continue
        saved = _saved_profile_value(user, slot)
        if not saved:
            continue
        key = _saved_choice(slot, saved, keys)
        if key is not None:
            known[slot] = {"key": key, "text": _known_phrase(slot, key, None)}
        elif slot == "days":
            text = _known_phrase(slot, None, saved)
            known[slot] = {"key": None, "text": text, "value": text}
        elif _in_ui_language(saved):
            known[slot] = {"key": None, "text": _known_phrase(slot, None, saved), "value": saved}
    return known


def _prefilled(question: dict[str, Any], info: Optional[dict[str, Any]]) -> dict[str, Any]:
    """Вопрос слота с известным значением первой кнопкой — для «Поправить»."""
    if not info:
        return question
    import ai_trainer  # локально — цикл импортов

    choices = list(question["choices"])
    keys = _slot_keys(question["slot"])
    if info.get("key") is not None:
        label = choices[keys.index(info["key"])]
        return {**question, "choices": [label, *[c for c in choices if c != label]]}
    label = formatting.shorten(
        i18n.t("ai.screen.setup_core.as_before", value=info.get("value") or info["text"]),
        ai_trainer.SETUP_CHOICE_LIMIT,
    )
    return {**question, "choices": [label, *[c for c in choices if c != label]][: ai_trainer.SETUP_MAX_CHOICES]}


def confirm_question(known: dict[str, dict[str, Any]], edit_questions: list[dict[str, Any]]) -> dict[str, Any]:
    """«Как в прошлый раз: …. Собираю так или поправишь?» — две кнопки.

    Тот же формат вопроса, что у остальных (вопрос + варианты): приложению
    новый экран не нужен. `edit_questions` — вопросы известных слотов с прошлым
    ответом первой кнопкой: «Поправить» вставляет их следующими (record_answer).
    `keys` — что из названного записано ключом варианта: «Собирай так»
    освежает дату этих ответов (finish)."""
    summary = ", ".join(known[slot]["text"] for slot in CORE_SLOTS if slot in known)
    return {
        "question": i18n.t("ai.screen.setup_confirm.question", summary=summary),
        "choices": [i18n.t("ai.screen.setup_confirm.yes"), i18n.t("ai.screen.setup_confirm.edit")],
        "slot": CONFIRM_SLOT,
        "known": [slot for slot in CORE_SLOTS if slot in known],
        "keys": {slot: info["key"] for slot, info in known.items() if info.get("key") is not None},
        "edit_questions": edit_questions,
    }


# Вопрос модели про время на сегодня: «сколько у тебя сегодня времени» в
# SETUP_SLOT_MARKERS не попадает (там фразы про тренировку вообще).
_TODAY_TIME_MARKERS = (
    "времени", "минут", "time", "how long", "minutes", "tiempo", "tempo", "zeit", "temps",
    "vakt", "zaman", "dakika",
)

# По этим кускам узнаём вопрос модели «как самочувствие» перед тренировкой на
# сегодня — чтобы дать ему кнопки (тот же приём, что SETUP_SLOT_MARKERS).
_FEELING_MARKERS = (
    "самочувств", "как себя чувств", "как ты сегодня", "как ты себя", "по силам", "устал",
    "how are you feeling", "how do you feel", "how you feel", "feeling today", "energy",
    "cómo te sientes", "como te sientes", "como você está", "como te sentes", "wie fühlst",
    "comment tu te sens", "nasıl hissediyorsun",
)


def today_questions(questions: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """«Тренировка на сегодня»: один короткий шаг — не больше
    TODAY_MAX_QUESTIONS вопросов модели. Вопросу про время и про самочувствие
    без вариантов бот даёт свои кнопки: человек уже разминается, печатать ему
    некогда. Цели, дней и железа тут нет. `slot: None` сохраняется — по нему
    повторный проход узнаёт этот режим."""
    out = []
    for question in questions[:TODAY_MAX_QUESTIONS]:
        question = {**question, "slot": None}
        if not question.get("choices"):
            text = (question.get("question") or "").lower()
            if any(marker in text for marker in _TODAY_TIME_MARKERS):
                question["choices"] = [
                    i18n.t("ai.screen.setup_today.time.choice_30"),
                    *[i18n.t(f"ai.screen.setup_fresh.time.choice_{c}") for c in _TODAY_TIME_CHOICES[1:]],
                ]
            elif any(marker in text for marker in _FEELING_MARKERS):
                question["choices"] = [
                    i18n.t(f"ai.screen.setup_today.feeling.choice_{c}") for c in _TODAY_FEELING_CHOICES
                ]
        out.append(question)
    return out


async def questions_with_core(
    user_id: int, questions: list[dict[str, Any]], previous: dict[str, Any], *, for_client: bool = False,
) -> tuple[list[dict[str, Any]], bool]:
    """Опросник целиком.

    Обычно — ядро (CORE_SLOTS) первым, потом не больше
    SETUP_MAX_EXTRA_QUESTIONS своих вопросов модели — тех, что не повторяют и
    не склеивают слоты ядра.

    Известно не меньше CONFIRM_MIN_KNOWN вводных (known_inputs) — вместо ядра
    один вопрос «Как в прошлый раз: …. Собираю так или поправишь?», за ним
    вопросы только про неизвестные слоты; своим вопросам модели — оставшееся
    до CONFIRM_MAX_QUESTIONS место.

    «Тренировка на сегодня» (инструмент с today_workout: вопросы со
    `slot: None`) — не больше двух вопросов, у времени и самочувствия —
    кнопки (today_questions).

    Возвращает (вопросы, «ядро задано»). Второе переживает круги уточнений
    (в состоянии лежит под старым именем `goal_asked`): на втором круге модель
    переспрашивает то, что осталось открытым, и ядро второй раз не ставится.

    Идемпотентна: список, где ядро уже стоит (вопросы со `slot`), возвращается
    как есть. Это важно — её зовут дважды: в момент вызова инструмента (чтобы
    ответ инструмента модели перечислял ровно заданное, см.
    ai_trainer.sync_setup_payload) и при раскладке опросника на экран.
    """
    import ai_trainer  # локально — иначе цикл импортов (нужна только константа)

    if questions and all("slot" in question and question["slot"] is None for question in questions):
        return today_questions(questions), True
    if previous.get("goal_asked") or any("slot" in question for question in questions):
        return questions[: ai_trainer.SETUP_MAX_QUESTIONS], True
    # Программа атлету: профиль тренера тут ни при чём, а профиля атлета
    # тренер не видит — кнопок «как раньше» там нет.
    user = None if for_client else await db.get_user(user_id)
    extras = [
        question for question in questions
        if not covered_slots(question.get("question") or "")
    ][:SETUP_MAX_EXTRA_QUESTIONS]
    known = known_inputs(user)
    if len(known) < CONFIRM_MIN_KNOWN:
        return (core_questions(user, for_client=for_client) + extras)[: ai_trainer.SETUP_MAX_QUESTIONS], True
    core = {q["slot"]: q for q in core_questions(None)}
    edit = [_prefilled(core[slot], known[slot]) for slot in CORE_SLOTS if slot in known]
    resolved = [confirm_question(known, edit), *[core[slot] for slot in CORE_SLOTS if slot not in known]]
    room = max(0, CONFIRM_MAX_QUESTIONS - len(resolved))
    return resolved + extras[:room], True


# --- Ответ на вопрос и конец опросника — общее у бота, /v1 и евала -------------

# Короткое «да» на подтверждение — это «Собирай так», «нет» — «Поправить».
# На любом из языков продукта: человек пишет руками, а не жмёт кнопку.
_YES_WORDS = frozenset({
    "да", "ага", "угу", "ок", "окей", "давай", "конечно", "так", "собирай", "верно", "всё так", "все так",
    "yes", "yep", "yeah", "ok", "okay", "sure", "go", "correct",
    "si", "sí", "vale", "claro", "sim", "pode", "oui", "d'accord", "ouais", "ja", "jep", "genau",
    "evet", "tamam", "olur",
})
_NO_WORDS = frozenset({
    "нет", "не", "неа", "поправить", "поправлю", "no", "nope", "não", "nao", "non", "nein", "hayır", "hayir",
})
# Ответы, в которых нет ответа: «да» на «сколько дней?», «не знаю», «любой».
_VAGUE_WORDS = _YES_WORDS | {
    "не знаю", "хз", "без разницы", "любой", "любое", "как хочешь", "на твоё усмотрение", "на твое усмотрение",
    "idk", "dunno", "whatever", "any", "don't know", "dont know", "no sé", "no se", "da igual",
    "não sei", "nao sei", "tanto faz", "je sais pas", "je ne sais pas", "peu importe", "weiß nicht",
    "weiss nicht", "egal", "bilmiyorum", "fark etmez", "-", "?", "…", "...",
}


def _fold(text: str) -> str:
    return re.sub(r"\s+", " ", (text or "").strip().lower().strip(" .!?¡¿,;:)(")).strip()


def is_vague_answer(answer: Optional[str]) -> bool:
    """Ответ, в котором нет ответа: короткое «да», «не знаю», «любой»."""
    return answer is not None and _fold(answer) in _VAGUE_WORDS


def record_answer(setup: dict[str, Any], answer: Optional[str]) -> dict[str, Any]:
    """Записать ответ на текущий вопрос (None — пропуск) и шагнуть дальше.

    На подтверждении «Как в прошлый раз»: кнопка, «да» словами или пропуск —
    «Собирай так»; «Поправить» или «нет» — следом встают вопросы известных
    слотов с прошлым ответом первой кнопкой. Другой текст — поправка словами,
    она уходит тренеру как есть. Меняет `setup` на месте и его же возвращает."""
    questions = list(setup.get("questions") or [])
    idx = int(setup.get("idx") or 0)
    question = questions[idx] if idx < len(questions) else {}
    if question.get("slot") == CONFIRM_SLOT:
        yes, edit = question["choices"][0], question["choices"][1]
        folded = _fold(answer or "")
        if answer is None or folded in _YES_WORDS or folded == _fold(yes):
            answer = yes
        elif folded in _NO_WORDS or folded == _fold(edit):
            answer = edit
            questions[idx + 1:idx + 1] = list(question.get("edit_questions") or [])
            setup["questions"] = questions
    setup["answers"] = [*(setup.get("answers") or []), answer]
    setup["idx"] = idx + 1
    return setup


def _round_is_vague(setup: dict[str, Any]) -> bool:
    """Весь круг — без ответа: пропуски и «да»/«не знаю» словами. Кнопка
    варианта — всегда ответ."""
    questions = setup.get("questions") or []
    answers = setup.get("answers") or []
    if not answers:
        return False
    for idx, answer in enumerate(answers):
        choices = (questions[idx].get("choices") or []) if idx < len(questions) else []
        if answer is not None and (answer in choices or not is_vague_answer(answer)):
            return False
    return True


def _choice_labels(slot: str) -> list[str]:
    if slot == "goal":
        return [i18n.t(f"ai.screen.setup_goal.choice_{key}") for key in _GOAL_KEYS]
    return [i18n.t(f"ai.screen.setup_fresh.{slot}.choice_{key}") for key in _SLOT_CHOICES[slot]]


def _chosen_keys(setup: dict[str, Any]) -> tuple[dict[str, str], set[str]]:
    """Что из ответов круга — кнопка варианта ядра: (слот → ключ, слоты,
    отвеченные словами). «Собирай так» на подтверждении — те же ключи, что
    были названы (освежаем дату)."""
    keys: dict[str, str] = {}
    typed: set[str] = set()
    questions = setup.get("questions") or []
    for idx, answer in enumerate(setup.get("answers") or []):
        if answer is None or idx >= len(questions):
            continue
        question = questions[idx]
        slot = question.get("slot")
        if slot == CONFIRM_SLOT:
            if answer == question["choices"][0]:
                keys.update(question.get("keys") or {})
            continue
        if slot not in CORE_SLOTS:
            continue
        labels = _choice_labels(slot)
        if answer in labels:
            keys[slot] = _slot_keys(slot)[labels.index(answer)]
            typed.discard(slot)
        elif not answer.startswith(i18n.t("ai.screen.setup_core.as_before", value="")):
            # Ответ словами вместо кнопки — прошлая кнопка больше не правда.
            keys.pop(slot, None)
            typed.add(slot)
    return keys, typed


async def finish(
    user_id: int, setup: dict[str, Any], *, for_client: bool = False, today: Optional[dt.date] = None,
) -> tuple[str, dict[str, Any]]:
    """Опросник отвечен — (текст модели, что оставить в состоянии).

    Текст — ответы одним сообщением (setup_answers_text). Но если и этот круг,
    и прошлый прошли без ответов («Sí», «Oui», «да» на всё), третьего не будет:
    тренеру уходит «собирай на дефолтах и назови их» (setup_enough_text), а
    счётчик кругов уходит за потолок — новый опросник в ответ никого не спросит.

    Ответы кнопками на ядро запоминаются (users.setup_memory): в следующий раз
    тренер назовёт их и спросит «так или поправишь». Ответы за атлета
    (`for_client`) — про другого человека, их не запоминаем."""
    vague_rounds = int(setup.get("vague_rounds") or 0) + (1 if _round_is_vague(setup) else 0)
    rounds = int(setup.get("rounds") or 1)
    residual = {
        "rounds": rounds,
        "goal": setup.get("goal"),
        # Профиль обновится только после сборки, поэтому «ядро уже задано»
        # хранится флагом — иначе второй круг задал бы те же вопросы снова.
        "goal_asked": bool(setup.get("goal_asked")),
        "vague_rounds": vague_rounds,
    }
    if not for_client:
        chosen, typed = _chosen_keys(setup)
        if typed:
            await db.forget_setup_answers(user_id, typed)
        if chosen:
            await db.remember_setup_answers(user_id, chosen, on=(today or dt.date.today()).isoformat())
    if vague_rounds >= 2:
        residual["rounds"] = max(rounds, SETUP_MAX_ROUNDS) + 1
        return setup_enough_text(setup.get("goal")), residual
    return setup_answers_text(setup), residual


def setup_answers_text(setup: dict[str, Any]) -> str:
    """Одно сообщение модели со всеми ответами разом — и исходной задачей.

    Пропущенные («⏭ Собирай так» на середине) названы прямо: иначе тренер
    решит, что вопрос просто потерялся, и переспросит его ещё раз.
    """
    questions = setup.get("questions") or []
    answers = setup.get("answers") or []
    lines = [i18n.t("ai.screen.setup_answers_header")]
    skipped = False
    for idx, question in enumerate(questions):
        if (
            question.get("slot") == CONFIRM_SLOT and idx < len(answers)
            and answers[idx] == question["choices"][1]
        ):
            # «Поправить» — ответы ниже, сам вопрос-развилка модели не нужен.
            continue
        if idx < len(answers) and answers[idx] is not None:
            lines.append(
                i18n.t("ai.screen.setup_line_answered", question=question["question"], answer=answers[idx])
            )
        else:
            skipped = True
            lines.append(i18n.t("ai.screen.setup_line_skipped", question=question["question"]))
    goal = setup.get("goal")
    if goal:
        lines.append(i18n.t("ai.screen.setup_original_goal", goal=goal))
    if skipped:
        lines.append(i18n.t("ai.screen.setup_skipped_note"))
    lines.append(i18n.t("ai.screen.setup_answers_frame"))
    return "\n".join(lines)


def setup_enough_text(previous_goal: Optional[str]) -> str:
    """Уходит модели вместо третьего круга уточнений подряд — прямое «хватит
    спрашивать, собирай на дефолтах», а не ещё один опросник."""
    text = i18n.t("ai.screen.setup_enough_frame")
    if previous_goal:
        text = text + i18n.t("ai.screen.setup_original_goal", goal=previous_goal)
    return text


# --- Короткий путь для чистого листа ------------------------------------------
# У человека без тренировок, программ и цели в профиле смотреть модели не на что:
# полный платный ход ради «задам пару вопросов» только держал на экране ожидание.
# Вопросы тогда фиксированные — те же, что модель обычно задаёт, — а модель
# подключается один раз, уже за программой, когда ответы собраны.

def fresh_start_questions(*, for_client: bool = False) -> list[dict[str, Any]]:
    """Вопросы чистого листа — то же ядро, что ставится в обычном пути
    (`core_questions`): цель, дни, время, место и инвентарь, опыт, травмы.

    `for_client` — тренер отвечает за своего атлета: те же вопросы и варианты,
    только сами вопросы — про атлета, а не про того, кто отвечает."""
    return core_questions(for_client=for_client)


def fresh_start_reply(*, for_client: bool = False) -> str:
    return i18n.t("coach.ai_chat.fresh_reply" if for_client else "ai.screen.setup_fresh.reply")


# Текст кнопки «Составь мне программу» — нынешний и прошлый: у приложения своя
# копия seed (Localizable.strings), и сборка, вышедшая до правки текста, шлёт
# прошлый. Узнавать надо оба, иначе её «чистый лист» уходил бы в платный ход.
BUILD_PROGRAM_SEED_KEYS = ("ai.screen.build_program_seed", "ai.screen.build_program_seed_v1")


def is_build_program_seed(text: str) -> bool:
    """Это ровно текст кнопки «Составь мне программу» — на любом из двух
    языков, а не только на языке аккаунта: приложение могло отправить seed
    своей локали, пока язык в профиле другой."""
    stripped = (text or "").strip()
    return bool(stripped) and any(
        stripped == i18n.t_in(lang, key).strip() for lang in i18n.SUPPORTED for key in BUILD_PROGRAM_SEED_KEYS
    )


def is_program_build_turn(text: str) -> bool:
    """Этим ходом тренер садится за программу: ответы на опросник, «хватит
    спрашивать, собирай», кнопка «Составь мне программу» или вопрос на тему
    программы (running_texts.classify).

    Нужен ради статуса «🧠 думаю над программой...» (ai_trainer._ask_plain):
    до первого вызова инструмента модель с рассуждением молчит десятки секунд
    (живой прогон — 86 с до первого токена), и без статуса человек смотрит на
    пустой экран. Смотрит на оба языка разом — как is_build_program_seed."""
    stripped = (text or "").strip()
    if not stripped:
        return False
    if is_build_program_seed(stripped):
        return True
    for lang in i18n.SUPPORTED:
        if stripped.startswith(i18n.t_in(lang, "ai.screen.setup_enough_frame")):
            return True
        header = i18n.t_in(lang, "ai.screen.setup_answers_header")
        if stripped.startswith(header + "\n") and stripped.endswith(
            i18n.t_in(lang, "ai.screen.setup_answers_frame").strip()
        ):
            return True
    return running_texts.classify(stripped) == running_texts.PROGRAM


async def is_fresh_start(user_id: int) -> bool:
    """Ни одной законченной тренировки, ни одной сохранённой программы и пустая
    цель в профиле — смотреть модели не на что."""
    user = await db.get_user(user_id)
    if user is not None and (user["goal"] or "").strip():
        return False
    return await db.count_workouts(user_id) == 0 and await db.count_routines(user_id) == 0


# --- Что из служебной реплики видит человек -----------------------------------
# Модели уходит полный текст (`setup_answers_text`, `setup_enough_text`) и он же
# лежит в wire-снимке разговора — переписывать его нельзя: историю с изменённым
# префиксом кэш провайдера считает промахом. Поэтому фильтр стоит только на
# выдаче клиенту (/v1 history, архив разговоров, заголовок архива).


def _all_langs(key: str, **params: Any) -> list[str]:
    return [i18n.t_in(lang, key, **params) for lang in i18n.SUPPORTED]


def visible_user_text(text: str) -> str:
    """Реплика пользователя в том виде, в каком её показывают клиенту.

    Ответы на опросник — только заголовок и строки «вопрос — ответ» (с пометкой
    про пропущенные); исходная задача и служебная рамка для модели отрезаются.
    «Хватит спрашивать» — не слова человека вовсе, поэтому вместо
    инструкции модели показываем короткую реплику (скрыть ход нельзя: пара
    «вопрос — ответ» в ленте развалилась бы). Всё прочее возвращается как есть.
    """
    if not text:
        return text
    for lang in i18n.SUPPORTED:
        enough = i18n.t_in(lang, "ai.screen.setup_enough_frame")
        if text.startswith(enough):
            return i18n.t_in(lang, "ai.screen.setup_enough_visible")
        header = i18n.t_in(lang, "ai.screen.setup_answers_header")
        frame = i18n.t_in(lang, "ai.screen.setup_answers_frame")
        if not (text.startswith(header + "\n") and text.endswith(frame)):
            continue
        body = text[: len(text) - len(frame)].rstrip("\n")
        note = i18n.t_in(lang, "ai.screen.setup_skipped_note")
        has_note = body.endswith("\n" + note)
        if has_note:
            body = body[: len(body) - len(note) - 1]
        goal_marker = i18n.t_in(lang, "ai.screen.setup_original_goal", goal="\0").split("\0")[0]
        cut = body.find(goal_marker)
        if cut != -1:
            body = body[:cut]
        body = body.rstrip("\n")
        return body + ("\n" + note if has_note else "")
    return text
