"""Short (title, body) copy for iOS push notifications — sized for APNs
banners, not for a Telegram caption.

`push_texts.py` writes for a Telegram photo caption: long, no hard budget
worth mentioning, and no title at all. An APNs banner has both: a one-line
title and a body that gets cut to ~2 lines when collapsed. Handing it a
`push_texts` string means either a title-less banner or a body chopped
mid-word by the OS — the exact defect this module exists to prevent. So this
is a SEPARATE, short catalog (`push.ios.<category>.title` /
`push.ios.<category>.<n>`), not a trim of the long one.

No fallback to the long Telegram text is provided on purpose. A category
without a short pool is a bug in this module, and `tests/test_push_ios.py`
must catch it at test time — silently falling back to `push_texts` would
just reintroduce the truncation this module is here to remove.

Length limits (TITLE_LIMIT/BODY_LIMIT below) are our own editorial budget,
not a published Apple API constant — APNs' payload limit is a 4096-byte
JSON size, not a character count on `alert.title`/`alert.body`, and how much
of either actually renders depends on device width, Dynamic Type size, and
whether the banner is collapsed or expanded. We hold to the conservative end
of Apple's own Human Interface Guidelines / observed banner behavior so the
same copy reads fully on the narrowest common device, and a test enforces
the budget on every catalog string in both languages so a future addition
that runs long fails CI instead of shipping cut off.
"""

from __future__ import annotations

import random
import re
from typing import Optional

import db
import i18n
import push_texts

# One line on a banner/lock-screen title at default Dynamic Type, on the
# narrowest iPhone still sold (iPhone SE class) is roughly 30-35 Latin
# characters; Cyrillic glyphs render slightly wider on average on iOS system
# fonts, so we hold to the low end of that range for both languages at once
# rather than keeping a separate, more generous budget for English only.
TITLE_LIMIT = 32

# A collapsed banner shows about 2 lines of body (~55 characters/line at
# default size); an expanded banner or a Notification Center entry can show
# up to 4. We budget for the COLLAPSED case, since that's what most people
# actually read before it disappears — a body that only makes sense once
# pulled open isn't meaningfully different from one that got cut off.
BODY_LIMIT = 110

# Variable-length data (an exercise name, at most config.MAX_EXERCISE_NAME_LENGTH
# = 200 chars) gets clipped to this many characters BEFORE it goes into a
# template — bounding the one slot that can run long, rather than truncating
# the whole assembled sentence after the fact (which is the failure mode this
# module exists to avoid). 24 leaves every template above comfortably inside
# BODY_LIMIT even for the longest real exercise name today.
_PARAM_CLIP_LIMIT = 24

# push_ios has no static pool of its own for the AI-generated weekly digest
# (push_texts.AI_WEEKLY): that push's Telegram body is a free-form model
# completion, not a catalog string, and generating a *second*, short
# model completion just for the iOS banner is out of scope here. The iOS
# banner for that Monday-morning slot reuses the WEEKLY_DIGEST short copy instead —
# same event (the week's numbers are ready), same params (tonnage, workout
# count) are already computed by engagement.py on that code path regardless
# of whether the AI digest text ended up being used for Telegram.
_CATALOG_CATEGORY: dict[str, str] = {push_texts.AI_WEEKLY: push_texts.WEEKLY_DIGEST}

# Разовые релизные анонсы (announcements.py) — не часть дневной ротации
# push_texts (там у каждой рассылки свой ключ, announcement.key, произвольный
# и заводится с каждым релизом), поэтому у неё нет и не будет отдельного
# push_texts-пула на каждый ключ: банер один и тот же для ЛЮБОГО анонса
# ("в дневнике что-то новое, глянь в приложении"), а сам текст релиза остаётся
# только в телеграмной версии. Категория — своя, объявлена здесь же, а не в
# push_texts.py: она не участвует в дневной цепочке приоритетов и не должна
# заводить там пустой пул.
ANNOUNCEMENT = "announcement"

# Every category push_ios can produce a banner for: push_texts' own rotation
# categories, plus AI_WEEKLY (aliased above) and ANNOUNCEMENT.
CATEGORIES: tuple[str, ...] = push_texts._CATEGORIES + (
    push_texts.AI_WEEKLY, ANNOUNCEMENT, push_texts.FEEDBACK_ASK,
)


def _catalog_category(category: str) -> str:
    return _CATALOG_CATEGORY.get(category, category)


