"""REST `/v1` для AI-тренера (в боте — handlers/ai_trainer.py).

Что выставлено наружу:

- `GET /ai/limits` — дневная квота вопросов текущего пользователя и можно ли
  прямо сейчас задать вопрос (см. `_limits_json`). Чистые данные из
  ai_limits/db, ни одного обращения к модели.
- `POST /ai/ask` — один вопрос → текст ответа плюс всё, чем в боте под ним
  становится клавиатура (см. `_turn_response`): предложенный черновик
  программы (`program`), опросник перед сборкой (`questions`), кнопки отката
  того, что тренер записал этим ходом (`actions`, см. `POST /ai/undo`), и
  упомянутые в ответе свои упражнения/программы (`mentions`). Плюс память: перед вызовом
  модели читаем последний сохранённый wire-снимок разговора
  (`db.get_ai_conversation_wire_history`) и передаём его в `ask(..., history=...)`,
  а после успешного ответа сохраняем новый снимок (`db.add_ai_conversation_turn`,
  колбэк `on_wire`). Ядро — тот же `ai_trainer.ask(user_id, question, history, ...)`,
  что вызывает бот (handlers/ai_trainer.py, `_handle_question`): он и так
  принимает голые `user_id`/`question`/`history` без объекта телеграм-сообщения
  — aiogram в ai_trainer.py не импортируется вовсе, — так что рефакторинг
  самого ai_trainer.py не понадобился. Необязательный `image_data_url` в теле
  (или `image_data_urls` — до MAX_PHOTOS_PER_QUESTION фото к одному вопросу) —
  тот же приём, что фото-вопрос в боте (`ai_photo_question`): `question` можно
  не присылать вовсе (как пустую подпись к фото), тогда уходит тот же
  дефолтный вопрос, что и в боте (`ai.screen.default_photo_question`).
- `POST /ai/voice` — голос → расшифрованный текст вопроса, без ответа модели
  (см. докстринг `transcribe_voice`). Транскрипция и лимиты — `api_v1_voice`,
  общий модуль с `POST /workouts/{id}/sets/voice`.
- `POST /ai/video` — ролик подхода → разбор техники (Qwen3-VL,
  `video_analysis.analyze`) и сразу ответ тренера по нему, одним вызовом (см.
  докстринг `ask_video`, чем это отличается от двух платных шагов в боте).
  Упражнение — своим `exercise_id` (владение проверяется, как и везде в
  `/v1`) или угаданное из `caption` тем же `handlers.ai_trainer._exercise_from_caption`,
  что и у бота. Необязательный `pose_summary` — замеры позы, которые
  приложение сняло на телефоне (Apple Vision): повторы, углы, темп; уходят и
  в разбор видео, и тренеру (`video_analysis.pose_summary_block`).
- `POST /ai/program/save` — забрать предложенный черновик программы
  (`program.draft_id` из ответа `/ai/ask`) точно так же, как кнопка «Забрать»
  в боте: запись идёт через ai_program_actions.finalize_program_save — тот же
  код, тот же create_routine_from_program/прогрессии, что и у кнопки
  `ai:prog:save` (handlers/ai_trainer.ai_program_save). Необязательный
  `on_conflict` ("replace"/"copy") — HTTP-аналог экрана конфликта имени
  (`ai:prog:replace`/`ai:prog:copy` в боте, см. `_resolve_conflict`); «отклонить»
  — это просто не звать ручку повторно, отдельного маршрута под неё не завели.
- `POST /ai/undo` — «↩️ Отменить» то, что тренер сделал сам: вес, запись еды,
  созданное или переименованное упражнение, копию программы, правку профиля.
  В теле — `key` из `actions[]` ответа `/ai/ask` (или `/ai/pending`), сам
  откат применяет общий с ботом `ai_undo.apply`. Ручка появилась потому, что
  тренер про эту кнопку ПИШЕТ в тексте ответа («Если мимо — отменишь кнопкой
  ниже», `_UNDO_NOTE` в ai_trainer.py) независимо от того, кто спросил: в
  Telegram кнопка была, а в приложении обещание было пустым.
- `POST /ai/program/train` — «▶️ Начать тренировку» по несохранённому
  черновику из одного дня (`ai:prog:train` в боте, см. `train_from_draft`):
  тренировка стартует прямо из плана, без создания программы.
- `POST /ai/questions/answer` — ответить на текущий вопрос опросника
  (`questions.index` из ответа `/ai/ask`) — HTTP-аналог тапа по варианту
  (`ai:qa:`) или «⏭ Пропустить» (`ai:qskip`) в боте. Отдаёт следующий вопрос
  или, когда опросник закончился, реальный ответ модели с составом программы
  — как и `_finish_setup` в боте. С `"stream": true` последний ответ (ход
  модели) идёт тем же стримом, что у `/ai/ask`.
- `GET /ai/history` — история ТЕКУЩЕГО разговора для отрисовки чата: только
  видимая часть (роль, текст, время), без wire-формата с tool-calls — клиенту
  нечего с ними делать, а тащить внутренности модели в JSON лишним трафиком
  незачем. Сырой wire-формат остаётся только в БД, для самой модели.
- `DELETE /ai/history` — «начать новый разговор». Ходы больше не стираются:
  разговор уезжает в архив на чтение, а новый начинается пустым (см.
  db.start_new_ai_conversation).
- `GET /ai/conversations` и `GET /ai/conversations/{id}` — список прошлых
  разговоров (заголовок = первый вопрос, даты, число ходов) и один разговор
  целиком, той же формой, что `GET /ai/history`. Читать архив можно
  без смены текущего; продолжить — `POST /ai/conversations/{id}/activate`,
  `POST /ai/ask` всегда пишет в текущий. Архив
  живёт config.AI_CONVERSATION_RETENTION_DAYS (чистит ночной джоб
  admin_tasks._run_retention_cleanup), текущий разговор чистка не трогает.
- `POST /ai/conversations/coach-client` и `…/coach-client/exit` — тренер
  собирает программу своему атлету тем же чатом (coach_program_ai): отдельный
  разговор, в котором инструменты читают дневник атлета только на чтение,
  черновик несёт `for_client`, а `GET /ai/history` — `subject`. Свой разговор
  тренера на это время не архивируется и не переписывается — «Выйти»
  возвращает его с тем же префиксом в кэше модели.
- `GET /ai/pending` — незавершённое состояние разговора: черновик программы
  (`program`, тем же JSON, что и в ответе `/ai/ask` — с `draft_id`, чтобы
  «Забрать себе» было чем вызвать), текущий неотвеченный вопрос опросника
  (`questions`, тем же JSON, что и там же) и живые кнопки отката под
  последним ходом (`actions`, чтобы «Отменить» пережило уход с экрана), плюс
  `turn_in_flight` — ход тренера идёт прямо сейчас (опросник тогда не
  отдаётся: ответ на него уже в работе). Оба уже лежат в БД
  (`ai_program_drafts`/`ai_setup_states`) ради `/ai/program/save` и
  `/ai/questions/answer` — этой ручки не хватало только чтобы клиент мог их
  ПРОЧИТАТЬ, а не только записать ответ на них. Отдельная ручка, а не поле в
  `GET /ai/history`: у истории свой контракт («роль/текст/время» реплик, см.
  выше) и свои читатели (бесконечная лента чата) — вклинивать в неё разовое
  состояние «что сейчас висит под последней репликой» означало бы менять её
  форму всем, кому нужен только текст, ради потребности одного конкретного
  экрана. Упоминания (`mentions` из `/ai/ask`) сюда сознательно не попадают:
  это ссылки на слова уже видимого текста ответа, а не отдельное состояние
  сервера, и без текста, из которого их искать (find_in_text), взять их
  неоткуда — раз текст уже виден в истории, потерянные при уходе с экрана
  кликабельные ссылки на него не стоят отдельной ручки.
- `DELETE /ai/history` — «начать разговор заново». Без него испорченный
  контекст (модель зацепилась не за то в старом ходу) нечем починить.
- `GET /ai/thinking` — фразы для плейсхолдера «тренер думает», пока идёт
  `/ai/ask`: тот же пул, что крутится в боте, подобранный под тему вопроса
  (`running_texts.pool_for`), плюс период ротации. Классификация темы остаётся
  на сервере — клиенту незачем знать про стемы и темы (см. `get_thinking`).

Персистентная история — отдельная таблица `ai_conversation_turns` (см.
db.py), НЕ переиспользует `ai_chat_messages`: та — вечный лог для
инструмента модели `get_full_chat_history` (текст-в-текст, без tool-calls,
никогда не подрезается), а эта — рабочее окно контекста, которое подаётся
на вход следующего вопроса и поэтому должно быть маленьким и в
wire-формате (см. docstring таблицы в db.py и MAX_AI_CONVERSATION_TURNS).

Черновик программы и активный опросник — тем же приёмом персистентности:
`ai_program_drafts`/`ai_setup_states` в db.py, HTTP-аналог того, что бот
держит в aiogram FSM (`ai_program_draft`/`ai_setup`). Один черновик и один
опросник на пользователя одновременно — как в FSM, новый затирает старый.

**Два разговора одного человека.** Бот по-прежнему хранит свою историю в
aiogram FSM (`ai_history` в state) — это отдельное окно контекста, никак не
связанное с `ai_conversation_turns`. Если один и тот же человек одновременно
пишет тренеру в Telegram-боте и в iOS-приложении, у него буквально два
разных разговора с независимой памятью: сообщение, отправленное в боте, не
попадёт в историю, которую увидит приложение, и наоборот. Это осознанный
компромисс на сейчас (не в рамках этой задачи объединять их — то есть либо
переводить бота на ту же таблицу, либо синхронизировать оба хранилища), а
не забытый баг: пока экран тренера в приложении не выпущен, коллизии не
возникает, а когда выпустится — риск в том, что редкий пользователь двух
каналов сразу заметит нестыковку и удивится, почему тренер «не помнит», о
чём говорили в другом канале. По той же причине черновик программы/опросник,
собранные в боте, не видны из /ai/ask и наоборот — они лежат в разных
хранилищах ровно как история.

Чего в HTTP-варианте всё ещё НЕТ по сравнению с ботом, и почему:

- ~~Стриминга~~ — есть с `"stream": true` у /ai/ask (Server-Sent Events,
  см. `_stream_turn`): текст уезжает по мере генерации тем же `on_chunk`,
  которым бот правит своё сообщение. Без флага — прежний JSON целиком.
- **Предложенных действий** (`on_action` — удалить программу, объединить
  две, поделиться и т.п., см. ai_trainer.ActionCallback). Каждое такое
  действие в боте необратимо и подтверждается отдельным тапом с кнопкой,
  зашитой в конкретное сообщение Telegram; довести его до HTTP-протокола
  (подтверждение конкретного предложенного действия, а не первого попавшегося)
  — отдельная работа, не входившая в эту.

Лимиты — ровно та же точка входа, что у бота (`ai_limits.check`), и тот же
порядок: проверка ДО вызова модели, инкремент счётчика ПОСЛЕ успешного
ответа (см. `_run_turn` — тот же приём, что в handlers/ai_trainer.py:
сорвавшийся у провайдера запрос не должен стоить
человеку вопроса).

**Двойной платёж от параллельных запросов.** Этот порядок (проверка лимита
ДО ответа модели, счётчик ПОСЛЕ) сам по себе не защищает от гонки: два
одновременных `POST /ai/ask` (двойной тап на клиенте, ретрай при плохой
сети) оба читают ЕЩЁ не увеличенный счётчик, оба проходят `ai_limits.check`
и оба уходят в модель — двойной платёж, а дневная квота вопросов может быть
превышена на число проскочивших так запросов. Ровно этот инцидент уже был у
бота (см. `handlers/ai_trainer._try_claim_busy`), и защита от него — тот же
приём: неблокирующий busy-замок на пользователя (`_busy` в этом модуле,
общий примитив в busy_lock.py), застолбленный ДО обращения к модели и снятый
в `finally` при любом исходе. Второй параллельный запрос получает не 5xx и
не тихий сбой, а тот же самый отказ, что видит атлет в боте при двойном тапе
(`ai.screen.busy`, здесь — 429 `busy`).
"""

from __future__ import annotations

import asyncio
import datetime as dt
import functools
import json
import logging
import os
import secrets
from typing import Any, Optional

from starlette.requests import Request
from starlette.responses import FileResponse, StreamingResponse
from starlette.routing import Route

import activity_log
import ai_chat_log
import ai_limits
import ai_program_actions
import ai_setup_flow
import ai_trainer
import ai_undo
import api_v1_common as common
import api_v1_voice
import busy_lock
import chat_attachments
import coach_program_ai
import config
import db
import exercise_mentions
import formatting
import i18n
import program_mentions
import progress_card
import running_texts
import shutdown_drain
import timeutil
import video_analysis
from api_v1_common import JSONResponse
from handlers import ai_trainer as ai_trainer_handlers
from handlers.ai_trainer import MAX_IMAGE_BYTES, MAX_PHOTOS_PER_QUESTION

logger = logging.getLogger(__name__)

ApiError = common.ApiError


def _drain_aware(handler: Any) -> Any:
    """Ручка, которая зовёт модель: на остановке процесса (деплой) новый ход не
    начинаем — честный 503 с `Retry-After` на языке атлета, — а идущий
    считаем, чтобы остановка его дождалась (shutdown_drain.py).

    Вход проверяем и на 503: `authed_user_id` выставляет язык из users.lang, и
    атлет видит текст на своём языке, а не по Accept-Language. База на
    дренаже ещё открыта."""

    @functools.wraps(handler)
    async def wrapper(request: Request) -> Any:
        if shutdown_drain.is_draining():
            await common.authed_user_id(request)
            raise ApiError(
                503, "shutting_down", "server is restarting, retry later",
                key="api.error.shutting_down",
                headers={"Retry-After": str(shutdown_drain.RETRY_AFTER_SECONDS)},
            )
        async with shutdown_drain.track("v1"):
            return await handler(request)

    return wrapper

