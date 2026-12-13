# Герои экрана «Ты через 2 года»

Готовые фото для тех, кто не хочет грузить своё: два героя — один мужчина и
одна женщина, у каждого 12 фигур. Атлет выбирает фигуру, похожую на свою, и
этот кадр дальше правится моделью «тот же человек через 2 года тренировок».
Код бота их пока не использует — подключение отдельным PR.

## Сетка

Описания тела у мужчин и женщин разные (`BUILD_M`/`MUSCLE_M` и
`BUILD_F`/`MUSCLE_F` в скрипте): с общими описаниями женщины вышли с мужской
рамкой — плечи шире таза, «trained» с мужскими дельтами, жир только в животе.
Ниже — мужские; женские дословно в скрипте, к каждой женской фигуре
дописывается `FEMALE_PROPORTIONS` (тонкая талия, плечи не шире таза).

4 уровня жира (`build`) × 3 уровня мышц (`muscle`). Лицо, рост, возраст
(~30–35), причёска, кадр, свет и одежда у фигур одного пола одни и те же —
меняется только тело.

| `build` | в промпте |
|---|---|
| `lean` | low body fat: visible waistline, flat stomach |
| `average` | average body fat: slight softness at the waist and lower belly |
| `soft` | above-average body fat: noticeable belly and soft chest |
| `heavy` | high body fat: large round belly, thick waist |

| `muscle` | в промпте |
|---|---|
| `low` | little muscle: thin arms, narrow shoulders, flat chest |
| `some` | some muscle from occasional training: slightly fuller shoulders and arms |
| `trained` | clearly trained: broad shoulders, muscular arms and chest (у `lean` — виден пресс; у `soft`/`heavy` — мышцы под слоем жира, пресса нет) |

У `lean` с `low`/`some` к мышцам дописано «no visible abs»: без этого модель
рисовала кубики уже у `lean_some`, и колонки сливались с `trained`.

## Файлы

| Путь | Что |
|---|---|
| `media/future/heroes/<id>.jpg` | кадр 1024×1536, JPEG q90 |
| `media/future/heroes/thumbs/<id>.jpg` | превью 512×768 |
| `media/future/heroes/heroes.json` | `[{"id","gender","build","muscle","age"}]`; порядок — по полу (сначала `male`), внутри `build` от `lean` к `heavy`, внутри `muscle` от `low` к `trained`: сетка читается строками |
| `scripts/gen_future_heroes.py` | генерация; промпты дословно в нём |

`id` — `m_<build>_<muscle>` / `f_<build>_<muscle>`, например `m_soft_some`.
`age` у всех `30_39`.

## Одежда

Живот открыт у обоих — иначе по кадру не видно жира, а сетка на этом держится.

- Мужчина: без майки, тёмно-серые спортивные шорты до колена.
- Женщина: чёрный спортивный топ-бра на широких лямках, закрытый, как для
  зала; живот открыт от нижних рёбер до пояса шорт; тёмно-серые шорты до
  середины бедра.

Нейтральная поза, руки вдоль тела, без сексуализации.

## Как сняты

1. Эталон пола (`m_average_some`, `f_average_some`) — `images.generate`
   базовым промптом (`BASE_PROMPT`). Женский эталон выбран владельцем из двух
   вариантов (2026-12-08).
2. Остальные 11 каждого пола — `images.edit` от своего эталона, промпт
   `EDIT_PROMPT`: «Same person, same face, same hair, same height, same pose,
   same …, same scene, camera, lighting and framing as the reference image.
   Change ONLY the body to: <жир>; <мышцы>.»
4. Женщины перегенерированы целиком (2026-12-08): новый эталон —
   `images.generate`, не правка от старого (тот задавал мужскую рамку).
   Из женского промпта убраны «not a fitness model» и повторы «hips»: вместе
   они делали эталон `average` полным, и вся шкала съезжала. `heavy` описан
   усиленно («clearly overweight, much heavier than a soft build… no muscle
   definition»): от стройного эталона правка иначе не дотягивала до soft.
3. Кадр уехал (другое лицо, фон, ракурс, обрезка, одежда, текст, не по
   центру) — перегенерировать: `python3 -B scripts/gen_future_heroes.py m_soft_some`.

Модель — `config.OPENAI_IMAGE_MODEL` (`gpt-image-2.5-sunburst`, ключ бота),
1024×1536; мужчины сняты на quality high, женщины — на medium (решение
владельца; в скрипте сейчас `QUALITY = "medium"`). `input_fidelity` не передаётся: эта модель отвечает
на него 400 `invalid_input_fidelity_model` (проверено 2026-12-08). То же
касается `future_you.py`, который шлёт `input_fidelity` в `images.edit`, —
см. описание PR.

Перегенерить эталон — значит перегенерить весь пол: остальные сняты по нему.

## Проверка монотонности (2026-12-13)

Сетка проверяется не на глаз, а замером силуэта (маска `rembg`
`u2net_human_seg`, кадр 512×768): по оси жира — площадь силуэта, ширина на
уровне живота, таза и бёдер; по оси мышц — ширина по плечам и толщина руки
там, где она отделена от торса. Рельеф (пресс) силуэтом не меряется.

Первая проверка нашла: у женщин lean и average почти совпадали (average по
просьбе владельца стал стройнее), у `f_average_trained` бёдра уже, чем у
`f_lean_trained`; some → trained по ширине плеч почти не рос — у женщин во всех
строках, у мужчин в lean и average. Перегенерированы `f_lean_*`, `f_*_trained`,
`m_lean_trained`, `m_average_trained`: женский lean — «very slim… clearly slimmer
than an average figure», женский trained — «visibly fuller rounded shoulders and
firmer, fuller arms than an occasional trainee», мужским lean/average trained
дописано «noticeably broader shoulders and thicker arms than someone who trains
occasionally». После этого обе оси монотонны у обоих полов (бёдра женщины по
столбцу low: 123 → 134 → 155 → 201 px, плечи по строке lean: 228 → 232 → 241 px).

### Строка heavy у женщин (2026-12-13)

Все три кадра heavy выходили одинаково мягкими: «no muscle definition visible
anywhere» в описании heavy глушило ось мышц, а живот ложился «фартуком».
Теперь heavy описан без этой фразы, а `f_heavy_some` и `f_heavy_trained`
правятся не от эталона, а от готового `f_heavy_low` (`CHAIN` в скрипте,
промпт `CHAIN_PROMPT`: «Keep exactly the same amount of body fat… Change ONLY the
muscles»): от стройного эталона модель не может сразу и сильно добавить жир, и
развести мышцы. По ширине силуэта мышцы в этой строке не растут (жир тот же) —
разница видна по форме и плотности плеч, рук и ног.

## Жир против рельефа (2026-12-13)

Проверка глазами всех 24 кадров: рельеф не должен спорить с жиром на животе.
Переделаны четыре кадра (medium):

- `m_soft_trained`, `m_heavy_trained`, `f_heavy_trained` — при животе были
  прорисованные дельты и руки. Теперь правятся от `*_low` той же строки
  (`CHAIN`, жир тот же), мышцы крупнее, но гладкие под жиром: без
  прорисовки, разделений и пресса.
- `f_average_trained` — на среднем жире были видны кубики. Пресс по задумке
  только у `lean_trained`, остальным trained — тонус без кубиков.
