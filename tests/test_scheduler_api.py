"""Integration tests on a dedicated PostgreSQL database supplied by the caller."""

import asyncio
import os
from datetime import date

import pytest
import pytest_asyncio
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.db import Base, get_session
from app.deps import get_current_user
from app.models import Trip, TripItem, User
from app.routers import chat, trips


@pytest_asyncio.fixture
async def api_client(monkeypatch):
    url = os.getenv("REMANSO_SCHEDULER_TEST_DATABASE")
    if not url:
        pytest.skip("Set REMANSO_SCHEDULER_TEST_DATABASE to a dedicated empty PostgreSQL database")
    engine = create_async_engine(url)
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(trips.prefetch, "after_form", lambda *_: None)
    app = FastAPI()
    app.include_router(trips.router)
    app.include_router(chat.router)
    async with factory.begin() as db:
        owner, other = User(first_name="A"), User(first_name="B")
        db.add_all((owner, other))
        await db.flush()
        trip = Trip(
            user_id=owner.id,
            destination="Казань",
            title="Казань",
            status="planned",
            start_date=date(2026, 12, 18),
            end_date=date(2026, 12, 20),
            meta={
                "stage": "planned",
                "timezone": "Europe/Moscow",
                "brief": {"days": 3, "destination": "Казань", "origin": "Москва", "travelers": 2},
                "tickets": {
                    "outbound": {
                        "items": [
                            {
                                "id": "early",
                                "mode": "rail",
                                "arrival_at": "2026-12-18T08:30+03:00",
                                "to": {"name": "Казань", "lat": 55.79, "lon": 49.12},
                            },
                            {
                                "id": "late",
                                "mode": "rail",
                                "arrival_at": "2026-12-18T22:30+03:00",
                                "to": {"name": "Казань", "lat": 55.79, "lon": 49.12},
                            },
                        ]
                    },
                    "return": {
                        "items": [
                            {
                                "id": "back",
                                "mode": "rail",
                                "departure_at": "2026-12-20T19:00+03:00",
                                "from": {"name": "Казань", "lat": 55.79, "lon": 49.12},
                            }
                        ]
                    },
                },
                "hotels": {
                    "items": [
                        {
                            "id": "h1",
                            "name": "Отель 1",
                            "lat": 55.79,
                            "lon": 49.12,
                            "check_in_time": "14:00",
                            "check_out_time": "12:00",
                        },
                        {
                            "id": "h2",
                            "name": "Отель 2",
                            "lat": 55.797,
                            "lon": 49.12,
                            "check_in_time": "14:00",
                            "check_out_time": "12:00",
                        },
                    ]
                },
            },
        )
        db.add(trip)
        await db.flush()
        db.add_all(
            TripItem(
                trip_id=trip.id,
                day=day,
                position=pos,
                title=title,
                kind="place",
                lat=lat,
                lon=lon,
                data={"duration_min": 50},
            )
            for day, pos, title, lat, lon in [
                (1, 0, "А", 55.79, 49.12),
                (1, 1, "В", 55.88, 49.25),
                (1, 2, "Б", 55.791, 49.121),
                (2, 0, "Г", 55.794, 49.12),
            ]
        )
        trip_id, owner_id, other_id = trip.id, owner.id, other.id

    async def session():
        async with factory() as db:
            yield db

    identity = User(id=owner_id, preferences={})
    app.dependency_overrides[get_session] = session
    app.dependency_overrides[get_current_user] = lambda: identity
    async with AsyncClient(
        transport=ASGITransport(app=app, raise_app_exceptions=False), base_url="http://test"
    ) as client:
        yield client, f"/trips/{trip_id}", identity, other_id
    await engine.dispose()


def item_ids(trip):
    return {row["id"] for row in trip["items"]}


def event_ids(trip):
    return {
        v
        for day in trip["meta"]["schedule"]["days"]
        for v in [*day["unscheduled"], *(e["visit_id"] for e in day["events"] if e["visit_id"])]
    }


@pytest.mark.asyncio
async def test_preview_and_commit_large_visit_batch(api_client):
    client, url, *_ = api_client
    visits = [dict(title=f"Парк {i}", lat=55.79, lon=49.12 + i * 0.001, duration_min=15) for i in range(16)]
    body = dict(day=3, visits=visits, expected_revision="legacy")
    preview = await client.post(url + "/visit-batch", json=body)
    assert preview.status_code == 200, preview.text
    order = preview.json()["order"]
    assert sorted(order) == list(range(-16, 0))
    saved = await client.post(url + "/visit-batch", json=dict(body, commit=True, order=order))
    assert saved.status_code == 200, saved.text
    trip = (await client.get(url)).json()
    assert {v["title"] for v in visits} == {v["title"] for v in trip["items"] if v["day"] == 3}


@pytest.mark.asyncio
async def test_guest_route_revalidated_and_saved_once(api_client, monkeypatch):
    from app.routers import catalog

    async def places(*args, **kwargs):
        return [
            dict(id=str(i), title=f"Музей {i}", lat=55.79, lon=lon) for i, lon in enumerate([49.11, 49.12, 49.13, 250])
        ]

    monkeypatch.setattr(catalog, "places", places)
    client, _, identity, other = api_client
    draft = dict(key="6b3317b4-d504-495b-85a1-9ef55b138585", days=[["1", "0"], ["2"]])
    body = dict(empty=True, brief=dict(destination="Казань", start_date="2027-01-09", days=2, travelers=3))
    for days in ([["1"]], [["1"], ["1"]], [["1"], ["3"]], [["1"], ["unknown"]]):
        response = await client.post("/chat/prepare", json={**body, "guest": {**draft, "days": days}})
        assert response.status_code in (409, 422)
    body["guest"] = draft
    saved = await client.post("/chat/prepare", json=body)
    assert saved.status_code == 201, saved.text
    trip = saved.json()
    assert [(o["day"], o["title"]) for o in trip["items"]] == [(1, "Музей 1"), (1, "Музей 0"), (2, "Музей 2")]
    assert trip["meta"]["brief"]["travelers"] == 3
    assert event_ids(trip) == item_ids(trip)
    assert (await client.post("/chat/prepare", json=body)).json()["id"] == trip["id"]
    identity.id = other
    assert (await client.post("/chat/prepare", json=body)).json()["id"] != trip["id"]


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["lunch", "snack", "dinner", "breakfast"])
async def test_meal_replaces_only_the_selected_break(api_client, monkeypatch, kind):
    from app import nearby_places

    async def nearby(*args):
        return [
            dict(
                id="osm_node_1",
                title="Кафе",
                lat=55.794,
                lon=49.120,
                address="Центр",
                url="https://www.openstreetmap.org/node/1",
            )
        ]

    monkeypatch.setattr(nearby_places, "dining", nearby)
    client, url, *_ = api_client
    trip = (await client.get(url)).json()
    ids = [row["id"] for row in trip["items"] if row["day"] == 2]
    trip = (
        await client.post(
            url + "/workspace-item", json=dict(operation="reorder", day=2, ordered_ids=ids, original_ids=ids)
        )
    ).json()
    if kind == "snack":
        response = await client.patch(
            url + "/schedule/block",
            json=dict(
                day=2,
                title="Перекус",
                kind=kind,
                start="16:20",
                duration=30,
                expected_revision=trip["meta"].get("_schedule_revision", "legacy"),
            ),
        )
        assert response.status_code == 200
        trip = response.json()
    meta = trip["meta"]
    old = next(e for e in meta["schedule"]["days"][1]["events"] if e["kind"] == kind)
    body = dict(
        day=2,
        key=old["id"],
        expected_revision=meta.get("_schedule_revision", "legacy"),
        kind="cafe",
        place="osm_node_1",
    )
    path = url + "/schedule/meal"
    assert (await client.patch(path, json={**body, "place": "unverified"})).status_code == 409
    result = await client.patch(path, json=body)
    assert result.status_code == 200, result.text
    saved = result.json()
    events = saved["meta"]["schedule"]["days"][1]["events"]
    assert not any(e["kind"] == kind for e in events)
    chosen = next(e for e in events if e["kind"] == "restaurant")
    assert chosen["duration"] == old["duration"]
    assert chosen["coordinates"] == [55.794, 49.12]
    assert chosen["start"] == old["start"]
    assert item_ids(saved) == item_ids(trip) | {chosen["visit_id"]}
    assert (await client.patch(path, json=body)).status_code == 409
    undone = (await client.post(url + "/undo")).json()
    assert item_ids(undone) == item_ids(trip)


