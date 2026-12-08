"""Опросник с известными вводными: назвать и подтвердить, а не гнать анкету.

Разбор живых ходов тренера: полный опросник из шести-семи вопросов уходил и
тому, у кого профиль заполнен, через минуты после прошлой программы; «Sí» и
«Oui» дважды крутили анкету по кругу. Решение владельца: сохранённое молча не
подставлять — назвать одной строкой и спросить «Собираю так или поправишь?»
(ai_setup_flow.confirm_question), спросить только неизвестное; второй круг
без ответов — собирать на дефолтах.
"""

import datetime as dt
import json

import httpx
import pytest

import ai_setup_flow
import ai_trainer
import api_v1
import db
import i18n
from handlers import ai_trainer as ai_handler
from tests.test_ai_setup_questions import _ask_recording, _Chat, _make_state, _questions_after

TODAY = dt.date(2026, 12, 8)

PROFILE = {
    "goal": "набрать массу",
    "experience": "3 года в зале",
    "equipment": json.dumps(["зал с полным набором"], ensure_ascii=False),
    "limitations": None,
    "days_per_week": None,
    "setup_memory": None,
}


def _user(**overrides):
    return {**PROFILE, **overrides}


def _memory(**slots: tuple[str, str]) -> str:
    return json.dumps({slot: {"v": value, "at": at} for slot, (value, at) in slots.items()})


# ---------- что известно ----------


def test_known_inputs_name_profile_and_fresh_button_answers():
    user = _user(setup_memory=_memory(days=("4", "2026-12-01"), time=("60", "2026-12-01")))
    with i18n.use_lang("ru"):
        known = ai_setup_flow.known_inputs(user, TODAY)
        assert set(known) == {"goal", "days", "time", "place", "experience"}
        assert known["goal"]["key"] == "mass"
        assert known["days"]["text"] == "4 дня в неделю"
        assert known["time"]["text"] == i18n.t("ai.screen.setup_confirm.time.60")
        assert known["experience"]["text"] == "опыт — 3 года в зале"


def test_stale_button_answers_are_asked_again():
    """Время и зал меняются: ответ старше SETUP_MEMORY_DAYS не предлагается."""
    old = (TODAY - dt.timedelta(days=ai_setup_flow.config.SETUP_MEMORY_DAYS + 1)).isoformat()
    user = _user(setup_memory=_memory(time=("60", old)))
    with i18n.use_lang("ru"):
        assert "time" not in ai_setup_flow.known_inputs(user, TODAY)


def test_free_profile_phrase_in_another_language_is_not_named():
    """Свободная фраза профиля на чужом языке — чужой язык данными: такой
    слот спрашивается отдельно, а не называется в строке подтверждения."""
    with i18n.use_lang("en"):
        known = ai_setup_flow.known_inputs(_user(), TODAY)
    assert "experience" not in known
    assert known["goal"]["text"] == i18n.t_in("en", "ai.screen.setup_confirm.goal.mass")


async def test_known_profile_gets_one_confirm_and_only_unknown_questions(fresh_db, user_id):
    await fresh_db.update_user(user_id, goal="набрать массу", experience="3 года в зале",
                               equipment='["зал с полным набором"]', limitations="колено")
    await fresh_db.remember_setup_answers(user_id, {"days": "4"}, on=dt.date.today().isoformat())
    extra = [{"question": "Что сейчас в приоритете подтянуть?", "choices": []}]
    with i18n.use_lang("ru"):
        questions, core_asked = await ai_setup_flow.questions_with_core(user_id, extra, {})
        confirm = questions[0]
        assert core_asked
        assert confirm["slot"] == ai_setup_flow.CONFIRM_SLOT
        assert confirm["choices"] == [i18n.t("ai.screen.setup_confirm.yes"), i18n.t("ai.screen.setup_confirm.edit")]
        assert confirm["question"].startswith("Как в прошлый раз: цель — масса, 4 дня в неделю, зал")
        # «колено» из профиля — готовый вариант «Колени»: названо его словами.
        assert "бережём колени" in confirm["question"]
        # Неизвестно только время — оно и спрошено; места своему вопросу модели нет.
        assert [q["slot"] for q in questions] == [ai_setup_flow.CONFIRM_SLOT, "time"]
        assert len(questions) <= ai_setup_flow.CONFIRM_MAX_QUESTIONS
        # Идемпотентна: второй проход (раскладка на экран) ничего не меняет.
        again, _ = await ai_setup_flow.questions_with_core(user_id, questions, {})
        assert again == questions


