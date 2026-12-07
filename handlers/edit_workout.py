"""§A2 — edit a past (finished) workout: add/remove/edit sets, change date."""

import datetime as dt
from contextlib import suppress
from html import escape

from aiogram import F, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, InlineKeyboardMarkup, Message

import config
import db
import formatting
import i18n
import keyboards
import lifecycle_events
import seed_data
import timeutil
import ui
from fsm import EditWorkoutFlow
from handlers.workout import _apply_reps_only
from parser import ParseError, parse_cardio_line, parse_ru_date, parse_sets_line, parse_single_token
from workout_edit_data import move_workout_to_date
from workout_edit_data import on_workout_edited as _on_workout_edited

router = Router(name="edit_workout")


async def _delete_message(message: Message):
    with suppress(TelegramBadRequest):
        await message.delete()


async def _unit_of(user_id: int) -> str:
    user = await db.get_user(user_id)
    return user["unit"] if user else "kg"


def _set_label(row, unit: str) -> str:
    """Подход так, как его видно в правке: «100×8» или у кардио «5,2 км ·
    28 мин» (а не «0×0» — вес и повторы у кардио-подхода нули)."""
    if db.is_cardio_set(row):
        return formatting.format_cardio(row["duration_sec"], row["distance_m"], unit)
    return formatting.format_set(row["weight"], row["reps"], row["rpe"])


async def _append_cardio_from_text(
    message: Message, workout_id: int, block_id: int | None, ex_id: int
) -> int | None:
    """Кардио-подход строкой («25», «5 км 28 мин», «1:05:00») в законченную
    тренировку — тем же разбором, что в живом трекере. Блок заводится только
    сейчас, если упражнение новое для тренировки. Ошибка разбора — подсказка
    тренера и None (в базе ничего не появилось)."""
    try:
        cardio = parse_cardio_line(message.text)
    except ParseError as e:
        await ui.reply_transient(message, e.message)
        return None
    order_in_round = 0
    if block_id is None:
        block_id = await db.create_block(workout_id, "single")
        await db.add_block_exercise(block_id, ex_id, 0)
        await db.touch_exercise_last_used(ex_id)
    else:
        block_exs = await db.get_block_exercises(block_id)
        order_in_round = next((be["order_in_block"] for be in block_exs if be["exercise_id"] == ex_id), 0)
    with lifecycle_events.set_input("edit"):
        await db.append_set(
            block_id, ex_id, order_in_round, 0.0, 0, None,
            duration_sec=cardio.duration_sec, distance_m=cardio.distance_m,
        )
    await _on_workout_edited(workout_id)
    await _delete_message(message)
    return block_id


async def _edit_screen_payload(workout_id: int) -> tuple[str, InlineKeyboardMarkup]:
    """Top level: one row per exercise, with its set count."""
    workout = await db.get_workout(workout_id)
    started = dt.datetime.fromisoformat(workout["started_at"])

    exercises: list[tuple[int, int, str]] = []
    for block in await db.list_blocks_for_workout(workout_id):
        for be in await db.get_block_exercises(block["id"]):
            exercises.append((block["id"], be["exercise_id"], be["display_name"]))

    text = i18n.t("workout.edit_header", date=formatting.format_date_ru(started))
    if exercises:
        text += "\n" + i18n.t("workout.edit_pick_exercise")
    else:
        text += "\n\n" + i18n.t("workout.edit_no_exercises")
    kb = keyboards.edit_workout_keyboard(exercises)
    return text, kb


