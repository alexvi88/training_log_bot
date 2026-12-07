"""Импорт из произвольного текста: заметки → подходы (модель) → CSV → тот же
разбор, что у файла Hevy/Strong (text_import.py, POST /import/text/convert).

Модель подменена: проверяется всё, что вокруг неё и что решает код, — резка
на куски с передачей даты, отбраковка ответа, пересчёт единиц и то, что
собранный CSV проходит обычные /import/csv/preview и /import/csv.
"""

import datetime as dt
import json
from types import SimpleNamespace

import httpx
import pytest
from luna_fakes import as_luna

import ai_trainer
import api_v1
import api_v1_import
import db
import text_import

TODAY = dt.date(2026, 9, 29)


def _response(sets):
    return SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps({"sets": sets})))],
        usage=None,
    )


class _FakeCompletions:
    def __init__(self, answers):
        self.answers = list(answers)
        self.calls = []

    async def create(self, **kwargs):
        self.calls.append(json.loads(kwargs["messages"][1]["content"]))
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return _response(answer)


def _install(monkeypatch, answers):
    completions = _FakeCompletions(answers)
    client = SimpleNamespace(chat=SimpleNamespace(completions=completions))
    monkeypatch.setattr(ai_trainer, "_get_client", lambda: as_luna(client))
    monkeypatch.setattr(ai_trainer, "is_configured", lambda: True)

    async def no_cost(*a, **k):
        return None

    monkeypatch.setattr(ai_trainer, "_log_llm_cost", no_cost)
    return completions


def _set(date, name, weight, reps, unit="unknown"):
    return {"date": date, "exercise": name, "weight": weight, "unit": unit, "reps": reps}


# ---------- чистая логика ----------


def test_chunks_split_on_line_boundaries_only():
    text = "\n".join(f"line {i} 100 8" for i in range(100))
    pieces = text_import._chunks(text, limit=200)
    assert len(pieces) > 1
    assert all(len(p) <= 200 for p in pieces)
    assert "\n".join(pieces).split("\n") == text.split("\n")


def test_chunks_drop_blank_only_pieces():
    assert text_import._chunks("\n\n  \n") == []


def test_clean_rows_rejects_nonsense_and_counts_undated():
    rows, undated = text_import._clean_rows(
        [
            _set("2026-03-01", "  Жим   лёжа ", 100, 8),
            _set("2026-03-01", "", 100, 8),          # без имени
            _set("2026-03-01", "Присед", -5, 5),      # отрицательный вес
            _set("2026-03-01", "Присед", 100, 0),     # ноль повторов
            _set("2027-01-01", "Присед", 100, 5),     # будущее
            _set(None, "Присед", 100, 5),             # без даты
            _set("12 марта", "Присед", 100, 5),       # не ISO
            "garbage",
        ],
        TODAY,
    )
    assert rows == [
        {"date": "2026-03-01", "exercise": "Жим лёжа", "weight": 100.0, "unit": None, "reps": 8, "note": None,
         "duration_sec": None, "distance_m": None},
        # Без даты — не брак: дату проставит _stitch_dates по куску выше.
        {"date": None, "exercise": "Присед", "weight": 100.0, "unit": None, "reps": 5, "note": None,
         "duration_sec": None, "distance_m": None},
    ]
    assert undated == 2


def test_stitch_dates_fills_from_above_and_counts_orphans():
    def row(date):
        return {"date": date, "exercise": "Жим", "weight": 100.0, "unit": None, "reps": 5}

    rows, undated = text_import._stitch_dates([row(None), row("2026-03-01"), row(None), row("2026-03-03"), row(None)])
    assert [r["date"] for r in rows] == ["2026-03-01", "2026-03-01", "2026-03-03", "2026-03-03"]
    assert undated == 1


