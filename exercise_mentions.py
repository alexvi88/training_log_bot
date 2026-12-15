"""Finding exercises — the user's own and the catalog's — inside free-form
AI-trainer text.

The trainer writes prose, so an exercise it names comes out inflected and in
whatever case the sentence needs ("убери pull down", "замени на тягу
горизонтального блока", "add some squats"). A plain substring match against
`exercises.name` misses all of that, so names are compared word by word on
their stems: two words match when one is a prefix of the other, within a
short trailing distance (see `_same_word`). This is deliberately not
Russian-specific morphology — it is a plain fuzzy-prefix comparison, which is
exactly why it already handles English endings too ("squat"/"squats",
"curl"/"curls") without any extra code: no language check is needed here for
the same reason search_terms.py tries both alphabets unconditionally (see its
module docstring and voice_parse.py) — a Russian-speaking lifter's exercise
names are routinely in English ("жим лежа" next to "bench press") and vice
versa, independent of the interface language.

Catalog templates the user hasn't added yet are matched too ("Из каталога на
плечи бери эти: ...") — see find_in_text, which excludes any template the
user already owns under the same display name so it doesn't duplicate the
user's own card with a second "add it" button.

Two matches that overlap in the text are kept together only when they're
truly the same exercise — same `name`, just different equipment/attachment
("Жим лёжа · штанга" vs "Жим лёжа · гантели"): which variant the trainer
meant can't be told from the text alone, so both get a button, more specific
first, and the user picks. Any other overlap is between two unrelated
exercises whose words just happen to collide ("pull down" sitting inside
"abs - pull down block"), and only the longer/more specific match survives —
showing a card for an exercise the trainer never actually meant is worse than
not showing one at all.
"""

import os
import re
from typing import Any, Optional, Sequence

import db
import i18n
import search_terms
import seed_data

# Столько кнопок максимум вешаем под ответ: тренер может упомянуть пять
# упражнений в одном абзаце, но клавиатура на пять строк перекрывает сам ответ.
MAX_MENTIONS = 3

# Верхняя граница на то, сколько упоминаний вообще держим ради пролистывания
# (см. keyboards.ai_trainer_keyboard) — id всех найденных упражнений едут в
# callback_data кнопок-стрелок, а у Telegram там жёсткий лимит в 64 байта.
MAX_MENTIONS_TOTAL = 6

# Любые буквы и цифры, а не только [а-яa-z]: после search_terms.fold
# латиница без диакритик («Elevación» → «elevacion», турецкое «Şınav» →
# «sinav»), а без этого «ó» и «ş» резали название на обрывки, и турецкие
# отжимания не находились вовсе.
_WORD_RE = re.compile(r"[^\W_]+")

# Короткие слова сравниваем только целиком: у «жим»/«жир» общий префикс уже
# в две буквы, и на стеммере они бы склеились.
_MIN_STEM_WORD = 4

# Однословные названия упражнений, которые тем же словом — обычная лексика.
# Живой прогон поймал «планку»: тренер написал «до нижней планки не хватает»
# (планка = порог, идиома) и получил кнопку на упражнение «Планка», которого
# в разговоре не было вовсе. Список нарочно короткий и растёт по фактам, а не
# по догадке — угадывать заранее, какое ещё название совпадёт с обычным
# словом, значит резать заодно и настоящие упоминания.
#
# «plank» — английская сторона того же: каталожные шаблоны сверяются теперь и
# по английскому имени, а «plan» — едва ли не самое частое слово в ответе
# тренера («here's the plan»), и на стеммере «plan»/«plank» сходятся.
#
# «plancha» (es) и «gainage» (fr) — то же на языке атлета: «Sigue el plan»,
# «ton gain de force» иначе давали кнопку на планку.
_AMBIGUOUS_SINGLE_WORDS = {"планка", "plank", "plancha", "gainage"}


def _tokens(text: str) -> list[str]:
    return _WORD_RE.findall(search_terms.fold(text))


# Обычные слова, которые целиком сидят в начале названия упражнения и потому
# проходят по префиксу, хотя окончанием их хвост не назовёшь: «угол» наклона
# скамьи — не «Уголок», «escala» (шкала) — не «Escalador», «pés paralelos» —
# не брусья «Paralelas», «step by step» — не «Stepper». Сверка по словам
# ответа: само название упражнения так никогда не пишется, а точное
# совпадение (`a == b`) список не трогает. Растёт по фактам (прогон
# текстов каталогов против коротких имён — см. тест), а не по догадке.
_NOT_EXERCISE_WORDS = {
    "угол", "escala", "paralelo", "paralelos", "prancheta", "step", "lauf", "sini",
}

