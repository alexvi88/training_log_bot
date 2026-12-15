"""Публичный сайт, пятая часть: страницы фич и гайды по классическим сплитам.

- `/features` — хаб: все фичи продукта одной страницей. Те, у которых своя
  страница уже есть (`/ai-coach`, `/video-review`, `/telegram`,
  `/workout-log-app`, калькуляторы `/tools/…`), идут ссылкой туда, а не
  второй копией.
- `/features/<слаг>` — одна фича: что делает, как работает, кому, где
  (приложение, бот или оба), ограничения и приватность, частые вопросы
  (FAQPage), кнопки в App Store и бота. Каждое утверждение сверено с кодом —
  модуль и место записаны у слага в `FEATURES`; числа потолков — из config
  (`params`), а не текстом. Про фото у «Оценки формы» и «Ты через год» —
  ровно то, что пишет /privacy: фото на сервере не хранится.
- `/guides/<сплит>` — гайды по классическим сплитам (фулбади на 3 дня,
  верх/низ, жим/тяга/ноги, бро-сплит, сплит Арнольда): неделя по дням,
  упражнения со схемами и подходы на мышцу за неделю — из каталога бота
  (`seed_data.WORKOUT_PROGRAMS`, шаблоны сайта `seo_catalog.SITE_TEMPLATES`),
  а не придуманные числа. У Арнольда своей программы в каталоге нет: дни
  собраны из готовых дней каталога (`_ARNOLD_DAYS`) и подписаны как шаблон.

Тексты — `seo.feature.*` и `seo.guide.split_*` в каталогах всех восьми
языков. Ссылки внутри текстов — плейсхолдеры `seo_library.link_params` плюс
свои (`params`): адрес на языке страницы, неизвестный плейсхолдер валит рендер.
"""

from __future__ import annotations

from typing import Optional

import analytics
import config
import progress_score
import seed_data
import seo_catalog
import seo_pages as sp

Page = sp.Page

# ---------- фичи ----------

# (слаг адреса, id ключей seo.feature.<id>, значок, где есть: app — только
# приложение для iPhone, both — приложение и бот). Где сверено — в комментарии.
FEATURES: tuple[tuple[str, str, str, str], ...] = (
    # ai_trainer: ask_setup_questions → propose_program (превью, ничего не
    # сохраняет), правка через replaces_program; get_program_adherence.
    ("ai-program-builder", "program", "program", "both"),
    # handlers/csv_import.py, api_v1_import.py (/import/csv, /import/text/convert,
    # /import/batches/{id}/undo), lifecycle_events.IMPORT_SOURCES, IMPORT_UNDO_DAYS.
    ("workout-import", "import", "import", "both"),
    # physique_check.py, api_v1_physique.py, ai_limits.KIND_PHYSIQUE.
    ("physique-check", "physique", "body", "app"),
    # future_you.py, future_forecast.py, future_history.py, ai_limits.KIND_FUTURE.
    ("body-forecast", "future", "image", "app"),
    # progress_score.py (POINTS 5/3/2), api_v1_progress_score.py.
    ("progress-score", "score", "gauge", "app"),
    # crowd_standing.py, api_v1_standing.py.
    ("gym-standing", "standing", "percent", "app"),
    # achievements.py, analytics.RANKS, hall_of_fame_data.py.
    ("achievements", "achievements", "trophy", "both"),
    # exercise_media.py, db.copy_exercise, exercises.media_hidden, exercise_duplicates.py.
    ("custom-exercises", "exercises", "dumbbell", "both"),
    # coach_service.py, api_v1_coach.py, handlers/coach.py.
    ("for-coaches", "coaches", "coach", "both"),
    # mcp_server.py, legal/connect.*.html, config.MCP_CLAUDE_DIRECTORY_URL.
    ("claude-chatgpt", "mcp", "send", "both"),
)
_FEATURE_BY_SLUG = {slug: (fid, icon, where) for slug, fid, icon, where in FEATURES}
FAQ_COUNT = 3
# Фичи со своей страницей ещё до этого раздела: хаб ведёт на них.
EXISTING = ("ai-coach", "video-review", "telegram", "workout-log-app")

# Скрин фичи из витрины App Store (`media/whats_new/<слаг>.<язык>.jpg`, раздаёт
# публично `/v1/media/whats-new/…`; снят готовый герой, не живой атлет).
_SCREENS = {"physique": "physique_check", "future": "future_you"}
_SCREEN_LANGS = ("ru", "en")
# Жим лёжа — пример у «Места среди атлетов» и кадры у «Каталога упражнений».
_BENCH_SLUG = "barbell_bench_press_medium_grip"

