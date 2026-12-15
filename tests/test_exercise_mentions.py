"""exercise_mentions: finding the user's exercises inside AI-trainer prose."""

import pytest

import exercise_mentions
import keyboards


def _ex(ex_id: int, name: str, display_name: str | None = None, is_template: bool = False) -> dict:
    return {
        "id": ex_id, "name": name, "display_name": display_name or name, "is_template": int(is_template),
    }


PULLDOWN = _ex(1, "Тяга верхнего блока", "Тяга верхнего блока · широкий хват")
ROW = _ex(2, "Тяга горизонтального блока")
BENCH = _ex(3, "Жим лёжа")
BENCH_CLOSE = _ex(4, "Жим лёжа узким хватом")
SQUAT = _ex(5, "Приседания со штангой")


def _names(rows) -> list[str]:
    return [r["name"] for r in rows]


def test_finds_exact_name():
    found = exercise_mentions.find_mentions("Убери тяга верхнего блока на неделю", [PULLDOWN, ROW])
    assert _names(found) == ["Тяга верхнего блока"]


def test_finds_inflected_name():
    """Тренер пишет прозой: «замени на тягу горизонтального блока»."""
    text = "Если боль остаётся — замени на тягу горизонтального блока или подтягивания."
    assert _names(exercise_mentions.find_mentions(text, [PULLDOWN, ROW])) == [
        "Тяга горизонтального блока"
    ]


def test_ignores_unmentioned_exercises():
    assert exercise_mentions.find_mentions("Ешь больше белка и спи 8 часов", [BENCH, SQUAT]) == []


def test_overlapping_names_of_different_exercises_keep_only_the_longer_match():
    """«Жим лёжа» и «Жим лёжа узким хватом» — разные упражнения (разный `name`),
    а не оснастка одного и того же: их пересечение в тексте не схлопываем в две
    кнопки, оставляем только более конкретное совпадение."""
    found = exercise_mentions.find_mentions("Попробуй жим лёжа узким хватом", [BENCH, BENCH_CLOSE])
    assert _names(found) == ["Жим лёжа узким хватом"]


def test_unrelated_exercise_inside_another_ones_name_is_not_mentioned():
    """«pull down» лежит внутри «abs - pull down block», но это два разных,
    несвязанных упражнения — вторая кнопка тут не нужна (регрессия на реальном
    случае: тренер написал только про abs-упражнение, а кнопка появилась и на
    посторонний «pull down»)."""
    abs_pulldown = _ex(20, "abs - pull down block")
    unrelated_pulldown = _ex(21, "pull down")
    found = exercise_mentions.find_mentions(
        "У тебя уже есть abs - pull down block — норм вариант.",
        [abs_pulldown, unrelated_pulldown],
    )
    assert _names(found) == ["abs - pull down block"]


def test_keeps_order_of_appearance():
    text = "Сначала приседания со штангой, потом жим лёжа, в конце тяга верхнего блока."
    found = exercise_mentions.find_mentions(text, [BENCH, PULLDOWN, SQUAT])
    assert _names(found) == ["Приседания со штангой", "Жим лёжа", "Тяга верхнего блока"]


def test_caps_the_number_of_mentions():
    text = "Приседания со штангой, жим лёжа, тяга верхнего блока и тяга горизонтального блока."
    found = exercise_mentions.find_mentions(text, [BENCH, PULLDOWN, SQUAT, ROW])
    assert len(found) == exercise_mentions.MAX_MENTIONS
    assert _names(found)[0] == "Приседания со штангой"


def test_same_exercise_mentioned_twice_gives_one_button():
    text = "Жим лёжа не растёт. Значит, жим лёжа делаем два раза в неделю."
    assert len(exercise_mentions.find_mentions(text, [BENCH])) == 1


def test_short_words_do_not_match_by_stem():
    """«жир» не должен открывать карточку «Жим»."""
    assert exercise_mentions.find_mentions("Следи за жиром", [_ex(9, "Жим")]) == []


def test_common_words_do_not_match_by_two_letter_stem():
    """У коротких слов на окончание остаётся одна буква: «плюс» — это не
    «планка», а «приём» — не «присед»."""
    text = "Плюс сон 8+ часов. При долгом приёме бывает апатия."
    assert exercise_mentions.find_mentions(text, [_ex(10, "Планка"), SQUAT]) == []


