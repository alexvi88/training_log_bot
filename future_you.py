"""«Ты через год»: как атлет может выглядеть через 6, 12 и 24 месяца.

Только приложение (`api_v1_future.py`, строка в «Инструментах»). Порядок:

1. Анкета предзаполняется по дневнику (`setup`): стаж — от первой законченной
   тренировки (импорт считается), частота — среднее за 8 недель, вес — последняя
   запись, пол — из профиля. Утверждение о дневнике в тексте тренера звучит
   только когда в дневнике есть тренировки.
2. Прогноз считает `future_forecast.plan` — научная модель без модели AI.
3. По фото: модель зрения (`ai_trainer.vision_backend`, строгая схема) сначала
   проверяет кадр — один человек, взрослый, видно тело — и оценивает
   телосложение (от него зависит, сколько жира вообще есть что сбрасывать).
   Негодное фото — отказ без генерации и без списания квоты.
4. Одна генерация картиночной модели (`config.OPENAI_IMAGE_MODEL`) рисует
   сетку 2×2: сейчас, 6, 12, 24 месяца. Сервер режет её на четыре кадра.
5. Фото атлета и картинка по нему нигде не хранятся: ни на диске, ни в базе,
   ни в логах — только в ответе. Картинка готового героя (`future_heroes`) или
   рисунка без фото — в общем кэше (`future_cache`): такие же ответы получают
   её сразу, без квоты. В событиях — режим, цель, кэш и причина отказа.

Квота — `ai_limits.KIND_FUTURE` (`config.AI_FUTURE_DAILY_LIMIT` в сутки),
списывается за готовую картинку. Проверка фото и генерация — платные вызовы
через `ai_trainer.paid_call` (цена — в `cost_events`).
"""

from __future__ import annotations

import base64
import datetime as dt
import io
import logging
from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any, Optional

import openai

import ai_limits
import ai_trainer
import config
import db
import formatting
import future_cache
import future_forecast as ff
import future_heroes
import future_history
import i18n
import lifecycle_events
import product_metrics

logger = logging.getLogger(__name__)

MODE_PHOTO = "photo"
MODE_AVATAR = "avatar"
# Готовый реалистичный герой (`future_heroes`): правка его фото тем же путём,
# что и по фото атлета, а картинка — из кэша, если такую уже рисовали.
MODE_HERO = "hero"
MODES = (MODE_PHOTO, MODE_AVATAR, MODE_HERO)

EVENT_GENERATED = "future_generated"
EVENT_FAILED = "future_failed"

DIARY_WEEKS = 8
_PANEL_MONTHS = (0, 6, 12, 24)  # порядок кадров сетки: слева направо, сверху вниз
# Отступ внутрь кадра от линии сетки: белые разделители и неровный край.
_PANEL_INSET = 0.02
_JPEG_QUALITY = 85
_CHECK_MAX_TOKENS = 200
# Оценки входа на случай оборванного вызова (paid_call не меряет base64).
_CHECK_ABORT_TOKENS = 1500
_IMAGE_ABORT_TOKENS = 2500

UNFIT_NO_PERSON = "no_person"
UNFIT_SEVERAL = "several_people"
UNFIT_MINOR = "minor"
UNFIT_NO_BODY = "no_body"
UNFIT_UNCLEAR = "unclear"


