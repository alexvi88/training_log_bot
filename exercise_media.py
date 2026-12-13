"""Demo photos (start/end position) for a subset of EXERCISE_TEMPLATES.

Sourced from free-exercise-db (github.com/yuhonas/free-exercise-db, MIT
licensed) and keyed by the exact template name from seed_data.EXERCISE_TEMPLATES,
since a forked exercise keeps that name verbatim (db.fork_exercise_from_template).
Templates with no reasonable match in that dataset are simply absent here.
"""

import os

MEDIA_DIR = os.path.join(os.path.dirname(__file__), "media", "exercises")
# Уменьшенные первые кадры (240 px, ~9 КБ против ~65 КБ) для плиток списков —
# scripts/gen_exercise_thumbs.py. Лежат под тем же именем, что полный кадр.
THUMBS_DIR = os.path.join(MEDIA_DIR, "thumbs")

EXERCISE_IMAGE_SLUGS = {
    'Боковая планка': 'side_bridge',
    'Болгарские выпады': 'split_squat_with_dumbbells',
    'Велосипедные скручивания': 'air_bike',
    'Выпады в ходьбе со штангой': 'barbell_walking_lunge',
    'Выпады с гантелями': 'dumbbell_lunges',
    'Выпады со штангой': 'barbell_lunge',
    'Гак-присед': 'hack_squat',
    'Гиперэкстензия': 'hyperextensions_back_extensions',
    'Гудморнинг': 'good_morning',
    'Дровосек в кроссовере': 'standing_cable_wood_chop',
    'Жим Арнольда': 'arnold_dumbbell_press',
    'Жим Палоффа': 'pallof_press',
    'Жим в тренажёре': 'machine_bench_press',
    'Жим в тренажёре Хаммер': 'leverage_chest_press',
    'Жим в тренажёре на плечи': 'machine_shoulder_military_press',
    'Жим гантелей лёжа': 'dumbbell_bench_press',
    'Жим гантелей на наклонной скамье': 'incline_dumbbell_press',
    'Жим гантелей на наклонной скамье вниз головой': 'decline_dumbbell_bench_press',
    'Жим гантелей сидя': 'seated_dumbbell_press',
    'Жим гантелей стоя': 'standing_dumbbell_press',
    'Жим ногами': 'leg_press',
    'Жим носками в тренажёре': 'calf_press_on_the_leg_press_machine',
    'Жим штанги лёжа': 'barbell_bench_press_medium_grip',
    'Жим штанги на наклонной скамье': 'barbell_incline_bench_press_medium_grip',
    'Жим штанги на наклонной скамье вниз головой': 'decline_barbell_bench_press',
    'Жим штанги стоя': 'standing_military_press',
    'Швунг жимовой': 'push_press',
    'Жим штанги узким хватом лёжа': 'close_grip_barbell_bench_press',
    'Зашагивания на платформу': 'dumbbell_step_ups',
    'Колесо для пресса': 'ab_roller',
    'Концентрированный подъём на бицепс': 'concentration_curls',
    'Махи в кроссовере': 'standing_low_pulley_deltoid_raise',
    'Мёртвый жук': 'dead_bug',
    'Наклоны в сторону с гантелью': 'dumbbell_side_bend',
    'Обратная гиперэкстензия': 'reverse_hyperextension',
    'Обратные отжимания от скамьи': 'bench_dips',
    'Обратные разведения в тренажёре': 'reverse_machine_flyes',
    'Обратные скручивания': 'reverse_crunch',
    'Отведение ноги в кроссовере': 'glute_kickback',
    'Отжимания на брусьях': 'dips_chest_version',
    'Отжимания от пола': 'pushups',
    'Отжимания узким хватом': 'push_ups_close_triceps_position',
    'Планка': 'plank',
    'Подтягивания': 'pullups',
    'Подтягивания обратным хватом': 'chin_up',
    'Подъём EZ-штанги на бицепс': 'ez_bar_curl',
    'Подъём гантелей на бицепс': 'dumbbell_bicep_curl',
    'Подъём гантелей на бицепс молотом': 'hammer_curls',
    'Подъём гантелей на бицепс на наклонной скамье': 'incline_dumbbell_curl',
    'Подъём гантелей перед собой': 'front_dumbbell_raise',
    'Подъём коленей в висе': 'knee_hip_raise_on_parallel_bars',
    'Подъём на бицепс в тренажёре': 'machine_bicep_curl',
    'Подъём на бицепс на скамье Скотта': 'preacher_curl',
    'Подъём на носки сидя': 'seated_calf_raise',
    'Подъём на носки стоя': 'standing_calf_raises',
    'Подъём ног в висе': 'hanging_leg_raise',
    'Подъём ног лёжа': 'flat_bench_lying_leg_raise',
    'Подъём штанги на бицепс': 'barbell_curl',
    'Подъём штанги перед собой': 'standing_front_barbell_raise_over_head',
    'Пресс в тренажёре': 'ab_crunch_machine',
    'Присед в Смите': 'smith_machine_squat',
    'Присед с гирей у груди': 'goblet_squat',
    'Присед со штангой': 'barbell_squat',
    'Приседания без веса': 'bodyweight_squat',
    'Пулловер': 'straight_arm_dumbbell_pullover',
    'Пулловер на верхнем блоке': 'straight_arm_pulldown',
    'Разведение гантелей в наклоне': 'reverse_flyes',
    'Разведение гантелей в стороны': 'side_lateral_raise',
    'Разведение гантелей лёжа': 'dumbbell_flyes',
    'Разведение гантелей на наклонной скамье': 'incline_dumbbell_flyes',
    'Разведение ног в тренажёре': 'thigh_abductor',
    'Разгибание гантели за головой': 'standing_dumbbell_triceps_extension',
    'Разгибание гантели из-за головы сидя': 'seated_triceps_press',
    'Разгибание запястий со штангой': 'seated_palms_down_barbell_wrist_curl',
    'Разгибание на трицепс в кроссовере одной рукой': 'cable_one_arm_tricep_extension',
    'Разгибание на трицепс из-за головы на блоке': 'cable_rope_overhead_triceps_extension',
    'Разгибание на трицепс на блоке': 'triceps_pushdown',
    'Разгибание на трицепс на блоке обратным хватом': 'reverse_grip_triceps_pushdown',
    'Разгибание на трицепс на блоке с канатом': 'triceps_pushdown_rope_attachment',
    'Разгибание ног в тренажёре': 'leg_extensions',
    'Разгибание руки с гантелью в наклоне': 'tricep_dumbbell_kickback',
    'Румынская тяга': 'romanian_deadlift',
    'Взятие штанги на грудь': 'power_clean',
    'Русские повороты': 'russian_twist',
    'Сведение ног в тренажёре': 'thigh_adductor',
    'Сведение рук в кроссовере': 'cable_crossover',
    'Сведение рук в тренажёре «бабочка»': 'butterfly',
    'Свинги с гирей одной рукой': 'one_arm_kettlebell_swings',
    'Сгибание запястий со штангой': 'seated_palm_up_barbell_wrist_curl',
    'Сгибание ног в тренажёре': 'lying_leg_curls',
    'Сгибание ног сидя в тренажёре': 'seated_leg_curl',
    'Сгибание ног стоя': 'standing_leg_curl',
    'Сгибание рук в блоке': 'standing_biceps_cable_curl',
    'Сгибание рук на бицепс обратным хватом': 'reverse_barbell_curl',
    'Сгибание рук на бицепс с канатом в кроссовере': 'cable_hammer_curls_rope_attachment',
    'Скручивания': 'crunches',
    'Скручивания в блоке': 'cable_crunch',
    'Скручивания на наклонной скамье': 'decline_crunch',
    'Становая тяга': 'barbell_deadlift',
    'Становая тяга сумо': 'sumo_deadlift',
    'Тяга Т-грифа': 't_bar_row_with_handle',
    'Тяга в тренажёре Хаммер': 'leverage_high_row',
    'Тяга верхнего блока': 'wide_grip_lat_pulldown',
    'Тяга верхнего блока обратным хватом': 'underhand_cable_pulldowns',
    'Тяга верхнего блока узким хватом': 'close_grip_front_lat_pulldown',
    'Тяга гантелей лёжа на наклонной скамье': 'dumbbell_incline_row',
    'Шраги лёжа на наклонной скамье': 'middle_back_shrug',
    'Тяга гантели в наклоне': 'one_arm_dumbbell_row',
    'Тяга двух гантелей в наклоне': 'bent_over_two_dumbbell_row',
    'Тяга к лицу': 'face_pull',
    'Тяга на прямых ногах': 'stiff_legged_barbell_deadlift',
    'Тяга нижнего блока': 'seated_cable_rows',
    'Тяга с плинтов': 'rack_pulls',
    'Тяга штанги в наклоне': 'bent_over_barbell_row',
    'Тяга штанги в наклоне обратным хватом': 'reverse_grip_bent_over_rows',
    'Тяга штанги к подбородку': 'upright_barbell_row',
    'Французский жим': 'ez_bar_skullcrusher',
    'Французский жим с гантелями': 'lying_dumbbell_tricep_extension',
    'Фронтальный присед': 'front_barbell_squat',
    'Присед Зерхера': 'zercher_squats',
    'Хип-траст со штангой': 'barbell_hip_thrust',
    'Шраги с гантелями': 'dumbbell_shrug',
    'Шраги со штангой': 'barbell_shrug',
    'Ягодичный мостик': 'butt_lift_bridge',
    'Ягодичный мостик со штангой': 'barbell_glute_bridge',
    'Жим на блоках сидя': 'cable_chest_press',
    'Жим на блоках на наклонной скамье': 'incline_cable_chest_press',
    'Жим лёжа в Смите': 'smith_machine_bench_press',
    'Жим в Смите на наклонной скамье': 'smith_machine_incline_bench_press',
    'Жим штанги лёжа широким хватом': 'wide_grip_barbell_bench_press',
    'Жим гантелей лёжа нейтральным хватом': 'dumbbell_bench_press_with_neutral_grip',
    'Жим гантелей на наклонной скамье нейтральным хватом': 'hammer_grip_incline_db_bench_press',
    'Жим в тренажёре на наклонной скамье': 'leverage_incline_chest_press',
    'Жим в тренажёре вниз головой': 'leverage_decline_chest_press',
    'Разведение рук на блоках лёжа': 'flat_bench_cable_flyes',
    'Сведение рук в кроссовере снизу вверх': 'low_cable_crossover',
    'Разведение рук на блоках на наклонной скамье': 'incline_cable_flye',
    'Отжимания с ногами на возвышении': 'push_ups_with_feet_elevated',
    'Разгибание на трицепс на блоке с V-рукояткой': 'triceps_pushdown_v_bar_attachment',
    'Жим гантелей узким хватом лёжа': 'close_grip_dumbbell_press',
    'Жим узким хватом лёжа в Смите': 'smith_machine_close_grip_bench_press',
    'Джей-эм жим': 'jm_press',
    'Отжимания на брусьях в тренажёре': 'dip_machine',
    'Отжимания на брусьях на трицепс': 'dips_triceps_version',
    'Французский жим EZ-грифом на наклонной скамье вниз головой': 'decline_ez_bar_triceps_extension',
    'Французский жим на наклонной скамье': 'incline_barbell_triceps_extension',
    'Разгибание штанги из-за головы стоя': 'standing_overhead_barbell_triceps_extension',
    'Французский жим на блоке лёжа': 'cable_lying_triceps_extension',
    'Разгибание на трицепс в тренажёре': 'machine_triceps_extension',
    'Тейт-пресс': 'tate_press',
    'Подъём гантелей молотом поочерёдно': 'alternate_hammer_curl',
    'Подъём гантелей молотом через корпус': 'cross_body_hammer_curl',
    'Сгибание рук на скамье Скотта в блоке': 'cable_preacher_curl',
    'Подъём EZ-штанги на бицепс узким хватом': 'close_grip_ez_bar_curl',
    'Подъём штанги на бицепс широким хватом': 'wide_grip_standing_barbell_curl',
    'Подъём гантелей на бицепс сидя': 'seated_dumbbell_curl',
    'Подъём гантелей на бицепс поочерёдно': 'dumbbell_alternate_bicep_curl',
    'Подъём гантелей молотом на наклонной скамье': 'incline_hammer_curls',
    'Сгибания Зоттмана': 'zottman_curl',
    'Сгибания «паук» с EZ-грифом': 'spider_curl',
    'Сгибание рук в тренажёре Скотта': 'machine_preacher_curls',
    'Сгибание руки в кроссовере стоя': 'standing_one_arm_cable_curl',
    'Подъём гантели на бицепс на скамье Скотта одной рукой': 'one_arm_dumbbell_preacher_curl',
    'Жим штанги сидя': 'seated_barbell_military_press',
    'Жим гантели одной рукой': 'dumbbell_one_arm_shoulder_press',
    'Жим в Смите стоя': 'smith_machine_overhead_shoulder_press',
    'Жим гантелей стоя поочерёдно': 'standing_alternating_dumbbell_press',
    'Жим гантелей стоя нейтральным хватом': 'standing_palms_in_dumbbell_press',
    'Жим на блоке сидя': 'seated_cable_shoulder_press',
    'Разведение гантелей в стороны сидя': 'seated_side_lateral_raise',
    'Разведение гантели в сторону одной рукой': 'one_arm_side_laterals',
    'Обратное разведение в кроссовере': 'cable_rear_delt_fly',
    'Разведение гантелей в наклоне сидя': 'seated_bent_over_rear_delt_raise',
    'Подъём руки перед собой на блоке': 'front_cable_raise',
    'Жим штанги из-за головы стоя': 'standing_barbell_press_behind_neck',
    'Тяга гантелей к подбородку': 'standing_dumbbell_upright_row',
    'Тяга к подбородку на блоке': 'upright_cable_row',
    'Тяга верхнего блока V-рукояткой': 'v_bar_pulldown',
    'Тяга верхнего блока одной рукой': 'one_arm_lat_pulldown',
    'Тяга в Смите в наклоне': 'smith_machine_bent_over_row',
    'Тяга Т-грифа лёжа на груди': 'lying_t_bar_row',
    'Тяга нижнего блока одной рукой': 'seated_one_arm_cable_pulley_rows',
    'Тяга в рычажном тренажёре': 'leverage_iso_row',
    'Тяга блока на коленях': 'kneeling_high_pulley_row',
    'Тяга гантелей в наклоне нейтральным хватом': 'bent_over_two_dumbbell_row_with_palms_in',
    'Тяга штанги лёжа на наклонной скамье': 'incline_bench_pull',
    'Подтягивания параллельным хватом': 'v_bar_pullup',
    'Тяга штанги лёжа на скамье': 'straight_bar_bench_mid_rows',
    'Становая тяга с дефицитом': 'deficit_deadlift',
    'Присед в полную амплитуду со штангой': 'barbell_full_squat',
    'Присед на ящик со штангой': 'box_squat',
    'Присед с гантелями': 'dumbbell_squat',
    'Присед с широкой постановкой ног': 'wide_stance_barbell_squat',
    'Присед с узкой постановкой ног': 'narrow_stance_squats',
    'Гак-присед со штангой за спиной': 'barbell_hack_squat',
    'Жим ногами узкой постановкой': 'narrow_stance_leg_press',
    'Обратные выпады с гантелями': 'dumbbell_rear_lunge',
    'Зашагивания на платформу со штангой': 'barbell_step_ups',
    'Сплит-присед в Смите': 'smith_single_leg_split_squat',
    'Плие-присед с гантелью': 'plie_dumbbell_squat',
    'Присед с гантелями на скамью': 'dumbbell_squat_to_a_bench',
    'Тяга на прямых ногах с гантелями': 'stiff_legged_dumbbell_deadlift',
    'Тяга на прямых ногах в Смите': 'smith_machine_stiff_legged_deadlift',
    'Подъём корпуса в глют-хам тренажёре': 'glute_ham_raise',
    'Ягодичный мостик на одной ноге': 'single_leg_glute_bridge',
    'Тяга каната между ног на блоке': 'pull_through',
    'Подъём на носки со штангой стоя': 'standing_barbell_calf_raise',
    'Подъём на носки с гантелями стоя': 'standing_dumbbell_calf_raise',
    'Подъём на носки в Смите': 'smith_machine_calf_raise',
    'Подъём на носки сидя со штангой': 'barbell_seated_calf_raise',
    'Разгибание одной ноги в тренажёре': 'single_leg_leg_extension',
    'Подъём корпуса из положения лёжа': 'sit_up',
    'Скручивания сидя на блоке': 'cable_seated_crunch',
    'Перекрёстные скручивания': 'cross_body_crunch',
    'Скручивания на косые мышцы на полу': 'oblique_crunches_on_the_floor',
    'Скручивания на косые на наклонной скамье': 'decline_oblique_crunch',
    'Подтягивание коленей к груди лёжа': 'flat_bench_leg_pull_in',
    'Наклоны в сторону со штангой': 'barbell_side_bend',
    'Наклоны в сторону на блоке одной рукой': 'one_arm_high_pulley_cable_side_bends',
    'Шраги на блоке': 'cable_shrugs',
    'Шраги со штангой за спиной': 'barbell_shrug_behind_the_back',
    'Шраги в рычажном тренажёре': 'leverage_shrug',
    'Сгибание запястий с гантелью сидя': 'seated_dumbbell_palms_up_wrist_curl',
    'Разгибание запястий с гантелью сидя': 'seated_dumbbell_palms_down_wrist_curl',
    'Сгибание запястий на блоке': 'cable_wrist_curl',
    'Жим штанги лёжа на полу': 'floor_press',
    'Жим в Смите вниз головой': 'decline_smith_press',
    'Жим гантели лёжа одной рукой': 'one_arm_dumbbell_bench_press',
    'Разведение гантелей лёжа вниз головой': 'decline_dumbbell_flyes',
    'Разведение гантели лёжа одной рукой': 'one_arm_flat_bench_dumbbell_flye',
    'Сведение рук в кроссовере одной рукой': 'single_arm_cable_crossover',
    'Жим на блоке стоя': 'standing_cable_chest_press',
    'Жим штанги вниз головой широким хватом': 'wide_grip_decline_barbell_bench_press',
    'Отжимания от возвышения': 'incline_push_up',
    'Отжимания широким хватом': 'push_up_wide',
    'Отжимания на петлях': 'suspended_push_up',
    'Жим блина Свенда': 'svend_press',
    'Жим штанги лёжа с упоров': 'pin_presses',
    'Круги гантелями лёжа': 'around_the_worlds',
    'Разгибание на блоке на наклонной скамье': 'cable_incline_triceps_extension',
    'Французский жим гантелей вниз головой': 'decline_dumbbell_triceps_extension',
    'Разгибание гантели из-за головы одной рукой': 'dumbbell_one_arm_triceps_extension',
    'Разгибание на блоке стоя на коленях': 'kneeling_cable_triceps_extension',
    'Разгибание на нижнем блоке': 'low_cable_triceps_extension',
    'Разгибание одной рукой на нижнем блоке': 'standing_low_pulley_one_arm_triceps_extension',
    'Разгибание гантелей в наклоне сидя': 'seated_bent_over_two_arm_dumbbell_triceps_extension',
    'Жим EZ-грифа узким хватом лёжа': 'close_grip_ez_bar_press',
    'Французский жим с весом тела': 'body_tricep_press',
    'Жим штанги обратным хватом лёжа': 'reverse_triceps_bench_press',
    'Отжимания узким хватом на гантели': 'close_grip_push_up_off_of_a_dumbbell',
    'Подъём гантелей на наклонной скамье поочерёдно': 'alternate_incline_dumbbell_curl',
    'Концентрированный подъём стоя': 'standing_concentration_curl',
    'Сгибание рук на блоке лёжа': 'lying_cable_curl',
    'Сгибание рук на блоках над головой': 'overhead_cable_curl',
    'Сгибание рук обратным хватом на блоке': 'reverse_cable_curl',
    'Подъём EZ-штанги обратным хватом на скамье Скотта': 'reverse_barbell_preacher_curls',
    'Подъём гантелей обратным хватом': 'standing_dumbbell_reverse_curl',
    'Молот на скамье Скотта': 'preacher_hammer_dumbbell_curl',
    'Подъём гантелей на скамье Скотта двумя руками': 'two_arm_dumbbell_preacher_curl',
    'Подъём штанги на бицепс узким хватом': 'close_grip_standing_barbell_curl',
    'Подъём штанги вдоль корпуса': 'drag_curl',
    'Подъём гантелей лёжа на наклонной скамье грудью': 'dumbbell_prone_incline_curl',
    'Жим на блоке стоя на плечи': 'cable_shoulder_press',
    'Разведение на блоке сидя': 'cable_seated_lateral_raise',
    'Разведение в наклоне на нижнем блоке': 'bent_over_low_pulley_side_lateral',
    'Разведение гантелей лёжа на заднюю дельту': 'lying_rear_delt_raise',
    'Разведение гантелей в наклоне с упором головы на скамью': 'bent_over_dumbbell_rear_delt_raise_with_head_on_bench',
    'Разведение гантели лёжа на боку': 'lying_one_arm_lateral_raise',
    'Подъём блина перед собой': 'front_plate_raise',
    'Тяга штанги в наклоне на заднюю дельту': 'barbell_rear_delt_row',
    'Тяга каната на заднюю дельту': 'cable_rope_rear_delt_rows',
    'Наружная ротация плеча с гантелью': 'external_rotation',
    'Наружная ротация плеча на блоке': 'external_rotation_with_cable',
    'Кубинский жим': 'cuban_press',
    'Подъём гантелей в плоскости лопатки': 'dumbbell_scaption',
    'Тяга нижнего блока с возвышения': 'elevated_cable_rows',
    'Тяга верхнего блока одной рукой на коленях': 'kneeling_single_arm_high_pulley_row',
    'Тяга блока «шотган» одной рукой': 'shotgun_row',
    'Тяга верхнего блока в полной амплитуде': 'full_range_of_motion_lat_pulldown',
    'Тяга верхнего блока за голову': 'wide_grip_pulldown_behind_the_neck',
    'Австралийские подтягивания': 'inverted_row',
    'Тяга на петлях': 'suspended_row',
    'Подтягивания с весом': 'weighted_pull_ups',
    'Отжимания на брусьях с весом': 'weighted_dips',
    'Подтягивания с резинкой': 'band_assisted_pull_up',
    'Лопаточные подтягивания': 'scapular_pull_up',
    'Пулловер со штангой': 'bent_arm_barbell_pullover',
    'Становая тяга с трэп-грифом': 'trap_bar_deadlift',
    'Гак-присед в тренажёре узкой постановкой': 'narrow_stance_hack_squats',
    'Становая тяга на блоке': 'cable_deadlifts',
    'Обратные выпады со штангой с платформы': 'elevated_back_lunge',
    'Выпады в ходьбе без веса': 'bodyweight_walking_lunge',
    'Зашагивание с подъёмом колена': 'step_up_with_knee_raise',
    'Подъём на носки сидя с гантелью одной ногой': 'dumbbell_seated_one_leg_calf_raise',
    'Подъём на носки «ослик»': 'donkey_calf_raises',
    'Глют-хам рейз на скамье без тренажёра': 'natural_glute_ham_raise',
    'Румынская тяга на одной ноге с гирей': 'kettlebell_one_legged_deadlift',
    'Приведение ноги на блоке': 'cable_hip_adduction',
    'Присед лёжа в тренажёре': 'lying_machine_squat',
    'Роллаут со штангой': 'barbell_ab_rollout',
    'Обратные скручивания на наклонной скамье': 'decline_reverse_crunch',
    'Подъём таза лёжа с согнутыми коленями': 'bent_knee_hip_raise',
    'Скручивания с руками над головой': 'crunch_hands_overhead',
    'Обратные скручивания на блоке': 'cable_reverse_crunch',
    'Скручивания с канатом на блоке': 'rope_crunch',
    'Скручивания с канатом стоя': 'standing_rope_crunch',
    'Складной нож лёжа': 'jackknife_sit_up',
    'Русские повороты на блоке': 'cable_russian_twists',
    'Скручивания на косые': 'oblique_crunches',
    'Повороты со штангой сидя': 'seated_barbell_twist',
    'Касания пяток лёжа': 'alternate_heel_touchers',
    'Подъём каната по диагонали на блоке': 'standing_cable_lift',
    'Повороты с блином': 'plate_twist',
    'Шраги в Смите за спиной': 'smith_machine_behind_the_back_shrug',
    'Шраги в тренажёре для икр': 'calf_machine_shoulder_shrug',
    'Сгибание пальцев со штангой': 'finger_curls',
    'Сгибание запястий с гантелью над скамьёй': 'palms_up_dumbbell_wrist_curl_over_a_bench',
    'Разгибание запястий с гантелью над скамьёй': 'palms_down_dumbbell_wrist_curl_over_a_bench',
    'Сгибание запястий со штангой за спиной': 'standing_palms_up_barbell_behind_the_back_wrist_curl',
    'Ролл для запястий': 'wrist_roller',
    'Удержание блинов щипком': 'plate_pinch',
    'Пронация с гантелью лёжа': 'dumbbell_lying_pronation',
    'Супинация с гантелью лёжа': 'dumbbell_lying_supination',
    'Шея с блином лёжа лицом вниз': 'lying_face_down_plate_neck_resistance',
    'Шея с блином лёжа лицом вверх': 'lying_face_up_plate_neck_resistance',
    'Жим гантелей лёжа на полу': 'dumbbell_floor_press',
    'Гиперэкстензия на полу': 'hyperextensions_with_no_hyperextension_bench',
    # Кардио: в free-exercise-db пар «старт — конец» нет, поэтому сток не
    # перерисовывали — кадр с тренером нарисован с нуля и лежит под базовым
    # именем; показывается один (SINGLE_FRAME), `_2` — тот же кадр для тех,
    # кто ждёт пару, и для «Фото» (фото этих упражнений нет).
    'Бег на дорожке': 'treadmill_running',
    'Бег на улице': 'outdoor_running',
    'Велотренажёр': 'stationary_bike',
    'Эллипс': 'elliptical_trainer',
    'Гребной тренажёр': 'rowing_machine',
    'Скакалка': 'jump_rope',
    'Ходьба в гору на дорожке': 'incline_treadmill_walk',
    'Подтягивания в гравитроне': 'assisted_pull_up',
    'Отжимания на брусьях в гравитроне': 'assisted_dip',
    'Отведение ноги назад в тренажёре': 'glute_kickback_machine',
    'Махи в стороны в тренажёре': 'lateral_raise_machine',
    'Горизонтальный жим ногами': 'horizontal_leg_press',
    'Разгибание спины в тренажёре': 'back_extension_machine',
    'Жим ногами одной ногой': 'single_leg_press',
    'Выпады в ходьбе с гантелями': 'dumbbell_walking_lunge',
    'Боковые выпады с гантелями': 'lateral_lunge',
    'Y-подъём на наклонной скамье': 'incline_y_raise',
    'Тяга Пендли': 'pendlay_row',
    'Сисси-присед': 'sissy_squat',
    'Нордические сгибания': 'nordic_curl',
    'Становая тяга с гантелями': 'dumbbell_deadlift',
    'Берпи': 'burpee',
    'Мёртвый вис': 'dead_hang',
    'Стульчик у стены': 'wall_sit',
    'Ноги к перекладине': 'toes_to_bar',
    'Уголок': 'l_sit',
    'Пистолетик': 'pistol_squat',
    'Шаги в сторону с резинкой': 'lateral_band_walk',
    'Скалолаз': 'mountain_climber',
    'Ходьба фермера': 'farmers_walk',
    'Свинги с гирей двумя руками': 'kettlebell_swing',
    'Трастер со штангой': 'thruster',
    'Степпер': 'stair_machine',
    'Лыжный тренажёр': 'ski_erg',
    'Канаты': 'battle_ropes',
}


