"""Отчёт прогона: JSON целиком и самодостаточная HTML-страница (светлая и
тёмная тема, читается с телефона) — владелец читает отчёты в HTML."""

from __future__ import annotations

import html
import json
import pathlib
from typing import Any

from coach_eval.judge import DIMENSION_LABELS, DIMENSIONS


def write_json(result: dict[str, Any], path: pathlib.Path) -> None:
    path.write_text(json.dumps(result, ensure_ascii=False, indent=2, default=str), encoding="utf-8")


def _e(value: Any) -> str:
    return html.escape("" if value is None else str(value))


def _usd(value: float) -> str:
    return f"${value:.4f}" if value < 1 else f"${value:.2f}"


def _pct(value: float) -> str:
    return f"{value * 100:.0f}%"


def _delta(value: float, base: float, *, pct: bool = False) -> str:
    diff = value - base
    if abs(diff) < 1e-9:
        return ""
    text = f"{diff * 100:+.0f} п.п." if pct else f"{diff:+.2f}"
    cls = "up" if diff > 0 else "down"
    return f' <span class="delta {cls}">{text}</span>'


_CSS = """
:root{--bg:#f7f6f3;--card:#fff;--text:#1c1b19;--muted:#6b6862;--line:#e3e0da;--ok:#1f7a3f;--ok-bg:#e3f3e8;
--bad:#b42318;--bad-bg:#fbe7e5;--warn:#8a5a00;--warn-bg:#fbf0d9;--accent:#9a4b16;--code:#f1efe9}
@media (prefers-color-scheme:dark){:root:not([data-theme="light"]){--bg:#151413;--card:#1e1d1b;--text:#ece9e3;
--muted:#a39f97;--line:#34322e;--ok:#6fd08f;--ok-bg:#16301f;--bad:#ff8a7a;--bad-bg:#3a1a16;--warn:#f0c060;
--warn-bg:#352a12;--accent:#f0a060;--code:#262421}}
:root[data-theme="dark"]{--bg:#151413;--card:#1e1d1b;--text:#ece9e3;--muted:#a39f97;--line:#34322e;--ok:#6fd08f;
--ok-bg:#16301f;--bad:#ff8a7a;--bad-bg:#3a1a16;--warn:#f0c060;--warn-bg:#352a12;--accent:#f0a060;--code:#262421}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--text);font:15px/1.5 -apple-system,BlinkMacSystemFont,"Segoe UI",
Roboto,sans-serif;overflow-wrap:anywhere}
main{max-width:1200px;margin:0 auto;padding:16px}
h1{font-size:22px;margin:8px 0 4px}h2{font-size:18px;margin:28px 0 10px}h3{font-size:16px;margin:0}
.meta{color:var(--muted);font-size:13px}
.scroll{overflow-x:auto;background:var(--card);border:1px solid var(--line);border-radius:10px}
table{border-collapse:collapse;width:100%;font-size:14px}
th,td{padding:8px 10px;border-bottom:1px solid var(--line);text-align:left;vertical-align:top;white-space:nowrap}
th{font-weight:600;color:var(--muted);font-size:12px;text-transform:uppercase;letter-spacing:.02em}
tr:last-child td{border-bottom:0}
td:first-child{white-space:normal;min-width:160px;max-width:280px}
.num{text-align:right;font-variant-numeric:tabular-nums}
.delta{font-size:12px}.delta.up{color:var(--ok)}.delta.down{color:var(--bad)}
.badge{display:inline-block;padding:1px 8px;border-radius:999px;font-size:12px;font-weight:600}
.pass{background:var(--ok-bg);color:var(--ok)}.fail{background:var(--bad-bg);color:var(--bad)}
.err{background:var(--warn-bg);color:var(--warn)}
.case{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:14px;margin:12px 0}
.case-head{display:flex;flex-wrap:wrap;gap:6px 10px;align-items:baseline}
.tags{display:flex;flex-wrap:wrap;gap:4px;margin-top:6px}
.tag{font-size:11px;padding:1px 6px;border-radius:6px;background:var(--code);color:var(--muted)}
.tag.reg{color:var(--accent)}
.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(100%,320px),1fr));gap:10px;margin-top:10px}
.col{border:1px solid var(--line);border-radius:10px;padding:10px;min-width:0}
.col h4{margin:0 0 6px;font-size:14px;display:flex;gap:8px;align-items:center;flex-wrap:wrap}
ul.checks{margin:6px 0;padding-left:18px;font-size:13px}ul.checks li{color:var(--bad)}
.scores{display:flex;flex-wrap:wrap;gap:4px;margin:6px 0}
.score{font-size:12px;padding:1px 6px;border-radius:6px;background:var(--code)}
.score.low{background:var(--bad-bg);color:var(--bad)}
.verdict{font-size:13px;color:var(--muted);margin:4px 0}
details{margin-top:6px}summary{cursor:pointer;color:var(--accent);font-size:13px}
.turn{border-top:1px dashed var(--line);padding-top:6px;margin-top:6px;font-size:13px}
.who{font-weight:600;color:var(--muted);font-size:12px}
.answer{white-space:pre-wrap;background:var(--code);border-radius:8px;padding:8px;margin:4px 0}
.small{font-size:12px;color:var(--muted)}
.toolbar{display:flex;gap:8px;flex-wrap:wrap;margin:8px 0}
button{font:inherit;font-size:13px;padding:4px 12px;border-radius:8px;border:1px solid var(--line);
background:var(--card);color:var(--text);cursor:pointer}button[aria-pressed="true"]{border-color:var(--accent);color:var(--accent)}
body.only-failed .case.all-pass{display:none}
"""