# ---------- гайды по сплитам ----------

_X = None
# слаг адреса → (id ключей seo.guide.split_<id>, источник дней, неделя пн…вс).
SPLIT_GUIDES: dict[str, tuple[str, tuple[str, str], tuple[Optional[int], ...]]] = {
    "full-body-3-day": ("full_body_3", ("program", "fullbody3"), (0, _X, 1, _X, 2, _X, _X)),
    "upper-lower-split": ("upper_lower", ("program", "upperlower"), (0, 1, _X, 0, 1, _X, _X)),
    "push-pull-legs": ("ppl", ("program", "ppl"), (0, 1, 2, 0, 1, 2, _X)),
    "bro-split": ("bro", ("template", "bro5"), (0, 1, 2, 3, 4, _X, _X)),
    "arnold-split": ("arnold", ("arnold", ""), (0, 1, 2, 0, 1, 2, _X)),
}
SPLIT_SECTIONS = 4
# Куда ведёт гайд дальше: программа каталога и страница сплитов по числу дней.
_SPLIT_LINKS = {
    "full-body-3-day": ("prog_fullbody3", "split_3_day", "guide_beginner_gym_program", "split_full_body_vs_split"),
    "upper-lower-split": ("prog_upperlower", "split_4_day", "prog_powerbuild", "split_phul"),
    "push-pull-legs": ("prog_ppl", "split_6_day", "split_3_day", "guide_training_frequency"),
    "bro-split": ("split_5_day", "prog_split3", "guide_sets_per_muscle_per_week", "split_full_body_vs_split"),
    "arnold-split": ("prog_split3", "prog_ppl", "split_6_day", "guide_sets_per_muscle_per_week"),
}
# Программа каталога, на которую стоит гайд (кнопка «открыть программу»); у
# шаблонов — ближайшая программа каталога.
_SPLIT_PROGRAM = {"full-body-3-day": "fullbody3", "upper-lower-split": "upperlower", "push-pull-legs": "ppl",
                  "bro-split": "split3", "arnold-split": "split3"}


def _arnold_days() -> list[list[tuple[str, str]]]:
    """Сплит Арнольда из готовых дней каталога: грудь и спина — первые три
    упражнения дней «Грудь + трицепс» и «Спина + бицепс» сплита на 3 дня,
    плечи и руки — шаблон сайта «arms», ноги — день «Ноги» жим/тяга/ноги.
    Схемы подходов те же, что в каталоге."""
    split3 = seed_data.PROGRAM_BY_KEY["split3"]["days"]
    ppl = seed_data.PROGRAM_BY_KEY["ppl"]["days"]
    return [list(split3[0][1][:3]) + list(split3[1][1][:3]),
            list(seo_catalog.SITE_TEMPLATES["arms"][0]),
            list(ppl[2][1])]


def split_days(slug: str) -> list[list[tuple[str, str]]]:
    _id, source, _week = SPLIT_GUIDES[slug]
    if source[0] == "arnold":
        return _arnold_days()
    import seo_plans

    return seo_plans.days_of(source)  # type: ignore[arg-type]


def split_day_name(slug: str, index: int, lang: str) -> str:
    gid, source, _week = SPLIT_GUIDES[slug]
    if source[0] == "arnold":
        return sp._t(lang)(f"seo.guide.split_arnold.d{index + 1}")
    import seo_plans

    return seo_plans.day_name(source, index, lang)  # type: ignore[arg-type]


def is_template(slug: str) -> bool:
    return SPLIT_GUIDES[slug][1][0] != "program"


# ---------- страницы и заголовки ----------

KINDS = frozenset({"features", "feature", "split_guide"})


def pages() -> list[Page]:
    out = [Page("features")] + [Page("feature", slug) for slug, *_r in FEATURES]
    out += [Page("split_guide", slug) for slug in SPLIT_GUIDES]
    return out


def page_h1(page: Page, lang: str) -> str:
    t = sp._t(lang)
    if page.kind == "features":
        return t("seo.feature.hub.h1")
    if page.kind == "feature":
        return t(f"seo.feature.{_FEATURE_BY_SLUG[page.arg][0]}.h1")
    if page.kind == "split_guide":
        return t(f"seo.guide.split_{SPLIT_GUIDES[page.arg][0]}.h1")
    raise ValueError(page.kind)


