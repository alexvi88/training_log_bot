"""Global presets copied into a user's account on first login.

EXERCISE_TEMPLATES is the read-only pre-pick catalog shown under "📋 Выбрать из
шаблона". Picking a template forks an independent, user-owned copy
(db.fork_exercise_from_template), so the templates themselves are never
referenced by workouts/sets and can be added, renamed, or removed freely. The
catalog is reconciled into the DB on every startup (db._sync_exercise_templates),
so editing this list updates existing deployments, not just fresh databases.

Each group is ordered roughly by popularity — the staple compound lifts first,
then their dumbbell/cable/machine variants, then isolation/accessory work.

## Language

The Russian strings below (group names, exercise names, program text) are not
just text — they're the canonical IDENTITY that keys three other catalogs:
`exercise_media.EXERCISE_IMAGE_SLUGS`, `exercise_descriptions.EXERCISE_DESCRIPTIONS`,
and `exercises.original_name` in the DB (see `exercise_media.catalog_key`'s
docstring for why `original_name`, not the mutable `name`/`display_name`, is
the lookup key). That identity is Russian on every user's account regardless
of their language — translating it would silently break the link to photos
and technique descriptions for anyone who isn't on `ru`.

What a user actually SEES is a different, localized string, resolved through
`localized_*` below at the moment something is shown or forked. English text
lives in `locales/en.json` (100 exercises is 100 keys — completeness is
enforced by `tests/test_catalog_language.py`), keyed off the same
free-exercise-db slug already used for demo photos
(`exercise_media.EXERCISE_IMAGE_SLUGS`) so there's exactly one slug table to
keep in sync, not two. `locales/ru.json` carries the same keys too, mirroring
the Russian strings verbatim — not because `ru` needs a catalog round-trip
(`localized_*` short-circuits to the literal right here for
`lang == i18n.DEFAULT_LANG`, so this file stays the single source of truth
for what a `ru` user sees), but because the repo-wide invariant
(`tests/test_i18n_no_leaks.py::test_catalogs_have_matching_keys`) requires
every product key to exist in both catalogs, so a key can never end up
English-only by accident.
"""

from __future__ import annotations

import os
import re
from typing import Optional

import db
import exercise_media
import i18n

# (name, emoji, sort_order)
MUSCLE_GROUP_PRESETS = [
    ("Грудь", "💪", 1),
    ("Трицепс", "💪", 2),
    ("Бицепс", "💪", 3),
    ("Плечи", "🤷", 4),
    ("Спина", "🔙", 5),
    ("Ноги", "🦵", 6),
    # «Кубики» — плитка шоколада и есть то, чем пресс называют в зале по обе
    # стороны языка («six-pack», «кубики»). До этой группы пресс жил в «Другое»
    # вместе с предплечьями и трапециями, и недельный объём его не видел вовсе
    # (см. formatting.VOLUME_HIDDEN_GROUPS).
    ("Пресс", "🍫", 7),
    # Кардио меряется временем и дистанцией, а не весом × повторы
    # (exercises.measure = 'cardio'): в недельный объём, тоннаж и рекорды
    # такие подходы не идут (db.CARDIO_SET_SQL). «Другое» — по-прежнему
    # последней: сборная корзина в конце списка.
    ("Кардио", "🏃", 8),
    ("Другое", "🔥", 9),
]

# Имя встроенной группы пресса — идентичность строки в базе (как и у
# остальных групп, навсегда по-русски). Отдельной константой, потому что на
# неё завязана разовая миграция db._move_default_abs_exercises.
ABS_GROUP_NAME = "Пресс"

# Встроенная группа, куда падает упражнение, заведённое без группы (старый
# iOS-клиент без group_id, импорт CSV, поиск в живой тренировке с экрана
# групп). Упражнения без группы не бывает — см. db.create_exercise.
OTHER_GROUP_NAME = "Другое"

# Ноги — группа, где объём выше 6-12 норма (несколько крупных мышц): так
# говорит методика в промпте, так судит и отчёт о балансе.
LEGS_GROUP_NAME = "Ноги"

# Встроенная группа кардио — туда же падает своё кардио-упражнение, заведённое
# без группы (api_v1.create_exercise с `measure: cardio`, бот «🏃 Кардио»).
CARDIO_GROUP_NAME = "Кардио"

# Locale-catalog slug for each preset group's English name — English's own
# small, hand-written table (only 8 entries, no risk of drifting the way 100
# exercise names would) rather than a locale key derived from the Russian
# name itself, which isn't ASCII-safe.
_MUSCLE_GROUP_SLUGS: dict[str, str] = {
    "Грудь": "chest",
    "Трицепс": "triceps",
    "Бицепс": "biceps",
    "Плечи": "shoulders",
    "Спина": "back",
    "Ноги": "legs",
    "Пресс": "abs",
    "Кардио": "cardio",
    "Другое": "other",
}


def muscle_group_slug(canonical_name: str) -> Optional[str]:
    """Машинный ключ встроенной группы («Грудь» → "chest"), None у своих."""
    return _MUSCLE_GROUP_SLUGS.get(canonical_name)


def localized_muscle_group_name(canonical_name: str, lang: str) -> str:
    """Display name for a muscle group in `lang`.

    Muscle groups are global rows (`muscle_groups.user_id IS NULL`, see
    `db._seed_globals`) shared by every account — unlike exercises, they are
    never forked into a per-user copy, so there is no row to localize at
    creation time. `name` in the DB stays the Russian preset forever; this is
    the only place the English label exists, resolved fresh on every render.
    """
    if lang == i18n.DEFAULT_LANG:
        return canonical_name
    slug = _MUSCLE_GROUP_SLUGS.get(canonical_name)
    if slug is None:
        return canonical_name
    return i18n.t_in(lang, f"muscle_group.{slug}.name")

# Движения, в которых нагрузка — это ты сам (exercises.bodyweight_load).
# {имя шаблона: (режим, доля веса тела)}.
#
# Доли — не выдумка «на глаз», а общепринятые оценки того, какая часть массы
# реально идёт через рабочие мышцы: в подтягиваниях и на брусьях висит всё тело,
# в отжиманиях от пола на руки приходится примерно две трети (стопы держат
# остальное), в отжиманиях узким хватом — столько же. В приседе без веса вверх
# едет всё, кроме голеней и стоп, — около 0.7; в обратных отжиманиях от скамьи
# ноги стоят на полу и забирают примерно половину.
#
# Списком, а не флагом у каждой строки каталога: EXERCISE_TEMPLATES — это пары
# (группа, имя), и раздувать их до кортежей ради девяти упражнений значило бы
# трогать каждую строку каталога.
#
# Здесь намеренно НЕТ планок, скручиваний и подъёмов ног: там либо считается
# время, либо вес тела почти не двигается по вертикали, и приписывать им тоннаж
# значило бы раздувать цифру, а не считать её.
BODYWEIGHT_TEMPLATES: dict[str, tuple[str, float]] = {
    "Подтягивания": ("full", 1.0),
    "Подтягивания обратным хватом": ("full", 1.0),
    "Отжимания на брусьях": ("full", 1.0),
    "Отжимания от пола": ("full", 0.65),
    "Отжимания узким хватом": ("full", 0.65),
    "Гиперэкстензия": ("full", 0.45),
    "Приседания без веса": ("full", 0.7),
    "Подтягивания с весом": ("full", 1.0),
    "Отжимания широким хватом": ("full", 0.65),
    "Отжимания от возвышения": ("full", 0.5),
    "Отжимания на брусьях на трицепс": ("full", 1.0),
    "Подтягивания параллельным хватом": ("full", 1.0),
    "Отжимания с ногами на возвышении": ("full", 0.75),
    "Обратные отжимания от скамьи": ("full", 0.5),
    "Отжимания на брусьях с весом": ("full", 1.0),
    "Сисси-присед": ("full", 0.6),
    "Пистолетик": ("full", 0.7),
}

# Упражнения своим весом С ДОП. ВЕСОМ — пояс с блином, гантель в ногах. У них
# вес вводится как у штанги: это добавка к весу тела. У остальных из
# BODYWEIGHT_TEMPLATES (и у своих упражнений с bodyweight_load != 'none') веса
# нет вовсе — только повторы (`is_reps_only`): «Подтягивания» с поясом — это
# отдельное упражнение «Подтягивания с весом», а не «Подтягивания» с 10 кг.
# Ключ — идентичность шаблона (exercises.original_name), не показанное имя.
WEIGHTED_BODYWEIGHT_TEMPLATES: frozenset[str] = frozenset({
    "Подтягивания с весом",
    "Отжимания на брусьях с весом",
    # Гиперэкстензию часто делают с блином у груди — вес как добавка нужен.
    "Гиперэкстензия",
})

# Куда отправить человека, который ввёл вес в упражнении «только повторы»:
# вариант с поясом из каталога. Нет варианта — подсказка общая.
WEIGHTED_VARIANT_OF: dict[str, str] = {
    "Подтягивания": "Подтягивания с весом",
    "Подтягивания обратным хватом": "Подтягивания с весом",
    "Подтягивания параллельным хватом": "Подтягивания с весом",
    "Отжимания на брусьях": "Отжимания на брусьях с весом",
    "Отжимания на брусьях на трицепс": "Отжимания на брусьях с весом",
}

# Чем у упражнения растёт нагрузка — для правила прогрессии в программе
# (ai_trainer._clean_program_item) и для подсказки «🎯 Цель» на экране подхода
# (analytics.suggest_progression). Модель ставила шаг в кг на всё подряд:
# «Подтягивания» +2.5 кг двухмесячному новичку, «Скручивания» +2.5 кг,
# «Планка» +5 — при том что планку она же писала как 30–45 «повторов», то есть
# секунд.
#
# - "weight" — по умолчанию: штанга, гантели, блоки, тренажёры. Шаг в кг/lb.
# - "bodyweight" — вес тела (BODYWEIGHT_TEMPLATES): прогресс повторами, потом
#   вариант потяжелее или пояс с блином — но не «+2.5 кг» от программы.
# - "no_load" — скручивания, подъёмы ног и коленей: вес тела почти не едет по
#   вертикали и навесить блин толком некуда, прогресс — повторами.
# - "timed" — удержание на время: «повторы» — это секунды, и шаг тоже секунды.
#
# Ключ — идентичность шаблона (русское каноничное имя, оно же
# exercises.original_name), а не показанное имя: англоязычному «Pull-Ups»
# достаётся тот же вид, что и «Подтягиваниям» (progression_kind_for_name).
# Своё упражнение атлета вне каталога остаётся "weight" — как и было.
# Скручивания на блоке и «Пресс в тренажёре» — с весом стека, это "weight".
# «Русские повороты» тоже "weight": их обычно крутят с блином или мячом.
NO_LOAD_TEMPLATES: frozenset[str] = frozenset({
    "Скручивания",
    "Скручивания на наклонной скамье",
    "Подъём ног в висе",
    "Подъём коленей в висе",
    "Подъём ног лёжа",
    "Велосипедные скручивания",
    "Колесо для пресса",
    "Обратные скручивания",
    "Мёртвый жук",
    "Подъём корпуса из положения лёжа",
    "Перекрёстные скручивания",
    "Скручивания на косые мышцы на полу",
    "Скручивания на косые на наклонной скамье",
    "Подтягивание коленей к груди лёжа",
    "Ягодичный мостик",
    "Ягодичный мостик на одной ноге",
    "Нордические сгибания",
    "Берпи",
    "Ноги к перекладине",
    "Шаги в сторону с резинкой",
    "Скалолаз",
})

TIMED_TEMPLATES: frozenset[str] = frozenset({
    "Планка",
    "Боковая планка",
    "Мёртвый вис",
    "Стульчик у стены",
    "Уголок",
})

PROGRESSION_KINDS = ("weight", "bodyweight", "no_load", "timed")

# ---------- кардио ----------
# Чем меряется подход упражнения (exercises.measure): NULL в базе — вес ×
# повторы, MEASURE_CARDIO — время и необязательная дистанция. В /v1 поле
# `measure` всегда строка: "weight_reps" или "cardio".
MEASURE_CARDIO = "cardio"
MEASURE_WEIGHT_REPS = "weight_reps"
MEASURES = (MEASURE_WEIGHT_REPS, MEASURE_CARDIO)

# Шаблоны кардио каталога → слаг имени в каталогах локалей
# (`exercise.<слаг>.name`). Отдельно от exercise_media.EXERCISE_IMAGE_SLUGS:
# кадров «старт — конец» у бега и велотренажёра нет (и в free-exercise-db их
# нет), а тот словарь обещает пару картинок на диске каждому слагу. Карточка
# без кадров показывает просто текст — как своё упражнение без фото.
CARDIO_TEMPLATE_SLUGS: dict[str, str] = {
    "Бег на дорожке": "treadmill_running",
    "Бег на улице": "outdoor_running",
    "Велотренажёр": "stationary_bike",
    "Эллипс": "elliptical_trainer",
    "Гребной тренажёр": "rowing_machine",
    "Скакалка": "jump_rope",
    "Ходьба в гору на дорожке": "incline_treadmill_walk",
    "Степпер": "stair_machine",
    "Лыжный тренажёр": "ski_erg",
    "Канаты": "battle_ropes",
}
CARDIO_TEMPLATES: frozenset[str] = frozenset(CARDIO_TEMPLATE_SLUGS)

# Кардио по имени — для строки импорта «только время» (у Lyfta «Walking on Treadmill»
# и «Run on Treadmill» приходят без дистанции, с одним Time). Слова целиком:
# «Barbell Row», «Upright Row», «Cable Row» — силовые, кардио только «Rowing»,
# «Row Machine», «Row Ergometer». Русские — основы («бег», «ходьб»…) с начала
# слова. Одно место на весь список (handlers.csv_import._cardio_row).
CARDIO_NAME_RE = re.compile(
    r"\b(?:run|running|jog|jogging|walk|walking|treadmill|bike|biking|cycling|cycle|"
    r"elliptical|rowing|row\s+(?:machine|ergometer)|ergometer|jump\s*rope|skipping|"
    r"stairs?|stair\s*climber|stairmaster|stepper|swim|swimming|hike|hiking)\b"
    r"|\b(?:бег|ходьб|велосипед|велотренаж|эллипс|гребл|скакалк)",
    re.IGNORECASE,
)
# Силовые и статика, в чьих именах есть кардио-слово: «Farmer's Walk» (с весом
# на время), «Walking Lunge», «Plank Walk» — не кардио.
_NOT_CARDIO_NAME_RE = re.compile(r"\b(?:lunges?|farmer'?s?|carry|plank|crunch|выпад)", re.IGNORECASE)


def is_cardio_name(name: str) -> bool:
    """Похоже ли имя на кардио (CARDIO_NAME_RE) — для строк «только время»."""
    return bool(CARDIO_NAME_RE.search(name or "")) and not _NOT_CARDIO_NAME_RE.search(name or "")


def template_name_slug(canonical_name: str) -> Optional[str]:
    """Слаг имени шаблона в каталогах локалей: кадровый
    (exercise_media.EXERCISE_IMAGE_SLUGS) или кардио без кадров."""
    return exercise_media.EXERCISE_IMAGE_SLUGS.get(canonical_name) or CARDIO_TEMPLATE_SLUGS.get(
        canonical_name
    )


def is_cardio(row) -> bool:
    """Кардио ли упражнение (строка exercises, sqlite3.Row или dict)."""
    if row is None:
        return False
    try:
        return row["measure"] == MEASURE_CARDIO
    except (KeyError, IndexError):
        return False


def measure_of(row) -> str:
    """`measure` упражнения для /v1 — всегда строка."""
    return MEASURE_CARDIO if is_cardio(row) else MEASURE_WEIGHT_REPS


def _fold_identity(name: str) -> str:
    return (name or "").strip().casefold().replace("ё", "е")


_KIND_BY_IDENTITY: dict[str, str] = {
    **{_fold_identity(n): "bodyweight" for n in BODYWEIGHT_TEMPLATES},
    **{_fold_identity(n): "no_load" for n in NO_LOAD_TEMPLATES},
    **{_fold_identity(n): "timed" for n in TIMED_TEMPLATES},
}


_WEIGHTED_BW_FOLDED = frozenset(_fold_identity(n) for n in WEIGHTED_BODYWEIGHT_TEMPLATES)
_WEIGHTED_VARIANT_FOLDED = {_fold_identity(k): v for k, v in WEIGHTED_VARIANT_OF.items()}


def is_reps_only(original_name: str | None, bodyweight_load: str | None) -> bool:
    """Упражнение своим весом без доп. веса: вес не вводится, только повторы.

    По `bodyweight_load` (у своих упражнений по умолчанию 'none' — обычное
    железо, вес вводится) и по идентичности каталога: «… с весом» из
    WEIGHTED_BODYWEIGHT_TEMPLATES вес принимают как добавку к весу тела.
    """
    if (bodyweight_load or "none") == "none":
        return False
    return _fold_identity(original_name or "") not in _WEIGHTED_BW_FOLDED


def is_weighted_bodyweight(original_name: str | None) -> bool:
    """Вариант своего веса с довеском из каталога («Подтягивания с весом»)."""
    return _fold_identity(original_name or "") in _WEIGHTED_BW_FOLDED


def exercise_is_reps_only(row) -> bool:
    """`is_reps_only` над строкой exercises (sqlite3.Row или dict)."""
    if row is None:
        return False
    return is_reps_only(row["original_name"], row["bodyweight_load"])


def weighted_variant_for(original_name: str | None) -> str | None:
    """Каноничное имя варианта «с весом» для упражнения своим весом, или None."""
    return _WEIGHTED_VARIANT_FOLDED.get(_fold_identity(original_name or ""))


def reps_only_weight_refusal(original_name: str | None, lang: str) -> str:
    """Отказ на вес в упражнении «только повторы» — голосом тренера, на `lang`:
    что не так и что сделать (повторы числом; с поясом — вариант «с весом»
    из каталога, его имя на языке атлета). Один текст у бота и у /v1."""
    variant = weighted_variant_for(original_name)
    if variant is None:
        return i18n.t_in(lang, "workout.reps_only_weight")
    return i18n.t_in(
        lang, "workout.reps_only_weight_variant", variant=localized_exercise_name(variant, lang)
    )


def progression_kind(identity: str | None) -> str:
    """Вид нагрузки по идентичности шаблона (original_name). Не из каталога —
    "weight": своё упражнение атлета ведёт себя как раньше."""
    return _KIND_BY_IDENTITY.get(_fold_identity(identity or ""), "weight")


def progression_kind_for_name(name: str | None) -> str:
    """То же по имени, как его прислала модель: каноничное русское или
    показанное на языке атлета («Pull-Ups» → «Подтягивания»)."""
    kind = progression_kind(name)
    if kind != "weight":
        return kind
    canonical = canonical_exercise_name(name or "")
    return progression_kind(canonical) if canonical else "weight"


