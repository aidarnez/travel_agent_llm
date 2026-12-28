from fastapi import APIRouter, Response, status
from pydantic import BaseModel, Field
from sqlalchemy import bindparam, delete, select, text

from app.attraction_photos import attraction_photo_fallback, attraction_photo_url
from app.catalog_data import catalog_exists
from app.deps import CurrentUser, SessionDep
from app.models import Favorite

router = APIRouter(prefix="/favorites", tags=["favorites"])


class FavoriteIn(BaseModel):
    place_key: str = Field(min_length=1, max_length=300)
    city: str = Field(default="", max_length=200)
    title: str = Field(min_length=1, max_length=300)
    data: dict = Field(default_factory=dict)


class FavoriteOut(FavoriteIn):
    id: int


def _out(f: Favorite, photo_paths) -> FavoriteOut:
    data = dict(f.data or {})
    if f.place_key.startswith("catalog:"):
        identifier = f.place_key.removeprefix("catalog:")
        data["photo_s3"] = attraction_photo_url(identifier, photo_paths.get(identifier))
        fallback, credit = attraction_photo_fallback(identifier, f.title)
        if fallback:
            data.update(photo=fallback, fallback_photo_credit=credit)
    return FavoriteOut(id=f.id, place_key=f.place_key, city=f.city, title=f.title, data=data)


async def _photo_paths(session, favorites):
    identifiers = {f.place_key.removeprefix("catalog:") for f in favorites if f.place_key.startswith("catalog:")}
    if not identifiers or not await catalog_exists(session):
        return {}
    rows = await session.execute(
        text("""
        SELECT id, photo_path FROM public.attractions WHERE id IN :ids
    """).bindparams(bindparam("ids", expanding=True)),
        {"ids": list(identifiers)},
    )
    return dict(rows.all())


@router.get("", response_model=list[FavoriteOut])
async def list_favorites(user: CurrentUser, session: SessionDep):
    favorites = (
        await session.scalars(select(Favorite).where(Favorite.user_id == user.id).order_by(Favorite.created_at.desc()))
    ).all()
    photo_paths = await _photo_paths(session, favorites)
    return [_out(f, photo_paths) for f in favorites]


@router.post("", response_model=FavoriteOut)
async def add_favorite(body: FavoriteIn, user: CurrentUser, session: SessionDep):
    """Добавить место в избранное (повторное добавление обновляет данные)."""
    fav = await session.scalar(
        select(Favorite).where(Favorite.user_id == user.id, Favorite.place_key == body.place_key)
    )
    data = {k: v for k, v in (body.data or {}).items() if k in ("photo", "desc", "lat", "lon", "url", "cat", "km")}
    # Preserve the city qualifier and attribution even if the source later goes offline.
    for key, limit in (("art_country", 255), ("category", 120), ("photo_source", 2048)):
        value = body.data.get(key)
        if isinstance(value, str) and value.strip():
            data[key] = value.strip()[:limit]
    if fav is None:
        fav = Favorite(user_id=user.id, place_key=body.place_key, city=body.city, title=body.title, data=data)
        session.add(fav)
    else:
        fav.city, fav.title, fav.data = body.city or fav.city, body.title, data or fav.data
    await session.commit()
    await session.refresh(fav)
    return _out(fav, await _photo_paths(session, [fav]))


@router.delete("", status_code=status.HTTP_204_NO_CONTENT)
async def remove_favorite(place_key: str, user: CurrentUser, session: SessionDep):
    await session.execute(delete(Favorite).where(Favorite.user_id == user.id, Favorite.place_key == place_key))
    await session.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


async def favorites_for(session, user_id: int, city: str | None, limit: int = 20) -> list[dict]:
    """Избранное для контекста агента: сначала места этого города."""
    rows = list(
        await session.scalars(
            select(Favorite).where(Favorite.user_id == user_id).order_by(Favorite.created_at.desc()).limit(100)
        )
    )
    c = (city or "").strip().lower()
    if c:
        rows = [f for f in rows if f.city.strip().lower() == c]
    return [{"title": f.title, "city": f.city, "desc": (f.data or {}).get("desc", "")} for f in rows[:limit]]


async def route_favorites_for(session, user_id: int, city: str) -> list[dict]:
    """Complete city favorites with canonical keys and coordinates for the template builder."""
    from app.route_template_data import city_keys, norm

    rows = await session.scalars(
        select(Favorite)
        .where(
            Favorite.user_id == user_id,
        )
        .order_by(Favorite.created_at.desc(), Favorite.id.desc())
    )
    keys = city_keys(city)
    return [
        {"place_key": f.place_key, "title": f.title, "city": f.city, "data": f.data or {}}
        for f in rows
        if norm(f.city) in keys
    ]
