"""Прогноз «ты через 6, 12 и 24 месяца» и задание картиночной модели.

Умная часть фичи — здесь, а не в картинке: сколько мышц придёт и жира уйдёт,
считает модель ниже, а картиночная модель только рисует итог. Модуль чистый:
ни базы, ни сети, ни текста для показа (промпт — английский, его читает
модель, а не атлет).

## Мышцы

Потенциал — кривая Лайла Макдональда для мужчины при правильных тренировках
и питании: ~10,5 кг за первый год, ~5,5 за второй, ~2,75 за третий, дальше
~1,25 в год. Прирост падает с каждым годом стажа — поэтому срок считается по
лестнице от стажа атлета: у тренирующегося три года тот же «год» даёт вчетверо
меньше, чем у новичка. Альтернатива той же формы — модель Алана Арагона
(1–1,5% веса тела в месяц у новичка, 0,5–1% у среднего, 0,25–0,5% у
опытного); числа Макдональда скромнее и честнее для картинки.

Кривая — предел при идеальном режиме. Обычный человек не ест и не спит
идеально, поэтому сверху стоит множитель реализма `_REALISM` (0,5): новичок
получает ~0,45 кг в месяц — как в исследованиях на нетренированных: Benito
2020, мета-анализ, +1,5 кг мышц (1,3–1,8) за программы до года; РКИ 8 недель
— +1,0–1,5 кг. Разброс между людьми огромный (Ahtiainen 2016, 287 человек:
объём мышц от −11% до +30% за 20–24 недели), поэтому это средний, а не
гарантированный путь.

Женщины: мета-анализы Roberts, Nuckols, Krieger (JSCR, 2020) и Refalo,
Nuckols и др. (PeerJ, 2025; 29 исследований, 18–45 лет) — относительная
гипертрофия у мужчин и женщин одинакова, у мужчин лишь небольшое преимущество
в абсолютном приросте (верх тела). У женщин меньше исходной мышечной массы,
так что в килограммах выходит меньше: ×0,6. Ступень картинки (насколько
заметно) — как у мужчины с тем же относительным приростом.

Возраст: Peterson 2011 (49 исследований, 1328 человек старше 50) — прирост
есть и после 50 (+1,1 кг сухой массы), с возрастом чуть меньше; Ahtiainen 2016
— на относительный прирост возраст почти не влияет, килограммов меньше в
основном из-за меньшей исходной массы. Готовой лестницы по десятилетиям нет,
отсюда мягкие множители `_AGE_FACTOR`.

Частота: две тренировки на мышцу в неделю дают больше одной (Schoenfeld,
Ogborn, Krieger 2016), объём — дозозависим (Schoenfeld 2017); при равном
объёме частота почти не важна (Schoenfeld 2019), так что за 1–2 разами стоит
нехватка объёма, а 4 и 5+ почти не отличаются от 3 — `_SESSIONS_FACTOR`.

## Жир

В процентах от веса тела, а не килограммами: 0,5–1% веса в неделю — верхняя
граница без потери мышц у большинства рекомендаций (Helms и др.). Режим со
временем держится хуже, поэтому темп по полугодиям падает
(`_FAT_RATE_PCT_WEEK`): Franz 2007 (80 исследований) — 5–9% веса за первые
полгода и плато дальше, Look AHEAD — −8,6% за год. Рекомпозиция у новичка
реальна (Lopez 2022: −1,6 кг жира и +0,8 кг сухой массы без диеты), но
мышц в ней меньше, чем при наборе. Сбросить можно только то, что есть: запас жира
считается от телосложения (`build`, на фото его оценивает модель зрения) до
спортивной нижней границы (`_FAT_FLOOR_PCT`) — худому «похудеть» не рисуем.

## Картинка

Ручная проба (gpt-image-2.5-sunburst, 8.12.2026): килограммы модель мерой не
считает и рисует пресс человеку с животом, а словесное описание того, что
ОСТАНЕТСЯ, слушает. Поэтому прогноз сворачивается в ступень 0…3 по мышцам и
по жиру, а в модель уходит текст ступени. Все сроки рисуются одной
генерацией сеткой 2×2 (сейчас, 6, 12, 24): так дешевле и тон кожи у кадров
общий (сравнение двух половин в одной картинке проверено руками, сетка 2×2 —
ещё нет).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Optional

GOAL_MUSCLE = "muscle"
GOAL_RECOMP = "recomp"
GOAL_FAT_LOSS = "fat_loss"
GOALS = (GOAL_MUSCLE, GOAL_RECOMP, GOAL_FAT_LOSS)

# Стаж регулярных тренировок до сегодняшнего дня -> месяц на кривой.
EXPERIENCE_START_MONTH = {"new": 0, "lt1": 6, "1to3": 24, "3plus": 48}
EXPERIENCES = tuple(EXPERIENCE_START_MONTH)

AGES = ("18_29", "30_39", "40_49", "50_plus")
AGE_UNDER_18 = "under_18"

GENDERS = ("male", "female")

BUILDS = ("lean", "average", "soft", "heavy")
DEFAULT_BUILD = "average"

HORIZONS = (6, 12, 24)
MIN_SESSIONS, MAX_SESSIONS = 1, 7

# Макдональд, мужчина, кг мышц в месяц по году стажа: 1-й, 2-й, 3-й, дальше.
_MCDONALD_KG_PER_YEAR = (10.5, 5.5, 2.75, 1.25)
_REALISM = 0.5

_GENDER_MUSCLE_FACTOR = {"male": 1.0, "female": 0.6}
_UNKNOWN_GENDER_MUSCLE_FACTOR = 0.8

_AGE_FACTOR = {"18_29": 1.0, "30_39": 0.95, "40_49": 0.9, "50_plus": 0.8}

_SESSIONS_FACTOR = {1: 0.5, 2: 0.8, 3: 1.0, 4: 1.05}
_SESSIONS_FACTOR_MAX = 1.05

_GOAL_MUSCLE_FACTOR = {GOAL_MUSCLE: 1.0, GOAL_RECOMP: 0.7, GOAL_FAT_LOSS: 0.35}

# % веса тела в неделю: месяцы 1–6, 7–12, 13–24.
_FAT_RATE_PCT_WEEK = {
    GOAL_MUSCLE: (0.0, 0.0, 0.0),
    GOAL_RECOMP: (0.15, 0.08, 0.04),
    GOAL_FAT_LOSS: (0.3, 0.1, 0.05),
}
_WEEKS_PER_MONTH = 4.33

# Примерный % жира по телосложению и нижняя граница «спортивной формы».
_BUILD_FAT_PCT = {
    "male": {"lean": 12, "average": 18, "soft": 25, "heavy": 32},
    "female": {"lean": 20, "average": 26, "soft": 33, "heavy": 40},
}
_FAT_FLOOR_PCT = {"male": 12, "female": 20}
_DEFAULT_WEIGHT_KG = {"male": 80.0, "female": 65.0, None: 72.0}

# Ступени картинки. Мышцы — в «мужских» килограммах (кг / множитель пола),
# жир — в процентах веса тела.
_MUSCLE_TIER_FROM = (1.0, 4.0, 8.0)
_FAT_TIER_FROM = (2.0, 6.0, 10.0)


@dataclass(frozen=True)
class Step:
    months: int
    muscle_kg: float
    fat_kg: float
    muscle_tier: int
    fat_tier: int
    # Темп мышц к концу срока относительно первого месяца новичка (1.0 — ещё
    # самый быстрый рост) и упёрся ли жир в нижнюю границу.
    pace: float
    fat_capped: bool


@dataclass(frozen=True)
class Plan:
    goal: str
    sessions_per_week: int
    gender: Optional[str]
    build: str
    weight_kg: float
    steps: tuple[Step, ...]


def _gender(value: Optional[str]) -> Optional[str]:
    return value if value in GENDERS else None


def _monthly_potential(month_of_training: int) -> float:
    year = min(month_of_training // 12, len(_MCDONALD_KG_PER_YEAR) - 1)
    return _MCDONALD_KG_PER_YEAR[year] / 12


def _fat_rate(goal: str, month: int) -> float:
    early, middle, late = _FAT_RATE_PCT_WEEK[goal]
    if month < 6:
        return early
    if month < 12:
        return middle
    return late


def _tier(value: float, thresholds: tuple[float, float, float]) -> int:
    return sum(1 for bound in thresholds if value >= bound)


def sessions(value: object) -> int:
    try:
        number = int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        number = 3
    return max(MIN_SESSIONS, min(MAX_SESSIONS, number))


def plan(
    *,
    goal: str,
    experience: str,
    sessions_per_week: int,
    age: str,
    gender: Optional[str] = None,
    weight_kg: Optional[float] = None,
    build: Optional[str] = None,
) -> Plan:
    """Прогноз на все сроки `HORIZONS`. Незнакомые цель, стаж или возраст —
    `ValueError`: анкета даёт выбор из списка, это ошибка вызывающего."""
    if goal not in GOALS:
        raise ValueError(f"unknown goal: {goal!r}")
    if experience not in EXPERIENCE_START_MONTH:
        raise ValueError(f"unknown experience: {experience!r}")
    if age not in _AGE_FACTOR:
        raise ValueError(f"unknown age: {age!r}")
    sex = _gender(gender)
    per_week = sessions(sessions_per_week)
    body = build if build in BUILDS else DEFAULT_BUILD
    weight = float(weight_kg) if weight_kg and 30 <= float(weight_kg) <= 300 else _DEFAULT_WEIGHT_KG[sex]

    gender_factor = _GENDER_MUSCLE_FACTOR.get(sex or "", _UNKNOWN_GENDER_MUSCLE_FACTOR)
    muscle_factor = (
        _REALISM
        * gender_factor
        * _AGE_FACTOR[age]
        * _SESSIONS_FACTOR.get(per_week, _SESSIONS_FACTOR_MAX)
        * _GOAL_MUSCLE_FACTOR[goal]
    )
    # Жир уходит от еды, а не от числа тренировок, но одна тренировка в неделю
    # — ещё не режим: прогноз скромнее.
    fat_factor = min(1.0, _SESSIONS_FACTOR.get(per_week, 1.0) + 0.25)
    fat_pct = _BUILD_FAT_PCT[sex or "male"][body] if sex else (
        (_BUILD_FAT_PCT["male"][body] + _BUILD_FAT_PCT["female"][body]) / 2
    )
    floor_pct = _FAT_FLOOR_PCT[sex] if sex else (_FAT_FLOOR_PCT["male"] + _FAT_FLOOR_PCT["female"]) / 2
    fat_available = max(0.0, weight * (fat_pct - floor_pct) / 100)

    start = EXPERIENCE_START_MONTH[experience]
    first_month = _monthly_potential(0)
    steps = []
    for months in HORIZONS:
        muscle = sum(_monthly_potential(start + m) for m in range(months)) * muscle_factor
        fat_raw = sum(
            _fat_rate(goal, m) * _WEEKS_PER_MONTH * weight / 100 for m in range(months)
        ) * fat_factor
        fat = min(fat_raw, fat_available)
        muscle = round(muscle, 1)
        fat = round(fat, 1)
        steps.append(
            Step(
                months=months,
                muscle_kg=muscle,
                fat_kg=fat,
                muscle_tier=_tier(muscle / gender_factor, _MUSCLE_TIER_FROM),
                fat_tier=_tier(fat / weight * 100, _FAT_TIER_FROM),
                pace=round(_monthly_potential(start + months - 1) / first_month, 2),
                fat_capped=fat_raw > fat_available and _FAT_RATE_PCT_WEEK[goal][0] > 0,
            )
        )
    return Plan(goal=goal, sessions_per_week=per_week, gender=sex, build=body, weight_kg=weight, steps=tuple(steps))


# ---------- задание картиночной модели ----------

_MUSCLE_TEXT = (
    "muscle size is the same as now",
    "shoulders and arms are a little fuller, but the person does not look like "
    "an athlete yet",
    "shoulders, chest and arms are visibly fuller and firmer, about halfway "
    "between now and an athletic build",
    "shoulders, chest, back and arms are clearly bigger and firmer: a naturally "
    "athletic build, no bodybuilder proportions, no extreme vascularity",
)

_FAT_TEXT = (
    "body fat is the same as now: any soft belly stays exactly as it is, no new "
    "abs or muscle definition lines",
    "any soft belly is still clearly visible, only slightly smaller; no visible "
    "abs, no definition lines on the stomach",
    "any belly is noticeably smaller and flatter but still soft and smooth; no "
    "visible abs",
    "the waist is clearly slimmer and the stomach is flat, with at most a faint "
    "outline of abs; no shredded look",
)

_BUILD_TEXT = {
    "lean": "a slim, lean build with little muscle",
    "average": "an average build with a little softness at the waist",
    "soft": "a soft build with a noticeable belly",
    "heavy": "a heavy build with a large belly",
}

_SKIN_TEXT = {
    "light": "light skin",
    "medium": "medium skin",
    "tan": "tanned olive skin",
    "brown": "brown skin",
    "dark": "dark skin",
}
SKINS = tuple(_SKIN_TEXT)

_HAIR_TEXT = {
    "short_dark": "short dark hair",
    "short_light": "short light-brown hair",
    "long_dark": "long dark hair tied in a ponytail",
    "long_light": "long light hair tied in a ponytail",
    "curly": "curly dark hair",
    "bald": "a shaved head",
}
HAIRS = tuple(_HAIR_TEXT)

_AGE_TEXT = {"18_29": "in their twenties", "30_39": "in their thirties", "40_49": "in their forties",
             "50_plus": "in their fifties"}

_GRID = (
    "Create ONE image laid out as a 2x2 grid of four equal panels separated by "
    "thin white lines. No text, no labels, no numbers, no arrows anywhere."
)


def _change(step: Step, per_week: int) -> str:
    sessions_text = "1 session" if per_week == 1 else f"{per_week} sessions"
    return (
        f"after {step.months} months of consistent strength training, {sessions_text} "
        f"per week: {_MUSCLE_TEXT[step.muscle_tier]}; {_FAT_TEXT[step.fat_tier]}."
    )


def _panels(result: Plan, first: str) -> str:
    by_months = {s.months: s for s in result.steps}
    per_week = result.sessions_per_week
    return (
        f"Top-left: {first}\n"
        f"Top-right: {_change(by_months[6], per_week)}\n"
        f"Bottom-left: {_change(by_months[12], per_week)}\n"
        f"Bottom-right: {_change(by_months[24], per_week)}\n"
        "The change grows gradually from panel to panel: a regular person who "
        "trains, never a fitness model."
    )


def photo_prompt(result: Plan) -> str:
    """Правка фото: сетка 2×2 из того же кадра — сейчас, 6, 12 и 24 месяца."""
    return (
        f"{_GRID} Every panel shows the same person from the attached photo, in "
        "the same pose, clothing, background, camera angle and framing.\n\n"
        + _panels(result, "the person exactly as in the photo, unchanged.")
        + "\n\nIn all four panels keep identical: face, facial expression, "
        "hairstyle, body hair, tattoos and marks, skin tone and color grading "
        "(exactly as in the original photo, no added tan), clothing, background "
        "and lighting. Do not zoom, crop or move the person inside a panel. "
        "Photorealistic."
    )


def avatar_prompt(result: Plan, *, age: str, skin: str, hair: str) -> str:
    """Рисунок без фото: тот же атлет в стиле тренера продукта
    (TONE_OF_VOICE.md, «Стиль картинок»), сетка 2×2."""
    who = {"male": "man", "female": "woman"}.get(result.gender or "", "person")
    figure = (
        f"a {who} {_AGE_TEXT.get(age, '')} with {_SKIN_TEXT.get(skin, 'medium skin')} "
        f"and {_HAIR_TEXT.get(hair, 'short dark hair')}, wearing a plain black tank "
        "top and dark grey shorts, standing relaxed and facing the viewer, full body "
        "from head to knees"
    )
    return (
        f"{_GRID} Every panel shows the same character: {figure}. Same pose, same "
        "clothes and same background in every panel.\n\n"
        + _panels(result, f"the character now, with {_BUILD_TEXT[result.build]}.")
        + "\n\nStyle: bold black outline, flat fills with soft cel shading, western "
        "comic and arcade-cover look, no photorealism, no 3D render. Background: "
        "night basement gym with a red brick wall, dumbbell rack, a lamp on a wire with "
        "warm amber light. Calm, confident face. No other people, no logos."
    )
