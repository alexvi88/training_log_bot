import datetime as dt
import json
import logging
import os
import re
from typing import Optional

BOT_TOKEN = os.getenv("TG_TOKEN", "")

DB_PATH = os.getenv("DB_PATH", "/data/training_log.db")

# Бакет Tigris для непрерывной репликации Litestream (litestream.yml, start.sh).
# Его выставляет `fly storage create`; пустой — start.sh Litestream не запускает.
BUCKET_NAME = os.getenv("BUCKET_NAME", "")
# Где лежит конфиг Litestream в контейнере (Dockerfile копирует его сюда).
LITESTREAM_CONFIG_PATH = os.getenv("LITESTREAM_CONFIG_PATH", "/etc/litestream.yml")
# Сколько соединение ждёт чужую блокировку записи, прежде чем отдать
# «database is locked». Чужой здесь — Litestream (start.sh): он сам берёт
# блокировку записи, чтобы переложить WAL в реплику, и при медленной сети до
# Tigris держит её дольше дефолтных 5 секунд sqlite — запросы API падали 500
# на отметке токена. 30 секунд — с запасом против такой паузы и всё ещё
# меньше таймаутов клиента.
SQLITE_BUSY_TIMEOUT_SECONDS = float(os.getenv("SQLITE_BUSY_TIMEOUT_SECONDS", "30"))
# Реплика «протухла»: самый свежий снапшот/сегмент WAL старше стольких часов.
# WAL уходит в хранилище в течение секунд, так что два часа — уже не лаг, а поломка.
REPLICA_STALE_ALERT_HOURS = float(os.getenv("REPLICA_STALE_ALERT_HOURS", "2"))
# Не чаще раза в столько часов повторять одну и ту же тревогу о реплике.
REPLICA_ALERT_REPEAT_HOURS = float(os.getenv("REPLICA_ALERT_REPEAT_HOURS", "6"))
# Сколько ждать ответа `litestream snapshots/wal` (ходит в хранилище по сети).
REPLICA_CHECK_TIMEOUT_SECONDS = float(os.getenv("REPLICA_CHECK_TIMEOUT_SECONDS", "60"))
# Первые столько минут после старта процесса реплику не проверяем: на старте бот
# сам пишет в базу (mtime свежий), а Litestream выгружает эту запись через
# минуту-другую. Проверка в эту щель видела «писали после последней выгрузки» и
# возраст тихого утра — ложная тревога на каждом деплое после паузы в записи.
REPLICA_CHECK_STARTUP_GRACE_MINUTES = float(
    os.getenv("REPLICA_CHECK_STARTUP_GRACE_MINUTES", "15")
)

# FSM state survives restarts by persisting to this file instead of memory.
FSM_STORAGE_PATH = os.getenv("FSM_STORAGE_PATH", "/data/fsm_storage.json")

# Свои фото упражнений (exercise_photos.py). Каталог лежит рядом с базой, на
# том же постоянном томе, а НЕ в media/exercises рядом с кодом: там ассеты
# free-exercise-db, которые приезжают с каждым деплоем и деплоем же
# переписываются — пользовательское фото пропало бы при первой же выкладке.
EXERCISE_PHOTO_DIR = os.getenv("EXERCISE_PHOTO_DIR", "/data/media/exercise_photos")

# Вложения к истории чата с AI-тренером (chat_attachments.py): фото к
# вопросу и кадр-превью присланного видео. Тот же постоянный том, что и у
# EXERCISE_PHOTO_DIR, своя подпапка — свой каталог, а не общий с фото
# упражнений, чтобы очистка/бэкап одного не задевал другой ненароком.
AI_CHAT_MEDIA_DIR = os.getenv("AI_CHAT_MEDIA_DIR", "/data/media/ai_chat")
# Фото из переписки с поддержкой (support_messages.photo_path,
# api_v1_support.py) — тот же том и тот же способ хранения
# (chat_attachments.py), своя подпапка.
SUPPORT_MEDIA_DIR = os.getenv("SUPPORT_MEDIA_DIR", "/data/media/support")

# Telegram user id that receives the daily stats report + DB backup. Unset disables the job.
ADMIN_ID = int(os.getenv("ADMIN_ID")) if os.getenv("ADMIN_ID") else None


def feedback_available() -> bool:
    """Показывать ли вход в отзыв (кнопка в настройках, кнопка под общей ошибкой).

    Без ADMIN_ID отзыву некуда лететь (handlers.feedback.feedback_message шлёт
    его именно туда) — кнопка в никуда хуже отсутствующей кнопки, тот же
    принцип, что у mcp_available/community_available ниже.
    """
    return ADMIN_ID is not None

# UTC hour (0-23) at which the daily admin report/backup job runs.
# Deployment clock is UTC (see timeutil.py); 7 UTC == 10:00 MSK (UTC+3).
ADMIN_REPORT_HOUR = int(os.getenv("ADMIN_REPORT_HOUR", "7"))

# Часовой пояс админских экранов и отчётов. База пишет время по часам сервера,
# а сервер живёт по UTC — админ живёт по Москве, и «вчера вечером» в отчёте
# должно означать его вчера, а не UTC-шное.
ADMIN_TZ_OFFSET = int(os.getenv("ADMIN_TZ_OFFSET", "3"))

# Второй экземпляр бэкапа — на диске рядом с рабочей базой, а не только
# документом в личке ADMIN_ID (см. admin_tasks._rotate_disk_backup). Если
# админ удалит сообщение, заблокирует бота или ADMIN_ID сменится при
# редеплое, единственная копия не должна пропадать вместе с этим.
BACKUP_KEEP_COUNT = int(os.getenv("BACKUP_KEEP_COUNT", "7"))

# Сколько часов без успешного бэкапа считается тревогой — с запасом сверх
# суток (джоба раз в сутки), чтобы один медленный прогон не поднимал ложную
# тревогу.
BACKUP_STALE_ALERT_HOURS = int(os.getenv("BACKUP_STALE_ALERT_HOURS", "26"))

# С какого возраста бэкапа считаем, что суточное окно пропущено, и делаем копию
# сразу на старте, не дожидаясь следующего ADMIN_REPORT_HOUR. Ровно сутки:
# при живом процессе возраст на любом рестарте лежит в 0–24 часах, так что
# больше суток — это уже точно проехавшее окно, а не нормальная работа.
BACKUP_CATCHUP_HOURS = int(os.getenv("BACKUP_CATCHUP_HOURS", "24"))

# Второй «свой» аккаунт — тот, с которого бот проверяется живьём. Отличается от
# ADMIN_ID только тем, что не получает ночной отчёт: в лимитах (см. ai_limits.py)
# оба ведут себя одинаково.
TEST_USER_ID = int(os.getenv("TEST_USER_ID")) if os.getenv("TEST_USER_ID") else None

# Тревоги админу в Telegram: ошибки из лога, новые сбои iOS, часовые проверки
# (см. ops_alerts.py). Выключатель — на случай, если тревоги зашумят, а
# выкатывать код ради тишины не хочется.
OPS_ALERTS_ENABLED = os.getenv("OPS_ALERTS_ENABLED", "true").lower() not in ("false", "0", "no")

# Адрес пульса для внешнего мониторинга (Healthchecks.io и т.п., см.
# docs/ALERTS.md): процесс дёргает его раз в пять минут, перестал — сервис
# пишет в Telegram, что бот лёг. Пусто — пульса нет.
HEALTHCHECK_PING_URL = os.getenv("HEALTHCHECK_PING_URL", "").strip()


def limit_preview_ids() -> set[int]:
    """Кому дневные лимиты показываются предупреждением, а не запирают дверь.

    Свои аккаунты упираются в потолки первыми — на них же всё и проверяется, — и
    молчаливый отказ «приходи завтра» означал бы, что дальше в этот день бота
    посмотреть нельзя. Но и снимать лимиты насовсем нельзя: тогда не видно, КОГДА
    обычный атлет впервые упёрся, а именно это и нужно знать на посеве.

    Поэтому: первый раз за сутки — предупреждение с кнопкой «Понятно» и текстом,
    который в этот момент увидел бы обычный человек; после нажатия лимит этого
    вида до конца суток пропускает. Исключение одно — жёсткий стоп по деньгам
    (AI_DAILY_COST_HARD_STOP_USD): стоп-кран, который можно проехать, стоп-краном
    не является.
    """
    return {uid for uid in (ADMIN_ID, TEST_USER_ID) if uid is not None}

DEFAULT_UNIT = "kg"

# Часовой пояс нового атлета, пока он сам его не поправил в настройках.
# Аудитория русскоязычная, и Москва (UTC+3) — самая частая точка старта; это
# только дефолт НОВОЙ записи (db.get_or_create_user) — у существующих
# пользователей значение не трогаем: они либо уже выставили свой пояс, либо
# годами жили с прежним дефолтом, и менять его задним числом никто не просил.
DEFAULT_TZ_OFFSET = 3

# Pounds per kilogram — used to convert every stored weight when a user
# switches units, so history stays physically correct instead of just relabeled.
LB_PER_KG = 2.20462

# e1RM formula: "epley" or "brzycki"
DEFAULT_E1RM_FORMULA = os.getenv("E1RM_FORMULA", "epley")

# Hours after which an abandoned active workout triggers a prompt to finish/discard.
STALE_WORKOUT_HOURS = 6

# Забытая тренировка в приложении (workout_autoclose.py): столько минут без
# нового подхода — пуш «Закрыть тренировку?», столько часов — тренировка с
# подходами закрывается сама, концом по последнему подходу.
WORKOUT_REMIND_IDLE_MINUTES = int(os.getenv("WORKOUT_REMIND_IDLE_MINUTES", "90"))
WORKOUT_AUTO_FINISH_IDLE_HOURS = int(os.getenv("WORKOUT_AUTO_FINISH_IDLE_HOURS", "4"))

# Number of recent exercises to show first when picking from a muscle group.
# One button per row (the name needs reading, unlike the history list's dates),
# so this doubles as the picker's page length — 12 meant 15 rows of keyboard
# once paging/new-exercise/back are added.
RECENT_EXERCISES_LIMIT = 8

# Технический потолок имени упражнения (и группы мышц) — /v1, копия, визитка,
# инструменты тренера. Был 60, но настоящие имена чужих трекеров длиннее: у
# Lyfta «Cable Standing Reverse Grip One Arm Overhead Tricep Extension» — 61, и
# импорт отбрасывал такие строки, а заведённое импортом упражнение потом нельзя
# было ни скопировать, ни сохранить в приложении под тем же именем. Импорт имён
# не режет и не отбрасывает вовсе (решение владельца) — этот потолок он не
# проверяет; поэтому он с запасом, чтобы ни одно импортированное имя в него не
# упиралось в других путях.
MAX_EXERCISE_NAME_LENGTH = 200

# A typed name longer than this triggers an "are you sure?" confirmation in the
# bot instead of creating/renaming outright — guards against a stray message
# (typed while the bot happened to be waiting for an exercise name) silently
# becoming an exercise. Not a cap: confirming creates the name as typed.
SUSPICIOUS_EXERCISE_NAME_LENGTH = 60

# Заметка к тренировке/упражнению в боте — одно сообщение Telegram, а оно не
# длиннее 4096 символов. У REST такого естественного потолка нет, поэтому он
# ставится явно тем же числом: без него /v1 принимал заметку любой длины (до
# потолка тела запроса), и она потом не влезала ни в одну карточку бота.
MAX_WORKOUT_NOTE_LENGTH = 4096

# Описание упражнения уезжает в подпись к фото, а у подписи лимит Telegram — 1024
# символа, а не 4096, как у сообщения. Остаток от 1024 забирают имя, группа,
# оснастка, дата и HTML-разметка, поэтому у самого описания бюджет меньше.
# Проверять его надо на вводе: раньше не проверяли нигде, и карточка упражнения с
# фото после длинного описания падала при каждом открытии.
MAX_EXERCISE_DESCRIPTION_LENGTH = 700

# Сколько тренировочных дней человек может держать во всех своих программах
# суммарно. Константа живёт здесь, а не в ai_trainer.py, где была раньше: потолок
# не имеет отношения к AI, а пока он лежал там, его соблюдал один AI-тренер —
# каталог, импорт и «сохранить из тренировки» шли мимо, и AI-путь начинал
# отказывать по сумме, которую сам не набирал. См. db.routine_budget, который
# зовут все двери создания дней.
#
# Почему 500, а не тридцать: технической причины у потолка нет — упереться в него
# мешает только свалка в списке программ, а это дело самого человека. Прежние
# тридцать не были обоснованы ничем и резали живые сценарии (мезоцикл на год —
# это уже полсотни дней). 500 выбрано как число, недостижимое в реальном
# использовании, но всё ещё конечное: зациклившийся импорт или клиент в цикле
# упрётся в него и не забьёт базу.
MAX_ROUTINES_PER_USER = 500

# Сколько сохранённых программ AI-тренер перечисляет модели за раз
# (ai_trainer.get_saved_programs). Список дешёвый — имя, вид, счётчики, — но при
# потолке в 500 дней он и сам по себе становится заметным куском КАЖДОГО
# обращения к модели, включая вопрос про белок. Пятьдесят: это уже вдесятеро
# больше, чем у реального человека в работе, а сверху списка стоят программы, по
# которым он тренировался последними, — нужная почти всегда в первых строках.
# Если не влезло — модели про это прямо говорят (truncated_programs), и состав
# она в любом случае запрашивает по точному имени, а не по этому списку.
AI_SAVED_PROGRAMS_LIMIT = 50

# Названия программ и дней, которые вводит пользователь. Тот же потолок, по
# которому AI-тренер режет предложенные им имена: длинное имя едет в подпись
# кнопки списка программ и разносит вёрстку экрана, с которого его только и
# можно переименовать обратно.
MAX_PROGRAM_NAME_LENGTH = 48

# Engagement pushes (streaks, skip reminders, plateau nudges, weekly digest — see
# PUSH_IDEAS.md). On by default; set ENGAGEMENT_ENABLED=false in the environment
# to silence the daily job entirely without touching per-user opt-outs.
ENGAGEMENT_ENABLED = os.getenv("ENGAGEMENT_ENABLED", "true").lower() == "true"

