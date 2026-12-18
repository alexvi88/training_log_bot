"""Daily engagement pushes: signal detection + delivery, in the 'Привет Атлет' voice.

See PUSH_IDEAS.md for the full rationale. Short version: a push only earns its
slot when the signal fires while the user isn't in the app — so this module
never touches anything that's already visible in a just-finished workout
screen (that's `handlers/workout.py`'s job). Priority order below (first
match wins, at most one push per user per day):

  1. Серия: рубеж    — Tuesdays only (streak as of Monday), milestone hit (celebration)
  2. Серия на кону   — weekend only, a running week-streak about to break
  3. Пропуск         — exact day-since-last-workout milestones (jabs live here)
  4. Возвращение     — 21+ days gone, then every 10 days
  5. Близко к званию — Fridays only, <=3 workouts short of the next rank
  6. Плато           — Sundays only, weight stuck despite 12+ reps

Signals 1-6 go out in the evening slot (config.ENGAGEMENT_HOUR). The weekly
digest («Итоги недели», `build_weekly_digest_push`) has a slot of its own:
Monday morning (config.WEEKLY_DIGEST_HOUR), about last week Mon–Sun. It still
yields to 1-4 when one of them falls on that Monday (see its docstring), and
the one-push-a-day cap means a Monday that got the digest stays quiet in the
evening.

The two positive signals (1 and 5) are deliberate: with only absence-driven
pushes, a regular who never skips days never hears from the coach at all —
except to be scolded. Each is pinned to its own weekday, so it fires at most
once a week.

Every push is delivered as a photo (the same fixed "coach" image) with the
push text as its caption.

Whoever also has an iOS device linked (`db.push_tokens`, platform "ios") gets
the SAME signal a second time, over APNs (`apns.py`), with a short (title,
body) pair sized for a banner instead of the long Telegram caption
(`push_ios.py` — see its module docstring for why that's a separate short
catalog, not a trim of the Telegram text). See `_send_apns_push`/`_deliver`:
the two channels are independent sends, each with its own try/except, and
the iOS send never bypasses the quiet-hours/opt-in/one-per-day gates that
already decided whether we get to `_deliver` at all.

Whoever has ever used the app also gets the signal into the in-app inbox
(«Уведомления», `inbox.py`) — through the same `inbox.deliver` call that sends
the banner, so Telegram + APNs of one push is one inbox entry. App users who
turned pushes off are walked by a second pass (`inbox_only`): no Telegram, no
banner, just the inbox entry, and no paid AI digest for them.

A separate track, `build_newbie_push`, walks a disjoint pool: users who signed
up but never finished a single workout. Since these users have no last-workout
date, none of the signals above apply to them (they all key off workout
history) — they get their own periodic nudge timed off `users.created_at` instead.
"""

import asyncio
import datetime as dt
import logging
import os
from dataclasses import dataclass, field
from typing import Optional

from aiogram import Bot
from aiogram.exceptions import TelegramAPIError, TelegramForbiddenError, TelegramRetryAfter
from aiogram.types import FSInputFile

import acquisition
import ai_limits
import ai_trainer
import analytics
import apns
import config
import db
import formatting
import i18n
import inbox
import keyboards
import product_metrics
import push_ios
import push_texts
import timeutil
import whats_new

logger = logging.getLogger(__name__)

PUSH_IMAGE_PATH = os.path.join(os.path.dirname(__file__), "media", "push", "coach_incoming_call.jpg")
# Telegram hands back a file_id on first upload; re-sending that id costs no
# upload at all, and every push uses the same image.
_push_image_file_id: str | None = None

WIN_BACK_START_DAY = 21
WIN_BACK_REPEAT_DAYS = 10
# Потолок серии «Возвращение» — как NEWBIE_STOP_DAY у новичков: четыре
# попытки (21, 31, 41, 51 день) и тишина. Без него серия шла каждые 10 дней
# вечно, и человек, ушедший насовсем, получал «пора возвращаться» и через
# полгода — это уже не возвращение, а спам, после которого бота блокируют.
WIN_BACK_STOP_DAY = 51
# Week-streak marks worth a celebration push. Fired on Mondays only and only on
# an exact match, so each milestone congratulates once: by the next Monday the
# streak has either grown past the mark or (grace week spent) reset to zero.
STREAK_MILESTONE_WEEKS = (4, 8, 12, 26, 52)
# "Close to the next rank": this many workouts short at most, with the other
# two rank axes (tonnage, frequency) already met — so the push can honestly
# promise "N тренировок — и звание твоё". Friday-only: a concrete, near goal
# right before the weekend, and the weekly cadence bounds repetition for
# someone who stays close without training.
RANK_NEAR_MAX_MISSING = 3
RANK_NEAR_WEEKDAY = 4  # Friday
# tonnage_since() wants a lower bound; ranks are all-time, so give it one that
# predates any real data.
RANK_TONNAGE_EPOCH = "2000-01-01"
PLATEAU_MIN_REPS = 12
PLATEAU_SESSIONS = 3
PLATEAU_WEEKDAY = 6  # Sunday, evening slot
# «Итоги недели» — понедельник, утренний слот (config.WEEKLY_DIGEST_HOUR): про
# прошлую неделю, которая к этому часу кончилась у атлета целиком. В
# воскресенье вечером неделя ещё шла — итог приходил до последней тренировки.
WEEKLY_DIGEST_WEEKDAY = 0  # Monday
# Тоннаж «за месяц» в дайджесте — столько суток по вчерашний день включительно.
DIGEST_LOOKBACK_DAYS = 30
NEWBIE_START_DAY = 1
NEWBIE_REPEAT_DAYS = 5
NEWBIE_STOP_DAY = 30

# Categories that must not consume someone's has_push_today slot: bookkeeping
# rows in `pushes`, not a player-facing daily push. Empty for now — this
# deploy has no admin-only report wired into the shared push/dedup table yet
# — but a one-time release announcement is deliberately kept OUT of this
# list: capping at one message a day for someone who just got a release
# announcement is the antispam guarantee has_push_today already provides
# everywhere else, and it's worth keeping. See db.has_push_today.
ADMIN_REPORT_CATEGORIES: tuple[str, ...] = ()

# Что занимает дневной слот has_push_today: всё, кроме служебных отчётов выше и
# событий сервиса для тренеров про ЧУЖУЮ тренировку. «Клиент закончил
# тренировку» (coach_notify.deliver_client_workout) — не пуш тренеру про него
# самого: тренер с десятком клиентов иначе не получал бы своих напоминаний
# вовсе.
DAILY_SLOT_EXCLUDED_CATEGORIES: tuple[str, ...] = ADMIN_REPORT_CATEGORIES + (push_ios.COACH_CLIENT_WORKOUT,)


@dataclass
class PushDecision:
    category: str
    text: str
    with_cta: bool = True
    # Параметры для короткой iOS-версии этого же пуша (push_ios.ios_alert) —
    # те же значения, что уже подставлены в длинный текст `text` через
    # push_texts.pick_text (weeks/days_left/rank/missing/exercise/tonnage/
    # week_count), просто пронесённые дальше вместо того, чтобы разбирать их
    # обратно из готовой строки. Категории без плейсхолдеров (skip_*,
    # win_back, newbie_nudge) оставляют его пустым — их push.ios.* тексты
    # тоже без параметров.
    ios_params: dict = field(default_factory=dict)
    # Данные для маршрута по тапу на iOS-баннер (push_ios.ios_route), которых
    # нет в самой категории: у плато — какое упражнение открыть
    # (exercise_id/exercise_name). Остальные категории ведут на свой экран
    # без параметров и оставляют его пустым.
    ios_route_params: dict = field(default_factory=dict)


# Кнопка — последняя строка пуша, и она должна договаривать реплику тренера,
# а не переключаться на голос интерфейса. Категории без своей строки получают
# нейтральный DEFAULT_PUSH_CTA. Значения — ключи каталога (locales/*.json), не
# готовый текст: кнопка рендерится в языке пуша (см. _deliver), и английская
# CTA обязана договаривать английскую реплику, а не переводиться отдельно от
# неё (TONE_OF_VOICE.md, раздел про CTA).
DEFAULT_PUSH_CTA = "push.cta.default"
PUSH_CTA_BY_CATEGORY: dict[str, str] = {
    push_texts.STREAK_MILESTONE: "push.cta.streak_milestone",
    push_texts.STREAK_AT_RISK: "push.cta.streak_at_risk",
    push_texts.RANK_NEAR: "push.cta.rank_near",
    push_texts.NEWBIE_NUDGE: "push.cta.newbie_nudge",
    push_texts.SECOND_WORKOUT: "push.cta.second_workout",
}


# ---------- pure signal detectors (no I/O, easy to unit test) ----------

def is_streak_at_risk(dashboard: analytics.Dashboard, today: dt.date) -> bool:
    return today.weekday() >= 5 and dashboard.week_streak >= 2 and dashboard.this_week == 0


def streak_milestone(dashboard: analytics.Dashboard, today: dt.date) -> Optional[int]:
    """Milestone streak length to celebrate today, or None.

    Monday + exact match keeps it one-shot per milestone: compute_dashboard's
    one-week grace means Monday's streak still counts the run just completed,
    and by the following Monday the streak is either milestone+1 (kept going)
    or 0 (grace week also empty) — never the same milestone twice.
    """
    if today.weekday() != 0:
        return None
    if dashboard.week_streak in STREAK_MILESTONE_WEEKS:
        return dashboard.week_streak
    return None


#: Рубеж серии приходит во вторник: утро понедельника всегда за «Итогами
#: недели» (build_weekly_digest_push), а пуш в день один. Серию при этом
#: считаем на понедельник (streak_milestone) — там она однозначна.
STREAK_MILESTONE_WEEKDAY = 1  # вторник


def streak_milestone_due(dates: list[dt.date], today: dt.date) -> Optional[int]:
    """Рубеж серии, который поздравить сегодня (во вторник), или None.

    Считается на вчерашний понедельник по тренировкам до него включительно:
    логика однократности streak_milestone (понедельник + точное совпадение)
    остаётся прежней, а тренировка вторника не сдвигает серию на +1 и не
    съедает рубеж."""
    if today.weekday() != STREAK_MILESTONE_WEEKDAY:
        return None
    monday = today - dt.timedelta(days=1)
    return streak_milestone(analytics.compute_dashboard([d for d in dates if d <= monday], monday), monday)


def rank_near_missing(
    total_workouts: int, tonnage_kg: float, per_week: float
) -> Optional[tuple[int, analytics.Rank]]:
    """(workouts missing, next rank) when the next rank is 1-3 workouts away.

    Only the workout axis may be short: with tonnage or frequency also lagging,
    "ещё 2 тренировки — и звание твоё" would be a lie, so the detector stays
    silent rather than hedge.
    """
    current = analytics.rank_for(total_workouts, tonnage_kg, per_week)
    nxt = analytics.next_rank(current)
    if nxt is None:
        return None
    missing = nxt.min_workouts - total_workouts
    if not 1 <= missing <= RANK_NEAR_MAX_MISSING:
        return None
    if tonnage_kg < nxt.min_tonnage_kg or per_week < nxt.min_per_week:
        return None
    return missing, nxt


