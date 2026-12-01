"""Разовые релизные рассылки: сначала админу на проверку, потом всем.

Зачем отдельный механизм, когда есть `/broadcast` и ежедневные пуши:

* `/broadcast` — ручной от начала до конца: админ должен сам написать текст,
  сам собрать кнопки (а инлайн-кнопки он собрать и не может) и сам нажать
  «Отправить». Релиз выкатывается мержем, и текст с кнопками должен приехать
  вместе с кодом фичи, а не набираться руками в чате.
* Ежедневный пуш (`engagement.py`) — реакция на сигнал в дневнике (пропуск,
  серия, звание). Релиз ни на какой сигнал не опирается: он про продукт, а не
  про атлета, и приходит один раз всем.

## Как это идёт по шагам

1. Бот поднялся после мержа. Через минуту он присылает анонс **админу** — ровно
   в том виде, в каком его увидят люди: та же картинка, тот же текст, те же
   рабочие кнопки. Следом — короткая справка «уйдёт N получателям» с двумя
   кнопками: разослать или отклонить.
2. Админ тыкает кнопки анонса и проверяет, что они ведут куда надо. Это живые
   кнопки, а не картинка кнопок: они запускают те же сценарии, что у всех.
3. Админ жмёт «Разослать всем» — и рассылка идёт. Или «Не надо» — и она больше
   не всплывает.

Ни один шаг не держится в памяти процесса: состояние лежит в
`announcement_state`, а факт доставки конкретному человеку — строкой в
`pushes` с ключом рассылки в `category`. Поэтому перезапуск контейнера на
любом шаге ничего не ломает: анонс на проверке не показывается админу второй
раз, одобренная рассылка продолжается с того места, где оборвалась, а
получивший релиз не получит его снова.

Звук. Весь бот стоит на `DefaultBotProperties(disable_notification=True)`,
рассылка это наследует. Тихих часов тут нет намеренно: пояс у большинства
неизвестен (см. разбор в engagement.py), а беззвучное сообщение никого не
разбудит — ждать до утра ради этого не за чем.

## App-only атлеты (Sign in with Apple без Telegram)

`list_announcement_recipients` отдаёт получателей общим списком — телеграмных
и app-only вперемешку (см. db.create_app_only_user: у app-only telegram_id из
отрицательного диапазона, `telegram_linked = 0`, чата с ботом нет вовсе).
Раньше `send_announcement` этого не различал и для app-only честно пытался
`bot.send_message`/`send_photo` в несуществующий чат: Telegram отвечал
ошибкой на каждого такого человека, `record_push` не писался, и на
следующем перезапуске рассылка пыталась снова — а сам атлет анонс вообще не
получал, хотя у него есть свой канал (APNs, см. engagement.py
`_send_apns_push`), просто это не Telegram.

Ветвление — по `users.telegram_linked`, тот же признак, каким engagement.py
уже отличает app-only от обычных в `_deliver`. У app-only анонс уходит
только в APNs (`_send_apns_announcement`) — Telegram-попытки для него нет
вовсе, значит и дублировать анонс телеграмному каналу нечем. У обычных всё
как раньше: только Telegram, без APNs — у них уже есть рабочая доставка, и
класть баннер туда же означало бы получить один и тот же релиз дважды.
Во «Уведомления» приложения (inbox.py) анонс ложится обоим, у кого
приложение есть: app-only — вместе с баннером, телеграмному — строкой без
баннера, после доставки в Telegram (см. `_send_apns_announcement`).
`record_push` пишется в обоих случаях (даже если APNs не настроен или
устройство не привязано) — ровно как в engagement.py: без отметки о
доставке следующий тик рассылки увидит того же app-only человека как
неотправленного и попробует снова, раз за разом.

Баннер — генерический, `push_ios.ANNOUNCEMENT`: один и тот же текст
("в дневнике что-то новое") для любого анонса, а не текст самого релиза —
у APNs нет подписи к фото, и заводить отдельный короткий пул под каждый
`ann.key` незачем (см. докстринг `push_ios.ANNOUNCEMENT`).
"""