def card_title(slug: str, lang: str) -> str:
    return sp._t(lang)(f"seo.feature.{_FEATURE_BY_SLUG[slug][0]}.h1")


def params(lang: str) -> dict:
    """Плейсхолдеры текстов: ссылки библиотеки, страницы этого раздела, числа из config."""
    import seo_library

    out = dict(seo_library.link_params(lang))
    for slug, fid, _i, _w in FEATURES:
        out[f"feat_{fid}"] = sp.url_for(Page("feature", slug), lang)
    out["features"] = sp.url_for(Page("features"), lang)
    for slug, (gid, _s, _w) in SPLIT_GUIDES.items():
        out[f"sguide_{gid}"] = sp.url_for(Page("split_guide", slug), lang)
    out.update({
        "physique_n": config.AI_PHYSIQUE_DAILY_LIMIT, "future_n": config.AI_FUTURE_DAILY_LIMIT,
        "import_n": config.AI_IMPORT_DAILY_LIMIT, "voice_n": config.AI_VOICE_DAILY_LIMIT,
        "connect": f"/connect?lang={lang}", "claude_dir": config.MCP_CLAUDE_DIRECTORY_URL,
        "privacy": f"/privacy?lang={lang}",
        "rank_weeks": analytics.RANK_FREQUENCY_WEEKS, "ranks_n": len(analytics.RANKS),
        "standing_days": _standing_days(), "badges_n": _badges_n(),
        "catalog_n": len(seed_data.EXERCISE_TEMPLATES), "programs_n": len(seed_data.WORKOUT_PROGRAMS),
        "pause_days": progress_score.PAUSE_DAYS, "calib_new": progress_score.NEWCOMER_CALIBRATION_DAYS,
        "calib_ret": progress_score.RETURN_CALIBRATION_DAYS,
    })
    return out


def _badges_n() -> int:
    import achievements

    return len(achievements.CATALOG)


def _standing_days() -> int:
    import crowd_standing

    return crowd_standing.WINDOW_DAYS


def page_images(page: Page, lang: str) -> list[str]:
    if page.kind == "feature":
        fid = _FEATURE_BY_SLUG[page.arg][0]
        if fid in _SCREENS:
            return [_screen_url(fid, lang)]
    return []


# ---------- картинки шапки ----------


def _screen_url(fid: str, lang: str) -> str:
    code = lang if lang in _SCREEN_LANGS else "en"
    return f"/v1/media/whats-new/{_SCREENS[fid]}.{code}.jpg"


def _screen(fid: str, lang: str) -> str:
    alt = sp._t(lang)(f"seo.feature.{fid}.shot_alt")
    return (f'<img src="{_screen_url(fid, lang)}" alt="{sp._e(alt)}" width=800 height=1200 fetchpriority=high '
            'decoding=async style="width:100%;max-width:340px;height:auto;border-radius:24px">')


def _example_card(lang: str, title: str, body_html: str) -> str:
    t = sp._t(lang)
    return (f"<div class=review-card><span class=badge>{sp._e(t('seo.feature.example'))}</span>"
            f"<p class=review-ex>{sp._e(title)}</p>{body_html}</div>")


def _score_visual(lang: str) -> str:
    """Из чего складываются 10 баллов — веса частей из progress_score.POINTS,
    подписи — те же, что на экране оценки в приложении."""
    import i18n

    t = sp._t(lang)
    rows = "".join(
        f"<li><span>{sp._e(i18n.t_in(lang, f'progress_score.part.{part}'))}</span><span>{sp._num(progress_score.POINTS[part])}</span></li>"
        for part in progress_score.PART_KEYS)
    total = sp._num(sum(progress_score.POINTS.values()))
    return (f"<div class=review-card><p class=review-ex>{sp._e(t('seo.feature.score.ex.title'))}</p>"
            f"<div class=day style=\"padding:0;border:0;background:none\"><ul>{rows}"
            f"<li><b>{sp._e(t('seo.feature.score.part.total'))}</b><b>{total}</b></li></ul></div></div>")


