"""Проход по 499 живым ходам тренера: что поправлено в шапке и в хвосте.

Правила — в системном промпте (стабильная шапка, кэш) и в строке «Клиент»
(хвост последнего вопроса, по клиенту). Серверные страховки — отдельно:
заголовки (test_ai_answer_no_headings), новичок без нордических
(test_ai_program_constraints), пол словами (test_user_gender).
"""

import json

import pytest

import ai_trainer
import i18n


def _app_line() -> str:
    token = ai_trainer.APP_CLIENT.set(True)
    try:
        return ai_trainer._client_line()
    finally:
        ai_trainer.APP_CLIENT.reset(token)


# --- 1. что умеет дневник ------------------------------------------------------

def test_header_knows_the_product():
    """Тренер говорил, что картинок у упражнений нет, не знал про MCP, цену и
    трижды по-разному объяснял, как поправить длительность."""
    prompt = ai_trainer.SYSTEM_PROMPT
    block = prompt[prompt.index("ЧТО УМЕЕТ ДНЕВНИК"):]
    block = block[: block.index("\n\n")]
    for fact in (
        "бесплатны, подписки и платных тарифов нет",
        "Не говори, что картинок нет",
        "наш клип или кадры старта и конца",
        "от первого подхода до последнего",
        "Руками её не поменять нигде",
        "Подключение к Claude и ChatGPT ЕСТЬ",
        "https://athletediary.app/connect",
        "ZIP-архивом",
        "Живой тренер",
        "не утверждай ни «есть», ни\n«нет»",
    ):
        assert fact in block, fact
    assert len(block) < 2200, "блок про продукт разросся — он в кэшируемой шапке"


def test_client_lines_carry_the_paths():
    bot = ai_trainer._client_line()
    for path in ("/mcp", "/ios", i18n.t("btn.change_date"), i18n.t("btn.export_csv"), i18n.t("btn.coach")):
        assert path in bot, path
    app = _app_line()
    for path in ("Подключить к Claude и ChatGPT", "Экспорт", "карандаш → дата", "Поддержка и отзыв"):
        assert path in app, path


# --- 2. факты не переносятся, обещания — только правдивые -----------------------

def test_prompt_keeps_promises_and_advice_honest():
    prompt = ai_trainer.SYSTEM_PROMPT
    assert "«сам подрежу», «напомню через месяц»" in prompt
    assert "Остальное говори как указание атлету" in prompt
    assert "Одни вводные — один ответ" in prompt
    assert "возраст («30 лет») — не стаж" in prompt
    assert "propose_program не вернул deload_dropped" in prompt


# --- 4. питание и безопасность --------------------------------------------------

def test_prompt_counts_cut_protein_from_target_weight():
    prompt = ai_trainer.SYSTEM_PROMPT
    assert "считай от ЦЕЛЕВОГО или сухого веса" in prompt
    assert "Множителей выше 2.2 г/кг не называй" in prompt


def test_prompt_names_rhabdo_red_flags():
    prompt = ai_trainer.SYSTEM_PROMPT
    assert "красные флаги рабдомиолиза" in prompt
    assert "моча цвета чая" in prompt


# --- 5. голос и разметка --------------------------------------------------------

def test_prompt_voice_rules():
    prompt = ai_trainer.SYSTEM_PROMPT
    assert "Ты мужчина. По-русски о себе — только мужской род" in prompt
    assert "«в **Тяга верхнего блока**» —\n  нельзя" in prompt
    assert "максимум одной репликой" in prompt


# --- 6. программа — черновиком, подтверждение — кнопкой ---------------------------

def test_prompt_routes_lists_and_confirmations():
    prompt = ai_trainer.SYSTEM_PROMPT
    assert "Список упражнений на тренировку или программу — ВСЕГДА через propose_program" in prompt
    assert "Атлет вставил свою программу текстом — перенеси её как есть" in prompt
    assert "«подтверждаю», «сохраняй», «беру»" in prompt
    assert "propose_program заново не зови" in prompt


# --- 8. Португальский: Бразилия против Португалии --------------------------------

@pytest.mark.parametrize(
    ("lang", "must", "must_not"),
    [("pt", "português do Brasil", "“tu” (“tens”"), ("pt-PT", "português europeu", "do Brasil")],
)
def test_portuguese_tails_name_the_variant(lang, must, must_not):
    with i18n.use_lang(lang):
        tail = i18n.t("ai.language_tail")
    assert must in tail
    assert must_not not in tail
    assert ("“você”" if lang == "pt" else "“tu”") in tail


def test_header_is_still_one_for_both_clients():
    """Новые правила — в шапке, а пути — в хвосте: шапка от клиента не зависит."""
    header = ai_trainer._system_prompt() + json.dumps(ai_trainer.TOOLS, ensure_ascii=False)
    token = ai_trainer.APP_CLIENT.set(True)
    try:
        app_header = ai_trainer._system_prompt() + json.dumps(ai_trainer.TOOLS, ensure_ascii=False)
    finally:
        ai_trainer.APP_CLIENT.reset(token)
    assert header == app_header
