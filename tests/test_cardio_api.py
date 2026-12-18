"""Кардио в /v1: `measure` у упражнения, подходы временем и дистанцией,
`cardio_sec`/`cardio_distance_m` у тренировки и то, что кардио не попадает в
тоннаж, число подходов итогов, рекорды и недельный объём."""

import httpx

import api_v1
import db as db_module
import seed_data


async def _client(fresh_db, uid, *, lang="ru", unit="kg"):
    await fresh_db.get_or_create_user(telegram_id=uid, username=f"u{uid}")
    await fresh_db.set_user_lang(uid, lang)
    if unit != "kg":
        await fresh_db.update_user(uid, unit=unit)
    code = await fresh_db.issue_oauth_link_code(uid, ttl_seconds=600, digits=8)
    client = httpx.AsyncClient(transport=httpx.ASGITransport(app=api_v1.build_app()), base_url="http://test")
    resp = await client.post("/auth/link", json={"code": code})
    client.headers["Authorization"] = f"Bearer {resp.json()['token']}"
    return client


async def _template(client, query, identity):
    templates = (await client.get("/exercise-templates", params={"query": query})).json()
    return next(t for t in templates if t["original_name"] == identity)


async def test_measure_on_exercise_objects_and_create(fresh_db):
    client = await _client(fresh_db, 501)
    own = (await client.post("/exercises", json={"name": "Жим лёжа свой"})).json()
    assert own["measure"] == "weight_reps"
    run = await client.post("/exercises", json={"name": "Пробежка", "measure": "cardio"})
    assert run.status_code == 201, run.text
    run = run.json()
    assert run["measure"] == "cardio"
    assert run["start_weight"] is None
    # Без группы кардио ложится во встроенную «Кардио».
    groups = {g["id"]: g for g in (await client.get("/muscle-groups")).json()}
    assert groups[run["primary_group_id"]]["name"] == "Кардио"
    bad = await client.post("/exercises", json={"name": "Что-то", "measure": "swim"})
    assert bad.status_code == 400
    assert bad.json()["error"] == "bad_measure"
    assert bad.json()["message"]
    listed = {e["id"]: e for e in (await client.get("/exercises")).json()}
    assert listed[run["id"]]["measure"] == "cardio"
    assert listed[own["id"]]["measure"] == "weight_reps"
    await client.aclose()


async def test_catalog_cardio_template_forks_as_cardio(fresh_db):
    client = await _client(fresh_db, 502, lang="en")
    template = await _template(client, "treadmill", "Бег на дорожке")
    assert template["measure"] == "cardio"
    assert template["name"] == "Treadmill Run"
    resp = await client.post(f"/exercise-templates/{template['id']}/add")
    assert resp.status_code in (200, 201), resp.text
    fork = resp.json()
    assert fork["measure"] == "cardio"
    assert fork["display_name"] == "Treadmill Run"
    await client.aclose()


async def test_patch_measure_and_409_when_sets_exist(fresh_db):
    client = await _client(fresh_db, 503)
    ex = (await client.post("/exercises", json={"name": "Скакалка своя"})).json()
    resp = await client.patch(f"/exercises/{ex['id']}", json={"measure": "cardio"})
    assert resp.status_code == 200, resp.text
    assert resp.json()["measure"] == "cardio"
    workout = (await client.post("/workouts/active", json={})).json()
    resp = await client.post(
        f"/workouts/{workout['id']}/sets", json={"exercise_id": ex["id"], "duration_sec": 600},
    )
    assert resp.status_code == 201, resp.text
    resp = await client.patch(f"/exercises/{ex['id']}", json={"measure": "weight_reps"})
    assert resp.status_code == 409
    assert resp.json()["error"] == "measure_has_sets"
    assert "подход" in resp.json()["message"]
    # Тот же тип — не ошибка.
    resp = await client.patch(f"/exercises/{ex['id']}", json={"measure": "cardio"})
    assert resp.status_code == 200
    await client.aclose()


