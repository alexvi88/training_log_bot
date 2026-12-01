# Обложки готовых программ

Обложки к `seed_data.WORKOUT_PROGRAMS`: `media/programs/<slug>_cover.jpg`, 1024×1024, JPEG q85. Название программы на картинке не рисуется — приложение ставит его снизу поверх.

## Как сгенерировано

- Модель: fal.ai `meta/muse-image/edit`, `aspect_ratio: 1:1`, `num_images: 1`; сид API не возвращает (повторный запуск даёт другую картинку).
- Референс персонажа (image 1): `media/push/coach_reference.jpg` — чистый эталон тренера (у `coach_incoming_call.jpg` поверх кадра надписи и кнопки звонка).
- Ключа Novita (как в `scripts/gen_exercise_demos.py`) в среде не было — поэтому fal с эталоном референсом.
- Итоговый промпт = префикс про референс + общая часть + сцена программы.

Префикс:

> Image 1 is the reference for the coach character and the art style: draw exactly this man (same face, hair, gold aviator sunglasses, gold chain, black tank top, build) in exactly this drawing style, in a NEW scene described below. Do not copy the pose or the composition of image 1.

Общая часть (одинаковая для всех семи):

> Square 1:1 illustration, 1024x1024. The same coach character every time: huge middle-aged bodybuilder, deep tan, heavy square jaw, short dark-blond hair combed back, gold aviator sunglasses, thick gold chain, black tank top; calm confident face, not shouting, not grinning, not winking. Bold black outline, flat fills with soft muscle shading (cel shading), no photorealism, no 3D render — western comic and arcade-cover look. Warm amber lamp light and sunset in the window against cold dark-grey iron, red brick wall; tan and gold are the only bright spots. Night basement gym: brick, dumbbell rack, mirror, lamp on a wire. He is alone in the gym. Keep the lower third of the frame calm and darker (the app puts the program title there). No text, no letters, no numbers, no logos, no watermarks, no other people, no glossy fitness models, no supplements or brands, no blood, no grimaces.

## 🌿 Всё тело — 2 дня

- slug: `full_body_2`
- файл: `media/programs/full_body_2_cover.jpg`
- выбор: вариант 2 из 3
- сцена:

> Scene: the coach mid-rep of a barbell deadlift at lockout in front of a squat rack, a pair of dumbbells and a pull-up bar visible behind him — one workout that hits everything. On the brick wall, two chalk tally marks. Evening light, the window shows a calm orange city.

## 🌱 Всё тело — 3 дня

- slug: `full_body_3`
- файл: `media/programs/full_body_3_cover.jpg`
- выбор: вариант 2 из 3
- сцена:

> Scene: the coach holding an empty barbell at shoulder height in a front-rack position, relaxed and steady, like showing a beginner how it's done; light plates stacked neatly nearby. On the brick wall, three chalk tally marks. Inviting, welcoming mood, warm lamp glow.

## 🏋️ Сила 5×5 — A/B

- slug: `strength_5x5`
- файл: `media/programs/strength_5x5_cover.jpg`
- выбор: вариант 6 из 7 (по сцене брифа штанга выходила над головой, а не на плечах — сцену уточнил)
- сцена:

> Scene: back squat set-up — the coach stands inside a squat rack with a heavily loaded barbell resting across his upper back and traps, both hands gripping the bar wide on either side of his head, knees slightly bent, about to squat; the bar is ON his shoulders, not above his head. Low camera angle, big iron plates on both sides dominating the frame, chalk dust in the air in the lamp light. On the brick wall, five chalk tally marks crossed through. Heavy, serious, powerful mood.

## ↕️ Верх / Низ

- slug: `upper_lower`
- файл: `media/programs/upper_lower_cover.jpg`
- выбор: вариант 2 из 3
- сцена:

> Scene: the coach pressing a barbell overhead at full lockout, framed so the bar is near the top edge; behind him, clearly visible, a leg press machine and a squat rack — upper and lower in one frame. Strong vertical composition, warm light from the lamp above.

## 🔁 Push/Pull/Legs

- slug: `ppl`
- файл: `media/programs/ppl_cover.jpg`
- выбор: вариант 2 из 3
- сцена:

> Scene: the coach at the top of a pull-up on a bar in the center of the frame; to the left a flat bench with a loaded barbell (push), to the right a squat rack (legs) — three stations around him like a triangle. Dynamic, rhythmic mood.

## 💪 Сплит на 3 дня

- slug: `split_3`
- файл: `media/programs/split_3_cover.jpg`
- выбор: вариант 1 из 3
- сцена:

> Scene: the coach doing a dumbbell biceps curl in front of a big gym mirror, the pump visible, his reflection showing the back; a bench and a cable tower behind him. Classic old-school bodybuilding mood, golden lamp light.

## 🦵 Ягодицы и ноги — 3 дня

- slug: `glutes_legs`
- файл: `media/programs/glutes_legs_cover.jpg`
- выбор: вариант 3 из 7 (уточнённая сцена моста не помогла — Muse ломает позу)
- сцена:

> Scene: the coach doing a barbell hip thrust with his shoulders on a bench, a thick pad on the bar, side view; a cable machine with an ankle strap and a set of resistance bands hanging on the rack behind him. Strong, grounded, steady mood.

## Известные огрехи

- `full_body_3`: просили фронтальную стойку (штанга на передних дельтах), модель рисует штангу на трапециях за шеей.
- `glutes_legs`: ягодичный мост Muse толком не рисует (известное ограничение, см. навык exercise-art); выбран кадр, где плечи на скамье, штанга с подушкой на тазу, но руки не видны.
- Чёрточки мелом на стене — не цифры, но их число не всегда совпадает с днями программы.
