"""Regression for PostgreSQL databases created with LC_CTYPE=C."""
import os

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from app.catalog_data import CITY_SQL, COUNTRY_SQL
from app.eval.integration import resolve_db_url


@pytest.mark.postgres
@pytest.mark.skipif(not (os.getenv("DATABASE_URL") or os.getenv("POSTGRES_HOST")), reason="needs PostgreSQL")
@pytest.mark.asyncio
async def test_catalog_matches_russian_with_c_collation():
    engine = create_async_engine(resolve_db_url(None, os.environ))
    try:
        async with engine.connect() as conn:
            query = text(f"""
                SELECT {CITY_SQL}, {COUNTRY_SQL}
                FROM (SELECT CAST(:city AS text) COLLATE "C" AS location,
                             CAST(:country AS text) COLLATE "C" AS country) AS sample
            """)
            for city in ("Казань", " КОРОЛЁВ ", "Москва", "London"):
                row = (await conn.execute(query, {"city": city, "country": " Россия "})).one()
                assert tuple(row) == (city.strip().lower().replace("ё", "е"), "россия")
    finally:
        await engine.dispose()
