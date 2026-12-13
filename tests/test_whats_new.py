"""«Что нового» (`whats_new.py`, `/v1/app/whats-new*`): анонс показывается
один раз на аккаунт, не новичку и не старой сборке, на языке атлета; плашка
«NEW» — 14 дней со старта; слайды тренера — только тренеру; события —
в белом списке."""

from __future__ import annotations

import datetime as dt
import os

import httpx
import pytest

import api_v1
import api_v1_whats_new
import i18n
import product_metrics
import whats_new

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FIRST = whats_new.ANNOUNCEMENTS[-1]
LIVE_DAY = FIRST.starts + dt.timedelta(days=1)


async def _client(fresh_db, lang="en", telegram_id=111, created_at="2026-01-01T00:00:00+00:00", version=None):
    await fresh_db.get_or_create_user(telegram_id=telegram_id, username="tester")
    await fresh_db.set_user_lang(telegram_id, lang)
    await fresh_db.conn().execute("UPDATE users SET created_at = ? WHERE telegram_id = ?", (created_at, telegram_id))
    await fresh_db.conn().commit()
    code = await fresh_db.issue_oauth_link_code(telegram_id, ttl_seconds=600, digits=8)
    client = httpx.AsyncClient(transport=httpx.ASGITransport(app=api_v1.build_app()), base_url="http://test")
    resp = await client.post("/auth/link", json={"code": code})
    client.headers["Authorization"] = f"Bearer {resp.json()['token']}"
    if version:
        client.headers["X-App-Version"] = version
    return client


@pytest.fixture
def live(monkeypatch):
    monkeypatch.setattr(api_v1_whats_new, "_today", lambda: LIVE_DAY)


def test_registry_is_well_formed():
    ids = [a.id for a in whats_new.ANNOUNCEMENTS]
    assert len(ids) == len(set(ids))
    for announcement in whats_new.ANNOUNCEMENTS:
        assert announcement.starts <= announcement.ends
        everyone = [s for s in announcement.slides if s.audience == whats_new.AUDIENCE_ALL]
        assert whats_new.MIN_SLIDES <= len(everyone) <= whats_new.MAX_SLIDES
        assert len(announcement.slides) <= whats_new.MAX_SLIDES
        for slide in announcement.slides:
            assert slide.audience in whats_new.AUDIENCES
            assert slide.cta is None or slide.cta in whats_new.CTA_TARGETS
            # Картинка — готовый файл, который сервер уже раздаёт: обложка
            # гайда или скрин фичи (на каждом языке — свой или английский).
            for lang in i18n.SUPPORTED:
                image = whats_new.resolve_image(slide.image, lang)
                folder = "guides" if image.startswith("/media/guides/") else "whats_new"
                assert image.startswith(("/media/guides/", "/media/whats-new/")), image
                assert os.path.isfile(os.path.join(ROOT, "media", folder, image.rsplit("/", 1)[1])), image
            for lang in i18n.SUPPORTED:
                for part in ("title", "text"):
                    key = whats_new.text_key(announcement, slide, part)
                    assert key in i18n._load_catalog(lang), (lang, key)


def test_first_announcement_is_future_you_and_physique_check():
    assert [s.cta for s in FIRST.slides] == [None, whats_new.CTA_FUTURE_YOU, whats_new.CTA_PHYSIQUE_CHECK]


async def test_announcement_shows_once_in_athlete_language(fresh_db, live):
    client = await _client(fresh_db, lang="ru")
    body = (await client.get("/app/whats-new")).json()
    announcement = body["announcement"]
    assert announcement["id"] == FIRST.id
    assert [s["id"] for s in announcement["slides"]] == ["intro", "future_you", "physique_check"]
    intro, future, physique = announcement["slides"]
    assert intro["title"] == "ПРИВЕТ АТЛЕТ!" and intro["cta"] is None
    assert future["title"] == "Ты через год"
    assert future["cta"] == {"target": "future_you", "label": "Попробовать"}
    assert physique["cta"]["target"] == "physique_check"
    assert future["image"] == "/media/whats-new/future_you.ru.jpg"
    assert physique["image"] == "/media/whats-new/physique_check.ru.jpg"
    assert body["new_features"] == ["future_you", "physique_check"]
    # Картинку отдаёт существующая раздача медиа.
    assert (await client.get("/media/whats-new/future_you.ru.jpg")).status_code == 200
    assert (await client.get("/media/guides/how-to-keep-a-workout-log.jpg")).status_code == 200
    assert (await client.get("/media/whats-new/..%2Fdb.py")).status_code == 404

    assert (await client.post(f"/app/whats-new/{FIRST.id}/seen")).json() == {"ok": True}
    # Повтор — тот же ответ, строка одна.
    assert (await client.post(f"/app/whats-new/{FIRST.id}/seen")).status_code == 200
    again = (await client.get("/app/whats-new")).json()
    assert again["announcement"] is None
    # Плашка «NEW» от «видел» не зависит — её гасит тап по плитке.
    assert again["new_features"] == ["future_you", "physique_check"]


