"""Забытая тренировка в приложении (workout_autoclose.py): через 90 минут без
подходов — баннер «Закрыть тренировку?» один раз, через 4 часа — тренировка
закрывается сама концом по последнему подходу и попадает в воронку
(`workout_finished` от клиента ios). Бот-only атлета и пустую тренировку не
трогаем."""

from __future__ import annotations

import datetime as dt
import json

import pytest

import apns
import db
import workout_autoclose

NOW = dt.datetime(2026, 11, 5, 15, 0, 0)


async def _workout_with_sets(user_id: int, last_set_minutes_ago: float, sets: int = 3) -> int:
    workout_id, _ = await db.get_or_create_active_workout(user_id)
    exercise_id = await db.create_exercise(user_id, "Жим лёжа", None)
    block_id = await db.create_block(workout_id, "single")
    await db.add_block_exercise(block_id, exercise_id, 0)
    for i in range(sets):
        moment = NOW - dt.timedelta(minutes=last_set_minutes_ago + (sets - 1 - i) * 3)
        await db.add_set(block_id, exercise_id, i, 0, 60, 8, created_at=moment.isoformat(timespec="seconds"))
    # Начало — от первого подхода, а не от часов раннера: ночной прогон CI
    # иначе давал тренировке «раннюю пташку» к ожидаемому «first».
    started = NOW - dt.timedelta(minutes=last_set_minutes_ago + (sets - 1) * 3 + 5)
    await db.conn().execute(
        "UPDATE workouts SET started_at = ? WHERE id = ?", (started.isoformat(timespec="seconds"), workout_id)
    )
    await db.conn().commit()
    return workout_id


class _Sent(list):
    actions: list


@pytest.fixture
def sent(monkeypatch):
    calls = _Sent()
    actions = calls.actions = []

    async def fake_send(user_id, token, title, body, **kw):
        calls.append((user_id, title, body, kw.get("category")))
        actions.append(kw.get("actions"))
        return True

    async def fake_tokens(user_id, platform="ios"):
        return ["tok"]

    monkeypatch.setattr(apns, "is_configured", lambda: True)
    monkeypatch.setattr(apns, "send_alert", fake_send)
    monkeypatch.setattr(db, "get_push_tokens", fake_tokens)
    return calls


async def test_reminds_once_after_idle_then_finishes_after_four_hours(fresh_db, sent):
    user = await db.create_app_only_user(language_code="ru")
    uid = user["telegram_id"]
    workout_id = await _workout_with_sets(uid, last_set_minutes_ago=95)

    assert await workout_autoclose.tick(NOW) == (1, 0)
    assert len(sent) == 1
    _, title, body, category = sent[0]
    assert title == "Закрыть тренировку?"
    assert body == "ПРИВЕТ АТЛЕТ. Жим лёжа — 3 подхода, всё записал. Закончил — жми «Завершить»."
    assert category == workout_autoclose.CATEGORY_REMINDER
    assert sent.actions == [workout_autoclose.ACTIONS_REMINDER]
    # Повтор того же часа — второго баннера нет.
    assert await workout_autoclose.tick(NOW + dt.timedelta(minutes=10)) == (0, 0)
    assert len(sent) == 1
    assert (await db.get_workout(workout_id))["status"] == "active"

    later = NOW + dt.timedelta(hours=4)
    assert await workout_autoclose.tick(later) == (0, 1)
    workout = await db.get_workout(workout_id)
    assert workout["status"] == "finished"
    # Конец — последний подход, а не момент проверки.
    assert workout["finished_at"] == (NOW - dt.timedelta(minutes=95)).isoformat(timespec="seconds")
    assert len(sent) == 1  # закрытие — без баннера

    cur = await db.conn().execute(
        "SELECT event, platform FROM analytics_events WHERE user_id = ? AND event = 'workout_finished'", (uid,)
    )
    assert [tuple(r) for r in await cur.fetchall()] == [("workout_finished", "ios")]
    # Закрыл сервер — у события и у вехи `by=auto`: воронка отделяет их от
    # закрытых руками.
    cur = await db.conn().execute(
        "SELECT event, props FROM analytics_events WHERE user_id = ? "
        "AND event IN ('workout_finished', 'first_workout_finished')",
        (uid,),
    )
    tagged = {event: json.loads(props).get("by") for event, props in await cur.fetchall()}
    assert tagged == {"workout_finished": "auto", "first_workout_finished": "auto"}
    cur = await db.conn().execute("SELECT category, title, body, route FROM inbox WHERE user_id = ?", (uid,))
    rows = await cur.fetchall()
    assert [r["category"] for r in rows] == [workout_autoclose.CATEGORY_AUTO_FINISHED]
    assert rows[0]["title"] == "Закрыл тренировку сам"
    assert "3 подхода" in rows[0]["body"]
    # Тап ведёт в карточку закрытой тренировки, как из «Истории», а не на
    # вкладку «Тренировка», где её уже нет.
    assert json.loads(rows[0]["route"]) == {"screen": "workout_detail", "workout_id": workout_id}


