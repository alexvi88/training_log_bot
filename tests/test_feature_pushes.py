"""Пуши про фичи, которыми атлет ещё не пользовался (engagement._send_feature_pushes).

Правила, которые держит этот файл:
- приоритет самый низкий: любой пуш сегодня — и про фичу молчим;
- про опробованную фичу не рассказываем, про каждую — один раз;
- не чаще раза в FEATURE_PUSH_INTERVAL_DAYS, не новичку и не ушедшему;
- фичи только приложения — только банером iOS (и только сборке с плитками),
  в Telegram никогда; голос — только Telegram;
- «Среди атлетов» — только если место правда есть;
- текст — на языке атлета, с формулой бренда, в бюджете банера.
"""

import datetime as dt
import json

import pytest

import ai_trainer
import apns
import config
import engagement
import i18n
import push_ios
import push_texts

USER = 444
TZ = 3
NOW = "2026-10-20T19:05"  # вторник, вечерний слот
TODAY = dt.date(2026, 10, 20)

BRAND = {
    "ru": "ПРИВЕТ АТЛЕТ! ", "en": "HEY ATHLETE! ", "es": "¡HOLA ATLETA! ", "pt": "OLÁ ATLETA! ",
    "pt-PT": "OLÁ ATLETA! ", "de": "HEY ATHLET! ", "fr": "SALUT ATHLÈTE ! ", "tr": "SELAM ATLET! ",
}


def _utc(local: str, tz: int = TZ) -> dt.datetime:
    return dt.datetime.fromisoformat(local) - dt.timedelta(hours=tz)


def _by_id(feature_id: str) -> engagement.Feature:
    return next(f for f in engagement.FEATURES if f.id == feature_id)


# ---------- чистые правила ----------


def test_used_and_promoted_features_are_skipped():
    picked = engagement.pick_features(today=TODAY, promoted={}, used=set(), telegram=True, ios=True, app_build=200)
    assert [f.id for f, _ in picked] == list(push_texts.FEATURE_IDS)

    picked = engagement.pick_features(
        today=TODAY, promoted={"feature_physique_check": "2026-10-01"}, used={"future_you"},
        telegram=True, ios=True, app_build=200,
    )
    assert [f.id for f, _ in picked][:1] == ["video_review"]


def test_app_only_feature_never_goes_to_telegram():
    picked = dict(
        (f.id, ch) for f, ch in engagement.pick_features(
            today=TODAY, promoted={}, used=set(), telegram=True, ios=False, app_build=None,
        )
    )
    for app_only in ("physique_check", "future_you", "standing"):
        assert app_only not in picked
    assert picked["video_review"] == {engagement.CHANNEL_TG}
    assert picked["voice"] == {engagement.CHANNEL_TG}


def test_app_only_feature_needs_a_build_with_the_tile():
    old = engagement.FEATURE_MIN_APP_BUILD - 1
    ids = [f.id for f, _ in engagement.pick_features(
        today=TODAY, promoted={}, used=set(), telegram=False, ios=True, app_build=old,
    )]
    assert ids == ["video_review", "ai_program"]
    ids = [f.id for f, _ in engagement.pick_features(
        today=TODAY, promoted={}, used=set(), telegram=False, ios=True, app_build=None,
    )]
    assert "physique_check" not in ids


def test_voice_never_goes_as_an_ios_banner():
    picked = dict(
        (f.id, ch) for f, ch in engagement.pick_features(
            today=TODAY, promoted={}, used=set(), telegram=True, ios=True, app_build=200,
        )
    )
    assert picked["voice"] == {engagement.CHANNEL_TG}
    assert picked["video_review"] == {engagement.CHANNEL_TG, engagement.CHANNEL_IOS}


def test_disabled_feature_is_skipped():
    ids = [f.id for f, _ in engagement.pick_features(
        today=TODAY, promoted={}, used=set(), telegram=True, ios=False, app_build=None, available={"voice"},
    )]
    assert ids == ["voice"]


