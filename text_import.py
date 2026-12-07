"""Импорт истории из произвольного текста: заметки в телефоне, выгрузка чата,
переписанная тетрадь — во что угодно, где человек годами писал «жим 100 8».

Главный конкурент дневника — не другое приложение, а заметки: туда уходят
те, кто бросил трекер, и оттуда не забрать историю ни одним импортом (у Hevy,
например, импорт понимает только файл Strong). Формата у заметок нет, поэтому
разбирает их модель — но только до уровня строк «дата, упражнение, вес,
повторы» (у кардио — «время, дистанция»). Дальше текст превращается в обычный CSV (`rows_to_csv`) и идёт тем
же путём, что файл Hevy/Strong: предпросмотр, дубли, сопоставление названий с
каталогом, потолки веса и повторов — всё из handlers/csv_import.py, второй
реализации импорта нет. Модель ничего не пишет в базу: её ответ — только
черновик CSV, который человек сначала видит в предпросмотре.

Текст режется на куски по строкам (`_chunks`): длинную историю одним вызовом
не разобрать — ответ упирается в max_tokens и обрезается посреди JSON. Куски
идут модели параллельно (`_PARALLEL`), иначе год заметок разбирался бы
минутами и упирался в таймаут запроса. Заголовок дня при этом мог остаться в
прошлом куске, а подходы под ним — уехать в следующий: модель отдаёт такие
подходы без даты, и дату им проставляет `_stitch_dates` уже после ответа — по
последнему датированному подходу выше по тексту.

Промпт — по-английски и без кириллицы намеренно: модуль в
i18n_coverage.LOCALIZED, а заметки на любом языке модель читает и так.

Порядок в числовой дате (`numeric_date_order`) зависит от языка атлета:
«03/12» у американца — 12 марта, у нас — 3 декабря, и сама одна такая дата
ничего не доказывает. Подсказка едет полем в сообщении пользователя, а не в
системном промпте: промпт — общий для всех кэшируемый префикс, и две его
версии по языку поделили бы кэш пополам.
"""

from __future__ import annotations

import asyncio
import csv
import datetime as dt
import io
import json
import logging
import re
from dataclasses import dataclass, field
from typing import Any, Optional

import ai_limits
import ai_trainer
import config
import db
import i18n
import parser

logger = logging.getLogger(__name__)

# Потолок входа. Год заметок «жим 100 8» по три тренировки в неделю — порядка
# 20–30 тысяч символов; больше за раз не разбираем, чтобы один запрос не стоил
# как неделя вопросов тренеру. Кто пишет подробнее — пришлёт частями.
MAX_TEXT_CHARS = 30_000
# Кусок на один вызов модели. Ответ — примерно строка JSON на подход, и
# кусок такого размера с запасом укладывается в _MAX_OUTPUT_TOKENS.
CHUNK_CHARS = 5_000
_MAX_OUTPUT_TOKENS = 12_000
# Сколько кусков разбирается одновременно: весь потолок текста — два захода.
_PARALLEL = 3

_SCHEMA = {
    "type": "json_schema",
    "json_schema": {
        "name": "workout_sets_from_notes",
        "strict": True,
        "schema": {
            "type": "object",
            "properties": {
                "sets": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "date": {"type": ["string", "null"]},
                            "exercise": {"type": "string"},
                            "weight": {"type": "number"},
                            "unit": {"type": "string", "enum": ["kg", "lb", "unknown"]},
                            "reps": {"type": "integer"},
                            "note": {"type": ["string", "null"]},
                            # Кардио-строка («бег 5 км 28 мин»): время в
                            # секундах и дистанция в метрах; у силового
                            # подхода обе null.
                            "duration_sec": {"type": ["integer", "null"]},
                            "distance_m": {"type": ["number", "null"]},
                        },
                        "required": [
                            "date", "exercise", "weight", "unit", "reps", "note", "duration_sec", "distance_m",
                        ],
                        "additionalProperties": False,
                    },
                },
                "skipped": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "text": {"type": "string"},
                            "reason": {
                                "type": "string",
                                "enum": ["cardio", "warmup", "duration_only", "unparsed"],
                            },
                        },
                        "required": ["text", "reason"],
                        "additionalProperties": False,
                    },
                },
            },
            "required": ["sets", "skipped"],
            "additionalProperties": False,
        },
    },
}

