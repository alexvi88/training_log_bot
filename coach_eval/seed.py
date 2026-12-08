"""Атлет кейса — заводится во временной базе евала (см. coach_eval/__init__.py).

Схема атлета — в докстринге пакета. Здесь только запись: пользователь, язык,
пол, единица, профиль, вес тела, история (сгенерированная и явная), перенос
из другого приложения, идущая тренировка, сохранённые программы. Пишется теми
же функциями `db`, что и у бота (тот же приём, что у review_demo.seed_history),
— тренер читает это своими инструментами ровно как живой дневник.

Возвращает «факты» о засеянном: лучшие веса, число тренировок, последний вес
тела. Они идут судье (что тренер мог знать) и проверкам `numbers`
(`{"fact": "best_weight:Жим штанги лёжа"}`).
"""

from __future__ import annotations

import datetime as dt
import json
from typing import Any, Optional

import db
import i18n
import timeutil

_SESSION_HOUR = 18
_BETWEEN_SETS = dt.timedelta(minutes=3)
_BETWEEN_EXERCISES = dt.timedelta(minutes=4)


def _iso(moment: dt.datetime) -> str:
    return moment.isoformat(timespec="seconds")


def _round_to(value: float, step: float) -> float:
    return round(round(value / step) * step, 2) if step else value


def _session_days(weeks: int, weekdays: list[int], end_days_ago: int, today: dt.date) -> list[dt.date]:
    """Дни сессий за `weeks` недель по дням недели `weekdays` (0 — пн), последняя —
    не позже чем `end_days_ago` дней назад. Старые первыми."""
    last = today - dt.timedelta(days=max(0, end_days_ago))
    first = last - dt.timedelta(weeks=weeks)
    days = []
    day = first
    while day <= last:
        if day.weekday() in weekdays:
            days.append(day)
        day += dt.timedelta(days=1)
    return days


def _sets_of(spec: dict[str, Any], progress: float, step: float) -> list[tuple[float, int]]:
    """Подходы упражнения генератора на доле пути `progress` (0…1)."""
    sets = int(spec.get("sets", 3))
    if "start" in spec:
        start = float(spec["start"])
        end = float(spec.get("end", start))
        weight = _round_to(start + (end - start) * progress, float(spec.get("step", step)))
    else:
        weight = 0.0
    reps_start = int(spec.get("reps_start", spec.get("reps", 8)))
    reps_end = int(spec.get("reps_end", reps_start))
    reps = round(reps_start + (reps_end - reps_start) * progress)
    return [(weight, reps)] * sets


async def _exercise_id(user_id: int, name: str, cache: dict[str, int]) -> int:
    if name not in cache:
        ex_id = await db.get_or_create_user_exercise_by_name(user_id, name)
        if ex_id is None:
            raise ValueError(f"нет такого упражнения в каталоге: {name!r}")
        cache[name] = ex_id
    return cache[name]


async def _write_workout(
    user_id: int, day: dt.date, plan: list[tuple[str, list[tuple[float, int]]]], tz_offset: int,
    ids: dict[str, int], facts: dict[str, Any], *, import_batch_id: Optional[str] = None,
) -> int:
    started = dt.datetime.combine(day, dt.time(_SESSION_HOUR)) - dt.timedelta(hours=tz_offset)
    moment = started + dt.timedelta(minutes=5)
    workout_id = await db.create_finished_workout(
        user_id, _iso(started), _iso(started + dt.timedelta(hours=2)),
        source="import" if import_batch_id else "manual", import_batch_id=import_batch_id,
    )
    stamps: list[tuple[int, str]] = []
    for index, (name, sets) in enumerate(plan):
        if index:
            moment += _BETWEEN_EXERCISES
        ex_id = await _exercise_id(user_id, name, ids)
        block_id = await db.create_block(workout_id, "single")
        await db.add_block_exercise(block_id, ex_id, 0)
        for round_index, (weight, reps) in enumerate(sets, start=1):
            set_id = await db.add_set(block_id, ex_id, round_index, 0, weight, reps)
            stamps.append((set_id, _iso(moment)))
            moment += _BETWEEN_SETS
            best = facts["best_weight"].get(name)
            if best is None or weight > best:
                facts["best_weight"][name] = weight
            facts["sets"] += 1
        first = facts["first_weight"]
        if name not in first and sets:
            first[name] = max(w for w, _ in sets)
        facts["last_weight"][name] = max((w for w, _ in sets), default=0.0)
    await db.set_set_timestamps(stamps)
    await db.update_workout_date(workout_id, _iso(started), _iso(moment + dt.timedelta(minutes=3)))
    facts["workouts"] += 1
    return workout_id


def _plans(spec: dict[str, Any], today: dt.date) -> list[tuple[dt.date, list[tuple[str, list[tuple[float, int]]]]]]:
    """Генератор истории → [(день, [(упражнение, подходы)])]."""
    rotation = spec.get("rotation") or [spec.get("exercises") or []]
    days = _session_days(
        int(spec.get("weeks", 12)), list(spec.get("weekdays", [0, 2, 4])),
        int(spec.get("end_days_ago", 1)), today,
    )
    step = float(spec.get("step", 2.5))
    per_day: dict[int, int] = {}
    total_per_day = {i: sum(1 for k in range(len(days)) if k % len(rotation) == i) for i in range(len(rotation))}
    out = []
    for k, day in enumerate(days):
        slot = k % len(rotation)
        seen = per_day.get(slot, 0)
        per_day[slot] = seen + 1
        progress = seen / max(1, total_per_day[slot] - 1)
        plan = [(ex["name"], _sets_of(ex, progress, step)) for ex in rotation[slot]]
        out.append((day, plan))
    return out


