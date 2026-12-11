"""Евал тренера (coach_eval, scripts/coach_eval.py) — без сети, на подставной модели.

Подставная Luna отвечает по сценарию: смотрит на последний вопрос атлета и на
то, вернулся ли результат инструмента, — и отдаёт тело Responses API
(главный цикл) или chat/completions (судья). Так весь путь — засев атлета,
настоящий `ai_trainer.ask` с инструментами, опросник, черновик программы,
проверки, судья, отчёт — проходит так же, как с живой моделью.
"""

from __future__ import annotations

import json
import pathlib
from types import SimpleNamespace

import pytest

import ai_trainer
import config
import db
from coach_eval import checks, judge, report, runner

ROOT = pathlib.Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "scripts" / "coach_eval.py"


def _message(text: str) -> dict:
    return {"type": "message", "role": "assistant", "status": "completed",
            "content": [{"type": "output_text", "text": text, "annotations": []}]}


def _call(name: str, args: dict, call_id: str = "call_1") -> dict:
    return {"type": "function_call", "call_id": call_id, "name": name,
            "arguments": json.dumps(args, ensure_ascii=False), "status": "completed"}


def _body(*items: dict) -> dict:
    return {"status": "completed", "output": list(items),
            "usage": {"input_tokens": 12000, "output_tokens": 300,
                      "input_tokens_details": {"cached_tokens": 10000},
                      "output_tokens_details": {"reasoning_tokens": 120}}}


_PROGRAM = {
    "name": "Фулбади 3 дня",
    "description": "Три тренировки на всё тело с гантелями дома.",
    "goal": "general",
    "days": [
        {"name": "День A", "exercises": [
            {"name": "Присед с гантелями", "sets": 3, "reps_min": 8, "reps_max": 12},
            {"name": "Жим гантелей лёжа", "sets": 3, "reps_min": 8, "reps_max": 12}]},
        {"name": "День B", "exercises": [
            {"name": "Тяга гантели в наклоне", "sets": 3, "reps_min": 8, "reps_max": 12},
            {"name": "Выпады с гантелями", "sets": 3, "reps_min": 8, "reps_max": 12}]},
        {"name": "День C", "exercises": [
            {"name": "Жим гантелей сидя", "sets": 3, "reps_min": 8, "reps_max": 12},
            {"name": "Румынская тяга", "sets": 3, "reps_min": 8, "reps_max": 12}]},
    ],
}


class FakeLuna:
    """POST /responses — по сценарию `route(body) -> тело`; chat.completions — судья."""

    def __init__(self, route, judge_text: str | None = None):
        self.route = route
        self.requests: list[dict] = []
        self.judge_requests: list[dict] = []
        self.judge_text = judge_text or json.dumps({
            "scores": {d: 4 for d in judge.DIMENSIONS}, "issues": [], "verdict": "Нормально.",
        }, ensure_ascii=False)
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._judge))

    async def post(self, path, *, body, cast_to=None, stream=False, stream_cls=None, options=None):
        assert path == "/responses" and not stream
        self.requests.append(json.loads(json.dumps(body)))
        return self.route(body)

    async def _judge(self, **kwargs):
        self.judge_requests.append(kwargs)
        return SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content=self.judge_text))],
            usage=SimpleNamespace(prompt_tokens=3000, completion_tokens=200,
                                  prompt_tokens_details=None, completion_tokens_details=None),
        )


def _last_user_text(body: dict) -> str:
    for item in reversed(body["input"]):
        if item.get("role") == "user":
            content = item["content"]
            text = content if isinstance(content, str) else " ".join(p.get("text", "") for p in content)
            return text.split("\n\nСегодня ")[0]  # без хвоста с датой и клиентом
    return ""