# Тот же замок, что у бота — один платный AI-шаг на пользователя в этом
# модуле одновременно (см. busy_lock.py и handlers/ai_trainer._busy, у
# которого тот же набор один на весь чат тренера — текст, фото, голос,
# выбор упражнения для видео). Раньше HTTP-слой был единственным местом, где
# `ai_limits.check` читал счётчик, ещё не знающий о текущем запросе, а
# инкремент (`db.try_increment_ai_question_count`/`db.increment_ai_video_count`)
# шёл ПОСЛЕ ответа модели: N параллельных `POST /ai/ask`/`/ai/video`/
# `/ai/questions/answer` (двойной тап, ретрай клиента — без всякого злого
# умысла) означали N настоящих платежей, и дневной лимит их не останавливал,
# ровно как в инциденте у бота.
#
# Один набор на все три маршрута (не отдельный на `/ai/video`) — по той же
# причине, что и у бота: `/ai/video` заканчивается ровно тем же ходом к
# модели, что и `/ai/ask` (см. `_run_turn`), только начинается с ещё одного
# платного шага (Qwen3-VL) перед ним, а `/ai/questions/answer` в своей
# последней реплике — это тот же `_run_turn` без разбора видео. Разводить их
# по разным замкам означало бы, что видео-разбор и текстовый вопрос одного и
# того же человека могут идти параллельно, хотя оба тратят один и тот же
# дневной счётчик вопросов.
#
# Своя, отдельная от бота копия набора (не `ai_trainer_handlers._busy`) — у
# HTTP и Telegram уже разные окна разговора и разные хранилища черновика/
# опросника (см. докстринг модуля выше, «Два разговора одного человека»):
# логично, что и in-flight-бронь у них раздельная, а не блокирует один канал
# из-за активности в другом.
_busy: set[int] = set()

async def _require_ai_consent(request: Request, user_id: int) -> None:
    """403 `ai_consent_required`, если человек не разрешил передавать данные
    стороннему AI (App Store 5.1.2(i), users.ai_consent_at).

    Зовут только ручки, которые реально отдают что-то модели: вопрос (текст и
    фото, OpenAI), ответ на опросник (последний ответ — ход OpenAI), голос
    (OpenAI, расшифровка) и видео (кадры в OpenAI или ролик в Novita, потом ответ OpenAI). «Забрать»/«Начать тренировку» по
    черновику, откат, история и лимиты ничего наружу не шлют — закрывать их
    незачем, а человек, отозвавший согласие, должен иметь возможность забрать
    уже предложенную программу.

    Правило — common.ai_consent_given (им же молча пропускаются фоновые
    вызовы модели: комментарий к тренировке, импорт). Проверка работает,
    только если клиент прислал `X-AI-Consent-Flow: 1` (то
    есть сам показывает лист) или включён config.AI_CONSENT_REQUIRED. Выпущенные
    сборки 1.0 (3)/(4) листа не знают, и 403 превратил бы им тренера в
    непонятную ошибку — см. комментарий у флага. Главная проверка — в
    приложении, до отправки; эта ловит расхождение (согласие отозвано, а экран
    ещё помнит старое) и сборку, в которой какую-то точку отправки забыли.
    Бот в Telegram сюда не ходит вовсе.
    """
    if common.ai_consent_given(request, await db.get_user(user_id)):
        return
    raise ApiError(403, "ai_consent_required", "consent to share data with the AI provider is required")


async def has_ai_consent(request: Request, user_id: int) -> bool:
    """Та же проверка, что у _require_ai_consent, но ответом, а не 403 — для
    ручек, у которых модель лишь необязательный шаг (импорт CSV, см.
    api_v1_import). Правило одно — common.ai_consent_given."""
    return common.ai_consent_given(request, await db.get_user(user_id))


# Вопрос через HTTP не режется телеграмным лимитом сообщения (4096 символов,
# см. handlers/ai_trainer.py DRAFT_TEXT_LIMIT) — клиент может прислать что
# угодно. Свой потолок нужен ради того же, ради чего он нужен боту: без него
# один вопрос на десятки тысяч символов стоит как полноценный разговор и в
# токенах, и в деньгах, а отвечать на него всё равно нечем осмысленным.
MAX_QUESTION_LENGTH = 4000

# Фото к вопросу тренеру: те же MIME, что реально бывают на телефоне (JPEG с
# камеры/из галереи, PNG со скриншота, WebP из некоторых галерей). Бот такого
# списка не заводит — Telegram сам ужимает photo в JPEG до того, как файл
# доедет до бота, — а HTTP-клиент шлёт то, что реально лежит на диске.
IMAGE_EXTENSION_BY_MIME = {
    "image/jpeg": "jpg",
    "image/jpg": "jpg",
    "image/png": "png",
    "image/webp": "webp",
}

# Видео разбора техники: то же самое, что реально пишут телефоны — MP4
# (Android, и то, что после экспорта пишет iOS) и QuickTime/.mov (сырой формат
# камеры iPhone, если приложение не перекодирует перед отправкой).
VIDEO_EXTENSION_BY_MIME = {
    "video/mp4": "mp4",
    "video/quicktime": "mov",
    "video/webm": "webm",
}

# Content-Type для вложений истории чата (chat_attachments.py) по
# расширению файла на диске — свой маленький словарь, а не общесистемный
# mimetypes.guess_type, ровно как у api_v1_media._CONTENT_TYPES: набор
# расширений тут фиксирован (IMAGE_EXTENSION_BY_MIME + FRAME_EXTENSION).
_IMAGE_CONTENT_TYPES = {
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".webp": "image/webp",
}


async def _limits_json(user_id: int) -> dict[str, Any]:
    """Квота вопросов + можно ли прямо сейчас спросить.

    `ai_limits.check` — та же функция, что стоит перед вызовом модели в
    /ai/ask и в боте: если она вернула Block, вопрос сейчас будет отклонён
    (в HTTP — 429, см. `ask_question`), причём даже для «своих» аккаунтов в
    режиме предупреждений (`config.limit_preview_ids`) — у API нет экрана,
    куда показать предупреждение и всё равно пропустить шаг, поэтому здесь
    любой Block значит «заблокировано», без preview-исключения.
    """
    used = await db.get_ai_question_count_today(user_id)
    # Свои аккаунты и аккаунт прогонов квоты не держат — и счётчика не видят.
    limit = 0 if await ai_limits.quota_exempt(user_id) else config.AI_QUESTION_DAILY_LIMIT
    remaining = max(0, limit - used) if limit > 0 else None
    block = await ai_limits.check(user_id, ai_limits.KIND_QUESTION)
    # Когда упрёмся в отказ — говорим про тот вид, что отказал (деньги идут по UTC,
    # вопросы по суткам атлета); иначе — про окно вопросов.
    reset = await ai_limits.resets_at(user_id, block.kind if block is not None else ai_limits.KIND_QUESTION)
    video_used = await db.get_ai_video_count_today(user_id)
    video_limit = 0 if await ai_limits.quota_exempt(user_id) else config.AI_VIDEO_DAILY_LIMIT
    # Сутки квоты — календарные у самого атлета (db._quota_day), поэтому и
    # сброс — его ближайшая полночь, пересчитанная в UTC.
    offset = await db.user_tz_offset(user_id)
    local_now = dt.datetime.now(dt.timezone.utc).replace(tzinfo=None) + dt.timedelta(hours=offset)
    next_midnight = dt.datetime.combine(local_now.date() + dt.timedelta(days=1), dt.time())
    resets_at = (next_midnight - dt.timedelta(hours=offset)).replace(tzinfo=dt.timezone.utc)
    return {
        "video": {
            "used": video_used,
            # Как у question: лимит <= 0 значит «лимита нет» (null).
            "limit": video_limit if video_limit > 0 else None,
            "remaining": max(0, video_limit - video_used) if video_limit > 0 else None,
            "resets_at": resets_at.isoformat().replace("+00:00", "Z"),
        },
        "question": {
            "used": used,
            # 0 или отрицательное значение лимита в конфиге значит «лимита
            # нет» (см. ai_limits._exhausted) — тем же значением отдаём и
            # клиенту, а не выдумываем отдельный признак unlimited.
            "limit": limit if limit > 0 else None,
            "remaining": remaining,
        },
        "blocked": block is not None,
        "block_reason": block.kind if block is not None else None,
        # ISO8601 UTC с «Z»: когда обнулится окно, которое сейчас держит (или
        # будет держать) вопросы. Клиент показывает его в поясе телефона.
        "resets_at": reset.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "configured": ai_trainer.is_configured(),
    }


async def get_limits(request: Request) -> JSONResponse:
    user_id = await common.authed_user_id(request)
    return JSONResponse(await _limits_json(user_id))


# ---------- модель тренера: выбора больше нет ----------


async def set_ai_model(request: Request) -> JSONResponse:
    """PATCH /v1/ai/model — снято: модель тренера одна на всех (Luna).

    Сборки, где строка «Модель тренера» ещё есть, её не покажут — /me больше
    не отдаёт ai_model_options. Если старая сборка всё-таки пришлёт PATCH,
    она получает 410 с человеческим текстом, а не 404, и в базу ничего не
    пишется (колонка users.ai_model осталась, её никто не читает)."""
    await common.authed_user_id(request)
    raise ApiError(410, "ai_model_gone", "the coach model switch was removed")


# ---------- режим «программа атлету» (coach_program_ai) ----------


async def _chat_subject(user_id: int) -> Optional[coach_program_ai.ClientChat]:
    """Чей дневник читает текущий разговор: None — свой, иначе атлет, которому
    тренер собирает программу. Связка и согласие атлета проверяются на каждом
    ходе заново, до любого чтения: атлет мог закрыть доступ посреди разговора."""
    row = await db.get_coach_client_chat(user_id)
    if row is None:
        return None
    try:
        return await coach_program_ai.open_chat(user_id, row["client_id"])
    except coach_program_ai.ModeError as exc:
        raise _mode_error(exc) from exc


def _mode_error(exc: coach_program_ai.ModeError) -> ApiError:
    if exc.code == "not_linked":
        return ApiError(404, "not_linked", "no such client for this coach")
    return ApiError(409, "client_no_ai_consent", "client has not allowed ai")


def _client_mode_refusal() -> ApiError:
    """Фото, видео и «Начать тренировку» по черновику — не про программу атлету:
    фото и кадры легли бы в чат тренера, а тренировка — в его же дневник."""
    return ApiError(409, "coach_client_mode", "not available while building a program for a client")


async def _subject_json(user_id: int) -> Optional[dict[str, Any]]:
    """`subject` в `GET /ai/history`: кому сейчас собирается программа, или
    null. По нему приложение рисует плашку «Составляем программу для …» с
    выходом в свой чат."""
    row = await db.get_coach_client_chat(user_id)
    if row is None:
        return None
    link = await db.get_coach_link(user_id, row["client_id"])
    if link is None:
        return None
    return {"client_id": row["client_id"], "name": link["client_name"]}


# ---------- один ход к модели: /ai/ask и финал /ai/questions/answer ----------


