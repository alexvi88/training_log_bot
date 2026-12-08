"""Программа тренера слушается условий атлета, а возраст не становится стажем.

Дайджест живых разговоров: атлет назвал возраст — тренер написал в программе
«стаж» (схема experience сама просила класть туда возраст); другой атлет
дважды повторял «только знакомые упражнения» и «фулбади, не сплит» — первая
программа их не учла. Правила — в системном промпте и схеме propose_program,
а то, что проверяется кодом, — тут же.
"""

import json

import ai_setup_flow
import ai_trainer
import db


def _tool(name: str) -> dict:
    return next(t for t in ai_trainer.TOOLS if t["function"]["name"] == name)["function"]


def _ex(name: str, sets: int = 3) -> dict:
    return {"name": name, "sets": sets, "reps_min": 8, "reps_max": 12}


async def _propose(user_id: int, days: list[dict], **flags) -> tuple[dict, list[dict]]:
    drafts: list[dict] = []

    async def on_program(draft: dict) -> None:
        drafts.append(draft)

    raw = await ai_trainer.execute_tool(
        user_id,
        "propose_program",
        {"name": "Программа", "description": "Под твои условия.", "days": days, **flags},
        on_program=on_program,
    )
    return json.loads(raw), drafts


# --- промпт и схемы ---------------------------------------------------------

def test_prompt_separates_age_from_experience():
    assert "Возраст — не стаж" in ai_trainer.SYSTEM_PROMPT
    # Правило «стаж от трёх лет» — только по стажу, который назвал человек.
    assert "стаж от трёх лет, названный самим человеком" in ai_trainer.SYSTEM_PROMPT
    experience = _tool("save_athlete_profile")["parameters"]["properties"]["experience"]["description"]
    assert "возраст и пол, если назвал" not in experience
    assert "Возраст — НЕ стаж" in experience


def test_prompt_puts_athlete_constraints_above_methodology():
    prompt = ai_trainer.SYSTEM_PROMPT
    assert "Условия, которые человек поставил сам, — закон" in prompt
    assert "Перед КАЖДЫМ вызовом propose_program перечитай" in prompt
    assert "full_body: true" in prompt
    assert "only_known_exercises: true" in prompt
    props = _tool("propose_program")["parameters"]["properties"]
    assert props["full_body"]["type"] == "boolean"
    assert props["only_known_exercises"]["type"] == "boolean"


def test_age_detector():
    for age in ("мне 45", "Мне 28 лет", "возраст 50", "I'm 34", "34 years old"):
        assert ai_trainer.is_age_not_experience(age), age
    for experience in (
        "новичок", "3 года", "тренируюсь 3 года", "мне 45, тренируюсь 2 года",
        "I'm 34, training for 5 years", "beginner", "", None,
    ):
        assert not ai_trainer.is_age_not_experience(experience), experience


# --- возраст не ложится в опыт -------------------------------------------------

async def test_age_is_not_saved_as_experience(fresh_db, user_id):
    raw = await ai_trainer.execute_tool(
        user_id, "save_athlete_profile", {"experience": "мне 45", "goal": "масса"}
    )
    payload = json.loads(raw)

    user = await db.get_user(user_id)
    assert user["experience"] is None
    assert user["goal"] == "масса"
    assert "возраст" in payload["experience_rejected"]


async def test_age_alone_saves_nothing_and_says_why(fresh_db, user_id):
    payload = json.loads(
        await ai_trainer.execute_tool(user_id, "save_athlete_profile", {"experience": "Мне 28 лет"})
    )
    assert payload["saved"] is False
    assert "возраст" in payload["error"]
    assert (await db.get_user(user_id))["experience"] is None


async def test_real_experience_is_still_saved(fresh_db, user_id):
    await ai_trainer.execute_tool(user_id, "save_athlete_profile", {"experience": "тренируюсь 3 года"})
    assert (await db.get_user(user_id))["experience"] == "тренируюсь 3 года"


async def test_legacy_age_in_profile_reads_as_unknown_experience(fresh_db, user_id):
    await db.update_user(user_id, experience="мне 45")

    overview = await ai_trainer._training_overview(user_id)
    assert overview["profile"]["experience"] is None
    assert overview["profile"]["age_said"] == "мне 45"

    # И опросник не предлагает возраст первой кнопкой «Как раньше» на опыт.
    user = await db.get_user(user_id)
    experience_q = next(
        q for q in ai_setup_flow.core_questions(user) if q.get("slot") == "experience"
    )
    assert not any("45" in choice for choice in experience_q["choices"])


# --- «только знакомые» -------------------------------------------------------

async def test_only_known_drops_exercises_outside_the_diary(fresh_db, user_id):
    await db.get_or_create_user_exercise_by_name(user_id, "Жим штанги лёжа")
    await db.get_or_create_user_exercise_by_name(user_id, "Присед со штангой")

    payload, drafts = await _propose(
        user_id,
        [{"name": "Фулбади", "exercises": [
            _ex("Жим штанги лёжа"), _ex("Присед со штангой"), _ex("Румынская тяга"),
        ]}],
        only_known_exercises=True,
    )

    assert payload["shown_to_user"] is True
    assert payload["not_known_exercises"] == ["Румынская тяга"]
    assert "get_training_overview" in payload["not_known_note"]
    names = [item["name"] for item in drafts[0]["days"][0]["items"]]
    assert "Румынская тяга" not in names
    assert len(names) == 2


async def test_without_the_flag_catalog_exercises_stay(fresh_db, user_id):
    payload, drafts = await _propose(
        user_id, [{"name": "День", "exercises": [_ex("Румынская тяга")]}],
    )
    assert "not_known_exercises" not in payload
    assert drafts[0]["days"][0]["items"][0]["name"] == "Румынская тяга"


