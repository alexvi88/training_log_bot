"""«🎯 Цель» после долгой паузы в упражнении (владелец, макеты 13: «если 20+
дней не делал — просто в строке цель: давно не делал, так что полегче»).

С analytics.LAYOFF_DAYS дней с прошлой сессии цель — без прибавки, на ~90 %
веса прошлого раза и с теми же повторами, а строка говорит почему. Пауза —
между идущей тренировкой и прошлой сессией, а не до часов сервера. Разгрузка
программы главнее. Бот и /v1 берут строку из одного места —
`progression_data.hint`.
"""

import datetime as dt

import httpx
import pytest

import analytics
import api_v1
import db
import i18n
import progression_data
from handlers.workout import _logging_hint

LAST = [(100.0, 8, None), (100.0, 8, None)]


def test_layoff_days_counts_calendar_days_between_workouts():
    assert progression_data.layoff_days(
        "2026-03-01T10:00:00", workout_started_at="2026-03-21T09:00:00"
    ) == 20
    # Пояс атлета: 23:30 UTC у UTC+3 — уже следующий день.
    assert progression_data.layoff_days(
        "2026-03-01T23:30:00", offset_hours=3, workout_started_at="2026-03-21T09:00:00"
    ) == 19
    assert progression_data.layoff_days("2026-03-01T10:00:00", dt.date(2026, 3, 11)) == 10
    assert progression_data.layoff_days(None, dt.date(2026, 3, 11)) is None
    assert progression_data.layoff_days("not a date", dt.date(2026, 3, 11)) is None


def test_hint_goes_lighter_from_the_threshold():
    before = progression_data.hint(
        LAST, [], unit="kg", formula="epley", layoff_days=analytics.LAYOFF_DAYS - 1
    )
    assert before["is_layoff"] is False
    assert (before["target_weight"], before["target_reps"]) == (100.0, 9)

    after = progression_data.hint(
        LAST, [], unit="kg", formula="epley", layoff_days=analytics.LAYOFF_DAYS
    )
    assert after["is_layoff"] is True
    assert after["target_weight"] == 90.0 and after["target_reps"] == 8
    assert after["text"] == "🎯 Цель: 90×8 — давно не делал, так что полегче"


def test_hint_in_english_and_when_achieved():
    with i18n.use_lang("en"):
        data = progression_data.hint(LAST, [], unit="kg", formula="epley", layoff_days=40)
    assert data["text"] == "🎯 Goal: 90×8 — it's been a while, so go lighter"
    done = progression_data.hint(LAST, [(90.0, 8)], unit="kg", formula="epley", layoff_days=40)
    assert done["achieved"] is True
    assert done["text"].startswith("✅ Цель выполнена")
    assert "давно" not in done["text"]


def test_deload_week_wins_over_layoff():
    data = progression_data.hint(
        LAST, [], unit="kg", formula="epley", is_deload=True, layoff_days=40
    )
    assert data["is_deload"] is True and data["is_layoff"] is False
    assert "Неделя разгрузки" in data["text"]


def test_bodyweight_keeps_last_reps_after_layoff():
    data = progression_data.hint(
        [(0.0, 12, None)], [], unit="kg", formula="epley", kind="bodyweight", layoff_days=30
    )
    assert data["is_layoff"] is True and data["target_reps"] == 12
    assert "давно не делал" in data["text"]


def test_bot_line_says_why():
    text = _logging_hint(LAST, False, show_instruction=False, layoff_days=25)
    assert "🎯 Цель: 90×8 — давно не делал, так что полегче" in text
    assert "давно" not in _logging_hint(LAST, False, show_instruction=False, layoff_days=5)


# ---------- /v1: пауза до идущей тренировки ----------

@pytest.fixture
def client_factory():
    def _make():
        return httpx.AsyncClient(
            transport=httpx.ASGITransport(app=api_v1.build_app()), base_url="http://test"
        )
    return _make


async def _client(fresh_db, client_factory, lang="ru"):
    await fresh_db.get_or_create_user(telegram_id=111, username="tester", language_code=lang)
    code = await fresh_db.issue_oauth_link_code(111, ttl_seconds=600, digits=8)
    client = client_factory()
    token = (await client.post("/auth/link", json={"code": code})).json()["token"]
    client.headers["Authorization"] = f"Bearer {token}"
    return client


async def _setup(past_day: str, today_day: str):
    group_id = await db.create_muscle_group(111, "Грудь")
    ex_id = await db.create_exercise(111, "Жим лёжа", group_id)
    past = await db.create_finished_workout(
        111, started_at=f"{past_day}T10:00:00", finished_at=f"{past_day}T11:00:00"
    )
    block = await db.create_block(past, "single")
    await db.add_block_exercise(block, ex_id, 0)
    for _ in range(2):
        await db.add_set(block, ex_id, round_index=1, order_in_round=0, weight=100.0, reps=8)
    workout_id = await db.create_workout(111, started_at=f"{today_day}T10:00:00")
    return ex_id, workout_id


async def _hint(client, workout_id, ex_id):
    resp = await client.get(f"/workouts/{workout_id}/exercises/{ex_id}/next-target")
    assert resp.status_code == 200, resp.text
    return resp.json()["hint"]


@pytest.mark.asyncio
async def test_api_lighter_after_three_weeks(fresh_db, client_factory):
    client = await _client(fresh_db, client_factory)
    ex_id, workout_id = await _setup("2026-02-01", "2026-02-25")
    hint = await _hint(client, workout_id, ex_id)
    assert hint["is_layoff"] is True
    assert hint["target_weight"] == 90.0 and hint["target_reps"] == 8
    assert "давно не делал" in hint["text"]


@pytest.mark.asyncio
async def test_api_regular_goal_within_the_window(fresh_db, client_factory):
    client = await _client(fresh_db, client_factory, lang="en")
    ex_id, workout_id = await _setup("2026-02-01", "2026-02-08")
    hint = await _hint(client, workout_id, ex_id)
    assert hint["is_layoff"] is False and hint["target_reps"] == 9
    assert "while" not in hint["text"]


def test_layoff_target_lands_on_a_plate_step_even_on_an_odd_stack():
    """Тренажёр со стеком 141: история даёт «шаг» вроде 1.2, и 90% выходило
    127.2 — случайное число на экране (владелец). Облегчённая цель — ровным
    шагом 2.5 кг."""
    last = [(141.0, 10, None), (141.0, 9, None)]
    hint = progression_data.hint(
        last, [], unit="kg", formula="epley", layoff_days=analytics.LAYOFF_DAYS, inferred_step=1.2,
    )
    assert hint["is_layoff"] is True
    assert hint["target_weight"] == 127.5
    assert analytics.deload_suggestion(
        analytics.ProgressionSuggestion("progress", 141.0, 10, from_weight=141.0, from_reps=10),
        unit="lb", inferred_step=1.2,
    ).target_weight == 125.0
