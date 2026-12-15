"""Разговорные имена в импорте заметок и своих таблиц: «присед», «squat»,
«становая», «deadlift» — без модели сопоставления (не уверена, HARD-стоп,
нет ключа) они раньше тихо заводились новыми упражнениями, и «жим/присед», а
потом «bench/squat» раскалывали историю на четыре упражнения.

Теперь: словарь уверенных имён (seed_data.COLLOQUIAL_CATALOG_ALIASES) ведёт
их в шаблон каталога, а своё упражнение без идентичности («жим», «присед»,
заведённые раньше) спрашивается кандидатом для имени на другом языке
(csv_import._SharedTemplates) — и в боте, и в `/v1/import/*`.
"""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from aiogram.fsm.context import FSMContext
from aiogram.fsm.storage.base import StorageKey
from aiogram.fsm.storage.memory import MemoryStorage
from luna_fakes import as_luna

import ai_trainer
import api_v1
import handlers.csv_import as csv_import
import seed_data
from fsm import ImportFlow, ResolveFlow


@pytest.fixture(autouse=True)
def _clear_model_caches():
    csv_import._MODEL_MATCH_CACHE.clear()
    csv_import._MODEL_GROUP_CACHE.clear()
    yield
    csv_import._MODEL_MATCH_CACHE.clear()
    csv_import._MODEL_GROUP_CACHE.clear()


# ---------- словарь ----------


def test_every_colloquial_alias_points_to_a_catalog_template():
    identities = {name for _group, name in seed_data.EXERCISE_TEMPLATES}
    missing = sorted(t for t in seed_data.COLLOQUIAL_CATALOG_ALIASES.values() if t not in identities)
    assert missing == []


@pytest.mark.parametrize("name, identity", [
    ("Присед", "Присед со штангой"),
    ("  ПРИСЕДАНИЯ ", "Присед со штангой"),
    ("squat", "Присед со штангой"),
    ("Squats", "Присед со штангой"),
    ("становая", "Становая тяга"),
    ("Deadlift", "Становая тяга"),
    ("OHP", "Жим штанги стоя"),
    ("армейский жим", "Жим штанги стоя"),
    ("тяга верх. блока", "Тяга верхнего блока"),
    ("Lat Pulldown", "Тяга верхнего блока"),
    ("хип-траст", "Хип-траст со штангой"),
    ("Hip Thrust", "Хип-траст со штангой"),
])
def test_colloquial_names_resolve(name, identity):
    assert seed_data.colloquial_catalog_identity(name) == identity
    assert seed_data.import_catalog_identity(name) == identity


@pytest.mark.parametrize("name", [
    # Неоднозначное — вопрос человеку, а не угадывание словарём.
    "жим", "тяга", "Жим лёжа", "жим лежа", "bench", "Bench Press", "ягодичный мост",
])
def test_ambiguous_names_stay_out_of_the_dictionary(name):
    assert seed_data.import_catalog_identity(name) is None


def test_hevy_and_lyfta_dictionaries_unchanged():
    assert seed_data.import_catalog_identity("Bench Press (Barbell)") == "Жим штанги лёжа"
    assert seed_data.import_catalog_identity("Squat (Barbell)") == "Присед со штангой"
    # В файле Lyfta голое «Squat» — своё движение ExerciseDB, разговорный словарь молчит.
    assert seed_data.import_catalog_identity("Squat", "lyfta") is None
    assert seed_data.import_catalog_identity("Bench Press", "lyfta") == "Жим штанги лёжа"


# ---------- помощники ----------


async def _client(db, telegram_id: int = 111) -> httpx.AsyncClient:
    await db.get_or_create_user(telegram_id=telegram_id, username="tester")
    await db.set_user_lang(telegram_id, "ru")
    code = await db.issue_oauth_link_code(telegram_id, ttl_seconds=600, digits=8)
    client = httpx.AsyncClient(transport=httpx.ASGITransport(app=api_v1.build_app()), base_url="http://test")
    resp = await client.post("/auth/link", json={"code": code})
    assert resp.status_code == 200, resp.text
    client.headers["Authorization"] = f"Bearer {resp.json()['token']}"
    client.headers["X-AI-Consent-Flow"] = "1"
    return client


def _catalog_model(monkeypatch, mode: str):
    """Модель сопоставления с каталогом: «unsure» — отвечает пусто, «off» —
    выключена (HARD-стоп по деньгам, нет ключа)."""
    monkeypatch.setattr(ai_trainer, "is_configured", lambda: mode != "off")

    async def unsure(user_id, names):
        return {}

    async def no_groups(user_id, names):
        return {}

    monkeypatch.setattr(ai_trainer, "match_exercise_names_to_catalog", unsure)
    monkeypatch.setattr(ai_trainer, "guess_exercise_groups", no_groups)


