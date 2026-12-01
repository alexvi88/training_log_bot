"""Импорт экспорта Lyfta — без ручного маппинга, рядом с Hevy и Strong.

Фикстура `lyfta_export.csv` — настоящий экспорт с телефона (декабрь 2026):
«Title, Date, Duration, Exercise, Superset id, Weight, Reps, Distance, Time,
Set Type», дата «2026-11-30 22:55:56», длительность «00:03:31», вес
«50.000», тип подхода NORMAL_SET. Есть и строки, на которых Lyfta пишет
пустоту: вес 0.000 без повторов (подход не заполнен) и 0.000 × 8 (вес не
внесён) — они не теряются молча, а уходят в `skipped` с причиной.
"""

import datetime as dt
import json
from pathlib import Path

import httpx
import pytest

import ai_trainer
import api_v1
import seed_data
from handlers import csv_import
from handlers.csv_import import (
    _auto_detect,
    _build_workout_groups,
    _file_source,
    _parse_duration,
    _read_table,
)

FIXTURE = (Path(__file__).parent / "lyfta_export.csv").read_text(encoding="utf-8")
LYFTA_HEADER = "Title,Date,Duration,Exercise,Superset id,Weight,Reps,Distance,Time,Set Type"


def _groups(text: str, stats: dict | None = None) -> list[dict]:
    headers, rows, has_header = _read_table(text)
    return _build_workout_groups(rows, _auto_detect(headers), first_line=2 if has_header else 1, stats=stats)


# ---------- разбор ----------


@pytest.mark.parametrize("text, seconds", [
    ("00:03:31", 211), ("01:05:00", 3900), ("03:31", 211), ("1h 5m", 3900), ("45m", 2700), ("3600", 3600),
])
def test_duration_formats(text, seconds):
    assert _parse_duration(text) == dt.timedelta(seconds=seconds)


@pytest.mark.parametrize("text", ["", "00:00:00", "12:75", "abc"])
def test_duration_nonsense_or_zero_is_none(text):
    assert _parse_duration(text) is None


def test_lyfta_columns_auto_detect_and_source():
    headers, _rows, has_header = _read_table(FIXTURE)
    mapping = _auto_detect(headers)
    assert {"date", "exercise", "weight", "reps"} <= mapping.keys()
    assert mapping["title"] == headers.index("Title")
    assert mapping["workout_duration"] == headers.index("Duration")
    assert mapping["superset"] == headers.index("Superset id")
    assert mapping["set_type"] == headers.index("Set Type")
    assert mapping["seconds"] == headers.index("Time")
    assert _file_source(headers, has_header) == "lyfta"


def test_time_column_outside_lyfta_is_not_seconds():
    """«Time» в чужой таблице — скорее время суток: секундами подхода он
    читается только в файле Lyfta."""
    headers, _rows, has_header = _read_table("Date,Time,Exercise,Weight,Reps\n2026-11-01,18:30,Bench,100,5\n")
    assert "seconds" not in _auto_detect(headers)
    assert _file_source(headers, has_header) == "other"


def test_hevy_and_strong_are_not_taken_for_lyfta():
    hevy = "title,start_time,end_time,exercise_title,superset_id,set_index,set_type,weight_kg,reps"
    strong = "Date,Workout Name,Duration,Exercise Name,Set Order,Weight,Reps,Distance,Seconds,Notes"
    assert _file_source(hevy.split(","), True) == "hevy"
    assert _file_source(strong.split(","), True) == "strong"


