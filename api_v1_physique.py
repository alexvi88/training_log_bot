"""REST `/v1` для «Оценки формы» — ядро в physique_check.py, только приложение.

- `GET /physique` → `{ai_consent, left_today, daily_limit, poses: [{id, title,
  hint}], checks: [Check], trend: [{check_id, created_at, body_fat_low,
  body_fat_high, muscle}]}`: история новыми первыми, тренд старыми первыми.
- `POST /physique` `{pose, image_data_url}` → `Check` + `left_today`.
- `DELETE /physique/{id}` → `{ok: true}`; чужая или несуществующая — 404.

`Check` — `{id, created_at, pose, pose_title, body_fat_low, body_fat_high,
muscle, groups: [{id, title, score, note}], strengths, focus, summary, changes,
previous_id}`. Фото на сервере не хранится — его держит телефон.

Ошибки: 403 `ai_consent_required`, 429 `physique_limit_exceeded` и `busy`, 422
`physique_minor` / `physique_photo_unfit`, 400 `bad_request` / `photo_too_big`,
415 `unsupported_media_type`, 504 `timeout`, 502 `assessment_failed`. Ни одна из
них квоту не тратит.
"""

from __future__ import annotations

import asyncio
import logging

from starlette.requests import Request
from starlette.routing import Route

import ai_limits
import ai_trainer
import api_v1_ai
import api_v1_common as common
import config
import db
import i18n
import physique_check
from api_v1_common import JSONResponse

logger = logging.getLogger(__name__)

ApiError = common.ApiError


async def overview(request: Request) -> JSONResponse:
    user_id = await common.authed_user_id(request)
    user = await db.get_user(user_id)
    return JSONResponse({
        "ai_consent": common.ai_consent_given(request, user),
        "left_today": await physique_check.left_today(user_id),
        "daily_limit": config.AI_PHYSIQUE_DAILY_LIMIT,
        "poses": physique_check.poses(),
        **await physique_check.history(user_id),
    })


async def assess(request: Request) -> JSONResponse:
    user_id = await common.authed_user_id(request)
    await api_v1_ai._require_ai_consent(request, user_id)
    if not ai_trainer.is_configured():
        raise ApiError(503, "not_configured", "ai trainer is not configured")
    body = await common.json_body(request)
    pose = body.get("pose")
    if pose not in physique_check.POSES:
        raise ApiError(400, "bad_request", "pose must be front, side or back", key="physique.error.pose")
    data_url = body.get("image_data_url")
    if not isinstance(data_url, str) or not data_url:
        raise ApiError(400, "bad_request", "image_data_url is required", key="physique.error.photo_required")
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
    block = await ai_limits.check(user_id, ai_limits.KIND_PHYSIQUE)
    if block is not None:
        raise ApiError(429, "physique_limit_exceeded", "daily physique limit reached", human=block.user_text)
    api_v1_ai._claim_turn_or_429(user_id, common.request_lang(request))
    try:
        payload = await asyncio.wait_for(
            physique_check.assess(user_id, pose, raw, "image/jpeg" if mime == "image/jpg" else mime),
            timeout=config.PHYSIQUE_TIMEOUT_SECONDS,
        )
    except physique_check.PhysiqueUnfit as exc:
        if exc.reason == physique_check.UNFIT_MINOR:
            raise ApiError(422, "physique_minor", "person looks under 18", key="physique.error.minor") from exc
        raise ApiError(
            422, "physique_photo_unfit", f"photo unfit: {exc.reason}", key=f"future.error.unfit.{exc.reason}",
        ) from exc
    except asyncio.TimeoutError as exc:
        raise ApiError(504, "timeout", "model did not answer in time", key="physique.error.timeout") from exc
    except ai_trainer.LimitBlocked as exc:
        raise ApiError(429, "physique_limit_exceeded", "daily physique limit reached", human=exc.block.user_text) from exc
    except physique_check.PhysiqueFailed as exc:
        logger.warning("physique check failed for user %s: %s", user_id, exc)
        raise ApiError(502, "assessment_failed", "physique assessment failed", key="physique.error.failed") from exc
    except Exception as exc:
        logger.exception("physique check crashed for user %s", user_id)
        raise ApiError(502, "assessment_failed", "physique assessment failed", key="physique.error.failed") from exc
    finally:
        api_v1_ai._busy.discard(user_id)
    return JSONResponse(payload)


async def delete(request: Request) -> JSONResponse:
    user_id = await common.authed_user_id(request)
    check_id = request.path_params["check_id"]
    if not await db.delete_physique_check(user_id, check_id):
        raise ApiError(404, "not_found", "no such physique check", key="physique.error.not_found")
    return JSONResponse({"ok": True})


routes = [
    Route("/physique", overview, methods=["GET"]),
    Route("/physique", api_v1_ai._drain_aware(assess), methods=["POST"]),
    Route("/physique/{check_id:int}", delete, methods=["DELETE"]),
]