def test_inflected_short_name_still_matches():
    """Ужесточение стеммера не должно ломать обычные падежи: «тягу» — это «тяга»."""
    found = exercise_mentions.find_mentions("Добавь тягу в конец", [_ex(11, "Тяга")])
    assert _names(found) == ["Тяга"]


def test_case_and_yo_are_ignored():
    found = exercise_mentions.find_mentions("ЖИМ ЛЕЖА — база", [BENCH])
    assert _names(found) == ["Жим лёжа"]


def test_empty_text_is_safe():
    assert exercise_mentions.find_mentions("", [BENCH]) == []


# ---------- English exercise names (independent of interface language) ----


def test_finds_english_inflected_name():
    """Same fuzzy-prefix mechanism as the Russian cases — no separate code
    path is needed for English (see exercise_mentions module docstring)."""
    barbell_squat = _ex(50, "Barbell Squat")
    found = exercise_mentions.find_mentions("Add some barbell squats today", [barbell_squat])
    assert _names(found) == ["Barbell Squat"]


def test_finds_english_name_regardless_of_case():
    bench = _ex(51, "Bench Press")
    found = exercise_mentions.find_mentions("BENCH PRESS is stalling", [bench])
    assert _names(found) == ["Bench Press"]


def test_short_english_words_do_not_match_by_stem():
    """«row»/«raw» share a two-letter prefix — same guard as the Russian
    «жим»/«жир» case, just in the other alphabet."""
    row = _ex(52, "Barbell Row")
    assert exercise_mentions.find_mentions("Meat is best eaten raw", [row]) == []


def test_russian_and_english_names_are_found_in_the_same_call():
    """A Russian-speaking lifter can still name an exercise in English (and
    vice versa) — see voice_parse.py's module docstring for the same
    reasoning applied to spoken numbers."""
    bench = _ex(53, "Bench Press")
    found = exercise_mentions.find_mentions("Сегодня добавь bench press в конец", [bench, SQUAT])
    assert _names(found) == ["Bench Press"]


@pytest.mark.asyncio
async def test_find_in_text_uses_the_users_own_exercises(fresh_db, user_id):
    ex_id = await fresh_db.create_exercise(user_id, "Жим лёжа", None)
    found = await exercise_mentions.find_in_text(user_id, "Добавь жим лёжа в начало")
    assert [r["id"] for r in found] == [ex_id]


@pytest.mark.asyncio
async def test_find_in_text_without_answer(fresh_db, user_id):
    assert await exercise_mentions.find_in_text(user_id, None) == []


@pytest.mark.asyncio
async def test_find_in_text_also_matches_a_catalog_template_not_yet_added(fresh_db, user_id):
    """«Из каталога на плечи бери эти: ... Жим гантелей сидя ...» should still
    get a button — the user just doesn't own that exercise yet."""
    found = await exercise_mentions.find_in_text(user_id, "Попробуй жим гантелей сидя")
    assert _names(found) == ["Жим гантелей сидя"]
    assert found[0]["is_template"]


@pytest.mark.asyncio
async def test_find_in_text_prefers_the_owned_copy_over_the_catalog_template(fresh_db, user_id):
    """Once the user has forked "Жим гантелей сидя" into their own exercises,
    mentioning it again must not also offer the read-only catalog template."""
    ex_id = await fresh_db.create_exercise(user_id, "Жим гантелей сидя", None)
    found = await exercise_mentions.find_in_text(user_id, "Попробуй жим гантелей сидя")
    assert [r["id"] for r in found] == [ex_id]
    assert not found[0]["is_template"]


def test_keyboard_puts_mentions_above_navigation():
    kb = keyboards.ai_trainer_keyboard(has_active_workout=True, exercises=[BENCH, PULLDOWN])
    rows = kb.inline_keyboard
    assert [b.callback_data for b in rows[0]] == ["ai:excard:3"]
    assert [b.callback_data for b in rows[1]] == ["ai:excard:1"]
    assert [b.callback_data for b in rows[2]] == ["ai:menu", "ai:resume_workout"]


