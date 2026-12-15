"""Бот: импорт сводит английские имена Hevy с каталогом на языке атлета.

Раньше бот заводил узнанное в каталоге под именем из файла: атлет с русским
языком получал «Bench Press (Barbell)», и в выборе упражнения рядом стояли
«Bench Press (Barbell)» и «📋 Жим штанги лёжа». Приложение этого избегает
тумблером «Перевести названия» (catalog_names у /v1/import/csv, по умолчанию
включён) — бот теперь делает так же тем же путём (name_by_catalog →
materialize_decisions): новое из каталога — под именем шаблона на языке
атлета, имя из файла — привязкой, нераспознанное — как в файле. Кнопка
«Оставить имена из файла» на подтверждении возвращает прежнее поведение.
"""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

from aiogram.fsm.context import FSMContext
from aiogram.fsm.storage.base import StorageKey
from aiogram.fsm.storage.memory import MemoryStorage

import ai_trainer
import db
import i18n
import seed_data
from fsm import ImportFlow
from handlers import csv_import

HEVY = (
    "title,start_time,end_time,description,exercise_title,superset_id,"
    "exercise_notes,set_index,set_type,weight_kg,reps,distance_km,duration_seconds,rpe\n"
    '"Push","7 Aug 2026, 08:27","7 Aug 2026, 09:10","","Bench Press (Barbell)",,"",0,"normal",100,8,,,\n'
    '"Push","7 Aug 2026, 08:27","7 Aug 2026, 09:10","","Squat (Barbell)",,"",0,"normal",120,5,,,\n'
    '"Push","7 Aug 2026, 08:27","7 Aug 2026, 09:10","","Zottman Curl Machine X",,"",0,"normal",15,12,,,\n'
)


async def _user(uid: int, lang: str) -> None:
    await db.get_or_create_user(uid, "t")
    await db.set_user_lang(uid, lang)


async def _upload(uid: int, monkeypatch, text: str = HEVY):
    monkeypatch.setattr(ai_trainer, "is_configured", lambda: False)
    msg = MagicMock()
    msg.document = SimpleNamespace(file_name="workout_data.csv")
    msg.from_user = SimpleNamespace(id=uid, username="t", language_code=None)
    msg.reply = AsyncMock()
    msg.answer = AsyncMock()
    msg.bot = MagicMock()
    msg.bot.download = AsyncMock(return_value=SimpleNamespace(read=lambda: text.encode()))
    state = FSMContext(storage=MemoryStorage(), key=StorageKey(bot_id=1, chat_id=uid, user_id=uid))
    await csv_import.import_file_received(msg, state)
    assert await state.get_state() == ImportFlow.confirming, msg.reply.call_args
    return msg, state


def _callback(uid: int, data: str):
    message = MagicMock()
    message.chat = SimpleNamespace(id=uid)
    message.message_id = 1
    message.text = "экран"
    message.photo = None
    message.edit_text = AsyncMock(return_value=True)
    message.answer = AsyncMock(return_value=SimpleNamespace(message_id=999, chat=SimpleNamespace(id=uid)))
    message.answer_photo = AsyncMock(return_value=SimpleNamespace(chat=SimpleNamespace(id=uid), message_id=1000))
    message.delete = AsyncMock()
    cb = MagicMock()
    cb.from_user = SimpleNamespace(id=uid, username="t", language_code=None)
    cb.data = data
    cb.answer = AsyncMock()
    cb.message = message
    cb.bot = MagicMock()
    return cb


async def _save(uid: int, state, monkeypatch) -> None:
    # Фоновый разбор тренера и «Итоги года» здесь не нужны.
    monkeypatch.setattr(csv_import, "_spawn", lambda coro: coro.close())
    await csv_import.import_save(_callback(uid, "imp:save"), state)


def _screen_text(msg) -> str:
    return msg.answer.call_args.args[0]


def _buttons(msg) -> list[tuple[str, str]]:
    kb = msg.answer.call_args.kwargs["reply_markup"]
    return [(b.text, b.callback_data) for row in kb.inline_keyboard for b in row]


async def _own_names(uid: int) -> list[str]:
    cur = await db.conn().execute("SELECT display_name FROM exercises WHERE user_id = ? AND is_template = 0", (uid,))
    return sorted(row[0] for row in await cur.fetchall())


