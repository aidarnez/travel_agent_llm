"""Вход и регистрация по почте без пароля: 6-значный код на почту.

- purpose="login": вход; если аккаунта с такой почтой нет — создаём (это и есть регистрация).
- purpose="link": привязка почты к уже открытому аккаунту (например, пользователю из Telegram).
  Если почта уже принадлежит другому аккаунту — объединяем аккаунты (merge_users).

Ограничения: код живёт 10 минут, 5 попыток ввода, повторная отправка не чаще раза в минуту,
не больше 6 писем на адрес в час.
"""

import hashlib
import logging
import re
import secrets
from datetime import UTC, datetime, timedelta

from fastapi import HTTPException, status
from sqlalchemy import delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app import mailer
from app.config import get_settings
from app.models import ChatMessage, EmailCode, Favorite, Trip, User, WebSession

logger = logging.getLogger(__name__)

EMAIL_RE = re.compile(r"^[^@\s]{1,64}@[^@\s]+\.[^@\s]{2,}$")
RESEND_SECONDS = 60
MAX_PER_HOUR = 6
MAX_ATTEMPTS = 5


def _now() -> datetime:
    return datetime.now(UTC)


def normalize(email: str) -> str:
    e = (email or "").strip().lower()
    if len(e) > 320 or not EMAIL_RE.match(e):
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="Invalid email")
    return e


def _hash(email: str, code: str) -> str:
    return hashlib.sha256(f"{email}:{code}".encode()).hexdigest()


def mask(email: str | None) -> str:
    if not email or "@" not in email:
        return ""
    name, domain = email.split("@", 1)
    return (name[:2] + "•" * max(1, len(name) - 2)) + "@" + domain


def code_message(purpose: str, code: str, minutes: int) -> tuple[str, str, str]:
    """Код остаётся в теле письма, включая версию для текстовых клиентов."""
    subject = "Подтверждение почты в Remanso" if purpose == "link" else "Вход в Remanso"
    action = "подтвердить почту" if purpose == "link" else "войти в аккаунт"
    intro = f"Чтобы {action}, введите этот код в Remanso."
    expiry = f"Срок действия кода — {minutes} мин. Никому его не сообщайте."
    note = "Если вы не запрашивали код, просто проигнорируйте письмо."
    plain = f"{intro}\n\n{code}\n\n{expiry}\n{note}\n\nКоманда Remanso"
    html = f"""<div style="font-family:Arial,sans-serif;max-width:440px;margin:0 auto;color:#12333A">
<p>{intro}</p>
<p style="font-size:28px;font-weight:bold;letter-spacing:3px">{code}</p>
<p>{expiry}</p>
<p>{note}</p>
<p style="color:#55706F">Команда Remanso</p></div>"""
    return subject, plain, html


async def _lock_address(session: AsyncSession, email: str) -> None:
    # Сериализуем только короткие транзакции, включая самый первый запрос на адрес.
    await session.execute(select(func.pg_advisory_xact_lock(func.hashtextextended("email-code:" + email, 0))))


