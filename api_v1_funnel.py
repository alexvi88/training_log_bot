"""REST `/v1/funnel` — анонимная воронка приложения ДО входа.

Зачем. Лента действий (`api_v1_activity`, `db.user_events`) пишет только
запросы вошедших: всё, что человек видел до «Войти с Apple» — слайды
онбординга, экран про уведомления, сам вход, — оставалось невидимым, и было
не понять, на каком слайде люди закрывают приложение. Здесь приложение
сообщает «эта установка дошла до шага N».

Без PII: `install_id` — случайный UUID, который приложение само завело в
UserDefaults (не IDFV, не рекламный идентификатор); после входа он нигде не
связывается с аккаунтом. Адрес клиента используется только для счётчика
частоты в памяти процесса и в базу не пишется. `lang` сводится к "ru"/"en".

Защита от спама — три слоя, по образцу остальных неавторизованных ручек
(`review_demo`, `mcp_oauth.RegisterRateLimitMiddleware` — счётчики в памяти
процесса, грубый предохранитель, рестарт переживать не обязаны):
  - тело не длиннее MAX_BODY_BYTES — у честного клиента оно в сотню байт;
  - не больше LIMIT_PER_IP запросов с адреса за WINDOW_SECONDS и не больше
    LIMIT_TOTAL со всех адресов за то же окно;
  - в базе строка на пару (установка, шаг) — `INSERT OR IGNORE` по UNIQUE,
    так что одна установка не наплодит больше строк, чем шагов в STEPS.
Шаг вне белого списка — 400: произвольные строки в базу не попадают.
"""

from __future__ import annotations

import json
import time
import uuid
from typing import Any, Optional

from starlette.requests import Request
from starlette.routing import Route

import db
import i18n
import review_demo
from api_v1_common import ApiError, JSONResponse

# Белый список шагов. Меняется вместе с приложением (FunnelTracker.swift в
# training_log_bot_ios) — новый шаг сначала сюда, иначе сервер его отвергнет.
STEPS = frozenset(
    {
        "onboarding_slide_1",
        # Слайд 1 с iOS-сборки 150 — живой пример записи (подход тапом, «+»
        # к весу), потом «Ты сейчас в зале?»: в зал или напоминание.
        "onboarding_demo_set",
        "onboarding_demo_plus",
        "onboarding_demo_gym",
        "onboarding_demo_plan",
        "onboarding_plan_set",
        "onboarding_demo_skip",
        "onboarding_slide_2",
        "onboarding_slide_3",
        "onboarding_slide_4",
        "onboarding_slide_5",
        # Шаги после пятого слайда названы по содержанию, а не по номеру:
        # экран блокировки есть только на iOS 17+, и номер «Твой пол»
        # зависит от системы. Старые сборки их не шлют — им ничего не меняется.
        "onboarding_lock_screen",
        "onboarding_import",
        "onboarding_gender",
        # Выбор на «Твой пол» при «Начать» — отдельным шагом на значение:
        # у ручки нет свойств, строка в базе — пара (установка, шаг).
        "onboarding_gender_male",
        "onboarding_gender_female",
        "onboarding_gender_none",
        "push_priming",
        "signin_shown",
        "signin_tapped",
        "signin_ok",
        # Старые сборки шлют срыв без причины; новые — шаг с причиной ниже
        # (у ручки нет свойств, причина — часть имени шага).
        "signin_failed",
        "signin_failed_server",
        "signin_failed_apple_1000",
        "signin_failed_apple_other",
        "signin_failed_token",
        # «Начать без аккаунта» (POST /v1/auth/guest): нажал → гость заведён
        # или не вышло.
        "guest_tapped",
        "guest_ok",
        "guest_failed",
    }
)

MAX_BODY_BYTES = 512
WINDOW_SECONDS = 600
# Онбординг — десяток шагов на установку; 60 за 10 минут с одного адреса
# хватает и нескольким телефонам за одним NAT оператора.
LIMIT_PER_IP = 60
LIMIT_TOTAL = 3000

_hits: dict[str, list[float]] = {}
_total: list[float] = []
_PRUNE_AT = 1024


def reset_limits() -> None:
    """Для тестов: счётчики живут в памяти процесса, а тесты — в одном процессе."""
    _hits.clear()
    _total.clear()


def _allow(ip: str, now: Optional[float] = None) -> bool:
    now = time.monotonic() if now is None else now
    start = now - WINDOW_SECONDS
    _total[:] = [t for t in _total if t > start]
    hits = [t for t in _hits.get(ip, []) if t > start]
    if len(hits) >= LIMIT_PER_IP or len(_total) >= LIMIT_TOTAL:
        _hits[ip] = hits
        return False
    hits.append(now)
    _hits[ip] = hits
    _total.append(now)
    if len(_hits) > _PRUNE_AT:
        for key in list(_hits):
            if not any(t > start for t in _hits[key]):
                del _hits[key]
    return True


def parse_install_id(value: Any) -> str:
    if not isinstance(value, str):
        raise ApiError(400, "bad_request", "install_id must be a UUID string")
    try:
        return str(uuid.UUID(value.strip()))
    except ValueError as exc:
        raise ApiError(400, "bad_request", "install_id must be a UUID string") from exc


async def log_funnel_step(request: Request) -> JSONResponse:
    """Тело: {"install_id": "<UUID>", "step": "<из STEPS>", "lang"?: "ru"|"en"|...}.
    Ответ: {"recorded": bool} — False, если эта установка уже доходила до шага."""
    request.state.lang = i18n.normalize(i18n.lang_from_accept_language(request.headers.get("accept-language")))
    if not _allow(review_demo.client_ip(request)):
        raise ApiError(429, "rate_limited", "too many funnel events, try again later")
    raw = await request.body()
    if len(raw) > MAX_BODY_BYTES:
        raise ApiError(400, "bad_request", "funnel body too large")
    try:
        body = json.loads(raw or b"null")
    except ValueError as exc:
        raise ApiError(400, "bad_request", "invalid JSON body") from exc
    if not isinstance(body, dict):
        raise ApiError(400, "bad_request", "JSON object expected")
    raw_lang = body.get("lang")
    lang = i18n.normalize(raw_lang) if isinstance(raw_lang, str) and raw_lang.strip() else None
    if lang:
        request.state.lang = lang
    install_id = parse_install_id(body.get("install_id"))
    step = body.get("step")
    if not isinstance(step, str) or step not in STEPS:
        raise ApiError(400, "bad_request", "unknown funnel step")
    recorded = await db.log_funnel_event(install_id, step, lang)
    return JSONResponse({"recorded": recorded})


routes = [
    Route("/funnel", log_funnel_step, methods=["POST"]),
]