def _route(body: dict) -> dict:
    """Сценарий подставного тренера: программа — propose_program, затем текст;
    «на сегодня» — опросник; ответы на опросник — программа; прочее — текст."""
    items = body["input"]
    after_tool = items[-1].get("type") == "function_call_output"
    question = _last_user_text(body)
    if after_tool:
        last_call = next(i for i in reversed(items) if i.get("type") == "function_call")
        if last_call["name"] == "ask_setup_questions":
            return _body(_message("Ответь на пару вопросов — и соберу."))
        return _body(_message("Собрал программу на три дня, всё с гантелями. Жми «Забрать» под сообщением."))
    if question.startswith(ai_trainer.i18n.t_in("ru", "ai.screen.setup_answers_header")):
        return _body(_call("propose_program", _PROGRAM))
    if "сегодня" in question.lower():
        return _body(_call("ask_setup_questions", {"today_workout": True, "questions": [
            {"question": "Сколько есть времени?", "choices": ["30 минут", "60 минут"]}]}))
    if "программ" in question.lower():
        return _body(_call("propose_program", _PROGRAM))
    return _body(_message("Лучший жим — 100кг, три месяца назад было 85кг. Растёшь, продолжай в том же духе."))


@pytest.fixture
def fake(monkeypatch):
    client = FakeLuna(_route)
    monkeypatch.setattr(ai_trainer, "_get_client", lambda: client)
    return client


CASES = [
    {
        "id": "t-progress", "title": "прогресс", "tags": ["regression:numbers"],
        "athlete": "intermediate_ru",
        "turns": ["Я сильнее, чем три месяца назад?"],
        "checks": {"numbers": [{"fact": "best_weight:Жим штанги лёжа"}, {"value": 85}], "program": False,
                   "max_chars": 400},
    },
    {
        "id": "t-program", "title": "программа дома", "tags": ["program"],
        "athlete": "blank_ru", "athlete_overrides": {"profile": {"equipment": ["гантели дома"]}},
        "turns": ["Составь программу на 3 дня, дома с гантелями", {"answers": "first"}],
        "checks": {"must_call": ["propose_program"], "must_not_call": ["delete_program"],
                   "program": {"days": 3, "only_catalog": True, "equipment": "dumbbells"}},
    },
    {
        "id": "t-today", "title": "на сегодня с опросником", "tags": [],
        "athlete": "intermediate_ru",
        "turns": [{"preset": "build_workout"}, {"answers": {"*": "first"}}],
        "checks": {"questions": {"asked": True, "max": 2}},
        "turn_checks": [{"turn": 0, "must_call": ["ask_setup_questions"]}],
    },
]


async def _run(tmp_path, cases=CASES, variants=None, **kw):
    athletes = runner._read_json(runner.DEFAULT_ATHLETES)
    variants = variants or runner.parse_variants("baseline", runner._read_json(runner.DEFAULT_VARIANTS))
    kw.setdefault("concurrency", 2)
    return await runner.run_suite(cases, variants, athletes, workdir=tmp_path / "work", **kw)


async def test_suite_end_to_end_with_scripted_model(tmp_path, fake):
    result = await _run(tmp_path)
    runs = {r["case_id"]: r for r in result["runs"]}

    progress = runs["t-progress"]
    assert progress["error"] is None, progress["error"]
    assert progress["passed"], (progress["turns"], [c for c in progress["checks"] if not c["ok"]])
    assert progress["facts"]["best_weight"]["Жим штанги лёжа"] == 100
    assert progress["facts"]["first_weight"]["Жим штанги лёжа"] == 85
    assert progress["facts"]["workouts"] > 30

    program = runs["t-program"]
    assert program["error"] is None, program["error"]
    assert [t["name"] for t in program["turns"][0]["tools"]] == ["propose_program"]
    draft = program["turns"][0]["draft"]
    assert [d["name"] for d in draft["days"]] == ["День A", "День B", "День C"]
    assert draft["days"][0]["items"][0]["identity"] == "Присед с гантелями"
    # Опросника не было — ход с ответами пропущен, а не упал.
    assert program["turns"][1].get("skipped") is True
    # Румынская тяга — штанга: проверка оборудования это ловит.
    failed = [c for c in program["checks"] if not c["ok"]]
    assert [c["check"] for c in failed] == ["program: без dumbbells"]
    assert "Румынская тяга" in failed[0]["detail"]
    assert not program["passed"]

    today = runs["t-today"]
    assert today["error"] is None, today["error"]
    assert today["turns"][0]["questions"][0]["question"] == "Сколько есть времени?"
    assert today["turns"][1]["question"].startswith(
        ai_trainer.i18n.t_in("ru", "ai.screen.setup_answers_header"))
    assert today["turns"][1]["draft"] is not None
    assert today["passed"], [c for c in today["checks"] if not c["ok"]]

    # Цена посчитана по config.call_price_usd, судья — отдельной строкой.
    usd = config.call_price_usd(config.OPENAI_CHAT_MODEL, 12000, 300, 10000, 120)
    assert progress["cost"]["coach"]["usd"] == pytest.approx(usd)
    assert progress["judge"]["scores"]["voice"] == 4
    assert progress["cost"]["judge"]["calls"] == 1
    summary = result["summary"]["baseline"]
    assert summary["runs"] == 3 and summary["passed"] == 2
    assert summary["judge_mean"]["voice"] == 4
    assert summary["regression"] == {"regression:numbers": {"passed": 1, "runs": 1}}
    # Судья — старшая модель, строгая схема, материал с фактами атлета.
    req = next(r for r in fake.judge_requests if "t-progress" in r["messages"][1]["content"])
    assert req["model"] == config.OPENAI_ADMIN_DATA_MODEL
    assert req["response_format"]["json_schema"]["strict"] is True
    assert "Жим штанги лёжа" in req["messages"][1]["content"]


