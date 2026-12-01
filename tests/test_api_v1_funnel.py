"""Анонимная воронка до входа (`POST /funnel`, api_v1_funnel.py): белый список
шагов, строка на пару (установка, шаг), лимиты частоты и размера тела, без PII."""

from __future__ import annotations

import uuid

import httpx
import pytest

import api_v1
import api_v1_funnel

pytestmark = pytest.mark.asyncio


@pytest.fixture(autouse=True)
def _reset_limits():
    api_v1_funnel.reset_limits()
    yield
    api_v1_funnel.reset_limits()


def _client() -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=api_v1.build_app()), base_url="http://test")


async def _rows(fresh_db):
    cur = await fresh_db.conn().execute("SELECT * FROM funnel_events ORDER BY id")
    return await cur.fetchall()


async def test_step_is_recorded_without_auth_and_only_once_per_install(fresh_db):
    install = str(uuid.uuid4())
    client = _client()
    first = await client.post("/funnel", json={"install_id": install, "step": "onboarding_slide_1", "lang": "en-US"})
    assert first.status_code == 200, first.text
    assert first.json() == {"recorded": True}
    again = await client.post("/funnel", json={"install_id": install.upper(), "step": "onboarding_slide_1"})
    assert again.json() == {"recorded": False}
    rows = await _rows(fresh_db)
    assert len(rows) == 1
    assert rows[0]["install_id"] == install
    assert rows[0]["step"] == "onboarding_slide_1"
    assert rows[0]["lang"] == "en"
    # Без PII: в строке нет ничего, кроме установки, шага, языка и времени.
    assert set(rows[0].keys()) == {"id", "install_id", "step", "lang", "created_at"}


async def test_every_whitelisted_step_is_accepted(fresh_db):
    install = str(uuid.uuid4())
    client = _client()
    for step in sorted(api_v1_funnel.STEPS):
        resp = await client.post("/funnel", json={"install_id": install, "step": step})
        assert resp.status_code == 200, (step, resp.text)
    assert len(await _rows(fresh_db)) == len(api_v1_funnel.STEPS)


@pytest.mark.parametrize(
    "body",
    [
        {"install_id": "not-a-uuid", "step": "signin_ok"},
        {"install_id": 42, "step": "signin_ok"},
        {"step": "signin_ok"},
        {"install_id": "8e7b0c9e-5b2a-4f4e-9d0a-2f1b8b2c3d4e", "step": "drop table"},
        {"install_id": "8e7b0c9e-5b2a-4f4e-9d0a-2f1b8b2c3d4e"},
    ],
)
async def test_bad_body_is_rejected_and_nothing_is_written(fresh_db, body):
    resp = await _client().post("/funnel", json=body)
    assert resp.status_code == 400
    assert await _rows(fresh_db) == []


async def test_oversized_body_is_rejected(fresh_db):
    body = {"install_id": str(uuid.uuid4()), "step": "signin_ok", "pad": "x" * 2000}
    resp = await _client().post("/funnel", json=body)
    assert resp.status_code == 400
    assert await _rows(fresh_db) == []


async def test_per_ip_rate_limit(fresh_db, monkeypatch):
    monkeypatch.setattr(api_v1_funnel, "LIMIT_PER_IP", 3)
    client = _client()
    codes = []
    for _ in range(5):
        resp = await client.post("/funnel", json={"install_id": str(uuid.uuid4()), "step": "signin_shown"})
        codes.append(resp.status_code)
    assert codes == [200, 200, 200, 429, 429]
    # Другой адрес — свой счётчик.
    other = await client.post(
        "/funnel",
        json={"install_id": str(uuid.uuid4()), "step": "signin_shown"},
        headers={"Fly-Client-IP": "203.0.113.9"},
    )
    assert other.status_code == 200
    assert len(await _rows(fresh_db)) == 4


async def test_total_rate_limit_across_addresses(fresh_db, monkeypatch):
    monkeypatch.setattr(api_v1_funnel, "LIMIT_TOTAL", 2)
    client = _client()
    codes = []
    for i in range(3):
        resp = await client.post(
            "/funnel",
            json={"install_id": str(uuid.uuid4()), "step": "signin_shown"},
            headers={"Fly-Client-IP": f"203.0.113.{i}"},
        )
        codes.append(resp.status_code)
    assert codes == [200, 200, 429]


async def test_funnel_events_are_pruned_with_the_activity_log(fresh_db):
    await fresh_db.log_funnel_event(str(uuid.uuid4()), "signin_ok", "ru")
    await fresh_db.conn().execute("UPDATE funnel_events SET created_at = '2000-01-01T00:00:00'")
    await fresh_db.conn().commit()
    await fresh_db.log_funnel_event(str(uuid.uuid4()), "signin_ok", "ru")
    assert await fresh_db.prune_old_funnel_events(30) == 1
    assert len(await _rows(fresh_db)) == 1


async def test_growth_shows_app_funnel_by_step(fresh_db):
    import acquisition

    a, b = str(uuid.uuid4()), str(uuid.uuid4())
    for step in ("onboarding_slide_1", "onboarding_slide_3", "signin_ok"):
        await fresh_db.log_funnel_event(a, step, "en")
    await fresh_db.log_funnel_event(b, "onboarding_slide_1", "ru")
    text = acquisition.format_app_funnel(await fresh_db.app_funnel(30), 30)
    assert "слайд 1 «ПРИВЕТ АТЛЕТ!»: 2 (100%) (en 1, ru 1)" in text
    assert "слайд 3 «Не знаешь, что делать в зале?»: 1 (50%) (en 1)" in text
    assert "вошёл с Apple: 1 (50%) (en 1)" in text
    assert "вошли всего: 1</b> (50%) — с Apple 1, гостем 0" in text
    assert "слайд 2 «Рекорды…»: 0 (0%)" in text
    empty = acquisition.format_app_funnel([], 30)
    assert "не было" in empty


