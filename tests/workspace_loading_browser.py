"""Offline browser check for the workspace startup screen."""

import os
from pathlib import Path
from urllib.parse import urlparse

from playwright.sync_api import expect, sync_playwright

WEB = Path(__file__).resolve().parents[1] / "web"
URL = "http://localhost:8000/"
TRIP = {"id": 13, "destination": "Казань", "items": [], "meta": {"brief": {"days": 1}}}


def check_loading(browser, width, height, theme, legacy=False):
    page = browser.new_page(viewport={"width": width, "height": height}, color_scheme=theme)
    errors = []
    pending, requests = [], []
    page.on("pageerror", lambda exc: errors.append(str(exc)))
    page.add_init_script("window.REMANSO_API=location.origin; localStorage.setItem('remanso_session','fixture')")

    def serve(route):
        url = urlparse(route.request.url)
        if url.netloc != "localhost:8000":
            return route.abort()
        requests.append(url.path)
        if url.path == "/me":
            pending.append(route)
            return
        if url.path == "/trips/summaries":
            if legacy:
                return route.fulfill(status=422, json={"detail": "Legacy API"})
            return route.fulfill(
                json=[{"id": 13, "destination": "Казань", "days": 1, "pax": 1, "stage": "discovery", "point_count": 0}]
            )
        if url.path == "/trips" and legacy:
            return route.fulfill(json=[{k: v for k, v in TRIP.items() if k != "items"}])
        if url.path == "/trips/13":
            return route.fulfill(json=TRIP)
        file = WEB / (url.path.lstrip("/") or "index.html")
        if file.is_file() and WEB in file.resolve().parents:
            return route.fulfill(path=file)
        return route.fulfill(json=[])

    page.route("**/*", serve)
    page.goto(URL + "?test=loading", wait_until="domcontentloaded")
    expect(page.locator("#main>.rm-legal-footer")).to_be_visible()
    expect(page.locator("#workspaceLoadingStatus")).to_have_text("Загружаем ваши поездки…")
    expect(page.locator(".workspace-spinner")).to_be_visible()
    expect(page.locator("#workspaceLoadingRetry")).to_be_hidden()
    expect(page.locator(".about")).to_have_count(0)
    expect(page.locator(".mobile-top")).to_be_hidden()
    expect(page.locator("#desktopTop")).to_be_hidden()
    expect(page.locator("#tabs")).to_be_hidden()
    assert page.evaluate("document.querySelector('#app').getBoundingClientRect().width === innerWidth")
    assert page.evaluate(
        "Math.abs(document.querySelector('.rm-legal-footer').getBoundingClientRect().bottom - innerHeight) <= 1"
    )
    if screenshots := os.getenv("REMANSO_LOADING_SCREENSHOTS"):
        page.screenshot(path=str(Path(screenshots) / f"loading-{width}-{theme}.png"), animations="disabled")

    page.wait_for_timeout(150)
    assert len(pending) == 1
    pending.pop().fulfill(status=503, json={"detail": "сервер недоступен"})
    expect(page.locator("#workspaceLoadingStatus")).to_contain_text("Не удалось загрузить поездки")
    expect(page.locator(".workspace-spinner")).to_be_hidden()
    expect(page.locator("#workspaceLoadingRetry")).to_be_visible()
    page.locator("#workspaceLoadingRetry").click()
    expect(page.locator(".workspace-spinner")).to_be_visible()
    page.wait_for_timeout(150)
    assert len(pending) == 1
    pending.pop().fulfill(json={"id": 1, "first_name": "Тест", "preferences": {}})
    expect(page.locator(".trip-overview")).to_be_visible()
    expect(page.locator(".workspace-loading")).to_have_count(0)
    assert not page.locator("html").evaluate("el => el.classList.contains('loading-workspace')")
    expect(page.locator("#main>.rm-legal-footer")).to_have_count(1)

    page.goto(URL + "?guest=1", wait_until="domcontentloaded")
    expect(page.locator("#landing .gp")).to_be_visible()
    expect(page.locator(".workspace-loading")).to_be_hidden()
    expect(page.locator("#landing [data-act=lgOpen]")).to_be_visible()
    assert ("/trips" in requests) == legacy
    assert not errors, errors
    page.close()
    print(f"Workspace startup {width}x{height} {theme}: OK")


if __name__ == "__main__":
    with sync_playwright() as playwright:
        path = os.getenv("REMANSO_TEST_CHROMIUM")
        browser = playwright.chromium.launch(executable_path=path or None, args=["--disable-webgl"])
        for size in [(1440, 900, "light"), (390, 844, "light"), (390, 844, "dark")]:
            check_loading(browser, *size)
        check_loading(browser, 1440, 900, "light", legacy=True)
        browser.close()