_JS = """
function only(v){document.body.classList.toggle('only-failed',v);
document.querySelectorAll('[data-filter]').forEach(b=>b.setAttribute('aria-pressed',String((b.dataset.filter==='failed')===v)));}
"""


def _summary_table(result: dict[str, Any]) -> str:
    variants = [v["name"] for v in result["variants"]]
    base = result["summary"][variants[0]] if variants else {}
    head = ("<tr><th>Вариант</th><th class=num>Сдал</th><th class=num>Ошибки</th><th class=num>Судья</th>"
            + "".join(f"<th class=num>{_e(DIMENSION_LABELS[d])}</th>" for d in DIMENSIONS)
            + "<th class=num>$ тренер</th><th class=num>$/прогон</th><th class=num>$ судья</th>"
            "<th class=num>сек ср.</th><th class=num>сек p90</th></tr>")
    rows = []
    for v in result["variants"]:
        s = result["summary"][v["name"]]
        jm = s.get("judge_mean") or {}
        overall = s.get("judge_overall")
        refused = s.get("provider_refusals") or 0
        refused_html = f"<div class=small>блок провайдера: {refused}</div>" if refused else ""
        rows.append(
            f"<tr><td><b>{_e(v['name'])}</b><div class=small>{_e(_variant_label(v))}</div></td>"
            f"<td class=num>{s['passed']}/{s['runs']} ({_pct(s['pass_rate'])})"
            f"{_delta(s['pass_rate'], base.get('pass_rate', 0), pct=True) if v['name'] != variants[0] else ''}</td>"
            f"<td class=num>{s['errors']}{refused_html}</td>"
            f"<td class=num>{'—' if overall is None else f'{overall:.2f}'}"
            f"{_delta(overall, base.get('judge_overall') or 0) if overall is not None and base.get('judge_overall') is not None and v['name'] != variants[0] else ''}</td>"
            + "".join(f"<td class=num>{jm[d]:.2f}</td>" if d in jm else "<td class=num>—</td>" for d in DIMENSIONS)
            + f"<td class=num>{_usd(s['coach_usd'])}</td><td class=num>{_usd(s['usd_per_run'])}</td>"
            f"<td class=num>{_usd(s['judge_usd'])}</td><td class=num>{s['seconds_mean']}</td>"
            f"<td class=num>{s['seconds_p90']}</td></tr>"
        )
    return f'<div class=scroll><table>{head}{"".join(rows)}</table></div>'


def _variant_label(v: dict[str, Any]) -> str:
    parts = []
    for key in ("model", "effort", "prompt_file"):
        if v.get(key):
            parts.append(f"{key}={v[key]}")
    if v.get("prompt_append"):
        parts.append("prompt+append")
    if v.get("prompt_replace"):
        parts.append(f"prompt patch×{v['prompt_replace']}")
    return v.get("description") or ", ".join(parts) or "как в проде"