@pytest.mark.asyncio
async def test_blocks_persist_through_optimization_and_reject_conflicts(api_client):
    client, url, *_ = api_client
    path = url + "/schedule/block"

    async def save(data, **changes):
        body = dict(
            day=2,
            title="Встреча с друзьями",
            kind="meeting",
            start="16:00",
            duration=45,
            expected_revision=data["meta"].get("_schedule_revision", "legacy"),
        )
        return await client.patch(path, json={**body, **changes})

    original = (await client.get(url)).json()
    created = await save(original)
    assert created.status_code == 200, created.text
    updated = created.json()
    (key,) = updated["meta"]["schedule_blocks"]
    assert (await save(original)).status_code == 409
    assert (await save(updated, start="16:15")).status_code == 422
    assert (await save(updated, start="23:55")).status_code == 422
    assert (await save(updated, day=4)).status_code == 422
    assert (await save(updated, key=key, day=1, deleted=True)).status_code == 422
    edited = await save(updated, key=key, title="Поздний обед", kind="lunch", start="14:10")
    assert edited.status_code == 200, edited.text
    assert edited.json()["meta"]["schedule"]["days"][0] == updated["meta"]["schedule"]["days"][0]
    opt = await client.post(
        url + "/optimize",
        json={"mode": "optimize_trip", "expected_revision": edited.json()["meta"]["_schedule_revision"]},
    )
    assert opt.status_code == 200, opt.text
    saved = (await client.get(url)).json()
    (meal,) = [e for e in saved["meta"]["schedule"]["days"][1]["events"] if e["kind"] == "lunch"]
    assert (meal["id"], meal["title"], meal["start"], meal["duration"]) == (key, "Поздний обед", 850, 45)
    assert item_ids(original) == item_ids(saved)
    deleted = await save(saved, key=key, deleted=True)
    assert deleted.status_code == 200 and not deleted.json()["meta"]["schedule_blocks"]
    undo = await client.post(url + "/undo")
    assert key in undo.json()["meta"]["schedule_blocks"]


@pytest.mark.asyncio
async def test_api_reorder_optimize_break_and_undo(api_client):
    client, url, identity, other = api_client
    old = (await client.get(url)).json()
    ids = [row["id"] for row in old["items"] if row["day"] == 1]
    response = await client.post(
        url + "/workspace-item", json={"operation": "reorder", "day": 1, "ordered_ids": ids, "original_ids": ids}
    )
    assert response.status_code == 200, response.text
    base = response.json()
    revision = base["meta"]["_schedule_revision"]
    assert event_ids(base) == item_ids(old)
    wrong = await client.post(url + "/optimize", json={"mode": "optimize_day", "day": 4, "expected_revision": revision})
    assert wrong.status_code == 422
    result = await client.post(
        url + "/optimize", json={"mode": "optimize_day", "day": 1, "expected_revision": revision}
    )
    assert result.status_code == 200, result.text
    changed = result.json()["trip"]
    assert result.json()["optimization"]["improved"]
    assert changed["meta"]["schedule"]["days"][1] == base["meta"]["schedule"]["days"][1]
    still = await client.post(
        url + "/optimize",
        json={"mode": "optimize_day", "day": 1, "expected_revision": changed["meta"]["_schedule_revision"]},
    )
    assert not still.json()["optimization"]["improved"]
    assert still.json()["trip"]["meta"]["_workspace_undo"] == changed["meta"]["_workspace_undo"]
    late = await client.post(url + "/optimize", json={"mode": "optimize_day", "day": 1, "expected_revision": revision})
    assert late.status_code == 409
    restored = await client.post(url + "/undo")
    assert restored.status_code == 200, restored.text
    restored = restored.json()
    assert restored["meta"]["schedule"] == base["meta"]["schedule"]
    assert event_ids(restored) == item_ids(restored) == item_ids(old)

    lunch = next(e for e in restored["meta"]["schedule"]["days"][0]["events"] if e["kind"] == "lunch")
    deleted = await client.patch(
        url + "/schedule/break",
        json={
            "day": 1,
            "key": lunch["id"],
            "deleted": True,
            "expected_revision": restored["meta"]["_schedule_revision"],
        },
    )
    assert deleted.status_code == 200, deleted.text
    removed = await client.delete(url + f"/items/{ids[0]}")
    assert removed.status_code == 204, removed.text
    reloaded = (await client.get(url)).json()
    assert ids[0] not in event_ids(reloaded)
    assert not any(e["kind"] == "lunch" for e in reloaded["meta"]["schedule"]["days"][0]["events"])
    undo = (await client.post(url + "/undo")).json()
    assert item_ids(undo) == event_ids(undo) == item_ids(old)

    identity.id = other
    denied = await client.post(url + "/optimize", json={"mode": "optimize_trip", "expected_revision": "legacy"})
    assert denied.status_code == 404


