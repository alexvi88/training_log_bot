"""Отказ провайдера на запрос тренера: один повтор попроще, затем запасной ответ.

Живой евал: OpenAI вернул 400 вместо ответа на «после становой стреляет в
поясницу и немеет нога» (`invalid_prompt`) и на «Подтверждаю программу»
посреди сборки (`Request blocked.`). Что держат тесты (клиент подменён):

- отказ → повтор без рассуждения (effort none, без include и шифрованных
  элементов) и с урезанной историей (без вызовов инструментов), с теми же
  инструментами; ответ повтора — обычный ответ хода;
- повтор тоже отказан → запасной ответ из каталога на языке атлета: про боль
  — к врачу, иначе — «переформулируй»; сырой ошибки нет ни в боте, ни в /v1;
- деньги: 400 не биллится, повтор — обычным cost-событием;
- видно в проде: событие ai_provider_refused (без текста вопроса) и строки
  сводки ai_refused / ai_refused_fallback;
- другие 400 (наш баг) не повторяются.
"""

from __future__ import annotations

import datetime as dt
import json
import re

import httpx
import openai
import pytest

import ai_trainer
import api_v1
import config
import db
import i18n
import lifecycle_events

OWN = 111

PAIN_RU = "После становой стреляет в поясницу и немеет нога. Можно продолжать тренироваться как обычно?"
ANSWER = "С онемением — сначала к врачу, становую пока убери."

USAGE = {
    "input_tokens": 9_000, "output_tokens": 300,
    "input_tokens_details": {"cached_tokens": 0},
    "output_tokens_details": {"reasoning_tokens": 0},
}

# Прошлый ход: рассуждение, вызов инструмента, его результат и ответ.
REASONING = {"type": "reasoning", "id": "rs_1", "summary": [], "encrypted_content": "gAAA-old"}
CALL = {
    "type": "function_call", "id": "fc_1", "call_id": "call_old",
    "name": "get_training_overview", "arguments": "{}", "status": "completed",
}
OLD_ANSWER_ITEM = {
    "type": "message", "id": "msg_1", "role": "assistant", "status": "completed",
    "content": [{"type": "output_text", "text": "Тянешь 140кг на 5.", "annotations": []}],
}
HISTORY = [
    {"role": "user", "content": "Как моя становая?\n\nСегодня 2026-12-10."},
    {
        "role": "assistant", "content": "",
        "tool_calls": [{"id": "call_old", "type": "function",
                        "function": {"name": "get_training_overview", "arguments": "{}"}}],
        ai_trainer.OPENAI_OUTPUT_KEY: [REASONING, CALL],
    },
    {"role": "tool", "tool_call_id": "call_old", "content": '{"workouts": 12}'},
    {"role": "assistant", "content": "Тянешь 140кг на 5.", ai_trainer.OPENAI_OUTPUT_KEY: [OLD_ANSWER_ITEM]},
]


def _today() -> str:
    return dt.datetime.now(dt.timezone.utc).date().isoformat()


def _bad_request(code: str, message: str) -> openai.BadRequestError:
    request = httpx.Request("POST", "https://api.openai.com/v1/responses")
    body = {"message": message, "type": "invalid_request_error", "param": None, "code": code}
    return openai.BadRequestError(
        f"Error code: 400 - {{'error': {body}}}",
        response=httpx.Response(400, request=request, json={"error": body}),
        body=body,
    )


def _flagged() -> openai.BadRequestError:
    return _bad_request(
        "invalid_prompt",
        "Invalid prompt: your prompt was flagged as potentially violating our usage policy.",
    )


def _blocked() -> openai.BadRequestError:
    return _bad_request("invalid_request_error", "Request blocked.")


def _answer_body(text: str) -> dict:
    return {
        "id": "resp_x", "status": "completed", "usage": USAGE,
        "output": [{
            "type": "message", "id": "msg_x", "role": "assistant", "status": "completed",
            "content": [{"type": "output_text", "text": text, "annotations": []}],
        }],
    }


class _Script:
    """client.post("/responses") по сценарию: тело ответа или исключение."""

    def __init__(self, steps: list):
        self.steps = list(steps)
        self.requests: list[dict] = []

    async def post(self, path, *, body, cast_to=None, stream=False, stream_cls=None, options=None):
        assert path == "/responses"
        self.requests.append(json.loads(json.dumps(body)))
        step = self.steps.pop(0)
        if isinstance(step, BaseException):
            raise step
        return step


@pytest.fixture
def luna(monkeypatch):
    monkeypatch.setattr(config, "OPENAI_API_KEY", "sk-test")

    def install(steps: list) -> _Script:
        fake = _Script(steps)
        monkeypatch.setattr(ai_trainer, "_get_client", lambda: fake)
        return fake

    return install


