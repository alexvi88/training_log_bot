"""REST `/v1` для каталога упражнений (шаблоны из free-exercise-db).

В боте это handlers/exercises.py и handlers/routines.py: при подборе
упражнения (свой список пуст или не нашлось нужного) показываются шаблоны
каталога (`db.search_exercise_templates` / `db.list_templates_in_group`) —
превью с фото/техникой (`exercise_media`, `exercise_descriptions`), а
«➕ Добавить» форкает шаблон в свою копию (`db.fork_exercise_from_template`,
callback `tpladd`). GET /exercises отдаёт только уже свои упражнения — этот
модуль закрывает дыру, через которую в приложении вообще нечем было найти
шаблон, посмотреть его и завести себе, не изобретая новой семантики поверх
уже существующей в боте.

Шаблон (`is_template=1`, `user_id IS NULL`) — общий для всех read-only ряд,
владения у него нет; проверять есть что у самого форка (см. `_owned_template`,
которая лишь убеждается, что id вообще шаблон, а не чужое упражнение).
Имя шаблона в базе всегда каноническое (русское) — эндпоинты локализуют его на
рендере под `i18n.use_lang(user["lang"])`, тем же приёмом, что и
`/programs/catalog` в api_v1_programs.py.
"""

from __future__ import annotations

from typing import Any

from starlette.requests import Request
from starlette.routing import Route

import api_v1_ai
import api_v1_common as common
import api_v1_media
import db
import exercise_alternatives
import exercise_descriptions
import exercise_duplicates
import exercise_media
import exercise_muscles
import i18n
import search_ask
import seed_data
from api_v1_common import JSONResponse

ApiError = common.ApiError
_authed_user_id = common.authed_user_id
_query_int = common.query_int


async def _owned_template(template_id: int):
    """"Владение" шаблоном — это просто "id существует и это шаблон, а не чужое
    личное упражнение": каталог общий, проверять здесь больше нечего (в
    отличие от _owned_exercise в других модулях, где важен user_id)."""
    template = await db.get_exercise(template_id)
    if template is None or not template["is_template"]:
        raise ApiError(404, "not_found", "template not found")
    return template


async def _user_lang(user_id: int) -> str:
    user = await db.get_user(user_id)
    return user["lang"] if user else i18n.DEFAULT_LANG


def _media_json(template) -> dict[str, Any]:
    """Тот же формат, что и GET /exercises/{id}/media (api_v1_media.py) —
    приложению незачем различать экран уже своего упражнения и превью ещё не
    форкнутого шаблона."""
    images = [api_v1_media.media_file_url(p) for p in exercise_media.get_images_for(template)]
    animation = exercise_media.get_animation_for(template)
    return {
        "images": images,
        "animation": api_v1_media.media_file_url(animation) if animation else None,
        "has_media": bool(images or animation),
        # Схема мышц — тем же объектом, что кадры: оба экрана приложения,
        # где она нарисована (превью шаблона и карточка упражнения), уже
        # читают `media`. Не из каталога — `null` (exercise_muscles).
        "muscles": exercise_muscles.for_exercise(template),
    }


def _template_list_json(template, lang: str) -> dict[str, Any]:
    return {
        "id": template["id"],
        # `name`/`display_name` шаблона в базе всегда по-русски (см. докстринг
        # db.search_exercise_templates) — то, что видит атлет, локализуется тут.
        "name": seed_data.localized_exercise_name(template["name"], lang),
        # Идентичность шаблона — русское имя, то самое, что форк запишет в
        # exercises.original_name (db.fork_exercise_from_template сверяет по
        # нему). Не для показа: показывается `name`. Клиент читает поле начиная
        # с iOS PR #715 (`ExerciseTemplateSummary.originalName: String?`) — по
        # нему узнаёт свою копию шаблона в каталоге. Сборки 51/52 его не знают
        # и просто не читают.
        "original_name": template["name"],
        "group_id": template["primary_group_id"],
        # Первый кадр каталога для превью в строке подбора — то же поле, что
        # у своих упражнений в GET /exercises (api_v1_common.exercise_json).
        # Без него приложение рисовало у всех 📋-строк плитку группы, хотя
        # кадры у шаблона есть — их видно в превью (`media`) и у форка.
        "thumb": exercise_media.thumb_url_for(template),
        # Место в своей группе по популярности (0 — самый ходовой, см.
        # seed_data.catalog_popularity). «Все» приложение склеивает из групп
        # и сортирует по этому полю: сначала главное из каждой группы, а не
        # вся «Спина» подряд, потом вся «Грудь».
        "popularity": seed_data.catalog_popularity(template["name"]),
        # "weight_reps" или "cardio" — как `measure` у своего упражнения.
        "measure": seed_data.measure_of(template),
    }