@pytest.mark.asyncio
async def test_concurrent_edit_wins_and_failed_write_rolls_back(api_client, monkeypatch):
    client, url, _, _ = api_client
    old = (await client.get(url)).json()
    item = old["items"][0]["id"]
    event = asyncio.Event()
    release = asyncio.Event()
    original = trips.asyncio.to_thread

    def is_search(function):
        return function is trips.build_schedule

    async def paused(function, *args, **kwargs):
        if is_search(function) and kwargs.get("mode") == "optimize_trip":
            event.set()
            await release.wait()
        return await original(function, *args, **kwargs)

    monkeypatch.setattr(trips.asyncio, "to_thread", paused)
    task = asyncio.create_task(
        client.post(url + "/optimize", json={"mode": "optimize_trip", "expected_revision": "legacy"})
    )
    try:
        await asyncio.wait_for(event.wait(), 5)
        updated = await client.patch(url + f"/items/{item}", json={"start_time": "10:15"})
        assert updated.status_code == 200, updated.text
    finally:
        release.set()
    assert (await task).status_code == 409
    before = (await client.get(url)).json()

    original_write = trips.scheduler.apply_result

    def failing(*args, **kwargs):
        original_write(*args, **kwargs)
        raise RuntimeError("test: failure during write")

    monkeypatch.setattr(trips.scheduler, "apply_result", failing)
    edit = await client.patch(url + f"/items/{item}", json={"title": "Изменённое место"})
    assert edit.status_code == 500
    assert (await client.get(url)).json() == before


@pytest.mark.asyncio
async def test_kazan_booking_change_and_chat(api_client):
    client, url, _, _ = api_client
    old = (await client.get(url)).json()
    visit_ids = item_ids(old)
    first, second = old["items"][:2]

    async def choice(kind, offer):
        response = await client.patch(url + "/choice", json={"kind": kind, "item_id": offer})
        assert response.status_code == 200, response.text
        return response.json()

    await choice("hotel", "h1")
    await choice("outbound", "early")
    base = await choice("return", "back")
    assert event_ids(base) == visit_ids
    await client.post(url + "/workspace-item", json={"operation": "lock", "item_id": first["id"], "locked": True})
    pin = await client.patch(url + f"/items/{second['id']}", json={"start_time": "10:00"})
    assert pin.status_code == 200, pin.text
    late = await choice("outbound", "late")
    assert first["id"] in late["meta"]["schedule"]["days"][0]["unscheduled"]
    assert any(w["code"] == "ARRIVAL_CONFLICT" for w in late["meta"]["schedule"]["warnings"])
    assert event_ids(late) == visit_ids
    await choice("outbound", "early")
    changed_hotel = await choice("hotel", "h2")
    assert any("Отель 2" in e["title"] for e in changed_hotel["meta"]["schedule"]["days"][0]["events"])
    moved = await client.patch(url + f"/items/{second['id']}", json={"day": 2})
    assert moved.status_code == 200
    before = (await client.get(url)).json()
    read = await client.post("/chat", json={"trip_id": old["id"], "message": "Во сколько выйти из отеля?"})
    assert read.status_code == 200, read.text
    assert "Выход из отеля" in read.json()["reply"]
    assert read.json()["trip"]["meta"]["schedule"] == before["meta"]["schedule"]
    assert read.json()["trip"]["meta"]["_schedule_revision"] == before["meta"]["_schedule_revision"]
    optimized = await client.post("/chat", json={"trip_id": old["id"], "message": "Оптимизируй маршрут"})
    assert optimized.status_code == 200, optimized.text
    assert event_ids(optimized.json()["trip"]) == visit_ids
    reloaded = (await client.get(url)).json()
    assert event_ids(reloaded) == visit_ids
    removed = await client.delete(url + "/choice/hotel")
    assert removed.status_code == 200 and "hotel_choice" not in removed.json()["meta"]
    assert event_ids(removed.json()) == visit_ids


@pytest.mark.asyncio
async def test_chat_edit_and_delete_lunch_then_editor_and_undo(api_client):
    client, url, _, _ = api_client
    initial = (await client.get(url)).json()
    selected = await client.patch(url + "/choice", json={"kind": "hotel", "item_id": "h1"})
    assert selected.status_code == 200, selected.text
    for text, duration in [("Перенеси обед на 12:50 в день 2", 60), ("Сократи обед на 15 минут в день 2", 45)]:
        response = await client.post("/chat", json={"trip_id": initial["id"], "message": text})
        assert response.status_code == 200, response.text
        payload = response.json()
        assert "обновлён" in payload["reply"], payload["reply"]
        (item,) = [e for e in payload["trip"]["meta"]["schedule"]["days"][1]["events"] if e["kind"] == "lunch"]
        assert (item["start"], item["duration"]) == (770, duration)

    delete = await client.post("/chat", json={"trip_id": initial["id"], "message": "Удали обед в день 2"})
    assert delete.status_code == 200 and "удалён" in delete.json()["reply"], delete.text
    current = (await client.get(url)).json()
    first = current["items"][0]
    add = await client.post(
        url + "/workspace-item",
        json={
            "operation": "save",
            "title": first["title"],
            "day": 2,
            "lat": first["lat"],
            "lon": first["lon"],
            "duration_min": 60,
            "expected_revision": current["meta"]["_schedule_revision"],
        },
    )
    assert add.status_code == 200, add.text
    detour = add.json()
    assert item_ids(detour) == event_ids(detour) and len(item_ids(detour)) == len(item_ids(initial)) + 1
    repeat = next(i for i in item_ids(detour) - item_ids(initial))
    assert not any(e["kind"] == "lunch" for e in detour["meta"]["schedule"]["days"][1]["events"])

    replace_visit = await client.post(
        url + "/workspace-item",
        json={
            "operation": "save",
            "item_id": repeat,
            "title": "Новый музей",
            "day": 3,
            "lat": 55.78,
            "lon": 49.1,
            "duration_min": 75,
            "lock_time": True,
            "start_time": "11:30",
        },
    )
    assert replace_visit.status_code == 200, replace_visit.text
    updated = replace_visit.json()
    assert item_ids(updated) == item_ids(detour) == event_ids(updated)
    row = next(i for i in updated["items"] if i["id"] == repeat)
    assert (row["title"], row["day"], row["data"]["locked_time"]) == ("Новый музей", 3, "11:30")
    param = await client.patch(
        url + "/parameters",
        json={
            "destination": "Казань",
            "start_date": "2026-12-18",
            "days": 3,
            "travelers": 2,
            "pace": "relaxed",
            "confirm": True,
        },
    )
    assert param.status_code == 200, param.text
    assert not any(e["kind"] == "lunch" for e in param.json()["meta"]["schedule"]["days"][1]["events"])
    shorter = await client.patch(
        url + "/parameters",
        json={
            "destination": "Казань",
            "start_date": "2026-12-18",
            "days": 2,
            "travelers": 2,
            "pace": "packed",
            "confirm": True,
        },
    )
    assert shorter.status_code == 409
    assert event_ids((await client.get(url)).json()) == item_ids(detour)
    restored = await client.post(url + "/undo")
    assert restored.status_code == 200 and event_ids(restored.json()) == item_ids(detour)


