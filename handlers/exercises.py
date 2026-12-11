"""CRUD/browsing for muscle groups and exercises (the "⚙️ Упражнения" menu)."""

import datetime as dt
import logging
from contextlib import suppress
from html import escape

from aiogram import F, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.types import (
    CallbackQuery,
    FSInputFile,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InputMediaPhoto,
    Message,
)
from aiogram.utils.keyboard import InlineKeyboardBuilder

import config
import db
import exercise_alternatives
import exercise_descriptions
import exercise_media
import exercise_photos
import formatting
import i18n
import keyboards
import seed_data
import ui
from fsm import ExerciseManage

logger = logging.getLogger(__name__)

router = Router(name="exercises")


def _group_display_name(name: str) -> str:
    """Group name for display. Локализацию делает сам formatting.format_group —
    там же, где и капс, чтобы ни один вызывающий не мог её забыть."""
    return formatting.format_group(name)


async def _groups_payload(user_id: int):
    groups = await db.list_muscle_groups(user_id)
    b = InlineKeyboardBuilder()
    for g in groups:
        b.button(text=_group_display_name(g["name"]), callback_data=f"exm:grp:{g['id']}")
    b.button(text=i18n.t("btn.all_templates"), callback_data="exm:grp:all")
    b.adjust(2)
    b.row(InlineKeyboardButton(text=i18n.t("exercises.btn.new_group"), callback_data="exm:newgroup"))
    b.row(InlineKeyboardButton(text=i18n.t("btn.home_menu"), callback_data="exm:back"))
    text = i18n.t("exercises.groups.intro")
    return text, b.as_markup()


async def show_exercise_groups(callback: CallbackQuery, state: FSMContext):
    # Entering the exercises menu properly means any exercise card opened from
    # now on belongs to this flow again, not to wherever "⬅️ Назад" pointed
    # while jumping in from the AI-тренер chat (see send_exercise_card).
    await state.update_data(exm_from_ai=False, exm_from_progress=None)
    await state.set_state(ExerciseManage.picking_group)
    text, kb = await _groups_payload(callback.from_user.id)
    await ui.safe_edit(callback, text, reply_markup=kb, parse_mode="HTML")
    await callback.answer()


@router.callback_query(F.data == "exm:back")
async def exm_back(callback: CallbackQuery, state: FSMContext):
    from handlers.workout import _show_main_menu
    await _show_main_menu(callback, state)


@router.callback_query(StateFilter(ExerciseManage.picking_group), F.data.startswith("exm:grp:"))
async def exm_pick_group(callback: CallbackQuery, state: FSMContext):
    raw = callback.data.split(":")[2]
    group_id = None if raw == "all" else int(raw)
    await state.update_data(exm_group_id=group_id, exm_page=0)
    await _show_exercise_list(callback, state)


@router.callback_query(StateFilter(ExerciseManage.picking_exercise), F.data.startswith("exm:page:"))
async def exm_page(callback: CallbackQuery, state: FSMContext):
    page = int(callback.data.split(":")[2])
    await state.update_data(exm_page=page)
    await _show_exercise_list(callback, state)


async def _clear_exercise_media(bot, chat_id: int, state: FSMContext) -> None:
    data = await state.get_data()
    old_ids = data.get("exm_media_msg_ids")
    if not old_ids:
        return
    for mid in old_ids:
        with suppress(TelegramBadRequest):
            await bot.delete_message(chat_id, mid)
    await state.update_data(exm_media_msg_ids=None)


def _template_display_name(template) -> str:
    """A catalog template (`is_template=1`) is one shared row per exercise,
    never forked per user — so unlike an owned exercise, its `name`/
    `display_name` columns stay the Russian canonical text forever (see
    `seed_data.localized_muscle_group_name` docstring for the same pattern on
    groups). Showing `template['name']`/`template['display_name']` verbatim
    to an English reader would leak that Russian catalog key onto the
    screen — `db.fork_exercise_from_template` avoids exactly this by writing
    a localized `display_name` into the fork; here there is no fork yet, so
    we localize at render time instead."""
    return seed_data.localized_exercise_name(template["name"], i18n.get_lang())


def _localized_template_row(template) -> dict:
    """`template` with `name`/`display_name` swapped for the localized label,
    for reuse through `_exercise_info_text`/`_send_template_preview`, which
    otherwise read the Russian canonical text straight off the row."""
    data = dict(template)
    localized = _template_display_name(template)
    data["name"] = localized
    data["display_name"] = localized
    return data


def _exercise_list_label(ex) -> str:
    """Marks each exercise button with what its card actually has to show:
    📝 for a text description."""
    has_description = bool(exercise_descriptions.effective_description(ex))
    return f"📝 {ex['display_name']}" if has_description else ex["display_name"]


async def _show_exercise_list(callback: CallbackQuery, state: FSMContext):
    await _clear_exercise_media(callback.bot, callback.message.chat.id, state)
    await state.set_state(ExerciseManage.picking_exercise)
    data = await state.get_data()
    group_id = data.get("exm_group_id")
    page = data.get("exm_page", 0)
    offset = page * config.RECENT_EXERCISES_LIMIT
    if group_id is None:
        exercises = await db.list_user_exercises(
            callback.from_user.id, limit=config.RECENT_EXERCISES_LIMIT, offset=offset
        )
        total = await db.count_user_exercises(callback.from_user.id)
        group = None
    else:
        exercises = await db.list_user_exercises_in_group(
            callback.from_user.id, group_id, limit=config.RECENT_EXERCISES_LIMIT, offset=offset
        )
        total = await db.count_user_exercises_in_group(callback.from_user.id, group_id)
        group = await db.get_muscle_group(group_id)
    has_next = offset + len(exercises) < total
    b = InlineKeyboardBuilder()
    items = [(f"exm:ex:{ex['id']}", _exercise_list_label(ex)) for ex in exercises]
    for row in keyboards.named_buttons(items):
        b.row(*row)
    nav = []
    if page > 0:
        nav.append(InlineKeyboardButton(text="⬅️", callback_data=f"exm:page:{page - 1}"))
    if has_next:
        nav.append(InlineKeyboardButton(text="➡️", callback_data=f"exm:page:{page + 1}"))
    if nav:
        b.row(*nav)
    # Offered under "📋 Все" too: not having it there made that screen a dead end
    # for anyone who browsed all exercises, didn't find theirs, and had no way to
    # add it without backing out and guessing a group.
    b.row(InlineKeyboardButton(text=i18n.t("exercises.btn.new_exercise"), callback_data="exm:newex"))
    if group is not None and group["user_id"] is not None:
        b.row(
            InlineKeyboardButton(
                text=i18n.t("exercises.btn.archive_group"), callback_data=f"exm:archivegrpask:{group_id}"
            )
        )
    b.row(
        InlineKeyboardButton(text=i18n.t("exercises.btn.archive"), callback_data="exm:archivelist"),
        InlineKeyboardButton(text=i18n.t("btn.back"), callback_data="exm:backgroups"),
    )
    title = _group_display_name(group["name"]) if group is not None else i18n.t("exercises.all_title")
    title_html = f"<b>{escape(title)}</b>"
    if exercises:
        text = f"{title_html}\n\n{i18n.t('exercises.list.intro')}"
    else:
        text = f"{title_html}\n\n{i18n.t('exercises.list.empty')}"
    await ui.safe_edit(callback, text, reply_markup=b.as_markup(), parse_mode="HTML")
    await callback.answer()


@router.callback_query(F.data == "exm:backgroups")
async def exm_back_to_groups(callback: CallbackQuery, state: FSMContext):
    await show_exercise_groups(callback, state)


