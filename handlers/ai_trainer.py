"""AI-тренер: чат с моделью (OpenAI Luna), у которой есть доступ к данным текущего пользователя."""

import asyncio
import base64
import datetime as dt
import logging
import secrets
import time
from contextlib import suppress
from html import escape
from types import SimpleNamespace
from typing import Any, Callable, Optional, Sequence

from aiogram import F, Router
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest, TelegramRetryAfter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.storage.base import StorageKey
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message, ReactionTypeEmoji
from aiogram.utils.keyboard import InlineKeyboardBuilder

import activity_log
import ai_chat_log
import ai_limits
import ai_program_actions
import ai_setup_flow
import ai_trainer
import busy_lock
import coach_program_ai
import config
import db
import exercise_mentions
import formatting
import i18n
import keyboards
import program_mentions
import progress_ui
import running_texts
import shutdown_drain
import timeutil
import ui
import video_analysis
from ai_undo import apply as _apply_undo
from fsm import AITrainerFlow
from state_scaffold import AI_STATE_KEYS

router = Router(name="ai_trainer")

logger = logging.getLogger(__name__)

# PEP 562 (см. formatting.py — тот же приём): экранные тексты этого файла
# читаются извне и как простые атрибуты модуля (тесты, handlers/persistent_menu.py
# — `from handlers.ai_trainer import INTRO_TEXT, RESUME_TEXT, ...`), а само
# значение зависит от текущего языка (i18n.get_lang()), который на момент
# импорта процесса ещё не выставлен ни для кого конкретно. Обычная модульная
# константа посчитала бы текст один раз при импорте и дальше не меняла бы —
# ровно то же самое соображение, что у formatting.E1RM_HINT.
#
# Оговорка (см. отчёт по задаче): модуль __getattr__ помогает ровно там, где
# читатель обращается к АТРИБУТУ модуля в момент использования (`ai_trainer.X`,
# либо `from ... import X` внутри функции, исполняющейся заново на каждый
# вызов). handlers/persistent_menu.py делает `from handlers.ai_trainer import
# INTRO_TEXT, RESUME_TEXT` на ВЕРХНЕМ уровне файла — это выполняется ровно один
# раз, при первом импорте модуля (старт процесса, до того как язык
# какого-либо конкретного пользователя вообще известен), и связывает имя с
# результатом __getattr__ НАВСЕГДА по значению. Починить это можно только
# правкой самого persistent_menu.py (заменить на обращение `ai_trainer.INTRO_TEXT`
# в момент использования) — а её нам делать нельзя. Поэтому единственный вход
# в AI-тренера через нижнюю клавиатуру («AI-тренер»/persistent_ai_button)
# продолжает показывать текст на языке по умолчанию (ru); интро и резюме через
# инлайн-кнопку (menu:ai) — на языке пользователя, как и полагается.
# Значения — ИМЕНА функций (строки), а не сами функции: эти функции определены
# ниже по файлу, и словарь с прямыми ссылками на них не собрался бы здесь (на
# момент выполнения этой строки их ещё не существует). Строка же разрешается
# в globals() только В МОМЕНТ вызова __getattr__ — когда модуль уже полностью
# загружен и все функции точно на месте.
_MODULE_ATTR_NAMES: dict[str, str] = {
    "INTRO_TEXT": "_intro_text",
    "RESUME_TEXT": "_resume_text",
    "ACTIONS_HINT_TEXT": "_actions_hint_text",
    "PRESET_QUESTIONS": "_preset_questions",
    "DEFAULT_PHOTO_QUESTION": "_default_photo_question",
    "DEFAULT_VIDEO_QUESTION": "_default_video_question",
    "BUILD_PROGRAM_INTRO": "_build_program_intro",
    "BUILD_PROGRAM_SEED": "_build_program_seed",
    "BUILD_WORKOUT_INTRO": "_build_workout_intro",
    "BUILD_WORKOUT_SEED": "_build_workout_seed",
    "PROGRAM_PROGRESS_STAGES": "_program_progress_stages",
    "IMPORT_CTA_QUESTION": "_import_cta_question",
    "VIDEO_HINT_TEXT": "_video_hint_text",
    "_PROGRAM_GONE": "_program_gone_text",
    "_SAVE_FAILED_NEW": "_save_failed_new_text",
    "_SAVE_FAILED_REPLACE": "_save_failed_replace_text",
    "SETUP_GOAL_QUESTION": "_setup_goal_question",
    "SETUP_HINT_WITH_CHOICES": "_setup_hint_with_choices",
    "SETUP_HINT_TEXT_ONLY": "_setup_hint_text_only",
    "SETUP_ANSWERS_FRAME": "_setup_answers_frame",
    "SETUP_ENOUGH_FRAME": "_setup_enough_frame",
    "NEW_CHAT_TEXT": "_new_chat_text",
}


def __getattr__(name: str):
    func_name = _MODULE_ATTR_NAMES.get(name)
    if func_name is not None:
        return globals()[func_name]()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")

# Сколько последних реплик (вопрос+ответ = 2) держим в контексте диалога.
# Чётное число, чтобы история всегда начиналась с реплики пользователя.
HISTORY_LIMIT = 12

# Telegram обрезает сообщения на 4096 символах; режем с запасом.
TG_CHUNK = 4000

# С какого остатка начинаем показывать, сколько вопросов осталось на сегодня.
_QUOTA_WARN_AT = 3

# Потолок на одно фото в вопросе тренеру: телеграмовское фото и так пережато, а
# base64-раздутый мегабайтник в запросе к модели — это лишние входные токены.
MAX_IMAGE_BYTES = 10 * 1024 * 1024

# Сколько фото тренер смотрит за один вопрос — у бота (альбом) и у /v1/ai/ask
# (`image_data_urls`) одно число. Каждое фото — свои image-токены у модели.
MAX_PHOTOS_PER_QUESTION = 3

# Альбом Telegram приходит отдельными сообщениями с общим media_group_id,
# почти разом. Первое ждёт столько, собирая остальные, и задаёт один вопрос
# со всеми фото; остальные только докладываются в его список.
ALBUM_COLLECT_SECONDS = 1.0
_albums: dict[tuple[int, str], list[Message]] = {}

def _default_photo_question() -> str:
    """Вопрос по умолчанию, если пользователь прислал фото без подписи."""
    return i18n.t("ai.screen.default_photo_question")

# Черновик — превью, а не сообщение: показываем хвост генерации, чтобы длинный
# ответ не упирался в лимиты, а живая «печать» была видна.
#
# Окно намеренно большое: почти любой ответ тренера (3–10 коротких абзацев) целиком
# помещается в него и не едет вовсе — текст просто дописывается снизу. С
# прежней тысячей символов окно начинало ползти уже на середине среднего
# ответа, и дальше весь пузырь ехал вверх до самого конца генерации. Ползёт
# теперь только по-настоящему длинный разбор, и то в самом конце.
MAX_DRAFT_CHARS = 2400

# Потолок Telegram на текст черновика — «после разбора entities», то есть
# считается видимый текст, а не наша HTML-разметка (см. _draft_html: таблица,
# разложенная в строки, видимый текст удлиняет, и упереться в лимит реально).
DRAFT_TEXT_LIMIT = 4096

# Минимальная пауза между двумя перерисовками черновика — см.
# config.AI_DRAFT_INTERVAL_SECONDS: это про глаза, а не про лимиты Telegram.
DRAFT_MIN_INTERVAL = config.AI_DRAFT_INTERVAL_SECONDS

# Дольше этого ждать флудвейт бессмысленно — ответ придёт раньше черновика.
MAX_DRAFT_RETRY_WAIT = 5.0

# Сколько текста должно накопиться, прежде чем черновик вообще покажется.
# Модель успевает выдать вступительную фразу за секунду, а потом уходит думать
# и ходить по инструментам на десятки секунд — и всё это время на экране висел
# один застывший огрызок вместо живого «думаю…». Выглядело как зависший бот, а
# не как работа. Ждём абзаца: до него честнее показывать анимированный
# placeholder, а текст пускать уже потоком.
DRAFT_MIN_CHARS = 280

# Лимит на размер голосового (Telegram сам не режет сильнее, но перестрахуемся).
MAX_VOICE_BYTES = 20 * 1024 * 1024

# Длиннее — явно не короткий вопрос, дороже распознавать и дольше ждать ответ.
MAX_VOICE_SECONDS = config.MAX_VOICE_SECONDS

def _intro_text() -> str:
    return i18n.t("ai.screen.intro")


async def intro_text_for(user_id: int) -> str:
    """Интро тренера под дневник: пустому — что тренер умеет без истории
    (собрать программу по цели, ответить на любой вопрос), с историей — что
    отвечает по его цифрам. «Вижу историю твоих тренировок» человеку без единой
    тренировки — обещание про данные, которых нет (TONE_OF_VOICE)."""
    if await db.count_workouts(user_id) == 0:
        return i18n.t("ai.screen.intro_empty")
    return _intro_text()


# Готовые вопросы на стартовом экране: раньше интро перечисляло примеры текстом,
# и их приходилось перепечатывать руками — тап по кнопке задаёт вопрос сразу.
# Ключ едет в callback_data (ai:preset:<key>), поэтому короткий и стабильный:
# кнопка из старого интро, повисшего в чате, должна находить вопрос и после
# рестарта/релиза. Показываются только на свежем интро (см. menu_ai): в идущем
# разговоре стартовые вопросы читались бы как потеря контекста.
#
# Функция, а не модульный словарь: тексты зависят от языка (см. i18n.get_lang()),
# а модульная константа посчитала бы их один раз при импорте процесса и дальше
# не меняла бы — тот же приём, что и у остальных экранных текстов файла (см.
# module __getattr__ выше).
def _preset_questions() -> dict[str, tuple[str, str]]:
    return {
        "progress": (
            i18n.t("ai.screen.preset.progress.label"),
            i18n.t("ai.screen.preset.progress.question"),
        ),
        "weak": (
            i18n.t("ai.screen.preset.weak.label"),
            i18n.t("ai.screen.preset.weak.question"),
        ),
        "protein": (
            i18n.t("ai.screen.preset.protein.label"),
            i18n.t("ai.screen.preset.protein.question"),
        ),
    }


async def intro_presets(user_id: int) -> list[tuple[str, str]]:
    """Кнопки готовых вопросов для интро.

    «Составь мне программу» и «Разбери видео подхода» — не вопросы, а сценарии
    (ai:buildprog / ai:videohint), поэтому живут не в PRESET_QUESTIONS, а имеют
    свои обработчики.

    Про видео кнопка показывается всегда: разбор видео — единственная
    возможность бота, о которой невозможно догадаться самому (в чат не
    написано «пришли ролик»), и про неё стоит напоминать при каждом заходе, а
    не только новичку — дневная квота всё равно ограничивает сами разборы
    (см. ai_limits.KIND_VIDEO), кнопка её не обходит.

    Скрыта она только когда разбор не подключён: обещать кнопкой то, что
    ответит «пока не подключил», — худший вид рекламы.

    «Как мой прогресс?» и «Найди мои слабые места» отвечают на историю
    тренировок — без единой тренировки тренеру разбирать нечего, а кнопка
    без данных за спиной обещает то, что тут же обернётся отговоркой вместо
    ответа.
    """
    has_workouts = await db.count_workouts(user_id) > 0
    rows = [
        (label, f"ai:preset:{key}")
        for key, (label, _) in _preset_questions().items()
        if has_workouts or key not in ("progress", "weak")
    ]
    rows.append((i18n.t("ai.screen.preset.build_program.label"), "ai:buildprog"))
    if config.video_analysis_available():
        rows.append((i18n.t("ai.screen.preset.video_hint.label"), "ai:videohint"))
    return rows

# Как часто интро показывает, что тренер про человека помнит.
#
# Профиль он пишет сам и без спроса (см. ai_trainer._save_athlete_profile):
# кнопок подтверждения там нет нарочно — они вставали рядом с «🗂 Забрать» и
# отодвигали главное действие. Взамен память показывается вслух: неверная
# строчка живёт максимум до следующего захода, а не годами. Неделя — потому что
# профиль меняется медленно, а на каждом заходе это читалось бы как шум.
MEMORY_REMINDER_DAYS = 7


async def _memory_reminder(user_id: int) -> str:
    """Хвост к интро: что записано в профиле и как это поправить.

    Пусто, если тренер про человека ещё ничего не знает (хвалиться нечем) или
    если напоминание уже показывали на этой неделе.

    Дата последнего показа лежит в базе, а не в FSM: /start чистит состояние
    целиком, кроме трёх AI-ключей (см. state_scaffold.AI_STATE_KEYS), — с
    отметкой в FSM напоминание вылезало бы на каждый тап «🏠 Меню» и обратно.
    """
    # Локальный импорт: экран профиля и этот хвост показывают одно и то же, но
    # тянуть друг друга на уровне модуля двум обработчикам незачем.
    from handlers import settings

    user = await db.get_user(user_id)
    if user is None:
        return ""
    known = [
        f"{label.lower()} — {escape(str(value))}"
        for label, value in settings.profile_rows(user)
        if value
    ]
    if not known:
        return ""
    today = timeutil.user_today(user)
    last = user["profile_shown_on"]
    if last:
        try:
            if (today - dt.date.fromisoformat(str(last))).days < MEMORY_REMINDER_DAYS:
                return ""
        except ValueError:
            pass
    await db.update_user(user_id, profile_shown_on=today.isoformat())
    return i18n.t("ai.screen.memory_reminder", known="; ".join(known))


# Одноразовый хвост к ПЕРВОМУ завершённому ответу тренера: кроме вопросов он
# умеет и действия с данными — записать вес, завести упражнение, посчитать еду.
# Один раз за всю жизнь аккаунта (db.claim_ai_actions_hint) и за $0: чистая
# статика, ни одного вызова модели. Дальше про это нарочно молчим: занос
# данных через модель стоит $0.015–0.05 против $0 через дневник и ест квоту
# вопросов, так что подсказка — для тех, кто сам предпочитает разговорный
# ввод, а не воронка в него. Хвост к уже отправляемому ответу, а не отдельное
# сообщение — тот же приём, что у _memory_reminder, только одноразовый. После
# первого ответа, а не на интро: интро и так несёт напоминание памяти и кнопки
# готовых вопросов, а «просто скажи» читается лучше, когда человек уже увидел,
# что тренер отвечает по его данным, — и не показывается тем, кто до первого
# вопроса так и не дошёл.
def _actions_hint_text() -> str:
    return i18n.t("ai.screen.actions_hint")


# Shown instead of the full intro when returning to a conversation that's already
# going — repeating the whole "привет, вот что я умею" would read as if the
# trainer had forgotten the last few messages.
def _resume_text() -> str:
    return i18n.t("ai.screen.resume")

# Пользователи, чей вопрос сейчас обрабатывается — защита от параллельных запросов.
_busy: set[int] = set()

# Крутятся в placeholder-сообщении, пока модель думает — вместо голого "печатает..."
# на несколько секунд/десятков секунд (особенно с tool-calls и веб-поиском под капотом).
# Сами пулы фраз и подбор темы по вопросу — в running_texts.py: там же объяснено,
# почему это важно (первая фраза видна ещё до единого tool-call).

# Интервал ротации placeholder-текста, секунды. Само число переехало в
# running_texts.py, к пулам фраз: его же отдаёт приложению `GET /v1/ai/thinking`,
# а REST-слою нельзя импортировать этот модуль (за ним приедет aiogram). Здесь
# остаётся привычное имя, чтобы не переписывать вызовы ниже.
RUNNING_INTERVAL = running_texts.RUNNING_INTERVAL


class _RunningDisplay:
    """Крутит placeholder, пока модель думает. Реальные статусы от ai_trainer.ask
    (веб-поиск, конкретный tool-call — см. StatusCallback) идут через set_status и
    показывают, что происходит на самом деле; в паузах между ними (или если модель
    отвечает без единого tool-call) cycle_idle крутит случайные фразы-заполнители из
    пула, выбранного под тему вопроса (см. running_texts.pool_for), чтобы сообщение
    не выглядело зависшим и не съезжало с темы. Сам ответ приходит одним куском в
    конце (см. _handle_question) — без построчной печати вживую."""

    def __init__(self, placeholder: Message, initial_text: str, pool: list[str]) -> None:
        self._placeholder = placeholder
        self._last_text = initial_text
        self._pool = pool
        self._lock = asyncio.Lock()

    async def set_status(self, text: str) -> None:
        async with self._lock:
            if text == self._last_text:
                return
            self._last_text = text
            with suppress(TelegramBadRequest):
                await self._placeholder.edit_text(text)

    async def cycle_idle(self) -> None:
        while True:
            await asyncio.sleep(RUNNING_INTERVAL)
            async with self._lock:
                self._last_text = running_texts.pick_different(self._pool, self._last_text)
                with suppress(TelegramBadRequest):
                    await self._placeholder.edit_text(self._last_text)


def _draft_tail(text: str, limit: int = MAX_DRAFT_CHARS) -> str:
    """Хвост ответа для черновика, прижатый к началу строки.

    Резать хвост ровно по счётчику символов (`text[-1000:]`) — и есть та самая
    дёрганость: каждая новая пачка букв сдвигает окно на столько же слева, весь
    видимый текст уезжает влево на каждом обновлении, и клиенту нечего
    анимировать — он перерисовывает пузырь целиком. Да ещё и начинается всё с
    середины слова.

    С привязкой к строке начало окна стоит на месте, пока эта строка из него не
    выпадет: между сдвигами текст только дописывается снизу — ровно то, что
    клиент умеет анимировать плавно, — а дёргается раз в строку, а не раз в
    пачку букв. Если строк в окне нет вовсе (сплошной абзац), отступаем к
    границе слова: это хотя бы не полслова.
    """
    if len(text) <= limit:
        return text
    window = text[-limit:]
    newline = window.find("\n")
    if newline != -1:
        return window[newline + 1 :]
    space = window.find(" ")
    return window[space + 1 :] if space != -1 else window


def _draft_html(text: str) -> str:
    """Готовый текст черновика: хвост, разобранная разметка, длина в пределах
    лимита Telegram.

    Резать приходится ДО разбора разметки (иначе в куске окажется незакрытый
    тег), а лимит считается ПОСЛЕ — и одно в другое не переводится: таблица,
    разложенная в строки, видимый текст заметно удлиняет. Поэтому не считаем, а
    проверяем и ужимаем окно, пока не влезет. Обычно цикл не проходит и одной
    итерации; упереться в пол он может только на чём-то совсем неожиданном, но
    и тогда лучше короткий черновик, чем ошибка, которая выключит стриминг до
    конца ответа.
    """
    limit = MAX_DRAFT_CHARS
    while True:
        html = formatting.ai_markdown_to_html(_draft_tail(text, limit), partial=True)
        if formatting.telegram_length(html) <= DRAFT_TEXT_LIMIT or limit <= 400:
            return html
        limit //= 2


