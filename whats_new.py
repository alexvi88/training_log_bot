"""«Что нового» — сторис из 3–5 слайдов в приложении после обновления.

Анонс живёт здесь, в коде, а не в сборке приложения: новый анонс уезжает
деплоем сервера, без релиза в App Store. Приложение спрашивает
`GET /v1/app/whats-new` (api_v1_whats_new.py) на входе и показывает сторис
один раз; «досмотрел или закрыл» — `POST /v1/app/whats-new/{id}/seen`, отметка
на аккаунт (`whats_new_seen`), так что второй телефон того же атлета анонс не
повторяет.

Слайд — картинка, заголовок, одна строка тренера и кнопка «Попробовать»,
которая ведёт прямо в фичу. Куда — `cta`, короткий закрытый список
(`CTA_TARGETS`), который знает приложение; неизвестную цель приложение прячет
вместе с кнопкой, а не роняет разбор. Новая цель — сначала сюда и в
приложение (`WhatsNewTarget`), потом в анонс.

Кому анонс НЕ показывается:
- аккаунту, заведённому в день старта анонса или позже: новичок видит фичи в
  онбординге и в «Инструментах», сторис «что нового» ему не про новое;
- сборке приложения ниже `min_build` (номер сборки — из `X-App-Version`
  «1.0.15 (192)»), если анонс ведёт в экран, которого в старой сборке нет;
- после отметки «видел» с любого устройства.
Идущую тренировку и первый запуск после входа держит само приложение.

Плашка «NEW» на плитке фичи — `new_features` в том же ответе: цели из анонсов,
стартовавших не раньше `NEW_BADGE_DAYS` дней назад; после первого тапа по
плитке её гасит приложение (память на аккаунт в телефоне).

Тексты — ключи `whats_new.<анонс>.<слайд>.title|text` во всех восьми
каталогах; собираются при каждом запросе на языке атлета (`i18n.t`), здесь
хранятся только ключи — язык первого запроса не замерзает.

Картинки — готовые рисунки тренера, которые сервер уже раздаёт (обложки
гайдов `media/guides/`, `/v1/media/guides/...`): нового генератора нет.
"""

from __future__ import annotations

import datetime as dt
import os
import re
from dataclasses import dataclass
from typing import Any, Optional

import i18n

# Цели кнопки «Попробовать» — экраны, которые приложение умеет открыть само.
# future_you — «Ты через год», physique_check — «Оценка формы» (обе — плитки
# «Инструментов»), video_review — разбор техники по видео у тренера,
# coach_client_score — «Оценка» клиента на вкладке «Клиенты» у живого тренера.
CTA_FUTURE_YOU = "future_you"
CTA_PHYSIQUE_CHECK = "physique_check"
CTA_VIDEO_REVIEW = "video_review"
CTA_COACH_CLIENT_SCORE = "coach_client_score"
CTA_TARGETS = frozenset({CTA_FUTURE_YOU, CTA_PHYSIQUE_CHECK, CTA_VIDEO_REVIEW, CTA_COACH_CLIENT_SCORE})

# Кому слайд: всем или только живому тренеру (назвался тренером — есть
# `coach_profiles`, тот же признак, что `is_coach` в `GET /v1/coach`).
AUDIENCE_ALL = "all"
AUDIENCE_COACH = "coach"
AUDIENCES = frozenset({AUDIENCE_ALL, AUDIENCE_COACH})

# Сколько дней после старта анонса на плитке его фичи висит «NEW».
NEW_BADGE_DAYS = 14

# Слайдов в сторис: меньше — не сторис, больше — не досматривают.
MIN_SLIDES = 3
MAX_SLIDES = 5


@dataclass(frozen=True)
class Slide:
    """Слайд анонса. `key` — его часть ключа текста
    (`whats_new.<анонс>.<key>.title|text`), `image` — путь медиа сервера,
    `cta` — цель кнопки или None (слайд без кнопки)."""

    key: str
    image: str
    cta: Optional[str] = None
    audience: str = AUDIENCE_ALL


