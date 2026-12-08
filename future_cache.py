"""Кэш картинок «Ты через 2 года» для готовых героев и рисунка без фото.

Одинаковые параметры дают одинаковое задание картиночной модели, и второй
атлет с тем же героем и той же целью получает картинку сразу — без денег и без
квоты. Фото атлета НЕ кэшируется никогда: оно его, и обещание «не храню»
держится.

Ключ — sha256 от всего, что влияет на картинку: модель, размер, качество,
точность к исходнику, полный текст промпта и sha256 кадра героя. Поменяли
промпт, модель или перерисовали героя — ключ другой, старое просто перестаёт
находиться; чистить руками не надо. Неиспользуемое (по времени последнего
чтения) убирает суточная уборка — `prune(config.FUTURE_CACHE_RETENTION_DAYS)`.

Лежит на томе (`config.FUTURE_CACHE_DIR`), файл — `<ключ>.img`, сетка 2×2
как её отдала модель: резать на кадры дешевле, чем хранить четыре файла.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import os
import time
from pathlib import Path
from typing import Optional

import config

logger = logging.getLogger(__name__)


def _dir() -> Path:
    return Path(config.FUTURE_CACHE_DIR)


def key(*, prompt: str, image_sha: Optional[str]) -> str:
    material = json.dumps(
        [
            config.OPENAI_IMAGE_MODEL, config.OPENAI_IMAGE_SIZE, config.OPENAI_IMAGE_QUALITY,
            (config.OPENAI_IMAGE_INPUT_FIDELITY or None) if image_sha else None, prompt, image_sha,
        ],
        ensure_ascii=False,
    )
    return hashlib.sha256(material.encode("utf-8")).hexdigest()


def _path(cache_key: str) -> Path:
    return _dir() / f"{cache_key}.img"


def get(cache_key: str) -> Optional[bytes]:
    path = _path(cache_key)
    try:
        data = path.read_bytes()
    except OSError:
        return None
    with contextlib.suppress(OSError):
        os.utime(path)  # «последнее чтение» — для уборки
    return data or None


def put(cache_key: str, image: bytes) -> None:
    """Атомарно: сначала временный файл, потом переименование. Ошибка диска
    не роняет ответ атлету — картинка просто не закэшируется."""
    folder = _dir()
    tmp = folder / f".{cache_key}.{os.getpid()}.tmp"
    try:
        folder.mkdir(parents=True, exist_ok=True)
        tmp.write_bytes(image)
        os.replace(tmp, _path(cache_key))
    except OSError:
        logger.warning("future cache: could not store %s", cache_key, exc_info=True)
        with contextlib.suppress(OSError):
            tmp.unlink()


def prune(retention_days: int) -> int:
    """Убрать то, что не читали дольше `retention_days`. Вернёт, сколько."""
    folder = _dir()
    if not folder.is_dir():
        return 0
    edge = time.time() - retention_days * 86400
    removed = 0
    for path in folder.iterdir():
        try:
            if path.suffix in (".img", ".tmp") and path.stat().st_mtime < edge:
                path.unlink()
                removed += 1
        except OSError:
            continue
    return removed
