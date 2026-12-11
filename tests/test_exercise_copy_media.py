"""Картинки и описание при «⧉ Сделать копию» и в правке; «Похоже, это дубль»
у копии.

Владелец сделал копию «Reversed Cable Seated Crunch» как вариацию, а приложение
не спросило, брать ли картинки, молча показало кадры каталога, убрать их в
правке было нельзя, а под копией сразу встала подсказка «похоже на … из
каталога — объединить?». Что здесь держится:

- копия по умолчанию берёт всё, как раньше; `keep_media=False` — без своего
  фото и с убранными картинками техники (`media_hidden`), но `media_from`
  остаётся — вернуть их можно; `keep_description=False` — без описания;
- убранные у источника картинки копия наследует убранными;
- PATCH `media_hidden` убирает и возвращает клип, кадры и миниатюру, а
  идентичность, схема мышц и `has_catalog_media` при этом те же;
- у копии (`is_copy`) кандидатов «Похоже, это дубль» нет, у своего
  упражнения с тем же именем — есть;
- бот: переключатели под вопросом об имени копии и кнопка в меню правки.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from aiogram.fsm.context import FSMContext
from aiogram.fsm.storage.base import StorageKey
from aiogram.fsm.storage.memory import MemoryStorage

import api_v1
import config
import exercise_descriptions
import exercise_media
import exercise_muscles
import exercise_photos
import i18n
from fsm import ExerciseManage
from handlers import exercises

pytestmark = pytest.mark.asyncio

BENCH = "Жим штанги лёжа"
USER = 4242


@pytest.fixture(autouse=True)
def photo_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "EXERCISE_PHOTO_DIR", str(tmp_path / "exercise_photos"))


@pytest.fixture
def media_dir(tmp_path, monkeypatch):
    """Кадры и клип жима — во временной папке: тест не зависит от того, что
    уже снято в media/exercises."""
    path = tmp_path / "media"
    path.mkdir()
    slug = exercise_media.EXERCISE_IMAGE_SLUGS[BENCH]
    for name in (exercise_media.frame_name(slug, 1), exercise_media.frame_name(slug, 2), f"{slug}_demo.mp4"):
        (path / name).write_bytes(b"x")
    monkeypatch.setattr(exercise_media, "MEDIA_DIR", str(path))
    monkeypatch.setattr(exercise_media, "THUMBS_DIR", str(path / "thumbs"))
    return path


async def _template(db, name: str = BENCH):
    return next(t for t in await db.list_all_exercise_templates() if t["name"] == name)


async def _group(db, user_id):
    return (await db.list_muscle_groups(user_id))[0]["id"]


def _shows_pictures(ex) -> bool:
    return bool(exercise_media.get_images_for(ex) or exercise_media.get_animation_for(ex)
                or exercise_media.thumb_url_for(ex))


# --- db ---------------------------------------------------------------------


async def test_template_copy_keeps_everything_by_default(fresh_db, user_id, media_dir):
    template = await _template(fresh_db)
    _, copy_id = await fresh_db.copy_template_exercise(user_id, template["id"], "Жим с паузой")
    copy = await fresh_db.get_exercise(copy_id)
    assert not copy["media_hidden"] and copy["is_copy"]
    assert _shows_pictures(copy)
    assert copy["description"]


async def test_template_copy_without_pictures_and_description(fresh_db, user_id, media_dir):
    template = await _template(fresh_db)
    outcome, copy_id = await fresh_db.copy_template_exercise(
        user_id, template["id"], "Жим с паузой", keep_media=False, keep_description=False,
    )
    assert outcome == fresh_db.COPY_OK
    copy = await fresh_db.get_exercise(copy_id)
    assert copy["media_hidden"] == 1
    assert copy["description"] is None
    assert exercise_descriptions.effective_description(copy) is None
    assert exercise_media.get_images_for(copy) == []
    assert exercise_media.get_animation_for(copy) is None
    assert exercise_media.thumb_url_for(copy) is None
    # Идентичность не тронута: картинки есть что вернуть, схема мышц та же.
    assert copy["media_from"] == BENCH and copy["original_name"] is None
    assert exercise_media.has_catalog_media(copy)
    assert exercise_muscles.for_exercise(copy) == exercise_muscles.for_exercise(template)

    await fresh_db.set_exercise_media_hidden(copy_id, False)
    back = await fresh_db.get_exercise(copy_id)
    assert exercise_media.get_images_for(back) == exercise_media.get_images_for(template)
    assert exercise_media.get_animation_for(back) == exercise_media.get_animation_for(template)


async def test_own_copy_without_pictures_drops_photo(fresh_db, user_id, media_dir):
    template = await _template(fresh_db)
    src = await fresh_db.fork_exercise_from_template(user_id, template["id"])
    name = exercise_photos.save(src, b"\x89PNGfake", "png")
    await fresh_db.set_exercise_photo(src, "TG_FILE", name)
    await fresh_db.set_exercise_description(src, "Лопатки сведены")

    _, kept_id = await fresh_db.copy_exercise(user_id, src, "Жим узко")
    kept = await fresh_db.get_exercise(kept_id)
    assert exercise_photos.path_for_exercise(kept) is not None
    assert kept["description"] == "Лопатки сведены"
    assert _shows_pictures(kept) and kept["is_copy"]

    _, bare_id = await fresh_db.copy_exercise(
        user_id, src, "Жим широко", keep_media=False, keep_description=False,
    )
    bare = await fresh_db.get_exercise(bare_id)
    assert bare["custom_photo_path"] is None and bare["custom_photo_file_id"] is None
    assert bare["description"] is None
    assert not _shows_pictures(bare)
    assert bare["media_from"] == BENCH


async def test_copy_inherits_hidden_pictures(fresh_db, user_id, media_dir):
    template = await _template(fresh_db)
    src = await fresh_db.fork_exercise_from_template(user_id, template["id"])
    await fresh_db.set_exercise_media_hidden(src, True)
    _, copy_id = await fresh_db.copy_exercise(user_id, src, "Жим узко")
    assert (await fresh_db.get_exercise(copy_id))["media_hidden"] == 1


async def test_fork_can_hide_catalog_pictures_too(fresh_db, user_id, media_dir):
    """Убрать картинки можно и у самого каталожного упражнения — идентичность
    остаётся, кадры возвращаются той же записью."""
    template = await _template(fresh_db)
    fork = await fresh_db.fork_exercise_from_template(user_id, template["id"])
    await fresh_db.set_exercise_media_hidden(fork, True)
    row = await fresh_db.get_exercise(fork)
    assert row["original_name"] == BENCH
    assert not _shows_pictures(row)
    assert exercise_descriptions.catalog_description(row)


# --- /v1 --------------------------------------------------------------------


async def _linked(fresh_db, lang: str = "ru") -> httpx.AsyncClient:
    await fresh_db.get_or_create_user(telegram_id=USER, username="tester")
    await fresh_db.set_user_lang(USER, lang)
    code = await fresh_db.issue_oauth_link_code(USER, ttl_seconds=600, digits=8)
    client = httpx.AsyncClient(transport=httpx.ASGITransport(app=api_v1.build_app()), base_url="http://test")
    resp = await client.post("/auth/link", json={"code": code})
    assert resp.status_code == 200, resp.text
    client.headers["Authorization"] = f"Bearer {resp.json()['token']}"
    return client


async def test_api_template_copy_without_pictures_then_bring_back(fresh_db, media_dir):
    client = await _linked(fresh_db, "en")
    template = await _template(fresh_db)
    url = f"/exercise-templates/{template['id']}/copy"

    plain = (await client.post(url, json={"name": "Paused bench"})).json()
    assert plain["media_hidden"] is False and plain["has_catalog_media"] is True
    assert plain["thumb"] is not None and plain["has_description"] is True

    resp = await client.post(url, json={"name": "Spoto press", "keep_media": False, "keep_description": False})
    assert resp.status_code == 201, resp.text
    body = resp.json()
    assert body["media_hidden"] is True and body["has_catalog_media"] is True
    assert body["thumb"] is None
    assert body["description"] is None and body["has_description"] is False
    media = (await client.get(f"/exercises/{body['id']}/media")).json()
    assert media["images"] == [] and media["animation"] is None and media["has_media"] is False

    resp = await client.patch(f"/exercises/{body['id']}", json={"media_hidden": False})
    assert resp.status_code == 200, resp.text
    assert resp.json()["media_hidden"] is False and resp.json()["thumb"] is not None
    media = (await client.get(f"/exercises/{body['id']}/media")).json()
    assert media["images"] and media["animation"]

    resp = await client.patch(f"/exercises/{body['id']}", json={"media_hidden": True})
    assert resp.json()["media_hidden"] is True and resp.json()["thumb"] is None


async def test_api_own_copy_flags_and_bad_values(fresh_db, media_dir):
    client = await _linked(fresh_db)
    src = await fresh_db.create_exercise(USER, "Жим лёжа", await _group(fresh_db, USER))
    await fresh_db.set_exercise_description(src, "Лопатки сведены")

    resp = await client.post(f"/exercises/{src}/copy", json={"name": "Жим узко", "keep_description": False})
    assert resp.status_code == 201
    assert resp.json()["description"] is None
    # Своё вне каталога: картинок техники нет — и вернуть нечего.
    assert resp.json()["has_catalog_media"] is False and resp.json()["media_hidden"] is False

    for body in ({"name": "Жим 2", "keep_media": "no"}, {"name": "Жим 3", "keep_description": 1}):
        assert (await client.post(f"/exercises/{src}/copy", json=body)).status_code == 400
    resp = await client.patch(f"/exercises/{src}", json={"media_hidden": "yes", "name": "Другое имя"})
    assert resp.status_code == 400
    # Кривой флаг — 400 до записи: имя из того же тела не поменялось.
    assert (await fresh_db.get_exercise(src))["display_name"] == "Жим лёжа"


# --- «Похоже, это дубль» ------------------------------------------------------


async def test_copy_gets_no_catalog_duplicate_suggestion(fresh_db, monkeypatch):
    """Копия — нарочная вариация: «похоже на … из каталога — объединить?» под
    ней — шум. Своё упражнение с тем же именем кандидата получает."""
    import ai_trainer

    monkeypatch.setattr(ai_trainer, "is_configured", lambda: False)
    client = await _linked(fresh_db, "en")
    gid = await _group(fresh_db, USER)
    src = await fresh_db.create_exercise(USER, "My press", gid)
    _, copy_id = await fresh_db.copy_exercise(USER, src, "barbell bench press")
    resp = await client.get(f"/exercises/{copy_id}/catalog-duplicates")
    assert resp.status_code == 200
    assert resp.json()["candidates"] == []

    await fresh_db.archive_exercise(copy_id)
    await fresh_db.conn().execute("DELETE FROM exercises WHERE id = ?", (copy_id,))
    await fresh_db.conn().commit()
    own = await fresh_db.create_exercise(USER, "barbell bench press", gid)
    candidates = (await client.get(f"/exercises/{own}/catalog-duplicates")).json()["candidates"]
    assert candidates and candidates[0]["original_name"] == BENCH


async def test_template_copy_gets_no_suggestion_of_its_own_template(fresh_db, monkeypatch):
    import ai_trainer

    monkeypatch.setattr(ai_trainer, "is_configured", lambda: False)
    client = await _linked(fresh_db, "ru")
    template = await _template(fresh_db)
    _, copy_id = await fresh_db.copy_template_exercise(USER, template["id"], "лёжа жим штанги узко")
    assert (await client.get(f"/exercises/{copy_id}/catalog-duplicates")).json()["candidates"] == []


# --- бот ----------------------------------------------------------------------


def _callback(user_id: int, data: str):
    message = MagicMock()
    message.chat = SimpleNamespace(id=user_id)
    message.answer = AsyncMock(return_value=SimpleNamespace(message_id=500))
    message.edit_reply_markup = AsyncMock()
    message.delete = AsyncMock()
    callback = MagicMock()
    callback.from_user = SimpleNamespace(id=user_id, language_code=None)
    callback.message = message
    callback.data = data
    callback.answer = AsyncMock()
    return callback


def _message(user_id: int, text: str):
    message = MagicMock()
    message.from_user = SimpleNamespace(id=user_id, language_code=None)
    message.chat = SimpleNamespace(id=user_id)
    message.text = text
    message.reply = AsyncMock()
    message.answer = AsyncMock(return_value=SimpleNamespace(message_id=600))
    message.answer_photo = AsyncMock(return_value=SimpleNamespace(message_id=601, photo=None))

    async def _media_group(*args, **kwargs):
        return [SimpleNamespace(message_id=700), SimpleNamespace(message_id=701)]

    message.answer_media_group = AsyncMock(side_effect=_media_group)
    message.answer_animation = AsyncMock(return_value=SimpleNamespace(message_id=702, animation=None))
    bot = MagicMock()
    bot.delete_message = AsyncMock()
    message.bot = bot
    return message


async def _state(user_id: int) -> FSMContext:
    state = FSMContext(storage=MemoryStorage(), key=StorageKey(bot_id=1, chat_id=user_id, user_id=user_id))
    await state.set_state(ExerciseManage.picking_exercise)
    return state


def _buttons(kb) -> list[tuple[str, str]]:
    return [(b.text, b.callback_data) for row in kb.inline_keyboard for b in row]


async def test_bot_copy_prompt_toggles_pictures_and_description(fresh_db, user_id, media_dir):
    template = await _template(fresh_db)
    src = await fresh_db.fork_exercise_from_template(user_id, template["id"])
    await fresh_db.set_exercise_description(src, "Лопатки сведены")
    state = await _state(user_id)
    cb = _callback(user_id, f"exm:copystart:{src}")
    await exercises.exm_copy_start(cb, state)
    assert _buttons(cb.message.answer.await_args.kwargs["reply_markup"]) == [
        ("🖼 Картинки техники: беру", "exm:copyopt:media"),
        ("📝 Описание: беру", "exm:copyopt:desc"),
        ("✖️ Отмена", f"exm:ex:{src}"),
    ]

    toggle = _callback(user_id, "exm:copyopt:media")
    await exercises.exm_copy_option(toggle, state)
    assert _buttons(toggle.message.edit_reply_markup.await_args.kwargs["reply_markup"])[0] == (
        "🖼 Картинки техники: без них", "exm:copyopt:media",
    )

    await exercises.exm_copy_name_entered(_message(user_id, "Жим узко"), state)
    copy = await fresh_db.find_exercise_by_name(user_id, "Жим узко")
    assert copy["media_hidden"] == 1
    assert copy["description"] == "Лопатки сведены"


async def test_bot_copy_prompt_has_no_toggles_when_nothing_to_carry(fresh_db, user_id):
    src = await fresh_db.create_exercise(user_id, "Своё движение", await _group(fresh_db, user_id))
    state = await _state(user_id)
    cb = _callback(user_id, f"exm:copystart:{src}")
    await exercises.exm_copy_start(cb, state)
    assert _buttons(cb.message.answer.await_args.kwargs["reply_markup"]) == [("✖️ Отмена", f"exm:ex:{src}")]


async def test_bot_edit_menu_hides_and_brings_back_pictures(fresh_db, user_id, media_dir):
    template = await _template(fresh_db)
    _, copy_id = await fresh_db.copy_template_exercise(user_id, template["id"], "Жим с паузой")
    copy = await fresh_db.get_exercise(copy_id)
    kb = exercises._exercise_edit_menu_keyboard(copy)
    assert ("🖼 Картинки техники: показываю", f"exm:media:{copy_id}") in _buttons(kb)

    state = await _state(user_id)
    cb = _callback(user_id, f"exm:media:{copy_id}")
    await exercises.exm_toggle_media(cb, state)
    assert (await fresh_db.get_exercise(copy_id))["media_hidden"] == 1
    assert cb.answer.await_args.args[0] == i18n.t_in("ru", "exercises.media_toast_off")

    cb = _callback(user_id, f"exm:media:{copy_id}")
    await exercises.exm_toggle_media(cb, state)
    assert (await fresh_db.get_exercise(copy_id))["media_hidden"] == 0
    assert cb.answer.await_args.args[0] == i18n.t_in("ru", "exercises.media_toast_on")

    own = await fresh_db.get_exercise(
        await fresh_db.create_exercise(user_id, "Своё движение", await _group(fresh_db, user_id))
    )
    assert not any(c.startswith("exm:media:") for _, c in _buttons(exercises._exercise_edit_menu_keyboard(own)))
