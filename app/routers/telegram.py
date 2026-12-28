import hmac
from typing import Annotated

from fastapi import APIRouter, Header, HTTPException, Request, status

from app.config import get_settings
from app.deps import SessionDep
from app.telegram_bot import handle_update
from app.web_login import handle_bot_update

router = APIRouter(prefix="/telegram", tags=["telegram"])


@router.post("/webhook", include_in_schema=False)
async def webhook(
    request: Request,
    session: SessionDep,
    x_telegram_bot_api_secret_token: Annotated[str | None, Header()] = None,
) -> dict:
    settings = get_settings()
    # Секрет из setWebhook(secret_token=...) — защищает от поддельных запросов
    if not settings.telegram_webhook_secret or not hmac.compare_digest(
        x_telegram_bot_api_secret_token or "", settings.telegram_webhook_secret
    ):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Forbidden")

    try:
        update = await request.json()
    except ValueError:
        return {}
    # Вход на сайт: /start login_… и кнопки «Да, войти» / «Это не я»
    login_reply = await handle_bot_update(session, update)
    if login_reply is not None:
        return login_reply
    return handle_update(update, settings.webapp_url)
