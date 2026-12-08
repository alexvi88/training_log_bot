"""Прогноз «ты через N месяцев» и описание для картиночной модели.

Умная часть фичи — здесь, а не в картинке: сколько мышц и жира реально
меняется за срок, считает таблица потолков, а картиночная модель только рисует
результат. Ручная проба (gpt-image-2.5-sunburst, 8.12.2026) показала два факта,
на которых стоит этот модуль:

- числа («+4 кг мышц, −3% жира») модель мерой не считает — рисует «в форме»,
  вплоть до пресса у человека с животом;
- словесное описание того, что ОСТАНЕТСЯ («живот всё ещё мягкий, чуть
  меньше»), она слушает: 6 и 12 месяцев на одном фото вышли разными и
  правдоподобными.

Поэтому числа прогноза сворачиваются в ступень 0…3 по мышцам и по жиру, а в
модель уходит текст ступени (`image_prompt`). Формулировки ступеней 1 и 2 —
из проверенных руками промптов; ступень 3 и цель без набора мышц на живом
фото ещё не проверялись.

Потолки — грубые ориентиры спортивной литературы (новичок-мужчина набирает
порядка 0,75 кг мышц в месяц, на второй год — около 0,4, дальше — 0,2;
женщина — вдвое меньше; жир без вреда уходит до ~1,5 кг в месяц). Они
сознательно занижены: картинка, которую человек не догонит, — обман.

Модуль чистый: ни базы, ни сети, ни текста для показа. Промпт — английский,
его читает модель, а не атлет.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Optional

GOAL_MUSCLE = "muscle"
GOAL_FAT_LOSS = "fat_loss"
GOAL_RECOMP = "recomp"
GOALS = (GOAL_MUSCLE, GOAL_FAT_LOSS, GOAL_RECOMP)

# Стаж регулярных тренировок до сегодняшнего дня.
EXPERIENCE_NEW = "new"  # меньше полугода
EXPERIENCE_YEAR = "year"  # от полугода до двух лет
EXPERIENCE_SEASONED = "seasoned"  # два года и больше
EXPERIENCES = (EXPERIENCE_NEW, EXPERIENCE_YEAR, EXPERIENCE_SEASONED)

MONTHS = (3, 6, 12)
MIN_SESSIONS, MAX_SESSIONS = 1, 7

# Месяцев стажа на входе в ступень и кг мышц в месяц у мужчины при трёх
# тренировках в неделю и цели «мышцы». Срок прогноза идёт по этой же лестнице:
# новичок через полгода считается уже по второй строке.
_MUSCLE_LADDER: tuple[tuple[int, float], ...] = ((0, 0.75), (6, 0.4), (24, 0.2))
_EXPERIENCE_START_MONTH = {EXPERIENCE_NEW: 0, EXPERIENCE_YEAR: 6, EXPERIENCE_SEASONED: 24}

_GENDER_MUSCLE_FACTOR = {"male": 1.0, "female": 0.5}
_UNKNOWN_GENDER_MUSCLE_FACTOR = 0.75

# Доля от трёх тренировок в неделю; четвёртая и дальше почти ничего не дают.
_SESSIONS_FACTOR = {1: 0.4, 2: 0.75, 3: 1.0, 4: 1.1}
_SESSIONS_FACTOR_MAX = 1.1

_GOAL_MUSCLE_FACTOR = {GOAL_MUSCLE: 1.0, GOAL_RECOMP: 0.6, GOAL_FAT_LOSS: 0.25}
# кг жира в месяц: первые полгода и дальше (темп падает — уходить уже нечему).
_GOAL_FAT_RATE = {GOAL_MUSCLE: (0.0, 0.0), GOAL_RECOMP: (0.5, 0.25), GOAL_FAT_LOSS: (1.5, 0.75)}
# Больше этой доли веса тела за срок не обещаем, когда вес известен.
_FAT_LOSS_MAX_SHARE = 0.15

# Нижние границы ступеней 1, 2, 3 (кг). Подобраны так, чтобы проверенные руками
# случаи попадали в свои формулировки: новичок, 3 раза в неделю, 6 месяцев —
# ступень 1 по мышцам, 12 месяцев — ступень 2.
_MUSCLE_TIER_FROM = (1.0, 5.0, 9.0)
_FAT_TIER_FROM = (1.0, 5.0, 10.0)


@dataclass(frozen=True)
class Forecast:
    """Прогноз в числах и ступенях. `fat_kg` — сколько жира уйдёт (не меньше 0)."""

    goal: str
    months: int
    muscle_kg: float
    fat_kg: float
    muscle_tier: int
    fat_tier: int


def _muscle_rate(month_of_training: int) -> float:
    rate = _MUSCLE_LADDER[0][1]
    for start, value in _MUSCLE_LADDER:
        if month_of_training >= start:
            rate = value
    return rate


def _tier(value: float, thresholds: tuple[float, float, float]) -> int:
    return sum(1 for bound in thresholds if value >= bound)


def forecast(
    *,
    goal: str,
    experience: str,
    sessions_per_week: int,
    months: int,
    gender: Optional[str] = None,
    weight_kg: Optional[float] = None,
) -> Forecast:
    """Сколько мышц придёт и жира уйдёт за `months` при таком режиме.

    Незнакомые цель, стаж или срок — `ValueError`: это ошибка вызывающего кода,
    а не ввода человека (анкета даёт выбор из списка).
    """
    if goal not in GOALS:
        raise ValueError(f"unknown goal: {goal!r}")
    if experience not in EXPERIENCES:
        raise ValueError(f"unknown experience: {experience!r}")
    if months not in MONTHS:
        raise ValueError(f"unsupported months: {months!r}")
    sessions = max(MIN_SESSIONS, min(MAX_SESSIONS, int(sessions_per_week)))

    start = _EXPERIENCE_START_MONTH[experience]
    base_muscle = sum(_muscle_rate(start + m) for m in range(months))
    muscle = (
        base_muscle
        * _GENDER_MUSCLE_FACTOR.get(gender or "", _UNKNOWN_GENDER_MUSCLE_FACTOR)
        * _SESSIONS_FACTOR.get(sessions, _SESSIONS_FACTOR_MAX)
        * _GOAL_MUSCLE_FACTOR[goal]
    )

    early, late = _GOAL_FAT_RATE[goal]
    fat = early * min(months, 6) + late * max(months - 6, 0)
    # Жир уходит от питания, а не от числа тренировок, но одна тренировка в
    # неделю — это ещё не режим: прогноз скромнее.
    fat *= min(1.0, _SESSIONS_FACTOR.get(sessions, 1.0) + 0.25)
    if weight_kg and weight_kg > 0:
        fat = min(fat, weight_kg * _FAT_LOSS_MAX_SHARE)

    muscle = round(muscle, 1)
    fat = round(fat, 1)
    return Forecast(
        goal=goal,
        months=months,
        muscle_kg=muscle,
        fat_kg=fat,
        muscle_tier=_tier(muscle, _MUSCLE_TIER_FROM),
        fat_tier=_tier(fat, _FAT_TIER_FROM),
    )


_MUSCLE_TEXT = (
    "Muscle size is the same as in the original photo.",
    "Shoulders and arms are a little fuller, but the person does not look like "
    "an athlete yet — just the same person who started going to the gym.",
    "Shoulders, chest and arms are visibly fuller and firmer, about halfway "
    "between the original photo and an athletic build.",
    "Shoulders, chest and arms are clearly bigger and firmer: a naturally "
    "athletic build after years of training, with no extreme vascularity and "
    "no bodybuilder proportions.",
)

_FAT_TEXT = (
    "Body fat is the same as in the original photo: any soft belly stays "
    "exactly as it is, and no abs or muscle definition lines appear.",
    "Any soft belly is still clearly visible, only slightly smaller than now. "
    "No visible abs, no muscle definition lines on the stomach.",
    "Any belly is noticeably smaller and flatter but still soft and smooth — "
    "no visible abs and no definition lines on the stomach.",
    "The waist is clearly slimmer and the stomach is flat, with at most a "
    "faint outline of abs. No shredded look, no deep muscle separation.",
)

_SIZE_TEXT = ("no visible", "small and realistic", "clear but realistic", "strong but realistic")

_KEEP_TEXT = (
    "Do not change skin tone or tan. Do not change the face, facial "
    "expression, hairstyle, body hair, tattoos or marks. Do not zoom, crop, "
    "reframe or move anything: the person and every object stay at exactly "
    "the same position and size in the frame. Keep pose, clothing, background "
    "and lighting identical. Photorealistic, same image quality as the original."
)


def image_prompt(result: Forecast, *, sessions_per_week: int) -> str:
    """Задание картиночной модели на правку фото под прогноз `result`."""
    sessions = max(MIN_SESSIONS, min(MAX_SESSIONS, int(sessions_per_week)))
    per_week = "1 session" if sessions == 1 else f"{sessions} sessions"
    size = _SIZE_TEXT[max(result.muscle_tier, result.fat_tier)]
    return (
        f"Edit this photo. Show the same person after {result.months} months of "
        f"consistent strength training, {per_week} per week.\n\n"
        f"The change is {size}. {_MUSCLE_TEXT[result.muscle_tier]} "
        f"{_FAT_TEXT[result.fat_tier]} The person looks like a regular person "
        "who trains, not a fitness model.\n\n"
        f"{_KEEP_TEXT}"
    )