class FutureUnfit(Exception):
    """Фото не годится: человека нет, их несколько, подросток, не видно тела."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class FutureRefused(Exception):
    """Картиночная модель отказалась рисовать (её модерация)."""


class FutureFailed(Exception):
    """Ответ модели не разобрать или провайдер упал — квота не списывается."""


@dataclass
class Request:
    mode: str
    goal: str
    experience: str
    age: str
    gender: Optional[str]
    weight_kg: Optional[float]
    image: Optional[tuple[bytes, str]] = None  # (байты, mime) — только photo
    build: Optional[str] = None
    skin: Optional[str] = None
    hair: Optional[str] = None
    hero_id: Optional[str] = None


# ---------- анкета ----------

_OPTION_IDS: dict[str, tuple[str, ...]] = {
    "goal": ff.GOALS,
    "experience": ff.EXPERIENCES,
    "age": (*ff.AGES, ff.AGE_UNDER_18),
    "gender": ff.GENDERS,
    "build": ff.BUILDS,
    "skin": ff.SKINS,
    "hair": ff.HAIRS,
}
# У этих групп под заголовком есть подпись.
_WITH_SUBTITLE = ("goal", "experience")


def options() -> dict[str, list[dict[str, Any]]]:
    """Варианты анкеты с подписями на языке запроса."""
    return {
        group: [
            {
                "id": option,
                "title": i18n.t(f"future.{group}.{option}"),
                "subtitle": i18n.t(f"future.{group}.{option}.note") if group in _WITH_SUBTITLE else None,
            }
            for option in ids
        ]
        for group, ids in _OPTION_IDS.items()
    }


def experience_from_first(first_started_at: Optional[str], now: Optional[dt.datetime] = None) -> Optional[str]:
    if not first_started_at:
        return None
    try:
        first = dt.datetime.fromisoformat(first_started_at.replace("Z", "+00:00"))
    except ValueError:
        return None
    if first.tzinfo is None:
        first = first.replace(tzinfo=dt.timezone.utc)
    months = ((now or dt.datetime.now(dt.timezone.utc)) - first).days / 30.4
    if months < 3:
        return "new"
    if months < 12:
        return "lt1"
    if months < 36:
        return "1to3"
    return "3plus"


async def diary(user_id: int) -> dict[str, Any]:
    """Что дневник знает для анкеты. Пусто — None, а не ноль."""
    first, recent = await db.training_cadence(user_id, weeks=DIARY_WEEKS)
    per_week = round(recent / DIARY_WEEKS, 1) if recent else None
    latest = await db.get_latest_bodyweight(user_id)
    user = await db.get_user(user_id)
    gender = user["gender"] if user is not None and user["gender"] in ff.GENDERS else None
    return {
        "experience": experience_from_first(first),
        "diary_sessions_per_week": per_week,
        # Только для сборки 182 (там ещё есть ряд «раз в неделю»).
        "sessions_per_week": max(1, min(7, round(per_week))) if per_week else None,
        "gender": gender,
        "weight_kg": round(float(latest["weight"]), 1) if latest is not None else None,
    }


async def left_today(user_id: int) -> Optional[int]:
    """Сколько картинок осталось сегодня; None — квоты нет (свои аккаунты)."""
    if await ai_limits.quota_exempt(user_id):
        return None
    used = await db.get_ai_usage_today(user_id, ai_limits.KIND_FUTURE)
    return max(0, config.AI_FUTURE_DAILY_LIMIT - used)


# ---------- проверка фото ----------

CHECK_PROMPT = """You check one photo before it is used to draw a fitness progress preview of the person in it. Fill the JSON schema:
- people: how many real people are clearly visible (0, 1 or 2 for two or more).
- adult: true only if the person clearly looks 18 or older. If they could be a teenager, false.
- body_visible: true if the torso is visible from shoulders to at least the waist.
- build: the person's current build — lean (slim, little fat), average, soft (noticeable belly), heavy (large belly). With no person, average."""


def check_format() -> dict[str, Any]:
    return {
        "type": "json_schema",
        "json_schema": {
            "name": "future_photo_check",
            "strict": True,
            "schema": {
                "type": "object",
                "properties": {
                    "people": {"type": "integer", "enum": [0, 1, 2]},
                    "adult": {"type": "boolean"},
                    "body_visible": {"type": "boolean"},
                    "build": {"type": "string", "enum": list(ff.BUILDS)},
                },
                "required": ["people", "adult", "body_visible", "build"],
                "additionalProperties": False,
            },
        },
    }


def _source() -> str:
    return "ios" if lifecycle_events.platform() == lifecycle_events.PLATFORM_IOS else "bot"