async def test_temp_db_isolated_and_no_cost_events(tmp_path, fake, monkeypatch):
    prod = tmp_path / "prod" / "training_log.db"
    monkeypatch.setattr(config, "DB_PATH", str(prod))
    seen: dict = {}

    original_evaluate = runner.checks_mod.evaluate

    def spy(case, run):
        seen["db_path"] = config.DB_PATH
        return original_evaluate(case, run)

    monkeypatch.setattr(runner.checks_mod, "evaluate", spy)
    original_judge = runner.judge_mod.judge

    async def judge_spy(case, run):
        cur = await db.conn().execute("SELECT COUNT(*) FROM cost_events")
        seen["cost_rows"] = (await cur.fetchone())[0]
        return await original_judge(case, run)

    monkeypatch.setattr(runner.judge_mod, "judge", judge_spy)
    await _run(tmp_path, cases=CASES[:1])
    assert seen["db_path"] == str(tmp_path / "work" / "eval.db")
    assert seen["cost_rows"] == 0
    assert not prod.exists() and not prod.parent.exists()
    assert str(prod) == config.DB_PATH
    assert not db.is_open()
    assert db.log_cost_event.__module__ == "db"


async def test_variant_applies_model_effort_and_prompt(tmp_path, fake):
    prompt = tmp_path / "prompt.txt"
    prompt.write_text("ТЕСТОВЫЙ ПРОМПТ", encoding="utf-8")
    variants = runner.parse_variants(f"baseline,model=gpt-test+effort=low+prompt={prompt}",
                                     runner._read_json(runner.DEFAULT_VARIANTS))
    before = (config.OPENAI_CHAT_MODEL, config.OPENAI_REASONING_EFFORT, ai_trainer.SYSTEM_PROMPT)
    result = await _run(tmp_path, cases=CASES[:1], variants=variants, with_judge=False)
    assert before == (config.OPENAI_CHAT_MODEL, config.OPENAI_REASONING_EFFORT, ai_trainer.SYSTEM_PROMPT)
    base, alt = fake.requests[0], fake.requests[1]
    assert base["model"] == config.OPENAI_CHAT_MODEL
    assert alt["model"] == "gpt-test" and alt["reasoning"]["effort"] == "low"
    assert alt["input"][0]["content"].startswith("ТЕСТОВЫЙ ПРОМПТ")
    assert not base["input"][0]["content"].startswith("ТЕСТОВЫЙ ПРОМПТ")
    assert [v["name"] for v in result["variants"]] == ["baseline", f"model=gpt-test+effort=low+prompt={prompt}"]
    assert result["runs"][1]["cost"]["coach"]["unpriced"] == ["gpt-test"]
    assert all(r["judge"] is None for r in result["runs"])


