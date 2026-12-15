"""«Сила за 4 недели» — analytics.strength_index поверх
progress_score.strength_lifts (сквозные тесты — test_api_v1_dashboard.py и
test_strength_matches_score.py).

Рост каждого движения — тот же, что в «Прогрессии» оценки: лучший e1RM за
последние 2 недели против лучшего 4–6 недель назад, с той же калибровкой
новичка. Итог — все оценённые движения, вес по подходам с потолком.
"""

import datetime as dt

import pytest

import analytics
import db  # noqa: F401 — seed_data импортируется только после db (круговой импорт)
import progress_score as ps

D = dt.date(2026, 11, 21)


def _rows(series: dict[int, list[tuple[int, float]]], sets: int = 3) -> list[ps.SetRow]:
    """{упражнение: [(дней назад, e1RM)]} → подходы."""
    out = []
    for ex, points in series.items():
        for n, e1rm in points:
            day = D - dt.timedelta(days=n)
            out += [ps.SetRow(day.toordinal(), day, ex, f"ex{ex}", None, "Грудь", e1rm) for _ in range(sets)]
    return out


def _lifts(rows):
    days = sorted({r.day for r in rows})
    return ps.strength_lifts(rows, days, ps.first_weeks_from_rows(rows, dt.date.min), D)


def test_lift_growth_is_the_score_progression():
    # Восемь недель жима, последняя тренировка — лёгкая на технику (121): лучший
    # последних двух недель (148) против лучшего 4–6 недель назад (142).
    bench = [(56, 139), (49, 143), (42, 139), (35, 142), (28, 140), (21, 145), (13, 148), (6, 121)]
    rows = _rows({1: bench})
    [(lift, sets)] = _lifts(rows)
    assert lift.change_pct == pytest.approx((148 / 142 - 1) * 100)
    assert sets == 3 * 5  # подходы за [D-41, D]: пять тренировок
    day_score = ps.score_day(rows, sorted({r.day for r in rows}), ps.first_weeks_from_rows(rows, dt.date.min), D)
    assert [(lift.exercise_id, lift.change_pct)] == [(x.exercise_id, x.change_pct) for x in day_score.lifts]


def test_newcomer_has_no_strength_until_the_score_rates_lifts():
    # Четыре недели истории: оценка пишет «мало данных», и сила молчит тоже.
    rows = _rows({1: [(n, 70 + (28 - n) * 0.6) for n in range(28, -1, -3)]})
    assert _lifts(rows) == []
    assert analytics.strength_index([]) is None


def test_bodyweight_reps_lifts_stay_out_of_strength():
    rows = _rows({1: [(n, 100.0) for n in range(56, -1, -4)]})
    reps = [ps.SetRow(r.workout_id, r.day, 2, "Подтягивания", None, "Спина", 0, ps.METRIC_REPS, 10) for r in rows]
    assert [lift.exercise_id for lift, _ in _lifts(rows + reps)] == [1]


def test_dropping_lifts_pull_the_index_down():
    index = analytics.strength_index([(10.0, 20), (-10.0, 20)])
    assert index.growth_pct == 0.0
    assert (index.lifts, index.up, index.flat, index.down) == (2, 1, 0, 1)


def test_one_lift_cannot_carry_the_index():
    # Жим — 80 подходов из 100, остальные четыре по 5. Без потолка итог был бы
    # +16% (0.8 × 20); с потолком доля жима 25%, после нормировки — 0.25/0.45.
    index = analytics.strength_index([(20.0, 80), *[(0.0, 5)] * 4])
    assert index.growth_pct == pytest.approx(11.1)
    assert (index.up, index.flat, index.down) == (1, 4, 0)


def test_no_index_without_lifts():
    assert analytics.strength_index([]) is None
    assert analytics.strength_index([(5.0, 0)]) is None
