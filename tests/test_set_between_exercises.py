"""Подход, набранный посреди тренировки, когда упражнение не открыто.

Живой прогон: после «✅ Завершить упражнение» и на экране «📋 План на сегодня»
дня программы «60 8» получало «Похоже на подход. Сначала начни тренировку» —
посреди идущей тренировки. Причина: у состояния `WorkoutFlow.idle` (экран между
упражнениями) не было своего текстового обработчика, и подход проваливался в
fallback, который про живую тренировку не спрашивал. Теперь подход ждёт выбора
упражнения тем же путём, что в подборе («Запишу 60×8 — в какое упражнение?»), и
ложится в то упражнение, которое человек открыл следующим.
"""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from aiogram.enums import ContentType
from aiogram.fsm.context import FSMContext
from aiogram.fsm.storage.base import StorageKey
from aiogram.fsm.storage.memory import MemoryStorage

from fsm import WorkoutFlow
from handlers import fallback, workout

pytestmark = pytest.mark.asyncio


def _bot():
    bot = MagicMock()
    bot.delete_message = AsyncMock()
    bot.send_message = AsyncMock(
        return_value=SimpleNamespace(message_id=999, chat=SimpleNamespace(id=1))
    )
    bot.send_media_group = AsyncMock(return_value=[])
    bot.send_photo = AsyncMock(return_value=SimpleNamespace(message_id=710))
    bot.edit_message_text = AsyncMock()
    return bot


def _callback(user_id: int, data: str):
    callback = MagicMock()
    callback.from_user = SimpleNamespace(id=user_id, username="t", language_code=None)
    callback.bot = _bot()
    callback.data = data
    callback.answer = AsyncMock()
    return callback


def _message(user_id: int, text: str):
    message = MagicMock()
    message.from_user = SimpleNamespace(id=user_id, username="t", language_code=None)
    message.bot = _bot()
    message.text = text
    message.content_type = ContentType.TEXT
    message.chat = SimpleNamespace(id=user_id, type="private")
    message.message_id = 500
    message.delete = AsyncMock()
    message.reply = AsyncMock(
        return_value=SimpleNamespace(chat=SimpleNamespace(id=user_id), message_id=501)
    )
    message.answer = AsyncMock(
        return_value=SimpleNamespace(chat=SimpleNamespace(id=user_id), message_id=502)
    )
    return message


async def _state(user_id: int, **data) -> FSMContext:
    state = FSMContext(
        storage=MemoryStorage(), key=StorageKey(bot_id=1, chat_id=user_id, user_id=user_id)
    )
    await state.update_data(live_chat_id=user_id, live_message_id=1, **data)
    return state


async def _sets_of(db, exercise_id: int) -> list[tuple[float, int]]:
    cur = await db.conn().execute(
        "SELECT weight, reps FROM sets WHERE exercise_id = ? ORDER BY id", (exercise_id,)
    )
    return [(r["weight"], r["reps"]) for r in await cur.fetchall()]


async def test_set_after_finishing_an_exercise_waits_for_the_next_one(fresh_db, user_id):
    """Сценарий из прогона целиком: закончил жим, написал «60 8», выбрал
    следующее упражнение — подход лёг в него, а не в никуда и не в жим."""
    db = fresh_db
    group_id = await db.create_muscle_group(user_id, "Грудь")
    bench = await db.create_exercise(user_id, "Жим лёжа", group_id)
    triceps = await db.create_exercise(user_id, "Французский жим", group_id)
    workout_id = await db.create_workout(user_id)
    block_id = await db.create_block(workout_id, "single")
    await db.add_block_exercise(block_id, bench, 0)
    await db.add_set(block_id, bench, 1, 0, 60, 10)

    state = await _state(
        user_id, workout_id=workout_id, open_exercises=[bench], open_blocks={bench: block_id},
        active_exercise_id=bench,
    )
    await state.set_state(WorkoutFlow.logging_set)
    await workout.live_finish_exercise(_callback(user_id, "live:finish_exercise"), state)
    assert await state.get_state() == WorkoutFlow.idle.state

    message = _message(user_id, "60 8")
    await workout.idle_set_input(message, state)

    hint = message.reply.await_args.args[0]
    assert hint == "Запишу 60×8 — в какое упражнение?"
    assert "начни тренировку" not in hint.lower()
    assert (await state.get_data())["pending_set_input"] == "60 8"

    await workout.live_pick_suggested(_callback(user_id, f"live:suggest:{triceps}"), state)

    assert await _sets_of(db, triceps) == [(60, 8)]
    assert await _sets_of(db, bench) == [(60, 10)]
    assert (await state.get_data()).get("pending_set_input") is None