async def test_long_idle_finishes_without_reminder(fresh_db, sent):
    user = await db.create_app_only_user(language_code="en")
    workout_id = await _workout_with_sets(user["telegram_id"], last_set_minutes_ago=6 * 60, sets=1)
    assert await workout_autoclose.tick(NOW) == (0, 1)
    assert sent == []
    assert (await db.get_workout(workout_id))["status"] == "finished"


async def test_fresh_workout_and_bot_only_athlete_untouched(fresh_db, sent, user_id):
    fresh_user = await db.create_app_only_user(language_code="ru")
    fresh = await _workout_with_sets(fresh_user["telegram_id"], last_set_minutes_ago=20)
    # Бот-only атлет (user_id фикстуры — Telegram без приложения).
    bot_workout = await _workout_with_sets(user_id, last_set_minutes_ago=6 * 60)
    assert await workout_autoclose.tick(NOW) == (0, 0)
    assert sent == []
    assert (await db.get_workout(fresh))["status"] == "active"
    assert (await db.get_workout(bot_workout))["status"] == "active"


async def test_empty_workout_is_not_a_candidate(fresh_db, sent):
    user = await db.create_app_only_user(language_code="ru")
    workout_id, _ = await db.get_or_create_active_workout(user["telegram_id"])
    assert await workout_autoclose.tick(NOW + dt.timedelta(hours=10)) == (0, 0)
    assert (await db.get_workout(workout_id))["status"] == "active"


async def test_no_reminder_at_night_when_timezone_is_known(fresh_db, sent):
    # UTC+9: 15:00 UTC — полночь у атлета.
    user = await db.create_app_only_user(language_code="ru", tz_offset=9)
    await _workout_with_sets(user["telegram_id"], last_set_minutes_ago=95)
    assert await workout_autoclose.tick(NOW) == (0, 0)
    assert sent == []


def test_reminder_texts_fit_the_banner_in_every_language():
    import i18n
    import push_ios

    for lang in ("ru", "en", "es", "pt", "pt-PT", "de", "fr", "tr"):
        with i18n.use_lang(lang):
            for n in (1, 2, 5, 21, 128):
                for key in ("finish_reminder", "auto_finished"):
                    assert len(i18n.t(f"push.ios.{key}.title")) <= push_ios.TITLE_LIMIT
                    body = i18n.t(f"push.ios.{key}.body", sets=n)
                    # Напоминание — баннер (лимит баннера), закрытие — только
                    # строка «Уведомлений», ей можно длиннее.
                    limit = push_ios.BODY_LIMIT if key == "finish_reminder" else 160
                    assert len(body) <= limit, (lang, key, body)
                    assert json.dumps(body)


