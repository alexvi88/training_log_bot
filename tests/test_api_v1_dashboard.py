"""REST `/v1` для главной сводки — api_v1_dashboard.py.

По образцу tests/test_api_v1_account.py: httpx поверх ASGI-приложения без
сокета, `client_factory` и `_linked_client` заведены локально (в чужой
тестовый файл не лезем — его может в это же время редактировать другой агент).
"""

import datetime as dt
import re

import httpx
import pytest

import api_v1
import db

CYRILLIC = re.compile(r"[А-Яа-яЁё]")


@pytest.fixture
def client_factory():
    def _make():
        transport = httpx.ASGITransport(app=api_v1.build_app())
        return httpx.AsyncClient(transport=transport, base_url="http://test")

    return _make


async def _linked_client(fresh_db, client_factory, telegram_id=111, lang=None):
    await fresh_db.get_or_create_user(telegram_id=telegram_id, username="tester")
    if lang is not None:
        await fresh_db.set_user_lang(telegram_id, lang)
    code = await fresh_db.issue_oauth_link_code(telegram_id, ttl_seconds=600, digits=8)
    client = client_factory()
    resp = await client.post("/auth/link", json={"code": code})
    assert resp.status_code == 200, resp.text
    token = resp.json()["token"]
    client.headers["Authorization"] = f"Bearer {token}"
    return client


async def _train(user_id: int, name: str = "Bench Press", days_ago: int = 1) -> None:
    """Одна законченная тренировка с тремя подходами — минимум, при котором
    сводка перестаёт быть пустой: нужны и дата в окне объёма, и сами подходы."""
    group_id = (await db.list_muscle_groups(None, global_only=True))[0]["id"]
    ex_id = await db.create_exercise(user_id, name, group_id)
    day = dt.datetime.now() - dt.timedelta(days=days_ago)
    workout_id = await db.create_finished_workout(
        user_id, day.isoformat(), (day + dt.timedelta(hours=1)).isoformat()
    )
    block_id = await db.create_block(workout_id, "single")
    await db.add_block_exercise(block_id, ex_id, 0)
    for _ in range(3):
        await db.append_set(block_id, ex_id, 0, 100.0, 5, rpe=8.0)


@pytest.mark.asyncio
async def test_dashboard_requires_auth(fresh_db, client_factory):
    client = client_factory()
    resp = await client.get("/dashboard")
    assert resp.status_code == 401
    assert resp.json()["error"] == "unauthorized"


@pytest.mark.asyncio
async def test_dashboard_is_null_for_a_user_without_workouts(fresh_db, client_factory):
    """Пустая сводка — не ошибка и не структура из нулей: у новичка показывать
    нечего, и клиент по `null` рисует приглашение начать, а не таблицу."""
    client = await _linked_client(fresh_db, client_factory)
    resp = await client.get("/dashboard")
    assert resp.status_code == 200
    assert resp.json() is None


@pytest.mark.asyncio
async def test_dashboard_has_headline_rank_and_tiles_after_a_workout(fresh_db, client_factory):
    client = await _linked_client(fresh_db, client_factory)
    await _train(111)

    resp = await client.get("/dashboard")
    assert resp.status_code == 200
    body = resp.json()
    assert body["headline"]
    assert body["rank"]["name"]
    assert isinstance(body["rank"]["level"], int)
    assert body["rank"]["emoji"], "эмодзи звания — на плашку в приложении"
    assert body["tiles"]
    for tile in body["tiles"]:
        assert set(tile) == {"label", "value", "sub"}
        assert tile["label"] and tile["value"]
    # Объём за неделю — тренировка была вчера, значит группа в панели есть.
    assert body["volume"]["title"]
    assert any(row["sets"] == 3 for row in body["volume"]["rows"])
    for row in body["volume"]["rows"]:
        assert set(row) == {"group", "sets", "status"}
    assert set(body["lifts"]) == {"title", "note", "tiles", "strength"}