async def test_seen_on_one_device_holds_on_another(fresh_db, live):
    phone = await _client(fresh_db)
    await phone.post(f"/app/whats-new/{FIRST.id}/seen")
    code = await fresh_db.issue_oauth_link_code(111, ttl_seconds=600, digits=8)
    ipad = httpx.AsyncClient(transport=httpx.ASGITransport(app=api_v1.build_app()), base_url="http://test")
    token = (await ipad.post("/auth/link", json={"code": code})).json()["token"]
    ipad.headers["Authorization"] = f"Bearer {token}"
    assert (await ipad.get("/app/whats-new")).json()["announcement"] is None


async def test_english_texts(fresh_db, live):
    client = await _client(fresh_db, lang="en")
    slides = (await client.get("/app/whats-new")).json()["announcement"]["slides"]
    assert slides[0]["title"] == "HEY ATHLETE!"
    assert slides[1]["cta"]["label"] == "Try it"
    assert slides[2]["title"] == "Physique check"


async def test_new_account_waits_a_day(fresh_db, live):
    # В день регистрации — онбординг, сторис нет; плашка на плитке — у всех.
    client = await _client(fresh_db, created_at=LIVE_DAY.isoformat() + "T08:00:00+00:00")
    body = (await client.get("/app/whats-new")).json()
    assert body["announcement"] is None
    assert body["new_features"] == ["future_you", "physique_check"]


async def test_account_after_the_start_gets_it_next_day(fresh_db, live):
    # Завёлся уже после старта анонса — фичи для него такие же новые.
    yesterday = LIVE_DAY - dt.timedelta(days=1)
    assert yesterday >= FIRST.starts
    client = await _client(fresh_db, created_at=yesterday.isoformat() + "T23:30:00+00:00")
    assert (await client.get("/app/whats-new")).json()["announcement"]["id"] == FIRST.id


async def test_outside_the_window_nothing(fresh_db, monkeypatch):
    client = await _client(fresh_db)
    monkeypatch.setattr(api_v1_whats_new, "_today", lambda: FIRST.starts - dt.timedelta(days=1))
    assert (await client.get("/app/whats-new")).json() == {"announcement": None, "new_features": [], "can_preview_whats_new": False}
    monkeypatch.setattr(api_v1_whats_new, "_today", lambda: FIRST.ends + dt.timedelta(days=1))
    assert (await client.get("/app/whats-new")).json() == {"announcement": None, "new_features": [], "can_preview_whats_new": False}


async def test_new_badge_lasts_fourteen_days(fresh_db, monkeypatch):
    client = await _client(fresh_db)
    last = FIRST.starts + dt.timedelta(days=whats_new.NEW_BADGE_DAYS - 1)
    monkeypatch.setattr(api_v1_whats_new, "_today", lambda: last)
    assert (await client.get("/app/whats-new")).json()["new_features"] == ["future_you", "physique_check"]
    monkeypatch.setattr(api_v1_whats_new, "_today", lambda: last + dt.timedelta(days=1))
    body = (await client.get("/app/whats-new")).json()
    assert body["new_features"] == [] and body["announcement"]["id"] == FIRST.id


