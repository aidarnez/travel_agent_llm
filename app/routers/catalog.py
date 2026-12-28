from datetime import date
from typing import Literal
from urllib.parse import quote, unquote, urlsplit

import httpx
from fastapi import APIRouter, HTTPException, Query
from sqlalchemy import bindparam, text
from sqlalchemy.exc import SQLAlchemyError

from app.attraction_photos import attraction_photo_fallback, attraction_photo_url
from app.catalog_data import CITY_SQL, COUNTRY_SQL, catalog_exists, location_names
from app.config import get_settings
from app.deps import CurrentUser, SessionDep
from app.multicity_geo import idea_destinations, normalize
from app.osm_routes import city_query, load_osm_places
from app.route_template_data import distance, valid_coords
from app.tripster import search_experiences
from app.wiki_routes import wiki_places

router = APIRouter(prefix="/catalog", tags=["catalog"])


@router.get("/cities")
async def cities(session: SessionDep):
    return await location_names(session)


@router.get("/experiences")
async def experiences(
    user: CurrentUser,
    city: str = Query(min_length=1, max_length=160),
    country: str = Query(default="", max_length=160),
    start_date: date | None = None,
    end_date: date | None = None,
    travelers: int | None = Query(default=None, ge=1, le=60),
    children: bool = False,
    category: Literal["all", "tours", "tickets"] = "all",
    q: str = Query(default="", max_length=100),
    page: int = Query(default=1, ge=1),
):
    if end_date and (not start_date or end_date < start_date):
        raise HTTPException(422, "Проверьте даты поиска.")
    return await search_experiences(
        get_settings(),
        city.strip(),
        country.strip(),
        start_date,
        end_date,
        travelers,
        children,
        category,
        q.strip(),
        page,
    )


@router.get("/search")
async def search(
    session: SessionDep,
    q: str = Query(min_length=2, max_length=160),
    limit: int = Query(default=6, ge=1, le=10),
    resolve: bool = False,
):
    key = normalize(q)
    if not key:
        return []
    try:
        async with session.begin_nested():
            directions = (
                (
                    await session.execute(
                        text("""
                SELECT DISTINCT location, country FROM public.attractions ORDER BY location, country
            """)
                    )
                ).all()
                if await catalog_exists(session)
                else []
            )
    except SQLAlchemyError:
        directions = []

    name, _, qualifier = q.partition(",")
    city_key, country_key = normalize(name), normalize(qualifier)
    catalog = []
    for location, country in directions:
        if not location or country_key and normalize(country or "") != country_key:
            continue
        location_key = normalize(location)
        if location_key == city_key or (not resolve and city_key in location_key):
            catalog.append(
                {
                    "name": location,
                    "country": country,
                    "label": country,
                    "catalog": True,
                    "exact": location_key == city_key,
                }
            )
    for country in sorted({country for _, country in directions if country}):
        country_name = normalize(country)
        if country_name == key or (not resolve and country_name.startswith(key)):
            catalog.append(
                {
                    "name": country,
                    "country": country,
                    "label": "Страна",
                    "catalog": True,
                    "kind": "country",
                    "exact": country_name == key,
                }
            )
    catalog.sort(key=lambda place: not place.pop("exact"))
    if (resolve and catalog) or len(catalog) >= limit:
        return catalog[:limit]
    external = await idea_destinations(q, resolve=resolve)
    seen = {(normalize(p["name"]), normalize(p["country"] or ""), p.get("kind")) for p in catalog}
    for place in external:
        identity = (normalize(place["name"]), normalize(place["country"]), place.get("kind"))
        if identity not in seen:
            seen.add(identity)
            catalog.append(place)
    return catalog[:limit]


def photo_url(source):
    if not source:
        return None
    parsed = urlsplit(source)
    if parsed.hostname == "commons.wikimedia.org" and parsed.path.startswith("/wiki/File:"):
        name = unquote(parsed.path[len("/wiki/File:") :])
        return "https://commons.wikimedia.org/wiki/Special:FilePath/" + quote(name, safe="") + "?width=640"
    return source if parsed.scheme in ("http", "https") and parsed.hostname else None


@router.get("/places")
async def places(
    session: SessionDep,
    city: str | None = Query(default=None, min_length=1, max_length=255),
    country: str | None = Query(default=None, min_length=1, max_length=255),
    external: bool = False,
):
    items = await _catalog_places(session, city, country)
    if not external or not city or not city.strip():
        return items
    usable = [r for r in items if r.get("title") and r.get("id") and valid_coords(r)]
    if usable:
        return usable
    rows = await load_osm_places(city_query(city, country))
    return [
        dict(
            row,
            location=city.strip(),
            country=country,
            desc=row.get("description") or "",
            source="osm" if str(row["id"]).startswith("osm_") else "wikipedia",
        )
        for row in rows
        if row.get("id") and row.get("title") and valid_coords(row)
    ][:60]


