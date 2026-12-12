"""Прогон кейсов через настоящий `ai_trainer.ask` во временной базе.

Порядок: `isolated_env` переводит config.DB_PATH (и прочие пути с записью) во
временный каталог, поднимает там свежую базу (`db.init_db`) и перехватывает
`db.log_cost_event` — цена каждого платного вызова считается по
`config.call_price_usd`, но в cost_events не пишется (прогон разработчика, а
не расход атлетов). Дальше на каждый вариант (`apply_variant`: модель,
глубина, промпт) кейсы идут параллельно до `concurrency`, каждый — своим
свежим атлетом; после варианта, уже на базовых настройках, — судья.
"""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import copy
import itertools
import json
import os
import pathlib
import statistics
import tempfile
import time
from typing import Any, Optional

import ai_setup_flow
import ai_trainer
import config
import db
import i18n
from coach_eval import checks as checks_mod
from coach_eval import judge as judge_mod
from coach_eval import seed

PACKAGE_DIR = pathlib.Path(__file__).resolve().parent
REPO_ROOT = PACKAGE_DIR.parent
DEFAULT_CASES = PACKAGE_DIR / "cases"
DEFAULT_ATHLETES = PACKAGE_DIR / "athletes.json"
DEFAULT_VARIANTS = PACKAGE_DIR / "variants.json"

# Пути, куда бот пишет, — все во временный каталог (база, FSM, медиа).
_ISOLATED_PATHS = {
    "DB_PATH": "eval.db",
    "FSM_STORAGE_PATH": "fsm_storage.json",
    "EXERCISE_PHOTO_DIR": "media/exercise_photos",
    "AI_CHAT_MEDIA_DIR": "media/ai_chat",
    "SUPPORT_MEDIA_DIR": "media/support",
}

_FIRST_TELEGRAM_ID = 7_100_000_000


# ---------- загрузка кейсов, атлетов, вариантов ----------