# Разовые релизные рассылки (announcements.py) — отдельный тумблер от
# ежедневных пушей: тот выключает реакцию на сигналы в дневнике, а этот —
# анонс новой фичи, который уходит один раз всем. Выключать имеет смысл на
# тестовом развороте, чтобы копия базы не разослала релиз повторно.
ANNOUNCEMENTS_ENABLED = os.getenv("ANNOUNCEMENTS_ENABLED", "true").lower() == "true"

# Донат «Поддержать проект» (см. handlers/donate.py, MONETIZATION.md п.4) —
# обычный invoice в XTR без выдачи чего-либо взамен и без связи с монетизацией
# AI-тренера (PR #386): лимиты не трогает, запускается независимо и раньше.
# Выключатель прячет кнопку в главном меню и гасит устаревшие callback'и —
# на случай тестового окружения или если донат решат временно снять.
DONATIONS_ENABLED = os.getenv("DONATIONS_ENABLED", "true").lower() == "true"

# Пресеты на экране доната, в звёздах — решение записано в MONETIZATION.md.
DONATE_PRESETS_STARS: tuple[int, ...] = (50, 150, 500)

# Local hour (0-23) at which the daily engagement job evaluates and sends pushes.
# Час местный, и он применяется только к тем, у кого часовой пояс известен: кто
# пояс не выставлял, получает пуш в час, безопасный для всех поясов аудитории
# (см. engagement.should_send_now — там же почему). Ночное значение здесь ничего
# не разбудит: тихие часы в engagement стоят поверх этой настройки.
ENGAGEMENT_HOUR = int(os.getenv("ENGAGEMENT_HOUR", "19"))

# «Итоги недели» — свой час, утро понедельника по местному: дайджест про
# прошлую неделю целиком (пн–вс), а не про неделю, которая ещё идёт. Раньше он
# уходил в воскресенье в ENGAGEMENT_HOUR — до того, как атлет успевал сходить в
# зал в последний день недели. Остальные пуши остаются в ENGAGEMENT_HOUR. Те же
# правила, что у ENGAGEMENT_HOUR: час местный только при известном поясе, тихие
# часы поверх (engagement.should_send_now, engagement.digest_due_now).
WEEKLY_DIGEST_HOUR = int(os.getenv("WEEKLY_DIGEST_HOUR", "9"))

# Пуш «Как тебе дневник?» (engagement.feedback_push_due) — только iOS, ведёт в
# переписку с поддержкой. Первый — не раньше FEEDBACK_PUSH_DELAY_HOURS после
# первой законченной тренировки: свежее впечатление, но не в ту же минуту, пока
# человек ещё в раздевалке. Дальше — не чаще раза в FEEDBACK_PUSH_INTERVAL_DAYS
# и только тем, кто за это время тренировался.
FEEDBACK_PUSH_DELAY_HOURS = 3
FEEDBACK_PUSH_INTERVAL_DAYS = 60
# Реплика в поддержку в течение стольких дней после пуша считается ответом на
# него (событие feedback_push_replied) — засчитывается только первая.
FEEDBACK_PUSH_REPLY_WINDOW_DAYS = 7
# Запуск пуша для тех, кто тренировался ДО него. До этой метки (naive UTC) пуш
# не уходит никому. Тем, у кого первая тренировка была раньше метки, первый
# вопрос уходит сразу с неё (12:00 по Москве), а не в вечернее окно, — любой
# не тихий час по местному. Новички после запуска живут по обычным правилам.
FEEDBACK_PUSH_LAUNCH_UTC = dt.datetime(2026, 10, 15, 9, 0)

# Use an AI-generated personalized weekly digest (Monday morning, about last
# week) in place of the static rotation text, when the AI trainer is configured. Falls back to static copy on
# any failure. Set =false to always use the static digest.
AI_WEEKLY_DIGEST_ENABLED = os.getenv("AI_WEEKLY_DIGEST_ENABLED", "true").lower() == "true"




# Согласие на передачу данных стороннему AI в приложении (App Store 5.1.2(i),
# колонка users.ai_consent_at, см. api_v1_ai._require_ai_consent). Выключено по
# умолчанию, потому что уже выпущенные сборки (1.0 (3)/(4)) о согласии не знают:
# включи сейчас — и тренер у них молча превратится в 403, а обновить приложение
# человек может и не успеть. Сборки, которые лист показывают, сами говорят об
# этом заголовком AI_CONSENT_CLIENT_HEADER — для них проверка работает всегда,
# независимо от флага. Включать, когда старых сборок в сторе не останется.
AI_CONSENT_REQUIRED = os.getenv("AI_CONSENT_REQUIRED", "false").lower() == "true"
AI_CONSENT_CLIENT_HEADER = "X-AI-Consent-Flow"

# Hard ceiling on a single model call. The OpenAI SDK defaults to 600s, which
# is not a timeout so much as an abandonment: a hung request leaves the user
# watching "🤔 думаю…" for ten minutes, and the placeholder animation keeps
# cycling the whole time, so it doesn't even look broken.
AI_REQUEST_TIMEOUT_SECONDS = float(os.getenv("AI_REQUEST_TIMEOUT_SECONDS", "90"))

# Потолок на ВЕСЬ ответ, а не на один вызов. Один вопрос — это до
# MAX_TOOL_ROUNDS+1 обращений к модели, у каждого свои 90 секунд, плюс живой
# поиск со своим таймаутом: арифметика разрешает молчать десять минут, и живой
# прогон это поймал — placeholder крутился, ответа не было, человек ушёл.
# Отдельный дедлайн на весь ход превращает бесконечное молчание в честное
# «не смог» с кнопками. Щедрый нарочно: сборка программы с поиском реально
# бывает долгой, и убивать её на 90 секундах нельзя.
AI_TOTAL_ANSWER_SECONDS = float(os.getenv("AI_TOTAL_ANSWER_SECONDS", "300"))

# Сколько на деплое ждём, пока идущие ходы AI-тренера договорят, прежде чем
# закрыть базу (shutdown_drain.py). Обязано укладываться в `kill_timeout` из
# fly.toml вместе с shutdown_drain.HTTP_STOP_SECONDS и закрытием базы: Fly
# по его истечении добивает процесс SIGKILL, и тогда не сохранится ничего.
# Обычный ход — 10–90 с; самые длинные (сборка программы с поиском) не
# дождёмся всё равно, держать из-за них деплой минутами незачем.
SHUTDOWN_AI_GRACE_SECONDS = float(os.getenv("SHUTDOWN_AI_GRACE_SECONDS", "45"))

# Как часто накопленный текст ответа уходит в черновик во время стриминга
# (см. ai_trainer._completion_round). Не на каждый токен: каждый флаш — это
# запрос sendMessageDraft, а у Telegram свои лимиты на частоту. Мельче шаг —
# живее «печать», но больше запросов; упрёмся в лимит — стриминг молча
# выключится до конца ответа, и текст приедет одним куском.
# В env, чтобы подбирать на живых ответах без релиза.
AI_STREAM_FLUSH_SECONDS = float(os.getenv("AI_STREAM_FLUSH_SECONDS", "0.6"))

# Как часто черновик реально ПЕРЕРИСОВЫВАЕТСЯ на экране. Отдельно от
# AI_STREAM_FLUSH_SECONDS, хотя раньше это было одно значение: копить текст
# почаще дёшево и полезно, а вот перерисовывать пузырь почаще — то, от чего
# рябит в глазах. За 0.6с быстрая модель успевает выдать несколько строк, и
# каждая перерисовка меняла пол-пузыря — на глаз это не «печать», а мигание.
# Отдаём глазу время дочитать до того, как текст поедет дальше.
AI_DRAFT_INTERVAL_SECONDS = float(os.getenv("AI_DRAFT_INTERVAL_SECONDS", "1.5"))

# Отдельный потолок для шага живого поиска — он живёт по другим часам, чем
# обычный запрос к модели: web_search действительно лазает по сети, и у
# прежнего провайдера полутора минут ему регулярно не хватало (DEADLINE_EXCEEDED
# на 90с общего AI_REQUEST_TIMEOUT_SECONDS). Обрыв тут — худший из исходов:
# ждали всё это время И остались без находок, а следом ещё ждём основной ответ.
# Раз уж решили искать — доводим до конца; сэкономить время можно только не
# начиная (за это отвечает гейт _gate_verdict).
AI_SEARCH_TIMEOUT_SECONDS = float(os.getenv("AI_SEARCH_TIMEOUT_SECONDS", "180"))

# Per-user daily cap on AI-trainer questions answered with live web search.
# Guards against runaway search cost; once hit, the AI trainer still answers
# normally (own tools only, no live search) until the next day.
#
# ПЯТЬ. Цифра подбиралась на прежнем провайдере (xAI multi-agent), где живой
# поиск стоил около $0.23 за вопрос. На OpenAI web_search — $0.01 за вызов
# инструмента сверх токенов (OPENAI_WEB_SEARCH_USD_PER_CALL), а токены Luna в
# 20 раз дешевле, так что вопрос с поиском — порядка цента-двух. Поднимать
# можно после живых замеров на Luna (LLM_COSTS.md), не на глаз.
AI_SEARCH_DAILY_LIMIT = int(os.getenv("AI_SEARCH_DAILY_LIMIT", "5"))

# Тот же потолок, но на ВСЕХ пользователей за сутки (по UTC — счёт от провайдера
# живёт по UTC, а не по местному времени атлета).
#
# Личный лимит не защищает от роста аудитории: он умножается на число людей.
# Десять активных атлетов по пять поисков — это пятьдесят поисков, около $10 за
# день, и ни одного сигнала до счёта в конце месяца. Глобальный потолок — единственное
# место, где расход перестаёт зависеть от того, сколько людей пришло.
#
# Десять — это примерно $2 в день в худшем случае. Держим сознательно ниже
# суммы личных квот: упереться в него должно быть событием, которое видно в
# логе, а не нормой. Поднимать — вместе с общим кэшем находок поиска
# (LLM_COSTS.md, идея 1): он делает второй одинаковый вопрос бесплатным, и тогда
# тот же потолок начинает пропускать заметно больше людей.
AI_SEARCH_GLOBAL_DAILY_LIMIT = int(os.getenv("AI_SEARCH_GLOBAL_DAILY_LIMIT", "10"))

# Soft per-user daily cap on AI-trainer questions overall (any kind). Guards
# against a single user running up unbounded model cost; when hit, the trainer
# politely defers until the next day.
#
# ДВАДЦАТЬ, а не пятьдесят. Пятьдесят стояло, пока людей было двое: потолок,
# который никто не задевал, и цену дня определял не он. На посеве (см. GROWTH.md)
# считать надо иначе — не «сколько не жалко одному», а «на сколько умножится»:
# полсотни вопросов это $0.75–2.50 с человека за день, и сотня пришедших
# превращает их в трёхзначную сумму. Двадцать вопросов — это всё ещё длинный
# разговор с тренером, до которого доходят единицы.
AI_QUESTION_DAILY_LIMIT = int(os.getenv("AI_QUESTION_DAILY_LIMIT", "20"))

# OpenAI — единственный провайдер текста AI-тренера (и расшифровки голоса).
# Без ключа раздел тренера отвечает подсказкой, голос — просьбой написать текстом.
OPENAI_API_KEY = os.getenv("OPENAI_API_KEY", "")
OPENAI_TRANSCRIBE_MODEL = os.getenv("OPENAI_TRANSCRIBE_MODEL", "gpt-4o-mini-transcribe")

