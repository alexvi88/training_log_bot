"""Сайт, пятая часть: страницы фич (`/features`, `/features/<слаг>`) и гайды
по классическим сплитам (`/guides/<сплит>`) — seo_features.py.

Что держит тест: страницы есть на всех языках, ключи — во всех восьми
каталогах, числа потолков — из config, про фото — ровно то, что пишет
/privacy, таблицы сплитов — из каталога бота, хабы и подвал ведут на новые
страницы, а наружу не уходят ни имена моделей, ни число атлетов в сравнении.
"""

import json
import re
from pathlib import Path

import httpx
import pytest

import config
import i18n
import mcp_server
import seed_data
import seo_catalog
import seo_features
import seo_pages
import seo_plans

HOST = "https://training-log.example.com"
_LOCALES = Path(__file__).resolve().parent.parent / "locales"
_CYRILLIC = re.compile(r"[А-Яа-яЁё]")
_PREFIXES = ("seo.feature.", "seo.guide.split_")


@pytest.fixture(autouse=True)
def public_url(monkeypatch, tmp_path):
    import seo_static

    monkeypatch.setattr(config, "MCP_PUBLIC_URL", HOST)
    monkeypatch.setattr(config, "PUBLIC_BASE_URL", "")
    monkeypatch.setattr(config, "SITE_BASE_URL", "")
    monkeypatch.setattr(config, "APP_STORE_URL", "")
    monkeypatch.setattr(seo_static, "OG_CACHE_DIR", str(tmp_path / "og"))


def _main(html: str) -> str:
    return html.split("<main", 1)[1].split("<footer", 1)[0]


def _text(html: str) -> str:
    main = re.sub(r"<script.*?</script>", " ", _main(html), flags=re.S)
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", main))


def _pages(kind: str) -> list:
    return [p for p in seo_pages.pages() if p.kind == kind]


# ---------- состав и адреса ----------


def test_feature_and_split_guide_pages_are_registered():
    assert [p.arg for p in _pages("feature")] == [slug for slug, *_r in seo_features.FEATURES]
    assert len(_pages("features")) == 1 and seo_pages.url_for(seo_pages.Page("features"), "en") == "/en/features"
    assert seo_pages.url_for(seo_pages.Page("feature", "physique-check"), "pt-PT") == "/pt-pt/features/physique-check"
    assert [p.arg for p in _pages("split_guide")] == list(seo_features.SPLIT_GUIDES)
    assert seo_pages.url_for(seo_pages.Page("split_guide", "push-pull-legs"), "ru") == "/ru/guides/push-pull-legs"
    # Гайды по сплитам не пересекаются адресами с обычными гайдами.
    import seo_library

    assert not set(seo_features.SPLIT_GUIDES) & set(seo_library.GUIDES)
    # Уже существующие страницы фич не дублируются новыми.
    assert not {slug for slug, *_r in seo_features.FEATURES} & set(seo_pages.FEATURES)


def test_every_feature_page_has_its_own_short_bot_block():
    blocks = [seo_pages.Page("feature", slug).block for slug, *_r in seo_features.FEATURES]
    assert len(set(blocks)) == len(blocks)
    for block in blocks + [seo_pages.Page("features").block, seo_pages.Page("split_guide", "bro-split").block]:
        assert block in seo_pages._KNOWN_BLOCKS
        assert len(f"t.me/{config.BOT_USERNAME}?start={seo_pages.bot_payload(block, 'g')}") <= 48, block


async def test_new_pages_answer_200_in_every_language_without_foreign_script():
    pages = _pages("features") + _pages("feature") + _pages("split_guide")
    transport = httpx.ASGITransport(app=mcp_server.build_app())
    async with httpx.AsyncClient(transport=transport, base_url=HOST) as client:
        for page in pages:
            for lang in seo_pages.LANGS:
                resp = await client.get(seo_pages.url_for(page, lang))
                assert resp.status_code == 200, (page, lang)
                if lang != "ru":
                    rest = resp.text.replace("Русский", "")
                    assert not _CYRILLIC.search(rest), (page, lang, _CYRILLIC.findall(rest)[:10])


# ---------- каталоги ----------


def _catalog(lang: str) -> dict:
    with (_LOCALES / f"{lang}.json").open(encoding="utf-8") as f:
        return json.load(f)


def test_keys_are_in_all_eight_catalogs_with_the_same_placeholders():
    en = {k: v for k, v in _catalog("en").items() if k.startswith(_PREFIXES)}
    assert len(en) > 250
    for lang in seo_pages.LANGS:
        own = {k: v for k, v in _catalog(lang).items() if k.startswith(_PREFIXES)}
        assert set(own) == set(en), (lang, sorted(set(en) ^ set(own))[:5])
        for key, value in own.items():
            assert set(re.findall(r"\{(\w+)", value)) == set(re.findall(r"\{(\w+)", en[key])), (lang, key)


