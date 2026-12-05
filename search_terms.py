"""Приведение слов к основе, чтобы поиск упражнений находил словоформы —
кириллица и латиница сразу, независимо от языка интерфейса.

«Приседания со штангой» должно находить «Присед со штангой», «жимы» — «Жим»,
«тяги» — «Тяга», а «squats»/«curls» — «Squat»/«Curl». Раньше поиск был одной
подстрокой целиком (`LIKE '%запрос%'`), и любая другая форма слова — или
лишнее слово посередине названия — давала «ничего не нашлось» при полном
каталоге.

Полноценный стеммер тут избыточен: названия упражнений — короткие именные
группы из десятка знакомых слов. Хватает отсечения самых частых окончаний, но с
одним важным свойством: **основа только укорачивает слово и никогда не меняет
его начало**. Поэтому основа запроса всегда остаётся префиксом искомого слова, и
поиск подстрокой по основе работает в обе стороны — «присед» и «приседания» оба
дают `присед`, который лежит внутри и «Приседа», и «Приседаний». То же для
английского: «squat» и «squats» оба дают `squat`.

Второе: запрос режется на слова, и каждое слово ищется отдельно. «жим лёжа»
находит «Жим штанги лёжа», хотя целиком такой подстроки в названии нет.

Оба языка распознаются БЕЗ привязки к языку интерфейса (см. i18n.get_lang()) —
как и в voice_parse.py (см. его шапку): англоязычный атлет может напечатать
русское название упражнения и наоборот, а кириллица с латиницей не пересекаются
ни в одном слове, так что пробовать обе морфологии сразу можно безопасно —
кириллический разбор не может случайно сработать на латинском слове и наоборот.

Английские окончания не похожи на русские (`squats`→`squat`, `curls`→`curl`,
`pressing`→`press`) — это не морфология, а плоский список суффиксов, ровно тот
же по духу набор допущений, что и русский `_SUFFIXES`, но написанный заново
(см. `_stem_en`), а не встроенный в общий цикл.
"""

from __future__ import annotations

import difflib
import functools
import re
import unicodedata

# Ниже этой длины основу не режем: «тяг» ещё осмысленно, «т» уже совпадёт с
# доброй половиной каталога. Общая граница для обоих языков.
_MIN_STEM = 3

# Отглагольное существительное — самый частый источник расхождения с каталогом:
# «Присед» против «Приседаний», «Сгибание» против «Сгибаний». Суффикс и падежное
# окончание срезаются одним куском: если сначала снять «-ия», то от «приседания»
# останется «приседан», а такого куска в «Приседе» нет.
_NOUN_SUFFIXES = (
    "аниями", "ениями", "аниях", "ениях", "аниям", "ениям", "анием", "ением",
    "ания", "ании", "аний", "анию", "ения", "ении", "ений", "ению",
    "ание", "ение", "ани", "ени",
)

# Падежные и родовые окончания.
_ENDINGS = (
    "ыми", "ими", "ого", "его", "ому", "ему", "ями", "ами", "иях", "ыях",
    "ах", "ях", "ев", "ов", "ым", "им", "ом", "ем", "ам", "ям", "их", "ых",
    "ий", "ый", "ой", "ей", "ая", "яя", "ое", "ее", "ые", "ие", "ию", "ья",
    "ии", "ия", "ье", "ью",
    "а", "е", "и", "й", "о", "у", "ы", "ь", "э", "ю", "я",
)

# Порядок важен: длинный хвост проверяется раньше короткого, иначе «ями» в
# «гантелями» срезалось бы как «и» и оставляло «гантеля».
_SUFFIXES = tuple(sorted(_NOUN_SUFFIXES + _ENDINGS, key=len, reverse=True))

_CYRILLIC_RE = re.compile(r"[а-яё]", re.IGNORECASE)
_WORD_RE = re.compile(r"[^\W_]+", re.UNICODE)


def fold(text: str) -> str:
    """Регистр и ё→е — «лежа» и «лёжа» должны быть одним словом. У латиницы
    снимаются диакритики («jalón» = «jalon», «Rücken» = «rucken», турецкая
    «ı» = «i», «ß» = «ss»): на телефоне их часто не набирают."""
    lowered = text.lower().replace("ё", "е")
    if lowered.isascii():
        return lowered
    return "".join(_fold_latin(ch) for ch in lowered)


