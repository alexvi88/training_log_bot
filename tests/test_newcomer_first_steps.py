"""Первые шаги новичка из рекламы: меню до первой тренировки, ответ на
«привет», конец первой тренировки, пустой /year и /ios без приложения."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from aiogram.enums import ContentType
from aiogram.fsm.context import FSMContext
from aiogram.fsm.storage.base import StorageKey
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import CallbackQuery

import config
import i18n
from fsm import WorkoutFlow
from handlers import fallback, ios_link, workout, year_review

pytestmark = pytest.mark.asyncio


def _callbacks(markup) -> list[str]:
    return [b.callback_data for row in markup.inline_keyboard for b in row if b.callback_data]


def _labels(markup) -> list[str]:
    return [b.text for row in markup.inline_keyboard for b in row]


def _state(user_id: int) -> FSMContext:
    return FSMContext(storage=MemoryStorage(), key=StorageKey(bot_id=1, chat_id=user_id, user_id=user_id))


# ---------- меню новичка ----------


async def test_newcomer_menu_shows_only_first_steps(fresh_db, user_id, monkeypatch):
    monkeypatch.setattr(config, "app_store_url", lambda: None)
    kb = await workout._main_menu_kb(user_id, None)
    assert _labels(kb) == [
        "🏋️ НАЧАТЬ ТРЕНИРОВКУ",
        "🗂 Взять готовую программу",
        "🤖 Составить программу с AI-тренером",
        i18n.t("btn.import_history"),
        "🔧 Настройки",
    ]
    assert _callbacks(kb) == [
        "menu:start_workout", "rt:programs", "ai:buildprog", "settings:import:menu", "menu:settings",
    ]


async def test_newcomer_menu_keeps_the_iphone_button(fresh_db, user_id, monkeypatch):
    monkeypatch.setattr(config, "app_store_url", lambda: "https://apps.apple.com/app/id1")
    kb = await workout._main_menu_kb(user_id, None)
    assert _labels(kb)[-1] == i18n.t("btn.ios_app")


async def test_full_menu_after_the_first_finished_workout(fresh_db, user_id):
    await fresh_db.create_finished_workout(user_id, "2026-11-30T10:00:00", "2026-11-30T11:00:00")
    cbs = _callbacks(await workout._main_menu_kb(user_id, None))
    for cb in ("menu:progress", "menu:history", "menu:exercises", "rt:manage", "menu:achievements", "menu:ai"):
        assert cb in cbs
    assert "settings:import:menu" not in cbs
    assert "ai:buildprog" not in cbs


def test_onboarding_is_short_and_names_the_set_format():
    text = i18n.t("onboarding.text")
    assert text.startswith("<b>ПРИВЕТ АТЛЕТ! 💪</b>")
    assert "<code>100 8</code>" in text
    assert "готовую программу" in text
    with i18n.use_lang("en"):
        assert i18n.t("onboarding.text").startswith("<b>HEY ATHLETE! 💪</b>")


# ---------- «привет» ----------


def _text_message(user_id: int, text: str):
    message = MagicMock()
    message.from_user = SimpleNamespace(id=user_id, username="tester", language_code=None)
    message.content_type = ContentType.TEXT
    message.text = text
    message.reply = AsyncMock(return_value=SimpleNamespace(message_id=2))
    return message


@pytest.mark.parametrize("text", ["привет", "Привет!", "здравствуйте", "hi", "Hello 👋"])
async def test_greeting_from_an_empty_diary_offers_first_steps(fresh_db, user_id, text):
    message = _text_message(user_id, text)
    await fallback.unhandled_text(message, _state(user_id))
    assert message.reply.await_args.args[0] == "Привет! Я записываю тренировки и собираю программы. С чего начнём?"
    kb = message.reply.await_args.kwargs["reply_markup"]
    assert _callbacks(kb) == ["menu:start_workout", "ai:buildprog"]
    assert _labels(kb) == ["🏋️ Начать тренировку", "🤖 Составить программу"]


async def test_greeting_with_a_question_is_not_a_greeting(fresh_db, user_id):
    message = _text_message(user_id, "привет составь программу")
    await fallback.unhandled_text(message, _state(user_id))
    assert message.reply.await_args.args[0] != i18n.t("fallback.greeting")


async def test_greeting_from_someone_with_workouts_gets_the_old_answer(fresh_db, user_id):
    await fresh_db.create_finished_workout(user_id, "2026-11-30T10:00:00", "2026-11-30T11:00:00")
    message = _text_message(user_id, "привет")
    await fallback.unhandled_text(message, _state(user_id))
    assert message.reply.await_args.args[0] != i18n.t("fallback.greeting")


# ---------- конец первой тренировки ----------


def _bot():
    bot = MagicMock()
    bot.edit_message_text = AsyncMock()
    bot.send_message = AsyncMock(return_value=SimpleNamespace(message_id=50))
    bot.send_photo = AsyncMock()
    bot.send_media_group = AsyncMock()
    bot.delete_message = AsyncMock()
    return bot


async def _finish_one(db, user_id: int, bot, weight: float = 100, reps: int = 8):
    group_id = await db.create_muscle_group(user_id, "Грудь")
    bench = await db.create_exercise(user_id, "Жим лёжа", group_id)
    workout_id = await db.create_workout(user_id)
    block_id = await db.create_block(workout_id, "single")
    await db.add_block_exercise(block_id, bench, 0)
    await db.add_set(block_id, bench, 1, 0, weight, reps)
    state = _state(user_id)
    await state.set_state(WorkoutFlow.idle)
    await state.update_data(workout_id=workout_id, live_chat_id=user_id, live_message_id=1)
    callback = MagicMock(spec=CallbackQuery)
    callback.from_user = SimpleNamespace(id=user_id, username="tester", language_code=None)
    callback.bot = bot
    callback.answer = AsyncMock()
    await workout._finalize_workout(callback, state, note=None)
    return workout_id


async def test_first_workout_card_explains_e1rm_and_offers_a_program(fresh_db, user_id, monkeypatch):
    monkeypatch.setattr(config, "FINISH_SLIDES_ENABLED", False)
    monkeypatch.setattr(config, "AI_COMMENTS_ENABLED", False, raising=False)
    bot = _bot()
    await _finish_one(fresh_db, user_id, bot)

    card = bot.edit_message_text.await_args.kwargs["text"]
    assert "↳ разовый максимум ≈" in card and "(e1RM)" in card
    next_step = bot.send_message.await_args.kwargs
    assert next_step["text"] == "Следующая — через 2–3 дня. Чтобы не гадать, что делать, возьми программу."
    assert _labels(next_step["reply_markup"]) == ["🗂 Готовые программы", "🤖 Составить с AI-тренером"]
    assert _callbacks(next_step["reply_markup"]) == ["rt:programs", "ai:buildprog"]


async def test_second_workout_card_is_as_before(fresh_db, user_id, monkeypatch):
    monkeypatch.setattr(config, "FINISH_SLIDES_ENABLED", False)
    await fresh_db.create_finished_workout(user_id, "2026-11-20T10:00:00", "2026-11-20T11:00:00")
    bot = _bot()
    await _finish_one(fresh_db, user_id, bot)
    card = bot.edit_message_text.await_args.kwargs["text"]
    assert "разовый максимум" not in card
    assert "↳ e1RM" in card
    assert not any(
        c.kwargs.get("text") == i18n.t("workout.first_next_step") for c in bot.send_message.await_args_list
    )


async def test_first_workout_with_a_program_gets_no_next_step(fresh_db, user_id, monkeypatch):
    monkeypatch.setattr(config, "FINISH_SLIDES_ENABLED", False)
    await fresh_db.create_program(user_id, "Мой сплит")
    bot = _bot()
    await _finish_one(fresh_db, user_id, bot)
    assert not any(
        c.kwargs.get("text") == i18n.t("workout.first_next_step") for c in bot.send_message.await_args_list
    )


async def test_next_step_comes_after_the_slide_album(fresh_db, user_id, monkeypatch):
    """Альбом итогов догонял карточку и задвигал кнопки вверх — следующий шаг
    уходит после него, последним в чате остаётся действие."""
    order: list[str] = []

    async def fake_slides(bot, chat_id, workout_id, user):
        order.append("album")

    async def fake_next_step(bot, chat_id):
        order.append("next_step")

    spawned = []
    monkeypatch.setattr(config, "FINISH_SLIDES_ENABLED", True)
    monkeypatch.setattr(workout, "_send_finish_slides", fake_slides)
    monkeypatch.setattr(workout, "_send_first_workout_next_step", fake_next_step)
    monkeypatch.setattr(workout, "_spawn", lambda coro: spawned.append(coro))
    await _finish_one(fresh_db, user_id, _bot())
    for coro in spawned:
        await coro
    assert order[-2:] == ["album", "next_step"]


# ---------- /year и /ios ----------


async def test_empty_year_offers_to_start_a_workout(fresh_db, user_id):
    await fresh_db.get_or_create_user(user_id, "tester", None)
    bot = _bot()
    await year_review.send_year(bot, user_id, user_id, source="command")
    kwargs = bot.send_message.await_args.kwargs
    text = bot.send_message.await_args.args[1]
    assert text.endswith("Запиши первую — итоги года соберу по ней.")
    assert _callbacks(kwargs["reply_markup"]) == ["menu:start_workout"]


async def test_ios_without_the_app_links_the_app_store(fresh_db, user_id, monkeypatch):
    monkeypatch.setattr(config, "app_store_url", lambda: "https://apps.apple.com/app/id1")
    message = MagicMock()
    message.from_user = SimpleNamespace(id=user_id, username="tester", language_code=None)
    message.answer = AsyncMock()
    await ios_link.cmd_ios_link(message)
    kb = message.answer.await_args.kwargs["reply_markup"]
    assert kb.inline_keyboard[0][0].url == "https://apps.apple.com/app/id1"
    assert kb.inline_keyboard[-1][0].copy_text is not None