async def test_one_known_input_keeps_the_full_core(fresh_db, user_id):
    await fresh_db.update_user(user_id, goal="набрать массу")
    with i18n.use_lang("ru"):
        questions, _ = await ai_setup_flow.questions_with_core(user_id, [], {})
    assert [q["slot"] for q in questions] == list(ai_setup_flow.CORE_SLOTS)


async def test_program_for_a_client_never_confirms_the_coach_profile(fresh_db, user_id):
    await fresh_db.update_user(user_id, goal="набрать массу", experience="3 года в зале",
                               equipment='["зал с полным набором"]')
    with i18n.use_lang("ru"):
        questions, _ = await ai_setup_flow.questions_with_core(user_id, [], {}, for_client=True)
    assert ai_setup_flow.CONFIRM_SLOT not in {q["slot"] for q in questions}


# ---------- ответ на подтверждение ----------


def _confirm_setup(lang: str = "ru") -> dict:
    with i18n.use_lang(lang):
        known = ai_setup_flow.known_inputs(_user(), TODAY)
        core = {q["slot"]: q for q in ai_setup_flow.core_questions(None)}
        edit = [ai_setup_flow._prefilled(core[s], known[s]) for s in ai_setup_flow.CORE_SLOTS if s in known]
        confirm = ai_setup_flow.confirm_question(known, edit)
        return {"questions": [confirm, core["time"]], "answers": [], "idx": 0, "goal_asked": True, "rounds": 1}


@pytest.mark.parametrize("answer", [None, "Собирай так", "да", "Да!", "ок", "Sí", "oui"])
def test_yes_typed_or_skipped_means_build_as_named(answer):
    setup = ai_setup_flow.record_answer(_confirm_setup(), answer)
    assert setup["answers"] == [i18n.t_in("ru", "ai.screen.setup_confirm.yes")]
    assert len(setup["questions"]) == 2 and setup["idx"] == 1


@pytest.mark.parametrize("answer", ["Поправить", "нет", "No"])
def test_edit_opens_the_known_questions_prefilled(answer):
    setup = ai_setup_flow.record_answer(_confirm_setup(), answer)
    slots = [q["slot"] for q in setup["questions"]]
    assert slots == [ai_setup_flow.CONFIRM_SLOT, "goal", "place", "experience", "time"]
    goal, place, experience = setup["questions"][1:4]
    with i18n.use_lang("ru"):
        assert goal["choices"][0] == i18n.t("ai.screen.setup_goal.choice_mass")
        assert place["choices"][0] == i18n.t("ai.screen.setup_fresh.place.choice_gym")
        assert experience["choices"][0] == i18n.t("ai.screen.setup_core.as_before", value="3 года в зале")
        # Развилка «поправить» модели не нужна — уходят только сами ответы.
        for answer_text in ("Набрать массу", "Дома, гантели", "Больше трёх лет", "Около часа"):
            ai_setup_flow.record_answer(setup, answer_text)
        text = ai_setup_flow.setup_answers_text(setup)
    assert "Как в прошлый раз" not in text
    assert "Дома, гантели" in text


def test_typed_correction_goes_to_the_coach_as_is():
    setup = ai_setup_flow.record_answer(_confirm_setup(), "всё так, но теперь 3 дня")
    assert setup["answers"] == ["всё так, но теперь 3 дня"]
    assert len(setup["questions"]) == 2


# ---------- конец опросника ----------


