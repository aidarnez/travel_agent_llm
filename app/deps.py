from typing import Annotated

from fastapi import Depends, HTTPException, Request, Security, status
from fastapi.security import APIKeyHeader
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import Settings, get_settings
from app.db import get_session
from app.models import User
from app.telegram_auth import InitDataError, TelegramUser, validate_init_data

SessionDep = Annotated[AsyncSession, Depends(get_session)]

# Схема безопасности: даёт кнопку "Authorize" в Swagger (/docs).
# Обычный Header-параметр с именем Authorization Swagger UI не отправляет.
auth_header = APIKeyHeader(
    name="Authorization",
    auto_error=False,
    description='"tma <initData>" из Telegram Mini App, "session <token>" для веб-версии',
)


def _unauthorized(detail: str) -> HTTPException:
    return HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail=detail)


async def get_current_user(
    request: Request,
    session: SessionDep,
    settings: Annotated[Settings, Depends(get_settings)],
    authorization: Annotated[str | None, Security(auth_header)] = None,
) -> User:
    """Авторизация по заголовку:
    - `Authorization: tma <initData>` — из Telegram Mini App (основной способ);
    - `Authorization: session <token>` — веб-версия после входа через бота;
    """
    if not authorization:
        raise _unauthorized("Authorization header is missing")

    scheme, _, value = authorization.partition(" ")
    scheme = scheme.lower()

    if scheme == "draft":
        from app.routers.guest import draft_owner
        path = request.scope["route"].path
        if path not in ("/me", "/catalog/experiences") and path.split("/")[1] not in {
                "chat", "trips", "favorites", "media", "illustrations"}:
            raise _unauthorized("Для этого действия войдите в аккаунт.")
        owner = await draft_owner(session, value)
        if not owner:
            raise _unauthorized("Срок действия черновика истёк.")
        return owner
    if scheme == "tma":
        if not settings.telegram_bot_token:
            raise HTTPException(status_code=500, detail="TELEGRAM_BOT_TOKEN is not configured")
        try:
            tg_user = validate_init_data(
                value, settings.telegram_bot_token, settings.init_data_max_age_seconds
            )
        except InitDataError as exc:
            raise _unauthorized(f"Invalid init data: {exc}") from exc
    elif scheme == "session":
        # Веб-версия: сессия после входа через Telegram-бота (app/web_login.py)
        from app.web_login import user_by_session

        user = await user_by_session(session, value.strip())
        if user is None:
            raise _unauthorized("Session expired")
        return user
    else:
        raise _unauthorized("Unsupported authorization scheme")

    return await _upsert_user(session, tg_user)


async def _upsert_user(session: AsyncSession, tg_user: TelegramUser) -> User:
    user = await session.scalar(select(User).where(User.telegram_id == tg_user.id))
    if user is None:
        user = User(telegram_id=tg_user.id, first_name=tg_user.first_name)
        session.add(user)

    # Обновляем профиль из Telegram при каждом входе
    user.first_name = tg_user.first_name or user.first_name
    user.last_name = tg_user.last_name
    user.username = tg_user.username
    user.language_code = tg_user.language_code

    await session.commit()
    await session.refresh(user)
    return user


CurrentUser = Annotated[User, Depends(get_current_user)]
