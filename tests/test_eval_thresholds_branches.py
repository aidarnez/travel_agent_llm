"""Ветки порогов алертов (app/eval/thresholds.py): переопределение dims, выключенный порог, порог без warn,
нулевая база, «*» по словарю, форматирование единиц."""
import pytest

from app.eval import thresholds as T


def test_override_dims_and_validation():
    out = T.apply_overrides(T.DEFAULT_THRESHOLDS, {"T1": {"dims": ["agent_turn"]}, "T6": {"dims": None}})
    by = {t.name: t for t in out}
    assert by["T1"].dims == ("agent_turn",) and by["T6"].dims == ()
    with pytest.raises(ValueError, match="unknown threshold 'T99'"):
        T.apply_overrides(T.DEFAULT_THRESHOLDS, {"T99": {"warn": 1}})
    with pytest.raises(ValueError, match="threshold T1: allowed fields"):
        T.apply_overrides(T.DEFAULT_THRESHOLDS, {"T1": {"metric_path": "x"}})
    assert T.load_thresholds(env_json={"Q2": {"enabled": False}})[-1].enabled is False


def test_disabled_threshold_is_neither_checked_nor_skipped():
    t = T.Threshold("X", "totals.v", critical=1, enabled=False)
    assert T.evaluate([t], {"totals": {"v": 5}}) == ([], [])


def test_critical_only_threshold_and_star_over_mapping():
    t = T.Threshold("X", "turns.*.v", critical=10, title="v")     # warn не задан
    alerts, skipped = T.evaluate([t], {"turns": {"a": {"v": 5}, "b": {"v": 11}, "c": {"v": "n/a"}}})
    assert [(a.label, a.level, a.value) for a in alerts] == [("b", "critical", 11)]
    assert skipped == []


def test_baseline_zero_or_missing_is_skipped():
    t = T.Threshold("C", "turns.*.cost", warn=2.0, critical=3.0, baseline=True, unit="x")
    report = {"turns": {"a": {"cost": 5.0}, "b": {"cost": 4.0}}}
    baseline = {"turns": {"a": {"cost": 0}}}                      # a — нулевая база, b — базы нет
    alerts, skipped = T.evaluate([t], report, baseline=baseline)
    assert alerts == [] and skipped == ["C: нет данных"]
    alerts, _ = T.evaluate([t], report, baseline={"turns": {"a": {"cost": 2.0}, "b": {"cost": 1.0}}})
    assert [(a.label, a.level, a.value, a.baseline_value) for a in alerts] == [("b", "critical", 4.0, 1.0),
                                                                             ("a", "warn", 2.5, 2.0)]


def test_samples_for_missing_label_count_as_zero():
    t = T.Threshold("S", "groups.*.rate", critical=0.1, samples_path="groups.*.calls", min_samples=1)
    report = {"groups": [{"key": "g", "rate": 0.5}]}               # calls нет → выборка 0
    assert T.evaluate([t], report) == ([], ["S: нет данных (или выборка < 1)"])


@pytest.mark.parametrize(("value", "unit", "text"), [
    (0.123, "ratio", "12.3%"), (1500, "ms", "1.5 с"), (2.0, "x", "2.00×"), (-0.2, "score", "-0.20"),
    (7, "count", "7"),
])
def test_format_value(value, unit, text):
    assert T.format_value(value, unit) == text


def test_status_levels():
    warn = T.Alert("A", "warn", None, 1, 1, "above", "", "ratio")
    crit = T.Alert("B", "critical", None, 1, 1, "above", "", "ratio")
    assert T.status([]) == "ok" and T.status([warn]) == "warn" and T.status([warn, crit]) == "critical"