import asyncio
import datetime as dt
import hashlib
import logging
import os
from dataclasses import dataclass, field
from typing import Callable

from aiogram import Bot
from aiogram.exceptions import TelegramAPIError, TelegramForbiddenError, TelegramRetryAfter
from aiogram.types import FSInputFile

import config
import db
import i18n
import inbox
import keyboards
import push_ios

logger = logging.getLogger(__name__)

# Telegram's hard limit on a photo caption.
CAPTION_LIMIT = 1024
# Пауза между отправками — тот же лимит ~30 сообщений в секунду, что у
# /broadcast и у ежедневных пушей.
SEND_DELAY = 0.05
# Ждём, пока поллинг встанет на ноги, и только потом трогаем админа: первым
# делом после старта бот должен отвечать живым людям.
STARTUP_DELAY_SECONDS = 60

# Состояния рассылки в `announcement_state`.
STATUS_PREVIEW = "preview"  # показана админу, ждёт добра
STATUS_APPROVED = "approved"  # добро есть: идёт или будет продолжена на следующем старте
STATUS_DECLINED = "declined"  # отклонена, больше не всплывает


@dataclass
class Announcement:
    """Одна разовая рассылка.

    `key` — он же `pushes.category`, менять у уже отправленной нельзя: новый
    ключ означает «это другая рассылка», и она уйдёт всем повторно.

    `buttons` — пары (текст, callback_data). Кнопка ведёт прямо в ту фичу, про
    которую сообщение: релиз без входа в него — это анонс, который человеку
    надо ещё пойти и найти.

    `available` — рассылка ждёт, пока фича реально включена в этом развороте.
    Пуш обязан быть правдой (TONE_OF_VOICE.md): обещать разбор видео там, где
    он не подключён, нельзя.

    `lang` — кому уйдёт: `None` значит всем, иначе только тем, у кого интерфейс
    на этом языке; «en» — всем нерусским (см. `_recipients`). Текст здесь один на рассылку, поэтому двуязычный анонс — это
    две записи с разными `key` и своим `lang` у каждой, а не одна с двумя
    текстами: ключ и так уже единица дедупликации доставки.
    """

    key: str
    text: str
    buttons: list[tuple[str, str]]
    image: str | None = None
    available: Callable[[], bool] = lambda: True
    parse_mode: str | None = "HTML"
    lang: str | None = None
    # Закрепить сообщение в чате с ботом после отправки (тихо, без второго
    # уведомления). Для анонсов, которые должны висеть сверху и дальше —
    # например, ссылка на приложение. Не закрепилось — анонс всё равно
    # доставлен: закреп — украшение, а не условие доставки.
    pin: bool = False
    # Не слать тем, у кого приложение уже стоит: app-only аккаунтам и
    # телеграмным с привязанным iOS-устройством. Анонс «скачай приложение»
    # человеку с приложением — шум. Таким пишем отметку доставки без
    # отправки, чтобы следующий прогон их не трогал.
    skip_app_users: bool = False
    # Не слать app-only аккаунтам (вход через Apple, без Telegram): у них
    # анонс ушёл бы только общим баннером APNs «в дневнике что-то новое», а
    # ведёт он наружу, в Telegram. Отметку доставки пишем, чтобы не повторять.
    telegram_only: bool = False
    _file_id: list[str] = field(default_factory=list, repr=False)


RELEASE_AI_PROGRAMS_AND_VIDEO = Announcement(
    key="release_ai_programs_and_video",
    text=(
        "ПРИВЕТ АТЛЕТ! Я подрос в двух местах.\n\n"
        "🤖 <b>Составляю программы.</b> Задам пару вопросов — про дни, инвентарь "
        "и цель — и соберу сплит: упражнения, подходы, повторы, как прибавлять. "
        "Стартовые веса подскажу по твоей истории. Не по тебе — скажи словами, "
        "переделаю.\n\n"
        "🎥 <b>Смотрю технику по видео.</b> Пришли ролик подхода, снятый сбоку, — "
        "гляну траекторию, спину и колени и скажу, что править первым.\n\n"
        "Обе штуки уже работают. Выбирай, с чего начнём."
    ),
    # Кнопки ведут в те же сценарии, что и из меню, но своими callback'ами:
    # экранные кнопки встают на место сообщения, с которого их нажали, а
    # рассылку съедать нельзя — под ней вторая кнопка, и человек к ней вернётся.
    buttons=[
        ("🤖 Собрать программу", "ann:buildprog"),
        ("🎥 Разобрать видео", "ai:videohint"),
    ],
    # Файла может и не быть: тогда уходит текстом. Картинку под релиз кладём
    # сюда же — промпт для генерации в docs/release_ai_programs_and_video.md.
    image=os.path.join(os.path.dirname(__file__), "media", "push", "release_ai_programs_and_video.jpg"),
    available=config.video_analysis_available,
)