# Ревизия пары кадров. Файлы каталога раздаются с `immutable` на год
# (api_v1_media._CACHE_CONTROL), и приложение кладёт их в дисковый кэш по
# адресу: перерисованный кадр под старым именем телефон, уже открывавший
# карточку, не увидел бы никогда. Поэтому новая версия кадров — новое имя
# файла, `<слаг>_r<ревизия>_<n>.jpg`. Стоковый кадр free-exercise-db при этом
# остаётся под исходным `<слаг>_<n>.jpg` (и его миниатюра): в приложении есть
# выбор «Картинки упражнений: Рисунок / Фото», и «Фото» подменяет в пути
# `_r<ревизия>_` на исходное имя — сервер всегда отдаёт рисунок. Ревизия 2 — кадры
# с нашим тренером вместо стока free-exercise-db (скилл exercise-art в
# iOS-репо); 3 — второй кадр перерисован правкой первого, чтобы зал, свет
# и обувь в паре совпадали; 4 — шраги, у которых второй кадр не отличался
# от первого (подъём плеч дорисован явно). Имя кадра собирает только frame_name — не подклеивай
# `f"{slug}_1.jpg"` руками.
FRAME_REVISION: dict[str, int] = {
    "barbell_bench_press_medium_grip": 6,
    "pullups": 3,
    "barbell_squat": 3,
    "seated_dumbbell_press": 4,
    "dumbbell_bicep_curl": 3,
    "triceps_pushdown_rope_attachment": 3,
    "crunches": 3,
    "dumbbell_shrug": 4,
    "dumbbell_bench_press": 3,
    "wide_grip_lat_pulldown": 3,
    "leg_press": 5,
    "side_lateral_raise": 4,
    "barbell_curl": 3,
    "triceps_pushdown": 3,
    "plank": 4,
    "barbell_shrug": 4,
    "barbell_incline_bench_press_medium_grip": 4,
    "barbell_deadlift": 3,
    "romanian_deadlift": 5,
    "standing_military_press": 4,
    "hammer_curls": 2,
    "ez_bar_skullcrusher": 2,
    "hanging_leg_raise": 4,
    "leverage_shrug": 4,
    "incline_dumbbell_press": 2,
    "bent_over_barbell_row": 3,
    "dumbbell_lunges": 2,
    "face_pull": 3,
    "ez_bar_curl": 2,
    "close_grip_barbell_bench_press": 5,
    "knee_hip_raise_on_parallel_bars": 2,
    "seated_palm_up_barbell_wrist_curl": 3,
    "dips_chest_version": 2,
    # Кадры брусьев без пояса — пока не нарисованы свои, та же пара.
    "weighted_dips": 2,
    "one_arm_dumbbell_row": 3,
    "split_squat_with_dumbbells": 4,
    "reverse_flyes": 2,
    "preacher_curl": 2,
    "cable_rope_overhead_triceps_extension": 3,
    "cable_crunch": 3,
    "seated_palms_down_barbell_wrist_curl": 2,
    "cable_crossover": 3,
    "seated_cable_rows": 2,
    "leg_extensions": 2,
    "standing_low_pulley_deltoid_raise": 3,
    "standing_biceps_cable_curl": 2,
    "dips_triceps_version": 3,
    "ab_roller": 3,
    "cable_shrugs": 2,
    "butterfly": 3,
    "t_bar_row_with_handle": 3,
    "lying_leg_curls": 2,
    "machine_shoulder_military_press": 2,
    "incline_dumbbell_curl": 2,
    "standing_dumbbell_triceps_extension": 3,
    "reverse_crunch": 2,
    "barbell_shrug_behind_the_back": 3,
    "pushups": 3,
    "hyperextensions_back_extensions": 2,
    "barbell_hip_thrust": 2,
    "reverse_machine_flyes": 2,
    "concentration_curls": 3,
    "lying_dumbbell_tricep_extension": 3,
    "air_bike": 2,
    "seated_dumbbell_palms_up_wrist_curl": 4,
    "dumbbell_flyes": 2,
    "close_grip_front_lat_pulldown": 3,
    "hack_squat": 4,
    "arnold_dumbbell_press": 2,
    "cable_hammer_curls_rope_attachment": 2,
    "triceps_pushdown_v_bar_attachment": 2,
    "russian_twist": 3,
    "seated_dumbbell_palms_down_wrist_curl": 2,
    "machine_bench_press": 4,
    "chin_up": 3,
    "standing_calf_raises": 2,
    "front_dumbbell_raise": 4,
    "machine_bicep_curl": 2,
    "bench_dips": 2,
    "side_bridge": 2,
    "cable_wrist_curl": 3,
    "smith_machine_bench_press": 3,
    "leverage_high_row": 2,
    "front_barbell_squat": 3,
    "upright_barbell_row": 4,
    "reverse_barbell_curl": 2,
    "tricep_dumbbell_kickback": 3,
    "flat_bench_lying_leg_raise": 2,
    "smith_machine_behind_the_back_shrug": 2,
    "leverage_chest_press": 3,
    "straight_arm_pulldown": 2,
    "smith_machine_squat": 3,
    "standing_dumbbell_press": 2,
    "alternate_hammer_curl": 2,
    "reverse_grip_triceps_pushdown": 3,
    "ab_crunch_machine": 2,
    "decline_barbell_bench_press": 4,
    "sumo_deadlift": 4,
    "seated_leg_curl": 3,
    "standing_front_barbell_raise_over_head": 3,
    "calf_machine_shoulder_shrug": 2,
    "cross_body_hammer_curl": 2,
    "cable_one_arm_tricep_extension": 3,
    "decline_crunch": 2,
    "finger_curls": 3,
    "decline_dumbbell_bench_press": 3,
    "underhand_cable_pulldowns": 2,
    "barbell_glute_bridge": 2,
    "seated_barbell_military_press": 2,
    "cable_preacher_curl": 2,
    "push_ups_close_triceps_position": 2,
    "pallof_press": 3,
    "palms_up_dumbbell_wrist_curl_over_a_bench": 2,
    "incline_dumbbell_flyes": 2,
    "reverse_grip_bent_over_rows": 2,
    "seated_calf_raise": 2,
    "dumbbell_one_arm_shoulder_press": 2,
    "close_grip_ez_bar_curl": 3,
    "close_grip_dumbbell_press": 2,
    "standing_cable_wood_chop": 3,
    "palms_down_dumbbell_wrist_curl_over_a_bench": 2,
    "cable_chest_press": 2,
    "dumbbell_incline_row": 2,
    "barbell_lunge": 3,
    "smith_machine_overhead_shoulder_press": 3,
    "wide_grip_standing_barbell_curl": 2,
    "smith_machine_close_grip_bench_press": 3,
    "dumbbell_side_bend": 3,
    "standing_palms_up_barbell_behind_the_back_wrist_curl": 2,
    "incline_cable_chest_press": 3,
    "straight_arm_dumbbell_pullover": 2,
    "thigh_abductor": 2,
    "standing_alternating_dumbbell_press": 2,
    "seated_dumbbell_curl": 2,
    "dumbbell_alternate_bicep_curl": 2,
    "seated_triceps_press": 2,
    "zercher_squats": 2,
    "power_clean": 2,
    "push_press": 2,
    "middle_back_shrug": 2,
    "jm_press": 3,
    "dead_bug": 3,
    "wrist_roller": 2,
    "smith_machine_incline_bench_press": 3,
    "rack_pulls": 2,
    "thigh_adductor": 2,
    "standing_palms_in_dumbbell_press": 3,
    "incline_hammer_curls": 2,
    "dip_machine": 2,
    "sit_up": 2,
    "plate_pinch": 2,
    "wide_grip_barbell_bench_press": 4,
    "bent_over_two_dumbbell_row": 2,
    "dumbbell_step_ups": 3,
    "seated_cable_shoulder_press": 2,
    "zottman_curl": 2,
    "decline_ez_bar_triceps_extension": 3,
    "cable_seated_crunch": 2,
    "dumbbell_lying_pronation": 2,
    "dumbbell_bench_press_with_neutral_grip": 2,
    "v_bar_pulldown": 3,
    "stiff_legged_barbell_deadlift": 3,
    "seated_side_lateral_raise": 2,
    "spider_curl": 2,
    "incline_barbell_triceps_extension": 3,
    "cross_body_crunch": 2,
    "dumbbell_lying_supination": 2,
    "hammer_grip_incline_db_bench_press": 3,
    "one_arm_lat_pulldown": 2,
    "butt_lift_bridge": 2,
    "one_arm_side_laterals": 2,
    "machine_preacher_curls": 2,
    "standing_overhead_barbell_triceps_extension": 4,
    "oblique_crunches_on_the_floor": 2,
    "lying_face_down_plate_neck_resistance": 2,
    "leverage_incline_chest_press": 3,
    "smith_machine_bent_over_row": 2,
    "glute_kickback": 2,
    "cable_rear_delt_fly": 2,
    "standing_one_arm_cable_curl": 2,
    "cable_lying_triceps_extension": 3,
    "decline_oblique_crunch": 2,
    "lying_face_up_plate_neck_resistance": 2,
    "leverage_decline_chest_press": 2,
    "lying_t_bar_row": 2,
    "good_morning": 2,
    "seated_bent_over_rear_delt_raise": 2,
    "one_arm_dumbbell_preacher_curl": 2,
    "machine_triceps_extension": 2,
    "flat_bench_leg_pull_in": 3,
    "flat_bench_cable_flyes": 3,
    "seated_one_arm_cable_pulley_rows": 2,
    "goblet_squat": 2,
    "front_cable_raise": 2,
    "alternate_incline_dumbbell_curl": 2,
    "tate_press": 3,
    "barbell_side_bend": 3,
    "low_cable_crossover": 2,
    "leverage_iso_row": 2,
    "bodyweight_squat": 2,
    "standing_barbell_press_behind_neck": 3,
    "standing_concentration_curl": 3,
    "cable_incline_triceps_extension": 2,
    "one_arm_high_pulley_cable_side_bends": 3,
    "incline_cable_flye": 3,
    "kneeling_high_pulley_row": 3,
    "barbell_walking_lunge": 2,
    "standing_dumbbell_upright_row": 3,
    "lying_cable_curl": 2,
    "decline_dumbbell_triceps_extension": 2,
    "barbell_ab_rollout": 3,
    "push_ups_with_feet_elevated": 2,
    "bent_over_two_dumbbell_row_with_palms_in": 2,
    "standing_leg_curl": 2,
    "upright_cable_row": 3,
    "overhead_cable_curl": 2,
    "dumbbell_one_arm_triceps_extension": 3,
    "decline_reverse_crunch": 2,
    "floor_press": 3,
    "incline_bench_pull": 2,
    "reverse_hyperextension": 2,
    "cable_shoulder_press": 2,
    "reverse_cable_curl": 3,
    "kneeling_cable_triceps_extension": 2,
    "bent_knee_hip_raise": 2,
    "decline_smith_press": 3,
    "v_bar_pullup": 3,
    "calf_press_on_the_leg_press_machine": 2,
    "cable_seated_lateral_raise": 2,
    "reverse_barbell_preacher_curls": 2,
    "low_cable_triceps_extension": 2,
    "crunch_hands_overhead": 2,
    "one_arm_dumbbell_bench_press": 2,
    "straight_bar_bench_mid_rows": 3,
    "one_arm_kettlebell_swings": 3,
    "bent_over_low_pulley_side_lateral": 2,
    "standing_dumbbell_reverse_curl": 2,
    "standing_low_pulley_one_arm_triceps_extension": 2,
    "cable_reverse_crunch": 3,
    "decline_dumbbell_flyes": 2,
    "deficit_deadlift": 2,
    "barbell_full_squat": 2,
    "lying_rear_delt_raise": 3,
    "preacher_hammer_dumbbell_curl": 2,
    "seated_bent_over_two_arm_dumbbell_triceps_extension": 2,
    "rope_crunch": 2,
    "one_arm_flat_bench_dumbbell_flye": 2,
    "elevated_cable_rows": 2,
    "box_squat": 2,
    "bent_over_dumbbell_rear_delt_raise_with_head_on_bench": 2,
    "two_arm_dumbbell_preacher_curl": 2,
    "close_grip_ez_bar_press": 3,
    "standing_rope_crunch": 4,
    "single_arm_cable_crossover": 3,
    "kneeling_single_arm_high_pulley_row": 3,
    "dumbbell_squat": 2,
    "lying_one_arm_lateral_raise": 2,
    "close_grip_standing_barbell_curl": 2,
    "body_tricep_press": 3,
    "jackknife_sit_up": 2,
    "standing_cable_chest_press": 3,
    "shotgun_row": 2,
    "wide_stance_barbell_squat": 2,
    "front_plate_raise": 2,
    "drag_curl": 2,
    "reverse_triceps_bench_press": 2,
    "cable_russian_twists": 3,
    "wide_grip_decline_barbell_bench_press": 2,
    "full_range_of_motion_lat_pulldown": 3,
    "narrow_stance_squats": 2,
    "barbell_rear_delt_row": 3,
    "dumbbell_prone_incline_curl": 2,
    "close_grip_push_up_off_of_a_dumbbell": 2,
    "oblique_crunches": 2,
    "incline_push_up": 3,
    "wide_grip_pulldown_behind_the_neck": 2,
    "barbell_hack_squat": 3,
    "cable_rope_rear_delt_rows": 2,
    "seated_barbell_twist": 2,
    "push_up_wide": 4,
    "inverted_row": 2,
    "narrow_stance_leg_press": 3,
    "alternate_heel_touchers": 2,
    "suspended_push_up": 3,
    "suspended_row": 3,
    "dumbbell_rear_lunge": 2,
    "standing_cable_lift": 3,
    "svend_press": 3,
    "weighted_pull_ups": 4,
    "barbell_step_ups": 2,
    "cuban_press": 2,
    "plate_twist": 2,
    "pin_presses": 2,
    "band_assisted_pull_up": 4,
    "smith_single_leg_split_squat": 2,
    "dumbbell_scaption": 2,
    "around_the_worlds": 2,
    "scapular_pull_up": 2,
    "plie_dumbbell_squat": 2,
    "dumbbell_floor_press": 3,
    "bent_arm_barbell_pullover": 3,
    "dumbbell_squat_to_a_bench": 2,
    "trap_bar_deadlift": 3,
    "stiff_legged_dumbbell_deadlift": 2,
    "hyperextensions_with_no_hyperextension_bench": 3,
    "smith_machine_stiff_legged_deadlift": 3,
    "glute_ham_raise": 2,
    "single_leg_glute_bridge": 2,
    "standing_barbell_calf_raise": 2,
    "smith_machine_calf_raise": 3,
    "barbell_seated_calf_raise": 2,
    "single_leg_leg_extension": 2,
    "narrow_stance_hack_squats": 3,
    "cable_deadlifts": 2,
    "elevated_back_lunge": 3,
    "bodyweight_walking_lunge": 2,
    "donkey_calf_raises": 3,
    "natural_glute_ham_raise": 2,
    "kettlebell_one_legged_deadlift": 2,
    "cable_hip_adduction": 2,
    "lying_machine_squat": 2,
    "external_rotation": 2,
    "external_rotation_with_cable": 2,
    "standing_dumbbell_calf_raise": 2,
    "step_up_with_knee_raise": 2,
}


