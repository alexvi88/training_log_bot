"""REST `/v1` для экрана прогресса упражнения (домен: прогресс) — только чтение.

Тот же график и тот же текст, что бот рисует картинкой
(handlers/history.py._render_progress_view + charts.render_metric_over_sessions),
но структурой: приложение рисует нативно и НИЧЕГО не считает само.

Почему это важно именно здесь. Раньше клиент получал сырые подходы
(`GET /exercises/{id}/progress`) и строил график сам — и ошибался трижды
подряд: точка на каждый подход (линия пилила внутри одной тренировки), по оси
вес снаряда вместо e1RM, ни тренда, ни периода. Считает всё это
progress_data.chart_series — один расчёт на бота и на приложение, — а здесь
остаётся перевод в JSON. Старый эндпоинт с подходами не трогаем: он про
«покажи мне мою историю», а этот — про экран прогресса.

Что в ответе, кроме чисел:
  - `metric` — "e1rm" или "reps": у упражнения своим весом килограммов нет
    вовсе, и ось подписывается повторами. Решает это не клиент, а тот же
    признак, по которому решает бот (SessionStats.is_bodyweight_mode);
  - `metric_label`, `comparison.text` — готовые локализованные строки. Довод
    тот же, что у достижений и сводки: формулировка живёт в locales/*.json
    одним экземпляром, а не вторым — в уже установленной версии приложения;
  - `bodyweight_exercise` и `max_reps` у точки — для вкладки «Макс. повторы»
    в приложении: у подтягиваний и брусьев она открывается первой.

Поэтому сборка обёрнута в i18n.use_lang(user["lang"]) — как в
api_v1_achievements и api_v1_dashboard. Без обёртки языком ответа стал бы тот,
который первым дёрнул модуль в этом процессе (CLAUDE.md, «Ловушка,
встретившаяся шесть раз»), и англоязычный атлет получил бы русский текст.
"""

from __future__ import annotations

import datetime as dt
from typing import Any, Iterable, Optional

from starlette.requests import Request
from starlette.routing import Route

import analytics
import cardio_records
import db
import formatting
import i18n
import keyboards
import progress_data
import progression_data
import seed_data
import timeutil
from api_v1_common import ApiError, JSONResponse, authed_user, authed_user_id, query_excluded_workouts, query_int

# Потолок `limit`. Бот под кнопкой «все» шлёт 9999 (keyboards.progress_chart_keyboard),
# так что потолок обязан быть выше — иначе «все» молча превратилось бы в «часть».
# Тянуть лишнего из базы он не даёт: история упражнения читается целиком в любом
# случае (рекорды считаются по ней всегда), а limit только режет уже собранный
# список в памяти.
MAX_LIMIT = 10_000


async def _owned_exercise(exercise_id: int, user_id: int):
    """Та же проверка владения, что и в api_v1.py: id из URL мог быть угадан
    и принадлежать чужому упражнению."""
    exercise = await db.get_exercise(exercise_id)
    if exercise is None or exercise["user_id"] != user_id:
        raise ApiError(404, "not_found", "exercise not found")
    return exercise


def _local_date(started_at: str, user) -> str:
    """YYYY-MM-DD того дня, которым тренировка значится у атлета — тот же
    сдвиг на users.tz_offset, что у истории и календаря (db._local_day)."""
    return timeutil.to_user_local(dt.datetime.fromisoformat(started_at), user).date().isoformat()


def _point_value(value: float, is_bodyweight: bool) -> float | int:
    """Повторы — целым числом, e1RM — с одним знаком.

    Один знак, а не сырой float: e1RM — это оценка, и «34.79999999999999» на
    оси графика точнее не делает, зато ломает сравнение в тестах клиента.
    """
    return int(value) if is_bodyweight else round(value, 1)


def _trend_json(points: list, values: list) -> Optional[dict[str, Any]]:
    """Та же analytics.linear_trend, что рисует пунктир на графике бота.

    `null` при одной точке (и при пустой истории): наклон по одной точке — это
    не «ноль роста», а «не о чем говорить», и нулём клиент нарисовал бы
    горизонтальную линию тренда там, где линии быть не должно.
    """
    trend = analytics.linear_trend(points)
    if trend is None:
        return None
    return {
        "slope_per_week": round(trend.slope_per_week, 2),
        # Изменение считается по ПОКАЗАННЫМ значениям (уже округлённым), а не по
        # исходным: клиент вычитает первую точку из последней прямо на экране, и
        # расхождение в десятую выглядело бы как ошибка сервера.
        "total_change": round(values[-1] - values[0], 1),
    }


