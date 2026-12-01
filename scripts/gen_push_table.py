"""Regenerate the trigger/text table in PUSH_IDEAS.md from push_texts.py.

Run after changing anything in push_texts.py (new variant, new category,
reworded line) so the doc never drifts from what the bot actually sends:

    python3 scripts/gen_push_table.py

Splices the generated table between the `<!-- PUSH_TABLE_START -->` and
`<!-- PUSH_TABLE_END -->` markers in PUSH_IDEAS.md, leaving the rest of the
doc untouched.
"""

import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

import push_texts  # noqa: E402

DOC_PATH = pathlib.Path(__file__).resolve().parent.parent / "PUSH_IDEAS.md"
START_MARKER = "<!-- PUSH_TABLE_START -->"
END_MARKER = "<!-- PUSH_TABLE_END -->"

# Trigger descriptions per category — kept here (not in push_texts.py) since
# they describe engagement.py's orchestration logic, not the copy itself.
TRIGGERS = {
    push_texts.STREAK_MILESTONE: "Вт (серия на понедельник), `week_streak` ∈ {4, 8, 12, 26, 52} — ровно на рубеже",
    push_texts.STREAK_AT_RISK: "Сб/вс, `week_streak >= 2`, тренировок на этой неделе — 0",
    push_texts.SKIP_3: "Ровно 3 дня с последней тренировки",
    push_texts.SKIP_5: "Ровно 5 дней с последней тренировки",
    push_texts.SKIP_7: "Ровно 7 дней с последней тренировки",
    push_texts.SKIP_10: "Ровно 10 дней с последней тренировки",
    push_texts.SKIP_14: "Ровно 14 дней с последней тренировки",
    push_texts.WIN_BACK: "`days_since_last` = 21, затем каждые 10 дней до 51-го (21, 31, 41, 51)",
    push_texts.RANK_NEAR: "Пт: до следующего звания ≤ 3 тренировок, тоннаж и частота уже закрыты",
    push_texts.PLATEAU: "Вс: тот же рабочий вес 3 тренировки подряд, каждый раз 12+ повторов",
    push_texts.WEEKLY_DIGEST: (
        "Пн утром (`WEEKLY_DIGEST_HOUR`), про прошлую неделю пн–вс; на прошлой неделе ≥ 1 тренировки; "
        "не уступает никому — вечером понедельника пуша нет"
    ),
    push_texts.NEWBIE_NUDGE: (
        "Ни одной завершённой тренировки; день 1 после регистрации, затем каждые 5 дней, до дня 30"
    ),
    push_texts.SECOND_WORKOUT: "Ровно одна завершённая тренировка, день 2 после неё (день 3 — запасной); один раз",
    push_texts.SKIP_5_NEWBIE: "Как skip_5, но дней с тренировкой меньше 5 — поддержка вместо подколки",
}

# engagement.build_daily_push()'s actual evaluation order. The five skip_*
# categories share one priority tier — engagement.py resolves them via a
# single "which exact day is it" check, not five separate competing checks.
ORDER = [
    push_texts.STREAK_MILESTONE,
    push_texts.STREAK_AT_RISK,
    push_texts.SKIP_3,
    push_texts.SKIP_5,
    push_texts.SKIP_5_NEWBIE,
    push_texts.SKIP_7,
    push_texts.SKIP_10,
    push_texts.SKIP_14,
    push_texts.WIN_BACK,
    push_texts.SECOND_WORKOUT,
    push_texts.RANK_NEAR,
    push_texts.PLATEAU,
    push_texts.WEEKLY_DIGEST,
    push_texts.NEWBIE_NUDGE,
]

RANK_BY_CATEGORY = {
    push_texts.STREAK_MILESTONE: "1",
    push_texts.STREAK_AT_RISK: "2",
    push_texts.SKIP_3: "3",
    push_texts.SKIP_5: "3",
    push_texts.SKIP_5_NEWBIE: "3",
    push_texts.SECOND_WORKOUT: "4½",
    push_texts.SKIP_7: "3",
    push_texts.SKIP_10: "3",
    push_texts.SKIP_14: "3",
    push_texts.WIN_BACK: "4",
    push_texts.RANK_NEAR: "5",
    push_texts.PLATEAU: "6",
    push_texts.WEEKLY_DIGEST: "7",
    # Not part of the priority chain above — a separate walk pool over users
    # with zero finished workouts, so it never competes with ranks 1-7.
    push_texts.NEWBIE_NUDGE: "—",
}

# Stand-ins for {placeholder} templates so the table shows readable examples.
PLACEHOLDER_EXAMPLES = {
    "{weeks}": "6 недель",
    "{days_left}": "последний день",
    "{exercise}": "Жим лёжа",
    "{tonnage}": "4.2 т",
    "{week_count}": "2 тренировки",
    "{rank}": "🔩 Работяга",
    "{missing}": "2 тренировки",
}


def render_example(template: str) -> str:
    text = template
    for placeholder, value in PLACEHOLDER_EXAMPLES.items():
        text = text.replace(placeholder, value)
    return text.replace("|", "\\|")


def build_table() -> str:
    lines = [
        "| Ранг | Категория | Триггер | Вариант | Текст пуша (пример) |",
        "|---|---|---|---|---|",
    ]
    for category in ORDER:
        label = push_texts.CATEGORY_LABELS[category]
        trigger = TRIGGERS[category]
        rank_label = RANK_BY_CATEGORY[category]
        for i, template in enumerate(push_texts.TEXTS[category], start=1):
            cat_cell = f"**{label}**" if i == 1 else ""
            trig_cell = trigger if i == 1 else ""
            rank_cell = rank_label if i == 1 else ""
            lines.append(f"| {rank_cell} | {cat_cell} | {trig_cell} | {i} | {render_example(template)} |")
    return "\n".join(lines)


def main() -> None:
    doc = DOC_PATH.read_text(encoding="utf-8")
    if START_MARKER not in doc or END_MARKER not in doc:
        raise SystemExit(f"Markers not found in {DOC_PATH} — did the doc structure change?")

    before, rest = doc.split(START_MARKER, 1)
    _, after = rest.split(END_MARKER, 1)
    doc = f"{before}{START_MARKER}\n{build_table()}\n{END_MARKER}{after}"

    DOC_PATH.write_text(doc, encoding="utf-8")
    print(f"Updated {DOC_PATH}")


if __name__ == "__main__":
    main()