async def test_only_known_with_nothing_known_shows_nothing(fresh_db, user_id):
    payload, drafts = await _propose(
        user_id, [{"name": "День", "exercises": [_ex("Румынская тяга")]}],
        only_known_exercises=True,
    )
    assert payload["shown_to_user"] is False
    assert payload["not_known_exercises"] == ["Румынская тяга"]
    assert drafts == []


async def test_only_known_for_a_client_checks_the_clients_diary(fresh_db, user_id):
    client = (await db.get_or_create_user(telegram_id=222, username="client"))["telegram_id"]
    await db.get_or_create_user_exercise_by_name(client, "Румынская тяга")

    payload, draft = await ai_trainer._propose_program(
        user_id,
        {"name": "Атлету", "description": "Под него.", "only_known_exercises": True,
         "days": [{"name": "День", "exercises": [_ex("Румынская тяга"), _ex("Жим штанги лёжа")]}]},
        known_owner_id=client,
    )
    assert payload["not_known_exercises"] == ["Жим штанги лёжа"]
    assert [item["name"] for item in draft["days"][0]["items"]] == ["Румынская тяга"]


# --- «фулбади, не сплит» ------------------------------------------------------

async def test_full_body_flags_split_days(fresh_db, user_id):
    payload, _ = await _propose(
        user_id,
        [
            {"name": "Верх", "exercises": [_ex("Жим штанги лёжа"), _ex("Тяга штанги в наклоне")]},
            {"name": "Низ", "exercises": [_ex("Присед со штангой"), _ex("Румынская тяга")]},
        ],
        full_body=True,
    )
    assert payload["full_body_check"] == ["«Верх»: нет ног", "«Низ»: нет верха (жим/тяга)"]
    assert "propose_program" in payload["full_body_note"]


async def test_full_body_days_pass(fresh_db, user_id):
    day = [_ex("Присед со штангой"), _ex("Жим штанги лёжа"), _ex("Тяга штанги в наклоне")]
    payload, _ = await _propose(
        user_id,
        [{"name": "А", "exercises": day}, {"name": "Б", "exercises": day}],
        full_body=True,
    )
    assert "full_body_check" not in payload


async def test_unnamed_program_and_days_take_the_athletes_language(fresh_db, user_id):
    """Модель не дала имён — подставленные «Программа»/«День 1» не должны
    уехать англоязычному атлету по-русски."""
    import i18n

    with i18n.use_lang("en"):
        _payload, draft = await ai_trainer._propose_program(
            user_id, {"description": "x", "days": [{"exercises": [_ex("Жим штанги лёжа")]}]},
        )
    assert draft["name"] == "Program"
    assert draft["days"][0]["name"] == "Day 1"


# --- новичку — без нордических сгибаний ----------------------------------------
#
# Разбор 499 ходов: новичку дома без железа тренер ставил нордические сгибания
# и glute-ham raise. В каталоге их нет, но своё упражнение с таким именем до
# черновика доходит — код отсекает его, а не только промпт.


def test_prompt_and_schema_keep_nordics_away_from_beginners():
    prompt = ai_trainer.SYSTEM_PROMPT
    assert "без нордических\n  сгибаний и glute-ham raise" in prompt
    assert _tool("propose_program")["parameters"]["properties"]["beginner"]["type"] == "boolean"


def test_advanced_movement_detector():
    for name in ("Нордические сгибания", "Nordic curl", "Natural glute-ham raise", "GHR", "Curl nórdico"):
        assert ai_trainer.is_advanced_for_beginner(name), name
    for name in ("Румынская тяга", "Сгибание ног лёжа", "Ягодичный мост", None):
        assert not ai_trainer.is_advanced_for_beginner(name), name


def test_beginner_detector_reads_the_athletes_own_words():
    for value in ("новичок", "начинающий", "beginner", "principiante", "Anfänger", "yeni başladım"):
        assert ai_trainer.is_beginner_experience(value), value
    for value in ("тренируюсь 6 лет", "начинал 5 лет назад, сейчас 3 года стажа", "", None):
        assert not ai_trainer.is_beginner_experience(value), value


async def test_beginner_flag_drops_nordics_from_the_draft(fresh_db, user_id):
    await db.create_exercise(user_id, "Нордические сгибания", None)
    payload, drafts = await _propose(
        user_id,
        [{"name": "День 1", "exercises": [_ex("Нордические сгибания"), _ex("Румынская тяга")]}],
        beginner=True,
    )
    assert payload["not_for_beginner"] == ["Нордические сгибания"]
    assert "not_for_beginner_note" in payload
    names = [item["name"] for item in drafts[-1]["days"][0]["items"]]
    assert "Нордические сгибания" not in names and "Румынская тяга" in names


async def test_beginner_experience_in_profile_drops_nordics_without_the_flag(fresh_db, user_id):
    await db.update_user(user_id, experience="новичок, полгода дома")
    await db.create_exercise(user_id, "Нордические сгибания", None)
    payload, _ = await _propose(
        user_id, [{"name": "День 1", "exercises": [_ex("Нордические сгибания"), _ex("Ягодичный мост")]}],
    )
    assert payload["not_for_beginner"] == ["Нордические сгибания"]


async def test_experienced_athlete_keeps_nordics(fresh_db, user_id):
    await db.update_user(user_id, experience="тренируюсь 6 лет")
    await db.create_exercise(user_id, "Нордические сгибания", None)
    payload, drafts = await _propose(
        user_id, [{"name": "День 1", "exercises": [_ex("Нордические сгибания"), _ex("Ягодичный мост")]}],
    )
    assert "not_for_beginner" not in payload
    assert "Нордические сгибания" in [item["name"] for item in drafts[-1]["days"][0]["items"]]