async def test_cardio_set_logging_and_workout_totals(fresh_db):
    client = await _client(fresh_db, 504)
    run = (await client.post("/exercises", json={"name": "Бег", "measure": "cardio"})).json()
    bench = (await client.post("/exercises", json={"name": "Жим"})).json()
    workout = (await client.post("/workouts/active", json={})).json()
    wid = workout["id"]

    resp = await client.post(
        f"/workouts/{wid}/sets",
        json={"exercise_id": run["id"], "duration_sec": 1680, "distance_m": 5200, "idempotency_key": "k1"},
    )
    assert resp.status_code == 201, resp.text
    body = resp.json()
    assert body["duration_sec"] == 1680 and body["distance_m"] == 5200
    assert body["weight"] == 0 and body["reps"] == 0
    assert body["is_record"] is False
    # Повтор того же ключа — тот же подход.
    again = await client.post(
        f"/workouts/{wid}/sets",
        json={"exercise_id": run["id"], "duration_sec": 1680, "distance_m": 5200, "idempotency_key": "k1"},
    )
    assert again.json()["id"] == body["id"]

    # Без времени у кардио — 400 с человеческим текстом.
    resp = await client.post(f"/workouts/{wid}/sets", json={"exercise_id": run["id"], "weight": 10, "reps": 5})
    assert resp.status_code == 400
    assert resp.json()["error"] == "cardio_duration_required"
    resp = await client.post(f"/workouts/{wid}/sets", json={"exercise_id": run["id"], "duration_sec": 90000})
    assert resp.status_code == 400
    resp = await client.post(
        f"/workouts/{wid}/sets", json={"exercise_id": run["id"], "duration_sec": 60, "distance_m": -1}
    )
    assert resp.status_code == 400 and resp.json()["error"] == "bad_distance"
    # Время у силового — 400.
    resp = await client.post(
        f"/workouts/{wid}/sets", json={"exercise_id": bench["id"], "weight": 60, "reps": 8, "duration_sec": 60}
    )
    assert resp.status_code == 400
    assert resp.json()["error"] == "duration_not_for_strength"

    resp = await client.post(f"/workouts/{wid}/sets", json={"exercise_id": bench["id"], "weight": 60, "reps": 8})
    assert resp.status_code == 201
    strength = resp.json()
    assert strength["duration_sec"] is None and strength["distance_m"] is None

    # Строкой — тем же разбором, что у бота.
    resp = await client.post(
        f"/workouts/{wid}/sets/parse", json={"exercise_id": run["id"], "text": "10 мин"}
    )
    assert resp.status_code == 201, resp.text
    assert resp.json()["sets"][0]["duration_sec"] == 600
    resp = await client.post(
        f"/workouts/{wid}/sets/parse", json={"exercise_id": run["id"], "text": "быстро"}
    )
    assert resp.status_code == 400
    assert resp.json()["message"] == "Не понял время. Напиши минуты, например 25 или 5 км 28 мин"

    detail = (await client.get(f"/workouts/{wid}")).json()
    assert detail["cardio_sec"] == 1680 + 600
    assert detail["cardio_distance_m"] == 5200
    exercises = {e["exercise_id"]: e for b in detail["blocks"] for e in b["exercises"]}
    assert exercises[run["id"]]["measure"] == "cardio"
    assert exercises[bench["id"]]["measure"] == "weight_reps"
    assert all(s["is_gold"] is False for s in exercises[run["id"]]["sets"])

    finished = (await client.post(f"/workouts/{wid}/finish", json={})).json()
    assert finished["cardio_sec"] == 2280
    rewards = finished["rewards"]
    # Подходы и тоннаж итогов — только силовые.
    assert rewards["sets"] == 1
    assert rewards["tonnage"] == "480кг"
    await client.aclose()