RELEASE_AI_TRAINER_ACTIONS = Announcement(
    key="release_ai_trainer_actions",
    text=(
        "ПРИВЕТ АТЛЕТ! Теперь умею не только отвечать — умею и делать сам.\n\n"
        "⚖️ <b>Пишу вес.</b> «Вешу 78.4» — ляжет в дневник веса, «вчера было 78.9» — "
        "запишу задним числом.\n\n"
        "⚙️ <b>Завожу и правлю упражнения.</b> «Заведи упражнение...», «перенеси "
        "жим в ГРУДЬ», «переименуй становую в сумо», «убери приседания из списка».\n\n"
        "🗂 <b>Управляю программами.</b> «Скопируй Верх/низ», «объедини две ...», "
        "«удали старую», «поделись программой с другом».\n\n"
        "Под каждым таким ответом — кнопка отката, если передумал. И всё это можно "
        "наговорить голосом — жми 🎙 и говори, как обычно."
    ),
    buttons=[("🤖 Спросить тренера", "menu:ai")],
)

# Каталог ботов, где у дневника карточка с оценкой: просьба поставить звёзды
# ведёт ровно туда, кнопкой-ссылкой.
BOTS_ARCHIVE_URL = "https://t.me/BotsArchive/3941"

RATE_BOTS_ARCHIVE_RU = Announcement(
    key="rate_bots_archive_ru",
    lang="ru",
    text=(
        "ПРИВЕТ АТЛЕТ! Просьба не по железу, а по самому боту.\n\n"
        "Если дневник тебе зашёл — поставь ему 5 звёзд в каталоге ботов. "
        "Так его находят другие, и мне легче тянуть проект дальше.\n\n"
        "Полминуты твоего времени — и обратно к штанге."
    ),
    buttons=[("⭐ Оценить в каталоге", BOTS_ARCHIVE_URL)],
)

RATE_BOTS_ARCHIVE_EN = Announcement(
    key="rate_bots_archive_en",
    lang="en",
    text=(
        "HEY ATHLETE! A favour that's not about the iron — it's about the bot.\n\n"
        "If the log works for you, give it 5 stars in the bot catalog. "
        "That's how other people find it, and it keeps the project going.\n\n"
        "Half a minute, then back to the bar."
    ),
    buttons=[("⭐ Rate it in the catalog", BOTS_ARCHIVE_URL)],
)

# Релиз iOS-приложения в App Store. Ждёт, пока на развороте задан
# APP_STORE_URL (`available`): кнопка без ссылки ведёт в никуда. Закрепляется
# в чате — ссылка на приложение нужна и потом, а не только в день релиза.
# Тем, у кого приложение уже стоит, не уходит (`skip_app_users`).
RELEASE_IOS_APP_RU = Announcement(
    key="release_ios_app_ru",
    lang="ru",
    text=(
        "ПРИВЕТ АТЛЕТ! Я теперь и на iPhone.\n\n"
        "📱 <b>Дневник в App Store.</b> Тот же тренер, та же история: войди "
        "через Telegram — и все твои тренировки уже там.\n\n"
        "⏱ Подход записываешь в пару касаний — прямо с экрана блокировки, "
        "не открывая приложение. Отдых считаю там же.\n"
        "📈 Прогресс, рекорды и программы — на одном экране.\n"
        "🤖 Спросить меня можно и там, голосом тоже.\n\n"
        "Бот никуда не уходит: пиши здесь или там — дневник один."
    ),
    buttons=[("📱 Скачать в App Store", config.APP_STORE_URL)],
    available=lambda: config.app_store_url() is not None,
    pin=True,
    skip_app_users=True,
)

