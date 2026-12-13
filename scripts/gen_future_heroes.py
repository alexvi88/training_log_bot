#!/usr/bin/env python3
"""Готовые «герои» экрана «Ты через год» — media/future/heroes/.

    OPENAI_API_KEY=… python3 -B scripts/gen_future_heroes.py                  # все 24
    OPENAI_API_KEY=… python3 -B scripts/gen_future_heroes.py m_soft_some,f_lean_low
    python3 -B scripts/gen_future_heroes.py --json                            # только heroes.json

Два героя — один мужчина и одна женщина, у каждого 12 фигур: сетка 4 уровня жира
(build: lean / average / soft / heavy) × 3 уровня мышц (muscle: low / some /
trained). Лицо, рост, возраст, причёска, кадр, свет и одежда одни и те же —
меняется только тело. Живот открыт у обоих (мужчина без майки, женщина в
топе-бра) — иначе по кадру не видно жира, а сетка на этом держится. Человек выбирает фигуру, похожую на свою, и этот кадр дальше
правится моделью «тот же человек через 2 года тренировок».

Порядок: эталон пола (m_average_some / f_average_some) — `images.generate`
базовым промптом; остальные 11 — `images.edit` от эталона: «тот же человек…,
меняется ТОЛЬКО тело». Перегенерить эталон — значит перегенерить весь пол.

Модель — config.OPENAI_IMAGE_MODEL (тот же ключ, что у бота), 1024×1536,
quality medium (владелец). `input_fidelity` не шлём: gpt-image-2.5-sunburst отвечает на него
400 invalid_input_fidelity_model (проверено 2026-12-08). На выходе:
  media/future/heroes/<id>.jpg         — 1024×1536, JPEG q90;
  media/future/heroes/thumbs/<id>.jpg  — 512 px по ширине;
  media/future/heroes/heroes.json      — список в порядке сетки.
Описание — docs/future_heroes.md.
"""

import argparse
import base64
import concurrent.futures as cf
import io
import json
import os
import sys
import time
from pathlib import Path

from PIL import Image

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "media" / "future" / "heroes"
THUMBS = OUT / "thumbs"
SIZE = (1024, 1536)
QUALITY = "medium"
MODEL = os.getenv("OPENAI_IMAGE_MODEL") or "gpt-image-2.5-sunburst"  # = config.OPENAI_IMAGE_MODEL

BASE_PROMPT = (
    "Photorealistic full-body photo of one ordinary adult standing relaxed and facing the camera, arms down by the "
    "sides, from the top of the head to just below the knees, centered, plenty of headroom. Background: a dim "
    "basement gym, red brick wall, a dumbbell rack out of focus, one warm amber lamp on a wire above. Soft warm light "
    "from above, natural skin texture, no retouching, neutral calm face, looking into the lens. 35mm lens, eye-level "
    "camera, shallow depth of field on the background only. No text, no logos, no watermark, no other people.\n"
    "Person: {person}, wearing {outfit}. Body: {build}; {muscle}."
)

EDIT_PROMPT = (
    "Same person, same face, same hair, same height, same pose, same {clothes}, same scene, camera, lighting and "
    "framing as the reference image. Change ONLY the body to: {build}; {muscle}."
)

PERSON = {
    "male": "an ordinary man about 30-35 years old (not a fitness model), average height, short dark-blond hair, "
            "light stubble, calm face",
    "female": "an ordinary woman about 30-35 years old, average height, dark-blond hair in a "
              "ponytail, no makeup, a naturally pretty face: soft symmetrical features, clear even skin, bright "
              "eyes, full eyebrows, a friendly calm expression with a hint of a smile",
}
OUTFIT = {
    "male": "no shirt, knee-length dark grey athletic shorts",
    "female": "a plain black sports bra top with wide straps, fully covering the chest like regular gym wear, "
              "the stomach bare from the lower ribs to the waistband of the shorts, and mid-thigh dark grey athletic "
              "shorts",
}
CLOTHES = {"male": "shorts", "female": "sports bra top and shorts"}

BUILDS = ("lean", "average", "soft", "heavy")
MUSCLES = ("low", "some", "trained")