def _template_detail_json(template, lang: str) -> dict[str, Any]:
    data = _template_list_json(template, lang)
    data["description"] = exercise_descriptions.effective_description(template, lang)
    # «Частые ошибки» техники — строки блока `.mistakes` сайта; null — у шаблона их нет.
    data["mistakes"] = exercise_descriptions.mistakes_for(template, lang)
    data["media"] = _media_json(template)
    return data


# ---------- поиск и просмотр каталога ----------

async def list_exercise_templates(request: Request) -> JSONResponse:
    """Ровно два режима поиска, как у бота: текстом (клавиатура «🔎 Поиск» в
    подборе упражнения) или по группе мышц (`db.list_templates_in_group`,
    просмотр каталога группы при создании нового упражнения). Один из двух
    параметров обязателен — без них отдавать «весь каталог» так же не
    задумано здесь, как и в db.search_exercise_templates при пустом query.

    Текст, не нашедший ничего ни в каталоге, ни у своих, отдаёт похожие с
    опечаткой (db.similar_exercise_matches) с полем `similar: true`."""
    user_id = await _authed_user_id(request)
    lang = await _user_lang(user_id)
    query = request.query_params.get("query")
    group_id_param = request.query_params.get("group_id")
    with i18n.use_lang(lang):
        if query:
            # Потолок 200 — тот же, что у пикера бота (handlers/workout.py,
            # поиск шаблонов под «🔎 Поиск»): приложение показывает весь
            # список совпадений, а не первые полсотни.
            limit = _query_int(request, "limit", 8, minimum=1, maximum=200)
            templates = await db.search_exercise_templates(user_id, query, limit=limit)
            if not templates and not await db.search_exercises(user_id, query, limit=1):
                # Пусто и у своих — похоже на опечатку: каталожная половина
                # похожих с `similar: true` (своя — в GET /exercises).
                _, similar = await db.similar_matches(user_id, query)
                payload = [{**_template_list_json(t, lang), "similar": True} for t in similar]
                return JSONResponse(payload)
        elif group_id_param:
            try:
                group_id = int(group_id_param)
            except ValueError as exc:
                raise ApiError(400, "bad_request", "group_id must be int") from exc
            templates = await db.list_templates_in_group(group_id)
        else:
            raise ApiError(400, "bad_request", "query or group_id is required")
        payload = [_template_list_json(t, lang) for t in templates]
    return JSONResponse(payload)


async def get_exercise_template(request: Request) -> JSONResponse:
    """Превью шаблона (фото/клип/техника) до форка — «📋 <имя>» тап в боте,
    который открывает карточку с кнопкой «➕ Добавить», ничего ещё не заводя."""
    user_id = await _authed_user_id(request)
    template_id = int(request.path_params["template_id"])
    template = await _owned_template(template_id)
    lang = await _user_lang(user_id)
    with i18n.use_lang(lang):
        data = _template_detail_json(template, lang)
        data["alternatives"] = await exercise_alternatives.for_exercise(user_id, template, lang)
        return JSONResponse(data)


async def get_exercise_alternatives(request: Request) -> JSONResponse:
    """«Альтернативные упражнения» в карточке упражнения приложения
    (`exercise_alternatives.for_exercise`).
    `exercise_id` в строке — уже своя копия (открывать её карточку), `null` —
    ещё не заведено, открывать превью шаблона `template_id` с «Добавить».
    Своё упражнение не из каталога получает пустой список, а не ошибку:
    блок в карточке просто не рисуется."""
    user_id = await _authed_user_id(request)
    exercise_id = int(request.path_params["exercise_id"])
    exercise = await db.get_exercise(exercise_id)
    if exercise is None or exercise["user_id"] != user_id:
        raise ApiError(404, "not_found", "exercise not found")
    lang = await _user_lang(user_id)
    with i18n.use_lang(lang):
        return JSONResponse(await exercise_alternatives.for_exercise(user_id, exercise, lang))