RELEASE_IOS_APP_EN = Announcement(
    key="release_ios_app_en",
    lang="en",
    text=(
        "HEY ATHLETE! I'm on iPhone now.\n\n"
        "📱 <b>The log is on the App Store.</b> Same coach, same history: sign in "
        "with Telegram and all your workouts are already there.\n\n"
        "⏱ Log a set in a couple of taps — right from the lock screen, without "
        "opening the app. I count your rest there too.\n"
        "📈 Progress, records and programs on one screen.\n"
        "🤖 You can ask me there as well, by voice too.\n\n"
        "The bot stays: log here or there — it's one diary."
    ),
    buttons=[("📱 Get it on the App Store", config.APP_STORE_URL)],
    available=lambda: config.app_store_url() is not None,
    pin=True,
    skip_app_users=True,
)

# Просьба о фидбеке напрямую владельцу. Голос тренера: говорит о том, кто
# его собирает, в третьем лице — персонаж в продукте один (TONE_OF_VOICE.md).
FEEDBACK_CONTACT_URL = "https://t.me/lexbp8"

FEEDBACK_CONTACT_RU = Announcement(
    key="feedback_contact_ru",
    lang="ru",
    text=(
        "ПРИВЕТ АТЛЕТ! Что бесит, чего не хватает, что сделать лучше — "
        "пиши разработчику напрямую: @lexbp8. Читает всё лично."
    ),
    buttons=[("✍️ Написать @lexbp8", FEEDBACK_CONTACT_URL)],
    telegram_only=True,
)

FEEDBACK_CONTACT_EN = Announcement(
    key="feedback_contact_en",
    lang="en",
    text=(
        "HEY ATHLETE! What bugs you, what's missing, what to make better — "
        "write to the developer directly: @lexbp8. Every message gets read personally."
    ),
    buttons=[("✍️ Message @lexbp8", FEEDBACK_CONTACT_URL)],
    telegram_only=True,
)

# Что ещё не разослано. Отправленную рассылку отсюда убираем — база помнит её
# и без этого списка.
ANNOUNCEMENTS: list[Announcement] = [
    RELEASE_AI_PROGRAMS_AND_VIDEO,
    RELEASE_AI_TRAINER_ACTIONS,
    RATE_BOTS_ARCHIVE_RU,
    RATE_BOTS_ARCHIVE_EN,
    RELEASE_IOS_APP_RU,
    RELEASE_IOS_APP_EN,
    FEEDBACK_CONTACT_RU,
    FEEDBACK_CONTACT_EN,
]

# Ключи рассылок, которые прямо сейчас разносятся этим процессом. Раньше этот
# же по смыслу набор жил только в handlers/admin.py и охранял лишь путь через
# кнопку «Разослать всем»; стартовая фоновая задача (run_pending_announcements,
# запускается из main.py сразу после старта) о нём не знала — если админ
# успевал одобрить рассылку и она уже шла своим циклом, а следующий деплой
# поднимал контейнер заново с тем же approved-статусом в базе, оба цикла читали
# список получателей до того, как другой успевал записать свои record_push, и
# часть людей получала анонс дважды. Набор общий для обоих путей, а проверка —
# внутри самой отправки (deliver_and_report), а не в вызывающем коде: между
# проверкой и добавлением в набор нет ни одного await, так что гонки не
# остаётся.
_sending: set[str] = set()


def is_sending(key: str) -> bool:
    """Идёт ли прямо сейчас рассылка `key` — любым из путей (ручной или стартовый)."""
    return key in _sending


def by_key(key: str) -> Announcement | None:
    return next((a for a in ANNOUNCEMENTS if a.key == key), None)


def _as_caption(text: str) -> str:
    if len(text) <= CAPTION_LIMIT:
        return text
    return text[: CAPTION_LIMIT - 1].rstrip() + "…"


def _photo(ann: Announcement) -> FSInputFile | None:
    if ann.image and os.path.exists(ann.image):
        return FSInputFile(ann.image)
    return None


