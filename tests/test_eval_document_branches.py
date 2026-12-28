"""Ветки модели документа отчёта (app/eval/renderers/document.py): форматирование, вердикт сравнения, раздел
регрессий, веб-поиск и брони интеграционного отчёта, неблокирующий провал гейта."""
from app.eval.renderers import document as D


def _texts(blocks) -> str:
    out = []
    for b in blocks:
        if isinstance(b, D.Table):
            out += [" | ".join(map(str, row)) for row in b.rows]
        else:
            out.append(getattr(b, "text", ""))
    return "\n".join(out)


def _table(blocks, name):
    return next(b for b in blocks if isinstance(b, D.Table) and b.name == name)


def test_fmt_bool_and_empty_share():
    assert (D.fmt(True), D.fmt(False, "count")) == ("True", "False")
    assert D.fmt({}, "share") == "—"
    assert D.fmt(1500.0, "ms") == "1500" and D.fmt(1.5, "ms") == "1.5"
    assert D.fmt_ci(None) == "—" and D.fmt_ci([0.1, 0.9]) == "[0.100; 0.900]"


def test_comparison_lists_newly_failing_and_passing():
    cmp_ = {"baseline": "run-0", "baseline_model": "m", "common_scenarios": 3,
            "newly_failing": ["agent_turn.a", "agent_turn.b"], "newly_passing": ["chat_intent.c"],
            "warning": "наборы отличаются"}
    blocks = D._comparison(cmp_)
    paragraph = next(b for b in blocks if isinstance(b, D.Paragraph))
    assert "Стали падать: agent_turn.a, agent_turn.b." in paragraph.text
    assert "Стали проходить: chat_intent.c." in paragraph.text
    assert isinstance(blocks[-1], D.Callout) and blocks[-1].text == "наборы отличаются"
    plain = D._comparison({"baseline": "run-0"})
    assert "Стали" not in next(b for b in plain if isinstance(b, D.Paragraph)).text


def test_tool_and_title_by_schema():
    assert D.tool({"schema": "eval_gate/1"}) == "eval_gate"
    assert D.tool({"schema": "eval_compare/1"}) == "eval_compare"
    assert D.tool({"schema": "eval_integration/1"}) == "eval_integration"
    assert D.tool({"schema": "eval_run/2"}) == "eval_run"
    assert D.title({"schema": "eval_gate/1", "passed": False, "report_run_id": "r1"}) == "Гейт качества: нельзя (r1)"


def test_regressions_problems_callout():
    reg = {"count": 2, "pass_rate": 1.0, "rows": [], "known_failures": [],
           "coverage": {"incidents": 10, "covered": ["R1"], "missing": ["R2", "R3"]},
           "not_run": ["agent_turn.x"], "xpass": ["agent_turn.y"]}
    blocks = D._regressions({"regressions": reg})
    callout = blocks[-1]
    assert isinstance(callout, D.Callout)
    assert callout.text == ("**Регрессии:** не запускались: `agent_turn.x`; инциденты без сценария: R2, R3; "
                            "known_failure прошёл (снять пометку): `agent_turn.y`")
    assert "инцидентов с покрытием 1/10" in _texts(blocks)
    assert D._regressions({}) == []


def test_integration_web_skips_scenarios_without_web():
    report = {"web": {"requests": 2, "missing": ["негативный кэш"]},
              "scenarios": {"routes.a": {"pass_rate": 1.0},
                            "web.b": {"web_requests": 2, "web_statuses": {"ok": 1}, "web_skipped": ["cached"],
                                      "pass_rate": 1.0}}}
    blocks = D._integration_web(report)
    rows = _table(blocks, "web").rows
    assert [r[0] for r in rows] == ["`web.b`"]
    assert rows[0][6] == "ok×1, skipped:cached"
    assert "ни один сценарий не проверил негативный кэш" in blocks[-1].text


def test_integration_bookings_skips_scenarios_without_mcp():
    report = {"bookings": {"mcp_calls": 1, "checked": {"cache": True, "refresh": False}, "missing": []},
              "scenarios": {"routes.a": {"pass_rate": 1.0},
                            "bookings.b": {"mcp_requests": 1, "mcp_by_tool": {"search_rail": 1},
                                           "pass_rate": 0.0, "known_failure": True}}}
    blocks = D._integration_bookings(report)
    rows = _table(blocks, "bookings").rows
    assert [r[0] for r in rows] == ["`bookings.b`"]
    assert rows[0][2] == "search_rail×1" and rows[0][-1] == "xfail (известное)"
    summary = dict(_table(blocks, "bookings-summary").rows)
    assert summary["проверено: кэш, refresh, выбор, деградация"] == "cache да, refresh **нет**"
    assert not any(isinstance(b, D.Callout) for b in blocks)


def test_gate_rows_non_blocking_failure():
    gate = {"gates": [
        {"id": "cost", "target": "G3", "rule": "max_rub", "value": 1.5, "baseline": 1.0, "status": "fail",
         "blocking": False, "threshold_text": "≤ 1 ₽"},
        {"id": "pass", "target": "G1", "rule": "max_drop_pp", "value": 0.9, "status": "fail", "blocking": True},
        {"id": "reg", "target": "regressions", "rule": "max", "value": 0, "status": "skip", "blocking": True},
    ]}
    rows = D._gate_rows(gate)
    assert rows[0] == ("`cost`", "`G3`", "1.5000 (baseline 1.0000)", "≤ 1 ₽", "fail (не блокирует)", "нет", "—")
    assert rows[1][4] == "**FAIL**" and rows[1][5] == "да"
    assert rows[2][2] == "0" and rows[2][4] == "skip"
