"""Lyfta: кардио «только время» и длинные стандартные имена.

Фикстура `lyfta_cardio_export.csv` — обрезок настоящего экспорта Lyfta
(декабрь 2026), на котором предпросмотр приложения показывал «5 timed
exercises — no weight or reps to log» и «2 lines I couldn't read: exercise
name is longer than 60 characters»:

- «Walking on Treadmill» и «Run on Treadmill» — только Time («05:55» —
  минуты и секунды), без дистанции: это кардио, а не подход на время;
- «Run» — дистанция 50 (км у аккаунта в кг) и Time «00:05»;
- «Lying Glute Stretch» — только Time, растяжка: по-прежнему duration_only;
- «Cable Standing Reverse Grip One Arm Overhead Tricep Extension» — 61 символ,
  стандартное имя Lyfta: ложится как есть.
"""

from pathlib import Path

import httpx
import pytest

import ai_trainer
import api_v1
import seed_data
from handlers import csv_import
from handlers.csv_import import _auto_detect, _build_workout_groups, _read_table
from seed_data import is_cardio_name

FIXTURE = (Path(__file__).parent / "lyfta_cardio_export.csv").read_text(encoding="utf-8")
LONG_NAME = "Cable Standing Reverse Grip One Arm Overhead Tricep Extension"


def _groups(text: str, stats: dict) -> list[dict]:
    headers, rows, has_header = _read_table(text)
    stats.setdefault("source", csv_import._file_source(headers, has_header))
    return _build_workout_groups(rows, _auto_detect(headers), first_line=2, stats=stats)


def test_time_only_cardio_rows_become_cardio_sets():
    stats: dict = {}
    workouts = _groups(FIXTURE, stats)
    midday = next(w for w in workouts if w["title"] == "Midday workout")
    entries = {e["name"]: e for e in midday["entries"]}
    assert entries["Walking on Treadmill"]["cardio"] == [[355, None], [355, None]]
    assert entries["Run on Treadmill"]["cardio"] == [[3055, None], [3055, None]]
    # Distance без единицы в заголовке — в единице аккаунта (км у кг).
    assert entries["Run"]["cardio"] == [[5, 50000.0], [5, 50000.0]]
    for name in ("Walking on Treadmill", "Run on Treadmill", "Run"):
        assert entries[name]["sets"] == []
    assert "Lying Glute Stretch" not in entries
    assert set(stats["skipped"]) == {"duration_only"}
    assert stats["skipped"]["duration_only"]["examples"] == ["Lying Glute Stretch"]


def test_long_lyfta_name_is_kept_whole():
    assert len(LONG_NAME) > 60
    stats: dict = {}
    workouts = _groups(FIXTURE, stats)
    (entry,) = [e for w in workouts for e in w["entries"] if e["name"] == LONG_NAME]
    assert entry["sets"] == [[5.0, 5, None], [5.0, 5, None]]
    assert "bad_line" not in stats["skipped"]


@pytest.mark.parametrize("name", [
    "Walking on Treadmill", "Run on Treadmill", "Run", "Running", "Jogging", "Rowing",
    "Rowing Machine", "Row Machine", "Row Ergometer", "Stationary Bike", "Cycling", "Elliptical",
    "Jump Rope", "Skipping", "Stair Climber", "Stepper", "Swimming", "Hike",
    "Бег", "Ходьба на дорожке", "Велосипед", "Эллипс", "Гребля", "Скакалка",
])
def test_cardio_names(name):
    assert is_cardio_name(name)


@pytest.mark.parametrize("name", [
    "Barbell Row", "Upright Row", "Cable Row", "Lever Seated Row", "Bent Over Row",
    "Lying Glute Stretch", "Front Plank", "Farmers Walk", "Walking Lunge", "Dead Hang",
    "Скручивания", "Выпады с ходьбой",
])
def test_not_cardio_names(name):
    assert not is_cardio_name(name)