# Подколка о пропуске — только про настоящий пропуск. Короткие вехи (3 и 5
# дней) молчат, пока перерыв не длиннее обычного для атлета: у того, кто ходит
# пн/ср/пт, с пятницы до понедельника — три дня, и это график, а не «отмазки».
# Вехи от SKIP_ALWAYS_FROM_DAY (неделя и дальше) от графика не зависят.
SKIP_ALWAYS_FROM_DAY = 7
# Пока разных дней с тренировкой меньше этого, графика ещё не видно — первая
# подколка не раньше SKIP_NEWBIE_FIRST_DAY дней перерыва.
SKIP_NEWBIE_MIN_WORKOUTS = 5
SKIP_NEWBIE_FIRST_DAY = 5
# «Обычный» перерыв — медиана по последним SKIP_GAP_WINDOW промежуткам между
# днями тренировок, и только когда их хотя бы SKIP_GAP_MIN.
SKIP_GAP_WINDOW = 12
SKIP_GAP_MIN = 3
# Перерывы, начавшиеся в тот же день недели, что и текущий, — если их хотя бы
# столько, их медиана тоже в счёте (график недельный: перерыв с пятницы длиннее).
SKIP_SAME_WEEKDAY_MIN = 2


def _median(values: list[int]) -> float:
    ordered = sorted(values)
    mid = len(ordered) // 2
    return float(ordered[mid]) if len(ordered) % 2 else (ordered[mid - 1] + ordered[mid]) / 2


def usual_gap_days(dates: list[dt.date]) -> Optional[float]:
    """Обычный для атлета перерыв перед следующей тренировкой, или None, если
    истории мало (меньше SKIP_GAP_MIN промежутков между разными днями).

    Берётся большее из двух: медиана последних промежутков и медиана тех из
    них, что начинались в тот же день недели, что и последняя тренировка. Так
    у графика пн/ср/пт перерыв после пятницы обычный — три дня, а после среды —
    два: суббота после пропущенной пятницы — пропуск, понедельник — нет."""
    days = sorted(set(dates))
    if len(days) < 2:
        return None
    pairs = list(zip(days, days[1:], strict=False))[-SKIP_GAP_WINDOW:]
    if len(pairs) < SKIP_GAP_MIN:
        return None
    usual = _median([(b - a).days for a, b in pairs])
    weekday = days[-1].weekday()
    same = [(b - a).days for a, b in pairs if a.weekday() == weekday]
    if len(same) >= SKIP_SAME_WEEKDAY_MIN:
        usual = max(usual, _median(same))
    return usual


def skip_milestone(
    days_since_last: Optional[int], dates: Optional[list[dt.date]] = None
) -> Optional[int]:
    """Веха пропуска (день из SKIP_MILESTONE_DAYS) или None. `days_since_last`
    — целые дни без тренировки (`full_days_missed`), сегодняшний не в счёте.

    `dates` — дни законченных тренировок (по одному на тренировку). Без них —
    только точное совпадение дня. С ними короткие вехи молчат, пока перерыв
    укладывается в обычный для атлета, и пока у новичка меньше
    SKIP_NEWBIE_MIN_WORKOUTS разных дней с тренировкой — до
    SKIP_NEWBIE_FIRST_DAY дней (две тренировки в один день — один день
    графика, а не два)."""
    if days_since_last not in push_texts.SKIP_MILESTONE_DAYS:
        return None
    if dates is None or days_since_last >= SKIP_ALWAYS_FROM_DAY:
        return days_since_last
    if len(set(dates)) < SKIP_NEWBIE_MIN_WORKOUTS and days_since_last < SKIP_NEWBIE_FIRST_DAY:
        return None
    usual = usual_gap_days(dates)
    if usual is not None and days_since_last <= usual:
        return None
    return days_since_last


def full_days_missed(days_since_last: Optional[int]) -> Optional[int]:
    """Сколько целых дней прошло без тренировки — сегодняшний не в счёте: пуш
    уходит вечером, а атлет может быть в зале прямо сейчас. Тренировка в
    воскресенье, отдых пн–вт, зал в среду — «третий день без зала» в среду
    вечером был неправдой (владелец); веха 3 — в четверг, если и в среду пусто."""
    if days_since_last is None:
        return None
    return max(days_since_last - 1, 0)


# Начатая и не законченная тренировка свежее этого — атлет в зале: подколку о
# пропуске он не получает (законченной ещё нет, и счётчик дней её не видит).
TRAINING_NOW_HOURS = 12


async def _training_now(telegram_id: int) -> bool:
    active = await db.get_active_workout(telegram_id)
    if active is None or not active["started_at"]:
        return False
    try:
        started = dt.datetime.fromisoformat(active["started_at"]).replace(tzinfo=None)
    except ValueError:
        return False
    return _utc_now() - started < dt.timedelta(hours=TRAINING_NOW_HOURS)


def days_since_activity(
    days_since_last: Optional[int], last_import_at: Optional[str], today: dt.date
) -> Optional[int]:
    """Дней тишины для пушей о паузе: от последней тренировки или от переноса
    истории, что свежее. Импорт кладёт в дневник старые даты, и без этого на
    следующий день после переезда из Hevy приходило «давно не тренировался»
    или «возвращайся» (владелец)."""
    if not last_import_at:
        return days_since_last
    try:
        imported_on = dt.date.fromisoformat(last_import_at[:10])
    except ValueError:
        return days_since_last
    since_import = max((today - imported_on).days, 0)
    if days_since_last is None:
        return since_import
    return min(days_since_last, since_import)


def is_win_back_day(days_since_last: Optional[int]) -> bool:
    """21-й день без тренировки, затем каждые WIN_BACK_REPEAT_DAYS, до
    WIN_BACK_STOP_DAY включительно. Тексты (push.win_back.*) не называют срок
    паузы — они правдивы на любой день серии."""
    if days_since_last is None or days_since_last < WIN_BACK_START_DAY:
        return False
    if days_since_last > WIN_BACK_STOP_DAY:
        return False
    return (days_since_last - WIN_BACK_START_DAY) % WIN_BACK_REPEAT_DAYS == 0


def is_newbie_nudge_day(days_since_signup: int) -> bool:
    """First nudge a day after signup, then every NEWBIE_REPEAT_DAYS, capped at NEWBIE_STOP_DAY.

    The cap matters: a user who never starts isn't nagged forever, just for a month.
    """
    if days_since_signup < NEWBIE_START_DAY or days_since_signup > NEWBIE_STOP_DAY:
        return False
    return (days_since_signup - NEWBIE_START_DAY) % NEWBIE_REPEAT_DAYS == 0


def _session_top_weight_and_min_reps(session: analytics.SessionStats) -> tuple[float, int]:
    top_weight = max((s.weight for s in session.sets), default=0.0)
    reps_at_top = [s.reps for s in session.sets if s.weight == top_weight]
    return top_weight, min(reps_at_top, default=0)


def is_plateau(sessions: list[analytics.SessionStats]) -> bool:
    """Same working weight for the last 3 sessions, each with 12+ reps.

    This is deliberately NOT "stuck, back off" — 12+ reps means the athlete
    is nowhere near failure, so the fix is adding weight, not deloading.
    """
    if len(sessions) < PLATEAU_SESSIONS:
        return False
    last = sessions[-PLATEAU_SESSIONS:]
    stats = [_session_top_weight_and_min_reps(s) for s in last]
    weights = {w for w, _ in stats}
    if len(weights) != 1:
        return False
    (weight,) = weights
    if weight <= 0:
        return False
    return all(reps >= PLATEAU_MIN_REPS for _, reps in stats)


def _weeks_phrase(weeks: int) -> str:
    """"6 недель"/"6 weeks" — templates take the phrase whole so the copy never
    glues a bare number to a hardcoded (and for ru's 2-4 wrong) plural word.

    `push.phrase.weeks` is an ICU plural template (locales/*.json) with no
    surrounding text, so rendering it just yields the branch for `n` with `#`
    substituted — i18n.t() picks the branch for the caller's ambient language
    (i18n.use_lang(...), set per user by _send_daily_pushes) the same way
    analytics.Rank.name does.
    """
    return i18n.t("push.phrase.weeks", n=weeks)


def _workouts_phrase(count: int) -> str:
    return i18n.t("push.phrase.workouts", n=count)


def format_tonnage(kg: float, unit: str = "kg") -> str:
    # Суффикс — из каталога (push.tonnage.*), а не хардкод: "т"/"кг" на
    # русском, "t"/"kg" на английском, тот же ambient-язык, что и остальной
    # текст пуша.
    # Аргумент лежит в единицах атлета (db.tonnage_since), несмотря на имя. Для
    # lb — сгруппированные фунты без метрической тонны.
    if unit == "lb":
        return formatting.format_lb_tonnage(kg)
    if kg >= 1000:
        return f"{kg / 1000:.1f}{i18n.t('push.tonnage.ton_suffix')}"
    return f"{kg:.0f}{i18n.t('push.tonnage.kg_suffix')}"


# ---------- orchestration (I/O) ----------

async def _find_rank_near(
    telegram_id: int, total_workouts: int, dates: list[dt.date], today: dt.date
) -> Optional[tuple[int, analytics.Rank]]:
    """rank_near_missing() fed with this user's all-time tonnage (normalized to
    kg — ranks are defined in kg, weights are stored in the user's unit)."""
    user = await db.get_user(telegram_id)
    raw = await db.tonnage_since(telegram_id, RANK_TONNAGE_EPOCH)
    tonnage_kg = formatting.to_kg(raw, user["unit"] if user else "kg")
    per_week = analytics.workouts_per_week(dates, today)
    return rank_near_missing(total_workouts, tonnage_kg, per_week)


async def _find_plateau_exercise(telegram_id: int) -> Optional[tuple[int, str]]:
    """(id, имя для показа) первого упражнения на плато, или None. id нужен
    iOS-баннеру: тап по нему открывает график именно этого упражнения."""
    for ex in await db.list_user_exercises(telegram_id):
        rows = await db.list_sets_for_exercise(ex["id"])
        if len(rows) < PLATEAU_SESSIONS:
            continue
        # Тренировка, где вес не записан ни в одном подходе (подтягивания
        # «×14»), — с записанным весом 0, а не нагрузкой с весом тела: иначе
        # 81.5 «засиживался» и подтягиваниям приходил пуш «вес засиделся,
        # пора добавить» (как progress_data.load_sessions).
        weighted = {r["workout_id"] for r in rows if r["weight"]}
        set_rows = [
            analytics.SetRow(
                db.load_of(r) if r["workout_id"] in weighted else r["weight"],
                r["reps"], r["workout_id"], r["started_at"], r["rpe"],
            )
            for r in rows
        ]
        sessions = analytics.group_sets_by_session(set_rows)
        if is_plateau(sessions):
            return ex["id"], ex["display_name"]
    return None


async def _priority_signal(
    telegram_id: int, dates: list[dt.date], dashboard: analytics.Dashboard, today: dt.date,
    *, dry_run: bool = False,
) -> Optional[PushDecision]:
    """Сигналы вечернего слота в порядке приоритета: рубеж серии (вторник, см.
    streak_milestone_due), серия на кону (сб/вс), пропуск, возвращение.

    `dry_run` — только узнать, сработает ли сигнал: без текста (text пустой).
    pick_text двигает мешок ротации, и утренний вопрос «уступить ли?» иначе
    сжигал бы вариант, который вечером так и не показали бы."""
    async def text_for(category: str, **params: object) -> str:
        return "" if dry_run else await push_texts.pick_text(telegram_id, category, **params)

    milestone_weeks = streak_milestone_due(dates, today)
    if milestone_weeks is not None:
        weeks_phrase = _weeks_phrase(milestone_weeks)
        text = await text_for(push_texts.STREAK_MILESTONE, weeks=weeks_phrase)
        return PushDecision(push_texts.STREAK_MILESTONE, text, ios_params={"weeks": weeks_phrase})

    if is_streak_at_risk(dashboard, today):
        weeks_phrase = _weeks_phrase(dashboard.week_streak)
        days_left = i18n.t("push.days_left.weekend" if today.weekday() == 5 else "push.days_left.default")
        text = await text_for(push_texts.STREAK_AT_RISK, weeks=weeks_phrase, days_left=days_left)
        return PushDecision(
            push_texts.STREAK_AT_RISK, text, ios_params={"weeks": weeks_phrase, "days_left": days_left}
        )

    days_quiet = days_since_activity(dashboard.days_since_last, await db.last_import_at(telegram_id), today)
    milestone_day = skip_milestone(full_days_missed(days_quiet), dates)
    if milestone_day is not None and not await _training_now(telegram_id):
        category = push_texts.SKIP_CATEGORY_BY_DAY[milestone_day]
        if category == push_texts.SKIP_5 and len(set(dates)) < SKIP_NEWBIE_MIN_WORKOUTS:
            # Новичок: подколки только про пропуски, но не тому, у кого
            # привычки ещё нет — ему поддержка (TONE_OF_VOICE).
            category = push_texts.SKIP_5_NEWBIE
        return PushDecision(category, await text_for(category))

    if is_win_back_day(days_quiet):
        return PushDecision(push_texts.WIN_BACK, await text_for(push_texts.WIN_BACK))

    return None