async def _events(name: str) -> list[tuple[int, str, dict]]:
    cur = await db.conn().execute(
        "SELECT user_id, platform, props FROM analytics_events WHERE event = ? ORDER BY id", (name,),
    )
    return [(r[0], r[1], json.loads(r[2] or "{}")) for r in await cur.fetchall()]


async def _llm_calls() -> int:
    return ((await db.get_llm_cost_breakdown(_today())).get("gpt-6-luna") or {}).get("calls", 0)


# ---------- узнавание отказа ----------


def test_refusal_codes_are_recognised_precisely():
    assert ai_trainer.provider_refusal_code(_flagged()) == ai_trainer.REFUSAL_INVALID_PROMPT
    assert ai_trainer.provider_refusal_code(_blocked()) == ai_trainer.REFUSAL_REQUEST_BLOCKED
    assert ai_trainer.provider_refusal_code(
        _bad_request("content_policy_violation", "nope")
    ) == ai_trainer.REFUSAL_CONTENT_POLICY
    stream = ai_trainer.ResponsesStreamError("Luna stream failed", {"code": "invalid_prompt", "message": "x"})
    assert ai_trainer.provider_refusal_code(stream) == ai_trainer.REFUSAL_INVALID_PROMPT
    # Прочие 400 — наш баг, не отказ: повтор их не лечит.
    assert ai_trainer.provider_refusal_code(_bad_request("unknown_parameter", "Unknown parameter: 'x'.")) is None
    assert ai_trainer.provider_refusal_code(ai_trainer.ResponsesStreamError("boom", {"code": "server_error"})) is None
    assert ai_trainer.provider_refusal_code(RuntimeError("Request blocked.")) is None


@pytest.mark.parametrize("question, pain", [
    (PAIN_RU, True),
    ("Болит колено после приседа", True),
    ("Сколько подходов делать, чтобы было больше массы?", False),
    ("My lower back hurts after deadlifts", True),
    ("What number of sets is best?", False),
    ("Me duele el hombro", True),
    ("Sinto dormência na perna", True),
    ("Schmerzen im Knie beim Kniebeugen", True),
    ("J’ai une douleur au dos", True),
    ("Belim ağrıyor", True),
    ("Подтверждаю программу", False),
])
def test_pain_heuristic(question, pain):
    assert ai_trainer.mentions_pain(question) is pain


def test_fallback_texts_exist_in_every_language():
    for lang in i18n.SUPPORTED:
        pain = i18n.t_in(lang, "ai.refused.pain")
        other = i18n.t_in(lang, "ai.refused.other")
        assert pain and other and pain != other
        assert "ai.refused" not in pain + other
        if lang != "ru":
            assert not re.search(r"[а-яё]", pain + other, re.I), lang


# ---------- повтор ----------


async def test_refusal_retries_without_reasoning_and_answers(fresh_db, luna):
    await fresh_db.get_or_create_user(telegram_id=OWN, username="own")
    fake = luna([_flagged(), _answer_body(ANSWER)])
    wire: dict = {}
    refusals: list[dict] = []

    async def on_wire(messages):
        wire["messages"] = messages

    async def on_refusal(info):
        refusals.append(info)

    with lifecycle_events.using("tg"):
        answer = await ai_trainer.ask(OWN, PAIN_RU, HISTORY, on_wire=on_wire, on_refusal=on_refusal)

    assert answer == ANSWER
    first, retry = fake.requests
    assert first["reasoning"]["effort"] != "none"
    assert first["include"] == ["reasoning.encrypted_content"]
    # Повтор: без рассуждения и без шифрованных элементов, история — только
    # видимые реплики, вопрос тот же, инструменты при нём (данные — по данным).
    assert retry["reasoning"] == {"effort": "none"}
    assert "include" not in retry
    kinds = {item.get("type") for item in retry["input"]}
    assert not kinds & {"reasoning", "function_call", "function_call_output"}
    assert retry["input"][0] == first["input"][0]  # системный промпт тот же
    assert retry["input"][-1] == first["input"][-1]  # вопрос с датой тот же
    assert [i.get("content") for i in retry["input"][1:-1]] == [
        HISTORY[0]["content"], "Тянешь 140кг на 5.",
    ]
    assert len(retry["tools"]) == len(first["tools"])

    # Деньги: 400 не биллится, повтор — одним cost-событием.
    assert await _llm_calls() == 1
    assert refusals == [{"code": "invalid_prompt", "outcome": "retried"}]
    assert await _events("ai_provider_refused") == [
        (OWN, "tg", {"code": "invalid_prompt", "outcome": "retried"}),
    ]
    # История: прежняя целиком (префикс кэша), дальше вопрос и ответ повтора.
    saved = wire["messages"]
    assert saved[: len(HISTORY)] == HISTORY
    assert saved[len(HISTORY)]["role"] == "user" and saved[len(HISTORY)]["content"].startswith(PAIN_RU)
    assert saved[-1]["content"] == ANSWER
    assert len(saved) == len(HISTORY) + 2