_SYSTEM_PROMPT = """You convert a lifter's free-form training notes into a flat list of sets.

The notes can be in any language (very often Russian), copied from a phone notes app, a chat, a spreadsheet or a paper notebook. There is no fixed format. Typical shapes:
- a date line followed by exercises: "12.03" / "March 12" / "Mon 12/03/24", or a month name in the notes' language;
- "bench 100 8" or "bench 100x8" = one set of 8 reps with 100;
- "squat 100x5x3" or "squat 3x5 100" = three sets of 5 reps with 100;
- "100 8, 105 6, 110 4" or "100/8 105/6" = several sets of the same exercise;
- "pull-ups 10 10 8" with no weight = bodyweight sets, weight 0;
- "+20 x 8" on a bodyweight exercise = 20 extra weight;
- a set line without an exercise name continues the previous exercise.

Rules:
- Output one item per set, in the order the sets appear. Expand "NxM" set counts into N separate items.
- "date": ISO YYYY-MM-DD of the workout the set belongs to. A set inherits the most recent date above it. Sets that come before the first date in this piece get null: the piece may be cut out of longer notes, and their date is further up. Never invent a date that the notes do not imply.
- Dates without a year: choose the year so that the date is not after "today" and the notes stay in chronological order (notes usually go oldest to newest or newest to oldest — keep whichever the text shows). Numeric dates without a month name (03.04, 03/04, 03-04) follow "numeric_date_order" from the input: "day.month" or "month/day". Read them the other way only when the notes prove it, e.g. a number above 12 in the position of the month. A month written as a word ("Mar 12", "12 March") is never ambiguous.
- "exercise": the exercise name exactly as the lifter wrote it (fix only obvious typos and letter case), in the lifter's language. Do not translate, do not rename to a canonical name.
- "weight": the load as a number. "unit": "kg" or "lb" if the notes say so (kg, lb, lbs or the same words in the notes' language), otherwise "unknown".
- "reps": a positive integer.
- "note": a short remark the lifter attached to this set or exercise ("last one was hard", "felt easy", "belt"), in the lifter's words; null when there is none. Never put the weight or reps there.
- "duration_sec" and "distance_m": null for every strength set.
- Cardio is an item too: running, treadmill, walking, cycling or a bike, elliptical, rowing, jump rope, swimming and the like, with a time. Examples: "run 5 km 28 min", "treadmill 20 minutes", "bike 40 min", "rowing 2000 m 8:30", "elliptical 1h". For a cardio item: "exercise" as written, "weight": 0, "unit": "unknown", "reps": 0, "duration_sec": the time in seconds (28 min = 1680, 1h 05 = 3900, "28:30" = 1710), "distance_m": the distance in meters (5 km = 5000, 3 miles = 4828, 2000 m = 2000) or null when the line has no distance. One item per cardio line; several intervals written separately are separate items.
- Do not turn into sets anything that is not a set with reps or cardio with a time: distances without a time, planks in seconds, body measurements, food, comments, plans for the future, warm-up sets marked as warm-up. Every training line you skip goes to "skipped" with the line as written and a reason: "cardio" (cardio with a distance but no time), "duration_only" (only a time on a non-cardio exercise, e.g. a plank or a stretch), "warmup" (marked as warm-up), "unparsed" (looks like training but you cannot read weight and reps from it). Dates, headings, food and plain chat are not training lines — do not list them.
- If the piece contains no sets at all, return {"sets": [], "skipped": [...]}.
"""


@dataclass
class ExtractResult:
    rows: list[dict] = field(default_factory=list)
    # Подходы, для которых в тексте не нашлось даты: в CSV их не положить,
    # но человеку стоит сказать, что они были, а не терять их молча.
    undated: int = 0
    # Строки тренировки, которые модель сознательно не превратила в подходы
    # (кардио, на время, разминка, непонятное): [{"text", "reason"}] — в
    # отчёт импорта, а не молча в никуда.
    skipped: list[dict] = field(default_factory=list)


def numeric_date_order(lang: Optional[str]) -> str:
    """Как по умолчанию читать «03/12» без названия месяца: по-английски —
    месяц/день (американский порядок), по-русски — день.месяц."""
    return "month/day" if i18n.normalize(lang) == "en" else "day.month"