# --- Модель тренера: OpenAI GPT-6 Luna --------------------------------------
#
# Все текстовые вызовы тренера (ai_trainer.luna_backend): главный цикл через
# Responses API, короткие шаги — chat/completions. Выбора модели больше нет
# (переключатель «Модель тренера», users.ai_model, /v1/ai/model, /aimodel —
# сняты; колонка в базе осталась, её никто не читает).
#
# Сменил id — допиши его строку в LLM_PRICES_USD_PER_1K и
# CACHED_INPUT_PRICE_MULTIPLIER_BY_MODEL, иначе цена пойдёт по
# пессимистичному дефолту.
OPENAI_CHAT_MODEL = os.getenv("OPENAI_CHAT_MODEL", "gpt-6-luna")
OPENAI_BASE_URL = os.getenv("OPENAI_BASE_URL", "https://api.openai.com/v1")
# Живой поиск — Responses API со встроенным web_search. По умолчанию та же
# модель, что отвечает.
OPENAI_SEARCH_MODEL = os.getenv("OPENAI_SEARCH_MODEL", "") or OPENAI_CHAT_MODEL
# Фото в вопросе тренеру и в разборе поста (ai_trainer.vision_backend) — одна
# точка. По умолчанию та же Luna: по сторонним каталогам моделей она принимает
# картинки на вход (официальная страница модели не сверена — см. LLM_COSTS.md);
# окажется, что нет или хуже нужного, — сюда ставится модель OpenAI со зрением,
# без правок кода. Картинки OpenAI биллит входными токенами — они уже в usage.
OPENAI_VISION_MODEL = os.getenv("OPENAI_VISION_MODEL", "") or OPENAI_CHAT_MODEL
# Картиночная модель и её параметры. Модель — та, на которой владелец гонял
# пробы в Playground 8.12.2026; качество medium, сетка — портретом (кадр
# 512×768, как у селфи). input_fidelity по умолчанию не шлём: модель из
# конфига его не принимает (400 invalid_input_fidelity_model на любое
# значение). Задать — только для модели, которая его знает (gpt-image-1).
OPENAI_IMAGE_MODEL = os.getenv("OPENAI_IMAGE_MODEL", "gpt-image-2.5-sunburst")
OPENAI_IMAGE_QUALITY = os.getenv("OPENAI_IMAGE_QUALITY", "medium")
OPENAI_IMAGE_SIZE = os.getenv("OPENAI_IMAGE_SIZE", "1024x1536")
OPENAI_IMAGE_INPUT_FIDELITY = os.getenv("OPENAI_IMAGE_INPUT_FIDELITY", "")
# Кэш картинок «Ты через год» для готовых героев и рисунка (`future_cache`):
# фото атлета туда не попадает. Уборка — то, что не читали столько дней.
FUTURE_CACHE_DIR = os.getenv("FUTURE_CACHE_DIR", "/data/media/future_cache")
FUTURE_CACHE_RETENTION_DAYS = int(os.getenv("FUTURE_CACHE_RETENTION_DAYS", "60"))
# История «Ты через год» (`future_history`): сетка героя или рисунка — своей
# копией на генерацию (`<id>.img` и миниатюра), чтобы уборка кэша её не
# снесла. Фото атлета и картинка по нему сюда не попадают никогда — у
# генерации по фото в истории только анкета и прогноз числами.
FUTURE_HISTORY_DIR = os.getenv("FUTURE_HISTORY_DIR", "/data/media/future_history")
FUTURE_HISTORY_LIMIT = 50
# Главный ответ с инструментами — medium (см. ниже). Быстрые шаги (гейт,
# комментарий, дайджест, разбор поста, сводка тренера, импорт) — none:
# размышления у OpenAI съедают тот же max_completion_tokens, что и ответ, — на
# наших потолках в 500–900 токенов размышление могло бы оставить ответ пустым.
# Порог long context у GPT-6 Luna, где ставки удваиваются (см. строку цены в
# LLM_PRICES_USD_PER_1K). СВЕРИТЬ: на странице прайса порог не нашли, число —
# заглушка. Наши запросы держатся в 30–50 тысячах, поэтому считаем по короткой
# ступени; вызов длиннее порога только пишет предупреждение в лог
# (ai_trainer._log_llm_cost) — тогда расчёт занижает.
OPENAI_LONG_CONTEXT_TOKENS = int(os.getenv("OPENAI_LONG_CONTEXT_TOKENS", "200000"))
# Главный цикл — medium (решение владельца, 2026-10-15). low: Luna смешивала
# подходы разного веса и сочиняла «застой» по сырому списку. high пробовали в
# тот же день: качество на прогоне сравнения не выросло, а тишина перед
# программой выросла с ~51 до ~95 с, замена упражнения — с 12 до 73 с. Запас под
# размышления — ai_trainer._reasoning_headroom. Цикл идёт через Responses API
# (ai_trainer._responses_round), потому что в /v1/chat/completions gpt-6-luna не принимает инструменты вместе
# с reasoning_effort (400 «Function tools with reasoning_effort are not
# supported … use /v1/responses or set reasoning_effort to 'none'»). Тем же
# значением рассуждает и живой поиск (тоже Responses). Quick-вызовы без
# инструментов остаются на chat/completions с none (см. выше).
OPENAI_REASONING_EFFORT = os.getenv("OPENAI_REASONING_EFFORT", "medium")
OPENAI_QUICK_REASONING_EFFORT = os.getenv("OPENAI_QUICK_REASONING_EFFORT", "none")
# Суточный разбор лога действий для админа (ai_trainer.behaviour_digest) — на
# старшей модели OpenAI, а не на модели тренера: вызов раз в сутки, без
# пользователя и без инструментов, поэтому chat/completions с reasoning_effort.
# medium — анализ, а не быстрый шаг. Ошибка или пустой ответ — разбор пишет
# модель тренера (Luna) с предупреждением в логе, а не пропадает молча. Сменил id — допиши
# его строку в LLM_PRICES_USD_PER_1K и CACHED_INPUT_PRICE_MULTIPLIER_BY_MODEL.
OPENAI_ADMIN_DIGEST_MODEL = os.getenv("OPENAI_ADMIN_DIGEST_MODEL", "gpt-6.2-sol")
OPENAI_ADMIN_DIGEST_REASONING_EFFORT = os.getenv("OPENAI_ADMIN_DIGEST_REASONING_EFFORT", "medium")
# Админская /data (admin_data_ask) — та же старшая модель, что у разбора: SQL по
# схеме базы пишет точнее Luna (владелец: «поставим на data модель поумнее»).
# Только админ, HARD-стоп по деньгам держит. Сбой старшей — ответ Luna.
OPENAI_ADMIN_DATA_MODEL = os.getenv("OPENAI_ADMIN_DATA_MODEL", "") or OPENAI_ADMIN_DIGEST_MODEL


# --- Разбор техники по видео (Novita, Qwen3-VL — см. video_analysis.py) ------
#
# Кадры смотрит отдельная VL-модель на Novita, а говорит про них по-прежнему
# тренер (ai_trainer.ask, параметр video_context) — один персонаж на весь продукт.
#
# Novita OpenAI-совместима, поэтому третьего SDK не завелось: тот же пакет
# openai, только другой base_url. Ключ отдельный от OPENAI_API_KEY.
# Без ключа раздел просто не показывается, как и голосовой ввод без OPENAI_API_KEY.
NOVITA_API_KEY = os.getenv("NOVITA_API_KEY", "")
# С /v1 на конце — именно этот путь в curl-примере Novita
# (api.novita.ai/openai/v1/chat/completions), а SDK дописывает к base_url только
# /chat/completions. Без /v1 запрос ушёл бы мимо эндпоинта.
NOVITA_BASE_URL = os.getenv("NOVITA_BASE_URL", "https://api.novita.ai/openai/v1")
# Thinking-вариант, а не instruct: на кривой становой instruct молча проставлял
# «норма» учебными фразами («гриф идёт вверх вертикально вдоль голеней») — то
# есть пересказывал правило вместо осмотра. Разбор техники по кадрам это работа
# на внимание, и цепочка рассуждений тут окупается: втрое дороже по входу и
# вчетверо по выходу (см. LLM_PRICES_USD_PER_1K), но альтернатива — тренер,
# хвалящий круглую спину, и это дороже любых токенов.
#
# 9 октября 2026 Novita сняла `qwen/qwen3-vl-235b-a22b-thinking` — каждый вызов
# получал 404 MODEL_NOT_FOUND, разбор видео лёг целиком. Замена — Qwen3.5
# 122B-A10B: нативная VL (текст, картинки, видео), по зрению Novita ставит её
# выше VL-235B, и она тоже думает перед ответом (рассуждение снимает
# video_analysis._strip_reasoning).
#
# 12 декабря 2026 — Qwen4-Max (владелец: «давай её» после отката Astra, та
# смотрела хорошо, но ~$0.17 за ролик). Флагман Qwen4, нативное зрение с видео
# на входе, $1.41/$4.24 за 1M — ролик выходит около цента. Qwen3.5 остаётся
# первым запасным.
#
# В тот же день назад: первый же живой ролик Qwen4-Max прорассуждал все 8000
# токенов потолка (reasoning=8000), JSON не напечатал, разбор ушёл в запасной
# путь кадрами, человек ждал 129 с.
# Чинится выключенным рассуждением (NOVITA_VIDEO_MODEL_EXTRA ниже) и цепочкой,
# которая на пустом ответе или 400 идёт к следующей модели: Qwen4-Max →
# Qwen3.8 Flash (тоже без рассуждения, $0.15/$0.47) → Qwen3.5 (как было).
#
# Живой ролик после выкатки: Qwen4-Max без рассуждения — 18 с, $0.015, разбор
# точный (жим: три повтора, касание, локти 90°). Но без рассуждения жалко
# (владелец: «го попробуем флеш катнуть основной, но с думаньем»): основная —
# Qwen3.8 Flash С рассуждением, $0.15/$0.47, 6B активных, быстрая; не уложится
# в потолок или ответит не JSON — дальше Qwen4-Max без рассуждения, потом Qwen3.5.
#
# 13.12 вечером назад на Qwen4-Max без рассуждения: Flash с рассуждением на
# живых роликах не укладывалась в 75 с (рассуждение — тысячи токенов по ~9 мс,
# Flash «быстрая» ценой, а не скоростью токена), разбор уходил в кадры и шёл
# 105–110 с. Max без рассуждения — ~18 с и ~$0.015, разбор жима был точный.
NOVITA_VIDEO_MODEL = os.getenv("NOVITA_VIDEO_MODEL", "qwen/qwen4-max")
# Если и основную модель снимут — разбор не ложится, а идёт к следующей из
# списка (только на 404 «модели нет», не на любой ошибке; см.
# video_analysis.analyze). Через запятую в переменной окружения.
NOVITA_VIDEO_FALLBACK_MODELS = [
    m.strip()
    for m in os.getenv(
        "NOVITA_VIDEO_FALLBACK_MODELS",
        "qwen/qwen3.8-flash,qwen/qwen3.5-122b-a10b,qwen/qwen3.6-27b",
    ).split(",")
    if m.strip()
]

# Назад к 0.2, и на этот раз с замером, а не по общей рекомендации.
#
# 0.6 стояла потому, что Qwen советует такую для thinking-режима, а низкая
# температура вроде бы гнала модель в самый безопасный ответ («отклонений нет»).
# Живые прогоны это опровергли: разброс работает в ОБЕ стороны и превращает
# разбор в монетку. Один и тот же ролик приседа на одном и том же коде дал
# противоположные вердикты по каждому пункту:
#
#   прогон А: 4 отклонения (колени внутрь, глубина, порядок, повторы плывут)
#             reasoning=3139, completion=4504 — и находки были ВЕРНЫЕ
#   прогон Б: 0 отклонений, «колени над носками», «глубина до параллели»
#             reasoning=1166, completion=1810
#
# Видно и механику: когда модель уходила в длинное рассуждение — находила, когда
# сваливалась в короткое — подтверждала всё нормой. Температура и решала, куда
# она свалится. Для разбора техники это работа репортёрская, а не
# сочинительская, и цена ошибки несимметрична: пропущенный косяк тренер читает
# как «техника в порядке».
VIDEO_ANALYSIS_TEMPERATURE = float(os.getenv("VIDEO_ANALYSIS_TEMPERATURE", "0.2"))

# Сколько разборов видео в день на человека. Дороже обычного вопроса не сильно,
# но заливать ролики можно быстрее, чем печатать вопросы, — и каждый ролик ещё и
# качается из Telegram. Считается по календарному дню пользователя, как и
# остальные квоты (db._quota_day).
AI_VIDEO_DAILY_LIMIT = int(os.getenv("AI_VIDEO_DAILY_LIMIT", "10"))

# Тридцать секунд — подход целиком даже с подходом к снаряду и паузами между
# повторами. Двадцати боялись зря: живой прогон показал, что разбор ролика стоит
# $0.0026, то есть 3% чека — остальное берёт основная модель, когда озвучивает
# наблюдения. Токены у видео растут пропорционально длине, но с такой ставки
# лишние десять секунд стоят десятые доли цента.
#
# Выше поднимать нельзя, и причина не в деньгах — в разрешении. Раньше здесь
# было написано, что длинное видео «сэмплируется реже»; по исходникам Qwen3-VL
# (qwen-vl-utils/vision_process.py и Qwen3VLVideoProcessor в transformers) это
# неверно и мягче правды. Частота кадров фиксированная, FPS = 2.0, то есть
# кадров ровно вдвое больше секунд. А бюджет пикселей у smart_resize в
# видеоветке ОБЩИЙ на все кадры сразу: сравнивается T×H×W целиком, и лишние
# кадры давят разрешение каждого. Тридцать секунд — это шестьдесят кадров,
# делящих один бюджет на всех.
#
# Отсюда вывод, который стоит помнить, когда модель «не видит» круглую спину:
# короткий ролик модель видит не только быстрее, но и КРУПНЕЕ.
#
# Замеры на проде это подтвердили с обеих сторон. Тройка становой на ~10 секунд:
# вход 5339 токенов, рассуждение 2256, разбор 97 секунд, $0.027. Четвёрка
# приседа подлиннее: вход 9007, рассуждение 3139, разбор 153 секунды, $0.039.
# И время, и деньги едут за длиной ролика почти линейно, причём время больнее —
# 153 секунды человек ждёт с телефоном в зале.
#
# Двадцать секунд — потолок, за которым для разбора техники ничего не
# добавляется: паттерн виден на трёх повторах, а восьмой не сообщает ничего,
# кроме усталости. Живые ролики в лимит укладываются — разобранные тройка тяги
# и четвёрка приседа заняли 10 и 16 секунд.
#
# Цифра из этой строки подставляется и в подсказку «как снять» (см.
# handlers/ai_trainer), так что менять её надо только здесь.
#
# Кружок (video_note) до минуты обрежется этим же лимитом.
MAX_VIDEO_SECONDS = int(os.getenv("MAX_VIDEO_SECONDS", "20"))

# Потолок Bot API на скачивание файла ботом — 20 МБ, и обойти его можно только
# своим Bot API сервером. Двадцать секунд с телефона это 3–5 МБ, так что лимит
# по длине упирается раньше; этот стоит вторым рубежом от 4K-роликов.
MAX_VIDEO_BYTES = int(os.getenv("MAX_VIDEO_BYTES", str(20 * 1024 * 1024)))

# --- Разбор видео: чьими глазами (video_analysis.analyze) ---
#
# "openai" (по умолчанию): кадры из ролика режем сами (ffmpeg из imageio-ffmpeg,
# video_analysis.extract_frames) и шлём пронумерованной последовательностью с
# метками времени в модель зрения тренера (ai_trainer.vision_backend,
# OPENAI_VISION_MODEL). "novita": прежний путь — ролик целиком в Qwen на Novita
# (провайдер сам выбирает мало кадров низкого разрешения; на жиме лёжа со
# стороны ног это дало «гриф уходит за голову» на учебной дуге). Нет ключа у
# выбранного — берётся другой (config.video_analysis_backend).
VIDEO_ANALYSIS_BACKEND = os.getenv("VIDEO_ANALYSIS_BACKEND", "novita").strip().lower()

