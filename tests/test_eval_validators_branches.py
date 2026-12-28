"""Защитные ветки проверок V1–V8 (app/eval/validators.py): на неожиданных данных проверка не роняет запрос,
а считается непройденной (или пропускается)."""
from types import SimpleNamespace

from app.eval import validators as V


class _Boom:
    """Объект, у которого чтение любого поля бросает RuntimeError (а не AttributeError)."""

    def __getattr__(self, name):
        raise RuntimeError(name)


def _day(n, *titles):
    return {"day": n, "items": [{"kind": "place", "title": t, "location_name": "x"} for t in titles]}


def test_non_iterable_days_are_empty():
    checks = {c.id: c for c in V.check_plan({"days": 5}, expected_days=2)}
    assert checks["V1"].passed is False and checks["V1"].detail == "days=0 expected=2"


def test_plan_whose_days_cannot_be_read():
    checks = V.check_plan(_Boom(), expected_days=3)
    assert [(c.id, c.passed, c.detail) for c in checks] == [
        ("V2", False, "error"), ("V3", False, "error"), ("V4", False, "error"), ("V5", False, "error")]


def test_check_failing_on_data_is_error_not_exception():
    plan = SimpleNamespace(days=[_Boom()])
    checks = {c.id: (c.passed, c.detail) for c in V.check_plan(plan, expected_days=None)}
    assert "V1" not in checks                     # дней в брифе нет — V1 пропущена
    assert checks["V2"] == (False, "error")
    assert checks["V5"] == (False, "error")


def test_v5_ignores_items_without_title():
    plan = {"days": [_day(1, "Кремль", ""), _day(2, "", "Музей")]}
    v5 = next(c for c in V.check_plan(plan, expected_days=2) if c.id == "V5")
    assert (v5.passed, v5.detail) == (True, "")
    plan = {"days": [_day(1, "Кремль", "Музей"), _day(2, "кремль ", "Парк")]}
    v5 = next(c for c in V.check_plan(plan, expected_days=2) if c.id == "V5")
    assert (v5.passed, v5.detail) == (False, "duplicates=1")


def test_check_geo_error_and_no_places():
    assert V.check_geo([_Boom()]) == (V.Check("V6", False, "error"), None)
    assert V.check_geo([{"kind": "transport"}]) == (V.Check("V6", True, "no_places"), None)


def test_count_unknown_ids_error_is_zero():
    assert V.count_unknown_ids(_Boom(), {"hotels": [{"id": 1}]}, {}, {}) == 0
    output = {"hotel_ids": [1, 2], "ticket_ids": ["t1"], "ticket_choice_ids": ["t0", "t9"]}
    searches = {"outbound": {"items": [{"id": "t1"}]}}
    shown = {"outbound": {"items": [{"id": "t0"}]}}
    assert V.count_unknown_ids(output, {"hotels": [{"id": 1}]}, searches, shown) == 2   # 2 и t9


def test_as_flags_on_bad_checks_is_empty():
    assert V.as_flags([object()]) == {}
    assert V.as_flags([V.Check("V1", 1)]) == {"V1": True}