def test_reminder_names_what_was_logged_and_fits_the_banner():
    import i18n
    import push_ios

    with i18n.use_lang("ru"):
        assert workout_autoclose.reminder_body(["Жим штанги лёжа", "Тяга", "Присед"], 9) == (
            "ПРИВЕТ АТЛЕТ. Жим штанги лёжа и ещё 2 — 9 подходов, всё записал. Закончил — жми «Завершить»."
        )
    with i18n.use_lang("en"):
        assert workout_autoclose.reminder_body(["Bench press"], 1).startswith("HEY ATHLETE. Bench press — 1 set,")
    longest = "Жим гантелей на наклонной скамье вверх головой с паузой внизу"
    for lang in ("ru", "en", "es", "pt", "pt-PT", "de", "fr", "tr"):
        with i18n.use_lang(lang):
            for names in ([longest], [longest, "x", "y", "z", "w", "v", "u", "t", "s", "r", "q", "p"]):
                for n in (1, 2, 5, 21, 128):
                    body = workout_autoclose.reminder_body(names, n)
                    assert len(body) <= push_ios.BODY_LIMIT, (lang, body)
                    assert "{" not in body


async def test_workout_exercise_names_in_order_of_first_set(fresh_db):
    user = await db.create_app_only_user(language_code="ru")
    uid = user["telegram_id"]
    workout_id, _ = await db.get_or_create_active_workout(uid)
    for name in ("Тяга", "Жим лёжа"):
        ex = await db.create_exercise(uid, name, None)
        block = await db.create_block(workout_id, "single")
        await db.add_block_exercise(block, ex, 0)
        for i in range(2):
            await db.add_set(block, ex, i, 0, 60, 8)
    await db.create_exercise(uid, "Без подходов", None)
    assert await db.workout_exercise_names(workout_id) == ["Тяга", "Жим лёжа"]


# ---------- итоги при следующем открытии (макеты 10, #o3) ----------

async def _api_client(uid: int):
    import httpx

    import api_v1

    token = await db.issue_api_token(uid)
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=api_v1.build_app()),
        base_url="http://test",
        headers={"Authorization": f"Bearer {token}"},
    )


async def test_auto_finish_marks_workout_and_keeps_its_badges(fresh_db, sent):
    user = await db.create_app_only_user(language_code="ru")
    uid = user["telegram_id"]
    workout_id = await _workout_with_sets(uid, last_set_minutes_ago=6 * 60)
    assert await workout_autoclose.tick(NOW) == (0, 1)
    workout = await db.get_workout(workout_id)
    assert workout["finished_by"] == "auto"
    assert "first" in json.loads(workout["auto_achievements"])


async def test_replayed_finish_shows_coach_line_and_badges(fresh_db, sent):
    user = await db.create_app_only_user(language_code="ru")
    uid = user["telegram_id"]
    workout_id = await _workout_with_sets(uid, last_set_minutes_ago=6 * 60)
    await workout_autoclose.tick(NOW)

    async with await _api_client(uid) as client:
        resp = await client.post(f"/workouts/{workout_id}/finish", json={})
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["replayed"] is True
        text = body["auto_finished"]["text"]
        assert text.startswith("Закрыл за тебя твою первую тренировку.")
        assert "Все 3 подхода на месте" in text
        import timeutil

        end = timeutil.to_user_local(NOW - dt.timedelta(hours=6), await db.get_user(uid))
        assert f"— {end:%H:%M}." in text
        assert [a["code"] for a in body["rewards"]["new_achievements"]] == ["first"]

        # Вторая автозакрытая — уже без «первую».
        second = await _workout_with_sets(uid, last_set_minutes_ago=5 * 60, sets=1)
        await workout_autoclose.tick(NOW)
        text = (await client.post(f"/workouts/{second}/finish", json={})).json()["auto_finished"]["text"]
        assert text.startswith("Закрыл за тебя тренировку.")
        assert "первую" not in text


async def test_manual_finish_has_no_auto_note(fresh_db, sent):
    user = await db.create_app_only_user(language_code="en")
    uid = user["telegram_id"]
    workout_id = await _workout_with_sets(uid, last_set_minutes_ago=10)
    async with await _api_client(uid) as client:
        first = await client.post(f"/workouts/{workout_id}/finish", json={})
        assert first.status_code == 200, first.text
        replay = (await client.post(f"/workouts/{workout_id}/finish", json={})).json()
    assert replay["replayed"] is True
    assert "auto_finished" not in replay