def test_rows_to_csv_orders_by_date_and_converts_marked_units():
    rows = [
        {"date": "2026-03-02", "exercise": "Присед", "weight": 225.0, "unit": "lb", "reps": 5},
        {"date": "2026-03-01", "exercise": "Жим, узкий", "weight": 100.0, "unit": None, "reps": 8,
         "note": "последний тяжело"},
        {"date": "2026-03-01", "exercise": "Подтягивания", "weight": 0.0, "unit": None, "reps": 10},
    ]
    # Смесь единиц — в единице аккаунта, и колонка подписана ею (weight_kg).
    assert text_import.rows_to_csv(rows, "kg").splitlines() == [
        "date,exercise,weight_kg,reps,notes,duration_sec,distance_m",
        '2026-03-01,"Жим, узкий",100,8,последний тяжело,,',
        "2026-03-01,Подтягивания,0,10,,,",
        "2026-03-02,Присед,102.06,5,,,",
    ]
    lb = text_import.rows_to_csv([{"date": "2026-03-01", "exercise": "Жим", "weight": 100.0, "unit": "kg", "reps": 5}], "lb")
    assert lb.splitlines()[1] == "2026-03-01,Жим,100,5,,,"
    assert lb.splitlines()[0].startswith("date,exercise,weight_kg,")


def test_notes_all_in_pounds_go_out_in_pounds_once():
    """M8: заметки целиком в фунтах — вес уходит фунтами под честным
    заголовком weight_lbs, и в килограммы его переводит ровно один раз разбор
    CSV. Раньше перевод шёл здесь и колонкой без единицы — переключатель
    «кг | lb» в приложении пересчитывал его второй раз."""
    from handlers.csv_import import _auto_detect, _build_workout_groups, _read_table, _weight_factor

    rows = [{"date": "2025-12-28", "exercise": "жим", "weight": 225.0, "unit": "lb", "reps": 5}]
    csv_text = text_import.rows_to_csv(rows, "kg")
    assert csv_text.splitlines()[:2] == [
        "date,exercise,weight_lbs,reps,notes,duration_sec,distance_m", "2025-12-28,жим,225,5,,,",
    ]
    headers, data, _ = _read_table(csv_text)
    mapping = _auto_detect(headers)
    workouts = _build_workout_groups(data, mapping, weight_factor=_weight_factor(headers, mapping, "kg"))
    assert workouts[0]["entries"][0]["sets"][0][0] == 102.1
    # Человек в приложении говорит «это килограммы» — 225, без второго пересчёта.
    workouts = _build_workout_groups(data, mapping, weight_factor=_weight_factor(headers, mapping, "kg", "kg"))
    assert workouts[0]["entries"][0]["sets"][0][0] == 225.0


def test_ambiguous_numeric_dates_get_a_warning_naming_the_reading():
    import i18n

    with i18n.use_lang("ru"):
        (warning,) = text_import.date_warnings("Mon 03/09/2026\nbench 100x5", "ru")
        assert warning["code"] == "ambiguous_date"
        assert "03/09/2026" in warning["message"] and "3 сентября" in warning["message"]
    with i18n.use_lang("en"):
        (warning,) = text_import.date_warnings("Mon 03/09/2026\nbench 100x5", "en")
        assert "March 9" in warning["message"]
    # Порядок доказан числом больше 12 — предупреждать не о чем.
    assert text_import.date_warnings("03/09/2026\n25/09/2026", "ru") == []


async def test_extract_stitches_date_across_chunks(fresh_db, monkeypatch):
    monkeypatch.setattr(text_import, "CHUNK_CHARS", 30)
    # Три строки по ~25 символов при куске в 30 — ровно три куска; ответы
    # раздаются по содержимому куска, а не по порядку: куски идут параллельно.
    text = "01.03 жим 100 8 ........\nжим 100 7 ..............\n03.03 присед 120 5 .....\n"
    assert len(text_import._chunks(text)) == 3
    by_piece = {
        "01.03": [_set("2026-03-01", "Жим", 100, 8)],
        "жим 100 7": [_set(None, "Жим", 100, 7)],
        "03.03": [_set("2026-03-03", "Присед", 120, 5)],
    }
    completions = _install(monkeypatch, [])

    async def create(**kwargs):
        notes = json.loads(kwargs["messages"][1]["content"])
        completions.calls.append(notes)
        key = next(k for k in by_piece if notes["notes"].startswith(k))
        return _response(by_piece[key])

    completions.create = create
    result = await text_import.extract_sets(1, text, TODAY)
    assert [(r["date"], r["reps"]) for r in result.rows] == [("2026-03-01", 8), ("2026-03-01", 7), ("2026-03-03", 5)]
    assert result.undated == 0
    assert all(c["today"] == "2026-09-29" for c in completions.calls)


async def test_extract_survives_garbage_answer(fresh_db, monkeypatch):
    completions = _install(monkeypatch, [])

    async def garbage(**kwargs):
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content="not json"))], usage=None)

    completions.create = garbage
    result = await text_import.extract_sets(1, "жим 100 8", TODAY)
    assert result.rows == [] and result.undated == 0


