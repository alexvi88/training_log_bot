"""«Оценка формы» (`/v1/physique*`): оценка фото, история и тренд, сравнение
с прошлой оценкой той же позы, отказы без записи и без списания квоты,
удаление; фото на сервере не хранится."""

from __future__ import annotations

import base64
import json
from types import SimpleNamespace

import httpx
import pytest

import ai_limits
import ai_trainer
import api_v1
import config
import db
import physique_check

PHOTO = "data:image/jpeg;base64," + base64.b64encode(b"\xff\xd8\xff\xe0fake-jpeg").decode()


def _verdict(**overrides):
    data = {
        "people": 1, "adult": True, "body_visible": True,
        "body_fat_low": 18, "body_fat_high": 22,
        "groups": {"shoulders": 3, "chest": 2, "arms": 3, "back": 0, "core": 2, "legs": 0},
        "notes": {"shoulders": "", "chest": "Upper chest lags behind.", "arms": "", "back": "", "core": "", "legs": ""},
        "strengths": ["Solid shoulders", "Good posture"],
        "focus": ["Incline press", "Steady cardio", "More sleep", "One too many"],
        "summary": "You've got a base. I'd push the upper chest next.",
        "changes": "",
    }
    data.update(overrides)
    return data


def _install(monkeypatch, *verdicts):
    """Подменить модель зрения: каждый вызов отдаёт следующий ответ."""
    answers = list(verdicts) or [_verdict()]

    async def create(**kwargs):
        create.calls.append(kwargs)
        data = answers.pop(0) if len(answers) > 1 else answers[0]
        content = data if isinstance(data, str) else json.dumps(data)
        return SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content=content))],
            usage=SimpleNamespace(prompt_tokens=1200, completion_tokens=300),
        )

    create.calls = []
    backend = ai_trainer.ChatBackend(
        client=SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create))),
        model=config.OPENAI_VISION_MODEL, effort="none", quick_effort="none",
    )
    monkeypatch.setattr(ai_trainer, "vision_backend", lambda: backend)
    monkeypatch.setattr(ai_trainer, "is_configured", lambda: True)
    return create


async def _client(fresh_db, lang="en", telegram_id=111):
    await fresh_db.get_or_create_user(telegram_id=telegram_id, username="tester")
    await fresh_db.set_user_lang(telegram_id, lang)
    code = await fresh_db.issue_oauth_link_code(telegram_id, ttl_seconds=600, digits=8)
    client = httpx.AsyncClient(transport=httpx.ASGITransport(app=api_v1.build_app()), base_url="http://test")
    resp = await client.post("/auth/link", json={"code": code})
    client.headers["Authorization"] = f"Bearer {resp.json()['token']}"
    return client


async def _used(fresh_db, telegram_id=111):
    return await fresh_db.get_ai_usage_today(telegram_id, ai_limits.KIND_PHYSIQUE)


async def test_empty_overview_has_poses_and_quota(fresh_db, monkeypatch):
    client = await _client(fresh_db, lang="ru")
    body = (await client.get("/physique")).json()
    assert body["checks"] == [] and body["trend"] == []
    assert body["left_today"] == body["daily_limit"] == 2
    assert [p["id"] for p in body["poses"]] == ["front", "side", "back"]
    assert body["poses"][0]["title"] == "Спереди" and body["poses"][0]["hint"]


async def test_check_is_saved_without_the_photo(fresh_db, monkeypatch):
    create = _install(monkeypatch)
    client = await _client(fresh_db)
    resp = await client.post("/physique", json={"pose": "front", "image_data_url": PHOTO})
    assert resp.status_code == 200, resp.text
    check = resp.json()
    assert check["pose"] == "front" and check["pose_title"] == "Front"
    assert (check["body_fat_low"], check["body_fat_high"]) == (18, 22)
    # Невидимые группы (0) выпадают, порядок — как в GROUPS, заметка — где есть.
    assert [g["id"] for g in check["groups"]] == ["shoulders", "chest", "arms", "core"]
    assert check["groups"][1] == {"id": "chest", "title": "Chest", "score": 2, "note": "Upper chest lags behind."}
    assert check["groups"][0]["note"] is None
    assert check["muscle"] == 2.5
    assert len(check["focus"]) == 3
    assert check["changes"] is None and check["previous_id"] is None
    assert check["left_today"] == 1
    assert await _used(fresh_db) == 1
    # Фото ушло в модель, но в базе его нет — только оценка.
    sent = create.calls[0]["messages"][1]["content"]
    assert sent[1]["image_url"]["url"] == PHOTO
    cur = await fresh_db.conn().execute("SELECT data FROM physique_checks")
    stored = (await cur.fetchone())["data"]
    assert "base64" not in stored and "fake-jpeg" not in stored
    cur = await fresh_db.conn().execute("SELECT prompt_tokens, user_id FROM cost_events")
    cost = await cur.fetchone()
    assert cost["prompt_tokens"] == 1200 and cost["user_id"] == 111