# Кадров — пропорционально длине ролика, а не фиксированное число: на 3-секундном
# повторе 16 кадров — это каждые 0.2 с, а на 20-секундной пятёрке — один кадр на
# пол-повтора, и нижняя точка проскакивает. 2 кадра в секунду ловят и верх, и
# касание в обычном темпе (повтор 2–3 с). Пол — чтобы короткий клип всё же
# давал верх и низ; потолок — от MAX_VIDEO_SECONDS, длиннее ролик всё равно не
# принимаем, а если приехал длиннее — кадры растягиваются на весь ролик.
VIDEO_FRAMES_PER_SECOND = float(os.getenv("VIDEO_FRAMES_PER_SECOND", "2"))
VIDEO_FRAMES_MIN = int(os.getenv("VIDEO_FRAMES_MIN", "6"))
VIDEO_FRAMES_MAX = int(
    os.getenv("VIDEO_FRAMES_MAX", "") or max(VIDEO_FRAMES_MIN, round(MAX_VIDEO_SECONDS * VIDEO_FRAMES_PER_SECOND))
)
# Размер кадра: вписывается в 768×512 (портретный — в 512×768), не растягивая
# мелкие ролики. Ровно две плитки 512 у модели зрения на detail=high, то есть
# ~425 токенов на кадр, — а гриф в таком кадре ~10–15 px, видно и касание, и
# положение над плечами. detail=low (одна картинка 512×512 за 85 токенов) сжимает
# кадр 16:9 до ~512×288: гриф в 5–6 px и JPEG-каша вокруг — то самое «не понял,
# где гриф», из-за которого и меняем глаза. Экономия там ~5 раз на копейках.
VIDEO_FRAME_LONG_SIDE = int(os.getenv("VIDEO_FRAME_LONG_SIDE", "768"))
VIDEO_FRAME_SHORT_SIDE = int(os.getenv("VIDEO_FRAME_SHORT_SIDE", "512"))
# -q:v у ffmpeg-mjpeg: 2 — лучшее, 31 — худшее; 5 — примерно quality 80.
VIDEO_FRAME_JPEG_QSCALE = int(os.getenv("VIDEO_FRAME_JPEG_QSCALE", "5"))
VIDEO_FRAME_DETAIL = os.getenv("VIDEO_FRAME_DETAIL", "high")
# Пространственная работа (где гриф относительно плеч по кадрам, какой повтор
# какой) — не «быстрый» вызов: effort none здесь отвечал бы без рассуждения.
VIDEO_ANALYSIS_REASONING_EFFORT = os.getenv("VIDEO_ANALYSIS_REASONING_EFFORT", "medium")
# Сколько независимых разборов одного ролика (каждый — на своём наборе кадров,
# сдвинутом на долю шага; параллельно, так что по времени это один вызов).
# Отклонение доходит до тренера, только если его отметили ВСЕ голоса: живой
# провал — «первый повтор ниже второго» на двух одинаковых повторах жима —
# был артефактом конкретных кадров. Каждый голос оплачивается, квота видео — одна.
VIDEO_ANALYSIS_VOTES = max(1, int(os.getenv("VIDEO_ANALYSIS_VOTES", "2")))

# Общий потолок на тело HTTP-запроса `/v1` (см. body_limit.py) — до чтения,
# ASGI-мидлварь поверх всего приложения (и `/v1`, и MCP на том же порту, см.
# mcp_server.build_app). Раньше потолка не было вовсе ни на одном уровне
# (Starlette/uvicorn его не ставят сами, amvera.yaml тоже) — а декодирование
# base64-вложений (`api_v1_common.decode_data_url`) шло до всех проверок
# MAX_IMAGE_BYTES/MAX_VIDEO_BYTES/MAX_VOICE_BYTES/MAX_CSV_BYTES, то есть
# заведомо огромное тело всё равно целиком оседало в памяти одного процесса,
# который держит и бота, и весь `/v1` (см. amvera.yaml, там же — что на linux
# у Amvera один процесс).
#
# Число — ниже, а не выше потолка Amvera: ingress уже сам отвечает пустым
# 413 примерно на ~20 МБ тела (наблюдение на живом проде), так что если наш
# лимит поставить ВЫШЕ, честный ответ приложения всё равно не долетит — до
# него тело обрежет прокси, и клиент получит глухой пустой 413 вместо
# {"error": "payload_too_large", ...}. 19 МБ — с запасом ниже этой границы, и
# при этом больше самого крупного реального вложения, которое действительно
# долетает целиком: фото (MAX_IMAGE_BYTES=10 МБ раскодированных, ~13.3 МБ
# base64 в JSON) — крупнейший практический случай. Голос/видео/CSV
# (MAX_VOICE_BYTES/MAX_VIDEO_BYTES/MAX_CSV_BYTES=20 МБ раскодированных) на
# base64 уже дают ~27 МБ тела и упираются в потолок Amvera независимо от
# этого числа — это не новая проблема этого лимита, а старая, той же
# природы, что и раньше (см. упоминание пустого 413 от ingress в докстринге
# api_v1_feedback.py про фото к отзыву).
MAX_REQUEST_BODY_BYTES = int(os.getenv("MAX_REQUEST_BODY_BYTES", str(19 * 1024 * 1024)))

# Модель отдаёт структуру для другой модели, а не простыню для чтения, поэтому
# потолок низкий. В живом прогоне «оцени технику» без структуры выходило ~1500
# токенов и ехало сорок секунд — столько нам не нужно.
#
# Но и 1200 стало мало, когда шаг 1 превратился в семь обязательных контрольных
# точек (video_analysis.CHECKPOINTS): на каждую нужно описание увиденного, и это
# одна только первая половина ответа. Обрыв по потолку тут дороже лишних токенов
# — оборванный JSON не парсится, и разбор целиком уходит в None, то есть человек
# получает «не смог разобрать» вместо разбора.
# На thinking-модели этот потолок делится между рассуждением и ответом: сначала
# модель тратит токены на цепочку, и только потом печатает JSON. Оставь 2200 —
# и на длинном рассуждении JSON оборвётся на середине, не распарсится, и разбор
# уйдёт в None, то есть человек получит «не смог разобрать» вместо разбора.
# Восемь тысяч при Max Output 32K у модели: рассуждению есть где развернуться, а
# ответ всё равно короткий. Платим только за реально сгенерированное.
VIDEO_ANALYSIS_MAX_TOKENS = int(os.getenv("VIDEO_ANALYSIS_MAX_TOKENS", "8000"))

# Лишние поля тела запроса к Novita для разбора видео, JSON-объектом — пробовать
# параметры модели без выкатки кода, например выключить рассуждение у Qwen4:
# NOVITA_VIDEO_EXTRA_BODY='{"enable_thinking": false}'. Битый JSON или не объект
# — пусто (и предупреждение в лог), разбор не ложится из-за опечатки в секрете.
def _video_extra_body() -> dict:
    raw = os.getenv("NOVITA_VIDEO_EXTRA_BODY", "").strip()
    if not raw:
        return {}
    try:
        value = json.loads(raw)
    except ValueError:
        value = None
    if not isinstance(value, dict):
        logging.getLogger(__name__).warning("NOVITA_VIDEO_EXTRA_BODY is not a JSON object, ignored")
        return {}
    return value


NOVITA_VIDEO_EXTRA_BODY = _video_extra_body()

# Поля тела запроса по модели. Qwen4-Max и Qwen3.8 Flash думают по умолчанию, и
# на разборе видео Max прорассуждала весь потолок без ответа — рассуждение у
# них выключено (параметр Alibaba enable_thinking). Не примет параметр — 400,
# и цепочка идёт к следующей модели. NOVITA_VIDEO_EXTRA_BODY поверх.
#
# 13.12 вечером: без рассуждения Max на становой дважды выдала «спина круглая»
# и «таз раньше плеч», которых в кадре нет. Владелец: «рассуждения с лимитом в
# пару тысяч токенов». thinking_budget — потолок рассуждения у Qwen (Alibaba):
# дошла до него — рассуждение обрывается и модель печатает ответ, так что
# пустого ответа, как с 8000 токенов 12.12, не будет. Не примет параметр — 400 и
# следующая модель; проигнорирует и уйдёт думать дальше — снимет
# VIDEO_NOVITA_MODEL_SECONDS, и разбор сделает Flash без рассуждения.
NOVITA_VIDEO_MODEL_EXTRA: dict[str, dict] = {
    "qwen/qwen4-max": {"enable_thinking": True, "thinking_budget": 2000},
    "qwen/qwen3.8-flash": {"enable_thinking": False},
}

# Сколько ждём одну модель, если за ней в цепочке есть следующая: не дождались
# — идём к следующей, а не сразу в кадры (13.12: первая модель съедала все
# 75 с цепочки, вторая не получала ни секунды).
# 60, а не 40: рассуждение 2000 токенов у Max — ~30 с (12.12: 8000 за ~130 с) плюс
# сам ответ ~1000 токенов.
VIDEO_NOVITA_MODEL_SECONDS = float(os.getenv("VIDEO_NOVITA_MODEL_SECONDS", "60"))

# Время на всю цепочку моделей Novita: после него следующую модель не
# начинаем, ролик идёт в запасной разбор кадрами (человек стоит в зале и ждёт).
# 90: Max с рассуждением берёт до 60 с, и Flash после неё нужно ~25 с своих.
VIDEO_NOVITA_CHAIN_SECONDS = float(os.getenv("VIDEO_NOVITA_CHAIN_SECONDS", "90"))

# Своё время: разбор видео идёт до основного ответа тренера, и человек всё это
# ждёт. Thinking думает дольше instruct, поэтому три минуты, а не две: обрыв по
# таймауту стоит дороже ожидания — он съедает и деньги за уже сгенерированные
# токены, и сам разбор.
VIDEO_ANALYSIS_TIMEOUT_SECONDS = float(os.getenv("VIDEO_ANALYSIS_TIMEOUT_SECONDS", "180"))

# Строгий JSON-режим провайдера (response_format={"type": "json_object"}).
# ВЫКЛЮЧЕН по умолчанию, и это не осторожность, а прод: Novita отдаёт на него
# 400 INVALID_REQUEST_BODY — «model: qwen/qwen3-vl-235b-a22b-thinking does not
# support feature: structured-outputs». Instruct эту фичу поддерживал, thinking
# нет, и переключение модели молча положило разбор видео целиком: падал КАЖДЫЙ
# вызов, человек получал «Не смог разобрать это видео».
#
# Терять тут нечего: JSON и так вытаскивается из ответа руками
# (video_analysis._strip_reasoning снимает <think>, ```json и болтовню вокруг
# объекта), а промпт требует «строго одним JSON-объектом». Флаг оставлен, чтобы
# включить режим обратно одной переменной, если провайдер и модель его умеют, —
# без выкатки кода.
VIDEO_ANALYSIS_JSON_MODE = os.getenv("VIDEO_ANALYSIS_JSON_MODE", "false").lower() not in (
    "false", "0", "no",
)


# Верхний порог окна истории, которую храним для кэша (см.
# ai_trainer._step_trimmed_history). Меряется тем, что реально уезжает модели
# (элементы Responses с зашифрованным рассуждением).
# Держим целиком то, что уехало модели, включая tool-вызовы и их результаты: кэш
# входа (и у OpenAI, и у прежнего провайдера) живёт ровно на неизменном префиксе,
# и любая переписанная история — промах.
#
# 150 тысяч, а не 60: на 60 обрезка срабатывала уже на втором вопросе подряд
# («34 сообщений → 20»), потому что результаты инструментов идут на килобайты. А
# обрезка — это холодный промах на следующем запросе, и вот его цена по живым
# логам (прежний провайдер, кэш по 15%; у OpenAI доля 10% — вывод тот же):
#
#     холодный первый раунд   25106 токенов (из кэша 128)     $0.050
#     тёплый после него       30272 токенов (из кэша 29696)   $0.011
#
# То есть держать историю ДЛИННЕЕ дешевле, чем обрезать: девяносто восемь
# процентов её уезжает по кэш-ставке, а каждый промах платится целиком.
# Выше поднимать не стоит — у Luna выше порога long context
# (OPENAI_LONG_CONTEXT_TOKENS) все ставки дороже, а 150 тысяч символов это
# примерно сорок тысяч токенов истории поверх шапки: до порога далеко, но
# запас нужен.
AI_WIRE_HISTORY_MAX_CHARS = int(os.getenv("AI_WIRE_HISTORY_MAX_CHARS", "150000"))

# Нижний порог: переступив верхний, окно режется сразу сюда, а не впритык к
# верхнему. Впритык история оставалась у самого лимита, следующий же ход снова
# его переступал, и обрезка — то есть промах по всему запросу — повторялась на
# каждом вопросе (прод: 66214 токенов, из кэша 384, $0.135 за ответ). Ступенька
# в ~43% лимита — это несколько ходов подряд по кэшу до следующего среза.
AI_WIRE_HISTORY_TRIM_TO_CHARS = int(os.getenv("AI_WIRE_HISTORY_TRIM_TO_CHARS", "85000"))

# Сколько ждём сводку выброшенного куска при срезе (quick-вызов). Дольше — срез
# без новой сводки: ход атлета из-за заметки не ждёт.
AI_HISTORY_SUMMARY_TIMEOUT_SECONDS = float(os.getenv("AI_HISTORY_SUMMARY_TIMEOUT_SECONDS", "20"))

# Фото к вопросу тренеру видно и на следующих ходах (ai_trainer.PHOTO_REFS_KEY):
# в истории лежит ссылка, картинка собирается заново под каждый запрос. Снимок
# уходит из вида (пометка ai_trainer.PHOTO_GONE_NOTE) только там, где префикс
# кэша и так переписан, — на срезе ступенькой: тогда уходят фото старше стольких
# вопросов атлета. Отдельный срез ради фото — промах по всей истории, а фото в
# кэше стоит копейки (кэшированный вход — 10%).
AI_PHOTO_VISIBLE_TURNS = int(os.getenv("AI_PHOTO_VISIBLE_TURNS", "4"))
# Потолок фото в виду разом (два альбома по три): переступили — старые уходят
# сразу, даже ценой промаха. Без него разговор без среза копил бы фото вечно.
AI_PHOTO_MAX_VISIBLE = int(os.getenv("AI_PHOTO_MAX_VISIBLE", "6"))