async def _exercise_screen_payload(
    workout_id: int, block_id: int, exercise_id: int
) -> tuple[str, InlineKeyboardMarkup] | None:
    """Second level: one exercise's sets. None if it's no longer in the workout."""
    block_exs = await db.get_block_exercises(block_id)
    name = next((be["display_name"] for be in block_exs if be["exercise_id"] == exercise_id), None)
    if name is None:
        return None
    sets = [s for s in await db.list_sets_for_block(block_id) if s["exercise_id"] == exercise_id]
    workout = await db.get_workout(workout_id)
    unit = await _unit_of(workout["user_id"]) if workout else "kg"
    items = [(s["id"], f"{i} - {_set_label(s, unit)}") for i, s in enumerate(sets, start=1)]
    cardio = seed_data.is_cardio(await db.get_exercise(exercise_id))
    text = f"✏️ <b>{escape(name)}</b>"
    if items:
        text += "\n" + i18n.t("workout.edit_sets_hint_cardio" if cardio else "workout.edit_sets_hint")
    else:
        text += "\n" + i18n.t("workout.edit_no_sets_hint_cardio" if cardio else "workout.edit_no_sets_hint")
    return text, keyboards.edit_exercise_keyboard(block_id, exercise_id, items)


async def show_edit_screen(event, state: FSMContext, workout_id: int) -> bool:
    workout = await db.get_workout(workout_id)
    if workout is None or workout["user_id"] != event.from_user.id:
        if isinstance(event, CallbackQuery):
            await event.answer(i18n.t("workout.not_found"), show_alert=True)
        else:
            await event.reply(i18n.t("workout.not_found"))
        return False
    # Landing on the top-level list means leaving whichever exercise screen (if
    # any) was open — reap blocks that were emptied there and abandoned, same
    # as the original always-reap behaviour, just deferred to this point.
    await db.delete_empty_blocks(workout_id)
    await state.set_state(EditWorkoutFlow.viewing)
    await state.update_data(edit_workout_id=workout_id, edit_block_id=None, edit_exercise_id=None)
    text, kb = await _edit_screen_payload(workout_id)
    if isinstance(event, CallbackQuery):
        await ui.safe_edit(event, text, reply_markup=kb)
    else:
        await event.answer(text, reply_markup=kb)
    return True


async def show_exercise_screen(
    event, state: FSMContext, workout_id: int, block_id: int, exercise_id: int
) -> bool:
    payload = await _exercise_screen_payload(workout_id, block_id, exercise_id)
    if payload is None:
        # The exercise was removed (e.g. its last set deleted took the block with
        # it) — fall back to the list rather than showing an empty dead screen.
        return await show_edit_screen(event, state, workout_id)
    text, kb = payload
    await state.set_state(EditWorkoutFlow.viewing_exercise)
    await state.update_data(
        edit_workout_id=workout_id, edit_block_id=block_id, edit_exercise_id=exercise_id
    )
    if isinstance(event, CallbackQuery):
        await ui.safe_edit(event, text, reply_markup=kb, parse_mode="HTML")
    else:
        await event.answer(text, reply_markup=kb, parse_mode="HTML")
    return True


async def _back_to_current_screen(event, state: FSMContext, workout_id: int) -> bool:
    """Redraw whichever level the user is on — set edits should return to the
    exercise they came from, not all the way up to the exercise list."""
    data = await state.get_data()
    block_id, exercise_id = data.get("edit_block_id"), data.get("edit_exercise_id")
    if block_id is not None and exercise_id is not None:
        return await show_exercise_screen(event, state, workout_id, block_id, exercise_id)
    return await show_edit_screen(event, state, workout_id)


@router.callback_query(StateFilter(EditWorkoutFlow.viewing), F.data.startswith("editw:ex:"))
async def editw_pick_exercise(callback: CallbackQuery, state: FSMContext):
    _, _, block_id_str, ex_id_str = callback.data.split(":")
    workout_id = await _require_edit_workout_id(callback, state)
    if workout_id is None:
        return
    await show_exercise_screen(callback, state, workout_id, int(block_id_str), int(ex_id_str))
    await callback.answer()


@router.callback_query(
    StateFilter(EditWorkoutFlow.viewing, EditWorkoutFlow.viewing_exercise), F.data == "editw:top"
)
async def editw_to_top(callback: CallbackQuery, state: FSMContext):
    workout_id = await _require_edit_workout_id(callback, state)
    if workout_id is None:
        return
    await show_edit_screen(callback, state, workout_id)
    await callback.answer()