@pytest.mark.asyncio
async def test_dashboard_speaks_the_users_language(fresh_db, client_factory):
    """Ответ собирается под users.lang, а не под язык того, кто первым дёрнул
    модуль в этом процессе: без i18n.use_lang англоязычный атлет получил бы
    русскую сводку (CLAUDE.md, «Ловушка, встретившаяся шесть раз»)."""
    client = await _linked_client(fresh_db, client_factory, lang="en")
    await _train(111)

    body = (await client.get("/dashboard")).json()

    assert not CYRILLIC.search(body["headline"]), body["headline"]
    assert not CYRILLIC.search(body["rank"]["name"]), body["rank"]["name"]
    assert not CYRILLIC.search(body["volume"]["title"]), body["volume"]["title"]
    for tile in body["tiles"]:
        assert not CYRILLIC.search(tile["label"]), tile["label"]
        assert not CYRILLIC.search(tile["sub"] or ""), tile["sub"]


@pytest.mark.asyncio
@pytest.mark.parametrize("lang", ["ru", "en"])
async def test_app_dashboard_has_no_tonnage_tile(fresh_db, client_factory, lang):
    """Плитку тоннажа владелец убрал: на вкладке «Тренировка» рядом и так объём
    по группам за неделю."""
    client = await _linked_client(fresh_db, client_factory, lang=lang)
    await _train(111)

    body = (await client.get("/dashboard")).json()
    labels = [tile["label"].lower() for tile in body["tiles"]]
    assert body["tiles"]
    assert not any("тонн" in label or "tonnage" in label for label in labels), labels


async def _session(user_id: int, ex_id: int, days_ago: int, weight: float) -> None:
    day = dt.datetime.now() - dt.timedelta(days=days_ago)
    workout_id = await db.create_finished_workout(
        user_id, day.isoformat(), (day + dt.timedelta(hours=1)).isoformat()
    )
    block_id = await db.create_block(workout_id, "single")
    await db.add_block_exercise(block_id, ex_id, 0)
    for _ in range(3):
        await db.append_set(block_id, ex_id, 0, weight, 5, rpe=8.0)


@pytest.mark.asyncio
async def test_lift_tiles_carry_the_exercise_id(fresh_db, client_factory):
    """По тапу на плитку роста приложение открывает прогресс упражнения — для
    этого нужен его id: имя на плитке в верхнем регистре и может совпасть у
    двух движений. Ключ добавочный: старые exercise/growth/detail на месте,
    иначе прежние сборки приложения перестали бы декодировать сводку."""
    client = await _linked_client(fresh_db, client_factory)
    group_id = (await db.list_muscle_groups(None, global_only=True))[0]["id"]
    bench = await db.create_exercise(111, "Bench Press", group_id)
    squat = await db.create_exercise(111, "Squat", group_id)
    # Восемь недель раз в неделю: база 4–6 недель назад — 100, последние две
    # недели — выше; у приседа сильнее.
    for days_ago in (56, 49, 42, 35, 28, 21):
        await _session(111, bench, days_ago, 100.0)
        await _session(111, squat, days_ago, 100.0)
    for days_ago in (12, 5):
        await _session(111, bench, days_ago, 110.0)
        await _session(111, squat, days_ago, 130.0)

    body = (await client.get("/dashboard")).json()
    tiles = body["lifts"]["tiles"]

    assert [t["exercise"] for t in tiles] == ["SQUAT", "BENCH PRESS"]
    assert [t["exercise_id"] for t in tiles] == [squat, bench]
    for tile in tiles:
        assert set(tile) == {"exercise", "growth", "detail", "exercise_id"}
        assert isinstance(tile["exercise_id"], int)
        assert tile["growth"].startswith("+")