# «Вторая тренировка»: одна законченная тренировка в дневнике, и с неё прошло
# SECOND_WORKOUT_DAYS дней. Второй день — обычный отдых между тренировками,
# третий — запасной, если второй занял другой пуш или атлет был в зале.
# Один раз на атлета: после второй тренировки сигнал не выполняется вовсе.
SECOND_WORKOUT_DAYS = (2, 3)


async def _second_workout_due(telegram_id: int, dates: list[dt.date], today: dt.date) -> bool:
    if len(dates) != 1:
        return False
    if (today - dates[0]).days not in SECOND_WORKOUT_DAYS:
        return False
    if await db.has_announcement_push(telegram_id, push_texts.SECOND_WORKOUT):
        return False
    return not await _training_now(telegram_id)


async def build_daily_push(telegram_id: int, today: dt.date) -> Optional[PushDecision]:
    """Сигнал дня для вечернего слота (ENGAGEMENT_HOUR) или None.

    Дайджеста недели здесь нет: он уходит своим утренним слотом в понедельник
    (build_weekly_digest_push). Воскресный вечер остаётся за плато — как и
    было, только без дайджеста следом за ним."""
    if await db.has_push_today(
        telegram_id, today.isoformat(), exclude_categories=DAILY_SLOT_EXCLUDED_CATEGORIES
    ):
        return None

    date_strings = await db.list_finished_workout_dates(telegram_id)
    if not date_strings:
        return None
    dates = [dt.date.fromisoformat(s) for s in date_strings]
    dashboard = analytics.compute_dashboard(dates, today)

    signal = await _priority_signal(telegram_id, dates, dashboard, today)
    if signal is not None:
        return signal

    if await _second_workout_due(telegram_id, dates, today):
        text = await push_texts.pick_text(telegram_id, push_texts.SECOND_WORKOUT)
        return PushDecision(push_texts.SECOND_WORKOUT, text)

    if today.weekday() == RANK_NEAR_WEEKDAY:
        near = await _find_rank_near(telegram_id, dashboard.total_workouts, dates, today)
        if near is not None:
            missing, nxt = near
            rank_label = f"{nxt.emoji} {nxt.name}"
            missing_phrase = _workouts_phrase(missing)
            text = await push_texts.pick_text(
                telegram_id, push_texts.RANK_NEAR, rank=rank_label, missing=missing_phrase,
            )
            return PushDecision(
                push_texts.RANK_NEAR, text, ios_params={"rank": rank_label, "missing": missing_phrase}
            )

    if today.weekday() == PLATEAU_WEEKDAY:
        plateau = await _find_plateau_exercise(telegram_id)
        if plateau is not None:
            exercise_id, exercise_name = plateau
            text = await push_texts.pick_text(telegram_id, push_texts.PLATEAU, exercise=exercise_name)
            return PushDecision(
                push_texts.PLATEAU, text, ios_params={"exercise": exercise_name},
                ios_route_params={"exercise_id": exercise_id, "exercise_name": exercise_name},
            )

    return None


def digest_week(today: dt.date) -> tuple[dt.date, dt.date]:
    """(понедельник, воскресенье) недели, про которую дайджест, отправленный
    `today`: последней законченной — в понедельник это вся прошлая неделя.
    Та же неделя, что weekly_summary.default_week показывает без маршрута."""
    monday = today - dt.timedelta(days=today.weekday() + 7)
    return monday, monday + dt.timedelta(days=6)


async def build_weekly_digest_push(
    telegram_id: int, today: dt.date, *, allow_ai: bool = True
) -> Optional[PushDecision]:
    """«Итоги недели» — утренний слот понедельника (WEEKLY_DIGEST_HOUR), или None.

    Описывает ПРОШЛУЮ неделю целиком, пн–вс (digest_week): число тренировок —
    за неё, а не dashboard.this_week (утром понедельника там 0); ключ недели в
    маршруте баннера и в сохранённом разборе — её понедельник; тоннаж «за месяц»
    — DIGEST_LOOKBACK_DAYS суток по вчерашний день включительно.

    Один пуш в день (has_push_today): ушёл дайджест — вечерний слот того же
    понедельника молчит. Дайджест не уступает другим сигналам (владелец:
    «итоги всегда»): рубеж серии для этого перенесён на вторник
    (streak_milestone_due). Не приходит он только тому, у кого на прошлой
    неделе не было ни одной тренировки: «прошлая неделя дала 0 тренировок» —
    не итог, и понедельник тогда остаётся вечернему сигналу (пропуск,
    возвращение).

    `allow_ai=False` — без вызова модели, статичным текстом ротации: так он
    строится тем, кто выключил пуши и получит его только во «Уведомлениях» —
    платить за текст, который человек сам попросил ему не присылать, незачем."""
    if today.weekday() != WEEKLY_DIGEST_WEEKDAY:
        return None
    if await db.has_push_today(
        telegram_id, today.isoformat(), exclude_categories=DAILY_SLOT_EXCLUDED_CATEGORIES
    ):
        return None

    date_strings = await db.list_finished_workout_dates(telegram_id)
    if not date_strings:
        return None
    dates = [dt.date.fromisoformat(s) for s in date_strings]
    week_start, week_end = digest_week(today)
    if not any(week_start <= d <= week_end for d in dates):
        return None
    yesterday = today - dt.timedelta(days=1)
    since = yesterday - dt.timedelta(days=DIGEST_LOOKBACK_DAYS - 1)
    tonnage = sum((await db.daily_tonnage(telegram_id, since.isoformat(), yesterday.isoformat())).values())
    if tonnage <= 0:
        return None

    digest_user = await db.get_user(telegram_id)
    digest_unit = digest_user["unit"] if digest_user else "kg"
    week_count = _workouts_phrase(sum(1 for d in dates if week_start <= d <= week_end))
    # Общие для обеих веток ниже (AI и статической) — короткая iOS-версия
    # дайджеста обходится без best_day/whale (см. push_ios.py: у
    # push.ios.weekly_digest.* нет таких плейсхолдеров вовсе, ей хватает того,
    # что есть всегда), так что считать их можно один раз здесь, а не
    # дублировать в каждой ветке.
    digest_ios_params = {"tonnage": format_tonnage(tonnage, digest_unit), "week_count": week_count}
    # Неделя, про которую пуш, — в маршрут iOS-баннера: тап открывает «Итог
    # недели» именно за неё, даже если пуш открыли через несколько дней.
    digest_route = {"week": week_start.isoformat()}
    ai_text = await _ai_weekly_digest_text(telegram_id, week_start) if allow_ai else None
    if ai_text:
        # Тот же текст — экрану «Итог недели» в приложении (GET
        # /v1/weekly-summary): за него уже заплачено, второй вызов модели
        # не нужен. Язык — тот, на котором текст написан (weekly_digest
        # пишет на users.lang); сменят язык — экран текст спрячет.
        await _save_weekly_digest(
            telegram_id, week_start.isoformat(), digest_user, ai_text,
            workouts=sum(1 for d in dates if week_start <= d <= week_end),
        )
        # with_cta=False — как у статического дайджеста ниже: это один и
        # тот же слот, и кнопка «начать тренировку» под аналитикой то
        # появлялась, то нет — в зависимости от того, ответила ли модель.
        return PushDecision(
            push_texts.AI_WEEKLY, ai_text, with_cta=False, ios_params=digest_ios_params,
            ios_route_params=digest_route,
        )
    # None when no weekday clearly stands out — pick_text then drops the
    # variant that would have claimed one, instead of asserting a habit
    # the history doesn't show.
    best_weekday = analytics.most_frequent_weekday([d for d in dates if d <= week_end])
    # The "это примерно один синий кит"/"about one blue whale" line is
    # only true near a whale's actual weight (~100-150 t) — see
    # push_texts.WHALE_MIN_TONNAGE_KG. daily_tonnage() returns the
    # user's own unit (kg or lb), same as _find_rank_near converts
    # before comparing against a kg threshold.
    tonnage_kg = formatting.to_kg(tonnage, digest_unit)
    text = await push_texts.pick_text(
        telegram_id, push_texts.WEEKLY_DIGEST,
        tonnage=format_tonnage(tonnage, digest_unit), week_count=week_count,
        best_day=(
            i18n.t(f"push.weekday.{best_weekday}") if best_weekday is not None else None
        ),
        whale=i18n.t("push.phrase.whale") if tonnage_kg >= push_texts.WHALE_MIN_TONNAGE_KG else None,
    )
    return PushDecision(
        push_texts.WEEKLY_DIGEST, text, with_cta=False, ios_params=digest_ios_params,
        ios_route_params=digest_route,
    )


async def _save_weekly_digest(
    telegram_id: int, week_start: str, user, text: str, *, workouts: Optional[int] = None
) -> None:
    """Запомнить разбор прошлой недели для экрана «Итог недели». Сбой записи пуш
    не отменяет: текст уже готов и оплачен, атлет получит его хотя бы пушем."""
    lang = user["lang"] if user is not None and user["lang"] in i18n.SUPPORTED else i18n.get_lang()
    try:
        await db.save_weekly_digest(telegram_id, week_start, lang, text, workouts)
    except Exception:
        logger.exception("weekly digest save failed for user %s", telegram_id)


async def _ai_weekly_digest_text(telegram_id: int, week_start: Optional[dt.date] = None) -> Optional[str]:
    """Personalized AI digest of the week starting `week_start` (None — the last
    finished one), or None to fall back to the static rotation copy."""
    if not config.AI_WEEKLY_DIGEST_ENABLED or not ai_trainer.is_configured():
        return None
    # Зовётся из цикла по всем атлетам: HARD-стоп по деньгам проверяем на КАЖДОЙ
    # итерации (потолок мог сработать посреди рассылки), а не один раз до неё.
    # Уйти в статичный текст ротации — штатный путь.
    if await ai_limits.hard_stop_block() is not None:
        return None
    try:
        return await ai_trainer.weekly_digest(telegram_id, week_start=week_start)
    except Exception:
        logger.exception("AI weekly digest failed for user %s", telegram_id)
        return None


def local_signup_date(created_at: str, tz_offset: Optional[int]) -> dt.date:
    """День регистрации по часам атлета. `created_at` в базе — наивный UTC, а
    сравнивается он с местным `today`: без сдвига у UTC+5, заведённого в 02:00
    по местному, «день после регистрации» наступал на сутки раньше."""
    signed_up = dt.datetime.fromisoformat(created_at.replace(" ", "T")[:19])
    return (signed_up + dt.timedelta(hours=tz_offset or 0)).date()


async def build_newbie_push(
    telegram_id: int, created_at: str, today: dt.date, tz_offset: Optional[int] = 0
) -> Optional[PushDecision]:
    if await db.has_push_today(
        telegram_id, today.isoformat(), exclude_categories=DAILY_SLOT_EXCLUDED_CATEGORIES
    ):
        return None
    signup_date = local_signup_date(created_at, tz_offset)
    days_since_signup = (today - signup_date).days
    if not is_newbie_nudge_day(days_since_signup):
        return None
    text = await push_texts.pick_text(telegram_id, push_texts.NEWBIE_NUDGE)
    return PushDecision(push_texts.NEWBIE_NUDGE, text)


