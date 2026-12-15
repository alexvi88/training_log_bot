"""Публичный сайт: сравнения с приложениями (каркас — seo_pages.py).

- `/vs/<приложение>` — сверху два столбца «Выбирай меня, если» и «Бери
  <соперник>, если» (`seo.vs.<соперник>.pick_us_html`/`pick_rival_html`, пункты
  — из строк таблицы ниже, где сильнее каждый) и кнопка; дальше шапка TL;DR
  (кому подойдёт, цена, бесплатная версия, платформы, запись подхода) и пять
  групп строк — основа, работа в зале, AI и программы, мотивация, доверие. У
  каждой строки колонка «Победитель»: я, соперник, ничья или «зависит от
  тебя». Итогового счёта по строкам нет (решение владельца): «9 : 9»
  читается как «разницы нет», а строки неравноценны. Число оценок соперника в
  сторах — только строкой «доверие» в таблице, не в шапке.
- `/compare/pricing` — цены всех приложений одной таблицей против нашего нуля.
- «Как я сравниваю» — раздел страницы `/compare` (якорь `#method`), на него
  ссылается каждая `/vs/`.
- `/compare/hevy-vs-strong` — те же сверенные клетки, обе колонки чужие.

Правила данных (решение владельца — честно, по источникам):

- Наша колонка — по коду бота и приложения (`seo.vs.us.*`; числа — из config
  и каталога, не литералами). Чего у нас нет (часы, веб-версия, Apple Health,
  калькулятор блинов), то «Нет», и строка уходит сопернику.
- Клетка соперника есть, только если факт есть в его источнике
  (`seo_pages._VS_SOURCES`): нет источника — строки для этого приложения нет.
  Новые факты — со сравнительных страниц hevyapp.com/compare/* (обновлены
  13.11.2026, сверено в декабре 2026), их ссылки — в источниках страницы.
- Победитель — кто лучше для большинства; при равной функции бесплатное
  выигрывает у платного; «зависит от тебя» — где решает вкус (лента друзей,
  Android-приложение против Telegram).
"""

from __future__ import annotations

from typing import Optional

import config
import seed_data
import seo_pages as sp
from seo_pages import Page

# Группы строк в порядке страницы; ключи подписей — seo.vs.group.<g>, seo.vs.row.<row>.
GROUPS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("basics", ("free", "price", "platforms", "import", "watch", "integrations")),
    ("lifting", ("logging", "plates", "rpe", "supersets", "custom", "library", "programs", "progress", "offline")),
    ("ai", ("generation", "coach", "video", "physique", "forecast")),
    ("motivation", ("social", "streaks")),
    ("trust", ("trainer", "ratings")),
)
ROWS = tuple(row for _g, rows in GROUPS for row in rows)
TLDR = ("best", "price", "free", "platforms", "logging")
WINNERS = ("us", "rival", "tie", "you")
# Общие клетки соперника (seo.vs.cell.<токен>) — там, где факт короче слова.
SHARED = ("no", "yes", "yes_free")