async def _run_turn(
    user_id: int,
    question: str,
    history: list,
    *,
    image_data_url: Optional[str | list[str]] = None,
    video_context: Optional[str] = None,
    saved_image_path: Optional[str | list[str]] = None,
    image_refs: Optional[list[dict[str, Any]]] = None,
    shown_question: Optional[str] = None,
    on_chunk: Optional[Any] = None,
    on_status: Optional[Any] = None,
    subject: Optional[coach_program_ai.ClientChat] = None,
) -> dict[str, Any]:
    """Один вызов ai_trainer.ask() с полным набором колбэков — общее ядро для
    /ai/ask, /ai/video и для «опросник закончился, идём собирать программу»
    (/ai/questions/answer). Ровно та же точка входа и та же квота, что у
    _handle_question в боте, разница только в экране, которого тут нет.

    image_data_url/video_context — опциональные вложения текущего хода (фото
    к вопросу или наблюдения по видео, см. ai_trainer.ask). Передаются в
    ask() только когда заданы, а не всегда голым None: test_api_v1_ai.py
    проверяет ТОЧНЫЙ набор колбэков в kwargs у обычного текстового вопроса, и
    лишний ключ там — уже другой контракт.

    saved_image_path — имя файла в config.AI_CHAT_MEDIA_DIR (см.
    chat_attachments.py), которое уходит в db.add_ai_conversation_turn вместе
    с этим ходом, чтобы GET /ai/history мог отдать картинку. Не то же самое,
    что image_data_url: этот параметр только записывается в историю, самой
    модели ничего из него не уходит (для этого image_data_url).
    image_refs — ссылки на те же файлы для wire-истории
    (`{"chat": имя, "mime": …}`, ai_trainer.PHOTO_REFS_KEY): по ним тренер
    видит фото и на следующих вопросах; base64 в wire_json не ложится.

    shown_question — то, что человек видит своей репликой в истории (и в
    заголовке архивного разговора, он берётся из первой реплики), когда это
    не тот же текст, что ушёл модели. Модель получает `question`, в wire-
    снимке тоже он — там контекст модели, а не экран. None — видимая реплика
    и есть вопрос, как раньше.

    Проверка лимита — здесь, а не в вызывающих: это ЕДИНСТВЕННОЕ место, где
    HTTP-слой реально идёт к модели, и `ai_limits.check` обязан стоять перед
    каждым из них, включая ход, которым заканчивается опросник (в боте это
    тоже так — `_handle_question` проверяет лимит на каждый свой вызов, а не
    только на первый вопрос пользователя).
    """
    block = await ai_limits.check(user_id, ai_limits.KIND_QUESTION)
    if block is not None:
        raise ApiError(429, "question_limit_exceeded", "daily question limit reached", human=block.user_text)

    draft_cell: dict[str, Any] = {}
    actions: list[dict[str, Any]] = []
    questions_cell: list[dict[str, Any]] = []
    wire_cell: dict[str, list] = {}

    async def collect_program(draft: dict) -> None:
        draft_cell.clear()
        draft_cell.update(draft)

    async def collect_action(action: dict) -> None:
        if action not in actions:
            actions.append(action)

    async def collect_questions(questions: list) -> None:
        # Ядро опросника — сразу, в том же списке: ответ инструмента модели
        # (ai_trainer.sync_setup_payload) перечисляет ровно заданное, а
        # _next_setup_step зовёт то же ещё раз без изменений.
        previous = await db.get_ai_setup_state(user_id) or {}
        questions[:] = (await ai_setup_flow.questions_with_core(
            user_id, questions, previous, for_client=subject is not None,
        ))[0]
        questions_cell.clear()
        questions_cell.extend(questions)

    async def collect_wire(messages: list) -> None:
        wire_cell["messages"] = messages

    ask_kwargs: dict[str, Any] = {}
    if image_data_url is not None:
        ask_kwargs["image_data_url"] = image_data_url
    if image_refs:
        ask_kwargs["image_refs"] = image_refs
    if video_context is not None:
        ask_kwargs["video_context"] = video_context
    # Стрим (`"stream": true` у /ai/ask) — тот же ход, только текст отдаётся
    # наружу по мере генерации, как боту (`_completion_round` с on_chunk).
    if on_chunk is not None:
        ask_kwargs["on_chunk"] = on_chunk
    # Строка «что тренер сейчас делает» (ai.tool_status.*, та же, что бот
    # пишет в сообщение-заглушку) — только стриму: обычному ответу её некуда
    # отдать. Набор инструментов и запрос к модели от неё не меняются.
    if on_status is not None:
        ask_kwargs["on_status"] = on_status
    # Программа атлету — инструменты читают его дневник (coach_program_ai).
    if subject is not None:
        ask_kwargs["subject"] = subject

    # Язык хода — из users.lang, а не из ContextVar по умолчанию: у HTTP-запроса
    # нет middleware бота, и без use_lang ai_trainer._with_language_tail дописал
    # бы в системный промпт «Отвечай ТОЛЬКО по-русски» атлету с английским
    # телефоном, а подписи кнопок отката (ai_undo, i18n.t внутри инструментов)
    # ушли бы по-русски. wait_for заводит задачу уже внутри with, а задача
    # копирует контекст в момент создания — язык доезжает до всех инструментов.
    user = await db.get_user(user_id)
    lang = user["lang"] if user is not None else i18n.DEFAULT_LANG
    # Начало хода для журнала /aichats (ai_chat_log): модель и цена — из
    # cost_events с этой метки.
    turn_started_at = db.now_iso()
    app_token = ai_trainer.APP_CLIENT.set(True)
    try:
        with i18n.use_lang(lang):
            answer = await asyncio.wait_for(
                ai_trainer.ask(
                    user_id, question, history=history,
                    on_program=collect_program, on_action=collect_action,
                    on_questions=collect_questions, on_wire=collect_wire,
                    **ask_kwargs,
                ),
                timeout=config.AI_TOTAL_ANSWER_SECONDS,
            )
    except asyncio.TimeoutError as exc:
        raise ApiError(504, "timeout", "ai trainer did not answer in time") from exc
    except Exception as exc:
        raise ApiError(502, "answer_failed", "ai trainer failed to answer") from exc
    finally:
        ai_trainer.APP_CLIENT.reset(app_token)

    # Квота тратится за состоявшийся ответ, как и в боте (db.try_increment_ai_question_count
    # уже сам не даёт перескочить лимит атомарным UPDATE ... WHERE count < limit)
    # — сбой провайдера выше уже вернул бы 502/504 и до сюда не дошёл.
    await db.try_increment_ai_question_count(
        user_id, config.AI_QUESTION_DAILY_LIMIT,
        # Вид для события `ai_question`. Голос приложение расшифровывает
        # отдельной ручкой (/v1/voice) и шлёт сюда уже текст — он «text».
        kind="video" if video_context is not None else "photo" if image_data_url is not None else "text",
    )

    visible_question = shown_question or question
    wire_messages = wire_cell.get("messages")
    if wire_messages is not None:
        turn_id = await db.add_ai_conversation_turn(
            user_id, visible_question, answer, wire_messages, image_path=saved_image_path
        )
    else:
        # on_wire не сработал (не должно случаться — ask() зовёт его перед
        # каждым успешным возвратом текста, см. ai_trainer.py), но история
        # разговора дороже промаха кэша: сохраняем то, что можем собрать сами,
        # без tool-calls прошлого хода.
        logger.warning("AI trainer: on_wire didn't fire for user %s, falling back to a plain pair", user_id)
        fallback_wire = history + [
            {"role": "user", "content": question},
            {"role": "assistant", "content": answer},
        ]
        turn_id = await db.add_ai_conversation_turn(
            user_id, visible_question, answer, fallback_wire, image_path=saved_image_path
        )

    # Читаемый журнал ходов для проверки качества (/aichats) — тот же, куда
    # пишет бот. «Программа атлету» — про чужой дневник, туда не пишется (см.
    # ai_chat_log).
    if subject is None:
        await ai_chat_log.record_turn(
            user_id, source=ai_chat_log.SOURCE_APP, question=visible_question,
            answer=answer, wire=wire_messages, started_at=turn_started_at,
        )
        # Ответ — в ленту /activity и в лог процесса рядом с «спросил
        # тренера», как у бота. Раньше из приложения в логе был только вопрос.
        await activity_log.record_ai_reply(user_id, answer, source=activity_log.SOURCE_IOS)

    return {
        "answer": answer,
        "draft": dict(draft_cell) if draft_cell else None,
        "questions": questions_cell,
        "actions": await _store_undo_actions(user_id, turn_id, actions),
    }


async def _store_undo_actions(
    user_id: int, turn_id: int, actions: list[dict[str, Any]]
) -> list[dict[str, str]]:
    """Сохранить откаты этого хода и вернуть то, что уедет клиенту кнопками.

    Инструменты тренера, которые пишут в базу, отдают описание отката вместе с
    подписью кнопки (см. ai_undo.py), и модель в тексте ответа на эту кнопку
    прямо ссылается («Если мимо — отменишь кнопкой ниже»). До этой ручки
    `collect_action` их собирал и выбрасывал: в Telegram кнопка была, в
    приложении текст про неё был, а кнопки не было.

    Берём только откаты (`undo`). Остальные действия тренера — письмо
    разработчику (`feedback`) и предложение архивировать пачку упражнений
    (`archive_ids`) — это не откат уже сделанного, а предложение сделать
    что-то новое, и каждому нужна своя ручка со своим подтверждением; пока их
    нет, молча пропускаем, а не отдаём кнопку, которую нечем нажать.

    Несколько откатов за ход складываются в один, ровно как в боте
    (`_fold_undo_actions`): просьба «удали всё из дневника еды» — это два
    десятка вызовов с двумя десятками откатов, и двадцать кнопок под одним
    ответом никому не помогают. Порядок применения — обратный, им занимается
    `ai_undo.apply` для `kind="batch"`.
    """
    undos = [a for a in actions if a.get("undo") is not None]
    items: list[tuple[str, dict[str, Any]]] = []
    if len(undos) > 1:
        user = await db.get_user(user_id)
        with i18n.use_lang(user["lang"] if user is not None else "ru"):
            label = i18n.t("ai.screen.actions_folded_label", n=len(undos))
        items = [(label, {"kind": "batch", "items": [a["undo"] for a in undos]})]
    elif undos:
        items = [(undos[0]["label"], undos[0]["undo"])]
    items += _proposals_as_actions(actions)
    if not items:
        return []
    return await db.add_ai_undo_actions(user_id, turn_id, items)


def _proposals_as_actions(actions: list[dict[str, Any]]) -> list[tuple[str, dict[str, Any]]]:
    """Предложения тренера, которые приложение умеет выполнить той же кнопкой
    под ответом, что и откат (`POST /ai/undo`, ai_undo.apply).

    Раньше они молча выбрасывались, а тренер писал «нажми кнопку ниже» —
    кнопки в приложении не было (владелец: «а где блять кнопка», 34
    упражнения в архив). Архив — обратим (⚙️ Упражнения → 🗄 Архив), письмо
    разработчику уходит тапом, как в боте. Удаление, объединение и «поделиться»
    сюда не попадают: им нужен экран с «точно?» или системный лист, и в
    приложении тренер их кнопкой не предлагает (ai_trainer.APP_CLIENT)."""
    out: list[tuple[str, dict[str, Any]]] = []
    for action in actions:
        callback = str(action.get("callback") or "")
        if action.get("archive_ids"):
            out.append((action["label"], {"kind": "archive_exercises", "ids": list(action["archive_ids"])}))
        elif callback.startswith("ai:exarchask:"):
            out.append((action["label"], {"kind": "archive_exercises", "ids": [int(callback.rsplit(":", 1)[1])]}))
        elif action.get("feedback"):
            out.append((action["label"], {"kind": "feedback", **action["feedback"]}))
    return out


def _program_json(
    draft_id: str, draft: dict[str, Any], weekly_sets: list[dict[str, Any]]
) -> dict[str, Any]:
    """То, что в боте становится кнопками «Забрать: <имя>» + превью с составом
    (см. keyboards.ai_trainer_keyboard/ai_program_preview_keyboard).

    `weekly_sets` — ai_trainer.program_weekly_sets, та же строка объёма, что
    бот пишет под превью: [{"group": локализованное имя, "sets": int}], по
    убыванию, без нулей."""
    return {
        "draft_id": draft_id,
        "name": draft["name"],
        "description": draft.get("description") or None,
        "deload_every_weeks": draft.get("deload_every_weeks"),
        # Готовая подпись кнопки — локализованная, отдаётся под i18n.use_lang
        # вызывающим (см. _turn_response): "Забрать: <имя>", а не голое имя —
        # иначе название программы читается как навигация, а не предложение.
        "label": i18n.t("btn.claim_program", program_name=draft["name"]),
        "replacing": bool(draft.get("replaces")),
        # Один день — тренировка, а не программа: по ней можно пойти прямо
        # сейчас, ничего себе не заводя (см. keyboards.ai_program_preview_keyboard).
        # Кроме программы атлету: тренировка встала бы в дневник тренера.
        "can_train_now": len(draft["days"]) == 1 and not draft.get("for_client"),
        # Кому тренер собирал программу ({"client_id", "name"}) — после
        # «Забрать» карточка предлагает сразу назначить её этому атлету.
        "for_client": draft.get("for_client"),
        "days": [
            {
                "name": day["name"],
                "items": [
                    {
                        "name": item["name"],
                        "sets": item.get("sets"),
                        "reps_min": item.get("reps_min"),
                        "reps_max": item.get("reps_max"),
                        "target": item.get("target"),
                        "progression": item.get("progression"),
                    }
                    for item in day["items"]
                ],
            }
            for day in draft["days"]
        ],
        "notes": draft.get("notes") or [],
        "weekly_sets": weekly_sets,
    }


def _question_json(state: dict[str, Any]) -> dict[str, Any]:
    """Текущий вопрос опросника — то же, что бот показывает отдельным
    сообщением с клавиатурой ai_setup_question_keyboard."""
    idx = int(state.get("idx") or 0)
    questions = state.get("questions") or []
    question = questions[idx]
    return {
        "index": idx,
        "total": len(questions),
        "question": question["question"],
        "choices": question.get("choices") or [],
        # Подпись кнопки «⏭ Пропустить вопрос» — готовая и локализованная,
        # чтобы клиенту не пришлось заводить свой перевод под POST /ai/questions/answer.
        "skip_label": i18n.t("btn.skip_question"),
    }


async def _mentions_json(
    user_id: int, answer: str, exclude_program_name: Optional[str] = None
) -> dict[str, Any]:
    """Упомянутые в ответе свои упражнения и сохранённые программы — то, что в
    боте превращается в карточки-ссылки под ответом (см. handlers/ai_trainer.ai_keyboard,
    exercise_mentions.find_in_text, program_mentions.find_in_text). Логика
    поиска — та же самая, ничего не пересчитываем по-своему.
    """
    mentioned = await exercise_mentions.find_in_text(
        user_id, answer, limit=exercise_mentions.MAX_MENTIONS_TOTAL
    )
    programs = await program_mentions.find_in_text(user_id, answer)
    if exclude_program_name:
        # Та же программа не должна становиться и «Забрать: X», и обычной
        # ссылкой на уже существующую X одновременно (см. ai_keyboard).
        programs = [p for p in programs if p["display_name"] != exclude_program_name]
    return {
        "exercises": [
            {
                "id": ex["id"],
                "display_name": ex["display_name"],
                "is_template": bool(ex["is_template"]),
            }
            for ex in mentioned
        ],
        "programs": [
            {"kind": p["kind"], "id": p["id"], "name": p["display_name"]}
            for p in programs
        ],
    }


async def _next_setup_step(
    user_id: int, questions: list[dict[str, Any]], goal: str, previous: dict[str, Any],
    *, for_client: bool = False,
) -> tuple[str, Any]:
    """Что делать со свежесобранным опросником — то же решение, что
    handlers/ai_trainer._deliver_setup принимает для бота, вынесенное в
    ai_setup_flow.py: показать вопросы, доспросить цель первым вопросом или
    закрыть круг и уйти собирать программу на дефолтах.

    Возвращает ("drop", None) — опросника нет, состояние сброшено;
    ("force", (text, state)) — круги кончились, нужно сразу собрать программу
    текстом `text`; ("ask", state) — показать вопросы из state.
    """
    rounds = int(previous.get("rounds") or 0)
    if rounds > ai_setup_flow.SETUP_MAX_ROUNDS:
        # Уже был принудительный заход (см. ветку "force" ниже), и тренер
        # снова просит уточнений — тихо выбрасываем: ещё один круг ничего не
        # даст, а ответ у клиента на экране уже есть.
        return "drop", None
    if rounds >= ai_setup_flow.SETUP_MAX_ROUNDS:
        state = {
            "rounds": rounds + 1, "goal": previous.get("goal"),
            "goal_asked": bool(previous.get("goal_asked")), "questions": [], "answers": [], "idx": 0,
        }
        return "force", (ai_setup_flow.setup_enough_text(previous.get("goal")), state)
    resolved_questions, goal_asked = await ai_setup_flow.questions_with_core(
        user_id, questions, previous, for_client=for_client,
    )
    state = {
        "questions": resolved_questions, "answers": [], "idx": 0, "goal_asked": goal_asked,
        "goal": previous.get("goal") or goal, "rounds": rounds + 1,
        "vague_rounds": int(previous.get("vague_rounds") or 0),
    }
    return "ask", state