def frame_name(slug: str, n: int) -> str:
    """Имя файла кадра `n` (1 — старт, 2 — конец) упражнения со слагом `slug`."""
    rev = FRAME_REVISION.get(slug)
    return f"{slug}_r{rev}_{n}.jpg" if rev else f"{slug}_{n}.jpg"


def catalog_key(ex) -> str:
    """The name this exercise's catalog assets are filed under.

    `original_name`, not `name`: a fork keeps the template's name at creation,
    but the user is invited to rename it ("✏️ Название", right next to the
    description and photo buttons) — and keying on the mutable field meant the
    rename silently stripped both. `original_name` is written once at creation
    and never touched again, which is exactly what a lookup key needs.

    Falls back to `name` for a row that predates the column or was fetched by
    a query that didn't select it; those are the rows for which the two are
    equal anyway.
    """
    try:
        original = ex["original_name"]
    except (IndexError, KeyError):
        original = None
    return original or ex["name"]


# «🖼 Картинки упражнений» в настройках бота (users.exercise_images):
# 'drawing' — рисунок с нашим тренером там, где он есть (FRAME_REVISION),
# 'photo' — стоковый кадр под исходным именем. В приложении тот же выбор
# локальный (ExerciseImageStyle), API всегда отдаёт рисунок.
IMAGE_STYLES = ("drawing", "photo")


