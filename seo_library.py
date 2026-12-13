"""Публичный сайт, третья часть (seo_pages.py — каркас): разделы-библиотеки и
страницы для переезда.

- `/muscles`, `/muscles/<группа>` — группы мышц каталога бота: упражнения со
  своей страницей техники (карточки с кадрами), остальные упражнения
  каталога на эту группу и программы, которые её тренируют, — с числом
  подходов за цикл, посчитанным тем же правилом, что у бота
  (`seed_data.volume_split`: становая — пополам спине и задней цепи ног).
- `/compare`, `/compare/<a>-vs-<b>` — упражнение против упражнения: таблица
  (мышцы, снаряд, сложность, когда что брать) и свой разбор у каждой пары.
- `/glossary` — словарь зала одной страницей: у термина свой раздел с
  якорем (`#rpe`) и ссылками на калькуляторы (DefinedTerm в JSON-LD);
  старые `/glossary/<термин>` — 301 на якорь.
- `/guides`, `/guides/<тема>` — статьи голосом тренера, со ссылками на
  исследования, где названо число (`GUIDE_SOURCES`).
- `/alternatives/<приложение>` — честный список «чем заменить»: мы первые,
  остальные — факты по данным на декабрь 2026 со ссылками. Сравнения
  `/vs/*`, цены `/compare/pricing` и «Как я сравниваю» — seo_compare.py.
- `/templates/workout-log` — шаблон дневника (файлы — seo_template.py).
- `/about` — о проекте.

Тексты — `seo.*` в каталоге; ссылки внутри текста — плейсхолдеры
(`{rm1}`, `{ex_back_squat}`, `{guide_plateau}`), их подставляет
`link_params`: адрес на языке страницы, сломанной ссылки быть не может —
неизвестный плейсхолдер валит рендер (и тест).
"""

from __future__ import annotations

import re
from typing import Optional

import config
import exercise_media
import seed_data
import seo_design
import seo_pages as sp

Page = sp.Page

# ---------- данные разделов ----------

# Группы мышц: адрес → (каноническая группа каталога, мишень или None).
MUSCLES: tuple[tuple[str, str, Optional[str]], ...] = (
    ("chest", "Грудь", None),
    ("back", "Спина", None),
    ("shoulders", "Плечи", None),
    ("side-delts", "Плечи", "side_delts"),
    ("rear-delts", "Плечи", "rear_delts"),
    ("biceps", "Бицепс", None),
    ("triceps", "Трицепс", None),
    ("abs", "Пресс", None),
    ("quads", "Ноги", "quads"),
    ("hamstrings", "Ноги", "hamstrings"),
    ("glutes", "Ноги", "glutes"),
    ("calves", "Ноги", "calves"),
)
_MUSCLE_BY_URL = {url: (group, target) for url, group, target in MUSCLES}

# Пары «упражнение против упражнения» — только среди страниц техники.
PAIRS: tuple[tuple[str, str], ...] = (
    ("bench-press", "dumbbell-bench-press"),
    ("back-squat", "leg-press"),
    ("deadlift", "sumo-deadlift"),
    ("pull-up", "lat-pulldown"),
    ("back-squat", "front-squat"),
    ("deadlift", "romanian-deadlift"),
    ("barbell-row", "seated-cable-row"),
    ("overhead-press", "seated-dumbbell-press"),
    ("bench-press", "incline-bench-press"),
    ("pull-up", "chin-up"),
    ("hip-thrust", "glute-bridge"),
    ("lying-leg-curl", "seated-leg-curl"),
    ("romanian-deadlift", "stiff-leg-deadlift"),
    ("barbell-curl", "dumbbell-curl"),
    ("dumbbell-curl", "hammer-curl"),
    ("triceps-pushdown", "skull-crusher"),
    ("dips", "push-up"),
    ("cable-crossover", "dumbbell-fly"),
    ("deadlift", "trap-bar-deadlift"),
    ("bulgarian-split-squat", "dumbbell-lunge"),
    ("hack-squat", "back-squat"),
    ("leg-press", "hack-squat"),
    ("barbell-row", "t-bar-row"),
    ("deadlift", "rack-pull"),
    # Пятая волна — запросы «X vs Y», по которым сайт уже показывается в поиске.
    ("front-squat", "leg-press"),
    ("overhead-press", "seated-barbell-press"),
    ("overhead-press", "arnold-press"),
    ("seated-dumbbell-press", "machine-shoulder-press"),
    ("incline-dumbbell-press", "incline-bench-press"),
    ("dumbbell-bench-press", "machine-chest-press"),
    ("bench-press", "smith-machine-bench-press"),
    ("bench-press", "floor-press"),
    ("close-grip-bench-press", "dips"),
    ("skull-crusher", "overhead-cable-extension"),
    ("rope-pushdown", "triceps-pushdown"),
    ("hammer-curl", "reverse-curl"),
    ("preacher-curl", "concentration-curl"),
    ("barbell-curl", "ez-bar-curl"),
    ("lateral-raise", "cable-lateral-raise"),
    ("rear-delt-fly", "face-pull"),
    ("upright-row", "lateral-raise"),
    ("barbell-shrug", "dumbbell-shrug"),
    ("lat-pulldown", "close-grip-lat-pulldown"),
    ("lat-pulldown", "underhand-lat-pulldown"),
    ("pull-up", "assisted-pull-up"),
    ("inverted-row", "pull-up"),
    ("one-arm-dumbbell-row", "barbell-row"),
    ("back-squat", "goblet-squat"),
    ("back-squat", "smith-machine-squat"),
    ("romanian-deadlift", "good-morning"),
    ("deadlift", "back-squat"),
    ("standing-calf-raise", "seated-calf-raise"),
    ("hanging-leg-raise", "hanging-knee-raise"),
    ("cable-crossover", "pec-deck"),
)

# Снаряд и порог входа у упражнений из пар: (снаряд, сложность 1–3).
# 1 — можно с первой тренировки, 2 — нужна пара недель на технику,
# 3 — техника решает, начинать с лёгкого веса и с видео.
EX_FACTS: dict[str, tuple[str, int]] = {
    "bench-press": ("barbell", 2), "dumbbell-bench-press": ("dumbbells", 1),
    "back-squat": ("barbell", 3), "leg-press": ("machine", 1), "front-squat": ("barbell", 3),
    "deadlift": ("barbell", 3), "sumo-deadlift": ("barbell", 3), "romanian-deadlift": ("barbell", 2),
    "stiff-leg-deadlift": ("barbell", 2), "trap-bar-deadlift": ("trap_bar", 2),
    "pull-up": ("bar", 2), "chin-up": ("bar", 2), "lat-pulldown": ("cable", 1),
    "barbell-row": ("barbell", 2), "seated-cable-row": ("cable", 1),
    "overhead-press": ("barbell", 2), "seated-dumbbell-press": ("dumbbells", 1),
    "incline-bench-press": ("barbell", 2),
    "hip-thrust": ("barbell", 2), "glute-bridge": ("barbell", 1),
    "lying-leg-curl": ("machine", 1), "seated-leg-curl": ("machine", 1),
    "barbell-curl": ("barbell", 1), "dumbbell-curl": ("dumbbells", 1), "hammer-curl": ("dumbbells", 1),
    "triceps-pushdown": ("cable", 1), "skull-crusher": ("ez_bar", 2),
    "dips": ("bars", 2), "push-up": ("bodyweight", 1),
    "cable-crossover": ("cable", 1), "dumbbell-fly": ("dumbbells", 1),
    "bulgarian-split-squat": ("dumbbells", 2), "dumbbell-lunge": ("dumbbells", 1),
    "incline-dumbbell-press": ("dumbbells", 1), "lateral-raise": ("dumbbells", 1),
    "goblet-squat": ("kettlebell", 1), "back-extension": ("bench", 1), "standing-calf-raise": ("machine", 1),
    "one-arm-dumbbell-row": ("dumbbells", 1), "good-morning": ("barbell", 3), "plank": ("bodyweight", 1),
    "hanging-leg-raise": ("bar", 2), "decline-bench-press": ("barbell", 2), "close-grip-bench-press": ("barbell", 2),
    "machine-chest-press": ("machine", 1), "pec-deck": ("machine", 1), "rope-pushdown": ("cable", 1),
    "overhead-cable-extension": ("cable", 1), "triceps-kickback": ("dumbbells", 1), "bench-dips": ("bench", 1),
    "ez-bar-curl": ("ez_bar", 1), "incline-dumbbell-curl": ("dumbbells", 1), "concentration-curl": ("dumbbells", 1),
    "preacher-curl": ("ez_bar", 1), "arnold-press": ("dumbbells", 2), "face-pull": ("cable", 1),
    "rear-delt-fly": ("dumbbells", 1), "upright-row": ("barbell", 2), "front-raise": ("dumbbells", 1),
    "machine-shoulder-press": ("machine", 1), "t-bar-row": ("barbell", 2), "rack-pull": ("barbell", 2),
    "straight-arm-pulldown": ("cable", 1), "inverted-row": ("bodyweight", 1), "hack-squat": ("machine", 2),
    "leg-extension": ("machine", 1), "step-up": ("dumbbells", 1), "barbell-lunge": ("barbell", 2),
    "crunch": ("bodyweight", 1), "cable-crunch": ("cable", 1), "ab-wheel-rollout": ("wheel", 3),
    "side-plank": ("bodyweight", 1),
    # Четвёртая волна.
    "dumbbell-shrug": ("dumbbells", 1), "barbell-shrug": ("barbell", 1), "hanging-knee-raise": ("bar", 1),
    "wrist-curl": ("barbell", 1), "reverse-wrist-curl": ("barbell", 1), "cable-lateral-raise": ("cable", 1),
    "cable-curl": ("cable", 1), "triceps-dips": ("bars", 2), "overhead-dumbbell-extension": ("dumbbells", 1),
    "reverse-crunch": ("bodyweight", 1), "reverse-pec-deck": ("machine", 1), "dumbbell-skull-crusher": ("dumbbells", 1),
    "bicycle-crunch": ("bodyweight", 1), "close-grip-lat-pulldown": ("cable", 1), "rope-hammer-curl": ("cable", 1),
    "russian-twist": ("bodyweight", 1), "machine-bicep-curl": ("machine", 1), "smith-machine-bench-press": ("machine", 1),
    "machine-row": ("machine", 1), "reverse-curl": ("barbell", 1), "lying-leg-raise": ("bodyweight", 1),
    "hammer-strength-chest-press": ("machine", 1), "smith-machine-squat": ("machine", 2),
    "standing-dumbbell-press": ("dumbbells", 2), "ab-crunch-machine": ("machine", 1), "decline-crunch": ("bench", 1),
    "decline-dumbbell-press": ("dumbbells", 1), "underhand-lat-pulldown": ("cable", 1), "seated-barbell-press": ("barbell", 2),
    "close-grip-push-up": ("bodyweight", 1), "pallof-press": ("cable", 1), "incline-dumbbell-fly": ("dumbbells", 1),
    "reverse-grip-barbell-row": ("barbell", 2), "seated-calf-raise": ("machine", 1), "close-grip-dumbbell-press": ("dumbbells", 1),
    "cable-wood-chop": ("cable", 1), "chest-supported-dumbbell-row": ("dumbbells", 1), "dumbbell-pullover": ("dumbbells", 2),
    "hip-abduction-machine": ("machine", 1), "hip-adduction-machine": ("machine", 1), "dead-bug": ("bodyweight", 1),
    "jm-press": ("barbell", 3), "sit-up": ("bodyweight", 1), "bodyweight-glute-bridge": ("bodyweight", 1),
    "cable-glute-kickback": ("cable", 1), "bent-over-dumbbell-row": ("dumbbells", 2), "zottman-curl": ("dumbbells", 1),
    "standing-leg-curl": ("machine", 1), "reverse-hyperextension": ("machine", 1), "kettlebell-swing": ("kettlebell", 2),
    "bodyweight-squat": ("bodyweight", 1), "walking-lunge": ("barbell", 2), "reverse-lunge": ("dumbbells", 1),
    "dumbbell-squat": ("dumbbells", 1), "deficit-deadlift": ("barbell", 3), "box-squat": ("barbell", 2),
    "floor-press": ("barbell", 2), "assisted-pull-up": ("bar", 1), "dumbbell-stiff-leg-deadlift": ("dumbbells", 2),
    "weighted-pull-up": ("bar", 3),
}