@router.callback_query(StateFilter(EditWorkoutFlow.viewing_exercise), F.data.startswith("editw:set:"))
async def editw_pick_set(callback: CallbackQuery, state: FSMContext):
    set_id = int(callback.data.split(":")[2])
    if await db.get_set_owner(set_id) != callback.from_user.id:
        await callback.answer(i18n.t("workout.set_not_found"), show_alert=True)
        return
    row = await db.get_set(set_id)
    ex = await db.get_exercise(row["exercise_id"])
    text = f"{ex['display_name']}: {_set_label(row, await _unit_of(callback.from_user.id))}"
    await ui.safe_edit(
        callback, text, reply_markup=keyboards.set_actions_keyboard(set_id, cardio=db.is_cardio_set(row))
    )
    await callback.answer()


async def _require_edit_workout_id(callback: CallbackQuery, state: FSMContext) -> int | None:
    data = await state.get_data()
    workout_id = data.get("edit_workout_id")
    if workout_id is None:
        await callback.answer(i18n.t("workout.edit_session_expired"), show_alert=True)
    return workout_id


@router.callback_query(F.data == "editw:back")
async def editw_back(callback: CallbackQuery, state: FSMContext):
    workout_id = await _require_edit_workout_id(callback, state)
    if workout_id is None:
        return
    if await _back_to_current_screen(callback, state, workout_id):
        await callback.answer()


@router.callback_query(F.data.startswith("editw:delset:"))
async def editw_delset(callback: CallbackQuery, state: FSMContext):
    set_id = int(callback.data.split(":")[2])
    if await db.get_set_owner(set_id) != callback.from_user.id:
        await callback.answer(i18n.t("workout.set_not_found"), show_alert=True)
        return
    workout_id = await _require_edit_workout_id(callback, state)
    if workout_id is None:
        return
    data = await state.get_data()
    await db.delete_set(set_id)
    # Keep the block the user is on even if this was its last set — they stay
    # on the exercise screen and see its "Подходов нет" empty state, rather
    # than getting bounced up to the list. The block still gets reaped once
    # they leave (editw_to_top / editw_done), same as before.
    await _on_workout_edited(workout_id, keep_block_id=data.get("edit_block_id"))
    await callback.answer(i18n.t("workout.set_deleted"))
    await _back_to_current_screen(callback, state, workout_id)


@router.callback_query(F.data.startswith("editw:editset:"))
async def editw_editset_prompt(callback: CallbackQuery, state: FSMContext):
    set_id = int(callback.data.split(":")[2])
    if await db.get_set_owner(set_id) != callback.from_user.id:
        await callback.answer(i18n.t("workout.set_not_found"), show_alert=True)
        return
    await state.update_data(edit_set_id=set_id)
    await state.set_state(EditWorkoutFlow.editing_set)
    row = await db.get_set(set_id)
    key = "workout.edit_cardio_set_prompt" if db.is_cardio_set(row) else "workout.edit_set_prompt"
    await ui.safe_edit(
        callback,
        i18n.t(key, set=_set_label(row, await _unit_of(callback.from_user.id))),
        reply_markup=keyboards.cancel_keyboard("editw:back"),
    )
    await callback.answer()