# Соперник → строка → победитель (клетка — seo.vs.<соперник>.<строка>_html)
# или (победитель, общая клетка). Строки нет — факта в источниках нет.
CELLS: dict[str, dict[str, object]] = {
    "hevy": {
        "free": "us", "price": "us", "platforms": "rival", "import": "us", "watch": "rival", "integrations": "rival",
        "logging": "tie", "plates": ("rival", "yes_free"), "rpe": ("tie", "yes_free"), "supersets": ("tie", "yes_free"),
        "custom": "us", "library": "rival", "programs": "rival", "progress": "us", "offline": "rival",
        "generation": "you", "coach": "us", "video": ("us", "no"), "physique": ("us", "no"), "forecast": ("us", "no"),
        "social": "you", "streaks": "tie", "trainer": "rival", "ratings": "rival",
    },
    "strong": {
        "free": "us", "price": "us", "platforms": "rival", "import": "us", "watch": "rival", "integrations": "you",
        "logging": "tie", "plates": "rival", "rpe": ("tie", "yes_free"), "supersets": ("tie", "yes_free"),
        "custom": "tie", "library": "us", "programs": ("us", "no"), "progress": "us", "offline": "rival",
        "generation": ("us", "no"), "coach": ("us", "no"), "video": ("us", "no"), "physique": ("us", "no"),
        "forecast": ("us", "no"), "social": "tie", "streaks": ("us", "no"), "trainer": ("us", "no"), "ratings": "rival",
    },
    "fitbod": {
        "free": "us", "price": "us", "platforms": "rival", "import": "us", "watch": ("rival", "yes"),
        "integrations": "you", "logging": "tie", "plates": ("rival", "yes"), "rpe": "us", "supersets": ("tie", "yes"),
        "custom": "tie", "library": "rival", "programs": "us", "progress": "us", "offline": "tie",
        "generation": "you", "coach": "us", "video": ("us", "no"), "physique": ("us", "no"), "forecast": ("us", "no"),
        "social": "tie", "streaks": "tie", "ratings": "rival",
    },
    "jefit": {
        "free": "us", "price": "us", "platforms": "rival", "import": "us", "watch": ("rival", "yes"),
        "integrations": "you", "logging": "tie", "plates": ("tie", "no"), "rpe": "us", "supersets": ("tie", "yes_free"),
        "custom": "us", "library": "rival", "programs": "rival", "progress": "us", "offline": "tie",
        "generation": "you", "coach": "us", "video": ("us", "no"), "physique": ("us", "no"), "forecast": ("us", "no"),
        "social": "you", "streaks": "rival", "trainer": "you", "ratings": "rival",
    },
    "lyfta": {
        "free": "us", "price": "us", "platforms": "rival", "import": "you", "watch": ("rival", "yes"),
        "integrations": "you", "logging": "tie", "plates": "rival", "rpe": "tie", "supersets": ("tie", "yes_free"),
        "custom": "tie", "library": "rival", "programs": "rival", "progress": "us", "offline": "tie",
        "generation": "us", "coach": "us", "video": ("us", "no"), "physique": ("us", "no"), "forecast": ("us", "no"),
        "social": "you", "streaks": "tie", "trainer": "tie", "ratings": "rival",
    },
    "alpha-progression": {
        "free": "us", "price": "us", "platforms": "you", "import": "us", "watch": ("tie", "no"), "integrations": "you",
        "logging": "you", "plates": "rival", "rpe": "us", "supersets": ("tie", "yes_free"), "custom": "tie",
        "library": "rival", "programs": ("us", "no"), "progress": "us", "offline": "tie",
        "generation": "you", "coach": ("us", "no"), "video": ("us", "no"), "physique": ("us", "no"),
        "forecast": ("us", "no"), "social": ("tie", "no"), "streaks": "tie", "trainer": ("us", "no"), "ratings": "rival",
    },
    "boostcamp": {
        "free": "us", "price": "us", "platforms": "you", "import": "us", "watch": ("tie", "no"), "integrations": "you",
        "logging": "tie", "plates": "rival", "rpe": ("tie", "yes_free"), "supersets": ("tie", "yes_free"),
        "custom": "us", "library": "tie", "programs": "rival", "progress": "us", "offline": "tie",
        "generation": "you", "coach": "us", "video": ("us", "no"), "physique": ("us", "no"), "forecast": ("us", "no"),
        "social": "you", "streaks": "tie", "trainer": ("us", "no"), "ratings": "rival",
    },
    "symmetry": {
        "free": "us", "price": "us", "platforms": "you", "import": "us", "watch": ("tie", "no"), "integrations": "you",
        "logging": "tie", "plates": ("tie", "no"), "rpe": ("tie", "yes_free"), "supersets": ("tie", "yes_free"),
        "custom": "tie", "library": "you", "programs": "rival", "progress": "you", "offline": "tie",
        "generation": "you", "coach": "us", "video": ("us", "no"), "physique": "you", "forecast": ("us", "no"),
        "social": "you", "streaks": "you", "trainer": ("us", "no"), "ratings": "rival",
    },
}

# Есть ли бесплатная версия (строка «Бесплатная версия» шапки TL;DR).
FREE_TIER = {"hevy": True, "strong": True, "fitbod": False, "jefit": True, "lyfta": True,
             "alpha-progression": True, "boostcamp": True, "symmetry": True}

