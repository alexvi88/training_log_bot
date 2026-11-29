"""Браузерная игра «С НУЛЯ» на сайте: /play/.

Игра живёт в своём репозитории (training_log_game) и сюда приезжает готовой
сборкой — scripts/sync_game.py копирует её в media/play/. Здесь только раздача:

- `/play` → `/play/` (относительные пути игры — `dist/game.js`, `assets/…` —
  считаются от каталога страницы);
- `/play/` — страница с канвасом игры;
- `/play/<файл>` — только из media/play/ и только известных типов, путь
  нормализуется, выйти из каталога нельзя (как /site/ в seo_static.py).

Игра пока только на русском (решение владельца), поэтому страница без i18n.
"""

from __future__ import annotations

import os
import re
from typing import Any, Optional

from starlette.requests import Request
from starlette.responses import FileResponse, HTMLResponse, PlainTextResponse, RedirectResponse, Response

PLAY_DIR = os.path.join(os.path.dirname(__file__), "media", "play")
_SAFE = re.compile(r"^[A-Za-z0-9_./-]+$")
_TYPES = {
    ".js": "text/javascript; charset=utf-8", ".glb": "model/gltf-binary", ".json": "application/json",
    ".jpg": "image/jpeg", ".mp3": "audio/mpeg", ".wav": "audio/wav", ".woff2": "font/woff2",
    ".txt": "text/plain; charset=utf-8",
}

PAGE = """<!doctype html>
<html lang="ru">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover, user-scalable=no">
<title>С НУЛЯ — игра про подвальную качалку</title>
<meta name="description" content="Шесть лет, один подвал и ты. Из дрища — в «Мистера Олимп». Браузерная игра от Athlete Diary.">
<meta property="og:title" content="С НУЛЯ — игра про подвальную качалку">
<meta property="og:description" content="Шесть лет, один подвал и ты. Из дрища — в «Мистера Олимп».">
<meta name="theme-color" content="#0c0706">
<style>html,body{margin:0;background:#0c0706;height:100%;overflow:hidden}</style>
</head>
<body>
<script src="dist/game.js?v={version}"></script>
</body>
</html>
"""


def play_file(rel: str) -> Optional[str]:
    """Абсолютный путь к файлу игры или None — чужой путь, тип или нет файла."""
    if not rel or not _SAFE.match(rel) or ".." in rel or rel.endswith("/"):
        return None
    if os.path.splitext(rel)[1] not in _TYPES:
        return None
    path = os.path.normpath(os.path.join(PLAY_DIR, rel))
    if not path.startswith(PLAY_DIR + os.sep) or not os.path.isfile(path):
        return None
    return path


def _version() -> int:
    try:
        return int(os.path.getmtime(os.path.join(PLAY_DIR, "dist", "game.js")))
    except OSError:
        return 0


async def page_route(request: Request) -> Response:
    if play_file("dist/game.js") is None:
        return PlainTextResponse("Not found", status_code=404)
    return HTMLResponse(PAGE.replace("{version}", str(_version())), headers={"Cache-Control": "public, max-age=300"})


async def redirect_route(request: Request) -> Response:
    return RedirectResponse("/play/", status_code=301)


async def file_route(request: Request) -> Response:
    path = play_file(request.path_params.get("path", ""))
    if path is None:
        return PlainTextResponse("Not found", status_code=404)
    ext = os.path.splitext(path)[1]
    # game.js приходит с ?v=<mtime>, ассеты меняются редко — сутки кэша
    return FileResponse(path, media_type=_TYPES[ext], headers={
        "Cache-Control": "public, max-age=86400",
        "X-Content-Type-Options": "nosniff",
    })


def register_routes(server: Any) -> None:
    server.custom_route("/play", methods=["GET"])(redirect_route)
    server.custom_route("/play/", methods=["GET"])(page_route)
    server.custom_route("/play/{path:path}", methods=["GET"])(file_route)