# Упражнения, которые показываются одним кадром: статика, где «старт» и
# «конец» — одна поза (владелец про планку: «нахуя там 1 кадр… надо всего
# один оставить»). Значение — номер стокового кадра для «Фото»: у планки
# сток `_1` — подготовка на колене, а сама планка — `_2`. Рисунок такого
# упражнения держит позу в `_1` (`_2` — та же картинка: сайт и проверки
# ревизий ходят по паре).
SINGLE_FRAME: dict[str, int] = {"plank": 2, "treadmill_running": 1, "outdoor_running": 1, "stationary_bike": 1, "elliptical_trainer": 1, "rowing_machine": 1, "jump_rope": 1, "incline_treadmill_walk": 1, "dead_hang": 1, "wall_sit": 1, "stair_machine": 1, "ski_erg": 1, "battle_ropes": 1}


def frame_numbers(slug: str) -> tuple[int, ...]:
    """Какие кадры рисунка показывать: (1,) у `SINGLE_FRAME`, иначе (1, 2)."""
    return (1,) if slug in SINGLE_FRAME else (1, 2)


def get_images(exercise_name: str, style: str = "drawing") -> list[str]:
    """Absolute paths to the [start, end] position photos (one for
    `SINGLE_FRAME`), or [] if none exist."""
    slug = EXERCISE_IMAGE_SLUGS.get(exercise_name)
    if slug is None:
        return []
    if style == "photo":
        numbers = (SINGLE_FRAME[slug],) if slug in SINGLE_FRAME else (1, 2)
        names = [f"{slug}_{n}.jpg" for n in numbers]
    else:
        names = [frame_name(slug, n) for n in frame_numbers(slug)]
    paths = [os.path.join(MEDIA_DIR, name) for name in names]
    return paths if all(os.path.exists(p) for p in paths) else []