def test_no_model_vendor_and_no_removed_features_on_the_pages():
    pages = _pages("features") + _pages("feature") + _pages("split_guide")
    for page in pages:
        for lang in ("ru", "en"):
            text = _text(seo_pages.render(page, lang))
            for word in ("OpenAI", "GPT-6", "Luna", "Grok", "Novita"):
                assert word not in text, (page, lang, word)
            assert "/food" not in seo_pages.render(page, lang)


# ---------- факты из кода ----------


def test_limits_come_from_config(monkeypatch):
    monkeypatch.setattr(config, "AI_PHYSIQUE_DAILY_LIMIT", 7)
    monkeypatch.setattr(config, "AI_FUTURE_DAILY_LIMIT", 9)
    monkeypatch.setattr(config, "IMPORT_UNDO_DAYS", 45)
    physique = _text(seo_pages.render(seo_pages.Page("feature", "physique-check"), "en"))
    future = _text(seo_pages.render(seo_pages.Page("feature", "body-forecast"), "en"))
    imports = _text(seo_pages.render(seo_pages.Page("feature", "workout-import"), "en"))
    assert "Up to 7 checks a day" in physique
    assert "Up to 9 pictures a day" in future
    assert "within 45 days" in imports


@pytest.mark.parametrize("lang", ["ru", "en"])
def test_photo_pages_say_what_the_privacy_policy_says(lang):
    """«Оценка формы» и «Ты через год»: фото на сервере не хранится — так же
    пишет /privacy (legal/privacy.<язык>.html)."""
    privacy = (Path(__file__).resolve().parent.parent / "legal" / f"privacy.{lang}.html").read_text(encoding="utf-8")
    needles = {
        "en": ({"physique-check": "isn't stored on the server", "body-forecast": "aren't stored on the server"},
               ("The photo itself is not stored on the server", "stores neither the photo nor the image")),
        "ru": ({"physique-check": "на сервере не хранится", "body-forecast": "на сервере не хранятся"},
               ("Само фото на сервере не хранится", "Ни фото, ни нарисованную по нему картинку сервис не хранит")),
    }
    page_needles, policy_needles = needles[lang]
    for needle in policy_needles:
        assert needle in privacy, needle
    for slug, needle in page_needles.items():
        html = seo_pages.render(seo_pages.Page("feature", slug), lang)
        assert needle in _text(html), (slug, needle)
        assert f'href="/privacy?lang={lang}"' in html


def test_standing_page_never_names_the_athlete_threshold():
    for lang in ("ru", "en"):
        text = _text(seo_pages.render(seo_pages.Page("feature", "gym-standing"), lang))
        for n in {config.STANDING_MIN_ATHLETES, 200}:
            assert not re.search(rf"(?<![\d%–-]){n}(?![\d%])", text), (lang, n)


def test_rank_ladder_is_the_bots_one():
    import analytics

    html = seo_pages.render(seo_pages.Page("feature", "achievements"), "en")
    for rank in analytics.RANKS:
        assert i18n.t_in("en", f"rank.{rank.level}.name", gender="other") in html
    assert f"There are {len(__import__('achievements').CATALOG)} badges" in _text(html)


def test_feature_screenshots_are_existing_public_files():
    for slug in ("physique-check", "body-forecast"):
        for lang in seo_pages.LANGS:
            for src in seo_features.page_images(seo_pages.Page("feature", slug), lang):
                assert src.startswith("/v1/media/whats-new/")
                name = src.rsplit("/", 1)[1]
                assert (Path(__file__).resolve().parent.parent / "media" / "whats_new" / name).is_file(), name


# ---------- гайды по сплитам ----------


def _catalog_days() -> set:
    days = set()
    for program in seed_data.WORKOUT_PROGRAMS:
        for _name, exs in program["days"]:
            days.update(exs)
    for template in seo_catalog.SITE_TEMPLATES.values():
        for day in template:
            days.update(day)
    return days


def test_split_guides_show_catalog_exercises_and_schemes():
    known = _catalog_days()
    for slug in seo_features.SPLIT_GUIDES:
        days = seo_features.split_days(slug)
        week = seo_features.SPLIT_GUIDES[slug][2]
        assert {c for c in week if c is not None} == set(range(len(days))), slug
        for lang in ("ru", "en"):
            html = seo_pages.render(seo_pages.Page("split_guide", slug), lang)
            for day in days:
                for identity, scheme in day:
                    # Ни одного придуманного числа: пара «упражнение — схема» есть в каталоге.
                    assert (identity, scheme) in known, (slug, identity, scheme)
                    assert seo_pages._e(seed_data.localized_exercise_name(identity, lang)) in html
                    assert seo_pages._e(seed_data.localized_target(scheme, lang)) in html
            assert i18n.t_in(lang, "seo.split.volume.h") in html
            program = seo_features._SPLIT_PROGRAM[slug]
            assert f'href="{seo_pages.url_for(seo_pages.Page("program", program), lang)}"' in html
            badge = i18n.t_in(lang, "seo.split.badge.template")
            assert (f"<em class=badge>{badge}</em>" in html) == seo_features.is_template(slug), slug