class _DraftStreamer:
    """Печатает ответ тренера в пузыре-черновике, пока модель его генерирует.

    Стриминг у бота уже был и был выпилен: он строился на редактировании
    сообщения, а это лимиты на частоту правок и мигающий сырой markdown, из
    которого текст «пересобирался» на глазах. sendMessageDraft — нативный
    механизм ровно под это: черновик живёт вне ленты сообщений, анимируется
    клиентом и не оставляет следа, а готовый ответ приходит одним обычным
    сообщением, как и раньше.

    Метод появился в Bot API 9.3, поэтому отсутствие метода на сервере просто
    выключает стриминг до конца ответа — на старых клиентах и серверах всё
    работает как прежде, только без анимации.

    Отправка живёт в отдельной задаче, а `push` только запоминает последний
    текст и мгновенно возвращает управление. Раньше `push` слал черновик прямо
    из цикла чтения стрима модели: один медленный (или флудвейтнутый) запрос в
    Telegram останавливал вычитывание дельт, они копились в сокете — черновик
    замирал на полуслове, а потом весь ответ «пробегал» разом. Теперь сеть
    Telegram и чтение стрима не ждут друг друга: подтормаживает отправка —
    просто пропускаем промежуточные состояния и показываем самое свежее.
    """

    def __init__(self, message: Message, on_start: Optional[Callable] = None) -> None:
        self._message = message
        # Идентификатор черновика произвольный, но постоянный в пределах ответа:
        # им же черновик потом гасится пустым текстом.
        self._draft_id = message.message_id
        self._enabled = True
        self._started = False
        # Вызывается ровно один раз, когда черновик реально появился на экране —
        # чтобы вызывающая сторона убрала "думаю..." placeholder: два индикатора
        # ожидания разом (статичный текст сообщением выше и печатающийся черновик
        # снизу) читаются как баг, а не как прогресс.
        self._on_start = on_start
        # Последний непоказанный текст: писатель всегда берёт свежайший, а не
        # очередь — промежуточные состояния черновика никому не нужны.
        self._pending: Optional[str] = None
        self._wake = asyncio.Event()
        self._writer: Optional[asyncio.Task] = None

    async def push(self, text: str) -> None:
        """Отдать черновику новый текст. Не ждёт сети — только будит писателя."""
        if not self._enabled or not text:
            return
        # Пока текста меньше абзаца, черновик не показываем вовсе (см.
        # DRAFT_MIN_CHARS): один застывший огрызок читается как поломка. Порог
        # только на ПЕРВЫЙ показ — дальше поток идёт как шёл.
        if not self._started and len(text) < DRAFT_MIN_CHARS:
            return
        # Копим сырой текст целиком: во что именно он превратится на экране,
        # решает _draft_html уже в момент отправки — промежуточные состояния
        # всё равно выбрасываются, и обрезать их незачем.
        self._pending = text
        if self._writer is None:
            self._writer = asyncio.create_task(self._run())
        self._wake.set()

    async def _run(self) -> None:
        while True:
            await self._wake.wait()
            self._wake.clear()
            text, self._pending = self._pending, None
            if text is None:
                continue
            if not await self._send(text):
                self._enabled = False
                self._pending = None
                return
            if not self._started:
                self._started = True
                if self._on_start:
                    await self._on_start()
            # Пауза между черновиками: Telegram не любит частых правок, а
            # человек всё равно не читает быстрее.
            await asyncio.sleep(DRAFT_MIN_INTERVAL)

    async def _send(self, text: str) -> bool:
        """True — черновик ушёл (или стоит попробовать ещё раз), False — сдаёмся."""
        try:
            await self._message.bot.send_message_draft(
                chat_id=self._message.chat.id,
                draft_id=self._draft_id,
                # Модель печатает markdown, а черновик — обычное сообщение:
                # без разбора разметки в пузыре мигали сырые «**» ровно там,
                # где тренер называет упражнение, то есть в каждой второй
                # строке.
                text=_draft_html(text) if text else text,
                parse_mode="HTML",
            )
            return True
        except TelegramRetryAfter as e:
            # Слишком часто — это не «сервер не умеет», а «подожди»: раньше
            # флудвейт насовсем гасил черновик, и он замирал до самого ответа.
            await asyncio.sleep(min(e.retry_after, MAX_DRAFT_RETRY_WAIT))
            self._pending = text
            self._wake.set()
            return True
        except (TelegramBadRequest, TelegramAPIError):
            # Не тот сервер/клиент, что угодно — молча живём дальше без
            # черновика: ответ всё равно придёт целиком.
            return False

    async def close(self) -> None:
        """Погасить черновик, чтобы он не остался висеть рядом с ответом."""
        if self._writer is not None:
            self._writer.cancel()
            with suppress(asyncio.CancelledError):
                await self._writer
            self._writer = None
        self._enabled = False
        if not self._started:
            return
        with suppress(TelegramBadRequest, TelegramAPIError):
            await self._message.bot.send_message_draft(
                chat_id=self._message.chat.id, draft_id=self._draft_id, text=""
            )


async def ai_keyboard(
    user_id: int,
    answer: Optional[str] = None,
    program_name: Optional[str] = None,
    draft_id: Optional[str] = None,
    actions: Sequence[dict] = (),
    presets: Sequence[tuple[str, str]] = (),
    new_chat: bool = False,
    client: Optional[dict] = None,
) -> InlineKeyboardMarkup:
    """AI-trainer reply keyboard: 'К тренировке' instead of 'Меню' while a workout is active.

    `client` — режим «программа атлету» (ai_client в FSM): упоминаний нет
    (своих упражнений и программ тренера в ответе про атлета не ищем), а
    вместо «Нового разговора» — выход в свой чат.

    `answer` — текст ответа тренера, если он есть: упомянутые в нём упражнения
    пользователя становятся кнопками-ссылками на свои карточки.

    `program_name` / `draft_id` — название и id черновика программы, которую
    тренер собрал этим ответом (см. ai_trainer.propose_program и 5.2): вместе
    дают кнопку с превью, а id в её callback_data — то, чем ai_program_view
    отличает актуальный черновик от более старого, показанного под прошлым
    ответом (см. _program_draft).

    `actions` — то, что тренер предложил сделать, но не сделал (удалить
    программу, объединить две, поделиться, заархивировать упражнение — см.
    ai_trainer.ActionCallback): каждое становится кнопкой над списком.
    """
    active = await db.get_active_workout(user_id)
    if client:
        answer = None
    mentioned = await exercise_mentions.find_in_text(
        user_id, answer, limit=exercise_mentions.MAX_MENTIONS_TOTAL
    )
    # Кроме упражнения, которое действие тут же предлагает заархивировать.
    # Иначе под ответом вставали две кнопки подряд с одним и тем же именем —
    # «🗄 В архив: Тестовое упражнение» и «📌 Тестовое упражнение», — и
    # разница между ними («одна архивирует, другая просто открывает карточку»)
    # неочевидна ни разу. Та же логика, что ниже у программ.
    #
    # Откаты (create/rename/move — is_undo) сюда не попадают: «↩️ Убрать
    # «X»» и «📌 X» — это не дубли одного и того же, а отмена и просмотр,
    # и сразу после создания упражнения обе кнопки нужны одновременно.
    if actions:
        acted_on = {a["label"] for a in actions if not a.get("is_undo")}
        mentioned = [
            ex for ex in mentioned
            if not any(ex["display_name"] in label for label in acted_on)
        ]
    # Программы, названные в ответе, — ссылками на них же. Лимит общий с
    # упражнениями: под ответом место одно и то же.
    programs = await program_mentions.find_in_text(user_id, answer)
    # Кроме той, которую этот же ответ предлагает забрать. Иначе под ответом
    # вставали две кнопки подряд с одним и тем же названием — «🗂 Забрать:
    # Верх/низ масса 2x» и «🗂 Верх/низ масса 2x», — и понять, чем они
    # отличаются, было невозможно: вторая вела в старую одноимённую программу,
    # сохранённую в прошлый раз.
    if program_name:
        programs = [p for p in programs if p["display_name"] != program_name]
    return keyboards.ai_trainer_keyboard(
        has_active_workout=bool(active),
        exercises=mentioned,
        programs=programs,
        program_name=program_name,
        draft_id=draft_id,
        actions=actions,
        presets=presets,
        new_chat=new_chat and not client,
        client_exit=i18n.t("coach.ai_chat.exit_btn") if client else None,
    )


@router.callback_query(F.data == "menu:ai")
async def menu_ai(callback: CallbackQuery, state: FSMContext):
    if not ai_trainer.is_configured():
        await callback.answer(
            i18n.t("ai.screen.not_configured"),
            show_alert=True,
        )
        return
    await state.set_state(AITrainerFlow.chatting)
    # The conversation is deliberately NOT cleared here: stepping out to look at
    # a workout and coming back used to reset the trainer to its intro with no
    # memory of what was just discussed.
    data = await state.get_data()
    fresh = not data.get("ai_history")
    client = data.get("ai_client")
    if client:
        # Режим «программа атлету» пережил выход в меню: возвращаемся в него
        # же, с пометкой, чей дневник читаем, и выходом в свой чат. Готовых
        # вопросов «о себе» тут нет — они спросили бы про атлета.
        text = f"{_resume_text()}\n\n{_client_banner(client)}"
        keyboard = await ai_keyboard(callback.from_user.id, client=client)
        await ui.safe_edit(callback, text, reply_markup=keyboard, parse_mode="HTML")
        await callback.answer()
        return
    text = await intro_text_for(callback.from_user.id) if fresh else _resume_text()
    # И на интро, и на возврате в разговор. Только на свежем нельзя: ai_history
    # переживает и выход в меню, и перезапуск бота, так что свежее интро человек
    # видит ровно один раз в жизни — а напоминание нужно как раз тем, кто
    # тренером пользуется. Это отдельный экран входа, а не вклинивание в ответ,
    # так что «потери контекста» тут не возникает.
    text += await _memory_reminder(callback.from_user.id)
    # Готовые вопросы — на любом заходе через меню, свежем или нет: это
    # отдельный экран входа, а не вклинивание в ответ посреди разговора, так
    # что «тренер забыл, о чём речь» тут не читается — человек сам вернулся на
    # этот экран, а не получил его посреди чужого ответа.
    keyboard = await ai_keyboard(
        callback.from_user.id,
        presets=await intro_presets(callback.from_user.id),
        new_chat=not fresh,
    )
    await ui.safe_edit(callback, text, reply_markup=keyboard, parse_mode="HTML")
    await callback.answer()


# Всё, что FSM держит про текущий разговор с тренером: переписка для модели,
# черновик программы, опросник, кнопки откатов/писем/архивации под прошлыми
# ответами. «Новый разговор» стирает ровно это — то же, что в приложении
# делает DELETE /v1/ai/history (api_v1_ai.delete_history): черновик, опросник
# и откаты разговору не переживают. Постоянный дневник переписки
# (db.ai_chat_messages) не трогаем: он отдельный, и тренер может поднять
# прошлое оттуда инструментом get_full_chat_history, если его спросят.
_CONVERSATION_STATE_KEYS = AI_STATE_KEYS + (
    "ai_actions",
    "ai_undo", "ai_undo_seq",
    "ai_feedback", "ai_feedback_seq",
    "ai_archive", "ai_archive_seq",
)


def _new_chat_text() -> str:
    return i18n.t("ai.screen.new_chat")


# Режим «программа атлету» (coach_program_ai): ai_client — кому собираем,
# ai_own_stash — свой разговор тренера, отложенный на время режима байт-в-байт
# (переписка для модели, черновик, опросник, кнопки). Вход и выход меняют
# местами только эти ключи: своя история не переписывается, её префикс в кэше
# модели доживает до возвращения.
_CLIENT_MODE_KEYS = ("ai_client", "ai_own_stash")
_OWN_CONVERSATION_KEYS = tuple(k for k in _CONVERSATION_STATE_KEYS if k not in _CLIENT_MODE_KEYS)


def _client_banner(client: dict) -> str:
    """Пометка под каждым ответом режима: для кого собираем программу."""
    return i18n.t("coach.ai_chat.banner", name=escape(client["name"]))


async def start_client_program(callback: CallbackQuery, state: FSMContext, client_id: int, name: str) -> None:
    """«🤖 Составить с AI-тренером» в «Назначить программу» у тренера: тот же
    сценарий, что «Составить программу» у атлета, только про его атлета.
    Связку и согласие атлета вызывающий уже проверил (coach_program_ai.open_chat);
    _handle_question проверит их ещё раз на каждом ходе.

    Свой разговор тренера уезжает в ai_own_stash только после всех проверок
    _start_ai_scenario (лимит, бронь): отказ не должен оставлять его в режиме.
    Уже шла программа другому атлету — её разговор просто выбрасываем, заначка
    своего остаётся прежней."""

    async def enter() -> None:
        data = await state.get_data()
        if data.get("ai_client"):
            stash = data.get("ai_own_stash") or {}
        else:
            stash = {key: data.get(key) for key in _OWN_CONVERSATION_KEYS}
        await state.update_data(
            **{key: None for key in _OWN_CONVERSATION_KEYS},
            ai_own_stash=stash,
            ai_client={"client_id": client_id, "name": name},
        )

    await _start_ai_scenario(
        callback, state, i18n.t("coach.ai_chat.intro", name=escape(name)),
        coach_program_ai.seed(name), scenario="program", on_claimed=enter,
        goal=coach_program_ai.shown_seed(name),
    )


@router.callback_query(F.data == "ai:client:exit")
async def ai_client_exit(callback: CallbackQuery, state: FSMContext):
    """«↩️ Выйти в свой чат»: свой разговор тренера возвращается из заначки как
    был, разговор про атлета выбрасывается. Новым сообщением, а не правкой:
    кнопка стоит под ответом про программу, и стирать его незачем."""
    user_id = callback.from_user.id
    if user_id in _busy:
        await callback.answer(i18n.t("ai.screen.busy"), show_alert=True)
        return
    data = await state.get_data()
    await state.set_state(AITrainerFlow.chatting)
    if data.get("ai_client"):
        stash = data.get("ai_own_stash") or {}
        await state.update_data(
            **{key: stash.get(key) for key in _OWN_CONVERSATION_KEYS},
            ai_client=None, ai_own_stash=None,
        )
        data = await state.get_data()
    keyboard = await ai_keyboard(
        user_id, presets=await intro_presets(user_id), new_chat=bool(data.get("ai_history")),
    )
    await callback.message.answer(i18n.t("coach.ai_chat.exited"), reply_markup=keyboard, parse_mode="HTML")
    await callback.answer()


@router.callback_query(F.data == "ai:newchat")
async def ai_new_chat(callback: CallbackQuery, state: FSMContext):
    """«🆕 Новый разговор»: контекст для модели обнуляется, модель не зовётся.

    Пока тренер отвечает на прошлый вопрос, сброс не делаем: _handle_question
    в конце записал бы ai_history поверх уже пустой, и «новый» разговор
    молча продолжил бы старый.
    """
    user_id = callback.from_user.id
    if user_id in _busy:
        await callback.answer(i18n.t("ai.screen.busy"), show_alert=True)
        return
    await state.set_state(AITrainerFlow.chatting)
    await state.update_data(**{key: None for key in _CONVERSATION_STATE_KEYS})
    keyboard = await ai_keyboard(user_id, presets=await intro_presets(user_id))
    await ui.safe_edit(callback, _new_chat_text(), reply_markup=keyboard, parse_mode="HTML")
    await callback.answer()


@router.callback_query(F.data == "ai:menu")
async def ai_to_menu(callback: CallbackQuery, state: FSMContext):
    """Keeps the AI-тренер's last reply in the chat instead of deleting it —
    unlike other "back to menu" buttons, this one sits on a real conversation."""
    from handlers.workout import _show_main_menu
    await _show_main_menu(callback, state, delete_current=False)
    await callback.answer()


# Про «вопросы бесплатные, дневной лимит они не едят» тут было сказано зря:
# человек, который просто хочет программу, до этой фразы про лимит не думал
# вовсе — а прочитав, начинал. Опросник и правда не тратит лимит (между
# шагами модель не вызывается), но говорить об этом на входе значит
# напоминать о счётчике там, где его никто не считал.
def _build_program_intro() -> str:
    return i18n.t("ai.screen.build_program_intro")


# Уходит тренеру от лица пользователя, чтобы не заставлять его печатать этот же
# запрос вручную (см. ai_build_program). Про вопросы сказано явно: системный
# промпт разрешает тренеру собрать программу сразу на дефолтах, если человек
# отмахивается, а вся суть этой кнопки — наоборот, провести через уточнения.
def _build_program_seed() -> str:
    return i18n.t("ai.screen.build_program_seed")

# Чек-лист для progress_ui.run_progress на самом долгом вызове сценария
# «Составить программу» — том, что уходит СРАЗУ после ответов на опросник (см.
# _finish_setup) и реально дёргает propose_program: опросник сам по себе не
# трогает модель и идёт мгновенно (see test_ai_setup_questions.py), а вот этот
# ход может пройти по истории тренировок, каталогу упражнений и прогрессии —
# десятки секунд. Тексты без канцелярита и от первого лица — как и весь
# TONE_OF_VOICE.md; многоточие на активном этапе дорисовывает сам render().
#
# Этапов семь, а не четыре, и все — в настоящем времени. Четыре галочки при
# прежней скорости кривой проставлялись за первые шесть секунд, после чего
# экран замирал на «Проверяю всё в последний раз — 93%» на полминуты: движение
# кончалось ровно тогда, когда ждать оставалось дольше всего. Чем мельче шаг,
# тем ровнее идёт чек-лист — а темп задаёт progress_ui.GROWTH_TAU, там же
# посчитано, на какой секунде встаёт каждая галочка.
def _program_progress_stages() -> list[str]:
    return [
        i18n.t("ai.screen.program_stage.history"),
        i18n.t("ai.screen.program_stage.volume"),
        i18n.t("ai.screen.program_stage.split"),
        i18n.t("ai.screen.program_stage.exercises"),
        i18n.t("ai.screen.program_stage.days"),
        i18n.t("ai.screen.program_stage.sets_reps"),
        i18n.t("ai.screen.program_stage.final_check"),
    ]


def _build_workout_intro() -> str:
    return i18n.t("ai.screen.build_workout_intro")


# Отдельный сценарий, а не «программа из одного дня»: человек стоит в зале и
# хочет знать, что делать сегодня, а не заводить себе ещё одну программу
# навсегда. Отсюда три отличия от _build_program_seed() — прямое указание сходить
# за восстановлением (тренер про него не знал вовсе, пока не появился
# get_muscle_recovery), просьба ограничиться одним днём и явное «коротко»:
# уточнять инвентарь и цели на полразговора, когда человек уже разминается,
# — худшее, что тут можно сделать.
def _build_workout_seed() -> str:
    return i18n.t("ai.screen.build_workout_seed")


async def _start_ai_scenario(
    callback: CallbackQuery,
    state: FSMContext,
    intro: str,
    seed: str,
    keep_message: bool = False,
    scenario: Optional[str] = None,
    on_claimed: Optional[Callable[[], Any]] = None,
    new_conversation: bool = False,
    goal: Optional[str] = None,
) -> None:
    """Кнопка, которая сама начинает разговор с тренером за пользователя.

    `goal` — просьба словами человека (подпись кнопки), она встанет
    «Исходной задачей» в ответах на опросник. Без неё туда шёл служебный seed
    — инструкция модели, которую атлет не говорил (так же, как приложение
    шлёт `shown_question`, см. api_v1_ai._turn_response). None — сам seed:
    у готовых вопросов он и есть слова человека.

    `new_conversation` — начать с чистого листа, как «🆕 Новый разговор»
    (ai_new_chat): «Тренировка на сегодня» — отдельная просьба, и прошлый
    разговор ей только мешает (и стоит токенов). В режиме «программа атлету»
    не сбрасываем: там история — разговор про атлета.

    `on_claimed` — шаг, который делается только когда все проверки прошли и
    бронь взята (вход в режим «программа атлету», см. start_client_program).

    Общая половина «Составить программу» и «Тренировка на сегодня»: обе не
    просто открывают чат, а сразу задают тренеру нужный вопрос — иначе, чтобы
    получить план, надо было самому догадаться попросить об этом словами.

    `keep_message` — не съедать сообщение, на котором стояла кнопка. По
    умолчанию сценарий встаёт на его место: кнопка живёт на экране меню, а
    экран — расходник. Но та же кнопка стоит и под релизной рассылкой
    (announcements.py), а рассылка — не экран: человек тапнул «собрать
    программу», и анонс вместе со второй кнопкой, про разбор видео, исчезал из
    чата навсегда.

    Дневной лимит проверяется ДО подмены экрана: раньше бодрое «ОКЕЙ, СОБИРАЕМ»
    успевало встать на место меню, и уже под ним приезжал отказ — человек терял
    экран, с которого пришёл, ради обещания, которое бот тут же забирал назад.

    `scenario` едет в FSM вместе с опросником (см. _deliver_setup) и доживает
    до _finish_setup — там по нему решают, показывать ли анимированный
    progress_ui вместо голого «тренер думает» на самом долгом вызове сценария.
    None — как у «Тренировка на сегодня»: тот вызов сам по себе короче, а
    отдельный чек-лист под него ещё не расписан.
    """
    if not ai_trainer.is_configured():
        await callback.answer(
            i18n.t("ai.screen.not_configured"),
            show_alert=True,
        )
        return
    user_id = callback.from_user.id
    block = await ai_limits.check(user_id, ai_limits.KIND_QUESTION)
    if block is not None:
        logger.info("AI program builder blocked for user %s: %s", user_id, block.log)
        if block.preview:
            # Предупреждение своим — сообщением, а не алертом: в алерт кнопку
            # «Понятно» не положишь. Сам вопрос при этом всё равно уходит —
            # preview показывает, что увидел бы обычный атлет, а не отменяет
            # действие, которое его вызвало (раньше «Понятно» снимало лимит
            # только на будущее, а текущий запрос приходилось повторять).
            await ai_limits.reply(callback.message, block)
            await callback.answer()
        else:
            await callback.answer(
                f"{ai_limits.QUESTION_LIMIT_TEXT} {i18n.t('ai.screen.limit_grab_ready_program')}",
                show_alert=True,
            )
            return
    if not _try_claim_busy(user_id):
        await callback.answer(i18n.t("ai.screen.busy"), show_alert=True)
        return
    try:
        # Внутри try: тап по устаревшей кнопке Telegram отвергает с «query is
        # too old», и без этого finally не отработал бы — бронь протекла бы
        # навсегда, а каждое следующее сообщение пользователя отвечало бы
        # «ещё думаю» до конца жизни процесса (A5).
        with suppress(TelegramBadRequest):
            await callback.answer()
        await state.set_state(AITrainerFlow.chatting)
        if on_claimed is not None:
            await on_claimed()
        # Новая просьба — новый опросник: недоотвеченные вопросы прошлого
        # захода и его счётчик кругов (см. SETUP_MAX_ROUNDS) к ней отношения не
        # имеют, а доживший счётчик упёр бы её в потолок с первого вопроса.
        await state.update_data(ai_setup=None)
        if new_conversation and not (await state.get_data()).get("ai_client"):
            await state.update_data(**{key: None for key in _OWN_CONVERSATION_KEYS})
        # С клавиатурой, а не голым текстом: пока тренер думает, это единственный
        # экран на месте меню — а ответа может и не быть вовсе (сбой провайдера),
        # и без кнопок выход остался бы только через нижнее меню.
        client = (await state.get_data()).get("ai_client")
        screen = await ui.safe_edit(
            callback, intro, reply_markup=await ai_keyboard(user_id, client=client), parse_mode="HTML",
            delete=not keep_message,
        )
        await _handle_question(
            screen, state, seed, history_question=seed, user_id=user_id, scenario=scenario,
            setup_goal=goal,
        )
    finally:
        _busy.discard(user_id)