def _load_title(lang: str, category: str) -> str:
    key = f"push.ios.{_catalog_category(category)}.title"
    catalog = i18n._load_catalog(lang)
    if key not in catalog:
        raise KeyError(
            f"push_ios: нет короткого заголовка {key!r} — заведи push.ios.{category}.title "
            f"в locales/{lang}.json, а не подставляй длинный текст push_texts"
        )
    return catalog[key]


def _load_body_pool(lang: str, category: str) -> list[str]:
    """Пул коротких вариантов тела — та же схема нумерованных ключей
    (`push.ios.<category>.<n>`), что push_texts._load_pool использует для
    push.<category>.<n>, только под отдельным префиксом `push.ios.`."""
    prefix = f"push.ios.{_catalog_category(category)}."
    catalog = i18n._load_catalog(lang)
    items = [
        (int(k[len(prefix):]), v)
        for k, v in catalog.items()
        if k.startswith(prefix) and k[len(prefix):].isdigit()
    ]
    if not items:
        raise KeyError(
            f"push_ios: нет короткого пула push.ios.{category}.* — заведи хотя бы один "
            f"вариант в locales/{lang}.json, а не подставляй длинный текст push_texts"
        )
    return [text for _, text in sorted(items)]


# Собираются один раз на импорт модуля — как и push_texts.TEXTS_BY_LANG,
# ради того же эффекта: категория без короткого пула валит импорт (а значит и
# сбор тестов) сразу, а не тихо в рантайме на первом же пуше этой категории.
TITLES_BY_LANG: dict[str, dict[str, str]] = {
    lang: {category: _load_title(lang, category) for category in CATEGORIES}
    for lang in i18n.SUPPORTED
}
BODY_POOLS_BY_LANG: dict[str, dict[str, list[str]]] = {
    lang: {category: _load_body_pool(lang, category) for category in CATEGORIES}
    for lang in i18n.SUPPORTED
}


def _clip_param(value: str, limit: int = _PARAM_CLIP_LIMIT) -> str:
    """Обрезать ОДНО значение плейсхолдера (имя упражнения, звание) до вставки
    в короткий шаблон, а не резать уже собранную фразу целиком постфактум —
    ровно та разница, ради которой существует этот модуль. Режем по границе
    пробела, если она есть в пределах лимита, чтобы не разорвать слово
    посередине."""
    if len(value) <= limit:
        return value
    cut = value[:limit]
    if " " in cut:
        cut = cut.rsplit(" ", 1)[0]
    return cut.rstrip() + "…"


# Плейсхолдеры, чьё значение может быть произвольной длины (имя упражнения,
# введённое пользователем; строка звания) и потому клипуются перед
# форматированием. Остальные плейсхолдеры (weeks/days_left/missing/tonnage/
# week_count) уже собраны короткими фразами в push_texts/engagement и в
# клипе не нуждаются.
_CLIPPED_PARAMS = ("exercise", "rank")


def _placeholders(template: str) -> set[str]:
    return set(re.findall(r"{(\w+)}", template))


async def _pick_ios_body(telegram_id: int, category: str, lang: str, **format_kwargs: object) -> str:
    """Тот же неповторяющийся «мешок» вариантов, что push_texts.pick_text, но
    над ОТДЕЛЬНЫМ пулом (BODY_POOLS_BY_LANG вместо push_texts.TEXTS_BY_LANG).

    Не вызывает push_texts.pick_text напрямую: та функция жёстко читает
    `push_texts.TEXTS_BY_LANG[lang][category]` без параметра, которым можно
    было бы указать другой каталог/префикс — менять её сигнатуру ради
    единственного вызывающего значило бы усложнять push_texts.py, а он вне
    области этой задачи. Вместо этого — copy той же самой логики над своим
    пулом.

    Ключ мешка в БД (`db.push_rotation`, тот же движок get/save_rotation_bag)
    намеренно НЕ совпадает с телеграмным: `f"ios:{category}"` вместо
    `category`. Пулы разной длины и разного состава (ios-пул короче и не
    знает part про best_day/whale), так что общий индекс тут же разошёлся бы
    с «следующий непоказанный вариант» уже на первой выдаче — де-факто это
    была бы отдельная последовательность, притворяющаяся общей.
    """
    pool = BODY_POOLS_BY_LANG[lang][category]
    missing = {k for k, v in format_kwargs.items() if v is None}
    eligible = [i for i, t in enumerate(pool) if not any("{" + k + "}" in t for k in missing)]
    if not eligible:
        eligible = [i for i, t in enumerate(pool) if not _placeholders(t)] or list(range(len(pool)))
    clean_kwargs = {k: v for k, v in format_kwargs.items() if v is not None}
    if len(eligible) == 1:
        return pool[eligible[0]].format(**clean_kwargs)

    bag_category = f"ios:{category}"
    eligible_set = set(eligible)
    bag = [i for i in await db.get_rotation_bag(telegram_id, bag_category) if i in eligible_set]
    if not bag:
        bag = list(eligible)
        random.shuffle(bag)
    index = bag.pop(0)
    await db.save_rotation_bag(telegram_id, bag_category, bag)
    return pool[index].format(**clean_kwargs)


