"""Защитные ветки учёта LLM (app/llm_obs.py), не покрытые test_llm_obs.py: учёт никогда не роняет вызов LLM,
события качества на битых данных молча не пишутся, исходы операций. Без сети."""
import asyncio
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from app import llm_obs
from app.llm import LLMError
from app.llm_obs import Price, Usage


class _Boom:
    """Чтение любого атрибута бросает RuntimeError (getattr(obj, k, None) его не глотает)."""

    def __getattr__(self, name):
        raise RuntimeError(name)


@pytest.fixture
def emitted():
    with patch.object(llm_obs, "_emit") as emit:
        yield emit


def test_usage_parsers_never_raise():
    assert llm_obs.usage_from_openai(_Boom()) == Usage()
    assert llm_obs.usage_from_payload({"usage": _Boom()}) == Usage()
    assert llm_obs.usage_from_payload("not a dict") == Usage()
    assert llm_obs.usage_from_payload({"usage": {"prompt_tokens": 5, "cost_rub": 0.1}}) == Usage(
        input_tokens=5, provider_cost=0.1)


def test_settings_unavailable_is_none():
    with patch("app.config.get_settings", side_effect=RuntimeError("no env")):
        assert llm_obs._settings() is None


def test_call_fields_table_price_without_web_search_is_not_partial():
    price = Price(input_per_m=1000, output_per_m=2000)
    with patch.object(llm_obs, "price_for", return_value=(price, "table")):
        fields = llm_obs.call_fields("m", Usage(input_tokens=1000, output_tokens=500), label="agent_turn",
                                     transport="httpx")
        assert fields["cost_source"] == "table" and fields["cost_rub"] == 2.0
        assert "cost_partial" not in fields
        partial = llm_obs.call_fields("m", Usage(input_tokens=1000, web_search_requests=1), label="x",
                                      transport="httpx")
        assert partial["cost_partial"] is True


def test_register_prompt_hash_is_used_in_call_fields():
    digest = llm_obs.register_prompt("test_op_branches", "system", "user {x}")
    assert len(digest) == 12 and digest == llm_obs.register_prompt("test_op_branches", "system", "user {x}")
    assert digest != llm_obs.register_prompt("test_op_branches_2", "system", "user {y}")
    with patch.object(llm_obs, "price_for", return_value=(None, "unknown")):
        fields = llm_obs.call_fields("m", Usage(), label="test_op_branches", transport="openai")
    assert fields["prompt_hash"] == digest


def test_failed_call_fields_never_raise():
    with patch.object(llm_obs, "runtime_fingerprint", side_effect=RuntimeError("boom")):
        assert llm_obs.failed_call_fields("agent_turn", "httpx") == {}
    fields = llm_obs.failed_call_fields("agent_turn", "httpx")
    assert (fields["operation"], fields["cost_rub"], fields["cost_source"]) == ("agent_turn", None, "unknown")


def test_trace_add_call_with_bad_fields_counts_call_only():
    op = llm_obs.OperationTrace("agent_turn")
    op.add_call(None)
    op.add_call({"cost_rub": True})
    op.add_call({"cost_rub": 0.25})
    record = op.record()
    assert (record["calls"], record["cost_unknown_calls"], record["cost_rub"]) == (3, 1, 0.25)


def test_current_operation_and_outcomes(emitted):
    assert llm_obs.current_operation() is None
    with llm_obs.operation("agent_turn", trip_id=7) as op:
        assert llm_obs.current_operation() is op
        llm_obs.note_retry()
        llm_obs.add_call({"cost_rub": 0.1})
    assert llm_obs.current_operation() is None
    record = emitted.call_args.kwargs
    assert emitted.call_args.args == ("llm_operation_completed",)
    assert (record["outcome"], record["retries"], record["calls"], record["trip_id"]) == ("ok", 1, 1, 7)
    for exc, outcome in ((LLMError("bad json"), "llm_error"), (ValueError("x"), "error"),
                         (asyncio.CancelledError(), "cancelled")):
        with pytest.raises(type(exc)), llm_obs.operation("agent_turn"):
            raise exc
        assert emitted.call_args.kwargs["outcome"] == outcome
    # вне операции учёт — no-op
    llm_obs.add_call({"cost_rub": 1})
    llm_obs.note_retry()


def test_operation_survives_broken_record():
    with patch.object(llm_obs.OperationTrace, "record", side_effect=RuntimeError("boom")), \
            llm_obs.operation("agent_turn") as op:
        op.calls = 1
    assert llm_obs.current_operation() is None


def test_emit_swallows_perf_errors():
    with patch("app.perf.event", side_effect=OSError("disk full")) as event:
        llm_obs._emit("trip_created", trip_id=1)
    event.assert_called_once_with("trip_created", trip_id=1)


def test_quality_events_on_bad_data_are_dropped(emitted):
    llm_obs.record_agent_postcheck("ideas", _Boom(), None, 0, forced_plan=False)
    llm_obs.record_trip_planned(1, None, 5, route_source="llm", expected_days=2, first=True)
    llm_obs.record_trip_created(1, entry=["chat"])
    llm_obs.record_web_search_result(cards_proposed="много", cards_verified=1, status="ok")
    emitted.assert_not_called()


def test_quality_events_normalize_values(emitted):
    llm_obs.record_trip_created(1, entry="telegram")
    assert emitted.call_args.kwargs == {"trip_id": 1, "entry": "unknown"}
    llm_obs.record_web_search_result(cards_proposed=-2, cards_verified=3, status="weird")
    assert emitted.call_args.kwargs == {"cards_proposed": 0, "cards_verified": 3, "status": "error"}
    before = SimpleNamespace(stage="ideas", reply="a? b?", quick_replies=["x", "y"])
    after = SimpleNamespace(stage="transport", reply="a?", quick_replies=["x"])
    llm_obs.record_agent_postcheck("ideas", before, after, 2, forced_plan=True)
    assert emitted.call_args.kwargs == {"stage": "ideas", "stage_model": "ideas", "stage_out": "transport",
                                        "reply_trimmed": True, "quick_replies_in": 2, "quick_replies_out": 1,
                                        "unknown_ids": 2, "forced_plan": True}
