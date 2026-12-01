"""History browsing (§8) and progress/analytics screens (§7)."""

import asyncio
import datetime as dt
from contextlib import suppress
from html import escape

from aiogram import F, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.types import (
    BufferedInputFile,
    CallbackQuery,
    CopyTextButton,
    InlineKeyboardButton,
    Message,
)
from aiogram.utils.keyboard import InlineKeyboardBuilder

import achievement_sync
import acquisition
import ai_trainer
import analytics
import charts
import config
import db
import formatting
import hall_of_fame_data
import history_search_data
import i18n
import keyboards
import progress_data
import state_scaffold
import timeutil
import ui
import view_builder
import workout_card
from fsm import HistoryFlow, ProgressFlow
from handlers import sharing

router = Router(name="history")

HISTORY_PAGE_SIZE = 8


# ---------- history ----------

async def show_history_list(
    callback: CallbackQuery,
    state: FSMContext,
    page: int,
    *,
    banner: str | None = None,
    undo_workout_id: int | None = None,
    toast: str | None = None,
):
    """`banner`/`undo_workout_id` — плашка «Удалил …» над списком и кнопка
    «↩️ Вернуть» сразу после удаления (см. hist_delete)."""
    await state.set_state(HistoryFlow.browsing)
    await state.update_data(history_page=page)
    user_id = callback.from_user.id
    total = await db.count_workouts(user_id)
    workouts = await db.list_workouts(user_id, limit=HISTORY_PAGE_SIZE, offset=page * HISTORY_PAGE_SIZE)
    contents = await db.list_workout_contents([w["id"] for w in workouts])
    user = await db.get_user(user_id)
    items = []
    entries = []
    # Местное время атлета: импорт кладёт тренировки на настоящее время из
    # файла, и сессия в 00:26 по его часам — это его день, а не вчерашний UTC.
    local = {w["id"]: timeutil.to_user_local(dt.datetime.fromisoformat(w["started_at"]), user) for w in workouts}
    per_day: dict = {}
    for when in local.values():
        per_day[when.date()] = per_day.get(when.date(), 0) + 1
    for w in workouts:
        started = local[w["id"]]
        names, set_count = contents.get(w["id"], ([], 0))
        label = formatting.format_date_ru(started)
        # Несколько тренировок за день — различимы временем на кнопке и
        # названием (у импорта из Hevy/Strong) в списке, а не четырьмя
        # одинаковыми датами подряд.
        same_day = per_day[started.date()] > 1
        if same_day:
            label += f" {started:%H:%M}"
        items.append({"id": w["id"], "label": label})
        extra = " · ".join(
            part for part in (started.strftime("%H:%M") if same_day else "", w["title"] or "") if part
        )
        entries.append((started, names, set_count, extra))
    has_next = (page + 1) * HISTORY_PAGE_SIZE < total
    kb = keyboards.history_list_keyboard(
        items, page, has_next, is_empty=total == 0, undo_workout_id=undo_workout_id
    )
    text = formatting.build_history_list(entries)
    if banner:
        text = f"{banner}\n\n{text}"
    await ui.safe_edit(callback, text, reply_markup=kb, parse_mode="HTML")
    await callback.answer(toast)


HISTORY_SEARCH_PAGE_SIZE = 20


async def _render_search_page(user_id: int, query: str, page: int):
    """Одна страница поиска по истории — общий кусок для первого показа и
    перелистывания (hist:spage:N), чтобы старые тренировки частого упражнения
    оставались достижимы, а не терялись за первыми 20 совпадениями.

    Сам запрос и постраничная математика — history_search_data.search, тот же
    расчёт, что и у REST-эндпоинта поиска в api_v1_achievements (домен
    достижений вообще не при чём, но это тот же приём, что history.hall of
    fame vs /v1: одна реализация на бота и на приложение)."""
    offset = page * HISTORY_SEARCH_PAGE_SIZE
    result = await history_search_data.search(
        user_id, query, limit=HISTORY_SEARCH_PAGE_SIZE, offset=offset
    )
    items = []
    entries = []
    for item in result.items:
        started = dt.datetime.fromisoformat(item.started_at)
        items.append({"id": item.id, "label": formatting.format_date_ru(started)})
        entries.append((started, item.exercise_names, item.set_count))
    shown_so_far = offset + len(entries)
    count_label = (
        str(result.total) if shown_so_far >= result.total
        else i18n.t("history.shown_of_total", shown=shown_so_far, total=result.total)
    )
    kb = keyboards.history_search_keyboard(items, page, result.has_next)
    text = formatting.build_history_list(
        entries,
        header=i18n.t("history.search_header", query=escape(query), count=count_label),
        footer="",
        empty=i18n.t("history.search_empty", query=escape(query)),
    )
    return text, kb


@router.message(StateFilter(HistoryFlow.browsing), F.text)
async def hist_search(message: Message, state: FSMContext):
    """Typing while browsing history filters it by exercise name.

    The list itself can only show dates — exercise names are far too long for a
    button label — so search is the only way to answer "в какой тренировке был
    жим" without opening sessions one by one.
    """
    query = message.text.strip() if message.text else ""
    with suppress(TelegramBadRequest):
        await message.delete()
    if not query:
        return
    await state.update_data(history_search_query=query)
    text, kb = await _render_search_page(message.from_user.id, query, page=0)
    await message.answer(text, reply_markup=kb, parse_mode="HTML")