def _read_json(path: pathlib.Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def load_cases(path: pathlib.Path) -> list[dict[str, Any]]:
    """Кейсы из файла или каталога (*.json по алфавиту). Файл — список кейсов
    или {"cases": [...]}. id обязан быть уникальным."""
    files = sorted(path.glob("*.json")) if path.is_dir() else [path]
    cases: list[dict[str, Any]] = []
    for file in files:
        data = _read_json(file)
        items = data.get("cases") if isinstance(data, dict) else data
        if not isinstance(items, list):
            raise SystemExit(f"{file}: нужен список кейсов")
        for case in items:
            if not isinstance(case, dict) or not case.get("id") or not case.get("turns"):
                raise SystemExit(f"{file}: у кейса нужны id и turns: {str(case)[:120]}")
            cases.append({**case, "_file": file.name})
    seen: set[str] = set()
    for case in cases:
        if case["id"] in seen:
            raise SystemExit(f"повтор id кейса: {case['id']}")
        seen.add(case["id"])
    return cases


def _deep_merge(base: dict[str, Any], extra: dict[str, Any]) -> dict[str, Any]:
    out = copy.deepcopy(base)
    for key, value in extra.items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = _deep_merge(out[key], value)
        else:
            out[key] = copy.deepcopy(value)
    return out


def resolve_athlete(case: dict[str, Any], athletes: dict[str, Any]) -> dict[str, Any]:
    ref = case.get("athlete", "blank_ru")
    if isinstance(ref, str):
        if ref not in athletes:
            raise SystemExit(f"{case['id']}: нет атлета {ref!r} в athletes.json")
        base = athletes[ref]
    else:
        base = ref
    return _deep_merge(base, case.get("athlete_overrides") or {})


_VARIANT_KEYS = {"description", "model", "effort", "prompt_file", "prompt_append", "prompt_replace"}


def parse_variants(spec: str, named: dict[str, Any]) -> list[dict[str, Any]]:
    """`baseline,effort_low` — имена из variants.json; `effort=low`,
    `model=gpt-6.2-sol`, `prompt=path.txt` и их сумма через «+»
    (`model=x+effort=high`) — вариант на лету, имя — сам токен."""
    out = []
    for token in [t.strip() for t in spec.split(",") if t.strip()]:
        if token in named:
            variant = dict(named[token])
        elif "=" in token:
            variant = {}
            for part in token.split("+"):
                key, _, value = part.partition("=")
                key = {"prompt": "prompt_file"}.get(key.strip(), key.strip())
                if key not in ("model", "effort", "prompt_file", "prompt_append"):
                    raise SystemExit(f"вариант {token!r}: неизвестный ключ {key!r}")
                variant[key] = value.strip()
        else:
            raise SystemExit(f"нет варианта {token!r} (есть: {', '.join(named)})")
        unknown = set(variant) - _VARIANT_KEYS
        if unknown:
            raise SystemExit(f"вариант {token!r}: неизвестные ключи {sorted(unknown)}")
        out.append({"name": token, **variant})
    return out


def variant_prompt(variant: dict[str, Any], base: str) -> str:
    """Системный промпт тренера под вариантом (без выжимок гайдов и языкового
    хвоста — их ai_trainer._system_prompt приклеивает сам)."""
    prompt = base
    if variant.get("prompt_file"):
        path = pathlib.Path(variant["prompt_file"])
        if not path.is_absolute():
            path = REPO_ROOT / path
        prompt = path.read_text(encoding="utf-8")
    for old, new in variant.get("prompt_replace") or []:
        if old not in prompt:
            raise SystemExit(f"вариант {variant['name']}: в промпте нет куска для замены: {old[:80]!r}")
        prompt = prompt.replace(old, new)
    if variant.get("prompt_append"):
        prompt = prompt.rstrip("\n") + "\n\n" + variant["prompt_append"] + "\n"
    return prompt


@contextlib.contextmanager
def apply_variant(variant: dict[str, Any]):
    """Модель, глубина и промпт тренера — на время варианта, потом как было.
    luna_backend() и _system_prompt() читают их в момент вызова."""
    saved = (
        config.OPENAI_CHAT_MODEL, config.OPENAI_VISION_MODEL, config.OPENAI_REASONING_EFFORT,
        ai_trainer.SYSTEM_PROMPT, set(config.REASONING_INCLUDED_IN_COMPLETION),
    )
    try:
        if variant.get("model"):
            config.OPENAI_CHAT_MODEL = config.OPENAI_VISION_MODEL = variant["model"]
            if variant["model"].startswith(("gpt-", "o")):
                # У OpenAI рассуждения уже внутри completion — цену не удваиваем.
                config.REASONING_INCLUDED_IN_COMPLETION.add(variant["model"])
        if variant.get("effort"):
            config.OPENAI_REASONING_EFFORT = variant["effort"]
        ai_trainer.SYSTEM_PROMPT = variant_prompt(variant, saved[3])
        yield
    finally:
        (config.OPENAI_CHAT_MODEL, config.OPENAI_VISION_MODEL, config.OPENAI_REASONING_EFFORT,
         ai_trainer.SYSTEM_PROMPT) = saved[:4]
        config.REASONING_INCLUDED_IN_COMPLETION.clear()
        config.REASONING_INCLUDED_IN_COMPLETION.update(saved[4])


# ---------- цена: перехват cost-событий ----------

_cost_bucket: contextvars.ContextVar[Optional[list]] = contextvars.ContextVar("coach_eval_cost", default=None)


class CostMeter:
    """Подменяет db.log_cost_event: событие ложится в корзину текущего хода
    (ContextVar — у каждого кейса своя задача), в базу — ничего."""

    def __init__(self) -> None:
        self.unattributed: list[dict[str, Any]] = []

    async def log_cost_event(self, user_id, event_type, *, model=None, prompt_tokens=0, completion_tokens=0,
                             cached_tokens=0, reasoning_tokens=0, **_kw) -> None:
        event = {
            "type": event_type, "model": model, "prompt": prompt_tokens or 0, "completion": completion_tokens or 0,
            "cached": cached_tokens or 0, "reasoning": reasoning_tokens or 0,
            "usd": config.call_price_usd(model or "", prompt_tokens or 0, completion_tokens or 0,
                                         cached_tokens or 0, reasoning_tokens or 0)
            if event_type == "llm_call" else 0.0,
            "priced": (model or "") in config.LLM_PRICES_USD_PER_1K,
        }
        bucket = _cost_bucket.get()
        (bucket if bucket is not None else self.unattributed).append(event)


def summarize_cost(events: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "calls": len(events),
        "prompt": sum(e["prompt"] for e in events),
        "cached": sum(e["cached"] for e in events),
        "completion": sum(e["completion"] for e in events),
        "reasoning": sum(e["reasoning"] for e in events),
        "usd": round(sum(e["usd"] for e in events), 6),
        "models": sorted({str(e["model"]) for e in events}),
        "unpriced": sorted({str(e["model"]) for e in events if not e["priced"]}),
    }


@contextlib.asynccontextmanager
async def isolated_env(workdir: Optional[pathlib.Path] = None):
    """Временная база и пути записи; на выходе всё возвращается как было.
    Боевую базу (config.DB_PATH до входа) не открывает никогда."""
    tmp = None
    if workdir is None:
        tmp = tempfile.TemporaryDirectory(prefix="coach_eval_")
        workdir = pathlib.Path(tmp.name)
    workdir.mkdir(parents=True, exist_ok=True)
    saved = {name: getattr(config, name) for name in _ISOLATED_PATHS}
    saved_env = {name: os.environ.get(name) for name in _ISOLATED_PATHS}
    saved_log = db.log_cost_event
    meter = CostMeter()
    db_path = str(workdir / _ISOLATED_PATHS["DB_PATH"])
    if os.path.abspath(db_path) == os.path.abspath(saved["DB_PATH"]):
        raise SystemExit("временная база совпала с боевой — отказ")
    try:
        for name, rel in _ISOLATED_PATHS.items():
            value = str(workdir / rel)
            setattr(config, name, value)
            os.environ[name] = value
        if os.path.exists(db_path):
            os.remove(db_path)
        db._write_lock = db._WriteLock()
        await db.init_db(db_path)
        db.log_cost_event = meter.log_cost_event  # type: ignore[assignment]
        yield meter
    finally:
        db.log_cost_event = saved_log  # type: ignore[assignment]
        if db.is_open():
            await db.close_db()
        for name, value in saved.items():
            setattr(config, name, value)
        for name, value in saved_env.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value
        if tmp is not None:
            tmp.cleanup()


# ---------- один кейс ----------

def _answer_for(question: dict[str, Any], index: int, spec: Any) -> Optional[str]:
    """Ответ на вопрос опросника: "first" — первый вариант; словарь — по slot,
    по `q<номер>` или `*`; значение — текст, номер варианта или null (пропуск)."""
    choices = question.get("choices") or []
    if isinstance(spec, dict):
        value = spec.get(question.get("slot") or "", spec.get(f"q{index}", spec.get("*", "first")))
    else:
        value = spec
    if value is None or value == "skip":
        return None
    if value == "first":
        return choices[0] if choices else "—"
    if isinstance(value, int):
        return choices[value] if 0 <= value < len(choices) else (choices[0] if choices else "—")
    return str(value)


def _new_wire_tools(wire: list[dict[str, Any]], start: int) -> list[dict[str, Any]]:
    tools = []
    for message in wire[start:]:
        for call in message.get("tool_calls") or []:
            fn = call.get("function") or {}
            try:
                args = json.loads(fn.get("arguments") or "{}")
            except (TypeError, ValueError):
                args = fn.get("arguments")
            tools.append({"name": fn.get("name"), "args": args})
    return tools


async def _enrich_draft(user_id: int, draft: dict[str, Any]) -> dict[str, Any]:
    """Черновик без лишнего (replaces — строки базы) + идентичность каталога у
    каждого упражнения (для проверок «только каталог», «без штанги»)."""
    days = []
    for day in draft.get("days") or []:
        items = []
        for item in day.get("items") or []:
            _source, _shown, identity = await db.resolve_exercise_identity(user_id, item.get("name") or "")
            items.append({
                "name": item.get("name"), "identity": identity, "source": item.get("source"),
                "sets": item.get("sets"), "reps_min": item.get("reps_min"), "reps_max": item.get("reps_max"),
                "target": item.get("target"),
            })
        days.append({"name": day.get("name"), "items": items})
    return {
        "name": draft.get("name"), "description": draft.get("description"),
        "deload_every_weeks": draft.get("deload_every_weeks"), "days": days, "notes": draft.get("notes") or [],
        "replaces": (draft.get("replaces") or {}).get("name") if isinstance(draft.get("replaces"), dict) else None,
    }


async def run_case(
    case: dict[str, Any], athlete: dict[str, Any], telegram_id: int, *, timeout: Optional[float] = None,
) -> dict[str, Any]:
    """Засеять атлета и пройти ходы кейса. Ошибка хода не роняет прогон:
    она пишется в run["error"], и кейс считается несданным."""
    lang = athlete.get("lang", "ru")
    client = case.get("client", "tg")
    run: dict[str, Any] = {"case_id": case["id"], "client": client, "turns": [], "error": None}
    timeout = timeout or config.AI_TOTAL_ANSWER_SECONDS
    try:
        run["facts"] = await seed.seed_athlete(telegram_id, athlete)
    except Exception as exc:
        run["error"] = f"засев атлета: {type(exc).__name__}: {exc}"
        run["facts"] = {"lang": lang}
        return run

    history: list[dict[str, Any]] = []
    setup: dict[str, Any] = {}
    queue: list[Any] = list(case["turns"])
    app_token = ai_trainer.APP_CLIENT.set(client == "ios")
    try:
        with i18n.use_lang(lang):
            index = 0
            while queue:
                spec = queue.pop(0)
                turn: dict[str, Any] = {"index": index, "tools": [], "questions": None, "draft": None}
                index += 1
                run["turns"].append(turn)
                if isinstance(spec, str):
                    spec = {"say": spec}
                question: Optional[str] = None
                photos: Optional[tuple[list[str], list[dict[str, Any]]]] = None
                if "say" in spec:
                    turn["kind"] = "say"
                    question = spec["say"]
                    if spec.get("photo"):
                        photos = _case_photos(telegram_id, spec["photo"])
                        turn["photo"] = spec["photo"]
                    # Новая реплика вместо ответа на опросник — опросник брошен.
                    setup = {} if setup.get("questions") else setup
                elif "i18n" in spec or "preset" in spec:
                    key = spec.get("i18n") or {
                        "build_program": "ai.screen.build_program_seed",
                        "build_workout": "ai.screen.build_workout_seed",
                    }[spec["preset"]]
                    turn["kind"] = "preset"
                    question = i18n.t(key)
                    turn["question_shown"] = spec.get("preset") or key
                    if spec.get("preset") == "build_program" and await ai_setup_flow.is_fresh_start(telegram_id):
                        # Чистый лист: вопросы фиксированные, модель не зовётся
                        # (как /v1 и бот — ai_setup_flow.fresh_start_questions).
                        questions = ai_setup_flow.fresh_start_questions()
                        setup = {"questions": questions, "goal": question, "goal_asked": True, "rounds": 1}
                        turn.update(shortcut=True, question=question, questions=questions,
                                    answer=ai_setup_flow.fresh_start_reply(), seconds=0.0,
                                    cost=summarize_cost([]))
                        continue
                elif "answers" in spec:
                    turn["kind"] = "answers"
                    if not setup.get("questions"):
                        # Тренер не спросил — отвечать не на что; ход пропущен,
                        # проверки идут по последнему настоящему ответу.
                        turn.update(skipped=True, question="", answer="", seconds=0.0, cost=summarize_cost([]))
                        continue
                    # По одному вопросу, как бот и /v1 (ai_setup_flow.record_answer):
                    # «Поправить» на «Как в прошлый раз» вставляет вопросы следом.
                    setup.update(answers=[], idx=0)
                    while setup["idx"] < len(setup["questions"]):
                        idx = setup["idx"]
                        ai_setup_flow.record_answer(setup, _answer_for(setup["questions"][idx], idx, spec["answers"]))
                    turn["question_shown"] = " | ".join(
                        f"{q['question']} → {a}" for q, a in zip(setup["questions"], setup["answers"], strict=False)
                    )
                    turn["questions_answered"] = list(setup["questions"])
                    question, setup = await ai_setup_flow.finish(telegram_id, setup)
                else:
                    raise RuntimeError(f"ход {turn['index']}: непонятный ход {spec!r}")

                turn["question"] = question
                await _ask_turn(turn, telegram_id, question, history, setup, timeout, photos=photos)
                history = turn.pop("_wire", None) or history + [
                    {"role": "user", "content": question}, {"role": "assistant", "content": turn.get("answer") or ""},
                ]
                setup = turn.pop("_setup")
                if setup.get("force_build"):
                    # Круги уточнений кончились — бот сам уходит собирать на
                    # дефолтах (handlers/ai_trainer._next_setup_step).
                    setup.pop("force_build")
                    queue.insert(0, {"i18n_text": ai_setup_flow.setup_enough_text(setup.get("goal"))})
                while queue and isinstance(queue[0], dict) and "i18n_text" in queue[0]:
                    auto = queue.pop(0)
                    auto_turn: dict[str, Any] = {"index": index, "tools": [], "questions": None, "draft": None,
                                                 "kind": "auto_enough", "question": auto["i18n_text"]}
                    index += 1
                    run["turns"].append(auto_turn)
                    await _ask_turn(auto_turn, telegram_id, auto["i18n_text"], history, setup, timeout)
                    history = auto_turn.pop("_wire", None) or history
                    setup = auto_turn.pop("_setup")
                    setup.pop("force_build", None)
    except Exception as exc:
        refusal = ai_trainer.provider_refusal_code(exc)
        # Отказ провайдера, долетевший сюда, — не ответ тренера: отдельной
        # строкой, а не общей ошибкой.
        run["error"] = (
            f"заблокировано провайдером ({refusal}): {exc}" if refusal
            else f"{type(exc).__name__}: {exc}"
        )
    finally:
        ai_trainer.APP_CLIENT.reset(app_token)
        for turn in run["turns"]:
            turn.pop("_wire", None)
            turn.pop("_setup", None)
    return run


def _case_photos(user_id: int, spec: Any) -> tuple[list[str], list[dict[str, Any]]]:
    """Фото хода кейса (путь от корня репозитория или список) → data: URL и
    ссылки, как у /v1: файл ложится во временный каталог вложений чата
    (chat_attachments), и на следующих ходах тренер видит его по ссылке
    (ai_trainer.PHOTO_REFS_KEY)."""
    import base64

    import chat_attachments

    urls: list[str] = []
    refs: list[dict[str, Any]] = []
    for rel in [spec] if isinstance(spec, str) else list(spec):
        path = REPO_ROOT / rel
        raw = path.read_bytes()
        ext = path.suffix.lower().lstrip(".")
        mime = "image/png" if ext == "png" else "image/webp" if ext == "webp" else "image/jpeg"
        urls.append(f"data:{mime};base64," + base64.b64encode(raw).decode())
        refs.append({"chat": chat_attachments.save_photo(user_id, raw, ext), "mime": mime})
    return urls, refs


async def _ask_turn(
    turn: dict[str, Any], user_id: int, question: str, history: list[dict[str, Any]],
    setup: dict[str, Any], timeout: float,
    photos: Optional[tuple[list[str], list[dict[str, Any]]]] = None,
) -> None:
    """Один ход к модели — как api_v1_ai._run_turn, без квоты и записи хода."""
    bucket: list[dict[str, Any]] = []
    token = _cost_bucket.set(bucket)
    wire_cell: dict[str, Any] = {}
    draft_cell: dict[str, Any] = {}
    shown: list[list[dict[str, Any]]] = []
    raw_counts: list[int] = []
    state = dict(setup)

    async def on_program(draft: dict) -> None:
        draft_cell["draft"] = draft

    async def on_questions(questions: list) -> None:
        raw_counts.append(len(questions))
        resolved, goal_asked = await ai_setup_flow.questions_with_core(user_id, questions, state)
        questions[:] = resolved
        shown.append(list(resolved))
        state["goal_asked"] = goal_asked

    async def on_wire(messages: list) -> None:
        wire_cell["wire"] = messages

    async def on_action(_action: dict) -> None:
        return None

    async def on_refusal(info: dict) -> None:
        # Провайдер не пустил запрос (400 модерации): ход всё равно кончился
        # текстом — повтором или запасным ответом, — но в отчёте это видно.
        turn["provider_refusal"] = dict(info)

    started = time.monotonic()
    try:
        answer = await asyncio.wait_for(
            ai_trainer.ask(
                user_id, question, history=history, on_program=on_program, on_action=on_action,
                on_questions=on_questions, on_wire=on_wire, on_refusal=on_refusal,
                **({"image_data_url": photos[0], "image_refs": photos[1]} if photos else {}),
            ),
            timeout=timeout,
        )
        turn["answer"] = answer
    except Exception:
        turn["answer"] = ""
        raise
    finally:
        turn["seconds"] = round(time.monotonic() - started, 2)
        _cost_bucket.reset(token)
        turn["cost"] = summarize_cost(bucket)
        wire = wire_cell.get("wire")
        if wire is not None:
            turn["_wire"] = wire
            turn["tools"] = _new_wire_tools(wire, len(history))
        if draft_cell:
            turn["draft"] = await _enrich_draft(user_id, draft_cell["draft"])
        # Опросник хода (последний, если модель звала инструмент дважды) и
        # круги уточнений — как handlers/ai_trainer._next_setup_step.
        rounds = int(state.get("rounds") or 0)
        if shown:
            turn["questions"] = shown[-1]
            turn["model_questions"] = raw_counts[-1]
            if rounds > ai_setup_flow.SETUP_MAX_ROUNDS:
                turn["questions_suppressed"] = True
                turn["questions"] = None
                state = {}
            elif rounds >= ai_setup_flow.SETUP_MAX_ROUNDS:
                turn["questions_suppressed"] = True
                turn["questions"] = None
                state = {"rounds": rounds + 1, "goal": state.get("goal"),
                         "goal_asked": state.get("goal_asked"), "force_build": True}
            else:
                state = {"questions": shown[-1], "goal": state.get("goal") or question,
                         "goal_asked": state.get("goal_asked"), "rounds": rounds + 1,
                         "vague_rounds": int(state.get("vague_rounds") or 0)}
        else:
            state = {}
        turn["_setup"] = state


# ---------- набор целиком ----------

def _percentile(values: list[float], q: float) -> float:
    if not values:
        return 0.0
    values = sorted(values)
    k = (len(values) - 1) * q
    lo, hi = int(k), min(int(k) + 1, len(values) - 1)
    return values[lo] + (values[hi] - values[lo]) * (k - lo)


def aggregate(runs: list[dict[str, Any]]) -> dict[str, Any]:
    """Сводка варианта: доля сдавших, средние судьи, цена, время."""
    judged = [r["judge"]["scores"] for r in runs if (r.get("judge") or {}).get("scores")]
    seconds = [sum(t.get("seconds") or 0 for t in r.get("turns") or []) for r in runs]
    coach = sum(r["cost"]["coach"]["usd"] for r in runs)
    judge = sum(r["cost"]["judge"]["usd"] for r in runs)
    regression: dict[str, list[bool]] = {}
    for r in runs:
        for tag in r.get("tags") or []:
            if tag.startswith("regression:"):
                regression.setdefault(tag, []).append(r["passed"])
    return {
        "runs": len(runs),
        "passed": sum(1 for r in runs if r["passed"]),
        "pass_rate": round(sum(1 for r in runs if r["passed"]) / len(runs), 4) if runs else 0.0,
        "errors": sum(1 for r in runs if r.get("error")),
        # Ходы, где провайдер отказал (ai_trainer.provider_refusal_code): повтор
        # ответил или ушёл запасной ответ.
        "provider_refusals": sum(
            1 for r in runs for t in r.get("turns") or [] if t.get("provider_refusal")
        ),
        "judge_mean": {
            dim: round(statistics.mean(s[dim] for s in judged), 2) for dim in judge_mod.DIMENSIONS
        } if judged else {},
        "judge_overall": round(statistics.mean(statistics.mean(s.values()) for s in judged), 2) if judged else None,
        "judged": len(judged),
        "coach_usd": round(coach, 6),
        "judge_usd": round(judge, 6),
        "usd_per_run": round(coach / len(runs), 6) if runs else 0.0,
        "seconds_mean": round(statistics.mean(seconds), 1) if seconds else 0.0,
        "seconds_p90": round(_percentile(seconds, 0.9), 1),
        "regression": {tag: {"passed": sum(v), "runs": len(v)} for tag, v in sorted(regression.items())},
    }


def _cost_of_run(run: dict[str, Any]) -> dict[str, Any]:
    turns = [t.get("cost") or summarize_cost([]) for t in run["turns"]]
    coach = {key: sum(c[key] for c in turns) for key in ("calls", "prompt", "cached", "completion", "reasoning", "usd")}
    coach.update(models=sorted({m for c in turns for m in c["models"]}),
                 unpriced=sorted({m for c in turns for m in c["unpriced"]}))
    return {"coach": coach, "judge": summarize_cost([])}


async def _run_variant(
    variant: dict[str, Any], cases: list[dict[str, Any]], resolved: dict[str, dict[str, Any]], ids: Any, *,
    repeat: int, concurrency: int, with_judge: bool, timeout: Optional[float], progress: Any,
) -> list[dict[str, Any]]:
    """Кейсы одного варианта (параллельно до concurrency), потом судья — уже
    на базовых настройках, потом проверки."""
    sem = asyncio.Semaphore(max(1, concurrency))
    runs: list[dict[str, Any]] = []

    async def one(case: dict[str, Any], run_index: int) -> None:
        async with sem:
            run = await run_case(case, resolved[case["id"]], next(ids), timeout=timeout)
        run.update(variant=variant["name"], run_index=run_index, tags=case.get("tags") or [],
                   title=case.get("title", ""))
        runs.append(run)
        if progress:
            progress(run)

    with apply_variant(variant):
        await asyncio.gather(*(one(c, i) for c in cases for i in range(max(1, repeat))))

    by_id = {c["id"]: c for c in cases}
    for run in runs:
        run["cost"] = _cost_of_run(run)
        run["judge"] = None

    async def judged(run: dict[str, Any]) -> None:
        bucket: list[dict[str, Any]] = []
        token = _cost_bucket.set(bucket)
        try:
            async with sem:
                run["judge"] = await judge_mod.judge(by_id[run["case_id"]], run)
        finally:
            _cost_bucket.reset(token)
            run["cost"]["judge"] = summarize_cost(bucket)

    if with_judge:
        await asyncio.gather(*(judged(r) for r in runs if not r.get("error")))
    for run in runs:
        case = by_id[run["case_id"]]
        run["checks"] = checks_mod.evaluate(case, run) + checks_mod.judge_checks(case.get("checks") or {}, run["judge"])
        run["passed"] = all(c["ok"] for c in run["checks"])
    order = {c["id"]: i for i, c in enumerate(cases)}
    runs.sort(key=lambda r: (order[r["case_id"]], r["run_index"]))
    return runs


async def run_suite(
    cases: list[dict[str, Any]],
    variants: list[dict[str, Any]],
    athletes: dict[str, Any],
    *,
    repeat: int = 1,
    concurrency: int = 4,
    with_judge: bool = True,
    workdir: Optional[pathlib.Path] = None,
    timeout: Optional[float] = None,
    progress: Any = None,
) -> dict[str, Any]:
    """Все кейсы × варианты × повторы. Возвращает то, что уходит в JSON-отчёт."""
    started_at = time.strftime("%Y-%m-%d %H:%M:%S")
    ids = itertools.count(_FIRST_TELEGRAM_ID)
    resolved = {case["id"]: resolve_athlete(case, athletes) for case in cases}
    results: list[dict[str, Any]] = []
    async with isolated_env(workdir) as meter:
        for variant in variants:
            results += await _run_variant(
                variant, cases, resolved, ids, repeat=repeat, concurrency=concurrency,
                with_judge=with_judge, timeout=timeout, progress=progress,
            )
        unattributed = summarize_cost(meter.unattributed)
    summary = {v["name"]: aggregate([r for r in results if r["variant"] == v["name"]]) for v in variants}
    return {
        "started_at": started_at,
        "finished_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "baseline_model": config.OPENAI_CHAT_MODEL,
        "baseline_effort": config.OPENAI_REASONING_EFFORT,
        "judge_model": config.OPENAI_ADMIN_DATA_MODEL if with_judge else None,
        "repeat": repeat,
        "variants": [{k: v for k, v in variant.items() if k != "prompt_replace"}
                     | ({"prompt_replace": len(variant["prompt_replace"])} if variant.get("prompt_replace") else {})
                     for variant in variants],
        "cases": [{k: v for k, v in c.items() if not k.startswith("_")} | {"file": c.get("_file")} for c in cases],
        "summary": summary,
        "unattributed_cost": unattributed,
        "runs": results,
    }