@pytest.mark.asyncio
async def test_history_snapshot_restore_and_stale_write(api_client):
    client, url, identity, other = api_client
    original = (await client.get(url)).json()
    deleted = original["items"][0]["id"]
    response = await client.post(url + "/workspace-item", json={"operation": "delete", "item_id": deleted})
    assert response.status_code == 200, response.text
    changed = response.json()
    assert deleted not in item_ids(changed)
    page = (await client.get(url + "/history")).json()
    assert page["head"] == page["current"] == 2
    assert [v["number"] for v in page["versions"]] == [2, 1]
    assert "snapshot" not in page["versions"][0]
    assert (await client.get(url + "/history?before=2")).json()["versions"] == page["versions"][1:]
    preview = (await client.get(url + "/history/1")).json()
    assert len(preview["items"]) == len(original["items"])
    payload = {"expected_head": 2, "expected_state": page["state"]}
    result = await client.post(url + "/history/1/restore", json=payload)
    assert result.status_code == 200, result.text
    assert item_ids(result.json()) == item_ids(original)
    assert (await client.post(url + "/history/1/restore", json=payload)).status_code == 409
    page = (await client.get(url + "/history")).json()
    assert page["current"] == page["head"] == 3
    assert len(page["versions"]) == 3
    payload = {"expected_head": 3, "expected_state": page["state"]}
    replay = await client.post(url + "/history/2/restore", json=payload)
    assert replay.status_code == 200, replay.text
    assert item_ids(replay.json()) == item_ids(changed)
    assert event_ids(replay.json()) == item_ids(changed)
    undone = await client.post(url + "/undo")
    assert undone.status_code == 200, undone.text
    assert item_ids(undone.json()) == item_ids(original)
    assert (await client.get(url + "/history")).json()["head"] == 5
    identity.id = other
    assert (await client.get(url + "/history")).status_code == 404
    assert (await client.get(url + "/history/1")).status_code == 404
    assert (await client.post(url + "/history/1/restore", json=payload)).status_code == 404


@pytest.mark.asyncio
async def test_place_insertion_and_unscheduled_drag(api_client):
    client, url, *_ = api_client
    old = (await client.get(url)).json()
    ids = [row["id"] for row in old["items"] if row["day"] == 1]
    other = next(row["id"] for row in old["items"] if row["day"] == 2)
    save = dict(operation="save", day=1, title="Моя встреча", duration_min=25, lat=55.792, lon=49.123)

    async def edit(**body):
        return await client.post(url + "/workspace-item", json=body)

    assert (await edit(**save, before_item_id=other)).status_code == 409
    assert (await edit(**{**save, "lat": 0, "lon": 0})).status_code == 422
    insertion = dict(**save, before_item_id=ids[1], slot_start="13:55")
    preview = await client.post(url + "/visit-preview", json=insertion)
    assert preview.status_code == 200, preview.text
    forecast = [e for e in preview.json()["events"] if e["visit_id"]]
    assert forecast[1]["visit_id"] == -1
    unchanged = (await client.get(url)).json()
    assert item_ids(unchanged) == item_ids(old)
    assert unchanged["meta"].get("_schedule_revision") == old["meta"].get("_schedule_revision")
    result = await edit(**insertion)
    assert result.status_code == 200, result.text
    trip = result.json()
    (new_id,) = item_ids(trip) - item_ids(old)
    day = trip["meta"]["schedule"]["days"][0]
    visits = [e for e in day["events"] if e["visit_id"]]
    assert [e["visit_id"] for e in visits][:3] == [ids[0], new_id, ids[1]]
    assert visits[1]["start"] >= 13 * 60 + 55
    assert visits[1]["start"] == forecast[1]["start"]
    late = await edit(**save, item_id=new_id, before_item_id=ids[1], slot_start="23:59")
    day = late.json()["meta"]["schedule"]["days"][0]
    assert new_id in day["unscheduled"]
    visible = [e["visit_id"] for e in day["events"] if e["visit_id"]] + day["unscheduled"]
    move = dict(operation="reorder", day=1, moved_id=new_id, ordered_ids=[new_id, *ids])
    assert (await edit(**move, original_ids=visible[::-1])).status_code == 409
    moved = await edit(**move, original_ids=visible)
    assert moved.status_code == 200, moved.text
    day = moved.json()["meta"]["schedule"]["days"][0]
    assert not day["unscheduled"]
    assert [e["visit_id"] for e in day["events"] if e["visit_id"]] == [new_id, *ids]


@pytest.mark.asyncio
async def test_parked_visit_enters_schedule_only_on_request(api_client):
    client, url, *_ = api_client
    old = (await client.get(url)).json()
    save = dict(operation="save", day=2, title="Моя точка", duration_min=40, lat=55.792, lon=49.123)
    parked = (await client.post(url + "/workspace-item", json=dict(**save, pending_placement=True))).json()
    (new_id,) = item_ids(parked) - item_ids(old)
    day = parked["meta"]["schedule"]["days"][1]
    assert day["unscheduled"] == [new_id]
    scheduled = [e["visit_id"] for e in day["events"] if e["visit_id"]]
    insert = dict(**save, item_id=new_id, before_item_id=scheduled[0])
    preview = (await client.post(url + "/visit-preview", json=insert)).json()
    assert [e["visit_id"] for e in preview["events"] if e["visit_id"]] == [-1, *scheduled]
    move = dict(
        operation="reorder", day=2, moved_id=new_id, ordered_ids=[new_id, *scheduled], original_ids=[*scheduled, new_id]
    )
    moved = (await client.post(url + "/workspace-item", json=move)).json()
    day = moved["meta"]["schedule"]["days"][1]
    assert day["unscheduled"] == []
    assert [e["visit_id"] for e in day["events"] if e["visit_id"]] == [new_id, *scheduled]
    assert item_ids(moved) == item_ids(parked)


@pytest.mark.asyncio
async def test_editor_looks_up_only_missing_place_names(api_client, monkeypatch):
    from unittest.mock import AsyncMock

    from app import route_edit

    client, url, *_ = api_client
    catalog = [dict(id=str(i + 1), title=f"Музей {i}", category="Музей", lat=55.8, lon=49.12) for i in range(45)]
    monkeypatch.setattr(route_edit, "location_names", AsyncMock(return_value=["Тула", "Казань", "Москва"]))
    monkeypatch.setattr(route_edit, "places_in_location", AsyncMock(return_value=catalog))
    monkeypatch.setattr(route_edit, "cached_osm_places", AsyncMock(return_value=[]))
    lookup = AsyncMock(return_value=None)
    monkeypatch.setattr(route_edit, "find_osm_route_place", lookup)
    endpoint = url + "/editor-places"
    assert len((await client.get(endpoint)).json()) == 40
    assert len((await client.get(endpoint, params={"limit": 500})).json()) == 45
    matches = (await client.get(endpoint, params={"q": "музей 42"})).json()
    assert [r["title"] for r in matches] == ["Музей 42"]
    lookup.assert_not_awaited()
    assert (await client.get(endpoint, params={"q": "Дом художника"})).json() == []
    lookup.assert_awaited_once_with("Казань", "Дом художника")