def _regression_table(result: dict[str, Any]) -> str:
    variants = [v["name"] for v in result["variants"]]
    tags = sorted({t for s in result["summary"].values() for t in s.get("regression", {})})
    if not tags:
        return ""
    head = "<tr><th>Регрессия</th>" + "".join(f"<th class=num>{_e(v)}</th>" for v in variants) + "</tr>"
    rows = []
    for tag in tags:
        cells = []
        for v in variants:
            r = result["summary"][v].get("regression", {}).get(tag)
            if not r:
                cells.append("<td class=num>—</td>")
                continue
            cls = "pass" if r["passed"] == r["runs"] else "fail"
            cells.append(f'<td class=num><span class="badge {cls}">{r["passed"]}/{r["runs"]}</span></td>')
        rows.append(f"<tr><td>{_e(tag.removeprefix('regression:'))}</td>{''.join(cells)}</tr>")
    return f'<h2>Регрессии из живых логов</h2><div class=scroll><table>{head}{"".join(rows)}</table></div>'


def _turn_html(turn: dict[str, Any]) -> str:
    if turn.get("skipped"):
        return f'<div class="turn small">ход {turn["index"]}: ответы на опросник пропущены — тренер не спрашивал</div>'
    parts = [f'<div class=turn><div class=who>Атлет · ход {turn["index"]}'
             f'{" · " + _e(turn.get("kind")) if turn.get("kind") not in (None, "say") else ""}</div>'
             f'<div>{_e(turn.get("question_shown") or turn.get("question"))}</div>']
    if turn.get("tools"):
        tools = ", ".join(
            f'{_e(t["name"])}<span class=small>({_e(json.dumps(t.get("args"), ensure_ascii=False)[:160])})</span>'
            for t in turn["tools"]
        )
        parts.append(f"<div class=small>🔧 {tools}</div>")
    if turn.get("questions"):
        qs = "; ".join(_e(q.get("question")) for q in turn["questions"])
        parts.append(f'<div class=small>❓ опросник ({len(turn["questions"])}, от модели {turn.get("model_questions", "—")}): {qs}</div>')
    if turn.get("questions_suppressed"):
        parts.append("<div class=small>❓ опросник подавлен — круги кончились</div>")
    if turn.get("draft"):
        d = turn["draft"]
        days = "<br>".join(
            f'<b>{_e(day["name"])}</b>: ' + ", ".join(f'{_e(i["name"])} {_e(i.get("target") or "")}' for i in day["items"])
            for day in d.get("days") or []
        )
        parts.append(f'<div class=small>🗂 черновик «{_e(d.get("name"))}»<br>{days}</div>')
    refusal = turn.get("provider_refusal")
    if refusal:
        how = "повтор ответил" if refusal.get("outcome") == "retried" else "запасной ответ"
        parts.append(f'<div class="badge err">⚠️ заблокировано провайдером ({_e(refusal.get("code"))}) — {how}</div>')
    cost = turn.get("cost") or {}
    parts.append(f'<div class=who>Тренер · {turn.get("seconds", 0)} с · {_usd(cost.get("usd", 0))} · '
                 f'{len(turn.get("answer") or "")} зн.</div><div class=answer>{_e(turn.get("answer"))}</div></div>')
    return "".join(parts)