def _records_json(book: Optional[analytics.GoldBook], is_bodyweight: bool) -> Optional[dict[str, Any]]:
    """Рекорды — по ВСЕЙ истории, а не по выбранному периоду, и из того же
    analytics.gold_book, что бот печатает блоком «золото» под графиком.

    Так же, как у бота: переключение «10 / 20 / все» меняет график и дельту, но
    рекорд остаётся рекордом — иначе он «терялся» бы при выборе короткого
    периода. `null`, когда записанных подходов нет вовсе. Какой подход
    «лучший» — progress_data.best_set_json (то же правило у «Прогресса
    клиента» тренера).
    """
    summary = progress_data.best_set_json(book, is_bodyweight)
    if summary is None:
        return None
    records = {key: summary[key] for key in ("best_weight", "best_set", "best_e1rm")}
    # Лучшие повторы в одном подходе за всю историю — рекорд упражнения своим
    # весом (подтягивания, брусья): приложение ставит его на место «лучшего
    # веса», когда по умолчанию на графике «Макс. повторы».
    records["best_reps"] = book.max_reps
    return records


def _comparison_json(
    values: list[float], is_bodyweight: bool, full: bool, unit: str
) -> Optional[dict[str, Any]]:
    """Заголовочная строка экрана прогресса: «e1RM: ↑12.5кг с первой тренировки».

    Считается по КРАЮ показанного окна (первая точка против последней), ровно
    как у бота в formatting.format_progress_screen, а не по двум последним
    тренировкам (analytics.compare_to_previous_session — это про карточку
    только что законченной тренировки, другой экран). Иначе число в заголовке
    спорило бы с нарисованной рядом линией: она про весь период, а он — про
    последний день.

    `null`, когда точка одна: сравнивать не с чем, и бот в этом случае пишет
    не дельту, а приглашение сходить второй раз.
    """
    if len(values) < 2:
        return None
    since = i18n.t("progress.since_first") if full else i18n.t("progress.since_period")
    raw = values[-1] - values[0]
    delta = raw
    if is_bodyweight:
        text = i18n.t("progress.reps_delta", delta=formatting.format_delta_reps(int(delta)), since=since)
    elif delta < 0 and analytics.e1rm_change_is_noise(values[0], values[-1], unit):
        # «↓0.1кг с первой тренировки» красной стрелкой — неправда о данных:
        # это шум, а не спад. delta — 0 (приложение красит по его знаку),
        # честная разница — в raw_delta.
        delta = 0.0
        text = i18n.t("progress.e1rm_flat", since=since)
    else:
        text = i18n.t("progress.e1rm_delta", delta=formatting.format_delta(delta, unit), since=since)
    trend = "up" if delta > 0 else ("down" if delta < 0 else "flat")
    return {"delta": round(delta, 1), "raw_delta": round(raw, 1), "trend": trend, "text": text}