# (group_name, exercise_name) — group_name must match a MUSCLE_GROUP_PRESETS name.
# Стандартные названия упражнений Hevy → идентичность шаблона каталога.
# Импорт сверяет имя из файла с этим словарём раньше модели
# (handlers.csv_import.match_exercise_names): бесплатно, одинаково при каждом
# импорте и без ошибок угадывания. Здесь только пары, где Hevy однозначно
# называет то же движение, снаряд и позицию, что и шаблон; где Hevy молчит о
# позиции, а каталог её различает, выбор сделан один раз руками — «Shoulder
# Press (Dumbbell)» в Hevy сидя (решение владельца). Ключи сравниваются
# без регистра и пробелов по краям (`hevy_catalog_identity`); каждая цель
# обязана быть шаблоном каталога — это держит тест.
HEVY_CATALOG_ALIASES = {
    "Bench Press (Barbell)": "Жим штанги лёжа",
    "Bench Press (Dumbbell)": "Жим гантелей лёжа",
    "Incline Bench Press (Barbell)": "Жим штанги на наклонной скамье",
    "Incline Bench Press (Dumbbell)": "Жим гантелей на наклонной скамье",
    "Decline Bench Press (Barbell)": "Жим штанги на наклонной скамье вниз головой",
    "Bench Press (Smith Machine)": "Жим лёжа в Смите",
    "Bench Press - Close Grip (Barbell)": "Жим штанги узким хватом лёжа",
    "Chest Press (Machine)": "Жим в тренажёре",
    "Chest Fly (Dumbbell)": "Разведение гантелей лёжа",
    "Butterfly (Pec Deck)": "Сведение рук в тренажёре «бабочка»",
    "Chest Dip": "Отжимания на брусьях",
    "Triceps Dip": "Отжимания на брусьях на трицепс",
    "Shoulder Press (Dumbbell)": "Жим гантелей сидя",
    "Seated Shoulder Press (Machine)": "Жим в тренажёре на плечи",
    "Overhead Press (Barbell)": "Жим штанги стоя",
    "Seated Overhead Press (Barbell)": "Жим штанги сидя",
    "Arnold Press (Dumbbell)": "Жим Арнольда",
    "Lateral Raise (Dumbbell)": "Разведение гантелей в стороны",
    "Lateral Raise (Cable)": "Махи в кроссовере",
    "Front Raise (Dumbbell)": "Подъём гантелей перед собой",
    "Rear Delt Reverse Fly (Dumbbell)": "Разведение гантелей в наклоне",
    "Rear Delt Reverse Fly (Machine)": "Обратные разведения в тренажёре",
    "Upright Row (Barbell)": "Тяга штанги к подбородку",
    "Lat Pulldown (Cable)": "Тяга верхнего блока",
    "Straight Arm Lat Pulldown (Cable)": "Пулловер на верхнем блоке",
    "Pull Up": "Подтягивания",
    "Chin Up": "Подтягивания обратным хватом",
    "Bent Over Row (Barbell)": "Тяга штанги в наклоне",
    "Dumbbell Row": "Тяга гантели в наклоне",
    "Seated Cable Row - V Grip (Cable)": "Тяга нижнего блока",
    "T Bar Row": "Тяга Т-грифа",
    "Deadlift (Barbell)": "Становая тяга",
    "Sumo Deadlift": "Становая тяга сумо",
    "Romanian Deadlift (Barbell)": "Румынская тяга",
    "Back Extension (Hyperextension)": "Гиперэкстензия",
    "Squat (Barbell)": "Присед со штангой",
    "Front Squat": "Фронтальный присед",
    "Goblet Squat": "Присед с гирей у груди",
    "Hack Squat (Machine)": "Гак-присед",
    "Leg Press (Machine)": "Жим ногами",
    "Bulgarian Split Squat": "Болгарские выпады",
    "Leg Extension (Machine)": "Разгибание ног в тренажёре",
    "Lying Leg Curl (Machine)": "Сгибание ног в тренажёре",
    "Seated Leg Curl (Machine)": "Сгибание ног сидя в тренажёре",
    "Hip Thrust (Barbell)": "Хип-траст со штангой",
    "Seated Calf Raise": "Подъём на носки сидя",
    "Bicep Curl (Barbell)": "Подъём штанги на бицепс",
    "Bicep Curl (Dumbbell)": "Подъём гантелей на бицепс",
    "EZ Bar Biceps Curl": "Подъём EZ-штанги на бицепс",
    "Hammer Curl (Dumbbell)": "Подъём гантелей на бицепс молотом",
    "Preacher Curl (Barbell)": "Подъём на бицепс на скамье Скотта",
    "Triceps Pushdown": "Разгибание на трицепс на блоке",
    "Triceps Rope Pushdown": "Разгибание на трицепс на блоке с канатом",
    "Overhead Triceps Extension (Cable)": "Разгибание на трицепс из-за головы на блоке",
    "Skullcrusher (Dumbbell)": "Французский жим с гантелями",
    # Кардио (CARDIO_TEMPLATES). Hevy «Cycling» — велосипед на улице, его
    # шаблона нет: остаётся своим кардио-упражнением.
    "Treadmill": "Бег на дорожке",
    "Running": "Бег на улице",
    "Elliptical Trainer": "Эллипс",
    "Rowing Machine": "Гребной тренажёр",
    "Jump Rope": "Скакалка",
    # Те же движения именами Strong (словарь Hevy сверяется с любым файлом).
    "Running (Treadmill)": "Бег на дорожке",
    "Cycling (Indoor)": "Велотренажёр",
    "Rowing (Machine)": "Гребной тренажёр",
    # Добавлены вместе с шаблонами (тренажёры, свой вес, функционал, кардио)
    "Pull Up (Assisted)": "Подтягивания в гравитроне",
    "Chest Dip (Assisted)": "Отжимания на брусьях в гравитроне",
    "Glute Kickback (Machine)": "Отведение ноги назад в тренажёре",
    "Lateral Raise (Machine)": "Махи в стороны в тренажёре",
    "Leg Press Horizontal (Machine)": "Горизонтальный жим ногами",
    "Back Extension (Machine)": "Разгибание спины в тренажёре",
    "Single Leg Press (Machine)": "Жим ногами одной ногой",
    "Walking Lunge (Dumbbell)": "Выпады в ходьбе с гантелями",
    "Incline Dumbbell Y-Raise": "Y-подъём на наклонной скамье",
    "Pendlay Row (Barbell)": "Тяга Пендли",
    "Sissy Squat (Weighted)": "Сисси-присед",
    "Nordic Hamstrings Curls": "Нордические сгибания",
    "Deadlift (Dumbbell)": "Становая тяга с гантелями",
    "Burpee": "Берпи",
    "Dead Hang": "Мёртвый вис",
    "Wall Sit": "Стульчик у стены",
    "Toes to Bar": "Ноги к перекладине",
    "L-Sit Hold": "Уголок",
    "Pistol Squat": "Пистолетик",
    "Lateral Band Walks": "Шаги в сторону с резинкой",
    "Mountain Climber": "Скалолаз",
    "Farmers Walk": "Ходьба фермера",
    "Kettlebell Swing": "Свинги с гирей двумя руками",
    "Thruster (Barbell)": "Трастер со штангой",
    "Stair Machine": "Степпер",
    "Ski Erg": "Лыжный тренажёр",
    "Battle Ropes": "Канаты",
}

_HEVY_ALIASES_BY_FOLD = {name.strip().lower(): target for name, target in HEVY_CATALOG_ALIASES.items()}


def hevy_catalog_identity(name: str) -> "str | None":
    """Идентичность шаблона каталога для стандартного названия Hevy или None."""
    return _HEVY_ALIASES_BY_FOLD.get((name or "").strip().lower())


# Стандартные названия Lyfta → идентичность шаблона каталога. Lyfta берёт
# имена из ExerciseDB: снаряд впереди («Dumbbell Incline Bench Press», «Lever
# Leg Extension», «Cable Seated Row»), у базовых штанговых снаряд опущен
# («Bench Press», «Incline Bench Press» — штанга). Правило то же, что у Hevy:
# только пары, где имя однозначно называет движение, снаряд и позицию шаблона;
# сомнительное («Squat», «Air Bike», «Lever Seated Row») сюда не попадает и
# решается резолвером или человеком (needs_choice). Имена, которые и так
# совпадают с английским именем шаблона («Barbell Full Squat», «Leg Press»),
# сюда не пишутся — их находит обычный поиск по каталогу. Словарь работает
# только для файла Lyfta (`import_catalog_identity(..., source="lyfta")`): в
# чужой таблице короткое «Bench Press» остаётся вопросом человеку. Ключи сравниваются
# без регистра, дефис равен пробелу (`lyfta_catalog_identity`); каждая цель
# обязана быть шаблоном каталога — это держит тест.
LYFTA_CATALOG_ALIASES = {
    # Грудь
    "Bench Press": "Жим штанги лёжа",
    "Incline Bench Press": "Жим штанги на наклонной скамье",
    "Barbell Incline Bench Press": "Жим штанги на наклонной скамье",
    "Decline Bench Press": "Жим штанги на наклонной скамье вниз головой",
    "Barbell Decline Bench Press": "Жим штанги на наклонной скамье вниз головой",
    "Barbell Wide Bench Press": "Жим штанги лёжа широким хватом",
    "Dumbbell Incline Bench Press": "Жим гантелей на наклонной скамье",
    "Dumbbell Decline Bench Press": "Жим гантелей на наклонной скамье вниз головой",
    "Smith Bench Press": "Жим лёжа в Смите",
    "Smith Incline Bench Press": "Жим в Смите на наклонной скамье",
    "Smith Decline Bench Press": "Жим в Смите вниз головой",
    "Lever Chest Press": "Жим в тренажёре",
    "Lever Seated Chest Press": "Жим в тренажёре",
    "Lever Incline Chest Press": "Жим в тренажёре на наклонной скамье",
    "Lever Decline Chest Press": "Жим в тренажёре вниз головой",
    "Push Up": "Отжимания от пола",
    "Chest Dip": "Отжимания на брусьях",
    "Weighted Chest Dip": "Отжимания на брусьях с весом",
    "Lever Seated Fly": "Сведение рук в тренажёре «бабочка»",
    "Lever Pec Deck Fly": "Сведение рук в тренажёре «бабочка»",
    "Dumbbell Incline Fly": "Разведение гантелей на наклонной скамье",
    "Dumbbell Decline Fly": "Разведение гантелей лёжа вниз головой",
    "Cable Cross Over Variation": "Сведение рук в кроссовере",
    "Cable Low Fly": "Сведение рук в кроссовере снизу вверх",
    "Barbell Bench Floor Press": "Жим штанги лёжа на полу",
    # Трицепс
    "Close Grip Bench Press": "Жим штанги узким хватом лёжа",
    "Barbell Close Grip Bench Press": "Жим штанги узким хватом лёжа",
    "Smith Close Grip Bench Press": "Жим узким хватом лёжа в Смите",
    "Triceps Dip": "Отжимания на брусьях на трицепс",
    "Bench Dip": "Обратные отжимания от скамьи",
    "Cable Pushdown": "Разгибание на трицепс на блоке",
    "Cable Triceps Pushdown": "Разгибание на трицепс на блоке",
    "Cable Pushdown (With Rope Attachment)": "Разгибание на трицепс на блоке с канатом",
    "Cable Rope Pushdown": "Разгибание на трицепс на блоке с канатом",
    "Cable Triceps Pushdown (V Bar)": "Разгибание на трицепс на блоке с V-рукояткой",
    "Cable Reverse Grip Triceps Pushdown": "Разгибание на трицепс на блоке обратным хватом",
    "Cable Overhead Triceps Extension": "Разгибание на трицепс из-за головы на блоке",
    "Cable Rope Overhead Triceps Extension": "Разгибание на трицепс из-за головы на блоке",
    "Dumbbell Lying Triceps Extension": "Французский жим с гантелями",
    "Ez Barbell Lying Triceps Extension": "Французский жим",
    "Dumbbell Kickback": "Разгибание руки с гантелью в наклоне",
    "Dumbbell Standing Triceps Extension": "Разгибание гантели за головой",
    "Lever Triceps Extension": "Разгибание на трицепс в тренажёре",
    "Close Grip Push Up": "Отжимания узким хватом",
    # Бицепс
    "Ez Barbell Curl": "Подъём EZ-штанги на бицепс",
    "Dumbbell Biceps Curl": "Подъём гантелей на бицепс",
    "Dumbbell Bicep Curl": "Подъём гантелей на бицепс",
    "Dumbbell Hammer Curl": "Подъём гантелей на бицепс молотом",
    "Dumbbell Incline Curl": "Подъём гантелей на бицепс на наклонной скамье",
    "Dumbbell Incline Biceps Curl": "Подъём гантелей на бицепс на наклонной скамье",
    "Dumbbell Concentration Curl": "Концентрированный подъём на бицепс",
    "Barbell Preacher Curl": "Подъём на бицепс на скамье Скотта",
    "Lever Preacher Curl": "Сгибание рук в тренажёре Скотта",
    "Cable Curl": "Сгибание рук в блоке",
    "Cable Biceps Curl": "Сгибание рук в блоке",
    "Cable Hammer Curl (With Rope)": "Сгибание рук на бицепс с канатом в кроссовере",
    "Barbell Reverse Curl": "Сгибание рук на бицепс обратным хватом",
    "Dumbbell Zottman Curl": "Сгибания Зоттмана",
    "Barbell Drag Curl": "Подъём штанги вдоль корпуса",
    "Dumbbell Seated Curl": "Подъём гантелей на бицепс сидя",
    "Dumbbell Alternate Bicep Curl": "Подъём гантелей на бицепс поочерёдно",
    "Zercher Squat": "Присед Зерхера",
    "Power Clean": "Взятие штанги на грудь",
    "Push Press": "Швунг жимовой",
    # Плечи
    "Barbell Standing Military Press": "Жим штанги стоя",
    "Barbell Military Press": "Жим штанги стоя",
    "Military Press": "Жим штанги стоя",
    "Barbell Seated Overhead Press": "Жим штанги сидя",
    "Barbell Seated Military Press": "Жим штанги сидя",
    "Dumbbell Seated Shoulder Press": "Жим гантелей сидя",
    "Dumbbell Standing Overhead Press": "Жим гантелей стоя",
    "Dumbbell Standing Shoulder Press": "Жим гантелей стоя",
    "Dumbbell Arnold Press": "Жим Арнольда",
    "Lever Shoulder Press": "Жим в тренажёре на плечи",
    "Lever Seated Shoulder Press": "Жим в тренажёре на плечи",
    "Smith Standing Military Press": "Жим в Смите стоя",
    "Cable One Arm Lateral Raise": "Махи в кроссовере",
    "Barbell Upright Row": "Тяга штанги к подбородку",
    "Dumbbell Rear Fly": "Разведение гантелей в наклоне",
    "Dumbbell Rear Delt Fly": "Разведение гантелей в наклоне",
    "Lever Seated Reverse Fly": "Обратные разведения в тренажёре",
    "Lever Reverse Fly": "Обратные разведения в тренажёре",
    "Cable Rear Delt Row (With Rope)": "Тяга каната на заднюю дельту",
    "Cable Face Pull": "Тяга к лицу",
    "Lever Shrug": "Шраги в рычажном тренажёре",
    # Спина
    "Pull Up": "Подтягивания",
    "Chin Up": "Подтягивания обратным хватом",
    "Weighted Pull Up": "Подтягивания с весом",
    "Cable Pulldown": "Тяга верхнего блока",
    "Cable Lat Pulldown": "Тяга верхнего блока",
    "Cable Bar Lateral Pulldown": "Тяга верхнего блока",
    "Cable Wide Grip Lat Pulldown": "Тяга верхнего блока",
    "Cable Underhand Pulldown": "Тяга верхнего блока обратным хватом",
    "Cable Close Grip Lat Pulldown": "Тяга верхнего блока узким хватом",
    "Cable Lateral Pulldown With V Bar": "Тяга верхнего блока V-рукояткой",
    "Cable One Arm Lat Pulldown": "Тяга верхнего блока одной рукой",
    "Cable Straight Arm Pulldown": "Пулловер на верхнем блоке",
    "Cable Seated Row": "Тяга нижнего блока",
    "Cable Low Seated Row": "Тяга нижнего блока",
    "Cable One Arm Seated Row": "Тяга нижнего блока одной рукой",
    "Barbell Bent Over Row": "Тяга штанги в наклоне",
    "Barbell Reverse Grip Bent Over Row": "Тяга штанги в наклоне обратным хватом",
    "Dumbbell One Arm Bent Over Row": "Тяга гантели в наклоне",
    "Dumbbell One Arm Row": "Тяга гантели в наклоне",
    "Dumbbell Bent Over Row": "Тяга двух гантелей в наклоне",
    "Dumbbell Incline Row": "Тяга гантелей лёжа на наклонной скамье",
    "Lever T Bar Row": "Тяга Т-грифа",
    "Smith Bent Over Row": "Тяга в Смите в наклоне",
    "Deadlift": "Становая тяга",
    "Barbell Sumo Deadlift": "Становая тяга сумо",
    "Barbell Romanian Deadlift": "Румынская тяга",
    "Barbell Stiff Leg Deadlift": "Тяга на прямых ногах",
    "Dumbbell Stiff Leg Deadlift": "Тяга на прямых ногах с гантелями",
    "Barbell Rack Pull": "Тяга с плинтов",
    "Barbell Bent Arm Pullover": "Пулловер со штангой",
    # Ноги
    "Barbell Front Squat": "Фронтальный присед",
    "Smith Squat": "Присед в Смите",
    "Smith Full Squat": "Присед в Смите",
    "Sled 45° Leg Press": "Жим ногами",
    "Sled 45 Leg Press": "Жим ногами",
    "Sled Hack Squat": "Гак-присед",
    "Lever Hack Squat": "Гак-присед",
    "Dumbbell Lunge": "Выпады с гантелями",
    "Barbell Lunge": "Выпады со штангой",
    "Dumbbell Step Up": "Зашагивания на платформу",
    "Barbell Step Up": "Зашагивания на платформу со штангой",
    "Dumbbell Bulgarian Split Squat": "Болгарские выпады",
    "Dumbbell Goblet Squat": "Присед с гирей у груди",
    "Kettlebell Goblet Squat": "Присед с гирей у груди",
    "Lever Leg Extension": "Разгибание ног в тренажёре",
    "Lever Lying Leg Curl": "Сгибание ног в тренажёре",
    "Lever Seated Leg Curl": "Сгибание ног сидя в тренажёре",
    "Lever Seated Hip Abduction": "Разведение ног в тренажёре",
    "Lever Seated Hip Adduction": "Сведение ног в тренажёре",
    "Lever Standing Calf Raise": "Подъём на носки стоя",
    "Lever Seated Calf Raise": "Подъём на носки сидя",
    "Barbell Standing Calf Raise": "Подъём на носки со штангой стоя",
    "Dumbbell Standing Calf Raise": "Подъём на носки с гантелями стоя",
    "Barbell Good Morning": "Гудморнинг",
    "Barbell Box Squat": "Присед на ящик со штангой",
    "Barbell Wide Squat": "Присед с широкой постановкой ног",
    "Barbell Narrow Stance Squat": "Присед с узкой постановкой ног",
    "Cable Pull Through": "Тяга каната между ног на блоке",
    "Cable Kickback": "Отведение ноги в кроссовере",
    # Пресс
    "Crunch Floor": "Скручивания",
    "Cable Kneeling Crunch": "Скручивания в блоке",
    "Lying Leg Raise Flat Bench": "Подъём ног лёжа",
    "Front Plank": "Планка",
    "Wheel Rollerout": "Колесо для пресса",
    "Lever Seated Crunch": "Пресс в тренажёре",
    # Кардио. «Walking on Treadmill» сюда не идёт: шаблон «Ходьба в гору на
    # дорожке» — это наклон, а у Lyfta просто ходьба; остаётся своим
    # кардио-упражнением (seed_data.CARDIO_NAME_RE).
    "Run on Treadmill": "Бег на дорожке",
}


