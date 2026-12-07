"""Кардио в правке законченной тренировки (handlers/edit_workout.py): подход
виден как «5,2 км · 28 мин», а не «0×0»; время и дистанция правятся той же
строкой, что в живом трекере (parser.parse_cardio_line); в кардио-упражнение
добавляется кардио-подход — в том числе только временем, без дистанции.
И упражнение, заведённое во встроенной «Кардио», сразу кардио — в боте и в
POST /v1/exercises без `measure` (старые сборки)."""
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from aiogram.fsm.context import FSMContext
from aiogram.fsm.storage.base import StorageKey
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import CallbackQuery

import api_v1
import i18n
import seed_data
from fsm import EditWorkoutFlow
from handlers import edit_workout

pytestmark = pytest.mark.asyncio


def _callback(user_id: int, data: str = ""):
    message = MagicMock()
    message.delete = AsyncMock()
    message.edit_text = AsyncMock()
    message.answer = AsyncMock(return_value=SimpleNamespace(message_id=1))
    callback = MagicMock(spec=CallbackQuery)
    callback.from_user = SimpleNamespace(id=user_id, username="tester", language_code=None)
    callback.message = message
    callback.data = data
    callback.answer = AsyncMock()
    return callback


def _message(user_id: int, text: str):
    msg = MagicMock()
    msg.from_user = SimpleNamespace(id=user_id, username="tester", language_code=None)
    msg.text = text
    msg.chat = SimpleNamespace(id=user_id)
    msg.message_id = 500
    msg.reply = AsyncMock(return_value=SimpleNamespace(chat=SimpleNamespace(id=user_id), message_id=501))
    msg.answer = AsyncMock(return_value=SimpleNamespace(message_id=1))
    msg.delete = AsyncMock()
    return msg


async def _state(user_id: int, workout_id: int) -> FSMContext:
    state = FSMContext(storage=MemoryStorage(), key=StorageKey(bot_id=1, chat_id=user_id, user_id=user_id))
    await state.set_state(EditWorkoutFlow.viewing)
    await state.update_data(edit_workout_id=workout_id)
    return state


async def _finished_with_cardio(db, user_id: int, sets):
    workout_id = await db.create_finished_workout(
        user_id, started_at="2026-01-05T10:00:00", finished_at="2026-01-05T10:30:00"
    )
    ex_id = await db.create_exercise(user_id, "Бег", None, measure=seed_data.MEASURE_CARDIO)
    block_id = await db.create_block(workout_id, "single")
    await db.add_block_exercise(block_id, ex_id, 0)
    set_ids = []
    for seconds, meters in sets:
        set_ids.append(
            await db.append_set(block_id, ex_id, 0, 0.0, 0, None, duration_sec=seconds, distance_m=meters)
        )
    return workout_id, ex_id, block_id, set_ids


def _shown(cb):
    """Последний экран из колбэка — правкой на месте или новым сообщением
    (ui.safe_edit выбирает сам)."""
    calls = cb.message.edit_text.call_args_list + cb.message.answer.call_args_list
    assert calls, "экран не показан"
    return calls[-1]


def _buttons(markup) -> list[str]:
    return [b.text for row in markup.inline_keyboard for b in row]


async def test_cardio_sets_show_time_and_distance_on_edit_screen(fresh_db, user_id):
    db = fresh_db
    workout_id, ex_id, block_id, [set_id, _] = await _finished_with_cardio(
        db, user_id, [(1680, 5200.0), (600, None)]
    )
    with i18n.use_lang("ru"):
        text, kb = await edit_workout._exercise_screen_payload(workout_id, block_id, ex_id)
    labels = _buttons(kb)
    assert "1 - 5,2 км · 28 мин" in labels
    # Только время — без дистанции и без «0×0».
    assert "2 - 10 мин" in labels
    assert not any("×" in label for label in labels)
    assert "5 км 28 мин" in text

    cb = _callback(user_id, f"editw:set:{set_id}")
    state = await _state(user_id, workout_id)
    await state.set_state(EditWorkoutFlow.viewing_exercise)
    with i18n.use_lang("ru"):
        await edit_workout.editw_pick_set(cb, state)
    shown = _shown(cb)
    assert "Бег: 5,2 км · 28 мин" in str(shown)
    assert "✏️ Изменить время и дистанцию" in _buttons(shown.kwargs["reply_markup"])