def _push_image() -> FSInputFile | str:
    """Cached file_id after the first send, else the file itself."""
    return _push_image_file_id or FSInputFile(PUSH_IMAGE_PATH)


# Telegram's hard limit on a photo caption. Every rotation-pool push text is
# well under this, but the AI weekly digest is a free-form model completion
# and needs the safety net.
CAPTION_LIMIT = 1024


def _as_caption(text: str) -> str:
    if len(text) <= CAPTION_LIMIT:
        return text
    return text[: CAPTION_LIMIT - 1].rstrip() + "…"


def _should_show_tz_hint(user) -> bool:
    """Строка «пуш пришёл не вовремя?» — один раз, под первым пушем, который
    вообще получает человек, и только если он сам пояс не выставлял.

    Дефолт нового атлета — не ноль (config.DEFAULT_TZ_OFFSET), так что «пояс
    осознанно выбран» проверяется отдельным флагом (tz_set_by_user), а не по
    значению tz_offset: у не тронувшего настройку новичка оно и так «похоже на
    правду» в большинстве случаев, но часы бота всё равно свои, и это стоит
    сказать прямым текстом хотя бы раз.
    """
    if user is None:
        return False
    return not user["tz_set_by_user"] and not user["tz_push_hint_shown"]


async def _send_apns_push(telegram_id: int, decision: PushDecision, *, push: bool = True) -> None:
    """Тот же сигнал, что уже ушёл (или вот-вот уйдёт) в Telegram — короткой
    iOS-версией через push_ios, во «Уведомления» и баннером (inbox.deliver).

    Ничего не делает, если приложения у человека не было (db.is_app_user):
    тогда ни «Уведомлений», ни устройства. `push=False` — человек выключил
    пуши: строка во «Уведомлениях» есть, баннера нет. Без APNs или без
    токена inbox.deliver баннер сам молча пропускает.
    """
    if not await db.is_app_user(telegram_id):
        return
    # Текст выбирается один раз на человека (push_ios крутит ротацию текстов
    # в push_rotation) — на все его устройства и во «Уведомления» уходит один
    # и тот же.
    lang = i18n.get_lang()
    title, body = await push_ios.ios_alert(
        telegram_id, decision.category, lang, **decision.ios_params
    )
    route = push_ios.ios_route(decision.category, **decision.ios_route_params)
    await inbox.deliver(
        telegram_id, decision.category, title, body, lang=lang, route=route, push=push
    )


async def _deliver(
    bot: Bot, telegram_id: int, decision: PushDecision, local_date: dt.date, *, inbox_only: bool = False
) -> None:
    """Send the push and log it against the recipient's own date — that date is
    what `has_push_today` dedupes on.

    Every Telegram failure stays contained here. This runs inside a loop over
    every due user, so an exception escaping it (a deleted chat, a network
    blip, a 429 from sending without pause) aborted the whole tick: everyone
    after the failing recipient got nothing, and by the next tick their send
    hour had passed. /broadcast learned this already — same treatment here.

    The caller (`_send_daily_pushes`) already wraps this call in
    `i18n.use_lang(user['lang'])` for the same recipient, so the CTA key
    handed to `keyboards.push_cta_keyboard` below (which does the actual
    `i18n.t()`) resolves in the push's own language without a second user
    fetch just for that.

    `inbox_only` — человек с приложением выключил пуши: сигнал ложится только
    в «Уведомления» (inbox.py), без баннера и без Telegram. Отметка в `pushes`
    пишется так же — иначе следующий тик того же дня положил бы его снова.
    """
    global _push_image_file_id
    if inbox_only:
        try:
            await _send_apns_push(telegram_id, decision, push=False)
        except Exception:
            logger.exception("Failed to put the push into the inbox for user %s", telegram_id)
        # Ни баннера, ни Telegram — в счёт доставленных пушей сводки не идёт.
        await db.record_push(
            telegram_id, decision.category, decision.text, local_date.isoformat(), channel=None
        )
        return
    user = await db.get_user(telegram_id)
    show_tz_hint = _should_show_tz_hint(user)
    cta_key = PUSH_CTA_BY_CATEGORY.get(decision.category, DEFAULT_PUSH_CTA) if decision.with_cta else None
    # push_cta_keyboard сама зовёт i18n.t() на этом ключе (см. её докстринг) —
    # резолвить его здесь ещё раз значило бы переводить уже готовый текст,
    # который отсутствующий ключ вернул бы сам собой, тихо съедая настоящую
    # пропажу ключа под чужой WARNING в i18n._warned_missing_keys.
    #
    # Клавиатура теперь есть у любого пуша: у дайджеста своей CTA нет, но и
    # тупиком он быть не должен — там встаёт «🏠 Меню» (см. push_cta_keyboard).
    kb = keyboards.push_cta_keyboard(cta_key, with_tz_hint=show_tz_hint)

    # APNs — независимый от Telegram канал: свой try/except, чтобы сбой
    # одного не трогал другой (см. _send_apns_push и apns.send_alert, которая
    # сама никогда не бросает — этот try/except тут на случай ошибки уже по
    # ЭТУ сторону, например в push_ios.ios_alert). Идёт ДО телеграмной
    # отправки: у Telegram ниже есть свои `return` на TelegramForbiddenError/
    # TelegramAPIError, и если бы APNs стоял после них, чужая телеграмная
    # ошибка молча съедала бы попытку показать баннер на iOS тому же человеку.
    #
    # Тихие часы, согласие на пуши и дневной лимит уже применены выше по
    # стеку — has_push_today (build_daily_push/build_newbie_push) и
    # should_send_now (_send_daily_pushes) решают, попадём ли мы сюда вообще,
    # и это решение общее для обоих каналов: iOS-баннер не обходит ни одно из
    # них, он просто едет вторым транспортом для того же самого решения.
    try:
        await _send_apns_push(telegram_id, decision)
    except Exception:
        logger.exception("Failed to build/send the iOS push for user %s", telegram_id)

    # Аккаунт, заведённый из приложения (Apple ID без Telegram), чата с ботом
    # не имеет — отправка ушла бы в несуществующий чат, Telegram ответил бы
    # ошибкой, и в логах оседал бы шум на каждого такого человека каждый день.
    # iOS-баннер выше ему уже ушёл, а запись о пуше нужна ровно так же, как
    # при телеграмной отправке: без неё has_push_today не сработает и баннер
    # уедет повторно на следующем тике того же дня.
    if user is not None and not user["telegram_linked"]:
        await db.record_push(
            telegram_id, decision.category, decision.text, local_date.isoformat(), channel=None
        )
        return

    try:
        message = await _send_push_photo(bot, telegram_id, decision, kb)
    except TelegramForbiddenError:
        # Заблокировавший бота остаётся в пуле навсегда: попытка отправки каждый
        # день, а по понедельникам ещё и дайджест, который перед отправкой пишет
        # модель — то есть за текст для несуществующего получателя мы платим.
        # Гасим тумблер: оба пула фильтруют по pushes_enabled, а если человек
        # вернётся — включить пуши обратно можно в настройках.
        logger.info("User %s blocked the bot, disabling pushes", telegram_id)
        await db.update_user(telegram_id, pushes_enabled=0)
        return
    except TelegramAPIError:
        logger.exception("Failed to deliver push to user %s", telegram_id)
        return
    if _push_image_file_id is None:
        _push_image_file_id = message.photo[-1].file_id
    await db.record_push(
        telegram_id, decision.category, decision.text, local_date.isoformat(),
        tg_message_id=getattr(message, "message_id", None),
    )
    if show_tz_hint:
        await db.mark_tz_push_hint_shown(telegram_id)


async def _send_push_photo(bot: Bot, telegram_id: int, decision: PushDecision, kb):
    """One send, retried once if Telegram asks us to wait.

    Оба вызова собираются из одного словаря аргументов не ради краткости:
    именно на расхождении этих двух копий и жил звук — `disable_notification`
    приходилось помнить дважды.
    """
    kwargs = dict(
        chat_id=telegram_id,
        photo=_push_image(),
        caption=_as_caption(decision.text),
        reply_markup=kb,
        # Молча. Весь бот уже поставлен на DefaultBotProperties(disable_notification=True),
        # а здесь стояло False — то есть пуш был единственным местом, которое
        # осознанно перебивало общий режим и звенело. Напоминание «третий день
        # без зала» не стоит звука ни в 19:00, ни тем более если время всё-таки
        # съехало: беззвучное уведомление никого не разбудит. Пишем True явно —
        # чтобы у следующего читателя не было соблазна повторить историю.
        disable_notification=True,
    )
    try:
        return await bot.send_photo(**kwargs)
    except TelegramRetryAfter as e:
        await asyncio.sleep(e.retry_after)
        return await bot.send_photo(**kwargs)


# Pause between sends, so a tick with many due users stays under Telegram's
# ~30 messages/second cap. Same value /broadcast uses.
SEND_DELAY = 0.05


def _utc_now() -> dt.datetime:
    """Naive UTC — split out so tests can pin the clock."""
    return dt.datetime.now(dt.timezone.utc).replace(tzinfo=None)


def _local_now(tz_offset: int) -> dt.datetime:
    """Wall clock for a user at `tz_offset`, matching timeutil's UTC-based model."""
    return _utc_now() + dt.timedelta(hours=tz_offset or 0)


# ---------- когда писать можно, а когда человек спит ----------
#
# Пуш будил людей, и по двум независимым причинам.
#
# Первая — звук: отправка перебивала общий беззвучный режим бота (см.
# _send_push_photo, там же почему).
#
# Вторая — час. `users.tz_offset` по умолчанию 0, и пояс нигде не спрашивается:
# его выставляет только тот, кто сам залез в настройки. То есть для почти всех
# «локальные ENGAGEMENT_HOUR = 19:00» — это 19:00 UTC, а это 22:00 в Москве,
# 00:00 в Екатеринбурге, 02:00 в Новосибирске и 05:00 во Владивостоке.
#
# Что выбрано и почему:
#
# * Не спрашиваем пояс в онбординге. Лишний экран между «поставил бота» и
#   «записал первый подход» — это отвал на самом дорогом шаге, а платить им за
#   то, чтобы вечерний пуш пришёл ровно в 19:00, а не в обед, дорого.
# * Не угадываем пояс по активности. Угадывать нечем ровно там, где больнее
#   всего: новичок получает первый пуш на второй день после регистрации, а
#   тренировок, по времени которых можно было бы что-то вывести, у него ноль.
#   Одна отметка created_at — это не пояс, а «когда человек нажал /start».
# * Ночной пуш не сдвигаем на утро, а не отправляем вовсе. Сдвинутый пуш —
#   это «третий день без зала» в девять утра про вчерашний день, плюс риск двух
#   пушей за сутки (has_push_today дедуплицирует по факту отправки, а не по
#   попытке). Сигналы повторяемы сами по себе: скипы считаются по дням,
#   дайджест приходит каждый понедельник — пропущенный вечер вернётся.

# tz_offset == 0 читаем как «пояс неизвестен», а не как «человек живёт по UTC»:
# дефолт схемы и «настройку не трогали» — одно и то же значение, так что ноль
# не несёт информации. Цена ошибки несимметрична: принять реального UTC+0 за
# неизвестного — это пуш в обед вместо вечера, принять неизвестного за UTC+0 —
# это пуш в два ночи. Округляем в безопасную сторону. Проигрывает от этого
# только тот, кто осознанно выбрал в настройках именно UTC+0; отличать его
# пришлось бы отдельным полем в схеме, и одного обеденного пуша это не стоит.
def tz_is_known(tz_offset: int) -> bool:
    return bool(tz_offset)


