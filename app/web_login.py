"""Вход в веб-версию через Telegram-бота (без виджета telegram.org).

1. Сайт: POST /auth/telegram/start → токен, короткий код и ссылка t.me/<бот>?start=login_<токен>.
2. Человек открывает ссылку, бот получает /start login_<токен> и спрашивает: «Код на экране: 4821. Это вы?»
   с кнопками «Да, войти» / «Это не я». Код защищает от подмены: чужую ссылку входа подтвердить «вслепую» сложнее.
3. Кнопка «Да» → запрос подтверждён этим пользователем Telegram.
4. Сайт опрашивает GET /auth/telegram/status → получает сессию один раз.

Сервер сам не обращается к api.telegram.org: бот отвечает прямо в ответе на вебхук.
"""

import hashlib
import secrets
from datetime import UTC, datetime, timedelta

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.models import LoginRequest, User, WebSession
from app.telegram_auth import TelegramUser

START_PREFIX = "login_"
CALLBACK_PREFIX = "login:"


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _now() -> datetime:
    return datetime.now(UTC)


async def issue_session(session: AsyncSession, user_id: int, user_agent: str | None) -> str:
    """Новая веб-сессия; возвращает токен (в базе — только хеш)."""
    raw = secrets.token_urlsafe(32)
    session.add(WebSession(token_hash=token_hash(raw), user_id=user_id, user_agent=(user_agent or "")[:255] or None,
                           expires_at=_now() + timedelta(days=get_settings().web_session_days)))
    await session.commit()
    return raw


async def create_request(session: AsyncSession, user_agent: str | None,
                         link_user_id: int | None = None) -> tuple[LoginRequest, str]:
    settings = get_settings()
    # Чистим протухшие запросы, чтобы таблица не росла
    await session.execute(delete(LoginRequest).where(LoginRequest.expires_at < _now() - timedelta(days=1)))
    token = secrets.token_urlsafe(24)  # 32 символа A-Z a-z 0-9 _ - — подходит для параметра start
    req = LoginRequest(
        token_hash=token_hash(token),
        code=f"{secrets.randbelow(9000) + 1000}",
        user_agent=(user_agent or "")[:255] or None,
        link_user_id=link_user_id,
        expires_at=_now() + timedelta(seconds=settings.login_request_ttl_seconds),
    )
    session.add(req)
    await session.commit()
    return req, token


def bot_link(token: str) -> str | None:
    name = get_settings().telegram_bot_username.lstrip("@")
    return f"https://t.me/{name}?start={START_PREFIX}{token}" if name else None


def _device(ua: str | None) -> str:
    ua = (ua or "").lower()
    browser = next((n for k, n in (("edg/", "Edge"), ("yabrowser", "Яндекс Браузер"), ("opr/", "Opera"),
                                   ("firefox", "Firefox"), ("chrome", "Chrome"), ("safari", "Safari")) if k in ua),
                   "браузер")
    system = next((n for k, n in (("windows", "Windows"), ("mac os", "macOS"), ("android", "Android"),
                                  ("iphone", "iPhone"), ("linux", "Linux")) if k in ua), "")
    return f"{browser}{', ' + system if system else ''}"


async def _upsert_tg_user(session: AsyncSession, tg: dict) -> User:
    user = await session.scalar(select(User).where(User.telegram_id == tg["id"]))
    if user is None:
        user = User(telegram_id=tg["id"], first_name=tg.get("first_name") or "")
        session.add(user)
    info = TelegramUser(id=tg["id"], first_name=tg.get("first_name") or "", last_name=tg.get("last_name"),
                        username=tg.get("username"), language_code=tg.get("language_code"))
    user.first_name = info.first_name or user.first_name
    user.last_name, user.username, user.language_code = info.last_name, info.username, info.language_code
    await session.flush()
    return user


async def handle_bot_update(session: AsyncSession, update: dict) -> dict | None:
    """Обрабатывает /start login_… и нажатия кнопок входа. None — это не про вход, пусть отвечает обычный бот."""
    message = update.get("message") or {}
    text = (message.get("text") or "").strip()
    if (message.get("chat") or {}).get("type") == "private" and text.startswith("/start " + START_PREFIX):
        return await _on_start(session, message, text.split(" ", 1)[1][len(START_PREFIX):].strip())

    cb = update.get("callback_query") or {}
    if str(cb.get("data") or "").startswith(CALLBACK_PREFIX):
        return await _on_button(session, cb)
    return None


