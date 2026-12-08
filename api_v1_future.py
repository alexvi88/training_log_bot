"""REST `/v1` для «Ты через год» — ядро в future_you.py, только приложение.

- `GET /future/setup` → `{ai_consent, left_today, daily_limit, horizons, unit,
  prefill, options}`: варианты анкеты с подписями на языке атлета и
  предзаполнение по дневнику (стаж, частота за 8 недель, пол, вес).
- `POST /future` `{mode, goal, experience, age, gender,
  weight_kg?, image_data_url? (photo) | build, skin, hair (avatar) | hero_id
  (hero)}` →
  `{mode, panels: [{months, image}], steps: [{months, label, muscle, fat,
  line}], summary, note, left_today, id}`. Четыре кадра (0, 3, 6, 12 месяцев) —
  JPEG data: URL. `id` — строка истории (`future_history`): у героя и рисунка
  сервер хранит сетку, у фото — только анкету и прогноз числами.
- `GET /future/history` → `{items: [{id, created_at, mode, goal, label, muscle,
  fat, thumb}]}` — новые первыми, `thumb` — миниатюра кадра «1 год» (у фото
  `null`: кадры на телефоне).
- `GET /future/history/{id}` → форма ответа `POST /future` плюс `created_at`;
  у фото `panels` пусты. `DELETE /future/history/{id}` → `{ok}`. Чужая или
  удалённая — 404 `future_not_found`.

Ошибки: 403 `ai_consent_required` (то же согласие, что у тренера), 429
`future_limit_exceeded` (текст лимита) и `busy`, 422 `future_minor` (фото —
только с 18), `future_photo_unfit` (на фото не один взрослый человек или не
видно тела), `future_refused` (модерация провайдера), 400 `photo_too_big`, 415
`unsupported_media_type`, 504 `timeout`, 502 `generation_failed`. Ни одна из
них квоту не тратит.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any, Optional

from starlette.requests import Request
from starlette.routing import Route

import ai_limits
import ai_trainer
import api_v1_ai
import api_v1_common as common
import config
import db
import future_forecast as ff
import future_heroes
import future_history
import future_you
import i18n
from api_v1_common import JSONResponse

logger = logging.getLogger(__name__)

ApiError = common.ApiError


async def setup(request: Request) -> JSONResponse:
    user_id = await common.authed_user_id(request)
    user = await db.get_user(user_id)
    known = await future_you.diary(user_id)
    return JSONResponse({
        "ai_consent": common.ai_consent_given(request, user),
        "left_today": await future_you.left_today(user_id),
        "daily_limit": config.AI_FUTURE_DAILY_LIMIT,
        "horizons": list(ff.HORIZONS),
        "unit": "lb" if user is not None and user["unit"] == "lb" else "kg",
        "prefill": {
            "goal": None,
            "experience": known["experience"],
            "sessions_per_week": known["sessions_per_week"],
            "diary_sessions_per_week": known["diary_sessions_per_week"],
            "gender": known["gender"],
            "age": None,
            "weight_kg": known["weight_kg"],
        },
        "options": future_you.options(),
        # Готовые герои: пол — чтобы приложение показало своих, телосложение —
        # для подписи. Пусто, пока кадров нет: тогда рисунок по выбору.
        "heroes": [
            {"id": h.id, "gender": h.gender, "build": h.build, "muscle": h.muscle,
             "thumb": future_heroes.thumb_url(h.id), "image": future_heroes.image_url(h.id)}
            for h in future_heroes.heroes()
        ],
    })


def _choice(body: dict[str, Any], field: str, allowed: tuple[str, ...]) -> str:
    value = body.get(field)
    if not isinstance(value, str) or value not in allowed:
        raise ApiError(400, "bad_request", f"{field} must be one of {', '.join(allowed)}", key="future.error.form")
    return value


def _weight(value: Any) -> Optional[float]:
    if value is None or isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value) if 30 <= value <= 300 else None


def parse(body: dict[str, Any]) -> future_you.Request:
    """Тело `POST /future` → запрос ядра; негодное — 400 с текстом тренера."""
    mode = _choice(body, "mode", future_you.MODES)
    # `sessions_per_week` больше не спрашиваем: прогноз — для правильных
    # тренировок. Сборка 182 его ещё шлёт — поле молча пропускается.
    gender = body.get("gender")
    req = future_you.Request(
        mode=mode,
        goal=_choice(body, "goal", ff.GOALS),
        experience=_choice(body, "experience", ff.EXPERIENCES),
        age=_choice(body, "age", (*ff.AGES, ff.AGE_UNDER_18)),
        gender=gender if gender in ff.GENDERS else None,
        weight_kg=_weight(body.get("weight_kg")),
    )
    if mode == future_you.MODE_PHOTO:
        if req.age == ff.AGE_UNDER_18:
            raise ApiError(422, "future_minor", "photo mode is 18+", key="future.error.minor")
        data_url = body.get("image_data_url")
        if not isinstance(data_url, str) or not data_url:
            raise ApiError(400, "bad_request", "image_data_url is required", key="future.error.photo_required")
        raw, mime, _ext = common.decode_data_url(
            data_url,
            api_v1_ai.IMAGE_EXTENSION_BY_MIME,
            field="image_data_url",
            max_bytes=api_v1_ai.MAX_IMAGE_BYTES,
            too_big_error=(
                400, "photo_too_big",
                i18n.t("ai.screen.photo_too_big", mb=api_v1_ai.MAX_IMAGE_BYTES // (1024 * 1024)),
            ),
        )
        req.image = (raw, "image/jpeg" if mime == "image/jpg" else mime)
    elif mode == future_you.MODE_HERO:
        # Взрослый герой с прогнозом взрослого — не для подростка: ему рисунок.
        if req.age == ff.AGE_UNDER_18:
            raise ApiError(422, "future_minor", "hero mode is 18+", key="future.error.minor_hero")
        hero = future_heroes.hero(body.get("hero_id"))
        if hero is None:
            raise ApiError(400, "bad_request", "unknown hero_id", key="future.error.form")
        req.hero_id = hero.id
        req.gender = hero.gender
    else:
        req.build = _choice(body, "build", ff.BUILDS)
        # Кожа и волосы — по желанию: не выбрал — рисунок берёт средние.
        req.skin = _choice(body, "skin", ff.SKINS) if body.get("skin") is not None else None
        req.hair = _choice(body, "hair", ff.HAIRS) if body.get("hair") is not None else None
    return req


async def generate(request: Request) -> JSONResponse:
    user_id = await common.authed_user_id(request)
    await api_v1_ai._require_ai_consent(request, user_id)
    if not ai_trainer.is_configured():
        raise ApiError(503, "not_configured", "ai trainer is not configured")
    req = parse(await common.json_body(request))
    # Картинка из кэша (герой или рисунок, такую уже рисовали) — бесплатна:
    # ни квоты, ни потолка по деньгам, ни брони хода.
    if not await future_you.cached(user_id, req):
        block = await ai_limits.check(user_id, ai_limits.KIND_FUTURE)
        if block is not None:
            raise ApiError(429, "future_limit_exceeded", "daily future limit reached", human=block.user_text)
    lang = common.request_lang(request)
    api_v1_ai._claim_turn_or_429(user_id, lang)
    try:
        payload = await asyncio.wait_for(
            future_you.generate(user_id, req), timeout=config.FUTURE_TIMEOUT_SECONDS + 20,
        )
    except future_you.FutureUnfit as exc:
        if exc.reason == future_you.UNFIT_MINOR:
            raise ApiError(422, "future_minor", "person looks under 18", key="future.error.minor_photo") from exc
        raise ApiError(
            422, "future_photo_unfit", f"photo unfit: {exc.reason}", key=f"future.error.unfit.{exc.reason}",
        ) from exc
    except future_you.FutureRefused as exc:
        raise ApiError(422, "future_refused", "image model refused", key="future.error.refused") from exc
    except asyncio.TimeoutError as exc:
        raise ApiError(504, "timeout", "image model did not answer in time", key="future.error.timeout") from exc
    except ai_trainer.LimitBlocked as exc:
        raise ApiError(429, "future_limit_exceeded", "daily future limit reached", human=exc.block.user_text) from exc
    except future_you.FutureFailed as exc:
        logger.warning("future generation failed for user %s: %s", user_id, exc)
        raise ApiError(502, "generation_failed", "image generation failed", key="future.error.failed") from exc
    except Exception as exc:
        logger.exception("future generation crashed for user %s", user_id)
        raise ApiError(502, "generation_failed", "image generation failed", key="future.error.failed") from exc
    finally:
        api_v1_ai._busy.discard(user_id)
    return JSONResponse(payload)


async def history(request: Request) -> JSONResponse:
    user_id = await common.authed_user_id(request)
    return JSONResponse({"items": await future_history.items(user_id)})


def _generation_id(request: Request) -> int:
    return int(request.path_params["generation_id"])


async def history_detail(request: Request) -> JSONResponse:
    user_id = await common.authed_user_id(request)
    found = await future_history.detail(user_id, _generation_id(request))
    if found is None:
        raise ApiError(404, "future_not_found", "no such generation", key="future.error.not_found")
    return JSONResponse(found)


async def history_delete(request: Request) -> JSONResponse:
    user_id = await common.authed_user_id(request)
    if not await future_history.delete(user_id, _generation_id(request)):
        raise ApiError(404, "future_not_found", "no such generation", key="future.error.not_found")
    return JSONResponse({"ok": True})


routes = [
    Route("/future/setup", setup, methods=["GET"]),
    Route("/future/history", history, methods=["GET"]),
    Route("/future/history/{generation_id:int}", history_detail, methods=["GET"]),
    Route("/future/history/{generation_id:int}", history_delete, methods=["DELETE"]),
    Route("/future", api_v1_ai._drain_aware(generate), methods=["POST"]),
]
