"""Обложки готовых программ каталога: файлы, `/v1`, сайт и экран бота.

Одна точка — seed_data.PROGRAM_COVER_SLUGS: ключ программы → слаг файла
`media/programs/<слаг>_cover.jpg` (и копия 512 px в `thumbs/`). Новая
программа каталога без обложки валит первый же тест здесь.
"""
import os
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from aiogram.fsm.context import FSMContext
from aiogram.fsm.storage.base import StorageKey
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import CallbackQuery
from PIL import Image

import api_v1
import i18n
import seed_data
import seo_pages
import seo_static
from handlers import routines


def test_every_catalog_program_has_a_cover_file_and_thumb():
    keys = [p["key"] for p in seed_data.WORKOUT_PROGRAMS]
    assert sorted(seed_data.PROGRAM_COVER_SLUGS) == sorted(keys)
    for key in keys:
        full = seed_data.program_cover_file(key)
        small = seed_data.program_cover_file(key, thumb=True)
        assert full and small, key
        with Image.open(full) as img:
            assert img.size == (1024, 1024), key
        with Image.open(small) as img:
            assert img.size == (512, 512), key
        slug = seed_data.PROGRAM_COVER_SLUGS[key]
        for width in (360, 720):
            for fmt in ("avif", "webp"):
                assert seo_static.site_file(f"programs/{slug}-{width}.{fmt}"), (key, width, fmt)


def test_cover_url_format():
    assert seed_data.program_cover_url("ppl") == "/media/programs/ppl_v2_cover.jpg"
    assert seed_data.program_cover_url("glutes3", thumb=True) == "/media/programs/thumbs/glutes_legs_cover.jpg"
    assert seed_data.program_cover_url("no_such_program") is None
    assert seed_data.program_cover_url("no_such_program", thumb=True) is None


@pytest.fixture
def api_client():
    def _make():
        return httpx.AsyncClient(transport=httpx.ASGITransport(app=api_v1.build_app()), base_url="http://test")

    return _make


@pytest.mark.asyncio
async def test_catalog_items_carry_cover_urls_that_are_served(fresh_db, api_client):
    await fresh_db.get_or_create_user(telegram_id=111, username="tester")
    token = await fresh_db.issue_api_token(111)
    async with api_client() as client:
        client.headers["Authorization"] = f"Bearer {token}"
        body = (await client.get("/programs/catalog")).json()
        for item in body:
            assert item["cover"] == seed_data.program_cover_url(item["key"], thumb=True)
            assert item["cover_full"] == seed_data.program_cover_url(item["key"])
        # Раздача — без токена, публично и с годовым кэшем, как кадры упражнений.
        async with api_client() as anon:
            for url in (body[0]["cover"], body[0]["cover_full"]):
                resp = await anon.get(url)
                assert resp.status_code == 200
                assert resp.headers["content-type"] == "image/jpeg"
                assert "public" in resp.headers["cache-control"]
                assert "immutable" in resp.headers["cache-control"]
            assert (await anon.get("/media/programs/nope_cover.jpg")).status_code == 404
            assert (await anon.get("/media/programs/../db.py")).status_code == 404
            assert (await anon.get("/media/programs/%2e%2e/db.py")).status_code == 404


@pytest.mark.parametrize("lang", seo_pages.LANGS)
def test_site_program_page_shows_cover_with_localized_alt(lang):
    page = seo_pages.Page("program", "ppl")
    html = seo_pages._render_program(lang, page, None)
    assert "class=program-hero" in html
    assert "/site/programs/ppl_v2-720.webp" in html and "image/avif" in html
    name = seo_pages._strip_emoji(seed_data.localized_program_name("ppl", lang))
    scene = i18n.t_in(lang, "seo.program.ppl.cover_scene")
    alt = i18n.t_in(lang, "seo.program.cover_alt", scene=scene, name=name)
    assert f'alt="{seo_pages._e(alt)}" width=720 height=720 fetchpriority=high' in html
    # Карточки «ещё программы» — с обложками, лениво.
    assert "cover-card" in html and "loading=lazy" in html
    # Подпись не должна протечь сырым ключом каталога.
    assert "seo.program." not in alt


def test_programs_list_cards_have_covers():
    html = seo_pages._render_programs("en", seo_pages.Page("programs"), None)
    for slug in seed_data.PROGRAM_COVER_SLUGS.values():
        assert f"/site/programs/{slug}-360.webp" in html


def test_og_image_of_program_page_is_drawn_from_its_cover(monkeypatch, tmp_path):
    seen = {}

    def fake_render(title, eyebrow, footer, art=None):
        seen["art"] = art
        return b"png"

    monkeypatch.setattr(seo_static, "OG_CACHE_DIR", str(tmp_path))
    monkeypatch.setattr(seo_static, "render_og", fake_render)
    seo_pages.og_png(seo_pages.Page("program", "strength5x5"), "en")
    assert seen["art"] == seed_data.program_cover_file("strength5x5")
    seo_pages.og_png(seo_pages.Page("programs"), "en")
    assert seen["art"] is None


def test_real_og_render_accepts_the_cover():
    data = seo_static.render_og("Title", "Brand", "example.com", seed_data.program_cover_file("ppl"))
    assert data[:8] == b"\x89PNG\r\n\x1a\n"


def _callback(user_id: int, data: str):
    message = MagicMock()
    message.chat = SimpleNamespace(id=user_id)
    message.text = None
    message.photo = None
    message.answer = AsyncMock(return_value=SimpleNamespace(message_id=1, chat=SimpleNamespace(id=user_id)))
    message.answer_photo = AsyncMock(return_value=SimpleNamespace(message_id=1, chat=SimpleNamespace(id=user_id)))
    message.delete = AsyncMock()
    callback = MagicMock(spec=CallbackQuery)
    callback.from_user = SimpleNamespace(id=user_id, username="tester", language_code=None)
    callback.message = message
    callback.bot = MagicMock()
    callback.data = data
    callback.answer = AsyncMock()
    return callback


@pytest.mark.asyncio
@pytest.mark.parametrize("key", [p["key"] for p in seed_data.WORKOUT_PROGRAMS])
async def test_bot_program_detail_sends_cover_with_full_text(user_id, key):
    callback = _callback(user_id, f"rt:prog:{key}")
    state = FSMContext(storage=MemoryStorage(), key=StorageKey(bot_id=1, chat_id=user_id, user_id=user_id))
    await routines.rt_program_detail(callback, state)
    callback.message.answer_photo.assert_awaited_once()
    call = callback.message.answer_photo.await_args
    assert call.args[0].filename == os.path.basename(seed_data.program_cover_file(key))
    caption = call.kwargs["caption"]
    # Подпись — весь экран без обрезки: состав дней на месте.
    last_exercise = seed_data.PROGRAM_BY_KEY[key]["days"][-1][1][-1][0]
    assert seed_data.localized_exercise_name(last_exercise, "ru") in caption
    callback.message.answer.assert_not_awaited()


@pytest.mark.asyncio
async def test_bot_program_detail_falls_back_to_text_when_caption_would_be_cut(user_id, monkeypatch):
    monkeypatch.setattr(routines.formatting, "CAPTION_LIMIT", 10)
    callback = _callback(user_id, "rt:prog:ppl")
    state = FSMContext(storage=MemoryStorage(), key=StorageKey(bot_id=1, chat_id=user_id, user_id=user_id))
    await routines.rt_program_detail(callback, state)
    callback.message.answer_photo.assert_not_awaited()
    callback.message.answer.assert_awaited()