async def test_ru_athlete_gets_catalog_names_not_hevy_ones(fresh_db, monkeypatch):
    uid = 501
    await _user(uid, "ru")
    with i18n.use_lang("ru"):
        msg, state = await _upload(uid, monkeypatch)
        text = _screen_text(msg)
        # Подтверждение говорит, под каким именем узнанное встанет в дневник.
        assert "Bench Press (Barbell) → Жим штанги лёжа" in text
        assert "Squat (Barbell) → Присед со штангой" in text
        assert ("Оставить имена из файла", "imp:names") in _buttons(msg)
        await _save(uid, state, monkeypatch)

    assert await db.find_exercise_by_name(uid, "Bench Press (Barbell)") is None
    bench = await db.find_exercise_by_name(uid, "Жим штанги лёжа")
    assert bench is not None and bench["original_name"] == "Жим штанги лёжа"
    assert await db.find_exercise_by_name(uid, "Присед со штангой") is not None
    # Нераспознанное — как в файле.
    assert await db.find_exercise_by_name(uid, "Zottman Curl Machine X") is not None

    # В выборе — одна строка жима: своё упражнение, без «📋» шаблона рядом.
    own, templates, _ = await db.search_with_similar(uid, "жим штанги лёжа")
    assert [e["display_name"] for e in own].count("Жим штанги лёжа") == 1
    assert "Жим штанги лёжа" not in [t["name"] for t in templates]
    assert "Bench Press (Barbell)" not in await _own_names(uid)


async def test_repeat_import_lands_in_the_same_exercise(fresh_db, monkeypatch):
    uid = 502
    await _user(uid, "ru")
    with i18n.use_lang("ru"):
        _, state = await _upload(uid, monkeypatch)
        await _save(uid, state, monkeypatch)
        again = HEVY.replace("7 Aug 2026", "9 Aug 2026")
        _, state = await _upload(uid, monkeypatch, again)
        await _save(uid, state, monkeypatch)

    names = await _own_names(uid)
    assert names.count("Жим штанги лёжа") == 1
    bench = await db.find_exercise_by_name(uid, "Жим штанги лёжа")
    cur = await db.conn().execute("SELECT COUNT(*) FROM sets WHERE exercise_id = ?", (bench["id"],))
    assert (await cur.fetchone())[0] == 2


async def test_en_athlete_gets_english_catalog_names(fresh_db, monkeypatch):
    uid = 503
    await _user(uid, "en")
    english = seed_data.localized_exercise_name("Жим штанги лёжа", "en")
    with i18n.use_lang("en"):
        msg, state = await _upload(uid, monkeypatch)
        assert f"Bench Press (Barbell) → {english}" in _screen_text(msg)
        await _save(uid, state, monkeypatch)

    bench = await db.find_exercise_by_name(uid, english)
    assert bench is not None and bench["original_name"] == "Жим штанги лёжа"
    assert await db.find_exercise_by_name(uid, "Bench Press (Barbell)") is None
    assert await db.find_exercise_by_name(uid, "Жим штанги лёжа") is None


async def test_keep_file_names_button_restores_the_file_names(fresh_db, monkeypatch):
    uid = 504
    await _user(uid, "ru")
    with i18n.use_lang("ru"):
        _, state = await _upload(uid, monkeypatch)
        cb = _callback(uid, "imp:names")
        await csv_import.import_toggle_names(cb, state)
        # Мок — не CallbackQuery, и экран уходит через answer (как у сообщения).
        screen = cb.answer.call_args_list[0]
        text = screen.args[0]
        assert "→" not in text
        assert "Bench Press (Barbell)" in text
        kb = screen.kwargs["reply_markup"]
        assert ("Назвать по каталогу", "imp:names") in [
            (b.text, b.callback_data) for row in kb.inline_keyboard for b in row
        ]
        await _save(uid, state, monkeypatch)

    bench = await db.find_exercise_by_name(uid, "Bench Press (Barbell)")
    assert bench is not None and bench["original_name"] == "Жим штанги лёжа"
    assert await db.find_exercise_by_name(uid, "Жим штанги лёжа") is None


async def test_owned_exercise_is_not_renamed_and_no_toggle(fresh_db, monkeypatch):
    """У атлета уже есть жим из каталога — импорт ляжет в него; переименовывать
    нечего, и кнопки переключения нет."""
    uid = 505
    await _user(uid, "ru")
    await db.get_or_create_user_exercise_by_name(uid, "Жим штанги лёжа")
    await db.get_or_create_user_exercise_by_name(uid, "Присед со штангой")
    with i18n.use_lang("ru"):
        msg, _ = await _upload(uid, monkeypatch)
    assert "→" not in _screen_text(msg)
    assert "imp:names" not in [data for _, data in _buttons(msg)]


async def test_undo_removes_exactly_what_the_import_created(fresh_db, monkeypatch):
    uid = 506
    await _user(uid, "ru")
    before = await _own_names(uid)
    with i18n.use_lang("ru"):
        _, state = await _upload(uid, monkeypatch)
        await _save(uid, state, monkeypatch)
    (batch,) = await csv_import.undoable_batches(uid)
    assert "Жим штанги лёжа" in await _own_names(uid)

    result = await csv_import.undo_import(uid, batch["batch_id"])

    assert result is not None
    assert await _own_names(uid) == before
    cur = await db.conn().execute("SELECT COUNT(*) FROM exercise_aliases WHERE user_id = ?", (uid,))
    assert (await cur.fetchone())[0] == 0