def _fold_lyfta(name: str) -> str:
    return " ".join((name or "").replace("-", " ").lower().split())


_LYFTA_ALIASES_BY_FOLD = {_fold_lyfta(name): target for name, target in LYFTA_CATALOG_ALIASES.items()}


def lyfta_catalog_identity(name: str) -> "str | None":
    """Идентичность шаблона каталога для стандартного названия Lyfta или None
    («Lever Leg Extension» → «Разгибание ног в тренажёре»)."""
    return _LYFTA_ALIASES_BY_FOLD.get(_fold_lyfta(name))


# Разговорные имена из заметок и своих таблиц → идентичность шаблона каталога.
# Бесплатный резолвер сам их не доводит: в одном слове «присед» или «squat»
# похожих шаблонов десяток, а угадывать «вперёд» по одному слову он не берётся;
# модель сопоставления при этом может быть не уверена или выключена (HARD-стоп,
# нет ключа) — и «жим/присед», а потом «bench/squat» тихо становились четырьмя
# упражнениями. Здесь только имена, которыми в зале без уточнения называют одно
# движение со штангой: присед, становая, армейский, хип-траст, верхний блок.
# Вне словаря нарочно: голые «жим» и «тяга» (движений десятки), «жим лёжа»,
# «bench», «Bench Press» (это и гантели, и Смит — вопрос человеку, держат
# тесты test_api_v1_import_matching; связь «жим»↔«bench» у своих упражнений
# без идентичности находит резолвер, handlers.csv_import._SharedTemplates),
# «ягодичный мост» (в каталоге и мостик своим весом, и со штангой). Пара
# ложится как `catalog_match` в предпросмотре — галочку можно снять. Ключи
# сравниваются без регистра, ё = е, дефис и точка — как пробел
# (`colloquial_catalog_identity`); каждая цель обязана быть шаблоном каталога —
# это держит тест.
COLLOQUIAL_CATALOG_ALIASES = {
    # Присед
    "присед": "Присед со штангой",
    "приседы": "Присед со штангой",
    "приседания": "Присед со штангой",
    "приседания со штангой": "Присед со штангой",
    "squat": "Присед со штангой",
    "squats": "Присед со штангой",
    "back squat": "Присед со штангой",
    # Становая
    "становая": "Становая тяга",
    "становуха": "Становая тяга",
    "deadlift": "Становая тяга",
    "deadlifts": "Становая тяга",
    # Жим лёжа
    "жим лёжа со штангой": "Жим штанги лёжа",
    # Жим стоя
    "армейский жим": "Жим штанги стоя",
    "армейский": "Жим штанги стоя",
    "ohp": "Жим штанги стоя",
    # Верхний блок
    "тяга верх блока": "Тяга верхнего блока",
    "верхний блок": "Тяга верхнего блока",
    "lat pulldown": "Тяга верхнего блока",
    "lat pull down": "Тяга верхнего блока",
    # Хип-траст
    "хип траст": "Хип-траст со штангой",
    "хиптраст": "Хип-траст со штангой",
    "hip thrust": "Хип-траст со штангой",
    "hip thrusts": "Хип-траст со штангой",
}


def _fold_colloquial(name: str) -> str:
    return " ".join(re.sub(r"[-.,]", " ", (name or "").lower().replace("ё", "е")).split())


_COLLOQUIAL_ALIASES_BY_FOLD = {
    _fold_colloquial(name): target for name, target in COLLOQUIAL_CATALOG_ALIASES.items()
}


def colloquial_catalog_identity(name: str) -> "str | None":
    """Идентичность шаблона каталога для разговорного имени или None
    («Присед» → «Присед со штангой», «тяга верх. блока» → «Тяга верхнего блока»)."""
    return _COLLOQUIAL_ALIASES_BY_FOLD.get(_fold_colloquial(name))


def import_catalog_identity(name: str, source: "str | None" = None) -> "str | None":
    """Идентичность шаблона каталога по стандартному имени чужого трекера или
    None. Словарь Hevy — всегда (его имена со снарядом в скобках ни с чем не
    спутать), словарь Lyfta — только для файла Lyfta (`source="lyfta"`): там
    «Bench Press» без снаряда — штанга, а в своей таблице атлета то же
    «Bench Press» может значить и гантели, и решает человек (needs_choice).
    Разговорные имена («присед», «squat», «становая») — у всех, кроме файла
    Lyfta: его имена из ExerciseDB, и голое «Squat» там своё движение, а не
    штанга (словарь Lyfta нарочно его не берёт)."""
    if source == "lyfta":
        return hevy_catalog_identity(name) or lyfta_catalog_identity(name)
    return hevy_catalog_identity(name) or colloquial_catalog_identity(name)


EXERCISE_TEMPLATES = [
    # ---------- Грудь ----------
    ("Грудь", "Жим штанги лёжа"),
    ("Грудь", "Жим штанги на наклонной скамье"),
    ("Грудь", "Жим штанги на наклонной скамье вниз головой"),
    ("Грудь", "Жим гантелей лёжа"),
    ("Грудь", "Жим гантелей на наклонной скамье"),
    ("Грудь", "Жим гантелей на наклонной скамье вниз головой"),
    ("Грудь", "Жим в тренажёре"),
    ("Грудь", "Жим в тренажёре Хаммер"),
    ("Грудь", "Отжимания от пола"),
    ("Грудь", "Отжимания на брусьях"),
    ("Грудь", "Сведение рук в кроссовере"),
    ("Грудь", "Сведение рук в тренажёре «бабочка»"),
    ("Грудь", "Разведение гантелей лёжа"),
    ("Грудь", "Разведение гантелей на наклонной скамье"),
    ("Грудь", "Жим на блоках сидя"),
    ("Грудь", "Жим на блоках на наклонной скамье"),
    ("Грудь", "Жим лёжа в Смите"),
    ("Грудь", "Жим в Смите на наклонной скамье"),
    ("Грудь", "Жим штанги лёжа широким хватом"),
    ("Грудь", "Жим гантелей лёжа нейтральным хватом"),
    ("Грудь", "Жим гантелей на наклонной скамье нейтральным хватом"),
    ("Грудь", "Жим в тренажёре на наклонной скамье"),
    ("Грудь", "Жим в тренажёре вниз головой"),
    ("Грудь", "Разведение рук на блоках лёжа"),
    ("Грудь", "Сведение рук в кроссовере снизу вверх"),
    ("Грудь", "Разведение рук на блоках на наклонной скамье"),
    ("Грудь", "Отжимания с ногами на возвышении"),
    ("Грудь", "Жим штанги лёжа на полу"),
    ("Грудь", "Жим в Смите вниз головой"),
    ("Грудь", "Жим гантели лёжа одной рукой"),
    ("Грудь", "Разведение гантелей лёжа вниз головой"),
    ("Грудь", "Разведение гантели лёжа одной рукой"),
    ("Грудь", "Сведение рук в кроссовере одной рукой"),
    ("Грудь", "Жим на блоке стоя"),
    ("Грудь", "Жим штанги вниз головой широким хватом"),
    ("Грудь", "Отжимания от возвышения"),
    ("Грудь", "Отжимания широким хватом"),
    ("Грудь", "Отжимания на петлях"),
    ("Грудь", "Жим блина Свенда"),
    ("Грудь", "Жим штанги лёжа с упоров"),
    ("Грудь", "Круги гантелями лёжа"),
    ("Грудь", "Жим гантелей лёжа на полу"),
    ("Грудь", "Отжимания на брусьях с весом"),
    ("Грудь", "Отжимания на брусьях в гравитроне"),
    # ---------- Трицепс ----------
    ("Трицепс", "Жим штанги узким хватом лёжа"),
    ("Трицепс", "Французский жим"),
    ("Трицепс", "Французский жим с гантелями"),
    ("Трицепс", "Разгибание на трицепс на блоке"),
    ("Трицепс", "Разгибание на трицепс на блоке с канатом"),
    ("Трицепс", "Разгибание на трицепс на блоке обратным хватом"),
    ("Трицепс", "Разгибание на трицепс из-за головы на блоке"),
    ("Трицепс", "Разгибание на трицепс в кроссовере одной рукой"),
    ("Трицепс", "Разгибание гантели за головой"),
    ("Трицепс", "Разгибание гантели из-за головы сидя"),
    ("Трицепс", "Разгибание руки с гантелью в наклоне"),
    ("Трицепс", "Отжимания узким хватом"),
    ("Трицепс", "Обратные отжимания от скамьи"),
    ("Трицепс", "Разгибание на трицепс на блоке с V-рукояткой"),
    ("Трицепс", "Жим гантелей узким хватом лёжа"),
    ("Трицепс", "Жим узким хватом лёжа в Смите"),
    ("Трицепс", "Джей-эм жим"),
    ("Трицепс", "Отжимания на брусьях в тренажёре"),
    ("Трицепс", "Отжимания на брусьях на трицепс"),
    ("Трицепс", "Французский жим EZ-грифом на наклонной скамье вниз головой"),
    ("Трицепс", "Французский жим на наклонной скамье"),
    ("Трицепс", "Разгибание штанги из-за головы стоя"),
    ("Трицепс", "Французский жим на блоке лёжа"),
    ("Трицепс", "Разгибание на трицепс в тренажёре"),
    ("Трицепс", "Тейт-пресс"),
    ("Трицепс", "Разгибание на блоке на наклонной скамье"),
    ("Трицепс", "Французский жим гантелей вниз головой"),
    ("Трицепс", "Разгибание гантели из-за головы одной рукой"),
    ("Трицепс", "Разгибание на блоке стоя на коленях"),
    ("Трицепс", "Разгибание на нижнем блоке"),
    ("Трицепс", "Разгибание одной рукой на нижнем блоке"),
    ("Трицепс", "Разгибание гантелей в наклоне сидя"),
    ("Трицепс", "Жим EZ-грифа узким хватом лёжа"),
    ("Трицепс", "Французский жим с весом тела"),
    ("Трицепс", "Жим штанги обратным хватом лёжа"),
    ("Трицепс", "Отжимания узким хватом на гантели"),
    # ---------- Бицепс ----------
    ("Бицепс", "Подъём штанги на бицепс"),
    ("Бицепс", "Подъём EZ-штанги на бицепс"),
    ("Бицепс", "Подъём гантелей на бицепс"),
    ("Бицепс", "Подъём гантелей на бицепс молотом"),
    ("Бицепс", "Подъём гантелей на бицепс на наклонной скамье"),
    ("Бицепс", "Концентрированный подъём на бицепс"),
    ("Бицепс", "Подъём на бицепс на скамье Скотта"),
    ("Бицепс", "Подъём на бицепс в тренажёре"),
    ("Бицепс", "Сгибание рук в блоке"),
    ("Бицепс", "Сгибание рук на бицепс с канатом в кроссовере"),
    ("Бицепс", "Сгибание рук на бицепс обратным хватом"),
    ("Бицепс", "Подъём гантелей молотом поочерёдно"),
    ("Бицепс", "Подъём гантелей молотом через корпус"),
    ("Бицепс", "Сгибание рук на скамье Скотта в блоке"),
    ("Бицепс", "Подъём EZ-штанги на бицепс узким хватом"),
    ("Бицепс", "Подъём штанги на бицепс широким хватом"),
    ("Бицепс", "Подъём гантелей на бицепс сидя"),
    ("Бицепс", "Подъём гантелей на бицепс поочерёдно"),
    ("Бицепс", "Подъём гантелей молотом на наклонной скамье"),
    ("Бицепс", "Сгибания Зоттмана"),
    ("Бицепс", "Сгибания «паук» с EZ-грифом"),
    ("Бицепс", "Сгибание рук в тренажёре Скотта"),
    ("Бицепс", "Сгибание руки в кроссовере стоя"),
    ("Бицепс", "Подъём гантели на бицепс на скамье Скотта одной рукой"),
    ("Бицепс", "Подъём гантелей на наклонной скамье поочерёдно"),
    ("Бицепс", "Концентрированный подъём стоя"),
    ("Бицепс", "Сгибание рук на блоке лёжа"),
    ("Бицепс", "Сгибание рук на блоках над головой"),
    ("Бицепс", "Сгибание рук обратным хватом на блоке"),
    ("Бицепс", "Подъём EZ-штанги обратным хватом на скамье Скотта"),
    ("Бицепс", "Подъём гантелей обратным хватом"),
    ("Бицепс", "Молот на скамье Скотта"),
    ("Бицепс", "Подъём гантелей на скамье Скотта двумя руками"),
    ("Бицепс", "Подъём штанги на бицепс узким хватом"),
    ("Бицепс", "Подъём штанги вдоль корпуса"),
    ("Бицепс", "Подъём гантелей лёжа на наклонной скамье грудью"),
    # ---------- Плечи ----------
    ("Плечи", "Жим штанги стоя"),
    ("Плечи", "Швунг жимовой"),
    ("Плечи", "Жим гантелей сидя"),
    ("Плечи", "Жим гантелей стоя"),
    ("Плечи", "Жим Арнольда"),
    ("Плечи", "Жим в тренажёре на плечи"),
    ("Плечи", "Разведение гантелей в стороны"),
    ("Плечи", "Махи в кроссовере"),
    ("Плечи", "Подъём гантелей перед собой"),
    ("Плечи", "Подъём штанги перед собой"),
    ("Плечи", "Тяга штанги к подбородку"),
    ("Плечи", "Разведение гантелей в наклоне"),
    ("Плечи", "Обратные разведения в тренажёре"),
    ("Плечи", "Тяга к лицу"),
    ("Плечи", "Жим штанги сидя"),
    ("Плечи", "Жим гантели одной рукой"),
    ("Плечи", "Жим в Смите стоя"),
    ("Плечи", "Жим гантелей стоя поочерёдно"),
    ("Плечи", "Жим гантелей стоя нейтральным хватом"),
    ("Плечи", "Жим на блоке сидя"),
    ("Плечи", "Разведение гантелей в стороны сидя"),
    ("Плечи", "Разведение гантели в сторону одной рукой"),
    ("Плечи", "Обратное разведение в кроссовере"),
    ("Плечи", "Разведение гантелей в наклоне сидя"),
    ("Плечи", "Подъём руки перед собой на блоке"),
    ("Плечи", "Жим штанги из-за головы стоя"),
    ("Плечи", "Тяга гантелей к подбородку"),
    ("Плечи", "Тяга к подбородку на блоке"),
    ("Плечи", "Жим на блоке стоя на плечи"),
    ("Плечи", "Разведение на блоке сидя"),
    ("Плечи", "Разведение в наклоне на нижнем блоке"),
    ("Плечи", "Разведение гантелей лёжа на заднюю дельту"),
    ("Плечи", "Разведение гантелей в наклоне с упором головы на скамью"),
    ("Плечи", "Разведение гантели лёжа на боку"),
    ("Плечи", "Подъём блина перед собой"),
    ("Плечи", "Тяга штанги в наклоне на заднюю дельту"),
    ("Плечи", "Тяга каната на заднюю дельту"),
    ("Плечи", "Наружная ротация плеча с гантелью"),
    ("Плечи", "Наружная ротация плеча на блоке"),
    ("Плечи", "Кубинский жим"),
    ("Плечи", "Подъём гантелей в плоскости лопатки"),
    ("Плечи", "Y-подъём на наклонной скамье"),
    ("Плечи", "Махи в стороны в тренажёре"),
    # ---------- Спина ----------
    ("Спина", "Подтягивания"),
    ("Спина", "Подтягивания обратным хватом"),
    ("Спина", "Тяга верхнего блока"),
    ("Спина", "Тяга верхнего блока обратным хватом"),
    ("Спина", "Тяга верхнего блока узким хватом"),
    ("Спина", "Тяга штанги в наклоне"),
    ("Спина", "Тяга штанги в наклоне обратным хватом"),
    ("Спина", "Тяга Т-грифа"),
    ("Спина", "Тяга гантели в наклоне"),
    ("Спина", "Тяга гантелей лёжа на наклонной скамье"),
    ("Спина", "Шраги лёжа на наклонной скамье"),
    ("Спина", "Тяга нижнего блока"),
    ("Спина", "Тяга в тренажёре Хаммер"),
    ("Спина", "Становая тяга"),
    ("Спина", "Становая тяга сумо"),
    ("Спина", "Гиперэкстензия"),
    ("Спина", "Пулловер"),
    ("Спина", "Тяга с плинтов"),
    ("Спина", "Пулловер на верхнем блоке"),
    ("Спина", "Тяга двух гантелей в наклоне"),
    ("Спина", "Тяга верхнего блока V-рукояткой"),
    ("Спина", "Тяга верхнего блока одной рукой"),
    ("Спина", "Тяга в Смите в наклоне"),
    ("Спина", "Тяга Т-грифа лёжа на груди"),
    ("Спина", "Тяга нижнего блока одной рукой"),
    ("Спина", "Тяга в рычажном тренажёре"),
    ("Спина", "Тяга блока на коленях"),
    ("Спина", "Тяга гантелей в наклоне нейтральным хватом"),
    ("Спина", "Тяга штанги лёжа на наклонной скамье"),
    ("Спина", "Подтягивания параллельным хватом"),
    ("Спина", "Тяга штанги лёжа на скамье"),
    ("Спина", "Становая тяга с дефицитом"),
    ("Спина", "Тяга нижнего блока с возвышения"),
    ("Спина", "Тяга верхнего блока одной рукой на коленях"),
    ("Спина", "Тяга блока «шотган» одной рукой"),
    ("Спина", "Тяга верхнего блока в полной амплитуде"),
    ("Спина", "Тяга верхнего блока за голову"),
    ("Спина", "Австралийские подтягивания"),
    ("Спина", "Тяга на петлях"),
    ("Спина", "Подтягивания с весом"),
    ("Спина", "Подтягивания с резинкой"),
    ("Спина", "Лопаточные подтягивания"),
    ("Спина", "Пулловер со штангой"),
    ("Спина", "Становая тяга с трэп-грифом"),
    ("Спина", "Гиперэкстензия на полу"),
    ("Спина", "Мёртвый вис"),
    ("Спина", "Становая тяга с гантелями"),
    ("Спина", "Тяга Пендли"),
    ("Спина", "Разгибание спины в тренажёре"),
    ("Спина", "Подтягивания в гравитроне"),
    # ---------- Ноги ----------
    ("Ноги", "Присед со штангой"),
    ("Ноги", "Фронтальный присед"),
    ("Ноги", "Присед Зерхера"),
    ("Ноги", "Присед в Смите"),
    ("Ноги", "Жим ногами"),
    ("Ноги", "Гак-присед"),
    ("Ноги", "Выпады с гантелями"),
    ("Ноги", "Выпады со штангой"),
    ("Ноги", "Болгарские выпады"),
    ("Ноги", "Зашагивания на платформу"),
    ("Ноги", "Румынская тяга"),
    ("Ноги", "Взятие штанги на грудь"),
    ("Ноги", "Тяга на прямых ногах"),
    ("Ноги", "Разгибание ног в тренажёре"),
    ("Ноги", "Сгибание ног в тренажёре"),
    ("Ноги", "Сгибание ног сидя в тренажёре"),
    ("Ноги", "Разведение ног в тренажёре"),
    ("Ноги", "Сведение ног в тренажёре"),
    ("Ноги", "Ягодичный мостик"),
    ("Ноги", "Ягодичный мостик со штангой"),
    ("Ноги", "Отведение ноги в кроссовере"),
    ("Ноги", "Подъём на носки стоя"),
    ("Ноги", "Подъём на носки сидя"),
    ("Ноги", "Гудморнинг"),
    ("Ноги", "Хип-траст со штангой"),
    ("Ноги", "Присед с гирей у груди"),
    ("Ноги", "Приседания без веса"),
    ("Ноги", "Выпады в ходьбе со штангой"),
    ("Ноги", "Сгибание ног стоя"),
    ("Ноги", "Обратная гиперэкстензия"),
    ("Ноги", "Жим носками в тренажёре"),
    ("Ноги", "Свинги с гирей одной рукой"),
    ("Ноги", "Присед в полную амплитуду со штангой"),
    ("Ноги", "Присед на ящик со штангой"),
    ("Ноги", "Присед с гантелями"),
    ("Ноги", "Присед с широкой постановкой ног"),
    ("Ноги", "Присед с узкой постановкой ног"),
    ("Ноги", "Гак-присед со штангой за спиной"),
    ("Ноги", "Жим ногами узкой постановкой"),
    ("Ноги", "Обратные выпады с гантелями"),
    ("Ноги", "Зашагивания на платформу со штангой"),
    ("Ноги", "Сплит-присед в Смите"),
    ("Ноги", "Плие-присед с гантелью"),
    ("Ноги", "Присед с гантелями на скамью"),
    ("Ноги", "Тяга на прямых ногах с гантелями"),
    ("Ноги", "Тяга на прямых ногах в Смите"),
    ("Ноги", "Подъём корпуса в глют-хам тренажёре"),
    ("Ноги", "Ягодичный мостик на одной ноге"),
    ("Ноги", "Тяга каната между ног на блоке"),
    ("Ноги", "Подъём на носки со штангой стоя"),
    ("Ноги", "Подъём на носки с гантелями стоя"),
    ("Ноги", "Подъём на носки в Смите"),
    ("Ноги", "Подъём на носки сидя со штангой"),
    ("Ноги", "Разгибание одной ноги в тренажёре"),
    ("Ноги", "Гак-присед в тренажёре узкой постановкой"),
    ("Ноги", "Становая тяга на блоке"),
    ("Ноги", "Обратные выпады со штангой с платформы"),
    ("Ноги", "Выпады в ходьбе без веса"),
    ("Ноги", "Зашагивание с подъёмом колена"),
    ("Ноги", "Подъём на носки сидя с гантелью одной ногой"),
    ("Ноги", "Подъём на носки «ослик»"),
    ("Ноги", "Глют-хам рейз на скамье без тренажёра"),
    ("Ноги", "Румынская тяга на одной ноге с гирей"),
    ("Ноги", "Приведение ноги на блоке"),
    ("Ноги", "Присед лёжа в тренажёре"),
    ("Ноги", "Трастер со штангой"),
    ("Ноги", "Свинги с гирей двумя руками"),
    ("Ноги", "Шаги в сторону с резинкой"),
    ("Ноги", "Пистолетик"),
    ("Ноги", "Стульчик у стены"),
    ("Ноги", "Нордические сгибания"),
    ("Ноги", "Сисси-присед"),
    ("Ноги", "Боковые выпады с гантелями"),
    ("Ноги", "Выпады в ходьбе с гантелями"),
    ("Ноги", "Жим ногами одной ногой"),
    ("Ноги", "Горизонтальный жим ногами"),
    ("Ноги", "Отведение ноги назад в тренажёре"),
    # ---------- Пресс (прямая, косые, кор и антиротация) ----------
    ("Пресс", "Скручивания"),
    ("Пресс", "Скручивания на наклонной скамье"),
    ("Пресс", "Скручивания в блоке"),
    ("Пресс", "Подъём ног в висе"),
    ("Пресс", "Подъём коленей в висе"),
    ("Пресс", "Подъём ног лёжа"),
    ("Пресс", "Планка"),
    ("Пресс", "Боковая планка"),
    ("Пресс", "Велосипедные скручивания"),
    ("Пресс", "Русские повороты"),
    ("Пресс", "Колесо для пресса"),
    ("Пресс", "Обратные скручивания"),
    ("Пресс", "Пресс в тренажёре"),
    ("Пресс", "Жим Палоффа"),
    ("Пресс", "Дровосек в кроссовере"),
    ("Пресс", "Наклоны в сторону с гантелью"),
    ("Пресс", "Мёртвый жук"),
    ("Пресс", "Подъём корпуса из положения лёжа"),
    ("Пресс", "Скручивания сидя на блоке"),
    ("Пресс", "Перекрёстные скручивания"),
    ("Пресс", "Скручивания на косые мышцы на полу"),
    ("Пресс", "Скручивания на косые на наклонной скамье"),
    ("Пресс", "Подтягивание коленей к груди лёжа"),
    ("Пресс", "Наклоны в сторону со штангой"),
    ("Пресс", "Наклоны в сторону на блоке одной рукой"),
    ("Пресс", "Роллаут со штангой"),
    ("Пресс", "Обратные скручивания на наклонной скамье"),
    ("Пресс", "Подъём таза лёжа с согнутыми коленями"),
    ("Пресс", "Скручивания с руками над головой"),
    ("Пресс", "Обратные скручивания на блоке"),
    ("Пресс", "Скручивания с канатом на блоке"),
    ("Пресс", "Скручивания с канатом стоя"),
    ("Пресс", "Складной нож лёжа"),
    ("Пресс", "Русские повороты на блоке"),
    ("Пресс", "Скручивания на косые"),
    ("Пресс", "Повороты со штангой сидя"),
    ("Пресс", "Касания пяток лёжа"),
    ("Пресс", "Подъём каната по диагонали на блоке"),
    ("Пресс", "Повороты с блином"),
    ("Пресс", "Скалолаз"),
    ("Пресс", "Уголок"),
    ("Пресс", "Ноги к перекладине"),
    # ---------- Другое (предплечья, трапеции) ----------
    ("Другое", "Шраги со штангой"),
    ("Другое", "Шраги с гантелями"),
    ("Другое", "Сгибание запястий со штангой"),
    ("Другое", "Разгибание запястий со штангой"),
    ("Другое", "Шраги на блоке"),
    ("Другое", "Шраги со штангой за спиной"),
    ("Другое", "Шраги в рычажном тренажёре"),
    ("Другое", "Сгибание запястий с гантелью сидя"),
    ("Другое", "Разгибание запястий с гантелью сидя"),
    ("Другое", "Сгибание запястий на блоке"),
    ("Другое", "Шраги в Смите за спиной"),
    ("Другое", "Шраги в тренажёре для икр"),
    ("Другое", "Сгибание пальцев со штангой"),
    ("Другое", "Сгибание запястий с гантелью над скамьёй"),
    ("Другое", "Разгибание запястий с гантелью над скамьёй"),
    ("Другое", "Сгибание запястий со штангой за спиной"),
    ("Другое", "Ролл для запястий"),
    ("Другое", "Удержание блинов щипком"),
    ("Другое", "Пронация с гантелью лёжа"),
    ("Другое", "Супинация с гантелью лёжа"),
    ("Другое", "Шея с блином лёжа лицом вниз"),
    ("Другое", "Шея с блином лёжа лицом вверх"),
    ("Другое", "Ходьба фермера"),
    ("Другое", "Берпи"),
    # ---------- Кардио (время и дистанция, CARDIO_TEMPLATE_SLUGS) ----------
    ("Кардио", "Бег на дорожке"),
    ("Кардио", "Бег на улице"),
    ("Кардио", "Велотренажёр"),
    ("Кардио", "Эллипс"),
    ("Кардио", "Гребной тренажёр"),
    ("Кардио", "Ходьба в гору на дорожке"),
    ("Кардио", "Скакалка"),
    ("Кардио", "Канаты"),
    ("Кардио", "Лыжный тренажёр"),
    ("Кардио", "Степпер"),
]

