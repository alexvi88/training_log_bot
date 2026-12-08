"""Правка подходов прошлой тренировки в истории → «Прошлый раз» и «🎯 Цель»
в идущей тренировке.

Случай владельца (iOS, кг): тренировку 5 декабря поправили в «Истории» —
все три подхода «Тяги на блоке одной рукой» стали 35 кг, — а в идущей
тренировке у того же упражнения остались старые числа. Сервер обязан отдавать
уже поправленное теми же ручками, которыми приложение строит обе строки
(`GET /exercises/{id}/progress` и `GET /workouts/{id}/exercises/{id}/next-target`),
и `previous_sets_text` в блоке идущей тренировки — тоже: своих снимков
«прошлого раза» у сервера нет.
"""

import httpx
import pytest

import api_v1
import db

pytestmark = pytest.mark.asyncio


@pytest.fixture
def client_factory():
    def _make():
        transport = httpx.ASGITransport(app=api_v1.build_app())
        return httpx.AsyncClient(transport=transport, base_url="http://test")

    return _make


async def _linked_client(fresh_db, client_factory, telegram_id=111):
    await fresh_db.get_or_create_user(telegram_id=telegram_id, username="tester")
    code = await fresh_db.issue_oauth_link_code(telegram_id, ttl_seconds=600, digits=8)
    client = client_factory()
    resp = await client.post("/auth/link", json={"code": code})
    assert resp.status_code == 200, resp.text
    client.headers["Authorization"] = f"Bearer {resp.json()['token']}"
    return client


async def test_every_edited_set_reaches_last_time_and_goal(fresh_db, client_factory):
    user_id = 111
    client = await _linked_client(fresh_db, client_factory, telegram_id=user_id)
    group_id = await db.create_muscle_group(user_id, "Бицепс")
    ex_id = await db.create_exercise(user_id, "Standing One-Arm Cable Curl", group_id)

    past = await db.create_finished_workout(
        user_id, started_at="2026-12-05T10:00:00", finished_at="2026-12-05T11:00:00"
    )
    block_id = await db.create_block(past, "single")
    await db.add_block_exercise(block_id, ex_id, 0)
    for i, reps in enumerate((12, 11, 9)):
        await db.add_set(block_id, ex_id, round_index=i + 1, order_in_round=0, weight=32.0, reps=reps)

    # Правка в «Истории» — тем же PATCH, что зовёт WorkoutDetailView: каждый
    # подход отдельным запросом, тело {weight, reps, rpe}.
    detail = (await client.get(f"/workouts/{past}")).json()
    sets = [s for b in detail["blocks"] for e in b["exercises"] for s in e["sets"]]
    assert len(sets) == 3
    for s in sets:
        resp = await client.patch(
            f"/workouts/{past}/sets/{s['id']}", json={"weight": 35.0, "reps": s["reps"], "rpe": None}
        )
        assert resp.status_code == 200, resp.text

    detail = (await client.get(f"/workouts/{past}")).json()
    shown = [(s["weight"], s["reps"]) for b in detail["blocks"] for e in b["exercises"] for s in e["sets"]]
    assert shown == [(35.0, 12), (35.0, 11), (35.0, 9)]

    # «Прошлый раз» приложение собирает из истории упражнения.
    history = (await client.get(f"/exercises/{ex_id}/progress")).json()
    last = [(r["weight"], r["reps"]) for r in history if r["workout_id"] == past]
    assert last == [(35.0, 12), (35.0, 11), (35.0, 9)]
    assert all(r["load_weight"] == 35.0 for r in history)

    # Новая тренировка: цель — от поправленных 35 кг, а не от старых 32.
    resp = await client.post("/workouts/active", json={})
    assert resp.status_code in (200, 201), resp.text
    live = resp.json()["id"]
    hint = (await client.get(f"/workouts/{live}/exercises/{ex_id}/next-target")).json()["hint"]
    assert hint is not None
    assert hint["target_weight"] >= 35.0, hint

    # И `previous_sets_text` у блока идущей тренировки после первого подхода.
    resp = await client.post(
        f"/workouts/{live}/sets", json={"exercise_id": ex_id, "weight": 35.0, "reps": 12}
    )
    assert resp.status_code in (200, 201), resp.text
    live_detail = (await client.get(f"/workouts/{live}")).json()
    texts = [e.get("previous_sets_text") for b in live_detail["blocks"] for e in b["exercises"]]
    assert texts and texts[0] and "32" not in texts[0], texts
    assert texts[0].count("35") == 3, texts