def test_weighted_time_only_row_with_cardio_word_is_not_cardio():
    """«Farmer's Walk 40 кг × 60 с» и прочее «с весом на время» — не кардио:
    вес потерялся бы. Остаётся пропуском duration_only."""
    text = (
        "Title,Date,Duration,Exercise,Superset id,Weight,Reps,Distance,Time,Set Type\n"
        "A,2026-12-07 13:33:12,00:10:00,Weighted Walk,,40.000,,,01:00,NORMAL_SET\n"
        "A,2026-12-07 13:33:12,00:10:00,Bench Press,,100.000,5,,,NORMAL_SET\n"
    )
    stats: dict = {}
    workouts = _groups(text, stats)
    assert [e["name"] for e in workouts[0]["entries"]] == ["Bench Press"]
    assert stats["skipped"]["duration_only"]["count"] == 1


def test_run_on_treadmill_maps_to_treadmill_template_only_in_lyfta_file():
    assert seed_data.import_catalog_identity("Run on Treadmill", "lyfta") == "Бег на дорожке"
    assert seed_data.import_catalog_identity("Run on Treadmill") is None
    # Ходьба по дорожке — не «Ходьба в гору»: шаблона нет, своё кардио.
    assert seed_data.import_catalog_identity("Walking on Treadmill", "lyfta") is None


# ---------- сквозной импорт через REST ----------


async def _client(db, telegram_id=111):
    await db.get_or_create_user(telegram_id=telegram_id, username="t")
    code = await db.issue_oauth_link_code(telegram_id, ttl_seconds=600, digits=8)
    client = httpx.AsyncClient(transport=httpx.ASGITransport(app=api_v1.build_app()), base_url="http://test")
    resp = await client.post("/auth/link", json={"code": code})
    assert resp.status_code == 200, resp.text
    client.headers["Authorization"] = f"Bearer {resp.json()['token']}"
    return client


async def test_lyfta_cardio_and_long_name_import_end_to_end(fresh_db, monkeypatch):
    db = fresh_db
    monkeypatch.setattr(ai_trainer, "is_configured", lambda: False)
    csv_import._MODEL_MATCH_CACHE.clear()
    client = await _client(db)

    preview = (await client.post("/import/csv/preview", json={"csv": FIXTURE})).json()
    assert preview["source"] == "lyfta"
    assert {s["reason"]: s["count"] for s in preview["skipped"]} == {"duration_only": 1}
    assert preview["workout_count"] == 2
    # 6 кардио + 6 силовых в обед, 5 силовых вечером.
    assert preview["set_count"] == 17
    midday = next(w for w in preview["workouts"] if w["title"] == "Midday workout")
    shown = {e["name"]: e["sets"] for e in midday["entries"]}
    assert shown["Walking on Treadmill"] == shown["Run on Treadmill"] == shown["Run"] == 2
    assert shown[LONG_NAME] == 2

    resp = await client.post("/import/csv", json={"csv": FIXTURE})
    assert resp.status_code == 200, resp.text
    assert resp.json()["sets_imported"] == 17

    cur = await db.conn().execute(
        "SELECT e.display_name, e.original_name, e.measure, s.duration_sec, s.distance_m "
        "FROM sets s JOIN exercises e ON e.id = s.exercise_id WHERE s.duration_sec IS NOT NULL"
    )
    cardio = {}
    for r in await cur.fetchall():
        cardio.setdefault(r["display_name"], []).append(
            (r["original_name"], r["measure"], r["duration_sec"], r["distance_m"])
        )
    assert cardio == {
        "Walking on Treadmill": [("Walking on Treadmill", "cardio", 355, None)] * 2,
        "Run on Treadmill": [("Бег на дорожке", "cardio", 3055, None)] * 2,
        "Run": [("Run", "cardio", 5, 50000)] * 2,
    }
    long_ex = await db.find_exercise_by_name(111, LONG_NAME)
    assert long_ex is not None and long_ex["display_name"] == LONG_NAME

    # Тот же файл ещё раз — длинное имя находит то же упражнение, сессии — дубли.
    again = (await client.post("/import/csv/preview", json={"csv": FIXTURE})).json()
    assert again["all_duplicates"] is True
    assert {e["name"]: e["status"] for e in again["exercises"]}[LONG_NAME] == "existing"
    await client.aclose()