# Цены в долларах США (американский App Store / сайт приложения), как в
# клетке «Цена» каждого: (месяц, год, навсегда); None — такого тарифа нет.
PRICES: dict[str, tuple[Optional[float], Optional[float], Optional[float]]] = {
    "hevy": (2.99, 23.99, 74.99),
    "strong": (4.99, 29.99, 99.99),
    "lyfta": (9.99, 49.00, 149.00),
    "alpha-progression": (12.99, 79.99, None),
    "jefit": (12.99, 69.99, None),
    "boostcamp": (14.99, 59.99, None),
    "symmetry": (14.99, 49.99, None),
    "fitbod": (15.99, 95.99, None),
}

_COMMA_DECIMAL = frozenset({"pt", "pt-PT", "de", "fr"})
_USD_AFTER = frozenset({"de", "fr"})


def cell(rival: str, row: str) -> Optional[tuple[str, str]]:
    """(победитель, ключ клетки) или None, если строки у соперника нет."""
    value = CELLS[rival].get(row)
    if value is None:
        return None
    if isinstance(value, tuple):
        winner, token = value
        return winner, f"seo.vs.cell.{token}"
    return str(value), f"seo.vs.{rival}.{row}_html"


def rival_keys(rival: str) -> list[str]:
    """Все свои ключи клеток соперника — для теста полноты каталогов."""
    keys = [f"seo.vs.{rival}.best"]
    for row in ROWS:
        found = cell(rival, row)
        if found and not found[1].startswith("seo.vs.cell."):
            keys.append(found[1])
    return keys


def catalog_size() -> int:
    """Упражнений в каталоге, которые видит атлет (у каждого — рисунок)."""
    return sum(1 for _g, name in seed_data.EXERCISE_TEMPLATES if not seed_data.is_catalog_hidden(name))


def params(lang: str) -> dict:
    out = sp._article_params(lang)
    out.update({
        "exercises": catalog_size(), "program_count": len(seed_data.WORKOUT_PROGRAMS),
        "future": config.AI_FUTURE_DAILY_LIMIT, "physique": config.AI_PHYSIQUE_DAILY_LIMIT,
    })
    return out


def usd(lang: str, value: float) -> str:
    """Цена в долларах в записи языка, число и знак — через неразрывный пробел
    (правило сайта); у ru/en/es/tr — «$2.99»."""
    num = "0" if value == 0 else f"{value:.2f}"
    if lang in _COMMA_DECIMAL:
        num = num.replace(".", ",")
    if lang in _USD_AFTER:
        return f"{num} $"
    if lang in ("pt", "pt-PT"):
        return f"US$ {num}"
    return f"${num}"


def _name(lang: str, app: str) -> str:
    return sp._t(lang)("seo.brand") if app == "us" else sp._t(lang)(f"seo.vs.{app}.name")


def _us_cell(lang: str, row: str, p: dict) -> str:
    return sp._t(lang)(f"seo.vs.us.{row}_html", **p)


def _rival_cell(lang: str, rival: str, row: str) -> Optional[str]:
    t = sp._t(lang)
    if row == "best":
        return t(f"seo.vs.{rival}.best")
    found = cell(rival, row)
    return t(found[1]) if found else None


def _tldr_cell(lang: str, app: str, row: str, p: dict) -> str:
    t = sp._t(lang)
    if row == "free":
        return t("seo.vs.cell.yes") if app == "us" or FREE_TIER[app] else t("seo.vs.cell.no")
    if app == "us":
        return t("seo.vs.us.best") if row == "best" else _us_cell(lang, row, p)
    return _rival_cell(lang, app, row) or ""


def _row_label(lang: str, row: str) -> str:
    return sp._e(sp._t(lang)(f"seo.vs.row.{row}"))