def test_keyboard_shortens_long_labels():
    long_name = _ex(7, "Тяга", "Тяга верхнего блока к груди широким хватом · блок")
    (button,) = keyboards.ai_trainer_keyboard(exercises=[long_name]).inline_keyboard[0]
    assert len(button.text) <= keyboards.AI_MENTION_LABEL_LIMIT + 2  # эмодзи + пробел
    assert button.text.endswith("…")


def test_keyboard_without_mentions_is_unchanged():
    kb = keyboards.ai_trainer_keyboard()
    assert [b.callback_data for row in kb.inline_keyboard for b in row] == ["ai:menu"]


# ---------- paging through more mentions than fit on one screen ----------


def test_keyboard_shows_only_a_page_of_mentions_with_a_next_arrow():
    five = [_ex(i, f"Упражнение {i}") for i in range(1, 6)]
    kb = keyboards.ai_trainer_keyboard(exercises=five)
    rows = kb.inline_keyboard
    assert [b.callback_data for row in rows[:3] for b in row] == [
        "ai:excard:1", "ai:excard:2", "ai:excard:3",
    ]
    nav_row = rows[3]
    assert [b.text for b in nav_row] == [keyboards.PAGE_NEXT_TEXT()]
    assert nav_row[0].callback_data == "ai:mpage:1:1,2,3,4,5"


def test_keyboard_second_page_shows_remaining_mentions_and_a_prev_arrow():
    five = [_ex(i, f"Упражнение {i}") for i in range(1, 6)]
    kb = keyboards.ai_trainer_keyboard(exercises=five, page=1)
    rows = kb.inline_keyboard
    assert [b.callback_data for row in rows[:2] for b in row] == ["ai:excard:4", "ai:excard:5"]
    nav_row = rows[2]
    assert [b.text for b in nav_row] == [keyboards.PAGE_PREV_TEXT()]
    assert nav_row[0].callback_data == "ai:mpage:0:1,2,3,4,5"


def test_keyboard_with_few_mentions_has_no_paging_arrows():
    kb = keyboards.ai_trainer_keyboard(exercises=[BENCH, PULLDOWN])
    callback_datas = [b.callback_data for row in kb.inline_keyboard for b in row]
    assert not any(cb.startswith("ai:mpage:") for cb in callback_datas)


# ---------- catalog templates the user hasn't added yet also get a button ----------


def test_keyboard_links_a_template_mention_to_add_it_instead_of_a_card():
    template = _ex(30, "Жим гантелей сидя", is_template=True)
    (button,) = keyboards.ai_trainer_keyboard(exercises=[template]).inline_keyboard[0]
    assert button.callback_data == "ai:tpladd:30"
    assert button.text.startswith("📋")


def test_keyboard_links_an_owned_mention_straight_to_its_card():
    (button,) = keyboards.ai_trainer_keyboard(exercises=[BENCH]).inline_keyboard[0]
    assert button.callback_data == "ai:excard:3"
    assert button.text.startswith("📌")


def test_fully_named_variant_goes_first_but_the_other_stays():
    """Два «жима лёжа» с разной оснасткой: названный целиком стоит первым,
    второй остаётся кнопкой ниже — вдруг тренер имел в виду его."""
    barbell = _ex(10, "Жим лёжа", "Жим лёжа · штанга")
    dumbbells = _ex(11, "Жим лёжа", "Жим лёжа · гантели")
    found = exercise_mentions.find_mentions("Ставь жим лёжа гантели в начало", [barbell, dumbbells])
    assert [r["id"] for r in found] == [11, 10]


def test_a_common_word_that_also_names_an_exercise_is_not_linked_on_its_own():
    """Живой прогон: тренер написал «до нижней планки не хватает» (планка =
    порог, идиома) и получил кнопку на упражнение «Планка», которого в
    разговоре не было вовсе — обычное слово совпало с однословным названием."""
    plank = _ex(40, "Планка")
    found = exercise_mentions.find_mentions(
        "При весе 83 кг до нижней планки не хватает 40 г белка", [plank]
    )
    assert found == []


def test_a_multiword_name_containing_the_ambiguous_word_still_links():
    """Исключение — только на голое однословное совпадение; «Планка на локтях»
    как название по-прежнему находится."""
    plank_variant = _ex(41, "Планка на локтях")
    found = exercise_mentions.find_mentions("Замени на планка на локтях", [plank_variant])
    assert _names(found) == ["Планка на локтях"]


