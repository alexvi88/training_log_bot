"""«8» первым подходом в приложении: вес — рабочий с прошлой тренировки, как у бота.

Раньше сервер искал вес только в сегодняшних подходах упражнения, и первый
подход голыми повторами ложился как 0 кг × 8 — тоннаж и рекорды обнулялись.
Потом — первый подход прошлого раза, а он часто разминка: после 40×8, 70×5,
75×5 «8» ложилось как 40×8, хотя ряд повторов и приложение показывали 75.
Теперь — рабочий подход (`analytics.working_set`: первый с самым большим весом).
"""

import httpx
import pytest

import api_v1


async def _client(fresh_db):
    await fresh_db.get_or_create_user(telegram_id=111, username="tester")
    code = await fresh_db.issue_oauth_link_code(111, ttl_seconds=600, digits=8)
    client = httpx.AsyncClient(transport=httpx.ASGITransport(app=api_v1.build_app()), base_url="http://test")
    resp = await client.post("/auth/link", json={"code": code})
    assert resp.status_code == 200, resp.text
    client.headers["Authorization"] = f"Bearer {resp.json()['token']}"
    return client


async def _parse(client, workout_id, exercise_id, text):
    resp = await client.post(
        f"/workouts/{workout_id}/sets/parse", json={"exercise_id": exercise_id, "text": text}
    )
    assert resp.status_code == 201, resp.text
    return [(s["weight"], s["reps"]) for s in resp.json()["sets"]]


@pytest.mark.asyncio
async def test_bare_reps_first_set_takes_last_session_working_weight(fresh_db):
    client = await _client(fresh_db)
    exercise_id = (await client.post("/exercises", json={"name": "Присед"})).json()["id"]

    first = (await client.post("/workouts/active")).json()["id"]
    # Рабочий подход прошлого раза — 60 (первый с самым большим весом);
    # последний — уже откат.
    await _parse(client, first, exercise_id, "60 8, 55 8")
    assert (await client.post(f"/workouts/{first}/finish")).status_code == 200

    second = (await client.post("/workouts/active")).json()["id"]
    assert second != first
    assert await _parse(client, second, exercise_id, "8") == [(60, 8)]
    # Дальше — как раньше: вес прошлого подхода сегодня.
    await _parse(client, second, exercise_id, "62.5 6")
    assert await _parse(client, second, exercise_id, "6") == [(62.5, 6)]


@pytest.mark.asyncio
async def test_bare_reps_without_history_stays_zero(fresh_db):
    client = await _client(fresh_db)
    exercise_id = (await client.post("/exercises", json={"name": "Подтягивания"})).json()["id"]
    workout_id = (await client.post("/workouts/active")).json()["id"]
    assert await _parse(client, workout_id, exercise_id, "8") == [(0, 8)]


async def _finished_session(client, exercise_id, text):
    workout_id = (await client.post("/workouts/active")).json()["id"]
    await _parse(client, workout_id, exercise_id, text)
    assert (await client.post(f"/workouts/{workout_id}/finish")).status_code == 200
    return workout_id


@pytest.mark.asyncio
async def test_bare_reps_first_set_skips_warmup_of_last_session(fresh_db):
    client = await _client(fresh_db)
    exercise_id = (await client.post("/exercises", json={"name": "Жим лёжа"})).json()["id"]
    first = await _finished_session(client, exercise_id, "40 8, 70 5, 75 5")

    second = (await client.post("/workouts/active")).json()["id"]
    assert second != first
    # Разминка 40×8 — не рабочий вес: «8» ложится на 75, как показывает ряд повторов.
    assert await _parse(client, second, exercise_id, "8") == [(75, 8)]
    # Дальше — вес прошлого подхода в этой тренировке, а не прошлого раза.
    await _parse(client, second, exercise_id, "72.5 6")
    assert await _parse(client, second, exercise_id, "6, 5") == [(72.5, 6), (72.5, 5)]


@pytest.mark.asyncio
async def test_bare_reps_first_set_working_weight_takes_first_of_equal_tops(fresh_db):
    client = await _client(fresh_db)
    exercise_id = (await client.post("/exercises", json={"name": "Тяга"})).json()["id"]
    await _finished_session(client, exercise_id, "60 5, 100 5, 100 3, 90 6")
    second = (await client.post("/workouts/active")).json()["id"]
    assert await _parse(client, second, exercise_id, "5") == [(100, 5)]


@pytest.mark.asyncio
async def test_sanity_check_compares_working_weight_not_warmup(fresh_db):
    client = await _client(fresh_db)
    exercise_id = (await client.post("/exercises", json={"name": "Присед"})).json()["id"]
    # Пустой гриф разминкой: 10 кг против рабочих 75 — меньше 15%, и старое
    # правило спрашивало «10 кг? в прошлый раз 75» про вес, которого человек не писал.
    await _finished_session(client, exercise_id, "10 10, 70 5, 75 5")
    second = (await client.post("/workouts/active")).json()["id"]
    resp = await client.post(
        f"/workouts/{second}/sets/parse",
        json={"exercise_id": exercise_id, "text": "8", "confirm_suspicious": True},
    )
    assert resp.status_code == 201, resp.text
    body = resp.json()
    assert not body.get("needs_confirmation")
    assert [(s["weight"], s["reps"]) for s in body["sets"]] == [(75, 8)]


@pytest.mark.asyncio
async def test_bare_reps_bodyweight_exercise_stays_zero(fresh_db):
    client = await _client(fresh_db)
    exercise_id = (await client.post("/exercises", json={"name": "Отжимания"})).json()["id"]
    await _finished_session(client, exercise_id, "0 15, 0 12")
    second = (await client.post("/workouts/active")).json()["id"]
    assert await _parse(client, second, exercise_id, "10") == [(0, 10)]
