"""Учёт usage и стоимости LLM (app/llm_obs.py). Без сети."""
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from openai.types import CompletionUsage

from app import llm_obs
from app.llm_obs import Price, Usage

FIXTURE_PRICES = Path(__file__).parent / "fixtures" / "llm_logs" / "llm_prices.json"
FLASH = Price(input_per_m=17.982, output_per_m=59.94, cached_per_m=3.5964)


class _Settings(unittest.TestCase):
    """Подменяет настройки llm_obs: файл цен и переопределения."""

    def use_settings(self, prices=None, overrides=None, **extra):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = Path(tmp.name) / "llm_prices.json"
        if prices is not None:
            path.write_text(json.dumps({"currency": "RUB", "models": prices}))
        settings = SimpleNamespace(llm_prices_path=str(path), llm_price_overrides=overrides or {}, **extra)
        patcher = patch("app.llm_obs._settings", return_value=settings)
        patcher.start()
        self.addCleanup(patcher.stop)
        llm_obs._prices_cache.clear()
        llm_obs.runtime_fingerprint.cache_clear()
        self.addCleanup(llm_obs.runtime_fingerprint.cache_clear)
        return settings


class CostTests(_Settings):
    def test_cost_provider_reported_wins_over_table(self):
        self.use_settings({"m": {"input_per_m": 1000, "output_per_m": 1000}})
        usage = Usage(input_tokens=250, output_tokens=214, web_search_requests=1, provider_cost=0.5163875)
        cost, source, estimate = llm_obs.call_cost("m", usage)
        # Веб-поиск уже внутри cost_rub провайдера — ничего не добавляется
        self.assertEqual((cost, source), (0.5163875, "provider"))
        self.assertAlmostEqual(estimate, (250 + 214) * 1000 / 1e6)

    def test_cost_cached_tokens_not_double_counted(self):
        usage = Usage(input_tokens=1000, cached_tokens=400, output_tokens=100)
        # 600 × 17.982 + 400 × 3.5964 + 100 × 59.94 = 10789.2 + 1438.56 + 5994 = 18221.76 (₽ × 1e6)
        self.assertAlmostEqual(llm_obs.estimate_cost(usage, FLASH), 0.01822176, places=10)

    def test_cost_reasoning_not_added_twice(self):
        plain = Usage(input_tokens=100, output_tokens=500)
        thinking = Usage(input_tokens=100, output_tokens=500, reasoning_tokens=400)
        self.assertEqual(llm_obs.estimate_cost(plain, FLASH), llm_obs.estimate_cost(thinking, FLASH))

    def test_cost_cached_price_missing_falls_back_to_input_price(self):
        price = Price(input_per_m=10, output_per_m=20)
        usage = Usage(input_tokens=1000, cached_tokens=400, output_tokens=0)
        self.assertAlmostEqual(llm_obs.estimate_cost(usage, price), 1000 * 10 / 1e6)

    def test_cost_web_search_requests_priced(self):
        price = Price(input_per_m=10, output_per_m=20, web_search=0.5, request=0.01)
        usage = Usage(input_tokens=1000, output_tokens=1000, web_search_requests=2)
        self.assertAlmostEqual(llm_obs.estimate_cost(usage, price), 0.01 + 0.02 + 1.0 + 0.01)

    def test_cost_partial_when_search_price_missing(self):
        self.use_settings({"m": {"input_per_m": 10, "output_per_m": 20}})
        fields = llm_obs.call_fields("m", Usage(input_tokens=1000, output_tokens=0, web_search_requests=1),
                                     label="map_web_search", transport="httpx")
        self.assertEqual(fields["cost_source"], "table")
        self.assertTrue(fields["cost_partial"])
        self.assertAlmostEqual(fields["cost_rub"], 0.01)
        with_provider = llm_obs.call_fields("m", Usage(web_search_requests=1, provider_cost=0.5),
                                            label="map_web_search", transport="httpx")
        self.assertNotIn("cost_partial", with_provider)

    def test_cost_unknown_model_returns_none_and_unknown_source(self):
        self.use_settings({"m": {"input_per_m": 10, "output_per_m": 20}})
        self.assertEqual(llm_obs.call_cost("other/model", Usage(input_tokens=10)), (None, "unknown", None))
        fields = llm_obs.call_fields("other/model", Usage(input_tokens=10), label="agent_turn", transport="sdk")
        self.assertIsNone(fields["cost_rub"])
        self.assertEqual(fields["cost_source"], "unknown")

    def test_override_beats_table(self):
        self.use_settings({"m": {"input_per_m": 10, "output_per_m": 20}},
                          overrides={"m": {"input_per_m": 100, "output_per_m": 200}})
        price, source = llm_obs.price_for("m")
        self.assertEqual((price.input_per_m, source), (100, "override"))
        cost, source, _ = llm_obs.call_cost("m", Usage(input_tokens=1000, output_tokens=0))
        self.assertEqual(source, "override")
        self.assertAlmostEqual(cost, 0.1)


