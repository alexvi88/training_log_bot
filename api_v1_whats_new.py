"""REST `/v1` для «Что нового» — реестр анонсов в whats_new.py, только приложение.

- `GET /app/whats-new` → `{announcement: {id, slides: [{id, title, text, image,
  cta: {target, label} | null}]} | null, new_features: [target],
  can_preview_whats_new: bool}`.
  `announcement` — анонс, который этому атлету показать один раз сейчас
  (`null` — уже видел, нет активного, аккаунт заведён сегодня, сборка ниже
  нужной). `new_features` — цели, у плиток которых висит «NEW» (14 дней со
  старта анонса). `?preview=1` у своих аккаунтов (`db.own_account_ids`) —
  самый свежий анонс без проверок «видел», возраста и окна (прогон
  скриншотов), у остальных молча игнорируется. `can_preview_whats_new` —
  тот же признак своего аккаунта: приложение показывает в настройках кнопку
  «Показать «Что нового»», которая зовёт `?preview=1` и отметку не ставит.
- `POST /app/whats-new/{id}/seen` → `{ok: true}`: досмотрел или закрыл —
  отметка на аккаунт, второе устройство анонс не повторит. Повтор — тот же
  ответ; неизвестный id — 404.

Тексты — на языке атлета (`users.lang`), картинки — пути медиа сервера
(`APIClient.mediaURL(path:)` в приложении).
"""

from __future__ import annotations

import datetime as dt

from starlette.requests import Request
from starlette.routing import Route

import api_v1_common as common
import db
import whats_new
from api_v1_common import JSONResponse

ApiError = common.ApiError


def _today() -> dt.date:
    return dt.datetime.now(dt.timezone.utc).date()


async def current(request: Request) -> JSONResponse:
    user_id, user = await common.authed_user(request)
    is_coach = await db.get_coach_profile(user_id) is not None
    build = whats_new.app_build(request.headers.get("x-app-version"))
    today = _today()
    can_preview = user_id in await db.own_account_ids()
    if can_preview and request.query_params.get("preview") == "1":
        picked = whats_new.preview(is_coach=is_coach)
        features = [s.cta for s in picked[1] if s.cta] if picked else []
    else:
        picked = whats_new.pick(
            today=today,
            created_at=user["created_at"],
            seen=await db.whats_new_seen_ids(user_id),
            build=build,
            is_coach=is_coach,
        )
        features = whats_new.new_features(today=today, build=build, is_coach=is_coach)
    return JSONResponse({
        "announcement": whats_new.announcement_json(*picked) if picked else None,
        "new_features": features,
        "can_preview_whats_new": can_preview,
    })


async def mark_seen(request: Request) -> JSONResponse:
    user_id = await common.authed_user_id(request)
    announcement_id = request.path_params["announcement_id"]
    if whats_new.by_id(announcement_id) is None:
        raise ApiError(404, "not_found", "no such announcement")
    await db.mark_whats_new_seen(user_id, announcement_id)
    return JSONResponse({"ok": True})


routes = [
    Route("/app/whats-new", current, methods=["GET"]),
    Route("/app/whats-new/{announcement_id}/seen", mark_seen, methods=["POST"]),
]