GLOSSARY: tuple[str, ...] = (
    "e1rm", "rpe", "rir", "tonnage", "double-progression", "superset", "drop-set",
    "warm-up-set", "working-set", "plateau", "deload", "hypertrophy",
    "pr", "1rm", "amrap", "training-to-failure", "volume", "frequency", "training-max", "linear-progression",
    "compound-exercise",
)

NUTRITION_GUIDES: tuple[str, ...] = (
    "protein-per-day", "creatine", "whey-protein", "calories-for-muscle-gain", "cutting-without-losing-muscle",
    "caffeine-before-workout", "pre-and-post-workout-meal", "supplements-that-work",
)
GUIDES: tuple[str, ...] = (
    "how-to-keep-a-workout-log", "progressive-overload", "rest-between-sets", "break-a-plateau",
    "sets-per-muscle-per-week", "estimate-1rm-safely", "warm-up-before-lifting",
    "switch-from-hevy-or-strong", "choose-a-program", "film-your-set",
    # Четвёртая волна: понятия и программы.
    "compound-vs-isolation", "strength-vs-hypertrophy", "how-long-should-a-workout-be", "first-week-in-the-gym",
    "common-gym-mistakes", "strength-training-after-40", "beginner-gains", "junk-volume",
    "beginner-gym-program", "muscle-gain-program", "gym-program-for-women", "increase-bench-press",
    "reps-for-muscle-growth", "training-frequency",
    # Пятая волна: питание и спортпит (своей группой на /guides).
    *NUTRITION_GUIDES,
)
GUIDE_SECTIONS = {
    "how-to-keep-a-workout-log": 6, "progressive-overload": 6, "rest-between-sets": 6, "break-a-plateau": 7,
    "sets-per-muscle-per-week": 6, "estimate-1rm-safely": 6, "warm-up-before-lifting": 6,
    "switch-from-hevy-or-strong": 6, "choose-a-program": 6, "film-your-set": 6,
    **{g: 8 for g in ("compound-vs-isolation", "strength-vs-hypertrophy", "how-long-should-a-workout-be",
                      "first-week-in-the-gym", "common-gym-mistakes", "strength-training-after-40", "beginner-gains",
                      "junk-volume", "beginner-gym-program", "muscle-gain-program", "gym-program-for-women",
                      "increase-bench-press", "reps-for-muscle-growth", "training-frequency")},
    **{g: 8 for g in NUTRITION_GUIDES},
}

# Исследования, на которые опирается статья там, где названо число. Подпись —
# библиографическая (латиница), одинаковая на обоих языках.
_SCHOENFELD_2017 = ("Schoenfeld, Ogborn, Krieger (2017). Dose-response relationship between weekly resistance training volume "
                    "and increases in muscle mass. J Sports Sci", "https://pubmed.ncbi.nlm.nih.gov/27433992/")
_PELLAND = ("Pelland et al. The Resistance Training Dose Response: meta-regressions on weekly volume and frequency. "
            "Sports Med", "https://pubmed.ncbi.nlm.nih.gov/41343037/")
_FREQ_2016 = ("Schoenfeld, Ogborn, Krieger (2016). Effects of resistance training frequency on measures of muscle "
              "hypertrophy. Sports Med", "https://pubmed.ncbi.nlm.nih.gov/27102172/")
_REST_2016 = ("Schoenfeld et al. (2016). Longer interset rest periods enhance muscle strength and hypertrophy in "
              "resistance-trained men. J Strength Cond Res", "https://pubmed.ncbi.nlm.nih.gov/26605807/")
_REST_2024 = ("Singer et al. (2024). Give it a rest: a systematic review with Bayesian meta-analysis on inter-set rest "
              "interval duration and muscle hypertrophy. Front Sports Act Living", "https://pubmed.ncbi.nlm.nih.gov/39205815/")
_RIR = ("Zourdos et al. (2016). Novel resistance training-specific RPE scale measuring repetitions in reserve. "
        "J Strength Cond Res", "https://pubmed.ncbi.nlm.nih.gov/26049792/")
_PLOTKIN = ("Plotkin et al. (2022). Progressive overload without progressing load? The effects of load or repetition "
            "progression on muscular adaptations. PeerJ", "https://peerj.com/articles/14142")
_FAILURE = ("Refalo et al. (2023). Influence of resistance training proximity-to-failure on skeletal muscle "
            "hypertrophy: a systematic review with meta-analysis. Sports Med", "https://pmc.ncbi.nlm.nih.gov/articles/PMC9935748/")
_DELOAD_TRIAL = ("Coleman et al. (2024). Gaining more from doing less? The effects of a one-week deload period during "
                 "supervised resistance training on muscular adaptations. PeerJ", "https://peerj.com/articles/16777")
_DELOAD_SURVEY = ("Rogerson et al. (2024). Deloading practices in strength and physique sports: a cross-sectional survey. "
                  "Sports Med Open", "https://sportsmedicine-open.springeropen.com/articles/10.1186/s40798-024-00691-y")
_PROTEIN = ("Morton et al. (2018). A systematic review, meta-analysis and meta-regression of the effect of protein "
            "supplementation on resistance training-induced gains in muscle mass and strength. Br J Sports Med",
            "https://pubmed.ncbi.nlm.nih.gov/28698222/")
_WARMUP_META = ("Fradkin, Zazryn, Smoliga (2010). Effects of warming-up on physical performance: a systematic review "
                "with meta-analysis. J Strength Cond Res", "https://pubmed.ncbi.nlm.nih.gov/19996770/")
_WARMUP_RT = ("Ribeiro et al. (2021). The effect of warm-up in resistance training and strength performance: "
              "a systematic review. Motricidade", "https://revistas.rcaap.pt/motricidade/article/view/21143")

_LOAD_2017 = ("Schoenfeld, Grgic, Ogborn, Krieger (2017). Strength and hypertrophy adaptations between low- vs. high-load "
              "resistance training: a systematic review and meta-analysis. J Strength Cond Res",
              "https://pubmed.ncbi.nlm.nih.gov/28834797/")
_GENTIL_2015 = ("Gentil, Soares, Bottaro (2015). Single vs. multi-joint resistance exercises: effects on muscle strength and "
                "hypertrophy. Asian J Sports Med", "https://brieflands.com/articles/asjsm-21609.html")
_FAILURE_GRGIC = ("Grgic, Schoenfeld, Orazem, Sabol (2022). Effects of resistance training performed to repetition failure or "
                  "non-failure on muscular strength and hypertrophy: a systematic review and meta-analysis. J Sport Health Sci",
                  "https://vuir.vu.edu.au/42420/")
_FREQ_STRENGTH = ("Grgic et al. (2018). Effect of resistance training frequency on gains in muscular strength: a systematic "
                  "review and meta-analysis. Sports Med", "https://vuir.vu.edu.au/37695/")
_FREQ_2019 = ("Grgic, Schoenfeld, Latella (2019). Resistance training frequency and skeletal muscle hypertrophy: a review of "
              "available evidence. J Sci Med Sport", "https://pubmed.ncbi.nlm.nih.gov/30236847/")
_SARIC = ("Šarić et al. (2019). Resistance training frequencies of 3 and 6 times per week produce similar muscular adaptations "
          "in resistance-trained men. J Strength Cond Res", "https://pubmed.ncbi.nlm.nih.gov/30363041/")
