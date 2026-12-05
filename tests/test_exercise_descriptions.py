import exercise_descriptions
import i18n
import i18n_coverage
from seed_data import EXERCISE_TEMPLATES


def test_description_names_match_a_real_template():
    template_names = {ex_name for _group, ex_name in EXERCISE_TEMPLATES}
    for ex_name in exercise_descriptions.EXERCISE_DESCRIPTIONS:
        assert ex_name in template_names, f"{ex_name!r} is not in EXERCISE_TEMPLATES"


def test_every_template_has_a_description():
    template_names = {ex_name for _group, ex_name in EXERCISE_TEMPLATES}
    for ex_name in template_names:
        assert ex_name in exercise_descriptions.EXERCISE_DESCRIPTIONS, f"{ex_name!r} has no description"


def test_get_description_returns_text_for_known_exercise():
    assert exercise_descriptions.get_description("Присед со штангой")


def test_get_description_returns_none_for_unknown_exercise():
    assert exercise_descriptions.get_description("Совсем не упражнение") is None


def test_effective_description_prefers_users_own_text_over_template_default():
    ex = {"name": "Присед со штангой", "description": "Моя версия техники"}
    assert exercise_descriptions.effective_description(ex) == "Моя версия техники"


def test_effective_description_falls_back_to_template_default():
    ex = {"name": "Присед со штангой", "description": None}
    assert exercise_descriptions.effective_description(ex) == exercise_descriptions.get_description(
        "Присед со штангой"
    )


def test_effective_description_none_for_custom_exercise_with_no_override():
    ex = {"name": "pull down", "description": None}
    assert exercise_descriptions.effective_description(ex) is None


# ---------- English descriptions (EXERCISE_DESCRIPTIONS_EN) ----------------


def test_every_ru_description_has_an_english_counterpart():
    """Same 100 canonical (Russian) keys in both dicts — see the module
    docstring on why the English dict is keyed by the Russian name too."""
    ru_keys = set(exercise_descriptions.EXERCISE_DESCRIPTIONS)
    en_keys = set(exercise_descriptions.EXERCISE_DESCRIPTIONS_EN)
    assert ru_keys == en_keys


def test_english_descriptions_have_no_cyrillic():
    for name, text in exercise_descriptions.EXERCISE_DESCRIPTIONS_EN.items():
        assert not i18n_coverage.has_cyrillic(text), name


def test_get_description_returns_english_text_for_en_lang():
    en_text = exercise_descriptions.get_description("Присед со штангой", lang="en")
    assert en_text == exercise_descriptions.EXERCISE_DESCRIPTIONS_EN["Присед со штангой"]
    assert en_text != exercise_descriptions.EXERCISE_DESCRIPTIONS["Присед со штангой"]


def test_get_description_defaults_to_current_i18n_language():
    with i18n.use_lang("en"):
        assert exercise_descriptions.get_description("Присед со штангой") == (
            exercise_descriptions.EXERCISE_DESCRIPTIONS_EN["Присед со штангой"]
        )
    assert exercise_descriptions.get_description("Присед со штангой") == (
        exercise_descriptions.EXERCISE_DESCRIPTIONS["Присед со штангой"]
    )


def test_effective_description_prefers_own_text_over_english_template_default():
    ex = {"name": "Присед со штангой", "description": "My own cue"}
    assert exercise_descriptions.effective_description(ex, lang="en") == "My own cue"


def test_effective_description_falls_back_to_english_template_default():
    ex = {"name": "Присед со штангой", "description": None}
    assert exercise_descriptions.effective_description(ex, lang="en") == (
        exercise_descriptions.EXERCISE_DESCRIPTIONS_EN["Присед со штангой"]
    )


