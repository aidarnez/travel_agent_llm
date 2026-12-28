"""Offline desktop/mobile Chromium smoke test. Run with python tests/scheduler_browser.py."""

import json
import os
from pathlib import Path

from playwright.sync_api import expect, sync_playwright

WEB = Path(__file__).resolve().parents[1] / "web"
DAY = "2026-12-18"
ITEMS = [
    dict(
        id=i, title=name, day=1, position=i, kind="place", start_time=clock, lat=lat, lon=lon, data={"duration_min": 45}
    )
    for i, name, clock, lat, lon in [
        (21, "Кремль", "10:00", 55.8, 49.1),
        (22, "Музей", "11:00", 55.79, 49.12),
        (23, "Парк", None, 55.82, 49.13),
    ]
]


def event(kind, key, start, end, title, visit=None):
    return dict(
        id=key, kind=kind, start=start, end=end, title=title, duration=end - start, visit_id=visit, coordinates=None
    )


def fixture():
    events = [
        event("place", "visit:21", 600, 645, "Кремль", 21),
        event("transfer", "road", 650, 660, "Пешком"),
        event("place", "visit:22", 660, 705, "Музей", 22),
        event("lunch", DAY + ":1:lunch:1", 780, 840, "Обед"),
        event("check_in", "1:check_in", 850, 870, "Заселение · Отель"),
    ]
    schedule = dict(version=1, days=[dict(day=1, events=events, unscheduled=[23])], warnings=[])
    return dict(
        id=13,
        title="Казань",
        destination="Казань",
        status="planned",
        start_date=DAY,
        end_date=DAY,
        items=ITEMS,
        meta=dict(stage="planned", _schedule_revision="a", _workspace_undo=True, schedule=schedule),
    )


def preview_fixture(scope, preliminary=False):
    def leg(reverse=False):
        date = "2027-01-24" if reverse else "2027-01-22"
        return {
            "mode": "rail",
            "carrier": "Тестовый поезд",
            "number": "101Б" if reverse else "102Б",
            "from": "Казань" if reverse else "Москва",
            "to": "Москва" if reverse else "Казань",
            "duration_min": 475,
            "transfers": 0,
            "price_total": 2800,
            "departure_at": date + ("T12:00" if reverse else "T00:05"),
            "arrival_at": date + ("T19:55" if reverse else "T08:00"),
        }

    hotel = scope == "hotel"
    rows = [
        dict(
            id=str(i),
            **(
                dict(
                    name=f"Тестовая гостиница {i}",
                    lat=55.78 + i * 0.01,
                    lon=49.1 + i * 0.01,
                    rating=9.5 - i / 10,
                    stars=4,
                    nights=2,
                    review_count=82,
                    price_total=9600 + i * 100,
                    room_name="Двухместный номер",
                    breakfast=True,
                )
                if hotel
                else dict(mode="rail", legs=[leg(), leg(True)], price_total=5600 + i * 100, separate_tickets=True)
            ),
        )
        for i in range(1, 5)
    ]
    if hotel:
        rows[1].update(name="Тестовая гостиница рядом с историческим центром города", room_name="")
        rows[2].update(room_name="Двухуровневые апартаменты с видом на набережную", hotel_id="river")
        rows.append(dict(rows[2], id="river-alt", room_name="Стандарт", price_total=11500))
    dates = dict(start_date="2027-01-22", end_date="2027-01-24")
    sections = {}
    for index, kind in enumerate(["hotel"] if hotel else ["outbound", "return"]):
        items = rows if hotel else [dict(row["legs"][index], id=row["id"]) for row in rows]
        if kind == "outbound":
            items.append(
                dict(
                    items[0],
                    id="night-out",
                    overnight="previous_evening",
                    departure_at="2027-01-21T23:10",
                    arrival_at="2027-01-22T07:05",
                )
            )
        elif kind == "return":
            items.append(
                dict(
                    items[0],
                    id="night-back",
                    overnight="next_night",
                    departure_at="2027-01-25T01:10",
                    arrival_at="2027-01-25T09:05",
                )
            )
        sections[kind] = dict(
            status="ready",
            key=kind,
            preliminary=preliminary,
            search_dates=dates,
            result=dict(items=items, nearest=[], adults=1, check_in=dates["start_date"], check_out=dates["end_date"]),
        )
    return {"sections": sections}


