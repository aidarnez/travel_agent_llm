import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx

from app.place_search import expand, locate, search


class PlaceSearch(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.cafe = dict(
            title="Кафе Пушкинъ",
            lat=55.76,
            lon=37.6,
            city="Москва",
            address="Тверской бульвар, 26А",
            category="food",
        )
        self.branch = dict(self.cafe, lat=55.79, address="Другой адрес, 2")
        self.agent = SimpleNamespace(output=SimpleNamespace(reply="Уточните место"))
        self.ask = AsyncMock(return_value=(self.agent, [self.cafe]))
        self.geocode = AsyncMock(return_value=[])
        self.catalog = AsyncMock(return_value=[])
        self.center = AsyncMock(return_value=(55.75, 37.61))

    async def find(self, query):
        return await search(
            query,
            "Москва",
            catalog=self.catalog,
            geocode=self.geocode,
            ask=self.ask,
            center=self.center,
        )

    async def locate(self, title="Кафе Пушкинъ", address=""):
        return await locate(title, address, "Москва", catalog=self.catalog,
                            geocode=self.geocode, ask=self.ask, center=self.center)

    async def test_custom_stop_exact_building_overrides_branch_name(self):
        self.geocode.return_value = [self.cafe, self.branch]
        r = await self.locate("Моя встреча", "Москва, Тверской бульвар д. 26а")
        self.assertTrue(r["auto_select"])
        self.assertEqual(r["places"][0]["lat"], 55.76)
        self.ask.assert_not_awaited()

    async def test_custom_stop_name_only_and_ambiguous_branches(self):
        self.catalog.return_value = [self.cafe]
        self.assertTrue((await self.locate())["auto_select"])
        self.geocode.return_value = [self.branch]
        r = await self.locate()
        self.assertFalse(r["auto_select"])
        self.assertEqual(len(r["places"]), 2)

    async def test_custom_stop_unverified_name_requires_choice(self):
        r = await self.locate("Помню только часть названия")
        self.assertFalse(r["auto_select"])
        self.assertEqual(len(r["places"]), 1)

    async def test_custom_stop_never_uses_wrong_branch_or_city(self):
        self.geocode.return_value = [self.branch]
        self.catalog.return_value = [self.cafe]
        self.ask.return_value = (self.agent, [dict(self.branch, address="Другая улица, 5", city="Тула")])
        r = await self.locate(address="Другая улица, 5")
        self.assertEqual(r["places"], [])
        self.assertFalse(r["auto_select"])
        self.assertEqual(r["center"], (55.75, 37.61))

    async def test_custom_stop_fallback_to_verified_agent_address(self):
        r = await self.locate("У входа", "Тверской бульвар, 26А")
        self.assertTrue(r["auto_select"])
        self.assertIn("У входа", self.ask.await_args.args[0])
        self.assertIn("26А", self.ask.await_args.args[0])

    async def test_custom_stop_street_is_not_building(self):
        self.geocode.return_value = [dict(self.cafe, title="Тверской бульвар", address="Тверской бульвар")]
        r = await self.locate("Встреча", "Тверской бульвар")
        self.assertFalse(r["auto_select"])
        self.assertEqual(len(r["places"]), 1)

    async def test_exact_name(self):
        self.catalog.return_value = [dict(self.cafe, photo_path="internal")]
        self.geocode.return_value = [self.cafe]
        r = await self.find("кафе пушкинъ")
        self.assertTrue(r["auto_add"])
        self.assertNotIn("photo_path", r["places"][0])
        self.ask.assert_not_awaited()

    async def test_large_square_is_one_stop(self):
        name = "Красная площадь"
        self.catalog.return_value = [
            dict(title=name, lat=55.754167, lon=37.62, category="Улица и площадь")
        ]
        self.geocode.return_value = [
            dict(
                title=name,
                lat=55.7535908,
                lon=37.6215013,
                category="square",
                address=name,
            )
        ]
        result = await self.find(name)
        self.assertTrue(result["auto_add"])
        self.assertEqual(len(result["places"]), 1)
        self.assertEqual(result["places"][0]["address"], name)

    async def test_close_branches_keep_separate_addresses(self):
        self.catalog.return_value = [self.cafe]
        self.geocode.return_value = [dict(self.branch, lat=55.76005)]
        result = await self.find(self.cafe["title"])
        self.assertFalse(result["auto_add"])
        self.assertEqual(len(result["places"]), 2)

    async def test_address(self):
        self.geocode.return_value = [self.cafe]
        r = await self.find("Тверской бульвар 26А")
        self.assertTrue(r["auto_add"])
        self.ask.assert_not_awaited()

    async def test_description_and_branches(self):
        r = await self.find("кафе рядом с отелем")
        self.assertTrue(r["auto_add"])
        self.assertIn("кафе рядом с отелем", self.ask.await_args.args[0])
        self.geocode.return_value = [self.cafe, self.branch]
        for q in ["Кафе Пушкинъ", "кофейня у отеля"]:
            r = await self.find(q)
            self.assertFalse(r["auto_add"])
            self.assertEqual(len(r["places"]), 2)

    async def test_wrong_city_or_invalid(self):
        self.ask.return_value = (
            self.agent,
            [dict(self.cafe, city="Казань"), dict(self.cafe, lat=95)],
        )
        r = await self.find("кафе")
        self.assertEqual(r["places"], [])
        self.assertFalse(r["auto_add"])

    async def test_site_and_viewport_are_not_pins(self):
        for url in [
            "https://cafe.example/menu",
            "https://yandex.ru/maps/org/cafe/123?ll=12,23",
            "https://www.google.com/maps/@12,23,15z",
            "https://2gis.ru/moscow/firm/13?m=12,23",
        ]:
            r = await self.find(url)
            self.assertFalse(r["auto_add"])
            self.assertEqual(r["places"][0]["lat"], 55.76)
            self.assertIn(url, self.ask.await_args.args[0])
        self.assertEqual(self.center.await_count, 4)

    async def test_unavailable_web_keeps_partial_catalog_choices(self):
        self.ask.return_value = self.agent, []
        self.catalog.return_value = [self.cafe]
        result = await self.find("Пушкин")
        self.assertFalse(result["auto_add"])
        self.assertEqual(result["places"][0]["title"], self.cafe["title"])

    async def test_agent_city_label_alone_is_not_enough(self):
        self.ask.return_value = self.agent, [dict(self.cafe, lat=59.9)]
        self.assertEqual((await self.find("кафе у реки"))["places"], [])

    async def test_explicit_coordinates(self):
        for q in [
            "55.76, 37.6",
            "https://yandex.ru/maps/?pt=37.6%2C55.76&ll=1,2",
            "https://2gis.ru/moscow/firm/123/37.6,55.76",
            "https://www.google.com/maps/place/Cafe/@12,23,4z/data=!3d55.76!4d37.6!16s",
            "https://maps.google.com/?q=55.76,37.6",
        ]:
            r = await self.find(q)
            self.assertTrue(r["auto_add"], q)
            self.assertEqual(
                (r["places"][0]["lat"], r["places"][0]["lon"]), (55.76, 37.6)
            )
        self.ask.assert_not_awaited()

    async def test_reject_bad_inputs(self):
        for q in [
            "89.0,12.0",
            "44.1,37.2",
            "https://[bad",
            "https://example.org https://example.com",
            "https://yandex.ru/maps/?pt=37.6,55.76~38,56",
            "https://maps.google.com/maps/dir/a/b",
        ]:
            self.assertEqual((await self.find(q))["places"], [], q)
        self.ask.assert_not_awaited()

    async def test_no_blind_redirects(self):
        seen = []

        def handler(req):
            seen.append(req.url.host)
            return httpx.Response(
                302, headers={"Location": "https://unrelated.example/test"}
            )

        client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        with patch("app.place_search.httpx.AsyncClient", return_value=client):
            for url in [
                "https://maps.app.goo.gl.evil.example/a",
                "https://maps.app.goo.gl/a",
            ]:
                self.assertEqual(await expand(url), url)
        self.assertEqual(seen, ["maps.app.goo.gl"])

    async def test_short_link(self):
        def handler(req):
            return httpx.Response(
                302, headers={"Location": "https://maps.google.com/?q=55.76,37.6"}
            )

        client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        with patch("app.place_search.httpx.AsyncClient", return_value=client):
            self.assertTrue(
                (await self.find("https://maps.app.goo.gl/abc"))["auto_add"]
            )
        self.ask.assert_not_awaited()

    async def test_geocoder_timeout(self):
        self.geocode.side_effect = TimeoutError()
        self.assertEqual(len((await self.find("кафе у отеля"))["places"]), 1)
        self.center.side_effect = TimeoutError()
        self.assertFalse((await self.find("55.76, 37.6"))["auto_add"])