async def test_button_answers_are_remembered_and_confirm_refreshes_them(fresh_db, user_id):
    with i18n.use_lang("ru"):
        core = {q["slot"]: q for q in ai_setup_flow.core_questions(None)}
        setup = {"questions": [core["days"], core["time"], core["injuries"]], "answers": [], "idx": 0}
        for answer in ("4 дня", "Около часа", "болит запястье"):
            ai_setup_flow.record_answer(setup, answer)
        text, residual = await ai_setup_flow.finish(user_id, setup, today=TODAY)
    assert text.startswith(i18n.t_in("ru", "ai.screen.setup_answers_header"))
    memory = await db.get_setup_memory(user_id)
    assert memory == {"days": {"v": "4", "at": "2026-12-08"}, "time": {"v": "60", "at": "2026-12-08"}}
    assert residual["vague_rounds"] == 0 and "questions" not in residual

    # Следующая программа: дни и время названы в подтверждении, «Собирай так»
    # освежает их дату.
    later = TODAY + dt.timedelta(days=10)
    with i18n.use_lang("ru"):
        known = ai_setup_flow.known_inputs(await db.get_user(user_id), later)
        confirm = ai_setup_flow.confirm_question(known, [])
        setup = ai_setup_flow.record_answer({"questions": [confirm], "answers": [], "idx": 0}, "Собирай так")
        await ai_setup_flow.finish(user_id, setup, today=later)
    assert (await db.get_setup_memory(user_id))["time"]["at"] == later.isoformat()


async def test_answers_about_a_client_are_not_remembered(fresh_db, user_id):
    with i18n.use_lang("ru"):
        core = {q["slot"]: q for q in ai_setup_flow.core_questions(None)}
        setup = ai_setup_flow.record_answer({"questions": [core["days"]], "answers": [], "idx": 0}, "4 дня")
        await ai_setup_flow.finish(user_id, setup, for_client=True, today=TODAY)
    assert await db.get_setup_memory(user_id) == {}


async def test_second_vague_round_builds_on_defaults(fresh_db, user_id):
    """«Sí» на всё дважды — третьего круга нет: тренеру уходит «собирай на
    дефолтах и назови их», а счётчик кругов уходит за потолок."""
    with i18n.use_lang("es"):
        core = ai_setup_flow.core_questions(None)
        setup = {"questions": core, "answers": [], "idx": 0, "rounds": 1, "goal": "Hazme un programa"}
        for _ in core:
            ai_setup_flow.record_answer(setup, "Sí")
        text, residual = await ai_setup_flow.finish(user_id, setup, today=TODAY)
        assert text.startswith(i18n.t("ai.screen.setup_answers_header"))
        assert residual["vague_rounds"] == 1

        second = {"questions": [{"question": "¿Cuántos días?", "choices": []}], "answers": [], "idx": 0,
                  "rounds": 2, "goal": residual["goal"], "vague_rounds": residual["vague_rounds"]}
        ai_setup_flow.record_answer(second, "sí")
        text, residual = await ai_setup_flow.finish(user_id, second, today=TODAY)
        assert text.startswith(i18n.t("ai.screen.setup_enough_frame"))
    assert residual["rounds"] > ai_setup_flow.SETUP_MAX_ROUNDS


def test_a_button_is_never_a_vague_answer():
    setup = {"questions": [{"question": "?", "choices": ["Да", "Нет"]}], "answers": ["Да"], "idx": 1}
    assert not ai_setup_flow._round_is_vague(setup)


async def test_profile_said_in_words_drops_the_old_button_answer(fresh_db, user_id):
    await fresh_db.remember_setup_answers(user_id, {"goal": "mass", "time": "60"}, on="2026-12-01")
    await ai_trainer._save_athlete_profile(user_id, {"goal": "сила"})
    assert set(await db.get_setup_memory(user_id)) == {"time"}


# ---------- тренировка на сегодня ----------