# Четыре базовых движения — идентичности шаблонов каталога (русское имя
# навсегда, см. localized_exercise_name), в том порядке, в каком их называют в
# зале: присед, жим лёжа, становая, жим стоя. По ним экран «🏆 Достижения»
# выбирает, чьи рекорды показать первыми (hall_of_fame_data.headline_lifts).
# Сверка — только по идентичности (`exercises.original_name`), а не по
# показываемому имени: переименованная копия «Становой» остаётся становой, а
# своё упражнение «Присед» без связи с каталогом — нет. Вариации (сумо, Смит,
# с ящика) сюда нарочно не входят: e1RM у них с базовым не сравним.
MAIN_LIFTS: tuple[str, ...] = (
    "Присед со штангой",
    "Жим штанги лёжа",
    "Становая тяга",
    "Жим штанги стоя",
)


def main_lift_identity(original_name: Optional[str]) -> Optional[str]:
    """Какое из MAIN_LIFTS это упражнение — по идентичности, или None.

    `original_name` — русское имя шаблона у копии из каталога; у упражнения,
    заведённого человеком (или импортом) по-английски каталожным именем, там
    лежит английское — его возвращает к русской идентичности
    canonical_exercise_name. Показываемое имя (`display_name`) сюда не
    передаётся никогда: его атлет волен переименовать как угодно.
    """
    if not original_name:
        return None
    folded = original_name.strip().casefold().replace("ё", "е")
    for identity in MAIN_LIFTS:
        if identity.casefold().replace("ё", "е") == folded:
            return identity
    canonical = canonical_exercise_name(original_name)
    return canonical if canonical in MAIN_LIFTS else None



# Самые ходовые упражнения каждой группы — по популярности в обычном зале, от
# самого частого. Своих данных о популярности пока нет (атлетов мало), а
# порядок каталога выше — порядок добавления: становая там тринадцатая в
# «Спине», хип-траст — двадцать третий в «Ногах». Каталог группы и поиск
# показывают сначала этот топ, за ним — остальное в порядке каталога (поздние
# добавки там — нишевые варианты). Имена — идентичность шаблона (русская), так
# что от языка порядок не зависит. Опечатку в имени ловит тест.
CATALOG_POPULAR_FIRST: dict[str, tuple[str, ...]] = {
    "Грудь": (
        "Жим штанги лёжа", "Жим гантелей лёжа", "Жим штанги на наклонной скамье",
        "Жим гантелей на наклонной скамье", "Отжимания на брусьях", "Сведение рук в кроссовере",
        "Сведение рук в тренажёре «бабочка»", "Отжимания от пола", "Разведение гантелей лёжа",
        "Жим в тренажёре", "Жим лёжа в Смите", "Жим в тренажёре Хаммер",
    ),
    "Спина": (
        "Подтягивания", "Тяга верхнего блока", "Становая тяга", "Тяга штанги в наклоне",
        "Тяга гантели в наклоне", "Тяга нижнего блока", "Тяга Т-грифа", "Гиперэкстензия", "Подтягивания в гравитроне",
        "Тяга верхнего блока узким хватом", "Подтягивания обратным хватом",
        "Тяга в тренажёре Хаммер", "Пулловер на верхнем блоке", "Становая тяга сумо",
    ),
    "Ноги": (
        "Присед со штангой", "Жим ногами", "Румынская тяга", "Выпады с гантелями",
        "Болгарские выпады", "Разгибание ног в тренажёре", "Сгибание ног в тренажёре",
        "Хип-траст со штангой", "Гак-присед", "Подъём на носки стоя", "Горизонтальный жим ногами", "Выпады в ходьбе с гантелями",
        "Фронтальный присед",
        "Присед в Смите", "Сгибание ног сидя в тренажёре", "Ягодичный мостик со штангой",
        "Подъём на носки сидя", "Выпады со штангой", "Разведение ног в тренажёре",
        "Сведение ног в тренажёре",
    ),
    "Плечи": (
        "Жим гантелей сидя", "Разведение гантелей в стороны", "Жим штанги стоя", "Тяга к лицу",
        "Разведение гантелей в наклоне", "Махи в кроссовере", "Махи в стороны в тренажёре", "Жим в тренажёре на плечи",
        "Обратные разведения в тренажёре", "Жим Арнольда", "Подъём гантелей перед собой",
        "Тяга штанги к подбородку",
    ),
    "Бицепс": (
        "Подъём гантелей на бицепс", "Подъём гантелей на бицепс поочерёдно", "Подъём штанги на бицепс",
        "Подъём гантелей на бицепс молотом", "Подъём EZ-штанги на бицепс", "Подъём на бицепс на скамье Скотта", "Сгибание рук в блоке",
        "Подъём гантелей на бицепс на наклонной скамье", "Концентрированный подъём на бицепс",
        "Сгибание рук на бицепс с канатом в кроссовере", "Подъём на бицепс в тренажёре",
    ),
    "Трицепс": (
        "Разгибание на трицепс на блоке с канатом", "Разгибание на трицепс на блоке",
        "Французский жим", "Жим штанги узким хватом лёжа", "Разгибание на трицепс из-за головы на блоке",
        "Отжимания на брусьях на трицепс", "Разгибание гантели за головой", "Французский жим с гантелями",
        "Разгибание на трицепс на блоке с V-рукояткой", "Обратные отжимания от скамьи",
        "Разгибание руки с гантелью в наклоне",
    ),
    "Пресс": (
        "Скручивания", "Планка", "Подъём ног в висе", "Подъём коленей в висе", "Скручивания в блоке",
        "Колесо для пресса", "Обратные скручивания", "Боковая планка", "Ноги к перекладине",
    ),
    "Другое": ("Шраги с гантелями", "Шраги со штангой", "Ходьба фермера", "Берпи", "Сгибание запястий со штангой"),
    "Кардио": (
        "Бег на дорожке", "Велотренажёр", "Эллипс", "Бег на улице", "Гребной тренажёр",
        "Ходьба в гору на дорожке", "Степпер", "Скакалка", "Лыжный тренажёр", "Канаты",
    ),
}


# Общий топ «Все» (каталог приложения без группы, поиск по нескольким группам):
# базовые упражнения по реальной ходовости в зале, а не первые каждой группы
# по кругу. Круг ставил группу «Другое» (шраги) и «Пресс» вровень с грудью —
# владелец: «в начале куча шрагов, которые никто не делает, и 500 упражнений
# на пресс». Пресса тут три, шраг один, предплечий нет. Порядок внутри своей
# группы совпадает с `CATALOG_POPULAR_FIRST` (держит тест), так что экран
# группы этот список не переставляет.
CATALOG_TOP_ALL: tuple[str, ...] = (
    "Жим штанги лёжа", "Присед со штангой", "Подтягивания", "Тяга верхнего блока",
    "Становая тяга", "Жим гантелей лёжа", "Жим ногами", "Жим гантелей сидя",
    "Румынская тяга", "Тяга штанги в наклоне", "Подъём гантелей на бицепс",
    "Подъём гантелей на бицепс поочерёдно",
    "Разгибание на трицепс на блоке с канатом", "Разведение гантелей в стороны",
    "Жим штанги на наклонной скамье", "Тяга гантели в наклоне", "Подъём штанги на бицепс",
    "Выпады с гантелями", "Жим штанги стоя", "Тяга нижнего блока",
    "Разгибание на трицепс на блоке", "Жим гантелей на наклонной скамье", "Болгарские выпады",
    "Разгибание ног в тренажёре", "Сгибание ног в тренажёре", "Отжимания на брусьях",
    "Подъём гантелей на бицепс молотом", "Французский жим", "Скручивания", "Тяга к лицу",
    "Сведение рук в кроссовере", "Тяга Т-грифа", "Хип-траст со штангой",
    "Жим штанги узким хватом лёжа", "Разведение гантелей в наклоне", "Гак-присед",
    "Подъём на носки стоя",
    "Сведение рук в тренажёре «бабочка»", "Планка", "Отжимания от пола", "Гиперэкстензия",
    "Подъём ног в висе", "Шраги с гантелями",
)


# После общего топа — остальное основных групп по кругу (при равном месте в
# своей группе — какая группа ходовее), затем весь пресс, в самом конце
# «Другое» (шраги, запястья): их по кругу было вровень с грудью.
_POPULAR_GROUP_ORDER = ("Грудь", "Спина", "Ноги", "Плечи", "Бицепс", "Трицепс")
_CATALOG_TAIL_GROUPS = ("Пресс", "Кардио", "Другое")