async def ios_alert(telegram_id: int, category: str, lang: str, **params: object) -> tuple[str, str]:
    """(title, body) для APNs alert — оба в пределах TITLE_LIMIT/BODY_LIMIT
    для любого допустимого значения params (см. тест на длину:
    tests/test_push_ios.py).

    `category` — один из push_ios.CATEGORIES (push_texts._CATEGORIES плюс
    AI_WEEKLY). Неизвестная категория или отсутствующий короткий пул для неё
    — KeyError при импорте модуля (см. TITLES_BY_LANG/BODY_POOLS_BY_LANG
    выше), а не тут: до вызова этой функции дело в проде не доходит, если
    каталог неполон.
    """
    resolved_lang = lang if lang in i18n.SUPPORTED else i18n.DEFAULT_LANG
    clipped = {
        k: (_clip_param(v) if k in _CLIPPED_PARAMS and isinstance(v, str) else v)
        for k, v in params.items()
    }
    title = TITLES_BY_LANG[resolved_lang][category]
    body = await _pick_ios_body(telegram_id, category, resolved_lang, **clipped)
    return title, body


# Куда приложение ведёт по тапу на баннер (ключ `route` рядом с `aps`, см.
# apns.send_alert). Значения `screen` — договор с iOS-клиентом
# (training_log_bot_ios, `PushRoute`): незнакомый экран клиент молча
# игнорирует и просто открывается, как до маршрутов, поэтому новый экран
# здесь не ломает старые сборки.
#
# - пропуски, серия под угрозой, возвращение, новичок — «пора в зал»:
#   вкладка «Тренировка», откуда начинают тренировку;
# - серия-веха и близкое звание — про звания: «Достижения», где лестница;
# - недельная сводка (и её AI-версия) — сводка недели, которая в
#   приложении живёт на той же вкладке «Тренировка», но без идущей
#   тренировки поверх — отдельный экран, чтобы клиент мог отличить;
# - плато — график прогресса именно того упражнения, про которое пуш
#   (exercise_id/exercise_name приносит engagement._find_plateau_exercise);
# - анонс — без маршрута: его текст целиком в Telegram, в приложении ему
#   нечего открыть специально.
SCREEN_WORKOUT = "workout"
SCREEN_DASHBOARD = "dashboard"
SCREEN_ACHIEVEMENTS = "achievements"
SCREEN_EXERCISE_PROGRESS = "exercise_progress"
# Переписка с поддержкой (api_v1_support.py): атлету — его ветка («Профиль» →
# «Поддержка и отзыв»), админу — ветка конкретного атлета с его id.
SCREEN_SUPPORT = "support"
SCREEN_SUPPORT_THREAD = "support_thread"

ROUTE_SCREEN_BY_CATEGORY: dict[str, str] = {
    **{category: SCREEN_WORKOUT for category in push_texts.SKIP_CATEGORY_BY_DAY.values()},
    push_texts.STREAK_AT_RISK: SCREEN_WORKOUT,
    push_texts.WIN_BACK: SCREEN_WORKOUT,
    push_texts.NEWBIE_NUDGE: SCREEN_WORKOUT,
    push_texts.SECOND_WORKOUT: SCREEN_WORKOUT,
    push_texts.SKIP_5_NEWBIE: SCREEN_WORKOUT,
    push_texts.STREAK_MILESTONE: SCREEN_ACHIEVEMENTS,
    push_texts.RANK_NEAR: SCREEN_ACHIEVEMENTS,
    push_texts.WEEKLY_DIGEST: SCREEN_DASHBOARD,
    push_texts.AI_WEEKLY: SCREEN_DASHBOARD,
    # «Как тебе дневник?» — переписка с поддержкой с открытым полем ввода
    # (`topic`, см. ios_route). Старые сборки `topic` не знают и просто
    # открывают переписку — тоже верное место.
    push_texts.FEEDBACK_ASK: SCREEN_SUPPORT,
}

# Тема, с которой открывается переписка: приложение по ней ставит курсор в
# поле ввода и показывает над ним вопрос тренера.
SUPPORT_TOPIC_FEEDBACK = "feedback"


