"""Golden-набор (§6.3 дизайна): загрузка сценариев, проверка схемы и проверка `expect`.

Чистые функции без LLM и сети — их используют `scripts/eval_run.py` и `tests/test_golden_schema.py`.
Сценарии лежат в `eval/golden/<operation>/<scenario_id>.json`, пути фикстур — относительно `eval/`.
"""
from __future__ import annotations

import json
import re
from collections.abc import Iterable, Mapping
from pathlib import Path

from app.eval import checks, regressions

EVAL_DIR = Path(__file__).resolve().parents[2] / "eval"
GOLDEN_DIR = EVAL_DIR / "golden"
SCHEMA_VERSION = 1

# Операции, этапы, итоги и реестры проверок/правил expect — в app/eval/checks.py (один источник правды)
OPERATIONS, AGENT_OPERATIONS = checks.OPERATIONS, checks.AGENT_OPERATIONS
STAGES, OUTCOMES = checks.STAGES, checks.OUTCOMES
TOOLS = ("search_tickets", "search_hotels")
# V1–V5 считаются по плану из ответа, V7a–c и V8 — по событию agent_postcheck.
# V6 (геопокрытие) требует apply_plan и БД — в golden не проверяется (CheckSpec.golden=False).
CHECK_IDS = checks.golden_check_ids()

_TOP_KEYS = {"version", "id", "operation", "description", "input", "tool_fixtures", "expect", "judge", "regression"}
# Виртуальный набор: все сценарии с непустым `regression` (id инцидента, app/eval/regressions.py)
REGRESSIONS_SUITE = "regressions"
_INPUT_KEYS = {"message", "history", "trip", "user_preferences"}
_TRIP_KEYS = {"stage", "brief", "meta", "items", "title", "destination", "plan"}
_EXPECT_KEYS = checks.expect_keys()
_ID = re.compile(r"^[a-z_]+(\.[a-z0-9_]+)+$")


def scenario_paths(root: Path = GOLDEN_DIR) -> list[Path]:
    """Файлы сценариев `<root>/<operation>/<id>.json` в отсортированном порядке."""
    return sorted(Path(root).glob("*/*.json"))


def load_scenarios(root: Path = GOLDEN_DIR, suite: str = "all") -> list[dict]:
    """Сценарии набора (`all`, имя операции или `regressions` — все с непустым `regression`) в стабильном
    порядке; каждому добавляется `_path`."""
    out = []
    for path in scenario_paths(root):
        data = json.loads(path.read_text(encoding="utf-8"))
        data["_path"] = str(path)
        if suite in ("all", data.get("operation")) or suite == REGRESSIONS_SUITE and data.get("regression"):
            out.append(data)
    return out