@router.message(StateFilter(EditWorkoutFlow.editing_set), F.text)
async def editw_editset_entered(message: Message, state: FSMContext):
    data = await state.get_data()
    row = await db.get_set(data["edit_set_id"]) if data.get("edit_set_id") else None
    if row is not None and db.is_cardio_set(row):
        # Кардио-подход правится временем и дистанцией: «30», «5 км 28 мин».
        # Дистанции в строке нет — значит, её нет и у подхода.
        try:
            cardio = parse_cardio_line(message.text)
        except ParseError as e:
            await ui.reply_transient(message, e.message)
            return
        await db.update_cardio_set(row["id"], cardio.duration_sec, cardio.distance_m)
        await _on_workout_edited(data["edit_workout_id"])
        await _delete_message(message)
        await _back_to_current_screen(message, state, data["edit_workout_id"])
        return
    try:
        parsed = parse_single_token(message.text)
    except ParseError as e:
        await ui.reply_transient(message, e.message)
        return
    if len(parsed) != 1:
        await ui.reply_transient(message, i18n.t("workout.edit_set_single_only"))
        return
    # «Только повторы» — тот же отказ, что в живом трекере: «40 8» на
    # подтягиваниях не правится, а «8» — это 0×8, не вес прошлой записи.
    refusal, parsed = await _apply_reps_only(row["exercise_id"] if row else None, parsed)
    if refusal is not None:
        await ui.reply_transient(message, refusal)
        return
    new_set = parsed[0]
    # A bare "8" parses as weight_omitted (weight=0.0) — same as everywhere
    # else bare reps are accepted (see workout._apply_set_edit). Without this,
    # editing a set to just its reps silently zeroed the weight instead of
    # keeping what was already there.
    weight = row["weight"] if new_set.weight_omitted else new_set.weight
    await db.update_set(data["edit_set_id"], weight, new_set.reps, new_set.rpe)
    await _on_workout_edited(data["edit_workout_id"])
    # No "Готово." reply: the redrawn screen below already shows the new value,
    # and a confirmation reply would stay in the chat forever (the user's own
    # message is deleted, so five edits used to leave five stray "Готово.").
    await _delete_message(message)
    await _back_to_current_screen(message, state, data["edit_workout_id"])


@router.callback_query(F.data.startswith("editw:addset:"))
async def editw_addset_prompt(callback: CallbackQuery, state: FSMContext):
    _, _, block_id_str, ex_id_str = callback.data.split(":")
    block_id = int(block_id_str)
    if await db.get_block_owner(block_id) != callback.from_user.id:
        await callback.answer(i18n.t("workout.block_not_found"), show_alert=True)
        return
    await state.update_data(add_block_id=block_id, add_exercise_id=int(ex_id_str))
    await state.set_state(EditWorkoutFlow.adding_set)
    ex = await db.get_exercise(int(ex_id_str))
    # This screen is only reached from an exercise that already has sets in
    # this block ("➕ Добавить подход"), unlike _editwex_finish's "первый
    # подход" prompt — so, same as the live tracker, bare reps ("8") are
    # allowed and carry the previous set's weight forward.
    #
    # И раз подходы уже есть — они тут же, над строкой ввода. Экран обещает
    # взять вес «с прошлого подхода», но самого подхода не показывал: чтобы
    # вспомнить, с чего продолжаешь, приходилось отменять ввод, смотреть список
    # и заходить заново. В живом трекере цифры перед глазами всегда, а правка
    # оставляла человека без них.
    logged = [
        s for s in await db.list_sets_for_block(block_id) if s["exercise_id"] == int(ex_id_str)
    ]
    logged_line = ""
    if logged:
        unit = await _unit_of(callback.from_user.id)
        sets_str = ", ".join(_set_label(s, unit) for s in logged)
        logged_line = i18n.t("workout.add_set_logged", sets=sets_str) + "\n"
    prompt_key = "workout.add_cardio_set_prompt" if seed_data.is_cardio(ex) else "workout.add_set_prompt"
    await ui.safe_edit(
        callback,
        logged_line + i18n.t(prompt_key, name=ex["display_name"]),
        reply_markup=keyboards.cancel_keyboard("editw:back"),
    )
    await callback.answer()


