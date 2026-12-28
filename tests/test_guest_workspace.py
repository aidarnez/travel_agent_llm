"""Exercise guest capability isolation and the transition to an authenticated user."""
import os
from datetime import UTC, datetime, timedelta

import pytest
import pytest_asyncio
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.db import Base, get_session
from app.models import ChatMessage, Trip, User, WebSession
from app.routers import auth, chat, guest, me, trips
from app.web_login import issue_session


@pytest_asyncio.fixture
async def planner():
    url = os.getenv("REMANSO_SCHEDULER_TEST_DATABASE")
    if not url:
        pytest.skip("Requires the isolated PostgreSQL test database")
    engine = create_async_engine(url)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    app = FastAPI()
    for router in (guest, chat, trips, me, auth):
        app.include_router(router.router)

    async def session():
        async with factory() as db:
            yield db

    app.dependency_overrides[get_session] = session
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            yield client, factory
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_draft_claim_requires_auth_and_preserves_offers(planner, monkeypatch):
    client, factory = planner
    monkeypatch.setattr(chat.prefetch, "after_form", lambda *a: None)
    async with factory() as db:
        member = User(first_name="Путешественник")
        db.add(member)
        await db.flush()
        session = await issue_session(db, member.id, "test")
    account = {"Authorization": "session " + session}
    key, other = [(await client.post("/guest")).json()["key"] for _ in range(2)]
    draft = {"Authorization": "draft " + key}
    outsider = {"Authorization": "draft " + other}
    assert (await client.get("/me", headers={"Authorization": "session " + key})).status_code == 401
    assert (await client.get("/me", headers=draft)).status_code == 200
    brief = dict(origin="Москва", destination="Казань", days=3, start_date="2027-01-22", travelers=2)

    def tickets(brief, filters, **kwargs):
        direction = filters["itinerary"]
        date = "2027-01-22" if direction == "outbound" else "2027-01-24"
        return "ready", [dict(id=direction, mode="rail", departure_at=date+"T08:30", arrival_at=date+"T18:30",
                              url="https://example.org/rail", price_total=7300)], []

    def hotel(brief, filters, refresh):
        stay = dict(check_in="2027-01-22", check_out="2027-01-24", adults=2)
        return "ready", stay, [dict(id="inn", name="Отель", lat=55.79, lon=49.12,
                                    price_total=8600, url="https://example.org/stay")], []

    monkeypatch.setattr(chat.booking_options, "_transport", tickets)
    monkeypatch.setattr(chat.booking_options, "_hotel", hotel)
    choices = []
    for scope in ("tickets", "hotel"):
        r = await client.post("/chat/offers", headers=draft, json=dict(brief=brief, split=True, scope=scope))
        assert r.status_code == 200, r.text
        for kind, row in r.json()["sections"].items():
            choices.append(dict(kind=kind, item_id=row["result"]["items"][0]["id"], search_key=row["key"]))
    response = await client.post("/chat/prepare", headers=draft, json=dict(brief=brief, choices=choices))
    assert response.status_code == 201, response.text
    trip = response.json()
    url = f"/trips/{trip['id']}"
    async with factory() as db:
        owner = await guest.draft_owner(db, key)
        note = ChatMessage(trip_id=trip["id"], user_id=owner.id, role="user", content="Музеи")
        db.add(note)
        await db.commit()
    for h in (account, outsider):
        assert (await client.get(url, headers=h)).status_code == 404
    body = dict(trip_id=trip["id"], key=key)
    for h in ({}, draft, outsider):
        assert (await client.post("/guest/save", headers=h, json=body)).status_code == 401
    assert (await client.post("/guest/save", headers=account, json={**body, "key": other})).status_code == 404
    for _ in range(2):
        saved = await client.post("/guest/save", headers=account, json=body)
        assert saved.status_code == 200 and saved.json()["id"] == trip["id"]
    assert (await client.get(url, headers=draft)).status_code == 401
    saved = (await client.get(url, headers=account)).json()["meta"]
    assert saved["hotel_choice"]["id"] == "inn"
    assert set(saved["ticket_choice"]) == {"outbound", "return"}
    async with factory() as db:
        assert (await db.get(ChatMessage, note.id)).user_id == member.id
        assert await db.get(User, owner.id) is None


@pytest.mark.asyncio
async def test_expired_workspace_cannot_be_opened_and_is_purged(planner):
    client, factory = planner
    key = (await client.post("/guest")).json()["key"]
    async with factory() as db:
        owner = await guest.draft_owner(db, key)
        capability = await db.scalar(select(WebSession).where(WebSession.user_id == owner.id))
        capability.expires_at = datetime.now(UTC)-timedelta(minutes=5)
        owner.created_at = capability.expires_at - guest.LIFETIME
        trip = Trip(user_id=owner.id, title="Черновик")
        db.add(trip)
        await db.commit()
    assert (await client.get("/trips", headers={"Authorization": "draft " + key})).status_code == 401
    async with factory() as db:
        await guest.purge(db)
        assert await db.get(User, owner.id) is None
        assert await db.get(Trip, trip.id) is None