@pytest.mark.asyncio
async def test_custom_stop_without_coordinates_and_move(api_client):
    client, url, *_ = api_client
    change = dict(
        operation="save",
        day=3,
        without_point=True,
        category="activity",
        title="Встреча",
        address="У входа",
        duration_min=30,
        lock_time=True,
        start_time="11:00",
        protect_schedule=True,
    )
    preview = await client.post(url + "/visit-preview", json=change)
    assert preview.status_code == 200 and not preview.json()["conflicts"]
    response = await client.post(url + "/workspace-item", json=change)
    assert response.status_code == 200, response.text
    trip = response.json()
    item = next(i for i in trip["items"] if i["title"] == "Встреча")
    assert item["data"]["without_point"] and item["lat"] is item["lon"] is None
    assert item["data"]["address"] == "У входа"
    change.update(
        item_id=item["id"],
        day=2,
        title="Встреча с друзьями",
        start_time="16:00",
        expected_revision=trip["meta"]["_schedule_revision"],
    )
    preview = await client.post(url + "/visit-preview", json=change)
    assert preview.status_code == 200
    assert any(e["visit_id"] == -1 and e["start"] == 960 for e in preview.json()["events"])
    response = await client.post(url + "/workspace-item", json=change)
    assert response.status_code == 200, response.text
    edited = response.json()
    assert item_ids(edited) == item_ids(trip)
    assert any(i["id"] == item["id"] and i["day"] == 2 and i["title"] == change["title"] for i in edited["items"])
    assert (await client.post(url + "/workspace-item", json=change)).status_code == 409


@pytest.mark.asyncio
async def test_failed_insertion_does_not_change_saved_day(api_client):
    client, url, *_ = api_client
    endpoint = url + "/workspace-item"
    change = dict(
        operation="save",
        day=3,
        lat=55.79,
        lon=49.12,
        title="Выставка",
        duration_min=60,
        lock_time=True,
        start_time="12:00",
        protect_schedule=True,
    )
    saved = (await client.post(endpoint, json=change)).json()
    change.update(
        title="Парк",
        start_time="11:00",
        before_item_id=next(i["id"] for i in saved["items"] if i["title"] == "Выставка"),
    )
    assert (await client.post(endpoint, json={**change, "check_in_side": "before"})).status_code == 409
    change.update(without_point=True, lat=None, lon=None, lock_time=False, start_time=None, slot_start="11:00")
    preview = (await client.post(url + "/visit-preview", json=change)).json()
    assert -1 in preview["unscheduled"] and preview["shorter_minutes"] == 40
    assert (await client.post(endpoint, json=change)).status_code == 409
    current = (await client.get(url)).json()
    assert item_ids(current) == item_ids(saved)
    assert current["meta"]["_schedule_revision"] == saved["meta"]["_schedule_revision"]


@pytest.mark.asyncio
async def test_concept_trip_roundtrip(api_client, monkeypatch):
    from app.hybrid import account, personal
    from app.hybrid.connections import booking_windows
    from app.hybrid.stream import Journal

    client, _, user, _ = api_client
    engine = create_async_engine(os.environ["REMANSO_SCHEDULER_TEST_DATABASE"])
    monkeypatch.setattr(account, "SessionLocal", async_sessionmaker(engine, expire_on_commit=False))
    brief = dict(
        destination="Казань",
        days=2,
        travelers=2,
        children=0,
        start_date="2027-01-02",
        calendar=["2027-01-02", "2027-01-03"],
        timezone="Europe/Moscow",
    )
    trip = Trip(
        user_id=user.id,
        title="Казань",
        destination="Казань",
        items=[],
        start_date=date(2027, 1, 2),
        end_date=date(2027, 1, 3),
        meta=dict(brief=brief, hotel_choice=dict(name="Отель", lat=55.79, lon=49.12)),
    )
    pts = {
        str(i): dict(
            id=str(i),
            uid=str(i),
            title=f"Парк {i}",
            role="walk",
            coordinates=[55.79, 49.12 + i * 0.001],
            source="remanso",
        )
        for i in range(6)
    }
    form = personal.parse("world", {"picks": ["1"]}, [55.79, 49.12], days=2, catalog=pts.values())
    form.update(brief=brief, notices=[])
    booking_windows(trip, form)
    db = dict(points=pts, ix={i: int(i) for i in pts}, matrix=[[100] * 6 for _ in pts])
    opts, rows = personal.proposals(db, brief, form, picks={"1": dict(day=1, priority=12)})
    days = personal.assemble(db, brief, opts, rows[0][1], {}, {})
    job = Journal("world", form)
    job.job_id = "a" * 24
    try:
        trip_id = await account.save(
            trip, job, dict(days=days, decisions=[], warnings=[], titles={"2": "Парки"}, concept="Зелёная Казань")
        )
        response = await client.get(f"/trips/{trip_id}")
        assert response.status_code == 200
        stored = response.json()
        assert stored["meta"]["day_titles"] == {"2": "Парки"}
        assert stored["meta"]["hybrid"]["concept"] == "Зелёная Казань"
        assert item_ids(stored) == event_ids(stored)
        assert next(p for p in stored["items"] if p["title"] == "Парк 1")["day"] == 2
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_route_edit_flow(api_client):
    client, url, *_ = api_client
    initial = (await client.get(url)).json()
    visit = next(i for i in initial["items"] if i["day"] == 2)
    saved = await client.post(
        url + "/workspace-item",
        json=dict(
            operation="save",
            item_id=visit["id"],
            day=2,
            title="Г",
            duration_min=70,
            start_time="11:00",
            lock_time=True,
            expected_revision="legacy",
        ),
    )
    assert saved.status_code == 200, saved.text
    manual = saved.json()
    body = dict(
        trip_id=manual["id"],
        selected_day=2,
        message="Продли «Г» на 15 минут",
        expected_revision=manual["meta"]["_schedule_revision"],
    )
    changed = await client.post("/chat", json=body)
    assert changed.status_code == 200, changed.text
    assert changed.json()["plan_ready"], changed.json()["reply"]
    reloaded = (await client.get(url)).json()
    row = next(i for i in reloaded["items"] if i["id"] == visit["id"])
    assert row["data"]["duration_min"] == 85
    assert row["data"]["locked_time"] == "11:00"
    assert manual["meta"]["schedule"]["days"][0] == reloaded["meta"]["schedule"]["days"][0]
    assert (await client.post("/chat", json=body)).status_code == 409
    assert (await client.post(url + "/undo", json={"expected_revision": body["expected_revision"]})).status_code == 409
    refused = await client.post(
        "/chat",
        json=dict(body, message="Поставь «Г» на 23:50", expected_revision=reloaded["meta"]["_schedule_revision"]),
    )
    assert refused.status_code == 200, refused.text
    assert not refused.json()["plan_ready"]
    assert (await client.get(url)).json()["items"] == reloaded["items"]
    restored = (
        await client.post(url + "/undo", json={"expected_revision": reloaded["meta"]["_schedule_revision"]})
    ).json()
    assert next(i for i in restored["items"] if i["day"] == 2)["data"]["duration_min"] == 70