@router.callback_query(F.data == "ai:buildprog")
async def ai_build_program(callback: CallbackQuery, state: FSMContext):
    """«Составить с AI-тренером» в 🗂 Программы — многодневка на будущее.

    Кнопка из старого интро посреди режима «программа атлету» — просьба про
    атлета: в этом режиме инструменты читают его дневник."""
    client = (await state.get_data()).get("ai_client")
    if client:
        await _start_ai_scenario(
            callback, state, i18n.t("coach.ai_chat.intro", name=escape(client["name"])),
            coach_program_ai.seed(client["name"]), scenario="program",
            goal=coach_program_ai.shown_seed(client["name"]),
        )
        return
    await _start_ai_scenario(
        callback, state, _build_program_intro(), _build_program_seed(), scenario="program",
        goal=i18n.t("ai.screen.preset.build_program.label"),
    )


@router.callback_query(F.data == "ann:buildprog")
async def announcement_build_program(callback: CallbackQuery, state: FSMContext):
    """То же самое, но из релизной рассылки (announcements.py).

    Отдельный callback, а не флаг в существующем: под рассылкой кнопка обязана
    оставлять сообщение на месте, под экраном программ — обязана его заменять,
    и решает это не пользователь, а то, откуда кнопка приехала.
    """
    await _start_ai_scenario(
        callback, state, _build_program_intro(), _build_program_seed(), keep_message=True, scenario="program",
        goal=i18n.t("ai.screen.preset.build_program.label"),
    )


@router.callback_query(F.data == "ai:buildworkout")
async def ai_build_workout(callback: CallbackQuery, state: FSMContext):
    """«🤖 Собрать тренировку на сегодня» на экране начала тренировки.

    Не то же самое, что собрать программу: программа — это план на недели
    вперёд, который ещё надо сохранить, а тут человек уже в зале и ему нужно
    знать, что делать в ближайший час. Поэтому и сценарий другой (одна тренировка,
    с оглядкой на восстановление, минимум вопросов), и из превью такого
    однодневного черновика можно уйти сразу в тренировку, не сохраняя его
    себе программой — см. keyboards.ai_program_preview_keyboard.
    """
    await _start_ai_scenario(
        callback, state, _build_workout_intro(), _build_workout_seed(), new_conversation=True,
        goal=i18n.t("workout.btn_build_workout_today"),
    )


@router.callback_query(F.data.startswith("ai:preset:"))
async def ai_preset_question(callback: CallbackQuery, state: FSMContext):
    """Готовый вопрос со стартового экрана AI-тренера (см. PRESET_QUESTIONS).

    Тот же путь, что у «Составить программу»: интро цитирует вопрос, чтобы в
    чате осталось, о чём вообще спрашивали, — сам вопрос от лица пользователя
    в чат не попадает, и без цитаты ответ висел бы без контекста.
    """
    preset = _preset_questions().get(callback.data.split(":", 2)[2])
    if preset is None:
        # Кнопка из интро прошлой версии, где этот вопрос ещё существовал.
        await callback.answer(i18n.t("ai.screen.preset_gone"), show_alert=True)
        return
    _, question = preset
    intro = i18n.t("ai.screen.accepted_question", question=question)
    await _start_ai_scenario(callback, state, intro, question)


# Кнопка под AI-разбором истории сразу после импорта (см. handlers.csv_import.
# _attach_import_overview) — не в PRESET_QUESTIONS: та живёт только на интро,
# а эта — под конкретным сообщением с разбором, и на обычном интро дублировать
# её незачем.
def _import_cta_question() -> str:
    return i18n.t("ai.screen.import_cta_question")


@router.callback_query(F.data == "ai:import_cta")
async def ai_import_cta(callback: CallbackQuery, state: FSMContext):
    """Тот же путь, что у готовых вопросов интро (ai_preset_question) — превращает
    разбор истории после импорта из монолога в начало разговора: тап сразу
    входит в чат с тренером и задаёт вопрос про эту же историю, той же
    механикой (лимиты, busy-бронь, история диалога — всё как у обычного вопроса)."""
    question = _import_cta_question()
    intro = i18n.t("ai.screen.accepted_question", question=question)
    await _start_ai_scenario(callback, state, intro, question)


# Про гриф и колени тут было зря: половина роликов — это тяга блока, махи
# или подтягивания, и человек читал инструкцию, написанную будто только под
# становую. Ракурс важен всегда, а вот что именно на нём видно — зависит от
# упражнения, поэтому и говорим общими словами.
def _video_hint_text() -> str:
    return i18n.t("ai.screen.video_hint", seconds=config.MAX_VIDEO_SECONDS)


@router.callback_query(F.data == "ai:videohint")
async def ai_video_hint(callback: CallbackQuery, state: FSMContext):
    """Кнопка «Разбери видео подхода» — подсказка, а не вопрос к модели.

    Прислать ролик за человека нельзя, поэтому кнопка объясняет, как снять, и на
    этом заканчивается: ни одного вызова модели, ни рубля, ни списанной квоты.
    Заодно тут единственное место, где можно сказать про ракурс до съёмки, — на
    разборе «сними сбоку» человек читает уже потратив попытку.
    """
    if not config.video_analysis_available():
        await callback.answer(i18n.t("ai.screen.video_not_configured"), show_alert=True)
        return
    await state.set_state(AITrainerFlow.chatting)
    await callback.message.answer(
        _video_hint_text(),
        reply_markup=await ai_keyboard(callback.from_user.id),
        parse_mode="HTML",
    )
    await callback.answer()


@router.callback_query(F.data == "ai:resume_workout")
async def ai_resume_workout(callback: CallbackQuery, state: FSMContext):
    """'К тренировке' from the AI-trainer chat — unlike menu:resume_workout, keeps the
    AI conversation in the chat instead of deleting the message the button was on.
    """
    from handlers.workout import _enter_live

    active = await db.get_active_workout(callback.from_user.id)
    if not active:
        await callback.answer(i18n.t("workout.no_active_workout"), show_alert=True)
        return
    await callback.answer()
    await _enter_live(callback, state, active["id"], delete_message=False)


@router.callback_query(F.data.startswith("ai:excard:"))
async def ai_exercise_card(callback: CallbackQuery, state: FSMContext):
    """Карточка упражнения, упомянутого в ответе тренера.

    Шлём новым сообщением (а не правим текущее, как prog:card:), чтобы сам
    ответ с советом остался в чате — на него ещё смотреть, открыв карточку.
    """
    from handlers.exercises import send_exercise_card

    ex_id = int(callback.data.split(":")[2])
    # So the card's "⬅️ Назад" closes it (ai:closecard below) instead of
    # dropping into the exercises menu list — see show_exercise_groups, which
    # clears this once the user actually enters that menu on its own.
    await state.update_data(exm_from_ai=True)
    if not await send_exercise_card(callback.message, state, callback.from_user.id, ex_id):
        await callback.answer(i18n.t("workout.exercise_not_found"), show_alert=True)
        return
    await callback.answer()


@router.callback_query(F.data.startswith("ai:pgmmergeask:"))
async def ai_program_merge_confirm(callback: CallbackQuery, state: FSMContext):
    """«Точно объединить?» перед rt:pgmmerge.

    Ручной путь к объединению спрашивает это же (см. handlers/routines,
    rt_program_rename_entered), и пропускать вопрос только потому, что о слиянии
    попросили словами, нельзя: разобрать программы обратно UI не умеет.
    """
    _, _, source_s, target_s = callback.data.split(":")
    source = await db.get_program(int(source_s))
    target = await db.get_program(int(target_s))
    user_id = callback.from_user.id
    if (
        source is None or target is None
        or source["user_id"] != user_id or target["user_id"] != user_id
    ):
        await callback.answer(i18n.t("share.program_not_found"), show_alert=True)
        return
    days = await db.list_program_days_by_id(source["id"])
    await callback.message.answer(
        i18n.t(
            "ai.screen.merge_confirm",
            days=len(days),
            source=escape(source["name"]),
            target=escape(target["name"]),
        ),
        reply_markup=keyboards.yes_no_keyboard(
            yes_cb=f"rt:pgmmerge:{source['id']}:{target['id']}",
            no_cb="ai:menu",
            yes_text=i18n.t("ai.screen.merge_yes"), no_text=i18n.t("btn.cancel"),
        ),
        parse_mode="HTML",
    )
    await callback.answer()


@router.callback_query(F.data.startswith("ai:exarchask:"))
async def ai_exercise_archive_confirm(callback: CallbackQuery, state: FSMContext):
    """«Точно в архив?» — тот же вопрос, что и в ⚙️ Упражнения.

    Своя копия, а не exm:archiveask: тот живёт под StateFilter экрана
    упражнений, и из чата с тренером просто не сработал бы.
    """
    ex_id = int(callback.data.split(":")[2])
    ex = await db.get_exercise(ex_id)
    if ex is None or ex["user_id"] != callback.from_user.id or ex["is_template"]:
        await callback.answer(i18n.t("workout.exercise_not_found"), show_alert=True)
        return
    await callback.message.answer(
        i18n.t("ai.screen.archive_confirm", name=escape(ex["display_name"])),
        reply_markup=keyboards.yes_no_keyboard(
            yes_cb=f"ai:exarchyes:{ex_id}", no_cb="ai:menu",
            yes_text=i18n.t("ai.screen.archive_yes"), no_text=i18n.t("btn.cancel"),
        ),
        parse_mode="HTML",
    )
    await callback.answer()


@router.callback_query(F.data.startswith("ai:exarchyes:"))
async def ai_exercise_archive(callback: CallbackQuery, state: FSMContext):
    ex_id = int(callback.data.split(":")[2])
    ex = await db.get_exercise(ex_id)
    if ex is None or ex["user_id"] != callback.from_user.id or ex["is_template"]:
        await callback.answer(i18n.t("workout.exercise_not_found"), show_alert=True)
        return
    await db.archive_exercise(ex_id)
    await callback.answer(i18n.t("ai.screen.archived_short"))
    with suppress(TelegramBadRequest):
        await callback.message.edit_text(
            i18n.t("ai.screen.archived_single", name=escape(ex["display_name"])),
            reply_markup=await ai_keyboard(callback.from_user.id),
            parse_mode="HTML",
        )


@router.callback_query(F.data.startswith("ai:exarchaskmulti:"))
async def ai_exercise_archive_confirm_multi(callback: CallbackQuery, state: FSMContext):
    """«Точно всё в архив?» для пачки сразу (ai_trainer._archive_exercises).

    Имена перечисляются поимённо, а не только числом — массовое действие не
    должно прятать, что именно уйдёт в архив, за одной цифрой в кнопке.
    """
    key = callback.data.split(":", 2)[2]
    ids = ((await state.get_data()).get("ai_archive") or {}).get(key)
    if not ids:
        await callback.answer(i18n.t("ai.screen.list_stale"), show_alert=True)
        return
    exercises = [
        ex for ex in [await db.get_exercise(ex_id) for ex_id in ids]
        if ex is not None and ex["user_id"] == callback.from_user.id and not ex["is_template"]
    ]
    if not exercises:
        await callback.answer(i18n.t("ai.screen.exercises_not_found"), show_alert=True)
        return
    names = "\n".join(f"• {escape(ex['display_name'])}" for ex in exercises)
    await callback.message.answer(
        i18n.t("ai.screen.archive_confirm_multi", n=len(exercises), names=names),
        reply_markup=keyboards.yes_no_keyboard(
            yes_cb=f"ai:exarchyesmulti:{key}", no_cb="ai:menu",
            yes_text=i18n.t("ai.screen.archive_all_yes", n=len(exercises)), no_text=i18n.t("btn.cancel"),
        ),
        parse_mode="HTML",
    )
    await callback.answer()


@router.callback_query(F.data.startswith("ai:exarchyesmulti:"))
async def ai_exercise_archive_multi(callback: CallbackQuery, state: FSMContext):
    key = callback.data.split(":", 2)[2]
    ids = ((await state.get_data()).get("ai_archive") or {}).get(key) or []
    archived = []
    for ex_id in ids:
        ex = await db.get_exercise(ex_id)
        if ex is None or ex["user_id"] != callback.from_user.id or ex["is_template"]:
            continue
        if ex["is_archived"]:
            continue
        await db.archive_exercise(ex_id)
        archived.append(ex["display_name"])
    await callback.answer(
        i18n.t("ai.screen.archived_count", n=len(archived)) if archived
        else i18n.t("ai.screen.already_archived")
    )
    text = (
        i18n.t("ai.screen.archived_list_header") + "\n".join(f"• {escape(n)}" for n in archived)
        if archived else i18n.t("ai.screen.archived_list_all_already")
    )
    with suppress(TelegramBadRequest):
        await callback.message.edit_text(
            text,
            reply_markup=await ai_keyboard(callback.from_user.id),
            parse_mode="HTML",
        )


@router.callback_query(F.data.startswith("ai:tpladd:"))
async def ai_add_template(callback: CallbackQuery, state: FSMContext):
    """Каталожное упражнение из ответа тренера, которого у пользователя ещё
    нет ("Из каталога на плечи бери эти: ..."): форкаем шаблон в своё и сразу
    открываем карточку — прямая ссылка на карточку тут не сработала бы, само
    упражнение у пользователя до этого тапа просто не существовало."""
    from handlers.exercises import send_exercise_card

    template_id = int(callback.data.split(":")[2])
    ex_id = await db.fork_exercise_from_template(callback.from_user.id, template_id)
    await state.update_data(exm_from_ai=True)
    if not await send_exercise_card(callback.message, state, callback.from_user.id, ex_id):
        await callback.answer(i18n.t("workout.exercise_not_found"), show_alert=True)
        return
    await callback.answer()


@router.callback_query(F.data == "ai:closecard")
async def ai_close_exercise_card(callback: CallbackQuery, state: FSMContext):
    """"⬅️ Назад" on a card opened from the AI-тренер chat: just closes it (and
    its reference photos, if any) instead of opening any other screen — the
    trainer's reply is right underneath and becomes the bottom of the chat
    again, same as before the card was ever opened."""
    from handlers.exercises import _clear_exercise_media

    await _clear_exercise_media(callback.bot, callback.message.chat.id, state)
    with suppress(TelegramBadRequest):
        await callback.message.delete()
    await callback.answer()


async def _owned_program_target(user_id: int, prefix: str, item_id: int) -> Optional[dict]:
    """Ссылка на программу из callback_data — обратно в цель для клавиатуры,
    с проверкой владельца: id в callback_data приходит от клиента."""
    if prefix == "p":
        program = await db.get_program(item_id)
        if program is None or program["user_id"] != user_id:
            return None
        return {"kind": "program", "id": program["id"], "name": program["name"]}
    routine = await db.get_routine(item_id)
    if routine is None or routine["user_id"] != user_id:
        return None
    return {"kind": "routine", "id": routine["id"], "name": routine["name"]}


@router.callback_query(F.data.startswith("ai:mpage:"))
async def ai_mentions_page(callback: CallbackQuery, state: FSMContext):
    """Стрелки листания упоминаний под ответом тренера — ссылки на упомянутое
    едут прямо в callback_data (см. keyboards.ai_trainer_keyboard), так что тут
    только перерисовываем клавиатуру, не трогая сам текст ответа.

    Программы отличаются от упражнений префиксом p/r (многодневка / одиночный
    день) — см. keyboards.ai_mention_ref."""
    _, _, page_str, refs_csv = callback.data.split(":", 3)
    page = int(page_str)
    user_id = callback.from_user.id
    exercises = []
    programs = []
    for ref in refs_csv.split(","):
        if not ref:
            continue
        if ref[0] in "pr":
            target = await _owned_program_target(user_id, ref[0], int(ref[1:]))
            if target is not None:
                programs.append(target)
            continue
        ex = await db.get_exercise(int(ref))
        # A page can mix the user's own exercises with not-yet-added catalog
        # templates (see keyboards.ai_trainer_keyboard) — templates have no
        # user_id of their own, so only ownership-check the non-template rows.
        if ex is not None and (ex["is_template"] or ex["user_id"] == user_id):
            exercises.append(ex)
    active = await db.get_active_workout(user_id)
    data = await state.get_data()
    draft = data.get("ai_program_draft")
    program_name = draft.get("name") if draft else None
    draft_id = draft.get("id") if draft else None
    kb = keyboards.ai_trainer_keyboard(
        has_active_workout=bool(active),
        exercises=exercises,
        programs=programs,
        page=page,
        program_name=program_name,
        draft_id=draft_id,
        actions=data.get("ai_actions") or (),
    )
    with suppress(TelegramBadRequest):
        await callback.message.edit_reply_markup(reply_markup=kb)
    await callback.answer()


# Совет «собрать заново» здесь раньше приводил к дубликатам: алерт показывается
# и после УСПЕШНОГО сохранения (черновик израсходован — кнопка под старым
# превью и должна отвечать так), и человек, следуя совету, просил вторую копию.
def _program_gone_text() -> str:
    return i18n.t("ai.screen.program_gone")


# ---------- откат того, что тренер сделал сам ----------

# Сколько откатов держим живыми одновременно. Кнопки под старыми ответами
# остаются тапабельными сколько угодно долго, но хранить их описания вечно
# незачем: FSM едет на диск целиком при каждой записи. Восемь — это заметно
# больше, чем успевает накопиться за один разговор, и достаточно мало, чтобы
# не раздувать файл состояния.
_UNDO_SLOTS = 8