def _chunks(text: str, limit: Optional[int] = None) -> list[str]:
    """Куски не длиннее limit (по умолчанию CHUNK_CHARS), разрезанные только
    по границам строк; строка длиннее limit сама по себе — отдельный кусок
    (резать посреди строки значит разорвать подход на вес и повторы)."""
    limit = limit or CHUNK_CHARS
    pieces: list[str] = []
    current: list[str] = []
    size = 0
    for line in text.splitlines():
        if current and size + len(line) + 1 > limit:
            pieces.append("\n".join(current))
            current, size = [], 0
        current.append(line)
        size += len(line) + 1
    if current and any(s.strip() for s in current):
        pieces.append("\n".join(current))
    return [p for p in pieces if p.strip()]


def _valid_date(raw: Any, today: dt.date) -> Optional[str]:
    if not isinstance(raw, str):
        return None
    try:
        day = dt.date.fromisoformat(raw.strip()[:10])
    except ValueError:
        return None
    if day > today:
        return None
    return day.isoformat()


def _clean_rows(raw_sets: Any, today: dt.date) -> tuple[list[dict], int]:
    """Ответ модели → строки с проверенными полями. Модель отвечает по схеме,
    но схема — не гарантия смысла: дата в будущем, отрицательный вес или
    пустое имя отбрасываются здесь, а вес/повторы за пределами потолков
    разбор CSV отклонит сам с номером строки. `date: None` остаётся — это
    подход до первой даты куска, его дату проставит `_stitch_dates`."""
    rows: list[dict] = []
    undated = 0
    if not isinstance(raw_sets, list):
        return rows, undated
    for item in raw_sets:
        if not isinstance(item, dict):
            continue
        name = item.get("exercise")
        weight = item.get("weight")
        reps = item.get("reps")
        if not isinstance(name, str) or not name.strip():
            continue
        cardio = _cardio_fields(item)
        if cardio is None:
            if isinstance(weight, bool) or not isinstance(weight, (int, float)) or weight < 0:
                continue
            if isinstance(reps, bool) or not isinstance(reps, int) or reps <= 0:
                continue
        raw_date = item.get("date")
        date = _valid_date(raw_date, today)
        if date is None and raw_date is not None:
            # Дата была, но битая или в будущем — не «унаследовать выше»,
            # а честно неизвестна.
            undated += 1
            continue
        unit = item.get("unit")
        note = item.get("note")
        rows.append({
            "date": date,
            "exercise": " ".join(name.split()),
            "weight": 0.0 if cardio else float(weight),
            "unit": None if cardio else (unit if unit in ("kg", "lb") else None),
            "reps": 0 if cardio else reps,
            "note": " ".join(note.split())[:200] if isinstance(note, str) and note.strip() else None,
            "duration_sec": cardio[0] if cardio else None,
            "distance_m": cardio[1] if cardio else None,
        })
    return rows, undated


def _cardio_fields(item: dict) -> Optional[tuple[int, Optional[float]]]:
    """(секунды, метры или None) у кардио-строки из ответа модели, иначе None.
    Время больше суток — не кардио, а сбой; дистанция за потолком или
    кривая — просто без дистанции (время дороже)."""
    seconds = item.get("duration_sec")
    if isinstance(seconds, bool) or not isinstance(seconds, (int, float)):
        return None
    seconds = int(round(seconds))
    if seconds <= 0 or seconds > parser.CARDIO_MAX_SECONDS:
        return None
    distance = item.get("distance_m")
    if isinstance(distance, bool) or not isinstance(distance, (int, float)) or not 0 < distance <= parser.CARDIO_MAX_METERS:
        distance = None
    return seconds, (round(float(distance), 1) if distance is not None else None)


_SKIP_REASONS = ("cardio", "warmup", "duration_only", "unparsed")


def _clean_skipped(raw: Any) -> list[dict]:
    out = []
    if not isinstance(raw, list):
        return out
    for item in raw:
        if not isinstance(item, dict):
            continue
        text, reason = item.get("text"), item.get("reason")
        if isinstance(text, str) and text.strip() and reason in _SKIP_REASONS:
            out.append({"text": " ".join(text.split())[:80], "reason": reason})
    return out


