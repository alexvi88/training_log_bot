"""Фото к вопросу тренеру видно и на следующих ходах.

Живой случай владельца: фото + «норм если делать так вместо скручиваний на
блоке?», тренер ответил по снимку; следом «а хип флексоры тут не больше
работают?» — «без фото не могу, пришли ещё раз», а на «я же скинул фото выше» —
«я потерял к нему доступ». В истории вместо снимка стояла пометка уже со
следующего хода. Теперь там ссылка (ai_trainer.PHOTO_REFS_KEY), картинка
собирается под каждый запрос, а из вида снимок уходит только на срезе окна
(префикс кэша там и так переписан) или сверх потолка.
"""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from luna_fakes import as_luna

import ai_trainer
import chat_attachments
import config

pytestmark = pytest.mark.asyncio

PHOTO = "data:image/jpeg;base64," + "QUJD" * 2000


def _response(content):
    message = SimpleNamespace(content=content, tool_calls=None, reasoning_content=None)
    return SimpleNamespace(choices=[SimpleNamespace(message=message)])


@pytest.fixture(autouse=True)
def _no_photo_cache():
    ai_trainer._PHOTO_CACHE.clear()
    yield
    ai_trainer._PHOTO_CACHE.clear()


@pytest.fixture
def luna(monkeypatch):
    def install(*answers):
        client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(
            create=AsyncMock(side_effect=[_response(a) for a in answers]),
        )))
        fake = as_luna(client)
        monkeypatch.setattr(ai_trainer, "_get_client", lambda: fake)
        return fake

    return install


def _images(body: dict) -> list[str]:
    return [
        part["image_url"]
        for item in body["input"] if isinstance(item.get("content"), list)
        for part in item["content"] if part.get("type") == "input_image"
    ]


async def _ask(user_id, question, history, **kwargs):
    cell: dict = {}

    async def on_wire(messages):
        cell["wire"] = messages

    await ai_trainer.ask(user_id, question, history=history, on_wire=on_wire, **kwargs)
    return cell["wire"]


async def test_follow_up_sees_the_photo_and_history_keeps_only_a_reference(fresh_db, user_id, luna):
    fake = luna("Это подъём коленей в висе — норм замена.", "Да, сгибатели бедра тут пашут.")
    loads: list = []

    async def loader(ref):
        loads.append(ref)
        return PHOTO

    wire = await _ask(
        user_id, "норм если делать так вместо скручиваний?", [],
        image_data_url=PHOTO, image_refs=[{"tg": "FILE-1"}], photo_loader=loader,
    )
    dumped = json.dumps(wire, ensure_ascii=False)
    assert "base64" not in dumped and "QUJD" not in dumped
    assert wire[0][ai_trainer.PHOTO_REFS_KEY] == [{"tg": "FILE-1"}]
    assert ai_trainer.PHOTO_GONE_NOTE not in dumped

    await _ask(user_id, "а хип флексоры тут не больше работают?", wire, photo_loader=loader)

    first, second = fake.requests
    assert _images(second) == [PHOTO]
    assert loads == [{"tg": "FILE-1"}]
    # Префикс кэша: начало второго запроса — байт в байт первый запрос.
    assert second["input"][: len(first["input"])] == first["input"]
    # Приватное поле ссылки провайдеру не уходит.
    assert ai_trainer.PHOTO_REFS_KEY not in json.dumps(second)


async def test_app_reference_is_read_from_the_chat_attachment(fresh_db, user_id, luna, tmp_path, monkeypatch):
    """/v1: файл истории чата уже лежит на диске — ai_trainer собирает его сам,
    той же строкой (mime из первого раза)."""
    monkeypatch.setattr(config, "AI_CHAT_MEDIA_DIR", str(tmp_path))
    raw = b"\xff\xd8-photo"
    name = chat_attachments.save_photo(user_id, raw, "jpg")
    url = "data:image/jpg;base64," + __import__("base64").b64encode(raw).decode()
    fake = luna("вижу", "да")

    wire = await _ask(user_id, "что это?", [], image_data_url=url,
                      image_refs=[{"chat": name, "mime": "image/jpg"}])
    await _ask(user_id, "а пресс работает?", wire)

    assert _images(fake.requests[1]) == [url]