class UsageTests(unittest.TestCase):
    def test_provider_cost_rejects_nan_negative_bool(self):
        for bad in (float("nan"), float("inf"), -0.1, True, "0.5", None):
            self.assertIsNone(llm_obs.usage_from_payload({"usage": {"cost_rub": bad}}).provider_cost, bad)
        # cost_rub — источник правды, cost — запасной
        self.assertEqual(llm_obs.usage_from_payload({"usage": {"cost_rub": 0.2, "cost": 0.3}}).provider_cost, 0.2)
        self.assertEqual(llm_obs.usage_from_payload({"usage": {"cost_rub": True, "cost": 0.3}}).provider_cost, 0.3)
        self.assertEqual(llm_obs.usage_from_payload({"usage": {"cost": 0}}).provider_cost, 0.0)

    def test_usage_from_openai_missing_details(self):
        usage = llm_obs.usage_from_openai(CompletionUsage(prompt_tokens=10, completion_tokens=5, total_tokens=15))
        self.assertEqual(usage, Usage(input_tokens=10, output_tokens=5))
        self.assertEqual(llm_obs.usage_from_openai(None), Usage())

    def test_usage_from_openai_reads_model_extra_cost(self):
        raw = CompletionUsage.model_validate({
            "prompt_tokens": 31, "completion_tokens": 3, "total_tokens": 34,
            "prompt_tokens_details": {"cached_tokens": 8, "cache_write_tokens": 4},
            "completion_tokens_details": {"reasoning_tokens": 1},
            "cost_rub": 0.00071921, "cost": 0.00071921,
            "server_tool_use": {"web_search_requests": 1},
        })
        usage = llm_obs.usage_from_openai(raw)
        self.assertEqual(usage.provider_cost, 0.00071921)
        self.assertEqual((usage.cached_tokens, usage.cache_write_tokens, usage.reasoning_tokens), (8, 4, 1))
        self.assertEqual(usage.web_search_requests, 1)

    def test_usage_from_payload_polza_server_tool_use(self):
        # Реальная форма ответа polza с web-плагином (§12)
        payload = {"usage": {
            "prompt_tokens": 250, "completion_tokens": 214, "total_tokens": 464,
            "prompt_tokens_details": {"cached_tokens": 0, "cache_write_tokens": 0},
            "cost_rub": 0.5163875, "cost": 0.5163875,
            "server_tool_use": {"web_search_requests": 1},
            "plugins": {"web": {"total_cost_rub": 0.5, "operations": [
                {"operation": "web_search", "latency_ms": 8364, "cost_rub": 0.5}]}},
        }}
        self.assertEqual(llm_obs.usage_from_payload(payload), Usage(
            input_tokens=250, output_tokens=214, cached_tokens=0, cache_write_tokens=0,
            web_search_requests=1, provider_cost=0.5163875))
        self.assertEqual(llm_obs.usage_from_payload({"usage": "oops"}), Usage())
        self.assertEqual(llm_obs.usage_from_payload(None), Usage())


