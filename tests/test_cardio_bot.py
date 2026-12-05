"""Кардио в боте: разбор «25», «5 км 28 мин», «1:05:00»; формат «5,2 км · 28
мин»; запись подхода в живом трекере, «=» и переключатель «🏃 Кардио» у только
что заведённого своего упражнения; строка итога под карточкой."""
import datetime as dt
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from aiogram.fsm.context import FSMContext
from aiogram.fsm.storage.base import StorageKey
from aiogram.fsm.storage.memory import MemoryStorage

import formatting
import i18n
import parser
import seed_data
from fsm import WorkoutFlow
from handlers import workout

# ---------- разбор ----------


@pytest.mark.parametrize(
    ("text", "seconds", "meters"),
    [
        ("25", 1500, None),
        ("25 мин", 1500, None),
        ("1:05:00", 3900, None),
        ("28:30", 1710, None),
        ("5 км 28 мин", 1680, 5000.0),
        ("5.2km 28:30", 1710, 5200.0),
        ("5,2 км · 28 мин", 1680, 5200.0),
        ("25 min", 1500, None),
        ("5 km 28 min", 1680, 5000.0),
        ("1 ч 05 мин", 3900, None),
        ("1h 5m", 3900, None),
        ("3 mi 30 min", 1800, 4828.0),
        ("45 сек", 45, None),
        ("5 km 28 Min.", 1680, 5000.0),
        ("5 km 28 dk", 1680, 5000.0),
        ("2000 м 10 мин", 600, 2000.0),
    ],
)
def test_parse_cardio_line(text, seconds, meters):
    parsed = parser.parse_cardio_line(text)
    assert parsed.duration_sec == seconds
    assert parsed.distance_m == meters


@pytest.mark.parametrize("text", ["", "abc", "5 км", "5 28", "быстро", "1:75", "5 км 6 км 20"])
def test_parse_cardio_line_refuses_with_coach_hint(text):
    with i18n.use_lang("ru"), pytest.raises(parser.ParseError) as exc:
        parser.parse_cardio_line(text)
    assert exc.value.message == "Не понял время. Напиши минуты, например 25 или 5 км 28 мин"
    with i18n.use_lang("en"), pytest.raises(parser.ParseError) as exc:
        parser.parse_cardio_line(text)
    assert exc.value.message.startswith("Didn't catch the time")


def test_parse_cardio_line_limits():
    with i18n.use_lang("ru"), pytest.raises(parser.ParseError) as exc:
        parser.parse_cardio_line("25 ч")
    assert "24 ч" in exc.value.message
    with i18n.use_lang("ru"), pytest.raises(parser.ParseError):
        parser.parse_cardio_line("2000 км 30 мин")


# ---------- формат ----------


def test_format_cardio_ru_en_and_miles():
    with i18n.use_lang("ru"):
        assert formatting.format_cardio(1500, None) == "25 мин"
        assert formatting.format_cardio(1680, 5200) == "5,2 км · 28 мин"
        assert formatting.format_cardio(3900, None) == "1 ч 05 мин"
        assert formatting.format_cardio(3600, None) == "1 ч"
        assert formatting.format_cardio(1710, None) == "28 мин 30 с"
        assert formatting.format_cardio(45, None) == "45 с"
        assert formatting.format_cardio(1800, 4828.0, "lb") == "3 mi · 30 мин"
        assert formatting.format_cardio_total(1680, 5200) == "🏃 Кардио: 5,2 км · 28 мин"
    with i18n.use_lang("en"):
        assert formatting.format_cardio(1680, 5200) == "5.2 km · 28 min"
        assert formatting.format_cardio(3900, None) == "1 h 05 min"
    with i18n.use_lang("de"):
        assert formatting.format_cardio(1680, 5200) == "5,2 km · 28 Min."


