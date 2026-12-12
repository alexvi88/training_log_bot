"""«Ты через год» (`/v1/future*`): анкета, проверка фото, генерация сетки,
отказы без списания квоты, ничего не хранится."""

from __future__ import annotations

import base64
import io
import json
import re
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import openai
import pytest
from PIL import Image

import ai_limits
import ai_trainer
import api_v1
import api_v1_ai
import config
import future_you

PHOTO = "data:image/jpeg;base64," + base64.b64encode(b"\xff\xd8\xff\xe0fake-jpeg").decode()


def _grid_png(width=1024, height=1536) -> bytes:
    """Сетка 2×2 четырёх цветов — по цвету кадра видно, что резка верная."""
    picture = Image.new("RGB", (width, height), "white")
    colors = [(200, 0, 0), (0, 200, 0), (0, 0, 200), (200, 200, 0)]
    for index, color in enumerate(colors):
        row, col = divmod(index, 2)
        picture.paste(color, (col * width // 2 + 4, row * height // 2 + 4, (col + 1) * width // 2 - 4,
                              (row + 1) * height // 2 - 4))
    out = io.BytesIO()
    picture.save(out, format="PNG")
    return out.getvalue()


def _check(**overrides):
    data = {"people": 1, "adult": True, "body_visible": True, "build": "soft"}
    data.update(overrides)
    return data


def _install(monkeypatch, check=None, *, image=None, image_error=None):
    """Подменить модель зрения (проверка фото) и картиночную модель."""
    vision = AsyncMock(return_value=SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps(check or _check())))],
        usage=SimpleNamespace(prompt_tokens=900, completion_tokens=30),
    ))
    backend = ai_trainer.ChatBackend(
        client=SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=vision))),
        model=config.OPENAI_VISION_MODEL, effort="none", quick_effort="none",
    )
    monkeypatch.setattr(ai_trainer, "vision_backend", lambda: backend)
    monkeypatch.setattr(ai_trainer, "is_configured", lambda: True)
    drawn = SimpleNamespace(
        data=[SimpleNamespace(b64_json=base64.b64encode(image or _grid_png()).decode())],
        usage={"input_tokens": 1800, "output_tokens": 1600},
    )
    edit = AsyncMock(return_value=drawn, side_effect=image_error)
    generate = AsyncMock(return_value=drawn, side_effect=image_error)
    images = SimpleNamespace(images=SimpleNamespace(edit=edit, generate=generate))
    monkeypatch.setattr(ai_trainer, "_get_client", lambda: images)
    return SimpleNamespace(vision=vision, edit=edit, generate=generate)


async def _client(fresh_db, lang="en", telegram_id=111):
    await fresh_db.get_or_create_user(telegram_id=telegram_id, username="tester")
    await fresh_db.set_user_lang(telegram_id, lang)
    code = await fresh_db.issue_oauth_link_code(telegram_id, ttl_seconds=600, digits=8)
    client = httpx.AsyncClient(transport=httpx.ASGITransport(app=api_v1.build_app()), base_url="http://test")
    resp = await client.post("/auth/link", json={"code": code})
    client.headers["Authorization"] = f"Bearer {resp.json()['token']}"
    return client


def _photo_body(**overrides):
    body = {
        "mode": "photo", "goal": "recomp", "experience": "new",
        "age": "30_39", "gender": "male", "image_data_url": PHOTO,
    }
    body.update(overrides)
    return body


def _avatar_body(**overrides):
    body = {
        "mode": "avatar", "goal": "muscle", "experience": "lt1",
        "age": "18_29", "gender": "female", "build": "average", "skin": "medium", "hair": "long_dark",
    }
    body.update(overrides)
    return body


async def _events(fresh_db, name):
    cur = await fresh_db.conn().execute("SELECT props FROM analytics_events WHERE event = ? ORDER BY id", (name,))
    return [json.loads(r["props"] or "{}") for r in await cur.fetchall()]


async def _used(fresh_db, telegram_id=111):
    return await fresh_db.get_ai_usage_today(telegram_id, ai_limits.KIND_FUTURE)


# ---------- анкета ----------


