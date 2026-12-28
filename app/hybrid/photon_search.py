"""Live discovery. Remanso and Photon only. No paid geosearch."""

import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor

import httpx

from .geo import CENTERS, CITIES, elapsed, metres, osrm_url, remanso, shortlist
from .museum_hours import museum, norm

# Three search centres in the same city, not preselected restaurant addresses.
AREAS = {
    **CENTERS,
    "D": [(25.269, 55.286), (25.24, 55.27), (25.266, 55.303)],
    "S": [(31.231, 121.474), (31.237, 121.462), (31.233, 121.471)],
}


def query(net, k, role, center, reverse):
    a, b = center
    tag, q = {
        "meal": ("amenity:restaurant", "restaurant"),
        "breakfast": ("amenity:cafe", "cafe"),
        "museum": ("tourism:museum", "museum"),
        "walk": ("leisure:park", "park"),
    }[role]
    params = dict(osm_tag=tag, lat=a, lon=b, limit=15 if reverse else 40)
    if reverse:
        params.update(radius=1.5)
    else:
        params.update(q=q, bbox=f"{b - 0.045},{a - 0.035},{b + 0.045},{a + 0.035}")
    url = "https://photon.komoot.io/" + ("reverse" if reverse else "api/")
    r = net.get(url, params=params, timeout=httpx.Timeout(3, connect=2))
    r.raise_for_status()
    for obj in r.json()["features"]:
        p = obj["properties"]
        if not p.get("name") or p.get("osm_value") != tag.split(":")[1]:
            continue
        xy = obj["geometry"]["coordinates"][::-1]
        if reverse and metres(center, xy) > 1550:
            continue
        yield dict(
            title=p["name"],
            role=role,
            uid=str(p["osm_type"]) + str(p["osm_id"]),
            source="photon",
            amenity=p.get("osm_value"),
            district=p.get("district") or p.get("locality"),
            coordinates=xy,
            address=" ".join(
                str(p.get(f) or "") for f in ("street", "housenumber")
            ).strip(),
        )


def discover(net, k, notify=None, center=None, *, undated=False):
    center = center or CITIES[k][2]
    started = time.monotonic()
    log = []
    rows = {}

    def get(role, center, reverse):
        if time.monotonic() - started >= 3.6 or any(
            q.get("error")
            in ("ConnectTimeout", "ReadTimeout", "ConnectError", "HTTPStatusError")
            for q in log
        ):
            return
        if log:
            time.sleep(0.35)
        t = time.monotonic()
        try:
            items = list(query(net, k, role, center, reverse))
            log.append(dict(role=role, seconds=elapsed(t), count=len(items)))
            for p in items:
                rows[p["uid"]] = p
            if notify and items:
                notify("found", points=list(rows.values()))
        except (httpx.HTTPError, KeyError, ValueError) as exc:
            log.append(dict(role=role, seconds=elapsed(t), error=type(exc).__name__))

    get("museum", center, False)
    if not rows:
        get("museum", center, False)
    for point in AREAS.get(k, [center]):
        get("meal", point, True)
    if sum(p["role"] == "meal" for p in rows.values()) < 5:
        get("meal", center, False)
    if k not in CITIES or undated:
        get("breakfast", center, True)
    if k != "M":
        get("walk", center, False)
    return list(rows.values()), dict(
        queries=log, count=len(rows), seconds=elapsed(started)
    )


def geography(net, k, stats, *, brief=None, notify=None, form=None):
    t = time.monotonic()
    net.headers["User-Agent"] = "RemansoItineraryReview/1.0 (https://remanso.ru)"
    with ThreadPoolExecutor(1) as pool:
        cat = pool.submit(remanso, net, k)
        extras, stats["photon"] = discover(net, k, notify)
        try:
            old, stats["catalog"] = cat.result()
        except httpx.HTTPError:
            old, stats["catalog"] = [], {"unavailable": True}
    if form and (
        not old
        or not extras
        or any(item.get("error") for item in stats["photon"]["queries"])
    ):
        from .personal import GALLERY

        seen_uids = {p["uid"] for p in old + extras}
        extras.extend(
            dict(p, source="local") for p in GALLERY[k] if p["uid"] not in seen_uids
        )
        stats["local_fallback"] = True
        if notify:
            notify("local")
    if notify:
        notify("catalog", points=old + extras)
    valid = []
    seen = set()
    candidates = old + extras
    if brief:
        from .venue_checks import select_candidates

        candidates = select_candidates(k, brief, old, extras, stats, AREAS[k])
    for p in candidates:
        if p["role"] == "museum" and not brief:
            rule = museum(k, p["title"])
            if rule is None or rule.code in seen:
                continue
            seen.add(rule.code)
            p["rule"] = rule.code
        if p["role"] == "meal" and norm(p["title"]) in {
            "кафе",
            "ресторан",
            "restaurant",
            "тратторияпиццерия",
        }:
            continue
        if p["role"] == "walk" and norm(p["title"]) in {
            "rigowalledpark",
            "communitypark",
            "unionmetrostationpark",
            "unionmetroeastpark",
            "unionmetroeastexitpark",
            "alhudaibacommunitypark",
        }:
            continue
        valid.append(p)
    points = shortlist(k, valid)
    if form:
        from .personal import add_required

        add_required(points, form, k, brief)
    if brief:
        stats["venue_data"]["shortlist_new_museums"] = [
            p["title"]
            for p in points.values()
            if p["role"] == "museum" and not p.get("rule")
        ]
    stats["input_s"] = elapsed(t)
    stats["candidates"] = dict(Counter(p["role"] for p in points.values()))
    if any(stats["candidates"].get(role, 0) < 3 for role in ("museum", "meal", "walk")):
        raise ValueError("Недостаточно мест с проверяемыми данными")
    if notify:
        notify("shortlist", points=list(points.values()))
    t = time.monotonic()
    located = [i for i, p in points.items() if p["coordinates"]]
    data = (
        net.get(osrm_url([points[i]["coordinates"] for i in located]), timeout=10)
        .raise_for_status()
        .json()
    )
    if (
        data.get("code") != "Ok"
        or any(len(row) != len(located) for row in data["distances"])
        or len(data["distances"]) != len(located)
    ):
        raise ValueError("Ошибка матрицы OSRM")
    stats["osrm_s"] = elapsed(t)
    if notify:
        notify("distances", count=len(points))
    return dict(
        available=points,
        points=points,
        matrix=data["distances"],
        ix={i: n for n, i in enumerate(located)},
    )