def test_today_is_one_short_step_with_buttons():
    questions = [
        {"question": "Сколько у тебя сегодня времени?", "choices": [], "slot": None},
        {"question": "Как самочувствие?", "choices": [], "slot": None},
        {"question": "Что болит?", "choices": [], "slot": None},
    ]
    with i18n.use_lang("ru"):
        out = ai_setup_flow.today_questions(questions)
        assert len(out) == ai_setup_flow.TODAY_MAX_QUESTIONS
        assert out[0]["choices"][0] == i18n.t("ai.screen.setup_today.time.choice_30")
        assert out[1]["choices"][0] == i18n.t("ai.screen.setup_today.feeling.choice_fresh")
        assert all(q["slot"] is None for q in out)


# ---------- бот ----------


async def test_bot_confirm_then_edit_shows_known_questions(fresh_db, user_id, monkeypatch):
    await fresh_db.update_user(user_id, goal="набрать массу", experience="3 года в зале",
                               equipment='["зал с полным набором"]')
    monkeypatch.setattr(ai_handler.ai_trainer, "ask", _ask_recording([], questions=[
        {"question": "Сколько дней в неделю?", "choices": []},
    ]))
    state = await _make_state(user_id)
    chat = _Chat(user_id)

    asked = await _questions_after(user_id, state, chat)

    assert asked[0].startswith("Как в прошлый раз: цель — масса, зал, опыт — 3 года в зале.")
    setup = (await state.get_data())["ai_setup"]
    # Известное — одним подтверждением, отдельно — только неизвестное; вопрос
    # модели про дни повторяет ядро и выброшен.
    assert [q["slot"] for q in setup["questions"]] == [ai_setup_flow.CONFIRM_SLOT, "days", "time", "injuries"]

    # «Поправить» кнопкой — следом вопросы названных вводных.
    await ai_handler.ai_setup_choice(chat.callback("ai:qa:0:1", msg_id=setup["msg_id"]), state)
    setup = (await state.get_data())["ai_setup"]
    assert setup["idx"] == 1
    assert setup["questions"][1]["slot"] == "goal"
    assert "ВОПРОС 2" in chat.questions_shown[-1].upper()


# ---------- приложение (/v1) ----------


@pytest.fixture
def client_factory():
    def _make():
        transport = httpx.ASGITransport(app=api_v1.build_app())
        return httpx.AsyncClient(transport=transport, base_url="http://test")

    return _make


async def _linked_client(fresh_db, client_factory, telegram_id=111):
    await fresh_db.get_or_create_user(telegram_id=telegram_id, username="tester")
    code = await fresh_db.issue_oauth_link_code(telegram_id, ttl_seconds=600, digits=8)
    client = client_factory()
    resp = await client.post("/auth/link", json={"code": code})
    assert resp.status_code == 200, resp.text
    client.headers["Authorization"] = f"Bearer {resp.json()['token']}"
    return client


def _fake_ask(calls: list):
    async def fake_ask(user_id, question, history, on_questions=None, **kwargs):
        calls.append(question)
        if on_questions is not None and len(calls) == 1:
            await on_questions([{"question": "Что подтянуть?", "choices": []}])
        return "Понял по истории: жим растёт, ноги отстают."

    return fake_ask


