"""Кардио в полной выгрузке (full_export.py, workouts.csv) и обратно через
импорт: время и дистанция — своими колонками в конце, импорт читает их
кардио-подходом, в том числе «только время» у своего упражнения вне
каталога. И «только время» у Strong и Lyfta (кардио каталога)."""

import csv
import io
import zipfile

import httpx
import pytest

import ai_trainer
import api_v1
import full_export
import seed_data
from handlers.csv_import import _auto_detect, _build_workout_groups, _read_table


@pytest.fixture(autouse=True)
def _no_model(monkeypatch):
    monkeypatch.setattr(ai_trainer, "is_configured", lambda: False)


async def _client(db, telegram_id: int) -> httpx.AsyncClient:
    await db.get_or_create_user(telegram_id=telegram_id, username=f"u{telegram_id}")
    code = await db.issue_oauth_link_code(telegram_id, ttl_seconds=600, digits=8)
    client = httpx.AsyncClient(transport=httpx.ASGITransport(app=api_v1.build_app()), base_url="http://test")
    resp = await client.post("/auth/link", json={"code": code})
    client.headers["Authorization"] = f"Bearer {resp.json()['token']}"
    return client


async def _diary_with_cardio(db, user_id: int) -> None:
    await db.get_or_create_user(telegram_id=user_id, username=f"u{user_id}")
    run = await db.create_exercise(user_id, "Пробежка своя", None, measure=seed_data.MEASURE_CARDIO)
    bench = await db.create_exercise(user_id, "Жим свой", None)
    wid = await db.create_workout(user_id, started_at="2026-05-01T10:00:00")
    block = await db.create_block(wid, "single")
    await db.add_block_exercise(block, bench, 0)
    await db.add_set(block, bench, 1, 0, 100.0, 5)
    cblock = await db.create_block(wid, "single")
    await db.add_block_exercise(cblock, run, 0)
    await db.add_set(cblock, run, 1, 0, 0.0, 0, duration_sec=1680, distance_m=5200.0)
    await db.add_set(cblock, run, 2, 0, 0.0, 0, duration_sec=600)
    await db.finish_workout(wid, finished_at="2026-05-01T11:00:00")


def _workouts_csv(data: bytes) -> str:
    with zipfile.ZipFile(io.BytesIO(data)) as zf:
        return zf.read("workouts.csv").decode("utf-8-sig")


async def test_export_writes_cardio_columns_at_the_end(fresh_db):
    await _diary_with_cardio(fresh_db, 701)
    data, _ = await full_export.build_archive_bytes(701)
    rows = list(csv.reader(io.StringIO(_workouts_csv(data))))
    header = rows[0]
    assert header[:12] == [
        "started_at", "exercise", "round_index", "weight", "reps", "rpe",
        "unit", "finished_at", "status", "title", "workout_note", "exercise_note",
    ]
    assert header[12:] == ["duration_sec", "distance_m"]
    by_exercise = {}
    for row in rows[1:]:
        by_exercise.setdefault(row[1], []).append(row)
    bench = by_exercise["Жим свой"][0]
    assert (bench[3], bench[4], bench[12], bench[13]) == ("100", "5", "", "")
    run = by_exercise["Пробежка своя"]
    assert [(r[3], r[4], r[12], r[13]) for r in run] == [("0", "0", "1680", "5200"), ("0", "0", "600", "")]


async def test_export_round_trips_through_import_as_cardio(fresh_db):
    db = fresh_db
    await _diary_with_cardio(db, 702)
    data, _ = await full_export.build_archive_bytes(702)
    text = _workouts_csv(data)

    client = await _client(db, 703)
    preview = (await client.post("/import/csv/preview", json={"csv": text})).json()
    assert not preview.get("skipped"), preview.get("skipped")
    resp = await client.post("/import/csv", json={"csv": text})
    assert resp.status_code in (200, 201), resp.text
    cur = await db.conn().execute(
        "SELECT e.display_name, e.measure, s.weight, s.reps, s.duration_sec, s.distance_m "
        "FROM sets s JOIN exercises e ON e.id = s.exercise_id WHERE e.user_id = ? ORDER BY s.id",
        (703,),
    )
    rows = [dict(r) for r in await cur.fetchall()]
    run = [r for r in rows if r["display_name"] == "Пробежка своя"]
    assert [(r["measure"], r["weight"], r["reps"], r["duration_sec"], r["distance_m"]) for r in run] == [
        ("cardio", 0, 0, 1680, 5200), ("cardio", 0, 0, 600, None),
    ]
    bench = [r for r in rows if r["display_name"] == "Жим свой"]
    assert [(r["measure"], r["weight"], r["reps"], r["duration_sec"]) for r in bench] == [(None, 100, 5, None)]
    await client.aclose()


def test_duration_sec_column_alone_is_cardio_even_for_own_exercise():
    text = (
        "date,exercise,weight_kg,reps,notes,duration_sec,distance_m\n"
        "2026-09-01,Плавание,0,0,,1500,\n"
        "2026-09-01,Плавание,0,0,,600,400\n"
    )
    headers, rows, _ = _read_table(text)
    workouts = _build_workout_groups(rows, _auto_detect(headers), stats={})
    assert workouts[0]["entries"][0]["cardio"] == [[1500, None], [600, 400.0]]


def test_strong_time_only_catalog_cardio():
    text = (
        "Date,Workout Name,Duration,Exercise Name,Set Order,Weight,Reps,Distance,Seconds,Notes,Workout Notes,RPE\n"
        "2026-09-01 18:00:00,Run,30m,Running (Treadmill),1,0,0,0,1800,,,\n"
    )
    headers, rows, _ = _read_table(text)
    workouts = _build_workout_groups(rows, _auto_detect(headers), stats={})
    assert workouts[0]["entries"][0]["cardio"] == [[1800, None]]


def test_lyfta_time_only_catalog_cardio():
    text = (
        "Title,Date,Duration,Exercise,Superset id,Weight,Reps,Distance,Time,Set Type\n"
        "Cardio,2026-11-30 22:55:56,00:20:00,Jump Rope,,0,0,0,00:10:00,NORMAL_SET\n"
    )
    headers, rows, _ = _read_table(text)
    workouts = _build_workout_groups(rows, _auto_detect(headers), stats={})
    assert workouts[0]["entries"][0]["cardio"] == [[600, None]]
