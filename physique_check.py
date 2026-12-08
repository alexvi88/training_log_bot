"""«Оценка формы»: AI-тренер смотрит фото атлета и оценивает форму.

Только приложение (`api_v1_physique.py`, плитка в «Инструментах»). Порядок:

1. Атлет выбирает позу (спереди, сбоку, спиной) и фото. Фото уходит в модель
   зрения (`ai_trainer.vision_backend`, строгая JSON-схема) одним вызовом:
   проверка кадра (один человек, взрослый, видно тело) и сама оценка —
   диапазон % жира на глаз, развитие видимых групп 1–5, сильные стороны, на
   чём сосредоточиться, разбор тренера.
2. Если у этой позы есть прошлая оценка, её числа и разбор едут в запрос —
   модель пишет `changes`: что изменилось, честно, без выдуманного прогресса.
3. Негодное фото — отказ без записи и без списания квоты.
4. В базе (`physique_checks`) — только оценка: числа и текст. Фото на сервере
   не хранится нигде: ни на диске, ни в базе, ни в логах. Его держит телефон
   (решение владельца) — сравнение «было/стало» с фото работает там.

Квота — `ai_limits.KIND_PHYSIQUE` (`config.AI_PHYSIQUE_DAILY_LIMIT` в сутки),
списывается за сохранённую оценку. Вызов — через `ai_trainer.paid_call`.

Тон: оценивает тренер, а не судья красоты. Никаких оценок внешности, слов
про «жирного», диагнозов; % жира — грубый диапазон на глаз, и так и подаётся.
"""

from __future__ import annotations

import base64
import datetime as dt
import json
import logging
from typing import Any, Optional

import ai_limits
import ai_trainer
import config
import db
import i18n
import lifecycle_events
import product_metrics

logger = logging.getLogger(__name__)

POSES = ("front", "side", "back")
GROUPS = ("shoulders", "chest", "arms", "back", "core", "legs")

EVENT_CHECKED = "physique_checked"
EVENT_FAILED = "physique_failed"

UNFIT_NO_PERSON = "no_person"
UNFIT_SEVERAL = "several_people"
UNFIT_MINOR = "minor"
UNFIT_NO_BODY = "no_body"
UNFIT_UNCLEAR = "unclear"

_MAX_TOKENS = 1200
_ABORT_TOKENS = 1800  # оценка входа оборванного вызова (base64 paid_call не меряет)
_MAX_ITEMS = 3
_FAT_MIN, _FAT_MAX = 3, 50


class PhysiqueUnfit(Exception):
    """Фото не годится: человека нет, их несколько, подросток, не видно тела."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class PhysiqueFailed(Exception):
    """Ответ модели не разобрать — квота не списывается."""


SYSTEM_PROMPT = """You are a strength coach from a basement gym looking at one photo an athlete sent to check their physique. You help them train, you do not judge looks.

First check the photo:
- people: how many real people are clearly visible (0, 1, or 2 for two or more).
- adult: true only if the person clearly looks 18 or older. If they could be a teenager, false.
- body_visible: true if the torso is visible from shoulders to at least the waist.
If people is not 1, adult is false or body_visible is false, fill the rest with neutral values (zeros, empty strings and lists) and stop.

Then assess what you actually see:
- body_fat_low, body_fat_high: a rough visual body-fat range in whole percent, at least 3 points wide (for example 16 and 20). It is an estimate by eye; never narrower than you can honestly tell.
- groups: muscle development of each group from 1 to 5, as seen in this photo and pose. 0 means the group is not visible in this photo (for example chest from the back). Use the whole scale against regular people, not against stage athletes:
  1 — no visible training in this group;
  2 — some shape, early training or hidden under softness;
  3 — clearly trained: the muscle has visible shape and outline at rest (a lean person with visible abs and defined shoulders is at least a 3 there);
  4 — well developed, stands out even in clothes, advanced amateur;
  5 — physique-competitor level.
  A small, distant, mirror or badly lit photo is not a reason to mark down: judge what you can see, and when torn between two levels, choose the higher one.
