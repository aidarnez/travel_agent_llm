"""Admission and lunch checks against an atomic local OSM snapshot."""

import json
import re
import sqlite3
import time
from collections import Counter
from contextlib import closing
from datetime import UTC, datetime, timedelta
from functools import lru_cache
from urllib.parse import unquote, urlsplit

from opening_hours import OpeningHours, State

from .dining import add_metadata
from .geo import metres
from .museum_hours import RULES, museum, norm
from .venue_import import DB

COUNTRY = {"P": "RU", "M": "RU", "W": "US", "S": "CN", "D": "AE"}
OFFICIAL_IDS = {("S", "N6358640818"): "Ssun"}
# Do not re-introduce closed or disputed sites as new records under their OSM names.
EXCLUDED = {"S": {"上海当代艺术馆", "mocashanghai"}, "D": {"dubaimuseum", "متحفدبي"}}


def osm_url(uid):
    return (
        "https://www.openstreetmap.org/"
        + dict(N="node", W="way", R="relation")[uid[0]]
        + "/"
        + uid[1:]
    )


def citation_matches(p, url):
    """A lexical sanity check only. It cannot verify the branch or opening hours."""
    try:
        source = urlsplit(url)
        site = urlsplit(p.get("website") or "")
        if not source.hostname:
            return False
        parts = (norm(source.hostname), norm(unquote(source.path)))
        name = norm(p.get("title", ""))
        label = norm((site.hostname or "").removeprefix("www.").split(".")[0])
        if label in {
            "instagram",
            "facebook",
            "linktr",
            "google",
            "yandex",
            "tripadvisor",
            "opentable",
        }:
            label = ""
        return any(
            (len(name) >= 4 and name in s) or (len(label) >= 5 and label in s)
            for s in parts
        )
    except ValueError:
        return False


def web_alerts(web, venues):
    """Cross-check suggestions, never turn missing evidence into a positive check."""
    by_id = {p["id"]: p for p in venues}
    audit = {i: {"status": "unknown"} for i in by_id}
    alerts = []
    for line in web["content"].splitlines():
        m = re.fullmatch(
            r"\s*(\d+)\s*\|\s*(OK|RISK|UNKNOWN)\s*\|\s*\[(\d+)\]\s*\|(.+)", line
        )
        if not m or m[1] not in by_id or not 1 <= int(m[3]) <= len(web["citations"]):
            continue
        i = m[1]
        url = web["citations"][int(m[3]) - 1]
        if not url.startswith(("https://", "http://")):
            continue
        if by_id[i]["kind"] in ("meal", "breakfast", "dinner") and not citation_matches(
            by_id[i], url
        ):
            audit[i] = dict(
                status="unverified",
                source=url,
                reason="Название не найдено в адресе источника",
            )
            continue
        audit[i] = dict(status=m[2].lower(), source=url, note=m[4][:170])
        if m[2] == "RISK":
            action = "replace" if by_id[i]["kind"] in ("meal", "breakfast", "dinner") else "warn"
            alerts.append(
                dict(id=i, action=action, why=by_id[i]["title"] + " — " + m[4][:140])
            )
    return audit, alerts