def _ranks_table(lang: str) -> str:
    """Лестница званий — те же пороги, что у бота (analytics.RANKS)."""
    t = sp._t(lang)
    import i18n

    kg = t("seo.tool.unit_kg")
    head = "".join(f"<th{' class=num' if i else ''}>{sp._e(t(f'seo.feature.achievements.col.{c}'))}</th>"
                   for i, c in enumerate(("rank", "workouts", "tonnage", "per_week")))
    rows = "".join(
        f"<tr><th scope=row>{sp._e(i18n.t_in(lang, f'rank.{r.level}.name', gender='other'))}</th><td class=num>{r.min_workouts}</td>"
        f"<td class=num>{_grouped(r.min_tonnage_kg)}<span class=u>\u00a0{sp._e(kg)}</span></td><td class=num>{sp._num(r.min_per_week)}</td></tr>"
        for r in analytics.RANKS)
    return (f"<div class='table-card scroll-x sticky-first'><table><thead><tr>{head}</tr></thead>"
            f"<tbody>{rows}</tbody></table></div>")


def _grouped(value: float) -> str:
    """1000000 → «1 000 000» с неразрывными пробелами."""
    return f"{int(value):,}".replace(",", "\u00a0")


def _coach_visual(lang: str) -> str:
    t = sp._t(lang)

    def items(key: str) -> str:
        return "".join(f"<li>{sp._e(x)}</li>" for x in t(key).split("\n") if x.strip())

    return (f"<div class=review-card><p class=review-ex>{sp._e(t('seo.feature.coaches.sees.h'))}</p>"
            f"<ul>{items('seo.feature.coaches.sees')}</ul>"
            f"<p class=review-ex>{sp._e(t('seo.feature.coaches.never.h'))}</p><ul>{items('seo.feature.coaches.never')}</ul></div>")


def _chat_example(lang: str, fid: str) -> str:
    t = sp._t(lang)
    import seo_static

    face = seo_static.asset_url("coach-face.jpg")
    return (f"<div class=chat><div class='bubble me'>{sp._e(t(f'seo.feature.{fid}.ex.q'))}</div>"
            f"<div class='bubble coach'><img src=\"{face}\" alt=\"\" width=34 height=34 decoding=async>"
            f"<div>{sp._e(t(f'seo.feature.{fid}.ex.a'))}</div></div>"
            f"<div class=note>{sp._e(t('seo.feature.example_note'))}</div></div>")


def _visual(lang: str, slug: str) -> str:
    fid = _FEATURE_BY_SLUG[slug][0]
    t = sp._t(lang)
    if fid in _SCREENS:
        return _screen(fid, lang)
    if fid == "program":
        return sp.program_picture("ppl", lang, sizes="(max-width: 940px) min(100vw, 420px), 420px", widths=(360, 720),
                                  lazy=False)
    if fid == "import":
        return sp._csv_visual(lang)
    if fid == "score":
        return _score_visual(lang)
    if fid == "coaches":
        return _coach_visual(lang)
    if fid == "mcp":
        return _chat_example(lang, fid)
    if fid == "standing":
        # Пример на жиме лёжа — имя из каталога на языке страницы.
        bench = seed_data.localized_exercise_name(sp._identity_for_media_slug(_BENCH_SLUG), lang)
        return _example_card(lang, bench, f"<p>{sp._e(t('seo.feature.standing.ex.body'))}</p>")
    if fid == "exercises":
        slug_media = _BENCH_SLUG
        alt = t("seo.feature.exercises.shot_alt")
        frames = "".join(
            sp.exercise_picture(slug_media, n, alt, sizes="(max-width: 600px) 45vw, 210px", widths=(360, 720),
                                width=360, height=270, lazy=False) for n in (1, 2))
        return f"<div style=\"display:grid;grid-template-columns:1fr 1fr;gap:8px;max-width:440px\">{frames}</div>"
    if fid == "achievements":
        return sp.sprite("stand", 3, t("seo.feature.achievements.sprite_alt"))
    return ""


# ---------- рендер: страница фичи ----------


def _where(lang: str, where: str) -> str:
    t = sp._t(lang)
    return f"<p class=muted><b>{sp._e(t('seo.feature.where.label'))}</b> {sp._e(t(f'seo.feature.where.{where}'))}</p>"


def _faq(lang: str, fid: str, p: dict) -> list[tuple[str, str]]:
    t = sp._t(lang)
    return [(t(f"seo.feature.{fid}.faq{i}.q"), t(f"seo.feature.{fid}.faq{i}.a_html", **p)) for i in range(1, FAQ_COUNT + 1)]


