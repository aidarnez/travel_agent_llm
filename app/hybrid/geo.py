import math
import re
import time

import httpx


def session():
    return httpx.Client(
        transport=httpx.HTTPTransport(retries=1),
        timeout=httpx.Timeout(9, connect=4),
        trust_env=False,
        headers={"User-Agent": "Remanso/1.0 (https://remanso.ru)"},
    )


def metres(a, b):
    return 111195 * math.hypot(a[0] - b[0], (a[1] - b[1]) * math.cos(math.radians(a[0])))


def osrm_url(points, kind="table"):
    pairs = ";".join(f"{p[1]:.7f},{p[0]:.7f}" for p in points)
    suffix = "?annotations=distance" if kind == "table" else "?overview=false&steps=false"
    return "https://routing.openstreetmap.de/routed-foot/" + kind + "/v1/driving/" + pairs + suffix


CITIES = {
    "P": ("Санкт-Петербург", "Europe/Moscow", (59.937, 30.314)),
    "M": ("Москва", "Europe/Moscow", (55.752, 37.62)),
    "D": ("Дубай", "Asia/Dubai", (25.264, 55.297)),
    "S": ("Шанхай", "Asia/Shanghai", (31.231, 121.474)),
    "W": ("Вашингтон", "America/New_York", (38.89, -77.026)),
}


def catalog(c, case):
    city, _, center = CITIES[case]
    start = time.monotonic()
    for params in [dict(city=city), dict(city=city, external="true")]:
        r = c.get("http://127.0.0.1:8000/catalog/places", params=params)
        r.raise_for_status()
        rows = [p for p in r.json() if p.get("lat") and p.get("lon") and metres(center, [p["lat"], p["lon"]]) < 50000]
        if rows:
            break
    return rows, dict(
        seconds=round(time.monotonic() - start, 3),
        count=len(rows),
        external="external" in params,
    )


CENTERS = {
    "P": [(59.936, 30.314), (59.937, 30.331), (59.929, 30.346)],
    "M": [(55.742, 37.622), (55.747, 37.605), (55.756, 37.62)],
    "D": [(25.264, 55.297), (25.235, 55.273), (25.223, 55.253)],
    "S": [(31.231, 121.474), (31.24, 121.489), (31.221, 121.49)],
    "W": [(38.89, -77.026), (38.899, -77.023), (38.894, -77.038)],
}


def elapsed(t):
    return round(time.monotonic() - t, 3)


def remanso(c, k):
    rows, stats = catalog(c, k)
    return [
        dict(
            title=p["title"],
            coordinates=[p["lat"], p["lon"]],
            source="remanso",
            role="museum" if p["category"] == "Музей" else "walk",
            uid=p["id"],
            label=p["category"],
        )
        for p in rows
    ], stats


def shortlist(k, items):
    groups = {"museum": [], "meal": [], "walk": []}
    seen = set()
    for p in items:
        xy = p["coordinates"]
        role = p["role"]
        if min(metres(xy, anchor) for anchor in CENTERS[k]) > 4200:
            continue
        name = re.sub(r"[\W_]+", "", p["title"].casefold().split(",")[0])
        name = {
            "верхниеторговыеряды": "гум",
            "etihadmuseum": "музейэтихад",
            "上海博物馆": "шанхайскиймузей",
            "государственнаятретьяковскаягалерея": "третьяковскаягалерея",
        }.get(name, name)
        if not name or name in seen:
            continue
        if any(metres(xy, o["coordinates"]) < (120 if role == "museum" else 35) for o in groups[role]):
            continue
        if role == "walk" and ("Музе" in p["title"] or "museum" in p["title"].lower()):
            continue
        if role == "walk" and name in ("boat", "parking"):
            continue
        if k == "W" and re.search(
            "White House|Office|Room|Washington, D.C.|South Lawn|Park Service|Rose Garden|Alexandria|"
            "Presidential Walk|Administration|Kennedy Garden|Смитсоновский институт",
            p["title"],
        ):
            continue
        seen.add(name)
        groups[role].append(p)
    ranked = []
    for tag, n in [("museum", 10), ("meal", 18), ("walk", 24)]:
        buckets = [[] for _ in CENTERS[k]]
        for p in groups[tag]:
            d, j = min((metres(p["coordinates"], a), j) for j, a in enumerate(CENTERS[k]))
            if tag == "meal" and p.get("amenity") == "cafe":
                d += 350
            buckets[j].append((d, p))
        flat = sorted(
            (i, j, p)
            for j, bucket in enumerate(buckets)
            for i, (_, p) in enumerate(sorted(bucket, key=lambda pair: pair[0]))
        )
        ranked.extend(p for _, _, p in flat[:n])
    return {
        str(i): dict(
            p,
            id=str(i),
            category={"meal": "ресторан", "museum": "Музей", "walk": "прогулка"}[p["role"]],
        )
        for i, p in enumerate(ranked)
    }