# Редкие упражнения, которые каталог и поиск больше не показывают (владелец:
# «хуета, которая нах не нужна»). Не удалены: шаблон живёт в базе, у кого он
# уже в истории — остаётся как был, импорт Hevy/Strong сверяется с ним по
# имени, а описания и кадры ключуются им же. Скрыты только из выбора нового.
CATALOG_HIDDEN: frozenset[str] = frozenset((
    "Шея с блином лёжа лицом вниз",
    "Шея с блином лёжа лицом вверх",
    "Удержание блинов щипком",
    "Пронация с гантелью лёжа",
    "Супинация с гантелью лёжа",
    "Ролл для запястий",
    "Сгибание пальцев со штангой",
    "Шраги в тренажёре для икр",
    "Шраги в Смите за спиной",
    "Круги гантелями лёжа",
    "Жим блина Свенда",
    "Жим штанги вниз головой широким хватом",
    "Разведение гантели лёжа одной рукой",
    "Жим гантели лёжа одной рукой",
    "Французский жим с весом тела",
    "Отжимания узким хватом на гантели",
    "Разгибание на блоке стоя на коленях",
    "Французский жим EZ-грифом на наклонной скамье вниз головой",
    "Подъём штанги вдоль корпуса",
    "Подъём гантелей лёжа на наклонной скамье грудью",
    "Сгибания «паук» с EZ-грифом",
    "Кубинский жим",
    "Подъём блина перед собой",
    "Разведение гантелей в наклоне с упором головы на скамью",
    "Тяга блока «шотган» одной рукой",
    "Лопаточные подтягивания",
    "Тяга верхнего блока за голову",
    "Присед лёжа в тренажёре",
    "Глют-хам рейз на скамье без тренажёра",
    "Тяга каната между ног на блоке",
    "Плие-присед с гантелью",
    "Касания пяток лёжа",
    "Подъём каната по диагонали на блоке",
    "Повороты с блином",
))


def is_catalog_hidden(name: str) -> bool:
    """Шаблон скрыт из каталога и поиска (`CATALOG_HIDDEN`), по русской
    идентичности."""
    return name in CATALOG_HIDDEN

def _build_catalog_popularity() -> dict[str, int]:
    """Общий ранг шаблона: сначала `CATALOG_TOP_ALL` по порядку, потом
    остальное основных групп — по месту в группе (`CATALOG_POPULAR_FIRST`,
    дальше порядок каталога), чередуя группы в порядке `_POPULAR_GROUP_ORDER`;
    после них пресс, в самом конце «Другое» и всё, что не попало никуда.
    Внутри одной группы ранг растёт вместе с местом — экран группы сортирует
    этим же ключом."""
    place: dict[str, int] = {}
    for names in CATALOG_POPULAR_FIRST.values():
        for index, name in enumerate(names):
            place[name] = index
    tail = {group: len(names) for group, names in CATALOG_POPULAR_FIRST.items()}
    group_of: dict[str, str] = {}
    for group, name in EXERCISE_TEMPLATES:
        group_of.setdefault(name, group)
        if name not in place:
            place[name] = tail.get(group, 0)
            tail[group] = place[name] + 1
    top = {name: index for index, name in enumerate(CATALOG_TOP_ALL)}
    width = len(_POPULAR_GROUP_ORDER)
    main_base = len(CATALOG_TOP_ALL)
    tail_base = main_base + (max(place.values(), default=0) + 1) * width
    span = max(place.values(), default=0) + 1
    rank: dict[str, int] = {}
    for name, index in place.items():
        group = group_of.get(name)
        if name in top:
            rank[name] = top[name]
        elif group in _POPULAR_GROUP_ORDER:
            rank[name] = main_base + index * width + _POPULAR_GROUP_ORDER.index(group)
        elif group in _CATALOG_TAIL_GROUPS:
            rank[name] = tail_base + _CATALOG_TAIL_GROUPS.index(group) * span + index
        else:
            rank[name] = tail_base + len(_CATALOG_TAIL_GROUPS) * span + index
    return rank


_CATALOG_POPULARITY = _build_catalog_popularity()


def catalog_popularity(name: str) -> int:
    """Ранг шаблона по популярности (0 — самый ходовой во всём каталоге) по
    русскому имени-идентичности: внутри группы — порядок её топа, между
    группами — см. `_build_catalog_popularity`. Не из каталога — в конец."""
    return _CATALOG_POPULARITY.get(name, 10**6)


def canonical_muscle_group_name(shown_name: str) -> Optional[str]:
    """Обратный ход к localized_muscle_group_name: «Chest» → «Грудь».

    Идентичность группы в базе — русская строка навсегда (группы глобальные и
    не форкаются), а человек и модель видят её на языке аккаунта. Без обратного
    хода имя, которое бот сам же показал, обратно не принимается: тренер зовёт
    create_exercise с group="Chest", получает «такой группы нет» и списком
    русских имён — после чего называет по-русски и упражнение тоже. Так и
    появлялись «Приседания с собственным весом» в английском списке.
    """
    needle = (shown_name or "").strip().casefold()
    if not needle:
        return None
    for canonical in _MUSCLE_GROUP_SLUGS:
        for lang in i18n.SUPPORTED:
            if localized_muscle_group_name(canonical, lang).casefold() == needle:
                return canonical
    return None


def canonical_exercise_name(shown_name: str) -> Optional[str]:
    """Обратный ход к localized_exercise_name: «Push-Ups» → «Отжимания от пола».

    То же, что и у групп, только шаблонов сто двадцать: имя шаблона в базе русское
    навсегда (см. модульную докстрингу), и англоязычному атлету бот показывает
    перевод. Пока обратного хода не было, английское имя из каталога не
    резолвилось никуда — ни в состав программы, ни в подсчёт объёма по группам,
    и недельный объём у англоязычного считался по одним лишь своим упражнениям.
    """
    needle = (shown_name or "").strip().casefold()
    if not needle:
        return None
    for _group, canonical in EXERCISE_TEMPLATES:
        for lang in i18n.SUPPORTED:
            if lang == i18n.DEFAULT_LANG:
                continue
            if localized_exercise_name(canonical, lang).casefold() == needle:
                return canonical
    # Прежнее имя каталога (LEGACY_EXERCISE_NAMES) — то же упражнение: оно
    # ещё живёт в истории разговора с тренером и в старых выгрузках.
    for _group, canonical in EXERCISE_TEMPLATES:
        if any(name.casefold() == needle for name in legacy_exercise_names(canonical)):
            return canonical
    return None


def localized_exercise_name(canonical_name: str, lang: str) -> str:
    """Display name for an exercise template in `lang`.

    `canonical_name` is always the Russian name from EXERCISE_TEMPLATES — the
    identity `db.fork_exercise_from_template` writes into
    `exercises.original_name` forever, regardless of the forking user's
    language (see the module docstring). For `ru` that string already IS the
    display text; other languages resolve it through the locale catalog,
    keyed by the same free-exercise-db slug already used for demo photos
    (`exercise_media.EXERCISE_IMAGE_SLUGS`) so the two catalogs can't drift
    apart into separate spellings of the same lift.

    Falls back to `canonical_name` for a name with no slug (shouldn't happen
    for anything in EXERCISE_TEMPLATES — tests/test_catalog_language.py
    checks the full catalog — but a user's own hand-typed exercise can reach here
    too via `original_name`, and it has no English translation to offer).
    """
    if lang == i18n.DEFAULT_LANG:
        return canonical_name
    slug = template_name_slug(canonical_name)
    if slug is None:
        return canonical_name
    return i18n.t_in(lang, f"exercise.{slug}.name")


# Прежние каталожные имена упражнений — те, что уже лежат в базе у копий,
# снятых до правки каталога: копия шаблона — снимок имени на языке аккаунта
# в момент форка (fork_exercise_from_template). Без этой таблицы такая копия
# перестала бы считаться «нетронутой» и навсегда осталась бы под старым именем.
# По ней db._relocalize_legacy_exercise_names (one-shot) и смена языка
# (db.relocalize_catalog_copies) переводят нетронутые копии на текущее имя,
# а canonical_exercise_name узнаёт старое имя как то же упражнение.
# Ключ — язык, затем slug шаблона (exercise.<slug>.name). Правишь имя в
# каталоге — допиши сюда прежнее И подними db._SCHEMA_VERSION.
# Турецкий (решение владельца, 2026-12): английский зальный жаргон
# («Leg Press», «Lat Pulldown», «Glute Bridge») — на турецкие названия, как
# говорят в турецких залах; Squat, Deadlift, Bench Press, Lunge, Plank, Curl и
# именные движения остались заимствованиями.
LEGACY_EXERCISE_NAMES: dict[str, dict[str, tuple[str, ...]]] = {
    "tr": {
        "ab_roller": ("Ab Roller (Karın Tekerleği)",),
        "barbell_glute_bridge": ("Halter ile Glute Bridge",),
        "barbell_incline_bench_press_medium_grip": ("Halter ile Incline Bench Press",),
        "barbell_shrug": ("Halter ile Shrug",),
        "bench_dips": ("Bench Dips",),
        "bent_over_barbell_row": ("Halter ile Eğilerek Row",),
        "bent_over_two_dumbbell_row": ("Eğilerek Dambıl Row",),
        "butt_lift_bridge": ("Glute Bridge",),
        "cable_crossover": ("Kablo Crossover",),
        "cable_one_arm_tricep_extension": ("Tek Kol Kablo Triceps Extension",),
        "cable_rope_overhead_triceps_extension": ("Baş Üstü Kablo Triceps Extension",),
        "calf_press_on_the_leg_press_machine": ("Leg Press’te Baldır İtme",),
        "close_grip_front_lat_pulldown": ("Dar Tutuş Lat Pulldown",),
        "dead_bug": ("Dead Bug",),
        "decline_barbell_bench_press": ("Halter ile Decline Bench Press",),
        "decline_crunch": ("Decline Mekik",),
        "decline_dumbbell_bench_press": ("Dambıl ile Decline Press",),
        "dumbbell_flyes": ("Dambıl Fly",),
        "dumbbell_incline_row": ("Incline Dambıl Row",),
        "dumbbell_shrug": ("Dambıl Shrug",),
        "dumbbell_step_ups": ("Dambıl ile Step-Up",),
        "front_barbell_squat": ("Front Squat",),
        "glute_kickback": ("Kablo Glute Kickback",),
        "incline_dumbbell_curl": ("Incline Dambıl Curl",),
        "incline_dumbbell_flyes": ("Incline Dambıl Fly",),
        "incline_dumbbell_press": ("Incline Dambıl Press",),
        "leg_extensions": ("Leg Extension",),
        "leg_press": ("Leg Press",),
        "leverage_chest_press": ("Hammer Strength Chest Press",),
        "leverage_high_row": ("Hammer Strength Row",),
        "lying_dumbbell_tricep_extension": ("Yatarak Dambıl Triceps Extension",),
        "lying_leg_curls": ("Yatarak Leg Curl",),
        "machine_bench_press": ("Makinede Chest Press",),
        "machine_shoulder_military_press": ("Makinede Omuz Press",),
        "one_arm_dumbbell_row": ("Tek Kol Dambıl Row",),
        "one_arm_kettlebell_swings": ("Tek Kol Kettlebell Swing",),
        "preacher_curl": ("Preacher Curl",),
        "reverse_flyes": ("Eğilerek Dambıl Arka Omuz Fly",),
        "reverse_grip_bent_over_rows": ("Halter ile Ters Tutuş Eğilerek Row",),
        "reverse_machine_flyes": ("Ters Pec Deck",),
        "seated_cable_rows": ("Oturarak Kablo Row",),
        "seated_dumbbell_press": ("Oturarak Dambıl Omuz Press",),
        "seated_leg_curl": ("Oturarak Leg Curl",),
        "seated_palm_up_barbell_wrist_curl": ("Halter ile Bilek Curl",),
        "seated_palms_down_barbell_wrist_curl": ("Halter ile Ters Bilek Curl",),
        "standing_cable_wood_chop": ("Kablo Wood Chop",),
        "standing_dumbbell_press": ("Ayakta Dambıl Omuz Press",),
        "standing_dumbbell_triceps_extension": ("Ayakta Baş Üstü Dambıl Extension",),
        "standing_leg_curl": ("Ayakta Leg Curl",),
        "standing_military_press": ("Ayakta Halter Military Press",),
        "stiff_legged_barbell_deadlift": ("Stiff-Leg Deadlift",),
        "straight_arm_pulldown": ("Düz Kol Pulldown",),
        "t_bar_row_with_handle": ("T-Bar Row",),
        "thigh_abductor": ("Abductor Makinesi",),
        "thigh_adductor": ("Adductor Makinesi",),
        "underhand_cable_pulldowns": ("Ters Tutuş Lat Pulldown",),
        "wide_grip_lat_pulldown": ("Lat Pulldown",),
        "cable_chest_press": ("Kablo Chest Press",),
        "incline_cable_chest_press": ("Incline Kablo Chest Press",),
        "smith_machine_incline_bench_press": ("Smith Makinesinde Incline Bench Press",),
        "hammer_grip_incline_db_bench_press": ("Nötr Tutuş Incline Dambıl Press",),
        "leverage_incline_chest_press": ("Makinede Incline Chest Press",),
        "leverage_decline_chest_press": ("Makinede Decline Chest Press",),
        "flat_bench_cable_flyes": ("Düz Sehpada Kablo Fly",),
        "low_cable_crossover": ("Alt Makara Crossover",),
        "incline_cable_flye": ("Incline Kablo Fly",),
        "close_grip_dumbbell_press": ("Dar Tutuş Dambıl Press",),
        "decline_ez_bar_triceps_extension": ("Decline EZ Bar Triceps Extension",),
        "incline_barbell_triceps_extension": ("Incline Halter Triceps Extension",),
        "standing_overhead_barbell_triceps_extension": ("Ayakta Baş Üstü Halter Triceps Extension",),
        "cable_lying_triceps_extension": ("Yatarak Kablo Triceps Extension",),
        "machine_triceps_extension": ("Makinede Triceps Extension",),
        "cable_preacher_curl": ("Kablo Preacher Curl",),
        "dumbbell_alternate_bicep_curl": ("Dönüşümlü dambıl biseps curl",),
        "middle_back_shrug": ("Eğimli bankta yüzüstü shrug",),
        "push_press": ("Push press",),
        "power_clean": ("Power clean",),
        "zercher_squats": ("Zercher squat",),
        "seated_triceps_press": ("Oturarak baş üstü dambıl triceps uzatma",),
        "incline_hammer_curls": ("Incline Hammer Curl",),
        "machine_preacher_curls": ("Makinede Preacher Curl",),
        "one_arm_dumbbell_preacher_curl": ("Tek Kol Dambıl Preacher Curl",),
        "seated_barbell_military_press": ("Oturarak Halter Military Press",),
        "dumbbell_one_arm_shoulder_press": ("Tek Kol Dambıl Omuz Press",),
        "smith_machine_overhead_shoulder_press": ("Smith Makinesinde Omuz Press",),
        "standing_alternating_dumbbell_press": ("Ayakta Dönüşümlü Dambıl Press",),
        "standing_palms_in_dumbbell_press": ("Ayakta Nötr Tutuş Dambıl Press",),
        "seated_cable_shoulder_press": ("Oturarak Kablo Omuz Press",),
        "cable_rear_delt_fly": ("Kablo Arka Omuz Fly",),
        "standing_barbell_press_behind_neck": ("Ayakta Enseden Halter Press",),
        "v_bar_pulldown": ("V-Bar Pulldown",),
        "one_arm_lat_pulldown": ("Tek Kol Lat Pulldown",),
        "smith_machine_bent_over_row": ("Smith Makinesinde Eğilerek Row",),
        "lying_t_bar_row": ("Yatarak T-Bar Row",),
        "seated_one_arm_cable_pulley_rows": ("Oturarak Tek Kol Kablo Row",),
        "leverage_iso_row": ("Iso-Lateral Makine Row",),
        "kneeling_high_pulley_row": ("Diz Çökerek Üst Makara Row",),
        "bent_over_two_dumbbell_row_with_palms_in": ("Nötr Tutuş Eğilerek Dambıl Row",),
        "incline_bench_pull": ("Incline Sehpada Halter Row",),
        "straight_bar_bench_mid_rows": ("Göğüs Destekli Halter Row",),
        "deficit_deadlift": ("Deficit Deadlift",),
        "box_squat": ("Box Squat",),
        "narrow_stance_leg_press": ("Dar Duruş Leg Press",),
        "barbell_step_ups": ("Halter ile Step-Up",),
        "stiff_legged_dumbbell_deadlift": ("Dambıl ile Stiff-Leg Deadlift",),
        "smith_machine_stiff_legged_deadlift": ("Smith Makinesinde Stiff-Leg Deadlift",),
        "glute_ham_raise": ("Glute-Ham Raise",),
        "single_leg_glute_bridge": ("Tek Bacak Glute Bridge",),
        "pull_through": ("Kablo Pull-Through",),
        "single_leg_leg_extension": ("Tek Bacak Leg Extension",),
        "decline_oblique_crunch": ("Decline Yan Mekik",),
        "cable_shrugs": ("Kablo Shrug",),
        "barbell_shrug_behind_the_back": ("Halter ile Arkadan Shrug",),
        "leverage_shrug": ("Makinede Shrug",),
        "seated_dumbbell_palms_up_wrist_curl": ("Oturarak Dambıl Bilek Curl",),
        "seated_dumbbell_palms_down_wrist_curl": ("Oturarak Dambıl Ters Bilek Curl",),
        "cable_wrist_curl": ("Kablo Bilek Curl",),
        "floor_press": ("Halter ile Floor Press",),
        "decline_smith_press": ("Smith Makinesinde Decline Press",),
        "decline_dumbbell_flyes": ("Decline Dambıl Fly",),
        "one_arm_flat_bench_dumbbell_flye": ("Tek Kol Dambıl Fly",),
        "single_arm_cable_crossover": ("Tek Kol Kablo Crossover",),
        "standing_cable_chest_press": ("Ayakta Kablo Chest Press",),
        "wide_grip_decline_barbell_bench_press": ("Geniş Tutuş Decline Halter Bench Press",),
        "pin_presses": ("Pin Press",),
        "around_the_worlds": ("Around the World",),
        "cable_incline_triceps_extension": ("Incline Kablo Triceps Extension",),
        "decline_dumbbell_triceps_extension": ("Decline Dambıl Triceps Extension",),
        "dumbbell_one_arm_triceps_extension": ("Tek Kol Baş Üstü Dambıl Extension",),
        "kneeling_cable_triceps_extension": ("Diz Çökerek Kablo Triceps Extension",),
        "low_cable_triceps_extension": ("Alt Makara Triceps Extension",),
        "standing_low_pulley_one_arm_triceps_extension": ("Alt Makara Tek Kol Triceps Extension",),
        "close_grip_ez_bar_press": ("Dar Tutuş EZ Bar Press",),
        "body_tricep_press": ("Vücut Ağırlığıyla Triceps Press",),
        "alternate_incline_dumbbell_curl": ("Dönüşümlü Incline Dambıl Curl",),
        "reverse_barbell_preacher_curls": ("Ters Tutuş EZ Bar Preacher Curl",),
        "preacher_hammer_dumbbell_curl": ("Preacher Hammer Dambıl Curl",),
        "two_arm_dumbbell_preacher_curl": ("Çift Kol Dambıl Preacher Curl",),
        "dumbbell_prone_incline_curl": ("Yüzüstü Incline Dambıl Curl",),
        "cable_shoulder_press": ("Ayakta Kablo Omuz Press",),
        "barbell_rear_delt_row": ("Halter ile Arka Omuz Row",),
        "cable_rope_rear_delt_rows": ("Halatla Kablo Arka Omuz Row",),
        "dumbbell_scaption": ("Dambıl Scaption",),
        "elevated_cable_rows": ("Platformda Oturarak Kablo Row",),
        "kneeling_single_arm_high_pulley_row": ("Diz Çökerek Tek Kol Üst Makara Row",),
        "shotgun_row": ("Shotgun Row",),
        "full_range_of_motion_lat_pulldown": ("Tam Açıklıkta Lat Pulldown",),
        "wide_grip_pulldown_behind_the_neck": ("Geniş Tutuş Enseden Pulldown",),
        "inverted_row": ("Inverted Row",),
        "suspended_row": ("Askılı Row (TRX)",),
        "step_up_with_knee_raise": ("Diz Kaldırmalı Step-Up",),
        "donkey_calf_raises": ("Donkey Calf Raise",),
        "natural_glute_ham_raise": ("Natural Glute-Ham Raise",),
        "cable_hip_adduction": ("Kablo ile Kalça Addüksiyonu",),
        "barbell_ab_rollout": ("Halter ile Ab Rollout",),
        "decline_reverse_crunch": ("Decline Ters Mekik",),
        "seated_barbell_twist": ("Oturarak Halter Twist",),
        "plate_twist": ("Plaka Twist",),
        "smith_machine_behind_the_back_shrug": ("Smith Makinesinde Arkadan Shrug",),
        "calf_machine_shoulder_shrug": ("Baldır Makinesinde Shrug",),
        "finger_curls": ("Parmak Curl",),
        "palms_up_dumbbell_wrist_curl_over_a_bench": ("Sehpada Dambıl Bilek Curl",),
        "palms_down_dumbbell_wrist_curl_over_a_bench": ("Sehpada Dambıl Ters Bilek Curl",),
        "standing_palms_up_barbell_behind_the_back_wrist_curl": ("Arkadan Halter Bilek Curl",),
        "wrist_roller": ("Bilek Roller",),
        "plate_pinch": ("Plaka Pinch",),
        "dumbbell_floor_press": ("Dambıl ile Floor Press",),
        "treadmill_running": ("Koşu bandında koşu",),
        "outdoor_running": ("Açık havada koşu",),
        "stationary_bike": ("Kondisyon bisikleti",),
        "elliptical_trainer": ("Eliptik bisiklet",),
        "rowing_machine": ("Kürek makinesi",),
        "jump_rope": ("İp atlama",),
        "incline_treadmill_walk": ("Eğimli koşu bandında yürüyüş",),
    },
}


