"""История «Ты через год»: каждая генерация остаётся у атлета.

Строка `future_generations` — режим, анкета и прогноз числами (`ff.Plan`):
тексты шагов и сводку собираем при чтении на текущем языке и в текущей
единице атлета, а не храним готовыми (иначе сменил язык — история осталась
на старом).

Картинка — только у героя и рисунка: копия сетки 2×2 файлом `<id>.img` и
миниатюра кадра «1 год» `<id>_thumb.jpg` в `config.FUTURE_HISTORY_DIR`.
Своей копией, а не ссылкой на `future_cache`: кэш убирает то, что не читали
60 дней, а история должна жить, пока её не удалили. У генерации по фото
картинки на сервере нет никогда (решение владельца: «герои — на сервере, фото
— на телефоне»): приложение кладёт её кадры к себе под id этой строки.
"""

from __future__ import annotations

import dataclasses
import io
import json
import logging
import os
from pathlib import Path
from typing import Any, Optional

import config
import db
import future_forecast as ff
import i18n

logger = logging.getLogger(__name__)

_THUMB_WIDTH = 240
# Миниатюра — кадр «1 год», срок по умолчанию на экране (третий в сетке
# «сейчас / 6 мес / 1 год / 2 года»).
_THUMB_PANEL = 2


def _dir() -> Path:
    return Path(config.FUTURE_HISTORY_DIR)


def _grid_path(generation_id: int) -> Path:
    return _dir() / f"{int(generation_id)}.img"


def _thumb_path(generation_id: int) -> Path:
    return _dir() / f"{int(generation_id)}_thumb.jpg"


def _thumb(panel: bytes) -> Optional[bytes]:
    from PIL import Image  # ленивый импорт, как в future_you.split_grid

    try:
        picture = Image.open(io.BytesIO(panel))
        picture.load()
        picture = picture.convert("RGB")
        ratio = _THUMB_WIDTH / max(picture.width, 1)
        picture = picture.resize((_THUMB_WIDTH, max(1, int(picture.height * ratio))))
        out = io.BytesIO()
        picture.save(out, format="JPEG", quality=72, optimize=True)
        return out.getvalue()
    except Exception:  # битая картинка — история без миниатюры, не ошибка
        logger.warning("future history: thumbnail failed", exc_info=True)
        return None


def _write(path: Path, data: bytes) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_bytes(data)
    os.replace(tmp, path)


def plan_to_json(plan: ff.Plan) -> dict[str, Any]:
    return dataclasses.asdict(plan)


def plan_from_json(data: dict[str, Any]) -> ff.Plan:
    steps = tuple(ff.Step(**step) for step in data.get("steps") or [])
    return ff.Plan(
        goal=data["goal"], gender=data.get("gender"), build=data["build"],
        weight_kg=float(data["weight_kg"]), steps=steps,
    )


async def save(user_id: int, req: Any, plan: ff.Plan, grid: Optional[bytes], panels: list[bytes]) -> int:
    """Записать генерацию. `grid` — сетка героя или рисунка (у фото — `None`)."""
    answers = {
        "goal": req.goal, "experience": req.experience, "age": req.age, "gender": req.gender,
        "weight_kg": req.weight_kg, "build": req.build, "skin": req.skin, "hair": req.hair,
        "hero_id": req.hero_id,
    }
    has_image = grid is not None
    generation_id = await db.add_future_generation(
        user_id, req.mode, {"answers": answers, "plan": plan_to_json(plan)}, has_image,
    )
    if has_image:
        try:
            _dir().mkdir(parents=True, exist_ok=True)
            _write(_grid_path(generation_id), grid)
            thumb = _thumb(panels[_THUMB_PANEL]) if panels else None
            if thumb is not None:
                _write(_thumb_path(generation_id), thumb)
        except OSError:
            # Диск не дал записать — генерация уже показана, история будет
            # без картинки (детали вернут пустые кадры), а не ошибка ответа.
            logger.warning("future history: could not store grid %s", generation_id, exc_info=True)
    return generation_id


def delete_files(generation_id: int) -> None:
    for path in (_grid_path(generation_id), _thumb_path(generation_id)):
        try:
            path.unlink()
        except FileNotFoundError:
            pass
        except OSError:
            logger.warning("future history: could not delete %s", path, exc_info=True)


def _thumb_data_url(generation_id: int) -> Optional[str]:
    import future_you

    try:
        data = _thumb_path(generation_id).read_bytes()
    except OSError:
        return None
    return future_you._data_url(data, "image/jpeg")


def _rendered(row: Any, unit: str) -> tuple[str, ff.Plan, list[dict[str, Any]]]:
    import future_you

    stored = json.loads(row["data"])
    plan = plan_from_json(stored["plan"])
    return stored.get("answers", {}).get("goal") or plan.goal, plan, future_you.steps_json(plan, unit)


async def _unit(user_id: int) -> str:
    user = await db.get_user(user_id)
    return "lb" if user is not None and user["unit"] == "lb" else "kg"


def _goal_title(goal: str) -> Optional[str]:
    import future_you

    for option in future_you.options().get("goal", []):
        if option.get("id") == goal:
            return option.get("title")
    return None


async def items(user_id: int) -> list[dict[str, Any]]:
    """Строки экрана «История»: дата, режим, цель, прогноз на год, миниатюра."""
    unit = await _unit(user_id)
    out = []
    for row in await db.list_future_generations(user_id, config.FUTURE_HISTORY_LIMIT):
        try:
            goal, _plan, steps = _rendered(row, unit)
        except (KeyError, TypeError, ValueError):
            logger.warning("future history: unreadable row %s", row["id"])
            continue
        # Строка списка — прогноз на год (срок по умолчанию на экране), у старых
        # записей без года — самый дальний срок.
        last = next((s for s in steps if s.get("months") == 12), steps[-1] if steps else {})
        out.append({
            "id": row["id"],
            "created_at": row["created_at"],
            "mode": row["mode"],
            "goal": _goal_title(goal),
            "label": last.get("label"),
            "muscle": last.get("muscle"),
            "fat": last.get("fat"),
            "thumb": _thumb_data_url(row["id"]) if row["has_image"] else None,
        })
    return out


async def detail(user_id: int, generation_id: int) -> Optional[dict[str, Any]]:
    """Генерация целиком — в форме ответа `POST /future` плюс id и дата. У
    генерации по фото `panels` пусты: кадры — на телефоне."""
    import future_you

    row = await db.get_future_generation(user_id, generation_id)
    if row is None:
        return None
    _goal, plan, steps = _rendered(row, await _unit(user_id))
    panels: list[dict[str, Any]] = []
    if row["has_image"]:
        try:
            frames = future_you.split_grid(_grid_path(generation_id).read_bytes())
        except (OSError, future_you.FutureFailed):
            frames = []
        panels = [
            {"months": months, "image": future_you._data_url(frame, "image/jpeg")}
            for months, frame in zip(future_you._PANEL_MONTHS, frames, strict=False)
        ]
    return {
        "id": row["id"],
        "created_at": row["created_at"],
        "mode": row["mode"],
        "panels": panels,
        "steps": steps,
        "summary": future_you.summary(plan),
        "note": i18n.t("future.note"),
        "left_today": await future_you.left_today(user_id),
    }


async def delete(user_id: int, generation_id: int) -> bool:
    removed = await db.delete_future_generation(user_id, generation_id)
    if removed:
        delete_files(generation_id)
    return removed