async def test_editing_cardio_set_takes_a_cardio_line(fresh_db, user_id):
    db = fresh_db
    workout_id, ex_id, block_id, [set_id] = await _finished_with_cardio(db, user_id, [(1680, 5200.0)])
    state = await _state(user_id, workout_id)
    await state.update_data(edit_block_id=block_id, edit_exercise_id=ex_id)
    prompt = _callback(user_id, f"editw:editset:{set_id}")
    with i18n.use_lang("ru"):
        await edit_workout.editw_editset_prompt(prompt, state)
    assert "5,2 км · 28 мин" in str(_shown(prompt))
    assert "5 км 28 мин" in str(_shown(prompt))

    with i18n.use_lang("ru"):
        await edit_workout.editw_editset_entered(_message(user_id, "6 км 31:30"), state)
    row = await db.get_set(set_id)
    assert (row["weight"], row["reps"], row["duration_sec"], row["distance_m"]) == (0, 0, 1890, 6000)

    # Только время: дистанция снимается, подход остаётся кардио.
    with i18n.use_lang("ru"):
        await edit_workout.editw_editset_entered(_message(user_id, "25"), state)
    row = await db.get_set(set_id)
    assert (row["duration_sec"], row["distance_m"]) == (1500, None)

    bad = _message(user_id, "быстро")
    with i18n.use_lang("ru"):
        await edit_workout.editw_editset_entered(bad, state)
    assert "Не понял время" in str(bad.reply.call_args)
    assert (await db.get_set(set_id))["duration_sec"] == 1500


async def test_adding_cardio_set_to_finished_workout(fresh_db, user_id):
    db = fresh_db
    workout_id, ex_id, block_id, _ = await _finished_with_cardio(db, user_id, [(1680, 5200.0)])
    state = await _state(user_id, workout_id)
    prompt = _callback(user_id, f"editw:addset:{block_id}:{ex_id}")
    with i18n.use_lang("ru"):
        await edit_workout.editw_addset_prompt(prompt, state)
    shown = str(_shown(prompt))
    assert "Уже записал: 5,2 км · 28 мин" in shown
    assert "напиши время" in shown

    with i18n.use_lang("ru"):
        await edit_workout.editw_addset_entered(_message(user_id, "1:05:00"), state)
    # Набранный прямо на экране упражнения подход — тоже кардио.
    with i18n.use_lang("ru"):
        await edit_workout.editw_typed_set(_message(user_id, "3 км 15 мин"), state)
    sets = await db.list_sets_for_workout_exercise(workout_id, ex_id)
    assert [(s["weight"], s["reps"], s["duration_sec"], s["distance_m"]) for s in sets] == [
        (0, 0, 1680, 5200), (0, 0, 3900, None), (0, 0, 900, 3000),
    ]
    bad = _message(user_id, "100 8")
    with i18n.use_lang("ru"):
        await edit_workout.editw_typed_set(bad, state)
    assert "Не понял время" in str(bad.reply.call_args)
    assert len(await db.list_sets_for_workout_exercise(workout_id, ex_id)) == 3