def test_names_with_accents_and_turkish_letters_are_found():
    """Диакритика и турецкие буквы не режут название на обрывки: «Şınav»
    раньше превращался в «nav» и не находился никогда."""
    pushup = _ex(50, "Şınav")
    raises = _ex(51, "Elevación de piernas tumbado")
    assert _names(exercise_mentions.find_mentions("Bugün şınav çek", [pushup])) == ["Şınav"]
    assert _names(exercise_mentions.find_mentions("Haz elevaciones de piernas tumbado", [raises])) == [
        "Elevación de piernas tumbado"
    ]


def test_everyday_words_on_the_athletes_language_do_not_link_the_plank():
    """«plan» и «gain» — обычные слова ответа, а не «Plancha» и «Gainage»."""
    assert exercise_mentions.find_mentions("Sigue el plan una semana más", [_ex(52, "Plancha")]) == []
    assert exercise_mentions.find_mentions("Ton gain de force est réel", [_ex(53, "Gainage")]) == []


# Обычные слова, которые расходились с коротким названием упражнения после
# общей основы и давали кнопку на упражнение, которого в ответе нет. Первое —
# из живого прогона («Вес бери такой…» → «📋 Берпи»), остальные нашёл прогон
# текстов всех каталогов против однословных имён каталога на ru/en/языке атлета.
@pytest.mark.parametrize("text, name", [
    ("Вес бери такой, чтобы последние повторы шли тяжело", "Берпи"),
    ("Бери штангу и гантели", "Берпи"),
    ("Беру твой план за основу", "Берпи"),
    ("Burn the last set out", "Burpee"),
    ("Скан дневника показал паузу", "Скакалка"),
    ("Стер старую программу", "Степпер"),
    ("Угол скамьи — тридцать градусов", "Уголок"),
    ("Trace ta progression semaine par semaine", "Tractions"),
    ("El domingo descansa", "Dominadas"),
    ("Tap the button below", "Butterfly"),
    ("Keep the abdomen tight", "Abdominal"),
    ("Não pode parar agora", "Paralelas"),
    ("Pés paralelos no chão", "Paralelas"),
    ("Step by step", "Stepper"),
    ("Bara yaklaş", "Barfiks"),
    ("Dein Lauf heute war gut", "Laufband"),
])
def test_everyday_words_sharing_a_stem_do_not_link_an_exercise(text, name):
    assert exercise_mentions.find_mentions(text, [_ex(60, name)]) == []


# Те же правила не режут настоящие формы названий: окончание после общей
# основы — гласная, «й»/«ь» или «s», и не длиннее трёх букв.
@pytest.mark.parametrize("text, name", [
    ("Сегодня три круга берпи", "Берпи"),
    ("Работай с тягой штанги", "Тяга штанги"),
    ("Возьми гантель потяжелее", "Гантели"),
    ("Пять подтягиваний подряд", "Подтягивания"),
    ("Добавь подтягиваниями", "Подтягивания"),
    ("Тяни канат к лицу", "Канаты"),
    ("Hazlo con una flexión lenta", "Flexiones"),
    ("Add a crunch at the end", "Crunches"),
    ("Five burpees to finish", "Burpee"),
    ("Do squats first", "Squat"),
    ("Barfiksi bırakma", "Barfiks"),
    ("Сделай уголок на брусьях", "Уголок"),
])
def test_real_word_forms_still_link_the_exercise(text, name):
    assert _names(exercise_mentions.find_mentions(text, [_ex(61, name)])) == [name]


@pytest.mark.asyncio
async def test_find_in_text_take_the_dumbbells_is_not_burpees(fresh_db, user_id):
    """Живой прогон: под «бери гантели» стояла кнопка «📋 Берпи» из каталога."""
    for text in ("Вес бери такой, чтобы было тяжело.", "Бери гантели по 12кг", "Бери штангу"):
        found = await exercise_mentions.find_in_text(user_id, text)
        assert "Берпи" not in [r["name"] for r in found], text
    found = await exercise_mentions.find_in_text(user_id, "В конце — три круга берпи")
    assert [r["name"] for r in found] == ["Берпи"]