def _tldr_table(lang: str, apps: tuple[str, ...], p: dict) -> str:
    head = "".join(f"<th{' class=us' if a == 'us' else ''}>{sp._e(_name(lang, a))}</th>" for a in apps)
    rows = "".join(
        f"<tr><th scope=row>{_row_label(lang, row)}</th>"
        + "".join(f"<td{' class=us' if a == 'us' else ''} data-label=\"{sp._e(_name(lang, a))}\">{_tldr_cell(lang, a, row, p)}</td>"
                  for a in apps) + "</tr>"
        for row in TLDR)
    return (f"<div class='table-card vs tldr cards-mobile'><table><thead><tr><th></th>{head}</tr></thead>"
            f"<tbody>{rows}</tbody></table></div>")


def winner_label(lang: str, rival: str, winner: str) -> str:
    t = sp._t(lang)
    if winner in ("us", "rival"):
        return _name(lang, "us" if winner == "us" else rival)
    return t(f"seo.vs.win.{winner}")


def tally(rival: str) -> dict[str, int]:
    out = dict.fromkeys(WINNERS, 0)
    for row in ROWS:
        found = cell(rival, row)
        if found:
            out[found[0]] += 1
    return out


def _group_tables(lang: str, rival: str, p: dict) -> str:
    t = sp._t(lang)
    us_name, rival_name = _name(lang, "us"), _name(lang, rival)
    win_head = sp._e(t("seo.vs.col.winner"))
    out = []
    for group, rows in GROUPS:
        body = []
        for row in rows:
            found = cell(rival, row)
            if not found:
                continue
            winner, key = found
            body.append(
                f"<tr><th scope=row>{_row_label(lang, row)}</th>"
                f"<td class=us data-label=\"{sp._e(us_name)}\">{_us_cell(lang, row, p)}</td>"
                f"<td data-label=\"{sp._e(rival_name)}\">{t(key)}</td>"
                f"<td class=\"win {winner}\" data-label=\"{win_head}\">{sp._e(winner_label(lang, rival, winner))}</td></tr>")
        if not body:
            continue
        out.append(
            f"<section class='reveal vs-group'><h2>{sp._e(t(f'seo.vs.group.{group}'))}</h2>"
            f"<div class='table-card vs cards-mobile'><table><thead><tr><th></th><th class=us>{sp._e(us_name)}</th>"
            f"<th>{sp._e(rival_name)}</th><th>{win_head}</th></tr></thead><tbody>{''.join(body)}</tbody></table></div></section>")
    return "".join(out)


def _picks(lang: str, page: Page, rival: str, request) -> str:
    """Шапка страницы: «Выбирай меня, если» и «Бери <соперник>, если» —
    по два-три пункта из строк таблицы ниже, где каждый сильнее, и кнопка.
    Счёта по строкам нет (решение владельца): «9 : 9» читается как «разницы
    нет», а строки неравноценны."""
    t = sp._t(lang)
    col = "<div class='pick {cls}'><h2>{h}</h2><ul>{items}</ul></div>"
    return (
        "<section class='reveal vs-pick'><div class=pick-grid>"
        + col.format(cls="us", h=sp._e(t("seo.vs.pick.us_h")), items=t(f"seo.vs.{rival}.pick_us_html"))
        + col.format(cls="rival", h=sp._e(t("seo.vs.pick.rival_h", name=_name(lang, rival))),
                     items=t(f"seo.vs.{rival}.pick_rival_html"))
        + "</div>"
        + f"<div class=hero-cta>{sp._cta_buttons(lang, page.block, sp.device_of(request))}</div>"
        + f"<p class=muted>{sp._e(t('seo.vs.pick.note'))}</p></section>"
    )


def method_url(lang: str) -> str:
    return sp.url_for(Page("compare"), lang) + "#method"


def _sources_html(urls) -> str:
    return "".join(f'<li><a href="{sp._e(u)}" rel=nofollow>{sp._e(u)}</a></li>' for u in dict.fromkeys(urls))


