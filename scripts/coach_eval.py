"""Евал AI-тренера: набор кейсов × варианты → JSON и HTML-отчёт.

Зачем. Правка системного промпта тренера, смена модели или глубины
размышлений судится цифрами на одном наборе: доля сдавших кейсов
(детерминированные проверки), средние оценки судьи по шести осям, цена и
время — по каждому варианту рядом. Устройство и схема кейсов — в
coach_eval/__init__.py.

Каждый ход идёт через настоящий `ai_trainer.ask` (полный цикл с
инструментами) во ВРЕМЕННОЙ базе: боевая не открывается. Ключ — из
окружения, как у бота (OPENAI_API_KEY), и никуда не печатается — только
«есть / нет». Вызовы платные: цена печатается по config.call_price_usd, но
в cost_events НЕ пишется (прогон разработчика, а не расход атлетов).

Локально (с ключом в окружении):

    python scripts/coach_eval.py --variants baseline,effort_low --out /tmp/eval

На сервере (Fly), где ключ уже в окружении:

    fly ssh console -a training-log-bot
    cd /app && python scripts/coach_eval.py --variants baseline --out /data/coach_eval/$(date +%F)
    # отчёт забрать: fly ssh sftp get /data/coach_eval/<дата>/report.html -a training-log-bot

В GitHub Actions — workflow «Coach eval» (.github/workflows/coach-eval.yml,
запуск руками), отчёт — артефактом.

Варианты: имена из coach_eval/variants.json или на лету — `effort=low`,
`model=gpt-6.2-sol`, `prompt=path/to/prompt.txt` и их сумма через «+»
(`model=gpt-6.2-sol+effort=high`). Первый вариант — база для Δ в отчёте.

Флаги: --cases файл|каталог, --only id[,id…] (или префикс с «*»: ru-*),
--tag regression (по подстроке тега), --repeat N (разброс), --no-judge,
--concurrency N, --timeout сек на ход, --verbose.
Код выхода: 0 — все прогоны сдали, 1 — есть провалы, 2 — нечего запускать.
"""

from __future__ import annotations

import argparse
import asyncio
import fnmatch
import logging
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

import config  # noqa: E402
from coach_eval import report, runner  # noqa: E402


def select_cases(cases: list[dict], only: str, tag: str) -> list[dict]:
    if only:
        patterns = [p.strip() for p in only.split(",") if p.strip()]
        cases = [c for c in cases if any(fnmatch.fnmatchcase(c["id"], p) for p in patterns)]
    if tag:
        cases = [c for c in cases if any(tag in t for t in c.get("tags") or [])]
    return cases