# Тихие часы: с 22:00 до 09:00 по местному пуш не уходит. Держим их константами,
# а не переменными окружения, — это нижняя граница «не будить», и она не должна
# отключаться конфигом.
QUIET_HOURS_START = 22
QUIET_HOURS_END = 9

# Пояса русскоязычной аудитории: от Калининграда (UTC+2) до Камчатки (UTC+12).
UNKNOWN_TZ_BAND = range(2, 13)

# Для неизвестного пояса единственный честный час — тот, который бодрый во всём
# диапазоне сразу: 09:00 UTC — это 11:00 в Калининграде, 12:00 в Москве, 16:00 в
# Новосибирске, 21:00 на Камчатке. Да, это обед, а не вечер: осознанная плата за
# незнание пояса, и вечерний слот остаётся тому, кто пояс в настройках указал.
# Инвариант «этот час бодрый на всём диапазоне» закреплён тестом, чтобы правка
# тихих часов или диапазона не вернула ночные пуши тихой сменой константы.
UNKNOWN_TZ_SEND_HOUR_UTC = 9


def is_quiet_hour(local_hour: int) -> bool:
    return local_hour >= QUIET_HOURS_START or local_hour < QUIET_HOURS_END


def should_send_now(tz_offset: int, hour: int) -> bool:
    """Пора ли писать этому пользователю прямо сейчас."""
    if not tz_is_known(tz_offset):
        return _utc_now().hour == UNKNOWN_TZ_SEND_HOUR_UTC
    local_hour = _local_now(tz_offset).hour
    # ENGAGEMENT_HOUR задаётся окружением, так что «час отправки» и «человек
    # спит» — независимые условия: ENGAGEMENT_HOUR=2 не должен означать «будить
    # всех в два». Тихие часы поверх всего остального.
    if is_quiet_hour(local_hour):
        return False
    return local_hour == hour


# ---------- утренний слот «Итогов недели» ----------
#
# Дайджест про прошлую неделю уходит в понедельник в config.WEEKLY_DIGEST_HOUR
# по местному, остальные сигналы — вечером в ENGAGEMENT_HOUR. Утренний тик
# собирает только дайджест (build_weekly_digest_push): ни пропуск, ни плато,
# ни новичок, ни хвостовые задачи тика утром не уходят — у них свой час.
#
# Известный пояс — как у вечернего слота: местный час == WEEKLY_DIGEST_HOUR,
# понедельник по местной дате, тихие часы поверх (WEEKLY_DIGEST_HOUR=7 не будит
# никого: дайджест в такую неделю просто не уходит).
#
# Неизвестный пояс (tz_offset == 0, см. tz_is_known) — тот же
# UNKNOWN_TZ_SEND_HOUR_UTC, что у остальных пушей, и это единственный ответ, а
# не лень. Бодрое окно — 09:00–21:59 местного (тихие часы), 13 часов;
# правдоподобные пояса — от UTC−8 (Калифорния) до UTC+12 (Камчатка), 20 часов.
# Один час UTC во все сразу не попадает, гарантии «никому ночью» для
# неизвестного пояса нет. Самое безопасное:
# * 09:00 UTC — единственный час, бодрый сразу для UTC+0…+12: Лондон 09:00,
#   Берлин 10:00, Москва и Стамбул 12:00, Новосибирск 16:00, Камчатка 21:00.
#   Это Россия (основная аудитория), Европа и Турция целиком. 08:00 UTC будил
#   бы Лондон, 10:00 UTC — Камчатку. Утром это выходит только для западной
#   части (Европа, Калининград, Москва ближе к обеду); восток России получает
#   «Итоги недели» днём и вечером понедельника — плата за незнание пояса.
# * В этот момент местная дата — понедельник во всех поясах от UTC−9 до UTC+14,
#   так что понедельник по UTC-дате — правда везде, и прошлая неделя у всех
#   кончилась: в воскресенье дайджест не придёт никому.
# * Проигравшие — Америка и Бразилия без выставленного пояса: у них 09:00 UTC —
#   это 01:00–06:00. Ровно как и все их остальные пуши (should_send_now), и с
#   той же страховкой: телеграмный пуш беззвучный (_send_push_photo), а
#   iOS-баннер бывает только у приложения, которое присылает пояс телефона само
#   (api_v1_account, device_tz_offset_minutes), — у владельца баннера пояс
#   известен.
# * Утро и вечер у неизвестного пояса — один тик (09:00 UTC): сначала дайджест,
#   не вышел — обычный сигнал дня (due_slots, _build_for_slots). Один пуш в
#   день остаётся одним.
SLOT_DIGEST = "digest"
SLOT_DAILY = "daily"


def due_slots(tz_offset: int, hour: int, digest_hour: int) -> tuple[str, ...]:
    """Какие слоты у человека наступили в этот тик, в порядке сборки: утренний
    дайджест (только понедельник по местной дате) и/или вечерний сигнал дня."""
    slots = []
    if _local_now(tz_offset).weekday() == WEEKLY_DIGEST_WEEKDAY and should_send_now(tz_offset, digest_hour):
        slots.append(SLOT_DIGEST)
    if should_send_now(tz_offset, hour):
        slots.append(SLOT_DAILY)
    return tuple(slots)


async def _build_for_slots(
    telegram_id: int, local_date: dt.date, slots: tuple[str, ...], *, inbox_only: bool
) -> Optional[PushDecision]:
    """Решение по наступившим слотам: дайджест, если он должен и вышел, иначе
    вечерний сигнал. Сбой сборки дайджеста не отнимает у человека вечерний
    сигнал того же тика (это бывает только у неизвестного пояса, у которого
    утро и вечер совпали)."""
    if SLOT_DIGEST in slots:
        try:
            # Флаг — только второму проходу: подменённые в тестах сборщики
            # знают прежнюю сигнатуру. Модель не зовётся ради записи во
            # «Уведомления» тому, кто выключил пуши.
            extra = {"allow_ai": False} if inbox_only else {}
            decision = await build_weekly_digest_push(telegram_id, local_date, **extra)
        except Exception:
            logger.exception("Failed to build the weekly digest for user %s", telegram_id)
            decision = None
        if decision is not None:
            return decision
    if SLOT_DAILY in slots:
        return await build_daily_push(telegram_id, local_date)
    return None


async def _send_daily_pushes(bot: Bot) -> None:
    """One hourly tick: send to whoever it's ENGAGEMENT_HOUR for right now.

    Everyone used to be pushed at the server's ENGAGEMENT_HOUR, so a user five
    zones over got their "обычно в это время ты под грифом" nudge in the middle
    of the afternoon — even though they'd set their timezone in Settings and
    everything else in the bot already respected it. build_daily_push's own
    has_push_today guard is keyed on the date it's given, so passing each user's
    local date also keeps the one-per-day promise per user.

    Для пользователя с неизвестным поясом (tz_offset == 0, см. tz_is_known)
    локальная дата считается по UTC — и это не приблизительность: отправка ему
    идёт в 09:00 UTC, а в этот момент календарная дата одна и та же на всём
    диапазоне поясов аудитории (09:00 + 12 < 24). Так что «один пуш в день»
    остаётся честным и для него.

    Один тик проходит по МНОГИМ пользователям подряд в одной задаче — точно
    так же, как ai_trainer.weekly_digest предупреждает в своём докстринге про
    контекст, которого тут физически нет. Без явной установки языка на
    каждого текст пуша (заголовок «ПРИВЕТ АТЛЕТ!»/«HEY ATHLETE!», сами варианты
    из push_texts, CTA-кнопка) достался бы всем на языке того пользователя,
    который в цикле оказался первым — contextvar `i18n.current_lang` держит
    одно значение на весь async-таск, а не per-await. Поэтому здесь, а не
    внутри build_daily_push/_deliver, ставим язык явно на каждую итерацию —
    `i18n.use_lang(...)` тем же приёмом, что и weekly_digest.
    """
    hour = config.ENGAGEMENT_HOUR
    digest_hour = config.WEEKLY_DIGEST_HOUR

    # Decide who is due *before* sending anything. Building a push can be slow —
    # Monday's digest makes an LLM call per user — so a big list can take the
    # tick past the hour it started in. Re-checking the clock per user as the
    # loop crawled meant everyone near the end fell out of their own send hour
    # and got skipped; by the next tick their hour had passed, so the push was
    # lost for the day rather than merely late.
    # Второй проход — люди с приложением, выключившие пуши: тот же сигнал
    # ложится им только во «Уведомления» (inbox_only, см. _deliver).
    # Слоты — тоже здесь, до отправок: утро понедельника (дайджест) и вечер
    # (сигнал дня), см. due_slots. Новичкам дайджест не положен — тренировок
    # нет, — их пул живёт только вечерним часом.
    due = [
        (telegram_id, _local_now(tz_offset).date(), inbox_only, slots)
        for inbox_only in (False, True)
        for telegram_id, tz_offset in await db.list_engagement_eligible_user_ids(inbox_only=inbox_only)
        if (slots := due_slots(tz_offset, hour, digest_hour))
    ]
    due_newbies = [
        (telegram_id, created_at, tz_offset, _local_now(tz_offset).date(), inbox_only)
        for inbox_only in (False, True)
        for telegram_id, created_at, tz_offset in await db.list_newbie_user_ids(inbox_only=inbox_only)
        if should_send_now(tz_offset, hour)
    ]

    for telegram_id, local_date, inbox_only, slots in due:
        user = await db.get_user(telegram_id)
        with i18n.use_lang(user["lang"] if user else i18n.DEFAULT_LANG), i18n.use_gender(i18n.user_gender(user)):
            try:
                decision = await _build_for_slots(telegram_id, local_date, slots, inbox_only=inbox_only)
            except Exception:
                logger.exception("Failed to build push for user %s", telegram_id)
                continue
            if decision is not None:
                try:
                    if inbox_only:
                        await _deliver(bot, telegram_id, decision, local_date, inbox_only=True)
                    else:
                        await _deliver(bot, telegram_id, decision, local_date)
                        await asyncio.sleep(SEND_DELAY)
                except Exception:
                    # Один сбой доставки (база, Telegram, битая клавиатура) не должен
                    # обрывать рассылку остальным: раньше исключение улетало из цикла.
                    logger.exception("Failed to deliver push for user %s", telegram_id)

    for telegram_id, created_at, tz_offset, local_date, inbox_only in due_newbies:
        user = await db.get_user(telegram_id)
        with i18n.use_lang(user["lang"] if user else i18n.DEFAULT_LANG), i18n.use_gender(i18n.user_gender(user)):
            try:
                decision = await build_newbie_push(telegram_id, created_at, local_date, tz_offset=tz_offset)
            except Exception:
                logger.exception("Failed to build newbie push for user %s", telegram_id)
                continue
            if decision is not None:
                try:
                    if inbox_only:
                        await _deliver(bot, telegram_id, decision, local_date, inbox_only=True)
                    else:
                        await _deliver(bot, telegram_id, decision, local_date)
                        await asyncio.sleep(SEND_DELAY)
                except Exception:
                    logger.exception("Failed to deliver newbie push for user %s", telegram_id)

    # После обоих пулов выше и в том же тике: у пуша с запросом отзыва
    # приоритет ниже любого сигнала дневника, и раз сигнальный пуш уже ушёл
    # сегодня, has_push_today отложит отзыв на другой день.
    # Веха «смотри, как ты вырос» — тоже после сигнальных пулов: окно у неё в
    # несколько дней, и занятый сегодня слот (has_push_today) просто сдвигает
    # её на завтра. Перед отзывом: праздник важнее вопроса, а вопрос подождёт.
    try:
        await _send_you_video_pushes(hour)
    except Exception:
        logger.exception("Failed to send you-video milestone pushes")

    # «Итоги года» — в первую неделю декабря, тоже после сигнальных пулов.
    try:
        await _send_year_review_pushes(bot, hour)
    except Exception:
        logger.exception("Failed to send year review pushes")

    try:
        await _send_feedback_pushes(hour)
    except Exception:
        logger.exception("Failed to send feedback pushes")

    # Пуш про фичу — самый последний: он нужен, только когда сказать про
    # дневник сегодня нечего, и любой пуш выше уже занял слот (has_push_today).
    try:
        await _send_feature_pushes(bot, hour)
    except Exception:
        logger.exception("Failed to send feature pushes")

    try:
        await _maybe_send_admin_funnel_digest(bot)
    except Exception:
        logger.exception("Failed to build/send the weekly admin funnel digest")


