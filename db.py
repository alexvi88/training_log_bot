"""SQLite data access layer.

Single shared connection guarded by a write lock — a personal-bot's write
volume never justifies a real connection pool, and since aiosqlite already
funnels every statement through one dedicated worker thread, there's never
more than one query in flight regardless of journal mode. Journal mode is
WAL, not the default rollback journal: in DELETE mode every commit creates
and deletes a journal file (two metadata writes) and the writer blocks
readers — on a single connection that means one INSERT stalls every read
until it commits. Measured on a file-backed DB, 200 commits: 3.96ms →
2.29ms (−42%) after switching. WAL needs the filesystem to support
shared-memory mmap for its -wal/-shm files, which mounted persistent-disk
volumes (e.g. Amvera's persistenceMount) can refuse with a sporadic "disk
I/O error" — init_db() below retries the PRAGMA a couple of times and falls
back to the rollback journal rather than crashing startup if the mount
keeps refusing it.
"""

import asyncio
import datetime as dt
import json
import logging
import os
import secrets
import sqlite3
import time
import uuid
from contextlib import suppress
from typing import Any, Iterable, Optional

import aiosqlite

import analytics
import config
import exercise_descriptions
import exercise_photos
import i18n
import lifecycle_events
import review_watch
import search_terms
from seed_data import (
    ABS_GROUP_NAME,
    BODYWEIGHT_TEMPLATES,
    CARDIO_GROUP_NAME,
    CARDIO_TEMPLATES,
    EXERCISE_TEMPLATES,
    LEGACY_EXERCISE_NAMES,
    LEGACY_PROGRAM_TEXTS,
    MEASURE_CARDIO,
    MUSCLE_GROUP_PRESETS,
    OTHER_GROUP_NAME,
    PROGRAM_BY_KEY,
    _fold_identity,
    canonical_exercise_name,
    canonical_muscle_group_name,
    catalog_popularity,
    exercise_is_reps_only,
    is_catalog_hidden,
    legacy_exercise_names,
    legacy_program_texts,
    localized_exercise_name,
    localized_program_day_name,
    localized_program_description,
    localized_program_name,
    localized_target,
    progression_kind,
    relocalized_target,
    weighted_variant_for,
)

logger = logging.getLogger(__name__)

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    telegram_id INTEGER PRIMARY KEY,
    username TEXT,
    created_at TEXT NOT NULL,
    unit TEXT NOT NULL DEFAULT 'kg',
    e1rm_formula TEXT NOT NULL DEFAULT 'epley',
    show_extra_stats INTEGER NOT NULL DEFAULT 1,
    pushes_enabled INTEGER NOT NULL DEFAULT 1,
    reply_keyboard_version INTEGER NOT NULL DEFAULT 0,
    -- На каком языке подписи нижней клавиатуры, отправленной в этот чат.
    -- NULL — отправлена раньше, чем язык начали запоминать: тогда она была
    -- русской (единственный язык бота до локализации). Разошёлся с `lang` —
    -- RefreshPersistentMenuMiddleware (main.py) перешлёт клавиатуру.
    reply_keyboard_lang TEXT,
    -- «Присылать комментарий тренера сразу после тренировки» — согласие на
    -- автоматический платный вызов модели после каждого финиша. С 2026-10
    -- новичку он ВЫКЛЮЧЕН (решение владельца): комментарий по умолчанию — по
    -- кнопке «🤖 Комментарий AI-тренера» под итогами, а кто хочет, чтобы он
    -- приходил сам, включает тумблер в настройках. Новая запись всё равно пишет
    -- 0 явно (get_or_create_user, create_app_only_user): у живой базы DEFAULT
    -- колонки тот, с которым её когда-то добавили, — ALTER TABLE в SQLite его
    -- не меняет. Старые записи выключены один раз миграцией v14
    -- (_turn_off_ai_comments_for_everyone, решение владельца): «ни разу не
    -- открывал настройку» и «включил сам» в базе неотличимы, так что выключено
    -- у всех; кто включит снова — тому рестарт его не выключит.
    ai_comments_enabled INTEGER NOT NULL DEFAULT 0,
    progression_hint_enabled INTEGER NOT NULL DEFAULT 1,
    -- «Тренировки клиентов» — живому тренеру сообщение, когда его клиент
    -- закончил тренировку (coach_notify.deliver_client_workout). Включено по
    -- умолчанию; у атлета без клиентов ни на что не влияет.
    client_workout_pushes_enabled INTEGER NOT NULL DEFAULT 1,
    -- «🖼 Картинки упражнений» в настройках бота: 'drawing' — рисунок с нашим
    -- тренером, 'photo' — стоковое фото (exercise_media.IMAGE_STYLES).
    exercise_images TEXT NOT NULL DEFAULT 'drawing',
    -- Диапазон повторов для подсказки «Цель» (analytics.REP_RANGE_PRESETS).
    -- NULL у обоих — 5–12 по умолчанию; пишутся только парой.
    rep_range_min INTEGER,
    rep_range_max INTEGER,
    tz_offset INTEGER NOT NULL DEFAULT 0,
    -- Язык интерфейса. Дефолт 'ru' — вся живая база русскоязычная, угадывать
    -- язык молча нельзя (см. set_user_lang).
    lang TEXT NOT NULL DEFAULT 'ru',
    -- Тренировочный профиль. Ровно те пять вводных, которые AI-тренер и так
    -- спрашивает перед сборкой программы (см. ai_trainer._system_prompt) — но
    -- раньше они жили только в переписке, и на следующий раз он спрашивал их
    -- заново. Всё nullable: профиль заполняется по кусочкам, из разговора или
    -- из настроек, и «не знаю» — нормальный ответ. `equipment` — JSON-список.
    experience TEXT,
    goal TEXT,
    days_per_week INTEGER,
    equipment TEXT,
    limitations TEXT,
    -- Последние ответы кнопками на опросник перед программой (ai_setup_flow):
    -- JSON {слот: {"v": ключ варианта, "at": дата}} — ключ, а не подпись, так
    -- что смена языка ничего не ломает. Это не молчаливый ответ: в следующий
    -- раз тренер называет их одной строкой и просит «так или поправишь»
    -- (ai_setup_flow.known_inputs), старше config.SETUP_MEMORY_DAYS — не
    -- предлагает вовсе.
    setup_memory TEXT,
    -- Когда тренер в последний раз показывал человеку, что из этого помнит
    -- (см. handlers.ai_trainer._memory_reminder). В FSM этой отметке не место:
    -- /start чистит состояние целиком, кроме трёх AI-ключей, и напоминание
    -- вылезало бы на каждый заход в диалог вместо раза в неделю.
    profile_shown_on TEXT,
    -- Сколько подходов человек набрал ТЕКСТОМ за всю жизнь — считаем, только
    -- чтобы поймать момент «третий подход», и подсказать про голосовой ввод
    -- один раз (voice_hint_shown, см. handlers.workout._maybe_show_voice_hint).
    -- Голосом залогированные подходы сюда не идут: они уже нашли эту кнопку.
    manual_sets_typed INTEGER NOT NULL DEFAULT 0,
    voice_hint_shown INTEGER NOT NULL DEFAULT 0,
    -- Ставил ли человек пояс сам, в настройках (см. handlers.settings.
    -- settings_timezone_set) — независимо от значения tz_offset, которое у
    -- нового атлета и так не ноль (см. config.DEFAULT_TZ_OFFSET). Одноразовая
    -- подсказка под первым пушем (engagement._deliver) не должна лезть к тем,
    -- кто пояс уже выбрал.
    tz_set_by_user INTEGER NOT NULL DEFAULT 0,
    tz_push_hint_shown INTEGER NOT NULL DEFAULT 0,
    -- Одноразовая подсказка под первым ответом AI-тренера: он не только
    -- отвечает, но и умеет сам записать вес, завести упражнение, посчитать еду
    -- (см. handlers.ai_trainer.ACTIONS_HINT_TEXT). Один раз за жизнь аккаунта —
    -- дальше молчим: занос данных через модель платный, промоутить его нельзя.
    ai_actions_hint_shown INTEGER NOT NULL DEFAULT 0,
    -- 0 у аккаунта, заведённого в приложении через Sign in with Apple без
    -- кода из бота (см. create_app_only_user) — у него telegram_id
    -- синтетический отрицательный, а не настоящий чат, и всему коду,
    -- который иначе попытался бы написать человеку в Telegram (пуши,
    -- рассылки, admin_tasks), нужно это проверять. 1 — обычный путь и
    -- дефолт для всех, кто пришёл через бота: там telegram_id всегда
    -- настоящий с первой же строки.
    telegram_linked INTEGER NOT NULL DEFAULT 1,
    -- Номер ТЕКУЩЕГО разговора с тренером в приложении (см. ai_conversation_turns
    -- и api_v1_ai.py). «Новый разговор» не стирает ходы, а увеличивает этот
    -- номер: старый разговор остаётся лежать архивом, который можно
    -- перечитать, но нельзя продолжить. Указатель нужен именно колонкой, а не
    -- MAX(conversation_id) по ходам: сразу после «нового разговора» строк у
    -- него ещё нет вовсе, а номер уже занят.
    ai_conversation_id INTEGER NOT NULL DEFAULT 1,
    -- Когда человек в приложении разрешил передавать свои данные стороннему AI
    -- (App Store Review Guideline 5.1.2(i): раскрыть, что уходит модели, и
    -- спросить до передачи). NULL — не разрешал или отозвал в настройках.
    -- Бот в Telegram эту колонку не читает: там согласия никто не спрашивал,
    -- и ставить его задним числом всем, кто пришёл через бота, было бы
    -- неправдой. Пишет только PATCH /v1/settings (`ai_consent`).
    ai_consent_at TEXT,
    -- Записывал ли человек подход с экрана блокировки (кнопки Live Activity
    -- или виджет в iOS-приложении). Флаг односторонний: ставит только
    -- PATCH /v1/settings (`lock_screen_used: true`), назад не снимается.
    -- Приложение по нему не показывает карточку «Записывай с экрана
    -- блокировки» после переустановки и на новом телефоне.
    lock_screen_used INTEGER NOT NULL DEFAULT 0,
    -- Когда человек впервые вошёл в iOS-приложение (выдача токена /v1,
    -- issue_api_token). Ставится один раз и не снимается выходом: «Уведомления»
    -- в приложении (таблица inbox) копятся только у тех, у кого приложение
    -- было хоть раз, — тот, кто живёт только в Telegram, и так видит каждый
    -- пуш в чате с ботом (см. inbox.py).
    app_since TEXT,
    -- Когда уходил iOS-пуш «Как тебе дневник?» (engagement.feedback_push_due),
    -- naive UTC. NULL — ни разу. Колонкой, а не только строкой в `pushes`:
    -- те чистятся через admin_tasks.PUSH_RETENTION_DAYS, а интервал в два месяца должен
    -- пережить и чистку, и перезапуск.
    feedback_push_at TEXT,
    -- Имя из профиля Telegram (`from_user.first_name`), как его прислал
    -- последний апдейт; NULL — Telegram у аккаунта нет или он ещё не писал
    -- боту после появления колонки. Пишет только SetUserLanguageMiddleware
    -- (main.py). Нужно одному: заранее вписать имя на приглашении тренера
    -- (api_v1_coach.suggested_client_name), чтобы атлет не набирал его сам.
    first_name TEXT,
    -- Бывший выбор модели тренера ('luna' или NULL = grok) у своих аккаунтов.
    -- Выбора больше нет (модель одна — Luna), колонку никто не читает и не
    -- пишет; не удалена, потому что миграции только добавляют.
    ai_model TEXT,
    -- Пол атлета: 'male', 'female' или NULL — не выбран. Ставит только сам
    -- человек (настройки бота, «Пол» в приложении, онбординг приложения), и
    -- только через set_user_gender. Тренер знает его, только когда он выбран,
    -- и никогда не угадывает по имени или данным (ai_trainer._profile_block).
    -- Приложение рисует по нему фигуру «ТЫ» в сцене зала.
    gender TEXT,
    -- Самая большая веха (дней с первой тренировки: 7, 30, 90, 180, 365), о
    -- которой ушёл iOS-пуш «смотри, как ты вырос» (engagement.you_video_
    -- milestone). 0 — ни одной. Колонкой, а не строкой в `pushes`: те чистятся
    -- через admin_tasks.PUSH_RETENTION_DAYS, а «каждая веха — один раз»
    -- должно пережить и чистку, и год до последней вехи.
    you_video_milestone INTEGER NOT NULL DEFAULT 0,
    -- Таймер отдыха в приложении (rest_defaults.py, PATCH /v1/settings):
    -- rest_alert — сигнал (локальное уведомление и вибрация), когда отдых
    -- вышел; rest_default_seconds — общая цель отдыха вместо авто-цели у
    -- упражнений без своей, NULL — авто по каждому упражнению.
    rest_alert INTEGER NOT NULL DEFAULT 1,
    rest_default_seconds INTEGER,
    -- Гостевой аккаунт приложения («Начать без аккаунта», POST /v1/auth/guest):
    -- app-only аккаунт без единой личности — ни Apple ID, ни Telegram. 1 —
    -- данные живут только под токеном этого телефона, пока человек не войдёт
    -- с Apple (api_v1.auth_apple с токеном гостя снимает флаг на том же
    -- user_id) или не привяжет Telegram (link_telegram_to_app_account).
    is_guest INTEGER NOT NULL DEFAULT 0,
    -- Случайный UUID установки приложения (заголовок X-Install-Id, тот же, что
    -- у воронки до входа funnel_events): последний, с которым атлет приходил в
    -- /v1. Склеивает шаги знакомства до входа с аккаунтом после. NULL — бот
    -- или старое приложение без заголовка.
    install_id TEXT
);

CREATE TABLE IF NOT EXISTS muscle_groups (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER,
    name TEXT NOT NULL,
    emoji TEXT,
    sort_order INTEGER NOT NULL DEFAULT 100,
    is_archived INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS exercises (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER,
    name TEXT NOT NULL,
    primary_group_id INTEGER,
    equipment TEXT,
    unilateral INTEGER NOT NULL DEFAULT 0,
    attachment TEXT,
    display_name TEXT NOT NULL,
    original_name TEXT,
    is_archived INTEGER NOT NULL DEFAULT 0,
    is_template INTEGER NOT NULL DEFAULT 0,
    notes TEXT,
    created_at TEXT NOT NULL,
    last_used_at TEXT,
    seeded_from_program INTEGER NOT NULL DEFAULT 0,
    -- Как в этом движении участвует собственный вес: 'none' (штанга, тренажёр),
    -- 'full' (подтягивания, брусья — вес тела и есть нагрузка, внешний
    -- добавляется) или 'assisted' (гравитрон, резина — внешний вычитается).
    -- `bodyweight_factor` — какая доля веса тела реально поднимается: у
    -- отжиманий от пола это около двух третей, у подтягиваний — всё.
    bodyweight_load TEXT NOT NULL DEFAULT 'none',
    bodyweight_factor REAL NOT NULL DEFAULT 1.0,
    -- Своё фото упражнения хранится ДВУМЯ колонками сразу, и обе нужны:
    -- file_id — ссылка внутрь Telegram (живёт ровно до смены токена бота,
    -- зато переотправка по ней бесплатна, и бот шлёт фото в чат именно так),
    -- path — имя файла в config.EXERCISE_PHOTO_DIR, наша единственная
    -- собственная копия и единственное, что умеет отдать REST `/v1`.
    -- Подробно — в докстринге exercise_photos.py.
    custom_photo_file_id TEXT,
    custom_photo_path TEXT,
    description TEXT,
    -- Упражнение, которое завёл импорт (import_batches.id): отмена этого
    -- импорта сносит его, если по нему не осталось других подходов.
    import_batch_id TEXT,
    -- Чьи демонстрации показывать копии («⧉ Сделать копию», copy_exercise):
    -- идентичность каталога упражнения-источника. Копия — своё упражнение
    -- атлета, `original_name` у неё NULL, чтобы дедуп, поиск по идентичности
    -- и импорт никогда не склеили её с источником; а картинки техники при
    -- этом остаются те же. Читает ТОЛЬКО exercise_media.media_key.
    media_from TEXT,
    -- 1 — атлет убрал картинки техники каталога (клип и кадры) у этого
    -- упражнения: при копировании «без картинок» или в правке. Идентичность и
    -- `media_from` не трогаются, так что «Вернуть картинки» — снова 0
    -- (exercise_media.media_hidden).
    media_hidden INTEGER NOT NULL DEFAULT 0,
    -- 1 — упражнение заведено «⧉ Сделать копию» (_insert_copy): нарочная
    -- вариация, «Похоже, это дубль» (exercise_duplicates) её не предлагает слить.
    is_copy INTEGER NOT NULL DEFAULT 0,
    -- Своя цель отдыха атлета у этого упражнения, секунды (PATCH
    -- /v1/exercises/{id}); NULL — общая цель атлета или авто (rest_defaults.py).
    rest_seconds INTEGER,
    -- Чем меряется подход: NULL — вес × повторы (обычное железо), 'cardio' —
    -- время и необязательная дистанция (sets.duration_sec/distance_m), без
    -- тоннажа, e1RM и рекордов (см. CARDIO_SET_SQL).
    measure TEXT,
    FOREIGN KEY (primary_group_id) REFERENCES muscle_groups (id)
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_exercises_user_name_ci
    ON exercises (user_id, LOWER(display_name)) WHERE is_template = 0;
CREATE INDEX IF NOT EXISTS idx_exercises_user_group ON exercises (user_id, primary_group_id);

CREATE TABLE IF NOT EXISTS workouts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    status TEXT NOT NULL DEFAULT 'active',
    note TEXT,
    source TEXT NOT NULL DEFAULT 'manual',
    ai_comment TEXT,
    routine_id INTEGER,
    program_id INTEGER,
    -- Название тренировки из чужого приложения («Push», «Вечерняя тренировка»)
    -- — Hevy и Strong зовут так сессию, и без него несколько тренировок за
    -- один день в истории неотличимы. У записанных в боте — NULL.
    title TEXT,
    -- Каким импортом заведена (import_batches.id): по нему «Отменить импорт»
    -- снимает ровно этот файл и ничего больше. NULL — не из импорта.
    import_batch_id TEXT,
    -- Когда живым тренерам атлета ушло «клиент закончил тренировку»
    -- (coach_notify.deliver_client_workout). Метка ставится один раз
    -- (claim_coach_workout_notice): повтор финиша, офлайн-повтор, повторное
    -- завершение той же тренировки второго сообщения не дают. NULL — не слали.
    coach_notified_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_workouts_user_status ON workouts (user_id, status);
-- Напоминание «Закрыть тренировку?» уже ушло (workout_autoclose.py): по
-- одному на тренировку, переживает рестарт процесса.
CREATE TABLE IF NOT EXISTS workout_finish_reminders (
    workout_id INTEGER PRIMARY KEY,
    sent_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS workout_blocks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    workout_id INTEGER NOT NULL,
    order_index INTEGER NOT NULL,
    type TEXT NOT NULL DEFAULT 'single',
    FOREIGN KEY (workout_id) REFERENCES workouts (id)
);
CREATE INDEX IF NOT EXISTS idx_blocks_workout ON workout_blocks (workout_id);

CREATE TABLE IF NOT EXISTS block_exercises (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    block_id INTEGER NOT NULL,
    exercise_id INTEGER NOT NULL,
    order_in_block INTEGER NOT NULL,
    FOREIGN KEY (block_id) REFERENCES workout_blocks (id),
    FOREIGN KEY (exercise_id) REFERENCES exercises (id)
);
CREATE INDEX IF NOT EXISTS idx_block_exercises_block ON block_exercises (block_id);
-- Одно упражнение не может стоять в блоке дважды. Без этого объединение дублей
-- вставляло вторую строку молча (db.merge_exercises), а суперсет с одним и тем
-- же движением в обеих половинах ломает и живой экран, и правку прошлой
-- тренировки. Второй рубеж — сама merge_exercises чистит коллизию до переноса.
-- Not created here: on an upgrade from an old on-disk DB, dupes from the merge
-- bug above may already exist, and CREATE UNIQUE INDEX would fail outright
-- before _migrate_schema gets a chance to run _dedupe_exercise_links.
-- _migrate_schema creates it right after that call.

-- A note ("!болит плечо", "new training scheme") is tied to one workout's
-- attempt at an exercise, not the exercise itself — it shouldn't resurface on
-- every later session, only on the session it was actually written for.
CREATE TABLE IF NOT EXISTS exercise_notes (
    workout_id INTEGER NOT NULL,
    exercise_id INTEGER NOT NULL,
    note TEXT NOT NULL,
    PRIMARY KEY (workout_id, exercise_id),
    FOREIGN KEY (workout_id) REFERENCES workouts (id),
    FOREIGN KEY (exercise_id) REFERENCES exercises (id)
);
CREATE INDEX IF NOT EXISTS idx_exercise_notes_exercise ON exercise_notes (exercise_id);

CREATE TABLE IF NOT EXISTS sets (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    block_id INTEGER NOT NULL,
    exercise_id INTEGER NOT NULL,
    round_index INTEGER NOT NULL,
    order_in_round INTEGER NOT NULL DEFAULT 0,
    weight REAL NOT NULL,
    reps INTEGER NOT NULL,
    rpe REAL,
    -- Сколько на самом деле поднято: внешний вес плюс доля собственного (см.
    -- exercises.bodyweight_load). Снимается в момент записи, потому что вес
    -- тела меняется, а подход — уже нет. NULL у строк, записанных до появления
    -- колонки: читатели берут COALESCE(load_weight, weight), поэтому старые
    -- данные считаются ровно как раньше.
    load_weight REAL,
    -- Кардио-подход (exercises.measure = 'cardio'): время в секундах и
    -- необязательная дистанция в метрах; weight и reps у него 0. NULL у
    -- обычного подхода — по `duration_sec IS NOT NULL` кардио и отличается
    -- от силового (CARDIO_SET_SQL).
    duration_sec INTEGER,
    distance_m REAL,
    created_at TEXT NOT NULL,
    FOREIGN KEY (block_id) REFERENCES workout_blocks (id),
    FOREIGN KEY (exercise_id) REFERENCES exercises (id)
);
CREATE INDEX IF NOT EXISTS idx_sets_exercise ON sets (exercise_id);
CREATE INDEX IF NOT EXISTS idx_sets_block ON sets (block_id);
-- По времени — для суточной сводки метрик (product_metrics): «кто записывал
-- подходы в эти сутки» без прохода по всей таблице.
CREATE INDEX IF NOT EXISTS idx_sets_created ON sets (created_at);

-- Идемпотентность записи подхода по HTTP: клиент присылает свой ключ попытки
-- (заведённый в момент нажатия кнопки, а не отправки — см. iOS PendingSet),
-- повтор с тем же ключом отдаёт уже записанный подход вместо второй вставки.
-- Отдельная таблица, а не колонка у sets: ключ — свойство ПОПЫТКИ записать,
-- а не самого подхода (у одной строки "100 8, 100 7" из log_sets_from_text
-- один ключ может покрывать сразу несколько подходов — отсюда position), и
-- у большинства строк sets ключа не будет вовсе (боту он не нужен, только
-- HTTP от приложения) — не раздувать самую частую таблицу колонкой, которая
-- почти всегда NULL. user_id — свой, а не через sets->block->workout: только
-- он даёт "уникально в пределах пользователя", а не глобально, одним индексом
-- на месте, без JOIN на каждую проверку.
-- Метки клиента (client_id), которые сервер привязал к УЖЕ шедшей тренировке с
-- другой меткой (начата на другом устройстве): без записи повтор старта с той
-- же меткой после закрытия той тренировки завёл бы вторую.
CREATE TABLE IF NOT EXISTS adopted_client_ids (
    user_id INTEGER NOT NULL,
    client_id TEXT NOT NULL,
    workout_id INTEGER NOT NULL,
    PRIMARY KEY (user_id, client_id)
);

CREATE TABLE IF NOT EXISTS set_write_attempts (
    user_id INTEGER NOT NULL,
    idempotency_key TEXT NOT NULL,
    position INTEGER NOT NULL DEFAULT 0,
    set_id INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (user_id, idempotency_key, position),
    FOREIGN KEY (set_id) REFERENCES sets (id)
);

-- sent_on is the recipient's *own* calendar date, which is what the
-- one-push-per-day rule is about; sent_at stays server time, for the admin log.
-- They disagree whenever the user's send hour falls on the other side of the
-- server's midnight — every American zone on a UTC server.
CREATE TABLE IF NOT EXISTS pushes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    telegram_id INTEGER NOT NULL,
    category TEXT NOT NULL,
    text TEXT NOT NULL,
    sent_at TEXT NOT NULL,
    sent_on TEXT,
    -- 'tg' — сообщение в Telegram реально ушло; NULL — запись-отметка без
    -- телеграмной отправки (app-only атлет, которому ушёл только APNs-баннер,
    -- или «этот анонс ему не нужен»). iOS-доставки сюда не пишутся — они
    -- событием push_sent (apns.send_alert, product_metrics).
    channel TEXT,
    -- id сообщения пуша в чате с ботом (только channel='tg'): по нему нажатие
    -- кнопки под пушем узнаётся как тап по пушу (product_metrics.record_tg_push_tap).
    tg_message_id INTEGER,
    -- первое нажатие кнопки под этим пушем; второе нажатие тапом не считается.
    tapped_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_pushes_sent_at ON pushes (sent_at);
CREATE INDEX IF NOT EXISTS idx_pushes_telegram_id ON pushes (telegram_id, sent_at);

-- «Уведомления» в приложении («Профиль» → «Уведомления», api_v1_inbox.py):
-- каждый пуш человеку с приложением ложится сюда строкой — и когда пуши
-- выключены, и когда APNs-токена нет, и когда доставка сорвалась. Пишет одно
-- место — inbox.deliver; Telegram и APNs одного события — одна строка.
--
-- Текст хранится готовым, на языке, на котором ушёл пуш (`lang`), а не ключом
-- каталога: у половины пушей параметры уже локализованы или свободны (звание,
-- «6 недель», имя упражнения, реплика тренера, ответ поддержки, AI-разбор
-- недели), и перерисовать их на другом языке нечем. Сменил язык — строки
-- прежнего языка `/v1/inbox` не отдаёт (тот же приём, что у weekly_digests):
-- в ответе /v1 не бывает чужого языка. `route` — JSON того же маршрута, что
-- `route` в APNs payload (push_ios). Срок — config.INBOX_RETENTION_DAYS.
CREATE TABLE IF NOT EXISTS inbox (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    category TEXT NOT NULL,
    title TEXT NOT NULL,
    body TEXT NOT NULL,
    route TEXT,
    lang TEXT NOT NULL,
    created_at TEXT NOT NULL,
    read_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_inbox_user ON inbox (user_id, id);
CREATE INDEX IF NOT EXISTS idx_inbox_created_at ON inbox (created_at);

-- Разовые релизные рассылки: где сейчас каждая (см. announcements.py).
-- status: preview — анонс показан админу и ждёт добра; approved — добро есть,
-- рассылка идёт или будет продолжена на следующем старте; declined — отклонена.
CREATE TABLE IF NOT EXISTS announcement_state (
    key TEXT PRIMARY KEY,
    status TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    -- Отпечаток текста, который админ видел на превью. Перепишут текст —
    -- отпечаток разойдётся, и анонс покажется на проверку заново: одобряли
    -- не эту редакцию (см. announcements.run_pending_announcements).
    text_hash TEXT
);

-- Разовые правки данных, которым нужен код поверх db (см. data_fixes.py):
-- строка появляется, только когда правка прошла целиком, — следующий старт
-- её не повторяет. PRAGMA user_version сюда не годится: те миграции идут
-- внутри init_db до старта бота, а эти — фоновой задачей после него.
CREATE TABLE IF NOT EXISTS data_fixes (
    name TEXT PRIMARY KEY,
    done_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS push_rotation (
    telegram_id INTEGER NOT NULL,
    category TEXT NOT NULL,
    bag TEXT NOT NULL,
    PRIMARY KEY (telegram_id, category)
);

CREATE TABLE IF NOT EXISTS ai_search_usage (
    telegram_id INTEGER NOT NULL,
    date TEXT NOT NULL,
    count INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (telegram_id, date)
);

-- Поиски всех пользователей за сутки. Отдельная таблица, а не SUM() по
-- ai_search_usage: там date — КАЛЕНДАРНЫЙ ДЕНЬ ПОЛЬЗОВАТЕЛЯ, у разных часовых
-- поясов он разный, и сумма по одной дате смешивала бы куски разных суток.
-- Здесь дата всегда UTC: глобальный потолок про наш счёт от провайдера, а он
-- живёт по UTC, а не по местному времени атлета.
CREATE TABLE IF NOT EXISTS ai_search_global_usage (
    date TEXT PRIMARY KEY,
    count INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS ai_question_usage (
    telegram_id INTEGER NOT NULL,
    date TEXT NOT NULL,
    count INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (telegram_id, date)
);

CREATE TABLE IF NOT EXISTS ai_video_usage (
    telegram_id INTEGER NOT NULL,
    date TEXT NOT NULL,
    count INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (telegram_id, date)
);

CREATE TABLE IF NOT EXISTS ai_food_usage (
    telegram_id INTEGER NOT NULL,
    date TEXT NOT NULL,
    count INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (telegram_id, date)
);

-- Счётчики новых видов лимита (голос, текстовый импорт): одна таблица с видом в
-- ключе вместо ai_<вид>_usage на каждый — новый платный шаг не должен тянуть за
-- собой ещё одну таблицу и правку слияния аккаунтов. Сутки — календарные
-- пользователя, как у остальных (db._quota_day).
CREATE TABLE IF NOT EXISTS ai_usage (
    telegram_id INTEGER NOT NULL,
    kind TEXT NOT NULL,
    date TEXT NOT NULL,
    count INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (telegram_id, kind, date)
);

-- «Понятно» на предупреждении о лимите (см. ai_limits.py): свои аккаунты видят
-- потолок первый раз за сутки и дальше в этот день проходят сквозь него. Строка,
-- а не флаг в памяти: перезапуск контейнера не должен показывать одно и то же
-- предупреждение заново — оно тем и ценно, что означает «сегодня это случилось
-- впервые».
CREATE TABLE IF NOT EXISTS ai_limit_ack (
    telegram_id INTEGER NOT NULL,
    kind TEXT NOT NULL,
    date TEXT NOT NULL,
    PRIMARY KEY (telegram_id, kind, date)
);

CREATE TABLE IF NOT EXISTS ai_chat_messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    telegram_id INTEGER NOT NULL,
    role TEXT NOT NULL,
    content TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_ai_chat_messages_user ON ai_chat_messages (telegram_id, id);

-- Персистентный аналог ai_history из aiogram FSM (handlers/ai_trainer.py) —
-- для /v1, у которого никакого FSM нет. Одна строка = один ход (вопрос →
-- финальный ответ), а не одно сообщение: wire-формат хода (см.
-- ai_trainer.ask's on_wire) — это не пара «вопрос-ответ», а целый список
-- сообщений модели вместе с её tool-calls и их результатами за этот ход, и
-- резать его на отдельные строки-сообщения означало бы либо дробить один
-- INSERT на десяток, либо хранить в одной строке кусок чужого хода — оба
-- варианта усложняют и трим, и чтение. wire_json хранит СНИМОК ходов целиком
-- (то, что on_wire отдал после этого хода — то есть весь префикс, что реально
-- уехал модели, уже нарезанный ai_trainer'ом ступенькой по символам, с
-- заметкой о выброшенном первым сообщением, см. ai_trainer._step_trimmed_history
-- и config.AI_WIRE_HISTORY_MAX_CHARS), а не дельту: чтобы отдать модели историю
-- для следующего вопроса, достаточно взять wire_json у последней строки
-- пользователя — им не нужно склеивать несколько строк. question/answer —
-- отдельно, обычным текстом: это то, что отдаёт GET /ai/history экрану чата,
-- и незачем заставлять клиента разбирать wire-формат с tool-calls ради двух
-- реплик, которые он и так должен показать.
-- image_path — вложение к ЭТОМУ вопросу для экрана чата (см. chat_attachments.py):
-- имя файла в config.AI_CHAT_MEDIA_DIR, само фото или кадр-превью присланного
-- видео (видео целиком не хранится — см. докстринг chat_attachments.py). NULL
-- у обычных текстовых вопросов и у ходов, записанных до этой колонки.
-- Несколько фото к одному вопросу (до api_v1_ai.MAX_PHOTOS_PER_QUESTION) —
-- JSON-списком имён; одно — голым именем, как было. Читать только через
-- chat_image_names, писать — через encode_chat_image_names.
CREATE TABLE IF NOT EXISTS ai_conversation_turns (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    telegram_id INTEGER NOT NULL,
    -- Какому разговору принадлежит ход (users.ai_conversation_id — номер
    -- текущего). Всё, что читается «для модели» и «для экрана чата»,
    -- фильтруется по текущему номеру; прошлые номера — архив только на
    -- чтение (GET /ai/conversations).
    conversation_id INTEGER NOT NULL DEFAULT 1,
    question TEXT NOT NULL,
    answer TEXT NOT NULL,
    wire_json TEXT NOT NULL,
    image_path TEXT,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_ai_conversation_turns_user ON ai_conversation_turns (telegram_id, id);
-- Индекс по (telegram_id, conversation_id, id) заводится НЕ здесь, а в
-- _migrate_schema, после ALTER TABLE, который добавляет conversation_id живой
-- базе. Здесь он ронял старт: CREATE TABLE IF NOT EXISTS у существующей
-- таблицы — no-op, колонки в ней ещё нет, а executescript идёт ДО миграций и
-- падает на индексе целиком (sqlite3.OperationalError: no such column).

-- Журнал ходов тренера для проверки качества ответов (админская /aichats,
-- см. ai_chat_log.py). Одна строка = один состоявшийся ход: что спросили, что
-- тренер ответил, какой моделью, какие инструменты звал и сколько это стоило.
-- Не wire-формат и не окно контекста: модель отсюда не читает ничего, и ни
-- бот (FSM ai_history), ни приложение (ai_conversation_turns) своей логики
-- разговора на эту таблицу не опирают — поэтому «новый разговор» и подрезка
-- окна до MAX_AI_CONVERSATION_TURNS её не трогают. source — 'bot' или 'app'.
-- tools — JSON-список имён инструментов (без аргументов и результатов).
-- Живёт config.AI_CONVERSATION_RETENTION_DAYS (prune_old_ai_turn_log в ночной
-- чистке), сносится вместе с аккаунтом (колонка telegram_id).
CREATE TABLE IF NOT EXISTS ai_turn_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    telegram_id INTEGER NOT NULL,
    source TEXT NOT NULL,
    question TEXT NOT NULL,
    answer TEXT NOT NULL,
    model TEXT,
    tools TEXT NOT NULL DEFAULT '[]',
    cost_usd REAL,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_ai_turn_log_user ON ai_turn_log (telegram_id, id);
CREATE INDEX IF NOT EXISTS idx_ai_turn_log_created ON ai_turn_log (created_at);

-- Черновик программы, предложенный тренером через /ai/ask (см. api_v1_ai.py),
-- и активный опросник перед его сборкой — HTTP-аналог того, что бот держит в
-- aiogram FSM (ai_program_draft/ai_setup). Один ряд на пользователя (PRIMARY
-- KEY = telegram_id, INSERT OR REPLACE при записи), ровно как в FSM: новое
-- предложение тренера затирает старое, а не копится рядом с ним.
CREATE TABLE IF NOT EXISTS ai_program_drafts (
    telegram_id INTEGER PRIMARY KEY,
    draft_id TEXT NOT NULL,
    draft_json TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS ai_setup_states (
    telegram_id INTEGER PRIMARY KEY,
    state_json TEXT NOT NULL,
    created_at TEXT NOT NULL
);

-- Откаты того, что тренер уже сделал («↩️ Отменить» под ответом, см.
-- ai_undo.py) — HTTP-аналог того, что бот держит в FSM (ai_undo/ai_undo_seq).
-- В FSM описание отката не влезало бы в callback_data (64 байта), здесь оно
-- просто лежит рядом с коротким ключом, который уезжает клиенту.
--
-- turn_id — ход (ai_conversation_turns.id), под ответом которого висит кнопка:
-- по нему GET /ai/pending восстанавливает кнопки после ухода с экрана, ровно
-- как черновик программы и вопрос опросника. Строка живёт до тапа, до
-- вытеснения более новыми (MAX_AI_UNDO_ACTIONS) или до «нового разговора»
-- (clear_ai_conversation_history зовётся вместе с clear_ai_undo_actions).
CREATE TABLE IF NOT EXISTS ai_undo_actions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    telegram_id INTEGER NOT NULL,
    turn_id INTEGER,
    key TEXT NOT NULL,
    label TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    UNIQUE (telegram_id, key)
);
CREATE INDEX IF NOT EXISTS idx_ai_undo_actions_user ON ai_undo_actions (telegram_id, id);

CREATE TABLE IF NOT EXISTS bodyweight_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    telegram_id INTEGER NOT NULL,
    weight REAL NOT NULL,
    logged_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_bodyweight_user ON bodyweight_logs (telegram_id, logged_at);

-- Дневник питания — бывший: функцию убрали целиком (бот, приложение, тренер,
-- MCP), в таблицу больше никто не пишет. Таблица и старые строки остаются:
-- миграции здесь только добавляют, записи уезжают в полную выгрузку
-- (full_export, food.csv) и стираются «Удалить аккаунт» вместе со всем
-- остальным. eaten_on — календарная дата пользователя, макросы nullable.
CREATE TABLE IF NOT EXISTS food_entries (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    telegram_id INTEGER NOT NULL,
    eaten_on TEXT NOT NULL,
    description TEXT NOT NULL,
    details TEXT,
    calories REAL,
    protein REAL,
    fat REAL,
    carbs REAL,
    photo_file_id TEXT,
    source TEXT NOT NULL DEFAULT 'text',
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_food_entries_user_day ON food_entries (telegram_id, eaten_on, id);

-- A share is a snapshot, not a live reference: the link keeps working if the
-- owner later edits or deletes the original, and the recipient never gets read
-- access to someone else's live rows. Payload is JSON (see handlers/sharing.py).
CREATE TABLE IF NOT EXISTS shared_items (
    token TEXT PRIMARY KEY,
    owner_id INTEGER NOT NULL,
    kind TEXT NOT NULL,
    payload TEXT NOT NULL,
    created_at TEXT NOT NULL,
    -- Сколько раз визитку забрали. Единственная обратная связь автору: отдал
    -- программу — и до сих пор не знал, взял её кто-нибудь или нет.
    taken_count INTEGER NOT NULL DEFAULT 0
);

-- A program is a named, ordered set of training days. It used to be nothing but
-- the string its days happened to share (routines.program_name), which meant
-- two programs with the same name *were* one program: renaming one onto another
-- merged them, adding the same catalog program twice piled duplicate days into
-- it, and the "handle" a screen was opened by had to be faked as MAX(routine.id).
-- Giving it a row of its own is what makes those states impossible rather than
-- merely unlikely — see _migrate_programs_from_names for the one-shot move.
--
-- `source` is where the program came from (manual|workout|catalog|ai|import) and
-- `source_ref` the detail worth keeping: the catalog key, or the @username who
-- shared it. Used for attribution on the program card, never for behaviour.
--
-- `description` — пара фраз о самой программе: кому она, по какой логике
-- собрана, за чем следить. До неё экран программы состоял из одних списков
-- упражнений, и зачем эта программа такая — не помнил никто, включая того, кто
-- её заказал у тренера. Пишется всеми четырьмя дверьми (каталог кладёт текст из
-- seed_data, AI-тренер — своё описание к предложению, импорт переносит чужое),
-- NULL у старых строк и у программ, собранных руками.
CREATE TABLE IF NOT EXISTS programs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    name TEXT NOT NULL,
    name_key TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    source TEXT NOT NULL DEFAULT 'manual',
    source_ref TEXT,
    description TEXT,
    deload_every_weeks INTEGER
);
-- The index is the point of the table: a name collision is now an error the
-- caller has to handle, not a silent merge.
--
-- It keys on `name_key` rather than LOWER(name) because SQLite's built-in
-- LOWER() only folds ASCII — «СПЛИТ» and «сплит» would sail straight past it,
-- and this bot's programs are named in Russian. `name_key` is the same string
-- run through Python's Unicode-aware str.lower() (see _program_key), so the
-- fold the index enforces is the fold find_program_by_name performs.
--
-- Not created here: on an upgrade from an old on-disk DB, this executescript
-- runs before _migrate_schema has a chance to ALTER TABLE ADD COLUMN name_key,
-- so an index referencing it here would fail with "no such column" on a table
-- that already exists without it. _migrate_schema creates it after the ALTER.

-- program_name is dead weight kept for one release so a rollback still reads:
-- the live answer to "which program is this day in" is the programs join (see
-- _ROUTINE_SELECT). day_order is the day's position — it used to be implied by
-- ascending id, which is why days could never be reordered.
CREATE TABLE IF NOT EXISTS routines (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    name TEXT NOT NULL,
    created_at TEXT NOT NULL,
    program_name TEXT,
    program_id INTEGER,
    day_order INTEGER NOT NULL DEFAULT 0,
    FOREIGN KEY (program_id) REFERENCES programs (id)
);
CREATE INDEX IF NOT EXISTS idx_routines_user ON routines (user_id);
-- Not created here for the same reason idx_programs_user_name isn't (see
-- above): program_id may not exist yet on an old on-disk DB at executescript
-- time. _migrate_schema creates it after ALTER TABLE ADD COLUMN program_id.

CREATE TABLE IF NOT EXISTS routine_exercises (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    routine_id INTEGER NOT NULL,
    exercise_id INTEGER NOT NULL,
    order_index INTEGER NOT NULL,
    target TEXT,
    progression TEXT,
    FOREIGN KEY (routine_id) REFERENCES routines (id),
    FOREIGN KEY (exercise_id) REFERENCES exercises (id)
);
CREATE INDEX IF NOT EXISTS idx_routine_exercises_routine ON routine_exercises (routine_id);
-- То же этажом выше: день программы не должен содержать одно упражнение дважды.
-- Not created here for the same reason idx_block_exercises_unique isn't (see
-- above): _migrate_schema creates it after _dedupe_exercise_links runs.

-- Результаты забегов мини-игр. Самих игр в боте больше нет (выпилены вместе
-- с game_server.py и /game), ни код, ни API таблицу не читают и не пишут;
-- схема оставлена, чтобы не заводить миграцию с DROP TABLE ради пустого
-- места и не терять накопленные забеги. Была: каждая завершённая
-- попытка одной строкой. game различает «Кач-Раннер» (рекорд — MAX(distance))
-- и «Кач-Отряд» (рекорд — MAX(score)); squad — только у отряда, максимальный
-- размер отряда за забег. game/squad добавлены миграцией в _migrate_schema —
-- новый CREATE TABLE тут только для БД с нуля, старые поднимает ALTER.
CREATE TABLE IF NOT EXISTS game_results (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    telegram_id INTEGER NOT NULL,
    game TEXT NOT NULL DEFAULT 'runner',
    distance INTEGER NOT NULL,
    score INTEGER NOT NULL,
    squad INTEGER NOT NULL DEFAULT 0,
    fighter TEXT,
    created_at TEXT NOT NULL
);
-- Не здесь: на старой БД (уже прошедшей это CREATE TABLE IF NOT EXISTS без
-- колонки game) индекс по ней упал бы раньше, чем ALTER TABLE в
-- _migrate_schema успеет её добавить — тот же порядок проблем, что и у
-- idx_programs_user_name/idx_routines_program выше. _migrate_schema создаёт
-- индекс сам, уже после ALTER, и для новой БД тоже (это не only-upgrade код).

-- Донат «Поддержать проект» (handlers/donate.py) — обычный invoice в XTR,
-- без выдачи чего-либо взамен. Ничего общего с будущим billing из PR #386:
-- отдельная маленькая таблица, а не переиспользование их star_payments.
--
-- charge_id — telegram_payment_charge_id, ключ идемпотентности: Telegram
-- умеет доставить successful_payment повторно (ретрай апдейта после
-- обрыва), и без UNIQUE один донат превратился бы в два ряда и две
-- благодарности.
CREATE TABLE IF NOT EXISTS donations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    charge_id TEXT NOT NULL UNIQUE,
    stars INTEGER NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_donations_created ON donations (created_at);

CREATE TABLE IF NOT EXISTS cost_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER,
    event_type TEXT NOT NULL,
    model TEXT,
    prompt_tokens INTEGER NOT NULL DEFAULT 0,
    completion_tokens INTEGER NOT NULL DEFAULT 0,
    -- Часть prompt_tokens, приехавшая из кэша (у OpenAI она в 10 раз дешевле
    -- обычного входа), и токены размышлений (у OpenAI уже внутри
    -- completion_tokens, у прежнего провайдера — отдельно, как выход). Без этих двух колонок дневной отчёт считал
    -- бы иначе, чем строка в логе, — то есть на один вопрос было бы два ответа.
    cached_tokens INTEGER NOT NULL DEFAULT 0,
    reasoning_tokens INTEGER NOT NULL DEFAULT 0,
    -- Кто фактически инициировал платный вызов: 'bot' (обычный экран/чат) или
    -- 'mcp' (внешний MCP-клиент с OAuth-токеном). Без этого расход от чужого
    -- клиента неотличим в /growth и ночном отчёте от обычной активности бота.
    source TEXT NOT NULL DEFAULT 'bot',
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_cost_events_created ON cost_events (created_at);

-- Сырой лог того, что человек делает в боте: каждое входящее сообщение и каждое
-- нажатие кнопки, одной строкой (см. activity_log.py). Всё остальное, что видит
-- админ — история, пуши, диалоги с AI — это результат: что записалось, что
-- отправилось. По результату не видно ни того, как человек к нему шёл, ни того,
-- что он написал впустую и бот не понял. Отсюда и таблица: она про путь, а не
-- про итог.
--
-- content — то, что реально введено: текст сообщения, подпись к фото или
-- человекочитаемая надпись нажатой кнопки, у голосового — его расшифровка
-- («🎤 голосовое: …», дописывается в ту же строку); ввод человека держит
-- жёсткий потолок activity_log.MAX_CONTENT_LEN, ответ тренера пишется целиком.
-- payload у кнопок — её callback_data, то есть чем нажатие было для бота.
-- Живёт не вечно: prune_old_user_events чистит по ACTIVITY_RETENTION_DAYS в том
-- же суточном джобе, что и cost_events.
-- source — откуда пришло действие: 'tg' (бот) или 'ios' (REST-слой /v1). Лента
-- одна на оба клиента, и без этой пометки «начал тренировку» из приложения
-- неотличимо от того же из бота.
CREATE TABLE IF NOT EXISTS user_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    telegram_id INTEGER NOT NULL,
    kind TEXT NOT NULL,
    content TEXT NOT NULL,
    payload TEXT,
    source TEXT NOT NULL DEFAULT 'tg',
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_user_events_user ON user_events (telegram_id, id);
CREATE INDEX IF NOT EXISTS idx_user_events_created ON user_events (created_at);

-- Воронка приложения ДО входа (api_v1_funnel.py): до какого шага онбординга
-- дошла установка. user_events для этого не годится — там telegram_id NOT
-- NULL, а до входа аккаунта ещё нет. install_id — случайный UUID, который
-- приложение само завело в UserDefaults: он ни с аккаунтом, ни с устройством
-- не связан и после входа никуда не пишется, адрес клиента не хранится.
-- Строка на пару (установка, шаг) — первое касание, повтор игнорируется
-- (UNIQUE ниже): так одна установка не может завести больше строк, чем
-- шагов в белом списке, сколько бы раз ни прислала. Живёт столько же, сколько
-- продуктовые события (ANALYTICS_RETENTION_DAYS, prune_old_funnel_events).
CREATE TABLE IF NOT EXISTS funnel_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    install_id TEXT NOT NULL,
    step TEXT NOT NULL,
    lang TEXT,
    created_at TEXT NOT NULL,
    UNIQUE (install_id, step)
);
CREATE INDEX IF NOT EXISTS idx_funnel_events_created ON funnel_events (created_at);

-- Посещения публичного сайта (seo_pages.py, site_stats.py): просмотр
-- страницы, клик по кнопке «в бота» или «в App Store», показ встроенного
-- калькулятора. Без cookies, без адреса клиента и без связи с аккаунтом:
-- страница, язык, домен источника (не полный адрес), вид устройства, имя
-- поискового робота, utm_source и куда вёл клик. Живёт столько же, сколько
-- продуктовые события (ANALYTICS_RETENTION_DAYS, prune_old_site_events).
-- kind: view — сервер отдал страницу (кому угодно), seen — маячок браузера
-- подтвердил показ (людьми считается он, SITE_HUMAN_SQL), click, embed.
-- ua_family — семейство User-Agent (site_stats.ua_family: «SeznamBot»,
-- «Chrome/120 Windows») у безымянных роботов и «компьютеров», не сам UA;
-- колонка добавлена миграцией (_migrate_schema), у старых строк NULL.
CREATE TABLE IF NOT EXISTS site_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL,
    page TEXT NOT NULL,
    lang TEXT,
    referrer TEXT NOT NULL,
    device TEXT NOT NULL,
    crawler TEXT,
    utm TEXT,
    target TEXT,
    created_at TEXT NOT NULL,
    ua_family TEXT
);
CREATE INDEX IF NOT EXISTS idx_site_events_created ON site_events (created_at);
CREATE INDEX IF NOT EXISTS idx_site_events_kind ON site_events (kind, created_at);

-- Обезличенные цифры «что пишут в дневник наши атлеты» на страницах техники
-- сайта (site_crowd.py): по строке на упражнение (идентичность каталога).
-- payload — уже округлённые числа, которые показывает страница (JSON, ни
-- одного id и ничего про отдельного человека: каждая цифра — минимум
-- site_crowd.K_MIN_USERS атлетов); changed_on — день, когда показанное
-- заметно изменилось, это и есть lastmod страницы. Хранится в базе, а не в
-- памяти: иначе каждый деплой сдвигал бы дату у всех страниц.
CREATE TABLE IF NOT EXISTS site_crowd_stats (
    identity TEXT PRIMARY KEY,
    payload TEXT NOT NULL,
    changed_on TEXT NOT NULL
);

-- «Место в зале» (crowd_standing.py): распределение лучших результатов
-- атлетов за 90 дней по упражнению каталога (идентичность), пересчёт раз в
-- сутки. payload — JSON с квантилями и гистограммой по когортам (все, мужчины,
-- женщины) и базам (абсолют, к весу тела): ни одного id, ни одного значения
-- отдельного человека, когорта меньше crowd_standing.K_MIN_USERS — только
-- число атлетов. computed_on — UTC-день пересчёта: деплой не пересчитывает
-- заново то, что уже посчитано сегодня.
CREATE TABLE IF NOT EXISTS crowd_standing_buckets (
    identity TEXT PRIMARY KEY,
    payload TEXT NOT NULL,
    computed_on TEXT NOT NULL
);

-- Продуктовая аналитика (analytics.py): события с постоянным машинным именем
-- и свойствами — то, по чему строятся графики. Не user_events: там лента для
-- чтения глазами (фраза, введённый текст), она меняется вместе с формулировками
-- и живёт месяц. Здесь — ни текста, который ввёл человек, ни id записей: только
-- имя события, короткие свойства из белого списка (экран, маршрут, категория
-- пуша), клиент и его версия. Живёт ANALYTICS_RETENTION_DAYS (13 месяцев —
-- год назад с запасом), при сносе аккаунта уходит вместе с ним (user_id).
CREATE TABLE IF NOT EXISTS analytics_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    event TEXT NOT NULL,
    props TEXT,
    platform TEXT NOT NULL,
    app_version TEXT,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_analytics_events_created ON analytics_events (created_at);
CREATE INDEX IF NOT EXISTS idx_analytics_events_event ON analytics_events (event, created_at);
-- Вехи «один раз на человека» (lifecycle_events.MILESTONES) проверяют, было ли
-- уже событие, — на каждом подходе; без индекса это скан всей таблицы.
CREATE INDEX IF NOT EXISTS idx_analytics_events_user_event ON analytics_events (user_id, event);

-- Суточная сводка метрик (analytics.rollup_day): строка на (сутки, метрика).
-- Только агрегаты, без людей — поэтому хранится всегда: сырые события уходят по
-- сроку, а ряд «активных за день» за два года должен остаться. Сутки — по
-- часам сервера (UTC), как created_at во всех таблицах.
CREATE TABLE IF NOT EXISTS daily_metrics (
    day TEXT NOT NULL,
    metric TEXT NOT NULL,
    value REAL NOT NULL,
    PRIMARY KEY (day, metric)
);

-- Разборы поведения за сутки (admin_tasks._send_behaviour_digest) — память
-- анализатора. Без неё каждое утро разбирается с чистого листа: одни и те же
-- гипотезы предлагаются заново, а «стало лучше или хуже, чем вчера» сказать
-- нечему. Строка на сутки, текст — тот, который админ и прочитал.
CREATE TABLE IF NOT EXISTS behaviour_digests (
    day TEXT PRIMARY KEY,
    text TEXT NOT NULL,
    created_at TEXT NOT NULL
);

-- Воскресный разбор недели от AI-тренера (engagement.build_daily_push, ветка
-- AI_WEEKLY) — тот же текст, что ушёл пушем в Telegram, чтобы экран «Итог
-- недели» в приложении (GET /v1/weekly-summary) показал его, не платя за
-- второй вызов модели. Строка на атлета и неделю (week_start — понедельник по
-- местным суткам атлета); lang — язык, на котором текст написан: сменил язык —
-- экран текст прячет, а не показывает чужой. Чистится по
-- WEEKLY_DIGEST_RETENTION_DAYS; при сносе аккаунта уходит вместе с ним
-- (колонка user_id — см. _user_scoped_tables).
CREATE TABLE IF NOT EXISTS weekly_digests (
    user_id INTEGER NOT NULL,
    week_start TEXT NOT NULL,
    lang TEXT NOT NULL,
    text TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (user_id, week_start)
);

-- Отчёты о сбоях iOS-приложения из MetricKit (api_v1_diagnostics.py): падения,
-- зависания, перерасход CPU и записи на диск. Строка на одну диагностику,
-- payload — её jsonRepresentation() от Apple как есть (стек адресами, без
-- данных атлета). user_id — NULL, если сбой пришёл до входа или токен не
-- подошёл: сбой на экране входа важнее всего, а привязать его не к кому.
-- app_version/build/os_version/device — того запуска, который упал (из
-- diagnosticMetaData), а не того, что прислал отчёт: Apple отдаёт его через
-- сутки, часто уже после обновления. Чистится по DIAGNOSTICS_RETENTION_DAYS в
-- суточном джобе, как cost_events; при сносе аккаунта уходит вместе с ним
-- (колонка user_id — см. _user_scoped_tables).
CREATE TABLE IF NOT EXISTS diagnostics (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at TEXT NOT NULL,
    user_id INTEGER,
    app_version TEXT,
    build TEXT,
    os_version TEXT,
    device TEXT,
    kind TEXT NOT NULL,
    payload TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_diagnostics_created ON diagnostics (created_at);

CREATE TABLE IF NOT EXISTS achievements (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    code TEXT NOT NULL,
    earned_at TEXT NOT NULL,
    -- Значок, который открыл импорт истории (import_batches.id): отмена
    -- импорта забирает его вместе с тренировками, которые его дали.
    import_batch_id TEXT,
    UNIQUE (user_id, code)
);
CREATE INDEX IF NOT EXISTS idx_achievements_user ON achievements (user_id);

-- Имя из чужого файла → своё упражнение атлета. Пишется, когда человек сам
-- выбрал, куда ложится незнакомое имя при импорте, и при ручном объединении
-- (старое имя → то, куда объединили). Резолвер импорта смотрит сюда первым:
-- повторный импорт того же файла после объединения не воскрешает старое имя.
-- folded_name — db._fold_exercise_name (регистр, ё=е, пробелы по краям).
CREATE TABLE IF NOT EXISTS exercise_aliases (
    user_id INTEGER NOT NULL,
    folded_name TEXT NOT NULL,
    exercise_id INTEGER NOT NULL,
    source TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (user_id, folded_name),
    FOREIGN KEY (exercise_id) REFERENCES exercises (id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_exercise_aliases_exercise ON exercise_aliases (exercise_id);

-- Один импорт истории (файл Hevy/Strong, свой CSV или заметки) — чтобы его
-- можно было отменить целиком: тренировки, подходы, заведённые им упражнения
-- и открытые им значки помечены этим id (import_batch_id). Отменить можно
-- config.IMPORT_UNDO_DAYS, строка живёт config.IMPORT_BATCH_RETENTION_DAYS.
CREATE TABLE IF NOT EXISTS import_batches (
    id TEXT PRIMARY KEY,
    user_id INTEGER NOT NULL,
    source TEXT NOT NULL,
    created_at TEXT NOT NULL,
    workouts INTEGER NOT NULL DEFAULT 0,
    sets INTEGER NOT NULL DEFAULT 0,
    undone_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_import_batches_user ON import_batches (user_id, created_at);

-- Журнал объединений упражнений: что именно переехало (id подходов, строк
-- блоков и дней программ, заметок) и карточка снесённого упражнения целиком
-- — ровно столько, чтобы «Разъединить» вернуло всё как было. Живёт
-- config.MERGE_JOURNAL_RETENTION_DAYS.
CREATE TABLE IF NOT EXISTS exercise_merges (
    id TEXT PRIMARY KEY,
    user_id INTEGER NOT NULL,
    keep_id INTEGER NOT NULL,
    drop_id INTEGER NOT NULL,
    payload TEXT NOT NULL,
    created_at TEXT NOT NULL,
    undone_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_exercise_merges_user ON exercise_merges (user_id, created_at);

-- «Спросить тренера, что это» (search_ask.py): ответ модели на запрос поиска,
-- которого нет в каталоге, — один на всех атлетов. Ключ — sha256 свёрнутого
-- запроса и языка: ни самого текста, ни user_id здесь нет. template_name —
-- идентичность шаблона (NULL — «такого в каталоге нет»), difference — короткая
-- фраза модели «чем отличается» на языке ключа.
-- «Оценка формы» (physique_check.py, `/v1/physique`): оценка фото атлета
-- AI-тренером — поза, диапазон % жира, группы мышц, разбор (data — JSON). Фото
-- здесь нет и нигде на сервере: оно остаётся на телефоне. Уходит с аккаунтом
-- (user_id) и кнопкой «Удалить» у оценки.
CREATE TABLE IF NOT EXISTS physique_checks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    pose TEXT NOT NULL,
    data TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_physique_checks_user ON physique_checks (user_id, created_at);

-- «Что нового» (whats_new.py, `/v1/app/whats-new`): какие анонсы атлет уже
-- видел (досмотрел или закрыл сторис) — отметка на аккаунт, а не на телефон,
-- чтобы второе устройство анонс не повторило. Служебное: уходит с аккаунтом,
-- при слиянии строка приёмника побеждает (OR IGNORE по ключу).
CREATE TABLE IF NOT EXISTS whats_new_seen (
    user_id INTEGER NOT NULL,
    announcement_id TEXT NOT NULL,
    seen_at TEXT NOT NULL,
    PRIMARY KEY (user_id, announcement_id)
);

-- «Ты через год» (future_history.py, `/v1/future/history`): каждая
-- генерация — режим, анкета и прогноз числами (data — JSON). has_image = 1 —
-- у героя и рисунка сетка лежит файлом `<id>.img` в FUTURE_HISTORY_DIR; у
-- генерации по фото картинки на сервере нет (её держит телефон). Уходит с
-- аккаунтом (user_id) и кнопкой «Удалить».
CREATE TABLE IF NOT EXISTS future_generations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    mode TEXT NOT NULL,
    data TEXT NOT NULL,
    has_image INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_future_generations_user ON future_generations (user_id, created_at);

CREATE TABLE IF NOT EXISTS search_ask_cache (
    key TEXT PRIMARY KEY,
    template_name TEXT,
    difference TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);

-- Мини-игры между подходами в приложении (games.py, api_v1_games.py): строка
-- на каждую принятую партию — очки, длительность, время. Отвергнутая
-- проверкой правдоподобия партия (games.is_plausible) не пишется вовсе.
-- Лучший результат, значки и таблица лидеров считаются из этих строк на
-- чтении. Живёт config.GAME_RESULTS_RETENTION_DAYS, при сносе аккаунта уходит
-- вместе с ним (user_id).
-- Не game_results выше: та — от выпиленных игр бота («Кач-Раннер» и
-- «Кач-Отряд», другие правила счёта), её старые забеги в таблицу лидеров
-- приложения попадать не должны.
CREATE TABLE IF NOT EXISTS minigame_results (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    game TEXT NOT NULL,
    score INTEGER NOT NULL,
    duration_ms INTEGER NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_minigame_results_user ON minigame_results (user_id, game, created_at);
CREATE INDEX IF NOT EXISTS idx_minigame_results_game ON minigame_results (game, created_at);

-- Настройки мини-игр: показывать ли в таблице лидеров имя атлета (users.username)
-- вместо обезличенного «Атлет #NNNN». Нет строки — не показывать.
CREATE TABLE IF NOT EXISTS minigame_settings (
    user_id INTEGER PRIMARY KEY,
    show_name INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL
);

-- Токен доступа к своим данным по MCP (см. mcp_server.py): пользователь
-- вставляет его в конфиг внешнего AI-клиента, и тот читает историю тренировок
-- напрямую. Ровно один живой токен на человека — «перевыпустить» удаляет
-- старый, так что отозвать доступ у клиента, который больше не нужен, можно
-- всегда и одним действием.
--
-- last_used_at существует только ради экрана в боте: «последний раз читали
-- тогда-то» — единственный способ заметить, что токеном пользуется кто-то ещё.
CREATE TABLE IF NOT EXISTS mcp_tokens (
    token TEXT PRIMARY KEY,
    user_id INTEGER NOT NULL UNIQUE,
    created_at TEXT NOT NULL,
    last_used_at TEXT
);

-- Токен доступа iOS-клиента к /v1 (см. api_v1.py) — та же форма, что у
-- mcp_tokens, но отдельная таблица: это другой клиент того же человека, и его
-- перевыпуск не должен трогать MCP-токен.
--
-- Строк на человека несколько — по одной на устройство (вход на iPad не
-- разлогинивает iPhone), но не больше MAX_API_TOKENS_PER_USER: при выдаче
-- нового лишние, дольше всех не ходившие, гасятся (см. issue_api_token).
-- Раньше тут стоял UNIQUE(user_id); старые базы перестраивает
-- _drop_api_tokens_user_unique.
CREATE TABLE IF NOT EXISTS api_tokens (
    token TEXT PRIMARY KEY,
    user_id INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    last_used_at TEXT
);

-- Второй способ получить api_tokens-токен без кода из бота — Sign In with
-- Apple. Не отдельная личность, а быстрая пересвязка УЖЕ существующего
-- аккаунта (единственная личность в продукте всё ещё telegram_id: тут вся
-- история тренировок, и заводить пользователя "с нуля" через Apple значило
-- бы дать ему пустой аккаунт без данных). Первый раз всё равно нужен код
-- бота (`/ios`) — этим он привязывает apple_user_id к своему user_id;
-- дальше на этом или новом устройстве можно молча получить токен по Face ID,
-- не переписывая код из Telegram каждую неделю.
CREATE TABLE IF NOT EXISTS auth_identities (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    provider TEXT NOT NULL,           -- 'apple' пока единственный
    provider_user_id TEXT NOT NULL,   -- Apple: стабильный "sub" из identity token
    email TEXT,                       -- Apple отдаёт email только при первом входе
    created_at TEXT NOT NULL,
    -- Токены Apple из обмена кода авторизации (apple_signin.exchange_
    -- authorization_code) — нужны ровно для одного: отозвать их при удалении
    -- аккаунта (требование Apple, TN3194). NULL — обмена не было (сервер без
    -- APPLE_SIWA_*, старая сборка приложения без кода, сбой Apple).
    refresh_token TEXT,
    access_token TEXT,
    tokens_updated_at TEXT,
    UNIQUE(provider, provider_user_id)
);

-- Device token для APNs (см. README iOS-репозитория). Строка — на
-- физическое устройство, а не на человека: вход в /v1 теперь по токену на
-- устройство (api_tokens), и при старом PRIMARY KEY (user_id, platform)
-- регистрация на iPad перетирала iPhone, а выход на одном устройстве глушил
-- пуши на другом. Один device_token — максимум один владелец (вход другим
-- аккаунтом на том же телефоне переписывает user_id), у человека — сколько
-- угодно устройств, но не больше MAX_PUSH_TOKENS_PER_USER (лишние, дольше
-- всех не обновлявшиеся, гасит register_push_token). Мёртвые токены чистит
-- apns.py по ответу 410. Старые базы перестраивает
-- _rebuild_push_tokens_per_device; индекс по user_id — там же.
CREATE TABLE IF NOT EXISTS push_tokens (
    user_id INTEGER NOT NULL,
    platform TEXT NOT NULL,        -- 'ios' пока единственная
    device_token TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (platform, device_token)
);

-- OAuth к тому же доступу (см. mcp_oauth.py). Статический токен выше умеют
-- слать только клиенты, где заголовок можно вписать руками; браузерный
-- claude.ai, нативные коннекторы Claude Desktop и ChatGPT принимают
-- исключительно OAuth — а это ровно те клиенты, где человек не настраивает
-- ничего. Механизмы независимы: отзыв одного не трогает другой.

-- Клиенты динамической регистрации (RFC 7591). Регистрируется приложение
-- (Claude, ChatGPT), а не человек, поэтому user_id тут нет.
CREATE TABLE IF NOT EXISTS oauth_clients (
    client_id TEXT PRIMARY KEY,
    client_secret TEXT,
    metadata TEXT NOT NULL,      -- OAuthClientInformationFull в JSON
    created_at TEXT NOT NULL
);

-- Заявка на согласие: /authorize пришёл, человек ещё не подтвердил, что это он.
-- Лежит в базе, а не в памяти процесса: контейнер перезапускается когда угодно,
-- и перезапуск посреди подключения не должен выглядеть как «ничего не работает».
--
-- attempts здесь, а не на коде связывания: у неверного кода строки в базе нет,
-- запирать по нему нечего — перебирают шесть цифр в рамках одной заявки, её и
-- запираем.
CREATE TABLE IF NOT EXISTS oauth_consent_requests (
    request_id TEXT PRIMARY KEY,
    client_id TEXT NOT NULL,
    redirect_uri TEXT NOT NULL,
    redirect_uri_provided_explicitly INTEGER NOT NULL,
    code_challenge TEXT NOT NULL,
    scopes TEXT NOT NULL,
    resource TEXT,
    state TEXT,
    attempts INTEGER NOT NULL DEFAULT 0,
    expires_at REAL NOT NULL
);

-- Код авторизации: живёт минуты, гасится при обмене.
CREATE TABLE IF NOT EXISTS oauth_auth_codes (
    code TEXT PRIMARY KEY,
    client_id TEXT NOT NULL,
    user_id INTEGER NOT NULL,
    redirect_uri TEXT NOT NULL,
    redirect_uri_provided_explicitly INTEGER NOT NULL,
    code_challenge TEXT NOT NULL,
    scopes TEXT NOT NULL,
    resource TEXT,
    expires_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_oauth_auth_codes_expires ON oauth_auth_codes (expires_at);

-- Выданные токены. refresh_token в той же строке: отзыв одного обязан гасить
-- парный, а держать их порознь — это способ про это забыть. Два срока на строку,
-- потому что живут они по-разному: access — час, refresh — недели, и строка
-- нужна, пока жив хотя бы refresh.
-- connected_at — когда человек подтвердил доступ, а не когда выдана эта пара:
-- обновление токена каждый час переписывало бы created_at, и экран «Подключённые
-- приложения» показывал бы «подключено сегодня» тому, кто подключился месяц назад.
CREATE TABLE IF NOT EXISTS oauth_tokens (
    access_token TEXT PRIMARY KEY,
    refresh_token TEXT UNIQUE,
    client_id TEXT NOT NULL,
    user_id INTEGER NOT NULL,
    scopes TEXT NOT NULL,
    resource TEXT,
    expires_at REAL NOT NULL,
    refresh_expires_at REAL,
    created_at TEXT NOT NULL,
    connected_at TEXT,
    last_used_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_oauth_tokens_user ON oauth_tokens (user_id);

-- Одноразовый код из бота, которым человек доказывает на странице согласия, что
-- это он. Единственный аккаунт у пользователя — телеграмный, и подтвердить
-- владение им можно только через сам бот.
CREATE TABLE IF NOT EXISTS oauth_link_codes (
    code TEXT PRIMARY KEY,
    user_id INTEGER NOT NULL,
    expires_at REAL NOT NULL
);

-- Неудачные попытки ввода кода связывания — по одной строке на попытку.
--
-- Это единственное, что ограничивает перебор. Счётчик на заявке (attempts выше)
-- не ограничивает ничего: заявка создаётся бесплатным GET /authorize, и пять
-- попыток — цена одной заявки, а не механизма. Шесть цифр — двадцать бит, и без
-- этой таблицы их перебирают за время жизни кода.
--
-- Скользящее окно, а не вечный счётчик: человек, который трижды ошибся,
-- не должен остаться запертым навсегда.
CREATE TABLE IF NOT EXISTS oauth_consent_failures (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    at REAL NOT NULL,
    client_ip TEXT
);
CREATE INDEX IF NOT EXISTS idx_oauth_failures_at ON oauth_consent_failures (at);

-- Переписка атлета с поддержкой (владельцем, config.ADMIN_ID) — одна ветка на
-- человека, см. api_v1_support.py. До неё отзыв из приложения улетал админу в
-- Telegram и там умирал: ответить человеку было некуда, у app-only аккаунта
-- нет чата с ботом. sender — 'user' (атлет) или 'admin' (ответ поддержки).
-- photo_path — имя файла в config.SUPPORT_MEDIA_DIR (тот же приём, что
-- ai_conversation_turns.image_path: файл на диске, в базе только имя).
-- admin_read_at/user_read_at — когда реплику прочитала другая сторона;
-- непрочитанное — это реплики собеседника с NULL в своей колонке.
-- tg_admin_message_id/tg_admin_photo_message_id — id сообщений, которыми
-- реплика атлета ушла админу в Telegram: по ним реплай админа в Telegram
-- находит, чья это ветка (handlers/admin.py). Строки уходят вместе с
-- аккаунтом (колонка user_id — см. _user_scoped_tables).
CREATE TABLE IF NOT EXISTS support_messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    sender TEXT NOT NULL CHECK (sender IN ('user', 'admin')),
    text TEXT NOT NULL,
    photo_path TEXT,
    created_at TEXT NOT NULL,
    admin_read_at TEXT,
    user_read_at TEXT,
    tg_admin_message_id INTEGER,
    tg_admin_photo_message_id INTEGER
);
CREATE INDEX IF NOT EXISTS idx_support_messages_user ON support_messages (user_id, id);
CREATE INDEX IF NOT EXISTS idx_support_messages_tg ON support_messages (tg_admin_message_id);
CREATE INDEX IF NOT EXISTS idx_support_messages_tg_photo ON support_messages (tg_admin_photo_message_id);

-- Сервис для тренеров (coach_service.py, api_v1_coach.py): живой человек-тренер
-- смотрит дневник своих атлетов. Только по явному разрешению атлета и только
-- то, что атлет открыл (см. докстринг coach_service).
--
-- coach_profiles — «я тренер»: имя, под которым тренера видят атлеты. Строка
-- есть только у тех, кто нажал «Я тренер».
CREATE TABLE IF NOT EXISTS coach_profiles (
    user_id INTEGER PRIMARY KEY,
    display_name TEXT NOT NULL,
    created_at TEXT NOT NULL
);

-- Приглашение тренера: короткий код, который атлет вводит или открывает
-- ссылкой. Один живой код на тренера — «новый код» гасит прежний. Код сам по
-- себе ничего не открывает: доступ появляется только после «Разрешить» атлета.
CREATE TABLE IF NOT EXISTS coach_invites (
    code TEXT PRIMARY KEY,
    owner_id INTEGER NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_coach_invites_owner ON coach_invites (owner_id);

-- Связка «тренер ↔ атлет». client_name — как атлет сам назвался тренеру
-- (ник Telegram, Apple ID и почта тренеру не видны никогда). Вес тела —
-- только по флагу атлета, по умолчанию закрыт. Нет строки — нет доступа:
-- отзыв атлетом и «убрать клиента» тренером удаляют её. show_food — мёртвая
-- колонка от первой версии сервиса: никто её не читает и не пишет, оставлена,
-- чтобы не гонять разрушающую миграцию.
-- У строки два хозяина, поэтому снос аккаунта чистит её по обеим колонкам
-- (db._WIPE_PAIR_TABLES), а не одним _user_scoped_tables.
CREATE TABLE IF NOT EXISTS coach_links (
    coach_id INTEGER NOT NULL,
    client_id INTEGER NOT NULL,
    client_name TEXT NOT NULL,
    show_bodyweight INTEGER NOT NULL DEFAULT 0,
    show_food INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    PRIMARY KEY (coach_id, client_id)
);
CREATE INDEX IF NOT EXISTS idx_coach_links_client ON coach_links (client_id);

-- След разорванной связки — серая строка «Маша больше не делится дневником ·
-- 14 окт» в «Моих клиентах» тренера (coach_service.recent_unlinks): клиент не
-- исчезает из списка молча. client_name — копия имени из coach_links на
-- момент разрыва, unlinked_by — кто разорвал: 'client' (атлет закрыл доступ)
-- или 'coach' (тренер убрал сам; такую строку тренеру не показываем — он и
-- так знает). Пишет db.delete_coach_link с `by=`, снимает повторное
-- «Разрешить» (create_coach_link). Живёт COACH_UNLINK_SHOWN_DAYS (чистка —
-- prune_old_coach_unlinks); два хозяина, как у coach_links, поэтому снос
-- аккаунта чистит строку по обеим колонкам (_WIPE_PAIR_TABLES).
CREATE TABLE IF NOT EXISTS coach_unlinks (
    coach_id INTEGER NOT NULL,
    client_id INTEGER NOT NULL,
    client_name TEXT NOT NULL,
    unlinked_by TEXT NOT NULL,
    unlinked_at TEXT NOT NULL,
    PRIMARY KEY (coach_id, client_id)
);
CREATE INDEX IF NOT EXISTS idx_coach_unlinks_client ON coach_unlinks (client_id);

-- Программа, назначенная тренером: program_id — КОПИЯ у атлета (своя строка
-- programs с source='coach'), а не ссылка на программу тренера. Атлет может
-- её править и удалять как свою; подпись «от тренера» и прогресс по дням
-- тренер видит, пока строка здесь и связка жива.
CREATE TABLE IF NOT EXISTS coach_assignments (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    coach_id INTEGER NOT NULL,
    client_id INTEGER NOT NULL,
    program_id INTEGER NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_coach_assignments_client ON coach_assignments (client_id);
CREATE INDEX IF NOT EXISTS idx_coach_assignments_program ON coach_assignments (program_id);

-- Комментарий тренера к законченной тренировке атлета. read_at — когда атлет
-- его увидел. Уходит вместе с тренировкой (discard_workout) и с аккаунтом
-- любой из сторон.
CREATE TABLE IF NOT EXISTS coach_comments (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    workout_id INTEGER NOT NULL,
    coach_id INTEGER NOT NULL,
    client_id INTEGER NOT NULL,
    text TEXT NOT NULL,
    created_at TEXT NOT NULL,
    read_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_coach_comments_workout ON coach_comments (workout_id, id);
CREATE INDEX IF NOT EXISTS idx_coach_comments_client ON coach_comments (client_id);

-- Последняя AI-сводка тренера (coach_service.ai_summary): по одному клиенту
-- (client_id — id атлета) или по всем сразу (client_id = 0, COACH_SUMMARY_ALL).
-- Хранится, чтобы открыть её ещё раз, не платя за второй вызов модели; новая
-- сводка перезаписывает прежнюю. lang — язык, на котором текст написан:
-- сменил язык — сводку не показываем (как weekly_digests). clients и
-- skipped_no_consent — сколько атлетов в сводке и скольких пропустили без
-- согласия на AI. Разрыв связки удаляет сводку по этому атлету и сводку «по
-- всем» у этого тренера (в ней есть и его данные) — db.delete_coach_link; снос
-- аккаунта любой стороны — то же самое (_WIPE_PAIR_TABLES +
-- _WIPE_ORPHAN_DELETES). Чистится по COACH_SUMMARY_RETENTION_DAYS.
-- fingerprint — отпечаток данных, по которым сводку писали
-- (coach_service.summary_fingerprint): состав клиентов, их видимость и
-- согласие на AI, тренировки с подходами, рекорды, программы. Не совпал с
-- сегодняшним — сводка устарела и как текущая не показывается. NULL у
-- сводок, записанных до колонки: сверить не с чем — значит, устарела.
CREATE TABLE IF NOT EXISTS coach_summaries (
    coach_id INTEGER NOT NULL,
    client_id INTEGER NOT NULL,
    lang TEXT NOT NULL,
    text TEXT NOT NULL,
    clients INTEGER NOT NULL DEFAULT 0,
    skipped_no_consent INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    fingerprint TEXT,
    PRIMARY KEY (coach_id, client_id)
);
CREATE INDEX IF NOT EXISTS idx_coach_summaries_client ON coach_summaries (client_id);

-- Разговор тренера с AI-тренером, в котором он собирает программу СВОЕМУ
-- атлету (coach_program_ai.py, `/v1/ai/conversations/coach-client`): номер
-- разговора тренера (ai_conversation_turns.conversation_id) → чей дневник в
-- нём читают инструменты. Нет строки у текущего разговора — обычный чат
-- тренера о себе. return_conversation_id — его собственный разговор, куда
-- «Выйти» возвращает: вход в режим его не архивирует и wire не трогает,
-- чтобы префикс кэша своего чата пережил заход за программой атлету.
-- Два хозяина, как у coach_links: снос любой стороны чистит строку
-- (_WIPE_PAIR_TABLES), а ходы этих разговоров — данные атлета в чате тренера —
-- уходят и со сносом атлета (_WIPE_ORPHAN_DELETES), и с разрывом связки
-- (delete_coach_link).
CREATE TABLE IF NOT EXISTS ai_coach_client_chats (
    coach_id INTEGER NOT NULL,
    conversation_id INTEGER NOT NULL,
    client_id INTEGER NOT NULL,
    return_conversation_id INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (coach_id, conversation_id)
);
CREATE INDEX IF NOT EXISTS idx_ai_coach_client_chats_client ON ai_coach_client_chats (client_id);
"""

_conn: Optional[aiosqlite.Connection] = None


class _WriteLock:
    """Замок записи — asyncio.Lock, который на выходе с ошибкой откатывает
    недописанную транзакцию общего соединения.

    sqlite3 сам открывает транзакцию перед UPDATE/INSERT. Упала запись внутри
    (`database is locked`, пока Litestream чекпойнтит) — транзакция оставалась
    открытой: никто не звал rollback. Соединение одно на весь процесс, и
    следующие записи шли уже внутри этой зависшей транзакции на старом
    снимке — сыпались той же ошибкой пачкой (28.11.2026, 20:22: install id,
    /push/register, /events разом). Откат тут — под тем же замком, так что
    чужую транзакцию он не заденет: пока замок наш, пишем только мы."""

    def __init__(self) -> None:
        self._lock = asyncio.Lock()

    def locked(self) -> bool:
        return self._lock.locked()

    async def __aenter__(self) -> "_WriteLock":
        await self._lock.acquire()
        return self

    async def __aexit__(self, exc_type, exc, tb) -> bool:
        try:
            if exc_type is not None and _conn is not None and _conn.in_transaction:
                with suppress(Exception):
                    await _conn.rollback()
        finally:
            self._lock.release()
        return False


_write_lock = _WriteLock()


# Чистка ретеншна удаляет порциями, а не одним DELETE на всю таблицу. Один
# большой DELETE — это одна длинная пишущая транзакция и мегабайты WAL разом:
# Litestream (start.sh) держит к той же базе своё соединение и на таком WAL
# дольше копирует и чекпойнтит, а запись бота в это время упирается в
# SQLITE_BUSY дольше SQLITE_BUSY_TIMEOUT_SECONDS. Так и было 03.11.2026 в 07:00:
# «Retention cleanup step user_events failed: database is locked» и ещё два
# десятка таких же ошибок за 15 минут. Порция — короткая транзакция, между
# порциями замок записи отпускается, и обычные записи идут своим чередом.
PRUNE_BATCH_ROWS = 2000
PRUNE_BATCH_PAUSE_SECONDS = 0.05


async def _prune_in_batches(table: str, where: str, params: tuple, *, batch: int | None = None) -> int:
    """DELETE FROM table WHERE where — порциями по PRUNE_BATCH_ROWS строк,
    каждая своей транзакцией под _write_lock. Возвращает, сколько удалено.

    `table` и `where` — только литералы из этого модуля, не ввод снаружи.
    """
    size = batch or PRUNE_BATCH_ROWS
    total = 0
    while True:
        async with _write_lock:
            cur = await conn().execute(
                f"DELETE FROM {table} WHERE id IN (SELECT id FROM {table} WHERE {where} LIMIT ?)",
                (*params, size),
            )
            await conn().commit()
            deleted = cur.rowcount
        total += deleted
        if deleted < size:
            return total
        await asyncio.sleep(PRUNE_BATCH_PAUSE_SECONDS)


def _utc_now() -> dt.datetime:
    """UTC как naive datetime (см. timeutil.utc_now; db не импортирует timeutil)."""
    return dt.datetime.now(dt.timezone.utc).replace(tzinfo=None)


def utc_now_naive() -> dt.datetime:
    """Тот же «сейчас», что пишет now_iso (naive UTC) — для сравнения с его метками."""
    return _utc_now()


def now_iso() -> str:
    return _utc_now().isoformat(timespec="seconds")


# ---------- сутки по часам пользователя ----------
#
# started_at/created_at пишутся по часам сервера, а сервер живёт по UTC. Экраны
# же считают «сегодня» местным временем пользователя (users.tz_offset, см.
# timeutil.user_today). Пока агрегаты резали день через date(started_at), эти две
# системы расходились на тренировках около полуночи, и расхождение было видно
# пользователю: тренировка, закрытая в 23:40 западнее UTC, попадала в UTC-«завтра»
# — окно «за 30 дней», посчитанное от местного «сегодня», её не ловило («0
# тренировок за 30 дней» сразу после тренировки), а «дней с последней» уходило в
# минус. Поэтому день режется сдвинутой меткой: у человека на UTC+3 это
# date(started_at, '+3 hours') — метку двигают к местному времени, а не от него.
#
# Смещение подставляется в SQL текстом, а не параметром: тот же кусок выражения
# идёт в SELECT, GROUP BY и оконную функцию, и три одинаковых плейсхолдера в
# нужном порядке — источник ошибок. int() гарантирует, что в SQL уходит число.


def _local_day(column: str, tz_offset: int) -> str:
    """SQL-выражение «календарный день по часам пользователя» для UTC-столбца."""
    return f"date({column}, '{int(tz_offset):+d} hours')"


def _without_workouts(ids: Iterable[int], column: str = "w.id") -> tuple[str, tuple[int, ...]]:
    """Кусок WHERE «кроме этих тренировок» и его параметры — для сводки, у
    которой приложение просит не считать тренировку, ждущую окна «Вернуть»
    (`exclude_workout` у GET /v1/dashboard): сама строка удалится через
    несколько секунд, а числа на главной должны разойтись с ней уже сейчас.
    Пустой набор — пустая строка, запрос не меняется."""
    ids = tuple(int(i) for i in ids)
    if not ids:
        return "", ()
    return f" AND {column} NOT IN ({', '.join('?' * len(ids))})", ids


def _local_hour(column: str, tz_offset: int) -> str:
    """SQL-выражение «час по часам пользователя» для UTC-столбца — тот же
    сдвиг, что и _local_day, только для ачивок «Ранняя пташка»/«Ночная смена»,
    которые до этого сверялись с часом сервера (UTC) напрямую."""
    return f"CAST(strftime('%H', {column}, '{int(tz_offset):+d} hours') AS INTEGER)"


async def user_tz_offset(user_id: int) -> int:
    """Смещение пользователя в целых часах; 0, если пользователя или значения нет."""
    cur = await conn().execute(
        "SELECT tz_offset FROM users WHERE telegram_id = ?", (user_id,)
    )
    row = await cur.fetchone()
    try:
        return int(row["tz_offset"])
    except (TypeError, KeyError, IndexError, ValueError):
        return 0


async def _tz_offset_of(user_id: int, tz_offset: Optional[int]) -> int:
    """Смещение для запроса: переданное вызывающей стороной или прочитанное из БД.

    Агрегаты ниже принимают tz_offset необязательным параметром, и None значит
    «возьми из users». Так вызовы, у которых строки пользователя под рукой нет
    (их большинство), остаются корректными без изменений, а тот, кто уже держит
    строку, может передать смещение и сэкономить запрос.
    """
    return await user_tz_offset(user_id) if tz_offset is None else int(tz_offset)


def build_display_name(
    name: str,
    equipment: Optional[str] = None,
    unilateral: bool = False,
    attachment: Optional[str] = None,
) -> str:
    parts = [name.strip()]
    if unilateral:
        parts.append("одной рукой")
    if attachment:
        parts.append(attachment.strip())
    if equipment:
        parts.append(equipment.strip())
    return " · ".join(p for p in parts if p)


async def _enable_wal_with_fallback() -> None:
    """PRAGMA journal_mode=WAL, retried a couple of times against a mounted
    volume's occasional "disk I/O error" (see module docstring) before giving
    up and staying on the default rollback journal — a slower DB beats one
    that refuses to start at all.
    """
    for attempt in range(3):
        try:
            await _conn.execute("PRAGMA journal_mode=WAL")
            return
        except aiosqlite.Error:
            if attempt == 2:
                logger.exception(
                    "PRAGMA journal_mode=WAL failed after retries; staying on the "
                    "default rollback journal (slower, but the DB still starts)"
                )
                return
            await asyncio.sleep(0.2 * (attempt + 1))


async def _tune_connection() -> str:
    """PRAGMA производительности поверх выбранного журнала; возвращает режим
    журнала, который реально действует (он же пишется в лог на старте).

    synchronous=NORMAL — только в WAL: там он не рискует целостностью базы
    (транзакция либо целиком в WAL, либо её нет), а лишь может потерять
    последние закоммиченные транзакции при отключении питания — не при падении
    процесса. Зато commit перестаёт делать fsync на каждую запись. На откате в
    rollback-журнал (см. _enable_wal_with_fallback) NORMAL уже может испортить
    базу при сбое, поэтому там остаётся FULL — дефолт SQLite.

    temp_store=MEMORY и cache_size=-20000 (≈20 МБ страниц в памяти вместо
    дефолтных ≈2 МБ) — сортировки и агрегаты экранов не ходят во временные
    файлы на примонтированный том.
    """
    cur = await _conn.execute("PRAGMA journal_mode")
    row = await cur.fetchone()
    mode = str(row[0]).lower() if row else "unknown"
    if mode == "wal":
        await _conn.execute("PRAGMA synchronous=NORMAL")
    else:
        await _conn.execute("PRAGMA synchronous=FULL")
    await _conn.execute("PRAGMA temp_store=MEMORY")
    await _conn.execute("PRAGMA cache_size=-20000")
    logger.info("SQLite journal_mode=%s, synchronous=%s", mode, "NORMAL" if mode == "wal" else "FULL")
    return mode


async def init_db(db_path: str = config.DB_PATH) -> None:
    global _conn
    parent = os.path.dirname(db_path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    _conn = await aiosqlite.connect(db_path, timeout=config.SQLITE_BUSY_TIMEOUT_SECONDS)
    _conn.row_factory = aiosqlite.Row
    # SQLite's built-in LOWER() only case-folds ASCII; register a Python-backed
    # one so Cyrillic search can be filtered in SQL instead of fetching every
    # row into the app and filtering there.
    await _conn.create_function("py_lower", 1, lambda s: s.lower() if s is not None else None)
    # Тот же LOWER плюс ё→е: «жим лежа» и «жим лёжа» — один запрос, а в каталоге
    # встречаются оба написания.
    await _conn.create_function(
        "py_fold", 1, lambda s: search_terms.fold(s) if s is not None else None
    )
    # Английское имя шаблона по русской идентичности — для поиска своих
    # упражнений по каталожному имени на любом языке (search_exercises).
    await _conn.create_function(
        "py_en_name", 1,
        lambda s: localized_exercise_name(s, "en") if s else None,
    )
    await _conn.create_function(
        "py_has_stem", 2,
        lambda s, v: int(s is not None and search_terms.has_stem(search_terms.fold(s), v)),
    )
    # Ключ сортировки: совпадение с начала слова выше совпадения внутри
    # слова (см. search_terms.word_start_miss). Первый аргумент — запрос,
    # дальше любые колонки с именами.
    await _conn.create_function("py_word_start_miss", -1, search_terms.word_start_miss)
    await _conn.create_function("py_synonym_miss", -1, search_terms.synonym_miss)
    _forget_api_tokens()
    await _enable_wal_with_fallback()
    await _tune_connection()
    await _conn.execute("PRAGMA foreign_keys=ON")
    await _conn.executescript(SCHEMA)
    await _conn.commit()
    await _migrate_schema()
    await _seed_globals()
    await _migrate_muscle_groups()
    await _sync_exercise_templates()
    await _run_one_shot_migrations()


async def _column_names(table: str) -> set[str]:
    cur = await _conn.execute(f"PRAGMA table_info({table})")
    rows = await cur.fetchall()
    return {r["name"] for r in rows}


async def _dedupe_exercise_links() -> None:
    """Свернуть дубли «одно упражнение дважды в одном блоке/дне» перед тем, как
    ставить на них UNIQUE.

    Их источник — db.merge_exercises, которая переносила ссылки без проверки
    коллизии; на живых базах такие строки уже могли накопиться, и
    CREATE UNIQUE INDEX на них просто не встал бы. Оставляем самую раннюю
    строку (у неё меньший order — то есть позиция, которую человек и видел).
    """
    for table, scope in (("block_exercises", "block_id"), ("routine_exercises", "routine_id")):
        await _conn.execute(
            f"DELETE FROM {table} WHERE id NOT IN "
            f"(SELECT MIN(id) FROM {table} GROUP BY {scope}, exercise_id)"
        )


async def _drop_api_tokens_user_unique() -> None:
    """Снять UNIQUE(user_id) со старой api_tokens: он держал «один токен на
    человека», и вход на втором устройстве разлогинивал первое.

    SQLite не умеет снимать ограничение колонки через ALTER, поэтому таблица
    перестраивается: новая рядом, строки переносятся как есть, старая
    удаляется, новая встаёт на её имя. Внешних ключей на api_tokens нет, так
    что RENAME ничего не перецепляет. Идемпотентно: на уже перестроенной (или
    новой) базе unique-индекса по одному user_id нет, и функция ничего не
    делает. Коммит — общий в конце _migrate_schema."""
    cur = await _conn.execute("PRAGMA index_list(api_tokens)")
    for index in await cur.fetchall():
        if not index["unique"]:
            continue
        info = await _conn.execute(f"PRAGMA index_info({index['name']})")
        if [row["name"] for row in await info.fetchall()] == ["user_id"]:
            break
    else:
        return
    await _conn.execute("DROP TABLE IF EXISTS api_tokens_rebuild")
    await _conn.execute(
        "CREATE TABLE api_tokens_rebuild ("
        "token TEXT PRIMARY KEY, user_id INTEGER NOT NULL, "
        "created_at TEXT NOT NULL, last_used_at TEXT)"
    )
    await _conn.execute(
        "INSERT INTO api_tokens_rebuild (token, user_id, created_at, last_used_at) "
        "SELECT token, user_id, created_at, last_used_at FROM api_tokens"
    )
    await _conn.execute("DROP TABLE api_tokens")
    await _conn.execute("ALTER TABLE api_tokens_rebuild RENAME TO api_tokens")


async def _rebuild_push_tokens_per_device() -> None:
    """Перевести push_tokens со «строки на (user_id, platform)» на «строку на
    устройство» — PRIMARY KEY (platform, device_token).

    Тот же приём, что _drop_api_tokens_user_unique: SQLite не меняет первичный
    ключ через ALTER, так что таблица строится рядом, строки переносятся,
    старая удаляется, новая встаёт на её имя (внешних ключей на push_tokens
    нет). Строки старой таблицы переносятся все: у одного человека там была
    максимум одна на платформу, а один и тот же device_token на двух людях
    register_push_token не допускал и раньше — если такой всё же найдётся,
    побеждает свежее обновлённая (ORDER BY updated_at + OR REPLACE).
    Идемпотентно: на перестроенной или новой базе первичный ключ уже
    (platform, device_token), и функция ничего не делает. Коммит — общий в
    конце _migrate_schema."""
    cur = await _conn.execute("PRAGMA table_info(push_tokens)")
    pk = [row["name"] for row in sorted(
        (r for r in await cur.fetchall() if r["pk"]), key=lambda r: r["pk"]
    )]
    if pk != ["user_id", "platform"]:
        return
    await _conn.execute("DROP TABLE IF EXISTS push_tokens_rebuild")
    await _conn.execute(
        "CREATE TABLE push_tokens_rebuild ("
        "user_id INTEGER NOT NULL, platform TEXT NOT NULL, device_token TEXT NOT NULL, "
        "created_at TEXT NOT NULL, updated_at TEXT NOT NULL, "
        "PRIMARY KEY (platform, device_token))"
    )
    await _conn.execute(
        "INSERT OR REPLACE INTO push_tokens_rebuild "
        "(user_id, platform, device_token, created_at, updated_at) "
        "SELECT user_id, platform, device_token, created_at, updated_at FROM push_tokens "
        "ORDER BY updated_at"
    )
    await _conn.execute("DROP TABLE push_tokens")
    await _conn.execute("ALTER TABLE push_tokens_rebuild RENAME TO push_tokens")


async def _migrate_schema() -> None:
    """Upgrade older on-disk databases to the current column set in-place."""
    await _drop_api_tokens_user_unique()
    await _rebuild_push_tokens_per_device()
    # Устройств на человека теперь несколько: рассылка, выход и удаление
    # аккаунта ищут их по user_id.
    await _conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_push_tokens_user ON push_tokens (user_id, platform)"
    )
    # Токенов на человека теперь несколько: по user_id их гасит удаление
    # аккаунта и подрезка до MAX_API_TOKENS_PER_USER при каждой выдаче.
    await _conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_api_tokens_user ON api_tokens (user_id)"
    )
    await _conn.execute("DROP INDEX IF EXISTS idx_exercises_user_name")

    cost_cols = await _column_names("cost_events")
    if "cached_tokens" not in cost_cols:
        await _conn.execute("ALTER TABLE cost_events ADD COLUMN cached_tokens INTEGER NOT NULL DEFAULT 0")
    if "reasoning_tokens" not in cost_cols:
        await _conn.execute("ALTER TABLE cost_events ADD COLUMN reasoning_tokens INTEGER NOT NULL DEFAULT 0")
    if "source" not in cost_cols:
        await _conn.execute("ALTER TABLE cost_events ADD COLUMN source TEXT NOT NULL DEFAULT 'bot'")

    workout_cols = await _column_names("workouts")
    if "source" not in workout_cols:
        await _conn.execute("ALTER TABLE workouts ADD COLUMN source TEXT NOT NULL DEFAULT 'manual'")
    if "ai_comment" not in workout_cols:
        await _conn.execute("ALTER TABLE workouts ADD COLUMN ai_comment TEXT")
    if "routine_id" not in workout_cols:
        # Which saved routine the session was started from, when it was — the
        # only record of it (the plan itself lives in the FSM and is gone by the
        # next screen). Feeds the "programs you've actually been training by"
        # shortcuts on the picker; older rows just stay NULL.
        await _conn.execute("ALTER TABLE workouts ADD COLUMN routine_id INTEGER")
    if "program_id" not in workout_cols:
        # находка 22: routine_id alone loses the program once its day is
        # deleted (delete_routine drops the routines row, not the workouts
        # that pointed at it) — the "N тренировок по ней" total under a
        # program's name would silently shrink even though the workouts
        # themselves stay in history exactly as the delete confirmation
        # promises. A denormalized program_id survives that: it's set at
        # workout creation, from the routine picked, and outlives the day.
        await _conn.execute("ALTER TABLE workouts ADD COLUMN program_id INTEGER")
        await _conn.execute(
            "UPDATE workouts SET program_id = "
            "(SELECT program_id FROM routines WHERE routines.id = workouts.routine_id) "
            "WHERE routine_id IS NOT NULL"
        )
    if "client_id" not in workout_cols:
        # Метка тренировки, заведённой на телефоне офлайн (POST /v1/workouts/active
        # с client_id): повтор синхронизации после потерянного ответа находит по
        # ней уже созданную тренировку, а не заводит вторую. У тренировок бота и
        # старых сборок приложения — NULL.
        await _conn.execute("ALTER TABLE workouts ADD COLUMN client_id TEXT")
    if "finished_by" not in workout_cols:
        # 'auto' — тренировку закрыл сервер, а не человек (workout_autoclose):
        # приложение при следующем открытии показывает итоги, которых атлет
        # так и не увидел (`auto_finished` в повторе finish). NULL — закрыли
        # руками (в боте или приложении) или до этой колонки.
        await _conn.execute("ALTER TABLE workouts ADD COLUMN finished_by TEXT")
    if "auto_achievements" not in workout_cols:
        # Значки, которые открыло автозакрытие (JSON-список кодов): событие
        # момента, которого атлет не видел, — повтор finish отдаёт их как
        # `new_achievements`, и «Первый шаг» встаёт на лист итогов.
        await _conn.execute("ALTER TABLE workouts ADD COLUMN auto_achievements TEXT")
    if "client_adopted" not in workout_cols:
        # 1 — этой тренировки телефон не заводил: офлайн-старт с client_id
        # пришёл, когда уже шла другая активная (начата в боте), и сервер
        # привязал метку к ней (get_or_create_workout_by_client_id). Повтор
        # старта после потерянного ответа должен снова сказать `adopted` — по
        # одному client_id чужую тренировку от своей иначе не отличить.
        await _conn.execute(
            "ALTER TABLE workouts ADD COLUMN client_adopted INTEGER NOT NULL DEFAULT 0"
        )
    await _conn.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_workouts_user_client "
        "ON workouts (user_id, client_id) WHERE client_id IS NOT NULL"
    )
    if "followup_due_at" in workout_cols:
        # Post-workout followup push was removed — drop the columns a DB that
        # already ran the earlier migration would have.
        await _conn.execute("ALTER TABLE workouts DROP COLUMN followup_due_at")
        await _conn.execute("ALTER TABLE workouts DROP COLUMN followup_sent")

    if "title" not in workout_cols:
        await _conn.execute("ALTER TABLE workouts ADD COLUMN title TEXT")
    if "import_batch_id" not in workout_cols:
        await _conn.execute("ALTER TABLE workouts ADD COLUMN import_batch_id TEXT")
    # Вопрос «сколько ты сейчас весишь» на первом подходе своим весом
    # (bodyweight_prompt_for): NULL — ещё не задан, 'shown' — бот уже спросил
    # в этой тренировке, 'later' — атлет нажал «Позже». Раз за тренировку.
    if "bodyweight_prompt" not in workout_cols:
        await _conn.execute("ALTER TABLE workouts ADD COLUMN bodyweight_prompt TEXT")
    if "coach_notified_at" not in workout_cols:
        await _conn.execute("ALTER TABLE workouts ADD COLUMN coach_notified_at TEXT")
    await _conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_workouts_import_batch "
        "ON workouts (import_batch_id) WHERE import_batch_id IS NOT NULL"
    )
    achievement_cols = await _column_names("achievements")
    if "import_batch_id" not in achievement_cols:
        await _conn.execute("ALTER TABLE achievements ADD COLUMN import_batch_id TEXT")

    exercise_cols = await _column_names("exercises")
    if "import_batch_id" not in exercise_cols:
        await _conn.execute("ALTER TABLE exercises ADD COLUMN import_batch_id TEXT")
    if "original_name" not in exercise_cols:
        await _conn.execute("ALTER TABLE exercises ADD COLUMN original_name TEXT")
        await _conn.execute("UPDATE exercises SET original_name = name WHERE original_name IS NULL")
    if "seeded_from_program" not in exercise_cols:
        await _conn.execute(
            "ALTER TABLE exercises ADD COLUMN seeded_from_program INTEGER NOT NULL DEFAULT 0"
        )
    if "custom_photo_file_id" not in exercise_cols:
        await _conn.execute("ALTER TABLE exercises ADD COLUMN custom_photo_file_id TEXT")
    if "custom_photo_path" not in exercise_cols:
        # Заполнять нечем: файлы уже сохранённых фото лежат у Telegram, и
        # забрать их можно только через Bot API — этим занимается
        # exercise_photos.backfill_from_telegram на старте бота.
        await _conn.execute("ALTER TABLE exercises ADD COLUMN custom_photo_path TEXT")
    if "description" not in exercise_cols:
        await _conn.execute("ALTER TABLE exercises ADD COLUMN description TEXT")
    if "media_from" not in exercise_cols:
        # Заполнять нечем: копий до этой колонки не было.
        await _conn.execute("ALTER TABLE exercises ADD COLUMN media_from TEXT")
    if "media_hidden" not in exercise_cols:
        # 0 всем: картинки техники до этой колонки никто не убирал.
        await _conn.execute("ALTER TABLE exercises ADD COLUMN media_hidden INTEGER NOT NULL DEFAULT 0")
    if "is_copy" not in exercise_cols:
        await _conn.execute("ALTER TABLE exercises ADD COLUMN is_copy INTEGER NOT NULL DEFAULT 0")
        # Копии до колонки узнаются только по `media_from` (копия каталожного
        # или его копии); копию своего упражнения вне каталога не отличить.
        await _conn.execute(
            "UPDATE exercises SET is_copy = 1 WHERE media_from IS NOT NULL AND is_template = 0"
        )
    if "rest_seconds" not in exercise_cols:
        # NULL всем: своей цели отдыха ещё никто не ставил (rest_defaults.py).
        await _conn.execute("ALTER TABLE exercises ADD COLUMN rest_seconds INTEGER")
    if "dup_suggest" not in exercise_cols:
        # Ответ модели «на что из каталога похоже это своё упражнение»
        # (exercise_duplicates.py) — JSON с именем, под которое спрашивали.
        # NULL всем: никого ещё не спрашивали.
        await _conn.execute("ALTER TABLE exercises ADD COLUMN dup_suggest TEXT")

    if "bodyweight_load" not in exercise_cols:
        await _conn.execute(
            "ALTER TABLE exercises ADD COLUMN bodyweight_load TEXT NOT NULL DEFAULT 'none'"
        )
        await _conn.execute(
            "ALTER TABLE exercises ADD COLUMN bodyweight_factor REAL NOT NULL DEFAULT 1.0"
        )

    if "measure" not in exercise_cols:
        # NULL всем: до кардио всё было вес × повторы.
        await _conn.execute("ALTER TABLE exercises ADD COLUMN measure TEXT")

    set_cols = await _column_names("sets")
    if "load_weight" not in set_cols:
        await _conn.execute("ALTER TABLE sets ADD COLUMN load_weight REAL")
    if "duration_sec" not in set_cols:
        await _conn.execute("ALTER TABLE sets ADD COLUMN duration_sec INTEGER")
    if "distance_m" not in set_cols:
        await _conn.execute("ALTER TABLE sets ADD COLUMN distance_m REAL")

    # Таблица завелась вместе с OAuth и уже могла уехать на прод без этой колонки:
    # первая версия писала только created_at, который обновление токена переписывало.
    oauth_token_cols = await _column_names("oauth_tokens")
    if "connected_at" not in oauth_token_cols:
        await _conn.execute("ALTER TABLE oauth_tokens ADD COLUMN connected_at TEXT")
        # У уже выданных пар дата подключения неизвестна: created_at — лучшее, что
        # есть, и для строк, которые ещё не обновлялись, он и есть верный ответ.
        await _conn.execute(
            "UPDATE oauth_tokens SET connected_at = created_at WHERE connected_at IS NULL"
        )

    # Разовые рассылки жили без отпечатка текста: превью показывали один раз, а
    # переписанный после этого анонс уходил бы людям, не побывав на проверке.
    announcement_cols = await _column_names("announcement_state")
    if announcement_cols and "text_hash" not in announcement_cols:
        await _conn.execute("ALTER TABLE announcement_state ADD COLUMN text_hash TEXT")

    shared_cols = await _column_names("shared_items")
    if "taken_count" not in shared_cols:
        await _conn.execute(
            "ALTER TABLE shared_items ADD COLUMN taken_count INTEGER NOT NULL DEFAULT 0"
        )

    user_cols = await _column_names("users")
    for profile_col, col_type in (
        ("experience", "TEXT"), ("goal", "TEXT"), ("days_per_week", "INTEGER"),
        ("equipment", "TEXT"), ("limitations", "TEXT"), ("setup_memory", "TEXT"),
        # Дата последнего напоминания «что я про тебя помню» — см. схему выше.
        ("profile_shown_on", "TEXT"),
    ):
        if profile_col not in user_cols:
            await _conn.execute(f"ALTER TABLE users ADD COLUMN {profile_col} {col_type}")
    if "hide_warmups" in user_cols:
        await _conn.execute("ALTER TABLE users DROP COLUMN hide_warmups")
    if "bodyweight" in user_cols:
        await _conn.execute("ALTER TABLE users DROP COLUMN bodyweight")
    if "pushes_enabled" not in user_cols:
        await _conn.execute("ALTER TABLE users ADD COLUMN pushes_enabled INTEGER NOT NULL DEFAULT 1")
    if "ai_comments_enabled" not in user_cols:
        # База без колонки — значит, настройки ещё не было ни у кого, и
        # «выбрал сам» тут не бывает: дефолт тот же, что у новичка (см. схему).
        await _conn.execute("ALTER TABLE users ADD COLUMN ai_comments_enabled INTEGER NOT NULL DEFAULT 0")
    if "progression_hint_enabled" not in user_cols:
        await _conn.execute(
            "ALTER TABLE users ADD COLUMN progression_hint_enabled INTEGER NOT NULL DEFAULT 1"
        )
    if "client_workout_pushes_enabled" not in user_cols:
        await _conn.execute(
            "ALTER TABLE users ADD COLUMN client_workout_pushes_enabled INTEGER NOT NULL DEFAULT 1"
        )
    if "exercise_images" not in user_cols:
        await _conn.execute("ALTER TABLE users ADD COLUMN exercise_images TEXT NOT NULL DEFAULT 'drawing'")
    for range_col in ("rep_range_min", "rep_range_max"):
        # NULL — «не выбирал», то есть 5–12 (analytics.user_rep_range).
        if range_col not in user_cols:
            await _conn.execute(f"ALTER TABLE users ADD COLUMN {range_col} INTEGER")
    if "ai_conversation_id" not in user_cols:
        # 1 — тот же номер, который получили все уже накопленные ходы: до этой
        # колонки разговор был ровно один, и он же текущий.
        await _conn.execute(
            "ALTER TABLE users ADD COLUMN ai_conversation_id INTEGER NOT NULL DEFAULT 1"
        )
    if "tz_offset" not in user_cols:
        await _conn.execute("ALTER TABLE users ADD COLUMN tz_offset INTEGER NOT NULL DEFAULT 0")
    if "stickers_enabled" in user_cols:
        # Стикеры-реакции выпилены: их никто не отправлял, а тумблер в настройках
        # обещал их пользователю (см. коммит). Колонку убираем тем же способом,
        # что hide_warmups выше.
        await _conn.execute("ALTER TABLE users DROP COLUMN stickers_enabled")
    if "rank_level_seen" not in user_cols:
        # Последнее объявленное звание. Нужно, чтобы «🎖 Новое звание» показывалось
        # ровно один раз: само звание считается на лету из тренировок и тоннажа,
        # так что без этой отметки карточка объявляла бы его каждый раз.
        await _conn.execute("ALTER TABLE users ADD COLUMN rank_level_seen INTEGER NOT NULL DEFAULT -1")
    for greeting_col in ("coach_greeting_day", "coach_greeting_kind"):
        # Фраза тренера на заставке приложения (coach_greeting.py): на какой
        # местный день и какую фразу уже выбрали. Нужно ради «одна фраза на
        # день»: выбор детерминирован по данным, но данные и часы за день
        # меняются, и без отметки фраза прыгала бы от запуска к запуску.
        if greeting_col not in user_cols:
            await _conn.execute(f"ALTER TABLE users ADD COLUMN {greeting_col} TEXT")
    if "source" not in user_cols:
        # Откуда человек пришёл в бота: метка из deep link'а на первом /start
        # (см. acquisition.py). NULL значит «ещё не размечен» — на этом держится
        # правило первого касания в set_user_source.
        await _conn.execute("ALTER TABLE users ADD COLUMN source TEXT")
        await _conn.execute("ALTER TABLE users ADD COLUMN referrer_id INTEGER")
        # Все, кто зарегистрировался до этой миграции, пришли неизвестно откуда,
        # и узнать это уже нечем. Метим их отдельным источником, а не оставляем
        # NULL: иначе первый же их /start после деплоя записал бы им сегодняшнюю
        # метку, и месячная воронка показала бы толпу «новых» из канала, который
        # их не приводил. Из отчётов эта метка исключена целиком.
        await _conn.execute(
            "UPDATE users SET source = 'legacy' WHERE source IS NULL"
        )
    if "food_macros_enabled" not in user_cols:
        # Тумблер «КБЖУ» бывшего дневника еды. Дневника больше нет, колонку
        # никто не читает и не пишет; осталась, потому что миграции только добавляют.
        await _conn.execute("ALTER TABLE users ADD COLUMN food_macros_enabled INTEGER NOT NULL DEFAULT 1")
    if "e1rm_hint_seen" in user_cols:
        # Counted showings of the e1RM footnote, back when it faded out after a
        # few — it lives permanently on the progress screen now.
        await _conn.execute("ALTER TABLE users DROP COLUMN e1rm_hint_seen")
    if "manual_sets_typed" not in user_cols:
        # Одноразовая подсказка про голосовой ввод (см. схему выше и
        # handlers.workout._maybe_show_voice_hint) — оба поля появляются вместе.
        await _conn.execute("ALTER TABLE users ADD COLUMN manual_sets_typed INTEGER NOT NULL DEFAULT 0")
        await _conn.execute("ALTER TABLE users ADD COLUMN voice_hint_shown INTEGER NOT NULL DEFAULT 0")
    if "reply_keyboard_version" not in user_cols:
        if "reply_keyboard_shown" in user_cols:
            # Superseded by a version counter so future button-set changes can
            # auto-refresh everyone's keyboard instead of only ever showing once.
            await _conn.execute(
                "ALTER TABLE users ADD COLUMN reply_keyboard_version INTEGER NOT NULL DEFAULT 0"
            )
            await _conn.execute(
                "UPDATE users SET reply_keyboard_version = 1 WHERE reply_keyboard_shown = 1"
            )
            await _conn.execute("ALTER TABLE users DROP COLUMN reply_keyboard_shown")
        else:
            await _conn.execute(
                "ALTER TABLE users ADD COLUMN reply_keyboard_version INTEGER NOT NULL DEFAULT 0"
            )
    if "reply_keyboard_lang" not in user_cols:
        # Без бэкфилла: NULL читается как «русская» (см. схему выше), и
        # перешлётся клавиатура только тем, у кого язык уже не русский.
        await _conn.execute("ALTER TABLE users ADD COLUMN reply_keyboard_lang TEXT")
    if "tz_set_by_user" not in user_cols:
        # Ставил ли человек часовой пояс сам (см. handlers.settings.settings_timezone_set)
        # — в отличие от tz_offset, который у новичка теперь и так не ноль
        # (см. config.DEFAULT_TZ_OFFSET), это поле про источник значения, а не
        # про само значение. Нужно, чтобы подсказка под первым пушем (см.
        # engagement._deliver) не лезла к тем, кто пояс уже выбрал осознанно.
        await _conn.execute("ALTER TABLE users ADD COLUMN tz_set_by_user INTEGER NOT NULL DEFAULT 0")
    if "tz_push_hint_shown" not in user_cols:
        # Одноразовая отметка — та же идея, что у voice_hint_shown выше: подсказка
        # «часы сбились — скажи пояс» живёт под первым пушем и не должна
        # повторяться под вторым.
        await _conn.execute("ALTER TABLE users ADD COLUMN tz_push_hint_shown INTEGER NOT NULL DEFAULT 0")
    if "ai_actions_hint_shown" not in user_cols:
        # Одноразовая отметка — та же идея, что voice_hint_shown выше: подсказка
        # «могу и сам записать» живёт под первым ответом AI-тренера и не должна
        # повторяться под вторым (см. handlers.ai_trainer.ACTIONS_HINT_TEXT).
        await _conn.execute(
            "ALTER TABLE users ADD COLUMN ai_actions_hint_shown INTEGER NOT NULL DEFAULT 0"
        )
    if "lang" not in user_cols:
        # Язык интерфейса — для всех, кто зарегистрировался до этой миграции,
        # дефолт 'ru': вся живая база русскоязычная, молча переключать на
        # угаданный язык нельзя.
        await _conn.execute("ALTER TABLE users ADD COLUMN lang TEXT NOT NULL DEFAULT 'ru'")
    if "kcal_goal" not in user_cols:
        # Дневная цель по калориям бывшего дневника еды — больше не читается и
        # не пишется; колонка осталась, потому что миграции только добавляют.
        await _conn.execute("ALTER TABLE users ADD COLUMN kcal_goal INTEGER")
    if "ai_consent_at" not in user_cols:
        # NULL всем существующим: согласие в приложении ещё никто не давал —
        # лист появляется в нём впервые с этой колонкой.
        await _conn.execute("ALTER TABLE users ADD COLUMN ai_consent_at TEXT")
    if "lock_screen_used" not in user_cols:
        # 0 всем существующим: сервер про локскрин до этой колонки ничего не
        # знал, а приложение при первом запуске само досылает свою отметку.
        await _conn.execute(
            "ALTER TABLE users ADD COLUMN lock_screen_used INTEGER NOT NULL DEFAULT 0"
        )
    if "feedback_push_at" not in user_cols:
        await _conn.execute("ALTER TABLE users ADD COLUMN feedback_push_at TEXT")
    if "telegram_linked" not in user_cols:
        # Дефолт 1 — верный ответ и для новой колонки на старой базе: каждая
        # существующая строка заведена настоящим /start, синтетических
        # app-only аккаунтов до этой миграции не существовало.
        await _conn.execute(
            "ALTER TABLE users ADD COLUMN telegram_linked INTEGER NOT NULL DEFAULT 1"
        )
    if "first_name" not in user_cols:
        await _conn.execute("ALTER TABLE users ADD COLUMN first_name TEXT")
    if "ai_model" not in user_cols:
        # Бывший выбор модели тренера; выбора больше нет, колонку никто не читает.
        await _conn.execute("ALTER TABLE users ADD COLUMN ai_model TEXT")
    if "app_since" not in user_cols:
        await _conn.execute("ALTER TABLE users ADD COLUMN app_since TEXT")
        # Кто уже входил в приложение до этой колонки: живой или прошлый токен
        # /v1, привязанное устройство, вход через Apple, app-only аккаунт.
        # Самая ранняя из отметок — «с тех пор приложение у него есть».
        await _conn.execute(
            "UPDATE users SET app_since = COALESCE("
            "(SELECT MIN(created_at) FROM api_tokens a WHERE a.user_id = users.telegram_id), "
            "(SELECT MIN(created_at) FROM push_tokens p WHERE p.user_id = users.telegram_id), "
            "(SELECT MIN(created_at) FROM auth_identities i WHERE i.user_id = users.telegram_id), "
            "CASE WHEN telegram_linked = 0 THEN created_at END) "
            "WHERE app_since IS NULL"
        )

    if "gender" not in user_cols:
        # NULL всем существующим: пол никто не выбирал, угадывать нельзя.
        await _conn.execute("ALTER TABLE users ADD COLUMN gender TEXT")
    if "you_video_milestone" not in user_cols:
        # 0 всем существующим: вехи считаются с выкладки пуша, а прошедшие
        # отсекает окно engagement.YOU_VIDEO_GRACE_DAYS, а не эта колонка.
        await _conn.execute(
            "ALTER TABLE users ADD COLUMN you_video_milestone INTEGER NOT NULL DEFAULT 0"
        )
    if "rest_alert" not in user_cols:
        # Сигнал конца отдыха включён у всех: таймер с целью без сигнала —
        # тот же счётчик вверх, что был.
        await _conn.execute("ALTER TABLE users ADD COLUMN rest_alert INTEGER NOT NULL DEFAULT 1")
    if "rest_default_seconds" not in user_cols:
        await _conn.execute("ALTER TABLE users ADD COLUMN rest_default_seconds INTEGER")
    if "is_guest" not in user_cols:
        # 0 всем существующим: гостевых аккаунтов до этой колонки не было —
        # у каждого app-only аккаунта есть Apple ID или демо-вход.
        await _conn.execute("ALTER TABLE users ADD COLUMN is_guest INTEGER NOT NULL DEFAULT 0")
    if "install_id" not in user_cols:
        await _conn.execute("ALTER TABLE users ADD COLUMN install_id TEXT")

    set_cols = await _column_names("sets")
    if "is_warmup" in set_cols:
        await _conn.execute("ALTER TABLE sets DROP COLUMN is_warmup")

    routine_ex_cols = await _column_names("routine_exercises")
    if "target" not in routine_ex_cols:
        await _conn.execute("ALTER TABLE routine_exercises ADD COLUMN target TEXT")
    if "progression" not in routine_ex_cols:
        # Правило прогрессии для этого упражнения в этой программе, JSON — см.
        # set_routine_exercise_progression. До этого «сделал верх диапазона —
        # добавь 2.5кг» существовало только прозой в ответе AI-тренера и
        # умирало вместе с чатом.
        await _conn.execute("ALTER TABLE routine_exercises ADD COLUMN progression TEXT")

    await _dedupe_exercise_links()
    await _conn.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_block_exercises_unique "
        "ON block_exercises (block_id, exercise_id)"
    )
    await _conn.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_routine_exercises_unique "
        "ON routine_exercises (routine_id, exercise_id)"
    )
    # Обратный ход — «где стоит это упражнение»: usage_count в списках упражнений
    # (list_user_exercises*), фильтр _VISIBLE_EXERCISE_FILTER, объединение дублей.
    # Уникальные индексы выше ведут с block_id/routine_id, и поиск по exercise_id
    # шёл полным обходом индекса на КАЖДУЮ строку списка (SCAN ... COVERING INDEX).
    await _conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_block_exercises_exercise "
        "ON block_exercises (exercise_id, block_id)"
    )
    await _conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_routine_exercises_exercise "
        "ON routine_exercises (exercise_id)"
    )

    routine_cols = await _column_names("routines")
    if "program_name" not in routine_cols:
        await _conn.execute("ALTER TABLE routines ADD COLUMN program_name TEXT")
    if "program_id" not in routine_cols:
        await _conn.execute("ALTER TABLE routines ADD COLUMN program_id INTEGER")
    if "day_order" not in routine_cols:
        await _conn.execute(
            "ALTER TABLE routines ADD COLUMN day_order INTEGER NOT NULL DEFAULT 0"
        )
    # The table may predate the index (and, on a fresh DB, executescript already
    # made it) — either way it has to exist before the one-shot migration starts
    # inserting programs, or the collision it is there to prevent slips through.
    program_cols = await _column_names("programs")
    if "name_key" not in program_cols:
        await _conn.execute("ALTER TABLE programs ADD COLUMN name_key TEXT NOT NULL DEFAULT ''")
    if "description" not in program_cols:
        await _conn.execute("ALTER TABLE programs ADD COLUMN description TEXT")
    if "deload_every_weeks" not in program_cols:
        # Разгрузка каждые N недель (ai_trainer.propose_program): NULL — у
        # программы её нет, как у всех программ до этой колонки.
        await _conn.execute("ALTER TABLE programs ADD COLUMN deload_every_weeks INTEGER")
    await _conn.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_programs_user_name ON programs (user_id, name_key)"
    )
    await _conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_routines_program ON routines (program_id, day_order)"
    )

    push_cols = await _column_names("pushes")
    if "sent_on" not in push_cols:
        await _conn.execute("ALTER TABLE pushes ADD COLUMN sent_on TEXT")
        # Best available approximation for rows sent before the column existed:
        # the server date they were written on.
        await _conn.execute("UPDATE pushes SET sent_on = date(sent_at) WHERE sent_on IS NULL")
    if "channel" not in push_cols:
        await _conn.execute("ALTER TABLE pushes ADD COLUMN channel TEXT")
        # Лучшее приближение для старых строк: у кого есть чат с ботом, тому
        # ушло сообщение в Telegram. Отметки «анонс не нужен» так попадут в
        # tg — старые сутки в сводке и так не пересчитываются.
        await _conn.execute(
            "UPDATE pushes SET channel = 'tg' WHERE channel IS NULL AND telegram_id IN "
            "(SELECT telegram_id FROM users WHERE telegram_linked = 1)"
        )
    if "tg_message_id" not in push_cols:
        await _conn.execute("ALTER TABLE pushes ADD COLUMN tg_message_id INTEGER")
    if "tapped_at" not in push_cols:
        await _conn.execute("ALTER TABLE pushes ADD COLUMN tapped_at TEXT")
    await _conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_pushes_tg_message ON pushes (telegram_id, tg_message_id)"
    )
    # has_announcement_push/count_announcement_recipients/list_announcement_recipients
    # all filter `pushes` by category alone (no telegram_id, no date), and the
    # table only grows — every announcement/report checks its own recipient
    # list against the *whole* table on every call. Added here rather than in
    # the executescript SCHEMA so an existing on-disk DB (already past the
    # CREATE TABLE IF NOT EXISTS) picks it up too.
    await _conn.execute("CREATE INDEX IF NOT EXISTS idx_pushes_category ON pushes (category)")

    # Лента действий стала общей для бота и iOS-приложения: до этого в
    # user_events попадали только события из Telegram, и отличить их было не от
    # чего. Дефолт 'tg' — не заглушка: всё, что накоплено до этой миграции,
    # пришло из бота, и разметить задним числом это можно только так.
    user_event_cols = await _column_names("user_events")
    if "source" not in user_event_cols:
        await _conn.execute(
            "ALTER TABLE user_events ADD COLUMN source TEXT NOT NULL DEFAULT 'tg'"
        )

    conversation_cols = await _column_names("ai_conversation_turns")
    if "conversation_id" not in conversation_cols:
        # Всё, что накоплено до архива, — это один разговор, он же текущий у
        # всех (users.ai_conversation_id тоже приходит с дефолтом 1).
        await _conn.execute(
            "ALTER TABLE ai_conversation_turns "
            "ADD COLUMN conversation_id INTEGER NOT NULL DEFAULT 1"
        )
    # Индекс — здесь, а не в SCHEMA, и безусловно (не внутри `if` выше): у
    # новой базы колонка приходит из CREATE TABLE, у живой — из ALTER строкой
    # выше, и в обоих случаях индекс создаётся уже ПОСЛЕ неё.
    await _conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_ai_conversation_turns_conv "
        "ON ai_conversation_turns (telegram_id, conversation_id, id)"
    )
    if "image_path" not in conversation_cols:
        # Заполнять нечем: ходы, записанные до этой колонки, шли без
        # вложения вообще (фото/видео уезжали в модель и терялись, см.
        # докстринг chat_attachments.py) — им и остаться NULL.
        await _conn.execute("ALTER TABLE ai_conversation_turns ADD COLUMN image_path TEXT")

    identity_cols = await _column_names("auth_identities")
    if "refresh_token" not in identity_cols:
        # Токены Apple для отзыва при удалении аккаунта (см. схему выше). У
        # старых привязок их нет и взять неоткуда — появятся на следующем
        # входе через Apple из сборки, которая шлёт код авторизации.
        await _conn.execute("ALTER TABLE auth_identities ADD COLUMN refresh_token TEXT")
        await _conn.execute("ALTER TABLE auth_identities ADD COLUMN access_token TEXT")
        await _conn.execute("ALTER TABLE auth_identities ADD COLUMN tokens_updated_at TEXT")

    # Игр больше нет, но таблица game_results в схеме осталась (см. SCHEMA) —
    # старые БД доводим до той же формы, что и новые.
    game_cols = await _column_names("game_results")
    if "game" not in game_cols:
        # Старые строки писала только «Кач-Раннер» — им и остаться раннером.
        await _conn.execute("ALTER TABLE game_results ADD COLUMN game TEXT NOT NULL DEFAULT 'runner'")
    if "squad" not in game_cols:
        await _conn.execute("ALTER TABLE game_results ADD COLUMN squad INTEGER NOT NULL DEFAULT 0")
    # Старый idx_game_results_user (telegram_id, distance) не покрывает выборку
    # рекорда по конкретной игре — раннер и отряд ищут максимум в разных
    # колонках (distance / score), и без game первой колонкой SQLite сканит
    # все строки пользователя целиком, включая чужую игру.
    await _conn.execute("DROP INDEX IF EXISTS idx_game_results_user")
    await _conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_game_results_user_game "
        "ON game_results (telegram_id, game)"
    )

    if "fingerprint" not in await _column_names("coach_summaries"):
        # Старым сводкам отпечатка взять неоткуда — остаются NULL и при
        # следующем открытии считаются устаревшими (coach_service.saved_summary).
        await _conn.execute("ALTER TABLE coach_summaries ADD COLUMN fingerprint TEXT")

    if "ua_family" not in await _column_names("site_events"):
        # Семейство User-Agent (site_stats.ua_family) — старым строкам взять
        # неоткуда, остаются NULL.
        await _conn.execute("ALTER TABLE site_events ADD COLUMN ua_family TEXT")

    if "workouts" not in await _column_names("weekly_digests"):
        # Сколько тренировок недели видел разбор тренера: удалили одну после
        # него — текст спорит с цифрами экрана, и «Итог недели» его прячет
        # (weekly_summary._coach_text). Старым разборам взять неоткуда — NULL.
        await _conn.execute("ALTER TABLE weekly_digests ADD COLUMN workouts INTEGER")

    await _conn.commit()


async def close_db() -> None:
    global _conn
    _forget_api_tokens()
    if _conn is not None:
        await _conn.close()
        _conn = None


def is_open() -> bool:
    """База открыта. False — до init_db() или уже после close_db() на остановке
    процесса (деплой): тогда запись «вдогонку» от оборванного вызова писать некуда."""
    return _conn is not None


def conn() -> aiosqlite.Connection:
    assert _conn is not None, "DB not initialized — call init_db() first"
    return _conn


async def _seed_globals() -> None:
    """Reconcile the global muscle groups with MUSCLE_GROUP_PRESETS (idempotent).

    Runs on every startup, like `_sync_exercise_templates`, and for the same
    reason: seeding only into an empty table meant a preset added later
    («Пресс») never reached a deployed database. A preset missing from the DB
    is inserted; one that's there gets the preset's emoji/sort_order and is
    un-archived. The last part matters for «Пресс» specifically: older
    databases already carry a global «Пресс» row that `_migrate_muscle_groups`
    archived back when the preset list had no such group — reviving that row
    (its exercises were all moved out long ago) keeps one global «Пресс»
    instead of adding a second one next to the archived ghost.

    Global groups that are NOT in the presets are left alone: the legacy ones
    are already archived by `_migrate_muscle_groups`, and nothing here should
    delete a row exercises may still point at. User-owned groups
    (`user_id IS NOT NULL`) are never touched here — a user's own «Пресс» is
    handled once, by `_move_default_abs_exercises`.
    """
    db = conn()
    cur = await db.execute(
        "SELECT id, name, emoji, sort_order, is_archived FROM muscle_groups "
        "WHERE user_id IS NULL ORDER BY is_archived, id"
    )
    # Active row first, then the oldest: if a name somehow has several global
    # rows, the one people already see wins.
    by_name: dict[str, aiosqlite.Row] = {}
    for row in await cur.fetchall():
        by_name.setdefault(row["name"], row)
    async with _write_lock:
        changed = False
        for name, emoji, sort_order in MUSCLE_GROUP_PRESETS:
            row = by_name.get(name)
            if row is None:
                await db.execute(
                    "INSERT INTO muscle_groups (user_id, name, emoji, sort_order) "
                    "VALUES (NULL, ?, ?, ?)",
                    (name, emoji, sort_order),
                )
                changed = True
            elif row["is_archived"] or row["emoji"] != emoji or row["sort_order"] != sort_order:
                await db.execute(
                    "UPDATE muscle_groups SET emoji = ?, sort_order = ?, is_archived = 0 "
                    "WHERE id = ?",
                    (emoji, sort_order, row["id"]),
                )
                changed = True
        if changed:
            await db.commit()


async def _sync_exercise_templates() -> None:
    """Reconcile the global template catalog with EXERCISE_TEMPLATES (idempotent).

    Templates (user_id IS NULL, is_template = 1) are a read-only catalog: picking
    one forks an independent user-owned copy (fork_exercise_from_template), so the
    template rows themselves are never referenced by workouts/sets and can be added,
    renamed or removed without touching anyone's history. Running this on every
    startup — rather than seeding once when the table is empty — is what lets an
    edit to EXERCISE_TEMPLATES reach already-deployed databases.

    Reconciliation is declarative: anything in the list but not in the DB is added,
    any global template no longer in the list is removed, and accidental duplicates
    (same group + name) left by older seeds are pruned down to a single row.

    Deliberately NOT localized: this is the one global row per template
    (`user_id IS NULL`), shared by every account regardless of language, and
    it's also the identity `exercise_media`/`exercise_descriptions` and
    `exercises.original_name` are keyed on (see the seed_data module
    docstring) — giving it any language but Russian here would break that key
    for everyone. Localization happens per-user, at the moment a template is
    actually shown or forked (`fork_exercise_from_template`,
    `seed_data.localized_exercise_name`), never on this shared row.
    """
    db = conn()
    groups = await list_muscle_groups(user_id=None, global_only=True)
    group_id_by_name = {g["name"]: g["id"] for g in groups}

    # Desired catalog keyed by (group_id, lower(name)) so matching is case-insensitive.
    desired: dict[tuple[int, str], str] = {}
    for group_name, ex_name in EXERCISE_TEMPLATES:
        group_id = group_id_by_name.get(group_name)
        if group_id is None:
            continue  # group missing (shouldn't happen for presets) — skip rather than orphan
        desired[(group_id, ex_name.lower())] = ex_name

    cur = await db.execute(
        "SELECT id, primary_group_id, name FROM exercises WHERE is_template = 1 AND user_id IS NULL"
    )
    existing = await cur.fetchall()

    kept: set[tuple[int, str]] = set()
    leftovers: list[aiosqlite.Row] = []
    for row in existing:
        key = (row["primary_group_id"], (row["name"] or "").lower())
        if key in desired and key not in kept:
            kept.add(key)  # first row for this catalog entry — keep it
        else:
            leftovers.append(row)

    # Шаблон, у которого поменялась только группа (пресс уехал из «Другое» в
    # «Пресс»), переносится на месте, а не пересоздаётся: id шаблона живёт в
    # уже отправленных кнопках («📋 …» с `ai:tpladd:<id>`) и в открытом
    # каталоге приложения — удалить и завести заново значило бы превратить их
    # в «не найдено». Второй проход, а не в первом цикле: точное совпадение
    # (та же группа) должно победить перенос, в каком бы порядке ни шли строки.
    desired_key_by_name = {lname: (gid, lname) for (gid, lname) in desired}
    to_delete: list[int] = []
    to_regroup: list[tuple[int, int]] = []
    for row in leftovers:
        key = desired_key_by_name.get((row["name"] or "").lower())
        if key is not None and key not in kept:
            kept.add(key)
            to_regroup.append((key[0], row["id"]))
        else:
            to_delete.append(row["id"])  # obsolete entry, or a duplicate of a kept one

    to_insert = [(gid, name) for (gid, _lname), name in desired.items() if (gid, _lname) not in kept]

    if not to_delete and not to_insert and not to_regroup:
        async with _write_lock:
            for ex_name, (load, factor) in BODYWEIGHT_TEMPLATES.items():
                await db.execute(
                    "UPDATE exercises SET bodyweight_load = ?, bodyweight_factor = ? "
                    "WHERE is_template = 1 AND user_id IS NULL AND name = ? "
                    "AND (bodyweight_load != ? OR bodyweight_factor != ?)",
                    (load, factor, ex_name, load, factor),
                )
            await _sync_template_measures(db)
            await db.commit()
        return

    async with _write_lock:
        for ex_id in to_delete:
            await db.execute("DELETE FROM exercises WHERE id = ?", (ex_id,))
        for group_id, ex_id in to_regroup:
            await db.execute(
                "UPDATE exercises SET primary_group_id = ? WHERE id = ?", (group_id, ex_id)
            )
        for group_id, ex_name in to_insert:
            display_name = build_display_name(ex_name)
            load, factor = BODYWEIGHT_TEMPLATES.get(ex_name, ("none", 1.0))
            await db.execute(
                "INSERT INTO exercises "
                "(user_id, name, primary_group_id, display_name, original_name, is_template, "
                " bodyweight_load, bodyweight_factor, created_at) "
                "VALUES (NULL, ?, ?, ?, ?, 1, ?, ?, ?)",
                (ex_name, group_id, display_name, ex_name, load, factor, now_iso()),
            )
        # Режим нагрузки правится и у шаблонов, которые уже лежат в базе: список
        # BODYWEIGHT_TEMPLATES может пополниться, а шаблоны пересоздаются только
        # когда меняется их имя или группа.
        for ex_name, (load, factor) in BODYWEIGHT_TEMPLATES.items():
            await db.execute(
                "UPDATE exercises SET bodyweight_load = ?, bodyweight_factor = ? "
                "WHERE is_template = 1 AND user_id IS NULL AND name = ?",
                (load, factor, ex_name),
            )
        await _sync_template_measures(db)
        await db.commit()


async def _sync_template_measures(db) -> None:
    """`measure` шаблонов каталога — по CARDIO_TEMPLATES (кардио) и NULL у
    остальных. Под _write_lock вызывающего, без commit."""
    names = sorted(CARDIO_TEMPLATES)
    marks = _placeholders(names)
    await db.execute(
        f"UPDATE exercises SET measure = ? WHERE is_template = 1 AND user_id IS NULL "
        f"AND name IN ({marks}) AND measure IS NOT ?",
        (MEASURE_CARDIO, *names, MEASURE_CARDIO),
    )
    await db.execute(
        f"UPDATE exercises SET measure = NULL WHERE is_template = 1 AND user_id IS NULL "
        f"AND name NOT IN ({marks}) AND measure IS NOT NULL",
        tuple(names),
    )


# Bumped whenever a one-shot migration is added to _run_one_shot_migrations.
_SCHEMA_VERSION = 19


async def _run_one_shot_migrations() -> None:
    """Run migrations that must happen exactly once per database.

    Unlike the idempotent column adds in `_migrate_schema`, these rewrite user
    data based on what it looks like *right now*, so re-running them on every
    startup would keep re-applying them to rows the user has since created.
    `PRAGMA user_version` is SQLite's built-in slot for tracking this.
    """
    cur = await _conn.execute("PRAGMA user_version")
    (version,) = await cur.fetchone()
    if version >= _SCHEMA_VERSION:
        return
    if version < 1:
        await _backfill_seeded_from_program()
    if version < 2:
        await _group_prefixed_program_days()
    if version < 3:
        await _group_program_days_saved_together()
    if version < 4:
        # Must run last of the four: the three above are what put `program_name`
        # on the rows this one reads.
        await _migrate_programs_from_names()
    if version < 5:
        await _backfill_bodyweight_load()
    if version < 6:
        await _move_default_abs_exercises()
    if version < 12:
        # v7 — первый заход («Верх / Низ — 4 дня» → «Верх / Низ»), v8 — эмодзи
        # перед «Всё тело — 2 дня» и «Верх / Низ», v10 — «Толкай / Тяни / Ноги»
        # → «Push/Pull/Legs (жим, тяга, ноги)» вместе с именами дней, v11 (на
        # проде, откачена) снимала эмодзи со всех имён, v12 возвращает их тем
        # копиям, которые v11 успела переписать: та же
        # миграция по дополненной seed_data.LEGACY_PROGRAM_TEXTS. Идемпотентна —
        # базе, прошедшей v7/v8, повтор ничего лишнего не перепишет.
        await _migrate_legacy_catalog_program_texts()
    if version < 9:
        await _move_ungrouped_exercises_to_other()
    if version < 13:
        await _relocalize_old_coach_copies()
    if version < 14:
        await _turn_off_ai_comments_for_everyone()
    if version < 15:
        await _reset_e1rm_formula_to_epley()
    if version < 16:
        await _show_extra_stats_for_everyone()
    if version < 17:
        await _sync_bodyweight_load_of_old_copies()
    if version < 18:
        # После v17: она ставит старым копиям режим каталога, и только тогда
        # «Подтягивания» узнаются как «только повторы».
        await _move_weighted_sets_to_weighted_variant()
    if version < 19:
        # Турецкий каталог упражнений: английский жаргон → турецкие имена.
        await _relocalize_legacy_exercise_names()
    # Not parameterizable — SQLite only accepts a literal here. The value is an
    # internal constant, never user input.
    await _conn.execute(f"PRAGMA user_version = {_SCHEMA_VERSION}")
    await _conn.commit()


async def _show_extra_stats_for_everyone() -> None:
    """e1RM на карточке тренировки — у всех и всегда (владелец): тумблер
    «e1RM на карточке» снят из настроек бота и приложения. Колонка
    `users.show_extra_stats` остаётся — её читают карточка и подсказка e1RM,
    просто нуля в ней больше никто не пишет."""
    await _conn.execute("UPDATE users SET show_extra_stats = 1 WHERE show_extra_stats != 1")
    await _conn.commit()


async def _reset_e1rm_formula_to_epley() -> None:
    """Формула e1RM — Эпли у всех (владелец): выбор Эпли/Бжицки снят из
    настроек бота и приложения. Разница — 3–4% на малых повторах, а термин в
    настройках только путал. Переключившимся на Бжицки тоже показываем Эпли.
    Колонка `users.e1rm_formula` остаётся — по ней по-прежнему читают
    расчёты, просто других значений больше не пишет никто."""
    await _conn.execute("UPDATE users SET e1rm_formula = 'epley' WHERE e1rm_formula != 'epley'")
    await _conn.commit()


async def _move_ungrouped_exercises_to_other() -> None:
    """Упражнения без группы мышц — во встроенную «Другое».

    Решение владельца: упражнения без группы быть не должно. Такое не видно в
    «Моих упражнениях» (список идёт по группам), а в недельном объёме оно
    стояло строкой «Без группы». Новые пути создания его больше не заводят
    (`create_exercise` сам подставляет «Другое»), а эта миграция подбирает
    то, что уже успело накопиться. Идемпотентна: повтор найдёт ноль строк.
    """
    other_id = await other_muscle_group_id()
    if other_id is None:
        return
    await _conn.execute(
        "UPDATE exercises SET primary_group_id = ? WHERE primary_group_id IS NULL",
        (other_id,),
    )
    await _conn.commit()


async def builtin_muscle_group_id(name: str) -> Optional[int]:
    """Id встроенной группы мышц по её русской идентичности («Плечи») или None."""
    cur = await conn().execute(
        "SELECT id FROM muscle_groups WHERE user_id IS NULL AND name = ? "
        "ORDER BY is_archived, id LIMIT 1",
        (name,),
    )
    row = await cur.fetchone()
    return row["id"] if row else None


async def cardio_muscle_group_id() -> Optional[int]:
    """Id встроенной группы «Кардио» — куда падает кардио без группы."""
    cur = await conn().execute(
        "SELECT id FROM muscle_groups WHERE user_id IS NULL AND name = ? "
        "ORDER BY is_archived, id LIMIT 1",
        (CARDIO_GROUP_NAME,),
    )
    row = await cur.fetchone()
    return row["id"] if row else await other_muscle_group_id()


async def measure_for_new_exercise(group_id: Optional[int]) -> Optional[str]:
    """`measure` своего упражнения, которое заводят в группе `group_id`:
    во встроенной «Кардио» — MEASURE_CARDIO (бег, заведённый в «Кардио»,
    меряется временем без отдельного переключателя), в остальных — None."""
    if group_id is None:
        return None
    cur = await conn().execute(
        "SELECT 1 FROM muscle_groups WHERE id = ? AND user_id IS NULL AND name = ?",
        (group_id, CARDIO_GROUP_NAME),
    )
    return MEASURE_CARDIO if await cur.fetchone() is not None else None


async def other_muscle_group_id() -> Optional[int]:
    """Id встроенной группы «Другое» — куда падает упражнение без группы."""
    cur = await conn().execute(
        "SELECT id FROM muscle_groups WHERE user_id IS NULL AND name = ? "
        "ORDER BY is_archived, id LIMIT 1",
        (OTHER_GROUP_NAME,),
    )
    row = await cur.fetchone()
    return row["id"] if row else None


async def _move_default_abs_exercises() -> None:
    """Переложить пресс атлетов из «Другое» в новую встроенную группу «Пресс».

    Каталог переехал сам (`_sync_exercise_templates`), но у каждого атлета
    лежат свои копии шаблонов (`fork_exercise_from_template`), и их группа —
    собственное поле строки, унаследованное в момент форка. Без этой миграции
    новичок получал бы планку в «Пресс», а человек с полугодом истории — всё
    так же в «Другое».

    Что переезжает — упражнение атлета, чья идентичность (`original_name`, см.
    seed_data) — шаблон из группы «Пресс», и которое лежит РОВНО в глобальной
    «Другое», то есть там, куда его положил каталог. Отдельного флага «группу
    меняли руками» в базе нет (`update_exercise_group` просто пишет новое
    значение), поэтому это единственный честный признак нетронутости: кто
    перенёс планку в «Ноги» или в свою группу, тот её там и найдёт. Переименование
    не мешает — `original_name` от него не меняется. Своё упражнение, которое
    атлет сам завёл под каталожным именем («Планка» руками, в «Другое»),
    неотличимо от форка — у него тот же `original_name` — и переезжает тоже:
    фото и техника к нему и так уже цеплялись как к каталожному.

    Своя группа атлета с именем встроенной («Пресс», «Abs» — сверка та же, что
    у `POST /v1/muscle-groups`, через `canonical_muscle_group_name`) сливается
    со встроенной: её упражнения переезжают в глобальный «Пресс», сама она
    архивируется (не удаляется). Иначе в каждом выборе группы и на панели
    недельного объёма стояло бы два «Пресс» подряд, а подходы делились бы между
    ними. Подходы привязаны к упражнению, а не к группе — теряться нечему.

    One-shot: иначе атлет, который после миграции сознательно вернул планку в
    «Другое», на следующем рестарте снова находил бы её в «Пресс».
    """
    cur = await _conn.execute(
        "SELECT id, name FROM muscle_groups WHERE user_id IS NULL AND is_archived = 0"
    )
    global_ids = {r["name"]: r["id"] for r in await cur.fetchall()}
    abs_id = global_ids.get(ABS_GROUP_NAME)
    other_id = global_ids.get("Другое")
    if abs_id is None:
        return

    cur = await _conn.execute(
        "SELECT id, name FROM muscle_groups WHERE user_id IS NOT NULL AND is_archived = 0"
    )
    own_abs = [
        r["id"] for r in await cur.fetchall()
        if canonical_muscle_group_name(r["name"]) == ABS_GROUP_NAME
    ]

    abs_identities = {
        _fold_exercise_name(name) for group, name in EXERCISE_TEMPLATES if group == ABS_GROUP_NAME
    }
    to_move: list[int] = []
    if other_id is not None:
        cur = await _conn.execute(
            "SELECT id, original_name FROM exercises "
            "WHERE user_id IS NOT NULL AND is_template = 0 AND primary_group_id = ?",
            (other_id,),
        )
        to_move = [
            r["id"] for r in await cur.fetchall()
            if r["original_name"] and _fold_exercise_name(r["original_name"]) in abs_identities
        ]

    if not own_abs and not to_move:
        return
    async with _write_lock:
        for group_id in own_abs:
            await _conn.execute(
                "UPDATE exercises SET primary_group_id = ? WHERE primary_group_id = ?",
                (abs_id, group_id),
            )
            await _conn.execute("UPDATE muscle_groups SET is_archived = 1 WHERE id = ?", (group_id,))
        for ex_id in to_move:
            await _conn.execute(
                "UPDATE exercises SET primary_group_id = ? WHERE id = ?", (abs_id, ex_id)
            )
        await _conn.commit()
    logger.info(
        "_move_default_abs_exercises: moved %s exercises, merged %s own abs groups",
        len(to_move), len(own_abs),
    )


async def _migrate_legacy_catalog_program_texts() -> None:
    """Каталожные копии программ со старым текстом из каталога → текущий.

    Копия программы — снимок имени и описания на момент «➕ Добавить себе».
    Когда каталог переименовал «Верх / Низ — 4 дня» в «Верх / Низ» (а потом
    дописал эмодзи к ней и к «Всё тело — 2 дня»), старые
    копии остались под прежним именем, и проверка «уже есть такая программа»
    (find_program_by_name по текущему имени — в боте и в /v1) их больше не
    находила: второй тап заводил дубль. Переписываем только то, что всё ещё
    дословно совпадает с прежним каталожным текстом (seed_data.
    LEGACY_PROGRAM_TEXTS) и помечено source='catalog' с тем же source_ref:
    своё имя, данное человеком, не трогаем. Занятое новое имя (у атлета уже
    есть своя «Верх / Низ») — пропуск, а не слияние, как в rename_program_by_id.
    Имена дней («Толкай» → «Жим») — по тому же правилу, в днях каталожных копий.
    """
    renamed = described = days_renamed = 0
    for (key, lang), fields in LEGACY_PROGRAM_TEXTS.items():
        if key not in PROGRAM_BY_KEY:
            continue
        new_name = localized_program_name(key, lang)
        for old_name in fields.get("name", ()):
            cur = await _conn.execute(
                "SELECT id FROM programs WHERE source = 'catalog' AND source_ref = ? AND name = ?",
                (key, old_name),
            )
            for row in await cur.fetchall():
                try:
                    await _conn.execute(
                        "UPDATE programs SET name = ?, name_key = ? WHERE id = ?",
                        (new_name, _program_key(new_name), row["id"]),
                    )
                    renamed += 1
                except aiosqlite.IntegrityError:
                    continue
        new_description = _catalog_program_description(key, lang)
        for old_description in fields.get("description", ()):
            cur = await _conn.execute(
                "UPDATE programs SET description = ? "
                "WHERE source = 'catalog' AND source_ref = ? AND description = ?",
                (new_description, key, clean_program_description(old_description)),
            )
            described += cur.rowcount or 0
        # Имя дня — тоже снимок (routines.name). История тренировок держится
        # за routines.id, а не за имя, так что переименование её не разводит.
        # Своё имя дня, данное человеком, не совпадёт с прежним каталожным —
        # и останется как было.
        for day_index in range(len(PROGRAM_BY_KEY[key]["days"])):
            new_day = localized_program_day_name(key, day_index, lang)
            for old_day in fields.get(f"day.{day_index}", ()):
                cur = await _conn.execute(
                    "UPDATE routines SET name = ? WHERE name = ? AND program_id IN ("
                    "SELECT id FROM programs WHERE source = 'catalog' AND source_ref = ?)",
                    (new_day, old_day, key),
                )
                days_renamed += cur.rowcount or 0
    await _conn.commit()
    if renamed or described or days_renamed:
        logger.info(
            "legacy catalog program texts: renamed %s, descriptions %s, days %s",
            renamed, described, days_renamed,
        )


async def _backfill_bodyweight_load() -> None:
    """Проставить снимок нагрузки историческим подходам с собственным весом.

    До этой миграции подтягивания лежали как «0×12»: нулевой тоннаж, нулевой
    e1RM, плоский график у человека, который за полгода дошёл с пяти повторов до
    двенадцати. Вес тела бот всё это время знал — `bodyweight_logs`, — просто
    ни во что его не включал.

    Берём взвешивание, ближайшее к дате подхода и не позже неё (bodyweight_at):
    подход из марта не должен пересчитываться от июньского веса. У кого
    взвешиваний нет вовсе, строки остаются с NULL и считаются как раньше —
    выдумывать массу человека мы не будем.

    One-shot: дальше снимок ставится при записи подхода (_load_weight_for).
    """
    await _fill_null_bodyweight_loads()
    await _conn.commit()


async def _sync_bodyweight_load_of_old_copies() -> int:
    """Режим нагрузки каталога — старым копиям, заведённым до колонки
    `bodyweight_load`: им досталось 'none' по умолчанию, и «Подтягивания»,
    записанные полгода, жили как железо — «0кг ×» в трекере, «0×14» в ленте,
    вес можно ввести, — пока свежая копия того же движения была «только
    повторы» (владелец: «подтягивания почему ввод через 0»).

    Копия узнаётся по идентичности каталога (`original_name`, у своего
    упражнения без неё — по имени). Свои упражнения с этим именем и копии,
    режим которых уже не 'none', не трогаются. Подходам своим весом сразу
    ставится снимок нагрузки (`_fill_null_bodyweight_loads`)."""
    loads = {_fold_identity(name): value for name, value in BODYWEIGHT_TEMPLATES.items()}
    cur = await _conn.execute(
        "SELECT id, name, original_name FROM exercises "
        "WHERE user_id IS NOT NULL AND is_template = 0 AND bodyweight_load = 'none'"
    )
    fixed = 0
    for row in await cur.fetchall():
        identity = row["original_name"] or row["name"]
        load = loads.get(_fold_identity(identity or ""))
        if load is None:
            continue
        await _conn.execute(
            "UPDATE exercises SET bodyweight_load = ?, bodyweight_factor = ? WHERE id = ?",
            (load[0], load[1], row["id"]),
        )
        fixed += 1
    await _fill_null_bodyweight_loads()
    await _conn.commit()
    logger.info("bodyweight_load synced for %s old copies", fixed)
    return fixed


async def weighted_variant_copy(
    user_id: int, variant_name: str
) -> tuple[Optional[int], Optional[str]]:
    """Своя копия варианта «с весом» (seed_data.weighted_variant_for) — куда
    ложатся подходы с поясом упражнения «только повторы». Одна точка у
    миграции v18 и у импорта истории.

    По идентичности (`original_name`): есть — она, из архива возвращается
    (подходы в ней должны быть видны); нет — заводится из шаблона каталога
    так же, как это делает приложение (fork_exercise_from_template, имя на
    языке атлета). Возвращает (id, как: "found" | "revived" | "forked" —
    заведена сейчас), или
    (None, None), если шаблона в каталоге нет."""
    target = await find_exercise_by_original_name(user_id, variant_name)
    if target is not None:
        if target["is_archived"]:
            await _revive_existing_exercise(target, target["primary_group_id"])
            return target["id"], "revived"
        return target["id"], "found"
    cur = await conn().execute(
        "SELECT id FROM exercises WHERE is_template = 1 AND user_id IS NULL AND name = ?",
        (variant_name,),
    )
    template = await cur.fetchone()
    if template is None:
        return None, None
    # fork может и не завести строку: create_exercise отдаёт уже живущее у
    # атлета упражнение с тем же показанным именем. "forked" — только новая
    # строка (импорт по нему решает, помечать ли её своей пачкой).
    cur = await conn().execute("SELECT COALESCE(MAX(id), 0) FROM exercises")
    (last_id,) = await cur.fetchone()
    ex_id = await fork_exercise_from_template(user_id, template["id"])
    return ex_id, "forked" if ex_id > last_id else "found"


async def _move_weighted_sets_to_weighted_variant() -> dict[str, int]:
    """Подходы с поясом — из «только повторы» в вариант «с весом» (владелец).

    С v17 упражнения своим весом без доп. веса (seed_data.is_reps_only) веса
    не принимают: «Подтягивания» с 10 кг — это «Подтягивания с весом»
    (seed_data.weighted_variant_for). Старые подходы с весом > 0 лежали в
    простом упражнении, и у обоих выходила смешанная история. Здесь каждый
    такой подход переезжает в свою копию варианта — найденную по
    идентичности (`original_name`; архивная возвращается из архива) или
    заведённую из каталога так же, как это делает приложение
    (fork_exercise_from_template: имя на языке атлета).

    По тренировке и блоку:
    - все подходы упражнения в блоке с весом, а варианта в тренировке нет —
      блок просто сменяет упражнение на месте (порядок, суперсет, раунды и
      order_in_round не трогаются);
    - иначе (в блоке остались подходы без веса, или вариант в тренировке уже
      есть) подходы с весом дописываются в блок варианта — тот же блок, если
      вариант в нём, иначе первый его блок в тренировке, иначе новый
      одиночный блок сразу за исходным — раундами после уже записанных. Без
      веса остаются на месте; пропуски в round_index — как после удаления
      подхода. Опустевшее место упражнения в блоке убирается, опустевший
      блок — тоже.
    - заметка к упражнению в тренировке уезжает с ним, только если простого
      упражнения в этой тренировке не осталось (склеивается с заметкой
      варианта, если та уже есть).
    Снимок нагрузки (load_weight) сохраняется, если режим нагрузки у обоих
    одинаковый (у подтягиваний — 'full' × 1.0), иначе пересчитывается по
    взвешиванию на дату (_fill_null_bodyweight_loads).

    Идёт по всем тренировкам, включая перенесённые импортом (import_batch_id
    у тренировки остаётся, новый блок принадлежит ей же и уйдёт при «Отменить
    импорт»), кроме открытой: её блоки и упражнения держит FSM/приложение.
    Событий жизненного цикла не пишет — это перенос данных, а не действие.
    Повтор безопасен: подходов с весом в «только повторы» после неё нет, а
    копия варианта находится по идентичности, второй не заводится.
    Упражнение, которое не удалось перенести, откатывается целиком и
    пропускается с записью в лог — старт бота из-за него не падает.
    """
    stats = {
        "exercises": 0, "workouts": 0, "sets": 0, "forked": 0, "revived": 0,
        "blocks_created": 0, "blocks_removed": 0, "notes_moved": 0,
        "skipped_active": 0, "no_template": 0, "failed": 0,
    }
    cur = await _conn.execute(
        "SELECT e.* FROM exercises e "
        "WHERE e.user_id IS NOT NULL AND e.is_template = 0 AND e.bodyweight_load != 'none' "
        "AND EXISTS (SELECT 1 FROM sets s WHERE s.exercise_id = e.id AND s.weight > 0) "
        "ORDER BY e.user_id, e.id"
    )
    sources = [
        row for row in await cur.fetchall()
        if exercise_is_reps_only(row) and weighted_variant_for(row["original_name"]) is not None
    ]
    for source in sources:
        user_id = source["user_id"]
        cur = await _conn.execute(
            "SELECT DISTINCT w.id, w.status, w.started_at FROM sets s "
            "JOIN workout_blocks b ON b.id = s.block_id "
            "JOIN workouts w ON w.id = b.workout_id "
            "WHERE s.exercise_id = ? AND s.weight > 0 AND w.user_id = ? ORDER BY w.id",
            (source["id"], user_id),
        )
        workouts = await cur.fetchall()
        stats["skipped_active"] += sum(1 for w in workouts if w["status"] == "active")
        workouts = [w for w in workouts if w["status"] != "active"]
        if not workouts:
            continue
        variant_name = weighted_variant_for(source["original_name"])
        target_id, how = await weighted_variant_copy(user_id, variant_name)
        if target_id is None:
            stats["no_template"] += 1
            logger.warning("weighted variant %r has no catalog template", variant_name)
            continue
        if how in ("forked", "revived"):
            stats[how] += 1
        target = await get_exercise(target_id)
        keep_load = (source["bodyweight_load"], source["bodyweight_factor"]) == (
            target["bodyweight_load"], target["bodyweight_factor"]
        )
        try:
            moved = 0
            for workout in workouts:
                result = await _move_weighted_sets_in_workout(
                    workout["id"], source["id"], target_id, keep_load
                )
                moved += result["sets"]
                stats["blocks_created"] += result["blocks_created"]
                stats["blocks_removed"] += result["blocks_removed"]
                stats["notes_moved"] += result["notes_moved"]
            if not keep_load:
                await _fill_null_bodyweight_loads(user_id)
            latest = max(w["started_at"] for w in workouts)
            await _conn.execute(
                "UPDATE exercises SET last_used_at = ? "
                "WHERE id = ? AND (last_used_at IS NULL OR last_used_at < ?)",
                (latest, target_id, latest),
            )
            await _conn.commit()
        except Exception:
            await _conn.rollback()
            stats["failed"] += 1
            logger.exception(
                "moving weighted sets of exercise %s to %s failed", source["id"], target_id
            )
            continue
        stats["exercises"] += 1
        stats["workouts"] += len(workouts)
        stats["sets"] += moved
    logger.info("weighted sets moved to the weighted variant: %s", stats)
    return stats


async def _move_weighted_sets_in_workout(
    workout_id: int, source_id: int, target_id: int, keep_load: bool
) -> dict[str, int]:
    """Тело `_move_weighted_sets_to_weighted_variant` для одной тренировки.
    Без commit — вызывающий держит транзакцию на всё упражнение."""
    result = {"sets": 0, "blocks_created": 0, "blocks_removed": 0, "notes_moved": 0}
    load_sql = "" if keep_load else ", load_weight = NULL"
    cur = await _conn.execute(
        "SELECT DISTINCT b.id, b.order_index FROM sets s "
        "JOIN workout_blocks b ON b.id = s.block_id "
        "WHERE b.workout_id = ? AND s.exercise_id = ? AND s.weight > 0 "
        "ORDER BY b.order_index, b.id",
        (workout_id, source_id),
    )
    for block in await cur.fetchall():
        block_id = block["id"]
        q = await _conn.execute(
            "SELECT id FROM sets WHERE block_id = ? AND exercise_id = ? AND weight > 0 "
            "ORDER BY round_index, order_in_round, id",
            (block_id, source_id),
        )
        weighted = [r["id"] for r in await q.fetchall()]
        q = await _conn.execute(
            "SELECT 1 FROM sets WHERE block_id = ? AND exercise_id = ? AND weight <= 0 LIMIT 1",
            (block_id, source_id),
        )
        has_plain = await q.fetchone() is not None
        # Блок варианта в этой тренировке: этот же, если вариант уже в нём
        # (суперсет простого и «с весом»), иначе первый по порядку.
        q = await _conn.execute(
            "SELECT b.id FROM workout_blocks b JOIN block_exercises be ON be.block_id = b.id "
            "WHERE b.workout_id = ? AND be.exercise_id = ? "
            "ORDER BY (b.id = ?) DESC, b.order_index, b.id LIMIT 1",
            (workout_id, target_id, block_id),
        )
        row = await q.fetchone()
        target_block = row["id"] if row else None

        if not has_plain and target_block is None:
            # Весь блок упражнения — с весом: меняем упражнение на месте.
            await _conn.execute(
                "UPDATE block_exercises SET exercise_id = ? WHERE block_id = ? AND exercise_id = ?",
                (target_id, block_id, source_id),
            )
            await _conn.execute(
                f"UPDATE sets SET exercise_id = ?{load_sql} "
                f"WHERE id IN ({_placeholders(weighted)})",
                (target_id, *weighted),
            )
            result["sets"] += len(weighted)
            continue

        if target_block is None:
            await _conn.execute(
                "UPDATE workout_blocks SET order_index = order_index + 1 "
                "WHERE workout_id = ? AND order_index > ?",
                (workout_id, block["order_index"]),
            )
            ins = await _conn.execute(
                "INSERT INTO workout_blocks (workout_id, order_index, type) VALUES (?, ?, 'single')",
                (workout_id, block["order_index"] + 1),
            )
            target_block = ins.lastrowid
            await _conn.execute(
                "INSERT INTO block_exercises (block_id, exercise_id, order_in_block) VALUES (?, ?, 0)",
                (target_block, target_id),
            )
            result["blocks_created"] += 1
        q = await _conn.execute(
            "SELECT order_in_block FROM block_exercises WHERE block_id = ? AND exercise_id = ?",
            (target_block, target_id),
        )
        order_in_round = (await q.fetchone())["order_in_block"]
        q = await _conn.execute(
            "SELECT COALESCE(MAX(round_index), 0) FROM sets WHERE block_id = ? AND exercise_id = ?",
            (target_block, target_id),
        )
        (base,) = await q.fetchone()
        for offset, set_id in enumerate(weighted, start=1):
            await _conn.execute(
                f"UPDATE sets SET exercise_id = ?, block_id = ?, round_index = ?, "
                f"order_in_round = ?{load_sql} WHERE id = ?",
                (target_id, target_block, base + offset, order_in_round, set_id),
            )
        result["sets"] += len(weighted)
        if has_plain:
            continue
        # Простого упражнения в этом блоке не осталось — его место в блоке уходит.
        await _conn.execute(
            "DELETE FROM block_exercises WHERE block_id = ? AND exercise_id = ?",
            (block_id, source_id),
        )
        q = await _conn.execute(
            "SELECT (SELECT COUNT(*) FROM block_exercises WHERE block_id = ?) AS exercises, "
            "(SELECT COUNT(*) FROM sets WHERE block_id = ?) AS sets",
            (block_id, block_id),
        )
        left = await q.fetchone()
        if left["exercises"] == 0 and left["sets"] == 0:
            await _conn.execute("DELETE FROM workout_blocks WHERE id = ?", (block_id,))
            result["blocks_removed"] += 1
        elif left["exercises"] == 1:
            await _conn.execute(
                "UPDATE workout_blocks SET type = 'single' WHERE id = ? AND type = 'superset'",
                (block_id,),
            )

    # Заметка к упражнению в этой тренировке — за ним, если простого здесь не
    # осталось; иначе она про оставшиеся подходы и остаётся на месте.
    cur = await _conn.execute(
        "SELECT 1 FROM block_exercises be JOIN workout_blocks b ON b.id = be.block_id "
        "WHERE b.workout_id = ? AND be.exercise_id = ? LIMIT 1",
        (workout_id, source_id),
    )
    if await cur.fetchone() is None:
        cur = await _conn.execute(
            "SELECT exercise_id, note FROM exercise_notes "
            "WHERE workout_id = ? AND exercise_id IN (?, ?)",
            (workout_id, source_id, target_id),
        )
        notes = {r["exercise_id"]: r["note"] for r in await cur.fetchall()}
        if source_id in notes:
            own = notes.get(target_id)
            note = notes[source_id] if not own or own == notes[source_id] else f"{own}\n{notes[source_id]}"
            await _conn.execute(
                "INSERT INTO exercise_notes (workout_id, exercise_id, note) VALUES (?, ?, ?) "
                "ON CONFLICT (workout_id, exercise_id) DO UPDATE SET note = excluded.note",
                (workout_id, target_id, note),
            )
            await _conn.execute(
                "DELETE FROM exercise_notes WHERE workout_id = ? AND exercise_id = ?",
                (workout_id, source_id),
            )
            result["notes_moved"] += 1
    return result


async def _fill_null_bodyweight_loads(user_id: Optional[int] = None) -> int:
    """Тело `_backfill_bodyweight_load`: подходам своим весом без снимка
    нагрузки (load_weight IS NULL) — нагрузку по взвешиванию на их дату.
    `user_id` — только этому атлету: так его первый ответ «сколько весишь»
    (add_bodyweight_log) дозаполняет всю его историю. Без commit — вызывающий
    держит транзакцию. Возвращает число пересчитанных подходов."""
    sql = (
        "SELECT s.id, s.weight, s.created_at, e.user_id, "
        "       e.bodyweight_load, e.bodyweight_factor "
        "FROM sets s JOIN exercises e ON e.id = s.exercise_id "
        "WHERE s.load_weight IS NULL AND e.bodyweight_load != 'none' AND e.user_id IS NOT NULL"
    )
    params: tuple = ()
    if user_id is not None:
        sql += " AND e.user_id = ?"
        params = (user_id,)
    cur = await _conn.execute(sql, params)
    rows = await cur.fetchall()
    if not rows:
        return 0
    # Взвешивания читаются пачкой на пользователя: у активного аккаунта таких
    # подходов тысячи, и запрос на каждый — это минуты на старте бота.
    logs: dict[int, list[tuple[str, float]]] = {}
    for row in rows:
        if row["user_id"] not in logs:
            log_cur = await _conn.execute(
                "SELECT logged_at, weight FROM bodyweight_logs WHERE telegram_id = ? "
                "ORDER BY logged_at, id",
                (row["user_id"],),
            )
            logs[row["user_id"]] = [(r["logged_at"], r["weight"]) for r in await log_cur.fetchall()]

    filled = 0
    for row in rows:
        entries = logs.get(row["user_id"]) or []
        if not entries:
            continue
        earlier = [w for at, w in entries if at <= (row["created_at"] or "")]
        bodyweight = earlier[-1] if earlier else entries[0][1]
        await _conn.execute(
            "UPDATE sets SET load_weight = ? WHERE id = ?",
            (
                effective_load(
                    row["weight"], bodyweight, row["bodyweight_load"], row["bodyweight_factor"]
                ),
                row["id"],
            ),
        )
        filled += 1
    return filled


async def _migrate_programs_from_names() -> None:
    """Give every existing program a row of its own (see the `programs` table).

    Until now a program was the string its days shared, so this reads the
    distinct (user_id, program_name) pairs and mints one `programs` row per
    pair, then points the days at it. `day_order` becomes the position in
    ascending id — which is exactly what the old `list_program_days` already
    treated as day order, so nobody's days get shuffled by the move.

    Case matters here in a way it didn't before: the new unique index folds
    case, but the old grouping didn't, so a user with both «Сплит» and «сплит»
    had two programs and can only be given one. They are merged rather than
    dropped — the alternative is inventing a name for the loser — and the days
    of both keep their own names, so nothing becomes unreachable. This is also
    the state that made the old resolver delete the wrong program, so merging
    is the outcome the user was already living with, minus the data loss.

    One-shot (see `_run_one_shot_migrations`): afterwards programs are created
    by get_or_create_program and `program_name` stops being written at all.
    """
    cur = await _conn.execute(
        "SELECT id, user_id, program_name, created_at FROM routines "
        "WHERE program_name IS NOT NULL AND program_name != '' AND program_id IS NULL "
        "ORDER BY id"
    )
    rows = await cur.fetchall()
    if not rows:
        return
    program_ids: dict[tuple[int, str], int] = {}
    day_counts: dict[int, int] = {}
    for row in rows:
        key = (row["user_id"], _program_key(row["program_name"]))
        program_id = program_ids.get(key)
        if program_id is None:
            inserted = await _conn.execute(
                "INSERT INTO programs (user_id, name, name_key, created_at, source) "
                "VALUES (?, ?, ?, ?, 'manual')",
                (row["user_id"], row["program_name"].strip(), key[1], row["created_at"]),
            )
            program_id = inserted.lastrowid
            program_ids[key] = program_id
        order = day_counts.get(program_id, 0)
        day_counts[program_id] = order + 1
        await _conn.execute(
            "UPDATE routines SET program_id = ?, day_order = ? WHERE id = ?",
            (program_id, order, row["id"]),
        )
    await _conn.commit()


async def _group_prefixed_program_days() -> None:
    """Recover the program grouping for days saved before `program_name` existed.

    For a short while a saved program's days carried their program in the name
    itself — "PPL гипертрофия 3 дня — День 1 — Жим" — because there was nowhere
    else to put it. Those rows still exist, and without this they'd sit in the
    list as long, standalone, visibly-related-but-ungrouped entries forever.
    The prefix is real data, so split it back out: everything before the first
    " — " becomes program_name, the rest stays the day's name.

    Only prefixes shared by two or more of the user's routines are grouped —
    one routine that merely happens to contain " — " (e.g. "Грудь — тяжёлая")
    is not a program, and renaming it would be pure damage. Days from before
    the prefix existed carry no program information at all and are left alone;
    nothing in the row says which program they came from, and inventing a name
    would be worse than leaving them standalone.

    One-shot (see `_run_one_shot_migrations`): after this runs, a user is free
    to name two routines with a shared "X — " prefix on purpose, and re-running
    would silently regroup and rename them.
    """
    cur = await _conn.execute(
        "SELECT id, user_id, name FROM routines WHERE program_name IS NULL AND name LIKE '% — %'"
    )
    groups: dict[tuple[int, str], list[tuple[int, str]]] = {}
    for row in await cur.fetchall():
        program, _, day = row["name"].partition(" — ")
        program, day = program.strip(), day.strip()
        if not program or not day:
            continue
        groups.setdefault((row["user_id"], program), []).append((row["id"], day))
    for (_user_id, program), days in groups.items():
        if len(days) < 2:
            continue
        for routine_id, day in days:
            await _conn.execute(
                "UPDATE routines SET program_name = ?, name = ? WHERE id = ?",
                (program, day, routine_id),
            )
    await _conn.commit()


# A program's days are written back-to-back by one loop, so consecutive days
# land within a second or two of each other even with exercise forking in
# between. Saving a routine by hand can't be that fast — it needs a workout
# picked and a name typed — so a gap this small means "same batch".
_PROGRAM_BATCH_SECONDS = 10


async def _group_program_days_saved_together() -> None:
    """Group days of programs saved before anything recorded which program they
    belonged to — neither a program_name column nor the name prefix that
    briefly stood in for it (see _group_prefixed_program_days).

    Nothing in such a row names its program, but the rows still remember being
    written *together*: create_routine_from_program is called in a loop, so a
    program's days are consecutive in id and seconds apart, while a routine
    saved from a workout arrives alone after the user picks a session and types
    a name. That burst is the grouping; only the program's name is genuinely
    unrecoverable, so it gets a dated placeholder the user can rename rather
    than an invented title claiming to be the original.

    One-shot (see `_run_one_shot_migrations`): once programs record their own
    name, a burst of new routines is never again evidence of anything.
    """
    cur = await _conn.execute(
        "SELECT id, user_id, created_at FROM routines WHERE program_name IS NULL "
        "ORDER BY user_id, created_at, id"
    )
    batches: list[list[aiosqlite.Row]] = []
    for row in await cur.fetchall():
        current = batches[-1] if batches else None
        if current and current[-1]["user_id"] == row["user_id"] and _within_batch(current[-1], row):
            current.append(row)
        else:
            batches.append([row])
    for batch in batches:
        if len(batch) < 2:
            continue
        name = _batch_program_name(batch[0]["created_at"])
        for row in batch:
            await _conn.execute(
                "UPDATE routines SET program_name = ? WHERE id = ?", (name, row["id"])
            )
    await _conn.commit()


def _within_batch(previous, row) -> bool:
    try:
        gap = dt.datetime.fromisoformat(row["created_at"]) - dt.datetime.fromisoformat(
            previous["created_at"]
        )
    except ValueError:  # a hand-edited or pre-ISO timestamp — don't guess
        return False
    return 0 <= gap.total_seconds() <= _PROGRAM_BATCH_SECONDS


def _batch_program_name(created_at: str) -> str:
    """Имя, которым подписывается пачка дней, сохранённых без своего названия.

    Ложится в `programs.name`, то есть становится данными пользователя — берётся
    на языке, активном в момент создания, и потом не перепереводится: дальше он
    сам её переименовывает, как и любую свою программу.
    """
    try:
        stamp = f"{dt.datetime.fromisoformat(created_at):%d.%m}"
    except ValueError:
        return i18n.t("program.batch_name_no_date")
    return i18n.t("program.batch_name", date=stamp)


async def _backfill_seeded_from_program() -> None:
    """Retroactively flag pristine, untouched, routine-less forks of a global
    template as seeded_from_program.

    One-shot (see `_run_one_shot_migrations`): the WHERE clause below can't
    tell a leftover from a program from an exercise the user picked out of
    "📋 Выбрать из шаблонов" themselves and hasn't trained yet — both are
    untrained, un-renamed forks of a template. Running it on every startup
    therefore made a just-added exercise vanish from the user's list (and from
    search) at the next restart, which reads as data loss.

    get_or_create_user_exercise_by_name only sets this flag going forward; a
    user exercise created the same way before that flag existed (e.g. by
    adding a ready-made program prior to this migration) defaulted to 0 and
    stays invisible to _VISIBLE_EXERCISE_FILTER's "seeded and orphaned" check
    forever. Re-deriving it here from display_name (matches only if never
    renamed — see update_exercise_name) plus "never trained, not in any
    routine" catches those old leftovers too. Idempotent — cheap to re-run
    on every startup, and something the user later adds to a routine or
    trains simply won't match the WHERE clause next time.
    """
    await _conn.execute(
        "UPDATE exercises SET seeded_from_program = 1 "
        "WHERE is_template = 0 AND seeded_from_program = 0 AND user_id IS NOT NULL "
        "AND EXISTS (SELECT 1 FROM exercises t WHERE t.is_template = 1 AND t.display_name = exercises.display_name) "
        "AND NOT EXISTS (SELECT 1 FROM block_exercises be JOIN workout_blocks wb "
        "                ON wb.id = be.block_id WHERE be.exercise_id = exercises.id) "
        "AND NOT EXISTS (SELECT 1 FROM routine_exercises re WHERE re.exercise_id = exercises.id)"
    )
    await _conn.commit()


# «Пресс» здесь был, пока его не было среди встроенных групп, — теперь он есть
# (seed_data.MUSCLE_GROUP_PRESETS), и оставить его в карте значило бы на каждом
# рестарте выгребать пресс обратно в «Другое» и архивировать встроенную группу.
GROUP_MERGE_MAP = {
    "Ягодицы": "Ноги",
    "Икры": "Ноги",
    "Предплечья": "Другое",
    "Трапеции": "Другое",
}


async def _migrate_muscle_groups() -> None:
    """Merge legacy muscle groups (from older on-disk DBs) into the current preset set."""
    db = conn()
    cur = await db.execute("SELECT id, name FROM muscle_groups WHERE user_id IS NULL")
    rows = await cur.fetchall()
    by_name = {r["name"]: r["id"] for r in rows}

    old_names = [n for n in GROUP_MERGE_MAP if n in by_name]
    if not old_names:
        return

    async with _write_lock:
        for target_name in {"Ноги", "Другое"}:
            if target_name not in by_name:
                preset = next((p for p in MUSCLE_GROUP_PRESETS if p[0] == target_name), None)
                emoji, sort_order = (preset[1], preset[2]) if preset else (None, 100)
                cur2 = await db.execute(
                    "INSERT INTO muscle_groups (user_id, name, emoji, sort_order) VALUES (NULL, ?, ?, ?)",
                    (target_name, emoji, sort_order),
                )
                by_name[target_name] = cur2.lastrowid

        for old_name in old_names:
            old_id = by_name[old_name]
            target_id = by_name[GROUP_MERGE_MAP[old_name]]
            await db.execute(
                "UPDATE exercises SET primary_group_id = ? WHERE primary_group_id = ?",
                (target_id, old_id),
            )
            await db.execute("UPDATE muscle_groups SET is_archived = 1 WHERE id = ?", (old_id,))
        await db.commit()


# ---------- users ----------

async def get_or_create_user(
    telegram_id: int,
    username: Optional[str],
    language_code: Optional[str] = None,
    *,
    signup_source: Optional[str] = None,
) -> aiosqlite.Row:
    """The user's row, creating it if this is their first /start.

    Check and insert happen under the same lock — same reasoning as
    get_or_create_active_workout: a double-fired first update (aiogram
    processes updates concurrently) had both see no row and both try to
    INSERT, and the loser died with an IntegrityError on the telegram_id
    unique constraint instead of just returning the row the winner made.

    `language_code` — телеграмный язык клиента, из которого угадывается язык
    интерфейса НОВОЙ записи. Догадка живёт здесь, а не у вызывающих, по той же
    причине, что и часовой пояс ниже: аккаунт заводится из восьми разных мест
    (не только /start — ещё ссылка-приглашение, дневник еды, вес, сообщество,
    игра, MCP, нижняя клавиатура), и правило «угадай язык новичку» повторённое
    восемь раз забудется в девятом. Так и вышло: язык выставлял только /start,
    а пришедший по ссылке навсегда оставался на русском, потому что запись уже
    есть и экран выбора языка ему больше не покажут.

    Заведение записи — событие `signup` (platform tg, lifecycle_events).
    `signup_source` — метка deep link'а, если вызывающий её уже разобрал
    (/start, визитка, код тренера): тогда она едет в свойство `source` сразу,
    а не только в `users.source` следующим шагом.
    """
    db = conn()
    async with _write_lock:
        cur = await db.execute("SELECT * FROM users WHERE telegram_id = ?", (telegram_id,))
        row = await cur.fetchone()
        if row:
            return row
        await db.execute(
            "INSERT INTO users "
            "(telegram_id, username, created_at, unit, e1rm_formula, tz_offset, lang, "
            "ai_comments_enabled) "
            # ai_comments_enabled = 0 явно, а не через DEFAULT колонки: у живой
            # базы DEFAULT тот, с которым колонку когда-то добавили (ALTER TABLE
            # в SQLite его не меняет), а новичку автокомментарий выключен —
            # комментарий по кнопке под итогами (см. схему).
            "VALUES (?, ?, ?, ?, ?, ?, ?, 0)",
            (
                telegram_id,
                username,
                now_iso(),
                config.DEFAULT_UNIT,
                config.DEFAULT_E1RM_FORMULA,
                # Явно, а не через DEFAULT колонки: та осталась 0 (см. схему —
                # 0 у СУЩЕСТВУЮЩЕГО пользователя значит «пояс неизвестен», см.
                # engagement.tz_is_known), а дефолт для НОВОЙ записи — другое
                # число (config.DEFAULT_TZ_OFFSET). Хранить оба смысла в одной
                # колонке с одним DEFAULT нельзя.
                config.DEFAULT_TZ_OFFSET,
                # Ровно тот же случай, что и с поясом выше: DEFAULT 'ru' у
                # колонки — правильный ответ для СУЩЕСТВУЮЩЕЙ записи (миграция
                # живой базы не имеет права молча переключать язык), но для
                # НОВОЙ дефолт другой — догадка по клиенту. Два смысла в одном
                # DEFAULT не помещаются.
                i18n.normalize(language_code),
            ),
        )
        source = lifecycle_events.signup_source(signup_source)
        await _emit_event(
            telegram_id, lifecycle_events.SIGNUP, {"source": source} if source else None,
            platform=lifecycle_events.PLATFORM_TG,
        )
        await db.commit()
        cur = await db.execute("SELECT * FROM users WHERE telegram_id = ?", (telegram_id,))
        return await cur.fetchone()


async def get_user(telegram_id: int) -> Optional[aiosqlite.Row]:
    cur = await conn().execute("SELECT * FROM users WHERE telegram_id = ?", (telegram_id,))
    return await cur.fetchone()


async def get_setup_memory(telegram_id: int) -> dict[str, dict[str, str]]:
    """Последние ответы кнопками на опросник (users.setup_memory) — как есть,
    без отбора по свежести (его делает ai_setup_flow.known_inputs)."""
    cur = await conn().execute("SELECT setup_memory FROM users WHERE telegram_id = ?", (telegram_id,))
    row = await cur.fetchone()
    return parse_setup_memory(row["setup_memory"] if row is not None else None)


def parse_setup_memory(raw: Optional[str]) -> dict[str, dict[str, str]]:
    try:
        data = json.loads(raw) if raw else {}
    except ValueError:
        return {}
    if not isinstance(data, dict):
        return {}
    return {
        str(slot): {"v": str(entry["v"]), "at": str(entry.get("at") or "")}
        for slot, entry in data.items()
        if isinstance(entry, dict) and entry.get("v") is not None
    }


async def remember_setup_answers(telegram_id: int, values: dict[str, str], *, on: str) -> None:
    """Дописать ответы кнопками (слот → ключ варианта) с датой `on`. Остальные
    слоты остаются, как были."""
    if not values:
        return
    async with _write_lock:
        cur = await conn().execute("SELECT setup_memory FROM users WHERE telegram_id = ?", (telegram_id,))
        row = await cur.fetchone()
        if row is None:
            return
        memory = parse_setup_memory(row["setup_memory"])
        memory.update({slot: {"v": value, "at": on} for slot, value in values.items()})
        await conn().execute(
            "UPDATE users SET setup_memory = ? WHERE telegram_id = ?",
            (json.dumps(memory, ensure_ascii=False, sort_keys=True), telegram_id),
        )
        await conn().commit()


async def forget_setup_answers(telegram_id: int, slots: Optional[Iterable[str]] = None) -> None:
    """Стереть запомненные ответы опросника: названные слоты или все разом
    (None). Профиль поправили словами или очистили — прошлая кнопка больше
    не правда."""
    async with _write_lock:
        if slots is None:
            await conn().execute("UPDATE users SET setup_memory = NULL WHERE telegram_id = ?", (telegram_id,))
        else:
            drop = set(slots)
            cur = await conn().execute("SELECT setup_memory FROM users WHERE telegram_id = ?", (telegram_id,))
            row = await cur.fetchone()
            if row is None:
                return
            memory = {k: v for k, v in parse_setup_memory(row["setup_memory"]).items() if k not in drop}
            await conn().execute(
                "UPDATE users SET setup_memory = ? WHERE telegram_id = ?",
                (json.dumps(memory, ensure_ascii=False, sort_keys=True) if memory else None, telegram_id),
            )
        await conn().commit()


async def is_walk_demo(telegram_id: int) -> bool:
    """Аккаунт прогонов владельца, вход по паролю: прогон скриншотов
    (WALK_DEMO_USERNAME), его дорожки (config.walk_demo_lane_usernames()) или
    новичок (config.newbie_demo_username()). Демо App Review
    (REVIEW_DEMO_USERNAME) сюда не попадает: у него другой логин."""
    if not config.WALK_DEMO_USERNAME:
        return False
    names = [config.WALK_DEMO_USERNAME.strip(), *config.walk_demo_lane_usernames()]
    newbie = config.newbie_demo_username()
    if newbie:
        names.append(newbie)
    marks = ", ".join("?" for _ in names)
    cur = await conn().execute(
        "SELECT 1 FROM auth_identities WHERE user_id = ? AND provider = 'review_demo' "
        f"AND provider_user_id IN ({marks})",
        (telegram_id, *names),
    )
    return await cur.fetchone() is not None


async def is_catalog_demo(telegram_id: int) -> bool:
    """Демо-аккаунт ревьюеров каталогов AI-коннекторов (CATALOG_DEMO_USERNAME,
    catalog_demo.py). Провайдер тот же `review_demo`, что у остальных
    демо-входов по паролю, — поэтому все отсечки по провайдеру (сайт, пуши,
    таблицы игр) накрывают его сами; отличает его логин."""
    if not config.catalog_demo_available():
        return False
    cur = await conn().execute(
        "SELECT 1 FROM auth_identities WHERE user_id = ? AND provider = 'review_demo' "
        "AND provider_user_id = ?",
        (telegram_id, config.CATALOG_DEMO_USERNAME.strip()),
    )
    return await cur.fetchone() is not None


async def set_user_first_name(telegram_id: int, first_name: Optional[str]) -> None:
    """Имя из профиля Telegram (см. колонку users.first_name). Пустое — NULL.
    Пишет только если изменилось: зовётся на апдейтах, а запись под общим
    замком не бесплатна."""
    value = (first_name or "").strip()[:64] or None
    async with _write_lock:
        cur = await conn().execute(
            "UPDATE users SET first_name = ? WHERE telegram_id = ? AND first_name IS NOT ?",
            (value, telegram_id, value),
        )
        if cur.rowcount:
            await conn().commit()


# ---------- аккаунты без Telegram (Sign in with Apple прямо в приложении) ----------
#
# App Review заворачивает приложения, которые нельзя завести без стороннего
# мессенджера — а вся личность в продукте до сих пор telegram_id, первичный
# ключ `users` и ключ ещё примерно в сорока таблицах. Переводить базу на
# суррогатный ключ ради этого — недели работы и риск живых данных; вместо
# этого app-only аккаунт получает telegram_id из отрицательного диапазона,
# который Telegram настоящим пользователям никогда не выдаёт, — и живёт в той
# же колонке, тем же кодом, что и обычный пользователь. `telegram_linked = 0`
# отличает его от обычного — этим и только этим пользуется код, которому иначе
# было бы куда писать в Telegram, а некуда (см. schema выше).

# С этого числа вниз, а не с -1: под рукой её проще узнать в логе/дампе, чем
# -1, -2, -3 — тем более что -1 уже кто-то использовал бы как "нет пользователя"
# в другом месте кода по привычке.
SYNTHETIC_TELEGRAM_ID_START = -1_000_000_000


async def _next_synthetic_telegram_id(db: aiosqlite.Connection) -> int:
    """Следующий свободный отрицательный id. Вызывать только под _write_lock —
    атомарность выбора и вставки держит он же, а не эта функция сама по себе."""
    cur = await db.execute(
        "SELECT MIN(telegram_id) FROM users WHERE telegram_id < 0"
    )
    row = await cur.fetchone()
    current_min = row[0]
    return (current_min - 1) if current_min is not None else SYNTHETIC_TELEGRAM_ID_START


async def create_app_only_user(
    language_code: Optional[str] = None,
    tz_offset: Optional[int] = None,
    unit: Optional[str] = None,
    *,
    track_signup: bool = True,
    signup_source: Optional[str] = None,
    guest: bool = False,
) -> aiosqlite.Row:
    """Завести аккаунт из приложения, без единого сообщения в Telegram — вход
    через Sign in with Apple, когда этот Apple ID ещё никому не известен и
    код бота никто не присылал (см. api_v1.auth_apple).

    Выбор id и вставка строки — одна и та же критическая секция под
    `_write_lock`: иначе два параллельных запроса на регистрацию успели бы
    прочитать один и тот же MIN(telegram_id) и попытаться завести двух
    пользователей с одинаковым синтетическим id.

    `tz_offset` — пояс телефона (целые часы), если приложение его прислало;
    без него — config.DEFAULT_TZ_OFFSET, как раньше. tz_set_by_user при этом
    остаётся 0: пояс не выбран человеком, и приложение вправе поправить его
    по телефону позже (api_v1_account.update_settings, device_tz_offset_minutes).

    `unit` — единицы по региону телефона ("kg"/"lb"), если приложение их
    прислало; всё остальное (None, мусор) — config.DEFAULT_UNIT, как раньше.
    Без этого американец записывал «225 8» в кг.

    Событие `signup` (platform ios); `track_signup=False` — демо-аккаунт App
    Review (review_demo), это не новичок. `signup_source` — метка из ссылки,
    которой приложение открыли до входа (acquisition.app_signup_attribution),
    едет в свойства `signup`, как у /start в боте; сам users.source пишет
    вызывающий через set_user_source.

    `guest=True` — гостевой аккаунт («Начать без аккаунта», POST
    /v1/auth/guest): users.is_guest = 1, у `signup` свойство `guest=yes`.
    """
    db = conn()
    unit = unit if unit in ("kg", "lb") else config.DEFAULT_UNIT
    async with _write_lock:
        new_id = await _next_synthetic_telegram_id(db)
        await db.execute(
            "INSERT INTO users "
            "(telegram_id, username, created_at, unit, e1rm_formula, tz_offset, lang, "
            "telegram_linked, ai_comments_enabled, is_guest) "
            # ai_comments_enabled = 0 — по той же причине, что в get_or_create_user.
            "VALUES (?, NULL, ?, ?, ?, ?, ?, 0, 0, ?)",
            (
                new_id,
                now_iso(),
                unit,
                config.DEFAULT_E1RM_FORMULA,
                config.DEFAULT_TZ_OFFSET if tz_offset is None else int(tz_offset),
                i18n.normalize(language_code),
                1 if guest else 0,
            ),
        )
        if track_signup:
            source = lifecycle_events.signup_source(signup_source)
            props: dict[str, str] = {}
            if source:
                props["source"] = source
            if guest:
                props["guest"] = lifecycle_events.SIGNUP_GUEST
            await _emit_event(
                new_id, lifecycle_events.SIGNUP, props or None,
                platform=lifecycle_events.PLATFORM_IOS,
            )
        await db.commit()
        cur = await db.execute("SELECT * FROM users WHERE telegram_id = ?", (new_id,))
        return await cur.fetchone()


async def set_user_install_id(telegram_id: int, install_id: str) -> None:
    """Запомнить установку приложения, с которой атлет пришёл в /v1
    (`api_v1_common.authed_user_id`). Пишет, только если id другой: тот же —
    ни одной записи."""
    async with _write_lock:
        await conn().execute(
            "UPDATE users SET install_id = ? WHERE telegram_id = ? AND install_id IS NOT ?",
            (install_id, telegram_id, install_id),
        )
        await conn().commit()


async def set_user_source(
    telegram_id: int, source: str, referrer_id: Optional[int] = None
) -> bool:
    """Записать, откуда человек пришёл — но только если он ещё не размечен.

    Первое касание побеждает: `WHERE source IS NULL` в самом UPDATE, а не
    проверка в вызывающем коде, потому что два /start подряд (человек нажал
    Start дважды, пока бот думал) — обычное дело, и второй не должен переписать
    источник первого. Возвращает True, если метка легла.
    """
    async with _write_lock:
        cur = await conn().execute(
            "UPDATE users SET source = ?, referrer_id = ? "
            "WHERE telegram_id = ? AND source IS NULL",
            (source, referrer_id, telegram_id),
        )
        await conn().commit()
    return cur.rowcount > 0


async def set_user_lang(telegram_id: int, lang: str) -> None:
    """Записать язык интерфейса.

    Канонический список языков живёт в `i18n.SUPPORTED`, но сюда не
    импортируется: db — слой хранения, и тянуть в него слой представления
    ради кортежа из восьми строк значило бы связать их навсегда. Дубль
    удерживает от расхождения тест (tests/test_user_lang.py), а не надежда.

    Неизвестное значение молча не пишем, а приводим к 'ru': лучше тихо
    остаться на дефолте, чем положить в базу мусор, который потом всплывёт
    в рантайме.
    """
    if lang not in ("ru", "en", "es", "pt", "pt-PT", "de", "fr", "tr"):
        lang = "ru"
    user = await get_user(telegram_id)
    async with _write_lock:
        await conn().execute(
            "UPDATE users SET lang = ? WHERE telegram_id = ?",
            (lang, telegram_id),
        )
        await conn().commit()
    # Здесь, а не у вызывающих: язык меняют пять мест (настройки бота и REST,
    # две догадки по первому контакту, выбор языка на онбординге), и любое,
    # забывшее позвать перевод копий, оставило бы атлета с английским
    # интерфейсом и русскими названиями упражнений из каталога.
    if user is not None and user["lang"] != lang:
        await relocalize_catalog_copies(telegram_id, lang)


# Допустимые значения users.gender; None — «не выбран».
GENDERS = ("male", "female")


async def set_user_gender(telegram_id: int, gender: Optional[str]) -> None:
    """Записать пол атлета — единственная точка записи users.gender.

    `None` снимает выбор («Не выбран»). Всё, кроме GENDERS и None, — ValueError,
    а не тихое приведение, как у языка: пол — ответ человека о себе, и
    подставить вместо мусора «мужской» значило бы сказать за него неправду.
    Проверку с понятным текстом делают вызывающие (кнопки бота, PATCH
    /v1/settings); здесь — последний рубеж.
    """
    if gender is not None and gender not in GENDERS:
        raise ValueError(f"gender must be one of {GENDERS} or None")
    async with _write_lock:
        await conn().execute(
            "UPDATE users SET gender = ? WHERE telegram_id = ?",
            (gender, telegram_id),
        )
        await conn().commit()


# Все языки, на которых каталожный текст мог лечь в базу. Не i18n.SUPPORTED —
# тот же довод, что и у set_user_lang выше (db — слой хранения), и тот же тест
# держит дубль от расхождения.
_CATALOG_LANGS = ("ru", "en", "es", "pt", "pt-PT", "de", "fr", "tr")


def _catalog_spellings(render, *args) -> set[str]:
    """Как один и тот же каталожный текст выглядит на любом из языков —
    `render(*args, lang)` для каждого. Совпадение с любым из них значит «это
    всё ещё наш снимок из каталога, человек его не трогал»."""
    return {v for v in (render(*args, lang) for lang in _CATALOG_LANGS) if v}


def _catalog_program_description(key: str, lang: str) -> Optional[str]:
    return clean_program_description(localized_program_description(key, lang))


async def relocalize_catalog_copies(user_id: int, lang: str) -> dict[str, int]:
    """Перевести на `lang` то, что человек скопировал себе из каталога и не
    переименовал: упражнения, каталожные программы, их дни, описание и схемы.

    Копия из каталога — снимок на языке, который был у аккаунта в момент
    копирования (fork_exercise_from_template, seed_data.instantiate_program).
    Пока язык сам по себе не менялся, это было правильно; но все аккаунты из
    приложения до поры заводились русскими (api_v1.auth_apple не передавал
    язык), и атлет, переключивший язык на английский, оставался с «Жимом
    штанги лёжа» в своём списке — экраны английские, данные русские.

    Трогаем только нетронутое: текст должен совпадать с каталожным на
    каком-нибудь из языков (сверка идёт по идентичности — `original_name` у
    упражнения, `source_ref` у программы, — а не по угадыванию имени). Своё
    имя, данное человеком, остаётся как было. Занятое имя (у атлета уже есть
    своё «Bench Press») — тоже пропуск, а не слияние: две истории в одну
    молча не сливаем, ровно как update_exercise_name и rename_program_by_id.

    `original_name` не меняется никогда — по нему ключуются картинки,
    описания техники и сверка с каталогом (см. модульную докстрингу seed_data).
    Возвращает счётчики переименований — для лога и тестов.
    """
    counts = {"exercises": 0, "programs": 0, "days": 0, "descriptions": 0, "targets": 0}
    templates = {name for _group, name in EXERCISE_TEMPLATES}

    cur = await conn().execute(
        "SELECT id, name, original_name FROM exercises WHERE user_id = ? AND is_template = 0",
        (user_id,),
    )
    for row in await cur.fetchall():
        if await _relocalize_catalog_exercise(row, lang, templates):
            counts["exercises"] += 1

    # Каталожные программы — и свои («➕ Добавить себе», source='catalog'),
    # и назначенные тренером копии каталожной программы (source='coach' с тем
    # же ключом каталога в source_ref, coach_service.assign_program).
    cur = await conn().execute(
        "SELECT id, name, source_ref, description FROM programs "
        "WHERE user_id = ? AND source IN ('catalog', 'coach') AND source_ref IS NOT NULL",
        (user_id,),
    )
    for program in await cur.fetchall():
        await relocalize_catalog_program(program, lang, counts)

    if any(counts.values()):
        logger.info("relocalize_catalog_copies: user %s -> %s: %s", user_id, lang, counts)
    return counts


async def _relocalize_catalog_exercise(row: Any, lang: str, templates: set[str]) -> bool:
    """Копия шаблона каталога (по идентичности — `original_name`) под
    нетронутым каталожным именем — на `lang`. Своё имя и занятое — пропуск."""
    canonical = row["original_name"]
    if canonical not in templates:
        return False
    wanted = localized_exercise_name(canonical, lang)
    current = (row["name"] or "").strip()
    if current == wanted or current not in (
        _catalog_spellings(localized_exercise_name, canonical) | legacy_exercise_names(canonical)
    ):
        return False
    return bool(await update_exercise_name(row["id"], wanted))


async def _relocalize_legacy_exercise_names() -> None:
    """Копии шаблонов под прежним именем каталога (seed_data.LEGACY_EXERCISE_NAMES:
    турецкий каталог — «Leg Press» → «Bacak Presi» и т.д.) — на текущее имя
    на языке атлета (`users.lang`), тем же `_relocalize_catalog_exercise`, что
    и смена языка. Своё имя, данное человеком, и занятое — пропуск.

    Программы и дни имён упражнений не хранят (routine_exercises ссылается на
    упражнение по id), поэтому переименования копии хватает и им.

    One-shot (см. `_run_one_shot_migrations`), но и повтор безвреден: он
    находит только имена из таблицы прежних, а переименованное уже не в ней."""
    legacy = {name for by_slug in LEGACY_EXERCISE_NAMES.values() for names in by_slug.values() for name in names}
    if not legacy:
        return
    placeholders = ",".join("?" * len(legacy))
    cur = await _conn.execute(
        "SELECT e.id, e.name, e.original_name, u.lang FROM exercises e "
        "LEFT JOIN users u ON u.telegram_id = e.user_id "
        f"WHERE e.is_template = 0 AND e.name IN ({placeholders})",
        tuple(legacy),
    )
    rows = await cur.fetchall()
    templates = {name for _group, name in EXERCISE_TEMPLATES}
    renamed = 0
    for row in rows:
        lang = row["lang"] if row["lang"] in i18n.SUPPORTED else i18n.DEFAULT_LANG
        if await _relocalize_catalog_exercise(row, lang, templates):
            renamed += 1
    logger.info("relocalize_legacy_exercise_names: %d of %d copies renamed", renamed, len(rows))


def _catalog_key_of_program(name: str, day_names: list[str]) -> Optional[str]:
    """Ключ каталога для программы, у которой он не записан: по имени (на
    любом языке, включая прежние тексты каталога) или — если имя набрано
    своё — по полному совпадению состава дней с одной программой каталога."""
    for key in PROGRAM_BY_KEY:
        if name in _catalog_spellings(localized_program_name, key) or name in legacy_program_texts(key, "name"):
            return key
    if not day_names:
        return None
    for key, catalog in PROGRAM_BY_KEY.items():
        if len(catalog["days"]) != len(day_names):
            continue
        spellings = [
            _catalog_spellings(localized_program_day_name, key, i) | legacy_program_texts(key, f"day.{i}")
            for i in range(len(catalog["days"]))
        ]
        if sorted(
            next((i for i, names in enumerate(spellings) if day in names), -1) for day in day_names
        ) == list(range(len(spellings))):
            return key
    return None


async def _relocalize_old_coach_copies() -> None:
    """Копии программ, назначенные тренером ДО того, как assign_program стал
    класть их на языке атлета и записывать ключ каталога (#847): лежат на
    языке тренера и без `source_ref`, так что смена языка их не переводила.

    Каталожную копию узнаём по имени или составу дней (`_catalog_key_of_program`)
    на любом языке, пишем ключ в `source_ref` и переводим на `users.lang`
    атлета тем же `relocalize_catalog_program`, что и смену языка. Своё имя
    программы и дня, набранное тренером, остаётся как набрано. Схемы подходов
    («3 подхода» / «3 sets», «…сек» / «…sec») переводятся у любой копии —
    это текст каталога, а не набранный человеком. Упражнения дней — копии
    шаблонов по идентичности (`original_name`) — тоже.

    Правок атлета после назначения ничем не отмечено (у программ и дней нет
    `edited_at`), поэтому правило то же, что у смены языка: переводится только
    текст, всё ещё совпадающий с каталожным на каком-нибудь языке; всё, что
    атлет переименовал или переписал, стоит как было.

    One-shot (см. `_run_one_shot_migrations`), но и повтор безвреден: он
    находит только копии без ключа, а переводит только нетронутое."""
    cur = await _conn.execute(
        "SELECT p.id, p.user_id, p.name, p.description, u.lang FROM programs p "
        "LEFT JOIN users u ON u.telegram_id = p.user_id "
        "WHERE p.source = 'coach' AND (p.source_ref IS NULL OR p.source_ref = '')"
    )
    rows = await cur.fetchall()
    if not rows:
        return
    templates = {name for _group, name in EXERCISE_TEMPLATES}
    relocalized = skipped = 0
    for row in rows:
        lang = row["lang"] if row["lang"] in i18n.SUPPORTED else i18n.DEFAULT_LANG
        days = await list_program_days_by_id(row["id"])
        changed = 0
        key = _catalog_key_of_program(row["name"], [d["name"] for d in days])
        if key is not None:
            await _conn.execute("UPDATE programs SET source_ref = ? WHERE id = ?", (key, row["id"]))
            await _conn.commit()
            program = {"id": row["id"], "name": row["name"], "description": row["description"], "source_ref": key}
            changed += sum((await relocalize_catalog_program(program, lang)).values())
        for day in days:
            cur = await _conn.execute(
                "SELECT re.id, re.target, e.id AS exercise_id, e.name, e.original_name, e.user_id "
                "FROM routine_exercises re JOIN exercises e ON e.id = re.exercise_id "
                "WHERE re.routine_id = ?",
                (day["id"],),
            )
            for ex in await cur.fetchall():
                wanted = relocalized_target(ex["target"], lang)
                if wanted != ex["target"]:
                    await _conn.execute(
                        "UPDATE routine_exercises SET target = ? WHERE id = ?", (wanted, ex["id"])
                    )
                    await _conn.commit()
                    changed += 1
                if ex["user_id"] == row["user_id"] and await _relocalize_catalog_exercise(
                    {"id": ex["exercise_id"], "name": ex["name"], "original_name": ex["original_name"]},
                    lang, templates,
                ):
                    changed += 1
        if changed or key is not None:
            relocalized += 1
        else:
            skipped += 1
    logger.info(
        "relocalize_old_coach_copies: %d copies relocalized, %d skipped", relocalized, skipped
    )


async def _turn_off_ai_comments_for_everyone() -> None:
    """Автокомментарий AI к тренировке — выключен у всех, кто есть сейчас
    (решение владельца; новым он выключен с #844). Кнопка под итогом
    тренировки работает как была. One-shot (см. `_run_one_shot_migrations`):
    кто включит его снова в настройках, тому рестарт его не выключит."""
    cur = await _conn.execute("UPDATE users SET ai_comments_enabled = 0 WHERE ai_comments_enabled != 0")
    await _conn.commit()
    logger.info("turn_off_ai_comments_for_everyone: %d users", cur.rowcount)


async def relocalize_catalog_program(
    program: Any, lang: str, counts: Optional[dict[str, int]] = None
) -> dict[str, int]:
    """Одна программа из каталога (ключ — `program["source_ref"]`) — на `lang`:
    имя, описание, дни и схемы, только нетронутое (те же правила, что у
    relocalize_catalog_copies). Нужна и отдельно: копия, которую тренер
    назначает атлету (coach_service.assign_program), ложится на языке тренера
    и сразу переводится на язык атлета."""
    if counts is None:
        counts = {"exercises": 0, "programs": 0, "days": 0, "descriptions": 0, "targets": 0}
    key = program["source_ref"]
    catalog = PROGRAM_BY_KEY.get(key or "")
    if catalog is None:
        return counts
    wanted = localized_program_name(key, lang)
    if (
        program["name"] != wanted
        and (
            program["name"] in _catalog_spellings(localized_program_name, key)
            or program["name"] in legacy_program_texts(key, "name")
        )
        and await rename_program_by_id(program["id"], wanted)
    ):
        counts["programs"] += 1

    wanted_description = _catalog_program_description(key, lang)
    if program["description"] != wanted_description and (
        program["description"] in _catalog_spellings(_catalog_program_description, key)
        or program["description"] in {
            clean_program_description(text) for text in legacy_program_texts(key, "description")
        }
    ):
        await set_program_description(program["id"], wanted_description)
        counts["descriptions"] += 1

    # День опознаём по имени, а не по day_order: порядок дней человек
    # вправе переставить, а имя дня из каталога на любом языке однозначно
    # указывает на свой индекс в program["days"].
    for day in await list_program_days_by_id(program["id"]):
        day_index = next(
            (
                i for i in range(len(catalog["days"]))
                if day["name"] in _catalog_spellings(localized_program_day_name, key, i)
                or day["name"] in legacy_program_texts(key, f"day.{i}")
            ),
            None,
        )
        if day_index is None:
            continue
        wanted_day = localized_program_day_name(key, day_index, lang)
        if day["name"] != wanted_day:
            await rename_routine(day["id"], wanted_day)
            counts["days"] += 1
        counts["targets"] += await _relocalize_catalog_targets(
            day["id"], catalog["days"][day_index][1], lang
        )
    return counts


async def _relocalize_catalog_targets(
    routine_id: int, catalog_exercises: list[tuple[str, str]], lang: str
) -> int:
    """Схемы подходов дня из каталога («3×30–60 сек») — на `lang`. Только
    у тех упражнений, чья схема всё ещё совпадает с каталожной: свою схему,
    выставленную человеком, не трогаем."""
    catalog_targets = dict(catalog_exercises)
    cur = await conn().execute(
        "SELECT re.id, re.target, e.original_name FROM routine_exercises re "
        "JOIN exercises e ON e.id = re.exercise_id WHERE re.routine_id = ?",
        (routine_id,),
    )
    changed = 0
    for row in await cur.fetchall():
        target = catalog_targets.get(row["original_name"])
        if not target:
            continue
        wanted = localized_target(target, lang)
        if row["target"] == wanted:
            continue
        if row["target"] not in _catalog_spellings(localized_target, target):
            continue
        async with _write_lock:
            await conn().execute(
                "UPDATE routine_exercises SET target = ? WHERE id = ?", (wanted, row["id"])
            )
            await conn().commit()
        changed += 1
    return changed


# Подзапрос «сколько тренировок человек закрыл и когда последнюю» — общий для
# воронки и топа пригласивших.
_FINISHED_BY_USER = (
    "SELECT user_id, COUNT(*) AS finished, MAX(started_at) AS last_finished_at "
    "FROM workouts WHERE status = 'finished' GROUP BY user_id"
)


# Окно отчётов о росте: либо «последние N дней», либо один конкретный день.
#
# День отдельным случаем, а не «/growth 1»: скользящие сутки от «сейчас» — это
# вчерашний вечер плюс сегодняшнее утро, и на вопрос «сколько пришло сегодня»
# они отвечают чужим числом. Границы наивно-локальные, как и сам created_at
# (now_iso — это _utc_now(), часы сервера).
def _growth_window(days: int, day: Optional[str] = None) -> tuple[str, Optional[str]]:
    """(с какого момента, по какой) — верхняя граница есть только у дня."""
    if day:
        start = dt.date.fromisoformat(day)
        return (
            dt.datetime.combine(start, dt.time.min).isoformat(timespec="seconds"),
            dt.datetime.combine(start + dt.timedelta(days=1), dt.time.min).isoformat(timespec="seconds"),
        )
    return (_utc_now() - dt.timedelta(days=days)).isoformat(timespec="seconds"), None


# Корзина источника в /growth. Пустой users.source — НЕ «метка не
# разобралась» (`unknown` ставит только разбор payload'а, который был, но
# кривой): у аккаунта из приложения источник пуст по замыслу
# (acquisition.app_signup_attribution — пустое место ждёт позднего
# POST /v1/me/referral), а у бота пустым он остаётся, только если человек
# попал в базу не через /start (первый апдейт — не /start, и is_new у
# cmd_start уже ложь). Это две разные истории, и смешивать их с `unknown`
# значило раздувать «❓ Метка не разобралась» в разы. Аккаунт из приложения —
# telegram_linked = 0: Telegram к нему так и не привязали (привязанный
# получает источник бот-строки при слиянии). Ключи корзин — те же строки,
# что acquisition.SOURCE_APP_NO_LABEL / SOURCE_BOT_NO_START: настоящей метки
# с таким значением не бывает (без префикса payload схлопывается в unknown).
_GROWTH_SOURCE_SQL = (
    "COALESCE(u.source, CASE WHEN u.telegram_linked = 0 "
    "THEN 'app_no_label' ELSE 'bot_no_start' END)"
)


async def acquisition_funnel(
    days: int = 30, alive_days: int = 7, *, day: Optional[str] = None
) -> list[aiosqlite.Row]:
    """По источникам: сколько пришло, сколько записало первую тренировку, сколько живо.

    Окно считается по дате регистрации, а не по дате тренировок: канал отвечает
    за тех, кого привёл, даже если тренируются они месяцем позже. `legacy`
    (пришедшие до появления атрибуции) в отчёт не попадает — см. _migrate_schema.
    """
    since, until = _growth_window(days, day)
    alive_since = (_utc_now() - dt.timedelta(days=alive_days)).isoformat(timespec="seconds")
    cur = await conn().execute(
        f"SELECT {_GROWTH_SOURCE_SQL} AS source, "
        "COUNT(*) AS users, "
        "COUNT(*) FILTER (WHERE f.finished >= 1) AS activated, "
        "COUNT(*) FILTER (WHERE f.finished >= 3) AS engaged, "
        "COUNT(*) FILTER (WHERE f.last_finished_at >= ?) AS alive "
        f"FROM users u LEFT JOIN ({_FINISHED_BY_USER}) f ON f.user_id = u.telegram_id "
        "WHERE u.created_at >= ? AND (? IS NULL OR u.created_at < ?) "
        "AND COALESCE(u.source, '') <> 'legacy' "
        # GROUP BY 1, а не по имени: «source» в GROUP BY SQLite связывает со
        # столбцом u.source, а не с псевдонимом, и обе пустые корзины слиплись бы.
        "GROUP BY 1 ORDER BY users DESC, 1",
        (alive_since, since, until, until),
    )
    return await cur.fetchall()


# Подзапросы «кто когда-либо начал тренировку» / «кто когда-либо записал хоть
# подход» — DISTINCT, потому что тут важен сам факт, а не число тренировок или
# подходов (то уже считает _FINISHED_BY_USER). Любой статус тренировки в
# обоих: и «начал», и «записал подход» может произойти в ещё не закрытой
# тренировке, и ждать её финиша, чтобы засчитать шаг воронки, было бы неверно —
# «начал» и «записал подход» идут РАНЬШЕ «завершил», а не только внутри него.
_STARTED_BY_USER = "SELECT DISTINCT user_id FROM workouts"
_LOGGED_SET_BY_USER = (
    "SELECT DISTINCT w.user_id AS user_id FROM workouts w "
    "JOIN workout_blocks b ON b.workout_id = w.id "
    "JOIN sets s ON s.block_id = b.id"
)


async def onboarding_funnel(days: int = 30, *, day: Optional[str] = None) -> list[aiosqlite.Row]:
    """Воронка новичка по источникам: всего пришло → начали тренировку →
    записали хоть один подход → завершили первую.

    Три первых шага не про закрытые тренировки — это ровно то отличие от
    acquisition_funnel (та считает «активацией» именно ЗАВЕРШЁННУЮ первую
    тренировку): здесь важно увидеть, где именно новичок остывает — не дошёл
    до тренировки вовсе, открыл её и не тронул снаряд, или начал подход и
    бросил, не закрыв сессию.
    """
    since, until = _growth_window(days, day)
    cur = await conn().execute(
        f"SELECT {_GROWTH_SOURCE_SQL} AS source, "
        "COUNT(*) AS users, "
        "COUNT(*) FILTER (WHERE st.user_id IS NOT NULL) AS started, "
        "COUNT(*) FILTER (WHERE ls.user_id IS NOT NULL) AS logged_set, "
        "COUNT(*) FILTER (WHERE f.finished >= 1) AS finished "
        "FROM users u "
        f"LEFT JOIN ({_STARTED_BY_USER}) st ON st.user_id = u.telegram_id "
        f"LEFT JOIN ({_LOGGED_SET_BY_USER}) ls ON ls.user_id = u.telegram_id "
        f"LEFT JOIN ({_FINISHED_BY_USER}) f ON f.user_id = u.telegram_id "
        "WHERE u.created_at >= ? AND (? IS NULL OR u.created_at < ?) "
        "AND COALESCE(u.source, '') <> 'legacy' "
        # GROUP BY 1, а не по имени: «source» в GROUP BY SQLite связывает со
        # столбцом u.source, а не с псевдонимом, и обе пустые корзины слиплись бы.
        "GROUP BY 1 ORDER BY users DESC, 1",
        (since, until, until),
    )
    return await cur.fetchall()


async def top_referrers(
    limit: int = 10, days: Optional[int] = None, *, day: Optional[str] = None
) -> list[aiosqlite.Row]:
    """Кто привёл больше всех — и сколько из приведённых дошли до первой
    тренировки. Автор — `users.referrer_id` у приведённого (приглашение,
    визитка, код тренера). С `days`/`day` — только заведённые в это окно
    (_growth_window, как у остальной /growth); без них — за всё время."""
    since, until = _growth_window(days, day) if (days or day) else (None, None)
    cur = await conn().execute(
        "SELECT u.referrer_id AS referrer_id, r.username AS username, "
        "COUNT(*) AS invited, "
        "COUNT(*) FILTER (WHERE f.finished >= 1) AS activated "
        "FROM users u "
        "LEFT JOIN users r ON r.telegram_id = u.referrer_id "
        f"LEFT JOIN ({_FINISHED_BY_USER}) f ON f.user_id = u.telegram_id "
        "WHERE u.referrer_id IS NOT NULL "
        "AND (? IS NULL OR u.created_at >= ?) AND (? IS NULL OR u.created_at < ?) "
        "GROUP BY u.referrer_id ORDER BY invited DESC, activated DESC LIMIT ?",
        (since, since, until, until, limit),
    )
    return await cur.fetchall()


async def list_users_with_workout_counts(limit: int = 10, offset: int = 0) -> list[aiosqlite.Row]:
    """All users with their finished-workout count, most workouts first — for the admin panel."""
    cur = await conn().execute(
        "SELECT u.telegram_id, u.username, "
        "COUNT(w.id) FILTER (WHERE w.status = 'finished') AS workout_count "
        "FROM users u LEFT JOIN workouts w ON w.user_id = u.telegram_id "
        "GROUP BY u.telegram_id ORDER BY workout_count DESC, u.telegram_id "
        "LIMIT ? OFFSET ?",
        (limit, offset),
    )
    return await cur.fetchall()


async def list_users_with_ai_message_counts(limit: int = 10, offset: int = 0) -> list[aiosqlite.Row]:
    """All users with their AI-trainer message count, most messages first — for the admin panel."""
    cur = await conn().execute(
        "SELECT u.telegram_id, u.username, "
        "COUNT(m.id) AS ai_message_count "
        "FROM users u LEFT JOIN ai_chat_messages m ON m.telegram_id = u.telegram_id "
        "GROUP BY u.telegram_id ORDER BY ai_message_count DESC, u.telegram_id "
        "LIMIT ? OFFSET ?",
        (limit, offset),
    )
    return await cur.fetchall()


async def count_users() -> int:
    cur = await conn().execute("SELECT COUNT(*) FROM users")
    (count,) = await cur.fetchone()
    return count


async def list_all_telegram_ids() -> list[int]:
    """Every registered user's id — for admin broadcasts."""
    cur = await conn().execute("SELECT telegram_id FROM users")
    return [row["telegram_id"] for row in await cur.fetchall()]


async def list_telegram_ids_by_lang(lang: str) -> list[int]:
    """Ids of everyone whose interface language is `lang` — for a broadcast
    that goes out in one language only (see handlers/admin.py)."""
    cur = await conn().execute("SELECT telegram_id FROM users WHERE lang = ?", (lang,))
    return [row["telegram_id"] for row in await cur.fetchall()]


async def update_user(telegram_id: int, **fields: Any) -> None:
    if not fields:
        return
    cols = ", ".join(f"{k} = ?" for k in fields)
    async with _write_lock:
        await conn().execute(
            f"UPDATE users SET {cols} WHERE telegram_id = ?",
            (*fields.values(), telegram_id),
        )
        await conn().commit()


# Колонки, по которым строка «принадлежит» атлету. Одно и то же понятие
# записано в схеме тремя именами (исторически), поэтому перечислены все три —
# см. _user_scoped_tables.
_WIPE_USER_COLUMNS = ("user_id", "telegram_id", "owner_id")

# Таблицы с ДВУМЯ хозяевами — тренер и атлет (сервис для тренеров, см.
# coach_service.py). Ни одной колонки из _WIPE_USER_COLUMNS у них нет, и
# _user_scoped_tables их не видит: снос любой из сторон чистит строку по обеим
# колонкам здесь, а user_data_left считает их тут же.
_WIPE_PAIR_TABLES: tuple[tuple[str, str, str], ...] = (
    ("coach_comments", "coach_id", "client_id"),
    ("coach_assignments", "coach_id", "client_id"),
    ("coach_links", "coach_id", "client_id"),
    ("coach_unlinks", "coach_id", "client_id"),
    ("coach_summaries", "coach_id", "client_id"),
    ("ai_coach_client_chats", "coach_id", "client_id"),
)

# coach_summaries.client_id для сводки «по всем клиентам» тренера: настоящего
# аккаунта с id 0 не бывает (у Telegram id положительные, у app-only —
# отрицательные, см. create_app_only_user).
COACH_SUMMARY_ALL = 0

# Дети, у которых своей колонки с владельцем нет: они привязаны к тренировке или
# к шаблону и вычищаются подзапросом — до того, как исчезнет родитель, иначе
# «чей это подход» уже не спросить. Порядок внутри списка — сверху вниз, от
# самого дальнего потомка к ближнему, как в discard_workout/delete_routine.
_WIPE_ORPHAN_DELETES = (
    # Сводка «по всем клиентам» у каждого тренера этого атлета: в её тексте
    # есть и его тренировки. Строка принадлежит тренеру, а не атлету, поэтому
    # пара колонок ниже её не видит; и снести её надо, пока связки ещё на месте.
    "DELETE FROM coach_summaries WHERE client_id = 0 AND coach_id IN "
    "(SELECT coach_id FROM coach_links WHERE client_id = ?)",
    # Разговоры тренеров, где AI-тренер собирал программу этому атлету: ходы
    # лежат у тренера, но в них дневник атлета. До пары колонок ниже — она
    # снесёт строки ai_coach_client_chats, по которым эти ходы и находятся.
    "DELETE FROM ai_conversation_turns WHERE EXISTS ("
    "SELECT 1 FROM ai_coach_client_chats c WHERE c.client_id = ? "
    "AND c.coach_id = ai_conversation_turns.telegram_id "
    "AND c.conversation_id = ai_conversation_turns.conversation_id)",
    # Первым: set_write_attempts держит FK на sets(id) без каскада (ключи
    # идемпотентности записи подхода из приложения), и DELETE FROM sets ниже
    # падал «FOREIGN KEY constraint failed» у любого, кто хоть раз записал
    # подход из приложения, — удаление аккаунта отвечало 500 и не удаляло
    # ничего, хотя токены Apple уже были отозваны. Своя колонка user_id у
    # таблицы есть, но цикл по таблицам ниже идёт уже после sets.
    "DELETE FROM set_write_attempts WHERE user_id = ?",
    "DELETE FROM sets WHERE block_id IN "
    "(SELECT wb.id FROM workout_blocks wb JOIN workouts w ON w.id = wb.workout_id "
    "WHERE w.user_id = ?)",
    "DELETE FROM block_exercises WHERE block_id IN "
    "(SELECT wb.id FROM workout_blocks wb JOIN workouts w ON w.id = wb.workout_id "
    "WHERE w.user_id = ?)",
    "DELETE FROM workout_blocks WHERE workout_id IN "
    "(SELECT id FROM workouts WHERE user_id = ?)",
    "DELETE FROM exercise_notes WHERE workout_id IN "
    "(SELECT id FROM workouts WHERE user_id = ?)",
    "DELETE FROM workout_finish_reminders WHERE workout_id IN "
    "(SELECT id FROM workouts WHERE user_id = ?)",
    "DELETE FROM routine_exercises WHERE routine_id IN "
    "(SELECT id FROM routines WHERE user_id = ?)",
)


async def _user_scoped_tables() -> list[tuple[str, str]]:
    """Все таблицы, где у строки есть хозяин, — прямо из схемы базы, в порядке,
    в котором их можно удалять.

    Список таблиц раньше был выписан в wipe_user_account руками, и это ровно тот
    список, который устаревает молча: таблица заводится в схеме, про снос никто
    не вспоминает, а узнаётся это через месяц по данным, пережившим «снёс
    целиком». Схема — единственный источник, который не забывает.

    Порядок тоже из схемы, а не из алфавита: `PRAGMA foreign_keys` включён (см.
    init_db), и удалить программу раньше её дней — это IntegrityError, откат
    всей транзакции и аккаунт, оставшийся на месте. Поэтому таблица уходит
    только после всех, кто на неё ссылается. `users` — последней: на неё смотрит
    «первый ли это /start».
    """
    db = conn()
    cur = await db.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
    )
    names = sorted(row[0] for row in await cur.fetchall())
    scoped: dict[str, str] = {}
    references: dict[str, set[str]] = {}
    for name in names:
        cur = await db.execute(f"PRAGMA table_info({name})")
        columns = {row[1] for row in await cur.fetchall()}
        for column in _WIPE_USER_COLUMNS:
            if column in columns:
                scoped[name] = column
                break
        cur = await db.execute(f"PRAGMA foreign_key_list({name})")
        references[name] = {row[2] for row in await cur.fetchall()}

    ordered: list[tuple[str, str]] = []
    left = dict(scoped)
    while left:
        free = [
            name for name in left
            if not any(name in references[other] for other in left if other != name)
        ]
        if not free:  # взаимных ссылок в схеме нет, но зациклиться тут нельзя
            free = sorted(left)
        # users берём последней из свободных, остальное — алфавитом, чтобы
        # порядок был один и тот же от запуска к запуску.
        name = sorted(free, key=lambda n: (n == "users", n))[0]
        ordered.append((name, left.pop(name)))
    return ordered


async def user_data_left(telegram_id: int) -> dict[str, int]:
    """Что от атлета осталось в базе — таблица → сколько строк.

    Пустой словарь и есть «снесли целиком». Нужен ровно затем, чтобы после
    /admin_wipe отвечать по данным, а не по факту «запрос выполнился»: жалоба
    «снёс историю, а программа осталась» проверяется одним взглядом.
    """
    db = conn()
    left: dict[str, int] = {}
    for table, column in await _user_scoped_tables():
        cur = await db.execute(
            f"SELECT COUNT(*) FROM {table} WHERE {column} = ?", (telegram_id,)
        )
        (count,) = await cur.fetchone()
        if count:
            left[table] = count
    for table, first, second in _WIPE_PAIR_TABLES:
        cur = await db.execute(
            f"SELECT COUNT(*) FROM {table} WHERE {first} = ? OR {second} = ?",
            (telegram_id, telegram_id),
        )
        (count,) = await cur.fetchone()
        if count:
            left[table] = count
    return left


async def wipe_user_account(telegram_id: int) -> None:
    """Снести аккаунт целиком — включая саму строку `users`, чтобы следующий
    /start увидел человека новичком (см. handlers/workout.cmd_start: «первый ли
    это /start» смотрит ровно на отсутствие этой строки).

    Целиком — это буквально: сначала дети без хозяина (_WIPE_ORPHAN_DELETES),
    потом каждая таблица схемы, где хозяин есть (_user_scoped_tables). Ничего
    выписывать руками не нужно — новая таблица с user_id/telegram_id/owner_id
    попадает под снос сама, тем же вызовом.

    Состояние диалога (черновики, незакрытая тренировка) живёт не в базе, а в
    файле FSM, и сносится отдельно — fsm_storage.JSONFileStorage.drop_user,
    вызов рядом в handlers/admin.admin_wipe_go.

    Только для админских проверок онбординга на TEST_USER_ID/ADMIN_ID — вызов
    ничем не сдерживается сам по себе, единственная защита сейчас на стороне
    хендлера (админ и явный выбор из двух аккаунтов).
    """
    scoped = await _user_scoped_tables()
    # Имена файлов снимаем ДО сноса строк: после удаления спросить, какие фото
    # принадлежали этому человеку, будет уже не у кого, и они остались бы
    # лежать на диске после «стёр всё».
    cur = await conn().execute(
        "SELECT custom_photo_path FROM exercises "
        "WHERE user_id = ? AND custom_photo_path IS NOT NULL",
        (telegram_id,),
    )
    photo_names = [row[0] for row in await cur.fetchall()]
    # То же для вложений чата с тренером в приложении (chat_attachments.py):
    # файл лежит на диске, в базе — только его имя, и после сноса строк
    # ai_conversation_turns ночная чистка архива (prune_old_ai_conversations)
    # его уже не найдёт — фото осталось бы на диске навсегда.
    cur = await conn().execute(
        "SELECT image_path FROM ai_conversation_turns "
        "WHERE telegram_id = ? AND image_path IS NOT NULL",
        (telegram_id,),
    )
    attachment_names = [name for row in await cur.fetchall() for name in chat_image_names(row[0])]
    # И фото из переписки с поддержкой (support_messages.photo_path) — тот же
    # случай: файл на диске, в базе только имя.
    support_photo_names = await support_photo_names_for(telegram_id)
    # И картинки истории «Ты через год» — файлы по id генерации.
    future_ids = await future_generation_ids(telegram_id)
    async with _write_lock:
        db = conn()
        try:
            for sql in _WIPE_ORPHAN_DELETES:
                await db.execute(sql, (telegram_id,))
            for table, first, second in _WIPE_PAIR_TABLES:
                await db.execute(
                    f"DELETE FROM {table} WHERE {first} = ? OR {second} = ?",
                    (telegram_id, telegram_id),
                )
            for table, column in scoped:
                await db.execute(f"DELETE FROM {table} WHERE {column} = ?", (telegram_id,))
            await db.commit()
        except Exception:
            await db.rollback()
            raise
        finally:
            # Токен /v1 снесён вместе с аккаунтом — и в кэше жить не должен.
            _forget_api_tokens()
    for name in photo_names:
        exercise_photos.delete(name)
    if attachment_names:
        import chat_attachments

        for name in attachment_names:
            chat_attachments.delete(name)
    if support_photo_names:
        import chat_attachments

        for name in support_photo_names:
            chat_attachments.delete(name, root=config.SUPPORT_MEDIA_DIR)
    if future_ids:
        import future_history

        for generation_id in future_ids:
            future_history.delete_files(generation_id)


# ---------- muscle groups ----------

async def list_muscle_groups(
    user_id: Optional[int], global_only: bool = False, order_by_usage: bool = False
) -> list[aiosqlite.Row]:
    """order_by_usage: put the groups this user actually trains most (by sets
    logged) first, so the exercise-adding picker doesn't make everyone scan past
    groups they never touch — falls back to the fixed sort_order/name for ties
    and for anyone with no history yet.
    """
    db = conn()
    if global_only or user_id is None:
        cur = await db.execute(
            "SELECT * FROM muscle_groups WHERE user_id IS NULL AND is_archived = 0 "
            "ORDER BY sort_order, name"
        )
        return await cur.fetchall()
    if order_by_usage:
        cur = await db.execute(
            "SELECT mg.*, COALESCE(uc.cnt, 0) AS usage_count FROM muscle_groups mg "
            "LEFT JOIN ("
            "  SELECT e.primary_group_id AS gid, COUNT(*) AS cnt FROM sets s "
            "  JOIN exercises e ON e.id = s.exercise_id "
            "  JOIN workout_blocks wb ON wb.id = s.block_id "
            "  JOIN workouts w ON w.id = wb.workout_id "
            "  WHERE w.user_id = ? GROUP BY e.primary_group_id"
            ") uc ON uc.gid = mg.id "
            "WHERE (mg.user_id IS NULL OR mg.user_id = ?) AND mg.is_archived = 0 "
            "ORDER BY usage_count DESC, mg.sort_order, mg.name",
            (user_id, user_id),
        )
        return await cur.fetchall()
    cur = await db.execute(
        "SELECT * FROM muscle_groups WHERE (user_id IS NULL OR user_id = ?) AND is_archived = 0 "
        "ORDER BY sort_order, name",
        (user_id,),
    )
    return await cur.fetchall()


async def get_muscle_group(group_id: int) -> Optional[aiosqlite.Row]:
    cur = await conn().execute("SELECT * FROM muscle_groups WHERE id = ?", (group_id,))
    return await cur.fetchone()


async def create_muscle_group(user_id: int, name: str, emoji: Optional[str] = None) -> int:
    async with _write_lock:
        cur = await conn().execute(
            "INSERT INTO muscle_groups (user_id, name, emoji, sort_order) VALUES (?, ?, ?, 100)",
            (user_id, name, emoji),
        )
        await conn().commit()
        return cur.lastrowid


async def archive_muscle_group(group_id: int) -> None:
    async with _write_lock:
        await conn().execute("UPDATE muscle_groups SET is_archived = 1 WHERE id = ?", (group_id,))
        await conn().commit()


# ---------- exercises ----------

# An exercise auto-created purely as a side effect of adding a ready-made program
# (see get_or_create_user_exercise_by_name) is hidden from the user's exercise
# lists again once it's neither actually used nor still referenced by one of
# their routines — otherwise deleting that program/routine leaves junk behind
# that the user never manually added and never trained.
_VISIBLE_EXERCISE_FILTER = (
    "(e.seeded_from_program = 0 "
    "OR EXISTS (SELECT 1 FROM block_exercises be JOIN workout_blocks wb "
    "           ON wb.id = be.block_id WHERE be.exercise_id = e.id) "
    "OR EXISTS (SELECT 1 FROM routine_exercises re WHERE re.exercise_id = e.id))"
)


# Сколько подходов реально записано на упражнение — по всем тренировкам
# атлета (упражнения и так личные, чужих подходов на e.id быть не может).
# usage_count для этого не годится: он считает и тренировку, куда упражнение
# добавили, но не сделали ни одного подхода. Экрану «Прогресс» в приложении
# нужно именно «есть что показать». Коррелированный подзапрос идёт по
# idx_sets_exercise — один запрос на весь список, без N+1. Брошенная
# тренировка (discard_workout) стирает свои подходы, так что считать их тут
# не придётся.
_SET_COUNT_COLUMN = "(SELECT COUNT(*) FROM sets s WHERE s.exercise_id = e.id) AS set_count"


async def list_user_exercises_in_group(
    user_id: int, group_id: int, limit: Optional[int] = None, offset: int = 0
) -> list[aiosqlite.Row]:
    sql = (
        "SELECT e.*, "
        "(SELECT COUNT(DISTINCT wb.workout_id) FROM block_exercises be "
        "   JOIN workout_blocks wb ON wb.id = be.block_id "
        "   WHERE be.exercise_id = e.id) AS usage_count, "
        f"{_SET_COUNT_COLUMN} "
        "FROM exercises e "
        "WHERE e.user_id = ? AND e.primary_group_id = ? "
        "AND e.is_archived = 0 AND e.is_template = 0 "
        f"AND {_VISIBLE_EXERCISE_FILTER} "
        "ORDER BY usage_count DESC, e.last_used_at IS NULL, e.last_used_at DESC, e.display_name"
    )
    params: list[Any] = [user_id, group_id]
    if limit:
        sql += " LIMIT ? OFFSET ?"
        params.extend([limit, offset])
    cur = await conn().execute(sql, params)
    return await cur.fetchall()


async def count_user_exercises_in_group(user_id: int, group_id: int) -> int:
    cur = await conn().execute(
        "SELECT COUNT(*) FROM exercises e WHERE e.user_id = ? AND e.primary_group_id = ? "
        "AND e.is_archived = 0 AND e.is_template = 0 "
        f"AND {_VISIBLE_EXERCISE_FILTER}",
        (user_id, group_id),
    )
    (count,) = await cur.fetchone()
    return count


async def list_user_exercises(
    user_id: int, limit: Optional[int] = None, offset: int = 0
) -> list[aiosqlite.Row]:
    sql = (
        "SELECT e.*, "
        "(SELECT COUNT(DISTINCT wb.workout_id) FROM block_exercises be "
        "   JOIN workout_blocks wb ON wb.id = be.block_id "
        "   WHERE be.exercise_id = e.id) AS usage_count, "
        f"{_SET_COUNT_COLUMN} "
        "FROM exercises e "
        "WHERE e.user_id = ? "
        "AND e.is_archived = 0 AND e.is_template = 0 "
        f"AND {_VISIBLE_EXERCISE_FILTER} "
        "ORDER BY usage_count DESC, e.last_used_at IS NULL, e.last_used_at DESC, e.display_name"
    )
    params: list[Any] = [user_id]
    if limit:
        sql += " LIMIT ? OFFSET ?"
        params.extend([limit, offset])
    cur = await conn().execute(sql, params)
    return await cur.fetchall()


async def list_recent_exercises(
    user_id: int, limit: int, exclude_ids: tuple[int, ...] = (), not_used_since: str | None = None
) -> list[aiosqlite.Row]:
    """The user's most recently logged exercises, strictly by recency (unlike
    list_user_exercises, which ranks by usage_count first) — for a one-tap
    shortcut row so re-opening what was just done doesn't need the
    group-then-list picker.

    `not_used_since`: an ISO timestamp cutoff — exercises last logged at or
    after it are skipped. The shortcut is meant to save a trip to the picker
    for something worth doing again soon, not to re-offer what's already on
    the last couple of days' workouts (see handlers.workout._idle_view).
    """
    sql = (
        "SELECT * FROM exercises e WHERE e.user_id = ? "
        "AND e.is_archived = 0 AND e.is_template = 0 AND e.last_used_at IS NOT NULL "
        f"AND {_VISIBLE_EXERCISE_FILTER} "
    )
    params: list[Any] = [user_id]
    if exclude_ids:
        sql += f"AND e.id NOT IN ({','.join('?' * len(exclude_ids))}) "
        params.extend(exclude_ids)
    if not_used_since:
        sql += "AND e.last_used_at < ? "
        params.append(not_used_since)
    sql += "ORDER BY e.last_used_at DESC LIMIT ?"
    params.append(limit)
    cur = await conn().execute(sql, params)
    return await cur.fetchall()


# Суперсет в этом продукте — не сущность в базе, а поведение: блоки всегда
# заводятся типом "single" (ни один вызов create_block не передаёт другого), а
# «суперсет» — это когда подходы двух упражнений внутри одной тренировки идут
# вперемешку. Поэтому и подсказка «с чем ты это чередуешь» (list_superset_
# partners), и флаг «были суперсеты» в статистике/ачивке superset1
# (achievement_extremes) считаются ОДНИМ И ТЕМ ЖЕ способом — по пересечению
# окон [первый подход; последний подход] двух разных упражнений внутри одной
# тренировки. Разъедься эти два критерия — и два экрана начали бы
# противоречить друг другу на одних и тех же данных: «партнёры есть», а
# «суперсетов не было».
#
# Пересечение строгое (`<`/`>`), а минимальной длины у него нет. Один подход,
# воткнутый между двумя подходами другого упражнения, — это уже чередование.
# А вот окна, которые лишь касаются, — нет: так выглядят два упражнения,
# сделанные подряд, когда последний подход одного и первый другого попали в
# одну секунду, и так же выглядит импорт из CSV (handlers/csv_import.py пишет
# подходы пачкой, упражнение за упражнением, и все окна стыкуются почти в одной
# точке). Последовательная запись строго пересечься не может в принципе, поэтому
# ни то, ни другое суперсетом не считается.
_SET_RANGES_SQL = (
    "SELECT wb.workout_id AS workout_id, s.exercise_id AS exercise_id, "
    "       MIN(s.created_at) AS min_at, MAX(s.created_at) AS max_at "
    "FROM sets s JOIN workout_blocks wb ON wb.id = s.block_id "
    "JOIN workouts w ON w.id = wb.workout_id "
    "{where}"
    "GROUP BY wb.workout_id, s.exercise_id"
)
_RANGES_OVERLAP_SQL = (
    "r2.workout_id = r1.workout_id AND r2.exercise_id != r1.exercise_id "
    "AND r2.min_at < r1.max_at AND r2.max_at > r1.min_at"
)


async def list_superset_partners(
    user_id: int, exercise_id: int, limit: int, exclude_ids: tuple[int, ...] = ()
) -> list[aiosqlite.Row]:
    """Exercises whose sets were actually logged in the same time window as
    `exercise_id`'s, within a shared workout — i.e. genuinely worked as a
    superset (switching back and forth), not just done somewhere else in the
    same session. Supersets aren't tracked as their own relationship, so this
    is inferred from each exercise's earliest/latest set timestamp per
    workout overlapping. Ranked by how many distinct workouts they overlapped in.

    Same overlap criterion as the `has_superset` flag in achievement_extremes,
    shared through _SET_RANGES_SQL/_RANGES_OVERLAP_SQL — see the comment there.
    Unlike that flag, this one looks at unfinished workouts too: the whole point
    is to suggest a partner *during* the workout being logged right now.
    """
    sql = (
        "WITH ranges AS (" + _SET_RANGES_SQL.format(where="") + ") "
        "SELECT e.*, COUNT(DISTINCT r2.workout_id) AS pair_count "
        "FROM ranges r1 "
        "JOIN ranges r2 ON " + _RANGES_OVERLAP_SQL + " "
        "JOIN exercises e ON e.id = r2.exercise_id "
        "WHERE r1.exercise_id = ? AND e.user_id = ? AND e.is_archived = 0 AND e.is_template = 0 "
        f"AND {_VISIBLE_EXERCISE_FILTER} "
    )
    params: list[Any] = [exercise_id, user_id]
    if exclude_ids:
        sql += f"AND e.id NOT IN ({','.join('?' * len(exclude_ids))}) "
        params.extend(exclude_ids)
    sql += "GROUP BY e.id ORDER BY pair_count DESC, e.display_name LIMIT ?"
    params.append(limit)
    cur = await conn().execute(sql, params)
    return await cur.fetchall()


_FOLLOWUP_MIN_WORKOUTS = 2


async def list_common_followups(
    user_id: int, exercise_id: int, limit: int, exclude_ids: tuple[int, ...] = (),
    not_used_since: str | None = None,
) -> list[aiosqlite.Row]:
    """Exercises most often logged *after* `exercise_id` within the same past
    workout (by block order), ranked by how many distinct workouts followed it
    that way — what the idle shortcuts offer once an exercise is finished,
    instead of just whatever was logged most recently regardless of sequence.

    A single past pairing isn't a habit: one leg day that happened to end with
    abs was enough to put "abs - pull down block" on an upper-body screen, and
    the alphabetical tiebreak between all the other one-off pairings put it
    first. So a followup has to have happened in at least
    _FOLLOWUP_MIN_WORKOUTS distinct workouts to be offered at all, and equally
    frequent ones are broken by recency rather than by name. The caller gets an
    empty list when nothing qualifies (see handlers.workout._idle_view).

    `not_used_since`: an ISO timestamp cutoff — an exercise last logged at or
    after it is skipped, however often it followed this one historically: a
    "usually comes next" suggestion is dead weight when the user already did
    it a couple of days ago.
    """
    sql = (
        "SELECT e.*, COUNT(DISTINCT wb2.workout_id) AS followup_count "
        "FROM workout_blocks wb1 "
        "JOIN block_exercises be1 ON be1.block_id = wb1.id AND be1.exercise_id = ? "
        "JOIN workout_blocks wb2 ON wb2.workout_id = wb1.workout_id AND wb2.order_index > wb1.order_index "
        "JOIN block_exercises be2 ON be2.block_id = wb2.id AND be2.exercise_id != ? "
        "JOIN exercises e ON e.id = be2.exercise_id "
        "WHERE e.user_id = ? AND e.is_archived = 0 AND e.is_template = 0 "
        f"AND {_VISIBLE_EXERCISE_FILTER} "
    )
    params: list[Any] = [exercise_id, exercise_id, user_id]
    if exclude_ids:
        sql += f"AND e.id NOT IN ({','.join('?' * len(exclude_ids))}) "
        params.extend(exclude_ids)
    if not_used_since:
        sql += "AND (e.last_used_at IS NULL OR e.last_used_at < ?) "
        params.append(not_used_since)
    sql += (
        "GROUP BY e.id HAVING followup_count >= ? "
        "ORDER BY followup_count DESC, e.last_used_at DESC LIMIT ?"
    )
    params.extend([_FOLLOWUP_MIN_WORKOUTS, limit])
    cur = await conn().execute(sql, params)
    return await cur.fetchall()


async def count_user_exercises(user_id: int) -> int:
    cur = await conn().execute(
        "SELECT COUNT(*) FROM exercises e WHERE e.user_id = ? AND e.is_archived = 0 AND e.is_template = 0 "
        f"AND {_VISIBLE_EXERCISE_FILTER}",
        (user_id,),
    )
    (count,) = await cur.fetchone()
    return count


async def list_all_exercise_templates() -> list[aiosqlite.Row]:
    """The whole catalog, unfiltered by group — used to spot catalog exercises
    the AI trainer names in an answer even if the user hasn't added them yet."""
    cur = await conn().execute("SELECT * FROM exercises WHERE is_template = 1 ORDER BY display_name")
    return await cur.fetchall()


async def list_templates_in_group(group_id: int) -> list[aiosqlite.Row]:
    """Шаблоны группы — самые ходовые первыми (seed_data.catalog_popularity),
    а не по алфавиту: в «Спине» по алфавиту первыми шли «Австралийские
    подтягивания» и «Гиперэкстензия на полу», а у англоязычного алфавит был
    русский и выглядел случайным."""
    cur = await conn().execute(
        "SELECT * FROM exercises WHERE is_template = 1 AND primary_group_id = ?",
        (group_id,),
    )
    rows = [t for t in await cur.fetchall() if not is_catalog_hidden(t["name"])]
    return sorted(rows, key=lambda t: (catalog_popularity(t["name"]), search_terms.fold(t["name"])))


# Точное совпадение → начинается с запроса → содержит его где-то внутри. Без
# этого «жим» отдавал алфавит («Жим Арнольда», «Жим в тренажёре»…), и то, что
# человек искал на самом деле, оказывалось в хвосте — а хвост срезался лимитом.
_RELEVANCE_RANK = (
    "CASE WHEN py_fold({col}) = py_fold(?) THEN 0 "
    "     WHEN py_fold({col}) LIKE py_fold(?) || '%' ESCAPE '\\' THEN 1 "
    "     ELSE 2 END"
)


def _escape_like(value: str) -> str:
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _stem_filter(col: str, query: str) -> tuple[str, list[str]]:
    """Условие «в названии есть основы всех слов запроса» и параметры к нему.

    По слову, а не одной подстрокой целиком: «жим лёжа» должен находить «Жим
    штанги лёжа», где между словами запроса стоит третье. По основе, а не по
    слову: «приседания» должны находить «Присед» (см. search_terms).

    Каждое слово превращается в ГРУППУ вариантов: сама основа плюс синонимы, и
    внутри группы достаточно любого совпадения. Иначе человек, назвавший
    упражнение своим словом, не находит ничего: «махи в стороны» при каталожном
    «Разведение гантелей в стороны», «икры» при «Подъёме на носки». Стемминг
    такое не лечит — слова не однокоренные (см. search_terms.query_groups).
    """
    groups = search_terms.query_groups(query)
    if not groups:
        # Пустой запрос — не повод показать весь каталог.
        return "0", []
    params: list[str] = []
    clauses = []
    for variants in groups:
        ors = " OR ".join(f"py_has_stem({col}, ?)" for _ in variants)
        clauses.append(f"({ors})")
        params.extend(variants)
    return " AND ".join(clauses), params


# Имена, по которым ищется своё упражнение: показываемое плюс идентичность
# каталога на обоих языках (см. search_exercises).
_EXERCISE_NAME_COLS = ("e.display_name", "e.original_name", "py_en_name(e.original_name)")


def _stem_filter_any(cols: tuple[str, ...], query: str) -> tuple[str, list[str]]:
    """`_stem_filter`, где каждой группе достаточно совпасть хоть в одной из
    колонок `cols`."""
    groups = search_terms.query_groups(query)
    if not groups:
        return "0", []
    params: list[str] = []
    clauses = []
    for variants in groups:
        ors = " OR ".join(f"py_has_stem({col}, ?)" for col in cols for _ in variants)
        clauses.append(f"({ors})")
        params.extend(v for _ in cols for v in variants)
    return " AND ".join(clauses), params


async def search_exercises(user_id: int, query: str, limit: int = 20) -> list[aiosqlite.Row]:
    """Свои упражнения по запросу — по показываемому имени И по идентичности
    каталога (`original_name` и его английской локализации). Иначе копия,
    которую человек переименовал («Становая тяга» → «conventional deadlift»)
    или завёл на другом языке, не находилась по каталожному имени, а шаблон
    той же идентичности `search_exercise_templates` прячет — и упражнения не
    было в выдаче вовсе."""
    escaped = _escape_like(query)
    rank = _RELEVANCE_RANK.format(col="e.display_name")
    match, match_params = _stem_filter_any(_EXERCISE_NAME_COLS, query)
    cur = await conn().execute(
        "SELECT * FROM exercises e WHERE e.user_id = ? AND e.is_archived = 0 AND e.is_template = 0 "
        f"AND {match} "
        f"AND {_VISIBLE_EXERCISE_FILTER} "
        f"ORDER BY {rank}, py_synonym_miss(?, {', '.join(_EXERCISE_NAME_COLS)}), "
        f"py_word_start_miss(?, {', '.join(_EXERCISE_NAME_COLS)}), e.last_used_at IS NULL, e.last_used_at DESC, py_fold(e.display_name) "
        "LIMIT ?",
        (user_id, *match_params, escaped, escaped, query, query, limit),
    )
    return await cur.fetchall()


def _matches_query_groups(text: str, groups: list[tuple[str, ...]]) -> bool:
    """Python-эквивалент SQL-фильтра `_stem_filter`: все группы обязаны найти
    хоть один свой вариант в `text` (сложенном через py_fold, см.
    search_terms.has_stem)."""
    folded = search_terms.fold(text)
    return all(any(search_terms.has_stem(folded, variant) for variant in variants) for variants in groups)


def _template_relevance_rank(text: str, folded_query: str) -> int:
    """Питоновский двойник `_RELEVANCE_RANK` для одной строки-кандидата."""
    folded = search_terms.fold(text)
    if folded == folded_query:
        return 0
    if folded.startswith(folded_query):
        return 1
    return 2


def _template_search_names(canonical: str) -> list[str]:
    """Имена шаблона, по которым его ищет поиск: русское, английское и на
    языке атлета (`i18n.current_lang`). Без третьего атлет на es/pt/de/fr/tr
    не находил каталог даже точным именем — «Press de banca con barra» давал
    пусто, и подбор был для него закрыт."""
    names = [canonical, localized_exercise_name(canonical, "en")]
    lang = i18n.get_lang()
    if lang not in ("ru", "en"):
        names.append(localized_exercise_name(canonical, lang))
    return list(dict.fromkeys(names))


async def search_exercise_templates(user_id: int, query: str, limit: int = 8) -> list[aiosqlite.Row]:
    """Catalog templates matching `query` that the user hasn't already got under
    the same identity — the other half of exercise search.

    search_exercises only looks at exercises the user has already added, so a
    brand-new user typing "жим лёжа" gets "ничего не нашлось" even though a
    template with that exact name (photo, technique notes) exists — the picker
    routers fork a matching template on tap (see keyboards.exercises_keyboard's
    `templates` param) instead of leaving them to build one from scratch.

    Шаблоны в базе всегда по-русски (`t.display_name` == `t.name` ==
    `t.original_name`, см. `_sync_exercise_templates`) — они не форкаются, у
    них нет личной локализованной копии. Значит SQL-фильтр по `t.display_name`
    сравнивает английский запрос с русской строкой и не находит НИЧЕГО: набрав
    «bench», «squat» или «curl», англоязычный получал пустой список. Каталог
    маленький (100 строк), так что фильтрация и ранжирование сделаны в Python:
    для каждого шаблона берётся и русское имя, и его английская локализация
    (`seed_data.localized_exercise_name`), и групповой стемминг-поиск
    (`search_terms.query_groups`, тот же, что и в SQL-варианте) проверяется по
    обеим — независимо от языка интерфейса пользователя, той же логикой, что и
    `exercise_mentions`: и «жим лёжа», и «bench press» должны находить шаблон.

    Отбор «уже есть под этим именем» тоже был по `display_name` — а у форка на
    другом языке `display_name` локализован и никогда не совпадёт с русским
    `t.display_name`. Сравниваем по `original_name`: это идентичность форка,
    она всегда равна русскому имени шаблона независимо от языка, на котором
    форк был создан.
    """
    groups = search_terms.query_groups(query)
    if not groups:
        # Пустой запрос — не повод показать весь каталог.
        return []

    cur = await conn().execute("SELECT * FROM exercises WHERE is_template = 1")
    templates = await cur.fetchall()
    if not templates:
        return []

    # «Уже есть» — только то, что свой поиск (search_exercises) и правда
    # покажет: копия, которую завела программа и которой так и не
    # пользовались, скрыта фильтром видимости, и пряталась бы вместе с
    # шаблоном — человек не находил становую вовсе. Тап по шаблону вернёт ту
    # же копию (fork_exercise_from_template), дубля не будет.
    owned = await _visible_owned_identities(user_id)

    folded_query = search_terms.fold(query)
    scored: list[tuple] = []
    for t in templates:
        identity = t["original_name"] or t["name"]
        if search_terms.fold(identity) in owned or is_catalog_hidden(t["name"]):
            continue
        candidates = _template_search_names(t["display_name"])
        if not any(_matches_query_groups(name, groups) for name in candidates):
            continue
        # Точное совпадение — первым; «начинается с запроса» популярность не
        # перебивает: по «bench» жим лёжа выше «Bench Dips».
        rank = min(min(_template_relevance_rank(name, folded_query), 1) for name in candidates)
        # Слово запроса в имени как есть — выше найденного только синонимом:
        # по «кроссовер» сведение в кроссовере выше блочных тяг.
        synonym = search_terms.synonym_miss(query, *candidates)
        miss = search_terms.word_start_miss(query, *candidates)
        # py_fold и здесь: бинарная коллация ставила «Жим в тренажёре Хаммер»
        # раньше «Жим в тренажёре на плечи» — заглавная Х меньше строчной н.
        # Внутри одной ступени совпадения — ходовые первыми, а не по
        # алфавиту: по «жим» классический жим лёжа выше «Жима блина Свенда».
        scored.append((rank, synonym, miss, catalog_popularity(t["name"]), search_terms.fold(t["display_name"]), t))

    scored.sort(key=lambda item: item[:5])
    return [t for *_, t in scored[:limit]]


async def _visible_owned_identities(user_id: int) -> set[str]:
    """Свёрнутые идентичности (`original_name`) своих упражнений, которые свой
    поиск правда покажет, — шаблон с такой же идентичностью в выдаче каталога
    был бы вторым входом в то же упражнение."""
    cur = await conn().execute(
        "SELECT e.original_name FROM exercises e "
        "WHERE e.user_id = ? AND e.is_template = 0 AND e.is_archived = 0 "
        f"AND {_VISIBLE_EXERCISE_FILTER}",
        (user_id,),
    )
    return {
        search_terms.fold(r["original_name"]) for r in await cur.fetchall() if r["original_name"]
    }


# Сколько похожих предлагать на запрос с опечаткой — своих и каталожных
# вместе. Это подсказка «ты про это?», а не выдача: длинный список похожих
# прячет то самое одно, которое человек имел в виду.
SIMILAR_LIMIT = 5


async def similar_exercise_matches(
    user_id: int, query: str, limit: int = SIMILAR_LIMIT,
) -> tuple[list[aiosqlite.Row], list[aiosqlite.Row]]:
    """(свои, шаблоны каталога), похожие на `query` с опечаткой
    («присидания» → «Присед»), — запасной ход, когда обычный поиск
    (search_exercises + search_exercise_templates) пуст: без него человек
    видел «ничего не нашёл» и заводил дубль каталожного упражнения.

    Сверяется по тем же именам, что и обычный поиск: своё — по показываемому
    имени и идентичности каталога на обоих языках, шаблон — по русскому и
    английскому имени (search_terms.typo_score). Отбор шаблонов тот же: без
    скрытых и без тех, чья идентичность у атлета уже есть. Своё — первым,
    всего не больше `limit`, внутри — самые похожие первыми."""
    cur = await conn().execute(
        "SELECT * FROM exercises e WHERE e.user_id = ? AND e.is_archived = 0 AND e.is_template = 0 "
        f"AND {_VISIBLE_EXERCISE_FILTER}",
        (user_id,),
    )
    own_scored = []
    for r in await cur.fetchall():
        identity = r["original_name"]
        score = search_terms.typo_score(
            query, r["display_name"], *(_template_search_names(identity) if identity else ()),
        )
        if score > 0:
            own_scored.append((-score, search_terms.fold(r["display_name"]), r["id"], r))
    own_scored.sort(key=lambda item: item[:3])
    own = [r for *_, r in own_scored[:limit]]

    room = limit - len(own)
    if room <= 0:
        return own, []
    owned = await _visible_owned_identities(user_id)
    cur = await conn().execute("SELECT * FROM exercises WHERE is_template = 1")
    tpl_scored = []
    for t in await cur.fetchall():
        identity = t["original_name"] or t["name"]
        if search_terms.fold(identity) in owned or is_catalog_hidden(t["name"]):
            continue
        score = search_terms.typo_score(query, *_template_search_names(t["display_name"]))
        if score > 0:
            tpl_scored.append(
                (-score, catalog_popularity(t["name"]), search_terms.fold(t["display_name"]), t["id"], t)
            )
    tpl_scored.sort(key=lambda item: item[:4])
    return own, [t for *_, t in tpl_scored[:room]]


async def search_with_similar(
    user_id: int, query: str, limit: int = 20, template_limit: int = 8,
) -> tuple[list[aiosqlite.Row], list[aiosqlite.Row], bool]:
    """Поиск подбора упражнения целиком: (свои, шаблоны, похожие ли это).

    Обычный поиск что-то нашёл — он и отдаётся, `False`. Пусто — похожие с
    опечаткой (similar_exercise_matches) и `True`: экран показывает их под
    «Похоже, ты про:» (`search.similar`), а «Создать» оставляет ниже, а не
    первым действием."""
    own = await search_exercises(user_id, query, limit=limit)
    templates = await search_exercise_templates(user_id, query, limit=template_limit)
    if own or templates:
        return own, templates, False
    own, templates = await similar_matches(user_id, query)
    return own, templates, bool(own or templates)


async def similar_matches(
    user_id: int, query: str,
) -> tuple[list[aiosqlite.Row], list[aiosqlite.Row]]:
    """Запасной ход пустого поиска — одна точка для бота и `/v1`: сначала
    похожие с опечаткой (`similar_exercise_matches`), нет их — тот же поиск по
    началу запроса без лишних слов (`_shorter_query_matches`)."""
    own, templates = await similar_exercise_matches(user_id, query)
    if own or templates:
        return own, templates
    return await _shorter_query_matches(user_id, query)


async def _shorter_query_matches(
    user_id: int, query: str, limit: int = SIMILAR_LIMIT,
) -> tuple[list[aiosqlite.Row], list[aiosqlite.Row]]:
    """Похожие для длинного запроса, где лишние слова обнуляют выдачу: «жим в
    хаммере сидя на грудь узким» пуст целиком, а «жим в хаммере» находит «Жим
    в тренажёре Хаммер». Слова отбрасываются с конца, пока поиск не найдёт
    хоть что-то; своё — первым, всего не больше `limit`. Бесплатно — тот же
    поиск, без модели."""
    words = query.split()
    for size in range(len(words) - 1, 0, -1):
        # Хвостом не оставляем предлог: поиск подстрокой, и «…штангой на»
        # тащил бы «Присед на ящик» раньше самого «Присед со штангой».
        if len(words[size - 1]) < 3:
            continue
        shorter = " ".join(words[:size])
        if not search_terms.query_groups(shorter):
            continue
        own = await search_exercises(user_id, shorter, limit=limit)
        templates = await search_exercise_templates(user_id, shorter, limit=max(0, limit - len(own)))
        if own or templates:
            return own[:limit], templates
    return [], []


async def get_exercise(exercise_id: int) -> Optional[aiosqlite.Row]:
    cur = await conn().execute("SELECT * FROM exercises WHERE id = ?", (exercise_id,))
    return await cur.fetchone()


def _fold_exercise_name(value: str) -> str:
    """Нормализация имени для сравнения: регистр и ё→е.

    .lower() букву «ё» не сворачивает, а люди (и модель) пишут «Жим лёжа» и
    «Жим лежа» вперемешку — без этой замены совпадающее по сути имя уходило в
    unresolved и стоило AI-тренеру лишнего раунда уточнений.
    """
    return value.strip().lower().replace("ё", "е")


async def find_exercise_by_name(user_id: int, name: str) -> Optional[aiosqlite.Row]:
    """Exact case-insensitive match on the bare name or full display name (Cyrillic-safe, ё=е).

    Deliberately does NOT also compare `original_name`: an imported exercise
    can be linked to a template for its photo/technique
    (`create_exercise_matching_catalog_name`) while keeping its own, different
    display name on purpose (see `tests/test_csv_import_ai_alias.py`) — a
    lookup by the template's catalog name must NOT resolve to it. Callers that
    need to recognize "already forked this exact template, maybe under
    another language's name" (programs, `resolve_exercise_name`) use
    `find_exercise_by_original_name` explicitly instead.
    """
    cur = await conn().execute(
        "SELECT * FROM exercises WHERE user_id = ? AND is_archived = 0 AND is_template = 0", (user_id,)
    )
    rows = await cur.fetchall()
    needle = _fold_exercise_name(name)
    for r in rows:
        if _fold_exercise_name(r["name"]) == needle or _fold_exercise_name(r["display_name"]) == needle:
            return r
    return None


async def find_exercise_by_original_name(user_id: int, original_name: str) -> Optional[aiosqlite.Row]:
    """Find a user's fork of the template identified by `original_name`.

    `original_name` is the identity `exercise_media.catalog_key` reads, and
    it's always the template's Russian canonical name regardless of the
    language the fork was created (and displayed) in — see
    `fork_exercise_from_template`. Comparing on it, not `display_name`, is
    what lets forking the same template again under a different language
    resolve to the SAME row instead of creating a second one.

    Case-insensitive, ё=е-safe (`_fold_exercise_name`), same as
    `find_exercise_by_name` — `original_name` for a template fork is always
    Cyrillic, so the ASCII-only SQL `LOWER()`/`py_lower` wouldn't fold it.
    """
    cur = await conn().execute(
        "SELECT * FROM exercises WHERE user_id = ? AND is_template = 0", (user_id,)
    )
    rows = await cur.fetchall()
    needle = _fold_exercise_name(original_name)
    for r in rows:
        if r["original_name"] and _fold_exercise_name(r["original_name"]) == needle:
            return r
    return None


async def get_search_ask(key: str) -> Optional[aiosqlite.Row]:
    """Закэшированный ответ «Спросить тренера, что это» (search_ask.py)."""
    cur = await conn().execute("SELECT * FROM search_ask_cache WHERE key = ?", (key,))
    return await cur.fetchone()


async def set_search_ask(key: str, template_name: Optional[str], difference: str) -> None:
    async with _write_lock:
        await conn().execute(
            "INSERT OR REPLACE INTO search_ask_cache (key, template_name, difference, created_at) "
            "VALUES (?, ?, ?, ?)",
            (key, template_name, difference, now_iso()),
        )
        await conn().commit()


async def set_exercise_dup_suggest(exercise_id: int, payload: Optional[str]) -> None:
    """Кэш подсказки дубля (exercise_duplicates.py) — строкой JSON, как есть.
    Своя колонка упражнения: удаляется вместе с ним и с аккаунтом."""
    async with _write_lock:
        await conn().execute("UPDATE exercises SET dup_suggest = ? WHERE id = ?", (payload, exercise_id))
        await conn().commit()


async def list_active_exercises_with_identity(user_id: int) -> list[aiosqlite.Row]:
    """Живые (не в архиве) свои упражнения атлета, у которых есть
    идентичность каталога (`original_name`) — одним чтением на экран
    альтернатив (`exercise_alternatives.for_exercise`), а не по запросу на
    каждую замену."""
    cur = await conn().execute(
        "SELECT * FROM exercises WHERE user_id = ? AND is_template = 0 AND is_archived = 0 "
        "AND original_name IS NOT NULL ORDER BY id",
        (user_id,),
    )
    return await cur.fetchall()


async def find_exercise_by_display_name(user_id: int, display_name: str) -> Optional[aiosqlite.Row]:
    """Find a user's exercise by name, case-insensitively, archived or not.

    Uses `py_lower`, not SQL `LOWER()`: the built-in only case-folds ASCII, so
    "Жим лёжа" and "жим лёжа" compare as different names — and since
    `create_exercise` relies on this lookup to reuse an existing row, that
    split one exercise into two, each with its own history, records and e1RM.
    (The unique index behind it has the same ASCII-only limitation and can't be
    fixed the same way: an index can only use deterministic built-ins. This
    check runs first, so the index never sees the collision.)

    Oldest first, so an account that already accumulated such a pair keeps
    resolving to the same one of them.
    """
    cur = await conn().execute(
        "SELECT * FROM exercises WHERE user_id = ? AND is_template = 0 "
        "AND py_lower(display_name) = py_lower(?) ORDER BY id LIMIT 1",
        (user_id, display_name),
    )
    return await cur.fetchone()


async def create_exercise(
    user_id: int,
    name: str,
    group_id: Optional[int],
    equipment: Optional[str] = None,
    unilateral: bool = False,
    attachment: Optional[str] = None,
    notes: Optional[str] = None,
    *,
    measure: Optional[str] = None,
) -> int:
    """Create a new exercise, reusing an existing one with the same display name.

    `measure` — MEASURE_CARDIO у кардио (время и дистанция вместо веса ×
    повторы), None — обычное железо. Найденному по имени старому упражнению
    без подходов ставится тот же `measure`; с подходами — остаётся как было.

    A name collision (e.g. typing the same name twice, or forking the same template
    a second time) would otherwise hit the unique index and raise an unhandled
    IntegrityError, silently dropping whatever triggered the creation.

    Упражнения без группы мышц не бывает (решение владельца): без группы оно
    не видно в «Моих упражнениях», а в объёме стоит «Без группы». Поэтому
    `group_id=None` здесь значит «Другое», а найденное по имени старое
    упражнение без группы получает группу, с которой его сейчас заводят.
    """
    if group_id is None:
        group_id = (
            await cardio_muscle_group_id() if measure == MEASURE_CARDIO
            else await other_muscle_group_id()
        )
    display_name = build_display_name(name, equipment, unilateral, attachment)

    existing = await find_exercise_by_display_name(user_id, display_name)
    if existing:
        await _revive_existing_exercise(existing, group_id)
        if measure is not None and existing["measure"] != measure:
            await set_exercise_measure(existing["id"], measure)
        return existing["id"]

    async with _write_lock:
        try:
            cur = await conn().execute(
                "INSERT INTO exercises "
                "(user_id, name, primary_group_id, equipment, unilateral, attachment, "
                " display_name, original_name, notes, measure, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    user_id,
                    name,
                    group_id,
                    equipment,
                    int(unilateral),
                    attachment,
                    display_name,
                    name,
                    notes,
                    measure or None,
                    now_iso(),
                ),
            )
            await conn().commit()
            return cur.lastrowid
        except aiosqlite.IntegrityError:
            existing = await find_exercise_by_display_name(user_id, display_name)
            if existing:
                return existing["id"]
            raise


async def _revive_existing_exercise(existing: aiosqlite.Row, group_id: Optional[int]) -> None:
    """Повторное «создание» уже существующего упражнения: вернуть из архива и,
    если у него нет группы (осталось с тех пор, как так можно было), дать ту,
    с которой его сейчас заводят."""
    fixes: list[str] = []
    params: list[Any] = []
    if existing["is_archived"]:
        fixes.append("is_archived = 0")
    if existing["primary_group_id"] is None and group_id is not None:
        fixes.append("primary_group_id = ?")
        params.append(group_id)
    if not fixes:
        return
    async with _write_lock:
        await conn().execute(
            f"UPDATE exercises SET {', '.join(fixes)} WHERE id = ?", (*params, existing["id"])
        )
        await conn().commit()


async def fork_exercise_from_template(
    user_id: int,
    template_id: int,
    equipment: Optional[str] = None,
    unilateral: Optional[bool] = None,
    attachment: Optional[str] = None,
) -> int:
    """Fork a global template into a user-owned exercise.

    The name a user SEES is localized to their language (`users.lang`), but
    `original_name` — the identity key `exercise_media.catalog_key` reads for
    photos/technique, and the thing that must never change once a user has an
    exercise — is always the template's Russian canonical name, regardless of
    that language. `create_exercise` sets `original_name` equal to whatever
    `name` it's given, so a localized name would otherwise become the fork's
    (wrong) identity; the UPDATE right after puts the Russian name back.

    The identity check runs BEFORE `create_exercise`, and on `original_name`,
    not `display_name`: `create_exercise` only dedups on `display_name`, which
    is fine for a plain re-fork in the same language (same localized name both
    times) but blind once languages diverge. Forking the same template first
    at `lang=ru` then at `lang=en` produces two different `display_name`s
    ("Жим штанги лёжа" vs "Bench Press") for the identical template — without
    this check, `create_exercise` would see no collision and insert a second
    row with the same `original_name`, splitting the exercise's history,
    records and charts across two ids.
    """
    template = await get_exercise(template_id)
    if template is None:
        raise ValueError("template not found")
    existing = await find_exercise_by_original_name(user_id, template["name"])
    if existing is not None:
        await _revive_existing_exercise(existing, template["primary_group_id"])
        return existing["id"]
    final_equipment = equipment if equipment is not None else template["equipment"]
    final_unilateral = unilateral if unilateral is not None else bool(template["unilateral"])
    final_attachment = attachment if attachment is not None else template["attachment"]
    user = await get_user(user_id)
    lang = user["lang"] if user is not None else "ru"
    display_name = localized_exercise_name(template["name"], lang)
    ex_id = await create_exercise(
        user_id,
        display_name,
        template["primary_group_id"],
        final_equipment,
        final_unilateral,
        final_attachment,
    )
    # Режим нагрузки — свойство движения, а не каталога: без переноса форк
    # подтягиваний считался бы с нулевым весом, как и до всего этого.
    async with _write_lock:
        await conn().execute(
            "UPDATE exercises SET original_name = ?, bodyweight_load = ?, bodyweight_factor = ? "
            "WHERE id = ?",
            (template["name"], template["bodyweight_load"], template["bodyweight_factor"], ex_id),
        )
        await conn().commit()
    # Кардио — тоже свойство движения: форк «Бега на дорожке» меряется
    # временем. Своё упражнение с подходами под тем же именем не трогаем.
    if template["measure"]:
        await set_exercise_measure(ex_id, template["measure"])
    return ex_id


async def exercise_has_sets(exercise_id: int) -> bool:
    cur = await conn().execute("SELECT 1 FROM sets WHERE exercise_id = ? LIMIT 1", (exercise_id,))
    return await cur.fetchone() is not None


async def set_exercise_measure(exercise_id: int, measure: Optional[str]) -> bool:
    """Сменить, чем меряется упражнение (MEASURE_CARDIO или None — вес ×
    повторы). False — у упражнения уже есть подходы и `measure` другой: их
    пришлось бы переписывать («80×8» стали бы «0 минут»), так что не меняем."""
    measure = measure or None
    ex = await get_exercise(exercise_id)
    if ex is None:
        return False
    if (ex["measure"] or None) == measure:
        return True
    if await exercise_has_sets(exercise_id):
        return False
    async with _write_lock:
        await conn().execute(
            "UPDATE exercises SET measure = ? WHERE id = ?", (measure, exercise_id)
        )
        await conn().commit()
    return True


async def update_exercise_name(exercise_id: int, name: str) -> bool:
    """Rename in place (same row/id) so existing sets keep their stats. Returns False on name clash.

    The clash check is the same `py_lower` lookup `create_exercise` does, and
    for the same reason: the unique index behind it folds case with SQL
    `LOWER()`, which is ASCII-only, so on a Cyrillic name it never fires. Left
    to the index alone, renaming «Разводка» to «ЖИМ ЛЁЖА» happily sat down next
    to an existing «Жим лёжа» — two rows for one lift, each accumulating its own
    history, while every name-based resolver (programs, share import, CSV, the
    AI trainer) silently picked whichever was older.
    """
    ex = await get_exercise(exercise_id)
    if ex is None:
        return False
    display_name = build_display_name(name, ex["equipment"], bool(ex["unilateral"]), ex["attachment"])
    clash = await find_exercise_by_display_name(ex["user_id"], display_name)
    # Renaming to its own name (or just changing its case) is not a clash.
    if clash is not None and clash["id"] != exercise_id:
        return False
    async with _write_lock:
        try:
            await conn().execute(
                "UPDATE exercises SET name = ?, display_name = ? WHERE id = ?",
                (name, display_name, exercise_id),
            )
        except aiosqlite.IntegrityError:
            return False
        await conn().commit()
        return True


# Исходы «⧉ Сделать копию» (copy_exercise). Не bool, а причина — по той же
# логике, что у MERGE_*: «то же имя», «занято другим» и «лежит в архиве» —
# три разных следующих шага для человека.
COPY_OK = "ok"
COPY_NOT_FOUND = "not_found"      # нет такого, чужое или шаблон каталога
COPY_EMPTY_NAME = "empty"
COPY_SAME_NAME = "same"           # имя совпало с источником
COPY_NAME_TAKEN = "taken"         # имя занято другим живым упражнением
COPY_NAME_ARCHIVED = "archived"   # имя занято упражнением в архиве


async def _copy_name_clash(
    user_id: int, source_id: Optional[int], source_names: Iterable[str], name: str, display_name: str
) -> Optional[str]:
    """Чем занято имя копии — None, если свободно.

    `source_names` — все имена источника, с которыми копия совпадать не может:
    у своего упражнения его `name` и `display_name`, у шаблона каталога —
    идентичность (русское имя) и показанное атлету на его языке.
    `source_id` — id своего упражнения-источника (живое совпадение с ним самим
    — «то же имя», а не «занято»); у шаблона None: шаблон в списке атлета не
    лежит, а его форк — уже другое упражнение, и имя им занято.

    Сравнение то же, что у всех проверок уникальности имени упражнения:
    `_fold_exercise_name` (регистр, пробелы по краям, ё=е) по `name` И
    `display_name` — `find_exercise_by_name` для живых. Архив проверяется
    отдельно и тоже запрещает: уникальный индекс по display_name архив не
    исключает, а `create_exercise` на совпавшем имени достаёт старое из архива
    — копия с таким именем либо упала бы на индексе, либо после «Вернуть из
    архива» дала бы два упражнения под одним именем.
    """
    folded = {_fold_exercise_name(name), _fold_exercise_name(display_name)}
    if folded & {_fold_exercise_name(n) for n in source_names if n}:
        return COPY_SAME_NAME
    for candidate in (name, display_name):
        live = await find_exercise_by_name(user_id, candidate)
        if live is not None:
            return COPY_SAME_NAME if source_id is not None and live["id"] == source_id else COPY_NAME_TAKEN
    cur = await conn().execute(
        "SELECT name, display_name FROM exercises "
        "WHERE user_id = ? AND is_archived = 1 AND is_template = 0",
        (user_id,),
    )
    for row in await cur.fetchall():
        if folded & {_fold_exercise_name(row["name"]), _fold_exercise_name(row["display_name"])}:
            return COPY_NAME_ARCHIVED
    return None


def _strip_copy_display_suffix(source, name: str) -> str:
    """Убрать из имени копии хвост показа источника («· гантели», «· канат ·
    штанга»), если он туда приехал.

    Приложение подставляет в поле `display_name` источника — у бота голого
    `name` в ответе `/v1` нет, — и копия «Тяга · гантели — узкий хват»
    иначе получила бы `display_name` «Тяга · гантели — узкий хват ·
    гантели»: хвост дважды. Хвост собирается тем же build_display_name, что
    строит его у самого упражнения, а не руками, — разделитель и порядок
    частей живут в одном месте. Ищется без регистра, где бы ни стоял: в
    конце (прислали имя как есть) или посередине (дописали после него).
    """
    marker = "\x00"
    suffix = build_display_name(
        marker, source["equipment"], bool(source["unilateral"]), source["attachment"]
    )[len(marker):]
    if not suffix or not name:
        return name
    at = name.lower().find(suffix.lower())
    if at < 0:
        return name
    return " ".join((name[:at] + " " + name[at + len(suffix):]).split())


async def _insert_copy(
    user_id: int,
    source,
    new_name: str,
    *,
    source_id: Optional[int],
    source_names: Iterable[str],
    media_from: Optional[str],
    description: Optional[str],
    notes: Optional[str],
    photo_file_id: Optional[str],
    media_hidden: bool = False,
) -> tuple[str, Optional[int]]:
    """Правила «⧉ Сделать копию» — одни на оба источника (своё упражнение,
    copy_exercise, и шаблон каталога, copy_template_exercise): хвост показа
    из имени, пустое имя, отказы по имени (_copy_name_clash), группа «Другое»
    вместо пустой, и сама строка с `original_name` = NULL и `is_copy` = 1.
    Что переносится сверх настроек движения (описание, заметки, фото,
    показывать ли картинки техники), решает вызывающий."""
    name = _strip_copy_display_suffix(source, (new_name or "").strip())
    if not name:
        return COPY_EMPTY_NAME, None
    display_name = build_display_name(
        name, source["equipment"], bool(source["unilateral"]), source["attachment"]
    )
    clash = await _copy_name_clash(user_id, source_id, source_names, name, display_name)
    if clash is not None:
        return clash, None
    group_id = source["primary_group_id"]
    if group_id is None:
        group_id = await other_muscle_group_id()
    async with _write_lock:
        try:
            cur = await conn().execute(
                "INSERT INTO exercises "
                "(user_id, name, primary_group_id, equipment, unilateral, attachment, "
                " display_name, original_name, notes, created_at, bodyweight_load, "
                " bodyweight_factor, description, custom_photo_file_id, media_from, "
                " media_hidden, is_copy) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, NULL, ?, ?, ?, ?, ?, ?, ?, ?, 1)",
                (
                    user_id, name, group_id, source["equipment"], int(source["unilateral"] or 0),
                    source["attachment"], display_name, notes, now_iso(),
                    source["bodyweight_load"], source["bodyweight_factor"],
                    description, photo_file_id, media_from, int(media_hidden),
                ),
            )
            await conn().commit()
        except aiosqlite.IntegrityError:
            return COPY_NAME_TAKEN, None
    return COPY_OK, cur.lastrowid


async def copy_exercise(
    user_id: int, exercise_id: int, new_name: str, *,
    keep_media: bool = True, keep_description: bool = True,
) -> tuple[str, Optional[int]]:
    """«⧉ Сделать копию»: новое своё упражнение с настройками источника и
    чистой историей. Один путь для бота (handlers/exercises.py) и
    `POST /v1/exercises/{id}/copy`. Возвращает (COPY_*, id копии или None).
    Копия шаблона каталога — copy_template_exercise, правила у них общие
    (_insert_copy).

    Переносится: группа, снаряд, одна рука, насадка, режим веса тела,
    своя цель отдыха, описание, заметки и своё фото (файл копируется, ссылка Telegram — та же:
    это та же картинка). Своих настроек «диапазон повторов/цель» у упражнения
    нет — диапазон живёт в `users`, цель — в дне программы (`routine_exercises`),
    а членство в программах не копируется.

    Не переносится: подходы, тренировки, рекорды, синонимы, программы,
    архив, `import_batch_id`, `seeded_from_program`, `is_template`.

    Идентичность против показа (CLAUDE.md): `original_name` копии — NULL.
    Копия не форк каталога, и дедуп, поиск по идентичности и импорт не должны
    её склеивать с источником. Картинки техники при этом те же — через
    `media_from` (идентичность источника; у копии копии — его `media_from`),
    который читает только exercise_media.media_key.

    Картинки и описание — по выбору атлета (вариацию часто делают как раз
    потому, что движение другое): `keep_media=False` — без своего фото и с
    убранными картинками техники (`media_hidden`; `media_from` остаётся,
    чтобы их можно было вернуть в правке), `keep_description=False` — без
    описания. Убранные у источника картинки копия наследует убранными.
    """
    source = await get_exercise(exercise_id)
    if source is None or source["user_id"] != user_id or source["is_template"]:
        return COPY_NOT_FOUND, None
    outcome, new_id = await _insert_copy(
        user_id, source, new_name,
        source_id=source["id"],
        source_names=(source["name"], source["display_name"]),
        media_from=source["original_name"] or source["media_from"],
        description=source["description"] if keep_description else None,
        notes=source["notes"],
        photo_file_id=source["custom_photo_file_id"] if keep_media else None,
        media_hidden=bool(source["media_hidden"]) or not keep_media,
    )
    if outcome != COPY_OK:
        return outcome, None
    if keep_media:
        photo_name = exercise_photos.duplicate(exercise_photos.stored_name(source), new_id)
        if photo_name is not None:
            await set_exercise_photo_path(new_id, photo_name)
    # Своя цель отдыха — настройка движения, как снаряд: едет в копию.
    if source["rest_seconds"] is not None:
        await set_exercise_rest_seconds(new_id, source["rest_seconds"])
    return COPY_OK, new_id


async def copy_template_exercise(
    user_id: int, template_id: int, new_name: str, *,
    keep_media: bool = True, keep_description: bool = True,
) -> tuple[str, Optional[int]]:
    """«⧉ Сделать копию» шаблона каталога: своё упражнение с настройками
    шаблона под своим именем — в отличие от «➕ Добавить»
    (fork_exercise_from_template), который заводит сам каталожный снаряд.
    Один путь для бота (превью шаблона, handlers/exercises.py) и
    `POST /v1/exercise-templates/{id}/copy`; правила — общие с copy_exercise
    (_insert_copy). Возвращает (COPY_*, id копии или None).

    Переносится: группа, снаряд, одна рука, насадка, режим и доля веса тела
    и описание техники каталога на языке атлета — текстом в `description`:
    каталожное описание ищется по идентичности, а её у копии нет. Дальше это
    его собственный текст, и смена языка его не переводит — как и имя,
    которое он набрал сам.

    Имя не может совпасть ни с идентичностью шаблона (русское имя), ни с
    тем, что атлет видит на своём языке, ни с любым своим упражнением,
    архив включительно — в том числе с уже добавленным форком этого шаблона.

    `original_name` = NULL: копия — НЕ каталожное упражнение, и форк, дедуп,
    поиск по идентичности, импорт и смена языка её с шаблоном не склеивают.
    Картинки техники — шаблона, через `media_from` = его идентичность.
    `keep_media=False` — картинки убраны (`media_hidden`, вернуть можно в
    правке), `keep_description=False` — без описания техники.
    """
    template = await get_exercise(template_id)
    if template is None or not template["is_template"] or template["user_id"] is not None:
        return COPY_NOT_FOUND, None
    user = await get_user(user_id)
    lang = user["lang"] if user is not None and user["lang"] else i18n.DEFAULT_LANG
    return await _insert_copy(
        user_id, template, new_name,
        source_id=None,
        source_names=(
            template["name"], template["display_name"],
            localized_exercise_name(template["name"], lang),
        ),
        media_from=template["name"],
        description=exercise_descriptions.get_description(template["name"], lang) if keep_description else None,
        notes=None,
        photo_file_id=None,
        media_hidden=not keep_media,
    )


async def set_exercise_media_hidden(exercise_id: int, hidden: bool) -> None:
    """Убрать (True) или вернуть (False) картинки техники каталога — клип и
    кадры — у одного упражнения. Своё фото атлета этим не трогается: у него
    своя ручка (DELETE /v1/exercises/{id}/photo, «🗑 Удалить фото»)."""
    async with _write_lock:
        await conn().execute(
            "UPDATE exercises SET media_hidden = ? WHERE id = ?", (int(hidden), exercise_id)
        )
        await conn().commit()


async def update_exercise_group(exercise_id: int, group_id: Optional[int]) -> None:
    """Move an exercise to another muscle group in place (same row/id) so its
    sets and history stay attached to it.

    Снять группу нельзя: `None` значит «Другое» (см. `create_exercise`)."""
    if group_id is None:
        group_id = await other_muscle_group_id()
        if group_id is None:
            return
    async with _write_lock:
        await conn().execute(
            "UPDATE exercises SET primary_group_id = ? WHERE id = ?", (group_id, exercise_id)
        )
        await conn().commit()


async def touch_exercise_last_used(exercise_id: int) -> None:
    async with _write_lock:
        await conn().execute(
            "UPDATE exercises SET last_used_at = ? WHERE id = ?", (now_iso(), exercise_id)
        )
        await conn().commit()


async def archive_exercise(exercise_id: int) -> None:
    async with _write_lock:
        await conn().execute("UPDATE exercises SET is_archived = 1 WHERE id = ?", (exercise_id,))
        await conn().commit()


async def unarchive_exercise(exercise_id: int) -> None:
    async with _write_lock:
        await conn().execute("UPDATE exercises SET is_archived = 0 WHERE id = ?", (exercise_id,))
        await conn().commit()


async def list_archived_exercises(user_id: int) -> list[aiosqlite.Row]:
    cur = await conn().execute(
        "SELECT * FROM exercises e WHERE e.user_id = ? AND e.is_archived = 1 AND e.is_template = 0 "
        "ORDER BY e.display_name",
        (user_id,),
    )
    return await cur.fetchall()


async def set_exercise_photo(
    exercise_id: int, file_id: Optional[str], local_name: Optional[str] = None
) -> None:
    """Store a user-uploaded reference photo for an exercise, replacing whatever
    custom photo it had before.

    Обе колонки пишутся одной операцией и всегда про ОДНО фото: `file_id` —
    ссылка в Telegram, `local_name` — имя файла в config.EXERCISE_PHOTO_DIR
    (см. exercise_photos.py). Из бота приезжают оба (фото пришло в чат и тут
    же легло на диск), из приложения — только `local_name`: file_id у нас
    взяться неоткуда, и записать старый было бы враньём — он показывал бы
    в Telegram ПРЕЖНЮЮ картинку. Бот в этом случае отправит файл с диска и
    сам положит новый file_id обратно (set_exercise_photo_file_id).

    Файл прошлого фото сносится здесь же: замена не должна оставлять на
    диске картинку, на которую больше никто не ссылается.
    """
    previous = await get_exercise(exercise_id)
    previous_name = exercise_photos.stored_name(previous) if previous else None
    async with _write_lock:
        await conn().execute(
            "UPDATE exercises SET custom_photo_file_id = ?, custom_photo_path = ? WHERE id = ?",
            (file_id, local_name, exercise_id),
        )
        await conn().commit()
    if previous_name and previous_name != local_name:
        exercise_photos.delete(previous_name)


async def set_exercise_photo_path(exercise_id: int, local_name: str) -> None:
    """Дописать локальный файл к фото, у которого пока есть только ссылка в
    Telegram — перенос старых фото (exercise_photos.backfill_from_telegram).
    `custom_photo_file_id` сознательно не трогаем: это та же самая картинка,
    и дешёвая переотправка по ссылке остаётся рабочей."""
    async with _write_lock:
        await conn().execute(
            "UPDATE exercises SET custom_photo_path = ? WHERE id = ?", (local_name, exercise_id)
        )
        await conn().commit()


async def set_exercise_photo_file_id(exercise_id: int, file_id: str) -> None:
    """Запомнить file_id, который Telegram вернул на отправку файла с диска.

    Обратная сторона set_exercise_photo: фото, приехавшее из приложения (или
    пережившее смену токена), бот отправляет файлом ровно один раз, а дальше
    — снова ссылкой. Локальный файл при этом остаётся на месте: он источник
    правды, а не кэш."""
    async with _write_lock:
        await conn().execute(
            "UPDATE exercises SET custom_photo_file_id = ? WHERE id = ?", (file_id, exercise_id)
        )
        await conn().commit()


async def list_exercises_with_unsaved_photo() -> list[aiosqlite.Row]:
    """Упражнения, у которых фото есть только ссылкой в Telegram — вход для
    переноса на свой диск. Только id и file_id: остальные поля переносу не
    нужны, а строк тут может быть много."""
    cur = await conn().execute(
        "SELECT id, custom_photo_file_id FROM exercises "
        "WHERE custom_photo_file_id IS NOT NULL AND custom_photo_path IS NULL"
    )
    return await cur.fetchall()


async def delete_exercise_photo(exercise_id: int) -> None:
    """Remove a user-uploaded reference photo, falling back to any bundled demo photos.

    Чистим обе колонки и сам файл: «удалил фото» не должно означать «файл
    остался лежать, просто на него больше не смотрят»."""
    exercise = await get_exercise(exercise_id)
    local_name = exercise_photos.stored_name(exercise) if exercise else None
    async with _write_lock:
        await conn().execute(
            "UPDATE exercises SET custom_photo_file_id = NULL, custom_photo_path = NULL WHERE id = ?",
            (exercise_id,),
        )
        await conn().commit()
    exercise_photos.delete(local_name)


async def set_workout_exercise_note(workout_id: int, exercise_id: int, note: Optional[str]) -> None:
    """Store a free-text note (technique cue, injury flag) for this exercise in
    this specific workout — not the exercise in general, so it doesn't
    resurface on unrelated later sessions. Passing None/empty clears it."""
    async with _write_lock:
        if note:
            await conn().execute(
                "INSERT INTO exercise_notes (workout_id, exercise_id, note) VALUES (?, ?, ?) "
                "ON CONFLICT (workout_id, exercise_id) DO UPDATE SET note = excluded.note",
                (workout_id, exercise_id, note),
            )
        else:
            await conn().execute(
                "DELETE FROM exercise_notes WHERE workout_id = ? AND exercise_id = ?",
                (workout_id, exercise_id),
            )
        await conn().commit()


async def get_workout_exercise_note(workout_id: int, exercise_id: int) -> Optional[str]:
    cur = await conn().execute(
        "SELECT note FROM exercise_notes WHERE workout_id = ? AND exercise_id = ?",
        (workout_id, exercise_id),
    )
    row = await cur.fetchone()
    return row["note"] if row else None


async def list_workout_notes_for_exercise(exercise_id: int) -> dict[int, str]:
    """Every {workout_id: note} this exercise has, for the progress screen to
    show each past session's own note next to it."""
    cur = await conn().execute(
        "SELECT workout_id, note FROM exercise_notes WHERE exercise_id = ?", (exercise_id,)
    )
    rows = await cur.fetchall()
    return {r["workout_id"]: r["note"] for r in rows}


async def set_exercise_description(exercise_id: int, description: Optional[str]) -> None:
    """Store the user's own technique description for an exercise — the same
    role exercise_descriptions.EXERCISE_DESCRIPTIONS plays for catalog templates,
    but per-user and editable, since a custom exercise has no template entry to
    fall back on. Passing None/empty clears it."""
    async with _write_lock:
        await conn().execute(
            "UPDATE exercises SET description = ? WHERE id = ?", (description or None, exercise_id)
        )
        await conn().commit()


# Почему объединение возвращает не bool, а причину: у отказа их несколько, и
# «не получилось» вместо «это упражнение сейчас в открытой тренировке» —
# ровно тот ответ, после которого человек жмёт кнопку ещё раз.
MERGE_OK = "ok"
MERGE_INVALID = "invalid"            # не своё, шаблон, одна и та же строка
MERGE_TARGET_ARCHIVED = "archived"   # цель в архиве — история уехала бы туда же
MERGE_IN_ACTIVE_WORKOUT = "active"   # одна из сторон открыта в текущей тренировке


async def _exercise_in_active_workout(user_id: int, exercise_id: int) -> bool:
    """Открыто ли упражнение в текущей тренировке.

    Смотрим на `block_exercises`, а не на записанные подходы: таб можно открыть
    и ещё ничего в него не записать, и именно такой — пустой, но открытый —
    самый опасный, FSM уже держит его id.
    """
    active = await get_active_workout(user_id)
    if active is None:
        return False
    cur = await conn().execute(
        "SELECT 1 FROM block_exercises be JOIN workout_blocks b ON b.id = be.block_id "
        "WHERE b.workout_id = ? AND be.exercise_id = ? LIMIT 1",
        (active["id"], exercise_id),
    )
    return await cur.fetchone() is not None


async def merge_exercises(
    user_id: int, keep_id: int, drop_id: int, *, journal_out: Optional[dict] = None
) -> str:
    """Merges drop_id into keep_id — for when the same movement got logged
    under two different names/entries (e.g. typed once as "ягодичный мостик",
    later as "glute bridge") and the user wants one combined history instead
    of two split ones.

    Repoints every set, workout block and routine slot from drop_id to
    keep_id, carries over drop's description/photo/notes if keep has none of
    its own, and then removes drop_id entirely. Returns one of the MERGE_*
    constants.

    Every table that references `exercise_id` gets an explicit answer to "what
    if both rows are already here", because only one of them (exercise_notes,
    with its composite primary key) would have complained on its own — and the
    silent ones left the survivor listed twice in a routine day and inside a
    superset block.
    """
    if keep_id == drop_id:
        return MERGE_INVALID
    keep = await get_exercise(keep_id)
    drop = await get_exercise(drop_id)
    if keep is None or drop is None:
        return MERGE_INVALID
    if keep["user_id"] != user_id or drop["user_id"] != user_id:
        return MERGE_INVALID
    if keep["is_template"] or drop["is_template"]:
        return MERGE_INVALID
    # Цель в архиве: перенести туда всю историю значит убрать её из каждого
    # списка сразу, а искать в «🗄 Архив» человек не пойдёт — он не знает, что
    # её туда унесло. Цель могла быть заархивирована уже после того, как
    # клавиатура с кнопкой отрисовалась.
    if keep["is_archived"]:
        return MERGE_TARGET_ARCHIVED
    # Открытая тренировка держит id упражнения в FSM (open_exercises/open_blocks);
    # удалить строку из-под неё значит оставить экран записи подхода указывающим
    # в никуда.
    if await _exercise_in_active_workout(user_id, keep_id) or await _exercise_in_active_workout(
        user_id, drop_id
    ):
        return MERGE_IN_ACTIVE_WORKOUT

    # Каждый DML ниже под одной транзакцией: частичный перенос, брошенный на
    # середине (см. discard_workout про то же рассуждение), оставил бы историю
    # переехавшей только наполовину — часть подходов уже на keep_id, часть ещё
    # на drop_id, который следующая строка вот-вот удалит совсем.
    merge_id = uuid.uuid4().hex
    async with _write_lock:
        db = conn()
        try:
            # Журнал — до любого переноса и в той же транзакции: что именно
            # переехало и откуда, чтобы «Разъединить» вернуло ровно это (см.
            # undo_exercise_merge). Без него объединение было необратимым.
            payload = await _merge_journal_payload(db, keep, drop)
            await db.execute(
                "INSERT INTO exercise_merges (id, user_id, keep_id, drop_id, payload, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (merge_id, user_id, keep_id, drop_id, json.dumps(payload, ensure_ascii=False), now_iso()),
            )
            # Старое имя → оставшееся упражнение: повторный импорт файла, где
            # упражнение звалось по-старому, ляжет сюда, а не воскресит
            # снесённое (см. find_exercise_by_alias). Уже заведённые на
            # снесённое имена переезжают следом.
            await db.execute(
                "UPDATE exercise_aliases SET exercise_id = ? WHERE exercise_id = ?", (keep_id, drop_id)
            )
            for folded in payload["aliases_created"]:
                await db.execute(
                    "INSERT OR IGNORE INTO exercise_aliases "
                    "(user_id, folded_name, exercise_id, source, created_at) VALUES (?, ?, ?, 'merge', ?)",
                    (user_id, folded, keep_id, now_iso()),
                )
            await db.execute(
                "UPDATE sets SET exercise_id = ? WHERE exercise_id = ?", (keep_id, drop_id)
            )
            # block_exercises: у одного блока (суперсета) могли быть оба упражнения.
            # UNIQUE на (block_id, exercise_id) нет, так что БД пропустила бы дубль
            # молча — блок с одной и той же строкой дважды ломает и экран живой
            # сессии, и редактирование прошлой тренировки.
            await db.execute(
                "DELETE FROM block_exercises WHERE exercise_id = ? AND block_id IN "
                "(SELECT block_id FROM block_exercises WHERE exercise_id = ?)",
                (drop_id, keep_id),
            )
            await db.execute(
                "UPDATE block_exercises SET exercise_id = ? WHERE exercise_id = ?", (keep_id, drop_id)
            )
            # routine_exercises: то же самое днём программы. Схему и правило
            # прогрессии подбираем со стороны, которую убираем, если у оставшейся
            # их нет, — иначе объединение молча обнуляло бы «4×8».
            await db.execute(
                "UPDATE routine_exercises SET "
                "  target = COALESCE(target, (SELECT d.target FROM routine_exercises d "
                "    WHERE d.exercise_id = ? AND d.routine_id = routine_exercises.routine_id)), "
                "  progression = COALESCE(progression, (SELECT d.progression FROM routine_exercises d "
                "    WHERE d.exercise_id = ? AND d.routine_id = routine_exercises.routine_id)) "
                "WHERE exercise_id = ? AND routine_id IN "
                "  (SELECT routine_id FROM routine_exercises WHERE exercise_id = ?)",
                (drop_id, drop_id, keep_id, drop_id),
            )
            await db.execute(
                "DELETE FROM routine_exercises WHERE exercise_id = ? AND routine_id IN "
                "(SELECT routine_id FROM routine_exercises WHERE exercise_id = ?)",
                (drop_id, keep_id),
            )
            await db.execute(
                "UPDATE routine_exercises SET exercise_id = ? WHERE exercise_id = ?", (keep_id, drop_id)
            )
            # exercise_notes is keyed on (workout_id, exercise_id) — if a workout
            # already has a note under keep_id, drop_id's note for that same
            # workout would collide with the row it's about to become, so it's
            # dropped in favor of keep's.
            await db.execute(
                "DELETE FROM exercise_notes WHERE exercise_id = ? AND workout_id IN "
                "(SELECT workout_id FROM exercise_notes WHERE exercise_id = ?)",
                (drop_id, keep_id),
            )
            await db.execute(
                "UPDATE exercise_notes SET exercise_id = ? WHERE exercise_id = ?", (keep_id, drop_id)
            )
            if drop["last_used_at"] and (not keep["last_used_at"] or drop["last_used_at"] > keep["last_used_at"]):
                await db.execute(
                    "UPDATE exercises SET last_used_at = ? WHERE id = ?", (drop["last_used_at"], keep_id)
                )
            if not keep["description"] and drop["description"]:
                await db.execute(
                    "UPDATE exercises SET description = ? WHERE id = ?", (drop["description"], keep_id)
                )
            # Фото переезжает ПАРОЙ колонок: ссылка в Telegram и файл на
            # диске — это одна и та же картинка, и разошедшаяся пара показала
            # бы в боте одно, а в приложении другое. Поэтому условие одно на
            # обе: своё фото у оставшегося упражнения есть — оно и остаётся,
            # нет — забираем целиком у того, которое сносим.
            if not exercise_photos.has_photo(keep) and exercise_photos.has_photo(drop):
                await db.execute(
                    "UPDATE exercises SET custom_photo_file_id = ?, custom_photo_path = ? WHERE id = ?",
                    (drop["custom_photo_file_id"], exercise_photos.stored_name(drop), keep_id),
                )
                dropped_photo_name = None
            else:
                # Фото сносимого упражнения не пригодилось — его файл иначе
                # остался бы на диске без единой ссылки из базы.
                dropped_photo_name = exercise_photos.stored_name(drop)
            if not keep["notes"] and drop["notes"]:
                await db.execute(
                    "UPDATE exercises SET notes = ? WHERE id = ?", (drop["notes"], keep_id)
                )
            await db.execute("DELETE FROM exercises WHERE id = ?", (drop_id,))
            await db.commit()
        except Exception:
            await db.rollback()
            raise
    # Фото снесённого упражнения с диска не стираем сразу: «Разъединить»
    # вернёт карточку вместе с ним. Файл уходит, когда журнал объединения
    # отживёт своё (prune_old_exercise_merges) или раньше — если фото так и
    # осталось без хозяина.
    del dropped_photo_name
    if journal_out is not None:
        journal_out["merge_id"] = merge_id
    return MERGE_OK


async def _merge_journal_payload(db, keep, drop) -> dict:
    """Что объединение keep ← drop сейчас перенесёт или удалит — снимок для
    undo_exercise_merge. Читается внутри той же транзакции, до переноса."""
    keep_id, drop_id = keep["id"], drop["id"]

    async def rows(sql: str, params: tuple) -> list[dict]:
        cur = await db.execute(sql, params)
        return [dict(r) for r in await cur.fetchall()]

    sets_moved = [r["id"] for r in await rows("SELECT id FROM sets WHERE exercise_id = ?", (drop_id,))]
    block_rows = await rows(
        "SELECT id, block_id, order_in_block FROM block_exercises WHERE exercise_id = ?", (drop_id,)
    )
    keep_blocks = {r["block_id"] for r in await rows(
        "SELECT block_id FROM block_exercises WHERE exercise_id = ?", (keep_id,)
    )}
    routine_rows = await rows("SELECT * FROM routine_exercises WHERE exercise_id = ?", (drop_id,))
    keep_routines = {r["routine_id"]: r for r in await rows(
        "SELECT * FROM routine_exercises WHERE exercise_id = ?", (keep_id,)
    )}
    note_rows = await rows("SELECT workout_id, note FROM exercise_notes WHERE exercise_id = ?", (drop_id,))
    keep_notes = {r["workout_id"] for r in await rows(
        "SELECT workout_id FROM exercise_notes WHERE exercise_id = ?", (keep_id,)
    )}
    alias_rows = await rows(
        "SELECT folded_name FROM exercise_aliases WHERE exercise_id = ?", (drop_id,)
    )
    existing_aliases = {r["folded_name"] for r in await rows(
        "SELECT folded_name FROM exercise_aliases WHERE user_id = ?", (drop["user_id"],)
    )}
    created = []
    for value in (drop["display_name"], drop["name"]):
        folded = _fold_exercise_name(value or "")
        if folded and folded not in existing_aliases and folded not in created:
            created.append(folded)
    return {
        "drop": dict(drop),
        "keep_before": {
            k: keep[k] for k in (
                "last_used_at", "description", "custom_photo_file_id", "custom_photo_path", "notes",
            )
        },
        "sets": sets_moved,
        "blocks_moved": [r for r in block_rows if r["block_id"] not in keep_blocks],
        "blocks_deleted": [r for r in block_rows if r["block_id"] in keep_blocks],
        "routines_moved": [r for r in routine_rows if r["routine_id"] not in keep_routines],
        "routines_deleted": [r for r in routine_rows if r["routine_id"] in keep_routines],
        "keep_routines_before": [
            {"id": keep_routines[r["routine_id"]]["id"],
             "target": keep_routines[r["routine_id"]]["target"],
             "progression": keep_routines[r["routine_id"]]["progression"]}
            for r in routine_rows if r["routine_id"] in keep_routines
        ],
        "notes_moved": [r for r in note_rows if r["workout_id"] not in keep_notes],
        "notes_deleted": [r for r in note_rows if r["workout_id"] in keep_notes],
        "aliases_repointed": [r["folded_name"] for r in alias_rows],
        "aliases_created": created,
    }


UNMERGE_OK = "ok"
UNMERGE_NOT_FOUND = "not_found"      # чужое, неизвестное или уже разъединённое
UNMERGE_NAME_TAKEN = "name_taken"    # имя снесённого с тех пор занял кто-то ещё
UNMERGE_IN_ACTIVE_WORKOUT = "active"  # оставшееся открыто в текущей тренировке


async def get_exercise_merge(merge_id: str) -> Optional[aiosqlite.Row]:
    cur = await conn().execute("SELECT * FROM exercise_merges WHERE id = ?", (merge_id,))
    return await cur.fetchone()


async def undo_exercise_merge(user_id: int, merge_id: str) -> tuple[str, Optional[int], int]:
    """«Разъединить»: вернуть снесённое объединением упражнение с той же
    карточкой и тем же id и увезти обратно всё, что переехало (подходы, места
    в тренировках и днях программ, заметки, имена для импорта). Возвращает
    (UNMERGE_*, id восстановленного упражнения, сколько подходов вернулось).

    Что после объединения поменяли руками, не трогаем: подход, который с тех
    пор удалили, вернуть нельзя, а поля оставшегося упражнения откатываются,
    только если они всё ещё те, что поставило само объединение."""
    merge = await get_exercise_merge(merge_id)
    if merge is None or merge["user_id"] != user_id or merge["undone_at"] is not None:
        return UNMERGE_NOT_FOUND, None, 0
    keep = await get_exercise(merge["keep_id"])
    if keep is None:
        return UNMERGE_NOT_FOUND, None, 0
    if await _exercise_in_active_workout(user_id, keep["id"]):
        return UNMERGE_IN_ACTIVE_WORKOUT, None, 0
    payload = json.loads(merge["payload"])
    drop = payload["drop"]
    keep_id, drop_id = keep["id"], drop["id"]
    if await get_exercise(drop_id) is not None:
        return UNMERGE_NOT_FOUND, None, 0
    taken = await find_exercise_by_display_name(user_id, drop["display_name"])
    if taken is not None:
        return UNMERGE_NAME_TAKEN, None, 0
    columns = await _column_names("exercises")
    values = {k: v for k, v in drop.items() if k in columns}
    async with _write_lock:
        db = conn()
        try:
            await db.execute(
                f"INSERT INTO exercises ({', '.join(values)}) VALUES ({', '.join('?' * len(values))})",
                tuple(values.values()),
            )
            moved = 0
            if payload["sets"]:
                ids = payload["sets"]
                cur = await db.execute(
                    f"UPDATE sets SET exercise_id = ? WHERE exercise_id = ? AND id IN ({_placeholders(ids)})",
                    (drop_id, keep_id, *ids),
                )
                moved = cur.rowcount
            for row in payload["blocks_moved"]:
                await db.execute(
                    "UPDATE block_exercises SET exercise_id = ? WHERE id = ? AND exercise_id = ?",
                    (drop_id, row["id"], keep_id),
                )
            for row in payload["blocks_deleted"]:
                await db.execute(
                    "INSERT OR IGNORE INTO block_exercises (block_id, exercise_id, order_in_block) "
                    "SELECT ?, ?, ? WHERE EXISTS (SELECT 1 FROM workout_blocks WHERE id = ?)",
                    (row["block_id"], drop_id, row["order_in_block"], row["block_id"]),
                )
            for row in payload["routines_moved"]:
                await db.execute(
                    "UPDATE routine_exercises SET exercise_id = ? WHERE id = ? AND exercise_id = ?",
                    (drop_id, row["id"], keep_id),
                )
            for row in payload["routines_deleted"]:
                await db.execute(
                    "INSERT OR IGNORE INTO routine_exercises "
                    "(routine_id, exercise_id, order_index, target, progression) "
                    "SELECT ?, ?, ?, ?, ? WHERE EXISTS (SELECT 1 FROM routines WHERE id = ?)",
                    (row["routine_id"], drop_id, row["order_index"], row["target"],
                     row["progression"], row["routine_id"]),
                )
            for row in payload["keep_routines_before"]:
                await db.execute(
                    "UPDATE routine_exercises SET target = ?, progression = ? WHERE id = ?",
                    (row["target"], row["progression"], row["id"]),
                )
            for row in payload["notes_moved"]:
                await db.execute(
                    "UPDATE exercise_notes SET exercise_id = ? "
                    "WHERE workout_id = ? AND exercise_id = ? AND note = ?",
                    (drop_id, row["workout_id"], keep_id, row["note"]),
                )
            for row in payload["notes_deleted"]:
                await db.execute(
                    "INSERT OR IGNORE INTO exercise_notes (workout_id, exercise_id, note) "
                    "SELECT ?, ?, ? WHERE EXISTS (SELECT 1 FROM workouts WHERE id = ?)",
                    (row["workout_id"], drop_id, row["note"], row["workout_id"]),
                )
            before = payload["keep_before"]
            for column, old_value in before.items():
                if keep[column] != old_value and keep[column] == drop.get(column):
                    await db.execute(
                        f"UPDATE exercises SET {column} = ? WHERE id = ?", (old_value, keep_id)
                    )
            created = payload["aliases_created"]
            if created:
                await db.execute(
                    f"DELETE FROM exercise_aliases WHERE user_id = ? AND exercise_id = ? "
                    f"AND folded_name IN ({_placeholders(created)})",
                    (user_id, keep_id, *created),
                )
            repointed = payload["aliases_repointed"]
            if repointed:
                await db.execute(
                    f"UPDATE exercise_aliases SET exercise_id = ? WHERE user_id = ? AND exercise_id = ? "
                    f"AND folded_name IN ({_placeholders(repointed)})",
                    (drop_id, user_id, keep_id, *repointed),
                )
            await db.execute(
                "UPDATE exercise_merges SET undone_at = ? WHERE id = ?", (now_iso(), merge_id)
            )
            await db.commit()
        except Exception:
            await db.rollback()
            raise
    return UNMERGE_OK, drop_id, moved


async def prune_old_exercise_merges(retention_days: int) -> int:
    """Журнал объединений старше срока — вместе с файлами фото снесённых
    упражнений, которые так и остались без хозяина (их держали ради
    «Разъединить»)."""
    cutoff = (_utc_now() - dt.timedelta(days=retention_days)).isoformat()
    cur = await conn().execute(
        "SELECT id, payload FROM exercise_merges WHERE created_at < ?", (cutoff,)
    )
    old = await cur.fetchall()
    if not old:
        return 0
    orphan_photos = []
    for row in old:
        drop = json.loads(row["payload"]).get("drop") or {}
        name = drop.get("custom_photo_path")
        if name:
            cur = await conn().execute(
                "SELECT 1 FROM exercises WHERE custom_photo_path = ? LIMIT 1", (name,)
            )
            if await cur.fetchone() is None:
                orphan_photos.append(name)
    async with _write_lock:
        await conn().execute("DELETE FROM exercise_merges WHERE created_at < ?", (cutoff,))
        await conn().commit()
    for name in orphan_photos:
        exercise_photos.delete(name)
    return len(old)


# ---------- workouts ----------

async def get_active_workout(user_id: int) -> Optional[aiosqlite.Row]:
    # Explicit ordering so an account that already accumulated two active rows
    # keeps resolving to the same one instead of an arbitrary one per query.
    cur = await conn().execute(
        "SELECT * FROM workouts WHERE user_id = ? AND status = 'active' ORDER BY id LIMIT 1",
        (user_id,),
    )
    return await cur.fetchone()


async def get_backfill_workout(user_id: int) -> Optional[aiosqlite.Row]:
    """The user's open backfill workout (a past day being entered by hand), if
    any. Same shape as get_active_workout, and deliberately a separate query:
    a backfill row must never surface as "the active workout" — it has no
    timer and belongs to another day.
    """
    cur = await conn().execute(
        "SELECT * FROM workouts WHERE user_id = ? AND status = 'backfill' ORDER BY id LIMIT 1",
        (user_id,),
    )
    return await cur.fetchone()


async def _program_id_for_routine(routine_id: Optional[int]) -> Optional[int]:
    """Программа дня на момент старта тренировки — общий кусок для
    create_workout и get_or_create_active_workout, чтобы привязка к дню
    программы не расходилась в двух местах (находка 22 про program_id
    объяснена в create_workout)."""
    if routine_id is None:
        return None
    routine = await get_routine(routine_id)
    return routine["program_id"] if routine else None


async def get_or_create_active_workout(
    user_id: int, routine_id: Optional[int] = None
) -> tuple[int, bool]:
    """The user's active workout, starting one if there isn't one. Returns
    (workout_id, created).

    Check and insert happen under the same lock: aiogram processes updates
    concurrently, so a double-tapped "🏋️ Начать тренировку" had both taps see
    no active workout and create one each. The loser became a permanent ghost —
    an empty active workout that "Продолжить" might open instead of the real
    one, and that resurfaces later as a stale-workout warning.

    `routine_id` — то же, что в create_workout: привязка к дню программы,
    от которой зависит next_program_day. Учитывается только когда тренировку
    правда заводят — у уже существующей активной тренировки её не меняют,
    ровно как бот не подменяет routine_id на лету.
    """
    async with _write_lock:
        db = conn()
        cur = await db.execute(
            "SELECT id FROM workouts WHERE user_id = ? AND status = 'active' ORDER BY id LIMIT 1",
            (user_id,),
        )
        row = await cur.fetchone()
        if row is not None:
            # Брошенная пустая тренировка (открыл и ушёл, подходов ни одного)
            # подхватывается новым стартом — и раньше тащила за собой старый
            # started_at: человек начинал сегодня, а таймер, длительность в
            # итоге и значки «за длинную тренировку» считались от вчерашнего
            # открытия, и через шесть часов от него же всплывало «висит
            # тренировка». Пока подходов нет, тренировки по сути ещё не было —
            # её начало и есть этот старт. С подходами время не трогаем: это
            # «Продолжить» идущей тренировки, а не новая.
            cur = await db.execute(
                "SELECT 1 FROM sets s JOIN workout_blocks b ON b.id = s.block_id "
                "WHERE b.workout_id = ? LIMIT 1",
                (row["id"],),
            )
            if await cur.fetchone() is None:
                await db.execute(
                    "UPDATE workouts SET started_at = ? WHERE id = ?", (now_iso(), row["id"])
                )
                await db.commit()
            return row["id"], False
        program_id = await _program_id_for_routine(routine_id)
        cur = await db.execute(
            "INSERT INTO workouts (user_id, started_at, status, routine_id, program_id) "
            "VALUES (?, ?, 'active', ?, ?)",
            (user_id, now_iso(), routine_id, program_id),
        )
        await _emit_workout_started(user_id, "active", routine_id)
        await db.commit()
        return cur.lastrowid, True


async def get_or_create_workout_by_client_id(
    user_id: int,
    client_id: str,
    started_at: Optional[str] = None,
    routine_id: Optional[int] = None,
) -> tuple[int, bool, bool]:
    """Тренировка, заведённая на телефоне офлайн, — идемпотентно по `client_id`.
    Возвращает (workout_id, created, adopted).

    Порядок под одним `_write_lock` (тот же довод, что у
    get_or_create_active_workout: проверка и вставка не должны разъезжаться):

    1. Тренировка с этим client_id у этого пользователя уже есть — любого
       статуса, в том числе уже законченная, — отдаём её: это повтор после
       потерянного ответа. `adopted` — как было записано при первом ответе.
    2. Идёт другая активная тренировка (начата в боте или на другом устройстве):
       вторую активную не заводим — инвариант «одна активная на человека»
       держится на этом. Если у неё нет своей метки, ставим ей эту, чтобы
       повторы дальше находились по п. 1; `started_at` у неё не трогаем.
       Подходы офлайн-тренировки клиент пишет в возвращённый id. `adopted=True`:
       это чужая для телефона тренировка — подходы к ней добавить можно, а
       закончить её за человека (finish с телефона) нельзя.
    3. Иначе заводим новую с `started_at` с телефона (или «сейчас»).
    """
    async with _write_lock:
        db = conn()
        cur = await db.execute(
            "SELECT id, client_adopted FROM workouts WHERE user_id = ? AND client_id = ?",
            (user_id, client_id),
        )
        row = await cur.fetchone()
        if row is not None:
            return row["id"], False, bool(row["client_adopted"])
        cur = await db.execute(
            "SELECT w.id FROM adopted_client_ids a JOIN workouts w ON w.id = a.workout_id "
            "WHERE a.user_id = ? AND a.client_id = ?",
            (user_id, client_id),
        )
        row = await cur.fetchone()
        if row is not None:
            return row["id"], False, True
        cur = await db.execute(
            "SELECT id, client_id FROM workouts WHERE user_id = ? AND status = 'active' "
            "ORDER BY id LIMIT 1",
            (user_id,),
        )
        row = await cur.fetchone()
        if row is not None:
            if row["client_id"] is None:
                await db.execute(
                    "UPDATE workouts SET client_id = ?, client_adopted = 1 WHERE id = ?",
                    (client_id, row["id"]),
                )
            else:
                # Метка занята другим устройством — свою запоминаем отдельно.
                await db.execute(
                    "INSERT OR IGNORE INTO adopted_client_ids (user_id, client_id, workout_id) "
                    "VALUES (?, ?, ?)",
                    (user_id, client_id, row["id"]),
                )
            await db.commit()
            return row["id"], False, True
        program_id = await _program_id_for_routine(routine_id)
        cur = await db.execute(
            "INSERT INTO workouts (user_id, started_at, status, routine_id, program_id, client_id) "
            "VALUES (?, ?, 'active', ?, ?, ?)",
            (user_id, started_at or now_iso(), routine_id, program_id, client_id),
        )
        await _emit_workout_started(user_id, "active", routine_id)
        await db.commit()
        return cur.lastrowid, True, False


async def replayed_set_ids(user_id: int, workout_id: int, idempotency_key: str) -> list[int]:
    """Подходы, уже записанные под этим ключом попытки В ЭТОЙ тренировке (по
    порядку). Пусто — под ключом ничего нет или он от другой тренировки.

    Нужно повтору из очереди приложения, который пришёл, когда тренировку уже
    закончили: подход был записан до этого, и честный ответ — «записан», а не
    409 «тренировка закончена», по которому приложение сочло бы его потерянным."""
    cur = await conn().execute(
        "SELECT a.set_id FROM set_write_attempts a "
        "JOIN sets s ON s.id = a.set_id "
        "JOIN workout_blocks b ON b.id = s.block_id "
        "WHERE a.user_id = ? AND a.idempotency_key = ? AND b.workout_id = ? "
        "ORDER BY a.position",
        (user_id, idempotency_key, workout_id),
    )
    return [r["set_id"] for r in await cur.fetchall()]


async def get_or_create_backfill_workout(user_id: int, started_at: str) -> tuple[int, bool]:
    """The user's open backfill workout, starting one if there isn't one.
    Returns (workout_id, created).

    Same incident as get_or_create_active_workout, just for the other status:
    check and insert must happen under the same lock. api_v1.start_backfill_
    workout used to look up get_backfill_workout, then call create_workout in
    a separate step — two concurrent requests (bot + app, or a double tap)
    both saw "no backfill workout" and each inserted one. There's no UNIQUE
    constraint stopping that, and get_backfill_workout's `ORDER BY id LIMIT 1`
    means the loser's row becomes a permanent ghost, invisible forever to
    every caller that asks for "the" backfill workout.
    """
    async with _write_lock:
        db = conn()
        cur = await db.execute(
            "SELECT id FROM workouts WHERE user_id = ? AND status = 'backfill' ORDER BY id LIMIT 1",
            (user_id,),
        )
        row = await cur.fetchone()
        if row is not None:
            return row["id"], False
        cur = await db.execute(
            "INSERT INTO workouts (user_id, started_at, status) VALUES (?, ?, 'backfill')",
            (user_id, started_at),
        )
        await _emit_workout_started(user_id, "backfill", None)
        await db.commit()
        return cur.lastrowid, True


async def create_workout(
    user_id: int,
    started_at: Optional[str] = None,
    status: str = "active",
    routine_id: Optional[int] = None,
) -> int:
    """`routine_id` — программа, с которой стартовали (см. list_recent_programs);
    у обычной тренировки «с нуля» его нет.

    `program_id` дублируется с routine_id.program_id на момент старта — не
    просто денормализация: если день потом удалят (delete_routine сносит саму
    строку routines), routine_id повиснет без пары, а program_id останется и
    даст программе честно посчитать «N тренировок по ней» даже по дням,
    которых больше нет (находка 22)."""
    program_id = await _program_id_for_routine(routine_id)
    async with _write_lock:
        cur = await conn().execute(
            "INSERT INTO workouts (user_id, started_at, status, routine_id, program_id) "
            "VALUES (?, ?, ?, ?, ?)",
            (user_id, started_at or now_iso(), status, routine_id, program_id),
        )
        if status in ("active", "backfill"):
            await _emit_workout_started(user_id, status, routine_id)
        await conn().commit()
        return cur.lastrowid


async def create_finished_workout(
    user_id: int, started_at: str, finished_at: str, source: str = "manual", note: Optional[str] = None,
    *, title: Optional[str] = None, import_batch_id: Optional[str] = None,
) -> int:
    """Insert a workout that's already finished — used for backfill/import (no live FSM).

    `title` — название сессии из чужого приложения, `import_batch_id` — какой
    импорт её завёл (см. import_batches)."""
    async with _write_lock:
        cur = await conn().execute(
            "INSERT INTO workouts (user_id, started_at, finished_at, status, source, note, "
            "title, import_batch_id) VALUES (?, ?, ?, 'finished', ?, ?, ?, ?)",
            (user_id, started_at, finished_at, source, note, title, import_batch_id),
        )
        await conn().commit()
        return cur.lastrowid


async def set_workout_routine(workout_id: int, routine_id: int) -> None:
    """Привязать уже записанную тренировку к дню программы (routine_id и
    program_id дня) — задним числом, как если бы её начали с этого дня. Нужна
    заполнению демо-аккаунта каталогов (catalog_demo.py): иначе
    get_program_adherence видел бы программу, по которой не тренировались."""
    async with _write_lock:
        await conn().execute(
            "UPDATE workouts SET routine_id = ?, "
            "program_id = (SELECT program_id FROM routines WHERE id = ?) WHERE id = ?",
            (routine_id, routine_id, workout_id),
        )
        await conn().commit()


async def update_workout_date(workout_id: int, started_at: str, finished_at: Optional[str]) -> None:
    async with _write_lock:
        await conn().execute(
            "UPDATE workouts SET started_at = ?, finished_at = ? WHERE id = ?",
            (started_at, finished_at, workout_id),
        )
        await conn().commit()


async def shift_workout_set_timestamps(workout_id: int, seconds: float) -> None:
    """Сдвинуть метки времени подходов тренировки на столько же, на сколько
    сдвинули её саму.

    Длительность на карточке считается по разбегу меток подходов, а не по
    started/finished (находка 25: правка через пару часов после тренировки
    читалась как двухчасовая сессия). Из-за этого перенос тренировки на другой
    день молча стирал длительность: метки оставались на старом дне, фильтр
    «не позже finished_at» отсекал их все разом, и разбег становился пустым.
    Сдвигаем вместе — тогда и сессия остаётся целой, и защита из находки 25
    работает: подход, дописанный после завершения, сдвигается ровно так же и
    по-прежнему остаётся за границей.
    """
    if not seconds:
        return
    async with _write_lock:
        await conn().execute(
            "UPDATE sets SET created_at = datetime(created_at, ?) WHERE block_id IN ("
            "  SELECT id FROM workout_blocks WHERE workout_id = ?)",
            (f"{seconds:+.0f} seconds", workout_id),
        )
        await conn().commit()


async def set_set_timestamps(stamps: list[tuple[int, str]]) -> None:
    """Проставить подходам заданные метки времени (set_id, created_at) одной
    транзакцией.

    Нужна заполнению демо-аккаунта для App Review (review_demo.py): add_set
    ставит метку «сейчас», а тренировка лежит в прошлом — без правки все
    подходы оказались бы позже finished_at, и длительность на карточке
    (считается по разбегу меток подходов, см. shift_workout_set_timestamps)
    вышла бы пустой. Сдвиг целой тренировки тут не подходит: подходы,
    записанные подряд за миллисекунды, так и остались бы одной точкой.
    """
    if not stamps:
        return
    async with _write_lock:
        await conn().executemany(
            "UPDATE sets SET created_at = ? WHERE id = ?",
            [(created_at, set_id) for set_id, created_at in stamps],
        )
        await conn().commit()


async def get_workout(workout_id: int) -> Optional[aiosqlite.Row]:
    cur = await conn().execute("SELECT * FROM workouts WHERE id = ?", (workout_id,))
    return await cur.fetchone()


async def update_workout_note(workout_id: int, note: Optional[str]) -> None:
    """Attach/replace a finished workout's note — used by the "📝 Заметка" button
    on the completion card, after the workout has already been saved."""
    async with _write_lock:
        await conn().execute(
            "UPDATE workouts SET note = ? WHERE id = ?", (note or None, workout_id)
        )
        await conn().commit()


def backdated_finished_at(workout) -> str:
    """Время окончания для «Завершить задним числом» у зависшей тренировки —
    одно правило на бота (handlers.workout.stale_finish_workout) и на
    POST /v1/workouts/{id}/finish с `backdated`, чтобы они не разъехались.

    Конец ставится на начало: когда человек на самом деле ушёл из зала, мы не
    знаем, а «сейчас» растянуло бы вчерашнюю тренировку на сутки — и в
    истории, и в значках за длительность. Длительность такой тренировки
    поэтому не считается вовсе (оба вызывающих передают `None` в оценку
    значков)."""
    return workout["started_at"]


async def finish_workout(
    workout_id: int, note: Optional[str] = None, finished_at: Optional[str] = None, *, auto: bool = False
) -> bool:
    """Mark an active workout finished. Returns False if it wasn't active any
    more — i.e. somebody else just finished it.

    The status check lives in the UPDATE so it can't be raced: the caller's own
    "is it still active?" guard is several awaits away from getting here, which
    is enough of a window for a double-tapped "🏁 Завершить" to produce two
    finish cards for one workout.

    `auto` — закрыл сервер, а не человек (workout_autoclose): события
    `workout_finished` и вехи получают `by=auto`, чтобы воронка отделяла
    брошенные пробные тренировки от закрытых руками.
    """
    finished_at = finished_at or now_iso()
    async with _write_lock:
        before = await (
            await conn().execute("SELECT * FROM workouts WHERE id = ?", (workout_id,))
        ).fetchone()
        cur = await conn().execute(
            "UPDATE workouts SET status = 'finished', finished_at = ?, note = ?, finished_by = ? "
            "WHERE id = ? AND status != 'finished'",
            (finished_at, note, "auto" if auto else None, workout_id),
        )
        done = cur.rowcount > 0
        if done and before is not None:
            await _emit_workout_finished(before, finished_at, auto=auto)
        await conn().commit()
        return done


async def set_workout_auto_achievements(workout_id: int, codes: list[str]) -> None:
    """Значки, которые открыло автозакрытие тренировки (`workouts.auto_achievements`)."""
    async with _write_lock:
        await conn().execute(
            "UPDATE workouts SET auto_achievements = ? WHERE id = ?",
            (json.dumps(list(codes)), workout_id),
        )
        await conn().commit()


async def list_idle_active_workouts(idle_since: str) -> list[aiosqlite.Row]:
    """Идущие тренировки с подходами, где последний подход записан раньше
    `idle_since` (UTC ISO): id, user_id, started_at, sets, last_set_at.
    Для workout_autoclose — забытые в приложении тренировки."""
    cur = await conn().execute(
        "SELECT w.id, w.user_id, w.started_at, COUNT(s.id) AS sets, MAX(s.created_at) AS last_set_at "
        "FROM workouts w JOIN workout_blocks b ON b.workout_id = w.id JOIN sets s ON s.block_id = b.id "
        "WHERE w.status = 'active' GROUP BY w.id HAVING MAX(s.created_at) < ? ORDER BY w.id",
        (idle_since,),
    )
    return await cur.fetchall()


async def workout_exercise_names(workout_id: int) -> list[str]:
    """Показанные имена упражнений тренировки, у которых есть подходы, — в
    порядке первого подхода. Для текста напоминания «Закрыть тренировку?»
    (workout_autoclose): имя — как его видит атлет, на его языке."""
    cur = await conn().execute(
        "SELECT e.display_name FROM sets s JOIN workout_blocks b ON b.id = s.block_id "
        "JOIN exercises e ON e.id = s.exercise_id WHERE b.workout_id = ? "
        "GROUP BY s.exercise_id ORDER BY MIN(s.id)",
        (workout_id,),
    )
    return [r[0] for r in await cur.fetchall()]


async def claim_workout_finish_reminder(workout_id: int) -> bool:
    """Отметить, что напоминание о забытой тренировке ушло. False — уже было."""
    async with _write_lock:
        cur = await conn().execute(
            "INSERT OR IGNORE INTO workout_finish_reminders (workout_id, sent_at) VALUES (?, ?)",
            (workout_id, now_iso()),
        )
        await conn().commit()
        return cur.rowcount > 0


async def set_workout_ai_comment(workout_id: int, comment: Optional[str]) -> None:
    async with _write_lock:
        await conn().execute(
            "UPDATE workouts SET ai_comment = ? WHERE id = ?", (comment, workout_id)
        )
        await conn().commit()


async def clear_workout_ai_comments(text: str) -> int:
    """Снять сохранённый комментарий тренера, равный `text`, у всех тренировок
    (разовая правка data_fixes). Возвращает, сколько снято."""
    async with _write_lock:
        cur = await conn().execute(
            "UPDATE workouts SET ai_comment = NULL WHERE ai_comment = ?", (text,)
        )
        await conn().commit()
        return cur.rowcount


async def _delete_set_write_attempts(db: aiosqlite.Connection, where_sql: str, params: tuple) -> None:
    """Снести строки `set_write_attempts`, ссылающиеся на подходы, которые
    сейчас будут удалены — ОБЯЗАТЕЛЬНО до `DELETE FROM sets`, в той же
    транзакции.

    `set_write_attempts.set_id` — FK на `sets(id)` без `ON DELETE CASCADE`
    (см. CREATE TABLE выше), а `PRAGMA foreign_keys=ON` включён на соединении.
    Значит, `DELETE FROM sets` для подхода, у которого есть idempotency-запись
    (то есть подход пришёл от приложения через HTTP с `idempotency_key` —
    `append_set` ниже), падает `sqlite3.IntegrityError: FOREIGN KEY constraint
    failed`, если строку `set_write_attempts` не убрать первой.

    Этот же constraint ловил живой краш сразу в нескольких местах, которые
    удаляют `sets` напрямую (discard_workout, delete_set,
    delete_last_set_in_block, delete_last_set_for_exercise_in_block,
    delete_block_and_sets) — каждое по одному и тому же сценарию «подход
    записан приложением, потом удалён», поэтому чистка вынесена сюда одним
    хелпером: новое место, удаляющее `sets`, не должно снова изобретать этот
    же список и снова наступать на этот же баг. `where_sql` — условие на
    таблицу `sets`, под которое подставляется `SELECT id FROM sets WHERE
    <where_sql>`, так что вызывающая сторона просто описывает условием, какие
    подходы удаляет.
    """
    await db.execute(
        f"DELETE FROM set_write_attempts WHERE set_id IN (SELECT id FROM sets WHERE {where_sql})",
        params,
    )


# Что снимает discard_workout, в порядке вставки при возврате (родитель раньше
# ребёнка — `PRAGMA foreign_keys=ON`). `set_write_attempts` сюда нарочно не
# входит: это ключи идемпотентности попыток записи по HTTP, а не данные
# тренировки, и возвращать их незачем.
_WORKOUT_SNAPSHOT_TABLES = ("workouts", "workout_blocks", "block_exercises", "sets", "exercise_notes")


async def snapshot_workout(workout_id: int) -> Optional[dict[str, list[dict[str, Any]]]]:
    """Всё, что снесёт discard_workout, — строками как есть, с их id.

    Нужно для «↩️ Вернуть» после удаления из истории (handlers/history.py):
    снимок кладётся в FSM, и restore_workout вставляет те же строки обратно.
    Просто словари, чтобы пережить JSON-хранилище FSM (fsm_storage.py).
    None — тренировки уже нет.
    """
    db = conn()
    cur = await db.execute("SELECT 1 FROM workouts WHERE id = ?", (workout_id,))
    if await cur.fetchone() is None:
        return None
    block_ids_sql = "SELECT id FROM workout_blocks WHERE workout_id = ?"
    queries = {
        "workouts": "SELECT * FROM workouts WHERE id = ?",
        "workout_blocks": "SELECT * FROM workout_blocks WHERE workout_id = ?",
        "block_exercises": f"SELECT * FROM block_exercises WHERE block_id IN ({block_ids_sql})",
        "sets": f"SELECT * FROM sets WHERE block_id IN ({block_ids_sql})",
        "exercise_notes": "SELECT * FROM exercise_notes WHERE workout_id = ?",
    }
    snapshot: dict[str, list[dict[str, Any]]] = {}
    for table in _WORKOUT_SNAPSHOT_TABLES:
        cur = await db.execute(queries[table], (workout_id,))
        snapshot[table] = [dict(row) for row in await cur.fetchall()]
    return snapshot


async def restore_workout(snapshot: dict[str, list[dict[str, Any]]]) -> bool:
    """Вставить обратно то, что снял snapshot_workout, с теми же id.

    Те же id безопасны: у всех таблиц снимка с id стоит `AUTOINCREMENT`, и
    SQLite не выдаёт удалённый id повторно, — так что за время между удалением
    и «Вернуть» его никто не занял, а всё, что ссылается на тренировку по id
    без внешнего ключа (карточки, логи), снова на неё и указывает.

    False — вернуть нельзя: тренировка с этим id уже есть (второй тап по
    «Вернуть») или упражнения из неё за это время не стало (объединили,
    удалили) — внешний ключ валит вставку, и откат транзакции не оставляет
    тренировку выпотрошенной наполовину.
    """
    workouts = snapshot.get("workouts") or []
    if len(workouts) != 1:
        return False
    async with _write_lock:
        db = conn()
        cur = await db.execute("SELECT 1 FROM workouts WHERE id = ?", (workouts[0]["id"],))
        if await cur.fetchone() is not None:
            return False
        try:
            for table in _WORKOUT_SNAPSHOT_TABLES:
                for row in snapshot.get(table) or []:
                    # Имена колонок — из самой базы (SELECT * снимка), не из ввода.
                    columns = ", ".join(f'"{c}"' for c in row)
                    marks = ", ".join("?" for _ in row)
                    await db.execute(
                        f"INSERT INTO {table} ({columns}) VALUES ({marks})", tuple(row.values())
                    )
            await db.commit()
        except sqlite3.IntegrityError:
            await db.rollback()
            return False
        except Exception:
            await db.rollback()
            raise
    return True


async def discard_workout(workout_id: int) -> None:
    """Снести тренировку целиком — вместе со всем, что на неё ссылается.

    Порядок обязателен: `exercise_notes` держит FK на `workouts`, и без их
    удаления финальный DELETE падает по констрейнту уже после того, как
    подходы и блоки стёрты. `set_write_attempts` держит FK на `sets` —
    появилась она позже (идемпотентность записи подхода по HTTP), и без её
    чистки ПЕРЕД удалением подходов падает уже самый первый DELETE, стоило
    хоть одному подходу этой тренировки прийти от приложения (чистка —
    `_delete_set_write_attempts`, общий хелпер, см. его докстроку). Отсюда же
    и rollback: частичное удаление, оставленное в открытой транзакции,
    закоммитит первый же следующий (чужой) commit на этом соединении — и
    тренировка останется в базе выпотрошенной, без подходов, но со статусом.

    Порядок удаления проверен regression-тестом
    (tests/test_discard_workout_idempotency_fk.py), который воспроизводит
    именно этот constraint на реальных данных с idempotency-записью подхода.
    """
    async with _write_lock:
        db = conn()
        try:
            await _delete_set_write_attempts(
                db,
                "block_id IN (SELECT id FROM workout_blocks WHERE workout_id = ?)",
                (workout_id,),
            )
            await db.execute(
                "DELETE FROM sets WHERE block_id IN "
                "(SELECT id FROM workout_blocks WHERE workout_id = ?)",
                (workout_id,),
            )
            await db.execute(
                "DELETE FROM block_exercises WHERE block_id IN "
                "(SELECT id FROM workout_blocks WHERE workout_id = ?)",
                (workout_id,),
            )
            await db.execute("DELETE FROM workout_blocks WHERE workout_id = ?", (workout_id,))
            await db.execute("DELETE FROM exercise_notes WHERE workout_id = ?", (workout_id,))
            # Комментарии тренера к этой тренировке — без неё им не к чему висеть.
            await db.execute("DELETE FROM coach_comments WHERE workout_id = ?", (workout_id,))
            await db.execute("DELETE FROM workouts WHERE id = ?", (workout_id,))
            await db.commit()
        except Exception:
            await db.rollback()
            raise


async def list_workouts(
    user_id: int, limit: int = 10, offset: int = 0, status: str = "finished"
) -> list[aiosqlite.Row]:
    cur = await conn().execute(
        "SELECT * FROM workouts WHERE user_id = ? AND status = ? "
        "ORDER BY started_at DESC, id DESC LIMIT ? OFFSET ?",
        (user_id, status, limit, offset),
    )
    return await cur.fetchall()


async def list_workout_contents(workout_ids: list[int]) -> dict[int, tuple[list[str], int]]:
    """{workout_id: ([exercise names in block order], total set count)} for a page
    of workouts, in two queries rather than a couple per workout.

    Feeds the history list, where the exercise names go in the message body —
    they're far too long for button labels.
    """
    if not workout_ids:
        return {}
    placeholders = ",".join("?" * len(workout_ids))

    cur = await conn().execute(
        "SELECT wb.workout_id, be.exercise_id, e.display_name "
        "FROM workout_blocks wb "
        "JOIN block_exercises be ON be.block_id = wb.id "
        "JOIN exercises e ON e.id = be.exercise_id "
        f"WHERE wb.workout_id IN ({placeholders}) "
        "ORDER BY wb.workout_id, wb.order_index, be.order_in_block",
        workout_ids,
    )
    names: dict[int, list[str]] = {}
    seen: dict[int, set[int]] = {}
    for r in await cur.fetchall():
        wid = r["workout_id"]
        if r["exercise_id"] in seen.setdefault(wid, set()):
            continue
        seen[wid].add(r["exercise_id"])
        names.setdefault(wid, []).append(r["display_name"])

    cur = await conn().execute(
        "SELECT wb.workout_id, COUNT(*) AS n FROM sets s "
        "JOIN workout_blocks wb ON wb.id = s.block_id "
        f"WHERE wb.workout_id IN ({placeholders}) GROUP BY wb.workout_id",
        workout_ids,
    )
    counts = {r["workout_id"]: r["n"] for r in await cur.fetchall()}

    return {wid: (names.get(wid, []), counts.get(wid, 0)) for wid in workout_ids}


async def list_sets_for_workouts(workout_ids: list[int]) -> list[aiosqlite.Row]:
    """Подходы пачки тренировок одним запросом — для AI-сводки тренера
    (coach_service._client_brief): workout_id, exercise_id, display_name, вес,
    повторы, RPE; внутри тренировки — порядком блоков и подходов."""
    if not workout_ids:
        return []
    placeholders = ",".join("?" * len(workout_ids))
    cur = await conn().execute(
        "SELECT wb.workout_id, s.id, s.exercise_id, e.display_name, s.weight, s.reps, s.rpe "
        "FROM sets s JOIN workout_blocks wb ON wb.id = s.block_id "
        "JOIN exercises e ON e.id = s.exercise_id "
        f"WHERE wb.workout_id IN ({placeholders}) "
        "ORDER BY wb.workout_id, wb.order_index, s.round_index, s.order_in_round, s.id",
        workout_ids,
    )
    return await cur.fetchall()


async def search_workouts_by_exercise(
    user_id: int, query: str, limit: int = 20, offset: int = 0
) -> list[aiosqlite.Row]:
    """Finished workouts containing an exercise whose name matches `query`,
    most recent first — the "в какой тренировке был жим" lookup, which the
    date-only history list can't answer.

    offset — вторая и следующие страницы: без неё старые тренировки частого
    упражнения физически недостижимы после первых 20 совпадений.
    """
    match, match_params = _stem_filter_any(_EXERCISE_NAME_COLS, query)
    # Имя сверяем по упражнениям человека (их десятки), а не по каждой строке
    # тренировки (их тысячи): py_has_stem — Python-функция, и на строках
    # JOIN-а поиск по истории шёл втрое дольше.
    cur = await conn().execute(
        "SELECT DISTINCT w.* FROM workouts w "
        "JOIN workout_blocks b ON b.workout_id = w.id "
        "JOIN block_exercises be ON be.block_id = b.id "
        "WHERE w.user_id = ? AND w.status = 'finished' "
        f"  AND be.exercise_id IN (SELECT e.id FROM exercises e WHERE e.user_id = ? AND {match}) "
        "ORDER BY w.started_at DESC, w.id DESC LIMIT ? OFFSET ?",
        (user_id, user_id, *match_params, limit, offset),
    )
    return await cur.fetchall()


async def count_workouts_by_exercise(user_id: int, query: str) -> int:
    """Total finished workouts matching `query`, ignoring the LIMIT in
    `search_workouts_by_exercise` — the history search header needs the real
    total ("N нашлось"), not "сколько влезло под LIMIT 20".
    """
    match, match_params = _stem_filter_any(_EXERCISE_NAME_COLS, query)
    cur = await conn().execute(
        "SELECT COUNT(DISTINCT w.id) FROM workouts w "
        "JOIN workout_blocks b ON b.workout_id = w.id "
        "JOIN block_exercises be ON be.block_id = b.id "
        "WHERE w.user_id = ? AND w.status = 'finished' "
        f"  AND be.exercise_id IN (SELECT e.id FROM exercises e WHERE e.user_id = ? AND {match})",
        (user_id, user_id, *match_params),
    )
    (count,) = await cur.fetchone()
    return count


# Тренировка перенесена импортом (Hevy, Strong, CSV, заметки), а не записана
# в боте или приложении. Одно условие на все места, где «опыт с нашим
# продуктом» считается без чужой истории: подсказки новичку, пуши о паузе.
IMPORTED_WORKOUT_SQL = "(import_batch_id IS NOT NULL OR source = 'import')"

# Кардио-подход (exercises.measure = 'cardio'): время и дистанция, вес и
# повторы 0. В тоннаж, число подходов силовой статистики, e1RM, рекорды,
# место в зале, недельный объём по группам и прогрессию он не идёт — читатели
# этих сводок ставят `AND {STRENGTH_SET_SQL}` (с алиасом `s.` у sets).
CARDIO_SET_SQL = "s.duration_sec IS NOT NULL"
STRENGTH_SET_SQL = "s.duration_sec IS NULL"


async def workout_cardio_totals(workout_id: int) -> tuple[int, Optional[float]]:
    """(секунды кардио, метры или None) за тренировку — строка «🏃 Кардио» под
    карточкой и `cardio_sec`/`cardio_distance_m` в /v1."""
    cur = await conn().execute(
        "SELECT COALESCE(SUM(s.duration_sec), 0) AS sec, SUM(s.distance_m) AS dist FROM sets s "
        f"JOIN workout_blocks b ON b.id = s.block_id WHERE b.workout_id = ? AND {CARDIO_SET_SQL}",
        (workout_id,),
    )
    row = await cur.fetchone()
    return int(row["sec"] or 0), (round(row["dist"], 1) if row["dist"] else None)


def is_cardio_set(row) -> bool:
    """Кардио ли подход — для уже прочитанной строки sets."""
    try:
        return row["duration_sec"] is not None
    except (KeyError, IndexError):
        return False


def is_imported_workout(row) -> bool:
    """То же, что IMPORTED_WORKOUT_SQL, для уже прочитанной строки."""
    keys = row.keys()
    batch = row["import_batch_id"] if "import_batch_id" in keys else None
    source = row["source"] if "source" in keys else None
    return batch is not None or source == "import"


async def training_cadence(user_id: int, *, weeks: int = 8) -> tuple[Optional[str], int]:
    """Для прогноза «ты через N месяцев» (future_you.py): начало первой
    законченной тренировки и сколько законченных за последние `weeks` недель.
    Перенесённая импортом история считается: стаж — это данные, а не опыт с
    нашим вводом (как у прогресса и звания)."""
    since = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(weeks=weeks)).strftime("%Y-%m-%d %H:%M:%S")
    cur = await conn().execute(
        "SELECT MIN(started_at), SUM(CASE WHEN started_at >= ? THEN 1 ELSE 0 END) "
        "FROM workouts WHERE user_id = ? AND status = 'finished'",
        (since, user_id),
    )
    first, recent = await cur.fetchone()
    return first, int(recent or 0)


async def count_workouts(user_id: int, status: str = "finished", *, in_app_only: bool = False) -> int:
    """`in_app_only` — без перенесённых импортом: атлет, который принёс сорок
    тренировок из Hevy, нашим вводом ещё не пользовался, и подсказки новичку
    ему нужны так же (владелец)."""
    imported = f" AND NOT {IMPORTED_WORKOUT_SQL}" if in_app_only else ""
    cur = await conn().execute(
        f"SELECT COUNT(*) FROM workouts WHERE user_id = ? AND status = ?{imported}", (user_id, status)
    )
    (count,) = await cur.fetchone()
    return count


# Одноразовая подсказка про голосовой ввод (см. handlers.workout._maybe_show_
# voice_hint) показывается ровно на этом суммарном числе подходов, набранных
# текстом за всю жизнь пользователя.
VOICE_HINT_THRESHOLD = 3


async def register_manual_sets_and_check_hint(user_id: int, count: int) -> bool:
    """Прибавляет `count` к счётчику подходов, набранных текстом, и говорит,
    настал ли момент показать подсказку про голос: счётчик только что дошёл до
    VOICE_HINT_THRESHOLD (или перепрыгнул его — строка сразу с несколькими
    подходами тоже считается), а подсказка ещё ни разу не показывалась.

    Отмечает подсказку показанной тем же UPDATE — без отдельного awaited шага
    между чтением и записью, два подхода подряд не смогут оба увидеть счётчик
    «ещё не дошёл» и оба решить, что сейчас самое время.
    """
    async with _write_lock:
        cur = await conn().execute(
            "SELECT manual_sets_typed, voice_hint_shown FROM users WHERE telegram_id = ?",
            (user_id,),
        )
        row = await cur.fetchone()
        if row is None:
            return False
        before, already_shown = row["manual_sets_typed"], row["voice_hint_shown"]
        after = before + count
        should_show = not already_shown and before < VOICE_HINT_THRESHOLD <= after
        await conn().execute(
            "UPDATE users SET manual_sets_typed = ?, voice_hint_shown = ? WHERE telegram_id = ?",
            (after, 1 if should_show else already_shown, user_id),
        )
        await conn().commit()
        return should_show


async def mark_voice_hint_shown(user_id: int) -> None:
    """Человек уже нашёл голосовой ввод сам (см. handlers.workout._finalize_
    voice_sets) — подсказывать про него больше незачем."""
    async with _write_lock:
        await conn().execute(
            "UPDATE users SET voice_hint_shown = 1 WHERE telegram_id = ?", (user_id,)
        )
        await conn().commit()


async def mark_tz_set_by_user(user_id: int) -> None:
    """Человек сам выбрал пояс в настройках (см. handlers.settings.
    settings_timezone_set) — подсказка под пушем «пуш пришёл не вовремя?»
    (engagement._deliver) ему больше не нужна."""
    async with _write_lock:
        await conn().execute(
            "UPDATE users SET tz_set_by_user = 1 WHERE telegram_id = ?", (user_id,)
        )
        await conn().commit()


async def clear_tz_set_by_user(user_id: int) -> None:
    """Человек вернул режим «Как на телефоне» (приложение, PATCH /v1/settings
    с `tz_follow_device: true`) — пояс снова не считается выбранным руками, и
    пояс телефона (device_tz_offset_minutes) опять его поправляет. Обратное к
    mark_tz_set_by_user; ручной выбор (пикер в боте или в приложении) снова
    поднимет флаг."""
    async with _write_lock:
        await conn().execute(
            "UPDATE users SET tz_set_by_user = 0 WHERE telegram_id = ?", (user_id,)
        )
        await conn().commit()


async def mark_tz_push_hint_shown(user_id: int) -> None:
    """Подсказку про пояс под пушем уже показывали этому человеку — один раз,
    под первым пушем, который он получил (см. engagement._deliver)."""
    async with _write_lock:
        await conn().execute(
            "UPDATE users SET tz_push_hint_shown = 1 WHERE telegram_id = ?", (user_id,)
        )
        await conn().commit()


async def claim_ai_actions_hint(user_id: int) -> bool:
    """True ровно один раз за жизнь аккаунта — пора показать подсказку «могу и
    сам записать» под первым ответом AI-тренера (см. handlers.ai_trainer.
    ACTIONS_HINT_TEXT). Проверка и отметка одним UPDATE под общим замком — тот
    же приём, что у register_manual_sets_and_check_hint: два ответа, пришедших
    подряд, не смогут оба решить, что подсказку ещё не показывали."""
    async with _write_lock:
        cur = await conn().execute(
            "UPDATE users SET ai_actions_hint_shown = 1 "
            "WHERE telegram_id = ? AND ai_actions_hint_shown = 0",
            (user_id,),
        )
        await conn().commit()
        return cur.rowcount > 0


async def has_manual_set(user_id: int) -> bool:
    """Дешёвая проверка «записал ли человек хоть один подход сам» — гасит
    подсказку про формат «100 8» на экране открытого упражнения.

    Раньше это было has_any_set — «есть ли вообще хоть один подход», любым
    источником. Мигрант из Hevy проваливает эту проверку в первую же секунду:
    импорт наполняет базу сотнями подходов с source='import', ни один из
    которых человек не набирал сам, а подсказка ему нужнее всего.

    Считать это отдельным счётчиком (как users.manual_sets_typed у голосовой
    подсказки) было бы дороже и у́же: тот счётчик растёт только на текстовом
    вводе, а ряд быстрых кнопок повторов (live:reps:N, «=») его не трогает —
    держит подсказку показанной человеку, который явно уже умеет вводить
    подходы. Фильтр по w.source (тот же признак, что различает импорт и живую
    тренировку у _duplicate_dates) — тот же по цене SELECT, но верный для
    любого ручного способа: текст, голос, кнопка повтора — всё это подходы в
    обычной (не импортированной) тренировке. LIMIT 1 — считать все подходы
    незачем, хватает факта.
    """
    cur = await conn().execute(
        "SELECT 1 FROM sets s "
        "JOIN workout_blocks b ON b.id = s.block_id "
        "JOIN workouts w ON w.id = b.workout_id "
        "WHERE w.user_id = ? AND w.source != 'import' LIMIT 1",
        (user_id,),
    )
    return await cur.fetchone() is not None


async def list_finished_workout_dates(
    user_id: int, *, tz_offset: Optional[int] = None, exclude_workout_ids: Iterable[int] = ()
) -> list[str]:
    """Calendar date (YYYY-MM-DD) of each finished workout, ascending — for the dashboard.

    One row per workout (same-day workouts appear twice), so counts reflect
    workout volume rather than distinct active days.

    День — местный для пользователя (см. «сутки по часам пользователя» выше):
    эти даты сравниваются с timeutil.user_today, и UTC-день ломал ровно те
    экраны, ради которых функция и существует — сводку, звание, стрик.
    """
    day = _local_day("started_at", await _tz_offset_of(user_id, tz_offset))
    without, without_params = _without_workouts(exclude_workout_ids, "id")
    cur = await conn().execute(
        f"SELECT {day} AS d FROM workouts "
        f"WHERE user_id = ? AND status = 'finished'{without} ORDER BY d",
        (user_id, *without_params),
    )
    return [r["d"] for r in await cur.fetchall()]


async def list_finished_workouts_by_day_in_month(
    user_id: int, year: int, month: int, *, tz_offset: Optional[int] = None
) -> dict[str, list[int]]:
    """Calendar date (YYYY-MM-DD) → finished workout ids that day, for one month —
    marks the history calendar (keyboards.calendar_keyboard): which cells are
    tappable, and whether a day needs the multi-workout list instead of opening
    straight to a card. Same local-day rule as list_finished_workout_dates.
    """
    day = _local_day("started_at", await _tz_offset_of(user_id, tz_offset))
    start = dt.date(year, month, 1)
    next_first = dt.date(year + 1, 1, 1) if month == 12 else dt.date(year, month + 1, 1)
    cur = await conn().execute(
        f"SELECT id, {day} AS d FROM workouts "
        "WHERE user_id = ? AND status = 'finished' AND "
        f"{day} >= ? AND {day} < ? ORDER BY started_at",
        (user_id, start.isoformat(), next_first.isoformat()),
    )
    out: dict[str, list[int]] = {}
    for r in await cur.fetchall():
        out.setdefault(r["d"], []).append(r["id"])
    return out


async def list_finished_workout_exercise_ids_by_date(
    user_id: int, *, tz_offset: Optional[int] = None
) -> dict[str, set[int]]:
    """Calendar date → exercise ids logged that day in finished workouts.

    Used by CSV import to tell "this day already has a workout" apart from
    "this day already has THIS exercise" — a manual bodyweight entry or an
    unrelated exercise on the import date must not sink the whole day's
    import (see csv_import._duplicate_dates).
    """
    day = _local_day("started_at", await _tz_offset_of(user_id, tz_offset))
    cur = await conn().execute(
        f"SELECT {day} AS d, be.exercise_id AS ex_id "
        "FROM workouts w "
        "JOIN workout_blocks wb ON wb.workout_id = w.id "
        "JOIN block_exercises be ON be.block_id = wb.id "
        "WHERE w.user_id = ? AND w.status = 'finished'",
        (user_id,),
    )
    result: dict[str, set[int]] = {}
    for row in await cur.fetchall():
        result.setdefault(row["d"], set()).add(row["ex_id"])
    return result


# Повторы до отказа — SQL-зеркало analytics.effective_reps: записанные плюс
# запас из RPE (10 - rpe), обрезанный по analytics.RIR_CAP. NULL в rpe — ноль
# запаса, то есть прежний расчёт по записанным повторам.
_EFF_REPS_SQL = (
    "(s.reps + MIN(MAX(10.0 - COALESCE(s.rpe, 10.0), 0.0), 5.0))"
)


def _e1rm_sql(formula: str, weight: Optional[str] = None) -> str:
    """SQL mirror of analytics.e1rm — считает по повторам до отказа
    (_EFF_REPS_SQL, он же analytics.effective_reps): reps<=1 is the weight
    itself; brzycki falls back to epley above BRZYCKI_MAX_REPS (10), exactly
    like the Python. Расходиться нельзя: по этой планке ставится живое 🥇, а
    считает его Python — один и тот же подход дал бы два разных ответа.
    `weight` — колонка веса (по умолчанию нагрузка, LOAD_WEIGHT_SQL)."""
    w = weight or LOAD_WEIGHT_SQL
    r = _EFF_REPS_SQL
    epley = f"{w} * (1 + {r} / 30.0)"
    # Подход длиннее config.E1RM_MAX_REPS повторов в e1RM не участвует —
    # как analytics.counts_for_e1rm (там 0, здесь 0: MAX по нему не выбирает).
    too_long = f"WHEN s.reps > {int(config.E1RM_MAX_REPS)} THEN 0 "
    if formula == "brzycki":
        return (
            f"CASE {too_long}WHEN {r} <= 1 THEN {w} "
            f"WHEN {r} > 10 THEN {epley} "
            f"ELSE {w} * 36.0 / (37 - {r}) END"
        )
    return f"CASE {too_long}WHEN {r} <= 1 THEN {w} ELSE {epley} END"


async def max_e1rm_before_workout(
    user_id: int, exercise_id: int, workout_id: int, formula: str = "epley"
) -> float:
    """All-time best e1RM of the exercise across finished workouts, excluding
    `workout_id` — the bar a set must clear to earn the live 🥇 mark."""
    cur = await conn().execute(
        f"SELECT COALESCE(MAX({_e1rm_sql(formula)}), 0) AS mx FROM sets s "
        "JOIN workout_blocks b ON b.id = s.block_id "
        "JOIN workouts w ON w.id = b.workout_id "
        "WHERE w.user_id = ? AND w.status = 'finished' AND w.id != ? "
        "AND s.exercise_id = ? AND s.reps > 0",
        (user_id, workout_id, exercise_id),
    )
    return (await cur.fetchone())["mx"]


async def max_e1rm_before_workout_by_exercise(
    user_id: int, exercise_ids, workout_id: int, formula: str = "epley"
) -> dict[int, float]:
    """max_e1rm_before_workout для нескольких упражнений одним GROUP BY.
    Упражнения без истории в словарь не попадают — и это значимо: отсутствие
    ключа значит «делается впервые», и 🥇 такому упражнению не положено вовсе
    (view_builder.best_gold_index с None), а не «планка 0», которую бьёт любой
    подход."""
    ids = sorted(set(exercise_ids))
    if not ids:
        return {}
    cur = await conn().execute(
        f"SELECT s.exercise_id, MAX({_e1rm_sql(formula)}) AS mx FROM sets s "
        "JOIN workout_blocks b ON b.id = s.block_id "
        "JOIN workouts w ON w.id = b.workout_id "
        "WHERE w.user_id = ? AND w.status = 'finished' AND w.id != ? "
        f"AND s.exercise_id IN ({_placeholders(ids)}) AND s.reps > 0 "
        "GROUP BY s.exercise_id",
        (user_id, workout_id, *ids),
    )
    return {r["exercise_id"]: r["mx"] for r in await cur.fetchall() if r["mx"] is not None}


async def max_reps_before_workout_by_exercise(
    user_id: int, exercise_ids, workout_id: int
) -> dict[int, int]:
    """Лучшие повторы в одном подходе по упражнениям — планка 🥇 у упражнений
    своим весом (seed_data.is_reps_only): там рекорд — повторы, а не e1RM
    (как 🔥 у view_builder._session_record). Тот же круг, что у
    max_e1rm_before_workout_by_exercise: законченные тренировки, кроме этой;
    упражнения без истории в словарь не попадают — «делается впервые»."""
    ids = sorted(set(exercise_ids))
    if not ids:
        return {}
    cur = await conn().execute(
        "SELECT s.exercise_id, MAX(s.reps) AS mx FROM sets s "
        "JOIN workout_blocks b ON b.id = s.block_id "
        "JOIN workouts w ON w.id = b.workout_id "
        "WHERE w.user_id = ? AND w.status = 'finished' AND w.id != ? "
        f"AND s.exercise_id IN ({_placeholders(ids)}) "
        "GROUP BY s.exercise_id",
        (user_id, workout_id, *ids),
    )
    return {r["exercise_id"]: r["mx"] for r in await cur.fetchall() if r["mx"] is not None}


async def achievement_extremes(
    user_id: int, *, tz_offset: Optional[int] = None
) -> dict[str, Any]:
    """Пер-сессионные экстремумы и счётчики для новых семей ачивок — одним
    проходом по finished-тренировкам, чтобы resync не ходил по ним по одной.

    Тоннаж и повторы — сырые, в единицах пользователя: нормализация в кг
    остаётся на achievement_sync, как и у остальных полей контекста.

    early_workouts режется местным часом пользователя (см. _local_hour) — до
    этого «до 7 утра» сверялось с часом сервера (UTC) и «Клуб пяти утра»
    (early10) мог не совпасть с тем, что человек видел на «Ранней пташке»,
    которая для только что закрытой тренировки уже использует местный час.
    """
    cur = await conn().execute(
        "SELECT COALESCE(MAX(sets_count), 0) AS max_sets, "
        "       COALESCE(MAX(tonnage), 0) AS max_tonnage, "
        "       COALESCE(MAX(exercises_count), 0) AS max_exercises "
        "FROM ("
        "  SELECT w.id, COUNT(s.id) AS sets_count, SUM(COALESCE(s.load_weight, s.weight) * s.reps) AS tonnage, "
        "         COUNT(DISTINCT s.exercise_id) AS exercises_count "
        "  FROM sets s "
        "  JOIN workout_blocks b ON b.id = s.block_id "
        "  JOIN workouts w ON w.id = b.workout_id "
        "  WHERE w.user_id = ? AND w.status = 'finished' AND s.duration_sec IS NULL "
        "  GROUP BY w.id"
        ")",
        (user_id,),
    )
    per_session = dict(await cur.fetchone())
    cur = await conn().execute(
        "SELECT COALESCE(MAX(CASE WHEN s.weight = 0 THEN s.reps END), 0) AS max_bw_reps, "
        "       COUNT(DISTINCT e.primary_group_id) AS distinct_groups "
        "FROM sets s "
        "JOIN workout_blocks b ON b.id = s.block_id "
        "JOIN workouts w ON w.id = b.workout_id "
        "JOIN exercises e ON e.id = s.exercise_id "
        "WHERE w.user_id = ? AND w.status = 'finished'",
        (user_id,),
    )
    per_set = dict(await cur.fetchone())
    # Раньше здесь стояло `b.type != 'single'`, и флаг был недостижим: блок с
    # другим типом не создаёт ни один путь в коде, так что человек мог
    # отработать сотню суперсетов и увидеть «нет». Считаем так же, как их
    # выводит list_superset_partners, — по пересечению окон подходов (см.
    # комментарий у _SET_RANGES_SQL), только по завершённым тренировкам, как и
    # все остальные экстремумы здесь.
    cur = await conn().execute(
        "WITH ranges AS ("
        + _SET_RANGES_SQL.format(where="WHERE w.user_id = ? AND w.status = 'finished' ")
        + ") SELECT EXISTS("
        "  SELECT 1 FROM ranges r1 JOIN ranges r2 ON " + _RANGES_OVERLAP_SQL +
        ") AS has_superset",
        (user_id,),
    )
    extra = dict(await cur.fetchone())
    hour = _local_hour("w2.started_at", await _tz_offset_of(user_id, tz_offset))
    cur = await conn().execute(
        f"SELECT COUNT(*) AS early_workouts FROM workouts w2 "
        "WHERE w2.user_id = ? AND w2.status = 'finished' "
        f"AND {hour} < 7",
        (user_id,),
    )
    extra["early_workouts"] = (await cur.fetchone())["early_workouts"]
    return {**per_session, **per_set, **extra}


async def count_bodyweight_logs(user_id: int) -> int:
    cur = await conn().execute(
        "SELECT COUNT(*) AS c FROM bodyweight_logs WHERE telegram_id = ?", (user_id,)
    )
    return (await cur.fetchone())["c"]


async def max_weight_ever(user_id: int) -> float:
    """Heaviest single set (any exercise) across finished workouts — for weight-club
    achievements.

    Goes through LOAD_WEIGHT_SQL rather than raw `s.weight`, same as every
    other tonnage/e1RM aggregate: on an assisted movement (gravitron, band)
    the recorded weight is the *assist*, and crediting it straight to the
    club max let a light assist number stand in for a heavy lift, or — worse
    — read as the person's own bodyweight-minus-assist load being ignored
    entirely. `load_weight` already holds the correctly-computed effective
    load for these sets (see effective_load/_load_weight_for); plain iron
    keeps reading as `s.weight` since load_weight is NULL for it (COALESCE).
    """
    cur = await conn().execute(
        f"SELECT COALESCE(MAX({LOAD_WEIGHT_SQL}), 0) AS mx FROM sets s "
        "JOIN workout_blocks b ON b.id = s.block_id "
        "JOIN workouts w ON w.id = b.workout_id "
        "WHERE w.user_id = ? AND w.status = 'finished'",
        (user_id,),
    )
    return (await cur.fetchone())["mx"] or 0.0


async def count_distinct_exercises_used(user_id: int) -> int:
    cur = await conn().execute(
        "SELECT COUNT(DISTINCT s.exercise_id) AS c FROM sets s "
        "JOIN workout_blocks b ON b.id = s.block_id "
        "JOIN workouts w ON w.id = b.workout_id "
        "WHERE w.user_id = ? AND w.status = 'finished'",
        (user_id,),
    )
    return (await cur.fetchone())["c"] or 0


async def list_achievement_codes(user_id: int) -> set[str]:
    cur = await conn().execute("SELECT code FROM achievements WHERE user_id = ?", (user_id,))
    return {r["code"] for r in await cur.fetchall()}


async def list_achievement_dates(user_id: int) -> dict[str, str]:
    """code → когда получено. Боту хватает одних кодов (экран прогресса
    показывает значок, а не дату), а REST-клиенту нужна ещё и дата — «получено
    три дня назад» на карточке достижения."""
    cur = await conn().execute(
        "SELECT code, earned_at FROM achievements WHERE user_id = ?", (user_id,)
    )
    return {r["code"]: r["earned_at"] for r in await cur.fetchall()}


async def award_achievements(user_id: int, codes: set[str]) -> list[str]:
    """Record any of `codes` the user doesn't already hold; return the newly added
    ones (in a stable sorted order) so the caller can celebrate just those."""
    if not codes:
        return []
    existing = await list_achievement_codes(user_id)
    new = sorted(codes - existing)
    if not new:
        return []
    async with _write_lock:
        await conn().executemany(
            "INSERT OR IGNORE INTO achievements (user_id, code, earned_at) VALUES (?, ?, ?)",
            [(user_id, code, now_iso()) for code in new],
        )
        await conn().commit()
    return new


async def revoke_achievements(user_id: int, codes: set[str]) -> list[str]:
    """Take back badges the user's history no longer supports (a deleted or
    corrected workout), returning the codes actually removed."""
    if not codes:
        return []
    held = await list_achievement_codes(user_id)
    gone = sorted(codes & held)
    if not gone:
        return []
    async with _write_lock:
        await conn().executemany(
            "DELETE FROM achievements WHERE user_id = ? AND code = ?",
            [(user_id, code) for code in gone],
        )
        await conn().commit()
    return gone


async def list_users_with_achievement(code: str) -> list[int]:
    """Все, у кого сейчас есть значок `code` (для разовых правок, data_fixes.py)."""
    cur = await conn().execute(
        "SELECT DISTINCT user_id FROM achievements WHERE code = ? ORDER BY user_id", (code,)
    )
    return [r["user_id"] for r in await cur.fetchall()]


async def is_password_demo_account(telegram_id: int) -> bool:
    """Любой демо-вход по паролю (App Review, прогон скриншотов, новичок,
    каталоги коннекторов): у всех провайдер `review_demo`."""
    cur = await conn().execute(
        "SELECT 1 FROM auth_identities WHERE user_id = ? AND provider = 'review_demo'",
        (telegram_id,),
    )
    return await cur.fetchone() is not None


async def is_data_fix_done(name: str) -> bool:
    cur = await conn().execute("SELECT 1 FROM data_fixes WHERE name = ?", (name,))
    return await cur.fetchone() is not None


async def mark_data_fix_done(name: str) -> None:
    async with _write_lock:
        await conn().execute(
            "INSERT OR IGNORE INTO data_fixes (name, done_at) VALUES (?, ?)", (name, now_iso())
        )
        await conn().commit()


async def list_finished_workouts_meta(user_id: int) -> list[aiosqlite.Row]:
    """id/started_at/finished_at of every finished workout, oldest first — enough
    to re-derive the per-workout achievements (early bird, marathon, 1 января)
    without loading their sets."""
    cur = await conn().execute(
        "SELECT id, started_at, finished_at FROM workouts "
        "WHERE user_id = ? AND status = 'finished' ORDER BY started_at",
        (user_id,),
    )
    return await cur.fetchall()


async def hall_of_fame_aggregates(
    user_id: int, *, exclude_workout_ids: Iterable[int] = ()
) -> dict[str, float]:
    """Lifetime totals for the Hall of Fame: tonnage moved and total working
    sets, over all finished workouts.

    Не включает длину самой долгой тренировки: раньше она считалась тут же,
    сырым started_at/finished_at — тем же способом, от которого
    view_builder.workout_duration_seconds специально ушёл (находка 25:
    разрыв между стартом и финишем — это не время тренировки, если человек
    отвлёкся на часы, а не тренировался). Из-за этого «Самая длинная
    тренировка» на экране Достижений показывала часы явно нетренировочного
    простоя, а «Марафонец» (то же самое правило «длиннее 2 часов») на неё же
    не срабатывал — прямая нестыковка на одном экране. Теперь оба числа
    считает один и тот же view_builder.longest_workout_seconds.
    """
    without, without_params = _without_workouts(exclude_workout_ids)
    cur = await conn().execute(
        "SELECT COALESCE(SUM(COALESCE(s.load_weight, s.weight) * s.reps), 0) AS tonnage, COUNT(s.id) AS sets_count "
        "FROM sets s "
        "JOIN workout_blocks b ON b.id = s.block_id "
        "JOIN workouts w ON w.id = b.workout_id "
        f"WHERE w.user_id = ? AND w.status = 'finished' AND {STRENGTH_SET_SQL}{without}",
        (user_id, *without_params),
    )
    row = await cur.fetchone()
    return {
        "tonnage": row["tonnage"] or 0.0,
        "sets_count": row["sets_count"] or 0,
    }


async def last_session_by_group(
    user_id: int, *, tz_offset: Optional[int] = None, before: Optional[str] = None
) -> dict[Optional[int], tuple[str, int]]:
    """Per muscle group: the date it was last trained and how many sets that
    session had — the two inputs a recovery estimate needs.

    One query rather than one per group: this feeds a screen the user opens
    several times per workout.

    Дата — местная: восстановление считается как разница с timeutil.user_today
    (analytics.recovery_percent), и UTC-день у вечерней тренировки давал
    отрицательную разницу — группа выглядела «0% восстановления» там, где надо
    было показать прогресс, и наоборот.

    `before` (YYYY-MM-DD) restricts to sessions strictly earlier than that local
    day — задним числом (находка 8) «отдых» должен считаться от даты записи,
    а не от «сегодня», и только по тому, что реально было раньше неё: без
    этого фильтра запись на 03.08 при последней сессии 06.08 читала бы её как
    прошлую, хотя та случилась на три дня позже даты, куда идёт запись.
    """
    day = _local_day("w.started_at", await _tz_offset_of(user_id, tz_offset))
    params: list = [user_id]
    where = f"WHERE w.user_id = ? AND w.status = 'finished' AND {STRENGTH_SET_SQL}"
    if before is not None:
        where += f" AND {day} < ?"
        params.append(before)
    cur = await conn().execute(
        "SELECT gid, day, cnt FROM ("
        f"  SELECT e.primary_group_id AS gid, {day} AS day, COUNT(s.id) AS cnt,"
        "         ROW_NUMBER() OVER ("
        f"             PARTITION BY e.primary_group_id ORDER BY {day} DESC"
        "         ) AS rn"
        "  FROM sets s"
        "  JOIN workout_blocks b ON b.id = s.block_id"
        "  JOIN workouts w ON w.id = b.workout_id"
        "  JOIN exercises e ON e.id = s.exercise_id"
        f"  {where}"
        f"  GROUP BY e.primary_group_id, {day}"
        ") WHERE rn = 1",
        tuple(params),
    )
    return {row["gid"]: (row["day"], row["cnt"]) for row in await cur.fetchall()}


async def weekly_volume_by_group(
    user_id: int,
    start_date: str,
    end_date: str,
    *,
    tz_offset: Optional[int] = None,
    exclude_workout_ids: Iterable[int] = (),
) -> dict[Optional[int], int]:
    """Count of working sets per muscle group across finished workouts in [start_date, end_date].

    Keyed by exercises.primary_group_id (None bucketed under the NULL key). Dates
    are calendar days (YYYY-MM-DD) compared against the *local* day of
    workouts.started_at: границы окна вызывающая сторона считает от
    timeutil.user_today, поэтому и день тренировки должен быть местным — иначе
    вечерняя тренировка выпадала из окна, которое заканчивается «сегодня».
    """
    day = _local_day("w.started_at", await _tz_offset_of(user_id, tz_offset))
    without, without_params = _without_workouts(exclude_workout_ids)
    cur = await conn().execute(
        "SELECT e.primary_group_id AS gid, COUNT(s.id) AS cnt "
        "FROM sets s "
        "JOIN workout_blocks b ON b.id = s.block_id "
        "JOIN workouts w ON w.id = b.workout_id "
        "JOIN exercises e ON e.id = s.exercise_id "
        f"WHERE w.user_id = ? AND w.status = 'finished' AND {STRENGTH_SET_SQL}{without} "
        f"AND {day} BETWEEN ? AND ? "
        "GROUP BY e.primary_group_id",
        (user_id, *without_params, start_date, end_date),
    )
    return {row["gid"]: row["cnt"] for row in await cur.fetchall()}


# ---------- сводка на главном экране ----------

# Ниже — агрегаты, которых до сводки не было: тоннаж по неделям, серия e1RM по
# упражнению и счётчик рекордов. Всё поверх finished-тренировок и через
# LOAD_WEIGHT_SQL, то есть собственный вес в подтягиваниях считается так же, как
# везде (см. effective_load).


async def top_exercises_by_frequency(
    user_id: int,
    start_date: str,
    end_date: str,
    limit: Optional[int] = 3,
    min_sessions: int = 2,
    *,
    tz_offset: Optional[int] = None,
    exclude_workout_ids: Iterable[int] = (),
) -> list[aiosqlite.Row]:
    """Упражнения, которые человек делает чаще всего, — по числу тренировок, а не
    подходов.

    Частота считается сессиями осознанно: двадцать подходов за один заход это
    не «часто», а один тяжёлый день, и по такому упражнению линия прогресса
    состоит из одной точки. `min_sessions` по той же причине: рисовать тренд по
    единственной тренировке нечестно, лучше показать то, где точек хватает.

    Ничьи разводятся числом подходов, потом именем — иначе сводка
    перетасовывалась бы между открытиями меню на одних и тех же данных, а
    порядок входит в ключ кэша картинки.

    Границы окна — местные календарные дни (как их и считает вызывающая сторона).
    `limit=None` — все, кто прошёл `min_sessions`.
    """
    day = _local_day("w.started_at", await _tz_offset_of(user_id, tz_offset))
    without, without_params = _without_workouts(exclude_workout_ids)
    cur = await conn().execute(
        "SELECT e.id, e.display_name, COUNT(DISTINCT w.id) AS sessions, "
        "       COUNT(s.id) AS sets_count "
        "FROM sets s "
        "JOIN workout_blocks b ON b.id = s.block_id "
        "JOIN workouts w ON w.id = b.workout_id "
        "JOIN exercises e ON e.id = s.exercise_id "
        f"WHERE w.user_id = ? AND w.status = 'finished'{without} "
        f"AND {day} BETWEEN ? AND ? AND s.reps > 0 "
        "GROUP BY e.id "
        "HAVING sessions >= ? "
        "ORDER BY sessions DESC, sets_count DESC, e.display_name "
        "LIMIT ?",
        (user_id, *without_params, start_date, end_date, min_sessions, -1 if limit is None else limit),
    )
    return await cur.fetchall()


async def list_trained_exercises(
    user_id: int, *, tz_offset: Optional[int] = None, limit: int = 500
) -> list[aiosqlite.Row]:
    """Все упражнения атлета, у которых есть хоть один подход в законченной
    тренировке, — список «Все упражнения» в «Прогрессе клиента» тренера (бот
    и `GET /coach/clients/{id}/exercises`) и подписи строк своего «Прогресса»
    атлета (`sessions`/`last_workout_at` у GET /exercises,
    api_v1_common.trained_exercise_stats) — одни числа на обоих экранах.

    Чаще делаемое — выше (по числу тренировок, как top_exercises_by_frequency),
    при равенстве — то, что делал недавно, потом по имени: порядок не прыгает
    между открытиями. Архивные не прячутся: у тренера они — часть истории,
    график по ним есть. `last_day` — местный день последней тренировки с ним.
    """
    day = _local_day("w.started_at", await _tz_offset_of(user_id, tz_offset))
    cur = await conn().execute(
        "SELECT e.id, e.display_name, e.original_name, e.media_from, e.primary_group_id, "
        "       COUNT(DISTINCT w.id) AS sessions, "
        "       COUNT(s.id) AS sets_count, MAX(w.started_at) AS last_at, "
        f"      MAX({day}) AS last_day "
        "FROM sets s "
        "JOIN workout_blocks b ON b.id = s.block_id "
        "JOIN workouts w ON w.id = b.workout_id "
        "JOIN exercises e ON e.id = s.exercise_id "
        "WHERE w.user_id = ? AND e.user_id = ? AND w.status = 'finished' AND s.reps > 0 "
        "GROUP BY e.id "
        "ORDER BY sessions DESC, last_at DESC, e.display_name "
        "LIMIT ?",
        (user_id, user_id, limit),
    )
    return await cur.fetchall()


async def exercise_e1rm_growth(
    user_id: int,
    exercise_id: int,
    window_start_date: str,
    formula: str = "epley",
    *,
    tz_offset: Optional[int] = None,
    exclude_workout_ids: Iterable[int] = (),
    window_end_date: Optional[str] = None,
) -> tuple[float, float]:
    """(лучший e1RM ДО окна, лучший e1RM ВНУТРИ окна) — база и результат для
    плитки роста.

    Одна база на всю историю до окна, а не первая точка внутри него: серия
    «220, 210, 227» за 8 недель иначе читалась бы как рост с 220 до 227, хотя
    человек на самом деле проседал и только сейчас вернулся выше своего же
    старого максимума — а прирост, который стоит показывать, это разница
    именно с ним.

    `window_end_date` (включительно) — для окна в прошлом: «Итог недели» за
    прошлую неделю не должен засчитывать ей то, что поднято после неё.
    """
    day = _local_day("w.started_at", await _tz_offset_of(user_id, tz_offset))
    e1rm = _e1rm_sql(formula)
    without, without_params = _without_workouts(exclude_workout_ids)
    end_bound = "9999-12-31" if window_end_date is None else window_end_date
    cur = await conn().execute(
        f"SELECT COALESCE(MAX(CASE WHEN {day} < ? THEN {e1rm} END), 0) AS before_max, "
        f"       COALESCE(MAX(CASE WHEN {day} >= ? AND {day} <= ? THEN {e1rm} END), 0) AS window_max "
        "FROM sets s "
        "JOIN workout_blocks b ON b.id = s.block_id "
        "JOIN workouts w ON w.id = b.workout_id "
        "WHERE w.user_id = ? AND w.status = 'finished' "
        f"AND s.exercise_id = ? AND s.reps > 0{without}",
        (window_start_date, window_start_date, end_bound, user_id, exercise_id, *without_params),
    )
    row = await cur.fetchone()
    return row["before_max"], row["window_max"]


async def exercise_session_e1rms(
    user_id: int,
    exercise_id: int,
    start_date: str,
    end_date: str,
    formula: str = "epley",
    *,
    tz_offset: Optional[int] = None,
    exclude_workout_ids: Iterable[int] = (),
) -> list[tuple[dt.date, float]]:
    """(местный день, лучший e1RM) каждой законченной тренировки с упражнением
    в окне (включительно), по времени — ряд для «Силы за N недель»
    (analytics.strength_index): там сравниваются лучшие первых и последних
    двух недель окна."""
    day = _local_day("w.started_at", await _tz_offset_of(user_id, tz_offset))
    without, without_params = _without_workouts(exclude_workout_ids)
    cur = await conn().execute(
        f"SELECT MAX({_e1rm_sql(formula)}) AS best, MIN({day}) AS day "
        "FROM sets s "
        "JOIN workout_blocks b ON b.id = s.block_id "
        "JOIN workouts w ON w.id = b.workout_id "
        "WHERE w.user_id = ? AND w.status = 'finished' "
        f"AND s.exercise_id = ? AND s.reps > 0 AND {day} BETWEEN ? AND ?{without} "
        "GROUP BY w.id ORDER BY MIN(w.started_at), w.id",
        (user_id, exercise_id, start_date, end_date, *without_params),
    )
    return [(dt.date.fromisoformat(r["day"]), float(r["best"] or 0)) for r in await cur.fetchall()]


def progress_score_sets_sql(tz_offset: int, formula: str = "epley") -> str:
    """SQL подходов «Оценки» — параметры (user_id, start_date, end_date).
    Отдельно от progress_score_sets, чтобы калибровочный скрипт
    (scripts/progress_score_report.py) читал ровно то же по соединению только
    для чтения."""
    day = _local_day("w.started_at", tz_offset)
    return (
        f"SELECT w.id AS workout_id, {day} AS day, s.exercise_id, s.reps, "
        "       e.display_name, e.original_name, e.bodyweight_load, "
        "       CASE WHEN g.user_id IS NULL THEN g.name END AS group_name, "
        f"      {_e1rm_sql(formula)} AS e1rm "
        "FROM sets s "
        "JOIN workout_blocks b ON b.id = s.block_id "
        "JOIN workouts w ON w.id = b.workout_id "
        "JOIN exercises e ON e.id = s.exercise_id "
        "LEFT JOIN muscle_groups g ON g.id = e.primary_group_id "
        "WHERE w.user_id = ? AND w.status = 'finished' AND s.reps > 0 "
        f"AND {day} BETWEEN ? AND ? "
        "ORDER BY w.started_at, s.id"
    )


def exercise_first_two_weeks_sql(tz_offset: int, formula: str = "epley") -> str:
    """SQL первых двух недель каждого упражнения — параметр (user_id)."""
    day = _local_day("w.started_at", tz_offset)
    return (
        "WITH x AS ("
        f"  SELECT s.exercise_id AS ex, {day} AS d, {_e1rm_sql(formula)} AS e, s.reps AS r "
        "  FROM sets s "
        "  JOIN workout_blocks b ON b.id = s.block_id "
        "  JOIN workouts w ON w.id = b.workout_id "
        "  WHERE w.user_id = ? AND w.status = 'finished' AND s.reps > 0"
        "), f AS (SELECT ex, MIN(d) AS first_day FROM x GROUP BY ex) "
        "SELECT f.ex, f.first_day, MAX(x.e) AS best, MAX(x.r) AS best_reps, "
        "       e.original_name, e.bodyweight_load FROM f "
        "JOIN x ON x.ex = f.ex AND x.d <= date(f.first_day, '+13 days') "
        "JOIN exercises e ON e.id = f.ex "
        "GROUP BY f.ex"
    )


async def progress_score_sets(
    user_id: int, start_date: str, end_date: str, formula: str = "epley", *, tz_offset: Optional[int] = None
) -> list[aiosqlite.Row]:
    """Подходы законченных тренировок окна [start_date, end_date] (местные дни) —
    сырьё «Оценки» (progress_score). Строка на подход с повторами: местный
    день, повторы, упражнение (имя на показ, идентичность каталога, режим своего веса),
    группа — только встроенная (`group_name` NULL у своей группы атлета) и e1RM
    по формуле атлета (_e1rm_sql, тот же расчёт, что у рекордов и прогресса).
    Перенесённые тренировки входят: это история атлета, а не опыт с нашим вводом."""
    sql = progress_score_sets_sql(await _tz_offset_of(user_id, tz_offset), formula)
    cur = await conn().execute(sql, (user_id, start_date, end_date))
    return await cur.fetchall()


async def exercise_first_two_weeks_e1rm(
    user_id: int, formula: str = "epley", *, tz_offset: Optional[int] = None
) -> list[aiosqlite.Row]:
    """Строка на упражнение: `ex`, `first_day` (местный день первого подхода),
    `best` (лучший e1RM первых 14 дней его истории), `best_reps` (лучшие
    повторы в подходе за те же дни — база упражнений своим весом), `original_name` и
    `bodyweight_load` — по всем законченным тренировкам. Запасная база «Оценки»
    (progress_score), когда в окне 4–6 недель назад упражнения не было."""
    sql = exercise_first_two_weeks_sql(await _tz_offset_of(user_id, tz_offset), formula)
    cur = await conn().execute(sql, (user_id,))
    return await cur.fetchall()


async def exercise_e1rm_first_and_best(
    user_id: int,
    exercise_id: int,
    start_date: str,
    end_date: str,
    formula: str = "epley",
    *,
    tz_offset: Optional[int] = None,
) -> tuple[float, float]:
    """(лучший e1RM первого дня упражнения в окне, лучший e1RM за всё окно) —
    «январский ты против нынешнего» для итога года (year_review). В отличие от
    exercise_e1rm_growth база — не история до окна, а первая тренировка внутри
    него: у атлета, пришедшего в этом году, истории до окна нет вовсе.
    Нули — упражнения с повторами в окне не было."""
    day = _local_day("w.started_at", await _tz_offset_of(user_id, tz_offset))
    e1rm = _e1rm_sql(formula)
    cur = await conn().execute(
        f"SELECT {day} AS d, MAX({e1rm}) AS e "
        "FROM sets s "
        "JOIN workout_blocks b ON b.id = s.block_id "
        "JOIN workouts w ON w.id = b.workout_id "
        "WHERE w.user_id = ? AND w.status = 'finished' "
        f"AND s.exercise_id = ? AND s.reps > 0 AND {day} BETWEEN ? AND ? "
        f"GROUP BY {day} ORDER BY d",
        (user_id, exercise_id, start_date, end_date),
    )
    rows = await cur.fetchall()
    if not rows:
        return 0.0, 0.0
    return rows[0]["e"] or 0.0, max(row["e"] or 0.0 for row in rows)


async def list_finished_workout_local_hours(
    user_id: int, start_date: str, end_date: str, *, tz_offset: Optional[int] = None
) -> list[int]:
    """Местный час начала каждой законченной тренировки окна — «обычно в
    зале к 19:00» в итоге года. Занесённые задним числом тренировки стоят на
    условном полудне (timeutil.backdated_moment) и сюда не попадают: их час
    придуман, а не прожит."""
    offset = await _tz_offset_of(user_id, tz_offset)
    day = _local_day("started_at", offset)
    cur = await conn().execute(
        f"SELECT CAST(strftime('%H', started_at, '{int(offset):+d} hours') AS INTEGER) AS h "
        "FROM workouts WHERE user_id = ? AND status = 'finished' "
        f"AND {day} BETWEEN ? AND ? AND started_at != finished_at",
        (user_id, start_date, end_date),
    )
    return [row["h"] for row in await cur.fetchall()]


async def daily_tonnage(
    user_id: int,
    start_date: str,
    end_date: str,
    *,
    tz_offset: Optional[int] = None,
    exclude_workout_ids: Iterable[int] = (),
) -> dict[str, float]:
    """Тоннаж по календарным дням в окне. По неделям сворачивает вызывающая
    сторона: у SQLite %W начинает неделю с воскресенья и ломается на границе
    года, а тут неделя должна совпадать с той, от которой считается всё
    остальное на экране.

    Дни — местные для пользователя, и ключами возвращаются тоже они: экран
    раскладывает тоннаж по своим датам, посчитанным от timeutil.user_today.
    """
    day = _local_day("w.started_at", await _tz_offset_of(user_id, tz_offset))
    without, without_params = _without_workouts(exclude_workout_ids)
    cur = await conn().execute(
        f"SELECT {day} AS d, SUM({LOAD_WEIGHT_SQL} * s.reps) AS t "
        "FROM sets s "
        "JOIN workout_blocks b ON b.id = s.block_id "
        "JOIN workouts w ON w.id = b.workout_id "
        f"WHERE w.user_id = ? AND w.status = 'finished'{without} "
        f"AND {day} BETWEEN ? AND ? "
        f"GROUP BY {day}",
        (user_id, *without_params, start_date, end_date),
    )
    return {row["d"]: row["t"] or 0.0 for row in await cur.fetchall()}


async def e1rm_record_count(
    user_id: int,
    since_date: str,
    formula: str = "epley",
    *,
    tz_offset: Optional[int] = None,
    exclude_workout_ids: Iterable[int] = (),
) -> int:
    """Сколько упражнений с `since_date` перебили свой прежний лучший e1RM.

    Упражнения, у которых прежнего лучшего нет вовсе, не считаются: первая в
    жизни тренировка движения формально бьёт рекорд в каждом подходе, и называть
    это рекордом значило бы поздравлять человека с тем, что он что-то попробовал.

    `since_date` — местный календарный день, поэтому и день тренировки местный:
    по UTC ночной рекорд первого дня окна попадал «до окна» и не считался.
    """
    e1rm = _e1rm_sql(formula)
    day = _local_day("w.started_at", await _tz_offset_of(user_id, tz_offset))
    without, without_params = _without_workouts(exclude_workout_ids)
    cur = await conn().execute(
        "SELECT COUNT(*) AS n FROM ("
        f"  SELECT s.exercise_id,"
        f"         MAX(CASE WHEN {day} >= ? THEN {e1rm} END) AS inside,"
        f"         MAX(CASE WHEN {day} <  ? THEN {e1rm} END) AS earlier"
        "   FROM sets s"
        "   JOIN workout_blocks b ON b.id = s.block_id"
        "   JOIN workouts w ON w.id = b.workout_id"
        f"   WHERE w.user_id = ? AND w.status = 'finished' AND s.reps > 0{without}"
        "   GROUP BY s.exercise_id"
        ") WHERE earlier IS NOT NULL AND inside IS NOT NULL AND inside > earlier",
        (since_date, since_date, user_id, *without_params),
    )
    return (await cur.fetchone())["n"]


async def e1rm_records_in_window(
    user_id: int,
    start_date: str,
    end_date: str,
    formula: str = "epley",
    *,
    tz_offset: Optional[int] = None,
) -> list[aiosqlite.Row]:
    """Рекорды окна списком — тот же критерий, что у e1rm_record_count, но с
    упражнением, лучшим подходом и прежним максимумом, и с правой границей.

    Строка на упражнение, у которого лучший e1RM ВНУТРИ [start_date, end_date]
    выше лучшего ДО start_date. Без прежнего максимума рекорда нет (первая
    попытка движения — не рекорд, см. e1rm_record_count). Правая граница нужна
    «Итогу недели» за прошлую неделю: подход, сделанный после неё, ей не
    принадлежит. Лучший подход — тот, что дал максимум e1RM (при ничьей —
    более ранний). Порядок — по приросту в процентах, самый заметный первым.

    Колонки: exercise_id, display_name, e1rm, earlier, weight (как записал
    атлет), reps.
    """
    e1rm = _e1rm_sql(formula)
    day = _local_day("w.started_at", await _tz_offset_of(user_id, tz_offset))
    cur = await conn().execute(
        "WITH scoped AS ("
        f"  SELECT s.id AS sid, s.exercise_id AS ex, {day} AS d, {e1rm} AS e,"
        "          s.weight AS weight, s.reps AS reps"
        "   FROM sets s"
        "   JOIN workout_blocks b ON b.id = s.block_id"
        "   JOIN workouts w ON w.id = b.workout_id"
        "   WHERE w.user_id = ? AND w.status = 'finished' AND s.reps > 0"
        "), earlier AS ("
        "  SELECT ex, MAX(e) AS best FROM scoped WHERE d < ? GROUP BY ex"
        "), inside AS ("
        "  SELECT ex, e, weight, reps,"
        "         ROW_NUMBER() OVER (PARTITION BY ex ORDER BY e DESC, sid) AS rn"
        "  FROM scoped WHERE d >= ? AND d <= ?"
        ") "
        "SELECT i.ex AS exercise_id, x.display_name, i.e AS e1rm, er.best AS earlier,"
        "       i.weight, i.reps "
        "FROM inside i JOIN earlier er ON er.ex = i.ex JOIN exercises x ON x.id = i.ex "
        "WHERE i.rn = 1 AND er.best IS NOT NULL AND er.best > 0 AND i.e > er.best "
        "ORDER BY (i.e - er.best) / er.best DESC, x.display_name",
        (user_id, start_date, start_date, end_date),
    )
    return await cur.fetchall()


async def week_workout_sets(
    user_id: int,
    start_date: str,
    end_date: str,
    formula: str = "epley",
    *,
    tz_offset: Optional[int] = None,
) -> list[aiosqlite.Row]:
    """Законченные тренировки окна [start_date, end_date] (местные дни) с их
    подходами — сырьё комикса «Итога недели» (weekly_comic).

    Строка на подход; у тренировки без подходов — строка с NULL в колонках
    подхода. e1RM — тем же выражением, что у e1rm_records_in_window, чтобы
    рекордный подход нашёлся ровно тот, который назвал список рекордов.
    Группа — каноническое имя muscle_groups.name (русское у встроенных).

    Колонки: workout_id, started_at (UTC), d (местный день), sid, exercise_id,
    display_name, group_name, weight (как записал атлет), reps, load_w (с весом
    тела), e1rm.
    """
    e1rm = _e1rm_sql(formula)
    day = _local_day("w.started_at", await _tz_offset_of(user_id, tz_offset))
    cur = await conn().execute(
        f"SELECT w.id AS workout_id, w.started_at, {day} AS d, s.id AS sid,"
        " s.exercise_id, x.display_name, g.name AS group_name, s.weight, s.reps,"
        f" {LOAD_WEIGHT_SQL} AS load_w,"
        f" CASE WHEN s.id IS NULL THEN NULL ELSE {e1rm} END AS e1rm "
        "FROM workouts w "
        "LEFT JOIN workout_blocks b ON b.workout_id = w.id "
        "LEFT JOIN sets s ON s.block_id = b.id "
        "LEFT JOIN exercises x ON x.id = s.exercise_id "
        "LEFT JOIN muscle_groups g ON g.id = x.primary_group_id "
        f"WHERE w.user_id = ? AND w.status = 'finished' AND {STRENGTH_SET_SQL} AND {day} BETWEEN ? AND ? "
        "ORDER BY w.started_at, w.id, s.id",
        (user_id, start_date, end_date),
    )
    return await cur.fetchall()


async def e1rm_running_records_in_window(
    user_id: int,
    start_date: str,
    end_date: str,
    formula: str = "epley",
    *,
    tz_offset: Optional[int] = None,
) -> list[aiosqlite.Row]:
    """Рекорды длинного окна: день внутри [start_date, end_date], чей лучший
    e1RM выше всего, что атлет делал в этом движении ДО этого дня — в том
    числе раньше в том же окне. У e1rm_records_in_window планка — только то,
    что было до начала окна: на неделю это то же самое, а на 28 дней новичок,
    начавший три недели назад, не получал ни одного рекорда, хотя список
    клиентов тут же писал «1 рекорд за неделю». Первая попытка движения — по-
    прежнему не рекорд. Строка на упражнение — лучший из его рекордных
    подходов окна; колонки те же, что у e1rm_records_in_window (earlier —
    прежний максимум перед рекордным днём).
    """
    e1rm = _e1rm_sql(formula)
    day = _local_day("w.started_at", await _tz_offset_of(user_id, tz_offset))
    cur = await conn().execute(
        "WITH scoped AS ("
        f"  SELECT s.id AS sid, s.exercise_id AS ex, {day} AS d, {e1rm} AS e,"
        "          s.weight AS weight, s.reps AS reps"
        "   FROM sets s"
        "   JOIN workout_blocks b ON b.id = s.block_id"
        "   JOIN workouts w ON w.id = b.workout_id"
        "   WHERE w.user_id = ? AND w.status = 'finished' AND s.reps > 0"
        "), daily AS ("
        "  SELECT ex, d, MAX(e) AS best FROM scoped GROUP BY ex, d"
        "), ranked AS ("
        "  SELECT ex, d, best, MAX(best) OVER ("
        "    PARTITION BY ex ORDER BY d ROWS BETWEEN UNBOUNDED PRECEDING AND 1 PRECEDING"
        "  ) AS before FROM daily"
        "), record_days AS ("
        "  SELECT ex, d, before FROM ranked"
        "  WHERE d >= ? AND d <= ? AND before IS NOT NULL AND before > 0 AND best > before"
        "), inside AS ("
        "  SELECT s.ex, s.e, s.weight, s.reps, r.before,"
        "         ROW_NUMBER() OVER (PARTITION BY s.ex ORDER BY s.e DESC, s.sid) AS rn"
        "  FROM scoped s JOIN record_days r ON r.ex = s.ex AND r.d = s.d"
        ") "
        "SELECT i.ex AS exercise_id, x.display_name, i.e AS e1rm, i.before AS earlier,"
        "       i.weight, i.reps "
        "FROM inside i JOIN exercises x ON x.id = i.ex "
        "WHERE i.rn = 1 "
        "ORDER BY (i.e - i.before) / i.before DESC, x.display_name",
        (user_id, start_date, end_date),
    )
    return await cur.fetchall()


async def daily_sets_by_group(
    user_id: int, *, tz_offset: Optional[int] = None
) -> dict[str, dict[Optional[int], int]]:
    """Рабочих подходов по местным дням и группам за всю историю — одним
    запросом: из них таймлапс «ТЫ» (dashboard_data.you_timeline) собирает
    окно фигуры на каждый день истории. Тот же счёт, что у
    weekly_volume_by_group (законченные тренировки, exercises.primary_group_id),
    иначе тело в видео и тело в подвале росли бы по разным подходам.

    {день: {id группы: подходов}}; группа None — упражнения без группы."""
    day = _local_day("w.started_at", await _tz_offset_of(user_id, tz_offset))
    cur = await conn().execute(
        f"SELECT {day} AS d, e.primary_group_id AS gid, COUNT(s.id) AS cnt "
        "FROM sets s "
        "JOIN workout_blocks b ON b.id = s.block_id "
        "JOIN workouts w ON w.id = b.workout_id "
        "JOIN exercises e ON e.id = s.exercise_id "
        f"WHERE w.user_id = ? AND w.status = 'finished' AND {STRENGTH_SET_SQL} "
        f"GROUP BY {day}, e.primary_group_id",
        (user_id,),
    )
    out: dict[str, dict[Optional[int], int]] = {}
    for row in await cur.fetchall():
        out.setdefault(row["d"], {})[row["gid"]] = row["cnt"]
    return out


async def e1rm_record_days(
    user_id: int, formula: str = "epley", *, tz_offset: Optional[int] = None
) -> list[str]:
    """Местные дни рекордов за всю историю, по строке на (упражнение, день),
    по возрастанию: день, чей лучший e1RM в движении выше всего, что атлет
    делал в нём раньше. Критерий — e1rm_running_records_in_window: первая
    попытка движения — не рекорд. Таймлапс «ТЫ» считает по ним «рекордов к
    этому дню»."""
    e1rm = _e1rm_sql(formula)
    day = _local_day("w.started_at", await _tz_offset_of(user_id, tz_offset))
    cur = await conn().execute(
        "WITH daily AS ("
        f"  SELECT s.exercise_id AS ex, {day} AS d, MAX({e1rm}) AS best"
        "   FROM sets s"
        "   JOIN workout_blocks b ON b.id = s.block_id"
        "   JOIN workouts w ON w.id = b.workout_id"
        "   WHERE w.user_id = ? AND w.status = 'finished' AND s.reps > 0"
        "   GROUP BY s.exercise_id, d"
        "), ranked AS ("
        "  SELECT d, best, MAX(best) OVER ("
        "    PARTITION BY ex ORDER BY d ROWS BETWEEN UNBOUNDED PRECEDING AND 1 PRECEDING"
        "  ) AS before FROM daily"
        ") "
        "SELECT d FROM ranked WHERE before IS NOT NULL AND before > 0 AND best > before ORDER BY d",
        (user_id,),
    )
    return [row["d"] for row in await cur.fetchall()]


async def count_workouts_finished_after(
    user_id: int, start_date: str, end_date: str, after: str, *, tz_offset: Optional[int] = None
) -> int:
    """Сколько тренировок окна [start_date, end_date] закрыто позже `after`
    (момент по часам сервера, как finished_at). Нужно «Итогу недели»: разбор
    тренера, написанный до вечерней тренировки, о ней не знает — экран
    подписывает его как написанный раньше, а не выдаёт за полный."""
    day = _local_day("started_at", await _tz_offset_of(user_id, tz_offset))
    cur = await conn().execute(
        "SELECT COUNT(*) FROM workouts "
        f"WHERE user_id = ? AND status = 'finished' AND {day} >= ? AND {day} <= ? "
        "AND finished_at > ?",
        (user_id, start_date, end_date, after),
    )
    (n,) = await cur.fetchone()
    return n


async def last_trained_program_id(user_id: int) -> Optional[int]:
    """Программа последней законченной тренировки, проведённой по дню программы,
    — «текущая» программа атлета. Курсора «текущей программы» в базе нет
    намеренно (см. next_program_day): что тренировал последним, то и текущее.
    None — если по программе он не тренировался вовсе."""
    cur = await conn().execute(
        "SELECT r.program_id FROM workouts w "
        "JOIN routines r ON r.id = w.routine_id "
        "JOIN programs p ON p.id = r.program_id "
        "WHERE w.user_id = ? AND w.status = 'finished' AND p.user_id = ? "
        "ORDER BY w.started_at DESC, w.id DESC LIMIT 1",
        (user_id, user_id),
    )
    row = await cur.fetchone()
    return row["program_id"] if row else None


# ---------- blocks / block exercises ----------

async def create_block(workout_id: int, block_type: str) -> int:
    """Append a block, choosing its order_index inside the INSERT.

    Reading MAX(order_index) first left a window: aiogram handles updates
    concurrently, so two blocks opened in quick succession (tapping an
    exercise twice, or "➕ Суперсет" racing the picker) both read the same
    value and inserted with it. Two blocks then shared an order_index and the
    workout's exercise order became arbitrary — in the card, in the history and
    in "next exercise" lookups. Same fix as append_set.
    """
    async with _write_lock:
        db = conn()
        cur = await db.execute(
            "INSERT INTO workout_blocks (workout_id, order_index, type) "
            "SELECT ?, COALESCE(MAX(order_index), -1) + 1, ? "
            "FROM workout_blocks WHERE workout_id = ?",
            (workout_id, block_type, workout_id),
        )
        await db.commit()
        return cur.lastrowid


async def add_block_exercise(block_id: int, exercise_id: int, order_in_block: int) -> None:
    async with _write_lock:
        await conn().execute(
            "INSERT INTO block_exercises (block_id, exercise_id, order_in_block) VALUES (?, ?, ?)",
            (block_id, exercise_id, order_in_block),
        )
        await conn().commit()


async def get_or_create_single_block_for_exercise(workout_id: int, exercise_id: int) -> int:
    """Блок этого упражнения в тренировке — существующий (первый по порядку)
    или новый одиночный, заведённый прямо здесь, под общим `_write_lock`.

    Именно одной функцией, а не парой «найти, потом создать» в вызывающем
    коде: между двумя такими вызовами есть await, и пять параллельных запросов
    «запиши подход» с одним exercise_id (приложение шлёт их пачкой, когда
    связь вернулась) успевали все пятеро не найти блок и завести по своему.
    Упражнение разваливалось в карточке на пять блоков по одному подходу, и
    round_index у всех был 1 — сам append_set свой round_index выбирает под
    этим же замком и с такой гонкой уже справляется, а создание блока нет.
    """
    async with _write_lock:
        database = conn()
        cur = await database.execute(
            "SELECT b.id AS id FROM workout_blocks b "
            "JOIN block_exercises be ON be.block_id = b.id "
            "WHERE b.workout_id = ? AND be.exercise_id = ? "
            "ORDER BY b.order_index, b.id LIMIT 1",
            (workout_id, exercise_id),
        )
        row = await cur.fetchone()
        if row is not None:
            return row["id"]
        try:
            cur = await database.execute(
                "INSERT INTO workout_blocks (workout_id, order_index, type) "
                "SELECT ?, COALESCE(MAX(order_index), -1) + 1, 'single' "
                "FROM workout_blocks WHERE workout_id = ?",
                (workout_id, workout_id),
            )
            block_id = cur.lastrowid
            await database.execute(
                "INSERT INTO block_exercises (block_id, exercise_id, order_in_block) "
                "VALUES (?, ?, 0)",
                (block_id, exercise_id),
            )
            await database.commit()
        except Exception:
            await database.rollback()
            raise
        return block_id


async def block_accepts_sets(block_id: int | None) -> bool:
    """Можно ли дописать подход в блок: блок есть, его тренировка есть и не
    закончена. Бот держит block_id в FSM, а тренировку за это время могли
    закрыть или удалить из приложения — append_set тогда падал на FK/молча
    писал в закрытую."""
    if block_id is None:
        return False
    cur = await conn().execute(
        "SELECT w.status FROM workout_blocks b JOIN workouts w ON w.id = b.workout_id "
        "WHERE b.id = ?",
        (block_id,),
    )
    row = await cur.fetchone()
    return row is not None and row["status"] != "finished"


async def get_block(block_id: int) -> Optional[aiosqlite.Row]:
    cur = await conn().execute("SELECT * FROM workout_blocks WHERE id = ?", (block_id,))
    return await cur.fetchone()


async def get_block_exercises(block_id: int) -> list[aiosqlite.Row]:
    cur = await conn().execute(
        "SELECT be.*, e.display_name FROM block_exercises be "
        "JOIN exercises e ON e.id = be.exercise_id "
        "WHERE be.block_id = ? ORDER BY be.order_in_block",
        (block_id,),
    )
    return await cur.fetchall()


async def list_blocks_for_workout(workout_id: int) -> list[aiosqlite.Row]:
    cur = await conn().execute(
        "SELECT * FROM workout_blocks WHERE workout_id = ? ORDER BY order_index", (workout_id,)
    )
    return await cur.fetchall()


async def workout_plan(workout_id: int) -> list[dict[str, list[int]]]:
    """Block-by-block exercise layout of a single workout, as
    ``[{"exercise_ids": [...]}, ...]`` — the same shape planned_blocks uses, so it
    can drive the "repeat workout" flow through _load_next_planned_block.

    Would preserve supersets (a block with several exercises) as multi-id
    blocks — but nothing in the live "➕ Суперсет" flow actually creates one
    (every db.create_block call there passes "single"; what the UI calls a
    superset is two independent blocks whose sets happen to interleave in
    time, see db.list_superset_partners). So in practice every block here
    has exactly one exercise_id, and "Повторить тренировку" offers a
    superset pair as two separate plan entries, not one (находка 21).
    Empty list if the workout has no exercises.
    """
    blocks = await list_blocks_for_workout(workout_id)
    plan: list[dict[str, list[int]]] = []
    for block in blocks:
        exercise_ids = [be["exercise_id"] for be in await get_block_exercises(block["id"])]
        if exercise_ids:
            plan.append({"exercise_ids": exercise_ids})
    return plan


async def get_block_owner(block_id: int) -> Optional[int]:
    cur = await conn().execute(
        "SELECT w.user_id FROM workout_blocks b JOIN workouts w ON w.id = b.workout_id WHERE b.id = ?",
        (block_id,),
    )
    row = await cur.fetchone()
    return row["user_id"] if row else None


# ---------- sets ----------

# Вес подхода, каким его считает вся арифметика: снимок load_weight, если он
# есть, иначе то, что записал пользователь. COALESCE, а не миграция всех строк:
# у подходов, записанных до появления колонки, собственный вес взять неоткуда —
# вес тела на ту дату мог быть не записан вовсе, — и правильный ответ для них
# «как раньше», а не «как будто мы знали».
LOAD_WEIGHT_SQL = "COALESCE(s.load_weight, s.weight)"


def load_of(row) -> float:
    """Питоновский двойник LOAD_WEIGHT_SQL — для строк, выбранных как `s.*`.

    Вся арифметика (тоннаж, e1RM, рекорды, тренд, прогрессия) считает по нему,
    а `row["weight"]` остаётся тем, что человек записал, и показывается как есть.
    """
    try:
        load = row["load_weight"]
    except (IndexError, KeyError):
        load = None
    return row["weight"] if load is None else load


def effective_load(
    weight: float, bodyweight: Optional[float], load: str, factor: float = 1.0
) -> float:
    """Сколько реально поднято в подходе.

    `full` — вес тела и есть нагрузка, внешний добавляется (подтягивания с
    поясом); `assisted` — внешний вычитается (гравитрон, резина), но не ниже
    нуля; `none` — обычное железо, вес тела ни при чём. Без записанного веса
    тела возвращаем внешний: догадываться о массе человека неоткуда, а нулевой
    тоннаж честнее выдуманного.
    """
    if load == "none" or not bodyweight:
        return weight
    own = bodyweight * (factor if factor and factor > 0 else 1.0)
    if load == "assisted":
        return max(own - weight, 0.0)
    return own + weight


async def bodyweight_at(telegram_id: int, when_iso: Optional[str] = None) -> Optional[float]:
    """Ближайшее взвешивание не позже `when_iso` (по умолчанию — последнее).

    Не позже, а не «ближайшее в обе стороны»: подход, записанный в марте, не
    должен пересчитываться, когда человек взвесится в июне. Если до этой даты
    взвешиваний не было — берём самое раннее из имеющихся, иначе вся история до
    первого взвешивания осталась бы с нулевой нагрузкой.

    Без даты — последнее взвешивание, а не первое. Это не мелочь: сюда приходит
    каждый новый подход упражнения на своём весе (`_load_weight_for`), и «первое»
    означало, что человек, похудевший с 95 до 78, продолжал получать подтягивания
    с плюс-95 — e1RM завышен на четверть, тоннаж на 170 кг за подход.
    """
    if when_iso is None:
        cur = await conn().execute(
            "SELECT weight FROM bodyweight_logs WHERE telegram_id = ? "
            "ORDER BY logged_at DESC, id DESC LIMIT 1",
            (telegram_id,),
        )
        row = await cur.fetchone()
        return row["weight"] if row else None
    cur = await conn().execute(
        "SELECT weight FROM bodyweight_logs WHERE telegram_id = ? AND logged_at <= ? "
        "ORDER BY logged_at DESC, id DESC LIMIT 1",
        (telegram_id, when_iso),
    )
    row = await cur.fetchone()
    if row is not None:
        return row["weight"]
    cur = await conn().execute(
        "SELECT weight FROM bodyweight_logs WHERE telegram_id = ? ORDER BY logged_at, id LIMIT 1",
        (telegram_id,),
    )
    row = await cur.fetchone()
    return row["weight"] if row else None


async def _workout_date_of_block(block_id: int) -> Optional[str]:
    """Дата, на которую брать вес тела для подхода этого блока.

    У идущей тренировки — None, то есть последнее взвешивание: вес, который
    атлет назвал посреди тренировки (вопрос bodyweight_prompt_for), записан
    позже её начала, и «не позже started_at» его бы не увидело."""
    cur = await conn().execute(
        "SELECT w.started_at, w.status FROM workout_blocks b "
        "JOIN workouts w ON w.id = b.workout_id WHERE b.id = ?",
        (block_id,),
    )
    row = await cur.fetchone()
    if row is None or row["status"] == "active":
        return None
    return row["started_at"]


async def _load_weight_for(
    exercise_id: int, weight: float, when_iso: Optional[str] = None
) -> Optional[float]:
    """load_weight для подхода, или None для обычного железа.

    `when_iso` — дата тренировки, к которой подход относится, а не «сейчас»:
    занесённая задним числом тренировка и правка старого подхода должны брать
    вес тела того дня. Без даты берётся последнее взвешивание.
    """
    ex = await get_exercise(exercise_id)
    if ex is None or ex["bodyweight_load"] == "none":
        return None
    owner = ex["user_id"]
    if owner is None:
        return None
    return effective_load(
        weight,
        await bodyweight_at(owner, when_iso),
        ex["bodyweight_load"],
        ex["bodyweight_factor"],
    )


async def add_set(
    block_id: int,
    exercise_id: int,
    round_index: int,
    order_in_round: int,
    weight: float,
    reps: int,
    rpe: Optional[float] = None,
    *,
    created_at: Optional[str] = None,
    duration_sec: Optional[int] = None,
    distance_m: Optional[float] = None,
) -> int:
    """`created_at` — время подхода, если оно известно не «сейчас»: импорт
    раскладывает подходы по настоящему времени сессии из файла, иначе
    длительность перенесённой тренировки считалась бы по моменту загрузки.

    `duration_sec`/`distance_m` — кардио-подход (вес и повторы у него 0)."""
    load_weight = (
        None if duration_sec is not None
        else await _load_weight_for(exercise_id, weight, await _workout_date_of_block(block_id))
    )
    async with _write_lock:
        cur = await conn().execute(
            "INSERT INTO sets "
            "(block_id, exercise_id, round_index, order_in_round, weight, reps, rpe, "
            " load_weight, duration_sec, distance_m, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (block_id, exercise_id, round_index, order_in_round, weight, reps, rpe,
             load_weight, duration_sec, distance_m, created_at or now_iso()),
        )
        await conn().commit()
        return cur.lastrowid


async def next_round_index(block_id: int, exercise_id: int) -> int:
    """The round_index a new set would take. Callers that are about to insert
    should use append_set instead — reading here and inserting afterwards leaves
    a gap two concurrent writers can both read through (see append_set)."""
    cur = await conn().execute(
        "SELECT COALESCE(MAX(round_index), 0) + 1 FROM sets WHERE block_id = ? AND exercise_id = ?",
        (block_id, exercise_id),
    )
    (idx,) = await cur.fetchone()
    return idx


async def append_set(
    block_id: int,
    exercise_id: int,
    order_in_round: int,
    weight: float,
    reps: int,
    rpe: Optional[float] = None,
    *,
    user_id: Optional[int] = None,
    idempotency_key: Optional[str] = None,
    created_at: Optional[str] = None,
    analytics_source: Optional[str] = None,
    duration_sec: Optional[int] = None,
    distance_m: Optional[float] = None,
) -> int:
    """Insert a set with the next round_index, choosing it under the write lock.

    `duration_sec`/`distance_m` — кардио-подход: время и дистанция, вес и
    повторы 0 (вызывающий передаёт 0/0).

    aiogram handles updates concurrently, so two sets logged in quick succession
    (a typed set racing the "=" repeat, say) could both read the same
    next_round_index and insert with it. The INSERT itself does the SELECT, so
    there's no window between them.

    user_id/idempotency_key — необязательная идемпотентность для HTTP-записи
    (см. set_write_attempts в SCHEMA). Бот их не передаёт, поэтому его путь —
    буквально тот же код, что и раньше: обе проверки на idempotency_key ниже
    просто не выполняются, ни одного лишнего запроса к БД. Ключ проверяется и
    пишется под тем же взятием _write_lock, что и сама вставка: это одна
    критическая секция, а не "проверить, потом вставить" — иначе два
    одновременных повтора с одним ключом (двойная отправка из очереди
    приложения после мнимого обрыва) оба прошли бы проверку до того, как
    другой успеет записать результат, и оба бы вставили подход.

    `analytics_source` — откуда подход для события `set_logged`
    (lifecycle_events.SET_SOURCES); None — по клиенту (бот/приложение).
    Повтор по ключу события не пишет: подход уже был.
    """
    load_weight = (
        None if duration_sec is not None
        else await _load_weight_for(exercise_id, weight, await _workout_date_of_block(block_id))
    )
    async with _write_lock:
        if idempotency_key:
            cur = await conn().execute(
                "SELECT set_id FROM set_write_attempts "
                "WHERE user_id = ? AND idempotency_key = ? AND position = 0",
                (user_id, idempotency_key),
            )
            existing = await cur.fetchone()
            if existing is not None:
                return existing["set_id"]
        cur = await conn().execute(
            "INSERT INTO sets "
            "(block_id, exercise_id, round_index, order_in_round, weight, reps, rpe, "
            " load_weight, duration_sec, distance_m, created_at) "
            "SELECT ?, ?, COALESCE(MAX(round_index), 0) + 1, ?, ?, ?, ?, ?, ?, ?, ? "
            "FROM sets WHERE block_id = ? AND exercise_id = ?",
            (
                block_id, exercise_id, order_in_round, weight, reps, rpe, load_weight,
                duration_sec, distance_m, created_at or now_iso(),
                block_id, exercise_id,
            ),
        )
        set_id = cur.lastrowid
        if idempotency_key:
            await conn().execute(
                "INSERT INTO set_write_attempts "
                "(user_id, idempotency_key, position, set_id, created_at) VALUES (?, ?, 0, ?, ?)",
                (user_id, idempotency_key, set_id, now_iso()),
            )
        await _emit_set_logged(block_id, [set_id], analytics_source)
        await conn().commit()
        return set_id


async def _last_session_first_weight(exercise_id: int, exclude_workout_id: int) -> float:
    """Вес первого подхода упражнения в прошлой законченной тренировке (не
    последнего: тот уже скидка от усталости), 0.0 — если истории нет."""
    cur = await conn().execute(
        "SELECT s.weight FROM sets s "
        "JOIN workout_blocks b ON b.id = s.block_id "
        "JOIN workouts w ON w.id = b.workout_id "
        "WHERE s.exercise_id = ? AND w.status = 'finished' AND w.id != ? "
        "ORDER BY w.started_at DESC, w.id DESC, s.id ASC LIMIT 1",
        (exercise_id, exclude_workout_id),
    )
    row = await cur.fetchone()
    return float(row["weight"]) if row and row["weight"] else 0.0


async def store_parsed_sets(
    workout_id: int,
    block_id: int,
    exercise_id: int,
    items: list[tuple[bool, float, int, Optional[float]]],
    *,
    user_id: Optional[int] = None,
    idempotency_key: Optional[str] = None,
    created_at: Optional[str] = None,
) -> list[int]:
    """Записать пачку разобранных подходов одной строки/голосом (общий хвост
    api_v1.log_sets_from_text и log_set_from_voice) — голые повторы разносятся
    по весу прошлого подхода, как раньше, только теперь ещё и одним взятием
    _write_lock на всю пачку, а не по одному на подход, как у append_set.

    items — (weight_omitted, weight, reps, rpe) в порядке ввода.

    Пачка на одну строку "100 8, 100 7" — один ключ попытки, а не N: приложение
    отправляет одну HTTP-попытку на всю строку, и повтор той же попытки должен
    вернуть все её подходы, а не только первый. Отсюда — position: одна и та
    же критическая секция проверяет и пишет все N строк set_write_attempts
    разом, поэтому два одновременных повтора с одним ключом не смогут
    перемежать свои вставки (второй просто ждёт лока, пока первый допишет
    всю пачку, и увидит уже готовый результат целиком, а не половину).

    Без ключа (бот, или клиент, ещё не обновлённый до отправки ключа) — тот
    же код, только шаги с set_write_attempts не выполняются: поведение старых
    клиентов не меняется ни на йоту.
    """
    async with _write_lock:
        if idempotency_key:
            cur = await conn().execute(
                "SELECT position, set_id FROM set_write_attempts "
                "WHERE user_id = ? AND idempotency_key = ? ORDER BY position",
                (user_id, idempotency_key),
            )
            existing = await cur.fetchall()
            if existing:
                return [row["set_id"] for row in existing]

        previous = await list_sets_for_workout_exercise(workout_id, exercise_id)
        prev_weight = previous[-1]["weight"] if previous else 0.0
        if not previous and any(omitted for omitted, *_ in items):
            # Первый подход сегодня голыми повторами («8») — вес с прошлой
            # тренировки, как у бота (handlers.workout._seed_last_value) и как
            # приложение показывает над рядом повторов. Иначе ложился 0 кг × 8.
            prev_weight = await _last_session_first_weight(exercise_id, workout_id)
        created_ids: list[int] = []
        workout_date = await _workout_date_of_block(block_id)
        for position, (weight_omitted, weight, reps, rpe) in enumerate(items):
            actual_weight = prev_weight if (weight_omitted and prev_weight) else weight
            load_weight = await _load_weight_for(exercise_id, actual_weight, workout_date)
            cur = await conn().execute(
                "INSERT INTO sets "
                "(block_id, exercise_id, round_index, order_in_round, weight, reps, rpe, "
                " load_weight, created_at) "
                "SELECT ?, ?, COALESCE(MAX(round_index), 0) + 1, 0, ?, ?, ?, ?, ? "
                "FROM sets WHERE block_id = ? AND exercise_id = ?",
                (
                    block_id, exercise_id, actual_weight, reps, rpe, load_weight,
                    created_at or now_iso(),
                    block_id, exercise_id,
                ),
            )
            set_id = cur.lastrowid
            created_ids.append(set_id)
            prev_weight = actual_weight
            if idempotency_key:
                await conn().execute(
                    "INSERT INTO set_write_attempts "
                    "(user_id, idempotency_key, position, set_id, created_at) VALUES (?, ?, ?, ?, ?)",
                    (user_id, idempotency_key, position, set_id, now_iso()),
                )
        await _emit_set_logged(block_id, created_ids, None)
        await conn().commit()
        return created_ids


async def delete_last_set_in_block(block_id: int) -> Optional[aiosqlite.Row]:
    cur = await conn().execute(
        "SELECT * FROM sets WHERE block_id = ? ORDER BY id DESC LIMIT 1", (block_id,)
    )
    row = await cur.fetchone()
    if row is None:
        return None
    async with _write_lock:
        db = conn()
        # Тот же FK, что в discard_workout: если этот подход пришёл от
        # приложения (idempotency_key), у него есть строка в
        # set_write_attempts, и без её чистки DELETE FROM sets падает
        # constraint'ом (см. _delete_set_write_attempts).
        await _delete_set_write_attempts(db, "id = ?", (row["id"],))
        await db.execute("DELETE FROM sets WHERE id = ?", (row["id"],))
        await db.commit()
    return row


async def delete_last_set_for_exercise_in_block(
    block_id: int, exercise_id: int
) -> Optional[aiosqlite.Row]:
    """Same as delete_last_set_in_block, but scoped to one exercise — for a
    superset block, "undo the last set of THIS exercise" (api_v1's per-exercise
    undo button) must not remove the other exercise's most recent set just
    because it happened to be logged after it."""
    cur = await conn().execute(
        "SELECT * FROM sets WHERE block_id = ? AND exercise_id = ? ORDER BY id DESC LIMIT 1",
        (block_id, exercise_id),
    )
    row = await cur.fetchone()
    if row is None:
        return None
    async with _write_lock:
        db = conn()
        await _delete_set_write_attempts(db, "id = ?", (row["id"],))
        await db.execute("DELETE FROM sets WHERE id = ?", (row["id"],))
        await db.commit()
    return row


async def delete_set_if_last_for_exercise(
    workout_id: int, exercise_id: int, set_id: int
) -> tuple[str, Optional[aiosqlite.Row]]:
    """Идемпотентная «отмена последнего подхода»: удалить подход `set_id`,
    только если он всё ещё последний подход `exercise_id` в своём блоке этой
    тренировки.

    Возвращает (исход, строка):
      - ("deleted", row) — удалён;
      - ("gone", None) — такого подхода уже нет: повтор запроса, ответ на
        который потерялся, — удалять больше нечего, и второй по счёту подход
        не трогаем (ради этого функция и есть);
      - ("elsewhere", None) — подход есть, но не этого упражнения/тренировки;
      - ("not_last", None) — после него записан ещё подход того же
        упражнения: «последний» уже другой, и молча сносить ни тот, ни другой
        нельзя.
    Проверка и удаление — под одним _write_lock, без зазора, в который успел
    бы вклиниться параллельный запрос."""
    async with _write_lock:
        db = conn()
        cur = await db.execute(
            "SELECT s.*, b.workout_id AS _workout_id FROM sets s "
            "JOIN workout_blocks b ON b.id = s.block_id WHERE s.id = ?",
            (set_id,),
        )
        row = await cur.fetchone()
        if row is None:
            return "gone", None
        if row["_workout_id"] != workout_id or row["exercise_id"] != exercise_id:
            return "elsewhere", None
        cur = await db.execute(
            "SELECT MAX(id) FROM sets WHERE block_id = ? AND exercise_id = ?",
            (row["block_id"], exercise_id),
        )
        (last_id,) = await cur.fetchone()
        if last_id != set_id:
            return "not_last", None
        await _delete_set_write_attempts(db, "id = ?", (set_id,))
        await db.execute("DELETE FROM sets WHERE id = ?", (set_id,))
        await db.commit()
    return "deleted", row


async def delete_block(block_id: int) -> None:
    async with _write_lock:
        await conn().execute("DELETE FROM block_exercises WHERE block_id = ?", (block_id,))
        await conn().execute("DELETE FROM workout_blocks WHERE id = ?", (block_id,))
        await conn().commit()


async def delete_block_and_sets(block_id: int) -> None:
    """Drop a block along with every set it holds — "remove this exercise from
    a past workout entirely". delete_block on its own assumes the block is
    already empty (every existing caller empties it first); this is for the
    one case where it isn't.

    Same rollback rule as discard_workout: a partial delete left uncommitted
    would ride in on the next unrelated commit on this connection and leave
    the block gutted without actually being gone. Same set_write_attempts FK
    too — _delete_set_write_attempts clears the idempotency rows before the
    sets they point at are deleted.
    """
    async with _write_lock:
        db = conn()
        try:
            await _delete_set_write_attempts(db, "block_id = ?", (block_id,))
            await db.execute("DELETE FROM sets WHERE block_id = ?", (block_id,))
            await db.execute("DELETE FROM block_exercises WHERE block_id = ?", (block_id,))
            await db.execute("DELETE FROM workout_blocks WHERE id = ?", (block_id,))
            await db.commit()
        except Exception:
            await db.rollback()
            raise


async def remove_exercise_from_workout(workout_id: int, exercise_id: int) -> int:
    """Убрать упражнение из тренировки целиком: все его подходы и его строки
    `block_exercises` во ВСЕХ блоках тренировки, а сам блок — только если в нём
    после этого не осталось ни упражнений, ни подходов. Возвращает, сколько
    строк `block_exercises` снято (0 — упражнения в тренировке уже нет:
    повтор после оборванного ответа).

    Не delete_block_and_sets по первому найденному блоку, по двум причинам:

    - блок с несколькими упражнениями (старые данные, импорт) —
      delete_block_and_sets унёс бы вместе с ним и напарника. Здесь напарник
      остаётся со своими подходами, и блок остаётся валидным блоком из одного
      упражнения. Живой «суперсет» — вообще два отдельных одиночных блока (см.
      workout_plan), и блок напарника этот вызов не трогает вовсе;
    - у упражнения в одной тренировке бывает больше одного блока, и «убрать
      целиком» должно снести все, а не оставить хвост.

    Одной транзакцией под общим замком — та же причина, что у
    delete_block_and_sets: частичное удаление не должно доехать до базы
    следующим чужим commit'ом. Пустые блоки ДРУГИХ упражнений не трогает: в
    идущей тренировке пустой блок — это упражнение, открытое в боте, на
    котором человек сейчас стоит.
    """
    in_workout = "block_id IN (SELECT id FROM workout_blocks WHERE workout_id = ?)"
    async with _write_lock:
        database = conn()
        try:
            cur = await database.execute(
                f"SELECT DISTINCT block_id FROM block_exercises WHERE exercise_id = ? AND {in_workout}",
                (exercise_id, workout_id),
            )
            block_ids = [row["block_id"] for row in await cur.fetchall()]
            if not block_ids:
                return 0
            marks = ",".join("?" * len(block_ids))
            where = f"exercise_id = ? AND block_id IN ({marks})"
            params = (exercise_id, *block_ids)
            await _delete_set_write_attempts(database, where, params)
            await database.execute(f"DELETE FROM sets WHERE {where}", params)
            cur = await database.execute(f"DELETE FROM block_exercises WHERE {where}", params)
            removed = cur.rowcount
            # Заметка привязана к паре (тренировка, упражнение): без чистки
            # она всплыла бы у того же упражнения, добавленного в эту
            # тренировку заново, — хотя его «целиком» убрали.
            await database.execute(
                "DELETE FROM exercise_notes WHERE workout_id = ? AND exercise_id = ?",
                (workout_id, exercise_id),
            )
            await database.execute(
                f"DELETE FROM workout_blocks WHERE id IN ({marks}) "
                "AND NOT EXISTS (SELECT 1 FROM block_exercises be WHERE be.block_id = workout_blocks.id) "
                "AND NOT EXISTS (SELECT 1 FROM sets s WHERE s.block_id = workout_blocks.id)",
                tuple(block_ids),
            )
            await database.commit()
            return removed
        except Exception:
            await database.rollback()
            raise


async def list_sets_for_block(block_id: int) -> list[aiosqlite.Row]:
    cur = await conn().execute(
        "SELECT * FROM sets WHERE block_id = ? ORDER BY round_index, order_in_round, id",
        (block_id,),
    )
    return await cur.fetchall()


async def delete_empty_blocks(workout_id: int, keep_block_id: Optional[int] = None) -> None:
    """Drop blocks that never got a set logged — an exercise added mid-workout
    and then abandoned shouldn't linger as a "подходов нет" placeholder in the
    finished summary/history. keep_block_id skips one block even if it's empty —
    used while the user is actively looking at it (e.g. just deleted its last set)."""
    for block in await list_blocks_for_workout(workout_id):
        if block["id"] == keep_block_id:
            continue
        await _delete_block_if_empty(block["id"])


async def _delete_block_if_empty(block_id: int) -> bool:
    """Удалить блок, только если подходов в нём нет — проверка и удаление
    одним шагом под `_write_lock`.

    Раньше проверка шла отдельно, до блокировки: 10.11.2026 атлет удалил подход
    (чистка пустых блоков после правки), а в ту же секунду приложение записало
    подход строкой в другой блок той же тренировки. Подход лёг между «блок
    пуст» и `DELETE`, и удаление упало `FOREIGN KEY constraint failed` на
    `sets`. Теперь подход, успевший лечь, просто оставляет блок на месте."""
    async with _write_lock:
        db = conn()
        try:
            cur = await db.execute("SELECT 1 FROM sets WHERE block_id = ? LIMIT 1", (block_id,))
            if await cur.fetchone() is not None:
                return False
            await db.execute("DELETE FROM block_exercises WHERE block_id = ?", (block_id,))
            await db.execute("DELETE FROM workout_blocks WHERE id = ?", (block_id,))
            await db.commit()
            return True
        except Exception:
            await db.rollback()
            raise


async def get_set(set_id: int) -> Optional[aiosqlite.Row]:
    cur = await conn().execute("SELECT * FROM sets WHERE id = ?", (set_id,))
    return await cur.fetchone()


async def get_set_owner(set_id: int) -> Optional[int]:
    cur = await conn().execute(
        "SELECT w.user_id FROM sets s "
        "JOIN workout_blocks b ON b.id = s.block_id "
        "JOIN workouts w ON w.id = b.workout_id "
        "WHERE s.id = ?",
        (set_id,),
    )
    row = await cur.fetchone()
    return row["user_id"] if row else None


async def update_cardio_set(
    set_id: int, duration_sec: int, distance_m: Optional[float]
) -> None:
    """Правка кардио-подхода: время и дистанция (вес и повторы остаются 0)."""
    async with _write_lock:
        await conn().execute(
            "UPDATE sets SET weight = 0, reps = 0, rpe = NULL, load_weight = NULL, "
            "duration_sec = ?, distance_m = ? WHERE id = ?",
            (duration_sec, distance_m, set_id),
        )
        await conn().commit()


async def update_set(set_id: int, weight: float, reps: int, rpe: Optional[float] = None) -> None:
    cur = await conn().execute(
        "SELECT s.exercise_id, w.started_at FROM sets s "
        "JOIN workout_blocks b ON b.id = s.block_id "
        "JOIN workouts w ON w.id = b.workout_id WHERE s.id = ?",
        (set_id,),
    )
    row = await cur.fetchone()
    # Снимок нагрузки пересчитываем вместе с весом: иначе правка «80 → 85» у
    # подтягиваний с поясом оставила бы старую сумму. Вес тела при этом берётся
    # на дату той тренировки, а не сегодняшний: правка подхода из марта не должна
    # приезжать с июньским весом.
    load_weight = (
        await _load_weight_for(row["exercise_id"], weight, row["started_at"]) if row else None
    )
    async with _write_lock:
        await conn().execute(
            "UPDATE sets SET weight = ?, reps = ?, rpe = ?, load_weight = ? WHERE id = ?",
            (weight, reps, rpe, load_weight, set_id),
        )
        await conn().commit()


async def delete_set(set_id: int) -> None:
    async with _write_lock:
        db = conn()
        # Тот же FK, что в discard_workout: подход, записанный приложением с
        # idempotency_key, оставляет строку в set_write_attempts, и без её
        # чистки DELETE FROM sets падает constraint'ом.
        await _delete_set_write_attempts(db, "id = ?", (set_id,))
        await db.execute("DELETE FROM sets WHERE id = ?", (set_id,))
        await db.commit()


async def last_exercise_session_started_at(exercise_id: int) -> Optional[str]:
    """`started_at` последней законченной тренировки с подходами этого
    упражнения — та же сессия, что «Прошлый раз» (list_sets_for_exercise).
    По нему цель узнаёт долгую паузу (progression_data.layoff_days)."""
    cur = await conn().execute(
        "SELECT MAX(w.started_at) FROM sets s "
        "JOIN workout_blocks b ON b.id = s.block_id "
        "JOIN workouts w ON w.id = b.workout_id "
        "WHERE s.exercise_id = ? AND w.status = 'finished'",
        (exercise_id,),
    )
    row = await cur.fetchone()
    return row[0] if row else None


async def list_sets_for_exercise(exercise_id: int, exclude_workout_id: Optional[int] = None) -> list[aiosqlite.Row]:
    """All sets for an exercise across finished workouts, oldest first."""
    sql = (
        "SELECT s.*, w.id AS workout_id, w.started_at FROM sets s "
        "JOIN workout_blocks b ON b.id = s.block_id "
        "JOIN workouts w ON w.id = b.workout_id "
        "WHERE s.exercise_id = ? AND w.status = 'finished'"
    )
    params: list[Any] = [exercise_id]
    if exclude_workout_id is not None:
        sql += " AND w.id != ?"
        params.append(exclude_workout_id)
    sql += " ORDER BY w.started_at, s.id"
    cur = await conn().execute(sql, params)
    return await cur.fetchall()


def _placeholders(values) -> str:
    return ",".join("?" * len(values))


async def list_block_exercises_for_workout(workout_id: int) -> list[aiosqlite.Row]:
    """get_block_exercises для всех блоков тренировки разом — тот же `be.*,
    e.display_name`, в порядке блока и order_in_block. Карточка и JSON
    тренировки раньше ходили за этим по запросу на блок (и дважды за ответ)."""
    cur = await conn().execute(
        "SELECT be.*, e.display_name FROM block_exercises be "
        "JOIN exercises e ON e.id = be.exercise_id "
        "JOIN workout_blocks b ON b.id = be.block_id "
        "WHERE b.workout_id = ? ORDER BY be.block_id, be.order_in_block, be.id",
        (workout_id,),
    )
    return await cur.fetchall()


async def list_sets_for_workout(workout_id: int) -> list[aiosqlite.Row]:
    """list_sets_for_block для всех блоков тренировки разом: `s.*`, внутри
    блока — тем же порядком (round_index, order_in_round, id)."""
    cur = await conn().execute(
        "SELECT s.* FROM sets s JOIN workout_blocks b ON b.id = s.block_id "
        "WHERE b.workout_id = ? ORDER BY s.block_id, s.round_index, s.order_in_round, s.id",
        (workout_id,),
    )
    return await cur.fetchall()


async def get_workout_exercise_notes(workout_id: int) -> dict[int, str]:
    """{exercise_id: note} всей тренировки — get_workout_exercise_note одним запросом."""
    cur = await conn().execute(
        "SELECT exercise_id, note FROM exercise_notes WHERE workout_id = ?", (workout_id,)
    )
    return {r["exercise_id"]: r["note"] for r in await cur.fetchall()}


async def get_exercises_by_ids(exercise_ids) -> dict[int, aiosqlite.Row]:
    """get_exercise пачкой: {id: строка} — пропавших id в словаре просто нет."""
    ids = sorted(set(exercise_ids))
    if not ids:
        return {}
    cur = await conn().execute(
        f"SELECT * FROM exercises WHERE id IN ({_placeholders(ids)})", ids
    )
    return {r["id"]: r for r in await cur.fetchall()}


async def get_muscle_groups_by_ids(group_ids) -> dict[int, aiosqlite.Row]:
    """get_muscle_group пачкой: {id: строка} — пропавших id в словаре просто нет."""
    ids = sorted({g for g in group_ids if g is not None})
    if not ids:
        return {}
    cur = await conn().execute(
        f"SELECT * FROM muscle_groups WHERE id IN ({_placeholders(ids)})", ids
    )
    return {r["id"]: r for r in await cur.fetchall()}


async def list_prior_sets_for_exercises(
    exercise_ids, exclude_workout_id: int, before: str, last_session_only: bool = False
) -> list[aiosqlite.Row]:
    """list_sets_for_exercise для нескольких упражнений разом, уже обрезанный
    `started_at < before` в SQL (раньше — вся история и фильтр в Python).
    Строки те же (`s.*, workout_id, started_at`), внутри упражнения — тем же
    порядком (started_at, s.id).

    last_session_only: оставить только подходы с самым поздним started_at до
    `before` — всё, что нужно «прошлой» без строки рекорда. Если на этот
    момент пришлись две тренировки, отдаются обе: какая из них «последняя»,
    решает тот же group_sets_by_session, что и на полной выборке.
    """
    ids = sorted(set(exercise_ids))
    if not ids:
        return []
    prior = (
        "SELECT s.*, w.id AS workout_id, w.started_at FROM sets s "
        "JOIN workout_blocks b ON b.id = s.block_id "
        "JOIN workouts w ON w.id = b.workout_id "
        f"WHERE s.exercise_id IN ({_placeholders(ids)}) AND w.status = 'finished' "
        "AND w.id != ? AND w.started_at < ?"
    )
    params: list[Any] = [*ids, exclude_workout_id, before]
    if last_session_only:
        sql = (
            f"WITH prior AS ({prior}) SELECT p.* FROM prior p "
            "WHERE p.started_at = (SELECT MAX(q.started_at) FROM prior q "
            "WHERE q.exercise_id = p.exercise_id) "
            "ORDER BY p.exercise_id, p.started_at, p.id"
        )
    else:
        sql = prior + " ORDER BY s.exercise_id, w.started_at, s.id"
    cur = await conn().execute(sql, params)
    return await cur.fetchall()


async def list_finished_workout_set_spans(user_id: int) -> list[aiosqlite.Row]:
    """id/started_at/finished_at каждой законченной тренировки и её
    (first_at, last_at) — get_workout_set_span(before=finished_at) всем
    тренировкам разом, для самой долгой тренировки в зале славы. first_at
    NULL — подходов (до finished_at) нет."""
    cur = await conn().execute(
        "SELECT w.id, w.started_at, w.finished_at, "
        "       MIN(s.created_at) AS first_at, MAX(s.created_at) AS last_at "
        "FROM workouts w "
        "LEFT JOIN workout_blocks b ON b.workout_id = w.id "
        "LEFT JOIN sets s ON s.block_id = b.id "
        "  AND (w.finished_at IS NULL OR s.created_at <= w.finished_at) "
        "WHERE w.user_id = ? AND w.status = 'finished' "
        "GROUP BY w.id ORDER BY w.started_at",
        (user_id,),
    )
    return await cur.fetchall()


async def list_all_sets_by_exercise(user_id: int) -> list[aiosqlite.Row]:
    """Every set this user has logged across finished workouts, oldest first,
    carrying its exercise's display name.

    One query for the whole hall-of-fame screen: computing it per exercise means
    a DB round-trip per exercise the user has ever created, which on a long-lived
    account is slow enough for the tapped button's callback to time out.
    """
    cur = await conn().execute(
        f"SELECT {LOAD_WEIGHT_SQL} AS weight, s.reps, s.rpe, e.id AS exercise_id, e.display_name, "
        "       w.id AS workout_id, w.started_at "
        "FROM sets s "
        "JOIN workout_blocks b ON b.id = s.block_id "
        "JOIN workouts w ON w.id = b.workout_id "
        "JOIN exercises e ON e.id = s.exercise_id "
        f"WHERE w.user_id = ? AND w.status = 'finished' AND {STRENGTH_SET_SQL} "
        "  AND e.is_archived = 0 AND e.is_template = 0 "
        "ORDER BY e.id, w.started_at, s.id",
        (user_id,),
    )
    return await cur.fetchall()


async def list_all_sets_by_exercise_deduped(user_id: int) -> list[aiosqlite.Row]:
    """То же, что `list_all_sets_by_exercise`, но подходы, неотличимые друг от друга
    в пределах одной тренировки (одно упражнение, одна нагрузка, повторы и RPE),
    свёрнуты в одну строку — первую по id. В питон едет в разы меньше строк
    («3×5×100» три раза подряд — одна), а рекорды (hall_of_fame_data._top_lifts)
    выходят те же:

    * рекорд ищется строгим «больше», то есть повтор уже виденного подхода его
      никогда не двигает, а выигрывает первый из равных;
    * первый из равных — это строка с минимальным id среди неотличимых, и
      порядок строк (упражнение, started_at, id первого подхода) задаёт тот же
      порядок «кто раньше», что и у подходов целиком;
    * число подходов и тоннаж в зале славы отсюда не берутся (их считает
      `hall_of_fame_aggregates`).

    Свёртка внутри тренировки, а не по всей истории, чтобы не терять порядок
    между тренировками. Эталон точности — tests/test_audit_performance.py::test_top_lifts_identical_to_the_full_history_version.
    """
    cur = await conn().execute(
        f"SELECT {LOAD_WEIGHT_SQL} AS weight, s.reps, s.rpe, e.id AS exercise_id, e.display_name, "
        "       w.id AS workout_id, w.started_at, MIN(s.id) AS first_set_id "
        "FROM sets s "
        "JOIN workout_blocks b ON b.id = s.block_id "
        "JOIN workouts w ON w.id = b.workout_id "
        "JOIN exercises e ON e.id = s.exercise_id "
        f"WHERE w.user_id = ? AND w.status = 'finished' AND {STRENGTH_SET_SQL} "
        "  AND e.is_archived = 0 AND e.is_template = 0 "
        f"GROUP BY e.id, w.id, {LOAD_WEIGHT_SQL}, s.reps, s.rpe "
        "ORDER BY e.id, w.started_at, first_set_id",
        (user_id,),
    )
    return await cur.fetchall()


async def exercise_identities_with_sessions(user_id: int) -> dict[int, tuple[Optional[str], int]]:
    """id упражнения → (идентичность каталога `original_name`, сколько
    законченных тренировок в нём есть хоть один подход).

    Для шапки экрана «🏆 Достижения» (hall_of_fame_data.headline_lifts): по
    идентичности узнаются базовые движения, по числу тренировок — «самые
    частые», если базовых у атлета нет. Тот же фильтр, что у
    `list_all_sets_by_exercise_deduped`, — чтобы в выборку не попало
    упражнение, которого нет среди рекордов.
    """
    cur = await conn().execute(
        "SELECT e.id AS exercise_id, e.original_name, COUNT(DISTINCT w.id) AS sessions "
        "FROM sets s "
        "JOIN workout_blocks b ON b.id = s.block_id "
        "JOIN workouts w ON w.id = b.workout_id "
        "JOIN exercises e ON e.id = s.exercise_id "
        "WHERE w.user_id = ? AND w.status = 'finished' "
        "  AND e.is_archived = 0 AND e.is_template = 0 "
        "GROUP BY e.id",
        (user_id,),
    )
    return {r["exercise_id"]: (r["original_name"], r["sessions"]) for r in await cur.fetchall()}


async def list_sets_by_exercise_since(user_id: int, since: str) -> list[aiosqlite.Row]:
    """Подходы за последние недели, по всем упражнениям сразу, старые первыми —
    с именем упражнения, группой и RPE.

    Одним запросом, а не по упражнению: разбор застоя смотрит ВСЕ упражнения
    (ai_trainer._stalled_lifts), а раунд инструментов у хода один, и тридцать
    round-trip'ов внутри него — то же самое, что и на экране зала славы (см.
    list_all_sets_by_exercise), только под таймаутом ответа тренера.

    RPE тут есть, в отличие от list_all_sets_by_exercise: «стоит на RPE 6-7»
    (недогруз) и «стоит на 9-10» (усталость или техника) — разные диагнозы, и
    без этой колонки они неразличимы.
    """
    cur = await conn().execute(
        f"SELECT {LOAD_WEIGHT_SQL} AS weight, s.reps, s.rpe, e.id AS exercise_id, "
        "       e.display_name, g.name AS group_name, w.id AS workout_id, w.started_at "
        "FROM sets s "
        "JOIN workout_blocks b ON b.id = s.block_id "
        "JOIN workouts w ON w.id = b.workout_id "
        "JOIN exercises e ON e.id = s.exercise_id "
        "LEFT JOIN muscle_groups g ON g.id = e.primary_group_id "
        f"WHERE w.user_id = ? AND w.status = 'finished' AND w.started_at >= ? AND {STRENGTH_SET_SQL} "
        "  AND e.is_archived = 0 AND e.is_template = 0 "
        "ORDER BY e.id, w.started_at, s.id",
        (user_id, since),
    )
    return await cur.fetchall()


async def list_sets_for_coach(
    user_id: int, since: str, *, include_archived: bool = False
) -> list[aiosqlite.Row]:
    """Подходы за окно для карточек движений и отчёта о балансе
    (coach_facts): и записанный вес (`logged_weight` — «+10» на подтягиваниях,
    0 — вес тела), и нагрузка (`weight`, LOAD_WEIGHT_SQL) — показ по первому,
    арифметика по второй. Плюс идентичность шаблона и режим веса тела.

    Архивные — только по просьбе: объём, сделанный упражнением, которое потом
    убрали, всё равно был объёмом (отчёт о балансе), а карточку заброшенному
    движению рисовать незачем.
    """
    archived = "" if include_archived else " AND e.is_archived = 0"
    cur = await conn().execute(
        f"SELECT s.weight AS logged_weight, {LOAD_WEIGHT_SQL} AS weight, s.reps, s.rpe, "
        "       e.id AS exercise_id, e.display_name, e.original_name, e.bodyweight_load, "
        "       g.name AS group_name, w.id AS workout_id, w.started_at "
        "FROM sets s "
        "JOIN workout_blocks b ON b.id = s.block_id "
        "JOIN workouts w ON w.id = b.workout_id "
        "JOIN exercises e ON e.id = s.exercise_id "
        "LEFT JOIN muscle_groups g ON g.id = e.primary_group_id "
        f"WHERE w.user_id = ? AND w.status = 'finished' AND w.started_at >= ? AND {STRENGTH_SET_SQL} "
        f"  AND e.is_template = 0{archived} "
        "ORDER BY e.id, w.started_at, w.id, s.id",
        (user_id, since),
    )
    return await cur.fetchall()


async def list_notes_for_coach(user_id: int, since: str) -> list[aiosqlite.Row]:
    """Заметки за окно — к тренировке (exercise_id NULL) и к упражнению в
    тренировке, старые первыми. Из них coach_facts берёт только упоминания
    боли, сна и болезни."""
    cur = await conn().execute(
        "SELECT w.id AS workout_id, w.started_at, NULL AS exercise_id, w.note AS note "
        "FROM workouts w WHERE w.user_id = ? AND w.status = 'finished' "
        "  AND w.started_at >= ? AND w.note IS NOT NULL AND TRIM(w.note) != '' "
        "UNION ALL "
        "SELECT w.id, w.started_at, n.exercise_id, n.note FROM exercise_notes n "
        "JOIN workouts w ON w.id = n.workout_id "
        "WHERE w.user_id = ? AND w.status = 'finished' AND w.started_at >= ? "
        "  AND TRIM(n.note) != '' "
        "ORDER BY 2",
        (user_id, since, user_id, since),
    )
    return await cur.fetchall()


async def list_program_sessions_since(user_id: int, since: str) -> list[aiosqlite.Row]:
    """Завершённые тренировки за окно, начатые с дня программы: программа,
    её имя и число дней в ней, день, дата. Для «план против факта» в отчёте о
    балансе (coach_facts.balance_report)."""
    cur = await conn().execute(
        "SELECT p.id AS program_id, p.name AS program_name, r.id AS routine_id, "
        "       r.name AS day_name, w.started_at, "
        "       (SELECT COUNT(*) FROM routines rr WHERE rr.program_id = p.id) AS day_count "
        "FROM workouts w "
        "JOIN routines r ON r.id = w.routine_id "
        "JOIN programs p ON p.id = r.program_id "
        "WHERE w.user_id = ? AND w.status = 'finished' AND w.started_at >= ? "
        "ORDER BY w.started_at",
        (user_id, since),
    )
    return await cur.fetchall()


async def list_sets_for_workout_exercise(workout_id: int, exercise_id: int) -> list[aiosqlite.Row]:
    """Every set of one exercise in one workout, in the order the tracker shows
    them.

    Block order comes first because `round_index` restarts per block (see
    `append_set`): an exercise logged, closed and reopened has two blocks whose
    rounds both count from 1, so ordering by round alone would interleave them
    — 1st set of block 2 between the 1st and 2nd of block 1. view_builder
    merges blocks in `order_index` order, and anything indexing into this list
    by what the user sees (editing "2: 100 8", carry-forward's "last set")
    has to agree with it.
    """
    cur = await conn().execute(
        "SELECT s.* FROM sets s "
        "JOIN workout_blocks b ON b.id = s.block_id "
        "WHERE b.workout_id = ? AND s.exercise_id = ? "
        "ORDER BY b.order_index, s.round_index, s.order_in_round, s.id",
        (workout_id, exercise_id),
    )
    return await cur.fetchall()


async def list_opened_exercise_ids_for_workout(workout_id: int) -> list[int]:
    """Упражнения, которые в этой тренировке уже открывали, — включая те, где
    ещё нет ни одного подхода.

    Отличается от `list_exercise_ids_for_workout` ровно этим: та считает по
    подходам, и упражнение, открытое минуту назад и ещё не записанное, для неё
    не существует. Там, где вопрос звучит «что ещё осталось из плана», это
    ошибка — открытое упражнение возвращалось в очередь как несделанное.
    """
    cur = await conn().execute(
        "SELECT DISTINCT be.exercise_id FROM block_exercises be "
        "JOIN workout_blocks b ON b.id = be.block_id WHERE b.workout_id = ?",
        (workout_id,),
    )
    rows = await cur.fetchall()
    return [r["exercise_id"] for r in rows]


async def list_exercise_ids_for_workout(workout_id: int) -> list[int]:
    cur = await conn().execute(
        "SELECT DISTINCT s.exercise_id FROM sets s "
        "JOIN workout_blocks b ON b.id = s.block_id WHERE b.workout_id = ?",
        (workout_id,),
    )
    rows = await cur.fetchall()
    return [r["exercise_id"] for r in rows]


async def get_workout_set_span(
    workout_id: int, before: Optional[str] = None
) -> Optional[tuple[str, str]]:
    """(first_set_created_at, last_set_created_at) for a workout, or None if it has no sets.

    `before` excludes sets created at or after that moment — used to keep a set
    added through the post-finish editor (see view_builder.workout_duration_seconds)
    from stretching the span past the workout's own finished_at.
    """
    if before is None:
        cur = await conn().execute(
            "SELECT MIN(s.created_at) AS first_at, MAX(s.created_at) AS last_at FROM sets s "
            "JOIN workout_blocks b ON b.id = s.block_id WHERE b.workout_id = ?",
            (workout_id,),
        )
    else:
        cur = await conn().execute(
            "SELECT MIN(s.created_at) AS first_at, MAX(s.created_at) AS last_at FROM sets s "
            "JOIN workout_blocks b ON b.id = s.block_id WHERE b.workout_id = ? AND s.created_at <= ?",
            (workout_id, before),
        )
    row = await cur.fetchone()
    if row is None or row["first_at"] is None:
        return None
    return row["first_at"], row["last_at"]


async def find_last_finished_workout_with_exercise(user_id: int, exercise_id: int) -> Optional[int]:
    """Most recent finished workout that included this exercise, if any."""
    cur = await conn().execute(
        "SELECT wb.workout_id FROM block_exercises be "
        "JOIN workout_blocks wb ON wb.id = be.block_id "
        "JOIN workouts w ON w.id = wb.workout_id "
        "WHERE be.exercise_id = ? AND w.user_id = ? AND w.status = 'finished' "
        "ORDER BY w.started_at DESC LIMIT 1",
        (exercise_id, user_id),
    )
    row = await cur.fetchone()
    return row["workout_id"] if row else None


async def get_next_exercise_in_workout(workout_id: int, exercise_id: int) -> Optional[aiosqlite.Row]:
    """The exercise from the block right after `exercise_id`'s block, by block creation order.

    Blocks are created in the order exercises were picked during the workout
    (see create_block), so the next block's exercise is what the user did
    right after this one last time.
    """
    blocks = await list_blocks_for_workout(workout_id)
    after_order = None
    for block in blocks:
        block_exercises = await get_block_exercises(block["id"])
        if any(be["exercise_id"] == exercise_id for be in block_exercises):
            after_order = block["order_index"]
    if after_order is None:
        return None
    for block in blocks:
        if block["order_index"] <= after_order:
            continue
        block_exercises = await get_block_exercises(block["id"])
        if block_exercises:
            return block_exercises[0]
    return None


# ---------- routines (saved workout templates / splits) ----------

async def create_shared_item(owner_id: int, kind: str, payload: str) -> str:
    """Store a share snapshot and return its unguessable token."""
    token = secrets.token_urlsafe(8)
    async with _write_lock:
        await conn().execute(
            "INSERT INTO shared_items (token, owner_id, kind, payload, created_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (token, owner_id, kind, payload, now_iso()),
        )
        await conn().commit()
    return token


async def get_shared_item(token: str) -> Optional[aiosqlite.Row]:
    cur = await conn().execute("SELECT * FROM shared_items WHERE token = ?", (token,))
    return await cur.fetchone()


async def list_shared_items_by_owner(owner_id: int) -> list[aiosqlite.Row]:
    """Действующие визитки владельца, новые сверху. Отзыв — это удаление строки
    (delete_shared_item), так что отозванных здесь нет по построению."""
    cur = await conn().execute(
        "SELECT * FROM shared_items WHERE owner_id = ? ORDER BY created_at DESC, rowid DESC",
        (owner_id,),
    )
    return await cur.fetchall()


async def mark_shared_item_taken(token: str) -> None:
    async with _write_lock:
        await conn().execute(
            "UPDATE shared_items SET taken_count = taken_count + 1 WHERE token = ?", (token,)
        )
        await conn().commit()


async def delete_shared_item(token: str, owner_id: int) -> bool:
    """Отозвать визитку. Ссылка была вечной и неотзываемой: отдал программу —
    и обратно уже никак. True, если удалили (и это была визитка владельца)."""
    async with _write_lock:
        cur = await conn().execute(
            "DELETE FROM shared_items WHERE token = ? AND owner_id = ?", (token, owner_id)
        )
        await conn().commit()
        return cur.rowcount > 0


async def delete_shared_items_older_than(cutoff_iso: str) -> int:
    """Прополка `shared_items`: таблица только росла, ничто её не чистило."""
    async with _write_lock:
        cur = await conn().execute(
            "DELETE FROM shared_items WHERE created_at < ?", (cutoff_iso,)
        )
        await conn().commit()
        return cur.rowcount


# ---------- MCP access tokens (см. mcp_server.py) ----------

async def issue_mcp_token(user_id: int) -> str:
    """Выдать пользователю новый токен доступа по MCP, погасив прежний.

    Перевыпуск и есть отзыв: старый токен удаляется той же транзакцией, поэтому
    «я вставил его не туда» лечится одной кнопкой, а не походом в базу. 32 байта
    энтропии (против 8 у визитки-снапшота): визитка отдаёт один снимок, который
    владелец и так собирался показать, а этот токен открывает всю историю
    тренировок целиком и живёт, пока его не отозвали.
    """
    token = secrets.token_urlsafe(32)
    async with _write_lock:
        await conn().execute("DELETE FROM mcp_tokens WHERE user_id = ?", (user_id,))
        await conn().execute(
            "INSERT INTO mcp_tokens (token, user_id, created_at) VALUES (?, ?, ?)",
            (token, user_id, now_iso()),
        )
        await conn().commit()
    return token


async def get_mcp_token(user_id: int) -> Optional[aiosqlite.Row]:
    cur = await conn().execute("SELECT * FROM mcp_tokens WHERE user_id = ?", (user_id,))
    return await cur.fetchone()


async def revoke_mcp_token(user_id: int) -> bool:
    """True, если токен был и его удалили."""
    async with _write_lock:
        cur = await conn().execute("DELETE FROM mcp_tokens WHERE user_id = ?", (user_id,))
        await conn().commit()
        return cur.rowcount > 0


async def resolve_mcp_token(token: str) -> Optional[int]:
    """Токен → telegram_id владельца, или None. Обновляет отметку последнего
    использования (её показывает экран /mcp — по ней и видно чужие обращения).

    Пустой токен отсекается до запроса: `WHERE token = ''` ничего не найдёт и
    сейчас, но полагаться на это в проверке доступа не стоит.
    """
    if not token:
        return None
    cur = await conn().execute("SELECT user_id FROM mcp_tokens WHERE token = ?", (token,))
    row = await cur.fetchone()
    if row is None:
        return None
    async with _write_lock:
        await conn().execute(
            "UPDATE mcp_tokens SET last_used_at = ? WHERE token = ?", (now_iso(), token)
        )
        await conn().commit()
    return row["user_id"]


# ---------- API-токены iOS-клиента (см. api_v1.py) ----------
#
# Отдельная таблица от mcp_tokens: это разные клиенты одного человека, и
# перевыпуск одного не должен гасить другой — иначе получить новый MCP-токен
# разлогинивало бы телефон, и наоборот.

# Кэш «токен → владелец» для /v1. Каждый запрос приложения начинается с
# resolve_api_token, и раньше это был SELECT плюс UPDATE last_used_at с commit
# под _write_lock — то есть КАЖДЫЙ GET вставал в одну очередь со всей записью
# бота и платил за fsync. Инстанс один (amvera.yaml), так что кэш в памяти
# процесса видит все отзывы: их точки перечислены в _forget_api_tokens, и
# каждая, что удаляет строку api_tokens или меняет её владельца, обязана её
# звать. TTL короткий не ради отзыва (отзыв гасит кэш сразу), а как страховка
# на случай, если новая такая точка когда-нибудь забудет это сделать.
API_TOKEN_CACHE_TTL_SECONDS = 60.0
# last_used_at — «когда телефон последний раз ходил», точность до минут ему не
# нужна; писать его на каждый запрос значило бы commit на каждый запрос.
API_TOKEN_TOUCH_INTERVAL = dt.timedelta(minutes=10)
_api_token_cache: dict[str, tuple[int, float]] = {}
# Поколение кэша: растёт на каждом сбросе. Запрос, начавший читать базу ДО
# отзыва, а закончивший ПОСЛЕ, иначе положил бы в только что очищенный кэш уже
# отозванный токен, и тот прожил бы ещё целый TTL.
_api_token_generation = 0


def _forget_api_tokens() -> None:
    """Сбросить кэш токенов /v1 целиком. Зовут все, кто удаляет строки
    api_tokens или переписывает их владельца: issue_api_token (подрезка сверх
    MAX_API_TOKENS_PER_USER), revoke_api_token, revoke_single_api_token,
    wipe_user_account (удаление аккаунта),
    link_telegram_to_app_account (слияние переносит токен на другой id), а
    также init_db/close_db. Целиком, а не по одному токену: отзыв редок, а
    промах стоит один SELECT."""
    global _api_token_generation
    _api_token_generation += 1
    _api_token_cache.clear()


def _api_token_touch_due(last_used_at: Optional[str]) -> bool:
    if not last_used_at:
        return True
    try:
        last = dt.datetime.fromisoformat(last_used_at)
    except ValueError:
        return True
    return _utc_now() - last >= API_TOKEN_TOUCH_INTERVAL


# Сколько живых токенов /v1 держим на человека. Токен — это устройство
# (телефон, планшет, переустановка приложения), и раньше он был один: вход на
# втором устройстве молча выкидывал из первого. Но и без потолка нельзя —
# каждый вход (переустановка, App Review под демо-аккаунтом) добавляет строку,
# и таблица росла бы вечно. Десять — с запасом на все устройства одного
# человека; сверх — гасятся те, что дольше всех не ходили.
MAX_API_TOKENS_PER_USER = 10


async def issue_api_token(user_id: int) -> str:
    """Выдать iOS-клиенту новый токен доступа. Прежние токены этого человека
    НЕ гасятся (в отличие от issue_mcp_token): у каждого устройства свой, и
    вход на втором не разлогинивает первое. Сверх MAX_API_TOKENS_PER_USER
    удаляются те, что дольше всех не ходили (last_used_at, а у ни разу не
    ходившего — created_at): живой телефон не должен вылететь из-за пачки
    переустановок на другом."""
    token = secrets.token_urlsafe(32)
    async with _write_lock:
        try:
            await conn().execute(
                "INSERT INTO api_tokens (token, user_id, created_at) VALUES (?, ?, ?)",
                (token, user_id, now_iso()),
            )
            # Первый вход в приложение — с этого момента пуши копятся и в
            # «Уведомлениях» (inbox.py). Повторный вход отметку не двигает.
            await conn().execute(
                "UPDATE users SET app_since = ? WHERE telegram_id = ? AND app_since IS NULL",
                (now_iso(), user_id),
            )
            await conn().execute(
                "DELETE FROM api_tokens WHERE user_id = ? AND token NOT IN ("
                "SELECT token FROM api_tokens WHERE user_id = ? "
                "ORDER BY COALESCE(last_used_at, created_at) DESC, rowid DESC LIMIT ?)",
                (user_id, user_id, MAX_API_TOKENS_PER_USER),
            )
            await conn().commit()
        finally:
            _forget_api_tokens()
    return token


async def revoke_api_token(user_id: int) -> bool:
    """Погасить ВСЕ токены /v1 человека. True, если хоть один был."""
    async with _write_lock:
        try:
            cur = await conn().execute("DELETE FROM api_tokens WHERE user_id = ?", (user_id,))
            await conn().commit()
        finally:
            _forget_api_tokens()
        return cur.rowcount > 0


async def revoke_single_api_token(token: str) -> bool:
    """Погасить один токен — выход на этом устройстве (POST /v1/auth/logout),
    остальные устройства человека остаются в аккаунте. True, если такой
    токен был."""
    if not token:
        return False
    async with _write_lock:
        try:
            cur = await conn().execute("DELETE FROM api_tokens WHERE token = ?", (token,))
            await conn().commit()
        finally:
            _forget_api_tokens()
        return cur.rowcount > 0


async def resolve_api_token(token: str) -> Optional[int]:
    """Токен → telegram_id владельца, или None.

    Сначала кэш в памяти (см. _api_token_cache): на попадании база не
    трогается вовсе. На промахе — SELECT, и отметка последнего использования
    пишется, только если она старше API_TOKEN_TOUCH_INTERVAL: иначе commit не
    нужен, и запрос не встаёт в очередь _write_lock. Неизвестный токен не
    кэшируется — только что выданный должен заработать с первого запроса.
    """
    if not token:
        return None
    now = time.monotonic()
    hit = _api_token_cache.get(token)
    if hit is not None:
        user_id, expires = hit
        if now < expires:
            return user_id
        _api_token_cache.pop(token, None)
    generation = _api_token_generation
    cur = await conn().execute(
        "SELECT user_id, last_used_at FROM api_tokens WHERE token = ?", (token,)
    )
    row = await cur.fetchone()
    if row is None:
        return None
    user_id = row["user_id"]
    if _api_token_touch_due(row["last_used_at"]):
        # Отметка «когда пользовались» — справочная. Не записалась (базу держит
        # Litestream дольше busy-таймаута) — запрос атлета всё равно проходит:
        # раньше он падал 500 ровно здесь, хотя токен уже проверен.
        try:
            async with _write_lock:
                await conn().execute(
                    "UPDATE api_tokens SET last_used_at = ? WHERE token = ?", (now_iso(), token)
                )
                await conn().commit()
        except sqlite3.OperationalError:
            logger.warning("api token touch skipped: database is busy", exc_info=True)
            with suppress(sqlite3.Error):
                await conn().rollback()
    if generation == _api_token_generation:
        _api_token_cache[token] = (user_id, now + API_TOKEN_CACHE_TTL_SECONDS)
    return user_id


# ---------- сторонние identity-провайдеры (Sign In with Apple) ----------
#
# Не вторая личность рядом с telegram_id — быстрая пересвязка уже существующего
# аккаунта. link_auth_identity вызывается ПОСЛЕ обычной привязки кодом бота,
# когда человек включает Face ID/Apple ID вместо кода; resolve_auth_identity —
# при следующих входах тем же Apple ID, без похода в бота за новым кодом.

async def link_auth_identity(
    user_id: int, provider: str, provider_user_id: str, email: Optional[str] = None
) -> None:
    """Привязать сторонний identity к уже известному user_id. ON CONFLICT —
    Apple ID может переехать на другой telegram-аккаунт (человек связал не тот
    код и пересвязался) — тогда переписываем владельца, а не плодим дубликаты
    по UNIQUE(provider, provider_user_id)."""
    async with _write_lock:
        await conn().execute(
            "INSERT INTO auth_identities (user_id, provider, provider_user_id, email, created_at) "
            "VALUES (?, ?, ?, ?, ?) "
            "ON CONFLICT(provider, provider_user_id) DO UPDATE SET "
            "user_id = excluded.user_id, "
            "email = COALESCE(excluded.email, auth_identities.email)",
            (user_id, provider, provider_user_id, email, now_iso()),
        )
        await conn().commit()


async def attach_apple_to_guest(
    guest_id: int, provider_user_id: str, email: Optional[str] = None
) -> bool:
    """Гость («Начать без аккаунта») входит с Apple, и этот Apple ID ещё ничей:
    личность ложится на ТОТ ЖЕ user_id, флаг гостя снимается — все записи
    гостя остаются на месте. Одна транзакция: личность без снятого флага (или
    наоборот) не остаётся ни при каком сбое.

    False — привязать нельзя: `guest_id` уже не гость (или его нет), либо этот
    Apple ID успели привязать к другому аккаунту параллельным запросом
    (обычный INSERT, а не upsert, как у link_auth_identity: чужого владельца
    здесь не переписываем никогда — вызывающий разберёт это как «Apple ID уже
    занят»)."""
    db = conn()
    async with _write_lock:
        try:
            cur = await db.execute(
                "UPDATE users SET is_guest = 0 WHERE telegram_id = ? AND is_guest = 1",
                (guest_id,),
            )
            if not cur.rowcount:
                await db.rollback()
                return False
            await db.execute(
                "INSERT INTO auth_identities (user_id, provider, provider_user_id, email, created_at) "
                "VALUES (?, 'apple', ?, ?, ?)",
                (guest_id, provider_user_id, email, now_iso()),
            )
            await db.commit()
            return True
        except sqlite3.IntegrityError:
            await db.rollback()
            return False
        except Exception:
            await db.rollback()
            raise


async def user_has_content_data(telegram_id: int) -> bool:
    """Есть ли у аккаунта содержательные данные (тренировка, своё упражнение,
    вес, еда, программа, разговор с тренером, значок…) — тот же список, что
    держит слияние аккаунтов (_MERGE_CONTENT_TABLES). Гость без них — пустой:
    его можно снести молча, когда он входит в уже существующий Apple-аккаунт."""
    return await _has_content_data(telegram_id)


async def resolve_auth_identity(provider: str, provider_user_id: str) -> Optional[int]:
    """provider_user_id (Apple: "sub" из identity token) → user_id, если эта
    личность уже привязана к чьему-то аккаунту, иначе None — тогда клиент
    должен предложить обычную привязку кодом бота."""
    cur = await conn().execute(
        "SELECT user_id FROM auth_identities WHERE provider = ? AND provider_user_id = ?",
        (provider, provider_user_id),
    )
    row = await cur.fetchone()
    return row["user_id"] if row else None


async def set_auth_identity_tokens(
    provider: str,
    provider_user_id: str,
    refresh_token: Optional[str],
    access_token: Optional[str],
) -> None:
    """Запомнить токены провайдера у уже привязанной личности (Apple: ответ
    /auth/token на код авторизации). Пишется только свежая пара целиком:
    новый вход выдаёт новый refresh_token, и отзывать при удалении надо его,
    а не тот, что остался от прошлого входа."""
    async with _write_lock:
        await conn().execute(
            "UPDATE auth_identities SET refresh_token = ?, access_token = ?, "
            "tokens_updated_at = ? WHERE provider = ? AND provider_user_id = ?",
            (refresh_token, access_token, now_iso(), provider, provider_user_id),
        )
        await conn().commit()


async def auth_identity_tokens_for_user(user_id: int, provider: str) -> list[dict]:
    """Токены провайдера у всех личностей этого аккаунта — только строки, где
    есть хоть один токен. Список, а не одна строка: к одному аккаунту могли
    привязать больше одного Apple ID (пересвязка кодом бота)."""
    cur = await conn().execute(
        "SELECT provider_user_id, refresh_token, access_token FROM auth_identities "
        "WHERE user_id = ? AND provider = ? "
        "AND (refresh_token IS NOT NULL OR access_token IS NOT NULL)",
        (user_id, provider),
    )
    return [dict(row) for row in await cur.fetchall()]


# ---------- связка app-only аккаунта с реальным Telegram (слияние) ----------
#
# Обратное направление к issue_oauth_link_code/consume_link_code выше: там код
# показывает бот, а вводит приложение; тут код выдаёт /v1 app-only аккаунту
# (у него нет чата, куда бот мог бы что-то прислать), а вводит его человек
# самому боту командой (см. handlers/ios_link.cmd_link_app). Код и таблица —
# те же (oauth_link_codes), это ровно тот же приём «докажи, что один код
# видели оба конца», направление роли не меняет.
#
# Слияние — самое опасное место во всей задаче: перепутать чей id главный,
# затереть чужую историю или упасть на середине с половиной перенесённых
# таблиц значит необратимо испортить данные живого человека. Поэтому три
# строгих правила:
#  1. Список таблиц для переноса — не руками, а из _user_scoped_tables(): та
#     же функция, что и у wipe_user_account, читает его из схемы базы, и
#     новая колонка user_id/telegram_id/owner_id попадает под перенос сама.
#  2. Если у ОБОИХ аккаунтов есть содержательные данные — перенос не
#     начинается вообще, ни одной строки не трогаем. Слияние двух историй
#     (дубли тренировок за один день, одинаковые имена упражнений) — отдельная
#     операция со своими правилами, наугад её не делают.
#  3. Всё внутри одной транзакции (_write_lock + commit/rollback) — не
#     бывает состояния «часть таблиц перенесли, часть нет».

# «Есть ли у аккаунта данные» решается по белому списку содержательных
# таблиц, а не по чёрному списку служебных. Раньше было наоборот — и слияние
# app-only аккаунта с telegram-аккаунтом почти всегда отказывало с
# both_accounts_have_data: любой запрос к /v1 пишет служебные строки
# (user_events «POST /push/register», push_rotation, счётчики ai_*_usage,
# set_write_attempts, cost_events…), и app-only аккаунт, где человек только
# вошёл и разрешил пуши, считался «с историей». Чёрный список устаревает молча
# на каждой новой служебной таблице; белый — ошибается только в безопасную
# сторону (новая содержательная таблица, не внесённая сюда, переедет вместе со
# служебными, а не потеряется).
#
# Что считается историей атлета — то, что он создал сам и потерю/задвоение
# чего увидит:
#   workouts (+ blocks/sets через них) — тренировки и подходы, в т.ч. начатая;
#   exercises, muscle_groups — свои упражнения и группы (уникальность имени на
#     владельца: две стороны с упражнениями слить простым UPDATE нельзя);
#   bodyweight_logs — вес тела; food_entries — старые записи бывшего дневника еды;
#   programs, routines — программы и дни (уникальность имени программы);
#   ai_conversation_turns, ai_chat_messages — разговор с тренером;
#   achievements — заработанные звания (UNIQUE (user_id, code));
#   shared_items — визитки, которые атлет раздал (ссылки у других людей).
# Всё остальное — служебное: токены, identity, коды, журналы событий и пушей,
# счётчики лимитов, стоимость, черновики/состояние AI-диалога, результаты
# мини-игры, донаты — переезжает, но слиянию не мешает. Проверено тестом
# tests/test_app_account_merge_content.py.
_MERGE_CONTENT_TABLES = frozenset({
    "workouts", "exercises", "muscle_groups",
    "bodyweight_logs", "food_entries",
    "programs", "routines",
    "ai_conversation_turns", "ai_chat_messages",
    "achievements", "shared_items",
    # Имена из импорта, пачки импорта и журнал объединений ссылаются на
    # тренировки и упражнения атлета — переезжают вместе с ними, иначе
    # «Отменить импорт» и «Разъединить» после привязки не нашли бы своего.
    "exercise_aliases", "import_batches", "exercise_merges",
    # «Оценка формы» и «Ты через год» — история атлета, переезжает с ним
    # (файлы картинок — по id генерации, не по атлету).
    "physique_checks", "future_generations",
})

#
# push_tokens здесь тоже больше нет: строка теперь на устройство (PRIMARY KEY
# по device_token), и iPad telegram-аккаунта не должен замолкать оттого, что
# к нему привязали app-only аккаунт с iPhone.
_MERGE_UNIQUE_PER_OWNER_TABLES = frozenset({"mcp_tokens"})


async def _has_content_data(telegram_id: int) -> bool:
    """Есть ли у аккаунта содержательные данные — строки хотя бы в одной
    таблице из _MERGE_CONTENT_TABLES (тренировка, своё упражнение, еда, вес,
    программа, разговор с тренером, звание…). Служебные строки не в счёт."""
    db = conn()
    for table, column in await _user_scoped_tables():
        if table not in _MERGE_CONTENT_TABLES:
            continue
        cur = await db.execute(f"SELECT 1 FROM {table} WHERE {column} = ? LIMIT 1", (telegram_id,))
        if await cur.fetchone():
            return True
    return False


# Колонки users, которые при слиянии в пустую телеграм-строку НЕ берутся из
# app-строки как есть (см. _adopt_app_user_settings). Всё остальное — настройки
# и профиль атлета — берётся из приложения: там человек реально жил.
#   source/referrer_id — первое касание из deep link'а бота (acquisition.py):
#     у app-only аккаунта их нет, бот-строке они принадлежат по праву;
#   username — телеграмный, приходит свежим аргументом;
#   reply_keyboard_version/reply_keyboard_lang — версия и язык клавиатуры,
#     отправленной в ЭТОТ чат (язык из приложения при этом переезжает, и
#     разница между ними — сигнал переслать клавиатуру);
#   *_hint_shown, manual_sets_typed — одноразовые подсказки: показана хоть
#     где-то — значит показана;
#   rank_level_seen — объявленное звание: большее, чтобы не объявить повторно;
#   created_at — когда человек пришёл впервые, какой бы дорогой ни пришёл.
_MERGE_USER_COLUMN_SQL = {
    "source": "COALESCE(source, ?)",
    "referrer_id": "COALESCE(referrer_id, ?)",
    "voice_hint_shown": "MAX(voice_hint_shown, ?)",
    "tz_push_hint_shown": "MAX(tz_push_hint_shown, ?)",
    "ai_actions_hint_shown": "MAX(ai_actions_hint_shown, ?)",
    "manual_sets_typed": "MAX(manual_sets_typed, ?)",
    "rank_level_seen": "MAX(rank_level_seen, ?)",
    "created_at": "MIN(created_at, ?)",
    # Приложение было хоть у одной стороны — оно есть у слитого аккаунта.
    "app_since": "COALESCE(app_since, ?)",
    # Имя из Telegram — у телеграм-строки; у app-строки его обычно нет.
    "first_name": "COALESCE(first_name, ?)",
    # Пол — выбор приложения, а если там не выбран, то выбранный в боте:
    # «не выбран» не стирает ответ, который человек уже дал.
    "gender": "COALESCE(?, gender)",
}
# Колонки, которые остаются у телеграм-строки без сравнения.
_MERGE_USER_KEEP_TARGET_COLUMNS = frozenset({
    "telegram_id", "telegram_linked", "username", "reply_keyboard_version",
    "reply_keyboard_lang",
})


async def _adopt_app_user_settings(
    db: aiosqlite.Connection, app_row: dict, telegram_id: int, username: Optional[str]
) -> None:
    """Переписать пустую телеграм-строку `telegram_id` настройками app-строки.

    Список колонок — из схемы (PRAGMA table_info), а не руками: новая
    настройка в users по умолчанию переезжает из приложения, как и при
    target_row is None, где переписывается id самой app-строки. Исключения —
    _MERGE_USER_COLUMN_SQL. Выполняется внутри транзакции слияния."""
    cur = await db.execute("PRAGMA table_info(users)")
    columns = [row["name"] for row in await cur.fetchall()]
    assignments: list[str] = []
    params: list = []
    for column in columns:
        if column in _MERGE_USER_KEEP_TARGET_COLUMNS:
            continue
        assignments.append(f"{column} = {_MERGE_USER_COLUMN_SQL.get(column, '?')}")
        params.append(app_row[column])
    assignments.append("telegram_linked = 1")
    assignments.append("username = COALESCE(?, username, ?)")
    params.extend([username, app_row["username"]])
    await db.execute(
        f"UPDATE users SET {', '.join(assignments)} WHERE telegram_id = ?",
        (*params, telegram_id),
    )


async def link_telegram_to_app_account(
    app_user_id: int, telegram_id: int, username: Optional[str] = None
) -> str:
    """Слить app-only аккаунт (`app_user_id`, отрицательный) с настоящим
    telegram_id — human прислал боту код, который до этого выдал app-only
    аккаунт (см. issue_oauth_link_code/consume_link_code).

    Возвращает:
      - "ok" — слито, `app_user_id` больше не существует, все данные под
        `telegram_id`;
      - "not_app_account" — `app_user_id` не найден или это не app-only
        аккаунт (telegram_linked уже 1) — код подделан или использован дважды;
      - "both_accounts_have_data" — у обоих есть содержательные данные, НИЧЕГО
        не тронуто, разбираться нужно руками.
    """
    db = conn()
    async with _write_lock:
        try:
            app_cur = await db.execute(
                "SELECT * FROM users WHERE telegram_id = ?", (app_user_id,)
            )
            app_row = await app_cur.fetchone()
            if app_row is None or app_row["telegram_linked"]:
                return "not_app_account"

            target_cur = await db.execute(
                "SELECT * FROM users WHERE telegram_id = ?", (telegram_id,)
            )
            target_row = await target_cur.fetchone()

            target_has_data = False
            if target_row is not None:
                target_has_data = await _has_content_data(telegram_id)
                if target_has_data and await _has_content_data(app_user_id):
                    return "both_accounts_have_data"

            scoped = await _user_scoped_tables()
            # Сначала гасим на стороне приёмника то, что упало бы на UNIQUE —
            # до того, как туда начнёт переезжать содержимое app-аккаунта.
            for table, column in scoped:
                if table in _MERGE_UNIQUE_PER_OWNER_TABLES:
                    await db.execute(f"DELETE FROM {table} WHERE {column} = ?", (telegram_id,))
            for table, column in scoped:
                if table == "users":
                    continue
                if table in _MERGE_CONTENT_TABLES:
                    # Содержательные данные есть максимум у одной стороны
                    # (проверено выше) — конфликтов по уникальности быть не
                    # может, а если вдруг есть, пусть UPDATE упадёт и откатит
                    # всё слияние, а не молча выкинет чью-то строку.
                    await db.execute(
                        f"UPDATE {table} SET {column} = ? WHERE {column} = ?",
                        (telegram_id, app_user_id),
                    )
                    continue
                # Служебные таблицы теперь бывают заполнены у ОБЕИХ сторон, и у
                # части из них ключ на владельца (счётчики ai_*_usage по дню,
                # push_rotation по категории, ai_setup_states/ai_program_drafts
                # по атлету, ai_undo_actions по ключу): простой UPDATE упал бы на
                # UNIQUE. Строка приёмника на конфликте побеждает (OR IGNORE),
                # несъехавшие строки app-аккаунта сносим — после слияния их
                # владельца больше нет. Для счётчиков лимитов это значит «за
                # сегодня считается счёт telegram-аккаунта» — осознанно.
                await db.execute(
                    f"UPDATE OR IGNORE {table} SET {column} = ? WHERE {column} = ?",
                    (telegram_id, app_user_id),
                )
                await db.execute(
                    f"DELETE FROM {table} WHERE {column} = ?", (app_user_id,)
                )
            # Связки с тренером и клиентами (две колонки-хозяина, их нет в
            # scoped): переезжают за человеком с обеих сторон. Своя связка
            # приёмника на конфликте побеждает, а связка «сам с собой» (app-
            # аккаунт был тренером этого же телеграм-аккаунта) смысла не имеет.
            for table, first, second in _WIPE_PAIR_TABLES:
                for column in (first, second):
                    await db.execute(
                        f"UPDATE OR IGNORE {table} SET {column} = ? WHERE {column} = ?",
                        (telegram_id, app_user_id),
                    )
                    await db.execute(f"DELETE FROM {table} WHERE {column} = ?", (app_user_id,))
            await db.execute("DELETE FROM coach_links WHERE coach_id = client_id")
            await db.execute("DELETE FROM coach_summaries WHERE coach_id = client_id")

            if target_row is None:
                # Самый частый случай: телеграм-аккаунта ещё нет вообще —
                # просто переписываем id строки app-only аккаунта на настоящий.
                await db.execute(
                    "UPDATE users SET telegram_id = ?, telegram_linked = 1, "
                    "username = COALESCE(?, username) WHERE telegram_id = ?",
                    (telegram_id, username, app_user_id),
                )
            elif not target_has_data:
                # Телеграм-строка есть, но пустая: человек сначала нажал /start
                # в боте, а потом привязал приложение, где уже жил. Это тот же
                # случай, что target_row is None, — настройки атлета (язык,
                # согласие на AI, пояс, единицы, профиль) живут в app-строке, и
                # победить должна она. Раньше побеждала бот-строка: англоязычный
                # из приложения становился русским и заново давал согласие.
                # Строка приёмника не удаляется, а переписывается значениями
                # app-строки — её id уже держат перенесённые выше строки.
                await db.execute("DELETE FROM users WHERE telegram_id = ?", (app_user_id,))
                await _adopt_app_user_settings(db, dict(app_row), telegram_id, username)
            else:
                # Телеграм-аккаунт уже есть и с историей (значит, app-only
                # пустой — иначе была бы ошибка выше) — он и остаётся
                # канонической строкой, app-only строку сносим: две строки с
                # одинаковым telegram_id после переноса выше и так не нужны,
                # а PRIMARY KEY второй не даст завести.
                await db.execute("DELETE FROM users WHERE telegram_id = ?", (app_user_id,))
                await db.execute(
                    "UPDATE users SET telegram_linked = 1, username = COALESCE(?, username), "
                    "app_since = COALESCE(app_since, ?), first_name = COALESCE(first_name, ?) "
                    "WHERE telegram_id = ?",
                    (
                        username, app_row["app_since"] or app_row["created_at"],
                        app_row["first_name"], telegram_id,
                    ),
                )
            # Гость, привязавший Telegram, больше не гость: у аккаунта есть
            # личность, через которую в него можно вернуться.
            await db.execute("UPDATE users SET is_guest = 0 WHERE telegram_id = ?", (telegram_id,))
            await db.commit()
            return "ok"
        except Exception:
            await db.rollback()
            raise
        finally:
            # Токены app-аккаунта переехали на telegram_id, а приёмника —
            # погашены: закэшированный «токен → прежний id» стал неправдой.
            _forget_api_tokens()


# ---------- device tokens для APNs (см. push_tokens выше) ----------

# Сколько устройств одного человека получают пуши. С запасом на iPhone +
# iPad + переустановки: мёртвый токен от переустановки чистит 410 при первой же
# рассылке, а этот потолок — на случай, когда рассылки к человеку долго нет.
MAX_PUSH_TOKENS_PER_USER = 10


async def register_push_token(user_id: int, platform: str, device_token: str) -> None:
    """Привязать `device_token` (одно физическое устройство) к `user_id`.

    Строка — на устройство: у человека может быть iPhone и iPad, и
    регистрация одного не трогает другой. Один физический токен — максимум
    один владелец: логаут и вход другим Apple ID на том же телефоне не меняют
    APNs-токен устройства, так что апсерт по (platform, device_token)
    переписывает владельца — иначе оба человека получали бы пуши на один
    телефон, включая того, кто уже вышел. Сверх MAX_PUSH_TOKENS_PER_USER
    гасятся дольше всех не обновлявшиеся токены этого человека.
    """
    now = now_iso()
    async with _write_lock:
        await conn().execute(
            "INSERT INTO push_tokens (user_id, platform, device_token, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?) "
            "ON CONFLICT(platform, device_token) DO UPDATE SET "
            "user_id = excluded.user_id, updated_at = excluded.updated_at, "
            "created_at = CASE WHEN push_tokens.user_id = excluded.user_id "
            "THEN push_tokens.created_at ELSE excluded.created_at END",
            (user_id, platform, device_token, now, now),
        )
        await conn().execute(
            "DELETE FROM push_tokens WHERE user_id = ? AND platform = ? AND device_token NOT IN ("
            "SELECT device_token FROM push_tokens WHERE user_id = ? AND platform = ? "
            "ORDER BY updated_at DESC, rowid DESC LIMIT ?)",
            (user_id, platform, user_id, platform, MAX_PUSH_TOKENS_PER_USER),
        )
        await conn().commit()


async def get_push_tokens(user_id: int, platform: str = "ios") -> list[str]:
    """Все device token'ы человека на платформе, свежие первыми — рассылка
    идёт на каждый (iPhone и iPad получают один и тот же пуш)."""
    cur = await conn().execute(
        "SELECT device_token FROM push_tokens WHERE user_id = ? AND platform = ? "
        "ORDER BY updated_at DESC, rowid DESC",
        (user_id, platform),
    )
    return [row["device_token"] for row in await cur.fetchall()]


async def get_push_token(user_id: int, platform: str = "ios") -> Optional[str]:
    """Самый свежий токен устройства пользователя или None."""
    tokens = await get_push_tokens(user_id, platform)
    return tokens[0] if tokens else None


async def count_push_tokens(platform: str = "ios") -> int:
    cur = await conn().execute("SELECT COUNT(*) FROM push_tokens WHERE platform = ?", (platform,))
    row = await cur.fetchone()
    return int(row[0]) if row is not None else 0


async def unregister_push_token(
    user_id: int, platform: str, device_token: Optional[str] = None
) -> bool:
    """True, если что-то удалили — зовётся при выходе из аккаунта в
    приложении, чтобы вышедшее устройство перестало получать пуши.

    С `device_token` — удаляется только это устройство (и только если оно
    принадлежит `user_id`): выход на iPad не глушит iPhone. Без него — старое
    поведение, все устройства человека на платформе: старые сборки
    приложения токен не присылают, а оставить вышедшему телефону пуши чужого
    теперь аккаунта хуже, чем заставить второе устройство перерегистрироваться
    при следующем запуске."""
    async with _write_lock:
        if device_token is None:
            cur = await conn().execute(
                "DELETE FROM push_tokens WHERE user_id = ? AND platform = ?", (user_id, platform)
            )
        else:
            cur = await conn().execute(
                "DELETE FROM push_tokens WHERE user_id = ? AND platform = ? AND device_token = ?",
                (user_id, platform, device_token),
            )
        await conn().commit()
        return cur.rowcount > 0


async def unregister_push_token_if_current(user_id: int, platform: str, device_token: str) -> bool:
    """Удалить токен, только если он всё ещё тот самый `device_token`.

    Используется apns.py при разборе 410 Unregistered/400 BadDeviceToken:
    APNs отвечает про токен, который был в конверте ОТПРАВЛЕННОГО пуша, а
    между чтением токена из БД и ответом Apple пользователь мог успеть
    зарегистрировать новый (переустановка/повторный вход, гонка с этим же
    тиком рассылки). Безусловный DELETE по (user_id, platform), как у
    unregister_push_token, стёр бы в этом случае свежий, живой токен —
    ровно потому, что тот совпадает по (user_id, platform), но не по
    значению. Условие по device_token делает удаление точечным — и
    остальные устройства человека (iPad рядом с iPhone) не трогает."""
    async with _write_lock:
        cur = await conn().execute(
            "DELETE FROM push_tokens WHERE user_id = ? AND platform = ? AND device_token = ?",
            (user_id, platform, device_token),
        )
        await conn().commit()
        return cur.rowcount > 0


async def consume_link_code(
    code: str,
    *,
    client_ip: Optional[str] = None,
    window_seconds: float = 0.0,
    window_limit_per_ip: int = 0,
    window_limit_total: int = 0,
) -> tuple[str, Optional[int]]:
    """Код связывания (issue_oauth_link_code) → («ok», user_id) при успехе,
    иначе («rate_limited», None) или («bad_code», None). Гасит код при успехе.

    В отличие от verify_oauth_link_code, здесь нет заявки на согласие — код
    вводит не веб-страница, а сам клиент, которому его продиктовал владелец
    аккаунта, — но перебор всё равно нужно запирать: код всего 6-8 цифр, а
    короткий TTL сам по себе не мешает скрипту перебрать весь диапазон за
    считаные секунды без лимита на попытки. Окна те же, что у
    verify_oauth_link_code (см. mcp_oauth.CONSENT_FAILURE_*), и через ту же
    таблицу неудач — это тот же по сути перебор, просто без заявки на согласие
    вокруг него.
    """
    if not code:
        return "bad_code", None
    now = time.time()
    async with _write_lock:
        if window_seconds > 0:
            await conn().execute(
                "DELETE FROM oauth_consent_failures WHERE at < ?", (now - window_seconds,)
            )
            cur = await conn().execute(
                "SELECT COUNT(*) AS total, "
                "SUM(CASE WHEN client_ip IS ? THEN 1 ELSE 0 END) AS same_ip "
                "FROM oauth_consent_failures WHERE at >= ?",
                (client_ip, now - window_seconds),
            )
            seen = await cur.fetchone()
            too_many_here = (
                window_limit_per_ip > 0 and (seen["same_ip"] or 0) >= window_limit_per_ip
            )
            too_many_anywhere = window_limit_total > 0 and seen["total"] >= window_limit_total
            if too_many_here or too_many_anywhere:
                await conn().commit()
                return "rate_limited", None
        cur = await conn().execute(
            "SELECT user_id FROM oauth_link_codes WHERE code = ? AND expires_at > ?",
            (code, now),
        )
        row = await cur.fetchone()
        if row is None:
            await conn().execute(
                "INSERT INTO oauth_consent_failures (at, client_ip) VALUES (?, ?)",
                (now, client_ip),
            )
            await conn().commit()
            return "bad_code", None
        await conn().execute("DELETE FROM oauth_link_codes WHERE code = ?", (code,))
        await conn().commit()
        return "ok", row["user_id"]


# ---------- MCP OAuth (см. mcp_oauth.py) ----------
#
# Хранилище OAuth-провайдера. Функции нарочно тонкие: политика — сроки жизни,
# длина кода, лимит попыток — живёт в mcp_oauth.py, здесь только запись и
# чтение. Исключений два, и оба про одноразовость: `consume_*` и
# `verify_oauth_link_code` обязаны проверять и гасить одной транзакцией, иначе
# между «код верный» и «код удалён» проходит второй запрос и одноразовый код
# перестаёт быть одноразовым.
#
# Значения токенов и кодов сюда приходят и здесь остаются: ни одна из функций
# ниже их не логирует.

# Сколько регистрация клиента живёт после того, как на неё не осталось ссылок.
# Клиент помнит свой client_id и приходит с ним же после отключения — снесённая
# регистрация означает «Client ID not found» вместо переподключения.
OAUTH_CLIENT_GRACE_SECONDS = 24 * 3600

# Предел на размер метаданных регистрации. Их пишет кто угодно без всякой
# авторизации (RFC 7591 это и есть), а «кто угодно» присылает и 200 000 символов
# в client_name — база у бота и у MCP одна, и заполненный диск роняет дневник.
OAUTH_CLIENT_METADATA_LIMIT = 4000


async def save_oauth_client(client_id: str, client_secret: Optional[str], metadata: str) -> None:
    """Зарегистрировать клиента (или перезаписать регистрацию под тем же id).

    Метаданные обрезаются по длине: их присылает кто угодно без авторизации, и
    складывать в базу присланные мегабайты незачем — всё, что нам из них нужно,
    это `client_name` и `redirect_uris`.
    """
    if len(metadata) > OAUTH_CLIENT_METADATA_LIMIT:
        raise ValueError("client metadata too large")
    async with _write_lock:
        await conn().execute(
            "INSERT OR REPLACE INTO oauth_clients (client_id, client_secret, metadata, created_at) "
            "VALUES (?, ?, ?, ?)",
            (client_id, client_secret, metadata, now_iso()),
        )
        await conn().commit()


async def get_oauth_client(client_id: str) -> Optional[aiosqlite.Row]:
    cur = await conn().execute("SELECT * FROM oauth_clients WHERE client_id = ?", (client_id,))
    return await cur.fetchone()


async def create_oauth_consent_request(
    request_id: str,
    client_id: str,
    redirect_uri: str,
    redirect_uri_provided_explicitly: bool,
    code_challenge: str,
    scopes: str,
    resource: Optional[str],
    state: Optional[str],
    expires_at: float,
) -> None:
    async with _write_lock:
        await conn().execute(
            "INSERT INTO oauth_consent_requests (request_id, client_id, redirect_uri, "
            "redirect_uri_provided_explicitly, code_challenge, scopes, resource, state, expires_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                request_id,
                client_id,
                redirect_uri,
                int(redirect_uri_provided_explicitly),
                code_challenge,
                scopes,
                resource,
                state,
                expires_at,
            ),
        )
        await conn().commit()


async def get_oauth_consent_request(request_id: str) -> Optional[aiosqlite.Row]:
    if not request_id:
        return None
    cur = await conn().execute(
        "SELECT * FROM oauth_consent_requests WHERE request_id = ?", (request_id,)
    )
    return await cur.fetchone()


async def delete_oauth_consent_request(request_id: str) -> None:
    async with _write_lock:
        await conn().execute(
            "DELETE FROM oauth_consent_requests WHERE request_id = ?", (request_id,)
        )
        await conn().commit()


async def issue_oauth_link_code(
    user_id: int, ttl_seconds: int, digits: int = 6, *, reuse_live: bool = False
) -> str:
    """Код связывания: человек называет его на странице согласия, и только так
    страница узнаёт, кто перед ней.

    Живёт один на пользователя — выдать новый значит погасить прежний, поэтому
    «нажал кнопку дважды» не оставляет позади себя действующий код.

    `reuse_live=True` отдаёт действующий код, если он есть, — и проверка «есть
    ли» делается здесь, под тем же локом, что и вставка: снаружи между чтением и
    записью успевает пройти второй запрос, и два одновременных открытия экрана
    выдают два кода, из которых живёт только последний.
    """
    now = time.time()
    ceiling = 10**digits
    async with _write_lock:
        try:
            if reuse_live:
                cur = await conn().execute(
                    "SELECT code FROM oauth_link_codes WHERE user_id = ? AND expires_at > ?",
                    (user_id, now),
                )
                live = await cur.fetchone()
                if live is not None:
                    return live["code"]
            await conn().execute("DELETE FROM oauth_link_codes WHERE user_id = ?", (user_id,))
            # Заодно чистим просрочку: иначе мёртвый код продолжает занимать шесть
            # цифр из миллиона до ближайшей ночной прополки.
            await conn().execute("DELETE FROM oauth_link_codes WHERE expires_at < ?", (now,))
            for _ in range(20):
                code = f"{secrets.randbelow(ceiling):0{digits}d}"
                cur = await conn().execute(
                    "SELECT 1 FROM oauth_link_codes WHERE code = ?", (code,)
                )
                if await cur.fetchone() is None:
                    break
            else:  # pragma: no cover — миллион живых кодов у личного бота недостижим
                raise RuntimeError("не удалось подобрать свободный код связывания")
            await conn().execute(
                "INSERT INTO oauth_link_codes (code, user_id, expires_at) VALUES (?, ?, ?)",
                (code, user_id, now + ttl_seconds),
            )
            await conn().commit()
            return code
        except Exception:
            await conn().rollback()
            raise


async def verify_oauth_link_code(
    request_id: str,
    code: str,
    max_attempts: int,
    *,
    client_ip: Optional[str] = None,
    window_seconds: float = 0.0,
    window_limit_per_ip: int = 0,
    window_limit_total: int = 0,
) -> tuple[str, Optional[int]]:
    """Сверить код связывания с заявкой на согласие, одной транзакцией.

    Возвращает («ok», user_id) либо причину отказа: `unknown_request`,
    `expired_request`, `too_many_attempts` (заперта заявка), `rate_limited`
    (исчерпано окно неудач), `bad_code`. Причина нужна странице согласия: «код не
    тот», «заявка устарела» и «слишком часто» лечатся по-разному.

    Три предела, и только последние два действительно ограничивают перебор:

    * `max_attempts` — на заявку. Он про опечатки человека, а не про защиту:
      заявку создаёт бесплатный GET /authorize, так что перебирающий просто
      берёт новую.
    * `window_limit_per_ip` — неудачи с одного адреса за окно. Это и есть замок:
      двадцать бит кода переберут, только если дать пробовать без счёта.
    * `window_limit_total` — предохранитель на случай перебора с многих адресов.
      Ставится заведомо выше того, что способен набрать живой человек.

    Верный код гасится здесь же. Неудача пишется в `oauth_consent_failures` — и
    предел проверяется ДО сверки, иначе счёт попыток не ограничен вовсе.
    """
    now = time.time()
    async with _write_lock:
        try:
            cur = await conn().execute(
                "SELECT attempts, expires_at FROM oauth_consent_requests WHERE request_id = ?",
                (request_id,),
            )
            request = await cur.fetchone()
            if request is None:
                return "unknown_request", None
            if request["expires_at"] < now:
                return "expired_request", None
            if request["attempts"] >= max_attempts:
                return "too_many_attempts", None
            if window_seconds > 0:
                # Просрочку убираем здесь же: окно скользящее, и старые строки в
                # нём не участвуют — держать их незачем.
                await conn().execute(
                    "DELETE FROM oauth_consent_failures WHERE at < ?", (now - window_seconds,)
                )
                cur = await conn().execute(
                    "SELECT COUNT(*) AS total, "
                    "SUM(CASE WHEN client_ip IS ? THEN 1 ELSE 0 END) AS same_ip "
                    "FROM oauth_consent_failures WHERE at >= ?",
                    (client_ip, now - window_seconds),
                )
                seen = await cur.fetchone()
                too_many_here = (
                    window_limit_per_ip > 0 and (seen["same_ip"] or 0) >= window_limit_per_ip
                )
                too_many_anywhere = (
                    window_limit_total > 0 and seen["total"] >= window_limit_total
                )
                if too_many_here or too_many_anywhere:
                    await conn().commit()
                    return "rate_limited", None
            cur = await conn().execute(
                "SELECT user_id FROM oauth_link_codes WHERE code = ? AND expires_at > ?",
                (code, now),
            )
            row = await cur.fetchone()
            if row is None:
                await conn().execute(
                    "UPDATE oauth_consent_requests SET attempts = attempts + 1 "
                    "WHERE request_id = ?",
                    (request_id,),
                )
                await conn().execute(
                    "INSERT INTO oauth_consent_failures (at, client_ip) VALUES (?, ?)",
                    (now, client_ip),
                )
                await conn().commit()
                return "bad_code", None
            await conn().execute("DELETE FROM oauth_link_codes WHERE code = ?", (code,))
            await conn().commit()
            return "ok", row["user_id"]
        except Exception:
            # Иначе недоделанная транзакция достаётся следующему писателю, и он
            # коммитит её вместе со своей (тот же довод, что в discard_workout).
            await conn().rollback()
            raise


async def create_oauth_auth_code(
    code: str,
    client_id: str,
    user_id: int,
    redirect_uri: str,
    redirect_uri_provided_explicitly: bool,
    code_challenge: str,
    scopes: str,
    resource: Optional[str],
    expires_at: float,
) -> None:
    async with _write_lock:
        await conn().execute(
            "INSERT INTO oauth_auth_codes (code, client_id, user_id, redirect_uri, "
            "redirect_uri_provided_explicitly, code_challenge, scopes, resource, expires_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                code,
                client_id,
                user_id,
                redirect_uri,
                int(redirect_uri_provided_explicitly),
                code_challenge,
                scopes,
                resource,
                expires_at,
            ),
        )
        await conn().commit()


async def get_oauth_auth_code(code: str) -> Optional[aiosqlite.Row]:
    if not code:
        return None
    cur = await conn().execute("SELECT * FROM oauth_auth_codes WHERE code = ?", (code,))
    return await cur.fetchone()


async def consume_oauth_auth_code(code: str) -> Optional[aiosqlite.Row]:
    """Забрать код авторизации и погасить его. None — кода нет, значит его уже
    обменяли (или он и не существовал), и второй обмен обязан провалиться."""
    if not code:
        return None
    async with _write_lock:
        cur = await conn().execute("SELECT * FROM oauth_auth_codes WHERE code = ?", (code,))
        row = await cur.fetchone()
        if row is None:
            return None
        await conn().execute("DELETE FROM oauth_auth_codes WHERE code = ?", (code,))
        await conn().commit()
        return row


async def create_oauth_token(
    access_token: str,
    refresh_token: Optional[str],
    client_id: str,
    user_id: int,
    scopes: str,
    resource: Optional[str],
    expires_at: float,
    refresh_expires_at: Optional[float],
    connected_at: Optional[str] = None,
) -> None:
    """`connected_at` передаётся при обновлении токена — это дата, когда человек
    подтвердил доступ. Без него пара считается новым подключением."""
    now = now_iso()
    async with _write_lock:
        await conn().execute(
            "INSERT INTO oauth_tokens (access_token, refresh_token, client_id, user_id, scopes, "
            "resource, expires_at, refresh_expires_at, created_at, connected_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                access_token,
                refresh_token,
                client_id,
                user_id,
                scopes,
                resource,
                expires_at,
                refresh_expires_at,
                now,
                connected_at or now,
            ),
        )
        await conn().commit()


async def get_oauth_access_token(access_token: str) -> Optional[aiosqlite.Row]:
    if not access_token:
        return None
    cur = await conn().execute(
        "SELECT * FROM oauth_tokens WHERE access_token = ?", (access_token,)
    )
    return await cur.fetchone()


async def get_oauth_refresh_token(refresh_token: str) -> Optional[aiosqlite.Row]:
    if not refresh_token:
        return None
    cur = await conn().execute(
        "SELECT * FROM oauth_tokens WHERE refresh_token = ?", (refresh_token,)
    )
    return await cur.fetchone()


async def consume_oauth_refresh_token(refresh_token: str) -> Optional[aiosqlite.Row]:
    """Забрать пару по refresh-токену и удалить её целиком: обмен обязан
    ротировать оба токена, а старая пара после обмена не должна открывать
    ничего (RFC 6749 §10.4 — украденный refresh иначе живёт вечно)."""
    if not refresh_token:
        return None
    async with _write_lock:
        cur = await conn().execute(
            "SELECT * FROM oauth_tokens WHERE refresh_token = ?", (refresh_token,)
        )
        row = await cur.fetchone()
        if row is None:
            return None
        await conn().execute(
            "DELETE FROM oauth_tokens WHERE refresh_token = ?", (refresh_token,)
        )
        await conn().commit()
        return row


async def touch_oauth_token(access_token: str) -> None:
    """Отметка последнего обращения — её показывает раздел «Подключённые
    приложения»: только по ней и видно, ходит ли приложение за данными."""
    async with _write_lock:
        await conn().execute(
            "UPDATE oauth_tokens SET last_used_at = ? WHERE access_token = ?",
            (now_iso(), access_token),
        )
        await conn().commit()


async def revoke_oauth_token(token: str) -> bool:
    """Погасить пару по любому из её токенов: строка одна, поэтому отзыв access
    убивает и парный refresh, и наоборот."""
    if not token:
        return False
    async with _write_lock:
        cur = await conn().execute(
            "DELETE FROM oauth_tokens WHERE access_token = ? OR refresh_token = ?",
            (token, token),
        )
        await conn().commit()
        return cur.rowcount > 0


async def list_oauth_connections(user_id: int) -> list[aiosqlite.Row]:
    """Подключённые приложения пользователя — по одной строке на клиента.

    Живым считается подключение, у которого не истёк refresh: access живёт час,
    и по нему половина списка исчезала бы у человека на глазах.
    """
    now = time.time()
    cur = await conn().execute(
        "SELECT t.client_id AS client_id, c.metadata AS metadata, COUNT(*) AS tokens, "
        # Именно connected_at: created_at переписывается на каждом обновлении
        # токена, то есть раз в час, и «подключено» уезжало бы вслед за ним.
        "MIN(COALESCE(t.connected_at, t.created_at)) AS connected_at, "
        "MAX(t.last_used_at) AS last_used_at "
        "FROM oauth_tokens t LEFT JOIN oauth_clients c ON c.client_id = t.client_id "
        "WHERE t.user_id = ? AND COALESCE(t.refresh_expires_at, t.expires_at) > ? "
        # client_id вторым ключом — чтобы список не перетасовывался между
        # открытиями экрана: подключить два приложения в одну секунду вполне
        # реально, а кнопка «Отключить» стоит напротив имени.
        "GROUP BY t.client_id ORDER BY connected_at DESC, client_id",
        (user_id, now),
    )
    return list(await cur.fetchall())


async def revoke_oauth_client_tokens(user_id: int, client_id: str) -> int:
    """«Отключить приложение»: всё, чем этот клиент может вернуться.

    Пар может быть несколько — клиент обменял refresh и завёл вторую, — и это
    только половина. Вторая половина: уже выданный код авторизации и открытая
    заявка на согласие. Их не гасить значит оставить приложению путь обратно
    через минуты после того, как человеку сказали «доступ закрыт».
    """
    async with _write_lock:
        try:
            cur = await conn().execute(
                "DELETE FROM oauth_tokens WHERE user_id = ? AND client_id = ?",
                (user_id, client_id),
            )
            revoked = cur.rowcount
            await conn().execute(
                "DELETE FROM oauth_auth_codes WHERE user_id = ? AND client_id = ?",
                (user_id, client_id),
            )
            # Заявка ещё не знает пользователя — она создаётся до подтверждения,
            # поэтому гасим все заявки этого клиента. Чужую этим не сломать:
            # заявка живёт минуты и принадлежит тому же приложению.
            await conn().execute(
                "DELETE FROM oauth_consent_requests WHERE client_id = ?", (client_id,)
            )
            await conn().commit()
            return revoked
        except Exception:
            await conn().rollback()
            raise


async def purge_expired_oauth(now: Optional[float] = None) -> int:
    """Прополка просрочки: коды, заявки и мёртвые пары токенов.

    Без неё таблицы только растут — каждая попытка подключения оставляет по
    строке в трёх из них, и удалять их некому: успешный флоу гасит свои, а
    брошенный на полпути не гасит ничего.
    """
    moment = time.time() if now is None else now
    deleted = 0
    async with _write_lock:
        try:
            for statement in (
                "DELETE FROM oauth_auth_codes WHERE expires_at < ?",
                "DELETE FROM oauth_consent_requests WHERE expires_at < ?",
                "DELETE FROM oauth_link_codes WHERE expires_at < ?",
                "DELETE FROM oauth_tokens WHERE COALESCE(refresh_expires_at, expires_at) < ?",
                # Неудачные попытки нужны только внутри своего окна; окно — минуты.
                "DELETE FROM oauth_consent_failures WHERE at < ?",
            ):
                cur = await conn().execute(statement, (moment,))
                deleted += cur.rowcount
            # Клиенты — последними, когда мёртвых токенов уже нет. Каждое «добавить
            # коннектор» регистрирует нового: приложение, которое человек отключил или
            # не довёл до конца, иначе остаётся в таблице навсегда.
            #
            # Но не сразу: клиент помнит свой client_id и после отключения приходит
            # с ним же. Снесённая регистрация превращает «подключить заново» в
            # «Client ID not found», а обещание на экране — в ложь. Отсюда отсрочка:
            # ссылок нет и регистрация старше суток.
            cur = await conn().execute(
                "DELETE FROM oauth_clients WHERE created_at < ? AND client_id NOT IN "
                "(SELECT client_id FROM oauth_tokens UNION "
                " SELECT client_id FROM oauth_consent_requests UNION "
                " SELECT client_id FROM oauth_auth_codes)",
                (
                    dt.datetime.fromtimestamp(moment - OAUTH_CLIENT_GRACE_SECONDS).isoformat(
                        timespec="seconds"
                    ),
                ),
            )
            deleted += cur.rowcount
            await conn().commit()
            return deleted
        except Exception:
            await conn().rollback()
            raise


# ---------- programs (a named, ordered set of training days) ----------
#
# Every routine query goes through this SELECT rather than `SELECT *`: the
# program's name lives on `programs` now, and joining it in under the old
# `program_name` alias is what lets the handlers keep reading
# `routine["program_name"]` unchanged. The legacy `routines.program_name`
# column is deliberately *not* selected — one name, one place.

_ROUTINE_COLUMNS = (
    "r.id, r.user_id, r.name, r.created_at, r.program_id, r.day_order, "
    "p.name AS program_name, p.source AS program_source, p.source_ref AS program_source_ref"
)
_ROUTINE_FROM = " FROM routines r LEFT JOIN programs p ON p.id = r.program_id "
# Считает ровно те строки, что показывает list_routine_exercises: упражнение,
# убранное в архив уже после того, как попало в день, из дня пропадает — и
# счётчик обязан пропасть вместе с ним, иначе карточка говорит «6 упражнений»,
# а в самом дне их пять.
_EXERCISE_COUNT = (
    ", (SELECT COUNT(*) FROM routine_exercises re JOIN exercises e ON e.id = re.exercise_id "
    "WHERE re.routine_id = r.id AND e.is_archived = 0) AS exercise_count"
)

_ROUTINE_SELECT = "SELECT " + _ROUTINE_COLUMNS + _ROUTINE_FROM
# Same rows plus how many exercises each day has — the list screens show it.
_ROUTINE_SELECT_COUNTED = "SELECT " + _ROUTINE_COLUMNS + _EXERCISE_COUNT + _ROUTINE_FROM


def _program_key(name: str) -> str:
    """The folded form a program name is deduplicated by.

    Python's str.lower() rather than SQL's: SQLite's LOWER() is ASCII-only, so
    doing this in the query would let «Сплит» and «сплит» coexist — which is the
    exact pair that used to make the AI trainer delete the wrong program.
    """
    return name.strip().lower()


# Описание программы живёт на экране прямо над списком дней, и в него упирается
# кнопка «начать тренировку»: абзац оттуда её просто выдавит за экран. Режем
# один раз, при записи, а не при каждом показе — иначе присланное по API
# сочинение чинилось бы в трёх местах сразу.
PROGRAM_DESCRIPTION_LIMIT = 400


def clean_program_description(text: Optional[str]) -> Optional[str]:
    """Описание, готовое лечь в базу: без пустых строк и без простыни."""
    if not text:
        return None
    cleaned = " ".join(text.split())
    if not cleaned:
        return None
    return cleaned[:PROGRAM_DESCRIPTION_LIMIT]


# Разгрузка — раз в 4–6 недель: чаще съедает рост, реже — копит усталость, и
# сильный атлет к шестой неделе уже не восстанавливается между тренировками.
DELOAD_MIN_WEEKS = 4
DELOAD_MAX_WEEKS = 6


def clean_deload_every_weeks(raw: Any) -> Optional[int]:
    """Неделя разгрузки — целое, зажатое в DELOAD_MIN_WEEKS..MAX; None — без
    разгрузки (мусор и ноль тоже: выдумывать за программу её нет причины)."""
    if raw is None or isinstance(raw, bool):
        return None
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return None
    if value <= 0:
        return None
    return max(DELOAD_MIN_WEEKS, min(value, DELOAD_MAX_WEEKS))


async def set_program_deload(program_id: int, deload_every_weeks: Optional[int]) -> None:
    async with _write_lock:
        await conn().execute(
            "UPDATE programs SET deload_every_weeks = ? WHERE id = ?",
            (clean_deload_every_weeks(deload_every_weeks), program_id),
        )
        await conn().commit()


async def set_program_description(program_id: int, description: Optional[str]) -> None:
    """Переписать описание — правка программы тренером меняет и его тоже.

    Отдельным вызовом, а не полем в rename_program_by_id: имя может не влезть
    из-за занятости (уникальный индекс), а описание не конфликтует ни с чем и
    не должно ехать за именем в тот же отказ.
    """
    async with _write_lock:
        await conn().execute(
            "UPDATE programs SET description = ? WHERE id = ?",
            (clean_program_description(description), program_id),
        )
        await conn().commit()


async def create_program(
    user_id: int,
    name: str,
    source: str = "manual",
    source_ref: Optional[str] = None,
    description: Optional[str] = None,
    deload_every_weeks: Optional[int] = None,
) -> Optional[int]:
    """A new program, or None if the user already has one by that name.

    None rather than an exception because every caller has something better to
    do with a collision than crash: the catalog offers to open the existing one,
    the importer renames the incoming copy, the AI trainer asks. Before the
    `programs` table there was no collision to report — the days just merged
    into whatever program already had the name.
    """
    async with _write_lock:
        try:
            cur = await conn().execute(
                "INSERT INTO programs "
                "(user_id, name, name_key, created_at, source, source_ref, description, "
                "deload_every_weeks) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    user_id, name.strip(), _program_key(name), now_iso(),
                    source, source_ref, clean_program_description(description),
                    clean_deload_every_weeks(deload_every_weeks),
                ),
            )
        except aiosqlite.IntegrityError:
            return None
        await _emit_event(
            user_id, lifecycle_events.PROGRAM_CREATED,
            {"origin": lifecycle_events.program_origin(source)},
        )
        await conn().commit()
        return cur.lastrowid


async def find_program_by_name(user_id: int, name: str) -> Optional[aiosqlite.Row]:
    """Case- and whitespace-insensitive lookup — the same folding the unique
    index uses, so "found nothing" here means create_program will succeed."""
    cur = await conn().execute(
        "SELECT * FROM programs WHERE user_id = ? AND name_key = ?",
        (user_id, _program_key(name)),
    )
    return await cur.fetchone()


async def get_or_create_program(
    user_id: int, name: str, source: str = "manual", source_ref: Optional[str] = None
) -> int:
    """For callers that genuinely want "the program with this name, whichever it
    is" — chiefly the legacy `create_routine(program_name=...)` shim. Anything
    the user can trigger twice should use create_program and handle the None."""
    existing = await find_program_by_name(user_id, name)
    if existing is not None:
        return existing["id"]
    program_id = await create_program(user_id, name, source, source_ref)
    if program_id is None:  # lost a race with a concurrent insert
        existing = await find_program_by_name(user_id, name)
        return existing["id"]
    return program_id


async def get_program(program_id: int) -> Optional[aiosqlite.Row]:
    cur = await conn().execute("SELECT * FROM programs WHERE id = ?", (program_id,))
    return await cur.fetchone()


async def unique_program_name(user_id: int, name: str, suffix: Optional[str] = None) -> str:
    """A free name near `name` — «PPL (от @vasya)», then «PPL (2)», «PPL (3)»…

    For the paths where a collision shouldn't stop the user: importing a shared
    program, or taking the same catalog program a second time on purpose.

    Кандидаты с суффиксом ужимаются под MAX_PROGRAM_NAME_LENGTH: имя ровно в
    лимит получало « (2)» сверху, и такую программу потом нельзя было даже
    переименовать — ручной ввод длиннее лимита не принимается.

    По той же причине режется и имя без суффикса: раньше ветка «коллизии нет»
    возвращала что дали, и импорт чужой визитки заводил программу длиннее, чем
    разрешает переименование, — исправить её было нечем.
    """

    def with_suffix(tail: str) -> str:
        # Урезаем базу, а не хвост: хвост и есть то, что различает копии.
        room = config.MAX_PROGRAM_NAME_LENGTH - len(tail)
        return f"{name[:room].rstrip()}{tail}"

    name = name.strip()[: config.MAX_PROGRAM_NAME_LENGTH].rstrip()
    if await find_program_by_name(user_id, name) is None:
        return name
    if suffix:
        candidate = with_suffix(f" ({suffix})")
        if await find_program_by_name(user_id, candidate) is None:
            return candidate
    for n in range(2, 100):
        candidate = with_suffix(f" ({n})")
        if await find_program_by_name(user_id, candidate) is None:
            return candidate
    return with_suffix(f" ({secrets.token_hex(2)})")


async def move_routine_to_program(routine_id: int, program_id: Optional[int]) -> None:
    """Put a day into a program (appended last), or take it out of one.

    `program_id=None` makes it a standalone routine again — the "вынести день из
    программы" direction, which was impossible while a program was just a shared
    string.
    """
    async with _write_lock:
        db = conn()
        if program_id is None:
            await db.execute(
                "UPDATE routines SET program_id = NULL, day_order = 0 WHERE id = ?",
                (routine_id,),
            )
        else:
            # Порядок — подзапросом внутри UPDATE, по той же причине, что в
            # create_routine: между чтением MAX и записью успевает вклиниться
            # второй апдейт.
            await db.execute(
                "UPDATE routines SET program_id = ?, day_order = "
                "(SELECT COALESCE(MAX(day_order), -1) + 1 FROM routines WHERE program_id = ?) "
                "WHERE id = ?",
                (program_id, program_id, routine_id),
            )
        await db.commit()


async def attach_routine_to_program(
    routine_id: int, program_id: int, position: Optional[int] = None
) -> None:
    """Вернуть самостоятельный день в программу на место `position` (его
    прежний day_order). Дни с day_order >= position сдвигаются на один вниз,
    чтобы вернувшийся не делил место с тем, кто успел занять его номер.
    Без `position` — последним, как move_routine_to_program."""
    if position is None:
        await move_routine_to_program(routine_id, program_id)
        return
    async with _write_lock:
        db = conn()
        await db.execute(
            "UPDATE routines SET day_order = day_order + 1 "
            "WHERE program_id = ? AND day_order >= ?",
            (program_id, position),
        )
        await db.execute(
            "UPDATE routines SET program_id = ?, day_order = ? WHERE id = ?",
            (program_id, position, routine_id),
        )
        await db.commit()


async def reorder_program_day(routine_id: int, direction: str) -> None:
    """Переставить день программы относительно соседа — по кругу.

    Та же механика, что у reorder_routine_exercise этажом ниже, и по той же
    причине: в экране с одной стрелкой первый день был бы намертво приколочен к
    первому месту, а сдвинуть его можно было бы только подняв по очереди все
    остальные.
    """
    # Под замком ВСЯ операция, а не только записи. Порядок считается по
    # прочитанному списку, поэтому чтение и запись обязаны быть неделимы:
    # иначе два одновременных «вверх» и «вниз» читают один и тот же список,
    # каждый решает по нему, и второй пишет позиции, посчитанные по уже
    # устаревшему состоянию — в программе появляется и дубль day_order, и
    # дыра на освободившемся месте. С двумя клиентами (бот и приложение) это
    # уже не теоретический сценарий.
    async with _write_lock:
        routine = await get_routine(routine_id)
        if routine is None or routine["program_id"] is None:
            return
        days = await list_program_days_by_id(routine["program_id"])
        ids = [d["id"] for d in days]
        if routine_id not in ids or len(ids) < 2:
            return
        idx = ids.index(routine_id)
        neighbour = (idx - 1 if direction == "up" else idx + 1) % len(ids)
        if neighbour == idx:
            return
        a = days[idx]
        if abs(neighbour - idx) == 1:
            b = days[neighbour]
            pairs = [(a["id"], b["day_order"]), (b["id"], a["day_order"])]
        else:
            # Перенос через край: остальные сдвигаются на одну позицию, иначе
            # обмен первого с последним перетасовал бы весь список, а не
            # сдвинул на шаг.
            rest = [d for d in days if d["id"] != a["id"]]
            order = [*rest, a] if direction == "up" else [a, *rest]
            pairs = [(d["id"], i) for i, d in enumerate(order)]
        for day_id, day_order in pairs:
            await conn().execute(
                "UPDATE routines SET day_order = ? WHERE id = ?", (day_order, day_id)
            )
        await conn().commit()


def arranged_ids(current: list[int], requested: list[int]) -> list[int]:
    """Новый порядок списка по просьбе «поставь вот так» (перетаскивание в
    приложении), не теряя того, чего просящий не видел.

    Названные id, которые в списке есть, встают в названном порядке на места,
    которые они и так занимали вместе; неназванные остаются на своих местах.
    Чужие и уже удалённые id молча пропускаются, повторы — по первому
    вхождению. Так день, добавленный ботом, пока телефон держал старый список,
    или день, ждущий «Вернуть» в приложении, не уезжает в конец, а
    перестановка видимых дней не трогает их места.
    """
    present = set(current)
    wanted: list[int] = []
    for item in requested:
        if item in present and item not in wanted:
            wanted.append(item)
    chosen = set(wanted)
    queue = iter(wanted)
    return [next(queue) if item in chosen else item for item in current]


async def set_program_day_order(program_id: int, routine_ids: list[int]) -> None:
    """Поставить дни программы в порядок `routine_ids` (см. arranged_ids).

    Порядок дней — один столбец `day_order`, и пишется он здесь и в
    reorder_program_day под тем же _write_lock: чтение списка и запись
    неделимы, иначе параллельная стрелка в боте посчитала бы позиции по
    устаревшему списку. Номера после записи — 0..n-1 подряд.
    """
    async with _write_lock:
        days = await list_program_days_by_id(program_id)
        current = [d["id"] for d in days]
        order = arranged_ids(current, routine_ids)
        if order == current and all(d["day_order"] == i for i, d in enumerate(days)):
            return
        await conn().executemany(
            "UPDATE routines SET day_order = ? WHERE id = ? AND program_id = ?",
            [(i, day_id, program_id) for i, day_id in enumerate(order)],
        )
        await conn().commit()


async def create_routine(
    user_id: int,
    name: str,
    program_name: Optional[str] = None,
    program_id: Optional[int] = None,
    day_order: Optional[int] = None,
) -> int:
    """One training day. Standalone unless it's given a program.

    `program_id` is the real handle; `program_name` is the older shim, kept
    because several callers still speak in names — it resolves to a program,
    creating one if the user has none by that name. Pass one or the other.
    """
    if program_id is None and program_name:
        program_id = await get_or_create_program(user_id, program_name)
    async with _write_lock:
        db = conn()
        if program_id is not None and day_order is None:
            # Порядок дня считается внутри INSERT, а не отдельным SELECT до него.
            # aiogram обрабатывает апдейты конкурентно, и два быстрых тапа
            # «➕ Добавить день» успевали прочитать один и тот же MAX(day_order)
            # раньше, чем первый вставил строку: оба дня получали один порядок, а
            # «поднять день» после этого переставлял не тот, потому что сортировка
            # становилась неоднозначной. Тот же приём, что в append_set и
            # create_block — там этот же race уже был найден и закрыт.
            cur = await db.execute(
                "INSERT INTO routines (user_id, name, created_at, program_id, day_order) "
                "SELECT ?, ?, ?, ?, COALESCE(MAX(day_order), -1) + 1 "
                "FROM routines WHERE program_id = ?",
                (user_id, name, now_iso(), program_id, program_id),
            )
        else:
            cur = await db.execute(
                "INSERT INTO routines (user_id, name, created_at, program_id, day_order) "
                "VALUES (?, ?, ?, ?, ?)",
                (user_id, name, now_iso(), program_id, day_order or 0),
            )
        await db.commit()
        return cur.lastrowid


async def add_routine_exercise(
    routine_id: int, exercise_id: int, order_index: int, target: Optional[str] = None
) -> None:
    async with _write_lock:
        await conn().execute(
            "INSERT INTO routine_exercises (routine_id, exercise_id, order_index, target) "
            "VALUES (?, ?, ?, ?)",
            (routine_id, exercise_id, order_index, target),
        )
        await conn().commit()


async def append_routine_exercise(
    routine_id: int, exercise_id: int, target: Optional[str] = None
) -> None:
    """Add an exercise to the end of a routine that already exists — the "✏️ edit
    an already-saved program" path, as opposed to add_routine_exercise's use
    building a fresh routine where the caller tracks order_index itself.

    The order_index is chosen inside the INSERT so two exercises added in quick
    succession can't both read the same MAX and land on the same position —
    see create_block.
    """
    async with _write_lock:
        await conn().execute(
            "INSERT INTO routine_exercises (routine_id, exercise_id, order_index, target) "
            "SELECT ?, ?, COALESCE(MAX(order_index), -1) + 1, ? "
            "FROM routine_exercises WHERE routine_id = ?",
            (routine_id, exercise_id, target, routine_id),
        )
        await conn().commit()


async def remove_routine_exercise(routine_exercise_id: int) -> None:
    async with _write_lock:
        await conn().execute("DELETE FROM routine_exercises WHERE id = ?", (routine_exercise_id,))
        await conn().commit()


async def reorder_routine_exercise(routine_exercise_id: int, direction: str) -> None:
    """Переставить упражнение дня относительно соседа: "up" — выше, "down" — ниже.

    По кругу: у первого «выше» отправляет его в конец, у последнего «ниже» — в
    начало. Иначе в редакторе с одной стрелкой (см. keyboards.routine_edit_keyboard)
    первое упражнение было бы намертво приколочено к первому месту, а сдвинуть
    его можно было бы только подняв по очереди все остальные.
    """
    # Под замком ВСЯ операция — по той же причине, что в reorder_program_day
    # выше: порядок считается по прочитанному списку, и чтение, отделённое от
    # записи, даёт при двух одновременных перестановках дубль order_index и
    # дыру на его месте.
    async with _write_lock:
        entry = await get_routine_exercise(routine_exercise_id)
        if entry is None:
            return
        exercises = await list_routine_exercises(entry["routine_id"])
        ids = [ex["id"] for ex in exercises]
        if routine_exercise_id not in ids:
            return
        idx = ids.index(routine_exercise_id)
        if len(ids) < 2:
            return
        neighbor_idx = (idx - 1 if direction == "up" else idx + 1) % len(ids)
        if neighbor_idx == idx:
            return
        a, b = exercises[idx], exercises[neighbor_idx]
        if abs(neighbor_idx - idx) == 1:
            # Обычный шаг — меняем местами с соседом.
            pairs = [(a["id"], b["order_index"]), (b["id"], a["order_index"])]
        else:
            # Перенос через край: остальные сдвигаются на одну позицию, иначе
            # обмен первого с последним перетасовал бы весь список, а не
            # сдвинул на шаг.
            rest = [ex for ex in exercises if ex["id"] != a["id"]]
            order = [*rest, a] if direction == "up" else [a, *rest]
            pairs = [(ex["id"], i) for i, ex in enumerate(order)]
        for ex_id, order_index in pairs:
            await conn().execute(
                "UPDATE routine_exercises SET order_index = ? WHERE id = ?", (order_index, ex_id)
            )
        await conn().commit()


async def set_routine_exercise_order(routine_id: int, item_ids: list[int]) -> None:
    """Поставить упражнения дня в порядок `item_ids` (см. arranged_ids).

    Список — со строками архивных упражнений: list_routine_exercises их
    прячет, но order_index у них есть, и после разархивирования упражнение
    должно вернуться на своё место, а не делить номер с соседом. Тот же
    _write_lock, что у reorder_routine_exercise.
    """
    async with _write_lock:
        cur = await conn().execute(
            "SELECT id, order_index FROM routine_exercises WHERE routine_id = ? "
            "ORDER BY order_index ASC, id ASC",
            (routine_id,),
        )
        rows = await cur.fetchall()
        current = [r["id"] for r in rows]
        order = arranged_ids(current, item_ids)
        if order == current and all(r["order_index"] == i for i, r in enumerate(rows)):
            return
        await conn().executemany(
            "UPDATE routine_exercises SET order_index = ? WHERE id = ? AND routine_id = ?",
            [(i, item_id, routine_id) for i, item_id in enumerate(order)],
        )
        await conn().commit()


async def get_routine_exercise(routine_exercise_id: int) -> Optional[aiosqlite.Row]:
    cur = await conn().execute(
        "SELECT * FROM routine_exercises WHERE id = ?", (routine_exercise_id,)
    )
    return await cur.fetchone()


async def list_routines(user_id: int) -> list[aiosqlite.Row]:
    cur = await conn().execute(
        _ROUTINE_SELECT_COUNTED
        + "WHERE r.user_id = ? ORDER BY r.created_at DESC, r.id DESC",
        (user_id,),
    )
    return await cur.fetchall()


async def list_programs(user_id: int) -> list[aiosqlite.Row]:
    """Multi-day programs the user has saved, one row per program.

    `program_name` is aliased alongside `name` so the callers written against
    the old name-grouped query keep reading; `anchor_id` likewise still points
    at a day, for keyboards that haven't moved to `id` yet.

    Sorted by "when I last actually trained by it", falling back to creation
    time for a program never used: the list is a working set, and a split from
    last spring shouldn't sit above the one you're mid-way through.
    """
    cur = await conn().execute(
        "SELECT p.id, p.id AS program_id, p.name, p.name AS program_name, "
        "p.created_at, p.source, p.source_ref, "
        "COUNT(r.id) AS day_count, MAX(r.id) AS anchor_id, "
        "(SELECT MAX(w.started_at) FROM workouts w JOIN routines rr ON rr.id = w.routine_id "
        "  WHERE rr.program_id = p.id) AS last_trained_at "
        "FROM programs p LEFT JOIN routines r ON r.program_id = p.id "
        "WHERE p.user_id = ? GROUP BY p.id "
        "ORDER BY COALESCE(last_trained_at, p.created_at) DESC, p.id DESC",
        (user_id,),
    )
    return await cur.fetchall()


async def list_recent_programs(
    user_id: int, since: str, limit: int = 3, *, tz_offset: Optional[int] = None
) -> list[dict[str, Any]]:
    """Программы, по которым человек реально тренировался начиная с `since`.

    Считаем по `workouts.routine_id` — по факту проведённых тренировок, а не по
    тому, что лежит в списке программ: на экране «начать тренировку» нужны те
    два-три сплита, между которыми человек ходит сейчас.

    Дни одной программы схлопываются в одну строку (тренировался по «ноги» и по
    «верх» — это одна программа), одиночные шаблоны без программы идут сами по
    себе. `program_id` — чем открывается экран программы; `anchor_id` оставлен
    для старых клавиатур, он же routine последнего пройденного дня.

    `since` — местная дата (окно считается от «сегодня» пользователя), поэтому и
    день тренировки местный: программа, по которой человек тренировался вчера
    вечером, не должна выпадать из «последних» из-за UTC-границы суток.
    """
    day = _local_day("w.started_at", await _tz_offset_of(user_id, tz_offset))
    cur = await conn().execute(
        "SELECT r.id AS routine_id, r.name AS routine_name, r.program_id, "
        "p.name AS program_name, MAX(w.started_at) AS last_started "
        "FROM workouts w JOIN routines r ON r.id = w.routine_id "
        "LEFT JOIN programs p ON p.id = r.program_id "
        f"WHERE w.user_id = ? AND r.user_id = ? AND {day} >= date(?) "
        "GROUP BY r.id ORDER BY MAX(w.started_at) DESC",
        (user_id, user_id, since),
    )
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for row in await cur.fetchall():
        key = f"program:{row['program_id']}" if row["program_id"] else f"routine:{row['routine_id']}"
        if key in seen:
            continue
        seen.add(key)
        out.append(
            {
                "name": row["program_name"] or row["routine_name"],
                "program_id": row["program_id"],
                "routine_id": row["routine_id"],
                "anchor_id": row["routine_id"],
                "last_started": row["last_started"],
            }
        )
        if len(out) >= limit:
            break
    return out


async def list_program_days_by_id(program_id: int) -> list[aiosqlite.Row]:
    """The program's days in the order the user put them in.

    Ordered by `day_order` (id only as a tiebreaker for rows written before the
    column existed) — day order used to be "ascending id", which is why days
    could be added but never moved.
    """
    cur = await conn().execute(
        _ROUTINE_SELECT_COUNTED
        + "WHERE r.program_id = ? ORDER BY r.day_order ASC, r.id ASC",
        (program_id,),
    )
    return await cur.fetchall()


async def list_program_days(user_id: int, program_name: str) -> list[aiosqlite.Row]:
    """By-name shim over list_program_days_by_id, for callers that still hold a
    name rather than an id. Unknown name → no days, never someone else's."""
    program = await find_program_by_name(user_id, program_name)
    if program is None or program["user_id"] != user_id:
        return []
    return await list_program_days_by_id(program["id"])


async def list_standalone_routines(user_id: int) -> list[aiosqlite.Row]:
    """Routines that aren't part of a program — shown directly in the list."""
    cur = await conn().execute(
        _ROUTINE_SELECT_COUNTED
        + "WHERE r.user_id = ? AND r.program_id IS NULL "
        "ORDER BY r.created_at DESC, r.id DESC",
        (user_id,),
    )
    return await cur.fetchall()


async def get_routine(routine_id: int) -> Optional[aiosqlite.Row]:
    cur = await conn().execute(_ROUTINE_SELECT + "WHERE r.id = ?", (routine_id,))
    return await cur.fetchone()


async def list_routine_exercises(routine_id: int) -> list[aiosqlite.Row]:
    """Routine's exercises in order, joined with the (non-archived) exercise display name.

    Exercises archived after being added to the routine are dropped so a routine
    never resurrects something the user removed from their catalog.
    """
    cur = await conn().execute(
        "SELECT re.*, e.display_name FROM routine_exercises re "
        "JOIN exercises e ON e.id = re.exercise_id "
        "WHERE re.routine_id = ? AND e.is_archived = 0 "
        "ORDER BY re.order_index",
        (routine_id,),
    )
    return await cur.fetchall()


async def rename_program_by_id(program_id: int, new_name: str) -> bool:
    """True if renamed, False if the user already has a program by that name.

    The False case used to be a silent merge: `UPDATE routines SET program_name`
    over every day meant renaming «Бета» to «Альфа» quietly folded both into one
    program, with no way back — the UI can't take a day out of a program. Now
    the unique index refuses and the caller gets to ask.
    """
    new_name = new_name.strip()
    async with _write_lock:
        try:
            await conn().execute(
                "UPDATE programs SET name = ?, name_key = ? WHERE id = ?",
                (new_name, _program_key(new_name), program_id),
            )
        except aiosqlite.IntegrityError:
            return False
        await conn().commit()
        return True


async def rename_program(user_id: int, program_name: str, new_name: str) -> bool:
    """By-name shim over rename_program_by_id."""
    program = await find_program_by_name(user_id, program_name)
    if program is None:
        return False
    return await rename_program_by_id(program["id"], new_name)


def _unique_sibling_name(name: str, taken: set[str]) -> str:
    """Имя, не повторяющее уже занятые среди дней той же программы.

    Дни программы — это кнопки на одном экране (keyboards.program_days_keyboard
    и program_day_order_keyboard), и два «День 1» подряд там неразличимы.
    Разводим суффиксом, а не отбрасыванием — состав у дней разный, и терять день
    из-за совпавшего имени было бы куда хуже.
    """
    key = name.strip().lower()
    if key not in taken:
        taken.add(key)
        return name
    for suffix in range(2, 100):
        marker = f" ({suffix})"
        candidate = name[: config.MAX_PROGRAM_NAME_LENGTH - len(marker)].rstrip() + marker
        if candidate.strip().lower() not in taken:
            taken.add(candidate.strip().lower())
            return candidate
    taken.add(key)
    return name


async def merge_programs(user_id: int, source_id: int, target_id: int) -> None:
    """Fold every day of `source_id` into `target_id` and drop the empty shell.

    The explicit version of what renaming one program onto another used to do by
    accident — offered as a choice when rename_program_by_id reports a
    collision, so "actually yes, join them" stays possible.

    Дни из source могут называться так же, как дни, уже стоящие в target, —
    особенно часто, когда сливают программу с её же дубликатом («Дублировать»
    даёт копии те же имена дней). Без переименования итог — несколько дней с
    одинаковой подписью, из которых на экране программы не выбрать нужный.
    """
    source = await get_program(source_id)
    target = await get_program(target_id)
    if source is None or target is None:
        return
    if source["user_id"] != user_id or target["user_id"] != user_id:
        return
    taken = {d["name"].strip().lower() for d in await list_program_days_by_id(target_id)}
    for day in await list_program_days_by_id(source_id):
        name = _unique_sibling_name(day["name"], taken)
        async with _write_lock:
            await conn().execute(
                "UPDATE routines SET program_id = ?, name = ?, day_order = "
                "(SELECT COALESCE(MAX(day_order), -1) + 1 FROM routines WHERE program_id = ?) "
                "WHERE id = ?",
                (target_id, name, target_id, day["id"]),
            )
            await conn().commit()
    async with _write_lock:
        await conn().execute("DELETE FROM programs WHERE id = ?", (source_id,))
        await conn().commit()


async def rename_routine(routine_id: int, name: str) -> None:
    async with _write_lock:
        await conn().execute("UPDATE routines SET name = ? WHERE id = ?", (name, routine_id))
        await conn().commit()


async def replace_program_days(
    user_id: int,
    program_id: int,
    plans: list[dict[str, Any]],
    delete_ids: list[int],
    *,
    rename_to: Optional[str] = None,
    description: Optional[str] = None,
    deload_every_weeks: Optional[int] = None,
) -> tuple[list[int], bool]:
    """Переписать программу одной транзакцией: (id дней по порядку, переименована ли).

    В ту же транзакцию входят переименование (`rename_to`; занятое имя —
    не ошибка, программа остаётся под прежним, флаг False), описание (только
    если непустое) и разгрузка (пишется всегда: не прислали — её нет).
    Откат возвращает программу целиком прежней.

    Каждый план — `{"routine_id": int | None, "name": str, "exercises":
    [(exercise_id, target, progression_json | None), ...]}`. День с `routine_id`
    обновляется НА МЕСТЕ (имя, порядок, состав) — id остаётся тем же, поэтому
    `workouts.routine_id`, «следующий день» и список последних программ не
    теряют историю; без `routine_id` день создаётся. `delete_ids` — лишние
    старые дни. Падение посередине откатывает всё: старая версия цела.
    """
    async with _write_lock:
        db = conn()
        try:
            renamed = False
            if rename_to:
                new_name = rename_to.strip()
                try:
                    await db.execute(
                        "UPDATE programs SET name = ?, name_key = ? WHERE id = ?",
                        (new_name, _program_key(new_name), program_id),
                    )
                    renamed = True
                except aiosqlite.IntegrityError:
                    pass
            if description:
                await db.execute(
                    "UPDATE programs SET description = ? WHERE id = ?",
                    (clean_program_description(description), program_id),
                )
            await db.execute(
                "UPDATE programs SET deload_every_weeks = ? WHERE id = ?",
                (clean_deload_every_weeks(deload_every_weeks), program_id),
            )
            ids: list[int] = []
            for order, plan in enumerate(plans):
                routine_id = plan.get("routine_id")
                if routine_id is None:
                    cur = await db.execute(
                        "INSERT INTO routines (user_id, name, created_at, program_id, day_order) "
                        "VALUES (?, ?, ?, ?, ?)",
                        (user_id, plan["name"], now_iso(), program_id, order),
                    )
                    routine_id = cur.lastrowid
                else:
                    await db.execute(
                        "UPDATE routines SET name = ?, day_order = ? WHERE id = ? AND program_id = ?",
                        (plan["name"], order, routine_id, program_id),
                    )
                    await db.execute(
                        "DELETE FROM routine_exercises WHERE routine_id = ?", (routine_id,)
                    )
                for index, (exercise_id, target, progression) in enumerate(plan["exercises"]):
                    await db.execute(
                        "INSERT INTO routine_exercises "
                        "(routine_id, exercise_id, order_index, target, progression) "
                        "VALUES (?, ?, ?, ?, ?)",
                        (routine_id, exercise_id, index, target, progression),
                    )
                ids.append(routine_id)
            for old_id in delete_ids:
                await db.execute("DELETE FROM routine_exercises WHERE routine_id = ?", (old_id,))
                await db.execute(
                    "DELETE FROM routines WHERE id = ? AND program_id = ?", (old_id, program_id)
                )
            await db.commit()
        except Exception:
            await db.rollback()
            raise
    return ids, renamed


async def delete_routine(routine_id: int) -> None:
    """Delete one day. If it was the last day of its program, the program goes
    too — an empty program is a row nothing can be done with, and it would sit
    in the list reading «· 0 дней»."""
    routine = await get_routine(routine_id)
    program_id = routine["program_id"] if routine else None
    async with _write_lock:
        db = conn()
        await db.execute("DELETE FROM routine_exercises WHERE routine_id = ?", (routine_id,))
        await db.execute("DELETE FROM routines WHERE id = ?", (routine_id,))
        await db.commit()
    if program_id is not None and not await list_program_days_by_id(program_id):
        async with _write_lock:
            await conn().execute("DELETE FROM programs WHERE id = ?", (program_id,))
            await conn().commit()


async def delete_program_by_id(program_id: int) -> None:
    """Delete a program and every day belonging to it."""
    async with _write_lock:
        db = conn()
        day_ids = [
            r["id"] for r in await (
                await db.execute("SELECT id FROM routines WHERE program_id = ?", (program_id,))
            ).fetchall()
        ]
        for day_id in day_ids:
            await db.execute("DELETE FROM routine_exercises WHERE routine_id = ?", (day_id,))
        await db.execute("DELETE FROM routines WHERE program_id = ?", (program_id,))
        await db.execute("DELETE FROM programs WHERE id = ?", (program_id,))
        await db.commit()


async def delete_program(user_id: int, program_name: str) -> None:
    """By-name shim over delete_program_by_id."""
    program = await find_program_by_name(user_id, program_name)
    if program is not None:
        await delete_program_by_id(program["id"])


async def _find_global_template_by_name(name: str) -> Optional[aiosqlite.Row]:
    """Case-insensitive (Cyrillic-safe, ё=е) match of a global template by its bare name.

    Имя шаблона в базе — русская идентичность навсегда (`_sync_exercise_templates`),
    а англоязычному атлету бот показывает перевод. Поэтому сначала пробуем как
    есть, а потом — как ПОКАЗАННОЕ имя, переведя его обратно в идентичность
    (`seed_data.canonical_exercise_name`). Без второго шага английское имя из
    нашего же каталога не резолвилось никуда: в состав программы оно не
    попадало, а недельный объём по группам считался только по своим
    упражнениям, и тренер называл атлету заниженное число.
    """
    cur = await conn().execute(
        "SELECT * FROM exercises WHERE is_template = 1 AND user_id IS NULL"
    )
    rows = await cur.fetchall()
    for needle in _exercise_name_candidates(name):
        for r in rows:
            if _fold_exercise_name(r["name"] or "") == needle:
                return r
    return None


async def find_global_templates_by_names(names: list[str]) -> dict[str, aiosqlite.Row]:
    """Пакетный _find_global_template_by_name: имя → шаблон каталога тем же
    сравнением (регистр, ё=е, пробелы по краям, английское показанное имя →
    русская идентичность), но одним чтением шаблонов на весь список, а не
    по запросу на имя — импорт приносит сотни названий за раз. Имена без
    совпадения в словарь не попадают."""
    cur = await conn().execute(
        "SELECT * FROM exercises WHERE is_template = 1 AND user_id IS NULL ORDER BY id"
    )
    by_fold: dict[str, aiosqlite.Row] = {}
    for r in await cur.fetchall():
        by_fold.setdefault(_fold_exercise_name(r["name"] or ""), r)
    result: dict[str, aiosqlite.Row] = {}
    for name in names:
        for needle in _exercise_name_candidates(name):
            if needle in by_fold:
                result[name] = by_fold[needle]
                break
    return result


def _exercise_name_candidates(name: str) -> list[str]:
    """Свёрнутые имена, под которыми стоит искать шаблон: как дали и как
    идентичность, если дали показанное (переведённое) имя."""
    candidates = [_fold_exercise_name(name)]
    canonical = canonical_exercise_name(name)
    if canonical is not None:
        folded = _fold_exercise_name(canonical)
        if folded not in candidates:
            candidates.append(folded)
    return candidates


async def get_or_create_user_exercise_by_name(user_id: int, name: str) -> Optional[int]:
    """Resolve an exercise name to a user-owned exercise id, for instantiating a
    ready-made program (see create_routine_from_program).

    Returns an existing user exercise if there is one, otherwise forks the global
    template of that name into the user's catalog and returns the fork. Returns
    None only if the name matches neither — programs reference template names, so
    in practice resolution always succeeds.

    A freshly forked exercise is flagged seeded_from_program so the exercise
    lists (list_user_exercises*) can hide it again if the program/routine that
    introduced it gets deleted before the user ever actually trains it.
    """
    existing = await find_exercise_by_name(user_id, name)
    if existing:
        return existing["id"]
    template = await _find_global_template_by_name(name)
    if template is not None:
        # `name` here is always the template's Russian catalog name (programs
        # store that, never a localized display name — see the seed_data
        # module docstring), so `find_exercise_by_name` above only catches a
        # user whose OWN name/display_name happens to equal it. It misses an
        # earlier fork of this same template on another language: that fork's
        # display_name is localized, not Russian. Checking `original_name` —
        # the fork's identity, always the template's Russian name regardless
        # of language — catches it. Skipping this check would still avoid a
        # duplicate row (fork_exercise_from_template dedups on original_name
        # too), but this wrapper would then stamp seeded_from_program = 1 on
        # the user's real, already-used exercise — corrupting a flag whose
        # whole point is telling a leftover apart from one actually trained.
        existing = await find_exercise_by_original_name(user_id, template["name"])
        if existing is not None:
            return existing["id"]
        ex_id = await fork_exercise_from_template(user_id, template["id"])
        async with _write_lock:
            await conn().execute(
                "UPDATE exercises SET seeded_from_program = 1 WHERE id = ?", (ex_id,)
            )
            await conn().commit()
        return ex_id
    return None


async def create_exercise_matching_catalog_name(
    user_id: int, name: str, catalog_name: str
) -> Optional[int]:
    """Create the user's own exercise under `name` — their own spelling, e.g. a
    migrated app's original name ("Bench Press (Barbell)") — but link it to
    `catalog_name`'s template for its photo and technique description.

    Unlike fork_exercise_from_template, the display name is NOT overwritten
    with the template's: a CSV import (see
    ai_trainer.match_exercise_names_to_catalog) brings names the person may
    still recognize their history by, and silently rewriting "Bench Press
    (Barbell)" to "Жим штанги лёжа" would erase that on the way in. The link
    goes through `original_name` instead — the same rename-proof key
    exercise_media.catalog_key already uses to survive a manual rename.

    Returns None if catalog_name doesn't match any template. If `name`
    already exists as the user's own exercise, returns its id untouched —
    an existing exercise's media link isn't something a later import should
    silently repoint.
    """
    template = await _find_global_template_by_name(catalog_name)
    if template is None:
        return None
    existing = await find_exercise_by_name(user_id, name)
    if existing is not None:
        return existing["id"]
    ex_id = await create_exercise(
        user_id, name, template["primary_group_id"],
        template["equipment"], bool(template["unilateral"]), template["attachment"],
    )
    async with _write_lock:
        await conn().execute(
            "UPDATE exercises SET original_name = ?, bodyweight_load = ?, bodyweight_factor = ? "
            "WHERE id = ?",
            (template["name"], template["bodyweight_load"], template["bodyweight_factor"], ex_id),
        )
        await conn().commit()
    # Кардио — тоже свойство движения: форк «Бега на дорожке» меряется
    # временем. Своё упражнение с подходами под тем же именем не трогаем.
    if template["measure"]:
        await set_exercise_measure(ex_id, template["measure"])
    return ex_id


async def exercise_group_name(user_id: int, name: str) -> Optional[str]:
    """Группа мышц упражнения по имени — тем же порядком, что resolve_exercise_name.

    Нужна, чтобы посчитать недельный объём предложенной программы кодом: раньше
    это число называла сама модель по своему же черновику и ошибалась (обещала
    ~12 подходов на грудь в программе, где их 19).
    """
    row = await find_exercise_by_name(user_id, name) or await _find_global_template_by_name(name)
    if row is None or row["primary_group_id"] is None:
        return None
    cur = await conn().execute(
        "SELECT name FROM muscle_groups WHERE id = ?", (row["primary_group_id"],)
    )
    group = await cur.fetchone()
    return group["name"] if group else None


async def exercise_template_identity(user_id: int, name: str) -> Optional[str]:
    """Каноническое русское имя шаблона, стоящего за названием, — тем же
    порядком, что exercise_group_name (сначала своё, потом глобальный шаблон).

    Своё упражнение отдаёт `original_name` (форк шаблона помнит его на любом
    языке), шаблон — своё `name`. Своё упражнение без шаблона — None. Нужна
    для подсчёта объёма программы по мишеням внутри группы
    (`seed_data.EXERCISE_MUSCLE_TARGET` ключуется идентичностью, а не показом).
    """
    own = await find_exercise_by_name(user_id, name)
    if own is not None:
        return own["original_name"] or None
    template = await _find_global_template_by_name(name)
    return template["name"] if template is not None else None


async def resolve_exercise_name(user_id: int, name: str) -> tuple[Optional[str], Optional[str]]:
    """См. resolve_exercise_identity — то же без идентичности."""
    source, display_name, _identity = await resolve_exercise_identity(user_id, name)
    return source, display_name


async def resolve_exercise_identity(
    user_id: int, name: str
) -> tuple[Optional[str], Optional[str], Optional[str]]:
    """Куда ляжет название упражнения, ничего при этом не создавая.

    Read-only двойник get_or_create_user_exercise_by_name: тем же порядком
    (сначала своё, потом глобальный шаблон) проверяет, резолвится ли имя
    вообще, и возвращает ("own"|"template", каноничное display_name,
    идентичность — original_name/имя шаблона) либо (None, None, None). Нужен AI-тренеру, чтобы показать состав предлагаемой
    программы до того, как пользователь согласился её сохранить, — предложение
    не должно форкать пользователю упражнения (см. ai_trainer.propose_program).

    Для ветки "template" имя локализуется (`seed_data.localized_exercise_name`)
    так же, как его покажет реальный форк (`fork_exercise_from_template`) — а
    отдавать `template["display_name"]` сырым (он в базе навсегда русский, см.
    `_sync_exercise_templates`) значило бы, что превью программы у
    англоязычного показывает русское имя, а сохранённая программа — английское.

    Тот же порядок identity-проверки, что и в get_or_create_user_exercise_by_name:
    если шаблон нашёлся, но пользователь уже когда-то его форкнул (на любом
    языке — `original_name` форка от языка не зависит), это "own", а не
    "template" — иначе превью врало бы «добавлю новое», хотя реально ничего
    новое не создастся.
    """
    existing = await find_exercise_by_name(user_id, name)
    if existing is not None:
        return "own", existing["display_name"], existing["original_name"]
    template = await _find_global_template_by_name(name)
    if template is not None:
        existing = await find_exercise_by_original_name(user_id, template["name"])
        if existing is not None:
            return "own", existing["display_name"], existing["original_name"]
        user = await get_user(user_id)
        lang = user["lang"] if user is not None else "ru"
        return "template", localized_exercise_name(template["display_name"], lang), template["name"]
    return None, None, None


async def count_routines(user_id: int) -> int:
    cur = await conn().execute("SELECT COUNT(*) FROM routines WHERE user_id = ?", (user_id,))
    row = await cur.fetchone()
    return row[0]


async def routine_budget(user_id: int, adding: int, freeing: int = 0) -> Optional[str]:
    """None if `adding` more days fit, else the message to show the user.

    The cap existed but only the AI-trainer path checked it, so the catalog,
    the importer and "save from a workout" each walked straight past it — and
    then the AI path started refusing on a total it hadn't created. One helper,
    called from all four doors.

    `freeing` is how many of the user's current days this operation replaces
    (an AI edit swapping a program's days for new ones): without it, editing a
    program to the same size hits the ceiling just because the old version is
    still there.
    """
    existing = await count_routines(user_id)
    if existing - freeing + adding <= config.MAX_ROUTINES_PER_USER:
        return None
    # Текст показывается алертом (callback.answer(..., show_alert=True) у всех
    # четырёх вызывающих), то есть это экран, а не служебная строка, — язык
    # берётся из контекста запроса.
    return i18n.t("limit.routines", existing=existing, cap=config.MAX_ROUTINES_PER_USER)


async def set_routine_exercise_target(routine_exercise_id: int, target: Optional[str]) -> None:
    """Change the sets×reps scheme in place.

    Without this, changing «3×10» to «4×8» meant removing the exercise (behind a
    confirmation), adding it again — where it lands at the end — and walking it
    back up with the arrows.

    Сюда приходит только ручной редактор (AI-путь пишет target при вставке
    строки), и ручная правка схемы означает «теперь по-моему»: правило
    прогрессии из программы сбрасывается вместе со старой схемой — иначе
    человек, сменивший «3×8-10» на «5×5», продолжал бы получать подсказку
    «🎯 Цель — по программе» из правила, которое, по его мнению, стёр.
    """
    async with _write_lock:
        await conn().execute(
            "UPDATE routine_exercises SET target = ?, progression = NULL WHERE id = ?",
            (target, routine_exercise_id),
        )
        await conn().commit()


async def set_routine_exercise_progression(
    routine_exercise_id: int, progression: Optional[str]
) -> None:
    """Store the progression rule as JSON (see the `progression` column).

    «Закрыл верх диапазона — добавь 2.5кг» used to live only in the trainer's
    prose and died with the chat; here it survives to the session where it
    actually matters.
    """
    async with _write_lock:
        await conn().execute(
            "UPDATE routine_exercises SET progression = ? WHERE id = ?",
            (progression, routine_exercise_id),
        )
        await conn().commit()


async def exercise_progression_kind(exercise_id: int) -> str:
    """Вид нагрузки упражнения для подсказки «🎯 Цель» (seed_data.progression_kind):
    по идентичности — original_name, а не показанному имени, так что
    английское «Plank» и переименованная своя «Планка» считаются одинаково."""
    cur = await conn().execute(
        "SELECT original_name FROM exercises WHERE id = ?", (exercise_id,)
    )
    row = await cur.fetchone()
    return progression_kind(row["original_name"] if row else None)


async def progression_rule_for_workout(workout_id: int, exercise_id: int) -> Optional[dict]:
    """Правило прогрессии, которое прописала программа этой тренировки.

    None, если тренировка не по программе, упражнения в её дне нет или правило
    не записано, — тогда подсказка веса считает по умолчанию, как и раньше
    (analytics.suggest_progression). Без этой выборки правило оставалось
    записанным и показанным в превью, но на экране записи подхода не
    участвовало ни в чём.
    """
    cur = await conn().execute(
        "SELECT re.progression FROM workouts w "
        "JOIN routine_exercises re ON re.routine_id = w.routine_id "
        "WHERE w.id = ? AND re.exercise_id = ? AND re.progression IS NOT NULL",
        (workout_id, exercise_id),
    )
    row = await cur.fetchone()
    if row is None:
        return None
    try:
        rule = json.loads(row["progression"])
    except (TypeError, ValueError):
        return None
    return rule if isinstance(rule, dict) else None


async def deload_week_for_workout(workout_id: int) -> bool:
    """Идёт ли эта тренировка в неделю разгрузки своей программы.

    Правило нарочно такое, чтобы его можно было пересказать словами: недели
    считаются календарные (с понедельника) от той, в которую программу
    сохранили, и разгрузочная — каждая N-я (N = programs.deload_every_weeks),
    см. analytics.is_deload_week. False — тренировка не по программе, у
    программы нет разгрузки или неделя обычная.
    """
    cur = await conn().execute(
        "SELECT w.started_at, p.created_at, p.deload_every_weeks FROM workouts w "
        "JOIN routines r ON r.id = w.routine_id JOIN programs p ON p.id = r.program_id "
        "WHERE w.id = ?",
        (workout_id,),
    )
    row = await cur.fetchone()
    if row is None or not row["deload_every_weeks"]:
        return False
    try:
        started = dt.date.fromisoformat(row["started_at"][:10])
        created = dt.date.fromisoformat(row["created_at"][:10])
    except (TypeError, ValueError):
        return False
    return analytics.is_deload_week(created, started, row["deload_every_weeks"])


async def program_day_history(program_id: int) -> dict[int, tuple[str, int]]:
    """For each day of the program: (last time it was trained, how many times).

    Read off `workouts.routine_id`, which has been recorded since the column
    existed and until now fed exactly one screen. It's what «какой сегодня день»
    and «ноги ты делал дважды за полтора месяца» are both built from.

    Только завершённые тренировки: голый тап «▶️ День 1», брошенный в
    раздевалке, — не сессия. Без фильтра экран программы писал «сегодня»
    про день, который не сделан, и навсегда перепрыгивал его в «дальше по
    кругу», а инструмент adherence AI-тренера считал такие тапы посещениями.
    """
    cur = await conn().execute(
        "SELECT r.id AS routine_id, MAX(w.started_at) AS last_started, COUNT(*) AS times "
        "FROM routines r JOIN workouts w ON w.routine_id = r.id "
        "WHERE r.program_id = ? AND w.status = 'finished' GROUP BY r.id",
        (program_id,),
    )
    return {row["routine_id"]: (row["last_started"], row["times"]) for row in await cur.fetchall()}


async def program_total_workouts(program_id: int) -> int:
    """How many finished workouts were ever done by this program — across every
    day, including days since deleted (see workouts.program_id, находка 22).
    Unlike program_day_history, this doesn't need the routines row to still
    exist, so deleting a day never quietly shrinks it."""
    cur = await conn().execute(
        "SELECT COUNT(*) AS n FROM workouts WHERE program_id = ? AND status = 'finished'",
        (program_id,),
    )
    row = await cur.fetchone()
    return row["n"] if row else 0


async def next_program_day(program_id: int) -> Optional[aiosqlite.Row]:
    """Which day is due next — the thing the user otherwise has to remember.

    The day after the most recently trained one, wrapping round; the first day
    if the program has never been used. Deliberately a suggestion computed from
    history rather than a stored cursor: nothing to get stuck, and a session
    logged out of order fixes itself next time.
    """
    days = await list_program_days_by_id(program_id)
    if not days:
        return None
    history = await program_day_history(program_id)
    trained = [(history[d["id"]][0], i) for i, d in enumerate(days) if d["id"] in history]
    if not trained:
        return days[0]
    _, last_index = max(trained)
    return days[(last_index + 1) % len(days)]


async def create_routine_from_program(
    user_id: int,
    name: str,
    exercise_names: list[str | tuple[str, Optional[str]]],
    program_name: Optional[str] = None,
    program_id: Optional[int] = None,
    revived: Optional[list[int]] = None,
) -> int:
    """Instantiate one ready-made program day as a routine.

    Each exercise name is resolved to the user's own copy (forking the global
    template when missing). Duplicate or unresolvable names are skipped so the
    routine stays clean.

    Each item may be a bare name, or an (name, target) tuple carrying the
    program's recommended sets×reps for that exercise (e.g. "4×6–8") — stored on
    the routine_exercises row so it can be shown again both on the routine and
    while logging a workout started from it. Programs the AI trainer builds land
    here the same way, carrying the target it picked (ai_trainer.propose_program).

    `program_id` (or the older `program_name`) groups the created day with the
    program's other days — see create_routine.

    `revived` (list to fill, only the catalog passes it —
    seed_data.instantiate_program): the resolver finds the athlete's copy
    archived or not, but list_routine_exercises hides archived ones, so the
    day used to lose that exercise without a word. When given, every archived
    exercise the day uses is brought back from the archive and its id is
    appended here, in day order, so the caller can say so.
    """
    routine_id = await create_routine(user_id, name, program_name, program_id=program_id)
    seen: set[int] = set()
    order = 0
    for item in exercise_names:
        ex_name, target = item if isinstance(item, tuple) else (item, None)
        ex_id = await get_or_create_user_exercise_by_name(user_id, ex_name)
        if ex_id is None or ex_id in seen:
            continue
        seen.add(ex_id)
        await add_routine_exercise(routine_id, ex_id, order, target)
        order += 1
    if revived is not None and seen:
        ordered = [row["exercise_id"] for row in await _archived_in_routine(routine_id)]
        if ordered:
            async with _write_lock:
                await conn().executemany(
                    "UPDATE exercises SET is_archived = 0 WHERE id = ?", [(i,) for i in ordered]
                )
                await conn().commit()
            revived.extend(i for i in ordered if i not in revived)
    return routine_id


async def _archived_in_routine(routine_id: int) -> list[aiosqlite.Row]:
    cur = await conn().execute(
        "SELECT re.exercise_id FROM routine_exercises re "
        "JOIN exercises e ON e.id = re.exercise_id "
        "WHERE re.routine_id = ? AND e.is_archived = 1 ORDER BY re.order_index",
        (routine_id,),
    )
    return await cur.fetchall()



async def workout_exercise_targets(workout_id: int) -> dict[int, str]:
    """«4×8» per exercise, read off what was actually logged in that session.

    A program snapshotted from a workout used to arrive with no scheme at all —
    the one creation path out of four that didn't set `target` — even though the
    sets were sitting right there. Reps that varied across the sets become a
    range («4×6–8»); a single set is «1×8».
    """
    cur = await conn().execute(
        "SELECT s.exercise_id, s.reps FROM sets s "
        "JOIN workout_blocks wb ON wb.id = s.block_id "
        "WHERE wb.workout_id = ? AND s.duration_sec IS NULL ORDER BY s.id",
        (workout_id,),
    )
    reps_by_exercise: dict[int, list[int]] = {}
    for row in await cur.fetchall():
        reps_by_exercise.setdefault(row["exercise_id"], []).append(row["reps"])
    targets: dict[int, str] = {}
    for ex_id, reps in reps_by_exercise.items():
        low, high = min(reps), max(reps)
        targets[ex_id] = f"{len(reps)}×{low}" if low == high else f"{len(reps)}×{low}–{high}"
    return targets


async def create_routine_from_workout(
    user_id: int,
    workout_id: int,
    name: str,
    program_id: Optional[int] = None,
    with_targets: bool = True,
) -> int:
    """Snapshot a finished workout's exercises (in block order, de-duplicated) as a routine.

    `with_targets` fills each exercise's scheme from the sets that were actually
    done (see workout_exercise_targets); `program_id` makes the snapshot a day
    of an existing program instead of a standalone routine, which is how an A/B
    split that was only ever trained, never saved, becomes one program.
    """
    routine_id = await create_routine(user_id, name, program_id=program_id)
    targets = await workout_exercise_targets(workout_id) if with_targets else {}
    seen: set[int] = set()
    order = 0
    for block in await list_blocks_for_workout(workout_id):
        for be in await get_block_exercises(block["id"]):
            ex_id = be["exercise_id"]
            if ex_id in seen:
                continue
            seen.add(ex_id)
            await add_routine_exercise(routine_id, ex_id, order, targets.get(ex_id))
            order += 1
    return routine_id


# ---------- export ----------

async def export_rows_for_user(user_id: int) -> list[aiosqlite.Row]:
    cur = await conn().execute(
        "SELECT w.started_at, e.display_name AS exercise, "
        "s.round_index, s.weight, s.reps, s.rpe "
        "FROM sets s "
        "JOIN workout_blocks bt ON bt.id = s.block_id "
        "JOIN workouts w ON w.id = bt.workout_id "
        "JOIN exercises e ON e.id = s.exercise_id "
        "WHERE w.user_id = ? AND w.status = 'finished' "
        "ORDER BY w.started_at, s.id",
        (user_id,),
    )
    return await cur.fetchall()


# ---------- полная выгрузка (full_export.py) ----------
#
# Всё, что атлет завёл сам, по разделам архива. Каждый запрос — строго по
# своему user_id/telegram_id: в архив не попадает ничего чужого. Строки отдаются
# порциями (`_iter_rows`), а не fetchall: у многолетнего дневника десятки
# тысяч подходов, и держать их все в памяти ради записи в файл незачем.

_EXPORT_CHUNK = 500


async def _iter_rows(sql: str, params: tuple):
    cur = await conn().execute(sql, params)
    try:
        while True:
            rows = await cur.fetchmany(_EXPORT_CHUNK)
            if not rows:
                return
            for row in rows:
                yield row
    finally:
        await cur.close()


def iter_export_workout_rows(user_id: int):
    """Подходы всех тренировок — законченных и идущей, — с заметкой к
    тренировке и к упражнению. Тренировка без подходов, но с заметкой, и
    заметка к упражнению без единого подхода приходят своей строкой с пустыми
    полями подхода: иначе текст, который атлет написал, пропал бы из архива.
    У кардио-подхода — `duration_sec`/`distance_m` (у силового NULL)."""
    sql = (
        "SELECT * FROM ("
        " SELECT w.id AS workout_id, w.started_at, w.finished_at, w.status, w.title,"
        "  w.note AS workout_note, e.display_name AS exercise, en.note AS exercise_note,"
        "  s.round_index, s.weight, s.reps, s.rpe, s.id AS sort_id,"
        "  s.duration_sec, s.distance_m"
        " FROM sets s"
        " JOIN workout_blocks b ON b.id = s.block_id"
        " JOIN workouts w ON w.id = b.workout_id"
        " JOIN exercises e ON e.id = s.exercise_id"
        " LEFT JOIN exercise_notes en ON en.workout_id = w.id AND en.exercise_id = s.exercise_id"
        " WHERE w.user_id = ?"
        " UNION ALL"
        " SELECT w.id, w.started_at, w.finished_at, w.status, w.title, w.note,"
        "  e.display_name, en.note, NULL, NULL, NULL, NULL, NULL, NULL, NULL"
        " FROM exercise_notes en"
        " JOIN workouts w ON w.id = en.workout_id"
        " JOIN exercises e ON e.id = en.exercise_id"
        " WHERE w.user_id = ? AND NOT EXISTS ("
        "  SELECT 1 FROM sets s2 JOIN workout_blocks b2 ON b2.id = s2.block_id"
        "  WHERE b2.workout_id = w.id AND s2.exercise_id = en.exercise_id)"
        " UNION ALL"
        " SELECT w.id, w.started_at, w.finished_at, w.status, w.title, w.note,"
        "  NULL, NULL, NULL, NULL, NULL, NULL, NULL, NULL, NULL"
        " FROM workouts w"
        " WHERE w.user_id = ? AND COALESCE(TRIM(w.note), '') != ''"
        " AND NOT EXISTS (SELECT 1 FROM sets s3 JOIN workout_blocks b3 ON b3.id = s3.block_id"
        "  WHERE b3.workout_id = w.id)"
        " AND NOT EXISTS (SELECT 1 FROM exercise_notes en3 WHERE en3.workout_id = w.id)"
        ") ORDER BY started_at, workout_id, sort_id IS NULL, sort_id"
    )
    return _iter_rows(sql, (user_id, user_id, user_id))


def iter_export_bodyweight_rows(user_id: int):
    return _iter_rows(
        "SELECT logged_at, weight FROM bodyweight_logs WHERE telegram_id = ? ORDER BY logged_at, id",
        (user_id,),
    )


def iter_export_program_rows(user_id: int):
    """Программы → дни → упражнения → схема, по строке на упражнение дня.
    Программа без дней и день без упражнений — строкой с пустым хвостом.
    `source_ref` (у программы из визитки там чужой @username) не выгружаем."""
    return _iter_rows(
        "SELECT p.id AS program_id, p.name AS program, p.description AS program_description,"
        " p.source AS program_source, p.deload_every_weeks, p.created_at,"
        " r.id AS day_id, r.name AS day, r.day_order,"
        " re.order_index AS exercise_order, e.display_name AS exercise,"
        " re.target, re.progression"
        " FROM programs p"
        " LEFT JOIN routines r ON r.program_id = p.id AND r.user_id = p.user_id"
        " LEFT JOIN routine_exercises re ON re.routine_id = r.id"
        " LEFT JOIN exercises e ON e.id = re.exercise_id"
        " WHERE p.user_id = ?"
        " ORDER BY p.created_at, p.id, r.day_order, r.id, re.order_index, re.id",
        (user_id,),
    )


def iter_export_exercise_rows(user_id: int):
    return _iter_rows(
        "SELECT e.id, e.display_name, e.original_name, g.name AS group_name, e.equipment,"
        " e.unilateral, e.bodyweight_load, e.notes, e.description, e.is_archived, e.created_at"
        " FROM exercises e LEFT JOIN muscle_groups g ON g.id = e.primary_group_id"
        " WHERE e.user_id = ? AND e.is_template = 0 ORDER BY e.id",
        (user_id,),
    )


async def export_exercise_aliases(user_id: int) -> dict[int, list[str]]:
    cur = await conn().execute(
        "SELECT exercise_id, folded_name FROM exercise_aliases WHERE user_id = ? "
        "ORDER BY exercise_id, folded_name",
        (user_id,),
    )
    out: dict[int, list[str]] = {}
    for row in await cur.fetchall():
        out.setdefault(row["exercise_id"], []).append(row["folded_name"])
    return out


def iter_export_food_rows(user_id: int):
    return _iter_rows(
        "SELECT eaten_on, description, details, calories, protein, fat, carbs, source, created_at"
        " FROM food_entries WHERE telegram_id = ? ORDER BY eaten_on, id",
        (user_id,),
    )


def iter_export_coach_comment_rows(user_id: int):
    """Комментарии тренера к СВОИМ тренировкам атлета — тот же текст, что он
    видит под тренировкой (GET /v1/workouts/{id}/coach-comments). Кто тренер,
    в выгрузку не идёт: это уже данные другого человека."""
    return _iter_rows(
        "SELECT w.started_at AS workout_started_at, c.created_at, c.text"
        " FROM coach_comments c JOIN workouts w ON w.id = c.workout_id"
        " WHERE c.client_id = ? AND w.user_id = ? ORDER BY w.started_at, c.id",
        (user_id, user_id),
    )


# ---------- admin: daily stats & backup ----------

async def daily_workout_stats(date_str: str) -> dict[str, int]:
    """Distinct users and total workouts finished on a given calendar day (YYYY-MM-DD)."""
    cur = await conn().execute(
        "SELECT COUNT(DISTINCT user_id), COUNT(*) FROM workouts "
        "WHERE status = 'finished' AND date(finished_at) = ?",
        (date_str,),
    )
    users, workouts = await cur.fetchone()
    return {"users": users, "workouts": workouts}


async def daily_trained_users(date_str: str) -> list[dict]:
    """Кто именно закрыл тренировку в этот календарный день — для суточного
    отчёта админу: одних цифр недостаточно, чтобы узнать своих людей в лицо."""
    cur = await conn().execute(
        "SELECT u.telegram_id AS telegram_id, u.username AS username, "
        "COUNT(*) AS workouts, "
        # Какая по счёту у атлета последняя тренировка дня — среди закрытых у
        # нас, без перенесённой истории: «первая» в отчёте — новичок, а не
        # переехавший из Hevy с сотней тренировок.
        "(SELECT COUNT(*) FROM workouts w2 WHERE w2.user_id = u.telegram_id "
        f"AND w2.status = 'finished' AND NOT {IMPORTED_WORKOUT_SQL.replace('import_batch_id', 'w2.import_batch_id').replace('source', 'w2.source')} "
        "AND date(w2.finished_at) <= ?) AS ordinal "
        "FROM workouts w JOIN users u ON u.telegram_id = w.user_id "
        "WHERE w.status = 'finished' AND date(w.finished_at) = ? "
        "GROUP BY u.telegram_id ORDER BY workouts DESC, u.telegram_id",
        (date_str, date_str),
    )
    return await cur.fetchall()


async def count_finished_workouts_between(since: str, until: str) -> tuple[int, int]:
    """(тренировок, людей) — сколько закрыли за отрезок и сколько человек их закрыло.

    Отрезком, а не календарной датой (в отличие от daily_workout_stats): сутки
    админского разбора — московские, а finished_at лежит по UTC.
    """
    cur = await conn().execute(
        "SELECT COUNT(*), COUNT(DISTINCT user_id) FROM workouts "
        "WHERE status = 'finished' AND finished_at >= ? AND finished_at < ?",
        (since, until),
    )
    workouts, users = await cur.fetchone()
    return workouts, users


async def site_week_numbers(since: str, exclude: set[int]) -> dict[str, float]:
    """Живые цифры для «недели в подвале» на главной сайта (site_numbers.py):
    закрытые тренировки, записанные подходы и поднятые килограммы с `since`
    (UTC ISO). Импорт не считается (его подходы созданы в момент загрузки, а
    сделаны когда угодно), свои аккаунты и демо прогонов — тоже. Фунты
    переводятся в кг."""
    marks = ", ".join("?" for _ in exclude) or "-1"  # NOT IN (NULL) не пропускает никого
    demo = "SELECT user_id FROM auth_identities WHERE provider = 'review_demo'"
    cur = await conn().execute(
        f"SELECT COUNT(*), COUNT(DISTINCT user_id) FROM workouts WHERE status = 'finished' AND finished_at >= ? "
        f"AND import_batch_id IS NULL AND user_id NOT IN ({marks}) AND user_id NOT IN ({demo})",
        (since, *exclude),
    )
    workouts, athletes = await cur.fetchone()
    cur = await conn().execute(
        "SELECT COUNT(*), COALESCE(SUM(COALESCE(s.load_weight, s.weight) * s.reps "
        f"* CASE WHEN u.unit = 'lb' THEN {1 / config.LB_PER_KG!r} ELSE 1 END), 0) "
        "FROM sets s JOIN workout_blocks b ON b.id = s.block_id JOIN workouts w ON w.id = b.workout_id "
        "JOIN users u ON u.telegram_id = w.user_id "
        f"WHERE s.created_at >= ? AND w.import_batch_id IS NULL AND w.user_id NOT IN ({marks}) AND w.user_id NOT IN ({demo})",
        (since, *exclude),
    )
    sets, kg = await cur.fetchone()
    return {"workouts": workouts or 0, "athletes": athletes or 0, "sets": sets or 0, "kg": float(kg or 0)}


async def site_crowd_sessions(since: str, exclude: set[int]) -> list[tuple]:
    """Сырьё для обезличенных цифр сайта (site_crowd.py): по строке на
    упражнение каталога в каждой закрытой тренировке с `since` (UTC ISO).

    Строка: (user_id, workout_id, started_at, идентичность упражнения
    (`exercises.original_name`), bodyweight_load, подходов в тренировке, вес
    самого тяжёлого подхода в кг, повторы в нём, пол атлета, последний вес
    тела атлета в кг или None). Свои аккаунты и демо — мимо (`exclude` плюс
    все входы review_demo). Фунты переводятся в кг. Свои упражнения без
    идентичности каталога не попадают: сравнивать их не с чем.

    Перенесённая история (импорт) считается: это настоящие тренировки
    атлета, а не опыт с нашим вводом. Наружу из этой функции ничего не
    уходит — её читает только site_crowd, который режет всё ниже порога."""
    marks = ", ".join("?" for _ in exclude) or "-1"
    demo = "SELECT user_id FROM auth_identities WHERE provider = 'review_demo'"
    to_kg = f"CASE WHEN u.unit = 'lb' THEN {1 / config.LB_PER_KG!r} ELSE 1 END"
    cur = await conn().execute(
        "SELECT w.user_id, w.id, w.started_at, e.original_name, MAX(e.bodyweight_load), COUNT(*), "
        f"MAX(COALESCE(s.load_weight, s.weight) * {to_kg}), s.reps, u.gender, "
        f"(SELECT bl.weight * {to_kg} FROM bodyweight_logs bl WHERE bl.telegram_id = w.user_id "
        " ORDER BY bl.logged_at DESC LIMIT 1) "
        "FROM sets s JOIN workout_blocks b ON b.id = s.block_id JOIN workouts w ON w.id = b.workout_id "
        "JOIN exercises e ON e.id = s.exercise_id JOIN users u ON u.telegram_id = w.user_id "
        "WHERE w.status = 'finished' AND w.started_at >= ? AND s.reps > 0 "
        "AND e.original_name IS NOT NULL AND e.original_name != '' "
        f"AND w.user_id NOT IN ({marks}) AND w.user_id NOT IN ({demo}) "
        # Голая колонка s.reps рядом с MAX() — SQLite берёт её из той же
        # строки, где максимум: повторы именно самого тяжёлого подхода.
        "GROUP BY w.user_id, w.id, e.original_name",
        (since, *exclude),
    )
    return [tuple(row) for row in await cur.fetchall()]


async def site_crowd_state() -> dict[str, tuple[str, str]]:
    """Показанные цифры сайта: идентичность → (payload JSON, changed_on)."""
    cur = await conn().execute("SELECT identity, payload, changed_on FROM site_crowd_stats")
    return {row[0]: (row[1], row[2]) for row in await cur.fetchall()}


async def save_site_crowd_state(rows: dict[str, tuple[str, str]]) -> None:
    """Записать изменившиеся строки site_crowd_stats. Упавшее ниже порога
    упражнение не удаляется, а получает payload «null» с датой: блок со
    страницы ушёл — это тоже правка страницы, и её дата не должна откатиться."""
    async with _write_lock:
        for identity, (payload, changed_on) in rows.items():
            await conn().execute(
                "INSERT INTO site_crowd_stats (identity, payload, changed_on) VALUES (?, ?, ?) "
                "ON CONFLICT(identity) DO UPDATE SET payload = excluded.payload, changed_on = excluded.changed_on",
                (identity, payload, changed_on),
            )
        await conn().commit()


# Расчётный максимум для «Места в зале» (crowd_standing): та же мерка, что
# e1RM в истории и прогрессе атлета (analytics.e1rm по Эпли с запасом из RPE,
# _e1rm_sql) — число на карточке «Места в зале» совпадает с максимумом в
# истории (владелец). Эпли у всех (db._reset_e1rm_formula_to_epley), так что
# корзины меряются одной меркой. Подход длиннее config.E1RM_MAX_REPS повторов
# даёт 0 (как analytics.counts_for_e1rm). Колонка веса — параметр: у «… с
# весом» меряется довесок (s.weight), у остального — нагрузка (LOAD_WEIGHT_SQL).
# Меняешь мерку — подними crowd_standing.METRIC_VERSION: сохранённые корзины
# старой меркой иначе сравнивались бы с новым своим числом атлета.
def _standing_e1rm_sql(weight: str) -> str:
    return f"CASE WHEN {weight} <= 0 THEN NULL ELSE {_e1rm_sql('epley', weight)} END"


async def crowd_standing_bests(since: str, exclude: set[int]) -> list[tuple]:
    """Сырьё «Места в зале» (crowd_standing.py): строка на (атлет,
    идентичность упражнения) по закрытым тренировкам с `since` (UTC ISO).

    Строка: (user_id, идентичность (`exercises.original_name`), лучший e1RM
    по нагрузке в кг, лучший e1RM по довеску в кг, лучшие повторы в подходе,
    пол, последний вес тела в кг или None). Фунты переводятся в кг. Свои
    аккаунты и демо — мимо (`exclude` плюс все входы review_demo). Своё
    упражнение без идентичности каталога сюда попадает с тем именем, что
    лежит в original_name, — отсев по каталогу делает crowd_standing.

    Перенесённая история считается: это настоящие тренировки атлета. Наружу
    из этой функции ничего не уходит — её читает только crowd_standing,
    который хранит квантили, а не людей."""
    marks = ", ".join("?" for _ in exclude) or "-1"
    demo = "SELECT user_id FROM auth_identities WHERE provider = 'review_demo'"
    to_kg = f"CASE WHEN u.unit = 'lb' THEN {1 / config.LB_PER_KG!r} ELSE 1 END"
    cur = await conn().execute(
        "SELECT w.user_id, e.original_name, "
        f"MAX({_standing_e1rm_sql(LOAD_WEIGHT_SQL)}) * {to_kg}, "
        f"MAX({_standing_e1rm_sql('s.weight')}) * {to_kg}, "
        "MAX(s.reps), u.gender, "
        f"(SELECT bl.weight * {to_kg} FROM bodyweight_logs bl WHERE bl.telegram_id = w.user_id "
        " ORDER BY bl.logged_at DESC, bl.id DESC LIMIT 1) "
        "FROM sets s JOIN workout_blocks b ON b.id = s.block_id JOIN workouts w ON w.id = b.workout_id "
        "JOIN exercises e ON e.id = s.exercise_id JOIN users u ON u.telegram_id = w.user_id "
        "WHERE w.status = 'finished' AND w.started_at >= ? AND s.reps > 0 "
        "AND e.original_name IS NOT NULL AND e.original_name != '' "
        f"AND w.user_id NOT IN ({marks}) AND w.user_id NOT IN ({demo}) "
        "GROUP BY w.user_id, e.original_name",
        (since, *exclude),
    )
    return [tuple(row) for row in await cur.fetchall()]


async def crowd_standing_state() -> dict[str, tuple[str, str]]:
    """Посчитанные корзины «Места в зале»: идентичность → (payload, computed_on)."""
    cur = await conn().execute("SELECT identity, payload, computed_on FROM crowd_standing_buckets")
    return {row[0]: (row[1], row[2]) for row in await cur.fetchall()}


async def save_crowd_standing_state(rows: dict[str, str], computed_on: str) -> None:
    """Заменить корзины целиком одной транзакцией: упражнение, выпавшее из
    окна, уходит, а не висит вчерашними цифрами."""
    async with _write_lock:
        db = conn()
        await db.execute("DELETE FROM crowd_standing_buckets")
        await db.executemany(
            "INSERT INTO crowd_standing_buckets (identity, payload, computed_on) VALUES (?, ?, ?)",
            [(identity, payload, computed_on) for identity, payload in rows.items()],
        )
        await db.commit()


async def standing_own_sets(
    user_id: int, *, since: Optional[str] = None, workout_id: Optional[int] = None
) -> list[aiosqlite.Row]:
    """Подходы атлета для «Места в зале» — свои значения считаются по ним
    вживую, а не из суточных корзин: рекорд, поставленный сегодня, виден
    сразу. Закрытые тренировки с `since` (UTC ISO) или одна `workout_id`.
    Строка: workout_id, started_at, exercise_id, display_name, original_name,
    weight (записанный, у «… с весом» — довесок), load (нагрузка), reps, rpe —
    в единицах атлета."""
    where = ["w.user_id = ?", "w.status = 'finished'", "s.reps > 0",
             "e.original_name IS NOT NULL", "e.original_name != ''"]
    params: list[Any] = [user_id]
    if since is not None:
        where.append("w.started_at >= ?")
        params.append(since)
    if workout_id is not None:
        where.append("w.id = ?")
        params.append(workout_id)
    cur = await conn().execute(
        "SELECT w.id AS workout_id, w.started_at, s.exercise_id, e.display_name, e.original_name, "
        f"s.weight, {LOAD_WEIGHT_SQL} AS load, s.reps, s.rpe "
        "FROM sets s JOIN workout_blocks b ON b.id = s.block_id JOIN workouts w ON w.id = b.workout_id "
        "JOIN exercises e ON e.id = s.exercise_id "
        f"WHERE {' AND '.join(where)} ORDER BY w.started_at, s.id",
        params,
    )
    return await cur.fetchall()


async def standing_bests_by_workout(user_id: int) -> list[aiosqlite.Row]:
    """Лучшее атлета по каждой тренировке за всё время — по каждому имени
    идентичности (original_name, как лежит в базе; сверку с каталогом делает
    crowd_standing): workout_id, started_at, original_name, load_e1rm,
    added_e1rm (той же меркой, что crowd_standing_bests, но в единицах
    атлета), best_reps. Строка на (тренировку, упражнение): у атлета с годами
    истории это тысячи строк, а не десятки тысяч подходов — итог тренировки
    считает по ним рекорд, не загружая подходы."""
    cur = await conn().execute(
        "SELECT w.id AS workout_id, w.started_at, e.original_name, "
        f"MAX({_standing_e1rm_sql(LOAD_WEIGHT_SQL)}) AS load_e1rm, "
        f"MAX({_standing_e1rm_sql('s.weight')}) AS added_e1rm, MAX(s.reps) AS best_reps "
        "FROM sets s JOIN workout_blocks b ON b.id = s.block_id JOIN workouts w ON w.id = b.workout_id "
        "JOIN exercises e ON e.id = s.exercise_id "
        "WHERE w.user_id = ? AND w.status = 'finished' AND s.reps > 0 "
        "AND e.original_name IS NOT NULL AND e.original_name != '' "
        "GROUP BY w.id, e.original_name",
        (user_id,),
    )
    return await cur.fetchall()


async def tonnage_totals_before(
    user_id: int, workout_id: int, *, month: Optional[str] = None, tz_offset: Optional[int] = None
) -> tuple[int, int, float]:
    """(тренировок, подходов, тоннаж по нагрузке в единицах атлета) по
    закрытым тренировкам атлета с id меньше `workout_id` — «до этой
    тренировки» для слайда тоннажа в итогах (finish_tonnage). `month`
    ('YYYY-MM', местный месяц атлета) — только этот календарный месяц.
    Перенесённая история (IMPORTED_WORKOUT_SQL) не считается: вехи месяца и
    всего времени празднуют записанное у нас, а не загруженный файл.
    Сравнение по id, а не по дате, — один и тот же ответ на повторный finish."""
    where = ["w.user_id = ?", "w.status = 'finished'", "w.id < ?",
             "w.import_batch_id IS NULL", "w.source != 'import'"]
    params: list[Any] = [user_id, workout_id]
    if month is not None:
        day = _local_day("w.started_at", await _tz_offset_of(user_id, tz_offset))
        where.append(f"substr({day}, 1, 7) = ?")
        params.append(month)
    cur = await conn().execute(
        f"SELECT COUNT(DISTINCT w.id), COUNT(s.id), COALESCE(SUM({LOAD_WEIGHT_SQL} * s.reps), 0) "
        "FROM workouts w JOIN workout_blocks b ON b.workout_id = w.id JOIN sets s ON s.block_id = b.id "
        f"WHERE {' AND '.join(where)}",
        params,
    )
    workouts, sets, tonnage = await cur.fetchone()
    return int(workouts or 0), int(sets or 0), float(tonnage or 0)


async def count_new_users_between(since: str, until: str) -> int:
    """Сколько человек зарегистрировалось за отрезок — для суточного разбора
    поведения: путь новичка и путь вернувшегося читаются по-разному."""
    cur = await conn().execute(
        "SELECT COUNT(*) FROM users WHERE created_at >= ? AND created_at < ?",
        (since, until),
    )
    (count,) = await cur.fetchone()
    return count


# ---------- admin: AI-trainer cost log (see ai_trainer.py / admin_tasks.py) ----------
#
# One row per real LLM call (chat completion or voice transcription), so the
# daily admin report prices actual token usage instead of a flat per-call
# guess — same pattern as github.com/alexvi88/fun_bot's cost_events.

async def log_cost_event(
    user_id: Optional[int],
    event_type: str,
    *,
    model: Optional[str] = None,
    prompt_tokens: int = 0,
    completion_tokens: int = 0,
    cached_tokens: int = 0,
    reasoning_tokens: int = 0,
    source: str = "bot",
    audio_seconds: float = 0,
) -> None:
    """Строка в cost_events + строка в лог с ценой этого вызова.

    Лог живёт здесь, а не у вызывающих, потому что здесь сходятся все платные
    вызовы — тренер (OpenAI), Qwen на Novita, расшифровка голосовых. Пока каждый логировал
    сам, формат разъезжался: у видео не было имени модели и фраза была своя, и
    поиск по логам единым запросом его не находил. Новая модель, добавленная
    когда-нибудь ещё, попадёт в лог сама, без напоминания.

    cached_tokens — часть входа, приехавшая из кэша провайдера: считается по
    сниженной ставке модели (config.cached_input_multiplier). Пока множитель равен
    единице, цена — честный потолок, и в строке про это сказано прямо.

    reasoning_tokens — внутренние размышления модели. У OpenAI они уже внутри
    completion_tokens (config.REASONING_INCLUDED_IN_COMPLETION); у исторических
    записей xAI — отдельный billable тип по ставке выхода.

    audio_seconds — только для расшифровок: длительность записи, по ней и
    считается цена (поминутный тариф). Хранится в `prompt_tokens` (у аудио токенов
    нет, а своя колонка ради одного типа события — лишняя миграция); ноль значит
    «длительности нет» — плоская ставка за вызов, как у строк до этой правки.
    """
    if event_type == "transcription":
        audio_seconds = max(0, int(round(audio_seconds or 0)))
        prompt_tokens = audio_seconds
        price = config.transcription_price_usd(audio_seconds)
    elif event_type == "server_tool":
        price = config.server_tool_price_usd(model)
    else:
        price = config.call_price_usd(
            model or "", prompt_tokens, completion_tokens, cached_tokens, reasoning_tokens
        )
    notes = []
    if cached_tokens:
        notes.append(f"из кэша {cached_tokens}")
    if reasoning_tokens:
        notes.append(f"размышления {reasoning_tokens}")
    logger.info(
        "cost %s %s user %s: %s+%s токенов%s, ~$%.4f%s",
        event_type, model, user_id, prompt_tokens, completion_tokens,
        f" ({', '.join(notes)})" if notes else "",
        price,
        f" [{source}]" if source != "bot" else "",
    )
    async with _write_lock:
        await conn().execute(
            "INSERT INTO cost_events "
            "(user_id, event_type, model, prompt_tokens, completion_tokens, "
            " cached_tokens, reasoning_tokens, source, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (user_id, event_type, model, prompt_tokens, completion_tokens,
             cached_tokens, reasoning_tokens, source, now_iso()),
        )
        await conn().commit()


def _day_bounds(date_str: str) -> tuple[str, str]:
    """[start, end) для календарного дня `date_str` (YYYY-MM-DD), в тех же
    ISO-строках, что и created_at.

    Замена `date(created_at) = ?`: та форма считает верно, но не сарганивает
    idx_cost_events_created (индекс по сырому created_at, а не по значению
    функции над ним) — на выборке за один день это full table scan там, где
    таблица растёт вечно. Диапазон `created_at >= start AND created_at < end`
    читает тот же индекс по range scan. Строковое сравнение ISO-меток даёт то
    же самое множество строк: created_at всегда длиннее date_str-префикса
    (есть время), так что лексикографическое `>=`/`<` совпадает с датным.
    """
    start = dt.date.fromisoformat(date_str)
    end = start + dt.timedelta(days=1)
    return start.isoformat(), end.isoformat()


async def get_llm_cost_breakdown(date_str: str) -> dict[str, dict[str, int]]:
    """Per-model токены за календарный день по событиям llm_call.

    Кэш и размышления идут отдельными суммами, потому что тарифицируются иначе:
    кэш дешевле входа, размышления считаются как выход. Без них отчёт считал бы
    не то же, что строка в логе.
    """
    start, end = _day_bounds(date_str)
    cur = await conn().execute(
        "SELECT model, COUNT(*), COALESCE(SUM(prompt_tokens), 0), COALESCE(SUM(completion_tokens), 0), "
        "COALESCE(SUM(cached_tokens), 0), COALESCE(SUM(reasoning_tokens), 0) "
        "FROM cost_events WHERE event_type = 'llm_call' AND created_at >= ? AND created_at < ? "
        "GROUP BY model",
        (start, end),
    )
    rows = await cur.fetchall()
    return {
        (model or "unknown"): {
            "calls": calls,
            "prompt_tokens": pt,
            "completion_tokens": ct,
            "cached_tokens": cached,
            "reasoning_tokens": reasoning,
        }
        for model, calls, pt, ct, cached, reasoning in rows
    }


async def get_transcription_count(date_str: str) -> int:
    """Voice-message transcription calls (config.OPENAI_TRANSCRIBE_MODEL) on a given calendar day."""
    start, end = _day_bounds(date_str)
    cur = await conn().execute(
        "SELECT COUNT(*) FROM cost_events WHERE event_type = 'transcription' "
        "AND created_at >= ? AND created_at < ?",
        (start, end),
    )
    row = await cur.fetchone()
    return row[0] if row else 0


async def get_server_tool_count(date_str: str) -> dict[str, int]:
    """Вызовы серверных инструментов (web_search) за день, по инструментам.

    Считаются строками (см. ai_trainer._openai_web_search_findings): это плата
    СВЕРХ токенов, и в usage по токенам её нет вовсе — без этой выборки дневной
    отчёт занижал расход на всю эту статью.
    """
    start, end = _day_bounds(date_str)
    cur = await conn().execute(
        "SELECT model, COUNT(*) FROM cost_events "
        "WHERE event_type = 'server_tool' AND created_at >= ? AND created_at < ? GROUP BY model",
        (start, end),
    )
    return {(model or "unknown"): calls for model, calls in await cur.fetchall()}


async def _transcription_cost_usd(start: str, end: str) -> float:
    """Расшифровки за отрезок: строки с длительностью — поминутно, без неё — плоско."""
    cur = await conn().execute(
        "SELECT COALESCE(SUM(CASE WHEN prompt_tokens > 0 THEN prompt_tokens ELSE 0 END), 0), "
        "COALESCE(SUM(CASE WHEN prompt_tokens > 0 THEN 0 ELSE 1 END), 0) "
        "FROM cost_events WHERE event_type = 'transcription' AND created_at >= ? AND created_at < ?",
        (start, end),
    )
    seconds, flat_calls = await cur.fetchone()
    return (
        seconds / 60 * config.TRANSCRIPTION_PRICE_USD_PER_MINUTE
        + flat_calls * config.TRANSCRIPTION_PRICE_USD_PER_CALL
    )


async def get_transcription_cost_usd(date_str: str) -> float:
    """Во сколько обошлись расшифровки за календарный день (для суточного отчёта)."""
    start, end = _day_bounds(date_str)
    return await _transcription_cost_usd(start, end)


async def get_cost_total_usd(date_str: Optional[str] = None) -> float:
    """Во сколько обошлись сутки — все платные вызовы, одной суммой.

    Без даты — за текущие сутки по UTC (так её спрашивает потолок в ai_limits),
    с датой — за конкретные (так её спрашивает ночной отчёт).

    Считается тем же `config.call_price_usd`, что и строка в логе на каждый
    вызов, и по тем же строкам, что читает отчёт: разойдись эти две цифры, и
    «бот выключил поиск» перестало бы сходиться с «в отчёте было $6».
    Агрегатом, а не построчно: зовётся перед каждым дорогим шагом.

    Цена линейна по токенам, поэтому сумма токенов, посчитанная по ставке
    модели, равна сумме цен по строкам — группировать нужно по модели И типу
    события, потому что у расшифровок и вызовов инструментов ставка плоская.
    """
    start, end = _day_bounds(date_str or _utc_day())
    cur = await conn().execute(
        "SELECT event_type, model, COUNT(*), "
        "COALESCE(SUM(prompt_tokens), 0), COALESCE(SUM(completion_tokens), 0), "
        "COALESCE(SUM(cached_tokens), 0), COALESCE(SUM(reasoning_tokens), 0) "
        "FROM cost_events WHERE created_at >= ? AND created_at < ? GROUP BY event_type, model",
        (start, end),
    )
    total = 0.0
    for event_type, model, calls, prompt, completion, cached, reasoning in await cur.fetchall():
        if event_type == "transcription":
            continue  # считаем одним запросом ниже — у расшифровок цена по секундам
        elif event_type == "server_tool":
            total += calls * config.server_tool_price_usd(model)
        else:
            total += config.call_price_usd(model or "", prompt, completion, cached, reasoning)
    return total + await _transcription_cost_usd(start, end)


async def prune_old_cost_events(retention_days: int) -> int:
    """Drop cost_events older than retention_days — only the daily report/backup job reads
    this table, and only ever one day back, so nothing needs it to grow forever."""
    cutoff = (dt.date.today() - dt.timedelta(days=retention_days)).isoformat()
    return await _prune_in_batches("cost_events", "created_at < ?", (cutoff,))


# ---------- лог действий пользователей ----------
#
# Пишется из activity_log.py на каждое входящее сообщение и нажатие, читается
# только админской панелью (/activity). Отсюда и форма запросов: всё «за
# пользователя», от свежего к старому.


async def log_user_event(
    telegram_id: int,
    kind: str,
    content: str,
    payload: Optional[str] = None,
    source: str = "tg",
) -> Optional[int]:
    """Одно действие человека в ленту. source — 'tg' (бот) или 'ios' (/v1).
    Возвращает id строки — по нему вход дописывает расшифровку голосового.

    Умолчание стоит здесь, а не на местах вызова, ровно чтобы не трогать
    десятки уже написанных вызовов из бота: из Telegram приходит всё, что не
    сказало обратного, а сказать обратное есть кому только REST-слою /v1.
    """
    async with _write_lock:
        cur = await conn().execute(
            "INSERT INTO user_events (telegram_id, kind, content, payload, source, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (telegram_id, kind, content, payload, source, now_iso()),
        )
        event_id = cur.lastrowid
        await conn().commit()
    # Зеркало ревьюера админу (review_watch.py): после записи и вне замка, в
    # очередь, без сети; сама глотает свои сбои.
    await review_watch.on_event(telegram_id, kind, content, source)
    return event_id


async def update_user_event_content(event_id: int, content: str) -> None:
    """Дописать строку ленты задним числом — расшифровка голосового ложится в
    ту же строку, что и само голосовое (activity_log.record_voice_transcript)."""
    async with _write_lock:
        await conn().execute("UPDATE user_events SET content = ? WHERE id = ?", (content, event_id))
        await conn().commit()


async def update_latest_voice_event(
    telegram_id: int, mark: str, content: str, within: dt.timedelta
) -> bool:
    """Свежая нерасшифрованная строка голосового этого человека → content.

    Запасной путь, когда id строки неизвестен (вызов не из апдейта): ищем
    последнюю строку ровно с пометкой `mark` не старше `within`. True — нашли."""
    since = (_utc_now() - within).isoformat(timespec="seconds")
    async with _write_lock:
        cur = await conn().execute(
            "UPDATE user_events SET content = ? WHERE id = ("
            "SELECT id FROM user_events WHERE telegram_id = ? AND kind = 'message' "
            "AND content = ? AND created_at >= ? ORDER BY id DESC LIMIT 1)",
            (content, telegram_id, mark, since),
        )
        await conn().commit()
    return cur.rowcount > 0


async def count_unhandled_callbacks_by_prefix(since_iso: str) -> list[aiosqlite.Row]:
    """Сколько раз каждый префикс callback_data долетал до fallback без
    обработчика с указанного момента — вспышка одного префикса на фоне
    остальных обычно значит регресс роутинга, а не просто протухшие кнопки."""
    cur = await conn().execute(
        "SELECT content AS prefix, COUNT(*) AS n FROM user_events "
        "WHERE kind = 'callback_unhandled' AND created_at >= ? "
        "GROUP BY content ORDER BY n DESC",
        (since_iso,),
    )
    return await cur.fetchall()


async def list_users_with_event_counts(limit: int = 10, offset: int = 0) -> list[aiosqlite.Row]:
    """Пользователи со счётчиком действий и временем последнего — самые активные сверху.

    LEFT JOIN, а не JOIN: тот, кто зашёл и не сделал ничего, — сам по себе
    ответ на вопрос «как пользуются», и пропадать из списка он не должен.
    """
    cur = await conn().execute(
        "SELECT u.telegram_id, u.username, COUNT(e.id) AS event_count, MAX(e.created_at) AS last_event_at, "
        "(SELECT i.email FROM auth_identities i WHERE i.user_id = u.telegram_id AND i.email IS NOT NULL ORDER BY i.created_at LIMIT 1) AS email "
        "FROM users u LEFT JOIN user_events e ON e.telegram_id = u.telegram_id "
        "GROUP BY u.telegram_id "
        "ORDER BY event_count DESC, u.telegram_id "
        "LIMIT ? OFFSET ?",
        (limit, offset),
    )
    return await cur.fetchall()


async def get_user_email(telegram_id: int) -> Optional[str]:
    """Почта из входа (Apple отдаёт её только при первом входе) — для админских
    экранов вместо голого id; None, если не знаем."""
    cur = await conn().execute(
        "SELECT email FROM auth_identities WHERE user_id = ? AND email IS NOT NULL "
        "ORDER BY created_at LIMIT 1",
        (telegram_id,),
    )
    row = await cur.fetchone()
    return row[0] if row else None


async def count_user_events(telegram_id: int) -> int:
    cur = await conn().execute(
        "SELECT COUNT(*) FROM user_events WHERE telegram_id = ?", (telegram_id,)
    )
    (count,) = await cur.fetchone()
    return count


async def list_user_events_since(telegram_id: int, since_iso: str, kinds: Iterable[str]) -> list[aiosqlite.Row]:
    """Действия одного пользователя из бота с момента since_iso — по порядку,
    старые сверху; только перечисленные виды (админский /ai_retry ищет по ним
    вопрос, на котором тренер сорвался)."""
    kinds = tuple(kinds)
    if not kinds:
        return []
    marks = ", ".join("?" for _ in kinds)
    cur = await conn().execute(
        "SELECT id, kind, content, created_at FROM user_events "
        f"WHERE telegram_id = ? AND source = 'tg' AND created_at >= ? AND kind IN ({marks}) "
        "ORDER BY id",
        (telegram_id, since_iso, *kinds),
    )
    return await cur.fetchall()


async def find_user_id_by_username(username: str) -> Optional[int]:
    """telegram_id по нику (без «@», без учёта регистра) — для админских команд."""
    name = username.strip().lstrip("@")
    if not name:
        return None
    cur = await conn().execute(
        "SELECT telegram_id FROM users WHERE LOWER(username) = LOWER(?) ORDER BY telegram_id LIMIT 1",
        (name,),
    )
    row = await cur.fetchone()
    return row["telegram_id"] if row else None


async def search_users_for_admin(query: str, limit: int = 10) -> tuple[list[dict], int]:
    """Атлеты, у которых ник, имя из Telegram или почта входа содержат `query`
    (без «@» и без учёта регистра, кириллица тоже) — для поиска в админке.

    Возвращает первые `limit` совпадений (больше сообщений тренеру — выше) и
    сколько совпало всего. Сравнение — в Python: LOWER у SQLite знает только
    ASCII, а имена бывают русские; админская выборка редкая, таблица целиком —
    дешевле, чем своя функция сравнения в соединении.
    """
    needle = query.strip().lstrip("@").casefold()
    if not needle:
        return [], 0
    cur = await conn().execute(
        "SELECT u.telegram_id, u.username, u.first_name, "
        "(SELECT i.email FROM auth_identities i WHERE i.user_id = u.telegram_id "
        "AND i.email IS NOT NULL ORDER BY i.created_at LIMIT 1) AS email, "
        "(SELECT COUNT(*) FROM ai_chat_messages m WHERE m.telegram_id = u.telegram_id) AS ai_message_count "
        "FROM users u"
    )
    found = [
        dict(row)
        for row in await cur.fetchall()
        if any(needle in (row[col] or "").casefold() for col in ("username", "first_name", "email"))
    ]
    found.sort(key=lambda r: (-r["ai_message_count"], r["telegram_id"]))
    return found[:limit], len(found)


async def list_user_events(telegram_id: int, limit: int = 30, offset: int = 0) -> list[aiosqlite.Row]:
    """Действия одного пользователя, свежие сверху."""
    cur = await conn().execute(
        "SELECT id, kind, content, payload, source, created_at FROM user_events "
        "WHERE telegram_id = ? ORDER BY id DESC LIMIT ? OFFSET ?",
        (telegram_id, limit, offset),
    )
    return await cur.fetchall()


async def count_all_events() -> int:
    cur = await conn().execute("SELECT COUNT(*) FROM user_events")
    (count,) = await cur.fetchone()
    return count


async def list_all_events(limit: int = 30, offset: int = 0) -> list[aiosqlite.Row]:
    """Действия всех пользователей вперемешку, свежие сверху."""
    cur = await conn().execute(
        "SELECT e.id, e.telegram_id, u.username, e.kind, e.content, e.payload, e.source, "
        "e.created_at, (SELECT i.email FROM auth_identities i WHERE i.user_id = e.telegram_id AND i.email IS NOT NULL ORDER BY i.created_at LIMIT 1) AS email "
        "FROM user_events e LEFT JOIN users u ON u.telegram_id = e.telegram_id "
        "ORDER BY e.id DESC LIMIT ? OFFSET ?",
        (limit, offset),
    )
    return await cur.fetchall()


async def list_events_between(
    since: str, until: str, limit: int = 4000
) -> list[aiosqlite.Row]:
    """Действия всех пользователей за отрезок времени, в хронологическом порядке.

    Хронология здесь важнее свежести (в отличие от list_all_events): читатель —
    разбор поведения за сутки, а путь человека читается только вперёд. Потолок
    строк есть, потому что за сутки их могут быть десятки тысяч, а разбор берёт
    ровно столько, сколько влезает в один запрос к модели.
    """
    cur = await conn().execute(
        "SELECT e.telegram_id, u.username, e.kind, e.content, e.payload, e.created_at "
        "FROM user_events e LEFT JOIN users u ON u.telegram_id = e.telegram_id "
        "WHERE e.created_at >= ? AND e.created_at < ? "
        "ORDER BY e.created_at, e.id LIMIT ?",
        (since, until, limit),
    )
    return await cur.fetchall()


async def count_events_between(since: str, until: str) -> tuple[int, int]:
    """(событий, людей) за отрезок — чтобы честно сказать, что в разбор влезло
    не всё, когда list_events_between упёрся в потолок."""
    cur = await conn().execute(
        "SELECT COUNT(*), COUNT(DISTINCT telegram_id) FROM user_events "
        "WHERE created_at >= ? AND created_at < ?",
        (since, until),
    )
    events, people = await cur.fetchone()
    return events, people


async def save_behaviour_digest(day: str, text: str) -> None:
    """Запомнить разбор за сутки — материал для памяти следующего разбора.

    Перезапись по дню, а не вторая строка: разбор за одни сутки бывает
    перегенерирован руками, и в памяти должен остаться последний, иначе
    следующее утро прочитает две версии одного дня и посчитает их за два.
    """
    async with _write_lock:
        await conn().execute(
            "INSERT INTO behaviour_digests (day, text, created_at) VALUES (?, ?, ?) "
            "ON CONFLICT(day) DO UPDATE SET text = excluded.text, created_at = excluded.created_at",
            (day, text, _utc_now().isoformat(timespec="seconds")),
        )
        await conn().commit()


async def list_behaviour_digests_before(day: str, limit: int) -> list[aiosqlite.Row]:
    """Разборы за дни ДО указанного, свежие первыми — память анализатора.

    Строго «до»: разбор за сами эти сутки, если он уже лежит (перегенерация
    руками), в свою же память попадать не должен.
    """
    cur = await conn().execute(
        "SELECT day, text FROM behaviour_digests WHERE day < ? ORDER BY day DESC LIMIT ?",
        (day, limit),
    )
    return await cur.fetchall()


async def prune_old_behaviour_digests(retention_days: int) -> int:
    """Выкинуть разборы старше retention_days: память нужна на недели, а не
    навсегда — в старом разборе речь про людей, которых уже нет в логе."""
    cutoff = (dt.date.today() - dt.timedelta(days=retention_days)).isoformat()
    async with _write_lock:
        cur = await conn().execute("DELETE FROM behaviour_digests WHERE day < ?", (cutoff,))
        await conn().commit()
    return cur.rowcount


async def save_weekly_digest(
    user_id: int, week_start: str, lang: str, text: str, workouts: Optional[int] = None
) -> None:
    """Запомнить разбор тренера за неделю (см. таблицу weekly_digests) — его
    пишет дайджест утра понедельника про прошлую неделю, ключ — её понедельник.

    Перезапись по (атлет, неделя): разбор за неделю один, и если утренний
    слот сработал дважды (перезапуск джоба), на экране должен быть последний —
    тот, что дошёл пушем."""
    async with _write_lock:
        await conn().execute(
            "INSERT INTO weekly_digests (user_id, week_start, lang, text, created_at, workouts) "
            "VALUES (?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(user_id, week_start) DO UPDATE SET lang = excluded.lang, "
            "text = excluded.text, created_at = excluded.created_at, workouts = excluded.workouts",
            (user_id, week_start, lang, text, now_iso(), workouts),
        )
        await conn().commit()


async def get_weekly_digest(user_id: int, week_start: str) -> Optional[aiosqlite.Row]:
    cur = await conn().execute(
        "SELECT user_id, week_start, lang, text, created_at, workouts FROM weekly_digests "
        "WHERE user_id = ? AND week_start = ?",
        (user_id, week_start),
    )
    return await cur.fetchone()


async def prune_old_weekly_digests(retention_days: int) -> int:
    """Выкинуть разборы недель старше retention_days (по понедельнику недели):
    экран «Итог недели» открывают из свежего пуша, а не листают год назад."""
    cutoff = (dt.date.today() - dt.timedelta(days=retention_days)).isoformat()
    async with _write_lock:
        cur = await conn().execute("DELETE FROM weekly_digests WHERE week_start < ?", (cutoff,))
        await conn().commit()
    return cur.rowcount


async def log_funnel_event(install_id: str, step: str, lang: Optional[str]) -> bool:
    """Записать шаг воронки до входа (см. таблицу funnel_events). True — если
    строка легла, False — эта установка уже доходила до этого шага."""
    async with _write_lock:
        cur = await conn().execute(
            "INSERT OR IGNORE INTO funnel_events (install_id, step, lang, created_at) "
            "VALUES (?, ?, ?, ?)",
            (install_id, step, lang, now_iso()),
        )
        await conn().commit()
    return cur.rowcount > 0


async def app_funnel(days: int = 30, *, day: Optional[str] = None) -> list[aiosqlite.Row]:
    """Сколько установок дошло до каждого шага воронки до входа — по шагам и
    языку, за то же окно, что у остальной /growth (_growth_window)."""
    since, until = _growth_window(days, day)
    cur = await conn().execute(
        "SELECT step, COALESCE(lang, '?') AS lang, COUNT(DISTINCT install_id) AS installs "
        "FROM funnel_events WHERE created_at >= ? AND (? IS NULL OR created_at < ?) "
        "GROUP BY step, lang",
        (since, until, until),
    )
    return await cur.fetchall()


# ---------- продуктовая аналитика (analytics.py) ----------


async def log_analytics_events(rows: list[tuple]) -> None:
    """rows — (user_id, event, props_json|None, platform, app_version|None,
    created_at|None). created_at None — сейчас."""
    if not rows:
        return
    now = now_iso()
    async with _write_lock:
        await conn().executemany(
            "INSERT INTO analytics_events "
            "(user_id, event, props, platform, app_version, created_at) VALUES (?, ?, ?, ?, ?, ?)",
            [(*row[:5], row[5] or now) for row in rows],
        )
        await conn().commit()


async def _emit_event(
    user_id: int,
    event: str,
    props: Optional[dict] = None,
    *,
    once: bool = False,
    platform: Optional[str] = None,
) -> None:
    """Событие жизненного цикла (lifecycle_events.py) — строкой в
    analytics_events. Зовётся ВНУТРИ записи, под уже взятым `_write_lock` и до
    её commit: событие ложится той же транзакцией, что и само действие.

    Клиент — `platform` явно (заведение аккаунта знает его само) или из
    контекста входа; контекста нет — не пишем (см. докстринг lifecycle_events).
    `once` — веха: второй раз для того же человека не пишется. Не бросает:
    аналитика не повод сорвать запись подхода."""
    plat = platform or lifecycle_events.platform()
    if plat is None:
        return
    payload = json.dumps(props, separators=(",", ":"), sort_keys=True) if props else None
    row = (user_id, event, payload, plat, lifecycle_events.app_version(), now_iso())
    try:
        if once:
            await conn().execute(
                "INSERT INTO analytics_events "
                "(user_id, event, props, platform, app_version, created_at) "
                "SELECT ?, ?, ?, ?, ?, ? WHERE NOT EXISTS "
                "(SELECT 1 FROM analytics_events WHERE user_id = ? AND event = ?)",
                (*row, user_id, event),
            )
        else:
            await conn().execute(
                "INSERT INTO analytics_events "
                "(user_id, event, props, platform, app_version, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                row,
            )
    except Exception:
        logger.exception("lifecycle: не записал событие %s", event)


_REVIEW_MEMORY_EVENTS = ("rating_slide_shown", "rating_slide_tap", "review_prompt_requested")
# Запрос системного окна оценки — не «Оценить приложение» в настройках
# (там человек сам пошёл в App Store: это «уже оценил», а не запрос).
_REVIEW_ASKED_SQL = (
    "event = 'review_prompt_requested' "
    "AND COALESCE(json_extract(props, '$.reason'), '') != 'settings'"
)


def _short_app_version(value: Optional[str]) -> Optional[str]:
    """«1.0.14 (160)» из `X-App-Version` → «1.0.14»: память системного окна
    оценки у приложения ключуется `CFBundleShortVersionString`."""
    if not value:
        return None
    short = value.split("(", 1)[0].strip()
    return short or None


async def review_memory(user_id: int) -> dict[str, Any]:
    """Что приложение уже спрашивало у атлета про оценку — для `/v1/me`
    (`review_memory`): память iOS живёт в UserDefaults и пропадает с
    переустановкой, а слайд «Оцени дневник» после «Оценить» всплывал снова.

    Собирается из клиентских событий (`product_metrics.CLIENT_EVENTS`), своей
    таблицы нет: `rating_slide_shown` — показ слайда, `rating_slide_tap` и
    `review_prompt_requested` с reason=settings («Оценить приложение» в
    настройках) — уже оценил, остальные `review_prompt_requested` — запрос
    системного окна. Живёт, пока живут события (ANALYTICS_RETENTION_DAYS,
    13 месяцев) — дольше любого интервала у правил показа. Время — UTC без
    пояса, как `created_at` везде в /v1."""
    placeholders = ",".join("?" * len(_REVIEW_MEMORY_EVENTS))
    cur = await conn().execute(
        "SELECT "
        "COALESCE(MAX(event = 'rating_slide_tap' OR (event = 'review_prompt_requested' "
        "AND json_extract(props, '$.reason') = 'settings')), 0), "
        "COALESCE(SUM(event = 'rating_slide_shown'), 0), "
        "MAX(CASE WHEN event = 'rating_slide_shown' THEN created_at END), "
        f"COALESCE(SUM({_REVIEW_ASKED_SQL}), 0), "
        f"MAX(CASE WHEN {_REVIEW_ASKED_SQL} THEN created_at END) "
        f"FROM analytics_events WHERE user_id = ? AND event IN ({placeholders})",
        (user_id, *_REVIEW_MEMORY_EVENTS),
    )
    rated, shown, shown_at, asked, asked_at = await cur.fetchone()
    version = None
    if asked:
        cur = await conn().execute(
            f"SELECT app_version FROM analytics_events WHERE user_id = ? AND {_REVIEW_ASKED_SQL} "
            "ORDER BY created_at DESC, id DESC LIMIT 1",
            (user_id,),
        )
        row = await cur.fetchone()
        version = _short_app_version(row[0]) if row else None
    return {
        "rated": bool(rated),
        "rate_slide_shown": int(shown),
        "rate_slide_last_at": shown_at,
        "review_asked": int(asked),
        "review_last_at": asked_at,
        "review_last_version": version,
    }


async def _has_event(user_id: int, event: str) -> bool:
    cur = await conn().execute(
        "SELECT 1 FROM analytics_events WHERE user_id = ? AND event = ? LIMIT 1", (user_id, event)
    )
    return await cur.fetchone() is not None


async def _emit_set_logged(block_id: int, set_ids: list[int], source: Optional[str]) -> None:
    """`set_logged` на каждый записанный подход и веха `first_set` — под тем же
    замком, что и вставка (append_set, store_parsed_sets). `workout` — во что
    записан: идущая тренировка (live), занесение задним числом (backfill) или
    уже законченная (edit — дописал в истории)."""
    if not set_ids or lifecycle_events.platform() is None:
        return
    try:
        cur = await conn().execute(
            "SELECT w.user_id, w.status FROM workout_blocks b JOIN workouts w ON w.id = b.workout_id "
            "WHERE b.id = ?",
            (block_id,),
        )
        owner = await cur.fetchone()
        if owner is None:
            return
        user_id = owner["user_id"]
        kind = {"active": "live", "backfill": "backfill"}.get(owner["status"], "edit")
        props = {
            "source": source if source in lifecycle_events.SET_SOURCES
            else lifecycle_events.default_set_source(),
            "workout": kind,
        }
        # Как набран: строка, кнопка повторов, барабан, голос… — ставит
        # обработчик (lifecycle_events.set_input). Экран блокировки и часы —
        # сами по себе способ ввода.
        how = lifecycle_events.current_set_input()
        if how is None and props["source"] in ("lock_screen", "watch"):
            how = props["source"]
        if how is not None:
            props["input"] = how
        # Кардио-подход — со свойством `cardio: yes` (время вместо веса ×
        # повторы): воронке видно, пишут ли кардио вообще.
        cur = await conn().execute(
            f"SELECT id FROM sets WHERE id IN ({_placeholders(set_ids)}) AND duration_sec IS NOT NULL",
            tuple(set_ids),
        )
        cardio_ids = {row["id"] for row in await cur.fetchall()}
        for set_id in set_ids:
            await _emit_event(
                user_id, lifecycle_events.SET_LOGGED,
                {**props, "cardio": "yes"} if set_id in cardio_ids else props,
            )
        if await _has_event(user_id, lifecycle_events.FIRST_SET):
            return
        # Веха — по данным, а не только по ленте событий: события живут 13
        # месяцев, и у старожила, чьё first_set уже вычищено, вторая «первая»
        # запись была бы неправдой. Импорт не в счёт — это чужая история.
        cur = await conn().execute(
            "SELECT 1 FROM sets s JOIN workout_blocks b ON b.id = s.block_id "
            "JOIN workouts w ON w.id = b.workout_id "
            "WHERE w.user_id = ? AND w.import_batch_id IS NULL AND w.source != 'import' "
            "AND s.id < ? LIMIT 1",
            (user_id, min(set_ids)),
        )
        if await cur.fetchone() is None:
            await _emit_event(user_id, lifecycle_events.FIRST_SET, {"source": props["source"]}, once=True)
    except Exception:
        logger.exception("lifecycle: не записал set_logged")


async def _emit_workout_started(user_id: int, status: str, routine_id: Optional[int]) -> None:
    await _emit_event(
        user_id,
        lifecycle_events.WORKOUT_STARTED,
        {
            "kind": "backfill" if status == "backfill" else "live",
            "plan": "yes" if routine_id else "no",
        },
    )


async def _emit_workout_finished(workout: Any, finished_at: str, *, auto: bool = False) -> None:
    """`workout_finished` и вехи первой/второй законченной тренировки — под
    замком finish_workout, после UPDATE. `workout` — строка ДО завершения
    (статус ещё active/backfill). `auto` — закрыл сервер: свойство `by=auto`
    у события и у вехи; закрытые руками его не несут."""
    if lifecycle_events.platform() is None:
        return
    try:
        user_id = workout["user_id"]
        cur = await conn().execute(
            "SELECT COUNT(*) FROM sets s JOIN workout_blocks b ON b.id = s.block_id "
            "WHERE b.workout_id = ?",
            (workout["id"],),
        )
        n_sets = (await cur.fetchone())[0]
        backfill = workout["status"] == "backfill"
        seconds: Optional[float] = None
        if not backfill and workout["started_at"]:
            with suppress(ValueError, TypeError):
                seconds = (
                    dt.datetime.fromisoformat(finished_at)
                    - dt.datetime.fromisoformat(workout["started_at"])
                ).total_seconds()
        props = {
            "kind": "backfill" if backfill else "live",
            "plan": "yes" if workout["routine_id"] else "no",
            "sets": lifecycle_events.sets_bucket(n_sets),
            "duration": lifecycle_events.duration_bucket(seconds),
        }
        if auto:
            props["by"] = "auto"
        await _emit_event(user_id, lifecycle_events.WORKOUT_FINISHED, props)
        if not n_sets:
            return
        # Сколько у человека законченных своих тренировок, считая эту, — до
        # трёх хватает. Импорт не в счёт: год истории из Hevy — не «вторая
        # тренировка в продукте».
        cur = await conn().execute(
            "SELECT COUNT(*) FROM (SELECT 1 FROM workouts WHERE user_id = ? AND status = 'finished' "
            "AND import_batch_id IS NULL AND source != 'import' LIMIT 3)",
            (user_id,),
        )
        finished = (await cur.fetchone())[0]
        milestone = {
            1: lifecycle_events.FIRST_WORKOUT_FINISHED,
            2: lifecycle_events.SECOND_WORKOUT_FINISHED,
        }.get(finished)
        if milestone:
            milestone_props = {"kind": "backfill" if backfill else "live"}
            if auto:
                milestone_props["by"] = "auto"
            await _emit_event(user_id, milestone, milestone_props, once=True)
    except Exception:
        logger.exception("lifecycle: не записал workout_finished")


async def count_analytics_events_since(since: str) -> int:
    cur = await conn().execute("SELECT COUNT(*) FROM analytics_events WHERE created_at >= ?", (since,))
    return (await cur.fetchone())[0]


async def iter_analytics_events(since: str, limit: int, chunk: int = 5000):
    """Сырые события с `since` по порядку записи — для выгрузки /events_csv.
    Кусками по `chunk`, а не fetchall: в памяти держится кусок, не весь год.
    Строки — (created_at, user_id, platform, event, props, app_version)."""
    cur = await conn().execute(
        "SELECT created_at, user_id, platform, event, props, app_version FROM analytics_events "
        "WHERE created_at >= ? ORDER BY id LIMIT ?",
        (since, limit),
    )
    while True:
        rows = await cur.fetchmany(chunk)
        if not rows:
            break
        for row in rows:
            yield tuple(row)


async def analytics_event_users(since: str) -> list[aiosqlite.Row]:
    """Атлеты, у которых есть события с `since`, — признаки для когорт рядом с
    выгрузкой: когда завёлся, откуда пришёл, язык, где завёлся (app-only
    аккаунт — приложение) и есть ли у него вход в приложение.

    Строка — на КАЖДЫЙ user_id из событий, а не на каждую строку `users`:
    событие бывает и у того, чьей записи нет (команда боту без /start —
    `tg_message` пишется раньше заведения), и такой атлет иначе пропадал из
    джойна. У него `has_account` 0, остальные признаки пустые.

    `has_app` — тот же «человек с приложением», что у «Уведомлений»
    (_APP_USER_SQL: входил в приложение, app-only, привязанное устройство), плюс
    живой токен /v1. Раньше смотрели только токены, и app-only аккаунт, чей
    токен уже снят (выход, чистка), выходил «ios без приложения»."""
    cur = await conn().execute(
        "SELECT e.user_id, u.telegram_id IS NOT NULL AS has_account, u.created_at, u.source, "
        "u.lang, u.telegram_linked, u.install_id, "
        f"CASE WHEN u.telegram_id IS NULL THEN 0 ELSE ({_APP_USER_SQL} "
        "OR EXISTS (SELECT 1 FROM api_tokens t WHERE t.user_id = u.telegram_id)) END AS has_app "
        "FROM (SELECT DISTINCT user_id FROM analytics_events WHERE created_at >= ?) e "
        "LEFT JOIN users u ON u.telegram_id = e.user_id "
        "ORDER BY e.user_id",
        (since,),
    )
    return await cur.fetchall()


async def iter_funnel_events(since: str, limit: int, chunk: int = 5000):
    """Шаги воронки до входа с `since` — для выгрузки /events_csv рядом с
    событиями. Ключ — install_id установки, не аккаунт: после входа он ни с
    кем не связывается (см. таблицу funnel_events). Строки — (created_at,
    install_id, step, lang)."""
    cur = await conn().execute(
        "SELECT created_at, install_id, step, lang FROM funnel_events "
        "WHERE created_at >= ? ORDER BY id LIMIT ?",
        (since, limit),
    )
    while True:
        rows = await cur.fetchmany(chunk)
        if not rows:
            break
        for row in rows:
            yield tuple(row)


async def own_account_ids() -> set[int]:
    """Свои аккаунты для аналитики — одна точка для сводки (product_metrics,
    утренний отчёт) и выгрузки /events_csv: ADMIN_ID и TEST_USER_ID
    (config.limit_preview_ids) и все демо-входы по паролю — App Review
    (REVIEW_DEMO_*), прогон скриншотов с новичком и дорожками (WALK_DEMO_*) и
    каталоги коннекторов (CATALOG_DEMO_*). У демо провайдер один, `review_demo`
    (is_password_demo_account), а id синтетический и меняется, когда ревьюер
    удаляет аккаунт, — поэтому по таблице, а не по константе."""
    cur = await conn().execute(
        "SELECT DISTINCT user_id FROM auth_identities WHERE provider = 'review_demo'"
    )
    return config.limit_preview_ids() | {row[0] for row in await cur.fetchall()}


async def record_site_event(
    kind: str, page: str, lang: Optional[str], referrer: str, device: str,
    crawler: Optional[str] = None, utm: Optional[str] = None, target: Optional[str] = None,
    ua_family: Optional[str] = None,
) -> None:
    """Одна строка site_events (см. схему): ни адреса, ни id, ни cookies."""
    async with _write_lock:
        await conn().execute(
            "INSERT INTO site_events (kind, page, lang, referrer, device, crawler, utm, target, created_at, ua_family) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (kind, page, lang, referrer, device, crawler, utm, target, now_iso(), ua_family),
        )
        await conn().commit()


# Просмотр человеком (site_stats.py, «Человек — только подтверждённый
# браузером»): маячок `seen`; до первого маячка в базе подтверждать было
# нечем — людьми там считаются серверные `view`. Параметр — дата первого
# `seen` (site_confirmed_since) или NULL, если маячков ещё не было.
SITE_HUMAN_SQL = (
    "device <> 'bot' AND (kind = 'seen' OR (kind = 'view' AND (? IS NULL OR created_at < ?)))"
)


async def site_confirmed_since() -> Optional[str]:
    """Когда пришёл первый маячок браузера (`seen`) — с этой минуты людьми
    считаются только подтверждённые просмотры. None — маячков ещё не было."""
    cur = await conn().execute("SELECT MIN(created_at) FROM site_events WHERE kind = 'seen'")
    row = await cur.fetchone()
    if not row or not row[0]:
        return None
    # Переключение — за минуту до первого маячка: серверный просмотр той же страницы,
    # чей маячок пришёл секундой позже (время — до секунды), уже не считается вторым
    # человеком. Старая история до запуска маячков не задета.
    try:
        return (dt.datetime.fromisoformat(row[0]) - dt.timedelta(minutes=1)).isoformat(timespec="seconds")
    except ValueError:
        return row[0]


async def site_stats(days: int = 30, *, day: Optional[str] = None, top: int = 10) -> dict[str, Any]:
    """Сводка сайта для /growth: просмотры людей (подтверждённые браузером,
    SITE_HUMAN_SQL) по страницам, источникам и устройствам, просмотры без
    подтверждения, обходы роботов по именам и безымянные роботы по семейству
    UA, клики по кнопкам."""
    since, until = _growth_window(days, day)
    window = "created_at >= ? AND (? IS NULL OR created_at < ?)"
    args = (since, until, until)
    switch = await site_confirmed_since()

    async def rows(sql: str, extra: tuple = ()) -> list[aiosqlite.Row]:
        cur = await conn().execute(sql, args + extra)
        return await cur.fetchall()

    async def human_rows(sql: str, extra: tuple = ()) -> list[aiosqlite.Row]:
        return await rows(sql, (switch, switch) + extra)

    human = f"{window} AND {SITE_HUMAN_SQL}"
    views = (await human_rows(f"SELECT COUNT(*) FROM site_events WHERE {human}"))[0][0]
    # Серверные просмотры с человеческим устройством после переключения —
    # браузер их не подтвердил (скрейпер, предзагрузка, закрыли до показа).
    unconfirmed = "kind = 'view' AND device <> 'bot' AND created_at >= ? AND {}".format(window)
    unconfirmed_n = 0
    unconfirmed_families: list[tuple[str, int]] = []
    legacy_views = 0
    if switch is not None:
        cur = await conn().execute(f"SELECT COUNT(*) FROM site_events WHERE {unconfirmed}", (switch, *args))
        unconfirmed_n = (await cur.fetchone())[0]
        cur = await conn().execute(
            f"SELECT COALESCE(ua_family, '?'), COUNT(*) n FROM site_events WHERE {unconfirmed} AND device = 'desktop' "
            "GROUP BY 1 ORDER BY n DESC, 1 LIMIT 5", (switch, *args))
        unconfirmed_families = [(r[0], r[1]) for r in await cur.fetchall()]
        cur = await conn().execute(
            f"SELECT COUNT(*) FROM site_events WHERE kind = 'view' AND device <> 'bot' AND created_at < ? AND {window}",
            (switch, *args))
        legacy_views = (await cur.fetchone())[0]
    else:
        legacy_views = views
    return {
        "views": views,
        "confirmed_since": switch,
        "legacy_views": legacy_views,
        "unconfirmed": unconfirmed_n,
        "unconfirmed_families": unconfirmed_families,
        "pages": [(r[0], r[1]) for r in await human_rows(
            f"SELECT page, COUNT(*) n FROM site_events WHERE {human} GROUP BY page ORDER BY n DESC, page LIMIT ?", (top,))],
        "referrers": [(r[0], r[1]) for r in await human_rows(
            f"SELECT referrer, COUNT(*) n FROM site_events WHERE {human} GROUP BY referrer ORDER BY n DESC, referrer LIMIT ?", (top,))],
        "devices": [(r[0], r[1]) for r in await human_rows(
            f"SELECT device, COUNT(*) n FROM site_events WHERE {human} GROUP BY device ORDER BY n DESC, device")],
        "crawlers": [(r[0], r[1]) for r in await rows(
            f"SELECT crawler, COUNT(*) n FROM site_events WHERE kind = 'view' AND device = 'bot' AND {window} "
            "GROUP BY crawler ORDER BY n DESC, crawler")],
        "other_bots": [(r[0], r[1]) for r in await rows(
            f"SELECT COALESCE(ua_family, '?'), COUNT(*) n FROM site_events WHERE kind = 'view' AND device = 'bot' "
            f"AND crawler IN ('other', 'unknown', 'suspect') AND {window} GROUP BY 1 ORDER BY n DESC, 1 LIMIT 8")],
        "clicks": {r[0]: r[1] for r in await rows(
            f"SELECT target, COUNT(*) n FROM site_events WHERE kind = 'click' AND device <> 'bot' AND {window} GROUP BY target")},
        # Источник клика: `engine:<буква>` — поисковик, с которого начался
        # визит (site_stats.ENGINE_JS); у старых кликов — наш же домен.
        "click_referrers": [(r[0], r[1]) for r in await rows(
            f"SELECT referrer, COUNT(*) n FROM site_events WHERE kind = 'click' AND device <> 'bot' AND {window} "
            "GROUP BY referrer ORDER BY n DESC, referrer")],
        "embeds": (await rows(f"SELECT COUNT(*) FROM site_events WHERE kind = 'embed' AND device <> 'bot' AND {window}"))[0][0],
        # Предзагрузки из выдачи (site_stats.PREFETCH_KIND) — не люди; по источнику.
        "prefetches": [(r[0], r[1]) for r in await rows(
            f"SELECT referrer, COUNT(*) n FROM site_events WHERE kind = 'prefetch' AND device <> 'bot' AND {window} "
            "GROUP BY referrer ORDER BY n DESC, referrer LIMIT 5")],
        "ai_sources": _fold_ai_sources(await human_rows(
            f"SELECT referrer, utm, COUNT(*) n FROM site_events WHERE {human} "
            "AND (referrer IN ({}) OR utm IS NOT NULL) GROUP BY referrer, utm".format(
                ",".join("'" + r + "'" for r in sorted(_site_stats_module().AI_REFERRERS))
            ))),
    }


def _site_stats_module():
    # Имя `site_stats` в этом модуле занято функцией выше — модуль берём так.
    import site_stats

    return site_stats


def _fold_ai_sources(found: list[aiosqlite.Row]) -> list[tuple[str, int]]:
    """Переходы людей из AI-ассистентов по имени ассистента: по источнику
    или по utm_source, который ассистент дописал к ссылке."""
    totals: dict[str, int] = {}
    for referrer, utm, n in found:
        name = _site_stats_module().ai_source(referrer, utm)
        if name:
            totals[name] = totals.get(name, 0) + n
    return sorted(totals.items(), key=lambda item: (-item[1], item[0]))


async def site_visits_feed(limit: int = 30, offset: int = 0) -> list[aiosqlite.Row]:
    """Просмотры сайта, сложенные по 10 минутам: у людей в одном окне одна
    строка на (страница, источник, устройство) с числом — чтобы лента
    /activity не тонула в обновлениях одной страницы; роботы — одна строка на
    робота в окне (crawler, сколько страниц), как в логе процесса, а не по
    странице: обход ClaudeBot — это сотни адресов подряд. Люди — те же, что
    в /growth (SITE_HUMAN_SQL): подтверждённые браузером."""
    switch = await site_confirmed_since()
    cur = await conn().execute(
        "SELECT * FROM ("
        "SELECT substr(created_at, 1, 15) AS bucket, page, referrer, device, NULL AS crawler, COUNT(*) AS n "
        f"FROM site_events WHERE {SITE_HUMAN_SQL} "
        "GROUP BY bucket, page, referrer, device "
        "UNION ALL "
        "SELECT substr(created_at, 1, 15) AS bucket, '' AS page, '' AS referrer, 'bot' AS device, "
        "COALESCE(crawler, '?') AS crawler, COUNT(*) AS n "
        "FROM site_events WHERE kind = 'view' AND device = 'bot' "
        "GROUP BY bucket, COALESCE(crawler, '?')"
        ") ORDER BY bucket DESC, crawler IS NOT NULL, n DESC, page LIMIT ? OFFSET ?",
        (switch, switch, limit, offset),
    )
    return await cur.fetchall()


async def count_site_visit_buckets() -> int:
    switch = await site_confirmed_since()
    cur = await conn().execute(
        f"SELECT (SELECT COUNT(*) FROM (SELECT 1 FROM site_events WHERE {SITE_HUMAN_SQL} "
        "GROUP BY substr(created_at, 1, 15), page, referrer, device)) + "
        "(SELECT COUNT(*) FROM (SELECT 1 FROM site_events WHERE kind = 'view' AND device = 'bot' "
        "GROUP BY substr(created_at, 1, 15), COALESCE(crawler, '?')))",
        (switch, switch),
    )
    (count,) = await cur.fetchone()
    return count


async def prune_old_site_events(retention_days: int) -> int:
    cutoff = (dt.date.today() - dt.timedelta(days=retention_days)).isoformat()
    return await _prune_in_batches("site_events", "created_at < ?", (cutoff,))


async def prune_old_analytics_events(retention_days: int) -> int:
    cutoff = (dt.date.today() - dt.timedelta(days=retention_days)).isoformat()
    return await _prune_in_batches("analytics_events", "created_at < ?", (cutoff,))


def _day_bounds(day: str) -> tuple[str, str]:
    start = dt.date.fromisoformat(day)
    return start.isoformat(), (start + dt.timedelta(days=1)).isoformat()


async def active_users_by_platform(day: str) -> dict[int, set[str]]:
    """Кто что-то делал за сутки — и с какого клиента ('tg'/'ios').

    Три источника, потому что каждый в одиночку врёт: analytics_events — только
    с того дня, как появились; user_events — живёт месяц; подходы — навсегда, и
    на старых сутках (досчёт истории) это единственное, что осталось. Подход без
    клиента в базе — пометка 'sets', в разбивку по клиентам не идёт."""
    start, end = _day_bounds(day)
    out: dict[int, set[str]] = {}
    queries = (
        # push_sent и feedback_push_sent пишет сервер, когда шлёт пуш: получить
        # пуш — не значит быть активным.
        "SELECT user_id, platform FROM analytics_events WHERE created_at >= ? AND created_at < ? "
        "AND event NOT IN ('push_sent', 'feedback_push_sent')",
        "SELECT telegram_id, source FROM user_events WHERE created_at >= ? AND created_at < ?",
        "SELECT w.user_id, 'sets' FROM sets s JOIN workout_blocks b ON b.id = s.block_id "
        "JOIN workouts w ON w.id = b.workout_id WHERE s.created_at >= ? AND s.created_at < ?",
    )
    for sql in queries:
        cur = await conn().execute(sql, (start, end))
        for user_id, platform in await cur.fetchall():
            out.setdefault(user_id, set()).add(platform)
    return out


async def users_created_on(day: str) -> set[int]:
    start, end = _day_bounds(day)
    cur = await conn().execute(
        "SELECT telegram_id FROM users WHERE created_at >= ? AND created_at < ?", (start, end)
    )
    return {row[0] for row in await cur.fetchall()}


async def earliest_user_day() -> Optional[str]:
    cur = await conn().execute("SELECT MIN(created_at) FROM users")
    row = await cur.fetchone()
    return row[0][:10] if row and row[0] else None


async def day_activity_counts(day: str, exclude: set[int]) -> dict[str, float]:
    """Счётчики суток для daily_metrics, без своих аккаунтов (`exclude`)."""
    start, end = _day_bounds(day)
    skip = sorted(exclude) or [-1]
    marks = ",".join("?" * len(skip))
    sql = {
        "trained_users": (
            "SELECT COUNT(DISTINCT w.user_id) FROM sets s JOIN workout_blocks b ON b.id = s.block_id "
            "JOIN workouts w ON w.id = b.workout_id "
            f"WHERE s.created_at >= ? AND s.created_at < ? AND w.user_id NOT IN ({marks})"
        ),
        "sets_logged": (
            "SELECT COUNT(*) FROM sets s JOIN workout_blocks b ON b.id = s.block_id "
            "JOIN workouts w ON w.id = b.workout_id "
            f"WHERE s.created_at >= ? AND s.created_at < ? AND w.user_id NOT IN ({marks})"
        ),
        "workouts_finished": (
            "SELECT COUNT(*) FROM workouts WHERE status = 'finished' "
            f"AND finished_at >= ? AND finished_at < ? AND user_id NOT IN ({marks})"
        ),
        "ai_calls": (
            "SELECT COUNT(*) FROM cost_events WHERE created_at >= ? AND created_at < ? "
            f"AND (user_id IS NULL OR user_id NOT IN ({marks}))"
        ),
        "pushes_sent": (
            f"SELECT COUNT(*) FROM pushes WHERE sent_at >= ? AND sent_at < ? AND telegram_id NOT IN ({marks})"
        ),
        "app_opens": (
            "SELECT COUNT(*) FROM analytics_events WHERE event = 'app_open' "
            f"AND created_at >= ? AND created_at < ? AND user_id NOT IN ({marks})"
        ),
        "push_opens": (
            "SELECT COUNT(*) FROM analytics_events WHERE event = 'push_open' "
            f"AND created_at >= ? AND created_at < ? AND user_id NOT IN ({marks})"
        ),
        # Провайдер отказал тренеру (ai_trainer.provider_refusal_code): всего и
        # сколько раз не помог и повтор — атлет получил запасной ответ.
        "ai_refused": (
            "SELECT COUNT(*) FROM analytics_events WHERE event = 'ai_provider_refused' "
            f"AND created_at >= ? AND created_at < ? AND user_id NOT IN ({marks})"
        ),
        "ai_refused_fallback": (
            "SELECT COUNT(*) FROM analytics_events WHERE event = 'ai_provider_refused' "
            "AND json_extract(props, '$.outcome') = 'fallback' "
            f"AND created_at >= ? AND created_at < ? AND user_id NOT IN ({marks})"
        ),
        "app_session_seconds": (
            "SELECT COALESCE(SUM(CAST(json_extract(props, '$.seconds') AS REAL)), 0) "
            "FROM analytics_events WHERE event = 'app_background' "
            f"AND created_at >= ? AND created_at < ? AND user_id NOT IN ({marks})"
        ),
    }
    out: dict[str, float] = {}
    for metric, query in sql.items():
        cur = await conn().execute(query, (start, end, *skip))
        row = await cur.fetchone()
        out[metric] = float(row[0] or 0)
    cur = await conn().execute(
        "SELECT step, COUNT(*) FROM funnel_events WHERE created_at >= ? AND created_at < ? GROUP BY step",
        (start, end),
    )
    for step, n in await cur.fetchall():
        out[f"funnel_{step}"] = float(n)
    return out


async def push_deliveries(day: str, exclude: set[int]) -> list[tuple]:
    """Доставленные и недоставленные пуши суток без своих аккаунтов:
    (user_id, channel 'tg'|'ios', category, sent_at, ok). Telegram — строки
    pushes с channel='tg' (недоставленные туда не пишутся вовсе); iOS —
    серверные события push_sent из apns.send_alert, по одному на устройство."""
    start, end = _day_bounds(day)
    skip = sorted(exclude) or [-1]
    marks = ",".join("?" * len(skip))
    out: list[tuple] = []
    cur = await conn().execute(
        "SELECT telegram_id, category, sent_at FROM pushes WHERE channel = 'tg' "
        f"AND sent_at >= ? AND sent_at < ? AND telegram_id NOT IN ({marks})",
        (start, end, *skip),
    )
    for uid, category, sent_at in await cur.fetchall():
        out.append((uid, "tg", category, sent_at, True))
    cur = await conn().execute(
        "SELECT user_id, json_extract(props, '$.category'), created_at, "
        "COALESCE(json_extract(props, '$.ok'), 0) FROM analytics_events "
        f"WHERE event = 'push_sent' AND created_at >= ? AND created_at < ? AND user_id NOT IN ({marks})",
        (start, end, *skip),
    )
    for uid, category, created_at, ok in await cur.fetchall():
        out.append((uid, "ios", category, created_at, bool(ok)))
    return out


async def push_open_categories(day: str, exclude: set[int]) -> list[tuple[str, Optional[str]]]:
    """Каждый тап по пушу за сутки тапа — (platform, category). Событие
    push_open: 'ios' — тап по баннеру (присылает приложение), 'tg' — первое
    нажатие кнопки под пушем в Telegram (product_metrics.record_tg_push_tap)."""
    start, end = _day_bounds(day)
    skip = sorted(exclude) or [-1]
    marks = ",".join("?" * len(skip))
    cur = await conn().execute(
        "SELECT platform, json_extract(props, '$.category') FROM analytics_events "
        "WHERE event = 'push_open' "
        f"AND created_at >= ? AND created_at < ? AND user_id NOT IN ({marks})",
        (start, end, *skip),
    )
    return [(row[0], row[1]) for row in await cur.fetchall()]


async def event_counts(
    day: str, exclude: set[int], events: tuple[str, ...]
) -> dict[str, tuple[int, int]]:
    """Событие → (сколько раз, сколько разных людей) за сутки, без своих
    аккаунтов (`exclude`)."""
    start, end = _day_bounds(day)
    skip = sorted(exclude) or [-1]
    names = ",".join("?" * len(events))
    marks = ",".join("?" * len(skip))
    cur = await conn().execute(
        "SELECT event, COUNT(*), COUNT(DISTINCT user_id) FROM analytics_events "
        f"WHERE event IN ({names}) AND created_at >= ? AND created_at < ? "
        f"AND user_id NOT IN ({marks}) GROUP BY event",
        (*events, start, end, *skip),
    )
    return {row[0]: (int(row[1]), int(row[2])) for row in await cur.fetchall()}


async def set_input_counts(day: str, exclude: set[int]) -> dict[str, tuple[int, int]]:
    """Способ ввода подхода (`input` у `set_logged`) → (подходов, людей) за
    сутки без своих аккаунтов. Без `input` (старые события, фон) — `unknown`."""
    start, end = _day_bounds(day)
    skip = sorted(exclude) or [-1]
    marks = ",".join("?" * len(skip))
    cur = await conn().execute(
        "SELECT COALESCE(json_extract(props, '$.input'), 'unknown'), COUNT(*), COUNT(DISTINCT user_id) "
        "FROM analytics_events WHERE event = 'set_logged' "
        f"AND created_at >= ? AND created_at < ? AND user_id NOT IN ({marks}) GROUP BY 1",
        (start, end, *skip),
    )
    return {row[0]: (int(row[1]), int(row[2])) for row in await cur.fetchall()}


async def event_users(day: str, exclude: set[int], events: tuple[str, ...]) -> int:
    """Сколько разных людей за сутки прислали хоть одно из `events`."""
    start, end = _day_bounds(day)
    skip = sorted(exclude) or [-1]
    names = ",".join("?" * len(events))
    marks = ",".join("?" * len(skip))
    cur = await conn().execute(
        "SELECT COUNT(DISTINCT user_id) FROM analytics_events "
        f"WHERE event IN ({names}) AND created_at >= ? AND created_at < ? "
        f"AND user_id NOT IN ({marks})",
        (*events, start, end, *skip),
    )
    return int((await cur.fetchone())[0] or 0)


async def site_page_views(day: str, page: str) -> int:
    """Просмотры страницы сайта людьми за сутки (роботы не в счёт; люди —
    подтверждённые браузером, SITE_HUMAN_SQL)."""
    start, end = _day_bounds(day)
    switch = await site_confirmed_since()
    cur = await conn().execute(
        f"SELECT COUNT(*) FROM site_events WHERE {SITE_HUMAN_SQL} "
        "AND page = ? AND created_at >= ? AND created_at < ?",
        (switch, switch, page, start, end),
    )
    return int((await cur.fetchone())[0] or 0)


async def referral_signups_by_day(
    first_day: str, last_day: str, exclude: set[int], trained_within_days: int = 7
) -> dict[str, tuple[int, int, int]]:
    """Новые атлеты по приглашению (source 'referral' и автор) по суткам
    заведения в [first_day, last_day] — день → (завелись в боте, app-only
    аккаунт — как signup_platform в /events_csv, из них закончили тренировку у
    нас в `trained_within_days` суток после заведения; импорт не в счёт).

    Считается по users.source/referrer_id, а не по свойствам события `signup`:
    из приложения код (`POST /v1/me/referral`) приходит ПОСЛЕ заведения
    аккаунта, и у его `signup` источника нет. Бот (`?start=ref_<id>`) и
    приложение пишут одно и то же через set_user_source."""
    start, _ = _day_bounds(first_day)
    _, end = _day_bounds(last_day)
    skip = sorted(exclude) or [-1]
    marks = ",".join("?" * len(skip))
    cur = await conn().execute(
        "SELECT u.created_at, u.telegram_linked, "
        "(SELECT MIN(w.finished_at) FROM workouts w WHERE w.user_id = u.telegram_id "
        f"AND w.status = 'finished' AND NOT {IMPORTED_WORKOUT_SQL}) "
        "FROM users u WHERE u.source = 'referral' AND u.referrer_id IS NOT NULL "
        f"AND u.created_at >= ? AND u.created_at < ? AND u.telegram_id NOT IN ({marks})",
        (start, end, *skip),
    )
    out: dict[str, list[int]] = {}
    for created_at, linked, first_finished in await cur.fetchall():
        row = out.setdefault(str(created_at)[:10], [0, 0, 0])
        row[0 if linked else 1] += 1
        created, finished = _naive_utc(created_at), _naive_utc(first_finished)
        if (
            created is not None and finished is not None
            and finished - created <= dt.timedelta(days=trained_within_days)
        ):
            row[2] += 1
    return {day: (tg, ios, trained) for day, (tg, ios, trained) in out.items()}


def _naive_utc(value: Any) -> Optional[dt.datetime]:
    """Метка из базы → naive UTC (с поясом — переводится), мусор — None."""
    if not value:
        return None
    try:
        moment = dt.datetime.fromisoformat(str(value))
    except ValueError:
        return None
    if moment.tzinfo is not None:
        moment = moment.astimezone(dt.timezone.utc).replace(tzinfo=None)
    return moment


async def workout_moments(user_ids: set[int], since: str, until: str) -> list[tuple[int, str]]:
    """Начала и концы тренировок этих людей в окне [since, until) —
    (user_id, момент). Импорт из чужих приложений не в счёт: его время —
    история, а не ответ на пуш."""
    if not user_ids:
        return []
    ids = sorted(user_ids)
    marks = ",".join("?" * len(ids))
    out: list[tuple[int, str]] = []
    for column in ("started_at", "finished_at"):
        cur = await conn().execute(
            f"SELECT user_id, {column} FROM workouts WHERE source != 'import' "
            f"AND {column} >= ? AND {column} < ? AND user_id IN ({marks})",
            (since, until, *ids),
        )
        out.extend((row[0], row[1]) for row in await cur.fetchall())
    return out


async def upsert_daily_metrics(day: str, metrics: dict[str, float]) -> None:
    async with _write_lock:
        await conn().executemany(
            "INSERT INTO daily_metrics (day, metric, value) VALUES (?, ?, ?) "
            "ON CONFLICT (day, metric) DO UPDATE SET value = excluded.value",
            [(day, metric, float(value)) for metric, value in metrics.items()],
        )
        await conn().commit()


async def daily_metrics_days() -> set[str]:
    cur = await conn().execute("SELECT DISTINCT day FROM daily_metrics WHERE metric = 'active_users'")
    return {row[0] for row in await cur.fetchall()}


async def get_daily_metrics(since: Optional[str] = None) -> list[aiosqlite.Row]:
    cur = await conn().execute(
        "SELECT day, metric, value FROM daily_metrics WHERE (? IS NULL OR day >= ?) ORDER BY day, metric",
        (since, since),
    )
    return await cur.fetchall()


async def prune_old_funnel_events(retention_days: int) -> int:
    """Выкинуть шаги воронки старше retention_days — тот же срок, что у
    продуктовых событий (config.ANALYTICS_RETENTION_DAYS)."""
    cutoff = (dt.date.today() - dt.timedelta(days=retention_days)).isoformat()
    return await _prune_in_batches("funnel_events", "created_at < ?", (cutoff,))


async def prune_old_user_events(retention_days: int) -> int:
    """Выкинуть действия старше retention_days.

    Лог растёт быстрее всех остальных таблиц — по строке на каждое нажатие, — а
    смотрят в него всегда про недавнее: «что человек делал на этой неделе».
    """
    cutoff = (dt.date.today() - dt.timedelta(days=retention_days)).isoformat()
    return await _prune_in_batches("user_events", "created_at < ?", (cutoff,))


# ---------- отчёты о сбоях iOS (MetricKit) ----------
#
# Пишет api_v1_diagnostics.py, читает админская /crashes. Посмотреть руками:
#
#   SELECT app_version, build, kind, COUNT(*) FROM diagnostics
#   WHERE created_at >= datetime('now', '-7 days')
#   GROUP BY app_version, build, kind ORDER BY app_version DESC, build DESC;
#
#   -- последние падения с причиной:
#   SELECT created_at, app_version, build, device, os_version,
#          json_extract(payload, '$.diagnosticMetaData.exceptionType') AS exc,
#          json_extract(payload, '$.diagnosticMetaData.signal') AS sig,
#          json_extract(payload, '$.diagnosticMetaData.terminationReason') AS reason
#   FROM diagnostics WHERE kind = 'crash' ORDER BY id DESC LIMIT 20;


async def log_diagnostic(
    *,
    user_id: Optional[int],
    kind: str,
    payload: str,
    app_version: Optional[str],
    build: Optional[str],
    os_version: Optional[str],
    device: Optional[str],
) -> int:
    async with _write_lock:
        cur = await conn().execute(
            "INSERT INTO diagnostics "
            "(created_at, user_id, app_version, build, os_version, device, kind, payload) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (now_iso(), user_id, app_version, build, os_version, device, kind, payload),
        )
        await conn().commit()
        return cur.lastrowid


async def diagnostic_seen_before(
    *,
    diagnostic_id: int,
    kind: str,
    app_version: Optional[str],
    build: Optional[str],
    exception_type: Any,
    signal: Any,
) -> bool:
    """Был ли до записи `diagnostic_id` такой же сбой в той же сборке: тот же
    вид, тип исключения и сигнал из diagnosticMetaData (ops_alerts — тревога
    только на первый). `IS`, а не `=`: отсутствующая версия или сигнал — тоже
    признак, NULL с NULL должен совпасть."""
    cur = await conn().execute(
        "SELECT 1 FROM diagnostics WHERE id < ? AND kind = ? "
        "AND app_version IS ? AND build IS ? "
        "AND json_extract(payload, '$.diagnosticMetaData.exceptionType') IS ? "
        "AND json_extract(payload, '$.diagnosticMetaData.signal') IS ? LIMIT 1",
        (diagnostic_id, kind, app_version, build, exception_type, signal),
    )
    return await cur.fetchone() is not None


async def diagnostics_summary(days: int) -> list[aiosqlite.Row]:
    """Сколько сбоев каждого вида за последние `days` суток — по версиям и
    сборкам, свежие версии первыми."""
    since = (_utc_now() - dt.timedelta(days=days)).isoformat(timespec="seconds")
    cur = await conn().execute(
        "SELECT COALESCE(app_version, '?') AS app_version, COALESCE(build, '?') AS build, "
        "kind, COUNT(*) AS n, COUNT(DISTINCT user_id) AS users "
        "FROM diagnostics WHERE created_at >= ? "
        "GROUP BY 1, 2, kind ORDER BY 1 DESC, 2 DESC, n DESC",
        (since,),
    )
    return await cur.fetchall()


async def get_diagnostic(diagnostic_id: int) -> Optional[aiosqlite.Row]:
    """Один отчёт MetricKit целиком — админская `/crash N`."""
    cur = await conn().execute("SELECT * FROM diagnostics WHERE id = ?", (diagnostic_id,))
    return await cur.fetchone()


async def recent_crashes(days: int, limit: int) -> list[aiosqlite.Row]:
    """Последние падения за `days` суток с причиной из diagnosticMetaData —
    чтобы по сводке было видно, одно это падение или разные."""
    since = (_utc_now() - dt.timedelta(days=days)).isoformat(timespec="seconds")
    cur = await conn().execute(
        "SELECT id, created_at, user_id, app_version, build, os_version, device, "
        "json_extract(payload, '$.diagnosticMetaData.exceptionType') AS exception_type, "
        "json_extract(payload, '$.diagnosticMetaData.signal') AS signal, "
        "json_extract(payload, '$.diagnosticMetaData.terminationReason') AS termination_reason "
        "FROM diagnostics WHERE kind = 'crash' AND created_at >= ? "
        "ORDER BY id DESC LIMIT ?",
        (since, limit),
    )
    return await cur.fetchall()


async def prune_old_diagnostics(retention_days: int) -> int:
    """Выкинуть отчёты о сбоях старше retention_days: чинят свежие версии, а
    падение трёхмесячной сборки, которой ни у кого уже нет, чинить незачем."""
    cutoff = (dt.date.today() - dt.timedelta(days=retention_days)).isoformat()
    async with _write_lock:
        cur = await conn().execute("DELETE FROM diagnostics WHERE created_at < ?", (cutoff,))
        await conn().commit()
        return cur.rowcount


async def backup_to_file(dest_path: str) -> None:
    """Write a consistent snapshot of the live database to dest_path (must not already exist).

    `VACUUM INTO` refuses to run while the connection has any unfinished
    statement registered on it — not just a concurrent writer (those already
    queue behind `_write_lock`), but a reader's cursor that hasn't been fully
    drained yet. On the single shared connection that's a timing accident,
    not a real conflict: the offending cursor is normally done a beat later.
    Hit exactly this in prod (2026-09-12, 07:00:00 UTC) — the daily backup
    job collided with something mid-read and lost the day's disk copy until
    the hourly staleness check patched it 26h later. A few short retries
    turn that into a same-second recovery instead.
    """
    last_error: Optional[sqlite3.OperationalError] = None
    for attempt in range(5):
        if attempt:
            await asyncio.sleep(0.2 * attempt)
        try:
            async with _write_lock:
                await conn().execute("VACUUM INTO ?", (dest_path,))
            return
        except sqlite3.OperationalError as exc:
            if "statements in progress" not in str(exc):
                raise
            last_error = exc
            logger.warning("backup_to_file: VACUUM INTO collided with a live statement, retrying (%s)", exc)
    assert last_error is not None
    raise last_error


def verify_backup_file(path: str) -> None:
    """Проверить копию, прежде чем выдать её за бэкап: непустой файл и
    `PRAGMA integrity_check` == ok на САМОЙ копии (не на рабочей базе).

    Синхронная — зовётся через asyncio.to_thread со своим соединением: рабочее
    соединение занято живой базой. Бросает RuntimeError с причиной; огрызок
    (обрыв на полпути, полный диск) иначе выглядел бы свежим бэкапом, а возраст
    последней копии считается по mtime файла.
    """
    size = os.path.getsize(path)
    if size <= 0:
        raise RuntimeError("backup file is empty")
    check = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        rows = check.execute("PRAGMA integrity_check").fetchall()
    except sqlite3.Error as exc:  # не база вовсе / оборвана настолько, что не открыть
        raise RuntimeError(f"backup is not a readable database: {exc}") from exc
    finally:
        check.close()
    verdict = "; ".join(str(r[0]) for r in rows)
    if verdict != "ok":
        raise RuntimeError(f"backup integrity_check failed: {verdict[:300]}")


# ---------- push notifications ----------

async def exercise_history_spans(
    user_id: int, *, tz_offset: Optional[int] = None
) -> list[aiosqlite.Row]:
    """Для каждого упражнения — сколько раз оно встречалось и в каком окне.

    Один агрегат вместо перечитывания всей истории по тренировкам: разбору
    после импорта (ai_trainer.import_history_overview) нужны только даты
    первой и последней сессии на упражнение и их число — «бросил присед в
    марте» видно по разрыву между последней датой упражнения и последней
    датой во всей истории, а не по самим подходам.

    Даты — местные календарные (см. _local_day), а не сырой UTC из started_at:
    иначе сессия под утро могла бы округлиться на день раньше или позже, чем
    в остальном боте, и «последний раз тогда-то» не совпало бы с тем, что
    человек видит в истории.
    """
    day = _local_day("w.started_at", await _tz_offset_of(user_id, tz_offset))
    cur = await conn().execute(
        "SELECT e.display_name, g.name AS group_name, COUNT(DISTINCT w.id) AS sessions, "
        f"MIN({day}) AS first_at, MAX({day}) AS last_at "
        "FROM sets s "
        "JOIN block_exercises be ON be.block_id = s.block_id AND be.exercise_id = s.exercise_id "
        "JOIN workout_blocks b ON b.id = s.block_id "
        "JOIN workouts w ON w.id = b.workout_id "
        "JOIN exercises e ON e.id = s.exercise_id "
        "LEFT JOIN muscle_groups g ON g.id = e.primary_group_id "
        "WHERE w.user_id = ? AND w.status = 'finished' "
        "GROUP BY e.id ORDER BY sessions DESC",
        (user_id,),
    )
    return await cur.fetchall()


async def tonnage_since(
    user_id: int, since_date: str, *, tz_offset: Optional[int] = None
) -> float:
    """Total weight x reps across all finished-workout sets on/after since_date — for the weekly digest push.

    `since_date` приходит местной датой (дайджест считает окно от «сегодня»
    пользователя), поэтому и отсечка — по местному дню тренировки.
    """
    day = _local_day("w.started_at", await _tz_offset_of(user_id, tz_offset))
    cur = await conn().execute(
        "SELECT COALESCE(SUM(COALESCE(s.load_weight, s.weight) * s.reps), 0) FROM sets s "
        "JOIN workout_blocks b ON b.id = s.block_id "
        "JOIN workouts w ON w.id = b.workout_id "
        f"WHERE w.user_id = ? AND w.status = 'finished' AND {day} >= date(?)",
        (user_id, since_date),
    )
    (total,) = await cur.fetchone()
    return total


# Человек с приложением: входил в него (app_since), живёт только в нём
# (app-only) или держит привязанное устройство. Для «Уведомлений» (inbox.py).
_APP_USER_SQL = (
    "(u.app_since IS NOT NULL OR u.telegram_linked = 0 "
    "OR EXISTS (SELECT 1 FROM push_tokens p WHERE p.user_id = u.telegram_id))"
)


def _push_pool_filter(inbox_only: bool) -> str:
    """Пул ежедневного пуша: включившие пуши — или, при `inbox_only`,
    выключившие их люди с приложением: им тот же сигнал ложится только в
    «Уведомления», без Telegram и без баннера (engagement._deliver)."""
    if inbox_only:
        return f"u.pushes_enabled = 0 AND {_APP_USER_SQL}"
    return "u.pushes_enabled = 1"


async def list_engagement_eligible_user_ids(*, inbox_only: bool = False) -> list[tuple[int, int]]:
    """(telegram_id, tz_offset) for users with a finished workout who haven't
    turned pushes off — the daily job's walk pool. `inbox_only` — the other
    pool: app users who turned pushes off (see _push_pool_filter).

    The offset comes along because the job now runs hourly and sends to each user
    when it's ENGAGEMENT_HOUR *for them*; without it everyone got their "evening"
    push at the server's evening.
    """
    cur = await conn().execute(
        "SELECT DISTINCT w.user_id, u.tz_offset FROM workouts w "
        "JOIN users u ON u.telegram_id = w.user_id "
        f"WHERE w.status = 'finished' AND {_push_pool_filter(inbox_only)}"
    )
    return [(r["user_id"], r["tz_offset"]) for r in await cur.fetchall()]


# Активная тренировка новичка свежее этого — он сейчас в зале, напоминание
# «дневник пустой» не шлём (list_newbie_user_ids).
NEWBIE_ACTIVE_WORKOUT_HOURS = 12


async def list_newbie_user_ids(*, inbox_only: bool = False) -> list[tuple[int, str]]:
    """Users who never finished a workout — the separate walk pool for the newbie nudge.

    Disjoint from `list_engagement_eligible_user_ids` by construction (that one requires
    a finished workout, this one requires the absence of one), so a user is only ever
    walked by one of the two daily loops. Returns `created_at` alongside the id since
    the nudge is timed off signup date, not off a last-workout date these users don't have,
    and `tz_offset` so the send lands at the user's own evening (see the engagement job).

    Тот, у кого прямо сейчас идёт тренировка (status='active', начата не
    раньше NEWBIE_ACTIVE_WORKOUT_HOURS часов назад), в пул не попадает: «дневник
    пока пустой, залогируй хоть один подход» посреди его первой тренировки —
    неправда, он как раз логирует. Брошенная активная тренировка сама не
    закрывается, поэтому старая не в счёт: нажал «Начать» и ушёл — напоминание
    вернётся. started_at — наивный UTC ISO (now_iso), сравнение через
    datetime(), чтобы формат с пробелом или поясом не ломал порог.
    """
    fresh_since = (_utc_now() - dt.timedelta(hours=NEWBIE_ACTIVE_WORKOUT_HOURS)).isoformat(timespec="seconds")
    cur = await conn().execute(
        "SELECT u.telegram_id, u.created_at, u.tz_offset FROM users u "
        f"WHERE {_push_pool_filter(inbox_only)} AND NOT EXISTS ("
        "SELECT 1 FROM workouts w WHERE w.user_id = u.telegram_id "
        "AND (w.status = 'finished' OR (w.status = 'active' "
        "AND datetime(w.started_at) >= datetime(?))))",
        (fresh_since,),
    )
    return [(r["telegram_id"], r["created_at"], r["tz_offset"]) for r in await cur.fetchall()]


async def list_feedback_push_candidates() -> list[aiosqlite.Row]:
    """Пул iOS-пуша «Как тебе дневник?» (engagement._send_feedback_pushes): у
    кого есть хотя бы одна законченная тренировка, iOS-токен и не выключены
    пуши. Демо-аккаунты App Review и прогона скриншотов (auth_identities,
    провайдер `review_demo`) сюда не попадают никогда: у них нет живого
    человека, которому было бы что рассказать.

    Строка: telegram_id, tz_offset, feedback_push_at, first_finished_at и
    last_finished_at — первая и последняя законченная тренировка в naive UTC
    (`datetime()` выравнивает формат: у импортированных бывает пробел вместо
    `T`). Окончание — finished_at, а без него (старые записи) — started_at.
    Остальное (задержка, интервал, тихие часы) решает engagement.
    """
    cur = await conn().execute(
        "SELECT u.telegram_id, u.tz_offset, u.feedback_push_at, "
        "MIN(datetime(COALESCE(w.finished_at, w.started_at))) AS first_finished_at, "
        "MAX(datetime(COALESCE(w.finished_at, w.started_at))) AS last_finished_at "
        "FROM users u JOIN workouts w ON w.user_id = u.telegram_id "
        "WHERE w.status = 'finished' AND u.pushes_enabled = 1 "
        "AND EXISTS (SELECT 1 FROM push_tokens t WHERE t.user_id = u.telegram_id AND t.platform = 'ios') "
        "AND NOT EXISTS (SELECT 1 FROM auth_identities a "
        "WHERE a.user_id = u.telegram_id AND a.provider = 'review_demo') "
        "GROUP BY u.telegram_id"
    )
    return list(await cur.fetchall())


async def list_you_video_candidates() -> list[aiosqlite.Row]:
    """Пул iOS-пуша о вехе «смотри, как ты вырос» (engagement._send_you_video_
    pushes): законченная тренировка есть, iOS-токен есть, пуши не выключены.
    Демо-аккаунты App Review и прогона скриншотов (провайдер `review_demo`) —
    никогда, как и у пуша с запросом отзыва.

    Строка: telegram_id, tz_offset, gender, lang, you_video_milestone.
    Вехи, окно и активность решает engagement."""
    cur = await conn().execute(
        "SELECT u.telegram_id, u.tz_offset, u.gender, u.lang, u.you_video_milestone "
        "FROM users u WHERE u.pushes_enabled = 1 "
        "AND EXISTS (SELECT 1 FROM workouts w WHERE w.user_id = u.telegram_id AND w.status = 'finished') "
        "AND EXISTS (SELECT 1 FROM push_tokens t WHERE t.user_id = u.telegram_id AND t.platform = 'ios') "
        "AND NOT EXISTS (SELECT 1 FROM auth_identities a "
        "WHERE a.user_id = u.telegram_id AND a.provider = 'review_demo')"
    )
    return list(await cur.fetchall())


async def last_in_app_workout_date(user_id: int, *, tz_offset: Optional[int] = None) -> Optional[str]:
    """Местный день (YYYY-MM-DD) последней законченной тренировки, записанной
    у нас, — без перенесённых импортом (IMPORTED_WORKOUT_SQL). None — таких
    нет. Тот же местный день, что у list_finished_workout_dates."""
    day = _local_day("started_at", await _tz_offset_of(user_id, tz_offset))
    cur = await conn().execute(
        f"SELECT MAX({day}) FROM workouts "
        f"WHERE user_id = ? AND status = 'finished' AND NOT {IMPORTED_WORKOUT_SQL}",
        (user_id,),
    )
    row = await cur.fetchone()
    return row[0] if row else None


async def mark_you_video_milestone(telegram_id: int, days: int) -> None:
    """Запомнить веху, о которой ушёл пуш «смотри, как ты вырос». Только
    вверх: меньшая веха после большей не пишется."""
    async with _write_lock:
        await conn().execute(
            "UPDATE users SET you_video_milestone = MAX(you_video_milestone, ?) WHERE telegram_id = ?",
            (int(days), telegram_id),
        )
        await conn().commit()


async def mark_feedback_push_sent(telegram_id: int, sent_at: str) -> None:
    """Запомнить, когда ушёл пуш «Как тебе дневник?» — от этой метки считается
    следующий интервал (config.FEEDBACK_PUSH_INTERVAL_DAYS)."""
    async with _write_lock:
        await conn().execute(
            "UPDATE users SET feedback_push_at = ? WHERE telegram_id = ?", (sent_at, telegram_id)
        )
        await conn().commit()


async def count_support_messages_since(user_id: int, sender: str, since: str) -> int:
    """Сколько реплик `sender` в ветке `user_id` с момента `since` (naive UTC)
    включительно — чтобы засчитать ответом на пуш с запросом отзыва только
    первую."""
    cur = await conn().execute(
        "SELECT COUNT(*) FROM support_messages WHERE user_id = ? AND sender = ? "
        "AND datetime(created_at) >= datetime(?)",
        (user_id, sender, since),
    )
    (count,) = await cur.fetchone()
    return int(count)


async def get_rotation_bag(telegram_id: int, category: str) -> list[int]:
    cur = await conn().execute(
        "SELECT bag FROM push_rotation WHERE telegram_id = ? AND category = ?",
        (telegram_id, category),
    )
    row = await cur.fetchone()
    if row is None:
        return []
    return json.loads(row["bag"])


async def save_rotation_bag(telegram_id: int, category: str, bag: list[int]) -> None:
    async with _write_lock:
        await conn().execute(
            "INSERT INTO push_rotation (telegram_id, category, bag) VALUES (?, ?, ?) "
            "ON CONFLICT (telegram_id, category) DO UPDATE SET bag = excluded.bag",
            (telegram_id, category, json.dumps(bag)),
        )
        await conn().commit()


# ---------- AI trainer: daily web-search quota ----------
#
# «Сегодня» здесь — сутки пользователя, а не сервера: дневная квота, которая
# обнуляется в 03:00 по местному времени, выглядит произвольной, а у кого-то
# сбрасывалась ровно посреди вечерней тренировки. Чтение и запись берут день
# одинаково, поэтому счётчик всегда попадает в ту же строку.


async def _quota_day(telegram_id: int) -> str:
    """Календарный день пользователя (YYYY-MM-DD) для дневных квот."""
    offset = await user_tz_offset(telegram_id)
    local_now = dt.datetime.now(dt.timezone.utc).replace(tzinfo=None) + dt.timedelta(hours=offset)
    return local_now.date().isoformat()


async def get_ai_search_count_today(telegram_id: int) -> int:
    cur = await conn().execute(
        "SELECT count FROM ai_search_usage WHERE telegram_id = ? AND date = ?",
        (telegram_id, await _quota_day(telegram_id)),
    )
    row = await cur.fetchone()
    return row["count"] if row else 0


def _utc_day() -> str:
    """Сутки по UTC — для глобальных потолков, привязанных к счёту провайдера."""
    return dt.datetime.now(dt.timezone.utc).date().isoformat()


async def get_ai_search_count_global(date_str: Optional[str] = None) -> int:
    """Сколько живых поисков сделали ВСЕ пользователи за сутки по UTC.

    Без даты — за текущие сутки (так её спрашивает потолок в ai_trainer), с
    датой — за конкретные (так её спрашивает дневной отчёт админу).
    """
    cur = await conn().execute(
        "SELECT count FROM ai_search_global_usage WHERE date = ?",
        (date_str or _utc_day(),),
    )
    row = await cur.fetchone()
    return row["count"] if row else 0


async def increment_ai_search_count(telegram_id: int) -> None:
    """Плюс один личный поиск (см. `try_increment_ai_search_count_global` для
    общего потолка — он теперь резервируется отдельно, ДО сетевого похода, а
    не одной транзакцией вместе с этим счётчиком).

    Личный счётчик по-прежнему двигается ПОСЛЕ реальной находки (контракт
    «квота списывается только за состоявшийся поиск», как у вопросов и еды):
    гонка тут — один и тот же человек присылает два вопроса подряд, а не сто
    разных людей одновременно, — и `ai_trainer._search_block` уже сериализует
    поисковые шаги одного пользователя через `ai_limits.check`, так что цена
    редкого перерасхода на единицу меньше цены усложнения контракта.
    """
    today = await _quota_day(telegram_id)
    async with _write_lock:
        await conn().execute(
            "INSERT INTO ai_search_usage (telegram_id, date, count) VALUES (?, ?, 1) "
            "ON CONFLICT (telegram_id, date) DO UPDATE SET count = count + 1",
            (telegram_id, today),
        )
        await conn().commit()


async def try_increment_ai_search_count_global(limit: int, date_str: Optional[str] = None) -> bool:
    """Атомарно занять один слот в ОБЩЕМ (на всех пользователей сразу) потолке
    живых поисков — до сетевого похода, а не после.

    Раньше место резервировалось так: прочитать счётчик (`ai_limits.check`),
    решить «можно», сходить в сеть (секунды), и только если нашлось что-то
    полезное — увеличить счётчик. Между чтением и записью гонка была РЕАЛЬНОЙ,
    потому что она не про одного человека (его вопросы и так сериализует
    `ai_limits.check`/`_search_block` внутри одного запроса) — она про N
    разных людей, чьи вопросы пришли параллельно и все успели прочитать один
    и тот же счётчик ДО того, как кто-либо из них его увеличил. Личная квота
    такого не боится (она про одного человека и одну переписку), а общий
    потолок — это ровно тот случай, где гонка опаснее контракта «квота
    списывается только за находку»: лучше иногда зарезервировать слот под
    поиск, который не найдёт ничего полезного, чем пропустить N поисков сверх
    потолка одновременным всплеском.

    `UPDATE ... WHERE count < limit` — одно атомарное выражение SQLite: даже
    без внешнего `_write_lock` (который тут всё равно есть, для единообразия)
    два одновременных запроса не могут оба увидеть count=9 из 10 и оба его
    провести — rowcount у одного из них будет 0.

    limit <= 0 — потолок снят переменной окружения: обычный инкремент без
    ограничения, тем же способом, что и у `_exhausted` в ai_limits.py.
    """
    today = date_str or _utc_day()
    async with _write_lock:
        await conn().execute(
            "INSERT INTO ai_search_global_usage (date, count) VALUES (?, 0) "
            "ON CONFLICT (date) DO NOTHING",
            (today,),
        )
        if limit > 0:
            cur = await conn().execute(
                "UPDATE ai_search_global_usage SET count = count + 1 "
                "WHERE date = ? AND count < ?",
                (today, limit),
            )
        else:
            cur = await conn().execute(
                "UPDATE ai_search_global_usage SET count = count + 1 WHERE date = ?",
                (today,),
            )
        await conn().commit()
        return cur.rowcount > 0


async def get_ai_question_count_today(telegram_id: int) -> int:
    cur = await conn().execute(
        "SELECT count FROM ai_question_usage WHERE telegram_id = ? AND date = ?",
        (telegram_id, await _quota_day(telegram_id)),
    )
    row = await cur.fetchone()
    return row["count"] if row else 0


async def increment_ai_question_count(telegram_id: int) -> None:
    today = await _quota_day(telegram_id)
    async with _write_lock:
        await conn().execute(
            "INSERT INTO ai_question_usage (telegram_id, date, count) VALUES (?, ?, 1) "
            "ON CONFLICT (telegram_id, date) DO UPDATE SET count = count + 1",
            (telegram_id, today),
        )
        await conn().commit()


async def try_increment_ai_question_count(telegram_id: int, limit: int, *, kind: str = "text") -> bool:
    """Атомарно списать один вопрос из дневной квоты — но только если она ещё
    не выбрана к моменту записи.

    Контракт «квота списывается только при готовом ответе» (см. комментарий
    в handlers/ai_trainer.py у вызова) тут НЕ меняется: списание по-прежнему
    происходит ПОСЛЕ ответа модели, не до него, — сорвавшийся у провайдера
    запрос по-прежнему не стоит человеку вопроса. Меняется только сама
    операция списания: раньше «прочитать счётчик» (для проверки лимита) и
    «увеличить его» были двумя разными обращениями к базе с самим ответом
    модели между ними — и в этом промежутке гонка была возможна, пусть и
    маловероятна (см. `handlers/ai_trainer._try_claim_busy`, который и так
    не даёт ОДНОМУ пользователю иметь два вопроса в полёте одновременно).
    Теперь это одно атомарное `UPDATE ... WHERE count < limit`: даже если
    что-то в будущем ослабит защиту busy-замка, счётчик не сможет перескочить
    свой потолок больше чем на действие, которое СТРОГО единственным успело
    в него попасть.

    limit <= 0 — квота снята (см. `AI_QUESTION_DAILY_LIMIT=0` как переменная
    окружения) — обычный инкремент без ограничения.

    Списание — это и есть «вопрос тренеру состоялся»: здесь же событие
    `ai_question` (`kind` text|photo|video|voice, lifecycle_events), одно на
    отвеченный вопрос — и в боте, и в приложении, — без текста вопроса.
    """
    today = await _quota_day(telegram_id)
    async with _write_lock:
        await conn().execute(
            "INSERT INTO ai_question_usage (telegram_id, date, count) VALUES (?, ?, 0) "
            "ON CONFLICT (telegram_id, date) DO NOTHING",
            (telegram_id, today),
        )
        if limit > 0:
            cur = await conn().execute(
                "UPDATE ai_question_usage SET count = count + 1 "
                "WHERE telegram_id = ? AND date = ? AND count < ?",
                (telegram_id, today, limit),
            )
        else:
            cur = await conn().execute(
                "UPDATE ai_question_usage SET count = count + 1 "
                "WHERE telegram_id = ? AND date = ?",
                (telegram_id, today),
            )
        charged = cur.rowcount > 0
        await _emit_event(
            telegram_id, lifecycle_events.AI_QUESTION, {"kind": lifecycle_events.ai_question_kind(kind)}
        )
        await conn().commit()
        return charged


async def get_ai_video_count_today(telegram_id: int) -> int:
    cur = await conn().execute(
        "SELECT count FROM ai_video_usage WHERE telegram_id = ? AND date = ?",
        (telegram_id, await _quota_day(telegram_id)),
    )
    row = await cur.fetchone()
    return row["count"] if row else 0


async def increment_ai_video_count(telegram_id: int) -> None:
    """Списать разбор видео — платный вызов состоялся (video_analysis.analyze).
    Здесь же событие `video_review`: одно на состоявшийся разбор."""
    today = await _quota_day(telegram_id)
    async with _write_lock:
        await conn().execute(
            "INSERT INTO ai_video_usage (telegram_id, date, count) VALUES (?, ?, 1) "
            "ON CONFLICT (telegram_id, date) DO UPDATE SET count = count + 1",
            (telegram_id, today),
        )
        await _emit_event(telegram_id, lifecycle_events.VIDEO_REVIEW)
        await conn().commit()


async def get_ai_usage_today(telegram_id: int, kind: str) -> int:
    """Сколько раз за сутки пользователя списан этот вид (таблица `ai_usage`)."""
    cur = await conn().execute(
        "SELECT count FROM ai_usage WHERE telegram_id = ? AND kind = ? AND date = ?",
        (telegram_id, kind, await _quota_day(telegram_id)),
    )
    row = await cur.fetchone()
    return row["count"] if row else 0


async def increment_ai_usage(telegram_id: int, kind: str) -> None:
    today = await _quota_day(telegram_id)
    async with _write_lock:
        await conn().execute(
            "INSERT INTO ai_usage (telegram_id, kind, date, count) VALUES (?, ?, ?, 1) "
            "ON CONFLICT (telegram_id, kind, date) DO UPDATE SET count = count + 1",
            (telegram_id, kind, today),
        )
        await conn().commit()


async def add_physique_check(user_id: int, pose: str, data: dict[str, Any]) -> int:
    """Сохранить оценку формы; вернёт её id."""
    async with _write_lock:
        cur = await conn().execute(
            "INSERT INTO physique_checks (user_id, created_at, pose, data) VALUES (?, ?, ?, ?)",
            (user_id, now_iso(), pose, json.dumps(data, ensure_ascii=False)),
        )
        await conn().commit()
        return int(cur.lastrowid)


async def list_physique_checks(user_id: int, limit: int = 50) -> list[Any]:
    """Оценки формы атлета, новые первыми."""
    cur = await conn().execute(
        "SELECT id, created_at, pose, data FROM physique_checks WHERE user_id = ? "
        "ORDER BY created_at DESC, id DESC LIMIT ?",
        (user_id, limit),
    )
    return list(await cur.fetchall())


async def last_physique_check(user_id: int, pose: str) -> Optional[Any]:
    """Последняя оценка этой позы — с ней сравнивается новая."""
    cur = await conn().execute(
        "SELECT id, created_at, pose, data FROM physique_checks WHERE user_id = ? AND pose = ? "
        "ORDER BY created_at DESC, id DESC LIMIT 1",
        (user_id, pose),
    )
    return await cur.fetchone()


async def delete_physique_check(user_id: int, check_id: int) -> bool:
    async with _write_lock:
        cur = await conn().execute(
            "DELETE FROM physique_checks WHERE id = ? AND user_id = ?", (check_id, user_id),
        )
        await conn().commit()
        return cur.rowcount > 0


async def whats_new_seen_ids(user_id: int) -> set[str]:
    """Id анонсов «Что нового», которые атлет уже видел."""
    cur = await conn().execute(
        "SELECT announcement_id FROM whats_new_seen WHERE user_id = ?", (user_id,),
    )
    return {row[0] for row in await cur.fetchall()}


async def mark_whats_new_seen(user_id: int, announcement_id: str) -> None:
    """Отметить анонс увиденным; повтор ничего не меняет (первая дата остаётся)."""
    async with _write_lock:
        await conn().execute(
            "INSERT OR IGNORE INTO whats_new_seen (user_id, announcement_id, seen_at) VALUES (?, ?, ?)",
            (user_id, announcement_id, now_iso()),
        )
        await conn().commit()


async def add_future_generation(user_id: int, mode: str, data: dict[str, Any], has_image: bool) -> int:
    """Записать генерацию «Ты через год»; вернёт её id."""
    async with _write_lock:
        cur = await conn().execute(
            "INSERT INTO future_generations (user_id, created_at, mode, data, has_image) VALUES (?, ?, ?, ?, ?)",
            (user_id, now_iso(), mode, json.dumps(data, ensure_ascii=False), 1 if has_image else 0),
        )
        await conn().commit()
        return int(cur.lastrowid)


async def list_future_generations(user_id: int, limit: int = 50) -> list[Any]:
    """Генерации атлета, новые первыми."""
    cur = await conn().execute(
        "SELECT id, created_at, mode, data, has_image FROM future_generations WHERE user_id = ? "
        "ORDER BY created_at DESC, id DESC LIMIT ?",
        (user_id, limit),
    )
    return list(await cur.fetchall())


async def get_future_generation(user_id: int, generation_id: int) -> Optional[Any]:
    cur = await conn().execute(
        "SELECT id, created_at, mode, data, has_image FROM future_generations WHERE id = ? AND user_id = ?",
        (generation_id, user_id),
    )
    return await cur.fetchone()


async def delete_future_generation(user_id: int, generation_id: int) -> bool:
    async with _write_lock:
        cur = await conn().execute(
            "DELETE FROM future_generations WHERE id = ? AND user_id = ?", (generation_id, user_id),
        )
        await conn().commit()
        return cur.rowcount > 0


async def future_generation_ids(user_id: int) -> list[int]:
    """Id генераций с картинкой — снять файлы до сноса аккаунта."""
    cur = await conn().execute(
        "SELECT id FROM future_generations WHERE user_id = ? AND has_image = 1", (user_id,),
    )
    return [int(row[0]) for row in await cur.fetchall()]


async def has_limit_ack(telegram_id: int, kind: str, date_str: str) -> bool:
    cur = await conn().execute(
        "SELECT 1 FROM ai_limit_ack WHERE telegram_id = ? AND kind = ? AND date = ?",
        (telegram_id, kind, date_str),
    )
    return await cur.fetchone() is not None


async def record_limit_ack(telegram_id: int, kind: str, date_str: str) -> None:
    async with _write_lock:
        await conn().execute(
            "INSERT OR IGNORE INTO ai_limit_ack (telegram_id, kind, date) VALUES (?, ?, ?)",
            (telegram_id, kind, date_str),
        )
        await conn().commit()


async def prune_old_ai_usage(keep_days: int = 30) -> int:
    """Счётчики квот голоса/импорта/провальных видео (`ai_usage`) старше месяца:
    читаются они только за сегодня, таблица иначе растёт вечно."""
    cutoff = (dt.date.fromisoformat(_utc_day()) - dt.timedelta(days=keep_days)).isoformat()
    async with _write_lock:
        cur = await conn().execute("DELETE FROM ai_usage WHERE date < ?", (cutoff,))
        await conn().commit()
        return cur.rowcount


async def prune_old_limit_acks(keep_days: int = 7) -> int:
    """Расписки старше недели. Читаются они только за сегодня, но таблица иначе
    растёт вечно — как и cost_events, чистим в том же ночном джобе."""
    cutoff = (dt.date.today() - dt.timedelta(days=keep_days)).isoformat()
    async with _write_lock:
        cur = await conn().execute("DELETE FROM ai_limit_ack WHERE date < ?", (cutoff,))
        await conn().commit()
        return cur.rowcount


# ---------- AI trainer: durable chat history ----------
#
# Separate from the live in-FSM window (handlers/ai_trainer.py's ai_history,
# capped and reset with the conversation) — this is the long log (kept
# config.AI_CONVERSATION_RETENTION_DAYS, see prune_old_ai_chat_messages),
# queryable on demand via the get_full_chat_history tool (ai_trainer.py) when
# a question references something older than what's in the live window.

# Hard cap on a single get_full_chat_history read, not on storage — keeps a
# single tool call bounded regardless of how long the relationship with a
# user has been going.
MAX_AI_CHAT_HISTORY_READ = 300


async def add_ai_chat_message(telegram_id: int, role: str, content: str) -> None:
    async with _write_lock:
        await conn().execute(
            "INSERT INTO ai_chat_messages (telegram_id, role, content, created_at) VALUES (?, ?, ?, ?)",
            (telegram_id, role, content, now_iso()),
        )
        await conn().commit()


async def prune_old_ai_chat_messages(retention_days: int) -> int:
    """Снести реплики вечного лога бота старше retention_days
    (config.AI_CONVERSATION_RETENTION_DAYS — тот же срок, что у журнала
    ai_turn_log и архива разговоров приложения: политика описывает их одной
    строкой). get_full_chat_history после этого вспоминает полгода, а не всё."""
    cutoff = (dt.date.today() - dt.timedelta(days=retention_days)).isoformat()
    async with _write_lock:
        cur = await conn().execute("DELETE FROM ai_chat_messages WHERE created_at < ?", (cutoff,))
        await conn().commit()
    return cur.rowcount or 0


async def get_ai_chat_history(telegram_id: int, limit: int = MAX_AI_CHAT_HISTORY_READ) -> list[aiosqlite.Row]:
    cur = await conn().execute(
        "SELECT role, content, created_at FROM ai_chat_messages WHERE telegram_id = ? "
        "ORDER BY id DESC LIMIT ?",
        (telegram_id, limit),
    )
    rows = await cur.fetchall()
    return list(reversed(rows))


# ---------- AI trainer: persistent /v1 conversation (see api_v1_ai.py) ----------
#
# Тот же смысл, что у ai_history в FSM бота, но переживает рестарт процесса и
# не привязан к одному конкретному чату Telegram — ради него и заведён (см.
# ai_conversation_turns в SCHEMA выше). НЕ путать с ai_chat_messages чуть выше:
# та таблица — вечный лог для инструмента модели get_full_chat_history
# (текст-в-текст, без tool-calls, никогда не режется), а эта — рабочее окно
# контекста, которое ПОДАЁТСЯ модели на вход следующего вопроса и поэтому
# обязано быть маленьким и в wire-формате.

# Сколько последних ходов держим на пользователя. Бесконечный диалог — это
# бесконечно растущий промпт: даже с обрезкой по символам внутри ai_trainer
# (config.AI_WIRE_HISTORY_MAX_CHARS) каждый лишний старый ход в БД — это лишняя
# строка, которую придётся один раз перечитать и тут же выбросить. 20 ходов —
# с запасом больше, чем помещается в один экран чата на телефоне, и не такая
# зона, где всерьёз потребуется история на сотни сообщений назад (для этого
# есть get_full_chat_history — поиск по вечному логу, а не окно контекста).
MAX_AI_CONVERSATION_TURNS = 20


async def get_ai_conversation_wire_history(telegram_id: int) -> list[dict[str, Any]]:
    """wire-формат для ai_trainer.ask(..., history=...): всё, что реально
    уехало модели на последнем ходу этого пользователя (уже обрезано по
    символам внутри ai_trainer — см. wire_json в SCHEMA). Пусто у нового
    разговора: он и начинается с того, что номер разговора сменился, а ходов
    под новым номером ещё нет — именно этим «начать заново» и работает."""
    cur = await conn().execute(
        "SELECT wire_json FROM ai_conversation_turns "
        "WHERE telegram_id = ? AND conversation_id = ? ORDER BY id DESC LIMIT 1",
        (telegram_id, await current_ai_conversation_id(telegram_id)),
    )
    row = await cur.fetchone()
    if row is None:
        return []
    try:
        wire = json.loads(row["wire_json"])
    except (TypeError, ValueError):
        # Битая строка (не должна случаться, но лучше пустая история, чем
        # 500 на каждом следующем вопросе).
        logger.exception("corrupt ai_conversation_turns.wire_json for user %s", telegram_id)
        return []
    if wire:
        return wire
    # Ход есть, а wire пуст — разговор вернули из архива
    # (activate_ai_conversation), где wire обнуляют. Собираем контекст из
    # видимых реплик в памяти, в базу не пишем.
    cur = await conn().execute(
        "SELECT question, answer FROM ai_conversation_turns "
        "WHERE telegram_id = ? AND conversation_id = ? ORDER BY id DESC LIMIT ?",
        (telegram_id, await current_ai_conversation_id(telegram_id), MAX_AI_CONVERSATION_TURNS),
    )
    rebuilt: list[dict[str, Any]] = []
    for turn in reversed(list(await cur.fetchall())):
        rebuilt.append({"role": "user", "content": turn["question"]})
        rebuilt.append({"role": "assistant", "content": turn["answer"]})
    return rebuilt


def chat_image_names(value: Optional[str]) -> list[str]:
    """Имена файлов вложений хода из ai_conversation_turns.image_path — по
    порядку. Одно фото (и все ходы до нескольких фото) лежит голым именем,
    несколько — JSON-списком (см. encode_chat_image_names)."""
    if not value:
        return []
    if value.startswith("["):
        try:
            names = json.loads(value)
        except ValueError:
            return []
        return [n for n in names if isinstance(n, str) and n]
    return [value]


def encode_chat_image_names(names: list[str]) -> Optional[str]:
    """Обратное chat_image_names: пусто — NULL, одно имя — как было, голой
    строкой (старые клиенты и выгрузки видят ту же форму), больше — JSON."""
    names = [n for n in names if n]
    if not names:
        return None
    if len(names) == 1:
        return names[0]
    return json.dumps(names)


async def get_ai_conversation_history(
    telegram_id: int, limit: int = MAX_AI_CONVERSATION_TURNS
) -> list[aiosqlite.Row]:
    """Последние ходы для экрана чата (GET /ai/history) — только то, что
    нужно отрисовать: вопрос, ответ, когда, вложение. Без wire_json — тащить
    в HTTP tool-calls клиенту нечего показывать, и это лишний трафик."""
    cur = await conn().execute(
        "SELECT id, question, answer, image_path, created_at FROM ai_conversation_turns "
        "WHERE telegram_id = ? AND conversation_id = ? ORDER BY id DESC LIMIT ?",
        (telegram_id, await current_ai_conversation_id(telegram_id), limit),
    )
    rows = await cur.fetchall()
    return list(reversed(rows))


async def chat_attachments_in_turns(telegram_id: int, names: list[str]) -> set[str]:
    """Какие из этих файлов вложений уже записаны в ходы человека.

    Для уборки за неудавшимся ходом (api_v1_ai): исключение после
    add_ai_conversation_turn (запись журнала, кнопки отката, ответ клиенту) —
    ход в истории уже есть, и его картинку сносить нельзя, иначе GET
    /ai/history отдаёт `image_url`, а файл под ним — 404, и в ленте реплика
    без превью."""
    wanted = {n for n in names if n}
    if not wanted:
        return set()
    cur = await conn().execute(
        "SELECT image_path FROM ai_conversation_turns WHERE telegram_id = ? AND image_path IS NOT NULL "
        "ORDER BY id DESC LIMIT ?",
        (telegram_id, MAX_AI_CONVERSATION_TURNS),
    )
    used = {name for row in await cur.fetchall() for name in chat_image_names(row[0])}
    return wanted & used


async def get_ai_conversation_turn(telegram_id: int, turn_id: int) -> Optional[aiosqlite.Row]:
    """Один ход по id — для отдачи файла вложения (GET /ai/history/{id}/image,
    api_v1_ai.py): проверка владения телом, а не только числом в URL."""
    cur = await conn().execute(
        "SELECT id, image_path FROM ai_conversation_turns WHERE id = ? AND telegram_id = ?",
        (turn_id, telegram_id),
    )
    return await cur.fetchone()


async def add_ai_conversation_turn(
    telegram_id: int,
    question: str,
    answer: str,
    wire_messages: list[dict[str, Any]],
    image_path: Optional[str | list[str]] = None,
) -> int:
    """Записать ход (вернув его id — к нему привязываются кнопки отката, см.
    ai_undo_actions.turn_id) и тут же подрезать ТЕКУЩИЙ разговор до
    MAX_AI_CONVERSATION_TURNS — подрезаем ПРИ ЗАПИСИ, а не при чтении, чтобы
    таблица не росла между вопросами одного и того же человека бесконечно.

    Подрезка именно внутри разговора, а не по всем ходам человека: иначе
    двадцать первый вопрос в новом разговоре начал бы выедать архив прошлого,
    хотя тот и существует ровно затем, чтобы его можно было перечитать.

    Файлы вложений вытесненных ходов удаляются с диска тем же вызовом —
    иначе за MAX_AI_CONVERSATION_TURNS ходов накопление файлов в
    config.AI_CHAT_MEDIA_DIR не прекращалось бы никогда, хотя строки под
    них давно вычищены."""
    import chat_attachments

    conversation_id = await current_ai_conversation_id(telegram_id)
    async with _write_lock:
        cur = await conn().execute(
            "INSERT INTO ai_conversation_turns "
            "(telegram_id, conversation_id, question, answer, wire_json, image_path, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                telegram_id, conversation_id, question, answer,
                json.dumps(wire_messages, ensure_ascii=False),
                encode_chat_image_names([image_path] if isinstance(image_path, str) else image_path or []),
                now_iso(),
            ),
        )
        turn_id = cur.lastrowid
        cur = await conn().execute(
            "SELECT image_path FROM ai_conversation_turns "
            "WHERE telegram_id = ? AND conversation_id = ? AND id NOT IN ("
            "SELECT id FROM ai_conversation_turns WHERE telegram_id = ? AND conversation_id = ? "
            "ORDER BY id DESC LIMIT ?) AND image_path IS NOT NULL",
            (telegram_id, conversation_id, telegram_id, conversation_id, MAX_AI_CONVERSATION_TURNS),
        )
        evicted = [name for row in await cur.fetchall() for name in chat_image_names(row["image_path"])]
        await conn().execute(
            "DELETE FROM ai_conversation_turns "
            "WHERE telegram_id = ? AND conversation_id = ? AND id NOT IN ("
            "SELECT id FROM ai_conversation_turns WHERE telegram_id = ? AND conversation_id = ? "
            "ORDER BY id DESC LIMIT ?)",
            (telegram_id, conversation_id, telegram_id, conversation_id, MAX_AI_CONVERSATION_TURNS),
        )
        await conn().commit()
    for name in evicted:
        chat_attachments.delete(name)
    return turn_id


async def current_ai_conversation_id(telegram_id: int) -> int:
    """Номер разговора, который идёт прямо сейчас. 1 — и для нового человека, и
    для того, кто «начать заново» ни разу не нажимал."""
    cur = await conn().execute(
        "SELECT ai_conversation_id FROM users WHERE telegram_id = ?", (telegram_id,)
    )
    row = await cur.fetchone()
    return int(row["ai_conversation_id"]) if row is not None else 1


async def start_new_ai_conversation(telegram_id: int) -> int:
    """«Начать разговор заново» — DELETE /ai/history. Возвращает номер нового
    разговора.

    Ходы прошлого разговора НЕ удаляются: с этого места они становятся архивом
    на чтение (GET /ai/conversations), который человек может перечитать, но не
    продолжить. Для самого разговора ничего не меняется: следующий вопрос
    уходит модели без истории, потому что под новым номером ходов ещё нет —
    ровно тот же результат, что раньше давало удаление.

    Заодно обнуляем wire_json уехавшего разговора: это самая тяжёлая колонка в
    таблице (весь диалог в wire-формате, с tool-calls), а нужна она ровно для
    одного — подать контекст модели на следующий ход. У архива такого хода не
    будет никогда, «только чтение» и означает, что возобновить его нельзя.
    Видимая часть (вопрос, ответ, вложение, время) остаётся нетронутой.
    """
    async with _write_lock:
        cur = await conn().execute(
            "SELECT ai_conversation_id FROM users WHERE telegram_id = ?", (telegram_id,)
        )
        row = await cur.fetchone()
        previous = int(row["ai_conversation_id"]) if row is not None else 1
        # Не previous + 1, а после самого большого номера: после
        # activate_ai_conversation текущим может быть старый разговор, и
        # previous + 1 наехал бы на номер уже лежащего в архиве.
        cur = await conn().execute(
            "SELECT MAX(conversation_id) AS top FROM ai_conversation_turns WHERE telegram_id = ?",
            (telegram_id,),
        )
        top = (await cur.fetchone())["top"] or 0
        # И после номеров разговоров «программа атлету»: такой мог остаться
        # без единого хода, и новый обычный разговор не должен унаследовать
        # его режим.
        cur = await conn().execute(
            "SELECT MAX(conversation_id) AS top FROM ai_coach_client_chats WHERE coach_id = ?",
            (telegram_id,),
        )
        top_chat = (await cur.fetchone())["top"] or 0
        new_id = max(previous, int(top), int(top_chat)) + 1
        await conn().execute(
            "UPDATE users SET ai_conversation_id = ? WHERE telegram_id = ?",
            (new_id, telegram_id),
        )
        await conn().execute(
            "UPDATE ai_conversation_turns SET wire_json = '[]' "
            "WHERE telegram_id = ? AND conversation_id = ?",
            (telegram_id, previous),
        )
        await conn().commit()
    return new_id


async def activate_ai_conversation(telegram_id: int, conversation_id: int) -> bool:
    """«Продолжить разговор» — POST /ai/conversations/{id}/activate: архивный
    разговор снова становится текущим. False, если такого разговора у человека
    нет (несуществующий и чужой неотличимы). Уже текущий — True без изменений.

    Текущий разговор уезжает в архив тем же способом, что в
    start_new_ai_conversation (номер меняется, wire_json обнуляется). Ходы
    возвращаемого разговора НЕ переписываются: его wire_json остался пустым с
    архивации, и контекст для модели собирает get_ai_conversation_wire_history
    из видимых реплик на лету. Запись в базу изменила бы префикс, который
    провайдер держит в кэше, а первый же следующий ход и так сохранит полный wire."""
    async with _write_lock:
        cur = await conn().execute(
            "SELECT 1 FROM ai_conversation_turns WHERE telegram_id = ? AND conversation_id = ? LIMIT 1",
            (telegram_id, conversation_id),
        )
        if await cur.fetchone() is None:
            return False
        cur = await conn().execute(
            "SELECT ai_conversation_id FROM users WHERE telegram_id = ?", (telegram_id,)
        )
        row = await cur.fetchone()
        if row is None:
            return False
        previous = int(row["ai_conversation_id"])
        if previous == conversation_id:
            return True
        await conn().execute(
            "UPDATE ai_conversation_turns SET wire_json = '[]' "
            "WHERE telegram_id = ? AND conversation_id = ?",
            (telegram_id, previous),
        )
        await conn().execute(
            "UPDATE users SET ai_conversation_id = ? WHERE telegram_id = ?",
            (conversation_id, telegram_id),
        )
        await conn().commit()
    return True


async def get_coach_client_chat(
    coach_id: int, conversation_id: Optional[int] = None
) -> Optional[aiosqlite.Row]:
    """Строка режима «программа атлету» у разговора тренера — по умолчанию у
    ТЕКУЩЕГО. None — разговор обычный, о самом тренере."""
    if conversation_id is None:
        conversation_id = await current_ai_conversation_id(coach_id)
    cur = await conn().execute(
        "SELECT * FROM ai_coach_client_chats WHERE coach_id = ? AND conversation_id = ?",
        (coach_id, conversation_id),
    )
    return await cur.fetchone()


async def start_coach_client_conversation(coach_id: int, client_id: int) -> int:
    """Новый разговор тренера, в котором AI-тренер собирает программу атлету
    `client_id`. Возвращает его номер.

    В отличие от start_new_ai_conversation, свой текущий разговор тренера
    НЕ архивируется по-настоящему: его wire_json остаётся целым, а номер
    запоминается в return_conversation_id — «Выйти»
    (exit_coach_client_conversation) возвращает ровно его, с тем же префиксом,
    что лежит в кэше. Разговор про атлета — отдельная история с первого
    хода, своя переписка тренера им не переписывается.

    Шёл уже разговор про другого атлета — он уезжает в архив обычным образом
    (wire обнуляется), а возвращаться «Выйти» будет всё в тот же свой."""
    async with _write_lock:
        db = conn()
        cur = await db.execute(
            "SELECT ai_conversation_id FROM users WHERE telegram_id = ?", (coach_id,)
        )
        row = await cur.fetchone()
        previous = int(row["ai_conversation_id"]) if row is not None else 1
        cur = await db.execute(
            "SELECT return_conversation_id FROM ai_coach_client_chats "
            "WHERE coach_id = ? AND conversation_id = ?",
            (coach_id, previous),
        )
        previous_chat = await cur.fetchone()
        return_id = previous
        if previous_chat is not None:
            return_id = int(previous_chat["return_conversation_id"])
            await db.execute(
                "UPDATE ai_conversation_turns SET wire_json = '[]' "
                "WHERE telegram_id = ? AND conversation_id = ?",
                (coach_id, previous),
            )
        cur = await db.execute(
            "SELECT MAX(conversation_id) AS top FROM ai_conversation_turns WHERE telegram_id = ?",
            (coach_id,),
        )
        top = (await cur.fetchone())["top"] or 0
        cur = await db.execute(
            "SELECT MAX(conversation_id) AS top FROM ai_coach_client_chats WHERE coach_id = ?",
            (coach_id,),
        )
        top_chat = (await cur.fetchone())["top"] or 0
        new_id = max(previous, int(top), int(top_chat)) + 1
        await db.execute(
            "UPDATE users SET ai_conversation_id = ? WHERE telegram_id = ?", (new_id, coach_id)
        )
        await db.execute(
            "INSERT OR REPLACE INTO ai_coach_client_chats "
            "(coach_id, conversation_id, client_id, return_conversation_id, created_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (coach_id, new_id, client_id, return_id, now_iso()),
        )
        await db.commit()
    return new_id


async def exit_coach_client_conversation(coach_id: int) -> Optional[int]:
    """«Выйти» из режима программы атлету: текущим снова становится свой
    разговор тренера (return_conversation_id), с нетронутым wire. Разговор
    про атлета уезжает в архив (wire обнуляется, строка режима остаётся —
    откроют из архива, режим вернётся). None — режима сейчас нет."""
    async with _write_lock:
        db = conn()
        cur = await db.execute(
            "SELECT ai_conversation_id FROM users WHERE telegram_id = ?", (coach_id,)
        )
        row = await cur.fetchone()
        if row is None:
            return None
        current = int(row["ai_conversation_id"])
        cur = await db.execute(
            "SELECT return_conversation_id FROM ai_coach_client_chats "
            "WHERE coach_id = ? AND conversation_id = ?",
            (coach_id, current),
        )
        chat = await cur.fetchone()
        if chat is None:
            return None
        back = int(chat["return_conversation_id"])
        await db.execute(
            "UPDATE ai_conversation_turns SET wire_json = '[]' "
            "WHERE telegram_id = ? AND conversation_id = ?",
            (coach_id, current),
        )
        await db.execute(
            "UPDATE users SET ai_conversation_id = ? WHERE telegram_id = ?", (back, coach_id)
        )
        await db.commit()
    return back


async def set_coach_client_chat_return(coach_id: int, conversation_id: int, return_id: int) -> None:
    """Разговор про атлета открыли из архива — «Выйти» должно вернуть в тот
    свой разговор, что был текущим в этот момент, а не в давний."""
    async with _write_lock:
        await conn().execute(
            "UPDATE ai_coach_client_chats SET return_conversation_id = ? "
            "WHERE coach_id = ? AND conversation_id = ?",
            (return_id, coach_id, conversation_id),
        )
        await conn().commit()


async def list_ai_conversations(
    telegram_id: int, limit: int = 30, before_id: Optional[int] = None
) -> list[aiosqlite.Row]:
    """Список разговоров от свежего к старому — для экрана «история диалогов».

    Заголовок собирать не из чего, кроме первого вопроса разговора: своего
    имени у разговора нет, а просить модель придумать его — платный вызов на
    каждый список. `before_id` — номер разговора, ДО которого продолжать
    список (пагинация «показать ещё»).
    """
    sql = (
        "SELECT conversation_id, COUNT(*) AS turns, "
        "MIN(created_at) AS started_at, MAX(created_at) AS last_at, "
        "(SELECT question FROM ai_conversation_turns inner_t "
        " WHERE inner_t.telegram_id = t.telegram_id "
        "   AND inner_t.conversation_id = t.conversation_id "
        " ORDER BY inner_t.id LIMIT 1) AS first_question "
        "FROM ai_conversation_turns t WHERE telegram_id = ?"
    )
    params: list[Any] = [telegram_id]
    if before_id is not None:
        sql += " AND conversation_id < ?"
        params.append(before_id)
    sql += " GROUP BY conversation_id ORDER BY conversation_id DESC LIMIT ?"
    params.append(limit)
    cur = await conn().execute(sql, tuple(params))
    return list(await cur.fetchall())


async def get_ai_conversation(
    telegram_id: int, conversation_id: int, limit: int = MAX_AI_CONVERSATION_TURNS
) -> list[aiosqlite.Row]:
    """Ходы одного разговора (в том числе архивного) — та же форма, что у
    get_ai_conversation_history, и тот же порядок: от старого к новому."""
    cur = await conn().execute(
        "SELECT id, question, answer, image_path, created_at FROM ai_conversation_turns "
        "WHERE telegram_id = ? AND conversation_id = ? ORDER BY id DESC LIMIT ?",
        (telegram_id, conversation_id, limit),
    )
    return list(reversed(await cur.fetchall()))


async def prune_old_ai_conversations(retention_days: int) -> int:
    """Снести архивные разговоры старше retention_days (см.
    config.AI_CONVERSATION_RETENTION_DAYS) вместе с их вложениями.

    Текущий разговор не трогаем никогда, даже если последний вопрос в нём был
    год назад: он открыт на экране, и вычищать из-под человека то, что он
    видит, — не ретеншн, а потеря данных.
    """
    import chat_attachments

    cutoff = (dt.date.today() - dt.timedelta(days=retention_days)).isoformat()
    async with _write_lock:
        cur = await conn().execute(
            "SELECT t.id, t.image_path FROM ai_conversation_turns t "
            "JOIN users u ON u.telegram_id = t.telegram_id "
            "WHERE date(t.created_at) < ? AND t.conversation_id <> u.ai_conversation_id "
            # Свой разговор тренера, пока он собирает программу атлету, — не
            # архив: «Выйти» вернёт его на экран (ai_coach_client_chats).
            "AND NOT EXISTS (SELECT 1 FROM ai_coach_client_chats c "
            "WHERE c.coach_id = t.telegram_id AND c.conversation_id = u.ai_conversation_id "
            "AND c.return_conversation_id = t.conversation_id)",
            (cutoff,),
        )
        rows = list(await cur.fetchall())
        # Режим «программа атлету» у разговоров, от которых не осталось ни
        # хода, — помнить незачем (текущий не трогаем: он может быть ещё пуст).
        await conn().execute(
            "DELETE FROM ai_coach_client_chats WHERE NOT EXISTS ("
            "SELECT 1 FROM ai_conversation_turns t WHERE t.telegram_id = ai_coach_client_chats.coach_id "
            "AND t.conversation_id = ai_coach_client_chats.conversation_id) "
            "AND NOT EXISTS (SELECT 1 FROM users u WHERE u.telegram_id = ai_coach_client_chats.coach_id "
            "AND u.ai_conversation_id = ai_coach_client_chats.conversation_id)"
        )
        if not rows:
            await conn().commit()
            return 0
        ids = [row["id"] for row in rows]
        attachments = [name for row in rows for name in chat_image_names(row["image_path"])]
        await conn().execute(
            f"DELETE FROM ai_conversation_turns WHERE id IN ({','.join('?' * len(ids))})",
            tuple(ids),
        )
        await conn().commit()
    for name in attachments:
        chat_attachments.delete(name)
    return len(ids)


# ---------- AI trainer: журнал ходов для проверки качества (/aichats) ----------
#
# См. ai_turn_log в SCHEMA и ai_chat_log.py. Пишется ПОСЛЕ состоявшегося хода и
# только для чтения глазами — ни бот, ни приложение отсюда разговор не строят.


async def add_ai_turn_log(
    telegram_id: int,
    source: str,
    question: str,
    answer: str,
    *,
    model: Optional[str] = None,
    tools: Optional[list[str]] = None,
    cost_usd: Optional[float] = None,
) -> int:
    async with _write_lock:
        cur = await conn().execute(
            "INSERT INTO ai_turn_log "
            "(telegram_id, source, question, answer, model, tools, cost_usd, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                telegram_id, source, question, answer, model,
                json.dumps(list(tools or []), ensure_ascii=False), cost_usd, now_iso(),
            ),
        )
        await conn().commit()
    return int(cur.lastrowid)


async def ai_turn_costs_since(telegram_id: int, since_iso: str) -> dict[str, Any]:
    """Модели, серверные инструменты и цена платных вызовов человека с момента
    since_iso — то, что потратил один ход (cost_events пишет каждый вызов, см.
    log_cost_event). Цена — той же формулой, что у лога и дневного отчёта.
    models — по убыванию числа вызовов: первой идёт модель главного цикла."""
    cur = await conn().execute(
        "SELECT event_type, model, prompt_tokens, completion_tokens, cached_tokens, "
        "reasoning_tokens FROM cost_events WHERE user_id = ? AND created_at >= ? ORDER BY id",
        (telegram_id, since_iso),
    )
    counts: dict[str, int] = {}
    server_tools: list[str] = []
    total = 0.0
    for row in await cur.fetchall():
        kind = row["event_type"]
        model = row["model"] or ""
        if kind == "server_tool":
            total += config.server_tool_price_usd(model)
            if model and model not in server_tools:
                server_tools.append(model)
        elif kind == "transcription":
            total += config.transcription_price_usd(row["prompt_tokens"])
        else:
            total += config.call_price_usd(
                model, row["prompt_tokens"], row["completion_tokens"],
                row["cached_tokens"], row["reasoning_tokens"],
            )
            if model:
                counts[model] = counts.get(model, 0) + 1
    models = sorted(counts, key=lambda name: -counts[name])
    return {"models": models, "server_tools": server_tools, "cost_usd": total}


async def count_ai_turn_log_users() -> int:
    cur = await conn().execute("SELECT COUNT(DISTINCT telegram_id) AS n FROM ai_turn_log")
    return int((await cur.fetchone())["n"])


async def list_ai_turn_log_users(
    since_iso: str, limit: int = 10, offset: int = 0
) -> list[aiosqlite.Row]:
    """Кто говорил с тренером — для /aichats: свежие сверху. turns_recent —
    ходы с since_iso (неделя на экране), sources — через запятую, model —
    модель последнего хода."""
    cur = await conn().execute(
        "SELECT l.telegram_id, u.username, "
        "(SELECT i.email FROM auth_identities i WHERE i.user_id = l.telegram_id "
        "AND i.email IS NOT NULL ORDER BY i.created_at LIMIT 1) AS email, "
        "SUM(CASE WHEN l.created_at >= ? THEN 1 ELSE 0 END) AS turns_recent, "
        "COUNT(*) AS turns_total, MAX(l.created_at) AS last_at, "
        "GROUP_CONCAT(DISTINCT l.source) AS sources, "
        "(SELECT m.model FROM ai_turn_log m WHERE m.telegram_id = l.telegram_id "
        "ORDER BY m.id DESC LIMIT 1) AS model "
        "FROM ai_turn_log l LEFT JOIN users u ON u.telegram_id = l.telegram_id "
        "GROUP BY l.telegram_id ORDER BY last_at DESC, l.telegram_id "
        "LIMIT ? OFFSET ?",
        (since_iso, limit, offset),
    )
    return list(await cur.fetchall())


async def count_ai_turn_log(telegram_id: int) -> int:
    cur = await conn().execute(
        "SELECT COUNT(*) AS n FROM ai_turn_log WHERE telegram_id = ?", (telegram_id,)
    )
    return int((await cur.fetchone())["n"])


async def get_ai_turn_log(telegram_id: int, limit: int = 5, offset: int = 0) -> list[aiosqlite.Row]:
    """Ходы человека, новые первыми (offset 0 — самые свежие)."""
    cur = await conn().execute(
        "SELECT id, source, question, answer, model, tools, cost_usd, created_at "
        "FROM ai_turn_log WHERE telegram_id = ? ORDER BY id DESC LIMIT ? OFFSET ?",
        (telegram_id, limit, offset),
    )
    return list(await cur.fetchall())


async def iter_ai_turn_log(since: str, limit: int, chunk: int = 2000):
    """Все ходы тренера с `since` по порядку — для выгрузки /aichats_csv
    (разбор качества ответов целиком, а не по одному атлету). Кусками, а не
    fetchall. Строки — (created_at, telegram_id, lang, source, model, tools,
    cost_usd, question, answer)."""
    cur = await conn().execute(
        "SELECT l.created_at, l.telegram_id, u.lang, l.source, l.model, l.tools, "
        "l.cost_usd, l.question, l.answer FROM ai_turn_log l "
        "LEFT JOIN users u ON u.telegram_id = l.telegram_id "
        "WHERE l.created_at >= ? ORDER BY l.id LIMIT ?",
        (since, limit),
    )
    while True:
        rows = await cur.fetchmany(chunk)
        if not rows:
            break
        for row in rows:
            yield tuple(row)


async def count_ai_turn_log_since(since: str) -> int:
    cur = await conn().execute("SELECT COUNT(*) FROM ai_turn_log WHERE created_at >= ?", (since,))
    return (await cur.fetchone())[0]


async def prune_old_ai_turn_log(retention_days: int) -> int:
    """Снести ходы журнала старше retention_days (config.AI_CONVERSATION_RETENTION_DAYS —
    тот же срок, что у архива разговоров приложения)."""
    cutoff = (dt.date.today() - dt.timedelta(days=retention_days)).isoformat()
    async with _write_lock:
        cur = await conn().execute("DELETE FROM ai_turn_log WHERE created_at < ?", (cutoff,))
        await conn().commit()
    return cur.rowcount or 0


# ---------- AI trainer: HTTP-аналог ai_program_draft/ai_setup из FSM ----------
#
# Бот держит черновик программы и активный опросник в aiogram FSM — состоянии,
# привязанном к чату. У /ai/ask такого чата нет, поэтому то же самое (ровно
# один черновик/опросник на пользователя, новый затирает старый) лежит здесь.

async def set_ai_program_draft(telegram_id: int, draft_id: str, draft: dict[str, Any]) -> None:
    async with _write_lock:
        await conn().execute(
            "INSERT INTO ai_program_drafts (telegram_id, draft_id, draft_json, created_at) "
            "VALUES (?, ?, ?, ?) ON CONFLICT(telegram_id) DO UPDATE SET "
            "draft_id = excluded.draft_id, draft_json = excluded.draft_json, created_at = excluded.created_at",
            (telegram_id, draft_id, json.dumps(draft, ensure_ascii=False), now_iso()),
        )
        await conn().commit()


async def get_ai_program_draft(telegram_id: int) -> Optional[dict[str, Any]]:
    """Черновик как есть в FSM бота: `{"id": ..., "name": ..., "days": [...], ...}`."""
    cur = await conn().execute(
        "SELECT draft_id, draft_json FROM ai_program_drafts WHERE telegram_id = ?",
        (telegram_id,),
    )
    row = await cur.fetchone()
    if row is None:
        return None
    try:
        draft = json.loads(row["draft_json"])
    except (TypeError, ValueError):
        logger.exception("corrupt ai_program_drafts.draft_json for user %s", telegram_id)
        return None
    draft["id"] = row["draft_id"]
    return draft


async def clear_ai_program_draft(telegram_id: int) -> None:
    async with _write_lock:
        await conn().execute("DELETE FROM ai_program_drafts WHERE telegram_id = ?", (telegram_id,))
        await conn().commit()


async def set_ai_setup_state(telegram_id: int, state: dict[str, Any]) -> None:
    async with _write_lock:
        await conn().execute(
            "INSERT INTO ai_setup_states (telegram_id, state_json, created_at) VALUES (?, ?, ?) "
            "ON CONFLICT(telegram_id) DO UPDATE SET state_json = excluded.state_json, created_at = excluded.created_at",
            (telegram_id, json.dumps(state, ensure_ascii=False), now_iso()),
        )
        await conn().commit()


async def get_ai_setup_state(telegram_id: int) -> Optional[dict[str, Any]]:
    cur = await conn().execute(
        "SELECT state_json FROM ai_setup_states WHERE telegram_id = ?", (telegram_id,)
    )
    row = await cur.fetchone()
    if row is None:
        return None
    try:
        return json.loads(row["state_json"])
    except (TypeError, ValueError):
        logger.exception("corrupt ai_setup_states.state_json for user %s", telegram_id)
        return None


async def clear_ai_setup_state(telegram_id: int) -> None:
    async with _write_lock:
        await conn().execute("DELETE FROM ai_setup_states WHERE telegram_id = ?", (telegram_id,))
        await conn().commit()


# Сколько откатов держим живыми одновременно на человека. Та же мысль и то же
# число, что у _UNDO_SLOTS в handlers/ai_trainer.py: кнопки под старыми
# ответами остаются тапабельными сколько угодно долго, но хранить описания
# вечно незачем.
MAX_AI_UNDO_ACTIONS = 8


async def add_ai_undo_actions(
    telegram_id: int, turn_id: Optional[int], items: list[tuple[str, dict[str, Any]]]
) -> list[dict[str, str]]:
    """Положить описания откатов этого хода и вернуть то, что уедет клиенту:
    `[{"key": ..., "label": ...}]`.

    Ключ случайный, а не порядковый: в отличие от FSM бота (где он «u7» из-за
    стрингификации ключей словаря в JSON, см. `_register_actions`), здесь он
    живёт в собственной колонке, и единственное требование к нему — не
    угадываться и не повторяться. Владельца всё равно проверяет
    take_ai_undo_action по telegram_id, так что ключ — не секрет, а имя.
    """
    if not items:
        return []
    created = now_iso()
    out: list[dict[str, str]] = []
    async with _write_lock:
        for label, payload in items:
            key = secrets.token_hex(4)
            await conn().execute(
                "INSERT INTO ai_undo_actions "
                "(telegram_id, turn_id, key, label, payload_json, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (telegram_id, turn_id, key, label, json.dumps(payload, ensure_ascii=False), created),
            )
            out.append({"key": key, "label": label, "kind": _ai_undo_kind(payload)})
        # Подрезаем при записи, как и ходы разговора (add_ai_conversation_turn):
        # иначе таблица растёт на каждый пишущий вызов тренера и не убывает
        # никогда, хотя старые кнопки давно уехали за край экрана.
        await conn().execute(
            "DELETE FROM ai_undo_actions WHERE telegram_id = ? AND id NOT IN ("
            "SELECT id FROM ai_undo_actions WHERE telegram_id = ? ORDER BY id DESC LIMIT ?)",
            (telegram_id, telegram_id, MAX_AI_UNDO_ACTIONS),
        )
        await conn().commit()
    return out


async def get_ai_undo_actions(telegram_id: int, turn_id: int) -> list[dict[str, str]]:
    """Живые кнопки отката под одним ходом — для GET /ai/pending."""
    cur = await conn().execute(
        "SELECT key, label, payload_json FROM ai_undo_actions WHERE telegram_id = ? AND turn_id = ? ORDER BY id",
        (telegram_id, turn_id),
    )
    return [
        {"key": row["key"], "label": row["label"], "kind": _ai_undo_kind(json.loads(row["payload_json"]))}
        for row in await cur.fetchall()
    ]


def _ai_undo_kind(payload: dict[str, Any]) -> str:
    """Что именно откатывает кнопка (`bodyweight`, `exercise_new`, …, `batch`) — отдаётся
    клиенту рядом с подписью. Подпись у всех одна («↩️ Отменить»), а
    приложению надо знать, запись ли это веса: бот под ней ставит ещё и
    «⚖️ Дневник веса» (ai_trainer._execute_tool), и без типа повторить это
    нечем. Сам payload наружу не уходит — в нём id строк.

    Сложенный откат (`batch`, см. api_v1_ai._store_undo_actions) из
    однотипных записей — «запиши три взвешивания» — отдаёт тип этих записей,
    а не `batch`: для клиента это всё ещё записи веса."""
    kind = str(payload.get("kind") or "")
    if kind == "batch":
        kinds = {_ai_undo_kind(item) for item in payload.get("items") or []}
        if len(kinds) == 1:
            return kinds.pop()
    return kind


async def take_ai_undo_action(telegram_id: int, key: str) -> Optional[dict[str, Any]]:
    """Забрать описание отката НАВСЕГДА и вернуть его — или None, если ключа
    уже нет.

    Забираем до применения и одной транзакцией под общим `_write_lock`, тем же
    приёмом, что и бот (см. ai_undo в handlers/ai_trainer.py): второй тап по
    той же кнопке (или два клиента разом) не должен откатить дважды и снести
    заодно запись, которую человек успел сделать после.
    """
    async with _write_lock:
        cur = await conn().execute(
            "SELECT payload_json FROM ai_undo_actions WHERE telegram_id = ? AND key = ?",
            (telegram_id, key),
        )
        row = await cur.fetchone()
        if row is None:
            return None
        await conn().execute(
            "DELETE FROM ai_undo_actions WHERE telegram_id = ? AND key = ?", (telegram_id, key)
        )
        await conn().commit()
    try:
        return json.loads(row["payload_json"])
    except (TypeError, ValueError):
        logger.exception("corrupt ai_undo_actions.payload_json for user %s", telegram_id)
        return None


async def clear_ai_undo_actions(telegram_id: int) -> None:
    async with _write_lock:
        await conn().execute("DELETE FROM ai_undo_actions WHERE telegram_id = ?", (telegram_id,))
        await conn().commit()


# ---------- bodyweight log ----------

async def add_bodyweight_log(telegram_id: int, weight: float, logged_at: Optional[str] = None) -> int:
    """Записать взвешивание — единственная точка записи «Дневника веса».

    Той же транзакцией пересчитывается нагрузка подходов своим весом, которой
    без веса тела взяться было неоткуда (load_weight IS NULL — вся история), и
    всех подходов своим весом идущей тренировки: ответ на вопрос «сколько
    весишь» (bodyweight_prompt_for) меняет её тоннаж сразу, а не со следующего
    подхода."""
    async with _write_lock:
        cur = await conn().execute(
            "INSERT INTO bodyweight_logs (telegram_id, weight, logged_at) VALUES (?, ?, ?)",
            (telegram_id, weight, logged_at or now_iso()),
        )
        log_id = cur.lastrowid
        await _fill_null_bodyweight_loads(telegram_id)
        await _reload_active_bodyweight_sets(telegram_id)
        await conn().commit()
        return log_id


async def _reload_active_bodyweight_sets(user_id: int) -> None:
    """Нагрузка подходов своим весом в идущей тренировке — по последнему
    взвешиванию. Без commit: зовётся внутри add_bodyweight_log."""
    bodyweight = await bodyweight_at(user_id)
    if not bodyweight:
        return
    cur = await conn().execute(
        "SELECT s.id, s.weight, e.bodyweight_load, e.bodyweight_factor "
        "FROM sets s JOIN workout_blocks b ON b.id = s.block_id "
        "JOIN workouts w ON w.id = b.workout_id JOIN exercises e ON e.id = s.exercise_id "
        "WHERE w.user_id = ? AND w.status = 'active' AND e.bodyweight_load != 'none'",
        (user_id,),
    )
    for row in await cur.fetchall():
        await conn().execute(
            "UPDATE sets SET load_weight = ? WHERE id = ?",
            (
                effective_load(
                    row["weight"], bodyweight, row["bodyweight_load"], row["bodyweight_factor"]
                ),
                row["id"],
            ),
        )


async def set_exercise_rest_seconds(exercise_id: int, seconds: Optional[int]) -> None:
    """Своя цель отдыха у упражнения (секунды) или None — снова общая/авто
    (rest_defaults.effective_rest_seconds). Границы проверяет вызывающий."""
    async with _write_lock:
        await conn().execute("UPDATE exercises SET rest_seconds = ? WHERE id = ?", (seconds, exercise_id))
        await conn().commit()


async def is_catalog_exercise(exercise) -> bool:
    """Упражнение — копия шаблона каталога (идентичность original_name совпадает
    с именем шаблона): режим «своим весом» у него задан каталогом
    (BODYWEIGHT_TEMPLATES) и руками не меняется."""
    cur = await conn().execute(
        "SELECT 1 FROM exercises WHERE is_template = 1 AND user_id IS NULL AND name = ? LIMIT 1",
        (exercise["original_name"],),
    )
    return await cur.fetchone() is not None


async def set_exercise_bodyweight(exercise_id: int, bodyweight: bool) -> None:
    """Галка «Своим весом» у своего упражнения: 'full' с долей 1.0 или обычное
    железо ('none'). Нагрузка его подходов пересчитывается той же транзакцией:
    стало своим весом — по весу тела на дату подхода (как
    `_backfill_bodyweight_load`; в идущей тренировке — по последнему), стало
    железом — снимок снимается (NULL = записанный вес, LOAD_WEIGHT_SQL)."""
    ex = await get_exercise(exercise_id)
    if ex is None:
        return
    load = "full" if bodyweight else "none"
    async with _write_lock:
        await conn().execute(
            "UPDATE exercises SET bodyweight_load = ?, bodyweight_factor = 1.0 WHERE id = ?",
            (load, exercise_id),
        )
        await conn().execute("UPDATE sets SET load_weight = NULL WHERE exercise_id = ?", (exercise_id,))
        if bodyweight and ex["user_id"] is not None:
            await _fill_null_bodyweight_loads(ex["user_id"])
            await _reload_active_bodyweight_sets(ex["user_id"])
        await conn().commit()


BODYWEIGHT_PROMPT_SHOWN = "shown"
BODYWEIGHT_PROMPT_LATER = "later"


async def bodyweight_prompt_for(user_id: int, workout_id: int) -> Optional[dict]:
    """Спросить ли вес тела в этой тренировке — и что именно.

    Вес тела — половина нагрузки подходов своим весом (effective_load): без
    него подтягивания считаются нулём, по устаревшему — врут на разницу. Вопрос
    задаётся в идущей тренировке, где уже есть подход своим весом, и не после
    «Позже» в ней же:
    - `{"kind": "missing"}` — взвешиваний нет вовсе;
    - `{"kind": "stale", "weight", "unit", "logged_at"}` — последнее старше
      config.BODYWEIGHT_STALE_DAYS (дата — день YYYY-MM-DD);
    - None — спрашивать нечего.
    Ответ — обычная запись веса (add_bodyweight_log; «так и есть» — тем же
    весом сегодня), после неё вопрос гаснет сам: свежая запись есть.
    """
    cur = await conn().execute(
        "SELECT status, bodyweight_prompt FROM workouts WHERE id = ? AND user_id = ?",
        (workout_id, user_id),
    )
    workout = await cur.fetchone()
    if workout is None or workout["status"] != "active":
        return None
    if workout["bodyweight_prompt"] == BODYWEIGHT_PROMPT_LATER:
        return None
    cur = await conn().execute(
        "SELECT 1 FROM sets s JOIN workout_blocks b ON b.id = s.block_id "
        "JOIN exercises e ON e.id = s.exercise_id "
        "WHERE b.workout_id = ? AND e.bodyweight_load != 'none' LIMIT 1",
        (workout_id,),
    )
    if await cur.fetchone() is None:
        return None
    latest = await get_latest_bodyweight(user_id)
    if latest is None:
        return {"kind": "missing"}
    try:
        logged = dt.datetime.fromisoformat(latest["logged_at"])
    except (TypeError, ValueError):
        return None
    if logged.tzinfo is not None:
        logged = logged.astimezone(dt.timezone.utc).replace(tzinfo=None)
    age = _utc_now().replace(tzinfo=None) - logged
    if age < dt.timedelta(days=config.BODYWEIGHT_STALE_DAYS):
        return None
    user = await get_user(user_id)
    return {
        "kind": "stale",
        "weight": float(latest["weight"]),
        "unit": (user["unit"] if user else None) or "kg",
        "logged_at": latest["logged_at"][:10],
    }


async def set_bodyweight_prompt_state(workout_id: int, state: str) -> None:
    """'shown' — бот задал вопрос (второй раз в этой тренировке не задаст),
    'later' — «Позже»: в этой тренировке не спрашивать ни боту, ни /v1."""
    async with _write_lock:
        await conn().execute(
            "UPDATE workouts SET bodyweight_prompt = ? WHERE id = ?", (state, workout_id)
        )
        await conn().commit()


async def list_bodyweight_logs(telegram_id: int, limit: Optional[int] = None) -> list[aiosqlite.Row]:
    """Bodyweight entries oldest-first (for charting). With `limit`, the most recent N, still oldest-first."""
    if limit is None:
        cur = await conn().execute(
            "SELECT * FROM bodyweight_logs WHERE telegram_id = ? ORDER BY logged_at, id",
            (telegram_id,),
        )
        return await cur.fetchall()
    cur = await conn().execute(
        "SELECT * FROM bodyweight_logs WHERE telegram_id = ? ORDER BY logged_at DESC, id DESC LIMIT ?",
        (telegram_id, limit),
    )
    return list(reversed(await cur.fetchall()))


async def get_bodyweight_log(log_id: int) -> Optional[aiosqlite.Row]:
    cur = await conn().execute("SELECT * FROM bodyweight_logs WHERE id = ?", (log_id,))
    return await cur.fetchone()


async def list_bodyweight_logs_page(
    telegram_id: int, limit: int, offset: int = 0
) -> list[aiosqlite.Row]:
    """A page of bodyweight entries, newest-first, for the "✏️ Записи" screen
    where any entry (not just the last one) can be deleted — see
    handlers/bodyweight.py:bw_list. Unlike list_bodyweight_logs (oldest-first,
    for charting), the newest-first order here matches how the screen numbers
    its delete buttons page by page."""
    cur = await conn().execute(
        "SELECT * FROM bodyweight_logs WHERE telegram_id = ? "
        "ORDER BY logged_at DESC, id DESC LIMIT ? OFFSET ?",
        (telegram_id, limit, offset),
    )
    return await cur.fetchall()


async def get_latest_bodyweight(telegram_id: int) -> Optional[aiosqlite.Row]:
    cur = await conn().execute(
        "SELECT * FROM bodyweight_logs WHERE telegram_id = ? ORDER BY logged_at DESC, id DESC LIMIT 1",
        (telegram_id,),
    )
    return await cur.fetchone()


async def update_bodyweight_log(log_id: int, telegram_id: int, weight: float) -> bool:
    """Переписать вес у уже существующей записи — экран «✏️ Записи»
    (handlers/bodyweight.py:bw_edit_weight_entered). Дата и время взвешивания
    не трогаются: правят опечатку в весе, а не переносят запись на другой день.
    """
    async with _write_lock:
        cur = await conn().execute(
            "UPDATE bodyweight_logs SET weight = ? WHERE id = ? AND telegram_id = ?",
            (weight, log_id, telegram_id),
        )
        await conn().commit()
        return cur.rowcount > 0


async def delete_bodyweight_log(log_id: int, telegram_id: int) -> bool:
    """Убрать одну конкретную запись веса — по id, а не только последнюю.

    Экран 🏋️ Вес (handlers/bodyweight.py:bw_delete_record) и AI-тренер (откат
    записи, сделанной им самим) оба удаляют так: между записью и удалением
    человек мог взвеситься ещё раз руками, и снос последней утащил бы не то.
    Отсюда id — и проверка владельца при нём: id приезжает из callback_data,
    то есть от клиента.
    """
    async with _write_lock:
        cur = await conn().execute(
            "DELETE FROM bodyweight_logs WHERE id = ? AND telegram_id = ?",
            (log_id, telegram_id),
        )
        await conn().commit()
        return cur.rowcount > 0


async def delete_exercise_if_unused(exercise_id: int, user_id: int) -> bool:
    """Снести упражнение целиком — только если по нему ещё ничего не записано.

    Откат «создай упражнение»: раз его завели секунду назад, сносим по-честному,
    а не архивируем — архив копил бы мусор, которого пользователь не заводил.
    Но если между созданием и откатом по нему уже успели сделать подход или
    поставить его в программу, удаление утащило бы за собой чужие данные:
    тогда отказываемся, и вызывающая сторона говорит об этом вслух.
    """
    exercise = await get_exercise(exercise_id)
    if exercise is None or exercise["user_id"] != user_id or exercise["is_template"]:
        return False
    # Любая ссылка без каскада держит строку внешним ключом — в том числе
    # подход или открытый блок ИДУЩЕЙ тренировки (list_sets_for_exercise видит
    # только законченные): без неё DELETE валился IntegrityError вместо отказа,
    # а снятие импорта отвечало 500, успев снести часть пачки.
    cur = await conn().execute(
        "SELECT 1 FROM sets WHERE exercise_id = ? UNION ALL "
        "SELECT 1 FROM block_exercises WHERE exercise_id = ? UNION ALL "
        "SELECT 1 FROM exercise_notes WHERE exercise_id = ? UNION ALL "
        "SELECT 1 FROM routine_exercises WHERE exercise_id = ? LIMIT 1",
        (exercise_id,) * 4,
    )
    if await cur.fetchone():
        return False
    async with _write_lock:
        db = conn()
        await db.execute("DELETE FROM exercises WHERE id = ?", (exercise_id,))
        await db.commit()
    # Строки больше нет — значит, и её фото на диске больше некому показать.
    exercise_photos.delete(exercise_photos.stored_name(exercise))
    return True


# Смена единиц измерения приезжает с двух самостоятельных поверхностей —
# из бота (handlers/settings.py) и из iOS-приложения (api_v1_account.py), у
# каждой свой обработчик, но конвертируют они одну и ту же историю одного и
# того же аккаунта. У каждой поверхности был СВОЙ набор `_converting` в
# памяти процесса — он гасит двойной тап внутри своей же поверхности, но не
# видит вторую: атлет, переключивший единицы в боте и почти одновременно в
# приложении (то же нажатие продублировалось оффлайн-очередью, или просто
# оба экрана были открыты), запускал rescale дважды — каждый читал старую
# единицу до того, как другой успевал записать новую, и вес удваивался по
# коэффициенту. Общий набор здесь — один на процесс и на оба входа.
_unit_converting: set[int] = set()


def try_claim_unit_conversion(telegram_id: int) -> bool:
    """Atomically check-and-reserve `_unit_converting` for this user — no
    `await` between the membership check and the `.add()`."""
    if telegram_id in _unit_converting:
        return False
    _unit_converting.add(telegram_id)
    return True


def release_unit_conversion(telegram_id: int) -> None:
    _unit_converting.discard(telegram_id)


async def scale_bodyweight_logs(telegram_id: int, factor: float) -> None:
    """Multiply every stored bodyweight by `factor` — used when a user switches units."""
    async with _write_lock:
        await conn().execute(
            f"UPDATE bodyweight_logs SET weight = {_convert_weight_sql('weight')} "
            "WHERE telegram_id = ?",
            (factor, factor, factor, factor, telegram_id),
        )
        await conn().commit()



_WEIGHT_GRID = 0.05
_WEIGHT_SNAP_TOLERANCE = 1e-6
_WEIGHT_DECIMALS = 8


def convert_weight(value: float, factor: float) -> float:
    """Вес при смене кг↔lb без дрейфа: хранится с 8 знаками, а не с 1.

    ROUND(…, 1) на каждом переключении съедал по ~0.05 (135 lb → кг → lb =
    134.9, 1.25 кг → 1.30) и накапливался. Показ и так округляет сам. Чтобы
    круг возвращал ровно исходное, результат в пределах 1e-6 от сетки 0.05
    (в неё попадают все блины и шаги 0.25/0.5/1.25/2.5) берётся с сетки:
    ошибка округления промежуточной единицы (~1e-8) на обратном пути гасится.
    Допуск намеренно в сотни раз меньше шага сетки — настоящий вес рядом с
    сеткой не «прилипает».
    """
    raw = value * factor
    snapped = round(round(raw / _WEIGHT_GRID) * _WEIGHT_GRID, 2)
    if abs(raw - snapped) < _WEIGHT_SNAP_TOLERANCE:
        return snapped
    return round(raw, _WEIGHT_DECIMALS)


def _convert_weight_sql(column: str) -> str:
    """SQL-зеркало convert_weight (параметр — factor, подставляется 4 раза)."""
    snapped = f"ROUND(ROUND({column} * ? / {_WEIGHT_GRID}, 0) * {_WEIGHT_GRID}, 2)"
    return (
        f"CASE WHEN ABS({column} * ? - {snapped}) < {_WEIGHT_SNAP_TOLERANCE} "
        f"THEN {snapped} ELSE ROUND({column} * ?, {_WEIGHT_DECIMALS}) END"
    )


async def scale_user_set_weights(telegram_id: int, factor: float) -> None:
    """Convert every logged set weight for a user by `factor` (bodyweight 0-sets untouched)."""
    async with _write_lock:
        await conn().execute(
            f"UPDATE sets SET weight = {_convert_weight_sql('weight')} "
            "WHERE weight != 0 AND block_id IN ("
            "  SELECT b.id FROM workout_blocks b JOIN workouts w ON w.id = b.workout_id "
            "  WHERE w.user_id = ?)",
            (factor, factor, factor, factor, telegram_id),
        )
        # Снимок собственного веса живёт в тех же единицах, что и вес подхода,
        # поэтому конвертируется вместе с ним — иначе после смены кг↔lb
        # подтягивания разом «потяжелели» бы вдвое.
        await conn().execute(
            f"UPDATE sets SET load_weight = {_convert_weight_sql('load_weight')} "
            "WHERE load_weight IS NOT NULL AND block_id IN ("
            "  SELECT b.id FROM workout_blocks b JOIN workouts w ON w.id = b.workout_id "
            "  WHERE w.user_id = ?)",
            (factor, factor, factor, factor, telegram_id),
        )
        await conn().commit()


async def scale_progression_steps(user_id: int, factor: float) -> None:
    """Пересчитать `step` в правилах прогрессии программ при смене кг↔lb.

    step хранится внутри JSON `routine_exercises.progression` в единицах
    пользователя. scale_user_set_weights конвертирует историю подходов, а без
    этого прохода сохранённое «+2.5 кг» после перехода на фунты молча
    превращалось бы в «+2.5 lb» — на порядок меньший шаг.
    """
    cur = await conn().execute(
        "SELECT re.id, re.progression FROM routine_exercises re "
        "JOIN routines r ON r.id = re.routine_id "
        "WHERE r.user_id = ? AND re.progression IS NOT NULL",
        (user_id,),
    )
    rows = await cur.fetchall()
    updates: list[tuple[str, int]] = []
    for row in rows:
        try:
            rule = json.loads(row["progression"])
        except (TypeError, ValueError):
            # Правило пишет модель — мусор в нём не должен ронять смену единиц;
            # подсказка веса такой JSON и так игнорирует (progression_rule_for_workout).
            continue
        step = rule.get("step") if isinstance(rule, dict) else None
        if not isinstance(step, (int, float)) or isinstance(step, bool):
            continue
        if rule.get("step_unit") == "sec":
            continue  # шаг в секундах (планка) от кг/lb не зависит
        rule["step"] = convert_weight(step, factor)
        updates.append((json.dumps(rule, ensure_ascii=False), row["id"]))
    if not updates:
        return
    async with _write_lock:
        await conn().executemany(
            "UPDATE routine_exercises SET progression = ? WHERE id = ?", updates
        )
        await conn().commit()


def scale_draft_progression_steps(draft: Any, factor: float) -> bool:
    """Пересчитать `step` прогрессии внутри черновика программы от тренера.

    Черновик (`ai_program_drafts.draft_json` для /v1, `ai_program_draft` в FSM
    бота) — это ещё не routine_exercises, поэтому scale_progression_steps его
    не видит: «+2.5 кг» в неподобранной карточке с «Забрать» после перехода на
    фунты сохранялось бы как «+2.5 lb». Правило лежит у каждого пункта дня —
    `days[].items[].progression.step`, и у снимка заменяемой программы
    (`replaces.days[].items[]`) — тот уже в единицах пользователя, как и
    сохранённые routine_exercises, которые конвертируются тем же проходом.

    Меняет `draft` на месте, возвращает True, если что-то поменялось.
    """
    changed = False

    def _scale_days(days: Any) -> None:
        nonlocal changed
        if not isinstance(days, list):
            return
        for day in days:
            items = day.get("items") if isinstance(day, dict) else None
            if not isinstance(items, list):
                continue
            for item in items:
                rule = item.get("progression") if isinstance(item, dict) else None
                step = rule.get("step") if isinstance(rule, dict) else None
                if not isinstance(step, (int, float)) or isinstance(step, bool):
                    continue
                if rule.get("step_unit") == "sec":
                    continue  # шаг в секундах (планка) от кг/lb не зависит
                rule["step"] = convert_weight(step, factor)
                changed = True

    if isinstance(draft, dict):
        _scale_days(draft.get("days"))
        replaces = draft.get("replaces")
        if isinstance(replaces, dict):
            _scale_days(replaces.get("days"))
    return changed


async def scale_ai_program_draft_steps(telegram_id: int, factor: float) -> None:
    """То же, что scale_progression_steps, но для неподобранного черновика
    программы из /ai/ask (таблица ai_program_drafts). id и created_at не
    трогаем: карточка в чате приложения ссылается на черновик по id, и после
    смены единиц «Забрать» под ней должно продолжать работать.

    Чтение и запись — под одним `_write_lock`, а UPDATE ещё и по draft_id:
    между чтением снаружи замка и слепым UPDATE по telegram_id успевал лечь
    НОВЫЙ черновик (следующий ответ тренера), и его молча затирал пересчитанный
    старый."""
    async with _write_lock:
        cur = await conn().execute(
            "SELECT draft_id, draft_json FROM ai_program_drafts WHERE telegram_id = ?",
            (telegram_id,),
        )
        row = await cur.fetchone()
        if row is None:
            return
        try:
            draft = json.loads(row["draft_json"])
        except (TypeError, ValueError):
            # get_ai_program_draft такой ряд и так отдаёт как «черновика нет».
            return
        if not scale_draft_progression_steps(draft, factor):
            return
        await conn().execute(
            "UPDATE ai_program_drafts SET draft_json = ? WHERE telegram_id = ? AND draft_id = ?",
            (json.dumps(draft, ensure_ascii=False), telegram_id, row["draft_id"]),
        )
        await conn().commit()


def scale_ai_undo_weights(undo: Any, factor: float) -> bool:
    """Пересчитать вес в описании отката тренера («↩️ Отменить» под ответом).

    Откат удаления взвешивания (`bodyweight_restore`) хранит сам вес — в
    единицах, что были на момент удаления. После смены кг↔lb все взвешивания
    уже пересчитаны (scale_bodyweight_logs), а описание — нет: тап по кнопке
    вернул бы «80» в фунтах вместо 176 lb. Сложенный откат (`batch`) несёт
    такие же описания в `items`. Меняет `undo` на месте, True — если поменял.
    """
    if not isinstance(undo, dict):
        return False
    kind = undo.get("kind")
    if kind == "batch":
        changed = False
        for item in undo.get("items") or []:
            changed = scale_ai_undo_weights(item, factor) or changed
        return changed
    if kind == "bodyweight_restore":
        weight = undo.get("weight")
        if isinstance(weight, (int, float)) and not isinstance(weight, bool):
            # convert_weight — как у scale_bodyweight_logs: откат вернёт ровно
            # то число, что стоит у соседних, уже пересчитанных взвешиваний.
            undo["weight"] = convert_weight(weight, factor)
            return True
    return False


async def scale_ai_undo_actions(telegram_id: int, factor: float) -> int:
    """То же для откатов приложения (таблица ai_undo_actions) — см.
    scale_ai_undo_weights. Возвращает, сколько описаний пересчитали."""
    changed = 0
    async with _write_lock:
        cur = await conn().execute(
            "SELECT id, payload_json FROM ai_undo_actions WHERE telegram_id = ?", (telegram_id,)
        )
        for row in await cur.fetchall():
            try:
                payload = json.loads(row["payload_json"])
            except (TypeError, ValueError):
                continue
            if not scale_ai_undo_weights(payload, factor):
                continue
            await conn().execute(
                "UPDATE ai_undo_actions SET payload_json = ? WHERE id = ?",
                (json.dumps(payload, ensure_ascii=False), row["id"]),
            )
            changed += 1
        if changed:
            await conn().commit()
    return changed


PUSH_CHANNEL_TG = "tg"


async def record_push(
    telegram_id: int,
    category: str,
    text: str,
    sent_on: str,
    *,
    channel: Optional[str] = PUSH_CHANNEL_TG,
    tg_message_id: Optional[int] = None,
) -> None:
    """Log a delivered push. `sent_on` is the recipient's own calendar date
    (YYYY-MM-DD) — see has_push_today. `channel` — 'tg', если сообщение в
    Telegram реально ушло; None — отметка без телеграмной отправки (app-only
    атлет, «анонс не нужен»): дедупу она нужна, а в счёт пушей Telegram в
    сводке (product_metrics) не идёт. `tg_message_id` — id ушедшего
    сообщения: по нему кнопка под пушем считается тапом (claim_push_tap)."""
    async with _write_lock:
        await conn().execute(
            "INSERT INTO pushes (telegram_id, category, text, sent_at, sent_on, channel, tg_message_id) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (telegram_id, category, text, now_iso(), sent_on, channel, tg_message_id),
        )
        await conn().commit()


async def claim_push_tap(telegram_id: int, message_id: int) -> Optional[str]:
    """Нажатие кнопки под сообщением `message_id` в чате с ботом: если это
    пуш, который ещё не нажимали, — отметить и вернуть его категорию. Иначе
    None (не пуш, старый пуш без id сообщения или уже посчитанный тап)."""
    cur = await conn().execute(
        "SELECT id, category FROM pushes WHERE telegram_id = ? AND tg_message_id = ? "
        "AND tapped_at IS NULL",
        (telegram_id, message_id),
    )
    row = await cur.fetchone()
    if row is None:
        return None
    async with _write_lock:
        cur = await conn().execute(
            "UPDATE pushes SET tapped_at = ? WHERE id = ? AND tapped_at IS NULL",
            (now_iso(), row[0]),
        )
        await conn().commit()
    return row[1] if cur.rowcount else None


# ---------- «Уведомления» в приложении (таблица inbox, см. inbox.py) ----------


async def is_app_user(user_id: int) -> bool:
    """Было ли у человека iOS-приложение (см. _APP_USER_SQL)."""
    cur = await conn().execute(
        f"SELECT 1 FROM users u WHERE u.telegram_id = ? AND {_APP_USER_SQL}", (user_id,)
    )
    return await cur.fetchone() is not None


async def add_inbox_item(
    user_id: int, category: str, title: str, body: str, route: Optional[dict], lang: str
) -> int:
    """Положить уведомление в «Уведомления». Возвращает id строки — его
    приложение получает в пуше (`inbox_id`) и по нему отмечает прочитанным."""
    async with _write_lock:
        cur = await conn().execute(
            "INSERT INTO inbox (user_id, category, title, body, route, lang, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                user_id, category, title, body,
                json.dumps(route, ensure_ascii=False) if route else None,
                lang, now_iso(),
            ),
        )
        await conn().commit()
        return cur.lastrowid


async def list_inbox(
    user_id: int, lang: str, *, before_id: Optional[int] = None, limit: int = 30
) -> list[aiosqlite.Row]:
    """Свежие сверху; `before_id` — курсор следующей страницы. Строки другого
    языка не отдаются (см. схему inbox)."""
    params: list = [user_id, lang]
    where = "user_id = ? AND lang = ?"
    if before_id is not None:
        where += " AND id < ?"
        params.append(before_id)
    cur = await conn().execute(
        f"SELECT * FROM inbox WHERE {where} ORDER BY id DESC LIMIT ?", (*params, limit)
    )
    return await cur.fetchall()


async def count_inbox_unread(user_id: int, lang: str) -> int:
    cur = await conn().execute(
        "SELECT COUNT(*) FROM inbox WHERE user_id = ? AND lang = ? AND read_at IS NULL",
        (user_id, lang),
    )
    (count,) = await cur.fetchone()
    return count


async def get_inbox_item(user_id: int, item_id: int) -> Optional[aiosqlite.Row]:
    cur = await conn().execute(
        "SELECT * FROM inbox WHERE id = ? AND user_id = ?", (item_id, user_id)
    )
    return await cur.fetchone()


async def mark_inbox_read(
    user_id: int, *, item_id: Optional[int] = None, category: Optional[str] = None
) -> int:
    """Отметить прочитанным: одну строку (`item_id`), все строки категории
    (`category` — например, ответы поддержки, когда открыли переписку) или все
    непрочитанные человека. Чужая или уже прочитанная строка — 0, не ошибка."""
    where = "user_id = ? AND read_at IS NULL"
    params: list = [user_id]
    if item_id is not None:
        where += " AND id = ?"
        params.append(item_id)
    if category is not None:
        where += " AND category = ?"
        params.append(category)
    async with _write_lock:
        cur = await conn().execute(
            f"UPDATE inbox SET read_at = ? WHERE {where}", (now_iso(), *params)
        )
        await conn().commit()
    return cur.rowcount


async def prune_old_inbox(retention_days: int) -> int:
    """Выкинуть уведомления старше retention_days (config.INBOX_RETENTION_DAYS)."""
    cutoff = (_utc_now() - dt.timedelta(days=retention_days)).isoformat(timespec="seconds")
    async with _write_lock:
        cur = await conn().execute("DELETE FROM inbox WHERE created_at < ?", (cutoff,))
        await conn().commit()
    return cur.rowcount


async def get_announcement_text_hash(key: str) -> str | None:
    """Отпечаток текста, показанного админу на превью, или None."""
    cur = await conn().execute("SELECT text_hash FROM announcement_state WHERE key = ?", (key,))
    row = await cur.fetchone()
    return row["text_hash"] if row else None


async def get_announcement_status(key: str) -> str | None:
    """Где сейчас разовая рассылка: None (ещё не показывали админу), 'preview',
    'approved' или 'declined'. См. announcements.py."""
    cur = await conn().execute("SELECT status FROM announcement_state WHERE key = ?", (key,))
    row = await cur.fetchone()
    return row["status"] if row else None


async def set_announcement_status(key: str, status: str, text_hash: str | None = None) -> None:
    async with _write_lock:
        await conn().execute(
            "INSERT INTO announcement_state (key, status, updated_at, text_hash) VALUES (?, ?, ?, ?) "
            "ON CONFLICT(key) DO UPDATE SET status = excluded.status, "
            "updated_at = excluded.updated_at, "
            # Отпечаток обновляет только показ превью; «одобрено»/«отклонено»
            # приходят без него и затирать уже записанный не должны.
            "text_hash = COALESCE(excluded.text_hash, announcement_state.text_hash)",
            (key, status, now_iso(), text_hash),
        )
        await conn().commit()


async def has_announcement_push(telegram_id: int, category: str) -> bool:
    """Уходила ли этому человеку разовая рассылка `category`."""
    cur = await conn().execute(
        "SELECT 1 FROM pushes WHERE telegram_id = ? AND category = ? LIMIT 1",
        (telegram_id, category),
    )
    return await cur.fetchone() is not None


async def latest_push_days(telegram_id: int, categories: Iterable[str]) -> dict[str, str]:
    """{категория: последний `sent_on`} среди `categories` — пуши про фичи
    (engagement.FEATURES): по ним видно, о какой фиче уже говорили и когда
    был последний такой пуш. Строки этих категорий чистка не трогает
    (admin_tasks, keep_categories) — иначе через 90 дней та же фича пошла бы
    по второму кругу."""
    cats = tuple(categories)
    if not cats:
        return {}
    placeholders = ",".join("?" * len(cats))
    cur = await conn().execute(
        f"SELECT category, MAX(sent_on) FROM pushes WHERE telegram_id = ? AND category IN ({placeholders}) "
        "GROUP BY category",
        (telegram_id, *cats),
    )
    return {row[0]: row[1] for row in await cur.fetchall() if row[1]}


# Чем атлет уже пользовался — для пушей про фичи (engagement.FEATURES): про
# опробованное не рассказываем. Каждый признак — то, что остаётся в базе
# после первого же раза: запись результата (оценка формы, история «Ты через
# год», программа), счётчик квоты без чистки (видео) или событие
# analytics_events (13 месяцев) — у голоса другого следа нет.
_FEATURE_USAGE_SQL: dict[str, str] = {
    "physique_check": (
        "EXISTS (SELECT 1 FROM physique_checks WHERE user_id = :uid) "
        "OR EXISTS (SELECT 1 FROM analytics_events WHERE user_id = :uid "
        "AND event IN ('physique_checked', 'physique_open'))"
    ),
    "future_you": (
        "EXISTS (SELECT 1 FROM future_generations WHERE user_id = :uid) "
        "OR EXISTS (SELECT 1 FROM analytics_events WHERE user_id = :uid "
        "AND event IN ('future_generated', 'future_open'))"
    ),
    "video_review": (
        "EXISTS (SELECT 1 FROM ai_video_usage WHERE telegram_id = :uid) "
        "OR EXISTS (SELECT 1 FROM analytics_events WHERE user_id = :uid AND event = 'video_review')"
    ),
    "ai_program": "EXISTS (SELECT 1 FROM programs WHERE user_id = :uid)",
    "voice": (
        "EXISTS (SELECT 1 FROM ai_usage WHERE telegram_id = :uid AND kind = 'voice') "
        "OR EXISTS (SELECT 1 FROM analytics_events WHERE user_id = :uid AND event = 'set_logged' "
        "AND json_extract(props, '$.input') = 'voice')"
    ),
}
FEATURE_USAGE_KEYS = frozenset(_FEATURE_USAGE_SQL)


async def used_features(user_id: int) -> set[str]:
    """Какие из FEATURE_USAGE_KEYS атлет уже пробовал (см. _FEATURE_USAGE_SQL)."""
    columns = ", ".join(f"({sql}) AS {key}" for key, sql in _FEATURE_USAGE_SQL.items())
    cur = await conn().execute(f"SELECT {columns}", {"uid": user_id})
    row = await cur.fetchone()
    return {key for key in _FEATURE_USAGE_SQL if row[key]}


async def latest_app_version(user_id: int) -> Optional[str]:
    """`X-App-Version` последнего события атлета из приложения («1.0.15 (192)»)
    или None — приложения не было или оно не присылало версию."""
    cur = await conn().execute(
        "SELECT app_version FROM analytics_events WHERE user_id = ? AND platform = 'ios' "
        "AND app_version IS NOT NULL ORDER BY id DESC LIMIT 1",
        (user_id,),
    )
    row = await cur.fetchone()
    return row[0] if row else None


async def count_announcement_recipients(category: str, lang: str | None = None) -> int:
    cur = await conn().execute(
        "SELECT COUNT(*) FROM users "
        "WHERE pushes_enabled = 1 "
        "AND telegram_id NOT IN (SELECT telegram_id FROM pushes WHERE category = ?) "
        "AND created_at <= COALESCE("
        "  (SELECT updated_at FROM announcement_state WHERE key = ? AND status = 'approved'),"
        "  created_at)"
        + (" AND lang = ?" if lang else ""),
        (category, category, *((lang,) if lang else ())),
    )
    (count,) = await cur.fetchone()
    return count


async def list_announcement_recipients(category: str, lang: str | None = None) -> list[int]:
    """Кому ещё не уходила разовая рассылка `category` (см. announcements.py).

    Отметка о доставке — строка в `pushes`, то есть та же таблица, что и у
    ежедневных пушей: рассылка переживает перезапуск контейнера, докатку и
    повторный деплой, а человек получает релизное сообщение ровно один раз.
    Выключивший пуши в настройках сюда не попадает: разовая рассылка — это
    тоже пуш, и тумблер должен значить то, что обещает.

    Живой прогон: рассылку одобрили давно, а спустя недели релиз продолжал
    капать новым атлетам — тем, для кого это не новость, а то, с чем они
    впервые встретились. Cutoff по `created_at <= (момент одобрения)`:
    зарегистрировался раньше — застал релиз, зарегистрировался позже —
    просто увидел готовую фичу, рассказывать ему о ней как о новинке нечего.
    Пока рассылка ещё не одобрена (approved-строки нет), фильтр не режет
    никого — это ровно то число, что видит админ на превью.
    """
    cur = await conn().execute(
        "SELECT telegram_id FROM users "
        "WHERE pushes_enabled = 1 "
        "AND telegram_id NOT IN (SELECT telegram_id FROM pushes WHERE category = ?) "
        "AND created_at <= COALESCE("
        "  (SELECT updated_at FROM announcement_state WHERE key = ? AND status = 'approved'),"
        "  created_at) "
        + (" AND lang = ? " if lang else "")
        + "ORDER BY telegram_id",
        (category, category, *((lang,) if lang else ())),
    )
    return [row["telegram_id"] for row in await cur.fetchall()]


async def has_push_today(
    telegram_id: int, today: str, *, exclude_categories: tuple[str, ...] = ()
) -> bool:
    """Whether this user already got a daily-rotation push on this calendar date (YYYY-MM-DD).

    Matches on the stored local date, not on `date(sent_at)`: the caller asks
    in the user's timezone, while sent_at is server time. For a user whose
    19:00 falls after the server's midnight, the previous day's push carried
    the *next* server date — so the check said "already pushed today" and
    silently dropped every other day's push. `COALESCE` covers rows written
    before the column existed.

    `exclude_categories` — categories that must not count toward "already
    pushed today", because they aren't a player-facing daily push someone
    could get twice: a one-off admin report (e.g. a weekly funnel digest)
    reuses the `pushes` table purely for its own dedup bookkeeping, and its
    row shouldn't let it silently eat the admin's own streak/skip push that
    day. A one-time *release announcement* is deliberately not something
    this function is asked to exclude by default — capping at one message a
    day for someone who just got an announcement is the same antispam
    guarantee the daily-rotation push already relies on elsewhere; only
    reports that exist purely for bookkeeping belong in this list.
    """
    if exclude_categories:
        placeholders = ",".join("?" for _ in exclude_categories)
        cur = await conn().execute(
            "SELECT 1 FROM pushes WHERE telegram_id = ? AND COALESCE(sent_on, date(sent_at)) = ? "
            f"AND category NOT IN ({placeholders}) LIMIT 1",
            (telegram_id, today, *exclude_categories),
        )
    else:
        cur = await conn().execute(
            "SELECT 1 FROM pushes WHERE telegram_id = ? AND COALESCE(sent_on, date(sent_at)) = ? LIMIT 1",
            (telegram_id, today),
        )
    return await cur.fetchone() is not None


async def has_push_on(telegram_id: int, category: str, dedup_key: str) -> bool:
    """Уже отправляли этому человеку `category` с этим ключом дедупа.

    В отличие от has_push_today (любая категория за календарный день), тут
    категория фиксирована, а `dedup_key` — не обязательно дата: у еженедельной
    сводки админу (см. engagement._maybe_send_admin_funnel_digest) это дата
    понедельника, чтобы дедуп был «раз в неделю», а не «раз в день».
    """
    cur = await conn().execute(
        "SELECT 1 FROM pushes WHERE telegram_id = ? AND category = ? AND sent_on = ? LIMIT 1",
        (telegram_id, category, dedup_key),
    )
    return await cur.fetchone() is not None


async def prune_old_pushes(retention_days: int, *, keep_categories: tuple[str, ...] = ()) -> int:
    """Drop `pushes` rows older than retention_days, except `keep_categories`.

    A daily-rotation push (streak, skip, digest…) is pure history once sent —
    nothing ever re-checks whether a specific one went out weeks ago, only
    has_push_today's same-day lookup, which idx_pushes_telegram_id already
    serves fine. A one-time release announcement is the opposite:
    list_announcement_recipients/has_announcement_push depend on its row
    surviving *forever* — that's the only memory of "already got this
    release", and a rollout can take months to reach everyone. Pruning those
    would make the announcement go out to people twice. `keep_categories`
    (see admin_tasks.py) is how callers protect them from this prune.
    """
    cutoff = (_utc_now() - dt.timedelta(days=retention_days)).isoformat(timespec="seconds")
    if keep_categories:
        placeholders = ",".join("?" for _ in keep_categories)
        query = f"DELETE FROM pushes WHERE sent_at < ? AND category NOT IN ({placeholders})"
        params = (cutoff, *keep_categories)
    else:
        query = "DELETE FROM pushes WHERE sent_at < ?"
        params = (cutoff,)
    async with _write_lock:
        cur = await conn().execute(query, params)
        await conn().commit()
        return cur.rowcount


async def count_pushes() -> int:
    cur = await conn().execute("SELECT COUNT(*) FROM pushes")
    (count,) = await cur.fetchone()
    return count


async def list_recent_pushes(limit: int = 20, offset: int = 0) -> list[aiosqlite.Row]:
    """Sent pushes joined with the recipient's username, most recent first."""
    cur = await conn().execute(
        "SELECT p.id, p.telegram_id, p.category, p.text, p.sent_at, u.username "
        "FROM pushes p LEFT JOIN users u ON u.telegram_id = p.telegram_id "
        "ORDER BY p.sent_at DESC, p.id DESC LIMIT ? OFFSET ?",
        (limit, offset),
    )
    return await cur.fetchall()


# ---------- донат «Поддержать проект» ----------


async def record_donation(user_id: int, charge_id: str, stars: int) -> bool:
    """Записать донат. False — такой charge_id уже есть: Telegram доставил
    successful_payment повторно, и повторную благодарность/уведомление админу
    слать не надо (см. handlers/donate.py)."""
    async with _write_lock:
        cur = await conn().execute(
            "INSERT OR IGNORE INTO donations (user_id, charge_id, stars, created_at) "
            "VALUES (?, ?, ?, ?)",
            (user_id, charge_id, stars, now_iso()),
        )
        await conn().commit()
        return cur.rowcount > 0


async def donation_totals(days: int = 30, *, day: Optional[str] = None) -> tuple[int, int]:
    """(звёзд, человек) за последние `days` дней или за один день — для /growth.
    Идемпотентность по charge_id (record_donation) уже гарантирует, что повторно
    доставленный платёж не задвоит сумму."""
    since, until = _growth_window(days, day)
    cur = await conn().execute(
        "SELECT COALESCE(SUM(stars), 0), COUNT(DISTINCT user_id) FROM donations "
        "WHERE created_at >= ? AND (? IS NULL OR created_at < ?)",
        (since, until, until),
    )
    stars, people = await cur.fetchone()
    return stars, people


# ---------- переписка с поддержкой ----------
#
# Одна ветка на атлета (support_messages, см. схему и api_v1_support.py).
# «Поддержка» — это config.ADMIN_ID; отдельной роли в базе нет.

SUPPORT_SENDERS = ("user", "admin")


async def add_support_message(
    user_id: int, sender: str, text: str, *, photo_path: Optional[str] = None
) -> aiosqlite.Row:
    """Реплика в ветку `user_id`. Своя реплика сразу прочитана своей стороной
    (атлет — user_read_at, админ — admin_read_at): непрочитанным бывает только
    сказанное собеседником."""
    if sender not in SUPPORT_SENDERS:
        raise ValueError(f"unknown support sender: {sender!r}")
    now = now_iso()
    user_read_at = now if sender == "user" else None
    admin_read_at = now if sender == "admin" else None
    async with _write_lock:
        cur = await conn().execute(
            "INSERT INTO support_messages "
            "(user_id, sender, text, photo_path, created_at, admin_read_at, user_read_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (user_id, sender, text, photo_path, now, admin_read_at, user_read_at),
        )
        await conn().commit()
        message_id = cur.lastrowid
    return await get_support_message(message_id)


async def get_support_message(message_id: int) -> Optional[aiosqlite.Row]:
    cur = await conn().execute("SELECT * FROM support_messages WHERE id = ?", (message_id,))
    return await cur.fetchone()


async def delete_support_message(message_id: int) -> None:
    """Откат реплики, которая так и не доехала до админа (см.
    api_v1_support.store_and_forward) — иначе повтор отправки задвоил бы её
    в ветке."""
    async with _write_lock:
        await conn().execute("DELETE FROM support_messages WHERE id = ?", (message_id,))
        await conn().commit()


async def set_support_tg_message_ids(
    message_id: int, tg_message_id: Optional[int], tg_photo_message_id: Optional[int] = None
) -> None:
    async with _write_lock:
        await conn().execute(
            "UPDATE support_messages SET tg_admin_message_id = ?, tg_admin_photo_message_id = ? "
            "WHERE id = ?",
            (tg_message_id, tg_photo_message_id, message_id),
        )
        await conn().commit()


async def support_user_by_tg_message(tg_message_id: int) -> Optional[int]:
    """Чья ветка у сообщения админу в Telegram — по его message_id (текст или
    фото реплики). None — это сообщение не из поддержки приложения."""
    cur = await conn().execute(
        "SELECT user_id FROM support_messages "
        "WHERE tg_admin_message_id = ? OR tg_admin_photo_message_id = ? "
        "ORDER BY id DESC LIMIT 1",
        (tg_message_id, tg_message_id),
    )
    row = await cur.fetchone()
    return int(row["user_id"]) if row is not None else None


async def list_support_messages(user_id: int, limit: int = 500) -> list[aiosqlite.Row]:
    """Последние `limit` реплик ветки — старые первыми."""
    cur = await conn().execute(
        "SELECT * FROM (SELECT * FROM support_messages WHERE user_id = ? "
        "ORDER BY id DESC LIMIT ?) ORDER BY id ASC",
        (user_id, limit),
    )
    return list(await cur.fetchall())


async def mark_support_read(user_id: int, reader: str) -> int:
    """Отметить прочитанными реплики собеседника в ветке `user_id`: reader
    'user' — ответы поддержки, 'admin' — реплики атлета. Возвращает, сколько
    строк отметилось."""
    if reader == "user":
        column, sender = "user_read_at", "admin"
    elif reader == "admin":
        column, sender = "admin_read_at", "user"
    else:
        raise ValueError(f"unknown support reader: {reader!r}")
    async with _write_lock:
        cur = await conn().execute(
            f"UPDATE support_messages SET {column} = ? "
            f"WHERE user_id = ? AND sender = ? AND {column} IS NULL",
            (now_iso(), user_id, sender),
        )
        await conn().commit()
        return cur.rowcount


async def support_unread_for_user(user_id: int) -> int:
    """Сколько ответов поддержки атлет ещё не видел."""
    cur = await conn().execute(
        "SELECT COUNT(*) FROM support_messages "
        "WHERE user_id = ? AND sender = 'admin' AND user_read_at IS NULL",
        (user_id,),
    )
    (count,) = await cur.fetchone()
    return int(count)


async def support_unread_for_admin() -> int:
    """Сколько реплик атлетов во всех ветках админ ещё не видел."""
    cur = await conn().execute(
        "SELECT COUNT(*) FROM support_messages WHERE sender = 'user' AND admin_read_at IS NULL"
    )
    (count,) = await cur.fetchone()
    return int(count)


async def list_support_threads() -> list[aiosqlite.Row]:
    """Все ветки для экрана поддержки: последняя реплика и сколько в ветке
    непрочитанного админом. Ветки с непрочитанным — первыми, дальше свежие
    сверху."""
    cur = await conn().execute(
        "SELECT m.user_id, u.username, m.text AS last_text, m.sender AS last_sender, "
        "m.created_at AS last_at, "
        "(SELECT COUNT(*) FROM support_messages x WHERE x.user_id = m.user_id "
        " AND x.sender = 'user' AND x.admin_read_at IS NULL) AS unread "
        "FROM support_messages m LEFT JOIN users u ON u.telegram_id = m.user_id "
        "WHERE m.id = (SELECT MAX(y.id) FROM support_messages y WHERE y.user_id = m.user_id) "
        "ORDER BY (unread > 0) DESC, m.created_at DESC, m.id DESC"
    )
    return list(await cur.fetchall())


async def support_photo_names_for(user_id: int) -> list[str]:
    cur = await conn().execute(
        "SELECT photo_path FROM support_messages WHERE user_id = ? AND photo_path IS NOT NULL",
        (user_id,),
    )
    return [row[0] for row in await cur.fetchall()]


# ---------- импорт истории: имена из чужих файлов, пачки импорта ----------


async def find_exercise_by_alias(user_id: int, name: str) -> Optional[aiosqlite.Row]:
    """Своё упражнение, за которым закреплено это имя из чужого файла (см.
    exercise_aliases): выбор человека при прошлом импорте или ручное
    объединение. Архивное и шаблоны не считаются — ими имя не займёшь."""
    cur = await conn().execute(
        "SELECT e.* FROM exercise_aliases a JOIN exercises e ON e.id = a.exercise_id "
        "WHERE a.user_id = ? AND a.folded_name = ? AND e.is_archived = 0 AND e.is_template = 0",
        (user_id, _fold_exercise_name(name)),
    )
    return await cur.fetchone()


async def set_exercise_alias(user_id: int, name: str, exercise_id: int, source: str) -> None:
    """Закрепить имя из файла за своим упражнением (последний выбор побеждает)."""
    folded = _fold_exercise_name(name)
    if not folded:
        return
    async with _write_lock:
        await conn().execute(
            "INSERT INTO exercise_aliases (user_id, folded_name, exercise_id, source, created_at) "
            "VALUES (?, ?, ?, ?, ?) ON CONFLICT (user_id, folded_name) DO UPDATE SET "
            "exercise_id = excluded.exercise_id, source = excluded.source, created_at = excluded.created_at",
            (user_id, folded, exercise_id, source, now_iso()),
        )
        await conn().commit()


async def last_import_at(user_id: int) -> Optional[str]:
    """Когда атлет последний раз перенёс историю (партия с тренировками, не
    отменённая), `None` — не переносил. Пуши о паузе считают перенос
    активностью: свежий переезд с полугодом старой истории — не повод
    писать «давно не тренировался» на следующий день."""
    cur = await conn().execute(
        "SELECT MAX(created_at) FROM import_batches "
        "WHERE user_id = ? AND undone_at IS NULL AND workouts > 0",
        (user_id,),
    )
    row = await cur.fetchone()
    return row[0] if row else None


async def create_import_batch(user_id: int, source: str) -> str:
    batch_id = uuid.uuid4().hex
    async with _write_lock:
        await conn().execute(
            "INSERT INTO import_batches (id, user_id, source, created_at) VALUES (?, ?, ?, ?)",
            (batch_id, user_id, source, now_iso()),
        )
        await conn().commit()
    return batch_id


async def finish_import_batch(batch_id: str, workouts: int, sets: int) -> None:
    """Итог импорта — и событие `import_done` (источник, корзины тренировок
    и подходов): по одному на пачку, а не `set_logged` на каждый подход."""
    async with _write_lock:
        await conn().execute(
            "UPDATE import_batches SET workouts = ?, sets = ? WHERE id = ?", (workouts, sets, batch_id)
        )
        batch = await (
            await conn().execute("SELECT user_id, source FROM import_batches WHERE id = ?", (batch_id,))
        ).fetchone()
        if batch is not None:
            await _emit_event(
                batch["user_id"], lifecycle_events.IMPORT_DONE,
                {
                    "source": lifecycle_events.import_source(batch["source"]),
                    "workouts": lifecycle_events.count_bucket(workouts),
                    "sets": lifecycle_events.count_bucket(sets),
                },
            )
        await conn().commit()


async def discard_import_batch(user_id: int, batch_id: str) -> None:
    """Снести пачку, в которую ничего не записалось (полный провал импорта):
    завести упражнения она успела, а показывать такую в «что загружал» нечем.
    Упражнения, значки и сама строка уходят — как после отмены, только без
    следа."""
    await undo_import_batch(user_id, batch_id)
    async with _write_lock:
        await conn().execute(
            "DELETE FROM import_batches WHERE id = ? AND user_id = ?", (batch_id, user_id)
        )
        await conn().commit()


async def get_import_batch(batch_id: str) -> Optional[aiosqlite.Row]:
    cur = await conn().execute("SELECT * FROM import_batches WHERE id = ?", (batch_id,))
    return await cur.fetchone()


async def list_import_batches(user_id: int, days: int) -> list[aiosqlite.Row]:
    """Импорты за последние `days` суток, новые первыми, — те, что ещё можно
    отменить или уже отменены (`undone_at`). Пустые (ничего не записали) не
    показываем: отменять в них нечего."""
    since = (_utc_now() - dt.timedelta(days=days)).isoformat()
    cur = await conn().execute(
        "SELECT b.*, (SELECT COUNT(*) FROM workouts w WHERE w.import_batch_id = b.id) AS live_workouts "
        "FROM import_batches b WHERE b.user_id = ? AND b.created_at >= ? AND b.workouts > 0 "
        "ORDER BY b.created_at DESC, b.rowid DESC",
        (user_id, since),
    )
    return await cur.fetchall()


async def tag_exercise_import_batch(exercise_id: int, batch_id: str) -> None:
    async with _write_lock:
        await conn().execute(
            "UPDATE exercises SET import_batch_id = ? WHERE id = ? AND import_batch_id IS NULL",
            (batch_id, exercise_id),
        )
        await conn().commit()


async def tag_achievements_import_batch(
    user_id: int, earned_on: dict[str, str], batch_id: str
) -> None:
    """Значки, открытые импортом: помечаем пачкой и ставим дату тренировки,
    которая их дала (а не момент загрузки), — `earned_on` code → метка времени."""
    if not earned_on:
        return
    async with _write_lock:
        await conn().executemany(
            "UPDATE achievements SET import_batch_id = ?, earned_at = ? WHERE user_id = ? AND code = ?",
            [(batch_id, when, user_id, code) for code, when in earned_on.items()],
        )
        await conn().commit()


async def undo_import_batch(user_id: int, batch_id: str) -> Optional[dict[str, int]]:
    """Снять импорт целиком: его тренировки (с подходами, блоками и заметками),
    упражнения, которые он завёл, — если по ним не осталось других подходов и
    они не стоят в программе, — и значки, которые он открыл. None — пачка не
    этого атлета или её нет. Пересчёт значков по оставшейся истории — забота
    вызывающего (achievement_sync.resync)."""
    batch = await get_import_batch(batch_id)
    if batch is None or batch["user_id"] != user_id:
        return None
    cur = await conn().execute(
        "SELECT id FROM workouts WHERE user_id = ? AND import_batch_id = ?", (user_id, batch_id)
    )
    workout_ids = [r["id"] for r in await cur.fetchall()]
    removed_sets = 0
    for wid in workout_ids:
        cur = await conn().execute(
            "SELECT COUNT(*) AS n FROM sets s JOIN workout_blocks b ON b.id = s.block_id WHERE b.workout_id = ?",
            (wid,),
        )
        removed_sets += (await cur.fetchone())["n"]
        await discard_workout(wid)
    cur = await conn().execute(
        "SELECT id FROM exercises WHERE user_id = ? AND import_batch_id = ? AND is_template = 0",
        (user_id, batch_id),
    )
    removed_exercises = 0
    for row in await cur.fetchall():
        if await delete_exercise_if_unused(row["id"], user_id):
            removed_exercises += 1
    async with _write_lock:
        await conn().execute(
            "DELETE FROM achievements WHERE user_id = ? AND import_batch_id = ?", (user_id, batch_id)
        )
        await conn().execute(
            "UPDATE import_batches SET undone_at = ? WHERE id = ?", (now_iso(), batch_id)
        )
        await conn().commit()
    return {
        "removed_workouts": len(workout_ids),
        "removed_sets": removed_sets,
        "removed_exercises": removed_exercises,
    }


async def prune_old_import_batches(retention_days: int) -> int:
    """Строки пачек импорта старше срока: отменить их уже нельзя, а метки на
    тренировках и упражнениях без пачки ничего не значат — снимаем и их."""
    cutoff = (_utc_now() - dt.timedelta(days=retention_days)).isoformat()
    async with _write_lock:
        db = conn()
        old = "SELECT id FROM import_batches WHERE created_at < ?"
        await db.execute(f"UPDATE workouts SET import_batch_id = NULL WHERE import_batch_id IN ({old})", (cutoff,))
        await db.execute(f"UPDATE exercises SET import_batch_id = NULL WHERE import_batch_id IN ({old})", (cutoff,))
        await db.execute(
            f"UPDATE achievements SET import_batch_id = NULL WHERE import_batch_id IN ({old})", (cutoff,)
        )
        cur = await db.execute("DELETE FROM import_batches WHERE created_at < ?", (cutoff,))
        await db.commit()
        return cur.rowcount


async def list_session_fingerprints(
    user_id: int, *, tz_offset: Optional[int] = None
) -> list[dict]:
    """Завершённые тренировки атлета для сверки импорта с историей: начало
    (UTC, как в базе), местный день и состав — (exercise_id, вес, повторы)
    каждого подхода. Дублем импорт считает только ту же сессию (то же начало
    с точностью до минуты или тот же состав в тот же день), а не «день, где
    уже было это упражнение» — см. handlers.csv_import._duplicate_sessions."""
    day = _local_day("w.started_at", await _tz_offset_of(user_id, tz_offset))
    cur = await conn().execute(
        f"SELECT w.id AS wid, w.started_at AS started_at, {day} AS d, "
        "s.exercise_id AS ex_id, s.weight AS weight, s.reps AS reps "
        "FROM workouts w LEFT JOIN workout_blocks b ON b.workout_id = w.id "
        "LEFT JOIN sets s ON s.block_id = b.id "
        "WHERE w.user_id = ? AND w.status = 'finished' ORDER BY w.id",
        (user_id,),
    )
    by_id: dict[int, dict] = {}
    for r in await cur.fetchall():
        item = by_id.setdefault(
            r["wid"], {"id": r["wid"], "started_at": r["started_at"], "date": r["d"], "sets": []}
        )
        if r["ex_id"] is not None:
            item["sets"].append((r["ex_id"], round(float(r["weight"]), 1), int(r["reps"])))
    return list(by_id.values())



# ---------- сервис для тренеров (coach_service.py) ----------
#
# Здесь только строки. Кто что видит и что можно — правила в coach_service.py:
# любая выборка по атлету для тренера проходит через его проверку связки.


async def get_coach_profile(user_id: int) -> Optional[aiosqlite.Row]:
    cur = await conn().execute("SELECT * FROM coach_profiles WHERE user_id = ?", (user_id,))
    return await cur.fetchone()


async def upsert_coach_profile(user_id: int, display_name: str) -> None:
    async with _write_lock:
        await conn().execute(
            "INSERT INTO coach_profiles (user_id, display_name, created_at) VALUES (?, ?, ?) "
            "ON CONFLICT (user_id) DO UPDATE SET display_name = excluded.display_name",
            (user_id, display_name, now_iso()),
        )
        await conn().commit()


async def get_coach_invite_for(owner_id: int) -> Optional[aiosqlite.Row]:
    cur = await conn().execute(
        "SELECT * FROM coach_invites WHERE owner_id = ? ORDER BY created_at DESC LIMIT 1",
        (owner_id,),
    )
    return await cur.fetchone()


async def get_coach_invite(code: str) -> Optional[aiosqlite.Row]:
    cur = await conn().execute("SELECT * FROM coach_invites WHERE code = ?", (code,))
    return await cur.fetchone()


async def replace_coach_invite(owner_id: int, code: str) -> None:
    """Новый код тренера вместо прежнего: старый перестаёт открываться сразу."""
    async with _write_lock:
        db = conn()
        try:
            await db.execute("DELETE FROM coach_invites WHERE owner_id = ?", (owner_id,))
            await db.execute(
                "INSERT INTO coach_invites (code, owner_id, created_at) VALUES (?, ?, ?)",
                (code, owner_id, now_iso()),
            )
            await db.commit()
        except Exception:
            await db.rollback()
            raise


async def get_coach_link(coach_id: int, client_id: int) -> Optional[aiosqlite.Row]:
    cur = await conn().execute(
        "SELECT * FROM coach_links WHERE coach_id = ? AND client_id = ?", (coach_id, client_id)
    )
    return await cur.fetchone()


async def create_coach_link(
    coach_id: int, client_id: int, client_name: str, *, show_bodyweight: bool
) -> bool:
    """False — связка уже есть (повторное «Разрешить» ничего не меняет)."""
    async with _write_lock:
        try:
            await conn().execute(
                "INSERT INTO coach_links (coach_id, client_id, client_name, show_bodyweight, "
                "created_at) VALUES (?, ?, ?, ?, ?)",
                (coach_id, client_id, client_name, int(show_bodyweight), now_iso()),
            )
        except aiosqlite.IntegrityError:
            return False
        # Вернулся — серой строки «закрыл доступ» у тренера больше нет.
        await conn().execute(
            "DELETE FROM coach_unlinks WHERE coach_id = ? AND client_id = ?", (coach_id, client_id)
        )
        # Под атлетом: связку разрешает он (его клиент — его platform).
        # Сторона тренера видна по его `action` /coach*, а событие на его id
        # из запроса атлета посчитало бы тренера «активным» в чужом клиенте.
        await _emit_event(client_id, lifecycle_events.COACH_LINKED)
        await conn().commit()
        return True


async def update_coach_link_visibility(
    coach_id: int,
    client_id: int,
    *,
    show_bodyweight: Optional[bool] = None,
    client_name: Optional[str] = None,
) -> bool:
    sets: list[str] = []
    params: list[Any] = []
    if show_bodyweight is not None:
        sets.append("show_bodyweight = ?")
        params.append(int(show_bodyweight))
    if client_name is not None:
        sets.append("client_name = ?")
        params.append(client_name)
    if not sets:
        return await get_coach_link(coach_id, client_id) is not None
    async with _write_lock:
        cur = await conn().execute(
            f"UPDATE coach_links SET {', '.join(sets)} WHERE coach_id = ? AND client_id = ?",
            (*params, coach_id, client_id),
        )
        await conn().commit()
        return cur.rowcount > 0


COACH_UNLINK_BY_CLIENT = "client"
COACH_UNLINK_BY_COACH = "coach"


async def delete_coach_link(coach_id: int, client_id: int, *, by: Optional[str] = None) -> bool:
    """Разорвать связку. Комментарии и назначенные программы остаются у атлета
    (это уже его дневник), но тренер без связки их больше не видит.

    AI-сводки уходят вместе со связкой: по этому атлету и «по всем клиентам»
    у этого тренера — в общей сводке тоже его данные.

    `by` — кто разорвал (COACH_UNLINK_BY_CLIENT / COACH_UNLINK_BY_COACH): тогда
    в coach_unlinks ложится след разрыва для «Моих клиентов» тренера. Без
    `by` следа нет."""
    async with _write_lock:
        db = conn()
        cur = await db.execute(
            "SELECT client_name FROM coach_links WHERE coach_id = ? AND client_id = ?",
            (coach_id, client_id),
        )
        link = await cur.fetchone()
        cur = await db.execute(
            "DELETE FROM coach_links WHERE coach_id = ? AND client_id = ?", (coach_id, client_id)
        )
        if link is not None and by is not None:
            await db.execute(
                "INSERT INTO coach_unlinks (coach_id, client_id, client_name, unlinked_by, unlinked_at) "
                "VALUES (?, ?, ?, ?, ?) ON CONFLICT(coach_id, client_id) DO UPDATE SET "
                "client_name = excluded.client_name, unlinked_by = excluded.unlinked_by, "
                "unlinked_at = excluded.unlinked_at",
                (coach_id, client_id, link["client_name"], by, now_iso()),
            )
        await db.execute(
            "DELETE FROM coach_summaries WHERE coach_id = ? AND client_id IN (?, ?)",
            (coach_id, client_id, COACH_SUMMARY_ALL),
        )
        # И разговоры, где AI-тренер собирал этому атлету программу: в них его
        # дневник. Текущий такой разговор после этого — пустой и без режима,
        # то есть обычный чат тренера.
        await db.execute(
            "DELETE FROM ai_conversation_turns WHERE telegram_id = ? AND conversation_id IN ("
            "SELECT conversation_id FROM ai_coach_client_chats WHERE coach_id = ? AND client_id = ?)",
            (coach_id, coach_id, client_id),
        )
        await db.execute(
            "DELETE FROM ai_coach_client_chats WHERE coach_id = ? AND client_id = ?",
            (coach_id, client_id),
        )
        await db.commit()
        return cur.rowcount > 0


async def save_coach_summary(
    coach_id: int, client_id: Optional[int], lang: str, text: str,
    clients: int, skipped_no_consent: int, fingerprint: Optional[str] = None,
) -> Optional[aiosqlite.Row]:
    """Запомнить последнюю AI-сводку тренера (см. таблицу coach_summaries);
    client_id None — сводка по всем клиентам. Новая перезаписывает прежнюю.

    Сводку по одному атлету кладём, только пока связка жива: если её разорвали,
    пока модель думала, сводке уже негде жить."""
    key = COACH_SUMMARY_ALL if client_id is None else client_id
    async with _write_lock:
        db = conn()
        if client_id is not None:
            cur = await db.execute(
                "SELECT 1 FROM coach_links WHERE coach_id = ? AND client_id = ?", (coach_id, client_id)
            )
            if await cur.fetchone() is None:
                return None
        await db.execute(
            "INSERT INTO coach_summaries "
            "(coach_id, client_id, lang, text, clients, skipped_no_consent, created_at, fingerprint) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(coach_id, client_id) DO UPDATE SET lang = excluded.lang, "
            "text = excluded.text, clients = excluded.clients, "
            "skipped_no_consent = excluded.skipped_no_consent, created_at = excluded.created_at, "
            "fingerprint = excluded.fingerprint",
            (coach_id, key, lang, text, clients, skipped_no_consent, now_iso(), fingerprint),
        )
        await db.commit()
    return await get_coach_summary(coach_id, client_id)


async def get_coach_summary(coach_id: int, client_id: Optional[int]) -> Optional[aiosqlite.Row]:
    """Последняя сводка тренера по атлету (или по всем — client_id None)."""
    key = COACH_SUMMARY_ALL if client_id is None else client_id
    cur = await conn().execute(
        "SELECT * FROM coach_summaries WHERE coach_id = ? AND client_id = ?", (coach_id, key)
    )
    return await cur.fetchone()


async def prune_old_coach_summaries(retention_days: int) -> int:
    """Выкинуть сводки старше retention_days: сводка — про то, как клиенты
    тренируются сейчас, полугодовалая только врёт о сегодняшнем дне."""
    cutoff = (_utc_now() - dt.timedelta(days=retention_days)).isoformat(timespec="seconds")
    async with _write_lock:
        cur = await conn().execute("DELETE FROM coach_summaries WHERE created_at < ?", (cutoff,))
        await conn().commit()
    return cur.rowcount


async def list_recent_coach_unlinks(
    coach_id: int, days: int, *, by: str = COACH_UNLINK_BY_CLIENT
) -> list[aiosqlite.Row]:
    """Следы разрывов за последние `days` дней у тренера, свежие выше —
    серые строки «закрыл доступ» в «Моих клиентах»."""
    cutoff = (_utc_now() - dt.timedelta(days=days)).isoformat(timespec="seconds")
    cur = await conn().execute(
        "SELECT * FROM coach_unlinks WHERE coach_id = ? AND unlinked_by = ? AND unlinked_at >= ? "
        "ORDER BY unlinked_at DESC, client_id",
        (coach_id, by, cutoff),
    )
    return await cur.fetchall()


async def prune_old_coach_unlinks(days: int) -> int:
    """Следы разрывов старше `days` дней: серую строку тренер уже не видит,
    а имя бывшего клиента держать незачем."""
    cutoff = (_utc_now() - dt.timedelta(days=days)).isoformat(timespec="seconds")
    async with _write_lock:
        cur = await conn().execute("DELETE FROM coach_unlinks WHERE unlinked_at < ?", (cutoff,))
        await conn().commit()
    return cur.rowcount


async def list_coach_clients(coach_id: int) -> list[aiosqlite.Row]:
    cur = await conn().execute(
        "SELECT * FROM coach_links WHERE coach_id = ? ORDER BY created_at, client_id", (coach_id,)
    )
    return await cur.fetchall()


async def coach_client_name_candidates(user_id: int) -> list[Optional[str]]:
    """Чем атлет уже называл себя, свежее первым: имя последней связки с
    тренером, своё имя тренера, имя из Telegram. Отбор годного — у вызывающего
    (api_v1_coach.suggested_client_name)."""
    cur = await conn().execute(
        "SELECT client_name FROM coach_links WHERE client_id = ? "
        "ORDER BY created_at DESC, coach_id DESC LIMIT 1",
        (user_id,),
    )
    link = await cur.fetchone()
    profile = await get_coach_profile(user_id)
    user = await get_user(user_id)
    return [
        link["client_name"] if link is not None else None,
        profile["display_name"] if profile is not None else None,
        user["first_name"] if user is not None else None,
    ]


async def client_has_coach(client_id: int) -> bool:
    """Есть ли у атлета хоть одна живая связка с тренером — дешёвая проверка
    на пути финиша тренировки, до фоновой задачи (coach_notify)."""
    cur = await conn().execute("SELECT 1 FROM coach_links WHERE client_id = ? LIMIT 1", (client_id,))
    return await cur.fetchone() is not None


async def claim_coach_workout_notice(workout_id: int) -> bool:
    """Отметить, что тренерам ушло «клиент закончил тренировку» про эту
    тренировку. True — отметка поставлена сейчас (слать можно), False — уже
    стояла (второй финиш, повтор из офлайн-очереди) или тренировки нет. Один
    UPDATE с условием — двух победителей у гонки не бывает."""
    async with _write_lock:
        cur = await conn().execute(
            "UPDATE workouts SET coach_notified_at = ? WHERE id = ? AND coach_notified_at IS NULL",
            (now_iso(), workout_id),
        )
        await conn().commit()
        return cur.rowcount > 0


async def list_client_coaches(client_id: int) -> list[aiosqlite.Row]:
    """Тренеры атлета с их именами — экран «Мой тренер»."""
    cur = await conn().execute(
        "SELECT l.*, p.display_name AS coach_name FROM coach_links l "
        "LEFT JOIN coach_profiles p ON p.user_id = l.coach_id "
        "WHERE l.client_id = ? ORDER BY l.created_at, l.coach_id",
        (client_id,),
    )
    return await cur.fetchall()


async def add_coach_assignment(coach_id: int, client_id: int, program_id: int) -> int:
    async with _write_lock:
        cur = await conn().execute(
            "INSERT INTO coach_assignments (coach_id, client_id, program_id, created_at) "
            "VALUES (?, ?, ?, ?)",
            (coach_id, client_id, program_id, now_iso()),
        )
        await conn().commit()
        return cur.lastrowid


async def list_coach_assignments(coach_id: int, client_id: int) -> list[aiosqlite.Row]:
    """Назначенные программы, которые у атлета ещё есть (удалил — выпадает)."""
    cur = await conn().execute(
        "SELECT a.id, a.program_id, a.created_at, p.name AS program_name "
        "FROM coach_assignments a JOIN programs p ON p.id = a.program_id AND p.user_id = a.client_id "
        "WHERE a.coach_id = ? AND a.client_id = ? ORDER BY a.created_at DESC, a.id DESC",
        (coach_id, client_id),
    )
    return await cur.fetchall()


async def coach_names_by_program(client_id: int) -> dict[int, str]:
    """program_id → имя тренера, который её назначил — подпись «от тренера»
    в списке программ атлета. Имя — из профиля тренера на сейчас."""
    cur = await conn().execute(
        "SELECT a.program_id, p.display_name FROM coach_assignments a "
        "JOIN coach_profiles p ON p.user_id = a.coach_id "
        "WHERE a.client_id = ? ORDER BY a.id",
        (client_id,),
    )
    return {row["program_id"]: row["display_name"] for row in await cur.fetchall()}


async def last_finished_by_routine(user_id: int, program_id: int) -> dict[int, str]:
    """routine_id → начало последней законченной тренировки по этому дню программы."""
    cur = await conn().execute(
        "SELECT w.routine_id, MAX(w.started_at) AS last_at FROM workouts w "
        "JOIN routines r ON r.id = w.routine_id "
        "WHERE w.user_id = ? AND w.status = 'finished' AND r.program_id = ? "
        "GROUP BY w.routine_id",
        (user_id, program_id),
    )
    return {row["routine_id"]: row["last_at"] for row in await cur.fetchall()}


async def count_program_workouts_since(user_id: int, program_id: int, since: str) -> int:
    cur = await conn().execute(
        "SELECT COUNT(*) FROM workouts w JOIN routines r ON r.id = w.routine_id "
        "WHERE w.user_id = ? AND w.status = 'finished' AND r.program_id = ? AND w.started_at >= ?",
        (user_id, program_id, since),
    )
    (count,) = await cur.fetchone()
    return count


async def add_coach_comment(coach_id: int, client_id: int, workout_id: int, text: str) -> aiosqlite.Row:
    async with _write_lock:
        cur = await conn().execute(
            "INSERT INTO coach_comments (workout_id, coach_id, client_id, text, created_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (workout_id, coach_id, client_id, text, now_iso()),
        )
        await conn().commit()
        comment_id = cur.lastrowid
    cur = await conn().execute("SELECT * FROM coach_comments WHERE id = ?", (comment_id,))
    return await cur.fetchone()


async def list_coach_comments(workout_id: int, coach_id: Optional[int] = None) -> list[aiosqlite.Row]:
    """Комментарии к тренировке с именем тренера. coach_id — только свои
    (тренер видит свои, атлет — от всех своих тренеров)."""
    sql = (
        "SELECT c.*, p.display_name AS coach_name FROM coach_comments c "
        "LEFT JOIN coach_profiles p ON p.user_id = c.coach_id WHERE c.workout_id = ?"
    )
    params: tuple[Any, ...] = (workout_id,)
    if coach_id is not None:
        sql += " AND c.coach_id = ?"
        params += (coach_id,)
    cur = await conn().execute(sql + " ORDER BY c.id", params)
    return await cur.fetchall()


async def mark_coach_comments_read(workout_id: int, client_id: int) -> None:
    async with _write_lock:
        await conn().execute(
            "UPDATE coach_comments SET read_at = ? "
            "WHERE workout_id = ? AND client_id = ? AND read_at IS NULL",
            (now_iso(), workout_id, client_id),
        )
        await conn().commit()


async def count_coach_comments_by_workout(workout_ids: list[int]) -> dict[int, int]:
    if not workout_ids:
        return {}
    placeholders = ",".join("?" * len(workout_ids))
    cur = await conn().execute(
        f"SELECT workout_id, COUNT(*) AS n FROM coach_comments WHERE workout_id IN ({placeholders}) "
        "GROUP BY workout_id",
        workout_ids,
    )
    return {row["workout_id"]: row["n"] for row in await cur.fetchall()}


# ---------- мини-игры между подходами (games.py, api_v1_games.py) ----------


async def add_game_result(user_id: int, game: str, score: int, duration_ms: int) -> int:
    """Записать принятую партию. Проверку правдоподобия делает вызывающий
    (games.is_plausible) — сюда приезжает только то, что её прошло."""
    async with _write_lock:
        cur = await conn().execute(
            "INSERT INTO minigame_results (user_id, game, score, duration_ms, created_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (user_id, game, score, duration_ms, now_iso()),
        )
        await conn().commit()
    return cur.lastrowid


async def game_best(user_id: int, game: str) -> Optional[int]:
    cur = await conn().execute(
        "SELECT MAX(score) FROM minigame_results WHERE user_id = ? AND game = ?", (user_id, game)
    )
    row = await cur.fetchone()
    return row[0] if row else None


async def game_summaries(user_id: int) -> dict[str, dict[str, Any]]:
    """game → {best, best_at, plays}. best_at — время ПЕРВОЙ партии с лучшим
    счётом: повторить рекорд — не то же самое, что его поставить."""
    cur = await conn().execute(
        "SELECT game, MAX(score) AS best, COUNT(*) AS plays FROM minigame_results "
        "WHERE user_id = ? GROUP BY game",
        (user_id,),
    )
    out: dict[str, dict[str, Any]] = {}
    for row in await cur.fetchall():
        cur2 = await conn().execute(
            "SELECT MIN(created_at) FROM minigame_results WHERE user_id = ? AND game = ? AND score = ?",
            (user_id, row["game"], row["best"]),
        )
        (best_at,) = await cur2.fetchone()
        out[row["game"]] = {"best": row["best"], "best_at": best_at, "plays": row["plays"]}
    return out


async def first_game_result_at_least(user_id: int, game: str, score: int) -> Optional[str]:
    """Время первой партии `game` со счётом не ниже `score`, или None."""
    cur = await conn().execute(
        "SELECT MIN(created_at) FROM minigame_results WHERE user_id = ? AND game = ? AND score >= ?",
        (user_id, game, score),
    )
    row = await cur.fetchone()
    return row[0] if row else None


async def list_game_scores(user_id: int, game: str) -> list[tuple[int, str]]:
    """(score, created_at) всех партий `game` атлета по порядку — для значков
    «за всё время», где важна сумма, а не одна партия."""
    cur = await conn().execute(
        "SELECT score, created_at FROM minigame_results WHERE user_id = ? AND game = ? "
        "ORDER BY created_at, id",
        (user_id, game),
    )
    return [(row[0], row[1]) for row in await cur.fetchall()]


async def game_leaderboard_rows(
    game: str, since: Optional[str], exclude_ids: Iterable[int], exclude_provider: str
) -> list[aiosqlite.Row]:
    """Лучший счёт каждого атлета в `game` с `since` (None — за всё время),
    по убыванию; при равном счёте выше тот, кто набрал его раньше. Без
    `exclude_ids` и без аккаунтов, вошедших через `exclude_provider`
    (демо-вход App Review). Все строки, а не топ: место и число участников
    нужны и тому, кто в топ не попал."""
    excluded = sorted(set(exclude_ids))
    not_in = f"AND r.user_id NOT IN ({','.join('?' * len(excluded))}) " if excluded else ""
    sql = (
        "WITH best AS ("
        " SELECT r.user_id, MAX(r.score) AS best FROM minigame_results r"
        " WHERE r.game = ? AND (? IS NULL OR r.created_at >= ?) "
        + not_in
        + " AND r.user_id NOT IN (SELECT user_id FROM auth_identities WHERE provider = ?)"
        " GROUP BY r.user_id"
        ") "
        "SELECT b.user_id, b.best, MIN(r.created_at) AS reached_at, MIN(r.id) AS first_id, "
        " u.username, COALESCE(s.show_name, 0) AS show_name "
        "FROM best b "
        "JOIN minigame_results r ON r.user_id = b.user_id AND r.game = ? AND r.score = b.best "
        " AND (? IS NULL OR r.created_at >= ?) "
        "LEFT JOIN users u ON u.telegram_id = b.user_id "
        "LEFT JOIN minigame_settings s ON s.user_id = b.user_id "
        "GROUP BY b.user_id "
        "ORDER BY b.best DESC, reached_at ASC, first_id ASC"
    )
    params: list[Any] = [game, since, since, *excluded, exclude_provider, game, since, since]
    cur = await conn().execute(sql, params)
    return await cur.fetchall()


async def get_game_show_name(user_id: int) -> bool:
    cur = await conn().execute("SELECT show_name FROM minigame_settings WHERE user_id = ?", (user_id,))
    row = await cur.fetchone()
    return bool(row[0]) if row else False


async def set_game_show_name(user_id: int, show_name: bool) -> None:
    async with _write_lock:
        await conn().execute(
            "INSERT INTO minigame_settings (user_id, show_name, updated_at) VALUES (?, ?, ?) "
            "ON CONFLICT (user_id) DO UPDATE SET show_name = excluded.show_name, "
            "updated_at = excluded.updated_at",
            (user_id, 1 if show_name else 0, now_iso()),
        )
        await conn().commit()


async def prune_old_game_results(retention_days: int) -> int:
    """Выкинуть партии старше retention_days (config.GAME_RESULTS_RETENTION_DAYS)."""
    cutoff = (_utc_now() - dt.timedelta(days=retention_days)).isoformat(timespec="seconds")
    async with _write_lock:
        cur = await conn().execute("DELETE FROM minigame_results WHERE created_at < ?", (cutoff,))
        await conn().commit()
    return cur.rowcount