def test_cardio_block_renders_time_and_stays_out_of_tonnage():
    block = formatting.ExerciseBlockView(
        group_name="Кардио", exercise_name="Бег на дорожке", sets=[], cardio=[(1680, 5200.0), (600, None)],
    )
    assert block.load_tonnage == 0 and block.top_e1rm == 0
    with i18n.use_lang("ru"):
        text = formatting.build_workout_summary(dt.datetime(2026, 10, 1), [block], show_extra_stats=True)
        assert "5,2 км · 28 мин, 10 мин" in text
        assert "подходов нет" not in text.lower()
        _t, body, footer, _n = formatting.build_workout_card(dt.datetime(2026, 10, 1), [block])
        assert "  5,2 км · 28 мин, 10 мин" in body
        assert "0 подход" in footer
        live = formatting.build_live_session_text([block], active_exercise_id=None)
        assert "5,2 км · 28 мин" in live


def test_cardio_group_and_templates_are_localized():
    assert seed_data.localized_muscle_group_name("Кардио", "en") == "Cardio"
    for name in seed_data.CARDIO_TEMPLATES:
        assert seed_data.localized_exercise_name(name, "en") != name
        assert seed_data.progression_kind(name) == "weight"
    assert seed_data.hevy_catalog_identity("Treadmill") == "Бег на дорожке"
    assert seed_data.hevy_catalog_identity("Rowing Machine") == "Гребной тренажёр"


# ---------- бот ----------


def _message(user_id: int, text: str, message_id: int = 55):
    msg = MagicMock()
    msg.chat = SimpleNamespace(id=user_id)
    msg.message_id = message_id
    msg.from_user = SimpleNamespace(id=user_id, username="tester", language_code=None)
    msg.text = text
    msg.reply_to_message = None
    msg.delete = AsyncMock()
    msg.reply = AsyncMock(return_value=SimpleNamespace(chat=SimpleNamespace(id=user_id), message_id=900))
    msg.answer = AsyncMock()
    bot = MagicMock()
    bot.delete_message = AsyncMock()
    bot.set_message_reaction = AsyncMock()

    async def _send(*args, **kwargs):
        return SimpleNamespace(message_id=700, chat=SimpleNamespace(id=user_id))

    bot.send_message = AsyncMock(side_effect=_send)
    bot.edit_message_text = AsyncMock()
    bot.send_media_group = AsyncMock(return_value=[])
    msg.bot = bot
    return msg


def _callback(user_id: int, data: str = ""):
    cb = MagicMock()
    cb.from_user = SimpleNamespace(id=user_id, username="tester", language_code=None)
    cb.data = data
    cb.answer = AsyncMock()
    bot = MagicMock()
    bot.delete_message = AsyncMock()
    bot.edit_message_text = AsyncMock()

    async def _send(*args, **kwargs):
        return SimpleNamespace(message_id=701, chat=SimpleNamespace(id=user_id))

    bot.send_message = AsyncMock(side_effect=_send)
    bot.send_media_group = AsyncMock(return_value=[])
    cb.bot = bot
    return cb


async def _state(user_id: int, workout_id: int) -> FSMContext:
    state = FSMContext(storage=MemoryStorage(), key=StorageKey(bot_id=1, chat_id=user_id, user_id=user_id))
    await state.set_state(WorkoutFlow.logging_set)
    await state.update_data(
        open_exercises=[], open_blocks={}, last_by_exercise={}, last_session_sets={},
        weight_steps={}, planned_blocks=[], exercise_targets={},
        live_chat_id=user_id, live_message_id=42, workout_id=workout_id,
    )
    return state


def _all_texts(*mocks) -> str:
    out = []
    for mock in mocks:
        for call in mock.call_args_list:
            out.append(str(call.args[1] if len(call.args) > 1 else call.kwargs.get("text", "")))
    return "\n".join(out)


def _buttons(mock) -> list[str]:
    markup = mock.call_args_list[-1].kwargs.get("reply_markup")
    return [b.text for row in markup.inline_keyboard for b in row] if markup else []