# ---------- «Как тебе дневник?»: запрос отзыва, только iOS ----------
#
# Пуш ведёт в переписку с поддержкой (api_v1_support.py) — туда, где владелец
# отвечает. Поэтому только тем, у кого есть приложение и живой iOS-токен: в
# Telegram его не дублируем, ответить там было бы некуда (тот же довод, что у
# ответа поддержки, см. докстринг api_v1_support).
#
# Когда (решает feedback_push_due, чистая функция):
# - первый — не раньше FEEDBACK_PUSH_DELAY_HOURS после первой законченной
#   тренировки: человек уже видел дневник в деле, а впечатление ещё свежее;
#   и только если последняя тренировка не старше интервала — давно ушедшего
#   (в том числе того, кто был в базе до этого пуша) не дёргаем;
# - дальше — не чаще раза в FEEDBACK_PUSH_INTERVAL_DAYS и только если с
#   прошлого запроса была хотя бы одна законченная тренировка.
#
# Во сколько (should_send_feedback_now): с часа обычных пушей (ENGAGEMENT_HOUR
# по местному) до начала тихих часов, у неизвестного пояса — тот же
# UNKNOWN_TZ_SEND_HOUR_UTC. Наступил срок ночью или утром — пуш ждёт ближайшего
# такого окна. Окно не раньше часа сигнальных пушей нарочно: в тот же тик сначала
# решается сигнальный пуш дня, и отзыв никогда не съедает слот «серия на кону».
#
# Не уходит: выключившему пуши, в день, когда уже был любой пуш
# (has_push_today), владельцу поддержки (config.ADMIN_ID — писать в поддержку
# ему некому, его «поддержка» — входящие) и демо-аккаунтам App Review
# (db.list_feedback_push_candidates, плюс REVIEW_ACCOUNT_IDS здесь).

# Демо-аккаунт App Review: его не трогаем ни при каких условиях, даже если
# связь с auth_identities потеряется (пул и так отсекает провайдера review_demo).
REVIEW_ACCOUNT_IDS = frozenset({-1000000000})


def _parse_utc(value: Optional[str]) -> Optional[dt.datetime]:
    """Метка из базы (naive UTC, `T` или пробел, хвост пояса/долей секунды) →
    naive datetime; мусор — None, а не исключение посреди рассылки."""
    if not value:
        return None
    try:
        return dt.datetime.fromisoformat(str(value).replace(" ", "T")[:19])
    except ValueError:
        return None


def feedback_push_due(
    now: dt.datetime,
    first_finished_at: Optional[dt.datetime],
    last_finished_at: Optional[dt.datetime],
    last_asked_at: Optional[dt.datetime],
) -> bool:
    """Пора ли спросить отзыв (без учёта часа и дневного лимита — это отдельно).
    Все метки — naive UTC."""
    if first_finished_at is None or last_finished_at is None:
        return False
    interval = dt.timedelta(days=config.FEEDBACK_PUSH_INTERVAL_DAYS)
    if last_asked_at is None:
        if now - first_finished_at < dt.timedelta(hours=config.FEEDBACK_PUSH_DELAY_HOURS):
            return False
        return now - last_finished_at <= interval
    if now - last_asked_at < interval:
        return False
    return last_finished_at > last_asked_at


def should_send_feedback_now(tz_offset: int, hour: int) -> bool:
    """Окно пуша с запросом отзыва: от часа обычных пушей до тихих часов по
    местному; без пояса — тот же безопасный час UTC, что у остальных пушей."""
    if not tz_is_known(tz_offset):
        return _utc_now().hour == UNKNOWN_TZ_SEND_HOUR_UTC
    local_hour = _local_now(tz_offset).hour
    if is_quiet_hour(local_hour):
        return False
    return local_hour >= hour


def is_feedback_backlog(first_finished_at: Optional[dt.datetime], last_asked_at: Optional[dt.datetime]) -> bool:
    """Тренировался до запуска пуша и ещё не спрошен — первый вопрос уходит с
    config.FEEDBACK_PUSH_LAUNCH_UTC в любой не тихий час, а не вечером."""
    launch = config.FEEDBACK_PUSH_LAUNCH_UTC
    return (
        launch is not None and last_asked_at is None
        and first_finished_at is not None and first_finished_at < launch
    )


def should_send_feedback_backlog_now(tz_offset: int) -> bool:
    """Окно первого вопроса тем, кто тренировался до запуска: любой не тихий
    час по местному; без пояса — безопасный час UTC (он же 12:00 по Москве)."""
    if not tz_is_known(tz_offset):
        return _utc_now().hour >= UNKNOWN_TZ_SEND_HOUR_UTC and not is_quiet_hour(_local_now(3).hour)
    return not is_quiet_hour(_local_now(tz_offset).hour)


def _is_feedback_excluded(telegram_id: int) -> bool:
    return telegram_id in REVIEW_ACCOUNT_IDS or (
        config.ADMIN_ID is not None and telegram_id == config.ADMIN_ID
    )


async def _send_feedback_pushes(hour: int) -> None:
    """Один проход по пулу: кому пора и у кого сейчас окно — короткий баннер
    на каждое iOS-устройство, маршрут — переписка с поддержкой."""
    if not apns.is_configured():
        return
    now = _utc_now()
    launch = config.FEEDBACK_PUSH_LAUNCH_UTC
    if launch is not None and now < launch:
        return
    for row in await db.list_feedback_push_candidates():
        telegram_id = row["telegram_id"]
        if _is_feedback_excluded(telegram_id):
            continue
        tz_offset = row["tz_offset"]
        last_asked_at = _parse_utc(row["feedback_push_at"])
        first_finished_at = _parse_utc(row["first_finished_at"])
        if is_feedback_backlog(first_finished_at, last_asked_at):
            if not should_send_feedback_backlog_now(tz_offset):
                continue
        elif not should_send_feedback_now(tz_offset, hour):
            continue
        if not feedback_push_due(
            now, first_finished_at, _parse_utc(row["last_finished_at"]), last_asked_at,
        ):
            continue
        local_date = _local_now(tz_offset).date()
        user = await db.get_user(telegram_id)
        with i18n.use_lang(user["lang"] if user else i18n.DEFAULT_LANG), i18n.use_gender(i18n.user_gender(user)):
            try:
                await _send_feedback_push(telegram_id, local_date, first=last_asked_at is None)
                await asyncio.sleep(SEND_DELAY)
            except Exception:
                logger.exception("Failed to send the feedback push to user %s", telegram_id)


async def _send_feedback_push(telegram_id: int, local_date: dt.date, *, first: bool) -> bool:
    """Отправить и записать. True — Apple принял хотя бы на одно устройство
    или вопрос лёг во «Уведомления» приложения (inbox.deliver — общий путь
    всех пушей человеку).

    Не принял ни одно и строки нет (сеть, мёртвые токены, сбой записи) —
    ничего не пишем: в следующий тик окна попробуем снова, а не будем считать
    человека спрошенным. Строка во «Уведомлениях» есть — человек вопрос
    увидит, и второй раз его туда не кладём."""
    if await db.has_push_today(telegram_id, local_date.isoformat(), exclude_categories=DAILY_SLOT_EXCLUDED_CATEGORIES):
        return False
    if not await db.get_push_tokens(telegram_id, "ios"):
        return False
    category = push_texts.FEEDBACK_ASK
    lang = i18n.get_lang()
    title, body = await push_ios.ios_alert(telegram_id, category, lang)
    route = push_ios.ios_route(category)
    delivery = await inbox.deliver(telegram_id, category, title, body, lang=lang, route=route)
    if not delivery.accepted and delivery.inbox_id is None:
        return False
    # Только iOS-баннер: в счёт пушей Telegram в сводке не идёт (доставку
    # считает push_sent из apns.send_alert).
    await db.record_push(
        telegram_id, category, f"{title}\n{body}", local_date.isoformat(), channel=None
    )
    await db.mark_feedback_push_sent(telegram_id, _utc_now().isoformat(timespec="seconds"))
    await product_metrics.track(
        telegram_id, "feedback_push_sent", {"round": "first" if first else "repeat"},
        platform=product_metrics.PLATFORM_IOS,
    )
    return True


# ---------- Веха «смотри, как ты вырос»: видео в приложении, только iOS ----------
#
# Неделя, месяц, 3 месяца, полгода и год с первой законченной тренировки — тот
# же первый день, от которого GET /v1/dashboard/timeline
# (dashboard_data.you_timeline) строит видео «как ты рос». Банер ведёт в это
# видео (push_ios.you_video_route). Telegram — мимо: видео живёт в приложении,
# открыть его из чата нечем.
#
# Кому (решает you_video_milestone, чистая функция):
# - веха наступила не больше YOU_VIDEO_GRACE_DAYS дней назад: окно в несколько
#   дней — потому что в сам день вехи слот может занять сигнальный пуш
#   (has_push_today), а пропущенный праздник через месяц — уже не праздник;
#   из окна вышла — молчим, и о прошлой вехе не вспоминаем;
# - к дню вехи тренировок не меньше порога вехи (YOU_VIDEO_MILESTONES): «смотри,
#   как ты вырос» должно быть правдой, а три точки за полгода — не рост;
# - последняя тренировка, записанная у нас (не перенесённая импортом), не
#   старше YOU_VIDEO_ACTIVE_DAYS: мёртвому аккаунту празднуют пустоту;
# - каждая веха — один раз (users.you_video_milestone, только вверх).
#
# Перенос истории. Перенесённые тренировки — данные (CLAUDE.md): первый день
# видео считается и по ним, как в самом видео. Но веха, которую атлет
# «перешагнул» в день переезда из Hevy, — не его путь с нами, а старые даты:
# назавтра после импорта пришло бы «полгода позади». Поэтому веха должна
# наступить не раньше YOU_VIDEO_IMPORT_SETTLE_DAYS после последнего переноса
# (db.last_import_at) — к этому дню у человека уже неделя жизни с дневником,
# а свежая тренировка «у нас» (условие выше) подтверждает, что он здесь.
# Прошедшие при переезде вехи не догоняем: следующая наступит сама.
#
# Когда: то же окно, что у запроса отзыва (should_send_feedback_now) — от часа
# сигнальных пушей до тихих часов по местному, без пояса — безопасный час UTC.
# Один пуш в день держит has_push_today, выключенные пуши — пул.

# (дней с первой тренировки, тренировок к этому дню не меньше)
YOU_VIDEO_MILESTONES: tuple[tuple[int, int], ...] = (
    (7, 3),
    (30, 6),
    (90, 12),
    (180, 20),
    (365, 30),
)
YOU_VIDEO_GRACE_DAYS = 4
YOU_VIDEO_ACTIVE_DAYS = 14
YOU_VIDEO_IMPORT_SETTLE_DAYS = 7