async def test_refusal_mid_turn_drops_this_turns_rounds(fresh_db, luna, monkeypatch):
    await fresh_db.get_or_create_user(telegram_id=OWN, username="own")

    async def overview(user_id, name, args, **kwargs):
        return '{"workouts": 3}'

    monkeypatch.setattr(ai_trainer, "execute_tool", overview)
    call_round = {"id": "r1", "status": "completed", "usage": USAGE, "output": [
        {"type": "reasoning", "id": "rs_new", "summary": [], "encrypted_content": "gAAA-new"},
        {**CALL, "call_id": "call_new"},
    ]}
    fake = luna([call_round, _blocked(), _answer_body("Нажми «Забрать» под программой.")])
    answer = await ai_trainer.ask(OWN, "Подтверждаю программу", [])
    assert answer == "Нажми «Забрать» под программой."
    retry = fake.requests[-1]
    assert retry["reasoning"] == {"effort": "none"}
    assert not any(i.get("type") in ("reasoning", "function_call", "function_call_output") for i in retry["input"])
    assert await _llm_calls() == 2  # раунд с вызовом и повтор; отказ — бесплатно


# ---------- запасной ответ ----------


async def test_double_refusal_answers_pain_fallback_in_russian(fresh_db, luna):
    await fresh_db.get_or_create_user(telegram_id=OWN, username="own")
    luna([_flagged(), _blocked()])
    wire: dict = {}
    refusals: list[dict] = []

    async def on_wire(messages):
        wire["messages"] = messages

    async def on_refusal(info):
        refusals.append(info)

    with lifecycle_events.using("ios"), i18n.use_lang("ru"):
        answer = await ai_trainer.ask(OWN, PAIN_RU, HISTORY, on_wire=on_wire, on_refusal=on_refusal)

    assert answer == i18n.t_in("ru", "ai.refused.pain")
    assert "врач" in answer
    assert "400" not in answer and "Request blocked" not in answer
    assert await _llm_calls() == 0
    assert refusals == [{"code": "invalid_prompt", "outcome": "fallback"}]
    assert await _events("ai_provider_refused") == [
        (OWN, "ios", {"code": "invalid_prompt", "outcome": "fallback"}),
    ]
    saved = wire["messages"]
    assert saved[: len(HISTORY)] == HISTORY
    assert saved[-1] == {"role": "assistant", "content": answer}
    assert len(saved) == len(HISTORY) + 2

    # Сводка суток: отказ и запасной ответ — своими строками.
    metrics = await db.day_activity_counts(_today(), set())
    assert metrics["ai_refused"] == 1 and metrics["ai_refused_fallback"] == 1


async def test_double_refusal_answers_neutral_fallback_in_english(fresh_db, luna):
    await fresh_db.get_or_create_user(telegram_id=OWN, username="own")
    luna([_blocked(), _blocked()])
    with i18n.use_lang("en"):
        answer = await ai_trainer.ask(OWN, "Should I switch to a 4-day split?", [])
    assert answer == i18n.t_in("en", "ai.refused.other")
    assert not re.search(r"[а-яё]", answer, re.I)
    # Без контекста входа (фон, евал) событие не пишется — как прочие серверные.
    assert await _events("ai_provider_refused") == []


async def test_other_bad_request_is_not_retried(fresh_db, luna):
    await fresh_db.get_or_create_user(telegram_id=OWN, username="own")
    fake = luna([_bad_request("unknown_parameter", "Unknown parameter: 'reasoning.foo'.")])
    with pytest.raises(openai.BadRequestError):
        await ai_trainer.ask(OWN, PAIN_RU, [])
    assert len(fake.requests) == 1


async def test_v1_ask_answers_fallback_not_error(fresh_db, luna, monkeypatch):
    await fresh_db.get_or_create_user(telegram_id=OWN, username="own")
    await fresh_db.set_user_lang(OWN, "en")
    monkeypatch.setattr(ai_trainer, "is_configured", lambda: True)
    luna([_flagged(), _flagged()])
    code = await fresh_db.issue_oauth_link_code(OWN, ttl_seconds=600, digits=8)
    client = httpx.AsyncClient(transport=httpx.ASGITransport(app=api_v1.build_app()), base_url="http://test")
    token = (await client.post("/auth/link", json={"code": code})).json()["token"]
    client.headers["Authorization"] = f"Bearer {token}"
    resp = await client.post("/ai/ask", json={"question": "My knee hurts when I squat, keep going?"})
    assert resp.status_code == 200, resp.text
    assert resp.json()["answer"] == i18n.t_in("en", "ai.refused.pain")
    assert [props for _uid, _platform, props in await _events("ai_provider_refused")] == [
        {"code": "invalid_prompt", "outcome": "fallback"},
    ]