def test_same_feature_repeats_only_after_half_a_year():
    repeat = engagement.FEATURE_REPEAT_DAYS
    told = (TODAY - dt.timedelta(days=repeat - 1)).isoformat()
    long_ago = (TODAY - dt.timedelta(days=repeat)).isoformat()

    def ids(promoted):
        return [f.id for f, _ in engagement.pick_features(
            today=TODAY, promoted=promoted, used=set(), telegram=True, ios=False, app_build=None,
            available={"video_review", "ai_program", "voice"},
        )]

    # Рассказал меньше полугода назад — молчу, дальше по очереди.
    assert ids({"feature_video_review": told}) == ["ai_program", "voice"]
    # Полгода прошло — можно снова, но после ещё не рассказанных.
    assert ids({"feature_video_review": long_ago}) == ["ai_program", "voice", "video_review"]
    # Всё рассказано давно — первым тот, про кого рассказывал раньше всех.
    older = (TODAY - dt.timedelta(days=repeat + 30)).isoformat()
    assert ids({"feature_video_review": long_ago, "feature_ai_program": long_ago, "feature_voice": older}) == [
        "voice", "video_review", "ai_program",
    ]


def test_cadence():
    interval = engagement.FEATURE_PUSH_INTERVAL_DAYS
    assert engagement.feature_push_due(TODAY, {})
    recent = (TODAY - dt.timedelta(days=interval - 1)).isoformat()
    old = (TODAY - dt.timedelta(days=interval)).isoformat()
    assert not engagement.feature_push_due(TODAY, {"feature_voice": old, "feature_ai_program": recent})
    assert engagement.feature_push_due(TODAY, {"feature_voice": old})


# ---------- тексты ----------


@pytest.mark.parametrize("lang", i18n.SUPPORTED)
def test_copy_keeps_the_formula_and_fits_the_banner(lang):
    with i18n.use_lang(lang):
        for feature in engagement.FEATURES:
            if engagement.CHANNEL_IOS in feature.channels:
                title, body = push_ios.feature_alert(feature.id)
                assert title == title.upper() and len(title) <= push_ios.TITLE_LIMIT
                assert body.startswith(BRAND[lang]) and len(body) <= push_ios.BODY_LIMIT
            if engagement.CHANNEL_TG in feature.channels:
                assert i18n.t(f"push.feature.{feature.id}").startswith(BRAND[lang])
                cta = i18n.t(feature.tg_cta or f"push.cta.feature.{feature.id}")
                assert cta.startswith("▶ ")
            assert feature.category in push_texts.CATEGORY_LABELS


# ---------- рассылка ----------


class FakeBot:
    def __init__(self):
        self.photos: list[dict] = []

    async def send_photo(self, **kwargs):
        self.photos.append(kwargs)

        class _Photo:
            file_id = "file-1"

        class _Message:
            message_id = 900 + len(self.photos)
            photo = [_Photo()]

        return _Message()


@pytest.fixture(autouse=True)
def _setup(monkeypatch):
    monkeypatch.setattr(config, "ENGAGEMENT_HOUR", 19)
    monkeypatch.setattr(apns, "is_configured", lambda: True)
    monkeypatch.setattr(config, "video_analysis_available", lambda: True)
    monkeypatch.setattr(ai_trainer, "is_configured", lambda: True)
    monkeypatch.setattr(ai_trainer, "is_voice_configured", lambda: True)
    monkeypatch.setattr(engagement, "_push_image_file_id", None)


@pytest.fixture
def banners(monkeypatch):
    calls: list[dict] = []

    async def fake_send_alert(user_id, device_token, title, body, *, category=None, route=None, **_kw):
        calls.append({"user_id": user_id, "title": title, "body": body, "category": category, "route": route})
        return True

    monkeypatch.setattr(apns, "send_alert", fake_send_alert)
    return calls


async def _athlete(db, telegram_id=USER, *, lang="ru", created="2026-10-01 10:00:00", app_build=None,
                   telegram=True, workouts=("2026-10-12", "2026-10-16")):
    await db.get_or_create_user(telegram_id=telegram_id, username=f"u{telegram_id}")
    await db.set_user_lang(telegram_id, lang)
    await db.update_user(telegram_id, tz_offset=TZ, telegram_linked=1 if telegram else 0)
    await db.conn().execute("UPDATE users SET created_at = ? WHERE telegram_id = ?", (created, telegram_id))
    if app_build is not None:
        await db.register_push_token(telegram_id, "ios", f"tok{telegram_id}")
        await db.conn().execute(
            "INSERT INTO analytics_events (user_id, event, props, platform, app_version, created_at) "
            "VALUES (?, 'app_open', NULL, 'ios', ?, ?)",
            (telegram_id, f"1.0.20 ({app_build})", "2026-10-19T10:00:00"),
        )
    await db.conn().commit()
    for day in workouts:
        start = _utc(f"{day}T12:00")
        await db.create_finished_workout(
            telegram_id, start.isoformat(timespec="seconds"), (start + dt.timedelta(hours=1)).isoformat(timespec="seconds"),
        )
    return telegram_id


