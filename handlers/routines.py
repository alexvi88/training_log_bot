"""🗂 Программы — saved workout templates (splits).

A routine is an ordered list of exercises. Starting a workout from a routine
fills the FSM's `planned_blocks` so the existing "▶️ Следующее по программе"
flow (handlers/workout.py) walks the user through it one exercise at a time.
Routines can be created from any past finished workout — do the session
once, then save it as your split.
"""

import asyncio
import datetime as dt
import os
from contextlib import suppress
from html import escape
from typing import Optional

from aiogram import BaseMiddleware, F, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, InlineKeyboardButton, Message
from aiogram.utils.keyboard import InlineKeyboardBuilder

import coach_notify
import config
import db
import formatting
import i18n
import keyboards
import seed_data
import timeutil
import ui
import view_builder
from fsm import RoutineFlow, WorkoutFlow
from seed_data import PROGRAM_BY_KEY, WORKOUT_PROGRAMS

router = Router(name="routines")

# Сколько секунд «❗ Точно?» ждёт второй тап, прежде чем сама вернуть 🗑 —
# см. rt_remove_exercise_confirm ниже.
RMEX_ARM_SECONDS = 5

_background_tasks: set[asyncio.Task] = set()


def _spawn(coro) -> asyncio.Task:
    """Запустить в фоне, удерживая ссылку до завершения (иначе таск могло бы
    собрать сборщиком мусора на середине)."""
    task = asyncio.create_task(coro)
    _background_tasks.add(task)
    task.add_done_callback(_background_tasks.discard)
    return task

# Столько же, сколько в списке «повторить тренировку»: теперь каждая тренировка
# расписана упражнениями, и восемь таких блоков — это экран, который приходится
# листать до кнопок.
ROUTINE_SOURCE_PAGE_SIZE = 6

# Состояния этого роутера — все до единого «бот ждёт текста»: название, новое
# название, схема подходов, поиск упражнения.
_INPUT_STATES = frozenset(RoutineFlow.__all_states_names__)


def _handles_state(handler) -> bool:
    """Объявляет ли обработчик, в каких состояниях он работает (StateFilter).

    Это и есть признак «кнопка изнутри потока»: только такой обработчик что-то
    знает про текущее состояние (продолжает поток или сам его снимает). Кнопка
    без StateFilter — это экран, на который можно прийти откуда угодно, то есть
    для потока ввода это выход.
    """
    return any(
        isinstance(getattr(f.callback, "__self__", f.callback), StateFilter)
        for f in handler.filters or []
    )


class DropInputStateOnExit(BaseMiddleware):
    """Ушёл с экрана ввода — состояние ввода снимается. Одно место на все выходы.

    Экранов ввода тут пять («как назвать программу», «как назвать день», «новое
    название», «схема подходов», поиск упражнения), а выходов с них — по одному
    на экран: «❌ Отмена» ведёт то на rt:view, то на rt:prg, то на rt:manage, и
    каждый из этих обработчиков должен был помнить про set_state(None). Кто-то
    не помнил: после «❌ Отмена» на переименовании состояние оставалось, и
    следующая реплика человека («а сколько мне есть белка?») молча становилась
    названием дня. Хранилище файловое (fsm_storage.py), так что это переживало и
    перезапуск, и сутки.

    Поэтому снимаем состояние здесь — через этот middleware проходит каждая
    кнопка роутера, включая те выходы, которых ещё нет. Обработчики внутри
    потока (со StateFilter) не трогаем: см. _handles_state.

    Снимается только состояние и только своё, RoutineFlow: тапнуть кнопку
    программы можно и посреди незакрытой тренировки, а `state.clear()` снёс бы
    каркас открытых упражнений — «Продолжить» после этого восстанавливает лишь
    последнее (см. handlers.workout._clear_state_keep_workout). По той же
    причине не чистим data: между экранами выбора тренировки-источника там
    лежит страница списка, и она нужна живой.
    """

    async def __call__(self, handler, event, data):
        state: FSMContext | None = data.get("state")
        if (
            state is not None
            and not _handles_state(data["handler"])
            # Порядок важен: сначала дешёвая проверка фильтров, и только на своём
            # состоянии — запись в хранилище (оно файловое).
            and await state.get_state() in _INPUT_STATES
        ):
            await state.set_state(None)
        return await handler(event, data)


router.callback_query.middleware(DropInputStateOnExit())


# Размер страницы списка «🗂 Программы». Четыре, а не восемь, как у истории:
# программы — кнопки во всю ширину, и восемь штук плюс «Ещё» и четыре
# постоянные кнопки ниже («Готовые программы», «Составить с AI-тренером»,
# «Из тренировки», «Меню») растягивали экран на всю высоту — нижние кнопки
# уезжали под клавиатуру (владелец). Обычно тренируются по одной-двум
# программам, остальное — архив за «Ещё».
MANAGE_PAGE_SIZE = 4