async def _extract_chunk(
    user_id: int, piece: str, today: dt.date, date_order: str
) -> tuple[list[dict], int, list[dict]]:
    backend = ai_trainer.luna_backend()
    payload = {"today": today.isoformat(), "numeric_date_order": date_order, "notes": piece}
    response = await ai_trainer.paid_call(
        user_id,
        None,
        lambda: backend.client.chat.completions.create(
            # Строгая схема — structured outputs OpenAI (strict: true, все поля
            # required, additionalProperties: false — см. _SCHEMA).
            **ai_trainer._model_kwargs(
                backend, user_id, max_tokens=_MAX_OUTPUT_TOKENS, quick=True, scope="text_import"
            ),
            response_format=_SCHEMA,
            messages=[
                # Промпт первым и неизменным: он одинаковый у всех кусков и
                # всех людей, и такой префикс попадает в кэш провайдера.
                # Всё, что зависит от атлета (сегодня, порядок дат), — только
                # в сообщении пользователя ниже.
                {"role": "system", "content": _SYSTEM_PROMPT},
                {"role": "user", "content": json.dumps(payload, ensure_ascii=False)},
            ],
        ),
        source="ios",
    )
    try:
        data = ai_trainer._extract_json_object(response.choices[0].message.content or "")
    except (ValueError, IndexError, AttributeError):
        logger.warning("text import: unparsable model response for user %s", user_id)
        return [], 0, []
    if not isinstance(data, dict):
        return [], 0, []
    rows, undated = _clean_rows(data.get("sets"), today)
    return rows, undated, _clean_skipped(data.get("skipped"))


def _stitch_dates(rows: list[dict]) -> tuple[list[dict], int]:
    """Подходы без даты (они шли в куске до первого заголовка дня) получают
    дату последнего датированного подхода выше по тексту. Выше ничего нет —
    это и есть подходы без даты, их только считаем."""
    stitched: list[dict] = []
    undated = 0
    carry: Optional[str] = None
    for row in rows:
        if row["date"] is None:
            if carry is None:
                undated += 1
                continue
            row = {**row, "date": carry}
        carry = row["date"]
        stitched.append(row)
    return stitched, undated


async def extract_sets(
    user_id: int, text: str, today: dt.date, lang: Optional[str] = None
) -> ExtractResult:
    """Текст заметок → подходы с датами. Кусок, на котором модель ответила
    мусором, просто ничего не добавляет; исключение сети/провайдера летит
    наверх — ручка отвечает на него 502, а не наполовину пустым импортом.
    `lang` — язык атлета (users.lang), от него порядок числовых дат; None —
    язык текущего запроса (i18n.get_lang() в момент вызова)."""
    # Личная суточная квота разборов текста (ai_limits.KIND_IMPORT) и HARD-стоп
    # по деньгам — один раз на весь текст, а не на кусок: платных вызовов тут
    # столько, сколько кусков, и без квоты одно и то же можно гонять кругами.
    # Отказ — ai_trainer.LimitBlocked, его показывает вызывающая сторона.
    block = await ai_limits.check(user_id, ai_limits.KIND_IMPORT)
    if block is not None and not block.preview:
        raise ai_trainer.LimitBlocked(block)
    gate = asyncio.Semaphore(_PARALLEL)
    date_order = numeric_date_order(lang if lang is not None else i18n.get_lang())

    async def one(piece: str) -> tuple[list[dict], int, list[dict]]:
        async with gate:
            return await _extract_chunk(user_id, piece, today, date_order)

    answers = await asyncio.gather(*(one(piece) for piece in _chunks(text)))
    # Единица квоты — после ответа провайдера, одна на весь текстовый импорт.
    await db.increment_ai_usage(user_id, ai_limits.KIND_IMPORT)
    rows = [row for chunk_rows, _, _ in answers for row in chunk_rows]
    stitched, undated = _stitch_dates(rows)
    return ExtractResult(
        rows=stitched,
        undated=undated + sum(bad for _, bad, _ in answers),
        skipped=[item for _, _, skipped in answers for item in skipped],
    )


def _format_weight(value: float) -> str:
    rounded = round(value, 2)
    if rounded == int(rounded):
        return str(int(rounded))
    return f"{rounded:.2f}".rstrip("0").rstrip(".")