async def _on_start(session: AsyncSession, message: dict, token: str) -> dict:
    chat_id = message["chat"]["id"]
    tg = message.get("from") or {}
    req = await session.scalar(select(LoginRequest).where(LoginRequest.token_hash == token_hash(token)))
    if req is None or req.expires_at < _now() or req.status not in ("pending", "opened"):
        return {"method": "sendMessage", "chat_id": chat_id,
                "text": "Ссылка для входа устарела. Начните вход на сайте remanso.ru заново."}
    # Запрос привязывается к первому, кто открыл ссылку: подтвердить его сможет только он
    if req.telegram_id and req.telegram_id != tg.get("id"):
        return {"method": "sendMessage", "chat_id": chat_id,
                "text": "Эта ссылка для входа уже открыта в другом аккаунте."}
    req.telegram_id, req.status = tg.get("id"), "opened"
    await session.commit()
    title = "Вход на сайт remanso.ru"
    if req.link_user_id:
        from app.email_login import mask
        owner = await session.get(User, req.link_user_id)
        title = "Привязать этот Telegram к аккаунту Remanso" + (
            f" ({mask(owner.email)})" if owner and owner.email else "")
    return {
        "method": "sendMessage",
        "chat_id": chat_id,
        "text": (
            f"{title}\n\n"
            f"Код на экране: {req.code}\n"
            f"Устройство: {_device(req.user_agent)}\n\n"
            "Если код совпадает с тем, что видите на сайте, нажмите «Да». "
            "Если вы не входили — нажмите «Это не я», никому не пересылайте это сообщение."
        ),
        "reply_markup": {"inline_keyboard": [[
            {"text": "Да, привязать" if req.link_user_id else "Да, войти",
             "callback_data": f"{CALLBACK_PREFIX}{req.id}:y"},
            {"text": "Это не я", "callback_data": f"{CALLBACK_PREFIX}{req.id}:n"},
        ]]},
    }


async def _on_button(session: AsyncSession, cb: dict) -> dict:
    tg = cb.get("from") or {}
    msg = cb.get("message") or {}
    _, rid, answer = (str(cb.get("data")) + "::").split(":")[:3]

    def edit(text: str) -> dict:
        if not msg:
            return {"method": "answerCallbackQuery", "callback_query_id": cb.get("id"), "text": text}
        return {"method": "editMessageText", "chat_id": msg["chat"]["id"], "message_id": msg["message_id"],
                "text": text}

    req = await session.get(LoginRequest, int(rid)) if rid.isdigit() else None
    if req is None or req.telegram_id != tg.get("id"):
        return edit("Этот запрос на вход не найден.")
    if req.status != "opened":
        return edit("Этот запрос на вход уже обработан.")
    if req.expires_at < _now():
        return edit("Время на подтверждение вышло. Начните вход на сайте remanso.ru заново.")
    if answer != "y":
        req.status = "denied"
        await session.commit()
        return edit("Вход отменён. Если это были не вы — просто ничего не делайте, доступа к аккаунту ни у кого нет.")
    if req.link_user_id:
        # Привязка Telegram к открытому аккаунту (например, зарегистрированному по почте)
        from app.email_login import merge_users
        target = await session.get(User, req.link_user_id)
        if target is None:
            return edit("Аккаунт для привязки не найден.")
        existing = await session.scalar(select(User).where(User.telegram_id == tg["id"]))
        if existing is not None and existing.id != target.id:
            await merge_users(session, target, existing)  # поездки из бота переедут в этот аккаунт
        if target.telegram_id and target.telegram_id != tg["id"]:
            return edit("К этому аккаунту уже привязан другой Telegram.")
        target.telegram_id = tg["id"]
        target.first_name = tg.get("first_name") or target.first_name
        target.last_name, target.username, target.language_code = (tg.get("last_name"), tg.get("username"),
                                                                   tg.get("language_code"))
        req.user_id, req.status = target.id, "linked"
        await session.commit()
        return edit("✓ Telegram привязан. Поездки из бота и с сайта теперь в одном аккаунте.")
    user = await _upsert_tg_user(session, tg)
    req.user_id, req.status = user.id, "confirmed"
    await session.commit()
    return edit("✓ Вход подтверждён. Вернитесь на сайт — вы уже вошли.")


async def poll(session: AsyncSession, token: str) -> dict:
    """Статус входа для сайта. Сессия выдаётся один раз — после этого запрос «used»."""
    req = await session.scalar(select(LoginRequest).where(LoginRequest.token_hash == token_hash(token)))
    if req is None or (req.expires_at < _now() and req.status in ("pending", "opened")):
        return {"status": "expired"}
    if req.status in ("pending", "opened", "denied", "used", "linked"):
        return {"status": {"used": "expired"}.get(req.status, req.status)}
    req.status = "used"
    raw = await issue_session(session, req.user_id, req.user_agent)
    return {"status": "ok", "session": raw}


async def user_by_session(session: AsyncSession, raw: str) -> User | None:
    ws = await session.scalar(select(WebSession).where(WebSession.token_hash == token_hash(raw)))
    if ws is None or ws.expires_at < _now():
        return None
    return await session.get(User, ws.user_id)


async def logout(session: AsyncSession, raw: str) -> None:
    await session.execute(delete(WebSession).where(WebSession.token_hash == token_hash(raw)))
    await session.commit()
