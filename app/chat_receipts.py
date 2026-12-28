"""Client retries share a transaction-scoped lock. Store no message text."""

from fastapi import HTTPException
from sqlalchemy import event, func, select, update

from app import workspace_versions as versions
from app.models import Trip

KEY = "_chat_receipts"


async def replay(session, uid, body):
    if not body.request_id:
        return None
    token = str(body.request_id)
    digest = versions.fingerprint(body.model_dump(mode="json"))
    await session.execute(select(func.pg_advisory_xact_lock(func.hashtextextended(f"chat:{uid}:{token}", 0))))
    existing = await session.scalar(
        select(Trip).where(Trip.user_id == uid, Trip.meta[KEY].contains([{"id": token}]))
    )
    if existing:
        if existing.deleted_at or not any(r == {"id": token, "digest": digest} for r in existing.meta[KEY]):
            raise HTTPException(409, "Этот запрос уже использован. Обновите поездку.")
        return await versions.reload_trip(session, existing.id)
    session.info["receipt"] = {"id": token, "digest": digest}
    return None


def attach(session, trip):
    receipt = session.info.pop("receipt", None)
    if not receipt:
        return
    tid = trip.id

    # Old workspace operations may commit inside a handler. Stamp its first
    # outer commit, never an intermediate savepoint or a rolled-back write.
    @event.listens_for(session.sync_session, "before_commit")
    def record(db):
        if db.in_nested_transaction() or db.info.get("receipted"):
            return
        db.flush()
        meta = db.scalar(select(Trip.meta).where(Trip.id == tid, Trip.deleted_at.is_(None)).with_for_update())
        if meta is None:
            raise HTTPException(409, "Поездка недоступна.")
        previous = meta.get(KEY, [])
        receipts = [previous[0], *previous[1:][-30:], receipt] if previous else [receipt]
        db.execute(
            update(Trip)
            .where(Trip.id == tid)
            .values(meta={**meta, KEY: receipts}, updated_at=Trip.updated_at)
            .execution_options(synchronize_session=False)
        )
        db.info["receipted"] = True