async def series_payload(
    exercise_id: int, owner: Any, limit: int, excluded: Iterable[int] = ()
) -> dict[str, Any]:
    """Ответ экрана прогресса упражнения — одна сборка на атлета
    (`GET /exercises/{id}/progress/sessions`) и на его тренера
    (`GET /coach/clients/{id}/exercises/{exercise_id}/progress`): тот же экран
    приложения рисует оба, и разойтись им нечем.

    `owner` — хозяин упражнения: по ЕГО формуле e1RM, в ЕГО единице и по ЕГО
    поясу (местный день точки). Подписи — на текущем языке (i18n.get_lang):
    атлету обработчик ставит язык атлета, тренеру язык тренера ставит
    `authed_user_id`. Своего `use_lang` здесь нет нарочно.
    """
    excluded = set(excluded)
    exercise = await db.get_exercise(exercise_id)
    if seed_data.is_cardio(exercise):
        return await _cardio_series_payload(exercise_id, owner, limit, excluded)
    sessions = await progress_data.load_sessions(exercise_id, owner["e1rm_formula"])
    # Тренировка, ждущая окна «Вернуть», выпадает до всех расчётов — из точек,
    # тренда, рекордов и сравнения разом (см. query_excluded_workouts).
    if excluded:
        sessions = [s for s in sessions if s.workout_id not in excluded]
    series = progress_data.chart_series(sessions)
    notes = await db.list_workout_notes_for_exercise(exercise_id)
    # По ВСЕЙ истории упражнения, а не по показанному окну: RPE — не то, что
    # меняется от периода к периоду, а факт «этим упражнением вообще
    # пользуются RPE», и клиенту он нужен ровно чтобы решить, объяснять ли
    # смысл @9 в подсказке под графиком (см. progress.e1rm_hint).
    has_rpe = any(s.rpe is not None for session in sessions for s in session.sets)

    shown = series.sessions[-limit:]
    moments = series.points[-limit:]
    values = [_point_value(v, series.is_bodyweight) for _, v in moments]

    return {
        "metric": "reps" if series.is_bodyweight else "e1rm",
        "metric_label": i18n.t("history.chart_metric_reps") if series.is_bodyweight else "e1RM",
        # У повторов единицы нет — не «штуки», а ничего: подпись оси целиком
        # в metric_label. null, а не пустая строка, по той же причине, что у
        # подписи плитки в api_v1_dashboard: клиент решает по наличию.
        "unit": None if series.is_bodyweight else formatting.unit_label(owner["unit"]),
        # Упражнение своим весом по каталогу (exercises.bodyweight_load —
        # подтягивания, брусья, отжимания; ставится из
        # seed_data.BODYWEIGHT_TEMPLATES). Это признак УПРАЖНЕНИЯ, а не
        # истории — в отличие от `metric`: подтягивания с поясом или с
        # записанным весом тела идут в e1RM, но главный вопрос у них всё равно
        # «сколько раз подтянулся». По нему приложение открывает график на
        # «Макс. повторы» (`max_reps` у точки).
        "bodyweight_exercise": bool(exercise) and (exercise["bodyweight_load"] or "none") != "none",
        "points": [
            {
                # Местный день атлета, а не UTC-дата строки: приложение
                # читает поле календарным днём, и вечерняя тренировка у
                # UTC-5 (или утренняя у UTC+10) вставала точкой на соседний.
                "date": _local_date(s.started_at, owner),
                "workout_id": s.workout_id,
                "value": value,
                "top_set": (
                    formatting.format_set(s.top_set.weight, s.top_set.reps)
                    if s.top_set
                    else None
                ),
                "sets": len(s.sets),
                # Все подходы тренировки строкой («110×8, 100×10 @9») — как
                # бот печатает их в истории прогресса
                # (formatting._progress_session_block). Список «подходы по
                # дням» в приложении больше не ходит за ними отдельным
                # запросом сырой истории — у тренера такой ручки и нет.
                "sets_text": ", ".join(formatting.format_set(x.weight, x.reps, x.rpe) for x in s.sets),
                # Ещё две величины той же тренировки — для переключателя
                # «вес / e1RM / тоннаж» у графика в приложении. Добавлены
                # рядом с `value`, а не вместо: `value` по-прежнему e1RM
                # (или повторы), и уже установленные версии приложения
                # читают только его. Считаются по тому же db.load_of, что
                # и e1RM (см. progress_data.load_sessions), в единицах
                # атлета; тоннаж — сумма вес×повторы, как у бота
                # (analytics.SessionStats.tonnage).
                "max_weight": round(max((x.weight for x in s.sets), default=0.0), 1),
                "tonnage": round(s.tonnage, 1),
                # Лучшие повторы в одном подходе этой тренировки — вкладка
                # «Макс. повторы». Считаются по всем подходам, с весом и
                # без (0×12 и +10×6 → 12), тем же max_reps_in_set, что
                # `value` в режиме повторов.
                "max_reps": s.max_reps_in_set,
                "note": notes.get(s.workout_id),
                # Кардио за тренировку — только у кардио-упражнения
                # (_cardio_series_payload); у силового null.
                "duration_sec": None,
                "distance_m": None,
            }
            for s, value in zip(shown, values, strict=True)
        ],
        "trend": _trend_json(moments, values),
        "records": _records_json(
            analytics.gold_book(sessions, owner["e1rm_formula"]), series.is_bodyweight
        ),
        "comparison": _comparison_json(
            values, series.is_bodyweight, len(shown) == len(series.points), owner["unit"]
        ),
        "has_rpe": has_rpe,
        # Рекорды кардио — только у кардио-упражнения (_cardio_series_payload).
        "cardio_records": None,
    }