def _related_cards(lang: str, slug: str) -> str:
    t = sp._t(lang)
    p = params(lang)
    items = [(sp.url_for(Page("feature", s), lang), t(f"seo.feature.{fid}.h1"), t(f"seo.feature.{fid}.card", **p))
             for s, fid, _i, _w in FEATURES if s != slug][:5]
    items.append((sp.url_for(Page("features"), lang), t("seo.feature.hub.h1"), t("seo.feature.hub.card")))
    return f"<h2 class=group-title>{sp._e(t('seo.feature.more.h'))}</h2>" + sp._cards(items)


def _render_feature(lang: str, page: Page, request) -> str:
    t = sp._t(lang)
    slug = page.arg
    fid, icon, where = _FEATURE_BY_SLUG[slug]
    p = params(lang)
    key = f"seo.feature.{fid}"
    sections = "".join(
        f"<section class=reveal>{sp._icon_h2(ic, head)}{t(f'{key}.{part}_html', **p)}</section>"
        for part, ic, head in (("what", icon, t("seo.feature.what.h")), ("how", "list", t("seo.feature.how.h")),
                               ("who", "check", t("seo.feature.who.h")), ("note", "bolt", t(f"{key}.note.h"))))
    extra = ""
    if fid == "achievements":
        extra = (f"<section class=reveal><h2>{sp._e(t('seo.feature.achievements.ranks.h'))}</h2>{_ranks_table(lang)}"
                 f"<p class=muted>{sp._e(t('seo.feature.achievements.ranks.note', weeks=analytics.RANK_FREQUENCY_WEEKS))}</p></section>")
    faq = _faq(lang, fid, p)
    title, description = t(f"{key}.title"), t(f"{key}.description", **p)
    device = sp.device_of(request)
    body = (
        sp.feature_head(t("seo.eyebrow.feature"), t(f"{key}.h1"), t(f"{key}.lead", **p), _visual(lang, slug),
                        _where(lang, where) + sp._cta_buttons(lang, page.block, device))
        + f"<div class=prose>{sections}{extra}{sp._faq_html(lang, faq)}</div>"
        + sp._cta(lang, page.block, sp._e(t(f"{key}.cta")), request)
        + _related_cards(lang, slug)
    )
    base = sp.base_url(request)
    app = {"@type": "SoftwareApplication", "name": t("seo.brand"), "applicationCategory": "HealthApplication",
           "operatingSystem": "iOS" if where == "app" else "iOS, Telegram",
           "offers": {"@type": "Offer", "price": "0", "priceCurrency": "USD"}, "url": base + sp.url_for(Page("home"), lang)}
    ld = sp._webpage_ld(lang, page, request, title, description, extra={"about": app})
    shots = page_images(page, lang)
    if shots:
        ld["primaryImageOfPage"] = {"@type": "ImageObject", "url": base + shots[0]}
    return sp._layout(lang, page, request, title=title, description=description, body=body, wide=True,
                      ld=[ld, sp._faq_ld(faq)])


# ---------- рендер: хаб ----------


def _render_hub(lang: str, page: Page, request) -> str:
    t = sp._t(lang)
    p = params(lang)
    existing = [(sp.url_for(Page(f), lang), sp._strip_emoji(t(f"seo.{f}.card.title")), t(f"seo.{f}.card.text"))
                for f in EXISTING]
    mine = [(sp.url_for(Page("feature", s), lang), ic, t(f"seo.feature.{fid}.h1"), t(f"seo.feature.{fid}.card", **p))
            for s, fid, ic, _w in FEATURES]
    tools = [(sp.url_for(Page("tool", "1rm"), lang), t("seo.tool.1rm.short"), t("seo.tool.1rm.card")),
             (sp.url_for(Page("strength"), lang), t("seo.strength.short"), t("seo.strength.card")),
             (sp.url_for(Page("programs"), lang), t("seo.programs.h1"), t("seo.programs.card"))]
    title, description = t("seo.feature.hub.title"), t("seo.feature.hub.description")
    body = (
        f"<span class=eyebrow>{sp._e(t('seo.eyebrow.feature'))}</span>"
        f"<h1>{sp._e(t('seo.feature.hub.h1'))}</h1><p class=lead>{sp._e(t('seo.feature.hub.lead'))}</p>"
        + sp._cta_buttons(lang, page.block, sp.device_of(request))
        + f"<h2 class=group-title>{sp._e(t('seo.feature.hub.coach.h'))}</h2>" + sp._cards(existing)
        + f"<h2 class=group-title>{sp._e(t('seo.feature.hub.more.h'))}</h2>" + sp._icon_cards(mine)
        + f"<h2 class=group-title>{sp._e(t('seo.feature.hub.tools.h'))}</h2>" + sp._cards(tools)
        + f"<section class='prose reveal'><h2>{sp._e(t('seo.feature.hub.also.h'))}</h2>{t('seo.feature.hub.also_html', **p)}</section>"
        + sp._cta(lang, page.block, sp._e(t("seo.feature.hub.cta")), request)
    )
    base = sp.base_url(request)
    names = [name for _h, name, _m in existing] + [name for _h, _i, name, _m in mine]
    ld = sp._webpage_ld(lang, page, request, title, description, "CollectionPage", {
        "mainEntity": {"@type": "SoftwareApplication", "name": t("seo.brand"), "applicationCategory": "HealthApplication",
                       "operatingSystem": "iOS, Telegram", "featureList": names,
                       "offers": {"@type": "Offer", "price": "0", "priceCurrency": "USD"},
                       "url": base + sp.url_for(Page("home"), lang)},
    })
    return sp._layout(lang, page, request, title=title, description=description, body=body, wide=True, ld=[ld])


