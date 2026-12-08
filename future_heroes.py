"""Готовые герои «Ты через 2 года» — реалистичные фото «сейчас», от которых
модель рисует «через 6/12/24 месяца» тем же путём, что и по фото атлета.

Кадры снимаются офлайн один раз (`scripts/gen_future_heroes.py`, описание —
`docs/future_heroes.md`): одна сцена, ракурс, свет и одежда у всех, чтобы
правка «тот же человек через два года» не уплывала. Лежат в
`media/future/heroes/<id>.jpg` (и копия 512 px в `thumbs/`), список —
`heroes.json`: `[{id, gender, build, skin, age}]`. Текста в данных нет —
подписи героям не нужны, выбирают по фото.

Пока файлов нет (`heroes.json` отсутствует или пуст), список пуст, и
приложение показывает прежний рисунок с выбором телосложения, кожи и волос.

Раздаёт `GET /v1/media/future/heroes/[thumbs/]<id>.jpg` (`api_v1_future`):
публично, кэш на год — перегенерировал героя, клади под новым id.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Optional

import future_forecast as ff

logger = logging.getLogger(__name__)

HEROES_DIR = Path(__file__).resolve().parent / "media" / "future" / "heroes"
_ID = re.compile(r"^[a-z][a-z0-9_]{0,31}$")
_AGES = set(ff.AGES)
MUSCLES = ("low", "some", "trained")


@dataclass(frozen=True)
class Hero:
    id: str
    gender: str
    build: str
    skin: Optional[str]
    age: str
    # Мышцы фигуры (low|some|trained) — для сетки «жир × мышцы» в приложении.
    muscle: Optional[str] = None

    @property
    def image_path(self) -> Path:
        return HEROES_DIR / f"{self.id}.jpg"

    @property
    def thumb_path(self) -> Path:
        return HEROES_DIR / "thumbs" / f"{self.id}.jpg"


def _parse(items: object) -> tuple[Hero, ...]:
    out: list[Hero] = []
    if not isinstance(items, list):
        return ()
    for item in items:
        if not isinstance(item, dict):
            continue
        hero_id, gender, build = item.get("id"), item.get("gender"), item.get("build")
        if not (isinstance(hero_id, str) and _ID.match(hero_id)):
            continue
        if gender not in ff.GENDERS or build not in ff.BUILDS:
            continue
        age = item.get("age") if item.get("age") in _AGES else ff.AGES[0]
        skin = item.get("skin") if isinstance(item.get("skin"), str) else None
        muscle = item.get("muscle") if item.get("muscle") in MUSCLES else None
        hero = Hero(id=hero_id, gender=gender, build=build, skin=skin, age=age, muscle=muscle)
        if not hero.image_path.is_file():
            logger.warning("future hero %s: no image, skipped", hero_id)
            continue
        out.append(hero)
    return tuple(out)


@lru_cache(maxsize=1)
def heroes() -> tuple[Hero, ...]:
    """Все герои по порядку файла; нет файла или он битый — пусто."""
    path = HEROES_DIR / "heroes.json"
    try:
        return _parse(json.loads(path.read_text(encoding="utf-8")))
    except (OSError, ValueError):
        return ()


def hero(hero_id: object) -> Optional[Hero]:
    return next((h for h in heroes() if h.id == hero_id), None)


@lru_cache(maxsize=64)
def image(hero_id: str) -> tuple[bytes, str]:
    """Байты кадра героя и их sha256 — часть ключа кэша картинок."""
    found = hero(hero_id)
    if found is None:
        raise KeyError(hero_id)
    raw = found.image_path.read_bytes()
    return raw, hashlib.sha256(raw).hexdigest()


def thumb_url(hero_id: str) -> str:
    return f"/media/future/heroes/thumbs/{hero_id}.jpg"


def image_url(hero_id: str) -> str:
    return f"/media/future/heroes/{hero_id}.jpg"