async def _send_apns_announcement(
    telegram_id: int, ann: Announcement, lang: str, *, push: bool = True
) -> None:
    """Анонс во «Уведомления» и баннером (inbox.deliver) — человеку с
    приложением. Баннер — app-only атлету (см. докстринг модуля, «App-only
    атлеты»); тому, кто получил анонс в Telegram, — только строка во
    «Уведомлениях» (`push=False`), второй раз тот же релиз не звенит. Без
    приложения — ничего: inbox.deliver сам не пишет, а баннеру некуда."""
    if not await db.is_app_user(telegram_id):
        return
    title, body = await push_ios.ios_alert(telegram_id, push_ios.ANNOUNCEMENT, lang)
    await inbox.deliver(
        telegram_id, push_ios.ANNOUNCEMENT, title, body, lang=lang, push=push
    )


async def _send_one(bot: Bot, telegram_id: int, ann: Announcement):
    """Одна отправка, с одной повторной попыткой, если Telegram просит подождать.
    Возвращает ушедшее сообщение — его id идёт в `pushes.tg_message_id`, чтобы
    нажатие кнопки под анонсом считалось тапом по пушу."""
    kb = keyboards.announcement_keyboard(ann.buttons)
    photo = ann._file_id[0] if ann._file_id else _photo(ann)
    if photo is None:
        kwargs = dict(chat_id=telegram_id, text=ann.text, reply_markup=kb, parse_mode=ann.parse_mode)
        send = bot.send_message
    else:
        kwargs = dict(
            chat_id=telegram_id,
            photo=photo,
            caption=_as_caption(ann.text),
            reply_markup=kb,
            parse_mode=ann.parse_mode,
        )
        send = bot.send_photo
    try:
        message = await send(**kwargs)
    except TelegramRetryAfter as e:
        await asyncio.sleep(e.retry_after)
        message = await send(**kwargs)
    # Telegram отдаёт file_id после первой загрузки; дальше по базе едет он, а
    # не файл — картинка у всех одна.
    if photo is not None and not ann._file_id and getattr(message, "photo", None):
        ann._file_id.append(message.photo[-1].file_id)
    if ann.pin:
        await _pin(bot, telegram_id, message, ann)
    return message


async def _pin(bot: Bot, telegram_id: int, message, ann: Announcement) -> None:
    """Закрепить анонс в чате с ботом — тихо. Не вышло — анонс всё равно
    доставлен, ошибку только пишем в лог (см. `Announcement.pin`)."""
    message_id = getattr(message, "message_id", None)
    if message_id is None:
        return
    try:
        await bot.pin_chat_message(
            chat_id=telegram_id, message_id=message_id, disable_notification=True
        )
    except TelegramAPIError:
        logger.warning("Announcement %s: could not pin for user %s", ann.key, telegram_id)


# Анонс приложения для новичка: релиз разослан тем, кто был в боте на момент
# одобрения (cutoff в db.list_announcement_recipients), а пришедший позже
# закрепа «📱 Дневник в App Store» не видел вовсе. Ему то же сообщение уходит
# сразу после выбора языка (handlers/workout.onboarding_language_set) — тем же
# текстом, теми же кнопками и с той же отметкой в `pushes` под ключом
# рассылки: дубля не будет ни от рассылки, ни от второго тапа.
APP_ANNOUNCEMENTS = (RELEASE_IOS_APP_RU, RELEASE_IOS_APP_EN)
# Двойной тап по языку — два апдейта почти разом; отметка в `pushes` пишется
# после отправки, и без этого набора оба увидели бы «ещё не уходило».
_newcomer_app_sending: set[int] = set()


def app_announcement_for(lang: str | None) -> Announcement:
    """Русский — русским, остальным английский: своего текста у рассылки нет
    (то же правило, что у `_recipients`)."""
    return RELEASE_IOS_APP_RU if lang == "ru" else RELEASE_IOS_APP_EN


