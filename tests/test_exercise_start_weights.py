"""Вес «для старта» у упражнения каталога без истории (`start_weight` в /v1)."""

from __future__ import annotations

import httpx

import api_v1
import exercise_start_weights as sw
import seed_data


def test_table_covers_catalog_exactly():
    catalog = {name for _group, name in seed_data.EXERCISE_TEMPLATES}
    table = set(sw.START_WEIGHTS_KG)
    assert catalog - table == set(), f"нет веса для старта: {sorted(catalog - table)}"
    assert table - catalog == set(), f"лишние ключи: {sorted(table - catalog)}"


def test_values_are_multiples_of_five_and_female_not_heavier():
    for name, entry in sw.START_WEIGHTS_KG.items():
        if entry is None:
            continue
        male, female = entry
        for value in (male, female):
            assert isinstance(value, int) and value >= 5 and value % 5 == 0, name
        assert female <= male, name


def test_no_weight_where_codebase_says_no_load():
    # Своим весом без довеска, на время и пресс без нагрузки — веса нет.
    for name in seed_data.BODYWEIGHT_TEMPLATES:
        reps_only = seed_data.is_reps_only(name, "full")
        assert (sw.START_WEIGHTS_KG[name] is None) == reps_only, name
    for name in seed_data.TIMED_TEMPLATES | seed_data.NO_LOAD_TEMPLATES:
        assert sw.START_WEIGHTS_KG[name] is None, name
    # «… с весом» — добавка к весу тела, она есть.
    for name in seed_data.WEIGHTED_BODYWEIGHT_TEMPLATES:
        assert sw.START_WEIGHTS_KG[name] is not None, name


def test_sane_ordering():
    def m(name):
        return sw.START_WEIGHTS_KG[name][0]

    assert m("Жим штанги на наклонной скамье") < m("Жим штанги лёжа")
    assert m("Фронтальный присед") < m("Присед со штангой")
    assert m("Жим ногами") > m("Присед со штангой")
    assert m("Становая тяга") > m("Присед со штангой")
    assert m("Подъём гантелей на бицепс") < m("Подъём штанги на бицепс")
    assert m("Жим ногами") > m("Становая тяга") > m("Присед со штангой")
    # Штанга — с грифом: не легче пустого олимпийского.
    for name in ("Жим штанги лёжа", "Присед со штангой", "Становая тяга", "Жим штанги стоя"):
        assert sw.START_WEIGHTS_KG[name][1] >= 20, name


def test_gender_and_unit_choice():
    bench = "Жим штанги лёжа"  # (50, 20) — якорь владельца: женщине пустой гриф
    assert sw.kg_for(bench, "male") == 50
    assert sw.kg_for(bench, "female") == 20
    # Пол не выбран — середина вниз до 5: (50 + 20) / 2 = 35.
    assert sw.kg_for(bench, None) == 35
    assert sw.kg_for("Присед со штангой", None) == 45  # (60 + 30) / 2
    assert sw.kg_for("Круги гантелями лёжа", None) == 5
    assert sw.kg_for("Планка", "male") is None
    assert sw.kg_for("Моё упражнение", "male") is None
    assert sw.kg_for(None, None) is None
    assert sw.in_unit(70, "kg") == 70
    assert sw.in_unit(70, "lb") == 155  # 154.3 → 155
    assert sw.in_unit(35, "lb") == 75  # 77.2 → 75
    assert sw.in_unit(5, "lb") == 10  # 11.0 → 10
    assert sw.in_unit(None, "lb") is None


async def _client(fresh_db, uid, *, lang, gender=None, unit="kg"):
    await fresh_db.get_or_create_user(telegram_id=uid, username=f"u{uid}")
    await fresh_db.set_user_lang(uid, lang)
    if gender is not None:
        await fresh_db.set_user_gender(uid, gender)
    if unit != "kg":
        await fresh_db.update_user(uid, unit=unit)
    code = await fresh_db.issue_oauth_link_code(uid, ttl_seconds=600, digits=8)
    client = httpx.AsyncClient(transport=httpx.ASGITransport(app=api_v1.build_app()), base_url="http://test")
    resp = await client.post("/auth/link", json={"code": code})
    client.headers["Authorization"] = f"Bearer {resp.json()['token']}"
    return client


async def _add_template(client, query, identity):
    templates = (await client.get("/exercise-templates", params={"query": query})).json()
    template = next(t for t in templates if t["original_name"] == identity)
    resp = await client.post(f"/exercise-templates/{template['id']}/add")
    assert resp.status_code in (200, 201), resp.text
    return resp.json()


async def test_start_weight_over_api(fresh_db):
    cases = [
        # (uid, lang, gender, unit, жим в единице атлета)
        (201, "en", "male", "kg", 50.0),
        (202, "ru", "female", "kg", 20.0),
        (203, "en", None, "kg", 35.0),
        (204, "ru", "male", "lb", 110.0),  # 50 кг → 110.2 → 110 lb
        (205, "en", "female", "lb", 45.0),  # 20 кг → 44.1 → 45 lb
        (206, "ru", None, "lb", 75.0),  # 35 кг → 77.2 → 75 lb
    ]
    for uid, lang, gender, unit, expected in cases:
        client = await _client(fresh_db, uid, lang=lang, gender=gender, unit=unit)
        query = "bench press" if lang == "en" else "жим штанги лёжа"
        bench = await _add_template(client, query, "Жим штанги лёжа")
        assert bench["start_weight"] == expected, (uid, bench["start_weight"])
        listed = {e["id"]: e for e in (await client.get("/exercises")).json()}
        assert listed[bench["id"]]["start_weight"] == expected
        # Переименование не отнимает вес — ключ в идентичности.
        renamed = (await client.patch(f"/exercises/{bench['id']}", json={"name": "Мой жим"})).json()
        assert renamed["start_weight"] == expected
        # Своё упражнение вне каталога — веса нет.
        own = (await client.post("/exercises", json={"name": f"Weird thing {uid}"})).json()
        assert own["start_weight"] is None
        await client.aclose()


async def test_reps_only_has_no_start_weight_and_block_carries_it(fresh_db):
    client = await _client(fresh_db, 301, lang="en", gender="male")
    pullups = await _add_template(client, "pull", "Подтягивания")
    assert pullups["reps_only"] is True and pullups["start_weight"] is None
    squat = await _add_template(client, "squat", "Присед со штангой")
    assert squat["start_weight"] == 60.0
    resp = await client.post("/workouts/active", json={})
    assert resp.status_code in (200, 201), resp.text
    workout = resp.json()
    resp = await client.post(
        f"/workouts/{workout['id']}/sets",
        json={"exercise_id": squat["id"], "weight": 60, "reps": 8},
    )
    assert resp.status_code in (200, 201), resp.text
    detail = (await client.get(f"/workouts/{workout['id']}")).json()
    block_exercises = [e for b in detail["blocks"] for e in b["exercises"]]
    assert [e["start_weight"] for e in block_exercises if e["exercise_id"] == squat["id"]] == [60.0]
    await client.aclose()