def render_vs(lang: str, page: Page, request) -> str:
    t = sp._t(lang)
    rival = page.arg
    p = params(lang)
    rival_name = _name(lang, rival)
    faq = sp._faq_items(lang, sp.FAQ[f"vs:{rival}"])
    move_href = sp.url_for(Page("import", rival if rival in sp.IMPORT_SOURCES else "csv"), lang)
    move = (t("seo.vs.move_html", href=move_href, name=sp._e(rival_name)) if rival in sp.IMPORT_SOURCES
            else t(f"seo.vs.{rival}.move_html", href=move_href, name=sp._e(rival_name)))
    links = (
        (sp.url_for(Page("pricing"), lang), t("seo.pricing.h1")),
        (sp.url_for(Page("alternatives", rival), lang), t(f"seo.alt.{rival}.h1")),
        (method_url(lang), t("seo.compare.method.h")),
    )
    title, description = t(f"seo.vs.{rival}.title"), t(f"seo.vs.{rival}.description")
    body = (
        f"<span class=eyebrow>{sp._e(t('seo.eyebrow.vs'))}</span>"
        f"<h1>{sp._e(t(f'seo.vs.{rival}.h1'))}</h1><p class=lead>{sp._e(t(f'seo.vs.{rival}.lead'))}</p>"
        f"<p class=muted>{sp._e(t('seo.vs.asof'))} <a href=\"{method_url(lang)}\">{sp._e(t('seo.vs.method_link'))}</a></p>"
        + _picks(lang, page, rival, request)
        + f"<section class=reveal><h2>{sp._e(t('seo.vs.tldr.h'))}</h2>{_tldr_table(lang, ('us', rival), p)}</section>"
        + _group_tables(lang, rival, p)
        + f"<section class=reveal><h2>{sp._e(t('seo.vs.move.h'))}</h2><p>{move}</p></section>"
        f"<section class='reveal sub'><h2>{sp._e(t('seo.lib.related'))}</h2><ul class=links>"
        + "".join(f'<li><a href="{href}">{sp._e(label)}</a></li>' for href, label in links) + "</ul></section>"
        + sp._faq_html(lang, faq)
        + sp._cta(lang, page.block, sp._e(t("seo.vs.cta")), request)
        + f"<section><h2>{sp._e(t('seo.vs.sources.h'))}</h2><ul class=muted>{_sources_html(sp._VS_SOURCES[rival])}</ul>"
        f"<p class=muted>{sp._e(t('seo.vs.disclaimer_one', name=rival_name))}</p></section>"
    )
    ld = [sp._webpage_ld(lang, page, request, title, description, extra={
        "about": [{"@type": "SoftwareApplication", "name": _name(lang, "us")},
                  {"@type": "SoftwareApplication", "name": rival_name}]}), sp._faq_ld(faq)]
    return sp._layout(lang, page, request, title=title, description=description, body=body, ld=ld)


def apps_table(lang: str, a: str, b: str) -> str:
    """Таблица двух чужих приложений: шапка TL;DR и строки, где факт есть у обоих."""
    t = sp._t(lang)
    names = {app: _name(lang, app) for app in (a, b)}
    rows = []
    for row in ("best",) + ROWS:
        cells = {app: _rival_cell(lang, app, row) for app in (a, b)}
        if not all(cells.values()):
            continue
        rows.append(f"<tr><th scope=row>{_row_label(lang, row)}</th>"
                    + "".join(f"<td data-label=\"{sp._e(names[app])}\">{cells[app]}</td>" for app in (a, b)) + "</tr>")
    return (f"<div class='table-card vs cards-mobile'><table><thead><tr><th></th><th>{sp._e(names[a])}</th>"
            f"<th>{sp._e(names[b])}</th></tr></thead><tbody>{''.join(rows)}</tbody></table></div>"
            f"<p class=muted>{sp._e(t('seo.vs.asof'))}</p>")


# ---------- цены ----------


def price_order() -> list[str]:
    """Соперники по цене месяца, дешевле — выше."""
    return sorted(PRICES, key=lambda app: (PRICES[app][0] or 0, app))


def _price_cell(lang: str, value: Optional[float]) -> str:
    return "—" if value is None else usd(lang, value)


