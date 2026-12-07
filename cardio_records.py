"""Рекорды кардио — только по времени: самый долгий отрезок (один подход)
у кардио-упражнения. Дистанция и темп рекордами не считаются (решение
владельца): время есть у каждого кардио-подхода, дистанция — нет.

Две точки:

- `longest_duration` — рекорд упражнения за всю историю (экран прогресса,
  `cardio_records` в `GET /v1/exercises/{id}/progress/sessions`). Перенесённая
  импортом история считается, как и у силовых рекордов: это данные атлета.
- `workout_records` — какие кардио-упражнения этой тренировки побили свой
  прошлый рекорд (строка «🏃 Рекорд: самое долгое — 45 мин · Бег» под
  карточкой завершения и `rewards.cardio_records` у finish). Только когда
  данные это подтверждают: первое кардио упражнения — не рекорд (сравнивать
  не с чем), равное прошлому — тоже. «Прошлое» — тренировки, начатые раньше
  этой, как у 🔥 силовых (view_builder: mark_records).
"""

from __future__ import annotations

from dataclasses import dataclass
from html import escape
from typing import Any, Iterable, Optional

import db
import formatting
import i18n
import seed_data

KIND_DURATION = "duration"


@dataclass(frozen=True)
class CardioRecord:
    exercise_id: int
    exercise_name: str
    kind: str
    duration_sec: int

    def text(self, *, html: bool = False) -> str:
        """«🏃 Рекорд: самое долгое — 45 мин · Бег на дорожке» на текущем языке;
        `html` — имя упражнения экранировано для карточки бота."""
        name = escape(self.exercise_name) if html else self.exercise_name
        return i18n.t(
            "cardio.record_duration",
            value=formatting.format_cardio_duration(self.duration_sec), exercise=name,
        )


async def longest_duration(
    exercise_id: int, excluded: Iterable[int] = ()
) -> Optional[tuple[int, str]]:
    """(секунды, started_at тренировки) самого долгого кардио-подхода
    упражнения по законченным тренировкам; None — кардио-подходов нет.
    При равенстве — самый ранний: рекорд поставлен тогда."""
    excluded = set(excluded)
    best: Optional[tuple[int, str]] = None
    for row in await db.list_sets_for_exercise(exercise_id):
        if not db.is_cardio_set(row) or row["workout_id"] in excluded:
            continue
        seconds = int(row["duration_sec"])
        if best is None or seconds > best[0]:
            best = (seconds, row["started_at"])
    return best


async def workout_records(workout: Any) -> list[CardioRecord]:
    """Кардио-рекорды, поставленные в этой (законченной) тренировке."""
    cur = await db.conn().execute(
        "SELECT s.exercise_id, MAX(s.duration_sec) AS best FROM sets s "
        "JOIN workout_blocks b ON b.id = s.block_id "
        f"WHERE b.workout_id = ? AND {db.CARDIO_SET_SQL} GROUP BY s.exercise_id ORDER BY MIN(s.id)",
        (workout["id"],),
    )
    today = [(row["exercise_id"], int(row["best"])) for row in await cur.fetchall()]
    records: list[CardioRecord] = []
    for exercise_id, best_today in today:
        exercise = await db.get_exercise(exercise_id)
        if not seed_data.is_cardio(exercise):
            continue
        prior = [
            int(row["duration_sec"])
            for row in await db.list_sets_for_exercise(exercise_id, exclude_workout_id=workout["id"])
            if db.is_cardio_set(row)
            # Начатые раньше; в ту же секунду — заведённые раньше (по id).
            and (row["started_at"], row["workout_id"]) < (workout["started_at"], workout["id"])
        ]
        # Нет прошлого — первое кардио упражнения, рекордом его не называем.
        if prior and best_today > max(prior):
            records.append(
                CardioRecord(exercise_id, exercise["display_name"], KIND_DURATION, best_today)
            )
    return records
