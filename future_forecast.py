"""Прогноз «ты через 6, 12 и 24 месяца» и задание картиночной модели.

Умная часть фичи — здесь, а не в картинке: сколько мышц придёт и жира уйдёт,
считает модель ниже, а картиночная модель только рисует итог. Модуль чистый:
ни базы, ни сети, ни текста для показа (промпт — английский, его читает
модель, а не атлет).

## Мышцы

Потенциал — лестница по годам стажа для мужчины при правильных тренировках
и питании, по ВЕРХУ вилок двух моделей: 12 кг за первый год, 8 за второй,
6 за третий, дальше 3 в год. Первый год — верх Лайла Макдональда (9–12 кг);
дальше — модель Алана Арагона (1–1,5% веса тела в месяц у новичка, 0,5–1%
у среднего, 0,25–0,5% у опытного) у атлета ~80 кг: средний — 0,7–0,85% в
месяц (~7–8 кг в год), опытный — ~0,3% (~3 кг). У Макдональда второй и
третий годы скромнее (6 и 3 кг): с ними тренирующийся 1–3 года получал
«+3 кг за год» при телосложении, на котором прогресс заметно быстрее
(владелец: «за год 4 кг при почти таком же телосложении»). Прирост падает с
каждым годом стажа — срок считается по лестнице от стажа атлета.

Это высокий перцентиль, а не средний (решение владельца: «по высоким
перцентилям — как при отличном тренинге»). Средний человек в исследованиях
набирает заметно меньше (Benito 2020, мета-анализ: +1,5 кг за программы до
года), а разброс огромный (Ahtiainen 2016, 287 человек: объём мышц от −11% до
+30% за 20–24 недели). Прогноз — «что реально при отличном режиме», и экран
так и говорит: результат при правильных тренировках, а не обещание; вилка
вокруг расчёта — в `future_you._span`.

Женщины: мета-анализы Roberts, Nuckols, Krieger (JSCR, 2020) и Refalo,
Nuckols и др. (PeerJ, 2025; 29 исследований, 18–45 лет) — относительная
гипертрофия у мужчин и женщин одинакова, у мужчин лишь небольшое преимущество
в абсолютном приросте (верх тела). У женщин меньше исходной мышечной массы,
так что в килограммах выходит меньше: ×0,5 — «женщина набирает примерно
половину мужского» у Макдональда (верх его вилки — 4,5–6 кг за первый год).
Было ×0,6, и атлетка за год получала «+4–8 кг мышц» и руку культуриста на
картинке (владелец: «такой рост у женщин в руках — она на стероидах?»).
Картинка у женщины — свой словарь ступеней (`_MUSCLE_TEXT_FEMALE`): подтянутее
и плотнее, а не крупнее; руки толще почти не становятся.

Возраст: Peterson 2011 (49 исследований, 1328 человек старше 50) — прирост
есть и после 50 (+1,1 кг сухой массы), с возрастом чуть меньше; Ahtiainen 2016
— на относительный прирост возраст почти не влияет, килограммов меньше в
основном из-за меньшей исходной массы. Готовой лестницы по десятилетиям нет,
отсюда мягкие множители `_AGE_FACTOR`.

Частота: при равном объёме почти не важна (Schoenfeld 2019), а объём
анкета не спрашивает, поэтому прогноз — для правильных тренировок (решение
владельца): что можно получить, если тренироваться как следует, без
множителя частоты.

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

Набор мышц идёт на небольшом профиците, и вместе с мышцами приходит жир
(владелец: «надо прибавлять немного жира»). Garthe 2013 (элитные атлеты,
профицит с диетологом): +1,7 кг сухой массы и +1,1 кг жира; Iraki 2019
(обзор по набору у натуралов): медленный набор 0,25–0,5% веса в неделю
держит жир, но не обнуляет. Берём жир = половина набранных мышц
(`_BULK_FAT_PER_MUSCLE`) — аккуратный набор; на рекомпозиции и сушке жир
только уходит.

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

# Полгода, год и два (владелец: «не надо было дропать 2 года и добавлять
# 3 мес»); экран открыт на годе.
HORIZONS = (6, 12, 24)

# Мужчина, верх вилок (Макдональд — первый год, Арагон — дальше), кг мышц
# за год стажа: 1-й, 2-й, 3-й, дальше.
_MCDONALD_KG_PER_YEAR = (12.0, 8.0, 6.0, 3.0)

_GENDER_MUSCLE_FACTOR = {"male": 1.0, "female": 0.5}
_UNKNOWN_GENDER_MUSCLE_FACTOR = 0.75

_AGE_FACTOR = {"18_29": 1.0, "30_39": 0.95, "40_49": 0.9, "50_plus": 0.8}


_GOAL_MUSCLE_FACTOR = {GOAL_MUSCLE: 1.0, GOAL_RECOMP: 0.8, GOAL_FAT_LOSS: 0.0}
# На сушке в дефиците мышцы растут только у новичка, и то чуть-чуть
# («новичковая рекомпозиция»); у тренированного зал их держит, а не растит
# (владелец: «на сушке вообще мышц не должно набираться, не у новичка, а жир
# падать»).
_FAT_LOSS_NEWBIE_MUSCLE_FACTOR = 0.3
# Выше какой ступени мышцы на картинке не растут. На сушке — нулевая: даже
# первая ступень («плечи и руки полнее») модель рисовала атлета крупнее, а
# живот почти тем же (владелец: «он не сушит, а мышцы накидывает»).
_GOAL_MUSCLE_TIER_MAX = {GOAL_MUSCLE: 3, GOAL_RECOMP: 3, GOAL_FAT_LOSS: 0}

# % веса тела в неделю: месяцы 1–6, 7–12, 13–24.
_FAT_RATE_PCT_WEEK = {
    GOAL_MUSCLE: (0.0, 0.0, 0.0),
    GOAL_RECOMP: (0.15, 0.08, 0.04),
    GOAL_FAT_LOSS: (0.3, 0.1, 0.05),
}
_WEEKS_PER_MONTH = 4.33
# Набор мышц: сколько кг жира приходит на кг мышц (Garthe 2013, Iraki 2019).
_BULK_FAT_PER_MUSCLE = 0.5

# Примерный % жира по телосложению и нижняя граница «спортивной формы».
_BUILD_FAT_PCT = {
    "male": {"lean": 12, "average": 18, "soft": 25, "heavy": 32},
    "female": {"lean": 20, "average": 26, "soft": 33, "heavy": 40},
}
_FAT_FLOOR_PCT = {"male": 12, "female": 20}
# На сушке — ниже: сушатся до «сечек», как сухие люди вживую (владелец:
# «очевидно, люди процентов до 5 могут сушиться»). С общей границей 12%
# худому атлету на сушке нечего было сбрасывать: ни цифр, ни перемен на
# картинке («хуета для сушки»). Женщине — 13%: ниже начинается жир, без
# которого организму плохо. Пороги пресса (`_ABS_FROM_FLOOR_PCT`) считаются
# от общей границы, так что пресс рисуется по тем же процентам.
_CUT_FLOOR_PCT = {"male": 5, "female": 13}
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
    # Сколько жира придёт вместе с мышцами на наборе (у рекомпозиции и сушки 0).
    fat_gain_kg: float = 0.0


@dataclass(frozen=True)
class Plan:
    goal: str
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


def plan(
    *,
    goal: str,
    experience: str,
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
    body = build if build in BUILDS else DEFAULT_BUILD
    weight = float(weight_kg) if weight_kg and 30 <= float(weight_kg) <= 300 else _DEFAULT_WEIGHT_KG[sex]

    gender_factor = _GENDER_MUSCLE_FACTOR.get(sex or "", _UNKNOWN_GENDER_MUSCLE_FACTOR)
    muscle_factor = (
        gender_factor
        * _AGE_FACTOR[age]
        * (
            _FAT_LOSS_NEWBIE_MUSCLE_FACTOR
            if goal == GOAL_FAT_LOSS and experience == "new"
            else _GOAL_MUSCLE_FACTOR[goal]
        )
    )
    fat_pct = _start_fat_pct(sex, body)
    floors = _CUT_FLOOR_PCT if goal == GOAL_FAT_LOSS else _FAT_FLOOR_PCT
    floor_pct = floors[sex] if sex else (floors["male"] + floors["female"]) / 2
    fat_available = max(0.0, weight * (fat_pct - floor_pct) / 100)

    start = EXPERIENCE_START_MONTH[experience]
    first_month = _monthly_potential(0)
    steps = []
    for months in HORIZONS:
        muscle = sum(_monthly_potential(start + m) for m in range(months)) * muscle_factor
        fat = _fat_lost(goal, months, weight, fat_pct, floor_pct)
        capped = fat > 0 and fat >= fat_available - _CAPPED_KG
        muscle = round(muscle, 1)
        fat = round(fat, 1)
        steps.append(
            Step(
                months=months,
                muscle_kg=muscle,
                fat_kg=fat,
                muscle_tier=min(
                    _tier(muscle / gender_factor, _MUSCLE_TIER_FROM), _GOAL_MUSCLE_TIER_MAX[goal]
                ),
                # Дошёл до спортивной нижней границы — живот плоский, сколько бы
                # килограммов это ни было: у среднего телосложения 18% → 12% —
                # «−5 кг», но на картинке это уже другой живот.
                fat_tier=3 if capped else _tier(fat / weight * 100, _FAT_TIER_FROM),
                pace=round(_monthly_potential(start + months - 1) / first_month, 2),
                fat_capped=capped,
                fat_gain_kg=round(muscle * _BULK_FAT_PER_MUSCLE, 1) if goal == GOAL_MUSCLE else 0.0,
            )
        )
    return Plan(goal=goal, gender=sex, build=body, weight_kg=weight, steps=tuple(steps))


# Ближе к нижней границе жир уходит медленнее: за 6 п.п. до неё темп
# начинает падать, у самой границы — четверть. Иначе худой доходил до 5% за
# полгода, и «1 год» и «2 года» рисовались одной картинкой.
_SLOWDOWN_FROM_FLOOR_PCT = 6.0
_SLOWEST_SHARE = 0.25
# Остаток до границы меньше этого — считаем, что дошёл.
_CAPPED_KG = 0.3


def _fat_lost(goal: str, months: int, weight: float, fat_pct: float, floor_pct: float) -> float:
    """Сколько жира уйдёт за `months` месяцев: темп — % веса в неделю
    (`_FAT_RATE_PCT_WEEK`), у нижней границы медленнее, ниже неё — никогда."""
    fat = weight * fat_pct / 100
    lost = 0.0
    for month in range(months):
        body = weight - lost
        left = fat - lost - body * floor_pct / 100
        if left <= 0:
            break
        above = (fat - lost) / body * 100 - floor_pct
        share = min(1.0, max(_SLOWEST_SHARE, above / _SLOWDOWN_FROM_FLOOR_PCT))
        lost += min(left, _fat_rate(goal, month) * _WEEKS_PER_MONTH * weight / 100 * share)
    return lost


def _start_fat_pct(sex: Optional[str], body: str) -> float:
    if sex:
        return float(_BUILD_FAT_PCT[sex][body])
    return (_BUILD_FAT_PCT["male"][body] + _BUILD_FAT_PCT["female"][body]) / 2


def fat_percent(result: Plan, step: Step) -> Optional[tuple[int, int]]:
    """Процент жира «было → станет» на шаге: исходный — по телосложению,
    конечный — оставшийся жир к новому весу (минус жир, плюс мышцы). `None`,
    когда жир не уходит или разница меньше процента. Это оценка по
    телосложению, а не замер — экран показывает её как ориентир."""
    if step.fat_kg < 0.1:
        return None
    start = _start_fat_pct(result.gender, result.build)
    fat_mass = result.weight_kg * start / 100
    weight = result.weight_kg - step.fat_kg + step.muscle_kg
    end = max(0.0, fat_mass - step.fat_kg) / weight * 100
    before, after = round(start), round(end)
    if before - after < 1:
        return None
    return before, after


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

# У женщины те же ступени другими словами: мышцы у неё в килограммах растут
# вдвое медленнее, и «плечи, грудь и руки заметно крупнее» модель рисовала
# рукой культуриста. Подтянутость и плотность, а не объём.
_MUSCLE_TEXT_FEMALE = (
    "muscle size is the same as now",
    "legs and glutes have a little more muscle volume, slightly fuller and "
    "rounder; arms and shoulders just slightly fuller",
    "legs and glutes have clearly more muscle volume: fuller, rounder glutes "
    "and thicker, toned thighs; arms and shoulders slightly fuller, less than "
    "the legs; still slim and feminine",
    "a fit, athletic woman: much fuller, rounder glutes and thicker, muscular "
    "thighs, the legs change most; shoulders and arms a little thicker than "
    "now with modest definition; feminine, no bodybuilder muscles, no big "
    "biceps, no veins",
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


# Живот по итоговому проценту жира, а не по ступени: у сухого человека вживую
# пресс виден кубиками, косые и «сечки» читаются (владелец: «если прям низкий
# процент — прессы, сечки, как у людей ирл»). Ступень ниже говорила модели
# «пресс еле намечен» даже на 12%. Пороги — над нижней границей пола
# (`_FAT_FLOOR_PCT`): мужчина ≤ 8% — «сечки» и косые глубоко, ≤ 13% —
# кубики, ≤ 16% — верх пресса.
_ABS_TEXT = (
    "very lean like a real person at the end of a hard cut: a sharp, deep "
    "six-pack, deep oblique lines, visible serratus, muscle separation on the "
    "shoulders and arms, a few veins on the lower belly and forearms; still a "
    "real person in gym light, not a bodybuilding stage look",
    "the stomach is flat and lean like a real person at low body fat: a clearly "
    "visible six-pack, oblique lines and a visible V-line at the lower belly, "
    "natural gym lighting, not stage-dry, no extreme vascularity",
    "the waist is slim and the stomach flat, with the upper abs clearly "
    "outlined and the lower abs softer, like a real fit person; not shredded",
)
_ABS_FROM_FLOOR_PCT = (-4.0, 1.5, 4.5)


def _fat_text(result: Plan, step: Step) -> str:
    percent = fat_percent(result, step)
    if percent is not None:
        floor = _FAT_FLOOR_PCT[result.gender] if result.gender else (
            (_FAT_FLOOR_PCT["male"] + _FAT_FLOOR_PCT["female"]) / 2
        )
        for text, above in zip(_ABS_TEXT, _ABS_FROM_FLOOR_PCT, strict=True):
            if percent[1] <= floor + above:
                return text
    return _FAT_TEXT[step.fat_tier]


# Сушка — это всё тело, а не только живот: шея, руки, бёдра и талия тоньше.
# Без этого модель уменьшала живот и оставляла фигуру той же ширины. Лицо не
# называем: фото требует его сохранить один в один.
_LEANER_TEXT = (
    "the whole body is leaner, not bigger: slimmer neck, thinner arms and "
    "thighs, narrower waist and hips; muscle size stays as it is"
)


# Лицо худеет вместе с телом: щёки, линия челюсти, второй подбородок. Раньше
# фото требовало «лицо один в один», и у атлета на сушке тело на картинке
# заметно худело, а лицо оставалось прежним (владелец: «тело охуенно
# похудело, но лицо тоже должно меняться»). Узнаваемость держит строка
# про тот же самый человек в `photo_prompt`.
_FACE_TEXT = (
    "",
    "the face is very slightly slimmer",
    "the face is a little leaner: slimmer cheeks, a softer double chin if "
    "there was one, a slightly clearer jawline",
    "the face is visibly leaner: slimmer cheeks, a clearer jawline and "
    "cheekbones, little or no double chin",
)


def _change(result: Plan, step: Step) -> str:
    lean = result.goal == GOAL_FAT_LOSS and step.fat_tier > 0
    muscle = (_MUSCLE_TEXT_FEMALE if result.gender == "female" else _MUSCLE_TEXT)[step.muscle_tier]
    parts = [_LEANER_TEXT if lean else muscle, _fat_text(result, step)]
    if step.fat_tier > 0:
        parts.append(_FACE_TEXT[step.fat_tier])
    return (
        f"after {step.months} months of consistent, well-planned strength training: "
        + "; ".join(parts)
        + "."
    )


def _panels(result: Plan, first: str) -> str:
    by_months = {s.months: s for s in result.steps}
    return (
        f"Top-left: {first}\n"
        f"Top-right: {_change(result, by_months[6])}\n"
        f"Bottom-left: {_change(result, by_months[12])}\n"
        f"Bottom-right: {_change(result, by_months[24])}\n"
        "The change grows gradually from panel to panel: a regular person who "
        "trains, never a fitness model. The whole body changes in proportion: "
        "legs and glutes as much as the upper body, never arms alone."
        + (
            " She is a woman: women build muscle slowly, so the change reads as "
            "firmer and more toned, never bigger or bulkier."
            if result.gender == "female" and result.goal != GOAL_FAT_LOSS
            else ""
        )
        + (
            " This is a fat-loss cut: the person only gets leaner and slimmer from "
            "panel to panel, never bigger, broader or more muscular."
            if result.goal == GOAL_FAT_LOSS
            else ""
        )
    )


def photo_prompt(result: Plan) -> str:
    """Правка фото: сетка 2×2 из того же кадра — сейчас, 6, 12 и 24 месяца."""
    return (
        f"{_GRID} Every panel shows the same person from the attached photo, in "
        "the same pose, clothing, background, camera angle and framing.\n\n"
        + _panels(result, "the person exactly as in the photo, unchanged.")
        + "\n\nThe clothes are exactly the same garments in every panel: same "
        "cut, same sleeves, neckline and length, same color and fabric; never "
        "shorten sleeves, never reveal more skin and never swap the outfit to "
        "show muscle; the change shows only through the body shape under the "
        "same clothes."
        + "\n\nIt must stay clearly the same recognizable person: keep the "
        "facial features (eyes, nose, mouth, brows), facial expression, glasses "
        "and facial hair; the face may only get leaner as the body loses fat, "
        "as described per panel. In all four panels keep identical: "
        "hairstyle, body hair, tattoos and marks, skin tone and color grading "
        "(exactly as in the original photo, no added tan), clothing, background "
        "and lighting. Skin color, brightness, white balance and contrast are "
        "identical in all four panels; copy them from the original photo; do "
        "not lighten, warm up, smooth or retouch the skin or the scene. Do not zoom, "
        "crop or move the person inside a panel. "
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
