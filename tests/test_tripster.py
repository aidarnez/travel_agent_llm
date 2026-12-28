from datetime import date
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import httpx
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app import tripster
from app.config import Settings
from app.deps import get_current_user
from app.routers.catalog import router


class TripsterTests(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tripster._CACHE.clear()
        self.addCleanup(tripster._CACHE.clear)
        self.settings = Settings(tripster_partner="remanso-test", tripster_token="fixture-token",
                                 tripster_erid="fixture-erid", tripster_advertiser="Tripster")
        self.calls = []
        self.client_class = httpx.AsyncClient

    def mock_provider(self, handler):
        def capture(request):
            self.calls.append(request)
            self.assertEqual(request.url.host, "experience.tripster.ru")
            self.assertEqual(request.headers["Authorization"], "Bearer fixture-token")
            return handler(request)
        mock = patch.object(tripster.httpx, "AsyncClient", side_effect=lambda **kwargs: self.client_class(
            transport=httpx.MockTransport(capture), **kwargs))
        self.addCleanup(mock.stop)
        mock.start()

    async def search(self, **overrides):
        args = dict(settings=self.settings, city="Париж", country="FR", start_date=None, end_date=None,
                    travelers=None, children=False, category="all", query="", page=1)
        return await tripster.search_experiences(**(args | overrides))

    async def test_filters_text_results_to_city_and_preserves_price_units_and_partner_link(self):
        city = {"id": 3, "name_ru": "Париж", "name_en": "Paris",
                "country": {"name_en": "France", "name_ru": "Франция"}}

        def handler(request):
            if request.url.path.endswith("/cities/"):
                self.assertEqual(request.url.params["name_ru"], "Париж")
                return httpx.Response(200, json={"count": 2, "results": [
                    city, {"id": 7, "name_ru": "Париж", "country": {"name_en": "United States"}},
                ]})
            if request.url.path.endswith("/search/site/"):
                self.assertEqual(request.url.params["query"], "Лувр")
                return httpx.Response(200, json=[
                    {"id": 42, "type": "experience", "city": {"id": 3}},
                    {"id": 43, "type": "experience", "city": {"id": 7}},
                ])
            self.assertTrue(request.url.path.endswith("/search/experiences/"))
            self.assertEqual(dict(request.url.params), {
                "format": "json", "city": "3", "type": "ticket", "detailed": "false", "per_page": "12", "page": "2",
                "start_date": "2027-02-04", "end_date": "2027-02-06", "persons_count": "3",
                "children_allowed": "true", "ids": "42",
            })
            return httpx.Response(200, json={"count": 30, "next": "?page=3", "results": [{
                "id": 42, "title": "Лувр", "price": {"value_string": "€25 за человека"}, "type": "ticket",
                "duration": 2, "photos": [{"thumbnail": "https://experience.tripster.ru/test.jpg"}],
                "url": "https://example.com/experience/42/",
            }]})

        self.mock_provider(handler)
        result = await self.search(start_date=date(2027, 2, 4), end_date=date(2027, 2, 6), travelers=3,
                                   children=True, category="tickets", query="Лувр", page=2)
        self.assertEqual(result["status"], "ready")
        self.assertTrue(result["has_more"])
        self.assertEqual(result["advertiser"], "Tripster")
        item, = result["items"]
        self.assertEqual(item["price_label"], "€25 за человека")
        url = urlsplit(item["url"])
        self.assertEqual((url.netloc, url.path), ("experience.tripster.ru", "/experience/42/"))
        self.assertEqual(parse_qs(url.query)["exp_partner"], ["remanso-test"])
        self.assertEqual(parse_qs(url.query)["erid"], ["fixture-erid"])

    async def test_disabled_ambiguity_and_provider_error_have_distinct_statuses(self):
        city = {"id": 3, "name_ru": "Париж", "country": {"name_en": "France"}}
        self.mock_provider(lambda request: httpx.Response(200, json={"count": 2, "results": [
            city, {"id": 7, "name_ru": "Париж", "country": {"name_en": "United States"}},
        ]}) if request.url.path.endswith("/cities/") else httpx.Response(429))
        self.assertEqual((await self.search(settings=Settings(tripster_partner="", tripster_token="")))["status"],
                         "disabled")
        self.assertEqual(len(self.calls), 0)
        self.assertEqual((await self.search(country=""))["status"], "city_unavailable")
        self.assertEqual((await self.search())["status"], "error")
        self.assertEqual(len(self.calls), 2)


class TripsterEndpointTests(TestCase):
    def test_catalog_api_requires_session_and_valid_date_range(self):
        app = FastAPI()
        app.include_router(router)
        with TestClient(app) as client:
            path = "/catalog/experiences"
            self.assertEqual(client.get(path, params={"city": "Париж"}).status_code, 401)
            with patch.dict(app.dependency_overrides, {get_current_user: lambda: object()}):
                response = client.get(path, params={"city": "Париж", "start_date": "2027-02-06",
                                                    "end_date": "2027-02-04"})
                self.assertEqual(response.status_code, 422)