@router.callback_query(StateFilter(HistoryFlow.browsing), F.data.startswith("hist:spage:"))
async def hist_search_page(callback: CallbackQuery, state: FSMContext):
    page = int(callback.data.split(":")[2])
    query = (await state.get_data()).get("history_search_query", "")
    if not query:
        await callback.answer()
        return
    text, kb = await _render_search_page(callback.from_user.id, query, page)
    await ui.safe_edit(callback, text, reply_markup=kb, parse_mode="HTML")
    await callback.answer()


@router.callback_query(F.data.startswith("hist:page:"))
async def hist_page(callback: CallbackQuery, state: FSMContext):
    page = int(callback.data.split(":")[2])
    await show_history_list(callback, state, page)


@router.callback_query(F.data == "hist:back")
async def hist_back(callback: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    await show_history_list(callback, state, data.get("history_page", 0))


@router.callback_query(F.data == "hist:menu")
async def hist_to_menu(callback: CallbackQuery, state: FSMContext):
    from handlers.workout import _show_main_menu
    await _show_main_menu(callback, state)
    await callback.answer()


# ---------- history: month calendar ----------
#
# «📅 По месяцам» on the list screen — 30 workouts back is 4 taps on the
# paged list (8/page), one tap on the calendar. Cells come from
# db.list_finished_workouts_by_day_in_month; a marked cell opens straight to
# the workout (or, with 2+ that day, a day list); an unmarked cell can't be
# tapped into anything, so it answers with a toast instead of pretending
# there's a screen behind it. Callback prefix is "hist:cal" (calendar_keyboard
# turns that into hist:cal:date:/hist:cal:cal:/hist:cal:noop), kept distinct
# from backfill's "bf" prefix on the same keyboard builder.

async def _show_history_calendar(callback: CallbackQuery, state: FSMContext, year: int, month: int):
    await state.set_state(HistoryFlow.browsing)
    user = await db.get_user(callback.from_user.id)
    today = timeutil.user_today(user)
    marked = await db.list_finished_workouts_by_day_in_month(callback.from_user.id, year, month)
    kb = keyboards.calendar_keyboard(
        "hist:cal", year, month, today=today,
        marked=set(marked.keys()), show_quick_dates=False,
        back_text=i18n.t("btn.to_list"), back_cb="hist:back",
    )
    await ui.safe_edit(callback, i18n.t("history.calendar_header"), reply_markup=kb, parse_mode="HTML")


@router.callback_query(F.data == "hist:cal")
async def hist_calendar_open(callback: CallbackQuery, state: FSMContext):
    today = timeutil.user_today(await db.get_user(callback.from_user.id))
    await _show_history_calendar(callback, state, today.year, today.month)
    await callback.answer()


@router.callback_query(F.data.startswith("hist:cal:cal:"))
async def hist_calendar_nav(callback: CallbackQuery, state: FSMContext):
    year, month = (int(x) for x in callback.data.split(":")[3].split("-"))
    await _show_history_calendar(callback, state, year, month)
    await callback.answer()


@router.callback_query(F.data == "hist:cal:noop")
async def hist_calendar_noop(callback: CallbackQuery):
    await callback.answer()


async def _show_calendar_day_list(callback: CallbackQuery, date: dt.date, workout_ids: list[int]):
    """2+ finished workouts on one local day — same list body as the paged
    history screen, filtered to just this day, buttons labelled by time of day
    since the date is already the screen's own header."""
    contents = await db.list_workout_contents(workout_ids)
    user = await db.get_user(callback.from_user.id)
    entries = []
    items = []
    for wid in workout_ids:
        workout = await db.get_workout(wid)
        started = timeutil.to_user_local(dt.datetime.fromisoformat(workout["started_at"]), user)
        names, set_count = contents.get(wid, ([], 0))
        entries.append((started, names, set_count, workout["title"] or ""))
        label = started.strftime("%H:%M")
        if workout["title"]:
            label += f" · {workout['title']}"
        items.append((wid, label))
    text = formatting.build_history_list(
        entries,
        header=i18n.t("history.calendar_day_header", date=formatting.format_date_ru(entries[0][0])),
        footer="",
    )
    b = InlineKeyboardBuilder()
    for wid, label in items:
        b.row(InlineKeyboardButton(text=f"🕒 {label}", callback_data=f"hist:item:{wid}"))
    b.row(InlineKeyboardButton(text=i18n.t("btn.back"), callback_data=f"hist:cal:cal:{date.year}-{date.month}"))
    await ui.safe_edit(callback, text, reply_markup=b.as_markup(), parse_mode="HTML")


@router.callback_query(F.data.startswith("hist:cal:date:"))
async def hist_calendar_day(callback: CallbackQuery, state: FSMContext):
    iso = callback.data.split(":", 3)[3]
    date = dt.date.fromisoformat(iso)
    by_day = await db.list_finished_workouts_by_day_in_month(callback.from_user.id, date.year, date.month)
    ids = by_day.get(iso, [])
    if not ids:
        await callback.answer(i18n.t("history.calendar_day_empty"))
        return
    if len(ids) == 1:
        if await show_history_item(callback, ids[0]):
            await callback.answer()
        return
    await _show_calendar_day_list(callback, date, ids)
    await callback.answer()


def _origin_suffix(data: str) -> str:
    """Хвост «:prog» у экранов достижений — откуда пришли (см. menu_achievements).

    «:card» дальше главного экрана не едет: карточку тренировки главный экран
    уже не тронул (пришёл отдельным сообщением), а вложенные экраны правят
    именно его — «назад» с них просто возвращает главный экран на место."""
    return ":prog" if data.endswith(":prog") else ""


async def _recent_badges(user_id: int, user) -> list[tuple[str, dt.date | None]]:
    """Значки, новые первыми, с местным днём получения (как и история —
    по часам атлета, а не по UTC)."""
    dated: list[tuple[str, str]] = sorted(
        (await db.list_achievement_dates(user_id)).items(), key=lambda kv: kv[1], reverse=True
    )
    out: list[tuple[str, dt.date | None]] = []
    for code, earned_at in dated:
        try:
            day = timeutil.to_user_local(dt.datetime.fromisoformat(earned_at), user).date()
        except (TypeError, ValueError):
            day = None
        out.append((code, day))
    return out


async def build_achievements_home_text(user_id: int) -> str:
    """Текст главного экрана «🏆 Достижения» — данные из
    hall_of_fame_data.collect (тот же расчёт, что у /v1), рендер —
    formatting.build_achievements_home."""
    hof = await hall_of_fame_data.collect(user_id)
    headline = await hall_of_fame_data.headline_lifts(user_id, hof)
    user = await db.get_user(user_id)
    earned = await db.list_achievement_codes(user_id)
    ctx = await achievement_sync.aggregate_context(user_id)
    fraction = None
    if hof.rank is not None:
        fraction = analytics.rank_progress(
            hof.rank, hof.rank_gap, hof.total_workouts,
            formatting.to_kg(hof.tonnage_kg, hof.unit), hof.per_week,
        )
    return formatting.build_achievements_home(
        hof, headline, earned, await _recent_badges(user_id, user), ctx, rank_fraction=fraction,
    )


@router.callback_query(F.data.startswith("menu:achievements"))
async def menu_achievements(callback: CallbackQuery, state: FSMContext):
    """'🏆 Достижения' — звание, три числа, рекорды в базовых, счёт значков.

    Полные списки — за кнопками «Все рекорды» (ach:records) и «Все ачивки»
    (ach:all); раньше они жили здесь же и превращали экран в стену текста.

    Входы: главное меню и карточка тренировки, — и «назад» обязано вести туда,
    откуда пришли. Откуда пришли, помним хвостом callback_data, а не
    состоянием: кнопка живёт в чате вечно, и состояние к моменту тапа может
    быть уже любым. Поэтому и хвост «:prog» ещё слушаем: с экрана прогресса
    кнопку убрали, но старые экраны с ней остались в чатах, и «назад» с них
    должно вести туда же, куда вело.
    """
    # Экран смотрят и посреди тренировки («сколько мне до значка»), поэтому
    # снимается только поток: каркас открытых упражнений должен уцелеть.
    await state_scaffold.clear_state_keep_workout(state)
    # Acknowledged up front: assembling this screen reads the user's whole set
    # history, and Telegram spins the tapped button until the callback is answered
    # (and gives up entirely after ~10s).
    await callback.answer()
    text = await build_achievements_home_text(callback.from_user.id)
    from_progress = callback.data.endswith(":prog")
    suffix = _origin_suffix(callback.data)
    # С карточки законченной тренировки экран приходит ОТДЕЛЬНЫМ сообщением:
    # карточка — единственное место, где тренировка показана целиком, и удалять
    # её под достижениями значит терять итог навсегда. Из меню и из прогресса
    # экран по-прежнему заменяет собой предыдущий.
    from_card = callback.data.endswith(":card")
    kb = InlineKeyboardBuilder()
    kb.row(
        InlineKeyboardButton(text=i18n.t("achievements.btn.all_records"), callback_data=f"ach:records:0{suffix}"),
        InlineKeyboardButton(text=i18n.t("achievements.btn.all_badges"), callback_data=f"ach:all{suffix}"),
    )
    kb.row(InlineKeyboardButton(text=i18n.t("history.ranks_button"), callback_data="rank:ladder" + suffix))
    kb.row(InlineKeyboardButton(text=i18n.t("btn.invite_friend"), callback_data="invite:show"))
    # hist:menu — существующая ручка «в главное меню» (hist_to_menu ниже зовёт
    # _show_main_menu); отдельной заводить незачем, а свежая строка вроде
    # «menu:back» была бы кнопкой, которую никто не слушает.
    # В меню — «🏠 Меню», как у остальных разделов первого уровня; «⬅️ Назад»
    # — только старым экранам, пришедшим из прогресса.
    kb.row(InlineKeyboardButton(
        text=i18n.t("btn.back") if from_progress else i18n.t("btn.home_menu"),
        callback_data="prog:groups" if from_progress else "hist:menu",
    ))
    await ui.safe_edit(
        callback, text, reply_markup=kb.as_markup(), parse_mode="HTML", delete=not from_card
    )


@router.callback_query(F.data.startswith("ach:records"))
async def achievements_all_records(callback: CallbackQuery, state: FSMContext):
    """«🔥 Все рекорды» — рекорд по каждому упражнению, постранично
    (formatting.build_records_page). callback_data: ach:records:<страница>[:prog]."""
    await state_scaffold.clear_state_keep_workout(state)
    await callback.answer()
    parts = callback.data.split(":")
    page = int(parts[2]) if len(parts) > 2 and parts[2].isdigit() else 0
    suffix = _origin_suffix(callback.data)
    hof = await hall_of_fame_data.collect(callback.from_user.id)
    text, pages = formatting.build_records_page(hof.top_lifts, hof.unit, page)
    page = min(page, pages - 1)
    kb = InlineKeyboardBuilder()
    nav = []
    if page > 0:
        nav.append(InlineKeyboardButton(text=i18n.t("btn.page_prev"), callback_data=f"ach:records:{page - 1}{suffix}"))
    if page < pages - 1:
        nav.append(InlineKeyboardButton(text=i18n.t("btn.page_next"), callback_data=f"ach:records:{page + 1}{suffix}"))
    if nav:
        kb.row(*nav)
    kb.row(InlineKeyboardButton(text=i18n.t("btn.back"), callback_data="menu:achievements" + suffix))
    await ui.safe_edit(callback, text, reply_markup=kb.as_markup(), parse_mode="HTML")


@router.callback_query(F.data.startswith("ach:all"))
async def achievements_all_badges(callback: CallbackQuery, state: FSMContext):
    """«🏆 Все ачивки» — открытые и ещё закрытые значки целиком
    (formatting.build_achievements_screen)."""
    await state_scaffold.clear_state_keep_workout(state)
    await callback.answer()
    user = await db.get_user(callback.from_user.id)
    earned = await db.list_achievement_codes(callback.from_user.id)
    text = formatting.build_achievements_screen(earned, unit=user["unit"])
    kb = InlineKeyboardBuilder()
    kb.button(text=i18n.t("btn.back"), callback_data="menu:achievements" + _origin_suffix(callback.data))
    kb.adjust(1)
    await ui.safe_edit(callback, text, reply_markup=kb.as_markup(), parse_mode="HTML")


@router.callback_query(F.data == "invite:show")
async def invite_show(callback: CallbackQuery, state: FSMContext):
    """«🤝 Пригласить» — та же ссылка, что уже едет под карточкой тренировки
    (acquisition.referral_link), только с отдельным входом: раньше её было не
    позвать нигде, кроме шаринга уже готовой карточки — то есть только после
    того, как тренировка закончена.
    """
    await state_scaffold.clear_state_keep_workout(state)
    link = acquisition.referral_link(
        await sharing.get_bot_username(callback.bot), callback.from_user.id
    )
    text = i18n.t("invite.screen", link=escape(link))
    # Друг с iPhone по t.me-ссылке попал бы в бота, а не в приложение — рядом
    # ссылка на App Store, если она задана (sharing.app_store_line).
    app_store = sharing.app_store_line()
    if app_store:
        text += f"\n\n{app_store}"
    kb = InlineKeyboardBuilder()
    kb.button(text=i18n.t("btn.home_menu"), callback_data="hist:menu")
    kb.adjust(1)
    await ui.safe_edit(callback, text, reply_markup=kb.as_markup(), parse_mode="HTML")
    await callback.answer()


@router.callback_query(F.data.startswith("rank:ladder"))
async def rank_ladder(callback: CallbackQuery, state: FSMContext):
    """«🎖 Звания» — вся лестница с порогами и правилом, по которому она считается.

    Звание до этого показывалось в трёх местах и нигде не объяснялось: плашка на
    сводке, строка в зале славы и разовое объявление на карточке. Из этого видно,
    что система есть, и не видно, какая она и докуда идёт, — а непонятная система
    мотивирует хуже отсутствующей.
    """
    await callback.answer()
    user = await db.get_user(callback.from_user.id)
    dates = [dt.date.fromisoformat(d) for d in await db.list_finished_workout_dates(callback.from_user.id)]
    agg = await db.hall_of_fame_aggregates(callback.from_user.id)
    tonnage_kg = formatting.to_kg(agg["tonnage"], user["unit"])
    per_week = analytics.workouts_per_week(dates, timeutil.user_today(user))
    rank = analytics.rank_for(len(dates), tonnage_kg, per_week)
    text = formatting.build_rank_ladder(
        analytics.RANKS, rank,
        analytics.rank_gap(rank, len(dates), tonnage_kg, per_week),
        total_workouts=len(dates),
        tonnage_kg=tonnage_kg,
        per_week=per_week,
        unit=user["unit"],
    )
    kb = InlineKeyboardBuilder()
    kb.button(
        text=i18n.t("btn.back"),
        callback_data="menu:achievements" + (":prog" if callback.data.endswith(":prog") else ""),
    )
    kb.adjust(1)
    await ui.safe_edit(callback, text, reply_markup=kb.as_markup(), parse_mode="HTML")


async def show_history_item(callback: CallbackQuery, workout_id: int) -> bool:
    """The history detail screen — same body as the just-finished completion
    card (sets, e1RM deltas, tonnage-equivalent, PR highlights, AI comment),
    so a past workout doesn't read as a stripped-down version of the one you
    just logged. See handlers.workout._finished_workout_card_text.
    """
    from handlers.coach import athlete_comments_block
    from handlers.workout import _finished_workout_card_text

    workout = await db.get_workout(workout_id)
    if workout is None or workout["user_id"] != callback.from_user.id:
        await ui.alert_workout_not_found(callback)
        return False
    user = await db.get_user(callback.from_user.id)
    comment = await ai_trainer.ensure_workout_comment(user, workout_id)
    # Комментарии живого тренера (сервис для тренеров) — под карточкой, как в
    # приложении; открыл карточку — прочитал.
    coach_block = await athlete_comments_block(workout_id, user)
    text = await _finished_workout_card_text(
        workout, user, workout["note"], comment=comment, extra=coach_block
    )
    kb = keyboards.history_item_keyboard(
        workout_id, show_ai_button=comment is None and ai_trainer.is_configured()
    )
    await ui.safe_edit(callback, text, reply_markup=kb, parse_mode="HTML")
    return True


@router.callback_query(F.data.startswith("hist:item:"))
async def hist_item(callback: CallbackQuery, state: FSMContext):
    workout_id = int(callback.data.split(":")[2])
    if await show_history_item(callback, workout_id):
        await callback.answer()


@router.callback_query(F.data.startswith("hist:card:"))
async def hist_card(callback: CallbackQuery, state: FSMContext):
    """Shares the workout as a picture. This necessarily leaves the picture as
    the new bottom-of-chat message (a photo can't carry the text card's
    keyboard), so it gets its own caption and a way back to the text card,
    rather than landing as a bare, dead-end image."""
    workout_id = int(callback.data.split(":")[2])
    workout = await db.get_workout(workout_id)
    if workout is None or workout["user_id"] != callback.from_user.id:
        await ui.alert_workout_not_found(callback)
        return
    user = await db.get_user(callback.from_user.id)
    card = await workout_card.build(workout_id, user)
    if card is None:
        await ui.alert_workout_not_found(callback)
        return
    kb = InlineKeyboardBuilder()
    # URL-кнопка стоит первой и переживает пересылку — в отличие от callback'ов
    # (тот же приём, что у визиток, см. handlers/sharing.py). Картинку уносят в
    # чат с друзьями, и там она перестаёт быть просто картинкой: по ссылке в ней
    # видно, кто привёл человека (acquisition.SOURCE_REFERRAL).
    link = acquisition.referral_link(await sharing.get_bot_username(callback.bot), callback.from_user.id)
    kb.button(text=i18n.t("history.share_card_cta"), url=link)
    # Вторая кнопка — та же ссылка, но копией: картинку пересылают куда угодно,
    # не только тапом по URL-кнопке — в чат, где ссылки превью не разворачивают,
    # или в заметки себе, — и там её нужно вставить самому.
    kb.button(text=i18n.t("history.share_card_copy"), copy_text=CopyTextButton(text=link))
    kb.button(text=i18n.t("history.back_to_workout_button"), callback_data=f"hist:item:{workout_id}")
    kb.adjust(1)
    await callback.message.answer_photo(
        BufferedInputFile(card.png, filename="workout.png"),
        # Картинку пересылают друзьям — с iPhone им нужна ссылка на App Store,
        # а не только URL-кнопка в бота (sharing.app_store_line). Подпись без
        # parse_mode — поэтому URL не экранируется.
        caption=_card_caption(card),
        reply_markup=kb.as_markup(),
    )
    await callback.answer()


def _card_caption(card) -> str:
    caption = f"{card.title} · {card.footer}"
    app_store = sharing.app_store_line(html=False)
    return f"{caption}\n\n{app_store}" if app_store else caption


@router.callback_query(F.data.startswith("hist:edit:"))
async def hist_edit(callback: CallbackQuery, state: FSMContext):
    workout_id = int(callback.data.split(":")[2])
    workout = await db.get_workout(workout_id)
    if workout is None or workout["user_id"] != callback.from_user.id:
        await ui.alert_workout_not_found(callback)
        return
    from handlers.edit_workout import show_edit_screen
    await show_edit_screen(callback, state, workout_id)
    await callback.answer()


_DELETED_SUMMARY_MAX = 120


async def _deleted_banner_text(workout) -> str:
    """Плашка над историей сразу после удаления: какая тренировка ушла — дата,
    длительность и что в ней было — и что её можно вернуть.

    Раньше удаление спрашивало «Точно?» отдельным экраном, и эти же строки
    называли тренировку на нём. Теперь удаление сразу, а отменяет его
    «↩️ Вернуть» (как «Удалил · Вернуть» в iOS-приложении): лишний тап платит
    каждый, кто удаляет нарочно, а промахнувшемуся хватает кнопки. Название
    тренировки остаётся — без него «Вернуть» непонятно к чему.
    """
    started = dt.datetime.fromisoformat(workout["started_at"])
    header = formatting.format_date_ru(started)
    duration = await view_builder.workout_duration_seconds(workout)
    if duration is not None:
        header += f" · {formatting.format_duration(duration)}"

    names: list[str] = []
    seen: set[int] = set()
    set_count = 0
    for block in await db.list_blocks_for_workout(workout["id"]):
        set_count += len(await db.list_sets_for_block(block["id"]))
        for be in await db.get_block_exercises(block["id"]):
            if be["exercise_id"] not in seen:
                seen.add(be["exercise_id"])
                names.append(be["display_name"])
    summary = ", ".join(names)
    if len(summary) > _DELETED_SUMMARY_MAX:
        summary = summary[:_DELETED_SUMMARY_MAX].rstrip(" ,") + "…"

    lines = [f"{i18n.t('history.deleted_title')}\n<b>{escape(header)}</b>"]
    if summary:
        # TONE_OF_VOICE.md: «подход», не «сет» — запрещённое слово словаря
        # (в английском наоборот — "set" законное слово, см. English voice).
        lines.append(f"<i>{escape(summary)} — {i18n.t('history.sets_count', n=set_count)}</i>")
    lines.append(i18n.t("history.deleted_undo_hint"))
    return "\n".join(lines)


# «hist:delyes:» — кнопка «Удалить» со старого экрана подтверждения, который
# ещё может висеть в чатах после релиза: ведёт туда же, куда теперь сама
# «🗑 Удалить» с карточки.
@router.callback_query(F.data.startswith("hist:del:") | F.data.startswith("hist:delyes:"))
async def hist_delete(callback: CallbackQuery, state: FSMContext):
    workout_id = int(callback.data.split(":")[2])
    workout = await db.get_workout(workout_id)
    if workout is None or workout["user_id"] != callback.from_user.id:
        await ui.alert_workout_not_found(callback)
        return
    banner = await _deleted_banner_text(workout)
    # Снимок — до удаления и в FSM (переживает рестарт, см. fsm_storage.py).
    # Только последний: «Вернуть» стоит под списком сразу после удаления, а
    # не копится пачкой за всю историю.
    snapshot = await db.snapshot_workout(workout_id)
    await db.discard_workout(workout_id)
    await state.update_data(deleted_workout_snapshot=snapshot)
    # Deleting the workout has to delete what it earned too: a set typed as 500кг
    # unlocks the weight clubs, and leaving those badges behind would keep the
    # mistake visible in the grid forever, with no workout left to fix or remove.
    await achievement_sync.resync(callback.from_user.id)
    data = await state.get_data()
    await show_history_list(
        callback, state, data.get("history_page", 0),
        banner=banner, undo_workout_id=workout_id, toast=i18n.t("history.deleted_toast"),
    )


@router.callback_query(F.data.startswith("hist:undo:"))
async def hist_undo_delete(callback: CallbackQuery, state: FSMContext):
    """«↩️ Вернуть» под историей сразу после удаления — та же тренировка, с теми
    же id, подходами, заметками и комментарием тренера (db.restore_workout)."""
    workout_id = int(callback.data.split(":")[2])
    data = await state.get_data()
    snapshot = data.get("deleted_workout_snapshot") or {}
    rows = snapshot.get("workouts") or []
    # Чужой снимок сюда не попадёт (FSM у каждого свой), но снимок другой
    # тренировки — легко: удалил две подряд, а тапнул «Вернуть» под первой.
    if (
        len(rows) != 1
        or rows[0].get("id") != workout_id
        or rows[0].get("user_id") != callback.from_user.id
    ):
        await callback.answer(i18n.t("history.undo_gone"), show_alert=True)
        return
    if not await db.restore_workout(snapshot):
        await callback.answer(i18n.t("history.undo_failed"), show_alert=True)
        return
    await state.update_data(deleted_workout_snapshot=None)
    # Ачивки сняли вместе с тренировкой — вернулась она, возвращаются и они.
    await achievement_sync.resync(callback.from_user.id)
    if await show_history_item(callback, workout_id):
        await callback.answer(i18n.t("history.restored_toast"))


# ---------- progress ----------

async def show_progress_entry(callback: CallbackQuery, state: FSMContext):
    await state.set_state(ProgressFlow.picking_group)
    if await db.count_workouts(callback.from_user.id) == 0:
        # Without this, a new user picks a group, sees "пусто", and backs out —
        # the picker itself can't tell them that until they've already drilled in.
        kb = InlineKeyboardBuilder()
        kb.button(text=i18n.t("history.start_workout_button"), callback_data="menu:start_workout")
        kb.button(text=i18n.t("btn.home_menu"), callback_data="prog:back")
        kb.adjust(1)
        await ui.safe_edit(
            callback,
            i18n.t("history.progress_empty"),
            reply_markup=kb.as_markup(),
        )
        await callback.answer()
        return
    user = await db.get_user(callback.from_user.id)
    # Group → exercise → chart is 3 taps for the typical "how's my bench
    # doing" check. Same top-3-by-frequency query as the main-menu dashboard's
    # lift tiles (db.top_exercises_by_frequency), all-time window, so a
    # shortcut only shows up once an exercise has actually earned it (≥2
    # sessions — a single logged set isn't "frequent" yet). Origin "top" so
    # "⬅️ Назад" from that chart returns here, not to a group list the user
    # never opened (see keyboards._progress_back_cb).
    top = await db.top_exercises_by_frequency(
        callback.from_user.id, "2000-01-01", timeutil.user_today(user).isoformat()
    )
    top_buttons = [(ex["display_name"], f"prog:ex:{ex['id']}:top") for ex in top]
    # Разбор от тренера — первым, над упражнениями (как «Разобрать» наверху
    # «Прогресса» в iOS-приложении): вопрос «как я расту» человек задаёт
    # именно здесь, а готовый вопрос «📈 Как мой прогресс?» жил только на
    # интро тренера, куда с этого экрана надо было ещё дойти. Тот же пресет
    # (ai:preset:progress) — лимит, busy-бронь и цитата вопроса как у него;
    # тратится только по тапу. Без тренировок сюда не доходим (ранний выход
    # выше), так что разбирать тренеру всегда есть что.
    if ai_trainer.is_configured():
        top_buttons.insert(0, (i18n.t("history.progress_ask_coach"), "ai:preset:progress"))
    groups = await db.list_muscle_groups(callback.from_user.id)
    kb = keyboards.groups_keyboard(
        groups, prefix="prog",
        # Без «🏆 Достижения»: они живут в главном меню и на карточке
        # тренировки, а здесь экран про рост конкретных движений (владелец).
        # Раздел первого уровня — выход прямо в меню, «🏠 Меню», как у
        # остальных разделов.
        extra_buttons=[(i18n.t("btn.home_menu"), "prog:back")],
        show_all=True,
        top_buttons=top_buttons,
    )
    text = i18n.t("history.progress_intro")
    await ui.safe_edit(callback, text, reply_markup=kb)
    await callback.answer()


@router.callback_query(F.data == "prog:back")
async def prog_back(callback: CallbackQuery, state: FSMContext):
    from handlers.workout import _show_main_menu
    await _show_main_menu(callback, state)


@router.callback_query(F.data == "prog:groups")
async def prog_back_to_groups(callback: CallbackQuery, state: FSMContext):
    await show_progress_entry(callback, state)


async def _render_progress_exercise_list(callback: CallbackQuery, state: FSMContext, raw: str, page: int) -> None:
    await state.set_state(ProgressFlow.picking_exercise)
    group_id = None if raw == "all" else int(raw)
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

    b = InlineKeyboardBuilder()
    for ex in exercises:
        b.row(InlineKeyboardButton(text=ex["display_name"], callback_data=f"prog:ex:{ex['id']}:{raw}"))
    nav = []
    if page > 0:
        nav.append(InlineKeyboardButton(text="⬅️", callback_data=f"prog:gpage:{raw}:{page - 1}"))
    if has_next:
        nav.append(InlineKeyboardButton(text="➡️", callback_data=f"prog:gpage:{raw}:{page + 1}"))
    if nav:
        b.row(*nav)
    b.row(InlineKeyboardButton(text=i18n.t("btn.back"), callback_data="prog:groups"))
    # Тот же приём, что у экранов групп и списков упражнений в других
    # разделах — «или просто напиши название, например «жим»» вместо
    # суховатого «для поиска».
    text = (
        i18n.t("history.progress_pick_exercise")
        if exercises
        else i18n.t("history.progress_no_history_in_group")
    )
    await ui.safe_edit(callback, text, reply_markup=b.as_markup())


@router.callback_query(F.data.startswith("prog:grp:"))
async def prog_pick_group(callback: CallbackQuery, state: FSMContext):
    raw = callback.data.split(":")[2]
    await _render_progress_exercise_list(callback, state, raw, page=0)
    await callback.answer()


@router.callback_query(F.data.startswith("prog:gpage:"))
async def prog_group_page(callback: CallbackQuery, state: FSMContext):
    _, _, raw, page_str = callback.data.split(":")
    await _render_progress_exercise_list(callback, state, raw, page=int(page_str))
    await callback.answer()


@router.message(StateFilter(ProgressFlow.picking_group, ProgressFlow.picking_exercise), F.text)
async def prog_search_text(message: Message, state: FSMContext):
    """Typing while browsing Progress searches the user's own exercises instead
    of falling through to the fallback router's "Не понял" — same pattern as
    the workout picker and ⚙️ Упражнения, minus template suggestions: Progress
    is about history you already have, and a never-trained template would just
    show "Пока нет завершённых тренировок с этим упражнением" if picked."""
    query = message.text.strip()
    if not query:
        return
    results = await db.search_exercises(message.from_user.id, query)
    b = InlineKeyboardBuilder()
    for ex in results:
        b.row(InlineKeyboardButton(text=ex["display_name"], callback_data=f"prog:ex:{ex['id']}:all"))
    b.row(InlineKeyboardButton(text=i18n.t("btn.back"), callback_data="prog:groups"))
    text = (
        i18n.t("history.search_results_for", query=escape(query))
        if results
        else i18n.t("history.search_no_results_for", query=escape(query))
    )
    await state.set_state(ProgressFlow.picking_exercise)
    await message.answer(text, reply_markup=b.as_markup(), parse_mode="HTML")


# Cached (text, png) per period for whatever exercise a user is currently
# looking at — one entry per user, not one per (user, exercise), so rapidly
# flipping 8 -> 20 -> 8 back and forth skips the matplotlib re-render and
# re-encode (the expensive part of this screen) instead of growing unbounded
# over every exercise ever viewed. The fingerprint hashes every set of every
# session (not just the latest one), so editing or deleting a set anywhere in
# the exercise's history — not only appending a new one — invalidates it; this
# is cheap since `sessions` is already loaded for the text/analytics below,
# same pattern as _menu_view's heatmap cache in handlers/workout.py.
_progress_view_cache: dict[int, tuple[int, tuple, dict[int, tuple[str, bytes | None]]]] = {}


async def progress_screen(
    exercise_name: str, sessions: list, session_notes: dict[int, str], owner, limit: int
) -> tuple[str, bytes | None]:
    """Текст и картинка экрана прогресса упражнения — одна сборка на атлета
    (`prog:ex`) и на его тренера (`coach:pe`, handlers/coach.py): тренер видит
    ровно то, что атлет у себя. `owner` — хозяин упражнения: по его формуле и в
    его единице; язык — текущий (у тренера свой).
    """
    # Точка на ТРЕНИРОВКУ (не на подход), значение — e1RM лучшего подхода,
    # и только сессии одного режима: вся эта арифметика живёт в
    # progress_data.chart_series (там же объяснено, почему именно так),
    # потому что ровно её же отдаёт приложению /v1 — см. api_v1_progress.
    series = progress_data.chart_series(sessions)
    chart_is_bw = series.is_bodyweight
    points: list[tuple[dt.datetime, float]] = series.points
    comparison = analytics.compare_to_previous_session(sessions)
    records = analytics.compute_personal_records(sessions)

    text = formatting.format_progress_screen(
        exercise_name, sessions, comparison, records, limit=limit, unit=owner["unit"],
        session_notes=session_notes,
        golds=analytics.gold_book(sessions, owner["e1rm_formula"]),
        single_session_hint=len(points) == 1,
    )

    png = None
    # A one-point "chart" is just a dot — same threshold bodyweight already
    # uses (handlers/bodyweight.py._render). The stats lines above already
    # cover a single session; format_progress_screen adds the "log it once
    # more" nudge instead of the delta line when single_session_hint is set.
    if len(points) >= 2:
        # Уезжает в пиксели графика (charts.render_metric_over_sessions рисует
        # заголовок/ось matplotlib'ом, никакой текстовый тест кириллицу там не
        # увидит) — переводим явно, а не полагаемся на formatting.plural_ru.
        metric = i18n.t("history.chart_metric_reps") if chart_is_bw else "e1RM"
        png = await asyncio.to_thread(
            charts.render_metric_over_sessions,
            points[-limit:],
            f"{exercise_name} — {metric}",
            metric,
            show_weekly_rate=False,
            mark_records=True,
        )
    return text, png


async def _render_progress_view(ex_id: int, user, limit: int, origin: str = "all"):
    """Build the text/chart/keyboard for an exercise's progress screen.

    PRs always look at the full history, so switching periods doesn't change
    what counts as a record. The headline delta and the chart both scope to
    the selected `limit` instead, so they stay consistent with each other and
    with what's actually plotted.
    """
    ex = await db.get_exercise(ex_id)
    sessions = await progress_data.load_sessions(ex_id, user["e1rm_formula"])
    session_notes = await db.list_workout_notes_for_exercise(ex_id)
    fingerprint = (
        tuple(
            (s.started_at, tuple((r.weight, r.reps, r.rpe) for r in s.sets))
            for s in sessions
        ),
        user["e1rm_formula"], user["unit"], tuple(sorted(session_notes.items())),
    )
    cached_user = _progress_view_cache.get(user["telegram_id"])
    by_limit = (
        cached_user[2] if cached_user and cached_user[:2] == (ex_id, fingerprint) else {}
    )

    cached = by_limit.get(limit)
    if cached is not None:
        text, png = cached
    else:
        text, png = await progress_screen(ex["display_name"], sessions, session_notes, user, limit)
        by_limit[limit] = (text, png)
        _progress_view_cache[user["telegram_id"]] = (ex_id, fingerprint, by_limit)

    kb = (
        keyboards.progress_chart_keyboard(ex_id, limit, origin)
        if sessions
        else keyboards.progress_back_keyboard(ex_id, origin)
    )
    return text, png, kb


@router.callback_query(F.data.startswith("prog:ex:"))
async def prog_show_exercise(callback: CallbackQuery, state: FSMContext):
    parts = callback.data.split(":")
    ex_id = int(parts[2])
    origin = parts[3] if len(parts) > 3 else "all"
    # Кнопка живёт в чате вечно, а упражнение за это время могли удалить: тап по
    # старой карточке падал с TypeError внутри рендера, и человек видел только
    # крутящуюся кнопку, которая ничем не кончается.
    if await db.get_exercise(ex_id) is None:
        await ui.alert_exercise_not_found(callback)
        return
    await state.update_data(prog_exercise_id=ex_id, prog_origin=origin)
    user = await db.get_user(callback.from_user.id)
    text, png, kb = await _render_progress_view(ex_id, user, keyboards.DEFAULT_PROGRESS_LIMIT, origin)
    if png:
        await ui.safe_edit_photo(callback, png, "chart.png", text, reply_markup=kb, parse_mode="HTML")
    else:
        await ui.safe_edit(callback, text, reply_markup=kb, parse_mode="HTML")
    await callback.answer()


@router.callback_query(F.data.startswith("prog:per:"))
async def prog_change_period(callback: CallbackQuery, state: FSMContext):
    parts = callback.data.split(":")
    ex_id, limit = int(parts[2]), int(parts[3])
    origin = parts[4] if len(parts) > 4 else "all"
    user = await db.get_user(callback.from_user.id)
    text, png, kb = await _render_progress_view(ex_id, user, limit, origin)

    # Same path as prog_show_exercise: edit_media directly would strand the chart
    # above anything that landed under it (a push, the user's own message), since
    # Telegram can't move an edited message back down — that's what safe_edit_photo
    # exists to decide.
    if png:
        await ui.safe_edit_photo(callback, png, "chart.png", text, reply_markup=kb, parse_mode="HTML")
    else:
        await ui.safe_edit(callback, text, reply_markup=kb, parse_mode="HTML")
    await callback.answer()