def media_key(ex) -> str:
    """Под каким именем искать демонстрации (клип, пару кадров, миниатюру)
    этой строки — `catalog_key`, а у копии упражнения («⧉ Сделать копию»,
    db.copy_exercise) — идентичность её источника из `media_from`.

    Отдельно от `catalog_key` нарочно: копия НЕ разделяет идентичность
    источника (её `original_name` — NULL, и catalog_key у неё — своё имя), так
    что альтернативы, описание каталога, прогрессия и дедуп её с источником не
    путают. Общие у них только картинки, и ровно здесь — больше нигде.
    Своё фото атлета выше по порядку и сюда не попадает: его показывают до
    этих ступеней (см. handlers/exercises._send_exercise_images)."""
    try:
        original = ex["original_name"]
    except (IndexError, KeyError):
        original = None
    if original:
        return original
    try:
        media_from = ex["media_from"]
    except (IndexError, KeyError):
        media_from = None
    return media_from or ex["name"]


def media_hidden(ex) -> bool:
    """Атлет убрал картинки техники у этого упражнения (`exercises.media_hidden`:
    копия «без картинок» или «Убрать картинки» в правке). Тогда ни клипа, ни
    кадров, ни миниатюры — как у своего упражнения вне каталога; `media_key`
    при этом прежний, и схема мышц, отдых и вернуть картинки работают как были.
    Строка без колонки (шаблон из узкой выборки) — не убраны."""
    try:
        return bool(ex["media_hidden"])
    except (IndexError, KeyError):
        return False