@pytest.mark.asyncio
async def test_app_total_tile_drops_the_30_day_note_when_it_repeats_the_total(fresh_db, client_factory):
    """Приложение получает плитки из того же formatting.menu_tiles, что и бот:
    все тренировки внутри 30 дней — `sub` null (не «1  1 за 30 дней»); как
    только есть тренировка старше окна — приписка возвращается."""
    client = await _linked_client(fresh_db, client_factory)
    await _train(111, "Bench Press", days_ago=1)

    first = (await client.get("/dashboard")).json()["tiles"][0]
    assert (first["value"], first["sub"]) == ("1", None)

    await _train(111, "Squat", days_ago=40)
    first = (await client.get("/dashboard")).json()["tiles"][0]
    assert (first["value"], first["sub"]) == ("2", "1 за 30 дней")


@pytest.mark.asyncio
@pytest.mark.parametrize("lang", ["ru", "en"])
async def test_dashboard_rank_gap_matches_hall_of_fame(fresh_db, client_factory, lang):
    """Шапке профиля нужны `gap_text`/`next_name` — их отдаёт и сводка, без
    прохода по всей истории ради зала славы. Значения те же байт в байт, на
    языке атлета."""
    client = await _linked_client(fresh_db, client_factory, lang=lang)
    await _train(111)

    rank = (await client.get("/dashboard")).json()["rank"]
    hof_rank = (await client.get("/hall-of-fame")).json()["rank"]

    assert rank["gap_text"], "у новичка до следующего звания есть недостача"
    assert rank["next_name"]
    assert rank["gap_text"] == hof_rank["gap_text"]
    assert rank["next_name"] == hof_rank["next_name"]
    assert rank["name"] == hof_rank["name"] and rank["level"] == hof_rank["level"]
    for text in (rank["gap_text"], rank["next_name"]):
        assert bool(CYRILLIC.search(text)) == (lang == "ru"), text


# «Сила за 4 недели» (analytics.strength_index): все оценённые движения, а не
# только выросшие плитки — просевшие тянут итог вниз.
@pytest.mark.asyncio
@pytest.mark.parametrize("lang", ["ru", "en"])
async def test_dashboard_strength_counts_every_lift(fresh_db, client_factory, lang):
    client = await _linked_client(fresh_db, client_factory, lang=lang)
    group_id = (await db.list_muscle_groups(None, global_only=True))[0]["id"]
    bench = await db.create_exercise(111, "Bench Press", group_id)
    squat = await db.create_exercise(111, "Squat", group_id)
    curl = await db.create_exercise(111, "Curl", group_id)
    # Шесть недель истории; база — 4–6 недель назад, текущее — две последние.
    for days_ago, b, s in ((49, 100, 100), (42, 100, 100), (35, 100, 100), (28, 100, 100),
                           (21, 105, 95), (14, 110, 90), (5, 110, 90)):
        await _session(111, bench, days_ago, b)
        await _session(111, squat, days_ago, s)
        await _session(111, curl, days_ago, 30)

    lifts = (await client.get("/dashboard")).json()["lifts"]
    strength = lifts["strength"]

    # Плитки — только выросший жим, сила — все три: +10, −10 и 0 поровну.
    assert [t["exercise"] for t in lifts["tiles"]] == ["BENCH PRESS"]
    assert strength["growth_pct"] == 0.0
    assert (strength["lifts"], strength["up"], strength["flat"], strength["down"]) == (3, 1, 1, 1)
    for key in ("title", "caption", "breakdown"):
        assert strength[key]
        assert bool(CYRILLIC.search(strength[key])) == (lang == "ru"), strength[key]
    assert "3" in strength["caption"]


@pytest.mark.asyncio
async def test_dashboard_strength_is_null_without_history(fresh_db, client_factory):
    client = await _linked_client(fresh_db, client_factory)
    group_id = (await db.list_muscle_groups(None, global_only=True))[0]["id"]
    bench = await db.create_exercise(111, "Bench Press", group_id)
    await _session(111, bench, 2, 100)

    assert (await client.get("/dashboard")).json()["lifts"]["strength"] is None