async def test_missing_photo_becomes_the_note_in_the_request(fresh_db, user_id, luna):
    fake = luna("вижу", "по памяти")

    async def gone(ref):
        return None

    wire = await _ask(user_id, "что это?", [], image_data_url=PHOTO,
                      image_refs=[{"tg": "X"}], photo_loader=gone)
    wire2 = await _ask(user_id, "а пресс?", wire, photo_loader=gone)

    assert _images(fake.requests[1]) == []
    assert ai_trainer.PHOTO_GONE_NOTE in json.dumps(fake.requests[1], ensure_ascii=False)
    # Сохранённая история не переписана — ссылка остаётся (тот же префикс).
    assert wire2[0] == wire[0]


def _turns(n_after: int, photo_first: bool = True) -> list[dict]:
    history: list[dict] = []
    first = {"role": "user", "content": "фото?"}
    if photo_first:
        first[ai_trainer.PHOTO_REFS_KEY] = [{"tg": "OLD"}]
    history += [first, {"role": "assistant", "content": "вижу"}]
    for i in range(n_after):
        history += [{"role": "user", "content": f"вопрос {i} " + "x" * 400}, {"role": "assistant", "content": "ок"}]
    return history


async def test_photo_stays_in_view_between_trims():
    history = _turns(10)
    assert ai_trainer._photos_out_of_view(history, 4, max_visible=6) is history


async def test_old_photo_leaves_view_at_the_step_trim(monkeypatch):
    """Срез ступенькой и так переписывает префикс — там и уходят старые фото."""
    recent = {"role": "user", "content": "свежее", ai_trainer.PHOTO_REFS_KEY: [{"tg": "NEW"}]}
    history = _turns(6) + [recent, {"role": "assistant", "content": "вижу"}] + _turns(2, photo_first=False)
    keep = history[2:]  # первый ход уйдёт в срез, фото «OLD» — тоже
    monkeypatch.setattr(config, "AI_WIRE_HISTORY_MAX_CHARS", ai_trainer._message_wire_chars(None, history[0]) + sum(
        ai_trainer._message_wire_chars(None, m) for m in history[1:]) - 1)
    monkeypatch.setattr(config, "AI_WIRE_HISTORY_TRIM_TO_CHARS", sum(
        ai_trainer._message_wire_chars(None, m) for m in keep) + 10)

    window = await ai_trainer._step_trimmed_history(1, history, None)

    assert not any(m.get(ai_trainer.PHOTO_REFS_KEY) == [{"tg": "OLD"}] for m in window)
    fresh = next(m for m in window if m.get("content", "").startswith("свежее"))
    assert fresh[ai_trainer.PHOTO_REFS_KEY] == [{"tg": "NEW"}]

    # Фото старше AI_PHOTO_VISIBLE_TURNS в оставшемся окне — пометкой.
    old_in_window = _turns(config.AI_PHOTO_VISIBLE_TURNS)
    out = ai_trainer._photos_out_of_view(old_in_window, config.AI_PHOTO_VISIBLE_TURNS)
    assert ai_trainer.PHOTO_REFS_KEY not in out[0]
    assert out[0]["content"].endswith(ai_trainer.PHOTO_GONE_NOTE)
    assert out[1:] == old_in_window[1:]


async def test_cap_drops_the_oldest_photos_first():
    history: list[dict] = []
    for i in range(7):
        history += [
            {"role": "user", "content": f"фото {i}", ai_trainer.PHOTO_REFS_KEY: [{"tg": f"F{i}"}]},
            {"role": "assistant", "content": "вижу"},
        ]
    out = ai_trainer._photos_out_of_view(history, 100, max_visible=6)
    visible = [m[ai_trainer.PHOTO_REFS_KEY][0]["tg"] for m in out if ai_trainer.PHOTO_REFS_KEY in m]
    assert visible == [f"F{i}" for i in range(1, 7)]


async def test_photo_counts_towards_the_window_size():
    plain = {"role": "user", "content": "вопрос"}
    with_photo = {**plain, ai_trainer.PHOTO_REFS_KEY: [{"tg": "A"}, {"tg": "B"}]}
    assert (
        ai_trainer._message_wire_chars(None, with_photo) - ai_trainer._message_wire_chars(None, plain)
        == 2 * ai_trainer._PHOTO_WIRE_CHARS
    )


async def test_note_does_not_claim_lost_access():
    assert "потерял" not in ai_trainer.PHOTO_GONE_NOTE.replace("не говори, что потерял", "")
    assert "раньше" in ai_trainer.PHOTO_GONE_NOTE
