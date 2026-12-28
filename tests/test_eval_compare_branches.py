"""Предупреждения сравнения A/B (app/eval/compare.py), не покрытые test_eval_compare.py."""
from app.eval import compare as C


def _report(run_id="run-1", model="m/a", **extra):
    return {"schema": "eval_run/2", "run_id": run_id, "suite": "all", "model": model, "judge_model": "judge/x",
            "rubric": "j1", "repeats": 1, "completed": True,
            "scenarios": {"agent_turn.a": {"operation": "agent_turn", "pass_rate": 1.0, "judge": 4.0,
                                           "cost_rub": 0.1}}, **extra}


def test_same_run_compared_with_itself_is_warned():
    a = _report()
    result = C.compare(a, dict(a), run_id="cmp")
    assert "A и B — один и тот же прогон" in result["warnings"]
    assert result["common_scenarios"] == 1


def test_different_runs_of_same_model_are_not_the_same_run():
    result = C.compare(_report(), _report(run_id="run-2"), run_id="cmp")
    assert "A и B — один и тот же прогон" not in result["warnings"]
    assert result["warnings"] == []


def test_same_run_id_without_model_is_not_flagged():
    a = _report(model=None)
    assert "A и B — один и тот же прогон" not in C.compare(a, dict(a), run_id="cmp")["warnings"]