async def _run(monkeypatch, bot, local: str = NOW):
    monkeypatch.setattr(engagement, "_utc_now", lambda: _utc(local))
    await engagement._send_feature_pushes(bot, config.ENGAGEMENT_HOUR)


async def _categories(db, uid=USER) -> list[str]:
    cur = await db.conn().execute("SELECT category FROM pushes WHERE telegram_id = ? ORDER BY id", (uid,))
    return [r[0] for r in await cur.fetchall()]


async def test_telegram_athlete_gets_the_first_unused_feature(fresh_db, monkeypatch, banners):
    db = fresh_db
    await _athlete(db)
    bot = FakeBot()

    await _run(monkeypatch, bot)

    # Без приложения первые две фичи (только iOS) выпадают — первой идёт видео.
    assert len(bot.photos) == 1 and not banners
    photo = bot.photos[0]
    with i18n.use_lang("ru"):
        assert photo["caption"] == i18n.t("push.feature.video_review")
        button = photo["reply_markup"].inline_keyboard[0][0]
        assert button.text == i18n.t("push.cta.feature.video_review")
    assert button.callback_data == "ai:videohint"
    assert await _categories(db) == ["feature_video_review"]
    cur = await db.conn().execute("SELECT channel, tg_message_id FROM pushes WHERE telegram_id = ?", (USER,))
    assert tuple(await cur.fetchone()) == ("tg", 901)


async def test_used_feature_is_skipped_and_cadence_holds(fresh_db, monkeypatch, banners):
    db = fresh_db
    await _athlete(db)
    await db.increment_ai_video_count(USER)  # видео уже пробовал
    bot = FakeBot()

    await _run(monkeypatch, bot)
    assert await _categories(db) == ["feature_ai_program"]
    assert bot.photos[0]["reply_markup"].inline_keyboard[0][0].callback_data == "ann:buildprog"

    # Через три дня — рано, через шесть — следующая фича (программу не
    # повторяем: с её пуша не прошло полгода).
    await _run(monkeypatch, bot, "2026-10-23T19:05")
    assert await _categories(db) == ["feature_ai_program"]
    await _run(monkeypatch, bot, "2026-10-26T19:05")
    assert await _categories(db) == ["feature_ai_program", "feature_voice"]
    assert bot.photos[-1]["reply_markup"].inline_keyboard[0][0].callback_data == "push:start_workout"


async def test_everything_told_means_silence(fresh_db, monkeypatch, banners):
    db = fresh_db
    await _athlete(db)
    for feature in engagement.FEATURES:
        await db.record_push(USER, feature.category, "x", "2026-09-01")
    bot = FakeBot()
    await _run(monkeypatch, bot)
    assert not bot.photos and not banners


async def test_any_other_push_today_wins(fresh_db, monkeypatch, banners):
    db = fresh_db
    await _athlete(db)
    await db.record_push(USER, push_texts.SKIP_3, "ПРИВЕТ АТЛЕТ!", TODAY.isoformat())
    bot = FakeBot()
    await _run(monkeypatch, bot)
    assert not bot.photos
    assert await _categories(db) == [push_texts.SKIP_3]


async def test_daily_signal_in_the_same_tick_goes_first(fresh_db, monkeypatch, banners):
    """Весь тик: сигнал дня ушёл — про фичу в тот же день молчим."""
    db = fresh_db
    await _athlete(db)
    sent: list[str] = []

    async def build(telegram_id, today):
        return engagement.PushDecision(push_texts.WIN_BACK, "ПРИВЕТ АТЛЕТ! Жду.")

    async def nothing(*_a, **_kw):
        return None

    async def deliver(bot, telegram_id, decision, local_date, **_kw):
        sent.append(decision.category)
        await db.record_push(telegram_id, decision.category, decision.text, local_date.isoformat())

    monkeypatch.setattr(engagement, "build_daily_push", build)
    monkeypatch.setattr(engagement, "_deliver", deliver)
    for tail in ("_send_you_video_pushes", "_send_year_review_pushes", "_send_feedback_pushes",
                 "_maybe_send_admin_funnel_digest"):
        monkeypatch.setattr(engagement, tail, nothing)
    monkeypatch.setattr(engagement, "_utc_now", lambda: _utc(NOW))
    bot = FakeBot()
    await engagement._send_daily_pushes(bot)
    assert sent == [push_texts.WIN_BACK]
    assert await _categories(db) == [push_texts.WIN_BACK]
    assert not bot.photos