async def _turn_response(
    user_id: int, turn: dict[str, Any], goal: str,
    subject: Optional[coach_program_ai.ClientChat] = None,
    *, shown_goal: Optional[str] = None,
) -> dict[str, Any]:
    """Форма ответа /ai/ask и финала /ai/questions/answer: текст плюс всё, чем
    в боте под ним становится клавиатура. `goal` — исходная просьба
    пользователя (для опросника, см. ai_setup_flow.questions_with_core).
    `shown_goal` — она же, как её видит человек (`shown_question` из /ai/ask):
    в «Исходную задачу» опросника идёт она, а не служебный seed кнопки —
    иначе атлет, попросивший «Составь мне программу», получал в ответах
    модели чужой длинный текст-инструкцию, и не то, что просил.
    `subject` — программа атлету: опросник про атлета, без упоминаний (свои
    упражнения и программы тренера в ответе про атлета — не те ссылки)."""
    user = await db.get_user(user_id)
    lang = user["lang"] if user is not None else "ru"

    program_json: Optional[dict[str, Any]] = None
    questions_json: Optional[dict[str, Any]] = None

    with i18n.use_lang(lang):
        if turn["draft"]:
            # Программа и опросник за один ход взаимоисключающи (ровно как в
            # боте — см. handlers/ai_trainer._handle_question): если тренер уже
            # собрал план, спрашивать вводные поздно и незачем.
            await db.clear_ai_setup_state(user_id)
            draft_id = secrets.token_hex(4)
            # Повторная правка превью — replaces переезжает из прошлого черновика.
            # У программы атлету правки сохранённых нет вовсе.
            if not turn["draft"].get("for_client"):
                turn["draft"] = await ai_trainer.carry_over_replaces(
                    user_id, await db.get_ai_program_draft(user_id), turn["draft"]
                )
            turn["draft"]["created_at"] = db.now_iso()
            await db.set_ai_program_draft(user_id, draft_id, turn["draft"])
            program_json = _program_json(
                draft_id, turn["draft"],
                await ai_trainer.program_weekly_sets(user_id, turn["draft"]["days"]),
            )
        elif turn["questions"]:
            previous = await db.get_ai_setup_state(user_id) or {}
            kind, payload = await _next_setup_step(
                user_id, turn["questions"], shown_goal or goal, previous, for_client=subject is not None,
            )
            if kind == "drop":
                await db.clear_ai_setup_state(user_id)
            elif kind == "force":
                text, state = payload
                await db.set_ai_setup_state(user_id, state)
                forced_turn = await _run_turn(
                    user_id, text, await db.get_ai_conversation_wire_history(user_id), subject=subject,
                )
                return await _turn_response(user_id, forced_turn, goal=state.get("goal") or goal, subject=subject)
            else:
                state = payload
                await db.set_ai_setup_state(user_id, state)
                questions_json = _question_json(state)
        else:
            await db.clear_ai_setup_state(user_id)

        if subject is not None:
            mentions = {"exercises": [], "programs": []}
        else:
            mentions = await _mentions_json(
                user_id, turn["answer"],
                exclude_program_name=program_json["name"] if program_json else None,
            )

    # Карточка прогресса — только на готовый вопрос «Как мой прогресс?» и
    # только своему атлету (см. progress_card); на остальное — null.
    progress_json: Optional[dict[str, Any]] = None
    if subject is None and turn.get("answer") and ai_trainer.is_progress_preset(goal):
        with i18n.use_lang(lang):
            progress_json = await progress_card.card_json(user_id)

    return {
        "answer": turn["answer"],
        "program": program_json,
        "progress": progress_json,
        "questions": questions_json,
        # Кнопки отката того, что тренер сделал этим ходом (см.
        # `_store_undo_actions` и `POST /ai/undo`). Пустой список — обычное
        # дело: большинство ответов ничего не пишет и откатывать нечего.
        "actions": turn.get("actions") or [],
        "mentions": mentions,
        "limits": await _limits_json(user_id),
    }


def _image_data_urls(body: dict[str, Any]) -> list[str]:
    """Фото к вопросу: старое поле `image_data_url` (одно) или
    `image_data_urls` — до MAX_PHOTOS_PER_QUESTION штук. Оба сразу — ошибка
    клиента, а не повод молча выбрать одно."""
    single = common.optional_str(body, "image_data_url")
    many = body.get("image_data_urls")
    if many is None:
        return [single] if single is not None else []
    if single is not None:
        raise ApiError(400, "bad_request", "send image_data_url or image_data_urls, not both")
    if not isinstance(many, list) or not all(isinstance(url, str) and url for url in many):
        raise ApiError(400, "bad_request", "image_data_urls must be a list of non-empty strings")
    if len(many) > MAX_PHOTOS_PER_QUESTION:
        raise ApiError(
            400, "too_many_photos", f"at most {MAX_PHOTOS_PER_QUESTION} photos per question",
            key="ai.screen.too_many_photos", max=MAX_PHOTOS_PER_QUESTION,
        )
    return list(many)


def _validate_image_data_url(data_url: str, *, too_big_message: str) -> tuple[bytes, str]:
    """Проверить формат и настоящий размер фото-вложения (см.
    common.decode_data_url и докстринг api_v1_voice.py — тот же приём: JSON +
    data: URL, а не multipart) и вернуть (байты, расширение) — их сохраняет
    вызывающий в chat_attachments.save_photo, чтобы фото пережило уход с
    экрана чата (см. докстринг chat_attachments.py). Строка самой data: URL
    уходит ai_trainer.ask() отдельно, как и раньше — этот разбор только
    измеряет честные байты после base64, а не поверить длине JSON-поля."""
    raw, _mime, ext = common.decode_data_url(
        data_url,
        IMAGE_EXTENSION_BY_MIME,
        field="image_data_url",
        max_bytes=MAX_IMAGE_BYTES,
        too_big_error=(400, "photo_too_big", too_big_message),
    )
    return raw, ext


def _claim_turn_or_429(user_id: int, lang: str) -> None:
    """Застолбить `_busy` для этого хода к модели или честно отказать —
    HTTP-аналог `ai.screen.busy` у бота ("Секунду, ещё думаю над прошлым
    вопросом"), тем же текстом и той же мыслью: второй платный вызов того же
    человека, пришедший, пока первый ещё летит, не должен состояться вообще,
    а не просто не засчитаться в квоту (см. `_busy` выше).

    429, а не 409: с точки зрения HTTP это тот же "слишком часто, попробуй
    чуть позже" смысл, что и у прочих дневных лимитов этого модуля
    (question_limit_exceeded/video_limit_exceeded), а не конфликт состояния.

    Вызывающая сторона обязана снять бронь в `finally`
    (`_busy.discard(user_id)`) при любом исходе — исключении, таймауте или
    обычном успехе, иначе один упавший запрос блокирует человеку весь день
    (см. busy_lock.py)."""
    if not busy_lock.try_claim(_busy, user_id):
        with i18n.use_lang(lang):
            raise ApiError(429, "busy", "another request is in flight", key="ai.screen.busy")


async def _fresh_start_response(
    user_id: int, lang: str, seed: str, history: list, *, shown_question: Optional[str],
    for_client: bool = False,
) -> dict[str, Any]:
    """«Составь мне программу» у человека с чистым листом — без вызова модели.

    Смотреть ей не на что (ни тренировок, ни программ, ни цели), а полный
    платный ход до первого вопроса был просто долгим ожиданием. Вместо него:
    реплика человека и короткий ответ тренера ложатся в историю, опросник
    ставится из фиксированного набора (`ai_setup_flow.fresh_start_questions`),
    ответ — той же формы, что у `_turn_response`. Модель подключится один раз,
    когда ответы соберутся (`answer_setup_question`).

    Бесплатный путь: ни `ai_limits.check`, ни `try_increment_ai_question_count`,
    ни cost-события — человек не теряет вопрос из «Осталось вопросов сегодня»,
    а дневной потолок по деньгам не вправе его запирать. В wire-снимок кладём
    ровно эту пару (поверх прежней истории), чтобы финальный ход модели видел
    цельный разговор."""
    with i18n.use_lang(lang):
        reply = ai_setup_flow.fresh_start_reply(for_client=for_client)
        state = {
            "questions": ai_setup_flow.fresh_start_questions(for_client=for_client), "answers": [], "idx": 0,
            # Исходная задача — как её видит человек, а не seed кнопки (см.
            # _turn_response, shown_goal).
            "goal_asked": True, "goal": shown_question or seed, "rounds": 1,
        }
        questions_json = _question_json(state)
    wire = [*history, {"role": "user", "content": seed}, {"role": "assistant", "content": reply}]
    await db.add_ai_conversation_turn(user_id, shown_question or seed, reply, wire)
    await db.set_ai_setup_state(user_id, state)
    return {
        "answer": reply,
        "program": None,
        "questions": questions_json,
        "actions": [],
        "mentions": {"exercises": [], "programs": []},
        "limits": await _limits_json(user_id),
    }


