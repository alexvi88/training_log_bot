"""Дневные потолки AI: одна точка, где решается «этот дорогой шаг делаем или нет».

Раньше решение было размазано по местам вызова: квота вопросов проверялась в
хендлере, поисковая — внутри `ai_trainer.ask`, видео — в третьем месте, а
дневник питания не проверялся вовсе. Пока лимит был один на всех и один вид, это
работало; как только их стало пять, разъезжаться начало предсказуемо — новый
платный вызов просто забывали накрыть.

Что здесь решается:

1. **Личные квоты** — сколько вопросов, поисков, видео, голосовых и импортов в сутки
   можно одному человеку (config.AI_*_DAILY_LIMIT). Считаются по календарным
   суткам ПОЛЬЗОВАТЕЛЯ (db._quota_day): квота, которая обнуляется посреди
   вечерней тренировки, выглядит произвольной.

2. **Общий потолок поисков** — тот же счёт, но на всех сразу, по UTC.

3. **Потолок по деньгам** — две ступени, SOFT и HARD (см. config). Личные квоты
   умножаются на число пришедших, этот — нет. Считает доллары, а не запросы:
   цена вопроса гуляет от $0.015 до $0.23 в зависимости от кэша и живого поиска
   (LLM_COSTS.md), так что число запросов о расходе не говорит почти ничего.

4. **Режим предупреждений для своих** (config.limit_preview_ids) — на своих
   аккаунтах лимит не запирает вообще ничего: первый раз за сутки показывается
   предупреждением с кнопкой «Понятно» и текстом, который в этот момент увидел
   бы обычный атлет, а сам шаг (вопрос, видео, голосовое) при этом всё равно
   выполняется — «Понятно» лишь молчит предупреждение до конца суток, а не
   разблокирует что-то, что стояло. Так видно, КОГДА обычный человек впервые
   упёрся, и при этом бота можно смотреть дальше в тот же день без единого
   повторного действия. Единственное исключение — HARD-стоп по деньгам: он
   держит всех.

Точка входа одна — `check(user_id, kind)`. Вернула None — шаг разрешён.
"""

import datetime as dt
import logging
import time
from dataclasses import dataclass
from typing import Optional

import config
import db
import i18n
import keyboards

logger = logging.getLogger(__name__)

KIND_QUESTION = "question"
KIND_SEARCH = "search"
KIND_SEARCH_GLOBAL = "search_global"
KIND_VIDEO = "video"
KIND_VOICE = "voice"
KIND_IMPORT = "import"
# «Похоже, это дубль» (exercise_duplicates.py): модель сверяет своё упражнение
# с коротким списком каталога, когда бесплатный резолвер не уверен. Отказ
# молчит — атлет получает подсказки резолвера, ошибки не видит.
KIND_MERGE_SUGGEST = "merge_suggest"
# «Спросить тренера, что это» (search_ask.py): запрос поиска, которого нет в
# каталоге, — только по нажатию, ответ общий на всех в кэше. Отказ — «не
# подскажу» на экране, без текста лимита.
KIND_SEARCH_ASK = "search_ask"
# «Ты через 2 года» (future_you.py): картинка прогноза. Самый дорогой одиночный
# шаг — SOFT-потолок по деньгам выключает его первым (_EXTRAS).
KIND_FUTURE = "future"
# «Оценка формы» (physique_check.py): Luna смотрит фото — дёшево, SOFT не трогает.
KIND_PHYSIQUE = "physique"
# Не вид лимита для check(): счётчик провальных разборов видео (после ответа
# провайдера), по нему check(KIND_VIDEO) отказывает с отдельным текстом.
KIND_VIDEO_FAIL = "video_fail"
KIND_SPEND_SOFT = "spend_soft"
KIND_SPEND_HARD = "spend_hard"

# Дорогие необязательные шаги: их SOFT-потолок выключает первыми, оставляя
# тренера на связи. Вопрос сюда не входит намеренно — он и есть продукт.
_EXTRAS = (KIND_SEARCH, KIND_SEARCH_GLOBAL, KIND_VIDEO, KIND_FUTURE)

# Виды, которые SOFT не выключает (голос — способ логировать подходы, импорт —
# разовый переезд), но HARD-стоп по деньгам держит так же, как вопрос.
_HARD_ONLY = (KIND_QUESTION, KIND_VOICE, KIND_IMPORT, KIND_MERGE_SUGGEST, KIND_SEARCH_ASK, KIND_PHYSIQUE)