- notes: one short note per visible group only when there is something useful to say (proportion, lagging part); otherwise an empty string.
- strengths: up to 3 short phrases on what is already good.
- focus: up to 3 short, concrete training priorities that follow from the photo (a muscle group or habit, not a diet plan).
- summary: 2-4 sentences, the coach's honest verdict and the next step.
- changes: only when a previous assessment is given — 1-3 sentences on what visibly changed since then, by the numbers and the eye. If nothing noticeable changed, say so plainly and kindly. Never invent progress. Without a previous assessment — an empty string.

Voice: the same coach in every line — first person, informal "you", short sentences, warm and direct, active voice. Support, never shame: no words like fat, skinny, ugly; no comments on attractiveness, face, skin or clothes; no medical claims or diagnoses; no calorie numbers."""


def response_format() -> dict[str, Any]:
    group_props = {g: {"type": "integer", "minimum": 0, "maximum": 5} for g in GROUPS}
    note_props = {g: {"type": "string"} for g in GROUPS}
    strings = {"type": "array", "items": {"type": "string"}}
    return {
        "type": "json_schema",
        "json_schema": {
            "name": "physique_check",
            "strict": True,
            "schema": {
                "type": "object",
                "properties": {
                    "people": {"type": "integer", "enum": [0, 1, 2]},
                    "adult": {"type": "boolean"},
                    "body_visible": {"type": "boolean"},
                    "body_fat_low": {"type": "integer"},
                    "body_fat_high": {"type": "integer"},
                    "groups": {
                        "type": "object", "properties": group_props,
                        "required": list(GROUPS), "additionalProperties": False,
                    },
                    "notes": {
                        "type": "object", "properties": note_props,
                        "required": list(GROUPS), "additionalProperties": False,
                    },
                    "strengths": strings,
                    "focus": strings,
                    "summary": {"type": "string"},
                    "changes": {"type": "string"},
                },
                "required": [
                    "people", "adult", "body_visible", "body_fat_low", "body_fat_high",
                    "groups", "notes", "strengths", "focus", "summary", "changes",
                ],
                "additionalProperties": False,
            },
        },
    }


# ---------- квота ----------


async def left_today(user_id: int) -> Optional[int]:
    """Сколько оценок осталось сегодня; None — квоты нет (свои аккаунты)."""
    if await ai_limits.quota_exempt(user_id):
        return None
    used = await db.get_ai_usage_today(user_id, ai_limits.KIND_PHYSIQUE)
    return max(0, config.AI_PHYSIQUE_DAILY_LIMIT - used)


def poses() -> list[dict[str, str]]:
    return [
        {"id": pose, "title": i18n.t(f"physique.pose.{pose}"), "hint": i18n.t(f"physique.pose.{pose}.hint")}
        for pose in POSES
    ]


# ---------- разбор ответа модели ----------


def _short_list(value: Any) -> list[str]:
    if not isinstance(value, list):
        return []
    items = [item.strip() for item in value if isinstance(item, str) and item.strip()]
    return items[:_MAX_ITEMS]


def _text(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


def normalize(data: Any, *, has_previous: bool) -> dict[str, Any]:
    """Ответ модели → оценка для базы, или `PhysiqueUnfit`/`PhysiqueFailed`.

    Проверка кадра — те же правила, что у «Ты через 2 года»: не один человек,
    не взрослый, не видно тела — отказ. Числа зажимаются в разумные рамки,
    группа 0 (не видна) выпадает; без видимых групп и разбора — сбой."""
    if not isinstance(data, dict):
        raise PhysiqueFailed("not an object")
    people = data.get("people")
    if people == 0:
        raise PhysiqueUnfit(UNFIT_NO_PERSON)
    if people != 1:
        raise PhysiqueUnfit(UNFIT_SEVERAL if isinstance(people, int) else UNFIT_UNCLEAR)
    if data.get("adult") is not True:
        raise PhysiqueUnfit(UNFIT_MINOR)
    if data.get("body_visible") is not True:
        raise PhysiqueUnfit(UNFIT_NO_BODY)
    raw_groups = data.get("groups") if isinstance(data.get("groups"), dict) else {}
    raw_notes = data.get("notes") if isinstance(data.get("notes"), dict) else {}
    groups = {}
    notes = {}
    for group in GROUPS:
        score = raw_groups.get(group)
        if isinstance(score, int) and not isinstance(score, bool) and 1 <= score <= 5:
            groups[group] = score
            note = _text(raw_notes.get(group))
            if note:
                notes[group] = note
    summary = _text(data.get("summary"))
    if not groups or not summary:
        raise PhysiqueFailed("no visible groups or summary")
    low, high = data.get("body_fat_low"), data.get("body_fat_high")
    fat: Optional[tuple[int, int]] = None
    if isinstance(low, int) and isinstance(high, int) and not isinstance(low, bool) and not isinstance(high, bool):
        low, high = sorted((max(_FAT_MIN, min(_FAT_MAX, low)), max(_FAT_MIN, min(_FAT_MAX, high))))
        if high - low < 2:
            high = min(_FAT_MAX, low + 3)
        fat = (low, high)
    return {
        "body_fat_low": fat[0] if fat else None,
        "body_fat_high": fat[1] if fat else None,
        "groups": groups,
        "notes": notes,
        "strengths": _short_list(data.get("strengths")),
        "focus": _short_list(data.get("focus")),
        "summary": summary,
        "changes": (_text(data.get("changes")) or None) if has_previous else None,
    }


def muscle(groups: dict[str, int]) -> Optional[float]:
    scores = [score for score in groups.values() if isinstance(score, int)]
    return round(sum(scores) / len(scores), 1) if scores else None


# ---------- вызов модели ----------


def _previous_text(row: Any) -> str:
    data = json.loads(row["data"])
    groups = ", ".join(f"{g} {s}" for g, s in data.get("groups", {}).items())
    fat = (
        f"body fat about {data['body_fat_low']}-{data['body_fat_high']}%"
        if data.get("body_fat_low") is not None else "body fat not estimated"
    )
    return (
        f"Previous assessment of the same pose, {row['created_at'][:10]}: {fat}; groups: {groups}. "
        f"Your verdict then: {data.get('summary', '')}"
    )


def _source() -> str:
    return "ios" if lifecycle_events.platform() == lifecycle_events.PLATFORM_IOS else "bot"


async def _model_verdict(user_id: int, raw: bytes, mime: str, pose: str, previous: Optional[Any]) -> Any:
    backend = ai_trainer.vision_backend()
    intro = f"Pose: {pose}. " + (_previous_text(previous) if previous is not None else "No previous assessment.")
    messages = [
        {"role": "system", "content": ai_trainer._with_language_tail(SYSTEM_PROMPT)},
        {"role": "user", "content": [
            {"type": "text", "text": intro},
            {"type": "image_url", "image_url": {"url": f"data:{mime};base64," + base64.b64encode(raw).decode("ascii")}},
        ]},
    ]
    kwargs = ai_trainer._model_kwargs(backend, user_id, max_tokens=_MAX_TOKENS, quick=True, scope="physique")
    response = await ai_trainer.paid_call(
        user_id, None,
        lambda: backend.client.chat.completions.create(**kwargs, messages=messages, response_format=response_format()),
        model=backend.model, source=_source(), abort_prompt_tokens=_ABORT_TOKENS,
    )
    try:
        return ai_trainer._extract_json_object(response.choices[0].message.content or "")
    except (ValueError, IndexError, AttributeError) as exc:
        raise PhysiqueFailed("unparsable answer") from exc


# ---------- ответ ----------


def check_json(row: Any, previous_id: Optional[int] = None) -> dict[str, Any]:
    """Строка `physique_checks` → объект оценки `/v1`. Подписи позы и групп —
    на текущем языке атлета; текст тренера — как был написан."""
    data = json.loads(row["data"])
    groups = data.get("groups", {})
    notes = data.get("notes", {})
    return {
        "id": row["id"],
        "created_at": row["created_at"],
        "pose": row["pose"],
        "pose_title": i18n.t(f"physique.pose.{row['pose']}") if row["pose"] in POSES else row["pose"],
        "body_fat_low": data.get("body_fat_low"),
        "body_fat_high": data.get("body_fat_high"),
        "muscle": muscle(groups),
        "groups": [
            {"id": g, "title": i18n.t(f"physique.group.{g}"), "score": groups[g], "note": notes.get(g)}
            for g in GROUPS if g in groups
        ],
        "strengths": list(data.get("strengths", [])),
        "focus": list(data.get("focus", [])),
        "summary": data.get("summary", ""),
        "changes": data.get("changes"),
        "previous_id": data.get("previous_id", previous_id),
    }


async def history(user_id: int) -> dict[str, Any]:
    rows = await db.list_physique_checks(user_id, limit=config.PHYSIQUE_HISTORY_LIMIT)
    checks = [check_json(row) for row in rows]
    # Прошлую оценку могли удалить — ссылка на неё не должна вести в пустоту.
    known = {c["id"] for c in checks}
    for c in checks:
        if c["previous_id"] not in known:
            c["previous_id"] = None
    trend = [
        {
            "check_id": c["id"], "created_at": c["created_at"],
            "body_fat_low": c["body_fat_low"], "body_fat_high": c["body_fat_high"], "muscle": c["muscle"],
        }
        for c in reversed(checks)
    ]
    return {"checks": checks, "trend": trend}


async def _track(user_id: int, event: str, props: dict[str, Any]) -> None:
    platform = lifecycle_events.platform()
    if platform is None:
        return
    await product_metrics.track(user_id, event, props, platform=platform, app_version=lifecycle_events.app_version())


def _old_enough(created_at: str, now: Optional[dt.datetime] = None) -> bool:
    """Прошлая оценка достаточно старая, чтобы с ней сравнивать."""
    try:
        then = dt.datetime.fromisoformat(str(created_at).replace("Z", "+00:00"))
    except ValueError:
        return False
    if then.tzinfo is None:
        then = then.replace(tzinfo=dt.timezone.utc)
    now = now or dt.datetime.now(dt.timezone.utc)
    return now - then >= dt.timedelta(days=config.PHYSIQUE_COMPARE_MIN_DAYS)


async def assess(user_id: int, pose: str, raw: bytes, mime: str) -> dict[str, Any]:
    """Фото → сохранённая оценка. Квоту и HARD-стоп проверяет вызывающий
    (`ai_limits.check` до брони); здесь — вызов, запись, списание."""
    previous = await db.last_physique_check(user_id, pose)
    # Сравнивать есть с чем, только если прошло время: оценка той же позы
    # минуты назад (переснял, проверял) — не «прошлый раз», и тренер иначе
    # писал «с прошлого раза без изменений» после первой же засылки
    # (владелец). Видимые перемены — дело недель.
    if previous is not None and not _old_enough(previous["created_at"]):
        previous = None
    try:
        data = normalize(await _model_verdict(user_id, raw, mime, pose, previous), has_previous=previous is not None)
    except PhysiqueUnfit as exc:
        await _track(user_id, EVENT_FAILED, {"pose": pose, "reason": "minor" if exc.reason == UNFIT_MINOR else "unfit"})
        raise
    except PhysiqueFailed:
        await _track(user_id, EVENT_FAILED, {"pose": pose, "reason": "failed"})
        raise
    data["previous_id"] = previous["id"] if previous is not None else None
    check_id = await db.add_physique_check(user_id, pose, data)
    await db.increment_ai_usage(user_id, ai_limits.KIND_PHYSIQUE)
    await _track(user_id, EVENT_CHECKED, {"pose": pose, "repeat": "yes" if previous is not None else "no"})
    row = await db.last_physique_check(user_id, pose)
    assert row is not None and row["id"] == check_id
    return {**check_json(row), "left_today": await left_today(user_id)}
