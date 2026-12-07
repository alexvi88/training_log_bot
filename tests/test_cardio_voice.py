"""Кардио голосом: бот (handlers.workout.log_set_voice) и
`POST /v1/workouts/{id}/sets/voice`. Расшифровка подменена; дальше тот же
разбор, что у строки (voice_parse.transcript_to_cardio_line →
parser.parse_cardio_line). Квота голоса и HARD-стоп — как у силового."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from test_cardio_bot import _callback, _message, _state

import ai_limits
import ai_trainer
import api_v1
import config
import i18n
import parser
import seed_data
import voice_parse
from handlers import workout


@pytest.mark.parametrize(
    ("transcript", "seconds", "meters"),
    [
        ("двадцать пять минут", 1500, None),
        ("25 минут", 1500, None),
        ("пять километров, двадцать восемь минут", 1680, 5000.0),
        ("Пробежал пять с половиной километров за полчаса", 1800, 5500.0),
        ("5,2 километра 28:30", 1710, 5200.0),
        ("час пять минут", 3900, None),
        ("две тысячи метров восемь минут тридцать секунд", 510, 2000.0),
        ("twenty five minutes", 1500, None),
        ("three miles thirty minutes", 1800, 4828.0),
        ("one hour", 3600, None),
        ("сорок минут на велике", 2400, None),
    ],
)
def test_transcript_to_cardio_line(transcript, seconds, meters):
    line = voice_parse.transcript_to_cardio_line(transcript)
    with i18n.use_lang("ru"):
        parsed = parser.parse_cardio_line(line)
    assert (parsed.duration_sec, parsed.distance_m) == (seconds, meters)


@pytest.mark.parametrize("transcript", ["", "бег", "превед медвед"])
def test_transcript_without_numbers_is_none(transcript):
    assert voice_parse.transcript_to_cardio_line(transcript) is None


# ---------- бот ----------


async def _cardio_tracker(db, user_id):
    ex_id = await db.create_exercise(user_id, "Бег", None, measure=seed_data.MEASURE_CARDIO)
    wid = await db.create_workout(user_id)
    state = await _state(user_id, wid)
    await workout._on_exercise_chosen(_callback(user_id), state, ex_id)
    return ex_id, wid, state


def _voice_message(user_id):
    msg = _message(user_id, None)
    msg.voice = SimpleNamespace(file_id="v1", duration=3, file_size=1000)

    async def _download(_voice):
        return SimpleNamespace(name="")

    msg.bot.download = _download
    return msg


@pytest.mark.parametrize(
    ("transcript", "expected"),
    [("пять километров двадцать восемь минут", (1680, 5000)), ("двадцать пять минут", (1500, None))],
)
async def test_bot_logs_cardio_by_voice(fresh_db, user_id, monkeypatch, transcript, expected):
    db = fresh_db
    monkeypatch.setattr(ai_trainer, "is_voice_configured", lambda: True)
    monkeypatch.setattr(ai_trainer, "transcribe_voice", AsyncMock(return_value=transcript))
    ex_id, wid, state = await _cardio_tracker(db, user_id)
    with i18n.use_lang("ru"):
        await workout.log_set_voice(_voice_message(user_id), state)
    sets = await db.list_sets_for_workout_exercise(wid, ex_id)
    assert [(s["weight"], s["reps"], s["duration_sec"], s["distance_m"]) for s in sets] == [(0, 0, *expected)]


async def test_bot_cardio_voice_not_understood(fresh_db, user_id, monkeypatch):
    db = fresh_db
    monkeypatch.setattr(ai_trainer, "is_voice_configured", lambda: True)
    monkeypatch.setattr(ai_trainer, "transcribe_voice", AsyncMock(return_value="превед медвед"))
    ex_id, wid, state = await _cardio_tracker(db, user_id)
    msg = _voice_message(user_id)
    with i18n.use_lang("ru"):
        await workout.log_set_voice(msg, state)
    reply = str(msg.reply.call_args)
    assert "Не понял время" in reply and "превед медвед" in reply
    assert await db.list_sets_for_workout_exercise(wid, ex_id) == []


async def test_bot_cardio_voice_respects_voice_quota(fresh_db, user_id, monkeypatch):
    db = fresh_db
    monkeypatch.setattr(config, "AI_VOICE_DAILY_LIMIT", 1)
    monkeypatch.setattr(ai_trainer, "is_voice_configured", lambda: True)
    transcribe = AsyncMock(return_value="двадцать пять минут")
    monkeypatch.setattr(ai_trainer, "transcribe_voice", transcribe)
    ex_id, wid, state = await _cardio_tracker(db, user_id)
    await db.increment_ai_usage(user_id, ai_limits.KIND_VOICE)
    with i18n.use_lang("ru"):
        await workout.log_set_voice(_voice_message(user_id), state)
    transcribe.assert_not_awaited()
    assert await db.list_sets_for_workout_exercise(wid, ex_id) == []


# ---------- /v1 ----------


async def _client(db, uid, lang="ru"):
    await db.get_or_create_user(telegram_id=uid, username=f"u{uid}")
    await db.set_user_lang(uid, lang)
    code = await db.issue_oauth_link_code(uid, ttl_seconds=600, digits=8)
    client = httpx.AsyncClient(transport=httpx.ASGITransport(app=api_v1.build_app()), base_url="http://test")
    resp = await client.post("/auth/link", json={"code": code})
    client.headers["Authorization"] = f"Bearer {resp.json()['token']}"
    return client


AUDIO = "data:audio/m4a;base64,AAAA"


async def test_v1_cardio_voice_logs_time_and_distance(fresh_db, monkeypatch):
    monkeypatch.setattr(ai_trainer, "is_voice_configured", lambda: True)
    transcribe = AsyncMock(side_effect=["пять километров двадцать восемь минут", "двадцать пять минут"])
    monkeypatch.setattr(ai_trainer, "transcribe_voice", transcribe)
    client = await _client(fresh_db, 721)
    run = (await client.post("/exercises", json={"name": "Бег", "measure": "cardio"})).json()
    wid = (await client.post("/workouts/active", json={})).json()["id"]

    resp = await client.post(
        f"/workouts/{wid}/sets/voice",
        json={"exercise_id": run["id"], "audio_data_url": AUDIO, "idempotency_key": "v-1"},
    )
    assert resp.status_code == 201, resp.text
    body = resp.json()
    assert body["transcript"] == "пять километров двадцать восемь минут"
    assert body["dropped_sets"] == 0 and body["bodyweight_prompt"] is None
    assert [(s["duration_sec"], s["distance_m"], s["weight"], s["reps"]) for s in body["sets"]] == [
        (1680, 5000, 0, 0)
    ]
    # Только время — без дистанции.
    resp = await client.post(
        f"/workouts/{wid}/sets/voice", json={"exercise_id": run["id"], "audio_data_url": AUDIO},
    )
    assert resp.status_code == 201, resp.text
    assert [(s["duration_sec"], s["distance_m"]) for s in resp.json()["sets"]] == [(1500, None)]
    detail = (await client.get(f"/workouts/{wid}")).json()
    assert detail["cardio_sec"] == 1680 + 1500 and detail["cardio_distance_m"] == 5000
    await client.aclose()


@pytest.mark.parametrize(("lang", "start"), [("ru", "Не понял время"), ("en", "Couldn't make out the time")])
async def test_v1_cardio_voice_unparsed_speaks_athlete_language(fresh_db, monkeypatch, lang, start):
    monkeypatch.setattr(ai_trainer, "is_voice_configured", lambda: True)
    monkeypatch.setattr(ai_trainer, "transcribe_voice", AsyncMock(return_value="blah"))
    client = await _client(fresh_db, 722, lang=lang)
    run = (await client.post("/exercises", json={"name": "Run", "measure": "cardio"})).json()
    wid = (await client.post("/workouts/active", json={})).json()["id"]
    resp = await client.post(
        f"/workouts/{wid}/sets/voice", json={"exercise_id": run["id"], "audio_data_url": AUDIO},
    )
    assert resp.status_code == 400
    assert resp.json()["error"] == "unparsed_input"
    assert resp.json()["message"].startswith(start)
    await client.aclose()


async def test_v1_cardio_voice_daily_quota_is_429_before_transcription(fresh_db, monkeypatch):
    monkeypatch.setattr(config, "AI_VOICE_DAILY_LIMIT", 1)
    monkeypatch.setattr(ai_trainer, "is_voice_configured", lambda: True)
    transcribe = AsyncMock(return_value="двадцать пять минут")
    monkeypatch.setattr(ai_trainer, "transcribe_voice", transcribe)
    client = await _client(fresh_db, 723)
    run = (await client.post("/exercises", json={"name": "Бег", "measure": "cardio"})).json()
    wid = (await client.post("/workouts/active", json={})).json()["id"]
    await fresh_db.increment_ai_usage(723, ai_limits.KIND_VOICE)
    resp = await client.post(
        f"/workouts/{wid}/sets/voice", json={"exercise_id": run["id"], "audio_data_url": AUDIO},
    )
    assert resp.status_code == 429
    assert resp.json()["error"] == "voice_limit_exceeded"
    transcribe.assert_not_awaited()
    await client.aclose()
