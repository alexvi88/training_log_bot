"""Общее для всех модулей REST-слоя `/v1`: ошибки, аутентификация, разбор тела.

Выделено из api_v1.py, когда доменов стало больше одного. Причина не в
размере файла: модули доменов (`api_v1_programs`, `api_v1_food`, ...)
должны импортировать эти помощники, а `api_v1` — собирать их маршруты, и
без отдельного модуля получился бы круговой импорт.

Логика тут по-прежнему транспортная: это не бизнес-слой, он в db.py.
"""

from __future__ import annotations

import base64
import datetime as dt
import logging
import math
import re
import uuid
from typing import Any, Optional

from starlette.requests import ClientDisconnect, Request
from starlette.responses import JSONResponse as _StarletteJSONResponse
from starlette.responses import Response

import config
import db
import exercise_descriptions
import exercise_media
import exercise_photos
import exercise_start_weights
import formatting
import i18n
import lifecycle_events
import parser
import rest_defaults
import seed_data
import timeutil

logger = logging.getLogger(__name__)



def ai_consent_given(request: Request, user: Any) -> bool:
    """Можно ли отдавать данные этого атлета стороннему AI (App Store
    5.1.2(i), users.ai_consent_at) — одно правило на весь `/v1`.

    Проверка действует, только если клиент прислал `X-AI-Consent-Flow: 1`
    (сам показывает лист согласия) или включён config.AI_CONSENT_REQUIRED;
    иначе — True, как раньше: выпущенные сборки 1.0 (3)/(4) листа не знают
    (см. комментарий у флага).

    Ручки, где человек сам спрашивает тренера, отвечают на False 403-й
    (api_v1_ai._require_ai_consent). Фоновые вызовы модели, которые человек
    не заказывал (комментарий тренера после финиша, сопоставление названий
    при импорте), на False просто не делаются — молча, без ошибки клиенту:
    иначе отозванное согласие при включённом тумблере «🤖 Комментарии
    тренера» всё равно отправляло бы тренировку модели.
    """
    if not (
        config.AI_CONSENT_REQUIRED
        or request.headers.get(config.AI_CONSENT_CLIENT_HEADER) == "1"
    ):
        return True
    return user is not None and bool(user["ai_consent_at"])