@router.message(StateFilter(EditWorkoutFlow.adding_set), F.text)
async def editw_addset_entered(message: Message, state: FSMContext):
    data = await state.get_data()
    ex_id = data.get("add_exercise_id")
    block_id = data.get("add_block_id")
    if ex_id is not None and seed_data.is_cardio(await db.get_exercise(ex_id)):
        block_id = await _append_cardio_from_text(message, data["edit_workout_id"], block_id, ex_id)
        if block_id is not None:
            await state.update_data(edit_block_id=block_id, edit_exercise_id=ex_id)
            await _back_to_current_screen(message, state, data["edit_workout_id"])
        return
    try:
        parsed = parse_sets_line(message.text)
    except ParseError as e:
        await ui.reply_transient(message, e.message)
        return
    refusal, parsed = await _apply_reps_only(ex_id, parsed)
    if refusal is not None:
        await ui.reply_transient(message, refusal)
        return
    prev_weight = None
    if block_id is None:
        # A brand-new exercise for this workout (via "➕ Новое упражнение") — the
        # block is only created now, on the first real set, so cancelling the
        # weight/reps prompt never leaves an empty exercise behind. Nothing to
        # carry a bare-reps weight forward from either — see _editwex_finish's
        # prompt, which asks for the first set and doesn't offer that shortcut.
        block_id = await db.create_block(data["edit_workout_id"], "single")
        await db.add_block_exercise(block_id, ex_id, 0)
        await db.touch_exercise_last_used(ex_id)
        order_in_round = 0
    else:
        block_exs = await db.get_block_exercises(block_id)
        order_in_round = next((be["order_in_block"] for be in block_exs if be["exercise_id"] == ex_id), 0)
        existing_sets = [s for s in await db.list_sets_for_block(block_id) if s["exercise_id"] == ex_id]
        if existing_sets:
            prev_weight = existing_sets[-1]["weight"]
    for ps in parsed:
        weight = prev_weight if (ps.weight_omitted and prev_weight) else ps.weight
        with lifecycle_events.set_input("edit"):
            await db.append_set(block_id, ex_id, order_in_round, weight, ps.reps, ps.rpe)
        prev_weight = weight
    await _on_workout_edited(data["edit_workout_id"])
    await _delete_message(message)
    # Land on the exercise the set belongs to, so several sets can be typed in a
    # row without walking back down from the list each time.
    await state.update_data(edit_block_id=block_id, edit_exercise_id=ex_id)
    await _back_to_current_screen(message, state, data["edit_workout_id"])


@router.message(StateFilter(EditWorkoutFlow.viewing_exercise), F.text)
async def editw_typed_set(message: Message, state: FSMContext):
    """"100 8" typed on an exercise's screen adds that set, same as in the live
    tracker — the parser and the "➕ Сет" prompt already accept exactly this, so
    dropping it into the "Не понял" fallback was the odd one out."""
    data = await state.get_data()
    workout_id, block_id, ex_id = (
        data.get("edit_workout_id"), data.get("edit_block_id"), data.get("edit_exercise_id")
    )
    if workout_id is None or block_id is None or ex_id is None:
        return
    if seed_data.is_cardio(await db.get_exercise(ex_id)):
        if await _append_cardio_from_text(message, workout_id, block_id, ex_id) is not None:
            await show_exercise_screen(message, state, workout_id, block_id, ex_id)
        return
    try:
        parsed = parse_sets_line(message.text)
    except ParseError as e:
        await ui.reply_transient(message, e.message)
        return
    refusal, parsed = await _apply_reps_only(ex_id, parsed)
    if refusal is not None:
        await ui.reply_transient(message, refusal)
        return
    block_exs = await db.get_block_exercises(block_id)
    order_in_round = next((be["order_in_block"] for be in block_exs if be["exercise_id"] == ex_id), 0)
    for ps in parsed:
        with lifecycle_events.set_input("edit"):
            await db.append_set(block_id, ex_id, order_in_round, ps.weight, ps.reps, ps.rpe)
    await _on_workout_edited(workout_id)
    await _delete_message(message)
    await show_exercise_screen(message, state, workout_id, block_id, ex_id)


@router.message(StateFilter(EditWorkoutFlow.viewing))
async def editw_typed_at_top(message: Message, state: FSMContext):
    """At the exercise list there's no active exercise to attach a set to, so
    this points at the next step instead of falling through to "Не понял"."""
    await message.reply(i18n.t("workout.edit_top_typed_hint"))