def _notes_model(monkeypatch, sets):
    """Разбор заметок — подменённая Luna: имена как написаны."""
    answer = SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps({"sets": sets})))], usage=None,
    )

    class Completions:
        async def create(self, **kwargs):
            return answer

    monkeypatch.setattr(
        ai_trainer, "_get_client", lambda: as_luna(SimpleNamespace(chat=SimpleNamespace(completions=Completions()))),
    )
    monkeypatch.setattr(ai_trainer, "is_configured", lambda: True)
    monkeypatch.setattr(ai_trainer, "_log_llm_cost", AsyncMock(return_value=None))


def _sets(date: str, pairs):
    return [
        {"date": date, "exercise": name, "weight": weight, "unit": "unknown", "reps": 5}
        for name, weight in pairs for _ in range(5)
    ]


async def _notes_to_csv(client, monkeypatch, text, sets) -> str:
    _notes_model(monkeypatch, sets)
    resp = await client.post("/import/text/convert", json={"text": text})
    assert resp.status_code == 200, resp.text
    return resp.json()["csv"]


async def _own(db, user_id):
    cur = await db.conn().execute(
        "SELECT id, name, original_name FROM exercises WHERE user_id = ? AND is_template = 0 ORDER BY id",
        (user_id,),
    )
    return [dict(r) for r in await cur.fetchall()]


# ---------- /v1: сценарий из разбора ----------


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["unsure", "off"])
async def test_notes_ru_then_en_do_not_split_history_via_rest(fresh_db, monkeypatch, mode):
    db = fresh_db
    client = await _client(db)
    assert (await client.patch("/settings", json={"ai_consent": True})).status_code == 200

    csv1 = await _notes_to_csv(client, monkeypatch, "01.12 жим 80 5x5, присед 100 5x5",
                               _sets("2026-12-01", [("жим", 80), ("присед", 100)]))
    _catalog_model(monkeypatch, mode)
    preview = (await client.post("/import/csv/preview", json={"csv": csv1})).json()
    by_name = {e["name"]: e for e in preview["exercises"]}
    assert by_name["присед"]["catalog_match"]["name"] == "Присед со штангой"
    resp = await client.post("/import/csv", json={"csv": csv1})
    assert resp.status_code == 200, resp.text
    own = {r["name"]: r for r in await _own(db, 111)}
    assert own["присед"]["original_name"] == "Присед со штангой"
    zhim = own["жим"]["id"]
    squat_owner = own["присед"]["id"]

    csv2 = await _notes_to_csv(client, monkeypatch, "08.12 bench 80 5x5, squat 100 5x5",
                               _sets("2026-12-08", [("bench", 80), ("squat", 100)]))
    _catalog_model(monkeypatch, mode)
    preview = (await client.post("/import/csv/preview", json={"csv": csv2})).json()
    by_name = {e["name"]: e for e in preview["exercises"]}
    assert by_name["squat"]["status"] == "existing" and by_name["squat"]["exercise_id"] == squat_owner
    assert by_name["bench"]["needs_choice"] is True
    (bench,) = [u for u in preview["unrecognized_exercises"] if u["name"] == "bench"]
    assert [c["exercise_id"] for c in bench["candidates"]] == [zhim]

    # Без выбора — 409, ничего не заведено.
    resp = await client.post("/import/csv", json={"csv": csv2})
    assert resp.status_code == 409, resp.text
    assert len(await _own(db, 111)) == 2

    resp = await client.post("/import/csv", json={
        "csv": csv2, "exercise_mapping": [
            # Приложение шлёт выбор по каждому неточному имени — и подсказанное.
            {"name": "bench", "exercise_id": zhim},
            {"name": "squat", "exercise_id": by_name["squat"]["exercise_id"]},
        ],
    })
    assert resp.status_code == 200, resp.text
    assert [r["id"] for r in await _own(db, 111)] == sorted([zhim, squat_owner])
    assert len(await db.list_sets_for_exercise(zhim)) == 10
    assert len(await db.list_sets_for_exercise(squat_owner)) == 10