async def send_app_to_newcomer(bot: Bot, telegram_id: int, lang: str | None) -> bool:
    """Прислать новичку анонс приложения и тихо закрепить его.

    Раз на человека: стоит отметка любой из языковых версий — молчим. Не
    шлём, пока на развороте нет ссылки на App Store (`available`), и тем, у
    кого приложение уже есть (`_not_for`). Закреп — `_pin`, ошибки которого и
    так только в лог. Сбой отправки онбординг не роняет: приветствие важнее.
    Возвращает, ушло ли сообщение."""
    ann = app_announcement_for(lang)
    if not ann.available() or telegram_id in _newcomer_app_sending:
        return False
    _newcomer_app_sending.add(telegram_id)
    try:
        for known in APP_ANNOUNCEMENTS:
            if await db.has_announcement_push(telegram_id, known.key):
                return False
        if await _not_for(ann, telegram_id, await db.get_user(telegram_id)):
            return False
        try:
            message = await _send_one(bot, telegram_id, ann)
        except Exception:
            logger.exception("Newcomer app announcement failed for user %s", telegram_id)
            return False
        await db.record_push(
            telegram_id, ann.key, ann.text, dt.date.today().isoformat(),
            tg_message_id=getattr(message, "message_id", None),
        )
        return True
    finally:
        _newcomer_app_sending.discard(telegram_id)


async def _has_app(telegram_id: int, user) -> bool:
    """Приложение у человека уже стоит: app-only аккаунт или привязанный
    iOS-девайс (см. `Announcement.skip_app_users`)."""
    if user is not None and not user["telegram_linked"]:
        return True
    return bool(await db.get_push_tokens(telegram_id, "ios"))


async def _not_for(ann: Announcement, telegram_id: int, user) -> bool:
    """Этому атлету релиз не нужен: приложение уже стоит (`skip_app_users`)
    или чата с ботом нет (`telegram_only`). Одно правило на рассылку и на
    счётчик в превью — иначе админ видел число больше, чем уйдёт."""
    app_only = user is not None and not user["telegram_linked"]
    return (ann.skip_app_users and await _has_app(telegram_id, user)) or (
        ann.telegram_only and app_only
    )


async def _recipients(ann: Announcement) -> list[int]:
    """Кому ещё не уходило. Английский анонс — всем нерусским: испанцу или
    немцу английский текст понятнее русского, а своего у рассылки нет (то же
    правило, что у /broadcast, handlers/admin._broadcast_audience). Раньше их
    хранили как «en», теперь у каждого свой язык, и фильтр `lang = 'en'`
    молча оставлял их без релизов."""
    if ann.lang != "en":
        return await db.list_announcement_recipients(ann.key, ann.lang)
    ids: list[int] = []
    for lang in i18n.SUPPORTED:
        if lang != "ru":
            ids += await db.list_announcement_recipients(ann.key, lang)
    return ids


async def count_pending(ann: Announcement) -> int:
    """Сколько человек реально получат релиз: ещё не получали и он им нужен."""
    count = 0
    for telegram_id in await _recipients(ann):
        if not await _not_for(ann, telegram_id, await db.get_user(telegram_id)):
            count += 1
    return count


# ---------- шаг 1: показать админу ----------


async def send_preview(bot: Bot, ann: Announcement) -> bool:
    """Прислать админу сам анонс и под ним — кнопки «разослать / не надо».

    Превью — это не описание рассылки, а она сама: тот же текст, та же
    картинка, те же рабочие кнопки. Проверять анонс по его пересказу
    бессмысленно — сломанную кнопку так не увидишь.
    """
    if not config.ADMIN_ID:
        logger.warning("Announcement %s has nobody to approve it: ADMIN_ID is not set", ann.key)
        return False
    try:
        await _send_one(bot, config.ADMIN_ID, ann)
    except TelegramAPIError:
        logger.exception("Failed to show announcement %s to admin", ann.key)
        return False
    # Показ админу — это и есть его экземпляр релиза: отмечаем доставку, иначе
    # он получит то же самое второй раз вместе со всеми. Повторный показ
    # (/announce) новой отметки не пишет — она уже стоит.
    if not await db.has_announcement_push(config.ADMIN_ID, ann.key):
        await db.record_push(config.ADMIN_ID, ann.key, ann.text, dt.date.today().isoformat())
    pending = await count_pending(ann)
    try:
        await bot.send_message(
            config.ADMIN_ID,
            f"👆 Так релиз «{ann.key}» увидят атлеты. Кнопки под ним рабочие — потыкай.\n\n"
            f"Разослать {pending} получателям?",
            reply_markup=keyboards.yes_no_keyboard(
                f"admin:ann:go:{ann.key}",
                f"admin:ann:no:{ann.key}",
                yes_text="📢 Разослать всем",
                no_text="Не надо",
            ),
        )
    except TelegramAPIError:
        logger.exception("Failed to show announcement %s to admin", ann.key)
        return False
    await db.set_announcement_status(ann.key, STATUS_PREVIEW, text_hash=text_hash(ann))
    return True


