"""Exact API geocoding regression tests, including noncatalog itinerary POIs."""
import sys
import types
import unittest
from unittest.mock import AsyncMock, patch
from urllib.parse import parse_qs

import httpx

from app.map_locations import idea_candidates, lookup_names, match_location, name_key, resolve_locations
from app.place_geocoding import find_named_places, named_overpass_query, normalize_named_osm, normalize_named_wiki

BOX = (41.25, 2.0, 41.55, 2.35)
CENTER = {"lat": 41.39, "lon": 2.17}


def node(oid, title, lat=41.39, lon=2.17, **tags):
    return {"type": "node", "id": oid, "lat": lat, "lon": lon, "tags": {"name": title, **tags}}


class NamedPlacesTest(unittest.TestCase):
    def test_named_osm_includes_food_lodging_and_transport_with_local_aliases(self):
        elements = [
            node(1, 'La Boqueria', shop="marketplace", **{"name:ru": "Бокерия"}),
            node(2, 'Restaurant Example', amenity="restaurant"),
            {"type": "way", "id": 3, "center": {"lat": 41.42, "lon": 2.19},
             "tags": {"name": "Hotel Example", "tourism": "hotel"}},
            node(4, 'Example Station', railway="station"),
            node(5, 'Restaurant Example', lat=48.85, lon=2.35, amenity="restaurant"),
            node(6, 'Barcelona', place="city"),
            node(7, 'Restaurant Example Copy', amenity="restaurant"),
        ]
        values = ["Бокерия", "Restaurant Example", "Hotel Example", "Example Station", "Barcelona"]
        rows = normalize_named_osm(elements, values, BOX, CENTER)
        self.assertEqual({r["id"] for r in rows}, {"osm_node_1", "osm_node_2", "osm_way_3", "osm_node_4"})
        self.assertEqual(match_location({"title": "Бокерия"}, rows, "Barcelona")["lat"], 41.39)
        self.assertEqual(match_location({"title": "Hotel Example"}, rows, "Barcelona")["lon"], 2.19)

    def test_exact_wikipedia_redirects_and_city_scope(self):
        payload = {"query": {
            "redirects": [{"from": "Sagrada", "to": "Sagrada Família"}],
            "pages": [
                {"pageid": 1, "title": "Sagrada Família", "ns": 0,
                 "coordinates": [{"lat": 41.4036, "lon": 2.1744, "globe": "earth"}]},
                {"pageid": 2, "title": "Other place", "coordinates": [{"lat": 48.85, "lon": 2.35}]},
                {"pageid": 3, "title": "Ambiguous", "pageprops": {"disambiguation": ""},
                 "coordinates": [{"lat": 41.4, "lon": 2.2}]},
                {"pageid": 4, "title": "Unrequested", "coordinates": [{"lat": 41.4, "lon": 2.2}]},
            ]}}
        rows = normalize_named_wiki(payload, ["Sagrada", "Other place", "Ambiguous"], BOX, CENTER, "en")
        self.assertEqual(len(rows), 1)
        self.assertEqual(match_location({"title": "Sagrada"}, rows, "Barcelona")["lat"], 41.4036)

    def test_query_contains_bounded_escaped_names(self):
        query = named_overpass_query(["A+B", 'X";out;'], BOX)
        self.assertIn(r"A\\+B", query)
        self.assertIn("(41.250000,2.000000,41.550000,2.350000)", query)
        self.assertIn('"name:ru"', query)
        self.assertIn("out center 501;", query)
        self.assertNotIn('X";out;', query)

    def test_actions_and_ideas_use_concrete_names_only(self):
        self.assertEqual(lookup_names({"title": "Обед"}, "Barcelona"), [])
        self.assertEqual(lookup_names({"title": "Barcelona"}, "Barcelona, Spain"), [])
        self.assertTrue(any(name_key(v) == "example" for v in lookup_names(
            {"title": "Ужин в ресторане «Example»"}, "Barcelona")))
        meta = {"ideas": [
            {"title": "Ресторан X", "place_city": "Barcelona",
             "place": {"name": "Restaurant Example", "lat": 41.39, "lon": 2.17, "source": "osm"}},
            {"title": "Wrong city", "place_city": "Madrid",
             "place": {"name": "Other", "lat": 40.4, "lon": -3.7, "source": "osm"}},
        ]}
        rows = idea_candidates(meta, "Barcelona")
        self.assertEqual(len(rows), 1)
        self.assertIsNone(match_location({"title": "Ресторан X"}, rows, "Barcelona"))
        self.assertEqual(match_location({"title": "Restaurant Example"}, rows, "Barcelona")["lat"], 41.39)


class ApiResolutionTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        # Stub only infrastructure, not the resolver or the provider parsers.
        self.calls = []
        self.cache = {}
        self.settings = types.SimpleNamespace(
            places_enabled=True, osm_routes_enabled=True,
            osm_overpass_url="https://overpass.example/api", osm_overpass_fallback_urls=[],
            places_wiki_lang="ru", places_user_agent="Remanso-test",
        )
        self.osm_routes = types.ModuleType("app.osm_routes")
        self.osm_routes._bounds = AsyncMock(return_value=(BOX, CENTER))
        self.osm_routes.cached_osm_places = AsyncMock(return_value=[
            {"title": "Popular cached place", "lat": 41.38, "lon": 2.18}
        ])
        self.osm_routes._endpoint_cooldown = {}
        self.osm_routes.find_osm_route_place = AsyncMock(return_value=None)

        def cache(key, rows=None, stale=False):
            if rows is not None:
                self.cache[key] = rows
            return self.cache.get(key)

        self.osm_routes._cache = cache
        config = types.ModuleType("app.config")
        config.get_settings = lambda: self.settings
        perf = types.ModuleType("app.perf")
        perf.event = lambda *a, **kw: None
        self.modules = patch.dict(sys.modules, {
            "app.osm_routes": self.osm_routes, "app.config": config, "app.perf": perf,
        })
        self.modules.start()
        self.addCleanup(self.modules.stop)
        self.real_client = httpx.AsyncClient

    def client(self, handler):
        return patch("app.place_geocoding.httpx.AsyncClient",
                     side_effect=lambda **kw: self.real_client(transport=httpx.MockTransport(handler), **kw))

    async def test_non_catalog_places_resolve_despite_nonempty_city_cache_and_persist_lookup(self):
        def handler(request):
            self.calls.append(str(request.url))
            if request.method == "POST":
                query = parse_qs(request.content.decode())["data"][0]
                self.assertIn("Restaurant", query)
                return httpx.Response(200, json={"elements": [
                    node(7, "Restaurant Example", amenity="restaurant"),
                    node(8, "Hotel Example", lat=41.42, lon=2.19, tourism="hotel"),
                    # Distinct same-name venues must remain ambiguous.
                    node(9, "Chain Example", amenity="cafe"),
                    node(10, "Chain Example", lat=41.45, lon=2.2, amenity="cafe"),
                ]})
            return httpx.Response(200, json={"query": {"pages": [
                {"pageid": 100, "title": "Sagrada", "coordinates": [{"lat": 41.4036, "lon": 2.1744}]}
            ]}})

        items = [{"id": i, "title": name, "kind": "place", "lat": None, "lon": None}
                 for i, name in enumerate(["Popular cached place", "Restaurant Example",
                                          "Hotel Example", "Sagrada", "Chain Example", "Обед"], 1)]
        with self.client(handler), patch("app.map_locations.city_candidates", AsyncMock(return_value=[])):
            resolved = await resolve_locations(None, "Barcelona", items)
            self.assertEqual({i["id"]: (lat, lon) for i, lat, lon in resolved}, {
                1: (41.38, 2.18), 2: (41.39, 2.17), 3: (41.42, 2.19), 4: (41.4036, 2.1744)
            })
            calls = len(self.calls)
            self.assertEqual(calls, 3)  # one bounded OSM query + two Wikipedia languages
            self.assertEqual(await resolve_locations(None, "Barcelona", items), resolved)
            self.assertEqual(len(self.calls), calls)

    async def test_single_unresolved_place_uses_bounded_point_search(self):
        self.osm_routes.find_osm_route_place.return_value = {
            "title": "Small Restaurant", "lat": 41.4, "lon": 2.18,
        }
        item = {"id": 1, "title": "Ужин", "location_name": "Small Restaurant"}
        with patch("app.map_locations.city_candidates", AsyncMock(return_value=[])), patch(
            "app.place_geocoding.find_named_places", AsyncMock(return_value=[])
        ):
            self.assertEqual(await resolve_locations(None, "Barcelona", [item]), [(item, 41.4, 2.18)])
            self.osm_routes.find_osm_route_place.assert_awaited_once_with("Barcelona", "Small Restaurant")

    async def test_wikipedia_fallback_when_overpass_unavailable(self):
        def handler(request):
            if request.method == "POST":
                return httpx.Response(503)
            return httpx.Response(200, json={"query": {"pages": [
                {"pageid": 1, "title": "Named landmark", "coordinates": [{"lat": 41.4, "lon": 2.18}]}
            ]}})
        with self.client(handler):
            rows = await find_named_places("Barcelona", ["Named landmark", "Unresolved"])
            self.assertEqual(match_location({"title": "Named landmark"}, rows, "Barcelona")["lat"], 41.4)
            self.assertFalse(any("Unresolved".lower() in key for key in self.cache))


if __name__ == "__main__":
    unittest.main()
