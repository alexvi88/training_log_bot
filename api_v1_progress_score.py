"""REST `/v1` для «Оценки» 0–10 (GET /v1/progress/score) — только чтение.

Формула и статусы — progress_score (там же почему так); здесь только перевод в
JSON, подписи частей и реплика тренера. Тексты — на языке атлета: язык
выставляет authed_user на весь запрос. Имена упражнений — `display_name`
атлета, группы — каталожные, переведённые здесь; e1RM — в единицах атлета
(веса в базе уже лежат в них, users.unit).

`?days=` — длина ряда `history`: 28 (по умолчанию), 90 или 365; точка — на
каждый седьмой день назад от сегодня (5, 13 и 53 точек), у каждой —
`delta_7d` к оценке за 7 дней до неё.

`?as_of=YYYY-MM-DD` — весь отчёт так, будто сегодня этот день (неделя,
выбранная на графике приложения): та же функция с D = as_of, ряд — назад от
него, одна загрузка подходов, как без него.

`coach_line` — реплика тренера для экрана оценки (может назвать упражнение и
группу), `widget_line` — короткая строка для виджета на вкладках «Меню» и
«Тренировка»: без имён упражнений и групп, одна на семейство рычага.
Другое значение — 400 с текстом на языке атлета, а не тихая подмена: приложение
шлёт только эти три, и чужое число — ошибка клиента, которую лучше увидеть.
"""

from __future__ import annotations

import datetime as dt
from typing import Any, Callable, Optional

from starlette.requests import Request
from starlette.routing import Route

import formatting
import i18n
import progress_score
import seed_data
import timeutil
from api_v1_common import ApiError, JSONResponse, authed_user


def _r(value: Optional[float], digits: int = 1) -> Optional[float]:
    return None if value is None else round(value, digits)


def _reps(value: Optional[float]) -> Optional[int]:
    return None if value is None else int(value)


def _group_name(group: str, lang: Optional[str] = None) -> str:
    """Группа каталога на языке `lang` — у тренера это язык атлета (его
    данные), у самого атлета — язык запроса."""
    return seed_data.localized_muscle_group_name(group, lang or i18n.get_lang())


def _date_text(day: dt.date, today: dt.date) -> str:
    return formatting.format_day_month_ru(day, today)


def _detail(s: progress_score.DayScore, part: progress_score.Part, today: dt.date, for_coach: bool = False) -> str:
    if s.status in ("empty", "paused"):
        return ""
    d = part.detail
    if part.key == "progression":
        if part.points is not None:
            # Тренеру — об атлете в третьем лице («прибавляет»), а не «прибавляешь».
            key = "progress_score.detail.progression_client" if for_coach else "progress_score.detail.progression"
            return i18n.t(key, up=d["up"], n=d["n"])
        if s.progression_from is not None:
            return i18n.t("progress_score.detail.progression_from", date=_date_text(s.progression_from, today))
        return i18n.t("progress_score.detail.progression_none")
    if part.key == "regularity":
        # Неделя с одной тренировкой — половина балла: подпись называет и её.
        if d["half"]:
            return i18n.t("progress_score.detail.regularity_half", full=d["full"], n=d["n"], half=d["half"])
        return i18n.t("progress_score.detail.regularity", full=d["full"], n=d["n"])
    if part.points is None:
        return i18n.t("progress_score.detail.volume_none")
    if d["deload"]:
        return i18n.t("progress_score.detail.volume_deload")
    return i18n.t("progress_score.detail.volume", full=d["full"], n=d["n"])


