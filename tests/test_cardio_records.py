"""Рекорды кардио — только «самое долгое» (cardio_records.py): `cardio_records`
в `GET /v1/exercises/{id}/progress/sessions`, `rewards.cardio_records` у finish
и строка под карточкой завершения в боте. Первое кардио упражнения — не
рекорд; равное прошлому — тоже; дистанция и темп рекордами не считаются."""

import httpx

import api_v1
import cardio_records
import i18n
import seed_data
from handlers import workout as workout_handlers


async def _client(db, uid, lang="ru"):
    await db.get_or_create_user(telegram_id=uid, username=f"u{uid}")
    await db.set_user_lang(uid, lang)
    code = await db.issue_oauth_link_code(uid, ttl_seconds=600, digits=8)
    client = httpx.AsyncClient(transport=httpx.ASGITransport(app=api_v1.build_app()), base_url="http://test")
    resp = await client.post("/auth/link", json={"code": code})
    client.headers["Authorization"] = f"Bearer {resp.json()['token']}"
    return client


async def _workout(client, sets):
    wid = (await client.post("/workouts/active", json={})).json()["id"]
    for body in sets:
        resp = await client.post(f"/workouts/{wid}/sets", json=body)
        assert resp.status_code == 201, resp.text
    resp = await client.post(f"/workouts/{wid}/finish", json={})
    assert resp.status_code == 200, resp.text
    return resp.json()


async def test_finish_rewards_claim_only_a_beaten_longest(fresh_db):
    client = await _client(fresh_db, 741)
    run = (await client.post("/exercises", json={"name": "Бег", "measure": "cardio"})).json()
    bench = (await client.post("/exercises", json={"name": "Жим"})).json()

    # Первое кардио упражнения — сравнивать не с чем, рекорда нет.
    first = await _workout(client, [
        {"exercise_id": run["id"], "duration_sec": 1800, "distance_m": 5000},
        {"exercise_id": bench["id"], "weight": 60, "reps": 8},
    ])
    assert first["rewards"]["cardio_records"] == []

    # Равное прошлому — не рекорд; дальше, но короче — тоже не рекорд
    # (дистанция рекордом не считается).
    same = await _workout(client, [{"exercise_id": run["id"], "duration_sec": 1800, "distance_m": 9000}])
    assert same["rewards"]["cardio_records"] == []

    # Только время, дольше прошлого — рекорд.
    longer = await _workout(client, [
        {"exercise_id": run["id"], "duration_sec": 600},
        {"exercise_id": run["id"], "duration_sec": 2700},
    ])
    assert longer["rewards"]["cardio_records"] == [{
        "exercise_id": run["id"],
        "exercise_name": "Бег",
        "kind": "duration",
        "text": "🏃 Рекорд: самое долгое — 45 мин · Бег",
    }]
    # Силовые поля итогов — как раньше.
    assert longer["rewards"]["sets"] == 0
    await client.aclose()


async def test_progress_cardio_records_contract(fresh_db):
    client = await _client(fresh_db, 742, lang="en")
    run = (await client.post("/exercises", json={"name": "Run", "measure": "cardio"})).json()
    bench = (await client.post("/exercises", json={"name": "Bench"})).json()

    empty = (await client.get(f"/exercises/{run['id']}/progress/sessions")).json()
    assert empty["cardio_records"] == {"longest_duration_sec": None, "longest_duration_date": None}

    await _workout(client, [
        {"exercise_id": run["id"], "duration_sec": 1500},
        {"exercise_id": run["id"], "duration_sec": 3900, "distance_m": 10000},
        {"exercise_id": bench["id"], "weight": 60, "reps": 8},
    ])
    series = (await client.get(f"/exercises/{run['id']}/progress/sessions")).json()
    records = series["cardio_records"]
    assert set(records) == {"longest_duration_sec", "longest_duration_date"}
    assert records["longest_duration_sec"] == 3900
    assert records["longest_duration_date"] == series["points"][0]["date"]
    assert series["records"] is None

    strength = (await client.get(f"/exercises/{bench['id']}/progress/sessions")).json()
    assert strength["cardio_records"] is None
    await client.aclose()


