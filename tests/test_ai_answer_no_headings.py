"""Ответ тренера доходит без заголовков markdown.

Разбор 499 живых ходов: «### Разбор», «## Программа» посреди чата — крупный
шрифт на телефоне, а без rich-сообщений голые решётки. Промпт заголовки
запрещает, а ai_trainer.without_markdown_headings страхует: «#…» в начале
строки становится жирной строкой — и в ответе, и в сохранённой истории.
"""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from luna_fakes import as_luna

import ai_trainer

pytestmark = pytest.mark.asyncio


def _fake_client(content: str):
    message = SimpleNamespace(content=content, tool_calls=None, reasoning_content=None)
    response = SimpleNamespace(choices=[SimpleNamespace(message=message)])
    return SimpleNamespace(
        chat=SimpleNamespace(completions=SimpleNamespace(create=AsyncMock(side_effect=[response])))
    )


async def test_headings_become_bold_lines():
    text = "Вывод.\n### Разбор **жима**\nЖим растёт.\n# Итог\nДальше 85×5."
    assert ai_trainer.without_markdown_headings(text) == (
        "Вывод.\n\n**Разбор жима**\nЖим растёт.\n\n**Итог**\nДальше 85×5."
    )


async def test_text_without_headings_is_untouched():
    text = "**Растёт**\n**жим** — 80→85кг.\n#хэштег без пробела и 3 # 4"
    assert ai_trainer.without_markdown_headings(text) is text
    assert ai_trainer.without_markdown_headings("") == ""


async def test_prompt_forbids_headings_everywhere():
    prompt = ai_trainer.SYSTEM_PROMPT
    assert "Заголовков «#», «##»,\n  «###» не пиши вовсе" in prompt
    assert "\n## " not in prompt


async def test_answer_and_history_lose_headings(fresh_db, user_id, monkeypatch):
    client = _fake_client("### План\nЖми 80×8.")
    monkeypatch.setattr(ai_trainer, "_get_client", lambda: as_luna(client))
    seen: list = []

    async def store(messages):
        seen.append(messages)

    answer = await ai_trainer.ask(user_id, "что делать с жимом?", history=[], on_wire=store)
    assert answer == "**План**\nЖми 80×8."
    assert seen[0][-1]["content"] == answer