# Рычаг → строка виджета (progress_score.widget.*): без имён упражнений и групп.
# None — рычага нет, всё по плану.
_WIDGET_KEY = {
    None: "all_good",
    "empty": "empty",
    "paused": "paused",
    "paused_no_score": "paused",
    "calibrating": "calibrating",
    "calibrating_keep": "calibrating",
    "comeback": "comeback",
    "progression_from": "progression_from",
    "lift_down": "lift_down",
    "lift_down_reps": "lift_down",
    "lift_flat": "lift_flat",
    "lift_flat_reps": "lift_flat_reps",
    "lift_up": "lift_up",
    "lift_up_reps": "lift_up",
    "regularity_none": "regularity_none",
    "regularity_one": "regularity_one",
    "regularity_keep": "regularity_keep",
    "volume_more": "volume",
    "volume_zero": "volume",
    "volume_keep": "volume_keep",
    "balance": "balance",
}


def widget_line(lever: Optional[progress_score.Lever]) -> str:
    return i18n.t(f"progress_score.widget.{_WIDGET_KEY[lever.kind if lever else None]}")


def coach_line(
    lever: Optional[progress_score.Lever], unit: str, today: dt.date,
    data_lang: Optional[str] = None, shown_name: Optional[Callable[[str], str]] = None,
) -> str:
    if lever is None:
        return i18n.t("progress_score.coach.all_good")
    params = dict(lever.params)
    if "group" in params:
        params["group"] = _group_name(params["group"], data_lang)
    if "exercise" in params and shown_name is not None:
        params["exercise"] = shown_name(params["exercise"])
    if "date" in params:
        params["date"] = _date_text(params["date"], today)
    if "step" in params:
        params["step"] = f"{params['step']}{formatting.unit_label(unit)}"
    if "score" in params:
        params["score"] = formatting.format_weight(params["score"])
    return i18n.t(f"progress_score.coach.{lever.kind}", **params)


def _history_point(h: progress_score.DayScore, delta: Optional[float]) -> dict[str, Any]:
    point: dict[str, Any] = {"date": h.day.isoformat(), "score": h.score, "delta_7d": delta}
    for p in h.parts:
        point[p.key] = _r(p.points)
    return point


def summary_json(rep: progress_score.ScoreReport) -> dict[str, Any]:
    """Оценка одной строкой — в списке клиентов у тренера: статус, число и
    изменение за неделю. `score` — `null`, пока оценки нет (пусто,
    калибровка, пауза): число без данных не показываем."""
    s = rep.today
    return {"status": s.status, "score": s.score, "delta_7d": rep.delta_7d}