@pytest.mark.asyncio
async def test_old_own_exercises_without_identity_are_asked_for_english_names(fresh_db, monkeypatch):
    """Своё «присед» и «жим», заведённые до словаря (без идентичности), — кандидаты
    для «squat» и «bench», а не молчаливое «новое как есть»."""
    db = fresh_db
    _catalog_model(monkeypatch, "off")
    client = await _client(db)
    gid = await db.create_muscle_group(111, "Ноги")
    prised = await db.create_exercise(111, "присед", gid)
    zhim = await db.create_exercise(111, "жим", gid)
    other = await db.create_exercise(111, "Турецкий подъём", gid)

    matches = await csv_import.match_exercise_names(111, ["squat", "bench", "deadlift", "становая"])
    assert matches["squat"].needs_choice and matches["squat"].candidates == [prised]
    assert matches["squat"].template_name == "Присед со штангой"
    # «bench» не узнан шаблоном (штанга, гантели, наклонная) — сверка со всеми
    # шаблонами, где он есть; «жим» общих шаблонов имеет больше всех — первым.
    assert matches["bench"].needs_choice and matches["bench"].candidates[0] == zhim
    for name in ("deadlift", "становая"):
        assert matches[name].needs_choice is False and matches[name].template_name == "Становая тяга"
        assert other not in matches[name].candidates

    csv = "date,exercise,weight,reps\n2026-12-08,squat,100,5\n2026-12-08,bench,80,5\n"
    preview = (await client.post("/import/csv/preview", json={"csv": csv})).json()
    asked = {u["name"]: [c["exercise_id"] for c in u["candidates"]] for u in preview["unrecognized_exercises"]}
    assert asked["squat"] == [prised] and asked["bench"][0] == zhim


# ---------- бот: тот же резолвер ----------


async def _state(user_id: int) -> FSMContext:
    return FSMContext(storage=MemoryStorage(), key=StorageKey(bot_id=1, chat_id=user_id, user_id=user_id))


def _message(user_id: int, raw: bytes):
    message = MagicMock()
    message.document = SimpleNamespace(file_name="notes.csv")
    message.from_user = SimpleNamespace(id=user_id, username="tester", language_code=None)
    message.reply = AsyncMock()
    message.answer = AsyncMock()
    message.bot = MagicMock()
    message.bot.download = AsyncMock(return_value=SimpleNamespace(read=lambda: raw))
    return message


def _callback(user_id: int, data: str):
    message = MagicMock()
    message.chat = SimpleNamespace(id=user_id)
    message.message_id = 1
    message.text = "экран"
    message.photo = None
    message.edit_text = AsyncMock(return_value=True)
    message.answer = AsyncMock(return_value=SimpleNamespace(message_id=999, chat=SimpleNamespace(id=user_id)))
    message.answer_photo = AsyncMock(return_value=SimpleNamespace(chat=SimpleNamespace(id=user_id), message_id=1000))
    message.delete = AsyncMock()
    callback = MagicMock()
    callback.from_user = SimpleNamespace(id=user_id, username="tester", language_code=None)
    callback.answer = AsyncMock()
    callback.message = message
    callback.data = data
    callback.bot = MagicMock()
    callback.bot.send_message = AsyncMock()
    return callback


async def _bot_file(user_id: int, raw: str) -> FSMContext:
    state = await _state(user_id)
    await state.update_data(import_origin="settings")
    await csv_import.import_file_received(_message(user_id, raw.encode()), state)
    return state


@pytest.mark.asyncio
async def test_notes_ru_then_en_do_not_split_history_in_the_bot(fresh_db, user_id, monkeypatch):
    db = fresh_db
    _catalog_model(monkeypatch, "off")
    state = await _bot_file(user_id, "date,exercise,weight,reps\n2026-12-01,жим,80,5\n2026-12-01,присед,100,5\n")
    assert await state.get_state() == ImportFlow.confirming
    await csv_import.import_save(_callback(user_id, "imp:save"), state)
    own = {r["name"]: r for r in await _own(db, user_id)}
    # Узнанное в каталоге бот заводит под именем каталога (как приложение с
    # catalog_names), «присед» из файла остаётся привязкой.
    assert set(own) == {"жим", "Присед со штангой"}
    own["присед"] = own["Присед со штангой"]
    assert own["присед"]["original_name"] == "Присед со штангой"

    state = await _bot_file(user_id, "date,exercise,weight,reps\n2026-12-08,bench,80,5\n2026-12-08,squat,100,5\n")
    # «bench» — вопрос человеку (кандидат «жим»), «squat» лёг в «присед»; ничего не заведено.
    assert await state.get_state() == ResolveFlow.picking
    assert len(await _own(db, user_id)) == 2
    matches = await csv_import.match_exercise_names(user_id, ["bench", "squat"])
    assert matches["bench"].candidates[0] == own["жим"]["id"]
    assert matches["squat"].exercise_id == own["присед"]["id"]