def print_summary(result: dict) -> None:
    print()
    header = f"{'вариант':24} {'сдал':>9} {'судья':>6} {'$ тренер':>10} {'$/прогон':>9} {'$ судья':>9} {'сек ср':>7} {'p90':>6}"
    print(header)
    print("-" * len(header))
    for variant in result["variants"]:
        s = result["summary"][variant["name"]]
        overall = "—" if s["judge_overall"] is None else f"{s['judge_overall']:.2f}"
        print(f"{variant['name'][:24]:24} {s['passed']:>3}/{s['runs']:<3}{s['pass_rate']:>3.0%} {overall:>6} "
              f"{s['coach_usd']:>10.4f} {s['usd_per_run']:>9.4f} {s['judge_usd']:>9.4f} "
              f"{s['seconds_mean']:>7} {s['seconds_p90']:>6}")
    for variant in result["variants"]:
        failed = [r for r in result["runs"] if r["variant"] == variant["name"] and not r["passed"]]
        if failed:
            print(f"\n{variant['name']}: не сдали")
            for r in failed:
                reasons = [c["check"] for c in r["checks"] if not c["ok"]][:4]
                print(f"  {r['case_id']} #{r['run_index'] + 1}: " + "; ".join(reasons))
                # Ответы несданных — прямо в лог: артефакт не всегда под рукой
                # (из облачной сессии хранилище GitHub недоступно), а без текста
                # не понять, ошибся тренер или проверка.
                for turn in r.get("turns") or []:
                    if turn.get("skipped"):
                        # Ответы на опросник, которого не было, — не пустой ответ тренера.
                        print(f"    ход {turn.get('index', 0) + 1}: пропущен — тренер не спрашивал, отвечать не на что")
                        continue
                    tools = ", ".join(t if isinstance(t, str) else str(t.get("name", t)) for t in turn.get("tools") or [])
                    answer = " ".join((turn.get("answer") or "").split())
                    print(f"    ход {turn.get('index', 0) + 1} [{tools or 'без инструментов'}]: {answer[:700]}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--cases", type=pathlib.Path, default=runner.DEFAULT_CASES)
    parser.add_argument("--athletes", type=pathlib.Path, default=runner.DEFAULT_ATHLETES)
    parser.add_argument("--variants-file", type=pathlib.Path, default=runner.DEFAULT_VARIANTS)
    parser.add_argument("--variants", default="baseline")
    parser.add_argument("--only", default="")
    parser.add_argument("--tag", default="")
    parser.add_argument("--repeat", type=int, default=1)
    parser.add_argument("--concurrency", type=int, default=4)
    parser.add_argument("--timeout", type=float, default=None, help="секунд на ход (по умолчанию AI_TOTAL_ANSWER_SECONDS)")
    parser.add_argument("--no-judge", action="store_true")
    parser.add_argument("--out", type=pathlib.Path, default=pathlib.Path("coach_eval_out"))
    parser.add_argument("--workdir", type=pathlib.Path, default=None, help="каталог временной базы (по умолчанию tmp)")
    parser.add_argument("--list", action="store_true", help="только показать кейсы и варианты")
    parser.add_argument("--verbose", action="store_true")
    args = parser.parse_args(argv)
    logging.basicConfig(
        level=logging.INFO if args.verbose else logging.WARNING,
        format="%(levelname)s %(name)s: %(message)s",
    )

    cases = select_cases(runner.load_cases(args.cases), args.only, args.tag)
    athletes = runner._read_json(args.athletes)
    variants = runner.parse_variants(args.variants, runner._read_json(args.variants_file))
    if args.list:
        for case in cases:
            print(f"{case['id']:40} {', '.join(case.get('tags') or [])}")
        print("\nварианты:", ", ".join(v["name"] for v in variants))
        return 0
    if not cases:
        print("нет кейсов под фильтр", file=sys.stderr)
        return 2
    print(f"ключ OpenAI в окружении: {'есть' if config.OPENAI_API_KEY else 'нет'}")
    if not config.OPENAI_API_KEY:
        raise SystemExit("нужен OPENAI_API_KEY — прогон ходит в настоящую модель")
    print(f"кейсов {len(cases)} × вариантов {len(variants)} × повторов {args.repeat}; "
          f"судья: {'нет' if args.no_judge else config.OPENAI_ADMIN_DATA_MODEL}")

    def progress(run: dict) -> None:
        cost = sum((t.get("cost") or {}).get("usd", 0) for t in run["turns"])
        seconds = sum(t.get("seconds") or 0 for t in run["turns"])
        status = f"ОШИБКА {run['error']}" if run.get("error") else "ок"
        print(f"  [{run['variant']}] {run['case_id']} #{run['run_index'] + 1}: {status}, ${cost:.4f}, {seconds:.0f} с",
              flush=True)

    result = asyncio.run(runner.run_suite(
        cases, variants, athletes, repeat=args.repeat, concurrency=args.concurrency,
        with_judge=not args.no_judge, workdir=args.workdir, timeout=args.timeout, progress=progress,
    ))
    args.out.mkdir(parents=True, exist_ok=True)
    report.write_json(result, args.out / "result.json")
    report.write_html(result, args.out / "report.html")
    print_summary(result)
    print(f"\nотчёт: {args.out / 'report.html'}\nцеликом: {args.out / 'result.json'}")
    return 0 if all(r["passed"] for r in result["runs"]) else 1


if __name__ == "__main__":
    sys.exit(main())