@functools.lru_cache(maxsize=4096)
def _fold_latin(ch: str) -> str:
    if ch == "ß":
        return "ss"
    if ch == "ı":
        return "i"
    # Отдельная комбинируемая метка: турецкое «İ».lower() — это «i» плюс
    # U+0307, и набранное в NFD «jalón» везёт ударение отдельным знаком. Без
    # срезки «İtiş» не совпадал с «itiş», а метка рвала слово на два.
    if unicodedata.combining(ch):
        return ""
    # Кириллицу не трогаем: «й» без бреве стала бы «и».
    decomposed = unicodedata.normalize("NFD", ch)
    if decomposed[0].isascii() and len(decomposed) > 1:
        return decomposed[0]
    return ch


def _stem_ru(folded: str) -> str:
    for suffix in _SUFFIXES:
        if folded.endswith(suffix):
            candidate = folded[: -len(suffix)]
            # Слишком короткий остаток — значит хвост был частью корня («жа» из
            # «лёжа» оставила бы «л»), и слово берём целиком.
            return candidate if len(candidate) >= _MIN_STEM else folded
    return folded


def _stem_en(folded: str) -> str:
    """Основа одного латинского слова. Порядок проверок — от длинного
    суффикса к короткому, как и у _stem_ru: "-ing" и "-es" проверяются раньше
    голого "-s", иначе "crunches" срезалось бы всего на одну букву и
    оставляло "crunche" вместо "crunch"."""
    if folded.endswith("ing"):
        candidate = folded[: -len("ing")]
        return candidate if len(candidate) >= _MIN_STEM else folded
    if folded.endswith("es"):
        candidate = folded[: -len("es")]
        return candidate if len(candidate) >= _MIN_STEM else folded
    # "ss" в конце — часть корня, а не окончание мн. числа («press» — не форма
    # множественного числа от «pres»): без этой защиты обычный «press» в
    # запросе срезался бы до «pres» и терял точность без всякой пользы (сам
    # «press» и так подстрока себя самого).
    if folded.endswith("s") and not folded.endswith("ss"):
        candidate = folded[: -len("s")]
        return candidate if len(candidate) >= _MIN_STEM else folded
    return folded


def stem(word: str) -> str:
    """Основа одного слова. Цифры и аббревиатуры остаются как есть."""
    folded = fold(word)
    if _CYRILLIC_RE.search(folded):
        return _stem_ru(folded)
    return _stem_en(folded)


def query_stems(query: str) -> list[str]:
    """Основы всех слов запроса — условия поиска, которые должны выполниться все
    сразу. Пустой список означает, что искать не по чему (пробелы, пунктуация)."""
    return [stem(word) for word in _WORD_RE.findall(query)]


# Синонимы: человек называет упражнение или мышцу своим словом, а в каталоге
# стоит другое. Стемминг тут бессилен по определению — «махи» и «разведение»
# не однокоренные, сколько окончаний ни срезай.
#
# Проверено прогоном человеческих запросов по каталогу: морфология работает
# («приседания» находят «Присед», «жим лёжа гантели» — «Жим гантелей лёжа»), а
# спотыкались ровно синонимы — «махи в стороны», «разводка», «икры».
#
# Ключ — основа слова из запроса, значения — основы, любая из которых
# засчитывается. Отношение НЕ симметричное: «икры» должны находить «Подъём на носки», а
# запрос «носки» незачем расширять до икр — он и так точен. Поэтому таблица
# односторонняя, и обратные пары добавляются только там, где обе формулировки
# ходовые.
#
# Осторожно с широкими словами: «спина» ушла бы в «Тягу», «Гиперэкстензию» и
# «Становую» разом, то есть в треть каталога, — названия групп мышц уже есть на
# экране выбора группы, и дублировать их поиском смысла нет. Здесь только те
# случаи, где иначе НЕ НАХОДИТСЯ НИЧЕГО.
_SYNONYMS: dict[str, tuple[str, ...]] = {
    # Движение названо другим словом
    "мах": ("мах", "развед"),           # «махи в стороны» → Разведение гантелей в стороны
    "разводк": ("развед",),             # «разводка» → Разведение
    "разведен": ("развед",),
    "сведен": ("свед",),
    "бабочк": ("бабочк", "свед"),       # тренажёр «бабочка» = Сведение рук
    "пек": ("бабочк", "свед"),          # pec-deck
    "брус": ("брус", "отжиман"),
    "турник": ("подтягиван",),
    "качел": ("мах", "развед"),
    # Мышца вместо движения
    "икр": ("носк",),                   # «икры» → Подъём на носки
    "голен": ("носк",),
    "пресс": ("пресс", "скручиван", "планк", "подъем ног"),
    "кор": ("планк", "скручиван"),
    "трапец": ("шраг",),
    "ягодиц": ("ягодичн", "мостик", "присед", "выпад"),
    "квадрицепс": ("присед", "разгибание ног", "жим ногами"),
    # Ключ — ОДНО слово: запрос режется по словам, и составной ключ вроде
    # «бицепс бедра» не сработал бы никогда.
    "бедр": ("сгибание ног", "румынск", "бедр"),
    "поясниц": ("гиперэкстенз",),
    "предплеч": ("запяст",),
    # Разговорные названия снаряда и хвата
    "жимовой": ("жим",),
    "штанг": ("штанг", "ez"),
    "гантел": ("гантел",),
    "блок": ("блок", "кроссовер"),
    "кроссовер": ("кроссовер", "блок"),
    "смит": ("смит",),
    # «В тренажёре» в зале говорят и про блочную стойку: «вертикальная тяга в
    # тренажёре» — это «Тяга верхнего блока», где слова «тренажёр» нет.
    # 04.12 атлет не нашёл её так и завёл своё упражнение.
    "тренажер": ("тренажер", "блок", "кроссовер", "смит"),
}