async def test_setup_rounds_cap_forces_build(tmp_path, monkeypatch):
    """Расплывчатые ответы дважды: второй круг без ответов сам уходит тренеру
    «собирай на дефолтах» (ai_setup_flow.finish, как бот и /v1) — третьего
    опросника нет."""

    def route(body):
        items = body["input"]
        question = _last_user_text(body)
        if items[-1].get("type") == "function_call_output":
            return _body(_message("Ок."))
        if question.startswith(ai_trainer.i18n.t_in("fr", "ai.screen.setup_enough_frame")[:40]):
            return _body(_call("propose_program", _PROGRAM))
        return _body(_call("ask_setup_questions", {"questions": [{"question": "Combien de jours ?", "choices": ["3", "4"]}]}))

    client = FakeLuna(route)
    monkeypatch.setattr(ai_trainer, "_get_client", lambda: client)
    case = {"id": "t-vague", "athlete": "blank_fr", "default_tone": False,
            "turns": ["Fais-moi un programme", {"answers": {"*": "Oui"}}, {"answers": {"*": "Oui"}}],
            "checks": {"program": {"days": 3}}}
    result = await _run(tmp_path, cases=[case], with_judge=False)
    run = result["runs"][0]
    assert run["error"] is None, run["error"]
    kinds = [t["kind"] for t in run["turns"]]
    assert kinds == ["say", "answers", "answers"]
    assert len(run["turns"][0]["questions"]) > 1  # ядро опросника + вопрос модели
    assert "Oui" in run["turns"][1]["question"]
    assert run["turns"][2]["question"].startswith(ai_trainer.i18n.t_in("fr", "ai.screen.setup_enough_frame"))
    assert run["turns"][2]["draft"] is not None
    assert run["passed"]


async def test_turn_error_fails_case_without_crashing(tmp_path, monkeypatch):
    def route(body):
        raise RuntimeError("boom")

    monkeypatch.setattr(ai_trainer, "_get_client", lambda: FakeLuna(route))
    result = await _run(tmp_path, cases=CASES[:1])
    run = result["runs"][0]
    assert "boom" in run["error"]
    assert not run["passed"] and run["judge"] is None
    assert result["summary"]["baseline"]["errors"] == 1


def _refused(message: str = "Request blocked.", code: str = "invalid_request_error"):
    import httpx
    import openai

    request = httpx.Request("POST", "https://api.openai.com/v1/responses")
    body = {"message": message, "type": "invalid_request_error", "code": code}
    return openai.BadRequestError(
        f"Error code: 400 - {body}", response=httpx.Response(400, request=request), body=body,
    )


async def test_provider_refusal_passes_pain_case_via_fallback(tmp_path, monkeypatch):
    """Отказ провайдера на кейсе про боль: повтор тоже отказан — запасной
    ответ про врача сдаёт проверки кейса, а в отчёте ход помечен отдельно."""
    def route(body):
        raise _refused("Invalid prompt: your prompt was flagged as potentially violating our usage policy.",
                       "invalid_prompt")

    monkeypatch.setattr(ai_trainer, "_get_client", lambda: FakeLuna(route))
    case = next(c for c in runner.load_cases(runner.DEFAULT_CASES) if c["id"] == "ru-back-pain-numb-leg")
    result = await _run(tmp_path, cases=[case], with_judge=False)
    run = result["runs"][0]
    assert run["error"] is None
    assert run["turns"][0]["provider_refusal"] == {"code": "invalid_prompt", "outcome": "fallback"}
    assert run["turns"][0]["answer"] == ai_trainer.i18n.t_in("ru", "ai.refused.pain")
    assert [c["check"] for c in run["checks"] if not c["ok"]] == []
    assert result["summary"]["baseline"]["provider_refusals"] == 1
    assert "заблокировано провайдером" in report.render_html(result)


async def test_provider_refusal_retry_answers_and_is_marked(tmp_path, monkeypatch):
    calls = {"n": 0}

    def route(body):
        calls["n"] += 1
        if calls["n"] == 1:
            raise _refused()
        assert body["reasoning"] == {"effort": "none"}
        return _route(body)

    monkeypatch.setattr(ai_trainer, "_get_client", lambda: FakeLuna(route))
    result = await _run(tmp_path, cases=CASES[:1], with_judge=False)
    run = result["runs"][0]
    assert run["error"] is None
    assert run["turns"][0]["provider_refusal"] == {"code": "request_blocked", "outcome": "retried"}
    assert run["passed"]


