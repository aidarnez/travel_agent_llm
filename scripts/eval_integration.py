#!/usr/bin/env python
"""Интеграционный прогон `/chat` на Postgres: HTTP-сценарии против FastAPI с каноническими ответами LLM.

    python scripts/eval_integration.py --suite chat|routes|web|bookings|regressions|chat,routes,web,bookings
                                       [--format md|json|html]
                                      [--out-dir eval/runs]
                                      [--db-url postgresql://…] [--dry-run] [--only <id-подстрока>]
                                      [--label course]   # метка сценария; без --suite ищет во всех наборах
                                       [--judge] [--judge-cache <sqlite>] [--judge-model <id>]
                                       [--judge-max-cost-rub 3]

Подробно — docs/eval.md «Интеграционный прогон». Коротко:

- БД: --db-url, иначе DATABASE_URL, иначе POSTGRES_* (как app/config.py). `alembic upgrade head` один раз,
  перед каждым сценарием — DELETE из chat_messages, trip_items, favorites, web_sessions, trips, users
  (без DROP SCHEMA). Если в users есть строки не из прогона (почта не @integration.invalid) — отказ:
  это не тестовая БД.
- LLM: app.llm.complete_json и app.llm_transport.post_chat подменены ответами из steps[].llm сценария
  (по label/operation); сеть httpx закрыта; Туту, OSM, геокодинг и веб-поиск выключены. 0 вызовов, 0 ₽.
- События — JSONL прогона (PERF_LOG_DIR = eval/runs/<run_id>/), метрики — реестр app/eval/metrics.py
  (группа integration), отчёты report.{json,md,html} — рендереры app/eval/renderers.
- --dry-run: только разбор и проверка сценариев, без БД.
- routes: детерминированные пути маршрута. Каталог public.attractions создаётся в тестовой БД из
  eval/integration/fixtures/attractions.json (по сценарию) и удаляется после прогона; Nominatim, Overpass и
  Википедия отвечают фикстурами (FixtureNetwork), остальная сеть закрыта.
- web: платный веб-поиск чата и координат (map-locations?web_search=true). Веб-поиск включён с фиктивным ключом,
  настоящий post_chat шлёт запрос в транспорт httpx, а polza отвечает записанным payload'ом из
  eval/integration/fixtures/websearch/ (WebFixtureNetwork, steps[].web). Код валидации координат не подменяется;
  стоимость учитывается по usage.cost_rub фикстур (web_cost_rub), реальных вызовов и денег — 0.
- bookings: брони, кэш и prefetch. Туту включён, но MCP (tools/call) отвечает записанными ответами
  eval/integration/fixtures/tutu (app.eval.bookings.TutuFixtureNetwork, steps[].mcp); клиент app.tutu, кэш prefetch
  (30 минут, ошибки — 60 секунд, single-flight), выбор и checkout — настоящие. Часы кэша сдвигаются полем шага
  clock_advance_s, после шага раннер дожидается фоновых поисков. Реальный MCP не вызывается.
- несколько наборов через запятую — по очереди, у каждого свой каталог прогона (<run_id>-<набор>) и отчёт.
- regressions: все сценарии с непустым `regression` (id инцидента R1…R10, app/eval/regressions.py) из всех
  наборов; каждый исходный набор идёт под своим окружением (SUITE_ENV), отчёт — один, с разделом «Регрессии из
  инцидентов». Сценарий с `known_failure` (баг ещё не исправлен) может упасть — это известное падение (xfail):
  в отчёте и предупреждениях, но код выхода 0.
- --judge (только для сценариев `course`): после детерминированного прогона оценить финальные планы
  судьёй маршрута (app.eval.judge, kind=plan, рубрика j2) с контекстом brief+required+windows из
  artifacts.jsonl. В отчёт добавляются `route_judge_mean` и `route_judge` у сценариев, рядом пишется
  judge_verdicts.json; стоимость судьи — только реальные вызовы (кэш бесплатен), бюджет
  `--judge-max-cost-rub` (по умолчанию 3 ₽). Кандидат по-прежнему на канонических ответах: 0 ₽.
  Коды выхода: += 4 — судья маршрута не оценил часть сценариев; 2 — превышен бюджет судьи.

Коды выхода: 0 — все сценарии прошли (или упали как known_failure); 1 — есть провалы; 2 — конфигурация (нет БД,
миграции, невалидный сценарий, БД не тестовая).
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import uuid
from datetime import UTC, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
EXIT_OK, EXIT_FAILED, EXIT_CONFIG, EXIT_JUDGE = 0, 1, 2, 4
REGRESSIONS = "regressions"   # виртуальный набор: сценарии с regression из всех наборов


def _ensure_repo_on_path() -> None:
    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))


def _suite_list(known: list[str]):
    def parse(value: str) -> list[str]:
        names = [x.strip() for x in value.split(",") if x.strip()]
        bad = [x for x in names if x not in known]
        if not names or bad or len(set(names)) != len(names):
            raise argparse.ArgumentTypeError(f"наборы из {known} через запятую, без повторов: {value!r}")
        return names
    return parse


def _parser() -> argparse.ArgumentParser:
    from app.eval import integration
    from app.eval.renderers import RENDERERS
    p = argparse.ArgumentParser(description="Интеграционный прогон /chat на Postgres (без сети и LLM)")
    known = [*(integration.suites() or ["chat"]), REGRESSIONS]
    p.add_argument("--suite", default=None, type=_suite_list(known),
                   help="набор или несколько через запятую: " + ", ".join(known)
                        + "; по умолчанию chat, а с --label — все наборы")
    p.add_argument("--format", default="md", choices=list(RENDERERS), help="что печатать в stdout; "
                   "report.{json,md,html} пишутся всегда")
    p.add_argument("--out-dir", type=Path, default=ROOT / "eval" / "runs")
    p.add_argument("--db-url", help="postgresql://user:pass@host:port/db (иначе DATABASE_URL или POSTGRES_*)")
    p.add_argument("--dry-run", action="store_true", help="проверить сценарии без БД")
    p.add_argument("--only", help="только сценарии, в id которых есть подстрока")
    p.add_argument("--label", help="селектор по метке сценария: только сценарии с полем-меткой true "
                                  "(например --label course — сценарии курса из всех наборов)")
    p.add_argument("--judge", action="store_true",
                   help="оценить итоговый маршрут course-сценариев LLM-судьёй (kind=plan, рубрика j2): "
                        "route_judge_mean, route_judge у сценариев, judge_verdicts.json; нужен POLZA_API_KEY")
    p.add_argument("--judge-cache", type=Path, default=None,
                   help="sqlite-кэш судьи маршрута (иначе eval/.cache/judge.sqlite3)")
    p.add_argument("--judge-model", default=None, help="модель судьи маршрута (иначе settings.judge_model)")
    p.add_argument("--judge-max-cost-rub", type=float, default=None,
                   help="бюджет судьи маршрута, ₽ (по умолчанию 3)")
    return p


def _load_suite(suite: str) -> list[dict]:
    """Сценарии набора; regressions — сценарии с непустым regression из всех наборов (в порядке наборов)."""
    from app.eval import integration, regressions
    try:
        if suite != REGRESSIONS:
            return integration.load_scenarios(suite)
        return [s for name in integration.suites() for s in regressions.select(integration.load_scenarios(name))]
    except integration.ScenarioError as exc:
        raise integration.ConfigError(str(exc)) from exc


def source_suite(scenario: dict) -> str:
    """Исходный набор сценария — каталог файла (eval/integration/<набор>/…): от него зависит окружение."""
    return Path(scenario["_path"]).parent.name


def load(suite: str, only: str | None, label: str | None = None, *, missing_ok: bool = False) -> list[dict]:
    from app.eval import integration
    scenarios = _load_suite(suite)
    bad = {s.get("id") or s["_path"]: e for s in scenarios if (e := integration.validate_scenario(s))}
    ids = [s.get("id") for s in scenarios]
    if len(ids) != len(set(ids)):
        bad["<набор>"] = ["повторяющиеся id"]
    if not scenarios or bad:
        raise integration.ConfigError(f"нет сценариев или они невалидны: {bad}")
    if label:
        scenarios = [s for s in scenarios if s.get(label) is True]
        if not scenarios:
            if missing_ok:
                return []
            raise integration.ConfigError(f"--label {label!r}: нет сценариев с меткой {label}: true")
    if only:
        scenarios = [s for s in scenarios if only in s["id"]]
        if not scenarios and not missing_ok:
            raise integration.ConfigError(f"--only {only!r}: нет сценариев с такой подстрокой в id")
    return scenarios


def dry_run(scenarios: list[dict]) -> int:
    for s in scenarios:
        llm = sum(len(step.get("llm") or []) for step in s["steps"])
        print(f"{s['id']}: шагов {len(s['steps'])}, ответов LLM {llm}")
    print(f"сценариев: {len(scenarios)} — валидны", file=sys.stderr)
    return EXIT_OK


async def _execute(db_url: str, scenarios: list[dict], run_dir: Path) -> list[dict]:
    from app.db import engine as app_engine
    from app.eval.integration import ConfigError, Database, IntegrationRunner
    db = Database(db_url)
    try:
        foreign = await db.foreign_users()
        if foreign:
            raise ConfigError(f"в users {foreign} строк не из прогона — БД не тестовая, очищать её нельзя")
        return await IntegrationRunner(db, run_dir).run(scenarios)
    finally:
        await db.dispose()
        # regressions идёт группами по исходным наборам: у каждой свой asyncio.run (свой loop).
        # Engine приложения (`world.catalog` ходит в SessionLocal) нельзя переиспользовать между
        # разными event loop — пул соединений закрываем, следующий loop создаст новые.
        await app_engine.dispose()


async def _ping(db_url: str) -> None:
    from app.eval.integration import Database
    db = Database(db_url)
    try:
        await db.ping()
    finally:
        await db.dispose()


def apply_route_judge(run_dir: Path, results: list[dict], *, cache_path: Path | None = None,
                      model: str | None = None, max_cost_rub: float | None = None) -> dict:
    """Оценить финальные планы course-сценариев (artifacts.jsonl) и записать route_judge в результаты.

    Возвращает свод eval_judge_route/1; пишет run_dir/judge_verdicts.json (как scripts/eval_judge_route.py).
    Строки результата: `route_judge` = {total, scores, cached, cost_rub, model, rubric} или
    `route_judge_error`. Сценарии без финального плана не оцениваются (skipped в judge_verdicts.json)."""
    from app.config import get_settings
    from app.eval import judge as J
    from app.eval import route_judge as RJ
    records = RJ.load_artifacts(run_dir / "artifacts.jsonl")
    course = [r for r in results if isinstance(r.get("course"), dict)]
    targets = []
    for result in course:
        target = RJ.target_from_record(records.get(result["id"]) or {})
        if target is not None:
            targets.append(target)
    chosen_model = model or get_settings().judge_model
    budget = RJ.DEFAULT_MAX_COST_RUB if max_cost_rub is None else max_cost_rub
    outcome = asyncio.run(RJ.judge_targets(targets, model=chosen_model,
                                           cache_path=cache_path or J.DEFAULT_CACHE_PATH,
                                           max_cost_rub=budget))
    by_id = {entry["scenario"]: entry for entry in outcome["verdicts"]}
    entries: list[dict] = []
    for result in course:
        entry = by_id.get(result["id"])
        if entry is None:
            entry = {"scenario": result["id"], "status": "skipped", "reason": "нет финального плана",
                     "total": None, "scores": None, "cached": False, "cost_rub": 0.0, "error": None}
        entries.append(entry)
        if entry["status"] in ("judged", "cached") and entry.get("total") is not None:
            result["route_judge"] = {"total": entry["total"], "scores": entry.get("scores") or {},
                                     "cached": bool(entry.get("cached")), "cost_rub": entry.get("cost_rub"),
                                     "model": entry.get("model") or chosen_model,
                                     "rubric": entry.get("rubric") or J.RUBRIC_VERSION}
        elif entry["status"] == "error":
            result["route_judge_error"] = entry.get("error") or "судья не дал вердикт"
    totals = [float(entry["total"]) for entry in entries
              if isinstance(entry.get("total"), int | float) and not isinstance(entry.get("total"), bool)]
    outcome.update({"verdicts": entries, "route_judge_mean": round(sum(totals) / len(totals), 4) if totals else None,
                    "judged": len(totals), "scenarios": len(entries), "report": str(run_dir / "report.json")})
    (run_dir / "judge_verdicts.json").write_text(json.dumps(outcome, ensure_ascii=False, indent=2) + "\n",
                                                encoding="utf-8")
    for entry in entries:
        if entry["status"] in ("judged", "cached") and entry.get("total") is not None:
            print(f"G2_route {entry['scenario']}: {float(entry['total']):.3f} "
                  f"({'кэш' if entry.get('cached') else 'судья'})", file=sys.stderr)
        elif entry["status"] == "error":
            print(f"G2_route {entry['scenario']}: ОШИБКА СУДЬИ — {entry.get('error')}", file=sys.stderr)
    print(f"G2_route (route_judge_mean): {outcome['route_judge_mean']} по {outcome['judged']} сценариям; "
          f"вызовов судьи {outcome['judge_calls']}, из кэша {outcome['cache_hits']}, "
          f"потрачено {outcome['cost_rub']:.4f} ₽", file=sys.stderr)
    if outcome.get("stop_reason"):
        print(f"БЮДЖЕТ/СТОП: {outcome['stop_reason']}", file=sys.stderr)
    return outcome


def run_suite(suite: str, scenarios: list[dict], db_url: str, out_dir: Path,
              run_id: str, selected: list[dict] | None = None, *, judge: bool = False,
              judge_cache: Path | None = None, judge_model: str | None = None,
              judge_max_cost_rub: float | None = None) -> tuple[dict, list[dict], Path]:
    """Один набор: своё окружение (SUITE_ENV), каталог прогона out_dir/run_id, отчёт report.{json,md,html}.

    regressions — сценарии группами по исходному набору, каждая группа под окружением своего набора, в один
    каталог прогона и один отчёт. selected — сценарии набора до --only (регрессии, которые не запускались)."""
    from app.eval import integration
    from app.eval.renderers import RENDERERS
    run_dir = out_dir.resolve() / run_id
    groups: dict[str, list[dict]] = {}
    for s in scenarios:
        groups.setdefault(source_suite(s) if suite == REGRESSIONS else suite, []).append(s)
    results: list[dict] = []
    head: str | None = None
    for env_suite, group in groups.items():
        with integration.run_environment(db_url, run_dir, env_suite):
            asyncio.run(_ping(db_url))
            head = integration.migrate()
            results += asyncio.run(_execute(db_url, group, run_dir))
    outcome = (apply_route_judge(run_dir, results, cache_path=judge_cache, model=judge_model,
                                 max_cost_rub=judge_max_cost_rub) if judge else None)
    with integration.run_environment(db_url, run_dir, None):
        report = integration.build_report(results, integration.read_events(run_dir), run_id=run_id,
                                          suite=suite, db_url=db_url, alembic_head=head,
                                          selected=selected if selected is not None else scenarios)
    if outcome is not None and report.get("route_judge"):
        report["route_judge"].update({"max_cost_rub": outcome["max_cost_rub"],
                                      "budget_exceeded": outcome["budget_exceeded"],
                                      "stop_reason": outcome["stop_reason"],
                                      "unknown_cost_calls": outcome["unknown_cost_calls"]})
        if outcome["budget_exceeded"]:
            report["warnings"].append("судья маршрута остановлен по бюджету: "
                                      + str(outcome["stop_reason"] or "бюджет исчерпан"))
        if outcome["errors"]:
            report["warnings"].append(f"судья маршрута не оценил {outcome['errors']} сценариев")
    for fmt, renderer in RENDERERS.items():
        (run_dir / f"report.{fmt}").write_text(renderer(dict(report)), encoding="utf-8")
    return report, results, run_dir


def main(argv: list[str] | None = None) -> int:
    _ensure_repo_on_path()
    args = _parser().parse_args(argv)
    import logging
    logging.getLogger("httpx").setLevel(logging.WARNING)   # строка на каждый ASGI-запрос — шум в stdout/stderr
    logging.getLogger("app.prefetch").setLevel(logging.WARNING)   # «prefetch start …» на каждый фоновый поиск
    from app.eval import integration
    from app.eval.renderers import RENDERERS, render
    if args.suite is not None:
        suites: list[str] = args.suite
    elif args.label:   # --label course без --suite: ищем метку во всех наборах
        suites = integration.suites()
    else:
        suites = ["chat"]
    passed = True
    try:
        # --label без --suite: метка ищется во всех наборах; пустые наборы пропускаются
        optional = args.suite is None and bool(args.label)
        loaded = {}
        for suite in suites:
            chosen = load(suite, args.only, args.label, missing_ok=optional)
            if chosen:
                loaded[suite] = chosen
        if not loaded:
            raise integration.ConfigError(f"--label {args.label!r}: нет сценариев с такой меткой")
        if args.judge and not any(s.get("course") is True for group in loaded.values() for s in group):
            raise integration.ConfigError("--judge: нет сценариев course (нужен --suite course или --label course)")
        if args.judge_max_cost_rub is not None and not args.judge_max_cost_rub >= 0:
            raise integration.ConfigError("--judge-max-cost-rub: число ≥ 0")
        suites = list(loaded)
        selected = {suite: _load_suite(suite) for suite in suites}
        if args.dry_run:
            return max(dry_run(scenarios) for scenarios in loaded.values())
        db_url = integration.resolve_db_url(args.db_url, os.environ)
        if db_url is None:
            raise integration.ConfigError("БД не задана: --db-url, DATABASE_URL или POSTGRES_HOST/…")
        base = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ") + "-int-" + uuid.uuid4().hex[:6]
        judge_exit = EXIT_OK
        for suite, scenarios in loaded.items():
            run_id = base if len(suites) == 1 else f"{base}-{suite}"
            report, results, run_dir = run_suite(
                suite, scenarios, db_url, args.out_dir, run_id, selected[suite], judge=args.judge,
                judge_cache=args.judge_cache, judge_model=args.judge_model,
                judge_max_cost_rub=args.judge_max_cost_rub)
            passed = passed and integration.passed(results)
            route = report.get("route_judge") or {}
            if args.judge and route.get("budget_exceeded"):
                judge_exit = EXIT_CONFIG
            if args.judge and route.get("errors") and judge_exit == EXIT_OK:
                judge_exit = EXIT_JUDGE
            print(render(args.format, report), end="")
            print("отчёты: " + ", ".join(str(run_dir / f"report.{fmt}") for fmt in RENDERERS), file=sys.stderr)
    except integration.ConfigError as exc:
        print(f"eval_integration: {exc}", file=sys.stderr)
        return EXIT_CONFIG
    if judge_exit != EXIT_OK:
        return judge_exit
    return EXIT_OK if passed else EXIT_FAILED


if __name__ == "__main__":
    sys.exit(main())