@router.callback_query(F.data.startswith("editw:rmexask:"))
async def editw_remove_exercise_confirm(callback: CallbackQuery, state: FSMContext):
    """Removing an exercise takes every set it has with it — unlike deleting one
    set, that's not something to do on a single mistap, so it asks first and says
    how much is going."""
    block_id = int(callback.data.split(":")[2])
    if await db.get_block_owner(block_id) != callback.from_user.id:
        await callback.answer(i18n.t("workout.exercise_not_found"), show_alert=True)
        return
    data = await state.get_data()
    ex_id = data.get("edit_exercise_id")
    block_exs = await db.get_block_exercises(block_id)
    name = next((be["display_name"] for be in block_exs if be["exercise_id"] == ex_id), None)
    if name is None:
        name = block_exs[0]["display_name"] if block_exs else i18n.t("workout.exercise_fallback_name")
    count = sum(1 for s in await db.list_sets_for_block(block_id) if s["exercise_id"] == ex_id)
    kb = keyboards.yes_no_keyboard(
        yes_cb=f"editw:rmex:{block_id}",
        no_cb="editw:back",
        yes_text=i18n.t("workout.btn_remove"),
        no_text=i18n.t("btn.cancel"),
    )
    await ui.safe_edit(
        callback,
        i18n.t("workout.remove_exercise_confirm", name=escape(name), n=count),
        reply_markup=kb,
        parse_mode="HTML",
    )
    await callback.answer()


@router.callback_query(F.data.startswith("editw:rmex:"))
async def editw_remove_exercise(callback: CallbackQuery, state: FSMContext):
    """Drop an exercise from a past workout entirely — every set it has.
    Reached only through editw:rmexask, which asks first."""
    block_id = int(callback.data.split(":")[2])
    if await db.get_block_owner(block_id) != callback.from_user.id:
        await callback.answer(i18n.t("workout.exercise_not_found"), show_alert=True)
        return
    workout_id = await _require_edit_workout_id(callback, state)
    if workout_id is None:
        return
    await db.delete_block_and_sets(block_id)
    # Через общий хелпер, а не «сбросить комментарий и всё»: убрать упражнение
    # целиком — то же самое для данных, что удалить его подходы по одному, и
    # значки должны сниматься так же. Раньше «Клуб 140» за единственный сет на
    # 150 кг оставался в профиле навсегда, хотя самого сета в истории уже нет.
    await _on_workout_edited(workout_id)
    await callback.answer(i18n.t("workout.exercise_removed"))
    await state.update_data(edit_block_id=None, edit_exercise_id=None)
    await show_edit_screen(callback, state, workout_id)


# ---------- adding a wholly new exercise to a past workout ----------
#
# Same groups → exercises (+ search, + template forking) picker shape as the
# routine editor's "➕ Добавить упражнение", under yet another prefix
# ("editwex") so its callback data can't collide. Landing state is the
# existing EditWorkoutFlow.adding_set with add_block_id left None — see
# editw_addset_entered for why the block itself waits for a real set.

async def _editwex_groups_screen(callback: CallbackQuery, state: FSMContext) -> None:
    await state.set_state(EditWorkoutFlow.adding_exercise_group)
    groups = await db.list_muscle_groups(callback.from_user.id)
    kb = keyboards.groups_keyboard(
        groups, prefix="editwex", extra_buttons=[(i18n.t("btn.cancel"), "editwex:cancel")], show_all=True
    )
    await ui.safe_edit(
        callback,
        i18n.t("workout.pick_group_hint"),
        reply_markup=kb,
    )


@router.callback_query(F.data == "editw:newex")
async def editw_new_exercise_start(callback: CallbackQuery, state: FSMContext):
    workout_id = await _require_edit_workout_id(callback, state)
    if workout_id is None:
        return
    await state.update_data(editwex_group_id=None, editwex_page=0)
    await _editwex_groups_screen(callback, state)
    await callback.answer()


@router.callback_query(
    StateFilter(EditWorkoutFlow.adding_exercise_group, EditWorkoutFlow.adding_exercise_pick),
    F.data == "editwex:cancel",
)
async def editwex_cancel(callback: CallbackQuery, state: FSMContext):
    workout_id = await _require_edit_workout_id(callback, state)
    if workout_id is None:
        return
    await show_edit_screen(callback, state, workout_id)
    await callback.answer()