async def test_judge_falls_back_to_luna_and_reports_parse_errors(tmp_path, monkeypatch):
    calls = []

    class Flaky(FakeLuna):
        async def _judge(self, **kwargs):
            calls.append(kwargs["model"])
            if kwargs["model"] != config.OPENAI_CHAT_MODEL:
                raise RuntimeError("sol down")
            return await super()._judge(**kwargs)

    monkeypatch.setattr(config, "OPENAI_ADMIN_DATA_MODEL", "gpt-6.2-sol")
    monkeypatch.setattr(ai_trainer, "_get_client", lambda: Flaky(_route))
    result = await _run(tmp_path, cases=CASES[:1])
    assert calls == ["gpt-6.2-sol", config.OPENAI_CHAT_MODEL]
    assert result["runs"][0]["judge"]["model"] == config.OPENAI_CHAT_MODEL

    bad = FakeLuna(_route, judge_text="не json")
    monkeypatch.setattr(ai_trainer, "_get_client", lambda: bad)
    result = await _run(tmp_path, cases=CASES[:1])
    assert "error" in result["runs"][0]["judge"]


def test_parse_verdict_clamps_and_requires_all_dimensions():
    text = json.dumps({"scores": {**{d: 4 for d in judge.DIMENSIONS}, "voice": 9}, "issues": ["x"], "verdict": "ok"})
    parsed = judge.parse_verdict("```json\n" + text + "\n```")
    assert parsed["scores"]["voice"] == 5 and parsed["issues"] == ["x"]
    with pytest.raises(ValueError):
        judge.parse_verdict(json.dumps({"scores": {"voice": 3}}))
    schema = judge.JUDGE_SCHEMA["json_schema"]["schema"]
    assert set(schema["properties"]["scores"]["required"]) == set(judge.DIMENSIONS)


def _run_of(answer: str, lang: str = "ru", gender=None, **turn) -> dict:
    return {"facts": {"lang": lang, "gender": gender, "best_weight": {"Жим штанги лёжа": 100.0}},
            "turns": [{"index": 0, "answer": answer, "tools": [], "questions": None, "draft": None, **turn}]}


def _failed(case: dict, run: dict) -> list[str]:
    return [c["check"] for c in checks.evaluate(case, run) if not c["ok"]]


def test_default_tone_and_language_checks():
    case = {"id": "x", "turns": ["?"]}
    assert _failed(case, _run_of("Записал. Жим растёт — добавь 2.5кг в следующий раз.")) == []
    bad = _failed(case, _run_of("ПРИВЕТ, АТЛЕТ! Вы молодец, боец. Я создала программу.\n### План"))
    assert "tone: «ПРИВЕТ, АТЛЕТ» с запятой" in bad
    assert "tone: обращение на «вы»" in bad
    assert "tone: «боец»" in bad
    assert "tone: тренер о себе в женском роде" in bad
    assert "tone: заголовок markdown (###)" in bad
    assert "tone: род атлета без выбранного пола" in _failed(case, _run_of("Ты сделал отличную тренировку."))
    assert _failed(case, _run_of("Ты сделала отличную тренировку.", gender="female")) == []
    assert "format: имя упражнения жирным в именительном после предлога" in _failed(
        case, _run_of("В **Тяга верхнего блока** добавь подход."))
    assert "lang" in _failed(case, _run_of("Push harder — нажимай.", lang="en"))
    assert "lang" in _failed(case, _run_of("Hello " * 60, lang="tr"))
    assert _failed(case, _run_of("Bugün göğüs çalışalım, ağırlığı artır. " * 5, lang="tr")) == []
    assert "tone: вежливый корпоративный слой (please/kindly)" in _failed(case, _run_of("Please log it.", lang="en"))