async def _cardio_series_payload(
    exercise_id: int, owner: Any, limit: int, excluded: set[int]
) -> dict[str, Any]:
    """Прогресс кардио-упражнения: точка на тренировку, `value` — минуты,
    `duration_sec`/`distance_m` — суммы за тренировку, `metric: "cardio"`.
    e1RM, тоннажа и рекордов у кардио нет — `records`/`comparison` null."""
    rows = [
        r for r in await db.list_sets_for_exercise(exercise_id)
        if db.is_cardio_set(r) and r["workout_id"] not in excluded
    ]
    by_workout: dict[int, list[Any]] = {}
    for r in rows:
        by_workout.setdefault(r["workout_id"], []).append(r)
    notes = await db.list_workout_notes_for_exercise(exercise_id)
    points = []
    for workout_id, sets in by_workout.items():
        seconds = sum(int(x["duration_sec"]) for x in sets)
        distances = [x["distance_m"] for x in sets if x["distance_m"]]
        points.append({
            "date": _local_date(sets[0]["started_at"], owner),
            "workout_id": workout_id,
            "value": round(seconds / 60, 1),
            "top_set": None,
            "sets": len(sets),
            "sets_text": ", ".join(
                formatting.format_cardio(x["duration_sec"], x["distance_m"], owner["unit"]) for x in sets
            ),
            "max_weight": 0.0,
            "tonnage": 0.0,
            "max_reps": 0,
            "note": notes.get(workout_id),
            "duration_sec": seconds,
            "distance_m": round(sum(distances), 1) if distances else None,
        })
    shown = points[-limit:]
    longest = await cardio_records.longest_duration(exercise_id, excluded)
    return {
        "metric": "cardio",
        "metric_label": i18n.t("cardio.metric_label"),
        "unit": None,
        "bodyweight_exercise": False,
        "points": shown,
        "trend": None,
        "records": None,
        "comparison": None,
        "has_rpe": False,
        # Рекорд кардио — только по времени: самый долгий отрезок за всю
        # историю (импорт считается, как у силовых рекордов). Ключи есть
        # всегда; кардио-подходов нет — null.
        "cardio_records": {
            "longest_duration_sec": longest[0] if longest else None,
            "longest_duration_date": _local_date(longest[1], owner) if longest else None,
        },
    }


async def exercise_progress_sessions(request: Request) -> JSONResponse:
    """График прогресса упражнения: ОДНА точка на тренировку, посчитанная сервером.

    `limit` — сколько последних тренировок показать (10, 20 или «все» — те же
    значения, что у кнопок бота, keyboards.progress_chart_keyboard); по
    умолчанию keyboards.DEFAULT_PROGRESS_LIMIT. Режется хвост, а не начало:
    экран прогресса — про то, что происходит сейчас.

    Всё, что клиенту остаётся, — нарисовать: значения точек уже посчитаны по
    формуле этого атлета (users.e1rm_formula) и в его единицах (веса лежат в
    базе уже в них, см. db.scale_user_set_weights), подписи — на его языке.
    Сборка — series_payload (она же у тренера).
    """
    user_id, user = await authed_user(request)
    exercise_id = int(request.path_params["exercise_id"])
    await _owned_exercise(exercise_id, user_id)

    limit = query_int(
        request, "limit", keyboards.DEFAULT_PROGRESS_LIMIT, minimum=1, maximum=MAX_LIMIT
    )
    excluded = query_excluded_workouts(request)
    with i18n.use_lang(user["lang"]):
        payload = await series_payload(exercise_id, user, limit, excluded)
    if excluded:
        payload["excluded_workout_ids"] = list(excluded)
    return JSONResponse(payload)


async def next_target(request: Request) -> JSONResponse:
    """Подсказка прогрессии для упражнения в идущей тренировке.

    `{"hint": null}` — это разом «тумблер выключен», «истории нет» и
    «предлагать нечего»: клиенту во всех трёх случаях нужно одно и то же —
    не рисовать строку, — а различать их значило бы выставить наружу
    внутренности расчёта. У занесения задним числом подсказки нет по тому же
    правилу, что и в боте.

    Считает `progression_data` — тот же модуль, из которого берёт строку
    экран записи подхода в боте. Второго мнения о весе на штанге у одного
    человека быть не должно.
    """
    user_id = await authed_user_id(request)
    user = await db.get_user(user_id)
    if user is None:
        raise ApiError(404, "not_found", "user not found")
    workout_id = int(request.path_params["workout_id"])
    workout = await db.get_workout(workout_id)
    if workout is None or workout["user_id"] != user_id:
        raise ApiError(404, "not_found", "workout not found")
    exercise_id = int(request.path_params["exercise_id"])
    await _owned_exercise(exercise_id, user_id)
    return JSONResponse(
        {"hint": await progression_data.hint_for_workout(workout_id, exercise_id, user)}
    )


routes = [
    Route(
        "/exercises/{exercise_id:int}/progress/sessions",
        exercise_progress_sessions,
        methods=["GET"],
    ),
    Route(
        "/workouts/{workout_id:int}/exercises/{exercise_id:int}/next-target",
        next_target,
        methods=["GET"],
    ),
]