def has_catalog_media(ex) -> bool:
    """Есть ли у упражнения картинки техники каталога, убраны они или нет, —
    чтобы правка знала, что «Вернуть картинки» что-то вернёт."""
    key = media_key(ex)
    return bool(get_images(key) or get_animation(key))


def get_images_for(ex, style: str = "drawing") -> list[str]:
    """get_images for an exercise row, keyed the rename-proof way (media_key).
    Убранные атлетом картинки (media_hidden) — пусто."""
    if media_hidden(ex):
        return []
    return get_images(media_key(ex), style)


async def image_style(telegram_id: int) -> str:
    """Выбор «Картинки упражнений» атлета в боте; нет записи — рисунок."""
    import db  # здесь, а не наверху: exercise_media импортируют модули, которые db тянет сам

    user = await db.get_user(telegram_id)
    style = user["exercise_images"] if user is not None else None
    return style if style in IMAGE_STYLES else "drawing"


def media_url(path: str, sub: str = "") -> str:
    """Абсолютный путь диска -> относительный URL раздачи /media/exercises/<name>
    (маршрут api_v1_media.get_media_file). Живёт здесь, а не в api_v1_media:
    тот же URL нужен сериализатору упражнения в api_v1_common, а api_v1_media
    сам импортирует api_v1_common — оттуда был бы круговой импорт."""
    prefix = f"{sub}/" if sub else ""
    return f"/media/exercises/{prefix}{os.path.basename(path)}"


