# Картинка «What can this bot do?» в Telegram

Файл: `media/bot/description_640x360.jpg` (640×360, JPEG q90). Заливает владелец:
BotFather → /mybots → бот → Edit Bot → Edit Description Picture.

## Как сделана

- Модель: fal.ai `meta/muse-image/edit`, `aspect_ratio: 16:9`, `num_images: 1` (ключа Novita в среде нет). Сид API не возвращает: повтор даст другую картинку, похожую по составу.
- Референс (image 1): иконка приложения `training_log_bot_ios/TrainingLog/Resources/Assets.xcassets/AppIcon.appiconset/AppIcon.png`.
- Выход 2048×1152 ужат до 640×360.
- Вариантов 10. В первых шести рука и стрелка стояли правее центра, и при обрезке до квадрата резало гантель или конец стрелки. Поэтому в промпте герой поставлен строго в центр, а края оставлены пустыми. Выбран вариант 9 из второй партии, при обрезке до квадрата (средние 56%) рука, гантель и стрелка целы.

## Промпт

Префикс:

> Image 1 is the app icon: the reference for the art style, the arm, the dumbbell, the arrow, the brick and the lamp. Redraw this same scene as a new wide composition.

Основной текст:

> Wide 16:9 illustration, 1280x720 (will be downscaled to 640x360 for the Telegram bot description picture). Same art style and world as the attached app icon (reference image): western comic / arcade-cover look, bold black outline, flat fills with cel shading, no photorealism, no 3D render. Night basement gym: dark red brick wall, a single lamp on a wire casting warm amber light, cold dark-grey iron. Hero of the frame, EXACTLY in the horizontal center of the frame, smaller so it fits the middle with dark space around: a huge tanned muscular arm gripping a heavy dumbbell, exactly like on the icon, lit by the lamp. Behind it, on the brick wall, a big bold orange rising arrow chart going up to the right (the same arrow as on the icon), starting just left of the arm and ending just right of the dumbbell, the arrow tip well inside the frame, far from the right edge — progress. Left quarter and right quarter of the frame: only calm dark brick, nothing important there. The lamp hangs above, left of center. Composition must survive a center crop to a square (keep arm + arrow within the middle 60%). Palette: brick red, amber, orange, warm tan, charcoal; orange arrow is the brightest spot. No text, no letters, no numbers, no logos, no watermarks, no faces, no other people, no brands.