_NSCA_OLDER = ("Fragala et al. (2019). Resistance training for older adults: position statement from the National Strength and "
               "Conditioning Association. J Strength Cond Res", "https://pubmed.ncbi.nlm.nih.gov/31343601/")
_BORDE = ("Borde, Hortobágyi, Granacher (2015). Dose-response relationships of resistance training in healthy old adults: "
          "a systematic review and meta-analysis. Sports Med", "https://pmc.ncbi.nlm.nih.gov/articles/PMC4656698/")
_ROBERTS = ("Roberts, Nuckols, Krieger (2020). Sex differences in resistance training: a systematic review and meta-analysis. "
            "J Strength Cond Res", "https://pubmed.ncbi.nlm.nih.gov/32218059/")

# Питание и спортпит. Позиции ISSN — открытые обзоры в J Int Soc Sports Nutr.
_ISSN_PROTEIN = ("Jäger et al. (2017). International Society of Sports Nutrition position stand: protein and exercise. "
                 "J Int Soc Sports Nutr", "https://pubmed.ncbi.nlm.nih.gov/28642676/")
_ISSN_CREATINE = ("Kreider et al. (2017). International Society of Sports Nutrition position stand: safety and efficacy of "
                  "creatine supplementation in exercise, sport, and medicine. J Int Soc Sports Nutr",
                  "https://pubmed.ncbi.nlm.nih.gov/28615996/")
_ISSN_CAFFEINE = ("Guest et al. (2021). International Society of Sports Nutrition position stand: caffeine and exercise "
                  "performance. J Int Soc Sports Nutr", "https://pubmed.ncbi.nlm.nih.gov/33388079/")
_TIMING = ("Aragon, Schoenfeld (2013). Nutrient timing revisited: is there a post-exercise anabolic window? "
           "J Int Soc Sports Nutr", "https://pubmed.ncbi.nlm.nih.gov/23360586/")
_HELMS = ("Helms, Aragon, Fitschen (2014). Evidence-based recommendations for natural bodybuilding contest preparation: "
          "nutrition and supplementation. J Int Soc Sports Nutr", "https://pubmed.ncbi.nlm.nih.gov/24864135/")
_IRAKI = ("Iraki et al. (2019). Nutrition recommendations for bodybuilders in the off-season: a narrative review. "
          "Sports (Basel)", "https://pubmed.ncbi.nlm.nih.gov/31247944/")

GUIDE_SOURCES: dict[str, tuple[tuple[str, str], ...]] = {
    "how-to-keep-a-workout-log": (_PLOTKIN, _RIR),
    "progressive-overload": (_PLOTKIN, _FAILURE, _RIR),
    "rest-between-sets": (_REST_2016, _REST_2024),
    "break-a-plateau": (_PELLAND, _DELOAD_TRIAL, _DELOAD_SURVEY, _FAILURE, _PROTEIN),
    "sets-per-muscle-per-week": (_SCHOENFELD_2017, _PELLAND, _FREQ_2016),
    "estimate-1rm-safely": (_RIR,),
    "warm-up-before-lifting": (_WARMUP_META, _WARMUP_RT),
    "switch-from-hevy-or-strong": (),
    "choose-a-program": (_FREQ_2016, _PELLAND, _SCHOENFELD_2017),
    "film-your-set": (),
    "compound-vs-isolation": (_GENTIL_2015, _SCHOENFELD_2017, _PELLAND,),
    "strength-vs-hypertrophy": (_LOAD_2017, _SCHOENFELD_2017, _REST_2016,),
    "how-long-should-a-workout-be": (_REST_2016, _REST_2024, _SCHOENFELD_2017,),
    "first-week-in-the-gym": (_WARMUP_META, _RIR,),
    "common-gym-mistakes": (_PLOTKIN, _FAILURE, _REST_2016,),
    "strength-training-after-40": (_NSCA_OLDER, _BORDE, _WARMUP_META,),
    "beginner-gains": (_LOAD_2017, _SCHOENFELD_2017, _PLOTKIN,),
    "junk-volume": (_PELLAND, _FAILURE, _FAILURE_GRGIC, _SCHOENFELD_2017,),
    "beginner-gym-program": (_FREQ_2016, _SCHOENFELD_2017, _PLOTKIN,),
    "muscle-gain-program": (_SCHOENFELD_2017, _PELLAND, _PROTEIN, _LOAD_2017,),
    "gym-program-for-women": (_ROBERTS, _SCHOENFELD_2017, _LOAD_2017,),
    "increase-bench-press": (_FREQ_STRENGTH, _LOAD_2017, _PLOTKIN,),
    "reps-for-muscle-growth": (_LOAD_2017, _FAILURE, _FAILURE_GRGIC, _PLOTKIN,),
    "training-frequency": (_FREQ_2016, _FREQ_2019, _SARIC, _FREQ_STRENGTH, _PELLAND,),
    "protein-per-day": (_PROTEIN, _ISSN_PROTEIN, _HELMS),
    "creatine": (_ISSN_CREATINE,),
    "whey-protein": (_PROTEIN, _ISSN_PROTEIN, _TIMING),
    "calories-for-muscle-gain": (_IRAKI, _PROTEIN, _SCHOENFELD_2017),
    "cutting-without-losing-muscle": (_HELMS, _ISSN_PROTEIN, _PROTEIN),
    "caffeine-before-workout": (_ISSN_CAFFEINE,),
    "pre-and-post-workout-meal": (_TIMING, _ISSN_PROTEIN, _ISSN_CAFFEINE),
    "supplements-that-work": (_ISSN_CREATINE, _ISSN_CAFFEINE, _PROTEIN, _ISSN_PROTEIN),
}

# Ссылки «читать дальше» у термина: имена плейсхолдеров link_params.
TERM_LINKS: dict[str, tuple[str, ...]] = {
    "e1rm": ("rm1", "rpe", "goal", "guide_estimate_1rm_safely"),
    "rpe": ("rpe", "term_rir", "rm1", "guide_progressive_overload"),
    "rir": ("term_rpe", "rpe", "guide_progressive_overload"),
    "tonnage": ("tonnage", "term_hypertrophy", "guide_sets_per_muscle_per_week"),
    "double-progression": ("guide_progressive_overload", "term_plateau", "programs"),
    "superset": ("timer", "guide_rest_between_sets", "term_drop_set"),
    "drop-set": ("term_superset", "term_working_set", "tonnage"),
    "warm-up-set": ("warmup", "guide_warm_up_before_lifting", "term_working_set"),
    "working-set": ("term_warm_up_set", "rpe", "guide_sets_per_muscle_per_week"),
    "plateau": ("guide_break_a_plateau", "term_deload", "term_double_progression"),
    "deload": ("guide_break_a_plateau", "term_plateau", "programs"),
    "hypertrophy": ("guide_sets_per_muscle_per_week", "muscles", "guide_rest_between_sets"),
    "pr": ("rm1", "term_e1rm", "guide_progressive_overload"),
    "1rm": ("rm1", "term_e1rm", "guide_estimate_1rm_safely", "strength"),
    "amrap": ("t531", "term_rpe", "term_training_to_failure"),
    "training-to-failure": ("term_rir", "guide_junk_volume", "term_rpe"),
    "volume": ("guide_sets_per_muscle_per_week", "vol", "term_tonnage"),
    "frequency": ("guide_training_frequency", "splits", "split_full_body_vs_split"),
    "training-max": ("t531", "term_1rm", "rm1"),
    "linear-progression": ("prog_strength5x5", "term_double_progression", "guide_beginner_gains"),
    "compound-exercise": ("guide_compound_vs_isolation", "exercises", "term_volume"),
}

GUIDE_LINKS: dict[str, tuple[str, ...]] = {
    "how-to-keep-a-workout-log": ("template", "telegram", "term_e1rm", "guide_progressive_overload"),
    "progressive-overload": ("term_double_progression", "rm1", "guide_break_a_plateau", "programs"),
    "rest-between-sets": ("timer", "term_superset", "guide_sets_per_muscle_per_week"),
    "break-a-plateau": ("term_deload", "term_plateau", "guide_progressive_overload", "ai"),
    "sets-per-muscle-per-week": ("muscles", "programs", "term_working_set", "tonnage"),
    "estimate-1rm-safely": ("rm1", "rpe", "warmup", "goal"),
    "warm-up-before-lifting": ("warmup", "rpe", "term_warm_up_set"),
    "switch-from-hevy-or-strong": ("import_hevy", "import_strong", "import_lyfta", "template", "vs_hevy"),
    "choose-a-program": ("programs", "ai", "guide_sets_per_muscle_per_week", "muscles"),
    "film-your-set": ("video", "exercises", "ai"),
    "compound-vs-isolation": ("term_compound_exercise", "exercises", "muscles", "guide_sets_per_muscle_per_week"),
    "strength-vs-hypertrophy": ("rm1", "term_hypertrophy", "guide_reps_for_muscle_growth", "programs"),
    "how-long-should-a-workout-be": ("timer", "term_superset", "guide_rest_between_sets", "splits"),
    "first-week-in-the-gym": ("guide_beginner_gym_program", "warmup", "exercises", "telegram"),
    "common-gym-mistakes": ("guide_progressive_overload", "video", "guide_how_to_keep_a_workout_log", "term_deload"),
    "strength-training-after-40": ("guide_beginner_gym_program", "warmup", "guide_rest_between_sets", "term_rpe"),
    "beginner-gains": ("goal", "term_linear_progression", "guide_beginner_gym_program", "rm1"),
    "junk-volume": ("term_training_to_failure", "term_working_set", "vol", "guide_sets_per_muscle_per_week"),
    "beginner-gym-program": ("guide_first_week_in_the_gym", "programs", "split_3_day", "guide_beginner_gains"),
    "muscle-gain-program": ("guide_sets_per_muscle_per_week", "splits", "guide_reps_for_muscle_growth", "vol"),
    "gym-program-for-women": ("prog_glutes3", "prog_fullbody3", "muscles", "guide_beginner_gym_program"),
    "increase-bench-press": ("ex_bench_press", "rm1", "t531", "video"),
    "reps-for-muscle-growth": ("guide_strength_vs_hypertrophy", "term_rir", "guide_junk_volume", "rm1"),
    "training-frequency": ("split_full_body_vs_split", "splits", "term_frequency", "guide_sets_per_muscle_per_week"),
    "protein-per-day": ("protein", "calories", "guide_whey_protein", "guide_muscle_gain_program"),
    "creatine": ("guide_supplements_that_work", "guide_protein_per_day", "rm1", "protein"),
    "whey-protein": ("protein", "guide_protein_per_day", "guide_pre_and_post_workout_meal", "guide_supplements_that_work"),
    "calories-for-muscle-gain": ("calories", "protein", "guide_muscle_gain_program", "guide_cutting_without_losing_muscle"),
    "cutting-without-losing-muscle": ("calories", "protein", "guide_calories_for_muscle_gain", "guide_progressive_overload"),
    "caffeine-before-workout": ("guide_supplements_that_work", "guide_warm_up_before_lifting", "guide_creatine", "protein"),
    "pre-and-post-workout-meal": ("protein", "guide_whey_protein", "guide_caffeine_before_workout", "guide_protein_per_day"),
    "supplements-that-work": ("guide_creatine", "guide_caffeine_before_workout", "guide_whey_protein", "protein"),
}