async def show_manage(event, state: FSMContext, page: int = 0) -> None:
    user_id = event.from_user.id
    # Черновик «➕ Добавить день» живёт в data, а не в состоянии, поэтому
    # middleware выше его не снимает — а уйти из него можно ровно сюда, в список
    # программ («⬅️ Назад» из выбора тренировки-источника). Пометка, оставшаяся
    # от брошенной попытки, потом молча уводила новую программу днём в ту самую
    # программу: «➕ Из тренировки» стоит на этом же экране, и rt_pickw_use
    # смотрит в data. На списке программ никакого «дня» быть не может по смыслу.
    await state.update_data(day_program_id=None, day_from_workout=None, day_copy_from=None)
    # Многодневки свёрнуты в одну строку каждая, дни — за вторым экраном
    # (rt_program_days): иначе один добавленный сплит занимает три-четыре кнопки.
    programs = await db.list_programs(user_id)
    routines = await db.list_standalone_routines(user_id)
    # Страницу режем по СКЛЕЙКЕ многодневок и одиночных дней: это один список
    # для человека, и разрывать его на «страницы программ» и «страницы дней»
    # значило бы объяснять ему внутреннее устройство базы.
    total = len(programs) + len(routines)
    page = max(0, min(page, max(0, (total - 1) // MANAGE_PAGE_SIZE)))
    start = page * MANAGE_PAGE_SIZE
    items = [("program", row) for row in programs] + [("routine", row) for row in routines]
    shown = items[start : start + MANAGE_PAGE_SIZE]
    page_programs = [row for kind, row in shown if kind == "program"]
    page_routines = [row for kind, row in shown if kind == "routine"]
    has_next = start + MANAGE_PAGE_SIZE < total
    has_workouts = await db.count_workouts(user_id) > 0
    if programs or routines:
        text = i18n.t("routine.manage.header") + i18n.t("routine.manage.intro")
    else:
        # Порядок предложений не случаен: готовая программа появляется в один
        # тап и ничего не стоит, а сборка с тренером — это переписка. Раньше все
        # три способа были равнозначны, и выбирать между ними приходилось до
        # того, как человек понял, что вообще выбирает.
        text = i18n.t("routine.manage.header") + i18n.t("routine.manage.empty")
    # «⬅️ Назад» вместо «🏠 Меню», когда сюда попали с экрана выбора группы
    # мышц/упражнения свежей тренировки (см. rt_manage) — иначе единственный
    # путь обратно был через главное меню, хотя тренировка уже начата и ждёт
    # ровно там, откуда пришли.
    back_to_picker = bool((await state.get_data()).get("rt_manage_from_picker"))
    kb = keyboards.routines_manage_keyboard(
        page_programs,
        page_routines,
        has_workouts=has_workouts,
        back_to_picker=back_to_picker,
        page=page,
        has_next=has_next,
        coach_names=await db.coach_names_by_program(user_id),
    )
    if isinstance(event, CallbackQuery):
        await ui.safe_edit(event, text, reply_markup=kb, parse_mode="HTML")
    else:
        await event.answer(text, reply_markup=kb, parse_mode="HTML")


@router.callback_query(F.data == "rt:noop")
async def rt_noop(callback: CallbackQuery):
    """Заглушка на месте неуместной стрелки.

    Клавиатур с такими кнопками больше не собирается — стрелка везде одна и
    ходит по кругу, — но экраны с ними висят в чатах и тапабельны вечно, а без
    обработчика тап улетел бы в фолбэк и выкинул человека в главное меню."""
    await callback.answer()


@router.callback_query(F.data.startswith("rt:mpage:"))
async def rt_manage_page(callback: CallbackQuery, state: FSMContext):
    """Листание списка программ. Экран пересобирается заново, а не хранит
    страницу в состоянии: между тапами программу могли удалить или добавить с
    другого экрана, и страница, посчитанная по старому списку, показала бы
    пустоту (show_manage поэтому же прижимает номер к последней существующей)."""
    await show_manage(callback, state, page=int(callback.data.split(":")[2]))
    await callback.answer()


@router.callback_query(F.data == "rt:manage")
async def rt_manage(callback: CallbackQuery, state: FSMContext):
    # Со свежей, ещё не начатой тренировки («🗂 Выбрать программу» на экране
    # выбора группы мышц) сюда попадают в процессе старта — запоминаем это,
    # чтобы «⬅️ Назад»/«🏠 Меню» ниже вернул именно туда, а не в главное меню
    # мимо уже начатой тренировки (см. show_manage, rt_menu).
    from_picker = await state.get_state() == WorkoutFlow.picking_group
    await state.set_state(None)
    await state.update_data(rt_manage_from_picker=from_picker)
    await show_manage(callback, state)
    await callback.answer()


def _catalog_source(program):
    """Каталожная карточка, из которой выросла эта программа, или None.

    Ключ каталога лежит в programs.source_ref (seed_data.instantiate_program),
    и по нему берутся две вещи: строка meta («кому это и как часто»), которой в
    базе нет вовсе, и описание для программ, добавленных до появления колонки
    programs.description. Программа могла прийти и из чужого экспорта
    (source='import'), где source_ref — это @username, а не ключ: промах по
    словарю тут нормальный случай, а не ошибка.
    """
    if program["source"] != "catalog":
        return None
    return PROGRAM_BY_KEY.get(program["source_ref"] or "")


async def _owned_program(event, program_id: int):
    program = await db.get_program(program_id)
    if program is None or program["user_id"] != event.from_user.id:
        if isinstance(event, CallbackQuery):
            await event.answer(i18n.t("routine.alert.program_not_found"), show_alert=True)
        return None
    return program


# Пустой день — это чаще всего только что созданный «📄 Пустой день», а не
# последствие архивации. Про архив тут говорили всегда, и на свежесозданном дне
# бот объяснял пустоту событием, которого не было. Говорим, что делать дальше:
# кнопка «✏️ Редактировать → Изменить состав» — ровно то, зачем такой день и
# заводят.
def _empty_day_line() -> str:
    return i18n.t("routine.day.empty")


# Стрелка одна и ходит по кругу, поэтому объясняем — иначе «⬆️» у первого дня
# выглядит сломанной кнопкой, хотя она отправляет его в конец.
def _day_order_text() -> str:
    return i18n.t("routine.day.order_hint")


def _days_ago_label(iso: str, today: dt.date) -> str:
    days = (today - dt.datetime.fromisoformat(iso).date()).days
    if days <= 0:
        return i18n.t("routine.today")
    if days == 1:
        return i18n.t("routine.yesterday")
    return i18n.t("routine.days_ago", n=days)


async def _day_composition_blocks(days, *, history=None, today=None) -> list[str]:
    """Дни программы с их составом — по блоку на день.

    `history`/`today` дописывают к имени дня «· вчера» / «· ещё не делал»: это
    нужно экрану программы, где выбирают, куда идти сегодня, и лишнее на экране
    правок, где выбирают, что менять.
    """
    blocks = []
    for day in days:
        exercises = await db.list_routine_exercises(day["id"])
        ex_lines = [
            f"• {escape(ex['display_name'])}" + (f" — {escape(ex['target'])}" if ex["target"] else "")
            for ex in exercises
        ] or [_empty_day_line()]
        when = ""
        if history is not None:
            entry = history.get(day["id"])
            when = (
                f" <i>· {_days_ago_label(entry[0], today)}</i>" if entry
                else f" <i>· {i18n.t('routine.day.never_done')}</i>"
            )
        blocks.append("\n".join([f"<b>{escape(day['name'])}</b>{when}", *ex_lines]))
    return blocks


# Дней на странице экрана одной программы. Меньше, чем в списке программ: тут
# под каждым днём ещё и его состав в тексте, а текст режется по лимиту Telegram
# (ui.fit_to_limit) — шесть дней со своими упражнениями в 4096 символов влезают
# с запасом, и подписи под кнопками совпадают с тем, что написано выше.
PROGRAM_DAYS_PAGE_SIZE = 6


async def _show_program(event, state: FSMContext, program_id: int, page: int = 0) -> None:
    """Экран одной программы: что в ней, какой день сегодня и когда что делалось.

    Раньше это был просто список одинаковых кнопок с именами дней: какой из них
    следующий, человек держал в голове сам — при том, что бот это знает
    (workouts.routine_id пишется с самого начала и до сих пор кормил ровно один
    экран). Давность по каждому дню тут же показывает и перекос: «ноги — 19 дней
    назад» видно, не открывая ничего.
    """
    program = await _owned_program(event, program_id)
    if program is None:
        return
    days = await db.list_program_days_by_id(program_id)
    history = await db.program_day_history(program_id)
    today = timeutil.user_today(await db.get_user(event.from_user.id))
    next_day = await db.next_program_day(program_id)

    # Одна страница дней — и в тексте, и на кнопках: раньше текст резался по
    # лимиту Telegram, а кнопки не резались, и на двух-трёх десятках дней экран
    # предлагал нажать на день, которого в тексте уже не было.
    page = max(0, min(page, max(0, (len(days) - 1) // PROGRAM_DAYS_PAGE_SIZE)))
    start = page * PROGRAM_DAYS_PAGE_SIZE
    page_days = days[start : start + PROGRAM_DAYS_PAGE_SIZE]
    has_next = start + PROGRAM_DAYS_PAGE_SIZE < len(days)

    day_blocks = await _day_composition_blocks(page_days, history=history, today=today)

    header = [f"🗂 <b>{escape(program['name'])}</b>"]
    # По workouts.program_id, а не sum() по дням из program_day_history — дни
    # можно удалить, а тренировки по ним честно остаются в истории, и счётчик
    # не должен проседать следом (находка 22).
    total = await db.program_total_workouts(program_id)
    catalog = _catalog_source(program)
    # Счётчик и meta — одной строкой через «·», как в самой meta: две подряд
    # курсивные строки под заголовком читаются как сбитая вёрстка.
    subtitle = []
    # Назначил живой тренер (coach_service.assign_program) — «Тренер: Иван»,
    # той же подписью, что в приложении.
    coach_name = (await db.coach_names_by_program(event.from_user.id)).get(program_id)
    if coach_name:
        subtitle.append(escape(i18n.t("program.from_coach", name=coach_name)))
    if total:
        subtitle.append(i18n.t("routine.program.workouts_count", n=total))
    if catalog is not None:
        # Через локализатор, а не catalog["meta"] напрямую: в самом словаре
        # meta лежит по-русски (seed_data держит русскую сторону литералами, а
        # остальные языки — в каталоге локалей), и на английском аккаунте эта
        # строка была единственной кириллицей на всём экране. Соседние экраны —
        # список каталога и превью — локализатор зовут с самого начала.
        subtitle.append(escape(seed_data.localized_program_meta(catalog["key"], i18n.get_lang())))
    if subtitle:
        header.append(f"<i>{' · '.join(subtitle)}</i>")
    # Экран программы состоял из одних списков упражнений: зачем эта программа
    # такая — не помнил никто, включая того, кто заказал её у тренера. Описание
    # пишется при создании (programs.description) всеми дверьми сразу; у
    # каталожных программ, добавленных до этой колонки, оно берётся из
    # seed_data по ключу — там оно и так было.
    description = program["description"] or (
        seed_data.localized_program_description(catalog["key"], i18n.get_lang())
        if catalog else None
    )
    if description:
        header.append(f"\n{escape(description)}")
    deload_note = formatting.format_deload_note(program["deload_every_weeks"])
    if deload_note:
        header.append(f"\n{escape(deload_note)}")
    tail = (
        i18n.t("routine.program.next_day", name=escape(next_day["name"]))
        if next_day is not None and history
        else i18n.t("routine.program.pick_day")
    )
    text = "\n\n".join(["\n".join(header), "\n\n".join(day_blocks) or i18n.t("routine.program.no_days"), tail])
    # Кнопка «следующий день» поднята наверх на каждой странице — это главное
    # действие экрана. Клавиатура ищет этот день среди переданных, поэтому на
    # чужой странице его дописываем в начало: в общий список кнопок он не
    # попадёт, program_days_keyboard пропускает поднятый день.
    kb_days = list(page_days)
    if next_day is not None and all(d["id"] != next_day["id"] for d in kb_days):
        kb_days = [next_day, *kb_days]
    kb = keyboards.program_days_keyboard(
        kb_days, program_id, next_day_id=next_day["id"] if next_day else None,
        # По истории, а не по факту наличия дня: очередь есть только у той
        # программы, по которой уже ходили. Иначе кнопка называла «сегодняшним»
        # просто первый день списка.
        trained_before=bool(history),
        page=page,
        has_next=has_next,
    )
    if isinstance(event, CallbackQuery):
        await ui.safe_edit(event, text, reply_markup=kb, parse_mode="HTML")
    else:
        await event.answer(text, reply_markup=kb, parse_mode="HTML")


@router.callback_query(F.data.startswith("rt:prg:"))
async def rt_program(callback: CallbackQuery, state: FSMContext):
    # Номер страницы — необязательный четвёртый кусок: кнопки «rt:prg:<id>» без
    # него висят в старых чатах и в упоминаниях тренера, и тап по ним должен
    # открывать первую страницу, а не падать в фолбэк главного меню.
    parts = callback.data.split(":")
    page = int(parts[3]) if len(parts) > 3 else 0
    await _show_program(callback, state, int(parts[2]), page=page)
    await callback.answer()


@router.callback_query(F.data.startswith("rt:pgmedit:"))
async def rt_program_edit(callback: CallbackQuery, state: FSMContext):
    """«✏️ Изменить программу» — отдельный экран под все правки.

    Состав дней показывается и здесь: раньше экран сводился к имени и числу
    дней, и человек выбирал, какой день переименовать или куда добавить
    упражнение, не видя ни одного из них — приходилось возвращаться назад и
    держать состав в голове. Давность («· вчера») при этом не нужна: она про
    то, куда идти тренироваться, а не про то, что менять.
    """
    program_id = int(callback.data.split(":")[2])
    program = await _owned_program(callback, program_id)
    if program is None:
        return
    days = await db.list_program_days_by_id(program_id)
    blocks = await _day_composition_blocks(days)
    text = "\n\n".join(
        [
            f"⚙️ <b>{escape(program['name'])}</b>\n<i>{i18n.t('btn.program_days', n=len(days))}</i>",
            *blocks,
            i18n.t("routine.program.what_to_change"),
        ]
    )
    await ui.safe_edit(
        callback, text, reply_markup=keyboards.program_edit_keyboard(days, program_id),
        parse_mode="HTML",
    )
    await callback.answer()


@router.callback_query(F.data.startswith("rt:pgm:"))
async def rt_program_days_legacy(callback: CallbackQuery, state: FSMContext):
    """Старая ручка экрана программы — id одного из её дней.

    Программа не имела собственного id, и экран открывался «якорем»
    MAX(routine.id). Такие кнопки живут в чатах пользователей и после релиза,
    поэтому разрешаем их в программу, а не роняем: сменить префикс дешевле, чем
    переучить уже отправленные сообщения (и безопаснее, чем переиспользовать
    rt:pgm под новые id — тогда старая кнопка открыла бы чужую программу).
    """
    anchor = await _owned_routine(callback, int(callback.data.split(":")[2]))
    if anchor is None:
        return
    if anchor["program_id"] is None:
        await _show_routine_detail(callback, state, anchor["id"])
    else:
        await _show_program(callback, state, anchor["program_id"])
    await callback.answer()


@router.callback_query(F.data == "rt:menu")
async def rt_menu(callback: CallbackQuery, state: FSMContext):
    if (await state.get_data()).get("rt_manage_from_picker"):
        from handlers.workout import _picker_screen_groups

        await state.set_state(WorkoutFlow.picking_group)
        await state.update_data(rt_manage_from_picker=False)
        await _picker_screen_groups(callback, state)
        await callback.answer()
        return
    from handlers.workout import _show_main_menu
    await _show_main_menu(callback, state)
    await callback.answer()


# ---------- ready-made programs ----------

@router.callback_query(F.data == "rt:programs")
async def rt_programs(callback: CallbackQuery, state: FSMContext):
    # Кнопка вмещает только название, и до этого весь выбор человек делал по
    # нему одному: чем «Верх / Низ» отличается от «Push/Pull/Legs» и
    # какая из них про два вечера в неделю, выяснялось только заходом внутрь
    # каждой. Строка meta у каждой программы уже написана — показываем её
    # списком над кнопками, в том же порядке.
    lang = i18n.get_lang()
    catalog = "\n".join(
        "<b>{}</b> — {}".format(
            escape(seed_data.localized_program_name(p["key"], lang)),
            escape(seed_data.localized_program_meta(p["key"], lang)),
        )
        for p in WORKOUT_PROGRAMS
    )
    text = i18n.t("routine.catalog.intro") + f"\n\n{catalog}"
    kb = keyboards.programs_catalog_keyboard(WORKOUT_PROGRAMS)
    await ui.safe_edit(callback, text, reply_markup=kb, parse_mode="HTML")
    await callback.answer()


@router.callback_query(F.data.startswith("rt:prog:"))
async def rt_program_detail(callback: CallbackQuery, state: FSMContext):
    key = callback.data.split(":", 2)[2]
    program = PROGRAM_BY_KEY.get(key)
    if program is None:
        await callback.answer(i18n.t("routine.alert.catalog_program_not_found"), show_alert=True)
        return
    days = program["days"]
    lang = i18n.get_lang()
    # Разбор по дням — плоским текстом, без сворачивающегося блока: состав как
    # раз то, по чему решают, брать программу или нет, а тоггл прячет его за
    # лишним тапом (то же самое сделано на экране дней своей программы).
    #
    # Всё, что тут показано, — данные каталога, а не текст хендлера: в
    # WORKOUT_PROGRAMS названия навсегда русские (ключ программы служит там
    # идентификатором), и язык выбирается на рендере. Упражнения внутри дня
    # названы каноническими именами шаблонов, поэтому им нужен тот же
    # localized_exercise_name, что и в пикере каталога.
    day_blocks = [
        "\n".join([
            f"<b>{escape(seed_data.localized_program_day_name(key, i, lang))}</b>",
            *(
                "• {} — {}".format(
                    escape(seed_data.localized_exercise_name(ex, lang)),
                    escape(seed_data.localized_target(target, lang)),
                )
                for ex, target in exercises
            ),
        ])
        for i, (_day_name, exercises) in enumerate(days)
    ]
    text = "\n\n".join([
        "✨ <b>{}</b>\n<i>{}</i>".format(
            escape(seed_data.localized_program_name(key, lang)),
            escape(seed_data.localized_program_meta(key, lang)),
        ),
        escape(seed_data.localized_program_description(key, lang)),
        f"<b>{i18n.t('btn.program_days', n=len(days))}:</b>\n" + "\n\n".join(day_blocks),
    ])
    kb = keyboards.program_detail_keyboard(key)
    # Обложка программы (seed_data.program_cover_file) — фото с этим же текстом
    # подписью, но только пока подпись влезает в лимит Telegram целиком: резать
    # состав дней ради картинки нельзя, без неё экран — прежний текст.
    cover = seed_data.program_cover_file(key)
    if cover and formatting.telegram_length(text) <= formatting.CAPTION_LIMIT:
        with open(cover, "rb") as fh:
            photo = fh.read()
        await ui.safe_edit_photo(callback, photo, os.path.basename(cover), text, reply_markup=kb, parse_mode="HTML")
    else:
        await ui.safe_edit(callback, text, reply_markup=kb, parse_mode="HTML")
    await callback.answer()


@router.callback_query(F.data.startswith("rt:progadd:"))
async def rt_program_add(callback: CallbackQuery, state: FSMContext):
    """«➕ Добавить себе» на каталожной программе.

    Раньше это был безусловный INSERT: второй тап (а на подвисшей связи он
    случается сам собой) дописывал те же дни в программу с тем же именем, и
    трёхдневный PPL превращался в «PPL · 9 дней» из трёх одинаковых троек,
    неразличимых по названию. Теперь имя занято → спрашиваем.
    """
    key = callback.data.split(":", 2)[2]
    program = PROGRAM_BY_KEY.get(key)
    if program is None:
        await callback.answer(i18n.t("routine.alert.catalog_program_not_found"), show_alert=True)
        return
    user_id = callback.from_user.id
    over_budget = await db.routine_budget(user_id, len(program["days"]))
    if over_budget:
        await callback.answer(over_budget, show_alert=True)
        return

    # Имя ищем и показываем локализованное: в базу при добавлении легло именно
    # оно (см. seed_data.instantiate_program), и проверка занятости по русскому
    # имени у англоязычного не нашла бы его собственную программу.
    program_name = seed_data.localized_program_name(key, i18n.get_lang())
    existing = await db.find_program_by_name(user_id, program_name)
    if existing is not None:
        await ui.safe_edit(
            callback,
            i18n.t("routine.program.already_have", name=escape(program_name)),
            reply_markup=keyboards.program_name_taken_keyboard(
                existing["id"], back_cb=f"rt:prog:{key}", add_cb=f"rt:progadd2:{key}"
            ),
            parse_mode="HTML",
        )
        await callback.answer()
        return

    revived: list[int] = []
    program_id = await seed_data.instantiate_program(user_id, key, program_name, revived)
    await _answer_program_added(
        callback,
        i18n.t("routine.program.added", days=i18n.t("btn.program_days", n=len(program["days"]))),
        revived,
    )
    await _show_program(callback, state, program_id)


# Потолок Bot API на текст answerCallbackQuery (и тоста, и алерта).
_CALLBACK_ANSWER_LIMIT = 200


async def _answer_program_added(callback: CallbackQuery, text: str, revived: list[int]) -> None:
    """Подтверждение «Добавил программу» — и, если программа достала что-то из
    архива (seed_data.instantiate_program), сказать об этом, а не вернуть
    упражнение в список молча. Тогда это алерт, а не тост: его надо прочитать.
    Длинный список имён в алерт не влезет — тогда отдельным сообщением."""
    if not revived:
        await callback.answer(text)
        return
    names = []
    for ex_id in revived:
        ex = await db.get_exercise(ex_id)
        if ex is not None:
            names.append(i18n.t("routine.program.unarchived_item", name=ex["display_name"]))
    notice = i18n.t("routine.program.unarchived", n=len(names), names=", ".join(names))
    full = f"{text}\n\n{notice}"
    if len(full) <= _CALLBACK_ANSWER_LIMIT:
        await callback.answer(full, show_alert=True)
        return
    await callback.answer(text)
    if callback.message is not None:
        await callback.message.answer(notice)


@router.callback_query(F.data.startswith("rt:progadd2:"))
async def rt_program_add_copy(callback: CallbackQuery, state: FSMContext):
    """«Добавить второй копией» — тот же каталожный сплит под свободным именем.
    Иногда это осмысленно (вторая версия под правку), просто не молча."""
    key = callback.data.split(":", 2)[2]
    program = PROGRAM_BY_KEY.get(key)
    if program is None:
        await callback.answer(i18n.t("routine.alert.catalog_program_not_found"), show_alert=True)
        return
    user_id = callback.from_user.id
    over_budget = await db.routine_budget(user_id, len(program["days"]))
    if over_budget:
        await callback.answer(over_budget, show_alert=True)
        return
    # То же локализованное имя, что и при обычном добавлении: вторая копия
    # каталожной программы обязана называться на языке владельца.
    name = await db.unique_program_name(
        user_id, seed_data.localized_program_name(key, i18n.get_lang())
    )
    revived: list[int] = []
    program_id = await seed_data.instantiate_program(user_id, key, name, revived)
    await _answer_program_added(callback, i18n.t("routine.program.added_as", name=name), revived)
    await _show_program(callback, state, program_id)


async def _owned_routine(event, routine_id: int):
    routine = await db.get_routine(routine_id)
    if routine is None or routine["user_id"] != event.from_user.id:
        if isinstance(event, CallbackQuery):
            await event.answer(i18n.t("routine.alert.program_not_found"), show_alert=True)
        return None
    return routine


async def _show_routine_detail(event, state: FSMContext, routine_id: int) -> None:
    routine = await _owned_routine(event, routine_id)
    if routine is None:
        return
    exercises = await db.list_routine_exercises(routine_id)
    program_name = routine["program_name"]
    if program_name:
        lines = [
            f"🗂 <b>{escape(program_name)}</b>",
            f"<b>{escape(routine['name'])}</b>",
            "",
        ]
    else:
        lines = [f"🗂 <b>{escape(routine['name'])}</b>", ""]
    if exercises:
        for i, ex in enumerate(exercises, start=1):
            suffix = f" — {escape(ex['target'])}" if ex["target"] else ""
            lines.append(f"{i}. {escape(ex['display_name'])}{suffix}")
    else:
        lines.append(_empty_day_line())
    kb = keyboards.routine_detail_keyboard(routine_id, program_id=routine["program_id"])
    text = "\n".join(lines)
    if isinstance(event, CallbackQuery):
        await ui.safe_edit(event, text, reply_markup=kb, parse_mode="HTML")
    else:
        await event.answer(text, reply_markup=kb, parse_mode="HTML")


async def _show_routine_editor(event, state: FSMContext, routine_id: int) -> None:
    routine = await _owned_routine(event, routine_id)
    if routine is None:
        return
    # Все правки состава приходят сюда, поэтому и остаток плана идущей
    # тренировки подтягиваем здесь — одной точкой (находка 5).
    from handlers.workout import resync_plan_with_routine

    note = await resync_plan_with_routine(state, routine_id)
    exercises = await db.list_routine_exercises(routine_id)
    title = f"{routine['program_name']} · {routine['name']}" if routine["program_name"] else routine["name"]
    lines = [f"✏️ <b>{escape(title)}</b>", ""]
    if exercises:
        # Состав — нумерованным списком в тексте, потому что в подписи кнопки он
        # не помещался: с четырьмя колонками Telegram сжимал название до
        # «Пр…×5–10». Кнопки ниже ссылаются на эти же номера.
        lines += [
            f"{i}. {escape(ex['display_name'])}"
            + (f" — {escape(ex['target'])}" if ex["target"] else "")
            for i, ex in enumerate(exercises, start=1)
        ]
        # Списком, а не одной строкой через запятые: тап по названию — единственное
        # действие тут, о котором нельзя догадаться по самой кнопке (иконки ⬆️ и 🗑
        # говорят за себя, а название выглядит подписью, а не кнопкой). Раз оно
        # держится на подсказке, подсказка обязана быть заметной и говорить, что
        # именно поменяется.
        lines += [
            "",
            i18n.t("routine.edit.what_you_can_do"),
            i18n.t("routine.edit.hint_tap"),
            i18n.t("routine.edit.hint_up"),
            i18n.t("routine.edit.hint_remove"),
        ]
    else:
        lines.append(i18n.t("routine.edit.no_exercises"))
    if note:
        lines += ["", f"🔄 {escape(note)}"]
    kb = keyboards.routine_edit_keyboard(
        routine_id, [(ex["id"], ex["display_name"], ex["target"]) for ex in exercises]
    )
    text = "\n".join(lines)
    if isinstance(event, CallbackQuery):
        await ui.safe_edit(event, text, reply_markup=kb, parse_mode="HTML")
    else:
        await event.answer(text, reply_markup=kb, parse_mode="HTML")


@router.callback_query(F.data.startswith("rt:view:"))
async def rt_view(callback: CallbackQuery, state: FSMContext):
    routine_id = int(callback.data.split(":")[2])
    await _show_routine_detail(callback, state, routine_id)
    await callback.answer()


@router.callback_query(F.data.startswith("rt:editmenu:"))
async def rt_edit_menu(callback: CallbackQuery, state: FSMContext):
    routine_id = int(callback.data.split(":")[2])
    routine = await _owned_routine(callback, routine_id)
    if routine is None:
        return
    await ui.safe_edit(
        callback, f"✏️ <b>{escape(routine['name'])}</b>",
        reply_markup=keyboards.routine_edit_menu_keyboard(
            routine_id, is_day=routine["program_id"] is not None
        ),
        parse_mode="HTML",
    )
    await callback.answer()


@router.callback_query(F.data.startswith("rt:edit:"))
async def rt_edit(callback: CallbackQuery, state: FSMContext):
    routine_id = int(callback.data.split(":")[2])
    await _show_routine_editor(callback, state, routine_id)
    await callback.answer()


async def _show_routine_source_picker(callback: CallbackQuery, state: FSMContext, page: int) -> None:
    """Список прошлых тренировок, из которых можно собрать программу.

    Каждая тренировка расписана в тексте — дата и все её упражнения с группами,
    — а кнопка несёт только номер и дату, как на экране «повторить тренировку»
    (workout._repeat_list_screen). До этого имена упражнений жили в подписи
    кнопки и обрезались на тридцатом знаке: у человека, который ходит по одному
    сплиту, все кнопки читались одинаково («03.08 — conventional deadlift,
    seated…»), и выбирать приходилось наугад.
    """
    user_id = callback.from_user.id
    total = await db.count_workouts(user_id)
    workouts = await db.list_workouts(user_id, limit=ROUTINE_SOURCE_PAGE_SIZE, offset=page * ROUTINE_SOURCE_PAGE_SIZE)
    items = []
    blocks = []
    for i, w in enumerate(workouts, start=1 + page * ROUTINE_SOURCE_PAGE_SIZE):
        date_label = formatting.format_date_ru(dt.datetime.fromisoformat(w["started_at"]))
        items.append({"id": w["id"], "label": f"{i} - {date_label}"})
        blocks.append(formatting.workout_pick_block(
            i, date_label, await view_builder.workout_pick_exercises(w["id"])
        ))
    has_next = (page + 1) * ROUTINE_SOURCE_PAGE_SIZE < total
    kb = keyboards.routine_source_picker_keyboard(items, page, has_next)
    text = (
        i18n.t("routine.source.pick_workout") + "\n\n" + "\n\n".join(blocks)
        if items else i18n.t("routine.source.no_workouts")
    )
    await state.update_data(routine_source_page=page)
    await ui.safe_edit(callback, text, reply_markup=kb, parse_mode="HTML")


@router.callback_query(F.data.startswith("rt:pickw:page:"))
async def rt_pickw_page(callback: CallbackQuery, state: FSMContext):
    page = int(callback.data.split(":")[3])
    await _show_routine_source_picker(callback, state, page)
    await callback.answer()


async def _show_routine_source_preview(callback: CallbackQuery, workout_id: int) -> None:
    """Full exercise list of the tapped workout, with a confirm/back choice — the
    picker's button label is truncated, so this is where the user actually sees
    what they're about to base a program on."""
    workout = await db.get_workout(workout_id)
    if workout is None or workout["user_id"] != callback.from_user.id:
        await callback.answer(i18n.t("routine.alert.workout_gone"), show_alert=True)
        return
    date_label = formatting.format_date_ru(dt.datetime.fromisoformat(workout["started_at"]))
    blocks = await view_builder.build_block_views(workout_id)
    lines = [f"📋 <b>{escape(date_label)}</b>", ""]
    if blocks:
        for i, b in enumerate(blocks, start=1):
            sets_str = ", ".join(
                formatting.format_set(w, r, rpe)
                for (w, r), rpe in zip(b.sets, b.set_rpes or [None] * len(b.sets), strict=True)
            )
            lines.append(f"{i}. <b>{escape(b.exercise_name)}</b>")
            if sets_str:
                lines.append(f"   {sets_str}")
    else:
        lines.append(i18n.t("routine.source.no_exercises"))
    lines.append("")
    lines.append(i18n.t("routine.source.confirm"))
    kb = keyboards.routine_source_preview_keyboard(workout_id)
    await ui.safe_edit(callback, "\n".join(lines), reply_markup=kb, parse_mode="HTML")


@router.callback_query(F.data.startswith("rt:pickw:item:"))
async def rt_pickw_item(callback: CallbackQuery, state: FSMContext):
    workout_id = int(callback.data.split(":")[3])
    await _show_routine_source_preview(callback, workout_id)
    await callback.answer()


@router.callback_query(F.data == "rt:pickw:back")
async def rt_pickw_back(callback: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    await _show_routine_source_picker(callback, state, data.get("routine_source_page", 0))
    await callback.answer()


@router.callback_query(F.data.startswith("rt:pickw:use:"))
async def rt_pickw_use(callback: CallbackQuery, state: FSMContext):
    workout_id = int(callback.data.split(":")[3])
    workout = await db.get_workout(workout_id)
    if workout is None or workout["user_id"] != callback.from_user.id:
        await callback.answer(i18n.t("routine.alert.workout_gone"), show_alert=True)
        return
    over_budget = await db.routine_budget(callback.from_user.id, 1)
    if over_budget:
        await callback.answer(over_budget, show_alert=True)
        return
    data = await state.get_data()
    program_id = data.get("day_program_id") if data.get("day_from_workout") else None
    await state.set_state(RoutineFlow.naming)
    await state.update_data(routine_source_workout_id=workout_id)
    kind = "day" if program_id else "program"
    await ui.safe_edit(
        callback,
        i18n.t("routine.naming.prompt", kind=kind),
        reply_markup=keyboards.cancel_keyboard(f"rt:prg:{program_id}" if program_id else "rt:manage"),
    )
    await callback.answer()


@router.callback_query(F.data.startswith("rt:daypickw:"))
async def rt_day_from_workout(callback: CallbackQuery, state: FSMContext):
    """«➕ Добавить день → 🏋️ Из тренировки»: тот же выбор исходной
    тренировки, что и для новой программы, только результат становится днём уже
    существующей."""
    _, _, program_id_s, page_s = callback.data.split(":")
    program_id = int(program_id_s)
    if await _owned_program(callback, program_id) is None:
        return
    await state.update_data(day_program_id=program_id, day_from_workout=True, day_copy_from=None)
    await _show_routine_source_picker(callback, state, int(page_s))
    await callback.answer()


@router.message(StateFilter(RoutineFlow.naming), F.text)
async def rt_name_entered(message: Message, state: FSMContext):
    """Снимок тренировки как программа — или как ещё один день существующей.

    Схему подходов теперь берём из того, что человек реально сделал
    (db.create_routine_from_workout): этот путь был единственным из четырёх, где
    программа приезжала вообще без схемы, хотя подходы лежали рядом.
    """
    name, error = _valid_name(message.text)
    if error:
        await message.reply(error)
        return
    data = await state.get_data()
    workout_id = data["routine_source_workout_id"]
    program_id = data.get("day_program_id") if data.get("day_from_workout") else None
    if program_id is not None and await _owned_program(message, program_id) is None:
        program_id = None
    routine_id = await db.create_routine_from_workout(
        message.from_user.id, workout_id, name, program_id=program_id
    )
    await state.set_state(None)
    await state.update_data(day_from_workout=None, day_program_id=None)
    await _show_routine_detail(message, state, routine_id)
    if program_id is None:
        # Один снимок — это одиночная программа; человек, который полгода ходит
        # по своему А/Б, раньше получал две несвязанные строки в списке и никакого
        # способа их поженить. Предлагаем сделать из этого многодневку сразу.
        await message.answer(
            i18n.t("routine.suggest_multiday"),
            reply_markup=keyboards.yes_no_keyboard(
                yes_cb=f"rt:tomulti:{routine_id}", no_cb="rt:manage",
                yes_text=i18n.t("routine.btn.build_program"), no_text=i18n.t("btn.no"),
            ),
        )


@router.callback_query(F.data.startswith("rt:tomulti:"))
async def rt_to_multiday(callback: CallbackQuery, state: FSMContext):
    """Превратить только что снятую одиночную программу в первый день многодневки."""
    routine = await _owned_routine(callback, int(callback.data.split(":")[2]))
    if routine is None:
        return
    if routine["program_id"] is not None:
        await _show_program(callback, state, routine["program_id"])
        await callback.answer()
        return
    await state.set_state(RoutineFlow.naming_program)
    await state.update_data(multiday_seed_routine_id=routine["id"])
    await ui.safe_edit(
        callback,
        i18n.t("routine.naming.program_prompt"),
        reply_markup=keyboards.cancel_keyboard(f"rt:view:{routine['id']}"),
    )
    await callback.answer()


@router.message(StateFilter(RoutineFlow.naming_program), F.text)
async def rt_multiday_named(message: Message, state: FSMContext):
    name, error = _valid_name(message.text)
    if error:
        await message.reply(error)
        return
    data = await state.get_data()
    routine = await _owned_routine(message, data["multiday_seed_routine_id"])
    if routine is None:
        await state.set_state(None)
        await show_manage(message, state)
        return
    program_id = await db.create_program(message.from_user.id, name, source="workout")
    if program_id is None:
        await message.reply(i18n.t("routine.name.program_taken_pick_other"))
        return
    await db.move_routine_to_program(routine["id"], program_id)
    await state.set_state(None)
    await _show_program(message, state, program_id)


def _valid_name(raw: str) -> tuple[str | None, str | None]:
    """(имя, ошибка). Длину режем на входе: имя едет в подпись кнопки списка, и
    полотно на 500 символов разносит вёрстку того самого экрана, с которого его
    только и можно переименовать обратно. Потолок тот же, которым AI-тренер
    режет собственные названия."""
    name = raw.strip()
    if not name:
        return None, i18n.t("routine.name.empty")
    if len(name) > config.MAX_PROGRAM_NAME_LENGTH:
        return None, i18n.t("routine.name.too_long", max=config.MAX_PROGRAM_NAME_LENGTH)
    return name, None


@router.callback_query(F.data.startswith("rt:rename:"))
async def rt_rename(callback: CallbackQuery, state: FSMContext):
    routine_id = int(callback.data.split(":")[2])
    routine = await _owned_routine(callback, routine_id)
    if routine is None:
        return
    await state.set_state(RoutineFlow.renaming)
    await state.update_data(routine_rename_id=routine_id)
    # «Название программы» на дне многодневки — то же слово для другого объекта:
    # переименуется день, а программа останется как была.
    kind = "day" if routine["program_id"] is not None else "program"
    await ui.safe_edit(
        callback, i18n.t("routine.rename.prompt", kind=kind),
        reply_markup=keyboards.cancel_keyboard(f"rt:view:{routine_id}"),
    )
    await callback.answer()


@router.message(StateFilter(RoutineFlow.renaming), F.text)
async def rt_rename_entered(message: Message, state: FSMContext):
    name, error = _valid_name(message.text)
    if error:
        await message.reply(error)
        return
    data = await state.get_data()
    routine_id = data["routine_rename_id"]
    routine = await _owned_routine(message, routine_id)
    if routine is None:
        await state.set_state(None)
        await show_manage(message, state)
        return
    taken = await _name_taken(message.from_user.id, routine, name)
    if taken:
        # Многодневную программу от такого уже защищал rt_program_rename_entered
        # («Программа «X» у тебя уже есть»), а день и одиночная программа
        # переименовывались во что угодно молча. Два «Дня 1» в одной программе —
        # это две одинаковые кнопки на экране, из которых не выбрать.
        await message.reply(taken)
        return
    await db.rename_routine(routine_id, name)
    await state.set_state(None)
    await _show_routine_detail(message, state, routine_id)


async def _name_taken(user_id: int, routine, name: str) -> Optional[str]:
    """Занято ли имя — текстом ошибки, либо None.

    День сверяется с днями своей же программы (в разных программах «День 1»
    сколько угодно), одиночная программа — с другими одиночными и с именами
    многодневок: в списке 🗂 Программы они лежат вперемешку.
    """
    key = name.strip().lower()
    if routine["program_id"] is not None:
        siblings = await db.list_program_days_by_id(routine["program_id"])
        if any(d["id"] != routine["id"] and d["name"].strip().lower() == key for d in siblings):
            return i18n.t("routine.name.day_taken", name=name)
        return None
    others = await db.list_standalone_routines(user_id)
    if any(r["id"] != routine["id"] and r["name"].strip().lower() == key for r in others):
        return i18n.t("routine.name.program_taken", name=name)
    if await db.find_program_by_name(user_id, name) is not None:
        return i18n.t("routine.name.program_taken", name=name)
    return None


@router.callback_query(F.data.startswith("rt:pgmrename:"))
async def rt_program_rename(callback: CallbackQuery, state: FSMContext):
    """Programs recovered from old data carry a dated placeholder name (see
    db._group_program_days_saved_together) — this is how it stops being one."""
    program_id = int(callback.data.split(":")[2])
    program = await _owned_program(callback, program_id)
    if program is None:
        return
    await state.set_state(RoutineFlow.renaming_program)
    await state.update_data(program_rename_id=program_id)
    await ui.safe_edit(
        callback,
        i18n.t("routine.rename.program_prompt", name=escape(program["name"])),
        reply_markup=keyboards.cancel_keyboard(f"rt:prg:{program_id}"),
        parse_mode="HTML",
    )
    await callback.answer()


@router.message(StateFilter(RoutineFlow.renaming_program), F.text)
async def rt_program_rename_entered(message: Message, state: FSMContext):
    name, error = _valid_name(message.text)
    if error:
        await message.reply(error)
        return
    data = await state.get_data()
    program_id = data["program_rename_id"]
    program = await _owned_program(message, program_id)
    if program is None:
        await state.set_state(None)
        await show_manage(message, state)
        return
    if not await db.rename_program_by_id(program_id, name):
        # Раньше это было молчаливое слияние: UPDATE по program_name сливал две
        # программы в одну без единого вопроса, а разделить их обратно UI не умел.
        clash = await db.find_program_by_name(message.from_user.id, name)
        await state.update_data(program_merge_source=program_id, program_merge_target=clash["id"])
        await message.answer(
            i18n.t("routine.program.merge_offer", name=escape(name), other=escape(program["name"])),
            reply_markup=keyboards.yes_no_keyboard(
                yes_cb=f"rt:pgmmerge:{program_id}:{clash['id']}",
                no_cb=f"rt:pgmrename:{program_id}",
                yes_text=i18n.t("routine.btn.merge"), no_text=i18n.t("routine.btn.other_name"),
            ),
            parse_mode="HTML",
        )
        return
    await state.set_state(None)
    await _show_program(message, state, program_id)


@router.callback_query(F.data.startswith("rt:pgmmerge:"))
async def rt_program_merge(callback: CallbackQuery, state: FSMContext):
    _, _, source_s, target_s = callback.data.split(":")
    source_id, target_id = int(source_s), int(target_s)
    if await _owned_program(callback, source_id) is None:
        return
    if await _owned_program(callback, target_id) is None:
        return
    await db.merge_programs(callback.from_user.id, source_id, target_id)
    await state.set_state(None)
    await callback.answer(i18n.t("routine.program.merged"))
    await _show_program(callback, state, target_id)


@router.callback_query(F.data.startswith("rt:pgmcopy:"))
async def rt_program_copy(callback: CallbackQuery, state: FSMContext):
    """«📄 Дублировать программу» — копия со всеми днями, составом и схемами.

    Имя берём свободное («PPL (2)»), а не спрашиваем: копию делают, чтобы
    что-то в ней поменять, и лишний экран с вводом имени стоит между решением
    и результатом. Переименовать её — соседняя кнопка.
    """
    program_id = int(callback.data.split(":")[2])
    program = await _owned_program(callback, program_id)
    if program is None:
        return
    days = await db.list_program_days_by_id(program_id)
    over_budget = await db.routine_budget(callback.from_user.id, len(days))
    if over_budget:
        await callback.answer(over_budget, show_alert=True)
        return

    user_id = callback.from_user.id
    name = await db.unique_program_name(user_id, program["name"])
    copy_id = await db.create_program(
        user_id, name, source=program["source"], source_ref=program["source_ref"],
        deload_every_weeks=program["deload_every_weeks"],
    )
    for day in days:
        day_id = await db.create_routine(user_id, day["name"], program_id=copy_id)
        for ex in await db.list_routine_exercises(day["id"]):
            await db.append_routine_exercise(day_id, ex["exercise_id"], ex["target"])
            if ex["progression"]:
                entry = (await db.list_routine_exercises(day_id))[-1]
                await db.set_routine_exercise_progression(entry["id"], ex["progression"])
    await callback.answer(i18n.t("routine.program.copied_as", name=name))
    await _show_program(callback, state, copy_id)


@router.callback_query(F.data.startswith("rt:pgmdelask:"))
async def rt_program_delete_confirm(callback: CallbackQuery, state: FSMContext):
    program_id = int(callback.data.split(":")[2])
    program = await _owned_program(callback, program_id)
    if program is None:
        return
    days = await db.list_program_days_by_id(program_id)
    kb = keyboards.yes_no_keyboard(
        yes_cb=f"rt:pgmdelyes:{program_id}", no_cb=f"rt:prg:{program_id}",
        yes_text=i18n.t("btn.delete"), no_text=i18n.t("btn.cancel"),
    )
    await ui.safe_edit(
        callback,
        i18n.t(
            "routine.program.delete_confirm",
            name=escape(program["name"]), days=i18n.t("btn.program_days", n=len(days)),
        ),
        reply_markup=kb, parse_mode="HTML",
    )
    await callback.answer()


@router.callback_query(F.data.startswith("rt:pgmdelyes:"))
async def rt_program_delete(callback: CallbackQuery, state: FSMContext):
    program_id = int(callback.data.split(":")[2])
    if await _owned_program(callback, program_id) is None:
        return
    await db.delete_program_by_id(program_id)
    await callback.answer(i18n.t("routine.program.deleted"))
    await show_manage(callback, state)


@router.callback_query(F.data.startswith("rt:delask:"))
async def rt_delete_confirm(callback: CallbackQuery, state: FSMContext):
    """Удаление одного дня — и текст об этом честно говорит.

    Раньше и здесь, и на экране программы кнопка называлась «🗑 Удалить
    программу», а подтверждение — «Удалить программу?»: на дне это сносило один
    день, этажом выше — всё, и различить их было нечем.
    """
    routine_id = int(callback.data.split(":")[2])
    routine = await _owned_routine(callback, routine_id)
    if routine is None:
        return
    kb = keyboards.yes_no_keyboard(
        yes_cb=f"rt:delyes:{routine_id}", no_cb=f"rt:view:{routine_id}",
        yes_text=i18n.t("btn.delete"), no_text=i18n.t("btn.cancel"),
    )
    if routine["program_id"] is not None:
        text = i18n.t(
            "routine.delete.day_confirm",
            name=escape(routine["name"]), program=escape(routine["program_name"]),
        )
    else:
        text = i18n.t("routine.delete.program_confirm", name=escape(routine["name"]))
    await ui.safe_edit(callback, text, reply_markup=kb, parse_mode="HTML")
    await callback.answer()


@router.callback_query(F.data.startswith("rt:delyes:"))
async def rt_delete(callback: CallbackQuery, state: FSMContext):
    routine_id = int(callback.data.split(":")[2])
    routine = await _owned_routine(callback, routine_id)
    if routine is None:
        return
    program_id = routine["program_id"]
    await db.delete_routine(routine_id)
    await callback.answer(i18n.t("routine.delete.day_done" if program_id else "routine.delete.program_done"))
    # Назад туда, откуда пришли: удалив один день, ожидаешь увидеть программу без
    # него, а не весь список программ. Последний день уносит программу с собой
    # (см. db.delete_routine) — тогда возвращаться уже некуда.
    if program_id is not None and await db.get_program(program_id) is not None:
        await _show_program(callback, state, program_id)
    else:
        await show_manage(callback, state)


@router.callback_query(F.data.startswith("rt:start:"))
async def rt_start(callback: CallbackQuery, state: FSMContext):
    routine_id = int(callback.data.split(":")[2])
    routine = await _owned_routine(callback, routine_id)
    if routine is None:
        return

    active = await db.get_active_workout(callback.from_user.id)
    if active:
        if await db.list_exercise_ids_for_workout(active["id"]):
            # Dropping into the old session here would lose the program the user
            # just chose, and tapping "▶️ Начать" again would do the same thing —
            # a loop with no way forward. Offer the two real choices instead.
            started = dt.datetime.fromisoformat(active["started_at"])
            kb = keyboards.yes_no_keyboard(
                yes_cb=f"rt:finishprev:{routine_id}",
                no_cb=f"rt:resumeprev:{routine_id}",
                yes_text=i18n.t("routine.btn.finish_and_start"),
                no_text=i18n.t("routine.btn.return_to_it"),
            )
            if routine["program_name"]:
                program_phrase = i18n.t(
                    "routine.program_phrase.with_day",
                    program=escape(routine["program_name"]), day=escape(routine["name"]),
                )
            else:
                program_phrase = i18n.t("routine.program_phrase.plain", name=escape(routine["name"]))
            await ui.safe_edit(
                callback,
                i18n.t(
                    "routine.start.stale_workout",
                    date=formatting.format_date_ru(started), program=program_phrase,
                ),
                reply_markup=kb,
                parse_mode="HTML",
            )
            await callback.answer()
            return
        await db.discard_workout(active["id"])

    await _begin_routine_workout(callback, state, routine)
    await callback.answer()


async def _begin_routine_workout(callback: CallbackQuery, state: FSMContext, routine) -> None:
    """Create the workout and load the routine's first block. Assumes any
    previously active workout has already been dealt with."""
    from handlers.workout import _delete_message as wk_delete
    from handlers.workout import _picker_screen_groups, _reset_new_workout_scaffold, start_planned_workout

    exercises = await db.list_routine_exercises(routine["id"])
    planned = [
        {"exercise_ids": [ex["exercise_id"]], "targets": {ex["exercise_id"]: ex["target"]}}
        for ex in exercises
    ]

    await _reset_new_workout_scaffold(state)
    # routine_id: единственный след того, что тренировка шла по программе — сам
    # план живёт в FSM и исчезает вместе с ней. По нему экран старта показывает
    # программы, по которым человек ходит в последнее время.
    workout_id = await db.create_workout(callback.from_user.id, routine_id=routine["id"])
    await wk_delete(callback.message)
    sent = await callback.message.answer(i18n.t("routine.start.workout_by_program", name=routine["name"]))
    await state.update_data(
        workout_id=workout_id, live_chat_id=sent.chat.id, live_message_id=sent.message_id,
        last_by_exercise={}, planned_blocks=planned, plan_taken=None, plan_order=None,
    )
    if planned:
        await start_planned_workout(callback, state)
    else:
        await state.set_state(WorkoutFlow.picking_group)
        await _picker_screen_groups(callback, state)


@router.callback_query(F.data.startswith("rt:finishprev:"))
async def rt_finish_previous_and_start(callback: CallbackQuery, state: FSMContext):
    """"🏁 Завершить и начать" — close the stale session (keeping what's in it)
    and start the chosen program straight away."""
    routine_id = int(callback.data.split(":")[2])
    routine = await _owned_routine(callback, routine_id)
    if routine is None:
        return
    active = await db.get_active_workout(callback.from_user.id)
    if active:
        await db.delete_empty_blocks(active["id"])
        if await db.finish_workout(active["id"]):
            await coach_notify.notify_client_workout_finished(
                callback.from_user.id, active["id"], bot=callback.bot
            )
    await _begin_routine_workout(callback, state, routine)
    await callback.answer(i18n.t("routine.start.closed_previous"))


@router.callback_query(F.data.startswith("rt:resumeprev:"))
async def rt_resume_previous(callback: CallbackQuery, state: FSMContext):
    """"↩️ Вернуться к ней" — the other half of the same choice."""
    from handlers.workout import _enter_live

    active = await db.get_active_workout(callback.from_user.id)
    if active is None:
        await callback.answer(i18n.t("routine.start.no_active"))
        await _show_routine_detail(callback, state, int(callback.data.split(":")[2]))
        return
    await _enter_live(callback, state, active["id"])
    await callback.answer()


# ---------- days of a program: add, copy, reorder, take out ----------
#
# All four were impossible while a program was just the string its days shared:
# there was nothing to add a day *to*, order was implied by ascending id, and a
# day that landed in a program stayed there. A catalog three-day split could
# never grow a fourth day for arms — you rebuilt the whole thing.


@router.callback_query(F.data.startswith("rt:dayadd:"))
async def rt_day_add(callback: CallbackQuery, state: FSMContext):
    program_id = int(callback.data.split(":")[2])
    if await _owned_program(callback, program_id) is None:
        return
    over_budget = await db.routine_budget(callback.from_user.id, 1)
    if over_budget:
        await callback.answer(over_budget, show_alert=True)
        return
    days = await db.list_program_days_by_id(program_id)
    await ui.safe_edit(
        callback, i18n.t("routine.day.which_to_add"),
        reply_markup=keyboards.program_day_source_keyboard(program_id, days),
    )
    await callback.answer()


@router.callback_query(F.data.startswith("rt:dayblank:"))
async def rt_day_blank(callback: CallbackQuery, state: FSMContext):
    program_id = int(callback.data.split(":")[2])
    if await _owned_program(callback, program_id) is None:
        return
    await state.set_state(RoutineFlow.naming_day)
    await state.update_data(day_program_id=program_id, day_copy_from=None)
    await ui.safe_edit(
        callback, i18n.t("routine.naming.day_prompt"),
        reply_markup=keyboards.cancel_keyboard(f"rt:prg:{program_id}"),
    )
    await callback.answer()


@router.callback_query(F.data.startswith("rt:daycopy:"))
async def rt_day_copy(callback: CallbackQuery, state: FSMContext):
    """Копия существующего дня — база для «то же самое, но с другой грудью»."""
    source_id = int(callback.data.split(":")[2])
    source = await _owned_routine(callback, source_id)
    if source is None or source["program_id"] is None:
        return
    await state.set_state(RoutineFlow.naming_day)
    await state.update_data(day_program_id=source["program_id"], day_copy_from=source_id)
    await ui.safe_edit(
        callback, i18n.t("routine.naming.day_copy_prompt", name=escape(source["name"])),
        reply_markup=keyboards.cancel_keyboard(f"rt:prg:{source['program_id']}"),
        parse_mode="HTML",
    )
    await callback.answer()


@router.message(StateFilter(RoutineFlow.naming_day), F.text)
async def rt_day_named(message: Message, state: FSMContext):
    name, error = _valid_name(message.text)
    if error:
        await message.reply(error)
        return
    data = await state.get_data()
    program_id = data["day_program_id"]
    program = await _owned_program(message, program_id)
    if program is None:
        await state.set_state(None)
        await show_manage(message, state)
        return
    # Та же проверка, что на переименовании: живой прогон завёл в одной программе
    # два «Тест верх 2» подряд — на экране программы это две одинаковые кнопки,
    # из которых не выбрать, а «Копия «X»» предлагает имя тёзкой по умолчанию.
    key = name.strip().lower()
    if any(d["name"].strip().lower() == key for d in await db.list_program_days_by_id(program_id)):
        await message.reply(i18n.t("routine.name.day_taken", name=name))
        return
    routine_id = await db.create_routine(message.from_user.id, name, program_id=program_id)
    source_id = data.get("day_copy_from")
    if source_id is not None:
        for ex in await db.list_routine_exercises(source_id):
            await db.append_routine_exercise(routine_id, ex["exercise_id"], ex["target"])
            # Правило прогрессии — такая же часть дня, как схема подходов:
            # ручная копия без него молча теряла бы «+2.5 при закрытом
            # диапазоне», в отличие от «Дублировать программу» и AI-копии.
            if ex["progression"]:
                entry = (await db.list_routine_exercises(routine_id))[-1]
                await db.set_routine_exercise_progression(entry["id"], ex["progression"])
    await state.set_state(None)
    await _show_routine_detail(message, state, routine_id)


@router.callback_query(F.data.startswith("rt:dayorder:"))
async def rt_day_order(callback: CallbackQuery, state: FSMContext):
    program_id = int(callback.data.split(":")[2])
    if await _owned_program(callback, program_id) is None:
        return
    days = await db.list_program_days_by_id(program_id)
    await ui.safe_edit(
        callback, _day_order_text(),
        reply_markup=keyboards.program_day_order_keyboard(days, program_id),
    )
    await callback.answer()


@router.callback_query(F.data.startswith("rt:daymv:"))
async def rt_day_move(callback: CallbackQuery, state: FSMContext):
    _, _, routine_id_s, direction = callback.data.split(":")
    routine = await _owned_routine(callback, int(routine_id_s))
    if routine is None or routine["program_id"] is None:
        return
    await db.reorder_program_day(routine["id"], direction)
    days = await db.list_program_days_by_id(routine["program_id"])
    await ui.safe_edit(
        callback, _day_order_text(),
        reply_markup=keyboards.program_day_order_keyboard(days, routine["program_id"]),
    )
    await callback.answer()


@router.callback_query(F.data.startswith("rt:dayout:"))
async def rt_day_out(callback: CallbackQuery, state: FSMContext):
    """«Вынести из программы» — день становится одиночной программой."""
    routine = await _owned_routine(callback, int(callback.data.split(":")[2]))
    if routine is None:
        return
    if routine["program_id"] is None:
        await callback.answer(i18n.t("routine.day.already_standalone"))
        return
    await db.move_routine_to_program(routine["id"], None)
    await callback.answer(i18n.t("routine.day.taken_out"))
    await _show_routine_detail(callback, state, routine["id"])


# ---------- editing a saved routine's exercise list ----------
#
# Adding reuses the same shape as the live-workout picker (groups → exercises,
# with search and template forking) — a different prefix ("rtadd") targeting
# db.append_routine_exercise instead of opening a live block.
#
# Removing used to open a full confirmation screen — «Убрать «Жим»?» с
# «🗑 Убрать» / «❌ Отмена» — но состав правят чаще всего по несколько строк
# подряд, и экран, который целиком меняется и возвращается на каждый снос,
# отвлекал больше, чем берёг от опечатки. Полноценный undo сюда не встал:
# db.remove_routine_exercise убирает строку насовсем, а восстановить её на
# старом месте со старой схемой подходов значило бы пересобирать ряд заново
# через несколько запросов и рисковать гонкой между "Вернуть" и следующим
# тапом — сложнее, чем сама защита должна стоить. Вместо этого первый тап по
# 🗑 превращает именно эту кнопку в «❗ Точно?» (armed_re_id в
# keyboards.routine_edit_keyboard), а сам снос делает rt_remove_exercise по
# второму тапу на то же место; не дождавшись его, кнопка сама возвращается
# через RMEX_ARM_SECONDS — см. _revert_rmex_arm.

async def _revert_rmex_arm(
    bot, chat_id: int, message_id: int, routine_id: int, re_id: int, delay: float = RMEX_ARM_SECONDS
) -> None:
    await asyncio.sleep(delay)
    entry = await db.get_routine_exercise(re_id)
    if entry is None or entry["routine_id"] != routine_id:
        return  # успели подтвердить — экран уже перерисован без взведённой кнопки
    exercises = await db.list_routine_exercises(routine_id)
    kb = keyboards.routine_edit_keyboard(
        routine_id, [(ex["id"], ex["display_name"], ex["target"]) for ex in exercises]
    )
    with suppress(TelegramBadRequest):
        await bot.edit_message_reply_markup(chat_id=chat_id, message_id=message_id, reply_markup=kb)


@router.callback_query(F.data.startswith("rt:rmex:"))
async def rt_remove_exercise_confirm(callback: CallbackQuery, state: FSMContext):
    """Первый тап 🗑 не сносит строку — взводит ту же кнопку на
    RMEX_ARM_SECONDS. Сам снос делает rt_remove_exercise ниже по второму тапу
    на то же место."""
    _, _, routine_id_s, re_id_s = callback.data.split(":")
    routine_id, re_id = int(routine_id_s), int(re_id_s)
    routine = await _owned_routine(callback, routine_id)
    if routine is None:
        return
    entry = await db.get_routine_exercise(re_id)
    if entry is None or entry["routine_id"] != routine_id:
        await callback.answer(i18n.t("routine.exercise.already_removed"), show_alert=True)
        await _show_routine_editor(callback, state, routine_id)
        return
    exercises = await db.list_routine_exercises(routine_id)
    kb = keyboards.routine_edit_keyboard(
        routine_id,
        [(ex["id"], ex["display_name"], ex["target"]) for ex in exercises],
        armed_re_id=re_id,
    )
    message = callback.message
    with suppress(TelegramBadRequest):
        await message.edit_reply_markup(reply_markup=kb)
    await callback.answer(i18n.t("routine.exercise.tap_again_to_remove"))
    _spawn(_revert_rmex_arm(callback.bot, message.chat.id, message.message_id, routine_id, re_id))


@router.callback_query(F.data.startswith("rt:rmexyes:"))
async def rt_remove_exercise(callback: CallbackQuery, state: FSMContext):
    _, _, routine_id_s, re_id_s = callback.data.split(":")
    routine_id, re_id = int(routine_id_s), int(re_id_s)
    routine = await _owned_routine(callback, routine_id)
    if routine is None:
        return
    entry = await db.get_routine_exercise(re_id)
    if entry is None or entry["routine_id"] != routine_id:
        await callback.answer(i18n.t("routine.exercise.already_removed"), show_alert=True)
        await _show_routine_editor(callback, state, routine_id)
        return
    await db.remove_routine_exercise(re_id)
    await callback.answer(i18n.t("routine.exercise.removed"))
    await _show_routine_editor(callback, state, routine_id)


@router.callback_query(F.data.startswith("rt:extarget:"))
async def rt_edit_exercise_target(callback: CallbackQuery, state: FSMContext):
    """✏️ рядом с упражнением — поменять схему подходов, не трогая позицию.

    До этого «3×10» → «4×8» стоило до девяти тапов: убрать (с подтверждением),
    добавить заново, упражнение уезжало в конец, поднимать стрелками.
    """
    _, _, routine_id_s, re_id_s = callback.data.split(":")
    routine_id, re_id = int(routine_id_s), int(re_id_s)
    if await _owned_routine(callback, routine_id) is None:
        return
    entry = await db.get_routine_exercise(re_id)
    if entry is None or entry["routine_id"] != routine_id:
        await callback.answer(i18n.t("routine.exercise.already_removed"), show_alert=True)
        await _show_routine_editor(callback, state, routine_id)
        return
    exercise = await db.get_exercise(entry["exercise_id"])
    name = exercise["display_name"] if exercise else i18n.t("routine.exercise.generic_name")
    await state.set_state(RoutineFlow.editing_exercise_target)
    await state.update_data(rtedit_routine_id=routine_id, rtedit_re_id=re_id)
    current = i18n.t("routine.target.current", target=escape(entry["target"])) if entry["target"] else ""
    await ui.safe_edit(
        callback,
        i18n.t("routine.target.prompt", name=escape(name), current=current),
        reply_markup=keyboards.routine_exercise_target_keyboard("rt:extclear"),
        parse_mode="HTML",
    )
    await callback.answer()


@router.callback_query(StateFilter(RoutineFlow.editing_exercise_target), F.data == "rt:extclear")
async def rt_clear_exercise_target(callback: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    # Смотрим на правило до записи: set_routine_exercise_target его сбросит,
    # а пометку в ответе заслуживает только правило, которое реально было.
    entry = await db.get_routine_exercise(data["rtedit_re_id"])
    had_rule = entry is not None and entry["progression"]
    await db.set_routine_exercise_target(data["rtedit_re_id"], None)
    await state.set_state(None)
    await _show_routine_editor(callback, state, data["rtedit_routine_id"])
    await callback.answer(
        i18n.t("routine.target.cleared_with_progression" if had_rule else "routine.target.cleared")
    )


@router.message(StateFilter(RoutineFlow.editing_exercise_target), F.text)
async def rt_exercise_target_entered(message: Message, state: FSMContext):
    target = formatting.normalize_routine_target(message.text)
    if not target:
        await ui.reply_transient(message, i18n.t("routine.target.parse_error"))
        return
    data = await state.get_data()
    # Правило читаем до записи — set_routine_exercise_target сбрасывает его
    # вместе со старой схемой, а предупредить стоит только если оно было.
    entry = await db.get_routine_exercise(data["rtedit_re_id"])
    await db.set_routine_exercise_target(data["rtedit_re_id"], target)
    if entry is not None and entry["progression"]:
        await message.reply(i18n.t("routine.target.now_manual"))
    await state.set_state(None)
    await _show_routine_editor(message, state, data["rtedit_routine_id"])


@router.callback_query(F.data.startswith("rt:mvex:"))
async def rt_move_exercise(callback: CallbackQuery, state: FSMContext):
    _, _, routine_id_s, re_id_s, direction = callback.data.split(":")
    routine_id, re_id = int(routine_id_s), int(re_id_s)
    routine = await _owned_routine(callback, routine_id)
    if routine is None:
        return
    await db.reorder_routine_exercise(re_id, direction)
    await _show_routine_editor(callback, state, routine_id)
    await callback.answer()


async def _rtadd_groups_screen(callback: CallbackQuery, state: FSMContext) -> None:
    await state.set_state(RoutineFlow.adding_exercise_group)
    groups = await db.list_muscle_groups(callback.from_user.id)
    kb = keyboards.groups_keyboard(
        groups, prefix="rtadd", extra_buttons=[(i18n.t("btn.cancel"), "rtadd:cancel")], show_all=True
    )
    await ui.safe_edit(
        callback,
        i18n.t("routine.add.pick_group"),
        reply_markup=kb,
    )


@router.callback_query(F.data.startswith("rt:addex:"))
async def rt_add_exercise_start(callback: CallbackQuery, state: FSMContext):
    routine_id = int(callback.data.split(":")[2])
    if await _owned_routine(callback, routine_id) is None:
        return
    await state.update_data(rtadd_routine_id=routine_id, rtadd_group_id=None, rtadd_page=0)
    await _rtadd_groups_screen(callback, state)
    await callback.answer()


@router.callback_query(
    StateFilter(
        RoutineFlow.adding_exercise_group,
        RoutineFlow.adding_exercise_pick,
        RoutineFlow.adding_exercise_target,
    ),
    F.data == "rtadd:cancel",
)
async def rtadd_cancel(callback: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    routine_id = data.get("rtadd_routine_id")
    await state.set_state(None)
    if routine_id is not None:
        await _show_routine_editor(callback, state, routine_id)
    await callback.answer()


async def _rtadd_exercise_list_screen(callback: CallbackQuery, state: FSMContext) -> None:
    await state.set_state(RoutineFlow.adding_exercise_pick)
    data = await state.get_data()
    group_id = data.get("rtadd_group_id")
    page = data.get("rtadd_page", 0)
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
        exercises, prefix="rtadd", show_new_button=False, back_cb="back", page=page, has_next=has_next,
        show_catalog_button=group_id is not None,
    )
    # Тот же приём, что у экрана групп (routines: pick group) — «или просто
    # напиши название, например «жим»» вместо суховатого «для поиска».
    text = i18n.t("routine.add.pick_exercise" if exercises else "routine.add.empty_search")
    await ui.safe_edit(callback, text, reply_markup=kb)


@router.callback_query(StateFilter(RoutineFlow.adding_exercise_group), F.data.startswith("rtadd:grp:"))
async def rtadd_pick_group(callback: CallbackQuery, state: FSMContext):
    raw = callback.data.split(":")[2]
    group_id = None if raw == "all" else int(raw)
    await state.update_data(rtadd_group_id=group_id, rtadd_page=0)
    await _rtadd_exercise_list_screen(callback, state)
    await callback.answer()


@router.callback_query(StateFilter(RoutineFlow.adding_exercise_pick), F.data.startswith("rtadd:page:"))
async def rtadd_page(callback: CallbackQuery, state: FSMContext):
    page = int(callback.data.split(":")[2])
    await state.update_data(rtadd_page=page)
    await _rtadd_exercise_list_screen(callback, state)
    await callback.answer()


@router.callback_query(StateFilter(RoutineFlow.adding_exercise_pick), F.data == "rtadd:back")
async def rtadd_back_to_groups(callback: CallbackQuery, state: FSMContext):
    await _rtadd_groups_screen(callback, state)
    await callback.answer()


async def _rtadd_catalog_screen(callback: CallbackQuery, state: FSMContext) -> None:
    """Каталог упражнений — шаблоны выбранной группы, а не только свои: до
    этого экрана шаблон можно было добавить лишь угадав его название в поиске."""
    data = await state.get_data()
    group_id = data.get("rtadd_group_id")
    templates = await db.list_templates_in_group(group_id) if group_id is not None else []
    b = InlineKeyboardBuilder()
    for t in templates:
        # Templates are one shared, never-forked row per exercise — their
        # `display_name` stays the Russian catalog text forever (see
        # handlers.exercises._template_display_name), so it's localized here
        # at render time rather than shown as-is.
        label = seed_data.localized_exercise_name(t["name"], i18n.get_lang())
        b.row(InlineKeyboardButton(text=label, callback_data=f"rtadd:tpladd:{t['id']}"))
    b.row(InlineKeyboardButton(text=i18n.t("btn.back"), callback_data="rtadd:catalogback"))
    text = i18n.t("routine.add.templates_pick" if templates else "routine.add.templates_empty")
    await ui.safe_edit(callback, text, reply_markup=b.as_markup())


@router.callback_query(StateFilter(RoutineFlow.adding_exercise_pick), F.data == "rtadd:catalog")
async def rtadd_catalog(callback: CallbackQuery, state: FSMContext):
    await _rtadd_catalog_screen(callback, state)
    await callback.answer()


@router.callback_query(StateFilter(RoutineFlow.adding_exercise_pick), F.data == "rtadd:catalogback")
async def rtadd_catalog_back(callback: CallbackQuery, state: FSMContext):
    await _rtadd_exercise_list_screen(callback, state)
    await callback.answer()


async def _rtadd_finish(event, state: FSMContext, exercise_id: int, target: str | None = None) -> None:
    data = await state.get_data()
    routine_id = data["rtadd_routine_id"]
    # Дедуп, которого тут не было: и create_routine_from_program, и
    # create_routine_from_workout держат `seen`, а ручное добавление — нет.
    # Дубль потом даёт два одинаковых пункта в плане тренировки, а ручной выбор
    # снимает с плана оба сразу (см. workout._drop_planned_exercise).
    existing = [ex for ex in await db.list_routine_exercises(routine_id)
                if ex["exercise_id"] == exercise_id]
    if existing:
        await state.set_state(None)
        await _show_routine_editor(event, state, routine_id)
        if isinstance(event, CallbackQuery):
            await event.answer(i18n.t("routine.add.already_here"), show_alert=True)
        return
    await db.append_routine_exercise(routine_id, exercise_id, target)
    await db.touch_exercise_last_used(exercise_id)
    await state.set_state(None)
    # Back to the composition editor the "➕" was tapped from, so several
    # exercises can be added in a row.
    await _show_routine_editor(event, state, routine_id)
    if isinstance(event, CallbackQuery):
        await event.answer(i18n.t("routine.add.done"))


async def _rtadd_ask_target(callback: CallbackQuery, state: FSMContext, exercise_id: int) -> None:
    """After picking what to add, ask for a sets/reps scheme ("3x8-12") before
    it lands in the program — skippable, since not everyone tracks one."""
    await state.update_data(rtadd_exercise_id=exercise_id)
    await state.set_state(RoutineFlow.adding_exercise_target)
    await ui.safe_edit(
        callback,
        i18n.t("routine.target.ask"),
        reply_markup=keyboards.routine_exercise_target_keyboard("rtadd:notarget"),
    )
    await callback.answer()


@router.callback_query(StateFilter(RoutineFlow.adding_exercise_pick), F.data.startswith("rtadd:ex:"))
async def rtadd_pick_exercise(callback: CallbackQuery, state: FSMContext):
    ex_id = int(callback.data.split(":")[2])
    await _rtadd_ask_target(callback, state, ex_id)


@router.callback_query(
    StateFilter(RoutineFlow.adding_exercise_group, RoutineFlow.adding_exercise_pick),
    F.data.startswith("rtadd:tpladd:"),
)
async def rtadd_pick_template(callback: CallbackQuery, state: FSMContext):
    template_id = int(callback.data.split(":")[2])
    ex_id = await db.fork_exercise_from_template(callback.from_user.id, template_id)
    await _rtadd_ask_target(callback, state, ex_id)


@router.callback_query(StateFilter(RoutineFlow.adding_exercise_target), F.data == "rtadd:notarget")
async def rtadd_skip_target(callback: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    await _rtadd_finish(callback, state, data["rtadd_exercise_id"])


@router.message(StateFilter(RoutineFlow.adding_exercise_target), F.text)
async def rtadd_target_entered(message: Message, state: FSMContext):
    target = formatting.normalize_routine_target(message.text)
    if not target:
        await ui.reply_transient(message, i18n.t("routine.target.parse_error"))
        return
    data = await state.get_data()
    await _rtadd_finish(message, state, data["rtadd_exercise_id"], target)


@router.message(StateFilter(RoutineFlow.adding_exercise_group, RoutineFlow.adding_exercise_pick), F.text)
async def rtadd_search_text(message: Message, state: FSMContext):
    """Typing while picking what to add searches — own exercises plus catalog
    templates (forked on tap), same merge as the live-workout picker."""
    query = message.text.strip()
    if not query:
        return
    results, templates, similar = await db.search_with_similar(message.from_user.id, query)
    kb = keyboards.exercises_keyboard(results, prefix="rtadd", show_new_button=False, templates=templates)
    if similar:
        text = i18n.t("search.similar", query=escape(query))
    elif results or templates:
        text = i18n.t("routine.search.results", query=escape(query))
    else:
        text = i18n.t("routine.search.empty", query=escape(query))
    await state.set_state(RoutineFlow.adding_exercise_pick)
    await message.answer(text, reply_markup=kb, parse_mode="HTML")
