"""REST-слой `/v1` для iOS-клиента (training_log_bot_ios).

Тот же приём, что у mcp_server.py: это транспорт поверх db.py, а не вторая
реализация бизнес-логики. Отличие от MCP — пишущих эндпоинтов тут много
(логирование подхода — основной сценарий приложения), поэтому у каждого
свой маршрут, а не общий execute_tool.

Аутентификация — отдельный токен (`db.api_tokens`), не mcp_tokens: это разные
клиенты одного человека, и перевыпуск одного не должен разлогинивать другой.
Связка аккаунта делается кодом, который бот показывает по запросу
(`db.issue_oauth_link_code`) — тот же код связывания, что и у OAuth, только
без веб-страницы согласия: клиент обменивает его на токен напрямую
(`db.consume_link_code`).

Транспорт — Starlette (уже тянется как зависимость mcp), без lifespan: у
приложения нет собственного состояния для запуска/остановки, соединение с
базой держит db.py.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import functools
import html
import json
import logging
import re
import sqlite3
import time
from typing import Any, Optional

from starlette.applications import Starlette
from starlette.exceptions import HTTPException
from starlette.middleware import Middleware
from starlette.middleware.gzip import GZipMiddleware
from starlette.requests import ClientDisconnect, Request
from starlette.routing import Route

import account_deletion
import achievement_sync
import achievements
import acquisition
import ai_limits
import ai_trainer
import analytics
import api_v1_account
import api_v1_achievements
import api_v1_activity
import api_v1_ai
import api_v1_coach
import api_v1_common as common
import api_v1_dashboard
import api_v1_diagnostics
import api_v1_events
import api_v1_feedback
import api_v1_food
import api_v1_funnel
import api_v1_future
import api_v1_games
import api_v1_guides
import api_v1_hall_of_fame
import api_v1_history
import api_v1_identify
import api_v1_import
import api_v1_inbox
import api_v1_mcp
import api_v1_media
import api_v1_physique
import api_v1_programs
import api_v1_progress
import api_v1_progress_score
import api_v1_sharing
import api_v1_standing
import api_v1_support
import api_v1_templates
import api_v1_voice
import api_v1_weekly
import api_v1_whats_new
import api_v1_year
import apple_signin
import cardio_records
import coach_notify
import config
import crowd_standing
import dashboard_data
import db
import exercise_start_weights
import finish_tonnage
import formatting
import history_search_data
import i18n
import lifecycle_events
import mcp_oauth
import no_store
import parser
import review_demo
import seed_data
import server_timing
import set_sanity
import timeutil
import view_builder
import voice_parse
from api_v1_common import JSONResponse
from workout_edit_data import on_workout_edited

logger = logging.getLogger(__name__)


# Общие помощники живут в api_v1_common — их же импортируют модули доменов
# (api_v1_programs и соседи). Имена ниже оставлены прежними: на них ссылается
# весь файл и тесты, а переименование ради переезда ничего не улучшает.
ApiError = common.ApiError
_api_error_handler = common.api_error_handler
_unhandled_error_handler = common.unhandled_error_handler
_authed_user_id = common.authed_user_id
_json_body = common.json_body
_require = common.require


# ---------- сериализация ----------

# Сериализация упражнения переехала в api_v1_common.exercise_json — на неё же
# теперь опирается api_v1_templates.py (форк шаблона отдаёт тот же формат).
_exercise_json = common.exercise_json


def _set_json(row) -> dict[str, Any]:
    return {
        "id": row["id"],
        "exercise_id": row["exercise_id"],
        "round_index": row["round_index"],
        "weight": row["weight"],
        "reps": row["reps"],
        "rpe": row["rpe"],
        "load_weight": row["load_weight"] if row["load_weight"] is not None else row["weight"],
        # Кардио-подход: время в секундах и дистанция в метрах (вес и повторы
        # у него 0); у силового оба null. Ключи есть всегда.
        "duration_sec": row["duration_sec"],
        "distance_m": row["distance_m"],
        "created_at": row["created_at"],
    }


def _workout_json(row) -> dict[str, Any]:
    return {
        "id": row["id"],
        "status": row["status"],
        "started_at": row["started_at"],
        "finished_at": row["finished_at"],
        "note": row["note"],
        "routine_id": row["routine_id"],
        "client_id": row["client_id"],
        # Перенесена импортом: приложение не считает такие тренировки опытом
        # с нашим вводом (подсказки новичку, паутина в подвале, просьба
        # оценить) — данные в истории и прогрессе те же.
        "imported": db.is_imported_workout(row),
    }


# ---------- auth ----------

async def auth_link(request: Request) -> JSONResponse:
    """Обменять код связывания (показал бот) на токен доступа к /v1.

    Лимит попыток — теми же окнами, что у OAuth-страницы согласия
    (mcp_oauth.CONSENT_FAILURE_*): код всего 6-8 цифр, и без лимита скрипт
    перебрал бы весь диапазон за секунды, пока код ещё не истёк.
    """
    body = await _json_body(request)
    _set_pre_auth_lang(body, request)
    code = str(_require(body, "code", str)).strip()
    client_ip = request.client.host if request.client else None
    status, user_id = await db.consume_link_code(
        code,
        client_ip=client_ip,
        window_seconds=mcp_oauth.CONSENT_FAILURE_WINDOW,
        window_limit_per_ip=mcp_oauth.CONSENT_FAILURE_LIMIT_PER_IP,
        window_limit_total=mcp_oauth.CONSENT_FAILURE_LIMIT_TOTAL,
    )
    if status == "rate_limited":
        raise ApiError(429, "rate_limited", "too many attempts, try again later")
    if status != "ok" or user_id is None:
        raise ApiError(400, "invalid_code", "code is invalid or expired")
    return await _issue_token_response(user_id)


async def _issue_token_response(user_id: int) -> JSONResponse:
    token = await db.issue_api_token(user_id)
    user = await db.get_user(user_id)
    return JSONResponse(
        {
            "token": token,
            "user_id": user_id,
            "unit": user["unit"] if user else "kg",
            "lang": user["lang"] if user else "ru",
            # Гостевой ли аккаунт («Начать без аккаунта», POST /auth/guest) —
            # у каждого ответа входа, чтобы приложение не ходило за этим в /me.
            "is_guest": bool(user["is_guest"]) if user else False,
        }
    )


def _signup_language_code(body: dict[str, Any], request: Request) -> str:
    """Язык НОВОГО app-only аккаунта (только для заведения, существующему
    пользователю язык никогда не переписываем — его он мог выбрать сам).

    У бота язык приезжает с каждым апдейтом (`language_code` телеграма), у
    приложения такого сигнала нет, и до этой функции каждый аккаунт из
    приложения заводился русским — атлет с английским телефоном получал
    русские тексты со всех экранов. Порядок: поле `lang` в теле (клиент шлёт
    язык устройства — "en", "ru", "en-US"), иначе заголовок `Accept-Language`
    (URLSession ставит его сам по языкам устройства), иначе дефолт. Сырой код
    отдаётся в `i18n.normalize` уже внутри db.create_app_only_user.
    """
    raw = body.get("lang")
    if isinstance(raw, str) and raw.strip():
        return raw.strip()
    return i18n.lang_from_accept_language(request.headers.get("accept-language"))


def _signup_unit(body: dict[str, Any]) -> str | None:
    """Единицы НОВОГО app-only аккаунта из поля `unit` тела ("kg"/"lb" — по
    региону телефона, Locale.measurementSystem). До этого каждый аккаунт из
    приложения заводился в кг, и американец записывал «225 8» как 225 кг.
    Кривое значение молча игнорируется (None → config.DEFAULT_UNIT в
    db.create_app_only_user) — вход из-за него не срывается."""
    raw = body.get("unit")
    if isinstance(raw, str) and raw.strip().lower() in ("kg", "lb"):
        return raw.strip().lower()
    return None


def _set_pre_auth_lang(body: dict[str, Any], request: Request) -> None:
    """Язык ошибок входа («код не подошёл»): пользователя ещё нет, users.lang
    взять неоткуда, поэтому тот же сигнал, что и у заведения аккаунта —
    `lang` из тела или `Accept-Language` (см. api_v1_common.request_lang)."""
    request.state.lang = i18n.normalize(_signup_language_code(body, request))


async def auth_apple(request: Request) -> JSONResponse:
    """Sign In with Apple.

    Тело всегда несёт `identity_token`. Если этот Apple ID уже привязан
    (обычно так — человек включил Face ID вместо кода раньше), пересылка
    `link_code` не нужна: `resolve_auth_identity` сам находит владельца.

    Если это первый раз для этого Apple ID, есть два пути:
      - пришёл `link_code` (тот же код, что выдаёт `/ios` в боте) — это
        пересвязка уже существующего telegram-аккаунта, ровно как раньше;
      - `link_code` не пришёл — App Review заворачивает приложения, которые
        нельзя завести без стороннего мессенджера, так что без кода из бота
        заводим НОВЫЙ аккаунт без Telegram (см. db.create_app_only_user) и
        сразу выдаём токен. Telegram к нему можно привязать позже — см.
        request_telegram_link_code ниже и handlers/ios_link.cmd_link_app.

    Необязательное поле `lang` (строка: "en", "ru", "en-US") — язык устройства
    для НОВОГО аккаунта; без него — `Accept-Language` (см. _signup_language_code).
    Необязательное `tz_offset_minutes` (int, офсет телефона от UTC в минутах) —
    пояс того же НОВОГО аккаунта (см. common.device_tz_offset_hours); кривое
    значение молча игнорируется, вход из-за него не срывается.
    Необязательное `unit` ("kg"/"lb", по региону телефона) — единицы того же
    НОВОГО аккаунта (см. _signup_unit); существующему не меняем.
    Необязательное `authorization_code` (строка из
    `ASAuthorizationAppleIDCredential.authorizationCode`) — сервер меняет его
    на refresh_token для отзыва при удалении аккаунта (apple_signin); без
    настроенного APPLE_SIWA_KEY_ID поле игнорируется.
    Необязательное `source` (строка) — метка ссылки, которой приложение
    открыли ДО входа и которую оно сохранило: `src_<слаг>`, `ref_<id>`,
    `coach_<код>` — формат `?start=` бота (acquisition.app_signup_attribution).
    Только для НОВОГО аккаунта и один раз (db.set_user_source: первое касание
    побеждает); прочее значение молча игнорируется, вход не срывается.

    Гость входит с Apple (заголовок `Authorization: Bearer <токен гостя>`, без
    `link_code`) — см. _sign_in_guest_with_apple: новый Apple ID ложится на тот
    же user_id, занятый — вход в существующий аккаунт (пустой гость сносится
    молча, с данными — 409 `apple_account_exists`, пока не придёт
    `"discard_guest": true`). Без заголовка, с токеном не гостя или с
    протухшим токеном — всё как раньше.
    """
    body = await _json_body(request)
    _set_pre_auth_lang(body, request)
    identity_token = str(_require(body, "identity_token", str))
    try:
        # Синхронный PyJWKClient ходит к Apple за ключами — в поток, чтобы
        # медленный Apple не стопорил остальные запросы.
        identity = await asyncio.to_thread(apple_signin.verify_identity_token, identity_token)
    except apple_signin.AppleTokenError as exc:
        raise ApiError(401, "invalid_apple_token", str(exc)) from exc

    guest_id = None if body.get("link_code") else await _bearer_guest_id(request)
    if guest_id is not None:
        user_id = await _sign_in_guest_with_apple(guest_id, identity, body.get("discard_guest") is True)
    else:
        user_id = await db.resolve_auth_identity("apple", identity.apple_user_id)
    if user_id is None:
        link_code = body.get("link_code")
        if link_code and isinstance(link_code, str):
            status, code_user_id = await db.consume_link_code(
                link_code.strip(),
                client_ip=request.client.host if request.client else None,
                window_seconds=mcp_oauth.CONSENT_FAILURE_WINDOW,
                window_limit_per_ip=mcp_oauth.CONSENT_FAILURE_LIMIT_PER_IP,
                window_limit_total=mcp_oauth.CONSENT_FAILURE_LIMIT_TOTAL,
            )
            if status == "rate_limited":
                raise ApiError(429, "rate_limited", "too many attempts, try again later")
            if status != "ok" or code_user_id is None:
                raise ApiError(400, "invalid_code", "code is invalid or expired")
            user_id = code_user_id
        else:
            # Ручка до входа: клиента и версию для события `signup` здесь
            # выставляет она сама (authed_user_id ещё не звали).
            lifecycle_events.enter(
                lifecycle_events.PLATFORM_IOS, request.headers.get("x-app-version")
            )
            attribution = acquisition.app_signup_attribution(body.get("source"))
            new_user = await db.create_app_only_user(
                language_code=_signup_language_code(body, request),
                # Пояс телефона вместо config.DEFAULT_TZ_OFFSET (+3): без него
                # каждый новый аккаунт из приложения жил по Москве, и «сегодня»,
                # серии и время пушей считались не по его часам. Поле
                # необязательное — старые сборки его не шлют.
                tz_offset=common.device_tz_offset_hours(body.get("tz_offset_minutes")),
                unit=_signup_unit(body),
                signup_source=attribution.source if attribution else None,
            )
            user_id = new_user["telegram_id"]
            if attribution is not None:
                await _apply_signup_attribution(user_id, attribution)
        await db.link_auth_identity(user_id, "apple", identity.apple_user_id, identity.email)

    # Код авторизации → refresh_token, чтобы при удалении аккаунта отозвать
    # его у Apple (TN3194). Необязательный: старые сборки его не шлют, а
    # сбой обмена вход не срывает (exchange_authorization_code не бросает), и
    # идёт он фоном — вход не ждёт Apple.
    authorization_code = body.get("authorization_code")
    if isinstance(authorization_code, str) and authorization_code.strip():
        apple_signin.exchange_in_background(
            identity.apple_user_id, authorization_code.strip()
        )

    return await _issue_token_response(user_id)


async def _bearer_guest_id(request: Request) -> Optional[int]:
    """id гостя из заголовка `Authorization`, если токен живой и аккаунт —
    гость; иначе None (заголовка нет, токен протух или аккаунт не гость):
    тогда /auth/apple идёт обычной дорогой, а не отвечает 401 — устаревший
    токен на телефоне не повод сорвать вход."""
    auth = request.headers.get("authorization", "")
    if not auth.lower().startswith("bearer "):
        return None
    user_id = await db.resolve_api_token(auth[len("bearer "):].strip())
    if user_id is None:
        return None
    user = await db.get_user(user_id)
    if user is None or not user["is_guest"]:
        return None
    return user_id


async def _sign_in_guest_with_apple(
    guest_id: int, identity: apple_signin.AppleIdentity, discard_guest: bool
) -> int:
    """Гость нажал «Войти с Apple». Возвращает user_id, на который выдать токен.

    - Apple ID ещё ничей — личность ложится на самого гостя
      (db.attach_apple_to_guest), флаг гостя снимается, все записи остаются.
    - Apple ID уже чей-то: гость без содержательных данных
      (db.user_has_content_data) сносится молча, и человек входит в свой
      аккаунт; гость с данными — 409 `apple_account_exists`, пока клиент не
      переспросит человека и не пришлёт `discard_guest: true` — тогда гость
      сносится (account_deletion.delete_account, как «Удалить аккаунт»).

    Слияние гостя с существующим аккаунтом сознательно НЕ делается: у обоих
    могут быть тренировки, программы, разговор с тренером, и молча склеить их
    (или выбрать, чьё победит) значит испортить чей-то дневник. Человек
    выбирает сам: остаться гостем или войти и потерять гостевые записи.
    """
    user_id = await db.resolve_auth_identity("apple", identity.apple_user_id)
    if user_id is None:
        if await db.attach_apple_to_guest(guest_id, identity.apple_user_id, identity.email):
            return guest_id
        # Параллельный запрос успел привязать этот Apple ID (или гость перестал
        # быть гостем) — разбираемся как с занятым.
        user_id = await db.resolve_auth_identity("apple", identity.apple_user_id)
        if user_id is None:
            raise ApiError(409, "apple_account_exists", "could not attach apple id to guest, retry")
    if user_id == guest_id:
        return guest_id
    if not discard_guest and await db.user_has_content_data(guest_id):
        raise ApiError(409, "apple_account_exists", "apple id belongs to another account; send discard_guest")
    left = await account_deletion.delete_account(guest_id)
    if left:
        logger.warning("guest %s not fully wiped on apple sign-in: %s", guest_id, left)
    return user_id


# Гостевые аккаунты («Начать без аккаунта»): заведение ничем не подтверждено,
# поэтому — грубые предохранители в памяти процесса, как у api_v1_funnel и
# review_demo (рестарт переживать не обязаны): не больше GUEST_LIMIT_PER_IP с
# адреса за GUEST_IP_WINDOW_SECONDS и не больше GUEST_LIMIT_TOTAL со всех
# адресов за GUEST_TOTAL_WINDOW_SECONDS. Пять в сутки с адреса — несколько
# телефонов за одним NAT оператора; общий потолок в час — с запасом в десятки
# раз над живым потоком (сотни заходов на экран входа в месяц).
GUEST_MAX_BODY_BYTES = 1024
GUEST_LIMIT_PER_IP = 5
GUEST_IP_WINDOW_SECONDS = 24 * 3600
GUEST_LIMIT_TOTAL = 100
GUEST_TOTAL_WINDOW_SECONDS = 3600

_guest_hits: dict[str, list[float]] = {}
_guest_total: list[float] = []
_GUEST_PRUNE_AT = 1024


def reset_guest_limits() -> None:
    """Для тестов: счётчики живут в памяти процесса, а тесты — в одном процессе."""
    _guest_hits.clear()
    _guest_total.clear()


def _guest_limit_hit(ip: str, now: Optional[float] = None) -> Optional[str]:
    """None — можно заводить (и попытка уже засчитана); иначе какой потолок
    упёрся: "ip" или "total"."""
    now = time.monotonic() if now is None else now
    ip_start = now - GUEST_IP_WINDOW_SECONDS
    _guest_total[:] = [t for t in _guest_total if t > now - GUEST_TOTAL_WINDOW_SECONDS]
    hits = [t for t in _guest_hits.get(ip, []) if t > ip_start]
    _guest_hits[ip] = hits
    if len(hits) >= GUEST_LIMIT_PER_IP:
        return "ip"
    if len(_guest_total) >= GUEST_LIMIT_TOTAL:
        return "total"
    hits.append(now)
    _guest_total.append(now)
    if len(_guest_hits) > _GUEST_PRUNE_AT:
        for key in list(_guest_hits):
            if not any(t > ip_start for t in _guest_hits[key]):
                del _guest_hits[key]
    return None


async def auth_guest(request: Request) -> JSONResponse:
    """«Начать без аккаунта»: завести гостевой app-only аккаунт и выдать токен.

    Тело: {"install_id": "<UUID>", "lang"?: str, "source"?: str,
    "tz_offset_minutes"?: int, "unit"?: "kg"|"lb"} — `lang`, `source`,
    `tz_offset_minutes` и `unit` значат ровно то же, что у /auth/apple для
    нового аккаунта. `install_id` (тот же UUID, что у воронки до входа)
    обязателен как признак честного клиента, но нигде не хранится и с
    аккаунтом не связывается: он не секрет, и искать по нему аккаунт нельзя —
    каждый вызов заводит НОВОГО гостя.

    Ответ — тот же, что у /auth/apple (_issue_token_response), с
    `"is_guest": true`. Гость — обычный атлет: те же квоты (ai_limits), то же
    «Удалить аккаунт»; войти с Apple позже — /auth/apple с его токеном.

    Ошибки: 400 `bad_request` (тело больше GUEST_MAX_BODY_BYTES, не JSON,
    install_id не UUID), 429 `guest_rate_limited` (потолок с адреса),
    503 `guest_unavailable` (общий потолок в час).
    """
    request.state.lang = i18n.normalize(i18n.lang_from_accept_language(request.headers.get("accept-language")))
    raw = await request.body()
    if len(raw) > GUEST_MAX_BODY_BYTES:
        raise ApiError(400, "bad_request", "guest body too large")
    try:
        body = json.loads(raw or b"null")
    except ValueError as exc:
        raise ApiError(400, "bad_request", "invalid JSON body") from exc
    if not isinstance(body, dict):
        raise ApiError(400, "bad_request", "JSON object expected")
    _set_pre_auth_lang(body, request)
    api_v1_funnel.parse_install_id(body.get("install_id"))
    hit = _guest_limit_hit(review_demo.client_ip(request))
    if hit == "ip":
        raise ApiError(429, "guest_rate_limited", "too many guest accounts from this address")
    if hit == "total":
        raise ApiError(
            503, "guest_unavailable", "guest sign-up is paused, too many guest accounts this hour",
            headers={"Retry-After": str(GUEST_TOTAL_WINDOW_SECONDS)},
        )
    # Ручка до входа — клиент и версию для события `signup` выставляем сами,
    # как /auth/apple.
    lifecycle_events.enter(lifecycle_events.PLATFORM_IOS, request.headers.get("x-app-version"))
    attribution = acquisition.app_signup_attribution(body.get("source"))
    new_user = await db.create_app_only_user(
        language_code=_signup_language_code(body, request),
        tz_offset=common.device_tz_offset_hours(body.get("tz_offset_minutes")),
        unit=_signup_unit(body),
        signup_source=attribution.source if attribution else None,
        guest=True,
    )
    user_id = new_user["telegram_id"]
    if attribution is not None:
        await _apply_signup_attribution(user_id, attribution)
    return await _issue_token_response(user_id)


async def auth_password(request: Request) -> JSONResponse:
    """Вход по логину и паролю — только для демо-аккаунтов: App Review
    (Guideline 2.1(a): ревьюеру нужен логин и пароль от аккаунта с данными) и
    прогона скриншотов (config.WALK_DEMO_*, свой аккаунт, чтобы не мешать ревью).
    Вся логика — в review_demo.py.

    Тело: {"username": str, "password": str, "lang"?: str}. Ответ — тот же, что
    у /auth/apple и /auth/link (_issue_token_response), новый токен на каждый
    вход. Без хотя бы одной полной пары секретов маршрут отвечает тем же голым 404,
    что и несуществующий путь: в проде без явной настройки входа по паролю нет.

    Неудачи считаются по адресу клиента, и после
    review_demo.FAILURE_LIMIT_PER_IP за окно любой ввод — 429, даже верный:
    иначе лимит не мешал бы перебору, а только замедлял бы его.
    """
    if not config.review_demo_available():
        raise HTTPException(status_code=404)
    body = await _json_body(request)
    _set_pre_auth_lang(body, request)
    username = str(_require(body, "username", str))
    password = str(_require(body, "password", str))
    ip = review_demo.client_ip(request)
    if review_demo.is_rate_limited(ip):
        raise ApiError(429, "rate_limited", "too many attempts, try again later")
    demo_username = review_demo.check_credentials(username, password)
    if demo_username is None:
        review_demo.record_failure(ip)
        raise ApiError(401, "invalid_credentials", "wrong username or password")
    # Язык — из тела, иначе из Accept-Language (если заголовок есть): без
    # сигнала язык не трогаем, новый аккаунт заводится английским.
    raw_lang = body.get("lang")
    if isinstance(raw_lang, str) and raw_lang.strip():
        lang = raw_lang.strip()
    elif request.headers.get("accept-language"):
        lang = i18n.lang_from_accept_language(request.headers["accept-language"])
    else:
        lang = None
    user_id = await review_demo.ensure_demo_user(lang, demo_username)
    if demo_username == config.REVIEW_DEMO_USERNAME.strip():
        # Вход ревьюера — в ту же ленту, откуда его зеркалит review_watch; IP
        # нужен владельцу, чтобы отличить Apple от своих запусков. Сбой записи
        # не должен ломать вход.
        try:
            await db.log_user_event(
                user_id, api_v1_activity.KIND_API_ACTION,
                f"ревьюер вошёл в приложение ({ip})", source="ios",
            )
        except Exception:
            logger.warning("review login event failed", exc_info=True)
    return await _issue_token_response(user_id)


async def auth_logout(request: Request) -> JSONResponse:
    """Выход на ЭТОМ устройстве: гасится только токен из заголовка запроса,
    остальные устройства человека остаются в аккаунте (токенов /v1 на
    человека несколько — см. db.issue_api_token). Удаление аккаунта
    (DELETE /account), наоборот, сносит все его токены.

    Без тела. Неизвестный или уже погашенный токен — 401, как и у любого
    авторизованного маршрута: клиенту на выходе это всё равно, он в любом
    случае стирает токен у себя."""
    await _authed_user_id(request)
    revoked = await db.revoke_single_api_token(request.state.api_token)
    return JSONResponse({"logged_out": revoked})


async def request_telegram_link_code(request: Request) -> JSONResponse:
    """Код, которым app-only аккаунт (заведён Apple ID без Telegram) связывает
    себя с настоящим Telegram — направление, обратное `/auth/link`: там код
    показывает бот, а вводит приложение, тут код выдаёт приложение (этот
    эндпоинт), а вводит его человек боту (`handlers.ios_link.cmd_link_app`),
    потому что у app-only аккаунта нет чата, куда бот мог бы что-то прислать
    сам.

    Код и хранилище те же (db.issue_oauth_link_code / db.oauth_link_codes),
    что и у обычной привязки — это тот же приём «докажи владение», направление
    роли на него не влияет.
    """
    user_id = await _authed_user_id(request)
    user = await db.get_user(user_id)
    if user is None:
        raise ApiError(404, "not_found", "user not found")
    if user["telegram_linked"]:
        raise ApiError(409, "already_linked", "account is already linked to Telegram")
    code = await mcp_oauth.link_code(user_id, force_new=True)
    return JSONResponse({"code": code, "ttl_minutes": mcp_oauth.LINK_CODE_TTL_MINUTES})


async def me(request: Request) -> JSONResponse:
    user_id, user = await common.authed_user(request)
    return JSONResponse(
        {
            "user_id": user_id,
            "username": user["username"],
            "unit": user["unit"],
            "lang": user["lang"],
            "telegram_linked": bool(user["telegram_linked"]),
            # Гостевой аккаунт («Начать без аккаунта»): приложение зовёт
            # войти с Apple, чтобы записи не пропали вместе с телефоном.
            # Всегда bool, никогда null.
            "is_guest": bool(user["is_guest"]),
            # Ссылка на приложение в App Store (config.APP_STORE_URL) — её
            # приложение кладёт рядом с t.me-ссылкой в приглашение и визитку,
            # чтобы друг с iPhone попал в App Store, а не только в бота.
            # null — не задана, и строки в тексте шаринга нет вовсе.
            "app_store_url": config.app_store_url(),
            # Поддержка (api_v1_support.py): админ видит в приложении список
            # веток, остальные — свою ветку. support_unread — бейдж: админу
            # все непрочитанные реплики атлетов, атлету — непрочитанные
            # ответы поддержки. Оба поля новые, старые сборки их не читают.
            "is_support_admin": api_v1_support.is_support_admin(user_id),
            "support_unread": await api_v1_support.unread_for(user_id),
            # Непрочитанные в «Уведомлениях» (api_v1_inbox.py) — бейдж на
            # «Профиле» и число на иконке, обновляется на каждом заходе в
            # приложение. Новое поле, старые сборки его не читают.
            "inbox_unread": await api_v1_inbox.unread_for(user_id),
            # Реферальная ссылка для экрана «Пригласить» — веб, без Telegram:
            # `<сервер>/i/ref_<id>` (referral_page.py, Universal Link). null —
            # публичный адрес сервера не задан; тогда приложение собирает
            # прежнюю t.me-ссылку само.
            "invite_url": acquisition.referral_web_link(config.site_base_url(), user_id),
            # Память просьб об оценке (db.review_memory): слайд «Оцени
            # дневник» и системное окно. Приложение сливает её со своей из
            # UserDefaults — переустановка больше не стирает «уже оценил».
            # Всегда объект; старые сборки поле не читают.
            "review_memory": await db.review_memory(user_id),
            # Полей ai_model/ai_model_options нет: выбора модели тренера
            # больше нет, и приложение строку «Модель тренера» не показывает.
        }
    )


async def _apply_signup_attribution(user_id: int, attribution: acquisition.Attribution) -> None:
    """Источник нового app-only аккаунта из `source` в /auth/apple. Автор
    приглашения — только существующий (как у claim_referral): иначе метка
    ложится без автора и в «кто приводит» не попадает. Сбой не срывает вход."""
    referrer_id = attribution.referrer_id
    try:
        if referrer_id is not None and (
            referrer_id == user_id or await db.get_user(referrer_id) is None
        ):
            referrer_id = None
        await db.set_user_source(user_id, attribution.source, referrer_id)
    except Exception:
        logger.warning("signup source for %s failed", user_id, exc_info=True)


async def claim_referral(request: Request) -> JSONResponse:
    """Код приглашения из реферальной ссылки → источник нового атлета.

    Тело: `{"code": "ref_<id>"}` — последний сегмент пути `/i/<код>`, по
    которому приложение открыли (Universal Link или `trainingdiary://i/<код>`),
    в том числе отложенный до первого входа через Sign in with Apple.

    Пишет тем же db.set_user_source, что /start в боте, и с теми же правилами:
    первое касание побеждает (у атлета из бота источник уже есть, и ручка для
    него ничего не меняет), своя ссылка — не приглашение, автор должен
    существовать, а аккаунт — быть свежим (config.REFERRAL_CLAIM_DAYS).
    Ответ `{"applied": bool}` — легла ли метка; 200 и тогда, когда нет: для
    человека здесь нечего исправлять. Кривой код — 400 `invalid_referral`.
    """
    user_id, user = await common.authed_user(request)
    body = await _json_body(request)
    referrer_id = acquisition.referrer_from_code(str(_require(body, "code", str)))
    if referrer_id is None:
        raise ApiError(400, "invalid_referral", "code must look like ref_<id>")
    applied = False
    if (
        referrer_id != user_id
        and user["source"] is None
        and _created_within(user["created_at"], config.REFERRAL_CLAIM_DAYS)
        and await db.get_user(referrer_id) is not None
    ):
        applied = await db.set_user_source(user_id, acquisition.SOURCE_REFERRAL, referrer_id)
    return JSONResponse({"applied": applied})


def _created_within(created_at: Optional[str], days: int) -> bool:
    if not created_at:
        return False
    try:
        created = dt.datetime.fromisoformat(created_at)
    except ValueError:
        return False
    if created.tzinfo is None:
        created = created.replace(tzinfo=dt.timezone.utc)
    return dt.datetime.now(dt.timezone.utc) - created <= dt.timedelta(days=days)


# ---------- push-уведомления (APNs) ----------
#
# Приём и хранение device token — по строке на устройство (iPhone и iPad
# одного человека получают пуши оба). Само отправление — engagement.py /
# announcements.py через apns.py. См. db.push_tokens.

async def register_push_token(request: Request) -> JSONResponse:
    user_id = await _authed_user_id(request)
    body = await _json_body(request)
    device_token = str(_require(body, "device_token", str)).strip()
    if not device_token:
        raise ApiError(400, "bad_request", "device_token must not be empty")
    await db.register_push_token(user_id, "ios", device_token)
    return JSONResponse({"registered": True}, status_code=201)


async def unregister_push_token(request: Request) -> JSONResponse:
    """Выход на устройстве: перестать слать пуши НА НЕГО.

    Строка push_tokens теперь на устройство, так что клиент называет, какое
    именно — `device_token` в JSON-теле или в query (`?device_token=…`), тот
    же hex, что уходил в POST /push/register. Удаляется только этот токен и
    только если он принадлежит вызывающему: выход на iPad не глушит iPhone.
    Без `device_token` (старые сборки шлют DELETE без тела) — прежнее
    поведение, все устройства человека: вышедший телефон не должен и дальше
    получать пуши аккаунта, а остальные перерегистрируются сами при запуске.
    """
    user_id = await _authed_user_id(request)
    device_token = request.query_params.get("device_token")
    if device_token is None and await request.body():
        body = await _json_body(request)
        if "device_token" in body and body["device_token"] is not None:
            device_token = _require(body, "device_token", str)
    if device_token is not None:
        device_token = device_token.strip()
        if not device_token:
            raise ApiError(400, "bad_request", "device_token must not be empty")
    await db.unregister_push_token(user_id, "ios", device_token)
    return JSONResponse({"unregistered": True})


# ---------- каталог ----------

async def list_muscle_groups(request: Request) -> JSONResponse:
    """Группы мышц пользователя, самые используемые первыми.

    `days_ago` — сколько дней прошло с последней законченной тренировки, где
    эта группа была (по местному дню, как у тренера в
    ai_trainer `_muscle_recovery`: тот же db.last_session_by_group), `null` —
    ни разу. Приложение рисует им плитки групп на экране старта тренировки
    («Спина — 6 дней»), чтобы выбор, что качать, начинался с того, что давно
    не делал, а не с поиска по каталогу.
    """
    user_id = await _authed_user_id(request)
    groups = await db.list_muscle_groups(user_id, order_by_usage=True)
    last = await db.last_session_by_group(user_id)
    today = timeutil.user_today(await db.get_user(user_id))

    def days_ago(group_id: int) -> Optional[int]:
        entry = last.get(group_id)
        if entry is None:
            return None
        return max((today - dt.date.fromisoformat(entry[0])).days, 0)

    return JSONResponse(
        [
            {"id": g["id"], "name": _group_name(g), "emoji": g["emoji"], "days_ago": days_ago(g["id"])}
            for g in groups
        ]
    )


def _group_name(group) -> str:
    """Имя группы на языке атлета. Встроенные группы глобальные и в базе
    навсегда русские (см. seed_data.localized_muscle_group_name) — сырое
    `name` отдавало англоязычному «Грудь»; своя группа проходит как есть.
    Язык — из контекста запроса (api_v1_common.authed_user_id)."""
    return seed_data.localized_muscle_group_name(group["name"], i18n.get_lang())


async def create_muscle_group(request: Request) -> JSONResponse:
    """Своя группа мышц — не у всех каталог бота совпадает с тем, как
    называют группы в конкретном зале."""
    user_id = await _authed_user_id(request)
    body = await _json_body(request)
    # Тот же порог и та же ошибка, что у имени упражнения: без него группа с
    # названием в 5000 символов разваливала каталог и каждую карточку, где
    # показывается группа.
    name = _exercise_name(body)
    emoji = body.get("emoji")
    if emoji is not None and not isinstance(emoji, str):
        raise ApiError(400, "bad_request", "emoji must be a string")
    # Имя встроенной группы на любом языке («Chest», «Грудь») — это та самая
    # встроенная группа, а не новая: клиент показывает локализованные имена и
    # может прислать их обратно. Без сверки у англоязычного заводилась бы
    # своя «Chest» рядом со встроенной, и упражнения расползались бы по двум.
    canonical = seed_data.canonical_muscle_group_name(name)
    if canonical is not None:
        for existing in await db.list_muscle_groups(user_id):
            if existing["user_id"] is None and existing["name"] == canonical:
                return JSONResponse(
                    {"id": existing["id"], "name": _group_name(existing), "emoji": existing["emoji"]}
                )
    group_id = await db.create_muscle_group(user_id, name, emoji)
    group = await db.get_muscle_group(group_id)
    return JSONResponse({"id": group["id"], "name": _group_name(group), "emoji": group["emoji"]}, status_code=201)


async def list_exercises(request: Request) -> JSONResponse:
    """Четыре режима, как в боте: архив (отдельный список, как «🗄 Архив» в
    меню — обычный каталог его никогда не подмешивает), по группе мышц (обзор
    для тех, кто не помнит точное название), текстовым поиском, или весь
    каталог. Параметры не комбинируются — archived, затем group_id, затем
    query побеждают в этом порядке, раз пришли.

    Текстовый поиск, не нашедший ничего ни у своих, ни в каталоге, отдаёт
    похожие с опечаткой (db.similar_exercise_matches), каждое с полем
    `similar: true`; у обычной выдачи этого поля нет."""
    user_id = await _authed_user_id(request)
    archived_param = request.query_params.get("archived")
    group_id_param = request.query_params.get("group_id")
    query = request.query_params.get("query")
    if archived_param and archived_param.lower() in ("1", "true", "yes"):
        rows = await db.list_archived_exercises(user_id)
    elif group_id_param:
        try:
            group_id = int(group_id_param)
        except ValueError as exc:
            raise ApiError(400, "bad_request", "group_id must be int") from exc
        rows = await db.list_user_exercises_in_group(user_id, group_id)
    elif query:
        rows = await db.search_exercises(user_id, query, limit=50)
        if not rows and not await db.search_exercise_templates(user_id, query, limit=1):
            # Ни своего, ни каталога — похоже на опечатку («присидания»):
            # похожие свои с `similar: true`. Приложение показывает их под
            # «Похоже, ты про:», а «Создать» — ниже (GET /exercise-templates
            # отдаёт каталожную половину тем же ходом).
            own, _ = await db.similar_matches(user_id, query)
            stats = await common.trained_exercise_stats(user_id)
            return JSONResponse([{**_exercise_json(r), **stats.get(r["id"], {}), "similar": True} for r in own])
    else:
        rows = await db.list_user_exercises(user_id)
    # «18 тренировок · последняя 7 окт.» под строкой своего «Прогресса» — те же
    # числа, что у тренера в «Прогрессе клиента» (одна выборка,
    # common.trained_exercise_stats). Без законченных тренировок полей нет.
    stats = await common.trained_exercise_stats(user_id)
    return JSONResponse([{**_exercise_json(r), **stats.get(r["id"], {})} for r in rows])


def _exercise_name(body: dict[str, Any]) -> str:
    """Имя упражнения из тела: не пустое и не длиннее
    config.MAX_EXERCISE_NAME_LENGTH — того же порога, на котором бот
    переспрашивает «точно это упражнение?» (handlers.exercises.
    _suspicious_name_reason). Переспросить REST не может, так что здесь это
    отказ: без него /v1 заводил упражнение с названием в 5000 символов, и оно
    разваливало каждую карточку и список."""
    name = formatting.strip_control_chars(str(_require(body, "name", str))).strip()
    if not name:
        raise ApiError(400, "bad_request", "name must not be empty", key="api.error.name_empty")
    if len(name) > config.MAX_EXERCISE_NAME_LENGTH:
        raise ApiError(
            400, "name_too_long",
            f"name must be at most {config.MAX_EXERCISE_NAME_LENGTH} chars",
            key="api.error.name_too_long", max=config.MAX_EXERCISE_NAME_LENGTH,
        )
    return name


def _note_field(body: dict[str, Any]) -> Optional[str]:
    """`note` из тела: строка или null, не длиннее config.MAX_WORKOUT_NOTE_LENGTH.
    Раньше finish клал в базу что пришло — число, объект, мегабайт текста."""
    note = body.get("note")
    if note is not None and not isinstance(note, str):
        raise ApiError(400, "bad_request", "note must be a string or null")
    if note is not None:
        note = formatting.strip_control_chars(note, keep_newlines=True)
    if note is not None and len(note) > config.MAX_WORKOUT_NOTE_LENGTH:
        raise ApiError(
            400, "bad_request",
            f"note must be at most {config.MAX_WORKOUT_NOTE_LENGTH} characters",
            key="api.error.text_too_long", max=config.MAX_WORKOUT_NOTE_LENGTH,
        )
    return note


async def create_exercise(request: Request) -> JSONResponse:
    user_id = await _authed_user_id(request)
    body = await _json_body(request)
    name = _exercise_name(body)
    group_id = body.get("group_id")
    if group_id is not None:
        if not isinstance(group_id, int):
            raise ApiError(400, "bad_request", "group_id must be int")
        group = await db.get_muscle_group(group_id)
        # Группа либо глобальная (user_id IS NULL, каталог бота), либо своя —
        # чужую личную группу подставить нельзя: id угадывается, и без этой
        # проверки чужое упражнение молча привязалось бы к чужому разбиению.
        if group is None or (group["user_id"] is not None and group["user_id"] != user_id):
            raise ApiError(404, "not_found", "muscle group not found")
    else:
        # Старые сборки iOS присылают упражнение без group_id. Отказать —
        # сломать им создание; без группы завести нельзя (его не видно в «Моих
        # упражнениях»), поэтому — во встроенную «Другое».
        group_id = await db.other_muscle_group_id()
    # Галка «Своим весом»: необязательное `bodyweight` (по умолчанию false).
    # true — нагрузка подхода = вес тела, вес не вводится (`reps_only`).
    bodyweight = _bodyweight_flag(body)
    # Необязательное `measure`: "cardio" — время и дистанция вместо веса ×
    # повторы; без группы такое упражнение ложится во встроенную «Кардио».
    measure = common.measure_field(body) if body.get("measure") is not None else None
    if measure is not None and body.get("group_id") is None:
        group_id = await db.cardio_muscle_group_id()
    elif body.get("measure") is None and not bodyweight:
        # Старые сборки `measure` не шлют: упражнение, заведённое во
        # встроенной «Кардио», — кардио, как и в боте. Явное "weight_reps"
        # оставляет вес × повторы.
        measure = await db.measure_for_new_exercise(group_id)
    exercise_id = await db.create_exercise(user_id, name, group_id, measure=measure)
    if bodyweight:
        await db.set_exercise_bodyweight(exercise_id, True)
    row = await db.get_exercise(exercise_id)
    return JSONResponse(_exercise_json(row), status_code=201)


def _optional_bool(body: dict[str, Any], key: str, default: bool) -> bool:
    """Необязательный флаг тела: нет или null — `default`, не bool — 400."""
    value = body.get(key)
    if value is None:
        return default
    if not isinstance(value, bool):
        raise ApiError(400, "bad_request", f"{key} must be bool")
    return value


def _bodyweight_flag(body: dict[str, Any]) -> bool:
    value = body.get("bodyweight", False)
    if value is None:
        return False
    if not isinstance(value, bool):
        raise ApiError(400, "bad_request", "bodyweight must be bool")
    return value


async def update_exercise(request: Request) -> JSONResponse:
    """PATCH — частичное обновление, как /settings: только присланные поля
    меняются. То же самое меню бота (handlers/exercises.py), только без
    диалога — переименование, смена группы мышц и описание техники; плюс
    своя цель таймера отдыха `rest_seconds` (секунды или null — снять) и
    `media_hidden` — убрать или вернуть картинки техники каталога."""
    user_id = await _authed_user_id(request)
    exercise_id = int(request.path_params["exercise_id"])
    await _owned_exercise(exercise_id, user_id)
    body = await _json_body(request)
    # Цель отдыха проверяется до первой записи: кривое число — 400, и имя с
    # группой из того же тела не меняются.
    set_rest = "rest_seconds" in body
    rest_seconds = common.rest_seconds_field(body, "rest_seconds") if set_rest else None
    # «Убрать/Вернуть картинки» — тоже до записи: не bool — 400.
    set_media = body.get("media_hidden") is not None
    media_hidden = _optional_bool(body, "media_hidden", False) if set_media else False
    # `measure` — тоже до записи: кривое значение — 400, упражнение с подходами
    # другого типа — 409 `measure_has_sets` (подходы пришлось бы переписывать).
    set_measure = body.get("measure") is not None
    measure = common.measure_field(body) if set_measure else None
    if set_measure:
        current = await db.get_exercise(exercise_id)
        if (current["measure"] or None) != measure and await db.exercise_has_sets(exercise_id):
            raise ApiError(409, "measure_has_sets", "exercise already has sets of another kind")

    if "name" in body:
        name = _exercise_name(body)
        # Клэш по display_name — та же ловушка, что update_exercise_name
        # разбирает в docstring: переименование в уже занятое имя должно
        # остаться отдельным ответом, а не молча слиться с чужой историей.
        if not await db.update_exercise_name(exercise_id, name):
            raise ApiError(409, "name_taken", "another exercise already has this name")

    if "group_id" in body:
        group_id = body["group_id"]
        if not isinstance(group_id, int) or isinstance(group_id, bool):
            raise ApiError(400, "bad_request", "group_id must be int")
        group = await db.get_muscle_group(group_id)
        if group is None or (group["user_id"] is not None and group["user_id"] != user_id):
            raise ApiError(404, "not_found", "muscle group not found")
        await db.update_exercise_group(exercise_id, group_id)

    if "description" in body:
        description = common.optional_str(body, "description")
        await db.set_exercise_description(exercise_id, description)

    if "bodyweight" in body:
        # Галка «Своим весом» у своего упражнения; нагрузка его подходов
        # пересчитывается (db.set_exercise_bodyweight). У копии каталога режим
        # задан каталогом: то же значение — no-op, другое — 400.
        bodyweight = _bodyweight_flag(body)
        current = await db.get_exercise(exercise_id)
        if bodyweight != ((current["bodyweight_load"] or "none") != "none"):
            if await db.is_catalog_exercise(current):
                raise ApiError(
                    400, "bodyweight_not_editable", "catalog exercise bodyweight mode is fixed"
                )
            await db.set_exercise_bodyweight(exercise_id, bodyweight)

    if set_media:
        # «Убрать картинки» / «Вернуть картинки» техники каталога у этого
        # упражнения (exercise_media.media_hidden). Своё фото — отдельной
        # ручкой DELETE /exercises/{id}/photo.
        await db.set_exercise_media_hidden(exercise_id, media_hidden)

    if set_rest:
        # Своя цель таймера отдыха; null — снова общая атлета или авто
        # (rest_defaults.py).
        await db.set_exercise_rest_seconds(exercise_id, rest_seconds)

    if set_measure and not await db.set_exercise_measure(exercise_id, measure):
        # Подход успел появиться между проверкой и записью.
        raise ApiError(409, "measure_has_sets", "exercise already has sets of another kind")

    row = await db.get_exercise(exercise_id)
    return JSONResponse(_exercise_json(row))


async def archive_exercise(request: Request) -> JSONResponse:
    user_id = await _authed_user_id(request)
    exercise_id = int(request.path_params["exercise_id"])
    await _owned_exercise(exercise_id, user_id)
    await db.archive_exercise(exercise_id)
    row = await db.get_exercise(exercise_id)
    return JSONResponse(_exercise_json(row))


async def unarchive_exercise(request: Request) -> JSONResponse:
    user_id = await _authed_user_id(request)
    exercise_id = int(request.path_params["exercise_id"])
    await _owned_exercise(exercise_id, user_id)
    await db.unarchive_exercise(exercise_id)
    row = await db.get_exercise(exercise_id)
    return JSONResponse(_exercise_json(row))


async def copy_exercise(request: Request) -> JSONResponse:
    """«Сделать копию» на карточке упражнения — тот же db.copy_exercise, что у
    кнопки «⧉ Сделать копию» в боте: новое своё упражнение с настройками,
    описанием, заметками и фото источника и пустой историей. Тело —
    `{"name": "...", "keep_media": bool?, "keep_description": bool?}`:
    оба флага по умолчанию true; `keep_media: false` — без своего фото и с
    убранными картинками техники, `keep_description: false` — без описания.
    201 и копия в том же формате, что у остальных ручек
    упражнений. Имя обязано отличаться и от источника, и от любого другого
    своего упражнения (включая архив) — 409 `exercise_name_taken` с текстом
    тренера, что делать дальше."""
    user_id = await _authed_user_id(request)
    exercise_id = int(request.path_params["exercise_id"])
    source = await _owned_exercise(exercise_id, user_id)
    body = await _json_body(request)
    name = _exercise_name(body)
    keep_media = _optional_bool(body, "keep_media", True)
    keep_description = _optional_bool(body, "keep_description", True)
    outcome, new_id = await db.copy_exercise(
        user_id, exercise_id, name, keep_media=keep_media, keep_description=keep_description,
    )
    if outcome == db.COPY_NOT_FOUND:
        raise ApiError(404, "not_found", "exercise not found")
    _raise_copy_refusal(outcome, source["name"])
    row = await db.get_exercise(new_id)
    return JSONResponse(_exercise_json(row), status_code=201)


def _raise_copy_refusal(outcome: str, source_name: str) -> None:
    """Отказ «Сделать копию» по имени — один на копию своего упражнения и копию
    шаблона каталога: 400 на пустое, 409 `exercise_name_taken` с текстом
    тренера (то же имя / занято / лежит в архиве) и примером от `source_name`
    — имени источника так, как его видит атлет."""
    if outcome == db.COPY_OK:
        return
    if outcome == db.COPY_EMPTY_NAME:
        raise ApiError(400, "bad_request", "name must not be empty", key="api.error.name_empty")
    key = {
        db.COPY_SAME_NAME: "exercises.copy.same_name",
        db.COPY_NAME_ARCHIVED: "exercises.copy.name_archived",
    }.get(outcome, "exercises.copy.name_taken")
    raise ApiError(
        409, "exercise_name_taken", "another exercise already has this name",
        key=key, source=source_name,
    )


async def copy_exercise_template(request: Request) -> JSONResponse:
    """«Сделать копию» шаблона каталога (превью/список шаблонов в приложении)
    — тот же db.copy_template_exercise, что у «⧉ Сделать копию» в превью
    шаблона в боте. Тело — `{"name": "...", "keep_media": bool?,
    "keep_description": bool?}` (флаги — как у копии своего упражнения,
    по умолчанию true); 201 и своё упражнение в том же
    формате, что у POST /exercise-templates/{id}/add. В отличие от «Добавить»
    копия — НЕ каталожное упражнение (`original_name` пустой), а картинки
    техники у неё те же. Отказы по имени — как у POST /exercises/{id}/copy:
    имя обязано отличаться и от шаблона (на языке атлета и его русской
    идентичности), и от любого своего упражнения, архив включительно."""
    user_id = await _authed_user_id(request)
    template_id = int(request.path_params["template_id"])
    template = await db.get_exercise(template_id)
    if template is None or not template["is_template"]:
        raise ApiError(404, "not_found", "template not found")
    body = await _json_body(request)
    name = _exercise_name(body)
    keep_media = _optional_bool(body, "keep_media", True)
    keep_description = _optional_bool(body, "keep_description", True)
    outcome, new_id = await db.copy_template_exercise(
        user_id, template_id, name, keep_media=keep_media, keep_description=keep_description,
    )
    if outcome == db.COPY_NOT_FOUND:
        raise ApiError(404, "not_found", "template not found")
    user = await db.get_user(user_id)
    lang = user["lang"] if user is not None and user["lang"] else i18n.DEFAULT_LANG
    _raise_copy_refusal(outcome, seed_data.localized_exercise_name(template["name"], lang))
    row = await db.get_exercise(new_id)
    return JSONResponse(_exercise_json(row), status_code=201)


async def merge_exercises(request: Request) -> JSONResponse:
    """Слить дубликат в целевое упражнение — самое ценное из всей карточки:
    «Жим лёжа» и «жим штанги лёжа», занесённые порознь, иначе делят историю и
    график пополам. `target_id` — тот, что остаётся (его история, фото,
    описание побеждают при конфликте), `source_id` — тот, что удаляется;
    вся бизнес-логика и проверки (не своё, цель в архиве, открытая тренировка)
    уже в db.merge_exercises, ровно как у кнопки «Объединить» в боте."""
    user_id = await _authed_user_id(request)
    body = await _json_body(request)
    target_id = _require(body, "target_id", int)
    source_id = _require(body, "source_id", int)
    # 404 раньше вызова db.merge_exercises: та под "invalid" склеивает и чужое,
    # и несуществующее, и совпадение id — снаружи это должно выглядеть как
    # обычное отсутствие ресурса, а не как единая проверка позже.
    await _owned_exercise(target_id, user_id)
    await _owned_exercise(source_id, user_id)
    journal: dict = {}
    outcome = await db.merge_exercises(
        user_id, keep_id=target_id, drop_id=source_id, journal_out=journal,
    )
    if outcome != db.MERGE_OK:
        code, message = {
            db.MERGE_TARGET_ARCHIVED: ("target_archived", "target exercise is archived"),
            db.MERGE_IN_ACTIVE_WORKOUT: ("active_workout", "one of the exercises is in the active workout"),
        }.get(outcome, ("bad_request", "cannot merge these exercises"))
        raise ApiError(409, code, message)
    row = await db.get_exercise(target_id)
    # merge_id — для «Разъединить» (POST /exercises/merges/{merge_id}/undo).
    # Поле добавочное: старые сборки читают карточку упражнения как раньше.
    return JSONResponse({**_exercise_json(row), "merge_id": journal.get("merge_id")})


async def undo_exercise_merge(request: Request) -> JSONResponse:
    """«Разъединить»: вернуть упражнение, снесённое объединением, с той же
    карточкой и id, и увезти обратно его подходы (см. db.undo_exercise_merge).
    Срок — config.MERGE_JOURNAL_RETENTION_DAYS."""
    user_id = await _authed_user_id(request)
    merge_id = request.path_params["merge_id"]
    outcome, restored_id, moved = await db.undo_exercise_merge(user_id, merge_id)
    if outcome == db.UNMERGE_NOT_FOUND:
        raise ApiError(404, "merge_not_found", "merge not found or already undone", key="exercise.unmerge_gone")
    if outcome == db.UNMERGE_NAME_TAKEN:
        raise ApiError(409, "name_conflict", "the restored exercise name is taken", key="exercise.unmerge_name_taken")
    if outcome == db.UNMERGE_IN_ACTIVE_WORKOUT:
        raise ApiError(409, "active_workout", "the exercise is in the active workout")
    restored = await db.get_exercise(restored_id)
    return JSONResponse({
        "restored_exercise_id": restored_id,
        "moved_back_sets": moved,
        "message": i18n.t("exercise.unmerged", name=restored["display_name"], n=moved),
    })


async def exercise_progress(request: Request) -> JSONResponse:
    """Все подходы по упражнению за всё время, старые сначала — для графика
    прогресса. Тот же db.list_sets_for_exercise, что у аналитики бота."""
    user_id = await _authed_user_id(request)
    exercise_id = int(request.path_params["exercise_id"])
    await _owned_exercise(exercise_id, user_id)
    rows = await db.list_sets_for_exercise(exercise_id)
    return JSONResponse(
        [
            {
                "workout_id": r["workout_id"],
                "started_at": r["started_at"],
                "weight": r["weight"],
                "reps": r["reps"],
                "rpe": r["rpe"],
                "load_weight": r["load_weight"] if r["load_weight"] is not None else r["weight"],
                # Кардио-подход: секунды и метры; у силового null.
                "duration_sec": r["duration_sec"],
                "distance_m": r["distance_m"],
            }
            for r in rows
        ]
    )


# ---------- тренировки ----------

async def _owned_workout(workout_id: int, user_id: int):
    workout = await db.get_workout(workout_id)
    if workout is None or workout["user_id"] != user_id:
        raise ApiError(404, "not_found", "workout not found")
    return workout


_SUGGESTION_COOLDOWN_DAYS = 2
_SUGGESTION_RECENT_LIMIT = 2


async def _suggested_next_exercise(
    user_id: int, last_finished_id: Optional[int], done_ids: tuple[int, ...]
) -> Optional[dict[str, Any]]:
    """Что этот человек делал сразу после `last_finished_id` в прошлый раз —
    та же подсказка одним тапом, что бот строит в `_idle_view`
    (handlers/workout.py), только для REST: те же db-вызовы, то же решение,
    просто без aiogram-клавиатуры вокруг."""
    if last_finished_id is None:
        return None
    workout_id = await db.find_last_finished_workout_with_exercise(user_id, last_finished_id)
    if workout_id is None:
        return None
    nxt = await db.get_next_exercise_in_workout(workout_id, last_finished_id)
    if nxt is None or nxt["exercise_id"] == last_finished_id or nxt["exercise_id"] in done_ids:
        return None
    ex = await db.get_exercise(nxt["exercise_id"])
    if ex is None or ex["is_archived"]:
        return None
    return {"id": ex["id"], "name": ex["display_name"]}


async def next_exercise_suggestions(request: Request) -> JSONResponse:
    """Подсказки на экране «упражнение не выбрано» без плана — те же два
    источника, что и в боте (`handlers/workout._idle_view`): «что шло следом
    в прошлый раз» одним упражнением и до двух «обычно идёт после» / просто
    недавних, без повтора того, что уже открыто в этой тренировке или
    сделано за последние двое суток.

    Только для незапланированной тренировки: план (день программы, повтор)
    приложение уже строит на своей стороне (`ActiveWorkoutViewModel.plan`) и
    сюда за подсказкой не ходит вовсе, поэтому здесь ничего о плане не знают.
    """
    user_id = await _authed_user_id(request)
    last_finished_param = request.query_params.get("last_finished_id")
    last_finished_id: Optional[int] = None
    if last_finished_param:
        try:
            last_finished_id = int(last_finished_param)
        except ValueError as exc:
            raise ApiError(400, "bad_request", "last_finished_id must be int") from exc
        await _owned_exercise(last_finished_id, user_id)
    done_param = request.query_params.get("done_ids", "")
    try:
        done_ids = tuple(int(x) for x in done_param.split(",") if x)
    except ValueError as exc:
        raise ApiError(400, "bad_request", "done_ids must be a comma-separated list of ints") from exc

    suggested = await _suggested_next_exercise(user_id, last_finished_id, done_ids)
    exclude = done_ids + ((suggested["id"],) if suggested else ())
    cooldown = (timeutil.utc_now() - dt.timedelta(days=_SUGGESTION_COOLDOWN_DAYS)).isoformat(timespec="seconds")
    rows: list = []
    if last_finished_id is not None:
        rows = await db.list_common_followups(
            user_id, last_finished_id, limit=_SUGGESTION_RECENT_LIMIT,
            exclude_ids=exclude, not_used_since=cooldown,
        )
    if not rows:
        rows = await db.list_recent_exercises(
            user_id, limit=_SUGGESTION_RECENT_LIMIT, exclude_ids=exclude, not_used_since=cooldown
        )
    return JSONResponse(
        {
            "suggested": suggested,
            "recent": [{"id": r["id"], "name": r["display_name"]} for r in rows],
        }
    )


async def _owned_exercise(exercise_id: int, user_id: int):
    exercise = await db.get_exercise(exercise_id)
    if exercise is None or exercise["user_id"] != user_id:
        raise ApiError(404, "not_found", "exercise not found")
    return exercise


# Тот же потолок, что у кнопок «⚡ {название}» в живом трекере
# (keyboards.py:504-507): экран отводит под партнёров по суперсету не больше
# двух кнопок, третья туда физически не влезает.
_SUPERSET_PARTNER_LIMIT = 2


async def superset_partners(request: Request) -> JSONResponse:
    """Кандидаты на «⚡ партнёр по суперсету» для экрана выбора упражнения —
    те же db-вызов и те же исключения, что строит бот
    (`handlers/workout.py`, ветка `if open_ids:` в `_picker_screen_groups`),
    просто без aiogram-клавиатуры вокруг.

    Кандидатов считает `db.list_superset_partners` — переиспользуем её же,
    а не переписываем отбор по окнам подходов здесь: другой код,
    выбирающий тот же список другим SQL, разошёлся бы с ботом первым же
    изменением одной из копий.

    Исключения — ровно две, как у бота:
    - `open_ids` (query, через запятую) — вкладки, открытые в трекере прямо
      сейчас на клиенте. Это клиентское состояние (какие упражнения открыты
      табами), а не то, что можно вычислить по базе: свежеоткрытая без
      единого подхода вкладка на сервере может ещё не завести блок.
    - `db.list_opened_exercise_ids_for_workout(workout_id)` — всё, что в этой
      тренировке уже открывали, включая закрытые до этого момента вкладки
      без подходов. Без этого исключения кнопка предложила бы то, что
      человек только что закрыл.
    """
    user_id = await _authed_user_id(request)
    exercise_id = int(request.path_params["exercise_id"])
    await _owned_exercise(exercise_id, user_id)

    workout_param = request.query_params.get("workout_id")
    if not workout_param:
        raise ApiError(400, "bad_request", "workout_id is required")
    try:
        workout_id = int(workout_param)
    except ValueError as exc:
        raise ApiError(400, "bad_request", "workout_id must be int") from exc
    await _owned_workout(workout_id, user_id)

    open_param = request.query_params.get("open_ids", "")
    try:
        open_ids = tuple(int(x) for x in open_param.split(",") if x)
    except ValueError as exc:
        raise ApiError(400, "bad_request", "open_ids must be a comma-separated list of ints") from exc

    already_opened = await db.list_opened_exercise_ids_for_workout(workout_id)
    exclude_ids = tuple(set(open_ids) | set(already_opened))
    partners = await db.list_superset_partners(
        user_id, exercise_id, limit=_SUPERSET_PARTNER_LIMIT, exclude_ids=exclude_ids
    )
    return JSONResponse({"partners": [{"id": p["id"], "name": p["display_name"]} for p in partners]})


async def _find_block_for_exercise(workout_id: int, exercise_id: int) -> Optional[int]:
    for block in await db.list_blocks_for_workout(workout_id):
        for be in await db.get_block_exercises(block["id"]):
            if be["exercise_id"] == exercise_id:
                return block["id"]
    return None


async def _block_for_exercise(workout_id: int, exercise_id: int) -> int:
    """Блок этого упражнения в тренировке — существующий (первый попавшийся,
    без суперсетов на этом этапе) или новый одиночный.

    Поиск и создание — одним вызовом db, под её `_write_lock`: делать это
    двумя вызовами отсюда нельзя, между ними параллельные запросы «запиши
    подход» успевали завести по блоку каждый (см. докстринг
    db.get_or_create_single_block_for_exercise)."""
    return await db.get_or_create_single_block_for_exercise(workout_id, exercise_id)


def _require_open(workout) -> None:
    """Писать подходы можно в незаконченную тренировку — и в живую, и в
    заносимую задним числом. Статусов ровно три (`active`, `backfill`,
    `finished`), поэтому проверяется именно `finished`, а не равенство
    `active`: иначе занесение задним числом отвергалось бы как «уже
    закончена», хотя закончена она не была."""
    if workout["status"] == "finished":
        raise ApiError(409, "workout_finished", "workout is already finished")


async def _replay_into_finished(workout, user_id: int, body: dict[str, Any]):
    """Повтор подхода из очереди приложения в тренировку, которую успели
    закончить, — когда под этим ключом подход в ней УЖЕ записан: строки этих
    подходов (по порядку), иначе `None` (тренировка открыта, ключа нет или он
    от другой тренировки — дальше обычный путь, для закрытой это 409).

    Без этого досылка, чей первый ответ потерялся, а потом тренировку
    закончили (в том числе тем же телефоном), получала 409 «закончена» про
    подход, который на самом деле лежит в истории, и приложение объявляло его
    потерянным."""
    if workout["status"] != "finished":
        return None
    key = common.optional_str(body, "idempotency_key")
    if not key:
        return None
    ids = await db.replayed_set_ids(user_id, workout["id"], key)
    if not ids:
        return None
    return [await db.get_set(set_id) for set_id in ids]


async def active_workout(request: Request) -> JSONResponse:
    user_id = await _authed_user_id(request)
    workout = await db.get_active_workout(user_id)
    if workout is None:
        return JSONResponse(None)
    data = await _workout_detail_json(workout)
    # Вопрос «сколько ты сейчас весишь» (db.bodyweight_prompt_for) — тот же,
    # что в ответе записи подхода: приложение, открытое посреди тренировки,
    # видит его и без нового подхода.
    data["bodyweight_prompt"] = await db.bodyweight_prompt_for(user_id, workout["id"])
    return JSONResponse(data)


async def start_workout(request: Request) -> JSONResponse:
    """`routine_id` в теле — необязательный: старое приложение шлёт пустое
    тело и получает тренировку «с нуля», как раньше. Без привязки к дню
    программы `db.next_program_day` не может продвинуться дальше первого
    дня — ровно то, что уже делает бот в _begin_routine_workout, здесь тот
    же db.create_workout(routine_id=...) через get_or_create_active_workout.

    Офлайн: необязательные `client_id` и `started_at`, см. ниже и
    db.get_or_create_workout_by_client_id."""
    user_id = await _authed_user_id(request)
    body = await _json_body(request) if await request.body() else {}
    routine_id = common.optional_int(body, "routine_id")
    if routine_id is not None:
        await api_v1_programs._owned_routine(routine_id, user_id)
    # Офлайн-синхронизация: `client_id` (UUID с телефона) делает старт
    # идемпотентным, `started_at` — реальным моментом старта на телефоне. Без
    # client_id `started_at` не принимается: без метки повтор не отличить от
    # новой тренировки, а пустую активную и так подхватывает обычный старт.
    client_id = common.client_id(body)
    started_at = common.client_moment(body, "started_at")
    if started_at is not None and client_id is None:
        raise ApiError(
            400, "bad_request", "started_at requires client_id", key="input.client_id_required"
        )
    if client_id is None:
        workout_id, created = await db.get_or_create_active_workout(user_id, routine_id=routine_id)
        adopted = None
    else:
        workout_id, created, adopted = await db.get_or_create_workout_by_client_id(
            user_id, client_id,
            started_at.isoformat(timespec="seconds") if started_at else None,
            routine_id=routine_id,
        )
    workout = await db.get_workout(workout_id)
    payload = _workout_json(workout)
    if adopted is not None:
        # Только в ответе на старт по client_id (приложению, досылающему
        # офлайн-тренировку): `true` — телефон тренировку не заводил, это уже
        # шедшая активная (из бота или с другого устройства), и закончить её
        # за человека досылкой нельзя — подходы добавить можно.
        payload["adopted"] = adopted
    return JSONResponse(payload, status_code=201 if created else 200)


async def discard_active_workout(request: Request) -> JSONResponse:
    """Снести активную тренировку целиком — «начал по ошибке» или «передумал».
    Законченную так не тронуть: у неё уже есть история, отменять нечего, это
    правит только finish_workout (заметка) или ничего вовсе."""
    user_id = await _authed_user_id(request)
    workout = await db.get_active_workout(user_id)
    if workout is None:
        raise ApiError(404, "not_found", "no active workout")
    await db.discard_workout(workout["id"])
    return JSONResponse({"discarded": True})


async def backfill_workout(request: Request) -> JSONResponse:
    """Открытая тренировка, заносимая задним числом, или `null`.

    Отдельно от `/workouts/active`: у них разные статусы и разный смысл на
    экране. Живая тренировка идёт прямо сейчас и показывает таймер, занесение
    задним числом — это форма за прошлый день, и подсовывать её под кнопку
    «Продолжить тренировку» значило бы врать про то, что происходит.
    """
    user_id = await _authed_user_id(request)
    workout = await db.get_backfill_workout(user_id)
    if workout is None:
        return JSONResponse(None)
    return JSONResponse(await _workout_detail_json(workout))


async def start_backfill_workout(request: Request) -> JSONResponse:
    """Начать занесение тренировки за прошедший день.

    Незаконченное занесение уже есть — отдаём его, а не заводим второе: две
    открытые формы за разные дни человек различить не сможет, а брошенная
    останется в базе навсегда (у неё нет ни таймера, ни экрана, который о ней
    напомнит). Хочется другой день — сначала это, кнопкой «Отменить».

    Проверка и вставка — одним вызовом db.get_or_create_backfill_workout под
    общим _write_lock, а не get_backfill_workout + create_workout по
    отдельности: иначе два параллельных запроса (бот и приложение, или
    двойной тап) оба видели «занесения нет» и заводили по своему — второй
    навсегда зависал призраком, невидимым для get_backfill_workout
    (ORDER BY id LIMIT 1 всегда возвращает первый). Тот же инцидент уже был
    закрыт для активной тренировки в db.get_or_create_active_workout.
    """
    user_id = await _authed_user_id(request)
    body = await _json_body(request)
    date = common.parse_date(_require(body, "date", str))
    # Будущим днём тренировки не бывает: это занесение того, что уже сделано.
    # Сегодня — по часовому поясу пользователя, а не по UTC сервера.
    await common.reject_future_date(date, user_id)

    # Момент — timeutil.backdated_moment, общий с ботом (handlers.backfill).
    # Раньше тут стоял голый полдень UTC с обещанием «не даёт сдвигов ни при
    # одном обитаемом офсете» — неправда: метка в UTC, местный день считается
    # прибавлением офсета (db._local_day), и у UTC+13/+14 12:00 UTC — это уже
    # следующие сутки.
    workout_id, created = await db.get_or_create_backfill_workout(
        user_id, timeutil.backdated_moment(date, await db.user_tz_offset(user_id))
    )
    workout = await db.get_workout(workout_id)
    return JSONResponse(await _workout_detail_json(workout), status_code=201 if created else 200)


async def discard_backfill_workout(request: Request) -> JSONResponse:
    user_id = await _authed_user_id(request)
    workout = await db.get_backfill_workout(user_id)
    if workout is None:
        raise ApiError(404, "not_found", "no backfill workout")
    await db.discard_workout(workout["id"])
    return JSONResponse({"discarded": True})


def _translate_write_race(handler):
    """Запись подхода, обогнанная удалением или закрытием тренировки.

    Проверка `_require_open` и сама вставка — не одна транзакция: между ними
    приложение успевало удалить или закончить тренировку, и вставка падала на
    внешнем ключе голым 500. Здесь это то же, что и проверка выше, только
    поздно: 404 (тренировки нет) или 409 `workout_finished`. Любая другая
    IntegrityError — настоящая, её не глотаем."""

    @functools.wraps(handler)
    async def wrapper(request: Request) -> JSONResponse:
        try:
            return await handler(request)
        except sqlite3.IntegrityError:
            workout = await db.get_workout(int(request.path_params["workout_id"]))
            if workout is None:
                raise ApiError(404, "not_found", "workout not found") from None
            _require_open(workout)
            raise

    return wrapper


@_translate_write_race
async def log_set(request: Request) -> JSONResponse:
    user_id = await _authed_user_id(request)
    workout_id = int(request.path_params["workout_id"])
    workout = await _owned_workout(workout_id, user_id)
    body = await _json_body(request)
    replay = await _replay_into_finished(workout, user_id, body)
    if replay is not None:
        return JSONResponse({**_set_json(replay[0]), "is_record": False}, status_code=201)
    _require_open(workout)
    exercise_id = _require(body, "exercise_id", int)
    exercise = await _owned_exercise(exercise_id, user_id)
    # Кардио — время `duration_sec` и необязательная дистанция `distance_m`,
    # вес и повторы не нужны (пишутся нулями). Время у силового — 400.
    cardio = common.cardio_set_fields(body, exercise)
    if cardio is not None:
        weight, reps, rpe = 0.0, 0, None
    else:
        # Те же границы, что у parser.py и у правки уже записанного подхода
        # (api_v1_account): живая запись не должна принимать вес -100 и 10^9
        # повторов, которые её же редактор отвергает с 400.
        if "weight" not in body:
            raise ApiError(400, "bad_request", "missing field: weight")
        weight = common.set_weight(body["weight"])
        if "reps" not in body:
            raise ApiError(400, "bad_request", "missing field: reps")
        reps = common.set_reps(body["reps"])
        rpe = common.set_rpe(body.get("rpe"))
    # Ключ попытки — необязательный: старые сборки приложения его не шлют, и
    # тогда append_set работает буквально как раньше (см. её докстринг). Когда
    # он есть, это ключ, заведённый в момент нажатия кнопки на телефоне (а не
    # в момент отправки) — так повтор из офлайн-очереди после отвалившегося
    # интернета несёт тот же ключ и не заводит второй подход.
    idempotency_key = common.optional_str(body, "idempotency_key")
    # Момент подхода, если он записан без связи и досылается позже.
    created_at = common.set_created_at(body, workout)
    common.reject_weight_on_reps_only(exercise, weight)
    block_id = await _block_for_exercise(workout_id, exercise_id)
    # Откуда подход — для события `set_logged`: кнопка повторов на экране
    # блокировки шлёт `lock_screen` (и её досылка из очереди тоже).
    # Необязательное: старые сборки не шлют, тогда `app`.
    source = lifecycle_events.client_set_source(body.get("source"))
    # Как набран: приложение говорит само (reps_button | wheel | typed);
    # старая сборка не говорит — кнопка или барабан, «tap». Экран блокировки и
    # часы база помечает сама, по `source`.
    how = lifecycle_events.client_set_input(body.get("input"))
    if how is None and source not in ("lock_screen", "watch"):
        how = "tap"
    with lifecycle_events.set_input(how):
        set_id = await db.append_set(
            block_id, exercise_id, 0, weight, reps, rpe,
            user_id=user_id, idempotency_key=idempotency_key, created_at=created_at,
            analytics_source=source,
            duration_sec=cardio[0] if cardio else None,
            distance_m=cardio[1] if cardio else None,
        )
    cur = await db.conn().execute("SELECT * FROM sets WHERE id = ?", (set_id,))
    row = await cur.fetchone()
    user = await db.get_user(user_id)
    # Тот же 🔥, что бот ставит реакцией на сообщение с подходом
    # (handlers.workout._sets_beat_record) — здесь это поле в ответе, а не
    # реакция: у приложения нет своих Telegram-сообщений на подход. У кардио
    # рекордов пока нет.
    is_record = cardio is None and await view_builder.sets_beat_record(
        exercise_id, workout_id, [(weight, reps, rpe)], user["e1rm_formula"]
    )
    return JSONResponse(
        {
            **_set_json(row),
            "is_record": is_record,
            "bodyweight_prompt": await db.bodyweight_prompt_for(user_id, workout_id),
        },
        status_code=201,
    )


def _reps_only_parsed(exercise, parsed):
    """Строка подходов для упражнения «только повторы»: голые повторы — вес 0
    (а не вес прошлого подхода), явный вес ≠ 0 — 400 с подсказкой тренера.
    У остальных упражнений — как разобрано."""
    if not seed_data.exercise_is_reps_only(exercise):
        return parsed
    reps_only = parser.as_reps_only(parsed)
    if reps_only is None:
        common.reject_weight_on_reps_only(
            exercise, next(ps.weight for ps in parsed if not ps.weight_omitted and ps.weight)
        )
    return reps_only


@_translate_write_race
async def log_sets_from_text(request: Request) -> JSONResponse:
    """Подход (или несколько) одной строкой — «100 8», «100 8, 100 7, 95 8»,
    «100x8x3», «8», «100 8 @9», «80 кг 8 раз».

    Это главный способ записи в боте, и он не переносится в три числовых поля:
    строка умеет то, чего поля не умеют физически — несколько подходов за один
    ввод, повтор веса с прошлого подхода голыми повторами, RPE суффиксом,
    единицы словами. Поэтому разбор живёт на сервере и ровно тот же
    (`parser.parse_sets_line`), что у бота: два разных разбора одной и той же
    строки разъехались бы на первой же правке грамматики.

    Ошибка разбора отдаётся 400 с текстом ИЗ ИСКЛЮЧЕНИЯ, а не машинным кодом:
    `ParseError.message` уже локализован и написан голосом тренера («Не понял
    вес. Напиши число, например 80»), и клиенту его надо показать дословно.
    Единственное место в `/v1`, где сервер отдаёт человеческий текст ошибки, —
    и поэтому язык берём явно из users.lang через `i18n.use_lang`: без него
    сообщение приедет на языке того, кто первым дёрнул модуль в этом процессе
    (ловушка описана в CLAUDE.md).

    Подозрительный ввод («8 60» — 8 кг × 60 повторов, «1400 5» после рабочих
    140) бот переспрашивает до записи (handlers.workout._weight_confirm_prompt).
    Приложение просит того же флагом `confirm_suspicious: true` — тогда на
    подозрительной строке без `confirmed: true` ничего не пишется, а в ответ
    уходит 200 (не 201: записи не было) с вопросом тренера — см.
    `_suspicious_line_answer`. Без флага — как раньше: выпущенные сборки
    приложения флага не шлют, и для них строка пишется как разобрана.
    """
    user_id = await _authed_user_id(request)
    workout_id = int(request.path_params["workout_id"])
    workout = await _owned_workout(workout_id, user_id)
    body = await _json_body(request)
    replay = await _replay_into_finished(workout, user_id, body)
    if replay is not None:
        return JSONResponse({"sets": [_set_json(r) for r in replay]}, status_code=201)
    _require_open(workout)
    exercise_id = _require(body, "exercise_id", int)
    text = str(_require(body, "text", str)).strip()
    if not text:
        raise ApiError(400, "bad_request", "text must not be empty", key="api.error.text_empty")
    idempotency_key = common.optional_str(body, "idempotency_key")
    exercise = await _owned_exercise(exercise_id, user_id)

    user = await db.get_user(user_id)
    if seed_data.is_cardio(exercise):
        return await _log_cardio_from_text(workout, exercise_id, text, body, user, idempotency_key)
    with i18n.use_lang(user["lang"] if user else "ru"):
        try:
            parsed = parser.parse_sets_line(text)
        except parser.ParseError as exc:
            # Машинный код всё равно есть — клиенту иногда надо отличить
            # «не разобрал» от «сервер лёг», — но показывать он должен message.
            raise ApiError(400, "unparsed_input", "set line not parsed", human=exc.message) from exc
        parsed = _reps_only_parsed(exercise, parsed)

    if body.get("confirm_suspicious") is True and body.get("confirmed") is not True:
        answer = await _suspicious_line_answer(
            workout, exercise_id, parsed, user_id, user, idempotency_key
        )
        if answer is not None:
            return JSONResponse(answer, status_code=200)

    # Строка «100 8» из поля приложения; кнопки, собирающие строку, назовут себя сами.
    with lifecycle_events.set_input(lifecycle_events.client_set_input(body.get("input")) or "typed"):
        created = await _store_parsed_sets(
            workout_id, exercise_id, parsed, user_id=user_id, idempotency_key=idempotency_key,
            created_at=common.set_created_at(body, workout),
        )
    return JSONResponse(
        {"sets": created, "bodyweight_prompt": await db.bodyweight_prompt_for(user_id, workout_id)},
        status_code=201,
    )


async def _log_cardio_from_text(
    workout, exercise_id: int, text: str, body: dict[str, Any], user, idempotency_key: Optional[str]
) -> JSONResponse:
    """Строка кардио-подхода — «25», «5 км 28 мин», «5.2km 28:30» — тем же
    разбором, что у бота (parser.parse_cardio_line). Ошибка — 400 с подсказкой
    тренера на языке атлета, как у строки подходов."""
    with i18n.use_lang(user["lang"] if user else "ru"):
        try:
            cardio = parser.parse_cardio_line(text)
        except parser.ParseError as exc:
            raise ApiError(400, "unparsed_input", "cardio line not parsed", human=exc.message) from exc
    set_row = await _append_cardio_set(
        workout, exercise_id, cardio, body, idempotency_key,
        lifecycle_events.client_set_input(body.get("input")) or "typed",
    )
    return JSONResponse({"sets": [_set_json(set_row)], "bodyweight_prompt": None}, status_code=201)


async def _append_cardio_set(
    workout, exercise_id: int, cardio: "parser.ParsedCardio", body: dict[str, Any],
    idempotency_key: Optional[str], how: str,
):
    """Записать разобранный кардио-подход (строкой или голосом) в открытую
    тренировку; `how` — способ ввода для события set_logged."""
    block_id = await _block_for_exercise(workout["id"], exercise_id)
    with lifecycle_events.set_input(how):
        set_id = await db.append_set(
            block_id, exercise_id, 0, 0.0, 0, None,
            user_id=workout["user_id"], idempotency_key=idempotency_key,
            created_at=common.set_created_at(body, workout),
            duration_sec=cardio.duration_sec, distance_m=cardio.distance_m,
        )
    return await db.get_set(set_id)


def _line_number(value: float) -> str:
    """Число для строки подхода, которую клиент отправит обратно: «60», «62.5» —
    без локальной запятой и без единиц, чтобы её разобрал тот же parser."""
    return f"{value:g}"


async def _suspicious_line_answer(
    workout, exercise_id: int, parsed, user_id: int, user, idempotency_key: Optional[str]
) -> Optional[dict[str, Any]]:
    """Ответ «сначала спроси» на подозрительную строку — или None, если всё в
    порядке и строку надо писать.

    Проверки — те же функции, что у бота (`set_sanity.find_suspicion`), и на тех
    же данных: «прошлый раз» — последняя законченная тренировка с этим
    упражнением (у занесения задним числом его нет, как и у бота), «уже
    сегодня» — подходы упражнения в этой тренировке, голые повторы — с весом
    прошлого подхода, как их запишет `db.store_parsed_sets`.

    Ответ ничего не пишет — ни подходов, ни строки ключа попытки: тот же
    `idempotency_key` придёт ещё раз вместе с `confirmed: true` (или с
    исправленной строкой) и должен записать её как первую попытку. А если под
    ключом уже что-то записано (повтор после потерянного ответа), спрашивать
    поздно и незачем — строка уходит в обычный путь, который вернёт записанное.

    Форма: `{"sets": [], "needs_confirmation": true, "question": "…",
    "suggestion": {"text": "60 8", "weight": 60, "reps": 8} | null}`.
    `suggestion` — только когда смутили повторы (вес и повторы, похоже,
    перепутаны местами) в строке из одного подхода: её клиент может отправить
    вместо исходной.
    """
    if idempotency_key and await db.replayed_set_ids(user_id, workout["id"], idempotency_key):
        return None
    history = await db.list_sets_for_exercise(exercise_id, exclude_workout_id=workout["id"])
    session = [r for r in history if r["workout_id"] == history[-1]["workout_id"]] if history else []
    last_session = (
        None if workout["status"] == "backfill"
        else [(r["weight"], r["reps"], r["rpe"]) for r in session]
    )
    today = await db.list_sets_for_workout_exercise(workout["id"], exercise_id)
    today_sets = [(r["weight"], r["reps"]) for r in today]
    # Голые повторы первым подходом — вес первого подхода прошлого раза, тем же
    # правилом, что запишет db.store_parsed_sets (analytics.first_set).
    first = analytics.first_set(session)
    prev_weight = today[-1]["weight"] if today else (first["weight"] if first else 0.0)
    resolved = []
    for ps in parsed:
        weight = prev_weight if (ps.weight_omitted and prev_weight) else ps.weight
        resolved.append(parser.ParsedSet(
            weight=weight, reps=ps.reps, rpe=ps.rpe, unit_explicit=ps.unit_explicit
        ))
        prev_weight = weight

    with i18n.use_lang(user["lang"] if user else "ru"):
        found = set_sanity.find_suspicion(last_session, resolved, user["unit"], today_sets)
        if found is None:
            return None
        # Вес, который подставили мы сами (голые повторы), — не повод спрашивать
        # «10кг? в прошлый раз 75»: атлет его не писал, это его же первый подход
        # прошлого раза.
        if found.kind == set_sanity.KIND_WEIGHT and all(ps.weight_omitted for ps in parsed):
            return None
        question = f"{found.text}\n{i18n.t('workout.log_confirm_question')}"

    suggestion = None
    if found.kind == set_sanity.KIND_REPS and len(resolved) == 1:
        ps = resolved[0]
        swap = set_sanity.swapped(ps.weight, ps.reps)
        if swap is not None:
            weight, reps = swap
            text = f"{_line_number(weight)} {reps}"
            if ps.rpe is not None:
                text += f" @{_line_number(ps.rpe)}"
            suggestion = {"text": text, "weight": weight, "reps": reps}
    return {"sets": [], "needs_confirmation": True, "question": question, "suggestion": suggestion}


async def _store_parsed_sets(
    workout_id: int,
    exercise_id: int,
    parsed,
    *,
    user_id: Optional[int] = None,
    idempotency_key: Optional[str] = None,
    created_at: Optional[str] = None,
) -> list[dict[str, Any]]:
    """Общий хвост log_sets_from_text и log_set_from_voice: `parser.parse_sets_line`
    (или голос → та же структура через voice_parse) уже дал список подходов —
    остаётся разнести голые повторы по весу прошлого подхода и записать блок.

    Вынесено при добавлении голосового ввода (`log_set_from_voice`), чтобы у
    двух источников одной и той же строки (текст и расшифрованный голос) не
    завелось двух копий этой логики.

    Сама запись и разнесение голых повторов теперь в db.store_parsed_sets: это
    даёт одну строку одному ключу попытки, а не по подходу, и всей пачке —
    одну атомарную критическую секцию (см. её докстринг).
    """
    block_id = await _block_for_exercise(workout_id, exercise_id)
    items = [(p.weight_omitted, p.weight, p.reps, p.rpe) for p in parsed]
    set_ids = await db.store_parsed_sets(
        workout_id, block_id, exercise_id, items,
        user_id=user_id, idempotency_key=idempotency_key, created_at=created_at,
    )
    created = []
    for set_id in set_ids:
        row = await db.get_set(set_id)
        created.append(_set_json(row))
    return created


@_translate_write_race
async def log_set_from_voice(request: Request) -> JSONResponse:
    """Тот же подход, что `log_sets_from_text`, только голосом («сто на
    восемь» вместо «100 8») — HTTP-версия `handlers/workout.py::log_set_voice`.

    Три шага ровно как у бота, никаких новых:
    1. расшифровка (`api_v1_voice.transcribe` → `ai_trainer.transcribe_voice`,
       та же функция, что зовёт бот — лимиты размера/длительности и формат
       см. в докстринге `api_v1_voice`);
    2. текст расшифровки → числа (`voice_parse.transcript_to_sets_line_with_hint`,
       тот же парсер слов-чисел, что у бота, — распознаёт "сто на восемь" в
       "100 8" и отдельно сигналит про отброшенное число подходов, см. его
       докстринг);
    3. "100 8" → подходы (`parser.parse_sets_line` + `_store_parsed_sets`) —
       то же самое, что делает `log_sets_from_text` с введённым текстом.

    Неразобранное (пустая расшифровка ИЛИ расшифровка без узнаваемых чисел) —
    один и тот же 400 `unparsed_input`, как и у бота (`workout.voice_parse_failed`
    не различает эти два случая, см. `handlers/workout.py::log_set_voice`).
    """
    user_id = await _authed_user_id(request)
    workout_id = int(request.path_params["workout_id"])
    workout = await _owned_workout(workout_id, user_id)
    body = await _json_body(request)
    # Повтор уже записанной попытки в закрытую тренировку — ДО расшифровки:
    # платить за транскрипцию ради ответа «уже записано» незачем.
    replay = await _replay_into_finished(workout, user_id, body)
    if replay is not None:
        return JSONResponse(
            {"sets": [_set_json(r) for r in replay], "transcript": "", "dropped_sets": 0},
            status_code=201,
        )
    _require_open(workout)
    exercise_id = _require(body, "exercise_id", int)
    idempotency_key = common.optional_str(body, "idempotency_key")
    exercise = await _owned_exercise(exercise_id, user_id)
    cardio = seed_data.is_cardio(exercise)

    user = await db.get_user(user_id)
    with i18n.use_lang(user["lang"] if user else "ru"):
        transcript = await api_v1_voice.transcribe(
            body,
            user_id,
            not_configured_message=i18n.t("ai.screen.voice_not_configured"),
            too_long_message=i18n.t("ai.screen.voice_too_long"),
            too_big_message=i18n.t(
                "ai.screen.voice_too_big", mb=api_v1_voice.MAX_VOICE_BYTES // (1024 * 1024)
            ),
            transcribe_failed_message=i18n.t("ai.screen.voice_transcribe_failed"),
        )
        if cardio:
            # Кардио голосом: «двадцать пять минут», «5 км 28 минут» — та же
            # расшифровка (и та же квота голоса), дальше разбор строки кардио.
            line = voice_parse.transcript_to_cardio_line(transcript)
            try:
                parsed_cardio = parser.parse_cardio_line(line) if line else None
            except parser.ParseError:
                parsed_cardio = None
            if parsed_cardio is None:
                raise ApiError(
                    400, "unparsed_input", "no cardio time in transcript",
                    human=i18n.t("workout.voice_cardio_failed", heard=""),
                )
    if cardio:
        set_row = await _append_cardio_set(
            workout, exercise_id, parsed_cardio, body, idempotency_key, "voice"
        )
        return JSONResponse(
            {
                "sets": [_set_json(set_row)], "transcript": transcript, "dropped_sets": 0,
                "bodyweight_prompt": None,
            },
            status_code=201,
        )
    with i18n.use_lang(user["lang"] if user else "ru"):
        line, dropped_sets = voice_parse.transcript_to_sets_line_with_hint(transcript)
        parsed = None
        if line:
            try:
                parsed = parser.parse_sets_line(line)
            except parser.ParseError:
                parsed = None
        if not parsed:
            raise ApiError(400, "unparsed_input", "empty transcript", key="ai.screen.voice_empty")
        parsed = _reps_only_parsed(exercise, parsed)

    with lifecycle_events.set_input("voice"):
        created = await _store_parsed_sets(
            workout_id, exercise_id, parsed, user_id=user_id, idempotency_key=idempotency_key,
            created_at=common.set_created_at(body, workout),
        )
    return JSONResponse(
        {
            "sets": created, "transcript": transcript, "dropped_sets": dropped_sets,
            "bodyweight_prompt": await db.bodyweight_prompt_for(user_id, workout_id),
        },
        status_code=201,
    )


async def _optional_set_id(request: Request) -> Optional[int]:
    """`set_id` для delete_last_set — из query или из JSON-тела, если есть."""
    raw = request.query_params.get("set_id")
    if raw is not None:
        try:
            return int(raw)
        except ValueError as exc:
            raise ApiError(400, "bad_request", "set_id must be int") from exc
    if not await request.body():
        return None
    body = await _json_body(request)
    value = body.get("set_id")
    if value is None:
        return None
    if not isinstance(value, int) or isinstance(value, bool):
        raise ApiError(400, "bad_request", "set_id must be int")
    return value


async def delete_last_set(request: Request) -> JSONResponse:
    """Убрать последний подход этого упражнения — правка опечатки веса/повторов
    сразу после записи, тем же приёмом, что «↩️ Отменить» в боте.

    Необязательный `set_id` (query `?set_id=…` или JSON-тело `{"set_id": …}`)
    — id подхода, который клиент видит последним. С ним ручка идемпотентна:
    повтор после потерянного ответа находит подход уже удалённым и отвечает
    200 `{"id": set_id, "already_deleted": true}`, а не сносит следующий;
    если после этого подхода уже записан другой того же упражнения — 409
    `set_not_last`, ничего не удалено (удалять молча не тот подход хуже, чем
    переспросить: клиент перечитает тренировку). Без `set_id` — прежнее
    поведение: удаляется текущий последний, каким бы он ни был."""
    user_id = await _authed_user_id(request)
    workout_id = int(request.path_params["workout_id"])
    exercise_id = int(request.path_params["exercise_id"])
    workout = await _owned_workout(workout_id, user_id)
    _require_open(workout)
    set_id = await _optional_set_id(request)
    if set_id is not None:
        outcome, deleted = await db.delete_set_if_last_for_exercise(
            workout_id, exercise_id, set_id
        )
        if outcome == "gone":
            return JSONResponse({"id": set_id, "already_deleted": True})
        if outcome == "elsewhere":
            raise ApiError(404, "not_found", "set not found for this exercise in this workout")
        if outcome == "not_last":
            raise ApiError(409, "set_not_last", "a newer set of this exercise exists")
        await on_workout_edited(workout_id)
        return JSONResponse(_set_json(deleted))
    block_id = await _find_block_for_exercise(workout_id, exercise_id)
    if block_id is None:
        raise ApiError(404, "not_found", "exercise has no sets in this workout")
    # Не delete_last_set_in_block: в суперсете это снесло бы последний подход
    # ЛЮБОГО упражнения блока, если его логировали позже — здесь нужен именно
    # последний подход exercise_id.
    deleted = await db.delete_last_set_for_exercise_in_block(block_id, exercise_id)
    if deleted is None:
        raise ApiError(404, "not_found", "exercise has no sets in this workout")
    # Тот же хвост, что у DELETE /workouts/{id}/sets/{set_id}: снятый
    # последний подход не должен оставлять за собой блок-призрак
    # («упражнение есть, подходов нет»). Два способа отменить подход обязаны
    # давать один и тот же экран.
    await on_workout_edited(workout_id)
    return JSONResponse(_set_json(deleted))


# ---------- награды за завершённую тренировку ----------

_ai_comment_tasks: set[asyncio.Task] = set()
"""Живые ссылки на фоновые задачи генерации комментария.

