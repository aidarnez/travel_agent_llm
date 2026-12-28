"""Отправка писем через SMTP (ящик на домене, например no-reply@remanso.ru)."""

import asyncio
import logging
import smtplib
import ssl
from email.message import EmailMessage
from email.policy import SMTP as SMTP_POLICY
from email.utils import formatdate, make_msgid, parseaddr

import httpx

from app.config import get_settings

logger = logging.getLogger(__name__)


def configured() -> bool:
    s = get_settings()
    return bool(s.mail_relay_url and s.mail_relay_key) or bool(s.smtp_host and s.smtp_user and s.smtp_password)


def _build(to: str, subject: str, text: str, html: str | None) -> EmailMessage:
    s = get_settings()
    msg = EmailMessage()
    msg["From"], msg["To"], msg["Subject"] = s.smtp_from, to, subject
    msg["Date"] = formatdate(localtime=False)
    msg["Message-ID"] = make_msgid(domain=_sender(s.smtp_from).split("@")[-1] or None)
    # base64 — письмо целиком из ASCII, русский текст не портится ни на одном SMTP-сервере
    msg.set_content(text, cte="base64")
    if html:
        msg.add_alternative(html, subtype="html", cte="base64")
    return msg


def _sender(header: str) -> str:
    """'Remanso <no-reply@remanso.ru>' → 'no-reply@remanso.ru'"""
    return parseaddr(header)[1]


async def _send_relay(msg: EmailMessage, to: str) -> None:
    """Через Cloudflare Worker: у Selectel закрыты SMTP-порты, а HTTPS открыт."""
    s = get_settings()
    raw = msg.as_bytes(policy=SMTP_POLICY).decode("utf-8")
    async with httpx.AsyncClient(timeout=25) as client:
        r = await client.post(
            s.mail_relay_url,
            headers={"X-Relay-Key": s.mail_relay_key},
            json={"from": _sender(s.smtp_from), "to": to, "raw": raw},
        )
    # Ответ Worker подтверждает приём письма SMTP-сервером. Прокси тоже
    # может вернуть HTTP 200, в том числе с HTML вместо квитанции.
    try:
        result = r.json()
    except ValueError:
        result = None
    if r.status_code != 200 or not isinstance(result, dict) or result.get("ok") is not True:
        # Worker может вернуть адрес или фрагмент письма в тексте ошибки.
        logger.warning(
            "mail relay rejected message_id=%s http=%s ray=%s",
            msg["Message-ID"],
            r.status_code,
            r.headers.get("cf-ray", "-"),
        )
        raise RuntimeError("Mail relay did not confirm SMTP acceptance")
    logger.info("mail relay accepted message_id=%s ray=%s", msg["Message-ID"], r.headers.get("cf-ray", "-"))


def _send(msg: EmailMessage) -> None:
    s = get_settings()
    ctx = ssl.create_default_context()
    # SSL сразу при подключении: 465 — стандартный, 1127 — почтовый сервис Selectel (smtp.mail.selcloud.ru)
    if s.smtp_port in (465, 1127):
        with smtplib.SMTP_SSL(s.smtp_host, s.smtp_port, context=ctx, timeout=20) as smtp:
            smtp.login(s.smtp_user, s.smtp_password)
            smtp.send_message(msg)
    else:
        with smtplib.SMTP(s.smtp_host, s.smtp_port, timeout=20) as smtp:
            if smtp.has_extn("starttls"):  # 587 — STARTTLS; 1126 у Selectel без шифрования
                smtp.starttls(context=ctx)
                smtp.ehlo()
            smtp.login(s.smtp_user, s.smtp_password)
            smtp.send_message(msg)


async def send(to: str, subject: str, text: str, html: str | None = None) -> None:
    """Отправляет письмо в отдельном потоке, чтобы не блокировать сервер.
    Общий лимит 25 секунд: если почтовый сервер недоступен (закрыт порт, не резолвится имя),
    запрос не висит бесконечно, а падает с понятной ошибкой в логе."""
    s = get_settings()
    msg = _build(to, subject, text, html)
    logger.info("mail submission message_id=%s domain=%s", msg["Message-ID"], to.rsplit("@", 1)[-1])
    if s.mail_relay_url and s.mail_relay_key:
        await _send_relay(msg, to)
        return
    try:
        await asyncio.wait_for(asyncio.to_thread(_send, msg), timeout=25)
    except TimeoutError as exc:
        raise TimeoutError(
            f"SMTP {s.smtp_host}:{s.smtp_port} не ответил за 25 секунд — порт закрыт или сервер недоступен"
        ) from exc
    logger.info("smtp accepted message_id=%s", msg["Message-ID"])
