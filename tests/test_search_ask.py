"""«Спросить тренера, что это» (search_ask.py): только по нажатию, общий кэш,
отказ — «не подскажу», а не ошибка."""

import httpx
import pytest

import ai_limits
import ai_trainer
import api_v1
import config
import db
import i18n
import search_ask
from handlers import workout
from tests.test_workout_picker import _make_callback, _make_message, _make_state


class _Model:
    def __init__(self, picked_name="Жим в тренажёре Хаммер", difference="хват уже"):
        self.calls = 0
        self.picked_name = picked_name
        self.difference = difference

    async def __call__(self, user_id, query, lang, by_id):
        self.calls += 1
        if self.picked_name is None:
            return {"id": search_ask.NONE_ID, "difference": ""}
        key = next(k for k, t in by_id.items() if t["name"] == self.picked_name)
        return {"id": key, "difference": self.difference}


@pytest.fixture
def model(monkeypatch):
    fake = _Model()
    monkeypatch.setattr(search_ask, "_model_answer", fake)
    return fake


async def test_answer_names_catalog_template_with_difference(fresh_db, user_id, model):
    answer = await search_ask.ask(user_id, "жим в хаммере сидя на грудь узким", "ru")
    assert answer.template["name"] == "Жим в тренажёре Хаммер"
    assert answer.cached is False
    with i18n.use_lang("ru"):
        text = answer.text("ru")
    assert text.startswith("Это Жим в тренажёре Хаммер, только хват уже.")


async def test_second_ask_is_cached_for_everyone(fresh_db, user_id, model):
    await search_ask.ask(user_id, "Жим в Хаммере  узким", "ru")
    other = await db.get_or_create_user(telegram_id=222, username="other")
    answer = await search_ask.ask(other["telegram_id"], "жим в хаммере узким", "ru")
    assert answer.cached is True
    assert model.calls == 1
    # Другой язык — свой ответ: фраза «чем отличается» на языке атлета.
    await search_ask.ask(user_id, "жим в хаммере узким", "en")
    assert model.calls == 2


async def test_cache_keeps_no_query_text(fresh_db, user_id, model):
    await search_ask.ask(user_id, "жим в хаммере пупырчатым хватом", "ru")
    cur = await db.conn().execute("SELECT * FROM search_ask_cache")
    rows = [dict(r) for r in await cur.fetchall()]
    assert len(rows) == 1
    assert "пупыр" not in str(rows).lower()
    assert "user_id" not in rows[0]


async def test_none_answer(fresh_db, user_id, monkeypatch):
    monkeypatch.setattr(search_ask, "_model_answer", _Model(picked_name=None))
    answer = await search_ask.ask(user_id, "кардио на батуте", "ru")
    assert answer.template is None
    with i18n.use_lang("ru"):
        assert "нет" in answer.text("ru")


async def test_unknown_id_is_not_trusted(fresh_db, user_id, monkeypatch):
    async def fake(user_id, query, lang, by_id):
        return {"id": "99999999", "difference": ""}

    monkeypatch.setattr(search_ask, "_model_answer", fake)
    with pytest.raises(search_ask.Unavailable):
        await search_ask.ask(user_id, "что-то странное", "ru")


def test_long_difference_is_dropped():
    assert search_ask._clean_difference("хват уже.") == "хват уже"
    assert search_ask._clean_difference("x" * (search_ask.MAX_DIFFERENCE_CHARS + 1)) == ""
    assert search_ask._clean_difference(None) == ""


async def test_limit_makes_it_unavailable(fresh_db, user_id, monkeypatch):
    """Квота кончилась — до модели не доходит, Unavailable."""
    monkeypatch.setattr(ai_trainer, "is_configured", lambda: True)
    monkeypatch.setattr(config, "AI_SEARCH_ASK_DAILY_LIMIT", 1)
    await db.increment_ai_usage(user_id, ai_limits.KIND_SEARCH_ASK)
    called = []

    def boom():
        called.append(1)
        raise AssertionError("model must not be called")

    class _Backend:
        model = "x"
        quick_effort = "none"
        effort = "medium"

        class client:
            class chat:
                class completions:
                    create = staticmethod(lambda **kw: boom())

    monkeypatch.setattr(ai_trainer, "luna_backend", lambda: _Backend())
    with pytest.raises(search_ask.Unavailable):
        await search_ask.ask(user_id, "жим в хаммере узким", "ru")
    assert called == []
    assert ai_limits.KIND_SEARCH_ASK == "search_ask"


# ---------- /v1 ----------