async def test_setup_prefills_from_the_diary(fresh_db, monkeypatch):
    client = await _client(fresh_db, lang="ru")
    await fresh_db.set_user_gender(111, "female")
    await fresh_db.add_bodyweight_log(111, 61.5)
    for _ in range(16):
        await fresh_db.conn().execute(
            "INSERT INTO workouts (user_id, status, started_at, finished_at) "
            "VALUES (111, 'finished', datetime('now', '-20 days'), datetime('now', '-20 days'))"
        )
    await fresh_db.conn().execute(
        "INSERT INTO workouts (user_id, status, started_at, finished_at) "
        "VALUES (111, 'finished', datetime('now', '-400 days'), datetime('now', '-400 days'))"
    )
    await fresh_db.conn().commit()
    body = (await client.get("/future/setup")).json()
    assert body["horizons"] == [6, 12, 24]
    assert body["daily_limit"] == config.AI_FUTURE_DAILY_LIMIT
    assert body["left_today"] == config.AI_FUTURE_DAILY_LIMIT
    assert body["prefill"] == {
        "goal": None, "experience": "1to3", "sessions_per_week": 2, "diary_sessions_per_week": 2.0,
        "gender": "female", "age": None, "weight_kg": 61.5,
    }
    goals = body["options"]["goal"]
    assert [g["id"] for g in goals] == ["muscle", "recomp", "fat_loss"]
    assert goals[0]["title"] == "Набрать мышцы" and goals[0]["subtitle"]
    assert body["options"]["age"][-1] == {"id": "under_18", "title": "Младше 18", "subtitle": None}


async def test_setup_of_an_empty_diary_claims_nothing(fresh_db):
    client = await _client(fresh_db)
    prefill = (await client.get("/future/setup")).json()["prefill"]
    assert prefill["experience"] is None
    assert prefill["sessions_per_week"] is None and prefill["diary_sessions_per_week"] is None
    assert prefill["weight_kg"] is None


# ---------- генерация ----------


