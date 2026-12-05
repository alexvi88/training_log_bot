# Обложки готовых программ

Обложки к `seed_data.WORKOUT_PROGRAMS`: `media/programs/<slug>_cover.jpg`, 1024×1024, JPEG q85.
Название программы на картинке не рисуется: приложение ставит его поверх, на нижнюю четверть, которая уходит в чёрное.

## Принцип (после разбора с владельцем)

Первая версия — тренер в зале делает упражнение — забракована: «просто качок, делающий рандомное упражнение».
Эталон — обложки Lyfta: тёмный постер, один герой крупно, и по картинке понятно, **что это за программа**:
анатомия с подсвеченными мышцами (всё тело, верх/низ), сетка 5×5 мелом, три панели — три дня (PPL, сплит).
Текст в кадре не рисуем: языков восемь, название ставит приложение. Женская программа — героиня из TikTok-каруселей,
нарисованная в нашем стиле.

## Как сгенерировано

- Модель: fal.ai `meta/muse-image/edit`, `aspect_ratio: 1:1`; сид API не возвращает.
- Тренер: image 1 — `media/push/coach_reference.jpg`.
- Героиня: image 1 — её фото из TikTok-сессии (селфи у зеркала, оранжевый топ; в репо не лежит, у владельца), image 2 — `media/push/coach_reference.jpg` как образец стиля.
- Итоговый промпт = префикс про референс + текст ниже.

Префикс тренера:

> Image 1 is the reference for the coach character and the art style: draw exactly this man (same face, hair, gold aviator sunglasses, gold chain, black tank top, build) in exactly this drawing style, in a NEW scene described below. Do not copy the pose or the composition of image 1.

Префикс героини:

> Image 1 is the reference for the WOMAN character: same face, same dark curly hair in a high messy ponytail, same olive skin, same orange sports top and black leggings, black scrunchie on the wrist. Image 2 is the reference for the ART STYLE only (do not draw the man from image 2): draw her as a cartoon in exactly that illustration style.

## 🌿 Всё тело — 2 дня

- slug: `full_body_2`
- выбран: `full_body_2_n2.jpg`
- промпт:

> Square 1:1 fitness program cover, bold poster style. Same coach character: huge middle-aged bodybuilder, deep tan, heavy square jaw, short dark-blond hair combed back, gold aviator sunglasses, thick gold chain, black tank top; calm and confident. Bold black outline, cel shading, western comic look. Near-black background, no gym clutter, one hard warm amber spotlight, strong rim light, very high contrast; tan and gold are the bright spots. Clean graphic composition, readable at thumbnail size. The bottom quarter fades to pure black and stays empty. No text, no letters, no numbers, no logos, no other people. Concept: FULL BODY. The coach stands front-facing, shirtless this time but still with the gold chain and sunglasses, arms slightly away from the body, and EVERY major muscle group on him — shoulders, chest, arms, abs, quads — is lit with a warm glowing amber-orange highlight like an anatomy chart, the whole body evenly highlighted. On the dark brick behind him, two thick vertical chalk strokes, nothing else written.

## 🌱 Всё тело — 3 дня

- slug: `full_body_3`
- выбран: `full_body_3_n3.jpg`
- промпт:

> Square 1:1 fitness program cover, bold poster style. Same coach character: huge middle-aged bodybuilder, deep tan, heavy square jaw, short dark-blond hair combed back, gold aviator sunglasses, thick gold chain, black tank top; calm and confident. Bold black outline, cel shading, western comic look. Near-black background, no gym clutter, one hard warm amber spotlight, strong rim light, very high contrast; tan and gold are the bright spots. Clean graphic composition, readable at thumbnail size. The bottom quarter fades to pure black and stays empty. No text, no letters, no numbers, no logos, no other people. Concept: FULL BODY FOR BEGINNERS. The coach stands relaxed front-facing, shirtless with the gold chain and sunglasses, every major muscle group evenly lit with a warm amber anatomy-chart glow; he holds an EMPTY light barbell on one shoulder casually, welcoming. On the dark brick behind him, three thick vertical chalk strokes, nothing else written.