@lru_cache(16384)
def ranges(k, raw, day):
    """Use local wall time. Keep split sessions distinct and unknown hours unknown."""
    if not raw or len(raw) > 600 or re.search(r"\bSH\b|sunrise|sunset|dawn|dusk", raw):
        return None
    try:
        start = datetime.fromisoformat(day)
        args = {"country": COUNTRY[k]} if "PH" in raw else {}
        # Avoid interpreting a comma-separated weekday list as full days.
        raw = re.sub(r"(?<=[a-z]),\s+(?=(?:Mo|Tu|We|Th|Fr|Sa|Su)\b)", ",", raw)
        hours = OpeningHours(raw, **args)
        if hours.warnings:
            return None
        result = []
        for left, right, state, _comment in hours.intervals(
            start, start + timedelta(days=1)
        ):
            if state == State.UNKNOWN:
                return None
            if state != State.OPEN:
                continue
            lo = int((left - start).total_seconds() // 60)
            hi = int((right - start).total_seconds() // 60)
            if hi > lo:
                result.append((lo, hi))
        return tuple(result)
    except Exception:
        return None


def covers(windows, start, end):
    return any(a <= start < end <= b for a, b in windows or ())


def lunch(p, date, start, end):
    v = p.get("venue")
    if v is None:
        return "unknown"
    windows = v["windows"].get(date)
    kitchen = v.get("kitchen")
    if windows is not None and not covers(windows, start, end):
        return "closed"
    if kitchen is not None:
        kw = kitchen.get(date)
        if kw is not None and not covers(kw, start, end):
            return "closed"
        if kw is None:
            return "unknown"
        if windows is not None:
            return "kitchen"
    return "hours" if windows is not None else "unknown"


def unusable(meta, role):
    if meta.get("disused") == "yes" or meta.get("access") in (
        "no",
        "private",
        "members",
    ):
        return True
    return role == "meal" and (
        meta.get("takeaway") == "only"
        or meta.get("dine_in") == "no"
        or meta.get("indoor_seating") == "no"
    )


def load_snapshot(k):
    if not DB.exists():
        raise ValueError("Run venue_import.py before generating routes")
    with closing(sqlite3.connect(DB.as_uri() + "?mode=ro", uri=True)) as con:
        row = con.execute(
            "SELECT source_date,loaded FROM versions WHERE city=?", (k,)
        ).fetchone()
        if not row:
            raise ValueError("No snapshot for " + k)
        records = {
            uid: (role, name, a, b, oh, json.loads(data))
            for uid, role, name, a, b, oh, data in con.execute(
                "SELECT uid,role,name,lat,lon,hours,info FROM venues WHERE city=?", (k,)
            )
        }
    return records, dict(
        date=row[0],
        loaded=row[1],
        count=len(records),
        stale=(datetime.now(UTC) - datetime.fromisoformat(row[1])).days >= 14,
    )


def attach(k, p, record, days):
    role, name, lat, lon, raw, info = record
    if p["role"] != role or unusable(info, role):
        return False
    if lat is not None and metres(p["coordinates"], [lat, lon]) > 130:
        return False
    if norm(p["title"]) not in {
        norm(t) for t in (name, info.get("name:en", ""), info.get("name:ru", ""))
    }:
        return False
    if info.get("end_date", "") and info["end_date"][:10] <= max(days):
        return False
    if info.get("start_date", "") > min(days):
        return False
    hours = {day: ranges(k, raw, day) for day in days}
    p["venue"] = dict(
        url=osm_url(p["uid"]),
        hours=raw,
        windows=hours,
        cuisine=info.get("cuisine"),
        reservation=info.get("reservation"),
        website=info.get("website") or info.get("contact:website"),
        checked=info.get("check_date:opening_hours") or info.get("check_date"),
    )
    if role == "meal":
        add_metadata(p, info)
    if info.get("opening_hours:kitchen"):
        p["venue"]["kitchen"] = {
            d: ranges(k, info["opening_hours:kitchen"], d) for d in days
        }
    addr = " ".join(
        info.get(f, "") for f in ("addr:street", "addr:housenumber")
    ).strip()
    if addr:
        p["address"] = addr
    return True


def slot(p, day):
    if p.get("rule"):
        rule = RULES[p["rule"]]
        w = rule.window(datetime.fromisoformat(day).date())
        if w and w[0] <= max(600, rule.opens):
            return w
        return None
    for lo, hi in p["venue"]["windows"][day] or []:
        start = p["admission"]
        if lo <= start and start + 135 <= hi:
            return lo, hi, hi
    return None


def opening(p, day, start, end, blocks):
    window = slot(p, day)
    return bool(
        window
        and (p.get("rule"), day) not in blocks
        and window[0] <= start <= window[2]
        and start < end <= window[1]
    )


def register_dynamic(p, days):
    viable = []
    for day in days:
        for a, b in p["venue"]["windows"][day] or []:
            if max(600, a) <= 660 and max(600, a) + 135 <= b:
                viable.append(max(600, a))
    if not viable:
        return False
    p["admission"] = min(viable)
    return True


def select_candidates(k, b, old, discovered, stats, anchors):
    started = time.monotonic()
    days = [s.split()[0] for s in b["calendar"]]
    rows, meta = load_snapshot(k)
    if meta["stale"]:
        raise ValueError("Run venue_import.py to refresh stale snapshot")
    known = {p["uid"] for p in discovered}
    nearby = []
    new_hours = Counter()
    for uid, rec in rows.items():
        role, name, a, c, oh, info = rec
        if a is None or not oh or unusable(info, role):
            continue
        dist = min(metres([a, c], z) for z in anchors)
        if dist > 3600:
            continue
        if uid in known:
            continue
        if role == "meal" and dist > 2500:
            continue
        nearby.append(
            (
                dist,
                dict(role=role, uid=uid, title=name, coordinates=[a, c], source="osm"),
            )
        )
    valid = []
    excluded = Counter()
    seen = set()
    for p in old + discovered + [r for _, r in sorted(nearby, key=lambda x: x[0])]:
        role = p["role"]
        if role == "walk":
            valid.append(p)
            continue
        entry = rows.get(p["uid"])
        if entry and not attach(k, p, entry, days):
            excluded["mismatch_or_restricted"] += 1
            continue
        if role == "museum":
            if norm(p["title"]) in EXCLUDED.get(k, set()):
                continue
            rule = RULES.get(OFFICIAL_IDS.get((k, p["uid"]))) or museum(k, p["title"])
            if rule:
                if rule.code in seen:
                    continue
                seen.add(rule.code)
                p["rule"] = rule.code
                p["admission"] = max(600, rule.opens)
            else:
                if entry and entry[4]:
                    new_hours["raw"] += 1
                if not entry or not register_dynamic(p, days):
                    excluded["no_museum_window"] += 1
                    continue
                new_hours["with_slots"] += 1
        elif role == "meal":
            when = (
                next(
                    (
                        s
                        for s in range(750, 856, 5)
                        if any(
                            lunch(p, d, s, s + 90) in ("kitchen", "hours") for d in days
                        )
                    ),
                    None,
                )
                if entry
                else None
            )
            if when is None:
                excluded["no_lunch_window"] += 1
                continue
            p["meal_start"] = when
        valid.append(p)
    stats["venue_data"] = dict(
        **meta,
        additional_museums=dict(new_hours),
        excluded=dict(excluded),
        elapsed=round(time.monotonic() - started, 4),
    )
    return valid