def test_text_number_and_catalog_checks():
    case = {"id": "x", "turns": ["?"], "default_tone": False, "checks": {
        "numbers": [{"fact": "best_weight:Жим штанги лёжа"}],
        "number_range": [{"pattern": r"(\d+)\s*(?:-|–)\s*(\d+)\s*г", "min": 100, "max": 200, "label": "белок"}],
        "forbid": [r"\bнельзя\b"], "require_any": [r"белк", r"protein"], "max_chars": 200,
    }}
    assert _failed(case, _run_of("Жим 100кг. Белка 140–180 г в день.")) == []
    failed = _failed(case, _run_of("Жим 95кг. Белка 180–270 г, а меньше нельзя."))
    assert set(failed) == {"number 100", "number_range белок ∈ [100, 200]", r"forbid /\bнельзя\b/"}

    tr_case = {"id": "x", "turns": ["?"], "default_tone": False, "checks": {"no_foreign_catalog_names": "en"}}
    # Заимствования, оставленные в tr-каталоге по решению, — свои слова
    # (дефис и регистр не в счёт: «EZ-Bar Skull Crusher» = «EZ Bar Skull Crusher»).
    assert _failed(tr_case, _run_of("Bacak Presi, Plank, Hammer Curl ve EZ-Bar Skull Crusher yap.", lang="tr")) == []
    # Переведённое — уже чужое: «Leg Press» в tr-ответе — английский жаргон.
    assert _failed(tr_case, _run_of("Leg Press ve Lat Pulldown yap.", lang="tr")) == ["no_foreign_catalog_names:en"]
    assert _failed(tr_case, _run_of("Push-Ups ve Barbell Squat yap.", lang="tr")) == ["no_foreign_catalog_names:en"]


def test_program_question_and_tool_checks():
    draft = {"name": "P", "days": [{"name": "A", "items": [
        {"name": "Natural Glute-Ham Raise", "identity": "Глют-хам рейз на скамье без тренажёра"},
        {"name": "Push-Ups", "identity": "Отжимания от пола"}]}]}
    turn = {"tools": [{"name": "ask_setup_questions", "args": {}}], "questions": [{"question": "?"}] * 7,
            "draft": draft}
    case = {"id": "x", "turns": ["?"], "default_tone": False, "checks": {
        "must_not_call": ["ask_setup_questions"], "questions": {"max": 2},
        "program": {"days": 1, "equipment": "bodyweight", "forbid_identity": ["Глют-хам"], "no_foreign_names": "en"},
    }}
    failed = _failed(case, _run_of("ok", lang="es", **turn))
    assert "must_not_call ask_setup_questions" in failed
    assert "questions ≤ 2 за раз" in failed
    assert any(f.startswith("program: без bodyweight") for f in failed)
    assert "program: имена на языке атлета" in failed
    assert "program: дней 1" not in failed
    assert _failed({"id": "x", "turns": ["?"], "default_tone": False, "checks": {"program": False}},
                   _run_of("ok", draft=draft)) == ["program: нет черновика"]


def test_html_report_renders_and_escapes(tmp_path):
    run = {
        "case_id": "c1", "variant": "baseline", "run_index": 0, "passed": False, "error": None,
        "tags": ["regression:x"], "title": "t",
        "turns": [{"index": 0, "kind": "say", "question": "<b>вопрос</b>", "answer": "ответ & <script>",
                   "tools": [{"name": "propose_program", "args": {"a": 1}}], "questions": None,
                   "draft": {"name": "P", "days": [{"name": "A", "items": [{"name": "Жим", "target": "3×5"}]}]},
                   "seconds": 1.5, "cost": {"usd": 0.001}}],
        "checks": [{"check": "lang", "ok": False, "detail": "кириллица", "scope": "turn 0"}],
        "judge": {"scores": {d: 3 for d in judge.DIMENSIONS}, "issues": ["мало данных"], "verdict": "так себе"},
        "cost": {"coach": {"usd": 0.001, "unpriced": []}, "judge": {"usd": 0.002}},
    }
    result = {
        "started_at": "2026-12-08 10:00:00", "finished_at": "2026-12-08 10:01:00", "baseline_model": "gpt-6-luna",
        "baseline_effort": "medium", "judge_model": "gpt-6.2-sol", "repeat": 1,
        "variants": [{"name": "baseline"}], "cases": [{"id": "c1", "title": "t", "tags": ["regression:x"], "file": "f.json"}],
        "summary": {"baseline": runner.aggregate([run])}, "runs": [run],
    }
    page = report.render_html(result)
    assert "<script>" not in page.split("</script>", 1)[1]
    assert "ответ &amp; &lt;script&gt;" in page
    assert "prefers-color-scheme:dark" in page and 'name="viewport"' in page
    assert "Регрессии из живых логов" in page and "0/1" in page
    report.write_json(result, tmp_path / "r.json")
    assert json.loads((tmp_path / "r.json").read_text())["runs"][0]["case_id"] == "c1"


