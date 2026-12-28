"""Legacy illustration endpoints: generation retired, cached images read-only."""
from typing import Literal

from fastapi import APIRouter, HTTPException, Response
from pydantic import BaseModel, Field
from sqlalchemy import select

from app.deps import CurrentUser, SessionDep
from app.models import Illustration

COVER_STYLE_VERSION = "remanso-gpt-cover-v2"  # Existing cached raster covers.

router = APIRouter(prefix="/illustrations", tags=["illustrations"])


class ArtSubject(BaseModel):
    kind: Literal["city", "place"]
    city: str = Field(min_length=1, max_length=255)
    title: str = Field(min_length=1, max_length=255)
    catalog: bool = False
    country: str = Field(default="", max_length=10)
    region: str = Field(default="", max_length=255)
    source_id: str = Field(default="", max_length=300)
    category: str = Field(default="", max_length=100)
    description: str = Field(default="", max_length=500)


class ArtRequest(BaseModel):
    items: list[ArtSubject] = Field(min_length=1, max_length=8)


@router.post("/resolve")
async def resolve(body: ArtRequest, user: CurrentUser):
    # Keep the response contract for older cached web clients. Do not read or
    # claim generation jobs, even if an existing .env still enables them.
    return [{"status": "deferred", "path": None} for _ in body.items]


@router.get("/{key}.svg")
async def image(key: str, session: SessionDep):
    if len(key) != 64 or any(c not in "0123456789abcdef" for c in key):
        raise HTTPException(404, "Illustration not found")
    svg = await session.scalar(select(Illustration.svg).where(
        Illustration.key == key, Illustration.status == "ready"))
    if not svg:
        raise HTTPException(404, "Illustration not found")
    return Response(svg, media_type="image/svg+xml", headers={
        "Cache-Control": "public, max-age=31536000, immutable",
        "X-Content-Type-Options": "nosniff",
        "Content-Security-Policy": "default-src 'none'; sandbox",
        "Cross-Origin-Resource-Policy": "cross-origin",
    })


@router.get("/{key}.webp")
async def cover_image(key: str, session: SessionDep):
    if len(key) != 64 or any(c not in "0123456789abcdef" for c in key):
        raise HTTPException(404, "Cover not found")
    data = await session.scalar(select(Illustration.image_data).where(
        Illustration.key == key, Illustration.kind == "city",
        Illustration.style_version == COVER_STYLE_VERSION, Illustration.status == "ready"))
    if not data:
        raise HTTPException(404, "Cover not found")
    return Response(data, media_type="image/webp", headers={
        "Cache-Control": "public, max-age=31536000, immutable",
        "X-Content-Type-Options": "nosniff",
        "Cross-Origin-Resource-Policy": "cross-origin",
    })