def _fold_undo_actions(
    out: list[dict], store: dict, seq: int
) -> tuple[list[dict], dict, int]:
    """Несколько откатов за один ход — одной кнопкой на всё.

    Просьба «удали всё из дневника еды» превращается в двадцать с лишним
    вызовов, у каждого свой откат. Под ответом помещается keyboards.MAX_AI_ACTIONS
    кнопок, то есть первые три: остальные восемнадцать записей вернуть было
    нечем, а тренер при этом писал «отменишь кнопками отката ниже» — обещание,
    которого экран не выполнял. Три кнопки с чужими названиями («Вернуть
    «каша»») ещё и не давали понять, что вообще откатывается.

    Поэтому откаты одного хода складываются в один: тап возвращает всё, что
    этот ход сделал, в обратном порядке. Кнопка встаёт на место первого отката —
    выше действий, которые тренер только предложил.
    """
    undo_slots = [i for i, a in enumerate(out) if a.get("is_undo")]
    if len(undo_slots) < 2:
        return out, store, seq
    keys = [out[i]["callback"].split(":", 2)[2] for i in undo_slots]
    items = [store.pop(k) for k in keys]
    seq += 1
    key = f"u{seq}"
    store[key] = {"kind": "batch", "items": items}
    folded = {
        "label": i18n.t("ai.screen.actions_folded_label", n=len(items)),
        "callback": f"ai:undo:{key}",
        "is_undo": True,
    }
    rest = [a for i, a in enumerate(out) if i not in set(undo_slots)]
    return rest[: undo_slots[0]] + [folded] + rest[undo_slots[0] :], store, seq


async def _register_actions(state: FSMContext, actions: list[dict]) -> list[dict]:
    """Описания откатов — в FSM, а в кнопку — короткий ключ на них.

    В callback_data 64 байта, а откату нужно то, что туда не влезает: старое
    имя программы (до 48 символов, а в UTF-8 это под сотню байт) или целый
    прежний срез профиля. Поэтому в кнопке едет только ключ.

    Ключ намеренно не числовой («u7», не «7»): состояние FSM лежит в JSON, а
    тот стрингифицирует ключи словарей — fsm_storage._restore_int_keys при
    загрузке честно превращает «7» обратно в int 7, и после перезапуска бота
    поиск по строковому ключу из callback_data не нашёл бы ничего.

    Так же и письмо разработчику (см. ai_trainer.send_feedback_to_admin): в
    кнопке ключ, а сам текст — в FSM, потому что в callback_data он не влез бы
    даже в обрезанном виде.

    Действия, у которых нет ни того, ни другого (они ждут подтверждения по
    готовой callback_data — см. ai_trainer._ACTION_TOOLS), проходят насквозь
    нетронутыми.
    """
    data = await state.get_data()
    store = dict(data.get("ai_undo") or {})
    seq = int(data.get("ai_undo_seq") or 0)
    feedback_store = dict(data.get("ai_feedback") or {})
    feedback_seq = int(data.get("ai_feedback_seq") or 0)
    archive_store = dict(data.get("ai_archive") or {})
    archive_seq = int(data.get("ai_archive_seq") or 0)

    out: list[dict] = []
    for action in actions:
        undo = action.get("undo")
        feedback = action.get("feedback")
        archive_ids = action.get("archive_ids")
        if undo is not None:
            seq += 1
            key = f"u{seq}"
            store[key] = undo
            # is_undo отличает «откатить уже сделанное» от «предложил, но не
            # сделал» — см. ai_keyboard: только вторые исключают дублирующую
            # ссылку 📌 на то же упражнение, у первых отмена и просмотр карточки
            # это две разные полезные вещи, а не одна и та же под двумя ярлыками.
            out.append({"label": action["label"], "callback": f"ai:undo:{key}", "is_undo": True})
        elif feedback is not None:
            feedback_seq += 1
            key = f"f{feedback_seq}"
            feedback_store[key] = feedback
            out.append({"label": action["label"], "callback": f"ai:fb:{key}"})
        elif archive_ids is not None:
            # Список id упражнений на массовую архивацию (ai_trainer._archive_exercises)
            # — как и с фидбеком, в 64 байта callback_data влезает не список
            # (два десятка id это уже под сотню байт), а короткий ключ на него.
            archive_seq += 1
            key = f"a{archive_seq}"
            archive_store[key] = archive_ids
            out.append({"label": action["label"], "callback": f"ai:exarchaskmulti:{key}"})
        else:
            out.append(action)

    out, store, seq = _fold_undo_actions(out, store, seq)

    for stale in sorted(store, key=lambda k: int(k[1:]))[:-_UNDO_SLOTS]:
        del store[stale]
    for stale in sorted(feedback_store, key=lambda k: int(k[1:]))[:-_UNDO_SLOTS]:
        del feedback_store[stale]
    for stale in sorted(archive_store, key=lambda k: int(k[1:]))[:-_UNDO_SLOTS]:
        del archive_store[stale]
    await state.update_data(
        ai_undo=store, ai_undo_seq=seq,
        ai_feedback=feedback_store, ai_feedback_seq=feedback_seq,
        ai_archive=archive_store, ai_archive_seq=archive_seq,
    )
    return out


# Сам откат живёт в ai_undo.py (`_apply_undo` здесь — импортированное имя из
# шапки модуля): его делает и эта кнопка в Telegram, и ручка POST /ai/undo для
# приложения (api_v1_ai.py). Имя функции-обработчика ниже — `ai_undo`, поэтому
# модуль импортируется именно по имени функции, а не целиком: иначе обработчик
# затёр бы модуль собой.


@router.callback_query(F.data.startswith("ai:undo:"))
async def ai_undo(callback: CallbackQuery, state: FSMContext):
    """«↩️ Отменить» под ответом тренера.

    Ключ забираем из хранилища ДО самого отката и сразу пишем состояние: между
    чтением и записью нет ни одного await, реально отдающего управление циклу,
    так что второй тап по той же кнопке не найдёт ключа и не снесёт заодно
    запись, которую человек успел сделать после.
    """
    key = callback.data.split(":", 2)[2]
    data = await state.get_data()
    store = dict(data.get("ai_undo") or {})
    undo = store.pop(key, None)
    if undo is None:
        await callback.answer(
            i18n.t("ai.screen.undo.already_gone"), show_alert=True
        )
        return
    await state.update_data(ai_undo=store)

    done = await _apply_undo(callback.from_user.id, undo)
    if done is None:
        await callback.answer(
            i18n.t("ai.screen.undo.failed"),
            show_alert=True,
        )
        return
    await callback.answer(done)
    await _drop_used_button(callback, state, data)


async def _drop_used_button(callback: CallbackQuery, state: FSMContext, data: dict) -> None:
    """Кнопка отработала — убираем её, чтобы она не выглядела всё ещё живой.

    Остальные кнопки под этим ответом (ссылки на упражнения, другие откаты)
    остаются: ответ тренера никуда не делся, по нему ещё ходят.
    """
    actions = [a for a in (data.get("ai_actions") or []) if a.get("callback") != callback.data]
    await state.update_data(ai_actions=actions)
    rows = (callback.message.reply_markup.inline_keyboard if callback.message.reply_markup else [])
    kept = [[b for b in row if b.callback_data != callback.data] for row in rows]
    kept = [row for row in kept if row]
    with suppress(TelegramBadRequest):
        await callback.message.edit_reply_markup(
            reply_markup=InlineKeyboardMarkup(inline_keyboard=kept) if kept else None
        )


@router.callback_query(F.data.startswith("ai:fb:"))
async def ai_send_feedback(callback: CallbackQuery, state: FSMContext):
    """«📬 Передать разработчику» под ответом тренера.

    Письмо собрал тренер (ai_trainer.send_feedback_to_admin), а отправляет его
    тап человека — как и всё остальное, что уходит наружу. Маршрут тот же, что у
    команды /feedback, только приходит уже разобранным: что человек сказал и что
    тренер из него вытянул.

    Ключ из хранилища забираем ПОСЛЕ удачной отправки: сеть тут отвечает не
    всегда, и вычеркнутое до отправки письмо человек уже ничем бы не повторил.
    Двойной тап поэтому теоретически может уехать дважды — дубль в чате админа
    дешевле потерянного отзыва.
    """
    key = callback.data.split(":", 2)[2]
    data = await state.get_data()
    store = dict(data.get("ai_feedback") or {})
    letter = store.get(key)
    if letter is None:
        await callback.answer(
            i18n.t("ai.screen.feedback.already_sent"), show_alert=True
        )
        return
    if config.ADMIN_ID is None:
        await callback.answer(
            i18n.t("ai.screen.feedback.no_admin"),
            show_alert=True,
        )
        return

    who = f"@{callback.from_user.username}" if callback.from_user.username else str(callback.from_user.id)
    header = i18n.t(
        "ai.screen.feedback_header",
        label=letter.get("label", i18n.t("ai.screen.feedback.default_label")),
        who=who,
        id=callback.from_user.id,
    )
    try:
        await callback.bot.send_message(
            config.ADMIN_ID, f"{header}\n\n{escape(letter['text'])}", parse_mode="HTML"
        )
    except TelegramAPIError:
        logger.exception("feedback relay failed for user %s", callback.from_user.id)
        await callback.answer(
            i18n.t("ai.screen.feedback.send_failed"), show_alert=True
        )
        return

    del store[key]
    await state.update_data(ai_feedback=store)
    await callback.answer(i18n.t("ai.screen.feedback.sent"))
    await _drop_used_button(callback, state, data)


def _draft_id_from(callback_data: str) -> str:
    """Последний сегмент callback_data ("ai:prog:save:1a2b3c4d" → "1a2b3c4d").

    Id черновика — непрозрачный токен (см. _handle_question), поэтому сегмент
    не парсится в число, а сравнивается с id из FSM как строка.
    """
    return callback_data.rsplit(":", 1)[-1]


async def _program_draft(
    callback: CallbackQuery, state: FSMContext, draft_id: str
) -> Optional[dict]:
    """Черновик программы из FSM, только если его id совпал с тем, что в
    callback_data — иначе алерт и None.

    Живёт ровно один черновик на пользователя (см. _handle_question), а кнопки
    под старыми ответами остаются тапабельными (5.2): без сверки по id тап под
    устаревшим ответом тренера мог сохранить/удалить более позднюю программу,
    которую пользователь даже не видел, и ничем не был бы отличим от тапа под
    актуальным ответом.
    """
    data = await state.get_data()
    draft = data.get("ai_program_draft")
    # Сравнение строковое: в callback_data id всегда приезжает текстом, а в FSM
    # он мог быть записан и числом (кнопки со старыми счётчиками живут в чате
    # вечно) — сравнение int с str молча отвергало бы легитимный тап.
    if (
        not draft
        or not draft.get("days")
        or draft.get("id") is None
        or str(draft.get("id")) != draft_id
    ):
        # Живой черновик есть, но кнопка не его — это старая версия, которую
        # тренер уже переделал: говорим именно это, а не «неактуально».
        superseded = bool(draft and draft.get("days") and draft.get("id") is not None)
        await callback.answer(
            i18n.t("ai.screen.program_superseded") if superseded else _program_gone_text(),
            show_alert=True,
        )
        return None
    return draft


@router.callback_query(F.data.startswith("ai:prog:view:"))
async def ai_program_view(callback: CallbackQuery, state: FSMContext):
    """Превью программы, собранной тренером.

    Отдельным сообщением, а не правкой ответа: сам разбор с логикой сплита
    нужен рядом, пока пользователь решает, брать программу или нет.
    """
    draft_id = _draft_id_from(callback.data)
    draft = await _program_draft(callback, state, draft_id)
    if draft is None:
        return
    replaces = draft.get("replaces")
    # Единицу передаём: без неё превью писало «прибавь 2.5 к весу» вместо
    # «2.5кг» — а у lb-пользователя выдуманные килограммы были бы враньём.
    user = await db.get_user(callback.from_user.id)
    text = formatting.build_ai_program_preview(
        draft["name"], draft["days"], replaces=replaces, notes=draft.get("notes"),
        unit=user["unit"] if user else None,
        weekly_sets=await ai_trainer.program_weekly_sets(callback.from_user.id, draft["days"]),
        deload_every_weeks=draft.get("deload_every_weeks"),
    )
    await callback.message.answer(
        text,
        parse_mode="HTML",
        reply_markup=keyboards.ai_program_preview_keyboard(
            replacing=bool(replaces),
            draft_id=draft_id,
            # Один день — это тренировка, а не программа: по ней логично пойти
            # прямо сейчас, ничего себе не заводя (см. ai_program_train).
            # Кроме программы атлету: тренировка встала бы в дневник тренера.
            can_train_now=len(draft["days"]) == 1 and not draft.get("for_client"),
        ),
    )
    await callback.answer()


@router.callback_query(F.data.startswith("ai:prog:train:"))
async def ai_program_train(callback: CallbackQuery, state: FSMContext):
    """«▶️ Начать тренировку» — тренировка по собранному плану, без сохранения.

    Единственной дорогой от плана к штанге было «Добавить себе»: чтобы пойти по
    сгенерённому, приходилось сначала завести себе программу навсегда, и разовая
    «тренька на сегодня» оседала в 🗂 Программы рядом с настоящими. Сохранять её
    и не нужно: сессия попадёт в историю, а «🔁 Повторить тренировку» на экране
    старта умеет перезапустить любую прошлую.

    Активную тренировку не трогаем, а до-планируем: на этот экран приходят с
    экрана выбора, который активную тренировку уже создал (menu:start_workout),
    так что она тут почти всегда есть и почти всегда пустая. Уже отработанные
    в ней упражнения из плана вычитаются — тем же приёмом, что и в
    workout._rebuild_planned_blocks_from_routine.

    Упражнения тут форкаются из каталога — в отличие от самого предложения,
    которое не пишет ничего (ai_trainer._propose_program). Это осознанно: пойти
    заниматься по плану и есть согласие им пользоваться.

    У такой тренировки нет routine_id, и это её единственный минус: если
    состояние FSM потеряется на середине, восстановить план будет неоткуда —
    workout._rebuild_planned_blocks_from_routine опирается как раз на него.
    Заводить ради страховки скрытую программу значило бы вернуть ровно тот
    мусор в списке, из-за которого всё и затевалось.
    """
    from handlers.workout import (
        _delete_message,
        _reset_new_workout_scaffold,
        start_planned_workout,
    )

    draft_id = _draft_id_from(callback.data)
    draft = await _program_draft(callback, state, draft_id)
    if draft is None:
        return
    if draft.get("for_client"):
        await callback.answer(i18n.t("api.error.coach_client_mode"), show_alert=True)
        return
    day = draft["days"][0]

    user_id = callback.from_user.id
    workout_id, created = await db.get_or_create_active_workout(user_id)
    done_ids = set() if created else set(await db.list_exercise_ids_for_workout(workout_id))

    planned = []
    for item in day["items"]:
        ex_id = await db.get_or_create_user_exercise_by_name(user_id, item["name"])
        if ex_id is None or ex_id in done_ids:
            continue
        done_ids.add(ex_id)
        planned.append({"exercise_ids": [ex_id], "targets": {ex_id: item.get("target")}})

    if not planned:
        await callback.answer(
            i18n.t("ai.screen.program_train.all_done"),
            show_alert=True,
        )
        return

    # Черновик израсходован: он больше не «предложение, которое ждёт решения».
    # Кнопка «Добавить себе» под этим же превью после старта ответит, что
    # предложение неактуально, — и это правда, по нему уже занимаются.
    await state.update_data(ai_program_draft=None)

    if created:
        await _reset_new_workout_scaffold(state)
    await _delete_message(callback.message)
    sent = await callback.message.answer(
        i18n.t("ai.screen.program_train.workout_title", name=escape(day["name"]))
    )
    await state.update_data(
        workout_id=workout_id, live_chat_id=sent.chat.id, live_message_id=sent.message_id,
        last_by_exercise={}, planned_blocks=planned, plan_taken=None, plan_order=None,
    )
    await start_planned_workout(callback, state)
    await callback.answer(i18n.t("ai.screen.program_train.go"))


def _name_conflict_keyboard(draft_id: str, program_name: str) -> InlineKeyboardMarkup:
    """A2: у пользователя уже есть программа с этим именем, а предложение —
    НЕ её правка (иначе ai_trainer.propose_program.replaces_program было бы
    заполнено). Раньше в этом случае дни молча дописывались в существующую
    программу под тем же именем — три таких сохранения подряд давали 18 дней
    в одной программе. Теперь решает пользователь: заменить или завести
    отдельную копию под свободным именем (db.unique_program_name).

    Не через keyboards.py — та функция зарезервирована под ровно другой экран
    (`ai_program_preview_keyboard`), а этот собирается только здесь, в момент
    обнаруженного конфликта.
    """
    b = InlineKeyboardBuilder()
    b.button(text=i18n.t("ai.screen.conflict.replace"), callback_data=f"ai:prog:replace:{draft_id}")
    b.button(text=i18n.t("ai.screen.conflict.add_copy"), callback_data=f"ai:prog:copy:{draft_id}")
    b.button(text=i18n.t("ai.screen.conflict.decline"), callback_data=f"ai:prog:drop:{draft_id}")
    b.adjust(1)
    return b.as_markup()


async def _announce_saved(
    callback: CallbackQuery, name: str, day_count: int, replacing: bool, program_id: int,
    for_client: Optional[dict] = None,
) -> None:
    """`program_id` — только что сохранённая программа: кнопка «Открыть
    программу» ведёт прямо в неё (rt:prg: без StateFilter, так что работает и
    из состояния чата с тренером).

    `for_client` — программа атлету ({"client_id", "name"}): первой встаёт
    «Назначить» (coach:asp — тот же обработчик, что на экране назначения), а
    «Начать тренировку» нет — тренировка встала бы в дневник тренера."""
    if replacing:
        text = i18n.t("ai.screen.saved.updated", name=escape(name), days=day_count)
    elif day_count == 1:
        # «Тренировка по любому из дней» на программе из одного дня читалась
        # как нелепость — дня-то одного и хватает.
        text = i18n.t("ai.screen.saved.added_single", name=escape(name))
    else:
        # Одна программа с общим именем на все дни, а не «N программ» — «🗂
        # Программы» покажет её одной строкой с числом дней внутри, а не N
        # отдельных (см. A8: старый текст обещал поведение, которого никогда
        # не было).
        text = i18n.t("ai.screen.saved.added_multi", name=escape(name), days=day_count)
    # День, с которого начинать: у свежей программы это первый, у правки
    # существующей — тот, до которого дошла очередь (db.next_program_day).
    next_day = await db.next_program_day(program_id)
    if for_client:
        text = f"{text}\n\n{i18n.t('coach.ai_chat.saved_assign', name=escape(for_client['name']))}"
        markup = keyboards.ai_program_saved_keyboard(program_id)
        markup.inline_keyboard.insert(0, [InlineKeyboardButton(
            text=i18n.t("coach.ai_chat.assign_btn", name=for_client["name"]),
            callback_data=f"coach:asp:{for_client['client_id']}:{program_id}",
        )])
    else:
        markup = keyboards.ai_program_saved_keyboard(
            program_id,
            start_routine_id=next_day["id"] if next_day is not None else None,
            start_day_name=next_day["name"] if next_day is not None and day_count > 1 else None,
        )
    with suppress(TelegramBadRequest):
        await callback.message.edit_text(text, parse_mode="HTML", reply_markup=markup)
    await callback.answer(i18n.t("ai.screen.saved.done"))


async def _handle_save_result(callback: CallbackQuery, state: FSMContext, draft: dict, result: dict) -> None:
    """Экран поверх результата ai_program_actions — той же записи, что и у
    REST (`POST /ai/program/save`, см. api_v1_ai.py): alert с текстом лимита,
    экран конфликта имени с кнопками замены/копии, карточка «Сохранено» со
    своей клавиатурой.
    """
    if result.get("error") == "budget":
        await state.update_data(ai_program_draft=draft)
        await callback.answer(result["message"], show_alert=True)
        return
    if result.get("error") == "name_conflict":
        # A2: имя уже занято другой сохранённой программой пользователя — это
        # больше не решается угадыванием (см. db.create_program — коллизия
        # теперь None, а не молчаливый merge внутри существующей программы),
        # пользователь выбирает сам через _name_conflict_keyboard.
        await state.update_data(ai_program_draft=draft)
        with suppress(TelegramBadRequest):
            await callback.message.edit_text(
                i18n.t("ai.screen.name_conflict", name=escape(draft["name"])),
                parse_mode="HTML",
                reply_markup=_name_conflict_keyboard(draft["id"], draft["name"]),
            )
        await callback.answer()
        return
    await _announce_saved(
        callback, result["name"], result["day_count"],
        replacing=result["replacing"], program_id=result["program_id"],
        for_client=draft.get("for_client"),
    )


