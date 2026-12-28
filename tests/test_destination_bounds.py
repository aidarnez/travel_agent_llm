"""Regression tests for regional route geocoding without external API calls."""
import importlib.util
import sys
import types
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import AsyncMock, patch

from app.destination_bounds import city_bounds, region_bounds, within_destination
from app.place_geocoding import normalize_named_osm, normalize_named_wiki
from app.web_place_geocoding import _evidence_row

# Representative Nominatim fixture, not a live API response.
BALI = {"addresstype": "state", "name": "Bali", "namedetails": {"name:ru": "Бали"},
        "lat": "-8.35", "lon": "115.10", "boundingbox": ["-8.90", "-8.06", "114.43", "115.72"]}


class DestinationBoundsTests(unittest.TestCase):
    def test_compact_island_scope_is_not_limited_to_city_radius(self):
        self.assertIsNone(city_bounds([BALI], 35))
        box, center = region_bounds([BALI], "Бали")
        self.assertEqual(center["scope"], "region")
        far = {"lat": -8.80, "lon": 115.17}
        self.assertTrue(within_destination(far, box, center))
        self.assertFalse(within_destination(far, box, {**center, "scope": "city"}))
        self.assertFalse(within_destination({"lat": -8.40, "lon": 116.10}, box, center))

    def test_no_guess_for_wrong_region_large_country_or_missing_bounds(self):
        self.assertIsNone(region_bounds([BALI], "Ломбок"))
        self.assertIsNone(region_bounds([{**BALI, "boundingbox": []}], "Бали"))
        self.assertIsNone(region_bounds([{**BALI, "boundingbox": [-11, 6, 95, 141]}], "Бали"))
        self.assertIsNone(region_bounds([{**BALI, "addresstype": "country"}], "Бали"))
        other = {**BALI, "lat": 8.0, "lon": 70.0, "boundingbox": [7.5, 8.5, 69.5, 70.5]}
        self.assertIsNone(region_bounds([BALI, other], "Бали"))

    def test_all_point_providers_use_regional_scope(self):
        box, center = region_bounds([BALI], "Бали")
        name = "Example Temple"
        inside = {"lat": -8.80123, "lon": 115.17123}
        outside = {"lat": -8.80123, "lon": 116.17123}
        osm = [{"type": "node", "id": i, **point, "tags": {"name": name, "amenity": "place_of_worship"}}
               for i, point in enumerate([inside, outside], 1)]
        self.assertEqual([row["id"] for row in normalize_named_osm(osm, [name], box, center)], ["osm_node_1"])
        wiki = {"query": {"pages": [
            {"pageid": i, "title": name, "coordinates": [point]}
            for i, point in enumerate([inside, outside], 1)]}}
        self.assertEqual([row["id"] for row in normalize_named_wiki(wiki, [name], box, center, "en")], ["wiki_en_1"])
        source = {"url": "https://example.org/temple", "title": name,
                  "snippet": "-8.80123, 115.17123"}
        self.assertIsNotNone(_evidence_row(inside, source, [name], box, center))
        self.assertIsNone(_evidence_row(outside, {**source, "snippet": "-8.80123, 116.17123"},
                                      [name], box, center))


class BoundsLookupTests(unittest.IsolatedAsyncioTestCase):
    async def test_unrestricted_fallback_is_cached_and_city_discovery_unchanged(self):
        # Load the actual OSM module with only unrelated infrastructure stubbed.
        cache = {}
        config = types.ModuleType("app.config")
        config.get_settings = lambda: None
        places = types.ModuleType("app.places")
        places._osm = AsyncMock(side_effect=[[], [BALI]])
        wiki = types.ModuleType("app.wiki_routes")
        wiki.wiki_places = wiki.merge_places = lambda *args: []
        wiki.is_site = lambda *args: True
        perf = types.ModuleType("app.perf")
        @contextmanager
        def span(*args, **kwargs):
            yield {}
        perf.span = span
        spec = importlib.util.spec_from_file_location(
            "_region_test_osm", Path(__file__).resolve().parents[1] / "app/osm_routes.py")
        module = importlib.util.module_from_spec(spec)
        with patch.dict(sys.modules, {"app.config": config, "app.places": places,
                                      "app.wiki_routes": wiki, "app.perf": perf}):
            spec.loader.exec_module(module)
        def read_cache(key, rows=None, stale=False):
            if rows is not None:
                cache[key] = rows
            return cache.get(key)
        module._cache = read_cache
        first = await module._bounds("Бали", radius=35, allow_regions=True)
        self.assertEqual(first, region_bounds([BALI], "Бали"))
        self.assertEqual(places._osm.await_count, 2)
        self.assertEqual(places._osm.await_args_list[0].args[0]["featuretype"], "settlement")
        self.assertNotIn("featuretype", places._osm.await_args_list[1].args[0])
        self.assertEqual(await module._bounds("Бали", radius=35, allow_regions=True), first)
        self.assertEqual(places._osm.await_count, 2)
        places._osm.side_effect = None
        places._osm.return_value = [BALI]
        self.assertIsNone(await module._bounds("Бали"))


if __name__ == "__main__":
    unittest.main()