@pytest.mark.asyncio
async def test_route_edit_flow_selected_day(api_client, monkeypatch):
    import json

    from app import route_edit

    client, url, *_ = api_client
    trip = (await client.get(url)).json()
    item = next(i for i in trip["items"] if i["day"] == 2)
    seen = []

    async def intent(messages, **kwargs):
        seen.append(json.loads(messages[1]["content"])["selected_day"])
        return dict(supported=True, operations=[dict(action="move", item_id=item["id"], day=3)])

    monkeypatch.setattr(route_edit, "complete_json", intent)
    response = await client.post(
        "/chat", json=dict(trip_id=trip["id"], selected_day=2, message="Перенеси это место на третий день")
    )
    assert response.status_code == 200, response.text
    assert seen == [2]
    assert response.json()["plan_ready"], response.json()["reply"]
    saved = (await client.get(url)).json()
    assert next(i for i in saved["items"] if i["id"] == item["id"])["day"] == 3


@pytest.mark.asyncio
async def test_hybrid_change_meal(api_client):
    client, url, *_ = api_client
    trip = (await client.get(url)).json()
    item = next(i for i in trip["items"] if i["day"] == 2)
    response = await client.patch(
        url + "/items/" + str(item["id"]),
        json=dict(data=dict(hybrid_role="meal", meal="lunch", duration_min=60, category="restaurant")),
    )
    assert response.status_code == 200, response.text
    body = dict(trip_id=trip["id"], selected_day=2)
    response = await client.post("/chat", json=dict(body, message="Сократи обед на 15 минут"))
    assert response.status_code == 200, response.text
    saved = (await client.get(url)).json()
    assert next(i for i in saved["items"] if i["day"] == 2)["data"]["duration_min"] == 45, response.json()["reply"]
    restored = (await client.post(url + "/undo")).json()
    assert next(i for i in restored["items"] if i["day"] == 2)["data"]["duration_min"] == 60
    response = await client.post("/chat", json=dict(body, message="Удали обед"))
    assert response.status_code == 200, response.text
    saved = (await client.get(url)).json()
    assert not any(i["day"] == 2 for i in saved["items"])
    assert saved["meta"]["schedule_breaks"]["2026-12-19:2:lunch:1"]["deleted"]
    assert not any(e["kind"] == "lunch" for e in saved["meta"]["schedule"]["days"][1]["events"])


@pytest.mark.asyncio
async def test_empty_day_and_failed_agent_intent(api_client, monkeypatch):
    from unittest.mock import AsyncMock

    from app import route_edit

    client, url, *_ = api_client
    initial = (await client.get(url)).json()
    body = dict(trip_id=initial["id"], selected_day=3, message="Добавь сюда Музей печати")
    intent = AsyncMock(
        side_effect=[TimeoutError(), dict(supported=True, operations=[dict(action="add", name="Музей печати")])]
    )
    monkeypatch.setattr(route_edit, "complete_json", intent)
    museum = dict(id="catalog1", title="Музей печати", category="Музей", lat=55.8, lon=49.12)
    monkeypatch.setattr(route_edit, "_candidates", AsyncMock(return_value=[museum]))
    unchanged = await client.post("/chat", json=body)
    assert unchanged.status_code == 200, unchanged.text
    assert "остался прежним" in unchanged.json()["reply"]
    assert (await client.get(url)).json()["items"] == initial["items"]
    added = await client.post("/chat", json=body)
    assert added.status_code == 200, added.text
    assert added.json()["plan_ready"], added.json()["reply"]
    saved = (await client.get(url)).json()
    assert [(item["title"], item["lat"], item["lon"]) for item in saved["items"] if item["day"] == 3] == [
        ("Музей печати", 55.8, 49.12)
    ]


@pytest.mark.asyncio
async def test_edit_followup_undo_and_no_false_confirmation(api_client, monkeypatch):
    from types import SimpleNamespace

    from app.routers import chat

    client, url, *_ = api_client
    original = (await client.get(url)).json()
    base = dict(trip_id=original["id"], selected_day=2)
    response = await client.post("/chat", json=dict(base, message="Сократи «Г» на 15 минут"))
    assert response.json()["plan_ready"]
    revision = response.json()["trip"]["meta"]["_schedule_revision"]

    async def inaccurate(*args, **kwargs):
        return SimpleNamespace(output=SimpleNamespace(reply="Вернул прежнюю длительность."), sources=[]), []

    monkeypatch.setattr(chat, "answer_question", inaccurate)
    read = await client.post("/chat", json=dict(base, message="Как изменить длительность?"))
    assert "Вернул" not in read.json()["reply"]
    assert not read.json()["plan_ready"]
    back = dict(base, message="А теперь верни прежнюю длительность этого посещения.")
    assert (await client.post("/chat", json=dict(back, expected_revision="legacy"))).status_code == 409
    reverted = await client.post("/chat", json=dict(back, expected_revision=revision))
    assert reverted.status_code == 200, reverted.text
    assert reverted.json()["plan_ready"] and "50 мин" in reverted.json()["reply"]
    restored = (await client.get(url)).json()
    assert restored["items"] == original["items"]
    assert not (await client.post("/chat", json=back)).json()["plan_ready"]


@pytest.mark.asyncio
async def test_edit_history_and_pronoun(api_client, monkeypatch):
    import json

    from app import route_edit

    client, url, *_ = api_client
    initial = (await client.get(url)).json()
    visit = next(v for v in initial["items"] if v["day"] == 2)
    base = dict(trip_id=initial["id"], selected_day=2)
    first = await client.post("/chat", json=dict(base, message="Продли «Г» на 15 минут"))
    assert first.json()["plan_ready"]
    history = []

    async def intent(messages, **kwargs):
        history.append(json.loads(messages[1]["content"])["recent"])
        return dict(supported=True, operations=[dict(action="move", item_id=visit["id"], day=3)])

    monkeypatch.setattr(route_edit, "complete_json", intent)
    moved = await client.post("/chat", json=dict(base, message="А теперь перенеси его на третий день"))
    assert moved.status_code == 200, moved.text
    assert history[0]["last"][0]["old_minutes"] == 50
    assert history[0]["last"][0]["id"] == visit["id"]
    assert history[0]["summaries"]
    assert moved.json()["plan_ready"]
    refused = await client.post("/chat", json=dict(base, message="Верни прежнюю длительность"))
    assert not refused.json()["plan_ready"]
    saved = (await client.get(url)).json()
    assert next(x for x in saved["items"] if x["id"] == visit["id"])["day"] == 3
    undone = await client.post("/chat", json=dict(base, message="Отмени последнюю правку"))
    assert undone.json()["plan_ready"]
    assert next(x for x in undone.json()["trip"]["items"] if x["id"] == visit["id"])["day"] == 2