async def test_second_check_of_the_same_pose_compares_with_the_first(fresh_db, monkeypatch):
    create = _install(
        monkeypatch,
        _verdict(),
        _verdict(body_fat_low=16, body_fat_high=20, changes="Waist is tighter, shoulders look fuller."),
        _verdict(changes="Should be dropped: no previous side photo."),
    )
    client = await _client(fresh_db)
    first = (await client.post("/physique", json={"pose": "front", "image_data_url": PHOTO})).json()
    await _age_checks(days=10)
    second = (await client.post("/physique", json={"pose": "front", "image_data_url": PHOTO})).json()
    assert second["previous_id"] == first["id"]
    assert second["changes"] == "Waist is tighter, shoulders look fuller."
    # Прошлая оценка той же позы уехала в запрос модели.
    intro = create.calls[1]["messages"][1]["content"][0]["text"]
    assert "Previous assessment of the same pose" in intro and "18-22%" in intro
    monkeypatch.setattr(config, "ADMIN_ID", 111)  # третья — сверх лимита 2
    ai_limits.reset_cache()
    side = (await client.post("/physique", json={"pose": "side", "image_data_url": PHOTO})).json()
    assert side["previous_id"] is None and side["changes"] is None
    overview = (await client.get("/physique")).json()
    assert [c["id"] for c in overview["checks"]] == [side["id"], second["id"], first["id"]]
    assert [t["check_id"] for t in overview["trend"]] == [first["id"], second["id"], side["id"]]
    assert overview["trend"][1] == {
        "check_id": second["id"], "created_at": second["created_at"],
        "body_fat_low": 16, "body_fat_high": 20, "muscle": 2.5,
    }
    assert overview["left_today"] is None


async def _age_checks(*, days: int) -> None:
    """Сдвинуть все оценки в прошлое — сравнивать можно только с давней."""
    import datetime as dt

    then = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=days)).isoformat()
    await db.conn().execute("UPDATE physique_checks SET created_at = ?", (then,))
    await db.conn().commit()


async def test_fresh_check_of_the_same_pose_is_not_compared(fresh_db, monkeypatch):
    """Переснял ту же позу через минуту — это не «прошлый раз»: без
    сравнения, и прошлая оценка не уходит модели (владелец: тренер говорил
    о прогрессе после первой же засылки)."""
    create = _install(monkeypatch, _verdict(), _verdict(changes="Nothing changed since then."))
    client = await _client(fresh_db)
    await client.post("/physique", json={"pose": "front", "image_data_url": PHOTO})
    again = (await client.post("/physique", json={"pose": "front", "image_data_url": PHOTO})).json()
    assert again["previous_id"] is None and again["changes"] is None
    intro = create.calls[1]["messages"][1]["content"][0]["text"]
    assert "No previous assessment" in intro


def test_muscle_scale_is_anchored_to_regular_people():
    """Шкала мышц — против обычных людей: видимый пресс и плечи — не меньше 3."""
    prompt = physique_check.SYSTEM_PROMPT
    assert "at least a 3" in prompt and "choose the higher one" in prompt
    assert "most people who train a year or two sit at 2-3" not in prompt


@pytest.mark.parametrize("overrides, status, error", [
    ({"people": 0}, 422, "physique_photo_unfit"),
    ({"people": 2}, 422, "physique_photo_unfit"),
    ({"body_visible": False}, 422, "physique_photo_unfit"),
    ({"adult": False}, 422, "physique_minor"),
    ({"groups": {g: 0 for g in physique_check.GROUPS}}, 502, "assessment_failed"),
    ({"summary": " "}, 502, "assessment_failed"),
])
async def test_unfit_photo_or_empty_answer_saves_nothing(fresh_db, monkeypatch, overrides, status, error):
    _install(monkeypatch, _verdict(**overrides))
    client = await _client(fresh_db, lang="ru")
    resp = await client.post("/physique", json={"pose": "back", "image_data_url": PHOTO})
    assert resp.status_code == status and resp.json()["error"] == error
    assert resp.json()["message"] and not any("a" <= ch <= "z" for ch in resp.json()["message"].lower())
    assert await _used(fresh_db) == 0
    assert (await client.get("/physique")).json()["checks"] == []