# Тот же приём для английского каталога (см. seed_data.localized_exercise_name
# — англоязычные имена шаблонов живут в locales/en.json, а не сочиняются тут):
# ключ — основа английского слова запроса, значения — то, что реально стоит в
# английских названиях (Barbell Bench Press, Dumbbell Curl, Barbell Squat...).
# Тот же принцип «только там, где иначе НЕ НАХОДИТСЯ НИЧЕГО» и та же
# несимметричность — не копия русской таблицы, а отдельный набор пробелов
# именно английского каталога.
_SYNONYMS_EN: dict[str, tuple[str, ...]] = {
    # Muscle name instead of the movement — English catalog names never say
    # "abs"/"core"/"traps"/"quads"/"hamstrings"/"forearms" outright.
    "ab": ("crunch", "plank", "twist", "rollout", "leg raise"),
    "abs": ("crunch", "plank", "twist", "rollout", "leg raise"),
    "core": ("crunch", "plank"),
    "trap": ("shrug",),
    # Bare "press"/"curl"/"extension"/"raise" are too broad on their own
    # (they'd pull in every bench/overhead press, biceps/wrist curl, or
    # triceps/hyperextension in the catalog) — the same trap the Russian
    # "квадрицепс"/"бедр" entries avoid by keying off the full two-word
    # catalog phrase ("leg press", "leg curl", "leg extension", "leg raise")
    # instead of the bare movement word.
    "quad": ("squat", "leg extension", "leg press"),
    "hamstring": ("leg curl", "romanian", "stiff"),
    "forearm": ("wrist",),
    # Colloquial equipment/name that isn't the catalog's own word.
    "pulley": ("cable",),                 # "low pulley curl" → Cable ...
    "bar": ("bar", "dip"),                 # "dip bars" → Dips (no "bar" in the name)
    "military": ("overhead",),            # "military press" → Standing Barbell Overhead Press
}


# Остальные языки продукта (es, pt, de, fr, tr): мышца вместо движения — тот
# же принцип, что у _SYNONYMS_EN. Ключи — основы после fold и _stem_en
# («abdominales» → «abdominal»), значения — то, что стоит в названиях каталога
# этих языков (locales/<язык>.json, exercise.*.name).
_SYNONYMS_OTHER: dict[str, tuple[str, ...]] = {
    # es
    "abdominal": ("plancha", "crunch", "abdominal", "elevacion de piernas", "prancha", "elevacao de pernas"),
    "trapecio": ("encogimiento",),
    "isquiotibial": ("rumano", "femoral"),
    "pantorrilla": ("gemelo",),
    "gluteo": ("gluteo", "hip thrust", "puente"),
    "antebrazo": ("muneca",),
    # pt
    "abdominai": ("prancha", "abdominal", "elevacao de pernas"),
    "abdomen": ("prancha", "abdominal", "elevacao de pernas"),
    "trapezio": ("encolhimento",),
    "posterior": ("romeno", "flexora"),
    "antebraco": ("punho",),
    # de
    "bauch": ("plank", "crunch", "beinheben"),
    "trapez": ("shrug",),
    "beinbeuger": ("rumanisch", "beinbeuger"),
    "unterarm": ("handgelenk",),
    # fr
    "abdo": ("gainage", "crunch", "releve de jambes"),
    "trapeze": ("shrug",),
    "ischio": ("roumain", "leg curl"),
    "fessier": ("fessier", "hip thrust"),
    # tr
    "karin": ("plank", "mekik", "bacak kaldirma"),
    "kalca": ("glute", "hip thrust"),
}


