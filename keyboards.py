"""Inline keyboard builders. Callback data uses a short `prefix:arg` scheme."""

import datetime as dt
from typing import Any, Optional, Sequence

from aiogram.types import (
    CopyTextButton,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    ReplyKeyboardMarkup,
)
from aiogram.utils.keyboard import InlineKeyboardBuilder

import analytics
import formatting
import i18n
import seed_data

# Сколько символов названия влезает в кнопку под ответом AI-тренера, не
# растягивая клавиатуру и не обрезаясь самим Telegram.
AI_MENTION_LABEL_LIMIT = 32


def _shorten_label(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


class _Lazy:
    """Отложенный рендер строки каталога — вычисляется в момент str()/подстановки
    в f-строку, а не при импорте модуля.

    Нужен там, где перевод раньше жил в МОДУЛЬНОЙ константе (UNIT_NAMES,
    PROGRESS_PERIODS и т.п.): `NAME = i18n.t(...)` посчитал бы значение ровно
    один раз, на языке, который был текущим в момент импорта процесса — и
    дальше не менялся бы никогда, что бы ни выбрал конкретный пользователь.
    """

    __slots__ = ("_key", "_params")

    def __init__(self, key: str, **params: Any):
        self._key = key
        self._params = params

    def __str__(self) -> str:
        return i18n.t(self._key, **self._params)

    def __eq__(self, other: object) -> bool:
        return str(self) == other

    def __hash__(self) -> int:
        return hash(str(self))


def _lazy(key: str, **params: Any) -> _Lazy:
    return _Lazy(key, **params)


class _ReplyButtonMatch:
    """Сравнение подписи reply-кнопки сразу на всех языках.

    Нижняя клавиатура шлёт нажатие обычным текстом сообщения, и
    handlers/persistent_menu.py ловит его через `F.text == keyboards.BTN_MENU`
    (этот файл нам трогать нельзя — задача явно это запрещает). Раз сравнение
    живёт снаружи, единственное место, где можно научить его понимать оба
    языка сразу, — сам объект BTN_*.

    `a == b` в Python сначала пробует `a.__eq__(b)`; `str.__eq__` с объектом
    чужого типа возвращает NotImplemented, и тогда пробуется `b.__eq__(a)` —
    вот этот метод. Поэтому `F.text == BTN_MENU` матчит и «Меню», и «Menu»,
    какая бы клавиатура физически ни лежала у пользователя на экране: у
    того, кто только что переключил язык в настройках, старая клавиатура
    внизу ещё показывает подписи на прежнем языке (см. PERSISTENT_MENU_VERSION
    — та же самая история с отставанием клавиатуры от кода, только сменился
    триггер: не новый набор кнопок, а новый язык)."""

    __slots__ = ("_key", "_variants")

    def __init__(self, key: str, legacy: tuple[str, ...] = ()):
        self._key = key
        # `legacy` — прежние подписи той же кнопки: клавиатура у человека
        # обновляется только со следующим носителем, и до тех пор старая
        # надпись должна попадать в тот же обработчик.
        self._variants = frozenset(i18n.t_in(lang, key) for lang in i18n.SUPPORTED) | frozenset(legacy)

    def __eq__(self, other: object) -> bool:
        return other in self._variants

    def __hash__(self) -> int:
        return hash(self._variants)

    def current(self) -> str:
        """Подпись на ТЕКУЩЕМ языке — для рисования самой клавиатуры
        (persistent_menu), в отличие от __eq__, который обязан понимать оба
        сразу."""
        return i18n.t_in(i18n.get_lang(), self._key)


# Persistent reply-keyboard buttons, always visible under the input field.
BTN_WORKOUT = _ReplyButtonMatch("btn.persistent.workout")
BTN_MENU = _ReplyButtonMatch("btn.persistent.menu")
BTN_AI = _ReplyButtonMatch("btn.persistent.ai", legacy=("AI Coach",))  # до выравнивания регистра

# Bump whenever persistent_menu()'s button set changes so every user gets the
# new layout next time cmd_start runs (see users.reply_keyboard_version). Also
# bump this — even with the layout unchanged — whenever a bug is fixed in how
# the keyboard gets attached: users already marked "up to date" under the old,
# buggy attach never get a re-send otherwise, so a bugfix alone can't reach
# them. That's what forced v3: the carrier-delete bug (see
# handlers/persistent_menu.py) had already wiped the keyboard on Android
# before the fix landed, and those users' version was already current.
PERSISTENT_MENU_VERSION = 6


def persistent_menu() -> ReplyKeyboardMarkup:
    """Нижний ряд без подсказки в поле ввода.

    Подсказку (input_field_placeholder) пробовали в v4–v5 и сняли в v6:
    reply-клавиатура одна на чат и едет только прицепом к сообщению-носителю,
    поэтому подсказка висела на каждом экране, включая меню без тренировки, а
    любая её смена стоила лишнего сообщения в чате. Формат ввода объясняет
    подсказка в самом трекере (handlers.workout._logging_hint).
    """
    return ReplyKeyboardMarkup(
        keyboard=[
            [
                KeyboardButton(text=BTN_WORKOUT.current()),
                KeyboardButton(text=BTN_MENU.current()),
                KeyboardButton(text=BTN_AI.current()),
            ],
        ],
        resize_keyboard=True,
        is_persistent=True,
    )


def main_menu(
    has_active_workout: bool,
    show_import_button: bool = False,
    community_url: str | None = None,
    show_donate: bool = False,
    app_store_url: str | None = None,
    coach_clients: int = 0,
    newcomer: bool = False,
) -> InlineKeyboardMarkup:
    """newcomer: ещё ни одной законченной тренировки. Меню новичка — только
    первые шаги: начать тренировку, взять готовую программу, собрать её с
    AI-тренером, перенести историю и настройки (плюс приложение, если есть
    ссылка). Прогресс, история, рекорды и дневник веса пустые — шесть кнопок
    в пустоту отвлекали от единственного нужного действия. Полное меню —
    после первой законченной тренировки (handlers.workout._main_menu_kb).

    coach_clients: сколько у человека клиентов как у тренера. Есть хоть
    один — «🧑‍🏫 Мои клиенты · N» отдельной строкой над всеми пунктами меню:
    тренеру список клиентов нужен каждый день, а не раз в месяц через
    «⚙️ Настройки» → «🧑‍🏫 Тренер» (владелец). Нет клиентов — нет кнопки.

    show_import_button: offered while the diary is still empty (same condition
    that used to gate the now-removed "✍️ Записать прошлую тренировку" quick-log
    button — see handlers.workout._main_menu_kb). A first-time user with a whole
    training history in Hevy or another app shouldn't start this diary from
    zero — the import flow (settings:import) closes that gap directly, so the
    dedicated one-line quick-log flow was retired rather than kept alongside it.

    community_url: адрес общей группы (config.COMMUNITY_CHAT_URL). Кнопка —
    url, а не callback: чат живёт снаружи бота, и промежуточный экран между
    нажатием и группой ничего бы не добавил.

    show_donate: config.DONATIONS_ENABLED — «❤️ Поддержать проект» самой
    последней строкой (см. handlers/donate.py). Ниже AI-тренера и чата
    сообщества нарочно: это не функция дневника, а отдельная, необязательная
    просьба, и ей не место среди рабочих экранов.

    app_store_url: config.app_store_url() — «📱 Приложение для iPhone» сразу
    под AI-тренером, ссылкой в App Store. Анонс релиза уходит один раз тем,
    кто уже был в боте; новичку про приложение говорит только эта кнопка.
    Нет ссылки — нет и кнопки: кнопка в никуда хуже отсутствующей."""
    b = InlineKeyboardBuilder()
    if coach_clients > 0:
        b.button(text=i18n.t("btn.menu_my_clients", n=coach_clients), callback_data="coach:clients:0")
    if has_active_workout:
        b.button(text=i18n.t("btn.resume_workout_caps"), callback_data="menu:resume_workout")
    else:
        b.button(text=i18n.t("btn.start_workout_caps"), callback_data="menu:start_workout")
    # Тот же флоу, что и «📥 Импорт CSV» в настройках (settings:import, см.
    # handlers/csv_import.py) — второй вход, не новый. Суффикс ":menu" —
    # чтобы «Отмена» внутри флоу знала, куда вернуться (import_cancel).
    if newcomer:
        b.button(text=i18n.t("btn.menu_take_program"), callback_data="rt:programs")
        b.button(text=i18n.t("btn.menu_build_program_ai"), callback_data="ai:buildprog")
    if show_import_button:
        b.button(text=i18n.t("btn.import_history"), callback_data="settings:import:menu")
    if newcomer:
        b.button(text=i18n.t("btn.settings"), callback_data="menu:settings")
        if app_store_url:
            b.button(text=i18n.t("btn.ios_app"), url=app_store_url)
        b.adjust(1)
        return b.as_markup()
    b.button(text=i18n.t("btn.progress"), callback_data="menu:progress")
    b.button(text=i18n.t("btn.history"), callback_data="menu:history")
    b.button(text=i18n.t("btn.exercises"), callback_data="menu:exercises")
    b.button(text=i18n.t("btn.programs"), callback_data="rt:manage")
    b.button(text=i18n.t("btn.weight_diary"), callback_data="menu:bodyweight")
    b.button(text=i18n.t("btn.achievements"), callback_data="menu:achievements")
    b.button(text=i18n.t("btn.settings"), callback_data="menu:settings")
    b.button(text=i18n.t("btn.ai_coach"), callback_data="menu:ai")
    if app_store_url:
        b.button(text=i18n.t("btn.ios_app"), url=app_store_url)
    if community_url:
        b.button(text=i18n.t("btn.community_chat"), url=community_url)
    if show_donate:
        b.button(text=i18n.t("btn.donate"), callback_data="menu:donate")
    # start/resume and the import button (if shown) full width, then pairs:
    # Прогресс·История, Упражнения·Программы, Дневник веса·Достижения, then
    # Настройки and AI-тренер full width at the very bottom (кнопки «Дневник
    # еды» в меню больше нет — владелец убрал; сам экран жив по старым кнопкам),
    # под ним — приложение для iPhone (если есть ссылка), чат сообщества (если
    # заведён), и под всем — донат (если включён).
    b.adjust(
        *([1] if coach_clients > 0 else []), *([1, 1] if show_import_button else [1]), 2, 2, 2, 1, 1,
        *([1] if app_store_url else []),
        *([1] if community_url else []), *([1] if show_donate else []),
    )
    return b.as_markup()


# Сколько кнопок-упоминаний показываем разом под ответом — дальше листаем
# стрелками, а не удлиняем клавиатуру (см. ai_trainer_keyboard).
AI_MENTION_PAGE_SIZE = 3

# Предложенных действий за один ход бывает несколько («почисти лишние
# программы» — это два удаления), но клавиатура на семь строк перекрывает сам
# ответ, ради которого её и показали.
MAX_AI_ACTIONS = 3

# Потолок Telegram на callback_data одной кнопки, в байтах. Превышение — это
# не обрезанная кнопка, а отказ на ВСЁ сообщение: ответ тренера, уже
# оплаченный квотой, просто не доходит.
_CALLBACK_DATA_LIMIT = 64


def ai_trainer_keyboard(
    has_active_workout: bool = False,
    exercises: Sequence[Any] = (),
    page: int = 0,
    program_name: str | None = None,
    draft_id: int | str | None = None,
    programs: Sequence[Any] = (),
    actions: Sequence[Any] = (),
    presets: Sequence[tuple[str, str]] = (),
    new_chat: bool = False,
    client_exit: str | None = None,
) -> InlineKeyboardMarkup:
    """`client_exit` — подпись выхода из режима «программа атлету»
    (ai:client:exit): стоит под каждым ответом этого режима, над навигацией, —
    это и пометка, чей дневник сейчас читает тренер, и дорога обратно.

    `exercises` — то, что тренер упомянул в ответе (см. exercise_mentions), и
    свои упражнения, и ещё не добавленные из каталога — до
    exercise_mentions.MAX_MENTIONS_TOTAL штук. Своё ведёт прямо на карточку, а
    каталожное сначала добавляет его пользователю и потом открывает ту же
    карточку — прямая ссылка вела бы в никуда, раз упражнения ещё нет.

    `program_name` — название программы, которую тренер собрал в этом ответе
    (см. ai_trainer.propose_program): даёт кнопку, ведущую на превью с составом
    и кнопкой сохранения. `draft_id` — короткий id этого черновика (см. 5.2 /
    handlers/ai_trainer._handle_question): едет в callback_data кнопки, а сам
    черновик по-прежнему лежит в FSM (не влезает в callback_data целиком).
    Раньше кнопка была без параметров и ссылалась просто на «черновик,
    который сейчас лежит в FSM» — под старым ответом она молча сохраняла
    более позднюю программу, если пользователь успел попросить тренера
    собрать другую, и это никак не проверялось при тапе.

    Подпись — «Забрать: <имя>», а не голое название: неотличимое от навигации
    название программы читалось как «открыть программу», а не как предложение,
    которое ждёт подтверждения (см. 5.1).

    `programs` — сохранённые программы, которые тренер назвал в ответе (см.
    program_mentions): ответ вроде «две «Вики» — дубликаты друг друга» знает,
    о чём говорит, и кнопка под ним должна открывать ровно это, а не
    отправлять человека искать программу руками в ⚙️ Программы.

    `actions` — то, что тренер предложил сделать в этом ходе, но не сделал:
    удалить программу, объединить две, поделиться (см. ai_trainer.ActionCallback).
    Каждое — {"label", "callback"}; кнопки стоят отдельными строками над
    списком и не листаются: это ответ на прямую просьбу, а не подсказка по
    тексту, и прятать её на второй странице нельзя.

    `presets` — готовые вопросы стартового экрана (label, callback_data):
    стоят первыми строками, выше всего остального — на интро это единственный
    контент, и тап по ним должен быть первым движением, а не поиском под
    навигацией.

    `new_chat` — кнопка «🆕 Новый разговор» (ai:newchat). Только на экране
    входа в уже идущий разговор (menu:ai и нижняя кнопка): под каждым ответом
    она засоряла бы чат, а на входе её и ищут — человек вернулся и хочет
    спросить о другом, не таща за собой старый контекст.

    Программа, если есть, идёт первым пунктом общего списка и делит с
    упоминаниями упражнений один и тот же лимит и постраничную навигацию
    (AI_MENTION_PAGE_SIZE штук за раз, ⬅️/➡️ если пунктов больше) — иначе она
    съедала бы место сверх лимита. Ссылки на упомянутое едут прямо в
    callback_data стрелок (см. handlers/ai_trainer.ai_mentions_page), отдельного
    состояния для них не нужно.
    """
    exercises = list(exercises)
    programs = list(programs)
    b = InlineKeyboardBuilder()
    b.button(text=i18n.t("btn.home_menu"), callback_data="ai:menu")
    if has_active_workout:
        b.button(text=i18n.t("btn.to_workout"), callback_data="ai:resume_workout")
        b.adjust(2)
    else:
        b.adjust(1)
    nav = b.as_markup().inline_keyboard

    # A sentinel up front so the program shares pagination with the mentions
    # instead of always occupying an extra row above the limit.
    _DRAFT = object()
    items = ([_DRAFT] if program_name else []) + [("saved", p) for p in programs] + exercises

    start = page * AI_MENTION_PAGE_SIZE
    page_items = items[start : start + AI_MENTION_PAGE_SIZE]
    # Каждая кнопка своей строкой: названия длинные, в паре Telegram их обрежет.
    # Разные эмодзи — программа (🗂, как в главном меню), своё упражнение (📌),
    # ещё не добавленное из каталога (📋) — не путаются друг с другом.
    item_rows = []
    for item in page_items:
        if item is _DRAFT:
            emoji = "🗂"
            callback_data = f"ai:prog:view:{draft_id}"
            label = i18n.t("btn.claim_program", program_name=program_name)
        elif isinstance(item, tuple):
            emoji, callback_data, label = "🗂", ai_program_open_cb(item[1]), item[1]["name"]
        elif item["is_template"]:
            emoji, callback_data, label = "📋", f"ai:tpladd:{item['id']}", item["display_name"]
        else:
            emoji, callback_data, label = "📌", f"ai:excard:{item['id']}", item["display_name"]
        item_rows.append(
            [
                InlineKeyboardButton(
                    text=f"{emoji} {_shorten_label(label, AI_MENTION_LABEL_LIMIT)}",
                    callback_data=callback_data,
                )
            ]
        )

    page_nav = []
    if len(items) > AI_MENTION_PAGE_SIZE:
        # Программы едут теми же стрелками, что и упражнения, — с префиксом
        # p/r, чтобы обработчик знал, многодневка это или одиночный день, и не
        # ходил за этим в базу лишний раз.
        refs = [ai_mention_ref(p) for p in programs] + [str(ex["id"]) for ex in exercises]
        # Ссылки едут прямо в callback_data стрелок, а Telegram ограничивает её
        # 64 байтами: с длинными (8-значными) id упражнений полный список туда
        # не влезает, и Telegram отверг бы всё сообщение с ответом целиком.
        # Хвостовые ссылки честнее потерять — это дальние страницы листания,
        # а не сам ответ. Бюджет считаем по префиксу «вперёд»: у page+1 цифр
        # не меньше, чем у page-1.
        budget = _CALLBACK_DATA_LIMIT - len(f"ai:mpage:{page + 1}:".encode())
        while refs and len(",".join(refs).encode()) > budget:
            refs.pop()
        joined = ",".join(refs)
        if page > 0:
            page_nav.append(InlineKeyboardButton(
                text=PAGE_PREV_TEXT(), callback_data=f"ai:mpage:{page - 1}:{joined}"
            ))
        if start + AI_MENTION_PAGE_SIZE < len(items):
            page_nav.append(InlineKeyboardButton(
                text=PAGE_NEXT_TEXT(), callback_data=f"ai:mpage:{page + 1}:{joined}"
            ))
    page_nav_rows = [page_nav] if page_nav else []

    action_rows = [
        [
            InlineKeyboardButton(
                text=_shorten_label(action["label"], AI_MENTION_LABEL_LIMIT),
                callback_data=action["callback"],
            )
        ]
        for action in list(actions)[:MAX_AI_ACTIONS]
    ]

    preset_rows = [
        [InlineKeyboardButton(text=label, callback_data=cb)] for label, cb in presets
    ]

    new_chat_rows = (
        [[InlineKeyboardButton(text=i18n.t("btn.ai_new_chat"), callback_data="ai:newchat")]]
        if new_chat else []
    )
    if client_exit:
        new_chat_rows = [[InlineKeyboardButton(
            text=_shorten_label(client_exit, AI_MENTION_LABEL_LIMIT), callback_data="ai:client:exit",
        )]]

    return InlineKeyboardMarkup(
        inline_keyboard=preset_rows + action_rows + item_rows + page_nav_rows + new_chat_rows + nav
    )


def ai_mention_ref(target: Any) -> str:
    """Программа в callback_data стрелок листания: «p12» — многодневка, «r7» —
    одиночная (у них разные экраны и разные таблицы, id между собой не
    пересекаются только внутри своей)."""
    return ("p" if target["kind"] == "program" else "r") + str(target["id"])


def ai_program_open_cb(target: Any) -> str:
    """Чем открывается сохранённая программа: многодневка — своим экраном,
    одиночная — карточкой единственного дня."""
    if target["kind"] == "program":
        return f"rt:prg:{target['id']}"
    return f"rt:view:{target['id']}"



def ai_program_preview_keyboard(
    replacing: bool = False, draft_id: int | str = 0, can_train_now: bool = False,
) -> InlineKeyboardMarkup:
    """Превью программы, собранной тренером: сохранить или отказаться.

    Сохранение создаёт по одной программе (routines.program_name общий на все
    дни — см. handlers/ai_trainer.ai_program_save), просто из нескольких дней,
    так что «🗂 Программы» покажет одну строку с числом дней, а не несколько —
    отсюда подпись «добавить», а не «сохранить программу».

    `replacing` — это правка уже сохранённой программы, а не новая: тап удалит
    её старые дни, и кнопка обязана говорить «обновить», а не «добавить».

    `draft_id` (5.2) едет в callback_data обеих кнопок: обработчик сверяет его
    с id черновика, лежащего в FSM, и отказывается сохранять/удалять чужой,
    более новый черновик, если это превью открыто под устаревшим ответом.

    `can_train_now` — черновик из одного дня, по которому можно пойти прямо
    сейчас. Раньше единственной дорогой от собранного плана к штанге было
    «Добавить себе»: чтобы потренироваться по сгенерённому, приходилось сначала
    сохранить его навсегда — и разовая «тренька на сегодня» оседала в 🗂
    Программы рядом с настоящими программами. Сохранять её незачем и потом:
    проведённая сессия попадает в историю, а «🔁 Повторить тренировку» умеет
    перезапустить любую прошлую. На правке (`replacing`) кнопки нет: там смысл
    тапа — обновить сохранённое, а не сходить разок.
    """
    b = InlineKeyboardBuilder()
    if can_train_now and not replacing:
        b.button(text=i18n.t("btn.start_workout"), callback_data=f"ai:prog:train:{draft_id}")
    b.button(
        text=i18n.t("btn.update_program") if replacing else i18n.t("btn.add_for_myself_check"),
        callback_data=f"ai:prog:save:{draft_id}",
    )
    # «❌ Не надо» тут больше нет. Она стирала черновик — и кнопка «🗂 Забрать:
    # <программа>» под самим ответом тренера становилась мёртвой: тап по ней
    # отвечал «это предложение уже неактуально», хотя человек всего лишь
    # посмотрел превью и передумал сохранять ПРЯМО СЕЙЧАС. Отказ и не нужен
    # отдельной кнопкой: не сохранил — значит не сохранил, а уйти есть куда.
    b.button(text=i18n.t("btn.to_coach"), callback_data="menu:ai")
    b.adjust(1)
    return b.as_markup()


def ai_setup_question_keyboard(
    question_index: int, choices: Sequence[str] = ()
) -> InlineKeyboardMarkup:
    """Кнопки под одним вопросом опросника перед сборкой программы.

    Индекс вопроса едет в callback_data каждого варианта не для красоты: кнопки
    в чате живут вечно, и без него тап по варианту под ПРОШЛЫМ вопросом (человек
    проскроллил вверх, передумал) записался бы ответом на текущий — молча и не
    туда. Обработчик сверяет индекс с текущим и на несовпадении не трогает
    ничего (см. handlers/ai_trainer.ai_setup_choice).

    Каждый вариант своей строкой: ответы вроде «час-полтора» в паре Telegram
    обрежет, и два варианта станут неотличимы.

    «⏭ Пропустить вопрос» стоит всегда, даже когда вариантов нет: отмахнуться от
    уточнений — законный ответ («да просто дай что-нибудь»), и без этой кнопки
    единственным выходом из опросника было бы ответить на все вопросы.
    """
    b = InlineKeyboardBuilder()
    for choice_index, choice in enumerate(choices):
        b.button(
            text=_shorten_label(choice, AI_MENTION_LABEL_LIMIT),
            callback_data=f"ai:qa:{question_index}:{choice_index}",
        )
    b.button(text=i18n.t("btn.skip_question"), callback_data="ai:qskip")
    b.adjust(1)
    return b.as_markup()


def ai_program_saved_keyboard(
    program_id: int,
    start_routine_id: int | None = None,
    start_day_name: str | None = None,
) -> InlineKeyboardMarkup:
    """После сохранения программы — сразу тренироваться, открыть её или в список.

    «Начать» первой и до всего остального: программу заказывают, чтобы по ней
    пойти, а дорога к первому подходу была в три тапа (открыть программу →
    выбрать день → начать). В логе это видно как обрыв ровно на сохранении:
    программу забрали, тренировку не начал никто.

    `start_day_name` — имя дня, с которого начинать (db.next_program_day). У
    многодневки оно на кнопке: «▶️ Начать» без имени на сплите из четырёх дней
    не говорит, какой из них откроется. У однодневной имя — это шум, там
    обычное «▶️ Начать тренировку».

    «Открыть программу» второй: текст над клавиатурой говорит «ищи в
    «🗂 Программы»», но искать там нечего — бот и так знает, что только что
    сохранил. rt:start:/rt:prg: живут без StateFilter, так что срабатывают и из
    состояния чата с тренером.
    """
    b = InlineKeyboardBuilder()
    if start_routine_id is not None:
        label = (
            i18n.t("btn.start_program_day", day=suggest_button_label(start_day_name))
            if start_day_name
            else i18n.t("btn.start_workout")
        )
        b.button(text=label, callback_data=f"rt:start:{start_routine_id}")
    b.button(text=i18n.t("btn.open_program"), callback_data=f"rt:prg:{program_id}")
    b.button(text=i18n.t("btn.to_programs"), callback_data="rt:manage")
    b.adjust(1)
    return b.as_markup()


# Two-column row (adjust(2)): half the width of a full-row button, and the
# built-in presets never come close, but a custom group name is the user's own
# data and unbounded — long ones (emoji, a whole phrase) blew up the row.
_GROUP_LABEL_MAX = 18


def groups_keyboard(
    groups,
    prefix: str,
    extra_buttons: list[tuple[str, str]] | None = None,
    show_all: bool = False,
    partner_buttons: list[tuple[int, str]] | None = None,
    top_buttons: list[tuple[str, str]] | None = None,
) -> InlineKeyboardMarkup:
    """partner_buttons: (exercise_id, display_name) pairs most often logged
    alongside the exercise the "➕ Суперсет" screen was opened from — a
    one-tap shortcut so a habitual pairing skips the group→list picker.

    top_buttons: (text, callback_data) rows placed above everything else — the
    programs the user is actually training by right now (see
    handlers.workout._picker_screen_groups). They go first because picking the
    day of a running split is the likelier intent than picking a muscle group."""
    b = InlineKeyboardBuilder()
    for g in groups:
        b.button(
            text=_shorten_label(formatting.format_group(g["name"]), _GROUP_LABEL_MAX),
            callback_data=f"{prefix}:grp:{g['id']}",
        )
    if show_all:
        b.button(text=i18n.t("btn.all_templates"), callback_data=f"{prefix}:grp:all")
    b.adjust(2)
    # The partner shortcuts go on top, one full-width row each — a group name is
    # one short word and pairs up two to a row, but an exercise name squeezed
    # into that half-width column comes out as "triceps block - si…". They can't
    # just be b.row()'d first either: adjust(2) reflows every row already in the
    # builder, partner rows included, which is exactly how they ended up there.
    rows = [[InlineKeyboardButton(text=text, callback_data=cb)] for text, cb in top_buttons or []]
    rows += [
        [InlineKeyboardButton(text=f"⚡ {name}", callback_data=f"{prefix}:partner:{ex_id}")]
        for ex_id, name in partner_buttons or []
    ]
    rows += b.export()
    rows += [[InlineKeyboardButton(text=text, callback_data=cb)] for text, cb in extra_buttons or []]
    return InlineKeyboardMarkup(inline_keyboard=rows)


# Голая «➡️» в ряду с названиями читалась как оборванная кнопка, а не как
# «дальше»: непонятно, листает она список или уводит с экрана. Подписываем — и
# одинаково везде, где есть страницы: пикер, упоминания тренера, история,
# дневник еды, выбор тренировки для программы, повтор, админские списки.
# Функции, а не строковые константы: значение зависит от текущего языка
# (i18n.get_lang()), а он известен только в момент рендера конкретного
# экрана, не в момент импорта модуля. Будь это обычные `NAME = i18n.t(...)`,
# они бы застыли на языке процесса на старте и никогда не поменялись бы —
# то же самое, из-за чего PROGRESS_PERIODS/BODYWEIGHT_PERIODS/UNIT_NAMES ниже
# используют _Lazy вместо голых строк.
def PAGE_PREV_TEXT() -> str:
    return i18n.t("btn.page_prev")


def PAGE_NEXT_TEXT() -> str:
    return i18n.t("btn.page_next")


def named_buttons(items: list[tuple[str, str]]) -> list[list[InlineKeyboardButton]]:
    """items: list of (callback_data, name) pairs. One full-name button per row."""
    return [[InlineKeyboardButton(text=name, callback_data=cb)] for cb, name in items]


def exercises_keyboard(
    exercises,
    prefix: str,
    show_new_button: bool = True,
    back_cb: str = "back",
    page: int = 0,
    has_next: bool = False,
    templates=None,
    show_catalog_button: bool = False,
    new_text: str | None = None,
    new_cb: str = "new",
) -> InlineKeyboardMarkup:
    """templates: catalog exercises (db.search_exercise_templates) to offer
    alongside the user's own matches, marked "📋" and routed through
    `{prefix}:tpladd:{id}` — the same fork-then-open callback the "📋 Выбрать
    из шаблонов" entry already uses, so tapping one behaves identically to
    picking it from the template browser instead of from search.

    show_catalog_button: a standing "📋 Каталог упражнений" row into
    `{prefix}:catalog` — for screens (see handlers/routines.py's rtadd flow)
    that browse a group's own exercises but have no "➕ Новое упражнение" entry
    point of their own to reach the template browser through.

    new_text/new_cb: override the "➕ Новое упражнение" label and callback. An
    empty search result uses them to offer "➕ Создать «жим сидя»" straight from
    the query, so a name the user has already typed doesn't have to be typed
    again.
    """
    b = InlineKeyboardBuilder()
    # Своё упражнение показываем как есть: display_name — данные пользователя,
    # он его так назвал или так назвался форк на его языке.
    items = [(f"{prefix}:ex:{ex['id']}", ex["display_name"]) for ex in exercises]
    # А шаблон каталога — общая строка на всех, и в базе она навсегда русская:
    # шаблоны не форкают, персональной копии с переведённым именем у них нет.
    # Язык выбирается на рендере — здесь, в единственной точке, через которую
    # шаблоны попадают на эту клавиатуру. Раньше это делали вызывающие, и
    # каталожный браузер по группе научили, а три экрана поиска (живая
    # тренировка, правка прошлой, добавление в программу) — нет: они ходят сюда
    # же, и англоязычный получал «📋 Жим штанги лёжа» в ответ на «bench».
    #
    # Важно: это чинит только ОТОБРАЖЕНИЕ — что «templates» показывает
    # русским текстом, а не английским. Само нахождение шаблонов по
    # английскому запросу — отдельная задача db.search_exercise_templates
    # (она сравнивала запрос с t.display_name, а тот в базе тоже русский, так
    # что «bench» до её собственного фикса возвращал пустой список ещё ДО
    # того, как эта клавиатура вообще получала шаблоны на вход).
    lang = i18n.get_lang()
    items += [
        (f"{prefix}:tpladd:{t['id']}", f"📋 {seed_data.localized_exercise_name(t['display_name'], lang)}")
        for t in (templates or [])
    ]
    for row in named_buttons(items):
        b.row(*row)
    nav = []
    if page > 0:
        nav.append(InlineKeyboardButton(text=PAGE_PREV_TEXT(), callback_data=f"{prefix}:page:{page - 1}"))
    if has_next:
        nav.append(InlineKeyboardButton(text=PAGE_NEXT_TEXT(), callback_data=f"{prefix}:page:{page + 1}"))
    if nav:
        b.row(*nav)
    if show_new_button:
        b.row(InlineKeyboardButton(
            text=new_text or i18n.t("btn.new_exercise"), callback_data=f"{prefix}:{new_cb}"
        ))
    if show_catalog_button:
        b.row(InlineKeyboardButton(text=i18n.t("btn.exercise_catalog"), callback_data=f"{prefix}:catalog"))
    b.row(InlineKeyboardButton(text=i18n.t("btn.back"), callback_data=f"{prefix}:{back_cb}"))
    return b.as_markup()


def new_exercise_entry_keyboard(prefix: str, show_templates: bool = True) -> InlineKeyboardMarkup:
    """show_templates=False when no muscle group is selected — the template
    browser lists one group's templates, so there'd be nothing to show."""
    b = InlineKeyboardBuilder()
    if show_templates:
        b.button(text=i18n.t("btn.pick_from_templates"), callback_data=f"{prefix}:templates")
    b.button(text=i18n.t("btn.cancel"), callback_data=f"{prefix}:cancel")
    b.adjust(1)
    return b.as_markup()


def templates_keyboard(templates, prefix: str, back_cb: str = "back") -> InlineKeyboardMarkup:
    b = InlineKeyboardBuilder()
    items = [(f"{prefix}:tpl:{t['id']}", t["display_name"]) for t in templates]
    for row in named_buttons(items):
        b.row(*row)
    b.row(InlineKeyboardButton(text=i18n.t("btn.back"), callback_data=f"{prefix}:{back_cb}"))
    return b.as_markup()


def template_preview_keyboard(
    template_id: int,
    prefix: str = "exm",
    back_cb: str | None = None,
    as_question: bool = False,
    with_copy: bool = False,
) -> InlineKeyboardMarkup:
    """as_question: the media-group branch of _send_template_preview sends the
    pair of photos with no caption and this keyboard on a second, otherwise
    bare message — repeating the exercise name there just to justify
    "➕ Добавить"/"⬅️ Назад" read as a second, disconnected card. That message's
    text is "Добавить?" instead (see _send_template_preview), so the buttons
    answer it plainly — "Да"/"Назад" — rather than re-naming the action.

    with_copy: «⧉ Сделать копию» под «Добавить» — своё упражнение с настройками
    и картинками шаблона под своим именем (`{prefix}:tplcopy:{id}`,
    db.copy_template_exercise). Пока только в разделе «Упражнения» (exm):
    вопрос об имени живёт в его состоянии ExerciseManage.copying_name.
    """
    b = InlineKeyboardBuilder()
    add_text = i18n.t("btn.yes") if as_question else i18n.t("btn.add")
    b.row(InlineKeyboardButton(text=add_text, callback_data=f"{prefix}:tpladd:{template_id}"))
    if with_copy:
        b.row(InlineKeyboardButton(
            text=i18n.t("exercises.btn.copy"), callback_data=f"{prefix}:tplcopy:{template_id}"
        ))
    b.row(InlineKeyboardButton(text=i18n.t("btn.back"), callback_data=back_cb or f"{prefix}:templates"))
    return b.as_markup()


def yes_no_keyboard(
    yes_cb: str, no_cb: str, yes_text: str | None = None, no_text: str | None = None
) -> InlineKeyboardMarkup:
    b = InlineKeyboardBuilder()
    b.button(text=yes_text if yes_text is not None else i18n.t("btn.yes"), callback_data=yes_cb)
    b.button(text=no_text if no_text is not None else i18n.t("btn.no"), callback_data=no_cb)
    b.adjust(2)
    return b.as_markup()


def delete_account_keyboard() -> InlineKeyboardMarkup:
    """Экран «Удалить аккаунт»: сверху — «📦 Сначала выгрузить» (архив всего
    дневника, full_export.py), под ней — сам выбор. Выгрузка стоит отдельной
    строкой и первой: это совет экрана, его нажимают до решения."""
    b = InlineKeyboardBuilder()
    b.button(text=i18n.t("btn.delete_export_first"), callback_data="settings:delete:export")
    b.button(text=i18n.t("settings.delete.yes"), callback_data="settings:deleteyes")
    b.button(text=i18n.t("btn.cancel"), callback_data="settings:menu")
    b.adjust(1, 2)
    return b.as_markup()


def weight_confirm_keyboard() -> InlineKeyboardMarkup:
    """"That weight looks like a typo — record it?" before a suspicious set is
    written (see handlers.workout._weight_confirm_prompt). "Нет" throws the
    input away so the set can simply be retyped."""
    return yes_no_keyboard(
        "live:wconf:yes", "live:wconf:no", yes_text=i18n.t("btn.yes_record"), no_text=i18n.t("btn.correct_it"),
    )


def bodyweight_prompt_keyboard(same_label: str | None) -> InlineKeyboardMarkup:
    """Вопрос «сколько ты сейчас весишь» под первым подходом своим весом
    (handlers.workout._maybe_ask_bodyweight): «82кг — так и есть», если вес в
    дневнике есть, но старый, и «Позже». Новое число — ответом текстом."""
    rows = []
    if same_label:
        rows.append([InlineKeyboardButton(text=same_label, callback_data="bwp:same")])
    rows.append([InlineKeyboardButton(text=i18n.t("workout.bw_prompt.btn_later"), callback_data="bwp:later")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def bodyweight_confirm_keyboard() -> InlineKeyboardMarkup:
    """Same "looks like a typo — record it?" nudge as weight_confirm_keyboard,
    for a bodyweight entry outside the plausible range (see
    parser.bodyweight_warning, handlers.bodyweight.bw_weight_entered)."""
    return yes_no_keyboard(
        "bw:wconf:yes", "bw:wconf:no", yes_text=i18n.t("btn.yes_record"), no_text=i18n.t("btn.correct_it"),
    )


def help_keyboard(expanded: bool) -> InlineKeyboardMarkup:
    """Toggle between the short /help screen and the full input reference
    (handlers.workout.help_toggle)."""
    b = InlineKeyboardBuilder()
    if expanded:
        b.button(text=i18n.t("btn.collapse"), callback_data="help:less")
    else:
        b.button(text=i18n.t("btn.more_help"), callback_data="help:more")
    return b.as_markup()


# A full-width tab fits roughly this many characters before Telegram clips the
# label itself.
_TAB_NAME_MAX_WIDE = 28

def _tab_label(name: str, limit: int) -> str:
    """A superset tab's label — shows the full exercise name, only cutting it
    down (word-boundary-aware, with an ellipsis) when it doesn't fit the tab."""
    name = name.strip()
    if len(name) <= limit:
        return name
    cut = name[:limit].rstrip()
    # Prefer a word boundary over slicing a word in half, when one is close enough.
    if " " in cut and len(cut.rsplit(" ", 1)[0]) >= limit // 2:
        cut = cut.rsplit(" ", 1)[0]
    return cut + "…"


# Окно повторов для кнопок «тот же вес, другие повторы»: три ниже последнего,
# сам последний, два выше. Шесть однозначных цифр спокойно живут в одной строке —
# в отличие от «↩️ Удалить последний», которую в половинную колонку не втиснуть.
#
# Асимметрия окна намеренная: чаще следующий подход выходит НЕ лучше предыдущего,
# а хуже — усталость копится внутри упражнения. Поэтому запас вниз больше.
_REPS_BELOW = 3
_REPS_ABOVE = 2

# Тот же ряд, но для ПЕРВОГО подхода упражнения (basis — рабочий подход прошлой
# тренировки, см. handlers/workout._reps_row_basis). Здесь усталости ещё нет —
# человек только подошёл к снаряду свежим, и цель этого подхода не «столько же,
# сколько в прошлый раз», а прогрессия. Запас вниз меньше, чем в подходах внутри
# упражнения (сорваться ниже прошлого раза на свежую голову — редкость), а вверх
# — больше, туда же обычно и метит цель прогрессии (analytics.suggest_progression).
_REPS_BELOW_FIRST_SET = 2
_REPS_ABOVE_FIRST_SET = 3


def reps_window(last_reps: int, is_first_set: bool = False) -> list[int]:
    """Какие повторы предложить кнопками после подхода на last_reps.

    is_first_set — basis взят с прошлой тренировки (первый подход этого же
    упражнения), а не с сегодняшнего последнего: окно смещается вверх вместо
    вниз (см. _REPS_BELOW_FIRST_SET).

    Ноль и отрицательные повторы не бывают, поэтому окно у самого низа
    сдвигается вверх, а не обрезается: после двойки нужны «1 2 3 4 5 6», а не
    «1 2 3 4», иначе у тех, кто работает в силовом диапазоне, кнопок почти нет.
    """
    below, above = (_REPS_BELOW_FIRST_SET, _REPS_ABOVE_FIRST_SET) if is_first_set else (_REPS_BELOW, _REPS_ABOVE)
    start = max(1, last_reps - below)
    return list(range(start, start + below + above + 1))


def superset_rotated(items: list[tuple[int, str]], active_id: int | None) -> list[tuple[int, str]]:
    """Вкладки суперсета с активным первым, дальше по кругу.

    [активное, следующее, следующее+1, …] — вторая вкладка всегда следующее
    по кругу. Кнопки «Дальше →», как в приложении, в боте нет: её убрали
    по просьбе владельца — вкладок хватает. Активного нет среди открытых (или нет вовсе) — порядок
    открытия как есть. Тот же поворот, что у ряда фишек в приложении
    (SupersetCycle.rotated).
    """
    ids = [ex_id for ex_id, _ in items]
    if active_id not in ids:
        return list(items)
    i = ids.index(active_id)
    return list(items[i:]) + list(items[:i])


def logging_keyboard(
    open_items: list[tuple[int, str]],
    active_id: int | None,
    has_sets: bool = True,
    last_reps: int | None = None,
    is_first_set: bool = False,
    can_swap: bool = False,
    cardio_toggle: str | None = None,
) -> InlineKeyboardMarkup:
    """Set-logging keyboard: tabs to switch between exercises open in parallel, plus controls.

    Weight/reps are typed as plain text (e.g. "100 8") — this keyboard only holds
    navigation/utility actions, not numeric input, to keep it short.

    The "➕ Суперсет"/"📝 Заметка" row is always available; once a set is logged,
    "↩️ Удалить последний" appears directly above "✅ Закончить упражнение".

    can_swap — у активного упражнения есть замены из каталога
    (exercise_alternatives) и подходов в нём ещё нет: «🔁 Альтернативы» на случай,
    когда тренажёр занят. Отдельным рядом: третьей в ряду с «Суперсет» и
    «Заметка» она обрезала все три до «…рсет / З…етка / …ивы» (Telegram Desktop).
    Своё упражнение не из каталога кнопку не получает — замен ему мы не знаем, и
    тап вёл бы в пустой экран.

    last_reps — повторы последнего записанного подхода. Есть они, значит есть и
    вес, и над остальными кнопками встаёт ряд цифр «тот же вес, другие
    повторы»: 25×10 → 7 8 9 10 11 12. Отдельной кнопки «🔁 Повторить» тут нет и
    не нужно — серединная цифра это она и есть, а словом она на этот экран не
    влезала (двадцать символов у соседки по строке, см. #164).
    """
    b = InlineKeyboardBuilder()
    # Тот же вес, другие повторы — одним тапом. Самый частый следующий шаг в
    # зале: вес не меняется весь подход, а повторы плывут от усталости, и
    # печатать «25 9» ради одной изменившейся цифры не хочется. Серединная
    # кнопка заодно закрывает повтор один в один — та самая «🔁 Повторить»,
    # которой на этом экране не нашлось места (см. историю в #164).
    #
    # Ряд НЕ внутри has_sets: на первом подходе подходов сегодня ещё нет, а вес и
    # повторы берутся с прошлой тренировки (см. _reps_row_basis), и именно там
    # кнопки полезнее всего. Пока это лежало в ветке has_sets, до last_reps дело
    # просто не доходило — ряд не показывался ровно на первом подходе.
    #
    # Ряд идёт ПЕРВЫМ, выше вкладок суперсета. Иначе его место зависело от
    # размера суперсета: без него — первый ряд, с двумя упражнениями — третий, с
    # тремя — четвёртый. Шесть одинаковых цифр и так труднее всего зацепить
    # глазом (у вкладок есть слова, их находишь чтением), а между подходами
    # ищут именно их. Вкладки от переезда вниз не страдают: какое упражнение
    # активно, человек читает в жирном заголовке сообщения, а не по маркеру ▶.
    if last_reps:
        b.row(*[
            InlineKeyboardButton(text=str(n), callback_data=f"live:reps:{n}")
            for n in reps_window(last_reps, is_first_set=is_first_set)
        ])
    if len(open_items) > 1:
        # One tab per row, whatever the size of the superset. Two half-width tabs
        # per row saved a line but cut every real exercise name down to a stub
        # ("triceps…"), which is the one thing the tab has to say; a full-width
        # row holds about twice the text and names them properly.
        #
        # Активная вкладка — первой, остальные по кругу (superset_rotated):
        # вторая — всегда та, куда ведёт «Дальше →», и порядок совпадает с
        # рядом фишек в приложении.
        for ex_id, name in superset_rotated(open_items, active_id):
            # The ▶ marker eats width the label would otherwise get.
            text = (
                "▶ " + _tab_label(name, _TAB_NAME_MAX_WIDE - 2)
                if ex_id == active_id
                else _tab_label(name, _TAB_NAME_MAX_WIDE)
            )
            b.row(InlineKeyboardButton(text=text, callback_data=f"live:switch:{ex_id}"))
    top_row = [InlineKeyboardButton(text=i18n.t("btn.superset"), callback_data="live:add_exercise")]
    if active_id is not None:
        top_row.append(InlineKeyboardButton(text=i18n.t("btn.note"), callback_data=f"live:note:{active_id}"))
    b.row(*top_row)
    if active_id is not None and can_swap:
        b.row(InlineKeyboardButton(text=i18n.t("btn.swap"), callback_data="live:swap"))
    # «🏃 Кардио: нет/да» — у своего упражнения, пока у него нет ни одного
    # подхода (только что заведённое в подборе): время и дистанция вместо веса
    # и повторов. С подходами тип уже не меняется (db.set_exercise_measure).
    if active_id is not None and cardio_toggle:
        b.row(InlineKeyboardButton(text=cardio_toggle, callback_data=f"live:cardio:{active_id}"))
    if has_sets:
        b.row(InlineKeyboardButton(text=i18n.t("btn.undo_last"), callback_data="live:undo"))
    b.row(InlineKeyboardButton(text=i18n.t("btn.finish_exercise"), callback_data="live:finish_exercise"))
    return b.as_markup()


def exercise_alternatives_keyboard(
    alternatives: Sequence[dict],
    own_cb: str,
    template_cb: str,
    back_cb: str,
) -> InlineKeyboardMarkup:
    """Список замен упражнению (exercise_alternatives.for_exercise) — в живом
    трекере и в карточке упражнения.

    Своё (уже заведённое) упражнение — голым именем и `own_cb.format(id)`;
    ещё не добавленное из каталога — с 📋, как шаблоны в выдаче поиска
    (exercises_keyboard), и `template_cb.format(template_id)`: тап сначала
    заводит копию, потом открывает её. Каждое своей строкой — имена длинные.
    """
    b = InlineKeyboardBuilder()
    for alt in alternatives:
        if alt.get("exercise_id"):
            text, cb = alt["name"], own_cb.format(alt["exercise_id"])
        else:
            text, cb = f"📋 {alt['name']}", template_cb.format(alt["template_id"])
        b.row(InlineKeyboardButton(text=_tab_label(text, _SUGGEST_NAME_MAX), callback_data=cb))
    b.row(InlineKeyboardButton(text=i18n.t("btn.back"), callback_data=back_cb))
    return b.as_markup()


# The suggestion button is full-width and carries nothing but the name, so it
# holds a real exercise name ("bench press - flat - machine") whole — only the
# genuinely long ones get cut.
_SUGGEST_NAME_MAX = 32


def suggest_button_label(name: str) -> str:
    """The "как в прошлый раз" button's label, and whether it still names the
    exercise in full — see exercise_picker_entry_keyboard.

    Shows the full name, only cutting it down (word-boundary-aware, with an
    ellipsis) when it doesn't fit the button.
    """
    return _tab_label(name, _SUGGEST_NAME_MAX)


def exercise_picker_entry_keyboard(
    has_planned: bool = False,
    suggested: tuple[int, str] | None = None,
    is_empty: bool = False,
    recent: list[tuple[int, str]] | None = None,
    planned_next_name: str | None = None,
    planned_left: int = 0,
) -> InlineKeyboardMarkup:
    """suggested: (exercise_id, display_name) of what usually follows the just-finished exercise.

    Its button names the exercise ("leg press") so the
    choice can be made without reading the hint line above the keyboard; the
    hint is only kept (see handlers.workout._idle_view) when the name had to be
    shortened to fit.

    recent: up to a couple of (exercise_id, display_name) most-recently-logged
    exercises (never including `suggested`), offered as a one-tap shortcut so
    re-opening something from earlier in the session skips the group→list picker.

    is_empty: nothing logged in this workout yet — "finish" would just discard it
    (see live_finish_workout), so the button reads as an exit rather than a finish.

    planned_next_name / planned_left: what the program has queued up. The first
    button names the exercise that's next in the program's order, and — while
    more than one is left — "📋 Программа" opens the rest (see
    planned_plan_keyboard), because the next one in line is regularly the one
    whose machine is taken.
    """
    b = InlineKeyboardBuilder()
    if has_planned:
        label = (
            f"▶️ {suggest_button_label(planned_next_name)}"
            if planned_next_name
            else i18n.t("btn.next_planned")
        )
        b.button(text=label, callback_data="live:next_planned")
        if planned_left > 1:
            # «Другое», а не «осталось»: порядок в программе — подсказка, а не
            # рельсы (внутри экрана так и написано), но снаружи первая кнопка
            # выглядела единственным путём, и про свободу выбора человек узнавал,
            # только заглянув сюда.
            b.button(text=i18n.t("btn.other_from_plan", n=planned_left), callback_data="live:plan")
    b.button(text=i18n.t("btn.exercise_add"), callback_data="live:add_exercise")
    if suggested is not None:
        ex_id, name = suggested
        # Naming the exercise on the button itself is what makes it a one-tap
        # decision — "как в прошлый раз" alone forces a look up at the hint line
        # to find out what would be opened.
        # No emoji prefix: these buttons are a column of exercise names, and the
        # icons only ate the width the names needed.
        b.button(text=suggest_button_label(name), callback_data=f"live:suggest:{ex_id}")
    b.adjust(1)
    for ex_id, name in recent or []:
        b.row(InlineKeyboardButton(text=name, callback_data=f"live:suggest:{ex_id}"))
    if is_empty:
        b.row(InlineKeyboardButton(text=i18n.t("btn.home_menu"), callback_data="live:finish_workout"))
    else:
        b.row(InlineKeyboardButton(text=i18n.t("btn.finish_workout"), callback_data="live:finish_workout"))
    return b.as_markup()


# Full-width buttons carrying "название — 3x8-12"; Telegram's own limit is 64,
# but names past this start wrapping to a second line on a phone.
_PLAN_LABEL_MAX = 44


def planned_plan_keyboard(items: list[tuple[int, str]]) -> InlineKeyboardMarkup:
    """What's left of the program, any of it startable right now.

    `items` — (position in planned_blocks, label) in program order. The program's
    order is a suggestion, not a queue: a taken machine shouldn't force the whole
    session to wait, so every remaining exercise is one tap away and the rest keep
    their order after it.

    Каждая строка — на всю ширину. «Убрать из плана» здесь было (для сломанного
    тренажёра) и убрано совсем (владелец): на экране выбора оно только мешало,
    а пропустить упражнение можно и так — просто не открывать его и закончить
    тренировку.
    """
    b = InlineKeyboardBuilder()
    for index, label in items:
        b.row(
            InlineKeyboardButton(
                text=_tab_label(label, _PLAN_LABEL_MAX), callback_data=f"live:plan:pick:{index}",
            ),
        )
    b.row(InlineKeyboardButton(text=i18n.t("btn.back"), callback_data="live:plan:back"))
    return b.as_markup()


def routines_manage_keyboard(
    programs,
    routines,
    has_workouts: bool,
    back_to_picker: bool = False,
    page: int = 0,
    has_next: bool = False,
    coach_names: Optional[dict[int, str]] = None,
) -> InlineKeyboardMarkup:
    """`programs` — многодневки одной строкой каждая (см. db.list_programs): их
    дни лежат за вторым экраном, иначе трёхдневный сплит занимает три кнопки и
    список перестаёт читаться. `routines` — одиночные программы, у них второго
    уровня нет и они ведут сразу в карточку.

    Обе пачки уже нарезаны на страницу вызывающим (как у history_list_keyboard
    и repeat_list_keyboard), стрелки — те же. Без страниц экран не просто
    становился длинным: на сотне одиночных дней (потолок теперь 500, см.
    config.MAX_ROUTINES_PER_USER) клавиатура упиралась в лимит Telegram на
    число строк, и экран не открывался ВООБЩЕ.

    `back_to_picker` — сюда попали с экрана выбора группы мышц уже начатой
    тренировки («🗂 Выбрать программу»): последняя кнопка ведёт назад туда же,
    а не в главное меню мимо тренировки, которая всё это время ждёт."""
    b = InlineKeyboardBuilder()
    for p in programs:
        label = f"🗂 {p['name']} · {i18n.t('btn.program_days', n=p['day_count'])}"
        # Программа, назначенная живым тренером (db.coach_names_by_program), —
        # с подписью «Тренер: Иван», как в приложении.
        coach = (coach_names or {}).get(p["id"])
        if coach:
            label += f" · {i18n.t('program.from_coach', name=coach)}"
        b.button(text=label, callback_data=f"rt:prg:{p['id']}")
    for r in routines:
        b.button(text=r["name"], callback_data=f"rt:view:{r['id']}")
    b.adjust(1)
    nav = []
    if page > 0:
        nav.append(InlineKeyboardButton(text=PAGE_PREV_TEXT(), callback_data=f"rt:mpage:{page - 1}"))
    if has_next:
        nav.append(InlineKeyboardButton(text=PAGE_NEXT_TEXT(), callback_data=f"rt:mpage:{page + 1}"))
    if nav:
        b.row(*nav)
    # Каталог первым и с эмодзи-акцентом: у человека без единой тренировки
    # верный ответ почти всегда «возьми готовую» — это мгновенно и бесплатно,
    # тогда как AI-путь требует переписки. Три равнозначные кнопки заставляли
    # выбирать способ раньше, чем он понял, что вообще выбирает.
    b.row(InlineKeyboardButton(text=i18n.t("btn.ready_programs"), callback_data="rt:programs"))
    b.row(InlineKeyboardButton(text=i18n.t("btn.build_with_coach"), callback_data="ai:buildprog"))
    if has_workouts:
        b.row(InlineKeyboardButton(text=i18n.t("btn.from_workout"), callback_data="rt:pickw:page:0"))
    b.row(InlineKeyboardButton(
        text=i18n.t("btn.back") if back_to_picker else i18n.t("btn.home_menu"),
        callback_data="rt:menu",
    ))
    return b.as_markup()


def program_days_keyboard(
    days,
    program_id: int,
    next_day_id: int | None = None,
    trained_before: bool = False,
    page: int = 0,
    has_next: bool = False,
) -> InlineKeyboardMarkup:
    """Экран программы: до какого дня дошла очередь, остальные ниже, и одна
    кнопка правок.

    `next_day_id` — день, до которого дошла очередь (db.next_program_day). Он
    поднят наверх отдельной кнопкой, потому что раньше три дня сплита выглядели
    тремя одинаковыми кнопками и вспоминать, что вчера был «Жим», приходилось
    самому — при том, что бот это знал (workouts.routine_id).

    И только при `trained_before` — то есть когда по программе уже ходили.
    Раньше кнопка стояла всегда и на новой программе называла первый день
    «сегодняшним»: очереди ещё нет, бот просто берёт первый по списку, а слово
    обещало расписание, которого у программ нет вовсе. Выделять первый день на
    новой программе не нужно и без вранья — он и так первый в списке. Текст
    сообщения про очередь говорит по тому же условию (см.
    handlers.routines.show_program).

    `days` — уже одна страница (см. handlers.routines._show_program), стрелки те
    же, что в остальных списках. Страницы тут не про длину, а про то, что текст
    экрана режется по лимиту Telegram (ui.fit_to_limit, 4096 символов), а
    клавиатура не резалась вовсе: на паре десятков дней кнопки оставались от
    дней, которых в тексте уже не было, а на сотне (потолок теперь 500) экран
    упирался бы в лимит на число строк и не открывался. «Следующий день» поднят
    наверх на КАЖДОЙ странице: это главное действие экрана, и оно не должно
    пропадать оттого, что человек листает состав.

    Всё, что меняет программу, уехало за «✏️ Изменить программу» (см.
    program_edit_keyboard). Шесть кнопок редактирования стояли ровно на пути
    «пойти потренироваться» — а между тренировками программу правят примерно
    никогда, зато открывают её каждый раз. На двухдневной программе экран был из
    девяти кнопок, стал из четырёх.
    """
    b = InlineKeyboardBuilder()
    hoisted = None
    if trained_before and next_day_id is not None:
        hoisted = next((d for d in days if d["id"] == next_day_id), None)
    if hoisted is not None:
        b.button(text=i18n.t("btn.next_day", name=hoisted['name']), callback_data=f"rt:view:{hoisted['id']}")
    for d in days:
        if hoisted is not None and d["id"] == hoisted["id"]:
            continue
        b.button(text=d["name"], callback_data=f"rt:view:{d['id']}")
    b.adjust(1)
    nav = []
    if page > 0:
        nav.append(InlineKeyboardButton(
            text=PAGE_PREV_TEXT(), callback_data=f"rt:prg:{program_id}:{page - 1}"
        ))
    if has_next:
        nav.append(InlineKeyboardButton(
            text=PAGE_NEXT_TEXT(), callback_data=f"rt:prg:{program_id}:{page + 1}"
        ))
    if nav:
        b.row(*nav)
    b.row(InlineKeyboardButton(text=i18n.t("btn.edit_program"), callback_data=f"rt:pgmedit:{program_id}"))
    b.row(InlineKeyboardButton(text=i18n.t("btn.back"), callback_data="rt:manage"))
    return b.as_markup()


def program_edit_keyboard(days, program_id: int) -> InlineKeyboardMarkup:
    """«✏️ Изменить программу»: всё, что меняет саму программу, одним экраном.

    Подписи без слова «программу» — заголовок экрана её и так называет, а
    короткие подписи встают по две в ряд, так что четыре действия занимают две
    строки вместо четырёх.
    """
    b = InlineKeyboardBuilder()
    # Состав дней — первым делом: «изменить программу» человек жмёт прежде всего
    # чтобы поменять упражнения, а этого пункта тут не было вовсе. Добраться до
    # состава можно было только вернувшись на экран программы и ткнув в день —
    # догадаться неоткуда, экран правок про день не говорил ни слова.
    for d in days:
        b.button(text=f"✏️ {d['name']}", callback_data=f"rt:edit:{d['id']}")
    b.button(text=i18n.t("btn.add_day"), callback_data=f"rt:dayadd:{program_id}")
    if len(days) > 1:
        b.button(text=i18n.t("btn.day_order"), callback_data=f"rt:dayorder:{program_id}")
    # Копия целиком — база для «хочу вторую версию с правками»: без неё
    # единственный способ получить вариант программы был собрать её заново.
    b.button(text=i18n.t("btn.duplicate"), callback_data=f"rt:pgmcopy:{program_id}")
    b.button(text=i18n.t("btn.rename"), callback_data=f"rt:pgmrename:{program_id}")
    # Программа целиком, а не день — тот же токен-визитка, но со всеми днями
    # разом: делиться по одному дню значило собирать программу получателю
    # вручную из нескольких пересланных сообщений.
    #
    # Префикс share:prg: (а не share:pgm:) — id здесь программы, а старый
    # префикс остался за кнопками, которые адресовались днём-якорем; см.
    # handlers.sharing.share_program_legacy и ту же пару rt:prg:/rt:pgm:.
    b.button(text=i18n.t("btn.share"), callback_data=f"share:prg:{program_id}")
    b.button(text=i18n.t("btn.delete"), callback_data=f"rt:pgmdelask:{program_id}")
    b.button(text=i18n.t("btn.back"), callback_data=f"rt:prg:{program_id}")
    # Раскладку считаем по числу дней, а не фиксированным кортежем: с четырьмя
    # днями прежний (1, 1, 2, 2, 1) уводил третий и четвёртый день в одну
    # строку, а всё, что ниже «Порядка дней», рассыпал по одной кнопке в ряд —
    # экран получался в девять строк.
    sizes = [1] * len(days)  # каждый день — своей строкой, подписи длинные
    sizes.append(2 if len(days) > 1 else 1)  # «Добавить день» + «Порядок дней»
    # Действия над программой целиком — парами: подписи короткие, и четыре
    # кнопки занимают две строки вместо четырёх.
    sizes += [2, 2]  # дублировать + переименовать, поделиться + удалить
    sizes.append(1)  # «Назад» — всегда отдельной строкой, это выход с экрана
    b.adjust(*sizes)
    return b.as_markup()


def program_day_order_keyboard(days, program_id: int) -> InlineKeyboardMarkup:
    """Перестановка дней: номер с именем первым, за ним одна стрелка.

    Ровно та же раскладка, что у упражнений внутри дня (routine_edit_keyboard),
    и по тем же причинам. Было наоборот: две колонки стрелок, а название —
    третьим, да ещё с пустышками «·» на краях списка, где стрелка не работала.
    Читалось это как «⬆️ ⬇️ День 2», то есть сначала непонятно что, потом уже
    про что.

    Стрелка одна и ходит по кругу (db.reorder_program_day): поднять второй день
    — то же самое, что опустить первый, а у первого «выше» отправляет его в
    конец. Так пустышки не нужны вовсе.
    """
    b = InlineKeyboardBuilder()
    for position, d in enumerate(days, start=1):
        b.row(
            InlineKeyboardButton(
                text=f"{position}. {_shorten_label(d['name'], 24)}",
                callback_data=f"rt:view:{d['id']}",
            ),
            InlineKeyboardButton(text="⬆️", callback_data=f"rt:daymv:{d['id']}:up"),
        )
    # Назад — на шаг, откуда пришли («✏️ Изменить программу»), а не сразу на
    # экран программы: порядок дней меняют в связке с остальными правками, и
    # выбрасывать человека из редактора после каждой значит заставлять его
    # заходить туда заново.
    b.row(InlineKeyboardButton(text=i18n.t("btn.back"), callback_data=f"rt:pgmedit:{program_id}"))
    return b.as_markup()


def program_day_source_keyboard(program_id: int, days) -> InlineKeyboardMarkup:
    """«➕ Добавить день»: пустой день, копия существующего или снимок прошлой
    тренировки. Программа была неизменяемого размера навсегда — взял из каталога
    трёхдневку, захотел четвёртый день на руки, и пересобирать надо было всё."""
    b = InlineKeyboardBuilder()
    b.button(text=i18n.t("btn.blank_day"), callback_data=f"rt:dayblank:{program_id}")
    # «Из тренировки», а не «из прошлой»: за кнопкой список всех проведённых
    # тренировок с листалкой, а «прошлая» читается как «последняя» — будто выбора
    # нет. Тем же словом эта кнопка названа и в списке программ («➕ Из
    # тренировки»), и ведут они в один и тот же экран.
    b.button(text=i18n.t("btn.from_workout"), callback_data=f"rt:daypickw:{program_id}:0")
    for d in days:
        b.button(text=i18n.t("btn.day_copy", name=d['name']), callback_data=f"rt:daycopy:{d['id']}")
    b.button(text=i18n.t("btn.back"), callback_data=f"rt:prg:{program_id}")
    b.adjust(1)
    return b.as_markup()


def routine_source_picker_keyboard(workouts, page: int, has_next: bool) -> InlineKeyboardMarkup:
    """Pick a past finished workout to snapshot into a new routine."""
    b = InlineKeyboardBuilder()
    for w in workouts:
        b.button(text=w["label"], callback_data=f"rt:pickw:item:{w['id']}")
    nav = []
    if page > 0:
        nav.append(InlineKeyboardButton(text=PAGE_PREV_TEXT(), callback_data=f"rt:pickw:page:{page - 1}"))
    if has_next:
        nav.append(InlineKeyboardButton(text=PAGE_NEXT_TEXT(), callback_data=f"rt:pickw:page:{page + 1}"))
    b.adjust(1)
    if nav:
        b.row(*nav)
    b.row(InlineKeyboardButton(text=i18n.t("btn.back"), callback_data="rt:manage"))
    return b.as_markup()


def routine_source_preview_keyboard(workout_id: int) -> InlineKeyboardMarkup:
    """Confirm using this past workout as the routine source, or go back to the list."""
    b = InlineKeyboardBuilder()
    b.button(text=i18n.t("btn.create_from_this"), callback_data=f"rt:pickw:use:{workout_id}")
    b.button(text=i18n.t("btn.to_list"), callback_data="rt:pickw:back")
    b.adjust(1)
    return b.as_markup()


def programs_catalog_keyboard(programs) -> InlineKeyboardMarkup:
    """List of ready-made programs; picking one opens its detail screen."""
    b = InlineKeyboardBuilder()
    for p in programs:
        # Имя каталожной программы — не текст этой клавиатуры, а данные каталога,
        # и в WORKOUT_PROGRAMS оно навсегда русское (ключ там же служит
        # идентификатором). Язык выбирается на рендере, ровно как у групп мышц в
        # formatting.format_group.
        b.button(
            text=seed_data.localized_program_name(p["key"], i18n.get_lang()),
            callback_data=f"rt:prog:{p['key']}",
        )
    b.button(text=i18n.t("btn.back"), callback_data="rt:manage")
    b.adjust(1)
    return b.as_markup()


def program_detail_keyboard(program_key: str) -> InlineKeyboardMarkup:
    b = InlineKeyboardBuilder()
    b.button(text=i18n.t("btn.add_for_myself_plus"), callback_data=f"rt:progadd:{program_key}")
    b.button(text=i18n.t("btn.back"), callback_data="rt:programs")
    b.adjust(1)
    return b.as_markup()


def routine_detail_keyboard(routine_id: int, program_id: int | None = None) -> InlineKeyboardMarkup:
    """The program's own screen — start it, or go edit it.

    The per-exercise "🗑 {name}" rows used to sit directly under "▶️ Начать
    тренировку": one row's mistap on the way to starting a session silently
    dropped an exercise, and putting it back appends it to the end, losing the
    program's order. They live behind "✏️ Изменить состав" now.

    `program_id` — этот экран обслуживает и одиночную программу, и день
    многодневки, и раньше подписи этого не различали: на дне «🗑 Удалить
    программу» удаляла один день, а точно такая же кнопка этажом выше — всю
    программу, и по тексту подтверждения различить их было нельзя. Плюс «назад»
    у дня ведёт к списку дней, а не на самый верх.

    Отсюда же и голое «🗑 Удалить» у одиночной: кнопка стоит второй в ряду, и
    Telegram резал «Удалить программу» до «🗑 Удал…ограмму». Слово «программу»
    тут ничего не уточняет — заголовок сообщения её и называет, а спутать не с
    чем: на дне подпись своя, и она короткая. Экран подтверждения по-прежнему
    говорит полностью, что именно сносим.
    """
    is_day = program_id is not None
    back = f"rt:prg:{program_id}" if is_day else "rt:manage"
    b = InlineKeyboardBuilder()
    b.row(InlineKeyboardButton(text=i18n.t("btn.start_workout"), callback_data=f"rt:start:{routine_id}"))
    b.row(
        InlineKeyboardButton(text=i18n.t("btn.edit"), callback_data=f"rt:editmenu:{routine_id}"),
        InlineKeyboardButton(
            text=i18n.t("btn.delete_day") if is_day else i18n.t("btn.delete"),
            callback_data=f"rt:delask:{routine_id}",
        ),
    )
    b.row(
        InlineKeyboardButton(text=i18n.t("btn.share"), callback_data=f"share:rt:{routine_id}"),
        InlineKeyboardButton(text=i18n.t("btn.to_list"), callback_data=back),
    )
    return b.as_markup()


def routine_edit_menu_keyboard(routine_id: int, is_day: bool = False) -> InlineKeyboardMarkup:
    """Sub-menu behind "✏️ Редактировать": состав и название редко трогают
    вместе, но обе — правки, а не отдельные действия верхнего уровня."""
    b = InlineKeyboardBuilder()
    b.row(InlineKeyboardButton(text=i18n.t("btn.edit_composition"), callback_data=f"rt:edit:{routine_id}"))
    b.row(
        InlineKeyboardButton(
            text=i18n.t("btn.rename_day") if is_day else i18n.t("btn.rename"),
            callback_data=f"rt:rename:{routine_id}",
        )
    )
    if is_day:
        # Вынести день наружу отдельной программой — обратная операция к
        # «➕ Добавить день»; без неё день, попавший в программу, оставался в
        # ней навсегда.
        b.row(
            InlineKeyboardButton(text=i18n.t("btn.take_out_of_program"), callback_data=f"rt:dayout:{routine_id}")
        )
    b.row(InlineKeyboardButton(text=i18n.t("btn.back"), callback_data=f"rt:view:{routine_id}"))
    return b.as_markup()


def routine_edit_keyboard(
    routine_id: int, exercises=(), armed_re_id: Optional[int] = None
) -> InlineKeyboardMarkup:
    """Редактор состава дня: номер с именем первым, за ним ⬆️ и 🗑.

    Стрелка одна и работает по кругу: поднять второе — то же самое, что опустить
    первое, а у первого «выше» отправляет его в конец. Вторая колонка только
    отбирала место у названия.

    Карандаша нет по той же причине: он вёл ровно туда же, куда тап по имени, а
    забирал четверть ряда. Ряд Telegram делит поровну, так что каждая лишняя
    колонка режет подпись — с четырьмя было «Жим гантелей лё…» и «Жим гантелей
    си…» рядом, с тремя влезает заметно больше.

    Номер в подписи — чтобы обрезка перестала быть фатальной: «Тяга гантели в
    наклоне» и «Тяга гантелей лёжа на наклонной скамье» обрезаются в одно и то
    же, и без номера по кнопке не понять, какую из них удаляешь. Полный состав с
    номерами и схемами стоит в тексте сообщения — там и читают.

    `armed_re_id` — вторая ступень удаления: первый тап по 🗑 не сносит строку
    сразу, а превращает именно эту кнопку в «❗ Точно?» (см. handlers.routines);
    полноэкранное «Убрать «Жим»?» под самое частое действие в редакторе было
    лишним скачком экрана. Второй тап по тому же месту делает саму работу, а
    не подтвердивший таймаут возвращает 🗑 обратно.
    """
    b = InlineKeyboardBuilder()
    for position, entry in enumerate(exercises, start=1):
        re_id, name = entry[0], entry[1]
        if re_id == armed_re_id:
            remove_button = InlineKeyboardButton(
                text=i18n.t("btn.confirm_q"), callback_data=f"rt:rmexyes:{routine_id}:{re_id}"
            )
        else:
            remove_button = InlineKeyboardButton(text="🗑", callback_data=f"rt:rmex:{routine_id}:{re_id}")
        b.row(
            InlineKeyboardButton(
                text=f"{position}. {_shorten_label(name, 22)}",
                callback_data=f"rt:extarget:{routine_id}:{re_id}",
            ),
            InlineKeyboardButton(text="⬆️", callback_data=f"rt:mvex:{routine_id}:{re_id}:up"),
            remove_button,
        )
    b.row(InlineKeyboardButton(text=i18n.t("btn.add_exercise"), callback_data=f"rt:addex:{routine_id}"))
    b.row(InlineKeyboardButton(text=i18n.t("btn.back"), callback_data=f"rt:view:{routine_id}"))
    return b.as_markup()


def program_name_taken_keyboard(existing_id: int, back_cb: str, add_cb: str) -> InlineKeyboardMarkup:
    """Имя занято — три честных выхода вместо молчаливого слияния, которое
    происходило раньше."""
    b = InlineKeyboardBuilder()
    b.button(text=i18n.t("btn.open_existing"), callback_data=f"rt:prg:{existing_id}")
    b.button(text=i18n.t("btn.add_as_copy"), callback_data=add_cb)
    b.button(text=i18n.t("btn.cancel"), callback_data=back_cb)
    b.adjust(1)
    return b.as_markup()


def stale_workout_keyboard(workout_id: int) -> InlineKeyboardMarkup:
    b = InlineKeyboardBuilder()
    b.button(text=i18n.t("btn.finish_backdated"), callback_data=f"stale:finish:{workout_id}")
    b.button(text=i18n.t("btn.delete"), callback_data=f"stale:delete:{workout_id}")
    b.adjust(1)
    return b.as_markup()


def confirm_finish_workout_keyboard() -> InlineKeyboardMarkup:
    b = InlineKeyboardBuilder()
    b.button(text=i18n.t("btn.yes_finish"), callback_data="live:finish_confirmed")
    b.button(text=i18n.t("btn.cancel"), callback_data="live:cancel_finish")
    b.adjust(1)
    return b.as_markup()


def finish_date_mismatch_keyboard() -> InlineKeyboardMarkup:
    b = InlineKeyboardBuilder()
    b.button(text=i18n.t("btn.yes_correct"), callback_data="finconfirm:keep")
    b.button(text=i18n.t("btn.change_date"), callback_data="finconfirm:changedate")
    b.button(text=i18n.t("btn.cancel"), callback_data="live:cancel_finish")
    b.adjust(1)
    return b.as_markup()


def _progress_back_cb(exercise_id: int, origin: str) -> str:
    """Where "⬅️ Назад" from a progress screen should go.

    `origin` is "m" (opened from the exercise-detail card in "⚙️ Упражнения" —
    back should return to that same card), "top" (opened from one of the
    entry screen's top-3-frequent-exercise shortcuts, which skip the group
    list entirely — back should return to that entry screen, not to a group
    list the user never saw), or a group token ("all" or a muscle-group id, as
    produced by prog:grp:) — back should return to that group's exercise list,
    not all the way up to the muscle-group picker.
    """
    if origin == "m":
        return f"exm:ex:{exercise_id}"
    if origin == "top":
        return "prog:groups"
    return f"prog:grp:{origin}"


def progress_back_keyboard(exercise_id: int = 0, origin: str = "all") -> InlineKeyboardMarkup:
    b = InlineKeyboardBuilder()
    b.row(InlineKeyboardButton(
        text=i18n.t("btn.exercise_card"), callback_data=f"prog:card:{exercise_id}:{origin}"
    ))
    b.row(InlineKeyboardButton(text=i18n.t("btn.back"), callback_data=_progress_back_cb(exercise_id, origin)))
    return b.as_markup()


PROGRESS_PERIODS = [
    (10, _lazy("btn.workouts_n", n=10)), (20, _lazy("btn.workouts_n", n=20)), (9999, _lazy("btn.all_periods")),
]
DEFAULT_PROGRESS_LIMIT = 20


def progress_chart_keyboard(exercise_id: int, limit: int, origin: str = "all") -> InlineKeyboardMarkup:
    b = InlineKeyboardBuilder()
    for value, label in PROGRESS_PERIODS:
        text = f"• {label} •" if value == limit else str(label)
        b.button(text=text, callback_data=f"prog:per:{exercise_id}:{value}:{origin}")
    b.adjust(len(PROGRESS_PERIODS))
    b.row(InlineKeyboardButton(
        text=i18n.t("btn.exercise_card"), callback_data=f"prog:card:{exercise_id}:{origin}"
    ))
    b.row(InlineKeyboardButton(text=i18n.t("btn.back"), callback_data=_progress_back_cb(exercise_id, origin)))
    return b.as_markup()


def history_list_keyboard(
    workouts, page: int, has_next: bool, is_empty: bool = False, undo_workout_id: int | None = None,
) -> InlineKeyboardMarkup:
    """Dates only, two per row — what each session contained is spelled out in the
    message body (formatting.build_history_list), so these are just tap targets
    and don't need the full width.

    is_empty: no workouts at all yet (history.empty is showing) — a calendar
    with nothing marked on it isn't a useful escape hatch here, so it's
    replaced by the same "start a workout" way out the progress screen's own
    empty state uses (history.start_workout_button).

    undo_workout_id: a workout was just deleted from here — «↩️ Вернуть» goes
    first, right under the banner that names it (handlers.history.hist_delete).
    """
    b = InlineKeyboardBuilder()
    for w in workouts:
        b.button(text=w["label"], callback_data=f"hist:item:{w['id']}")
    nav = []
    if page > 0:
        nav.append(InlineKeyboardButton(text=PAGE_PREV_TEXT(), callback_data=f"hist:page:{page - 1}"))
    if has_next:
        nav.append(InlineKeyboardButton(text=PAGE_NEXT_TEXT(), callback_data=f"hist:page:{page + 1}"))
    b.adjust(2)
    if nav:
        b.row(*nav)
    if is_empty:
        b.row(InlineKeyboardButton(text=i18n.t("history.start_workout_button"), callback_data="menu:start_workout"))
    else:
        b.row(InlineKeyboardButton(text=i18n.t("btn.by_month"), callback_data="hist:cal"))
    b.row(InlineKeyboardButton(text=i18n.t("btn.add_past_workouts"), callback_data="menu:backfill_workout"))
    b.row(InlineKeyboardButton(text=i18n.t("btn.home_menu"), callback_data="hist:menu"))
    markup = b.as_markup()
    if undo_workout_id is not None:
        markup.inline_keyboard.insert(0, [InlineKeyboardButton(
            text=i18n.t("history.btn_undo_delete"), callback_data=f"hist:undo:{undo_workout_id}",
        )])
    return markup


def history_search_keyboard(workouts, page: int, has_next: bool) -> InlineKeyboardMarkup:
    """Same tap targets as history_list_keyboard, but paging keeps the search
    query alive (hist:spage:N vs hist:page:N) — a frequent exercise's old
    workouts used to be unreachable past the first 20 matches."""
    b = InlineKeyboardBuilder()
    for w in workouts:
        b.button(text=w["label"], callback_data=f"hist:item:{w['id']}")
    nav = []
    if page > 0:
        nav.append(InlineKeyboardButton(text=PAGE_PREV_TEXT(), callback_data=f"hist:spage:{page - 1}"))
    if has_next:
        nav.append(InlineKeyboardButton(text=PAGE_NEXT_TEXT(), callback_data=f"hist:spage:{page + 1}"))
    b.adjust(2)
    if nav:
        b.row(*nav)
    b.row(InlineKeyboardButton(text=i18n.t("btn.home_menu"), callback_data="hist:menu"))
    return b.as_markup()


def repeat_list_keyboard(workouts, page: int, has_next: bool) -> InlineKeyboardMarkup:
    """Pick which past workout to repeat: one button per session, plus paging and
    a way back to the fresh-workout picker."""
    b = InlineKeyboardBuilder()
    for w in workouts:
        b.button(text=w["label"], callback_data=f"pick:rep:show:{w['id']}")
    b.adjust(1)
    nav = []
    if page > 0:
        nav.append(InlineKeyboardButton(text=PAGE_PREV_TEXT(), callback_data=f"pick:rep:page:{page - 1}"))
    if has_next:
        nav.append(InlineKeyboardButton(text=PAGE_NEXT_TEXT(), callback_data=f"pick:rep:page:{page + 1}"))
    if nav:
        b.row(*nav)
    b.row(InlineKeyboardButton(text=i18n.t("btn.back"), callback_data="pick:rep:cancel"))
    return b.as_markup()


def repeat_preview_keyboard(workout_id: int) -> InlineKeyboardMarkup:
    """On the preview of a past workout: repeat it, or go back to the list."""
    b = InlineKeyboardBuilder()
    b.button(text=i18n.t("btn.repeat_this"), callback_data=f"pick:rep:use:{workout_id}")
    b.button(text=i18n.t("btn.to_list"), callback_data="pick:rep:list")
    b.adjust(1)
    return b.as_markup()


def history_item_keyboard(workout_id: int, show_ai_button: bool = False) -> InlineKeyboardMarkup:
    b = InlineKeyboardBuilder()
    if show_ai_button:
        b.row(InlineKeyboardButton(text=i18n.t("btn.ai_comment"), callback_data=f"ai:comment:{workout_id}"))
    b.row(
        InlineKeyboardButton(text=i18n.t("btn.picture"), callback_data=f"hist:card:{workout_id}"),
        InlineKeyboardButton(text=i18n.t("btn.edit"), callback_data=f"hist:edit:{workout_id}"),
    )
    b.row(
        InlineKeyboardButton(text=i18n.t("btn.delete"), callback_data=f"hist:del:{workout_id}"),
        InlineKeyboardButton(text=i18n.t("btn.to_list"), callback_data="hist:back"),
    )
    return b.as_markup()


def workout_card_keyboard(
    workout_id: int, show_ai_button: bool = False, show_achievements: bool = False
) -> InlineKeyboardMarkup:
    """show_achievements: only when this workout actually unlocked a badge. The
    card announces the new badge in its text, and until now there was nowhere to
    go and look at it — the grid lives behind Прогресс → выбор группы."""
    b = InlineKeyboardBuilder()
    if show_ai_button:
        b.row(InlineKeyboardButton(text=i18n.t("btn.ai_comment"), callback_data=f"ai:comment:{workout_id}"))
    if show_achievements:
        # Суффикс :card — «пришли с карточки законченной тренировки», по образцу
        # существующего :prog. Нужен, чтобы экран достижений НЕ съел карточку:
        # из главного меню и из прогресса удалять экран под собой правильно, а
        # карточка это запись в ленте, и второй раз её взять неоткуда.
        b.row(InlineKeyboardButton(
            text=i18n.t("btn.achievements"), callback_data="menu:achievements:card"
        ))
    b.row(
        InlineKeyboardButton(text=i18n.t("btn.picture"), callback_data=f"hist:card:{workout_id}"),
        InlineKeyboardButton(text=i18n.t("btn.note"), callback_data=f"live:addnote:{workout_id}"),
    )
    # A typo caught right here (still fresh in memory) would otherwise mean
    # Меню → История → find this workout → редактировать — same hist:edit
    # callback the history screen's card already uses.
    b.row(
        InlineKeyboardButton(text=i18n.t("btn.edit"), callback_data=f"hist:edit:{workout_id}"),
        InlineKeyboardButton(text=i18n.t("btn.home_menu"), callback_data="live:back_to_menu"),
    )
    return b.as_markup()


def admin_users_keyboard(users, page: int, has_next: bool) -> InlineKeyboardMarkup:
    b = InlineKeyboardBuilder()
    for u in users:
        name = f"@{u['username']}" if u["username"] else str(u["telegram_id"])
        b.button(text=f"{name} ({u['workout_count']})", callback_data=f"admin:u:{u['telegram_id']}")
    nav = []
    if page > 0:
        nav.append(InlineKeyboardButton(text=PAGE_PREV_TEXT(), callback_data=f"admin:up:{page - 1}"))
    if has_next:
        nav.append(InlineKeyboardButton(text=PAGE_NEXT_TEXT(), callback_data=f"admin:up:{page + 1}"))
    b.adjust(1)
    if nav:
        b.row(*nav)
    b.row(InlineKeyboardButton(text=i18n.t("btn.home_menu"), callback_data="admin:menu"))
    return b.as_markup()


def admin_history_list_keyboard(
    workouts, target_user_id: int, page: int, has_next: bool
) -> InlineKeyboardMarkup:
    b = InlineKeyboardBuilder()
    for w in workouts:
        b.button(text=w["label"], callback_data=f"admin:hi:{target_user_id}:{w['id']}")
    nav = []
    if page > 0:
        nav.append(InlineKeyboardButton(text=PAGE_PREV_TEXT(), callback_data=f"admin:hp:{target_user_id}:{page - 1}"))
    if has_next:
        nav.append(InlineKeyboardButton(text=PAGE_NEXT_TEXT(), callback_data=f"admin:hp:{target_user_id}:{page + 1}"))
    b.adjust(1)
    if nav:
        b.row(*nav)
    b.row(InlineKeyboardButton(text=i18n.t("btn.to_users"), callback_data="admin:back"))
    return b.as_markup()


def admin_history_item_keyboard(target_user_id: int) -> InlineKeyboardMarkup:
    b = InlineKeyboardBuilder()
    b.button(text=i18n.t("btn.to_list"), callback_data=f"admin:hb:{target_user_id}")
    b.adjust(1)
    return b.as_markup()


def admin_ai_users_keyboard(users, page: int, has_next: bool) -> InlineKeyboardMarkup:
    b = InlineKeyboardBuilder()
    for u in users:
        name = f"@{u['username']}" if u["username"] else str(u["telegram_id"])
        b.button(text=f"{name} ({u['ai_message_count']})", callback_data=f"admin:aiu:{u['telegram_id']}")
    nav = []
    if page > 0:
        nav.append(InlineKeyboardButton(text=PAGE_PREV_TEXT(), callback_data=f"admin:aip:{page - 1}"))
    if has_next:
        nav.append(InlineKeyboardButton(text=PAGE_NEXT_TEXT(), callback_data=f"admin:aip:{page + 1}"))
    b.adjust(1)
    if nav:
        b.row(*nav)
    b.row(InlineKeyboardButton(text=i18n.t("btn.home_menu"), callback_data="admin:menu"))
    return b.as_markup()


def admin_ai_dialogs_back_keyboard(page: int) -> InlineKeyboardMarkup:
    b = InlineKeyboardBuilder()
    b.button(text=i18n.t("btn.to_list"), callback_data=f"admin:aib:{page}")
    b.adjust(1)
    return b.as_markup()


def row_value(row, key: str):
    """Поле строки БД или dict; None, если такого поля нет (sqlite3.Row
    `in` проверяет значения, а не ключи — поэтому через исключение)."""
    try:
        return row[key]
    except (KeyError, IndexError):
        return None


def admin_user_label(username: Optional[str], email: Optional[str], telegram_id: int) -> str:
    """Как назвать пользователя в админских экранах: @ник, иначе почта из входа
    (у аккаунтов только из приложения ника нет), иначе id."""
    if username:
        return f"@{username}"
    if email:
        return email
    return str(telegram_id)


def admin_activity_users_keyboard(users, page: int, has_next: bool) -> InlineKeyboardMarkup:
    b = InlineKeyboardBuilder()
    for u in users:
        name = admin_user_label(
            u["username"], row_value(u, "email"), u["telegram_id"]
        )
        b.button(text=f"{name} ({u['event_count']})", callback_data=f"admin:acu:{u['telegram_id']}")
    nav = []
    if page > 0:
        nav.append(InlineKeyboardButton(text=PAGE_PREV_TEXT(), callback_data=f"admin:acp:{page - 1}"))
    if has_next:
        nav.append(InlineKeyboardButton(text=PAGE_NEXT_TEXT(), callback_data=f"admin:acp:{page + 1}"))
    b.adjust(1)
    if nav:
        b.row(*nav)
    b.row(InlineKeyboardButton(text=i18n.t("btn.all_users"), callback_data="admin:aca:0"))
    b.row(InlineKeyboardButton(text=i18n.t("btn.site_visits"), callback_data="admin:acs:0"))
    b.row(InlineKeyboardButton(text=i18n.t("btn.home_menu"), callback_data="admin:menu"))
    return b.as_markup()


def admin_site_feed_keyboard(page: int, has_next: bool) -> InlineKeyboardMarkup:
    """Лента посещений сайта: «⬅️ раньше / позже ➡️» и назад к списку людей."""
    b = InlineKeyboardBuilder()
    nav = []
    if has_next:
        nav.append(InlineKeyboardButton(text=i18n.t("btn.earlier"), callback_data=f"admin:acs:{page + 1}"))
    if page > 0:
        nav.append(InlineKeyboardButton(text=i18n.t("btn.later"), callback_data=f"admin:acs:{page - 1}"))
    if nav:
        b.row(*nav)
    b.row(InlineKeyboardButton(text=i18n.t("btn.to_users"), callback_data="admin:acb"))
    return b.as_markup()


def admin_activity_all_keyboard(page: int, has_next: bool) -> InlineKeyboardMarkup:
    """Общая лента всех пользователей: та же логика «⬅️ раньше / позже ➡️», что и в ленте одного юзера."""
    b = InlineKeyboardBuilder()
    nav = []
    if has_next:
        nav.append(InlineKeyboardButton(text=i18n.t("btn.earlier"), callback_data=f"admin:aca:{page + 1}"))
    if page > 0:
        nav.append(InlineKeyboardButton(text=i18n.t("btn.later"), callback_data=f"admin:aca:{page - 1}"))
    if nav:
        b.row(*nav)
    b.row(InlineKeyboardButton(text=i18n.t("btn.to_users"), callback_data="admin:acb"))
    return b.as_markup()


def admin_activity_feed_keyboard(target_user_id: int, page: int, has_next: bool) -> InlineKeyboardMarkup:
    """Лента одного пользователя: страницы — вглубь истории, «⬅️» — назад к списку.

    Стрелки читаются как время, а не как номер страницы: следующая страница —
    это события постарше, поэтому «⬅️ раньше» слева, «позже ➡️» справа.
    """
    b = InlineKeyboardBuilder()
    nav = []
    if has_next:
        nav.append(InlineKeyboardButton(text=i18n.t("btn.earlier"), callback_data=f"admin:acf:{target_user_id}:{page + 1}"))
    if page > 0:
        nav.append(InlineKeyboardButton(text=i18n.t("btn.later"), callback_data=f"admin:acf:{target_user_id}:{page - 1}"))
    if nav:
        b.row(*nav)
    b.row(InlineKeyboardButton(text=i18n.t("btn.to_users"), callback_data="admin:acb"))
    return b.as_markup()


def admin_pushes_keyboard(page: int, has_next: bool) -> InlineKeyboardMarkup:
    b = InlineKeyboardBuilder()
    nav = []
    if page > 0:
        nav.append(InlineKeyboardButton(text=PAGE_PREV_TEXT(), callback_data=f"admin:pp:{page - 1}"))
    if has_next:
        nav.append(InlineKeyboardButton(text=PAGE_NEXT_TEXT(), callback_data=f"admin:pp:{page + 1}"))
    if nav:
        b.row(*nav)
    b.row(InlineKeyboardButton(text=i18n.t("btn.home_menu"), callback_data="admin:menu"))
    return b.as_markup()


def format_utc_offset(tz_offset: int) -> str:
    return "UTC" if tz_offset == 0 else f"UTC{tz_offset:+d}"


# Полные русские названия для экрана настроек — не путать с formatting.UNIT_LABELS
# (это суффикс к числу, "100кг"/"100lb"): тут нужно название единицы целиком, а не
# сокращение рядом с цифрой. Внутренние значения ("kg"/"lb", "epley"/"brzycki")
# остаются как есть везде, где их сравнивают и парсят (db, formatting, handlers.settings).
UNIT_NAMES = {"kg": _lazy("btn.unit_kg"), "lb": _lazy("btn.unit_lb")}


def timezone_picker_keyboard(current: int) -> InlineKeyboardMarkup:
    """Сетка целочасовых смещений от UTC — весь обитаемый диапазон.

    Раньше сетка шла от UTC−1: продукт русскоязычный, и охват «СНГ и Европа»
    выглядел достаточным. Но русскоязычные живут и в Америке, а без своего
    пояса у них уезжает «сегодня» — а с ним границы суток, стрики и
    напоминания — на три-восемь часов, и поправить это было нечем.
    """
    b = InlineKeyboardBuilder()
    for off in range(-11, 15):  # UTC-11 … UTC+14
        label = format_utc_offset(off)
        b.button(text=f"• {label} •" if off == current else label, callback_data=f"settings:tzset:{off}")
    b.button(text=i18n.t("btn.back"), callback_data="settings:tzback")
    # 26 смещений по четыре в ряд, остаток и «назад» — своими рядами.
    b.adjust(4, 4, 4, 4, 4, 4, 2, 1)
    return b.as_markup()


# Автонимы языков — не переводятся: человек, попавший не на тот язык, ищет
# глазами родное слово, а не перевод (см. TONE_OF_VOICE.md, English voice).
LANG_NAMES = {
    "ru": "Русский",
    "en": "English",
    "es": "Español",
    "pt": "Português (Brasil)",
    "pt-PT": "Português (Portugal)",
    "de": "Deutsch",
    "fr": "Français",
    "tr": "Türkçe",
}


def language_keyboard(current: str) -> InlineKeyboardMarkup:
    """Экран выбора языка интерфейса — по образцу timezone_picker_keyboard:
    текущий язык помечается той же разметкой `• label •`, чтобы приём в
    продукте был один."""
    b = InlineKeyboardBuilder()
    for code in LANG_NAMES:
        label = LANG_NAMES[code]
        b.button(text=f"• {label} •" if code == current else label, callback_data=f"settings:langset:{code}")
    b.button(text=i18n.t("btn.back"), callback_data="settings:menu")
    b.adjust(1)
    return b.as_markup()


def onboarding_language_keyboard(current: str) -> InlineKeyboardMarkup:
    """Первый экран новичка, ДО приветствия _ONBOARDING (handlers/workout.py,
    cmd_start) — та же разметка `• label •`, что и у language_keyboard в
    настройках, чтобы приём «текущий выбор» был один на весь продукт.
    Помеченный вариант — это угадка по language_code, а не решение за
    человека: он всё ещё может её поправить, нажав другую кнопку.

    Без «⬅️ Назад»: до выбора языка идти ещё некуда, это первый экран из
    всех.

    Угаданный язык — первой кнопкой, остальные в прежнем порядке: человек
    почти всегда просто подтверждает догадку, и палец должен попадать в неё
    сразу, а не искать «• English •» второй строкой под «Русский»."""
    b = InlineKeyboardBuilder()
    order = [current] if current in LANG_NAMES else []
    order += [code for code in LANG_NAMES if code != current]
    for code in order:
        label = LANG_NAMES[code]
        b.button(text=f"• {label} •" if code == current else label, callback_data=f"onboarding:lang:{code}")
    b.adjust(1)
    return b.as_markup()


def settings_keyboard(
    unit: str,
    formula: str,
    pushes_enabled: bool,
    ai_comments_enabled: bool,
    progression_enabled: bool,
    tz_offset: int = 0,
    show_extra_stats: bool = True,
    show_mcp: bool = False,
    lang: str = "ru",
    show_feedback: bool = False,
    rep_range: Optional[tuple[int, int]] = None,
    gender: Optional[str] = None,
    exercise_images: str = "drawing",
    client_workouts: Optional[bool] = None,
) -> InlineKeyboardMarkup:
    """`client_workouts` — тумблер «Тренировки клиентов» живого тренера
    (users.client_workout_pushes_enabled); None — не тренер, кнопки нет.

    Кнопки идут тремя смысловыми блоками — профиль, тумблеры, данные — без
    заголовков в тексте экрана (handlers.settings.show_settings): подписи кнопок
    говорят сами за себя.

    Первый блок парами по 2 в ряд: все четыре подписи короткие («Единицы: кг»,
    «Часовой пояс: +03:00», ...) и умещаются рядом. Тумблеры — по одному в
    ряд намеренно: с полным текстом «<label>: <глагол>» ни одна пара не
    укладывается вместе в ширину кнопки, не обрезаясь визуально.
    """
    b = InlineKeyboardBuilder()

    # --- Профиль: единицы · часовой пояс · язык · формула e1RM ---
    b.button(text=f"⚖️ {i18n.t('btn.units')}: {UNIT_NAMES.get(unit, unit)}", callback_data="settings:unit")
    b.button(text=f"🕒 {i18n.t('btn.timezone_label')}: {format_utc_offset(tz_offset)}", callback_data="settings:tz")
    # Единственная подпись на этом экране, которая уже переведена: остальные
    # настройки локализуются отдельной фазой, но дорога к смене языка обязана
    # читаться на языке того, кто попал сюда не на свой, — иначе выйти отсюда
    # он не сможет. Значение — автоним, он не переводится никогда.
    b.button(
        text=f"🌐 {i18n.t_in(lang, 'screen.language.button')}: {LANG_NAMES.get(lang, lang)}",
        callback_data="settings:lang",
    )
    # Формулы e1RM здесь нет: у всех Эпли (db._reset_e1rm_formula_to_epley).
    # Пол — в паре с языком: необязательный ответ о себе (users.gender), по
    # нему тренер выбирает род в обращении и нормы.
    b.button(text=gender_button_text(gender), callback_data="settings:gender:menu")

    # --- Как разговариваю: тумблеры ---
    # Все тумблеры ниже — одна конструкция: «<label>: <глагол от первого
    # лица>» / «<label>: <его отрицание>» — раньше формы расходились
    # («вкл»/«выкл», «включены»/«выключены», «считаю»/«не считаю»,
    # «подробно»/«компактно») и один и тот же переключатель на экране читался
    # то канцелярией, то голосом тренера.
    progression_label = (
        i18n.t("btn.progression_on") if progression_enabled else i18n.t("btn.progression_off")
    )
    b.button(text=progression_label, callback_data="settings:progression")
    # Диапазон повторов действует только на подсказку «Цель» — пока подсказки
    # выключены, кнопке нечего настраивать, и её нет (как и в приложении).
    if progression_enabled:
        b.button(
            text=i18n.t(
                "btn.rep_range",
                range=format_rep_range(rep_range or (analytics.REP_RANGE_MIN, analytics.REP_RANGE_MAX)),
            ),
            callback_data="settings:rep_range",
        )
    pushes_label = i18n.t("btn.pushes_on") if pushes_enabled else i18n.t("btn.pushes_off")
    b.button(text=pushes_label, callback_data="settings:pushes")
    ai_label = (
        i18n.t("btn.ai_comments_on") if ai_comments_enabled else i18n.t("btn.ai_comments_off")
    )
    b.button(text=ai_label, callback_data="settings:ai_comments")
    # Только тому, кто включил «Я тренер»: атлету без клиентов тумблер ни о чём.
    if client_workouts is not None:
        b.button(
            text=i18n.t("btn.client_workouts_on" if client_workouts else "btn.client_workouts_off"),
            callback_data="settings:client_workouts",
        )
    images_label = (
        i18n.t("btn.exercise_images_photo") if exercise_images == "photo"
        else i18n.t("btn.exercise_images_drawing")
    )
    b.button(text=images_label, callback_data="settings:exercise_images")
    # «e1RM на карточке» тумблером больше нет: у всех и всегда
    # (db._show_extra_stats_for_everyone).

    # --- Данные: что тренер знает · экспорт · импорт · MCP · отзыв ---
    # Профиль тренирующегося пишет AI-тренер (ai_trainer.save_athlete_profile),
    # и до появления этого экрана посмотреть, что он там про тебя записал, было
    # нельзя нигде — при том что от этих полей зависит, какую программу он
    # соберёт.
    b.button(text=i18n.t("btn.trainer_knows"), callback_data="settings:profile")
    b.button(text=i18n.t("btn.export_csv"), callback_data="settings:export")
    b.button(text=i18n.t("btn.import_csv"), callback_data="settings:import")
    # Скрыт, когда бот развёрнут без публичного адреса для MCP: подключать
    # тогда физически не к чему (см. config.mcp_available).
    if show_mcp:
        b.button(text=i18n.t("btn.connect_mcp"), callback_data="settings:mcp")
    # Скрыт без ADMIN_ID: отзыву было бы некуда лететь (см. config.feedback_available,
    # handlers.feedback.feedback_message).
    if show_feedback:
        b.button(text=i18n.t("btn.feedback_open"), callback_data="feedback:open")

    # Сервис для тренеров (handlers/coach.py): кому открыт дневник и «Я тренер»
    # — про то, кто видит твои данные, поэтому в блоке «Данные», а не в главном
    # меню: заходят сюда редко, а главное меню — рабочий экран каждого дня.
    b.button(text=i18n.t("btn.coach"), callback_data="coach:hub")
    # Добавлена в конец списка нарочно — экран настроек не раз перестраивался,
    # и лишняя кнопка в конце безопаснее вставки посередине.
    b.button(text=i18n.t("btn.invite_friend"), callback_data="invite:show")
    # Последней в блоке «Данные» и отдельной строкой от всего остального:
    # единственная необратимая кнопка на экране, промахиваться по ней нельзя.
    # Требование Apple 5.1.1(v) — путь «удалить аккаунт» должен быть внутри
    # продукта, и в приложении он живёт там же (DELETE /v1/account).
    b.button(text=i18n.t("btn.delete_account"), callback_data="settings:delete")
    b.button(text=i18n.t("btn.home_menu"), callback_data="settings:back")
    # 2+2 для блока «Профиль» (все подписи короткие), пол — пятой кнопкой
    # отдельной строкой, дальше — по одной кнопке
    # в ряд для тумблеров, блока «Данные» и «Меню»: adjust повторяет последний
    # размер на хвост, так что явно перечислять единицы для каждой из
    # оставшихся кнопок не нужно.
    b.adjust(2, 2, 1)
    return b.as_markup()


# Значения users.gender в том порядке, в каком они стоят на экране выбора;
# "none" — кнопка «Не выбран», в базе это NULL.
GENDER_CHOICES = ("male", "female", "none")


def gender_value_text(gender: Optional[str]) -> str:
    """«Мужской» / «Женский» / «Не выбран» — на языке рендера."""
    return i18n.t(f"settings.gender.value.{gender if gender in ('male', 'female') else 'none'}")


def gender_button_text(gender: Optional[str]) -> str:
    return i18n.t("settings.gender.button", value=gender_value_text(gender))


def gender_keyboard(current: Optional[str], source: str) -> InlineKeyboardMarkup:
    """Экран «Пол»: три варианта, галочка у выбранного, «Назад» туда, откуда
    пришли (`source`: "menu" — настройки, "profile" — «Что я про тебя знаю»)."""
    b = InlineKeyboardBuilder()
    selected = current if current in ("male", "female") else "none"
    for choice in GENDER_CHOICES:
        text = gender_value_text(choice)
        if choice == selected:
            text = f"✓ {text}"
        b.button(text=text, callback_data=f"settings:gset:{choice}:{source}")
    back = "settings:profile" if source == "profile" else "settings:menu"
    b.button(text=i18n.t("btn.back"), callback_data=back)
    b.adjust(1)
    return b.as_markup()


# Подписи пресетов диапазона повторов — ключи каталога, а не готовый текст:
# строка резолвится на рендере, на языке того, кто смотрит. У трёх «средних»
# подписи нет — цифр хватает.
REP_RANGE_PRESET_LABEL_KEYS = {
    (3, 6): "settings.rep_range.preset.strength",
    (5, 12): "settings.rep_range.preset.default",
    (12, 20): "settings.rep_range.preset.endurance",
}


def format_rep_range(rep_range: tuple[int, int]) -> str:
    return f"{rep_range[0]}–{rep_range[1]}"


def rep_range_keyboard(current: tuple[int, int]) -> InlineKeyboardMarkup:
    """Экран «🔢 Диапазон повторов»: пять пресетов (analytics.REP_RANGE_PRESETS),
    галочка у выбранного, и «Назад» в настройки."""
    b = InlineKeyboardBuilder()
    for low, high in analytics.REP_RANGE_PRESETS:
        text = format_rep_range((low, high))
        label_key = REP_RANGE_PRESET_LABEL_KEYS.get((low, high))
        if label_key:
            text = f"{text} · {i18n.t(label_key)}"
        if (low, high) == tuple(current):
            text = f"✓ {text}"
        b.button(text=text, callback_data=f"settings:rep_range:{low}:{high}")
    b.button(text=i18n.t("btn.back"), callback_data="settings:menu")
    b.adjust(1)
    return b.as_markup()


def profile_keyboard(gender: Optional[str] = None) -> InlineKeyboardMarkup:
    """Экран «🧬 Обо мне»: посмотреть и, если надо, стереть.

    Правится профиль репликой тренеру, а не отсюда: поля свободнотекстовые, и
    городить под каждое свой ввод значило бы дублировать разговор, который для
    этого и существует. А вот стереть всё разом словами не попросишь — модель
    save_athlete_profile пустые поля игнорирует, — поэтому кнопка одна.

    Пол — исключение: его тренер не пишет, это та же настройка, что
    ⚙️ Настройки → Пол, и меняется той же кнопкой; «Очистить» его не трогает.
    """
    b = InlineKeyboardBuilder()
    b.button(text=gender_button_text(gender), callback_data="settings:gender:profile")
    b.button(text=i18n.t("btn.clear"), callback_data="settings:profileclear")
    b.button(text=i18n.t("btn.back"), callback_data="settings:menu")
    b.adjust(1)
    return b.as_markup()


# Клиенты, которые подключаются коннектором по OAuth: адрес и код из бота, ни
# одного файла конфигурации. Их инструкции показываются всегда — токена они не
# требуют вовсе.
MCP_OAUTH_CLIENTS = [
    ("claude", "☁️ Claude"),
    ("claude_code", "🖥 Claude Code"),
]

# Второй ряд. Два Claude стоят рядом в первом — они и называются похоже, и
# ищутся вместе; ChatGPT уезжает ниже, чтобы ряды не читались как «Claude против
# всех остальных».
#
# Список нарочно короткий: экран нужен, чтобы человек подключился, а не чтобы
# перечислить всё, что умеет MCP. Cursor и VS Code подключаются тем же
# коннектором по тому же адресу.
MCP_SECOND_ROW_CLIENTS = [
    ("chatgpt", "🤖 ChatGPT"),
]

# Все клиенты сразу: ключи совпадают с handlers.mcp_access.GUIDES.
MCP_CLIENTS = MCP_OAUTH_CLIENTS + MCP_SECOND_ROW_CLIENTS


def mcp_keyboard(
    has_token: bool, has_connections: bool = False, token: str | None = None
) -> InlineKeyboardMarkup:
    """Экран /mcp: сверху простой путь, ниже — токен для терминала.

    Порядок ровно такой, потому что подключение коннектором доступно всем и
    сразу, а токен нужен меньшинству: ставить его первым значит отправлять
    человека копировать секрет в конфиг там, где хватило бы шести цифр.
    Кнопка «Подключённые приложения» появляется, только когда есть что
    отключать, — иначе это тап в пустой список.

    Кнопки разложены по рядам, а не столбиком: девять штук в одну колонку — это
    простыня, в которой глазу не за что зацепиться, хотя группы очевидны
    (клиенты / код и приложения / токен). Парами они читаются как три раздела.

    `token` — значение для кнопки-копирования: экран показывает токен целиком в
    `<pre>`, но копия одним тапом (Bot API `copy_text`) надёжнее выделения
    мышью или тапа по блоку кода. Без значения (токена ещё не выдали) кнопки
    нет — копировать нечего.
    """
    b = InlineKeyboardBuilder()
    # Claude один на браузер и приложение — путь там ровно один и тот же, и второй
    # экран с тем же текстом только сбивает. Claude Code рядом с ним: тоже Claude,
    # тоже коннектором, отличается только тем, что живёт в терминале.
    b.row(
        *(
            InlineKeyboardButton(text=label, callback_data=f"mcp:how:{kind}")
            for kind, label in MCP_OAUTH_CLIENTS
        )
    )
    b.row(
        *(
            InlineKeyboardButton(text=label, callback_data=f"mcp:how:{kind}")
            for kind, label in MCP_SECOND_ROW_CLIENTS
        )
    )
    # Код — после инструкций, а не первым: он живёт минуты и нужен на середине
    # пути, когда приложение уже открыло страницу подтверждения. Взятый заранее
    # успевает истечь, пока человек ищет в приложении раздел коннекторов, — та же
    # кнопка есть на каждом экране инструкции, где она и к месту.
    b.row(InlineKeyboardButton(text=i18n.t("btn.connection_code"), callback_data="mcp:code"))
    if has_connections:
        b.row(
            InlineKeyboardButton(
                text=i18n.t("btn.connected_apps"), callback_data="mcp:apps"
            )
        )
    if has_token:
        b.row(
            InlineKeyboardButton(text=i18n.t("btn.reissue"), callback_data="mcp:issue"),
            InlineKeyboardButton(text=i18n.t("btn.revoke"), callback_data="mcp:revoke"),
        )
        if token:
            b.row(
                InlineKeyboardButton(
                    text=i18n.t("btn.copy_token"), copy_text=CopyTextButton(text=token)
                )
            )
    else:
        b.row(
            InlineKeyboardButton(
                text=i18n.t("btn.issue_token"), callback_data="mcp:issue"
            )
        )
    b.row(InlineKeyboardButton(text=i18n.t("btn.settings"), callback_data="menu:settings"))
    return b.as_markup()


def mcp_guide_keyboard(
    code_kind: str | None = None,
    *,
    address: str | None = None,
    code: str | None = None,
    directory: str | None = None,
) -> InlineKeyboardMarkup:
    """Экран инструкции: копии значений из `<pre>`, потом назад к списку клиентов.

    `code_kind` — вид инструкции, на которой показан код связывания. Тогда сверху
    появляется «🔄 Новый код», и он перерисовывает эту же инструкцию: истёкший код
    — обычный исход, и лечиться он должен на месте, а не походом на другой экран.

    `address`/`code` — значения, которые на этом экране показаны как отдельный
    `<pre>`-блок (а не спрятаны внутри команды для терминала): у Claude Code
    адрес есть только внутри `claude mcp add ...`, и отдельной кнопки под него
    поэтому нет — копия всей команды и так на месте, во встроенной кнопке блока
    кода.

    `directory` — страница коннектора в каталоге клиента (у Claude): тогда
    первой идёт кнопка-ссылка «Открыть в Claude», а адрес уезжает под код —
    в инструкции он теперь запасной путь последней строкой.
    """
    b = InlineKeyboardBuilder()
    copy_address = (
        InlineKeyboardButton(text=i18n.t("btn.copy_address"), copy_text=CopyTextButton(text=address))
        if address
        else None
    )
    # Порядок кнопок — как в тексте самой инструкции: без каталога адрес
    # называют раньше кода, с каталогом — ссылка, код, и адрес запасным.
    if directory:
        b.row(InlineKeyboardButton(text=i18n.t("btn.open_in_claude"), url=directory))
    if copy_address and not directory:
        b.row(copy_address)
    if code:
        b.row(
            InlineKeyboardButton(
                text=i18n.t("btn.copy_code"), copy_text=CopyTextButton(text=code)
            )
        )
    if copy_address and directory:
        b.row(copy_address)
    if code_kind:
        # Суффикс :new — чтобы просто вернуться на этот экран можно было, не
        # трогая код: человек мог его уже скопировать и зайти перечитать шаг.
        b.row(InlineKeyboardButton(text=i18n.t("btn.new_code"), callback_data=f"mcp:how:{code_kind}:new"))
    b.row(InlineKeyboardButton(text=i18n.t("btn.to_connection"), callback_data="mcp:open"))
    return b.as_markup()


def mcp_code_keyboard(*, address: str | None = None, code: str | None = None) -> InlineKeyboardMarkup:
    """Экран кода без инструкции — для тех, у кого страница подтверждения уже
    открыта. «Новый код» тут же: код живёт минуты."""
    b = InlineKeyboardBuilder()
    if code:
        b.row(
            InlineKeyboardButton(
                text=i18n.t("btn.copy_code"), copy_text=CopyTextButton(text=code)
            )
        )
    if address:
        b.row(
            InlineKeyboardButton(
                text=i18n.t("btn.copy_address"), copy_text=CopyTextButton(text=address)
            )
        )
    b.row(InlineKeyboardButton(text=i18n.t("btn.new_code"), callback_data="mcp:code"))
    b.row(InlineKeyboardButton(text=i18n.t("btn.to_connection"), callback_data="mcp:open"))
    return b.as_markup()


def mcp_apps_keyboard(connections: list[tuple[str, str]]) -> InlineKeyboardMarkup:
    """Подключённые приложения: на каждое — своя кнопка «Отключить».

    Отзыв именно по приложению, а не «всё сразу»: у человека может быть
    подключён и браузерный Claude, и ChatGPT, и убить оба, чтобы закрыть один,
    — это не отзыв доступа, а поломка настроенного.
    """
    b = InlineKeyboardBuilder()
    for client_id, name in connections:
        b.button(text=i18n.t("btn.disconnect", name=name), callback_data=f"mcp:off:{client_id}")
    b.button(text=i18n.t("btn.to_connection"), callback_data="mcp:open")
    b.adjust(1)
    return b.as_markup()


# Chart window options for the weight diary (weeks; 0 = all history). The 10/20
# split mirrors the progress chart's periods so both screens offer the same shape.
BODYWEIGHT_PERIODS = [(10, _lazy("btn.weeks_n", n=10)), (20, _lazy("btn.weeks_n", n=20)), (0, _lazy("btn.all_weeks"))]
# A bounded window, not all history: the screen lists every entry in it, and on a
# daily weigh-in "Всё" grows without bound. "Всё" stays one tap away.
DEFAULT_BODYWEIGHT_WEEKS = 20


def bodyweight_keyboard(has_logs: bool, weeks: int = 0, show_periods: bool = False) -> InlineKeyboardMarkup:
    b = InlineKeyboardBuilder()
    if has_logs:
        b.row(InlineKeyboardButton(text=i18n.t("btn.entries"), callback_data="bw:list:0"))
    if show_periods:
        period_buttons = [
            InlineKeyboardButton(
                text=f"• {label} •" if value == weeks else str(label), callback_data=f"bw:period:{value}"
            )
            for value, label in BODYWEIGHT_PERIODS
        ]
        b.row(*period_buttons)
    b.row(InlineKeyboardButton(text=i18n.t("btn.home_menu"), callback_data="bw:menu"))
    return b.as_markup()


# Сколько записей веса на страницу списка «✏️ Записи».
BODYWEIGHT_LIST_PAGE_SIZE = 10


def bodyweight_list_keyboard(rows: Sequence, unit: str, page: int, has_next: bool) -> InlineKeyboardMarkup:
    """Экран «✏️ Записи»: правка и удаление любой записи, страницами.

    Каждая запись — своя строка: «14.03 · 82.5» открывает правку веса, 🗑
    рядом удаляет. rows — страница bodyweight_logs (id, logged_at, weight),
    как возвращает db.list_bodyweight_logs_page.
    """
    b = InlineKeyboardBuilder()
    u = formatting.unit_label(unit)
    for r in rows:
        label = f"{dt.datetime.fromisoformat(r['logged_at']).strftime('%d.%m')} · {formatting.format_weight(r['weight'])}{u}"
        b.row(
            InlineKeyboardButton(text=label, callback_data=f"bw:editrec:{r['id']}:{page}"),
            InlineKeyboardButton(text="🗑", callback_data=f"bw:delrec:{r['id']}:{page}"),
        )
    nav = []
    if page > 0:
        nav.append(InlineKeyboardButton(text=PAGE_PREV_TEXT(), callback_data=f"bw:list:{page - 1}"))
    if has_next:
        nav.append(InlineKeyboardButton(text=PAGE_NEXT_TEXT(), callback_data=f"bw:list:{page + 1}"))
    if nav:
        b.row(*nav)
    b.row(InlineKeyboardButton(text=i18n.t("btn.to_weight_diary"), callback_data="menu:bodyweight"))
    return b.as_markup()


def limit_ack_keyboard(kind: str) -> InlineKeyboardMarkup:
    """Под предупреждением о лимите на своём аккаунте (см. ai_limits.preview_text).

    Одна кнопка: нажал — и до конца суток этот вид лимита тебя пропускает.
    """
    b = InlineKeyboardBuilder()
    b.row(InlineKeyboardButton(text=i18n.t("btn.limit_ack"), callback_data=f"ail:ack:{kind}"))
    return b.as_markup()


def back_keyboard(cb: str) -> InlineKeyboardMarkup:
    """Одна кнопка «⬅️ Назад» — для экранов, где больше делать нечего."""
    b = InlineKeyboardBuilder()
    b.button(text=i18n.t("btn.back"), callback_data=cb)
    return b.as_markup()


def cancel_keyboard(cb: str = "cancel") -> InlineKeyboardMarkup:
    b = InlineKeyboardBuilder()
    b.button(text=i18n.t("btn.cancel"), callback_data=cb)
    return b.as_markup()


def routine_exercise_target_keyboard(cb: str) -> InlineKeyboardMarkup:
    """Prompt after picking an exercise to add to a routine: type a target
    ("3x8-12") or skip and leave it blank."""
    b = InlineKeyboardBuilder()
    b.button(text=i18n.t("btn.skip_arrow"), callback_data=cb)
    b.adjust(1)
    return b.as_markup()


def feedback_keyboard() -> InlineKeyboardMarkup:
    b = InlineKeyboardBuilder()
    b.button(text=i18n.t("btn.done_check"), callback_data="feedback:done")
    return b.as_markup()


def push_cta_keyboard(
    text: Optional[str] = "push.cta.default", *, with_tz_hint: bool = False,
    callback_data: str = "push:start_workout",
) -> InlineKeyboardMarkup:
    """Attached to daily-rotation push notifications: routes straight into starting a workout.

    `text` — КЛЮЧ каталога (см. engagement.PUSH_CTA_BY_CATEGORY/DEFAULT_PUSH_CTA),
    не готовый текст: рендерится здесь через i18n.t(text), в языке того, кому
    уходит пуш (engagement._deliver оборачивает доставку в i18n.use_lang).
    Кнопка — последняя строка пуша, и «▶ Начать тренировку» под «серия на кону»
    звучит как реклама, а «▶ Спасти серию» — как продолжение реплики тренера.
    `text=None` — только строка про пояс, без основной кнопки (у дайджестов
    своей CTA нет, см. PushDecision.with_cta).

    Отдельный callback_data от главного меню (`push:start_workout`, не
    `menu:start_workout`) — не однофамилец: тот хендлер удаляет
    callback.message, что для меню правильно (это его собственный одноразовый
    экран), а тут callback.message — сам пуш, и его нужно оставить в чате.

    `with_tz_hint` — вторая строка под ПЕРВЫМ пушем, который вообще получает
    человек (см. engagement._deliver и db.tz_push_hint_shown): часы у бота
    свои, а пояс — предположение, и если пуш пришёл не вовремя, тут же есть
    кнопка это поправить. Ведёт в уже существующий пикер (settings:tz), а не
    в свой отдельный экран.

    Дайджест (`text=None`) без кнопок был тупиком: тренер подводит итоги недели
    и советует, что добрать, — а дальше человеку некуда ткнуть, хотя вся сводка
    с объёмом и рекордами лежит ровно в одном экране отсюда. Поэтому там встаёт
    «🏠 Меню». Под пушем со СВОЕЙ кнопкой её нет: «▶ Начать тренировку» — и есть
    то самое действие, ради которого пуш послан, а вторая строка под ним только
    растащит внимание.

    Колбэк — `live:back_to_menu`, тот же, что у карточки законченной тренировки
    (и у сообщения об ошибке в main.py): он открывает меню, НЕ удаляя сообщение,
    с которого пришли. Для пуша это обязательно — дайджест недели человек
    перечитывает, а не пролистывает один раз.
    """
    b = InlineKeyboardBuilder()
    if text:
        # `callback_data` — у пуша про фичу (engagement._deliver_feature) кнопка
        # ведёт в саму фичу; колбэк обязан оставлять пуш в чате, как и
        # push:start_workout (ai:videohint, ann:buildprog — оба так и делают).
        b.button(text=i18n.t(text), callback_data=callback_data)
    else:
        b.button(text=i18n.t("btn.home_menu"), callback_data="live:back_to_menu")
    if with_tz_hint:
        b.button(text=i18n.t("btn.tz_hint"), callback_data="settings:tz")
    b.adjust(1)
    return b.as_markup()


def import_overview_cta_keyboard() -> InlineKeyboardMarkup:
    """Под AI-разбором истории сразу после импорта (см. handlers.csv_import.
    _attach_import_overview) — разбор сам по себе монолог, а кнопка сразу
    задаёт тренеру готовый вопрос про эту же историю, тем же путём, что и
    готовые вопросы интро (см. handlers.ai_trainer.ai_import_cta)."""
    b = InlineKeyboardBuilder()
    b.button(text=i18n.t("btn.ai_import_cta"), callback_data="ai:import_cta")
    return b.as_markup()


def donate_keyboard(presets: Sequence[int]) -> InlineKeyboardMarkup:
    """Экран доната (см. handlers/donate.py): пресеты звёзд в ряд, «Назад»
    отдельной строкой под ними."""
    b = InlineKeyboardBuilder()
    for stars in presets:
        b.button(text=f"{stars} ⭐", callback_data=f"donate:pay:{stars}")
    b.button(text=i18n.t("btn.back"), callback_data="donate:back")
    b.adjust(len(presets), 1)
    return b.as_markup()


def announcement_keyboard(buttons: Sequence[tuple[str, str]]) -> InlineKeyboardMarkup:
    """Кнопки под разовой релизной рассылкой (см. announcements.py).

    По одной в строку: в анонсе их обычно две, и каждая — вход в свою фичу, а
    не «да/нет». Две кнопки в ряд читаются как выбор из одного, а тут можно и
    то, и другое.

    Цель — либо callback внутрь бота, либо ссылка наружу: анонс бывает и про то,
    что живёт не в боте (каталог, канал), а туда callback'ом не попасть.
    """
    b = InlineKeyboardBuilder()
    for text, target in buttons:
        if target.startswith("https://") or target.startswith("http://"):
            b.button(text=text, url=target)
        else:
            b.button(text=text, callback_data=target)
    b.adjust(1)
    return b.as_markup()


# Функции, не константы, по той же причине, что PAGE_PREV_TEXT/PAGE_NEXT_TEXT
# выше: значение зависит от текущего языка в момент рендера календаря, а не
# от языка процесса на момент импорта модуля.
_CAL_WEEKDAY_KEYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")


def _cal_weekdays() -> list[str]:
    return [i18n.t(f"btn.cal.{code}") for code in _CAL_WEEKDAY_KEYS]


def _cal_month_name(month: int) -> str:
    return i18n.t(f"btn.cal.month_{month}")


def calendar_keyboard(
    prefix: str,
    year: int,
    month: int,
    today: dt.date | None = None,
    marked: set[str] | None = None,
    show_quick_dates: bool = True,
    back_text: str | None = None,
    back_cb: str | None = None,
) -> InlineKeyboardMarkup:
    """Month grid for picking a past date without typing дд.мм.гггг.

    Day taps emit ``{prefix}:date:{iso}`` — the same callback the quick buttons
    already use, so existing per-flow date handlers catch calendar picks for
    free. Month arrows emit ``{prefix}:cal:{year}-{month}`` (re-render only),
    blanks and labels emit ``{prefix}:noop``. Future days and future months are
    not selectable — a past workout can't be dated ahead of today, and history
    can't have a workout in the future either.

    marked: ISO dates (YYYY-MM-DD) to mark with the workout icon — used by the history
    calendar (handlers/history.py) to show which days actually have a workout;
    unset for backfill, where every past day is a valid destination and none
    needs to stand out. show_quick_dates hides the "Сегодня/Вчера" row for that
    same screen — picking a date to log wants the shortcut, browsing history
    doesn't. back_text/back_cb override the trailing button's label and target
    (default: btn.cancel / ``{prefix}:cancel``, backfill's own "отмена").
    """
    today = today or dt.date.today()
    marked = marked or set()
    b = InlineKeyboardBuilder()

    first = dt.date(year, month, 1)
    prev_last = first - dt.timedelta(days=1)
    next_first = dt.date(year + 1, 1, 1) if month == 12 else dt.date(year, month + 1, 1)
    can_next = next_first <= dt.date(today.year, today.month, 1)
    b.row(
        InlineKeyboardButton(text="‹", callback_data=f"{prefix}:cal:{prev_last.year}-{prev_last.month}"),
        InlineKeyboardButton(text=f"{_cal_month_name(month)} {year}", callback_data=f"{prefix}:noop"),
        InlineKeyboardButton(
            text="›" if can_next else " ",
            callback_data=f"{prefix}:cal:{next_first.year}-{next_first.month}" if can_next else f"{prefix}:noop",
        ),
    )
    b.row(*[InlineKeyboardButton(text=w, callback_data=f"{prefix}:noop") for w in _cal_weekdays()])

    cells = [InlineKeyboardButton(text=" ", callback_data=f"{prefix}:noop") for _ in range(first.weekday())]
    days_in_month = (next_first - first).days
    for d in range(1, days_in_month + 1):
        date = dt.date(year, month, d)
        if date > today:
            cells.append(InlineKeyboardButton(text="·", callback_data=f"{prefix}:noop"))
        else:
            # День с тренировкой — с иконкой тренировки из словаря эмодзи: точка
            # рядом с числом на телефоне терялась, а жирным кнопку не сделать.
            # Сегодня без тренировки — в точках, как в бэкфилле; с тренировкой
            # иконка важнее, вторую рамку не рисуем.
            if date.isoformat() in marked:
                label = f"🏋️{d}"
            elif date == today:
                label = f"·{d}·"
            else:
                label = str(d)
            cells.append(InlineKeyboardButton(text=label, callback_data=f"{prefix}:date:{date.isoformat()}"))
    while len(cells) % 7:
        cells.append(InlineKeyboardButton(text=" ", callback_data=f"{prefix}:noop"))
    for i in range(0, len(cells), 7):
        b.row(*cells[i : i + 7])

    if show_quick_dates:
        yesterday = today - dt.timedelta(days=1)
        b.row(
            InlineKeyboardButton(text=i18n.t("btn.today_plain"), callback_data=f"{prefix}:date:{today.isoformat()}"),
            InlineKeyboardButton(text=i18n.t("btn.yesterday"), callback_data=f"{prefix}:date:{yesterday.isoformat()}"),
        )
    b.row(
        InlineKeyboardButton(
            text=back_text if back_text is not None else i18n.t("btn.cancel"),
            callback_data=back_cb if back_cb is not None else f"{prefix}:cancel",
        )
    )
    return b.as_markup()


def exercise_resolve_keyboard(
    candidates, name: str, prefix: str, remaining: int = 0, templates=()
) -> InlineKeyboardMarkup:
    """remaining: how many unmatched names are still queued after this one. With
    a foreign CSV that's dozens of names, each needing a pick plus a muscle-group
    choice — "создать все остальные" is the escape hatch that isn't throwing the
    whole import away.

    templates: каталожные шаблоны, подошедшие по имени. Импорт — самый массовый
    вход новых упражнений, и без этого ряда имя, буквально совпадающее с
    каталогом, заводилось голым: без техники, без фото и без группы."""
    b = InlineKeyboardBuilder()
    items = [(f"{prefix}:pick:{ex['id']}", ex["display_name"]) for ex in candidates[:6]]
    for row in named_buttons(items):
        b.row(*row)
    lang = i18n.get_lang()
    for tpl in list(templates)[:4]:
        # Шаблон каталога хранится русским именем-идентичностью; кнопка
        # показывает его на языке атлета (seed_data.localized_exercise_name).
        b.row(
            InlineKeyboardButton(
                text=f"📋 {seed_data.localized_exercise_name(tpl['name'], lang)}",
                callback_data=f"{prefix}:tpl:{tpl['id']}",
            )
        )
    b.row(InlineKeyboardButton(text=i18n.t("btn.create_named", name=name), callback_data=f"{prefix}:create"))
    if remaining > 0:
        # «Все оставшиеся» — вместе с этим: число на кнопке то же, что
        # заведётся по нажатию.
        b.row(
            InlineKeyboardButton(
                text=i18n.t("btn.create_all_remaining", n=remaining + 1),
                callback_data=f"{prefix}:createall",
            )
        )
    b.row(InlineKeyboardButton(text=i18n.t("btn.cancel_all_input"), callback_data=f"{prefix}:cancelall"))
    return b.as_markup()


def edit_workout_keyboard(exercises) -> InlineKeyboardMarkup:
    """Top level of editing a past workout: one button per exercise.

    exercises: ordered (block_id, exercise_id, label) rows.
    A button per *set* here (with the exercise name repeated in every label, plus
    a "➕ Добавить сет" and a "🗑 Убрать" row each) ran to 30+ single-column rows on an
    ordinary 5-exercise session — the sets live one level down instead, where the
    exercise is already named by the screen's own header.
    """
    b = InlineKeyboardBuilder()
    for block_id, exercise_id, label in exercises:
        b.button(text=label, callback_data=f"editw:ex:{block_id}:{exercise_id}")
    b.button(text=i18n.t("btn.new_exercise"), callback_data="editw:newex")
    b.button(text=i18n.t("btn.change_date"), callback_data="editw:date")
    b.button(text=i18n.t("btn.done_check"), callback_data="editw:done")
    b.adjust(1)
    return b.as_markup()


def edit_exercise_keyboard(block_id: int, exercise_id: int, sets) -> InlineKeyboardMarkup:
    """One exercise's sets inside the edit flow. sets: (set_id, label) pairs —
    labels carry no exercise name, the screen header already does."""
    b = InlineKeyboardBuilder()
    for set_id, label in sets:
        b.button(text=label, callback_data=f"editw:set:{set_id}")
    b.button(text=i18n.t("btn.add_set"), callback_data=f"editw:addset:{block_id}:{exercise_id}")
    b.button(text=i18n.t("btn.remove_exercise_whole"), callback_data=f"editw:rmexask:{block_id}")
    b.button(text=i18n.t("btn.to_exercises"), callback_data="editw:top")
    b.adjust(1)
    return b.as_markup()


def set_actions_keyboard(set_id: int, cardio: bool = False) -> InlineKeyboardMarkup:
    """`cardio` — кардио-подход: правится время и дистанция, а не вес и повторы."""
    b = InlineKeyboardBuilder()
    b.button(
        text=i18n.t("btn.edit_cardio_set" if cardio else "btn.edit_weight_reps"),
        callback_data=f"editw:editset:{set_id}",
    )
    b.button(text=i18n.t("btn.delete_set"), callback_data=f"editw:delset:{set_id}")
    b.button(text=i18n.t("btn.back"), callback_data="editw:back")
    b.adjust(1)
    return b.as_markup()


def csv_import_page_keyboard(
    page: int, total_pages: int, new_count: int, dup_count: int,
    catalog_names: Optional[bool] = None,
) -> InlineKeyboardMarkup:
    """Экран подтверждения импорта — несколько тренировок на странице, как
    список в истории: переключалки влево/вправо между страницами файла, а
    решение «загрузить» общее для всех и не зависит от того, на какой
    странице стоишь.
    """
    b = InlineKeyboardBuilder()
    nav = []
    if page > 0:
        nav.append(InlineKeyboardButton(text=PAGE_PREV_TEXT(), callback_data=f"imp:page:{page - 1}"))
    if page + 1 < total_pages:
        nav.append(InlineKeyboardButton(text=PAGE_NEXT_TEXT(), callback_data=f"imp:page:{page + 1}"))
    if nav:
        b.row(*nav)
    if new_count:
        # Без дублей это и есть весь файл — «Загрузить N» тогда просто
        # повторяет число из заголовка, а «всё» короче и не требует сверки.
        text = i18n.t("btn.upload_all") if not dup_count else i18n.t("btn.upload_new", n=new_count)
        b.row(InlineKeyboardButton(text=text, callback_data="imp:save"))
    if dup_count:
        total = new_count + dup_count
        b.row(InlineKeyboardButton(
            text=i18n.t("btn.upload_all_with_dupes", n=total), callback_data="imp:saveall"
        ))
    if catalog_names is not None:
        # Узнанное в каталоге встаёт под его именем; кнопка — вернуть имена
        # из файла (и обратно). None — переименовывать нечего, кнопки нет.
        key = "btn.import_keep_file_names" if catalog_names else "btn.import_catalog_names"
        b.row(InlineKeyboardButton(text=i18n.t(key), callback_data="imp:names"))
    b.row(InlineKeyboardButton(text=i18n.t("btn.cancel"), callback_data="imp:cancel"))
    return b.as_markup()


def csv_import_all_duplicates_keyboard(page: int, total_pages: int) -> InlineKeyboardMarkup:
    """Всё из файла уже есть в истории: главная кнопка — «Понятно», а
    «загрузить с дублями» спрятана во второстепенное меню (imp:more), а не
    стоит единственной кнопкой действия на экране."""
    b = InlineKeyboardBuilder()
    nav = []
    if page > 0:
        nav.append(InlineKeyboardButton(text=PAGE_PREV_TEXT(), callback_data=f"imp:page:{page - 1}"))
    if page + 1 < total_pages:
        nav.append(InlineKeyboardButton(text=PAGE_NEXT_TEXT(), callback_data=f"imp:page:{page + 1}"))
    if nav:
        b.row(*nav)
    b.row(InlineKeyboardButton(text=i18n.t("btn.got_it"), callback_data="imp:ok"))
    b.row(InlineKeyboardButton(text=i18n.t("btn.import_more"), callback_data="imp:more"))
    return b.as_markup()


def csv_import_dupes_submenu_keyboard(total: int) -> InlineKeyboardMarkup:
    b = InlineKeyboardBuilder()
    b.row(InlineKeyboardButton(text=i18n.t("btn.upload_all_with_dupes", n=total), callback_data="imp:saveall"))
    b.row(InlineKeyboardButton(text=i18n.t("btn.back"), callback_data="imp:moreback"))
    return b.as_markup()


def import_intro_keyboard(has_undo: bool) -> InlineKeyboardMarkup:
    """Экран «пришли файл»: «Отмена» и, если за 30 дней были импорты, —
    вход в их отмену (imp:batches)."""
    b = InlineKeyboardBuilder()
    if has_undo:
        b.row(InlineKeyboardButton(text=i18n.t("btn.import_undo_past"), callback_data="imp:batches"))
    b.row(InlineKeyboardButton(text=i18n.t("btn.cancel"), callback_data="imp:cancel"))
    return b.as_markup()


def import_result_keyboard(batch_id: str) -> InlineKeyboardMarkup:
    b = InlineKeyboardBuilder()
    b.row(InlineKeyboardButton(text=i18n.t("btn.import_undo"), callback_data=f"imp:undo:{batch_id}"))
    return b.as_markup()


def import_batches_keyboard(items: Sequence[tuple[str, str]]) -> InlineKeyboardMarkup:
    """Импорты, которые ещё можно отменить: (batch_id, подпись)."""
    b = InlineKeyboardBuilder()
    for batch_id, label in items:
        b.row(InlineKeyboardButton(text=f"↩️ {label}", callback_data=f"imp:undo:{batch_id}"))
    b.row(InlineKeyboardButton(text=i18n.t("btn.back"), callback_data="settings:import"))
    return b.as_markup()


def import_undo_confirm_keyboard(batch_id: str) -> InlineKeyboardMarkup:
    b = InlineKeyboardBuilder()
    b.row(InlineKeyboardButton(text=i18n.t("btn.import_undo_yes"), callback_data=f"imp:undoyes:{batch_id}"))
    b.row(InlineKeyboardButton(text=i18n.t("btn.import_undo_no"), callback_data="imp:undono"))
    return b.as_markup()


def import_notes_consent_keyboard() -> InlineKeyboardMarkup:
    b = InlineKeyboardBuilder()
    b.row(InlineKeyboardButton(text=i18n.t("btn.import_notes_go"), callback_data="imp:notes:go"))
    b.row(InlineKeyboardButton(text=i18n.t("btn.cancel"), callback_data="imp:cancel"))
    return b.as_markup()


def merge_done_keyboard(exercise_id: int, merge_id: str) -> InlineKeyboardMarkup:
    """Под «Объединил»: сразу вернуть как было («Разъединить») или дальше
    в карточку оставшегося упражнения."""
    b = InlineKeyboardBuilder()
    b.row(InlineKeyboardButton(text=i18n.t("btn.unmerge"), callback_data=f"exm:unmerge:{merge_id}"))
    b.row(InlineKeyboardButton(text=i18n.t("btn.open_exercise"), callback_data=f"exm:ex:{exercise_id}"))
    return b.as_markup()


def csv_column_options_keyboard(headers: list[str], prefix: str, allow_skip: bool = False) -> InlineKeyboardMarkup:
    b = InlineKeyboardBuilder()
    for idx, header in enumerate(headers):
        b.button(text=header, callback_data=f"{prefix}:{idx}")
    if allow_skip:
        b.button(text=i18n.t("btn.no_such_column"), callback_data=f"{prefix}:skip")
    b.adjust(1)
    # Without these, a mistapped column can't be undone and the only way out of
    # the import is /start.
    b.row(
        InlineKeyboardButton(text=i18n.t("btn.back"), callback_data="imp:mapback"),
        InlineKeyboardButton(text=i18n.t("btn.cancel"), callback_data="imp:cancel"),
    )
    return b.as_markup()