def legacy_exercise_names(canonical_name: str) -> set[str]:
    """Все прежние каталожные имена шаблона `canonical_name` на любом языке —
    см. LEGACY_EXERCISE_NAMES."""
    slug = template_name_slug(canonical_name)
    if slug is None:
        return set()
    return {name for by_slug in LEGACY_EXERCISE_NAMES.values() for name in by_slug.get(slug, ())}


# ---------- ready-made workout programs ----------
#
# WORKOUT_PROGRAMS is a read-only catalog of ready-made splits shown under
# "✨ Готовые программы" in the routines screen. Picking one instantiates each
# day as a user-owned routine (db.create_routine_from_program): every exercise
# is resolved to the user's own copy, forking it from the global template
# catalog when the user doesn't have it yet. Because instantiation goes through
# the same routine machinery as "save from last workout", programs need no DB
# rows of their own — they're pure data.
#
# INVARIANT: every exercise name below MUST exist in EXERCISE_TEMPLATES so it
# always resolves to a global template and never ends up dropped. This is
# enforced by tests/test_programs.py.
#
# Each program is a dict:
#   key         — short stable id used in callback data (rt:prog:<key>)
#   name        — button/title text
#   meta        — one-line "who it's for · how often"
#   description — a couple of sentences shown on the detail screen
#   days        — list of (routine_name, [(exercise_name, target), ...]); one routine per day
#
# `target` is the recommended sets×reps for that exercise ("4×6–8"), free-form
# text: it's shown on the program card, saved onto the routine
# (routine_exercises.target) when the program is added, and surfaced again while
# logging that exercise during a workout. It's a recommendation, never a
# constraint — nothing validates the sets a user actually logs against it.
#
# Программы зальные, кроме «Дома с гантелями» (нужна только пара гантелей):
# под домашние тренировки совсем без железа каталог не рассчитан. Порядок списка — это порядок кнопок в каталоге, и он же порог
# входа: сверху то, для чего хватит двух свободных вечеров и базовых движений,
# снизу — сплиты под режим.
WORKOUT_PROGRAMS = [
    {
        "key": "fullbody2",
        "name": "🌿 Всё тело — 2 дня",
        "meta": "новичкам · 2 тренировки в неделю",
        "description": (
            "Для тех, у кого на зал два вечера в неделю. Каждая тренировка "
            "цепляет всё тело, поэтому пропуск одной не оставляет группу без "
            "работы на две недели. Два дня — это мало, но это работает; три "
            "будут лучше, когда время появится."
        ),
        "days": [
            ("Всё тело — A", [
                ("Присед со штангой", "3×6–10"),
                ("Жим штанги лёжа", "3×6–10"),
                ("Тяга верхнего блока", "3×8–12"),
                ("Жим гантелей сидя", "3×8–12"),
                ("Подъём штанги на бицепс", "2×10–12"),
                ("Планка", "3×30–60 сек"),
            ]),
            ("Всё тело — B", [
                ("Румынская тяга", "3×8–10"),
                ("Жим гантелей на наклонной скамье", "3×8–12"),
                ("Тяга штанги в наклоне", "3×8–10"),
                ("Разведение гантелей в стороны", "3×12–15"),
                ("Разгибание на трицепс на блоке", "3×10–15"),
                ("Скручивания", "3×15–20"),
            ]),
        ],
    },
    {
        "key": "machines1",
        "name": "🪑 Первый месяц на тренажёрах",
        "meta": "с нуля · 3 тренировки в неделю",
        "description": (
            "Для самого первого месяца в зале. Тренажёр сам ведёт движение, "
            "поэтому технику не надо ставить с нуля — садишься, выставляешь вес "
            "и работаешь. Чередуешь день A и день B, три раза в неделю. Через "
            "месяц переходи на программу со штангой — база уже будет."
        ),
        "days": [
            ("Тренажёры — A", [
                ("Жим ногами", "3×10–12"),
                ("Жим в тренажёре", "3×10–12"),
                ("Тяга верхнего блока", "3×10–12"),
                ("Жим в тренажёре на плечи", "3×10–12"),
                ("Сгибание ног сидя в тренажёре", "3×12–15"),
                ("Скручивания в блоке", "3×12–15"),
            ]),
            ("Тренажёры — B", [
                ("Разгибание ног в тренажёре", "3×12–15"),
                ("Сведение рук в тренажёре «бабочка»", "3×12–15"),
                ("Тяга нижнего блока", "3×10–12"),
                ("Разведение гантелей в стороны", "3×12–15"),
                ("Сгибание рук в блоке", "2×12–15"),
                ("Разгибание на трицепс на блоке", "2×12–15"),
                ("Планка", "3×30–45 сек"),
            ]),
        ],
    },
    {
        "key": "womenstart",
        "name": "🌷 Старт для девушек — 2 дня",
        "meta": "девушкам с нуля · 2 тренировки в неделю",
        "description": (
            "Первые месяцы в зале, два вечера в неделю. В основном тренажёры и "
            "блоки — они сами держат траекторию. Каждая тренировка на всё тело, "
            "ягодицам и ногам чуть больше работы. Вес прибавляй, когда все "
            "подходы выходят по верхней цифре повторов."
        ),
        "days": [
            ("Старт — A", [
                ("Жим ногами", "3×12–15"),
                ("Ягодичный мостик", "3×12–15"),
                ("Тяга верхнего блока", "3×10–12"),
                ("Жим гантелей сидя", "3×10–12"),
                ("Разведение ног в тренажёре", "3×15–20"),
                ("Планка", "3×20–40 сек"),
            ]),
            ("Старт — B", [
                ("Присед с гирей у груди", "3×10–12"),
                ("Сгибание ног в тренажёре", "3×12–15"),
                ("Тяга нижнего блока", "3×10–12"),
                ("Отжимания от возвышения", "3×6–10"),
                ("Отведение ноги в кроссовере", "3×12–15"),
                ("Мёртвый жук", "3×8–10"),
            ]),
        ],
    },
    {
        "key": "homedb",
        "name": "🏠 Дома с гантелями",
        "meta": "дома, нужна пара гантелей · 3 тренировки в неделю",
        "description": (
            "Когда до зала не доехать, а пара гантелей дома есть. Чередуешь "
            "день A и день B, три раза в неделю. Гантели лёгкие — добирай "
            "повторами и паузой внизу, а не скоростью. Разборные гантели "
            "растут вместе с тобой."
        ),
        "days": [
            ("Дома — A", [
                ("Присед с гантелями", "3×12–15"),
                ("Жим гантелей лёжа на полу", "3×10–12"),
                ("Тяга гантели в наклоне", "3×10–12"),
                ("Жим гантелей стоя", "3×10–12"),
                ("Подъём гантелей на бицепс", "2×10–12"),
                ("Планка", "3×30–60 сек"),
            ]),
            ("Дома — B", [
                ("Тяга на прямых ногах с гантелями", "3×10–12"),
                ("Обратные выпады с гантелями", "3×10–12"),
                ("Отжимания от пола", "3×8–15"),
                ("Тяга двух гантелей в наклоне", "3×10–12"),
                ("Разведение гантелей в стороны", "3×12–15"),
                ("Разгибание гантели за головой", "2×10–12"),
                ("Мёртвый жук", "3×10–12"),
            ]),
        ],
    },
    {
        "key": "fullbody3",
        "name": "🌱 Всё тело — 3 дня",
        "meta": "новичкам · 3 тренировки в неделю",
        "description": (
            "Классика для старта. Три похожие тренировки на всё тело за неделю "
            "(например, пн/ср/пт). Базовые движения, минимум изоляции — быстро "
            "ставишь технику и прибавляешь в силе."
        ),
        "days": [
            ("Всё тело — день 1", [
                ("Присед со штангой", "3×5–8"),
                ("Жим штанги лёжа", "3×5–8"),
                ("Тяга штанги в наклоне", "3×6–10"),
                ("Жим штанги стоя", "3×6–10"),
                ("Подъём штанги на бицепс", "2×10–12"),
                ("Планка", "3×30–60 сек"),
            ]),
            ("Всё тело — день 2", [
                ("Становая тяга", "2×5"),
                ("Жим гантелей на наклонной скамье", "3×8–12"),
                ("Тяга верхнего блока", "3×8–12"),
                ("Разведение гантелей в стороны", "3×12–15"),
                ("Разгибание на трицепс на блоке", "3×10–15"),
                ("Скручивания", "3×15–20"),
            ]),
            ("Всё тело — день 3", [
                ("Жим ногами", "3×10–12"),
                ("Отжимания на брусьях", "3×6–10"),
                ("Подтягивания", "3×5–8"),
                ("Тяга нижнего блока", "3×10–12"),
                ("Подъём гантелей на бицепс молотом", "2×10–12"),
                ("Подъём ног в висе", "3×10–15"),
            ]),
        ],
    },
    {
        "key": "womenfb3",
        "name": "🌸 Всё тело для девушек — 3 дня",
        "meta": "девушкам · 3 тренировки в неделю",
        "description": (
            "Всё тело три раза в неделю, ягодицы и ноги — в каждой тренировке. "
            "Спина и плечи держат осанку. Подходит новичку и тем, кто уже знает "
            "базовые движения."
        ),
        "days": [
            ("Всё тело — день 1", [
                ("Присед с гирей у груди", "3×10–12"),
                ("Ягодичный мостик со штангой", "3×10–12"),
                ("Тяга верхнего блока", "3×10–12"),
                ("Жим гантелей сидя", "3×10–12"),
                ("Разведение ног в тренажёре", "3×15–20"),
                ("Планка", "3×30–45 сек"),
            ]),
            ("Всё тело — день 2", [
                ("Румынская тяга", "3×10–12"),
                ("Обратные выпады с гантелями", "3×10–12"),
                ("Жим гантелей на наклонной скамье", "3×10–12"),
                ("Тяга нижнего блока", "3×10–12"),
                ("Разведение гантелей в стороны", "3×12–15"),
                ("Мёртвый жук", "3×10–12"),
            ]),
            ("Всё тело — день 3", [
                ("Жим ногами", "3×12–15"),
                ("Отведение ноги в кроссовере", "3×12–15"),
                ("Сгибание ног в тренажёре", "3×12–15"),
                ("Тяга гантели в наклоне", "3×10–12"),
                ("Отжимания от возвышения", "3×8–12"),
                ("Разгибание на трицепс на блоке с канатом", "2×12–15"),
            ]),
        ],
    },
    {
        "key": "strength5x5",
        "name": "🏋️ Сила 5×5 — A/B",
        "meta": "новичкам на силу · 3 тренировки в неделю",
        "description": (
            "Пять подходов по пять, три больших движения за тренировку, "
            "чередуешь день A и день B: A-B-A на одной неделе, B-A-B на "
            "следующей. Становая — один рабочий подход на пять: она тяжелее "
            "остального и ест много сил. Изоляции тут нет намеренно — весь "
            "смысл в том, чтобы понемногу добавлять вес на гриф каждую "
            "тренировку, пока добавляется."
        ),
        "days": [
            ("Сила — день A", [
                ("Присед со штангой", "5×5"),
                ("Жим штанги лёжа", "5×5"),
                ("Тяга штанги в наклоне", "5×5"),
            ]),
            ("Сила — день B", [
                ("Присед со штангой", "5×5"),
                ("Жим штанги стоя", "5×5"),
                ("Становая тяга", "1×5"),
            ]),
        ],
    },
    {
        "key": "upperlower",
        "name": "↕️ Верх / Низ",
        "meta": "средний уровень · 2–4 тренировки в неделю",
        "description": (
            "Тело делится на верх и низ, каждый прорабатывается дважды в неделю. "
            "Больше объёма на группу, чем в программе на всё тело, но "
            "восстановиться проще, чем в сплите на каждый день. Если вечеров "
            "всего два — гоняй те же два дня один раз за неделю."
        ),
        "days": [
            ("Верх", [
                ("Жим штанги лёжа", "4×6–8"),
                ("Тяга штанги в наклоне", "4×6–10"),
                ("Жим гантелей сидя", "3×8–10"),
                ("Тяга верхнего блока", "3×8–12"),
                ("Подъём штанги на бицепс", "3×10–12"),
                ("Разгибание на трицепс на блоке", "3×10–15"),
            ]),
            ("Низ", [
                ("Присед со штангой", "4×6–8"),
                ("Румынская тяга", "3×8–10"),
                ("Жим ногами", "3×10–12"),
                ("Сгибание ног в тренажёре", "3×10–12"),
                ("Подъём на носки стоя", "4×12–15"),
                ("Скручивания", "3×15–20"),
            ]),
        ],
    },
    {
        "key": "womenlu4",
        "name": "🍑 Низ и верх для девушек — 4 дня",
        "meta": "девушкам, средний уровень · 4 тренировки в неделю",
        "description": (
            "Два дня на ягодицы и ноги — тяжёлый и объёмный, два — на верх. "
            "Неделя: пн низ, вт верх, чт низ, пт верх."
        ),
        "days": [
            ("Низ — тяжёлый", [
                ("Хип-траст со штангой", "4×6–10"),
                ("Присед со штангой", "4×6–8"),
                ("Румынская тяга", "3×8–10"),
                ("Сгибание ног в тренажёре", "3×10–12"),
            ]),
            ("Верх — спина и плечи", [
                ("Тяга верхнего блока", "4×8–12"),
                ("Жим гантелей сидя", "3×8–12"),
                ("Тяга нижнего блока", "3×10–12"),
                ("Разведение гантелей в стороны", "3×12–15"),
                ("Тяга к лицу", "3×12–15"),
            ]),
            ("Низ — объём", [
                ("Болгарские выпады", "3×10–12"),
                ("Ягодичный мостик на одной ноге", "3×10–12"),
                ("Отведение ноги в кроссовере", "3×12–15"),
                ("Разведение ног в тренажёре", "3×15–20"),
            ]),
            ("Верх — грудь и руки", [
                ("Жим гантелей на наклонной скамье", "3×8–12"),
                ("Тяга гантели в наклоне", "3×10–12"),
                ("Отжимания от пола", "3×6–12"),
                ("Подъём гантелей на бицепс", "3×10–12"),
                ("Разгибание на трицепс на блоке с канатом", "3×12–15"),
            ]),
        ],
    },
    {
        "key": "powerbuild",
        "name": "🔥 Сила + масса — 4 дня",
        "meta": "средний–продвинутый · 4 тренировки в неделю",
        "description": (
            "Верх и низ дважды в неделю: два силовых дня — тяжёлая штанга на "
            "мало повторов, два объёмных — 8–15 повторов на памп. Неделя: пн, "
            "вт, чт, пт."
        ),
        "days": [
            ("Верх — сила", [
                ("Жим штанги лёжа", "4×3–5"),
                ("Тяга штанги в наклоне", "4×3–5"),
                ("Жим штанги стоя", "3×5–8"),
                ("Подтягивания", "3×5–8"),
            ]),
            ("Низ — сила", [
                ("Присед со штангой", "4×3–5"),
                ("Становая тяга", "3×3–5"),
                ("Жим ногами", "3×8–10"),
                ("Сгибание ног в тренажёре", "3×8–10"),
                ("Подъём на носки стоя", "4×8–12"),
            ]),
            ("Верх — объём", [
                ("Жим гантелей на наклонной скамье", "4×8–12"),
                ("Тяга нижнего блока", "4×8–12"),
                ("Тяга верхнего блока", "3×10–12"),
                ("Разведение гантелей в стороны", "3×12–15"),
                ("Подъём гантелей на бицепс на наклонной скамье", "3×10–12"),
                ("Разгибание на трицепс на блоке с канатом", "3×10–15"),
            ]),
            ("Низ — объём", [
                ("Фронтальный присед", "3×8–10"),
                ("Румынская тяга", "3×8–12"),
                ("Болгарские выпады", "3×10–12"),
                ("Разгибание ног в тренажёре", "3×12–15"),
            ]),
        ],
    },
    {
        "key": "ppl",
        "name": "🔁 Push/Pull/Legs (жим, тяга, ноги)",
        "meta": "средний–продвинутый · 3–6 тренировок в неделю",
        "description": (
            "Тренировки бьются по функции: жимовые мышцы, "
            "тянущие мышцы и ноги. Гоняешь по кругу 3 или 6 раз в неделю — "
            "гибко под твой график."
        ),
        "days": [
            ("Жим", [
                ("Жим штанги лёжа", "4×6–8"),
                ("Жим штанги стоя", "3×8–10"),
                ("Жим гантелей на наклонной скамье", "3×8–12"),
                ("Разведение гантелей в стороны", "3×12–15"),
                ("Разгибание на трицепс на блоке", "3×10–15"),
                ("Французский жим", "3×10–12"),
            ]),
            ("Тяга", [
                ("Становая тяга", "3×5"),
                ("Подтягивания", "4×6–10"),
                ("Тяга штанги в наклоне", "3×8–10"),
                ("Тяга верхнего блока", "3×8–12"),
                ("Подъём штанги на бицепс", "3×10–12"),
                ("Подъём гантелей на бицепс молотом", "3×10–12"),
            ]),
            ("Ноги", [
                ("Присед со штангой", "4×6–8"),
                ("Румынская тяга", "3×8–10"),
                ("Жим ногами", "3×10–12"),
                ("Сгибание ног в тренажёре", "3×10–12"),
                ("Подъём на носки стоя", "4×12–15"),
                ("Подъём ног в висе", "3×10–15"),
            ]),
        ],
    },
    {
        "key": "split3",
        "name": "💪 Сплит на 3 дня",
        "meta": "средний уровень · 3 тренировки в неделю",
        "description": (
            "Бро-сплит: каждая тренировка — своя пара групп. Грудь с трицепсом, "
            "спина с бицепсом, ноги с плечами. Много объёма на целевые мышцы и "
            "неделя на восстановление каждой."
        ),
        "days": [
            ("Грудь + трицепс", [
                ("Жим штанги лёжа", "4×6–10"),
                ("Жим гантелей на наклонной скамье", "3×8–12"),
                ("Сведение рук в кроссовере", "3×12–15"),
                ("Разгибание на трицепс на блоке", "3×10–15"),
                ("Французский жим", "3×10–12"),
            ]),
            ("Спина + бицепс", [
                ("Подтягивания", "4×6–10"),
                ("Тяга штанги в наклоне", "4×6–10"),
                ("Тяга верхнего блока", "3×8–12"),
                ("Подъём штанги на бицепс", "3×10–12"),
                ("Подъём гантелей на бицепс молотом", "3×10–12"),
            ]),
            ("Ноги + плечи", [
                ("Присед со штангой", "4×6–10"),
                ("Румынская тяга", "3×8–10"),
                ("Жим ногами", "3×10–12"),
                ("Жим штанги стоя", "3×8–10"),
                ("Разведение гантелей в стороны", "3×12–15"),
            ]),
        ],
    },
    {
        "key": "glutes3",
        "name": "🦵 Ягодицы и ноги — 3 дня",
        "meta": "низ тела в приоритете · 3 тренировки в неделю",
        "description": (
            "Низ тела получает три дня, верх — минимум, чтобы не отставал. "
            "Ягодицы работают в двух режимах: мостик и отведения бьют их "
            "напрямую, тяга и выпады растягивают под нагрузкой. Верх тут "
            "лёгкий и стоит последним — он не должен съедать силы у ног."
        ),
        "days": [
            ("Ягодицы — тяжёлый день", [
                ("Ягодичный мостик со штангой", "4×8–12"),
                ("Румынская тяга", "4×8–10"),
                ("Болгарские выпады", "3×10–12"),
                ("Отведение ноги в кроссовере", "3×12–15"),
                ("Разведение ног в тренажёре", "3×15–20"),
            ]),
            ("Ноги — квадрицепс", [
                ("Присед со штангой", "4×8–10"),
                ("Жим ногами", "3×10–12"),
                ("Разгибание ног в тренажёре", "3×12–15"),
                ("Сгибание ног в тренажёре", "3×10–12"),
                ("Подъём на носки стоя", "4×15–20"),
            ]),
            ("Ягодицы + верх налегке", [
                ("Выпады с гантелями", "3×12–15"),
                ("Ягодичный мостик", "3×15–20"),
                ("Гиперэкстензия", "3×12–15"),
                ("Тяга верхнего блока", "3×10–12"),
                ("Жим гантелей сидя", "3×10–12"),
                ("Планка", "3×30–60 сек"),
            ]),
        ],
    },
]