# Тексты честного отказа при упавшем сохранении: кнопка «ещё раз» рядом, потому
# что черновик к этому моменту уже возвращён в FSM и она снова живая.
def _save_failed_new_text() -> str:
    return i18n.t("ai.screen.save_failed_new")


def _save_failed_replace_text() -> str:
    return i18n.t("ai.screen.save_failed_replace")


async def _run_program_save(
    callback: CallbackQuery, state: FSMContext, user_id: int, draft: dict,
    replacing: bool, action: Callable[[], Any],
) -> None:
    """Предохранитель всех путей сохранения черновика.

    Черновик забирается из FSM ДО записи (атомарность против двойного тапа,
    см. ai_program_save), поэтому необработанное исключение раньше означало
    сразу две потери: кнопка «Добавить себе» навсегда отвечала «уже
    неактуально», а в «🗂 Программы» мог остаться обрубок — программа без части
    дней. Обрубок теперь убирает сам ai_program_actions.save_as_new_program
    (общим кодом с REST — см. его докстринг), поэтому здесь только возврат
    черновика в FSM и честное сообщение вместо тишины. Для replace-пути
    обрубок никогда не убирался и раньше: там живёт старая программа
    пользователя, и лишние новые дни рядом с ней лучше пустоты; поэтому у
    него свой текст (см. `replacing`, известный вызывающему заранее — до
    того, как ai_program_actions успеет решить это внутри себя).
    """
    try:
        result = await action()
    except Exception:
        logger.exception("AI program save failed for user %s", user_id)
        await state.update_data(ai_program_draft=draft)
        text = _save_failed_replace_text() if replacing else _save_failed_new_text()
        with suppress(TelegramBadRequest, TelegramAPIError):
            await callback.message.answer(
                text,
                reply_markup=keyboards.ai_program_preview_keyboard(replacing=replacing, draft_id=str(draft["id"])),
            )
        with suppress(TelegramBadRequest):
            await callback.answer()
        return
    await _handle_save_result(callback, state, draft, result)


@router.callback_query(F.data.startswith("ai:prog:save:"))
async def ai_program_save(callback: CallbackQuery, state: FSMContext):
    """Сохранение программы.

    Здесь же и происходит единственная запись за всю фичу: до этого тапа
    предложение нигде не материализовалось, в том числе не форкало пользователю
    упражнения из каталога (см. ai_trainer._propose_program)."""
    draft_id = _draft_id_from(callback.data)
    draft = await _program_draft(callback, state, draft_id)
    if draft is None:
        return

    # Забираем черновик атомарно: между этой строкой и .get_data() выше нет ни
    # одного await, который реально отдаёт управление циклу событий (FSMContext
    # поверх MemoryStorage ничего не ждёт по-настоящему) — значит второй
    # параллельный тап уже не увидит этот черновик и получит _PROGRAM_GONE
    # вместо повторного сохранения (см. A3).
    await state.update_data(ai_program_draft=None)
    user_id = callback.from_user.id
    if draft.get("for_client"):
        # Программа атлету ложится тренеру всегда новой и под свободным именем
        # — без экрана конфликта и без правки его программ (как api_v1_ai).
        renamed = dict(draft)
        renamed["replaces"] = None
        renamed["name"] = await db.unique_program_name(user_id, draft["name"])
        await _run_program_save(
            callback, state, user_id, draft, False,
            lambda: ai_program_actions.save_as_new_program(user_id, renamed),
        )
        return
    replacing = await ai_program_actions.resolve_replace_target(user_id, draft) is not None

    await _run_program_save(
        callback, state, user_id, draft, replacing,
        lambda: ai_program_actions.finalize_program_save(user_id, draft),
    )


@router.callback_query(F.data.startswith("ai:prog:replace:"))
async def ai_program_replace_conflict(callback: CallbackQuery, state: FSMContext):
    """A2: пользователь выбрал «заменить» на экране конфликта имён."""
    draft_id = _draft_id_from(callback.data)
    draft = await _program_draft(callback, state, draft_id)
    if draft is None:
        return
    await state.update_data(ai_program_draft=None)
    user_id = callback.from_user.id
    existing = await db.find_program_by_name(user_id, draft["name"])

    async def action() -> dict:
        if existing is None:
            # Программу с этим именем успели удалить между вопросом и тапом —
            # заменять уже нечего, просто добавляем как новую.
            return await ai_program_actions.save_as_new_program(user_id, draft)
        return await ai_program_actions.save_into_existing_program(user_id, draft, existing)

    await _run_program_save(callback, state, user_id, draft, existing is not None, action)


@router.callback_query(F.data.startswith("ai:prog:copy:"))
async def ai_program_copy_conflict(callback: CallbackQuery, state: FSMContext):
    """A2: пользователь выбрал «добавить второй копией» на экране конфликта имён —
    сохраняем под ближайшим свободным именем (db.unique_program_name), а не под
    занятым."""
    draft_id = _draft_id_from(callback.data)
    draft = await _program_draft(callback, state, draft_id)
    if draft is None:
        return
    await state.update_data(ai_program_draft=None)
    user_id = callback.from_user.id
    alt_name = await db.unique_program_name(user_id, draft["name"], suffix="2")
    renamed = dict(draft)
    renamed["name"] = alt_name

    async def action() -> dict:
        return await ai_program_actions.save_as_new_program(user_id, renamed)

    # При падении в FSM возвращается исходный черновик (с исходным именем):
    # свободное имя всё равно пересчитывается заново на каждом тапе.
    await _run_program_save(callback, state, user_id, draft, False, action)


@router.callback_query(F.data.startswith("ai:prog:drop:"))
async def ai_program_drop(callback: CallbackQuery, state: FSMContext):
    """«Не надо»: закрываем превью. Черновик при этом ОСТАЁТСЯ.

    Новые превью этой кнопки уже не показывают (см.
    keyboards.ai_program_preview_keyboard), но она висит под всеми прошлыми и
    остаётся тапабельной вечно — поэтому обработчик живёт.

    Раньше он заодно стирал черновик, и это ломало ровно то, ради чего человек
    сюда и шёл: посмотрел превью, передумал сохранять сейчас, вернулся к ответу
    тренера — а кнопка «🗂 Забрать: <программа>» под ним отвечает «это
    предложение уже неактуально». Ничего неактуального не случилось: он просто
    закрыл экран."""
    with suppress(TelegramBadRequest):
        await callback.message.delete()
    await callback.answer(i18n.t("ai.screen.closed"))


@router.callback_query(F.data.startswith("ai:comment:"))
async def ai_comment_workout(callback: CallbackQuery, state: FSMContext):
    """Ручной запрос комментария к тренировке — кнопка на карточке завершённой тренировки.

    Работает и на свежезавершённой карточке, и на карточке из истории: правит то же
    сообщение на месте, убирая из клавиатуры только саму эту кнопку.

    Когда комментарий ещё не сгенерирован, тап — платный вызов
    (ai_trainer.comment_on_workout), и его накрывают те же замки, что и у любого
    другого AI-входа: `_try_claim_busy` от двойного тапа (без него два быстрых
    тапа уходят в модель оба) и `ai_limits.hard_stop_block` от HARD-стопа по
    деньгам (личной квоты под эту кнопку нет и заводить новую ради одной кнопки
    не стоит — см. её докстринг). Уже сохранённый комментарий ничего не стоит и
    оба замка не трогает.
    """
    workout_id = int(callback.data.split(":")[2])
    workout = await db.get_workout(workout_id)
    if workout is None or workout["user_id"] != callback.from_user.id:
        await callback.answer(i18n.t("workout.not_found"), show_alert=True)
        return
    if not ai_trainer.is_configured():
        await callback.answer(i18n.t("ai.screen.not_configured_short"), show_alert=True)
        return

    user_id = callback.from_user.id
    comment = workout["ai_comment"]
    if not comment:
        if not _try_claim_busy(user_id):
            await callback.answer(i18n.t("ai.screen.busy"), show_alert=True)
            return
        try:
            block = await ai_limits.hard_stop_block()
            if block is not None:
                logger.info("AI workout comment blocked for user %s: %s", user_id, block.log)
                await callback.answer()
                await ai_limits.reply(callback.message, block, reply_markup=await ai_keyboard(user_id))
                return
            await callback.answer()
            try:
                comment = await ai_trainer.comment_on_workout(user_id, workout_id)
            except Exception:
                logger.exception("AI trainer workout comment failed for workout %s", workout_id)
                await callback.message.answer(i18n.t("ai.screen.comment_failed"))
                return
            await db.set_workout_ai_comment(workout_id, comment)
        finally:
            _busy.discard(user_id)
    else:
        await callback.answer()

    comment_block = formatting.build_ai_comment_block(comment)
    new_text = (callback.message.html_text or "") + "\n" + comment_block
    existing_kb = callback.message.reply_markup
    rows = existing_kb.inline_keyboard if existing_kb else []
    new_rows = [
        [btn for btn in row if not (btn.callback_data or "").startswith("ai:comment:")] for row in rows
    ]
    new_rows = [r for r in new_rows if r]
    new_markup = InlineKeyboardMarkup(inline_keyboard=new_rows) if new_rows else None

    if formatting.telegram_length(new_text) > formatting.MESSAGE_LIMIT:
        # A long card plus a comment can pass Telegram's cap, and the edit was
        # wrapped in suppress() — so the user was told the comment was coming
        # and then nothing changed. Deliver it as its own message instead.
        with suppress(TelegramBadRequest):
            await callback.message.edit_reply_markup(reply_markup=new_markup)
        await callback.message.answer(comment_block, parse_mode="HTML")
        return
    with suppress(TelegramBadRequest):
        await callback.message.edit_text(new_text, parse_mode="HTML", reply_markup=new_markup)


async def _download_photo_as_data_url(message: Message) -> Optional[str]:
    photo = message.photo[-1]
    if photo.file_size and photo.file_size > MAX_IMAGE_BYTES:
        return None
    buf = await message.bot.download(photo)
    return "data:image/jpeg;base64," + base64.b64encode(buf.read()).decode()


def _tg_photo_loader(bot) -> ai_trainer.PhotoLoader:
    """Как тренеру снова увидеть фото прошлого хода (ai_trainer.PHOTO_REFS_KEY):
    в ai_history лежит file_id Telegram, а не картинка. Скачиваем тот же файл —
    байты те же, и data: URL совпадает с отправленным в первый раз символ в
    символ (префикс кэша не рвётся). Файл живёт у Telegram, сервер его не хранит."""

    async def load(ref: dict) -> Optional[str]:
        file_id = ref.get("tg")
        if not isinstance(file_id, str) or bot is None:
            return None
        buf = await bot.download(file_id)
        return "data:image/jpeg;base64," + base64.b64encode(buf.read()).decode()

    return load


def _try_claim_busy(user_id: int) -> bool:
    """Atomically check-and-reserve `_busy` for this user.

    Must be called with no `await` between the membership check and the
    `.add()` — asyncio's cooperative scheduling guarantees two back-to-back
    synchronous statements can't be interleaved by another task, which two
    separately-awaited steps can. The previous shape (check here, `.add()`
    several awaits later inside `_handle_question`, after reading the daily
    count and FSM state) left exactly that gap: two fast messages from the
    same user both passed the check before either reservation landed, so both
    reached the model — double the model cost, and the daily-question limit
    (charged only after a successful answer) could be exceeded by however many
    requests raced through the gap.

    The actual check-and-reserve now lives in `busy_lock.try_claim` — the
    REST layer (`/v1`, api_v1_ai.py/api_v1_feedback.py) has the exact same gap
    for its own paid calls and needs the exact same one-process primitive.
    `_busy` stays a plain module-level `set[int]` here on purpose (not a
    wrapper object): tests reach into it directly (`ai_trainer._busy.add(...)`,
    `user_id not in ai_trainer._busy`), and callers below still call
    `_busy.discard(user_id)` — rewriting all of that to a new type would be
    exactly the "rewrite half of this file" this shared primitive is meant to
    avoid.
    """
    return busy_lock.try_claim(_busy, user_id)


def _rich(markdown: str):
    """Ответ тренера как rich-сообщение: markdown разбирает сам Telegram."""
    from aiogram.types import InputRichMessage

    return InputRichMessage(markdown=markdown)


# Rich-сообщений может не быть по трём независимым причинам — сервер Bot API
# ниже 10.1 (ошибка метода), aiogram без InputRichMessage (ImportError внутри
# _rich) и не тот тип аргумента у старого метода. Разбирать их по отдельности
# незачем: любая означает ровно одно — этому пользователю ответ уходит обычным
# сообщением, как и до 10.1.
_NO_RICH = (TelegramAPIError, AttributeError, TypeError, ImportError)


async def _edit_rich(placeholder: Message, markdown: str, markup) -> bool:
    """Переписать «думаю...» готовым ответом прямо на месте (rich_message у
    editMessageText, Bot API 10.1) — placeholder уже висит на экране, и лишнее
    сообщение вместо него читалось бы как ответ дважды."""
    try:
        await placeholder.bot.edit_message_text(
            chat_id=placeholder.chat.id,
            message_id=placeholder.message_id,
            rich_message=_rich(markdown),
            reply_markup=markup,
        )
        return True
    except _NO_RICH:
        return False


async def _answer_rich(message: Message, markdown: str, markup) -> bool:
    try:
        await message.answer_rich(rich_message=_rich(markdown), reply_markup=markup)
        return True
    except _NO_RICH:
        return False


async def _send_rich_answer(
    message: Message,
    placeholder: Message,
    chunks: list[str],
    quota_md: str,
    quota_html: str,
    markup,
) -> bool:
    """Ответ тренера настоящим rich-сообщением (Bot API 10.1).

    Модель отвечает markdown'ом, а обычное сообщение Telegram из всего markdown
    понимает только жирный и курсив: заголовки приезжали решётками, таблицы —
    палками и дефисами (см. ai_markdown_to_html, который это разгребает). В
    rich-сообщении markdown разбирает сам Telegram — и таблица остаётся
    таблицей, а заголовок заголовком.

    False — rich не поддержан и НИЧЕГО не отправлено: вызывающая сторона шлёт
    тот же ответ обычным HTML. Признаком служит первый же кусок: поддержка
    рича — свойство сервера и клиента, а не конкретного сообщения, так что
    отказ на первом означает отказ на всех. Сбой на любом следующем куске —
    это уже частная неудача (ответ наполовину на экране), и хвост дошлём
    обычным сообщением, чтобы он не потерялся вовсе.
    """
    for i, chunk in enumerate(chunks):
        is_last = i == len(chunks) - 1
        chunk_markup = markup if is_last else None
        # Заголовки идут настоящим rich-заголовком, а не жирной строкой: ответ
        # и без того густо заполнен жирным текстом, и жирный «заголовок» в нём
        # просто терялся, не выделяясь среди остального. Уровень — самый
        # мелкий, подзаголовок, а не статья (formatting.RICH_HEADING_LEVEL).
        text = formatting.markdown_headings_for_rich(chunk) + (quota_md if is_last else "")
        if i == 0:
            # placeholder мог быть уже удалён (черновик его гасит, см.
            # on_draft_start) — тогда правка не пройдёт, и это не повод считать,
            # что rich не поддержан: пробуем тем же ричем отдельным сообщением.
            if not await _edit_rich(placeholder, text, chunk_markup) and not await _answer_rich(
                message, text, chunk_markup
            ):
                return False
            continue
        if not await _answer_rich(message, text, chunk_markup):
            await message.answer(
                formatting.ai_markdown_to_html(chunk) + (quota_html if is_last else ""),
                parse_mode="HTML",
                reply_markup=chunk_markup,
            )
    return True


async def _send_html_answer(
    message: Message, placeholder: Message, chunks: list[str], quota_note: str, markup
) -> None:
    """Тот же ответ обычными сообщениями — путь для всех, у кого нет rich."""
    for i, chunk in enumerate(chunks):
        is_last = i == len(chunks) - 1
        chunk_markup = markup if is_last else None
        html_chunk = formatting.ai_markdown_to_html(chunk)
        if is_last:
            html_chunk += quota_note
        # Чанки нарезаны по сырому markdown (~TG_CHUNK), а конверсия в HTML
        # текст удлиняет — таблица, разложенная в строки, разрастается в
        # полтора-два раза, и «влезавший» чанк превышал 4096: Telegram отвергал
        # сообщение целиком, и кусок ответа пропадал уже после списания квоты.
        # Меряем так, как меряет Telegram, и ужимаем с честной пометкой.
        html_chunk = ui.fit_to_limit(html_chunk, ui.TEXT_LIMIT, "HTML")
        if i == 0:
            try:
                await placeholder.edit_text(html_chunk, parse_mode="HTML", reply_markup=chunk_markup)
                continue
            except TelegramBadRequest:
                pass  # разошлось с ротацией (например текст не изменился) — просто шлём отдельным сообщением
        try:
            await message.answer(html_chunk, parse_mode="HTML", reply_markup=chunk_markup)
        except (TelegramBadRequest, TelegramAPIError):
            # Падение одного чанка не должно съедать остальные: ответ уже
            # оплачен квотой, и дыра в середине лучше оборванного хвоста.
            logger.exception("AI answer chunk %s failed to send for user chat %s", i, message.chat.id)



