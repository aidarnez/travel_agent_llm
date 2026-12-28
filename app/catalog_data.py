"""Queries shared by the attractions catalog and the itinerary builders."""

from sqlalchemy import text

# PostgreSQL with LC_CTYPE=C only lowercases ASCII. Use fixed SQL fragments,
# never user-provided identifiers, to match Python's Russian case folding.
_RU_UPPER = "АБВГДЕЁЖЗИЙКЛМНОПРСТУФХЦЧШЩЪЫЬЭЮЯ"
_RU_LOWER = _RU_UPPER.lower()
CITY_SQL = f"replace(translate(lower(btrim(location)), '{_RU_UPPER}', '{_RU_LOWER}'), 'ё', 'е')"
COUNTRY_SQL = f"translate(lower(btrim(country)), '{_RU_UPPER}', '{_RU_LOWER}')"


async def catalog_exists(session):
    return await session.scalar(text("SELECT to_regclass('public.attractions') IS NOT NULL"))


async def location_names(session):
    if not await catalog_exists(session):
        return []
    return (await session.scalars(text("""
        SELECT DISTINCT location FROM public.attractions
        WHERE NULLIF(btrim(location), '') IS NOT NULL ORDER BY location
    """))).all()


async def places_in_location(session, location):
    return (await session.execute(text("""
        SELECT id, name AS title, category, description, latitude AS lat, longitude AS lon,
               NULL AS url, photo_path
        FROM public.attractions WHERE location = :location ORDER BY rank NULLS LAST, id
    """), {"location": location})).mappings().all()