@pytest.mark.asyncio
async def test_edit_verification_rolls_back(api_client, monkeypatch):
    from app import edit_context

    client, url, *_ = api_client
    initial = (await client.get(url)).json()
    monkeypatch.setattr(edit_context, "verify", lambda *_: False)
    failed = await client.post("/chat", json=dict(trip_id=initial["id"], message="Продли «Г» на 15 минут"))
    assert failed.status_code == 200
    assert not failed.json()["plan_ready"]
    assert (await client.get(url)).json()["items"] == initial["items"]


@pytest.mark.asyncio
async def test_time_option_requires_confirmation_and_can_be_undone(api_client):
    client, url, *_ = api_client
    original = (await client.get(url)).json()
    base = dict(trip_id=original["id"], selected_day=2)

    async def send(text):
        res = await client.post("/chat", json=dict(base, message=text))
        assert res.status_code == 200, res.text
        return res.json()

    # Give the target a known start, then request a time beyond the end of the day.
    assert (await send("Поставь Г на 12:00"))["plan_ready"]
    before = (await client.get(url)).json()
    offer = await send("Перенеси Г на 22:00")
    assert not offer["plan_ready"] and "Применить вариант" in offer["quick_replies"], offer["reply"]
    saved = (await client.get(url)).json()
    assert "_edit_option" not in saved["meta"]
    assert saved["items"] == before["items"]
    assert saved["meta"]["_schedule_revision"] == before["meta"]["_schedule_revision"]
    accepted = await send("Применить вариант")
    assert accepted["plan_ready"], accepted["reply"]
    target = next(i for i in accepted["trip"]["items"] if i["title"] == "Г")
    assert target["start_time"][:5] in offer["reply"]
    assert not (await send("Применить вариант"))["plan_ready"]
    assert (await send("Отмени последнюю правку"))["plan_ready"]
    assert (await client.get(url)).json()["items"] == before["items"]
    assert (await send("Перенеси Г на 22:00"))["quick_replies"]
    await send("Сократи Г на 10 минут")
    assert not (await send("Применить вариант"))["plan_ready"]


@pytest.mark.asyncio
async def test_multiple_previews_selection_and_stale_button(api_client):
    client, url, *_ = api_client
    before = (await client.get(url)).json()
    base = dict(trip_id=before["id"], selected_day=2)
    res = await client.post("/chat", json=dict(base, message="Сократи Г на 15 минут", preview_only=True))
    assert res.status_code == 200, res.text
    preview = res.json()["edit_options"][0]
    assert not res.json()["plan_ready"] and preview["changes"][0]["after"]["minutes"] == 35
    assert (await client.get(url)).json()["items"] == before["items"]
    stale = await client.post("/chat", json=dict(base, message="Применить вариант 1", option_token="stale"))
    assert not stale.json()["plan_ready"] and (await client.get(url)).json()["items"] == before["items"]
    await client.post("/chat", json=dict(base, message="Поставь Г на 12:00"))
    options = (await client.post("/chat", json=dict(base, message="Поставь Г на 22:00"))).json()["edit_options"]
    assert 2 <= len(options) <= 3
    assert len({o["changes"][0]["after"]["time"] for o in options}) == len(options)
    res = await client.post("/chat", json=dict(base, message="Применить вариант 2", option_token=options[1]["token"]))
    assert res.json()["plan_ready"]
    target = next(i for i in res.json()["trip"]["items"] if i["title"] == "Г")
    assert target["start_time"][:5] == options[1]["changes"][0]["after"]["time"]


@pytest.mark.asyncio
async def test_repair_stale_revision_and_clean_trip(api_client):
    client, url, *_ = api_client
    before = (await client.get(url)).json()
    assert (await client.post(url + "/repair", json={"expected_revision": "old"})).status_code == 409
    result = await client.post(url + "/repair", json={"expected_revision": "legacy"})
    assert result.status_code == 200, result.text
    assert result.json()["items"] == before["items"]


@pytest.mark.asyncio
async def test_semantic_edit_scopes_validates_previews_and_cancels(api_client, monkeypatch):
    from unittest.mock import AsyncMock

    from app import semantic_edit

    client, url, *_ = api_client
    initial = (await client.get(url)).json()
    visit = next(r for r in initial["items"] if r["day"] == 2)
    other = next(r for r in initial["items"] if r["day"] == 1)
    plans = [
        [["shorten", visit["id"], 30]],
        [["remove", other["id"], 0]],
        [["unlock_day", visit["id"], 0]],
        [["shorten", visit["id"], 30]],
    ]
    model = AsyncMock(return_value={"plans": plans})
    monkeypatch.setattr(semantic_edit, "complete_json", model)
    base = dict(trip_id=initial["id"], selected_day=2)
    response = await client.post("/chat", json=dict(base, message="Мы устали, сделай день полегче"))
    assert response.status_code == 200, response.text
    assert response.json()["edit_options"], response.json()["reply"]
    (option,) = response.json()["edit_options"]
    assert not response.json()["plan_ready"] and option["changes"][0]["after"]["minutes"] == 30
    assert (await client.get(url)).json()["items"] == initial["items"]
    history = (await client.get("/chat/history", params=dict(trip_id=initial["id"]))).json()
    assert history[-1]["edit_options"] == [option]
    result = await client.post("/chat", json=dict(base, message="Оставить как есть", option_token=option["token"]))
    assert not result.json()["plan_ready"]
    assert not (await client.post("/chat", json=dict(base, message="Применить вариант 1"))).json()["plan_ready"]
    assert model.await_count == 1
    assert semantic_edit.intent("Стоит ли изменить маршрут из-за дождя?") is None