def expand(stem_value: str) -> tuple[str, ...]:
    """Во что может превратиться основа запроса. Сама основа всегда в списке —
    синонимы ДОБАВЛЯЮТ варианты, а не подменяют исходное слово. Обе таблицы
    (ru/en) проверяются разом — основы не пересекаются между алфавитами, так
    что нет риска подставить не тот язык."""
    alts = _SYNONYMS.get(stem_value) or _SYNONYMS_EN.get(stem_value) or _SYNONYMS_OTHER.get(stem_value)
    if not alts:
        return (stem_value,)
    return tuple(dict.fromkeys((stem_value, *alts)))


# Устойчивые сочетания из двух слов. По словам они не ловятся: «бицепс бедра»
# требовал бы и «бицепс», и «бедро» в одном названии, а в каталоге лежит
# «Сгибание ног» — ни одного из этих слов. Проверяется до разбиения на слова.
_PHRASES: dict[str, tuple[str, ...]] = {
    # Тяги по плоскости — так их называют тренеры и программы, а в каталоге
    # они по снаряду: «Тяга верхнего блока», «Тяга нижнего блока».
    "вертикальная тяга": ("тяга верхнего блока", "подтягиван", "вертикальн"),
    "тяга вертикальная": ("тяга верхнего блока", "подтягиван", "вертикальн"),
    "горизонтальная тяга": ("тяга нижнего блока", "рычажн", "горизонтальн"),
    "тяга горизонтальная": ("тяга нижнего блока", "рычажн", "горизонтальн"),
    "бицепс бедра": ("сгибание ног", "румынск", "тяга на прямых"),
    "задняя поверхность бедра": ("сгибание ног", "румынск"),
    "низ спины": ("гиперэкстенз",),
}
# Пучки дельт и «верх груди» сюда НЕ попали намеренно. Поиск идёт подстрокой, и
# «задняя дельта» → «наклон» вытаскивала жимы на наклонной скамье, то есть
# грудь вместо плеч. Неверный ответ первым в выдаче хуже, чем отсутствие
# синонима: во втором случае человек переформулирует, в первом — добавит не то
# упражнение и заметит это через месяц в статистике.

# Тот же приём для английского: словосочетание, которое по отдельным словам
# не ловится ни стеммингом, ни _SYNONYMS_EN.
_PHRASES_EN: dict[str, tuple[str, ...]] = {
    "hip thrust": ("glute", "bridge"),     # common gym term for Barbell Glute Bridge
    "low back": ("hyperextension",),
}

# Объединены один раз на модуль, а не на каждый вызов query_groups: словари
# маленькие и неизменные после импорта.
_ALL_PHRASES: dict[str, tuple[str, ...]] = {**_PHRASES, **_PHRASES_EN}


def has_stem(text: str, variant: str) -> bool:
    """Есть ли `variant` в `text` (оба уже сложены через fold) — где угодно,
    в том числе внутри слова. Только с начала слова было мало: «тяга» не
    находила «Подтягивания», «жим» — «Отжимания», «lift» — «Deadlift»,
    «extension» — «Hyperextension». Совпадение с начала слова при этом ценнее
    — его поднимает наверх `starts_word` (см. `word_start_miss`)."""
    return variant in text


def starts_word(text: str, variant: str) -> bool:
    """Есть ли в `text` слово, НАЧИНАЮЩЕЕСЯ с `variant`. Граница слова — начало
    строки или не-буква/не-цифра перед вариантом (пробел, дефис, кавычка), так
    что «Гак-присед» начинается со слова «присед», а «...узкой постановкой» со
    слова «станова» — нет."""
    start = text.find(variant)
    while start != -1:
        if start == 0 or not text[start - 1].isalnum():
            return True
        start = text.find(variant, start + 1)
    return False


@functools.lru_cache(maxsize=256)
def _cached_query_groups(query: str) -> tuple[tuple[str, ...], ...]:
    # word_start_miss зовётся на каждой строке выдачи — разбор запроса один.
    return tuple(query_groups(query))