# Мужские описания тела.
BUILD_M = {
    "lean": "low body fat: visible waistline, flat stomach",
    "average": "average body fat: slight softness at the waist and lower belly",
    "soft": "above-average body fat: noticeable belly and soft chest",
    "heavy": "high body fat: large round belly, thick waist",
}
MUSCLE_M = {
    "low": "little muscle: thin arms, narrow shoulders, flat chest",
    "some": "some muscle from occasional training: slightly fuller shoulders and arms",
    "trained": "clearly trained: broad shoulders, muscular arms and chest",
}
# «trained» уточняется по жиру: у lean виден пресс, у soft/heavy мышцы под жиром.
TRAINED_TAIL_M = {
    "lean": ", noticeably broader shoulders and thicker arms than someone who trains occasionally, visible abs",
    "average": ", noticeably broader shoulders and thicker arms than someone who trains occasionally",
    "soft": ", stronger under a smooth layer of fat: rounder, fuller, firmer shoulders, arms and chest, but NO visible muscle definition, no striations, no separation lines on the arms or shoulders, smooth skin over the muscle, no visible abs",
    "heavy": ", stronger under a smooth layer of fat: rounder, fuller, firmer shoulders, arms and chest, but NO visible muscle definition, no striations, no separation lines on the arms or shoulders, smooth skin over the muscle, no visible abs",
}

# Женские — свои (владелец 2026-12-08): с общими описаниями первая партия вышла
# с мужской рамкой — плечи шире таза, «trained» с мужскими дельтами, жир только в
# животе. Жир у женщин растёт в бёдрах, ногах и руках, а не только в животе.
BUILD_F = {
    "lean": "very slim, low body fat: thin thighs and arms, narrow hips, flat stomach, visible waist, clearly "
            "slimmer than an average figure",
    "average": "slim, healthy normal weight: nearly flat stomach with only a slight softness below the navel, "
               "slim thighs, slender arms",
    "soft": "above-average body fat: fuller hips, thighs and upper arms, soft lower belly",
    "heavy": "high body fat, clearly overweight, much heavier than a soft build: much wider hips, heavy thick "
             "thighs, a large soft round belly (not hanging over the waistband like an apron), full upper arms, "
             "fuller face and neck; same height and leg length as the reference",
}
MUSCLE_F = {
    "low": "little muscle tone: thin arms, soft shoulders",
    "some": "some muscle tone from occasional training: slightly firmer arms, shoulders and glutes",
    "trained": "toned and fit woman who lifts: visibly fuller rounded shoulders and firmer, fuller arms than an "
               "occasional trainee, strong glutes and legs, feminine proportions, NOT bodybuilder, no bulky "
               "deltoids, shoulders still not wider than hips",
}
TRAINED_TAIL_F = {
    "lean": ", light ab definition",
    "average": ", toned but with a smooth stomach: NO visible abs, no ab lines",
    "soft": ", the tone sits under a layer of fat, no visible abs",
    "heavy": ", stronger under a smooth layer of fat: rounder, firmer, fuller shoulders and arms and solid legs, "
             "but NO visible muscle definition, no striations, no separation lines on the arms or shoulders, smooth "
             "skin over the muscle, no visible abs",
}
# Дописывается к телу каждой женской фигуры — и эталона, и правок. Без «not a
# fitness model» и повторов «hips»: вместе они тянули эталон average в полноту
# (2026-12-08), и вся женская шкала съезжала относительно мужской.
FEMALE_PROPORTIONS = (
    "natural female proportions: slim waist, shoulders not wider than the hips"
)

BUILD = {"male": BUILD_M, "female": BUILD_F}
MUSCLE = {"male": MUSCLE_M, "female": MUSCLE_F}
TRAINED_TAIL = {"male": TRAINED_TAIL_M, "female": TRAINED_TAIL_F}

REFERENCE = {"male": "m_average_some", "female": "f_average_some"}

# Строка heavy у женщин: от стройного эталона модель не может сразу и сильно
# добавить жир, и развести мышцы — все три кадра выходили одинаковыми
# (2026-12-13). Поэтому some/trained правятся от готового f_heavy_low: жир
# тот же, меняются только мышцы.
CHAIN = {"f_heavy_some": "f_heavy_low", "f_heavy_trained": "f_heavy_low",
         "m_soft_trained": "m_soft_low", "m_heavy_trained": "m_heavy_low"}
CHAIN_PROMPT = (
    "Same person, same face, same hair, same height, same pose, same {clothes}, same scene, camera, lighting and "
    "framing as the reference image. Keep exactly the same amount of body fat, the same belly, hips and thighs. "
    "Change ONLY the muscles to: {muscle}."
)


def hero_id(gender: str, build: str, muscle: str) -> str:
    return f"{gender[0]}_{build}_{muscle}"


HEROES = [(hero_id(g, b, m), g, b, m) for g in ("male", "female") for b in BUILDS for m in MUSCLES]


# У lean без тренировок пресс не виден: иначе low/some сливаются с trained
# (первая партия 2026-12-08 дала кубики уже у lean_some).
UNTRAINED_LEAN_TAIL = ", no visible abs"