def _explicit(workouts: list[dict[str, Any]], today: dt.date):
    for w in workouts:
        day = today - dt.timedelta(days=int(w.get("days_ago", 1)))
        plan = [(ex["name"], [(float(s[0]), int(s[1])) for s in ex.get("sets", [])]) for ex in w.get("exercises", [])]
        yield day, plan


async def seed_athlete(telegram_id: int, athlete: dict[str, Any]) -> dict[str, Any]:
    """Завести атлета кейса. Возвращает факты для судьи и проверок."""
    lang = athlete.get("lang", "ru")
    await db.get_or_create_user(telegram_id, None, lang)
    await db.set_user_lang(telegram_id, lang)
    if athlete.get("gender"):
        await db.set_user_gender(telegram_id, athlete["gender"])
    fields: dict[str, Any] = {}
    if athlete.get("unit"):
        fields["unit"] = athlete["unit"]
    for key, value in (athlete.get("profile") or {}).items():
        if key not in ("goal", "experience", "equipment", "limitations", "days_per_week"):
            raise ValueError(f"profile: неизвестное поле {key!r}")
        fields[key] = json.dumps(value, ensure_ascii=False) if isinstance(value, list) else value
    if fields:
        await db.update_user(telegram_id, **fields)

    today = timeutil.user_today(await db.get_user(telegram_id))
    tz_offset = await db.user_tz_offset(telegram_id)
    facts: dict[str, Any] = {
        "lang": lang, "gender": athlete.get("gender"), "unit": athlete.get("unit", "kg"),
        "profile": athlete.get("profile") or {}, "workouts": 0, "imported_workouts": 0, "sets": 0,
        "best_weight": {}, "first_weight": {}, "last_weight": {}, "bodyweight": None,
        "active_workout": False, "programs": [], "last_workout_days_ago": None,
    }

    with i18n.use_lang(lang):
        for entry in athlete.get("bodyweight") or []:
            day = today - dt.timedelta(days=int(entry.get("days_ago", 0)))
            moment = dt.datetime.combine(day, dt.time(8)) - dt.timedelta(hours=tz_offset)
            await db.add_bodyweight_log(telegram_id, float(entry["kg"]), _iso(moment))
            facts["bodyweight"] = float(entry["kg"])

        ids: dict[str, int] = {}
        sessions = []
        for spec in athlete.get("history") or []:
            sessions += _plans(spec, today)
        sessions += list(_explicit(athlete.get("workouts") or [], today))
        for day, plan in sorted(sessions, key=lambda s: s[0]):
            await _write_workout(telegram_id, day, plan, tz_offset, ids, facts)
            facts["last_workout_days_ago"] = (today - day).days

        imported = athlete.get("imported")
        if imported:
            batch = await db.create_import_batch(telegram_id, imported.get("source", "hevy"))
            before_w, before_s = facts["workouts"], facts["sets"]
            imp_sessions = []
            for spec in imported.get("history") or []:
                imp_sessions += _plans(spec, today)
            imp_sessions += list(_explicit(imported.get("workouts") or [], today))
            for day, plan in sorted(imp_sessions, key=lambda s: s[0]):
                await _write_workout(telegram_id, day, plan, tz_offset, ids, facts, import_batch_id=batch)
            facts["imported_workouts"] = facts["workouts"] - before_w
            await db.finish_import_batch(batch, facts["imported_workouts"], facts["sets"] - before_s)

        active = athlete.get("active_workout")
        if active is not None:
            started = timeutil.utc_now() - dt.timedelta(minutes=int(active.get("started_minutes_ago", 25)))
            workout_id = await db.create_workout(telegram_id, started_at=_iso(started.replace(tzinfo=None)))
            for ex in active.get("exercises") or []:
                ex_id = await _exercise_id(telegram_id, ex["name"], ids)
                block_id = await db.create_block(workout_id, "single")
                await db.add_block_exercise(block_id, ex_id, 0)
                for round_index, (weight, reps) in enumerate(ex.get("sets") or [], start=1):
                    await db.add_set(block_id, ex_id, round_index, 0, float(weight), int(reps))
            facts["active_workout"] = True

        for program in athlete.get("programs") or []:
            program_id = await db.create_program(
                telegram_id, program["name"], description=program.get("description"),
            )
            if program_id is None:
                raise ValueError(f"программа {program['name']!r} уже есть")
            for day in program.get("days") or []:
                routine_id = await db.create_routine(telegram_id, day["name"], program_id=program_id)
                for order, ex in enumerate(day.get("exercises") or []):
                    name = ex["name"] if isinstance(ex, dict) else ex
                    target = ex.get("target") if isinstance(ex, dict) else None
                    ex_id = await _exercise_id(telegram_id, name, ids)
                    await db.add_routine_exercise(routine_id, ex_id, order, target)
            facts["programs"].append(program["name"])

        for ex_id in ids.values():
            await db.touch_exercise_last_used(ex_id)
    return facts