def _run_html(run: dict[str, Any], others: list[dict[str, Any]]) -> str:
    failed = [c for c in run.get("checks") or [] if not c["ok"]]
    runs = [run, *others]
    passed = sum(1 for r in runs if r["passed"])
    cls = "pass" if passed == len(runs) else ("err" if run.get("error") else "fail")
    label = f"{passed}/{len(runs)}" if len(runs) > 1 else ("сдал" if run["passed"] else "не сдал")
    out = [f'<div class=col><h4>{_e(run["variant"])} <span class="badge {cls}">{label}</span>'
           f'<span class=small>{_usd(run["cost"]["coach"]["usd"])} · '
           f'{sum(t.get("seconds") or 0 for t in run["turns"]):.0f} с</span></h4>']
    if run.get("error"):
        out.append(f'<div class="badge err">{_e(run["error"])}</div>')
    if failed:
        out.append("<ul class=checks>" + "".join(
            f'<li>{_e(c["check"])}{" — " + _e(c["detail"]) if c["detail"] else ""} <span class=small>{_e(c["scope"])}</span></li>'
            for c in failed[:12]
        ) + "</ul>")
    judge = run.get("judge") or {}
    if judge.get("scores"):
        out.append("<div class=scores>" + "".join(
            f'<span class="score{" low" if judge["scores"][d] <= 2 else ""}" title="{_e(DIMENSION_LABELS[d])}">'
            f'{_e(DIMENSION_LABELS[d])} {judge["scores"][d]}</span>' for d in DIMENSIONS
        ) + "</div>")
        if judge.get("verdict"):
            out.append(f'<div class=verdict>{_e(judge["verdict"])}</div>')
        if judge.get("issues"):
            out.append("<ul class=checks>" + "".join(f"<li>{_e(i)}</li>" for i in judge["issues"][:6]) + "</ul>")
    elif judge.get("error"):
        out.append(f'<div class=small>судья: {_e(judge["error"])[:200]}</div>')
    out.append(f'<details{" open" if not run["passed"] else ""}><summary>Разговор ({len(run["turns"])} ход.)</summary>'
               + "".join(_turn_html(t) for t in run["turns"]) + "</details>")
    for other in others:
        last = next((t for t in reversed(other["turns"]) if not t.get("shortcut") and not t.get("skipped")), {})
        fails = [c["check"] for c in other.get("checks") or [] if not c["ok"]]
        out.append(f'<details><summary>повтор {other["run_index"] + 1}: {"сдал" if other["passed"] else "не сдал"}</summary>'
                   + (f'<div class=small>{_e("; ".join(fails[:6]))}</div>' if fails else "")
                   + f'<div class=answer>{_e(last.get("answer"))}</div></details>')
    out.append("</div>")
    return "".join(out)


def _cases_html(result: dict[str, Any]) -> str:
    variants = [v["name"] for v in result["variants"]]
    blocks = []
    for case in result["cases"]:
        runs = [r for r in result["runs"] if r["case_id"] == case["id"]]
        all_pass = all(r["passed"] for r in runs)
        tags = "".join(
            f'<span class="tag{" reg" if t.startswith("regression:") else ""}">{_e(t)}</span>' for t in case.get("tags") or []
        )
        cols = []
        for v in variants:
            mine = [r for r in runs if r["variant"] == v]
            if mine:
                cols.append(_run_html(mine[0], mine[1:]))
        notes = f'<div class=small>Ждём: {_e(case["judge_notes"])}</div>' if case.get("judge_notes") else ""
        blocks.append(
            f'<section class="case{" all-pass" if all_pass else ""}" id="{_e(case["id"])}">'
            f'<div class=case-head><h3>{_e(case["id"])}</h3><span>{_e(case.get("title"))}</span>'
            f'<span class=small>{_e(case.get("file"))}</span></div><div class=tags>{tags}</div>{notes}'
            f'<div class=grid>{"".join(cols)}</div></section>'
        )
    return "".join(blocks)


def render_html(result: dict[str, Any]) -> str:
    judge = result.get("judge_model") or "выключен"
    unpriced = sorted({m for r in result["runs"] for m in r["cost"]["coach"].get("unpriced", [])})
    warn = (f'<p class="badge err">Нет цены в config.LLM_PRICES_USD_PER_1K: {_e(", ".join(unpriced))} — '
            "посчитано по пессимистичной ставке</p>") if unpriced else ""
    return f"""<!doctype html>
<html lang="ru"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Евал тренера</title><style>{_CSS}</style><script>{_JS}</script></head>
<body><main>
<h1>Евал тренера</h1>
<div class=meta>{_e(result["started_at"])} → {_e(result["finished_at"])} · база: {_e(result["baseline_model"])},
effort {_e(result["baseline_effort"])} · судья: {_e(judge)} · кейсов {len(result["cases"])} · повторов {result["repeat"]}</div>
{warn}
<h2>Сводка по вариантам</h2>
{_summary_table(result)}
<p class=small>«Сдал» — все детерминированные проверки кейса (язык, голос, инструменты, программа, числа) и
пороги судьи, если они заданы в кейсе. Судья — средние 1–5. Δ — против первого варианта.</p>
{_regression_table(result)}
<h2>Кейсы</h2>
<div class=toolbar><button data-filter="all" aria-pressed="true" onclick="only(false)">Все</button>
<button data-filter="failed" aria-pressed="false" onclick="only(true)">Только с провалами</button></div>
{_cases_html(result)}
</main></body></html>
"""


def write_html(result: dict[str, Any], path: pathlib.Path) -> None:
    path.write_text(render_html(result), encoding="utf-8")
