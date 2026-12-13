"""Турецкий каталог упражнений — турецкими словами (решение владельца,
2026-12): английский зальный жаргон («Leg Press», «Lat Pulldown», «Glute
Bridge») переведён, заимствования остались только там, где так и говорят в
турецком зале. Прежние имена — seed_data.LEGACY_EXERCISE_NAMES: по ним
нетронутые копии у атлетов переезжают на новые имена (миграция v19,
db._relocalize_legacy_exercise_names), а своё имя атлета остаётся."""

import json
from pathlib import Path

import pytest

import db
import i18n
import seed_data

ROOT = Path(__file__).resolve().parent.parent

# Имена, которые в tr-каталоге совпадают с английскими, — только эти и только
# по решению: именные движения (Arnold, Pallof, Zottman…), олимпийские
# термины и то, что в турецком зале не переводят (Plank, Dips, Hack Squat,
# Hammer Curl, Triceps Pushdown). Новое совпадение — сначала реши, перевод
# это или заимствование, и допиши сюда с тем же доводом.
TR_LOANWORDS_EQUAL_TO_EN = {
    "Arnold Press", "Cuban Press", "Dips", "Drag Curl", "Face Pull", "Goblet Squat",
    "Good Morning", "Hack Squat", "Hammer Curl", "JM Press", "Pallof Press", "Plank",
    "Power Clean", "Push Press", "Rack Pull", "Russian Twist", "Spider Curl",
    "Sumo Deadlift", "Svend Press", "Tate Press", "Trap Bar Deadlift", "Triceps Dips",
    "Triceps Pushdown", "V-Bar Triceps Pushdown", "Zercher Squat", "Zottman Curl",
    # Так и говорят в турецком зале — как Hack Squat и Plank.
    "Burpee", "Sissy Squat",
}

# Английские слова, которых в tr-именах каталога больше нет: у каждого есть
# устоявшееся турецкое (Row → Kürek, Fly → Açış, Shrug → Omuz Silkme,
# Leg Curl → Bacak Bükme, Lat Pulldown → Lat Çekiş, Extension → Uzatma…).
TR_TRANSLATED_WORDS = (
    "Row", "Fly", "Flye", "Shrug", "Pulldown", "Extension", "Leg Press", "Leg Curl",
    "Glute", "Bridge", "Chest Press", "Incline", "Decline", "Crossover", "Step-Up",
    "Floor Press", "Military", "Preacher", "Wrist", "Kickback Glute", "Roller",
    "Wood Chop", "Dead Bug", "Stiff-Leg", "Deficit", "Box Squat", "Abductor", "Adductor",
)


def _catalog(lang: str) -> dict[str, str]:
    data = json.loads((ROOT / "locales" / f"{lang}.json").read_text(encoding="utf-8"))
    return {k: v for k, v in data.items() if k.startswith("exercise.") and k.endswith(".name")}


def _tr_name(slug: str) -> str:
    return _catalog("tr")[f"exercise.{slug}.name"]


def _canonical(slug: str) -> str:
    return next(name for _g, name in seed_data.EXERCISE_TEMPLATES if seed_data.template_name_slug(name) == slug)


def test_tr_names_equal_to_english_are_only_the_decided_loanwords():
    tr, en = _catalog("tr"), _catalog("en")
    assert set(tr) == set(en)
    same = {v for k, v in tr.items() if v == en[k]}
    assert same == TR_LOANWORDS_EQUAL_TO_EN


@pytest.mark.parametrize("word", TR_TRANSLATED_WORDS)
def test_translated_gym_jargon_is_gone_from_tr_names(word):
    import re

    hits = [v for v in _catalog("tr").values() if re.search(rf"(?<!\w){re.escape(word)}(?!\w)", v)]
    assert hits == []


def test_tr_catalog_names_stay_unique():
    names = [v.casefold() for v in _catalog("tr").values()]
    assert len(names) == len(set(names))


def test_legacy_names_point_at_real_templates_and_never_at_a_current_name():
    current = {
        lang: {v.casefold(): k[len("exercise."):-len(".name")] for k, v in _catalog(lang).items()}
        for lang in i18n.SUPPORTED if lang != i18n.DEFAULT_LANG
    }
    for lang, by_slug in seed_data.LEGACY_EXERCISE_NAMES.items():
        catalog = _catalog(lang)
        for slug, names in by_slug.items():
            assert f"exercise.{slug}.name" in catalog, slug
            for old in names:
                assert old != catalog[f"exercise.{slug}.name"], slug
                # Старое имя не может быть нынешним именем ДРУГОГО упражнения
                # ни на одном языке: иначе миграция переименовала бы чужое.
                for names_now in current.values():
                    assert names_now.get(old.casefold(), slug) == slug, (old, lang)


def test_old_tr_name_still_resolves_to_the_same_identity():
    assert seed_data.canonical_exercise_name("Halter ile Glute Bridge") == _canonical("barbell_glute_bridge")
    assert seed_data.canonical_exercise_name("Bacak Presi") == _canonical("leg_press")
    assert seed_data.canonical_exercise_name("Lat Pulldown") == _canonical("wide_grip_lat_pulldown")