def thumb_url_for(ex) -> str | None:
    """Миниатюра строки списка упражнений — первый кадр каталога в том же
    порядке, что GET /exercises/{id}/media отдаёт `images`, чтобы превью в
    списке совпадало с первым кадром карточки. Это уменьшенная копия
    (media/exercises/thumbs/<имя>.jpg, ~9 КБ вместо ~65 КБ); нет файла-миниатюры
    — полный кадр, как раньше. Полные кадры карточки и демо (`images` у
    /media) остаются полноразмерными. None — каталожных кадров нет
    (своё упражнение, шаблон без пары фото).

    Дёшево на 150+ строк: ни сети, ни базы — поиск слага в словаре и две
    проверки файла на локальном диске (get_images), а у своего упражнения
    без слага — только поиск в словаре. Своё фото атлета сюда не попадает
    намеренно: это приватные байты за токеном (GET /exercises/{id}/photo), а
    не публичный URL; о нём сообщает отдельный флаг `has_photo`."""
    images = get_images_for(ex)
    if not images:
        return None
    small = os.path.join(THUMBS_DIR, os.path.basename(images[0]))
    return media_url(small, sub="thumbs") if os.path.isfile(small) else media_url(images[0])


# Зацикленная демонстрация повтора: тот же тренер, что в пушах, вместо
# случайного человека из открытой базы (TONE_OF_VOICE.md, «Стиль картинок» —
# персонаж один на весь продукт). Собирается офлайн, scripts/gen_exercise_demos.py;
# бот только отдаёт готовый файл. Клипы появляются по одному, поэтому это не
# замена фото, а верхняя ступень: есть клип — идёт клип, нет — прежняя пара
# кадров, и покрытие не проседает ни на одном шаге раскатки.
def get_animation(exercise_name: str) -> str | None:
    """Путь к зацикленному клипу упражнения, или None если его ещё не сняли."""
    slug = EXERCISE_IMAGE_SLUGS.get(exercise_name)
    if slug is None:
        return None
    path = os.path.join(MEDIA_DIR, f"{slug}_demo.mp4")
    return path if os.path.exists(path) else None


def get_animation_for(ex) -> str | None:
    """get_animation for an exercise row, keyed the rename-proof way (media_key).
    Убранные атлетом картинки (media_hidden) — None."""
    if media_hidden(ex):
        return None
    return get_animation(media_key(ex))


# Telegram hands back a file_id for every uploaded photo, and re-sending that id
# costs no upload at all. The live tracker shows the same photos over and over
# (every exercise, every workout, every user), so remembering the ids for the
# process lifetime turns all but the first send into a plain string.
_FILE_IDS: dict[str, str] = {}


def cached_file_id(path: str) -> str | None:
    return _FILE_IDS.get(path)


def remember_file_id(path: str, file_id: str | None) -> None:
    if file_id:
        _FILE_IDS[path] = file_id