async def ask_question(request: Request) -> JSONResponse:
    """Один вопрос тренеру → ответ плюс черновик программы/опросник/упоминания
    (см. `_turn_response`). Порядок ровно как в handlers/ai_trainer.py
    (`_handle_question`): лимит проверяем ДО вызова модели (внутри `_run_turn`),
    счётчик двигаем ПОСЛЕ успешного ответа. Таймаут на весь ход (а не на один
    вызов модели — внутри `ask()` бывает несколько раундов tool-calls) — тот
    же, что у бота: `config.AI_TOTAL_ANSWER_SECONDS`.

    `image_data_url` — необязательное фото к вопросу (или `image_data_urls` —
    до MAX_PHOTOS_PER_QUESTION фото), тот же сценарий, что
    `ai_photo_question` в боте («что это за тренажёр», «посмотри на мою
    технику»). При фото без текста `question` можно не присылать вовсе —
    как пустая подпись к фото в Telegram, — тогда уходит тот же дефолтный
    вопрос, что и у бота.
    """
    user_id = await common.authed_user_id(request)
    await _require_ai_consent(request, user_id)
    if not ai_trainer.is_configured():
        raise ApiError(503, "not_configured", "ai trainer is not configured")

    body = await common.json_body(request)
    image_data_urls = _image_data_urls(body)
    user = await db.get_user(user_id)
    lang = user["lang"] if user is not None else "ru"

    # Сохраняем ДО обращения к модели, не после: если ask() упадёт или
    # ответ не уложится в таймаут, до db.add_ai_conversation_turn дело не
    # дойдёт вовсе (см. _run_turn), а файл на диске — мелкая, отдельная от
    # хода операция, которой нет смысла зависеть от исхода вопроса тренеру.
    #
    # Сбой самого сохранения (диск, права, ФС только для чтения) — тоже не
    # повод не отвечать: картинка в истории чата — удобство сверху, а не
    # то, ради чего вопрос вообще задают. Молча остаёмся без неё, как и при
    # неудачной вытяжке кадра из видео (chat_attachments.save_video_frame).
    #
    # Но только после ВСЕХ проверок тела: раньше фото ложилось на диск до
    # проверки длины вопроса, и 400 «слишком длинно» оставлял файл, о котором
    # никто не знает по имени (сносит его только except ниже, до которого 400
    # не доходил). Само сохранение — в `_ask_turn`.
    with i18n.use_lang(lang):
        raw_images = [
            _validate_image_data_url(
                data_url,
                too_big_message=i18n.t("ai.screen.photo_too_big", mb=MAX_IMAGE_BYTES // (1024 * 1024)),
            )
            for data_url in image_data_urls
        ]
        question = common.optional_str(body, "question") or ""
        if not question:
            if not image_data_urls:
                raise ApiError(400, "bad_request", "question must not be empty", key="api.error.text_empty")
            # Фото без подписи — ровно как ai_photo_question в боте.
            question = i18n.t("ai.screen.default_photo_question")
    if len(question) > MAX_QUESTION_LENGTH:
        raise ApiError(
            400, "bad_request", f"question must be at most {MAX_QUESTION_LENGTH} characters",
            key="api.error.text_too_long", max=MAX_QUESTION_LENGTH,
        )
    # Необязательная видимая реплика вместо `question` — для кнопок, которые
    # сами задают тренеру вопрос за человека: «🗂 Составь мне программу» шлёт
    # модели длинную инструкцию (ai.screen.build_program_seed), а в чате, как
    # и в боте (_start_ai_scenario), человек должен видеть вступление
    # (ai.screen.build_program_intro), а не служебный текст для модели. Модель
    # всё равно получает `question`; `shown_question` только пишется в историю
    # и тем самым становится заголовком разговора в архиве.
    shown_question = common.optional_str(body, "shown_question")
    if shown_question is not None and len(shown_question) > MAX_QUESTION_LENGTH:
        raise ApiError(
            400, "bad_request", f"shown_question must be at most {MAX_QUESTION_LENGTH} characters",
            key="api.error.text_too_long", max=MAX_QUESTION_LENGTH,
        )

    # Программа атлету (coach_program_ai): связка и согласие — до брони и до
    # фото на диске; «Составь мне программу» становится просьбой про атлета, а
    # своей репликой в ленте — «Составь программу для …».
    subject = await _chat_subject(user_id)
    if subject is not None:
        if image_data_urls:
            raise _client_mode_refusal()
        if coach_program_ai.is_seed(question):
            with i18n.use_lang(lang):
                question = coach_program_ai.seed(subject.name)
                shown_question = coach_program_ai.shown_seed(subject.name)

    # «stream»: true — тот же ход, но текст ответа уезжает по мере генерации
    # (Server-Sent Events, см. `_stream_turn`). Ошибки до вызова модели (тело,
    # согласие, лимит, бронь) — обычным JSON со своим статусом, как и без него.
    stream = body.get("stream") is True

    # Бронь — тоже до сохранения: 429 busy из _claim_turn_or_429 стоит вне
    # try ниже и файл за собой не убрал бы.
    _claim_turn_or_429(user_id, lang)
    if stream:
        # Лимит проверяем здесь, а не только внутри `_run_turn`: после первого
        # байта стрима статус ответа уже не поменять, и 429 должен прийти
        # обычным ответом, как у нестримящего вызова.
        # «Составь программу» с чистого листа — бесплатный путь без модели
        # (`_fresh_start_response`): лимит его не запирает, как и без стрима.
        # Бронь снимаем при ЛЮБОМ исходе до старта стрима: упавшая проверка
        # иначе держала бы `_busy` до перезапуска процесса.
        try:
            fresh_start = await _is_fresh_start(user_id, question, image_data_urls, subject)
            block = None if fresh_start else await ai_limits.check(user_id, ai_limits.KIND_QUESTION)
        except BaseException:
            _busy.discard(user_id)
            raise
        if block is not None:
            _busy.discard(user_id)
            raise ApiError(429, "question_limit_exceeded", "daily question limit reached", human=block.user_text)
        return _stream_turn(
            user_id, lang,
            lambda on_chunk, on_status: _ask_turn(
                user_id, lang, question, image_data_urls, raw_images, shown_question, on_chunk=on_chunk,
                on_status=on_status, subject=subject,
            ),
        )
    try:
        return JSONResponse(await _ask_turn(
            user_id, lang, question, image_data_urls, raw_images, shown_question, subject=subject,
        ))
    finally:
        _busy.discard(user_id)


# Пауза в стриме, после которой уходит пустой комментарий: между раундами
# инструментов модель молчит по 10–20 секунд, а прокси по дороге (Fly, мобильный
# оператор) закрывает соединение, по которому давно ничего не шло. На этот
# пульс опирается и приложение: минута без единого байта для него — обрыв
# («Связь оборвалась…» с «Повторить»), так что пульс реже 60 с ломает клиента.
STREAM_HEARTBEAT_SECONDS = 10.0

_stream_tasks: set[asyncio.Task] = set()


def _sse(event: str, payload: dict[str, Any]) -> bytes:
    # Тот же вид чисел, что у JSONResponse обычного ответа (`_round_floats`),
    # и без NaN — иначе `done` не было бы «ровно тем же телом».
    data = json.dumps(common._round_floats(payload), ensure_ascii=False, allow_nan=False)
    return f"event: {event}\ndata: {data}\n\n".encode("utf-8")


def _stream_turn(user_id: int, lang: str, run: Any) -> StreamingResponse:
    """Ход тренера стримом (Server-Sent Events) — чтобы атлет читал ответ, пока
    тот пишется, а не смотрел полминуты на «думаю».

    События:
      * `chunk` — `{"text": весь текст ответа на сейчас}`: клиент ЗАМЕНЯЕТ им
        пузырь, а не дописывает (раунд с инструментами может начаться заново);
      * `done` — ровно то же тело, что у нестримящего /ai/ask;
      * `error` — `{"status", "error", "message", "detail"}`, те же поля, что у
        ошибки `/v1`: статус ответа после первого байта уже не поменять;
      * `status` — `{"text": что тренер сейчас делает}` (ai.tool_status.*, на
        языке атлета): модель ушла в инструменты — читает историю, собирает
        программу, — и новых кусков текста минуту-другую не будет. Клиент
        показывает строку под ответом, пока не придёт следующий `chunk`.
        Старый клиент неизвестное событие пропускает;
      * `: ping` — комментарий-пульс раз в STREAM_HEARTBEAT_SECONDS.

    `run(on_chunk, on_status)` — сам ход (см. `_ask_turn`). Бронь `_busy` снимается здесь,
    когда ход закончился, а не когда вернулся обработчик. Ушёл клиент — ход
    всё равно доводим до конца, как и нестримящий: ответ ложится в историю,
    и вернувшийся на экран тренера увидит его там."""
    queue: asyncio.Queue[Optional[bytes]] = asyncio.Queue()

    async def on_chunk(text: str) -> None:
        await queue.put(_sse("chunk", {"text": text}))

    async def on_status(text: str) -> None:
        if text:
            await queue.put(_sse("status", {"text": text}))

    async def produce() -> None:
        # Ход стрима живёт дольше своего обработчика (и дольше соединения,
        # если клиент ушёл) — поэтому считается сам, отдельно от `_drain_aware`.
        async with shutdown_drain.track("v1_stream"):
            await _produce()

    async def _produce() -> None:
        try:
            payload = await run(on_chunk, on_status)
            await queue.put(_sse("done", payload))
        except ApiError as exc:
            await queue.put(_sse("error", {
                "status": exc.status_code,
                "error": exc.code,
                "message": common.human_error_message(exc, lang),
                "detail": exc.message,
            }))
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("api_v1: streamed /ai/ask failed for user %s", user_id)
            await queue.put(_sse("error", {
                "status": 500,
                "error": "internal_error",
                "message": i18n.t_in(lang, "api.error.internal_error"),
                "detail": "internal error",
            }))
        finally:
            _busy.discard(user_id)
            await queue.put(None)

    # Ход заводится сразу, а не из генератора: генератор Starlette может так и
    # не начать (клиент ушёл до первого байта), и тогда бронь было бы снимать
    # некому. Сильная ссылка — в `_stream_tasks`, иначе задачу может собрать GC.
    task = asyncio.create_task(produce())
    _stream_tasks.add(task)
    task.add_done_callback(_stream_tasks.discard)

    async def body():
        while True:
            try:
                item = await asyncio.wait_for(queue.get(), timeout=STREAM_HEARTBEAT_SECONDS)
            except asyncio.TimeoutError:
                yield b": ping\n\n"
                continue
            if item is None:
                break
            yield item

    return StreamingResponse(
        body(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


async def _ask_turn(
    user_id: int,
    lang: str,
    question: str,
    image_data_urls: list[str],
    raw_images: list[tuple[bytes, str]],
    shown_question: Optional[str],
    *,
    on_chunk: Optional[Any] = None,
    on_status: Optional[Any] = None,
    subject: Optional[coach_program_ai.ClientChat] = None,
) -> dict[str, Any]:
    """Ход /ai/ask после всех проверок тела и брони — общий у обычного ответа и
    у стрима. Бронь `_busy` снимает вызывающий: у стрима ход живёт дольше
    обработчика, и снимать её надо там, где ход действительно кончился."""
    saved_image_paths: list[str] = []
    try:
        for raw_image in raw_images:
            try:
                saved_image_paths.append(chat_attachments.save_photo(user_id, *raw_image))
            except Exception:
                logger.exception("chat photo save failed for user %s", user_id)
        # Последний сохранённый wire-снимок разговора этого пользователя — то
        # же самое, что бот держит в ai_history в FSM, только персистентно
        # (см. db.ai_conversation_turns и докстринг модуля). Пусто у нового
        # разговора или сразу после DELETE /ai/history.
        history = await db.get_ai_conversation_wire_history(user_id)
        if await _is_fresh_start(user_id, question, image_data_urls, subject):
            return await _fresh_start_response(
                user_id, lang, question, history, shown_question=shown_question,
                for_client=subject is not None,
            )
        # Ссылки для истории — только если сохранились все фото хода: иначе
        # порядок снимков и ссылок разъедется (ai_trainer поставит пометку).
        image_refs = (
            [
                {"chat": name, "mime": _data_url_mime(url)}
                for name, url in zip(saved_image_paths, image_data_urls, strict=True)
            ]
            if image_data_urls and len(saved_image_paths) == len(image_data_urls) else None
        )
        turn = await _run_turn(
            user_id, question, history,
            image_data_url=_one_or_many(image_data_urls), saved_image_path=_one_or_many(saved_image_paths),
            image_refs=image_refs,
            shown_question=shown_question, on_chunk=on_chunk, on_status=on_status, subject=subject,
        )
        return await _turn_response(
            user_id, turn, goal=question, subject=subject, shown_goal=shown_question,
        )
    except BaseException:
        # Ход не состоялся (лимит, таймаут, сбой модели, обрыв стрима) — до
        # db.add_ai_conversation_turn дело не дошло, и файл на диске никто
        # не будет знать по имени: сносим сами, иначе это утечка на каждый
        # неудачный фото-вопрос. Ход уже записан — его фото не трогаем
        # (`_drop_unsaved_attachments`).
        await _drop_unsaved_attachments(user_id, saved_image_paths)
        raise


async def _drop_unsaved_attachments(user_id: int, names: list[str]) -> None:
    """Снести вложения неудавшегося хода — кроме тех, что уже лежат в
    записанном ходе.

    Раньше уборка сносила всё сохранённое за запрос, а исключение бывает и
    ПОСЛЕ db.add_ai_conversation_turn (`_run_turn` пишет журнал и кнопки
    отката, `_turn_response` собирает форму ответа, опросник, второй ход).
    Тогда ход с ответом тренера оставался в истории с `image_url`, файл под
    ним — 404, и приложение молча показывало реплику без кадра ролика или
    фото (`ChatAttachmentImage` прячет неудавшуюся картинку)."""
    names = [n for n in names if n]
    if not names:
        return
    try:
        kept = await db.chat_attachments_in_turns(user_id, names)
    except Exception:
        # Не знаем, записан ли ход, — лучше лишний файл на диске, чем
        # ход без картинки.
        logger.exception("chat attachments: can't check saved turns for user %s", user_id)
        return
    for name in names:
        if name not in kept:
            chat_attachments.delete(name)


def _data_url_mime(data_url: str) -> str:
    """MIME из заголовка data: URL — с ним ai_trainer соберёт фото из файла
    заново той же строкой, что ушла модели сейчас (префикс кэша)."""
    head = data_url[5:].split(",", 1)[0] if data_url.startswith("data:") else ""
    return head.split(";", 1)[0] or "image/jpeg"


def _one_or_many(items: list[str]) -> Optional[str | list[str]]:
    """Одно фото — голой строкой, как до нескольких фото (тот же вызов
    ai_trainer.ask и та же запись в истории), больше — списком, ноль — None."""
    if not items:
        return None
    return items[0] if len(items) == 1 else list(items)


async def _is_fresh_start(
    user_id: int, question: str, image_data_urls: list[str],
    subject: Optional[coach_program_ai.ClientChat],
) -> bool:
    """«Составь программу» с чистого листа — путь без модели (см.
    `_fresh_start_response`). У программы атлету чистый лист — его дневник."""
    if image_data_urls:
        return False
    if subject is not None:
        return coach_program_ai.is_seed(question) and await coach_program_ai.is_fresh(subject.client_id)
    return ai_setup_flow.is_build_program_seed(question) and await ai_setup_flow.is_fresh_start(user_id)


async def answer_setup_question(request: Request) -> JSONResponse:
    """Ответ на текущий вопрос опросника — HTTP-аналог тапа по варианту
    (`ai:qa:`) или «⏭ Пропустить» (`ai:qskip`) в боте (см.
    handlers/ai_trainer.ai_setup_choice/ai_setup_skip). `answer` — текст
    выбранного варианта или свой текст; отсутствие/пустая строка — пропуск
    вопроса (см. common.optional_str), как «⏭» в боте.

    `question_index` сверяется с текущим индексом опросника, а не берётся на
    веру — та же защита, что и в боте (кнопка под УЖЕ отвеченным вопросом не
    должна записать ответ не туда, см. keyboards.ai_setup_question_keyboard).
    """
    user_id = await common.authed_user_id(request)
    await _require_ai_consent(request, user_id)
    body = await common.json_body(request)
    question_index = common.require(body, "question_index", int)
    answer_text = common.optional_str(body, "answer")

    state = await db.get_ai_setup_state(user_id)
    questions = (state or {}).get("questions") or []
    if state is None or not questions or question_index != int(state.get("idx") or 0):
        raise ApiError(409, "setup_stale", "no active setup question at this index")

    # Общий с ботом разбор ответа (ai_setup_flow.record_answer): «Поправить»
    # на «Как в прошлый раз» вставляет следом вопросы названных вводных.
    ai_setup_flow.record_answer(state, answer_text)
    questions = state["questions"]
    if state["idx"] < len(questions):
        await db.set_ai_setup_state(user_id, state)
        user = await db.get_user(user_id)
        with i18n.use_lang(user["lang"] if user is not None else "ru"):
            questions_json = _question_json(state)
        return JSONResponse({
            "answer": None, "program": None, "questions": questions_json,
            "mentions": {"exercises": [], "programs": []}, "limits": await _limits_json(user_id),
        })

    # Опросник закончился — уходим за программой одним обычным вызовом модели,
    # ровно как _finish_setup в боте. Тот же платный ход, что у /ai/ask —
    # значит и та же бронь `_busy` вокруг него (см. `_claim_turn_or_429`):
    # опросник заканчивается ровно одним ответом модели, отличается только
    # тем, каким текстом его попросили.
    user = await db.get_user(user_id)
    lang = user["lang"] if user is not None else "ru"
    subject = await _chat_subject(user_id)
    with i18n.use_lang(lang):
        # Ответы одним сообщением — или, если второй круг подряд прошёл без
        # ответов, «собирай на дефолтах» (ai_setup_flow.finish, как в боте).
        text, residual = await ai_setup_flow.finish(user_id, state, for_client=subject is not None)
    # Опросник снимается только после состоявшегося хода, а не до брони и
    # вызова модели: раньше clear стоял первым, и на 429 (busy/лимит), таймауте
    # или сбое модели ответы пропадали целиком — повтор того же ответа получал
    # 409 setup_stale, и человеку оставалось проходить опросник заново. Пока
    # хода нет, в базе лежит состояние ДО этого ответа (его мы не записывали),
    # так что повтор с тем же question_index честно проходит проверку выше.
    goal = state.get("goal") or text

    async def finish(on_chunk: Optional[Any] = None, on_status: Optional[Any] = None) -> dict[str, Any]:
        history = await db.get_ai_conversation_wire_history(user_id)
        turn = await _run_turn(
            user_id, text, history, on_chunk=on_chunk, on_status=on_status, subject=subject,
        )
        # До _turn_response, а не после: он сам решает, заводить ли новый
        # опросник, и смотрит на «предыдущий» (_next_setup_step). Законченный
        # опросник там не лежит — только счётчики кругов без вопросов, как
        # у бота (_finish_setup): иначе второй круг уточнений снова начинался
        # с полного ядра, а «Sí» дважды крутило анкету по кругу.
        await db.set_ai_setup_state(user_id, {**residual, "questions": [], "answers": [], "idx": 0})
        return await _turn_response(user_id, turn, goal=goal, subject=subject)

    _claim_turn_or_429(user_id, lang)
    # «stream»: true — как у /ai/ask (`_stream_turn`): последний ответ опросника
    # — это ход со сборкой программы на минуту-полторы. Обычным JSON он шёл
    # молча до самого конца, и такое соединение по дороге (прокси, мобильный
    # оператор, телефон, ушедший в фон) рвалось — приложение показывало «Связи
    # нет», а ход на сервере тем временем доезжал. Стрим держит соединение
    # пульсом и отдаёт статусы «что тренер делает». Шаги опросника ДО
    # последнего (выше) отвечают обычным JSON и со `stream` — клиент это
    # различает по Content-Type.
    if body.get("stream") is True:
        try:
            block = await ai_limits.check(user_id, ai_limits.KIND_QUESTION)
        except BaseException:
            _busy.discard(user_id)
            raise
        if block is not None:
            _busy.discard(user_id)
            raise ApiError(429, "question_limit_exceeded", "daily question limit reached", human=block.user_text)
        return _stream_turn(user_id, lang, finish)
    try:
        return JSONResponse(await finish())
    finally:
        _busy.discard(user_id)


async def _resolve_conflict(user_id: int, draft: dict[str, Any], on_conflict: str) -> dict[str, Any]:
    """Тот же выбор, что делают кнопки `ai:prog:replace`/`ai:prog:copy` на
    экране конфликта имени (см. handlers/ai_trainer.ai_program_replace_conflict/
    ai_program_copy_conflict) — здесь, а не второй копией той логики, потому
    что снимать её в общий ai_program_actions незачем: обе кнопки и так зовут
    ai_program_actions.save_into_existing_program/save_as_new_program, разница
    только в том, что подставить им на входе (существующая программа под этим
    именем или новое свободное имя), и это решение — целиком HTTP-специфичный
    разбор одного поля `on_conflict`, а не общая с ботом часть.
    """
    if on_conflict == "replace":
        existing = await db.find_program_by_name(user_id, draft["name"])
        if existing is None:
            # Программу с этим именем успели удалить между конфликтом и этим
            # запросом — заменять уже нечего, добавляем как новую (см. тот же
            # случай в ai_program_replace_conflict).
            return await ai_program_actions.save_as_new_program(user_id, draft)
        return await ai_program_actions.save_into_existing_program(user_id, draft, existing)

    # on_conflict == "copy": сохраняем под ближайшим свободным именем
    # (db.unique_program_name), а не под занятым.
    alt_name = await db.unique_program_name(user_id, draft["name"], suffix="2")
    renamed = dict(draft)
    renamed["name"] = alt_name
    return await ai_program_actions.save_as_new_program(user_id, renamed)


async def save_program(request: Request) -> JSONResponse:
    """Забрать предложенный черновик программы — HTTP-аналог кнопки «Забрать»/
    «Добавить себе» в боте (см. handlers/ai_trainer.ai_program_save). Сама
    запись — ai_program_actions.finalize_program_save, тот же код, что и у
    кнопки: свой второй сохранятель здесь не заводится.

    `draft_id` обязателен и сверяется с тем, что реально лежит у ЭТОГО
    пользователя (db.get_ai_program_draft скопирован по telegram_id из
    токена) — черновик другого пользователя тем самым не виден и не
    сохраняем в принципе, а не только по сверке id.

    Необязательный `on_conflict` ("replace" или "copy") — HTTP-аналог тапа по
    кнопке экрана конфликта имени (см. `_resolve_conflict`): без него, как и
    раньше, совпадение имени просто отдаёт 409 `name_conflict`, а «отклонить»
    — это не звать ручку снова, отдельного маршрута под кнопку «Отмена» не
    заводим.
    """
    user_id = await common.authed_user_id(request)
    body = await common.json_body(request)
    draft_id = common.require(body, "draft_id", str)
    on_conflict = common.optional_str(body, "on_conflict")
    if on_conflict is not None and on_conflict not in ("replace", "copy"):
        raise ApiError(400, "bad_request", "on_conflict must be 'replace' or 'copy'")

    draft = await db.get_ai_program_draft(user_id)
    if draft is None or draft.get("id") != draft_id:
        raise ApiError(404, "draft_not_found", "program draft is gone or belongs to a stale answer")

    # Черновик убираем ДО записи (та же атомарность, что у ai_program_save в
    # боте — см. его докстринг): повторный запрос с тем же draft_id уже не
    # найдёт черновика и получит честный 404 вместо повторного сохранения.
    await db.clear_ai_program_draft(user_id)
    try:
        if draft.get("for_client"):
            result = await _save_client_program(user_id, draft)
        elif on_conflict is not None:
            result = await _resolve_conflict(user_id, draft, on_conflict)
        else:
            result = await ai_program_actions.finalize_program_save(user_id, draft)
    except Exception as exc:
        logger.exception("AI program save failed for user %s", user_id)
        # Как и в боте: черновик возвращается, чтобы можно было попробовать
        # сохранить ещё раз, не спрашивая тренера заново.
        await db.set_ai_program_draft(user_id, draft_id, draft)
        raise ApiError(500, "save_failed", "failed to save the program") from exc

    if result.get("error") == "budget":
        await db.set_ai_program_draft(user_id, draft_id, draft)
        raise ApiError(409, "routine_budget_exceeded", "routine budget exceeded", human=result["message"])
    if result.get("error") == "name_conflict":
        await db.set_ai_program_draft(user_id, draft_id, draft)
        raise ApiError(409, "name_conflict", f"program name already exists: {result['name']}")

    return JSONResponse({
        "program_id": result["program_id"],
        "day_count": result["day_count"],
        "replacing": result["replacing"],
        # Программа атлету — кому её сразу назначить (`POST
        # /coach/clients/{client_id}/programs`). null у своей.
        "for_client": draft.get("for_client"),
    })


async def _save_client_program(user_id: int, draft: dict[str, Any]) -> dict[str, Any]:
    """Программа атлету ложится тренеру всегда НОВОЙ (как у #815): под
    свободным именем, без экрана конфликта и без правки его программ."""
    renamed = dict(draft)
    renamed["replaces"] = None
    renamed["name"] = await db.unique_program_name(user_id, draft["name"])
    return await ai_program_actions.save_as_new_program(user_id, renamed)


async def train_from_draft(request: Request) -> JSONResponse:
    """«▶️ Начать тренировку» по несохранённому черновику — HTTP-аналог
    `ai:prog:train` в боте (см. handlers/ai_trainer.ai_program_train):
    тренировка стартует прямо по одному дню плана, без сохранения программы.

    Активную тренировку не трогаем, а до-планируем — ровно как бот: если она
    уже есть (например, была начата с нуля или по другой программе), в неё
    форкаются и добираются только те упражнения плана, которых там ещё нет
    (см. `done_ids`). Значит и поведение при уже открытой тренировке то же,
    что у обычного `POST /workouts/active`: она не мешает и не заменяется,
    используется как есть.

    Черновик должен быть из ровно одного дня (`can_train_now` в его JSON) —
    у многодневного плана «начать сейчас» неоднозначно (какой из дней?), и
    бот эту кнопку под таким черновиком не показывает вовсе.
    """
    user_id = await common.authed_user_id(request)
    body = await common.json_body(request)
    draft_id = common.require(body, "draft_id", str)

    draft = await db.get_ai_program_draft(user_id)
    if draft is None or draft.get("id") != draft_id:
        raise ApiError(404, "draft_not_found", "program draft is gone or belongs to a stale answer")
    if draft.get("for_client"):
        raise _client_mode_refusal()
    if len(draft["days"]) != 1:
        raise ApiError(400, "bad_request", "draft must have exactly one day to train from it directly")

    day = draft["days"][0]
    workout_id, created = await db.get_or_create_active_workout(user_id)
    done_ids = set() if created else set(await db.list_exercise_ids_for_workout(workout_id))

    planned = []
    for item in day["items"]:
        ex_id = await db.get_or_create_user_exercise_by_name(user_id, item["name"])
        if ex_id is None or ex_id in done_ids:
            continue
        done_ids.add(ex_id)
        planned.append({"exercise_id": ex_id, "display_name": item["name"], "target": item.get("target")})

    if not planned:
        # Как и в боте: черновик остаётся — по нему ещё можно «Добавить
        # себе», ничего не израсходовано.
        user = await db.get_user(user_id)
        lang = user["lang"] if user is not None else "ru"
        with i18n.use_lang(lang):
            message = i18n.t("ai.screen.program_train.all_done")
        raise ApiError(409, "all_done", "every day of the draft is already trained", human=message)

    # Черновик израсходован: он больше не «предложение, которое ждёт
    # решения» — по нему уже начали заниматься (см. тот же комментарий в
    # ai_program_train).
    await db.clear_ai_program_draft(user_id)

    workout = await db.get_workout(workout_id)
    return JSONResponse(
        {
            "workout": {
                "id": workout["id"],
                "status": workout["status"],
                "started_at": workout["started_at"],
                "routine_id": workout["routine_id"],
            },
            "plan": {"name": day["name"], "items": planned},
        },
        status_code=201 if created else 200,
    )


async def transcribe_voice(request: Request) -> JSONResponse:
    """Голосовой вопрос тренеру → расшифрованный текст, БЕЗ самого ответа.

    Отдельно от `POST /ai/ask`, а не «голос → сразу готовый ответ» одним
    вызовом: бот тоже сперва показывает, что расслышал («🎙 <i>{question}</i>»,
    handlers/ai_trainer.py::ai_voice_question), и лишь потом задаёт вопрос
    модели — так неверно распознанное слово видно и поправимо ДО того, как на
    него потрачен вопрос из дневной квоты. В HTTP-варианте это разделение
    получается бесплатно: клиент показывает расшифровку, даёт её поправить и
    только тогда шлёт обычный `POST /ai/ask` с готовым текстом — без второго
    протокола памяти разговора и без права входа в квоту вопросов мимо
    `/ai/ask` (она проверяется и тратится там же, где и для текстовых
    вопросов, а не здесь).

    Транскрипция, лимиты размера/длительности и формат данных — все в
    `api_v1_voice.transcribe` (общей и с `POST /workouts/{id}/sets/voice»),
    сама расшифровка — `ai_trainer.transcribe_voice`, та же функция, что
    зовёт бот. Whisper берёт деньги за саму расшифровку независимо от того,
    дойдёт ли дело до `/ai/ask` — значит и это платный шаг, и на него та же
    бронь `_busy`, что и на сам вопрос: два параллельных `POST /ai/voice`
    одного человека иначе оба уходят в Whisper одновременно.
    """
    user_id = await common.authed_user_id(request)
    await _require_ai_consent(request, user_id)
    user = await db.get_user(user_id)
    lang = user["lang"] if user else "ru"
    body = await common.json_body(request)
    _claim_turn_or_429(user_id, lang)
    try:
        with i18n.use_lang(lang):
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
            if not transcript:
                raise ApiError(422, "voice_empty", "empty transcript", key="ai.screen.voice_empty")
        return JSONResponse({"question": transcript})
    finally:
        _busy.discard(user_id)


def _decode_video_data_url(data_url: str, *, too_big_message: str) -> tuple[bytes, str]:
    """Формат и настоящий размер видео-вложения — тот же приём, что у фото
    выше и у голоса (api_v1_voice), см. common.decode_data_url. В отличие от
    фото, video_analysis.analyze() хочет сырые байты и mime отдельно (не
    целую data: URL), поэтому раскодированное и возвращаем."""
    raw, mime, _ext = common.decode_data_url(
        data_url,
        VIDEO_EXTENSION_BY_MIME,
        field="video_data_url",
        max_bytes=config.MAX_VIDEO_BYTES,
        too_big_error=(400, "video_too_heavy", too_big_message),
    )
    return raw, mime


async def _resolve_video_exercise_hint(user_id: int, body: dict[str, Any]) -> Optional[str]:
    """Какое упражнение подсказать разбору — то же решение, что в боте, двумя
    путями (см. handlers/ai_trainer.py::ai_video_exercise_chosen/_exercise_from_caption):

    - `exercise_id` — явный выбор своим упражнением (HTTP-аналог тапа по
      кнопке `aivid:ex:` в боте). Проверка владения обязательна: id угадывается,
      а разбор чужим упражнением-подсказкой был бы утечкой чужого каталога.
    - `caption` — угадывается из подписи по каталогу ЭТОГО пользователя той же
      функцией, что и у бота, а не своей копией: правило «подпись это не
      обязательно название упражнения» (см. её докстринг) иначе разъедется
      между ботом и API при следующей правке одного из них.
    """
    exercise_id = common.optional_int(body, "exercise_id")
    if exercise_id is not None:
        exercise = await db.get_exercise(exercise_id)
        if exercise is None or exercise["user_id"] != user_id:
            raise ApiError(404, "not_found", "exercise not found")
        return exercise["display_name"]
    caption = common.optional_str(body, "caption")
    if caption:
        return await ai_trainer_handlers._exercise_from_caption(user_id, caption)
    return None


async def ask_video(request: Request) -> JSONResponse:
    """Видео подхода → разбор техники и сразу ответ тренера по нему.

    В боте это два платных шага одного сценария: `video_analysis.analyze`
    (глаза, Qwen3-VL) и затем `ai_trainer.ask` с `video_context` (голос,
    тренер) — см. `handlers/ai_trainer.py::_analyze_video_and_answer`. Здесь оба
    шага за один HTTP-запрос, а не два отдельных маршрута, как у голоса: у
    голоса разделение окупается — расшифровку можно поправить ДО того, как
    потрачен вопрос из квоты (см. докстринг `transcribe_voice`). Результат
    разбора видео клиент не редактирует и вообще не видит как текст, значит
    разделение только развело бы во времени два списания квоты (video и
    question) без единой пользы взамен.

    Квоты — video, потом question, ДО единого байта разбора: тот же порядок,
    что в `ai_video_question` в боте (см. её докстринг) — платный разбор не
    должен стартовать ради ответа, который квота вопросов всё равно не
    пропустит. preview (свои аккаунты в режиме предупреждений) здесь не
    отличается от настоящего блока: у API нет экрана, куда показать
    предупреждение и всё равно пропустить шаг (тот же выбор, что и у
    `_run_turn`/`_limits_json` для вопросов, см. докстринг модуля).
    """
    user_id = await common.authed_user_id(request)
    await _require_ai_consent(request, user_id)
    # Разбор техники по видео — в своём чате тренера, не в программе атлету.
    if await db.get_coach_client_chat(user_id) is not None:
        raise _client_mode_refusal()
    user = await db.get_user(user_id)
    lang = user["lang"] if user is not None else "ru"

    if not config.video_analysis_available():
        with i18n.use_lang(lang):
            raise ApiError(503, "not_configured", "video analysis is not configured", key="ai.screen.video_not_available_text")
    if not ai_trainer.is_configured():
        raise ApiError(503, "not_configured", "ai trainer is not configured")

    body = await common.json_body(request)

    with i18n.use_lang(lang):
        duration = body.get("duration_seconds")
        if duration is not None:
            if not isinstance(duration, (int, float)) or isinstance(duration, bool):
                raise ApiError(400, "bad_request", "duration_seconds must be a number")
            if duration > config.MAX_VIDEO_SECONDS:
                raise ApiError(
                    400, "video_too_long", "video is too long",
                    key="ai.screen.video_too_long", seconds=config.MAX_VIDEO_SECONDS,
                )

        data_url = common.require(body, "video_data_url", str)
        raw, mime = _decode_video_data_url(
            data_url,
            too_big_message=i18n.t(
                "ai.screen.video_too_heavy", mb=config.MAX_VIDEO_BYTES // (1024 * 1024)
            ),
        )

    # Бронь — ДО обеих проверок лимита и уж тем более до самого разбора: два
    # параллельных запроса с одним и тем же видео (двойной тап, ретрай) иначе
    # оба прошли бы `ai_limits.check` (он читает счётчик, ещё не знающий о
    # текущем запросе) и оба заплатили бы за Qwen3-VL и за ответ тренера — ровно та
    # гонка, что описана у `_busy` выше.
    _claim_turn_or_429(user_id, lang)
    saved_image_path: Optional[str] = None
    try:
        block = await ai_limits.check(user_id, ai_limits.KIND_VIDEO)
        if block is not None:
            raise ApiError(429, "video_limit_exceeded", "daily video analysis limit reached", human=block.user_text)
        block = await ai_limits.check(user_id, ai_limits.KIND_QUESTION)
        if block is not None:
            raise ApiError(429, "question_limit_exceeded", "daily question limit reached", human=block.user_text)

        exercise_hint = await _resolve_video_exercise_hint(user_id, body)
        caption = common.optional_str(body, "caption") or ""
        # Замеры позы с телефона (iOS, Apple Vision) — необязательны: без них
        # разбор идёт как раньше. Передаём только когда есть, чтобы не менять
        # сигнатуру вызова для всех остальных путей.
        pose_summary = (common.optional_str(body, "pose_summary") or "").strip()
        pose_kwargs = {"pose_summary": pose_summary} if pose_summary else {}

        analysis = await video_analysis.analyze(
            raw, user_id, mime_type=mime, exercise_hint=exercise_hint, **pose_kwargs
        )
        if analysis is None:
            with i18n.use_lang(lang):
                raise ApiError(502, "video_analysis_failed", "video analysis failed", key="ai.screen.video_analysis_failed")

        # Квота видео списана внутри video_analysis.analyze — за каждый
        # состоявшийся платный вызов (см. там же), поэтому и здесь, и в боте
        # у вызывающего отдельного списания нет.

        # Кадр-превью для истории чата (см. chat_attachments.py) — само видео
        # не хранится. Через to_thread: ffmpeg-процесс синхронный и держал
        # бы event loop, пока разбирает файл. Неудача (битый кодек, ffmpeg
        # не смог) не должна ронять ответ тренера — разбор уже состоялся и
        # оплачен, история просто останется без картинки.
        saved_image_path = await asyncio.to_thread(chat_attachments.save_video_frame, user_id, raw)

        with i18n.use_lang(lang):
            asked = caption or (
                i18n.t("ai.screen.analyze_technique", hint=exercise_hint) if exercise_hint else ""
            )
            question = asked or i18n.t("ai.screen.default_video_question")
            # Под тем же use_lang: оценки уверенности/серьёзности в блоке
            # переводятся через i18n (video_analysis._localized_enum), и вне
            # with они уезжали бы модели по-русски даже англоязычному атлету.
            video_context = video_analysis.to_context_block(analysis)
            if pose_summary:
                video_context += "\n\n" + video_analysis.pose_summary_block(pose_summary)

        history = await db.get_ai_conversation_wire_history(user_id)
        turn = await _run_turn(
            user_id, question, history,
            video_context=video_context,
            saved_image_path=saved_image_path,
        )
        return JSONResponse(await _turn_response(user_id, turn, goal=question))
    except BaseException:
        # Тот же случай, что и в ask_question: ход не состоялся уже ПОСЛЕ
        # того, как кадр лёг на диск (например, вопрос тренеру не уложился
        # в таймаут) — до db.add_ai_conversation_turn дело не дошло, и файл
        # без строки в БД просто утечка. А если ход записан и упало то, что
        # после (журнал, кнопки, форма ответа), — кадр его, не сносим.
        await _drop_unsaved_attachments(user_id, [saved_image_path] if saved_image_path else [])
        raise
    finally:
        _busy.discard(user_id)


async def undo_action(request: Request) -> JSONResponse:
    """«↩️ Отменить» под ответом тренера — HTTP-аналог кнопки `ai:undo:` в боте.

    `key` — из `actions[].key` ответа `/ai/ask` (или `/ai/pending` после
    возвращения на экран). Само описание отката клиенту не отдаётся вовсе: в
    нём лежат id чужих строк и прежние значения полей, а клиенту для кнопки
    достаточно ключа и подписи.

    Описание забирается из базы НАВСЕГДА до применения
    (`db.take_ai_undo_action`), тем же приёмом и по той же причине, что в боте:
    двойной тап не должен откатить дважды и снести заодно запись, которую
    человек успел сделать после. Поэтому 409 `undo_failed` — это «ключ был,
    но вернуть как было уже не вышло» (по упражнению успели записать подход,
    строку удалили руками), и повторять запрос бессмысленно: кнопка честно
    гаснет и в этом случае тоже.
    """
    user_id = await common.authed_user_id(request)
    user = await db.get_user(user_id)
    lang = user["lang"] if user is not None else "ru"
    body = await common.json_body(request)
    key = str(body.get("key") or "").strip()
    if not key:
        raise ApiError(400, "bad_request", "key is required")

    payload = await db.take_ai_undo_action(user_id, key)
    with i18n.use_lang(lang):
        if payload is None:
            raise ApiError(404, "undo_gone", "undo is gone", key="ai.screen.undo.already_gone")
        message = await ai_undo.apply(user_id, payload)
        if message is None:
            raise ApiError(409, "undo_failed", "undo failed", key="ai.screen.undo.failed")
    return JSONResponse({"message": message})


async def get_pending_state(request: Request) -> JSONResponse:
    """Незавершённое состояние разговора — то, что должно висеть карточкой под
    последней репликой тренера, но само по себе не текст и потому не попадает
    в `GET /ai/history` (см. докстринг модуля). Ушёл с экрана и вернулся —
    ровно это клиент и должен перерисовать поверх подтянутой истории.

    Черновик и опросник взаимоисключающи и в БД (см. `_turn_response`: конец
    хода с программой чистит `ai_setup_states`, и наоборот) — но здесь это не
    проверяется отдельно, а просто отдаётся оба поля как есть: если оба вдруг
    пусты, ответ — `{"program": None, "questions": None}`, и это не ошибка, а
    нормальное «сейчас ничего не висит» (у бота в этом случае под последним
    сообщением просто нет клавиатуры).
    """
    user_id = await common.authed_user_id(request)
    user = await db.get_user(user_id)
    lang = user["lang"] if user is not None else "ru"

    draft = await db.get_ai_program_draft(user_id)
    setup_state = await db.get_ai_setup_state(user_id)
    # Кнопки отката — те, что висят под ПОСЛЕДНИМ ходом: подпись у них уже
    # локализованная (её сделал сам инструмент тренера в момент записи), и
    # перевода на лету они не требуют, в отличие от черновика и опросника.
    # Откаты более старых ходов живы в базе (до вытеснения, см.
    # db.MAX_AI_UNDO_ACTIONS) и ими можно воспользоваться, но нарисовать их
    # клиенту не под чем: истории с id ходов у него нет.
    last_turn = await db.get_ai_conversation_history(user_id, limit=1)
    actions = await db.get_ai_undo_actions(user_id, last_turn[0]["id"]) if last_turn else []

    with i18n.use_lang(lang):
        program_json = (
            _program_json(draft["id"], draft, await ai_trainer.program_weekly_sets(user_id, draft["days"]))
            if draft else None
        )
        # Пустой список вопросов — остаток законченного опросника (счётчики
        # кругов, см. answer_setup_question): вопроса нет, рисовать нечего.
        questions_json = (
            _question_json(setup_state)
            if setup_state and setup_state.get("questions")
            else None
        )

    # Ход тренера идёт прямо сейчас (бронь `_busy`): клиент, вернувшийся на
    # экран посреди хода, не должен звать его ещё раз (это 429 `busy`), а
    # должен показать «тренер работает» и дождаться ответа в истории. Опросник
    # на это время не отдаём: последний ответ уже ушёл, а в базе до конца хода
    # лежит состояние ДО него (см. answer_setup_question) — живые варианты под
    # «Вопрос 6 из 6» звали бы ответить ещё раз.
    turn_in_flight = user_id in _busy
    if turn_in_flight:
        questions_json = None
    return JSONResponse({
        "program": program_json, "questions": questions_json, "actions": actions,
        "turn_in_flight": turn_in_flight,
    })


async def get_history(request: Request) -> JSONResponse:
    """История для отрисовки чата: только видимая часть (роль/текст/время),
    без wire-формата — клиенту нечего делать с tool-calls модели, и тащить их
    в JSON было бы лишним трафиком и утечкой внутренностей (см. докстринг
    модуля). `limit` считает ХОДЫ (вопрос+ответ), а не отдельные сообщения —
    так же, как хранит их db.ai_conversation_turns.

    `image_url` — у реплики пользователя, если к вопросу было приложено фото
    или видео (у видео — кадр-превью, см. chat_attachments.py). Путь вида
    `/ai/history/{id}/image` — БЕЗ префикса `/v1` (его перед каждым relative-
    URL сама подставляет APIClient.request на клиенте, см. её докстринг), а
    не ссылка на файл напрямую: у файла нет колонки владельца, и раздавать
    его можно только сверив id хода с автором токена (см. get_history_image
    ниже) — то же самое, чем /exercises/{id}/photo защищает своё фото
    упражнения.
    """
    user_id = await common.authed_user_id(request)
    limit = common.query_int(
        request, "limit", db.MAX_AI_CONVERSATION_TURNS,
        minimum=1, maximum=db.MAX_AI_CONVERSATION_TURNS,
    )
    turns = await db.get_ai_conversation_history(user_id, limit=limit)
    # `subject` — кому тренер сейчас собирает программу (режим «программа
    # атлету», см. POST /ai/conversations/coach-client) или null.
    return JSONResponse({"messages": _history_messages(turns), "subject": await _subject_json(user_id)})


# Сколько символов первого вопроса уходит в заголовок разговора (см.
# `_conversation_json`). Длиннее — это уже не заголовок списка, а сам вопрос.
CONVERSATION_TITLE_CHARS = 80


def _history_messages(turns: list[Any]) -> list[dict[str, Any]]:
    """Ходы (вопрос+ответ) — в плоскую ленту реплик. Общее для живого чата
    (`GET /ai/history`) и архивного разговора (`GET /ai/conversations/{id}`):
    рисует их клиент одним и тем же кодом, значит и форма обязана быть одна.

    `image_url` у архивной реплики тот же `/ai/history/{turn_id}/image`:
    владение проверяется по id хода (см. get_history_image), а не по тому, в
    каком разговоре он лежит, так что вложения архива отдаются как были.
    """
    messages: list[dict[str, Any]] = []
    for row in turns:
        user_message: dict[str, Any] = {
            "role": "user", "text": ai_setup_flow.visible_user_text(row["question"]),
            "created_at": row["created_at"],
        }
        names = db.chat_image_names(row["image_path"])
        if names:
            # `image_url` — первое фото, как до нескольких фото (старые сборки
            # приложения читают только его); `image_urls` — все по порядку.
            user_message["image_url"] = f"/ai/history/{row['id']}/image"
            user_message["image_urls"] = [user_message["image_url"]] + [
                f"/ai/history/{row['id']}/image/{index}" for index in range(1, len(names))
            ]
        messages.append(user_message)
        messages.append({"role": "assistant", "text": row["answer"], "created_at": row["created_at"]})
    return messages


async def get_history_image(request: Request) -> Any:
    """Само вложение (фото к вопросу или кадр-превью видео) байтами — тот же
    приём, что и у своего фото упражнения (api_v1_media.get_exercise_photo):
    приватный файл, Bearer-токен обязателен, отдаём владельцу хода, а не по
    голому имени файла.

    `turn_id`, а не имя файла в URL: имя ничего не говорит о владельце, а
    db.get_ai_conversation_turn проверяет telegram_id хода против токена —
    чужой id (угаданный или подсмотренный) получает тот же 404, что и
    отсутствующий вовсе."""
    user_id = await common.authed_user_id(request)
    turn_id = int(request.path_params["turn_id"])
    # `/image` — первое фото хода, `/image/{index}` — остальные (до
    # MAX_PHOTOS_PER_QUESTION фото к вопросу, см. `image_urls` в истории).
    index = int(request.path_params.get("index", 0))
    turn = await db.get_ai_conversation_turn(user_id, turn_id)
    names = db.chat_image_names(turn["image_path"]) if turn is not None else []
    if not 0 <= index < len(names):
        raise ApiError(404, "not_found", "no image for this turn")
    path = chat_attachments.path_for(names[index])
    if path is None:
        raise ApiError(404, "not_found", "no image for this turn")

    ext = os.path.splitext(path)[1].lower()
    content_type = _IMAGE_CONTENT_TYPES.get(ext, "application/octet-stream")
    # Та же логика кэша, что и у своего фото упражнения: приватное и может
    # смениться никогда (вложение хода не переписывается), но `immutable`
    # всё равно ни к чему — снесённый вместе с вытесненным ходом файл потом
    # должен запрашиваться заново, а не отдаваться из кэша браузера как 200.
    return FileResponse(path, media_type=content_type, headers={"Cache-Control": "private, max-age=0, must-revalidate"})


async def delete_history(request: Request) -> JSONResponse:
    """«Начать разговор заново» — без него испорченный контекст (модель
    зацепилась не за то в старом ходу) нечем починить. Заодно сбрасывает
    черновик программы и активный опросник — они разговору не переживают
    (тот же приём, что и в боте, где state.clear() после «в меню» убирает и
    ai_history, и ai_program_draft/ai_setup разом).

    DELETE, но ходы больше не стираются: разговор уезжает в архив на чтение
    (см. db.start_new_ai_conversation и GET /ai/conversations). Для клиента
    контракт прежний — `{"cleared": true}`, и следующий `GET /ai/history`
    пуст, — а глагол остался DELETE, чтобы не ломать уже выпущенные версии
    приложения ради переименования.
    """
    user_id = await common.authed_user_id(request)
    await db.start_new_ai_conversation(user_id)
    await db.clear_ai_program_draft(user_id)
    await db.clear_ai_setup_state(user_id)
    # И кнопки отката: ходов, под которыми они висели, на экране больше нет, а
    # тихо живущий ключ к «удалить вес» — это отмена, которую уже нечем
    # осознанно вызвать (в боте state.clear() уносит ai_undo ровно так же).
    await db.clear_ai_undo_actions(user_id)
    return JSONResponse({"cleared": True})


async def discuss_workout(request: Request) -> JSONResponse:
    """«Обсудить с тренером» под комментарием AI-тренера к тренировке
    (приложение: итоги и карточка тренировки). Тело `{"workout_id": N}`.

    Заводит новый разговор — как «начать заново» (delete_history), прошлый
    уезжает в архив — и кладёт в него первым ходом сам разбор: видимая
    реплика человека «Обсудим тренировку 28 сентября», ответ тренера —
    комментарий к ней. Модели в этом ходу уходит та же карточка тренировки,
    по которой разбор писался (ai_trainer.workout_card_for_model), так что
    следующий вопрос («а насколько сбросить верхний подход?») видит и
    подходы, и сам разбор. Модель здесь не зовётся — ни квоты, ни денег, ни
    согласия: наружу ничего не уходит, согласие проверит первый вопрос.

    Ответ — `{"conversation_id": N}`; сам разговор приложение перечитывает
    обычным GET /ai/history.

    * чужая или несуществующая тренировка — 404 `not_found`;
    * у тренировки нет комментария — 409 `no_ai_comment`: обсуждать нечего,
      и кнопки под пустым блоком у клиента нет.
    """
    user_id, user = await common.authed_user(request)
    body = await common.json_body(request)
    workout_id = common.require(body, "workout_id", int)
    workout = await db.get_workout(workout_id)
    if workout is None or workout["user_id"] != user_id:
        raise ApiError(404, "not_found", "workout not found")
    comment = workout["ai_comment"]
    if not comment:
        raise ApiError(409, "no_ai_comment", "workout has no ai comment")

    lang = user["lang"] or i18n.DEFAULT_LANG
    with i18n.use_lang(lang):
        started_at = dt.datetime.fromisoformat(workout["started_at"])
        day = formatting.format_day_month_ru(started_at.date(), today=timeutil.user_today(user))
        question = i18n.t("ai.discuss.question", date=day)
        card_text = await ai_trainer.workout_card_for_model(user, workout)

    conversation_id = await db.start_new_ai_conversation(user_id)
    await db.clear_ai_program_draft(user_id)
    await db.clear_ai_setup_state(user_id)
    await db.clear_ai_undo_actions(user_id)
    wire = [
        {"role": "user", "content": f"{question}\n\n{card_text}"},
        {"role": "assistant", "content": comment},
    ]
    await db.add_ai_conversation_turn(user_id, question, comment, wire)
    return JSONResponse({"conversation_id": conversation_id})


def _conversation_json(row: Any) -> dict[str, Any]:
    """Одна строка списка разговоров. `title` — первый вопрос человека,
    обрезанный: своего имени у разговора нет, а просить модель придумать его —
    платный вызов на каждое открытие списка."""
    title = ai_setup_flow.visible_user_text(row["first_question"] or "").strip().replace("\n", " ")
    if len(title) > CONVERSATION_TITLE_CHARS:
        title = title[: CONVERSATION_TITLE_CHARS - 1].rstrip() + "…"
    return {
        "id": row["conversation_id"],
        "title": title,
        "turns": row["turns"],
        "started_at": row["started_at"],
        "last_at": row["last_at"],
    }


async def list_conversations(request: Request) -> JSONResponse:
    """Прошлые разговоры с тренером — то, что раньше стиралось насовсем.

    `current` — номер разговора, который открыт в чате прямо сейчас: он тоже
    есть в списке (он же самый свежий), и клиенту нужно знать, какую строку не
    открывать архивом, а показывать как текущую.
    """
    user_id = await common.authed_user_id(request)
    limit = common.query_int(request, "limit", 30, minimum=1, maximum=100)
    before_id = common.query_int(request, "before_id", 0, minimum=0)
    rows = await db.list_ai_conversations(
        user_id, limit=limit, before_id=before_id or None
    )
    return JSONResponse({
        "conversations": [_conversation_json(row) for row in rows],
        "current": await db.current_ai_conversation_id(user_id),
    })


async def get_conversation(request: Request) -> JSONResponse:
    """Один разговор целиком — та же форма, что у `GET /ai/history`, чтобы
    клиент рисовал архив тем же кодом, что и живой чат.

    Только чтение: продолжить архивный разговор нельзя (`POST /ai/ask` всегда
    пишет в текущий), и wire-снимок у него уже обнулён — см.
    db.start_new_ai_conversation. Пустой ответ вместо 404 у несуществующего
    или чужого номера — тот же приём, что и везде в `/v1`: чужой номер ничем
    не отличается от номера, под которым ничего нет.
    """
    user_id = await common.authed_user_id(request)
    conversation_id = int(request.path_params["conversation_id"])
    turns = await db.get_ai_conversation(user_id, conversation_id)
    return JSONResponse({"messages": _history_messages(turns)})


async def activate_conversation(request: Request) -> JSONResponse:
    """«Продолжить разговор» из архива: архивный разговор снова текущий, а
    прежний текущий уезжает в архив (как в `DELETE /ai/history`, вместе с
    черновиком программы, опросником и кнопками отката).

    Ответ — `{"messages": [...]}`, та же форма, что у `GET /ai/history`. Чужой
    или несуществующий номер — 404 `not_found` (в отличие от GET, здесь нельзя
    молча вернуть пустое: клиент решил бы, что продолжил разговор). Уже
    текущий — 200 без изменений. Сохранённая история не переписывается: см.
    db.activate_ai_conversation.
    """
    user_id = await common.authed_user_id(request)
    conversation_id = int(request.path_params["conversation_id"])
    current = await db.current_ai_conversation_id(user_id)
    leaving = await db.get_coach_client_chat(user_id, current)
    if not await db.activate_ai_conversation(user_id, conversation_id):
        raise ApiError(404, "not_found", "conversation not found")
    if current != conversation_id and await db.get_coach_client_chat(user_id, conversation_id) is not None:
        # Разговор про атлета вернули из архива — «Выйти» должно вести в тот
        # свой разговор, что был открыт сейчас (или в который вёл прежний
        # разговор про атлета), а не в давний.
        back = int(leaving["return_conversation_id"]) if leaving is not None else current
        await db.set_coach_client_chat_return(user_id, conversation_id, back)
    if current != conversation_id:
        await db.clear_ai_program_draft(user_id)
        await db.clear_ai_setup_state(user_id)
        await db.clear_ai_undo_actions(user_id)
    turns = await db.get_ai_conversation_history(user_id)
    return JSONResponse({"messages": _history_messages(turns), "subject": await _subject_json(user_id)})


async def start_coach_client(request: Request) -> JSONResponse:
    """«Составить с AI-тренером» в «Назначить программу» у тренера: тот же чат
    AI-тренера, но про атлета (coach_program_ai). Тело `{"client_id": N}`.

    Заводит отдельный разговор: свой текущий разговор тренера не
    архивируется и не переписывается (`db.start_coach_client_conversation`),
    «Выйти» (`POST /ai/conversations/coach-client/exit`) вернёт его как был —
    с тем же префиксом в кэше модели. Черновик программы, опросник и откаты
    своего разговора разговору про атлета не переживают — как при любой смене
    разговора. Модель тут не зовётся: ни квоты, ни денег.

    Ответ 201 — `{"conversation_id", "subject": {"client_id", "name"}}`; ленту
    приложение перечитывает обычным GET /ai/history (там тот же `subject`).

    * не тренер — 403 `not_a_coach`;
    * чужой или несуществующий атлет — 404 `not_linked`;
    * атлет не разрешил AI — 409 `client_no_ai_consent`: собирать по его
      дневнику нельзя, и чат даже не открываем;
    * идёт ход тренера — 429 `busy`.
    """
    user_id = await common.authed_user_id(request)
    body = await common.json_body(request)
    client_id = common.require(body, "client_id", int)
    if await db.get_coach_profile(user_id) is None:
        raise ApiError(403, "not_a_coach", "coach profile is required")
    try:
        subject = await coach_program_ai.open_chat(user_id, client_id)
    except coach_program_ai.ModeError as exc:
        raise _mode_error(exc) from exc
    if user_id in _busy:
        raise ApiError(429, "busy", "another request is in flight")
    conversation_id = await db.start_coach_client_conversation(user_id, client_id)
    await db.clear_ai_program_draft(user_id)
    await db.clear_ai_setup_state(user_id)
    await db.clear_ai_undo_actions(user_id)
    return JSONResponse(
        {"conversation_id": conversation_id, "subject": subject.as_json()}, status_code=201,
    )


async def exit_coach_client(request: Request) -> JSONResponse:
    """«Выйти» из программы атлету — в свой разговор тренера, тот самый, что
    был открыт до входа, с нетронутой историей. Разговор про атлета уезжает в
    архив (открыть его оттуда — и режим вернётся). Режима нет — 200 без
    изменений. Ответ — `{"conversation_id"}` текущего разговора; ленту
    приложение перечитывает GET /ai/history."""
    user_id = await common.authed_user_id(request)
    if user_id in _busy:
        raise ApiError(429, "busy", "another request is in flight")
    back = await db.exit_coach_client_conversation(user_id)
    if back is not None:
        await db.clear_ai_program_draft(user_id)
        await db.clear_ai_setup_state(user_id)
        await db.clear_ai_undo_actions(user_id)
    return JSONResponse({"conversation_id": await db.current_ai_conversation_id(user_id)})


async def get_thinking(request: Request) -> JSONResponse:
    """Фразы для плейсхолдера «тренер думает», пока клиент ждёт `/ai/ask`.

    В боте эти фразы крутятся в placeholder-сообщении (handlers/ai_trainer.py,
    `_RunningDisplay.cycle_idle`), а приложение показывало статичное «тренер
    печатает…» — и на длинном вопросе с tool-calls это выглядело зависшим.

    Тему угадываем здесь же (`running_texts.classify` через `pool_for`), а не на
    клиенте: стемы тем живут в одном месте и правятся вместе с пулами, дублировать
    их в приложении значило бы разъехаться с ботом на первой же новой теме. Отдаём
    ВЕСЬ пул темы в порядке каталога и интервал — тасует и крутит клиент сам,
    каждый запрос к модели не стоит отдельного похода за фразой.

    Язык — как у остальных ручек модуля: из users.lang под `i18n.use_lang`, а не
    из языка самого вопроса и не из Accept-Language (вопрос может быть на любом
    языке, плейсхолдер должен звучать на языке интерфейса — см. докстринг
    running_texts.pool_for).
    """
    user_id = await common.authed_user_id(request)
    question = request.query_params.get("q") or ""
    user = await db.get_user(user_id)
    lang = user["lang"] if user is not None else "ru"

    # classify язык не смотрит (стемы обоих языков в одном списке), а pool_for —
    # смотрит, отсюда и use_lang вокруг него.
    topic = running_texts.classify(question)
    with i18n.use_lang(lang):
        texts = running_texts.pool_for(question)

    return JSONResponse({
        "topic": topic,
        "texts": texts,
        "interval_seconds": running_texts.RUNNING_INTERVAL,
    })


routes = [
    Route("/ai/limits", get_limits, methods=["GET"]),
    Route("/ai/model", set_ai_model, methods=["PATCH"]),
    Route("/ai/ask", _drain_aware(ask_question), methods=["POST"]),
    Route("/ai/voice", _drain_aware(transcribe_voice), methods=["POST"]),
    Route("/ai/video", _drain_aware(ask_video), methods=["POST"]),
    Route("/ai/questions/answer", _drain_aware(answer_setup_question), methods=["POST"]),
    Route("/ai/program/save", save_program, methods=["POST"]),
    Route("/ai/program/train", train_from_draft, methods=["POST"]),
    Route("/ai/undo", undo_action, methods=["POST"]),
    Route("/ai/pending", get_pending_state, methods=["GET"]),
    Route("/ai/conversations", list_conversations, methods=["GET"]),
    Route("/ai/conversations/workout", discuss_workout, methods=["POST"]),
    Route("/ai/conversations/coach-client", start_coach_client, methods=["POST"]),
    Route("/ai/conversations/coach-client/exit", exit_coach_client, methods=["POST"]),
    Route("/ai/conversations/{conversation_id:int}", get_conversation, methods=["GET"]),
    Route("/ai/conversations/{conversation_id:int}/activate", activate_conversation, methods=["POST"]),
    Route("/ai/history", get_history, methods=["GET"]),
    Route("/ai/history", delete_history, methods=["DELETE"]),
    Route("/ai/history/{turn_id:int}/image", get_history_image, methods=["GET"]),
    Route("/ai/history/{turn_id:int}/image/{index:int}", get_history_image, methods=["GET"]),
    Route("/ai/thinking", get_thinking, methods=["GET"]),
]