def report_json(
    rep: progress_score.ScoreReport, unit: str, *,
    data_lang: Optional[str] = None, shown_name: Optional[Callable[[str], str]] = None, for_coach: bool = False,
) -> dict[str, Any]:
    """Весь разбор оценки. У атлета — всё на языке запроса. У живого тренера
    (`for_coach`, api_v1_coach) подписи и реплика — на языке тренера, а данные
    атлета — группы на его языке `data_lang`, имена упражнений через
    `shown_name` (coach_service.client_exercise_name)."""
    name = shown_name or (lambda n: n)
    s = rep.today
    today = s.day
    best = rep.best
    calibration = None
    if s.status == "calibrating":
        calibration = {
            "ready_on": s.ready_on.isoformat(),
            "days_done": (today - s.phase.start_day).days,
            "days_total": s.calibration_days,
            "workouts": s.phase.workouts_since_start,
        }
    paused = None
    if s.status == "paused":
        paused = {
            "days": s.pause_days,
            "last_score": s.last_score,
            "last_date": s.last_score_date.isoformat() if s.last_score_date else None,
        }
    return {
        "status": s.status,
        "score": s.score,
        "delta_7d": rep.delta_7d,
        "title": i18n.t("progress_score.title"),
        "coach_line": coach_line(s.lever, unit, today, data_lang, shown_name),
        "widget_line": widget_line(s.lever),
        "parts": [
            {
                "key": p.key,
                "points": _r(p.points),
                "max": p.max,
                "label": i18n.t(f"progress_score.part.{p.key}"),
                "detail": _detail(s, p, today, for_coach),
            }
            for p in s.parts
        ],
        "history": [_history_point(h, delta) for h, delta in zip(rep.history, rep.history_deltas, strict=True)],
        "best": {"date": best.day.isoformat(), "score": best.score} if best else None,
        "period_days": rep.period_days,
        "lifts": [
            {
                "exercise_id": lift.exercise_id,
                "name": name(lift.name),
                # Упражнение своим весом меряется повторами: e1RM у него нет.
                "baseline_e1rm": None if lift.by_reps else _r(lift.baseline),
                "current_e1rm": None if lift.by_reps else _r(lift.current),
                "baseline_reps": _reps(lift.baseline) if lift.by_reps else None,
                "current_reps": _reps(lift.current) if lift.by_reps else None,
                "change_pct": _r(lift.change_pct),
                "points": _r(lift.points, 2),
                "rated": lift.rated,
            }
            for lift in s.lifts
        ],
        "groups": [
            {
                "name": _group_name(g.group, data_lang),
                "sets_7d": g.sets_7d,
                "sets_28d": g.sets_28d,
                # Карточка объёма рисует это: среднее за неделю по тем же
                # неделям, что и балл, и подходы по неделям `weeks` (по порядку).
                "sets_per_week": round(g.sets_per_week, 1),
                "week_sets": list(g.week_sets),
                "points": _r(g.points, 2),
                "neglected": g.neglected,
            }
            for g in s.groups
        ],
        "weeks": [
            {
                "start": w.start.isoformat(),
                "end": w.end.isoformat(),
                "workouts": w.workouts,
                "counted": w.counted,
                "deload": w.deload,
            }
            for w in s.weeks
        ],
        "deload": s.deload,
        "unit": unit,
        "progression_from": s.progression_from.isoformat() if s.progression_from else None,
        "calibration": calibration,
        "paused": paused,
    }


# Как далеко назад можно открыть оценку недели (`?as_of=`): длина самого
# длинного ряда.
AS_OF_MAX_DAYS = max(progress_score.PERIODS)


def _as_of(raw: str, today: dt.date) -> dt.date:
    """День, на который считать отчёт целиком (`?as_of=YYYY-MM-DD`, неделя,
    выбранная на графике): не в будущем и не старше AS_OF_MAX_DAYS. День до
    первой тренировки — не ошибка: отчёт честно скажет `empty`/`calibrating`."""
    try:
        day = dt.date.fromisoformat(raw)
    except ValueError:
        day = None
    if day is None or len(raw) != 10 or day > today or (today - day).days > AS_OF_MAX_DAYS:
        raise ApiError(
            400, "bad_score_as_of", f"as_of must be a date within the last {AS_OF_MAX_DAYS} days",
            key="api.error.bad_score_as_of",
        )
    return day


async def report_for(request: Request, user_id: int, user: Any) -> progress_score.ScoreReport:
    """Отчёт атлета `user` по `?days=` и `?as_of=` запроса — одна разборка
    параметров у своей оценки и у оценки клиента тренером."""
    raw = request.query_params.get("days")
    period = progress_score.HISTORY_DAYS
    if raw is not None:
        if not raw.isdigit() or int(raw) not in progress_score.PERIODS:
            raise ApiError(400, "bad_score_days", "days must be 28, 90 or 365", key="api.error.bad_score_days")
        period = int(raw)
    today = timeutil.user_today(user)
    as_of = request.query_params.get("as_of")
    if as_of is not None:
        today = _as_of(as_of, today)
    return await progress_score.collect(user_id, user, today, period)


async def get_progress_score(request: Request) -> JSONResponse:
    """Оценка на сегодня (местный день атлета), её разбор и ряд за `?days=`."""
    user_id, user = await authed_user(request)
    rep = await report_for(request, user_id, user)
    return JSONResponse(report_json(rep, user["unit"]))


routes = [
    Route("/progress/score", get_progress_score, methods=["GET"]),
]
