"""Integration checks for lightweight trip lists on an isolated PostgreSQL database."""

import os
import unittest
from datetime import UTC, date, datetime, timedelta

from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import delete
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.db import Base, get_session
from app.deps import get_current_user
from app.models import Trip, TripItem, User
from app.routers import trips


class TripSummaryTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        url = os.getenv("REMANSO_SCHEDULER_TEST_DATABASE")
        if not url:
            self.skipTest("Requires the isolated PostgreSQL test database")
        self.engine = create_async_engine(url)
        self.factory = async_sessionmaker(self.engine, expire_on_commit=False)
        async with self.engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        async with self.factory() as db:
            self.owner = User(first_name="Summary test", preferences={"travelers": 4})
            other = User(first_name="Other summary test")
            db.add_all([self.owner, other])
            await db.flush()
            self.user_ids = [self.owner.id, other.id]
            now = datetime.now(UTC)
            first = Trip(
                user_id=self.owner.id,
                title="Kazan",
                destination="Казань",
                display_title="Weekend",
                icon="✈️",
                tags=["Море"],
                start_date=date(2027, 1, 2),
                end_date=date(2027, 1, 4),
                status="planned",
                created_at=now,
                meta={"brief": {"travelers": 2}, "private_payload": "x" * 50000},
            )
            second = Trip(
                user_id=self.owner.id,
                title="Legacy",
                status="draft",
                created_at=now - timedelta(days=1),
                meta={"manual_plan": True, "stage": "logistics", "tickets": {"return": {"passengers": 3}}},
            )
            db.add_all(
                [
                    first,
                    second,
                    Trip(user_id=self.owner.id, title="Deleted", deleted_at=now),
                    Trip(user_id=self.owner.id, title="Old multicity", route_revision=1),
                    Trip(user_id=self.owner.id, title="Regional", meta={"brief": {"regional_hubs": ["a", "b"]}}),
                    Trip(user_id=other.id, title="Other user"),
                ]
            )
            await db.flush()
            self.first_id, self.second_id = first.id, second.id
            db.add_all(
                [
                    TripItem(trip_id=first.id, day=1, title="Museum", kind="place"),
                    TripItem(trip_id=first.id, day=2, title="Walk", kind="activity"),
                    TripItem(trip_id=first.id, day=3, title="Train", kind="transport"),
                    TripItem(trip_id=second.id, day=5, title="Legacy visit", kind="place"),
                ]
            )
            await db.commit()
        app = FastAPI()
        app.include_router(trips.router)

        async def session():
            async with self.factory() as db:
                yield db

        async def current_user():
            return self.owner

        app.dependency_overrides[get_session] = session
        app.dependency_overrides[get_current_user] = current_user
        self.client = AsyncClient(transport=ASGITransport(app=app), base_url="http://test")

    async def asyncTearDown(self):
        await self.client.aclose()
        async with self.factory() as db:
            await db.execute(delete(User).where(User.id.in_(self.user_ids)))
            await db.commit()
        await self.engine.dispose()

    async def test_summary_is_scoped_and_contains_only_list_fields(self):
        response = await self.client.get("/trips/summaries")
        self.assertEqual(response.status_code, 200, response.text)
        data = response.json()
        self.assertEqual([row["id"] for row in data], [self.first_id, self.second_id])
        first, second = data
        self.assertEqual((first["days"], first["pax"], first["point_count"], first["stage"]), (3, 2, 2, "planned"))
        self.assertEqual((first["display_title"], first["icon"], first["tags"]), ("Weekend", "✈️", ["Море"]))
        self.assertEqual(first["country_codes"], ["RU"])
        self.assertEqual(
            (second["days"], second["pax"], second["point_count"], second["stage"]), (5, 3, 1, "transport")
        )
        self.assertTrue(second["manual_plan"])
        for row in data:
            self.assertNotIn("meta", row)
            self.assertNotIn("packing_state", row)
            self.assertNotIn("items", row)
        full = await self.client.get("/trips")
        self.assertEqual(full.status_code, 200)
        self.assertEqual([row["id"] for row in full.json()], [self.first_id, self.second_id])
        self.assertGreater(len(full.content), 50 * len(response.content))
        detail = await self.client.get(f"/trips/{self.first_id}")
        self.assertEqual(detail.status_code, 200)
        self.assertEqual(len(detail.json()["items"]), 3)
        self.assertEqual(detail.json()["meta"]["private_payload"], "x" * 50000)