# Сколько символов вопроса показываем дешёвому гейту. Ему нужно понять ТЕМУ, а не
# прочитать задание: вопрос с ответами на опросник программы приезжает на две
# тысячи токенов инструкций, и на таких входах гейт дважды в проде вернул ноль
# выходных токенов — молча съел бюджет и не решил ничего. Плюс это прямая
# экономия: гейт вызывается на каждый вопрос.
AI_GATE_QUESTION_MAX_CHARS = int(os.getenv("AI_GATE_QUESTION_MAX_CHARS", "600"))


def video_analysis_backend() -> Optional[str]:
    """Кто разбирает видео: "openai" | "novita" | None (некому).

    Выбранный VIDEO_ANALYSIS_BACKEND без ключа уступает другому: разбор с
    запасными глазами лучше, чем пропавшая кнопка."""
    have = {"openai": bool(OPENAI_API_KEY), "novita": bool(NOVITA_API_KEY)}
    preferred = VIDEO_ANALYSIS_BACKEND if VIDEO_ANALYSIS_BACKEND in have else "novita"
    if have[preferred]:
        return preferred
    other = "novita" if preferred == "openai" else "openai"
    return other if have[other] else None


def video_frames_fallback_available() -> bool:
    """Есть ли запасной разбор кадрами в модели тренера за основным Qwen."""
    return bool(OPENAI_API_KEY) and bool(NOVITA_API_KEY)


def video_analysis_available() -> bool:
    """Показывать ли разбор видео и принимать ли ролики в чате тренера."""
    return video_analysis_backend() is not None

# --- LLM cost accounting for the daily admin report (see db.cost_events / ---
# admin_tasks.py). ai_trainer.py logs a cost_events row per real chat-completion
# call (model + prompt/completion tokens) and per voice transcription; the
# report prices those against the tables below instead of a flat guess. $/1K
# tokens as (input, output), keyed by the exact model name sent to the API.
# Override without a code change via LLM_PRICES_USD_PER_1K_JSON, e.g.
# '{"gpt-6-luna": [0.0001, 0.0005]}'.
#
# Строки grok-* — ИСТОРИЧЕСКИЕ: xAI больше не вызывается, но cost_events за
# прошлые дни лежат с этими именами моделей, и дневной отчёт / потолок по
# деньгам за те дни должен считать их по своей ставке, а не по дефолтной.
# Удалять строки нельзя, пока в cost_events есть такие записи (90 дней).
LLM_PRICES_USD_PER_1K: dict[str, tuple[float, float]] = {
    # Картиночная модель «Ты через год» (future_you.py). Владелец сверил в
    # Playground: одна генерация (quality medium, 1024×1536, фото на входе) —
    # ~$0.02. Ставки подобраны под это: ~1.8к входа × $2.5/1M + ~1.6к выхода ×
    # $10/1M ≈ $0.02. Поправить без кода — FUTURE_PRICE_IN/OUT_PER_1K.
    OPENAI_IMAGE_MODEL: (
        float(os.getenv("FUTURE_PRICE_IN_PER_1K", "0.0025")),
        float(os.getenv("FUTURE_PRICE_OUT_PER_1K", "0.01")),
    ),
    # xAI — историческая: в коде не вызывается, строки только для старых
    # записей cost_events (см. выше). Ставки — прайс xAI на момент вызовов.
    "grok-4-1-fast": (0.0002, 0.0005),
    "grok-4.20-multi-agent": (0.00125, 0.0025),
    "grok-4.5-latest": (0.002, 0.006),
    "grok-4.3-latest": (0.00125, 0.0025),
    # Novita, разбор видео (video_analysis.py). $0.3/$1.5 за 1M по прайсу модели
    # на novita.ai — здесь в $/1K, как и остальные строки таблицы. Видео на входе
    # тарифицируется теми же входными токенами, отдельной ставки за секунду нет.
    "qwen/qwen3-vl-235b-a22b-instruct": (0.0003, 0.0015),
    # Novita, thinking-вариант той же VL — текущая модель разбора видео.
    # $0.98/$3.95 за 1M по консоли (проверено глазами на novita.ai). Дороже
    # instruct втрое по входу и вчетверо по выходу, и это ещё без учёта того,
    # что reasoning-токены тарифицируются как выход: на рассуждении их уходит
    # больше, чем на сам JSON.
    "qwen/qwen3-vl-235b-a22b-thinking": (0.00098, 0.00395),
    # Novita, Qwen3.5 122B-A10B — модель разбора видео с 9.10.2026.
    # $0.40/$3.20 за 1M по карточке модели на novita.ai.
    "qwen/qwen3.5-122b-a10b": (0.0004, 0.0032),
    # Novita, Qwen3.6 27B — первый запасной вариант. $0.60/$3.60 за 1M.
    "qwen/qwen3.6-27b": (0.0006, 0.0036),
    # Novita, Qwen4 — кандидаты на разбор видео (сравнение — scripts/video_eval.py
    # --novita-models). По карточкам моделей на novita.ai, декабрь 2026:
    # 35B-A3B — $0.057/$0.339 за 1M, Max — $1.413/$4.24 за 1M.
    "qwen/qwen4-35b-a3b": (0.000057, 0.000339),
    "qwen/qwen4-max": (0.001413, 0.00424),
    # Novita, Qwen3.8 Flash — второй в цепочке видео. $0.15/$0.47 за 1M.
    "qwen/qwen3.8-flash": (0.00015, 0.00047),
    # OpenAI GPT-6 Luna — модель тренера (OPENAI_CHAT_MODEL). Официальный прайс OpenAI, Standard, short context, за
    # 1M: вход $0.10, кэшированный вход $0.01 (доля 0.1 — см.
    # CACHED_INPUT_PRICE_MULTIPLIER_BY_MODEL), выход $0.50. Long context дороже
    # ($0.20 / $0.02 / $0.75) — см. OPENAI_LONG_CONTEXT_TOKENS: таблица считает
    # по короткой ступени. Правится без кода — LLM_PRICES_USD_PER_1K_JSON.
    #
    # Запись в кэш OpenAI тоже берёт деньги ($0.125 за 1M, 1.25× входа), но в
    # usage (ни в Chat Completions, ни в Responses) отдельного числа токенов
    # записи нет (есть только cached_tokens — прочитанные), выдумывать поле не
    # стали: записанные токены считаются здесь по обычной ставке входа, то есть
    # занижение — максимум 0.25× от входа первого, холодного запроса.
    # Картинки на входе (фото в вопросе) OpenAI считает входными токенами —
    # они уже в prompt_tokens, отдельной ставки нет.
    "gpt-6-luna": (0.0001, 0.0005),
    # OpenAI GPT-6.1 Sol — суточный разбор лога для админа
    # (OPENAI_ADMIN_DIGEST_MODEL). Официальный прайс OpenAI, Standard, short
    # context, за 1M: вход $2.00, кэшированный вход $0.10 (доля 0.05 — см.
    # CACHED_INPUT_PRICE_MULTIPLIER_BY_MODEL), запись в кэш $2.50 (как у Luna —
    # отдельного числа в usage нет, считается по ставке входа), выход $10.00.
    "gpt-6.1-sol": (0.002, 0.01),
    # GPT-6.2 Sol — преемник 6.1 по той же цене ($2.00 вход, $0.10 кэш, $10.00
    # выход за 1M, Standard, short context). Строку 6.1 не удалять: по ней
    # считаются старые cost_events.
    "gpt-6.2-sol": (0.002, 0.01),
}
try:
    for _model, _price in json.loads(os.getenv("LLM_PRICES_USD_PER_1K_JSON", "{}")).items():
        LLM_PRICES_USD_PER_1K[_model] = (float(_price[0]), float(_price[1]))
except (TypeError, ValueError, IndexError, json.JSONDecodeError):
    pass
# Ставка для модели, которой нет в таблице выше. ПЕССИМИСТИЧНАЯ намеренно — по
# самой дорогой известной строке. Раньше здесь стояли (0.0002, 0.0005), то есть
# ставка самой дешёвой модели (grok-4-1-fast): переключись мы на любую
# новую модель, не добавив её в таблицу, — и лог с дневным отчётом занизили бы
# расход в десять раз, молча. Занижать расход хуже, чем завышать: завышение
# заметно и его идут проверять, занижение выглядит как хорошая новость.
#
# Максимум берём ПОЭЛЕМЕНТНО, а не max() по кортежам: кортежи сравниваются
# лексикографически, и переопределение через LLM_PRICES_USD_PER_1K_JSON могло бы
# подсунуть строку с самым дорогим входом и дешёвым выходом.
DEFAULT_LLM_PRICE_USD_PER_1K: tuple[float, float] = (
    max((p[0] for p in LLM_PRICES_USD_PER_1K.values()), default=0.002),
    max((p[1] for p in LLM_PRICES_USD_PER_1K.values()), default=0.006),
)


# Во сколько раз кэшированный вход дешевле обычного — доля ПО УМОЛЧАНИЮ, для
# моделей без своей строки в CACHED_INPUT_PRICE_MULTIPLIER_BY_MODEL ниже
# (это и исторические grok-*: 0.15 — их прайс, вход $2.00 за 1M, кэш $0.30).
# Живая модель обязана иметь свою строку — тест это стережёт.
#
# За совпавший префикс платим долю цены, и на наших запросах это главная
# экономия: постоянная шапка (системный промпт + схемы инструментов, вместе
# около одиннадцати тысяч токенов) уезжает заново в каждом раунде
# tool-call'ов, и с кэшем стоит копейки вместо трёх полных ставок.
CACHED_INPUT_PRICE_MULTIPLIER = float(os.getenv("CACHED_INPUT_PRICE_MULTIPLIER", "0.15"))

# Доля кэша по моделям. Модели нет в словаре — CACHED_INPUT_PRICE_MULTIPLIER. У GPT-6 Luna кэшированный вход
# $0.01 при $0.10 обычного — ровно 0.1 (официальный прайс OpenAI).
# Правится без кода: CACHED_INPUT_PRICE_MULTIPLIER_BY_MODEL_JSON='{"gpt-6-luna": 0.1}'.
CACHED_INPUT_PRICE_MULTIPLIER_BY_MODEL: dict[str, float] = {
    "gpt-6-luna": 0.1,
    # GPT-6.1 Sol: $0.10 кэшированного при $2.00 обычного входа.
    "gpt-6.1-sol": 0.05,
    "gpt-6.2-sol": 0.05,
}
try:
    for _model, _mult in json.loads(os.getenv("CACHED_INPUT_PRICE_MULTIPLIER_BY_MODEL_JSON", "{}")).items():
        CACHED_INPUT_PRICE_MULTIPLIER_BY_MODEL[_model] = float(_mult)
except (TypeError, ValueError, AttributeError, json.JSONDecodeError):
    pass

# Модели, у которых размышления УЖЕ входят в completion_tokens. Так считает
# OpenAI (reasoning_tokens — часть completion/output_tokens), а xAI (старые
# записи) — нет, там это отдельный тип. Прибавь их сверху для OpenAI — и каждое
# размышление Luna посчиталось бы дважды.
REASONING_INCLUDED_IN_COMPLETION: set[str] = {
    "gpt-6-luna", "gpt-6.1-sol", "gpt-6.2-sol", OPENAI_CHAT_MODEL, OPENAI_SEARCH_MODEL, OPENAI_VISION_MODEL,
    OPENAI_ADMIN_DIGEST_MODEL, OPENAI_ADMIN_DATA_MODEL,
}


def cached_input_multiplier(model: str) -> float:
    """Во сколько раз кэшированный вход этой модели дешевле обычного."""
    return CACHED_INPUT_PRICE_MULTIPLIER_BY_MODEL.get(model, CACHED_INPUT_PRICE_MULTIPLIER)


def call_price_usd(
    model: str,
    prompt_tokens: int,
    completion_tokens: int,
    cached_tokens: int = 0,
    reasoning_tokens: int = 0,
) -> float:
    """Цена одного вызова в долларах по таблице выше.

    Одна формула на два потребителя: дневной отчёт (admin_tasks._llm_cost) и
    строка в логе на каждый вызов (db.log_cost_event). Держать её в двух местах —
    верный способ получить два разных ответа на один вопрос.

    Лог с ценой нужен, чтобы смотреть расход сразу после запроса, а не ждать
    ночного отчёта: цена одного разбора видео или тяжёлого вопроса видна в
    момент, когда её ещё можно связать с тем, что происходило.

    cached_tokens — часть prompt_tokens, приехавшая из кэша провайдера: она
    считается по сниженной ставке модели (cached_input_multiplier), а остаток
    входа — по полной.

    reasoning_tokens — внутренние размышления модели. У OpenAI они уже внутри
    completion_tokens (REASONING_INCLUDED_IN_COMPLETION) и сверху не
    прибавляются; у прежнего провайдера (исторические записи grok-*) это был
    отдельный billable тип — для них прибавляем по ставке выхода.

    Чего эта функция не знает: вызовы серверных инструментов (web_search —
    сверх токенов). В usage их нет, они пишутся отдельными событиями
    server_tool (см. server_tool_price_usd).
    """
    inp, out = LLM_PRICES_USD_PER_1K.get(model, DEFAULT_LLM_PRICE_USD_PER_1K)
    # Больше входа, чем было, из кэша приехать не может — но провайдеру верить на
    # слово тут нельзя: отрицательный «остаток» дал бы отрицательную цену.
    cached = max(0, min(cached_tokens, prompt_tokens))
    fresh = prompt_tokens - cached
    # У OpenAI размышления уже сидят внутри completion_tokens (см.
    # REASONING_INCLUDED_IN_COMPLETION) — сверху их не прибавляем.
    extra_reasoning = 0 if model in REASONING_INCLUDED_IN_COMPLETION else max(0, reasoning_tokens)
    return (
        fresh / 1000 * inp
        + cached / 1000 * inp * cached_input_multiplier(model)
        + (completion_tokens + extra_reasoning) / 1000 * out
    )

# ИСТОРИЧЕСКАЯ ставка: вызовы серверных инструментов xAI (web_search, x_search) —
# $5 за 1000 вызовов СВЕРХ токенов. xAI больше не вызывается, но строки
# server_tool с этими именами лежат в cost_events за прошлые дни.
SERVER_TOOL_PRICE_USD_PER_CALL = float(os.getenv("SERVER_TOOL_PRICE_USD_PER_CALL", "0.005"))