async def test_photo_mode_draws_four_panels_and_stores_nothing(fresh_db, monkeypatch):
    fakes = _install(monkeypatch)
    client = await _client(fresh_db)
    resp = await client.post("/future", json=_photo_body())
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert [p["months"] for p in body["panels"]] == [0, 6, 12, 24]
    assert [s["months"] for s in body["steps"]] == [0, 6, 12, 24]
    colors = []
    for panel in body["panels"]:
        assert panel["image"].startswith("data:image/jpeg;base64,")
        picture = Image.open(io.BytesIO(base64.b64decode(panel["image"].split(",", 1)[1])))
        assert picture.size[0] < 512 and picture.size[1] < 768
        colors.append(picture.convert("RGB").getpixel((picture.size[0] // 2, picture.size[1] // 2)))
    assert colors[0][0] > 150 and colors[1][1] > 150 and colors[2][2] > 150  # TL, TR, BL по порядку
    assert body["steps"][0] == {"months": 0, "label": "Now", "muscle": None, "fat": None, "line": None}
    assert body["steps"][1]["muscle"].startswith("+") and body["steps"][1]["muscle"].endswith("kg muscle")
    # Телосложение из проверки фото («soft») даёт жир, который есть что сбрасывать.
    assert body["steps"][2]["fat"] and body["steps"][2]["fat"].startswith("−")
    # И процент жира «было → станет» — ради него сушку и смотрят.
    assert re.search(r"\(\d+% → \d+%\)$", body["steps"][2]["fat"]), body["steps"][2]["fat"]
    assert body["note"].startswith("This is what you can get with the right training")
    assert body["left_today"] == config.AI_FUTURE_DAILY_LIMIT - 1
    # Фото ушло модели как файл, а промпт — сеткой и без килограммов.
    kwargs = fakes.edit.await_args.kwargs
    assert kwargs["model"] == config.OPENAI_IMAGE_MODEL
    assert kwargs["image"][1] == base64.b64decode(PHOTO.split(",", 1)[1])
    assert "2x2 grid" in kwargs["prompt"] and " kg" not in kwargs["prompt"]
    # Модель из конфига input_fidelity не принимает (400) — по умолчанию его нет.
    assert "input_fidelity" not in kwargs["extra_body"]
    fakes.generate.assert_not_awaited()
    assert await _used(fresh_db) == 1
    assert await _events(fresh_db, "future_generated") == [{"mode": "photo", "goal": "recomp"}]
    # Цена генерации — в cost_events, по модели картинок.
    cur = await fresh_db.conn().execute("SELECT model, prompt_tokens, completion_tokens FROM cost_events")
    models = {(r["model"], r["prompt_tokens"], r["completion_tokens"]) for r in await cur.fetchall()}
    assert (config.OPENAI_IMAGE_MODEL, 1800, 1600) in models


async def test_avatar_mode_generates_without_a_photo(fresh_db, monkeypatch):
    fakes = _install(monkeypatch)
    client = await _client(fresh_db, lang="ru")
    resp = await client.post("/future", json=_avatar_body())
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert len(body["panels"]) == 4
    assert body["steps"][2]["label"] == "1 год"
    assert body["steps"][3]["label"] == "2 года"
    assert body["steps"][1]["fat"] is None  # цель «мышцы» — жир не трогаем
    assert "мышц" in body["steps"][1]["muscle"]
    # Набор: немного жира приходит вместе с мышцами — той же строкой.
    assert body["steps"][1]["muscle"].endswith("жира")
    fakes.vision.assert_not_awaited()
    fakes.edit.assert_not_awaited()
    prompt = fakes.generate.await_args.kwargs["prompt"]
    assert "woman" in prompt and "long dark hair" in prompt and "bold black outline" in prompt


async def test_lb_athlete_sees_pounds(fresh_db, monkeypatch):
    _install(monkeypatch)
    client = await _client(fresh_db)
    await fresh_db.conn().execute("UPDATE users SET unit = 'lb' WHERE telegram_id = 111")
    await fresh_db.conn().commit()
    body = (await client.post("/future", json=_avatar_body(gender="male"))).json()
    assert "lb muscle" in body["steps"][3]["muscle"]


async def test_fat_loss_shows_fat_and_no_muscle(fresh_db, monkeypatch):
    # Владелец: «почему для сушки пишем число мышц, если надо снижение процента жира».
    fakes = _install(monkeypatch)
    client = await _client(fresh_db, lang="ru")
    body = (await client.post("/future", json=_avatar_body(goal="fat_loss", build="soft", experience="new"))).json()
    for step in body["steps"][1:]:
        assert step["muscle"] is None
        assert re.search(r"\(\d+% → \d+%\)$", step["fat"]), step["fat"]
        assert "мышц" not in step["line"]
    prompt = fakes.generate.await_args.kwargs["prompt"]
    assert "never bigger" in prompt and "fuller" not in prompt


async def test_frequency_is_not_asked_and_old_builds_still_pass(fresh_db, monkeypatch):
    # Прогноз — для правильных тренировок: частоты в нём нет. Сборка 182 ещё
    # шлёт `sessions_per_week` — его молча пропускаем, ответ тот же.
    _install(monkeypatch)
    client = await _client(fresh_db)
    plain = (await client.post("/future", json=_avatar_body())).json()
    old = (await client.post("/future", json=_avatar_body(sessions_per_week=1))).json()
    assert plain["steps"] == old["steps"] and plain["summary"] == old["summary"]
    assert "session" not in plain["summary"] and "session" not in plain["note"]


@pytest.mark.parametrize(
    "check, code",
    [
        (_check(people=0), "future_photo_unfit"),
        (_check(people=2), "future_photo_unfit"),
        (_check(body_visible=False), "future_photo_unfit"),
        (_check(adult=False), "future_minor"),
    ],
)
async def test_unfit_photo_is_refused_before_drawing(fresh_db, monkeypatch, check, code):
    fakes = _install(monkeypatch, check)
    client = await _client(fresh_db)
    resp = await client.post("/future", json=_photo_body())
    assert resp.status_code == 422 and resp.json()["error"] == code
    assert resp.json()["message"] and resp.json()["message"] != resp.json()["detail"]
    fakes.edit.assert_not_awaited()
    assert await _used(fresh_db) == 0
    assert len(await _events(fresh_db, "future_failed")) == 1


async def test_under_18_never_sends_a_photo(fresh_db, monkeypatch):
    fakes = _install(monkeypatch)
    client = await _client(fresh_db)
    resp = await client.post("/future", json=_photo_body(age="under_18"))
    assert resp.status_code == 422 and resp.json()["error"] == "future_minor"
    fakes.vision.assert_not_awaited()
    fakes.edit.assert_not_awaited()
    # Рисунок без фото — можно.
    assert (await client.post("/future", json=_avatar_body(age="under_18"))).status_code == 200


async def test_moderation_refusal_costs_no_quota(fresh_db, monkeypatch):
    request = httpx.Request("POST", "https://api.openai.com/v1/images/edits")
    error = openai.BadRequestError(
        "Your request was rejected by the safety system.",
        response=httpx.Response(400, request=request),
        body={"code": "moderation_blocked"},
    )
    _install(monkeypatch, image_error=error)
    client = await _client(fresh_db)
    resp = await client.post("/future", json=_photo_body())
    assert resp.status_code == 422 and resp.json()["error"] == "future_refused"
    assert await _used(fresh_db) == 0


async def test_broken_image_is_502_and_costs_no_quota(fresh_db, monkeypatch):
    _install(monkeypatch, image=b"not an image")
    client = await _client(fresh_db)
    resp = await client.post("/future", json=_avatar_body())
    assert resp.status_code == 502 and resp.json()["error"] == "generation_failed"
    assert await _used(fresh_db) == 0


async def test_daily_limit_is_429_before_any_model_call(fresh_db, monkeypatch):
    fakes = _install(monkeypatch)
    monkeypatch.setattr(config, "AI_FUTURE_DAILY_LIMIT", 1)
    ai_limits.reset_cache()
    client = await _client(fresh_db)
    await fresh_db.increment_ai_usage(111, ai_limits.KIND_FUTURE)
    resp = await client.post("/future", json=_photo_body())
    assert resp.status_code == 429 and resp.json()["error"] == "future_limit_exceeded"
    assert "1 picture" in resp.json()["message"]
    fakes.vision.assert_not_awaited()
    fakes.edit.assert_not_awaited()
    assert (await client.get("/future/setup")).json()["left_today"] == 0


async def test_admin_has_no_daily_limit(fresh_db, monkeypatch):
    # Лимит 2 в сутки — на атлета; админ рисует сколько надо (решение владельца).
    fakes = _install(monkeypatch)
    monkeypatch.setattr(config, "ADMIN_ID", 111)
    ai_limits.reset_cache()
    client = await _client(fresh_db)
    for _ in range(config.AI_FUTURE_DAILY_LIMIT):
        await fresh_db.increment_ai_usage(111, ai_limits.KIND_FUTURE)
    resp = await client.post("/future", json=_avatar_body())
    assert resp.status_code == 200, resp.text
    assert resp.json()["left_today"] is None
    assert (await client.get("/future/setup")).json()["left_today"] is None
    fakes.generate.assert_awaited_once()


async def test_soft_spend_cap_turns_the_feature_off_first(fresh_db, monkeypatch):
    fakes = _install(monkeypatch)
    client = await _client(fresh_db)

    async def soft():
        return ai_limits.KIND_SPEND_SOFT

    monkeypatch.setattr(ai_limits, "spend_level", soft)
    resp = await client.post("/future", json=_avatar_body())
    assert resp.status_code == 429 and resp.json()["error"] == "future_limit_exceeded"
    fakes.generate.assert_not_awaited()


async def test_form_validation_speaks_coach(fresh_db, monkeypatch):
    fakes = _install(monkeypatch)
    client = await _client(fresh_db)
    for bad in (
        _photo_body(goal="bulk"),
        _avatar_body(build=None),
        _avatar_body(skin="green"),
    ):
        resp = await client.post("/future", json=bad)
        assert resp.status_code == 400, bad
        assert resp.json()["message"].startswith("Couldn’t read the form")
    resp = await client.post("/future", json=_photo_body(image_data_url=None))
    assert resp.status_code == 400 and "Attach a photo" in resp.json()["message"]
    gif = "data:image/gif;base64," + base64.b64encode(b"GIF89a").decode()
    assert (await client.post("/future", json=_photo_body(image_data_url=gif))).status_code == 415
    monkeypatch.setattr(api_v1_ai, "MAX_IMAGE_BYTES", 4)
    assert (await client.post("/future", json=_photo_body())).json()["error"] == "photo_too_big"
    fakes.vision.assert_not_awaited()
    fakes.edit.assert_not_awaited()


async def test_consent_is_required_when_the_app_shows_the_sheet(fresh_db, monkeypatch):
    fakes = _install(monkeypatch)
    client = await _client(fresh_db)
    client.headers[config.AI_CONSENT_CLIENT_HEADER] = "1"
    assert (await client.get("/future/setup")).json()["ai_consent"] is False
    resp = await client.post("/future", json=_avatar_body())
    assert resp.status_code == 403 and resp.json()["error"] == "ai_consent_required"
    fakes.generate.assert_not_awaited()


def test_verdict_rules():
    assert future_you.verdict(_check(build="heavy")) == "heavy"
    assert future_you.verdict(_check(build="weird")) == "average"
    for bad, reason in (
        (None, "unclear"), (_check(people=0), "no_person"), (_check(people=2), "several_people"),
        (_check(adult=False), "minor"), (_check(body_visible=False), "no_body"),
    ):
        with pytest.raises(future_you.FutureUnfit) as info:
            future_you.verdict(bad)
        assert info.value.reason == reason


def test_experience_from_the_first_workout():
    import datetime as dt

    now = dt.datetime(2026, 12, 8, tzinfo=dt.timezone.utc)
    assert future_you.experience_from_first(None, now) is None
    assert future_you.experience_from_first("2026-11-01 10:00:00", now) == "new"
    assert future_you.experience_from_first("2026-03-01 10:00:00", now) == "lt1"
    assert future_you.experience_from_first("2025-01-01T10:00:00+00:00", now) == "1to3"
    assert future_you.experience_from_first("2020-01-01 10:00:00", now) == "3plus"


# ---------- готовые герои и кэш ----------


@pytest.fixture
def heroes(tmp_path, monkeypatch):
    """Два героя во временной папке: кадр «сейчас» и heroes.json."""
    import future_heroes

    folder = tmp_path / "heroes"
    (folder / "thumbs").mkdir(parents=True)
    for hero_id, color in (("m1", (90, 60, 40)), ("f1", (60, 40, 90))):
        out = io.BytesIO()
        Image.new("RGB", (1024, 1536), color).save(out, format="JPEG")
        (folder / f"{hero_id}.jpg").write_bytes(out.getvalue())
        (folder / "thumbs" / f"{hero_id}.jpg").write_bytes(out.getvalue())
    (folder / "heroes.json").write_text(json.dumps([
        {"id": "m1", "gender": "male", "build": "soft", "skin": "light", "age": "30_39"},
        {"id": "f1", "gender": "female", "build": "lean", "muscle": "trained", "age": "18_29"},
        {"id": "x9", "gender": "male", "build": "average"},  # без кадра — пропускается
    ]))
    monkeypatch.setattr(future_heroes, "HEROES_DIR", folder)
    future_heroes.heroes.cache_clear()
    future_heroes.image.cache_clear()
    yield folder
    future_heroes.heroes.cache_clear()
    future_heroes.image.cache_clear()


def _hero_body(**overrides):
    body = {"mode": "hero", "hero_id": "m1", "goal": "muscle", "experience": "new", "age": "18_29", "gender": "male"}
    body.update(overrides)
    return body


async def test_setup_lists_heroes_with_pictures(fresh_db, heroes):
    client = await _client(fresh_db)
    listed = (await client.get("/future/setup")).json()["heroes"]
    assert [h["id"] for h in listed] == ["m1", "f1"]
    # Пути — без /v1, как у остальных медиа: приложение добавляет его само.
    assert listed[0] == {"id": "m1", "gender": "male", "build": "soft", "muscle": None,
                         "thumb": "/media/future/heroes/thumbs/m1.jpg",
                         "image": "/media/future/heroes/m1.jpg"}
    picture = await client.get(listed[0]["thumb"])
    assert picture.status_code == 200 and picture.headers["content-type"] == "image/jpeg"
    assert (await client.get("/media/future/heroes/../heroes.json")).status_code == 404


async def test_no_heroes_yet_means_empty_list(fresh_db, tmp_path, monkeypatch):
    import future_heroes

    monkeypatch.setattr(future_heroes, "HEROES_DIR", tmp_path / "nothing")
    future_heroes.heroes.cache_clear()
    client = await _client(fresh_db)
    assert (await client.get("/future/setup")).json()["heroes"] == []
    future_heroes.heroes.cache_clear()


async def test_hero_is_drawn_once_then_served_from_cache_for_free(fresh_db, heroes, monkeypatch):
    fakes = _install(monkeypatch)
    first = await _client(fresh_db)
    resp = await first.post("/future", json=_hero_body())
    assert resp.status_code == 200, resp.text
    assert resp.json()["left_today"] == config.AI_FUTURE_DAILY_LIMIT - 1
    # Правится кадр героя, а не рисуется с нуля; проверки фото нет.
    assert fakes.edit.await_count == 1 and fakes.generate.await_count == 0
    fakes.vision.assert_not_awaited()
    sent = fakes.edit.await_args.kwargs["image"][1]
    assert sent == (heroes / "m1.jpg").read_bytes()
    # Другой атлет с тем же героем и целью — из кэша: ни вызова, ни квоты,
    # даже когда квота кончилась.
    second = await _client(fresh_db, telegram_id=222)
    for _ in range(config.AI_FUTURE_DAILY_LIMIT):
        await fresh_db.increment_ai_usage(222, ai_limits.KIND_FUTURE)
    again = await second.post("/future", json=_hero_body())
    assert again.status_code == 200, again.text
    assert fakes.edit.await_count == 1
    assert again.json()["panels"] == resp.json()["panels"]
    # Другая цель — другая картинка, снова платная.
    other = await first.post("/future", json=_hero_body(goal="fat_loss"))
    assert other.status_code == 200 and fakes.edit.await_count == 2


async def test_hero_sets_gender_and_build(fresh_db, heroes, monkeypatch):
    _install(monkeypatch)
    client = await _client(fresh_db)
    body = (await client.post("/future", json=_hero_body(hero_id="f1", gender="male", goal="fat_loss"))).json()
    # f1 — худая: сбрасывать почти нечего, у женщины мышц в кг меньше.
    female = (await client.post("/future", json=_hero_body(hero_id="m1", goal="fat_loss"))).json()
    assert body["steps"][3]["fat"] != female["steps"][3]["fat"]


async def test_unknown_hero_is_a_form_error(fresh_db, heroes, monkeypatch):
    _install(monkeypatch)
    client = await _client(fresh_db)
    resp = await client.post("/future", json=_hero_body(hero_id="zz"))
    assert resp.status_code == 400
    assert resp.json()["message"].startswith("Couldn’t read the form")


async def test_hero_is_not_for_minors(fresh_db, heroes, monkeypatch):
    fakes = _install(monkeypatch)
    client = await _client(fresh_db)
    resp = await client.post("/future", json=_hero_body(age="under_18"))
    assert resp.status_code == 422 and resp.json()["error"] == "future_minor"
    assert resp.json()["message"].startswith("Ready-made heroes are 18+")
    fakes.edit.assert_not_awaited()
    listed = (await client.get("/future/setup")).json()["heroes"]
    assert listed[1]["muscle"] == "trained"


async def test_athlete_photo_is_never_cached(fresh_db, monkeypatch, tmp_path):
    fakes = _install(monkeypatch)
    client = await _client(fresh_db)
    for _ in range(2):
        assert (await client.post("/future", json=_photo_body())).status_code == 200
    assert fakes.edit.await_count == 2
    cache = tmp_path / "future_cache"
    assert not cache.exists() or not any(cache.iterdir())


def test_cache_key_follows_prompt_model_and_picture(monkeypatch):
    import future_cache

    base = future_cache.key(prompt="p", image_sha="a")
    assert base == future_cache.key(prompt="p", image_sha="a")
    assert base != future_cache.key(prompt="p2", image_sha="a")
    assert base != future_cache.key(prompt="p", image_sha="b")
    monkeypatch.setattr(config, "OPENAI_IMAGE_MODEL", "another")
    assert base != future_cache.key(prompt="p", image_sha="a")


def test_cache_prune_drops_only_stale(tmp_path):
    import os
    import time

    import future_cache

    future_cache.put("old", b"x")
    future_cache.put("fresh", b"y")
    stale = time.time() - 61 * 86400
    os.utime(tmp_path / "future_cache" / "old.img", (stale, stale))
    assert future_cache.prune(60) == 1
    assert future_cache.get("old") is None and future_cache.get("fresh") == b"y"


async def test_input_fidelity_goes_only_when_configured(monkeypatch):
    import future_you
    monkeypatch.setattr(config, "OPENAI_IMAGE_INPUT_FIDELITY", "")
    assert "input_fidelity" not in future_you._image_extra(edit=True)
    monkeypatch.setattr(config, "OPENAI_IMAGE_INPUT_FIDELITY", "high")
    assert future_you._image_extra(edit=True)["input_fidelity"] == "high"
    assert "input_fidelity" not in future_you._image_extra()


def test_forecast_is_a_range_not_a_promise():
    """«+5–8 кг», а не «+6,1 кг»: точная цифра читалась обещанием."""
    import future_you
    import i18n

    with i18n.use_lang("ru"):
        assert future_you._span(6.1, "kg") == "5–8"
        assert future_you._span(1.6, "kg") == "1–2"
        assert future_you._span(0.9, "kg") == "0,5–1"
        assert future_you._span(0.3, "kg") == "0,3"  # вилки уже нет — одно число
    with i18n.use_lang("en"):
        assert future_you._span(6.1, "lb") == "10–17"
        assert future_you._span(1.5, "lb") == "2.5–4"


# ---------- история ----------


async def test_history_keeps_drawings_on_the_server_and_photos_only_as_numbers(fresh_db, monkeypatch):
    _install(monkeypatch)
    client = await _client(fresh_db, lang="ru")
    drawn = (await client.post("/future", json=_avatar_body())).json()
    photo = (await client.post("/future", json=_photo_body())).json()
    assert drawn["id"] != photo["id"]
    history_dir = Path(config.FUTURE_HISTORY_DIR)
    # Рисунок — сеткой и миниатюрой; от фото на диске не лежит ничего.
    assert (history_dir / f"{drawn['id']}.img").exists()
    assert (history_dir / f"{drawn['id']}_thumb.jpg").exists()
    assert not (history_dir / f"{photo['id']}.img").exists()
    assert not (history_dir / f"{photo['id']}_thumb.jpg").exists()

    items = (await client.get("/future/history")).json()["items"]
    assert [item["id"] for item in items] == [photo["id"], drawn["id"]]  # новые первыми
    by_id = {item["id"]: item for item in items}
    assert by_id[drawn["id"]]["thumb"].startswith("data:image/jpeg;base64,")
    assert by_id[photo["id"]]["thumb"] is None
    assert by_id[drawn["id"]]["label"] == "1 год"
    assert "мышц" in by_id[drawn["id"]]["muscle"]

    full = (await client.get(f"/future/history/{drawn['id']}")).json()
    assert [p["months"] for p in full["panels"]] == [0, 6, 12, 24]
    assert full["steps"] == drawn["steps"] and full["summary"] == drawn["summary"]
    photo_full = (await client.get(f"/future/history/{photo['id']}")).json()
    assert photo_full["panels"] == [] and photo_full["steps"] == photo["steps"]


async def test_history_speaks_the_current_language(fresh_db, monkeypatch):
    _install(monkeypatch)
    client = await _client(fresh_db, lang="ru")
    drawn = (await client.post("/future", json=_avatar_body())).json()
    await fresh_db.set_user_lang(111, "en")
    item = (await client.get("/future/history")).json()["items"][0]
    assert item["label"] == "1 year"
    full = (await client.get(f"/future/history/{drawn['id']}")).json()
    assert full["steps"][2]["label"] == "1 year"


async def test_history_delete_drops_row_and_files_and_is_private(fresh_db, monkeypatch):
    _install(monkeypatch)
    client = await _client(fresh_db, lang="en")
    drawn = (await client.post("/future", json=_avatar_body())).json()
    other = await _client(fresh_db, lang="en", telegram_id=222)
    assert (await other.get(f"/future/history/{drawn['id']}")).status_code == 404
    assert (await other.delete(f"/future/history/{drawn['id']}")).status_code == 404
    assert (await other.get("/future/history")).json()["items"] == []
    resp = await client.delete(f"/future/history/{drawn['id']}")
    assert resp.status_code == 200 and resp.json() == {"ok": True}
    assert not (Path(config.FUTURE_HISTORY_DIR) / f"{drawn['id']}.img").exists()
    missing = await client.get(f"/future/history/{drawn['id']}")
    assert missing.status_code == 404 and missing.json()["message"]


async def test_account_wipe_removes_history_files(fresh_db, monkeypatch):
    _install(monkeypatch)
    client = await _client(fresh_db, lang="en")
    drawn = (await client.post("/future", json=_avatar_body())).json()
    await fresh_db.wipe_user_account(111)
    assert await fresh_db.list_future_generations(111) == []
    assert not (Path(config.FUTURE_HISTORY_DIR) / f"{drawn['id']}.img").exists()
