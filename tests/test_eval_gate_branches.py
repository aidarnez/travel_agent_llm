"""Ветки валидатора политики гейта и извлечения значений (app/eval/gate.py), не покрытые test_eval_gate.py."""
import pytest

from app.eval import gate as G


def _policy(*gates):
    return {"version": G.POLICY_VERSION, "gates": list(gates)}


GOOD = {"id": "pass", "metric": "G1_pass_rate", "blocking": True, "max_drop_pp": 5}


def test_valid_policy_has_no_errors():
    assert G.validate_policy(_policy(GOOD)) == []


@pytest.mark.parametrize("gate", [None, "pass", ["id"], 3])
def test_gate_not_an_object(gate):
    assert G.validate_policy(_policy(GOOD, gate)) == ["gates[1]: не объект"]


@pytest.mark.parametrize("gid", [None, "", 7])
def test_gate_without_id(gid):
    errors = G.validate_policy(_policy({**GOOD, "id": gid}))
    assert errors == ["gates[0]: нет id"]


def test_duplicate_id_and_errors_name_the_gate():
    errors = G.validate_policy(_policy(GOOD, {**GOOD, "blocking": "yes"}))
    assert errors == ["gates[1]: повтор id 'pass'", "gates[1]: blocking должен быть true/false"]
    errors = G.validate_policy(_policy({**GOOD, "id": "g2", "max_drop_pp": -1}))
    assert errors == ["gate g2: max_drop_pp должен быть числом ≥ 0, есть -1"]


def test_metric_value_without_report():
    assert G.metric_value(None, "G1_pass_rate") is None
    assert G.metric_value({}, "G1_pass_rate") is None


def test_metric_value_falls_back_to_legacy_metrics_key():
    report = {"schema": "eval_run/2", "metrics": {"custom_metric": 0.5}}
    assert G.metric_value(report, "custom_metric") == 0.5
    assert G.metric_value(report, "missing") is None


def test_paired_values_non_scenario_metric_uses_whole_report():
    report = {"scenarios": {"s": {"pass_rate": 1.0}}, "metrics": {"custom_metric": 3}}
    baseline = {"scenarios": {"s": {"pass_rate": 1.0}}, "metrics": {"custom_metric": 2.5}}
    assert G.paired_values(report, baseline, "custom_metric") == (3.0, 2.5, None)
    # метрика по сценариям, но у baseline их нет — тоже значения отчётов целиком
    assert G.paired_values(report, {"metrics": {}}, "G1_pass_rate")[2] is None
