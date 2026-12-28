"""Email submission and sign-in, without external delivery or real user data."""
import asyncio
import logging
import os
from datetime import timedelta
from email import policy
from email.parser import Parser
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app import email_login, mailer
from app.config import get_settings
from app.db import Base, get_session
from app.models import EmailCode
from app.routers import auth, me


@pytest.fixture
def relay(monkeypatch):
    settings = get_settings()
    monkeypatch.setattr(settings, "mail_relay_url", "https://worker.invalid/mail")
    monkeypatch.setattr(settings, "mail_relay_key", "test-key")
    post = AsyncMock(return_value=httpx.Response(200, json={"ok": True}, headers={"CF-Ray": "test-ray"}))
    monkeypatch.setattr(httpx.AsyncClient, "post", post)
    return post


@pytest.mark.asyncio
@pytest.mark.parametrize("reply", [
    httpx.Response(502, json={"ok": True}), httpx.Response(200, text="<html>error</html>"),
    httpx.Response(200, json={"ok": False}), httpx.Response(200, json={"ok": 1}),
    httpx.Response(200, json=[]), httpx.Response(200, json={}),
])
async def test_relay_requires_explicit_acceptance(relay, reply):
    relay.return_value = reply
    with pytest.raises(RuntimeError, match="did not confirm"):
        await mailer.send("test@example.invalid", "Test", "Test")


@pytest.mark.asyncio
@pytest.mark.parametrize("purpose, title", [("login", "Вход в Remanso"), ("link", "Подтверждение почты в Remanso")])
async def test_code_and_address_not_logged(relay, caplog, purpose, title):
    recipient = "private@example.invalid"
    with caplog.at_level(logging.INFO, logger=mailer.__name__):
        await mailer.send(recipient, *email_login.code_message(purpose, "072563", 10))
    data = relay.await_args.kwargs["json"]
    msg = Parser(policy=policy.default).parsestr(data["raw"])
    assert data["to"] == recipient == msg["To"]
    assert msg["Subject"] == title
    assert [part.get_content_type() for part in msg.iter_parts()] == ["text/plain", "text/html"]
    for part in msg.iter_parts():
        assert "072563" in part.get_content() and "10 мин" in part.get_content()
    assert msg["Message-ID"] in caplog.text and "test-ray" in caplog.text
    assert "072563" not in caplog.text and recipient not in caplog.text


@pytest_asyncio.fixture
async def login(monkeypatch):
    url = os.getenv("REMANSO_SCHEDULER_TEST_DATABASE")
    if not url:
        pytest.skip("Requires the isolated PostgreSQL test database")
    engine = create_async_engine(url)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    app = FastAPI()
    app.include_router(auth.router)
    app.include_router(me.router)

    async def session():
        async with factory() as db:
            yield db

    app.dependency_overrides[get_session] = session
    send = AsyncMock()
    monkeypatch.setattr(mailer, "configured", lambda: True)
    monkeypatch.setattr(mailer, "send", send)
    numbers = iter(range(12345, 12360))
    monkeypatch.setattr(email_login.secrets, "randbelow", lambda limit: next(numbers))
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            yield client, factory, send, {"email": f"{uuid4().hex}@example.invalid"}
    finally:
        await engine.dispose()


START = "/auth/email/start"
VERIFY = "/auth/email/verify"


async def enable_resend(factory, address):
    async with factory.begin() as db:
        await db.execute(update(EmailCode).where(EmailCode.email == address["email"])
                         .values(created_at=email_login._now() - timedelta(seconds=61)))


@pytest.mark.asyncio
async def test_failure_allows_immediate_retry_and_no_phantom_success(login):
    client, factory, send, address = login
    send.side_effect = [TimeoutError(), None]
    assert (await client.post(START, json=address)).status_code == 502
    assert (await client.post(VERIFY, json={**address, "code": "012345"})).status_code == 400
    assert (await client.post(START, json=address)).json() == {"resend_in": 60, "sent": True}
    duplicate = (await client.post(START, json=address)).json()
    assert not duplicate["sent"] and 0 < duplicate["resend_in"] <= 60
    assert send.await_count == 2
    async with factory() as db:
        states = await db.scalars(select(EmailCode.delivery_status).where(
            EmailCode.email == address["email"]).order_by(EmailCode.id))
        assert list(states) == ["failed", "accepted"]
    payload = {**address, "code": "012346"}
    responses = await asyncio.gather(client.post(VERIFY, json=payload), client.post(VERIFY, json=payload))
    assert sorted(r.status_code for r in responses) == [200, 400]
    token = next(r.json()["session"] for r in responses if r.status_code == 200)
    account = await client.get("/me", headers={"Authorization": "session " + token})
    assert account.status_code == 200


@pytest.mark.asyncio
async def test_old_code_survives_only_unsuccessful_resend(login):
    client, factory, send, address = login
    send.side_effect = [None, TimeoutError(), None]
    assert (await client.post(START, json=address)).status_code == 200
    await enable_resend(factory, address)
    assert (await client.post(START, json=address)).status_code == 502
    async with factory() as db:
        assert await email_login.check(db, address["email"], "012345", "login") == address["email"]
        await db.rollback()
    assert (await client.post(START, json=address)).json()["sent"] is True
    assert (await client.post(VERIFY, json={**address, "code": "012345"})).status_code == 400
    assert (await client.post(VERIFY, json={**address, "code": "012347"})).status_code == 200


@pytest.mark.asyncio
async def test_pending_is_neither_verifiable_nor_reported_as_sent(login):
    client, factory, send, address = login
    started, release = asyncio.Event(), asyncio.Event()

    async def wait_for_relay(*args):
        started.set()
        await release.wait()

    send.side_effect = wait_for_relay
    first = asyncio.create_task(client.post(START, json=address))
    try:
        await asyncio.wait_for(started.wait(), 5)
        duplicate = await asyncio.wait_for(client.post(START, json=address), 5)
        assert duplicate.status_code == 429 and "retry-after" in duplicate.headers
        assert send.await_count == 1
        assert (await client.post(VERIFY, json={**address, "code": "012345"})).status_code == 400
        await enable_resend(factory, address)
        send.side_effect = None
        assert (await client.post(START, json=address)).json()["sent"] is True
    finally:
        release.set()
        result = await first
    assert result.status_code == 409
    assert (await client.post(VERIFY, json={**address, "code": "012346"})).status_code == 200


@pytest.mark.asyncio
async def test_throttle_survives_relay_outage(login):
    client, _, send, address = login
    send.side_effect = TimeoutError()
    for _ in range(email_login.MAX_PER_HOUR):
        assert (await client.post(START, json=address)).status_code == 502
    assert (await client.post(START, json=address)).status_code == 429
    assert send.await_count == email_login.MAX_PER_HOUR


@pytest.mark.asyncio
async def test_link_code_is_not_reused_for_sign_in(login):
    client, _, send, address = login
    await client.post(START, json=address)
    signed_in = await client.post(VERIFY, json={**address, "code": "012345"})
    headers = {"Authorization": "session " + signed_in.json()["session"]}
    other = {"email": f"{uuid4().hex}@example.invalid"}
    link = "/auth/link-email"
    first = await client.post(link + "/start", json=other, headers=headers)
    assert first.json()["sent"] is True
    second = await client.post(link + "/start", json=other, headers=headers)
    assert second.json()["sent"] is False
    assert (await client.post(START, json=other)).status_code == 429
    payload = {**other, "code": "012346"}
    assert (await client.post(VERIFY, json=payload)).status_code == 400
    assert (await client.post(link + "/verify", json=payload, headers=headers)).status_code == 200
    assert send.await_count == 2