# Ход тренера учитывается целиком: на деплое остановка ждёт, пока он
# договорит и запишет цену, а не рвёт ответ на полуслове (shutdown_drain.py).
@shutdown_drain.tracked("bot")
async def _handle_question(
    message: Message,
    state: FSMContext,
    question: str,
    history_question: str,
    image_data_url: Optional[str | list[str]] = None,
    user_id: Optional[int] = None,
    video_context: Optional[str] = None,
    scenario: Optional[str] = None,
    progress_stages: Optional[Sequence[str]] = None,
    question_kind: Optional[str] = None,
    retry_prefix: Optional[str] = None,
    setup_goal: Optional[str] = None,
    image_refs: Optional[list[dict]] = None,
) -> Optional[str]:
    """Общая логика для текстовых и фото-вопросов: запрос к модели, история, отправка ответа.

    setup_goal — исходная просьба словами человека для опросника, если она не
    history_question (кнопка шлёт модели seed, см. _start_ai_scenario).

    Возвращает текст ответа, если он дошёл до чата, иначе None.

    retry_prefix — повтор вопроса, на котором тренер сорвался (админский
    /ai_retry, см. retry_failed_question): строка-извинение встаёт над ответом,
    дневная квота не проверяется и не списывается (сбой был наш), HARD-стоп по
    деньгам держит как всегда, а сбой не показывается атлету второй раз —
    исключение уходит вызывающей стороне, она отчитывается админу.

    question — то, что реально уходит модели на этот ход (текст +, если есть, фото).
    history_question — облегчённая версия для ai_chat_messages/ленты: только
    текст/подпись или заглушка. image_refs — file_id тех же фото
    (`{"tg": file_id}`): по ним тренер видит снимок и на следующих ходах
    (ai_trainer.PHOTO_REFS_KEY), в ai_history base64 не ложится.

    user_id — по умолчанию берётся из message.from_user.id (обычное сообщение
    от пользователя); передаётся явно там, где message — это экран бота, а не
    реплика пользователя (см. ai_build_program: message.from_user там был бы ботом).

    scenario — метка сценария («program» и т.п.), которая едет дальше в
    _deliver_setup и живёт в FSM опросника до _finish_setup: только там она и
    нужна, чтобы решить, показывать ли progress_ui на самом долгом вызове. Этот
    конкретный ход её не использует вовсе.

    progress_stages — если задан, вместо ротации фраз из running_texts.py
    placeholder крутит анимированный чек-лист progress_ui (см. модуль): растущий
    фейковый процент и галочки по этапам. Задаёт его только _finish_setup —
    тот самый ход, что реально уходит за составом программы; на всех остальных
    (включая опросник и обычный чат) placeholder остаётся прежним.

    question_kind — вид вопроса для события `ai_question` (lifecycle_events):
    голос передаёт «voice» сам (сюда приходит уже расшифровка), фото и видео
    узнаются по вложению, остальное — «text».

    Caller owns the `_busy` reservation end-to-end (claimed atomically before
    any await, released in the caller's `finally`) — this function assumes the
    reservation is already held and never touches `_busy` itself.
    """
    # user_id передан явно только там, где message — это экран бота, а не
    # реплика пользователя (см. докстроку выше и ai_build_program): в этом
    # случае реагировать 👀 не на что — сообщение не пользовательское, и
    # никто не ждёт подтверждения именно по нему.
    is_user_message = user_id is None
    if is_user_message:
        with suppress(TelegramBadRequest):
            await message.bot.set_message_reaction(
                chat_id=message.chat.id, message_id=message.message_id,
                reaction=[ReactionTypeEmoji(emoji="👀")],
            )
    user_id = user_id if user_id is not None else message.from_user.id
    # Режим «программа атлету»: связку и согласие атлета — заново на каждом
    # ходе и до любого чтения его дневника (атлет мог закрыть доступ посреди
    # разговора). Нельзя — честный отказ с выходом в свой чат, модель не зовём.
    client = (await state.get_data()).get("ai_client")
    subject = None
    if client:
        try:
            subject = await coach_program_ai.open_chat(user_id, client["client_id"])
        except coach_program_ai.ModeError as exc:
            await message.answer(
                i18n.t(f"api.error.{exc.code}"), reply_markup=await ai_keyboard(user_id, client=client),
            )
            return
    asked_today = await db.get_ai_question_count_today(user_id)
    if retry_prefix is not None:
        # Повтор после нашего сбоя: личная квота атлета ни при чём, а потолок по
        # деньгам — при чём (у вопроса SOFT не выключает ничего, держит HARD).
        block = await ai_limits.hard_stop_block()
        if block is not None:
            raise RetryBlocked(block.log)
    # Дневная квота вопросов и суточный стоп по деньгам — одной проверкой (см.
    # ai_limits.check). С той же клавиатурой, что у обычных ответов чата:
    # сообщение о лимите становится нижним экраном переписки, и без кнопок из
    # него оставался только выход через нижнее меню.
    block = None if retry_prefix is not None else await ai_limits.check(user_id, ai_limits.KIND_QUESTION)
    if block is not None:
        logger.info("AI question blocked for user %s: %s", user_id, block.log)
        await ai_limits.reply(message, block, reply_markup=await ai_keyboard(user_id, client=client))
        # preview — свой аккаунт, ещё не нажавший «Понятно» сегодня: вопрос
        # всё равно уходит, предупреждение не отменяет действие, которое его
        # вызвало (см. ai_limits.py и такую же развилку в других вызовах check).
        if not block.preview:
            return

    data = await state.get_data()
    # «Новый разговор» обнуляет ключи в None (а не удаляет), так что
    # значение по умолчанию у get() тут не срабатывает.
    history = data.get("ai_history") or []

    # The daily counter is charged only once there's an answer to show for it —
    # a provider outage shouldn't cost the user one of their questions.
    if progress_stages:
        # Сборка программы (см. _finish_setup): вместо ротации фраз — фейковый
        # процент и чек-лист этапов, см. progress_ui. Реальные статусы ask()
        # (веб-поиск и т.п.) тут не показываем нарочно — на этом ходу они
        # спорили бы с чек-листом за один и тот же placeholder.
        placeholder = await message.answer(progress_ui.initial_text(progress_stages))
        display = None
    else:
        # Пул фраз подбирается по теме вопроса (питание, программа, конкретное
        # упражнение и т.д. — см. running_texts.py), чтобы даже самый первый
        # placeholder до единого tool-call звучал в тему, а не наугад.
        # Сценарии «Составь программу» и «Собери тренировку» знают свою тему
        # сами: затравка — служебный текст для модели, и по нему тема
        # угадывалась мимо («Сначала…» читалось как сон, «восстановление» в
        # затравке тренировки — как вопрос про боль).
        if scenario == "program":
            running_pool = running_texts.pool_for_topic(running_texts.PROGRAM)
        elif question == _build_workout_seed():
            running_pool = running_texts.pool_for_topic(running_texts.TODAY)
        else:
            running_pool = running_texts.pool_for(question)
        running_text = running_texts.pick(running_pool)
        placeholder = await message.answer(running_text)
        display = _RunningDisplay(placeholder, running_text, running_pool)

    async def on_draft_start() -> None:
        # The native draft is now live and telling the same story ("тренер
        # печатает..."), so the static "думаю..." bubble above it is a second,
        # stale copy of the same signal — drop it rather than leave both on
        # screen. edit_text on a deleted message just falls back to a fresh
        # send later (see the final-answer loop below), so this is safe.
        running_task.cancel()
        with suppress(asyncio.CancelledError):
            await running_task
        with suppress(TelegramBadRequest):
            await placeholder.delete()

    streamer = _DraftStreamer(message, on_start=on_draft_start)

    # Программа, если тренер собрал её этим ответом (см. propose_program). Держим
    # в ячейке, а не в возврате ask(): текст ответа и черновик — разные вещи, и
    # черновик может прийти в любом раунде tool-calls, в том числе не последнем.
    program_draft: dict = {}

    async def collect_program(draft: dict) -> None:
        program_draft.clear()
        program_draft.update(draft)

    # То же для действий, которые тренер предложил, но не выполнил (удалить
    # программу, объединить две, поделиться, заархивировать упражнение). Их за
    # ход бывает несколько — «почисти дубликаты» это два удаления, — поэтому
    # список, а не ячейка; сколько из них влезет кнопками, решает клавиатура.
    actions: list[dict] = []

    async def collect_action(action: dict) -> None:
        if action not in actions:
            actions.append(action)

    # Опросник перед сборкой программы (см. ai_trainer.ask_setup_questions).
    # Приезжает целиком одним вызовом — дальше бот крутит его сам, по одному
    # вопросу на сообщение, ни разу не сходив к модели между ними.
    setup_questions: list[dict] = []

    async def collect_questions(questions: list[dict]) -> None:
        # Ядро опросника ставим сразу, в том же списке: ответ инструмента модели
        # (ai_trainer.sync_setup_payload) обязан перечислить ровно заданное.
        # _deliver_setup зовёт то же ещё раз — повтор ничего не меняет.
        data = await state.get_data()
        stored = data.get("ai_setup")
        questions[:] = (await _questions_with_core(
            user_id, questions, stored if isinstance(stored, dict) else {},
            for_client=bool(data.get("ai_client")),
        ))[0]
        # Новый опросник за тот же ход затирает предыдущий — как и черновик
        # программы: показать человеку два опросника подряд нельзя.
        setup_questions.clear()
        setup_questions.extend(questions)

    # Размышления финального раунда. Пользователю они не показываются — они
    # нужны, чтобы уехать назад вместе с ответом в истории (строка
    # reasoning_content — формат прежнего провайдера; у Luna рассуждение едет
    # в истории сырыми элементами Responses, см. ai_trainer.OPENAI_OUTPUT_KEY,
    # и сюда не приходит).
    reasoning_cell: dict[str, str] = {}

    async def collect_reasoning(reasoning: str) -> None:
        reasoning_cell["text"] = reasoning

    # Ровно тот список сообщений, что уехал модели — включая её обращения к
    # инструментам и их результаты. Его и сохраняем как историю: тогда следующий
    # вопрос ДОПИСЫВАЕТ к неизменному префиксу, а не отдаёт переписанный, и кэш
    # входа попадает. Собранная руками пара «вопрос-ответ» этого не даёт: любое
    # изменение ранних сообщений — промах.
    wire_cell: dict[str, list] = {}

    async def collect_wire(messages: list) -> None:
        wire_cell["messages"] = messages

    # Поисковый потолок сработал — обычный атлет об этом не узнаёт (ответ просто
    # идёт без свежести), а свой аккаунт получает предупреждение с кнопкой. Само
    # решение принимается внутри ask(), где ни бота, ни экрана нет.
    async def warn_about_limit(block) -> None:
        logger.info("AI search blocked for user %s: %s", user_id, block.log)
        with suppress(TelegramAPIError):
            await ai_limits.reply(message, block)

    # Определена заранее — на случай, если создание задачи ниже упадёт ДО
    # присвоения (не должно, но тогда finally не свалился бы с NameError).
    running_task: Optional[asyncio.Task] = None
    # С этого момента платные вызовы хода пишутся в cost_events — по ним журнал
    # для /aichats (ai_chat_log) возьмёт модель и цену.
    turn_started_at = db.now_iso()
    try:
        ask_task = asyncio.create_task(
            ai_trainer.ask(
                user_id, question, history, image_data_url=image_data_url,
                image_refs=image_refs, photo_loader=_tg_photo_loader(getattr(message, "bot", None)),
                on_status=(display.set_status if display else None), on_program=collect_program,
                on_action=collect_action, on_questions=collect_questions,
                on_chunk=streamer.push,
                video_context=video_context, on_reasoning=collect_reasoning,
                on_wire=collect_wire, on_limit=warn_about_limit,
                **({"subject": subject} if subject is not None else {}),
            )
        )
        running_task = asyncio.create_task(
            display.cycle_idle() if display else progress_ui.run_progress(placeholder, ask_task, progress_stages)
        )
        # Дедлайн на весь ход, а не на вызов модели: у каждого вызова свои 90
        # секунд (config.AI_REQUEST_TIMEOUT_SECONDS), но раундов с инструментами
        # до MAX_TOOL_ROUNDS+1, и арифметика разрешала молчать минутами. Живой
        # прогон 20.08 поймал именно это: «GOT THE QUESTION», крутящийся
        # placeholder и ни ответа, ни ошибки. wait_for снимает задачу, а
        # обработчик ниже показывает честное «не смог» с клавиатурой.
        started_at = time.monotonic()
        answer = await asyncio.wait_for(ask_task, timeout=config.AI_TOTAL_ANSWER_SECONDS)
        logger.info(
            "AI trainer answered user %s in %.1fs", user_id, time.monotonic() - started_at
        )
    except Exception as exc:
        # Время в лог и на таймауте: без него «почему молчал» не разобрать по
        # логам вообще никак — а это первое, что спрашивают после жалобы.
        logger.exception("AI trainer request failed for user %s", user_id)
        # И в ленту действий: иначе ход выглядит вопросом без ответа, то есть
        # так же, как удавшийся ответ, после которого человек просто ушёл.
        with suppress(Exception):
            await activity_log.record_ai_failure(user_id, exc)
        if retry_prefix is not None:
            # Атлет уже раз видел «не смог» — второй раз без его вопроса не
            # показываем: убираем «думаю…», а причину узнаёт админ.
            with suppress(TelegramAPIError):
                await placeholder.delete()
            raise
        error_text = i18n.t("ai.screen.answer_failed")
        error_kb = await ai_keyboard(user_id, client=client)
        try:
            await placeholder.edit_text(error_text, reply_markup=error_kb)
        except TelegramBadRequest:
            # Placeholder уже удалён (черновик его гасит, см. on_draft_start) —
            # значит, обрыв стрима случился ПОСЛЕ начала «печати», и правка
            # молча проваливалась: человек оставался в полной тишине без
            # единого сообщения. Шлём ошибку новым сообщением.
            await message.answer(error_text, reply_markup=error_kb)
        return
    finally:
        if running_task is not None:
            running_task.cancel()
            with suppress(asyncio.CancelledError):
                await running_task
        await streamer.close()

    # Атомарно: UPDATE ... WHERE count < limit одним выражением, а не
    # «прочитал (asked_today выше) → посчитал → увеличил» — тот же счётчик,
    # который раньше двигался обычным инкрементом, теперь не может перескочить
    # свой потолок (см. db.try_increment_ai_question_count). Списание
    # по-прежнему ПОСЛЕ ответа: сорвавшийся у провайдера запрос не должен
    # стоить человеку вопроса.
    if retry_prefix is None:
        await db.try_increment_ai_question_count(
            user_id, config.AI_QUESTION_DAILY_LIMIT,
            kind=question_kind or ("video" if video_context else "photo" if image_data_url else "text"),
        )
    # Warn before the wall, not at it — the old behaviour only ever mentioned the
    # limit by refusing.
    left = config.AI_QUESTION_DAILY_LIMIT - (asked_today + 1)
    show_quota = retry_prefix is None and 0 < left <= _QUOTA_WARN_AT and not await ai_limits.quota_exempt(user_id)
    quota_text = i18n.t("ai.screen.quota_left", left=left) if show_quota else ""
    quota_html = f"\n\n<i>{quota_text}</i>" if show_quota else ""
    quota_md = f"\n\n_{quota_text}_" if show_quota else ""

    # Одноразовая подсказка про действия (см. _actions_hint_text) — хвостом к
    # этому же ответу, тем же курсивом, что и счётчик квоты: отдельное
    # сообщение ради статической строчки читалось бы как пуш. Отметка ставится
    # до отправки (как profile_shown_on у _memory_reminder): в худшем случае
    # хвост потеряется вместе с упавшим чанком, но дважды не покажется. Сюда
    # доходят только состоявшиеся ответы — сбой провайдера выше вернул return,
    # и подсказка дождётся первого настоящего.
    if not client and await db.claim_ai_actions_hint(user_id):
        quota_html += f"\n\n<i>{_actions_hint_text()}</i>"
        quota_md += f"\n\n_{_actions_hint_text()}_"
    # Пометка режима «программа атлету» — хвостом под каждым ответом, тем же
    # курсивом: тренер всегда видит, чей дневник сейчас читается.
    if client:
        quota_html += f"\n\n<i>{_client_banner(client)}</i>"
        quota_md += f"\n\n_{i18n.t('coach.ai_chat.banner', name=client['name'])}_"

    # reasoning_content едет в истории рядом с ответом — иначе следующий вопрос
    # отдаёт Гроку не тот префикс, что был закэширован, и платим по полной за все
    # одиннадцать тысяч токенов шапки. Ключа нет, когда модель размышлений не
    # вернула: пустое поле — это тоже изменение сообщения, и оно ломает префикс
    # так же, как отсутствующее.
    if wire_cell.get("messages"):
        # Фактическая история запроса — окно, уже нарезанное ступенькой в
        # ai_trainer (_step_trimmed_history) по границам ходов, чтобы
        # tool-сообщение не осталось без своего assistant(tool_calls). HISTORY_LIMIT тут не
        # применяем: он считает реплики, а здесь сообщений на ход бывает с
        # десяток, и обрезка по их числу рвала бы префикс на каждом ходе.
        history = wire_cell["messages"]
    else:
        # Колбэк не сработал — значит ход упал где-то до конца. Собираем пару
        # руками, как раньше: кэш на следующем вопросе промахнётся, зато
        # разговор не потеряется.
        assistant_entry: dict[str, Any] = {"role": "assistant", "content": answer}
        if reasoning_cell.get("text"):
            assistant_entry["reasoning_content"] = reasoning_cell["text"]
        history = (
            history
            + [
                {"role": "user", "content": history_question},
                assistant_entry,
            ]
        )[-HISTORY_LIMIT:]
    # Черновик один на пользователя: новое предложение затирает старое. Но
    # обычный ход без предложения не должен его стирать (A9) — иначе вопрос
    # вдогонку («сколько отдыхать между подходами?») тушит ещё живую кнопку
    # «✅ Добавить себе» под прошлым ответом, и она отвечает «уже неактуально».
    # Черновик по-прежнему пропадает — но только явно: по ai:prog:save или
    # ai:prog:drop, либо будучи заменённым новым предложением здесь же.
    if program_draft:
        # Повторная правка превью правки сохранённой программы: модель часто не
        # передаёт replaces_program второй раз — переносим из прошлого черновика.
        # Программа атлету правок сохранённого не знает вовсе.
        previous_draft = (await state.get_data()).get("ai_program_draft")
        if not program_draft.get("for_client"):
            program_draft.update(
                await ai_trainer.carry_over_replaces(user_id, previous_draft, dict(program_draft))
            )
        # 5.2: id в callback_data — то, чем кнопка под ЭТИМ ответом отличается
        # от кнопки под более старым. Случайный токен, а не счётчик в FSM:
        # счётчик не входил в _WORKOUT_SCAFFOLD_KEYS и гиб при каждом походе в
        # меню и при state.clear() после тренировки — обнулившись, он выдавал
        # новой программе id уже существующей кнопки, и та молча сохраняла не
        # ту программу, что показывала. Кнопки живут в чате вечно, поэтому id
        # обязан не повторяться никогда; 8 hex-символов спокойно влезают в
        # 64 байта callback_data.
        program_draft["id"] = secrets.token_hex(4)
        program_draft["created_at"] = db.now_iso()
        await state.update_data(ai_history=history, ai_program_draft=program_draft)
    else:
        await state.update_data(ai_history=history)

    # Предложенные действия живут до следующего предложения: в отличие от
    # черновика программы, «сделать не то» тут нечего — id стоит прямо в
    # callback_data кнопки, а необратимое всё равно проходит через экран
    # подтверждения. Стирать их на каждом ходе без действий нельзя по той же
    # причине, что и черновик: вопрос вдогонку тушил бы ещё живую кнопку под
    # прошлым ответом.
    if actions:
        actions = await _register_actions(state, actions)
        await state.update_data(ai_actions=actions)

    # Full, permanent log — separate from the live window above, which is capped
    # (and lost on a restart, unlike this). Lets the model pull it back via the
    # get_full_chat_history tool if a later question references it.
    # Разговор про атлета — не переписка тренера о себе: в вечный лог, который
    # тренер-модель потом поднимает о НЁМ, он не пишется.
    if not client:
        await db.add_ai_chat_message(user_id, "user", history_question)
        await db.add_ai_chat_message(user_id, "assistant", answer)
        # Читаемый журнал ходов для проверки качества (/aichats) — тот же, куда
        # пишет приложение. Разговор с моделью от него не зависит.
        await ai_chat_log.record_turn(
            user_id, source=ai_chat_log.SOURCE_BOT, question=history_question,
            answer=answer, wire=wire_cell.get("messages"), started_at=turn_started_at,
        )
    # И в ленту действий (/activity): вопрос там был всегда, ответ — нет, и
    # цепочка «спросил → нажал» читалась без середины.
    with suppress(Exception):
        await activity_log.record_ai_reply(user_id, answer)
        # Отдельной строкой — что под ответом встала программа с кнопкой. Иначе
        # «предложил, а человек не нажал» и «наговорил план текстом, кнопки не
        # было» читаются в ленте одинаково, а чинить их надо в разных местах.
        if program_draft:
            await activity_log.record_ai_program_offered(
                user_id, str(program_draft.get("name") or "")
            )

    reply_markup = await ai_keyboard(
        user_id,
        answer=answer,
        program_name=program_draft.get("name") if program_draft else None,
        draft_id=program_draft.get("id") if program_draft else None,
        actions=actions,
        client=client,
    )
    # Извинение повтора — только на экране: в истории и в логах ответ остаётся
    # ответом, иначе следующий ход тренер читал бы своё же «прости» как реплику.
    shown = f"{retry_prefix}\n\n{answer}" if retry_prefix else answer
    chunks = formatting.split_for_telegram(shown, TG_CHUNK)
    # Rich — только ради того, чего обычное сообщение передать не может:
    # таблицы и заголовка. Rich-сообщение Telegram рисует с воздухом между
    # абзацами, и обычный ответ тренера на три абзаца в такой вёрстке просто
    # раздувается на пол-экрана — поэтому ответ без таблицы и без заголовков
    # уходит обычным сообщением. А вот заголовок жирной строкой терялся среди
    # жирных названий упражнений, и длинный ответ из нескольких разделов
    # оставался без видимой структуры — ему rich нужен (заголовок самого
    # мелкого уровня, см. formatting.markdown_headings_for_rich).
    wants_rich = formatting.has_markdown_table(answer) or formatting.has_markdown_heading(answer)
    sent_rich = wants_rich and await _send_rich_answer(
        message, placeholder, chunks, quota_md, quota_html, reply_markup
    )
    if not sent_rich:
        await _send_html_answer(message, placeholder, chunks, quota_html, reply_markup)

    # Опросник — последним, уже под ответом: сначала человек читает, что тренер
    # понял из истории, и только потом получает первый вопрос отдельным
    # сообщением. Программа и опросник за один ход взаимоисключающи: если
    # тренер уже собрал план, спрашивать вводные поздно и незачем.
    await _deliver_setup(
        message, state, user_id,
        [] if program_draft else setup_questions,
        goal=setup_goal or history_question,
        scenario=scenario,
    )
    return answer


class RetryBlocked(Exception):
    """Повтор не состоялся до вызова модели: HARD-стоп по деньгам."""