@pytest.fixture
def client_factory():
    def _make():
        transport = httpx.ASGITransport(app=api_v1.build_app())
        return httpx.AsyncClient(transport=transport, base_url="http://test")

    return _make


async def _client(fresh_db, client_factory, telegram_id=111, lang="ru"):
    await fresh_db.get_or_create_user(telegram_id=telegram_id, username="tester")
    await fresh_db.set_user_lang(telegram_id, lang)
    code = await fresh_db.issue_oauth_link_code(telegram_id, ttl_seconds=600, digits=8)
    client = client_factory()
    resp = await client.post("/auth/link", json={"code": code})
    assert resp.status_code == 200, resp.text
    client.headers["Authorization"] = f"Bearer {resp.json()['token']}"
    return client


async def test_v1_ask_returns_template_and_text(fresh_db, client_factory, model):
    client = await _client(fresh_db, client_factory, lang="en")
    model.difference = "narrower grip"
    resp = await client.post("/exercise-templates/ask", json={"query": "hammer press narrow"})
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["available"] is True
    assert body["template"]["original_name"] == "Жим в тренажёре Хаммер"
    assert body["template"]["name"] in body["text"]
    assert "narrower grip" in body["text"]
    assert not any("а" <= ch.lower() <= "я" for ch in body["text"])


async def test_v1_ask_unavailable_is_not_an_error(fresh_db, client_factory, monkeypatch):
    async def fail(*args):
        raise search_ask.Unavailable("limit")

    monkeypatch.setattr(search_ask, "_model_answer", fail)
    client = await _client(fresh_db, client_factory)
    resp = await client.post("/exercise-templates/ask", json={"query": "жим узким"})
    assert resp.status_code == 200
    assert resp.json() == {
        "text": i18n.t_in("ru", "search.ask.unavailable"), "template": None, "cached": False, "available": False,
    }


async def test_v1_ask_needs_a_query(fresh_db, client_factory, model):
    client = await _client(fresh_db, client_factory)
    resp = await client.post("/exercise-templates/ask", json={"query": "   "})
    assert resp.status_code == 400
    assert resp.json()["message"] == i18n.t_in("ru", "search.ask.bad_query")


async def test_v1_ask_needs_ai_consent(fresh_db, client_factory, model):
    client = await _client(fresh_db, client_factory)
    client.headers["X-AI-Consent-Flow"] = "1"
    resp = await client.post("/exercise-templates/ask", json={"query": "жим узким"})
    assert resp.status_code == 403
    assert model.calls == 0


# ---------- бот ----------

async def test_bot_offers_ask_button_on_similar_and_answers(fresh_db, user_id, model):
    state = await _make_state(user_id)
    message = _make_message(user_id, "жим в хаммере сидя на грудь узким")
    await workout.pick_exercise_search(message, state)
    rows = message.bot.send_message.await_args.kwargs["reply_markup"].inline_keyboard
    datas = [b.callback_data for row in rows for b in row]
    assert "pick:ask" in datas
    assert datas.index("pick:ask") < datas.index("pick:newquery")


async def test_bot_ask_answers_with_log_here(fresh_db, user_id, model):
    state = await _make_state(user_id, pick_query="жим в хаммере сидя на грудь узким")
    callback = _make_callback(user_id, "pick:ask")
    with i18n.use_lang("ru"):
        await workout.pick_ask_coach(callback, state)
    kwargs = callback.bot.send_message.await_args.kwargs
    assert "Это Жим в тренажёре Хаммер, только хват уже." in kwargs["text"]
    datas = [b.callback_data for row in kwargs["reply_markup"].inline_keyboard for b in row]
    tpl = (await db.find_global_templates_by_names(["Жим в тренажёре Хаммер"]))["Жим в тренажёре Хаммер"]
    assert datas[0] == f"pick:tpladd:{tpl['id']}"
    assert "pick:newquery" in datas


async def test_bot_ask_unavailable_keeps_create(fresh_db, user_id, monkeypatch):
    async def fail(*args):
        raise search_ask.Unavailable("limit")

    monkeypatch.setattr(search_ask, "_model_answer", fail)
    state = await _make_state(user_id, pick_query="жим узким")
    callback = _make_callback(user_id, "pick:ask")
    with i18n.use_lang("ru"):
        await workout.pick_ask_coach(callback, state)
    kwargs = callback.bot.send_message.await_args.kwargs
    assert i18n.t_in("ru", "search.ask.unavailable") in kwargs["text"]
    datas = [b.callback_data for row in kwargs["reply_markup"].inline_keyboard for b in row]
    assert datas[0] == "pick:newquery"