async def test_cardio_detail_zero_without_cardio(fresh_db):
    client = await _client(fresh_db, 505)
    bench = (await client.post("/exercises", json={"name": "Жим"})).json()
    workout = (await client.post("/workouts/active", json={})).json()
    await client.post(f"/workouts/{workout['id']}/sets", json={"exercise_id": bench["id"], "weight": 60, "reps": 8})
    detail = (await client.get(f"/workouts/{workout['id']}")).json()
    assert detail["cardio_sec"] == 0
    assert detail["cardio_distance_m"] is None
    await client.aclose()


async def test_edit_cardio_set_in_finished_workout(fresh_db):
    client = await _client(fresh_db, 506, lang="en")
    run = (await client.post("/exercises", json={"name": "Run", "measure": "cardio"})).json()
    bench = (await client.post("/exercises", json={"name": "Bench"})).json()
    workout = (await client.post("/workouts/active", json={})).json()
    wid = workout["id"]
    logged = (await client.post(f"/workouts/{wid}/sets", json={"exercise_id": run["id"], "duration_sec": 600})).json()
    await client.post(f"/workouts/{wid}/sets", json={"exercise_id": bench["id"], "weight": 60, "reps": 8})
    await client.post(f"/workouts/{wid}/finish", json={})

    resp = await client.patch(
        f"/workouts/{wid}/sets/{logged['id']}", json={"duration_sec": 900, "distance_m": 2500}
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["duration_sec"] == 900 and resp.json()["distance_m"] == 2500
    resp = await client.patch(f"/workouts/{wid}/sets/{logged['id']}", json={"distance_m": None})
    assert resp.json()["distance_m"] is None and resp.json()["duration_sec"] == 900

    # Добавить кардио-подход в законченную тренировку.
    resp = await client.post(
        f"/workouts/{wid}/exercises/{run['id']}/sets", json={"duration_sec": 300, "distance_m": 1000}
    )
    assert resp.status_code == 201, resp.text
    assert resp.json()["duration_sec"] == 300
    # Время у силового в правке — 400 на языке атлета.
    sets = (await client.get(f"/workouts/{wid}")).json()["blocks"]
    bench_set = next(
        s for b in sets for e in b["exercises"] if e["exercise_id"] == bench["id"] for s in e["sets"]
    )
    resp = await client.patch(f"/workouts/{wid}/sets/{bench_set['id']}", json={"duration_sec": 60})
    assert resp.status_code == 400
    assert resp.json()["message"].startswith("I log this exercise by weight and reps")
    await client.aclose()


async def test_cardio_sets_stay_out_of_strength_stats(fresh_db):
    client = await _client(fresh_db, 507)
    run = (await client.post("/exercises", json={"name": "Бег", "measure": "cardio"})).json()
    bench = (await client.post("/exercises", json={"name": "Жим"})).json()
    workout = (await client.post("/workouts/active", json={})).json()
    wid = workout["id"]
    for _ in range(3):
        await client.post(f"/workouts/{wid}/sets", json={"exercise_id": run["id"], "duration_sec": 600})
    await client.post(f"/workouts/{wid}/sets", json={"exercise_id": bench["id"], "weight": 60, "reps": 8})
    await client.post(f"/workouts/{wid}/finish", json={})

    hof = await db_module.hall_of_fame_aggregates(507)
    assert hof["sets_count"] == 1
    assert hof["tonnage"] == 480
    volume = await db_module.weekly_volume_by_group(507, "2000-01-01", "2100-01-01")
    cardio_group = await db_module.cardio_muscle_group_id()
    assert cardio_group not in volume
    extremes = await db_module.achievement_extremes(507)
    assert extremes["max_sets"] == 1
    trained = {r["id"] for r in await db_module.list_trained_exercises(507)}
    assert run["id"] not in trained
    await client.aclose()


async def test_set_logged_event_marks_cardio(fresh_db):
    import lifecycle_events

    client = await _client(fresh_db, 508)
    run = (await client.post("/exercises", json={"name": "Бег", "measure": "cardio"})).json()
    workout = (await client.post("/workouts/active", json={})).json()
    resp = await client.post(
        f"/workouts/{workout['id']}/sets", json={"exercise_id": run["id"], "duration_sec": 600}
    )
    assert resp.status_code == 201
    cur = await db_module.conn().execute(
        "SELECT props FROM analytics_events WHERE user_id = ? AND event = ?",
        (508, lifecycle_events.SET_LOGGED),
    )
    rows = await cur.fetchall()
    assert rows and '"cardio":"yes"' in rows[-1]["props"]
    await client.aclose()


def test_measure_of_is_always_a_string():
    assert seed_data.measure_of(None) == "weight_reps"
    assert seed_data.measure_of({"measure": None}) == "weight_reps"
    assert seed_data.measure_of({"measure": "cardio"}) == "cardio"


async def test_progress_of_cardio_exercise(fresh_db):
    client = await _client(fresh_db, 509)
    run = (await client.post("/exercises", json={"name": "Бег", "measure": "cardio"})).json()
    bench = (await client.post("/exercises", json={"name": "Жим"})).json()
    workout = (await client.post("/workouts/active", json={})).json()
    wid = workout["id"]
    await client.post(f"/workouts/{wid}/sets", json={"exercise_id": run["id"], "duration_sec": 1200, "distance_m": 3000})
    await client.post(f"/workouts/{wid}/sets", json={"exercise_id": run["id"], "duration_sec": 600})
    await client.post(f"/workouts/{wid}/sets", json={"exercise_id": bench["id"], "weight": 60, "reps": 8})
    await client.post(f"/workouts/{wid}/finish", json={})

    raw = (await client.get(f"/exercises/{run['id']}/progress")).json()
    assert [(e["duration_sec"], e["distance_m"]) for e in raw] == [(1200, 3000), (600, None)]
    raw_bench = (await client.get(f"/exercises/{bench['id']}/progress")).json()
    assert raw_bench[0]["duration_sec"] is None and raw_bench[0]["distance_m"] is None

    series = (await client.get(f"/exercises/{run['id']}/progress/sessions")).json()
    assert series["metric"] == "cardio"
    assert series["metric_label"] == "Время, мин"
    point = series["points"][0]
    assert point["duration_sec"] == 1800 and point["distance_m"] == 3000
    assert point["value"] == 30
    assert point["sets_text"] == "3 км · 20 мин, 10 мин"
    strength = (await client.get(f"/exercises/{bench['id']}/progress/sessions")).json()
    assert strength["metric"] == "e1rm"
    assert strength["points"][0]["duration_sec"] is None
    await client.aclose()


async def test_app_build_before_cardio_is_asked_to_update(fresh_db):
    """Сборка до кардио (тренировка 3841: 1.0.14 (167)) шлёт к кардио вес ×
    повторы. «Укажи минуты» ей не помочь — полей времени нет: просим обновиться.
    Свежая сборка и запрос без версии получают прежнюю ошибку."""
    client = await _client(fresh_db, 507)
    run = (await client.post("/exercises", json={"name": "Ходьба в гору", "measure": "cardio"})).json()
    wid = (await client.post("/workouts/active", json={})).json()["id"]
    body = {"exercise_id": run["id"], "weight": 0, "reps": 10}

    old = await client.post(f"/workouts/{wid}/sets", json=body, headers={"X-App-Version": "1.0.14 (167)"})
    assert old.status_code == 400
    assert old.json()["error"] == "app_update_required"
    assert "Обнови приложение" in old.json()["message"]

    for headers in ({"X-App-Version": "1.0.16 (207)"}, {}):
        resp = await client.post(f"/workouts/{wid}/sets", json=body, headers=headers)
        assert resp.json()["error"] == "cardio_duration_required"
    await client.aclose()