@router.callback_query(StateFilter(ExerciseManage.picking_exercise), F.data == "exm:newex")
async def exm_new_exercise(callback: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    has_group = data.get("exm_group_id") is not None
    await state.set_state(ExerciseManage.creating_exercise_name)
    text = i18n.t("exercises.new.prompt_with_templates" if has_group else "exercises.new.prompt_no_group")
    await ui.safe_edit(
        callback, text, reply_markup=keyboards.new_exercise_entry_keyboard("exm", show_templates=has_group)
    )
    await callback.answer()


def _localized_templates(templates) -> list[dict]:
    """Template rows for a keyboard, with `display_name` swapped for the
    render-time localized label — see `_template_display_name`."""
    return [{"id": t["id"], "display_name": _template_display_name(t)} for t in templates]


@router.callback_query(StateFilter(ExerciseManage.creating_exercise_name), F.data == "exm:templates")
async def exm_templates(callback: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    templates = await db.list_templates_in_group(data["exm_group_id"])
    kb = keyboards.templates_keyboard(_localized_templates(templates), prefix="exm", back_cb="newback")
    text = i18n.t("exercises.templates.pick" if templates else "exercises.templates.empty")
    await ui.safe_edit(callback, text, reply_markup=kb)
    await callback.answer()


@router.callback_query(StateFilter(ExerciseManage.creating_exercise_name), F.data == "exm:newback")
async def exm_new_back(callback: CallbackQuery, state: FSMContext):
    await ui.safe_edit(
        callback,
        i18n.t("exercises.new.prompt_with_templates"),
        reply_markup=keyboards.new_exercise_entry_keyboard("exm"),
    )
    await callback.answer()


@router.callback_query(
    StateFilter(ExerciseManage.creating_exercise_name, ExerciseManage.new_exercise_group),
    F.data == "exm:cancel",
)
async def exm_new_cancel(callback: CallbackQuery, state: FSMContext):
    await state.update_data(exm_new_name=None)
    await state.set_state(ExerciseManage.picking_exercise)
    await _show_exercise_list(callback, state)


@router.callback_query(
    StateFilter(ExerciseManage.creating_exercise_name, ExerciseManage.copying_name),
    F.data.startswith("exm:tpl:"),
)
async def exm_preview_template(callback: CallbackQuery, state: FSMContext):
    """Tapping a template previews it (photo + info) — it isn't added until
    the user confirms with "➕ Добавить", since they may just want a look at
    what the exercise is before deciding.

    Сюда же возвращает «✖️ Отмена» из вопроса об имени копии шаблона
    (exm_template_copy_start) — поэтому состояние ставится заново."""
    template_id = int(callback.data.split(":")[2])
    template = await db.get_exercise(template_id)
    if template is None:
        await callback.answer(i18n.t("exercises.template_not_found"), show_alert=True)
        return
    await state.set_state(ExerciseManage.creating_exercise_name)
    await state.update_data(exm_copy_template_id=None)
    text = _exercise_info_text(_localized_template_row(template), with_created=False)
    kb = keyboards.template_preview_keyboard(template_id, with_copy=True)
    confirm_kb = keyboards.template_preview_keyboard(template_id, as_question=True, with_copy=True)
    # Media lookup stays on the raw (Russian) template name — that's the
    # catalog key `exercise_media` is built on, not what gets shown.
    images = exercise_media.get_images(
        template["name"], await exercise_media.image_style(callback.from_user.id)
    )
    with suppress(TelegramBadRequest):
        await callback.message.delete()
    # Rich-сообщение (Bot API 10.2, InputRichMessage) пробовали вместо
    # photo+caption — фиксить обрезку описания на 1024 символах. Живой
    # прогон: Telegram Web принимает отправку без ошибки, но фото молча
    # не показывает — хуже старого поведения, а не деградирует к нему,
    # и это никаким try/except на стороне бота не поймать. Откатили.
    await _send_template_preview(
        callback.message, _localized_template_row(template), text, kb, images, confirm_kb
    )
    await callback.answer()


@router.callback_query(
    StateFilter(ExerciseManage.creating_exercise_name, ExerciseManage.picking_exercise),
    F.data.startswith("exm:tpladd:"),
)
async def exm_add_template(callback: CallbackQuery, state: FSMContext):
    template_id = int(callback.data.split(":")[2])
    ex_id = await db.fork_exercise_from_template(callback.from_user.id, template_id)
    await state.update_data(exm_exercise_id=ex_id)
    await state.set_state(ExerciseManage.picking_exercise)
    ex = await db.get_exercise(ex_id)
    with suppress(TelegramBadRequest):
        await callback.message.delete()
    has_images = await _send_exercise_images(callback.message, ex, state)
    text, kb = await _exercise_detail_payload(ex, state, with_info=not has_images)
    await callback.message.answer(text, reply_markup=kb, parse_mode="HTML")
    await callback.answer()


async def _exm_finish_new_exercise_name(answerer, state: FSMContext, user_id: int, name: str):
    data = await state.get_data()
    group_id = data.get("exm_group_id")
    if group_id is None:
        # Reached from "📋 Все", where no group is selected — ask for it now that
        # the name is known, instead of refusing to offer creation at all.
        await state.update_data(exm_new_name=name)
        await state.set_state(ExerciseManage.new_exercise_group)
        groups = await db.list_muscle_groups(user_id)
        kb = keyboards.groups_keyboard(
            groups, prefix="exmnewgrp", extra_buttons=[(i18n.t("btn.cancel"), "exm:cancel")]
        )
        await answerer.answer(
            i18n.t("exercises.name.pick_group", name=escape(name)), reply_markup=kb, parse_mode="HTML"
        )
        return
    # create_exercise переиспользует строку с таким же именем, в том числе
    # архивную, и возвращает её из архива — это правильно (иначе история
    # разошлась бы на два упражнения), но молча выглядит так, будто «новое»
    # упражнение почему-то приехало с чужим прошлым.
    revived = await db.find_exercise_by_display_name(user_id, db.build_display_name(name))
    was_archived = bool(revived and revived["is_archived"])
    # Во встроенной «Кардио» своё упражнение сразу меряется временем.
    ex_id = await db.create_exercise(
        user_id, name, group_id, measure=await db.measure_for_new_exercise(group_id)
    )
    await state.update_data(exm_exercise_id=ex_id)
    await state.set_state(ExerciseManage.picking_exercise)
    ex = await db.get_exercise(ex_id)
    text, kb = await _exercise_detail_payload(ex, state, bodyweight_toggle=await _bodyweight_editable(ex))
    if was_archived:
        text = i18n.t("exercises.name.revived") + "\n\n" + text
    await answerer.answer(text, reply_markup=kb, parse_mode="HTML")


def _suspicious_name_reason(name: str) -> str | None:
    """None if `name` looks like a plausible exercise name; otherwise a short
    phrase for the "are you sure?" prompt explaining why it doesn't — either a
    stray message (too long) or something with no letters at all ("50 12", a
    logged set typed while the bot was waiting for a name instead)."""
    if len(name) > config.SUSPICIOUS_EXERCISE_NAME_LENGTH:
        return i18n.t("exercises.name_reason.too_long", n=len(name))
    if not any(ch.isalpha() for ch in name):
        return i18n.t("exercises.name_reason.no_letters")
    return None


@router.message(StateFilter(ExerciseManage.creating_exercise_name), F.text)
async def exm_new_exercise_name_entered(message: Message, state: FSMContext):
    name = message.text.strip()
    if not name:
        await message.reply(i18n.t("exercises.name.empty"))
        return
    reason = _suspicious_name_reason(name)
    if reason:
        await state.update_data(exm_pending_long_name=name)
        kb = keyboards.yes_no_keyboard(
            yes_cb="exm:longname:yes", no_cb="exm:longname:no",
            yes_text=i18n.t("exercises.btn.confirm_create"), no_text=i18n.t("exercises.btn.retype"),
        )
        await message.reply(
            i18n.t("exercises.name.confirm_create", name=escape(name), reason=reason),
            reply_markup=kb, parse_mode="HTML",
        )
        return
    await _exm_finish_new_exercise_name(message, state, message.from_user.id, name)


@router.callback_query(StateFilter(ExerciseManage.creating_exercise_name), F.data == "exm:longname:yes")
async def exm_new_exercise_longname_confirmed(callback: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    name = data.get("exm_pending_long_name")
    if not name:
        await callback.answer(i18n.t("exercises.name.lost_retype"), show_alert=True)
        return
    await state.update_data(exm_pending_long_name=None)
    with suppress(TelegramBadRequest):
        await callback.message.delete()
    await _exm_finish_new_exercise_name(callback.message, state, callback.from_user.id, name)
    await callback.answer()


@router.callback_query(StateFilter(ExerciseManage.creating_exercise_name), F.data == "exm:longname:no")
async def exm_new_exercise_longname_declined(callback: CallbackQuery, state: FSMContext):
    await state.update_data(exm_pending_long_name=None)
    with suppress(TelegramBadRequest):
        await callback.message.delete()
    await callback.message.answer(
        i18n.t("exercises.new.prompt_with_templates"),
        reply_markup=keyboards.new_exercise_entry_keyboard("exm"),
    )
    await callback.answer()


@router.callback_query(
    StateFilter(ExerciseManage.new_exercise_group), F.data.startswith("exmnewgrp:grp:")
)
async def exm_new_exercise_group_picked(callback: CallbackQuery, state: FSMContext):
    group_id = int(callback.data.split(":")[2])
    data = await state.get_data()
    name = data.get("exm_new_name")
    if not name:
        await callback.answer(i18n.t("exercises.name.lost_restart"), show_alert=True)
        await show_exercise_groups(callback, state)
        return
    ex_id = await db.create_exercise(
        callback.from_user.id, name, group_id, measure=await db.measure_for_new_exercise(group_id)
    )
    await state.update_data(exm_exercise_id=ex_id, exm_new_name=None)
    await state.set_state(ExerciseManage.picking_exercise)
    ex = await db.get_exercise(ex_id)
    text, kb = await _exercise_detail_payload(ex, state, bodyweight_toggle=await _bodyweight_editable(ex))
    await ui.safe_edit(callback, text, reply_markup=kb, parse_mode="HTML")
    await callback.answer()


@router.callback_query(F.data.startswith("exm:archivegrpask:"))
async def exm_archive_group_confirm(callback: CallbackQuery, state: FSMContext):
    group_id = int(callback.data.split(":")[2])
    group = await db.get_muscle_group(group_id)
    if group is None or group["user_id"] != callback.from_user.id:
        await callback.answer(i18n.t("exercises.group.cant_archive"), show_alert=True)
        return
    kb = keyboards.yes_no_keyboard(
        yes_cb=f"exm:archivegrpyes:{group_id}",
        no_cb="exm:backlist",
        yes_text=i18n.t("exercises.btn.archive_yes"),
        no_text=i18n.t("btn.cancel"),
    )
    await ui.safe_edit(
        callback,
        i18n.t("exercises.group.archive_confirm", group=escape(_group_display_name(group["name"]))),
        reply_markup=kb,
    )
    await callback.answer()


@router.callback_query(F.data.startswith("exm:archivegrpyes:"))
async def exm_archive_group(callback: CallbackQuery, state: FSMContext):
    group_id = int(callback.data.split(":")[2])
    group = await db.get_muscle_group(group_id)
    if group is None or group["user_id"] != callback.from_user.id:
        await callback.answer(i18n.t("exercises.group.cant_archive"), show_alert=True)
        return
    await db.archive_muscle_group(group_id)
    await callback.answer(i18n.t("exercises.group.archived"))
    await show_exercise_groups(callback, state)


def _exercise_info_text(ex, with_created: bool = True, group_name: str | None = None) -> str:
    # The name is the card's heading, not a labelled field — a "Name:" in front
    # of it only says what is already obvious from it being first and bold.
    info = [f"<b>{escape(ex['name'])}</b>"]
    if group_name:
        info.append(i18n.t("exercises.info.group", group=escape(_group_display_name(group_name))))
    if ex["equipment"]:
        info.append(i18n.t("exercises.info.equipment", equipment=ex["equipment"]))
    if ex["unilateral"]:
        info.append(i18n.t("exercises.info.unilateral"))
    if ex["attachment"]:
        info.append(i18n.t("exercises.info.attachment", attachment=ex["attachment"]))
    if with_created:
        # format_date_ru — уже локализованный формат (i18n.t внутри), несмотря
        # на имя: «06.08.2026 (чт)» по-русски, «06.08.2026 (Thu)» по-английски.
        created = dt.datetime.fromisoformat(ex["created_at"])
        info.append(i18n.t("exercises.info.created", date=formatting.format_date_ru(created)))
    description = exercise_descriptions.effective_description(ex)
    if description:
        info.append(f"\n{escape(description)}")
    return "\n".join(info)


async def _exercise_group_name(ex) -> str | None:
    if not ex["primary_group_id"]:
        return None
    group = await db.get_muscle_group(ex["primary_group_id"])
    return group["name"] if group else None


async def _send_template_preview(
    message, template, text: str, kb, images: list[str], confirm_kb=None
) -> None:
    """Предпросмотр шаблона: ОБЕ позиции упражнения плюс кнопки.

    Раньше отправлялось images[0] — одна картинка из двух, вторая молча
    выбрасывалась. Причина была техническая: у медиагруппы не может быть
    инлайн-клавиатуры, а тут нужны «Добавить» и «Назад», поэтому брали
    answer_photo, который держит и то и другое, но показывает один кадр. Для
    упражнения это половина смысла: пара — начальное и конечное положение, и
    без второго кадра не видно самого движения.

    Решение то же, каким уже сделана карточка упражнения (см.
    _send_exercise_images и _render_exercise_card): картинки уходят
    медиагруппой с описанием в подписи (она уже есть на первом кадре), а
    кнопки — следующим сообщением. Там раньше дублировалось название
    упражнения — читалось как вторая, не связанная карточка. Вместо этого
    короткий вопрос «Добавить?», и `confirm_kb` (см. keyboards.
    template_preview_keyboard(as_question=True)) отвечает ему кнопками
    «Да»/«Назад», а не переспрашивает названием действия.
    """
    # Клип, когда он снят, ещё и снимает саму развилку: у анимации, в отличие
    # от медиагруппы, клавиатура своя, поэтому предпросмотр снова умещается
    # в одно сообщение — как было до пары кадров.
    clip = exercise_media.get_animation(exercise_media.catalog_key(template))
    if clip:
        sent = await message.answer_animation(
            exercise_media.cached_file_id(clip) or FSInputFile(clip),
            caption=formatting.clamp_caption(text),
            reply_markup=kb,
            parse_mode="HTML",
        )
        animation = getattr(sent, "animation", None)
        exercise_media.remember_file_id(clip, getattr(animation, "file_id", None))
        return
    if not images:
        await message.answer(text, reply_markup=kb, parse_mode="HTML")
        return
    if len(images) == 1:
        await message.answer_photo(
            FSInputFile(images[0]), caption=text, reply_markup=kb, parse_mode="HTML"
        )
        return
    media = [
        InputMediaPhoto(
            media=FSInputFile(path),
            caption=formatting.clamp_caption(text) if i == 0 else None,
            parse_mode="HTML" if i == 0 else None,
        )
        for i, path in enumerate(images)
    ]
    await message.answer_media_group(media)
    await message.answer(
        i18n.t("workout.template_confirm_add"), reply_markup=confirm_kb or kb, parse_mode="HTML"
    )


async def _exercise_detail_payload(
    ex, state: FSMContext, with_info: bool = True, bodyweight_toggle: bool = False
):
    """_exercise_detail_view with the exercise's group name looked up for it and
    "⬅️ Назад" pointed wherever this card was actually reached from: closing it
    to reveal the AI-тренер reply underneath (from the AI chat), returning to
    that exercise's progress chart (opened via "📋 Карточка упражнения" on a
    progress screen — exm_from_progress carries that screen's origin token),
    or the exercises list otherwise."""
    data = await state.get_data()
    progress_origin = data.get("exm_from_progress")
    if data.get("exm_from_ai"):
        back_cb = "ai:closecard"
    elif progress_origin is not None:
        back_cb = f"prog:ex:{ex['id']}:{progress_origin}"
    else:
        back_cb = "exm:backlist"
    return _exercise_detail_view(
        ex, with_info=with_info, group_name=await _exercise_group_name(ex), back_cb=back_cb,
        bodyweight_toggle=bodyweight_toggle,
    )


def _exercise_detail_view(
    ex,
    with_info: bool = True,
    group_name: str | None = None,
    back_cb: str = "exm:backlist",
    bodyweight_toggle: bool = False,
):
    """bodyweight_toggle — карточка сразу после создания своего упражнения:
    сверху переключатель «⚖️ Своим весом» (по умолчанию выключен) и подсказка,
    зачем он. Дальше тот же переключатель живёт в «✏️ Редактировать»."""
    b = InlineKeyboardBuilder()
    if bodyweight_toggle:
        b.button(**_bodyweight_button(ex, "new"))
        b.button(**_cardio_button(ex, "new"))
    b.button(text=i18n.t("exercises.btn.progress"), callback_data=f"prog:ex:{ex['id']}:m")
    b.button(text=i18n.t("exercises.btn.edit"), callback_data=f"exm:editmenu:{ex['id']}")
    b.button(text=i18n.t("exercises.btn.share"), callback_data=f"share:ex:{ex['id']}")
    b.button(text=i18n.t("exercises.btn.archive_ex"), callback_data=f"exm:archiveask:{ex['id']}")
    # «🔁 Альтернативы» — только если у упражнения есть соседи по семейству каталога
    # (exercise_alternatives): своему упражнению не из каталога замен мы не
    # знаем, и кнопка вела бы в пустой экран.
    can_swap = bool(exercise_alternatives.alternatives_for(exercise_media.catalog_key(ex)))
    if can_swap:
        b.button(text=i18n.t("btn.swap"), callback_data=f"exm:alt:{ex['id']}")
    b.button(text=i18n.t("btn.back"), callback_data=back_cb)
    if bodyweight_toggle:
        b.adjust(1, 1, 2, 2, 1)
    else:
        b.adjust(2, 2, 1)
    # Even when the details went out as a photo caption, the button screen keeps
    # the name: the photo can scroll out of view, and a bare "Manage:" doesn't
    # say which exercise the buttons act on.
    text = (
        _exercise_info_text(ex, group_name=group_name)
        if with_info
        else f"<b>{escape(ex['display_name'])}</b>\n{i18n.t('exercises.manage_hint')}"
    )
    if bodyweight_toggle:
        text += "\n\n" + i18n.t("exercises.new.bodyweight_hint")
        text += "\n" + i18n.t("exercises.new.cardio_hint")
    return text, b.as_markup()


def _is_bodyweight(ex) -> bool:
    """Галка «Своим весом» стоит — тот же признак, что у PATCH /v1/exercises."""
    return (ex["bodyweight_load"] or "none") != "none"


def _bodyweight_button(ex, origin: str) -> dict:
    """Переключатель «⚖️ Своим весом»; origin — какой экран перерисовать после
    нажатия: «new» — карточка нового упражнения, «edit» — меню правки."""
    key = "exercises.btn.bodyweight_on" if _is_bodyweight(ex) else "exercises.btn.bodyweight_off"
    return {"text": i18n.t(key), "callback_data": f"exm:bw:{ex['id']}:{origin}"}


def _cardio_button(ex, origin: str) -> dict:
    """Переключатель «🏃 Кардио» — время и дистанция вместо веса и повторов
    (`measure` в /v1); origin — как у _bodyweight_button."""
    key = "exercises.btn.cardio_on" if seed_data.is_cardio(ex) else "exercises.btn.cardio_off"
    return {"text": i18n.t(key), "callback_data": f"exm:cardio:{ex['id']}:{origin}"}


@router.callback_query(F.data.startswith("exm:cardio:"))
async def exm_toggle_cardio(callback: CallbackQuery, state: FSMContext):
    """«🏃 Кардио» у своего упражнения: та же запись, что `measure` у
    POST/PATCH /v1/exercises (db.set_exercise_measure). С подходами тип не
    меняется — подходы пришлось бы переписывать."""
    _, _, raw_id, origin = callback.data.split(":")
    ex = await db.get_exercise(int(raw_id))
    if ex is None or ex["user_id"] != callback.from_user.id:
        await ui.alert_exercise_not_found(callback)
        return
    cardio = not seed_data.is_cardio(ex)
    if not await db.set_exercise_measure(ex["id"], seed_data.MEASURE_CARDIO if cardio else None):
        await callback.answer(i18n.t("api.error.measure_has_sets"), show_alert=True)
        return
    ex = await db.get_exercise(ex["id"])
    await state.set_state(ExerciseManage.picking_exercise)
    if origin == "new":
        text, kb = await _exercise_detail_payload(ex, state, bodyweight_toggle=True)
    else:
        text, kb = await _exercise_edit_menu_payload(ex)
    await ui.safe_edit(callback, text, reply_markup=kb, parse_mode="HTML")
    await callback.answer(i18n.t("exercises.cardio_toast_on" if cardio else "exercises.cardio_toast_off"))


async def _bodyweight_editable(ex) -> bool:
    """Галку можно ставить только своему упражнению: у копии каталога режим
    «своим весом» задан каталогом (db.is_catalog_exercise) — как в /v1."""
    return not await db.is_catalog_exercise(ex)


def _exercise_edit_menu_keyboard(ex, bodyweight_editable: bool = False) -> InlineKeyboardMarkup:
    """The "✏️ Edit" drill-down: renaming, changing group, description and
    photo are all edits — grouping them behind one button keeps the card
    itself down to Progress/Edit/Archive/Back. Same ✏️ on all four (they're
    all "edit this field"), two per row; "Delete photo" keeps its own 🗑,
    same as elsewhere in the app, since it's a delete, not an edit."""
    if ex["description"]:
        description_label = i18n.t("exercises.btn.edit_description")
    elif exercise_descriptions.catalog_description(ex):
        # A template default is already shown above — this writes a personal
        # override, so "Add" (as if nothing were there) would be misleading.
        description_label = i18n.t("exercises.btn.own_description")
    else:
        description_label = i18n.t("exercises.btn.description")
    b = InlineKeyboardBuilder()
    b.button(text=i18n.t("exercises.btn.name"), callback_data=f"exm:editname:{ex['id']}")
    b.button(text=i18n.t("exercises.btn.group"), callback_data=f"exm:editgroup:{ex['id']}")
    b.button(text=description_label, callback_data=f"exm:editdesc:{ex['id']}")
    b.button(text=i18n.t("exercises.btn.photo"), callback_data=f"exm:addphoto:{ex['id']}")
    b.button(text=i18n.t("exercises.btn.merge"), callback_data=f"exm:mergestart:{ex['id']}")
    # «⧉ Сделать копию» — рядом с «Объединить»: обе про отношения этого
    # упражнения с другими (db.copy_exercise / db.merge_exercises).
    b.button(text=i18n.t("exercises.btn.copy"), callback_data=f"exm:copystart:{ex['id']}")
    # Не по одной колонке, а «есть ли фото вообще» (exercise_photos.has_photo):
    # у фото, приехавшего из приложения, file_id пустой, но удалять там есть что.
    if exercise_photos.has_photo(ex):
        b.button(text=i18n.t("exercises.btn.delete_photo"), callback_data=f"exm:delphotoask:{ex['id']}")
    # Картинки техники каталога: убрать у вариации или вернуть — та же запись,
    # что `media_hidden` у PATCH /v1/exercises/{id}. Только где есть что убирать.
    if exercise_media.has_catalog_media(ex):
        key = "exercises.btn.media_off" if exercise_media.media_hidden(ex) else "exercises.btn.media_on"
        b.button(text=i18n.t(key), callback_data=f"exm:media:{ex['id']}")
    if bodyweight_editable:
        b.button(**_bodyweight_button(ex, "edit"))
        b.button(**_cardio_button(ex, "edit"))
    b.button(text=i18n.t("btn.back"), callback_data=f"exm:ex:{ex['id']}")
    # Дальше по одной в ряд: «Удалить фото», «Своим весом», «Назад» — что есть.
    b.adjust(2, 2, 2, 1)
    return b.as_markup()


async def _exercise_edit_menu_payload(ex):
    """Same info text as the card, but with the edit-submenu keyboard — what
    "✏️ Редактировать" swaps to, and where every edit's "❌ Отмена" now returns
    (see exm:editmenu: callers below) instead of the full card."""
    group_name = await _exercise_group_name(ex)
    kb = _exercise_edit_menu_keyboard(ex, bodyweight_editable=await _bodyweight_editable(ex))
    return _exercise_info_text(ex, group_name=group_name), kb


@router.callback_query(F.data.startswith("exm:bw:"))
async def exm_toggle_bodyweight(callback: CallbackQuery, state: FSMContext):
    """«⚖️ Своим весом» — та же галка, что `bodyweight` у POST/PATCH
    /v1/exercises, и та же запись (db.set_exercise_bodyweight): вес у такого
    упражнения не вводится, подход — только повторы (seed_data.is_reps_only)."""
    _, _, raw_id, origin = callback.data.split(":")
    ex = await db.get_exercise(int(raw_id))
    if ex is None or ex["user_id"] != callback.from_user.id:
        await ui.alert_exercise_not_found(callback)
        return
    if not await _bodyweight_editable(ex):
        await callback.answer(i18n.t("api.error.bodyweight_not_editable"), show_alert=True)
        return
    bodyweight = not _is_bodyweight(ex)
    await db.set_exercise_bodyweight(ex["id"], bodyweight)
    ex = await db.get_exercise(ex["id"])
    await state.set_state(ExerciseManage.picking_exercise)
    if origin == "new":
        text, kb = await _exercise_detail_payload(ex, state, bodyweight_toggle=True)
    else:
        text, kb = await _exercise_edit_menu_payload(ex)
    await ui.safe_edit(callback, text, reply_markup=kb, parse_mode="HTML")
    toast = "exercises.bodyweight_toast_on" if bodyweight else "exercises.bodyweight_toast_off"
    await callback.answer(i18n.t(toast))


@router.callback_query(F.data.startswith("exm:media:"))
async def exm_toggle_media(callback: CallbackQuery, state: FSMContext):
    """«🖼 Картинки техники»: убрать клип и кадры каталога у этого упражнения
    или вернуть их (db.set_exercise_media_hidden, как PATCH `media_hidden`)."""
    ex = await db.get_exercise(int(callback.data.split(":")[2]))
    if ex is None or ex["user_id"] != callback.from_user.id:
        await ui.alert_exercise_not_found(callback)
        return
    hidden = not exercise_media.media_hidden(ex)
    await db.set_exercise_media_hidden(ex["id"], hidden)
    ex = await db.get_exercise(ex["id"])
    await state.set_state(ExerciseManage.picking_exercise)
    text, kb = await _exercise_edit_menu_payload(ex)
    await ui.safe_edit(callback, text, reply_markup=kb, parse_mode="HTML")
    await callback.answer(i18n.t("exercises.media_toast_off" if hidden else "exercises.media_toast_on"))


@router.callback_query(F.data.startswith("exm:editmenu:"))
async def exm_edit_menu(callback: CallbackQuery, state: FSMContext):
    ex_id = int(callback.data.split(":")[2])
    ex = await db.get_exercise(ex_id)
    if ex is None or ex["user_id"] != callback.from_user.id:
        await ui.alert_exercise_not_found(callback)
        return
    # Also reachable as a "❌ Отмена" target from editing_name/editing_group/
    # editing_description/awaiting_photo — reset out of whichever of those got
    # us here, or a later typed message would be mistaken for another attempt.
    await state.set_state(ExerciseManage.picking_exercise)
    text, kb = await _exercise_edit_menu_payload(ex)
    await ui.safe_edit(callback, text, reply_markup=kb, parse_mode="HTML")
    await callback.answer()


async def _send_exercise_images(message: Message, ex, state: FSMContext) -> bool:
    """Sends the exercise's reference photo(s) with the exercise info as
    caption. A user-uploaded custom photo takes priority over the bundled
    demo photos. Returns whether any were sent."""
    await _clear_exercise_media(message.bot, message.chat.id, state)
    group_name = await _exercise_group_name(ex)
    # Ссылка в Telegram, а если её нет — файл с диска (exercise_photos.
    # telegram_input): фото могло приехать из приложения или пережить смену
    # токена бота. Полученный file_id запоминаем, чтобы заливка файла была
    # ровно одна на фото.
    custom_photo = exercise_photos.telegram_input(ex)
    if custom_photo is not None:
        sent = await message.answer_photo(
            custom_photo,
            caption=formatting.clamp_caption(_exercise_info_text(ex, group_name=group_name)),
            parse_mode="HTML",
        )
        await exercise_photos.remember_sent_file_id(ex, sent)
        await state.update_data(exm_media_msg_ids=[sent.message_id])
        return True
    clip = exercise_media.get_animation_for(ex)
    if clip:
        sent = await message.answer_animation(
            exercise_media.cached_file_id(clip) or FSInputFile(clip),
            caption=formatting.clamp_caption(_exercise_info_text(ex, group_name=group_name)),
            parse_mode="HTML",
        )
        animation = getattr(sent, "animation", None)
        exercise_media.remember_file_id(clip, getattr(animation, "file_id", None))
        await state.update_data(exm_media_msg_ids=[sent.message_id])
        return True
    # Чей выбор «Картинки упражнений» — хозяина упражнения, то есть того, кто
    # открыл свою карточку (message здесь — сообщение бота, его from_user — бот).
    images = exercise_media.get_images_for(ex, await exercise_media.image_style(ex["user_id"]))
    if not images:
        return False
    if len(images) == 1:
        # Один кадр (статика, exercise_media.SINGLE_FRAME): альбом из одной
        # картинки Telegram не принимает.
        sent = await message.answer_photo(
            FSInputFile(images[0]),
            caption=formatting.clamp_caption(_exercise_info_text(ex, group_name=group_name)),
            parse_mode="HTML",
        )
        await state.update_data(exm_media_msg_ids=[sent.message_id])
        return True
    media = [
        InputMediaPhoto(
            media=FSInputFile(images[0]),
            caption=formatting.clamp_caption(_exercise_info_text(ex, group_name=group_name)),
            parse_mode="HTML",
        )
    ]
    media += [InputMediaPhoto(media=FSInputFile(p)) for p in images[1:]]
    sent = await message.answer_media_group(media)
    await state.update_data(exm_media_msg_ids=[m.message_id for m in sent])
    return True


async def send_exercise_card(message: Message, state: FSMContext, user_id: int, ex_id: int) -> bool:
    """Posts the exercise card as a new message instead of editing one in place.

    Used from screens that must survive the jump — the AI-trainer chat, where
    editing would swallow the answer the exercise was mentioned in. Returns
    False if the exercise isn't the user's (or is gone).
    """
    ex = await db.get_exercise(ex_id)
    if ex is None or ex["user_id"] != user_id:
        return False
    await state.set_state(ExerciseManage.picking_exercise)
    await state.update_data(exm_exercise_id=ex_id)
    has_images = await _send_exercise_images(message, ex, state)
    text, kb = await _exercise_detail_payload(ex, state, with_info=not has_images)
    await message.answer(text, reply_markup=kb, parse_mode="HTML")
    return True


async def _render_exercise_card(callback: CallbackQuery, state: FSMContext, ex_id: int) -> None:
    ex = await db.get_exercise(ex_id)
    if ex is None or ex["user_id"] != callback.from_user.id:
        await ui.alert_exercise_not_found(callback)
        return
    await state.update_data(exm_exercise_id=ex_id)
    has_images = await _send_exercise_images(callback.message, ex, state)
    text, kb = await _exercise_detail_payload(ex, state, with_info=not has_images)
    await ui.safe_edit(callback, text, reply_markup=kb, parse_mode="HTML")
    await callback.answer()


@router.callback_query(
    StateFilter(
        ExerciseManage.picking_exercise, ExerciseManage.editing_name,
        ExerciseManage.editing_group, ExerciseManage.editing_description,
        ExerciseManage.awaiting_photo, ExerciseManage.copying_name,
    ),
    F.data.startswith("exm:ex:"),
)
async def exm_pick_exercise(callback: CallbackQuery, state: FSMContext):
    ex_id = int(callback.data.split(":")[2])
    await state.set_state(ExerciseManage.picking_exercise)
    await _render_exercise_card(callback, state, ex_id)


@router.callback_query(F.data.startswith("exm:alt:"))
async def exm_alternatives(callback: CallbackQuery, state: FSMContext):
    """«🔁 Альтернативы» в карточке: чем заменить упражнение (exercise_alternatives —
    те же семейства, что у приложения). Своё — открывает его карточку
    (exm:ex), ещё не добавленное — заводит копию и открывает её (exm:tpladd,
    тот же путь, что «➕ Добавить» в каталоге)."""
    ex_id = int(callback.data.split(":")[2])
    ex = await db.get_exercise(ex_id)
    if ex is None or ex["user_id"] != callback.from_user.id:
        await ui.alert_exercise_not_found(callback)
        return
    alternatives = await exercise_alternatives.for_exercise(callback.from_user.id, ex)
    if not alternatives:
        await callback.answer(i18n.t("exercises.alternatives.empty", name=ex["display_name"]), show_alert=True)
        return
    await state.set_state(ExerciseManage.picking_exercise)
    await state.update_data(exm_exercise_id=ex_id)
    await _clear_exercise_media(callback.bot, callback.message.chat.id, state)
    kb = keyboards.exercise_alternatives_keyboard(
        alternatives, own_cb="exm:ex:{}", template_cb="exm:tpladd:{}", back_cb=f"exm:ex:{ex_id}",
    )
    text = i18n.t("exercises.alternatives.title", name=escape(ex["display_name"]))
    await ui.safe_edit(callback, text, reply_markup=kb, parse_mode="HTML")
    await callback.answer()


@router.callback_query(StateFilter(ExerciseManage.picking_exercise), F.data.startswith("exm:addphoto:"))
async def exm_add_photo(callback: CallbackQuery, state: FSMContext):
    ex_id = int(callback.data.split(":")[2])
    ex = await db.get_exercise(ex_id)
    if ex is None or ex["user_id"] != callback.from_user.id:
        await ui.alert_exercise_not_found(callback)
        return
    await state.update_data(exm_exercise_id=ex_id)
    await state.set_state(ExerciseManage.awaiting_photo)
    await ui.safe_edit(
        callback,
        i18n.t("exercises.photo.prompt"),
        reply_markup=keyboards.cancel_keyboard(f"exm:editmenu:{ex_id}"),
    )
    await callback.answer()


@router.message(StateFilter(ExerciseManage.awaiting_photo))
async def exm_photo_entered(message: Message, state: FSMContext):
    if not message.photo:
        await message.reply(i18n.t("exercises.photo.need_photo"))
        return
    data = await state.get_data()
    ex_id = data["exm_exercise_id"]
    file_id = message.photo[-1].file_id
    # Кроме ссылки сохраняем сам файл: ссылка живёт до смены токена бота, и
    # приложению она вообще ни о чём не говорит (см. exercise_photos.py).
    # Скачивание могло не дойти — тогда остаётся хотя бы ссылка, и перенос
    # доделает backfill_from_telegram на следующем старте: фото в боте важнее,
    # чем фото в приложении прямо сейчас.
    local_name = None
    try:
        buf = await message.bot.download(file_id)
        local_name = exercise_photos.save(ex_id, buf.read(), exercise_photos.TELEGRAM_EXTENSION)
    except Exception:
        logger.warning("failed to store exercise %s photo on disk", ex_id, exc_info=True)
    await db.set_exercise_photo(ex_id, file_id, local_name)
    await state.set_state(ExerciseManage.picking_exercise)
    ex = await db.get_exercise(ex_id)
    has_images = await _send_exercise_images(message, ex, state)
    text, kb = await _exercise_detail_payload(ex, state, with_info=not has_images)
    await message.answer(text, reply_markup=kb, parse_mode="HTML")


@router.callback_query(StateFilter(ExerciseManage.picking_exercise), F.data.startswith("exm:delphotoask:"))
async def exm_delete_photo_confirm(callback: CallbackQuery, state: FSMContext):
    ex_id = int(callback.data.split(":")[2])
    ex = await db.get_exercise(ex_id)
    if ex is None or ex["user_id"] != callback.from_user.id or not exercise_photos.has_photo(ex):
        await ui.alert_exercise_not_found(callback)
        return
    kb = keyboards.yes_no_keyboard(
        yes_cb=f"exm:delphotoyes:{ex_id}",
        no_cb=f"exm:editmenu:{ex_id}",
        yes_text=i18n.t("btn.delete"),
        no_text=i18n.t("btn.cancel"),
    )
    await ui.safe_edit(callback, i18n.t("exercises.photo.delete_confirm", name=escape(ex["name"])), reply_markup=kb)
    await callback.answer()


@router.callback_query(StateFilter(ExerciseManage.picking_exercise), F.data.startswith("exm:delphotoyes:"))
async def exm_delete_photo(callback: CallbackQuery, state: FSMContext):
    ex_id = int(callback.data.split(":")[2])
    ex = await db.get_exercise(ex_id)
    if ex is None or ex["user_id"] != callback.from_user.id:
        await ui.alert_exercise_not_found(callback)
        return
    await db.delete_exercise_photo(ex_id)
    await callback.answer(i18n.t("exercises.photo.removed"))
    ex = await db.get_exercise(ex_id)
    has_images = await _send_exercise_images(callback.message, ex, state)
    text, kb = await _exercise_detail_payload(ex, state, with_info=not has_images)
    await callback.message.answer(text, reply_markup=kb, parse_mode="HTML")


def _merge_target_keyboard(source_id: int, candidates) -> InlineKeyboardMarkup:
    b = InlineKeyboardBuilder()
    items = [(f"exm:mergepick:{ex['id']}", ex["display_name"]) for ex in candidates if ex["id"] != source_id]
    for row in keyboards.named_buttons(items):
        b.row(*row)
    b.row(InlineKeyboardButton(text=i18n.t("btn.cancel"), callback_data=f"exm:editmenu:{source_id}"))
    return b.as_markup()


# Сколько своих упражнений показать в списке «с чем объединить» до поиска.
_MERGE_LIST_LIMIT = 20


@router.callback_query(F.data.startswith("exm:mergestart:"))
async def exm_merge_start(callback: CallbackQuery, state: FSMContext):
    ex_id = int(callback.data.split(":")[2])
    ex = await db.get_exercise(ex_id)
    if ex is None or ex["user_id"] != callback.from_user.id:
        await ui.alert_exercise_not_found(callback)
        return
    await state.update_data(exm_merge_source_id=ex_id)
    await state.set_state(ExerciseManage.picking_merge_target)
    # Пустой запрос — свои упражнения сразу, а не пустой экран, на котором
    # нужно угадывать, что набрать (search_exercises на пустую строку не
    # отвечал ничем).
    candidates = (await db.list_user_exercises(callback.from_user.id))[:_MERGE_LIST_LIMIT]
    text = i18n.t("exercises.merge.pick_target", name=escape(ex["display_name"]))
    await ui.safe_edit(callback, text, reply_markup=_merge_target_keyboard(ex_id, candidates), parse_mode="HTML")
    await callback.answer()


@router.message(StateFilter(ExerciseManage.picking_merge_target), F.text)
async def exm_merge_search_text(message: Message, state: FSMContext):
    query = message.text.strip()
    if not query:
        return
    data = await state.get_data()
    source_id = data["exm_merge_source_id"]
    candidates = await db.search_exercises(message.from_user.id, query)
    candidates = [ex for ex in candidates if ex["id"] != source_id]
    text = (
        i18n.t("exercises.search.results", query=escape(query)) if candidates
        else i18n.t("exercises.search.empty", query=escape(query))
    )
    await message.answer(text, reply_markup=_merge_target_keyboard(source_id, candidates))


@router.callback_query(StateFilter(ExerciseManage.picking_merge_target), F.data.startswith("exm:mergepick:"))
async def exm_merge_pick(callback: CallbackQuery, state: FSMContext):
    target_id = int(callback.data.split(":")[2])
    data = await state.get_data()
    source_id = data.get("exm_merge_source_id")
    source = await db.get_exercise(source_id) if source_id else None
    target = await db.get_exercise(target_id)
    if source is None or target is None or target["user_id"] != callback.from_user.id:
        await ui.alert_exercise_not_found(callback)
        return
    kb = keyboards.yes_no_keyboard(
        yes_cb=f"exm:mergeyes:{target_id}",
        no_cb=f"exm:mergestart:{source_id}",
        yes_text=i18n.t("exercises.btn.merge_confirm"),
        no_text=i18n.t("btn.cancel"),
    )
    await ui.safe_edit(
        callback,
        i18n.t(
            "exercises.merge.confirm",
            source=escape(source["display_name"]), target=escape(target["display_name"]),
        ),
        reply_markup=kb,
    )
    await callback.answer()


@router.callback_query(StateFilter(ExerciseManage.picking_merge_target), F.data.startswith("exm:mergeyes:"))
async def exm_merge_confirm(callback: CallbackQuery, state: FSMContext):
    target_id = int(callback.data.split(":")[2])
    data = await state.get_data()
    source_id = data.get("exm_merge_source_id")
    if source_id is None:
        await ui.alert_exercise_not_found(callback)
        return
    source = await db.get_exercise(source_id)
    journal: dict = {}
    outcome = await db.merge_exercises(
        callback.from_user.id, keep_id=target_id, drop_id=source_id, journal_out=journal,
    )
    if outcome != db.MERGE_OK:
        # Причину называем: «не получилось» — ровно тот ответ, после которого
        # человек жмёт ту же кнопку ещё раз.
        await callback.answer(
            {
                db.MERGE_TARGET_ARCHIVED: i18n.t("exercises.merge.error_archived"),
                db.MERGE_IN_ACTIVE_WORKOUT: i18n.t("exercises.merge.error_active_workout"),
            }.get(outcome, i18n.t("exercises.merge.error_generic")),
            show_alert=True,
        )
        return
    await state.update_data(exm_merge_source_id=None)
    await state.set_state(ExerciseManage.picking_exercise)
    await callback.answer(i18n.t("exercises.merge.done"))
    await _render_exercise_card(callback, state, target_id)
    target = await db.get_exercise(target_id)
    # Итог отдельным сообщением с «Разъединить»: объединение больше не
    # окончательное (журнал — db.exercise_merges), и вернуть всё как было
    # можно тут же, одним нажатием.
    await callback.message.answer(
        i18n.t(
            "exercises.merge.done_undo",
            source=escape(source["display_name"] if source else ""),
            target=escape(target["display_name"]),
        ),
        reply_markup=keyboards.merge_done_keyboard(target_id, journal["merge_id"]),
        parse_mode="HTML",
    )


@router.callback_query(F.data.startswith("exm:unmerge:"))
async def exm_unmerge(callback: CallbackQuery, state: FSMContext):
    """«Разъединить»: вернуть снесённое объединением упражнение и его подходы."""
    merge_id = callback.data.split(":", 2)[2]
    outcome, restored_id, moved = await db.undo_exercise_merge(callback.from_user.id, merge_id)
    if outcome != db.UNMERGE_OK:
        await callback.answer(
            {
                db.UNMERGE_NAME_TAKEN: i18n.t("exercise.unmerge_name_taken"),
                db.UNMERGE_IN_ACTIVE_WORKOUT: i18n.t("exercises.merge.error_active_workout"),
            }.get(outcome, i18n.t("exercise.unmerge_gone")),
            show_alert=True,
        )
        return
    restored = await db.get_exercise(restored_id)
    await ui.safe_edit(
        callback,
        i18n.t("exercise.unmerged", name=escape(restored["display_name"]), n=moved),
        reply_markup=None,
    )
    await callback.answer()


def _copy_option_buttons(b: InlineKeyboardBuilder, options: dict) -> None:
    """Переключатели «брать с собой или нет» под вопросом об имени копии —
    картинки техники (и своё фото) и описание; только то, что у источника
    правда есть (`_copy_options`). Тап — exm:copyopt, выбор живёт в FSM до
    имени и уходит в db.copy_exercise / copy_template_exercise."""
    if options.get("has_media"):
        key = "exercises.btn.copy_media_keep" if options.get("keep_media", True) else "exercises.btn.copy_media_drop"
        b.button(text=i18n.t(key), callback_data="exm:copyopt:media")
    if options.get("has_description"):
        key = "exercises.btn.copy_desc_keep" if options.get("keep_description", True) else "exercises.btn.copy_desc_drop"
        b.button(text=i18n.t(key), callback_data="exm:copyopt:desc")


def _copy_prompt_keyboard(ex_id: int, options: dict | None = None) -> InlineKeyboardMarkup:
    """Под вопросом об имени копии — переключатели картинок и описания и
    «✖️ Отмена» обратно в карточку. «Оставить как есть» здесь нет и быть не
    может: то же имя запрещено."""
    b = InlineKeyboardBuilder()
    _copy_option_buttons(b, options or {})
    b.button(text=i18n.t("exercises.btn.copy_cancel"), callback_data=f"exm:ex:{ex_id}")
    b.adjust(1)
    return b.as_markup()


def _copy_options(source, *, template: bool) -> dict:
    """Что из картинок и описания у источника копии есть — под это и
    переключатели; по умолчанию всё берём (как было до выбора)."""
    if template:
        has_media = exercise_media.has_catalog_media(source)
        has_description = bool(exercise_descriptions.get_description(source["name"], i18n.get_lang()))
    else:
        has_media = exercise_photos.has_photo(source) or (
            exercise_media.has_catalog_media(source) and not exercise_media.media_hidden(source)
        )
        has_description = bool(source["description"])
    return {
        "has_media": has_media, "has_description": has_description,
        "keep_media": True, "keep_description": True,
    }


async def _copy_keyboard_from_state(state: FSMContext) -> InlineKeyboardMarkup | None:
    data = await state.get_data()
    options = data.get("exm_copy_options") or {}
    if data.get("exm_copy_template_id"):
        return _template_copy_prompt_keyboard(data["exm_copy_template_id"], options)
    if data.get("exm_copy_source_id"):
        return _copy_prompt_keyboard(data["exm_copy_source_id"], options)
    return None


@router.callback_query(StateFilter(ExerciseManage.copying_name), F.data.startswith("exm:copyopt:"))
async def exm_copy_option(callback: CallbackQuery, state: FSMContext):
    """Переключить «картинки / описание: беру или нет» под вопросом об имени
    копии — та же развилка, что `keep_media`/`keep_description` у
    POST /v1/exercises/{id}/copy и /v1/exercise-templates/{id}/copy."""
    which = callback.data.split(":")[2]
    data = await state.get_data()
    options = dict(data.get("exm_copy_options") or {})
    field = {"media": "keep_media", "desc": "keep_description"}.get(which)
    if field is not None:
        options[field] = not options.get(field, True)
        await state.update_data(exm_copy_options=options)
    keyboard = await _copy_keyboard_from_state(state)
    if keyboard is not None:
        with suppress(TelegramBadRequest):
            await callback.message.edit_reply_markup(reply_markup=keyboard)
    await callback.answer()


@router.callback_query(F.data.startswith("exm:copystart:"))
async def exm_copy_start(callback: CallbackQuery, state: FSMContext):
    """«⧉ Сделать копию»: спросить имя копии. Сама копия — db.copy_exercise,
    тот же путь, что у POST /v1/exercises/{id}/copy."""
    ex_id = int(callback.data.split(":")[2])
    ex = await db.get_exercise(ex_id)
    if ex is None or ex["user_id"] != callback.from_user.id:
        await ui.alert_exercise_not_found(callback)
        return
    options = _copy_options(ex, template=False)
    await state.update_data(
        exm_exercise_id=ex_id, exm_copy_source_id=ex_id, exm_copy_template_id=None,
        exm_copy_options=options,
    )
    await state.set_state(ExerciseManage.copying_name)
    await ui.safe_edit(
        callback,
        i18n.t("exercises.copy.prompt", source=escape(ex["name"])),
        reply_markup=_copy_prompt_keyboard(ex_id, options),
        parse_mode="HTML",
    )
    await callback.answer()


@router.callback_query(
    StateFilter(ExerciseManage.creating_exercise_name, ExerciseManage.picking_exercise),
    F.data.startswith("exm:tplcopy:"),
)
async def exm_template_copy_start(callback: CallbackQuery, state: FSMContext):
    """«⧉ Сделать копию» в превью шаблона каталога: тот же вопрос об имени, что
    у копии своего упражнения, но источник — шаблон (db.copy_template_exercise,
    тот же путь, что у POST /v1/exercise-templates/{id}/copy). «✖️ Отмена»
    возвращает в превью шаблона, а не в карточку: своего упражнения ещё нет."""
    template_id = int(callback.data.split(":")[2])
    template = await db.get_exercise(template_id)
    if template is None or not template["is_template"]:
        await callback.answer(i18n.t("exercises.template_not_found"), show_alert=True)
        return
    options = _copy_options(template, template=True)
    await state.update_data(
        exm_copy_source_id=None, exm_copy_template_id=template_id, exm_copy_options=options,
    )
    await state.set_state(ExerciseManage.copying_name)
    await ui.safe_edit(
        callback,
        i18n.t("exercises.copy.prompt", source=escape(_template_display_name(template))),
        reply_markup=_template_copy_prompt_keyboard(template_id, options),
        parse_mode="HTML",
    )
    await callback.answer()


def _template_copy_prompt_keyboard(template_id: int, options: dict | None = None) -> InlineKeyboardMarkup:
    b = InlineKeyboardBuilder()
    _copy_option_buttons(b, options or {})
    b.button(text=i18n.t("exercises.btn.copy_cancel"), callback_data=f"exm:tpl:{template_id}")
    b.adjust(1)
    return b.as_markup()


_COPY_REFUSAL_KEYS = {
    db.COPY_SAME_NAME: "exercises.copy.same_name",
    db.COPY_NAME_TAKEN: "exercises.copy.name_taken",
    db.COPY_NAME_ARCHIVED: "exercises.copy.name_archived",
    db.COPY_EMPTY_NAME: "exercises.name.empty",
}


@router.message(StateFilter(ExerciseManage.copying_name), F.text)
async def exm_copy_name_entered(message: Message, state: FSMContext):
    """Имя копии — своего упражнения (exm_copy_source_id) или шаблона каталога
    (exm_copy_template_id). Проверки имени и отказы одни на оба: сами правила
    в db (_insert_copy), здесь — только какой источник и куда «Отмена»."""
    data = await state.get_data()
    user_id = message.from_user.id
    template_id = data.get("exm_copy_template_id")
    options = data.get("exm_copy_options") or {}
    keep = {
        "keep_media": options.get("keep_media", True),
        "keep_description": options.get("keep_description", True),
    }
    if template_id:
        template = await db.get_exercise(template_id)
        if template is None or not template["is_template"]:
            await state.set_state(ExerciseManage.picking_exercise)
            await message.reply(i18n.t("exercises.template_not_found"))
            return
        source_label = _template_display_name(template)
        keyboard = _template_copy_prompt_keyboard(template_id, options)
    else:
        source_id = data.get("exm_copy_source_id")
        source = await db.get_exercise(source_id) if source_id else None
        if source is None or source["user_id"] != user_id:
            await state.set_state(ExerciseManage.picking_exercise)
            await message.reply(i18n.t("ui.exercise_not_found"))
            return
        source_label = source["name"]
        keyboard = _copy_prompt_keyboard(source_id, options)
    name = formatting.strip_control_chars(message.text or "").strip()
    if not name:
        await message.reply(i18n.t("exercises.name.empty"), reply_markup=keyboard)
        return
    if len(name) > config.MAX_EXERCISE_NAME_LENGTH:
        await message.reply(
            i18n.t("exercises.copy.too_long", max=config.MAX_EXERCISE_NAME_LENGTH),
            reply_markup=keyboard,
        )
        return
    if template_id:
        outcome, new_id = await db.copy_template_exercise(user_id, template_id, name, **keep)
    else:
        outcome, new_id = await db.copy_exercise(user_id, source_id, name, **keep)
    if outcome != db.COPY_OK:
        key = _COPY_REFUSAL_KEYS.get(outcome)
        if key is None:
            await state.set_state(ExerciseManage.picking_exercise)
            await message.reply(
                i18n.t("exercises.template_not_found" if template_id else "ui.exercise_not_found")
            )
            return
        await message.reply(
            i18n.t(key, source=escape(source_label)), reply_markup=keyboard, parse_mode="HTML"
        )
        return
    await state.update_data(exm_copy_source_id=None, exm_copy_template_id=None, exm_copy_options=None)
    copy = await db.get_exercise(new_id)
    await message.answer(
        i18n.t("exercises.copy.done", name=escape(copy["display_name"])), parse_mode="HTML"
    )
    await send_exercise_card(message, state, user_id, new_id)


@router.callback_query(F.data.startswith("prog:card:"))
async def prog_show_exercise_card(callback: CallbackQuery, state: FSMContext):
    """Jump straight to the exercise's management card from its progress screen,
    whatever state/flow got the user to that progress screen in the first place.

    `exm_from_ai` снимается здесь по той же причине, что и в
    show_exercise_groups: флаг означает «карточку открыли из чата тренера, и
    „Назад" должно просто закрыть её, обнажив ответ». После захода в прогресс
    ответа тренера рядом уже нет, а флаг оставался — и «Назад» удаляло
    сообщение, не открывая взамен ничего.

    `exm_from_progress` — обратный маршрут: карточка открыта с экрана
    прогресса, и «Назад» должно вернуть именно туда (тот же origin, что и у
    прогресса), а не в список упражнений — старое поведение теряло человека
    из контекста, в котором он смотрел график.
    """
    parts = callback.data.split(":")
    ex_id = int(parts[2])
    progress_origin = parts[3] if len(parts) > 3 else "all"
    await state.update_data(exm_from_ai=False, exm_from_progress=progress_origin)
    await state.set_state(ExerciseManage.picking_exercise)
    await _render_exercise_card(callback, state, ex_id)


@router.message(StateFilter(ExerciseManage.picking_exercise), F.text)
async def exm_search_text(message: Message, state: FSMContext):
    """Typing while browsing the exercise list searches instead of being silently dropped."""
    query = message.text.strip()
    if not query:
        return
    results, templates, similar = await db.search_with_similar(message.from_user.id, query)
    b = InlineKeyboardBuilder()
    items = [(f"exm:ex:{ex['id']}", ex["display_name"]) for ex in results]
    items += [(f"exm:tpladd:{t['id']}", f"📋 {_template_display_name(t)}") for t in templates]
    for row in keyboards.named_buttons(items):
        b.row(*row)
    b.row(InlineKeyboardButton(text=i18n.t("exercises.btn.new_exercise"), callback_data="exm:newex"))
    b.row(InlineKeyboardButton(text=i18n.t("btn.back"), callback_data="exm:backlist"))
    if similar:
        text = i18n.t("search.similar", query=escape(query))
    elif results or templates:
        text = i18n.t("exercises.search.results", query=escape(query))
    else:
        text = i18n.t("exercises.search.empty", query=escape(query))
    await message.answer(text, reply_markup=b.as_markup(), parse_mode="HTML")


@router.callback_query(F.data.startswith("exm:editname:"))
async def exm_edit_name(callback: CallbackQuery, state: FSMContext):
    ex_id = int(callback.data.split(":")[2])
    ex = await db.get_exercise(ex_id)
    if ex is None or ex["user_id"] != callback.from_user.id:
        await ui.alert_exercise_not_found(callback)
        return
    await state.update_data(exm_exercise_id=ex_id)
    await state.set_state(ExerciseManage.editing_name)
    await ui.safe_edit(
        callback,
        i18n.t("exercises.rename.prompt", name=escape(ex["name"])),
        reply_markup=keyboards.cancel_keyboard(f"exm:editmenu:{ex_id}"),
        parse_mode="HTML",
    )
    await callback.answer()


async def _exm_finish_rename(answerer, state: FSMContext, ex_id: int, name: str):
    ok = await db.update_exercise_name(ex_id, name)
    if not ok:
        await answerer.answer(i18n.t("exercises.rename.taken"))
        return
    await state.set_state(ExerciseManage.picking_exercise)
    ex = await db.get_exercise(ex_id)
    text, kb = await _exercise_detail_payload(ex, state)
    await answerer.answer(text, reply_markup=kb, parse_mode="HTML")


@router.message(StateFilter(ExerciseManage.editing_name), F.text)
async def exm_name_entered(message: Message, state: FSMContext):
    name = message.text.strip()
    if not name:
        await message.reply(i18n.t("exercises.name.empty"))
        return
    reason = _suspicious_name_reason(name)
    if reason:
        await state.update_data(exm_pending_long_rename=name)
        kb = keyboards.yes_no_keyboard(
            yes_cb="exm:longrename:yes", no_cb="exm:longrename:no",
            yes_text=i18n.t("exercises.btn.confirm_rename"), no_text=i18n.t("exercises.btn.retype"),
        )
        await message.reply(
            i18n.t("exercises.name.confirm_rename", name=escape(name), reason=reason),
            reply_markup=kb, parse_mode="HTML",
        )
        return
    data = await state.get_data()
    await _exm_finish_rename(message, state, data["exm_exercise_id"], name)


@router.callback_query(StateFilter(ExerciseManage.editing_name), F.data == "exm:longrename:yes")
async def exm_rename_longname_confirmed(callback: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    name = data.get("exm_pending_long_rename")
    if not name:
        await callback.answer(i18n.t("exercises.name.lost_retype"), show_alert=True)
        return
    await state.update_data(exm_pending_long_rename=None)
    with suppress(TelegramBadRequest):
        await callback.message.delete()
    await _exm_finish_rename(callback.message, state, data["exm_exercise_id"], name)
    await callback.answer()


@router.callback_query(StateFilter(ExerciseManage.editing_name), F.data == "exm:longrename:no")
async def exm_rename_longname_declined(callback: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    await state.update_data(exm_pending_long_rename=None)
    ex_id = data["exm_exercise_id"]
    ex = await db.get_exercise(ex_id)
    with suppress(TelegramBadRequest):
        await callback.message.delete()
    await callback.message.answer(
        i18n.t("exercises.rename.prompt", name=escape(ex["name"])),
        reply_markup=keyboards.cancel_keyboard(f"exm:editmenu:{ex_id}"),
        parse_mode="HTML",
    )
    await callback.answer()


@router.callback_query(F.data.startswith("exm:editgroup:"))
async def exm_edit_group(callback: CallbackQuery, state: FSMContext):
    ex_id = int(callback.data.split(":")[2])
    ex = await db.get_exercise(ex_id)
    if ex is None or ex["user_id"] != callback.from_user.id:
        await ui.alert_exercise_not_found(callback)
        return
    await state.update_data(exm_exercise_id=ex_id)
    await state.set_state(ExerciseManage.editing_group)
    groups = await db.list_muscle_groups(callback.from_user.id)
    kb = keyboards.groups_keyboard(
        groups, prefix="exmeditgrp", extra_buttons=[(i18n.t("btn.cancel"), f"exm:editmenu:{ex_id}")]
    )
    current = await _exercise_group_name(ex)
    current_line = (
        i18n.t("exercises.group.current", group=escape(_group_display_name(current))) + "\n\n"
        if current else ""
    )
    await ui.safe_edit(
        callback,
        f"{current_line}{i18n.t('exercises.group.pick_new', name=escape(ex['display_name']))}",
        reply_markup=kb,
        parse_mode="HTML",
    )
    await callback.answer()


@router.callback_query(
    StateFilter(ExerciseManage.editing_group), F.data.startswith("exmeditgrp:grp:")
)
async def exm_edit_group_picked(callback: CallbackQuery, state: FSMContext):
    raw = callback.data.split(":")[2]
    if raw == "all":
        await callback.answer(i18n.t("exercises.group.pick_specific"), show_alert=True)
        return
    group_id = int(raw)
    data = await state.get_data()
    ex_id = data.get("exm_exercise_id")
    ex = await db.get_exercise(ex_id) if ex_id else None
    if ex is None or ex["user_id"] != callback.from_user.id:
        await ui.alert_exercise_not_found(callback)
        return
    await db.update_exercise_group(ex_id, group_id)
    await state.set_state(ExerciseManage.picking_exercise)
    ex = await db.get_exercise(ex_id)
    await callback.answer(i18n.t("exercises.group.moved"))
    text, kb = await _exercise_detail_payload(ex, state)
    await ui.safe_edit(callback, text, reply_markup=kb, parse_mode="HTML")


@router.callback_query(F.data.startswith("exm:editdesc:"))
async def exm_edit_description(callback: CallbackQuery, state: FSMContext):
    """Own exercises had nowhere to carry a technique description — only catalog
    templates did, via the static exercise_descriptions.py dict. This lets a
    user write one on their own exercise, same as a forked template already shows."""
    ex_id = int(callback.data.split(":")[2])
    ex = await db.get_exercise(ex_id)
    if ex is None or ex["user_id"] != callback.from_user.id:
        await ui.alert_exercise_not_found(callback)
        return
    await state.update_data(exm_exercise_id=ex_id)
    await state.set_state(ExerciseManage.editing_description)
    current = (
        i18n.t("exercises.description.current", text=escape(ex["description"])) if ex["description"] else ""
    )
    await ui.safe_edit(
        callback,
        i18n.t("exercises.description.prompt", name=escape(ex["display_name"]), current=current),
        reply_markup=keyboards.cancel_keyboard(f"exm:editmenu:{ex_id}"),
        parse_mode="HTML",
    )
    await callback.answer()


@router.message(StateFilter(ExerciseManage.editing_description), F.text)
async def exm_description_entered(message: Message, state: FSMContext):
    description = message.text.strip()
    if len(description) > config.MAX_EXERCISE_DESCRIPTION_LENGTH:
        # Не обрезаем молча: человек написал это осознанно, и вернуть ему обрубок
        # хуже, чем сказать, сколько лишнего. Состояние остаётся — можно
        # переписать, не открывая карточку заново.
        await message.answer(
            i18n.t(
                "exercises.description.too_long",
                max=config.MAX_EXERCISE_DESCRIPTION_LENGTH, n=len(description),
            )
        )
        return
    data = await state.get_data()
    ex_id = data["exm_exercise_id"]
    await db.set_exercise_description(ex_id, None if description == "-" else description)
    await state.set_state(ExerciseManage.picking_exercise)
    ex = await db.get_exercise(ex_id)
    text, kb = await _exercise_detail_payload(ex, state)
    await message.answer(text, reply_markup=kb, parse_mode="HTML")


@router.callback_query(
    StateFilter(
        ExerciseManage.picking_exercise, ExerciseManage.editing_name, ExerciseManage.editing_description,
    ),
    F.data == "exm:backlist",
)
async def exm_back_to_list(callback: CallbackQuery, state: FSMContext):
    await _show_exercise_list(callback, state)


@router.callback_query(StateFilter(ExerciseManage.picking_exercise), F.data.startswith("exm:archiveask:"))
async def exm_archive_exercise_confirm(callback: CallbackQuery, state: FSMContext):
    ex_id = int(callback.data.split(":")[2])
    ex = await db.get_exercise(ex_id)
    if ex is None or ex["user_id"] != callback.from_user.id:
        await ui.alert_exercise_not_found(callback)
        return
    kb = keyboards.yes_no_keyboard(
        yes_cb=f"exm:archiveyes:{ex_id}",
        no_cb=f"exm:ex:{ex_id}",
        yes_text=i18n.t("exercises.btn.archive_yes"),
        no_text=i18n.t("btn.cancel"),
    )
    await ui.safe_edit(
        callback,
        i18n.t("exercises.archive.confirm", name=escape(ex["name"])),
        reply_markup=kb,
    )
    await callback.answer()


@router.callback_query(StateFilter(ExerciseManage.picking_exercise), F.data.startswith("exm:archiveyes:"))
async def exm_archive_exercise(callback: CallbackQuery, state: FSMContext):
    ex_id = int(callback.data.split(":")[2])
    ex = await db.get_exercise(ex_id)
    if ex is None or ex["user_id"] != callback.from_user.id:
        await ui.alert_exercise_not_found(callback)
        return
    await db.archive_exercise(ex_id)
    await callback.answer(i18n.t("exercises.archive.done"))
    await _show_exercise_list(callback, state)


@router.callback_query(F.data == "exm:archivelist")
async def exm_archive_list(callback: CallbackQuery, state: FSMContext):
    await state.set_state(ExerciseManage.picking_exercise)
    exercises = await db.list_archived_exercises(callback.from_user.id)
    b = InlineKeyboardBuilder()
    items = [(f"exm:unarchive:{ex['id']}", ex["display_name"]) for ex in exercises]
    for row in keyboards.named_buttons(items):
        b.row(*row)
    b.row(InlineKeyboardButton(text=i18n.t("btn.back"), callback_data="exm:backgroups"))
    text = i18n.t("exercises.archive.list" if exercises else "exercises.archive.empty")
    await ui.safe_edit(callback, text, reply_markup=b.as_markup(), parse_mode="HTML")
    await callback.answer()


@router.callback_query(F.data.startswith("exm:unarchive:"))
async def exm_unarchive_exercise(callback: CallbackQuery, state: FSMContext):
    ex_id = int(callback.data.split(":")[2])
    ex = await db.get_exercise(ex_id)
    if ex is None or ex["user_id"] != callback.from_user.id:
        await ui.alert_exercise_not_found(callback)
        return
    await db.unarchive_exercise(ex_id)
    await callback.answer(i18n.t("exercises.archive.restored"))
    await exm_archive_list(callback, state)


@router.callback_query(F.data == "exm:newgroup")
async def exm_new_group(callback: CallbackQuery, state: FSMContext):
    await state.set_state(ExerciseManage.new_group_name)
    await ui.safe_edit(
        callback,
        i18n.t("exercises.new_group.prompt"),
        reply_markup=keyboards.cancel_keyboard("exm:backgroups"),
    )
    await callback.answer()


@router.message(StateFilter(ExerciseManage.new_group_name), F.text)
async def exm_new_group_entered(message: Message, state: FSMContext):
    name = message.text.strip()
    if not name:
        await message.reply(i18n.t("exercises.new_group.empty"))
        return
    # Имя встроенной группы на любом языке («Пресс», «Abs», «Chest») — это та
    # самая встроенная группа, а не новая, как и в POST /v1/muscle-groups.
    # Без сверки рядом со встроенной заводился бы второй «Пресс», и
    # упражнения с подходами расползались бы по двум группам.
    canonical = seed_data.canonical_muscle_group_name(name)
    builtin_exists = canonical is not None and any(
        g["user_id"] is None and g["name"] == canonical
        for g in await db.list_muscle_groups(message.from_user.id)
    )
    if not builtin_exists:
        await db.create_muscle_group(message.from_user.id, name)
    # One screen, not three: the group list itself shows the new group, so the
    # separate "Группа «X» создана." and the placeholder it used to edit were
    # both just litter left in the chat.
    text, kb = await _groups_payload(message.from_user.id)
    await message.answer(text, reply_markup=kb, parse_mode="HTML")
    await state.set_state(ExerciseManage.picking_group)