def rows_to_csv(rows: list[dict], account_unit: str) -> str:
    """Подходы → CSV, который разбор импорта читает как файл Hevy/Strong.

    Единица веса — честно в заголовке колонки (weight_kg / weight_lbs): если
    все помеченные подходы в заметках в одной единице, вес идёт в ней как
    есть, а разбор (handlers.csv_import._weight_factor) переведёт его в
    единицу аккаунта ровно один раз. Раньше фунты пересчитывались уже здесь и
    уходили колонкой без единицы, и переключатель «кг | lb» в предпросмотре
    приложения пересчитывал их второй раз. Смесь единиц (или без единиц вовсе)
    — в единице аккаунта, с её же меткой в заголовке.

    Порядок строк — порядок дат, внутри дня — порядок записи. Заметка к
    подходу («последний тяжело») — колонкой notes, её разбор положит к
    упражнению этой тренировки."""
    # Кардио (время и дистанция) единицы веса не несёт и выбор не сдвигает.
    units = {row.get("unit") for row in rows if row.get("duration_sec") is None}
    file_unit = units.pop() if len(units) == 1 and None not in units else account_unit
    ordered = sorted(enumerate(rows), key=lambda pair: (pair[1]["date"], pair[0]))
    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\n")
    weight_header = "weight_lbs" if file_unit == "lb" else "weight_kg"
    # duration_sec/distance_m — те же колонки, что у полного архива
    # (full_export.py): разбор импорта читает строку с duration_sec как
    # кардио-подход, в том числе без дистанции.
    writer.writerow(["date", "exercise", weight_header, "reps", "notes", "duration_sec", "distance_m"])
    for _, row in ordered:
        if row.get("duration_sec") is not None:
            distance = row.get("distance_m")
            writer.writerow([
                row["date"], row["exercise"], "0", "0", row.get("note") or "",
                row["duration_sec"], _format_weight(distance) if distance else "",
            ])
            continue
        weight = row["weight"]
        unit = row.get("unit") or account_unit
        if unit == "lb" and file_unit == "kg":
            weight = weight / config.LB_PER_KG
        elif unit == "kg" and file_unit == "lb":
            weight = weight * config.LB_PER_KG
        writer.writerow([
            row["date"], row["exercise"], _format_weight(weight), row["reps"], row.get("note") or "", "", "",
        ])
    return buf.getvalue()


# Числовая дата без названия месяца: «03/09», «03.09.2026», «3-9-26».
_NUMERIC_DATE_RE = re.compile(r"(?<![\d.,/-])(\d{1,2})[./-](\d{1,2})(?:[./-](\d{2,4}))?(?![\d.,/-]*\d)")


def date_warnings(text: str, lang: Optional[str] = None) -> list[dict]:
    """Предупреждение, если в заметках есть даты, читаемые двумя способами
    («03/09» — 3 сентября или 9 марта), а сами заметки порядок не доказали
    (число больше 12 на месте месяца). Называет, как прочитано —
    numeric_date_order по языку атлета: [{"code": "ambiguous_date",
    "message"}] на языке текущего запроса, или []."""
    order = numeric_date_order(lang if lang is not None else i18n.get_lang())
    ambiguous = None
    day_first_proven = month_first_proven = False
    for line in text.splitlines():
        for match in _NUMERIC_DATE_RE.finditer(line):
            a, b = int(match.group(1)), int(match.group(2))
            if not (1 <= a <= 31 and 1 <= b <= 31):
                continue
            if a > 12 and b <= 12:
                day_first_proven = True
            elif b > 12 and a <= 12:
                month_first_proven = True
            elif a <= 12 and b <= 12 and a != b and ambiguous is None:
                ambiguous = (match.group(0), a, b)
    if ambiguous is None or day_first_proven or month_first_proven:
        return []
    raw, a, b = ambiguous
    day, month = (a, b) if order == "day.month" else (b, a)
    month_name = i18n.t("date.month_gen", m=_MONTH_KEYS[month - 1])
    return [{
        "code": "ambiguous_date",
        "message": i18n.t(
            "import.warning.ambiguous_date",
            example=raw, date=i18n.t("date.day_month", day=day, month=month_name),
        ),
    }]


_MONTH_KEYS = ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec")
