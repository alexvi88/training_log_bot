"""AI-тренер видит кардио: в истории тренировок (list_recent_workouts,
get_full_workout_history, get_active_workout) кардио-подход — 'cardio 28:30
5.2km', а не «0x0»; в сводке — `measure: cardio`; get_exercise_progress у
кардио — сессии с итогом времени и дистанции. В силовую аналитику (сравнение
периодов, e1RM, тоннаж) кардио не идёт."""

import datetime as dt
import json

import ai_trainer
import seed_data


async def _diary(db, user_id):
    await db.get_or_create_user(telegram_id=user_id, username=f"u{user_id}")
    run = await db.create_exercise(user_id, "Бег", None, measure=seed_data.MEASURE_CARDIO)
    bench = await db.create_exercise(user_id, "Жим", None)
    started = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=1)).replace(microsecond=0)
    wid = await db.create_workout(user_id, started_at=started.isoformat())
    block = await db.create_block(wid, "single")
    await db.add_block_exercise(block, bench, 0)
    await db.add_set(block, bench, 1, 0, 100.0, 5)
    cblock = await db.create_block(wid, "single")
    await db.add_block_exercise(cblock, run, 0)
    await db.add_set(cblock, run, 1, 0, 0.0, 0, duration_sec=1710, distance_m=5200.0)
    await db.add_set(cblock, run, 2, 0, 0.0, 0, duration_sec=3900)
    await db.finish_workout(wid, finished_at=(started + dt.timedelta(hours=1)).isoformat())
    return run, bench


async def _tool(user_id, name, args=None):
    return json.loads(await ai_trainer.execute_tool(user_id, name, args or {}))


def test_fmt_set_cardio_and_strength():
    assert ai_trainer._fmt_set({"weight": 100.0, "reps": 8, "rpe": None, "duration_sec": None,
                                "distance_m": None}) == "100x8"
    assert ai_trainer._fmt_set({"weight": 0, "reps": 0, "rpe": None, "duration_sec": 1710,
                                "distance_m": 5200.0}) == "cardio 28:30 5.2km"
    assert ai_trainer._fmt_set({"weight": 0, "reps": 0, "rpe": None, "duration_sec": 3900,
                                "distance_m": None}) == "cardio 1:05:00"


async def test_history_tools_show_cardio(fresh_db):
    await _diary(fresh_db, 731)
    recent = await _tool(731, "list_recent_workouts")
    exercises = {e["name"]: e["sets"] for e in recent["workouts"][-1]["exercises"]}
    assert exercises["Жим"] == ["100x5"]
    assert exercises["Бег"] == ["cardio 28:30 5.2km", "cardio 1:05:00"]
    full = await _tool(731, "get_full_workout_history")
    assert "cardio 1:05:00" in json.dumps(full)

    overview = await _tool(731, "get_training_overview")
    by_name = {e["name"]: e for e in overview["exercises"]}
    assert by_name["Бег"]["measure"] == "cardio"
    assert "measure" not in by_name["Жим"]


async def test_active_workout_shows_cardio(fresh_db):
    await fresh_db.get_or_create_user(telegram_id=732, username="u")
    run = await fresh_db.create_exercise(732, "Бег", None, measure=seed_data.MEASURE_CARDIO)
    wid = await fresh_db.create_workout(732)
    block = await fresh_db.create_block(wid, "single")
    await fresh_db.add_block_exercise(block, run, 0)
    await fresh_db.add_set(block, run, 1, 0, 0.0, 0, duration_sec=600)
    active = await _tool(732, "get_active_workout")
    assert active["exercises"][0]["sets"] == ["cardio 10:00"]


async def test_exercise_progress_of_cardio_and_strength_untouched(fresh_db):
    await _diary(fresh_db, 733)
    cardio = await _tool(733, "get_exercise_progress", {"exercise_name": "Бег"})
    assert cardio["measure"] == "cardio"
    assert cardio["total_sessions"] == 1
    assert cardio["sessions"][0]["sets"] == ["cardio 28:30 5.2km", "cardio 1:05:00"]
    assert cardio["sessions"][0]["total"] == "cardio 1:33:30 5.2km"
    assert "records" not in cardio and "card" not in cardio

    strength = await _tool(733, "get_exercise_progress", {"exercise_name": "Жим"})
    assert strength["sessions"][0]["sets"] == ["100x5"]
    assert strength["records"]["max_weight"] == 100


async def test_compare_periods_ignores_cardio(fresh_db):
    await _diary(fresh_db, 734)
    result = await _tool(734, "compare_periods", {"days": 30})
    names = json.dumps(result, ensure_ascii=False)
    assert "Жим" in names
    assert "Бег" not in names
