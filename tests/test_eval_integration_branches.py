"""Чистые помощники интеграционного eval (app/eval/integration.py) без БД и сети: загрузка наборов, схема сценария,
подстановка переменных, проверки ответа/поездки/событий."""
import copy

import pytest

from app.eval import integration as I

BASE = {"version": 1, "id": "x", "steps": [{"request": {"method": "GET", "path": "/trips"}}]}


def _with_step(**step):
    s = copy.deepcopy(BASE)
    s["steps"][0].update(step)
    return s


def _errors(s):
    return I.validate_scenario(s)


def test_base_scenario_is_valid():
    assert _errors(BASE) == []


# ---------- наборы ----------

def test_suites_of_missing_root_and_fixture_dir(tmp_path):
    assert I.suites(tmp_path / "nope") == []
    for name in ("fixtures", "routes", "empty"):
        (tmp_path / name).mkdir()
    (tmp_path / "fixtures" / "a.json").write_text("{}", encoding="utf-8")
    (tmp_path / "routes" / "a.json").write_text("{}", encoding="utf-8")
    assert I.suites(tmp_path) == ["routes"]


@pytest.mark.parametrize(("text", "message"), [("{oops", "a.json: не JSON"), ("[1]", "a.json: сценарий — не объект")])
def test_load_scenarios_rejects_bad_files(tmp_path, text, message):
    (tmp_path / "s").mkdir()
    (tmp_path / "s" / "a.json").write_text(text, encoding="utf-8")
    with pytest.raises(I.ScenarioError, match=message):
        I.load_scenarios("s", tmp_path)


# ---------- схема ----------

def test_scenario_top_level():
    errors = _errors({**BASE, "tutu": "yes", "id": "", "expect_planned": [1], "surprise": 1})
    assert "tutu: bool (MCP Туту отвечает фикстурами fixtures/tutu)" in errors
    assert "id: непустая строка" in errors
    assert "expect_planned: [{поле события trip_planned[_min|_max]: значение}, …]" in errors
    assert "неизвестные поля ['surprise']" in errors
    assert _errors({**BASE, "steps": []})[-1] == "steps: непустой список"


def test_step_shape():
    s = copy.deepcopy(BASE)
    s["steps"].append("GET /trips")
    assert _errors(s) == ["steps[1]: объект"]
    errors = _errors(_with_step(request={"method": "POST", "path": "/chat", "json": "текст"}, save={"id": 1},
                                extra=True))
    assert errors == ["steps[0].request.json: объект", "steps[0].save: {переменная: путь.в.ответе}",
                      "steps[0]: неизвестные поля ['extra']"]


@pytest.mark.parametrize(("entry", "message"), [
    ({"label": "agent_turn", "response": "текст"}, "steps[0].llm[0].response: объект (JSON ответа модели)"),
    ({"label": "agent_turn", "raw": {"a": 1}}, "steps[0].llm[0].raw: строка"),
    ({"label": "agent_turn", "error": 5}, "steps[0].llm[0].error: строка"),
    ({"label": "agent_turn", "response": {}, "delay": 1}, "steps[0].llm[0]: неизвестные поля ['delay']"),
    ("agent_turn", "steps[0].llm[0]: объект"),
])
def test_llm_entries(entry, message):
    assert _errors(_with_step(llm=[entry])) == [message]
    assert _errors(_with_step(llm={"label": "x"})) == ["steps[0].llm: список"]


@pytest.mark.parametrize(("expect", "message"), [
    ("ok", "steps[0].expect: объект"),
    ({"json": ["a"]}, "steps[0].expect.json: {путь.через.точки: значение}"),
    ({"db_trip": {}}, "steps[0].expect.db_trip: {поле строки trips (meta.путь): значение}"),
    ({"items": {"no_invented_coords": False}}, "steps[0].expect.items.no_invented_coords: true"),
])
def test_expect_fields(expect, message):
    assert _errors(_with_step(expect=expect)) == [message]


def test_web_entry_not_object():
    s = _with_step(web=["chat"])
    s["sources"] = {"web": True}
    assert _errors(s) == ["steps[0].web[0]: объект"]


# ---------- шаблоны ----------

def test_render_template_unknown_variable():
    with pytest.raises(I.ScenarioError, match="неизвестная переменная \\{trip_id\\}"):
        I.render_template("{trip_id}", {})
    with pytest.raises(I.ScenarioError, match="неизвестная переменная \\{trip_id\\}"):
        I.render_template(["/trips/{trip_id}"], {})
    assert I.render_template([{"n": 3}, None], {}) == [{"n": 3}, None]


# ---------- проверки ----------

def test_check_trip_mismatches():
    trip = {"status": "draft", "items": [{"day": 1, "position": 0, "title": "A"}, {"day": 1, "position": 1,
                                                                                    "title": "B"}]}
    assert I.check_trip(None, {"items": 1}) == ["trip: нет поездки в ответе"]
    assert I.check_trip(trip, {"status": "planned", "items": 3, "items_max": 1, "titles": ["B", "A"]}) == [
        "trip.status='draft', ожидали 'planned'", "trip.items=2, ожидали 3", "trip.items=2 > 1",
        "trip.titles=['A', 'B'], ожидали ['B', 'A']"]


def test_check_response_reply_detail_and_len():
    expect = {"reply_contains": "Казань", "detail_contains": "нет плана"}
    assert I.check_response(expect, 200, {"reply": "Сочи", "detail": None}) == [
        "reply без 'Казань'", "detail=None без 'нет плана'"]
    assert I.check_response({"len": 2}, 200, [{"role": "user"}]) == ["len=1, ожидали 2"]
    assert I.check_response({"len": 2}, 200, {}) == ["ответ — не список"]


def test_check_flags_and_planned_empty_expectations():
    assert I.check_flags([], [{"event": "trip_planned"}]) == []
    assert I.check_planned([], [{"event": "trip_planned"}]) == []
    assert I.check_flags(["V1"], []) == ["нет trip_planned для expect_checks"]
