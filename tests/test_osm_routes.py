import os
import sqlite3
import tempfile
import time
import unittest
from contextlib import closing
from unittest.mock import AsyncMock, Mock, patch

import httpx

from app.osm_routes import (
    _endpoint_cooldown,
    _point_match,
    city_bounds,
    find_osm_route_place,
    load_osm_places,
    normalize_places,
    overpass_query,
)
from app.route_intent import unknown_simple_request
from app.route_template_data import assemble_data

CITY = [{"addresstype": "city", "lat": "48.2", "lon": "16.3", "boundingbox": ["48.1", "48.3", "16.2", "16.4"]}]
ELEMENTS = [
    {
        "type": "node",
        "id": 1,
        "lat": 48.2,
        "lon": 16.3,
        "tags": {"name": "Museum", "name:ru": "Музей", "tourism": "museum", "wikidata": "Q1"},
    },
    {"type": "way", "id": 2, "center": {"lat": 48.201, "lon": 16.301}, "tags": {"name": "Музей", "tourism": "museum"}},
    {"type": "way", "id": 3, "center": {"lat": 48.21, "lon": 16.31}, "tags": {"name": "Парк", "leisure": "park"}},
    {"type": "node", "id": 4, "lat": 49, "lon": 16.3, "tags": {"name": "Далеко", "tourism": "museum"}},
    {"type": "node", "id": 5, "lat": 48.2, "lon": 16.3, "tags": {"tourism": "museum"}},
]


class OsmTests(unittest.IsolatedAsyncioTestCase):
    def test_data(self):
        box, center = city_bounds(CITY)
        self.assertGreater(box[0], 48.1)
        self.assertLess(box[2], 48.3)
        self.assertEqual((box[1], box[3]), (16.2, 16.4))
        self.assertIn("out center", overpass_query(box))
        self.assertIsNone(city_bounds([{"addresstype": "country", "lat": 48, "lon": 16}]))
        rows = normalize_places(ELEMENTS, center, box)
        self.assertEqual([r["id"] for r in rows], ["osm_node_1", "osm_way_3"])
        self.assertEqual(rows[0]["visit_minutes"], 120)
        plan = assemble_data(rows, 2, city="Вена")
        self.assertEqual(len(plan["days"]), 2)
        self.assertEqual({i["attraction_id"] for d in plan["days"] for i in d["items"]}, {"osm_node_1", "osm_way_3"})

    def test_unknown_text(self):
        self.assertEqual(unknown_simple_request("Вена, поездка на 3 дня"), {"destination": "Вена", "days": 3})
        self.assertIsNone(unknown_simple_request("Вена и Париж, 3 дня"))
        self.assertIsNone(unknown_simple_request("Вена, 3 дня без музеев"))

    async def test_cached_and_unavailable(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {"PERF_LOG_DIR": tmp}):
            with (
                patch("app.osm_routes._osm", new=AsyncMock(return_value=CITY)) as geo,
                patch("app.osm_routes.httpx.AsyncClient") as client,
                patch("app.osm_routes.wiki_places", new=AsyncMock(return_value=[])),
            ):
                response = Mock()
                client.return_value.__aenter__.return_value.post.return_value = response
                response.json.return_value = {"elements": ELEMENTS}
                response.status_code = 200
                response.content = b"ok"
                first = await load_osm_places("Вена")
                second = await load_osm_places("вена")
                self.assertEqual(len(first), 2)
                self.assertEqual(first, second)
                geo.assert_awaited_once()
                client.return_value.__aenter__.return_value.post.assert_awaited_once()
            with patch("app.osm_routes._osm", new=AsyncMock(side_effect=RuntimeError("offline"))):
                self.assertEqual(await load_osm_places("Другой город"), [])

    async def test_failover_and_stale(self):
        _endpoint_cooldown.clear()
        try:
            with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {"PERF_LOG_DIR": tmp}):
                good = Mock(status_code=200, content=b"ok")
                good.json.return_value = {"elements": ELEMENTS}
                with (
                    patch("app.osm_routes._osm", new=AsyncMock(return_value=CITY)),
                    patch("app.osm_routes.httpx.AsyncClient") as client,
                    patch("app.osm_routes.wiki_places", new=AsyncMock(return_value=[])),
                ):
                    post = client.return_value.__aenter__.return_value.post
                    post.side_effect = [httpx.ReadTimeout("test"), good]
                    self.assertEqual(len(await load_osm_places("Вена")), 2)
                    self.assertEqual(post.await_count, 2)
                with closing(sqlite3.connect(os.path.join(tmp, "osm_routes.sqlite3"))) as db, db:
                    db.execute("UPDATE city_places SET expires=? WHERE city=?", (time.time() - 86400, "rank2:вена"))
                with patch(
                    "app.osm_routes._osm", new=AsyncMock(side_effect=AssertionError("stale cache must not use network"))
                ):
                    self.assertEqual(len(await load_osm_places("Вена")), 2)
        finally:
            _endpoint_cooldown.clear()

    async def test_point_lookup_and_cache(self):
        poi = {
            "osm_type": "way",
            "osm_id": 123,
            "name": "Museum",
            "namedetails": {"name:ru": "Музей"},
            "lat": "48.2",
            "lon": "16.3",
            "category": "tourism",
            "type": "museum",
        }
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {"PERF_LOG_DIR": tmp}):
            with (
                patch("app.osm_routes._osm", new=AsyncMock(side_effect=[CITY, [poi]])) as geo,
                patch("app.osm_routes.httpx.AsyncClient") as client,
                patch("app.osm_routes.wiki_places", new=AsyncMock(return_value=[])),
            ):
                first = await find_osm_route_place("Вена", "Музей")
                self.assertEqual(first["id"], "osm_way_123")
                self.assertEqual(first["lookup_name"], "Музей")
                self.assertEqual(await find_osm_route_place("вена", "музей"), first)
                self.assertEqual(geo.await_count, 2)
                client.assert_not_called()
            box, _ = city_bounds(CITY)
            self.assertIsNone(_point_match("Музей", [poi, dict(poi, osm_id=124, lat="48.23")], box))
            self.assertIsNone(_point_match("Музей", [dict(poi, lat="49")], box))
