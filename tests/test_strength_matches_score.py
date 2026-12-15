"""«Сила за 4 недели» в «Прогрессе» (GET /v1/dashboard → lifts) и «Прогрессия»
в «Оценке» (GET /v1/progress/score → lifts) — один расчёт роста движения.

Есть «Прогрессия» у оценки — доска берёт ровно её числа. Её ещё нет («мало
данных», числа нет) — доска сравнивает лучший последних 2 недель с лучшим
первых 2 недель движения и называет реальный срок.

Было: у демо-атлета с четырьмя неделями истории доска писала «жим 70 → 88,
+25%», а оценка про тот же жим — «мало данных — сравню позже»: доска брала
лучший до окна против лучшего в окне (а «Силу» — половину тренировок против
половины), оценка — лучший за 2 недели против лучшего 4–6 недель назад с
калибровкой новичка. Теперь обе берут progress_score.strength_lifts.
"""

from __future__ import annotations

import datetime as dt

import httpx
import pytest

import api_v1
import db
import timeutil

pytestmark = pytest.mark.asyncio


@pytest.fixture
def client_factory():
    def _make():
        transport = httpx.ASGITransport(app=api_v1.build_app())
        return httpx.AsyncClient(transport=transport, base_url="http://test")

    return _make


async def _client(fresh_db, client_factory, telegram_id: int = 111):
    await fresh_db.get_or_create_user(telegram_id=telegram_id, username="tester", language_code="ru")
    await fresh_db.set_user_lang(telegram_id, "ru")
    code = await fresh_db.issue_oauth_link_code(telegram_id, ttl_seconds=600, digits=8)
    client = client_factory()
    resp = await client.post("/auth/link", json={"code": code})
    assert resp.status_code == 200, resp.text
    client.headers["Authorization"] = f"Bearer {resp.json()['token']}"
    return client


async def _template_id(name: str) -> int:
    cur = await db.conn().execute(
        "SELECT id FROM exercises WHERE is_template = 1 AND user_id IS NULL AND name = ?", (name,)
    )
    return (await cur.fetchone())["id"]


async def _workout(user_id: int, day: dt.date, lifts: list[tuple[int, float]]) -> int:
    wid = await db.create_finished_workout(
        user_id, started_at=f"{day.isoformat()}T10:00:00", finished_at=f"{day.isoformat()}T11:00:00",
    )
    for order, (ex_id, weight) in enumerate(lifts):
        block = await db.create_block(wid, "single")
        await db.add_block_exercise(block, ex_id, order)
        for i in range(3):
            await db.add_set(block, ex_id, round_index=i + 1, order_in_round=0, weight=weight, reps=5)
    return wid


async def _seed(user_id: int, days: int) -> tuple[dict[str, int], int]:
    """Две тренировки в неделю за `days` дней: жим растёт 70 → 88 к концу,
    присед 93 → 108, тяга в наклоне стоит, жим стоя проседает. Последняя
    тренировка — её id."""
    ids = {
        key: await db.fork_exercise_from_template(user_id, await _template_id(name))
        for key, name in (("bench", "Жим штанги лёжа"), ("squat", "Присед со штангой"),
                          ("row", "Тяга штанги в наклоне"), ("ohp", "Жим штанги стоя"))
    }
    today = timeutil.user_today(await db.get_user(user_id))
    last = 0
    for n in range(days, -1, -3 if days < 40 else -4):
        k = (days - n) / days
        last = await _workout(user_id, today - dt.timedelta(days=n), [
            (ids["bench"], round(70 + 18 * k)), (ids["squat"], round(93 + 15 * k)),
            (ids["row"], 60), (ids["ohp"], round(50 - 6 * k)),
        ])
    return ids, last


async def _both(client, query: str = ""):
    dash = (await client.get(f"/dashboard{query}")).json()["lifts"]
    score = (await client.get("/progress/score")).json()["lifts"]
    return dash, score