async def test_v1_known_profile_is_one_confirm_question(fresh_db, client_factory, monkeypatch):
    monkeypatch.setattr(ai_trainer, "is_configured", lambda: True)
    calls: list = []
    monkeypatch.setattr(ai_trainer, "ask", _fake_ask(calls))
    client = await _linked_client(fresh_db, client_factory)
    await fresh_db.update_user(111, goal="набрать массу", experience="3 года в зале",
                               equipment='["зал с полным набором"]', limitations="колено")
    await fresh_db.remember_setup_answers(111, {"days": "4", "time": "60"}, on=dt.date.today().isoformat())

    body = (await client.post("/ai/ask", json={"question": "Собери программу"})).json()

    # Та же форма вопроса, что у остальных (index/total/question/choices/skip_label):
    # приложению новый экран не нужен.
    questions = body["questions"]
    assert set(questions) == {"index", "total", "question", "choices", "skip_label"}
    # Всё базовое известно: подтверждение и один свой вопрос модели в
    # оставшееся место (CONFIRM_MAX_QUESTIONS).
    assert questions["total"] == 2
    with i18n.use_lang("ru"):
        assert questions["choices"] == [i18n.t("ai.screen.setup_confirm.yes"), i18n.t("ai.screen.setup_confirm.edit")]
    assert "4 дня в неделю" in questions["question"] and "около часа" in questions["question"]

    # «Собирай так» — сразу ход за программой с подтверждёнными вводными.
    resp = await client.post("/ai/questions/answer", json={"question_index": 0, "answer": questions["choices"][0]})
    assert resp.json()["questions"]["question"] == "Что подтянуть?"
    resp = await client.post("/ai/questions/answer", json={"question_index": 1, "answer": "Ноги"})
    assert resp.status_code == 200, resp.text
    assert len(calls) == 2
    assert "Собирай так" in calls[1] and "4 дня в неделю" in calls[1]
    # Тренер ответил без нового опросника — круг закрыт, висеть нечему.
    assert await fresh_db.get_ai_setup_state(111) is None
    assert (await client.get("/ai/pending")).json()["questions"] is None


async def test_v1_edit_grows_the_questionnaire(fresh_db, client_factory, monkeypatch):
    monkeypatch.setattr(ai_trainer, "is_configured", lambda: True)
    calls: list = []
    monkeypatch.setattr(ai_trainer, "ask", _fake_ask(calls))
    client = await _linked_client(fresh_db, client_factory)
    await fresh_db.update_user(111, goal="набрать массу", equipment='["зал с полным набором"]')

    body = (await client.post("/ai/ask", json={"question": "Собери программу"})).json()
    # Подтверждение (цель, зал) + неизвестные дни, время, опыт, травмы.
    assert body["questions"]["total"] == 5

    resp = await client.post("/ai/questions/answer", json={"question_index": 0, "answer": "Поправить"})
    assert resp.status_code == 200, resp.text
    questions = resp.json()["questions"]
    # «Поправить» вставил следом вопросы названных вводных с прошлым ответом первым.
    assert questions["index"] == 1 and questions["total"] == 7
    with i18n.use_lang("ru"):
        assert questions["question"] == i18n.t("ai.screen.setup_goal.question")
        assert questions["choices"][0] == i18n.t("ai.screen.setup_goal.choice_mass")
    assert len(calls) == 1  # шаги опросника модель не зовут


async def test_v1_second_vague_round_builds_on_defaults(fresh_db, client_factory, monkeypatch):
    """В приложении после ответов состояние стиралось целиком, и второй круг
    начинал ядро заново — «Sí» крутило анкету по кругу. Теперь остаются
    счётчики кругов, как у бота, а второй круг без ответов уходит в сборку."""
    monkeypatch.setattr(ai_trainer, "is_configured", lambda: True)
    calls: list = []

    async def fake_ask(user_id, question, history, on_questions=None, **kwargs):
        calls.append(question)
        if on_questions is not None and len(calls) <= 2:
            await on_questions([{"question": "¿Cuántos días puedes entrenar?", "choices": []}])
        return "Vale."

    monkeypatch.setattr(ai_trainer, "ask", fake_ask)
    client = await _linked_client(fresh_db, client_factory)
    await fresh_db.set_user_lang(111, "es")

    body = (await client.post("/ai/ask", json={"question": "Hazme un programa"})).json()
    total = body["questions"]["total"]
    for index in range(total):
        resp = await client.post("/ai/questions/answer", json={"question_index": index, "answer": "Sí"})
        assert resp.status_code == 200, resp.text
    # Второй круг — только вопрос модели, без ядра.
    second = resp.json()["questions"]
    assert second["total"] == 1 and second["question"] == "¿Cuántos días puedes entrenar?"

    resp = await client.post("/ai/questions/answer", json={"question_index": 0, "answer": "sí"})
    assert resp.status_code == 200, resp.text
    assert calls[-1].startswith(i18n.t_in("es", "ai.screen.setup_enough_frame"))
