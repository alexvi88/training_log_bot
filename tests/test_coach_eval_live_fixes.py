"""Правки по живому прогону евала тренера (ru):

- вводные названы в самой просьбе — опросник не показывается, ask_setup_questions
  отвечает модели «собирай» (ai_trainer.stated_inputs_to_build);
- жирное имя упражнения сразу после предлога получает «упражнении/…» в падеже
  (ai_trainer.bold_names_after_prepositions);
- кириллический обрывок, приклеенный к последней точке, срезается
  (ai_trainer.without_glued_tail), несколько сообщений Responses — абзацами;
- вопрос не на языке профиля: ответ на языке вопроса, но без смеси — директива
  и проверка евала answer_langs.
"""

import json

import pytest

import ai_trainer
import i18n
from coach_eval import checks

DAYS_IN_REQUEST = "Собери мне сплит на 4 дня: верх/низ, зал, цель масса, тренируюсь 3 года, 75 минут, травм нет."
SIX_EXERCISES = "Дай мне тренировку из 6 упражнений на грудь и спину на сегодня, зал, час есть."


@pytest.mark.parametrize("text", [
    DAYS_IN_REQUEST,
    SIX_EXERCISES,
    "Составь программу на 3 дня фулбади: зал, новичок, цель — сила, 60 минут, травм нет.",
    "Собери мне программу на 3 дня в неделю: силовая, зал со штангой, 75 минут, травм нет.",
    "Build me a 4 day upper/lower split: gym, goal muscle, 3 years training, 75 minutes, no injuries.",
    "Что потренировать сегодня? Есть 45 минут.",
])
def test_stated_inputs_build_right_away(text):
    assert ai_trainer.stated_inputs_to_build(text)


@pytest.mark.parametrize("text", [
    "Составь мне программу",
    "Собери программу на 4 дня",
    "Хочу программу на 3 дня дома",
    "Собери сплит на 4 дня: зал, масса, 75 минут — но сначала задай мне вопросы.",
    "",
    None,
])
def test_bare_requests_still_get_the_questionnaire(text):
    assert ai_trainer.stated_inputs_to_build(text) is None


def test_service_turns_never_skip_the_questionnaire():
    for lang in ("ru", "en"):
        with i18n.use_lang(lang):
            assert ai_trainer.stated_inputs_to_build(i18n.t("ai.screen.build_program_seed")) is None
            assert ai_trainer.stated_inputs_to_build(i18n.t("ai.screen.build_workout_seed"), today=True) is None
    with i18n.use_lang("ru"):
        answers = i18n.t("ai.screen.setup_answers_header") + "\nДни — 4\n" + i18n.t(
            "ai.screen.setup_original_goal", goal=DAYS_IN_REQUEST)
        assert ai_trainer.stated_inputs_to_build(answers) is None


def test_today_mode_needs_time_muscles_or_count():
    assert ai_trainer.stated_inputs_to_build("Собери тренировку на грудь", today=True) == ["muscles"]
    assert ai_trainer.stated_inputs_to_build("Собери тренировку", today=True) is None


async def test_ask_setup_questions_answers_build_now_without_showing_questions():
    shown = []

    async def on_questions(questions):
        shown.append(questions)

    raw = await ai_trainer.execute_tool(
        1, "ask_setup_questions", {"questions": [{"question": "Что в приоритете?"}]},
        on_questions=on_questions, user_text=DAYS_IN_REQUEST,
    )
    payload = json.loads(raw)
    assert shown == []
    assert payload["asked"] is False and payload["build_now"] is True
    assert "days" in payload["stated_in_request"]
    assert "propose_program" in payload["note"]


def test_prompt_says_stated_request_builds_directly():
    prompt = ai_trainer.SYSTEM_PROMPT
    assert "Сначала перечитай САМУ просьбу" in prompt
    assert "не «Ориентир\n  в **Жим штанги стоя** — 57.5кг»" in prompt


NAMES = {ai_trainer._name_key(n) for n in ("Жим штанги стоя", "Подъём штанги на бицепс", "Жим штанги лёжа")}


