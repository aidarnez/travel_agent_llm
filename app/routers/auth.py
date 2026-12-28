from typing import Annotated

from fastapi import APIRouter, Header, HTTPException, Response, status
from pydantic import BaseModel
from sqlalchemy import select

from app import email_login, web_login
from app.deps import CurrentUser, SessionDep
from app.models import User
from app.schemas import UserOut

router = APIRouter(prefix="/auth", tags=["auth"])


class LoginStart(BaseModel):
    token: str  # держим на сайте до конца входа, в бот уходит в ссылке
    code: str  # показать на сайте: тот же код бот покажет в Telegram
    bot_url: str
    expires_in: int


class LoginStatus(BaseModel):
    status: str  # pending | opened | ok | linked | denied | expired
    session: str | None = None  # выдаётся один раз при status=ok


@router.post("/telegram/start", response_model=LoginStart)
async def telegram_start(session: SessionDep, user_agent: Annotated[str | None, Header()] = None,
                         authorization: Annotated[str | None, Header()] = None):
    """Начать вход на сайт через Telegram-бота. С заголовком «session …» — привязка Telegram к этому аккаунту."""
    link_user = None
    scheme, _, value = (authorization or "").partition(" ")
    if scheme.lower() == "session" and value:
        link_user = await web_login.user_by_session(session, value.strip())
    req, token = await web_login.create_request(session, user_agent, link_user.id if link_user else None)
    url = web_login.bot_link(token)
    if not url:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                            detail="TELEGRAM_BOT_USERNAME is not configured")
    seconds = int((req.expires_at - web_login._now()).total_seconds())
    return LoginStart(token=token, code=req.code, bot_url=url, expires_in=seconds)


@router.get("/telegram/status", response_model=LoginStatus)
async def telegram_status(token: str, session: SessionDep):
    """Сайт опрашивает раз в 2 секунды, пока человек подтверждает вход в боте."""
    return await web_login.poll(session, token)


@router.post("/logout", status_code=status.HTTP_204_NO_CONTENT)
async def logout(user: CurrentUser, session: SessionDep, authorization: Annotated[str | None, Header()] = None):
    scheme, _, value = (authorization or "").partition(" ")
    if scheme.lower() == "session" and value:
        await web_login.logout(session, value)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


# --- Вход и регистрация по почте (код на почту) ---

class EmailStart(BaseModel):
    email: str


class EmailVerify(BaseModel):
    email: str
    code: str


class EmailSent(BaseModel):
    resend_in: int  # через сколько секунд можно запросить код снова
    sent: bool  # False — ещё действует ранее отправленный код


class SessionOut(BaseModel):
    session: str
    created: bool  # True — аккаунт создан сейчас (регистрация)


@router.post("/email/start", response_model=EmailSent)
async def email_start(body: EmailStart, session: SessionDep):
    """Отправить код для входа. Если аккаунта с этой почтой нет — он будет создан при вводе кода."""
    wait, sent = await email_login.start(session, body.email, "login")
    return EmailSent(resend_in=wait, sent=sent)


@router.post("/email/verify", response_model=SessionOut)
async def email_verify(body: EmailVerify, session: SessionDep, user_agent: Annotated[str | None, Header()] = None):
    email = await email_login.check(session, body.email, body.code, "login")
    existed = await session.scalar(select(User.id).where(User.email == email))
    user = await email_login.login_user(session, email)
    raw = await web_login.issue_session(session, user.id, user_agent)
    return SessionOut(session=raw, created=existed is None)


@router.post("/link-email/start", response_model=EmailSent)
async def link_email_start(body: EmailStart, user: CurrentUser, session: SessionDep):
    """Привязать почту к текущему аккаунту: код придёт на новый адрес."""
    wait, sent = await email_login.start(session, body.email, "link", user.id)
    return EmailSent(resend_in=wait, sent=sent)


@router.post("/link-email/verify", response_model=UserOut)
async def link_email_verify(body: EmailVerify, user: CurrentUser, session: SessionDep):
    email = await email_login.check(session, body.email, body.code, "link", user.id)
    user = await email_login.link_email(session, user, email)
    await session.commit()
    await session.refresh(user)
    return user