@pytest.mark.asyncio
async def test_bot_logs_cardio_set_from_text(fresh_db, user_id):
    db = fresh_db
    ex_id = await db.create_exercise(user_id, "Бег", None, measure=seed_data.MEASURE_CARDIO)
    wid = await db.create_workout(user_id)
    state = await _state(user_id, wid)
    chosen = _callback(user_id)
    await workout._on_exercise_chosen(chosen, state, ex_id)
    assert "5 км 28 мин" in _all_texts(chosen.bot.send_message, chosen.bot.edit_message_text)

    msg = _message(user_id, "5,2 км 28 мин")
    await workout.log_set_text(msg, state)
    sets = await db.list_sets_for_workout_exercise(wid, ex_id)
    assert [(s["weight"], s["reps"], s["duration_sec"], s["distance_m"]) for s in sets] == [(0, 0, 1680, 5200)]
    assert "5,2 км · 28 мин" in _all_texts(msg.bot.send_message, msg.bot.edit_message_text)

    bad = _message(user_id, "быстро", message_id=56)
    await workout.log_set_text(bad, state)
    assert "Не понял время" in str(bad.reply.call_args)
    assert len(await db.list_sets_for_workout_exercise(wid, ex_id)) == 1

    repeat = _message(user_id, "=", message_id=57)
    await workout.log_set_text(repeat, state)
    sets = await db.list_sets_for_workout_exercise(wid, ex_id)
    assert [(s["duration_sec"], s["distance_m"]) for s in sets] == [(1680, 5200), (1680, 5200)]

    await db.finish_workout(wid)
    user = await db.get_user(user_id)
    with i18n.use_lang("ru"):
        line = await workout._cardio_total_line(wid, user)
    assert line.strip() == "🏃 Кардио: 10,4 км · 56 мин"


@pytest.mark.asyncio
async def test_bot_cardio_toggle_on_fresh_own_exercise(fresh_db, user_id):
    db = fresh_db
    ex_id = await db.create_exercise(user_id, "Гребля", None)
    wid = await db.create_workout(user_id)
    state = await _state(user_id, wid)
    chosen = _callback(user_id)
    with i18n.use_lang("ru"):
        await workout._on_exercise_chosen(chosen, state, ex_id)
    sent = chosen.bot.send_message if chosen.bot.send_message.call_args_list else chosen.bot.edit_message_text
    assert "🏃 Кардио: нет" in _buttons(sent)

    tap = _callback(user_id, f"live:cardio:{ex_id}")
    with i18n.use_lang("ru"):
        await workout.live_toggle_cardio(tap, state)
    assert seed_data.is_cardio(await db.get_exercise(ex_id))
    assert "кардио" in tap.answer.call_args.args[0].lower()

    await workout.log_set_text(_message(user_id, "20"), state)
    assert [s["duration_sec"] for s in await db.list_sets_for_workout_exercise(wid, ex_id)] == [1200]
    # С подходом тип уже не меняется.
    again = _callback(user_id, f"live:cardio:{ex_id}")
    with i18n.use_lang("ru"):
        await workout.live_toggle_cardio(again, state)
    assert seed_data.is_cardio(await db.get_exercise(ex_id))
    assert again.answer.call_args.kwargs.get("show_alert") is True


@pytest.mark.asyncio
async def test_new_exercise_card_offers_cardio_toggle(fresh_db, user_id):
    from handlers import exercises

    db = fresh_db
    ex_id = await db.create_exercise(user_id, "Эллипс свой", None)
    ex = await db.get_exercise(ex_id)
    with i18n.use_lang("ru"):
        text, kb = exercises._exercise_detail_view(ex, bodyweight_toggle=True)
        labels = [b.text for row in kb.inline_keyboard for b in row]
        assert "🏃 Кардио: нет" in labels
        assert "«🏃 Кардио»" in text
        menu = exercises._exercise_edit_menu_keyboard(ex, bodyweight_editable=True)
        assert any(b.callback_data == f"exm:cardio:{ex_id}:edit" for row in menu.inline_keyboard for b in row)
    assert await db.set_exercise_measure(ex_id, seed_data.MEASURE_CARDIO)
    ex = await db.get_exercise(ex_id)
    with i18n.use_lang("en"):
        _text, kb = exercises._exercise_detail_view(ex, bodyweight_toggle=True)
        assert "🏃 Cardio: yes, time and distance" in [b.text for row in kb.inline_keyboard for b in row]
