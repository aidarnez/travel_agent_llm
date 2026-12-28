"""Refresh local OSM hours. One background job, separate from itinerary requests."""

import argparse
import datetime as dt
import json
import sqlite3
import tempfile
import time
from pathlib import Path

import httpx

DB = Path("/app/venue_data/places.sqlite3")
SOURCES = {
    "P": (
        "https://download.bbbike.org/osm/bbbike/SanktPetersburg/SanktPetersburg.osm.pbf",
        59.937,
        30.314,
    ),
    "M": (
        "https://download.bbbike.org/osm/bbbike/Moscow/Moscow.osm.pbf",
        55.752,
        37.62,
    ),
    "S": (
        "https://download.geofabrik.de/asia/china/shanghai-latest.osm.pbf",
        31.231,
        121.474,
    ),
    "W": (
        "https://download.bbbike.org/osm/bbbike/WashingtonDC/WashingtonDC.osm.pbf",
        38.89,
        -77.026,
    ),
    "D": (
        "https://download.geofabrik.de/asia/gcc-states-latest.osm.pbf",
        25.264,
        55.297,
    ),
}


def parse(path, k):
    import osmium

    _, lat, lon = SOURCES[k]
    rows = []
    stream = osmium.FileProcessor(str(path)).with_filter(
        osmium.filter.TagFilter(("tourism", "museum"), ("amenity", "restaurant"), ("amenity", "cafe"))
    )
    for obj in stream:
        a, b = None, None
        if obj.is_node():
            if not obj.location.valid():
                continue
            a, b = obj.location.lat, obj.location.lon
            if abs(a - lat) > 0.19 or abs(b - lon) > 0.24:
                continue
        tags = obj.tags
        name = tags.get("name") or tags.get("name:en")
        if not name:
            continue
        kind = "museum" if tags.get("tourism") == "museum" else "meal"
        info = {
            f: tags.get(f)
            for f in [
                "name:en",
                "name:ru",
                "addr:street",
                "addr:housenumber",
                "website",
                "contact:website",
                "cuisine",
                "amenity",
                "breakfast",
                "wikimedia_commons",
                "wikidata",
                "outdoor_seating",
                "wheelchair",
                "diet:vegetarian",
                "diet:vegan",
                "internet_access",
                "description",
                "image",
                "wikipedia",
                "description:ru",
                "access",
                "reservation",
                "takeaway",
                "dine_in",
                "start_date",
                "end_date",
                "disused",
                "check_date",
                "opening_hours:kitchen",
                "opening_hours:covid19",
                "indoor_seating",
                "seasonal",
                "opening_hours:lastcheck",
                "check_date:opening_hours",
            ]
            if tags.get(f)
        }
        rows.append(
            (
                k,
                obj.type_str().upper() + str(obj.id),
                kind,
                name,
                a,
                b,
                tags.get("opening_hours"),
                json.dumps(info, ensure_ascii=False),
            )
        )
    return rows


def sync(city, client, force=False):
    start = time.monotonic()
    url = SOURCES[city][0]
    DB.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(DB, timeout=10) as con:
        con.executescript("""
        CREATE TABLE IF NOT EXISTS versions(city TEXT PRIMARY KEY,url TEXT,source_date TEXT,loaded TEXT,total \
INT,bytes INT,elapsed REAL);
        CREATE TABLE IF NOT EXISTS venues(city TEXT,uid TEXT,role TEXT,name TEXT,lat REAL,lon REAL,hours TEXT,info TEXT,
            PRIMARY KEY(city,uid));
        """)
        prior = con.execute("SELECT source_date FROM versions WHERE city=?", (city,)).fetchone()
        with tempfile.TemporaryDirectory(dir=DB.parent) as tmp:
            file = Path(tmp) / "data.osm.pbf"
            with client.stream("GET", url) as r:
                r.raise_for_status()
                version = r.headers.get("last-modified", "")
                if not force and prior and version and version == prior[0]:
                    con.execute(
                        "UPDATE versions SET loaded=? WHERE city=?",
                        (dt.datetime.now(dt.UTC).isoformat(), city),
                    )
                    print(city, "unchanged", flush=True)
                    return
                with file.open("wb") as dest:
                    for data in r.iter_bytes(512 * 1024):
                        dest.write(data)
            size = file.stat().st_size
            print(city, "download", size, round(time.monotonic() - start, 2), flush=True)
            rows = parse(file, city)
            # An unavailable media provider must not prevent updating opening hours.
            from .venue_media import enrich

            try:
                enrich(rows, client)
            except (ValueError, TypeError, KeyError, httpx.HTTPError) as exc:
                print(city, "media unavailable", type(exc).__name__, flush=True)
            if not any(row[2] == "museum" and row[6] and row[4] for row in rows):
                raise ValueError("Missing museum data")
            con.execute("DELETE FROM venues WHERE city=?", (city,))
            con.executemany("INSERT OR REPLACE INTO venues VALUES(?,?,?,?,?,?,?,?)", rows)
            elapsed = round(time.monotonic() - start, 3)
            con.execute(
                "INSERT OR REPLACE INTO versions VALUES(?,?,?,?,?,?,?)",
                (
                    city,
                    url,
                    version,
                    dt.datetime.now(dt.UTC).isoformat(),
                    len(rows),
                    size,
                    elapsed,
                ),
            )
            print(city, "committed", len(rows), "seconds", elapsed, flush=True)


def ensure_ready(cases):
    """Run maintenance before accepting a batch, never halfway through a route."""
    versions = {}
    enriched = set()
    if DB.exists():
        with sqlite3.connect(DB) as con:
            try:
                versions = dict(con.execute("SELECT city,loaded FROM versions"))
                enriched = {
                    k
                    for (k,) in con.execute(
                        "SELECT city FROM versions v WHERE EXISTS "
                        "(SELECT 1 FROM venues WHERE city=v.city AND role='meal' AND info LIKE '%amenity%')"
                    )
                }
            except sqlite3.OperationalError:
                pass
    now = dt.datetime.now(dt.UTC)
    pending = [
        k
        for k in dict.fromkeys(cases)
        if k not in enriched or k not in versions or (now - dt.datetime.fromisoformat(versions[k])).days >= 7
    ]
    if pending:
        with httpx.Client(
            timeout=90,
            follow_redirects=True,
            headers={"User-Agent": "RemansoItineraryReview/1.1 (https://remanso.ru)"},
        ) as net:
            for k in pending:
                sync(k, net, force=k not in enriched)


if __name__ == "__main__":
    cmd = argparse.ArgumentParser()
    cmd.add_argument("--cases", default="MSWDP")
    cmd.add_argument("--force", action="store_true")
    args = cmd.parse_args()
    errors = []
    with httpx.Client(
        timeout=45,
        follow_redirects=True,
        headers={"User-Agent": "RemansoItineraryReview/1.1 (https://remanso.ru)"},
    ) as net:
        for k in args.cases:
            try:
                sync(k, net, args.force)
            except Exception as exc:
                print(k, type(exc).__name__, str(exc)[:140], flush=True)
                errors.append(k)
    if errors:
        raise SystemExit("Could not load: " + str(errors))