def _data_url(raw: bytes, mime: str) -> str:
    return f"data:{mime};base64," + base64.b64encode(raw).decode("ascii")


async def check_photo(user_id: int, raw: bytes, mime: str) -> str:
    """Годится ли фото; вернёт телосложение. Негодное — `FutureUnfit`."""
    backend = ai_trainer.vision_backend()
    messages = [
        {"role": "system", "content": CHECK_PROMPT},
        {"role": "user", "content": [{"type": "image_url", "image_url": {"url": _data_url(raw, mime)}}]},
    ]
    kwargs = ai_trainer._model_kwargs(backend, user_id, max_tokens=_CHECK_MAX_TOKENS, quick=True, scope="future_check")
    response = await ai_trainer.paid_call(
        user_id, None,
        lambda: backend.client.chat.completions.create(**kwargs, messages=messages, response_format=check_format()),
        model=backend.model, source=_source(), abort_prompt_tokens=_CHECK_ABORT_TOKENS,
    )
    try:
        data = ai_trainer._extract_json_object(response.choices[0].message.content or "")
    except (ValueError, IndexError, AttributeError) as exc:
        raise FutureUnfit(UNFIT_UNCLEAR) from exc
    return verdict(data)


def verdict(data: Any) -> str:
    """Разобранный ответ проверки → телосложение или `FutureUnfit`."""
    if not isinstance(data, dict):
        raise FutureUnfit(UNFIT_UNCLEAR)
    people = data.get("people")
    if people == 0:
        raise FutureUnfit(UNFIT_NO_PERSON)
    if people != 1:
        raise FutureUnfit(UNFIT_SEVERAL if isinstance(people, int) else UNFIT_UNCLEAR)
    if data.get("adult") is not True:
        raise FutureUnfit(UNFIT_MINOR)
    if data.get("body_visible") is not True:
        raise FutureUnfit(UNFIT_NO_BODY)
    build = data.get("build")
    return build if build in ff.BUILDS else ff.DEFAULT_BUILD


# ---------- генерация ----------


class _ImageResult:
    """Ответ картиночной модели с usage в форме chat-ответа: paid_call пишет
    цену по prompt/completion_tokens, а у картинок они называются input/output."""

    def __init__(self, response: Any) -> None:
        self.response = response
        usage = getattr(response, "usage", None)
        if isinstance(usage, dict):
            usage = SimpleNamespace(**usage)
        self.usage = SimpleNamespace(
            prompt_tokens=int(getattr(usage, "input_tokens", 0) or 0),
            completion_tokens=int(getattr(usage, "output_tokens", 0) or 0),
        )

    def image_bytes(self) -> bytes:
        try:
            item = self.response.data[0]
            encoded = item.b64_json if not isinstance(item, dict) else item["b64_json"]
            return base64.b64decode(encoded)
        except (AttributeError, IndexError, KeyError, TypeError, ValueError) as exc:
            raise FutureFailed("no image in the response") from exc


def _image_extra(*, edit: bool = False) -> dict[str, Any]:
    extra: dict[str, Any] = {"quality": config.OPENAI_IMAGE_QUALITY}
    # input_fidelity знает не каждая модель: на чужой — 400 на любое значение.
    if edit and config.OPENAI_IMAGE_INPUT_FIDELITY:
        extra["input_fidelity"] = config.OPENAI_IMAGE_INPUT_FIDELITY
    return extra


def _source_image(req: Request) -> Optional[tuple[bytes, str]]:
    """Что правит модель: фото атлета или кадр героя; у рисунка — ничего."""
    if req.mode == MODE_PHOTO:
        return req.image
    if req.mode == MODE_HERO and req.hero_id:
        return future_heroes.image(req.hero_id)[0], "image/jpeg"
    return None


