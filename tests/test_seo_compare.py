"""Сравнения с приложениями (seo_compare.py): /vs/<приложение> группами с
колонкой «Победитель», цены /compare/pricing, «Как я сравниваю» на /compare.

Держит честность данных: у каждого соперника есть источники, наша колонка
берёт числа из config и каталога, а где у нас «Нет» (часы, калькулятор
блинов) — строку не выигрываем мы. И полноту текстов: каждый ключ, который
зовут страницы, есть во всех восьми каталогах.
"""

import json
import re
from pathlib import Path

import httpx
import pytest

import config
import i18n
import mcp_server
import seo_compare
import seo_pages
import seo_static
import site_numbers
from seo_pages import Page

HOST = "https://training-log.example.com"
NEW_RIVALS = ("lyfta", "alpha-progression", "boostcamp", "symmetry")


@pytest.fixture(autouse=True)
def public_url(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "MCP_PUBLIC_URL", HOST)
    monkeypatch.setattr(config, "PUBLIC_BASE_URL", "")
    monkeypatch.setattr(config, "SITE_BASE_URL", "")
    monkeypatch.setattr(config, "APP_STORE_URL", "")
    monkeypatch.setattr(seo_static, "OG_CACHE_DIR", str(tmp_path / "og"))
    seo_static._og_memory.clear()
    site_numbers.reset()
    yield
    site_numbers.reset()


async def _get_many(paths):
    transport = httpx.ASGITransport(app=mcp_server.build_app())
    async with httpx.AsyncClient(transport=transport, base_url=HOST) as client:
        return {p: await client.get(p) for p in paths}


def _keys_used() -> set[str]:
    """Все ключи, которые зовут страницы сравнений, кроме уже живших до них."""
    keys = {"seo.vs.tldr.h", "seo.vs.col.winner", "seo.vs.pick.us_h", "seo.vs.pick.rival_h", "seo.vs.pick.note",
            "seo.vs.method_link", "seo.vs.asof", "seo.vs.us.best",
            "seo.vs.row.best", "seo.faq.vs_method.q", "seo.faq.vs_method.a_html"}
    keys |= {f"seo.vs.win.{w}" for w in ("tie", "you")}
    keys |= {f"seo.vs.cell.{c}" for c in seo_compare.SHARED}
    keys |= {f"seo.vs.group.{g}" for g, _rows in seo_compare.GROUPS}
    for row in seo_compare.ROWS:
        keys |= {f"seo.vs.row.{row}", f"seo.vs.us.{row}_html"}
    for rival in seo_pages.COMPETITORS:
        keys |= set(seo_compare.rival_keys(rival))
        keys |= {f"seo.vs.{rival}.{k}" for k in ("name", "short", "card", "title", "description", "h1", "lead",
                                                  "pick_us_html", "pick_rival_html", "free_html",
                                                  "price_html")}
        if rival not in seo_pages.IMPORT_SOURCES:
            keys.add(f"seo.vs.{rival}.move_html")
    for rival in seo_pages.ALTERNATIVES:
        keys |= {f"seo.alt.{rival}.{k}" for k in ("short", "card", "title", "description", "h1", "lead", "why_html",
                                                   "move_html")}
    for app in ("lyfta", "alpha-progression", "symmetry"):
        keys |= {f"seo.alt.app.{app}.{k}" for k in ("name", "price_html", "what_html", "fit_html")}
    keys |= {f"seo.pricing.{k}" for k in ("title", "description", "h1", "lead", "card", "notes.h", "notes_html")}
    keys |= {f"seo.pricing.col.{c}" for c in ("app", "month", "year", "year_month", "life", "free")}
    keys |= {"seo.compare.method.h", "seo.compare.method.p1_html", "seo.compare.method.p2_html"}
    for w in seo_compare.WINNERS:
        keys |= {f"seo.compare.method.win.{w}", f"seo.compare.method.win.{w}.h"}
    return keys


@pytest.mark.parametrize("lang", seo_pages.LANGS)
def test_every_compare_key_is_in_every_catalog(lang):
    with (Path(__file__).resolve().parent.parent / "locales" / f"{lang}.json").open(encoding="utf-8") as f:
        catalog = json.load(f)
    missing = sorted(k for k in _keys_used() if not catalog.get(k, "").strip())
    assert not missing, missing


def test_every_rival_has_cells_prices_and_sources():
    assert set(seo_compare.CELLS) == set(seo_pages.COMPETITORS) == set(seo_pages.ALTERNATIVES)
    assert set(seo_compare.FREE_TIER) == set(seo_compare.PRICES) == set(seo_pages.COMPETITORS)
    for rival, cells in seo_compare.CELLS.items():
        assert seo_pages._VS_SOURCES[rival], rival
        assert all(u.startswith("https://") for u in seo_pages._VS_SOURCES[rival])
        # Строка без победителя или с чужим токеном — опечатка в данных.
        for row, value in cells.items():
            assert row in seo_compare.ROWS, (rival, row)
            winner, token = value if isinstance(value, tuple) else (value, None)
            assert winner in seo_compare.WINNERS, (rival, row)
            assert token is None or token in seo_compare.SHARED, (rival, row)
        assert {"free", "price", "platforms"} <= set(cells), rival
    for rival in NEW_RIVALS:
        assert f"https://www.hevyapp.com/compare/{rival}/" in seo_pages._VS_SOURCES[rival]