class RetryBusy(Exception):
    """У атлета прямо сейчас в полёте другой вопрос тренеру."""


class _ChatScreen:
    """Чат атлета в форме Message — для хода, который начала не его реплика.

    Админский повтор (/ai_retry) отвечает в чужой чат: сообщения от атлета под
    рукой нет, а _handle_question ждёт форму Message (answer, answer_rich,
    reply, bot, chat). message_id — только идентификатор черновика стрима
    (_DraftStreamer), реакцию на него никто не ставит: user_id передан явно.
    """

    def __init__(self, bot, chat_id: int) -> None:
        self.bot = bot
        self.chat = SimpleNamespace(id=chat_id, type="private")
        self.from_user = None
        self.message_id = secrets.randbelow(2**31 - 2) + 1

    async def answer(self, text: str, **kwargs):
        return await self.bot.send_message(self.chat.id, text, **kwargs)

    async def reply(self, text: str, **kwargs):
        return await self.bot.send_message(self.chat.id, text, **kwargs)

    async def answer_rich(self, **kwargs):
        return await self.bot.send_rich_message(chat_id=self.chat.id, **kwargs)


async def retry_failed_question(bot, storage, user_id: int, question: str) -> str:
    """Ответить атлету на вопрос, на котором тренер сорвался, — обычным ходом.

    Тот же _handle_question, что у живого вопроса: история из FSM атлета
    (ключ его личного чата в общем хранилище), ai_trainer.ask с его user_id,
    цена в cost_events, ответ в ai_history, ai_chat_messages и ленту. Язык —
    из users.lang явно: апдейт пришёл от админа, и контекст выставлен под
    него. Квоту не списывает (см. retry_prefix). Вернёт текст ответа; любой
    сбой — исключением, атлету второй раз «не смог» не показывается.
    """
    if not _try_claim_busy(user_id):
        raise RetryBusy(user_id)
    try:
        state = FSMContext(
            storage=storage, key=StorageKey(bot_id=bot.id, chat_id=user_id, user_id=user_id)
        )
        user = await db.get_user(user_id)
        lang = (user["lang"] if user is not None else None) or i18n.DEFAULT_LANG
        with i18n.use_lang(lang):
            answer = await _handle_question(
                _ChatScreen(bot, user_id), state, question, history_question=question,
                user_id=user_id, retry_prefix=i18n.t("ai.screen.retry_prefix"),
            )
        if answer is None:
            raise RuntimeError("answer was not delivered")
        # Ответ лёг под кнопками тренера — следующая реплика атлета должна
        # уйти тренеру же. Чужое состояние (идёт тренировка) не трогаем.
        if await state.get_state() is None:
            await state.set_state(AITrainerFlow.chatting)
        return answer
    finally:
        _busy.discard(user_id)


# ---------- опросник перед сборкой программы (ask_setup_questions) ----------
#
# Решение «сколько кругов терпеть», «спросить ли цель первым вопросом» и
# «как собрать ответы в одно сообщение модели» — общее с REST `/v1`
# (api_v1_ai.py) и живёт в ai_setup_flow.py; здесь остаётся только экранная
# часть (FSM, отправка вопроса отдельным сообщением, кнопки).
SETUP_MAX_ROUNDS = ai_setup_flow.SETUP_MAX_ROUNDS
_setup_goal_question = ai_setup_flow.setup_goal_question
SETUP_GOAL_MARKERS = ai_setup_flow.SETUP_GOAL_MARKERS

# Подсказка под вопросом. Про «не знаю» сказано прямо и намеренно: без этого
# человек, который не может ответить, либо выдумывает число, либо застревает —
# а разобраться с «хз» и встречным вопросом умеет финальная сборка, ей эти
# ответы уедут как есть.
def _setup_hint_with_choices() -> str:
    return i18n.t("ai.screen.setup_hint_with_choices")


def _setup_hint_text_only() -> str:
    return i18n.t("ai.screen.setup_hint_text_only")


# Рамка, в которой ответы уезжают модели. Она же — единственное место, где
# решается «это ответ или встречный вопрос»: локально таких детекторов нет и не
# будет (в переписке люди не ставят вопросительных знаков, а «как получится» в
# ответ на «сколько времени» — нормальный ответ), а модель в финальном вызове
# видит и вопрос, и ответ, и всю историю разом.
#
# Без финальной строки про propose_program шаг закрывался пересказом: модель
# послушно называла дефолты («ставлю 60 мин на сессию, травм нет…») и на этом
# останавливалась. Человек отвечал на четыре вопроса и не получал ни состава,
# ни кнопки сохранения — весь опросник оказывался впустую.
def _setup_answers_frame() -> str:
    return i18n.t("ai.screen.setup_answers_frame")


# Уходит модели вместо третьего круга уточнений подряд (ai_setup_flow.setup_enough_text
# добавляет к этой рамке исходную цель, если она известна).
def _setup_enough_frame() -> str:
    return i18n.t("ai.screen.setup_enough_frame")


def _active_setup(data: dict) -> Optional[dict]:
    """Живой опросник из FSM — или None, если отвечать сейчас не на что.

    Между концом опросника и ответом тренера в `ai_setup` остаётся один только
    счётчик кругов (см. _finish_setup): вопросов там уже нет, и перехватывать
    сообщения пользователя он не должен — иначе следующая реплика уехала бы
    ответом в опросник, которого нет.
    """
    setup = data.get("ai_setup")
    if not isinstance(setup, dict):
        return None
    questions = setup.get("questions") or []
    if not questions or int(setup.get("idx") or 0) >= len(questions):
        return None
    return dict(setup)


def _setup_question_html(
    idx: int, total: int, question: str, has_choices: bool, answer: Optional[str] = None
) -> str:
    """Один вопрос отдельным сообщением: где мы в опроснике, сам вопрос и что дальше.

    Номер и «из скольки» — не украшение: человек должен видеть, что это не
    бесконечный допрос, а три-четыре тапа до программы.
    """
    head = i18n.t("ai.screen.question_header", idx=idx + 1, total=total)
    if answer is not None:
        return f"{head}\n\n{escape(question)}\n\n{escape(answer)}"
    hint = _setup_hint_with_choices() if has_choices else _setup_hint_text_only()
    return f"{head}\n\n{escape(question)}\n\n<i>{hint}</i>"


async def _show_setup_question(target: Message, state: FSMContext) -> None:
    """Отправить текущий вопрос опросника отдельным сообщением."""
    data = await state.get_data()
    setup = _active_setup(data)
    if setup is None:
        return
    idx = int(setup.get("idx") or 0)
    questions = setup["questions"]
    question = questions[idx]
    choices = question.get("choices") or []
    sent = await target.answer(
        _setup_question_html(idx, len(questions), question["question"], bool(choices)),
        parse_mode="HTML",
        reply_markup=keyboards.ai_setup_question_keyboard(idx, choices),
    )
    # id сообщения нужен, чтобы погасить его кнопки, когда на вопрос ответят
    # (в том числе текстом, а не тапом) — см. _close_setup_question.
    setup["msg_id"] = getattr(sent, "message_id", None)
    await state.update_data(ai_setup=setup)


async def _close_setup_question(bot, chat_id: int, setup: dict, tail: str) -> None:
    """Дописать в сообщение с вопросом то, что на него ответили, и снять кнопки.

    Без этого в истории чата остаётся ряд одинаковых живых кнопок под каждым
    отвеченным вопросом — а они в Telegram живут вечно и приглашают тапнуть
    ещё раз.
    """
    msg_id = setup.get("msg_id")
    if not msg_id:
        return
    idx = int(setup.get("idx") or 0)
    questions = setup.get("questions") or []
    if idx >= len(questions):
        return
    html = _setup_question_html(
        idx, len(questions), questions[idx]["question"], has_choices=False, answer=tail
    )
    with suppress(TelegramBadRequest, TelegramAPIError):
        await bot.edit_message_text(
            chat_id=chat_id, message_id=msg_id, text=html, parse_mode="HTML", reply_markup=None
        )


# Сборка ответов в одно сообщение модели — общая с REST `/v1` (см.
# ai_setup_flow.setup_answers_text, вызывается и оттуда, и из _finish_setup ниже).
_setup_answers_text = ai_setup_flow.setup_answers_text


# Ядро опросника (цель, дни, время, место, опыт, травмы) первым — общее с REST
# `/v1` (ai_setup_flow.questions_with_core).
_questions_with_core = ai_setup_flow.questions_with_core


async def _deliver_setup(
    message: Message,
    state: FSMContext,
    user_id: int,
    questions: list[dict],
    goal: str,
    scenario: Optional[str] = None,
) -> None:
    """Разложить собранный моделью опросник в FSM и показать первый вопрос.

    Сюда же стекаются все три исхода хода: опросника нет (круг закрыт), опросник
    есть (показываем), опросник есть, но круги кончились (уходим в сборку).

    `scenario` переживает круги ровно как `goal` — тот же приём (see ниже
    `previous_scenario or scenario`): он взят с самого первого хода
    (_start_ai_scenario), а на втором-третьем круге history_question — уже не
    исходная просьба, и передавать сюда None значило бы потерять метку сценария
    посередине опросника.
    """
    data = await state.get_data()
    stored = data.get("ai_setup")
    previous: dict = stored if isinstance(stored, dict) else {}
    rounds = int(previous.get("rounds") or 0)
    previous_goal = previous.get("goal")
    resolved_scenario = scenario or previous.get("scenario")

    if not questions:
        # Тренер ответил без нового опросника — цикл уточнений закрыт, и
        # счётчик кругов больше ничего не сторожит. Стереть его обязательно:
        # иначе следующая, уже совсем другая просьба собрать программу
        # упёрлась бы в потолок с первого же вопроса.
        if previous:
            await state.update_data(ai_setup=None)
        return

    if rounds > SETUP_MAX_ROUNDS:
        # Мы внутри принудительной сборки (см. ниже) — и тренер опять просит
        # уточнений. Тихо выбрасываем: ещё один заход по кругу человеку уже
        # ничего не даст, а текст ответа у него на экране есть.
        await state.update_data(ai_setup=None)
        return

    if rounds >= SETUP_MAX_ROUNDS:
        # Круги кончились. Счётчик уводим ЗА потолок до вызова модели — это и
        # есть тормоз рекурсии: опросник, который тренер соберёт в ответ на это
        # сообщение, попадёт в ветку выше и никого не спросит.
        await state.update_data(
            ai_setup={
                "rounds": rounds + 1,
                "goal": previous_goal,
                "goal_asked": bool(previous.get("goal_asked")),
                "scenario": resolved_scenario,
            }
        )
        text = _setup_enough_frame()
        if previous_goal:
            text = text + i18n.t("ai.screen.setup_original_goal", goal=previous_goal)
        # Этот ход тоже реально уходит собирать программу (_setup_enough_frame()
        # прямо требует вызвать propose_program) — поэтому тот же чек-лист, что
        # и у обычного _finish_setup, а не голое «тренер думает».
        await _handle_question(
            message, state, text, history_question=text, user_id=user_id,
            scenario=resolved_scenario,
            progress_stages=_program_progress_stages() if resolved_scenario == "program" else None,
        )
        return

    # Прошлый опросник мог остаться брошенным на середине — его вопрос висит в
    # чате с живыми кнопками. Сам тап по ним теперь безвреден (сверяется msg_id),
    # но кнопка, которая ничего не делает, — приглашение потыкать и решить, что
    # бот сломался. Гасим, дописав, чем всё кончилось. На втором круге сюда не
    # попадаем: там вопросы уже отвечены и в состоянии остался один счётчик.
    stale_questions = previous.get("questions") or []
    if stale_questions and int(previous.get("idx") or 0) < len(stale_questions):
        await _close_setup_question(
            message.bot, message.chat.id, previous, i18n.t("ai.screen.setup_cancelled")
        )
    # Программа атлету — вопросы про атлета, и профиль тренера тут ни при чём.
    goal_kwargs = {"for_client": True} if data.get("ai_client") else {}
    questions, goal_asked = await _questions_with_core(user_id, questions, previous, **goal_kwargs)
    await state.update_data(
        ai_setup={
            "questions": questions,
            "goal_asked": goal_asked,
            "answers": [],
            "idx": 0,
            # Исходная цель переживает круги: на втором заходе history_question
            # — это уже простыня с ответами первого, и подставлять её целью
            # значило бы вкладывать её саму в себя.
            "goal": previous_goal or goal,
            "rounds": rounds + 1,
            "scenario": resolved_scenario,
            # Сколько кругов подряд прошли без ответов — второй такой уходит
            # в сборку на дефолтах (ai_setup_flow.finish).
            "vague_rounds": int(previous.get("vague_rounds") or 0),
        }
    )
    await _show_setup_question(message, state)


async def _finish_setup(target: Message, state: FSMContext, user_id: int, setup: dict) -> None:
    """Опросник закончился — уходим за программой одним обычным вызовом модели.

    Это и есть самый долгий вызов всего сценария «Составить программу» — тот,
    что реально дёргает propose_program (опросник до этого момента модель ни
    разу не трогал, см. модульный докстринг файла с тестами опросника). Если
    сценарий помечен как «program» (см. _start_ai_scenario), placeholder крутит
    progress_ui вместо голого «тренер думает»; для остальных (в т.ч. «Тренировка
    на сегодня») поведение не меняется.
    """
    scenario = setup.get("scenario")
    # Текст модели и остаток состояния — общие с /v1 (ai_setup_flow.finish):
    # там же второй круг без ответов («да», «Sí» на всё) превращается в
    # «собирай на дефолтах», а ответы кнопками запоминаются для «Как в прошлый раз».
    text, residual = await ai_setup_flow.finish(
        user_id, setup, for_client=bool((await state.get_data()).get("ai_client")),
    )
    # Гасим опросник ДО вызова модели: тренер думает десятки секунд, и всё это
    # время человек может дописать ещё реплику — она обязана уехать вопросом, а
    # не ответом в опросник, которого уже нет. Счётчик кругов переживает: он и
    # есть потолок (см. SETUP_MAX_ROUNDS), а вопросов в нём не остаётся, так что
    # перехватывать сообщения он не будет (см. _active_setup).
    await state.update_data(ai_setup={**residual, "scenario": scenario})
    # В ai_history и в дневник переписки это уезжает как есть — человеческими
    # строчками «вопрос — ответ», а не служебным JSON: get_full_chat_history
    # читают и модель, и мы.
    await _handle_question(
        target, state, text, history_question=text, user_id=user_id,
        scenario=scenario,
        progress_stages=_program_progress_stages() if scenario == "program" else None,
    )


async def _record_setup_answer(
    target: Message, state: FSMContext, user_id: int, setup: dict, answer: str
) -> None:
    """Записать ответ на текущий вопрос и шагнуть дальше — или уйти в сборку.

    Модель тут не вызывается вовсе: весь опросник уже лежит в FSM, а квоту и
    ожидание «печатает…» стоит тратить один раз — на программу.
    """
    # None — «пропустил этот вопрос»: место в списке занимает, но ответом не
    # притворяется (см. _setup_answers_text). На «Как в прошлый раз» —
    # общий с /v1 разбор (ai_setup_flow.record_answer): «Поправить» вставляет
    # следом вопросы названных вводных, «да» словами — то же, что «Собирай так».
    ai_setup_flow.record_answer(setup, answer)
    await state.update_data(ai_setup=setup)
    if setup["idx"] < len(setup["questions"]):
        await _show_setup_question(target, state)
        return
    await _finish_setup(target, state, user_id, setup)


@router.callback_query(F.data.startswith("ai:qa:"))
async def ai_setup_choice(callback: CallbackQuery, state: FSMContext):
    """Тап по варианту ответа в опроснике перед сборкой программы.

    Индекс вопроса в callback_data сверяется с текущим: кнопки под прошлыми
    вопросами остаются в чате живыми, и тап по ним не должен записывать ответ
    не туда (см. keyboards.ai_setup_question_keyboard).
    """
    parts = callback.data.split(":")
    data = await state.get_data()
    setup = _active_setup(data)
    if setup is None:
        await callback.answer(
            i18n.t("ai.screen.setup_question_stale"), show_alert=True
        )
        return
    # Индекса мало: он совпадает и у вопроса из ПРОШЛОГО, брошенного опросника,
    # если тот остановился на том же шаге. Тап по такой кнопке (а она живёт в чате
    # вечно) записывался ответом в текущий опросник — молча и не тем вариантом,
    # который человек видел под пальцем. msg_id привязывает кнопки к конкретному
    # сообщению, а его мы и так храним, чтобы их гасить.
    if (
        len(parts) != 4
        or parts[2] != str(setup["idx"])
        or getattr(callback.message, "message_id", None) != setup.get("msg_id")
    ):
        await callback.answer(i18n.t("ai.screen.setup_answer_wrong_question"), show_alert=True)
        return
    choices = setup["questions"][setup["idx"]].get("choices") or []
    choice_index = int(parts[3]) if parts[3].isdigit() else -1
    if not 0 <= choice_index < len(choices):
        await callback.answer(i18n.t("ai.screen.setup_choice_not_found"), show_alert=True)
        return
    answer = choices[choice_index]

    user_id = callback.from_user.id
    last = setup["idx"] + 1 >= len(setup["questions"])
    # Бронь берём ДО записи ответа и только на последнем вопросе: за ним сразу
    # идёт настоящий вызов модели, а промежуточные шаги её не трогают вовсе.
    if last and not _try_claim_busy(user_id):
        await callback.answer(i18n.t("ai.screen.busy"), show_alert=True)
        return
    try:
        with suppress(TelegramBadRequest):
            await callback.answer()
        await _close_setup_question(callback.bot, callback.message.chat.id, setup, f"✅ {answer}")
        await _record_setup_answer(callback.message, state, user_id, setup, answer)
    finally:
        if last:
            _busy.discard(user_id)


@router.callback_query(F.data == "ai:qskip")
async def ai_setup_skip(callback: CallbackQuery, state: FSMContext):
    """«⏭ Пропустить» — пропустить ЭТОТ вопрос и шагнуть к следующему.

    Раньше кнопка обрывала опросник целиком, и пропустить один неудобный вопрос
    было нельзя — только все сразу. Пропустить всё по-прежнему можно, просто
    тапов столько же, сколько вопросов; зато выбор перестал быть «или отвечай на
    всё, или ни на что».

    Индекса вопроса в callback_data нет намеренно: кнопка означает одно и то же
    на любом шаге, а какой шаг текущий — знает состояние.
    """
    data = await state.get_data()
    setup = _active_setup(data)
    if setup is None:
        await callback.answer(
            i18n.t("ai.screen.setup_skip_stale"), show_alert=True
        )
        return
    user_id = callback.from_user.id
    last = int(setup.get("idx") or 0) + 1 >= len(setup.get("questions") or [])
    # Бронь — только на последнем шаге: за ним сразу идёт вызов модели, а
    # промежуточные пропуски её не трогают (как и промежуточные ответы).
    if last and not _try_claim_busy(user_id):
        await callback.answer(i18n.t("ai.screen.busy"), show_alert=True)
        return
    try:
        with suppress(TelegramBadRequest):
            await callback.answer(i18n.t("ai.screen.setup_skip_ack") if not last else i18n.t("ai.screen.setup_skip_ack_last"))
        await _close_setup_question(
            callback.bot, callback.message.chat.id, setup, i18n.t("ai.screen.setup_skipped_tail")
        )
        await _record_setup_answer(callback.message, state, user_id, setup, None)
    finally:
        if last:
            _busy.discard(user_id)