# Встроенный web_search у OpenAI (Responses API) — живой поиск тренера
# (ai_trainer._openai_web_search_findings). $10 за 1000 вызовов по
# официальному прайсу OpenAI (non-preview tool, все модели) — СВЕРХ токенов.
# Найденный контент («search content tokens») OpenAI биллит по ставке модели, и
# приезжает он в usage входными токенами — они уже в llm_call, второй раз не
# считаем. Правится env без кода.
OPENAI_WEB_SEARCH_USD_PER_CALL = float(os.getenv("OPENAI_WEB_SEARCH_USD_PER_CALL", "0.01"))

# Имя инструмента в cost_events (event_type='server_tool'), под которым пишутся
# вызовы web_search у OpenAI, — отдельно от исторического xAI'шного "web_search":
# ставки разные.
OPENAI_WEB_SEARCH_TOOL = "openai_web_search"


def server_tool_price_usd(tool: "str | None") -> float:
    """Цена одного вызова серверного инструмента по его имени в cost_events."""
    if tool == OPENAI_WEB_SEARCH_TOOL:
        return OPENAI_WEB_SEARCH_USD_PER_CALL
    return SERVER_TOOL_PRICE_USD_PER_CALL

# Flat per-call estimate for voice transcription (OPENAI_TRANSCRIBE_MODEL) — the
# API doesn't return token counts for audio, so this stands in for a real
# per-second price. Override via TRANSCRIPTION_PRICE_USD_PER_CALL.
TRANSCRIPTION_PRICE_USD_PER_CALL = float(os.getenv("TRANSCRIPTION_PRICE_USD_PER_CALL", "0.006"))

# Расшифровка тарифицируется ПОМИНУТНО (OpenAI берёт за длительность аудио), поэтому
# цена события считается по секундам записи, а плоская ставка выше остаётся только
# для строк, у которых длительности нет (старый лог до этой правки и случаи, когда
# клиент её не прислал и оценить не по чему). Ставка взята верхняя — как у whisper-1
# ($0.006/мин): mini-модель стоит вдвое дешевле, и потолок по деньгам лучше
# перелетит в сторону запаса, чем недосчитает.
TRANSCRIPTION_PRICE_USD_PER_MINUTE = float(os.getenv("TRANSCRIPTION_PRICE_USD_PER_MINUTE", "0.006"))

# Длиннее — явно не короткая фраза: дороже распознавать (поминутный тариф) и дольше
# ждать. Одно число на бот (handlers/ai_trainer, handlers/workout) и на /v1.
MAX_VOICE_SECONDS = 300

# Сколько в сутки на человека голосовых расшифровок (вопрос тренеру + подходы
# голосом). Щедро: голосом логируют подходы между подходами, это не «вопрос».
# Цена — копейки, а потолок нужен от цикла в клиенте, а не от живого человека.
AI_VOICE_DAILY_LIMIT = int(os.getenv("AI_VOICE_DAILY_LIMIT", "100"))

# Байт в секунду для оценки длительности по размеру файла. iOS пишет AAC ~32 кбит/с
# (≈4 КБ/с): запись в 300 с — около 1,2 МБ и должна проходить; берём 5 КБ/с, чтобы
# честная запись с запасом не упиралась в оценку, а 20 МБ «на одну секунду» — упиралась.
VOICE_ESTIMATE_BYTES_PER_SECOND = 5_000

# Сколько в сутки на человека разборов текстового импорта (AI-сопоставление
# названий упражнений, text_import / ai_trainer.ai_match_*). Импорт — разовое
# действие при переезде, десять в сутки хватает с запасом на повторные попытки.
AI_IMPORT_DAILY_LIMIT = int(os.getenv("AI_IMPORT_DAILY_LIMIT", "10"))

# Сколько в сутки на человека вызовов модели «на какое упражнение каталога это
# похоже» (exercise_duplicates.py: подсказка дубля на карточке своего
# упражнения и в листе «Объединить»). Ответ кэшируется на упражнение и его имя,
# так что повторное открытие экрана квоту не тратит; 30 — с запасом на
# человека, который разбирает свой список после переезда из Hevy.
AI_MERGE_SUGGEST_DAILY_LIMIT = int(os.getenv("AI_MERGE_SUGGEST_DAILY_LIMIT", "30"))

# «Ты через год» (future_you.py, `POST /v1/future`): сколько картинок в
# сутки на человека. Одна генерация — одна сетка 2×2 (сейчас, 6, 12, 24
# месяца), самый дорогой одиночный шаг продукта после разбора видео, поэтому
# потолок низкий, а SOFT-потолок по деньгам выключает его первым
# (ai_limits._EXTRAS). Отказ провайдера и негодное фото квоту не тратят.
AI_FUTURE_DAILY_LIMIT = int(os.getenv("AI_FUTURE_DAILY_LIMIT", "2"))
# Генерация сетки идёт 40–120 с; дольше — обрываем и квоту не тратим.
FUTURE_TIMEOUT_SECONDS = float(os.getenv("FUTURE_TIMEOUT_SECONDS", "170"))

# «Оценка формы» (physique_check.py, `POST /v1/physique`): сколько оценок фото
# в сутки на человека (решение владельца — 2). Вызов — Luna с картинкой, доли
# цента, поэтому SOFT его не трогает, HARD держит. Негодное фото квоту не тратит.
AI_PHYSIQUE_DAILY_LIMIT = int(os.getenv("AI_PHYSIQUE_DAILY_LIMIT", "2"))
PHYSIQUE_TIMEOUT_SECONDS = float(os.getenv("PHYSIQUE_TIMEOUT_SECONDS", "75"))
# Сколько оценок отдаёт история `GET /v1/physique` (старые в базе остаются).
PHYSIQUE_HISTORY_LIMIT = 50
# С какой давности прошлая оценка той же позы идёт в сравнение («что
# изменилось»): свежее — переснял тот же день, менять там нечего.
PHYSIQUE_COMPARE_MIN_DAYS = int(os.getenv("PHYSIQUE_COMPARE_MIN_DAYS", "7"))

# Сколько в сутки на человека нажатий «Спросить тренера, что это» с вызовом
# модели (search_ask.py). Ответ из общего кэша квоту не тратит; двадцать —
# с запасом на того, кто заводит программу из незнакомых названий.
AI_SEARCH_ASK_DAILY_LIMIT = int(os.getenv("AI_SEARCH_ASK_DAILY_LIMIT", "20"))


# Оценка цены поиска, оборванного таймаутом/отменой (ai_trainer._web_search_findings):
# usage от оборванного sample() не приходит, а токены агентов на поиске и сам вызов
# инструмента всё равно набегают. Плоская прикидка по типичному поиску из
# LLM_COSTS.md, а не ноль: потолок по деньгам лучше слегка перелетит.
SEARCH_ABORT_ESTIMATE_PROMPT_TOKENS = int(os.getenv("SEARCH_ABORT_ESTIMATE_PROMPT_TOKENS", "8000"))
SEARCH_ABORT_ESTIMATE_COMPLETION_TOKENS = int(os.getenv("SEARCH_ABORT_ESTIMATE_COMPLETION_TOKENS", "1000"))


# Сколько в сутки на человека ПРОВАЛЬНЫХ разборов видео (провайдер ответил, а разбора
# нет: мусор вместо JSON, оборванное рассуждение). Основную квоту видео сбой не
# тратит, но деньги за него уже ушли — отдельный мягкий счётчик не даёт гонять
# такие ролики бесконечно.
AI_VIDEO_FAIL_DAILY_LIMIT = int(os.getenv("AI_VIDEO_FAIL_DAILY_LIMIT", "3"))


def transcription_price_usd(audio_seconds: float = 0) -> float:
    """Цена одной расшифровки: по длительности, а без неё — плоская ставка за вызов."""
    if audio_seconds and audio_seconds > 0:
        return audio_seconds / 60 * TRANSCRIPTION_PRICE_USD_PER_MINUTE
    return TRANSCRIPTION_PRICE_USD_PER_CALL

# --- Суточный потолок расходов: страховка от разорения (см. ai_limits.py) ---
#
# Личные квоты держат одного человека, но умножаются на число пришедших: сто
# новых атлетов в день посева — это сто личных квот, и увидеть это можно было
# только в ночном отчёте, то есть на следующее утро. Потолок ниже — единственное
# место, где расход перестаёт зависеть от того, сколько людей пришло.
#
# Считаем ДЕНЬГИ, а не запросы: цена вопроса гуляет в разы в зависимости от
# попадания в кэш и живого поиска (LLM_COSTS.md), так что число запросов о
# расходе не говорит почти ничего.
#
# Ступени подбирались на grok-4.5, где вопрос стоил $0.015–0.23. На Luna токены
# в ~20 раз дешевле (вопрос порядка $0.001–0.004, поиск — $0.01 за вызов
# web_search), так что $10/$25 теперь почти недостижимы текстом — их держат
# видео (Novita), голос и поиск. Не снижены сознательно до живых замеров на
# Luna; предложение цифр — в отчёте о переходе (LLM_COSTS.md).
#
# Две ступени, потому что у них разная цена ошибки:
#
# SOFT — выключаются дорогие необязательные шаги: живой поиск и разбор видео.
# Тренер продолжает отвечать. Обрубить его целиком на первом
# же дорогом дне хуже, чем заплатить: человек пришёл из поста, спросил один раз
# и ушёл навсегда. Десять долларов — это примерно втрое больше обычного дня.
AI_DAILY_COST_SOFT_CAP_USD = float(os.getenv("AI_DAILY_COST_SOFT_CAP_USD", "10"))

# HARD — тренер молчит до полуночи UTC. Не экономия, а стоп-кран: сюда приезжают
# либо на баге в цикле, либо на настоящем набеге, и в обоих случаях лучше сутки
# без AI, чем счёт, который нечем закрыть. Двадцать пять — это уже больше
# недельного бюджета бота за одни сутки.
#
# Действует и на свои аккаунты тоже (в отличие от остальных лимитов, см.
# limit_preview_ids): стоп-кран, который можно проехать, стоп-краном не является.
AI_DAILY_COST_HARD_STOP_USD = float(os.getenv("AI_DAILY_COST_HARD_STOP_USD", "25"))

# 0 (или отрицательное) в любой из двух — ступень выключена. Нужно, чтобы потолок
# можно было снять на время, не выкатывая код.
#
# Сколько секунд живёт посчитанная сумма. Считается она агрегатом по cost_events
# (db.get_cost_total_usd) и зовётся перед каждым дорогим шагом — пересчитывать её
# на каждый вопрос незачем. Плата за кэш — «перелёт» потолка на минуту расходов;
# при нашей скорости это центы.
AI_COST_CACHE_SECONDS = float(os.getenv("AI_COST_CACHE_SECONDS", "60"))

# How long db.cost_events rows are kept — only the daily admin report reads
# this table, and only ever one day back.
COST_EVENTS_RETENTION_DAYS = int(os.getenv("COST_EVENTS_RETENTION_DAYS", "90"))

# Сколько дней ответ кнопкой на опросник перед программой (users.setup_memory)
# тренер предлагает подтвердить одним тапом «Как в прошлый раз: …». Старше —
# спрашивает заново: время, зал и самочувствие меняются (ai_setup_flow.known_inputs).
SETUP_MEMORY_DAYS = int(os.getenv("SETUP_MEMORY_DAYS", "60"))

# Сколько живёт визитка-снапшот (db.shared_items) с момента создания. Таблица
# только росла и ничем не чистилась: каждое «📤 Поделиться» — строка навсегда.
# Полгода — с запасом на «переслал в чат, забрали через месяц»; отозвать ссылку
# раньше можно руками (handlers/sharing.share_revoke).
SHARED_ITEMS_RETENTION_DAYS = int(os.getenv("SHARED_ITEMS_RETENTION_DAYS", "180"))

# Сколько живёт лог действий (db.user_events, пишется из activity_log.py). Строка
# на каждое нажатие — самая быстрорастущая таблица в базе, а смотрят в неё всегда
# про недавнее: «что человек делал на этой неделе». Месяца на это хватает.
ACTIVITY_RETENTION_DAYS = int(os.getenv("ACTIVITY_RETENTION_DAYS", "30"))

# Сколько живут продуктовые события (db.analytics_events, product_metrics.py) и
# шаги воронки до входа (db.funnel_events). В них нет текста, который ввёл
# человек, — только имена событий и экранов, — а вопросы к ним годовые:
# «удержание сейчас против прошлой осени». 13 месяцев — год с запасом.
# Суточная сводка (db.daily_metrics) — только агрегаты, она не чистится вовсе.
ANALYTICS_RETENTION_DAYS = int(os.getenv("ANALYTICS_RETENTION_DAYS", "400"))

# Сколько живут отчёты о сбоях iOS-приложения (db.diagnostics, MetricKit —
# api_v1_diagnostics.py). Чинят свежие сборки; три месяца — с запасом на
# «падает у одного человека раз в месяц», дальше сборки уже ни у кого нет.
DIAGNOSTICS_RETENTION_DAYS = int(os.getenv("DIAGNOSTICS_RETENTION_DAYS", "90"))

# Сколько живёт память утреннего разбора поведения (db.behaviour_digests): по
# строке на сутки, читается ради «что изменилось с прошлого раза». Дольше
# месяца держать нечего — сам лог действий к тому времени уже вычищен, и
# проверить старую гипотезу всё равно не по чему.
BEHAVIOUR_DIGEST_RETENTION_DAYS = int(os.getenv("BEHAVIOUR_DIGEST_RETENTION_DAYS", "30"))

# Сколько живёт архив прошлых разговоров с тренером в приложении
# (db.ai_conversation_turns у разговоров, которые уже не текущие, — см.
# db.start_new_ai_conversation). Текущий разговор эта чистка не трогает
# никогда, сколько бы он ни лежал без движения: он на экране.
#
# Архив заведён ради «а что я тогда спрашивал», и полгода на это с запасом.
# Без чистки он не убывал бы вовсе: раньше «новый разговор» стирал ходы
# насовсем, и таблица держалась в двадцати строках на человека сама собой, а
# теперь каждый новый разговор добавляет к ней ещё двадцать — плюс вложения
# на диске, которые заметно дороже строк.
AI_CONVERSATION_RETENTION_DAYS = int(os.getenv("AI_CONVERSATION_RETENTION_DAYS", "180"))