@dataclass(frozen=True)
class Announcement:
    """Анонс: активен с `starts` по `ends` включительно (сутки UTC)."""

    id: str
    starts: dt.date
    ends: dt.date
    slides: tuple[Slide, ...]
    min_build: Optional[int] = None


def _guide_image(slug: str) -> str:
    # Путь обложки гайда — та же форма, что `guide_stories.cover_path`, раздаёт
    # `/v1/media/guides/…`. Что файл лежит в `media/guides/`, держит тест
    # (tests/test_whats_new.py): модуль не тянет guide_stories, его импортирует
    # product_metrics ради белого списка событий.
    return f"/media/guides/{slug}.jpg"


# Скрины самих фич (владелец, 13.12.2026: «в сторис надо бы скрины») — кадры
# витрины App Store (`StoreScreenshotsTests`), по файлу на язык:
# `media/whats_new/<слаг>.<язык>.jpg`, раздаёт `/v1/media/whats-new/…`. Сняты все
# восемь языков; языка без своего кадра — английский.
WHATS_NEW_MEDIA_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "media", "whats_new")
_SCREEN_PREFIX = "screen:"
_SCREEN_FALLBACK_LANG = "en"


def _screen_image(slug: str) -> str:
    return _SCREEN_PREFIX + slug


def resolve_image(image: str, lang: Optional[str]) -> str:
    """Путь картинки слайда для языка атлета. Обложки гайдов — как есть; скрин
    фичи — свой кадр языка, нет его — английский."""
    if not image.startswith(_SCREEN_PREFIX):
        return image
    slug = image[len(_SCREEN_PREFIX):]
    for code in (lang, _SCREEN_FALLBACK_LANG):
        if code and os.path.isfile(os.path.join(WHATS_NEW_MEDIA_DIR, f"{slug}.{code}.jpg")):
            return f"/media/whats-new/{slug}.{code}.jpg"
    return f"/media/whats-new/{slug}.{_SCREEN_FALLBACK_LANG}.jpg"


# Реестр. Новый анонс — новая запись сверху; старые не удаляются, пока их id
# лежат в `whats_new_seen` (по ним ничего не ломается, просто окно прошло).
ANNOUNCEMENTS: tuple[Announcement, ...] = (
    Announcement(
        id="2026_12_future_physique",
        # Сразу с выходом сборки со сторис (владелец, 13.12: «при первом
        # заходе с новой сборкой»): окно открыто с 12.12, старые сборки
        # ручку не зовут — первый показ и есть первый заход на 192+.
        starts=dt.date(2026, 12, 12),
        ends=dt.date(2027, 1, 31),
        slides=(
            # Тренер с дневником — «смотри, что я завёл»; кнопки нет.
            Slide("intro", _guide_image("how-to-keep-a-workout-log")),
            # Скрин «Ты через год»: сейчас / год по фото.
            Slide("future_you", _screen_image("future_you"), CTA_FUTURE_YOU),
            # Скрин «Оценки формы»: фото, жир, мышцы.
            Slide("physique_check", _screen_image("physique_check"), CTA_PHYSIQUE_CHECK),
        ),
    ),
)

_BUILD = re.compile(r"\((\d+)\)")


def app_build(header: Optional[str]) -> Optional[int]:
    """Номер сборки из `X-App-Version` («1.0.15 (192)» → 192); нет — None."""
    if not header:
        return None
    match = _BUILD.search(header)
    return int(match.group(1)) if match else None


def by_id(announcement_id: str) -> Optional[Announcement]:
    return next((a for a in ANNOUNCEMENTS if a.id == announcement_id), None)


def is_live(announcement: Announcement, today: dt.date) -> bool:
    return announcement.starts <= today <= announcement.ends