@pytest.mark.asyncio
async def test_auto_repair_existing_route_is_reversible(api_client):
    from app import workspace_versions as versions
    from app.scheduling import service
    from app.scheduling.optimizer import build_schedule

    client, url, *_ = api_client
    initial = (await client.get(url)).json()
    engine = create_async_engine(os.environ["REMANSO_SCHEDULER_TEST_DATABASE"])
    try:
        async with async_sessionmaker(engine, expire_on_commit=False).begin() as db:
            trip = await versions.reload_trip(db, initial["id"])
            first, second, *_ = sorted(trip.items, key=lambda r: (r.day, r.position))
            first.data = dict(first.data, duration_min=120)
            second.data = dict(second.data, locked_time="10:00")
            source, notes = service.input_for(trip)
            service.apply_result(trip, source, build_schedule(source), notes)
    finally:
        await engine.dispose()
    before = (await client.get(url)).json()
    assert before["meta"]["schedule"]["days"][0]["unscheduled"]
    fixed = await client.post(url + "/repair", json=dict(expected_revision="legacy"))
    assert fixed.status_code == 200, fixed.text
    after = fixed.json()
    assert not after["meta"]["schedule"]["days"][0]["unscheduled"]
    assert item_ids(before) == item_ids(after)
    assert next(r for r in after["items"] if r["id"] == second.id)["start_time"][:5] == "10:00"
    reverted = await client.post(url + "/undo", json=dict(expected_revision=after["meta"]["_schedule_revision"]))
    assert reverted.json()["items"] == before["items"]


@pytest.mark.asyncio
async def test_request_retry_is_scoped_and_atomic(api_client):
    from uuid import uuid4

    client, url, user, other = api_client
    request = dict(request_id=str(uuid4()), brief=dict(destination="Казань", days=2), empty=True)
    a, b = await asyncio.gather(*(client.post("/chat/prepare", json=request) for _ in range(2)))
    assert a.status_code == b.status_code == 201, (a.text, b.text)
    assert a.json()["id"] == b.json()["id"]
    assert "_chat_receipts" not in a.json()["meta"]
    changed = await client.post("/chat/prepare", json={**request, "brief": dict(destination="Пермь", days=3)})
    assert changed.status_code == 409
    command = dict(trip_id=int(url.split("/")[-1]), message="Продли «А» на 15 минут", request_id=str(uuid4()))
    a, b = await asyncio.gather(*(client.post("/chat", json=command) for _ in range(2)))
    assert a.status_code == b.status_code == 200, (a.text, b.text)
    saved = (await client.get(url)).json()
    assert next(i["data"]["duration_min"] for i in saved["items"] if i["title"] == "А") == 65
    user.id = other
    other_trip = await client.post("/chat/prepare", json=request)
    assert other_trip.json()["id"] != a.json()["trip"]["id"]


@pytest.mark.asyncio
async def test_dialogue_repair_extend_preserves_every_place(api_client, monkeypatch):
    from app import turn

    client, url, *_ = api_client
    old = (await client.get(url)).json()

    async def extend(*args):
        return turn.Turn(actions=["extend"])

    monkeypatch.setattr(turn, "interpret", extend)
    r = await client.post("/chat", json=dict(trip_id=old["id"], message="Добавь четвёртый день"))
    assert r.status_code == 200, r.text
    saved = (await client.get(url)).json()
    assert len(saved["meta"]["schedule"]["days"]) == 4
    assert saved["end_date"] == "2026-12-21"
    assert item_ids(old) == event_ids(saved) == item_ids(saved)
    assert r.json()["trip"] == saved


@pytest.mark.asyncio
async def test_compound_dialogue_and_overnight_hotel(api_client, monkeypatch):
    from app import dialogue_booking as booking
    from app import turn

    client, url, *_ = api_client
    reqs = []

    async def extract(*args):
        return turn.Turn(actions=["outbound", "return", "hotel", "repair"], day=1, mode="rail", hotel="Дом", night=5000)

    async def tool(brief, kind, settings, name, seen):
        reqs.append((kind, settings["hotel"]["budget"], name))
        return None, "Нет предложений."

    monkeypatch.setattr(turn, "interpret", extract)
    monkeypatch.setattr(booking, "search", tool)
    response = await client.post(
        "/chat",
        json=dict(
            trip_id=int(url.split("/")[-1]),
            message="Подбери билеты туда-обратно и отель Дом до 5000 за ночь, перестрой первый день",
        ),
    )
    assert response.status_code == 200, response.text
    assert sorted(reqs) == [(k, 5000, "Дом") for k in ("hotel", "outbound", "return")]
    assert response.json()["reply"].count("Нет предложений.") == 3
    assert response.json()["trip"]["meta"]["booking_filters"]["hotel"]["budget"] == 5000


@pytest.mark.asyncio
async def test_verified_candidates_more_choice_and_question(api_client, monkeypatch):
    from app import turn, visit_search

    client, url, *_ = api_client
    calls = []

    async def extract(msg, *args):
        return turn.Turn(
            actions=["more" if msg == "Ещё" else "choose" if msg == "Добавь второй" else "places"],
            kind="кофейня",
            number=2,
        )

    async def find(session, trip, intent, day, seen, message):
        calls.append(list(seen))
        return [
            dict(id=f"x{i}", title=f"Кофейня {i}", category="cafe", lat=55.79, lon=49.12)
            for i in (range(1, 3) if not seen else range(3, 5))
        ], ""

    monkeypatch.setattr(turn, "interpret", extract)
    monkeypatch.setattr(visit_search, "find", find)

    async def send(msg):
        r = await client.post("/chat", json=dict(message=msg, selected_day=2, trip_id=int(url.split("/")[-1])))
        assert r.status_code == 200, r.text
        return r.json()

    await send("Найди две кофейни")
    await send("Ещё")
    assert calls == [[], ["кофейня 1", "кофейня 2"]]
    result = await send("Добавь второй")
    saved = (await client.get(url)).json()
    assert result["trip"] == saved
    assert len([r for r in saved["items"] if r["title"] == "Кофейня 4" and r["start_time"]]) == 1, result["reply"]
    assert (await send("Сколько времени займёт дорога?"))["trip"]["items"] == saved["items"]


@pytest.mark.asyncio
async def test_repeat_visit_requires_another_slot_or_day(api_client):
    client, url, *_ = api_client
    original = (await client.get(url)).json()
    row = next(i for i in original["items"] if i["day"] == 1)
    operation = dict(operation="save", day=1, title=row["title"], lat=row["lat"], lon=row["lon"])
    rejected = await client.post(url + "/workspace-item", json=operation)
    assert rejected.status_code == 409
    assert item_ids((await client.get(url)).json()) == item_ids(original)
    edited = await client.post(url + "/workspace-item", json={**operation, "item_id": row["id"], "duration_min": 40})
    assert edited.status_code == 200 and item_ids(edited.json()) == item_ids(original)
    later = await client.post(url + "/workspace-item", json={**operation, "start_time": "18:00", "lock_time": True})
    assert later.status_code == 200, later.text
    assert len(item_ids(later.json()) - item_ids(original)) == 1
    branch = await client.post(url + "/workspace-item", json={**operation, "lat": 55.801})
    assert branch.status_code == 200, branch.text
    assert len(item_ids(branch.json()) - item_ids(original)) == 2