async def test_set_on_the_program_plan_screen_goes_into_the_picked_exercise(fresh_db, user_id):
    """«📋 План на сегодня / С чего начнёшь?» — тот же idle: подход ждёт, пока
    человек выберет упражнение из плана, и ложится в него."""
    db = fresh_db
    group_id = await db.create_muscle_group(user_id, "Ноги")
    bridge = await db.create_exercise(user_id, "Ягодичный мостик", group_id)
    rdl = await db.create_exercise(user_id, "Румынская тяга", group_id)
    workout_id = await db.create_workout(user_id)
    planned = [
        {"exercise_ids": [bridge], "targets": {}},
        {"exercise_ids": [rdl], "targets": {}},
    ]
    state = await _state(
        user_id, workout_id=workout_id, open_exercises=[], open_blocks={},
        active_exercise_id=None, planned_blocks=planned,
    )
    await state.set_state(WorkoutFlow.idle)

    message = _message(user_id, "40 12")
    await workout.idle_set_input(message, state)
    assert message.reply.await_args.args[0] == "Запишу 40×12 — в какое упражнение?"

    # Начал не с первого по плану — со второго.
    await workout.live_plan_pick(_callback(user_id, "live:plan:pick:1"), state)

    assert await _sets_of(db, rdl) == [(40, 12)]
    assert await _sets_of(db, bridge) == []


async def test_set_then_next_planned_button_logs_into_it(fresh_db, user_id):
    db = fresh_db
    group_id = await db.create_muscle_group(user_id, "Ноги")
    bridge = await db.create_exercise(user_id, "Ягодичный мостик", group_id)
    workout_id = await db.create_workout(user_id)
    state = await _state(
        user_id, workout_id=workout_id, open_exercises=[], open_blocks={},
        active_exercise_id=None, planned_blocks=[{"exercise_ids": [bridge], "targets": {}}],
    )
    await state.set_state(WorkoutFlow.idle)

    await workout.idle_set_input(_message(user_id, "40 12"), state)
    await workout.live_next_planned(_callback(user_id, "live:next_planned"), state)

    assert await _sets_of(db, bridge) == [(40, 12)]


async def test_finishing_the_workout_drops_a_set_still_waiting(fresh_db, user_id, monkeypatch):
    monkeypatch.setattr(workout.ui, "safe_edit", AsyncMock())
    db = fresh_db
    group_id = await db.create_muscle_group(user_id, "Грудь")
    bench = await db.create_exercise(user_id, "Жим лёжа", group_id)
    workout_id = await db.create_workout(user_id)
    block_id = await db.create_block(workout_id, "single")
    await db.add_block_exercise(block_id, bench, 0)
    await db.add_set(block_id, bench, 1, 0, 60, 10)
    state = await _state(
        user_id, workout_id=workout_id, open_exercises=[], open_blocks={},
        active_exercise_id=None, pending_set_input="60 8",
    )
    await state.set_state(WorkoutFlow.idle)

    await workout.live_finish_workout(_callback(user_id, "live:finish_workout"), state)

    assert (await state.get_data()).get("pending_set_input") is None


async def test_set_while_the_workout_screen_was_left_brings_it_back(fresh_db, user_id):
    """Ушёл с экрана тренировки (меню, настройки), тренировка в базе жива, а
    упражнения не открыто: fallback возвращает экран и паркует подход, а не
    шлёт начинать тренировку."""
    db = fresh_db
    group_id = await db.create_muscle_group(user_id, "Грудь")
    bench = await db.create_exercise(user_id, "Жим лёжа", group_id)
    workout_id = await db.create_workout(user_id)
    state = await _state(user_id)

    message = _message(user_id, "60 8")
    await fallback.unhandled_text(message, state)

    assert await state.get_state() == WorkoutFlow.idle.state
    data = await state.get_data()
    assert data["workout_id"] == workout_id
    assert data["pending_set_input"] == "60 8"
    assert message.reply.await_args.args[0] == "Запишу 60×8 — в какое упражнение?"
    assert "reply_markup" not in message.reply.await_args.kwargs

    await workout.live_pick_suggested(_callback(user_id, f"live:suggest:{bench}"), state)
    assert await _sets_of(db, bench) == [(60, 8)]


async def test_set_while_an_exercise_was_open_is_not_logged_by_guess(fresh_db, user_id):
    """Упражнение было открыто, но состояние потеряно: какое из них активно,
    известно лишь по догадке из базы. Экран возвращаем, подход не пишем — просим
    повторить его там, где упражнение видно."""
    db = fresh_db
    group_id = await db.create_muscle_group(user_id, "Грудь")
    bench = await db.create_exercise(user_id, "Жим лёжа", group_id)
    workout_id = await db.create_workout(user_id)
    block_id = await db.create_block(workout_id, "single")
    await db.add_block_exercise(block_id, bench, 0)
    await db.add_set(block_id, bench, 1, 0, 60, 10)
    state = await _state(user_id)

    message = _message(user_id, "60 8")
    await fallback.unhandled_text(message, state)

    assert await state.get_state() == WorkoutFlow.logging_set.state
    assert (await state.get_data())["workout_id"] == workout_id
    reply = message.reply.await_args.args[0]
    assert reply.startswith("Тренировка идёт")
    assert "начни тренировку" not in reply.lower()
    assert await _sets_of(db, bench) == [(60, 10)]


async def test_without_a_workout_the_set_still_points_at_starting_one(fresh_db, user_id):
    """Обратная сторона: тренировки нет — прежний ответ с кнопкой старта."""
    message = _message(user_id, "60 8")
    state = await _state(user_id)
    await fallback.unhandled_text(message, state)
    kb = message.reply.await_args.kwargs["reply_markup"]
    assert kb.inline_keyboard[0][0].callback_data == "menu:start_workout"
