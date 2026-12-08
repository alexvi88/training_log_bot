"""Тренер знает, где идёт разговор, — а шапка запроса от клиента не зависит.

Владелец: пользователю приложения Telegram не нужен ни в одном сценарии. Тренер
же представлялся «AI-тренером в Telegram-боте» и слал человека из приложения в
«⚙️ Настройки → 📥 Импорт CSV» и к команде /feedback. Механика клиента теперь
едет строкой «Клиент: …» в хвосте последнего вопроса, рядом с датой: шапка
(системный промпт и схемы инструментов) одна на оба клиента и держит кэш.
"""

import json
import re
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from luna_fakes import as_luna

import ai_trainer
import config
import i18n

pytestmark = pytest.mark.asyncio

# Чего человек из приложения видеть не должен: другой клиент, бот, команды.
_TELEGRAM_ONLY = re.compile(r"Telegram|(?<![\w-])бот(?:а|е|у|ом)?(?![\w-])|/feedback|/start|/mcp")


def _response(content: str):
    message = SimpleNamespace(content=content, tool_calls=None, reasoning_content=None)
    return SimpleNamespace(choices=[SimpleNamespace(message=message)])


def _fake_client(responses):
    return SimpleNamespace(
        chat=SimpleNamespace(completions=SimpleNamespace(create=AsyncMock(side_effect=responses)))
    )


def _header_text() -> str:
    return ai_trainer._system_prompt() + json.dumps(ai_trainer.TOOLS, ensure_ascii=False)


async def test_header_does_not_depend_on_the_client():
    """Шапка байт-в-байт одна у бота и у приложения — иначе два слота кэша."""
    bot_header = _header_text()
    token = ai_trainer.APP_CLIENT.set(True)
    try:
        app_header = _header_text()
    finally:
        ai_trainer.APP_CLIENT.reset(token)
    assert app_header == bot_header


@pytest.mark.parametrize("lang", ["ru", "en"])
async def test_header_has_no_telegram_mechanics(lang):
    with i18n.use_lang(lang):
        hits = _TELEGRAM_ONLY.findall(_header_text())
    assert not hits, f"механика Telegram в общей шапке: {hits}"


def _app_line() -> str:
    token = ai_trainer.APP_CLIENT.set(True)
    try:
        return ai_trainer._client_line()
    finally:
        ai_trainer.APP_CLIENT.reset(token)


async def test_app_tail_names_app_screens_only():
    line = _app_line()
    assert not _TELEGRAM_ONLY.findall(line), line
    assert "Профиль → Настройки → Импорт CSV" in line
    # Бот сохраняет прежние пути.
    bot_line = ai_trainer._client_line()
    assert "🔧 Настройки → 📥 Импорт CSV" in bot_line
    assert "кнопка «📥 Перенести из Hevy/Strong/Lyfta» в меню" in bot_line
    assert "/feedback" in bot_line


async def test_client_line_follows_app_client_flag():
    assert ai_trainer._client_line().startswith("Клиент: Telegram-бот.")
    assert _app_line().startswith("Клиент: iOS-приложение.")


# Надписи кнопок, которые тренер называл по-русски англоязычному атлету:
# «Tap **🗂 Забрать: Today — …**; **▶️ Начать тренировку** is inside».
_RU_BUTTON_LABELS = ("Забрать", "Начать тренировку", "Добавить себе", "Программы", "Поделиться", "Настройки", "Пол")


@pytest.mark.parametrize("lang", ["en", "es", "pt", "de", "fr", "tr"])
@pytest.mark.parametrize("app", [False, True])
async def test_button_labels_follow_the_athlete_language(lang, app):
    token = ai_trainer.APP_CLIENT.set(app)
    try:
        with i18n.use_lang(lang):
            line = ai_trainer._client_line()
            claim = i18n.t("btn.claim_program", program_name="<…>")
            start = i18n.t("btn.start_workout")
    finally:
        ai_trainer.APP_CLIENT.reset(token)
    # Сама строка — инструкция модели по-русски; надписи в кавычках — нет.
    quoted = re.findall(r"«([^»]*)»", line)
    assert f"«{'🗂 ' if not app else ''}{claim}»" in line
    if not app:
        assert f"«{start}»" in line
    for label in quoted:
        assert not re.search(r"[А-Яа-яЁё]", label), (lang, label)
    for ru in _RU_BUTTON_LABELS:
        assert ru not in " ".join(quoted), (lang, ru)


async def test_header_names_no_russian_button_labels():
    """Шапка одна на все языки — русских надписей кнопок в ней быть не должно,
    иначе модель цитирует их атлету на любом языке."""
    prompt = ai_trainer.SYSTEM_PROMPT
    for label in ("🗂 Забрать", "«Забрать", "▶️ Начать", "«Начать тренировку", "строка «Пол»", "«Программах»"):
        assert label not in prompt, label