# Сколько живёт разбор прошлой недели от тренера (db.weekly_digests) — текст,
# который уже ушёл пушем, сохранённый для экрана «Итог недели» в приложении.
# Экран открывают из свежего пуша; три месяца — с запасом на «открыл через
# пару недель», дальше разбор про давно прошедшую неделю никому не нужен.
WEEKLY_DIGEST_RETENTION_DAYS = int(os.getenv("WEEKLY_DIGEST_RETENTION_DAYS", "90"))

# Сколько живёт последняя AI-сводка тренера по клиенту и «по всем клиентам»
# (db.coach_summaries) — текст, который тренер уже оплатил, сохранённый, чтобы
# открыть его ещё раз без второго вызова модели. Сводка — про то, как клиенты
# тренируются сейчас: через три месяца она описывает уже другую жизнь. Срок
# назван в политике конфиденциальности (legal/privacy.*.html).
COACH_SUMMARY_RETENTION_DAYS = int(os.getenv("COACH_SUMMARY_RETENTION_DAYS", "90"))

# Сколько тренер видит в «Моих клиентах» серую строку «Маша больше не делится
# дневником · 14 окт» после того, как атлет закрыл доступ (db.coach_unlinks).
# Неделя — чтобы заметить уход, даже если пуш пропустил; дальше строка и имя
# бывшего клиента стираются. Срок назван в политике конфиденциальности
# (legal/privacy.*.html).
COACH_UNLINK_SHOWN_DAYS = int(os.getenv("COACH_UNLINK_SHOWN_DAYS", "7"))

# Сколько живёт строка в «Уведомлениях» приложения (db.inbox, inbox.py) — копия
# пуша, которую человек может перечитать, даже если пуши выключены. Пуш — про
# «сейчас»: «третий день без зала» через три месяца уже неправда о дневнике.
# Срок назван в политике конфиденциальности (legal/privacy.*.html).
INBOX_RETENTION_DAYS = int(os.getenv("INBOX_RETENTION_DAYS", "90"))

# Сколько дней импорт истории можно отменить целиком («↩️ Отменить импорт» в
# боте, POST /v1/import/batches/{id}/undo) и сколько живёт строка пачки
# (db.import_batches) — это один срок: дольше держать пачку незачем, отменить
# её уже нельзя. Метки на тренировках снимаются вместе с ней.
IMPORT_UNDO_DAYS = int(os.getenv("IMPORT_UNDO_DAYS", "30"))

# Альбом слайдов итогов (finish_slides.py) после «Завершить» в боте — сторис
# 9:16 как в приложении. Выключатель на случай, если рендер начнёт мешать:
# FINISH_SLIDES=0. В тестах выключен (tests/conftest.py), включают свои.
FINISH_SLIDES_ENABLED = os.getenv("FINISH_SLIDES", "1") != "0"
IMPORT_BATCH_RETENTION_DAYS = IMPORT_UNDO_DAYS

# Вес тела, по которому считается нагрузка подходов своим весом
# (db.effective_load), старше этого — повод переспросить «сейчас так же?» на
# первом подходе своим весом в тренировке (db.bodyweight_prompt_for).
BODYWEIGHT_STALE_DAYS = int(os.getenv("BODYWEIGHT_STALE_DAYS", "30"))

# Сколько живёт журнал объединений упражнений (db.exercise_merges) — карточка
# снесённого упражнения и список переехавших подходов, по которым работает
# «Разъединить». Вместе с журналом с диска уходит и фото снесённого
# упражнения, если оно так и осталось без хозяина.
MERGE_JOURNAL_RETENTION_DAYS = int(os.getenv("MERGE_JOURNAL_RETENTION_DAYS", "30"))

# Сколько живут результаты мини-игр между подходами (db.minigame_results, games.py).
# Вечно держать нельзя: это строка на каждую партию, а нужны они таблице
# лидеров за неделю и значкам. 400 дней — год с запасом, тот же горизонт, что
# у продуктовых событий; лучший результат старше этого срока уходит вместе с
# партией. Срок назван в политике конфиденциальности (legal/privacy.*.html).
GAME_RESULTS_RETENTION_DAYS = int(os.getenv("GAME_RESULTS_RETENTION_DAYS", "400"))

# Соль для обезличенной подписи «Атлет #NNNN» в таблице лидеров мини-игр
# (games.anon_number): HMAC от id атлета с этим ключом, по модулю 10000.
# Номер стабилен, пока соль не меняется; по номеру id не восстановить — и
# потому, что соль серверная, и потому, что номеров всего десять тысяч.
GAMES_ANON_SALT = os.getenv("GAMES_ANON_SALT", "training-log-games-anon-v1")

# Потолка повторов у расчётного максимума (e1RM) нет (решение владельца):
# считается любой подход — 60×25 даёт e1RM по Эпли так же, как 100×5. Раньше
# здесь было 12, и атлеты на многоповторке выпадали из «Среди атлетов» и
# рекордов. Константа осталась одной точкой на бота, /v1 и сайт и равна
# потолку ввода (parser.MAX_REPS): длиннее подход не запишется вовсе.
E1RM_MAX_REPS = 500

# «Место в зале» (crowd_standing.py): минимум разных атлетов в корзине
# (упражнение × когорта × база), чтобы показать атлету его процент. То же
# число, что у обезличенных цифр сайта (site_crowd.K_MIN_USERS). Наружу
# число не называется — ни порог, ни размер корзины.
STANDING_MIN_ATHLETES = int(os.getenv("STANDING_MIN_ATHLETES", "20"))


# --- MCP: доступ к своим данным из внешних AI-клиентов (Claude и т.п.) ------
#
# Бот поднимает MCP-сервер (streamable HTTP, см. mcp_server.py) рядом с
# поллингом, в том же процессе и на порту контейнера — read-only обёртка над
# теми же ридерами, которыми пользуется AI-тренер. Пользователь выпускает себе
# токен в боте (/mcp) и вставляет его в конфиг своего клиента.
#
# Публичный адрес — единственный обязательный параметр: без него некуда
# посылать пользователя, поэтому и весь раздел в боте не показывается.
# Например: https://training-log.example.com (без /mcp на конце — путь
# дописывается сам).
MCP_PUBLIC_URL = os.getenv("MCP_PUBLIC_URL", "").rstrip("/")

# Порт, на котором слушает MCP-сервер. Совпадает с containerPort в amvera.yaml:
# наружу контейнер отдаёт ровно один порт, а поллингу он не нужен вовсе.
MCP_PORT = int(os.getenv("MCP_PORT", "80"))

# Аварийный выключатель: MCP_ENABLED=false гасит и сервер, и экран в боте,
# не трогая уже выпущенные токены (они просто перестают куда-либо вести).
MCP_ENABLED = os.getenv("MCP_ENABLED", "true").lower() not in ("false", "0", "no")


def mcp_available() -> bool:
    """Показывать ли раздел MCP и поднимать ли сервер."""
    return MCP_ENABLED and bool(MCP_PUBLIC_URL)


# Наш коннектор в каталоге коннекторов Claude (web, Desktop, телефон): с этой
# страницы подключаются одной кнопкой Connect, без адреса. Одна точка на бота —
# ссылка в инструкции /mcp, кнопка «Открыть в Claude» под ней и экран кода.
MCP_CLAUDE_DIRECTORY_URL = "https://claude.ai/directory/connectors/athlete-diary"

# --- MCP в публичных каталогах коннекторов (docs/MCP_LISTING.md) ------------
#
# Каталоги проверяют, что домен коннектора наш, файлом под /.well-known/ на
# нём (mcp_wellknown.py). Значения выдаёт сам каталог или ключ владельца —
# в репозитории их нет, сервер только отдаёт то, что задано. Пусто — 404.
#
# Официальный MCP Registry, вход `mcp-publisher login http --domain
# athletediary.app`: строка `v=MCPv1; k=ed25519; p=<публичный ключ base64>`
# по адресу /.well-known/mcp-registry-auth. Публичная половина ключа — не
# секрет, закрытая остаётся у владельца.
MCP_REGISTRY_AUTH = os.getenv("MCP_REGISTRY_AUTH", "").strip()
# Каталог приложений ChatGPT: токен со шага Domain verification портала
# OpenAI, по адресу /.well-known/openai-apps-challenge — ровно токен, без JSON.
OPENAI_APPS_CHALLENGE = os.getenv("OPENAI_APPS_CHALLENGE", "").strip()
# Glama: заявка на свой коннектор — /.well-known/glama.json с почтой
# аккаунта Glama в `maintainers` (почта должна совпасть с аккаунтом).
GLAMA_MAINTAINER_EMAIL = os.getenv("GLAMA_MAINTAINER_EMAIL", "").strip()


# Bundle id iOS-приложения (training_log_bot_ios/project.yml,
# PRODUCT_BUNDLE_IDENTIFIER) — он же "audience" в identity token от Sign In
# with Apple: без сверки с ним чужой токен, выпущенный Apple для другого
# приложения, прошёл бы верификацию подписи и был принят как свой.
APPLE_BUNDLE_ID = os.getenv("APPLE_BUNDLE_ID", "com.trainingdiary.ios")

# Демо-аккаунт для App Review (POST /v1/auth/password, review_demo.py). Apple
# на Beta App Review требует логин и пароль от аккаунта с данными (Guideline
# 2.1(a)): Sign in with Apple ревьюер пройти может, но попадает в пустой
# аккаунт, а код из Telegram ему взять негде. Обе переменные обязательны —
# если хоть одна пустая, ручка отвечает 404, как будто её нет вовсе: в проде
# без явно заданных секретов входа по паролю не существует. Значения — только
# через `fly secrets set` (docs/DEPLOY_FLY.md), не в репозиторий: их же
# вписывают в App Store Connect → App Review Information.
REVIEW_DEMO_USERNAME = os.getenv("REVIEW_DEMO_USERNAME", "")
REVIEW_DEMO_PASSWORD = os.getenv("REVIEW_DEMO_PASSWORD", "")
# Демо-аккаунт для ревьюеров каталогов AI-коннекторов (Claude, ChatGPT):
# страница /mcp/demo-code (mcp_oauth.demo_code_route, catalog_demo.py) входит
# ТОЛЬКО этой парой и выдаёт код связывания для этого аккаунта. Демо App Review
# (REVIEW_DEMO_*) туда не пускается: это витрина для Apple, и чужие ревьюеры не
# должны ни видеть её, ни менять. Обе переменные или ни одной — без пары
# страницы нет (404); логин не должен совпадать ни с одним другим демо-логином
# (иначе catalog_demo_available() — False). Вход по паролю в приложении
# (POST /v1/auth/password) эту пару не принимает. Значения — только через
# `fly secrets set` (docs/MCP_LISTING.md), их же вписывают в формы заявок
# Claude и OpenAI. CATALOG_DEMO_LANG — язык аккаунта (ревьюеры читают
# по-английски).
CATALOG_DEMO_USERNAME = os.getenv("CATALOG_DEMO_USERNAME", "")
CATALOG_DEMO_PASSWORD = os.getenv("CATALOG_DEMO_PASSWORD", "")
CATALOG_DEMO_LANG = os.getenv("CATALOG_DEMO_LANG", "en")

# Второй демо-аккаунт — для прогона скриншотов (screenshots.yml в iOS-репо).
# Тот же вход и та же демо-история, но отдельный аккаунт: прогон начинает и
# удаляет тренировки, и на общем с ревьюером аккаунте он мог бы снести
# тренировку, которую ревьюер только что начал. Пара задаётся так же, обе
# переменные или ни одной; логин не должен совпадать с REVIEW_DEMO_USERNAME.
WALK_DEMO_USERNAME = os.getenv("WALK_DEMO_USERNAME", "")
WALK_DEMO_PASSWORD = os.getenv("WALK_DEMO_PASSWORD", "")

# Третий демо-аккаунт — «новичок» для прогона первого входа (режим newbie в
# screenshots.yml): логин WALK_DEMO_USERNAME + NEWBIE_DEMO_SUFFIX, пароль тот же,
# что у WALK_DEMO_PASSWORD, — своих секретов нет, и без пары WALK_DEMO_* его нет
# тоже. В отличие от прогона скриншотов, аккаунт НЕ заполняется историей:
# пустой app-only, как после первого Sign in with Apple. Сброс — обычный
# DELETE /v1/account: следующий вход заведёт его заново пустым.
NEWBIE_DEMO_SUFFIX = "-new"


def newbie_demo_username() -> str:
    """Логин аккаунта-новичка или пустая строка, если пара WALK_DEMO_* не
    задана. Функция, а не константа: тесты подменяют WALK_DEMO_* на лету."""
    user = WALK_DEMO_USERNAME.strip()
    if not user or not WALK_DEMO_PASSWORD.strip():
        return ""
    return user + NEWBIE_DEMO_SUFFIX


# Дорожки прогона витрины (screenshots.yml, входной параметр `lanes`): языки
# идут параллельно на одном Mac, по симулятору на дорожку, и каждой дорожке
# нужен свой аккаунт — прогон начинает, удаляет и завершает тренировки, ставит
# рекорд и говорит с тренером, и на общем аккаунте дорожки сносили бы друг
# другу состояние посреди съёмки. Дорожка 1 — сам WALK_DEMO_USERNAME, дорожка
# k (2…WALK_DEMO_LANES) — WALK_DEMO_USERNAME + WALK_DEMO_LANE_SUFFIX + k
# («screenshots-l2»). Пароль тот же, что у WALK_DEMO_PASSWORD, своих секретов
# нет; без пары WALK_DEMO_* дорожек нет тоже. Ведут себя как аккаунт прогона
# целиком: та же демо-история при входе, квот нет, отсечки те же
# (db.is_walk_demo). Сброс — тот же DELETE /v1/account.
WALK_DEMO_LANES = 4
WALK_DEMO_LANE_SUFFIX = "-l"