def _assert_agree(dash, score):
    rated = {lift["exercise_id"]: lift for lift in score if lift["rated"] and lift["current_e1rm"] is not None}
    unrated = {lift["exercise_id"] for lift in score if not lift["rated"]}
    tiles = {tile["exercise_id"]: tile for tile in dash["tiles"]}
    # Ни одной плитки роста у движения, про которое оценка пишет «мало данных».
    assert not set(tiles) & unrated
    # Плитка — тот же рост, что в оценке, и только у выросших там.
    for ex_id, tile in tiles.items():
        assert ex_id in rated
        assert tile["growth"] == f"+{round(rated[ex_id]['change_pct'])}%"
    grown = {ex_id for ex_id, lift in rated.items() if lift["change_pct"] >= 1.0}
    assert set(tiles) <= grown
    strength = dash["strength"]
    if not rated:
        assert strength is None and not tiles
        return
    # «растут · держатся · просели» — те же движения, что оценивает «Оценка».
    assert strength["lifts"] == len(rated)
    assert strength["up"] == len(grown)
    assert strength["down"] == sum(1 for lift in rated.values() if lift["change_pct"] <= -1.0)


async def test_newcomer_board_counts_from_the_first_two_weeks(fresh_db, client_factory):
    """Как демо: 29 дней истории, жим 70 → 88. Оценка ещё не сравнивает и
    числа не показывает; доска не пропадает — рост от первых двух недель."""
    client = await _client(fresh_db, client_factory)
    ids, _ = await _seed(111, 29)
    user = await db.get_user(111)
    today = timeutil.user_today(user)

    dash, score = await _both(client)

    assert all(not lift["rated"] and lift["change_pct"] is None for lift in score)
    strength = dash["strength"]
    assert strength is not None
    assert "4" in strength["title"]  # 29 дней — четыре недели с начала
    # Сверка руками: лучший e1RM последних 14 дней против лучшего первых 14.
    first_day = today - dt.timedelta(days=29)
    changes = {}
    for ex_id in ids.values():
        sessions = [
            (dt.date.fromisoformat(r["day"]), float(r["e1rm"]))
            for r in await db.progress_score_sets(111, first_day.isoformat(), today.isoformat(), user["e1rm_formula"])
            if r["exercise_id"] == ex_id
        ]
        base = max(e for day, e in sessions if day <= first_day + dt.timedelta(days=13))
        cur = max(e for day, e in sessions if day >= today - dt.timedelta(days=13))
        changes[ex_id] = (cur / base - 1) * 100, base, cur
    up = [ex for ex, (c, _, _) in changes.items() if c >= 1.0]
    down = [ex for ex, (c, _, _) in changes.items() if c <= -1.0]
    assert (strength["lifts"], strength["up"], strength["down"]) == (4, len(up), len(down))
    assert set(up) == {ids["bench"], ids["squat"]}
    tiles = {t["exercise_id"]: t for t in dash["tiles"]}
    assert set(tiles) == set(up)
    for ex_id, tile in tiles.items():
        change, base, cur = changes[ex_id]
        assert tile["growth"] == f"+{round(change)}%"
        assert tile["detail"] == f"{cur:.0f}кг vs {base:.0f}кг"


async def test_board_uses_the_score_progression_per_lift(fresh_db, client_factory):
    client = await _client(fresh_db, client_factory)
    ids, _ = await _seed(111, 60)

    dash, score = await _both(client)

    _assert_agree(dash, score)
    rated = {lift["exercise_id"]: lift for lift in score if lift["rated"]}
    assert set(rated) == set(ids.values())
    assert [tile["exercise_id"] for tile in dash["tiles"]][:2] == [ids["bench"], ids["squat"]]
    strength = dash["strength"]
    assert (strength["lifts"], strength["up"], strength["flat"], strength["down"]) == (4, 2, 1, 1)
    assert "4" in strength["title"]
    # Плитка называет те же e1RM, что оценка: текущий против базы.
    bench = rated[ids["bench"]]
    tile = next(t for t in dash["tiles"] if t["exercise_id"] == ids["bench"])
    assert tile["detail"] == f"{bench['current_e1rm']:.0f}кг vs {bench['baseline_e1rm']:.0f}кг"


async def test_excluded_workout_leaves_the_board_too(fresh_db, client_factory):
    """Тренировка в окне «Вернуть» (`?exclude_workout=`) не считается в силе —
    как во всей остальной сводке."""
    client = await _client(fresh_db, client_factory)
    _, last = await _seed(111, 60)

    with_last = (await client.get("/dashboard")).json()["lifts"]["strength"]
    without_last = (await client.get(f"/dashboard?exclude_workout={last}")).json()["lifts"]["strength"]
    await db.discard_workout(last)
    dash, score = await _both(client)

    assert without_last == dash["strength"]
    assert with_last != without_last
    _assert_agree(dash, score)