# Счётчики этих видов живут в общей таблице db.ai_usage (по виду в ключе).
_GENERIC_USAGE = {
    KIND_VOICE: lambda: config.AI_VOICE_DAILY_LIMIT,
    KIND_IMPORT: lambda: config.AI_IMPORT_DAILY_LIMIT,
    KIND_MERGE_SUGGEST: lambda: config.AI_MERGE_SUGGEST_DAILY_LIMIT,
    KIND_SEARCH_ASK: lambda: config.AI_SEARCH_ASK_DAILY_LIMIT,
    KIND_FUTURE: lambda: config.AI_FUTURE_DAILY_LIMIT,
    KIND_PHYSIQUE: lambda: config.AI_PHYSIQUE_DAILY_LIMIT,
}


@dataclass
class Block:
    """Почему шаг не состоялся — и что показать человеку.

    kind — вид лимита, он же ключ расписки «Понятно» (db.ai_limit_ack).
    log — строка для лога и для поля search_outcome, всегда есть.
    user_text — что показать атлету. None у поисковых: человек не просил
        лезть в сеть и не должен читать про отменённый шаг, он просто получает
        ответ без свежести.
    preview — это свой аккаунт, ещё не нажавший «Понятно» сегодня: предупреждение
        показывается ВМЕСТЕ с шагом, а не вместо него — сам шаг вызывающая
        сторона обязана выполнить как обычно, просто заодно показав, что увидел
        бы обычный атлет. Раньше preview останавливал текущий шаг наравне с
        настоящим отказом, и «Понятно» снимало лимит только на будущее — то, что
        уже отправили (вопрос, видео, голосовое), приходилось слать заново.
    """

    kind: str
    log: str
    user_text: Optional[str] = None
    preview: bool = False


# --- расход за сутки -------------------------------------------------------
#
# Сумма считается агрегатом по cost_events и нужна перед каждым дорогим шагом,
# поэтому держим её недолгим кэшем (config.AI_COST_CACHE_SECONDS). Плата за кэш —
# «перелёт» потолка на минуту расходов; при нашей скорости это центы, а без кэша
# каждый вопрос тащил бы за собой лишний запрос к базе.
_cached: Optional[tuple[str, float, float]] = None  # (сутки UTC, сумма, monotonic)


def reset_cache() -> None:
    """Забыть посчитанное — для тестов и для ручного «пересчитай сейчас»."""
    global _cached
    _cached = None
    _warned_on.clear()


async def daily_spend_usd() -> float:
    """Сколько денег стоили текущие сутки. Не смогли посчитать — считаем, что ноль.

    Пропускать вперёд при сломанном счёте — сознательный выбор. Потолок здесь
    страхует от разорения, а не охраняет вход: развернись эта ошибка в отказ, и
    любой сбой базы выключал бы тренера всем сразу, молча и до починки. Обратная
    цена — сутки без страховки — видна в логе и в ночном отчёте.

    Не кэшируем ноль, полученный из ошибки: иначе одна неудачная попытка гасила
    бы потолок на всю минуту кэша.
    """
    global _cached
    today = db._utc_day()
    if _cached is not None:
        day, spend, at = _cached
        if day == today and time.monotonic() - at < config.AI_COST_CACHE_SECONDS:
            return spend
    try:
        spend = await db.get_cost_total_usd(today)
    except Exception:
        logger.exception("не смог посчитать расход за сутки — потолок сегодня не держит")
        return 0.0
    _cached = (today, spend, time.monotonic())
    return spend


async def spend_level() -> Optional[str]:
    """None / KIND_SPEND_SOFT / KIND_SPEND_HARD — до какой ступени доехали сутки.

    Ноль или отрицательное значение потолка выключает ступень: снять потолок на
    время должно быть можно переменной окружения, не выкатывая код.
    """
    spend = await daily_spend_usd()
    hard = config.AI_DAILY_COST_HARD_STOP_USD
    soft = config.AI_DAILY_COST_SOFT_CAP_USD
    if hard > 0 and spend >= hard:
        return KIND_SPEND_HARD
    if soft > 0 and spend >= soft:
        return KIND_SPEND_SOFT
    return None


# --- тексты ----------------------------------------------------------------
#
# Голосом тренера (TONE_OF_VOICE.md): что случилось и что делать дальше. Про
# доллары, потолки и модели атлет не читает — это наша кухня, а не его дело.

def _hard_stop_text() -> str:
    return i18n.t("limit.spend_hard")


def _question_limit_text() -> str:
    return i18n.t("limit.question")


