"""Regression tests for the paid web fallback. No paid API calls."""
import asyncio
import json
import sys
import tempfile
import types
import unittest
from contextlib import contextmanager
from unittest.mock import AsyncMock, patch

import httpx

import app
from app.web_place_geocoding import (
    _alternate_names,
    _answer_rows,
    _coordinate_pairs,
    _evidence_row,
    _source_metadata,
    _source_url,
    _verified_cache,
    _verified_key,
    _verify_claim,
    _web_names,
    cached_web_location,
    resolve_web_locations,
)

BOX = (41.25, 2.0, 41.55, 2.35)
CENTER = {"lat": 41.39, "lon": 2.17}
URL = "https://example.org/restaurant-example"
QUERY = ["Restaurant Example"]
CLAIM = {"id": "0", "name": "Restaurant Example", "lat": 41.40123, "lon": 2.18123, "source_urls": [URL]}
SOURCE = {"url": URL, "title": "Restaurant Example – Barcelona",
          "snippet": "Location: latitude 41.40123, longitude 2.18123."}


def response(claims, citations=None, results=None):
    return {"choices": [{"message": {"content": json.dumps({"results": claims})}}],
            "citations": citations or [], "search_results": results or []}


def polza_response(claims, sources):
    return {
        "choices": [{"message": {
            "content": json.dumps({"results": claims}),
            "annotations": [{"type": "url_citation", "url_citation": {
                "url": source["url"], "title": source["title"],
                "content": source["snippet"], "start_index": 0, "end_index": 0,
            }} for source in sources],
        }}],
        "usage": {"prompt_tokens": 1200, "completion_tokens": 90,
                  "server_tool_use": {"web_search_requests": 1}, "cost_rub": 0.53},
    }


class EvidenceTests(unittest.TestCase):
    def test_actual_metadata_coordinates_required(self):
        self.assertEqual(_evidence_row(CLAIM, SOURCE, QUERY, BOX, CENTER)["lat"], 41.40123)
        self.assertIsNone(_evidence_row({**CLAIM, "lat": 41.44444}, SOURCE, QUERY, BOX, CENTER))
        self.assertIsNone(_evidence_row(CLAIM, {**SOURCE, "snippet": "Great food"}, QUERY, BOX, CENTER))
        self.assertIsNone(_evidence_row(CLAIM, {**SOURCE, "title": "Different restaurant"}, QUERY, BOX, CENTER))
        outside = {**CLAIM, "lat": 48.85234, "lon": 2.33567}
        self.assertIsNone(_evidence_row(outside, {**SOURCE, "snippet": "48.85234, 2.33567"}, QUERY, BOX, CENTER))

    def test_snippet_diagnostics_distinguish_rejections(self):
        cases = [
            (CLAIM, {**SOURCE, "snippet": ""}, "missing_snippet"),
            (CLAIM, {**SOURCE, "title": "Different restaurant"}, "name_mismatch"),
            ({**CLAIM, "lat": None}, SOURCE, "invalid_model_coordinates"),
            ({**CLAIM, "lat": 48.85234}, SOURCE, "outside_city"),
            (CLAIM, {**SOURCE, "snippet": "Great food"}, "no_coordinate_pair"),
            ({**CLAIM, "lat": 41.44444}, SOURCE, "coordinate_mismatch"),
            (CLAIM, SOURCE, "verified"),
        ]
        for claim, source, expected in cases:
            details = {}
            row = _evidence_row(claim, source, QUERY, BOX, CENTER, details)
            self.assertEqual(details["status"], expected)
            self.assertEqual(bool(row), expected == "verified")

    def test_citations_and_annotations_are_separate_from_model_claims(self):
        payload = response([CLAIM], citations=[URL], results=[SOURCE])
        self.assertEqual(_source_metadata(payload)[URL]["snippet"], SOURCE["snippet"])
        self.assertEqual(_answer_rows(payload), [CLAIM])
        self.assertEqual(_source_metadata(response([CLAIM])), {})
        payload["choices"][0]["message"]["annotations"] = [
            {"type": "url_citation", "url_citation": {"url": "https://example.org/second", "title":"Source"}}
        ]
        self.assertIn("https://example.org/second", _source_metadata(payload))

    def test_polza_citation_content_is_evidence_not_assistant_content(self):
        payload = polza_response([CLAIM], [SOURCE])
        self.assertEqual(_source_metadata(payload)[URL]["snippet"], SOURCE["snippet"])
        # A model-generated JSON object must not be treated as source metadata.
        self.assertEqual(_source_metadata(response([CLAIM])), {})

    def test_generic_activities_and_unsafe_urls(self):
        for title in ("Обед", "Обед в кафе", "Обед в кафе в центре", "Прогулка по центру", "Barcelona"):
            self.assertEqual(_web_names({"title": title}, "Barcelona"), [], title)
        self.assertIn("Restaurant Example", _web_names(
            {"title": "Обед", "location_name": "Restaurant Example"}, "Barcelona"))
        for url in ("http://example.org", "https://127.0.0.1", "https://db.internal",
                    "https://example.org@127.0.0.1", "https://example.org:8443/x"):
            self.assertIsNone(_source_url(url))


class ApiTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.settings = types.SimpleNamespace(
            places_enabled=True, places_web_search_enabled=True, places_web_search_max_items=12,
            places_web_search_model="qwen/qwen3.8-flash", polza_api_key="test-key",
            llm_base_url="https://polza.example/api/v1", places_user_agent="Remanso-test",
        )
        self.cache, self.calls, self.events = {}, [], []
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        env = patch.dict("os.environ", {"PERF_LOG_DIR": tmp.name})
        env.start()
        self.addCleanup(env.stop)
        slots = patch("app.web_place_geocoding._slots", asyncio.Semaphore(4))
        slots.start()
        self.addCleanup(slots.stop)
        osm = types.ModuleType("app.osm_routes")
        osm._bounds = AsyncMock(return_value=(BOX, CENTER))
        def cache(key, rows=None):
            if rows is not None:
                self.cache[key] = rows
            return self.cache.get(key)
        osm._cache = cache
        config = types.ModuleType("app.config")
        config.get_settings = lambda: self.settings
        perf = types.ModuleType("app.perf")
        perf.event = lambda name, **kw: self.events.append({"event": name, **kw})
        @contextmanager
        def span(name, **kw):
            trace = {"span_id": "mock-span", **kw}
            try:
                yield trace
            finally:
                perf.event(name + "_completed", **trace)
        perf.span = span
        stubs = {"osm_routes": osm, "config": config, "perf": perf}
        modules = patch.dict(sys.modules, {f"app.{name}": module for name, module in stubs.items()})
        modules.start()
        self.addCleanup(modules.stop)
        # `from app import perf` берёт атрибут пакета `app`, а не sys.modules: если настоящий app.perf уже
        # импортирован другим тестом (общий прогон), подмены одного sys.modules мало — патчим и атрибут.
        for name, module in stubs.items():
            attr = patch.object(app, name, module, create=True)
            attr.start()
            self.addCleanup(attr.stop)
        self.real_client = httpx.AsyncClient

    def client(self, handler):
        return patch("app.web_place_geocoding.httpx.AsyncClient",
                     side_effect=lambda **kw: self.real_client(transport=httpx.MockTransport(handler), **kw))

    async def test_verified_search_only_sends_public_names_and_caches(self):
        items = [{"id": 11, "title":"Restaurant Example", "description":"private itinerary details", "kind":"place"},
                 {"id": 12, "title":"Restaurant Example", "kind":"place"},
                 {"id": 13, "title":"Обед", "kind":"activity"}]
        def handler(request):
            self.calls.append(request)
            self.assertEqual(request.url.path, "/api/v1/chat/completions")
            self.assertEqual(request.headers["Authorization"], "Bearer test-key")
            req = json.loads(request.content)
            self.assertEqual(req["model"], "qwen/qwen3.8-flash")
            self.assertEqual(req["plugins"], [{"id": "web", "engine": "google", "max_results": 5,
                "search_prompt": "Restaurant Example Barcelona GPS coordinates latitude longitude координаты"}])
            self.assertNotIn("tools", req)
            self.assertNotIn("max_tool_calls", req)
            self.assertNotIn("search_context_size", req)
            data = json.loads(req["messages"][1]["content"])
            self.assertEqual(data, {"destination":"Barcelona", "names":QUERY,
                                    "query_name":QUERY[0], "qualifier":""})
            return httpx.Response(200, json=polza_response([CLAIM], [SOURCE]))
        with self.client(handler):
            rows = await resolve_web_locations("Barcelona", items)
            self.assertEqual([item["id"] for item, row in rows], [11, 12])
            self.assertTrue(all(row["url"] == URL and row["lat"] == 41.40123 for _, row in rows))
            self.assertEqual(await resolve_web_locations("Barcelona", items), rows)
            different_trip = {"id":99, "title":"Обед в Restaurant Example", "location_name":QUERY[0]}
            self.assertEqual((await resolve_web_locations("Barcelona", [different_trip], trip_id=42))[0][1], rows[0][1])
            self.assertEqual(await cached_web_location("Barcelona", different_trip), rows[0][1])
            self.assertEqual(len(self.calls), 1)
        batch = next(row for row in self.events if row["event"] == "map_web_search_completed")
        self.assertEqual(batch["web_search_requests"], 1)
        self.assertEqual(batch["usage_cost_rub"], .53)
        self.assertEqual(batch["snippet_count"], 1)

    async def test_legacy_sonar_config_and_failed_cache_do_not_block_qwen(self):
        self.settings.places_web_search_model = "perplexity/sonar"
        legacy = "map-web-v1:" + json.dumps(["barcelona", ["restaurant example"]], ensure_ascii=False)
        self.cache[legacy] = []
        def handler(request):
            self.calls.append(request)
            self.assertEqual(json.loads(request.content)["model"], "qwen/qwen3.8-flash")
            return httpx.Response(200, json=polza_response([CLAIM], [SOURCE]))
        with self.client(handler):
            rows = await resolve_web_locations("Barcelona", [{"id": 1, "title": QUERY[0]}])
        self.assertEqual(len(rows), 1)
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(self.cache[legacy], [])
        self.assertTrue(_verified_cache(_verified_key("Barcelona", QUERY)))

    async def test_search_without_annotations_is_not_negative_cached(self):
        items = [{"id": 1, "title": QUERY[0]}]
        def handler(request):
            self.calls.append(request)
            return httpx.Response(200, json=response([CLAIM]))
        with self.client(handler):
            self.assertEqual(await resolve_web_locations("Barcelona", items), [])
            self.assertEqual(await resolve_web_locations("Barcelona", items), [])
        self.assertEqual(len(self.calls), 2)
        self.assertFalse(self.cache)

    async def test_uncited_claim_and_unverified_citation_do_not_plot(self):
        async with self.real_client(transport=httpx.MockTransport(
                lambda request: self.fail("Untrusted external URL must not be fetched"))) as client:
            self.assertIsNone(await _verify_claim(client, CLAIM, QUERY, {}, BOX, CENTER))
            self.assertIsNone(await _verify_claim(client, CLAIM, QUERY,
                              {URL: {"url":URL, "title":"Restaurant Example", "snippet":""}}, BOX, CENTER))
            self.assertIsNone(await _verify_claim(client, {**CLAIM, "source_urls":["https://invented.example/place"]},
                                                 QUERY, {URL: SOURCE}, BOX, CENTER))

    async def test_diagnostics_report_actual_rejection_and_negative_cache(self):
        items = [{"id":11, "title":"Restaurant Example", "description":"PRIVATE CHAT TEXT"},
                 {"id":12, "title":"Other Example"}, {"id":13,"title":"Обед"}]
        def handler(request):
            self.calls.append(request)
            # A provider may return a citation URL without any title or snippet.
            return httpx.Response(200, json={**response([CLAIM], citations=[URL]),
                                              "usage":{"prompt_tokens":100, "completion_tokens":25, "cost":.012}})
        with self.client(handler):
            self.assertEqual(await resolve_web_locations("Barcelona", items, trip_id=42), [])
            self.assertEqual(await resolve_web_locations("Barcelona", items, trip_id=42), [])
        outcomes = [row for row in self.events if row["event"] == "map_web_place_result"]
        # Поиск координат по местам идёт параллельно (asyncio.gather): порядок событий не гарантирован,
        # поэтому выбираем отказ именно по месту 11, а не «первый rejected».
        rejected = next(row for row in outcomes
                        if row["status"] == "rejected" and row["item_ids"] == [11])
        self.assertEqual(rejected["trip_id"], 42)
        self.assertEqual(rejected["item_ids"], [11])
        self.assertEqual(rejected["names"], QUERY)
        check = rejected["checks"][0]
        self.assertEqual(check["snippet"]["status"], "missing_snippet")
        self.assertEqual(check["reference"]["status"], "unsupported_reference_host")
        self.assertTrue(any(row["status"] == "rejected" and row["item_ids"] == [12] for row in outcomes))
        self.assertTrue(any(row["status"] == "not_a_named_place" for row in outcomes))
        self.assertEqual(sum(row["status"] == "negative_cache_hit" for row in outcomes), 2)
        batch = next(row for row in self.events if row["event"] == "map_web_search_completed")
        self.assertEqual(batch["snippet_count"], 0)
        self.assertEqual(batch["claim_count"], 1)
        self.assertEqual(batch["usage_prompt_tokens"], 100)
        self.assertEqual(batch["usage_cost"], .012)
        self.assertEqual(len(self.calls), 2)
        self.assertNotIn("test-key", json.dumps(self.events))
        self.assertNotIn("PRIVATE CHAT TEXT", json.dumps(self.events))

    async def test_reference_failure_is_diagnostic_not_fatal(self):
        wiki = "https://en.wikipedia.org/wiki/Restaurant_Example"
        details = {}
        async with self.real_client(transport=httpx.MockTransport(
                lambda req: httpx.Response(429))) as client:
            row = await _verify_claim(client, {**CLAIM, "source_urls":[wiki]}, QUERY,
                                      {wiki:{"url":wiki,"title":"","snippet":""}}, BOX, CENTER, details)
        self.assertIsNone(row)
        self.assertEqual(details["sources"][0]["reference"],
                         {"status":"reference_http_error", "http_status":429})

    async def test_cited_wikimedia_reference_independently_verified(self):
        url = "https://en.wikipedia.org/wiki/Restaurant_Example"
        def handler(request):
            self.assertEqual(request.url.host, "en.wikipedia.org")
            self.assertEqual(request.url.path, "/w/api.php")
            self.assertNotIn("Authorization", request.headers)
            return httpx.Response(200, json={"query": {"pages": [
                {"title": "Restaurant Example", "pageid": 42, "ns": 0,
                 "coordinates": [{"lat":41.401234, "lon":2.181234, "globe":"earth"}]}
            ]}})
        async with self.real_client(transport=httpx.MockTransport(handler)) as client:
            row = await _verify_claim(client, {**CLAIM, "lat":None, "lon":None, "source_urls":[url]},
                 QUERY, {url:{"url":url, "title":"", "snippet":""}}, BOX, CENTER)
            self.assertEqual(row["lat"], 41.401234)
            self.assertEqual(row["source"], "web_wikipedia")

    async def test_citation_only_geodata_page_and_osm_way(self):
        page = "https://mapcarta.com/Example"
        way = "https://www.openstreetmap.org/way/42"
        def handler(request):
            self.assertNotIn("Authorization", request.headers)
            if request.url.host == "mapcarta.com":
                return httpx.Response(200, headers={"Content-Type":"text/html"}, text=(
                    '<title>Restaurant Example</title>'
                    '<script type="application/ld+json">{"@type":"Restaurant","name":"Restaurant Example",'
                    '"geo":{"@type":"GeoCoordinates","latitude":41.40123,"longitude":2.18123}}</script>'
                ))
            self.assertEqual(request.url.host, "api.openstreetmap.org")
            self.assertEqual(request.url.path, "/api/0.6/way/42/full.json")
            return httpx.Response(200, json={"elements":[
                {"type":"node","id":1,"lat":41.40120,"lon":2.18120},
                {"type":"node","id":2,"lat":41.40126,"lon":2.18126},
                {"type":"way","id":42,"nodes":[1,2],"tags":{"name":"Restaurant Example","amenity":"restaurant"}}
            ]})
        async with self.real_client(transport=httpx.MockTransport(handler)) as client:
            for url in (page, way):
                row = await _verify_claim(client, {**CLAIM, "lat":None,"lon":None,"source_urls":[url]},
                    QUERY, {url:{"url":url,"title":"","snippet":""}}, BOX, CENTER)
                self.assertAlmostEqual(row["lat"], 41.40123, places=5)
                self.assertEqual(row["url"],url)

    async def test_conflicting_sources_and_disabled_switch(self):
        other = "https://example.org/other"
        sources = {URL: SOURCE, other: {"url":other,"title":SOURCE["title"], "snippet":"GPS: 41.45321, 2.19876."}}
        claims = [CLAIM, {**CLAIM, "lat":41.45321, "lon":2.19876, "source_urls":[other]}]
        def handler(request):
            return httpx.Response(200, json=response(claims, results=list(sources.values())))
        items = [{"id":1,"title":"Restaurant Example"}]
        with self.client(handler):
            self.assertEqual(await resolve_web_locations("Barcelona",items), [])
        self.settings.places_web_search_enabled = False
        with self.client(lambda r:self.fail("disabled fallback must not call API")):
            self.assertEqual(await resolve_web_locations("Barcelona",items), [])

    async def test_paid_requests_capped_and_network_error_not_cached(self):
        self.settings.places_web_search_max_items = 5
        items = [{"id":i,"title":f"Public Place {i}"} for i in range(1,14)]
        def handler(request):
            self.calls.append(request)
            return httpx.Response(503)
        with self.client(handler):
            self.assertEqual(await resolve_web_locations("Barcelona",items), [])
        self.assertEqual(len(self.calls), 5)
        self.assertEqual(self.cache, {})
        error = next(row for row in self.events if row["event"] == "map_web_search_error")
        self.assertEqual(error["http_status"], 503)
        self.assertTrue(any(row.get("status") == "search_limit" for row in self.events))


    async def test_google_pipeline_dms_even_with_unparseable_completion(self):
        src = {"url":"https://example.org/mosque", "title":"Мечеть Тезепир",
               "snippet":"Мечеть Тезепир, Баку: 40°22′20″ с. ш. 49°49′43″ в. д."}
        self.settings.places_web_search_max_items = 1
        sys.modules["app.osm_routes"]._bounds.return_value = (
            (40.1,49.5,40.6,50.1), {"lat":40.37,"lon":49.83})
        payload = {"choices":[{"message":{"content":"Coordinates in prose, not JSON"}}],
                   "usage":{"plugins":{"web":{"pipeline":{"results":[src]}}},
                            "server_tool_use":{"web_search_requests":1}}}
        with self.client(lambda _: httpx.Response(200,json=payload)):
            rows = await resolve_web_locations("Баку",[{"id":1,"title":"Мечеть Тяза Пир"}])
        self.assertAlmostEqual(rows[0][1]["lat"],40.3722222)
        self.assertAlmostEqual(rows[0][1]["lon"],49.8286111)
        self.assertEqual(rows[0][1]["url"],src["url"])

    async def test_retry_local_name_is_evidenced_and_at_most_once(self):
        sources = [{"url":"https://example.org/n", "title":"NERGIZ RESTORAN",
                    "snippet":"Nargiz Restaurant in Barcelona. Address and opening hours."}]
        local = {"url":"https://example.net/n","title":"Nergiz Restoran",
                 "snippet":"GPS: 41.40123, 2.18123."}
        def handler(request):
            req = json.loads(request.content)
            self.calls.append(req)
            data = sources if len(self.calls)==1 else [local]
            return httpx.Response(200,json=polza_response([],data))
        with self.client(handler):
            rows = await resolve_web_locations("Barcelona",[{"id":1,"title":"Nargiz Restaurant"}])
        self.assertEqual(len(self.calls),2)
        self.assertIn("NERGIZ RESTORAN", self.calls[1]["plugins"][0]["search_prompt"])
        self.assertEqual(rows[0][1]["lat"],41.40123)
        self.assertTrue(any(e["event"]=="map_web_retry" for e in self.events))
        self.assertEqual(_alternate_names(["Nargiz Restaurant"],
                                          {"x":{"title":"Another Restaurant","snippet":"Nargiz Restaurant nearby"}},
                                          [{"name":"Another Restaurant"}]),[])

    async def test_independent_requests_parallel_and_duplicate_singleflight(self):
        count, peak = 0, 0
        async def handler(request):
            nonlocal count, peak
            self.calls.append(request)
            count += 1
            peak = max(count,peak)
            await asyncio.sleep(.015)
            count -= 1
            name = json.loads(request.content)["plugins"][0]["search_prompt"].split(" Barcelona")[0]
            src = {**SOURCE, "title":name}
            return httpx.Response(200,json=polza_response([], [src]))
        with self.client(handler):
            results = await asyncio.gather(*(resolve_web_locations("Barcelona",
                [{"id":i,"title":name}],trip_id=i) for i,name in enumerate(
                    ["Museum Example","Restaurant Example","Museum Example","Another Place"])))
        self.assertTrue(all(len(r)==1 for r in results))
        self.assertEqual(len(self.calls),3)
        self.assertGreater(peak,1)
        self.assertLessEqual(peak,4)

    async def test_large_park_consensus_ignores_isolated_nearby_outlier(self):
        sys.modules["app.osm_routes"]._bounds.return_value=(
            (40.1,49.5,40.6,50.1),{"lat":40.37,"lon":49.83})
        sources=[{"url":f"https://{host}.example/park","title":"Нагорный парк, Баку","snippet":snippet}
            for host,snippet in [("a","Координаты GPS: 40.3572139 49.8302480."),
              ("b","Координаты: 40.3578490, 49.8287642."),
              ("c","40°21'26\"N 49°49'46\"E"),
              ("d","40°21′34.41 северной широты и 49°49′31.05 восточной долготы")]]
        with self.client(lambda _:httpx.Response(200,json=polza_response([],sources))):
            rows=await resolve_web_locations("Баку",[{"id":1,"title":"Нагорный парк"}])
        self.assertAlmostEqual(rows[0][1]["lat"],40.357222222)

    async def test_source_numbers_not_coordinates_and_bad_alias_never_plot(self):
        sources=[{**SOURCE,"snippet":"Prices 41.40123, 2.18123."},
                 {"url":"https://example.org/mall","title":"Nargiz Mall","snippet":"GPS: 41.40123, 2.18123."}]
        with self.client(lambda _:httpx.Response(200,json=polza_response([CLAIM],sources))):
            self.assertEqual(await resolve_web_locations("Barcelona",[{"id":1,"title":"Nargiz Restaurant"}]),[])
        self.assertEqual(list(_coordinate_pairs("40°79′20″ N 49°49′43″ E")),[])
        lat,lon,*_=next(_coordinate_pairs("8°30′0″ S 115°15′0″ E"))
        self.assertEqual((lat,lon),(-8.5,115.25))
        self.assertEqual(_web_names({"title":"Храм Тирта Эмпул","location_name":"Убуд"},"Бали"),["Храм Тирта Эмпул"])
        self.assertEqual(_web_names({"title":"Переезд в Семиньяк","location_name":"Таман Айун — Семиньяк"},"Бали"),[])


if __name__ == "__main__":
    unittest.main()