## 🏋️ Сила 5×5 — A/B

- slug: `strength_5x5`
- выбран: `strength_5x5_1.jpg`
- промпт:

> Square 1:1 fitness program cover, bold poster style. Same coach character: huge middle-aged bodybuilder, deep tan, heavy square jaw, short dark-blond hair combed back, gold aviator sunglasses, thick gold chain, black tank top; calm and confident. Bold black outline, cel shading, western comic look. Near-black background, no gym clutter, one hard warm amber spotlight, strong rim light, very high contrast; tan and gold are the bright spots. Clean graphic composition, readable at thumbnail size. The bottom quarter fades to pure black and stays empty. No text, no letters, no numbers, no logos, no other people. Concept: STRENGTH 5x5. Low angle: the coach under a barbell on his back, bar bending under enormous iron plates on both sides that fill the frame edges. Behind him on the dark brick, a neat chalk grid of tally marks: five rows of five short vertical strokes, a perfect square grid. Chalk dust in the spotlight. Heavy and serious.

## ↕️ Верх / Низ

- slug: `upper_lower`
- выбран: `upper_lower_1.jpg`
- промпт:

> Square 1:1 fitness program cover, bold poster style. Same coach character: huge middle-aged bodybuilder, deep tan, heavy square jaw, short dark-blond hair combed back, gold aviator sunglasses, thick gold chain, black tank top; calm and confident. Bold black outline, cel shading, western comic look. Near-black background, no gym clutter, one hard warm amber spotlight, strong rim light, very high contrast; tan and gold are the bright spots. Clean graphic composition, readable at thumbnail size. The bottom quarter fades to pure black and stays empty. No text, no letters, no numbers, no logos, no other people. Concept: UPPER / LOWER split. The coach stands front-facing, shirtless with the gold chain and sunglasses; the image is split by a clean horizontal line at his waist: the UPPER half of his body (shoulders, chest, arms) glows warm amber like an anatomy chart, the LOWER half (legs) glows the same amber in a second panel — two clearly separated halves of one body, like two days, with a thin black gap between the halves.

## 🔁 Push/Pull/Legs

- slug: `ppl`
- выбран: `ppl_1.jpg`
- промпт:

> Square 1:1 fitness program cover, bold poster style. Same coach character: huge middle-aged bodybuilder, deep tan, heavy square jaw, short dark-blond hair combed back, gold aviator sunglasses, thick gold chain, black tank top; calm and confident. Bold black outline, cel shading, western comic look. Near-black background, no gym clutter, one hard warm amber spotlight, strong rim light, very high contrast; tan and gold are the bright spots. Clean graphic composition, readable at thumbnail size. The bottom quarter fades to pure black and stays empty. No text, no letters, no numbers, no logos, no other people. Concept: PUSH / PULL / LEGS. A triptych of three tall vertical panels side by side, separated by thin black gaps, the same coach in each: left panel — bench pressing a barbell (push), middle panel — top of a pull-up (pull), right panel — deep barbell back squat (legs). Each panel lit by its own amber spotlight. Graphic and rhythmic.

## 💪 Сплит на 3 дня

- slug: `split_3`
- выбран: `split_3_1.jpg`
- промпт:

> Square 1:1 fitness program cover, bold poster style. Same coach character: huge middle-aged bodybuilder, deep tan, heavy square jaw, short dark-blond hair combed back, gold aviator sunglasses, thick gold chain, black tank top; calm and confident. Bold black outline, cel shading, western comic look. Near-black background, no gym clutter, one hard warm amber spotlight, strong rim light, very high contrast; tan and gold are the bright spots. Clean graphic composition, readable at thumbnail size. The bottom quarter fades to pure black and stays empty. No text, no letters, no numbers, no logos, no other people. Concept: 3-DAY BODYBUILDING SPLIT. A triptych of three tall vertical panels side by side, separated by thin black gaps, the same coach in each from the waist up: left — chest, dumbbell fly with the chest glowing amber; middle — back, viewed from behind doing a lat pulldown with the wide back glowing amber; right — arms, a hard biceps curl with the arms glowing amber. Classic old-school bodybuilding mood.