def __getattr__(name: str):
    """PEP 562: handlers/ai_trainer.py (в этом проходе локализации не наш файл,
    см. ответ задачи) читает `ai_limits.QUESTION_LIMIT_TEXT` как готовую строку.
    Плоская модульная константа посчитала бы её ровно один раз, на языке,
    который был текущим в момент импорта процесса, — и дальше не менялась бы
    ни для одного пользователя (тот же капкан, что в keyboards._Lazy). Здесь
    каждое обращение пересчитывает строку в языке ТЕКУЩЕГО запроса.
    """
    if name == "QUESTION_LIMIT_TEXT":
        return _question_limit_text()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def _video_text(reason: str) -> str:
    if reason == KIND_VIDEO_FAIL:
        return i18n.t("limit.video.failed")
    if reason == KIND_VIDEO:
        return i18n.t("limit.video.exact", n=config.AI_VIDEO_DAILY_LIMIT)
    return i18n.t("limit.video.generic")


def _voice_text(reason: str) -> str:
    if reason == KIND_VOICE:
        return i18n.t("limit.voice.exact", n=config.AI_VOICE_DAILY_LIMIT)
    return i18n.t("limit.voice.generic")


def _import_text(reason: str) -> str:
    if reason == KIND_IMPORT:
        return i18n.t("limit.import.exact", n=config.AI_IMPORT_DAILY_LIMIT)
    return i18n.t("limit.import.generic")


def _future_text(reason: str) -> str:
    if reason == KIND_FUTURE:
        return i18n.t("limit.future.exact", n=config.AI_FUTURE_DAILY_LIMIT)
    return i18n.t("limit.future.generic")


def _physique_text(reason: str) -> str:
    if reason == KIND_PHYSIQUE:
        return i18n.t("limit.physique.exact", n=config.AI_PHYSIQUE_DAILY_LIMIT)
    return i18n.t("limit.physique.generic")


def _user_text(kind: str, reason: str) -> Optional[str]:
    """reason — из-за чего блок: сам вид лимита или ступень по деньгам."""
    if reason == KIND_SPEND_HARD:
        return _hard_stop_text()
    if kind == KIND_VOICE:
        return _voice_text(reason)
    if kind == KIND_IMPORT:
        return _import_text(reason)
    if kind == KIND_QUESTION:
        return _question_limit_text()
    if kind == KIND_VIDEO:
        return _video_text(reason)
    if kind == KIND_FUTURE:
        return _future_text(reason)
    if kind == KIND_PHYSIQUE:
        return _physique_text(reason)
    # Поисковые: молча отвечаем без свежести.
    return None


_KIND_TITLE_KEYS = {
    KIND_QUESTION: "limit.preview.kind.question",
    KIND_SEARCH: "limit.preview.kind.search",
    KIND_SEARCH_GLOBAL: "limit.preview.kind.search_global",
    KIND_VIDEO: "limit.preview.kind.video",
    KIND_VOICE: "limit.preview.kind.voice",
    KIND_IMPORT: "limit.preview.kind.import",
    KIND_FUTURE: "limit.preview.kind.future",
    KIND_PHYSIQUE: "limit.preview.kind.physique",
    KIND_SPEND_SOFT: "limit.preview.kind.spend_soft",
    KIND_SPEND_HARD: "limit.preview.kind.spend_hard",
}


def preview_text(block: Block, spend: float) -> str:
    """Что видит свой аккаунт вместо отказа.

    Капс — заголовком, как и положено (TONE_OF_VOICE.md): дальше идёт проза.
    Показываем ровно ту фразу, которую в эту секунду прочитал бы обычный
    атлет, — ради этого всё и затевалось: понять, КОГДА и КАКИМ текстом лимит
    встречает человека из поста. Свой аккаунт видит эту симуляцию на своём
    языке (i18n.t по языку ТЕКУЩЕГО запроса), а не жёстко по-русски — иначе
    английский атлет-разработчик проверял бы английскую ветку русским текстом.
    """
    kind_key = _KIND_TITLE_KEYS.get(block.kind)
    kind_title = i18n.t(kind_key) if kind_key else block.kind
    lines = [
        i18n.t("limit.preview.title", kind=kind_title),
        "",
        i18n.t("limit.preview.spend", spend=f"{spend:.2f}"),
    ]
    if block.user_text:
        lines += ["", i18n.t("limit.preview.shown"), i18n.t("limit.preview.quoted", text=block.user_text)]
    else:
        lines += ["", i18n.t("limit.preview.silent")]
    lines += ["", i18n.t("limit.preview.tail")]
    return "\n".join(lines)


