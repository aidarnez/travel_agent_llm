"""City discovery, explicit draft selections and itinerary use the same verified rows."""
from unittest.mock import AsyncMock

import pytest

from app import osm_routes, route_templates
from app.routers import catalog
from app.wiki_routes import normalize_wiki

SITE = dict(id="wiki_ru_6409915", title="Дом-музей А. Л. Чижевского", category="Музей",
            lat=54.52, lon=36.26, description="Дом-музей", url="https://ru.wikipedia.org/?curid=6409915")


@pytest.mark.asyncio
async def test_catalog_first_and_country_browse_never_requests_external(monkeypatch):
    fetch = AsyncMock()
    monkeypatch.setattr(catalog, "load_osm_places", fetch)
    monkeypatch.setattr(catalog, "_catalog_places", AsyncMock(return_value=[SITE]))
    assert await catalog.places(None, "Калуга", "Россия", external=True) == [SITE]
    monkeypatch.setattr(catalog, "_catalog_places", AsyncMock(return_value=[]))
    assert await catalog.places(None, None, "Россия", external=True) == []
    assert await catalog.places(None, "Калуга", None) == []
    fetch.assert_not_awaited()


@pytest.mark.asyncio
async def test_draft_and_selected_external_place_share_city_identity(monkeypatch):
    invalid = dict(SITE, id="osm_node_2", lat=0, lon=0)
    monkeypatch.setattr(catalog, "_catalog_places", AsyncMock(return_value=[invalid]))
    fetch = AsyncMock(return_value=[SITE, invalid])
    monkeypatch.setattr(catalog, "load_osm_places", fetch)
    rows = await catalog.places(None, "Калуга", "Россия", external=True)
    fetch.assert_awaited_once_with("Калуга, Россия")
    assert [r["id"] for r in rows] == [SITE["id"]]
    assert rows[0]["source"] == "wikipedia" and rows[0]["desc"] == SITE["description"]
    monkeypatch.setattr(route_templates, "location_names", AsyncMock(return_value=[]))
    monkeypatch.setattr(route_templates, "load_osm_places", fetch)
    brief = dict(destination="Калуга", country="Россия", days=2,
                 place_ids=[SITE["id"], "wiki_ru_9999999", invalid["id"], SITE["id"]])
    picks = await route_templates.selected_places(None, brief)
    fetch.assert_awaited_with("Калуга, Россия", 2)
    assert [row["catalog_id"] for row in picks] == [SITE["id"]]
    assert (picks[0]["lat"], picks[0]["lon"]) == (SITE["lat"], SITE["lon"])


def test_local_coordinates_do_not_mix_cities_or_use_country_centroids():
    assert osm_routes._local_bounds("Калуга, Россия")[1]["lat"] == pytest.approx(54.53, abs=.05)
    assert osm_routes._local_bounds("Калуга, Норвегия") is None
    assert osm_routes._local_bounds("Норвегия") is None


def test_only_visit_sites_survive_wikipedia_geosearch():
    names = ["Берлинская наступательная операция", "Штурм Берлина", "Park Inn Berlin",
             "Берлинская государственная опера", "Музей", "Архитектурный музей"]
    center = dict(lat=52.52, lon=13.41)
    pages = [dict(title=name, pageid=i+1, coordinates=[center], description="памятник архитектуры")
             for i, name in enumerate(names)]
    pages[-2]["coordinates"] = [{"lat": 54.52, "lon": 36.26}]
    pages[-1]["description"] = "снесённое здание"
    result = normalize_wiki(pages, "ru", center, (52.4, 13.3, 52.6, 13.5))
    assert [row["title"] for row in result] == ["Берлинская государственная опера"]