# Альтернативы: id приложений в списке; «us» — всегда первыми.
ALT_APPS = {
    "hevy": ("us", "strong", "fitbod", "jefit", "boostcamp", "sheet"),
    "strong": ("us", "hevy", "fitbod", "jefit", "boostcamp", "sheet"),
    "fitbod": ("us", "hevy", "strong", "jefit", "boostcamp", "sheet"),
    "jefit": ("us", "hevy", "strong", "fitbod", "boostcamp", "sheet"),
    "lyfta": ("us", "hevy", "strong", "boostcamp", "alpha-progression", "sheet"),
    "alpha-progression": ("us", "hevy", "fitbod", "symmetry", "boostcamp", "sheet"),
    "boostcamp": ("us", "hevy", "strong", "jefit", "lyfta", "sheet"),
    "symmetry": ("us", "hevy", "fitbod", "alpha-progression", "lyfta", "sheet"),
}
# Приложение против приложения (без нас в заголовке): факты — те же строки и
# источники, что у страниц /vs/<приложение>.
APP_PAIRS: tuple[tuple[str, str], ...] = (("hevy", "strong"),)
ALT_SOURCES = {
    "boostcamp": ("https://www.boostcamp.app/pro", "https://www.boostcamp.app/features"),
}

ABOUT_LINKS = ("ai", "video", "telegram", "import_hevy", "tools", "guides")
# «О проекте»: что это, кто делает, как делаются страницы, откуда цифры,
# ошибки и правки, приватность, связь (ключи seo.about.s<n>.h / s<n>_html).
# Ни имени, ни биографии, ни фото владельца — нигде на сайте и в JSON-LD:
# автор и издатель — проект как Organization (seo_pages.organization_ld).
ABOUT_SECTIONS = 7


def pages() -> list[Page]:
    out = [Page("muscles")] + [Page("muscle", url) for url, _g, _t in MUSCLES]
    out += [Page("compare"), Page("pricing")] + [Page("pair", pair_slug(a, b)) for a, b in PAIRS]
    # Термины — разделы одной страницы словаря, а не свои страницы (term_href).
    out += [Page("glossary")]
    out += [Page("guides")] + [Page("guide", g) for g in GUIDES]
    out += [Page("apps", pair_slug(a, b)) for a, b in APP_PAIRS]
    return out


# Словарь — одна страница: у каждого термина свой раздел с якорем
# (`/glossary#rpe`), а не своя страница. Страницы терминов были по 200–300
# слов, и Google (GSC, 17.11.2026) не взял в индекс ни одну, хотя текст у
# каждой свой — соседние совпадают меньше чем на пятую часть. Закрыть их
# noindex — выбросить этот текст; собрать в одну страницу — получить одну
# плотную (около пяти тысяч слов) со всеми определениями. Старые адреса —
# 301 на якорь (seo_pages.moved_pages).


def term_href(term: str, lang: str) -> str:
    return f"{sp.url_for(Page('glossary'), lang)}#{term}"


def pair_slug(a: str, b: str) -> str:
    return f"{a}-vs-{b}"


_PAIR_BY_SLUG = {pair_slug(a, b): (a, b) for a, b in PAIRS}


def pair_exercises(slug: str) -> tuple[str, str]:
    return _PAIR_BY_SLUG[slug]


def updated_for(page: Page) -> Optional[str]:
    """Дата правки, если у страницы своя; иначе — общая дата сайта."""
    return None


# ---------- ссылки внутри текстов ----------