# --- собственно решение ----------------------------------------------------


async def _exhausted(user_id: int, kind: str) -> Optional[str]:
    """Личная (или общая) квота этого вида кончилась? Вернёт строку для лога."""
    if kind == KIND_QUESTION:
        used = await db.get_ai_question_count_today(user_id)
        limit = config.AI_QUESTION_DAILY_LIMIT
    elif kind == KIND_SEARCH:
        used = await db.get_ai_search_count_today(user_id)
        limit = config.AI_SEARCH_DAILY_LIMIT
    elif kind == KIND_SEARCH_GLOBAL:
        used = await db.get_ai_search_count_global()
        limit = config.AI_SEARCH_GLOBAL_DAILY_LIMIT
    elif kind == KIND_VIDEO:
        used = await db.get_ai_video_count_today(user_id)
        limit = config.AI_VIDEO_DAILY_LIMIT
    elif kind in _GENERIC_USAGE:
        used = await db.get_ai_usage_today(user_id, kind)
        limit = _GENERIC_USAGE[kind]()
    else:
        return None
    if limit > 0 and used >= limit:
        return f"{kind}: {used} из {limit} за сутки"
    return None


_warned_on: dict[str, str] = {}  # вид → сутки UTC, за которые warning уже писали


def _warn_once_a_day(key: str, message: str, *args) -> None:
    """HARD-стоп проверяется на каждый платный шаг — warning на каждый превратил бы
    лог (и тревоги из лога) в поток. Раз в сутки на вид."""
    day = db._utc_day()
    if _warned_on.get(key) == day:
        logger.info(message, *args)
        return
    _warned_on[key] = day
    logger.warning(message, *args)


async def ack_day(user_id: int, kind: str) -> str:
    """Сутки, за которые действует расписка «Понятно».

    Общий потолок поисков и деньги живут по UTC (счёт от провайдера), остальное
    — по календарным суткам пользователя. Расписка обязана жить по тем же часам,
    что и лимит, иначе она погаснет раньше или позже него.
    """
    if kind in (KIND_SEARCH_GLOBAL, KIND_SPEND_SOFT, KIND_SPEND_HARD):
        return db._utc_day()
    return await db._quota_day(user_id)