def text_hash(ann: Announcement) -> str:
    """Отпечаток того, что видел админ. Меняется вместе с текстом и кнопками —
    и кнопка, ведущая не туда, тоже стоит повторной проверки."""
    payload = ann.text + "|" + "|".join(f"{label}>{data}" for label, data in ann.buttons)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


# ---------- шаг 2: разослать ----------


async def send_announcement(bot: Bot, ann: Announcement) -> tuple[int, int, int]:
    """Разослать всем, кому ещё не уходило. Возвращает (доставлено, заблокировали, ошибок).

    Каждая ошибка Telegram остаётся внутри цикла: это проход по всей базе, и
    исключение наружу означало бы, что все, кто стоял в очереди после
    удалённого чата, не получат релиз вообще — до следующего деплоя.
    """
    recipients = await _recipients(ann)
    if not recipients:
        return 0, 0, 0
    logger.info("Announcement %s: %s recipients pending", ann.key, len(recipients))
    sent = blocked = failed = 0
    today = dt.date.today().isoformat()
    for telegram_id in recipients:
        user = await db.get_user(telegram_id)
        if await _not_for(ann, telegram_id, user):
            # Не отправка, а отметка «этому не нужно» — иначе следующий прогон
            # снова увидит его неотправленным. В счёт доставленных не идёт.
            await db.record_push(telegram_id, ann.key, ann.text, today, channel=None)
            continue
        if user is not None and not user["telegram_linked"]:
            # App-only атлет — чата с ботом нет, Telegram-попытка тут ничего
            # не доставит, только оставит ошибку в логе на каждого такого
            # человека каждый прогон (см. докстринг модуля). Единственный
            # канал у него — APNs, и она не должна ронять всю рассылку тем,
            # кто идёт за ним по списку.
            try:
                await _send_apns_announcement(telegram_id, ann, user["lang"])
            except Exception:
                logger.exception("Announcement %s: APNs banner failed for user %s", ann.key, telegram_id)
            sent += 1
            await db.record_push(telegram_id, ann.key, ann.text, today, channel=None)
            continue
        try:
            message = await _send_one(bot, telegram_id, ann)
        except TelegramForbiddenError:
            # Человек заблокировал бота. Гасим тумблер, как это делает
            # ежедневный пуш, — иначе он остаётся в пуле каждой следующей
            # рассылки навсегда.
            blocked += 1
            await db.update_user(telegram_id, pushes_enabled=0)
            continue
        except TelegramAPIError:
            # Отметку не пишем: не дошло — попробуем на следующем старте.
            failed += 1
            logger.exception("Announcement %s failed for user %s", ann.key, telegram_id)
            continue
        sent += 1
        await db.record_push(
            telegram_id, ann.key, ann.text, today,
            tg_message_id=getattr(message, "message_id", None),
        )
        # Дошло в Telegram — и во «Уведомления» приложения, если оно у
        # человека есть: одна строка, без второго баннера. Только после
        # доставки: несостоявшаяся попытка повторится на следующем старте и
        # иначе легла бы дважды.
        try:
            lang = user["lang"] if user is not None else i18n.DEFAULT_LANG
            await _send_apns_announcement(telegram_id, ann, lang, push=False)
        except Exception:
            logger.exception("Announcement %s: inbox entry failed for user %s", ann.key, telegram_id)
        await asyncio.sleep(SEND_DELAY)
    logger.info("Announcement %s done: %s sent, %s blocked, %s failed", ann.key, sent, blocked, failed)
    return sent, blocked, failed