async def get_exercise_catalog_duplicates(request: Request) -> JSONResponse:
    """«Похоже, это дубль»: шаблоны каталога, которыми, вероятно, и является
    это своё упражнение (`exercise_duplicates.candidates_json`) — не больше
    трёх, вероятные первыми, `confidence` — sure|maybe. Приложение показывает
    их наверху листа «Объединить» и подсказкой на карточке (только sure);
    выбор — POST /exercise-templates/{id}/add и POST /exercises/merge.

    Копия каталога — пустой список. Шаблон, чья копия у атлета уже есть, —
    под именем этой копии (`add` вернёт её же, объединение — в неё).
    Платный шаг внутри (модель, когда резолвер не уверен) отказов не
    показывает: квота, деньги, сбой или нет согласия на AI — те же
    подсказки резолвера."""
    user_id = await _authed_user_id(request)
    exercise_id = int(request.path_params["exercise_id"])
    exercise = await db.get_exercise(exercise_id)
    if exercise is None or exercise["user_id"] != user_id:
        raise ApiError(404, "not_found", "exercise not found")
    user = await db.get_user(user_id)
    lang = user["lang"] if user is not None and user["lang"] else i18n.DEFAULT_LANG
    # Модель — фоновый шаг, которого человек не заказывал: без согласия на
    # передачу данных AI её не зовём, молча (common.ai_consent_given).
    use_model = common.ai_consent_given(request, user)
    with i18n.use_lang(lang):
        candidates = await exercise_duplicates.candidates_json(user_id, exercise, lang, use_model=use_model)
    return JSONResponse({"candidates": candidates})


async def ask_about_query(request: Request) -> JSONResponse:
    """«Спросить тренера, что это» (search_ask.py): `POST
    /exercise-templates/ask` `{"query": "…"}` — запрос поиска, которого нет в
    каталоге, → `{text, template, cached, available}`. `template` — шаблон
    каталога в той же форме, что строка `GET /exercise-templates` (тап «Записать
    сюда» — `POST /exercise-templates/{id}/add`), или null — «такого нет».

    Человек сам нажал кнопку — без согласия на AI 403, как у вопроса тренеру.
    Ответ из общего кэша не тратит квоту и не зовёт модель. Квота, деньги,
    сбой — 200 с `available: false` и текстом «не подскажу»: кнопка гаснет,
    похожие и «Создать своё» остаются."""
    user_id = await common.authed_user_id(request)
    await api_v1_ai._require_ai_consent(request, user_id)
    body = await common.json_body(request)
    query = body.get("query")
    if not isinstance(query, str) or not query.strip() or len(query) > search_ask.MAX_QUERY_CHARS:
        raise ApiError(400, "bad_request", "query is required", key="search.ask.bad_query")
    lang = await _user_lang(user_id)
    with i18n.use_lang(lang):
        try:
            answer = await search_ask.ask(user_id, query, lang)
        except ValueError as exc:
            raise ApiError(400, "bad_request", "query is required", key="search.ask.bad_query") from exc
        except search_ask.Unavailable:
            return JSONResponse(
                {"text": i18n.t("search.ask.unavailable"), "template": None, "cached": False, "available": False},
            )
        payload = search_ask.answer_json(answer, lang, lambda t: _template_list_json(t, lang))
    return JSONResponse({**payload, "available": True})


# ---------- форк в свою копию ----------

async def add_exercise_template(request: Request) -> JSONResponse:
    """«➕ Добавить» (tpladd) — db.fork_exercise_from_template одна на все
    входы (эта ручка, каталог группы, подбор в день программы, резолв при
    импорте CSV): своя копия под локализованным именем, но с идентичностью
    (`original_name`) и параметрами оригинала. Повторный вызов на уже
    форкнутый (и не заархивированный) шаблон возвращает ту же самую копию —
    как и в боте, это не ошибка."""
    user_id = await _authed_user_id(request)
    template_id = int(request.path_params["template_id"])
    await _owned_template(template_id)
    exercise_id = await db.fork_exercise_from_template(user_id, template_id)
    row = await db.get_exercise(exercise_id)
    return JSONResponse(common.exercise_json(row), status_code=201)


routes = [
    Route("/exercise-templates", list_exercise_templates, methods=["GET"]),
    Route("/exercise-templates/ask", ask_about_query, methods=["POST"]),
    Route("/exercise-templates/{template_id:int}", get_exercise_template, methods=["GET"]),
    Route("/exercise-templates/{template_id:int}/add", add_exercise_template, methods=["POST"]),
    Route("/exercises/{exercise_id:int}/alternatives", get_exercise_alternatives, methods=["GET"]),
    Route(
        "/exercises/{exercise_id:int}/catalog-duplicates", get_exercise_catalog_duplicates, methods=["GET"],
    ),
]