def test_fixture_splits_into_sessions_with_end_times_and_reports_empty_rows():
    stats: dict = {}
    workouts = _groups(FIXTURE, stats)

    # 28 ноября в файле — только пустые подходы: тренировки из него не выходит.
    assert [(w["date"], w["title"]) for w in workouts] == [
        ("2026-11-30", "Evening workout"),
        ("2026-11-01", "Chest & Shoulders Workout (1 hr)"),
        ("2026-09-30", "Night workout"),
        ("2026-09-29", "Morning workout"),
        ("2026-09-28", "Midday workout"),
    ]
    evening = workouts[0]
    assert evening["started_at"] == "2026-11-30T22:55:56"
    assert evening["finished_at"] == "2026-11-30T22:59:27"  # + 00:03:31
    assert workouts[3]["finished_at"] == "2026-09-29T11:15:44"  # + 00:29:05
    # Длительность 00:00:00 — конец равен началу, а не пропадает.
    assert workouts[2]["finished_at"] == workouts[2]["started_at"]
    bench = next(e for e in evening["entries"] if e["name"] == "Bench Press")
    assert bench["sets"] == [[120.0, 8, None], [120.0, 8, None]]
    # Вес 0 без повторов — пустой подход: шесть строк названы, а не потеряны.
    assert stats["skipped"]["unparsed"]["count"] == 6
    assert stats.get("rows_skipped_warmup", 0) == 0


def test_set_types_warmup_skipped_drop_and_failure_kept_timed_set_named():
    text = (
        LYFTA_HEADER + "\n"
        "Push,2026-11-02 18:00:00,00:40:00,Bench Press,,60.000,10,,,WARMUP_SET\n"
        "Push,2026-11-02 18:00:00,00:40:00,Bench Press,,100.000,5,,,NORMAL_SET\n"
        "Push,2026-11-02 18:00:00,00:40:00,Bench Press,,80.000,8,,,DROP_SET\n"
        "Push,2026-11-02 18:00:00,00:40:00,Bench Press,,100.000,3,,,FAILURE_SET\n"
        "Push,2026-11-02 18:00:00,00:40:00,Front Plank,,0.000,,,00:01:00,NORMAL_SET\n"
        "Push,2026-11-02 18:00:00,00:40:00,Cable Seated Row,1,50.000,10,,,NORMAL_SET\n"
        "Push,2026-11-02 18:00:00,00:40:00,Cable Pushdown,1,25.000,12,,,NORMAL_SET\n"
    )
    stats: dict = {}
    (workout,) = _groups(text, stats)
    bench = next(e for e in workout["entries"] if e["name"] == "Bench Press")
    assert bench["sets"] == [[100.0, 5, None], [80.0, 8, None], [100.0, 3, None]]
    assert stats["skipped"]["warmup"]["count"] == 1
    assert stats["skipped"]["duration_only"] == {"count": 1, "examples": ["Front Plank"]}
    assert workout["finished_at"] == "2026-11-02T18:40:00"
    supersets = {e["name"]: e.get("superset") for e in workout["entries"]}
    assert supersets["Cable Seated Row"] == supersets["Cable Pushdown"] == "1"


# ---------- названия упражнений ----------


def test_every_lyfta_alias_points_to_a_catalog_template():
    identities = {name for _group, name in seed_data.EXERCISE_TEMPLATES}
    missing = sorted(t for t in seed_data.LYFTA_CATALOG_ALIASES.values() if t not in identities)
    assert missing == []
    assert len(seed_data.LYFTA_CATALOG_ALIASES) >= 100


def test_lyfta_alias_folding():
    assert seed_data.lyfta_catalog_identity("  bench press ") == "Жим штанги лёжа"
    assert seed_data.lyfta_catalog_identity("Pull-up") == "Подтягивания"
    assert seed_data.lyfta_catalog_identity("Dumbbell One Arm Bent-over Row") == "Тяга гантели в наклоне"
    assert seed_data.lyfta_catalog_identity("Squat") is None
    # Общая точка резолвера: Hevy всегда, Lyfta — только у файла Lyfta. В своей
    # таблице атлета короткое «Bench Press» — вопрос человеку (needs_choice).
    assert seed_data.import_catalog_identity("Bench Press (Barbell)") == "Жим штанги лёжа"
    assert seed_data.import_catalog_identity("Lever Leg Extension", "lyfta") == "Разгибание ног в тренажёре"
    assert seed_data.import_catalog_identity("Bench Press") is None
    assert seed_data.import_catalog_identity("Bench Press", "other") is None


# ---------- сквозной импорт через REST ----------