async def _catalog_places(session, city, country):
    if not (city or country) or not await catalog_exists(session):
        return []
    params = {"city": city.strip().lower() if city else None, "country": country.strip().lower() if country else None}
    filters = f"""
        WHERE (CAST(:city AS text) IS NULL OR {CITY_SQL} = replace(:city, 'ё', 'е'))
          AND (CAST(:country AS text) IS NULL OR {COUNTRY_SQL} = :country)
    """
    columns = (
        'id, location, country, name AS title, category, description AS "desc", latitude AS lat, longitude AS lon, '
        'photo_path'
    )
    if city:
        result = await session.execute(
            text(f"""
            SELECT {columns} FROM public.attractions {filters} ORDER BY rank NULLS LAST, id
        """),
            params,
        )
    else:
        result = await session.execute(
            text(f"""
            SELECT * FROM (
                SELECT {columns}, count(*) OVER (PARTITION BY location) AS total,
                       row_number() OVER (PARTITION BY location ORDER BY rank NULLS LAST, id) AS position
                FROM public.attractions {filters}
            ) ranked WHERE position <= 6 ORDER BY total DESC, location, position LIMIT 36
        """),
            params,
        )
    items = []
    for row in result.mappings():
        item = dict(row)
        item.pop("total", None)
        item.pop("position", None)
        item["photo_s3"] = attraction_photo_url(item["id"], item.pop("photo_path"))
        item["photo"], item["fallback_photo_credit"] = attraction_photo_fallback(item["id"], item["title"])
        item.update(photo_credit=None, url="")
        items.append(item)
    return items


@router.get("/external-places")
async def external_places(lat: float = Query(ge=-90, le=90), lon: float = Query(ge=-180, le=180)):
    settings = get_settings()
    center = {"lat": lat, "lon": lon}
    async with httpx.AsyncClient(timeout=5, headers={"User-Agent": settings.places_user_agent}) as client:
        rows = await wiki_places(client, settings, (-90, -180, 90, 180), center, target=15)
    return [
        {
            "id": row["id"],
            "title": row["title"],
            "category": row["category"],
            "desc": row.get("description", ""),
            "lat": row["lat"],
            "lon": row["lon"],
            "url": row["url"],
            "photo": row.get("photo"),
            "photo_source": row.get("photo_source"),
        }
        for row in rows
        if distance(center, row) <= 10.1
    ][:30]


# Editorial descriptions for familiar destinations; only cities present in the
# live attractions catalog are ever returned.
FEATURED_CITIES = {
    "Москва": "История и современность: знаменитые площади, музеи, парки и городские прогулки.",
    "Санкт-Петербург": "Дворцы, музеи, каналы и неспешные прогулки по набережным.",
    "Казань": "Восточные и европейские традиции, старинная архитектура и татарская кухня.",
    "Сочи": "Чёрное море, пальмы, горы и отдых среди субтропической природы.",
    "Калининград": "Кирхи, старинные улочки, янтарь и путешествия к Балтийскому морю.",
    "Нижний Новгород": "Кремль, волжские просторы и прогулки по историческому центру.",
    "Екатеринбург": "Уральская история, конструктивизм и творческие городские пространства.",
    "Ярославль": "Белокаменные храмы, купеческая история и набережные Волги.",
    "Владивосток": "Морские бухты, мосты, сопки и дальневосточная гастрономия.",
    "Иркутск": "Деревянное зодчество, сибирская история и путешествия к Байкалу.",
    "Стамбул": "Босфор, исторические кварталы, базары и турецкая кухня.",
    "Тбилиси": "Старый город, горные пейзажи и грузинское гостеприимство.",
}


@router.get("/featured")
async def featured_cities(session: SessionDep):
    names = await location_names(session)
    if not names:
        return []
    by_key = {n.strip().casefold(): n for n in names}
    preferred = [by_key[n.casefold()] for n in FEATURED_CITIES if n.casefold() in by_key]
    selected = (preferred + [n for n in names if n not in preferred])[:6]
    descriptions = {n.casefold(): d for n, d in FEATURED_CITIES.items()}
    result = await session.execute(
        text("""
        SELECT location, country, id, name AS title, photo_path, total
        FROM (
            SELECT location, country, id, name, photo_path,
                   count(*) OVER (PARTITION BY location) AS total,
                   row_number() OVER (PARTITION BY location ORDER BY
                       CASE WHEN photo_path IS NULL OR photo_path = '' THEN 1 ELSE 0 END,
                       rank NULLS LAST, id) AS rn
            FROM public.attractions
            WHERE location IN :cities
        ) ranked
        WHERE rn = 1
    """).bindparams(bindparam("cities", expanding=True)),
        {"cities": selected},
    )
    rows = {r["location"]: r for r in result.mappings()}
    cards = []
    for name in selected:
        row = rows.get(name)
        if not row:
            continue
        fallback, credit = attraction_photo_fallback(row["id"], row["title"])
        cards.append(
            {
                "name": name,
                "country": row["country"],
                "description": descriptions.get(name.strip().casefold())
                or ("Начните знакомство с городом: " + row["title"] + " и другие интересные места из каталога."),
                "places": row["total"],
                "photo_s3": attraction_photo_url(row["id"], row["photo_path"]),
                "photo": fallback,
                "photo_title": row["title"],
                "photo_credit": None,
                "fallback_photo_credit": credit,
            }
        )
    return cards