def test_we_never_win_a_row_we_do_not_have():
    """У нас нет часов и калькулятора блинов — эти строки не наши ни у кого."""
    for lang in ("ru", "en"):
        assert i18n.t_in(lang, "seo.vs.us.watch_html") in ("Нет", "No")
        assert i18n.t_in(lang, "seo.vs.us.plates_html").startswith(("Нет", "No"))
    for rival in seo_pages.COMPETITORS:
        for row in ("watch", "plates"):
            found = seo_compare.cell(rival, row)
            assert found is None or found[0] != "us", (rival, row)


def test_rival_price_cells_match_the_price_table():
    def money(v: float) -> str:
        return ("%.2f" % v).rstrip("0").rstrip(".")

    for rival, (month, year, life) in seo_compare.PRICES.items():
        text = i18n.t_in("en", f"seo.vs.{rival}.price_html")
        for value in (month, year, life):
            if value is not None:
                assert f"${money(value)}" in text, (rival, value, text)
        if life is None:
            assert "lifetime" not in text, rival


async def test_vs_pages_have_picks_groups_winners_sources_and_faq():
    paths = [seo_pages.url_for(Page("vs", r), lang) for r in seo_pages.COMPETITORS for lang in ("ru", "en")]
    responses = await _get_many(paths)
    for rival in seo_pages.COMPETITORS:
        for lang in ("ru", "en"):
            resp = responses[seo_pages.url_for(Page("vs", rival), lang)]
            assert resp.status_code == 200
            html = resp.text
            def t(key: str, lang: str = lang, **kw) -> str:
                return i18n.t_in(lang, key, **kw)

            score = seo_compare.tally(rival)
            assert sum(score.values()) == len(re.findall(r'<td class="win ', html))
            # Сверху — «Выбирай меня, если» / «Бери <соперник>, если», до таблиц;
            # счёта по строкам и чужих оценок в сторах в этой шапке нет.
            picks = html.split("<section class='reveal vs-pick'>", 1)[1].split("</section>", 1)[0]
            assert t(f"seo.vs.{rival}.pick_us_html") in picks and t(f"seo.vs.{rival}.pick_rival_html") in picks
            assert t("seo.vs.pick.rival_h", name=t(f"seo.vs.{rival}.name")) in picks.replace("&#x27;", "'")
            assert html.index("<section class='reveal vs-pick'>") < html.index("<section class='reveal vs-group'>")
            assert t(f"seo.vs.{rival}.ratings_html") not in picks
            assert html.count("<th>" + t("seo.vs.col.winner") + "</th>") >= 4
            assert seo_compare.method_url(lang) in html
            assert seo_pages.url_for(Page("pricing"), lang) in html
            for url in seo_pages._VS_SOURCES[rival]:
                assert url in html, (rival, url)
            ld = [json.loads(raw) for raw in re.findall(r'<script type="application/ld\+json">(.*?)</script>', html, re.S)]
            faq = next(b for b in ld if b["@type"] == "FAQPage")
            assert any(t("seo.faq.vs_method.q") == q["name"] for q in faq["mainEntity"])
            # Наши числа — из config и каталога, а не литералами.
            table = html.split("vs-group", 1)[1]
            for number in (config.AI_QUESTION_DAILY_LIMIT, config.MAX_VIDEO_SECONDS, seo_compare.catalog_size(),
                           config.IMPORT_UNDO_DAYS):
                assert f"{number} " in table, (rival, number)


async def test_pricing_page_lists_every_rival_and_is_linked_from_the_hub():
    paths = [seo_pages.url_for(Page("pricing"), lang) for lang in seo_pages.LANGS] + ["/en/compare", "/ru/compare"]
    responses = await _get_many(paths)
    for lang in seo_pages.LANGS:
        html = responses[seo_pages.url_for(Page("pricing"), lang)].text
        for rival, (month, _y, _l) in seo_compare.PRICES.items():
            assert seo_pages.url_for(Page("vs", rival), lang) in html
            assert seo_compare.usd(lang, month) in html, (lang, rival)
    en_hub = responses["/en/compare"].text
    assert "id=method" in en_hub and seo_pages.url_for(Page("pricing"), "en") in en_hub
    for rival in NEW_RIVALS:
        assert seo_pages.url_for(Page("vs", rival), "en") in en_hub
        assert seo_pages.url_for(Page("alternatives", rival), "en") in en_hub


async def test_old_and_new_compare_urls_answer_and_new_ones_are_in_the_sitemap():
    old = ["/ru/vs/hevy", "/en/vs/strong", "/ru/vs/fitbod", "/en/vs/jefit", "/ru/alternatives/hevy",
           "/en/compare/hevy-vs-strong", "/de/vs/hevy"]
    new = [seo_pages.url_for(Page(kind, r), lang) for kind in ("vs", "alternatives") for r in NEW_RIVALS
           for lang in seo_pages.LANGS] + [seo_pages.url_for(Page("pricing"), lang) for lang in seo_pages.LANGS]
    responses = await _get_many(old + new + ["/sitemap.xml"])
    for path in old + new:
        assert responses[path].status_code == 200, path
    sitemap = responses["/sitemap.xml"].text
    for rival in NEW_RIVALS:
        assert f"<loc>{HOST}/en/vs/{rival}</loc>" in sitemap
        assert f"<loc>{HOST}/ru/alternatives/{rival}</loc>" in sitemap
    assert f"<loc>{HOST}/ru/compare/pricing</loc>" in sitemap


def test_usd_follows_the_language():
    assert seo_compare.usd("en", 2.99) == "$2.99"
    assert seo_compare.usd("de", 2.99) == "2,99 $"
    assert seo_compare.usd("pt", 49.0) == "US$ 49,00"
    assert seo_compare.usd("ru", 0) == "$0"