## 🦵 Ягодицы и ноги — 3 дня

- slug: `glutes_legs`
- выбран: `w_bss_1.jpg`
- промпт:

> Square 1:1 fitness program cover, bold poster style. Bold black outline, flat fills with soft cel shading, western comic look, no photorealism. Near-black background with only a hint of dark brick, no gym clutter, one hard warm amber spotlight, strong rim light, very high contrast. Athletic, strong, confident, natural feminine proportions, fully clothed in the sports top and leggings, not sexualized. Clean graphic composition readable at thumbnail size. The bottom quarter fades to pure black and stays empty. No text, no letters, no numbers, no logos, no other people. Concept: GLUTES AND LEGS. Side view, she does a deep Bulgarian split squat: rear foot on a bench, front thigh parallel to the floor, torso upright, a dumbbell in each hand; her legs and glutes lit by the amber spotlight.

## Известные огрехи

- Чёрточки мелом у «Всё тело» не всегда ровно 2 и 3.

## Шесть программ второй партии (2026-12-05)

Тот же стиль и те же префиксы, что выше. Muse отдаёт кадр с чёрными полями — поля обрезаны по краю картинки, квадрат взят от верха (голова не режется) и ужат до 1024.

### 🪑 Первый месяц на тренажёрах

- ключ: `machines1`, slug: `start_machines`
- выбран: `machines_3.jpg` из трёх
- промпт:

> Square 1:1 fitness program cover, bold poster style. Same coach character: huge middle-aged bodybuilder, deep tan, heavy square jaw, short dark-blond hair combed back, gold aviator sunglasses, thick gold chain, black tank top; calm and confident. Bold black outline, cel shading, western comic look. Near-black background, no clutter, one hard warm amber spotlight, strong rim light, very high contrast; tan and gold are the bright spots. Clean graphic composition, readable at thumbnail size. The bottom quarter fades to pure black and stays empty. No text, no letters, no numbers, no logos, no other people. Concept: FIRST MONTH ON MACHINES, for complete beginners. The coach stands next to a weight-stack gym machine (a seated chest press / leg extension machine), one hand resting on the machine, the other pulling the selector pin out of the weight stack; the weight stack and the pin catch the amber spotlight. Friendly, welcoming, inviting pose — like showing a newcomer how to set the machine. Only this one machine, nothing else.

### 🌷 Старт для девушек — 2 дня

- ключ: `womenstart`, slug: `women_start2`
- выбран: `wstart_1.jpg` из трёх
- промпт:

> Square 1:1 fitness program cover, bold poster style. Bold black outline, flat fills with soft cel shading, western comic look, no photorealism. Near-black background with only a hint of dark brick, no gym clutter, one hard warm amber spotlight, strong rim light, very high contrast. Athletic, strong, confident, natural feminine proportions, fully clothed in the sports top and leggings, not sexualized. Clean graphic composition readable at thumbnail size. The bottom quarter fades to pure black and stays empty. No text, no letters, no numbers, no logos, no other people. Concept: BEGINNER START FOR WOMEN. She sits on a weight-stack hip abduction machine (seated outer-thigh machine), calm and smiling, one hand pulling the selector pin of the weight stack, which glows in the amber spotlight. Friendly, welcoming first-day-in-the-gym mood. Only this one machine.

### 🏠 Дома с гантелями

- ключ: `homedb`, slug: `home_dumbbells`
- выбран: `home_3.jpg` из трёх
- промпт:

> Square 1:1 fitness program cover, bold poster style. Same coach character: huge middle-aged bodybuilder, deep tan, heavy square jaw, short dark-blond hair combed back, gold aviator sunglasses, thick gold chain, black tank top; calm and confident. Bold black outline, cel shading, western comic look. Near-black background, no clutter, one hard warm amber spotlight, strong rim light, very high contrast; tan and gold are the bright spots. Clean graphic composition, readable at thumbnail size. The bottom quarter fades to pure black and stays empty. No text, no letters, no numbers, no logos, no other people. Concept: HOME WORKOUT WITH DUMBBELLS. A dark cozy living room at night instead of a gym: a sofa and a floor lamp in deep shadow, a rug on the floor. The coach stands on the rug doing a dumbbell biceps curl with a pair of adjustable dumbbells, warm floor-lamp light on him. Clearly a home, clearly only dumbbells.

### 🌸 Всё тело для девушек — 3 дня

- ключ: `womenfb3`, slug: `women_full_body3`
- выбран: `women_3.jpg` из трёх
- промпт:

> Square 1:1 fitness program cover, bold poster style. Bold black outline, flat fills with soft cel shading, western comic look, no photorealism. Near-black background with only a hint of dark brick, no gym clutter, one hard warm amber spotlight, strong rim light, very high contrast. Athletic, strong, confident, natural feminine proportions, fully clothed in the sports top and leggings, not sexualized. Clean graphic composition readable at thumbnail size. The bottom quarter fades to pure black and stays empty. No text, no letters, no numbers, no logos, no other people. Concept: FULL BODY FOR WOMEN, 3 days a week. She stands front-facing, relaxed and confident, holding a light dumbbell in one hand down by her side; her shoulders, arms, core, glutes and legs all glow evenly with a warm amber anatomy-chart highlight through the clothes, the whole body evenly highlighted. On the dark brick behind her, three thick vertical chalk strokes, nothing else written.

### 🍑 Низ и верх для девушек — 4 дня

- ключ: `womenlu4`, slug: `women_lower_upper4`
- выбран: `wlower_3.jpg` из трёх
- промпт:

> Square 1:1 fitness program cover, bold poster style. Bold black outline, flat fills with soft cel shading, western comic look, no photorealism. Near-black background with only a hint of dark brick, no gym clutter, one hard warm amber spotlight, strong rim light, very high contrast. Athletic, strong, confident, natural feminine proportions, fully clothed in the sports top and leggings, not sexualized. Clean graphic composition readable at thumbnail size. The bottom quarter fades to pure black and stays empty. No text, no letters, no numbers, no logos, no other people. Concept: LOWER AND UPPER BODY, 4 days a week. A 2x2 grid of four square panels separated by thin black gaps, the same woman in each: top-left Bulgarian split squat with dumbbells (rear foot on a bench), top-right cable kickback with an ankle strap, bottom-left seated lat pulldown, bottom-right seated dumbbell shoulder press. Each panel lit by its own amber spotlight.

### 🔥 Сила + масса — 4 дня

- ключ: `powerbuild`, slug: `power_size4`
- выбран: `power_2.jpg` из трёх
- промпт:

> Square 1:1 fitness program cover, bold poster style. Same coach character: huge middle-aged bodybuilder, deep tan, heavy square jaw, short dark-blond hair combed back, gold aviator sunglasses, thick gold chain, black tank top; calm and confident. Bold black outline, cel shading, western comic look. Near-black background, no clutter, one hard warm amber spotlight, strong rim light, very high contrast; tan and gold are the bright spots. Clean graphic composition, readable at thumbnail size. The bottom quarter fades to pure black and stays empty. No text, no letters, no numbers, no logos, no other people. Concept: STRENGTH PLUS SIZE, 4 days a week. A 2x2 grid of four square panels separated by thin black gaps, the same coach in each: top-left heavy barbell bench press with big plates (strength), top-right heavy barbell back squat (strength), bottom-left dumbbell incline press with a pump (size), bottom-right dumbbell biceps curl with a pump (size). Each panel lit by its own amber spotlight.