@pytest.mark.parametrize(("text", "fixed"), [
    ("Ориентир в **Жим штанги стоя** — 57.5кг.", "Ориентир в упражнении **Жим штанги стоя** — 57.5кг."),
    ("В **Подъём штанги на бицепс** подбери вес.", "В упражнении **Подъём штанги на бицепс** подбери вес."),
    ("Во **Жим штанги лёжа** держи лопатки.", "В упражнении **Жим штанги лёжа** держи лопатки."),
    ("После **Жим штанги лёжа** отдохни.", "После упражнения **Жим штанги лёжа** отдохни."),
    ("К **Жим штанги стоя** добавь 2.5кг.", "К упражнению **Жим штанги стоя** добавь 2.5кг."),
    ("О **Жим штанги стоя** поговорим.", "Об упражнении **Жим штанги стоя** поговорим."),
])
def test_bold_name_after_preposition_gets_a_noun(text, fixed):
    assert ai_trainer.bold_names_after_prepositions(text, NAMES) == fixed
    assert checks.tone_checks(fixed, "ru", None, "t")[-1]["ok"]


@pytest.mark.parametrize("text", [
    "Ставь на **Жим штанги лёжа** 3×5.",  # «на» — два падежа, не трогаем
    "Сделай в **3 подхода** по 8.",  # не имя упражнения
    "**Жим штанги стоя**: ориентир 57.5кг.",
    "Ориентир в жиме штанги стоя — 57.5кг.",
])
def test_bold_fix_leaves_the_rest_alone(text):
    assert ai_trainer.bold_names_after_prepositions(text, NAMES) is text


async def test_bold_fix_runs_only_in_russian(monkeypatch):
    text = "Ориентир в **Жим штанги стоя** — 57.5кг."

    async def no_exercises(_user_id):
        return []

    monkeypatch.setattr(ai_trainer.db, "list_user_exercises", no_exercises)
    with i18n.use_lang("ru"):
        assert "в упражнении **Жим штанги стоя**" in await ai_trainer._bold_names_in_case(1, text)
    with i18n.use_lang("en"):
        assert await ai_trainer._bold_names_in_case(1, text) == text


def test_glued_tail_is_cut():
    assert ai_trainer.without_glued_tail(
        "Грудь и спина восстановились на 62% — тяжёлую работу на них пока не ставлю.осмотримо"
    ) == "Грудь и спина восстановились на 62% — тяжёлую работу на них пока не ставлю."
    for fine in ("Подробно — https://athletediary.app", "Жим, тяга и т.д", "Готово.", ""):
        assert ai_trainer.without_glued_tail(fine) == fine


def test_responses_messages_are_paragraphs_not_glued():
    def message(text):
        return {"type": "message", "content": [{"type": "output_text", "text": text}]}

    assert ai_trainer._responses_text({"output": [message("Первое."), message("Второе.")]}) == "Первое.\n\nВторое."
    assert ai_trainer._responses_text({"output": [message("Одно.")]}) == "Одно."


EXCEPTION_NO_MIX = {
    "ru": "включая названия упражнений",
    "en": "exercise names included",
    "es": "nombres de ejercicios incluidos",
    "pt": "nomes de exercícios incluídos",
    "pt-PT": "nomes de exercícios incluídos",
    "de": "Übungsnamen eingeschlossen",
    "fr": "noms d’exercices compris",
    "tr": "hareket adları dahil",
}


def test_language_tail_forbids_mixing_when_answering_in_the_question_language():
    for lang, phrase in EXCEPTION_NO_MIX.items():
        assert phrase in i18n.t_in(lang, "ai.language_tail"), lang


def _run(answer):
    return {"facts": {"lang": "ru"}, "turns": [{"index": 0, "answer": answer, "tools": []}]}


def test_answer_langs_accepts_either_language_but_not_a_mix():
    case = {"id": "x", "turns": ["?"], "answer_langs": ["en", "ru"]}

    def lang_ok(answer):
        return next(c for c in checks.evaluate(case, _run(answer)) if c["check"] == "lang")["ok"]

    assert lang_ok("Add 2.5 kg to the **Barbell Bench Press** next week and keep the reps.")
    assert lang_ok("Добавь 2.5кг к жиму на следующей неделе и держи повторы.")
    assert not lang_ok("Add 2.5 kg to the **Жим штанги лёжа** next week and keep the same five reps.")