# ---------- рендер: гайд по сплиту ----------


def _ex_link(identity: str, lang: str) -> str:
    import seo_plans

    return seo_plans._ex_link(identity, lang)


def split_days_html(slug: str, lang: str) -> str:
    t = sp._t(lang)
    cards = []
    for i, day in enumerate(split_days(slug)):
        rows = "".join(f"<li><span>{_ex_link(identity, lang)}</span><span>{sp._e(seed_data.localized_target(scheme, lang) or '')}</span></li>"
                       for identity, scheme in day)
        cards.append(f'<div class="day reveal"><h3><small>{sp._e(t("seo.program.day", n=i + 1))}</small>'
                     f"{sp._e(split_day_name(slug, i, lang))}</h3><ul>{rows}</ul></div>")
    return f"<div class=days>{''.join(cards)}</div>"


def split_week_html(slug: str, lang: str) -> str:
    t = sp._t(lang)
    week = SPLIT_GUIDES[slug][2]
    rows = "".join(
        f"<tr><th scope=row>{sp._e(t(f'seo.wd.{d + 1}'))}</th>"
        + (f"<td>{sp._e(split_day_name(slug, cell, lang))}</td>" if cell is not None
           else f"<td class=muted>{sp._e(t('seo.split.rest'))}</td>") + "</tr>"
        for d, cell in enumerate(week))
    return (f"<div class='table-card week'><table><thead><tr><th>{sp._e(t('seo.split.col.day'))}</th>"
            f"<th>{sp._e(t('seo.split.col.workout'))}</th></tr></thead><tbody>{rows}</tbody></table></div>")


def split_volume(slug: str) -> dict[str, float]:
    """Подходы на мышцу за неделю — правилом бота (seo_plans.session_volume)."""
    import seo_plans

    per_day = [seo_plans.session_volume(d) for d in split_days(slug)]
    out = {url: 0.0 for url in seo_plans.VOLUME_MUSCLES}
    for cell in SPLIT_GUIDES[slug][2]:
        if cell is not None:
            for url, sets in per_day[cell].items():
                out[url] += sets
    return out


def split_text(slug: str, lang: str) -> str:
    """Текст гайда без разметки — для счёта слов (тест и wordCount)."""
    t = sp._t(lang)
    gid = SPLIT_GUIDES[slug][0]
    p = params(lang)
    parts = [t(f"seo.guide.split_{gid}.lead")]
    for i in range(1, SPLIT_SECTIONS + 1):
        parts += [t(f"seo.guide.split_{gid}.s{i}.h"), t(f"seo.guide.split_{gid}.s{i}_html", **p)]
    parts.append(t(f"seo.guide.split_{gid}.takeaways", **p))
    return sp._plain(" ".join(parts))


