"""Поиск упражнения словами зала и на языке атлета.

Прогон человеческих запросов по каталогу (05.12): жаргон «армейка», «бицуха»,
«пек дек», «rdl» не находил ничего — человек заводил дубль каталожного
движения; синоним весил наравне со словом запроса — по «кроссовер» сведение
рук в кроссовере стояло пятым, за блочными тягами; атлет на es/pt/de/fr/tr
не находил каталог даже точным именем; длинный запрос с лишними словами был
пуст целиком.
"""

import pytest

import db
import i18n
import search_terms


@pytest.mark.parametrize(
    "query, expected",
    [
        ("кроссовер", "Сведение рук в кроссовере"),
        ("бабочка", "Сведение рук в тренажёре «бабочка»"),
        ("пек дек", "Сведение рук в тренажёре «бабочка»"),
        ("армейка", "Жим штанги стоя"),
        ("армейский жим", "Жим штанги стоя"),
        ("румынка", "Румынская тяга"),
        ("протяжка", "Тяга штанги к подбородку"),
        ("пулдаун", "Тяга верхнего блока"),
        ("тбар", "Тяга Т-грифа"),
        ("пуш ап", "Отжимания от пола"),
        ("ролик", "Колесо для пресса"),
        ("rdl", "Румынская тяга"),
        ("sldl", "Тяга на прямых ногах"),
        ("ohp", "Жим штанги стоя"),
        ("hip thrust", "Хип-траст со штангой"),
    ],
)
async def test_gym_words_put_the_catalog_movement_first(fresh_db, query, expected):
    await fresh_db.get_or_create_user(telegram_id=5, username="t")
    found = [t["name"] for t in await fresh_db.search_exercise_templates(5, query, limit=8)]
    assert found and found[0] == expected, found


async def test_bicep_slang_finds_biceps_curls(fresh_db):
    await fresh_db.get_or_create_user(telegram_id=5, username="t")
    found = [t["name"] for t in await fresh_db.search_exercise_templates(5, "бицуха", limit=8)]
    assert found and all("бицепс" in name for name in found), found


def test_synonym_miss_prefers_the_word_itself():
    assert search_terms.synonym_miss("кроссовер", "Сведение рук в кроссовере") == 0
    assert search_terms.synonym_miss("кроссовер", "Тяга верхнего блока") == 1
    # Каждое слово само по себе — даже в разных именах одного шаблона.
    assert search_terms.synonym_miss("bench жим", "Жим штанги лёжа", "Barbell Bench Press") == 0


async def test_own_exercise_found_by_word_ranks_above_synonym(fresh_db):
    await fresh_db.get_or_create_user(telegram_id=5, username="t")
    group_id = await fresh_db.create_muscle_group(5, "Грудь")
    await fresh_db.create_exercise(5, "Тяга блока к поясу", group_id)
    await fresh_db.create_exercise(5, "Кроссовер на грудь", group_id)
    found = [r["display_name"] for r in await fresh_db.search_exercises(5, "кроссовер")]
    assert found[0] == "Кроссовер на грудь", found


@pytest.mark.parametrize(
    "lang, query, expected",
    [
        ("es", "sentadilla", "Присед со штангой"),
        ("es", "Press de banca con barra", "Жим штанги лёжа"),
        ("pt", "agachamento", "Присед со штангой"),
        ("de", "Kniebeuge", "Присед со штангой"),
        ("fr", "développé couché", "Жим штанги лёжа"),
        ("tr", "squat", "Присед со штангой"),
    ],
)
async def test_catalog_is_searched_in_the_athletes_language(fresh_db, lang, query, expected):
    await fresh_db.get_or_create_user(telegram_id=5, username="t")
    with i18n.use_lang(lang):
        found = [t["name"] for t in await fresh_db.search_exercise_templates(5, query, limit=20)]
    assert expected in found, (lang, query, found)


async def test_long_query_falls_back_to_its_start(fresh_db):
    await fresh_db.get_or_create_user(telegram_id=5, username="t")
    own, templates, similar = await db.search_with_similar(5, "жим в хаммере сидя на грудь узким")
    assert similar is True
    assert own == []
    assert [t["name"] for t in templates][:1] == ["Жим в тренажёре Хаммер"]
    assert len(templates) <= db.SIMILAR_LIMIT


async def test_long_query_does_not_end_on_a_preposition(fresh_db):
    await fresh_db.get_or_create_user(telegram_id=5, username="t")
    _, templates, similar = await db.search_with_similar(5, "присед со штангой на одной ноге в цепях")
    assert similar is True
    assert "Присед со штангой" in [t["name"] for t in templates]


async def test_nonsense_still_finds_nothing(fresh_db):
    await fresh_db.get_or_create_user(telegram_id=5, username="t")
    own, templates, similar = await db.search_with_similar(5, "абракадабра")
    assert (own, templates, similar) == ([], [], False)