def you_video_milestone(
    dates: list[dt.date],
    today: dt.date,
    *,
    last_in_app: Optional[dt.date],
    last_import: Optional[dt.date],
    already: int = 0,
) -> Optional[int]:
    """Веха (дней с первой тренировки) для пуша сегодня, или None.

    `dates` — местные дни законченных тренировок, с перенесёнными (как у
    видео); `last_in_app` — последний день тренировки, записанной у нас;
    `last_import` — день последнего переноса истории; `already` — самая
    большая веха, о которой пуш уже ушёл."""
    if not dates:
        return None
    first = min(dates)
    since = (today - first).days
    reached = [(days, need) for days, need in YOU_VIDEO_MILESTONES if days <= since]
    if not reached:
        return None
    days, need = reached[-1]
    if days <= already or since > days + YOU_VIDEO_GRACE_DAYS:
        return None
    reached_on = first + dt.timedelta(days=days)
    if sum(1 for d in dates if d <= reached_on) < need:
        return None
    if last_in_app is None or (today - last_in_app).days > YOU_VIDEO_ACTIVE_DAYS:
        return None
    if last_import is not None and reached_on < last_import + dt.timedelta(days=YOU_VIDEO_IMPORT_SETTLE_DAYS):
        return None
    return days


def _parse_day(value: Optional[str]) -> Optional[dt.date]:
    if not value:
        return None
    try:
        return dt.date.fromisoformat(str(value)[:10])
    except ValueError:
        return None


async def _send_you_video_pushes(hour: int) -> None:
    """Один проход по пулу: у кого сейчас окно и наступила веха — банер на
    каждое iOS-устройство, маршрут — видео «как ты рос»."""
    if not apns.is_configured():
        return
    for row in await db.list_you_video_candidates():
        telegram_id = row["telegram_id"]
        if telegram_id in REVIEW_ACCOUNT_IDS:
            continue
        tz_offset = row["tz_offset"]
        if not should_send_feedback_now(tz_offset, hour):
            continue
        local_date = _local_now(tz_offset).date()
        try:
            dates = [
                d for d in (
                    dt.date.fromisoformat(s)
                    for s in await db.list_finished_workout_dates(telegram_id, tz_offset=tz_offset)
                )
                if d <= local_date
            ]
            days = you_video_milestone(
                dates, local_date,
                last_in_app=_parse_day(await db.last_in_app_workout_date(telegram_id, tz_offset=tz_offset)),
                last_import=_parse_day(await db.last_import_at(telegram_id)),
                already=row["you_video_milestone"] or 0,
            )
            if days is None:
                continue
            with i18n.use_lang(row["lang"] if row["lang"] in i18n.SUPPORTED else i18n.DEFAULT_LANG):
                await _send_you_video_push(telegram_id, days, row["gender"], local_date)
            await asyncio.sleep(SEND_DELAY)
        except Exception:
            logger.exception("Failed to send the you-video push to user %s", telegram_id)


async def _send_you_video_push(
    telegram_id: int, days: int, gender: Optional[str], local_date: dt.date
) -> bool:
    """Отправить и записать. True — Apple принял хотя бы на одно устройство
    или банер лёг во «Уведомления». Ни того, ни другого — веху не отмечаем:
    в следующий тик окна попробуем снова."""
    if await db.has_push_today(telegram_id, local_date.isoformat(), exclude_categories=DAILY_SLOT_EXCLUDED_CATEGORIES):
        return False
    if not await db.get_push_tokens(telegram_id, "ios"):
        return False
    category = push_texts.YOU_VIDEO
    lang = i18n.get_lang()
    title, body = push_ios.you_video_alert(days, gender)
    delivery = await inbox.deliver(
        telegram_id, category, title, body, lang=lang, route=push_ios.you_video_route(days)
    )
    if not delivery.accepted and delivery.inbox_id is None:
        return False
    # Только iOS-баннер: доставку в сводке считает push_sent из apns.send_alert
    # (pushes_sent:you_video), тап — push_open от приложения (push_opens:you_video).
    await db.record_push(
        telegram_id, category, f"{title}\n{body}", local_date.isoformat(), channel=None
    )
    await db.mark_you_video_milestone(telegram_id, days)
    return True


# ---------- «Итоги года», раз в год ----------

# Окно рассылки: с 1 по 7 декабря по местной дате атлета. Неделя, а не день —
# занятый другим пушем день (has_push_today) просто сдвигает итог на завтра.
YEAR_REVIEW_MONTH = 12
YEAR_REVIEW_FIRST_DAY = 1
YEAR_REVIEW_LAST_DAY = 7


def year_review_due(local_date: dt.date) -> bool:
    return (
        local_date.month == YEAR_REVIEW_MONTH
        and YEAR_REVIEW_FIRST_DAY <= local_date.day <= YEAR_REVIEW_LAST_DAY
    )


def year_review_dedup_key(year: int) -> str:
    """Ключ дедупа в `pushes.sent_on`: один итог на год, а не на день."""
    return dt.date(year, YEAR_REVIEW_MONTH, YEAR_REVIEW_FIRST_DAY).isoformat()


async def _send_year_review_pushes(bot: Bot, hour: int) -> None:
    """Один проход по пулу дневника: у кого окно декабря и вечерний час —
    альбом года в Telegram и банер iOS на экран итога. Тренировок за год нет
    — никому ничего: звать «посмотри год» к пустому году нечестно."""
    for telegram_id, tz_offset in await db.list_engagement_eligible_user_ids():
        if telegram_id in REVIEW_ACCOUNT_IDS:
            continue
        if not should_send_feedback_now(tz_offset, hour):
            continue
        local_date = _local_now(tz_offset).date()
        if not year_review_due(local_date):
            continue
        try:
            user = await db.get_user(telegram_id)
            lang = user["lang"] if user and user["lang"] in i18n.SUPPORTED else i18n.DEFAULT_LANG
            with i18n.use_lang(lang), i18n.use_gender(i18n.user_gender(user)):
                await _send_year_review_push(bot, telegram_id, user, local_date)
            await asyncio.sleep(SEND_DELAY)
        except Exception:
            logger.exception("Failed to send the year review push to user %s", telegram_id)


async def _send_year_review_push(bot: Bot, telegram_id: int, user, local_date: dt.date) -> bool:
    import year_review
    from handlers import year_review as year_review_handlers

    category = push_texts.YEAR_REVIEW
    year = local_date.year
    key = year_review_dedup_key(year)
    if user is None or await db.has_push_on(telegram_id, category, key):
        return False
    if await db.has_push_today(telegram_id, local_date.isoformat(), exclude_categories=DAILY_SLOT_EXCLUDED_CATEGORIES):
        return False
    if await year_review.collect(telegram_id, year, user) is None:
        return False
    title, body = push_ios.year_review_alert(year)
    lang = i18n.get_lang()
    delivered = False
    if await db.get_push_tokens(telegram_id, "ios"):
        delivery = await inbox.deliver(
            telegram_id, category, title, body, lang=lang, route=push_ios.year_review_route(year)
        )
        delivered = delivery.accepted or delivery.inbox_id is not None
    message_id = None
    if user["telegram_linked"]:
        try:
            message_id = await year_review_handlers.send_year(
                bot, telegram_id, telegram_id, source="push", quiet_if_empty=True
            )
        except TelegramForbiddenError:
            await db.update_user(telegram_id, pushes_enabled=0)
        except TelegramAPIError:
            logger.exception("Failed to deliver the year review to user %s", telegram_id)
    if message_id is None and not delivered:
        return False
    await db.record_push(
        telegram_id, category, f"{title}\n{body}", key,
        channel=db.PUSH_CHANNEL_TG if message_id is not None else None, tg_message_id=message_id,
    )
    return True


# ---------- Пуши про фичи: рассказать о том, чем атлет ещё не пользовался ----------
#
# Владелец: «надо сделать пуши на механики… периодические». У дневника есть
# вещи, до которых человек сам не доходит: оценка формы по фото, «Ты через
# год», разбор техники по видео, место среди атлетов, программа от тренера,
# подход голосом. Этот пуш — приглашение попробовать одну из них, голосом
# тренера, без подколок (TONE_OF_VOICE: подколки только про пропуски).
#
# Приоритет — самый низкий из всех: проход идёт последним в тике
# (_send_daily_pushes), после сигналов дня, новичков, вехи видео, итогов года
# и вопроса об отзыве, и уходит только если сегодня ещё не было никакого пуша
# (has_push_today). Один пуш в день остаётся одним.
#
# Кому (feature_push_due + pick_features):
# - пуши включены (пул list_engagement_eligible_user_ids), не демо App Review;
# - аккаунту не меньше FEATURE_MIN_ACCOUNT_DAYS и законченных у нас тренировок
#   не меньше FEATURE_MIN_WORKOUTS: знакомство (новичок, «вторая тренировка»)
#   идёт своими пушами, и фича до первых тренировок — шум;
# - последняя тренировка у нас не старше FEATURE_ACTIVE_DAYS: ушедшего зовут
#   пропуски и «возвращение», реклама фичи мёртвому аккаунту — спам;
# - с прошлого пуша про фичу прошло не меньше FEATURE_PUSH_INTERVAL_DAYS;
# - фичей атлет ещё не пользовался (db.used_features), и про неё не говорили
#   последние FEATURE_REPEAT_DAYS (полгода; строки этих категорий чистка
#   pushes не трогает). Сначала — ещё не рассказанные, потом — рассказанные
#   раньше всех.
#
# Каналы. Фичи только из приложения (оценка формы, «Ты через год», «Среди
# атлетов») — только банером iOS и только тому, у кого есть токен и сборка не
# ниже FEATURE_MIN_APP_BUILD: в Telegram такой пуш вёл бы в никуда, а в
# старой сборке плитки нет. Голос — только Telegram: в приложении подход
# голосом не записать. Видео и программа есть и там и там — оба канала, как у
# остальных пушей. Кнопка в Telegram ведёт в саму фичу и оставляет пуш в чате.
#
# Во сколько — час сигнальных пушей (should_send_now), тихие часы поверх.

# Неделя знакомства: первые пуши у нового атлета — свои (новичок, вторая
# тренировка), фича в эти дни отняла бы у них внимание.
FEATURE_MIN_ACCOUNT_DAYS = 7
# Две законченные у нас тренировки — дневником уже пользуются, и «вторая
# тренировка» (ровно одна в дневнике) позади.
FEATURE_MIN_WORKOUTS = 2
# Тренировался у нас за последние три недели — человек здесь.
FEATURE_ACTIVE_DAYS = 21
# Между пушами про разные фичи — не меньше шести дней: реже недели не
# помнится, чаще — уже реклама.
FEATURE_PUSH_INTERVAL_DAYS = 6
# Про одну и ту же фичу — не чаще раза в полгода (решение владельца): не
# попробовал после первого раза — напомню через полгода, не раньше. Память —
# строки `feature_*` в `pushes`, чистка их не трогает.
FEATURE_REPEAT_DAYS = 182
# Сборка приложения, которая открывает пуш о фиче на самой фиче: маршрут
# {"screen": "feature"} в PushRoute (training_log_bot_ios#1161, после сборки
# 197). Старая сборка по тапу открыла бы главный экран — пуш звал бы в никуда.
FEATURE_MIN_APP_BUILD = 198

CHANNEL_TG = "tg"
CHANNEL_IOS = "ios"


@dataclass(frozen=True)
class Feature:
    """Фича для пуша. `id` — часть ключей каталога и категории
    (push_texts.FEATURE_PREFIX + id), он же цель банера iOS
    (push_ios.feature_route). `channels` — где фича есть; `tg_callback` —
    колбэк кнопки под пушем в Telegram (у фичи без Telegram — None)."""

    id: str
    channels: frozenset[str]
    tg_callback: Optional[str] = None
    # Ключ кнопки в Telegram; None — своя: push.cta.feature.<id>.
    tg_cta: Optional[str] = None

    @property
    def category(self) -> str:
        return push_texts.FEATURE_PREFIX + self.id

    @property
    def app_only(self) -> bool:
        return self.channels == frozenset({CHANNEL_IOS})