def _render_split_guide(lang: str, page: Page, request) -> str:
    import seo_library
    import seo_plans

    t = sp._t(lang)
    slug = page.arg
    gid = SPLIT_GUIDES[slug][0]
    key = f"seo.guide.split_{gid}"
    p = params(lang)

    def section(i: int, inner: str = "") -> str:
        return f"<section class='reveal sub'><h2>{sp._e(t(f'{key}.s{i}.h'))}</h2>{t(f'{key}.s{i}_html', **p)}{inner}</section>"

    takeaways = "".join(f"<li>{sp._e(x)}</li>" for x in t(f"{key}.takeaways", **p).split("\n") if x.strip())
    badge = (f"<p><em class=badge>{sp._e(t('seo.split.badge.template'))}</em> {sp._e(t('seo.guide.split_template_note'))}</p>"
             if is_template(slug) else "")
    program = _SPLIT_PROGRAM[slug]
    # У шаблона своей программы в каталоге нет — ведём на ближайшую и так и называем.
    program_head = "seo.guide.split_program_near.h" if is_template(slug) else "seo.guide.split_program.h"
    days_count = sum(1 for c in SPLIT_GUIDES[slug][2] if c is not None)
    cols = [(t("seo.split.col.days_n", n=days_count), split_volume(slug))]
    table = (
        f"<section class=reveal><h2>{sp._e(t('seo.guide.split_week.h'))}</h2>{badge}{split_week_html(slug, lang)}"
        f"{split_days_html(slug, lang)}<p class=muted style=\"margin-top:16px\">{sp._e(t('seo.program.target_note'))}</p></section>"
        f"<section class=reveal><h2>{sp._e(t('seo.split.volume.h'))}</h2>{seo_plans.volume_table(cols, lang)}"
        f"{seo_plans._volume_note(lang)}</section>")
    title, description = t(f"{key}.title"), t(f"{key}.description")
    body = (
        f"<span class=eyebrow>{sp._e(t('seo.eyebrow.guide'))}</span>"
        f"<h1>{sp._e(page_h1(page, lang))}</h1><p class=lead>{sp._e(t(f'{key}.lead'))}</p>"
        + seo_library._updated_line(lang, page)
        + f"<aside class='takeaways reveal'><h2>{sp._e(t('seo.guide.takeaways.h'))}</h2><ul>{takeaways}</ul></aside>"
        + section(1)
        + table
        + section(2) + section(3) + section(4)
        + f"<h2 class=group-title>{sp._e(t(program_head))}</h2>" + sp.program_cards([program], lang)
        + sp._cta(lang, page.block, sp._e(t(f"{key}.cta")), request)
        + seo_library._related(lang, _SPLIT_LINKS[slug])
        + _other_split_guides(lang, slug)
    )
    base = sp.base_url(request)
    names = [seed_data.localized_exercise_name(i, lang) for d in split_days(slug) for i, _s in d]
    article = {
        "@context": "https://schema.org", "@type": "Article", "headline": page_h1(page, lang)[:110],
        "description": description, "inLanguage": sp.hreflang(lang), "mainEntityOfPage": base + sp.url_for(page, lang),
        "datePublished": sp.page_updated(page), "wordCount": len(split_text(slug, lang).split()),
        "author": {"@id": base + sp.ORG_ID, "@type": "Organization", "name": t("seo.brand")},
        "publisher": {"@id": base + sp.ORG_ID, "@type": "Organization", "name": t("seo.brand")},
        "image": base + sp.og_url(page, lang),
        "about": {"@type": "ExercisePlan", "name": page_h1(page, lang), "exerciseType": list(dict.fromkeys(names))},
    }
    return sp._layout(lang, page, request, title=title, description=description, body=body, wide=True, ld=[article])


def _other_split_guides(lang: str, slug: str) -> str:
    t = sp._t(lang)
    items = [(sp.url_for(Page("split_guide", s), lang), t(f"seo.guide.split_{gid}.h1"), t(f"seo.guide.split_{gid}.card"))
             for s, (gid, _src, _w) in SPLIT_GUIDES.items() if s != slug]
    return f"<h2 class=group-title>{sp._e(t('seo.guide.split_more.h'))}</h2>" + sp._cards(items)


def guides_hub_section(lang: str) -> str:
    """Группа «Сплиты» на /guides."""
    t = sp._t(lang)
    items = [(sp.url_for(Page("split_guide", s), lang), t(f"seo.guide.split_{gid}.h1"), t(f"seo.guide.split_{gid}.card"))
             for s, (gid, _src, _w) in SPLIT_GUIDES.items()]
    return f"<h2 class=group-title>{sp._e(t('seo.guide.split_hub.h'))}</h2>" + sp._cards(items)


RENDERERS = {"features": _render_hub, "feature": _render_feature, "split_guide": _render_split_guide}