def test_admin_funnel_shows_exactly_the_whitelist():
    # Шаг, принятый ручкой, но забытый в /growth, копился бы невидимо.
    import acquisition

    shown = [step for step, _ in acquisition.APP_FUNNEL_STEPS]
    assert len(shown) == len(set(shown))
    assert set(shown) == api_v1_funnel.STEPS


async def test_lock_screen_and_gender_steps_show_in_onboarding_order(fresh_db):
    import acquisition

    a, b = str(uuid.uuid4()), str(uuid.uuid4())
    for step in ("onboarding_slide_1", "onboarding_slide_5", "onboarding_lock_screen", "onboarding_import", "onboarding_gender",
                 "onboarding_gender_female", "signin_shown"):
        await fresh_db.log_funnel_event(a, step, "ru")
    # iOS 16: экрана блокировки нет, после «Это ТЫ.» сразу «Твой пол».
    for step in ("onboarding_slide_1", "onboarding_slide_5", "onboarding_gender", "onboarding_gender_none"):
        await fresh_db.log_funnel_event(b, step, "en")
    text = acquisition.format_app_funnel(await fresh_db.app_funnel(30), 30)
    lines = text.splitlines()
    # Шаги до входа — каждый своей строкой; срывы и гостевой путь рисуются
    # своим блоком (test_signin_failures_and_guest_path_in_growth).
    onboarding = [title for step, title in acquisition.APP_FUNNEL_STEPS
                  if not step.startswith(("signin_failed", "guest_"))]
    order = [next(i for i, line in enumerate(lines) if line.lstrip().startswith(title.strip()))
             for title in onboarding]
    assert order == sorted(order)
    assert "экран блокировки (только iOS 17+): 1 (50%) (ru 1)" in text
    assert "«Твой пол»: 2 (100%) (en 1, ru 1)" in text
    assert "↳ «Начать», пол: женский: 1 (50%) (ru 1)" in text
    assert "↳ «Начать», пол: не указан: 1 (50%) (en 1)" in text
    assert "↳ «Начать», пол: мужской: 0 (0%)" in text


async def test_old_app_steps_still_accepted(fresh_db):
    # Старые сборки шлют только slide_1..5 и шаги входа — им ничего не меняется.
    install = str(uuid.uuid4())
    client = _client()
    for step in ("onboarding_slide_1", "onboarding_slide_5", "signin_shown"):
        resp = await client.post("/funnel", json={"install_id": install, "step": step})
        assert resp.status_code == 200, resp.text


async def test_new_signin_failure_and_guest_steps_accepted(fresh_db):
    install = str(uuid.uuid4())
    client = _client()
    for step in ("signin_failed_server", "signin_failed_apple_1000", "signin_failed_apple_other",
                 "signin_failed_token", "guest_tapped", "guest_ok", "guest_failed"):
        resp = await client.post("/funnel", json={"install_id": install, "step": step})
        assert resp.status_code == 200, resp.text
        assert resp.json() == {"recorded": True}


async def test_signin_failures_and_guest_path_in_growth(fresh_db):
    import acquisition

    installs = [str(uuid.uuid4()) for _ in range(6)]
    for install in installs:
        await fresh_db.log_funnel_event(install, "onboarding_slide_1", "ru")
    await fresh_db.log_funnel_event(installs[0], "signin_ok", "ru")
    await fresh_db.log_funnel_event(installs[1], "signin_failed", "ru")
    await fresh_db.log_funnel_event(installs[2], "signin_failed_apple_1000", "en")
    await fresh_db.log_funnel_event(installs[3], "signin_failed_server", "ru")
    for install in installs[2:5]:
        await fresh_db.log_funnel_event(install, "guest_tapped", "ru")
    await fresh_db.log_funnel_event(installs[2], "guest_ok", "ru")
    await fresh_db.log_funnel_event(installs[3], "guest_ok", "ru")
    await fresh_db.log_funnel_event(installs[4], "guest_failed", "ru")

    text = acquisition.format_app_funnel(await fresh_db.app_funnel(30), 30)

    assert "вход с Apple сорвался: 3 (50%)" in text
    assert "   ↳ без причины (старые сборки): 1 (17%) (ru 1)" in text
    assert "   ↳ Apple 1000 (нет iCloud или сбой Apple): 1 (17%) (en 1)" in text
    assert "   ↳ сервер не принял вход: 1 (17%) (ru 1)" in text
    assert "   ↳ Apple не отдал токен: 0 (0%)" in text
    assert "без аккаунта: нажали 3 → вошли гостем 2 (67%), сорвалось 1" in text
    assert "вошли всего: 3</b> (50%) — с Apple 1, гостем 2" in text
    # Гостевые шаги не дублируются общим списком.
    assert "вошёл гостем:" not in text


async def test_onboarding_demo_steps_accepted_and_shown(fresh_db):
    # Слайд-пример (iOS 150): подход тапом, «+», развилка зал/напоминание.
    import acquisition

    a = str(uuid.uuid4())
    for step in ("onboarding_slide_1", "onboarding_demo_set", "onboarding_demo_plus",
                 "onboarding_demo_plan", "onboarding_plan_set"):
        assert step in api_v1_funnel.STEPS
        await fresh_db.log_funnel_event(a, step, "ru")
    text = acquisition.format_app_funnel(await fresh_db.app_funnel(30), 30)
    assert "↳ пример: записал подход тапом: 1 (100%) (ru 1)" in text
    assert "↳ «Напомни, когда пойду»: 1 (100%) (ru 1)" in text
    assert "↳ «В зале — поехали»: 0 (0%)" in text
