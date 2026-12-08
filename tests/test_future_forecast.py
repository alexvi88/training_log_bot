"""Прогноз «ты через N месяцев»: потолки и то, что уходит картиночной модели."""

import itertools
import re

import pytest

import future_forecast as ff


def _f(**kw):
    base = dict(goal=ff.GOAL_MUSCLE, experience=ff.EXPERIENCE_NEW, sessions_per_week=3, months=6)
    base.update(kw)
    return ff.forecast(**base)


def test_beginner_male_reference_numbers():
    assert _f(gender="male", months=3).muscle_kg == 2.2
    assert _f(gender="male", months=6).muscle_kg == 4.5
    # Вторые полгода новичок растёт уже темпом второго года.
    assert _f(gender="male", months=12).muscle_kg == 6.9


def test_hand_checked_cases_land_on_checked_wording():
    # Эти две ступени проверены руками на живом фото — формулировки менять
    # только вместе с новой пробой.
    half = _f(goal=ff.GOAL_RECOMP, gender="male", months=6)
    assert (half.muscle_tier, half.fat_tier) == (1, 1)
    assert "only slightly smaller" in ff.image_prompt(half, sessions_per_week=3)
    built = _f(gender="male", months=12)
    assert built.muscle_tier == 2
    assert "visibly fuller" in ff.image_prompt(built, sessions_per_week=3)


def test_longer_and_more_often_never_gives_less():
    for goal, exp, gender in itertools.product(ff.GOALS, ff.EXPERIENCES, ("male", "female", None)):
        by_months = [_f(goal=goal, experience=exp, gender=gender, months=m) for m in ff.MONTHS]
        assert [r.muscle_kg for r in by_months] == sorted(r.muscle_kg for r in by_months)
        assert [r.fat_kg for r in by_months] == sorted(r.fat_kg for r in by_months)
        by_sessions = [_f(goal=goal, experience=exp, gender=gender, sessions_per_week=s) for s in range(1, 8)]
        assert [r.muscle_kg for r in by_sessions] == sorted(r.muscle_kg for r in by_sessions)


def test_experience_and_gender_lower_the_ceiling():
    new, year, old = (_f(gender="male", experience=e).muscle_kg for e in ff.EXPERIENCES)
    assert new > year > old
    assert _f(gender="female").muscle_kg == pytest.approx(_f(gender="male").muscle_kg / 2, abs=0.1)
    assert _f(gender="female").muscle_kg < _f(gender=None).muscle_kg < _f(gender="male").muscle_kg


def test_no_promise_beyond_the_ceiling():
    # Самый щедрый случай: новичок, каждый день, год.
    best = _f(gender="male", sessions_per_week=7, months=12)
    assert best.muscle_kg <= 8
    assert best.muscle_tier < 3  # «атлетичное тело» за год новичку не рисуем
    # Опытному за три месяца мышцы на картинке не меняются.
    assert _f(gender="male", experience=ff.EXPERIENCE_SEASONED, months=3).muscle_tier == 0


def test_muscle_goal_keeps_fat_and_never_draws_abs():
    result = _f(gender="male", months=12)
    assert result.fat_kg == 0 and result.fat_tier == 0
    prompt = ff.image_prompt(result, sessions_per_week=3)
    assert "no abs" in prompt


def test_fat_loss_is_capped_by_body_weight():
    free = _f(goal=ff.GOAL_FAT_LOSS, months=12)
    assert free.fat_kg == 13.5
    light = _f(goal=ff.GOAL_FAT_LOSS, months=12, weight_kg=55)
    assert light.fat_kg == pytest.approx(55 * 0.15, abs=0.1)
    assert light.fat_tier < free.fat_tier


def test_one_session_a_week_is_a_modest_forecast():
    lazy = _f(goal=ff.GOAL_FAT_LOSS, sessions_per_week=1)
    steady = _f(goal=ff.GOAL_FAT_LOSS, sessions_per_week=3)
    assert lazy.fat_kg < steady.fat_kg
    assert lazy.muscle_kg < steady.muscle_kg


@pytest.mark.parametrize("bad", [dict(goal="bulk"), dict(experience="pro"), dict(months=9)])
def test_unknown_choice_is_a_caller_error(bad):
    with pytest.raises(ValueError):
        _f(**bad)


def test_prompt_always_pins_the_frame_and_has_no_numbers_of_kg():
    for goal, exp, months in itertools.product(ff.GOALS, ff.EXPERIENCES, ff.MONTHS):
        result = _f(goal=goal, experience=exp, months=months, gender="male")
        prompt = ff.image_prompt(result, sessions_per_week=3)
        assert f"after {months} months" in prompt
        assert "Do not change skin tone" in prompt and "Do not zoom" in prompt
        # Килограммы модель мерой не считает и рисует «в форме» — их в промпте нет.
        assert not re.search(r"\d\s*kg\b", prompt)
        assert not any(ord(ch) > 0x2FF and ch not in "—" for ch in prompt)
    assert "1 session per week" in ff.image_prompt(_f(sessions_per_week=1), sessions_per_week=1)
