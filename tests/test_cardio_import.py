"""Импорт кардио из Hevy/Strong: строка со временем и дистанцией (или только
временем у кардио каталога) — кардио-подход в упражнении с measure 'cardio',
а не пропуск. Планка «только секунды» — по-прежнему duration_only; дистанция
без времени — cardio (времени нет — записать нечего)."""

import httpx
import pytest

import ai_trainer
import api_v1
from handlers.csv_import import _auto_detect, _build_workout_groups, _read_table

HEVY_HEADER = (
    "title,start_time,end_time,description,exercise_title,superset_id,exercise_notes,"
    "set_index,set_type,weight_kg,reps,distance_km,duration_seconds,rpe\n"
)
ROW = '"A","1 Sep 2026, 18:00","1 Sep 2026, 19:00",,{name},,,{i},normal,{w},{r},{km},{sec},\n'

CSV = HEVY_HEADER + (
    ROW.format(name="Treadmill", i=0, w="", r="", km="5.2", sec="1680")
    + ROW.format(name="Jump Rope", i=0, w="", r="", km="", sec="300")
    + ROW.format(name="Cycling", i=0, w="", r="", km="20", sec="3600")
    + ROW.format(name="Plank", i=0, w="", r="", km="", sec="60")
    + ROW.format(name="Rowing Machine", i=0, w="", r="", km="2", sec="")
    + ROW.format(name="Bench Press (Barbell)", i=0, w="100", r="5", km="", sec="")
)


@pytest.fixture(autouse=True)
def _no_model(monkeypatch):
    monkeypatch.setattr(ai_trainer, "is_configured", lambda: False)


async def _client(db, telegram_id: int = 111) -> httpx.AsyncClient:
    await db.get_or_create_user(telegram_id=telegram_id, username="tester")
    code = await db.issue_oauth_link_code(telegram_id, ttl_seconds=600, digits=8)
    client = httpx.AsyncClient(transport=httpx.ASGITransport(app=api_v1.build_app()), base_url="http://test")
    resp = await client.post("/auth/link", json={"code": code})
    client.headers["Authorization"] = f"Bearer {resp.json()['token']}"
    return client


def test_cardio_rows_become_cardio_sets_in_parse():
    headers, rows, _ = _read_table(CSV)
    mapping = _auto_detect(headers)
    stats: dict = {}
    workouts = _build_workout_groups(rows, mapping, stats=stats)
    entries = {e["name"]: e for e in workouts[0]["entries"]}
    assert entries["Treadmill"]["cardio"] == [[1680, 5200.0]]
    assert entries["Treadmill"]["sets"] == []
    assert entries["Jump Rope"]["cardio"] == [[300, None]]
    assert entries["Cycling"]["cardio"] == [[3600, 20000.0]]
    assert "Plank" not in entries and "Rowing Machine" not in entries
    assert set(stats["skipped"]) == {"duration_only", "cardio"}
    assert stats["skipped"]["cardio"]["examples"] == ["Rowing Machine"]


def test_strong_distance_follows_account_unit():
    csv = (
        "Date,Workout Name,Duration,Exercise Name,Set Order,Weight,Reps,Distance,Seconds,Notes,Workout Notes,RPE\n"
        "2026-09-01 18:00:00,Run,30m,Running (Treadmill),1,0,0,3,1800,,,\n"
    )
    headers, rows, _ = _read_table(csv)
    mapping = _auto_detect(headers)
    kg = _build_workout_groups(rows, mapping, stats={})
    lb = _build_workout_groups(rows, mapping, stats={}, account_unit="lb")
    assert kg[0]["entries"][0]["cardio"] == [[1800, 3000.0]]
    assert lb[0]["entries"][0]["cardio"] == [[1800, 4828.0]]


async def test_import_writes_cardio_sets_into_cardio_exercises(fresh_db):
    db = fresh_db
    client = await _client(db)
    preview = (await client.post("/import/csv/preview", json={"csv": CSV})).json()
    reasons = {item["reason"] for item in preview["skipped"]}
    assert reasons == {"duration_only", "cardio"}
    resp = await client.post("/import/csv", json={"csv": CSV})
    assert resp.status_code in (200, 201), resp.text

    cur = await db.conn().execute(
        "SELECT e.display_name, e.original_name, e.measure, s.weight, s.reps, s.duration_sec, s.distance_m "
        "FROM sets s JOIN exercises e ON e.id = s.exercise_id ORDER BY s.id"
    )
    rows = {r["display_name"]: dict(r) for r in await cur.fetchall()}
    treadmill = rows["Treadmill"]
    assert treadmill["original_name"] == "Бег на дорожке"
    assert treadmill["measure"] == "cardio"
    assert (treadmill["weight"], treadmill["reps"], treadmill["duration_sec"], treadmill["distance_m"]) == (
        0, 0, 1680, 5200,
    )
    assert rows["Jump Rope"]["measure"] == "cardio" and rows["Jump Rope"]["duration_sec"] == 300
    # Своё кардио без шаблона — новое упражнение, но тоже кардио.
    assert rows["Cycling"]["measure"] == "cardio" and rows["Cycling"]["distance_m"] == 20000
    assert rows["Bench Press (Barbell)"]["measure"] is None
    assert rows["Bench Press (Barbell)"]["duration_sec"] is None

    # Тот же файл ещё раз — дубль той же сессии, второй раз не пишется.
    again = (await client.post("/import/csv/preview", json={"csv": CSV})).json()
    assert again["workouts"][0]["duplicate"] is True
    await client.aclose()