def render_pricing(lang: str, page: Page, request) -> str:
    t = sp._t(lang)
    p = params(lang)
    head = "".join(f"<th{' class=num' if i else ''}>{sp._e(t(f'seo.pricing.col.{c}'))}</th>"
                   for i, c in enumerate(("app", "month", "year", "year_month", "life")))
    head += f"<th>{sp._e(t('seo.pricing.col.free'))}</th>"

    def row(app: str) -> str:
        month, year, life = (0.0, 0.0, 0.0) if app == "us" else PRICES[app]
        per_month = None if year is None else round(year / 12, 2)
        name = sp._e(_name(lang, app))
        link = name if app == "us" else f'<a href="{sp.url_for(Page("vs", app), lang)}">{name}</a>'
        free = _us_cell(lang, "free", p) if app == "us" else t(f"seo.vs.{app}.free_html")
        labels = [t(f"seo.pricing.col.{c}") for c in ("month", "year", "year_month", "life")]
        nums = "".join(f"<td class=num data-label=\"{sp._e(label)}\">{_price_cell(lang, v)}</td>"
                       for label, v in zip(labels, (month, year, per_month, life), strict=True))
        cls = " class=us" if app == "us" else ""
        return (f"<tr><th scope=row{cls}>{link}</th>" + nums
                + f"<td{cls} data-label=\"{sp._e(t('seo.pricing.col.free'))}\">{free}</td></tr>")

    table = (f"<div class='table-card vs pricing cards-mobile'><table><thead><tr>{head}</tr></thead><tbody>"
             + row("us") + "".join(row(app) for app in price_order()) + "</tbody></table></div>")
    cheapest = min(PRICES, key=lambda app: PRICES[app][1] or float("inf"))
    sources = [u for app in price_order() for u in sp._VS_SOURCES[app]]
    title, description = t("seo.pricing.title"), t("seo.pricing.description")
    body = (
        f"<span class=eyebrow>{sp._e(t('seo.eyebrow.compare'))}</span>"
        f"<h1>{sp._e(t('seo.pricing.h1'))}</h1><p class=lead>{sp._e(t('seo.pricing.lead'))}</p>"
        f"<p class=muted>{sp._e(t('seo.vs.asof'))} <a href=\"{method_url(lang)}\">{sp._e(t('seo.vs.method_link'))}</a></p>"
        + table
        + f"<section class='reveal sub'><h2>{sp._e(t('seo.pricing.notes.h'))}</h2>"
        + t("seo.pricing.notes_html", cheapest=sp._e(_name(lang, cheapest)),
            cheapest_year=usd(lang, PRICES[cheapest][1] or 0), method=method_url(lang), **p)
        + "</section>"
        + f"<section class='reveal sub'><h2>{sp._e(t('seo.lib.related'))}</h2><ul class=links>"
        + "".join(f'<li><a href="{sp.url_for(Page("vs", app), lang)}">{sp._e(t(f"seo.vs.{app}.h1"))}</a></li>'
                  for app in sp.COMPETITORS) + "</ul></section>"
        + sp._cta(lang, page.block, sp._e(t("seo.vs.cta")), request)
        + f"<section><h2>{sp._e(t('seo.vs.sources.h'))}</h2><ul class=muted>{_sources_html(sources)}</ul>"
        f"<p class=muted>{sp._e(t('seo.alt.disclaimer'))}</p></section>"
    )
    ld = sp._webpage_ld(lang, page, request, title, description, extra={
        "mainEntity": {"@type": "ItemList", "itemListElement": [
            {"@type": "ListItem", "position": i, "name": _name(lang, app)}
            for i, app in enumerate(["us"] + price_order(), start=1)]}})
    return sp._layout(lang, page, request, title=title, description=description, body=body, ld=[ld])


# ---------- как я сравниваю ----------


def method_html(lang: str) -> str:
    """Раздел «Как я сравниваю» страницы /compare (якорь #method)."""
    t = sp._t(lang)
    kw = {"pricing": sp.url_for(Page("pricing"), lang), "about": sp.url_for(Page("about"), lang),
          "hevy_compare": "https://www.hevyapp.com/compare/"}
    winners = "".join(f"<li><b>{sp._e(t(f'seo.compare.method.win.{w}.h'))}</b> — {sp._e(t(f'seo.compare.method.win.{w}'))}</li>"
                      for w in WINNERS)
    return (f"<section class='reveal sub' id=method><h2>{sp._e(t('seo.compare.method.h'))}</h2>"
            f"{t('seo.compare.method.p1_html', **kw)}<ul>{winners}</ul>{t('seo.compare.method.p2_html', **kw)}</section>")