async def test_imported_history_counts_and_earlier_workouts_only(fresh_db):
    """Перенесённая история — данные: её отрезок держит планку. «Прошлое» —
    тренировки, начатые раньше этой: занесённая задним числом короче
    свежего рекорда не превращается в «рекорд» и не отменяет его."""
    db = fresh_db
    await db.get_or_create_user(telegram_id=743, username="u")
    run = await db.create_exercise(743, "Бег", None, measure=seed_data.MEASURE_CARDIO)

    async def finished(day, seconds, *, imported=False):
        wid = await db.create_workout(743, started_at=f"{day}T10:00:00")
        block = await db.create_block(wid, "single")
        await db.add_block_exercise(block, run, 0)
        await db.add_set(block, run, 1, 0, 0.0, 0, duration_sec=seconds)
        await db.finish_workout(wid, finished_at=f"{day}T11:00:00")
        if imported:
            await db.conn().execute("UPDATE workouts SET source = 'import' WHERE id = ?", (wid,))
            await db.conn().commit()
        return await db.get_workout(wid)

    await finished("2026-01-01", 3600, imported=True)
    shorter = await finished("2026-02-01", 3000)
    assert await cardio_records.workout_records(shorter) == []
    longer = await finished("2026-03-01", 4000)
    assert [r.duration_sec for r in await cardio_records.workout_records(longer)] == [4000]
    # Задним числом, между ними: дольше январского — рекорд на свою дату.
    backfilled = await finished("2026-01-15", 3700)
    assert [r.duration_sec for r in await cardio_records.workout_records(backfilled)] == [3700]
    assert (await cardio_records.longest_duration(run))[0] == 4000


async def test_bot_finish_card_shows_cardio_record_line(fresh_db):
    db = fresh_db
    await db.get_or_create_user(telegram_id=744, username="u")
    run = await db.create_exercise(744, "Бег <дорожка>", None, measure=seed_data.MEASURE_CARDIO)
    user = await db.get_user(744)
    lines = []
    for day, seconds in (("2026-01-01", 1200), ("2026-01-02", 2700)):
        wid = await db.create_workout(744, started_at=f"{day}T10:00:00")
        block = await db.create_block(wid, "single")
        await db.add_block_exercise(block, run, 0)
        await db.add_set(block, run, 1, 0, 0.0, 0, duration_sec=seconds)
        await db.finish_workout(wid, finished_at=f"{day}T11:00:00")
        with i18n.use_lang("ru"):
            lines.append(await workout_handlers._cardio_total_line(wid, user))
    assert "Рекорд" not in lines[0]
    assert lines[1].strip().splitlines() == [
        "🏃 Кардио: 45 мин",
        "🏃 Рекорд: самое долгое — 45 мин · Бег &lt;дорожка&gt;",
    ]


async def test_time_only_offline_path_and_totals(fresh_db):
    """Только время, без дистанции, — по офлайн-пути (ключ попытки и время
    подхода с телефона, повтор после закрытия): итог тренировки, прогресс и
    рекорды не падают на пустой дистанции."""
    client = await _client(fresh_db, 745)
    run = (await client.post("/exercises", json={"name": "Бег", "measure": "cardio"})).json()
    wid = (await client.post("/workouts/active", json={})).json()["id"]
    body = {"exercise_id": run["id"], "duration_sec": 1500, "distance_m": None, "idempotency_key": "off-1"}
    first = await client.post(f"/workouts/{wid}/sets", json=body)
    assert first.status_code == 201, first.text
    assert (first.json()["duration_sec"], first.json()["distance_m"]) == (1500, None)
    finished = (await client.post(f"/workouts/{wid}/finish", json={})).json()
    assert finished["cardio_sec"] == 1500 and finished["cardio_distance_m"] is None
    assert finished["rewards"]["cardio_records"] == []
    # Досылка того же подхода после закрытия — тот же подход, не 409.
    again = await client.post(f"/workouts/{wid}/sets", json=body)
    assert again.status_code == 201 and again.json()["id"] == first.json()["id"]
    series = (await client.get(f"/exercises/{run['id']}/progress/sessions")).json()
    point = series["points"][0]
    assert (point["duration_sec"], point["distance_m"], point["sets_text"]) == (1500, None, "25 мин")
    assert series["cardio_records"]["longest_duration_sec"] == 1500
    await client.aclose()
