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
    # (высокий перцентиль, решение владельца), второй год — 8.
    assert _step(result, 6).muscle_kg == 6.0
    assert _step(result, 12).muscle_kg == 12.0
    assert _step(result, 24).muscle_kg == 20.0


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
        assert _step(woman, months).muscle_kg == pytest.approx(_step(man, months).muscle_kg * 0.5, abs=0.1)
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
    assert _step(best, 24).muscle_kg <= 20
    # Опытному за полгода мышцы на картинке меняются на одну ступень, не больше.
    assert _step(_p(experience="3plus"), 6).muscle_tier == 1


def test_fat_is_capped_by_what_the_body_has():
    # Нижняя граница сушки — 5% у мужчины (владелец: «люди процентов до 5
    # могут сушиться»): худому (12%) есть что сбросить.
    lean = _p(goal=ff.GOAL_FAT_LOSS, build="lean", weight_kg=70)
    # У границы темп падает: 12% → 7% → 6% → 5%, а не одна картинка на три срока.
    assert [ff.fat_percent(lean, s) for s in lean.steps] == [(12, 7), (12, 6), (12, 5)]
    assert not _step(lean, 12).fat_capped
    assert _step(lean, 6).fat_kg < _step(lean, 12).fat_kg < _step(lean, 24).fat_kg
    assert "serratus" in ff.photo_prompt(lean)
    soft = _p(goal=ff.GOAL_FAT_LOSS, build="soft", weight_kg=80)
    # Запас — 80 × (25% − 5%) = 16 кг; полгода до него не дотягивают.
    assert _step(soft, 6).fat_kg < 16 and not _step(soft, 6).fat_capped
    # Женщине граница — 13%.
    woman = _p(goal=ff.GOAL_FAT_LOSS, build="lean", gender="female", weight_kg=60)
    assert ff.fat_percent(woman, _step(woman, 24))[1] >= 13
    # На рекомпозиции граница прежняя, 12%: худому сбрасывать нечего.
    recomp = _p(goal=ff.GOAL_RECOMP, build="lean", weight_kg=70)
    assert all(s.fat_kg == 0 and s.fat_tier == 0 for s in recomp.steps)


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


def test_fat_loss_draws_fat_not_muscle():
    # Владелец: на «сбросить жир» картинка добавляла мышц, а живот оставляла.
    for build in ("average", "soft", "heavy"):
        result = _p(goal=ff.GOAL_FAT_LOSS, build=build, weight_kg=85)
        assert all(s.muscle_tier == 0 for s in result.steps)
        assert _step(result, 12).fat_tier > 0
        prompt = ff.photo_prompt(result)
        assert "never bigger" in prompt and "leaner, not bigger" in prompt
        assert "fuller" not in prompt
    # На наборе мышцы растут по полной.
    assert _step(_p(), 12).muscle_tier == 3
    assert "never bigger" not in ff.photo_prompt(_p())


def test_fat_loss_builds_no_muscle_after_newbie():
    # Владелец: «на сушке мышц не должно набираться, не у новичка, а жир падать».
    for experience in ("lt1", "1to3", "3plus"):
        result = _p(goal=ff.GOAL_FAT_LOSS, experience=experience, build="soft")
        assert all(s.muscle_kg == 0 for s in result.steps)
    # Новичок в дефиците чуть растит мышцы — но меньше, чем на рекомпозиции.
    newbie = _step(_p(goal=ff.GOAL_FAT_LOSS, build="soft"), 12).muscle_kg
    assert 0 < newbie < _step(_p(goal=ff.GOAL_RECOMP, build="soft"), 12).muscle_kg / 2


def test_fat_percent_before_and_after():
    soft = _p(goal=ff.GOAL_FAT_LOSS, build="soft", weight_kg=80)
    before, after = ff.fat_percent(soft, _step(soft, 12))
    assert before == 25 and 12 <= after < before
    # Дальше — не выше: жир только уходит.
    assert ff.fat_percent(soft, _step(soft, 24))[1] <= after
    # На наборе жир не уходит — процента нет.
    assert ff.fat_percent(_p(), _step(_p(), 12)) is None
    # Худому на рекомпозиции сбрасывать нечего.
    lean = _p(goal=ff.GOAL_RECOMP, build="lean")
    assert all(ff.fat_percent(lean, s) is None for s in lean.steps)


def test_low_body_fat_draws_real_abs():
    # Владелец: «если прям низкий процент — прессы, сечки, как у людей ирл».
    average = _p(goal=ff.GOAL_FAT_LOSS, build="average", weight_kg=85)  # 18% → 12%
    assert "six-pack" in ff.photo_prompt(average)
    soft = _p(goal=ff.GOAL_FAT_LOSS, build="soft", weight_kg=85)  # 25% → 18 / 15 / 12%
    prompt = ff.photo_prompt(soft)
    assert prompt.count("six-pack") == 1 and "upper abs clearly outlined" in prompt
    # Полному за полгода и на наборе — без пресса.
    assert "six-pack" not in ff.photo_prompt(_p(goal=ff.GOAL_FAT_LOSS, build="heavy", weight_kg=85))
    assert "six-pack" not in ff.photo_prompt(_p())


def test_woman_gets_half_of_male_muscle_and_toned_not_bulky_picture():
    # Макдональд: женщина набирает примерно половину мужского; на картинке —
    # подтянутее, а не «плечи и руки заметно крупнее» (рука культуриста).
    woman = _p(gender="female", experience="lt1")
    assert _step(woman, 12).muscle_kg <= 5.5
    prompt = ff.photo_prompt(woman)
    assert "toned" in prompt and "never bigger or bulkier" in prompt
    assert "clearly bigger and firmer" not in prompt
    assert "visibly fuller" not in prompt
    assert "clearly bigger and firmer" in ff.photo_prompt(_p())


def test_woman_grows_legs_and_glutes_not_arms():
    # Живой случай: у женщины на прогнозе выросли руки, а ноги нет.
    prompt = ff.photo_prompt(_p(gender="female", experience="lt1"))
    assert "legs and glutes" in prompt
    assert "muscle volume" in prompt and "slightly fuller" in prompt
    assert "never arms alone" in prompt


def test_photo_keeps_clothes_and_skin_exactly():
    # Живой случай: одежда сменилась на майку, кожа посветлела.
    prompt = ff.photo_prompt(_p(gender="female"))
    assert "same garments in every panel" in prompt
    assert "never shorten sleeves" in prompt
    assert "white balance" in prompt and "retouch the skin" in prompt


def test_face_gets_leaner_with_fat_loss_but_stays_the_same_person():
    cut = _p(goal=ff.GOAL_FAT_LOSS, build="soft", experience="1to3")
    prompt = ff.photo_prompt(cut)
    assert "jawline" in prompt and "recognizable person" in prompt
    assert "keep identical: face" not in prompt
    # Нет сушки — про лицо ничего не меняется.
    assert "jawline" not in ff.photo_prompt(_p())


def test_bulk_brings_some_fat_with_muscle_cut_and_recomp_do_not():
    # Набор на профиците: жир — половина мышц (Garthe 2013, Iraki 2019).
    bulk = _step(_p(), 12)
    assert bulk.fat_gain_kg == pytest.approx(bulk.muscle_kg * 0.5, abs=0.1)
    assert bulk.fat_kg == 0
    for goal in (ff.GOAL_RECOMP, ff.GOAL_FAT_LOSS):
        assert all(s.fat_gain_kg == 0 for s in _p(goal=goal, build="soft").steps)