async def _client(db, telegram_id=111):
    await db.get_or_create_user(telegram_id=telegram_id, username="t")
    code = await db.issue_oauth_link_code(telegram_id, ttl_seconds=600, digits=8)
    client = httpx.AsyncClient(transport=httpx.ASGITransport(app=api_v1.build_app()), base_url="http://test")
    resp = await client.post("/auth/link", json={"code": code})
    assert resp.status_code == 200, resp.text
    client.headers["Authorization"] = f"Bearer {resp.json()['token']}"
    return client


@pytest.mark.asyncio
async def test_lyfta_export_imports_end_to_end_without_the_model(fresh_db, monkeypatch):
    """Файл Lyfta как есть: предпросмотр узнаёт источник и называет пропуски,
    импорт кладёт сессии и привязывает имена к каталогу словарём — модель не
    нужна (она выключена)."""
    db = fresh_db
    monkeypatch.setattr(ai_trainer, "is_configured", lambda: False)
    csv_import._MODEL_MATCH_CACHE.clear()
    client = await _client(db)

    preview = (await client.post("/import/csv/preview", json={"csv": FIXTURE})).json()
    assert preview["source"] == "lyfta"
    skipped = {s["reason"]: s["count"] for s in preview["skipped"]}
    # 6 пустых подходов и 12 подходов «0 × 8» у упражнений со снарядом.
    assert skipped == {"unparsed": 6, "no_weight": 12}

    resp = await client.post("/import/csv", json={"csv": FIXTURE})
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["workouts_imported"] == 5
    assert body["sets_imported"] == 5 + 3 + 2 + 3 + 1

    expected = {
        "Bench Press": "Жим штанги лёжа",
        "Incline Bench Press": "Жим штанги на наклонной скамье",
        "Dumbbell Incline Bench Press": "Жим гантелей на наклонной скамье",
        "Lever Leg Extension": "Разгибание ног в тренажёре",
    }
    for name, identity in expected.items():
        ex = await db.find_exercise_by_name(111, name)
        assert ex is not None, name
        assert ex["original_name"] == identity, name

    cur = await db.conn().execute(
        "SELECT source FROM import_batches WHERE user_id = 111"
    )
    assert [r[0] for r in await cur.fetchall()] == ["lyfta"]
    cur = await db.conn().execute(
        "SELECT props FROM analytics_events WHERE user_id = 111 AND event = 'import_done'"
    )
    (props,) = [json.loads(r[0]) for r in await cur.fetchall()]
    assert props["source"] == "lyfta"


# ---------- тот же файл через бота ----------


async def test_lyfta_file_goes_from_upload_straight_to_confirmation_in_the_bot(fresh_db, user_id, monkeypatch):
    """Бот: файл Lyfta без маппинга и без вопросов «куда это имя» — имена
    легли словарём Lyfta, источник в пачке — lyfta."""
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, MagicMock

    from aiogram.fsm.context import FSMContext
    from aiogram.fsm.storage.base import StorageKey
    from aiogram.fsm.storage.memory import MemoryStorage

    from fsm import ImportFlow

    monkeypatch.setattr(ai_trainer, "is_configured", lambda: False)
    message = MagicMock()
    message.document = SimpleNamespace(file_name="lyfta_export.csv")
    message.from_user = SimpleNamespace(id=user_id, username="tester", language_code=None)
    message.reply = AsyncMock()
    message.answer = AsyncMock()
    message.bot = MagicMock()
    message.bot.download = AsyncMock(return_value=SimpleNamespace(read=lambda: FIXTURE.encode()))
    state = FSMContext(storage=MemoryStorage(), key=StorageKey(bot_id=1, chat_id=user_id, user_id=user_id))

    await csv_import.import_file_received(message, state)

    assert message.reply.await_count == 0
    assert await state.get_state() == ImportFlow.confirming
    data = await state.get_data()
    assert data["imp_stats"]["source"] == "lyfta"
    assert data["imp_choices"] == {}
    templates = {n: d.get("template") for n, d in data["imp_decisions"].items()}
    assert templates["Bench Press"] == "Жим штанги лёжа"
    assert templates["Lever Leg Extension"] == "Разгибание ног в тренажёре"
    assert csv_import.detect_source(data["imp_stats"]) == "lyfta"