def test_unknown_lang_never_reaches_the_file_system():
    """`?lang=` описания приходит от клиента как есть: путь вроде «../ru»
    не должен читать чужой JSON и копиться в кэше, нулевой байт — ронять 500.
    Незнакомый язык — английская техника, как раньше."""
    name = next(iter(exercise_descriptions.EXERCISE_DESCRIPTIONS_EN))
    english = exercise_descriptions.EXERCISE_DESCRIPTIONS_EN[name]
    exercise_descriptions._other_language_descriptions.cache_clear()
    for lang in ("../ru", "../../locales/ru", "/etc/passwd", "a\x00b", "xx"):
        assert exercise_descriptions.get_description(name, lang) == english
    assert exercise_descriptions._other_language_descriptions.cache_info().currsize == 0
    assert exercise_descriptions.get_description(name, "de")


# ---------- «Частые ошибки» (mistakes_for) ----------

BENCH = "Жим штанги лёжа"
BENCH_KEY = "seo.ex.barbell_bench_press_medium_grip.mistakes"


def _no_cyrillic(lines):
    return not any(any("а" <= ch.lower() <= "я" or ch in "ёЁ" for ch in line) for line in lines)


def test_mistakes_for_template_in_russian():
    lines = exercise_descriptions.mistakes_for({"name": BENCH}, "ru")
    assert lines and all(line == line.strip() and line for line in lines)
    assert lines == [m.strip() for m in i18n.t_in("ru", BENCH_KEY).split("\n") if m.strip()]


def test_mistakes_for_fork_keyed_by_original_name_in_english():
    """Переименованная копия держит ошибки шаблона: ключ — original_name."""
    fork = {"name": "My bench", "original_name": BENCH}
    lines = exercise_descriptions.mistakes_for(fork, "en")
    assert lines and _no_cyrillic(lines)
    assert lines[0] == i18n.t_in("en", BENCH_KEY).split("\n")[0].strip()


def test_mistakes_for_new_language_uses_own_catalog_then_english_never_russian(monkeypatch):
    own = exercise_descriptions.mistakes_for({"name": BENCH}, "es")
    assert own and _no_cyrillic(own)
    assert own != exercise_descriptions.mistakes_for({"name": BENCH}, "en")

    es = dict(i18n._load_catalog("es"))
    es.pop(BENCH_KEY)
    monkeypatch.setitem(i18n._catalogs, "es", es)
    assert exercise_descriptions.mistakes_for({"name": BENCH}, "es") == exercise_descriptions.mistakes_for(
        {"name": BENCH}, "en"
    )

    en = dict(i18n._load_catalog("en"))
    en.pop(BENCH_KEY)
    monkeypatch.setitem(i18n._catalogs, "en", en)
    # В русском ключ есть, но испанцу и англичанину русский не отдаётся.
    assert exercise_descriptions.mistakes_for({"name": BENCH}, "es") is None
    assert exercise_descriptions.mistakes_for({"name": BENCH}, "en") is None
    assert exercise_descriptions.mistakes_for({"name": BENCH}, "ru")


def test_mistakes_for_pt_pt_and_unknown_lang():
    assert _no_cyrillic(exercise_descriptions.mistakes_for({"name": BENCH}, "pt-PT"))
    # `?lang=` из запроса — не путь к файлу: чужое значение читается как английский.
    assert exercise_descriptions.mistakes_for({"name": BENCH}, "../ru") == exercise_descriptions.mistakes_for(
        {"name": BENCH}, "en"
    )


def test_mistakes_for_custom_exercise_is_none():
    assert exercise_descriptions.mistakes_for({"name": "Моё упражнение", "original_name": "Моё упражнение"}, "ru") is None
    assert exercise_descriptions.mistakes_for({"name": "pull down", "original_name": None}, "en") is None


def test_mistakes_for_template_without_mistakes_is_none():
    # В каталоге со слагом, но без блока ошибок на сайте.
    assert exercise_descriptions.mistakes_for({"name": "Жим на блоках сидя"}, "ru") is None
    assert exercise_descriptions.mistakes_for({"name": "Жим на блоках сидя"}, "en") is None


def test_mistakes_for_follows_current_language():
    with i18n.use_lang("en"):
        assert _no_cyrillic(exercise_descriptions.mistakes_for({"name": BENCH}))