# С чего может начинаться окончание, когда оба слова расходятся после общей
# основы («тяга»/«тяги», «гантель»/«гантели», «flexión»/«flexiones»): гласная,
# «й»/«ь» и «s» множественного числа. Расхождение на согласной — это уже
# другой корень, а не другая форма: «бери»/«берпи», «burn»/«burpee»,
# «скан»/«скакалка», «trace»/«tractions».
_ENDING_STARTS = frozenset("aeiouyаеиоуыэюяйьъs")

# Окончание длиннее трёх букв у разошедшихся слов не бывает («ями», «ами»,
# «ing»): «button»/«butterfly», «abdomen»/«abdominal» — разные слова.
_MAX_DIVERGENT_ENDING = 3


def _same_word(a: str, b: str) -> bool:
    """Одно и то же слово с точностью до окончания — русского или английского:
    сравнение по общему префиксу не привязано к алфавиту, поэтому «squat»/
    «squats» проходят тем же путём, что и «тяга»/«тяги»."""
    if a == b:
        return True
    if a in _NOT_EXERCISE_WORDS or b in _NOT_EXERCISE_WORDS:
        return False
    shorter = min(len(a), len(b))
    if shorter < _MIN_STEM_WORD:
        return False
    if abs(len(a) - len(b)) > 4:
        return False
    common = len(os.path.commonprefix([a, b]))
    # У четырёх-пятибуквенного слова на окончание остаётся одна буква
    # («тяга»/«тяги»): разреши две — и «плюс» сойдётся с «планкой» на общих
    # «пл», а «приём» с «приседом» на «при».
    max_ending = 1 if shorter <= _MIN_STEM_WORD + 1 else 2
    if common < shorter - max_ending:
        return False
    if common == shorter:
        # Одно слово целиком сидит в начале другого: «присед»/«приседания».
        return True
    # Разошлись оба: хвосты обязаны быть окончаниями. Живой прогон поймал
    # «бери гантели» → кнопка «Берпи»: общие «бер», а дальше «и» против «пи».
    tail_a, tail_b = a[common:], b[common:]
    return (
        tail_a[0] in _ENDING_STARTS
        and tail_b[0] in _ENDING_STARTS
        and max(len(tail_a), len(tail_b)) <= _MAX_DIVERGENT_ENDING
    )


def _matches_at(haystack: list[str], start: int, needle: list[str]) -> bool:
    if start + len(needle) > len(haystack):
        return False
    return all(_same_word(haystack[start + i], word) for i, word in enumerate(needle))


# Идентичности каталога — русские имена шаблонов, не показ: язык в них не
# замерзает (см. tests/test_no_frozen_language.py), они одни на всех.
_TEMPLATE_NAMES = frozenset(name for _group, name in seed_data.EXERCISE_TEMPLATES)


def _aliases(ex: Any) -> Sequence[str]:
    """Другие написания того же упражнения (см. find_in_text) — у строки из
    базы их нет, у словаря из find_in_text бывают."""
    try:
        return ex["aliases"] or ()
    except (KeyError, IndexError):
        return ()


def _catalog_spellings(canonical: Optional[str]) -> list[str]:
    """Каталожное имя на всех языках — пусто для своего, не каталожного."""
    if not canonical or canonical not in _TEMPLATE_NAMES:
        return []
    # Текущий язык и два исходных (ru/en), а не все семь: у коротких имён
    # на чужих языках слишком много совпадений с обычными словами ответа
    # («Plancha», «Plank» против «plan»).
    langs = {i18n.get_lang(), "ru", "en"}
    return sorted({seed_data.localized_exercise_name(canonical, lang) for lang in langs})