def test_min_build_and_coach_slides(monkeypatch):
    announcement = whats_new.Announcement(
        id="test_coach", starts=dt.date(2030, 1, 1), ends=dt.date(2030, 2, 1), min_build=200,
        slides=(
            whats_new.Slide("a", "/media/guides/x.jpg"),
            whats_new.Slide("b", "/media/guides/x.jpg", whats_new.CTA_VIDEO_REVIEW),
            whats_new.Slide("c", "/media/guides/x.jpg", whats_new.CTA_FUTURE_YOU),
            whats_new.Slide("d", "/media/guides/x.jpg", whats_new.CTA_COACH_CLIENT_SCORE, whats_new.AUDIENCE_COACH),
        ),
    )
    monkeypatch.setattr(whats_new, "ANNOUNCEMENTS", (announcement,))
    day = dt.date(2030, 1, 2)
    kwargs = {"today": day, "created_at": "2029-01-01T00:00:00+00:00", "seen": set()}
    assert whats_new.pick(**kwargs, build=199, is_coach=False) is None
    assert whats_new.pick(**kwargs, build=None, is_coach=False) is None
    _, slides = whats_new.pick(**kwargs, build=200, is_coach=False)
    assert [s.key for s in slides] == ["a", "b", "c"]
    _, slides = whats_new.pick(**kwargs, build=200, is_coach=True)
    assert [s.key for s in slides] == ["a", "b", "c", "d"]
    assert whats_new.new_features(today=day, build=200, is_coach=False) == ["video_review", "future_you"]
    assert "coach_client_score" in whats_new.new_features(today=day, build=200, is_coach=True)
    assert whats_new.new_features(today=day, build=150, is_coach=True) == []


def test_app_build_from_header():
    assert whats_new.app_build("1.0.15 (192)") == 192
    assert whats_new.app_build("1.0.15") is None
    assert whats_new.app_build(None) is None


async def test_preview_only_for_own_accounts(fresh_db, monkeypatch):
    monkeypatch.setattr(api_v1_whats_new, "_today", lambda: FIRST.starts - dt.timedelta(days=30))
    client = await _client(fresh_db, created_at="2030-01-01T00:00:00+00:00")
    await client.post(f"/app/whats-new/{FIRST.id}/seen")
    body = (await client.get("/app/whats-new?preview=1")).json()
    assert body["announcement"] is None and body["can_preview_whats_new"] is False

    async def own():
        return {111}

    monkeypatch.setattr(api_v1_whats_new.db, "own_account_ids", own)
    body = (await client.get("/app/whats-new?preview=1")).json()
    assert body["announcement"]["id"] == FIRST.id
    assert body["new_features"] == ["future_you", "physique_check"]
    assert body["can_preview_whats_new"] is True
    # Без ?preview=1 свой аккаунт получает обычный ответ, но с флагом кнопки.
    plain = (await client.get("/app/whats-new")).json()
    assert plain["announcement"] is None and plain["can_preview_whats_new"] is True


async def test_unknown_announcement_is_404_with_human_text(fresh_db):
    client = await _client(fresh_db, lang="ru")
    resp = await client.post("/app/whats-new/nope/seen")
    assert resp.status_code == 404
    assert resp.json()["message"] == i18n.t_in("ru", "api.error.not_found")


async def test_seen_flags_leave_with_the_account(fresh_db, live):
    client = await _client(fresh_db)
    await client.post(f"/app/whats-new/{FIRST.id}/seen")
    assert await fresh_db.whats_new_seen_ids(111) == {FIRST.id}
    await fresh_db.wipe_user_account(111)
    assert await fresh_db.whats_new_seen_ids(111) == set()


def test_events_are_whitelisted():
    assert product_metrics.clean_props("whats_new_open", {"id": FIRST.id, "slides": 3, "x": 1}) == {
        "id": FIRST.id, "slides": 3,
    }
    assert product_metrics.clean_props(
        "whats_new_cta", {"id": FIRST.id, "slide": 2, "target": "future_you"},
    ) == {"id": FIRST.id, "slide": 2, "target": "future_you"}
    # Чужой id и незнакомая цель выкидываются.
    assert product_metrics.clean_props("whats_new_cta", {"id": "other", "slide": 1, "target": "rocket"}) == {"slide": 1}
    assert product_metrics.clean_props("whats_new_skip", {"id": FIRST.id, "slide": 1}) == {"id": FIRST.id, "slide": 1}


def test_screen_image_falls_back_to_english():
    """Кадр есть на каждом языке сайта; языку без своего кадра — английский, не русский."""
    assert whats_new.resolve_image("screen:future_you", "de") == "/media/whats-new/future_you.de.jpg"
    assert whats_new.resolve_image("screen:future_you", "xx") == "/media/whats-new/future_you.en.jpg"
    assert whats_new.resolve_image("screen:future_you", "ru") == "/media/whats-new/future_you.ru.jpg"
    assert whats_new.resolve_image("/media/guides/x.jpg", "ru") == "/media/guides/x.jpg"