async def test_new_cardio_exercise_in_finished_workout_asks_for_time(fresh_db, user_id):
    db = fresh_db
    workout_id = await db.create_finished_workout(
        user_id, started_at="2026-01-05T10:00:00", finished_at="2026-01-05T10:30:00"
    )
    ex_id = await db.create_exercise(user_id, "Эллипс свой", None, measure=seed_data.MEASURE_CARDIO)
    state = await _state(user_id, workout_id)
    cb = _callback(user_id, f"editwex:ex:{ex_id}")
    with i18n.use_lang("en"):
        await edit_workout._editwex_finish(cb, state, ex_id)
    assert "send the time" in str(_shown(cb))
    with i18n.use_lang("en"):
        await edit_workout.editw_addset_entered(_message(user_id, "20 min"), state)
    sets = await db.list_sets_for_workout_exercise(workout_id, ex_id)
    assert [(s["duration_sec"], s["distance_m"]) for s in sets] == [(1200, None)]


async def test_strength_edit_screen_unchanged(fresh_db, user_id):
    db = fresh_db
    workout_id = await db.create_finished_workout(
        user_id, started_at="2026-01-05T10:00:00", finished_at="2026-01-05T10:30:00"
    )
    ex_id = await db.create_exercise(user_id, "Жим", None)
    block_id = await db.create_block(workout_id, "single")
    await db.add_block_exercise(block_id, ex_id, 0)
    await db.append_set(block_id, ex_id, 0, 100.0, 8, None)
    with i18n.use_lang("ru"):
        text, kb = await edit_workout._exercise_screen_payload(workout_id, block_id, ex_id)
    assert "1 - 100×8" in _buttons(kb)
    assert "«100 8»" in text


# ---------- упражнение во встроенной «Кардио» ----------


async def test_bot_exercise_created_in_cardio_group_is_cardio(fresh_db, user_id):
    from handlers import exercises

    db = fresh_db
    cardio_group = await db.cardio_muscle_group_id()
    state = FSMContext(storage=MemoryStorage(), key=StorageKey(bot_id=1, chat_id=user_id, user_id=user_id))
    await state.update_data(exm_group_id=cardio_group)
    answerer = MagicMock()
    answerer.answer = AsyncMock()
    with i18n.use_lang("ru"):
        await exercises._exm_finish_new_exercise_name(answerer, state, user_id, "Плавание")
    ex = await db.find_exercise_by_display_name(user_id, "Плавание")
    assert seed_data.is_cardio(ex)

    other = await db.create_muscle_group(user_id, "Спина своя")
    await state.update_data(exm_group_id=other)
    with i18n.use_lang("ru"):
        await exercises._exm_finish_new_exercise_name(answerer, state, user_id, "Тяга своя")
    assert not seed_data.is_cardio(await db.find_exercise_by_display_name(user_id, "Тяга своя"))


async def _api(fresh_db, uid):
    await fresh_db.get_or_create_user(telegram_id=uid, username=f"u{uid}")
    code = await fresh_db.issue_oauth_link_code(uid, ttl_seconds=600, digits=8)
    client = httpx.AsyncClient(transport=httpx.ASGITransport(app=api_v1.build_app()), base_url="http://test")
    resp = await client.post("/auth/link", json={"code": code})
    client.headers["Authorization"] = f"Bearer {resp.json()['token']}"
    return client


async def test_v1_exercise_in_cardio_group_without_measure_is_cardio(fresh_db):
    client = await _api(fresh_db, 611)
    cardio_group = await fresh_db.cardio_muscle_group_id()
    old_build = (await client.post("/exercises", json={"name": "Плавание", "group_id": cardio_group})).json()
    assert old_build["measure"] == "cardio"
    explicit = (
        await client.post(
            "/exercises", json={"name": "Сани", "group_id": cardio_group, "measure": "weight_reps"}
        )
    ).json()
    assert explicit["measure"] == "weight_reps"
    groups = (await client.get("/muscle-groups")).json()
    chest = next(g for g in groups if g["id"] != cardio_group)
    plain = (await client.post("/exercises", json={"name": "Жим свой", "group_id": chest["id"]})).json()
    assert plain["measure"] == "weight_reps"
    await client.aclose()
