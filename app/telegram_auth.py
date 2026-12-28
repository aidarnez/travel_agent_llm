"""Проверка initData из Telegram Mini App.

Документация: https://core.telegram.org/bots/webapps#validating-data-received-via-the-mini-app
Модуль не зависит от сторонних библиотек — только stdlib.
"""

import hashlib
import hmac
import json
import time
from dataclasses import dataclass
from urllib.parse import parse_qsl


class InitDataError(ValueError):
    """initData не прошла проверку."""


@dataclass(frozen=True)
class TelegramUser:
    id: int
    first_name: str
    last_name: str | None = None
    username: str | None = None
    language_code: str | None = None


def validate_init_data(init_data: str, bot_token: str, max_age_seconds: int = 86400) -> TelegramUser:
    """Проверяет подпись initData и возвращает пользователя Telegram.

    Raises:
        InitDataError: подпись неверна, данные устарели или в них нет пользователя.
    """
    if not init_data:
        raise InitDataError("empty init data")

    pairs = dict(parse_qsl(init_data, keep_blank_values=True, strict_parsing=False))
    received_hash = pairs.pop("hash", None)
    if not received_hash:
        raise InitDataError("hash is missing")

    # data-check-string: все поля, кроме hash, отсортированные по ключу, через \n
    data_check_string = "\n".join(f"{k}={v}" for k, v in sorted(pairs.items()))
    secret_key = hmac.new(b"WebAppData", bot_token.encode(), hashlib.sha256).digest()
    expected_hash = hmac.new(secret_key, data_check_string.encode(), hashlib.sha256).hexdigest()

    if not hmac.compare_digest(expected_hash, received_hash):
        raise InitDataError("invalid hash")

    try:
        auth_date = int(pairs.get("auth_date", "0"))
    except ValueError as exc:
        raise InitDataError("invalid auth_date") from exc
    if max_age_seconds and time.time() - auth_date > max_age_seconds:
        raise InitDataError("init data is expired")

    raw_user = pairs.get("user")
    if not raw_user:
        raise InitDataError("user is missing")
    try:
        user = json.loads(raw_user)
        return TelegramUser(
            id=int(user["id"]),
            first_name=user.get("first_name", ""),
            last_name=user.get("last_name"),
            username=user.get("username"),
            language_code=user.get("language_code"),
        )
    except (ValueError, KeyError, TypeError) as exc:
        raise InitDataError("invalid user payload") from exc