async def test_newbie_and_gone_athletes_are_left_alone(fresh_db, monkeypatch, banners):
    db = fresh_db
    await _athlete(db, created="2026-10-16 10:00:00")  # аккаунту четыре дня
    await _athlete(db, 445, workouts=("2026-10-16",))  # одна тренировка
    await _athlete(db, 446, workouts=("2026-09-01", "2026-09-10"))  # давно не был
    bot = FakeBot()
    await _run(monkeypatch, bot)
    assert not bot.photos and not banners


async def test_app_user_gets_the_app_feature_as_a_banner_only(fresh_db, monkeypatch, banners):
    db = fresh_db
    await _athlete(db, lang="en", app_build=engagement.FEATURE_MIN_APP_BUILD)
    bot = FakeBot()

    await _run(monkeypatch, bot)

    assert not bot.photos  # оценка формы живёт в приложении — в Telegram ничего
    assert len(banners) == 1
    banner = banners[0]
    assert banner["category"] == "feature_physique_check"
    assert banner["route"] == {"screen": "feature", "target": "physique_check"}
    assert banner["body"].startswith("HEY ATHLETE! ")
    cur = await db.conn().execute("SELECT category, channel FROM pushes WHERE telegram_id = ?", (USER,))
    assert [tuple(r) for r in await cur.fetchall()] == [("feature_physique_check", None)]


async def test_used_app_feature_moves_to_the_next(fresh_db, monkeypatch, banners):
    db = fresh_db
    await _athlete(db, app_build=engagement.FEATURE_MIN_APP_BUILD)
    await db.conn().execute(
        "INSERT INTO physique_checks (user_id, created_at, pose, data) VALUES (?, ?, 'front', ?)",
        (USER, "2026-10-10T10:00:00", json.dumps({})),
    )
    await db.conn().commit()
    bot = FakeBot()
    await _run(monkeypatch, bot)
    assert [b["category"] for b in banners] == ["feature_future_you"]


async def test_dual_channel_feature_goes_both_ways(fresh_db, monkeypatch, banners):
    db = fresh_db
    await _athlete(db, app_build=engagement.FEATURE_MIN_APP_BUILD - 1)  # старая сборка: плиток нет
    bot = FakeBot()
    await _run(monkeypatch, bot)
    assert [b["category"] for b in banners] == ["feature_video_review"]
    assert banners[0]["route"] == {"screen": "feature", "target": "video_review"}
    assert len(bot.photos) == 1
    cur = await db.conn().execute("SELECT category, channel FROM pushes WHERE telegram_id = ?", (USER,))
    assert [tuple(r) for r in await cur.fetchall()] == [("feature_video_review", "tg")]


async def test_standing_goes_only_with_a_real_place(fresh_db, monkeypatch, banners):
    db = fresh_db
    await _athlete(db, telegram=False, app_build=engagement.FEATURE_MIN_APP_BUILD)
    for feature in ("physique_check", "future_you", "video_review"):
        await db.record_push(USER, _by_id(feature).category, "x", "2026-09-01")
    place = {"value": False}

    async def has_place(_user):
        return place["value"]

    monkeypatch.setattr(engagement, "_has_standing_place", has_place)
    await _run(monkeypatch, FakeBot())
    assert [b["category"] for b in banners] == ["feature_ai_program"]

    place["value"] = True
    await _run(monkeypatch, FakeBot(), "2026-10-26T19:05")
    assert [b["category"] for b in banners] == ["feature_ai_program", "feature_standing"]


async def test_pushes_off_means_no_feature_push(fresh_db, monkeypatch, banners):
    db = fresh_db
    await _athlete(db)
    await db.update_user(USER, pushes_enabled=0)
    bot = FakeBot()
    await _run(monkeypatch, bot)
    assert not bot.photos and not banners


async def test_feature_rows_survive_the_push_prune(fresh_db):
    db = fresh_db
    await db.get_or_create_user(telegram_id=USER, username="u")
    await db.record_push(USER, "feature_voice", "x", "2025-01-01")
    await db.record_push(USER, push_texts.SKIP_3, "x", "2025-01-01")
    await db.conn().execute("UPDATE pushes SET sent_at = '2025-01-01T00:00:00'")
    await db.conn().commit()
    await db.prune_old_pushes(90, keep_categories=push_texts.FEATURE_CATEGORIES)
    assert await _categories(db) == ["feature_voice"]