@router.message(AITrainerFlow.chatting, F.text)
async def ai_question(message: Message, state: FSMContext):
    question = (message.text or "").strip()
    if not question:
        return
    user_id = message.from_user.id

    # Диагностика к handlers/factcheck.py: пересланный пост должен уходить в
    # разбор, а не сюда, и фильтр там опирается ровно на forward_origin. На
    # проде пост из канала всё-таки попал в чат тренера — по логу не отличить,
    # не проставил ли Telegram признак пересылки или человек скопировал текст
    # руками. Одна строка в WARNING отвечает на это в следующий же раз.
    if message.forward_origin is not None:
        logger.warning(
            "Forwarded message reached the trainer chat past fact-check "
            "(origin=%s, length %s) — check handlers.factcheck filter",
            type(message.forward_origin).__name__, len(question),
        )

    # Опросник — ПЕРВЫМ делом, до брони и до квоты: пока он идёт, любой текст
    # человека это ответ на текущий вопрос, а не вопрос тренеру. Даже встречное
    # «а сколько вообще надо?» — гадать об этом локально мы не беремся, оно
    # уедет модели вместе с самим вопросом, и разберётся с ним финальная сборка
    # (см. _setup_answers_frame()).
    data = await state.get_data()

    # Ждём название упражнения к присланному ролику — значит этот текст ответ на
    # него, а не новый вопрос тренеру. Тот же приём, что и с опросником ниже:
    # перехват внутри хендлера по состоянию, а не отдельным фильтром.
    pending = data.get("aivid_pending")
    if pending:
        if not _try_claim_busy(user_id):
            await message.reply(i18n.t("ai.screen.busy"))
            return
        try:
            await state.update_data(aivid_pending=None)
            await _analyze_video_and_answer(
                message, state, user_id,
                file_id=pending["file_id"],
                mime_type=pending.get("mime_type") or "video/mp4",
                duration=pending.get("duration"),
                exercise_hint=question,
                caption=pending.get("caption") or "",
            )
        finally:
            _busy.discard(user_id)
        return

    setup = _active_setup(data)
    if setup is not None:
        last = setup["idx"] + 1 >= len(setup["questions"])
        if last and not _try_claim_busy(user_id):
            await message.reply(i18n.t("ai.screen.busy"))
            return
        try:
            await _close_setup_question(message.bot, message.chat.id, setup, f"✅ {question}")
            # Ответ уже вписан в сам вопрос — исходную реплику убираем, иначе в
            # чате он стоит дважды подряд. У ответа кнопкой такого дубля нет, и
            # тексту незачем выглядеть иначе.
            with suppress(TelegramBadRequest):
                await message.delete()
            await _record_setup_answer(message, state, user_id, setup, question)
        finally:
            if last:
                _busy.discard(user_id)
        return

    if not _try_claim_busy(user_id):
        await message.reply(i18n.t("ai.screen.busy"))
        return
    try:
        await _handle_question(message, state, question, history_question=question)
    finally:
        _busy.discard(user_id)


@router.message(AITrainerFlow.chatting, F.photo)
async def ai_photo_question(message: Message, state: FSMContext):
    user_id = message.from_user.id
    # Альбом: второе и следующие фото докладываются к первому, который уже
    # держит бронь и ждёт их, — а не отвечают «ещё думаю» и не теряются.
    album_key = (user_id, message.media_group_id) if message.media_group_id else None
    if album_key is not None and album_key in _albums:
        _albums[album_key].append(message)
        return
    # Claimed before the first await (the photo download below) — the previous
    # shape checked `_busy` here but only reserved it deep inside
    # _handle_question, leaving the whole download+dispatch window unguarded.
    if not _try_claim_busy(user_id):
        await message.reply(i18n.t("ai.screen.busy"))
        return
    photos = [message]
    if album_key is not None:
        _albums[album_key] = photos
        try:
            await asyncio.sleep(ALBUM_COLLECT_SECONDS)
        finally:
            _albums.pop(album_key, None)
    try:
        # Фото и видео — в своём чате тренера, не в программе атлету.
        client = (await state.get_data()).get("ai_client")
        if client:
            await message.reply(
                i18n.t("api.error.coach_client_mode"), reply_markup=await ai_keyboard(user_id, client=client),
            )
            return
        # Подпись альбома Telegram вешает на одно из фото — берём первую.
        caption = next((p.caption.strip() for p in photos if (p.caption or "").strip()), "")
        question = caption or _default_photo_question()

        if len(photos) > MAX_PHOTOS_PER_QUESTION:
            await message.reply(i18n.t("ai.screen.album_trimmed", max=MAX_PHOTOS_PER_QUESTION))
            photos = photos[:MAX_PHOTOS_PER_QUESTION]
        image_data_urls = []
        # file_id — чтобы тренер видел эти фото и на следующих вопросах
        # (ai_trainer.PHOTO_REFS_KEY); в ai_history ложится он, а не base64.
        file_ids = [getattr(p.photo[-1], "file_id", None) for p in photos]
        image_refs = [{"tg": fid} for fid in file_ids] if all(file_ids) else None
        for photo_message in photos:
            data_url = await _download_photo_as_data_url(photo_message)
            if data_url is None:
                await message.reply(
                    i18n.t("ai.screen.photo_too_big", mb=MAX_IMAGE_BYTES // (1024 * 1024))
                )
                return
            image_data_urls.append(data_url)
        image_data_url = image_data_urls[0] if len(image_data_urls) == 1 else image_data_urls

        history_question = (
            i18n.t("ai.screen.history_photo", caption=caption) if caption
            else i18n.t("ai.screen.history_photo_plain")
        )
        await _handle_question(
            message, state, question, history_question=history_question, image_data_url=image_data_url,
            image_refs=image_refs,
        )
    finally:
        _busy.discard(user_id)


def _default_video_question() -> str:
    return i18n.t("ai.screen.default_video_question")


# Сколько своих упражнений показать кнопками, когда спрашиваем «что это было».
# Список из db.list_user_exercises отсортирован по частоте использования, так что
# нужное почти всегда в первых строках, а длинная простыня в зале только мешает.
VIDEO_EXERCISE_CHOICES = 6


def _video_exercise_keyboard(names: list[str], page: int, total: int) -> InlineKeyboardMarkup:
    """Страница каталога + листалка.

    Имена уезжают не в callback_data, а в FSM: там кириллица, а у Telegram на
    callback_data 64 БАЙТА, и «Разгибания на трицепс в кроссовере» в них не
    влезет. По индексу же всегда влезает.
    """
    kb = InlineKeyboardBuilder()
    for i, name in enumerate(names):
        kb.button(text=name, callback_data=f"aivid:ex:{i}")
    kb.adjust(1)

    nav = InlineKeyboardBuilder()
    if page > 0:
        nav.button(text=keyboards.PAGE_PREV_TEXT(), callback_data=f"aivid:page:{page - 1}")
    if (page + 1) * VIDEO_EXERCISE_CHOICES < total:
        nav.button(text=keyboards.PAGE_NEXT_TEXT(), callback_data=f"aivid:page:{page + 1}")
    if nav.buttons:
        kb.attach(nav)
        nav.adjust(2)

    tail = InlineKeyboardBuilder()
    tail.button(text=i18n.t("ai.screen.video_no_name_button"), callback_data="aivid:skip")
    tail.adjust(1)
    kb.attach(tail)
    return kb.as_markup()


async def _video_exercise_page(user_id: int, page: int) -> tuple[list[str], int]:
    rows = await db.list_user_exercises(
        user_id, limit=VIDEO_EXERCISE_CHOICES, offset=page * VIDEO_EXERCISE_CHOICES
    )
    total = await db.count_user_exercises(user_id)
    return [r["display_name"] for r in rows], total


async def _exercise_from_caption(user_id: int, caption: str) -> Optional[str]:
    """Подпись к ролику → название упражнения, если оно там вообще есть.

    Живой провал: подпись «оцени технику» принимали ЗА НАЗВАНИЕ и уходили прямо
    в разбор мимо вопроса. Модель, получив «оцени технику» вместо движения,
    честно не нашла там упражнения, угадала становую и вернула среднюю
    уверенность — то есть ровно тот дорогой путь, ради отмены которого вопрос и
    заводили: разбор оплачен, полторы минуты потрачены, вопрос списан с квоты.

    Проверяем по каталогу самого атлета, а не по словарю ключевых слов: там
    лежат его собственные названия, включая переименованные и заведённые
    руками. Не нашли — значит подписи про упражнение не было, и надо спросить.
    """
    low = caption.casefold()
    best: Optional[str] = None
    for row in await db.list_user_exercises(user_id):
        name = row["display_name"]
        folded = name.casefold()
        # В обе стороны: подпись «румынская тяга» при упражнении «Румынская тяга
        # со штангой» и наоборот, короткое имя внутри длинной подписи.
        # Из нескольких совпадений берём самое длинное: «жим лёжа узким хватом»
        # точнее, чем «жим лёжа», а короткое совпадает всегда.
        matched = folded in low or low in folded
        if matched and (best is None or len(name) > len(best)):
            best = name
    return best


async def _analyze_video_and_answer(
    message: Message,
    state: FSMContext,
    user_id: int,
    *,
    file_id: str,
    mime_type: str,
    duration: Optional[int],
    exercise_hint: Optional[str],
    caption: str = "",
) -> None:
    """Скачать ролик, разобрать и ответить голосом тренера.

    Вынесено из хендлера, потому что путей сюда два: ролик с подписью разбирается
    сразу, а ролик без подписи — только после того, как атлет назовёт упражнение
    кнопкой. Скачиваем по file_id, а не по объекту из апдейта: между вопросом и
    ответом проходит время, и держать всё это в памяти незачем.
    """
    status = await message.answer(i18n.t("ai.screen.watching_video"))
    try:
        buf = await message.bot.download(file_id)
        # Упражнение из подписи или из кнопки — источник надёжнее глаз модели.
        # Живой провал: тягу штанги к поясу она приняла за становую и выдала три
        # классические ошибки становой, которых в кадре не было.
        analysis = await video_analysis.analyze(
            buf.read(), user_id,
            mime_type=mime_type,
            exercise_hint=exercise_hint,
        )
    except Exception:
        logger.exception("video download/analysis failed for user %s", user_id)
        analysis = None
    finally:
        with suppress(TelegramBadRequest):
            await status.delete()

    if analysis is None:
        await message.reply(i18n.t("ai.screen.video_analysis_failed"))
        return

    # Квота видео списана внутри video_analysis.analyze — за каждый состоявшийся
    # платный вызов, даже если разбор не получился (см. там же).

    asked = caption or (i18n.t("ai.screen.analyze_technique", hint=exercise_hint) if exercise_hint else "")
    question = asked or _default_video_question()
    history_question = (
        i18n.t("ai.screen.history_video", asked=asked) if asked
        else i18n.t("ai.screen.history_video_plain")
    )
    await _handle_question(
        message, state, question,
        history_question=history_question,
        video_context=video_analysis.to_context_block(analysis),
    )


@router.message(AITrainerFlow.chatting, F.video | F.video_note | F.animation)
async def ai_video_question(message: Message, state: FSMContext):
    """Ролик подхода → наблюдения от Qwen3-VL → ответ голосом тренера.

    Порядок проверок — от самой дешёвой к самой дорогой: сначала настройка, потом
    длина (её Telegram сообщает в апдейте, качать не нужно), потом дневная квота,
    и только под конец скачивание с разбором. Иначе за отказ платили бы трафиком.

    Упражнение спрашивается ДО разбора, а не после. Раньше модель угадывала его
    сама, и на неуверенной догадке тренер переспрашивал — но ролик к тому моменту
    был уже посмотрен и оплачен, а наблюдения собраны под чужое движение и
    переиспользовать их нельзя. Полторы минуты и три цента впустую, плюс списанный
    вопрос из дневной квоты за то, что бот не разобрался. Вопрос кнопками не стоит
    ни одного вызова модели.

    animation в фильтре обязателен: ролик БЕЗ АУДИОДОРОЖКИ Telegram отдаёт не как
    video, а как animation (в клиенте он подписан «GIF»), и снятое в зале видео
    сплошь такое — телефон часто пишет молча, да и пересланное без звука
    конвертируется. Без этой ветки такой ролик проваливался в общий fallback
    «Не понял», то есть фича молча не работала на самом частом входе.
    """
    user_id = message.from_user.id
    # Как и в фото-хендлере: занимаем до первого await, иначе два быстрых ролика
    # проедут вдвоём через окно скачивания и оба уйдут в модель.
    if not _try_claim_busy(user_id):
        await message.reply(i18n.t("ai.screen.busy"))
        return
    try:
        # Фото и видео — в своём чате тренера, не в программе атлету.
        client = (await state.get_data()).get("ai_client")
        if client:
            await message.reply(
                i18n.t("api.error.coach_client_mode"), reply_markup=await ai_keyboard(user_id, client=client),
            )
            return
        if not config.video_analysis_available():
            await message.reply(i18n.t("ai.screen.video_not_available_text"))
            return

        video = message.video or message.video_note or message.animation
        if video.duration and video.duration > config.MAX_VIDEO_SECONDS:
            await message.reply(
                i18n.t("ai.screen.video_too_long", seconds=config.MAX_VIDEO_SECONDS)
            )
            return

        # Дневная квота роликов и суточный потолок по деньгам — до скачивания:
        # ролик тянется из Telegram мегабайтами, и делать это ради отказа глупо.
        block = await ai_limits.check(user_id, ai_limits.KIND_VIDEO)
        if block is not None:
            logger.info("AI video blocked for user %s: %s", user_id, block.log)
            await ai_limits.reply(message, block, reply_markup=await ai_keyboard(user_id))
            # preview — свой аккаунт, ещё не нажавший «Понятно» сегодня: разбор
            # всё равно идёт, предупреждение не отменяет ролик, который его
            # вызвал (иначе «Понятно» снимало бы лимит только на будущее, а
            # присланное видео пришлось бы слать заново).
            if not block.preview:
                return

        # Разбор ролика сам по себе платный (video_analysis.analyze), а ответ на
        # него дальше идёт через _handle_question — которая накрыта своей же
        # квотой вопросов и списывает её ТОЛЬКО при готовом ответе. Раньше эта
        # квота проверялась именно там, то есть уже ПОСЛЕ скачивания и разбора:
        # видео с исчерпанной квотой вопросов всё равно оплачивалось целиком, а
        # честный отказ приходил только на последнем шаге. Проверяем обе квоты
        # здесь, до единого байта трафика.
        block = await ai_limits.check(user_id, ai_limits.KIND_QUESTION)
        if block is not None and not block.preview:
            # preview (свой аккаунт) не роняет разбор — предупреждение о квоте
            # вопросов покажет _handle_question, который этой квотой и владеет;
            # здесь держим только настоящий блок, чтобы не платить за разбор
            # ролика, ответ на который всё равно не уйдёт.
            logger.info("AI video blocked (question quota) for user %s: %s", user_id, block.log)
            await ai_limits.reply(message, block, reply_markup=await ai_keyboard(user_id))
            return

        if video.file_size and video.file_size > config.MAX_VIDEO_BYTES:
            await message.reply(
                i18n.t("ai.screen.video_too_heavy", mb=config.MAX_VIDEO_BYTES // (1024 * 1024))
            )
            return

        caption = (message.caption or "").strip()
        mime_type = getattr(video, "mime_type", None) or "video/mp4"

        # Подпись — это не обязательно название. «Оцени технику» раньше уезжало
        # в разбор как упражнение и отменяло весь вопрос; название засчитываем
        # только когда оно и правда есть в каталоге атлета.
        named = await _exercise_from_caption(user_id, caption) if caption else None
        if named:
            await _analyze_video_and_answer(
                message, state, user_id,
                file_id=video.file_id, mime_type=mime_type, duration=video.duration,
                exercise_hint=named, caption=caption,
            )
            return

        names, total = await _video_exercise_page(user_id, 0)
        await state.update_data(
            aivid_pending={
                "file_id": video.file_id,
                "mime_type": mime_type,
                "duration": video.duration,
                "names": names,
                "page": 0,
                # Подпись не теряем: «оцени технику» это вопрос человека, и он
                # должен доехать до тренера вместе с разбором.
                "caption": caption,
            }
        )
        await message.reply(
            i18n.t("ai.screen.video_ask_exercise"),
            reply_markup=_video_exercise_keyboard(names, 0, total),
        )
    finally:
        _busy.discard(user_id)


@router.callback_query(AITrainerFlow.chatting, F.data.startswith("aivid:"))
async def ai_video_exercise_chosen(callback: CallbackQuery, state: FSMContext):
    """Атлет назвал упражнение — теперь можно смотреть ролик."""
    user_id = callback.from_user.id
    data = await state.get_data()
    pending = data.get("aivid_pending")
    if not pending:
        await callback.answer(i18n.t("ai.screen.video_lost"), show_alert=True)
        return
    choice = callback.data.split(":", 2)[-1]

    # Листание каталога ролик не трогает и замок не занимает — это ещё вопрос,
    # а не ответ.
    if callback.data.startswith("aivid:page:"):
        await callback.answer()
        page = max(0, int(choice) if choice.isdigit() else 0)
        names, total = await _video_exercise_page(user_id, page)
        pending["names"] = names
        pending["page"] = page
        await state.update_data(aivid_pending=pending)
        with suppress(TelegramBadRequest):
            await callback.message.edit_reply_markup(
                reply_markup=_video_exercise_keyboard(names, page, total)
            )
        return

    if not _try_claim_busy(user_id):
        await callback.answer(i18n.t("ai.screen.busy"))
        return
    try:
        await callback.answer()
        names = pending.get("names") or []
        exercise = None
        if choice != "skip":
            try:
                exercise = names[int(choice)]
            except (ValueError, IndexError):
                exercise = None
        await state.update_data(aivid_pending=None)
        with suppress(TelegramBadRequest):
            await callback.message.edit_reply_markup(reply_markup=None)
        await _analyze_video_and_answer(
            callback.message, state, user_id,
            file_id=pending["file_id"],
            mime_type=pending.get("mime_type") or "video/mp4",
            duration=pending.get("duration"),
            exercise_hint=exercise,
            caption=pending.get("caption") or "",
        )
    finally:
        _busy.discard(user_id)


async def _download_voice_as_file(message: Message):
    voice = message.voice
    if voice.file_size and voice.file_size > MAX_VOICE_BYTES:
        return None
    buf = await message.bot.download(voice)
    buf.name = "voice.ogg"
    return buf


@router.message(AITrainerFlow.chatting, F.voice)
async def ai_voice_question(message: Message, state: FSMContext):
    user_id = message.from_user.id
    if not _try_claim_busy(user_id):
        await message.reply(i18n.t("ai.screen.busy"))
        return
    try:
        if not ai_trainer.is_voice_configured():
            await message.reply(i18n.t("ai.screen.voice_not_configured"))
            return
        if message.voice.duration and message.voice.duration > MAX_VOICE_SECONDS:
            await message.reply(i18n.t("ai.screen.voice_too_long"))
            return

        # Квота — ДО расшифровки, а не после. Раньше проверка стояла глубже, уже
        # в _handle_question: человек с выбранной квотой ответа не получал, но
        # каждое голосовое всё равно уезжало в распознавание и стоило нам своих
        # $0.006 — платный вызов без единого шанса дойти до ответа.
        # Сначала голос (его квота и HARD-стоп по деньгам — расшифровка стоит
        # денег сама по себе), потом вопрос.
        for kind in (ai_limits.KIND_VOICE, ai_limits.KIND_QUESTION):
            block = await ai_limits.check(user_id, kind)
            if block is not None:
                logger.info("AI voice blocked for user %s: %s", user_id, block.log)
                await ai_limits.reply(message, block, reply_markup=await ai_keyboard(user_id))
                # preview — свой аккаунт, ещё не нажавший «Понятно» сегодня:
                # расшифровка и ответ всё равно идут, см. тот же комментарий у
                # video-хендлера чуть выше по файлу.
                if not block.preview:
                    return

        voice_file = await _download_voice_as_file(message)
        if voice_file is None:
            await message.reply(
                i18n.t("ai.screen.voice_too_big", mb=MAX_VOICE_BYTES // (1024 * 1024))
            )
            return

        try:
            question = await ai_trainer.transcribe_voice(
                voice_file, user_id, duration_seconds=message.voice.duration
            )
        except Exception:
            logger.exception("AI trainer voice transcription failed for user %s", user_id)
            await message.reply(i18n.t("ai.screen.voice_transcribe_failed"))
            return

        if not question:
            await message.reply(i18n.t("ai.screen.voice_empty"))
            return

        # Echo what was heard: on a misheard question the answer otherwise looks
        # like the trainer hallucinating, with nothing pointing at the
        # transcription. Set logging already does this ("🎙 Записал: …").
        await message.reply(f"🎙 <i>{escape(question)}</i>", parse_mode="HTML")
        await _handle_question(message, state, question, history_question=question, question_kind="voice")
    finally:
        _busy.discard(user_id)