def word_start_miss(query: str, *texts: str | None) -> int:
    """0 — каждое слово запроса начинает какое-нибудь слово хоть в одном из
    `texts`, 1 — нет (нашлось только внутри слова). Ключ сортировки: по
    «станова» «Становая тяга» выше «...узкой постановкой», по «тяга» тяги
    выше подтягиваний."""
    folded = [fold(t) for t in texts if t]
    groups = _cached_query_groups(query)
    hit = all(
        any(starts_word(text, variant) for text in folded for variant in variants)
        for variants in groups
    )
    return 0 if hit else 1


def query_groups(query: str) -> list[tuple[str, ...]]:
    """Запрос → группы вариантов. Внутри группы достаточно любого совпадения,
    но выполниться должны ВСЕ группы: «жим лёжа» это и «жим», и «лёжа»."""
    folded = " ".join(_WORD_RE.findall(fold(query)))
    for phrase, alts in _ALL_PHRASES.items():
        if phrase in folded:
            rest = folded.replace(phrase, " ")
            return [alts, *(expand(s) for s in query_stems(rest))]
    return [expand(s) for s in query_stems(query)]


# ---------- опечатки: «Похоже, ты про:» ----------
#
# Поиск выше находит словоформы и синонимы, но не опечатки: «присидания»
# вместо «приседания» давали «ничего не нашёл», и человек тут же заводил
# «новое» упражнение — мусорный дубль рядом с каталожным приседом, у которого
# и картинка, и техника, и история. Похожее показывается только запасным
# ходом, когда обычный поиск пуст (db.similar_exercise_matches), и только как
# предложение: что выбрать, решает человек.
#
# Сравнение — difflib по словам, без привязки к алфавиту (как и всё в этом
# модуле): «sqaut» находит «Squat» тем же путём, что «присидания» — «Присед».

# Слово запроса короче этого (предлоги «со», «на», «в») в сравнении не
# участвует: опечатка в нём ничего не решает, а совпадает оно со всем подряд.
_TYPO_SKIP_BELOW = 3
# Короче этого — только точное начало слова: в трёх буквах одна опечатка уже
# делает другое слово («жим»/«жир»).
_TYPO_MIN_FUZZY = 4
# Порог похожести слова (difflib ratio): одна опечатка в слове из пяти и
# больше букв проходит («sqaut»/«squat» 0.8, «лажа»/«лежа» 0.75), две в
# коротком — нет.
_TYPO_MIN_RATIO = 0.75


def _typo_word_score(query_word: str, name_words: list[str]) -> float:
    """Насколько слово запроса похоже на лучшее слово названия (0…1).

    Сравниваются и слово целиком, и его основа (`stem`): «присидания» против
    «Присед» сходится только основой «присид». И с началом слова названия
    той же длины — человек допечатал не до конца («присидан» → «Приседания»)."""
    variants = {query_word}
    word_stem = stem(query_word)
    if len(word_stem) >= _TYPO_MIN_FUZZY:
        variants.add(word_stem)
    best = 0.0
    for word in name_words:
        for variant in variants:
            if word.startswith(variant):
                return 1.0
            # Первую букву путают редко, а без этого условия четыре буквы с
            # одной заменой уже сходятся с чужим словом («йога» и «ноги»).
            if len(variant) < _TYPO_MIN_FUZZY or word[:1] != variant[:1]:
                continue
            matcher = difflib.SequenceMatcher(None, variant, word)
            best = max(best, matcher.ratio())
            if len(word) > len(variant):
                matcher.set_seq2(word[: len(variant)])
                best = max(best, matcher.ratio())
    return best


def typo_score(query: str, *names: str | None) -> float:
    """Похожесть запроса с опечаткой на название (лучшее из `names` — например,
    русское и английское имя одного шаблона). 0 — не похоже: каждое значимое
    слово запроса обязано найти похожее слово в названии, как и в обычном
    поиске все слова обязательны. Иначе средняя похожесть слов."""
    query_words = [w for w in _WORD_RE.findall(fold(query)) if len(w) >= _TYPO_SKIP_BELOW]
    if not query_words:
        return 0.0
    best = 0.0
    for name in names:
        if not name:
            continue
        name_words = _WORD_RE.findall(fold(name))
        scores = [_typo_word_score(w, name_words) for w in query_words]
        if min(scores) < _TYPO_MIN_RATIO:
            continue
        best = max(best, sum(scores) / len(scores))
    return best