def task(req: Request, result: ff.Plan) -> tuple[str, Optional[str]]:
    """Промпт и ключ кэша. Ключа нет у фото атлета: его картинку не храним."""
    if req.mode in (MODE_PHOTO, MODE_HERO):
        prompt = ff.photo_prompt(result)
    else:
        prompt = ff.avatar_prompt(result, age=req.age, skin=req.skin or "", hair=req.hair or "")
    if req.mode == MODE_PHOTO:
        return prompt, None
    image_sha = future_heroes.image(req.hero_id)[1] if req.mode == MODE_HERO and req.hero_id else None
    return prompt, future_cache.key(prompt=prompt, image_sha=image_sha)


async def _draw(user_id: int, req: Request, result: ff.Plan) -> bytes:
    client = ai_trainer._get_client()
    source = _source_image(req)
    if source is not None:
        raw, mime = source
        prompt = ff.photo_prompt(result)
        extension = "png" if mime == "image/png" else "webp" if mime == "image/webp" else "jpg"

        async def call() -> _ImageResult:
            response = await client.images.edit(
                model=config.OPENAI_IMAGE_MODEL,
                image=(f"photo.{extension}", raw, mime),
                prompt=prompt,
                size=config.OPENAI_IMAGE_SIZE,  # type: ignore[arg-type]
                n=1,
                extra_body=_image_extra(edit=True),
                timeout=config.FUTURE_TIMEOUT_SECONDS,
            )
            return _ImageResult(response)
    else:
        prompt = ff.avatar_prompt(result, age=req.age, skin=req.skin or "", hair=req.hair or "")

        async def call() -> _ImageResult:
            response = await client.images.generate(
                model=config.OPENAI_IMAGE_MODEL,
                prompt=prompt,
                size=config.OPENAI_IMAGE_SIZE,  # type: ignore[arg-type]
                n=1,
                extra_body=_image_extra(),
                timeout=config.FUTURE_TIMEOUT_SECONDS,
            )
            return _ImageResult(response)

    try:
        drawn = await ai_trainer.paid_call(
            user_id, None, call, model=config.OPENAI_IMAGE_MODEL, source=_source(),
            abort_prompt_tokens=_IMAGE_ABORT_TOKENS,
        )
    except openai.BadRequestError as exc:
        # Модерация провайдера: «moderation_blocked» / «safety system». Любой
        # другой 400 — наша ошибка запроса, её не выдаём за отказ модели.
        text = f"{getattr(exc, 'code', '')} {exc}".lower()
        if "moderation" in text or "safety" in text:
            raise FutureRefused(str(getattr(exc, "code", "") or "moderation")) from exc
        raise FutureFailed("bad request to the image model") from exc
    except openai.APIError as exc:
        raise FutureFailed("image model failed") from exc
    return drawn.image_bytes()


def split_grid(image: bytes) -> list[bytes]:
    """Сетка 2×2 → четыре JPEG в порядке `_PANEL_MONTHS`."""
    from PIL import Image  # Pillow приходит с matplotlib; ленивый импорт — только здесь

    try:
        picture = Image.open(io.BytesIO(image))
        picture.load()
    except Exception as exc:  # битые байты от провайдера
        raise FutureFailed("unreadable image") from exc
    picture = picture.convert("RGB")
    width, height = picture.size
    half_w, half_h = width // 2, height // 2
    inset_w, inset_h = int(half_w * _PANEL_INSET), int(half_h * _PANEL_INSET)
    panels = []
    for row in range(2):
        for col in range(2):
            box = (
                col * half_w + inset_w,
                row * half_h + inset_h,
                (col + 1) * half_w - inset_w,
                (row + 1) * half_h - inset_h,
            )
            out = io.BytesIO()
            picture.crop(box).save(out, format="JPEG", quality=_JPEG_QUALITY, optimize=True)
            panels.append(out.getvalue())
    return panels


# ---------- тексты ----------


def _amount(kg: float, unit: str) -> str:
    value = kg * config.LB_PER_KG if unit == "lb" else kg
    value = round(value * 2) / 2 if unit == "lb" else round(value, 1)
    text = formatting.format_weight(value)
    if i18n.get_lang() != "en":
        text = text.replace(".", ",")
    return text


