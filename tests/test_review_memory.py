"""Память просьб об оценке на сервере (`db.review_memory`, поле `review_memory`
в `GET /v1/me`): слайд «Оцени дневник» и системное окно оценки iOS. Собирается
из клиентских событий, чтобы переустановка приложения не стирала «уже оценил»."""

import httpx
import pytest

import api_v1
import db


async def _client_events(token: str, version: str, events: list[dict]) -> None:
    transport = httpx.ASGITransport(app=api_v1.build_app())
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        resp = await client.post(
            "/events",
            headers={"authorization": f"Bearer {token}", "x-app-version": version},
            json={"events": events},
        )
        assert resp.status_code == 200, resp.text


async def _row(user_id, event, props, version, at):
    await db.log_analytics_events([(user_id, event, props, "ios", version, at)])


EMPTY = {
    "rated": False,
    "rate_slide_shown": 0,
    "rate_slide_last_at": None,
    "review_asked": 0,
    "review_last_at": None,
    "review_last_version": None,
}


@pytest.mark.asyncio
async def test_memory_is_built_from_events_per_user(fresh_db):
    await db.get_or_create_user(telegram_id=31, username="a")
    await db.get_or_create_user(telegram_id=32, username="b")
    assert await db.review_memory(31) == EMPTY

    await _row(31, "rating_slide_shown", '{"nth":1}', "1.0.12 (150)", "2026-09-01T10:00:00")
    await _row(31, "rating_slide_shown", '{"nth":1}', "1.0.14 (160)", "2026-11-02T09:30:00")
    await _row(31, "review_prompt_requested", '{"nth":1,"reason":"finish","workouts":1}',
               "1.0.12 (150)", "2026-08-01T08:00:00")
    await _row(31, "review_prompt_requested", '{"nth":1,"reason":"record","workouts":9}',
               "1.0.13 (155)", "2026-11-01T08:00:00")
    # Чужие события и посторонние имена в память не попадают.
    await _row(32, "rating_slide_tap", '{"nth":1}', "1.0.14 (160)", "2026-11-03T08:00:00")
    await _row(31, "app_open", None, "1.0.14 (160)", "2026-11-04T08:00:00")

    memory = await db.review_memory(31)
    # nth после переустановки снова 1 — считаем показы, а не верим счётчику.
    assert memory == {
        "rated": False,
        "rate_slide_shown": 2,
        "rate_slide_last_at": "2026-11-02T09:30:00",
        "review_asked": 2,
        "review_last_at": "2026-11-01T08:00:00",
        "review_last_version": "1.0.13",
    }
    assert (await db.review_memory(32))["rated"] is True
    assert (await db.review_memory(32))["rate_slide_shown"] == 0


@pytest.mark.asyncio
async def test_settings_rate_counts_as_rated_not_as_system_prompt(fresh_db):
    await db.get_or_create_user(telegram_id=33, username="c")
    await _row(33, "review_prompt_requested", '{"nth":0,"reason":"settings"}',
               "1.0.14 (160)", "2026-11-05T08:00:00")
    memory = await db.review_memory(33)
    assert memory["rated"] is True
    assert memory["review_asked"] == 0
    assert memory["review_last_at"] is None
    assert memory["review_last_version"] is None


@pytest.mark.asyncio
async def test_old_build_without_version_header_gives_null_version(fresh_db):
    await db.get_or_create_user(telegram_id=34, username="d")
    await _row(34, "review_prompt_requested", '{"nth":1,"reason":"rank"}', None, "2026-11-05T08:00:00")
    memory = await db.review_memory(34)
    assert memory["review_asked"] == 1
    assert memory["review_last_version"] is None


@pytest.mark.asyncio
async def test_me_carries_review_memory_from_app_events(fresh_db):
    await db.get_or_create_user(telegram_id=35, username="e")
    await db.get_or_create_user(telegram_id=36, username="f")
    token = await db.issue_api_token(35)
    other = await db.issue_api_token(36)
    await _client_events(token, "1.0.14 (160)", [
        {"name": "rating_slide_shown", "props": {"nth": 1}},
        {"name": "rating_slide_tap", "props": {"nth": 1, "text": "что ввёл человек"}},
        {"name": "review_prompt_requested", "props": {"reason": "finish", "workouts": 3, "nth": 1}},
    ])
    transport = httpx.ASGITransport(app=api_v1.build_app())
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        resp = await client.get("/me", headers={"authorization": f"Bearer {token}"})
        assert resp.status_code == 200, resp.text
        memory = resp.json()["review_memory"]
        assert memory["rated"] is True
        assert memory["rate_slide_shown"] == 1
        assert memory["review_asked"] == 1
        assert memory["review_last_version"] == "1.0.14"
        assert memory["rate_slide_last_at"] and memory["review_last_at"]
        # Соседний аккаунт — с нуля: память своя у каждого.
        resp = await client.get("/me", headers={"authorization": f"Bearer {other}"})
        assert resp.json()["review_memory"] == EMPTY