async def _template_id(canonical: str) -> int:
    cur = await db.conn().execute(
        "SELECT id FROM exercises WHERE is_template = 1 AND user_id IS NULL AND name = ?", (canonical,)
    )
    return (await cur.fetchone())["id"]


async def _old_copy(user_id: int, slug: str, name: str | None = None) -> int:
    """Копия шаблона, снятая до правки каталога: под прежним tr-именем (или `name`)."""
    ex_id = await db.fork_exercise_from_template(user_id, await _template_id(_canonical(slug)))
    old = name or seed_data.LEGACY_EXERCISE_NAMES["tr"][slug][0]
    assert await db.update_exercise_name(ex_id, old)
    return ex_id


async def _user(telegram_id: int, lang: str) -> int:
    await db.get_or_create_user(telegram_id=telegram_id, username=f"u{telegram_id}")
    await db.set_user_lang(telegram_id, lang)
    return telegram_id


async def test_untouched_old_copy_gets_new_name_edited_stays_and_rerun_is_noop(fresh_db):
    tr_user = await _user(501, "tr")
    leg_press = await _old_copy(tr_user, "leg_press")                 # «Leg Press»
    bridge = await _old_copy(tr_user, "barbell_glute_bridge")         # «Halter ile Glute Bridge»
    cardio = await _old_copy(tr_user, "jump_rope")                    # «İp atlama» — только регистр
    edited = await _old_copy(tr_user, "wide_grip_lat_pulldown", "Benim Lat Pulldown’um")
    en_user = await _user(502, "en")
    en_copy = await _old_copy(en_user, "seated_leg_curl")             # tr-снимок у англоязычного

    await db._relocalize_legacy_exercise_names()

    async def name(ex_id: int) -> str:
        return (await db.get_exercise(ex_id))["name"]

    assert await name(leg_press) == "Bacak Presi" == _tr_name("leg_press")
    assert await name(bridge) == "Halter ile Kalça Köprüsü"
    assert await name(cardio) == "İp Atlama"
    assert await name(edited) == "Benim Lat Pulldown’um"
    assert await name(en_copy) == seed_data.localized_exercise_name(_canonical("seated_leg_curl"), "en")
    # Идентичность не трогаем никогда.
    assert (await db.get_exercise(leg_press))["original_name"] == _canonical("leg_press")

    before = [await name(i) for i in (leg_press, bridge, cardio, edited, en_copy)]
    await db._relocalize_legacy_exercise_names()
    assert [await name(i) for i in (leg_press, bridge, cardio, edited, en_copy)] == before


async def test_taken_new_name_is_skipped_not_merged(fresh_db):
    tr_user = await _user(503, "tr")
    old = await _old_copy(tr_user, "leg_press")
    await db.create_exercise(tr_user, "Bacak Presi", await _group_id())  # своё, набранное

    await db._relocalize_legacy_exercise_names()

    assert (await db.get_exercise(old))["name"] == "Leg Press"


async def _group_id() -> int:
    cur = await db.conn().execute("SELECT id FROM muscle_groups ORDER BY id LIMIT 1")
    return (await cur.fetchone())["id"]


async def test_language_change_moves_an_old_tr_copy_too(fresh_db):
    """Старое tr-имя — тоже «нетронутый снимок каталога» для смены языка."""
    user = await _user(504, "tr")
    ex_id = await _old_copy(user, "leg_extensions")                  # «Leg Extension»

    await db.set_user_lang(user, "de")

    assert (await db.get_exercise(ex_id))["name"] == seed_data.localized_exercise_name(
        _canonical("leg_extensions"), "de"
    )


async def test_program_day_shows_the_new_name(fresh_db):
    """Дни программ хранят ссылку на упражнение, а не имя: переименование
    копии видно в дне сразу."""
    user = await _user(505, "tr")
    ex_id = await _old_copy(user, "leg_press")
    routine_id = await db.create_routine(user, "Gün A")
    await db.add_routine_exercise(routine_id, ex_id, 0, "3×10")

    await db._relocalize_legacy_exercise_names()

    cur = await db.conn().execute(
        "SELECT e.name FROM routine_exercises re JOIN exercises e ON e.id = re.exercise_id WHERE re.routine_id = ?",
        (routine_id,),
    )
    assert [r["name"] for r in await cur.fetchall()] == ["Bacak Presi"]


async def test_runs_once_on_startup_from_v18(fresh_db):
    user = await _user(506, "tr")
    ex_id = await _old_copy(user, "leg_press")
    await db.conn().execute("PRAGMA user_version = 18")
    await db.conn().commit()

    await db._run_one_shot_migrations()

    assert (await db.get_exercise(ex_id))["name"] == "Bacak Presi"
    (version,) = await (await db.conn().execute("PRAGMA user_version")).fetchone()
    assert version == db._SCHEMA_VERSION == 19