# Разброс прогноза вокруг расчёта: один и тот же план у разных людей даёт
# разное — генетика, сон, еда, пропуски. Точное «+6,1 кг» читалось обещанием,
# диапазон «+5–8 кг» честнее (владелец, идея из разбора). Доля — с обеих
# сторон от расчёта; вилка округляется до целых (меньше 2 кг / 4 lb — до
# половинок), чтобы не было «+4,6–7,6».
_SPREAD = 0.25


def _span(kg: float, unit: str) -> str:
    value = kg * config.LB_PER_KG if unit == "lb" else kg
    step = 1.0 if value >= (4 if unit == "lb" else 2) else 0.5
    low = max(step, round(value * (1 - _SPREAD) / step) * step)
    high = max(low, round(value * (1 + _SPREAD) / step) * step)
    if high - low < step:
        return _amount(kg, unit)

    def text(v: float) -> str:
        out = formatting.format_weight(v)
        return out.replace(".", ",") if i18n.get_lang() != "en" else out

    return f"{text(low)}–{text(high)}"


def _pace_line(step: ff.Step, goal: str) -> str:
    if goal == ff.GOAL_FAT_LOSS:
        # На сушке строка — про жир, а не про темп мышц.
        if step.fat_capped:
            return i18n.t("future.line.fat_floor")
        return i18n.t("future.line.cut_fast" if step.months <= 6 else "future.line.cut_slow")
    if step.pace >= 0.99:
        return i18n.t("future.line.pace_fast")
    if step.pace >= 0.45:
        return i18n.t("future.line.pace_half")
    return i18n.t("future.line.pace_slow")


def _muscle_text(step: ff.Step, goal: str, unit: str, unit_word: str) -> Optional[str]:
    """«+4–8 кг мышц, +2–4 кг жира»: на наборе жир приходит вместе с мышцами
    (владелец: «надо прибавлять немного жира»). Одной строкой с мышцами, а не
    в поле `fat`: приложение ставит `fat` крупным заголовком — на наборе
    заголовок должен остаться про мышцы."""
    if step.muscle_kg < 0.1 or goal == ff.GOAL_FAT_LOSS:
        return None
    text = i18n.t("future.muscle", w=_span(step.muscle_kg, unit), unit=unit_word)
    if step.fat_gain_kg < 0.1:
        return text
    fat = i18n.t("future.fat_gain", w=_span(step.fat_gain_kg, unit), unit=unit_word)
    return i18n.t("future.muscle_and_fat", muscle=text, fat=fat)


def _fat_text(result: ff.Plan, step: ff.Step, unit: str, unit_word: str) -> Optional[str]:
    """«−5–8 кг жира (25% → 19%)»: на сушке процент жира — то, ради чего
    смотрят (владелец: «не пишет, сколько процент жира снижение»)."""
    if step.fat_kg < 0.1:
        return None
    text = i18n.t("future.fat", w=_span(step.fat_kg, unit), unit=unit_word)
    percent = ff.fat_percent(result, step)
    if percent is None:
        return text
    return i18n.t("future.fat_pct", fat=text, before=percent[0], after=percent[1])


def steps_json(result: ff.Plan, unit: str) -> list[dict[str, Any]]:
    unit_word = i18n.t("unit.lb" if unit == "lb" else "unit.kg")
    out: list[dict[str, Any]] = [
        {"months": 0, "label": i18n.t("future.step.0"), "muscle": None, "fat": None, "line": None},
    ]
    for step in result.steps:
        out.append({
            "months": step.months,
            "label": i18n.t(f"future.step.{step.months}"),
            # На сушке цифра мышц не пишется: смотрят на жир и его процент
            # (владелец: «почему для сушки пишем число мышц»).
            "muscle": _muscle_text(step, result.goal, unit, unit_word),
            "fat": _fat_text(result, step, unit, unit_word),
            "line": _pace_line(step, result.goal),
        })
    return out