def validate_scenario(data: Mapping, *, path: Path | None = None, eval_dir: Path = EVAL_DIR) -> list[str]:
    """Список ошибок схемы (пустой — сценарий валиден). Не бросает исключений.

    path — файл сценария (проверяется, что он лежит в golden/<operation>/<id>.json);
    eval_dir — корень, относительно которого ищутся tool_fixtures.
    Каждое нарушение — отдельная строка, например "operation must be one of (…)", "fixture not found: …".
    """
    errors: list[str] = []

    def err(msg: str) -> None:
        errors.append(msg)

    if not isinstance(data, Mapping):
        return ["scenario is not an object"]
    extra = set(data) - _TOP_KEYS - {"_path"}
    if extra:
        err(f"unknown keys: {sorted(extra)}")
    if data.get("version") != SCHEMA_VERSION:
        err("version must be 1")
    sid, op = data.get("id"), data.get("operation")
    if op not in OPERATIONS:
        err(f"operation must be one of {OPERATIONS}")
    if not isinstance(sid, str) or not _ID.match(sid):
        err("id must look like '<operation>.<group>.<name>'")
    elif op in OPERATIONS and not sid.startswith(op + "."):
        err("id must start with operation")
    if path is not None and isinstance(sid, str):
        if path.stem != sid or path.parent.name != op:
            err(f"file must be golden/{op}/{sid}.json")

    inp = data.get("input")
    if not isinstance(inp, Mapping):
        err("input must be an object")
        inp = {}
    if set(inp) - _INPUT_KEYS:
        err(f"unknown input keys: {sorted(set(inp) - _INPUT_KEYS)}")
    if op != "route_description" and not (isinstance(inp.get("message"), str) and inp["message"].strip()):
        err("input.message must be a non-empty string")
    history = inp.get("history", [])
    if not isinstance(history, list) or any(
            not isinstance(m, Mapping) or m.get("role") not in ("user", "assistant")
            or not isinstance(m.get("content"), str) for m in history):
        err("input.history must be a list of {role: user|assistant, content: str}")
    if not isinstance(inp.get("user_preferences", {}), Mapping):
        err("input.user_preferences must be an object")
    trip = inp.get("trip")
    if trip is not None:
        if not isinstance(trip, Mapping):
            err("input.trip must be an object or null")
        else:
            if set(trip) - _TRIP_KEYS:
                err(f"unknown trip keys: {sorted(set(trip) - _TRIP_KEYS)}")
            if trip.get("stage") not in STAGES:
                err(f"input.trip.stage must be one of {STAGES}")
            for key in ("brief", "meta"):
                if not isinstance(trip.get(key, {}), Mapping):
                    err(f"input.trip.{key} must be an object")
            if not isinstance(trip.get("items", []), list):
                err("input.trip.items must be a list")
    # route_intent (LLM-ветка брифа) — единственная новая операция без поездки на входе.
    if op in AGENT_OPERATIONS + ("chat_answer", "dialogue_actions", "route_edit_intent", "semantic_edit",
                                 "chat_web_search", "map_web_search", "course_plan") and not isinstance(trip, Mapping):
        err(f"{op} requires input.trip")
    if op == "route_description":
        plan = (trip or {}).get("plan") if isinstance(trip, Mapping) else None
        if not isinstance(plan, Mapping) or not plan.get("days"):
            err("route_description requires input.trip.plan with days")

    fixtures = data.get("tool_fixtures", {})
    if not isinstance(fixtures, Mapping):
        err("tool_fixtures must be an object")
        fixtures = {}
    for tool, rel in fixtures.items():
        if tool not in TOOLS:
            err(f"unknown tool fixture: {tool}")
        if not isinstance(rel, str) or not rel.startswith("fixtures/") or ".." in rel:
            err(f"fixture path must be fixtures/…: {rel!r}")
        elif not (eval_dir / rel).is_file():
            err(f"fixture not found: {rel}")
    if fixtures and op not in AGENT_OPERATIONS:
        err("tool_fixtures only for agent operations")

    exp = data.get("expect")
    if not isinstance(exp, Mapping):
        err("expect must be an object")
        exp = {}
    if set(exp) - checks.expect_keys():
        err(f"unknown expect keys: {sorted(set(exp) - checks.expect_keys())}")
    for rule in checks.EXPECT_RULES:
        errors.extend(rule.validate(exp.get(rule.key, rule.default), data))
    errors.extend(regressions.validate(data))
    if not isinstance(data.get("judge"), bool):
        err("judge must be bool")
    elif data["judge"] and op == "chat_intent":
        err("chat_intent is not judged")
    return errors


def check_expect(expect: Mapping, observed: Mapping) -> list[str]:
    """Невыполненные ожидания (пусто — сценарий пройден).

    observed: outcome, stage_out, intent, plan_days (None — плана нет), checks (dict id→bool),
    reply, calls, cost_rub. Отсутствующее наблюдение для заданного ожидания — провал.
    """
    failed: list[str] = []
    for rule in checks.EXPECT_RULES:
        failed += rule.check(expect.get(rule.key, rule.default), observed)
        if rule.stop_on_error and observed.get("outcome") == "error":
            break
    return failed


def checks_from_postcheck(event: Mapping | None) -> dict[str, bool]:
    """V7a–c и V8 из события agent_postcheck по реестру checks.CHECKS (source="postcheck")."""
    if not event:
        return {}
    return {cid: bool(spec.fn(event)) for cid, spec in checks.checks_by_source("postcheck")}


def fixture_paths(scenarios: Iterable[Mapping]) -> set[str]:
    """Пути фикстур поиска (относительно eval/), на которые ссылаются сценарии."""
    return {rel for s in scenarios for rel in (s.get("tool_fixtures") or {}).values()}