def _round_floats(value: Any) -> Any:
    """Все дробные в ответе — до 2 знаков.

    Вес хранится с 8 знаками (db.convert_weight: иначе круг кг↔lb дрейфует), а
    приложение сравнивает и подставляет сырой Double (`abs(delta) >= 0.05`,
    lastWeight живой активности уходит обратно в подход) — хвост
    «61.23496133» ему показывать незачем. Два знака ниже любой цены блина.
    """
    if isinstance(value, float):
        # `+ 0.0` — минус ноль (round(-0.001, 2)) показывался бы как «-0.0».
        return round(value, 2) + 0.0 if math.isfinite(value) else value
    if isinstance(value, dict):
        return {k: _round_floats(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_round_floats(v) for v in value]
    return value


def keep_exact(sent: float, stored: float | None) -> float:
    """Клиент прислал обратно число, которое мы ему отдали (округлённое до 2
    знаков, см. _round_floats): если оно равно округлённому хранимому — храним
    прежнее точное значение, а не затираем его округлённым (61.23496 кг = 135
    lb; 61.23 уже не вернётся в 135 lb). Любое другое число — настоящая правка."""
    if stored is not None and sent == round(stored, 2):
        return stored
    return sent


class JSONResponse(_StarletteJSONResponse):
    """JSONResponse `/v1`: дробные округляются до 2 знаков (_round_floats).
    Все модули api_v1_* берут этот класс отсюда, а не из starlette."""

    def render(self, content: Any) -> bytes:
        return super().render(_round_floats(content))


class ApiError(Exception):
    """Ошибка `/v1`: машинный `code`, машинная `message` и человеческий текст.

    `message` — английская строка для разработчика (уходит в ответ полем
    `detail` и в лог), а не для экрана: приложение показывает поле `message`
    ответа как есть, и раньше там стояло «daily question limit reached» — и
    русскому атлету, и английскому. Человеческий текст теперь собирается в
    `api_error_handler` на языке запроса, в порядке:

      * `human` — уже готовая локализованная строка (её собрали на месте, под
        use_lang: «фото слишком большое», текст лимита из db.routine_budget);
      * `key` (+ `params`) — ключ каталога, когда у ошибки свой текст
        («вес не может быть отрицательным» — не то же самое, что общий 400);
      * `api.error.<code>` — общий текст на код;
      * `api.error.default` — если кода в каталоге нет.

    Каждый `code`, который поднимается без `human`/`key`, обязан иметь свой
    `api.error.<code>` в обоих каталогах — это держит
    tests/test_api_v1_language_invariant.py, а не память.
    """

    def __init__(
        self,
        status_code: int,
        code: str,
        message: str,
        *,
        human: str | None = None,
        key: str | None = None,
        headers: dict[str, str] | None = None,
        **params: Any,
    ):
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message
        self.human = human
        self.key = key
        self.params = params
        # Заголовки ответа сверх тела — например, `Retry-After` у 503 на
        # остановке процесса (shutdown_drain.py).
        self.headers = headers


def request_lang(request: Request) -> str:
    """Язык человека, которому уйдёт ответ: из users.lang, если запрос уже
    прошёл authed_user_id (он кладёт язык в request.state), иначе — из
    `Accept-Language` (вход, привязка: пользователя ещё нет)."""
    lang = getattr(request.state, "lang", None)
    if lang in i18n.SUPPORTED:
        return lang
    return i18n.lang_from_accept_language(request.headers.get("accept-language"))


# Код ошибки → уже существующий текст бота, когда у бота на этот случай
# свой текст есть (продукт говорит одним голосом, и приложение показывает
# ровно то, что бот). Остальные коды — `api.error.<code>`.
ERROR_KEY_BY_CODE: dict[str, str] = {
    "invalid_code": "oauth.error_bad_code",
    "question_limit_exceeded": "limit.question",
    "video_limit_exceeded": "limit.video.generic",
    "voice_limit_exceeded": "limit.voice.generic",
    "import_limit_exceeded": "limit.import.generic",
    "spend_limit_exceeded": "limit.spend_hard",
    "busy": "ai.screen.busy",
    "save_failed": "ai.screen.save_failed_new",
    "draft_not_found": "ai.screen.program_gone",
    "unparsed_input": "input.examples_hint",
    "import_in_progress": "import.already_uploading",
    "no_sets_found": "import.no_sets_found",
    "routine_limit_reached": "api.error.routine_limit",
    "routine_budget_exceeded": "api.error.routine_limit",
    "name_conflict": "api.error.name_taken",
}


def error_key_for_code(code: str) -> str | None:
    """Ключ каталога для кода ошибки, или None, если своего текста у кода нет."""
    key = ERROR_KEY_BY_CODE.get(code) or f"api.error.{code}"
    return key if key in i18n.catalog_keys() else None


def human_error_message(exc: ApiError, lang: str) -> str:
    if exc.human:
        return exc.human
    if exc.key:
        return i18n.t_in(lang, exc.key, **exc.params)
    return i18n.t_in(lang, error_key_for_code(exc.code) or "api.error.default")


async def api_error_handler(request: Request, exc: ApiError) -> JSONResponse:
    # Машинный код отказа — для журнала и сводки отказов (api_v1_activity →
    # ops_alerts.note_api_failure): по одному статусу 400 не понять, кривой
    # ли запрос приложения или просто файл атлета, который не разобрать.
    request.state.api_error_code = exc.code
    return JSONResponse(
        {
            "error": exc.code,
            "message": human_error_message(exc, request_lang(request)),
            "detail": exc.message,
        },
        status_code=exc.status_code,
        headers=exc.headers,
    )


# Код «клиент закрыл запрос» (как у nginx): отвечать уже некому, а в
# сводку отказов /v1 он не идёт — ops_alerts.EXPECTED_API_FAILURES.
CLIENT_CLOSED_STATUS = 499


async def client_disconnect_handler(request: Request, exc: ClientDisconnect) -> Response:
    """Телефон оборвал запрос, не дослав тело: ушёл в фон, пропала сеть.
    Это не сбой сервера — без трейсбэка в журнал (он поднимал тревогу ERROR
    на POST /funnel), одной строкой INFO. Ловится для всех ручек разом, а не
    в каждой, что читает тело: их десятки."""
    logger.info("api_v1: client disconnected on %s %s", request.method, request.url.path)
    return Response(status_code=CLIENT_CLOSED_STATUS)


async def unhandled_error_handler(request: Request, exc: Exception) -> JSONResponse:
    logger.exception("api_v1: unhandled error on %s %s", request.method, request.url.path)
    return JSONResponse(
        {
            "error": "internal_error",
            "message": i18n.t_in(request_lang(request), "api.error.internal_error"),
            "detail": "internal error",
        },
        status_code=500,
    )


def install_id(request: Request) -> Optional[str]:
    """Заголовок `X-Install-Id` — случайный UUID установки приложения (тот же,
    что у воронки до входа, `api_v1_funnel`). Не UUID или нет — None."""
    raw = (request.headers.get("x-install-id") or "").strip()
    if not raw or len(raw) > 64:
        return None
    try:
        return str(uuid.UUID(raw))
    except ValueError:
        return None


# Последняя установка, записанная для атлета в этом процессе: запись в базу —
# только при смене, а не на каждый запрос.
_INSTALL_SEEN: dict[int, str] = {}


async def _remember_install(request: Request, user_id: int) -> None:
    """Склеить установку с аккаунтом: шаги воронки до входа и анонимные
    запросы (`X-Install-Id` в логе) — с атлетом после входа."""
    install = install_id(request)
    if install is None or _INSTALL_SEEN.get(user_id) == install:
        return
    try:
        await db.set_user_install_id(user_id, install)
        _INSTALL_SEEN[user_id] = install
    except Exception as exc:
        # Склейка — попутная запись: не легла сейчас, ляжет следующим запросом
        # (`_INSTALL_SEEN` не обновился). Не тревога админу, а строка в журнал.
        logger.warning("install id not saved for user %s: %s", user_id, exc)


async def authed_user_id(request: Request) -> int:
    """Bearer-токен → telegram_id, либо ApiError(401).

    Разрезолвленный id кладётся в `request.state.user_id` — оттуда его берёт
    middleware лога действий (`api_v1_activity`), которая работает уже ПОСЛЕ
    обработчика и сама токен не разбирает. Иначе за каждый запрос было бы два
    похода в базу за одним и тем же ответом, а на запрос без токена — ещё и
    лишний. Заодно это единственное место, где «кто это» вообще выясняется:
    любой новый обработчик получает пометку в ленте просто потому, что зовёт
    эту функцию.
    """
    auth = request.headers.get("authorization", "")
    if not auth.lower().startswith("bearer "):
        raise ApiError(401, "unauthorized", "missing bearer token")
    token = auth[len("bearer "):].strip()
    user_id = await db.resolve_api_token(token)
    if user_id is None:
        raise ApiError(401, "unauthorized", "invalid or revoked token")
    request.state.user_id = user_id
    await _remember_install(request, user_id)
    # Сам токен — для POST /auth/logout: он гасит только токен этого
    # устройства, а не все токены человека.
    request.state.api_token = token
    user = await db.get_user(user_id)
    # Строка пользователя — на весь запрос: язык берётся из неё здесь же, а
    # обработчикам, которым она нужна сразу после входа, незачем читать её из
    # базы второй раз (см. authed_user). Изменил пользователя по ходу
    # обработчика — перечитай сам: это снимок на момент входа.
    request.state.user = user
    request.state.lang = _set_request_lang(user)
    # Клиент для событий, которые пишет сама база (lifecycle_events): тот же
    # «один раз на весь обработчик», что и язык.
    lifecycle_events.enter(lifecycle_events.PLATFORM_IOS, request.headers.get("x-app-version"))
    # Общая цель отдыха атлета — тем же «один раз на обработчик»: её читает
    # каждый объект упражнения (exercise_json → rest_defaults.rest_json).
    rest_defaults.set_user_default(
        # `in` у sqlite3.Row ищет по значениям, а не по именам колонок.
        user["rest_default_seconds"] if user is not None and "rest_default_seconds" in user.keys() else None  # noqa: SIM118
    )
    # Единица и пол — для веса «для старта» (`start_weight`) в каждом объекте
    # упражнения, тем же «один раз на обработчик».
    exercise_start_weights.set_request_profile(user)
    # Род званий, значков и подписей («Втянулась», «ТЫ ПОДНЯЛА») — тоже на
    # весь обработчик, как язык.
    i18n.set_gender(i18n.user_gender(user))
    return user_id


async def authed_user(request: Request) -> tuple[int, Any]:
    """То же, что authed_user_id, плюс строка `users` — уже прочитанная при
    входе, без второго похода в базу. 404, если строки нет (токен пережил
    пользователя — так бывает только посреди сноса аккаунта)."""
    user_id = await authed_user_id(request)
    user = request.state.user
    if user is None:
        raise ApiError(404, "not_found", "user not found")
    return user_id, user


def _set_request_lang(user: Any) -> str:
    """Язык ответа на весь этот запрос — из users.lang.

    У бота язык выставляет middleware на каждый апдейт (main.py); у /v1 такого
    слоя не было, и любой обработчик, забывший свой `with i18n.use_lang(...)`,
    отвечал англоязычному атлету по-русски — дефолт ContextVar. Так протекали
    ответы тренера (языковой хвост промпта), описания техники, ошибки
    «фото слишком большое». Раз «кто это» выясняется только здесь, язык
    выставляется здесь же, и новому обработчику забыть его уже нечем.

    Обычный `set_lang`, а не `use_lang`: сбросить значение некому, и не нужно —
    обработчик Starlette идёт в своей задаче (BaseHTTPMiddleware
    api_v1_activity запускает приложение отдельной задачей, uvicorn — задачей
    на запрос), а задача живёт в копии контекста, так что язык не утекает ни в
    соседний запрос, ни наружу. Явные `with i18n.use_lang(...)` в модулях
    остаются: они не мешают и держат язык там, где функцию зовут не из запроса.
    """
    lang = user["lang"] if user is not None and user["lang"] in i18n.SUPPORTED else i18n.DEFAULT_LANG
    i18n.set_lang(lang)
    return lang


async def json_body(request: Request) -> dict[str, Any]:
    try:
        body = await request.json()
    except Exception as exc:
        raise ApiError(400, "bad_request", "invalid JSON body") from exc
    if not isinstance(body, dict):
        raise ApiError(400, "bad_request", "JSON object expected")
    return body


def _type_name(expected_type: type | tuple[type, ...]) -> str:
    """Имя типа для текста ошибки — и для кортежа тоже.

    `require(body, "weight", (int, float))` — обычный вызов (вес приходит и
    целым, и дробным), а у кортежа нет `__name__`: до этого хелпера строка
    собиралась прямо в f-строке, и запрос со строковым весом падал 500-й,
    хотя проверка типа как раз сработала правильно.
    """
    if isinstance(expected_type, tuple):
        return " or ".join(t.__name__ for t in expected_type)
    return expected_type.__name__


def require(body: dict[str, Any], key: str, expected_type: type | tuple[type, ...]) -> Any:
    if key not in body:
        raise ApiError(400, "bad_request", f"missing field: {key}")
    value = body[key]
    if not isinstance(value, expected_type) or isinstance(value, bool) and expected_type is not bool:
        raise ApiError(400, "bad_request", f"field {key} must be {_type_name(expected_type)}")
    return value


def optional_str(body: dict[str, Any], key: str) -> str | None:
    """Необязательная строка: отсутствует или null — None, пустая после
    strip — тоже None. Клиенту незачем различать «не прислал поле» и
    «прислал пустую строку»: и то и другое значит «нет значения»."""
    value = body.get(key)
    if value is None:
        return None
    if not isinstance(value, str):
        raise ApiError(400, "bad_request", f"field {key} must be str")
    # Управляющие символы (NUL, ESC…) — вон, переводы строк остаются: через
    # эту функцию идут и описания/заметки (formatting.strip_control_chars).
    value = formatting.strip_control_chars(value, keep_newlines=True).strip()
    return value or None


def optional_int(body: dict[str, Any], key: str) -> int | None:
    value = body.get(key)
    if value is None:
        return None
    if not isinstance(value, int) or isinstance(value, bool):
        raise ApiError(400, "bad_request", f"field {key} must be int")
    return value


# ---------- медиавложения (data: URL) ----------
#
# Разбор общий для всех вложений `/v1`: голоса (api_v1_voice.py, POST /ai/voice
# и POST /workouts/{id}/sets/voice), фото и видео вопроса тренеру (api_v1_ai.py,
# POST /ai/ask и POST /ai/video). Формат один и тот же — `data:<mime>;base64,...`
# в обычном JSON-теле, без multipart (см. докстринг api_v1_voice.py, почему).
# Разрешённый список MIME и потолок байт у каждого вложения свои, поэтому
# здесь только разбор строки и base64, а не готовое решение «слишком большое».
_DATA_URL_RE = re.compile(r"^data:([^;,]+);base64,(.+)$", re.DOTALL)


def decode_data_url(
    data_url: str,
    extension_by_mime: dict[str, str],
    *,
    field: str = "data_url",
    max_bytes: Optional[int] = None,
    too_big_error: Optional[tuple[int, str, str]] = None,
) -> tuple[bytes, str, str]:
    """`data:<mime>;base64,<payload>` → (сырые байты, mime, расширение по списку).

    `extension_by_mime` — что вызывающий готов принять; MIME не из списка —
    415, а не 400: тело запроса синтаксически валидно, просто формат вложения
    не поддержан. `field` — только для текста ошибки, чтобы «фото» и «видео»
    не путались в одном логе.

    `max_bytes`/`too_big_error` — необязательная проверка потолка размера,
    тем же кодом/текстом ошибки, что раньше собирал каждый вызывающий сам
    ПОСЛЕ декодирования (`(status, code, message)`, ровно то, что уходит в
    `ApiError(*too_big_error)`). Смысл лимитов не меняется — только момент
    проверки: сперва оценка декодированного размера по длине самой base64-
    строки, ДО base64.b64decode, а не после того, как заведомо огромное
    вложение уже целиком легло в память. Base64 кодирует 3 байта в 4 символа
    (плюс паддинг), поэтому декодированный размер не может быть больше
    `ceil(len(payload) * 3 / 4)` — это гарантированная верхняя оценка, а не
    догадка: она не может пропустить настоящее вложение мимо проверки, но
    может (и должна) отсечь заведомо большее, не читая его байты. Точная
    проверка после реального decode остаётся как второй барьер — на случай
    percent-подобных искажений оценки, а не потому что ей не доверяют.
    """
    match = _DATA_URL_RE.match((data_url or "").strip())
    if not match:
        raise ApiError(400, "bad_request", f"{field} must be a data: URL")
    mime = match.group(1).strip().lower()
    ext = extension_by_mime.get(mime)
    if ext is None:
        allowed = ", ".join(sorted(set(extension_by_mime.values())))
        raise ApiError(
            415,
            "unsupported_media_type",
            f"unsupported format {mime!r} in {field}; allowed extensions: {allowed}",
        )
    payload = match.group(2)
    if max_bytes is not None and too_big_error is not None:
        # Для валидного base64 (длина кратна 4, паддинг только "=" в конце)
        # это точный декодированный размер, не просто прикидка сверху — учёт
        # паддинга не даёт срезать честные вложения на самой границе лимита.
        # Искажённый (не кратный 4, "=" не на месте) base64 всё равно упадёт
        # чуть ниже, на настоящем b64decode, с тем же bad_request, что и
        # раньше — эта оценка его не подменяет, только избегает лишнего
        # decode для того, что уже видно как заведомо большое по длине строки.
        padding = 2 if payload.endswith("==") else 1 if payload.endswith("=") else 0
        estimated_bytes = (len(payload) * 3) // 4 - padding
        if estimated_bytes > max_bytes:
            raise _too_big(too_big_error)
    try:
        raw = base64.b64decode(payload, validate=True)
    except Exception as exc:
        raise ApiError(400, "bad_request", f"invalid base64 payload in {field}") from exc
    if max_bytes is not None and too_big_error is not None and len(raw) > max_bytes:
        raise _too_big(too_big_error)
    return raw, mime, ext


def _too_big(error: tuple[int, str, str]) -> ApiError:
    """`too_big_error` несёт уже локализованный текст (его собирают под
    use_lang у вызывающих) — он и есть человеческое сообщение."""
    status, code, text = error
    return ApiError(status, code, f"{code}: payload too large", human=text)


def rest_seconds_field(body: dict[str, Any], key: str) -> Optional[int]:
    """Цель отдыха из тела PATCH: целое секунд в границах
    rest_defaults.MIN_REST_SECONDS..MAX_REST_SECONDS или null (снять). Иное —
    400 `invalid_rest_seconds` с подсказкой тренера на языке атлета."""
    value = body.get(key)
    if value is None:
        return None
    if not rest_defaults.valid_seconds(value):
        raise ApiError(
            400, "invalid_rest_seconds",
            f"{key} must be an integer between {rest_defaults.MIN_REST_SECONDS} "
            f"and {rest_defaults.MAX_REST_SECONDS} or null",
            key="api.error.invalid_rest_seconds",
            min=rest_defaults.MIN_REST_SECONDS, max=rest_defaults.MAX_REST_SECONDS,
        )
    return value


def reject_weight_on_reps_only(exercise, weight: float) -> None:
    """400 `weight_on_bodyweight_exercise` на вес ≠ 0 у упражнения «только
    повторы» (seed_data.is_reps_only). `message` — подсказка тренера на языке
    атлета (язык запроса уже выставил authed_user_id): повторы числом, с
    поясом — вариант «… с весом» из каталога. Вес 0 — обычный подход."""
    if not weight or not seed_data.exercise_is_reps_only(exercise):
        return
    raise ApiError(
        400,
        "weight_on_bodyweight_exercise",
        "weight is not accepted for a bodyweight-only exercise",
        human=seed_data.reps_only_weight_refusal(exercise["original_name"], i18n.get_lang()),
    )


def exercise_json(row) -> dict[str, Any]:
    """Сериализация упражнения — общая для api_v1.py (CRUD своих упражнений)
    и api_v1_templates.py (форк каталожного шаблона возвращает уже свою
    заведённую копию тем же форматом, каким её потом отдаст GET /exercises)."""
    data = {
        "id": row["id"],
        "display_name": row["display_name"],
        "original_name": row["original_name"],
        "primary_group_id": row["primary_group_id"],
        "equipment": row["equipment"],
        "unilateral": bool(row["unilateral"]),
        "attachment": row["attachment"],
        "bodyweight_load": row["bodyweight_load"],
        # Своим весом без доп. веса (seed_data.is_reps_only): живой трекер
        # спрашивает только повторы, вес 0. Подход с весом ≠ 0 сервер отвергает
        # 400 `weight_on_bodyweight_exercise` (reject_weight_on_reps_only).
        "reps_only": seed_data.exercise_is_reps_only(row),
        # Чем меряется подход: "weight_reps" (вес × повторы) или "cardio" —
        # время `duration_sec` и необязательная дистанция `distance_m`
        # (exercises.measure). Всегда строка.
        "measure": seed_data.measure_of(row),
        # Вес «для старта» у упражнения без истории (exercise_start_weights):
        # по идентичности каталога, полу и единице атлета; null — своё
        # упражнение вне каталога или веса нет по смыслу. Живой трекер
        # приложения берёт его раньше угадывания по имени (StartingBasis).
        "start_weight": exercise_start_weights.for_request(row),
        "description": row["description"],
        # Есть ли что показать на карточке — своё описание или встроенное из
        # каталога. Та же проверка, что ставит «📝 » у кнопки упражнения в
        # боте (handlers/exercises._exercise_list_label): сам текст отдаёт
        # GET /exercises/{id}/description, а список рисует только значок.
        "has_description": bool(exercise_descriptions.effective_description(row)),
        "is_archived": bool(row["is_archived"]),
        # Миниатюра строки списка — первый каталожный кадр, публичный URL той
        # же формы, что `images` у GET /exercises/{id}/media; null — кадров нет.
        "thumb": exercise_media.thumb_url_for(row),
        # Картинки техники каталога убраны атлетом (копия «без картинок» или
        # PATCH `media_hidden`) — `thumb` и /media пусты; `has_catalog_media` —
        # есть ли что вернуть (кадры или клип по идентичности, убраны или нет).
        "media_hidden": exercise_media.media_hidden(row),
        "has_catalog_media": exercise_media.has_catalog_media(row),
        # Своё фото атлета — приватные байты за токеном (GET /exercises/{id}/photo),
        # в `thumb` оно не попадает; флаг говорит приложению, что за ним есть
        # смысл сходить. True только когда файл на месте — фото, живущее пока
        # только ссылкой в Telegram, ручка /photo отдать не может.
        "has_photo": exercise_photos.path_for_exercise(row) is not None,
        # Цель таймера отдыха (rest_defaults.py): своя у упражнения → общая
        # атлета (/v1/settings `rest_default_seconds`) → авто по каталогу;
        # `rest_seconds_custom` — стоит ли своя (PATCH /exercises/{id}).
        **rest_defaults.rest_json(row),
    }
    # Число записанных подходов — только у строк списка GET /exercises
    # (db.list_user_exercises*), остальные выборки (поиск, архив, создание,
    # форк шаблона) этой колонки не несут и поля не получают. `.keys()` здесь
    # нужен: `in` у sqlite3.Row ищет по значениям, а не по именам колонок.
    if "set_count" in row.keys():  # noqa: SIM118
        data["set_count"] = row["set_count"]
    return data


async def trained_exercise_stats(user_id: int, *, tz_offset: int | None = None) -> dict[int, dict[str, Any]]:
    """Сколько законченных тренировок с упражнением и местный день последней —
    `sessions` и `last_workout_at` по id упражнения. Та же выборка
    (db.list_trained_exercises) и те же имена полей, что у строк «Всех
    упражнений» клиента у тренера (coach_service.client_exercises): свой
    «Прогресс» атлета и «Прогресс клиента» показывают одно и то же. Упражнения
    без законченных тренировок в словарь не попадают — поля им не нужны."""
    rows = await db.list_trained_exercises(user_id, tz_offset=tz_offset, limit=TRAINED_STATS_LIMIT)
    return {row["id"]: {"sessions": row["sessions"], "last_workout_at": row["last_day"]} for row in rows}


# Потолок выборки для подписей своих упражнений: больше упражнений с
# законченными подходами у одного атлета не бывает на практике, а без потолка
# выборка тянула бы всё подряд.
TRAINED_STATS_LIMIT = 2000


def query_int(request: Request, key: str, default: int, *, minimum: int = 0, maximum: int | None = None) -> int:
    """Числовой query-параметр с потолком. Потолок обязателен там, где
    параметр управляет размером выборки: `?limit=1000000` иначе тянет из
    базы всё подряд на каждый запрос."""
    raw = request.query_params.get(key)
    if raw is None:
        return default
    try:
        value = int(raw)
    except ValueError as exc:
        raise ApiError(400, "bad_request", f"{key} must be int") from exc
    if value < minimum:
        raise ApiError(400, "bad_request", f"{key} must be >= {minimum}")
    if maximum is not None and value > maximum:
        return maximum
    return value


# Больше этого id в `?exclude_workout=` не бывает: у приложения одно окно
# «Вернуть» на всё, и в нём одна тренировка плюс, может быть, прежняя, чей
# `DELETE` ещё летит. Потолок — чтобы строка запроса не превращалась в
# `NOT IN` на тысячу параметров.
MAX_EXCLUDED_WORKOUTS = 10


def query_excluded_workouts(request: Request) -> tuple[int, ...]:
    """`?exclude_workout=17&exclude_workout=18` — тренировки, которых для
    этого ответа уже нет: приложение удаляет с окном «Вернуть», и пока
    `DELETE` ждёт, сводки (главная, посещения, прогресс упражнения) не должны
    считать удаляемую. Чужой или несуществующий id ничего не меняет — фильтр
    в запросах и так по своему `user_id`. Порядок сохранён, повторы сняты."""
    values = request.query_params.getlist("exclude_workout")
    ids: list[int] = []
    for raw in values:
        try:
            value = int(raw)
        except ValueError as exc:
            raise ApiError(400, "bad_request", "exclude_workout must be int") from exc
        if value not in ids:
            ids.append(value)
    if len(ids) > MAX_EXCLUDED_WORKOUTS:
        raise ApiError(
            400, "bad_request", f"exclude_workout: at most {MAX_EXCLUDED_WORKOUTS} ids"
        )
    return tuple(ids)


# ---------- даты ----------

def parse_date(raw: Any, field: str = "date") -> dt.date:
    """YYYY-MM-DD → date, иначе 400. Один разбор на весь `/v1`: строки ошибок
    у одинаковых полей должны совпадать между ручками."""
    if not isinstance(raw, str):
        raise ApiError(400, "bad_request", f"{field} must be a string YYYY-MM-DD")
    try:
        return dt.date.fromisoformat(raw)
    except ValueError as exc:
        raise ApiError(400, "bad_request", f"{field} must be YYYY-MM-DD") from exc


async def reject_future_date(date: dt.date, user_id: int, field: str = "date") -> None:
    """«Завтра» не бывает ни у тренировки, ни у съеденного: и то и другое —
    запись о том, что УЖЕ произошло. Проверка одна на все такие ручки
    (backfill, перенос даты тренировки, запись еды), иначе одна из них
    неизбежно останется без неё.

    Сегодня — по часовому поясу пользователя, а не по UTC сервера: вечером в
    UTC+3 серверное «завтра» наступает на три часа раньше человеческого, и
    честная запись за сегодня отлетала бы с 400.
    """
    user = await db.get_user(user_id)
    if date > timeutil.user_today(user):
        raise ApiError(400, "bad_request", f"{field} is in the future", key="input.date_in_future")


# ---------- офлайн-синхронизация ----------

OFFLINE_MAX_AGE_DAYS = 7
"""Насколько давно могла начаться тренировка, приехавшая из офлайн-очереди.
Дальше — только ручное занесение задним числом (POST /workouts/backfill). В
тексте `input.moment_too_old` это «неделя»: меняешь число — меняй и текст."""

OFFLINE_FUTURE_SLACK = dt.timedelta(minutes=5)
"""Запас на расхождение часов телефона и сервера."""


def client_id(body: dict[str, Any], key: str = "client_id") -> str | None:
    """Необязательная метка с телефона: UUID строкой. Возвращается в
    нормальной форме (нижний регистр, с дефисами), чтобы `ABC…` и `abc…` были
    одной меткой."""
    raw = optional_str(body, key)
    if raw is None:
        return None
    try:
        return str(uuid.UUID(raw))
    except ValueError as exc:
        raise ApiError(
            400, "bad_request", f"field {key} must be a UUID", key="input.client_id_invalid"
        ) from exc


def client_moment(
    body: dict[str, Any], key: str, *, clamp_future: bool = False
) -> dt.datetime | None:
    """Необязательный момент времени с телефона (ISO 8601) как наивный UTC —
    так время лежит в базе. Со смещением («Z», «+03:00») переводится в UTC,
    без смещения читается как UTC. Не из будущего (дальше запаса на часы) и не
    старше OFFLINE_MAX_AGE_DAYS.

    `clamp_future=True` — момент из будущего не отвергается, а подрезается до
    «сейчас» сервера: так у `finished_at` при завершении тренировки. Отказ тут
    теряет финиш целиком (приложение считает 400 окончательным), а телефон с
    убежавшими часами — не вина человека."""
    raw = optional_str(body, key)
    if raw is None:
        return None
    try:
        moment = dt.datetime.fromisoformat(raw.replace("Z", "+00:00").replace("z", "+00:00"))
    except ValueError as exc:
        raise ApiError(
            400, "bad_request", f"field {key} must be ISO 8601", key="input.moment_invalid"
        ) from exc
    if moment.tzinfo is not None:
        moment = moment.astimezone(dt.timezone.utc).replace(tzinfo=None)
    moment = moment.replace(microsecond=0)
    now = timeutil.utc_now()
    if moment > now + OFFLINE_FUTURE_SLACK and not clamp_future:
        raise ApiError(400, "bad_request", f"{key} is in the future", key="input.moment_in_future")
    if moment < now - dt.timedelta(days=OFFLINE_MAX_AGE_DAYS):
        raise ApiError(
            400, "bad_request", f"{key} is older than {OFFLINE_MAX_AGE_DAYS} days",
            key="input.moment_too_old",
        )
    return min(moment, now)


def set_created_at(body: dict[str, Any], workout) -> str | None:
    """Момент подхода с телефона (`created_at`, ISO 8601) для записи, сделанной
    без связи и досланной позже, — в формате базы (наивный UTC, секунды), или
    `None`, когда поля нет: тогда подход встаёт на «сейчас» сервера, как у
    старых сборок.

    Любой отказ по самому полю — не повод отказывать подходу: офлайн-очередь
    приложения считает 400 окончательным и снимает подход, то есть теряет его.
    Поэтому будущее подрезается до «сейчас» (часы телефона убежали), а не ISO
    и момент старше OFFLINE_MAX_AGE_DAYS (7 дней — дальше сервер времени с
    телефона не верит, как у `started_at`) просто не учитываются: подход
    пишется «сейчас», как у `finished_at`. Раньше начала тренировки подход не
    бывает — подтягивается к `started_at`."""
    try:
        moment = client_moment(body, "created_at", clamp_future=True)
    except ApiError as exc:
        if exc.key in ("input.moment_too_old", "input.moment_invalid"):
            return None
        raise
    if moment is None:
        return None
    try:
        started = dt.datetime.fromisoformat(workout["started_at"])
    except (TypeError, ValueError):
        started = None
    if started is not None:
        if started.tzinfo is not None:
            started = started.astimezone(dt.timezone.utc).replace(tzinfo=None)
        moment = max(moment, started)
    return moment.isoformat(timespec="seconds")


# ---------- числа подхода ----------
#
# Границы — те же, что у parser.py, которым разбирается строка «100 8» и в
# боте, и в /v1 (POST /workouts/{id}/sets/text). Своих чисел здесь нет
# намеренно: живая запись, принимающая reps=1000000000, и её же редактор,
# отвергающий то же самое, — это один и тот же подход, который клиент может
# записать, но не может поправить.

def optional_non_negative_number(
    body: dict[str, Any], key: str, maximum: float | None = None
) -> Optional[float]:
    """Необязательное неотрицательное конечное число из тела (ккал, БЖУ):
    None, если поля нет или оно null. `True` — не число (bool в Python —
    подкласс int, и без явной проверки `"protein": true` ложилось в базу как
    1 г белка), NaN/Infinity (их принимает json.loads) — тоже, отрицательное
    — опечатка, а не «съел минус 9000 ккал». `maximum` — потолок по месту
    (ккал и граммы — разные): 1e308 конечное число, но в сумме за день уже
    даёт inf в JSON-ответе."""
    value = body.get(key)
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ApiError(400, "bad_request", f"{key} must be a number")
    if not math.isfinite(value):
        raise ApiError(400, "bad_request", f"{key} must be a finite number")
    if value < 0:
        raise ApiError(
            400, "bad_request", f"{key} must not be negative", key="api.error.number_negative"
        )
    if maximum is not None and value > maximum:
        raise ApiError(
            400, "bad_request", f"{key} must be at most {maximum:g}",
            key="api.error.number_too_big", max=f"{maximum:g}",
        )
    return value


def set_weight(value: Any, field: str = "weight") -> float:
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        raise ApiError(400, "bad_request", f"{field} must be a number")
    weight = float(value)
    # json.loads принимает NaN и Infinity: NaN проходил обе проверки ниже
    # (любое сравнение с ним ложно) и падал 500-й уже на NOT NULL в sets.
    if not math.isfinite(weight):
        raise ApiError(400, "bad_request", f"{field} must be a finite number")
    # 0 — это не «пусто», а честный вес собственного тела (подтягивания).
    if weight < 0:
        raise ApiError(400, "bad_request", f"{field} must not be negative", key="api.error.weight_negative")
    if weight > parser.MAX_WEIGHT:
        raise ApiError(
            400, "bad_request", f"{field} must be at most {parser.MAX_WEIGHT:.0f}",
            key="input.weight_too_big", max=f"{parser.MAX_WEIGHT:.0f}",
        )
    return weight


# Пояс в users.tz_offset — целые часы, и тот же диапазон, что у пикера бота
# (keyboards.timezone_picker_keyboard) и PATCH /settings: UTC-11 … UTC+14.
TZ_OFFSET_MIN, TZ_OFFSET_MAX = -11, 14
# Настоящие офсеты устройства в минутах: от UTC-12:00 до UTC+14:00.
_DEVICE_TZ_MINUTES_MIN, _DEVICE_TZ_MINUTES_MAX = -12 * 60, 14 * 60


def device_tz_offset_hours(value: Any) -> Optional[int]:
    """Офсет устройства в минутах (TimeZone.secondsFromGMT / 60 у iOS) → часы
    для users.tz_offset, или None, если прислано не целое число в разумных
    границах.

    Модель пояса — целые часы (timeutil, db._local_day), поэтому получасовые
    пояса округляются до ближайшего часа, половина — вверх: Индия (+5:30) → +6,
    Непал (+5:45) → +6, Ньюфаундленд (-3:30) → -3. Сутки у такого человека
    режутся с ошибкой в полчаса, а не в несколько часов, как с чужим дефолтом
    config.DEFAULT_TZ_OFFSET. Клиент (DeviceTimeZone.swift в приложении)
    округляет так же, чтобы сравнивать с tz_offset из /settings.
    """
    if not isinstance(value, int) or isinstance(value, bool):
        return None
    if not _DEVICE_TZ_MINUTES_MIN <= value <= _DEVICE_TZ_MINUTES_MAX:
        return None
    hours = (value + 30) // 60
    return max(TZ_OFFSET_MIN, min(TZ_OFFSET_MAX, hours))


def bodyweight_value(value: Any, field: str = "weight") -> float:
    """Вес тела из тела запроса — та же жёсткая граница, что у ввода веса в боте
    (parser.parse_bodyweight: больше нуля и меньше _BODYWEIGHT_HARD_MAX) и тот
    же текст. Без неё POST/PATCH /bodyweight принимали 0, -80 и 10^9, и такая
    запись навсегда кривила график. Мягкий переспрос «точно 8 кг?» — дело
    клиента (BodyweightViewModel.implausibilityWarning), здесь только отказ
    невозможному."""
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        raise ApiError(400, "bad_request", f"{field} must be a number", key="input.bodyweight_invalid")
    weight = float(value)
    # Сравнение «внутри», а не «снаружи»: NaN (json.loads его принимает) не
    # проходит ни одну из двух половин и тоже отлетает.
    if not (0 < weight < parser._BODYWEIGHT_HARD_MAX):
        raise ApiError(
            400, "bad_request",
            f"{field} must be greater than 0 and less than {parser._BODYWEIGHT_HARD_MAX:.0f}",
            key="input.bodyweight_out_of_range",
        )
    return weight


# Запас на «завтра» у метки взвешивания: клиент шлёт своё местное время, а у
# UTC+14 оно на 14 часов впереди серверного UTC — старые сборки приложения
# так и пишут местный полдень выбранного дня.
_LOGGED_AT_FUTURE_SLACK = dt.timedelta(days=1)


def bodyweight_logged_at(value: Any, field: str = "logged_at") -> str:
    """Метка взвешивания из тела запроса → наивный UTC ISO (как всё в базе).

    Раньше строка ложилась в базу как пришла, любая: «вчера», «abc» — и потом
    `fromisoformat` у графика в боте падал на ней целым экраном. Метка с
    поясом (`...Z`, `+03:00`) приводится к UTC; без пояса считается уже UTC —
    так её и шлёт приложение. Запись из далёкого будущего — тоже опечатка, а
    не взвешивание."""
    if not isinstance(value, str):
        raise ApiError(400, "bad_request", f"{field} must be an ISO 8601 string")
    try:
        moment = dt.datetime.fromisoformat(value.strip())
    except ValueError as exc:
        raise ApiError(400, "bad_request", f"{field} must be an ISO 8601 datetime") from exc
    if moment.tzinfo is not None:
        moment = moment.astimezone(dt.timezone.utc).replace(tzinfo=None)
    now = dt.datetime.now(dt.timezone.utc).replace(tzinfo=None)
    if moment > now + _LOGGED_AT_FUTURE_SLACK:
        raise ApiError(400, "bad_request", f"{field} is in the future")
    return moment.isoformat(timespec="seconds")


def set_reps(value: Any, field: str = "reps") -> int:
    if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
        raise ApiError(400, "bad_request", f"{field} must be a positive int", key="input.reps_zero")
    if value > parser.MAX_REPS:
        raise ApiError(
            400, "bad_request", f"{field} must be at most {parser.MAX_REPS}",
            key="input.reps_too_many", max=parser.MAX_REPS,
        )
    return value


# ---------- кардио ----------

def measure_field(body: dict[str, Any], field: str = "measure") -> Optional[str]:
    """`measure` из тела: "weight_reps" → None (вес × повторы, как в базе),
    "cardio" → seed_data.MEASURE_CARDIO. Другое — 400 `bad_measure`.
    Вызывающий сам проверяет, прислано ли поле вообще."""
    value = body.get(field)
    if value not in seed_data.MEASURES:
        raise ApiError(400, "bad_measure", f"{field} must be one of {', '.join(seed_data.MEASURES)}")
    return seed_data.MEASURE_CARDIO if value == seed_data.MEASURE_CARDIO else None


def _present(body: dict[str, Any], field: str) -> bool:
    return body.get(field) is not None


def cardio_duration(value: Any, field: str = "duration_sec") -> int:
    """Время кардио-подхода в секундах: целое > 0 и не больше суток."""
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ApiError(400, "cardio_duration_required", f"{field} must be a positive int")
    seconds = int(round(value))
    if seconds <= 0:
        raise ApiError(400, "cardio_duration_required", f"{field} must be a positive int")
    if seconds > parser.CARDIO_MAX_SECONDS:
        raise ApiError(
            400, "bad_duration", f"{field} must be at most {parser.CARDIO_MAX_SECONDS}",
            key="input.cardio_too_long",
        )
    return seconds


def cardio_distance(value: Any, field: str = "distance_m") -> Optional[float]:
    """Дистанция кардио-подхода в метрах: null или число > 0 (до 1000 км)."""
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ApiError(400, "bad_distance", f"{field} must be a positive number or null")
    if value <= 0:
        raise ApiError(400, "bad_distance", f"{field} must be a positive number or null")
    if value > parser.CARDIO_MAX_METERS:
        raise ApiError(
            400, "bad_distance", f"{field} must be at most {parser.CARDIO_MAX_METERS:.0f}",
            key="input.cardio_too_far",
        )
    return round(float(value), 1)


def cardio_set_fields(body: dict[str, Any], exercise) -> Optional[tuple[int, Optional[float]]]:
    """Время и дистанция подхода из тела — у кардио-упражнения (`duration_sec`
    обязателен, `distance_m` — нет, вес и повторы не нужны), иначе None.
    Время или дистанция у силового упражнения — 400 `duration_not_for_strength`:
    молча записать «0×0» вместо пробежки хуже, чем сказать."""
    if not seed_data.is_cardio(exercise):
        if _present(body, "duration_sec") or _present(body, "distance_m"):
            raise ApiError(
                400, "duration_not_for_strength",
                "duration_sec/distance_m are only accepted for a cardio exercise",
            )
        return None
    if not _present(body, "duration_sec"):
        if _app_before_cardio():
            # Сборка до кардио не знает, что упражнение кардио, и шлёт вес ×
            # повторы. Записать это нечем, а «укажи минуты» ей не помочь —
            # полей времени у неё нет: просим обновиться.
            raise ApiError(400, "app_update_required", "this app build cannot log cardio; update the app")
        raise ApiError(400, "cardio_duration_required", "missing field: duration_sec")
    return cardio_duration(body["duration_sec"]), cardio_distance(body.get("distance_m"))


# Первая сборка iOS с вводом кардио (время и дистанция, training_log_bot_ios#1116).
CARDIO_MIN_APP_BUILD = 173
_APP_BUILD = re.compile(r"\((\d+)\)")


def _app_before_cardio() -> bool:
    """Запрос из приложения сборки старше CARDIO_MIN_APP_BUILD (по `X-App-Version`
    «1.0.14 (167)»). Сборку не разобрать — считаем новой: просьба «обнови»
    свежей сборке была бы неправдой."""
    if lifecycle_events.platform() != lifecycle_events.PLATFORM_IOS:
        return False
    match = _APP_BUILD.search(lifecycle_events.app_version() or "")
    return bool(match) and int(match.group(1)) < CARDIO_MIN_APP_BUILD


def set_rpe(value: Any, field: str = "rpe") -> Optional[float]:
    if value is None:
        return None
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        raise ApiError(400, "bad_request", f"{field} must be a number or null")
    rpe = float(value)
    # Та же шкала, что у parser._parse_rpe: RPE — это 0…10, «99» означает
    # опечатку, а не невероятное усилие.
    if not (0 < rpe <= 10):
        raise ApiError(400, "bad_request", f"{field} must be between 0 and 10", key="input.rpe_range")
    return rpe