# Категории, чей маршрут несёт неделю (`week` — её понедельник, YYYY-MM-DD):
# новые сборки по нему открывают «Итог недели» за эту неделю, старые видят
# прежний `{"screen": "dashboard"}` и лишний ключ молча игнорируют.
_WEEK_ROUTE_CATEGORIES = frozenset({push_texts.WEEKLY_DIGEST, push_texts.AI_WEEKLY})


def ios_route(
    category: str,
    *,
    exercise_id: Optional[int] = None,
    exercise_name: Optional[str] = None,
    week: Optional[str] = None,
) -> Optional[dict]:
    """Маршрут для `route` в APNs payload, или None — без маршрута.

    Плато без упражнения (не должно случаться: engagement шлёт его только
    найдя упражнение) — None, а не график неизвестно чего.

    `week` — понедельник прошлой недели у дайджеста понедельника: `{"screen":
    "dashboard", "week": "2026-09-28"}`. Имя экрана то же, что раньше, — старые
    сборки по-прежнему открывают вкладку «Тренировка»; у других категорий
    `week` не ставится.
    """
    if category == push_texts.PLATEAU:
        if exercise_id is None or not exercise_name:
            return None
        return {
            "screen": SCREEN_EXERCISE_PROGRESS,
            "exercise_id": int(exercise_id),
            "exercise_name": exercise_name,
        }
    screen = ROUTE_SCREEN_BY_CATEGORY.get(category)
    if not screen:
        return None
    route: dict = {"screen": screen}
    if week and category in _WEEK_ROUTE_CATEGORIES:
        route["week"] = week
    if category == push_texts.FEEDBACK_ASK:
        route["topic"] = SUPPORT_TOPIC_FEEDBACK
    return route


def support_route() -> dict:
    """Маршрут банера «ответ поддержки» атлету: `{"screen": "support"}`."""
    return {"screen": SCREEN_SUPPORT}


def support_thread_route(user_id: int) -> dict:
    """Маршрут банера админу о новой реплике: `{"screen": "support_thread",
    "user_id": <id атлета>}` — id числом (у app-only аккаунта он
    отрицательный, см. db.create_app_only_user)."""
    return {"screen": SCREEN_SUPPORT_THREAD, "user_id": int(user_id)}


# Комментарий живого тренера к законченной тренировке (сервис для тренеров,
# api_v1_coach.py). Не категория ротации: текст — реплика человека, а не пул
# вариантов, поэтому в CATEGORIES её нет; строка — только collapse-id банера и
# метка `push_category` для push_open.
COACH_COMMENT = "coach_comment"
# Карточка одной законченной тренировки — там атлет видит комментарий.
SCREEN_WORKOUT_DETAIL = "workout_detail"


def workout_detail_route(workout_id: int) -> dict:
    """Маршрут банера «комментарий тренера»: `{"screen": "workout_detail",
    "workout_id": <id>}`. Старые сборки экран не знают и просто открываются."""
    return {"screen": SCREEN_WORKOUT_DETAIL, "workout_id": int(workout_id)}


# Живой тренер назначил атлету программу (api_v1_coach.assign_program и
# «Назначить программу» в боте). Как и комментарий — не категория ротации:
# collapse-id банера и метка `push_category`.
COACH_PROGRAM = "coach_program"
# Экран одной программы атлета — там дни и старт по ним.
SCREEN_PROGRAM = "program"


def program_route(program_id: int) -> dict:
    """Маршрут банера «программа от тренера»: `{"screen": "program",
    "program_id": <id копии у атлета>}`. Старые сборки экран не знают и
    просто открываются."""
    return {"screen": SCREEN_PROGRAM, "program_id": int(program_id)}


# Тренеру: атлет принял приглашение («Разрешить» в боте или в приложении).
COACH_NEW_CLIENT = "coach_new_client"
# Список «Мои клиенты» — новый клиент уже в нём.
SCREEN_COACH_CLIENTS = "coach_clients"


def coach_clients_route(client_id: Optional[int] = None) -> dict:
    """Маршрут в «Мои клиенты»: `{"screen": "coach_clients"}`. С `client_id`
    (банер «новый клиент») приложение поверх списка открывает карточку этого
    клиента; старые сборки лишний ключ не читают и открывают список. Без него —
    «клиент закрыл доступ»: карточки уже нет, остаётся список."""
    route: dict = {"screen": SCREEN_COACH_CLIENTS}
    if client_id is not None:
        route["client_id"] = int(client_id)
    return route