async def resets_at(user_id: int, kind: str) -> dt.datetime:
    """Когда счётчик этого вида обнулится: ближайшая полночь тех же суток, что и лимит.

    Часы те же, что у `ack_day` и `db._quota_day`: общий потолок поисков и деньги —
    полночь по UTC, остальное — полночь по смещению пользователя (`users.tz_offset`,
    целые часы). Возвращает aware-UTC, чтобы клиент сам показал время в поясе телефона.
    """
    now = dt.datetime.now(dt.timezone.utc)
    if kind in (KIND_SEARCH_GLOBAL, KIND_SPEND_SOFT, KIND_SPEND_HARD):
        offset = 0
    else:
        offset = await db.user_tz_offset(user_id)
    local_now = now + dt.timedelta(hours=offset)
    next_midnight = (local_now + dt.timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    return next_midnight - dt.timedelta(hours=offset)


async def quota_exempt(user_id: int) -> bool:
    """Личные суточные квоты не держит: свои аккаунты (ADMIN_ID, TEST_USER_ID),
    аккаунт прогонов и демо ревьюеров каталогов коннекторов (catalog_demo.py:
    ревьюер гоняет инструменты подряд, и упереться в квоту посреди проверки —
    значит завернуть заявку). Своим раньше показывалось предупреждение с
    «Понятно» — но только в боте: в приложении экрана для него нет, и админ
    упирался в настоящий отказ. Потолки по деньгам (SOFT/HARD) держат все."""
    return (
        user_id in config.limit_preview_ids()
        or await db.is_walk_demo(user_id)
        or await db.is_catalog_demo(user_id)
    )


async def check(user_id: int, kind: str) -> Optional[Block]:
    """Делаем этот шаг или нет. None — делаем.

    Порядок важен: деньги смотрим раньше личной квоты. Человек, у которого своя
    квота ещё не выбрана, всё равно не должен запускать дорогой шаг в сутки,
    когда общий счёт уже перевалил за потолок, — иначе потолок держит только
    самых активных, то есть никого.
    """
    reason = None
    level = await spend_level()
    if level == KIND_SPEND_HARD and kind in _HARD_ONLY:
        # Единственный лимит, который не пропускает никого, включая свои
        # аккаунты: стоп-кран, который можно проехать, стоп-краном не является.
        spend = await daily_spend_usd()
        _warn_once_a_day(kind, "AI hard stop: за сутки ~$%.2f, тренер молчит до полуночи UTC", spend)
        return Block(kind=KIND_SPEND_HARD, log=f"spend_hard: ~${spend:.2f}", user_text=_hard_stop_text())
    if level is not None and kind in _EXTRAS:
        # HARD включает в себя SOFT: до вопросов дело дошло, значит и дорогие
        # шаги давно выключены.
        reason = level
    if reason is None:
        exhausted = await _exhausted(user_id, kind)
        reason = kind
        if exhausted is None and kind == KIND_VIDEO:
            # Мягкий счётчик провальных разборов (config.AI_VIDEO_FAIL_DAILY_LIMIT):
            # деньги за них уже ушли, а основная квота их не считает.
            failed = await db.get_ai_usage_today(user_id, KIND_VIDEO_FAIL)
            limit = config.AI_VIDEO_FAIL_DAILY_LIMIT
            if limit > 0 and failed >= limit:
                exhausted = f"{KIND_VIDEO_FAIL}: {failed} из {limit} за сутки"
                reason = KIND_VIDEO_FAIL
        if exhausted is None:
            return None
        log = exhausted
    else:
        log = f"{reason}: за сутки ~${await daily_spend_usd():.2f}"

    if reason == kind and await quota_exempt(user_id):
        # Аккаунт прогонов (скриншоты, сравнение моделей в ai-compare.yml):
        # один прогон — десятки вопросов подряд, и личная суточная квота
        # обрывала его на втором. Личные квоты он не держит; SOFT и HARD по
        # деньгам — держит, как все (reason тогда не равен kind).
        logger.info("limit %s skipped: own or run account %s (%s)", kind, user_id, log)
        return None
    block = Block(kind=kind, log=log, user_text=_user_text(kind, reason))
    if reason == KIND_SPEND_HARD:
        # HARD-стоп не пропускает никого и никакой «Понятно» (расписка могла
        # остаться от квоты или SOFT того же вида): стоп-кран, который можно
        # проехать по старой расписке, стоп-краном не является.
        return block
    if user_id in config.limit_preview_ids():
        if await db.has_limit_ack(user_id, kind, await ack_day(user_id, kind)):
            logger.info("limit %s пропущен: свой аккаунт %s уже нажал «Понятно»", kind, user_id)
            return None
        block.preview = True
    return block


async def hard_stop_block() -> Optional[Block]:
    """HARD-стоп по деньгам сам по себе — для платных входов без своей личной квоты.

    `check()` умеет накрывать HARD-стопом только `kind == KIND_QUESTION` (см. её
    докстринг): у остальных дорогих шагов есть личная квота, через которую HARD
    неявно протекает (см. `_EXTRAS`). Кнопка «комментарий тренера» под карточкой
    тренировки — не то и не другое: отдельной квоты у неё нет и заводить новую
    ради одной кнопки не стоит, а деньги эта кнопка тратит настоящие. Отсюда
    отдельная функция: тот же HARD-стоп, что видит вопрос, без личной квоты и без
    режима предупреждений для своих (SOFT и preview этот вход не трогают —
    экономия дешёвых шагов не про кнопку, у которой и так есть замок на два тапа).
    """
    level = await spend_level()
    if level != KIND_SPEND_HARD:
        return None
    spend = await daily_spend_usd()
    _warn_once_a_day(
        "no_quota", "AI hard stop: за сутки ~$%.2f, платный шаг без личной квоты пропущен", spend
    )
    return Block(kind=KIND_SPEND_HARD, log=f"spend_hard: ~${spend:.2f}", user_text=_hard_stop_text())


async def record_ack(user_id: int, kind: str) -> None:
    await db.record_limit_ack(user_id, kind, await ack_day(user_id, kind))


async def reply(message, block: Block, *, reply_markup=None) -> None:
    """Показать отказ (или предупреждение своим) — одинаково во всех местах.

    Хендлеры отличаются только клавиатурой под обычным отказом: из чата тренера
    без кнопок оставался бы один выход через нижнее меню. У предупреждения
    клавиатура своя — кнопка «Понятно».
    """
    if block.preview:
        await message.reply(
            preview_text(block, await daily_spend_usd()),
            reply_markup=keyboards.limit_ack_keyboard(block.kind),
        )
        return
    if block.user_text:
        await message.reply(block.user_text, reply_markup=reply_markup)