def check_guest(browser, width, height):
    context = browser.new_context(viewport={"width": width, "height": height})
    page = context.new_page()
    errors, writes, choices, attempts = [], [], [], []
    trip = fixture()
    page.on("pageerror", lambda exc: errors.append(str(exc)))

    def serve(route):
        request = route.request
        if not request.url.startswith("http://localhost:8000/"):
            return route.abort()
        path = request.url.split("8000/", 1)[1].split("?", 1)[0]
        if request.method != "GET":
            writes.append(path)
        if path == "catalog/places":
            assert request.headers.get("authorization") in (None, "draft " + "d" * 43)
            return route.fulfill(json=ITEMS)
        if path == "guest":
            return route.fulfill(json={"key": "d" * 43, "expires": "2099-01-01T00:00:00Z"})
        if path.startswith("chat/hybrid/plan/"):
            assert request.headers.get("authorization") == "draft " + "d" * 43
            attempts.append(request.post_data_json["choices"])
            if len(attempts) == 1:
                return route.fulfill(
                    status=409,
                    json={
                        "detail": {
                            "code": "hotel_dates_changed",
                            "check_in": "2027-01-23",
                            "check_out": "2027-01-24",
                            "message": "Обновите страницу.",
                        }
                    },
                )
            if len(attempts) == 2:
                return route.fulfill(
                    status=409,
                    json={
                        "detail": {
                            "code": "hotel_offer_unavailable",
                            "message": "Проверяем доступность отеля.",
                        }
                    },
                )
            choices.extend(attempts[-1])
            return route.fulfill(json={})
        if path.startswith("chat/hybrid/events/"):
            return route.fulfill(
                content_type="text/event-stream", body='data: {"seq":1,"stage":"done","trip_id":13}\n\n'
            )
        if path == "trips/13":
            return route.fulfill(json=trip)
        if path in ("me", "trips/summaries", "chat", "chat/offers", "chat/prepare"):
            assert request.headers.get("authorization") == "draft " + "d" * 43
            if path == "chat/offers":
                payload = request.post_data_json
                data = preview_fixture(payload["scope"])
                if payload["scope"] == "hotel":
                    assert [t["kind"] for t in payload["transport"]] == ["outbound", "return"]
                    if attempts:
                        hotel = data["sections"]["hotel"]
                        hotel["key"] = "new-stay"
                        hotel["search_dates"]["start_date"] = hotel["result"]["check_in"] = "2027-01-23"
                        for item in hotel["result"]["items"]:
                            item.update(price_total=5400, nights=1)
                return route.fulfill(json=data)
            if path == "chat/prepare":
                choices.extend(request.post_data_json["choices"])
                return route.fulfill(json=trip)
            if path == "chat":
                return route.fulfill(json=dict(trip=trip, reply="Маршрут готов", plan_ready=True))
            return route.fulfill(json={"preferences": {}, "first_name": "Гость"} if path == "me" else [])
        if path in ("favorites", "catalog/featured"):
            return route.fulfill(json=[])
        file = WEB / (path or "index.html")
        if file.is_file() and WEB in file.resolve().parents:
            return route.fulfill(path=str(file))
        return route.fulfill(status=404)

    page.route("**/*", serve)
    page.goto("http://localhost:8000/")
    expect(page.locator(".gp-map .leaflet-tile canvas").first).to_be_visible()
    expect(page.locator(".gp-map .rm-map-pin").first).to_be_visible()
    # A programmatic scroll or locator click bypasses scroll chaining on body.
    page.mouse.move(width // 2, height // 3)
    page.mouse.wheel(0, 10000)
    expect(page.locator(".rm-legal-footer")).to_be_in_viewport(ratio=0.95)
    page.mouse.wheel(0, -10000)
    page.wait_for_function("window.scrollY === 0")
    page.locator("[data-drop]").first.click()
    page.locator("[data-gview=ideas]").first.click()
    page.locator("[data-add]").first.click()
    page.locator("[data-down]").first.click()
    titles = page.locator(".gp-place h3").all_inner_texts()
    page.reload()
    expect(page.locator(".gp-place h3")).to_have_text(titles)
    assert not writes
    expect(page.locator(".rm-legal-footer a")).to_have_count(6)
    page.locator("#gp_origin").click()
    page.locator("#gp_origin_search").fill("Санкт-Петербург")
    page.locator("#gp_origin_search").press("Enter")
    expect(page.locator("#gp_origin")).to_have_text("Санкт-Петербург")
    page.locator("#gp_dest").click()
    page.locator("#gp_dest_list [role=option]").filter(has_text="Казань").first.click()
    expect(page.locator("#gp_dest")).to_have_text("Казань")
    expect(page.locator(".gp-plan h2")).to_have_text("Казань")
    page.locator(".gp-form [type=submit]").click()
    expect(page.locator("#tf_origin")).to_contain_text("Санкт-Петербург")
    expect(page.locator("#tf_dest")).to_contain_text("Казань")
    expect(page.locator("#main .rm-legal-footer a")).to_have_count(6)
    page.locator("[data-part=book]").first.click()
    for direction in ("outbound", "return"):
        page.locator(f'[data-kind="{direction}"][data-offer-pick]:visible').first.click()
    page.locator("[data-part=hotels]").first.click()
    page.locator("[data-kind=hotel][data-offer-pick]:visible").first.click()
    page.locator("[data-part=overview]").first.click()
    page.reload()
    expect(page.locator(".draft-review")).to_contain_text("Тестовый поезд")
    expect(page.locator(".draft-review")).to_contain_text("Тестовая гостиница")
    page.locator(".tf-create:visible").first.click()
    expect(page.locator("[data-preview-results]")).to_contain_text("Проживание · 23 янв.")
    expect(page.locator("[data-kind=hotel][aria-pressed=true]")).to_have_count(0)
    page.locator("[data-kind=hotel][data-offer-pick]:visible").first.click()
    page.locator("[data-part=overview]").first.click()
    expect(page.locator(".draft-review")).to_contain_text("23 янв.")
    page.locator(".tf-create:visible").first.click()
    expect(page.locator("[data-preview-results]")).to_contain_text("Отель и стоимость подтверждены")
    expect(page.locator("[data-kind=hotel][aria-pressed=true]")).to_have_count(1)
    page.locator("[data-part=overview]").first.click()
    page.locator(".tf-create:visible").first.click()
    expect(page.locator(".trip-overview")).to_be_visible()
    assert {x["kind"] for x in choices} == {"outbound", "return", "hotel"}
    assert choices[:2] == attempts[0][:2]
    assert choices[-1]["search_key"] == "new-stay"
    expect(page.locator("#lgModal")).to_have_count(0)
    page.locator("[data-guest-command]:visible").first.click()
    expect(page.locator("#lgModal")).to_be_visible()
    expect(page.locator("[data-local-login]")).to_have_count(0)
    page.keyboard.press("Escape")
    expect(page.locator("#lgModal")).to_be_hidden()
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    assert not errors and not any(path.startswith("auth/") or path == "guest/save" for path in writes), (errors, writes)
    context.close()


def run(browser, width, height):
    context = browser.new_context(viewport={"width": width, "height": height})
    page = context.new_page()
    page.set_default_timeout(7000)
    browser_errors = []
    page.on("pageerror", lambda exc: browser_errors.append(str(exc)))
    page.add_init_script("localStorage.setItem('remanso_session','local-test')")
    edits = []
    editor_requests = []
    data = fixture()

    def route(request_route):
        request = request_route.request
        url = request.url
        if not url.startswith("http://localhost:8000/"):
            return request_route.abort()
        path = url.split("8000", 1)[1].split("?", 1)[0]
        file = WEB / path.removeprefix("/")
        if path == "/":
            return request_route.fulfill(path=str(WEB / "index.html"))
        asset = path.startswith(("/remanso-", "/vendor/source-sans-3/", "/vendor/leaflet/", "/maps/"))
        if (
            (asset or path in ("/wayfinding.css", "/journey.css", "/favicon.svg"))
            and file.is_file()
            and WEB in file.resolve().parents
        ):
            return request_route.fulfill(path=str(file))
        if path == "/me":
            body = {"id": 1, "first_name": "Тест", "preferences": {"home_city": "Москва"}}
        elif path == "/catalog/featured":
            body = [dict(name="Казань", places=1, description="Татарстан")]
        elif path == "/catalog/places":
            body = ITEMS[:1]
        elif path == "/chat/offers":
            payload = request.post_data_json
            assert payload["split"]
            body = preview_fixture(payload["scope"], not payload["brief"]["start_date"])
        elif path == "/trips/13/repair":
            assert request.post_data_json == {"expected_revision": "a"}
            body = data
        elif path == "/chat":
            if request.post_data_json.get("preview_only"):
                options = [
                    dict(
                        token="sample",
                        number=n,
                        notes=[],
                        changes=[
                            dict(
                                title="Кремль",
                                direct=True,
                                before=dict(day=1, time="10:00", minutes=45),
                                after=dict(day=1, time="10:00", minutes=45 + n * 15),
                            )
                        ],
                    )
                    for n in (1, 2)
                ]
                body = dict(trip=data, reply="Проверьте изменения", edit_options=options)
            else:
                body = dict(trip=data, reply="Визит продлён", plan_ready=True)
        elif path == "/chat/prepare":
            payload = request.post_data_json
            assert payload["empty"] and payload["brief"]["days"] == 1
            body = dict(
                id=14,
                title="Без направления",
                destination=None,
                items=[],
                status="planned",
                meta=dict(stage="planned", manual_plan=True, brief=payload["brief"]),
            )
        elif path == "/trips/summaries":
            body = [
                {
                    **{k: data.get(k) for k in ("id", "title", "destination", "status", "start_date", "end_date")},
                    "days": 1,
                    "pax": 1,
                    "stage": "planned",
                    "point_count": len(data["items"]),
                }
            ]
        elif path == "/trips/13/booking-search":
            assert request.post_data_json["split"]
            body = {
                "sections": {**preview_fixture("tickets")["sections"], **preview_fixture("hotel")["sections"]},
                "filters": {"tickets": {"itinerary": "roundtrip"}},
            }
        elif path == "/trips/13/optimize":
            edits.append(request.post_data_json)
            body = dict(trip=data, optimization=dict(improved=False))
        elif path == "/trips/13/editor-places":
            editor_requests.append(url)
            body = [
                dict(id="far", title="Дальний парк", category="Парк и сад", lat=55.87, lon=49.18),
                dict(id="far2", title="Музей печати", category="Музей", lat=55.89, lon=49.19),
                dict(id="x", title="Встреча", category="Храм", lat=55.79, lon=49.14),
            ]
        elif path == "/trips/13/visit-preview":
            body = dict(
                events=[
                    event("place", "visit:21", 600, 645, "Кремль", 21),
                    event("place", "draft", 665, 725, "Встреча", -1),
                    event("place", "visit:22", 740, 785, "Музей", 22),
                    event("check_in", "1:check_in", 850, 870, "Заселение · Отель"),
                ],
                unscheduled=[23],
            )
        elif path == "/trips/13/workspace-item":
            edits.append(request.post_data_json)
            body = data
        elif path == "/trips/13/schedule/block":
            edits.append(request.post_data_json)
            body = data
        elif path == "/trips/13/schedule/break":
            edits.append(request.post_data_json)
            data["meta"]["schedule"]["days"][0]["events"] = [
                e for e in data["meta"]["schedule"]["days"][0]["events"] if e["kind"] != "lunch"
            ]
            body = data
        elif path == "/trips/13":
            body = data
        else:
            body = []
        request_route.fulfill(json=body)

    def check_directions():
        legs = page.locator(".bo-column")
        expect(legs.locator("h3")).to_have_text(["Туда", "Обратно"])
        a, b = legs.first.bounding_box(), legs.last.bounding_box()
        assert a and b
        if width <= 820:
            assert abs(a["x"] - b["x"]) < 2 and a["y"] + a["height"] <= b["y"], (a, b)
            assert a["width"] > width * 0.65
        else:
            assert abs(a["y"] - b["y"]) < 2 and a["x"] + a["width"] <= b["x"], (a, b)
        assert legs.evaluate_all("(cols)=>cols.every(c=>c.scrollWidth<=c.clientWidth+1)")

    def check_hotel_grid(draft=False):
        grid = page.locator(".booking-hotel-grid")
        cards = grid.locator(":scope > .preview-hotel" if draft else ":scope > div > .booking-hotel")
        expect(cards).to_have_count(3)
        assert grid.evaluate("g=>g.scrollWidth <= g.clientWidth+1")
        boxes = [card.bounding_box() for card in cards.all()]
        if width < 600:
            assert all(a["y"] + a["height"] <= b["y"] for a, b in zip(boxes, boxes[1:], strict=False))
            return
        assert max(b["height"] for b in boxes) - min(b["height"] for b in boxes) < 1
        fields = [".booking-rating", ".btn"]
        fields += (
            [".offer-price"] if draft else [".hotel-stars", ".pl-fit", ".booking-hotel-price", ".booking-detail-link"]
        )
        for selector in fields:
            tops = [card.locator(selector).bounding_box()["y"] for card in cards.all()]
            assert max(tops) - min(tops) < 1, (selector, tops)

    page.route("**/*", route)
    page.goto("http://localhost:8000/")
    expect(page.locator(".trip-overview")).to_be_visible()
    expect(page.locator(".wf-money")).to_be_visible()
    expect(page.locator(".wf-days .rm-map")).to_have_count(1)
    # External requests are blocked. A marker on an empty background is insufficient.
    atlas = page.locator(".wf-days .rm-map")
    expect(atlas.locator(".leaflet-tile canvas").first).to_be_visible()
    expect(atlas.locator(".rm-map-pin").first).to_be_visible()
    atlas.locator(".rm-map-expand-control button").click()
    overlay = page.locator(".rm-map-overlay")
    expect(overlay).to_be_visible()
    overlay.locator(".leaflet-control-zoom-in").click()
    expect(overlay.locator(".leaflet-tile canvas").first).to_be_visible()
    page.keyboard.press("Escape")
    expect(overlay).to_have_count(0)
    expect(atlas.locator(".rm-map-status")).to_be_hidden()
    assert page.locator(".pl-cover").bounding_box()["height"] < 340
    assert page.evaluate("getComputedStyle(document.body).fontFamily.includes('Source Sans 3')")
    if width >= 1100:
        # A desktop shell must never be embedded in the old 410px phone frame.
        for size in (901, 1024, 1099, 1100, width):
            page.set_viewport_size({"width": size, "height": height})
            page.wait_for_function("document.querySelector('#main').clientWidth > innerWidth * .8")
            expect(page.locator(".trip-overview")).to_be_visible()
            assert page.locator("#main").evaluate("el => el.scrollWidth <= el.clientWidth + 1")
    elif width < 600:
        money = page.locator(".wf-money").bounding_box()
        assert money["y"] + money["height"] < page.locator(".ov-days").bounding_box()["y"]
        assert money["y"] < height
    page.locator("[data-focus-budget]").click()
    expect(page.locator("#ws-budget")).to_be_focused()
    page.locator("#ws-budget").fill("50000")
    page.locator("[data-ws-cancel-params]").click()
    expect(page.locator("#tripDetails")).to_be_hidden()
    page.locator('.trip-overview [data-tab="trip"]').click()
    expect(page.locator(".make-board")).to_have_count(1)
    page.locator('[data-part="book"]:visible').click()
    expect(page.locator(".bo-column .booking-ticket:visible")).to_have_count(2)
    check_directions()
    page.locator(".make-finish").click()
    assert page.url.endswith("#/trips/13/overview")
    page.locator(".ov-day").first.click()
    assert page.url.endswith("#/trips/13/route")
    for tab, path in (("hotels", "hotels"), ("book", "tickets"), ("ideas", "ideas")):
        page.locator(f'#tabs [data-tab="{tab}"]:visible').click()
        assert page.url.endswith(f"#/trips/13/{path}"), page.url
        expect(page.locator(f"#pl-{tab}")).to_have_count(1)
        expect(page.locator("#pl-route")).to_have_count(0)
        if tab != "ideas":
            expect(page.locator(".booking-sections > section")).to_have_count(1)
            if tab == "hotels":
                expect(page.locator(".booking-hotel-featured .booking-hotel")).to_be_visible()
                expect(page.locator(".booking-hotel-map")).to_be_visible()
                check_hotel_grid()
                rates = page.locator(".booking-hotel-grid details summary")
                rates.click()
                expect(page.locator(".booking-hotel-grid details .booking-hotel")).to_be_visible()
                check_hotel_grid()
                rates.click()
            else:
                expect(page.locator(".bo-column .booking-ticket:visible")).to_have_count(2)
                check_directions()
                for direction in ("outbound", "return"):
                    overnight = page.locator(f'details[data-bo-more="{direction}-overnight"]')
                    overnight.locator("summary").click()
                    expect(overnight.locator(".bo-night")).to_be_visible()
                    overnight.locator("summary").click()
                    expand = page.locator(f'details[data-bo-more="{direction}"] summary')
                    expand.click()
                    expect(page.locator(".bo-column .booking-ticket:visible")).to_have_count(5)
                    expand.click()
            assert page.locator(".bo-rail").evaluate("(r)=>new Set([...r.children].map(c=>c.offsetTop)).size===1")
            assert page.locator(".bo-view").evaluate("(r)=>r.scrollWidth<=r.clientWidth+2")
    page.go_back()
    expect(page.locator("#pl-book")).to_have_count(1)
    page.reload()
    expect(page.locator("#pl-book")).to_have_count(1)
    page.locator('button[data-tab="route"]:visible').click()
    try:
        expect(page.get_by_text("Заселение · Отель", exact=True)).to_have_count(1)
    except AssertionError:
        print(page.locator("body").inner_text()[:1800], flush=True)
        raise
    expect(page.get_by_role("heading", name="Не запланировано")).to_be_visible()
    if width < 1100:
        toggle = page.locator("[data-day-map]")
        expect(toggle).to_have_attribute("aria-expanded", "false")
        toggle.click()
        expect(toggle).to_have_attribute("aria-expanded", "true")
        expect(page.locator(".route-detail-preview .rm-map")).to_be_visible()
        expect(page.locator(".route-detail-preview .leaflet-tile canvas").first).to_be_visible()
        page.wait_for_function("""() => {
            const map = document.querySelector('.route-detail-preview .rm-map');
            const rect = map.getBoundingClientRect();
            const pins = [...map.querySelectorAll('.rm-map-pin')];
            return pins.length > 1 && pins.every(pin => {
                const r = pin.getBoundingClientRect();
                return r.left >= rect.left && r.right <= rect.right && r.top >= rect.top && r.bottom <= rect.bottom;
            });
        }""")
    else:
        page.locator(".route-detail-preview .rm-map-pin", has_text="2").click()
        focus = page.locator(".jr-focus .jr-place:visible")
        expect(focus).to_have_attribute("data-route-place-index", "1")
        page.locator('[data-jr-action="row"]').click()
        expect(page.locator('.sched .plname[data-route-place-index="1"]')).to_be_focused()
        page.locator('[data-jr-action="edit"]').click()
        expect(page.locator("#reForm")).to_be_visible()
        page.locator("#reForm [data-close]").first.click()
    route_link = page.get_by_role("link", name="Открыть в Яндекс Картах").first
    expect(route_link).to_have_attribute(
        "href", "https://yandex.ru/maps/?rtext=55.80000,49.10000~55.79000,49.12000&rtt=pd"
    )
    assert page.evaluate("dayItems(state.trip,0).filter(x=>!x.logi).map(x=>[x.apiId,x.time])") == [
        [21, "10:00"],
        [22, "11:00"],
        [23, None],
    ]
    warning = page.locator(".route-issues [data-issues]:visible").first
    expect(warning).to_contain_text("1 ошибка")
    expect(page.locator(".route-issues .rt-alert").first).to_be_hidden()
    warning.click()
    expect(page.locator(".route-issues .rt-alert").first).to_be_visible()
    warning.click()
    page.locator('[data-ws="route-agent"]:visible').first.click()
    expect(page.locator(".route-agent-bar:visible")).to_contain_text("День 1")
    page.locator('[data-ws="route-draft"]:visible').first.click()
    expect(page.locator("#msgInput:visible")).to_have_value("Продли «Кремль» на 15 минут")
    with page.expect_request("**/chat") as sent:
        page.locator("#msgInput:visible").press("Enter")
    payload = sent.value.post_data_json
    assert payload["message"] == "Продли «Кремль» на 15 минут"
    assert (payload["trip_id"], payload["selected_day"], payload["expected_revision"]) == (13, 1, "a")
    expect(page.locator("#chat:visible")).to_contain_text("Визит продлён")
    page.locator("[data-ep-toggle]:visible").check()
    page.locator("#msgInput:visible").fill("Продли Кремль на 15 минут")
    page.locator("#msgInput:visible").press("Enter")
    card = page.locator("#chat:visible .edit-preview")
    expect(card.locator("del")).to_contain_text("45 мин")
    expect(card.locator("ins")).to_contain_text("60 мин")
    card.locator('[data-ep-choice="1"]').click()
    expect(card.locator("ins")).to_contain_text("75 мин")
    assert card.evaluate("el=>el.scrollWidth<=el.clientWidth+1")
    with page.expect_request("**/chat") as accepted:
        card.locator("[data-ep-apply]").click()
    assert accepted.value.post_data_json["option_token"] == "sample"
    assert accepted.value.post_data_json["message"] == "Применить вариант 2"
    expect(card).to_have_count(0)
    page.locator(".route-agent-bar:visible button").click()
    actions = page.locator(".route-detail-preview .maphead .rt-actions")
    expect(actions.locator('[data-re-open="new"]')).to_be_visible()
    add = actions.locator("[data-add-block]")
    expect(add).to_be_visible()
    assert abs(add.bounding_box()["y"] - actions.locator('[data-re-open="new"]').bounding_box()["y"]) < 2
    add.click()
    block = page.locator("#blockForm")
    expect(block.locator("[name=start]")).to_have_value("13:00")
    block.locator('[data-block-kind="snack"]').click()
    expect(block.locator("[name=duration]")).to_have_value("20")
    block.locator('[data-block-kind="meeting"]').click()
    block.locator("[name=title]").fill("Встреча в центре")
    block.locator("[name=start]").fill("16:20")
    block.locator("[name=duration]").fill("35")
    expect(block.locator("[data-block-end]")).to_have_text("16:20 – 16:55")
    block.locator("button[type=submit]").click()
    expect(block).to_have_count(0)
    assert edits.pop() == dict(
        kind="meeting", title="Встреча в центре", day=1, start="16:20", duration=35, expected_revision="a"
    )
    # The road from the first visit to the second is one gap, not two.
    gap = page.locator('.route-sortable [data-route-insert="1"]')
    expect(gap).to_have_count(1)
    expect(gap).to_have_accessible_name("Добавить место между «Кремль» и «Музей»")
    gap.click()
    form = page.locator("#reForm")
    expect(form.locator('[data-slot="1"]')).to_have_attribute("aria-pressed", "true")
    expect(form.locator("[data-re-result]").first).to_contain_text("Встреча")
    expect(form.locator("[data-re-tag]")).to_have_text(["Все", "Кафе", "Рестораны", "Музеи", "Храмы", "Парки и вода"])
    form.locator("[data-re-tag=nature]").click()
    expect(form.locator("[data-re-result] b")).to_have_text(["Дальний парк"])
    form.locator("[data-re-tag=museum]").click()
    form.locator("[name=query]").fill("печати")
    # Typing filters loaded places. Enter submits a separate lookup to the agent.
    expect(form.locator("[data-re-result] b")).to_have_text(["Музей печати"])
    form.locator("[name=query]").fill("")
    form.locator("[data-re-tag=temple]").click()
    expect(form.locator("[data-re-result] b")).to_have_text(["Встреча"])
    assert len(editor_requests) == 1, editor_requests
    form.locator("[data-re-result]").first.click()
    expect(form.locator('[data-slot="1"]')).to_contain_text("Встреча")
    form.locator('[type="submit"]').click()
    page.wait_for_function("!state.busy")
    saved = edits.pop()
    assert saved["candidate_id"] == "x" and saved["before_item_id"] == 22 and saved["day"] == 1
    expect(actions.locator(".rt-tools > span")).to_have_text("Оптимизировать")
    expect(actions.locator("[data-optimize]")).to_have_text(["День", "Маршрут"])
    expect(actions.locator('[data-ws="undo"]')).to_be_visible()
    assert actions.evaluate("el=>el.scrollWidth<=el.clientWidth+1")
    page.once("dialog", lambda dialog: dialog.accept())
    expect(page.locator('.rt-tools [data-optimize="optimize_day"]')).to_be_visible()
    expect(page.locator('.rt-tools [data-optimize="optimize_trip"]')).to_be_visible()
    actions.get_by_role("button", name="Маршрут", exact=True).click()
    expect(page.get_by_text("Улучшений не найдено.")).to_be_visible()
    assert edits.pop() == {"mode": "optimize_trip", "expected_revision": "a"}

    expect(page.get_by_role("tab", name="Только расписание")).to_have_count(0)
    expect(page.get_by_role("tab", name="Подробно")).to_have_count(0)
    expect(page.get_by_text("Заселение · Отель", exact=True)).to_have_count(1)
    expect(page.get_by_text("10:45", exact=True)).to_have_count(1)
    expect(page.locator(".route-detail-preview .rt-tools [data-optimize]")).to_have_count(2)
    expect(actions.locator('[data-ws="undo"]')).to_be_visible()
    expect(page.locator('.rt-tools [data-optimize="optimize_day"]')).to_be_visible()
    expect(page.locator('.rt-tools [data-optimize="optimize_trip"]')).to_be_visible()
    with page.expect_response(lambda response: response.url.endswith("/trips/13/optimize")):
        page.locator(".rt-tools").get_by_role("button", name="День", exact=True).click()
    page.wait_for_function("!state.busy")
    expect(page.get_by_text("Улучшений не найдено.")).to_be_visible()
    handle = page.locator('[data-route-handle="21"]')
    handle.focus()
    with page.expect_request(lambda r: r.url.endswith("/workspace-item") and r.method == "POST"):
        handle.press("ArrowDown")
    page.wait_for_function("!state.busy")
    assert edits[1]["ordered_ids"] == [22, 21] and edits[1]["original_ids"] == [21, 22], edits
    if width >= 1000:
        first = handle.bounding_box()
        target = page.locator('[data-route-row="22"]').bounding_box()
        assert first and target
        page.mouse.move(first["x"] + first["width"] / 2, first["y"] + first["height"] / 2)
        page.mouse.down()
        page.mouse.move(first["x"] + first["width"] / 2, target["y"] + target["height"] - 3, steps=14)
        expect(page.locator(".route-drag-slot")).to_have_attribute("data-position", "2 / 2")
        with page.expect_request(lambda r: r.url.endswith("/workspace-item") and r.method == "POST"):
            page.mouse.up()
        page.wait_for_function("!state.busy")
        pointer = edits.pop()
        assert pointer["original_ids"] == [21, 22] and pointer["ordered_ids"] == [22, 21], pointer
    # Search selects a candidate without saving it. Drag it between scheduled visits.
    page.locator('[data-re-open="new"]:visible').first.click()
    form = page.locator("#reForm")
    expect(form.locator(".rp-timeline")).to_contain_text("Обед")
    form.locator("[data-re-result]").filter(has_text="Встреча").click()
    assert len(edits) == 2
    source = form.locator("[data-place-drag]")
    target = form.locator('[data-slot="1"]')
    if width >= 1000:
        source.drag_to(target)
    else:
        # A touch swipe on the card must not invoke the sheet's swipe-to-close gesture.
        cdp = context.new_cdp_session(page)
        cdp.send("Emulation.setTouchEmulationEnabled", {"enabled": True})
        a, b = source.bounding_box(), target.bounding_box()
        for i in range(13):
            point = {
                k: round(a[k] + 18 + (b[k] + b[size] / 2 - a[k] - 18) * i / 12)
                for k, size in (("x", "width"), ("y", "height"))
            }
            cdp.send("Input.dispatchTouchEvent", {"type": "touchMove" if i else "touchStart", "touchPoints": [point]})
        cdp.send("Input.dispatchTouchEvent", {"type": "touchEnd", "touchPoints": []})
        page.wait_for_timeout(230)
        cdp.detach()
    expect(form.locator('[data-slot="1"]')).to_have_attribute("aria-pressed", "true")
    expect(form.locator("[data-rp-state]")).to_contain_text("11:05")
    form.locator("[data-see-day=next]").click()
    expect(form.locator(".rp-fresh")).to_contain_text("Встреча")
    form.locator("[data-see-day=now]").click()
    expect(form.locator('[data-slot="1"]')).to_have_attribute("aria-pressed", "true")
    assert form.evaluate("el=>el.scrollWidth<=el.clientWidth")
    form.locator('[type="submit"]').click()
    page.wait_for_function("!state.busy")
    added = edits.pop()
    assert added["before_item_id"] == 22 and added["candidate_id"] == "x" and not added["lock_time"]

    expect(gap).to_have_count(1)
    expect(page.locator(".route-sortable .rt-insert[data-route-insert]")).to_have_count(2)
    # No transfer between the museum and lunch. The inline plus still works by keyboard.
    page.locator('.route-sortable [data-route-insert="2"]').press("Enter")
    expect(form.locator('[data-slot="2"]')).to_have_attribute("aria-pressed", "true")
    form.locator("[data-re-mode=manual]").click()
    form.locator("[name=title]").fill("Столик во дворе")
    page.evaluate("""document.dispatchEvent(new CustomEvent('remanso:pick-point',
                    {detail:{lat:55.78,lon:49.15}}))""")
    expect(form.locator('[data-slot="2"]')).to_have_attribute("aria-pressed", "true")
    form.locator('[data-re-action="done"]').click()
    form.locator('[data-slot="3"]').click()
    form.locator("[name=duration]").fill("35")
    form.locator("[name=duration]").press("Tab")
    form.locator('[type="submit"]').click()
    page.wait_for_function("!state.busy")
    own = edits.pop()
    assert own["title"] == "Столик во дворе" and own["lat"] == 55.78 and own["lon"] == 49.15
    assert own["slot_start"] == "14:00" and own["duration_min"] == 35 and own["before_item_id"] is None

    page.locator('[data-route-handle="23"]').press("ArrowUp")
    page.wait_for_function("!state.busy")
    move = edits.pop()
    assert move["moved_id"] == 23 and move["ordered_ids"] == [21, 23, 22]
    page.get_by_role("button", name="Изменить перерыв").click()
    page.locator("#breakForm [data-remove-break]").click()
    expect(page.get_by_text("Обед", exact=True)).to_have_count(0)
    expect(page.get_by_role("button", name="Открыть календарь всех дней")).to_have_count(0)
    expect(page.locator(".route-calendar")).to_have_count(0)
    departure = "2026-12-19T00:35:00+03:00"
    data["meta"]["ticket_choice"] = {
        "return": dict(id="late", mode="rail", number="119А", departure_at=departure, overnight="next_night")
    }
    data["meta"]["schedule"]["days"][0]["events"].append(
        dict(
            event("departure", "1:departure", 1430, 35, "Перед отправлением · Вокзал"),
            start_at=DAY + "T23:50:00+03:00",
            end_at=departure,
            duration=45,
        )
    )
    page.reload()
    page.locator('button[data-tab="route"]:visible').click()
    expect(page.locator(".rt-main").filter(has_text="119А").first).to_contain_text("Отправление 19 дек. в 00:35")
    expect(page.locator(".rt-main").filter(has_text="119А").first).to_contain_text("00:35 +1")
    expect(page.get_by_text("Заселение · Отель", exact=True)).to_have_count(1)
    assert edits[0] == {"mode": "optimize_day", "day": 1, "expected_revision": "a"}, json.dumps(edits)
    assert edits[2]["deleted"]
    page.goto("http://localhost:8000/#/new")
    posts = []
    page.on("request", lambda req: posts.append(req.url) if req.method == "POST" else None)
    expect(page.locator(".intro-cover")).to_be_visible()
    page.locator('[data-intro="city"]').click()
    expect(page.locator("#tf_dest_pop")).to_be_visible()
    page.keyboard.press("Escape")
    page.locator('[data-tf-featured-pick="Казань"]').click()
    page.locator('.make-tabs [data-part="ideas"]').click()
    page.locator('[data-interest="История"]').click()
    expect(page.locator('[data-interest="История"]')).to_have_attribute("aria-pressed", "true")
    expect(page.locator("[data-make-start]")).to_have_count(0)
    page.locator(".make-place").click()
    expect(page.locator(".make-picks")).to_contain_text("Кремль")
    page.locator('.make-tabs [data-part="book"]').click()
    expect(page.locator(".preview-road:visible")).to_have_count(2)
    expect(page.locator("[data-offer-pick]")).to_have_count(0)
    page.locator('[data-bf-val="mode"]').click()
    page.locator('[data-bf-act="mode"][data-bf-val="avia"]').click()
    page.locator('[data-bf-act="apply"]').click()
    page.locator('.make-tabs [data-part="hotels"]').click()
    page.locator('[data-bf-val="breakfast"]').click()
    page.locator('.preview-dates [data-make-focus="dates"]').click()
    calendar = page.locator(".tf-form-calendar")
    expect(calendar).to_be_visible()
    rect = calendar.bounding_box()
    assert rect and rect["x"] >= 0 and rect["x"] + rect["width"] <= width, rect
    calendar.get_by_role("button", name="Готово").click()
    page.locator('.make-new [data-part="ideas"]').click()
    expect(page.locator(".make-place")).to_have_attribute("aria-pressed", "true")
    page.locator('.make-tabs [data-part="book"]').click()
    expect(page.locator('[data-bf-val="mode"]')).to_have_attribute("aria-pressed", "true")
    page.locator("[data-draft-skip]").click()
    page.locator(".tf-create").click()
    page.locator(".tf-create").click()
    expect(page.locator(".draft-review")).to_contain_text("С завтраком")
    expect(page.locator(".draft-review")).not_to_contain_text("Самолёт")
    expect(page.locator(".draft-review")).to_contain_text("Кремль")
    assert page.url.endswith("#/new")
    page.locator('.make-tabs [data-part="book"]').click()
    page.locator('.preview-dates [data-make-focus="dates"]').click()
    page.locator("[data-tf-date]:not([disabled])").first.click()
    page.locator(".tf-form-calendar").get_by_role("button", name="Готово").click()
    expect(page.locator(".preview-road:visible")).to_have_count(2)
    check_directions()
    page.locator('[data-bf-val="time"]').click()
    expect(page.locator('[data-bf-field="outbound.include_overnight"]')).to_be_checked()
    page.locator('[data-bf-field="outbound.arrival.period"]').select_option("morning")
    page.locator('[data-bf-val="return"]').click()
    expect(page.locator('[data-bf-field="return.include_overnight"]')).to_be_checked()
    page.locator('[data-bf-field="return.departure.period"]').select_option("night")
    with page.expect_request("**/chat/offers") as request:
        page.locator('[data-bf-act="apply"]').click()
    criteria = request.value.post_data_json["booking_filters"]["tickets"]
    assert criteria["outbound"]["arrival"]["period"] == "morning"
    assert criteria["return"]["departure"]["period"] == "night"
    for direction, choice in (("outbound", "night-out"), ("return", "night-back")):
        page.locator(f'[data-bo-more="{direction}-overnight"] summary').click()
        expect(page.locator(".preview-road:visible")).to_have_count(3)
        page.locator(f'[data-kind="{direction}"][data-offer-pick="{choice}"]').click()
    expect(page.locator("[data-offer-pick][aria-pressed=true]")).to_have_count(2)
    page.locator('.make-tabs [data-part="hotels"]').click()
    expect(page.locator(".preview-hotel")).to_have_count(4)
    check_hotel_grid(draft=True)
    expect(page.locator(".booking-hotel-map")).to_be_visible()
    page.locator('[data-offer-pick="4"]').click()
    page.locator(".tf-create").click()
    expect(page.locator(".draft-review")).to_contain_text("Тестовая гостиница 4")
    expect(page.locator(".draft-review")).to_contain_text("Тестовый поезд")
    expect(page.locator(".wf-preview-cost")).to_be_visible()
    page.locator('.make-tabs [data-part="book"]').click()
    page.locator('[data-bf-val="mode"]').click()
    page.once("dialog", lambda dialog: dialog.dismiss())
    page.locator('[data-bf-act="mode"][data-bf-val="rail"]').click()
    page.locator('[data-bf-act="apply"]').click()
    expect(page.locator('[data-kind="outbound"][data-offer-pick="night-out"]')).to_have_attribute(
        "aria-pressed", "true"
    )
    page.once("dialog", lambda dialog: dialog.accept())
    page.locator('[data-bf-act="mode"][data-bf-val="rail"]').click()
    page.locator('[data-bf-act="apply"]').click()
    page.locator('.make-tabs [data-part="overview"]').click()
    expect(page.locator(".draft-review")).not_to_contain_text("Тестовый поезд")
    expect(page.locator(".draft-review")).to_contain_text("Тестовая гостиница 4")
    assert not any(url.endswith(("/chat", "/chat/prepare")) for url in posts), posts
    # Open an existing empty day through its saved trip, as for a manual itinerary.
    data = dict(
        id=13,
        title="Казань",
        destination="Казань",
        items=[],
        status="planned",
        start_date=DAY,
        end_date=DAY,
        meta=dict(stage="planned", manual_plan=True, brief=dict(destination="Казань", days=1)),
    )
    page.goto("http://localhost:8000/#/trips/13/overview")
    page.reload()
    expect(page.locator(".ov-days h2")).to_have_text("День свободен")
    expect(page.locator(".ov-day")).to_have_count(1)
    page.locator(".ov-day").click()
    expect(page.locator('.make-blank [data-re-open="new"]')).to_be_visible()
    page.locator('.make-blank [data-ws="route-agent"]').click()
    page.locator('[data-ws="route-draft"]:visible').first.click()
    expect(page.locator("#msgInput:visible")).to_have_value("Добавь в день 1 ")
    assert not any(url.endswith(("/chat", "/chat/prepare")) for url in posts)
    print(f"Chromium {width}×{height}: OK")
    assert not browser_errors, browser_errors
    context.close()


if __name__ == "__main__":
    with sync_playwright() as playwright:
        path = os.getenv("REMANSO_TEST_CHROMIUM")
        browser = playwright.chromium.launch(executable_path=path or None, args=["--disable-webgl"])
        for size in [(1440, 900), (390, 844)]:
            check_guest(browser, *size)
            run(browser, *size)
        browser.close()
