from fastapi import APIRouter

from app.deps import CurrentUser, SessionDep
from app.schemas import PreferencesUpdate, UserOut

router = APIRouter(prefix="/me", tags=["me"])


@router.get("", response_model=UserOut)
async def get_me(user: CurrentUser) -> UserOut:
    return user


@router.patch("/preferences", response_model=UserOut)
async def update_preferences(body: PreferencesUpdate, user: CurrentUser, session: SessionDep) -> UserOut:
    # Мержим, а не перезаписываем: клиент может прислать только изменённые ключи
    user.preferences = {**(user.preferences or {}), **body.preferences}
    await session.commit()
    await session.refresh(user)
    return user
