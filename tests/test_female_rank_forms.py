"""Звания, значки и подписи в роде атлета: у атлетки — женские формы
(«Втянулась», «Легенда зала», «ТЫ ПОДНЯЛА»), у атлета и у не выбравшего пол —
прежние. Идентичность ступени (`level`) и значка (`code`) от рода не зависит.

Пол едет так же, как язык: ContextVar `i18n.current_gender`, который ставят
middleware бота (main.py) и `api_v1_common.authed_user_id`, а фоновые задачи —
через `i18n.use_gender`.
"""
from types import SimpleNamespace
from unittest.mock import MagicMock

import httpx
import pytest
from aiogram.types import Message

import achievements
import analytics
import api_v1
import finish_tonnage
import i18n
from main import SetUserLanguageMiddleware

RU_MALE = ["Новичок", "Втянулся", "Работяга", "Машина", "Тяжеловес", "Ветеран подвала", "Дед зала"]
RU_FEMALE = ["Новичок", "Втянулась", "Работяга", "Машина", "Силачка", "Ветеран подвала", "Легенда зала"]
ES_MALE = ["Novato", "Enganchado", "Currante", "Máquina", "Peso pesado", "Veterano del sótano", "Abuelo de hierro"]
ES_FEMALE = ["Novata", "Enganchada", "Currante", "Máquina", "Peso pesado", "Veterana del sótano", "Leyenda de hierro"]


def _names(lang, gender):
    with i18n.use_lang(lang), i18n.use_gender(gender):
        return [r.name for r in analytics.RANKS]


@pytest.mark.parametrize("lang, male, female", [("ru", RU_MALE, RU_FEMALE), ("es", ES_MALE, ES_FEMALE)])
def test_rank_names_follow_gender(lang, male, female):
    assert _names(lang, "female") == female
    assert _names(lang, "male") == male
    # Пол не выбран — прежние формы, как у атлета.
    assert _names(lang, None) == male


def test_explicit_gender_beats_context():
    with i18n.use_lang("ru"), i18n.use_gender("male"):
        assert analytics.RANKS[6].name_for("female") == "Легенда зала"
    with i18n.use_lang("ru"), i18n.use_gender("female"):
        assert analytics.RANKS[1].name_for("male") == "Втянулся"


def test_unknown_gender_value_is_treated_as_unset():
    with i18n.use_lang("ru"), i18n.use_gender("robot"):
        assert i18n.get_gender() is None
        assert analytics.RANKS[1].name == "Втянулся"


def test_use_gender_restores_previous_value():
    with i18n.use_gender("female"):
        with i18n.use_gender("male"):
            assert i18n.get_gender() == "male"
        assert i18n.get_gender() == "female"


def test_rank_identity_does_not_depend_on_gender():
    with i18n.use_gender("female"):
        assert analytics.rank_for(20, 30_000, 1.2).level == 2


def test_rank_lines_use_feminine_forms():
    import formatting
    with i18n.use_lang("ru"), i18n.use_gender("female"):
        assert "Втянулась" in formatting.format_rank_line(analytics.RANKS[1])
        assert "Легенда зала" in formatting.format_rank_promotion(analytics.RANKS[6])


def test_achievement_titles_and_descriptions_follow_gender():
    by_code = {a.code: a for a in achievements.CATALOG}
    with i18n.use_lang("ru"), i18n.use_gender("female"):
        assert by_code["w25"].title == "Втянулась"
        assert by_code["club100"].description == "Подняла 100кг в одном подходе"
    with i18n.use_lang("ru"):
        assert by_code["w25"].title == "Втянулся"
        assert by_code["club100"].description == "Поднял 100кг в одном подходе"
    with i18n.use_lang("es"), i18n.use_gender("female"):
        assert by_code["weekend_double"].title == "Guerrera de fin de semana"


def test_tonnage_slide_eyebrow_follows_gender():
    kwargs = dict(period="workout", total=7815, unit="kg", obj_id="car", count=1, caption=None)
    with i18n.use_lang("ru"), i18n.use_gender("female"):
        assert finish_tonnage.slide_json(**kwargs)["eyebrow"] == "ЗА ТРЕНИРОВКУ ТЫ ПОДНЯЛА"
    with i18n.use_lang("ru"):
        assert finish_tonnage.slide_json(**kwargs)["eyebrow"] == "ЗА ТРЕНИРОВКУ ТЫ ПОДНЯЛ"


@pytest.mark.asyncio
async def test_bot_middleware_sets_gender_from_db(fresh_db, user_id):
    await fresh_db.set_user_gender(user_id, "female")
    message = MagicMock(spec=Message)
    message.from_user = SimpleNamespace(id=user_id, username="tester", language_code=None)
    seen = {}

    async def handler(event, data):
        seen["rank"] = analytics.RANKS[1].name

    await SetUserLanguageMiddleware()(handler, message, {})
    assert seen["rank"] == "Втянулась"


async def _client(fresh_db, telegram_id, lang, gender):
    await fresh_db.get_or_create_user(telegram_id=telegram_id, username="tester")
    await fresh_db.set_user_lang(telegram_id, lang)
    await fresh_db.set_user_gender(telegram_id, gender)
    code = await fresh_db.issue_oauth_link_code(telegram_id, ttl_seconds=600, digits=8)
    client = httpx.AsyncClient(transport=httpx.ASGITransport(app=api_v1.build_app()), base_url="http://test")
    resp = await client.post("/auth/link", json={"code": code})
    assert resp.status_code == 200, resp.text
    client.headers["Authorization"] = f"Bearer {resp.json()['token']}"
    return client


@pytest.mark.asyncio
@pytest.mark.parametrize("lang, gender, expected", [
    ("ru", "female", RU_FEMALE), ("ru", "male", RU_MALE), ("ru", None, RU_MALE),
    ("es", "female", ES_FEMALE), ("es", None, ES_MALE),
])
async def test_v1_rank_ladder_names_follow_athlete_gender(fresh_db, lang, gender, expected):
    client = await _client(fresh_db, 4242, lang, gender)
    resp = await client.get("/hall-of-fame/rank-ladder")
    assert resp.status_code == 200, resp.text
    assert [rung["name"] for rung in resp.json()["ranks"]] == expected
    assert [rung["level"] for rung in resp.json()["ranks"]] == [r.level for r in analytics.RANKS]