# Fast lookup by key for the handlers (callback data carries the key).
PROGRAM_BY_KEY = {p["key"]: p for p in WORKOUT_PROGRAMS}


# ---------- обложки программ каталога ----------
#
# Ключ программы → слаг обложки: `media/programs/<слаг>_cover.jpg` (1024×1024,
# как рисовали — docs/program_covers.md) и уменьшенная копия для карточек
# списка `media/programs/thumbs/<слаг>_cover.jpg` (512 px,
# scripts/gen_exercise_thumbs.py). Одна точка на бот, `/v1` и сайт; новая
# программа каталога без строки здесь и без файла валит
# tests/test_program_covers.py.
PROGRAM_COVER_SLUGS: dict[str, str] = {
    "fullbody2": "full_body_2_v2",
    "fullbody3": "full_body_3_v2",
    "strength5x5": "strength_5x5_v2",
    "upperlower": "upper_lower_v2",
    "ppl": "ppl_v2",
    "split3": "split_3_v2",
    "glutes3": "glutes_legs",
    "machines1": "start_machines",
    "womenstart": "women_start2",
    "homedb": "home_dumbbells",
    "womenfb3": "women_full_body3",
    "womenlu4": "women_lower_upper4",
    "powerbuild": "power_size4",
}
PROGRAM_COVER_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "media", "programs")


def program_cover_name(key: str) -> Optional[str]:
    """Имя файла обложки (`<слаг>_cover.jpg`) или None — у программы её нет."""
    slug = PROGRAM_COVER_SLUGS.get(key)
    return f"{slug}_cover.jpg" if slug else None


def program_cover_file(key: str, thumb: bool = False) -> Optional[str]:
    """Путь на диске к обложке (или к её копии 512 px) — None без файла."""
    name = program_cover_name(key)
    if name is None:
        return None
    path = os.path.join(PROGRAM_COVER_DIR, "thumbs", name) if thumb else os.path.join(PROGRAM_COVER_DIR, name)
    return path if os.path.isfile(path) else None


def program_cover_url(key: str, thumb: bool = False) -> Optional[str]:
    """Относительный адрес раздачи (`/media/programs/[thumbs/]<слаг>_cover.jpg`,
    маршрут api_v1_media.get_program_cover) — тот же стиль, что `thumb` у
    упражнения. Нет копии 512 px — полная обложка; нет файла — None."""
    if program_cover_file(key, thumb=thumb):
        return f"/media/programs/{'thumbs/' if thumb else ''}{program_cover_name(key)}"
    if thumb:
        return program_cover_url(key)
    return None


# ---------- program text localization ----------
#
# Unlike exercises/groups, a program's "key" is already a stable ASCII id
# (it's the same string callback data carries — "fullbody2", "ppl", ...), so
# it doubles as the locale-catalog key with no separate slug table needed.
# `name`/`meta`/`description` are trainer-voice prose (see TONE_OF_VOICE.md
# "## English voice"), not terminology, so — same as exercises/groups — `ru`
# returns the string right here and only other languages go through the
# catalog.


def localized_program_name(key: str, lang: str) -> str:
    program = PROGRAM_BY_KEY.get(key)
    if program is None:
        return key
    if lang == i18n.DEFAULT_LANG:
        return program["name"]
    return i18n.t_in(lang, f"program.{key}.name")


def localized_program_meta(key: str, lang: str) -> str:
    program = PROGRAM_BY_KEY.get(key)
    if program is None:
        return ""
    if lang == i18n.DEFAULT_LANG:
        return program["meta"]
    return i18n.t_in(lang, f"program.{key}.meta")


def localized_program_description(key: str, lang: str) -> str:
    program = PROGRAM_BY_KEY.get(key)
    if program is None:
        return ""
    if lang == i18n.DEFAULT_LANG:
        return program["description"]
    return i18n.t_in(lang, f"program.{key}.description")


def localized_program_day_name(key: str, day_index: int, lang: str) -> str:
    """The routine name for `days[day_index]` — e.g. "Push" for `ppl` day 0.

    Written onto the user's own `routines.name` row the moment the program is
    instantiated (`db.create_routine_from_program`), same as an exercise's
    display name: a snapshot in whatever language was active at creation
    time. Retranslated only when the account's language changes and the name
    is still untouched (`db.relocalize_catalog_copies`).
    """
    program = PROGRAM_BY_KEY.get(key)
    if program is None or not (0 <= day_index < len(program["days"])):
        return ""
    if lang == i18n.DEFAULT_LANG:
        return program["days"][day_index][0]
    return i18n.t_in(lang, f"program.{key}.day.{day_index}.name")


# Прежние каталожные тексты программ — те, что уже лежат в базе у копий,
# снятых до правки каталога (коммит f3c805c: «Верх / Низ — 4 дня» → «Верх /
# Низ», описания fullbody3/strength5x5/upperlower/ppl). Копия — снимок текста
# на момент «➕ Добавить себе», и без этой таблицы она перестала бы считаться
# «нетронутой»: смена языка её бы не переводила (db.relocalize_catalog_copies),
# а проверка «уже есть такая программа» по новому имени её бы не нашла и
# завела дубль. Старое имя/описание ведёт на ТЕКУЩИЙ текст того же (key, lang)
# — им db._migrate_legacy_catalog_program_texts переписывает такие копии.
# Правишь каталожное имя, описание или имя дня ("day.<индекс дня>") — допиши
# сюда прежний текст И подними db._SCHEMA_VERSION, чтобы миграция прошла по
# базе ещё раз (она идемпотентна).
# Второй заход — эмодзи перед «Всё тело — 2 дня» и «Верх / Низ»: только у этих
# двух программ каталога его не было, и заголовки в ленте каталога приложения
# не выстраивались в колонку.
LEGACY_PROGRAM_TEXTS: dict[tuple[str, str], dict[str, tuple[str, ...]]] = {
    ("fullbody2", "ru"): {
        "name": ("Всё тело — 2 дня",),
    },
    ("fullbody2", "en"): {
        "name": ("Full Body — 2 Days",),
    },
    ("upperlower", "ru"): {
        "name": ("Верх / Низ — 4 дня", "Верх / Низ"),
        "description": (
            "Тело делится на верх и низ, каждый прорабатывается дважды в неделю. "
            "Больше объёма на группу, чем в full body, но восстановиться проще, "
            "чем в сплите на каждый день. Если вечеров всего два — гоняй те же "
            "два дня один раз за неделю.",
        ),
    },
    ("upperlower", "en"): {
        "name": ("Upper / Lower — 4 Days", "Upper / Lower"),
    },
    ("fullbody3", "ru"): {
        "description": (
            "Классика для старта. Три похожие тренировки на всё тело за неделю "
            "(например пн/ср/пт). Базовые движения, минимум изоляции — быстро "
            "ставишь технику и прибавляешь в силе.",
        ),
    },
    ("strength5x5", "ru"): {
        "description": (
            "Пять подходов по пять, три больших движения за тренировку, "
            "чередуешь день A и день B: A-B-A на одной неделе, B-A-B на "
            "следующей. Изоляции тут нет намеренно — весь смысл в том, чтобы "
            "каждую тренировку добавлять на гриф по 2.5 кг, пока добавляется.",
        ),
    },
    ("strength5x5", "en"): {
        "description": (
            "Five sets of five, three big lifts a session, alternating day A and "
            "day B: A-B-A one week, B-A-B the next. No isolation on purpose — the "
            "whole point is adding 2.5kg to the bar every session, for as long as "
            "it keeps going up.",
        ),
    },
    ("ppl", "ru"): {
        # Третий заход (B-12): «Толкай / Тяни» — калька с push/pull, в зале
        # так не говорят. Имя дня — тоже снимок в routines.name, поэтому
        # прежние имена дней лежат здесь же под "day.<индекс>".
        "name": ("🔁 Толкай / Тяни / Ноги",),
        "day.0": ("Толкай",),
        "day.1": ("Тяни",),
        "description": (
            "Push / Pull / Legs. Тренировки бьются по функции: жимовые мышцы, "
            "тянущие мышцы и ноги. Гоняешь по кругу 3 или 6 раз в неделю — "
            "гибко под твой график.",
        ),
    },
}

# Пятый заход — откат #732. Тот PR снял эмодзи со всех имён каталога, и на
# проде миграция v11 уже переписала нетронутые копии на имена без эмодзи.
# Каталог вернулся к именам с эмодзи, поэтому имена без эмодзи — теперь тоже
# «прежний текст»: по ним v12 возвращает такие копии к текущему каталогу.
_NAMES_WITHOUT_EMOJI: dict[tuple[str, str], str] = {
    ("fullbody3", "ru"): "Всё тело — 3 дня",
    ("strength5x5", "ru"): "Сила 5×5 — A/B",
    ("ppl", "ru"): "Push/Pull/Legs (жим, тяга, ноги)",
    ("split3", "ru"): "Сплит на 3 дня",
    ("glutes3", "ru"): "Ягодицы и ноги — 3 дня",
    ("fullbody3", "en"): "Full Body — 3 Days",
    ("strength5x5", "en"): "Strength 5×5 — A/B",
    ("ppl", "en"): "Push / Pull / Legs",
    ("split3", "en"): "3-Day Split",
    ("glutes3", "en"): "Glutes & Legs — 3 Days",
}
for _key, _name in _NAMES_WITHOUT_EMOJI.items():
    _entry = LEGACY_PROGRAM_TEXTS.setdefault(_key, {})
    _entry["name"] = (*_entry.get("name", ()), _name)


def legacy_program_texts(key: str, field: str) -> set[str]:
    """Все прежние написания поля `field` ("name"/"description"/"day.<i>")
    программы `key` на любом языке — см. LEGACY_PROGRAM_TEXTS."""
    return {
        text
        for (legacy_key, _lang), fields in LEGACY_PROGRAM_TEXTS.items()
        if legacy_key == key
        for text in fields.get(field, ())
    }


# Схема подходов («3×8–12») почти везде language-neutral: цифры, «×» и тире
# читаются одинаково. Исключение — планка и прочее «на время», где к схеме
# приписана единица: «3×30–60 сек».
_TARGET_SECONDS_SUFFIX = " сек"


# ---------- program catalog: time and equipment ----------
#
# Новичок на странице готовой программы первым делом спрашивает «подойдёт ли
# мне»: сколько это по времени и есть ли в моём зале нужное. Оборудование —
# по каноническому (русскому) имени упражнения, только для тех, что стоят в
# WORKOUT_PROGRAMS: каталог небольшой и меняется руками, а новое упражнение без
# строки здесь test_catalog_program_meta поймает. Подписи — ключи
# program.equipment.<тег> во всех каталогах.
EQUIPMENT_ORDER = ("barbell", "rack", "dumbbells", "bench", "cable", "machine", "bars")

PROGRAM_EXERCISE_EQUIPMENT: dict[str, tuple[str, ...]] = {
    "Болгарские выпады": ("dumbbells", "bench"),
    "Выпады с гантелями": ("dumbbells",),
    "Гиперэкстензия": ("machine",),
    "Жим в тренажёре": ("machine",),
    "Жим в тренажёре на плечи": ("machine",),
    "Жим гантелей лёжа на полу": ("dumbbells",),
    "Жим гантелей на наклонной скамье": ("dumbbells", "bench"),
    "Жим гантелей сидя": ("dumbbells", "bench"),
    "Жим гантелей стоя": ("dumbbells",),
    "Жим ногами": ("machine",),
    "Жим штанги лёжа": ("barbell", "bench"),
    "Жим штанги стоя": ("barbell", "rack"),
    "Мёртвый жук": (),
    "Обратные выпады с гантелями": ("dumbbells",),
    "Отведение ноги в кроссовере": ("cable",),
    "Отжимания на брусьях": ("bars",),
    "Отжимания от возвышения": ("bench",),
    "Отжимания от пола": (),
    "Планка": (),
    "Подтягивания": ("bars",),
    "Подъём гантелей на бицепс": ("dumbbells",),
    "Подъём гантелей на бицепс молотом": ("dumbbells",),
    "Подъём гантелей на бицепс на наклонной скамье": ("dumbbells", "bench"),
    "Подъём на носки стоя": ("machine",),
    "Подъём ног в висе": ("bars",),
    "Подъём штанги на бицепс": ("barbell",),
    "Присед с гантелями": ("dumbbells",),
    "Присед с гирей у груди": ("dumbbells",),
    "Присед со штангой": ("barbell", "rack"),
    "Разведение гантелей в стороны": ("dumbbells",),
    "Разведение ног в тренажёре": ("machine",),
    "Разгибание гантели за головой": ("dumbbells",),
    "Разгибание на трицепс на блоке": ("cable",),
    "Разгибание на трицепс на блоке с канатом": ("cable",),
    "Разгибание ног в тренажёре": ("machine",),
    "Румынская тяга": ("barbell",),
    "Сведение рук в кроссовере": ("cable",),
    "Сведение рук в тренажёре «бабочка»": ("machine",),
    "Сгибание ног в тренажёре": ("machine",),
    "Сгибание ног сидя в тренажёре": ("machine",),
    "Сгибание рук в блоке": ("cable",),
    "Скручивания": (),
    "Скручивания в блоке": ("cable",),
    "Становая тяга": ("barbell",),
    "Тяга верхнего блока": ("cable",),
    "Тяга гантели в наклоне": ("dumbbells", "bench"),
    "Тяга двух гантелей в наклоне": ("dumbbells",),
    "Тяга к лицу": ("cable",),
    "Тяга на прямых ногах с гантелями": ("dumbbells",),
    "Тяга нижнего блока": ("cable",),
    "Тяга штанги в наклоне": ("barbell",),
    "Французский жим": ("barbell", "bench"),
    "Фронтальный присед": ("barbell", "rack"),
    "Хип-траст со штангой": ("barbell", "bench"),
    "Ягодичный мостик": (),
    "Ягодичный мостик на одной ноге": (),
    "Ягодичный мостик со штангой": ("barbell", "bench"),
}

# Минут на подход вместе с отдыхом — по нижней границе повторов в схеме:
# тяжёлые 3–5 повторов отдыхают дольше, лёгкие 10+ — короче. Плюс разминка.
_SCHEME = re.compile(r"(\d+)\s*[x\u00d7]\s*(\d+)")
_WARMUP_MINUTES = 5


