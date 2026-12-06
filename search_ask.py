"""«Спросить тренера, что это»: запрос поиска, которого нет в каталоге.

Поиск подбора (db.search_with_similar) пуст или дал только «Ближе всего вот
это:» — человек жмёт кнопку, и модель называет шаблон каталога, которым,
скорее всего, и является набранное («жим в хаммере сидя на грудь узким» →
«Жим в тренажёре Хаммер», только хват уже), или честно отвечает, что такого
в каталоге нет.

Деньги:

- модель зовётся ТОЛЬКО по нажатию — не на каждую букву поиска (приложение
  ищет каждые 300 мс) и не на каждый пустой поиск;
- ответ кэшируется на всех атлетов (`db.search_ask_cache`, ключ — sha256
  свёрнутого запроса и языка, без самого текста и без user_id): второй
  человек с тем же жаргоном получает готовый ответ без вызова и без квоты;
- вызов — `ai_trainer.paid_call` с видом `ai_limits.KIND_SEARCH_ASK` (своя
  суточная квота, SOFT не трогает, HARD держит); квота, деньги, сбой или
  мусор в ответе — `Unavailable`, экран показывает «не подскажу» и оставляет
  похожие и «Создать своё».

Ответ — строгой JSON-схемой: id только из списка каталога (или «none») и
короткая фраза «чем отличается» на языке атлета. Имя шаблона в текст ставит
сервер, а не модель, — по `seed_data.localized_exercise_name`.
"""

from __future__ import annotations

import hashlib
import logging
from dataclasses import dataclass
from typing import Any, Callable, Optional

import ai_limits
import ai_trainer
import db
import i18n
import lifecycle_events
import search_terms
import seed_data

logger = logging.getLogger(__name__)

NONE_ID = "none"
_MAX_TOKENS = 200
# Фраза «чем отличается» длиннее — уже не уточнение, а рассказ: не показываем.
MAX_DIFFERENCE_CHARS = 80
# Длиннее — это не название упражнения, а вопрос тренеру; спрашивать его
# надо в чате, а не здесь.
MAX_QUERY_CHARS = 120
_CACHE_VERSION = "1"

_LANG_NAMES = {
    "ru": "Russian", "en": "English", "es": "Spanish", "pt": "Brazilian Portuguese",
    "pt-PT": "European Portuguese", "de": "German", "fr": "French", "tr": "Turkish",
}

SYSTEM_PROMPT = """You help a strength athlete find an exercise in the gym app's catalog.

The athlete typed a search that found nothing exact. It may be gym slang, an abbreviation, a machine brand, a typo, or carry extra details (grip, angle, seat, tempo).

Pick the ONE catalog exercise it most likely is: the same movement on the same equipment. If it is that movement with a minor variation the catalog does not list separately (grip width, foot position, seat height, tempo), still pick it and name the variation in "difference". If nothing in the catalog is the same movement, answer id "none".

"difference": a short lowercase phrase in {language}, without a leading "only" or "just", e.g. "narrower grip" — or an empty string when it is exactly the catalog exercise or the answer is "none". Never put the exercise name there.

Catalog (id: name):
{catalog}"""


class Unavailable(Exception):
    """Модель не спросили или ответ не разобрать: квота, деньги, сбой,
    модель не настроена. Экран говорит «не подскажу», ошибки нет."""


@dataclass(frozen=True)
class Answer:
    template: Optional[Any]   # строка шаблона каталога или None — «такого нет»
    difference: str
    cached: bool

    def text(self, lang: str, quote: Callable[[str], str] = str) -> str:
        """Текст тренера на языке `lang`. `quote` — экранирование вставок
        (бот шлёт HTML: `html.escape`)."""
        if self.template is None:
            return i18n.t("search.ask.none")
        name = quote(seed_data.localized_exercise_name(self.template["name"], lang))
        if self.difference:
            return i18n.t("search.ask.found_diff", name=name, difference=quote(self.difference))
        return i18n.t("search.ask.found", name=name)


def normalized_query(query: str) -> str:
    return " ".join(search_terms.fold(query).split())


def cache_key(query: str, lang: str) -> str:
    raw = f"{_CACHE_VERSION}\n{lang}\n{normalized_query(query)}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


async def _catalog() -> list[Any]:
    """Видимые шаблоны каталога в постоянном порядке (по id): список — часть
    системного промпта, и одинаковый префикс кэшируется у OpenAI."""
    cur = await db.conn().execute("SELECT * FROM exercises WHERE is_template = 1 ORDER BY id")
    return [t for t in await cur.fetchall() if not seed_data.is_catalog_hidden(t["name"])]