def find_mentions(
    text: str, exercises: Sequence[Any], limit: int = MAX_MENTIONS
) -> list[Any]:
    """Упражнения из `exercises`, упомянутые в `text`, в порядке появления."""
    if not text:
        return []
    haystack = _tokens(text)
    if not haystack:
        return []

    candidates = []
    for ex in exercises:
        # display_name — это name плюс оснастка/хват («Жим лёжа · гантели»):
        # если тренер назвал упражнение полностью, совпадение длиннее и кнопка
        # встанет выше более общего однофамильца.
        spellings = (ex["display_name"], ex["name"], *_aliases(ex))
        for needle in sorted((_tokens(s) for s in spellings), key=len, reverse=True):
            # Название из одних коротких слов («Пресс») дало бы слишком много
            # ложных срабатываний на обычной прозе.
            if not needle or max(len(w) for w in needle) < _MIN_STEM_WORD:
                continue
            if len(needle) == 1 and needle[0] in _AMBIGUOUS_SINGLE_WORDS:
                continue
            match = next(
                (
                    start
                    for start in range(len(haystack) - len(needle) + 1)
                    if _matches_at(haystack, start, needle)
                ),
                None,
            )
            if match is not None:
                candidates.append((match, len(needle), ex))
                break

    # Совпадения, которые пересекаются в тексте, схлопываем в кластеры — но
    # оставляем оба (все) совпадения кластера только если это буквально одно
    # и то же упражнение (одинаковый `name`, отличается только оснастка/хват).
    # Для любого другого пересечения оставляем один, самый длинный/конкретный
    # матч — иначе случайное совпадение слов между двумя разными упражнениями
    # («pull down» внутри «abs - pull down block») давало бы кнопку на
    # упражнение, которое тренер вообще не упоминал.
    def _overlaps(a: tuple[int, int, Any], b: tuple[int, int, Any]) -> bool:
        a_start, a_len, _ = a
        b_start, b_len, _ = b
        return a_start < b_start + b_len and b_start < a_start + a_len

    n = len(candidates)
    parent = list(range(n))

    def _find(i: int) -> int:
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    def _union(i: int, j: int) -> None:
        ri, rj = _find(i), _find(j)
        if ri != rj:
            parent[ri] = rj

    for i in range(n):
        for j in range(i + 1, n):
            if _overlaps(candidates[i], candidates[j]):
                _union(i, j)

    clusters: dict[int, list[int]] = {}
    for i in range(n):
        clusters.setdefault(_find(i), []).append(i)

    kept = []
    for idxs in clusters.values():
        cluster = [candidates[i] for i in idxs]
        names = {c[2]["name"] for c in cluster}
        if len(names) == 1:
            kept.extend(cluster)
        else:
            kept.append(max(cluster, key=lambda c: (c[1], -c[0])))

    # Порядок — по месту в тексте, при равном начале выше стоит более
    # конкретное (длинное) название.
    kept.sort(key=lambda c: (c[0], -c[1]))
    return [ex for _, _, ex in kept[:limit]]


async def find_in_text(
    user_id: int, text: Optional[str], limit: int = MAX_MENTIONS
) -> list[dict[str, Any]]:
    """Свои упражнения и каталожные шаблоны, названные в `text`.

    Сверка — по идентичности, показ — на языке атлета. У своего упражнения из
    каталога ищем и его каталожное имя на любом языке (`original_name`): после
    смены языка тренер ещё видит в истории разговора старые, русские имена и
    повторяет их, и «Жим штанги лёжа» в английском ответе должен вести на
    «Barbell Bench Press» атлета, а не на русский шаблон рядом. Шаблон, который
    у атлета уже есть под любым именем, вторым не предлагаем, а показываем
    оставшиеся шаблоны на языке атлета — в базе их имя русское навсегда.
    """
    if not text:
        return []
    lang = i18n.get_lang()
    own = []
    for row in await db.list_user_exercises(user_id):
        ex = dict(row)
        ex["aliases"] = _catalog_spellings(ex.get("original_name"))
        own.append(ex)
    owned_names = {ex["display_name"].strip().lower() for ex in own}
    owned_identities = {ex["original_name"] for ex in own if ex.get("original_name")}
    templates = []
    for row in await db.list_all_exercise_templates():
        if row["name"] in owned_identities or row["display_name"].strip().lower() in owned_names:
            continue
        template = dict(row)
        template["display_name"] = seed_data.localized_exercise_name(row["display_name"], lang)
        template["name"] = seed_data.localized_exercise_name(row["name"], lang)
        template["aliases"] = _catalog_spellings(row["name"])
        if template["display_name"].strip().lower() in owned_names:
            continue
        templates.append(template)
    return find_mentions(text, own + templates, limit=limit)
