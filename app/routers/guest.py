"""Temporary planning workspaces. A draft key is never a login credential."""
import asyncio
import logging
import secrets
from datetime import UTC, datetime, timedelta
from hashlib import sha256

from fastapi import APIRouter, HTTPException, Response
from pydantic import BaseModel, Field
from sqlalchemy import delete, select, update

from app.db import SessionLocal
from app.deps import CurrentUser, SessionDep
from app.models import ChatMessage, Favorite, Trip, User, WebSession

router = APIRouter(prefix="/guest", tags=["guest"])
LIFETIME = timedelta(hours=24)
MARKER = "remanso:draft"
TEMPORARY = (User.username == MARKER, User.telegram_id.is_(None), User.email.is_(None))


def fingerprint(key):
    # Domain separate draft hashes from the UTF-8 tokens used in web_login.
    return sha256(b"\xffdraft:" + key.encode()).hexdigest()


async def purge(session):
    await session.execute(delete(User).where(*TEMPORARY, User.created_at <= datetime.now(UTC) - LIFETIME))
    await session.commit()


async def housekeeping():
    while True:
        try:
            async with SessionLocal() as session:
                await purge(session)
        except Exception:
            logging.getLogger(__name__).exception("Draft cleanup failed")
        await asyncio.sleep(600)


async def draft_owner(session, key, *, lock=False):
    if len(key) != 43:
        return None
    query = select(User).join(WebSession).where(
        *TEMPORARY, WebSession.token_hash == fingerprint(key),
        WebSession.expires_at > datetime.now(UTC))
    if lock:
        query = query.with_for_update(of=User)
    return await session.scalar(query)


@router.post("", status_code=201)
async def start(session: SessionDep, response: Response):
    key = secrets.token_urlsafe(32)
    owner = User(first_name="Гость", username=MARKER, preferences={})
    session.add(owner)
    await session.flush()
    end = datetime.now(UTC) + LIFETIME
    session.add(WebSession(user_id=owner.id, expires_at=end, token_hash=fingerprint(key)))
    await session.commit()
    response.headers["Cache-Control"] = "no-store"
    return {"key": key, "expires": end}


class Claim(BaseModel):
    key: str = Field(min_length=43, max_length=43)
    trip_id: int = Field(gt=0)


@router.post("/save")
async def save(body: Claim, user: CurrentUser, session: SessionDep):
    """Transfer the requested trip and its dependent data in one transaction."""
    owner = await draft_owner(session, body.key, lock=True)
    trip = await session.scalar(select(Trip).where(
        Trip.id == body.trip_id, Trip.deleted_at.is_(None)).with_for_update())
    if trip and trip.user_id == user.id:
        return {"id": trip.id}
    if not owner or not trip or trip.user_id != owner.id:
        raise HTTPException(404, "Черновик недоступен или срок его хранения истёк.")
    await session.scalar(select(User.id).where(User.id == user.id).with_for_update())
    trip.user_id = user.id
    await session.execute(update(ChatMessage).where(
        ChatMessage.user_id == owner.id, ChatMessage.trip_id == trip.id).values(user_id=user.id))
    have = select(Favorite.place_key).where(Favorite.user_id == user.id).scalar_subquery()
    await session.execute(update(Favorite).where(
        Favorite.user_id == owner.id, Favorite.place_key.not_in(have)).values(user_id=user.id))
    # Invalidate the capability even if the user abandoned other draft trips.
    await session.execute(delete(WebSession).where(WebSession.user_id == owner.id))
    await session.flush()
    await session.execute(delete(User).where(User.id == owner.id, *TEMPORARY))
    await session.commit()
    return {"id": trip.id}