# Порядок — очередь: первым идёт первая неопробованная и ещё не рассказанная.
# Свежие фичи приложения — вперёд, они и есть то, о чём человек не знает.
FEATURES: tuple[Feature, ...] = (
    Feature("physique_check", frozenset({CHANNEL_IOS})),
    Feature("future_you", frozenset({CHANNEL_IOS})),
    # ai:videohint — подсказка, как снять подход, новым сообщением.
    Feature("video_review", frozenset({CHANNEL_TG, CHANNEL_IOS}), "ai:videohint"),
    Feature("standing", frozenset({CHANNEL_IOS})),
    # ann:buildprog — сбор программы с тренером, пуш остаётся в чате.
    Feature("ai_program", frozenset({CHANNEL_TG, CHANNEL_IOS}), "ann:buildprog"),
    # Голос пишут посреди тренировки: кнопка та же, что у пушей «пора в зал».
    Feature("voice", frozenset({CHANNEL_TG}), "push:start_workout", DEFAULT_PUSH_CTA),
)
assert tuple(f.id for f in FEATURES) == push_texts.FEATURE_IDS


def feature_push_due(today: dt.date, promoted: dict[str, str]) -> bool:
    """Прошло ли FEATURE_PUSH_INTERVAL_DAYS с последнего пуша про фичу.
    `promoted` — {категория: последний sent_on} (db.latest_push_days)."""
    last = max((d for d in (_parse_day(v) for v in promoted.values()) if d), default=None)
    return last is None or (today - last).days >= FEATURE_PUSH_INTERVAL_DAYS


def feature_channels(feature: Feature, *, telegram: bool, ios: bool, app_build: Optional[int]) -> frozenset[str]:
    """Куда этот пуш может уйти человеку: каналы фичи, которые у него есть.
    Фича только приложения — ещё и сборка не ниже FEATURE_MIN_APP_BUILD."""
    have = set()
    if telegram:
        have.add(CHANNEL_TG)
    if ios and (not feature.app_only or (app_build is not None and app_build >= FEATURE_MIN_APP_BUILD)):
        have.add(CHANNEL_IOS)
    return feature.channels & frozenset(have)


def pick_features(
    *,
    today: dt.date,
    promoted: dict[str, str],
    used: set[str],
    telegram: bool,
    ios: bool,
    app_build: Optional[int],
    available: Optional[set[str]] = None,
) -> list[tuple[Feature, frozenset[str]]]:
    """Фичи, о которых можно рассказать, по очереди FEATURES, с каналами.
    Сначала — о которых ещё не рассказывал, потом — рассказанные раньше всех.
    Пропускаются: опробованные (`used`), рассказанные меньше FEATURE_REPEAT_DAYS
    назад (`promoted`), выключенные на сервере (нет в `available`, None — все
    есть) и те, которым у человека некуда прийти."""
    found = []
    for feature in FEATURES:
        if feature.id in used:
            continue
        told = _parse_day(promoted.get(feature.category))
        if feature.category in promoted and (told is None or (today - told).days < FEATURE_REPEAT_DAYS):
            continue
        if available is not None and feature.id not in available:
            continue
        channels = feature_channels(feature, telegram=telegram, ios=ios, app_build=app_build)
        if channels:
            found.append((feature, channels))
    # Стабильная сортировка: порядок FEATURES внутри «не рассказанных» и
    # «рассказанных в один день» сохраняется.
    found.sort(key=lambda fc: _parse_day(promoted.get(fc[0].category)) or dt.date.min)
    return found


def _available_features() -> set[str]:
    """Фичи, которые сервер сейчас умеет: без ключа модели тренер, видео и
    голос молчат — звать в них нельзя."""
    available = {"physique_check", "future_you", "standing"}
    if ai_trainer.is_configured():
        available.add("ai_program")
    if config.video_analysis_available():
        available.add("video_review")
    if ai_trainer.is_voice_configured():
        available.add("voice")
    return available


async def _has_standing_place(user) -> bool:
    """Есть ли у атлета место среди атлетов хотя бы в одном упражнении. Ниже
    середины места нет (crowd_standing, решение владельца) — и звать на пустой
    экран нельзя: пуш «кое-где ты выше середины» уходит, только если это так."""
    import crowd_standing

    data = await crowd_standing.overview(user, "abs")
    return any(item.get("available") for item in data.get("items", ()))


@dataclass
class FeaturePush:
    feature: Feature
    channels: frozenset[str]


async def build_feature_push(telegram_id: int, user, today: dt.date) -> Optional[FeaturePush]:
    """Пуш про фичу на сегодня или None (правила — в шапке раздела)."""
    if await db.has_push_today(telegram_id, today.isoformat(), exclude_categories=DAILY_SLOT_EXCLUDED_CATEGORIES):
        return None
    created_at = user["created_at"]
    if not created_at or (today - local_signup_date(created_at, user["tz_offset"])).days < FEATURE_MIN_ACCOUNT_DAYS:
        return None
    if await db.count_workouts(telegram_id, in_app_only=True) < FEATURE_MIN_WORKOUTS:
        return None
    last = _parse_day(await db.last_in_app_workout_date(telegram_id))
    if last is None or (today - last).days > FEATURE_ACTIVE_DAYS:
        return None
    promoted = await db.latest_push_days(telegram_id, push_texts.FEATURE_CATEGORIES)
    if not feature_push_due(today, promoted):
        return None
    if await _training_now(telegram_id):
        return None
    candidates = pick_features(
        today=today,
        promoted=promoted,
        used=await db.used_features(telegram_id),
        telegram=bool(user["telegram_linked"]),
        ios=bool(apns.is_configured() and await db.get_push_tokens(telegram_id, "ios")),
        app_build=whats_new.app_build(await db.latest_app_version(telegram_id)),
        available=_available_features(),
    )
    for feature, channels in candidates:
        if feature.id == "standing" and not await _has_standing_place(user):
            continue
        return FeaturePush(feature, channels)
    return None


async def _deliver_feature(bot: Bot, telegram_id: int, push: FeaturePush, local_date: dt.date) -> bool:
    """Отправить по каналам пуша и записать. True — ушло хотя бы куда-то.
    Ни Telegram, ни банер не приняли — не пишем: следующий день попробует снова."""
    global _push_image_file_id
    feature = push.feature
    category = feature.category
    delivered_ios = False
    title = body = ""
    if CHANNEL_IOS in push.channels:
        title, body = push_ios.feature_alert(feature.id)
        try:
            delivery = await inbox.deliver(
                telegram_id, category, title, body, lang=i18n.get_lang(), route=push_ios.feature_route(feature.id),
            )
            delivered_ios = bool(delivery.accepted) or delivery.inbox_id is not None
        except Exception:
            logger.exception("Failed to send the feature push banner to user %s", telegram_id)
    text = f"{title}\n{body}"
    message_id = None
    if CHANNEL_TG in push.channels:
        text = i18n.t(f"push.feature.{feature.id}")
        kb = keyboards.push_cta_keyboard(
            feature.tg_cta or f"push.cta.feature.{feature.id}", callback_data=feature.tg_callback,
        )
        try:
            message = await _send_push_photo(bot, telegram_id, PushDecision(category, text), kb)
        except TelegramForbiddenError:
            logger.info("User %s blocked the bot, disabling pushes", telegram_id)
            await db.update_user(telegram_id, pushes_enabled=0)
        except TelegramAPIError:
            logger.exception("Failed to deliver the feature push to user %s", telegram_id)
        else:
            message_id = getattr(message, "message_id", None)
            if _push_image_file_id is None and getattr(message, "photo", None):
                _push_image_file_id = message.photo[-1].file_id
    if message_id is None and not delivered_ios:
        return False
    await db.record_push(
        telegram_id, category, text, local_date.isoformat(),
        channel=db.PUSH_CHANNEL_TG if message_id is not None else None, tg_message_id=message_id,
    )
    return True


async def _send_feature_pushes(bot: Bot, hour: int) -> None:
    """Один проход по пулу дневника в час сигнальных пушей: кому сегодня
    сказать нечего, а фича ещё не опробована — пуш про неё."""
    for telegram_id, tz_offset in await db.list_engagement_eligible_user_ids():
        if telegram_id in REVIEW_ACCOUNT_IDS:
            continue
        if not should_send_now(tz_offset, hour):
            continue
        local_date = _local_now(tz_offset).date()
        try:
            user = await db.get_user(telegram_id)
            if user is None:
                continue
            lang = user["lang"] if user["lang"] in i18n.SUPPORTED else i18n.DEFAULT_LANG
            with i18n.use_lang(lang):
                push = await build_feature_push(telegram_id, user, local_date)
                if push is None:
                    continue
                if await _deliver_feature(bot, telegram_id, push, local_date):
                    await asyncio.sleep(SEND_DELAY)
        except Exception:
            logger.exception("Failed to send the feature push to user %s", telegram_id)


# ---------- еженедельная сводка воронки, владельцу ----------

# Отдельная категория пуша (см. db.pushes) — переиспользует ту же таблицу и
# тот же приём дедупа, что и обычные пуши, только ключ дедупа — не
# календарный день, а дата понедельника: одна сводка в неделю, а не в день.
ADMIN_FUNNEL_DIGEST_CATEGORY = "admin_funnel_digest"
ADMIN_DIGEST_WEEKDAY = 0  # понедельник
# Утро, а не вечер (в отличие от ENGAGEMENT_HOUR): это отчёт о прошедшей
# неделе, а не напоминание тренироваться, и его логичнее увидеть с самого утра
# в понедельник, а не вперемешку с пушами атлетам вечером.
ADMIN_DIGEST_HOUR = 9
ADMIN_DIGEST_LOOKBACK_DAYS = 7


async def _maybe_send_admin_funnel_digest(bot: Bot) -> None:
    """Раз в неделю — по понедельникам, утром по часовому поясу самого
    админа — сводка воронки новичка за последние 7 дней (см.
    db.onboarding_funnel и acquisition.build_weekly_funnel_digest).

    Встроено в тот же часовой тик, что и обычные пуши (run_daily_engagement_job),
    а не заведено отдельным циклом: планировщик один, и ещё один пункт
    еженедельной проверки — не повод плодить второй asyncio-луп.
    """
    if not config.ADMIN_ID:
        return
    admin = await db.get_user(config.ADMIN_ID)
    tz_offset = admin["tz_offset"] if admin else 0
    local_now = _local_now(tz_offset)
    if local_now.weekday() != ADMIN_DIGEST_WEEKDAY or local_now.hour != ADMIN_DIGEST_HOUR:
        return
    monday = local_now.date().isoformat()
    if await db.has_push_on(config.ADMIN_ID, ADMIN_FUNNEL_DIGEST_CATEGORY, monday):
        return
    rows = await db.onboarding_funnel(ADMIN_DIGEST_LOOKBACK_DAYS)
    text = acquisition.build_weekly_funnel_digest(rows, ADMIN_DIGEST_LOOKBACK_DAYS)
    try:
        await bot.send_message(config.ADMIN_ID, text, parse_mode="HTML")
    except TelegramAPIError:
        logger.exception("Failed to deliver the weekly funnel digest to the admin")
        return
    await db.record_push(config.ADMIN_ID, ADMIN_FUNNEL_DIGEST_CATEGORY, text, monday)


def _seconds_until_next_hour() -> float:
    now = timeutil.utc_now()
    nxt = (now + dt.timedelta(hours=1)).replace(minute=0, second=0, microsecond=0)
    return (nxt - now).total_seconds()


async def run_daily_engagement_job(bot: Bot) -> None:
    if not config.ENGAGEMENT_ENABLED:
        return
    while True:
        await asyncio.sleep(_seconds_until_next_hour())
        try:
            await _send_daily_pushes(bot)
        except Exception:
            logger.exception("Daily engagement job failed")