async def _editwex_exercise_list_screen(callback: CallbackQuery, state: FSMContext) -> None:
    await state.set_state(EditWorkoutFlow.adding_exercise_pick)
    data = await state.get_data()
    group_id = data.get("editwex_group_id")
    page = data.get("editwex_page", 0)
    offset = page * config.RECENT_EXERCISES_LIMIT
    if group_id is None:
        exercises = await db.list_user_exercises(
            callback.from_user.id, limit=config.RECENT_EXERCISES_LIMIT, offset=offset
        )
        total = await db.count_user_exercises(callback.from_user.id)
    else:
        exercises = await db.list_user_exercises_in_group(
            callback.from_user.id, group_id, limit=config.RECENT_EXERCISES_LIMIT, offset=offset
        )
        total = await db.count_user_exercises_in_group(callback.from_user.id, group_id)
    has_next = offset + len(exercises) < total
    kb = keyboards.exercises_keyboard(
        exercises, prefix="editwex", show_new_button=False, back_cb="back", page=page, has_next=has_next,
    )
    # Тот же приём, что у экрана групп (editwex: pick group) — «или просто
    # напиши название, например «жим»» вместо суховатого «для поиска».
    text = (
        i18n.t("workout.pick_exercise_hint")
        if exercises else i18n.t("workout.edit_group_empty_hint")
    )
    await ui.safe_edit(callback, text, reply_markup=kb)


@router.callback_query(StateFilter(EditWorkoutFlow.adding_exercise_group), F.data.startswith("editwex:grp:"))
async def editwex_pick_group(callback: CallbackQuery, state: FSMContext):
    raw = callback.data.split(":")[2]
    group_id = None if raw == "all" else int(raw)
    await state.update_data(editwex_group_id=group_id, editwex_page=0)
    await _editwex_exercise_list_screen(callback, state)
    await callback.answer()


@router.callback_query(StateFilter(EditWorkoutFlow.adding_exercise_pick), F.data.startswith("editwex:page:"))
async def editwex_page(callback: CallbackQuery, state: FSMContext):
    page = int(callback.data.split(":")[2])
    await state.update_data(editwex_page=page)
    await _editwex_exercise_list_screen(callback, state)
    await callback.answer()


@router.callback_query(StateFilter(EditWorkoutFlow.adding_exercise_pick), F.data == "editwex:back")
async def editwex_back_to_groups(callback: CallbackQuery, state: FSMContext):
    await _editwex_groups_screen(callback, state)
    await callback.answer()


async def _editwex_finish(event, state: FSMContext, ex_id: int) -> None:
    await state.update_data(add_block_id=None, add_exercise_id=ex_id)
    await state.set_state(EditWorkoutFlow.adding_set)
    ex = await db.get_exercise(ex_id)
    key = "workout.add_cardio_set_prompt" if seed_data.is_cardio(ex) else "workout.first_set_prompt"
    text = i18n.t(key, name=ex["display_name"])
    kb = keyboards.cancel_keyboard("editw:back")
    if isinstance(event, CallbackQuery):
        await ui.safe_edit(event, text, reply_markup=kb)
        await event.answer()
    else:
        await event.answer(text, reply_markup=kb)


@router.callback_query(StateFilter(EditWorkoutFlow.adding_exercise_pick), F.data.startswith("editwex:ex:"))
async def editwex_pick_exercise(callback: CallbackQuery, state: FSMContext):
    ex_id = int(callback.data.split(":")[2])
    await _editwex_finish(callback, state, ex_id)


@router.callback_query(
    StateFilter(EditWorkoutFlow.adding_exercise_group, EditWorkoutFlow.adding_exercise_pick),
    F.data.startswith("editwex:tpladd:"),
)
async def editwex_pick_template(callback: CallbackQuery, state: FSMContext):
    template_id = int(callback.data.split(":")[2])
    ex_id = await db.fork_exercise_from_template(callback.from_user.id, template_id)
    await _editwex_finish(callback, state, ex_id)