asyncio держит задачу только слабой ссылкой: без этого множества сборщик
мусора вправе убить её на середине запроса к модели, и комментарий не
появится никогда — молча, без единой строки в логе.
"""

_ai_comment_inflight: dict[int, asyncio.Task] = {}
"""Генерация комментария, которая летит прямо сейчас, — по id тренировки.

Одна запись на тренировку на оба входа: фоновый после finish
(_spawn_ai_comment) и ручной POST /workouts/{id}/ai-comment. Второй вход,
заставший запись, не заказывает модель заново, а ждёт ту же задачу: два тапа
«Разобрать» подряд или тап, пока ещё пишется автоматический комментарий, —
это один платный вызов, а не два.

Приём тот же, что у busy_lock.try_claim (проверка и запись без `await`
между ними, одна реплика — см. инвариант там же), только в наборе лежит
задача, а не голый id: busy_lock отказал бы второму тапу 429 «ещё думаю»,
а здесь у второго есть что подождать — ровно тот ответ, который он и просил.
Ключ — тренировка, а не человек: комментарий к одной тренировке не должен
держать разбор другой, и с чатом тренера (api_v1_ai._busy) он не делит
ничего, кроме дневного потолка денег.
"""


async def _write_ai_comment(user_id: int, workout_id: int) -> Optional[str]:
    """Та же пара шагов, что делает бот в фоне после финиша
    (handlers.workout._attach_ai_comment): спросить модель и положить ответ в
    workouts.ai_comment. Правки сообщения, которая есть у бота, здесь нет —
    приложение забирает готовое через GET /workouts/{id}/ai-comment.

    Возвращает сохранённый текст или None, если генерация сорвалась. Любое
    исключение гасится здесь: у фоновой задачи уже нет запроса, которому его
    отдать, а необработанное исключение в задаче видно только под конец
    процесса строкой «Task exception was never retrieved». Ручной POST узнаёт
    о срыве по None и отвечает 502 сам.

    Сохранённый комментарий перечитывается ПЕРЕД моделью, уже внутри
    застолблённой задачи: предыдущая генерация могла дописать его между тем,
    как вызывающий прочитал тренировку, и тем, как застолбил запись в
    _ai_comment_inflight (между ними есть `await`). Здесь этот разрыв закрыт —
    прежняя задача пишет в базу раньше, чем освобождает запись.
    """
    try:
        workout = await db.get_workout(workout_id)
        if workout is not None and workout["ai_comment"] is not None:
            return workout["ai_comment"]
        # HARD-стоп по деньгам (платный вызов без личной квоты): фоновой задаче
        # некому показать отказ, она просто не идёт к модели.
        if await ai_limits.hard_stop_block() is not None:
            return None
        comment = await ai_trainer.comment_on_workout(user_id, workout_id)
        await db.set_workout_ai_comment(workout_id, comment)
        return comment
    except Exception:
        logger.exception("AI trainer workout comment failed for workout %s", workout_id)
        return None


def _ai_comment_task(user_id: int, workout_id: int) -> asyncio.Task:
    """Генерация комментария к этой тренировке — уже летящая или новая.

    Между чтением _ai_comment_inflight и записью в него нет ни одного
    `await`, поэтому два параллельных входа не могут оба решить «никто не
    генерирует» (см. докстринг _ai_comment_inflight). Запись снимается, когда
    задача закончилась, любым исходом."""
    task = _ai_comment_inflight.get(workout_id)
    if task is not None:
        return task
    task = asyncio.create_task(_write_ai_comment(user_id, workout_id))
    _ai_comment_inflight[workout_id] = task
    _ai_comment_tasks.add(task)

    def _release(done: asyncio.Task) -> None:
        _ai_comment_tasks.discard(done)
        if _ai_comment_inflight.get(workout_id) is done:
            del _ai_comment_inflight[workout_id]

    task.add_done_callback(_release)
    return task


async def _spawn_ai_comment(request: Request, user_id: int, workout_id: int, user, workout) -> bool:
    """Запустить генерацию комментария в фоне — если он нужен и возможен.

    Условия те же, что у бота (`needs_ai_comment` в
    handlers.workout._finalize_workout): комментария ещё нет, тумблер
    `ai_comments_enabled` включён и провайдер настроен. Без проверки
    is_configured каждая тренировка заводила бы задачу, которая сразу падает.

    Плюс одно условие, которого у бота нет: согласие на передачу данных AI
    (common.ai_consent_given, то же правило, что у 403 в ручках тренера).
    Тумблер и согласие — разные настройки: человек, отозвавший согласие в
    приложении, но не выключивший «🤖 Комментарии тренера», иначе продолжал
    бы отправлять модели каждую тренировку (App Store 5.1.2(i)). Пропуск
    молчаливый — комментарий необязателен, а GET .../ai-comment отдаст null,
    ровно как при выключенном тумблере.

    Задача заводится через _ai_comment_task — ту же запись, которую видит
    ручной POST .../ai-comment: тап «Разобрать», пока этот фон ещё пишет,
    ждёт его, а не платит второй раз.

    Сам запуск обёрнут в try/except: ответ finish — это карточка итога, ради
    которой человек и жал кнопку, и уронить её из-за необязательного
    комментария нельзя ни при каком состоянии event loop.
    """
    if workout["ai_comment"] is not None:
        return False
    if not user["ai_comments_enabled"] or not ai_trainer.is_configured():
        return False
    if not common.ai_consent_given(request, user):
        return False
    if workout_id not in _ai_comment_inflight and await ai_limits.hard_stop_block() is not None:
        # Потолок по деньгам: автоматический комментарий не заказываем, и
        # «pending» не обещаем — GET .../ai-comment всё равно отдал бы null.
        return False
    try:
        _ai_comment_task(user_id, workout_id)
    except Exception:
        logger.exception("failed to spawn AI comment task for workout %s", workout_id)
        return False
    return True


_HTML_TAG = re.compile(r"<[^>]+>")


def _plain(text: Optional[str]) -> Optional[str]:
    """Убрать телеграмную разметку из готовой строки.

    Часть формулировок в locales/ несёт <b> — они писались для карточки бота,
    где разметка и есть оформление. Приложение рисует текст само, и тег в нём
    показался бы как есть, буквами. Разбирать HTML нечем и незачем: в этих
    строках он ровно один уровень простых тегов без атрибутов, зато сущности
    (&amp; в названии упражнения) раскрыть обязательно — иначе человек увидит
    «&amp;» вместо «&».
    """
    if text is None:
        return None
    return html.unescape(_HTML_TAG.sub("", text)).strip()


async def _finish_rewards_json(
    workout, user, new_codes: list[str], was_backfill: bool, announce_rank: bool = True,
    celebrate_periods: Optional[bool] = None,
) -> dict[str, Any]:
    """Итоги только что завершённой тренировки — то же, что бот собирает на
    карточке завершения (handlers.workout._finalize_workout).

    Отдаётся ключом `rewards` рядом с прежними полями тренировки, а не вместо
    них: у ответа finish уже есть потребители, читающие блоки и подходы.

    Тексты приходят готовыми и локализованными (тоннаж, «это как два
    холодильника», названия значков), числа — числами, по тем же доводам, что
    в api_v1_achievements: формулировки живут в locales/*.json одним
    экземпляром, а не ещё раз внутри старой версии приложения. Поэтому весь
    сбор идёт под i18n.use_lang(user["lang"]) — без него язык ответа был бы
    тем, который первым дёрнул модуль в этом процессе (CLAUDE.md, «Ловушка,
    встретившаяся шесть раз»).

    Тоннаж считается по нагрузке (BlockView.load_tonnage), а не по записанному
    весу: подтягивания «0×12» — это не ноль тонн, и зал славы считает их так же.

    `was_backfill` — статус тренировки ДО финиша (после него он у всех
    `finished`). У занесения задним числом милестоун «N-я тренировка» не
    показывается, как и в боте: такие записи вносятся не по порядку, и счётчик
    по ним сообщал бы не то, что человек подумает.
    """
    blocks = await view_builder.build_block_views(workout["id"], user["e1rm_formula"])
    tonnage = sum(block.load_tonnage for block in blocks)
    # Вехи месяца и всего времени на слайде тоннажа — не у занесения задним
    # числом (`celebrate_periods`, по умолчанию — как милестоун).
    if celebrate_periods is None:
        celebrate_periods = not was_backfill
    with i18n.use_lang(user["lang"]):
        milestone = None
        if not was_backfill:
            total_finished = await db.count_workouts(workout["user_id"])
            if analytics.is_workout_milestone(total_finished):
                milestone = _plain(formatting.format_milestone_line(total_finished))
        # announce_rank=False — повтор уже законченного (_finish_replay_response):
        # rank_promotion одноразовый и на повторе объявлять нечего.
        promotion = (
            await dashboard_data.rank_promotion(workout["user_id"], user) if announce_rank else None
        )
        return {
            "sets": sum(len(block.sets) for block in blocks),
            "exercises": len(blocks),
            # Пустая строка при нулевом тоннаже (одни подходы своим весом, а
            # веса тела в дневнике нет): «0кг» в итогах читается как «ничего
            # не поднял». Приложение пустую строку не показывает.
            "tonnage": _plain(formatting.format_tonnage(tonnage, user["unit"])) if tonnage > 0 else "",
            # Пустая строка, а не null, когда сравнивать нечего (тоннаж ниже
            # 150 кг): в уже выпущенных сборках приложения поле обязательное
            # (`String`), и null ронял разбор всего ответа finish — тренировка
            # на сервере закрыта, а человек видел «обнови приложение».
            "tonnage_equivalent": _plain(
                formatting.format_tonnage_equivalent(
                    tonnage, seed=workout["id"], unit=user["unit"]
                )
            ) or "",
            "new_achievements": [
                {
                    "code": achievements.BY_CODE[code].code,
                    "name": _plain(achievements.BY_CODE[code].title),
                    "description": _plain(achievements.BY_CODE[code].description),
                }
                for code in new_codes
                if code in achievements.BY_CODE
            ],
            "rank_promotion": (
                None if promotion is None
                else {
                    "name": _plain(promotion.name),
                    "level": promotion.level,
                    "emoji": promotion.emoji,
                }
            ),
            "milestone": milestone,
            # Слайд тоннажа (finish_tonnage) и «Место в зале» после рекорда
            # (crowd_standing): новые ключи, старые сборки их не читают
            # (WorkoutRewards декодирует только свои поля). Сбой любого из
            # них не должен ронять итог тренировки, которая уже закрыта.
            "tonnage_object": await _safe_reward(
                finish_tonnage.tonnage_object_json(
                    workout, user, tonnage, sum(len(block.sets) for block in blocks), len(blocks),
                    celebrate_periods=celebrate_periods,
                )
            ),
            "standing": await _safe_reward(crowd_standing.finish_standing_json(workout, user)),
            # Рекорды кардио этой тренировки — только «самое долгое» (время
            # одного подхода выше прошлого лучшего у этого упражнения; первое
            # кардио упражнения — не рекорд). Пустой список, если нет.
            # Силовые 🔥/🥇 (`is_record`, `is_gold`) — отдельно и не меняются.
            "cardio_records": await _cardio_records_json(workout),
        }


async def _cardio_records_json(workout) -> list[dict[str, Any]]:
    """`rewards.cardio_records` — под языком атлета (вызывающий стоит в
    i18n.use_lang). Сбой — пустой список: итог закрытой тренировки важнее."""
    try:
        records = await cardio_records.workout_records(workout)
    except Exception:  # noqa: BLE001
        logger.warning("cardio records failed", exc_info=True)
        return []
    return [
        {
            "exercise_id": r.exercise_id,
            "exercise_name": r.exercise_name,
            "kind": r.kind,
            "text": r.text(),
        }
        for r in records
    ]


async def _safe_reward(coro) -> Any:
    try:
        return await coro
    except Exception:  # noqa: BLE001 — итог без слайда лучше, чем 500 на закрытой тренировке
        logger.warning("finish reward failed", exc_info=True)
        return None


async def finish_workout(request: Request) -> JSONResponse:
    """Завершить тренировку и вернуть её же — плюс `rewards` с итогами сессии.

    Итоги отдаются тут, а не отдельным чтением, потому что завершение — лучший
    момент сессии, и приложение строит карточку сразу: тоннаж «как N слонов»,
    новые значки, повышение звания, милестоун. Второй запрос за ними означал бы
    пустую карточку на время его полёта.

    Исключение — комментарий AI-тренера: он приходит от модели и к моменту
    ответа существовать не может. Генерация запускается отсюда в фон
    (_spawn_ai_comment), а забирается отдельным GET /workouts/{id}/ai-comment.
    """
    user_id = await _authed_user_id(request)
    workout_id = int(request.path_params["workout_id"])
    workout = await _owned_workout(workout_id, user_id)
    if workout["status"] == "finished":
        # Повтор после оборванного ответа (сеть в зале рвётся ровно в момент
        # «Завершить»): тренировка уже закончена этим же атлетом, и 409 на
        # повтор показывал человеку ошибку вместо итогов того, что он только
        # что закончил. Отдаём тот же ответ, что и на первый вызов.
        return await _finish_replay_response(workout, user_id)
    body = await _json_body(request) if await request.body() else {}
    # "note" отсутствует в теле — не значит "очисти её": iOS зовёт finish без
    # note, когда её уже поставили раньше через PATCH /note, и молчаливая
    # перезапись на NULL стёрла бы то, что пользователь только что написал.
    note = _note_field(body) if "note" in body else workout["note"]
    # У занесения задним числом время окончания берётся из его же даты, а не
    # с часов сервера: иначе тренировка за прошлый вторник закончилась бы
    # сегодня и растянулась в истории на неделю.
    started_at = dt.datetime.fromisoformat(workout["started_at"])
    # `backdated` — «Завершить задним числом» на предупреждении о зависшей
    # тренировке, то же, что кнопка бота (handlers.workout.stale_finish_workout)
    # и по тому же правилу db.backdated_finished_at. Без него приложение
    # закрывало вчерашнюю тренировку текущим моментом: 20+ часов в истории и
    # значки за длительность. Поле необязательное — старые сборки его не шлют
    # и закрывают «сейчас», как и раньше. У занесения задним числом своё
    # время окончания, и флаг его не трогает.
    backdated = (
        body.get("backdated") is not None
        and _require(body, "backdated", bool)
        and workout["status"] == "active"
    )
    # У занесения задним числом конец — тот же момент, что и начало
    # (timeutil.backdated_moment): «дата started_at + полдень UTC» у UTC+13/+14
    # давала конец на других сутках, чем начало.
    # `finished_at` — реальный конец офлайн-тренировки с телефона: без него
    # тренировка, начатая вчера в зале без сети, закончилась бы в момент
    # синхронизации и растянулась в истории на сутки.
    client_finished = common.client_moment(body, "finished_at", clamp_future=True)
    # Конец раньше начала — часы телефона ушли назад. Не отказ (очередь
    # приложения считает 400 окончательным и уносила конец в архив), а
    # подтяжка к началу — так же, как set_created_at подтягивает подход.
    if client_finished is not None and client_finished < started_at:
        client_finished = started_at
    if workout["status"] == "backfill":
        finished_at = workout["started_at"]
    elif client_finished is not None and not backdated:
        finished_at = client_finished.isoformat(timespec="seconds")
    elif backdated:
        finished_at = db.backdated_finished_at(workout)
    else:
        finished_at = None
    await db.delete_empty_blocks(workout_id)
    # Пустая тренировка не сохраняется — она удаляется, ровно как в боте
    # (handlers.workout, сообщение workout.empty_deleted). Строка «Без
    # упражнений · 0 подходов» в истории не сообщает ничего, кроме того, что
    # человек открыл экран и передумал, а портит она и список, и все счётчики,
    # которые считают тренировки, — включая серию недель и звание.
    if not await db.list_exercise_ids_for_workout(workout_id):
        await db.discard_workout(workout_id)
        return JSONResponse({"discarded": True, "reason": "empty"})
    if not await db.finish_workout(workout_id, note=note, finished_at=finished_at):
        # Тренировку успели закончить с другого клиента (или первым из двух
        # одинаковых запросов), пока шёл этот, — итог для человека тот же.
        finished = await db.get_workout(workout_id)
        if finished is None or finished["status"] != "finished":
            raise ApiError(404, "not_found", "workout not found")
        return await _finish_replay_response(finished, user_id)
    # Живому тренеру атлета — «клиент закончил тренировку». Фоном: ответ
    # finish его не ждёт. Повтор finish (выше) сюда не доходит, а повторное
    # завершение той же тренировки гасит метка coach_notified_at.
    await coach_notify.notify_client_workout_finished(user_id, workout_id)
    # Значки присваиваются здесь, а не при чтении экрана достижений: тем же
    # вызовом, что и в боте (handlers.workout), с теми же агрегатами. Без него
    # у человека, который пользуется только приложением, сетка достижений не
    # заполнилась бы никогда.
    #
    # Длительности у занесения задним числом нет и быть не может — форму
    # заполняют потом, — поэтому `None`: значки «за длинную тренировку»
    # такая запись честно не получает, ровно как в боте.
    #
    # У закрытой задним числом — тоже `None`, как у бота: реальный конец
    # неизвестен, и нулевая длительность соврала бы не меньше суточной.
    #
    # Живая длительность — тем же правилом, что у бота, у пересчёта значков
    # (achievement_sync.resync) и у «Самой долгой тренировки»:
    # view_builder.workout_duration_seconds, от первого подхода до последнего.
    # Раньше здесь стояло `finished_at - started_at`: started_at — момент
    # «Начать тренировку» (или открытия программы, или подхваченной брошенной
    # тренировки), и всё время до первого подхода шло в зачёт. Итоги
    # приложения считают от первого подхода и показывали «1h 12m», а значок
    # «Марафонец · длиннее 2 часов» приезжал тем же ответом.
    duration_seconds = None
    if workout["status"] == "active" and workout["started_at"] and not backdated:
        duration_seconds = await view_builder.workout_duration_seconds(
            await db.get_workout(workout_id)
        )
    new_codes = await achievement_sync.evaluate_after_finish(
        user_id, workout_id, started_at, duration_seconds
    )
    was_backfill = workout["status"] == "backfill"
    workout = await db.get_workout(workout_id)
    user = await db.get_user(user_id)
    payload = await _workout_detail_json(workout, user)
    payload["rewards"] = await _finish_rewards_json(workout, user, new_codes, was_backfill)
    # `ai_comment_pending` — пишется ли комментарий прямо сейчас. Без него
    # приложение ждало комментарий после каждого финиша и держало кнопку
    # «🤖 Комментарий» в «тренер печатает…» секунд пятнадцать даже там, где
    # сервер ничего не заказывал (автокомментарии выключены, нет согласия),
    # и тап по ней в это время ничего не делал.
    payload["ai_comment_pending"] = await _spawn_ai_comment(request, user_id, workout_id, user, workout)
    return JSONResponse(payload)


async def _finish_replay_response(workout, user_id: int) -> JSONResponse:
    """Ответ finish для тренировки, которую уже закончили раньше, — та же форма
    (тренировка + `rewards`), что у первого вызова, плюс `"replayed": true`.

    Честно повторяется только то, что читается из самой тренировки: подходы,
    упражнения, тоннаж. Новые значки, повышение звания и милестоун — события
    момента завершения: значки уже присвоены первым вызовом, повышение
    `rank_promotion` помечает объявленным одноразово, а «N-я тренировка» к этому
    времени могла уехать вперёд. Сочинять их заново значило бы утверждать то,
    чего данные не подтверждают, поэтому они пустые. AI-комментарий повторно не
    заказывается — его уже заказал первый вызов.
    """
    user = await db.get_user(user_id)
    payload = await _workout_detail_json(workout, user)
    # Закрыл сервер (workout_autoclose): атлет итогов не видел вовсе — значки
    # того момента отдаём как новые (их записало само автозакрытие), а сверху
    # листа — реплика тренера `auto_finished.text` без упрёка.
    auto_codes = _auto_finish_codes(workout)
    # was_backfill=True здесь — ровно «милестоун не считать» (см. докстринг
    # _finish_rewards_json): настоящий статус до финиша уже не восстановить.
    # Слайд тоннажа повторяется тем же: «до этой тренировки» считается по id,
    # а занесение задним числом узнаётся по своей метке времени
    # (finish_tonnage.looks_backfilled).
    payload["rewards"] = await _finish_rewards_json(
        workout, user, auto_codes or [], was_backfill=True, announce_rank=False,
        celebrate_periods=not finish_tonnage.looks_backfilled(workout),
    )
    payload["replayed"] = True
    if auto_codes is not None:
        payload["auto_finished"] = {
            "text": _auto_finish_text(workout, user, auto_codes, payload["rewards"]["sets"]),
        }
    # Повтор комментарий не заказывает, но генерация, заказанная первым
    # вызовом, может ещё лететь: двойной тап «Завершить» или повтор после
    # таймаута приходят ровно в эти секунды. Жёсткое False говорило
    # приложению «комментария не будет», и оно не опрашивало GET ai-comment.
    payload["ai_comment_pending"] = (
        workout["ai_comment"] is None and workout["id"] in _ai_comment_inflight
    )
    return JSONResponse(payload)


def _auto_finish_codes(workout) -> Optional[list[str]]:
    """Коды значков автозакрытия; `None` — тренировку закрыли руками."""
    if workout["finished_by"] != "auto":
        return None
    try:
        codes = json.loads(workout["auto_achievements"] or "[]")
    except (TypeError, ValueError):
        return []
    return [code for code in codes if isinstance(code, str)]


def _auto_finish_text(workout, user, codes: list[str], sets: int) -> str:
    """«Закрыл за тебя твою первую тренировку. Все 3 подхода на месте. Конец
    поставил по последнему подходу — 19:42.» «Первую» — только если эта
    тренировка и дала «Первый шаг»; время — конец по поясу атлета."""
    title = i18n.t("finish.auto.first_title" if "first" in codes else "finish.auto.title")
    finished = dt.datetime.fromisoformat(workout["finished_at"])
    if finished.tzinfo is not None:
        finished = finished.astimezone(dt.timezone.utc).replace(tzinfo=None)
    local = timeutil.to_user_local(finished, user)
    body = i18n.t("finish.auto.body", sets=sets, time=f"{local:%H:%M}")
    return f"{title} {body}"


async def get_ai_comment(request: Request) -> JSONResponse:
    """Комментарий AI-тренера к тренировке — `{"comment": ...}` или `null` в нём.

    Отдельным чтением, а не полем в ответе finish: комментарий генерирует
    модель, это секунды, и ждать их финишем значило бы держать человека на
    крутилке ровно в тот момент, ради которого он и жал «Завершить». Бот решает
    то же самое так же — отправляет карточку сразу и дописывает комментарий
    правкой сообщения позже (handlers.workout._attach_ai_comment). Приложению
    редактировать нечего, поэтому оно опрашивает этот адрес через несколько
    секунд после финиша.

    `null` — это три разных состояния разом: ещё генерируется, генерация
    сорвалась, комментарии выключены (тумблером или отсутствующим ключом
    провайдера). Клиенту от них нужно одно и то же — не показывать блок, — а
    различать их значило бы выставить наружу внутренности AI-слоя.
    """
    user_id = await _authed_user_id(request)
    workout_id = int(request.path_params["workout_id"])
    workout = await _owned_workout(workout_id, user_id)
    return JSONResponse({"comment": workout["ai_comment"]})


async def request_ai_comment(request: Request) -> JSONResponse:
    """Комментарий AI-тренера по запросу — кнопка «🤖 Разобрать» под итогом
    тренировки, как `ai:comment:<id>` у бота (handlers.ai_trainer.
    ai_comment_workout). Тело не нужно. Ответ — `{"comment": "<текст>"}`, 200.

    Работает и при выключенном тумблере `ai_comments_enabled`: тумблер решает
    только, писать ли комментарий САМОМУ после каждой тренировки, а здесь
    человек попросил сам — ровно как кнопка у бота, которая и появляется там,
    где тумблер выключен (handlers.workout._finished_workout_ai_button_visible).

    Порядок проверок и ответы:

    * чужая или несуществующая тренировка — 404 `not_found` (как у GET);
    * тренировка не закончена (`status != 'finished'`: идущая или занесение
      задним числом) — 409 `workout_not_finished`. У бота кнопка висит только
      на карточке законченной тренировки, а комментарий строится по её
      итоговой карточке;
    * комментарий уже есть — 200 с ним, без модели, согласия и лимитов:
      наружу ничего не уходит и ничего не стоит (тот же расклад у бота);
    * нет согласия на передачу данных AI — 403 `ai_consent_required`
      (api_v1_ai._require_ai_consent, то же правило, что у ручек тренера);
    * провайдер не настроен — 503 `not_configured`;
    * HARD-стоп по деньгам за сутки (ai_limits.hard_stop_block — тот же замок,
      что у кнопки бота; личной квоты у комментария нет) — 429
      `spend_limit_exceeded` с текстом лимита в `message`. Не проверяется,
      если генерация по этой тренировке уже летит: новых денег такой запрос
      не тратит;
    * модель не ответила — 502 `comment_failed` с `ai.screen.comment_failed`
      (текст кнопки бота), не 500.

    Двойной запрос: генерация одна на тренировку (_ai_comment_inflight).
    Второй тап — как и тап, заставший автоматический комментарий после finish
    (_spawn_ai_comment), — не зовёт модель, а ждёт ту же задачу и получает тот
    же ответ. Ждём до конца, без своего таймаута: у вызова модели он уже есть
    на клиенте провайдера, а второй таймаут поверх вернул бы ошибку на
    запрос, чей ответ через секунду всё равно ляжет в базу. Ожидание — через
    asyncio.shield: оборванное соединение отменяет только этот запрос, а не
    общую генерацию, которую ждут другие (или фон, которому её дописать).
    """
    user_id = await _authed_user_id(request)
    workout_id = int(request.path_params["workout_id"])
    workout = await _owned_workout(workout_id, user_id)
    if workout["status"] != "finished":
        raise ApiError(409, "workout_not_finished", "workout is not finished yet")
    if workout["ai_comment"] is not None:
        return JSONResponse({"comment": workout["ai_comment"]})
    await api_v1_ai._require_ai_consent(request, user_id)
    if not ai_trainer.is_configured():
        raise ApiError(503, "not_configured", "ai trainer is not configured")
    if workout_id not in _ai_comment_inflight:
        block = await ai_limits.hard_stop_block()
        if block is not None:
            logger.info("AI workout comment blocked for user %s: %s", user_id, block.log)
            raise ApiError(429, "spend_limit_exceeded", "daily AI spend limit reached", human=block.user_text)
    comment = await asyncio.shield(_ai_comment_task(user_id, workout_id))
    if comment is None:
        raise ApiError(502, "comment_failed", "ai trainer failed to comment", key="ai.screen.comment_failed")
    return JSONResponse({"comment": comment})


async def update_exercise_note(request: Request) -> JSONResponse:
    """Заметка к одному упражнению ВНУТРИ тренировки («📝 Заметка» на живом
    экране, live:note в handlers/workout.py) — не путать с PATCH .../note
    выше, которая правит заметку ко всей тренировке. Ключ — пара
    (workout_id, exercise_id), хранилище то же самое, что у бота
    (db.set_workout_exercise_note/exercise_notes), поэтому запись из
    приложения сразу видна в живом трекере бота и наоборот.

    Тренировку можно уже закончить — заметка техники относится к прошедшей
    сессии не хуже, чем к идущей, и `_require_open` здесь нарочно не зовётся,
    ровно как у update_note для заметки всей тренировки."""
    user_id = await _authed_user_id(request)
    workout_id = int(request.path_params["workout_id"])
    exercise_id = int(request.path_params["exercise_id"])
    await _owned_workout(workout_id, user_id)
    await _owned_exercise(exercise_id, user_id)
    # Требовать, чтобы упражнение уже было в тренировке, нельзя: заметку
    # пишут РАНЬШЕ первого подхода — «болит плечо, следи за локтями»
    # появляется до того, как заведён блок. Проверка «есть блок» ломала бы
    # ровно тот случай, ради которого заметка и нужна, поэтому её здесь нет,
    # в отличие от delete_last_set: там блок обязан существовать по смыслу
    # операции.
    body = await _json_body(request)
    note = _note_field(body)
    await db.set_workout_exercise_note(workout_id, exercise_id, note)
    # Пустая строка чистит заметку так же, как None (см. db.set_workout_
    # exercise_note) — перечитываем сохранённое, а не отдаём эхо тела запроса,
    # чтобы "" в ответе не выглядело действующей заметкой.
    saved = await db.get_workout_exercise_note(workout_id, exercise_id)
    return JSONResponse({"exercise_id": exercise_id, "note": saved})


async def update_note(request: Request) -> JSONResponse:
    """Правка заметки уже сохранённой тренировки — «📝 Заметка» на карточке
    завершения в боте работает так же: заметку можно поставить или переписать
    и после финиша, не только в момент его."""
    user_id = await _authed_user_id(request)
    workout_id = int(request.path_params["workout_id"])
    await _owned_workout(workout_id, user_id)
    body = await _json_body(request)
    note = _note_field(body)
    await db.update_workout_note(workout_id, note)
    workout = await db.get_workout(workout_id)
    return JSONResponse(await _workout_detail_json(workout))


async def _history_extras_by_exercise(
    workout, user, rows: Optional["view_builder.WorkoutRows"] = None
) -> dict[int, dict[str, Any]]:
    """Готовая строка рекорда 🔥 и подходы прошлой сессии на упражнение — тем
    же путём, что карточка бота: view_builder.build_block_views(mark_records=True)
    с previous_before уже считает и то, и другое за один проход, и
    _workout_detail_json раньше выбрасывал вторую половину (`prev_sets`),
    хотя история бота её печатает под каждым упражнением («[прошлая: …]»).

    `record_text` собирается formatting.format_block_record — второй раз эта
    фраза нигде не пишется, она живёт в locales/*.json одним экземпляром.
    `previous_sets_text` — то же самое форматирование подхода
    (formatting.format_set), что и у самой строки записанных сегодня: без
    обёртки «[прошлая: …]» бота (там это часть иконки-тегом всего блока),
    здесь клиент подписывает её своей меткой в интерфейсе.

    `show_extra=user["show_extra_stats"]` — та же тонкость, что у бота: рекорд
    e1RM молчит при выключенных доп. цифрах, а рекорд повторов виден всегда
    (см. докстринг format_block_record). Приложение обязано вести себя так же,
    иначе человек с выключенными доп. цифрами увидел бы в iOS то, что бот ему
    принципиально не показывает.

    Считается только для законченной тренировки: `previous_before` берёт
    прошлую сессию упражнения строго ДО этой (handlers.workout._finished_summary
    делает так же), а для ещё идущей тренировки сравнивать не с чем.

    `e1rm_text` — готовая строка «↳ e1RM …» (formatting.format_block_e1rm), тем
    же способом и по тем же правилам, что record_text: собирается сервером
    целиком (формула e1RM и порог зависят от настроек аккаунта), молчит без
    доп. цифр и, в отличие от record_text, только у завершённой тренировки —
    как в карточке бота, где эта строка есть лишь в итоговом тексте.
    """
    finished = workout["status"] == "finished"
    with i18n.use_lang(user["lang"]):
        blocks = await view_builder.build_block_views(
            workout["id"],
            user["e1rm_formula"],
            previous_before=workout["started_at"],
            mark_records=True,
            rows=rows,
            workout=workout,
        )
        show_extra = bool(user["show_extra_stats"])
        extras: dict[int, dict[str, Any]] = {}
        for block in blocks:
            previous_sets_text = None
            if block.prev_sets:
                formatted = [
                    formatting.format_set(w, r, block.prev_rpe_for(i))
                    for i, (w, r) in enumerate(block.prev_sets)
                ]
                previous_sets_text = ", ".join(formatted)
            extras[block.exercise_id] = {
                "record_text": formatting.format_block_record(block, user["unit"], show_extra),
                "previous_sets_text": previous_sets_text,
                "e1rm_text": (
                    formatting.format_block_e1rm(block, user["unit"], show_extra) if finished else None
                ),
            }
        return extras


async def _workout_detail_json(workout, user=None, *, group_lang: Optional[str] = None) -> dict[str, Any]:
    """`user` задан у GET /workouts/{id} и у ответа finish — тогда каждое
    упражнение получает `record_text`/`has_record`/`previous_sets_text`
    (см. _history_extras_by_exercise). У прочих ручек (активная/бэкофилл-
    тренировка, правка заметки) `user` не передаётся: тренировка ещё не
    завершена, и этим полям взяться неоткуда — прошлое сравнивается только
    с уже закрытой сессией.

    `group_tag` — готовый тег группы мышц у названия упражнения, тем же
    способом и в том же регистре, что бот печатает в карточке и истории
    (formatting.format_group_tag: локализованное имя капсом, скобки — на
    вызывающем). Нужен и активной/бэкофилл-тренировке тоже (экран
    предупреждения о зависшей тренировке показывает именно её), поэтому
    считается не из extras_by_exercise, а всегда — язык берётся у `user`,
    а если его не передали, подгружается тем же способом, что и для
    gold_formula ниже.

    `group_lang` — язык тегов групп, если он не язык `user`: тренер смотрит
    тренировку атлета с подписями на своём языке, а группы мышц — данные
    атлета — на языке атлета (api_v1_coach.client_workout).
    """
    data = _workout_json(workout)
    # Строки тренировки — один раз на весь ответ и пачкой по таблице (см.
    # view_builder.WorkoutRows): и build_block_views внутри extras, и цикл
    # ниже читают их отсюда, а не по запросу на блок/упражнение.
    rows = await view_builder.load_workout_rows(workout["id"])
    extras_by_exercise = (
        await _history_extras_by_exercise(workout, user, rows) if user is not None else {}
    )
    lang_user = user or await db.get_user(workout["user_id"])
    group_tag_cache: dict[int, str] = {}

    def group_tag_for(exercise_id: int) -> Optional[str]:
        exercise = rows.exercises.get(exercise_id)
        group_id = exercise["primary_group_id"] if exercise else None
        if group_id is None:
            return None
        if group_id not in group_tag_cache:
            group = rows.groups.get(group_id)
            if group is None:
                return None
            with i18n.use_lang(group_lang or lang_user["lang"]):
                group_tag_cache[group_id] = formatting.format_group_tag(group["name"])
        return group_tag_cache[group_id]

    # 🥇 — тот же gold_index, что бот считает для живого трекера
    # (handlers.workout._refresh_live, mark_golds=True): единственный сет ЭТОЙ
    # тренировки, который бьёт до-этой-тренировки личный рекорд e1RM. Только
    # для ещё идущей тренировки — у бота это только live-экран, финальная
    # карточка отдаёт текстовый 🔥 (record_text) вместо него.
    gold_formula = None
    if workout["status"] != "finished":
        gold_formula = lang_user["e1rm_formula"]
    best_before: dict[int, float] = {}
    best_reps_before: dict[int, int] = {}
    if gold_formula is not None:
        with_sets = {
            s["exercise_id"] for sets in rows.sets_by_block.values() for s in sets
        }
        # Своим весом 🥇 — по повторам, а не по e1RM (view_builder.gold_bars).
        reps_only_ids = {
            ex_id for ex_id in with_sets
            if seed_data.exercise_is_reps_only(rows.exercises.get(ex_id))
        }
        best_before, best_reps_before = await view_builder.gold_bars(
            workout["user_id"], with_sets, reps_only_ids, workout["id"], gold_formula
        )
    blocks_json = []
    for block in rows.blocks:
        exercises_json = []
        sets = rows.sets_by_block.get(block["id"], [])
        for be in rows.exercises_by_block.get(block["id"], []):
            own_sets = [s for s in sets if s["exercise_id"] == be["exercise_id"]]
            extras = extras_by_exercise.get(be["exercise_id"], {})
            record_text = extras.get("record_text")
            # Заметка к упражнению в ЭТОЙ тренировке (live:note бота) — новое
            # поле, не ломает старых клиентов: они его просто не читают.
            exercise_note = rows.notes.get(be["exercise_id"])
            gold_index = None
            if gold_formula is not None and own_sets:
                # None — упражнение делается впервые: 🥇 (и анимации рекорда в
                # приложении) нет, бить нечего (см. best_gold_index).
                gold_index = view_builder.gold_index_for(
                    [(db.load_of(s), s["reps"], s["rpe"]) for s in own_sets],
                    raw_weights=[s["weight"] for s in own_sets],
                    reps_only=seed_data.exercise_is_reps_only(rows.exercises.get(be["exercise_id"])),
                    e1rm_bars=best_before,
                    reps_bars=best_reps_before,
                    exercise_id=be["exercise_id"],
                    formula=gold_formula,
                )
            # Почему 🥇 — рекорд: табличка рекорда в приложении показывает
            # расчётный 1ПМ подхода и планку, которую он побил («1ПМ 148.8 ·
            # было 145»), — по весу и повторам на табличке это непрозрачно
            # (владелец). Только у рекорда по e1RM (не по повторам своим
            # весом) и при включённых доп. цифрах — как 🔥 e1RM у бота.
            gold_e1rm = e1rm_bar = None
            bar = best_before.get(be["exercise_id"])
            if (
                gold_index is not None and bar is not None
                and lang_user is not None and lang_user["show_extra_stats"]
                and not (
                    seed_data.exercise_is_reps_only(rows.exercises.get(be["exercise_id"]))
                    and all(s["weight"] == 0 for s in own_sets)
                )
            ):
                gold_set = own_sets[gold_index]
                gold_e1rm = round(
                    analytics.e1rm(db.load_of(gold_set), gold_set["reps"], gold_formula, gold_set["rpe"]), 1
                )
                e1rm_bar = round(bar, 1)
            exercises_json.append(
                {
                    "exercise_id": be["exercise_id"],
                    "display_name": be["display_name"],
                    "gold_e1rm": gold_e1rm,
                    # Тот же 1ПМ под ключом, который читает сборка 166:
                    # `.convertFromSnakeCase` делает из «gold_e1rm» «goldE1Rm»
                    # (цифра — граница слова у `capitalized`), а свойство там
                    # `goldE1rm` — без этого дубля строка «1ПМ · было» в 166
                    # пустая. Ключ без подчёркиваний декодер не трогает.
                    # Убрать, когда 166 уйдёт (167+ читает gold_e1rm сам).
                    "goldE1rm": gold_e1rm,
                    "e1rm_bar": e1rm_bar,
                    # Своим весом без доп. веса — живой трекер спрашивает
                    # только повторы (seed_data.is_reps_only).
                    "reps_only": seed_data.exercise_is_reps_only(
                        rows.exercises.get(be["exercise_id"])
                    ),
                    # "weight_reps" или "cardio" — как у объекта упражнения.
                    "measure": seed_data.measure_of(rows.exercises.get(be["exercise_id"])),
                    # Вес «для старта» — в единице и по полу владельца
                    # тренировки (exercise_start_weights), как у объекта
                    # упражнения в GET /exercises.
                    "start_weight": (
                        exercise_start_weights.start_weight(
                            rows.exercises[be["exercise_id"]],
                            unit=lang_user["unit"], gender=lang_user["gender"],
                        )
                        if lang_user is not None and be["exercise_id"] in rows.exercises
                        else None
                    ),
                    "sets": [
                        {**_set_json(s), "is_gold": i == gold_index}
                        for i, s in enumerate(own_sets)
                    ],
                    "record_text": record_text,
                    "has_record": record_text is not None,
                    "note": exercise_note,
                    "previous_sets_text": extras.get("previous_sets_text"),
                    "e1rm_text": extras.get("e1rm_text"),
                    "group_tag": group_tag_for(be["exercise_id"]),
                }
            )
        blocks_json.append({"id": block["id"], "type": block["type"], "exercises": exercises_json})
    data["blocks"] = blocks_json
    # Кардио за тренировку: секунды (0 — кардио не было) и метры (null — без
    # дистанции). В тоннаж и подходы итогов кардио не идёт.
    cardio_sets = [s for sets in rows.sets_by_block.values() for s in sets if db.is_cardio_set(s)]
    data["cardio_sec"] = sum(int(s["duration_sec"]) for s in cardio_sets)
    distances = [s["distance_m"] for s in cardio_sets if s["distance_m"]]
    data["cardio_distance_m"] = round(sum(distances), 1) if distances else None
    return data


async def get_workout(request: Request) -> JSONResponse:
    user_id = await _authed_user_id(request)
    workout_id = int(request.path_params["workout_id"])
    workout = await _owned_workout(workout_id, user_id)
    user = await db.get_user(user_id)
    data = await _workout_detail_json(workout, user)
    # Приложение после каждого подхода перечитывает тренировку этой ручкой,
    # а не `/workouts/active`: без вопроса здесь он гас с первым же
    # перечитыванием, и новичок вопроса о весе не видел вовсе. У законченной
    # тренировки db.bodyweight_prompt_for отдаёт None.
    if workout["status"] == "active":
        data["bodyweight_prompt"] = await db.bodyweight_prompt_for(user_id, workout_id)
    return JSONResponse(data)


async def list_workouts(request: Request) -> JSONResponse:
    user_id = await _authed_user_id(request)
    # common.query_int, а не голый int(): «?limit=abc» из кривой ссылки
    # роняло список тренировок пятисоткой вместо внятного 400 — остальные
    # списки (/workouts/search) давно разбирают параметры им.
    limit = common.query_int(request, "limit", 20, minimum=1, maximum=100)
    offset = common.query_int(request, "offset", 0, minimum=0)
    workouts = await db.list_workouts(user_id, limit=limit, offset=offset, status="finished")
    contents = await db.list_workout_contents([w["id"] for w in workouts])
    items = []
    for w in workouts:
        exercise_names, set_count = contents.get(w["id"], ([], 0))
        item = _workout_json(w)
        item["exercise_names"] = exercise_names
        item["set_count"] = set_count
        items.append(item)
    return JSONResponse(items)


async def search_workouts(request: Request) -> JSONResponse:
    """Тренировки, где встречается упражнение из `exercise` — «в какой
    тренировке был жим», которое дата-only GET /workouts не отвечает.

    Отдельный маршрут, а не параметр у GET /workouts: у того ответ — голый
    массив (нет места для `total`), а постраничный поиск без общего числа
    совпадений не может ни показать «показано N из M», ни решить, есть ли
    следующая страница, — старые тренировки частого упражнения были бы
    физически недостижимы после первых `limit` штук.

    Расчёт — history_search_data.search, тот же, что и у бота
    (handlers.history._render_search_page поверх него же): второй запрос с
    той же парой db.search_workouts_by_exercise/count_workouts_by_exercise
    разъехался бы с первым при первой же правке.
    """
    user_id = await _authed_user_id(request)
    query = request.query_params.get("exercise", "").strip()
    if not query:
        raise ApiError(400, "bad_request", "exercise must not be empty", key="api.error.name_empty")
    limit = common.query_int(request, "limit", 20, minimum=1, maximum=100)
    offset = common.query_int(request, "offset", 0, minimum=0)
    page = await history_search_data.search(user_id, query, limit=limit, offset=offset)
    items = []
    for it in page.items:
        item = {"id": it.id, "started_at": it.started_at}
        item["exercise_names"] = it.exercise_names
        item["set_count"] = it.set_count
        items.append(item)
    return JSONResponse({"items": items, "total": page.total})


# ---------- вес тела ----------

async def list_bodyweight(request: Request) -> JSONResponse:
    user_id = await _authed_user_id(request)
    # Без параметра — вся история (limit=None), с параметром — разобранное
    # число, а не int() над чем попало: «?limit=abc» отвечало 500.
    raw_limit = request.query_params.get("limit")
    limit = (
        common.query_int(request, "limit", 20, minimum=1, maximum=1000)
        if raw_limit
        else None
    )
    rows = await db.list_bodyweight_logs(user_id, limit=limit)
    return JSONResponse(
        [{"id": r["id"], "weight": r["weight"], "logged_at": r["logged_at"]} for r in rows]
    )


async def add_bodyweight(request: Request) -> JSONResponse:
    user_id = await _authed_user_id(request)
    body = await _json_body(request)
    weight = common.bodyweight_value(_require(body, "weight", (int, float)))
    raw_logged_at = body.get("logged_at")
    logged_at = common.bodyweight_logged_at(raw_logged_at) if raw_logged_at else db.now_iso()
    log_id = await db.add_bodyweight_log(user_id, weight, logged_at)
    return JSONResponse({"id": log_id, "weight": weight, "logged_at": logged_at}, status_code=201)


async def bodyweight_prompt_later(request: Request) -> JSONResponse:
    """«Позже» на вопрос о весе тела (db.bodyweight_prompt_for): в идущей
    тренировке больше не спрашивать — спросим на следующей. Ответ — обычный
    POST /bodyweight (для «так и есть» — тем же весом). Без идущей тренировки
    отмечать нечего: 200 с тем же `bodyweight_prompt: null`."""
    user_id = await _authed_user_id(request)
    workout = await db.get_active_workout(user_id)
    if workout is not None:
        await db.set_bodyweight_prompt_state(workout["id"], db.BODYWEIGHT_PROMPT_LATER)
    return JSONResponse({"bodyweight_prompt": None})


async def update_bodyweight(request: Request) -> JSONResponse:
    """Поправить опечатку в весе, не трогая дату/время взвешивания — тот же
    приём, что у «✏️ Записи» в боте."""
    user_id = await _authed_user_id(request)
    log_id = int(request.path_params["log_id"])
    body = await _json_body(request)
    weight = common.bodyweight_value(_require(body, "weight", (int, float)))
    stored = await db.get_bodyweight_log(log_id)
    if stored is not None and stored["telegram_id"] == user_id:
        weight = common.keep_exact(weight, stored["weight"])
    updated = await db.update_bodyweight_log(log_id, user_id, weight)
    if not updated:
        raise ApiError(404, "not_found", "bodyweight entry not found")
    return JSONResponse({"id": log_id, "weight": weight})


async def delete_bodyweight(request: Request) -> JSONResponse:
    user_id = await _authed_user_id(request)
    log_id = int(request.path_params["log_id"])
    deleted = await db.delete_bodyweight_log(log_id, user_id)
    if not deleted:
        raise ApiError(404, "not_found", "bodyweight entry not found")
    return JSONResponse({"deleted": True})


async def health(request: Request) -> JSONResponse:
    return JSONResponse({"status": "ok"})


async def app_config(request: Request) -> JSONResponse:
    """Что приложение должно знать до входа: минимальная поддерживаемая версия
    iOS (ниже — блокирующий экран «обнови») и ссылка на App Store, куда он
    ведёт. Без авторизации и без данных атлета; null — выключено/не задано.
    `no-store`: поднятая планка должна доехать до приложения сразу, а не
    после кэша."""
    return JSONResponse(
        {"ios": {"min_version": config.ios_min_version(), "store_url": config.app_store_url()}},
        headers={"Cache-Control": "no-store"},
    )


routes = [
    Route("/health", health, methods=["GET"]),
    Route("/app/config", app_config, methods=["GET"]),
    Route("/auth/link", auth_link, methods=["POST"]),
    Route("/auth/apple", auth_apple, methods=["POST"]),
    Route("/auth/guest", auth_guest, methods=["POST"]),
    Route("/auth/password", auth_password, methods=["POST"]),
    Route("/auth/logout", auth_logout, methods=["POST"]),
    Route("/account/telegram-link-code", request_telegram_link_code, methods=["POST"]),
    Route("/me", me, methods=["GET"]),
    Route("/me/referral", claim_referral, methods=["POST"]),
    Route("/push/register", register_push_token, methods=["POST"]),
    Route("/push/register", unregister_push_token, methods=["DELETE"]),
    Route("/muscle-groups", list_muscle_groups, methods=["GET"]),
    Route("/muscle-groups", create_muscle_group, methods=["POST"]),
    Route("/exercises", list_exercises, methods=["GET"]),
    Route("/exercises", create_exercise, methods=["POST"]),
    Route("/exercises/merge", merge_exercises, methods=["POST"]),
    Route("/exercises/merges/{merge_id}/undo", undo_exercise_merge, methods=["POST"]),
    Route("/exercises/next-suggestions", next_exercise_suggestions, methods=["GET"]),
    Route("/exercises/{exercise_id:int}", update_exercise, methods=["PATCH"]),
    Route("/exercises/{exercise_id:int}/archive", archive_exercise, methods=["POST"]),
    Route("/exercises/{exercise_id:int}/unarchive", unarchive_exercise, methods=["POST"]),
    Route("/exercises/{exercise_id:int}/copy", copy_exercise, methods=["POST"]),
    Route("/exercise-templates/{template_id:int}/copy", copy_exercise_template, methods=["POST"]),
    Route("/exercises/{exercise_id:int}/progress", exercise_progress, methods=["GET"]),
    Route("/exercises/{exercise_id:int}/superset-partners", superset_partners, methods=["GET"]),
    Route("/workouts/active", active_workout, methods=["GET"]),
    Route("/workouts/active", start_workout, methods=["POST"]),
    Route("/workouts/active", discard_active_workout, methods=["DELETE"]),
    Route("/workouts/backfill", backfill_workout, methods=["GET"]),
    Route("/workouts/backfill", start_backfill_workout, methods=["POST"]),
    Route("/workouts/backfill", discard_backfill_workout, methods=["DELETE"]),
    Route("/workouts", list_workouts, methods=["GET"]),
    Route("/workouts/search", search_workouts, methods=["GET"]),
    Route("/workouts/{workout_id:int}", get_workout, methods=["GET"]),
    Route("/workouts/{workout_id:int}/sets", log_set, methods=["POST"]),
    Route("/workouts/{workout_id:int}/sets/parse", log_sets_from_text, methods=["POST"]),
    Route("/workouts/{workout_id:int}/sets/voice", log_set_from_voice, methods=["POST"]),
    Route(
        "/workouts/{workout_id:int}/exercises/{exercise_id:int}/last-set",
        delete_last_set, methods=["DELETE"],
    ),
    Route(
        "/workouts/{workout_id:int}/exercises/{exercise_id:int}/note",
        update_exercise_note, methods=["PATCH"],
    ),
    Route("/workouts/{workout_id:int}/finish", finish_workout, methods=["POST"]),
    Route("/workouts/{workout_id:int}/ai-comment", get_ai_comment, methods=["GET"]),
    Route("/workouts/{workout_id:int}/ai-comment", request_ai_comment, methods=["POST"]),
    Route("/workouts/{workout_id:int}/note", update_note, methods=["PATCH"]),
    Route("/bodyweight", list_bodyweight, methods=["GET"]),
    Route("/bodyweight", add_bodyweight, methods=["POST"]),
    Route("/bodyweight/prompt/later", bodyweight_prompt_later, methods=["POST"]),
    Route("/bodyweight/{log_id:int}", update_bodyweight, methods=["PATCH"]),
    Route("/bodyweight/{log_id:int}", delete_bodyweight, methods=["DELETE"]),
]

# Домены, выросшие из дневника: программы, еда, достижения, AI-тренер. Каждый
# живёт своим модулем — в одном файле это были бы полторы тысячи строк, где
# правка в еде соседствует с правкой в программах.
routes += (
    api_v1_programs.routes
    + api_v1_food.routes
    + api_v1_whats_new.routes
    + api_v1_achievements.routes
    + api_v1_ai.routes
    + api_v1_account.routes
    + api_v1_import.routes
    + api_v1_sharing.routes
    + api_v1_media.routes
    + api_v1_mcp.routes
    + api_v1_feedback.routes
    + api_v1_support.routes
    + api_v1_inbox.routes
    + api_v1_funnel.routes
    + api_v1_dashboard.routes
    + api_v1_weekly.routes
    + api_v1_year.routes
    + api_v1_guides.routes
    + api_v1_progress.routes
    + api_v1_progress_score.routes
    + api_v1_standing.routes
    + api_v1_hall_of_fame.routes
    + api_v1_history.routes
    + api_v1_templates.routes
    + api_v1_future.routes
    + api_v1_physique.routes
    + api_v1_identify.routes
    + api_v1_diagnostics.routes
    + api_v1_events.routes
    + api_v1_coach.routes
    + api_v1_games.routes
)


def build_app() -> Starlette:
    return Starlette(
        routes=routes,
        # Лог действий — одной middleware поверх всех маршрутов, а не записью в
        # каждом обработчике: их под сотню, и строку, которую надо не забыть
        # дописать в новый, забывают на первом же. Список маршрутов передаём
        # внутрь, чтобы middleware знала ШАБЛОН пути, а не только сам путь с
        # id (см. api_v1_activity).
        middleware=[
            # Снаружи всего — чтобы в замер вошли и сжатие, и лог действий.
            Middleware(server_timing.ServerTimingMiddleware, routes=routes),
            # JSON не кэшируется на телефоне: иначе при часах телефона назад
            # URLCache отдавал старый ответ как свежий (см. no_store).
            Middleware(no_store.NoStoreJsonMiddleware),
            # JSON истории, прогресса, каталога упражнений — десятки килобайт
            # одинаковых ключей, и по мобильной сети сжатый ответ приходит
            # заметно быстрее. Меньше килобайта не жмём: заголовки дороже
            # выигрыша. Уже сжатое (фото, видео, аудио) и частичные ответы
            # (Range, 206) GZipMiddleware сам пропускает как есть.
            #
            # Внутри LogApiActions, а не снаружи: BaseHTTPMiddleware отдаёт
            # тело кусками с more_body=True, и GZip снаружи принимал бы любой
            # ответ, даже `{"status": "ok"}`, за поток и жал бы его целиком,
            # без Content-Length. Здесь он видит ответ обработчика как есть.
            Middleware(api_v1_activity.LogApiActions, routes=routes),
            Middleware(GZipMiddleware, minimum_size=1024, compresslevel=6),
        ],
        exception_handlers={
            ApiError: _api_error_handler,
            ClientDisconnect: common.client_disconnect_handler,
            Exception: _unhandled_error_handler,
        },
    )