def _ph(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", name.lower()).strip("_")


def link_params(lang: str) -> dict[str, str]:
    """Плейсхолдер → адрес на языке страницы. Плюс числа потолков из config."""
    u = lambda page: sp.url_for(page, lang)  # noqa: E731
    out: dict[str, object] = {
        "rm1": u(Page("tool", "1rm")), "warmup": u(Page("tool", "warmup")),
        "rpe": u(Page("tool", "rpe")), "wilks": u(Page("tool", "wilks")), "tonnage": u(Page("tool", "tonnage")),
        "timer": u(Page("tool", "rest-timer")), "goal": u(Page("tool", "goal")),
        "pct": u(Page("tool", "strength-percentile")), "tools": u(Page("tools")),
        "strength": u(Page("strength")), "programs": u(Page("programs")), "exercises": u(Page("exercises")),
        "muscles": u(Page("muscles")), "glossary": u(Page("glossary")), "guides": u(Page("guides")),
        "compare": u(Page("compare")), "template": u(Page("template", "workout-log")),
        "import_hevy": u(Page("import", "hevy")), "import_strong": u(Page("import", "strong")),
        "import_lyfta": u(Page("import", "lyfta")),
        "import_csv": u(Page("import", "csv")), "video": u(Page("video-review")), "ai": u(Page("ai-coach")),
        "telegram": u(Page("telegram")), "app": u(Page("workout-log-app")), "about": u(Page("about")),
        "vs_hevy": u(Page("vs", "hevy")), "vs_strong": u(Page("vs", "strong")),
        "seconds": config.MAX_VIDEO_SECONDS, "videos": config.AI_VIDEO_DAILY_LIMIT,
        "questions": config.AI_QUESTION_DAILY_LIMIT, "days": config.IMPORT_UNDO_DAYS,
        "max_reps": config.E1RM_MAX_REPS,
    }
    for url, _slug in sp.EXERCISES:
        out[f"ex_{_ph(url)}"] = u(Page("exercise", url))
    for p in seed_data.WORKOUT_PROGRAMS:
        out[f"prog_{_ph(p['key'])}"] = u(Page("program", p["key"]))
    for term in GLOSSARY:
        out[f"term_{_ph(term)}"] = term_href(term, lang)
    for g in GUIDES:
        out[f"guide_{_ph(g)}"] = u(Page("guide", g))
    for url, _g, _t in MUSCLES:
        out[f"mus_{_ph(url)}"] = u(Page("muscle", url))
    for a, b in PAIRS:
        out[f"cmp_{_ph(a)}__{_ph(b)}"] = u(Page("pair", pair_slug(a, b)))
    import seo_plans

    out["splits"] = u(Page("splits"))
    for split in seo_plans.SPLIT_PAGES:
        out[f"split_{_ph(split)}"] = u(Page("split", split))
    for w in seo_plans.WORKOUTS:
        out[f"wkt_{_ph(w)}"] = u(Page("workout", w))
    out["t531"] = u(Page("tool", "531"))
    out["vol"] = u(Page("tool", "weekly-volume"))
    out["strength_total"] = u(Page("strength_lift", "total"))
    for app in sp.ALTERNATIVES:
        out[f"alt_{_ph(app)}"] = u(Page("alternatives", app))
    for a, b in APP_PAIRS:
        out[f"apps_{_ph(a)}__{_ph(b)}"] = u(Page("apps", pair_slug(a, b)))
    for url, _slug in sp.EXERCISES:
        out[f"swap_{_ph(url)}"] = u(Page("exercise_alt", url))
    out["protein"] = u(Page("tool", "protein"))
    out["calories"] = u(Page("tool", "calories"))
    # Подписи кнопок из `_article_params` не перетирают адреса: `{ai}`,
    # `{video}`, `{programs}` здесь — ссылки (`href="{ai}"`), а подпись той же
    # кнопки в тексте — `{ai_btn}`, `{video_btn}`, `{programs_btn}`. Раньше
    # подпись затирала адрес, и в статьях стояли ссылки `href="AI coach"`.
    article = sp._article_params(lang)
    for name in ("ai", "video", "programs"):
        out[f"{name}_btn"] = article.pop(name)
    out.update(article)
    return out  # type: ignore[return-value]


def _link_label(lang: str, name: str) -> tuple[str, str]:
    """(адрес, подпись) для плейсхолдера из TERM_LINKS/GUIDE_LINKS."""
    t = sp._t(lang)
    href = str(link_params(lang)[name])
    if name.startswith("term_"):
        term = next(x for x in GLOSSARY if _ph(x) == name[5:])
        return href, t(f"seo.term.{term}.name")
    if name.startswith("guide_"):
        guide = next(x for x in GUIDES if _ph(x) == name[6:])
        return href, t(f"seo.guide.{guide}.h1")
    if name.startswith("split_"):
        import seo_plans

        split = next(x for x in seo_plans.SPLIT_PAGES if _ph(x) == name[6:])
        return href, t(f"seo.split.{split}.h1")
    if name.startswith("wkt_"):
        import seo_plans

        w = next(x for x in seo_plans.WORKOUTS if _ph(x) == name[4:])
        return href, t(f"seo.wkt.{w}.h1")
    if name.startswith("ex_"):
        url = next(u for u, _s in sp.EXERCISES if _ph(u) == name[3:])
        return href, _ex_name(url, lang)
    if name.startswith("prog_"):
        key = next(p["key"] for p in seed_data.WORKOUT_PROGRAMS if _ph(p["key"]) == name[5:])
        return href, sp._strip_emoji(seed_data.localized_program_name(key, lang))
    labels = {
        "rm1": "seo.tool.1rm.short", "warmup": "seo.tool.warmup.short",
        "rpe": "seo.tool.rpe.short", "tonnage": "seo.tool.tonnage.short", "timer": "seo.tool.rest-timer.short",
        "goal": "seo.tool.goal.short", "pct": "seo.tool.strength-percentile.short", "programs": "seo.programs.h1",
        "exercises": "seo.exercises.h1", "muscles": "seo.nav.muscles", "template": "seo.template.workout-log.short",
        "import_hevy": "seo.import.hevy.short", "import_strong": "seo.import.strong.short", "vs_hevy": "seo.vs.hevy.short",
        "import_lyfta": "seo.import.lyfta.short",
        "video": "seo.video-review.h1", "ai": "seo.ai-coach.h1", "telegram": "seo.telegram.h1", "tools": "seo.nav.tools",
        "guides": "seo.nav.guides", "splits": "seo.splits.h1", "t531": "seo.tool.531.short",
        "vol": "seo.tool.weekly-volume.short", "strength": "seo.strength.short", "wilks": "seo.tool.wilks.short",
        "glossary": "seo.glossary.short", "compare": "seo.compare.short", "import_csv": "seo.import.csv.short",
        "protein": "seo.tool.protein.short", "calories": "seo.tool.calories.short",
    }
    return href, sp._strip_emoji(t(labels[name]))


def _related(lang: str, names: tuple[str, ...]) -> str:
    t = sp._t(lang)
    items = "".join(f'<li><a href="{sp._e(href)}">{sp._e(label)}</a></li>'
                    for href, label in (_link_label(lang, n) for n in names))
    return f"<section class='reveal sub'><h2>{sp._e(t('seo.lib.related'))}</h2><ul class=links>{items}</ul></section>"


def _updated_line(lang: str, page: Page) -> str:
    iso = sp.page_updated(page)
    return (f'<p class="muted updated"><time datetime="{iso}">'
            f'{sp._e(sp._t(lang)("seo.updated", date=sp.human_date(iso, lang)))}</time></p>')


# ---------- заголовки ----------


def muscle_name(url: str, lang: str) -> str:
    group, target = _MUSCLE_BY_URL[url]
    if target:
        return seed_data.localized_muscle_target_name(target, lang)
    return seed_data.localized_muscle_group_name(group, lang)


def _second(name: str, lang: str) -> str:
    """Второе имя в «A или B» — со строчной: «Жим лёжа или жим гантелей».
    Аббревиатуры («EZ-гриф») и английский не трогаем."""
    if lang == "ru" and len(name) > 1 and name[0].isupper() and name[1].islower():
        return name[0].lower() + name[1:]
    return name


def _ex_name(url: str, lang: str) -> str:
    return seed_data.localized_exercise_name(sp._identity_for_media_slug(sp._EXERCISE_BY_URL[url]), lang)


def page_h1(page: Page, lang: str) -> str:
    t = sp._t(lang)
    k = page.kind
    if k in ("muscles", "compare", "glossary", "guides", "about", "pricing"):
        return t(f"seo.{k}.h1")
    if k == "muscle":
        return t("seo.muscle.h1", name=muscle_name(page.arg, lang))
    if k == "pair":
        a, b = pair_exercises(page.arg)
        return t("seo.pair.h1", a=_ex_name(a, lang), b=_second(_ex_name(b, lang), lang))
    if k == "guide":
        return t(f"seo.guide.{page.arg}.h1")
    if k == "alternatives":
        return t(f"seo.alt.{page.arg}.h1")
    if k == "template":
        return t(f"seo.template.{page.arg}.h1")
    if k == "apps":
        return t(f"seo.apps.{page.arg}.h1")
    if k == "exercise_alt":
        import seo_swaps

        return seo_swaps.page_h1(page, lang)
    import seo_plans

    return seo_plans.page_h1(page, lang)


# ---------- мышцы ----------


def _sets_of(target: Optional[str]) -> Optional[int]:
    """«3×8–12» → 3, «5×5» → 5; схема без числа подходов — None."""
    match = re.match(r"^\s*(\d+)\s*[×x]", target or "")
    return int(match.group(1)) if match else None


def _share(identity: str, group: str, muscle_group: str, muscle_target: Optional[str]) -> float:
    """Доля подхода упражнения, которая идёт этой мышце, — правилом бота."""
    groups, targets = seed_data.volume_split(identity, None, group)
    if muscle_target:
        return targets.get(muscle_target, 0.0)
    return groups.get(muscle_group, 0.0)


def muscle_exercises(url: str) -> list[tuple[str, str]]:
    """Страницы техники, которые тренируют мышцу: (адрес, слаг) — главное
    движение первым (доля 1, потом половинные вроде становой)."""
    group, target = _MUSCLE_BY_URL[url]
    scored = []
    for i, (ex_url, slug) in enumerate(sp.EXERCISES):
        identity = sp._identity_for_media_slug(slug)
        share = _share(identity, sp._group_of(identity), group, target)
        if share > 0:
            scored.append((-share, i, ex_url, slug))
    return [(u, s) for _sh, _i, u, s in sorted(scored)]


def muscle_catalog(url: str, lang: str) -> list[str]:
    """Остальные упражнения каталога бота на эту мышцу (без своей страницы)."""
    group, target = _MUSCLE_BY_URL[url]
    with_pages = {sp._identity_for_media_slug(s) for _u, s in sp.EXERCISES}
    names = []
    for g, identity in seed_data.EXERCISE_TEMPLATES:
        if seed_data.is_catalog_hidden(identity) or identity in with_pages:
            continue
        if _share(identity, g, group, target) > 0:
            names.append(seed_data.localized_exercise_name(identity, lang))
    return names


def muscle_programs(url: str) -> list[tuple[str, float, int]]:
    """(программа, подходов на мышцу за цикл, дней в цикле) — где больше,
    те выше; программы без подходов на мышцу не попадают."""
    group, target = _MUSCLE_BY_URL[url]
    out = []
    for p in seed_data.WORKOUT_PROGRAMS:
        total = 0.0
        for _day, exercises in p["days"]:
            for identity, scheme in exercises:
                sets = _sets_of(scheme)
                if sets:
                    total += sets * _share(identity, sp._group_of(identity), group, target)
        if total > 0:
            out.append((p["key"], total, len(p["days"])))
    return sorted(out, key=lambda x: -x[1])


def _render_muscles(lang: str, page: Page, request) -> str:
    t = sp._t(lang)
    cards = []
    for url, _g, _tg in MUSCLES:
        n = len(muscle_exercises(url)) + len(muscle_catalog(url, lang))
        cards.append((sp.url_for(Page("muscle", url), lang), muscle_name(url, lang), t("seo.muscles.count", n=n)))
    title, description = t("seo.muscles.title"), t("seo.muscles.description")
    body = (
        f"<span class=eyebrow>{sp._e(t('seo.eyebrow.library'))}</span>"
        f"<h1>{sp._e(t('seo.muscles.h1'))}</h1><p class=lead>{sp._e(t('seo.muscles.lead'))}</p>"
        + sp._cards(cards)
        + f"<section class='prose reveal'><h2>{sp._e(t('seo.muscles.how.h'))}</h2>{t('seo.muscles.how_html', **link_params(lang))}</section>"
        + sp._cta(lang, page.block, sp._e(t("seo.muscles.cta")), request)
    )
    return sp._layout(lang, page, request, title=title, description=description, body=body, wide=True,
                      ld=[sp._webpage_ld(lang, page, request, title, description, "CollectionPage")])


def _render_muscle(lang: str, page: Page, request) -> str:
    import seo_plans

    t = sp._t(lang)
    url = page.arg
    name = muscle_name(url, lang)
    params = link_params(lang)
    exercises = muscle_exercises(url)
    catalog = muscle_catalog(url, lang)
    tips = "".join(f"<li>{sp._e(x)}</li>" for x in t(f"seo.mus.{url}.tips").split("\n") if x.strip())
    grid = "".join(sp._exercise_card(u, s, lang) for u, s in exercises)
    progs = muscle_programs(url)
    prog_rows = "".join(
        f'<tr><th scope=row><a href="{sp.url_for(Page("program", k), lang)}">'
        f"{sp._e(sp._strip_emoji(seed_data.localized_program_name(k, lang)))}</a></th>"
        f"<td class=num>{sp._num(round(total, 1))}</td><td class=num>{days}</td></tr>"
        for k, total, days in progs
    )
    programs_html = ""
    if prog_rows:
        programs_html = (
            f"<section class='reveal sub'><h2>{sp._e(t('seo.muscle.programs.h', name=name))}</h2>"
            f"<div class=table-card><table><thead><tr><th>{sp._e(t('seo.muscle.col.program'))}</th>"
            f"<th class=num>{sp._e(t('seo.muscle.col.sets'))}</th><th class=num>{sp._e(t('seo.muscle.col.days'))}</th>"
            f"</tr></thead><tbody>{prog_rows}</tbody></table></div>"
            f"<p class=muted>{t('seo.muscle.programs.note_html', **params)}</p></section>"
        )
    pairs = [(a, b) for a, b in PAIRS if any(a == u or b == u for u, _s in exercises)]
    pairs_html = ""
    if pairs:
        items = "".join(
            f'<li><a href="{sp.url_for(Page("pair", pair_slug(a, b)), lang)}">'
            f"{sp._e(t('seo.pair.h1', a=_ex_name(a, lang), b=_second(_ex_name(b, lang), lang)))}</a></li>" for a, b in pairs)
        pairs_html = f"<section class='reveal sub'><h2>{sp._e(t('seo.muscle.pairs.h'))}</h2><ul class=links>{items}</ul></section>"
    catalog_html = ""
    if catalog:
        catalog_html = (f"<section class='reveal sub'><h2>{sp._e(t('seo.muscle.catalog.h', n=len(catalog)))}</h2>"
                        f"<ul class=chips>{''.join(f'<li>{sp._e(n)}</li>' for n in catalog)}</ul>"
                        f"<p class=muted>{sp._e(t('seo.muscle.catalog.note'))}</p></section>")
    title = t(f"seo.mus.{url}.title")
    description = t(f"seo.mus.{url}.description")
    body = (
        f"<span class=eyebrow>{sp._e(t('seo.eyebrow.muscle'))}</span>"
        f"<h1>{sp._e(page_h1(page, lang))}</h1><p class=lead>{sp._e(t(f'seo.mus.{url}.lead'))}</p>"
        f"<section class='prose reveal'><h2>{sp._e(t('seo.muscle.about.h', name=name))}</h2>{t(f'seo.mus.{url}.about_html', **params)}</section>"
        + (f"<section class='reveal sub'><h2>{sp._e(t('seo.muscle.exercises.h', name=name))}</h2><div class=grid>{grid}</div></section>"
           if grid else "")
        + catalog_html
        + f"<section class='mistakes reveal'><h2>{sp._e(t('seo.muscle.tips.h'))}</h2><ul>{tips}</ul></section>"
        + programs_html
        + pairs_html
        + seo_plans.equip_links(url, lang)
        + sp._cta(lang, page.block, sp._e(t("seo.muscle.cta", name=name)), request)
        + f'<p style="margin-top:32px"><a href="{sp.url_for(Page("muscles"), lang)}">{sp._e(t("seo.muscle.all"))}</a></p>'
    )
    return sp._layout(lang, page, request, title=title, description=description, body=body, wide=True,
                      ld=[sp._webpage_ld(lang, page, request, title, description,
                                         extra={"about": {"@type": "Thing", "name": name}})])


# ---------- упражнение против упражнения ----------


def _ex_muscles(url: str, lang: str) -> str:
    return sp._t(lang)(f"seo.exf.{url}.muscles")


def _pair_table(lang: str, a: str, b: str) -> str:
    t = sp._t(lang)
    params = link_params(lang)

    def cells(row: str) -> str:
        out = []
        for url in (a, b):
            equip, level = EX_FACTS[url]
            if row == "muscles":
                val = sp._e(_ex_muscles(url, lang))
            elif row == "equipment":
                val = sp._e(t(f"seo.equip.{equip}"))
            elif row == "level":
                val = f"<span class=lvl>{level}/3</span> {sp._e(t(f'seo.level.{level}'))}"
            else:
                val = t(f"seo.pair.{pair_slug(a, b)}.when_{'a' if url == a else 'b'}_html", **params)
            out.append(f"<td>{val}</td>")
        return "".join(out)

    rows = "".join(f"<tr><th scope=row>{sp._e(t(f'seo.pair.row.{r}'))}</th>{cells(r)}</tr>"
                   for r in ("muscles", "equipment", "level", "when"))
    head = "".join(f'<th><a href="{sp.url_for(Page("exercise", u), lang)}">{sp._e(_ex_name(u, lang))}</a></th>' for u in (a, b))
    return f"<div class='table-card vs'><table><thead><tr><th></th>{head}</tr></thead><tbody>{rows}</tbody></table></div>"


def _pair_frames(lang: str, a: str, b: str) -> str:
    t = sp._t(lang)
    figs = []
    for url in (a, b):
        slug = sp._EXERCISE_BY_URL[url]
        name = _ex_name(url, lang)
        figs.append(
            f'<figure><a href="{sp.url_for(Page("exercise", url), lang)}">'
            + sp.exercise_picture(slug, 1, t("seo.exercise.frame_start", name=name),
                                  sizes="(max-width: 600px) 50vw, 400px", widths=(360, 720), width=400, height=300)
            + "</a>"
            f"<figcaption>{sp._e(name)}</figcaption></figure>")
    return f"<div class=frames>{''.join(figs)}</div>"


def _render_pair(lang: str, page: Page, request) -> str:
    t = sp._t(lang)
    a, b = pair_exercises(page.arg)
    na, nb = _ex_name(a, lang), _ex_name(b, lang)
    params = link_params(lang)
    key = f"seo.pair.{page.arg}"
    in_programs = [p for p in seed_data.WORKOUT_PROGRAMS
                   if any(sp._exercise_url_for_identity(i) in (a, b) for _d, exs in p["days"] for i, _s in exs)]
    progs_html = ""
    if in_programs:
        progs_html = (f"<section class='reveal sub'><h2>{sp._e(t('seo.pair.programs.h'))}</h2>"
                      f"{sp.program_cards([p['key'] for p in in_programs], lang)}</section>")
    others = [(x, y) for x, y in PAIRS if (x, y) != (a, b) and {x, y} & {a, b}]
    others_html = ""
    if others:
        items = "".join(f'<li><a href="{sp.url_for(Page("pair", pair_slug(x, y)), lang)}">'
                        f"{sp._e(t('seo.pair.h1', a=_ex_name(x, lang), b=_second(_ex_name(y, lang), lang)))}</a></li>" for x, y in others)
        others_html = f"<section class='reveal sub'><h2>{sp._e(t('seo.pair.more.h'))}</h2><ul class=links>{items}</ul></section>"
    # Вопрос «что выбрать» с ответом-лидом — и на странице, и в разметке:
    # AI-поиск берёт готовую пару «вопрос — ответ», а лид пары и так отвечает
    # по существу.
    faq_items = [(t("seo.pair.faq.q", a=na, b=_second(nb, lang)), sp._e(t(f"{key}.lead")))]
    faq = sp._faq_ld(faq_items)
    title = t("seo.pair.title", a=na, b=_second(nb, lang))
    description = t(f"{key}.description")
    body = (
        f"<span class=eyebrow>{sp._e(t('seo.eyebrow.compare'))}</span>"
        f"<h1>{sp._e(page_h1(page, lang))}</h1><p class=lead>{sp._e(t(f'{key}.lead'))}</p>"
        + _updated_line(lang, page)
        + _pair_frames(lang, a, b)
        + _pair_table(lang, a, b)
        + f"<div class=prose><section class='reveal sub'><h2>{sp._e(t('seo.pair.diff.h'))}</h2>{t(f'{key}.diff_html', **params)}</section>"
        + f"<section class='reveal sub'><h2>{sp._e(t('seo.pair.both.h'))}</h2>{t(f'{key}.both_html', **params)}</section></div>"
        + progs_html
        + sp._faq_html(lang, faq_items)
        + sp._cta(lang, page.block, sp._e(t("seo.pair.cta")), request)
        + others_html
        + f'<p style="margin-top:32px"><a href="{sp.url_for(Page("compare"), lang)}">{sp._e(t("seo.pair.all"))}</a></p>'
    )
    base = sp.base_url(request)
    article = {
        "@context": "https://schema.org", "@type": "Article", "headline": page_h1(page, lang)[:110], "description": description,
        "inLanguage": sp.hreflang(lang), "mainEntityOfPage": base + sp.url_for(page, lang),
        "image": [base + sp._media_url(exercise_media.frame_name(sp._EXERCISE_BY_URL[u], 1)) for u in (a, b)],
        "author": {"@id": base + sp.ORG_ID, "@type": "Organization", "name": t("seo.brand")},
        "publisher": {"@id": base + sp.ORG_ID, "@type": "Organization", "name": t("seo.brand")},
        "about": [{"@type": "Thing", "name": na}, {"@type": "Thing", "name": nb}],
    }
    return sp._layout(lang, page, request, title=title, description=description, body=body, wide=True, ld=[article, faq])


def _render_compare(lang: str, page: Page, request) -> str:
    t = sp._t(lang)
    pair_cards = [(sp.url_for(Page("pair", pair_slug(a, b)), lang), t("seo.pair.h1", a=_ex_name(a, lang), b=_second(_ex_name(b, lang), lang)),
                   t(f"seo.pair.{pair_slug(a, b)}.card")) for a, b in PAIRS]
    apps = [(sp.url_for(Page("pricing"), lang), t("seo.pricing.h1"), t("seo.pricing.card"))]
    apps += [(sp.url_for(Page("vs", c), lang), t(f"seo.vs.{c}.h1"), t(f"seo.vs.{c}.card")) for c in sp.COMPETITORS]
    apps += [(sp.url_for(Page("alternatives", c), lang), t(f"seo.alt.{c}.h1"), t(f"seo.alt.{c}.card")) for c in sp.ALTERNATIVES]
    apps += [(sp.url_for(Page("apps", pair_slug(a, b)), lang), t(f"seo.apps.{pair_slug(a, b)}.h1"),
              t(f"seo.apps.{pair_slug(a, b)}.card")) for a, b in APP_PAIRS]
    plans = [(sp.url_for(Page("split", "full-body-vs-split"), lang), t("seo.split.full-body-vs-split.h1"),
              t("seo.split.full-body-vs-split.card"))]
    title, description = t("seo.compare.title"), t("seo.compare.description")
    body = (
        f"<span class=eyebrow>{sp._e(t('seo.eyebrow.compare'))}</span>"
        f"<h1>{sp._e(t('seo.compare.h1'))}</h1><p class=lead>{sp._e(t('seo.compare.lead'))}</p>"
        f"<h2 class=group-title>{sp._e(t('seo.compare.exercises.h'))}</h2>" + sp._cards(pair_cards)
        + f"<h2 class=group-title>{sp._e(t('seo.compare.plans.h'))}</h2>" + sp._cards(plans)
        + f"<h2 class=group-title>{sp._e(t('seo.compare.apps.h'))}</h2>" + sp._cards(apps)
        + _compare().method_html(lang)
        + sp._cta(lang, page.block, sp._e(t("seo.compare.cta")), request)
    )
    return sp._layout(lang, page, request, title=title, description=description, body=body, wide=True,
                      ld=[sp._webpage_ld(lang, page, request, title, description, "CollectionPage")])


# ---------- словарь ----------


def _term_ld(lang: str, request, term: str) -> dict:
    t = sp._t(lang)
    base = sp.base_url(request)
    return {
        "@type": "DefinedTerm", "name": t(f"seo.term.{term}.name"),
        "description": t(f"seo.term.{term}.short"), "url": base + term_href(term, lang),
        "inDefinedTermSet": base + sp.url_for(Page("glossary"), lang), "inLanguage": sp.hreflang(lang),
    }


def _term_section(lang: str, term: str, params: dict) -> str:
    t = sp._t(lang)
    return (
        f"<section class='term reveal' id={term}><h2>{sp._e(t(f'seo.term.{term}.h1'))}</h2>"
        f"<p class='lead definition'>{sp._e(t(f'seo.term.{term}.short'))}</p>"
        f"{t(f'seo.term.{term}.body_html', **params)}"
        + "<ul class=chips>" + "".join(f'<li><a href="{sp._e(href)}">{sp._e(label)}</a></li>'
                                      for href, label in (_link_label(lang, n) for n in TERM_LINKS[term]))
        + "</ul></section>"
    )


def _render_glossary(lang: str, page: Page, request) -> str:
    t = sp._t(lang)
    params = link_params(lang)
    toc = "".join(f'<li><a href="#{term}">{sp._e(t(f"seo.term.{term}.name"))}</a></li>' for term in GLOSSARY)
    title, description = t("seo.glossary.title"), t("seo.glossary.description")
    base = sp.base_url(request)
    ld = {"@context": "https://schema.org", "@type": "DefinedTermSet", "name": t("seo.glossary.h1"),
          "url": base + sp.url_for(page, lang), "inLanguage": sp.hreflang(lang),
          "hasDefinedTerm": [_term_ld(lang, request, term) for term in GLOSSARY]}
    body = (
        f"<span class=eyebrow>{sp._e(t('seo.eyebrow.library'))}</span>"
        f"<h1>{sp._e(t('seo.glossary.h1'))}</h1><p class=lead>{sp._e(t('seo.glossary.lead'))}</p>"
        f"<nav aria-label=\"{sp._e(t('seo.glossary.toc'))}\"><ul class=chips>{toc}</ul></nav>"
        + "".join(_term_section(lang, term, params) for term in GLOSSARY)
        + sp._cta(lang, page.block, sp._e(t("seo.glossary.cta")), request)
    )
    return sp._layout(lang, page, request, title=title, description=description, body=body,
                      ld=[sp._webpage_ld(lang, page, request, title, description, "CollectionPage"), ld])


# ---------- гайды ----------


def guide_text(slug: str, lang: str) -> str:
    """Весь текст статьи без разметки — для счёта слов (тест) и llms-full."""
    t = sp._t(lang)
    params = link_params(lang)
    parts = [t(f"seo.guide.{slug}.lead")]
    for i in range(1, GUIDE_SECTIONS[slug] + 1):
        parts += [t(f"seo.guide.{slug}.s{i}.h"), t(f"seo.guide.{slug}.s{i}_html", **params)]
    parts.append(t(f"seo.guide.{slug}.takeaways", **params))
    return sp._plain(" ".join(parts))


def _render_guides(lang: str, page: Page, request) -> str:
    t = sp._t(lang)
    def cards(slugs) -> str:
        return sp._cards([(sp.url_for(Page("guide", g), lang), t(f"seo.guide.{g}.h1"), t(f"seo.guide.{g}.card")) for g in slugs])

    title, description = t("seo.guides.title"), t("seo.guides.description")
    body = (
        f"<span class=eyebrow>{sp._e(t('seo.eyebrow.library'))}</span>"
        f"<h1>{sp._e(t('seo.guides.h1'))}</h1><p class=lead>{sp._e(t('seo.guides.lead'))}</p>"
        + f"<h2 class=group-title>{sp._e(t('seo.guides.training.h'))}</h2>"
        + cards(g for g in GUIDES if g not in NUTRITION_GUIDES)
        + sp.seo_features.guides_hub_section(lang)
        + f"<h2 class=group-title>{sp._e(t('seo.guides.nutrition.h'))}</h2>" + cards(NUTRITION_GUIDES)
        + f'<p><a href="{sp.url_for(Page("glossary"), lang)}">{sp._e(t("seo.guides.glossary_link"))} →</a></p>'
        + sp._cta(lang, page.block, sp._e(t("seo.guides.cta")), request)
    )
    return sp._layout(lang, page, request, title=title, description=description, body=body, wide=True,
                      ld=[sp._webpage_ld(lang, page, request, title, description, "CollectionPage")])


def _render_guide(lang: str, page: Page, request) -> str:
    t = sp._t(lang)
    slug = page.arg
    params = link_params(lang)
    sections = "".join(
        f"<section class='reveal sub'><h2>{sp._e(t(f'seo.guide.{slug}.s{i}.h'))}</h2>{t(f'seo.guide.{slug}.s{i}_html', **params)}</section>"
        for i in range(1, GUIDE_SECTIONS[slug] + 1))
    takeaways = "".join(f"<li>{sp._e(x)}</li>" for x in t(f"seo.guide.{slug}.takeaways", **params).split("\n") if x.strip())
    sources = GUIDE_SOURCES[slug]
    sources_html = ""
    if sources:
        items = "".join(f'<li><a href="{sp._e(u)}" rel=nofollow>{sp._e(label)}</a></li>' for label, u in sources)
        sources_html = f"<section><h2>{sp._e(t('seo.guide.sources.h'))}</h2><ol class='muted sources'>{items}</ol></section>"
    title, description = t(f"seo.guide.{slug}.title"), t(f"seo.guide.{slug}.description")
    body = (
        f"<span class=eyebrow>{sp._e(t('seo.eyebrow.guide'))}</span>"
        f"<h1>{sp._e(page_h1(page, lang))}</h1><p class=lead>{sp._e(t(f'seo.guide.{slug}.lead'))}</p>"
        + _updated_line(lang, page)
        + f"<aside class='takeaways reveal'><h2>{sp._e(t('seo.guide.takeaways.h'))}</h2><ul>{takeaways}</ul></aside>"
        + sections
        + sp._cta(lang, page.block, sp._e(t(f"seo.guide.{slug}.cta")), request)
        + _related(lang, GUIDE_LINKS[slug])
        + sources_html
    )
    base = sp.base_url(request)
    article = {
        "@context": "https://schema.org", "@type": "Article", "headline": t(f"seo.guide.{slug}.h1")[:110],
        "description": description, "inLanguage": sp.hreflang(lang), "mainEntityOfPage": base + sp.url_for(page, lang),
        "datePublished": sp.page_updated(page), "wordCount": len(guide_text(slug, lang).split()),
        "author": {"@id": base + sp.ORG_ID, "@type": "Organization", "name": t("seo.brand")},
        "publisher": {"@id": base + sp.ORG_ID, "@type": "Organization", "name": t("seo.brand")},
        "image": base + sp.og_url(page, lang),
    }
    if sources:
        article["citation"] = [{"@type": "CreativeWork", "name": label, "url": u} for label, u in sources]
    return sp._layout(lang, page, request, title=title, description=description, body=body, ld=[article])


# ---------- альтернативы ----------


def _render_alternatives(lang: str, page: Page, request) -> str:
    t = sp._t(lang)
    rival = page.arg
    params = link_params(lang)
    items = []
    for i, app in enumerate(ALT_APPS[rival], start=1):
        cls = " us" if app == "us" else ""
        extra = ""
        if app in sp.COMPETITORS and app != rival:
            extra = f'<p><a href="{sp.url_for(Page("vs", app), lang)}">{sp._e(t("seo.alt.vs_link", name=t(f"seo.vs.{app}.name")))} →</a></p>'
        if app == "sheet":
            extra = f'<p><a href="{params["template"]}">{sp._e(t("seo.alt.sheet_link"))} →</a></p>'
        items.append(
            f'<li class="alt{cls} reveal"><div class=alt-head><span class=alt-n>{i}</span>'
            f"<h2>{sp._e(t(f'seo.alt.app.{app}.name'))}</h2></div>"
            f"<p class=alt-price><b>{sp._e(t('seo.alt.price'))}</b> {t(f'seo.alt.app.{app}.price_html', **params)}</p>"
            f"{t(f'seo.alt.app.{app}.what_html', **params)}"
            f"<p class=alt-fit><b>{sp._e(t('seo.alt.fit'))}</b> {t(f'seo.alt.app.{app}.fit_html', **params)}</p>{extra}</li>")
    sources = []
    for app in ALT_APPS[rival]:
        sources += list(sp._VS_SOURCES.get(app, ())) + list(ALT_SOURCES.get(app, ()))
    sources_html = "".join(f'<li><a href="{sp._e(u)}" rel=nofollow>{sp._e(u)}</a></li>' for u in dict.fromkeys(sources))
    title, description = t(f"seo.alt.{rival}.title"), t(f"seo.alt.{rival}.description")
    body = (
        f"<span class=eyebrow>{sp._e(t('seo.eyebrow.compare'))}</span>"
        f"<h1>{sp._e(page_h1(page, lang))}</h1><p class=lead>{sp._e(t(f'seo.alt.{rival}.lead'))}</p>"
        f"<p class=muted>{sp._e(t('seo.vs.asof'))}</p>"
        f"<section class='reveal sub'><h2>{sp._e(t('seo.alt.why.h', name=t(f'seo.vs.{rival}.name')))}</h2>{t(f'seo.alt.{rival}.why_html', **params)}</section>"
        f"<ol class=alts>{''.join(items)}</ol>"
        f"<section class='reveal sub'><h2>{sp._e(t('seo.vs.move.h'))}</h2>{t(f'seo.alt.{rival}.move_html', **params)}</section>"
        + sp._cta(lang, page.block, sp._e(t("seo.alt.cta")), request)
        + f"<section><h2>{sp._e(t('seo.vs.sources.h'))}</h2><ul class=muted>{sources_html}</ul>"
        f"<p class=muted>{sp._e(t('seo.alt.disclaimer'))}</p></section>"
    )
    ld = sp._webpage_ld(lang, page, request, title, description, extra={
        "mainEntity": {"@type": "ItemList", "itemListElement": [
            {"@type": "ListItem", "position": i, "name": t(f"seo.alt.app.{app}.name")}
            for i, app in enumerate(ALT_APPS[rival], start=1)]},
    })
    return sp._layout(lang, page, request, title=title, description=description, body=body, ld=[ld])


# ---------- приложение против приложения ----------


def _render_apps(lang: str, page: Page, request) -> str:
    """Hevy против Strong: те же сверенные строки, что в /vs/<приложение>,
    обе колонки — чужие; наша — отдельным абзацем ниже, не в таблице."""
    t = sp._t(lang)
    a, b = next((x, y) for x, y in APP_PAIRS if pair_slug(x, y) == page.arg)
    params = link_params(lang)
    names = {app: t(f"seo.vs.{app}.name") for app in (a, b)}
    sources = "".join(f'<li><a href="{sp._e(u)}" rel=nofollow>{sp._e(u)}</a></li>'
                      for u in dict.fromkeys(list(sp._VS_SOURCES[a]) + list(sp._VS_SOURCES[b])))
    key = f"seo.apps.{page.arg}"
    title, description = t(f"{key}.title"), t(f"{key}.description")
    body = (
        f"<span class=eyebrow>{sp._e(t('seo.eyebrow.vs'))}</span>"
        f"<h1>{sp._e(page_h1(page, lang))}</h1><p class=lead>{sp._e(t(f'{key}.lead'))}</p>"
        + _compare().apps_table(lang, a, b)
        + f"<section class='reveal sub'><h2>{sp._e(t('seo.vs.choose.h'))}</h2>{t(f'{key}.choose_html', **params)}</section>"
        f"<section class='reveal sub'><h2>{sp._e(t(f'{key}.move.h'))}</h2>{t(f'{key}.move_html', **params)}</section>"
        f"<section class='reveal sub'><h2>{sp._e(t(f'{key}.us.h'))}</h2>{t(f'{key}.us_html', **params)}</section>"
        + sp._cta(lang, page.block, sp._e(t("seo.vs.cta")), request)
        + f"<section class='reveal sub'><h2>{sp._e(t('seo.lib.related'))}</h2><ul class=links>"
        + "".join(f'<li><a href="{sp.url_for(Page(k, app), lang)}">{sp._e(t(f"seo.{prefix}.{app}.h1"))}</a></li>'
                  for app in (a, b) for k, prefix in (("vs", "vs"), ("alternatives", "alt")))
        + "</ul></section>"
        + f"<section><h2>{sp._e(t('seo.vs.sources.h'))}</h2><ul class=muted>{sources}</ul>"
        f"<p class=muted>{sp._e(t('seo.alt.disclaimer'))}</p></section>"
    )
    ld = sp._webpage_ld(lang, page, request, title, description, extra={
        "about": [{"@type": "SoftwareApplication", "name": names[a]}, {"@type": "SoftwareApplication", "name": names[b]}]})
    return sp._layout(lang, page, request, title=title, description=description, body=body, ld=[ld])


# ---------- шаблон дневника ----------


def _render_template(lang: str, page: Page, request) -> str:
    import seo_template

    t = sp._t(lang)
    key = f"seo.template.{page.arg}"
    params = link_params(lang)
    heads = seo_template.headers(lang)
    col_rows = "".join(
        f"<tr><th scope=row><code>{sp._e(h)}</code></th><td>{sp._e(t(f'seo.template.colhelp.{c}'))}</td></tr>"
        for c, h in zip(seo_template.COLUMNS, heads, strict=True))
    example = seo_template.example_rows(lang)[:5]
    ex_head = "".join(f"<th>{sp._e(h)}</th>" for h in heads)
    ex_rows = "".join("<tr>" + "".join(f"<td>{sp._e(v)}</td>" for v in row) + "</tr>" for row in example)
    labels = {"workout-log.xlsx": "xlsx", "workout-log.csv": "csv", "workout-log-example.csv": "example"}
    downloads = "".join(
        f'<a class="btn{" primary" if i == 0 else ""}" href="{sp.template_file_url(name, lang)}" download>'
        f'{seo_design.icon("import")}{sp._e(t("seo.template.dl." + labels[name]))}</a>'
        for i, name in enumerate(seo_template.FILES))
    upload = (f'<div class="cta reveal upload"><p class=cta-text>{sp._e(t(f"{key}.upload_cta"))}</p>'
              f"{t(f'{key}.upload_html', **params)}"
              f"{sp._cta_buttons(lang, page.block, sp.device_of(request))}</div>")
    faq = sp._faq_items(lang, sp.FAQ["template"])
    title, description = t(f"{key}.title"), t(f"{key}.description")
    body = (
        f"<span class=eyebrow>{sp._e(t('seo.eyebrow.template'))}</span>"
        f"<h1>{sp._e(page_h1(page, lang))}</h1><p class=lead>{sp._e(t(f'{key}.lead'))}</p>"
        f"<div class='btn-row downloads'>{downloads}</div>"
        f"<p class=muted>{sp._e(t(f'{key}.files_note'))}</p>"
        + upload
        + f"<section class='reveal sub'><h2>{sp._e(t(f'{key}.columns.h'))}</h2><div class=table-card><table><tbody>{col_rows}</tbody></table></div>"
        f"<p class=muted>{t(f'{key}.columns_note_html', **params)}</p></section>"
        + f"<section class='reveal sub'><h2>{sp._e(t(f'{key}.example.h'))}</h2><div class='table-card scroll-x nowrap'><table><thead><tr>{ex_head}</tr></thead>"
        f"<tbody>{ex_rows}</tbody></table></div></section>"
        + f"<section class='reveal sub'><h2>{sp._e(t(f'{key}.excel.h'))}</h2>{t(f'{key}.excel_html', **params)}</section>"
        + f"<section class='reveal sub'><h2>{sp._e(t(f'{key}.sheets.h'))}</h2>{t(f'{key}.sheets_html', **params)}</section>"
        + f"<section class='reveal sub'><h2>{sp._e(t(f'{key}.why.h'))}</h2>{t(f'{key}.why_html', **params)}</section>"
        + sp._faq_html(lang, faq)
        + sp._cta(lang, page.block, sp._e(t(f"{key}.cta")), request)
    )
    ld = sp._webpage_ld(lang, page, request, title, description, extra={
        "mainEntity": {"@type": "DigitalDocument", "name": t(f"{key}.h1"), "encodingFormat": [
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", "text/csv"],
            "url": sp.base_url(request) + sp.template_file_url("workout-log.xlsx", lang)},
    })
    return sp._layout(lang, page, request, title=title, description=description, body=body, ld=[ld, sp._faq_ld(faq)])


# ---------- о проекте ----------


def _render_about(lang: str, page: Page, request) -> str:
    t = sp._t(lang)
    import site_crowd

    params = dict(link_params(lang), k=site_crowd.K_MIN_USERS)
    sections = "".join(f"<section class='reveal sub'><h2>{sp._e(t(f'seo.about.s{i}.h'))}</h2>{t(f'seo.about.s{i}_html', **params)}</section>"
                       for i in range(1, ABOUT_SECTIONS + 1))
    title, description = t("seo.about.title"), t("seo.about.description")
    body = (
        f"<span class=eyebrow>{sp._e(t('seo.eyebrow.about'))}</span>"
        f"<h1>{sp._e(t('seo.about.h1'))}</h1><p class=lead>{sp._e(t('seo.about.lead'))}</p>"
        + sections + _related(lang, ABOUT_LINKS)
        + sp._cta(lang, page.block, sp._e(t("seo.about.cta")), request)
    )
    ld = sp._webpage_ld(lang, page, request, title, description, "AboutPage",
                        {"mainEntity": {"@id": sp.base_url(request) + sp.ORG_ID}})
    return sp._layout(lang, page, request, title=title, description=description, body=body,
                      ld=[ld, sp.organization_ld(lang, request)])


def renderers() -> dict:
    """Рендеры этой части и четвёртой (seo_plans, seo_swaps) — одним словарём."""
    import seo_plans
    import seo_swaps

    return {**RENDERERS, **seo_plans.RENDERERS, **seo_swaps.RENDERERS}


RENDERERS = {
    "muscles": _render_muscles, "muscle": _render_muscle,
    "compare": _render_compare, "pair": _render_pair,
    "glossary": _render_glossary,
    "guides": _render_guides, "guide": _render_guide,
    "alternatives": _render_alternatives, "template": _render_template, "about": _render_about,
    "apps": _render_apps,
    "pricing": lambda lang, page, request: _compare().render_pricing(lang, page, request),
}


def _compare():
    import seo_compare

    return seo_compare


def register_routes(server) -> None:
    import seo_calcs

    seo_calcs.register_routes(server)