# Связка тренер ↔ атлет разорвана (api_v1_coach.revoke_my_coach /
# remove_client и те же кнопки в боте, coach_notify.deliver_unlinked).
# Тренеру — «клиент закрыл доступ», банер ведёт в «Мои клиенты», где неделю
# стоит серая строка; атлету — «тренер больше не ведёт тебя», банер ведёт в
# последнюю программу от этого тренера, если она у атлета есть.
COACH_CLIENT_LEFT = "coach_client_left"
COACH_UNLINKED = "coach_unlinked"

# Тренеру: его клиент закончил тренировку (coach_notify.deliver_client_workout).
COACH_CLIENT_WORKOUT = "coach_client_workout"


def coach_client_workout_route(client_id: int, workout_id: int) -> dict:
    """Маршрут банера «клиент закончил тренировку»: `{"screen":
    "coach_clients", "client_id": <id>, "workout_id": <id>}`. Экран — тот же,
    что у «новый клиент»: сборки, которые `workout_id` не знают, открывают
    карточку клиента (там эта тренировка первой в списке); новые — саму
    тренировку поверх карточки."""
    route = coach_clients_route(client_id)
    route["workout_id"] = int(workout_id)
    return route


# Веха «смотри, как ты вырос» (engagement._send_you_video_pushes): неделя,
# месяц, 3 месяца, полгода и год с первой законченной тренировки. Не категория
# ротации: на каждую веху один текст, у русского — в роде атлета (users.gender,
# ICU select; пол не выбран — нейтральная фраза без рода). Банер ведёт в
# видео «как ты рос» (`{"screen": "you_video", "days": 30}`): `days` — веха,
# до которой приложение крутит историю (GET /v1/dashboard/timeline). Старые
# сборки экран не знают и просто открываются.
SCREEN_YOU_VIDEO = "you_video"

# Веха (дней с первой тренировки) → часть ключа каталога
# push.ios.you_video.<часть>.title / .body.
YOU_VIDEO_COPY_KEYS: dict[int, str] = {
    7: "week",
    30: "month",
    90: "three_months",
    180: "half_year",
    365: "year",
}


def you_video_alert(days: int, gender: Optional[str]) -> tuple[str, str]:
    """(title, body) банера о вехе `days` на языке вокруг (i18n.use_lang у
    вызывающего). `gender` — users.gender: 'male'/'female' или None."""
    key = YOU_VIDEO_COPY_KEYS[days]
    title = i18n.t(f"push.ios.you_video.{key}.title")
    body = i18n.t(f"push.ios.you_video.{key}.body", gender=gender or "none")
    return title, body


def you_video_route(days: int) -> dict:
    """Маршрут банера о вехе: `{"screen": "you_video", "days": <веха>}`."""
    return {"screen": SCREEN_YOU_VIDEO, "days": int(days)}


# «Итоги года» (engagement._send_year_review_pushes): банер ведёт на экран
# итога года — `{"screen": "year_review", "year": <год>}`.
SCREEN_YEAR_REVIEW = "year_review"


def year_review_alert(year: int) -> tuple[str, str]:
    """(title, body) банера итога года на языке вокруг (use_lang у вызывающего)."""
    return i18n.t("push.ios.year_review.title"), i18n.t("push.ios.year_review.body", year=year)


def year_review_route(year: int) -> dict:
    return {"screen": SCREEN_YEAR_REVIEW, "year": int(year)}


# Пуши про фичи, которыми атлет ещё не пользовался (engagement.FEATURES). Не
# категории ротации: у каждой фичи один короткий текст
# (push.ios.feature.<фича>.title|body). Банер ведёт в саму фичу:
# `{"screen": "feature", "target": <цель>}`. Цели плиток и видео — те же
# строки, что у кнопки «Попробовать» в «Что нового» (whats_new.CTA_TARGETS,
# в приложении `WhatsNewTarget`), так что приложению хватит одного разбора на
# обе дороги; `standing` и `ai_program` — новые цели того же списка. Сборка,
# которая экран `feature` не знает, по тапу просто открывается (см. выше).
SCREEN_FEATURE = "feature"


def feature_alert(feature: str) -> tuple[str, str]:
    """(title, body) банера о фиче на языке вокруг (use_lang у вызывающего)."""
    return i18n.t(f"push.ios.feature.{feature}.title"), i18n.t(f"push.ios.feature.{feature}.body")


def feature_route(feature: str) -> dict:
    """Маршрут банера о фиче: `{"screen": "feature", "target": <фича>}`."""
    return {"screen": SCREEN_FEATURE, "target": feature}