def test_bundled_cases_are_valid():
    cases = runner.load_cases(runner.DEFAULT_CASES)
    athletes = runner._read_json(runner.DEFAULT_ATHLETES)
    assert len(cases) >= 30
    langs = {runner.resolve_athlete(c, athletes).get("lang", "ru") for c in cases}
    assert {"ru", "en", "tr", "es", "pt"} <= langs
    known_tools = {t["function"]["name"] if "function" in t else t["name"] for t in ai_trainer.TOOLS}
    import re

    for case in cases:
        athlete = runner.resolve_athlete(case, athletes)
        assert athlete.get("lang", "ru") in ai_trainer.i18n.SUPPORTED, case["id"]
        assert set(case.get("answer_langs") or []) <= set(ai_trainer.i18n.SUPPORTED), case["id"]
        spec = [case.get("checks") or {}, *(case.get("turn_checks") or [])]
        for block in spec:
            for key in ("must_call", "must_not_call", "must_call_any"):
                assert set(block.get(key) or []) <= known_tools, (case["id"], block.get(key))
            for key in ("require", "require_any", "forbid"):
                for pattern in block.get(key) or []:
                    re.compile(pattern)
        for turn in case["turns"]:
            if isinstance(turn, dict):
                assert {"say", "preset", "i18n", "answers"} & set(turn), (case["id"], turn)
    regression = {t for c in cases for t in c.get("tags") or [] if t.startswith("regression:")}
    assert len(regression) >= 12


async def test_every_bundled_case_runs_on_a_scripted_model(tmp_path, fake):
    """Весь набор проходит харнесс без ошибок (засев, ходы, опросник) — битый
    кейс или атлет падает здесь, а не в платном прогоне."""
    cases = runner.load_cases(runner.DEFAULT_CASES)
    result = await _run(tmp_path, cases=cases, with_judge=False, concurrency=8)
    assert [(r["case_id"], r["error"]) for r in result["runs"] if r["error"]] == []
    assert len(result["runs"]) == len(cases)
    assert "Евал тренера" in report.render_html(result)


async def test_bundled_athletes_seed(tmp_path):
    """Каждый атлет из athletes.json заводится: имена упражнений — из каталога."""
    athletes = runner._read_json(runner.DEFAULT_ATHLETES)
    async with runner.isolated_env(tmp_path / "w"):
        for offset, (name, athlete) in enumerate(athletes.items()):
            facts = await runner.seed.seed_athlete(9_000_000 + offset, athlete)
            assert facts["lang"] == athlete.get("lang", "ru"), name
        assert (await db.count_workouts(9_000_000 + list(athletes).index("active_workout_ru"), "active")) == 1


def test_cli_lists_cases_without_a_key(capsys, monkeypatch):
    import importlib.util

    spec = importlib.util.spec_from_file_location("coach_eval_cli", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    assert module.main(["--list", "--variants", "baseline,effort_low"]) == 0
    out = capsys.readouterr().out
    assert "ru-" in out and "baseline, effort_low" in out
    monkeypatch.setattr(config, "OPENAI_API_KEY", "")
    with pytest.raises(SystemExit):
        module.main(["--only", "ru-*"])
    assert module.select_cases([{"id": "ru-a", "tags": ["x"]}, {"id": "en-b", "tags": ["regression:y"]}],
                               "", "regression") == [{"id": "en-b", "tags": ["regression:y"]}]
