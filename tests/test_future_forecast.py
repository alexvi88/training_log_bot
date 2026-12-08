"""Прогноз «ты через 6/12/24 месяца»: научные потолки и задание картиночной модели."""

import itertools
import re

import pytest

import future_forecast as ff


def _p(**kw):
    base = dict(goal=ff.GOAL_MUSCLE, experience="new", age="18_29", gender="male")
    base.update(kw)
    return ff.plan(**base)


def _step(result, months):
    return next(s for s in result.steps if s.months == months)


def test_beginner_male_follows_the_top_of_mcdonald_curve():
    result = _p()
    # Верх вилки Макдональда — 12 кг за первый год, поровну по месяцам
    # (высокий перцентиль, решение владельца).
    assert _step(result, 3).muscle_kg == 3.0
    assert _step(result, 6).muscle_kg == 6.0
    assert _step(result, 12).muscle_kg == 12.0


def test_progress_slows_with_training_age():
    new, lt1, mid, old = (_step(_p(experience=e), 12).muscle_kg for e in ff.EXPERIENCES)
    assert new > lt1 > mid > old
    # Два-три года стажа: год даёт вдвое меньше, чем у новичка.
    assert mid <= new / 2
    # Темп к концу срока: первый год у новичка — самый быстрый, до конца года.
    assert _step(_p(), 6).pace == 1.0
    assert _step(_p(), 12).pace == 1.0
    # С года стажа темп уже ниже: второй год даёт 8 из 12.
    assert _step(_p(experience="lt1"), 12).pace == pytest.approx(0.67, abs=0.01)


def test_women_gain_fewer_kilos_but_the_same_visible_change():
    man, woman = _p(gender="male"), _p(gender="female")
    for months in ff.HORIZONS:
        assert _step(woman, months).muscle_kg == pytest.approx(_step(man, months).muscle_kg * 0.6, abs=0.1)
        assert _step(woman, months).muscle_tier == _step(man, months).muscle_tier


def test_age_lowers_the_forecast():
    by_age = [_step(_p(age=a), 12).muscle_kg for a in ff.AGES]
    assert by_age == sorted(by_age, reverse=True) and by_age[0] > by_age[-1]


def test_longer_never_gives_less():
    for goal, exp, age, gender, build in itertools.product(
        ff.GOALS, ff.EXPERIENCES, ff.AGES, ("male", "female", None), ff.BUILDS
    ):
        steps = _p(goal=goal, experience=exp, age=age, gender=gender, build=build).steps
        for a, b in zip(steps, steps[1:], strict=False):
            assert a.muscle_kg <= b.muscle_kg and a.fat_kg <= b.fat_kg
            assert a.muscle_tier <= b.muscle_tier and a.fat_tier <= b.fat_tier


def test_no_promise_beyond_the_ceiling():
    best = _p()
    # Потолок — верх кривой Макдональда: больше 12 кг за год не обещаем.
    assert _step(best, 12).muscle_kg <= 12
    assert _step(best, 3).muscle_kg <= 3
    # Опытному за три месяца мышцы на картинке не меняются.
    assert _step(_p(experience="3plus"), 3).muscle_tier == 0


def test_fat_is_capped_by_what_the_body_has():
    lean = _p(goal=ff.GOAL_FAT_LOSS, build="lean", weight_kg=70)
    assert all(s.fat_kg == 0 and s.fat_tier == 0 for s in lean.steps)
    average = _p(goal=ff.GOAL_FAT_LOSS, build="average", weight_kg=80)
    # Запас — 80 × (18% − 12%) = 4,8 кг; к полугоду упирается в него.
    assert _step(average, 3).fat_kg < 4.8
    assert all(s.fat_kg == 4.8 and s.fat_capped for s in average.steps if s.months >= 6)
    soft = _p(goal=ff.GOAL_FAT_LOSS, build="soft", weight_kg=80)
    # Запас — 80 × (25% − 12%) = 10,4 кг; полгода до него не дотягивают.
    assert _step(soft, 6).fat_kg < 10.4 and not _step(soft, 6).fat_capped


def test_fat_rate_is_a_share_of_body_weight():
    light = _step(_p(goal=ff.GOAL_FAT_LOSS, build="heavy", weight_kg=60), 6).fat_kg
    heavy = _step(_p(goal=ff.GOAL_FAT_LOSS, build="heavy", weight_kg=120), 6).fat_kg
    assert heavy == pytest.approx(light * 2, abs=0.2)
    # Не быстрее 0,5% веса в неделю в среднем за первые полгода.
    assert heavy <= 120 * 0.005 * 26


def test_muscle_goal_keeps_fat_and_never_draws_abs():
    result = _p(build="soft")
    assert all(s.fat_kg == 0 and s.fat_tier == 0 for s in result.steps)
    assert "no new abs" in ff.photo_prompt(result)


def test_hand_checked_wording_lands_where_it_was_checked():
    # Руками проверено: полгода и год рекомпозиции новичка с животом.
    result = _p(goal=ff.GOAL_RECOMP, build="soft")
    assert (_step(result, 6).muscle_tier, _step(result, 6).fat_tier) == (2, 1)
    assert _step(result, 12).fat_tier == 2


@pytest.mark.parametrize("bad", [dict(goal="bulk"), dict(experience="pro"), dict(age="under_18")])
def test_unknown_choice_is_a_caller_error(bad):
    with pytest.raises(ValueError):
        _p(**bad)


def test_prompts_pin_the_grid_and_carry_no_kilos():
    for goal, exp, build in itertools.product(ff.GOALS, ff.EXPERIENCES, ff.BUILDS):
        result = _p(goal=goal, experience=exp, build=build)
        for prompt in (
            ff.photo_prompt(result),
            ff.avatar_prompt(result, age="30_39", skin="medium", hair="short_dark"),
        ):
            assert "2x2 grid" in prompt and "No text" in prompt
            for months in ff.HORIZONS:
                assert f"after {months} months" in prompt
            assert not re.search(r"\d\s*kg\b", prompt)
            assert prompt.isascii()
    assert "skin tone and color grading" in ff.photo_prompt(_p())
    assert "well-planned strength training" in ff.photo_prompt(_p())
    assert "session" not in ff.photo_prompt(_p())
    assert "bold black outline" in ff.avatar_prompt(_p(), age="18_29", skin="dark", hair="bald")