def response_format(ids: list[str]) -> dict[str, Any]:
    return {
        "type": "json_schema",
        "json_schema": {
            "name": "catalog_exercise",
            "strict": True,
            "schema": {
                "type": "object",
                "properties": {
                    "id": {"type": "string", "enum": [*ids, NONE_ID]},
                    "difference": {"type": "string"},
                },
                "required": ["id", "difference"],
                "additionalProperties": False,
            },
        },
    }


def _clean_difference(value: Any) -> str:
    if not isinstance(value, str):
        return ""
    value = " ".join(value.split()).strip(" .")
    if not value or len(value) > MAX_DIFFERENCE_CHARS:
        return ""
    return value


async def _from_cache(key: str) -> Optional[Answer]:
    row = await db.get_search_ask(key)
    if row is None:
        return None
    if row["template_name"] is None:
        return Answer(None, "", cached=True)
    templates = await db.find_global_templates_by_names([row["template_name"]])
    template = templates.get(row["template_name"])
    # Шаблон скрыли или переименовали после ответа — спросим заново.
    if template is None or seed_data.is_catalog_hidden(template["name"]):
        return None
    return Answer(template, row["difference"] or "", cached=True)


async def ask(user_id: int, query: str, lang: str) -> Answer:
    """Ответ на запрос: из общего кэша или одним платным вызовом."""
    query = " ".join(query.split())
    if not query or len(query) > MAX_QUERY_CHARS or not search_terms.query_groups(query):
        raise ValueError("empty or too long query")
    key = cache_key(query, lang)
    cached = await _from_cache(key)
    if cached is not None:
        return cached
    catalog = await _catalog()
    by_id = {str(t["id"]): t for t in catalog}
    data = await _model_answer(user_id, query, lang, by_id)
    picked = str(data.get("id"))
    if picked == NONE_ID:
        await db.set_search_ask(key, None, "")
        return Answer(None, "", cached=False)
    # Схема строгая, но ответ — вторая линия обороны: id не из списка ничем
    # не лучше выдумки.
    template = by_id.get(picked)
    if template is None:
        raise Unavailable("unknown id")
    difference = _clean_difference(data.get("difference"))
    await db.set_search_ask(key, template["name"], difference)
    return Answer(template, difference, cached=False)


async def _model_answer(user_id: int, query: str, lang: str, by_id: dict[str, Any]) -> dict[str, Any]:
    """Один платный вызов: `{"id", "difference"}` по схеме или `Unavailable`."""
    if not ai_trainer.is_configured():
        raise Unavailable("not configured")
    system = SYSTEM_PROMPT.format(
        language=_LANG_NAMES.get(lang, "English"),
        catalog="\n".join(
            f"{key_id}: {seed_data.localized_exercise_name(t['name'], lang)}" for key_id, t in by_id.items()
        ),
    )
    messages = [
        {"role": "system", "content": system},
        {"role": "user", "content": query},
    ]
    try:
        backend = ai_trainer.luna_backend()
        kwargs = ai_trainer._model_kwargs(
            backend, None, max_tokens=_MAX_TOKENS, quick=True, scope=f"search_ask_{lang}",
        )
        response = await ai_trainer.paid_call(
            user_id, ai_limits.KIND_SEARCH_ASK,
            lambda: backend.client.chat.completions.create(
                **kwargs, messages=messages, response_format=response_format(list(by_id)),
            ),
            model=backend.model,
            source="ios" if lifecycle_events.platform() == lifecycle_events.PLATFORM_IOS else "bot",
            messages=messages,
        )
    except ai_trainer.LimitBlocked as exc:
        logger.info("search ask skipped for user %s: %s", user_id, exc.block.log)
        raise Unavailable("limit") from exc
    except Exception as exc:
        logger.exception("search ask call failed for user %s", user_id)
        raise Unavailable("call failed") from exc
    await db.increment_ai_usage(user_id, ai_limits.KIND_SEARCH_ASK)
    try:
        data = ai_trainer._extract_json_object(response.choices[0].message.content or "")
    except (ValueError, IndexError, AttributeError) as exc:
        raise Unavailable("bad answer") from exc
    if not isinstance(data, dict):
        raise Unavailable("bad answer")
    return data


def answer_json(answer: Answer, lang: str, template_json: Any) -> dict[str, Any]:
    """Тело ответа `/v1`: текст тренера и шаблон (как в выдаче поиска) или null."""
    return {
        "text": answer.text(lang),
        "template": template_json(answer.template) if answer.template is not None else None,
        "cached": answer.cached,
    }