def summary(result: ff.Plan) -> str:
    """Текст тренера: на чём держится прогноз."""
    return i18n.t(f"future.summary.{result.goal}")


# ---------- всё вместе ----------


async def _track(user_id: int, event: str, props: dict[str, Any]) -> None:
    platform = lifecycle_events.platform()
    if platform is None:
        return
    await product_metrics.track(user_id, event, props, platform=platform, app_version=lifecycle_events.app_version())


def plan_for(req: Request, known: dict[str, Any]) -> ff.Plan:
    """Прогноз запроса. У героя пол и телосложение — его; вес — атлета (ступени
    картинки от веса не зависят, а килограммы в подписи — про него)."""
    gender, build = req.gender, req.build
    if req.mode == MODE_HERO:
        found = future_heroes.hero(req.hero_id)
        if found is not None:
            gender, build = found.gender, found.build
    return ff.plan(
        goal=req.goal, experience=req.experience,
        age=req.age if req.age in ff.AGES else ff.AGES[0], gender=gender,
        weight_kg=req.weight_kg or known["weight_kg"], build=build,
    )


async def cached(user_id: int, req: Request) -> bool:
    """Есть ли уже такая картинка — тогда ни квоты, ни брони хода не нужно."""
    if req.mode == MODE_PHOTO:
        return False
    _prompt, cache_key = task(req, plan_for(req, await diary(user_id)))
    return cache_key is not None and future_cache.get(cache_key) is not None


async def generate(user_id: int, req: Request) -> dict[str, Any]:
    """Анкета → четыре кадра и прогноз. Квоту и HARD-стоп проверяет вызывающий
    (`ai_limits.check` до брони, кроме картинки из кэша); здесь — проверка
    фото, генерация или кэш, списание только за новую картинку."""
    known = await diary(user_id)
    from_cache = False
    try:
        if req.mode == MODE_PHOTO:
            if req.age == ff.AGE_UNDER_18:
                raise FutureUnfit(UNFIT_MINOR)
            assert req.image is not None
            req.build = await check_photo(user_id, *req.image)
        result = plan_for(req, known)
        _prompt, cache_key = task(req, result)
        grid = future_cache.get(cache_key) if cache_key else None
        from_cache = grid is not None
        if grid is None:
            grid = await _draw(user_id, req, result)
        panels = split_grid(grid)
        if cache_key and not from_cache:
            future_cache.put(cache_key, grid)
    except FutureUnfit as exc:
        await _track(user_id, EVENT_FAILED, {"mode": req.mode, "reason": "minor" if exc.reason == UNFIT_MINOR else "unfit"})
        raise
    except FutureRefused:
        await _track(user_id, EVENT_FAILED, {"mode": req.mode, "reason": "refused"})
        raise
    except FutureFailed:
        await _track(user_id, EVENT_FAILED, {"mode": req.mode, "reason": "failed"})
        raise
    if not from_cache:
        await db.increment_ai_usage(user_id, ai_limits.KIND_FUTURE)
    # История: у героя и рисунка — с сеткой, у фото — только анкета и числа.
    generation_id = await future_history.save(
        user_id, req, result, grid if req.mode != MODE_PHOTO else None, panels,
    )
    props = {"mode": req.mode, "goal": req.goal}
    if req.mode != MODE_PHOTO:
        props["cached"] = "yes" if from_cache else "no"
    await _track(user_id, EVENT_GENERATED, props)
    user = await db.get_user(user_id)
    unit = "lb" if user is not None and user["unit"] == "lb" else "kg"
    return {
        "id": generation_id,
        "mode": req.mode,
        "panels": [
            {"months": months, "image": _data_url(panel, "image/jpeg")}
            for months, panel in zip(_PANEL_MONTHS, panels, strict=True)
        ],
        "steps": steps_json(result, unit),
        "summary": summary(result),
        "note": i18n.t("future.note"),
        "left_today": await left_today(user_id),
    }
