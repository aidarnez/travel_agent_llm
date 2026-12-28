"""Browser checks that saved-trip summaries never replace the detailed itinerary."""

import os
from pathlib import Path
from urllib.parse import urlparse

from playwright.sync_api import expect, sync_playwright

WEB = Path(__file__).resolve().parents[1] / "web"
SUMMARIES = [
    {
        "id": 13,
        "title": "Казань",
        "display_title": "Казань с семьёй",
        "destination": "Казань",
        "days": 2,
        "pax": 3,
        "stage": "planned",
        "point_count": 1,
        "country_codes": ["RU"],
        "icon": "✈️",
        "tags": ["Семья"],
        "start_date": "2027-01-02",
        "end_date": "2027-01-03",
    },
    {
        "id": 14,
        "title": "Москва",
        "destination": "Москва",
        "days": 3,
        "pax": 2,
        "stage": "planned",
        "point_count": 1,
        "country_codes": ["RU"],
        "tags": ["Музеи"],
        "start_date": "2027-02-01",
        "end_date": "2027-02-03",
    },
]
DETAILS = {
    summary["id"]: {
        **summary,
        "meta": {"stage": "planned", "brief": {"days": summary["days"], "travelers": summary["pax"]}},
        "items": [
            {
                "id": summary["id"] * 10,
                "day": 1,
                "position": 1,
                "kind": "place",
                "title": "Кремль" if summary["id"] == 13 else "Третьяковская галерея",
                "start_time": "10:00",
            }
        ],
    }
    for summary in SUMMARIES
}


def check(browser, width, height):
    page = browser.new_page(viewport={"width": width, "height": height})
    page.add_init_script("window.REMANSO_API=location.origin; localStorage.setItem('remanso_session','fixture')")
    errors, requests, pending = [], [], {}
    page.on("pageerror", lambda exc: errors.append(str(exc)))

    def serve(route):
        url = urlparse(route.request.url)
        if url.netloc != "localhost:8000":
            return route.abort()
        path = url.path
        requests.append(path)
        if path == "/me":
            return route.fulfill(json={"id": 1, "first_name": "Test", "preferences": {}})
        if path == "/trips/summaries":
            return route.fulfill(json=SUMMARIES)
        if path in ("/trips/13", "/trips/14"):
            pending[int(path.split("/")[-1])] = route
            return
        if path == "/trips":
            return route.fulfill(status=500, json={"detail": "Full list should not be requested"})
        file = WEB / (path.lstrip("/") or "index.html")
        if file.is_file() and WEB in file.resolve().parents:
            return route.fulfill(path=file)
        return route.fulfill(json=[])

    page.route("**/*", serve)
    page.goto("http://localhost:8000/?test=summary", wait_until="domcontentloaded")
    expect(page.get_by_text("Загружаем поездку…")).to_be_visible()
    expect(page.locator(".trip-overview")).to_have_count(0)
    page.locator("#desktopTripsToggle" if width >= 1100 else "#mobileMenuToggle").click()
    expect(page.locator("[data-openchat=t13]")).to_contain_text("Казань с семьёй")
    expect(page.locator("[data-openchat=t13]")).to_contain_text("2 дня · 3 чел.")
    page.locator("[data-trip-list-actions=t14]").click()
    expect(page.locator("#tripPointCount")).to_have_text("1")
    assert "/trips/14" not in requests
    page.locator('#tripListEditor [data-trip-edit="close"]').click()
    page.locator("[data-openchat=t14]").click()
    expect(page.get_by_text("Загружаем поездку…")).to_be_visible()
    page.wait_for_timeout(150)
    assert set(pending) == {13, 14}
    pending.pop(13).fulfill(json=DETAILS[13])
    page.wait_for_timeout(150)
    assert page.evaluate("state.trip.apiId") == 14
    expect(page.get_by_text("Загружаем поездку…")).to_be_visible()
    pending.pop(14).fulfill(status=503, json={"detail": "fixture error"})
    expect(page.get_by_text("Не удалось загрузить поездку", exact=True)).to_be_visible()
    page.locator('[data-act="reload-trip"]').click()
    expect(page.get_by_text("Загружаем поездку…")).to_be_visible()
    page.wait_for_timeout(150)
    pending.pop(14).fulfill(json=DETAILS[14])
    expect(page.locator(".trip-overview")).to_be_visible()
    assert page.evaluate("state.trip.plan[0].stops[0].name") == "Третьяковская галерея"
    page.locator("#desktopTripsToggle" if width >= 1100 else "#mobileMenuToggle").click()
    page.locator("[data-openchat=t13]").click()
    expect(page.locator(".trip-overview")).to_be_visible()
    assert page.evaluate("state.trip.plan[0].stops[0].name") == "Кремль"
    assert requests.count("/trips/13") == 1
    assert requests.count("/trips/14") == 2
    assert "/trips" not in requests and not errors, (requests, errors)
    page.close()
    print(f"Lazy trip details {width}x{height}: OK")


if __name__ == "__main__":
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(
            executable_path=os.getenv("REMANSO_TEST_CHROMIUM") or None, args=["--disable-webgl"]
        )
        for size in [(1440, 900), (390, 844)]:
            check(browser, *size)
        browser.close()
