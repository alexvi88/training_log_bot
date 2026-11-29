#!/usr/bin/env python3
"""Копирует собранную браузерную игру «С НУЛЯ» (репозиторий training_log_game) в
media/play/ — её раздаёт страница /play/ (play_page.py).

    cd ../training_log_game && npm run build      # минифицированный dist/game.js
    python3 scripts/sync_game.py --game ../training_log_game
    python3 scripts/sync_game.py --game ../training_log_game --check   # только сверка

Берётся только то, что игра грузит в браузере: dist/game.js, модели людей,
рельеф тела, кадры упражнений, голос, шрифт и файлы лицензий. Исходники анимаций
(assets/anim) и сгенерированные карты (assets/body/gen) не нужны.
"""
import argparse
import filecmp
import os
import shutil
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
DEST = os.path.join(HERE, "..", "media", "play")
FILES = [
    "dist/game.js",
    "assets/humans/male.glb", "assets/humans/female.glb", "assets/humans/NOTICE.txt",
    "assets/body/relief_male.json",
    "assets/fonts/pixel.woff2",
    "assets/anim/NOTICE.txt",
]
DIRS = [("assets/ex", (".jpg",)), ("assets/voice", (".mp3", ".wav"))]


def wanted(game):
    out = list(FILES)
    for d, exts in DIRS:
        for name in sorted(os.listdir(os.path.join(game, d))):
            if name.endswith(exts):
                out.append(f"{d}/{name}")
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--game", required=True)
    ap.add_argument("--check", action="store_true")
    a = ap.parse_args()
    files = wanted(a.game)
    stale = []
    for rel in files:
        src, dst = os.path.join(a.game, rel), os.path.join(DEST, rel)
        if not os.path.isfile(src):
            sys.exit(f"нет файла в игре: {rel}")
        if os.path.isfile(dst) and filecmp.cmp(src, dst, shallow=False):
            continue
        stale.append(rel)
        if not a.check:
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            shutil.copy2(src, dst)
    if a.check and stale:
        sys.exit("устарело: " + ", ".join(stale))
    total = sum(os.path.getsize(os.path.join(DEST, r)) for r in files if os.path.isfile(os.path.join(DEST, r)))
    print(f"{len(files)} файлов, {total / 1e6:.1f} МБ, обновлено {len(stale)}")


if __name__ == "__main__":
    main()
