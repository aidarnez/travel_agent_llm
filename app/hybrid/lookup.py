import json
import re
import sqlite3
from contextlib import closing

from httpx import HTTPError

from .geo import CITIES, catalog, metres, session
from .museum_hours import norm
from .personal import GALLERY
from .venue_import import DB


def lookup(city, query, center=None):
    center = center or CITIES[city][2]
    a, b = center
    pair = re.fullmatch(r"(-?\d{1,2}\.\d+)[,\s]+(-?\d{1,3}\.\d+)", query)
    if pair:
        xy = list(map(float, pair.groups()))
        return [dict(address=query, coords=xy)] if metres(center, xy) <= 50000 else []
    q = norm(query)
    local = []
    if q:
        places = list(GALLERY.get(city, []))
        for p in places:
            if q == norm(p["title"]) or q == norm(p.get("address") or ""):
                local.append(
                    dict(
                        address=p.get("address") or p["title"], coords=p["coordinates"]
                    )
                )
        if DB.exists():
            with closing(sqlite3.connect(DB.as_uri() + "?mode=ro", uri=True)) as con:
                for title, lat, lon, meta in con.execute(
                    "SELECT name,lat,lon,info FROM venues WHERE city=? AND lat IS NOT NULL",
                    (city,),
                ):
                    info = json.loads(meta)
                    if q not in [
                        norm(x or "")
                        for x in (title, info.get("name:ru"), info.get("name:en"))
                    ]:
                        continue
                    address = " ".join(
                        info.get(f, "") for f in ("addr:street", "addr:housenumber")
                    ).strip()
                    local.append(
                        dict(
                            address=(title + " " + address).strip()[:150],
                            coords=[lat, lon],
                        )
                    )
    if local:
        return list({tuple(p["coords"]): p for p in local}.values())[:8]
    with session() as net:
        try:
            rows, _ = catalog(net, city) if city else ([], {})
            matches = [
                dict(address=p["title"], coords=[p["lat"], p["lon"]])
                for p in rows
                if q and norm(p["title"]) == q
            ]
            if matches:
                return matches[:8]
        except HTTPError:
            pass
        net.headers["User-Agent"] = "RemansoItineraryReview/1.0 (https://remanso.ru)"
        response = net.get(
            "https://photon.komoot.io/api/",
            params=dict(
                q=query,
                lat=a,
                lon=b,
                bbox=f"{b - 0.45},{a - 0.35},{b + 0.45},{a + 0.35}",
                limit=6,
                lang="en",
            ),
            timeout=6,
        )
        features = response.raise_for_status().json()["features"]
    found = []
    for obj in features:
        p = obj["properties"]
        xy = obj["geometry"]["coordinates"][::-1]
        if metres(center, xy) > 50000:
            continue
        title = ", ".join(
            dict.fromkeys(
                str(p[f])
                for f in ("name", "street", "housenumber", "district", "city")
                if p.get(f)
            )
        )
        if title:
            found.append(dict(address=title[:150], coords=xy))
    return found