def _set_minutes(target: str) -> tuple[int, float]:
    """(подходов, минут на подход) по схеме «3×6–10», «3×30–60 сек»."""
    m = _SCHEME.search(target or "")
    if m is None:
        return 0, 0.0
    sets, low = int(m.group(1)), int(m.group(2))
    if target.endswith(_TARGET_SECONDS_SUFFIX):
        return sets, 1.5
    if low <= 5:
        return sets, 3.5
    if low <= 8:
        return sets, 2.5
    return sets, 2.0


def program_minutes(key: str) -> int:
    """Средняя длительность дня программы, минут, округлено до 5."""
    program = PROGRAM_BY_KEY[key]
    days = []
    for _day_name, exercises in program["days"]:
        total = float(_WARMUP_MINUTES)
        for _ex, target in exercises:
            sets, per_set = _set_minutes(target)
            total += sets * per_set
        days.append(total)
    return int(5 * round(sum(days) / len(days) / 5))


def program_equipment(key: str, lang: str) -> list[str]:
    """Что понадобится в зале — подписи на языке атлета, в порядке EQUIPMENT_ORDER."""
    tags = {
        tag
        for _day_name, exercises in PROGRAM_BY_KEY[key]["days"]
        for ex, _target in exercises
        for tag in PROGRAM_EXERCISE_EQUIPMENT.get(ex, ())
    }
    return [i18n.t_in(lang, f"program.equipment.{tag}") for tag in EQUIPMENT_ORDER if tag in tags]


def localized_target(target: str | None, lang: str) -> str | None:
    """Схема подходов на языке пользователя.

    Возвращает строку как есть во всех случаях, кроме единственного, где в схеме
    есть слово: секунды. Подменять цифры и «×» нечем и незачем, а «сек» рядом с
    английским названием упражнения — та же протечка, что и русская группа мышц
    в теге, только незаметнее: глаз пропускает три буквы в конце строки.
    """
    if not target or lang == i18n.DEFAULT_LANG:
        return target
    if target.endswith(_TARGET_SECONDS_SUFFIX):
        base = target[: -len(_TARGET_SECONDS_SUFFIX)]
        return f"{base} {i18n.t_in(lang, 'program.target.seconds')}"
    return target


def relocalized_target(target: str | None, lang: str) -> str | None:
    """Схема подходов, записанная на ЛЮБОМ из языков, — на `lang`.

    `localized_target` знает только путь из русского (так схемы лежат в
    каталоге). А схема программы, которую тренер назначает атлету, лежит на
    языке тренера: англоязычный тренер отдал бы «3×30–60 sec» и «3 sets»
    (formatting.build_routine_target) русскому атлету как есть. Слово в
    схеме бывает только в этих двух видах; цифры и «×» возвращаются как есть.
    """
    if not target:
        return target
    for src in i18n.SUPPORTED:
        suffix = f" {i18n.t_in(src, 'program.target.seconds')}"
        if target.endswith(suffix):
            return localized_target(target[: -len(suffix)] + _TARGET_SECONDS_SUFFIX, lang)
        head, _, tail = i18n.t_in(src, "routine.target_sets_only", sets="\0").partition("\0")
        if target.startswith(head) and target.endswith(tail) and len(target) > len(head) + len(tail):
            middle = target[len(head): len(target) - len(tail)]
            if middle.isdigit():
                return i18n.t_in(lang, "routine.target_sets_only", sets=int(middle))
    return target


async def instantiate_program(
    user_id: int, key: str, name: str, revived: list[int] | None = None
) -> int:
    """Каталожная программа → своя копия в аккаунте пользователя.

    Общая для бота (handlers/routines.py, «➕ Добавить себе») и REST `/v1`
    (api_v1_programs.add_catalog_program) — вторая реализация каталога
    развелась бы точно так же, как чуть не развелись переводы упражнений.

    Имена дней и описание пишутся В БАЗУ на языке, который активен сейчас
    (i18n.get_lang() — ContextVar, выставленный вызывающей стороной), — это
    снимок, как и у названия сфорканного упражнения: дальше это данные
    пользователя, он их сам переименовывает. Перевод — только при смене языка
    аккаунта и только нетронутого (db.relocalize_catalog_copies).
    Состав дней передаётся КАНОНИЧЕСКИМИ именами шаблонов, а не переведёнными:
    db.create_routine_from_program по ним ищет упражнение и форкает шаблон, и
    английское имя он бы не нашёл.

    `revived` — куда сложить id упражнений, которые программа достала из
    архива (см. db.create_routine_from_program): и бот, и `/v1` говорят о
    них атлету, а не теряют упражнение из дня молча.
    """
    lang = i18n.get_lang()
    if revived is None:
        revived = []  # из архива достаём всегда; список нужен только тому, кто о нём скажет
    program_id = await db.create_program(
        user_id, name, source="catalog", source_ref=key,
        description=localized_program_description(key, lang),
    )
    for i, (_day_name, exercises) in enumerate(PROGRAM_BY_KEY[key]["days"]):
        localized_exercises = [
            (ex, localized_target(target, lang)) for ex, target in exercises
        ]
        await db.create_routine_from_program(
            user_id,
            localized_program_day_name(key, i, lang),
            localized_exercises,
            program_id=program_id,
            revived=revived,
        )
    return program_id


# ---------- Мишени внутри группы (недельный объём программы) ----------
#
# Группа каталога — слишком крупная единица для объёма: «Плечи» складывают
# жимы с махами в стороны и тягой к лицу, «Ноги» — присед с сгибаниями и
# подъёмом на носки. Тренер видел «плечи 16» и не замечал, что на среднюю
# дельту там три подхода в неделю (даже когда атлет сам сказал, что плечи
# отстают), а «ноги 13» прятали пять подходов на квадрицепс. Поэтому у
# упражнений этих двух групп есть ОДНА основная мишень — по ней
# ai_trainer._weekly_sets_by_target считает объём предложенной программы.
#
# Ключ — каноническое русское имя шаблона, то есть идентичность
# (exercises.original_name), а не показанное имя: по нему же ключуются
# картинки и описания. Свои упражнения без шаблона мишени не имеют и
# считаются только в группу.
#
# Приводящие (сведение ног) — своя мишень «adductors», а не ягодицы: это
# другая мышца, и записать её в ягодицы значило бы показать тренеру объём на
# ягодицы, которого нет. Минимума у неё нет, и в отчёт она попадает, только
# если в программе есть.
MUSCLE_TARGETS_BY_GROUP: dict[str, tuple[str, ...]] = {
    "Плечи": ("front_delts", "side_delts", "rear_delts"),
    "Ноги": ("quads", "hamstrings", "glutes", "calves", "adductors"),
}

# Мишени, которые показываются только при ненулевом объёме.
OPTIONAL_MUSCLE_TARGETS: frozenset[str] = frozenset({"adductors"})

EXERCISE_MUSCLE_TARGET: dict[str, str] = {
    # ---------- Плечи ----------
    "Жим штанги стоя": "front_delts",
    "Швунг жимовой": "front_delts",
    "Жим гантелей сидя": "front_delts",
    "Жим гантелей стоя": "front_delts",
    "Жим Арнольда": "front_delts",
    "Жим в тренажёре на плечи": "front_delts",
    "Жим штанги сидя": "front_delts",
    "Жим гантели одной рукой": "front_delts",
    "Жим в Смите стоя": "front_delts",
    "Жим гантелей стоя поочерёдно": "front_delts",
    "Жим гантелей стоя нейтральным хватом": "front_delts",
    "Жим на блоке сидя": "front_delts",
    "Жим штанги из-за головы стоя": "front_delts",
    "Подъём гантелей перед собой": "front_delts",
    "Подъём штанги перед собой": "front_delts",
    "Подъём руки перед собой на блоке": "front_delts",
    "Разведение гантелей в стороны": "side_delts",
    "Разведение гантелей в стороны сидя": "side_delts",
    "Разведение гантели в сторону одной рукой": "side_delts",
    "Махи в кроссовере": "side_delts",
    # Тяга к подбородку широким хватом — в первую очередь средняя дельта.
    "Тяга штанги к подбородку": "side_delts",
    "Тяга гантелей к подбородку": "side_delts",
    "Тяга к подбородку на блоке": "side_delts",
    "Разведение гантелей в наклоне": "rear_delts",
    "Разведение гантелей в наклоне сидя": "rear_delts",
    "Обратные разведения в тренажёре": "rear_delts",
    "Обратное разведение в кроссовере": "rear_delts",
    "Тяга к лицу": "rear_delts",
    "Жим на блоке стоя на плечи": "front_delts",
    "Подъём блина перед собой": "front_delts",
    "Кубинский жим": "front_delts",
    "Разведение на блоке сидя": "side_delts",
    "Подъём гантелей в плоскости лопатки": "side_delts",
    "Разведение в наклоне на нижнем блоке": "rear_delts",
    "Разведение гантелей лёжа на заднюю дельту": "rear_delts",
    "Разведение гантелей в наклоне с упором головы на скамью": "rear_delts",
    "Разведение гантели лёжа на боку": "rear_delts",
    "Тяга штанги в наклоне на заднюю дельту": "rear_delts",
    "Тяга каната на заднюю дельту": "rear_delts",
    # Ротация наружу — задняя часть манжеты, ближе всего к задней дельте.
    "Наружная ротация плеча с гантелью": "rear_delts",
    "Наружная ротация плеча на блоке": "rear_delts",
    # ---------- Ноги ----------
    "Присед со штангой": "quads",
    "Присед Зерхера": "quads",
    "Фронтальный присед": "quads",
    "Присед в Смите": "quads",
    "Жим ногами": "quads",
    "Гак-присед": "quads",
    "Выпады с гантелями": "quads",
    "Выпады со штангой": "quads",
    "Болгарские выпады": "quads",
    "Зашагивания на платформу": "quads",
    "Разгибание ног в тренажёре": "quads",
    "Присед с гирей у груди": "quads",
    "Приседания без веса": "quads",
    "Выпады в ходьбе со штангой": "quads",
    "Присед в полную амплитуду со штангой": "quads",
    "Присед на ящик со штангой": "quads",
    "Присед с гантелями": "quads",
    "Присед с широкой постановкой ног": "quads",
    "Присед с узкой постановкой ног": "quads",
    "Гак-присед со штангой за спиной": "quads",
    "Жим ногами узкой постановкой": "quads",
    "Обратные выпады с гантелями": "quads",
    "Зашагивания на платформу со штангой": "quads",
    "Сплит-присед в Смите": "quads",
    "Плие-присед с гантелью": "quads",
    "Присед с гантелями на скамью": "quads",
    "Разгибание одной ноги в тренажёре": "quads",
    "Румынская тяга": "hamstrings",
    "Взятие штанги на грудь": "hamstrings",
    "Тяга на прямых ногах": "hamstrings",
    "Тяга на прямых ногах с гантелями": "hamstrings",
    "Тяга на прямых ногах в Смите": "hamstrings",
    "Сгибание ног в тренажёре": "hamstrings",
    "Сгибание ног сидя в тренажёре": "hamstrings",
    "Сгибание ног стоя": "hamstrings",
    "Гудморнинг": "hamstrings",
    "Подъём корпуса в глют-хам тренажёре": "hamstrings",
    "Ягодичный мостик": "glutes",
    "Ягодичный мостик со штангой": "glutes",
    "Ягодичный мостик на одной ноге": "glutes",
    "Хип-траст со штангой": "glutes",
    "Разведение ног в тренажёре": "glutes",
    "Отведение ноги в кроссовере": "glutes",
    "Обратная гиперэкстензия": "glutes",
    "Тяга каната между ног на блоке": "glutes",
    "Свинги с гирей одной рукой": "glutes",
    "Подъём на носки стоя": "calves",
    "Подъём на носки сидя": "calves",
    "Жим носками в тренажёре": "calves",
    "Подъём на носки со штангой стоя": "calves",
    "Подъём на носки с гантелями стоя": "calves",
    "Подъём на носки в Смите": "calves",
    "Подъём на носки сидя со штангой": "calves",
    "Сведение ног в тренажёре": "adductors",
    "Гак-присед в тренажёре узкой постановкой": "quads",
    "Обратные выпады со штангой с платформы": "quads",
    "Выпады в ходьбе без веса": "quads",
    "Зашагивание с подъёмом колена": "quads",
    "Присед лёжа в тренажёре": "quads",
    "Становая тяга на блоке": "hamstrings",
    "Глют-хам рейз на скамье без тренажёра": "hamstrings",
    "Румынская тяга на одной ноге с гирей": "hamstrings",
    "Подъём на носки сидя с гантелью одной ногой": "calves",
    "Подъём на носки «ослик»": "calves",
    "Приведение ноги на блоке": "adductors",
    "Отведение ноги назад в тренажёре": "glutes",
    "Махи в стороны в тренажёре": "side_delts",
    "Горизонтальный жим ногами": "quads",
    "Жим ногами одной ногой": "quads",
    "Выпады в ходьбе с гантелями": "quads",
    "Боковые выпады с гантелями": "adductors",
    "Y-подъём на наклонной скамье": "side_delts",
    "Сисси-присед": "quads",
    "Нордические сгибания": "hamstrings",
    "Стульчик у стены": "quads",
    "Пистолетик": "quads",
    "Шаги в сторону с резинкой": "glutes",
    "Свинги с гирей двумя руками": "hamstrings",
    "Трастер со штангой": "quads",
}


def muscle_target_group(target: str) -> Optional[str]:
    """Каноническое имя группы, которой принадлежит мишень."""
    for group, targets in MUSCLE_TARGETS_BY_GROUP.items():
        if target in targets:
            return group
    return None


def localized_muscle_target_name(target: str, lang: str) -> str:
    """Имя мишени («Средняя дельта» / «Side delts») на языке `lang`.

    Резолвится на каждом вызове, а не на импорте: процесс один на всех
    (см. tests/test_no_frozen_language.py).
    """
    return i18n.t_in(lang, f"muscle_target.{target}.name")


def muscle_target_for(identity: Optional[str], group: Optional[str]) -> Optional[str]:
    """Мишень упражнения по идентичности шаблона — только если упражнение
    стоит в группе своей мишени (перенесённое атлетом в другую группу мишень
    прежней не набирает). Одно правило для объёма программы
    (ai_trainer._weekly_sets_by_target_canonical) и объёма по истории
    (coach_facts.balance_report)."""
    target = EXERCISE_MUSCLE_TARGET.get(identity or "")
    if target is None or group != muscle_target_group(target):
        return None
    return target


# ---------- паттерны движений и раскладка становой ----------
#
# Шесть базовых паттернов: присед, наклон (hinge), жим горизонтальный и
# вертикальный, тяга горизонтальная и вертикальная. Нужны отчёту «слабые
# места» (coach_facts.balance_report): «по объёму всё в норме, но вертикальной
# тяги за месяц ни одной» — то, что из подходов на группу не видно.
#
# Правило — по словам в идентичности шаблона (или в своём названии
# упражнения без шаблона), с оглядкой на группу: «жим» в группе «Плечи» —
# вертикальный, в «Груди» — горизонтальный. Изоляция (разведения, сгибания,
# разгибания, пулловер) паттерном не считается — None.
MOVEMENT_PATTERNS: tuple[str, ...] = (
    "squat", "hinge", "horizontal_push", "vertical_push", "horizontal_pull", "vertical_pull",
)

_HINGE_WORDS = (
    "становая", "румынская", "тяга на прямых ногах", "гудморнинг", "мостик", "хип-траст",
    "гиперэкстензия", "свинги", "тяга с плинтов", "глют-хам", "тяга каната между ног",
    "deadlift", "rdl", "romanian", "good morning", "hip thrust", "glute bridge",
    "hyperextension", "kettlebell swing",
)
_SQUAT_WORDS = (
    "присед", "жим ногами", "выпад", "зашагиван", "squat", "leg press", "lunge", "step-up", "step up",
)
_VERTICAL_PULL_WORDS = (
    "подтягивания", "тяга верхнего блока", "тяга блока на коленях", "шотган",
    "pull-up", "pullup", "pull up", "chin-up", "chinup", "chin up", "pulldown", "pull down",
)
_HORIZONTAL_PULL_EXCEPTIONS = ("австралийск", "inverted row")


def movement_pattern(name: Optional[str], group: Optional[str]) -> Optional[str]:
    """Паттерн движения по имени (идентичность шаблона или своё название) и
    канонической группе; None — изоляция или не узнали."""
    n = (name or "").lower()
    if not n:
        return None
    if any(w in n for w in _HINGE_WORDS):
        return "hinge"
    if any(w in n for w in _SQUAT_WORDS):
        return "squat"
    if any(w in n for w in _HORIZONTAL_PULL_EXCEPTIONS):
        return "horizontal_pull"
    if any(w in n for w in _VERTICAL_PULL_WORDS):
        return "vertical_pull"
    if group == "Спина" and (n.startswith("тяга") or " row" in f" {n}"):
        return "horizontal_pull"
    if group == "Плечи" and ("жим" in n or "press" in n):
        return "vertical_push"
    if group == "Грудь" and any(w in n for w in ("жим", "отжимания", "press", "push-up", "push up", "dip")):
        return "horizontal_push"
    if group == "Трицепс" and "жим" in n and "лёжа" in n:
        return "horizontal_push"
    return None


# Становая (классика, сумо, с дефицитом, с плинтов, трэп-гриф) стоит в группе
# «Спина», но работают в ней в первую очередь ягодицы и бицепс бедра, а
# разгибатели спины держат корпус. Целиком в спину она завышала объём спины
# и прятала от отчёта работу задней цепи ног. Поэтому подход становой — это
# 0.5 подхода спине и 0.5 ногам (по 0.25 на бицепс бедра и ягодицы). Доли
# круглые нарочно: точнее по ЭМГ всё равно не сказать, а честная половина
# лучше, чем ноль или единица. Только пока упражнение стоит в «Спине»: если
# атлет сам перенёс его в «Ноги», его решение старше.
DEADLIFT_SPLIT_GROUPS: dict[str, float] = {"Спина": 0.5, "Ноги": 0.5}
DEADLIFT_SPLIT_TARGETS: dict[str, float] = {"hamstrings": 0.25, "glutes": 0.25}


def volume_split(
    identity: Optional[str], name: Optional[str], group: Optional[str]
) -> tuple[dict[str, float], dict[str, float]]:
    """({группа: доля подхода}, {мишень: доля подхода}) для одного подхода.

    Обычное упражнение — целиком в свою группу и (если есть) мишень; становая
    в «Спине» — по DEADLIFT_SPLIT_*."""
    probe = (identity or name or "").lower()
    if group == "Спина" and ("становая" in probe or "deadlift" in probe):
        return dict(DEADLIFT_SPLIT_GROUPS), dict(DEADLIFT_SPLIT_TARGETS)
    groups = {group: 1.0} if group else {}
    target = muscle_target_for(identity, group)
    return groups, ({target: 1.0} if target else {})
