import asyncio

from app.attraction_photos import attraction_photo_fallback, attraction_photo_url
from app.multicity_geo import idea_destinations


def test_catalog_photo_uses_the_database_key():
    url = attraction_photo_url("moscow_001", "photos/ru_moscow/новое фото.jpg")
    assert url.endswith("/photos/ru_moscow/%D0%BD%D0%BE%D0%B2%D0%BE%D0%B5%20%D1%84%D0%BE%D1%82%D0%BE.jpg")
    assert attraction_photo_url("moscow_001").endswith("/photos/moscow/moscow_001.jpg")
    assert attraction_photo_url("moscow_001", "photos/../foreign.jpg") is None


def test_legacy_photo_requires_the_verified_catalog_identity():
    from app.attraction_photos import PHOTO_FALLBACKS

    match = PHOTO_FALLBACKS["ru_moscow_001"]
    photo, credit = attraction_photo_fallback("ru_moscow_001", match["title"])
    assert photo.endswith("/photos/moscow/moscow_001.jpg")
    assert "creativecommons.org" in credit
    assert attraction_photo_fallback("ru_moscow_001", "Другое место") == (None, None)


def test_ideas_resolve_a_country_to_cities_with_real_coordinates():
    [country, *_] = asyncio.run(idea_destinations("Германия", resolve=True))
    assert country["name"] == "Германия"
    assert country["kind"] == "country"
    assert len(country["hubs"]) == 3
    assert all(hub["country"] == "Германия" and 47 < hub["lat"] < 55 for hub in country["hubs"])


def test_ideas_can_suggest_a_city_by_its_russian_prefix():
    [city, *_] = asyncio.run(idea_destinations("Лисс"))
    assert city["name"] == "Лиссабон"
    assert city["country"] == "Португалия"


def test_ideas_keep_an_explicit_country_qualifier():
    [city, *_] = asyncio.run(idea_destinations("London, Canada", resolve=True))
    assert city["name"] == "London"
    assert city["country"] == "Канада"


def test_city_autocomplete_prefers_russian_spelling():
    choices = asyncio.run(idea_destinations("Калуг"))
    assert choices[0]["name"] == "Калуга"