# ---------- REST ----------


async def _client(fresh_db, uid, unit="kg", consent=True):
    await fresh_db.get_or_create_user(uid, "t")
    await fresh_db.update_user(uid, unit=unit)
    code = await fresh_db.issue_oauth_link_code(uid, ttl_seconds=600, digits=8)
    c = httpx.AsyncClient(transport=httpx.ASGITransport(app=api_v1.build_app()), base_url="http://test")
    tok = (await c.post("/auth/link", json={"code": code})).json()["token"]
    c.headers["Authorization"] = f"Bearer {tok}"
    c.headers["X-AI-Consent-Flow"] = "1"
    if consent:
        assert (await c.patch("/settings", json={"ai_consent": True})).status_code == 200
    return c


async def test_convert_then_regular_csv_import(fresh_db, monkeypatch):
    uid = 901
    _install(monkeypatch, [[
        _set(None, "Тяга", 140, 3),
        _set("2026-03-01", "Жим лёжа", 100, 8),
        _set("2026-03-01", "Жим лёжа", 100, 7),
        _set("2026-03-03", "Присед", 120, 5),
    ]])
    c = await _client(fresh_db, uid)
    r = await c.post("/import/text/convert", json={"text": "тяга 140 3\n01.03 жим 100 8, 100 7\n03.03 присед 120 5"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["set_count"] == 3 and body["undated_sets"] == 1

    # Сопоставление названий с каталогом моделью здесь ни к чему — модель
    # уже подменена под разбор текста, дальше работаем без неё.
    monkeypatch.setattr(ai_trainer, "is_configured", lambda: False)
    r = await c.post("/import/csv/preview", json={"csv": body["csv"]})
    assert r.status_code == 200, r.text
    assert r.json()["workout_count"] == 2 and r.json()["set_count"] == 3
    r = await c.post("/import/csv", json={"csv": body["csv"]})
    assert r.status_code == 200, r.text
    assert r.json()["workouts_imported"] == 2
    cur = await db.conn().execute(
        "SELECT COUNT(*) FROM sets s JOIN workout_blocks b ON b.id = s.block_id "
        "JOIN workouts w ON w.id = b.workout_id WHERE w.user_id = ?",
        (uid,),
    )
    assert (await cur.fetchone())[0] == 3


async def test_convert_requires_ai_consent(fresh_db, monkeypatch):
    completions = _install(monkeypatch, [])
    c = await _client(fresh_db, 902, consent=False)
    r = await c.post("/import/text/convert", json={"text": "жим 100 8"})
    assert r.status_code == 403
    assert r.json()["error"] == "ai_consent_required"
    assert completions.calls == []


async def test_convert_rejects_empty_and_huge_text_without_model(fresh_db, monkeypatch):
    completions = _install(monkeypatch, [])
    c = await _client(fresh_db, 903)
    r = await c.post("/import/text/convert", json={"text": "   "})
    assert r.status_code == 400 and r.json()["message"]
    r = await c.post("/import/text/convert", json={"text": "жим 100 8\n" * 10_000})
    assert r.status_code == 413 and r.json()["error"] == "text_too_large"
    assert completions.calls == []


async def test_convert_explains_missing_sets_and_dates(fresh_db, monkeypatch):
    _install(monkeypatch, [[], [_set(None, "Жим", 100, 8)]])
    c = await _client(fresh_db, 904)
    r = await c.post("/import/text/convert", json={"text": "купить молоко"})
    assert r.status_code == 400 and r.json()["error"] == "no_sets_found"
    no_sets = r.json()["message"]
    r = await c.post("/import/text/convert", json={"text": "жим 100 8"})
    assert r.status_code == 400 and r.json()["error"] == "no_sets_found"
    assert r.json()["message"] != no_sets


async def test_convert_model_failure_is_502_and_releases_lock(fresh_db, monkeypatch):
    _install(monkeypatch, [RuntimeError("provider down"), [_set("2026-03-01", "Жим", 100, 8)]])
    c = await _client(fresh_db, 905)
    r = await c.post("/import/text/convert", json={"text": "жим 100 8"})
    assert r.status_code == 502 and r.json()["error"] == "text_import_failed"
    assert 905 not in api_v1_import._converting
    r = await c.post("/import/text/convert", json={"text": "01.03 жим 100 8"})
    assert r.status_code == 200, r.text


async def test_convert_is_one_at_a_time_per_athlete(fresh_db, monkeypatch):
    completions = _install(monkeypatch, [])
    c = await _client(fresh_db, 906)
    api_v1_import._converting.add(906)
    try:
        r = await c.post("/import/text/convert", json={"text": "жим 100 8"})
    finally:
        api_v1_import._converting.discard(906)
    assert r.status_code == 409 and r.json()["error"] == "import_in_progress"
    assert completions.calls == []


@pytest.mark.parametrize("lang", ["ru", "en"])
async def test_convert_errors_speak_athletes_language(fresh_db, monkeypatch, lang):
    _install(monkeypatch, [[]])
    c = await _client(fresh_db, 907)
    await c.patch("/settings", json={"lang": lang})
    r = await c.post("/import/text/convert", json={"text": "hello"})
    message = r.json()["message"]
    has_cyrillic = any("а" <= ch.lower() <= "я" for ch in message)
    assert has_cyrillic == (lang == "ru")


# ---------- порядок числовых дат по языку атлета ----------


def _fake_reader(order_seen: list, prompts_seen: list):
    """Подменённая модель, которая читает дату ровно по инструкции из входа:
    «a/b», «a.b» — по numeric_date_order, «Mar 12» — по названию месяца.
    Проверяется не модель, а то, что до неё доезжает язык атлета и что
    системный промпт от языка не меняется."""
    months = {"mar": 3}

    async def create(**kwargs):
        prompts_seen.append(kwargs["messages"][0]["content"])
        payload = json.loads(kwargs["messages"][1]["content"])
        order_seen.append(payload["numeric_date_order"])
        head, _, rest = payload["notes"].partition(" ")
        word = head.lower()
        if word in months:
            day, _, rest = rest.partition(" ")
            month = months[word]
            day = int(day)
        else:
            a, b = (int(x) for x in head.replace(".", "/").split("/"))
            month, day = (a, b) if payload["numeric_date_order"] == "month/day" else (b, a)
        date = dt.date(2026, month, day)
        if date > dt.date.fromisoformat(payload["today"]):
            date = date.replace(year=2025)
        name, weight, reps = rest.split()
        return _response([_set(date.isoformat(), name, float(weight), int(reps))])

    return create


def test_numeric_date_order_by_language():
    assert text_import.numeric_date_order("en") == "month/day"
    assert text_import.numeric_date_order("en-US") == "month/day"
    assert text_import.numeric_date_order("ru") == "day.month"
    assert text_import.numeric_date_order(None) == "day.month"


@pytest.mark.parametrize(
    "lang,notes,expected",
    [
        ("en", "03/12 Bench 100 5", "-03-12"),
        ("ru", "03.12 Жим 100 5", "-12-03"),
        ("en", "Mar 12 Bench 100 5", "-03-12"),
        ("ru", "Mar 12 Жим 100 5", "-03-12"),
    ],
)
async def test_convert_reads_numeric_dates_in_athlete_order(fresh_db, monkeypatch, lang, notes, expected):
    uid = 950 + len(notes) + (0 if lang == "ru" else 20)
    completions = _install(monkeypatch, [])
    order_seen: list = []
    prompts_seen: list = []
    completions.create = _fake_reader(order_seen, prompts_seen)
    c = await _client(fresh_db, uid)
    await fresh_db.set_user_lang(uid, lang)
    r = await c.post("/import/text/convert", json={"text": notes})
    assert r.status_code == 200, r.text
    # Порядок дня и месяца — суть теста; год зависит от сегодняшней даты
    # («03.12» после 3 декабря — этот год, до — прошлый), и с жёстким годом
    # тест падал в день, когда «сегодня» дошло до 03.12.
    assert r.json()["csv"].splitlines()[1].split(",")[0].endswith(expected)
    assert order_seen == ["month/day" if lang == "en" else "day.month"]
    # Системный промпт — общий кэшируемый префикс, язык в нём не живёт.
    assert prompts_seen == [text_import._SYSTEM_PROMPT]


# ---------- кардио из заметок ----------


def _cardio(date, name, seconds, meters=None):
    return {
        "date": date, "exercise": name, "weight": 0, "unit": "unknown", "reps": 0, "note": None,
        "duration_sec": seconds, "distance_m": meters,
    }


def test_schema_and_prompt_know_cardio():
    item = text_import._SCHEMA["json_schema"]["schema"]["properties"]["sets"]["items"]
    assert {"duration_sec", "distance_m"} <= set(item["required"])
    assert "treadmill 20 minutes" in text_import._SYSTEM_PROMPT
    # Промпт — без кириллицы (модуль в i18n_coverage.LOCALIZED).
    assert not any("а" <= ch.lower() <= "я" for ch in text_import._SYSTEM_PROMPT)


def test_clean_rows_keeps_cardio_with_and_without_distance():
    rows, undated = text_import._clean_rows(
        [
            _cardio("2026-03-01", "бег", 1680, 5000),
            _cardio("2026-03-01", "дорожка", 1200),            # только время
            _cardio("2026-03-01", "велик", 2400, -3),          # кривая дистанция — без неё
            _cardio("2026-03-01", "бег", 0, 5000),             # без времени — брак
            _cardio("2026-03-01", "бег", 200_000),             # больше суток — брак
        ],
        TODAY,
    )
    assert undated == 0
    assert [(r["exercise"], r["weight"], r["reps"], r["duration_sec"], r["distance_m"]) for r in rows] == [
        ("бег", 0.0, 0, 1680, 5000.0), ("дорожка", 0.0, 0, 1200, None), ("велик", 0.0, 0, 2400, None),
    ]


def test_rows_to_csv_writes_cardio_rows_readable_by_import():
    from handlers.csv_import import _auto_detect, _build_workout_groups, _read_table

    rows, _ = text_import._clean_rows(
        [
            _cardio("2026-03-01", "бег", 1680, 5200),
            _cardio("2026-03-01", "дорожка", 1200),
            {**_set("2026-03-01", "жим", 225, 5, unit="lb"), "note": None, "duration_sec": None, "distance_m": None},
        ],
        TODAY,
    )
    csv_text = text_import.rows_to_csv(rows, "kg")
    # Кардио единицу веса не сдвигает: силовое целиком в фунтах — weight_lbs.
    assert csv_text.splitlines() == [
        "date,exercise,weight_lbs,reps,notes,duration_sec,distance_m",
        "2026-03-01,бег,0,0,,1680,5200",
        "2026-03-01,дорожка,0,0,,1200,",
        "2026-03-01,жим,225,5,,,",
    ]
    headers, data, _ = _read_table(csv_text)
    entries = {e["name"]: e for e in _build_workout_groups(data, _auto_detect(headers))[0]["entries"]}
    assert entries["бег"]["cardio"] == [[1680, 5200.0]]
    assert entries["дорожка"]["cardio"] == [[1200, None]]
    assert entries["жим"]["sets"] and "cardio" not in entries["жим"]


async def test_convert_cardio_notes_then_import_as_cardio(fresh_db, monkeypatch):
    uid = 911
    _install(monkeypatch, [[
        _cardio("2026-03-01", "бег", 1680, 5000),
        _cardio("2026-03-01", "велик", 2400),
        _set("2026-03-01", "Жим лёжа", 100, 8),
    ]])
    c = await _client(fresh_db, uid)
    r = await c.post(
        "/import/text/convert", json={"text": "01.03\nбег 5 км 28 мин\nвелик 40 мин\nжим 100 8"},
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["set_count"] == 3
    monkeypatch.setattr(ai_trainer, "is_configured", lambda: False)
    r = await c.post("/import/csv", json={"csv": body["csv"]})
    assert r.status_code == 200, r.text
    cur = await db.conn().execute(
        "SELECT e.display_name, e.measure, s.weight, s.reps, s.duration_sec, s.distance_m "
        "FROM sets s JOIN exercises e ON e.id = s.exercise_id WHERE e.user_id = ? ORDER BY s.id",
        (uid,),
    )
    got = {r["display_name"]: dict(r) for r in await cur.fetchall()}
    assert (got["бег"]["measure"], got["бег"]["duration_sec"], got["бег"]["distance_m"]) == ("cardio", 1680, 5000)
    assert (got["велик"]["measure"], got["велик"]["duration_sec"], got["велик"]["distance_m"]) == ("cardio", 2400, None)
    assert got["Жим лёжа"]["measure"] is None and got["Жим лёжа"]["reps"] == 8
    await c.aclose()