def muscle_text(gender: str, build: str, muscle: str) -> str:
    if muscle == "trained":
        text = MUSCLE[gender][muscle] + TRAINED_TAIL[gender][build]
    else:
        text = MUSCLE[gender][muscle] + (UNTRAINED_LEAN_TAIL if build == "lean" else "")
    if gender == "female":
        # «slim waist» спорит с heavy — там остаётся только про плечи.
        text += "; " + (FEMALE_PROPORTIONS if build != "heavy" else "shoulders not wider than the hips")
    return text


def prompt_for(h) -> str:
    hid, gender, build, muscle = h
    body = BUILD[gender][build]
    if hid == REFERENCE[gender]:
        return BASE_PROMPT.format(person=PERSON[gender], outfit=OUTFIT[gender], build=body,
                                  muscle=muscle_text(gender, build, muscle))
    if hid in CHAIN:
        return CHAIN_PROMPT.format(clothes=CLOTHES[gender], muscle=muscle_text(gender, build, muscle))
    return EDIT_PROMPT.format(clothes=CLOTHES[gender], build=body, muscle=muscle_text(gender, build, muscle))


def write_json() -> None:
    rows = [{"id": h[0], "gender": h[1], "build": h[2], "muscle": h[3], "age": "30_39"} for h in HEROES]
    (OUT / "heroes.json").write_text(json.dumps(rows, ensure_ascii=False, indent=1) + "\n")


def save(hid: str, png: bytes) -> None:
    img = Image.open(io.BytesIO(png)).convert("RGB")
    if img.size != SIZE:
        img = img.resize(SIZE, Image.LANCZOS)
    img.save(OUT / f"{hid}.jpg", "JPEG", quality=90, optimize=True)
    img.resize((512, 768), Image.LANCZOS).save(THUMBS / f"{hid}.jpg", "JPEG", quality=85, optimize=True)


def draw(client, h) -> bytes:
    hid, gender = h[0], h[1]
    for attempt in range(3):
        try:
            if hid == REFERENCE[gender]:
                r = client.images.generate(model=MODEL, prompt=prompt_for(h), size="1024x1536", n=1,
                                           extra_body={"quality": QUALITY}, timeout=400)
            else:
                ref = CHAIN.get(hid, REFERENCE[gender])
                raw = (OUT / f"{ref}.jpg").read_bytes()
                r = client.images.edit(model=MODEL, image=(f"{ref}.jpg", raw, "image/jpeg"), prompt=prompt_for(h),
                                       size="1024x1536", n=1, extra_body={"quality": QUALITY}, timeout=400)
            return base64.b64decode(r.data[0].b64_json)
        except Exception as exc:  # noqa: BLE001 — скрипт: сообщение и повтор
            print(f"  {hid}: {type(exc).__name__}: {exc}", flush=True)
            if "invalid_" in str(exc):
                break
            time.sleep(5 * (attempt + 1))
    raise RuntimeError(f"{hid}: не вышло")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("ids", nargs="?", default="", help="через запятую; пусто — все")
    ap.add_argument("--json", action="store_true", help="только переписать heroes.json")
    ap.add_argument("--workers", type=int, default=6)
    args = ap.parse_args()
    OUT.mkdir(parents=True, exist_ok=True)
    THUMBS.mkdir(parents=True, exist_ok=True)
    write_json()
    if args.json:
        return

    from openai import OpenAI

    client = OpenAI()
    known = {h[0] for h in HEROES}
    wanted = set(filter(None, args.ids.split(","))) or known
    if wanted - known:
        sys.exit(f"нет таких: {sorted(wanted - known)}")
    todo = [h for h in HEROES if h[0] in wanted]

    refs = [h for h in todo if h[0] in REFERENCE.values()]
    with cf.ThreadPoolExecutor(2) as pool:
        for h, png in zip(refs, pool.map(lambda h: draw(client, h), refs), strict=True):
            save(h[0], png)
            print(f"{h[0]} ok (эталон)", flush=True)
    todo = [h for h in todo if h not in refs]
    for ref in {REFERENCE[h[1]] for h in todo}:
        if not (OUT / f"{ref}.jpg").exists():
            sys.exit(f"нет эталона {ref}.jpg — сначала сгенерируй его")

    with cf.ThreadPoolExecutor(args.workers) as pool:
        futures = {pool.submit(draw, client, h): h[0] for h in todo}
        for fut in cf.as_completed(futures):
            hid = futures[fut]
            try:
                save(hid, fut.result())
                print(f"{hid} ok", flush=True)
            except Exception as exc:  # noqa: BLE001
                print(f"{hid} FAILED: {exc}", flush=True)


if __name__ == "__main__":
    main()
