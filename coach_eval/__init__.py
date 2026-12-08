"""Офлайн-евал AI-тренера: стандартные вопросы → настоящий `ai_trainer.ask` →
проверки и судья → таблица по вариантам (модель, глубина, промпт).

Зачем. Правка промпта или смена модели тренера судится цифрами на одном и том
же наборе, а не на глаз по двум живым диалогам. Запуск — scripts/coach_eval.py
(там же флаги и как гонять на Fly и в GitHub Actions).

Как устроено:

- `runner.isolated_env` — временная SQLite (config.DB_PATH и прочие пути
  записи уводятся во временный каталог, боевая база не открывается), цена
  каждого вызова — по `config.call_price_usd`, но в cost_events НЕ пишется
  (перехват `db.log_cost_event`): это прогон разработчика.
- `seed` — атлет кейса: язык, пол, единица, профиль, история, перенос, идущая
  тренировка, программы — теми же функциями `db`, что у бота.
- `runner.run_case` — ходы кейса через полный цикл с инструментами (Responses
  API, `ai_trainer.ask` с колбэками как у `/v1`): история между ходами — wire,
  как у бота; опросник (`on_questions`) проходит то же ядро
  `ai_setup_flow.questions_with_core` и те же круги уточнений.
- `checks` — детерминированные проверки; `judge` — одна оценка 1–5 по шести
  осям старшей моделью (сбой — Luna); `report` — JSON и HTML.

Данные: `athletes.json` (именованные атлеты), `cases/*.json` (кейсы),
`variants.json` (именованные варианты).

СХЕМА АТЛЕТА (athletes.json: {"имя": {...}}; у кейса — имя или объект целиком)

    lang            ru|en|es|pt|pt-PT|de|fr|tr (по умолчанию ru)
    gender          male|female|null — null: пол не выбран
    unit            kg|lb — веса в истории пишутся в этой единице
    profile         {goal, experience, equipment (строка или список), limitations, days_per_week}
    bodyweight      [{"days_ago": 30, "kg": 101.5}, ...]
    history         генераторы: [{"weeks": 12, "weekdays": [0,2,4], "end_days_ago": 2,
                     "rotation": [[упражнения дня A], [дня B]]}] — упражнение
                     {"name": <русское имя шаблона каталога>, "start": 80, "end": 100,
                     "step": 2.5, "sets": 3, "reps": 5} (вес линейно от start к end по
                     сессиям этого дня; без start — свой вес, "reps_start"/"reps_end")
    workouts        явные тренировки: [{"days_ago": 3, "exercises": [{"name": ..., "sets": [[100, 5], ...]}]}]
    imported        {"source": "hevy", "history": [...], "workouts": [...]} — перенос
                     (import_batches, импортированные тренировки)
    active_workout  {"started_minutes_ago": 25, "exercises": [{"name": ..., "sets": [[w, r], ...]}]}
    programs        [{"name": ..., "description": ..., "days": [{"name": ..., "exercises":
                     [<имя> | {"name": ..., "target": "3×8–12"}]}]}]

Кейс может взять атлета по имени и поправить его: "athlete_overrides" —
глубокое слияние поверх.

СХЕМА КЕЙСА (cases/*.json — список кейсов)

    id              уникальный, латиницей: ru-today-intermediate
    title           что проверяем, одной строкой
    tags            ["today", "ru", "regression:<коротко>"] — regression:* отчёт
                    сводит отдельной таблицей (случаи из живых логов)
    athlete         имя из athletes.json или объект; athlete_overrides — правки
    client          tg (по умолчанию) | ios — хвост «Клиент: …» как у бота/приложения
    turns           ходы по порядку:
                      "текст" | {"say": "текст"}      — реплика атлета
                      {"preset": "build_program"}       — кнопка «Составь мне программу»
                        (чистый лист — фиксированный опросник без модели, как в боте)
                      {"preset": "build_workout"}       — «Собрать тренировку на сегодня»
                      {"i18n": "ключ"}                  — любой текст каталога на языке атлета
                      {"answers": "first" | {"days": "4 дня", "place": 1, "*": "first", "q7": null}}
                        — ответы на опросник прошлого хода: по slot ядра, по номеру
                        q<i> или «*»; значение — текст, номер варианта, null — пропуск.
                        Опросника не было — ход пропускается. Третий круг уточнений
                        подавляется, и тренер сам получает «собирай на дефолтах»
                        (ход auto_enough), как в боте.
    judge_notes     каким должен быть хороший ответ — уходит судье критерием
    default_tone    false — не проверять язык и голос каждого ответа
    checks          проверки кейса (ниже); turn_checks — [{"turn": -1, ...те же поля}]
                    — только по одному ходу (номер с нуля, отрицательный — с конца)

ПОЛЯ ПРОВЕРОК (`checks`, `turn_checks`)

    must_call / must_not_call / must_call_any   имена инструментов тренера
                     (в checks — по всем ходам, в turn_checks — по ходу)
    questions       {"asked": bool, "max": N, "max_rounds": K} — опросник показан? не больше
                     N вопросов за раз (после ядра опросника)? не больше K опросников за кейс
    program         false — черновика быть не должно; объект — должен быть (последний):
                     days (N или [min, max]), max_/min_exercises_per_day, only_catalog,
                     equipment: dumbbells|bodyweight, forbid_identity: [regex по русскому
                     имени шаблона], require_identity_any: [regex], no_foreign_names: "en"
                     (в черновике нет каталожных имён этого языка, отличных от своих)
    require / require_any / forbid   regex (без учёта регистра) по ПОСЛЕДНЕМУ ответу
    require_seen     regex по тому, что атлет видит последним ходом: ответ и
                     вопросы опросника под ним (подтверждение «Как в прошлый раз: …»)
    forbid_all_turns                 regex по каждому ответу
    max_chars / min_chars            длина последнего ответа
    numbers          [{"value": 100} | {"any": [100, 116.7]} |
                      {"fact": "best_weight:Жим штанги лёжа", "tolerance": 2.5}]
                     — число есть в ответе (факты: best_weight, first_weight,
                     last_weight по упражнению, bodyweight, workouts)
    number_range     [{"pattern": "regex с группами-числами", "min": 6, "max": 15,
                     "ignore": [100], "label": "…", "required": true}] — все числа по
                     шаблону в диапазоне
    no_foreign_catalog_names   "en" — в ответе нет английских каталожных имён,
                     отличных от имён на языке атлета
    judge_min        {"correctness_safety": 4} — порог оценки судьи (только с судьёй)

По умолчанию у каждого ответа: язык (не-ru — ни одной кириллической буквы;
длинный es/pt/tr/de/fr — хотя бы одна буква своего алфавита; ru — ≥60%
кириллицы), голос (TONE_OF_VOICE.md: «вы», «ПРИВЕТ, АТЛЕТ», «боец»,
«пользователь», дисклеймеры модели, please/kindly в en), заголовки ###,
женский род тренера о себе, род атлета без выбранного пола, каталожное имя
жирным в именительном после предлога.
"""