class OperationAndPricesTests(_Settings):
    def test_operation_for_maps_v1_stage_labels(self):
        for stage in ("discovery", "ideas", "transport", "lodging"):
            self.assertEqual(llm_obs.operation_for(stage), "agent_turn")
        self.assertEqual(llm_obs.operation_for("planned"), "agent_turn_or_force")
        self.assertEqual(llm_obs.operation_for("agent_force_plan"), "agent_force_plan")
        self.assertEqual(llm_obs.operation_for("chat_web_search"), "chat_web_search")
        self.assertEqual(llm_obs.operation_for(""), "unknown")

    def test_load_prices_ignores_unknown_pricing_shapes(self):
        llm_obs._prices_cache.clear()
        prices = llm_obs.load_prices(FIXTURE_PRICES)
        self.assertEqual(set(prices), {"qwen/qwen3.8-flash", "openai/gpt-6.1-sol"})
        self.assertEqual(prices["qwen/qwen3.8-flash"], FLASH)
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "p.json"
            path.write_text(json.dumps({"models": {
                "strings": {"input_per_m": "17.98200000", "output_per_m": "59.94", "cached_per_m": "x"},
                "negative": {"input_per_m": -1, "output_per_m": 1},
                "bool": {"input_per_m": True, "output_per_m": 1}}}))
            prices = llm_obs.load_prices(path)
            self.assertEqual(prices, {"strings": Price(17.982, 59.94)})
            path.write_text("[1, 2]")
            path.touch()
            llm_obs._prices_cache.clear()
            self.assertEqual(llm_obs.load_prices(path), {})
            path.write_text("{broken")
            llm_obs._prices_cache.clear()
            self.assertEqual(llm_obs.load_prices(path), {})
        self.assertEqual(llm_obs.load_prices(Path("/nonexistent/llm_prices.json")), {})

    def test_call_fields_never_raises(self):
        self.use_settings({})
        self.assertIsInstance(llm_obs.call_fields(None, Usage(), label=None, transport="sdk"), dict)
        self.assertEqual(llm_obs.call_fields("m", object(), label="x", transport="sdk"), {})
        with patch("app.llm_obs.call_cost", side_effect=RuntimeError("boom")):
            self.assertEqual(llm_obs.call_fields("m", Usage(), label="agent_turn", transport="sdk"), {})
        with patch("app.llm_obs._settings", side_effect=RuntimeError("boom")):
            llm_obs.runtime_fingerprint.cache_clear()
            fields = llm_obs.call_fields("m", Usage(input_tokens=1), label="agent_turn", transport="sdk")
            self.assertIsInstance(fields, dict)

    def test_runtime_fingerprint_stable_and_settings_sensitive(self):
        settings = self.use_settings({}, git_sha="c686cbd", llm_model="qwen/qwen3.8-flash", polza_api_key="secret")
        first = llm_obs.runtime_fingerprint()
        self.assertEqual(first, llm_obs.runtime_fingerprint())
        self.assertEqual(first["git_sha"], "c686cbd")
        self.assertEqual(len(first["config_hash"]), 12)
        self.assertNotIn("secret", json.dumps(first))
        settings.polza_api_key = "another-secret"
        llm_obs.runtime_fingerprint.cache_clear()
        self.assertEqual(first, llm_obs.runtime_fingerprint())   # секреты в отпечаток не входят
        settings.llm_model = "qwen/qwen3.8-max"
        self.assertEqual(first, llm_obs.runtime_fingerprint())   # кэш на процесс
        llm_obs.runtime_fingerprint.cache_clear()
        self.assertNotEqual(first["config_hash"], llm_obs.runtime_fingerprint()["config_hash"])


if __name__ == "__main__":
    unittest.main()