def walk_demo_lane_usernames() -> list[str]:
    """Логины дорожек 2…WALK_DEMO_LANES (без дорожки 1 — это сам
    WALK_DEMO_USERNAME) или пустой список, если пара WALK_DEMO_* не задана.
    Функция, а не константа: тесты подменяют WALK_DEMO_* на лету."""
    user = WALK_DEMO_USERNAME.strip()
    if not user or not WALK_DEMO_PASSWORD.strip():
        return []
    return [f"{user}{WALK_DEMO_LANE_SUFFIX}{k}" for k in range(2, WALK_DEMO_LANES + 1)]

# Зеркало действий ревьюера админу в личку (review_watch.py): каждое действие
# демо-аккаунта App Review приходит в Telegram ADMIN_ID. Работает, только если
# задан ADMIN_ID и логин REVIEW_DEMO_USERNAME; выключатель — на случай, если
# зеркало зашумит, а выкатывать код ради тишины не хочется. Прогон скриншотов
# (WALK_DEMO_*) не зеркалится никогда.
REVIEW_WATCH_ENABLED = os.getenv("REVIEW_WATCH_ENABLED", "true").lower() not in ("false", "0", "no")


# --- Sign in with Apple: отзыв токенов при удалении аккаунта ---------------
#
# Apple требует (TN3194, «Revoke tokens»): приложение с Sign in with Apple и
# удалением аккаунта при удалении отзывает токены пользователя через
# https://appleid.apple.com/auth/revoke. Для этого на входе код авторизации
# меняется на refresh_token (apple_signin.exchange_authorization_code), а
# при сносе этот refresh_token отзывается (apple_signin.revoke_user_tokens).
# Оба вызова подписывают client_secret — ES256 JWT ключом .p8 из Apple
# Developer, у которого включён Sign in with Apple.
#
# Включается одной переменной — APPLE_SIWA_KEY_ID (id ключа, "kid"). Пустая —
# сервер к Apple не ходит вовсе, вход и удаление работают как раньше.
# Ключ может быть отдельным (тогда его .p8 целиком — в APPLE_SIWA_PRIVATE_KEY)
# или тем же, что у APNs, если на нём включён и Sign in with Apple: тогда
# APPLE_SIWA_KEY_ID = APNS_KEY_ID, APPLE_SIWA_PRIVATE_KEY не задаётся, и
# берётся APNS_KEY_P8. Team ID у аккаунта разработчика один на оба —
# APPLE_SIWA_TEAM_ID нужен, только если почему-то отличается от APNS_TEAM_ID.
# client_id — bundle id приложения, APPLE_BUNDLE_ID выше: код авторизации
# выпущен для него. Значения — только через `fly secrets set`
# (docs/DEPLOY_FLY.md), не в репозиторий.
APPLE_SIWA_KEY_ID = os.getenv("APPLE_SIWA_KEY_ID", "").strip()
APPLE_SIWA_PRIVATE_KEY = os.getenv("APPLE_SIWA_PRIVATE_KEY", "")
APPLE_SIWA_TEAM_ID = os.getenv("APPLE_SIWA_TEAM_ID", "").strip()


def demo_accounts() -> list[tuple[str, str]]:
    """Заданные пары логин/пароль демо-аккаунтов: App Review, прогона
    скриншотов, новичка и дорожек прогона (тот же пароль, что у прогона
    скриншотов). Пара с пустой половиной не считается."""
    pairs = (
        (REVIEW_DEMO_USERNAME, REVIEW_DEMO_PASSWORD),
        (WALK_DEMO_USERNAME, WALK_DEMO_PASSWORD),
        (newbie_demo_username(), WALK_DEMO_PASSWORD),
        *((lane, WALK_DEMO_PASSWORD) for lane in walk_demo_lane_usernames()),
    )
    return [(user, pw) for user, pw in pairs if user and pw]


def review_demo_available() -> bool:
    """Включён ли вход по паролю хотя бы для одного демо-аккаунта."""
    return bool(demo_accounts())


def catalog_demo_available() -> bool:
    """Задана ли пара CATALOG_DEMO_* и не совпадает ли её логин с логином
    другого демо-аккаунта. Совпадение — не «тот же аккаунт», а ошибка
    настройки: личность ключуется логином, и страница для ревьюеров каталогов
    выдала бы им код от аккаунта App Review или прогона скриншотов."""
    user = CATALOG_DEMO_USERNAME.strip()
    if not user or not CATALOG_DEMO_PASSWORD.strip():
        return False
    others = {
        REVIEW_DEMO_USERNAME.strip(),
        WALK_DEMO_USERNAME.strip(),
        newbie_demo_username(),
        *walk_demo_lane_usernames(),
    }
    return user not in others


# --- Общий чат сообщества --------------------------------------------------
#
# Обычная телеграм-группа, где атлеты разговаривают друг с другом. Бот в неё не
# ходит и ничего туда не пишет — он только даёт дорогу: кнопка в главном меню и
# команда /community. Ссылка приглашения (https://t.me/... или t.me/+...) —
# единственный параметр, и без неё раздела в боте нет вовсе: кнопка в никуда
# хуже отсутствующей кнопки.
COMMUNITY_CHAT_URL = os.getenv("COMMUNITY_CHAT_URL", "").strip()


# Ссылка на приложение в App Store (https://apps.apple.com/app/id...). Друг с
# iPhone, которому переслали приглашение или визитку, попадал только в
# Telegram-бота, а не в приложение: Universal Links у визиток нет (личная
# сборка на бесплатном Apple ID не умеет associated domains; у приглашения
# тренера они есть — coach_invite_page.py, только в релизной сборке), поэтому рядом
# с t.me-ссылкой — строка «С iPhone — приложение: <url>»
# (sharing.app_store_line, в приложение — полем `app_store_url` в /me).
# Пусто — строки нет вовсе: ссылка в никуда хуже отсутствующей.
# Задаётся с provider token (`?pt=...`): приложение дописывает к ссылке у
# сторис «ТЫ» кампанию `ct=you_story`, а Apple считает её только вместе с
# `pt` (App Store Connect → Analytics → Campaigns, GROWTH.md).
APP_STORE_URL = os.getenv("APP_STORE_URL", "").strip()


def app_store_url() -> str | None:
    """Ссылка на App Store или None, если она не задана или не https."""
    return APP_STORE_URL if APP_STORE_URL.startswith("https://") else None


# Минимальная версия iOS-приложения (`GET /v1/app/config`, поле
# `ios.min_version`): приложение версии ниже показывает блокирующий экран
# «обнови» со ссылкой на App Store. Пусто — выключено. Задаётся секретом:
# `fly secrets set IOS_MIN_VERSION=1.0.7 -a training-log-bot`.
IOS_MIN_VERSION = os.getenv("IOS_MIN_VERSION", "").strip()
_IOS_VERSION_RE = re.compile(r"^\d+(\.\d+){0,3}$")


def ios_min_version() -> str | None:
    """IOS_MIN_VERSION, если это версия из цифр через точку, иначе None.
    Кривое значение не блокирует никого: лучше пропустить старую сборку,
    чем запереть всех из-за опечатки в секрете."""
    value = (IOS_MIN_VERSION or "").strip()
    if not value:
        return None
    if not _IOS_VERSION_RE.match(value):
        logging.getLogger(__name__).warning(
            "IOS_MIN_VERSION=%r is not a dotted version, ignoring", value
        )
        return None
    return value


# Реферальная ссылка из приложения (`/i/ref_<id>`, referral_page.py): код
# приглашения, который приложение отдаёт в `POST /v1/me/referral`, ложится в
# источник только у аккаунта не старше стольких дней. Человек ставит
# приложение и входит в тот же вечер; старожилу чужая ссылка — не привлечение.
REFERRAL_CLAIM_DAYS = int(os.getenv("REFERRAL_CLAIM_DAYS", "7"))
# Приглашённый «начал тренироваться», если закончил тренировку у нас (не
# импорт) в столько суток после заведения аккаунта — строка сводки
# `referral_trained` (product_metrics.invite_stats). Меняешь — ряд рвётся.
REFERRAL_TRAINED_DAYS = 7


# Публичный адрес сервера для ссылок, которые человек открывает в браузере:
# страница приглашения тренера `<адрес>/coach/<код>` (coach_invite_page.py).
# Тот же хост, что у /privacy и /v1 — приложение ходит на него же
# (`TelegramLink.defaultServerURLString`). Отдельная переменная нужна, только
# если страницы когда-нибудь переедут с адреса MCP; по умолчанию — он.
PUBLIC_BASE_URL = os.getenv("PUBLIC_BASE_URL", "").strip().rstrip("/")


def public_base_url() -> str | None:
    """https-адрес сервера без слэша на конце или None, если он не задан."""
    base = PUBLIC_BASE_URL or MCP_PUBLIC_URL
    return base if base.startswith("https://") else None


# Свой домен публичных страниц (seo_pages.py) — https://athletediary.app. Из
# него собираются абсолютные адреса: canonical, hreflang, sitemap.xml и строка
# Sitemap в robots.txt. Пусто — адрес сервера (public_base_url). Сами страницы
# отвечают на любом хосте, PUBLIC_BASE_URL эта настройка не трогает: на нём
# висят Universal Links приглашения тренера и OAuth MCP.
SITE_BASE_URL = os.getenv("SITE_BASE_URL", "").strip().rstrip("/")


def site_base_url() -> str | None:
    """https-адрес сайта без слэша на конце: SITE_BASE_URL или адрес сервера."""
    if SITE_BASE_URL.startswith("https://"):
        return SITE_BASE_URL
    return public_base_url()


# Имя бота для ссылок с публичных страниц (seo_pages.py), пока бот ещё не
# спросил его у Telegram сам (handlers.sharing.get_bot_username). Прод-бот
# назван в GROWTH.md, той же строкой — в приложении (TelegramLink.botUsername).
BOT_USERNAME = os.getenv("BOT_USERNAME", "lightweight_log_bot").strip().lstrip("@")

# Подтверждение сайта в Google Search Console (seo_pages.py). Метатег —
# значение `content` из Search Console; файл — имя вида `google<токен>.html`,
# сервер отдаёт его по адресу `/<имя>`. Пусто — ни тега, ни файла.
GOOGLE_SITE_VERIFICATION = os.getenv("GOOGLE_SITE_VERIFICATION", "").strip()
GOOGLE_SITE_VERIFICATION_FILE = os.getenv("GOOGLE_SITE_VERIFICATION_FILE", "").strip()

# Ключ IndexNow (seo_static.indexnow_key): Bing и Яндекс узнают о новых
# страницах сразу, а не при следующем обходе, — по нему же ищет ChatGPT.
# Сервер отдаёт `/<ключ>.txt` с самим ключом, scripts/indexnow_ping.py шлёт
# адреса из sitemap. Пусто — файла нет.
INDEXNOW_KEY = os.getenv("INDEXNOW_KEY", "").strip()


# Team ID аккаунта разработчика Apple для apple-app-site-association
# (Universal Links: `<адрес>/coach/<код>` открывает приложение, а не Safari).
# Это тот же Team ID, что подписывает пуши (APNS_TEAM_ID, он же
# DEVELOPMENT_TEAM в project.yml приложения), поэтому по умолчанию берём его.
# Значение — из портала Apple Developer владельца (App ID
# H93ZYM2S8U.com.trainingdiary.ios), не секрет. Переменная окружения —
# только на случай переезда в другую команду; пустая строка в ней выключает
# файл вовсе: AASA с чужой командой хуже никакого.
APPLE_TEAM_ID = os.getenv("APPLE_TEAM_ID", "H93ZYM2S8U").strip()


def apple_app_id() -> str | None:
    """`<Team ID>.<bundle id>` для AASA или None, если команда не задана."""
    return f"{APPLE_TEAM_ID}.{APPLE_BUNDLE_ID}" if APPLE_TEAM_ID else None


def community_available() -> bool:
    """Показывать ли вход в общий чат."""
    return COMMUNITY_CHAT_URL.startswith(("https://t.me/", "http://t.me/", "tg://"))


# --- APNs: пуши на iOS (см. apns.py) ----------------------------------------
#
# Ключ .p8 хранится ЦЕЛИКОМ в переменной окружения (не путём до файла): деплой
# на Amvera прокидывает переменные окружения, а не произвольные файлы, а
# .p8-файл — это обычный PEM-текст, который прекрасно живёт в одной строке
# окружения (переносы строк передаются как есть через тот же механизм, что
# уже используется для многострочных секретов в этом деплое).
APNS_KEY_P8 = os.getenv("APNS_KEY_P8", "")

# "kid" в заголовке provider-токена (JWT) — id ключа .p8 из App Store Connect.
APNS_KEY_ID = os.getenv("APNS_KEY_ID", "")

# "iss" в теле provider-токена — Team ID аккаунта разработчика Apple.
APNS_TEAM_ID = os.getenv("APNS_TEAM_ID", "")

# "apns-topic" — bundle id приложения, которому адресован пуш. Тот же дефолт,
# что у APPLE_BUNDLE_ID выше (project.yml приложения), но отдельная
# переменная: APPLE_BUNDLE_ID — это audience Sign In with Apple, а эта —
# адресат APNs; в проде это одно и то же значение, но смысл разный, и один
# переименованный bundle id в будущем не должен тихо сломать оба разом.
APNS_BUNDLE_ID = os.getenv("APNS_BUNDLE_ID", "com.trainingdiary.ios")

# "sandbox" (APNs-песочница, для сборок из Xcode) или "production" (сборка из
# App Store/TestFlight). Sandbox по умолчанию — деплой без явной настройки не
# должен молча долбить прод-APNs токенами, выпущенными для отладочной сборки
# (тот и другой сервер принимают только свои токены, но дефолт стоит выбрать
# осторожный, а не самый частый).
APNS_ENV = os.getenv("APNS_ENV", "sandbox")


def is_production() -> bool:
    """Боевой инстанс: так же, как это уже различает apns.py (APNS_ENV=production
    выставлен только на проде, локально и в тестах — sandbox)."""
    return APNS_ENV == "production"