async def start(
    session: AsyncSession, email: str, purpose: str = "login", user_id: int | None = None
) -> tuple[int, bool]:
    """Возвращает время до повтора и признак отправки нового письма."""
    settings = get_settings()
    email = normalize(email)
    if not mailer.configured():
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="Email is not configured")
    await _lock_address(session, email)
    now = _now()
    await session.execute(delete(EmailCode).where(EmailCode.expires_at < now - timedelta(days=1)))
    last = await session.scalar(
        select(EmailCode)
        .where(EmailCode.email == email, EmailCode.delivery_status != "failed")
        .order_by(EmailCode.id.desc())
        .limit(1)
    )
    if last and (now - last.created_at).total_seconds() < RESEND_SECONDS:
        wait = RESEND_SECONDS - int((now - last.created_at).total_seconds())
        if (
            last.delivery_status == "accepted"
            and not last.used
            and last.purpose == purpose
            and last.user_id == user_id
            and last.expires_at > now
            and last.attempts < MAX_ATTEMPTS
        ):
            return wait, False
        raise HTTPException(
            status_code=429, detail="Wait before requesting another code", headers={"Retry-After": str(wait)}
        )

    # Ограничиваем и неудачные попытки, чтобы сбой провайдера не отключал лимит.
    attempts = await session.scalar(
        select(func.count())
        .select_from(EmailCode)
        .where(EmailCode.email == email, EmailCode.created_at > now - timedelta(hours=1))
    )
    if (attempts or 0) >= MAX_PER_HOUR:
        raise HTTPException(status_code=status.HTTP_429_TOO_MANY_REQUESTS, detail="Too many codes, try later")

    code = f"{secrets.randbelow(1_000_000):06d}"
    row = EmailCode(
        email=email,
        code_hash=_hash(email, code),
        purpose=purpose,
        user_id=user_id,
        delivery_status="pending",
        created_at=now,
        expires_at=now + timedelta(seconds=settings.email_code_ttl_seconds),
    )
    session.add(row)
    await session.flush()
    attempt_id = row.id
    await session.commit()  # Не держим соединение с БД во время сетевого запроса.
    try:
        await mailer.send(email, *code_message(purpose, code, settings.email_code_ttl_seconds // 60))
    except Exception as exc:
        await session.execute(update(EmailCode).where(EmailCode.id == attempt_id).values(delivery_status="failed"))
        await session.commit()
        logger.warning("email submission failed attempt=%s error=%s", attempt_id, type(exc).__name__)
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail="Could not send email") from exc

    await _lock_address(session, email)
    # Запоздалый ответ не должен заменить код, который уже отправлен следующим запросом.
    newer = await session.scalar(
        select(EmailCode.id)
        .where(EmailCode.email == email, EmailCode.id > attempt_id, EmailCode.delivery_status == "accepted")
        .limit(1)
    )
    if newer is not None:
        await session.execute(
            update(EmailCode).where(EmailCode.id == attempt_id).values(delivery_status="accepted", used=True)
        )
        await session.commit()
        raise HTTPException(status_code=409, detail="Newer code sent")
    await session.execute(
        update(EmailCode)
        .where(EmailCode.email == email, EmailCode.id < attempt_id, EmailCode.used.is_(False))
        .values(used=True)
    )
    await session.execute(update(EmailCode).where(EmailCode.id == attempt_id).values(delivery_status="accepted"))
    await session.commit()
    return RESEND_SECONDS, True


async def check(session: AsyncSession, email: str, code: str, purpose: str, user_id: int | None = None) -> str:
    """Проверяет код. Возвращает нормализованную почту или бросает 400."""
    email = normalize(email)
    row = await session.scalar(
        select(EmailCode)
        .where(
            EmailCode.email == email,
            EmailCode.used.is_(False),
            EmailCode.delivery_status == "accepted",
            EmailCode.purpose == purpose,
        )
        .order_by(EmailCode.id.desc())
        .limit(1)
        .with_for_update()
    )
    if row is None or row.expires_at < _now() or (purpose == "link" and row.user_id != user_id):
        raise HTTPException(status_code=400, detail="Code expired")
    if row.attempts >= MAX_ATTEMPTS:
        raise HTTPException(status_code=400, detail="Too many attempts")
    if not secrets.compare_digest(row.code_hash, _hash(email, re.sub(r"\D", "", code or ""))):
        row.attempts += 1
        await session.commit()
        raise HTTPException(status_code=400, detail="Wrong code")
    row.used = True
    await session.flush()
    return email


async def merge_users(session: AsyncSession, keep: User, drop: User) -> None:
    """Объединяет аккаунты: поездки, переписка, избранное и способы входа переходят в keep, drop удаляется."""
    if keep.id == drop.id:
        return
    await session.execute(update(Trip).where(Trip.user_id == drop.id).values(user_id=keep.id))
    await session.execute(update(ChatMessage).where(ChatMessage.user_id == drop.id).values(user_id=keep.id))
    # Избранное: переносим места, которых у keep ещё нет (одинаковые схлопываются)
    have = select(Favorite.place_key).where(Favorite.user_id == keep.id).scalar_subquery()
    await session.execute(
        update(Favorite).where(Favorite.user_id == drop.id, Favorite.place_key.not_in(have)).values(user_id=keep.id)
    )
    await session.execute(delete(WebSession).where(WebSession.user_id == drop.id))
    keep.preferences = {**(drop.preferences or {}), **(keep.preferences or {})}
    tg, tg_names = drop.telegram_id, (drop.first_name, drop.last_name, drop.username, drop.language_code)
    email, verified = drop.email, drop.email_verified_at
    drop.telegram_id = None
    drop.email = None
    await session.flush()  # освобождаем уникальные telegram_id / email
    if tg and not keep.telegram_id:
        keep.telegram_id = tg
        if tg_names[0]:
            keep.first_name, keep.last_name, keep.username, keep.language_code = tg_names
    if email and not keep.email:
        keep.email, keep.email_verified_at = email, verified
    await session.delete(drop)
    await session.flush()
    logger.info("merged user %s into %s", drop.id, keep.id)


async def login_user(session: AsyncSession, email: str) -> User:
    """Пользователь по подтверждённой почте; нет такого — регистрируем."""
    user = await session.scalar(select(User).where(User.email == email))
    if user is None:
        user = User(email=email, email_verified_at=_now(), first_name=email.split("@")[0][:255])
        session.add(user)
        await session.flush()
    return user


async def link_email(session: AsyncSession, user: User, email: str) -> User:
    other = await session.scalar(select(User).where(User.email == email))
    if other is not None and other.id != user.id:
        await merge_users(session, user, other)
    user.email, user.email_verified_at = email, _now()
    await session.flush()
    return user