async def deliver_and_report(bot: Bot, ann: Announcement) -> tuple[int, int, int]:
    """Разослать одобренный анонс и отчитаться админу.

    Гвардит себя сама через `_sending`, а не полагается на вызывающий код: и
    стартовая задача (run_pending_announcements), и ручное «Разослать всем»
    (handlers/admin.py) идут через эту функцию, и без общего гварда здесь
    каждый путь видел бы только свой собственный набор в процессе — гонка
    между ними и была причиной двойной рассылки. Второй одновременный вызов
    тихо возвращает (0, 0, 0): рассылка уже идёт первым вызовом, докладывать
    об этом отдельно нечего.
    """
    if ann.key in _sending:
        return 0, 0, 0
    _sending.add(ann.key)
    try:
        sent, blocked, failed = await send_announcement(bot, ann)
        if sent or failed:
            await _report_to_admin(bot, ann, sent, blocked, failed)
        return sent, blocked, failed
    finally:
        _sending.discard(ann.key)


async def _report_to_admin(bot: Bot, ann: Announcement, sent: int, blocked: int, failed: int) -> None:
    if not config.ADMIN_ID:
        return
    try:
        await bot.send_message(
            config.ADMIN_ID,
            f"📢 Релиз «{ann.key}» разослан: {sent} доставлено, "
            f"{blocked} заблокировали бота, {failed} ошибок.",
        )
    except TelegramAPIError:
        logger.exception("Failed to report announcement %s to admin", ann.key)


# ---------- фоновая задача старта ----------


async def _needs_second_look(ann: Announcement) -> bool:
    """Стоит ли показать ждущий решения анонс заново.

    Отпечатка нет — превью показала версия бота, которая их ещё не писала, и
    сверить показанное не с чем. Сначала тут стояло «нет отпечатка — значит
    тот же текст, молчим»; на живом развороте это и вышло боком: анонс к тому
    моменту уже висел на проверке со старым текстом, отпечатка у него не было,
    и переписанная редакция не пришла, хотя весь смысл правки был в том, чтобы
    прийти. Показываем — и записываем отпечаток, так что повторяется это ровно
    один раз на рассылку, а не на каждый рестарт.
    """
    stored = await db.get_announcement_text_hash(ann.key)
    return stored is None or stored != text_hash(ann)


async def run_pending_announcements(bot: Bot) -> None:
    """Что делать с каждой рассылкой при старте бота.

    Шаг определяется по состоянию в базе, а не по тому, первый это запуск или
    десятый:

    * нет записи — показать админу и ждать;
    * `preview` — админ ещё не ответил: молчим, пока текст и кнопки те же,
      что он видел (сверяем по отпечатку — см. `_needs_second_look`);
    * `approved` — рассылка одобрена, но контейнер перезапустился посреди неё:
      дорассылаем оставшимся (получившие отсеиваются по `pushes`);
    * `declined` — забыли.
    """
    if not config.ANNOUNCEMENTS_ENABLED or not ANNOUNCEMENTS:
        return
    await asyncio.sleep(STARTUP_DELAY_SECONDS)
    for ann in ANNOUNCEMENTS:
        if not ann.available():
            logger.info("Announcement %s waits: the feature is off in this deploy", ann.key)
            continue
        try:
            status = await db.get_announcement_status(ann.key)
            if status is None:
                await send_preview(bot, ann)
            elif status == STATUS_APPROVED:
                await deliver_and_report(bot, ann)
            elif status == STATUS_PREVIEW and await _needs_second_look(ann):
                # Текст переписали после показа: то, что админ видел, больше не
                # существует, а новую редакцию никто не проверял. Показываем
                # заново — заодно это возвращает анонс, потерявшийся в чате,
                # не вспоминая про /announce.
                logger.info("Announcement %s changed since the preview, showing it again", ann.key)
                await send_preview(bot, ann)
        except Exception:
            logger.exception("Announcement %s crashed", ann.key)