def test_split_guide_program_sources_match_the_catalog():
    for slug, (_gid, source, _week) in seo_features.SPLIT_GUIDES.items():
        if source[0] == "program":
            assert seo_features.split_days(slug) == seo_plans.days_of(source)
            assert seo_features._SPLIT_PROGRAM[slug] == source[1]


def test_split_volume_is_the_bot_rule():
    # Фулбади на 3 дня: каждый день в неделе по разу — сумма объёма трёх дней.
    days = seo_features.split_days("full-body-3-day")
    expected = {url: sum(seo_plans.session_volume(d)[url] for d in days) for url in seo_plans.VOLUME_MUSCLES}
    assert seo_features.split_volume("full-body-3-day") == pytest.approx(expected)


def test_split_guides_are_long_enough():
    """Своего текста — не меньше ~200 слов, а со всей страницей (неделя, дни,
    объём из каталога) — не меньше 450: страница не тонкая."""
    for slug in seo_features.SPLIT_GUIDES:
        for lang in ("ru", "en"):
            prose = len(seo_features.split_text(slug, lang).split())
            page = len(_text(seo_pages.render(seo_pages.Page("split_guide", slug), lang)).split())
            assert 180 <= prose <= 1200 and page >= 450, (slug, lang, prose, page)
    for slug, *_r in seo_features.FEATURES:
        for lang in ("ru", "en"):
            page = len(_text(seo_pages.render(seo_pages.Page("feature", slug), lang)).split())
            assert page >= 350, (slug, lang, page)


# ---------- хабы и ссылки ----------


def test_hubs_footer_and_guides_link_the_new_pages():
    for lang in ("ru", "en"):
        hub = seo_pages.render(seo_pages.Page("features"), lang)
        for slug, *_r in seo_features.FEATURES:
            assert f'href="{seo_pages.url_for(seo_pages.Page("feature", slug), lang)}"' in hub
        for kind in seo_features.EXISTING:
            assert f'href="{seo_pages.url_for(seo_pages.Page(kind), lang)}"' in hub
        tool = seo_pages.render(seo_pages.Page("tool", "1rm"), lang)
        footer = tool.split("<footer", 1)[1]
        assert f'href="{seo_pages.url_for(seo_pages.Page("features"), lang)}"' in footer
        guides = seo_pages.render(seo_pages.Page("guides"), lang)
        for slug in seo_features.SPLIT_GUIDES:
            assert f'href="{seo_pages.url_for(seo_pages.Page("split_guide", slug), lang)}"' in guides


def test_home_shows_future_and_physique_right_under_the_hero():
    """«Ты через год» и «Оценка формы» — на главной сразу под шапкой, со
    ссылкой на свою страницу и скрином; главная не обещает «в Telegram»
    заголовком: главная кнопка — приложение."""
    for lang in seo_pages.LANGS:
        home = seo_pages.render(seo_pages.Page("home"), lang)
        main = _main(home)
        block = main.split("</h1>", 1)[1]
        for fid, slug in (("future", "body-forecast"), ("physique", "physique-check")):
            assert f'href="{seo_pages.url_for(seo_pages.Page("feature", slug), lang)}"' in block, (lang, slug)
            assert seo_features.screen_url(fid, lang) in block
            assert block.index(i18n.t_in(lang, f"seo.home.b.{fid}.h")) < block.index("class=bento-rest")
        title = i18n.t_in(lang, "seo.home.title")
        assert "Telegram" not in title and len(title) <= 70, (lang, title)


def test_feature_pages_carry_faq_and_app_json_ld():
    for page in _pages("feature"):
        for lang in ("ru", "en"):
            blocks = [json.loads(raw) for raw in re.findall(r'<script type="application/ld\+json">(.*?)</script>',
                                                             seo_pages.render(page, lang), re.S)]
            types = {b["@type"] for b in blocks}
            assert {"BreadcrumbList", "WebPage", "FAQPage"} <= types, (page, types)
            faq = next(b for b in blocks if b["@type"] == "FAQPage")
            assert len(faq["mainEntity"]) == seo_features.FAQ_COUNT
            crumbs = next(b for b in blocks if b["@type"] == "BreadcrumbList")
            assert crumbs["itemListElement"][1]["item"].endswith(seo_pages.url_for(seo_pages.Page("features"), lang))