# Новичок видит анонс не в день регистрации, а со следующего дня: в первый
# день у него онбординг, и сторис поверх него — шум (владелец: «хотя бы через
# день»). Аккаунт, заведённый после старта анонса, тоже его получает — фичи
# для него такие же новые.
MIN_ACCOUNT_AGE_DAYS = 1


def _account_old_enough(created_at: Optional[str], today: dt.date) -> bool:
    """Аккаунту не меньше `MIN_ACCOUNT_AGE_DAYS` календарных дней. Даты нет
    (битая строка) — считаем старым: анонс лучше показать лишний раз, чем
    потерять."""
    if not created_at:
        return True
    return created_at[:10] <= (today - dt.timedelta(days=MIN_ACCOUNT_AGE_DAYS)).isoformat()


def _visible_slides(announcement: Announcement, *, is_coach: bool) -> list[Slide]:
    return [s for s in announcement.slides if s.audience == AUDIENCE_ALL or (is_coach and s.audience == AUDIENCE_COACH)]


def pick(
    *,
    today: dt.date,
    created_at: Optional[str],
    seen: set[str],
    build: Optional[int],
    is_coach: bool,
) -> Optional[tuple[Announcement, list[Slide]]]:
    """Анонс, который этому атлету показать сейчас, и его слайды; None — нечего.
    Первым идёт самый свежий из подходящих."""
    for announcement in sorted(ANNOUNCEMENTS, key=lambda a: a.starts, reverse=True):
        if announcement.id in seen or not is_live(announcement, today):
            continue
        if not _account_old_enough(created_at, today):
            continue
        if announcement.min_build is not None and (build is None or build < announcement.min_build):
            continue
        slides = _visible_slides(announcement, is_coach=is_coach)
        if len(slides) < MIN_SLIDES:
            continue
        return announcement, slides[:MAX_SLIDES]
    return None


def preview(*, is_coach: bool) -> Optional[tuple[Announcement, list[Slide]]]:
    """Самый свежий анонс без проверок «видел», возраста аккаунта и окна —
    только своим аккаунтам (`?preview=1`): прогон скриншотов и проверка
    текстов до старта анонса."""
    for announcement in sorted(ANNOUNCEMENTS, key=lambda a: a.starts, reverse=True):
        slides = _visible_slides(announcement, is_coach=is_coach)
        if slides:
            return announcement, slides[:MAX_SLIDES]
    return None


def new_features(*, today: dt.date, build: Optional[int], is_coach: bool) -> list[str]:
    """Цели, у плиток которых сейчас «NEW»: анонс стартовал не раньше
    `NEW_BADGE_DAYS` дней назад. Не зависит от «видел» — плашку гасит тап."""
    found: list[str] = []
    for announcement in ANNOUNCEMENTS:
        if not announcement.starts <= today < announcement.starts + dt.timedelta(days=NEW_BADGE_DAYS):
            continue
        if announcement.min_build is not None and (build is None or build < announcement.min_build):
            continue
        for slide in _visible_slides(announcement, is_coach=is_coach):
            if slide.cta and slide.cta not in found:
                found.append(slide.cta)
    return found


def text_key(announcement: Announcement, slide: Slide, part: str) -> str:
    return f"whats_new.{announcement.id}.{slide.key}.{part}"


def slide_json(announcement: Announcement, slide: Slide) -> dict[str, Any]:
    return {
        "id": slide.key,
        "title": i18n.t(text_key(announcement, slide, "title")),
        "text": i18n.t(text_key(announcement, slide, "text")),
        "image": resolve_image(slide.image, i18n.get_lang()),
        "cta": {"target": slide.cta, "label": i18n.t("whats_new.cta.try")} if slide.cta else None,
    }


def announcement_json(announcement: Announcement, slides: list[Slide]) -> dict[str, Any]:
    return {"id": announcement.id, "slides": [slide_json(announcement, s) for s in slides]}