async def test_en_athlete_turn_has_no_cyrillic_button_labels(fresh_db, user_id, monkeypatch):
    """Весь запрос модели на ходе англоязычного: в хвосте — английские надписи."""
    await fresh_db.set_user_lang(user_id, "en")
    client = _fake_client([_response("ok")])
    monkeypatch.setattr(ai_trainer, "_get_client", lambda: as_luna(client))
    with i18n.use_lang("en"):
        await ai_trainer.ask(user_id, "build me a workout for today", history=[])
        claim = i18n.t("btn.claim_program", program_name="<…>")
    messages = client.chat.completions.create.call_args.kwargs["messages"]
    tail = messages[-1]["content"]
    tail = tail if isinstance(tail, str) else json.dumps(tail, ensure_ascii=False)
    assert f"«🗂 {claim}»" in tail
    request = json.dumps(client.chat.completions.create.call_args.kwargs, ensure_ascii=False)
    for label in ("Забрать", "Начать тренировку", "Добавить себе", "🗂 Программы"):
        assert label not in request, label


async def test_app_turn_request_has_no_telegram(fresh_db, user_id, monkeypatch):
    """Весь запрос модели на ходе из приложения: шапка, схемы и хвост вопроса."""
    client = _fake_client([_response("Профиль → Настройки → Импорт CSV.")])
    monkeypatch.setattr(ai_trainer, "_get_client", lambda: as_luna(client))
    seen: list = []

    async def store(messages):
        seen.append(messages)

    token = ai_trainer.APP_CLIENT.set(True)
    try:
        await ai_trainer.ask(user_id, "как перенести историю из Hevy?", history=[], on_wire=store)
    finally:
        ai_trainer.APP_CLIENT.reset(token)

    request = json.dumps(client.chat.completions.create.call_args.kwargs, ensure_ascii=False)
    hits = _TELEGRAM_ONLY.findall(request)
    assert not hits, f"в запросе из приложения: {hits}"
    assert seen[0][0]["content"].endswith(_app_line())


async def test_bot_turn_keeps_telegram_paths(fresh_db, user_id, monkeypatch):
    client = _fake_client([_response("ок")])
    monkeypatch.setattr(ai_trainer, "_get_client", lambda: as_luna(client))
    seen: list = []

    async def store(messages):
        seen.append(messages)

    await ai_trainer.ask(user_id, "как перенести историю?", history=[], on_wire=store)
    assert seen[0][0]["content"].endswith(ai_trainer._client_line())


async def test_tool_notes_in_the_app_do_not_promise_telegram(fresh_db, user_id, monkeypatch):
    """Визитка «придёт в чат» и «повтори через /feedback» — про бота."""
    await fresh_db.create_routine(user_id, "Ноги")
    monkeypatch.setattr(config, "ADMIN_ID", None)
    token = ai_trainer.APP_CLIENT.set(True)
    try:
        share = await ai_trainer.execute_tool(user_id, "share_program", {"name": "Ноги"})
        feedback = await ai_trainer.execute_tool(
            user_id, "send_feedback_to_admin", {"message": "таймер не звенит", "kind": "bug"}
        )
    finally:
        ai_trainer.APP_CLIENT.reset(token)
    for payload in (share, feedback):
        assert not _TELEGRAM_ONLY.findall(payload), payload
    assert "НЕ БУДЕТ" in share


async def test_tool_notes_quote_buttons_in_the_athlete_language(fresh_db, user_id, monkeypatch):
    """Заметки инструментов называют кнопку под ответом — модель цитирует её
    атлету дословно, значит надпись та же, что на кнопке, на его языке."""
    await fresh_db.set_user_lang(user_id, "en")
    await fresh_db.create_routine(user_id, "Legs")
    monkeypatch.setattr(config, "ADMIN_ID", 424242)
    with i18n.use_lang("en"):
        payloads = [
            await ai_trainer.execute_tool(user_id, "share_program", {"name": "Legs"}),
            await ai_trainer.execute_tool(user_id, "delete_program", {"name": "Legs"}),
            await ai_trainer.execute_tool(
                user_id, "send_feedback_to_admin", {"message": "timer is silent", "kind": "bug"}
            ),
        ]
    for payload in payloads:
        note = json.loads(payload).get("note", "")
        quoted = re.findall(r"«([^»]*)»", note)
        assert quoted, payload
        for label in quoted:
            assert not re.search(r"[А-Яа-яЁё]", label), (label, payload)