@router.message(StateFilter(EditWorkoutFlow.adding_exercise_group, EditWorkoutFlow.adding_exercise_pick), F.text)
async def editwex_search_text(message: Message, state: FSMContext):
    query = message.text.strip()
    if not query:
        return
    results, templates, similar = await db.search_with_similar(message.from_user.id, query)
    kb = keyboards.exercises_keyboard(results, prefix="editwex", show_new_button=False, templates=templates)
    if similar:
        text = i18n.t("search.similar", query=escape(query))
    elif results or templates:
        text = i18n.t("workout.edit_search_results", query=escape(query))
    else:
        text = i18n.t("workout.edit_search_empty", query=escape(query))
    await state.set_state(EditWorkoutFlow.adding_exercise_pick)
    await message.answer(text, reply_markup=kb, parse_mode="HTML")


@router.callback_query(F.data == "editw:date")
async def editw_date_prompt(callback: CallbackQuery, state: FSMContext):
    await state.set_state(EditWorkoutFlow.awaiting_date)
    today = timeutil.user_today(await db.get_user(callback.from_user.id))
    await ui.safe_edit(
        callback,
        i18n.t("workout.edit_pick_date"),
        reply_markup=keyboards.calendar_keyboard("editwd", today.year, today.month, today=today),
    )
    await callback.answer()


@router.callback_query(StateFilter(EditWorkoutFlow.awaiting_date), F.data.startswith("editwd:cal:"))
async def editw_date_cal_nav(callback: CallbackQuery, state: FSMContext):
    year, month = (int(x) for x in callback.data.split(":")[2].split("-"))
    today = timeutil.user_today(await db.get_user(callback.from_user.id))
    with suppress(TelegramBadRequest):
        await callback.message.edit_reply_markup(
            reply_markup=keyboards.calendar_keyboard("editwd", year, month, today=today)
        )
    await callback.answer()


@router.callback_query(F.data == "editwd:noop")
async def editw_date_noop(callback: CallbackQuery):
    await callback.answer()


@router.callback_query(F.data == "editwd:cancel")
async def editw_date_cancel(callback: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    await show_edit_screen(callback, state, data["edit_workout_id"])
    await callback.answer()


async def _apply_edit_workout_date(workout_id: int, new_date: dt.date) -> None:
    """Move a finished workout to a new calendar day, preserving its start time
    and duration. Сам перенос (сдвиг меток подходов, сброс AI-комментария,
    ресинк значков) живёт в workout_edit_data — той же функцией его делает
    PATCH /v1/workouts/{id}/date."""
    await move_workout_to_date(workout_id, new_date)


@router.callback_query(StateFilter(EditWorkoutFlow.awaiting_date), F.data.startswith("editwd:date:"))
async def editw_date_calendar_pick(callback: CallbackQuery, state: FSMContext):
    new_date = dt.date.fromisoformat(callback.data.split(":", 2)[2])
    data = await state.get_data()
    await _apply_edit_workout_date(data["edit_workout_id"], new_date)
    await show_edit_screen(callback, state, data["edit_workout_id"])
    await callback.answer(i18n.t("workout.date_moved"))


@router.message(StateFilter(EditWorkoutFlow.awaiting_date), F.text)
async def editw_date_entered(message: Message, state: FSMContext):
    try:
        new_date = parse_ru_date(
            message.text, today=timeutil.user_today(await db.get_user(message.from_user.id))
        )
    except ParseError as e:
        await ui.reply_transient(message, e.message)
        return
    data = await state.get_data()
    workout_id = data["edit_workout_id"]
    await _apply_edit_workout_date(workout_id, new_date)
    await message.reply(i18n.t("workout.date_moved_full"))
    await show_edit_screen(message, state, workout_id)


@router.callback_query(F.data == "editw:done")
async def editw_done(callback: CallbackQuery, state: FSMContext):
    workout_id = await _require_edit_workout_id(callback, state)
    if workout_id is None:
        return
    await db.delete_empty_blocks(workout_id)
    await state.set_state(None)
    from handlers.history import show_history_item
    await show_history_item(callback, workout_id)
    await callback.answer()