async def test_unparsable_answer_is_502(fresh_db, monkeypatch):
    _install(monkeypatch, "not json at all")
    client = await _client(fresh_db)
    resp = await client.post("/physique", json={"pose": "front", "image_data_url": PHOTO})
    assert resp.status_code == 502 and await _used(fresh_db) == 0


async def test_daily_limit_is_429_before_the_model(fresh_db, monkeypatch):
    create = _install(monkeypatch)
    client = await _client(fresh_db)
    for _ in range(config.AI_PHYSIQUE_DAILY_LIMIT):
        await fresh_db.increment_ai_usage(111, ai_limits.KIND_PHYSIQUE)
    resp = await client.post("/physique", json={"pose": "front", "image_data_url": PHOTO})
    assert resp.status_code == 429 and resp.json()["error"] == "physique_limit_exceeded"
    assert "2 times" in resp.json()["message"]
    assert create.calls == []
    assert (await client.get("/physique")).json()["left_today"] == 0


async def test_soft_spend_cap_does_not_stop_it(fresh_db, monkeypatch):
    _install(monkeypatch)
    client = await _client(fresh_db)

    async def soft():
        return ai_limits.KIND_SPEND_SOFT

    monkeypatch.setattr(ai_limits, "spend_level", soft)
    resp = await client.post("/physique", json={"pose": "front", "image_data_url": PHOTO})
    assert resp.status_code == 200, resp.text


@pytest.mark.parametrize("body, key", [
    ({"pose": "top", "image_data_url": PHOTO}, "physique.error.pose"),
    ({"pose": "front"}, "physique.error.photo_required"),
])
async def test_bad_body_speaks_coach(fresh_db, monkeypatch, body, key):
    create = _install(monkeypatch)
    client = await _client(fresh_db, lang="ru")
    resp = await client.post("/physique", json=body)
    assert resp.status_code == 400
    import i18n
    assert resp.json()["message"] == i18n.t_in("ru", key)
    assert create.calls == []


async def test_consent_is_required(fresh_db, monkeypatch):
    create = _install(monkeypatch)
    client = await _client(fresh_db)
    client.headers[config.AI_CONSENT_CLIENT_HEADER] = "1"
    assert (await client.get("/physique")).json()["ai_consent"] is False
    resp = await client.post("/physique", json={"pose": "front", "image_data_url": PHOTO})
    assert resp.status_code == 403 and resp.json()["error"] == "ai_consent_required"
    assert create.calls == []


async def test_delete_own_check_and_dangling_previous(fresh_db, monkeypatch):
    _install(monkeypatch, _verdict(), _verdict(changes="Leaner."))
    client = await _client(fresh_db)
    first = (await client.post("/physique", json={"pose": "front", "image_data_url": PHOTO})).json()
    second = (await client.post("/physique", json={"pose": "front", "image_data_url": PHOTO})).json()
    other = await _client(fresh_db, telegram_id=222)
    assert (await other.delete(f"/physique/{first['id']}")).status_code == 404
    assert (await client.delete(f"/physique/{first['id']}")).json() == {"ok": True}
    assert (await client.delete(f"/physique/{first['id']}")).status_code == 404
    checks = (await client.get("/physique")).json()["checks"]
    assert [c["id"] for c in checks] == [second["id"]]
    assert checks[0]["previous_id"] is None  # прошлой больше нет — ссылки тоже


async def test_checks_leave_with_the_account(fresh_db, monkeypatch):
    _install(monkeypatch)
    client = await _client(fresh_db)
    await client.post("/physique", json={"pose": "front", "image_data_url": PHOTO})
    await fresh_db.wipe_user_account(111)
    cur = await fresh_db.conn().execute("SELECT COUNT(*) FROM physique_checks")
    assert (await cur.fetchone())[0] == 0


def test_normalize_clamps_numbers():
    data = physique_check.normalize(_verdict(body_fat_low=80, body_fat_high=1), has_previous=False)
    assert (data["body_fat_low"], data["body_fat_high"]) == (3, 50)
    data = physique_check.normalize(_verdict(body_fat_low=15, body_fat_high=15), has_previous=False)
    assert (data["body_fat_low"], data["body_fat_high"]) == (15, 18)
    data = physique_check.normalize(_verdict(groups={"arms": 7, "legs": 4}), has_previous=True)
    assert data["groups"] == {"legs": 4} and data["changes"] is None
